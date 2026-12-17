# Small task: security demo script

Create exactly one file: `scripts/attack_demo.py`. Do not edit any other file.

It demonstrates that the server rejects malicious or broken input. Read `CONTRACTS.md`, `vyana_rt/crypto.py`, `vyana_rt/worker.py` and `vyana_rt/keyservice.py` first.

It connects as a phone over MQTT (paho-mqtt 2.x, `localhost:8883`, TLS with CA `certs/ca.pem`, user `phone` / `phone-dev`). It also subscribes on NATS (`vyana_rt.common.connect`) to `vyana.internal.rejected` and `vyana.internal.readings.>` to observe outcomes. It then runs these scenarios, each with a fresh uuid4 iid unless stated:

1. **Legit baseline:** register a device, send one valid `hr` container → expect it on `vyana.internal.readings.hr`.
2. **Tampered ciphertext:** flip one byte of `ct` → expect reject `bad_tag`.
3. **Edited header:** valid container, change `seq` after sealing → `bad_tag`.
4. **Relabel to another user:** take the scenario-1 device's sealed container and publish it under a second registered device's topic with `iid` changed → `subject_mismatch` or `bad_tag`.
5. **Replay:** publish the exact scenario-1 container again → it must NOT appear again on the readings channel. The worker acks duplicates silently, so check absence within 3 s.
6. **Key overwrite attempt:** publish a new registration for the scenario-1 iid with kv=1 but a different DEK → expect a rejection with reason `key_conflict` on `vyana.internal.rejected` (from the key service).
7. **Wrong org key:** a registration wrapped to a random X25519 public key → `unwrap_failed`.
8. **Unknown device:** a container for an iid that never registered → after the worker's retries it is rejected `unknown_key`. This can take about 60 s, so allow `--skip-slow`.
9. **Out-of-range readings:** hr 400 → the message is accepted, the live channel payload contains no reading of 400 (the worker filters invalid readings before publishing), and querying QuestDB (`http://localhost:9000/exec`) for `select count() from vitals where value > 220` and expect 0.

Print a table: scenario, expected, observed, PASS/FAIL. Exit 1 if any FAIL. If you discover the server does not behave as expected, report that honestly in the output and in `tasks/opencode-findings.md`; do not change server code.

Check it imports with `--help`. Reply "DONE".
