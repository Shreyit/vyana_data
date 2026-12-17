# Real-time pipeline contracts (v1)

The fixed interfaces between components. Every component builds against this file, so change it only together with every component that depends on it.

## Ports (local test, all bound to 127.0.0.1)

| Service | Port | Purpose |
| --- | --- | --- |
| NATS | 4222 | Internal client port (server-side services only) |
| NATS MQTT | 8883 | Phones connect here (MQTT 3.1.1 over TLS, CA in `certs/ca.pem`) |
| NATS monitoring | 8222 | `/varz`, `/jsz` |
| QuestDB HTTP | 9000 | Web console, `/exec` SQL, `/exp` CSV export, ILP-over-HTTP ingestion |
| QuestDB PG wire | 8812 | Postgres protocol (Grafana, tools). user `admin`, password `quest`, db `qdb` |
| Grafana | 3000 | Dashboards. admin / admin |
| Prometheus | 9090 | Scrapes service metrics |
| Key service metrics | 9102 | Prometheus `/metrics` |
| Decrypt worker metrics | 9101 | Prometheus `/metrics` |

## Credentials (dev only)

- Phone MQTT user: `phone` / `phone-dev`. It can only publish to `vyana/v1/register/+` and `vyana/v1/data/#`.
- Server services NATS user: `svc` / `svc-dev`.
- Org key pair: `../crypto_poc/dev_keys/org_dev_{private,public}.b64`, overridable with env `VYANA_ORG_PRIV_FILE` / `VYANA_ORG_PUB_FILE`.

## MQTT topics (phone → server), QoS 1

| MQTT topic | NATS subject | Payload |
| --- | --- | --- |
| `vyana/v1/register/<iid>` | `vyana.v1.register.<iid>` | Registration JSON (wrapped DEK) |
| `vyana/v1/data/<iid>/<type>` | `vyana.v1.data.<iid>.<type>` | Sealed envelope JSON |

`<iid>` is a lowercase UUID4 install ID (characters `[0-9a-f-]` only, no dots). `<type>` is one of the reading types below. The topic iid and type must equal the envelope's `iid` and `type`; the worker rejects a mismatch.

### Registration (`crypto_poc/vyana_crypto.py: wrap_dek`)

```json
{"v":1,"iid":"<uuid>","kv":1,"kid":"dev-1","epk":"<b64>","n":"<b64>","ct":"<b64>",
 "consent":["core"]}
```

`consent` is optional and defaults to `["core"]`. Allowed values: `core`, `ai_local`, `ai_cloud`.

### Sealed envelope (`crypto_poc/vyana_crypto.py: seal_message`)

```json
{"v":1,"iid":"<uuid>","kv":1,"seq":42,"type":"hr","ts":1765000000000,"n":"<b64>","ct":"<b64>"}
```

- `seq` is per install, starts at 1, and increases by 1 per message.
- `ts` is the moment of sealing, in epoch ms.
- The plaintext is gzip(JSON array of readings).
- AAD is `vyana/msg/v1|iid|kv|seq|type|ts`.

## Reading types (plaintext inside a container)

All times are epoch **milliseconds** UTC. A container holds 1–500 readings of **one** type.

| type | Reading object | Notes |
| --- | --- | --- |
| `hr` | `{"t":ms,"bpm":int}` | 30–220 |
| `hrv` | `{"t":ms,"rmssd_ms":float}` | 5–250 |
| `spo2` | `{"t":ms,"pct":float}` | 80–100 |
| `resp` | `{"t":ms,"brpm":float}` | breaths per minute, 6–40 |
| `steps` | `{"t":ms,"count":int,"dur_s":int}` | count over an interval starting at t |
| `sleep` | `{"t":ms,"end":ms,"stage":"awake\|light\|deep\|rem"}` | one stage interval |
| `session` | `{"t":ms,"end":ms,"kind":"breathwork\|meditation\|yoga","name":str}` | a practice in the app |

## Internal NATS (server side only)

| Name | Kind | Contents |
| --- | --- | --- |
| `VYANA_SEALED` | JetStream stream, file storage, 30-day max age | subjects `vyana.v1.register.>` and `vyana.v1.data.>`, still encrypted |
| `VYANA_KEYS` | JetStream KV bucket | key `<iid>.<kv>` → registration JSON (wrapped DEK, never the plain DEK) |
| `VYANA_REVOKED` | JetStream KV bucket | key `<iid>` → deletion time. A revoked install can never register or send again |
| `vyana.internal.keys.get` | request/reply (key service) | req `{"iid","kv"}` → `{"ok":true,"dek":"<b64>"}` or `{"ok":false,"error":"unknown_key"\|"revoked"}` |
| `vyana.internal.keys.delete` | request/reply (key service) | req `{"iid"}` → `{"ok":true,"deleted":n}`. Revokes, crypto-shreds every key version, purges the sealed log |
| `vyana.internal.forget` | core NATS | `{"iid"}`. Sent by the key service on delete; workers and live consumers (alerts, AI caches) must drop the user |
| `vyana.internal.worker.control` | request/reply (decrypt worker) | `{"pause":true\|false}`. The reply comes after the in-flight batch is written. Used by `vyana-forget` |
| `vyana.internal.readings.<type>` | core NATS, live channel | `{"iid","type","seq","readings":[…]}`. Only validated readings, only the contract fields. For live consumers such as alerts and AI |
| `vyana.internal.rejected` | core NATS | `{"subject","reason","iid"?,"seq"?}` |

Durable consumers:

- `keyservice` on `vyana.v1.register.>`
- `decrypt-worker` on `vyana.v1.data.>`

## QuestDB tables (created by the decrypt worker at startup)

Every table uses `WAL` + `DEDUP UPSERT KEYS`, so a redelivered message never creates duplicate rows (the second safety net after the in-memory seen-set).

```sql
CREATE TABLE IF NOT EXISTS vitals (
  ts TIMESTAMP, iid SYMBOL, metric SYMBOL, value DOUBLE, seq LONG, received_at TIMESTAMP
) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid, metric);
-- metric ∈ hr (bpm), hrv (rmssd_ms), spo2 (pct), resp (brpm)

CREATE TABLE IF NOT EXISTS steps (
  ts TIMESTAMP, iid SYMBOL, count LONG, dur_s INT, seq LONG, received_at TIMESTAMP
) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid);

CREATE TABLE IF NOT EXISTS sleep (
  ts TIMESTAMP, iid SYMBOL, end_ts TIMESTAMP, stage SYMBOL, seq LONG, received_at TIMESTAMP
) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid);

CREATE TABLE IF NOT EXISTS sessions (
  ts TIMESTAMP, iid SYMBOL, end_ts TIMESTAMP, kind SYMBOL, name STRING, seq LONG, received_at TIMESTAMP
) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid);

CREATE TABLE IF NOT EXISTS devices (
  ts TIMESTAMP, iid SYMBOL, kv INT, consent STRING
) TIMESTAMP(ts) PARTITION BY MONTH WAL DEDUP UPSERT KEYS(ts, iid);
```

`steps` goes only into the `steps` table, not into `vitals`.

## Parquet lake (archiver output)

```
realtime/lake/<table>/date=YYYY-MM-DD/hour=HH.parquet
```

- Only closed hours are exported, and each file is rewritten whole, so a re-run is idempotent.
- Watermark: `realtime/lake/_state.json`.
- Timestamps are UTC `timestamp[us]`.

## Rejection reasons

| Where | Reasons |
| --- | --- |
| Decrypt worker | `bad_subject`, `bad_json`, `bad_version`, `subject_mismatch`, `unknown_type`, `bad_header`, `bad_tag` (authentication failed: tampered, relabelled or wrong key), `bad_payload` (undecodable or larger than 1 MB unzipped), `malformed`, `revoked`, `unknown_key` (after about 25 minutes of retries) |
| Key service | `bad_json`, `revoked`, `bad_version`, `bad_iid`, `bad_kv`, `bad_fields`, `bad_consent`, `unwrap_failed`, `key_conflict`, `malformed` |

These outcomes are retried instead of rejected:

- `key_service_unavailable` is retried forever with backoff.
- A QuestDB write failure leads to a NATS redelivery.

## Prometheus metric names

- `vyana_keys_registered_total`
- `vyana_keys_rejected_total{reason}`
- `vyana_messages_total{result="ok|rejected|retry"}`
- `vyana_reject_total{reason}`
- `vyana_readings_written_total{table}`
- `vyana_e2e_latency_seconds` (histogram: QuestDB write time minus envelope `ts`)
