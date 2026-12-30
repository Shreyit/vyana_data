#!/usr/bin/env bash
# Development helper. Users only need: docker compose run --rm setup && docker compose up -d
#
#   ./scripts/up.sh                 set up if needed, build, start and wait until healthy
#   ./scripts/up.sh --infra         only NATS, QuestDB, Prometheus, Grafana; run the Python services
#                                   yourself with `uv run --env-file .env ...`
#   ./scripts/up.sh --sealed        first setup only: a sealed-mode server with the dev org keys
#   ./scripts/up.sh --sealed --lan  same, with a dev-CA certificate that covers this Mac's Wi-Fi IP
set -euo pipefail
cd "$(dirname "$0")/.."

INFRA=0 SEALED=0 LAN=0
for arg in "$@"; do
  case "$arg" in
    --infra) INFRA=1 ;;
    --sealed) SEALED=1 ;;
    --lan) LAN=1 ;;
    *) echo "usage: $0 [--infra] [--sealed [--lan]]" >&2; exit 2 ;;
  esac
done

if [ "$SEALED" -eq 1 ]; then
  # Sealed clients verify a dev CA instead of pinning, so make it first; setup keeps what exists.
  if [ "$LAN" -eq 1 ]; then ./scripts/dev_certs.sh --lan; else ./scripts/dev_certs.sh; fi
  [ -f ../crypto_poc/dev_keys/org_dev_private.b64 ] || (cd ../crypto_poc && uv run --with cryptography python vyana_crypto.py keygen)
fi
docker compose build
docker compose run --rm setup $([ "$SEALED" -eq 1 ] && echo --mode sealed)

wait_for() {  # name url [curl options]
  local name="$1" url="$2"; shift 2
  for _ in $(seq 1 60); do curl -fs -o /dev/null "$@" "$url" && { echo "$name up"; return; }; sleep 1; done
  echo "$name did not come up ($url)" >&2; exit 1
}

if [ "$INFRA" -eq 1 ]; then
  VYANA_PROMETHEUS_CONFIG=prometheus.host.yml docker compose up -d nats questdb prometheus grafana
  wait_for NATS http://127.0.0.1:8222/healthz
  wait_for QuestDB "http://127.0.0.1:9000/exec?query=select%201"
  uv run --env-file .env python -m vyana_rt.bootstrap
  cat <<MSG

Infrastructure is up. Next, each in its own terminal:
  uv run --env-file .env vyana-keyservice     # sealed mode only
  uv run --env-file .env vyana-worker
  uv run --env-file .env vyana-ingest
MSG
  exit 0
fi

# --force-recreate makes NATS and ingest load a reissued certificate.
docker compose up -d $([ "$LAN" -eq 1 ] && echo --force-recreate)
wait_for NATS http://127.0.0.1:8222/healthz
wait_for QuestDB "http://127.0.0.1:9000/exec?query=select%201"
wait_for Grafana http://127.0.0.1:3000/api/health
if grep -q '^COMPOSE_PROFILES=local' .env; then
  wait_for "HTTPS ingest" https://127.0.0.1:8443/healthz --cacert certs/ca.pem
fi
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
cat <<MSG

Stack is up:
  Grafana     http://localhost:3000  (admin / VYANA_GRAFANA_PASSWORD in .env)  → Vyana folder
  QuestDB     http://localhost:9000  (SQL console)
  Logs        docker compose logs -f ingest worker
  Pairing     docker compose run --rm setup pair   (plain mode)
              ./scripts/phone_config.sh            (sealed mode)
MSG
