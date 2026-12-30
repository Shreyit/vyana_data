# Connecting the Vyana App and PRANA Ring to the Data Pipeline

How ring data gets from the PRANA ring, through the Vyana app, into our encrypted real-time pipeline: what exists today, the architecture, what we tested with real ring data, every discrepancy we found, and the steps to run it on real phones.

Sources:

- `SeekNirvana/vyana_app` (Flutter app, `main`).
- `SeekNirvana/vyana_sdk`: v0.2.7, the version the app uses, and v3.2.0, the latest.
- `SeekNirvana/mobile-app` (the earlier app).
- A real ring capture: `vyana_app/test/fixtures_real_history.json`.

---

## 1. What exists today

### Ring

- **Hardware.** PRANA is a Yucheng (YC) OEM ring, driven by `vyana_sdk`, a Flutter plugin wrapping `ycbtsdk` on Android and `YCProductSDK` on iOS. SDK v3.x also supports a second ring, SVARA (JY SDK).
- **How it collects.** The ring measures on its own schedule: auto-monitoring, default every 15 min in the app; the real capture shows about 30 min. It stores history on the ring, about 3–20 days depending on type.
- **How the app reads history.** It pulls history over Bluetooth with `queryDeviceHealthData(type)` for 7 buckets: `steps`, `sleep`, `heartRate`, `bloodPressure`, `combined` (SpO2, HRV, temperature, respiration, glucose), `invasive` (uric acid, cholesterol and others), and `sport`.
- **No incremental sync.** Each pull returns the ring's whole buffer. There is no "since" and no record IDs.
- **Live streaming.** It exists only for heart rate during practice sessions (`realTimeDataUpload`), plus on-demand spot measurements and ECG.

### App

- **Local first.** The README, `AGENT.md` §1 and §7.1, the privacy panel and an iOS permission string all promise that ring data stays on the phone. There are no accounts, no install ID and no uploads.
- **Sync schedule.**
  - Android: a foreground service syncs every 20 min (5–60 configurable).
  - iOS: syncs only while the app is open or recently backgrounded. There is no Bluetooth state restoration.
- **Storage.**
  - Ring history is kept as one JSON blob per ring in the Drift table `ring_history_caches`, overwritten every sync.
  - Practice-session "samples" are 1 Hz copies of the last-known vitals, not real ring samples.
- **Already in the app, useful to us:**
  - `cryptography ^2.7.0`, the same library as our Dart encryption.
  - `flutter_secure_storage`.
  - `flutter_timezone`.
  - `dart:io` HttpClient.
  - A Drift database.
  - An opt-in consent pattern: "must never default to on", with disclosure per server.

---

## 2. Architecture

```
┌──────────── PRANA ring ────────────┐
│ measures every 15–30 min, stores   │
│ history on the ring; live HR only  │
│ during practice sessions           │
└───────────────┬────────────────────┘
                │ Bluetooth LE (vendor protocol, via vyana_sdk)
┌───────────────▼──────────────────────────────────────────────────────────────┐
│ Vyana app (phone)                                                             │
│  RingController.sync() ── every 20 min (Android service) / when open (iOS)    │
│        │ RingHistory buckets (same shape as fixtures_real_history.json)       │
│        ▼                                                                      │
│  ┌─────────────── NEW: "Share with Vyana" module (opt-in, off by default) ──┐ │
│  │ ring_adapter  → readings (0 = missing, UTC ms, stage codes, units)       │ │
│  │ watermark     → only new data; sleep/steps re-sent for 2 days            │ │
│  │ sealer        → AES-256-GCM per container, device key in secure storage  │ │
│  │ outbox (Drift)→ seq + sealed container saved together, before sending    │ │
│  │ uploader      → HTTPS POST /v1/batch; delete only what server confirms   │ │
│  └───────────────────────────────────────────────────────────────────────────┘ │
│  Local vault, Nova and everything else unchanged; nothing leaves without opt-in │
└───────────────┬──────────────────────────────────────────────────────────────┘
                │ HTTPS (TLS 1.3), sealed containers only
┌───────────────▼──────────────────────────────────────────────────────────────┐
│ Our server                                                                    │
│  vyana-ingest (HTTPS) ── replies "stored" only after JetStream confirms       │
│        ▼                                                                      │
│  NATS JetStream (sealed log) → key service → decrypt worker → QuestDB         │
│                                                     │            │            │
│                                              live feed      Grafana, hourly   │
│                                           (alerts / AI)     Parquet → dbt     │
└──────────────────────────────────────────────────────────────────────────────┘
```

Optional live path, for foreground practice sessions only: the app streams heart rate every ~10 s through the same uploader, or through MQTT/TLS while the app is open. Background data always uses HTTPS.

### Why HTTPS rather than MQTT for the app

- iOS allows background uploads over HTTPS, but not long-lived MQTT connections.
- The app already has an HTTP client and no MQTT package.
- The app's own plan already specified HTTPS batches.
- The ingest service replies only after storage is confirmed, which closes the "phone deletes before the server stored it" gap.

MQTT remains for foreground live mode.

### When data moves

| Trigger | What is sent | Freshness on the server |
| --- | --- | --- |
| Periodic ring sync (Android every 20 min; iOS when open) | All new history buckets | ≤ 20–30 min on Android; next app open on iOS |
| Practice session (live HR) | HR every ~10 s | Seconds |
| App opened after offline time | Everything queued in the outbox | When the connection returns |
| User changes consent | Signed consent update (spec v2) | Immediate |
| User deletes their data | Delete request → `vyana-forget` | Seconds |

On real ring data, **"real time" means minutes for background vitals and seconds during sessions**. That is set by the ring and the phone, not by the pipeline.

---

## 3. Data mapping (contract v1.1)

| Ring bucket / field | Pipeline type | Notes |
| --- | --- | --- |
| `steps` {start, end, step, distance, calories} | `steps` {t, count, dur_s, distance_m, kcal} | 30-min buckets. Distance and kcal are stored as vitals metrics |
| `heartRate` {startTimeStamp, heartRate} | `hr` {t, bpm} | 0 is skipped |
| `bloodPressure` {sys, dia, mode} | `bp` {t, sys, dia, mode} | Mode 0/1/2 → single/monitor/inflated. Optical estimate |
| `combined.bloodOxygen` | `spo2` {t, pct} | |
| `combined.hrv` | `hrv` {t, rmssd_ms} | The vendor doesn't document the algorithm; RMSSD is assumed |
| `combined.temperature` | `temp` {t, celsius} | Skin temperature, 30–43 °C |
| `combined.respirationRate` | `resp` {t, brpm} | **Always 0 on this ring**, so never sent |
| `combined.bloodGlucose` | `biomarker` glucose, mode estimated | Optical estimate, not a lab value |
| `combined.heartRate`, `combined.*BloodPressure` | (ignored) | Always 0; these have their own buckets |
| `invasive.*` | `biomarker` {marker, value, mode} | uric_acid, total_cholesterol, hdl, ldl, triglycerides, ketone. Estimates |
| `sleep.detail[]` {start, duration, sleepType} | `sleep` {t, end, stage} | 0xF1 deep, 0xF2 light, 0xF3 rem, 0xF4 awake. Totals are ignored and stages rebuilt from segments |
| `sport` | `sport` {t, end, sport_type, steps, distance_m, kcal, hr_*} | None in the capture |
| Device info | `ring` {ring_id, device_type, firmware, battery, platform, app_version, sdk_version, tz, tz_offset_min} | `ring_id` = HMAC(install secret, MAC); the raw MAC is never sent |

**Not sent:**
- stress, which the app derives from HRV; the server can compute it;
- 1 Hz session samples, which are copies, not measurements;
- `raw_sdk_events`, which is a Dart `toString`, not JSON;
- ECG waveforms, which are large and a later, separate opt-in.

---

## 4. Identity, keys and consent

- **Install ID:**
  - A random UUID created when the user opts in.
  - Stored in `flutter_secure_storage` with iOS `first_unlock` accessibility, so background syncs can read it.
  - Not linked to any account. The app has none.
- **Device key:** 32 random bytes in secure storage, sent once wrapped to the org key (spec v1). It is also the HMAC secret for `ring_id`, so the same ring gets unrelated IDs for different installs.
- **Consent:**
  - Off by default.
  - A new "Share with Vyana" entry in the privacy panel.
  - Tiers: `core` (pipeline), `ai_local`, `ai_cloud`.
  - Follow the app's existing rule: *"must never default to on by the absence of a setting"*.
- **Product docs to update:**
  - `README.md` ("Your signals stay on your phone");
  - `AGENT.md` §1 and §7.1 ("Never add external HTTP calls for transmitting user vitals");
  - the privacy panel text;
  - `test/panels_match_release_test.dart` and `test/release_contract_test.dart`, which pin that wording.

  The honest description is: *"Off by default. If you turn it on, readings are encrypted on your phone and sent to Seek Nirvana's server, where they are decrypted for analysis. You can turn it off and delete everything at any time."* Until the confidential-compute stage exists, we should **not** claim that nobody at Seek Nirvana can read the data.

---

## 5. Discrepancies found and how they were resolved

| # | Discrepancy | Evidence | Resolution |
| --- | --- | --- | --- |
| 1 | **Product promise vs pipeline.** The app promises nothing leaves the phone | README, AGENT.md §1/§7.1, privacy panel, iOS Info.plist speech string | Opt-in module, off by default, honest disclosure, docs and tests updated (app change, to plan) |
| 2 | **Transport.** The pipeline assumed MQTT; iOS can't keep it in the background; the app plan said HTTPS | docs/ios-background.md; no MQTT package; plan docs | **Built `vyana-ingest` (HTTPS)**, which acknowledges only after storage. MQTT kept for foreground live |
| 3 | **Cadence.** The simulator streams HR every 5 s; the real ring records every 15–30 min and syncs every 20 min | Capture gaps of 1800 s; `kPeriodicSyncDefaultIntervalMinutes = 20` | Freshness expectations corrected (section 2). A realistic "ring" mode for the simulator is a follow-up |
| 4 | **Missing data types.** The contract had no temperature, BP, biomarkers, sport, device info, distance or kcal | SDK data classes; capture | **Contract v1.1**: new types, tables, validation, archiver schemas |
| 5 | **Zeros mean missing.** Respiration is always 0; `combined` HR and BP are always 0 | Capture: 124/124 zero | The adapter skips zeros; the server also rejects out-of-range values |
| 6 | **No incremental sync.** Every sync re-sends the whole ring buffer with no IDs | SDK has no since/index; capture | **Watermark** on the phone plus a 2-day resend for sleep and steps; the server upserts on (time, user, metric). Tested: second sync sent 105 of 2,219, 0 duplicates |
| 7 | **Time units.** Ring is epoch seconds; contract is ms; time zone was unclear | SDK; capture | Verified on the capture: true UTC (sleep falls 00:00–08:00 India time). The adapter converts to ms. Live HR has no ring timestamp, so phone time is used |
| 8 | **Sleep-stage codes.** 241–244; the old app had two conflicting mappings | SDK constants 0xF1–0xF4; mobile-app history | Mapping fixed from SDK constants (same in v0.2.7 and v3.2.0) |
| 9 | **Identity.** No install ID or accounts; MAC kept out of logs; iOS device UUID differs per phone | App code; SDK docs | Install UUID plus HMAC `ring_id`; the MAC never leaves the phone |
| 10 | **SDK version.** The app pins `vyana_sdk` **v0.2.7**; the SDK is now **v3.2.0** (new `RingManager`, SVARA ring) | pubspec.yaml; SDK tags | The bridge reads the `RingHistory` bucket shape, which both versions share. Upgrade separately |
| 11 | **SVARA ring differs.** Local wall-clock timestamps converted with the phone's current zone; 7-day sliding window; steps recomputed each sync | SDK 3.x `svara_conversions.dart` | Send IANA zone plus offset (done). Steps and sleep upsert per time. Add `ring_kind` when SVARA ships |
| 12 | **Biomarkers and BP are optical estimates.** The old app even fabricated BP on Android | SDK modes; mobile-app `RingPlugin.kt` | `mode` = estimated, stored separately, never presented as medical values |
| 13 | **Stress is derived, not measured** | models.dart | Not uploaded; compute on the server if needed |
| 14 | **Session samples are 1 Hz copies, not measurements** | session_controller.dart | Not uploaded; live events are used instead |
| 15 | **Timezone only as an abbreviation** ("IST") | cloud.dart `phoneTimeZone` | The `ring` message carries the IANA zone and UTC offset |
| 16 | **Dev TLS certificate rejected by strict TLS** (Python 3.14 / OpenSSL 3.5, and phones) | ingest integration test | **Fixed** `dev_certs.sh`: adds Authority/Subject Key Identifiers |
| 17 | **Vendor SDK privacy.** The Android ring SDK declares INTERNET, an exported MQTT service and cleartext traffic, logs every live health packet to logcat, and initialises a cloud speech SDK with a fixed app ID | SDK AAR manifest; `RealData.java`; `YcProductPluginInit.java` | Separate from our pipeline, but it undermines the privacy story. Strip or disable before launch (SDK work) |
| 18 | **HRV algorithm not documented for PRANA** | SDK | Confirm with the vendor; until then the column is labelled `rmssd_ms` with a caveat |
| 19 | **Sleep totals differ by platform** (Android seconds, iOS minutes, old protocol) | SDK native code | The adapter rebuilds stages from segments and ignores totals |
| 20 | **The app's local vault is not encrypted at rest** | AGENT.md | Unchanged; the outbox holds sealed containers only |
| 21 | **Daily summaries used UTC days.** For India, midnight UTC is 05:30 local, so mornings landed on the wrong day | dbt marts | **Fixed:** marts use each user's IANA zone from `ring_info` (UTC fallback). The newest zone is applied to all history; per-sync zones for travellers are a follow-up |
| 22 | **Dashboards tuned to the simulator** (15-min window, 10-s buckets); a real ring shows 1 point | Grafana check | Use a 24 h range for ring data. Temperature and BP panels added |
| 23 | **dbt test expected only the simulator's metrics** | Failing accepted_values test | **Fixed:** temp, distance_m, kcal added; new BP and biomarker staging models with tests |

---

## 6. Changes needed in the app (on a branch, when we start)

1. **Add `vyana_bridge`** from `vyana_data/app_bridge`, as a path or git dependency. It is pure Dart and has no new native dependencies.
2. **Add Drift tables** `sync_outbox` and `sync_state` (schema in `app_bridge/lib/src/outbox.dart`) and bump the schema version.
3. **Hook into sync.** After `RingController` finishes a sync, call `uploader.syncHistory(store, history, ringInfo)`, on the main isolate, which already owns Bluetooth. On Android this rides the foreground service's 20-min tick.
4. **Live HR.** During practice sessions, forward `deviceRealHeartRate` events (with phone time) to the uploader every 10 s.
5. **Settings.** Add a "Share with Vyana" toggle (off by default), consent tiers, and "Delete my shared data". Update the privacy-panel text and the wording tests.
6. **iOS.** Run uploads in foreground and short background windows. Optionally add a `BGTaskScheduler` refresh task that uploads the outbox. It can't talk to the ring, but it can empty the queue.
7. **Docs.** Amend `AGENT.md` §1 and §7.1 to allow this one explicit, opt-in, encrypted upload path.

---

## 7. Server setup for real phones

| Item | Local test (laptop) | Team phones / real server |
| --- | --- | --- |
| Ingest address | `https://localhost:8443` | `https://ingest.<our-domain>` behind Caddy (automatic Let's Encrypt), or the laptop's LAN IP with the dev CA installed on the phones |
| Bind | 127.0.0.1 | `VYANA_INGEST_HOST=0.0.0.0`, port 443 via Caddy; nothing else exposed |
| Auth | One random token per server, generated at setup | Per-install tokens issued at opt-in (production item 1) |
| Org key | Dev key in `crypto_poc/dev_keys` | Generated on the server; only the public key is shipped in the app |
| Firewall | — | Allow 443 only; NATS, QuestDB, Grafana and Prometheus on localhost or a VPN |

---

## 8. What was tested (local)

| Test | Result |
| --- | --- |
| Real ring capture → adapter → server validation | 2,219 readings, 0 dropped |
| First sync over HTTPS (Python phone) | 10 containers, all stored. Counts match the ring buffer exactly per type |
| Re-sync of the same ring buffer | 105 readings sent (sleep + steps 2-day window + ring info), **0 duplicate rows** |
| Ring identity | Hashed `ring_id` stored; raw MAC never sent |
| HTTPS ingest unit tests | Auth, size limits, bad shapes, duplicates, retries, not-ready → 503 |
| Dart bridge: adapter parity with Python on the real capture | Identical output for all 2,219 readings; ring_id HMAC identical |
| Dart bridge: unit tests | 10/10 (sealing and tamper checks, outbox survives restart, retry/503 handling, watermark) |
| Dart phone → HTTPS → server, first sync and re-sync | 10 containers stored, then 3 (105 readings); server opened every Dart-sealed container; 0 rejected, 0 duplicates |
| dbt on real ring data | 68/68 checks pass, including new blood pressure and biomarker models and local-day summaries |

## 9. Next: testing on team phones

1. Build an app branch with `vyana_bridge` and the toggle, pointed at a laptop or server on the LAN.
2. For each team phone and ring, check:
   - clock (ring time vs phone vs server);
   - overnight sleep arrives the next morning;
   - ring out of range for 1 hour;
   - app force-quit;
   - flight mode, then reconnect;
   - Android battery saver;
   - iOS background behaviour;
   - travel or time-zone change;
   - two phones with one ring.
3. Compare each phone's local Metrics screen with Grafana for the same day; they must match.
4. Measure the battery cost of uploading (expected small: one HTTPS batch per 20 min).
