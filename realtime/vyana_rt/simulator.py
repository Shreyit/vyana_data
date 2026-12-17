"""Persistent fake phones that publish sealed health readings over MQTT."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import random
import sqlite3
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from queue import SimpleQueue

import paho.mqtt.client as mqtt

from vyana_rt import crypto

DAY = 86_400
TICK = 10
MAX_READINGS = 500
CONSENTS = (["core"], ["core", "ai_local"], ["core", "ai_local", "ai_cloud"])


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def bounded(value: float, low: float, high: float) -> float:
    return round(min(high, max(low, value)), 1)


class Physiology:
    """A stable baseline and repeatable UTC schedule for each install."""

    def __init__(self, iid: str):
        self.seed = uuid.UUID(iid).int
        self.noise = random.Random(self.seed)
        self.resting_hr = self.noise.randint(55, 75)
        self.resting_hrv = self.noise.uniform(25, 90)
        self.bedtime = 22 * 3600 + self.noise.randrange(-6, 7) * 600
        self.wake_time = self.bedtime - DAY + 8 * 3600
        self.day = None

    def schedule(self, day: int) -> None:
        if self.day == day:
            return
        self.day = day
        rng = random.Random(self.seed + day)
        self.bursts = [(hour * 3600 + rng.randrange(45) * 60, rng.randint(8, 30) * 60)
                       for hour in (8, 12, 17, 19)]
        self.practice_end = (self.wake_time + 20 * 60 if rng.random() < 0.4
                             else 20 * 3600 + rng.randrange(45) * 60)
        self.practice = None
        if rng.random() < 0.7:
            kind = rng.choice(("breathwork", "meditation", "yoga"))
            duration = rng.randint(5, 20) * 60
            end = day * DAY + self.practice_end
            self.practice = {"t": (end - duration) * 1000, "end": end * 1000,
                             "kind": kind, "name": kind.capitalize()}

    def state(self, second: int) -> tuple[bool, bool, bool, float]:
        day, clock = divmod(second, DAY)
        self.schedule(day)
        asleep = clock >= self.bedtime or clock < self.wake_time
        practicing = bool(self.practice and self.practice["t"] <= second * 1000 < self.practice["end"])
        active = not asleep and not practicing and any(
            start <= clock < start + duration for start, duration in self.bursts
        )
        circadian = math.cos(2 * math.pi * (clock - 15 * 3600) / DAY)
        return asleep, practicing, active, circadian

    def sleep(self, wake: int) -> list[dict]:
        rng = random.Random(self.seed + wake)
        ts = wake - 8 * 3600
        readings = []
        for cycle in range(6):
            deep = max(6, 30 - 5 * cycle + rng.randint(-3, 3))
            rem = 12 + 4 * cycle + rng.randint(-2, 2)
            stages = (("light", 20), ("deep", deep), ("light", 65 - deep - rem),
                      ("rem", rem), ("awake", 5))
            for stage, minutes in stages:
                end = min(wake, ts + minutes * 60)
                readings.append({"t": ts * 1000, "end": end * 1000, "stage": stage})
                ts = end
                if ts == wake:
                    return readings
        return readings

    def tick(self, end: int):
        """Collect the ten seconds ending at end, then completed intervals."""
        hr = []
        for second in (end - 10, end - 5):
            asleep, practicing, active, rhythm = self.state(second)
            bpm = (self.resting_hr + 4 * rhythm - 4 * asleep - 6 * practicing
                   + 38 * active + self.noise.gauss(0, 2))
            hr.append({"t": second * 1000, "bpm": int(bounded(bpm, 30, 220))})
        yield "hr", hr

        if end % 60 == 0:
            second = end - 60
            ts = second * 1000
            asleep, practicing, active, rhythm = self.state(second)
            spo2 = bounded(97.5 - 0.7 * asleep + self.noise.gauss(0, 0.8), 80, 100)
            resp = bounded(15 + rhythm - 2 * asleep - 3 * practicing
                           + 6 * active + self.noise.gauss(0, 1), 6, 40)
            steps = 0 if asleep or practicing else self.noise.randint(65, 135) if active else (
                self.noise.randint(1, 14) if self.noise.random() < 0.18 else 0
            )
            yield "spo2", [{"t": ts, "pct": spo2}]
            yield "resp", [{"t": ts, "brpm": resp}]
            yield "steps", [{"t": ts, "count": steps, "dur_s": 60}]
            if second % 300 == 0:
                hrv = bounded(self.resting_hrv - 3 * rhythm + 8 * asleep + 14 * practicing
                              - 15 * active + self.noise.gauss(0, 4), 5, 250)
                yield "hrv", [{"t": ts, "rmssd_ms": hrv}]

        day, clock = divmod(end, DAY)
        self.schedule(day)
        if clock == self.wake_time:
            yield "sleep", self.sleep(end)
        if self.practice and clock == self.practice_end:
            yield "session", [self.practice]


def save_device(path: Path, device: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        json.dump(device, stream)
    tmp.replace(path)


class Outbox:
    def __init__(self, directory: Path):
        self.directory = directory
        self.db = sqlite3.connect(directory / "outbox.sqlite")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sequence (
                iid TEXT PRIMARY KEY, next_seq INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending (
                id INTEGER PRIMARY KEY AUTOINCREMENT, iid TEXT NOT NULL,
                kind TEXT NOT NULL, topic TEXT NOT NULL, payload TEXT NOT NULL,
                ready_at REAL NOT NULL, copies INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS pending_registration ON pending (iid)
                WHERE kind = 'register';
        """)

    def close(self) -> None:
        self.db.close()

    def _insert(self, iid: str, kind: str, topic: str, payload: dict,
                delay: float = 0, copies: int = 1) -> None:
        self.db.execute(
            "INSERT INTO pending (iid, kind, topic, payload, ready_at, copies) VALUES (?, ?, ?, ?, ?, ?)",
            (iid, kind, topic, json.dumps(payload, separators=(",", ":")), time.time() + delay, copies),
        )

    def register(self, device: dict, org_public) -> None:
        iid = device["iid"]
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO sequence VALUES (?, ?)",
                                       (iid, device["next_seq"])).rowcount
            if inserted:
                reg = crypto.wrap_dek(crypto.unb64(device["dek"]), org_public, iid,
                                      device["kv"], "dev-1", device["consent"])
                self._insert(iid, "register", f"vyana/v1/register/{iid}", reg)
            device["next_seq"] = self.db.execute(
                "SELECT next_seq FROM sequence WHERE iid = ?", (iid,)
            ).fetchone()[0]
        save_device(self.directory / f"{iid}.json", device)

    def enqueue(self, device: dict, batches, chaos: argparse.Namespace) -> None:
        iid = device["iid"]
        dek = crypto.unb64(device["dek"])
        seq = device["next_seq"]
        with self.db:
            for kind, readings in batches:
                env = crypto.seal_message(dek, iid, device["kv"], seq, kind, readings)
                if chaos.tamper_rate and random.random() < chaos.tamper_rate:
                    ciphertext = bytearray(crypto.unb64(env["ct"]))
                    ciphertext[0] ^= 1
                    env["ct"] = crypto.b64(ciphertext)
                delay = random.uniform(1, 4) if chaos.reorder_rate and random.random() < chaos.reorder_rate else 0
                copies = 2 if chaos.dup_rate and random.random() < chaos.dup_rate else 1
                self._insert(iid, kind, f"vyana/v1/data/{iid}/{kind}", env, delay, copies)
                seq += 1
            self.db.execute("UPDATE sequence SET next_seq = ? WHERE iid = ?", (seq, iid))
        device["next_seq"] = seq
        save_device(self.directory / f"{iid}.json", device)

    def ready(self, limit: int):
        return self.db.execute("""
            SELECT p.id, p.kind, p.topic, p.payload FROM pending AS p
            WHERE p.ready_at <= ? AND (
                p.kind = 'register' OR NOT EXISTS (
                    SELECT 1 FROM pending AS reg WHERE reg.iid = p.iid AND reg.kind = 'register'
                )
            )
            ORDER BY p.id LIMIT ?
        """, (time.time(), limit)).fetchall()

    def ack(self, rowid: int) -> None:
        with self.db:
            row = self.db.execute("SELECT copies FROM pending WHERE id = ?", (rowid,)).fetchone()
            if row[0] == 1:
                self.db.execute("DELETE FROM pending WHERE id = ?", (rowid,))
            else:
                self.db.execute("UPDATE pending SET copies = copies - 1 WHERE id = ?", (rowid,))

    def counts(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT kind, sum(copies) FROM pending GROUP BY kind"))


class Publisher:
    def __init__(self, client, outbox: Outbox, rate: float):
        self.client = client
        self.outbox = outbox
        self.rate = rate
        self.limit = 20
        self.credit = float(self.limit)
        self.last_flush = time.monotonic()
        self.inflight = {}
        self.active = set()
        self.connected = False
        self.pubacks = SimpleQueue()
        self.sent = Counter()
        self.acked = Counter()
        client.on_connect = self.on_connect
        client.on_disconnect = self.on_disconnect
        client.on_publish = self.on_publish

    def on_connect(self, client, userdata, flags, reason, properties) -> None:
        self.connected = not reason.is_failure
        log(f"mqtt connect {reason}")

    def on_disconnect(self, client, userdata, flags, reason, properties) -> None:
        self.connected = False
        log(f"mqtt disconnect {reason}")

    def on_publish(self, client, userdata, mid, reason, properties) -> None:
        # Paho invokes this callback while holding its outgoing-message lock.
        self.pubacks.put((mid, not reason.is_failure))

    def process_acks(self) -> None:
        while not self.pubacks.empty():
            mid, success = self.pubacks.get()
            rowid, kind = self.inflight.pop(mid)
            self.active.remove(rowid)
            if success:
                self.outbox.ack(rowid)
                self.acked[kind] += 1

    def flush(self) -> None:
        now = time.monotonic()
        self.credit = min(self.limit, self.credit + (now - self.last_flush) * self.rate)
        self.last_flush = now
        self.process_acks()
        if not self.connected:
            return
        available = min(int(self.credit), self.limit - len(self.active))
        if available <= 0:
            return
        for rowid, kind, topic, payload in self.outbox.ready(available + len(self.active)):
            if rowid in self.active:
                continue
            info = self.client.publish(topic, payload, qos=1)
            # Paho keeps accepted QoS 1 messages even if the socket drops during publish.
            if info.rc not in (mqtt.MQTT_ERR_SUCCESS, mqtt.MQTT_ERR_NO_CONN):
                break
            self.inflight[info.mid] = (rowid, kind)
            self.active.add(rowid)
            self.sent[kind] += 1
            self.credit -= 1
            available -= 1
            log(f"mqtt queued id={rowid} type={kind} topic={topic}")
            if available == 0 or info.rc == mqtt.MQTT_ERR_NO_CONN:
                break

    def summary(self) -> None:
        self.process_acks()
        queued = self.outbox.counts()
        summary = {kind: {"sent": self.sent[kind], "acked": self.acked[kind], "queued": queued.get(kind, 0)}
                   for kind in sorted(self.sent.keys() | self.acked.keys() | queued.keys())}
        log(json.dumps({"total": {"sent": self.sent.total(), "acked": self.acked.total(),
                                  "queued": sum(queued.values())}, "by_type": summary}))


def device_paths(directory: Path) -> list[Path]:
    paths = []
    for path in directory.glob("*.json"):
        try:
            iid = uuid.UUID(path.stem)
        except ValueError:
            continue
        if iid.version == 4 and str(iid) == path.stem:
            paths.append(path)
    return sorted(paths)


def devices(directory: Path, count: int, outbox: Outbox):
    existing = device_paths(directory)
    pool = [json.loads(path.read_text()) for path in existing[:count]]
    org_public = crypto.load_org_public()
    for _ in range(count - len(pool)):
        device = {"iid": str(uuid.uuid4()), "kv": 1, "dek": crypto.b64(crypto.new_dek()),
                  "next_seq": 1, "consent": random.choice(CONSENTS)}
        save_device(directory / f"{device['iid']}.json", device)
        pool.append(device)
    for device in pool:
        outbox.register(device, org_public)
    return [(device, Physiology(device["iid"])) for device in pool]


def history_batches(physiology: Physiology, start: int, end: int):
    grouped = defaultdict(list)
    for tick in range(start + TICK, end + 1, TICK):
        for kind, readings in physiology.tick(tick):
            grouped[kind].extend(readings)
    for kind, readings in grouped.items():
        for index in range(0, len(readings), MAX_READINGS):
            yield kind, readings[index:index + MAX_READINGS]


class Connection:
    def __init__(self, client, publisher: Publisher, args: argparse.Namespace):
        self.client = client
        self.publisher = publisher
        self.args = args
        self.offline_until = None
        self.next_offline = time.monotonic() + args.offline_every

    def start(self) -> None:
        self.client.connect_async(self.args.host, self.args.port)
        self.client.loop_start()

    def pump(self) -> None:
        now = time.monotonic()
        if self.offline_until is not None:
            if now < self.offline_until:
                return
            self.start()
            self.offline_until = None
            self.next_offline = now + self.args.offline_every
        elif self.args.offline_every and now >= self.next_offline:
            self.client.disconnect()
            self.client.loop_stop()
            self.offline_until = now + self.args.offline_for
            return
        self.publisher.flush()


def live(pool, outbox: Outbox, connection: Connection, args: argparse.Namespace) -> None:
    first_tick = int(time.time()) // TICK * TICK
    started = time.monotonic()
    tick = first_tick + TICK
    while True:
        now = time.monotonic()
        if tick <= first_tick + (now - started) * args.speed:
            for device, physiology in pool:
                outbox.enqueue(device, physiology.tick(tick), args)
            tick += TICK
        else:
            time.sleep(min(0.02, (started + (tick - first_tick) / args.speed) - now))
        connection.pump()


def backfill(pool, outbox: Outbox, connection: Connection, args: argparse.Namespace) -> int:
    end = int(time.time()) // TICK * TICK
    start = end - args.days * DAY
    for hour in range(start, end, 3600):
        for device, physiology in pool:
            outbox.enqueue(device, history_batches(physiology, hour, min(hour + 3600, end)), args)
            connection.pump()
    last_progress = time.monotonic()
    acked = connection.publisher.acked.total()
    while outbox.counts():
        connection.pump()
        current = connection.publisher.acked.total()
        if current != acked:
            last_progress = time.monotonic()
            acked = current
        if time.monotonic() - last_progress >= args.drain_timeout:
            log("backfill drain timed out; queued containers will resume on the next run")
            return 1
        time.sleep(0.005)
    return 0


def arguments(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("live", "backfill"), default="live")
    parser.add_argument("--phones", type=int, default=5)
    parser.add_argument("--reset", action="store_true", help="Delete existing simulator devices and outbox")
    parser.add_argument("--device-dir", type=Path, default=Path(".sim_devices"))
    parser.add_argument("--speed", type=float, default=1, help="Live clock multiplier")
    parser.add_argument("--days", type=int, default=1, help="Days of history in backfill mode")
    parser.add_argument("--publish-rate", type=float, default=250, help="Maximum sustained MQTT publishes per second")
    parser.add_argument("--drain-timeout", type=float, default=60, help="Backfill seconds without a PUBACK before exiting")
    parser.add_argument("--dup-rate", type=float, default=0, help="Probability of resending each container")
    parser.add_argument("--reorder-rate", type=float, default=0, help="Probability of delaying each container by 1–4 s")
    parser.add_argument("--tamper-rate", type=float, default=0, help="Probability of flipping a ciphertext byte per container")
    parser.add_argument("--offline-every", type=float, default=0, help="Connected seconds between simulated outages")
    parser.add_argument("--offline-for", type=float, default=5, help="Simulated outage duration in seconds")
    parser.add_argument("--host", default=os.getenv("VYANA_MQTT_HOST", "localhost"))
    parser.add_argument("--port", type=int, default=os.getenv("VYANA_MQTT_PORT", "8883"))
    parser.add_argument("--ca", default=os.getenv("VYANA_MQTT_CA", "certs/ca.pem"))
    parser.add_argument("--username", default=os.getenv("VYANA_MQTT_USER", "phone"))
    parser.add_argument("--password", default=os.getenv("VYANA_MQTT_PASSWORD", "phone-dev"))
    args = parser.parse_args(argv)
    for name in ("dup_rate", "reorder_rate", "tamper_rate"):
        if not 0 <= getattr(args, name) <= 1:
            parser.error(f"--{name.replace('_', '-')} must be between 0 and 1")
    for name in ("phones", "days", "speed", "publish_rate", "drain_timeout", "offline_for"):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive and finite")
    if not math.isfinite(args.offline_every) or args.offline_every < 0:
        parser.error("--offline-every must be nonnegative and finite")
    return args


def main(argv=None) -> int:
    args = arguments(argv)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    client.username_pw_set(args.username, args.password)
    client.tls_set(ca_certs=args.ca)
    args.device_dir.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (args.device_dir / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"another simulator is already using {args.device_dir}. Stop it (Ctrl+C), or give this run "
                f"its own phones with --device-dir {args.device_dir}_2")
            return 1
        if args.reset:
            for path in device_paths(args.device_dir):
                path.unlink()
            for filename in ("outbox.sqlite", "outbox.sqlite-wal", "outbox.sqlite-shm"):
                (args.device_dir / filename).unlink(missing_ok=True)
        with contextlib.closing(Outbox(args.device_dir)) as outbox:
            pool = devices(args.device_dir, args.phones, outbox)
            publisher = Publisher(client, outbox, args.publish_rate)
            connection = Connection(client, publisher, args)
            connection.start()
            try:
                if args.mode == "backfill":
                    return backfill(pool, outbox, connection, args)
                live(pool, outbox, connection, args)
            except KeyboardInterrupt:
                return 0
            finally:
                client.disconnect()
                client.loop_stop()
                publisher.summary()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
