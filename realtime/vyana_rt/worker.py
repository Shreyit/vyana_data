"""Decrypt worker: sealed containers in, verified readings out.

For each message on vyana.v1.data.<iid>.<type>:
  check header vs subject → get the device key from the key service → open (AES-GCM verifies
  that neither content nor header was altered) → drop duplicates → validate readings
  → write to QuestDB → publish on the live channel → ack.

The ack happens only after QuestDB accepted the batch, so a crash means redelivery, never loss.
Redelivery cannot create duplicates: the seen-set catches most, QuestDB DEDUP catches the rest.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
import zlib
import binascii
from collections import defaultdict

from cryptography.exceptions import InvalidTag
from nats.errors import NoRespondersError, TimeoutError as NatsTimeout
from nats.js.api import ConsumerConfig
from prometheus_client import Counter, Histogram
from questdb import Sender

from . import common
from .crypto import open_message, unb64
from .questdb_schema import MAX_READINGS, READING_TYPES, canonical, create_tables, to_rows

log = common.setup_logging("worker")

MESSAGES = Counter("vyana_messages_total", "Sealed messages processed", ["result"])
REJECTS = Counter("vyana_reject_total", "Messages rejected", ["reason"])
DROPPED = Counter("vyana_readings_dropped_total", "Readings dropped by validation", ["type"])
WRITTEN = Counter("vyana_readings_written_total", "Rows written to QuestDB", ["table"])
LATENCY = Histogram("vyana_e2e_latency_seconds", "Envelope sealed on phone → written to QuestDB",
                    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 300, 1800, 3600))

UNKNOWN_KEY_RETRIES = 30   # registration may still be in flight: ~25 min of backoff before giving up
SEEN_LIMIT = 200_000       # per device; QuestDB DEDUP is the backstop beyond this


class Reject(Exception):
    """retry=None: final. retry=int: redeliver up to that many times. retry=-1: redeliver forever."""

    def __init__(self, reason: str, retry: int | None = None):
        super().__init__(reason)
        self.reason, self.retry = reason, retry


class Worker:
    def __init__(self, nc):
        self.nc = nc
        self.deks: dict[tuple[str, int], bytes] = {}
        self.seen: dict[str, set[int]] = defaultdict(set)
        self.revoked: set[str] = set()
        self.paused = False
        self.idle = asyncio.Event()
        self.idle.set()

    def forget(self, iid: str) -> None:
        """Called on vyana.internal.forget: drop cached keys and state, refuse the install from now on."""
        self.revoked.add(iid)
        self.seen.pop(iid, None)
        for key in [k for k in self.deks if k[0] == iid]:
            del self.deks[key]

    async def dek(self, iid: str, kv: int) -> bytes:
        if (iid, kv) not in self.deks:
            try:
                reply = await self.nc.request(common.SUBJ_KEYS_GET, json.dumps({"iid": iid, "kv": kv}).encode(),
                                              timeout=2)
            except (NatsTimeout, NoRespondersError):
                raise Reject("key_service_unavailable", retry=-1) from None
            resp = json.loads(reply.data)
            if resp.get("error") == "revoked":
                raise Reject("revoked")
            if not resp.get("ok"):
                raise Reject("unknown_key", retry=UNKNOWN_KEY_RETRIES)
            self.deks[(iid, kv)] = unb64(resp["dek"])
        return self.deks[(iid, kv)]

    async def open(self, msg) -> tuple[dict, list]:
        parts = msg.subject.split(".")
        if len(parts) != 5:
            raise Reject("bad_subject")
        _, _, _, iid, rtype = parts
        try:
            env = json.loads(msg.data)
        except ValueError:
            raise Reject("bad_json") from None
        if not isinstance(env, dict) or env.get("v") != 1:
            raise Reject("bad_version")
        if env.get("iid") != iid or env.get("type") != rtype:
            raise Reject("subject_mismatch")
        if rtype not in READING_TYPES:
            raise Reject("unknown_type")
        if not all(type(env.get(k)) is int for k in ("kv", "seq", "ts")) or env["seq"] < 1:
            raise Reject("bad_header")
        if not all(isinstance(env.get(k), str) for k in ("n", "ct")):
            raise Reject("bad_header")
        if iid in self.revoked:
            raise Reject("revoked")
        dek = await self.dek(iid, env["kv"])   # outside the crypto try: transport errors must not look like bad_tag
        try:
            readings = open_message(env, dek)
        except InvalidTag:
            raise Reject("bad_tag") from None
        except (ValueError, OSError, EOFError, zlib.error, binascii.Error):
            raise Reject("bad_payload") from None
        if not isinstance(readings, list) or not 0 < len(readings) <= MAX_READINGS:
            raise Reject("bad_payload")
        return env, readings

    async def handle_batch(self, msgs, sender: Sender) -> None:
        now_ms = int(time.time() * 1000)
        accepted, live, latencies = [], [], []
        in_batch: set[tuple[str, int]] = set()
        for msg in msgs:
            try:
                env, readings = await self.open(msg)
            except Reject as r:
                await self.reject(msg, r)
                continue
            except Exception as e:  # noqa: BLE001 - one malformed message must never stop the batch
                log.warning("malformed message on %s: %r", msg.subject, e)
                await self.reject(msg, Reject("malformed"))
                continue
            seen = self.seen[env["iid"]]
            if env["seq"] in seen or (env["iid"], env["seq"]) in in_batch:
                MESSAGES.labels("duplicate").inc()
                await msg.ack()
                continue
            in_batch.add((env["iid"], env["seq"]))
            rows, valid = [], []   # only validated, canonical readings reach QuestDB and the live channel
            for reading in readings:
                reading_rows, _ = to_rows(env["iid"], env["type"], env["seq"], [reading], now_ms)
                if reading_rows:
                    rows += reading_rows
                    valid.append(canonical(env["type"], reading))
            if len(valid) < len(readings):
                DROPPED.labels(env["type"]).inc(len(readings) - len(valid))
            for row in rows:
                sender.row(row.table, symbols=row.symbols, columns=row.columns, at=row.at)
                WRITTEN.labels(row.table).inc()
            accepted.append((msg, env))
            live.append((env, valid))
            latencies.append(env["ts"])
        if not accepted:
            return
        try:
            await asyncio.to_thread(sender.flush)
        except Exception as e:  # noqa: BLE001 - QuestDB down: let NATS redeliver the whole batch
            log.error("QuestDB write failed, will redeliver %d messages: %s", len(accepted), e)
            for msg, _ in accepted:
                await msg.nak(delay=5)
            MESSAGES.labels("retry").inc(len(accepted))
            return
        done = time.time()
        for (msg, env), (_, readings), ts in zip(accepted, live, latencies):
            seen = self.seen[env["iid"]]
            if len(seen) >= SEEN_LIMIT:
                seen.clear()
            seen.add(env["seq"])
            LATENCY.observe(max(0.0, done - ts / 1000))
            await self.nc.publish(f"{common.SUBJ_READINGS}.{env['type']}", json.dumps(
                {"iid": env["iid"], "type": env["type"], "seq": env["seq"], "readings": readings}).encode())
            await msg.ack()
            MESSAGES.labels("ok").inc()

    async def reject(self, msg, r: Reject) -> None:
        delivered = msg.metadata.num_delivered
        if r.retry is not None and (r.retry < 0 or delivered < r.retry):
            MESSAGES.labels("retry").inc()
            await msg.nak(delay=min(2 * delivered, 60))
            return
        MESSAGES.labels("rejected").inc()
        REJECTS.labels(r.reason).inc()
        parts = msg.subject.split(".")
        log.warning("rejected %s: %s", msg.subject, r.reason)
        await self.nc.publish(common.SUBJ_REJECTED, json.dumps(
            {"subject": msg.subject, "reason": r.reason, "iid": parts[3] if len(parts) > 3 else None}).encode())
        await msg.term()


async def run() -> None:
    create_tables(common.QUESTDB_HTTP)
    nc = await common.connect("decrypt-worker")
    js = nc.jetstream()
    await common.ensure_stream_and_bucket(js)
    sub = await js.pull_subscribe("vyana.v1.data.>", durable="decrypt-worker", stream=common.STREAM,
                                  config=ConsumerConfig(ack_wait=30, max_deliver=-1, max_ack_pending=5000))
    worker = Worker(nc)

    async def on_forget(msg):
        worker.forget(json.loads(msg.data)["iid"])

    async def on_control(msg):
        """{"pause": true} → stop fetching and reply once the current batch is fully written and acked."""
        worker.paused = bool(json.loads(msg.data).get("pause"))
        if worker.paused:
            await worker.idle.wait()
        log.info("worker %s", "paused" if worker.paused else "resumed")
        await msg.respond(json.dumps({"ok": True, "paused": worker.paused}).encode())

    await nc.subscribe(common.SUBJ_FORGET, cb=on_forget)
    await nc.subscribe(common.SUBJ_WORKER_CONTROL, cb=on_control)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("decrypt worker ready")
    last_log, last_counts = time.monotonic(), {}
    with Sender.from_conf(f"http::addr={common.QUESTDB_HTTP.split('://')[-1]};auto_flush=off;") as sender:
        while not stop.is_set():
            if worker.paused:
                await asyncio.sleep(0.2)
                continue
            try:
                msgs = await sub.fetch(500, timeout=1)
            except NatsTimeout:
                continue
            worker.idle.clear()
            try:
                await worker.handle_batch(msgs, sender)
            finally:
                worker.idle.set()
            if time.monotonic() - last_log >= 10:
                counts = {r: MESSAGES.labels(r)._value.get() for r in ("ok", "duplicate", "rejected", "retry")}
                log.info("last 10s: %s", " ".join(f"{r}={int(v - last_counts.get(r, 0))}" for r, v in counts.items()))
                last_log, last_counts = time.monotonic(), counts
    await common.close(nc)


def main() -> None:
    common.start_metrics("VYANA_WORKER_METRICS_PORT", 9101, "decrypt worker")
    asyncio.run(run())


if __name__ == "__main__":
    main()
