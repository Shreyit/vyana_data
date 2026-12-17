# Task for Codex: phone simulator, hourly archiver, dbt models

You are working in `/Users/shreyitsinha/code/vyana_data/realtime`, a uv project (Python 3.12+, `uv run ...`). First read `CONTRACTS.md` (the fixed interfaces) and `../docs/WORKFLOW.md` (the why). Use `vyana_rt/crypto.py` for all crypto and do not change it.

Other people own these files in parallel, so **do not edit them**:

- `vyana_rt/keyservice.py`, `vyana_rt/worker.py`, `vyana_rt/questdb_schema.py`, `vyana_rt/crypto.py`
- `docker-compose.yml`, `infra/**`, `scripts/dev_certs.sh`, `CONTRACTS.md`

If a contract seems wrong, write the issue into `tasks/codex-notes.md` instead of changing it. You may `uv add` a dependency if you really need one.

The stack (NATS with MQTT on 8883/TLS, QuestDB, Grafana) will be running locally on the ports in CONTRACTS.md. The decrypt worker that fills QuestDB is being written in parallel. Until it exists, test against NATS directly, or skip integration tests when the ports are closed.

## 1. `vyana_rt/simulator.py` (entry point `vyana-sim` = `vyana_rt.simulator:main`)

Fake phones that behave exactly as the real app will.

- `--phones N` (default 5). Each phone is a persistent device in `.sim_devices/<iid>.json` storing the iid (uuid4), kv, its DEK (b64; a stand-in for secure storage) and the next seq. Re-running reuses the existing devices. `--reset` deletes them.
- On first run, a phone registers: `wrap_dek(...)` with `consent` randomly chosen from `["core"]`, `["core","ai_local"]` or `["core","ai_local","ai_cloud"]`, published QoS 1 to `vyana/v1/register/<iid>`.
- It then streams sealed containers (QoS 1) to `vyana/v1/data/<iid>/<type>` with realistic per-person physiology:
  - Each person has a baseline resting HR (55–75), HRV (25–90 ms) and so on.
  - Use a circadian pattern, with activity bursts that raise HR and steps and lower HRV.
  - Sleep at night as stage intervals (light, deep, rem and awake cycles of about 90 min).
  - Occasional breathwork or meditation sessions that lower HR and raise HRV.
  - Cadence: hr every 5 s batched every 10 s, hrv every 5 min, spo2 and resp every 1 min, steps per minute, sleep intervals once the night ends, a session at its end.
  - All values stay within the ranges in CONTRACTS.md.
- **Outbox:** each phone keeps unsent containers in a SQLite outbox (`.sim_devices/outbox.sqlite`). A container is deleted only after the PUBACK arrives. On disconnect it keeps generating and queuing, and flushes on reconnect.
- **Modes:**
  - `live` (default): real-time pace.
  - `--speed X`: simulated time runs X× faster.
  - `backfill --days D`: generate the last D days of history as fast as possible (rate-limited so NATS is not flooded). This lets the archiver and dbt have multi-day data.
- **Chaos flags** to exercise server checks, all off by default, each with a stated probability:
  - `--dup-rate`: resend the same container.
  - `--reorder-rate`: hold back and send later.
  - `--tamper-rate`: flip a ciphertext byte.
  - `--offline-every S`: disconnect for a while.
- **Connection:** MQTT 3.1.1 to `localhost:8883` with TLS using CA `certs/ca.pem`, user `phone` / `phone-dev`. Use paho-mqtt 2.x. All of this is configurable by flags or env.
- Log one compact line per batch to stderr, and print a summary on Ctrl+C: sent, acked, queued, by type.

Tests in `tests/test_simulator.py` (pure unit tests, no network):

- Generators stay in range.
- Containers decrypt with `open_message`.
- seq increments.
- Outbox persists and deletes on ack (mock the client).

## 2. `vyana_rt/archiver.py` (entry point `vyana-archive` = `vyana_rt.archiver:main`)

Hourly export from QuestDB to the Parquet lake, as specified in CONTRACTS.md ("Parquet lake").

- Read via QuestDB HTTP `/exp?query=...` (CSV) or PG wire `localhost:8812`.
- Export the tables `vitals`, `steps`, `sleep`, `sessions` and `devices`.
- Only closed hours. Each file is rewritten whole, so a re-run is idempotent.
- Watermark in `lake/_state.json`. `--since` lets you re-export history.
- Modes: `once` (default) and `--every SECONDS` (a simple scheduler loop; Dagster comes later).
- Write with polars or pyarrow, with timestamps as UTC `timestamp[us]`.
- Tests in `tests/test_archiver.py`: hour bucketing, idempotency, watermark (mock the QuestDB fetch).

## 3. `dbt/`: a dbt project over the Parquet lake using DuckDB

- **Tooling:** first try dbt v2 (`dbt-oss` / dbt Fusion, if installable for free here). Otherwise use `dbt-core` + `dbt-duckdb` 1.x, installed with `uv add --group dbt` or run via `uvx`. Record which one you used and why in `tasks/codex-notes.md`.
- `profiles.yml` lives inside `dbt/`, so no `~/.dbt` is needed. The database file is `dbt/vyana.duckdb`. Sources read `../lake/<table>/**/*.parquet` with `read_parquet(..., hive_partitioning=true)`.
- **Models:**
  - `staging/`: `stg_vitals`, `stg_steps`, `stg_sleep`, `stg_sessions`, `stg_devices`. Typed, deduplicated on the dedup keys, with units in column names (`hr_bpm`, `hrv_rmssd_ms` and so on).
  - `marts/`:
    - `fct_daily_user_vitals`: per iid per day, resting HR (low percentile), mean HR, mean HRV, mean SpO2, resp, total steps.
    - `fct_sleep_nights`: per iid per night, total sleep, deep, rem, light, awake minutes and efficiency. A night is assigned to the date it ends, using noon-to-noon windows.
    - `fct_sessions_daily`: count and minutes by kind.
    - `fct_user_features_7d`: rolling 7-day features (HRV trend slope, sleep debt vs 8 h, resting-HR delta vs 28-day baseline). This is what ML and AI will read.
- **Tests:** `not_null`, `unique` on grains, `accepted_values` for stage/kind/metric, and range checks such as hr between 30 and 220.
- **Docs:** every model and column has a description in `schema.yml`. An AI will later read these to understand the data, so write them for that purpose: plain language plus units.
- Add a `run_dbt.sh` that runs `dbt build` from the right directory.

## Done means

- `uv run pytest` passes.
- `uv run vyana-sim --help` works, and `uv run vyana-sim backfill --days 2` plus `uv run vyana-sim --speed 60` run against the local stack.
- The dbt project builds cleanly once the lake has data.
- At the end, write a short summary to `tasks/codex-notes.md`: what you built, how to run it, anything unfinished, and contract issues.
