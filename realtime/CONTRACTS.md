# Real-time pipeline contracts (v1)

The fixed interfaces between components. Every component builds against this file, so change it only together with every component that depends on it.

## Mode

`VYANA_MODE` is `plain` (default) or `sealed`, fixed when the server is set up. Plain mode sends readable envelopes over HTTPS and has no registration and no key service. Sealed mode encrypts them on the phone.

**Downgrade rule:** each mode refuses the other's envelopes, in ingest and again in the worker. A sealed server answers `enc:"none"` with `plaintext_not_allowed`; a plain server answers anything else with `sealed_not_allowed`.

## Ports

Only HTTPS ingest is open to the network: 8443 on `VYANA_BIND` (default `0.0.0.0`), or Caddy on 80 and 443 for a server with a domain, where ingest is not published. Everything else is bound to 127.0.0.1.

| Service | Port | Purpose |
| --- | --- | --- |
| NATS | 4222 | Internal client port (server-side services only) |
| HTTPS ingest | 8443 | Phones connect here |
| NATS MQTT | 8883 | Simulator and test clients (MQTT 3.1.1 over TLS, CA in `certs/ca.pem`) |
| NATS monitoring | 8222 | `/varz`, `/jsz` |
| QuestDB HTTP | 9000 | Web console, `/exec` SQL, `/exp` CSV export, ILP-over-HTTP ingestion |
| QuestDB PG wire | 8812 | Postgres protocol (Grafana, tools). user `admin`, password `quest`, db `qdb` |
| Grafana | 3000 | Dashboards. `admin` / `VYANA_GRAFANA_PASSWORD` |
| Prometheus | 9090 | Scrapes service metrics |
| Key service metrics (sealed mode) | 9102 | Prometheus `/metrics`, not published |
| Worker metrics | 9101 | Prometheus `/metrics`, not published |
| Ingest metrics | 9103 | Prometheus `/metrics`, not published |

## Credentials

`docker compose run --rm setup` generates these into `.env`:

- `VYANA_INGEST_TOKEN`: the upload token, one per server. Plain-mode ingest refuses to start if it is empty or `phone-dev`, unless `VYANA_DEV=1`.
- `VYANA_NATS_PASSWORD`, `VYANA_MQTT_PASSWORD`, `VYANA_GRAFANA_PASSWORD`.

### Pairing code

`vyana://pair?u=<https url>&t=<upload token>&fp=<sha256 of the server certificate (DER), hex>`. The client trusts only the certificate with that fingerprint and ignores the host name in it. An empty `fp` means normal certificate validation (a server with a domain). `u` must be https.

### Accounts

- MQTT user: `phone` / `VYANA_MQTT_PASSWORD`. It can only publish to `vyana/v1/register/+` and `vyana/v1/data/#`.
- Server services NATS user: `svc` / `VYANA_NATS_PASSWORD`.
- Org key pair (sealed mode): `../crypto_poc/dev_keys/org_dev_{private,public}.b64`, overridable with env `VYANA_ORG_PRIV_FILE` / `VYANA_ORG_PUB_FILE`.

## Plain envelope

```json
{"v":1,"enc":"none","iid":"<uuid>","seq":42,"type":"hr","ts":1765000000000,"readings":[{"t":1765000000000,"bpm":62}]}
```

- `seq` is per install, an integer from 1 that goes up by 1 per message. `ts` is when the phone packed it, in epoch ms.
- `readings` holds 1–500 readings of one type, at most 1 MB as JSON. The types are the same as in sealed mode.
- It uses the same endpoint, NATS subject and `Nats-Msg-Id` as a sealed envelope.

## MQTT topics (sealed mode, test clients), QoS 1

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
| `temp` | `{"t":ms,"celsius":float}` | v1.1. Skin temperature, 30–43 |
| `bp` | `{"t":ms,"sys":int,"dia":int,"mode":"single\|monitor\|inflated"}` | v1.1. Optical estimate from the ring |
| `biomarker` | `{"t":ms,"marker":str,"value":float,"mode":"measured\|estimated\|unknown"}` | v1.1. glucose, uric_acid, ketone, total_cholesterol, hdl, ldl, triglycerides |
| `sport` | `{"t":ms,"end":ms,"sport_type":int,"steps","distance_m","kcal","hr_avg","hr_min","hr_max"}` | v1.1. Optional fields; 0 = not measured |
| `ring` | `{"t":ms,"ring_id":str,"device_type","firmware","battery","platform","app_version","sdk_version","tz","tz_offset_min"}` | v1.1. Sent on every sync. `ring_id` = HMAC(install secret, MAC); the raw MAC is never sent |

v1.1 also allows `steps` to carry `distance_m` and `kcal` (stored as `vitals` metrics). The mapping from the PRANA ring SDK is in `vyana_rt/ring_adapter.py` and `../docs/APP_INTEGRATION.md`.

## HTTPS ingest (phones)

`vyana-ingest` on port 8443 is the primary phone path. It replies only after JetStream has stored each envelope:

- `POST /v1/register` takes a registration body (sealed mode). A plain-mode server answers 404 `registration_not_used`.
- `POST /v1/batch` takes `{"iid", "envelopes": [...]}`, with at most 200 envelopes and 5 MB, and returns `{"stored":[seq], "rejected":[{seq,reason}], "retry":[seq]}`.
- 401: wrong token. 403 `revoked`: this install was deleted (plain mode; in sealed mode the worker rejects it).

Each envelope is published with `Nats-Msg-Id = <iid>:<seq>`, and the stream's duplicate window is 1 h, so a retried upload is stored once. MQTT stays for foreground live mode.

## Internal NATS (server side only)

| Name | Kind | Contents |
| --- | --- | --- |
| `VYANA_SEALED` | JetStream stream, file storage, 30-day max age | subjects `vyana.v1.register.>` and `vyana.v1.data.>`. Encrypted in sealed mode; in plain mode it holds readable envelopes under the same name |
| `VYANA_KEYS` | JetStream KV bucket | key `<iid>.<kv>` → registration JSON (wrapped DEK, never the plain DEK) |
| `VYANA_REVOKED` | JetStream KV bucket | key `<iid>` → deletion time. A revoked install can never register or send again |
| `vyana.internal.keys.get` | request/reply (key service) | req `{"iid","kv"}` → `{"ok":true,"dek":"<b64>"}` or `{"ok":false,"error":"unknown_key"\|"revoked"}` |
| `vyana.internal.keys.delete` | request/reply (key service) | req `{"iid"}` → `{"ok":true,"deleted":n}`. Revokes, crypto-shreds every key version, purges the sealed log |
| `vyana.internal.forget` | core NATS | `{"iid"}`. Sent on delete by the key service (sealed) or `vyana-forget` (plain); workers and live consumers (alerts, AI caches) must drop the user |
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
| Ingest | `bad_envelope`, `bad_version`, `subject_mismatch`, `unknown_type`, `bad_header`, `bad_payload`, `plaintext_not_allowed`, `sealed_not_allowed` |
| Worker | `plaintext_not_allowed`, `sealed_not_allowed`, `bad_subject`, `bad_json`, `bad_version`, `subject_mismatch`, `unknown_type`, `bad_header`, `bad_tag` (authentication failed: tampered, relabelled or wrong key), `bad_payload` (undecodable or larger than 1 MB unzipped), `malformed`, `revoked`, `unknown_key` (after about 25 minutes of retries) |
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
