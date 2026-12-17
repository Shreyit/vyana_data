# Simulator, archiver, and dbt

## Progress

- Read the brief, contracts, and workflow. Built the simulator against the existing crypto helpers, with persistent device identities, registration acknowledgements, and a SQLite outbox.
- Verified the default two-day backfill over local TLS MQTT. NATS acknowledged all 1,461 publishes, including five registrations, and the outbox drained. A six-second live run at 60× received all 275 acknowledgements and printed its summary on Ctrl+C. A separate chaos run exercised reconnects, duplicates, and delayed sends.
- Verified the QuestDB export and explicit replay over the live data. A fresh archive exported 49 populated closed hours to 245 Parquet files. An immediate rerun exported zero hours. The timestamp columns use UTC microseconds.
- Ran the full Python suite with the shared environment in no-sync mode. All 24 tests passed. Ran dbt against the exported lake. All nine models and 50 data tests passed.

## Final summary

The simulator generates seven reading types using per-install physiology and a simulated UTC clock. The phones share one MQTT connection and keep separate identities, sequence numbers, and registration state within the outbox. The archiver rewrites complete hourly partitions under `lake/` and advances its watermark after successful exports. Scheduled runs revisit the previous 12 closed hours to pick up late arrivals, including overnight sleep stages. Use `--since` for older arrivals or historical replay.

dbt publishes typed, deduplicated staging views and tables for daily vitals, sleep nights, daily practices, and seven-day features. Model and column descriptions are in `dbt/models/schema.yml`. The runner uses dbt Core 1.11.11 and dbt DuckDB 1.12.0 via `uvx` on Python 3.12. The dbt OSS package attempt timed out. The native Fusion 2.0.20 binary launched but the build failed when it tried to create its lease cache under `~/.dbt`, which is outside the writable workspace. The v1 pair ran successfully in isolation and wrote `dbt/vyana.duckdb`.

Run from `realtime/` with the local NATS and QuestDB stack already running.

```sh
uv run --no-sync pytest
uv run --no-sync vyana-sim --help
uv run --no-sync vyana-sim backfill --days 2
uv run --no-sync vyana-sim --speed 60
uv run --no-sync vyana-archive
uv run --no-sync vyana-archive --every 3600
uv run --no-sync vyana-archive --since 2026-12-14
./run_dbt.sh
```

For a separate archive location, use `vyana-archive --lake` and set `VYANA_LAKE_DIR` to its absolute path when running dbt.

## Contract observations

- The decrypt worker currently drops readings more than ten minutes ahead of wall time. A sustained 60× live run passes that limit after roughly ten seconds of wall time. The simulator keeps the requested speed and the short integration run stayed within the worker's window.
- QuestDB contained older device registrations dated at the Unix epoch. The key service uses epoch zero for key records missing `registered_at`. The archiver preserves that occupied hour and skips the empty decades between it and current readings.
- Fresh registrations belong to the open hour until it closes. Historical backfill changes reading timestamps while registration and sealing timestamps use wall time.

All requested deliverables and integration checks are complete.

> Update 2026-12-17: dbt 1.11 has been removed. The project now uses open-source dbt v2 only (dbt-oss 2.0.15 via `brew install dbt-labs/dbt/dbt-core`); see ../README.md.
