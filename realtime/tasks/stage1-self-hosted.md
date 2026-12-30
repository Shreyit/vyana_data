# Stage 1: self-hosted, TLS only

The goal is one Docker Compose package that a user runs on their own cloud VM or local PC. The
phone pairs with it by QR code and sends ring readings over HTTPS. The server validates them and
stores them. There's no end-to-end encryption in stage 1. The encrypted ("sealed") path stays in
the repo behind a setting for a later stage.

## Ground rules

- Work in `vyana_data` only. Do not change `vyana_app`.
- Branch: `git switch -c stage1-self-hosted` (this carries the current uncommitted work). **Do not
  commit**: the user commits.
- No wording in code, docs or commit text about who asked for this work or why. Describe the
  product only.
- Keep the sealed mode working. The existing 48 Python tests and 13 Dart tests must still pass.
- Match the surrounding code style: comment density, naming, short docstrings.
- A Docker stack from another session is running on this Mac with ports 8443/8883 open to the
  Wi-Fi. Stop it first with `./scripts/down.sh` (keeps data). From then on, you own the Docker stack.

## Design decisions (already made)

| Topic | Decision |
|---|---|
| Mode | `VYANA_MODE=plain` (default) or `sealed`. |
| Plain envelope | Same `/v1/batch` endpoint and NATS subject `vyana.v1.data.<iid>.<type>`, same `Nats-Msg-Id = iid:seq`. Envelope: `{"v":1,"enc":"none","iid","seq","type","ts","readings":[...]}`. |
| Downgrade guard | Plain mode accepts only `enc:"none"`. Sealed mode rejects `enc:"none"` (`reason: plaintext_not_allowed`). Each server runs one mode only. |
| Registration | Not needed in plain mode. `/v1/register` returns 404 (or `{"stored":true}` no-op). Pick one and document it. The iid is still a random UUID made on the phone. |
| Key service | Only in sealed mode: compose profile `sealed`. The plain stack must start on a clean clone **without** `../crypto_poc`. Verify that `docker compose config` and `up` don't need the secret file. |
| Auth | One random upload token per server, generated at setup and stored in `.env` (`VYANA_INGEST_TOKEN`). Ingest refuses to start in plain mode if the token is empty or `phone-dev`, unless `VYANA_DEV=1`. Per-phone tokens wait for later. |
| Passwords | Generated at setup: the NATS `svc` password (NATS config supports `$ENV` variables) and the Grafana admin password. QuestDB stays bound to 127.0.0.1. |
| Ports | Only HTTPS ingest is published to the network. MQTT 8883, NATS 4222, QuestDB, Grafana and Prometheus all stay on 127.0.0.1. Remove MQTT from `VYANA_PHONE_BIND`. |
| TLS, local PC | Setup creates one self-signed server certificate (EC P-256, about 10 years), and ingest serves it on `${VYANA_BIND:-0.0.0.0}:8443`. The phone **pins its SHA-256 fingerprint**, so IP changes need no reissue. |
| TLS, cloud VM with a domain | Compose profile `domain`: Caddy on 80/443 with automatic Let's Encrypt for `VYANA_DOMAIN`, proxying to ingest on the internal Docker network. In this profile ingest publishes no port. Ingest needs a no-TLS option for that case, bound to the internal network only. |
| Setup | Must work on Mac, Linux and Windows (Docker Desktop), so no bash or openssl on the host. Use a one-shot container: `docker compose run --rm setup` writes `.env`, the certificate and the tokens using Python `cryptography`, and is idempotent (`--force` regenerates). |
| Pairing | `docker compose run --rm setup pair` prints a QR code in the terminal and writes `pairing.png`. Payload: `vyana://pair?u=<https url>&t=<token>&fp=<sha256 hex of cert DER>`. Leave `fp` empty in domain mode, where normal certificate validation applies. Use a pure-Python QR library (`segno`, MIT, no dependencies). |
| Forget | Must work without the key service. In plain mode, `vyana-forget` writes the revocation to `VYANA_REVOKED` itself and publishes `SUBJ_FORGET`, then deletes rows and lake files as today. Check that ingest/worker refuse a revoked iid in plain mode. |
| Naming | The stream stays `VYANA_SEALED` for compatibility. Add a comment that it holds plain envelopes in plain mode. |

## Work, in order

1. **Server, plain mode:** `ingest.py` (validate the plain shape and limits: `READING_TYPES`,
   `seq >= 1`, `0 < len(readings) <= MAX_READINGS`, the existing size caps) and `worker.py` (the
   `enc:"none"` branch skips the DEK and decryption, and the rest of `handle_batch` is unchanged).
   Plus the downgrade guard, and unit tests for both, including the guard.
2. **Forget without the key service,** with a test.
3. **Compose and install:**
   - `sealed` and `domain` profiles, the `setup` service, `.env.example`, generated passwords and
     token, the ports policy above, and a Caddyfile.
   - Update `up.sh` and `down.sh`. They're optional helpers now: `docker compose up -d` must be enough.
   - Prometheus targets without the key service.
4. **Pairing:** the `pair` command, the QR code, `pairing.png`.
5. **Clients:**
   - `vyana-replay --plain` and `--pair <uri>`.
   - In `app_bridge`: `BridgeConfig.fromPairingUri()` plus plain upload (adapter, watermark and
     outbox stay as they are), and fingerprint pinning in the uploader through
     `HttpClient.badCertificateCallback` that compares the SHA-256 of `cert.der` with `fp`. Accept
     only on a match. An empty `fp` means normal validation.
   - Dart tests: parse the URI, pin match/mismatch, plain envelope shape.
6. **Docs:**
   - `docs/INSTALL.md`, one page for users:
     - two paths (local PC; cloud VM with a domain);
     - updates (`docker compose pull && docker compose up -d`) and backups;
     - one plain line telling users to turn on disk encryption, because data is stored unencrypted
       on their server.
   - Update `docs/PHONE_TEST.md`, the README and `CONTRACTS.md` (plain envelope, mode, downgrade rule).

## Acceptance test (run it all, report the numbers)

1. **Fresh install:** a fresh clone in a scratch directory with no `../crypto_poc` and no existing
   volumes (use a separate compose project name). `docker compose run --rm setup`, then
   `docker compose up -d`. Healthy without the key service.
2. **First sync over the Mac's Wi-Fi IP:** replay `../../vyana_app/test/fixtures_real_history.json`
   with the pairing URI, from both clients:
   - `vyana-replay --pair ...`
   - `dart run bin/replay.dart ... --pair ...`

   Expected: 10 containers stored, 0 rejected. QuestDB for that iid: vitals 1153, sleep 598,
   steps 271, blood_pressure 263, biomarkers 446, ring_info 1.
3. **Re-sync:** 105 readings and 3 containers sent, 0 duplicate rows.
4. **Wrong token:** 401. A wrong fingerprint in the Dart client: connection refused.
   `enc:"none"` sent to a sealed-mode server: rejected.
5. **Forget** deletes that iid everywhere with no key service running. Later uploads for it are refused.
6. **Ports:** `lsof` shows only 8443 on `*`, everything else on 127.0.0.1.
7. **Domain profile:** at least `docker compose --profile domain config` validates and the
   Caddyfile is correct. A real certificate needs a public domain, so say you couldn't test that
   part rather than claiming it.
8. **Existing suites:** Python and Dart tests all pass, and dbt build passes on the new data.

## When done

Write `tasks/stage1-report.md`:
- what changed (files);
- decisions you had to make yourself;
- every acceptance result with numbers;
- anything that failed or was skipped, stated plainly;
- open items for later (per-phone tokens, phone outbox encryption, Raspberry Pi images, the app branch).

Then stop and leave the stack running on 127.0.0.1 only.
