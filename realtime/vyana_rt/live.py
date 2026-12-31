"""A simulated PRANA ring and phone, live (`vyana-live`).

The ring measures on its own schedule and keeps its records in memory, in the SDK's own format (the
same shape as vyana_app/test/fixtures_real_history.json). Every few minutes the phone reads the ring's
whole memory and runs one sync through the exact path of `vyana-replay`: convert → watermark → batch →
HTTPS → keep only what the server confirmed.

    ring (measures every 30 min, keeps 7 days) ──sync every 5 min──▶ phone ──HTTPS──▶ server

What it reproduces, as in the app and ring:
  * readings exist only after the ring takes them; steps fill in their 30-minute slot as it runs
  * a night of sleep appears in the ring only once the person wakes up
  * a sync while the person is asleep does not ask for sleep (app bug 19)
  * the phone can be away (--offline) and then catches up from the ring's memory
  * the ring forgets records older than its memory (--memory-days)

    uv run vyana-live --pair 'vyana://pair?u=...'                         # real time, sync every 5 min
    uv run vyana-live --pair '...' --name live2 --days 2 --speed 600      # 2 days in ~5 minutes, then live
    uv run vyana-live --pair '...' --name live3 --days 3 --speed 900 --offline 30h:20h
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import time
from datetime import datetime, timedelta, timezone

from . import replay

SLOT = 30 * 60                      # this ring stores one record per 30 minutes (see the real capture)
DEEP, LIGHT, REM, AWAKE = 0xF1, 0xF2, 0xF3, 0xF4


def parse_duration(text: str) -> float:
    """'90s', '5m', '30h', '2d' or plain minutes → seconds."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    text = text.strip().lower()
    if text and text[-1] in units:
        return float(text[:-1]) * units[text[-1]]
    return float(text) * 60


class Ring:
    """The ring's memory. Records are generated on a fixed grid, so the same moment always gives the
    same record (a sync that reads it twice sees identical data, as with the real ring)."""

    def __init__(self, seed: int, tz_offset_min: int, memory_days: float, measure_every_s: int):
        self.seed, self.tz = seed, timezone(timedelta(minutes=tz_offset_min))
        self.memory_s, self.every = memory_days * 86400, measure_every_s

    def rng(self, *key) -> random.Random:
        return random.Random(repr((self.seed,) + key))   # stable across runs, unlike hash()

    def night(self, day: datetime) -> tuple[int, int]:
        """Bedtime and wake time (unix seconds) for the night that starts on local `day`."""
        r = self.rng("night", day.date().toordinal())
        bed = day.replace(hour=23, minute=0, second=0, microsecond=0) + timedelta(minutes=r.randint(-40, 70))
        wake = bed + timedelta(minutes=r.randint(330, 500))
        return int(bed.timestamp()), int(wake.timestamp())

    def nights(self, start: int, end: int):
        day = datetime.fromtimestamp(start, self.tz) - timedelta(days=1)
        while day.timestamp() < end:
            yield self.night(day)
            day += timedelta(days=1)

    def asleep(self, t: int) -> bool:
        return any(bed <= t < wake for bed, wake in self.nights(t - 86400, t + 1))

    def history(self, now: int) -> dict:
        """Everything the ring would return to a sync at `now`."""
        oldest = int(now - self.memory_s)
        out = {k: [] for k in ("steps", "sleep", "heartRate", "bloodPressure", "combined", "invasive", "sport")}
        first = (oldest // self.every + 1) * self.every
        for t in range(first, now + 1, self.every):
            r = self.rng("m", t)
            asleep = self.asleep(t)
            hour = datetime.fromtimestamp(t, self.tz).hour + datetime.fromtimestamp(t, self.tz).minute / 60
            day_curve = math.sin((hour - 9) / 24 * 2 * math.pi)        # peaks mid-afternoon
            hr = round((56 if asleep else 72) + 8 * day_curve + r.gauss(0, 4))
            out["heartRate"].append({"startTimeStamp": t, "heartRate": hr})
            out["bloodPressure"].append({"startTimeStamp": t + 5, "systolicBloodPressure": round(r.gauss(116, 6)),
                                         "diastolicBloodPressure": round(r.gauss(76, 4)), "mode": 1})
            spo2 = min(100, round(r.gauss(95.5 if asleep else 97.5, 1.2)))
            out["combined"].append({"startTimeStamp": t + 10, "step": 0, "heartRate": 0, "systolicBloodPressure": 0,
                                    "diastolicBloodPressure": 0, "bloodOxygen": spo2, "respirationRate": 0,
                                    "hrv": max(10, round(r.gauss(55 if asleep else 38, 8))), "cvrr": 4,
                                    "bloodGlucose": round(r.gauss(5.4, 0.4), 1), "fat": 0.0,
                                    "temperature": round(r.gauss(35.8 if asleep else 36.4, 0.2), 1)})
            out["invasive"].append({"startTimeStamp": t + 15, "bloodGlucoseMode": 0, "bloodGlucose": 0.0,
                                    "uricAcidMode": 0, "uricAcid": round(r.gauss(290, 20)), "bloodKetoneMode": 0,
                                    "bloodKetone": 0.0, "bloodFatMode": 0,
                                    "totalCholesterol": round(r.gauss(3.6, 0.2), 2), "hdlCholesterol": 0.0,
                                    "ldlCholesterol": 0.0, "triglycerides": 0.0})
        # Steps: one record per 30-minute slot. The current slot is still filling up.
        for start in range((oldest // SLOT + 1) * SLOT, now, SLOT):
            end = min(start + SLOT, now)
            mid = (start + end) // 2
            if self.asleep(mid):
                continue
            pace = self.rng("steps", start).uniform(0, 45)              # steps per minute in this slot
            steps = int(pace * (end - start) / 60)
            if steps:
                out["steps"].append({"startTimeStamp": start, "endTimeStamp": start + SLOT, "step": steps,
                                     "distance": int(steps * 0.75), "calories": int(steps * 0.04)})
        # Sleep: a night is in the ring only after the wake-up.
        for bed, wake in self.nights(oldest, now):
            if bed < oldest or wake > now:
                continue
            r, t, detail, totals = self.rng("sleep", bed), bed, [], {DEEP: 0, LIGHT: 0, REM: 0, AWAKE: 0}
            while t < wake:
                stage = r.choices([LIGHT, DEEP, REM, AWAKE], weights=[50, 25, 20, 5])[0]
                dur = min(r.randint(300, 1800), wake - t)
                detail.append({"startTimeStamp": t, "duration": dur, "sleepType": stage})
                totals[stage] += dur
                t += dur
            out["sleep"].append({"isNewSleepProtocol": True, "startTimeStamp": bed, "endTimeStamp": wake,
                                 "deepSleepSeconds": totals[DEEP], "lightSleepSeconds": totals[LIGHT],
                                 "remSleepSeconds": totals[REM], "detail": detail})
        return out


def offline_window(spec: str | None, start: float) -> tuple[float, float] | None:
    """'30h:20h' → offline from 30 h after the start, for 20 h."""
    if not spec:
        return None
    after, length = spec.split(":")
    begin = start + parse_duration(after)
    return begin, begin + parse_duration(length)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="Simulated ring + phone that sync live through HTTPS ingest.")
    p.add_argument("--pair", metavar="URI", required=True, help="pairing code from `setup pair`")
    p.add_argument("--name", default="live1", help="simulated install (state kept in .replay/<name>.json)")
    p.add_argument("--sync-every", default="5m", help="phone sync interval, as in the app (5m to 60m; default 5m)")
    p.add_argument("--measure-every", default="30m", help="how often the ring measures (default 30m, as this ring)")
    p.add_argument("--days", type=float, default=0, help="start this many days in the past and catch up to now")
    p.add_argument("--speed", type=float, default=1, help="run the clock this many times faster until it reaches now")
    p.add_argument("--offline", metavar="AFTER:FOR", help="phone away from the ring, e.g. 30h:20h")
    p.add_argument("--memory-days", type=float, default=7, help="how far back the ring remembers (assumed 7)")
    p.add_argument("--until", help="stop after this much simulated time, e.g. 1h (default: run until Ctrl+C)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--tz-offset-min", type=int, default=330)
    p.add_argument("--quiet", action="store_true", help="one short line per sync")
    args = p.parse_args(argv)

    ring = Ring(args.seed, args.tz_offset_min, args.memory_days, int(parse_duration(args.measure_every)))
    sync_every = parse_duration(args.sync_every)
    real_start = time.time()
    sim_start = real_start - args.days * 86400
    offline = offline_window(args.offline, sim_start)
    stop_at = sim_start + parse_duration(args.until) if args.until else None
    sync_args = argparse.Namespace(pair=args.pair, plain=True, url=None, ca=None, token=None, name=args.name,
                                   mac="AA:BB:CC:DD:EE:%02X" % (args.seed % 256), firmware="2.14", battery=80,
                                   platform="android", tz="Asia/Kolkata", tz_offset_min=args.tz_offset_min)
    tz = ring.tz
    print(f"ring {args.name}: measures every {args.measure_every}, phone syncs every {args.sync_every}"
          + (f", starting {args.days:g} days ago at {args.speed:g}x" if args.days else "") + ". Ctrl+C to stop.")

    sim, totals = sim_start, {"syncs": 0, "sent": 0, "stored": 0, "rejected": 0, "skipped_offline": 0}
    try:
        while stop_at is None or sim <= stop_at:
            now = int(min(sim, time.time()))
            label = datetime.fromtimestamp(now, tz).strftime("%a %d %b %H:%M")
            if offline and offline[0] <= now < offline[1]:
                totals["skipped_offline"] += 1
                if not args.quiet:
                    print(f"{label}  phone away from the ring, no sync")
            else:
                history = ring.history(now)
                asleep = ring.asleep(now)
                if asleep:                      # app bug 19: don't ask for sleep while the person sleeps
                    history["sleep"] = []
                t0 = time.time()
                rep = replay.run(sync_args, history)
                totals["syncs"] += 1
                totals["sent"] += rep["readings_sent"]
                totals["stored"] += rep["stored"]
                totals["rejected"] += rep["rejected_by_ingest"]
                kinds = ", ".join(f"{k} {v}" for k, v in rep["sent_by_type"].items() if k != "ring") or "nothing new"
                print(f"{label}  {'asleep ' if asleep else ''}sent {rep['readings_sent'] - 1:4d} ({kinds}) "
                      f"stored {rep['stored']}/{rep['containers']} rejected {rep['rejected_by_ingest']} "
                      f"in {(time.time() - t0) * 1000:.0f} ms")
            # Next tick: fast while catching up, real time once the clock reaches now.
            sim += sync_every
            wait = sync_every / args.speed if sim < time.time() else sim - time.time()
            time.sleep(max(0.0, wait))
    except KeyboardInterrupt:
        pass
    print(json.dumps({"iid": replay.load_state(args.name)["iid"], **totals}, indent=2))


if __name__ == "__main__":
    main()
