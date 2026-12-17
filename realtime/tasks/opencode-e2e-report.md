# Small task: end-to-end check report

Create exactly one file: `scripts/e2e_report.py`. Do not edit any other file.

A CLI (`uv run python scripts/e2e_report.py`) that prints a plain-text health report of the running local pipeline. Read `CONTRACTS.md` and `vyana_rt/common.py` first. Use httpx against QuestDB `GET http://localhost:9000/exec?query=...` (the JSON response has `columns` and `dataset`) and Prometheus `GET http://localhost:9090/api/v1/query?query=...`. Use nats-py via `vyana_rt.common.connect` for stream info.

Sections:

1. **NATS:** VYANA_SEALED message count and bytes; consumers `keyservice` and `decrypt-worker` with pending and ack-pending counts (`js.consumer_info`).
2. **QuestDB:**
   - Per table (vitals, steps, sleep, sessions, devices): row count, distinct iid, min/max ts.
   - Vitals broken down by metric.
3. **Duplicate check:**
   - For vitals: `SELECT count() FROM (SELECT ts, iid, metric, count() c FROM vitals GROUP BY ts, iid, metric) WHERE c > 1`.
   - The same for steps, sleep and sessions on (ts, iid).
   - Print PASS if 0, otherwise FAIL.
4. **Freshness:** seconds since the newest `received_at` in vitals. PASS if < 60 s.
5. **Prometheus:**
   - `sum by (result) (vyana_messages_total)`.
   - `sum by (reason) (vyana_reject_total)`.
   - p50 and p95 of `vyana_e2e_latency_seconds` over 5m via `histogram_quantile`.
   - `vyana_keys_registered_total`.
6. **Consent:** count of devices by consent string.

Every section must handle its service being down: print "unavailable: <error>" and continue. Exit code 0 if all PASS checks pass, otherwise 1. Keep it under 200 lines and use no new dependencies.

Check that it runs with `--help` and once against whatever is up. Reply "DONE".
