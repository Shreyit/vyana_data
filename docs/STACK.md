# Vyana Data Pipeline: Steps, Tools and Stack

What happens to a health reading from the phone to dashboards, analysis and (later) AI, which tools do each job, and why we picked them. Every tool is free and open source, and everything runs on one laptop for testing.

```
Phone ─▶ lock it ─▶ send it ─▶ store the locked copy ─▶ unlock + check ─▶ live database ─▶ dashboards
                                                              │                 │
                                                              ▼                 ▼
                                                        live feed        hourly files ─▶ clean tables ─▶ ML / AI
                                                     (alerts / AI)
```

---

## Step 0: The workbench (running everything locally)

Before any data moves, we need a way to start all the server tools the same way on any machine, and a reliable way to run our Python code.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **Docker + Docker Compose** | Runs programs in isolated "containers" | Starts NATS, QuestDB, Grafana and Prometheus with one command (`./scripts/up.sh`) | Same setup on every laptop or server, nothing installed system-wide, easy to wipe and restart |
| **uv** | Fast Python project and package manager | Installs our Python libraries and runs our programs (`uv run …`) | Much faster than pip, locks exact versions so everyone runs the same code |
| **Python 3.12+** | Programming language | All server-side code: key service, worker, simulator, archiver, tests | Best ecosystem for data, encryption and ML |
| **OpenSSL** | Standard encryption toolkit | Makes the local test certificates for the encrypted connection | Built into every Mac and Linux machine |

Files: `realtime/docker-compose.yml`, `realtime/scripts/up.sh`, `realtime/scripts/down.sh`, `realtime/scripts/dev_certs.sh`.

---

## Step 1: On the phone, lock every reading

When a user agrees to share data, the phone creates its own secret key. It locks that key with our server's public key and sends it once. After that, every small batch of readings (heart rate, HRV, SpO2, breathing, steps, sleep, practice sessions) is compressed, locked with the phone's key, labelled with a sequence number, and put in a local "outbox" queue until it is safely delivered.

```
reading → bundle → compress → lock with device key → add label (who, which type, sequence no., time) → outbox
```

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **X25519** | Key-exchange method | Locks the phone's key so only our server can unlock it | Modern, fast, standard (also used by TLS and Signal) |
| **HKDF-SHA256** | Key-derivation method | Turns the shared secret into a proper encryption key | Standard companion to X25519 (the HPKE pattern, RFC 9180) |
| **AES-256-GCM** | Encryption method | Locks every batch, and detects any change to the content or its label | Very fast on phones, built-in tamper detection |
| **gzip** | Compression | Shrinks readings before locking | Less mobile data and battery |
| **Dart `cryptography` package** | Encryption library for Flutter | The phone-side implementation | Works in the Vyana Flutter app |
| **Python `cryptography` library** | Encryption library | The server side, and the fake phones in testing | Widely audited, the standard in Python |
| **flutter_secure_storage** (in the real app) | Phone's protected key store | Keeps the device key safe on the phone | Uses iOS Keychain and Android Keystore |
| **SQLite outbox** (in the simulator; the app will do the same) | Small on-device database | Holds unsent batches until the server confirms them | Nothing is lost when the phone is offline |

Files: `crypto_poc/` (spec and Dart↔Python proof), `realtime/vyana_rt/crypto.py`, `realtime/vyana_rt/simulator.py`.

---

## Step 2: Send it to the server

The phone keeps a lightweight connection to our server and pushes batches as soon as they are ready. The connection itself is also encrypted, so even the labels are hidden from the network.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **MQTT** | Messaging format designed for phones and sensors | Carries locked batches from phone to server, with delivery confirmation | Tiny overhead, auto-reconnect, built for unreliable mobile networks |
| **TLS 1.3** | Encrypted connection (the "https" lock) | Second layer of protection on top of our own locking | Hides who is sending what and when |
| **paho-mqtt** | Python MQTT library | Used by the fake phones in testing | The standard MQTT client |

Future change (production list): an HTTPS upload endpoint as well, because iOS allows background uploads over HTTPS but not long-lived MQTT connections.

---

## Step 3: Receive and store the locked copy first

The first thing the server does is save each message exactly as it arrived, still locked. Only then does it tell the phone "received". Processing happens afterwards, so a crash or redeploy never loses data, and history can be replayed if we fix a bug later.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **NATS** | Lightweight message server | Accepts phone connections (it speaks MQTT natively) and routes messages internally | One small program does receiving and routing; Apache-2.0 |
| **NATS JetStream** | NATS's built-in storage | Keeps every locked message for 30 days (`VYANA_SEALED`) | Lets processing restart or replay without loss; a stolen copy is useless because it is locked |
| **JetStream key-value buckets** | Small stored lookup tables | `VYANA_KEYS` (locked device keys), `VYANA_REVOKED` (deleted users) | No extra database needed |
| **NATS permissions** | Access rules | Phones may only send; they cannot read anything | Limits what a stolen phone login can do |

Files: `realtime/infra/nats/nats.conf`, `realtime/vyana_rt/common.py`.

---

## Step 4: The key service, the only part holding the master key

A small separate program holds the server's private key. It unlocks each phone's key when the phone registers, answers "give me the key for device X" from the processing worker, and handles deletion by destroying a user's keys. Keeping this in one small program means only one place can ever unlock anything.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **Our Python key service** | Custom program | Unlocks and holds device keys; rejects duplicate or forged keys; records consent; deletes users | Smallest possible "sensitive" part |
| **nats-py** | Python NATS library | Talks to NATS and JetStream | Official client |
| **prometheus-client** | Metrics library | Reports keys registered and rejections | Feeds the health dashboard |

Rules it enforces:
- The first key for a device wins, so nobody can swap in their own.
- A deleted device can never come back.
- Consent values must be valid.

File: `realtime/vyana_rt/keyservice.py`.

---

## Step 5: The decrypt worker unlocks, checks and saves

The worker takes each locked message, gets the right key, and unlocks it. Unlocking also proves the message was not changed and its label was not swapped. It then drops repeats, checks every value is realistic (for example, heart rate 30–220), saves the readings, and publishes them on the live feed. It marks a message "done" only after it is safely saved.

```
locked message → label matches? → get key → unlock (tamper check) → seen before? → values realistic? → save → live feed → done
```

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **Our Python worker** | Custom program | All the checks above | Keeps the rules in one readable place |
| **QuestDB Python client** | Database library | Fast bulk writing into QuestDB | Official, efficient |
| **prometheus-client** | Metrics library | Messages ok/rejected/retried, delay from phone to database | Feeds the health dashboard |

Files: `realtime/vyana_rt/worker.py`, `realtime/vyana_rt/questdb_schema.py`.

---

## Step 6: The live database (the "right now" view)

Unlocked readings go into a database built for time-stamped data, so questions like "last 30 minutes of heart rate for this user" are instant.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **QuestDB** | Time-series database with SQL | Tables `vitals`, `steps`, `sleep`, `sessions`, `devices` | Built for many small timed rows; plain SQL; built-in duplicate protection; Apache-2.0 |

Duplicate protection: each table has a "dedup key" (time + user + metric). If the same reading arrives twice, it is stored once, so repeats can never create duplicates even after a crash.

---

## Step 7: The live feed (the hook for alerts and AI)

Every checked batch is also published on an internal live channel. Anything that needs to react instantly can listen without touching the database, such as an alert ("heart rate unusually high"), a model, or later an AI agent. Only validated values go out.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **NATS subjects** (`vyana.internal.readings.*`) | Internal channels | Live decrypted readings, rejections, delete notices | Already running, no extra system |
| **live_tap script** | Small viewer | Shows the live feed in a terminal; the template for future alert/AI listeners | Proves the hook works |

File: `realtime/scripts/live_tap.py`.

---

## Step 8: Dashboards and monitoring

Two dashboards:

- **Live vitals** (health data).
- **Pipeline health**: messages per second, rejections and delay, so we see problems before users do.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **Grafana** | Dashboard tool | "Vyana – Live vitals" and "Vyana – Pipeline health" | The standard free dashboard tool; reads QuestDB and Prometheus |
| **Prometheus** | Metrics collector | Collects numbers from the key service and worker every 5 seconds | The standard for service monitoring; powers alerts later |

Files: `realtime/infra/grafana/`, `realtime/infra/prometheus/prometheus.yml`, `realtime/scripts/check_dashboards.py`.

---

## Step 9: Hourly archive (the "history" view)

Every hour, finished data is copied from the live database into compact files. The live database is great for "now" but not for months of heavy analysis. Files are cheap, fast to analyse, and easy to back up. Only finished hours are copied, and re-running never creates duplicates.

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **Our archiver** (`vyana-archive`) | Custom program | Exports closed hours, remembers where it stopped | Simple, repeatable, safe to re-run |
| **Parquet** | Column-based file format | `lake/<table>/date=…/hour=…parquet` | Small files, very fast for analysis, readable by almost every data tool |
| **Polars / PyArrow** | Data libraries | Build and write the Parquet files | Fast and memory-efficient |
| **httpx** | HTTP library | Reads data out of QuestDB | Simple and reliable |

File: `realtime/vyana_rt/archiver.py`.

---

## Step 10: Clean, tested tables for analysis, ML and AI

The raw files are turned into tidy tables per user and per day, each automatically tested. These are what prediction models and AI read.

| Table | Contents |
| --- | --- |
| `fct_daily_user_vitals` | Resting and average heart rate, HRV, SpO2, breathing rate, steps per user per day |
| `fct_sleep_nights` | Deep, REM, light and awake minutes and sleep efficiency per night |
| `fct_sessions_daily` | Breathwork, meditation and yoga count and minutes |
| `fct_user_features_7d` | 7-day HRV trend, sleep debt, and resting-heart-rate change against the user's own baseline |

| Tool | What it is | What we use it for | Why this one |
| --- | --- | --- | --- |
| **dbt v2 (dbt-oss 2.0.15)** | Tool to build tables from SQL, with tests and documentation | All transformations, 50 data tests, column descriptions | Every step is plain SQL in version control, tested and documented; Apache-2.0; installed via `brew install dbt-labs/dbt/dbt-core` |
| **DuckDB** | Analysis database that runs inside the program | Reads the Parquet files and stores the clean tables (`dbt/vyana.duckdb`) | Very fast on one laptop, no server needed, MIT licence |

The column descriptions (with units) double as a guide that an AI can read to understand the data.

Files: `realtime/dbt/`, `realtime/run_dbt.sh`.

---

## Step 11: Deleting a user

One command removes a user everywhere. Their key is destroyed, which makes every locked copy unreadable. Their rows are removed from the live database and the files. Their phone is blocked from sending again. Other users are unaffected, because processing pauses briefly and every copy step is verified.

```
mark as deleted → destroy keys → purge locked log → pause worker → rebuild tables without the user (verified) → resume → rewrite files → rebuild clean tables
```

| Tool | What it is | What we use it for |
| --- | --- | --- |
| **vyana-forget** | Custom command | Runs all of the above and writes an audit line (no health data) |

File: `realtime/vyana_rt/forget.py`.

---

## Step 12: Testing tools

| Tool | What it checks |
| --- | --- |
| **pytest** (41 tests) | Each piece of code on its own |
| **Phone simulator** (`vyana-sim`) | Realistic data for many fake phones; can inject repeats, delays, damage and offline periods; can generate days of history |
| **Attack demo** | 10 kinds of misuse are blocked |
| **End-to-end report** | No duplicates, data is fresh, nothing stuck, delay figures, consent counts |
| **Dashboard checker** | Every chart's query works |
| **crypto_poc test** | The encryption itself, and that phone (Dart) and server (Python) agree |

---

## Planned later (not built yet)

| Step | Tools | Purpose |
| --- | --- | --- |
| Scheduling | Dagster | Run the hourly archive and dbt automatically, with retries and history |
| Predictions | LightGBM, MLflow, Evidently | Train models on the clean tables, track versions, detect when data drifts |
| AI access | MCP query tools, Ollama / llama.cpp (local LLM) | Let an AI read data through safe, logged, scoped tools |
| Backups | restic | Encrypted, versioned backups |
| Stronger privacy | AMD SEV-SNP / Intel TDX, Kata Containers + Confidential Containers, Trustee, OpenBao | Unlock data inside hardware-protected memory; per-user erasable keys |

## Licences at a glance

| Licence | Tools |
| --- | --- |
| Apache-2.0 | NATS, QuestDB, Prometheus, dbt-oss, uv, Kata / Confidential Containers |
| MIT | DuckDB, Polars, PyArrow |
| AGPL-3.0 | Grafana |
| Other open-source licences | Python `cryptography` (Apache-2.0/BSD), paho-mqtt (EPL/EDL) |

All are free to self-host.
