# vyana_bridge

The code the Vyana app adds to send PRANA ring data to the Vyana data pipeline. It is pure Dart: no Flutter and no new native dependencies. It uses `package:cryptography` (already in the app) and `dart:io`.

```
RingHistory buckets ─▶ convert() ─▶ Watermark.filter() ─▶ containers() ─▶ sealMessage()
   (from vyana_sdk)     contract v1.1   only new data          ≤500 each       AES-256-GCM
                                                                                  │
                         server confirms ◀── POST /v1/batch ◀── outbox (seq + sealed container, saved first)
```

| File | What it does |
| --- | --- |
| `lib/src/ring_adapter.dart` | Ring buckets → readings. 0 = missing; UTC seconds → ms; sleep codes 0xF1–0xF4; units. `Watermark`, `containers`, `ringId` (HMAC of the MAC; the raw MAC never leaves the phone) |
| `lib/src/sealer.dart` | `wrapDek`, `sealMessage`, byte-compatible with the server (spec v1) |
| `lib/src/store.dart` | `BridgeStore`: install ID, device key, seq, watermark, outbox. `JsonFileStore` for CLI and tests; the doc comment has the Drift tables for the app |
| `lib/src/uploader.dart` | `VyanaUploader.registerIfNeeded`, `syncHistory`, `uploadPending`: batches of 200, delete only what is confirmed, back off on errors |
| `lib/src/config.dart` | `BridgeConfig`: server address, token and trust, from the pairing code or build settings |
| `lib/src/pinning.dart` | An `HttpClient` that talks only to the certificate in the pairing code |
| `bin/replay.dart` | Upload a real ring capture to a running stack, as the app will |

## Modes

- **Plain mode** (default server): `BridgeConfig.fromPairingUri(qrText)`. No registration. Containers are readable JSON inside HTTPS, and the server's certificate is pinned by the fingerprint in the code. The outbox then holds readable readings until they are confirmed.
- **Sealed mode:** the containers are encrypted with the device key, as in the diagram.

## Using it in the app (on a branch)

```dart
final config = BridgeConfig.fromPairingUri(scannedQrText);       // throws FormatException for anything else
final uploader = config.uploader();
// sealed mode only: await uploader.registerIfNeeded(store, config.orgPublicKey);
final result = await uploader.syncHistory(store, ringHistoryBuckets, RingInfo(
    macAddress: savedRing.macAddress, firmware: basic.firmwareVersion, battery: basic.batteryPower,
    platform: Platform.operatingSystem, appVersion: pkg.version, sdkVersion: '0.2.7',
    tz: await FlutterTimezone.getLocalTimezone(), tzOffsetMin: DateTime.now().timeZoneOffset.inMinutes));
// call uploadPending(store) again when the network returns or the app comes to the foreground
```

Call `syncHistory` after `RingController` finishes a ring sync (every 20 min on Android; while open on iOS). Only call it when the user has turned on "Share with Vyana", which is off by default. See `../docs/APP_INTEGRATION.md`.

## Check it

```bash
dart pub get && dart analyze && dart test     # includes exact parity with the Python adapter on real ring data
dart run bin/replay.dart ../../vyana_app/test/fixtures_real_history.json --name dart1 --pair 'vyana://pair?u=...'   # needs a running server
```
