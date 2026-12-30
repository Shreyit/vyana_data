"""PRANA ring history (vyana_sdk `queryDeviceHealthData` buckets) → pipeline readings (CONTRACTS.md v1.1).

This is the reference for what the app must do on the phone before sealing. The Dart port lives in
../app_bridge. Input is the exact shape the app already holds in `RingHistory`, the same as
vyana_app/test/fixtures_real_history.json:

    {"steps": [...], "sleep": [...], "heartRate": [...], "bloodPressure": [...],
     "combined": [...], "invasive": [...], "sport": [...]}

Rules, from the SDK and real captures (see ../docs/APP_INTEGRATION.md, "Discrepancies"):
- Ring timestamps are epoch **seconds**, true UTC. Readings use epoch **ms**.
- 0 means "not measured" (no skin contact, unsupported metric) and is never sent as a value.
- `combined` carries SpO2, HRV, temperature, respiration and glucose. Its heartRate and BP fields are
  always 0, because those have their own buckets, so they are ignored here.
- Sleep stage codes are 0xF1 deep, 0xF2 light, 0xF3 rem, 0xF4 awake (vyana_sdk SleepType).
- The SDK has no "since" query: every sync returns the ring's whole buffer. `Watermark` drops what
  was already sent. Sleep and steps are always re-sent for the last 2 days, because the ring can
  extend or recompute them. The server upserts on (ts, user, metric), so re-sending replaces rather
  than duplicates.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from pathlib import Path

SLEEP_STAGE = {0xF1: "deep", 0xF2: "light", 0xF3: "rem", 0xF4: "awake"}
BP_MODE = {0: "single", 1: "monitor", 2: "inflated"}
# SDK `invasiveComprehensiveData` field → (marker, mode field)
INVASIVE = {"bloodGlucose": ("glucose", "bloodGlucoseMode"), "uricAcid": ("uric_acid", "uricAcidMode"),
            "bloodKetone": ("ketone", "bloodKetoneMode"), "totalCholesterol": ("total_cholesterol", "bloodFatMode"),
            "hdlCholesterol": ("hdl", "bloodFatMode"), "ldlCholesterol": ("ldl", "bloodFatMode"),
            "triglycerides": ("triglycerides", "bloodFatMode")}
RESEND_WINDOW_S = 2 * 86400   # sleep and steps can change after the fact
MAX_PER_CONTAINER = 500


def ms(seconds) -> int:
    return int(seconds) * 1000


def present(x) -> bool:
    """A real measurement: a number and not the ring's 0 placeholder."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x != 0


def ring_id(mac: str, install_secret: bytes) -> str:
    """Stable, private ring identifier. The raw MAC never leaves the phone (the app already strips it
    from logs). HMAC with a per-install secret, so the same ring gets unrelated IDs for different users."""
    return hmac.new(install_secret, mac.strip().upper().encode(), hashlib.sha256).hexdigest()[:16]


def convert(history: dict) -> tuple[dict[str, list], dict[str, int]]:
    """Convert every bucket. Returns ({type: [reading, ...]}, {reason: count} of what was skipped)."""
    out: dict[str, list] = {}
    skipped: dict[str, int] = {}

    def add(rtype, reading):
        out.setdefault(rtype, []).append(reading)

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for r in history.get("steps", []):
        start, end = r.get("startTimeStamp"), r.get("endTimeStamp")
        if not (present(start) and present(end) and end > start):
            skip("steps_bad_interval")
            continue
        reading = {"t": ms(start), "count": int(r.get("step", 0)), "dur_s": int(end - start)}
        for src, dst in (("distance", "distance_m"), ("calories", "kcal")):
            if present(r.get(src)):
                reading[dst] = r[src]
        add("steps", reading)

    for r in history.get("heartRate", []):
        if present(r.get("heartRate")):
            add("hr", {"t": ms(r["startTimeStamp"]), "bpm": int(r["heartRate"])})
        else:
            skip("hr_zero")

    for r in history.get("bloodPressure", []):
        if present(r.get("systolicBloodPressure")) and present(r.get("diastolicBloodPressure")):
            add("bp", {"t": ms(r["startTimeStamp"]), "sys": int(r["systolicBloodPressure"]),
                       "dia": int(r["diastolicBloodPressure"]), "mode": BP_MODE.get(r.get("mode"), "single")})
        else:
            skip("bp_zero")

    for r in history.get("combined", []):
        t = ms(r["startTimeStamp"])
        for src, rtype, key in (("bloodOxygen", "spo2", "pct"), ("hrv", "hrv", "rmssd_ms"),
                                ("respirationRate", "resp", "brpm"), ("temperature", "temp", "celsius")):
            if present(r.get(src)):
                add(rtype, {"t": t, key: r[src]})
            else:
                skip(f"combined_{src}_zero")
        if present(r.get("bloodGlucose")):
            add("biomarker", {"t": t, "marker": "glucose", "value": r["bloodGlucose"], "mode": "estimated"})

    for r in history.get("invasive", []):
        t = ms(r["startTimeStamp"])
        for src, (marker, mode_field) in INVASIVE.items():
            if present(r.get(src)):
                # The SDK's mode is 0 for the ring's own optical estimate. We have no ground truth for
                # other values, so anything non-zero is passed on as "unknown" rather than "measured".
                mode = "estimated" if r.get(mode_field, 0) == 0 else "unknown"
                add("biomarker", {"t": t, "marker": marker, "value": r[src], "mode": mode})

    for s in history.get("sleep", []):
        for seg in s.get("detail", []):
            stage = SLEEP_STAGE.get(seg.get("sleepType"))
            if stage is None or not present(seg.get("duration")):
                skip("sleep_unknown_stage")
                continue
            add("sleep", {"t": ms(seg["startTimeStamp"]), "end": ms(seg["startTimeStamp"] + seg["duration"]),
                          "stage": stage})

    for r in history.get("sport", []):
        start, end = r.get("startTimeStamp"), r.get("endTimeStamp")
        if not (present(start) and present(end) and end > start):
            skip("sport_bad_interval")
            continue
        add("sport", {"t": ms(start), "end": ms(end), "sport_type": int(r.get("sportType", 0)),
                      "steps": r.get("step", 0), "distance_m": r.get("distance", 0), "kcal": r.get("calories", 0),
                      "hr_avg": r.get("heartRate", 0), "hr_min": r.get("minimumHeartRate", 0),
                      "hr_max": r.get("maximumHeartRate", 0)})
    return out, skipped


@dataclass
class Watermark:
    """Per-type newest reading time already confirmed by the server (epoch ms). On the phone this
    belongs in the same table/transaction as the outbox."""
    last: dict[str, int] = field(default_factory=dict)

    def filter(self, readings: dict[str, list]) -> dict[str, list]:
        fresh = {}
        for rtype, items in readings.items():
            mark = self.last.get(rtype, 0)
            if rtype in ("sleep", "steps"):
                mark -= RESEND_WINDOW_S * 1000
            keep = [r for r in items if r["t"] > mark]
            if keep:
                fresh[rtype] = keep
        return fresh

    def confirm(self, rtype: str, readings: list) -> None:
        self.last[rtype] = max([self.last.get(rtype, 0)] + [r["t"] for r in readings])

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.last))

    @classmethod
    def load(cls, path: Path) -> "Watermark":
        return cls(json.loads(path.read_text())) if path.exists() else cls()


def containers(readings: dict[str, list]):
    """Yield (type, readings) chunks of at most MAX_PER_CONTAINER, oldest first."""
    for rtype in sorted(readings):
        items = sorted(readings[rtype], key=lambda r: r["t"])
        for i in range(0, len(items), MAX_PER_CONTAINER):
            yield rtype, items[i:i + MAX_PER_CONTAINER]
