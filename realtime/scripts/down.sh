#!/usr/bin/env bash
# Stop the stack. Pass --wipe to also delete all stored data (NATS stream, QuestDB, Grafana).
set -euo pipefail
cd "$(dirname "$0")/.."
if [ "${1:-}" = "--wipe" ]; then docker compose down -v; else docker compose down; fi
