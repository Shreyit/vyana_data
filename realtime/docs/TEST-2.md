# Test 2 runbook

[README](../README.md) · [Architecture](ARCHITECTURE.md) · [Publish the project](PUBLISH.md)

This walkthrough checks a clean local start, encrypted live ingestion, historical backfill, Parquet export, dbt, and worker recovery. Device deletion is a separate destructive test at the end. Run the commands yourself in the indicated terminal panes.

![Test 2 flow and checkpoints](assets/test-flow.svg)

## 1. Start Docker and prepare the stack

On macOS, open Docker Desktop and wait for the engine. On another platform, start your Docker service and use the same readiness check.

```sh
open -a Docker
until docker info >/dev/null 2>&1; do
  sleep 2
done
echo "Docker ready"
```

`open -a` launches the macOS application. The loop retries `docker info` every two seconds until the Docker Engine responds. The redirections keep startup errors out of the terminal during the wait. If it keeps waiting, press Ctrl+C and run `docker info` on its own to see the error.

### Optional clean reset

Use this only for a disposable local test. `--wipe` deletes the NATS, QuestDB, and Grafana volumes. The following `rm` deletes the listed local test files. Stop any old host service processes with Ctrl+C in their respective panes first.

```zsh
cd ~/code/vyana_data/realtime
./scripts/down.sh --wipe
rm -rf -- lake .sim_devices*(N) dbt/vyana.duckdb dbt/vyana.duckdb.wal forget_audit.log
```

In zsh, `.sim_devices*(N)` matches the default and named simulator profiles and quietly handles an empty match. In other shells, list the simulator directories explicitly. For default and backfill profiles, use `.sim_devices .sim_devices_history` in place of the zsh pattern.

### Boot the services

From `realtime/`, run:

```sh
./scripts/up.sh --sealed --infra
export UV_ENV_FILE=.env   # in every terminal: gives the commands below the generated passwords
```

The script prepares local certificates and dev keys, starts the Compose services, waits for their endpoints, and runs the bootstrap that creates the NATS stream, KV buckets, and QuestDB tables. Look for `Stack is up`. Successful bootstrap also runs through `uv`, so the following commands can use `--no-sync` to reuse that environment.

## 2. Start live ingestion

Open three terminal panes or tabs. Each should be in `realtime/`, which you can confirm with `pwd`.

| Pane | Command | What to look for |
| --- | --- | --- |
| Key service | `uv run --no-sync vyana-keyservice` | `key service ready`. After a reset, zero loaded keys is expected. |
| Worker | `uv run --no-sync vyana-worker` | `worker ready (sealed mode)`. Before the simulator starts, the counters stay at zero. |
| Simulator | `uv run --no-sync vyana-sim --phones 5` | Five registrations in the key-service pane and `ok` counts above zero in the worker pane. |

`uv run` runs the selected program inside the project environment. `--phones 5` starts five simulated devices. Their heart-rate samples arrive every five simulated seconds, typically with two samples in each ten-second batch. Worker counters count batches.

In the [QuestDB SQL console](http://localhost:9000/):

```sql
SELECT ts, iid, value AS hr_bpm
FROM vitals
WHERE metric = 'hr'
ORDER BY ts DESC
LIMIT 15
```

Run it twice about ten seconds apart. The newest timestamp should advance. `ts` is the reading time, `iid` is the device ID, and `hr_bpm` is the reading in beats per minute.

Open [Grafana](http://localhost:3000/) with user `admin` and `VYANA_GRAFANA_PASSWORD` from `.env`. In **Dashboards → Vyana**, open **Live vitals** and **Pipeline health**. Both should populate while the simulator runs. A rejection-by-reason panel can show **No data** before a rejection series exists.

## 3. Backfill two days of history

In a spare terminal pane, still in `realtime/`, run:

```sh
uv run --no-sync vyana-sim --phones 1 --device-dir .sim_devices_history backfill --days 2
```

`--device-dir` keeps the backfill phone separate from the five live phones. `backfill --days 2` generates historical timestamps without waiting two days. The process exits after sending the batches. Look for equal `sent` and `acked` totals and `queued: 0`. This run reported 293 sent and acknowledged. Wait for the worker’s counts to settle back to live cadence.

In QuestDB, verify the historical interval tables:

```sql
SELECT count() FROM sleep
```

```sql
SELECT count() FROM sessions
```

This run showed 56 stage intervals and two completed sessions. Actual counts can differ. If Grafana’s history panels are empty, reload the page to refresh the `iid` dropdown, or select the backfill phone explicitly. The active-device panel may temporarily show six while the backfill’s most recent readings are inside the five-minute window.

## 4. Export and inspect the archive

In the spare pane:

```sh
uv run --no-sync vyana-archive
ls lake
find lake -type f -name '*.parquet' | head -10
cat lake/_state.json
```

The archive command exports rows in closed UTC hours. The December 17 run reported `archive closed_hours=48 lake=lake`. `find` locates the files and `head` limits the output. `next_hour` is the first hour beyond the archive watermark. During that run it was `2026-12-17T12:00:00.000000Z`, or 17:30 IST. The archive had finished hours before that boundary.

An immediate rerun can report zero newly exported hours. To replay older partitions after late ingestion, pass an explicit date, for example `uv run --no-sync vyana-archive --since 2026-12-15`. The archive writes whole hour files on replay.

## 5. Read the archive and live views accordingly

Use QuestDB and Grafana for readings from the open hour. Use the lake for durable hourly files that have already closed. The live phones in the walkthrough enrolled after the archive checkpoint, so the historical build initially contained the backfill phone’s readings.

## 6. Build and query the analysis tables

The runner expects the open-source dbt v2 binary. On macOS, the project’s install instructions are:

```sh
brew tap dbt-labs/dbt
brew install dbt-labs/dbt/dbt-core
dbt --version
```

`brew tap` makes the publisher’s Homebrew formulas available. `dbt --version` should identify the executable as `dbt-oss`. The walkthrough used version 2.0.15. If the binary is installed under a different path, set `DBT_BIN` when running the script.

```sh
./run_dbt.sh
```

The script uses the local profile under `dbt/`. Expect five staging views, four analysis tables, and 50 tests. The recorded build had **59 total, 59 success**. Query a physical table using DuckDB in read-only mode:

```sh
uv run --no-sync python - <<'PY'
import duckdb

with duckdb.connect("dbt/vyana.duckdb", read_only=True) as db:
    db.sql("""
        SELECT day, iid, round(mean_hr_bpm, 1) AS avg_hr_bpm, total_steps
        FROM main.fct_daily_user_vitals
        ORDER BY day DESC, iid
        LIMIT 8
    """).show()
PY
```

`python -` reads its program from standard input. `<<'PY'` feeds it the block up to the closing `PY`. The query returns one row per device and UTC day. A rolling 48-hour backfill can span parts of three calendar dates.

## 7. Verify worker restart and catch-up

1. Leave Docker, the key service, and the live simulator running.
2. Press Ctrl+C in the worker pane. Wait for its prompt. A NATS drain timeout was seen during the walkthrough, and the worker recovered on restart.
3. Keep the worker down for at least 40 seconds while live phones continue sending.
4. Restart it in the same pane with `uv run --no-sync vyana-worker`. Expect an initial burst and then the usual live cadence. The walkthrough showed `ok=95` followed by `ok=5`.
5. Verify actual QuestDB rows across the interruption. Substitute your own UTC stop and restart window. These are the timestamps used for the recorded run:

```sql
SELECT ts, count() AS readings, count_distinct(iid) AS phones
FROM vitals
WHERE metric = 'hr'
  AND ts >= '2026-12-17T12:54:45.000000Z'
  AND ts <  '2026-12-17T12:56:40.000000Z'
GROUP BY ts
ORDER BY ts
```

For five live devices and five-second sampling, expect 23 timestamps in that window with five readings from five distinct phones at each timestamp. Count the timestamps as well as checking the values, because a completely missing timestamp would have no result row. This is a worker restart test. Docker and JetStream stay up throughout.

## 8. Verify deletion of a disposable test device

**Pending in the recorded Test 2 run.** The one-off backfill phone `5c12e562-ea15-4136-9b7b-c3e0a9c1d202` had **40,896** vital rows before deletion. Discover your own disposable phone’s ID from the key service log or the database when reproducing the test.

1. In QuestDB, record counts for the target and at least one unrelated phone. For the recorded run, the target count was:

   ```sql
   SELECT count() AS vitals_before
   FROM vitals
   WHERE iid = '5c12e562-ea15-4136-9b7b-c3e0a9c1d202'
   ```

2. Keep the key service and worker running so the delete tool can talk to them. Finish any archive or dbt job. To verify a dbt rebuild with surviving data, first archive a closed hour with another device’s readings and confirm those rows are present in the lake. In the recorded run, the initial archive only contained the backfill device’s historical vitals.
3. When ready to permanently remove the disposable installation, run the Python module. Use the confirmed target ID for your run:

   ```sh
   target_iid='5c12e562-ea15-4136-9b7b-c3e0a9c1d202'
   uv run --no-sync python -m vyana_rt.forget "$target_iid"
   ```

   `python -m` runs the module’s command-line entry point. It reports key versions removed, QuestDB rows removed by table, and Parquet files changed. The audit line goes to `forget_audit.log`. If the operation reports an interrupted table swap, inspect the retained table before retrying.

4. Repeat the QuestDB count for the target and check `steps`, `sleep`, `sessions`, and `devices` as well. Expect zero target rows and continued ingestion for the live phones.
5. Check that remaining files contain no target rows:

   ```sh
   uv run --no-sync python - "$target_iid" <<'PY'
   import sys
   from pathlib import Path
   import pyarrow.parquet as pq

   target = sys.argv[1]
   remaining = 0
   for path in Path("lake").rglob("*.parquet"):
       for batch in pq.ParquetFile(path).iter_batches(columns=["iid"]):
           remaining += batch.column(0).to_pylist().count(target)
   print(f"Target rows remaining in Parquet: {remaining}")
   PY
   ```

6. Run `./run_dbt.sh` again once the remaining lake has data. Check that the target is absent from the rebuilt marts. If the lake only held the deleted device’s data, the runner may stop on an empty vitals lake. In that case the old DuckDB file still needs to be removed or replaced before the deletion check can pass.

## Additional local checks and shutdown

```sh
uv run --no-sync pytest -q
uv run --no-sync python scripts/e2e_report.py
uv run --no-sync python scripts/check_dashboards.py
```

The first command runs the Python tests. The second reads the local services and checks freshness and duplicate rows. The third checks the provisioned dashboard queries. Keep downloaded Grafana backup JSON outside the provisioning folder so it does not get treated as a dashboard definition.

When you finish, stop the simulator, worker, and key service with Ctrl+C in their own panes. Run `./scripts/down.sh` to stop the containers and keep their volumes.
