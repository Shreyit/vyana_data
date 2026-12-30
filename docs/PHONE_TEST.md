# Phone test: real ring → app → this Mac

The whole pipeline runs in Docker on one Mac. A phone on the same Wi-Fi sends its ring data to it over
HTTPS. No cloud server is involved. To install a server for daily use, see [INSTALL.md](INSTALL.md).

```
PRANA ring ─Bluetooth─▶ app (debug build with app_bridge) ─Wi-Fi, HTTPS :8443─▶ Mac
                                                                         │ Docker
                             ingest → NATS (JetStream) → worker → QuestDB → Grafana
                                                       archiver → lake/ (Parquet) → dbt
```

This is plain mode: HTTPS protects the readings on the way, and the server stores them readable.

## 1. Start the stack and get the pairing code (Mac)

```bash
cd vyana_data/realtime
docker compose run --rm setup
docker compose up -d --build
docker compose run --rm setup pair --host "$(ipconfig getifaddr en0)"
```

If `.env` has `VYANA_BIND=127.0.0.1`, change it to `0.0.0.0` first, or the phone can't reach port 8443.
Only that port opens to the Wi-Fi.

The last command prints a QR code and the same code as text:
`vyana://pair?u=<https url>&t=<upload token>&fp=<certificate fingerprint>`. The phone trusts only the
certificate with that fingerprint, so a new Wi-Fi address needs a new code but no new certificate.
Treat the code like a password.

## 2. Check that the phone can reach the Mac

Join the same Wi-Fi and open `https://<Mac IP>:8443/healthz` in the phone's browser. A certificate
warning is expected, because the browser doesn't know the pin. Continue past it to see `{"ok":true}`.

## 3. Build the app with the bridge (app branch)

The bridge isn't in the app yet. On an app branch:

1. Add the dependency in `pubspec.yaml`:
   ```yaml
   vyana_bridge:
     path: ../vyana_data/app_bridge
   ```
2. Hook the bridge in right after `RingRepository.sync()` returns (see `APP_INTEGRATION.md`):
   ```dart
   final config = BridgeConfig.fromEnvironment(); // later: BridgeConfig.fromPairingUri(scannedText)
   if (config.isConfigured && shareEnabled) {
     await config.uploader().syncHistory(store, history.toJson(), ringInfo);
   }
   ```
3. On iOS, add `NSLocalNetworkUsageDescription` to `ios/Runner/Info.plist` (for example "Sends your
   ring data to your Vyana server on this network"). iOS asks for Local Network permission before the
   app can reach an address on the Wi-Fi.
4. Run the build with the code from step 1:
   ```bash
   flutter run --dart-define=VYANA_PAIRING_URI='vyana://pair?u=...'
   ```

A build without the code has `isConfigured == false`, so sharing stays off.

## 4. Watch it arrive (Mac)

| What | Where |
|---|---|
| Charts (use the 24-hour range: the ring records every 15–30 min) | Grafana `http://localhost:3000` → Vyana → Live vitals. Login `admin` / `VYANA_GRAFANA_PASSWORD` in `.env` |
| Service logs | `docker compose logs -f ingest worker` |
| Raw rows | QuestDB `http://localhost:9000`, for example `select * from vitals order by ts desc limit 50` |
| Daily summaries | `docker compose restart archiver` to export finished hours now, then `./run_dbt.sh` |

To check the path without a phone, use the Dart client with the same code:

```bash
cd vyana_data/app_bridge
dart run bin/replay.dart ../../vyana_app/test/fixtures_real_history.json --name lan1 --pair 'vyana://pair?u=...'
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The phone browser can't open `/healthz` | Different networks, or the Wi-Fi isolates clients (common on office and guest networks). Use a home router or the Mac's hotspot. Check `VYANA_BIND`. |
| The page loads only on the Mac | The macOS firewall is blocking it. Allow incoming connections for Docker (System Settings → Network → Firewall). |
| Handshake error in the app | The certificate isn't the one in the code, for example after `setup --force`. Pair again. |
| `HTTP 401` | The token changed. Pair again. |
| `HTTP 403 (revoked)` | This install was deleted with `forget`. Reinstall the app to get a new install ID. |
| `sealed_not_allowed` or `plaintext_not_allowed` | The app and the server are in different modes. |
| Nothing arrives overnight | The Mac went to sleep. Run `caffeinate -dims` in a terminal during the test. |

## Stop

```bash
./scripts/down.sh          # stop everything, keep data
./scripts/down.sh --wipe   # stop everything and delete the stored data
```

## Sealed mode

End-to-end encryption is still in development, as a separate kind of server (`VYANA_MODE=sealed`). Use
its own copy of the folder, because one server keeps one mode:

```bash
VYANA_BIND=0.0.0.0 ./scripts/up.sh --sealed --lan
./scripts/phone_config.sh     # then: flutter run --dart-define-from-file=<path>/certs/phone_config.json
```
