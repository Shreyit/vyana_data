# Small task: live-channel tap script

Create exactly one file: `scripts/live_tap.py`. Do not edit any other file.

It is a small CLI that subscribes to the decrypted live channel `vyana.internal.readings.>` on NATS (`nats://localhost:4222`, user `svc`, password `svc-dev`; read `vyana_rt/common.py` and reuse `common.connect`). It prints one compact line per message:

```
HH:MM:SS  <iid first 8 chars>  <type>  seq=<n>  <n readings>  <short summary, e.g. bpm 62–71 or stages deep,rem>
```

It also subscribes to `vyana.internal.rejected` and prints those in a distinct `REJECT` line.

- Options: `--type hr` to filter, `--iid PREFIX` to filter.
- On Ctrl+C, print totals per type.
- This is the hook that a future AI/alerting agent would use, so put that in the module docstring.
- Run it via `uv run python scripts/live_tap.py --help` to check it imports.

Reply "DONE".
