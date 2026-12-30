#!/usr/bin/env bash
# Stop the stack, whichever services were started. Pass --wipe to also delete all stored data
# (NATS stream, QuestDB, Grafana, Caddy certificates). ./lake and .env are kept.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ "${1:-}" = "--wipe" ]; then docker compose --profile '*' down -v; else docker compose --profile '*' down; fi
