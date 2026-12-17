#!/usr/bin/env python3
"""Plain-text health report for the running local Vyana pipeline."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vyana_rt import common  # noqa: E402

PROM_URL = os.environ.get("VYANA_PROMETHEUS_URL", "http://localhost:9090")
TABLES = ("vitals", "steps", "sleep", "sessions", "devices")


def qdb(query: str) -> list[dict]:
    resp = httpx.get(f"{common.QUESTDB_HTTP}/exec", params={"query": query}, timeout=10)
    data = resp.json()
    if resp.status_code >= 400 or "error" in data:
        raise RuntimeError(data.get("error") or f"HTTP {resp.status_code}")
    cols = [c["name"] for c in data.get("columns", [])]
    return [dict(zip(cols, row)) for row in data.get("dataset", [])]


def scalar(query: str) -> object:
    rows = qdb(query)
    return next(iter(rows[0].values())) if rows and rows[0] else 0


def prom(query: str) -> list[dict]:
    resp = httpx.get(f"{PROM_URL}/api/v1/query", params={"query": query}, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        raise RuntimeError(data.get("error") or "query failed")
    return data["data"]["result"]


def parse_ts(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


async def nats_section() -> None:
    nc = await common.connect("e2e-report")
    try:
        js = nc.jetstream()
        info = await js.stream_info(common.STREAM)
        print(f"  {common.STREAM}: messages={info.state.messages} bytes={info.state.bytes}")
        for name in ("keyservice", "decrypt-worker"):
            try:
                ci = await js.consumer_info(common.STREAM, name)
                print(f"  consumer {name}: pending={ci.num_pending} ack_pending={ci.num_ack_pending}")
            except Exception as exc:
                print(f"  consumer {name}: unavailable: {exc}")
    finally:
        await nc.close()


def section_nats() -> None:
    print("NATS:")
    try:
        asyncio.run(asyncio.wait_for(nats_section(), timeout=10))
    except Exception as exc:
        print(f"  unavailable: {exc}")


def section_questdb() -> None:
    print("QuestDB:")
    try:
        for table in TABLES:
            rows = qdb(
                f"SELECT count() AS rows, count_distinct(iid) AS iids, "
                f"min(ts) AS min_ts, max(ts) AS max_ts FROM {table}"
            )
            row = rows[0] if rows else {}
            print(
                f"  {table}: rows={row.get('rows', 0)} iids={row.get('iids', 0)} "
                f"min_ts={row.get('min_ts')} max_ts={row.get('max_ts')}"
            )
        for row in qdb("SELECT metric, count() AS rows FROM vitals GROUP BY metric ORDER BY metric"):
            print(f"  vitals[{row.get('metric')}]: rows={row.get('rows')}")
    except Exception as exc:
        print(f"  unavailable: {exc}")


def duplicate_checks() -> bool:
    print("Duplicate check:")
    all_ok = True
    try:
        checks = [("vitals", "ts, iid, metric")]
        checks += [(t, "ts, iid") for t in ("steps", "sleep", "sessions")]
        for table, key in checks:
            query = (
                f"SELECT count() FROM (SELECT {key}, count() c FROM {table} "
                f"GROUP BY {key}) WHERE c > 1"
            )
            dupes = int(scalar(query))
            status = "PASS" if dupes == 0 else "FAIL"
            all_ok = all_ok and dupes == 0
            print(f"  {table} ({key}): duplicates={dupes} {status}")
    except Exception as exc:
        print(f"  unavailable: {exc}")
        return False
    return all_ok


def freshness_check() -> bool:
    print("Freshness:")
    try:
        rows = qdb("SELECT max(received_at) AS newest FROM vitals")
        newest = parse_ts(rows[0].get("newest")) if rows else None
        if newest is None:
            print("  newest received_at: none  FAIL")
            return False
        age = (datetime.now(timezone.utc) - newest).total_seconds()
        status = "PASS" if age < 60 else "FAIL"
        print(f"  newest received_at={newest.isoformat()} age={age:.1f}s {status}")
        return age < 60
    except Exception as exc:
        print(f"  unavailable: {exc}")
        return False


def prom_series(query: str) -> list[dict]:
    return prom(query)


def section_prometheus() -> None:
    print("Prometheus:")
    queries = [
        ("messages by result", "sum by (result) (vyana_messages_total)"),
        ("rejects by reason", "sum by (reason) (vyana_reject_total)"),
        ("latency p50 (5m)",
         "histogram_quantile(0.50, sum by (le) (rate(vyana_e2e_latency_seconds_bucket[5m])))"),
        ("latency p95 (5m)",
         "histogram_quantile(0.95, sum by (le) (rate(vyana_e2e_latency_seconds_bucket[5m])))"),
        ("keys registered", "vyana_keys_registered_total"),
    ]
    for label, query in queries:
        try:
            results = prom_series(query)
            if not results:
                print(f"  {label}: (no data)")
                continue
            for item in results:
                metric = item.get("metric", {})
                tags = ",".join(f"{k}={v}" for k, v in metric.items() if k != "__name__")
                value = item["value"][1]
                suffix = "s" if "latency" in label else ""
                print(f"  {label} [{tags}]: {value}{suffix}" if tags else f"  {label}: {value}{suffix}")
        except Exception as exc:
            print(f"  {label}: unavailable: {exc}")


def section_consent() -> None:
    print("Consent:")
    try:
        for row in qdb("SELECT consent, count() AS devices FROM devices GROUP BY consent ORDER BY consent"):
            print(f"  consent={row.get('consent')}: devices={row.get('devices')}")
    except Exception as exc:
        print(f"  unavailable: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Health report for the local Vyana pipeline.")
    parser.parse_args()
    section_nats()
    section_questdb()
    checks_ok = duplicate_checks()
    checks_ok = freshness_check() and checks_ok
    section_prometheus()
    section_consent()
    return 0 if checks_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
