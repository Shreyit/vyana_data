# HTTPS ingest service (`vyana-ingest`)

## Summary

- Implemented `vyana_rt/ingest.py` using **Starlette + Uvicorn** (added to `pyproject.toml` dependencies) and added the `vyana-ingest = "vyana_rt.ingest:main"` script entry point.
- Added `POST /v1/register`, `POST /v1/batch`, and `GET /healthz`, all returning JSON.
  - Auth goes through one `authorize(request) -> str | None` function checking `Authorization: Bearer <token>` against `VYANA_INGEST_DEV_TOKEN` (default `phone-dev`).
  - Registration validates shape, publishes with `Nats-Msg-Id: reg:<iid>:<kv>`, awaits the PubAck, and returns `{"stored": true, "duplicate": <bool>}`.
  - Batch enforces 200 envelopes / 5 MiB body limits, validates envelope shape, publishes concurrently with a semaphore-bounded `asyncio.gather` and `Nats-Msg-Id: <iid>:<seq>`, treats duplicate PubAcks as stored, and lists failed/timed-out publishes under `retry`.
  - `/healthz` and both POST endpoints require a connected NATS client and an existing `VYANA_SEALED` stream; otherwise they return 503.
  - Prometheus metrics are exposed on port 9103 (`VYANA_INGEST_METRICS_PORT`): `vyana_ingest_requests_total{endpoint,code}` and `vyana_ingest_envelopes_total{result}`.
  - Host, port, cert, key, and token are configurable via env vars and `--host`/`--port`/`--cert`/`--key` flags.
- Added unit tests in `tests/test_ingest.py` using Starlette's `TestClient` and fake JetStream publish/ack, with no network calls.
- Added only the `### HTTPS ingest` subsection to `README.md` with the run command and curl examples.
- Did not edit `common.py`, `worker.py`, `keyservice.py`, `questdb_schema.py`, `crypto.py`, `CONTRACTS.md`, or `docker-compose.yml`.

## Test results

- `uv run --no-sync pytest -q tests/test_ingest.py`: **7 passed**.
- `uv run --no-sync pytest -q`: **48 passed** (1 existing-style warning from Starlette's `TestClient` deprecation notice; full suite passes).

## Integration check

Against the running stack (NATS/QuestDB/Grafana, key service and worker in the herdr `services` tab):

- Generated a fresh install ID (`5604254f-7a23-41b1-b5a0-a4b48afac153`), wrapped its DEK with `wrap_dek`, and sealed two `hr` readings (`61`, `62` bpm) with `seal_message`.
- Posted the registration with `httpx` over TLS: `200 {"stored": true, "duplicate": false}`.
- Posted the batch: `200 {"stored": [1], "rejected": [], "retry": []}`; QuestDB `vitals` returned both rows with values `61.0` and `62.0`.
- Posted the same batch again: `200 {"stored": [1], "rejected": [], "retry": []}`; QuestDB count for the install remained **2** (no duplicate rows).
- Posted the registration again: `200 {"stored": true, "duplicate": true}`.
- Metrics showed request counters for `/healthz`, `/v1/register`, `/v1/batch` and envelope counters for `result="stored"` and `result="duplicate"`.

TLS note: under Python 3.14 / OpenSSL 3.5, `httpx` with a bare `verify="certs/ca.pem"` rejects the dev leaf certificate with `Missing Authority Key Identifier` because the existing `certs/server.pem` lacks an AKI extension and Python enables `VERIFY_X509_STRICT`. The integration used an `ssl.create_default_context(cafile="certs/ca.pem")` with `VERIFY_X509_STRICT` cleared; this still verifies the CA chain and hostname. No certificate files were changed.
