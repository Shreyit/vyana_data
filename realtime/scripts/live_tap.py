#!/usr/bin/env python3
"""Live tap on the decrypted NATS channels for development and debugging.

This is the hook that a future AI/alerting agent would use: it subscribes to
the decrypted live readings channel (`vyana.internal.readings.>`) and to the
rejected-message channel (`vyana.internal.rejected`), printing one compact
line per message with a short human-readable summary of the readings. Filters
allow narrowing to one reading type (`--type`) or one install ID prefix
(`--iid`), and on Ctrl+C it prints per-type message totals.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

# Allow running directly as `python scripts/live_tap.py` from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vyana_rt import common  # noqa: E402

READING_TYPES = ("hr", "hrv", "spo2", "resp", "steps", "sleep", "session")


def fmt_num(value: object) -> str:
    """Format a number compactly, dropping a trailing .0 for whole floats."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.1f}"
    return str(value)


def fmt_range(values: list[float]) -> str:
    lo, hi = min(values), max(values)
    if lo == hi:
        return fmt_num(lo)
    return f"{fmt_num(lo)}\u2013{fmt_num(hi)}"


def summarize(kind: str, readings: list[dict]) -> str:
    """Return a short summary for one container of readings."""
    if not readings:
        return "(empty)"
    if kind == "hr":
        values = [r["bpm"] for r in readings if "bpm" in r]
        return f"bpm {fmt_range(values)}" if values else "(no bpm)"
    if kind == "hrv":
        values = [r["rmssd_ms"] for r in readings if "rmssd_ms" in r]
        return f"rmssd {fmt_range(values)}" if values else "(no rmssd)"
    if kind == "spo2":
        values = [r["pct"] for r in readings if "pct" in r]
        return f"pct {fmt_range(values)}" if values else "(no pct)"
    if kind == "resp":
        values = [r["brpm"] for r in readings if "brpm" in r]
        return f"brpm {fmt_range(values)}" if values else "(no brpm)"
    if kind == "steps":
        total = sum(int(r.get("count", 0)) for r in readings)
        dur = sum(int(r.get("dur_s", 0)) for r in readings)
        return f"steps {total} ({dur}s)"
    if kind == "sleep":
        stages = list(dict.fromkeys(str(r.get("stage")) for r in readings if "stage" in r))
        return f"stages {','.join(stages)}" if stages else "(no stages)"
    if kind == "session":
        kinds = list(dict.fromkeys(str(r.get("kind")) for r in readings if "kind" in r))
        names = list(dict.fromkeys(str(r.get("name")) for r in readings if r.get("name")))
        summary = f"kind {','.join(kinds)}" if kinds else "(session)"
        if names:
            summary += f" ({','.join(names)})"
        return summary
    return f"{len(readings)} readings"


def clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tap decrypted live Vyana readings and rejections from NATS.",
    )
    parser.add_argument("--type", choices=READING_TYPES, help="only show readings of this type")
    parser.add_argument("--iid", metavar="PREFIX", help="only show messages for this iid prefix")
    return parser


async def pump(sub, out: asyncio.Queue) -> None:
    async for msg in sub.messages:
        await out.put(msg)


async def run(args: argparse.Namespace) -> None:
    totals: Counter[str] = Counter()
    rejected_total = 0

    nc = await common.connect("live-tap")
    readings_sub = await nc.subscribe(f"{common.SUBJ_READINGS}.>")
    rejected_sub = await nc.subscribe(common.SUBJ_REJECTED)

    queue: asyncio.Queue = asyncio.Queue()
    pumps = [
        asyncio.create_task(pump(readings_sub, queue)),
        asyncio.create_task(pump(rejected_sub, queue)),
    ]

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, stop.set)
    except NotImplementedError:
        pass

    print(
        f"Tapping {common.SUBJ_READINGS}.> and {common.SUBJ_REJECTED} "
        f"on {common.NATS_URL} (Ctrl+C to stop)",
        flush=True,
    )

    readings_prefix = f"{common.SUBJ_READINGS}."
    try:
        while not stop.is_set():
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=0.25)
            except TimeoutError:
                continue

            try:
                payload = json.loads(msg.data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                print(f"{clock()}  WARN  unparseable message on {msg.subject}", flush=True)
                continue

            if msg.subject == common.SUBJ_REJECTED:
                iid = str(payload.get("iid") or "")
                if args.iid and iid and not iid.startswith(args.iid):
                    continue
                rejected_total += 1
                parts = [clock(), "REJECT", str(payload.get("reason", "unknown"))]
                if payload.get("subject") is not None:
                    parts.append(f"subject={payload['subject']}")
                if iid:
                    parts.append(f"iid={iid[:8]}")
                if payload.get("seq") is not None:
                    parts.append(f"seq={payload['seq']}")
                print("  ".join(parts), flush=True)
                continue

            if not msg.subject.startswith(readings_prefix):
                continue
            kind = msg.subject[len(readings_prefix):]
            iid = str(payload.get("iid") or "")
            seq = payload.get("seq")
            readings = payload.get("readings") or []
            if args.type and kind != args.type:
                continue
            if args.iid and not iid.startswith(args.iid):
                continue
            totals[kind] += 1
            summary = summarize(kind, readings)
            print(
                f"{clock()}  {iid[:8]}  {kind}  seq={seq}  {len(readings)}  {summary}",
                flush=True,
            )
    finally:
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        await readings_sub.unsubscribe()
        await rejected_sub.unsubscribe()
        await nc.close()

    print("\nTotals by type:", flush=True)
    if totals:
        for kind in READING_TYPES:
            if totals[kind]:
                print(f"  {kind}: {totals[kind]} message(s)", flush=True)
        for kind in sorted(set(totals) - set(READING_TYPES)):
            print(f"  {kind}: {totals[kind]} message(s)", flush=True)
    else:
        print("  (no readings)", flush=True)
    print(f"  rejected: {rejected_total} message(s)", flush=True)


def main() -> None:
    args = build_parser().parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
