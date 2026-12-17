# How the Vyana pipeline works

[README](../README.md) · [Test 2 runbook](TEST-2.md) · [Contracts](../CONTRACTS.md)

## From phone to dashboard

| Stage | Component | Responsibility |
| --- | --- | --- |
| Collect and seal | [Simulator](../vyana_rt/simulator.py) and [crypto](../vyana_rt/crypto.py) | Generate readings, compress and encrypt one reading type per batch, and keep unsent batches in a SQLite outbox. A unique install ID and sequence number identify each batch. |
| Send and retain | [NATS configuration](../infra/nats/nats.conf) | Accept MQTT over TLS. JetStream’s `VYANA_SEALED` stream keeps encrypted registrations and batches for replay. |
| Resolve the device key | [Key service](../vyana_rt/keyservice.py) | Hold the organization private key, unwrap installs’ keys, and respond to the worker. JetStream KV stores wrapped keys and revoked install IDs. |
| Validate and write | [Decrypt worker](../vyana_rt/worker.py) and [QuestDB schema](../vyana_rt/questdb_schema.py) | Authenticate each batch, validate its readings, write them through QuestDB’s ingestion API, and acknowledge the JetStream delivery. |
| Publish and visualize | [Live tap](../scripts/live_tap.py) and [Grafana configuration](../infra/grafana/) | Internal NATS subjects carry validated readings. Grafana queries QuestDB for vitals and Prometheus for service metrics. |
| Archive closed hours | [Archiver](../vyana_rt/archiver.py) | Read QuestDB over HTTP, write typed Parquet files by table and UTC hour, and advance a checkpoint. |
| Build analysis tables | [dbt models](../dbt/models/) | Read Parquet, deduplicate by the contract keys, and build daily vitals, sleep nights, daily practices, and seven-day features in DuckDB. |

NATS JetStream holds a sealed message as a unit. A message can contain many readings. QuestDB keeps those readings as queryable rows, with one row per timestamp, device, and metric in `vitals`. Steps, sleep, sessions, and registrations each have their own table and deduplication key.

The **Live vitals** dashboard measures recent device activity from `vitals`. Registration timestamps in `devices` show when a phone enrolled. Sleep and practice queries apply their own time windows and the dashboard’s `iid` filter. Reload the page after adding a device so Grafana refreshes the list behind **All**.

## Local services

| Service | Address | Use |
| --- | --- | --- |
| MQTT over TLS | `localhost:8883` | Phone registration and sealed readings |
| NATS client | `localhost:4222` | Internal service traffic |
| NATS monitor | [localhost:8222/jsz](http://localhost:8222/jsz) | JetStream and backlog information |
| QuestDB | [localhost:9000](http://localhost:9000/) | SQL console, HTTP export, and ingestion |
| QuestDB PGWire | `localhost:8812` | Grafana’s QuestDB data source |
| Grafana | [localhost:3000](http://localhost:3000/) | Live vitals and pipeline health |
| Prometheus | [localhost:9090](http://localhost:9090/) | Scraped worker and key-service metrics |

Docker Compose runs the four infrastructure services. The simulator, key service, worker, archive command, and dbt run on the host.

## Time and storage

- Sensor timestamps are UTC. On a machine in India, add five hours and 30 minutes to a timestamp marked `Z` to read it in IST.
- The archive path is `lake/<table>/date=YYYY-MM-DD/hour=HH.parquet`. Each file represents one closed UTC hour. The archive rewrites whole files during replay and records `next_hour` in `lake/_state.json`.
- The dbt staging views read Parquet. The marts are physical tables in `dbt/vyana.duckdb` and reflect the last successful build.
- For a historical load, use `backfill`. An accelerated live clock eventually runs beyond the worker’s permitted future-timestamp window.

## Operating boundaries

The Compose stack is a local test environment with loopback host ports, development credentials, and a local CA. The [source review](../tasks/codex-review.md) records failure modes found before subsequent hardening work. Verify the current implementation against that review before treating the setup as production-ready.

A phone’s MQTT acknowledgement confirms receipt at the MQTT layer. The test also checked the worker logs and queried QuestDB to establish application delivery. JetStream redelivery and QuestDB upsert deduplication support recovery. The Core NATS live feed is best effort, and replay can deliver the same event again to downstream consumers.

The deletion tool revokes the installation and removes its keys and rows, then rewrites affected Parquet files. Rebuild dbt afterward to refresh the materialized DuckDB tables. The December 17 walkthrough stopped after collecting the pre-delete baseline, so deletion and downstream verification are still pending for that run.
