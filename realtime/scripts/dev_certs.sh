#!/usr/bin/env bash
set -euo pipefail

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    *)
      echo "usage: $0 [--force]" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERTS="$(cd "$SCRIPT_DIR/.." && pwd)/certs"
mkdir -p "$CERTS"

if [[ -f "$CERTS/ca.pem" && "$FORCE" -ne 1 ]]; then
  echo "certs exist"
  exit 0
fi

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
EOF

cat > "$TMPDIR_WORK/server.cnf" <<'EOF'
[req]
distinguished_name = dn
prompt = no

[dn]
CN = localhost
EOF

cat > "$TMPDIR_WORK/server.ext" <<'EOF'
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost, DNS:nats, IP:127.0.0.1
EOF

# Generate EC P-256 keys using ecparam for compatibility with both LibreSSL and OpenSSL 3.
openssl ecparam -name prime256v1 -genkey -noout -out "$CERTS/ca.key"
openssl ecparam -name prime256v1 -genkey -noout -out "$CERTS/server.key"

# Create the dev CA certificate.
openssl req -x509 -new -key "$CERTS/ca.key" -sha256 -days 825 \
  -config "$TMPDIR_WORK/ca.cnf" -extensions v3_ca \
  -out "$CERTS/ca.pem"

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
