# Vyana real-time data pipeline

Run the encrypted Vyana ingest pipeline on one machine. Simulated phones send health readings over MQTT with TLS. The server keeps the encrypted batches in NATS JetStream, decrypts and validates them, and writes time-series rows to QuestDB. Grafana shows live data and pipeline metrics. Parquet, dbt, and DuckDB provide the historical analysis path.

![Animated workflow from simulated phones to live and historical data](docs/assets/workflow.svg)

- [Test 2 runbook](docs/TEST-2.md) covers the reset, commands, expected output, and verification queries.
- [Architecture and operating notes](docs/ARCHITECTURE.md) explain the tools and system boundaries.
- [Encryption and decryption](docs/ENCRYPTION.md) shows how a phone registers its key and how the worker opens a sealed batch.
- [First GitHub push](docs/PUBLISH.md) covers staging, committing, and creating a public remote.
- [Contracts](CONTRACTS.md), [stack inventory](../docs/STACK.md), and [workflow rationale](../docs/WORKFLOW.md) provide the design references.

## How readings are encrypted and decrypted

| Step | Method | What happens |
| --- | --- | --- |
| **Register the phone** | X25519 → HKDF-SHA256 → AES-256-GCM | The phone creates a random device encryption key. It uses the organization's public key and an ephemeral X25519 key to derive a temporary wrapping key, then encrypts the device key. The key service uses the organization's private key to derive the same wrapping key and open the registration. |
| **Send a batch** | JSON → gzip → AES-256-GCM → MQTT over TLS | The phone compresses a batch and encrypts it with the device key and a fresh nonce. The device ID, key version, sequence number, reading type, and sealing time stay readable in the envelope and are authenticated during decryption. JetStream stores the encrypted batch. |
| **Read the batch** | AES-GCM verification → decompress → validate → QuestDB | The worker fetches the device key and checks the authentication tag. If the ciphertext or authenticated header changed, the check fails. After a successful check, the worker decompresses the JSON, validates the readings, and writes them to QuestDB. |

## Quick start

You need Docker with Compose, `uv`, Python 3.12 or newer, OpenSSL, and curl. The historical build also needs [open-source dbt v2](docs/TEST-2.md#6-build-and-query-the-analysis-tables). From the repository root:

```sh
cd realtime
./scripts/up.sh
```

Start these commands in separate terminals pointed at `realtime/`, in the order shown. Wait for each service to report ready before starting the next one.

```sh
uv run --no-sync vyana-keyservice
uv run --no-sync vyana-worker
uv run --no-sync vyana-sim --phones 5
```

Open [Grafana](http://localhost:3000/) and choose **Dashboards → Vyana**. Open [QuestDB](http://localhost:9000/) to inspect raw readings.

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

**Pipeline health** shows the worker’s message outcomes, write rates, latency percentiles, and registrations as scraped by Prometheus.

![Grafana Pipeline health with message rates, latency, writes and registrations](docs/assets/grafana-pipeline-health.png)

**QuestDB** shows the individual rows behind the charts. `iid` identifies a simulated installation, and timestamps ending in `Z` use UTC.

![QuestDB showing five simulated devices sampled at each of two timestamps five seconds apart](docs/assets/questdb-vitals.png)

## Repository layout

```text
vyana_data/
├── crypto_poc/                  Dart and Python encryption interoperability
├── docs/                        Stack inventory and workflow rationale
└── realtime/
    ├── CONTRACTS.md             Topics, payloads, ports and table schemas
    ├── docker-compose.yml       NATS, QuestDB, Grafana and Prometheus
    ├── vyana_rt/                Simulator, key service, worker, archive and deletion
    ├── infra/                   Broker, dashboards and metrics configuration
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

The stack uses local development credentials and certificates. See [operating boundaries](docs/ARCHITECTURE.md#operating-boundaries) before adapting it for real user data.
