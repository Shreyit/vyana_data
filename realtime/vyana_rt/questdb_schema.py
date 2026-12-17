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
}
DDL = list(TABLE_DDL.values())

# type -> (field in the reading, allowed range)
POINT_METRICS = {
    "hr": ("bpm", 30, 220),
    "hrv": ("rmssd_ms", 5, 250),
    "spo2": ("pct", 80, 100),
    "resp": ("brpm", 6, 40),
}
READING_TYPES = set(POINT_METRICS) | {"steps", "sleep", "session"}
SLEEP_STAGES = {"awake", "light", "deep", "rem"}
SESSION_KINDS = {"breathwork", "meditation", "yoga"}
MAX_READINGS = 500
MAX_FUTURE_MS = 10 * 60 * 1000   # tolerate small phone clock drift
MIN_T_MS = 1_577_836_800_000     # 2020-01-01: anything older is a broken clock


# The only fields that leave the worker (QuestDB and the live channel); anything else is dropped.
CANONICAL_FIELDS = {
    "hr": ("t", "bpm"), "hrv": ("t", "rmssd_ms"), "spo2": ("t", "pct"), "resp": ("t", "brpm"),
    "steps": ("t", "count", "dur_s"), "sleep": ("t", "end", "stage"), "session": ("t", "end", "kind", "name"),
}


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
            else:
                raise ValueError("unknown type")
        except (KeyError, TypeError, ValueError):
            dropped += 1
    return rows, dropped
