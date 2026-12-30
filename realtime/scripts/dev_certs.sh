#!/usr/bin/env bash
set -euo pipefail

# --lan adds this Mac's Wi-Fi IP and <name>.local, so a phone on the same network can verify the
# ingest certificate. Re-run with --force --lan whenever the Mac's IP changes.
FORCE=0
LAN=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --lan) LAN=1 ;;
    *)
      echo "usage: $0 [--force] [--lan]" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERTS="$(cd "$SCRIPT_DIR/.." && pwd)/certs"
mkdir -p "$CERTS"

if [[ -f "$CERTS/ca.pem" && "$FORCE" -ne 1 && "$LAN" -ne 1 ]]; then
  echo "certs exist"
  exit 0
fi
# --lan alone keeps the existing CA (already trusted by test phones) and reissues only the server cert.
NEW_CA=1
[[ -f "$CERTS/ca.pem" && -f "$CERTS/ca.key" && "$FORCE" -ne 1 ]] && NEW_CA=0

TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

cat > "$TMPDIR_WORK/ca.cnf" <<'EOF'
[req]
distinguished_name = dn
prompt = no

[dn]
CN = Vyana Dev CA

[v3_ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
EOF

cat > "$TMPDIR_WORK/server.cnf" <<'EOF'
[req]
distinguished_name = dn
prompt = no

[dn]
CN = localhost
EOF

SAN="DNS:localhost, DNS:nats, DNS:ingest, IP:127.0.0.1"
if [[ "$LAN" -eq 1 ]]; then
  LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')"
  [[ -n "$LAN_IP" ]] || { echo "no Wi-Fi IP found; connect to a network first" >&2; exit 1; }
  LOCAL_NAME="$(scutil --get LocalHostName 2>/dev/null || hostname -s)"
  SAN="$SAN, IP:$LAN_IP, DNS:$LOCAL_NAME.local"
fi

cat > "$TMPDIR_WORK/server.ext" <<EOF
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = $SAN
# Strict X.509 checks (Python 3.13+, OpenSSL 3.5, iOS/Android) require both key identifiers.
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
EOF

# Generate EC P-256 keys using ecparam for compatibility with both LibreSSL and OpenSSL 3.
openssl ecparam -name prime256v1 -genkey -noout -out "$CERTS/server.key"

if [[ "$NEW_CA" -eq 1 ]]; then
  openssl ecparam -name prime256v1 -genkey -noout -out "$CERTS/ca.key"
  openssl req -x509 -new -key "$CERTS/ca.key" -sha256 -days 825 \
    -config "$TMPDIR_WORK/ca.cnf" -extensions v3_ca \
    -out "$CERTS/ca.pem"
else
  echo "keeping the existing dev CA"
fi

# Create the server CSR and sign it with the CA.
openssl req -new -key "$CERTS/server.key" -config "$TMPDIR_WORK/server.cnf" \
  -out "$TMPDIR_WORK/server.csr"
openssl x509 -req -in "$TMPDIR_WORK/server.csr" \
  -CA "$CERTS/ca.pem" -CAkey "$CERTS/ca.key" \
  -CAcreateserial -CAserial "$TMPDIR_WORK/ca.srl" \
  -days 825 -sha256 -extfile "$TMPDIR_WORK/server.ext" \
  -out "$CERTS/server.pem"

chmod 600 "$CERTS/ca.key" "$CERTS/server.key"
chmod 644 "$CERTS/ca.pem" "$CERTS/server.pem"

# NATS container needs to read server.key; this is acceptable for dev only.
chmod 644 "$CERTS/server.key"
echo "WARNING: server.key is world-readable (chmod 644) for the NATS container; dev use only."

openssl verify -CAfile "$CERTS/ca.pem" "$CERTS/server.pem"
echo "Subject Alternative Names:"
openssl x509 -in "$CERTS/server.pem" -noout -text |
  awk '/X509v3 Subject Alternative Name/{getline; print; exit}'
