"""Pure unit tests for the decrypt path (no network)."""

from __future__ import annotations

import base64
import json
import time

import pytest

from vyana_rt import common
from vyana_rt.crypto import b64, new_dek, seal_message
from vyana_rt.questdb_schema import to_rows
from vyana_rt.worker import UNKNOWN_KEY_RETRIES, Reject, Worker

IID = "11111111-1111-4111-8111-111111111111"
NOW_MS = 1_765_000_000_000


# ------------------------------------------------------------------ fakes


class FakeMetadata:
    def __init__(self, num_delivered: int = 1):
        self.num_delivered = num_delivered


class FakeMsg:
    def __init__(self, subject: str, data: dict | bytes, delivered: int = 1):
        self.subject = subject
        self.data = json.dumps(data).encode() if isinstance(data, dict) else data
        self.metadata = FakeMetadata(delivered)
        self.acks = 0
        self.naks: list = []
        self.terms = 0

    async def ack(self):
        self.acks += 1

    async def nak(self, delay: int = 0):
        self.naks.append(delay)

    async def term(self):
        self.terms += 1


class FakeResponse:
    def __init__(self, data: dict):
        self.data = json.dumps(data).encode()


class FakeNC:
    def __init__(self, dek_b64: str | None = None, ok: bool = True):
        self.dek_b64 = dek_b64
        self.ok = ok
        self.published: list[tuple[str, bytes]] = []
        self.requests: list[tuple[str, bytes]] = []

    async def request(self, subject: str, payload: bytes, timeout: float = 2):
        self.requests.append((subject, payload))
        if self.ok:
            return FakeResponse({"ok": True, "dek": self.dek_b64})
        return FakeResponse({"ok": False, "error": "unknown_key"})

    async def publish(self, subject: str, payload: bytes):
        self.published.append((subject, payload))


class FakeSender:
    def __init__(self, fail_flush: bool = False):
        self.rows: list = []
        self.flushes = 0
        self.fail_flush = fail_flush

    def row(self, table, symbols=None, columns=None, at=None):
        self.rows.append({"table": table, "symbols": symbols, "columns": columns, "at": at})

    def flush(self):
        self.flushes += 1
        if self.fail_flush:
            raise RuntimeError("questdb down")


def make_worker_with_dek(dek: bytes, ok: bool = True) -> Worker:
    nc = FakeNC(b64(dek), ok=ok)
    return Worker(nc)


def sealed_msg(dek: bytes, rtype: str = "hr", seq: int = 1, readings=None,
               subject_iid: str = IID, now_ms: int | None = None) -> FakeMsg:
    now_ms = NOW_MS if now_ms is None else now_ms
    readings = readings if readings is not None else [{"t": now_ms - 1000, "bpm": 72}]
    env = seal_message(dek, IID, 1, seq, rtype, readings, ts_ms=now_ms)
    return FakeMsg(f"vyana.v1.data.{subject_iid}.{rtype}", env)


# ------------------------------------------------------------------ 1. to_rows


def test_to_rows_every_type_maps_to_table_and_columns():
    t = NOW_MS - 5000
    received = NOW_MS

    rows, dropped = to_rows(IID, "hr", 1, [{"t": t, "bpm": 72}], NOW_MS)
    assert dropped == 0 and len(rows) == 1
    assert rows[0].table == "vitals"
    assert rows[0].symbols == {"iid": IID, "metric": "hr"}
    assert set(rows[0].columns) == {"value", "seq", "received_at"}

    rows, dropped = to_rows(IID, "hrv", 2, [{"t": t, "rmssd_ms": 55.5}], NOW_MS)
    assert dropped == 0 and rows[0].symbols == {"iid": IID, "metric": "hrv"}
    assert rows[0].columns["value"] == 55.5

    rows, dropped = to_rows(IID, "spo2", 3, [{"t": t, "pct": 98.0}], NOW_MS)
    assert dropped == 0 and rows[0].symbols["metric"] == "spo2"

    rows, dropped = to_rows(IID, "resp", 4, [{"t": t, "brpm": 14.0}], NOW_MS)
    assert dropped == 0 and rows[0].symbols["metric"] == "resp"

    rows, dropped = to_rows(IID, "steps", 5, [{"t": t, "count": 100, "dur_s": 60}], NOW_MS)
    assert dropped == 0 and rows[0].table == "steps"
    assert rows[0].symbols == {"iid": IID}
    assert set(rows[0].columns) == {"count", "dur_s", "seq", "received_at"}
    assert rows[0].columns["count"] == 100

    rows, dropped = to_rows(
        IID, "sleep", 6,
        [{"t": t, "end": t + 3600_000, "stage": "deep"}], NOW_MS,
    )
    assert dropped == 0 and rows[0].table == "sleep"
    assert rows[0].symbols == {"iid": IID, "stage": "deep"}
    assert set(rows[0].columns) == {"end_ts", "seq", "received_at"}

    rows, dropped = to_rows(
        IID, "session", 7,
        [{"t": t, "end": t + 600_000, "kind": "breathwork", "name": "Box"}], NOW_MS,
    )
    assert dropped == 0 and rows[0].table == "sessions"
    assert rows[0].symbols == {"iid": IID, "kind": "breathwork"}
    assert set(rows[0].columns) == {"end_ts", "name", "seq", "received_at"}


def test_to_rows_drops_out_of_range_and_counts():
    t = NOW_MS - 5000
    rows, dropped = to_rows(IID, "hr", 1, [{"t": t, "bpm": 250}, {"t": t, "bpm": 72}], NOW_MS)
    assert dropped == 1 and len(rows) == 1 and rows[0].columns["value"] == 72.0

    rows, dropped = to_rows(IID, "spo2", 1, [{"t": t, "pct": 70}], NOW_MS)
    assert dropped == 1 and rows == []

    rows, dropped = to_rows(IID, "steps", 1, [{"t": t, "count": -1, "dur_s": 60}], NOW_MS)
    assert dropped == 1 and rows == []


def test_to_rows_drops_future_timestamp():
    future = int(time.time() * 1000) + 11 * 60 * 1000
    rows, dropped = to_rows(IID, "hr", 1, [{"t": future, "bpm": 72}], NOW_MS)
    assert dropped == 1 and rows == []


def test_to_rows_drops_sleep_end_before_start():
    t = NOW_MS - 3600_000
    rows, dropped = to_rows(
        IID, "sleep", 1, [{"t": t, "end": t - 1000, "stage": "light"}], NOW_MS
    )
    assert dropped == 1 and rows == []


def test_to_rows_drops_unknown_stage():
    t = NOW_MS - 3600_000
    rows, dropped = to_rows(
        IID, "sleep", 1, [{"t": t, "end": t + 60_000, "stage": "dreaming"}], NOW_MS
    )
    assert dropped == 1 and rows == []


# ------------------------------------------------------------------ 2. Worker.open


async def test_open_valid_container():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    readings = [{"t": NOW_MS - 1000, "bpm": 72}]
    msg = sealed_msg(dek, readings=readings)
    env, out = await w.open(msg)
    assert env["iid"] == IID and env["type"] == "hr" and env["seq"] == 1
    assert out == readings


async def test_open_subject_mismatch():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    other = "22222222-2222-4222-8222-222222222222"
    msg = sealed_msg(dek, subject_iid=other)
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "subject_mismatch"


async def test_open_tampered_ct_bad_tag():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    msg = sealed_msg(dek)
    env = json.loads(msg.data)
    ct = bytearray(base64.b64decode(env["ct"]))
    ct[0] ^= 0xFF
    env["ct"] = base64.b64encode(bytes(ct)).decode()
    msg.data = json.dumps(env).encode()
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "bad_tag"


async def test_open_edited_seq_bad_tag():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    msg = sealed_msg(dek, seq=1)
    env = json.loads(msg.data)
    env["seq"] = 2
    msg.data = json.dumps(env).encode()
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "bad_tag"


async def test_open_unknown_key_retries():
    dek = new_dek()
    w = make_worker_with_dek(dek, ok=False)
    msg = sealed_msg(dek)
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "unknown_key"
    assert exc.value.retry == UNKNOWN_KEY_RETRIES


# ------------------------------------------------------------------ 3. Worker.handle_batch


async def test_handle_batch_same_message_twice_one_write_both_acked():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    readings = [{"t": NOW_MS, "bpm": 72}]
    m1 = sealed_msg(dek, seq=1, readings=readings)
    m2 = sealed_msg(dek, seq=1, readings=readings)
    sender = FakeSender()
    # Use current timestamps so readings are not dropped as future.
    # seal_message fixed ts_ms=NOW_MS; recent is fine either way, only ts header matters.
    await w.handle_batch([m1, m2], sender)
    assert len(sender.rows) == 1
    assert m1.acks == 1 and m2.acks == 1
    assert m1.naks == [] and m2.naks == []
    assert m1.terms == 0 and m2.terms == 0


async def test_handle_batch_seen_in_previous_batch_is_duplicate():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    msg1 = sealed_msg(dek, seq=5)
    sender = FakeSender()
    await w.handle_batch([msg1], sender)
    assert len(sender.rows) == 1 and msg1.acks == 1

    msg2 = sealed_msg(dek, seq=5)
    await w.handle_batch([msg2], sender)
    assert len(sender.rows) == 1  # no new rows
    assert msg2.acks == 1
    assert msg2.naks == [] and msg2.terms == 0


async def test_handle_batch_flush_failure_naks_all():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    m1 = sealed_msg(dek, seq=1)
    m2 = sealed_msg(dek, seq=2)
    sender = FakeSender(fail_flush=True)
    await w.handle_batch([m1, m2], sender)
    assert m1.acks == 0 and m2.acks == 0
    assert len(m1.naks) == 1 and len(m2.naks) == 1
    assert m1.terms == 0 and m2.terms == 0


async def test_handle_batch_bad_message_termed():
    dek = new_dek()
    w = make_worker_with_dek(dek)
    msg = sealed_msg(dek)
    env = json.loads(msg.data)
    ct = bytearray(base64.b64decode(env["ct"]))
    ct[0] ^= 0xFF
    env["ct"] = base64.b64encode(bytes(ct)).decode()
    msg.data = json.dumps(env).encode()
    sender = FakeSender()
    await w.handle_batch([msg], sender)
    assert msg.terms == 1
    assert msg.acks == 0 and msg.naks == []
    assert sender.rows == []
    # rejected notification published
    assert any(subj == common.SUBJ_REJECTED for subj, _ in w.nc.published)
