# Small task: unit tests for the decrypt path

Create exactly one file: `tests/test_decrypt_path.py`. Do not edit any other file. Run it with `uv run pytest tests/test_decrypt_path.py -q` and make it pass. If a test reveals a real bug in the code under test, do not fix the code; write the finding to `tasks/opencode-findings.md`.

Code under test: `vyana_rt/questdb_schema.py` (`to_rows`) and `vyana_rt/worker.py` (`Worker.open`, `Worker.handle_batch`). Read both, plus `CONTRACTS.md`.

Tests to write (pure, no network). Use fake objects for NATS messages: `.subject`, `.data`, `.metadata.num_delivered`, and async `ack`/`nak`/`term`. Use a fake `nc` with async `request`/`publish`, and a fake sender with `row()`/`flush()`.

1. `to_rows`:
   - Every type maps to the right table and columns.
   - Out-of-range values are dropped and counted (hr 250, spo2 70, steps negative).
   - A future timestamp (> now + 10 min) is dropped.
   - A sleep end before its start is dropped.
   - An unknown stage is dropped.
2. `Worker.open`, using real crypto (`vyana_rt.crypto.new_dek`, `seal_message`) with a fake `nc.request` that returns `{"ok":true,"dek":b64}`:
   - A valid container opens.
   - Subject iid ≠ envelope iid → `Reject("subject_mismatch")`.
   - Tampered ct → `bad_tag`.
   - Edited header seq → `bad_tag`.
   - Unknown key response → `Reject` with `retry=True`.
3. `Worker.handle_batch`:
   - The same message twice in one batch → one written set of rows, both acked.
   - A message seen in a previous batch → acked as duplicate, no rows.
   - `sender.flush` raising → all accepted messages nak'd, none acked.
   - A bad message → `term()` called.

Use `pytest-asyncio` (`asyncio_mode = auto` is already set). Reply "DONE" with the pass count.
