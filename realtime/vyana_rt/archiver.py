"""Export closed UTC hours of QuestDB readings to the Parquet lake."""

from __future__ import annotations

import argparse
import csv
import fcntl
import io
import json
import math
import os
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

HOUR = timedelta(hours=1)
TIMESTAMP = pa.timestamp("us", tz="UTC")
IDENTITY = [("ts", TIMESTAMP), ("iid", pa.string())]
INGESTION = [("seq", pa.int64()), ("received_at", TIMESTAMP)]
SCHEMAS = {
    "vitals": pa.schema(IDENTITY + [("metric", pa.string()), ("value", pa.float64())] + INGESTION),
    "steps": pa.schema(IDENTITY + [("count", pa.int64()), ("dur_s", pa.int32())] + INGESTION),
    "sleep": pa.schema(IDENTITY + [("end_ts", TIMESTAMP), ("stage", pa.string())] + INGESTION),
    "sessions": pa.schema(IDENTITY + [("end_ts", TIMESTAMP), ("kind", pa.string()),
                                    ("name", pa.string())] + INGESTION),
    "devices": pa.schema(IDENTITY + [("kv", pa.int32()), ("consent", pa.string())]),
}


def parse_utc(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_hour(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def sql_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class QuestDB:
    def __init__(self, client: httpx.Client):
        self.client = client

    def occupied_hours(self, start: datetime | None, end: datetime) -> set[datetime]:
        hours = set()
        bounds = f"ts < '{sql_timestamp(end)}'"
        if start is not None:
            bounds += f" and ts >= '{sql_timestamp(start)}'"
        for name in SCHEMAS:
            query = f"select ts, count() from {name} where {bounds} sample by 1h align to calendar"
            result = self.client.get("/exec", params={"query": query})
            result.raise_for_status()
            hours.update(parse_utc(ts) for ts, _ in result.json()["dataset"])
        return hours

    def fetch(self, name: str, start: datetime, end: datetime) -> pa.Table:
        schema = SCHEMAS[name]
        columns = ", ".join(f'"{field.name}"' for field in schema)
        query = (f"select {columns} from {name} where ts >= '{sql_timestamp(start)}' "
                 f"and ts < '{sql_timestamp(end)}' order by ts, iid")
        result = self.client.get("/exp", params={"query": query})
        result.raise_for_status()
        csv_rows = csv.reader(io.StringIO(result.text.lstrip("\ufeff"), newline=""))
        header = next(csv_rows, [])
        if header != schema.names:
            raise ValueError(f"{name}: unexpected CSV header {header!r}")
        data = [[] for _ in schema]
        for row in csv_rows:
            if len(row) != len(schema):
                raise ValueError(f"{name}: expected {len(schema)} CSV fields, got {len(row)}")
            for field, values, raw in zip(schema, data, row, strict=True):
                values.append(parse_cell(field, raw))
        return pa.Table.from_arrays(data, schema=schema)


def parse_cell(field: pa.Field, raw: str):
    if pa.types.is_string(field.type):
        return raw
    if not raw or raw == "null":
        return None
    if pa.types.is_timestamp(field.type):
        return parse_utc(raw)
    if pa.types.is_integer(field.type):
        return int(raw)
    return float(raw)


def write_atomic(path: Path, write) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".archive-", delete=False) as file:
        temporary = Path(file.name)
    try:
        write(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def archived_hours(lake: Path, start: datetime | None, end: datetime) -> set[datetime]:
    hours = set()
    for name in SCHEMAS:
        for path in (lake / name).glob("date=*/hour=??.parquet"):
            date, hour = path.parent.name[5:], path.stem[5:]
            try:
                timestamp = parse_utc(f"{date}T{hour}:00:00Z")
            except ValueError:
                continue
            if timestamp < end and (start is None or timestamp >= start):
                hours.add(timestamp)
    return hours


def write_watermark(path: Path, next_hour: datetime) -> None:
    state = json.dumps({"next_hour": sql_timestamp(next_hour)}, indent=2) + "\n"
    write_atomic(path, lambda target: target.write_text(state))


def archive(source: QuestDB, lake: Path, *, now: datetime, since: datetime | None = None,
            lookback_hours: int = 12) -> int:
    """Write complete hour buckets and record the exclusive high watermark."""
    lake.mkdir(parents=True, exist_ok=True)
    with (lake / ".archive.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = lake / "_state.json"
        watermark = parse_utc(json.loads(state_path.read_text())["next_hour"]) if state_path.exists() else None
        boundary = utc_hour(now)
        start = None
        if since is not None:
            start = utc_hour(since)
        elif watermark is not None:
            if watermark >= boundary:
                return 0
            start = watermark - lookback_hours * HOUR
        if start is not None and start >= boundary:
            return 0

        # Revisit files even if every source row in a previously exported hour was removed.
        hours = source.occupied_hours(start, boundary) | archived_hours(lake, start, boundary)
        for hour in sorted(hours):
            end = hour + HOUR
            for name in SCHEMAS:
                rows = source.fetch(name, hour, end)
                path = lake / name / f"date={hour:%Y-%m-%d}" / f"hour={hour:%H}.parquet"
                write_atomic(path, lambda target: pq.write_table(rows, target, compression="zstd"))
            if watermark is None or end > watermark:
                write_watermark(state_path, end)
                watermark = end
        if watermark is not None and watermark < boundary:
            write_watermark(state_path, boundary)
        return len(hours)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("once",), default="once")
    parser.add_argument("--every", type=float, help="Repeat after this many seconds")
    parser.add_argument("--since", type=parse_utc, help="Replay from this ISO date or timestamp (UTC by default)")
    parser.add_argument("--lookback-hours", type=int, default=12,
                        help="Re-export this many hours before the watermark to catch late readings")
    parser.add_argument("--lake", type=Path, default=Path("lake"))
    parser.add_argument("--questdb-http", default=os.getenv("VYANA_QUESTDB_HTTP", "http://localhost:9000"))
    args = parser.parse_args(argv)
    if args.every is not None and (not math.isfinite(args.every) or args.every <= 0):
        parser.error("--every must be positive and finite")
    if args.lookback_hours < 0:
        parser.error("--lookback-hours must be nonnegative")
    since = args.since
    with httpx.Client(base_url=args.questdb_http, timeout=30) as client:
        source = QuestDB(client)
        try:
            while True:
                try:
                    hours = archive(source, args.lake, now=datetime.now(UTC), since=since,
                                    lookback_hours=args.lookback_hours)
                    print(f"archive closed_hours={hours} lake={args.lake}", file=sys.stderr, flush=True)
                    since = None
                except (httpx.HTTPError, OSError, ValueError) as error:
                    print(f"archive failed: {error}", file=sys.stderr, flush=True)
                    if args.every is None:
                        return 1
                if args.every is None:
                    return 0
                time.sleep(args.every)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
