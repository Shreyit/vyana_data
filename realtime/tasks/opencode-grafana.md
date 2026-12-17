# Small task: Grafana provisioning

Work only inside `/Users/shreyitsinha/code/vyana_data/realtime/infra/grafana/`. Read `../../CONTRACTS.md` for table and column names and metric names. Do not edit any other file.

Create Grafana provisioning files. Grafana is mounted as follows (docker compose):

- `infra/grafana/provisioning` → `/etc/grafana/provisioning`
- `infra/grafana/dashboards` → `/var/lib/grafana/dashboards`

Files to create:

1. `provisioning/datasources/datasources.yml` with two datasources:
   - **QuestDB**: type `grafana-postgresql-datasource`, uid `questdb`, url `questdb:8812`, database `qdb`, user `admin`, secureJsonData password `quest`, `sslmode: disable`, `postgresVersion: 1200`, `timescaledb: false`.
   - **Prometheus**: type `prometheus`, uid `prometheus`, url `http://prometheus:9090`, isDefault false.
2. `provisioning/dashboards/dashboards.yml`: a file provider loading `/var/lib/grafana/dashboards`, folder "Vyana".
3. `dashboards/live-vitals.json`: title "Vyana – Live vitals", uid `vyana-live`, refresh 5s, time range last 15 minutes.
   - A template variable `iid` from the query `SELECT DISTINCT iid FROM vitals`, with "All" allowed.
   - Panels, using QuestDB SQL with `$__timeFilter(ts)` and `SAMPLE BY $__interval` style aggregation. QuestDB supports `SAMPLE BY 10s`, so write queries like `SELECT ts AS time, avg(value) AS bpm FROM vitals WHERE metric='hr' AND iid IN ($iid) AND $__timeFilter(ts) SAMPLE BY 10s`:
     - Heart rate time series per iid.
     - HRV time series.
     - SpO2.
     - Steps per minute (bar chart).
     - Stat panel: active devices in the last 5 min.
     - Table: latest sessions.
     - Table: last night's sleep stages.
4. `dashboards/pipeline-health.json`: title "Vyana – Pipeline health", uid `vyana-pipeline`, refresh 10s. Panels from Prometheus:
   - `rate(vyana_messages_total[1m])` by result.
   - `rate(vyana_reject_total[5m])` by reason.
   - p50/p95 of `vyana_e2e_latency_seconds` via `histogram_quantile`.
   - `rate(vyana_readings_written_total[1m])` by table.
   - `vyana_keys_registered_total`.

All JSON must be valid (check with `python3 -m json.tool`). Use schemaVersion 39 and datasource refs by uid (`{"type":"grafana-postgresql-datasource","uid":"questdb"}`). Reply "DONE" with the list of files when finished.
