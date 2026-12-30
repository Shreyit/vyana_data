"""Delete one user everywhere: `uv run vyana-forget <iid>`.

1. The install is revoked for good. Sealed mode: the key service crypto-shreds the device keys and
   purges the user's sealed messages from NATS. Plain mode: this command revokes and purges itself.
2. QuestDB: QuestDB has no row DELETE, so each table is rebuilt without the user. The decrypt
   worker is paused first (new data waits safely in NATS), pending WAL writes are applied, and
   the old table is dropped only after the copy is verified row for row. Table auto-create is off
   (docker-compose.yml), so nothing can write to a half-swapped table.
3. Parquet lake: under the archiver's lock, each file with the user is atomically rewritten.
4. Announces `vyana.internal.forget` so live consumers (alerts, AI caches) drop the user too.
5. The dbt DuckDB file is derived data: rebuild it with `dbt build` afterwards.

An audit line (iid and counts only, no data) is appended to forget_audit.log.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import polars as pl

from . import common
from .archiver import write_atomic
from .questdb_schema import TABLE_DDL

ROOT = Path(__file__).resolve().parents[1]
LAKE = Path(os.environ.get("VYANA_LAKE") or ROOT / "lake")
AUDIT = Path(os.environ.get("VYANA_FORGET_AUDIT") or ROOT / "forget_audit.log")


def sql(client: httpx.Client, query: str) -> dict:
    r = client.get("/exec", params={"query": " ".join(query.split())})
    body = r.json()
    if r.status_code != 200 or "error" in body:
        raise RuntimeError(f"QuestDB: {body.get('error', r.text)} in: {query[:120]}")
    return body


def count(c: httpx.Client, query: str) -> int:
    return sql(c, query)["dataset"][0][0]


def wait_wal_applied(c: httpx.Client, table: str, timeout_s: float = 60) -> None:
    """Block until every committed WAL transaction of `table` is visible to queries."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = sql(c, f"SELECT writerTxn, sequencerTxn, suspended FROM wal_tables() WHERE name = '{table}'")
        if not body["dataset"]:
            return
        writer, sequencer, suspended = body["dataset"][0]
        if suspended:
            raise RuntimeError(f"WAL for {table} is suspended; fix QuestDB before deleting")
        if writer >= sequencer:
            return
        time.sleep(0.2)
    raise RuntimeError(f"WAL for {table} did not catch up within {timeout_s}s")


def forget_questdb(iid: str) -> dict[str, int]:
    removed = {}
    with httpx.Client(base_url=common.QUESTDB_HTTP, timeout=300) as c:
        for table, ddl in TABLE_DDL.items():
            tmp = f"{table}__forget"
            if count(c, f"SELECT count() FROM tables() WHERE table_name = '{tmp}'"):
                raise RuntimeError(f"{tmp} exists from an interrupted run; inspect it and restore {table} first")
            wait_wal_applied(c, table)
            n = count(c, f"SELECT count() FROM {table} WHERE iid = '{iid}'")
            removed[table] = n
            if n == 0:
                continue
            total = count(c, f"SELECT count() FROM {table}")
            sql(c, f"RENAME TABLE {table} TO {tmp}")
            sql(c, ddl)
            sql(c, f"INSERT INTO {table} SELECT * FROM {tmp} WHERE iid != '{iid}'")
            wait_wal_applied(c, table)
            kept = count(c, f"SELECT count() FROM {table}")
            if kept != total - n:
                raise RuntimeError(f"{table}: copied {kept} rows, expected {total - n}; old data kept in {tmp}")
            sql(c, f"DROP TABLE {tmp}")
    return removed


def forget_lake(iid: str) -> int:
    if not LAKE.exists():
        return 0
    with (LAKE / ".archive.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # the archiver must not write an older snapshot back
        return _forget_lake(iid)


def _forget_lake(iid: str) -> int:
    rewritten = 0
    for f in LAKE.glob("*/**/*.parquet"):
        df = pl.read_parquet(f)
        if "iid" not in df.columns:
            continue
        kept = df.filter(pl.col("iid") != iid)
        if kept.height == df.height:
            continue
        if kept.height:
            write_atomic(f, kept.write_parquet)
        else:
            f.unlink()
        rewritten += 1
    return rewritten


async def control_worker(nc, pause: bool) -> None:
    try:
        await nc.request(common.SUBJ_WORKER_CONTROL, json.dumps({"pause": pause}).encode(), timeout=60)
    except Exception as e:  # noqa: BLE001
        if pause:
            raise SystemExit(f"could not pause the decrypt worker ({e!r}); is it running? Nothing deleted from QuestDB.")
        print(f"WARNING: could not resume the decrypt worker: {e!r}. Restart it.")


async def purge_messages(js, iid: str) -> None:
    for subject in (f"vyana.v1.register.{iid}", f"vyana.v1.data.{iid}.>"):
        await js.purge_stream(common.STREAM, subject=subject)


async def revoke_plain(nc, js, iid: str) -> None:
    """Plain mode has no key service, so revoke here. The revocation is written first: from then on
    ingest refuses the install, and the worker drops whatever is still queued."""
    if any(k.startswith(f"{iid}.") for k in await common.bucket_keys(await js.key_value(common.KEYS_BUCKET))):
        raise SystemExit("this install has device keys, so it belongs to sealed mode: rerun with VYANA_MODE=sealed")
    revoked = await js.key_value(common.REVOKED_BUCKET)
    await revoked.put(iid, str(int(datetime.now(timezone.utc).timestamp())).encode())
    await nc.publish(common.SUBJ_FORGET, json.dumps({"iid": iid}).encode())
    await purge_messages(js, iid)


async def shred_sealed(nc, iid: str) -> int:
    resp = json.loads((await nc.request(common.SUBJ_KEYS_DELETE, json.dumps({"iid": iid}).encode(),
                                        timeout=10)).data)
    if not resp.get("ok"):
        raise SystemExit(f"key service refused: {resp}")
    return resp["deleted"]


async def run(iid: str) -> dict:
    if not common.IID_RE.match(iid):
        raise SystemExit(f"not an install id: {iid}")
    mode = common.require_mode()
    nc = await common.connect("forget")
    js = nc.jetstream()
    if mode == "plain":
        await revoke_plain(nc, js, iid)
        shredded = 0
    else:
        shredded = await shred_sealed(nc, iid)
    # The install is revoked and workers were told to drop it.
    # Pause ingestion so no batch is mid-write while tables are swapped; resume no matter what.
    await control_worker(nc, pause=True)
    try:
        rows = forget_questdb(iid)
    finally:
        await control_worker(nc, pause=False)
    if mode == "plain":
        await purge_messages(js, iid)   # an upload accepted just before the revocation may have landed since
    report = {"iid": iid, "mode": mode, "key_versions_shredded": shredded,
              "questdb_rows_removed": rows, "parquet_files_rewritten": forget_lake(iid)}
    await common.close(nc)
    report["at"] = datetime.now(timezone.utc).isoformat()
    with AUDIT.open("a") as f:
        f.write(json.dumps(report) + "\n")
    return report


def main() -> None:
    p = argparse.ArgumentParser(description="Delete one user from every store (keys, queued messages, rows, files).")
    p.add_argument("iid")
    print(json.dumps(asyncio.run(run(p.parse_args().iid)), indent=2))
    print("Rebuild derived tables next: ./run_dbt.sh (or dbt build)")


if __name__ == "__main__":
    main()
