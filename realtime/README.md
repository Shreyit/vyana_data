# Vyana real-time data pipeline

A self-hosted server for ring data: one Docker Compose package that runs on a home computer or a cloud server. The phone pairs with a QR code and sends readings over HTTPS. The server queues them in NATS JetStream, validates them, and writes time-series rows to QuestDB. Grafana shows live data and pipeline metrics. Parquet, dbt, and DuckDB provide the historical analysis path.

![Animated workflow from simulated phones to live and historical data](docs/assets/workflow.svg)

- [Install guide](../docs/INSTALL.md) for people running their own server.
- [Phone test](../docs/PHONE_TEST.md) covers a real ring and a debug app build.
- [Test 2 runbook](docs/TEST-2.md) covers the reset, commands, expected output, and verification queries.
- [Architecture and operating notes](docs/ARCHITECTURE.md) explain the tools and system boundaries.
- [Encryption and decryption](docs/ENCRYPTION.md) shows how a phone registers its key and how the worker opens a sealed batch.
- [First GitHub push](docs/PUBLISH.md) covers staging, committing, and creating a public remote.
- [Contracts](CONTRACTS.md), [stack inventory](../docs/STACK.md), and [workflow rationale](../docs/WORKFLOW.md) provide the design references.

## Quick start

You need only Docker with Compose. From this folder:

```sh
docker compose run --rm setup          # writes .env (random passwords, upload token) and a certificate
docker compose up -d                   # start; add --build after a `git pull`
docker compose run --rm setup pair     # QR code for the phone
```

Then open [Grafana](http://localhost:3000/) (`admin`, password in `.env`) and choose **Dashboards → Vyana**, or [QuestDB](http://localhost:9000/) for raw readings. Only HTTPS port 8443 is open to the network. Set `VYANA_BIND=127.0.0.1` in `.env` to close that too.

### Before testing with a real phone

A fresh install is ready as is. If this folder ran the earlier test setup (`up.sh` with the dev certificates), do this once first:

1. `docker compose run --rm setup --force`: replaces the old dev certificate, whose key other users on the computer can read. It also issues a new upload token, so pair any phones again.
2. Set `VYANA_BIND=0.0.0.0` in `.env` so the phone can reach port 8443 on this computer.
3. `docker compose up -d --force-recreate`, then `docker compose run --rm setup pair` and scan the code.

The full phone steps are in the [phone test](../docs/PHONE_TEST.md).

### Modes

| `VYANA_MODE` | On the way to the server | On the server | Extra parts |
| --- | --- | --- | --- |
| `plain` (default) | HTTPS | Readable: use disk encryption | None |
| `sealed` | HTTPS, plus encryption by the phone | The queue stays encrypted, QuestDB is readable | Key service and org key |

A server keeps the mode it was set up with, and each mode refuses the other's uploads.

### Real ring data (PRANA)

`vyana-replay` plays a real ring history through the path the app will use: convert with `vyana_rt/ring_adapter.py`, apply the watermark, upload in batches, and keep only what the server confirms. Its input is the app's own capture, `vyana_app/test/fixtures_real_history.json`.

```sh
FILE=../../vyana_app/test/fixtures_real_history.json
uv run vyana-replay $FILE --pair 'vyana://pair?u=...'                               # first sync: 2,219 readings
uv run vyana-replay $FILE --pair 'vyana://pair?u=...'                               # re-sync: only the 2-day window
uv run vyana-replay $FILE --pair 'vyana://pair?u=...' --name ring2 --shift-to-now   # for live dashboards
```

How the ring maps to the pipeline, and every discrepancy found, is in [`../docs/APP_INTEGRATION.md`](../docs/APP_INTEGRATION.md). The Dart version for the app is in [`../app_bridge`](../app_bridge).

### Test it yourself

About 10 minutes, on one computer, using the real ring capture. No phone is needed.

1. **Check the stack is up:** `docker compose ps`. All 7 services should say "Up". If not, run `docker compose up -d`.
2. **Get a pairing code for this computer:**
   ```sh
   docker compose run --rm setup pair --host 127.0.0.1
   ```
   Copy the `vyana://pair?u=...` line it prints. It works as the upload password.
3. **Send the capture the way the app would.** Keep the single quotes, or the shell splits the code at each `&`:
   ```sh
   FILE=../../vyana_app/test/fixtures_real_history.json
   uv run vyana-replay $FILE --name mytest --pair 'vyana://pair?u=...'
   ```
   Expect `readings_sent: 2220`, `containers: 10`, `stored: 10`, `rejected_by_ingest: 0`.
4. **Run the same command again.** Only the last 2 days are sent again (about 105 readings), and `stored` still equals `containers`.
5. **Check for duplicates.** In [QuestDB](http://localhost:9000/), with the `iid` from step 3:
   ```sql
   select count() from vitals where iid = '<iid>';
   ```
   Do the same for `sleep`, `steps`, `blood_pressure` and `biomarkers`. Expect 1,153, 598, 271, 263 and 446, the same after step 4 as before it.
6. **Check a wrong code is refused.** Change the `t=` part of the code and run step 3 with `--name badtoken`. It fails with `401 Unauthorized`. Delete `.replay/badtoken.json` afterwards.
7. **Optional, check deletion:** `docker compose run --rm forget <iid>`. That install's rows are deleted and later uploads from it are refused. This can't be undone.

What the replay output means:

| Field | Meaning |
| --- | --- |
| `iid` | The install ID. Every row in the database carries it |
| `registered_now` | Always `false` in plain mode, which has no key registration |
| `readings_in_ring_buffer` | Everything the ring returned. The ring always returns its whole memory |
| `readings_sent` | What was uploaded: new readings plus 1 record about the ring |
| `sent_by_type` | Count for each kind of reading |
| `skipped_on_phone` | Values dropped before upload, such as a breathing rate of 0, which means "not measured" |
| `containers` | Batches of up to 500 readings |
| `stored` / `rejected_by_ingest` | Batches the server saved / refused |
| `still_pending` / `retried` | Batches still waiting / sent again after an error |

The replay keeps its position (the watermark) in `.replay/<name>.json`. Delete that file, or use a new `--name`, to start over as a new install. To see the data on the Grafana dashboards as if it were live, add `--shift-to-now` with a new `--name`. To test from a phone on the same Wi-Fi, see the [phone test](../docs/PHONE_TEST.md).

### Live simulation

The capture above is real ring data, but it is one snapshot: no time passes. `vyana-live` adds time. It simulates a ring that keeps measuring and a phone that syncs on a timer, and sends everything through the same path as the app to the real server.

```sh
PAIR='vyana://pair?u=...'
uv run vyana-live --pair "$PAIR" --name sim1 --days 1 --speed 300 --measure-every 5m
```

- `--days 1 --speed 300`: start 1 day ago and run 300 times faster (a day in about 5 minutes), then carry on in real time.
- `--measure-every 5m`: how often the ring measures. Leave it out for 30 minutes, as the real ring.
- `--sync-every 5m`: how often the phone syncs (default 5 minutes, the app's shortest setting).
- `--offline 6h:3h`: the phone is out of range 6 hours into the run, for 3 hours.
- Use a new `--name` for each run. Press Ctrl+C to stop; it prints the totals and the `iid`.

Each line is one sync, for example `sent 134 (...) stored 9/9 rejected 0 in 30 ms`. The first sync sends the ring's whole memory (7 days).

What the simulation checks and the capture can't:

| Check | How to see it |
| --- | --- |
| Data keeps arriving at each sync | `select count() from vitals where iid = '<iid>'` goes up every 5 minutes |
| Re-sent sleep and steps are not stored twice | The duplicate query in step 5 stays empty |
| Delay from measurement to server | `select ts, received_at from vitals where iid = '<iid>' and metric = 'hr' order by ts desc`: at most one sync interval |
| The current half hour's steps are updated, not added | The newest `steps` row keeps its `ts` while `count` rises |
| Night: no steps, sleep arrives after waking | Lines start with `asleep`; sleep rows appear on the first sync after |
| Phone offline, then catching up | With `--offline`, the gap fills in on the first sync back |

What it doesn't check: the values are generated, not from a ring, so they say nothing about real readings, Bluetooth or the app on a phone. Use the capture for real data and a phone for the app.


### Development

Tools on the host read the generated passwords from `.env`. Set this once per terminal:

```sh
export UV_ENV_FILE=.env
```

| Task | Command |
| --- | --- |
| Set up, build, start and wait until healthy | `./scripts/up.sh` |
| Infrastructure only, Python services on the host | `./scripts/up.sh --infra`, then `uv run vyana-worker` and `uv run vyana-ingest` |
| Sealed-mode server with dev keys (in its own copy of the folder) | `./scripts/up.sh --sealed` |
| Simulated phones over MQTT (sealed mode only) | `uv run vyana-sim --phones 5` |
| Stop | `./scripts/down.sh` (`--wipe` also deletes the data) |
| Tests | `uv run pytest` |

The historical build also needs [open-source dbt v2](docs/TEST-2.md#6-build-and-query-the-analysis-tables).

## Sealed mode: how readings are encrypted and decrypted

This applies only to a server set up with `VYANA_MODE=sealed`, which is in development.

| Step | Method | What happens |
| --- | --- | --- |
| **Register the phone** | X25519 → HKDF-SHA256 → AES-256-GCM | The phone creates a random device encryption key. It uses the organization's public key and an ephemeral X25519 key to derive a temporary wrapping key, then encrypts the device key. The key service uses the organization's private key to derive the same wrapping key and open the registration. |
| **Send a batch** | JSON → gzip → AES-256-GCM → MQTT over TLS | The phone compresses a batch and encrypts it with the device key and a fresh nonce. The device ID, key version, sequence number, reading type, and sealing time stay readable in the envelope and are authenticated during decryption. JetStream stores the encrypted batch. |
| **Read the batch** | AES-GCM verification → decompress → validate → QuestDB | The worker fetches the device key and checks the authentication tag. If the ciphertext or authenticated header changed, the check fails. After a successful check, the worker decompresses the JSON, validates the readings, and writes them to QuestDB. |

## Test 2 at a glance

![Animated Test 2 sequence from clean start through worker recovery and pending deletion](docs/assets/test-flow.svg)

| Check | Observed result |
| --- | --- |
| Start clean and stream live | Five simulated phones registered. QuestDB showed readings every five seconds, and Grafana showed vitals and pipeline metrics. |
| Generate two days of history | One additional simulated phone sent 293 MQTT messages. All 293 were acknowledged and its outbox was empty. QuestDB showed 56 sleep-stage intervals and two practice sessions. |
| Export and build | The archiver exported 48 closed UTC hours. dbt-oss 2.0.15 built nine models and passed 50 data tests. |
| Restart the worker | The worker processed 95 batches in its first ten-second log window after restart, then returned to live cadence. The QuestDB check showed five readings from five phones at each reported heart-rate timestamp. |
| Verify device deletion | Pending. The backfill device had **40,896** vital rows before deletion. |

## Screens from the run

**Live vitals** shows heart rate, HRV, oxygen saturation, steps, and historical sleep and practice records. The active count briefly included the backfill phone because it had readings in the last five minutes.

![Grafana Live vitals with six recent devices and populated sleep and practice panels](docs/assets/grafana-live-vitals.png)

**QuestDB** shows the individual rows behind the charts. `iid` identifies a simulated installation, and timestamps ending in `Z` use UTC.

![QuestDB showing five simulated devices sampled at each of two timestamps five seconds apart](docs/assets/questdb-vitals.png)

## Repository layout

```text
vyana_data/
├── crypto_poc/                  Dart and Python encryption interoperability
├── docs/                        Stack inventory and workflow rationale
└── realtime/
    ├── CONTRACTS.md             Topics, payloads, ports and table schemas
    ├── docker-compose.yml       The whole server; setup, pairing, forget, backup
    ├── vyana_rt/                Ingest, worker, setup, archive, deletion, simulator, key service
    ├── infra/                   Broker, dashboards, metrics and Caddy configuration
    ├── scripts/                 Startup, shutdown, live tap and diagnostics
    ├── dbt/                     SQL models, source declarations and tests
    ├── run_dbt.sh               Builds the DuckDB analysis database
    ├── tests/                   Python unit tests
    ├── tasks/                   Implementation notes and review history
    └── docs/
        ├── TEST-2.md             Full reproducible test
        ├── ARCHITECTURE.md      Pipeline and operational details
        ├── PUBLISH.md           First GitHub push
        └── assets/              Workflow maps and test screenshots
```

Sealed mode uses development keys. See [operating boundaries](docs/ARCHITECTURE.md#operating-boundaries) before adapting it for real user data.
