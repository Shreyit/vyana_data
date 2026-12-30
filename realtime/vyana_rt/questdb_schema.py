"""QuestDB tables and the mapping from decrypted readings to rows (see ../CONTRACTS.md).

All tables use WAL + DEDUP UPSERT KEYS, so a redelivered message never creates duplicate rows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

TABLE_DDL = {
    "vitals": """CREATE TABLE IF NOT EXISTS vitals (
         ts TIMESTAMP, iid SYMBOL, metric SYMBOL, value DOUBLE, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid, metric)""",
    "steps": """CREATE TABLE IF NOT EXISTS steps (
         ts TIMESTAMP, iid SYMBOL, count LONG, dur_s INT, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid)""",
    "sleep": """CREATE TABLE IF NOT EXISTS sleep (
         ts TIMESTAMP, iid SYMBOL, end_ts TIMESTAMP, stage SYMBOL, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid)""",
    "sessions": """CREATE TABLE IF NOT EXISTS sessions (
         ts TIMESTAMP, iid SYMBOL, end_ts TIMESTAMP, kind SYMBOL, name STRING, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid)""",
    "devices": """CREATE TABLE IF NOT EXISTS devices (
         ts TIMESTAMP, iid SYMBOL, kv INT, consent STRING
       ) TIMESTAMP(ts) PARTITION BY MONTH WAL DEDUP UPSERT KEYS(ts, iid)""",
    # ---- contract v1.1: what the PRANA ring really measures (see ../docs/APP_INTEGRATION.md)
    "blood_pressure": """CREATE TABLE IF NOT EXISTS blood_pressure (
         ts TIMESTAMP, iid SYMBOL, sys INT, dia INT, mode SYMBOL, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid)""",
    "biomarkers": """CREATE TABLE IF NOT EXISTS biomarkers (
         ts TIMESTAMP, iid SYMBOL, marker SYMBOL, value DOUBLE, mode SYMBOL, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid, marker)""",
    "sport_sessions": """CREATE TABLE IF NOT EXISTS sport_sessions (
         ts TIMESTAMP, iid SYMBOL, end_ts TIMESTAMP, sport_type INT, steps LONG, distance_m DOUBLE,
         kcal DOUBLE, hr_avg INT, hr_min INT, hr_max INT, seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY DAY WAL DEDUP UPSERT KEYS(ts, iid)""",
    "ring_info": """CREATE TABLE IF NOT EXISTS ring_info (
         ts TIMESTAMP, iid SYMBOL, ring_id SYMBOL, device_type SYMBOL, firmware STRING, battery INT,
         platform SYMBOL, app_version STRING, sdk_version STRING, tz STRING, tz_offset_min INT,
         seq LONG, received_at TIMESTAMP
       ) TIMESTAMP(ts) PARTITION BY MONTH WAL DEDUP UPSERT KEYS(ts, iid)""",
}
DDL = list(TABLE_DDL.values())

# type -> (field in the reading, allowed range)
POINT_METRICS = {
    "hr": ("bpm", 30, 220),
    "hrv": ("rmssd_ms", 5, 250),
    "spo2": ("pct", 80, 100),
    "resp": ("brpm", 6, 40),
    "temp": ("celsius", 30, 43),      # skin temperature from the ring
}
READING_TYPES = set(POINT_METRICS) | {"steps", "sleep", "session", "bp", "biomarker", "sport", "ring"}
BP_MODES = {"single", "monitor", "inflated"}
# marker -> (unit, allowed range); 0 from the ring means "not measured" and is never sent
BIOMARKERS = {
    "glucose": ("mmol/L", 1, 35), "uric_acid": ("umol/L", 50, 1000), "ketone": ("mmol/L", 0.01, 10),
    "total_cholesterol": ("mmol/L", 1, 15), "hdl": ("mmol/L", 0.1, 10), "ldl": ("mmol/L", 0.1, 10),
    "triglycerides": ("mmol/L", 0.1, 20),
}
BIOMARKER_MODES = {"measured", "estimated", "unknown"}
SLEEP_STAGES = {"awake", "light", "deep", "rem"}
SESSION_KINDS = {"breathwork", "meditation", "yoga"}
MAX_READINGS = 500
MAX_FUTURE_MS = 10 * 60 * 1000   # tolerate small phone clock drift
MIN_T_MS = 1_577_836_800_000     # 2020-01-01: anything older is a broken clock


# The only fields that leave the worker (QuestDB and the live channel); anything else is dropped.
CANONICAL_FIELDS = {
    "hr": ("t", "bpm"), "hrv": ("t", "rmssd_ms"), "spo2": ("t", "pct"), "resp": ("t", "brpm"),
    "steps": ("t", "count", "dur_s", "distance_m", "kcal"), "sleep": ("t", "end", "stage"),
    "session": ("t", "end", "kind", "name"), "temp": ("t", "celsius"),
    "bp": ("t", "sys", "dia", "mode"), "biomarker": ("t", "marker", "value", "mode"),
    "sport": ("t", "end", "sport_type", "steps", "distance_m", "kcal", "hr_avg", "hr_min", "hr_max"),
    "ring": ("t", "ring_id", "device_type", "firmware", "battery", "platform", "app_version", "sdk_version",
             "tz", "tz_offset_min"),
}


def opt_num(r: dict, key: str, lo: float, hi: float, integer: bool = False):
    """Optional numeric field: missing or 0 means not measured (None); otherwise it must be in range."""
    if r.get(key) in (None, 0):
        return None
    v = num(r[key], integer=integer)
    if not lo <= v <= hi:
        raise ValueError(f"{key} out of range")
    return v


def short_str(x, limit: int = 64) -> str:
    if x is None:
        return ""
    if not isinstance(x, (str, int)) or isinstance(x, bool):
        raise ValueError("not a string")
    return str(x)[:limit]


def num(x, integer: bool = False):
    """Contract numbers only: no booleans, strings, NaN or infinity; integers must be integers."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise ValueError("not a number")
    if integer and not (isinstance(x, int) or x.is_integer()):
        raise ValueError("not an integer")
    return int(x) if integer else float(x)


def canonical(rtype: str, reading: dict) -> dict:
    return {k: reading[k] for k in CANONICAL_FIELDS[rtype] if k in reading}


@dataclass
class Row:
    table: str
    symbols: dict
    columns: dict
    at: datetime


def ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def create_tables(questdb_http: str) -> None:
    with httpx.Client(base_url=questdb_http, timeout=10) as c:
        for sql in DDL:
            r = c.get("/exec", params={"query": " ".join(sql.split())})
            r.raise_for_status()


def to_rows(iid: str, rtype: str, seq: int, readings: list, now_ms: int) -> tuple[list[Row], int]:
    """Validate readings and map them to rows. Returns (rows, number of readings dropped)."""
    received = ms_to_dt(now_ms)
    rows: list[Row] = []
    dropped = 0
    for r in readings:
        try:
            t = num(r["t"], integer=True)
            if not MIN_T_MS <= t <= now_ms + MAX_FUTURE_MS:
                raise ValueError("time out of range")
            base = {"seq": seq, "received_at": received}
            if rtype in POINT_METRICS:
                field, lo, hi = POINT_METRICS[rtype]
                v = num(r[field], integer=(rtype == "hr"))
                if not lo <= v <= hi:
                    raise ValueError("value out of range")
                rows.append(Row("vitals", {"iid": iid, "metric": rtype}, {"value": v, **base}, ms_to_dt(t)))
            elif rtype == "steps":
                count, dur = num(r["count"], integer=True), num(r["dur_s"], integer=True)
                if count < 0 or not 0 < dur <= 86400 or count > dur * 5:
                    raise ValueError("steps out of range")
                rows.append(Row("steps", {"iid": iid}, {"count": count, "dur_s": dur, **base}, ms_to_dt(t)))
                # interval totals from the ring, stored as vitals metrics at the interval start
                for key, hi in (("distance_m", dur * 4), ("kcal", dur * 0.5)):
                    if (v := opt_num(r, key, 0, hi)) is not None:
                        rows.append(Row("vitals", {"iid": iid, "metric": key}, {"value": float(v), **base},
                                        ms_to_dt(t)))
            elif rtype == "sleep":
                end = num(r["end"], integer=True)
                if not isinstance(r["stage"], str) or r["stage"] not in SLEEP_STAGES or not t < end <= t + 12 * 3600_000:
                    raise ValueError("bad sleep interval")
                rows.append(Row("sleep", {"iid": iid, "stage": r["stage"]},
                                {"end_ts": ms_to_dt(end), **base}, ms_to_dt(t)))
            elif rtype == "session":
                end = num(r["end"], integer=True)
                if not isinstance(r["kind"], str) or r["kind"] not in SESSION_KINDS or not t < end <= t + 6 * 3600_000:
                    raise ValueError("bad session")
                rows.append(Row("sessions", {"iid": iid, "kind": r["kind"]},
                                {"end_ts": ms_to_dt(end), "name": str(r.get("name", ""))[:200], **base},
                                ms_to_dt(t)))
            elif rtype == "bp":
                sys_, dia = num(r["sys"], integer=True), num(r["dia"], integer=True)
                mode = r.get("mode", "single")
                if not (60 <= sys_ <= 250 and 30 <= dia <= 150 and dia < sys_) or mode not in BP_MODES:
                    raise ValueError("bad blood pressure")
                rows.append(Row("blood_pressure", {"iid": iid, "mode": mode}, {"sys": sys_, "dia": dia, **base},
                                ms_to_dt(t)))
            elif rtype == "biomarker":
                marker, mode = r["marker"], r.get("mode", "unknown")
                if marker not in BIOMARKERS or mode not in BIOMARKER_MODES:
                    raise ValueError("bad biomarker")
                _, lo, hi = BIOMARKERS[marker]
                v = num(r["value"])
                if not lo <= v <= hi:
                    raise ValueError("biomarker out of range")
                rows.append(Row("biomarkers", {"iid": iid, "marker": marker, "mode": mode}, {"value": v, **base},
                                ms_to_dt(t)))
            elif rtype == "sport":
                end = num(r["end"], integer=True)
                if not t < end <= t + 24 * 3600_000:
                    raise ValueError("bad sport session")
                cols = {"end_ts": ms_to_dt(end), "sport_type": num(r.get("sport_type", 0), integer=True), **base}
                for key, lo, hi, integer in (("steps", 0, 200_000, True), ("distance_m", 0, 300_000, False),
                                             ("kcal", 0, 20_000, False), ("hr_avg", 30, 220, True),
                                             ("hr_min", 30, 220, True), ("hr_max", 30, 220, True)):
                    if (v := opt_num(r, key, lo, hi, integer)) is not None:
                        cols[key] = v
                rows.append(Row("sport_sessions", {"iid": iid}, cols, ms_to_dt(t)))
            elif rtype == "ring":
                cols = {"firmware": short_str(r.get("firmware")), "app_version": short_str(r.get("app_version")),
                        "sdk_version": short_str(r.get("sdk_version")), "tz": short_str(r.get("tz")), **base}
                if (b := opt_num(r, "battery", 1, 100, integer=True)) is not None:
                    cols["battery"] = b
                if r.get("tz_offset_min") is not None:
                    off = num(r["tz_offset_min"], integer=True)
                    if not -14 * 60 <= off <= 14 * 60:
                        raise ValueError("bad tz offset")
                    cols["tz_offset_min"] = off
                rows.append(Row("ring_info", {"iid": iid, "ring_id": short_str(r.get("ring_id")),
                                              "device_type": short_str(r.get("device_type")),
                                              "platform": short_str(r.get("platform"))}, cols, ms_to_dt(t)))
            else:
                raise ValueError("unknown type")
        except (KeyError, TypeError, ValueError):
            dropped += 1
    return rows, dropped
