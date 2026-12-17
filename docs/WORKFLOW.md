# Vyana Real-Time Data Workflow

How health data travels from a user's phone to live dashboards, analysis, predictions and AI, with the reason behind each choice.

## The whole thing in one line

```
Phone collects reading → seals it (encrypts) → sends it live → our server stores the sealed copy
→ decrypts it → live database + dashboards → hourly files → cleaned tables → ML predictions → AI access
```

Every choice follows three rules:

- Data is unreadable until it reaches the one place allowed to open it.
- Nothing is lost if a part crashes.
- Each piece can be replaced later without rebuilding the rest.

---

## Stage 0: User opts in (once)

```
User taps "share my data" → phone makes its own secret key → locks it with our public key → sends the locked key to the server once
```

The phone generates a random 32-byte device key (DEK) that never leaves the device unlocked. It locks the DEK with the organisation's X25519 public key, which is built into the app. Only the server holds the matching private key.

**Why:**

- **One key per device.** One compromised phone exposes only that user. Deleting a user means destroying their key, which makes every sealed message they sent permanently unreadable (crypto-shredding).
- **The key travels once, separately from the data.** Capturing the data stream yields nothing usable.
- **X25519 + HKDF-SHA256 + AES-256-GCM.** These are standard, well-audited methods (the HPKE pattern, RFC 9180). They are built into phones, so they are fast and battery-friendly. Interop between Dart (phone) and Python (server) is proven in `crypto_poc/`.

## Stage 1: Phone collects and seals each reading

```
Watch / HealthKit / Health Connect → app bundles readings → gzip → AES-256-GCM with the device key
→ header (install ID, key version, sequence, type, time) bound as associated data → outbox queue
```

Each small batch becomes its own sealed container. The header stays readable so it can be routed, but it is cryptographically tied to the content. Editing any header field, such as swapping the user ID, makes decryption fail.

**Why:**

- **Small independent containers** suit real-time streaming. A damaged message is rejected alone, and order does not matter.
- **The sequence number** lets the server detect duplicates and replays.
- **The outbox queue** holds readings while the phone is offline and sends them when the connection returns, so no data is lost.

**Limit:** "real-time" means seconds to a few minutes. iOS decides when apps run in the background, and watches sync to the phone in batches. Android can stream more continuously with a foreground service.

## Stage 2: Phone to server

```
Outbox → MQTT over TLS 1.3 → our server
```

**Why:**

- **MQTT** was built for unreliable mobile networks: small overhead, automatic reconnect, and confirmed delivery (QoS 1, where the phone keeps a message until the server acknowledges it).
- **TLS** is a second lock and also hides metadata.
- **Confirmed delivery can produce duplicates** when an acknowledgement is lost. The server drops repeats by sequence number.

## Stage 3: Server stores the sealed copy first

```
MQTT message → NATS JetStream saves it, still encrypted → acknowledges the phone
```

**Why:**

- **Receiving is separate from processing.** If the decrypt step crashes or is redeployed, messages wait safely.
- **Replay:** after fixing a bug in a later stage, we reprocess history from the sealed log.
- **The log is ciphertext,** so it is useless if stolen.
- **NATS speaks MQTT natively,** so one free component (Apache-2.0) both receives and stores.

## Stage 4: Decrypt

```
Decrypt worker reads the sealed message → asks the key service for that device's key
→ verifies the header binding → rejects duplicates → opens it → passes on clean readings
```

**Why:**

- **A separate key service** is the only component holding the org private key. Everything else sees ciphertext or already-decrypted readings, which keeps the sensitive surface small.
- **Strict checks:** tampered, replayed or misrouted messages are rejected and counted, never silently accepted.

**Trade-off:** decrypting in real time means the server can read data while processing it. That is what makes live dashboards and live AI possible. Running this stage inside confidential compute (hardware-encrypted memory, AMD SEV-SNP / Intel TDX) removes even admin access later, with no change on the phone side.

## Stage 5: Live store and dashboards (the "now" view)

```
Clean readings → QuestDB (time-series DB) → Grafana live dashboards
              → internal live channel on NATS (alerts, models, AI agents)
```

**Why:**

- **QuestDB** is built for many small time-stamped rows and fast questions like "last 30 minutes of heart rate for user X". It is Apache-2.0 and uses plain SQL.
- **Grafana** is the standard free tool for live charts and alerting.
- **The internal live channel** lets anything react instantly without touching the database. This is the hook that keeps future AI unrestricted.

## Stage 6: History store (the "analysis" view)

```
Every hour → export new rows to Parquet → dbt models them in DuckDB → tidy tables (daily summaries, per-user features)
```

**Why two stores:**

- A time-series DB is excellent for "now" and poor at months-long heavy analysis.
- Parquet + DuckDB is very fast for analysis on a single machine and costs nothing.

**Why dbt:** every transformation is SQL in git, so it is reviewed, versioned and tested (for example, "heart rate is never negative", "no duplicate readings"). It also generates documentation, which an AI later reads to understand each column.

**Why hourly:** analysis and ML do not need second-level freshness, and batches are simpler and more reliable. Live needs are covered by Stage 5.

## Stage 7: Predictions (later)

```
Clean tables → features (sleep debt, HRV trend, stress pattern) → LightGBM → prediction table → dashboards / app
```

- **LightGBM** is a strong default for tabular health data. It works with small datasets like our 1k–2k users and explains its predictions.
- **MLflow** records which data and settings produced each model.
- **Evidently** warns when incoming data drifts away from the training data.
- **ML starts only once the pipeline is stable.**

## Stage 8: AI access (later)

```
LLM (local or cloud) → AI access layer (safe query tools / MCP) → QuestDB (live) / DuckDB (history)
LLM agent → subscribes to the live channel → reacts in real time
```

- **Control:** a team AI gets group statistics; a user-facing AI sees only that user.
- **Audit:** every AI query is logged.
- **Swappable:** the same tools work for a local model (Ollama / llama.cpp, data never leaves) or a cloud model (only with explicit "cloud AI" consent, IDs removed, zero-retention agreement).

## Across all stages

- **Deletion:**
  ```
  destroy device key (sealed log unreadable) → delete rows in QuestDB + Parquet → clear AI caches/logs
  ```
  Destroying the key alone is not enough, because decrypted copies exist downstream.
- **Disk encryption** on the server protects decrypted data at rest.
- **Backups:** restic, encrypted and versioned.
- **Monitoring:** Prometheus + Grafana alert when messages stop, decryption failures spike, or the queue backs up.

## Where data is readable

```
Phone (plain, the user's own device) → network (sealed + TLS) → NATS log (sealed)
→ decrypt worker (readable, in memory) → QuestDB / Parquet / AI (readable, our server only, encrypted disk)
```

## Build order

1. Fake phones → NATS → decrypt worker → QuestDB → Grafana (the live path, simulated data). **← `realtime/`**
2. Hourly Parquet + dbt tables.
3. Team phones with real data (latency, battery, iOS limits).
4. App integration on a separate branch or fork: outbox, sealing, MQTT.
5. Launch with monitoring and deletion working.
6. ML predictions.
7. AI access layer, local first, cloud only behind consent.
