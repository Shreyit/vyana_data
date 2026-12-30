#!/usr/bin/env bash
# Sealed mode only (plain mode: docker compose run --rm setup pair).
# Writes certs/phone_config.json: everything a debug app build needs to send to this Mac.
#   flutter run --dart-define-from-file=<path>/certs/phone_config.json
# Holds the ingest URL, the upload token, the org PUBLIC key and the dev CA cert. Never the private key.
set -euo pipefail
cd "$(dirname "$0")/.."

LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
[ -n "$LAN_IP" ] || { echo "no Wi-Fi IP found; connect to a network first" >&2; exit 1; }
if ! openssl x509 -in certs/server.pem -noout -ext subjectAltName 2>/dev/null | grep -q "IP Address:$LAN_IP"; then
  echo "certs/server.pem does not cover $LAN_IP yet: run ./scripts/up.sh --sealed --lan" >&2
  exit 1
fi

OUT=certs/phone_config.json
TOKEN="$(sed -n 's/^VYANA_INGEST_TOKEN=//p' .env)"
python3 - "$LAN_IP" "$TOKEN" > "$OUT" <<'PY'
import json, sys
ip, token = sys.argv[1], sys.argv[2]
print(json.dumps({
    "VYANA_INGEST_URL": f"https://{ip}:8443",
    "VYANA_INGEST_TOKEN": token,
    "VYANA_ORG_PUBLIC_KEY": open("../crypto_poc/dev_keys/org_dev_public.b64").read().strip(),
    "VYANA_DEV_CA_PEM": open("certs/ca.pem").read(),
}, indent=2))
PY
chmod 600 "$OUT"

cat <<MSG
Phone connection (same Wi-Fi as this Mac):
  Ingest URL   https://$LAN_IP:8443
  Check        open https://$LAN_IP:8443/healthz on the phone's browser: a certificate warning is
               expected there (the browser does not know our dev CA); the app trusts it from the config.
  App config   $(pwd)/$OUT
               flutter run --dart-define-from-file=$(pwd)/$OUT
MSG
