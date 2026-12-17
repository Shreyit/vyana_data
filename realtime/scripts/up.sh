#!/usr/bin/env bash
# Bring up the local test stack: certs, dev org keys, containers, stream and tables.
set -euo pipefail
cd "$(dirname "$0")/.."

./scripts/dev_certs.sh
[ -f ../crypto_poc/dev_keys/org_dev_private.b64 ] || (cd ../crypto_poc && uv run --with cryptography python vyana_crypto.py keygen)

docker compose up -d

wait_for() {  # name url
  for _ in $(seq 1 60); do curl -fs -o /dev/null "$2" && { echo "$1 up"; return; }; sleep 1; done
  echo "$1 did not come up ($2)" >&2; exit 1
}
wait_for NATS http://127.0.0.1:8222/healthz
wait_for QuestDB "http://127.0.0.1:9000/exec?query=select%201"
wait_for Grafana http://127.0.0.1:3000/api/health

uv run python -m vyana_rt.bootstrap

cat <<MSG

Stack is up:
  Grafana     http://localhost:3000  (admin / admin)  → Vyana folder
  QuestDB     http://localhost:9000  (SQL console)
  NATS        http://localhost:8222/jsz
  Prometheus  http://localhost:9090

Next, each in its own terminal:
  uv run vyana-keyservice
  uv run vyana-worker
  uv run vyana-sim --phones 5
MSG
