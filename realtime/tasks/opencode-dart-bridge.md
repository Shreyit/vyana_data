# Task: Dart app bridge (reference client for the Vyana app)

Create a pure-Dart package (no Flutter) at `/Users/shreyitsinha/code/vyana_data/app_bridge/`. It is the drop-in code the Vyana Flutter app will use to send ring data to our pipeline. **Do not touch `/Users/shreyitsinha/code/vyana_app`**, and do not edit anything outside `app_bridge/`, except writing notes to `realtime/tasks/opencode-dart-notes.md`.

Read these first. They are the exact behaviour to port:

- `realtime/vyana_rt/ring_adapter.py`: ring history → readings, `Watermark`, `containers`, `ring_id`.
- `realtime/vyana_rt/replay.py`: the full phone flow (register, convert, watermark, seal, batch upload, confirm).
- `crypto_poc/dart/bin/seal.dart`: the byte-compatible Dart sealing (`wrapDek`, `sealMessage`). Reuse its exact crypto calls.
- `realtime/CONTRACTS.md`: envelope and registration formats.
- `realtime/vyana_rt/ingest.py`: the HTTPS API (`POST /v1/register`, `POST /v1/batch` → `{stored, rejected, retry}`, `Authorization: Bearer phone-dev`).

## Package layout

- `pubspec.yaml`: name `vyana_bridge`, sdk `^3.5.0`. Dependencies: `cryptography: ^2.7.0`, which is the same as the app. Dev: `test`. Networking uses `dart:io` `HttpClient`, as the app does (no `http`/`dio`).
- `lib/vyana_bridge.dart`: exports.
- `lib/src/sealer.dart`: `Future<Map> wrapDek(...)`, with an optional `consent` list, and `Future<Map> sealMessage(dek, iid, kv, seq, type, readings, {int? tsMs})`. Output must be identical in format to Python's `vyana_rt/crypto.py`.
- `lib/src/ring_adapter.dart`: a 1:1 port of `ring_adapter.py`:
  - `convert(Map history)` → `(Map<String, List<Map>> readings, Map<String, int> skipped)`;
  - the `Watermark` class (`filter`, `confirm`, `toJson`/`fromJson`);
  - `containers()`;
  - `ringId(mac, installSecret)`, which is HMAC-SHA256 hex truncated to 16 characters. Use `package:cryptography` `Hmac.sha256()`.
  - Same rules as the Python: 0 = missing, sleep codes 0xF1–0xF4, the 2-day resend window for sleep and steps, and ≤500 readings per container.
- `lib/src/outbox.dart`:
  - An abstract `BridgeStore` holding `iid`, `kv`, the device key, `nextSeq`, `registered`, the watermark JSON, and pending envelopes keyed by `seq`.
  - `JsonFileStore`, for the CLI and tests. Write via a temp file plus rename.
  - The rule to keep: **seq is allocated and saved together with the sealed envelope** before any network call.
  - In a doc comment, add the suggested Drift tables for the app, `sync_outbox` and `sync_state`, with columns.
- `lib/src/uploader.dart`: `class VyanaUploader`.
  - Constructor: `{Uri baseUrl, String token, SecurityContext? context}`.
  - `Future<void> registerIfNeeded(store, orgPublicKey, consent)`.
  - `Future<UploadResult> syncHistory(store, Map history, RingInfo info)`. This converts, filters by watermark, seals everything into the store, then calls `uploadPending`.
  - `Future<UploadResult> uploadPending(store)`. Up to 200 envelopes per POST. Delete stored seqs from the store and confirm the watermark for them. Keep retry seqs. Rejected ones are logged and removed. Exponential backoff, at most 3 attempts per call.
  - `RingInfo`: `macAddress` (hashed, never sent), `firmware`, `battery`, `platform`, `appVersion`, `sdkVersion`, `tz` (IANA), `tzOffsetMin`.
  - A `ring` reading is sent on each sync, matching Python's replay.
- `bin/replay.dart`: the CLI equivalent of `vyana-replay`.
  - Args: history JSON path, `--name` (state file `.replay_dart/<name>.json`), `--url` (default `https://localhost:8443`), `--ca` (default `../realtime/certs/ca.pem`, loaded with `SecurityContext(withTrustedRoots: false)..setTrustedCertificates(...)`), `--org-pub` (default `../crypto_poc/dev_keys/org_dev_public.b64`), `--token` (`phone-dev`).
  - Prints the same JSON report as the Python replay.
- `test/`:
  - **Adapter parity:** load `../vyana_app/test/fixtures_real_history.json` (path relative to the package; overridable with env `VYANA_FIXTURE`) and compare `convert()` with `test/golden/expected_readings.json`, which was produced by the Python adapter. The JSON must match exactly, with `ringId` using the golden's MAC `AA:BB:CC:DD:EE:01` and secret bytes 0..31. Sort lists the same way the Python does (Python preserves bucket order). If the comparison fails on numeric types such as int vs double, document it rather than fudging.
  - **Watermark:** after confirming everything, a second filter returns only sleep and steps from the last 2 days.
  - **Sealer:** `sealMessage` output has the right keys. A tampered header fails to open when you decrypt in Dart with `AesGcm` using the same AAD. Format interop is also checked end to end below.
  - **Uploader** with a fake HTTP server (`HttpServer.bind` on localhost, plain HTTP is fine in tests): stored seqs are removed, retry seqs are kept, and a 503 keeps everything.

## Checks

Run `dart pub get`, `dart analyze` (no errors) and `dart test` (all pass).

Then run an end-to-end check against the live stack, which is already running with HTTPS ingest on 8443 and the worker in herdr's "services" tab:

```
cd app_bridge && dart run bin/replay.dart ../../vyana_app/test/fixtures_real_history.json --name dart1
```

1. Expect 10 containers stored and 0 rejected.
2. Run it again and expect only sleep, steps and ring to be sent.
3. Then check in QuestDB (`curl 'http://localhost:9000/exec?query=...'`) that the `dart1` install's `vitals` rows equal 862: 269 hr + 124 hrv + 124 temp + 124 spo2 + 271 distance_m + 241 kcal. This proves Python opened Dart-sealed data.

Find the iid in `.replay_dart/dart1.json`.

Write a summary to `realtime/tasks/opencode-dart-notes.md`, then reply DONE.
