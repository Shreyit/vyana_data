"""Plain mode (HTTPS only, no end-to-end encryption): ingest, worker, downgrade guard and forget. No network."""

from __future__ import annotations

import json

import pytest
from nats.js.errors import KeyNotFoundError, NoKeysError
from starlette.testclient import TestClient

from test_hardening import IID, NOW_MS, FakeMsg, FakeNC, FakeSender, sealed_msg
from test_ingest import FakeJS, envelope
from test_ingest import FakeNC as IngestNC
from vyana_rt import common, forget, ingest
from vyana_rt.crypto import b64, new_dek, plain_message
from vyana_rt.ingest import IngestService, create_app
from vyana_rt.worker import Reject, Worker

TOKEN = "a-real-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeKV:
    def __init__(self, data: dict | None = None, error: Exception | None = None):
        self.data, self.error = dict(data or {}), error

    async def get(self, key):
        if self.error:
            raise self.error
        if key not in self.data:
            raise KeyNotFoundError
        return self.data[key]

    async def put(self, key, value):
        self.data[key] = value

    async def keys(self):
        if not self.data:
            raise NoKeysError
        return list(self.data)


def plain(seq: int = 1, rtype: str = "hr", readings=None, **overrides) -> dict:
    readings = [{"t": NOW_MS - 1000, "bpm": 72}] if readings is None else readings
    return plain_message(IID, seq, rtype, readings, ts_ms=NOW_MS) | overrides


def plain_app(revoked: FakeKV | None = None):
    js = FakeJS()
    return TestClient(create_app(IngestService(IngestNC(), js, revoked or FakeKV()), "plain", TOKEN)), js


def post(client, envelopes, headers=AUTH):
    return client.post("/v1/batch", json={"iid": IID, "envelopes": envelopes}, headers=headers)


# ---------------------------------------------------------------- ingest


def test_plain_envelope_is_stored_on_the_same_subject_and_id():
    client, js = plain_app()
    assert post(client, [plain(seq=3)]).json() == {"stored": [3], "rejected": [], "retry": []}
    subject, payload, headers = js.published[0]
    assert subject == f"vyana.v1.data.{IID}.hr" and headers == {"Nats-Msg-Id": f"{IID}:3"}
    assert json.loads(payload) == plain(seq=3)


def test_plain_ingest_rejects_bad_shapes():
    client, js = plain_app()
    bad = [
        (envelope(seq=1), "sealed_not_allowed"),
        (plain(seq=2, enc="aes"), "sealed_not_allowed"),
        (plain(seq=0), "bad_header"),
        (plain(seq=4, ts="now"), "bad_header"),
        (plain(seq=5, readings=[]), "bad_payload"),
        (plain(seq=6, readings=[{}] * 501), "bad_payload"),
        (plain(seq=7, readings={"t": 1}), "bad_payload"),
        (plain(seq=8, readings=[{"t": 1, "x": "y" * 1_000_000}]), "bad_payload"),
        (plain(seq=9, rtype="bogus"), "unknown_type"),
        (plain(seq=True), "bad_header"),
    ]
    body = post(client, [env for env, _ in bad]).json()
    assert [r["reason"] for r in body["rejected"]] == [reason for _, reason in bad]
    assert body["stored"] == [] and js.published == []


def test_plain_mode_has_no_registration_and_checks_the_token_first():
    client, js = plain_app()
    assert client.post("/v1/register", json={}).status_code == 401
    assert client.post("/v1/register", json={}, headers=AUTH).status_code == 404
    assert post(client, [plain()], {"Authorization": "Bearer phone-dev"}).status_code == 401
    assert post(client, [plain()], {"Authorization": "Bearer t\u00f6ken".encode("latin-1")}).status_code == 401
    assert js.published == []


def test_sealed_ingest_refuses_plaintext():
    js = FakeJS()
    client = TestClient(create_app(IngestService(IngestNC(), js), "sealed", TOKEN))
    smuggled = envelope(seq=2) | {"enc": "none", "readings": [{"t": 1, "bpm": 60}]}
    body = post(client, [plain(seq=1), smuggled]).json()
    assert body["rejected"] == [{"seq": 1, "reason": "plaintext_not_allowed"},
                                {"seq": 2, "reason": "plaintext_not_allowed"}]
    assert js.published == []


def test_revoked_install_is_refused_and_an_unknown_state_is_not_stored():
    client, js = plain_app(FakeKV({IID: b"1"}))
    r = post(client, [plain()])
    assert (r.status_code, r.json()) == (403, {"error": "revoked"})
    client, js2 = plain_app(FakeKV(error=TimeoutError()))
    assert post(client, [plain()]).status_code == 503
    assert js.published == js2.published == []


def test_plain_mode_needs_a_real_token(monkeypatch):
    for name in ("VYANA_INGEST_TOKEN", "VYANA_INGEST_DEV_TOKEN", "VYANA_DEV"):
        monkeypatch.delenv(name, raising=False)
    for token in ("", "phone-dev"):
        monkeypatch.setenv("VYANA_INGEST_TOKEN", token)
        with pytest.raises(SystemExit):
            ingest.upload_token("plain")
    monkeypatch.setenv("VYANA_DEV", "1")
    assert ingest.upload_token("plain") == "phone-dev"
    monkeypatch.delenv("VYANA_DEV")
    monkeypatch.setenv("VYANA_INGEST_TOKEN", TOKEN)
    assert ingest.upload_token("plain") == TOKEN


def test_a_mode_typo_stops_the_service(monkeypatch):
    monkeypatch.setattr(common, "MODE", "Sealed")
    with pytest.raises(SystemExit):
        common.require_mode()


# ---------------------------------------------------------------- worker


async def test_plain_worker_writes_without_a_key_and_drops_duplicates():
    nc, sender = FakeNC(), FakeSender()
    worker = Worker(nc, "plain")
    msgs = [FakeMsg(f"vyana.v1.data.{IID}.hr", plain()) for _ in range(2)]
    await worker.handle_batch(msgs, sender)
    assert [r["table"] for r in sender.rows] == ["vitals"]
    assert [m.acks for m in msgs] == [1, 1]
    assert nc.requests == []   # the key service was never asked


@pytest.mark.parametrize("mode, reason", [("plain", "sealed_not_allowed"), ("sealed", "plaintext_not_allowed")])
async def test_each_worker_mode_refuses_the_other(mode, reason):
    dek = new_dek()
    msg = sealed_msg(dek) if mode == "plain" else FakeMsg(f"vyana.v1.data.{IID}.hr", plain())
    with pytest.raises(Reject) as exc:
        await Worker(FakeNC(b64(dek)), mode).open(msg)
    assert exc.value.reason == reason and exc.value.retry is None


async def test_plain_worker_rejects_bad_payload_and_revoked():
    worker = Worker(FakeNC(), "plain")
    for readings in (None, [], [{}] * 501, "x"):
        with pytest.raises(Reject) as exc:
            await worker.open(FakeMsg(f"vyana.v1.data.{IID}.hr", plain() | {"readings": readings}))
        assert exc.value.reason == "bad_payload"
    worker.forget(IID)
    with pytest.raises(Reject) as exc:
        await worker.open(FakeMsg(f"vyana.v1.data.{IID}.hr", plain()))
    assert exc.value.reason == "revoked"


# ---------------------------------------------------------------- forget


class ForgetJS:
    def __init__(self, keys: dict | None = None):
        self.buckets = {common.KEYS_BUCKET: FakeKV(keys), common.REVOKED_BUCKET: FakeKV()}
        self.purged: list[str] = []

    async def key_value(self, name):
        return self.buckets[name]

    async def purge_stream(self, name, subject=None):
        self.purged.append(subject)


async def test_forget_plain_revokes_announces_and_purges_without_a_key_service():
    nc, js = FakeNC(), ForgetJS()
    await forget.revoke_plain(nc, js, IID)
    assert IID in js.buckets[common.REVOKED_BUCKET].data
    assert nc.published == [(common.SUBJ_FORGET, json.dumps({"iid": IID}).encode())]
    assert f"vyana.v1.data.{IID}.>" in js.purged
    assert nc.requests == []


async def test_forget_plain_refuses_an_install_that_still_has_device_keys():
    js = ForgetJS({f"{IID}.1": b"{}"})
    with pytest.raises(SystemExit):
        await forget.revoke_plain(FakeNC(), js, IID)
    assert js.purged == [] and js.buckets[common.REVOKED_BUCKET].data == {}
