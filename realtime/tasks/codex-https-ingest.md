# Task for Codex: HTTPS ingest service (`vyana-ingest`)

Work in `/Users/shreyitsinha/code/vyana_data/realtime`. Read `CONTRACTS.md`, `../docs/WORKFLOW.md` and `README.md` ("Before real users", item 3) first.

## Why we need it

- The real app can't keep an MQTT connection alive on iOS in the background. iOS permits background uploads over HTTPS.
- The app's own plan already specifies HTTPS batches.
- The MQTT acknowledgement does not prove the message reached the stream. This service will reply only after JetStream confirms storage, so the phone deletes from its outbox only what is really stored.

MQTT stays available for foreground live mode.

## Files

You own:

- `vyana_rt/ingest.py`, with entry point `vyana-ingest = "vyana_rt.ingest:main"`. Add it to `pyproject.toml` under `[project.scripts]`.
- `tests/test_ingest.py`.

You may `uv add starlette uvicorn` (or use aiohttp if you prefer; pick one and say which).

Do **not** edit `common.py`, `worker.py`, `keyservice.py`, `questdb_schema.py`, `crypto.py`, `CONTRACTS.md` or `docker-compose.yml`. I'm changing some of them in parallel. I will add `duplicate_window=3600` s to the stream config in `common.ensure_stream_and_bucket`; rely on it.

## API

All responses are JSON. The service listens on `127.0.0.1:8443` with TLS using `certs/server.pem` and `certs/server.key`. Host, port and cert paths are configurable by env and flags.

### Auth (dev placeholder)

- Header: `Authorization: Bearer <token>`, where the token is `phone-dev` (env `VYANA_INGEST_DEV_TOKEN`).
- Otherwise return 401.
- Put this behind one function, `authorize(request) -> str | None`, so per-install tokens can replace it later.

### `POST /v1/register`

- Body: a registration JSON (CONTRACTS.md "Registration").
- Validate it minimally: `v == 1`, `iid` matches `common.IID_RE`, `kv` is an int ≥ 1, and `epk`, `n` and `ct` are strings.
- Publish it with `js.publish("vyana.v1.register.<iid>", body, headers={"Nats-Msg-Id": f"reg:{iid}:{kv}"})` and await the PubAck.
- Return `200 {"stored": true, "duplicate": <bool>}`.
- Return 400 if the shape is bad.

### `POST /v1/batch`

- Body: `{"iid": "<uuid>", "envelopes": [ <sealed envelope>, ... ]}`.
- Limits: at most 200 envelopes and at most 5 MB of body. Otherwise return 413.
- For each envelope, check its shape: `v == 1`, `env["iid"] == iid`, `type` is in `questdb_schema.READING_TYPES`, `kv`, `seq` and `ts` are ints, and `n` and `ct` are strings.
  - If it is bad, list it as rejected, with no publish.
  - Otherwise publish it to `vyana.v1.data.<iid>.<type>` with header `Nats-Msg-Id: <iid>:<seq>` and await the PubAck. Publish concurrently, with a bounded `asyncio.gather`.
  - A PubAck with `duplicate=True` counts as stored, so a retried upload is safe.
- Return `200 {"stored": [seq,...], "rejected": [{"seq": n, "reason": "..."}], "retry": [seq,...]}`.
  - `retry` lists envelopes whose publish failed or timed out. The phone keeps those and tries again.
- The service never decrypts anything. It only checks shape. Decryption stays in the worker.

### `GET /healthz`

- Returns 200 only if NATS is connected **and** stream `VYANA_SEALED` exists. Otherwise 503.
- Both POST endpoints also return 503 while not ready, so a phone never gets a "stored" for data that can't be stored.

### Metrics

Expose Prometheus metrics on port 9103 (env `VYANA_INGEST_METRICS_PORT`) with `common.start_metrics`:

- `vyana_ingest_requests_total{endpoint,code}`
- `vyana_ingest_envelopes_total{result="stored|duplicate|rejected|retry"}`

Use `common.connect("ingest")` for NATS.

## Tests and checks

1. **Unit tests** in `tests/test_ingest.py`: use the framework's test client and fake JetStream publish/ack, with no network. Cover:
   - 401 without a token;
   - 400 for a bad registration;
   - 413 when over the limits;
   - mixed good and bad envelopes, with the right stored, rejected and retry lists;
   - a duplicate PubAck counted as stored;
   - 503 when not ready.
2. **Integration check.** The NATS stack will be up (`./scripts/up.sh`), with the key service and worker running in herdr tab "services".
   - Post a real registration plus a batch built with `vyana_rt.crypto` (`wrap_dek`, `seal_message`) using `httpx` with `verify="certs/ca.pem"`.
   - Confirm the readings appear in QuestDB.
   - Post the same batch again and confirm it is reported as stored, with no duplicate rows.
   - Do **not** start your own key service or worker.
3. **README.** Add a short "HTTPS ingest" subsection to `README.md` with the run command and a curl example. Only add that subsection.
4. **Notes.** Write a summary to `tasks/codex-ingest-notes.md`.

Use `uv run --no-sync`, because the `.venv` is shared.
