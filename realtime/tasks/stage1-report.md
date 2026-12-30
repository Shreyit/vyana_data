# Stage 1 report: self-hosted, TLS only

Date: 2026-12-30. Branch `stage1-self-hosted`, nothing committed. `vyana_app` was not changed.

**Result:** the server installs with Docker alone, pairs by QR code, and stores real ring data in plain
mode. Every acceptance check that can run on this Mac passed. Not tested: a real Let's Encrypt
certificate, a real cloud VM, Windows, and a physical phone.

## Acceptance results

| # | Check | Result |
|---|---|---|
| 1 | Fresh clone, no `crypto_poc`, new volumes | Pass. Setup took 159 s (image build included), start to healthy 11 s. No key service. Starting without setup stops with "Not set up yet". |
| 2 | First sync over the Wi-Fi IP, Python client | Pass. 10 containers stored, 0 rejected. vitals 1153, sleep 598, steps 271, blood_pressure 263, biomarkers 446, ring_info 1 |
| 2 | Same, Dart client | Pass. Identical numbers |
| 3 | Re-sync, both clients | Pass. 105 readings, 3 containers each. No new rows except `ring_info` (1 → 2, one row per sync by design) |
| 4 | Wrong token | Pass. 401 in curl and the Dart client; all 10 containers stay in the outbox |
| 4 | Wrong fingerprint | Pass. Dart: handshake error. Python: stops before sending |
| 4 | Forged chain (impostor sends the real certificate along) | Pass. Refused, server received nothing |
| 4 | `enc:"none"` to a sealed server | Pass. 10 of 10 rejected; reason `plaintext_not_allowed` |
| 5 | Forget without a key service | Pass. 2,733 rows and 13 queued messages removed, 809 Parquet files rewritten. The other install was untouched. Later uploads get 403, also after a restart. The worker also refuses it when ingest is bypassed |
| 6 | Ports | Pass. Only 8443 on `*`, the rest on 127.0.0.1 |
| 7 | Domain profile | Config and Caddyfile validate. Ran end to end with `VYANA_DOMAIN=localhost` and Caddy's own test certificate: 10 stored, ingest not published, other paths 404, HTTP redirects. **A real Let's Encrypt certificate was not tested** (needs a public domain) |
| 8 | Python tests | Pass. 71 (48 existing, 23 new) |
| 8 | Dart tests | Pass. 21 (13 existing, 8 new), analyzer clean |
| 8 | dbt build on the new data | Pass. 68 of 68 (12 models, 56 tests) |

Also checked:

- **Sealed mode:** Python and Dart replay, simulator and forget work. In containers and with the services on the host.
- **Backup and restore:** after deleting the volumes, `.env`, certificate and lake, a restore brought back
  the same data, a paired phone kept working, and a deleted install stayed refused.
- **`setup --force`:** the old pairing code stops working and a new one works.
- **Linux file ownership:** checked in a container: the services can read the key and write the lake, the
  owner can read `.env` and the lake, and other users can read neither.
- **QR code:** `pairing.png` decodes to exactly the printed code.

## Decisions made while building

| Topic | Choice and reason |
|---|---|
| `/v1/register` in plain mode | 404 `registration_not_used`, so a client in the wrong mode notices. |
| Two ingest services | `ingest` (profile `local`) and `ingest-domain` (profile `domain`), because one Compose service can't publish a port in only one profile. Setup writes `COMPOSE_PROFILES`, so `docker compose up -d` is enough. |
| Address in the QR code | A container can't see the computer's Wi-Fi address. `pair` asks for it or takes `--host`, and remembers it. |
| Certificate pin | `badCertificateCallback` alone may be shown any certificate in the chain, so the client also compares the certificate the connection uses before sending the token. No system roots are trusted when a pin is set. |
| MQTT password | Also generated, though the port is local only. |
| Mode is fixed at first setup | Setup refuses to change it later, even with `--force`. |
| Forget on an install with device keys | Refused in plain mode, since its keys would be left behind. |
| Revoked install | 403 from ingest. If the check itself fails, 503, so nothing is stored by mistake. |
| Update command | `docker compose pull && docker compose up -d` is not enough: there are no published images yet. The guide uses `git pull` and `up -d --build`. |
| Backup and restore | Added as Compose commands, so they work without bash. |

## Problems found and fixed

- **Deletion could race with writing.** A pause didn't cover a fetch already open, so the worker could
  write while `vyana-forget` was swapping tables. This was there before, in sealed mode too. No test covers it yet.
- Lake files were readable only by the container user, which would stop dbt on a Linux host.
- Prometheus lost the ingest target when either ingest name didn't exist.
- The Dart client refused setup's certificate as a dev CA, so `up.sh --sealed` still creates a real dev CA.

## State of this Mac

- The `vyana-rt` stack is running in plain mode, every port on 127.0.0.1. For a phone test, set
  `VYANA_BIND=0.0.0.0` in `.env` and run `docker compose up -d`.
- The existing data was kept: 4,618 vitals rows from 10 installs. Grafana's password was changed from
  `admin` to the one in `.env`.
- Installs registered before in sealed mode can no longer upload here, and deleting them needs the key service.
- The old dev certificate was kept and its key file is readable by every user of this Mac. Run
  `docker compose run --rm setup --force` before pairing a real phone.
- `down.sh`, `up.sh` and `docker compose` changed: the `app` profile, `--docker` and `VYANA_PHONE_BIND` are gone.

## Open items

- **App branch:** scan screen, off by default, and the wording that data is stored unencrypted on the server.
- **Phone outbox:** in plain mode it holds readable readings until they are confirmed.
- **Pairing with a different server:** the watermark carries over, so older history is not sent to the new one. Keep one bridge store per server.
- **Consent:** plain mode has no registration, so the `devices` table stays empty and consent is not recorded.
- **Per-phone tokens:** today everyone paired with a server shares one token.
- **Published images** for Intel and ARM, including a Raspberry Pi test (memory use not measured). The
  images build on the user's machine for now.
- **Pinned versions:** QuestDB, Prometheus and Grafana still use `latest`.
- **Tests on a cloud VM, Windows and a real phone.**
- `Vyana – Live vitals-*.json` is an old Grafana export that logs a harmless error at every start.

## Files

- **Server:** `vyana_rt/` `ingest.py`, `worker.py`, `forget.py`, `common.py`, `crypto.py`, `keyservice.py`,
  `archiver.py`, `replay.py`, new `setup.py`
- **Install:** `docker-compose.yml`, `.env.example`, `.gitignore`, `infra/caddy/Caddyfile`, `infra/nats/nats.conf`,
  `infra/prometheus/` (two files), `scripts/` `up.sh`, `down.sh`, `phone_config.sh`, `check_dashboards.py`,
  `pyproject.toml`, `uv.lock` (adds `segno`)
- **Bridge:** `app_bridge/lib/src/` `config.dart`, `uploader.dart`, `sealer.dart`, `store.dart`, new `pinning.dart`; `bin/replay.dart`
- **Tests:** `tests/test_plain_mode.py`, `tests/test_setup.py`, `app_bridge/test/plain_mode_test.dart`,
  `app_bridge/test/certs/` (throwaway test keys; a secret scanner may flag them)
- **Docs:** `docs/INSTALL.md` (new), `docs/PHONE_TEST.md`, `docs/STACK.md`, `docs/APP_INTEGRATION.md`, both READMEs,
  `app_bridge/README.md`, `CONTRACTS.md`, `docs/TEST-2.md`
