"""Pure tests for the hardening changes (no network)."""

from __future__ import annotations

import gzip
import json
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from nats.errors import NoRespondersError, TimeoutError as NatsTimeout

from vyana_rt import common
from vyana_rt.crypto import b64, msg_aad, new_dek, open_message, seal_message
from vyana_rt.keyservice import KeyService
from vyana_rt.questdb_schema import canonical, num, to_rows
from vyana_rt.worker import Reject, Worker

IID = "11111111-1111-4111-8111-111111111111"
OTHER_IID = "22222222-2222-4222-8222-222222222222"
NOW_MS = 1_765_000_000_000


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
    def __init__(self, dek_b64: str | None = None, request_error: Exception | None = None,
                 reply: dict | None = None):
        self.dek_b64 = dek_b64
        self.request_error = request_error
        self.reply = reply
        self.published: list[tuple[str, bytes]] = []
        self.requests: list[tuple[str, bytes]] = []

    async def request(self, subject: str, payload: bytes, timeout: float = 2):
        self.requests.append((subject, payload))
        if self.request_error is not None:
            raise self.request_error
        if self.reply is not None:
            return FakeResponse(self.reply)
        return FakeResponse({"ok": True, "dek": self.dek_b64})

    async def publish(self, subject: str, payload: bytes):
        self.published.append((subject, payload))


class FakeSender:
    def __init__(self):
        self.rows: list = []

    def row(self, table, symbols=None, columns=None, at=None):
        self.rows.append({"table": table, "symbols": symbols, "columns": columns, "at": at})

    def flush(self):
        pass


def sealed_msg(dek: bytes, rtype: str = "hr", seq: int = 1, readings=None,
               iid: str = IID, now_ms: int = NOW_MS) -> FakeMsg:
    readings = readings if readings is not None else [{"t": now_ms - 1000, "bpm": 72}]
    env = seal_message(dek, iid, 1, seq, rtype, readings, ts_ms=now_ms)
    return FakeMsg(f"vyana.v1.data.{iid}.{rtype}", env)


# 1. questdb_schema.num


@pytest.mark.parametrize("bad", [True, "60", float("nan"), float("inf")])
def test_num_rejects_non_contract_numbers(bad):
    with pytest.raises(ValueError):
        num(bad)


def test_num_integer_validation():
    with pytest.raises(ValueError):
        num(60.5, integer=True)
    result = num(60.0, integer=True)
    assert result == 60 and type(result) is int


# 2. to_rows validation


def test_to_rows_drops_bool_and_string_bpm():
    t = NOW_MS - 1000
    rows, dropped = to_rows(IID, "hr", 1, [{"t": t, "bpm": True}], NOW_MS)
    assert dropped == 1 and rows == []

    rows, dropped = to_rows(IID, "hr", 2, [{"t": t, "bpm": "70"}], NOW_MS)
    assert dropped == 1 and rows == []


# 3. canonical fields and live channel


def test_canonical_strips_extra_fields():
    assert canonical("hr", {"t": 1, "bpm": 60, "extra": "x"}) == {"t": 1, "bpm": 60}


async def test_handle_batch_publishes_canonical_live_readings():
    dek = new_dek()
    nc = FakeNC(b64(dek))
    w = Worker(nc)
    t = NOW_MS - 1000
    msg = sealed_msg(dek, readings=[{"t": t, "bpm": 72, "extra": "x"}])
    await w.handle_batch([msg], FakeSender())
    live = [(s, json.loads(d)) for s, d in nc.published if s == f"{common.SUBJ_READINGS}.hr"]
    assert len(live) == 1
    assert live[0][1]["readings"] == [{"t": t, "bpm": 72}]
    assert "extra" not in live[0][1]["readings"][0]


# 4. open_message plaintext limit


def test_open_message_rejects_gzip_bomb():
    dek = new_dek()
    raw = b"[" + b"0," * 600000 + b"0]"
    payload = gzip.compress(raw)
    hdr = {"v": 1, "iid": IID, "kv": 1, "seq": 1, "type": "hr", "ts": NOW_MS}
    nonce = os.urandom(12)
    env = {**hdr, "n": b64(nonce),
           "ct": b64(AESGCM(dek).encrypt(nonce, payload, msg_aad(hdr)))}
    with pytest.raises(ValueError):
        open_message(env, dek)


async def test_worker_open_maps_oversized_payload_to_bad_payload():
    dek = new_dek()
    raw = b"[" + b"0," * 600000 + b"0]"
    payload = gzip.compress(raw)
    hdr = {"v": 1, "iid": IID, "kv": 1, "seq": 1, "type": "hr", "ts": NOW_MS}
    nonce = os.urandom(12)
    env = {**hdr, "n": b64(nonce),
           "ct": b64(AESGCM(dek).encrypt(nonce, payload, msg_aad(hdr)))}
    w = Worker(FakeNC())
    w.deks[(IID, 1)] = dek
    msg = FakeMsg(f"vyana.v1.data.{IID}.hr", env)
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "bad_payload"


# 5. Worker.dek


@pytest.mark.parametrize("error", [NatsTimeout(), NoRespondersError()])
async def test_dek_transport_errors_are_retryable(error):
    w = Worker(FakeNC(request_error=error))
    with pytest.raises(Reject) as exc:
        await w.dek(IID, 1)
    assert exc.value.reason == "key_service_unavailable"
    assert exc.value.retry == -1


async def test_dek_revoked_is_final():
    w = Worker(FakeNC(reply={"ok": False, "error": "revoked"}))
    with pytest.raises(Reject) as exc:
        await w.dek(IID, 1)
    assert exc.value.reason == "revoked"
    assert exc.value.retry is None


# 6. Worker.forget


async def test_forget_clears_state_and_refuses_install_without_requesting_key():
    dek = new_dek()
    nc = FakeNC(b64(dek))
    w = Worker(nc)
    w.deks[(IID, 1)] = dek
    w.deks[(OTHER_IID, 1)] = b"other"
    w.seen[IID].add(1)
    w.seen[OTHER_IID].add(2)

    w.forget(IID)
    assert all(k[0] != IID for k in w.deks)
    assert (OTHER_IID, 1) in w.deks
    assert IID not in w.seen
    assert OTHER_IID in w.seen

    msg = sealed_msg(dek, seq=2)
    with pytest.raises(Reject) as exc:
        await w.open(msg)
    assert exc.value.reason == "revoked"
    assert nc.requests == []


# 7. handle_batch continues after non-object JSON message


async def test_handle_batch_terms_non_object_json_and_continues():
    dek = new_dek()
    nc = FakeNC(b64(dek))
    w = Worker(nc)
    bad = FakeMsg(f"vyana.v1.data.{IID}.hr", b"[1,2]")
    good = sealed_msg(dek, seq=2)
    sender = FakeSender()
    await w.handle_batch([bad, good], sender)
    assert bad.terms == 1
    assert bad.acks == 0 and bad.naks == []
    assert good.acks == 1 and good.terms == 0
    assert len(sender.rows) == 1


# 8. Worker.reject retry=-1 keeps redelivering


async def test_reject_retry_forever_naks_even_after_many_deliveries():
    nc = FakeNC()
    w = Worker(nc)
    msg = FakeMsg(f"vyana.v1.data.{IID}.hr", {}, delivered=1000)
    await w.reject(msg, Reject("key_service_unavailable", retry=-1))
    assert len(msg.naks) == 1
    assert msg.terms == 0
    assert msg.acks == 0


# 9. KeyService.check


def valid_reg(**overrides) -> dict:
    reg = {"v": 1, "iid": IID, "kv": 1, "epk": "a", "n": "b", "ct": "c"}
    reg.update(overrides)
    return reg


def test_keyservice_check_rejections():
    subject = f"vyana.v1.register.{IID}"
    svc = KeyService(None, None, None, None, None)
    assert svc.check(subject, ["not", "a", "dict"]) == "bad_json"
    assert svc.check(subject, valid_reg(consent=[["core"]])) == "bad_consent"
    assert svc.check(subject, valid_reg(kv=True)) == "bad_kv"
    svc.revoked.add(IID)
    assert svc.check(subject, valid_reg()) == "revoked"
