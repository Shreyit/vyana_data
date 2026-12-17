# Small task: tests for the hardening changes

Create exactly one file: `tests/test_hardening.py`. Do not edit any other file. Read `vyana_rt/worker.py`, `vyana_rt/keyservice.py`, `vyana_rt/questdb_schema.py` and `vyana_rt/crypto.py` first. They were just changed, and `tests/test_decrypt_path.py` shows how to fake NATS messages and clients.

Pure tests, no network:

1. **`questdb_schema.num`:**
   - Rejects `True`, `"60"`, `float("nan")` and `float("inf")`.
   - `num(60.5, integer=True)` raises.
   - `num(60.0, integer=True) == 60`.
2. **`to_rows`:** hr `{"t": now, "bpm": True}` is dropped; hr `{"t": now, "bpm": "70"}` is dropped.
3. **`canonical("hr", {"t":1, "bpm":60, "extra":"x"}) == {"t":1, "bpm":60}`.** Also, `Worker.handle_batch` publishes live readings without the extra field: capture `nc.publish` payloads.
4. **`crypto.open_message`** with a valid seal of a payload whose gunzipped size exceeds `MAX_PLAINTEXT`. Build it by sealing manually with AESGCM over `gzip.compress(b"[" + b"0," * 600000 + b"0]")`, using `msg_aad`. It raises `ValueError`, and `Worker.open` maps it to `Reject("bad_payload")`.
5. **`Worker.dek`:**
   - When `nc.request` raises `nats.errors.TimeoutError` → `Reject` with reason `key_service_unavailable` and `retry == -1`.
   - When it raises `nats.errors.NoRespondersError` → same.
   - Reply `{"ok":false,"error":"revoked"}` → reason `revoked`, `retry is None`.
6. **`Worker.forget(iid)`:**
   - Removes cached deks and the seen-set for that iid.
   - A later `Worker.open` on that iid raises `Reject("revoked")` without calling `nc.request`.
7. **`Worker.handle_batch`** with a message whose data is `b"[1,2]"` (valid JSON, not an object) → `term()` called and the batch continues: a second valid message in the same batch is still acked.
8. **`Worker.reject`** with `retry=-1` and `num_delivered=1000` → `nak` (not `term`).
9. **`KeyService.check`** (construct with dummy args: `KeyService(None, None, None, None, None)`):
   - A non-dict reg → `"bad_json"`.
   - consent `[["core"]]` → `"bad_consent"`, with no exception.
   - kv `True` → `"bad_kv"`.
   - An iid in `svc.revoked` → `"revoked"`.

Run `uv run --no-sync pytest -q` (the whole suite) and make it pass. If a test reveals a real bug, do not fix the code; write it to `tasks/opencode-findings.md`. Reply "DONE" with the pass count.
