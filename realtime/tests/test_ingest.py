"""Unit tests for the HTTPS ingest service (no network)."""

from __future__ import annotations

import asyncio
import json

from starlette.testclient import TestClient

from vyana_rt.ingest import ENVELOPES, IngestService, create_app

IID = "11111111-1111-4111-8111-111111111111"
OTHER_IID = "22222222-2222-4222-8222-222222222222"
AUTH = {"Authorization": "Bearer phone-dev"}


class FakeAck:
    def __init__(self, duplicate: bool = False):
        self.duplicate = duplicate


class FakeNC:
    def __init__(self, connected: bool = True):
        self.is_connected = connected


class FakeJS:
    def __init__(
        self,
        stream_exists: bool = True,
        duplicate_ids: set[str] | None = None,
        failures: dict[str, Exception] | None = None,
    ):
        self.stream_exists = stream_exists
        self.duplicate_ids = duplicate_ids or set()
        self.failures = failures or {}
        self.published: list[tuple[str, bytes, dict]] = []

    async def stream_info(self, name: str):
        if not self.stream_exists:
            raise KeyError(name)
        return {"name": name}

    async def publish(self, subject: str, payload: bytes, headers: dict | None = None):
        headers = headers or {}
        self.published.append((subject, payload, headers))
        msg_id = headers.get("Nats-Msg-Id", "")
        if msg_id in self.failures:
            raise self.failures[msg_id]
        return FakeAck(duplicate=msg_id in self.duplicate_ids)


def make_app(connected: bool = True, stream_exists: bool = True, **js_kwargs):
    js = FakeJS(stream_exists=stream_exists, **js_kwargs)
    svc = IngestService(FakeNC(connected), js)
    return create_app(svc), js


def registration(**overrides) -> dict:
    reg = {
        "v": 1,
        "iid": IID,
        "kv": 1,
        "kid": "dev-1",
        "epk": "ZXBr",
        "n": "bm9uY2U=",
        "ct": "Y2lwaGVydGV4dA==",
        "consent": ["core"],
    }
    reg.update(overrides)
    return reg


def envelope(seq: int = 1, rtype: str = "hr", **overrides) -> dict:
    env = {
        "v": 1,
        "iid": IID,
        "kv": 1,
        "seq": seq,
        "type": rtype,
        "ts": 1_765_000_000_000,
        "n": "bm9uY2U=",
        "ct": "Y2lwaGVydGV4dA==",
    }
    env.update(overrides)
    return env


def test_401_without_or_with_wrong_token():
    app, js = make_app()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "phone-dev"}):
            r = client.post("/v1/register", json=registration(), headers=headers)
            assert r.status_code == 401
            assert r.json()["error"] == "unauthorized"
            r = client.post("/v1/batch", json={"iid": IID, "envelopes": [envelope()]}, headers=headers)
            assert r.status_code == 401
    assert js.published == []


def test_bad_registration_returns_400():
    app, js = make_app()
    with TestClient(app) as client:
        bad_payloads = [
            b"not json",
            b"[]",
            registration(v=2),
            registration(v=True),
            registration(iid="not-a-uuid"),
            registration(kv=0),
            registration(kv=True),
            registration(kv="1"),
            registration(epk=1),
            registration(n=None),
            registration(ct=["x"]),
        ]
        for payload in bad_payloads:
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            r = client.post("/v1/register", content=raw, headers=AUTH)
            assert r.status_code == 400, payload
            assert r.json()["error"] == "bad_registration"
    assert js.published == []


def test_register_publishes_and_reports_duplicate():
    msg_id = f"reg:{IID}:1"
    app, js = make_app(duplicate_ids={msg_id})
    reg = registration()
    with TestClient(app) as client:
        r = client.post("/v1/register", json=reg, headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"stored": True, "duplicate": True}
    assert len(js.published) == 1
    subject, payload, headers = js.published[0]
    assert subject == f"vyana.v1.register.{IID}"
    assert headers == {"Nats-Msg-Id": msg_id}
    assert json.loads(payload) == reg


def test_batch_over_limits_returns_413():
    app, js = make_app()
    with TestClient(app) as client:
        big = client.post(
            "/v1/batch",
            content=b"x" * (5 * 1024 * 1024 + 1),
            headers={**AUTH, "Content-Type": "application/json"},
        )
        assert big.status_code == 413
        assert big.json()["error"] == "body_too_large"

        too_many = client.post(
            "/v1/batch",
            json={"iid": IID, "envelopes": [envelope(seq=i + 1) for i in range(201)]},
            headers=AUTH,
        )
        assert too_many.status_code == 413
        assert too_many.json()["error"] == "too_many_envelopes"
    assert js.published == []


def test_batch_mixed_envelopes_and_retry():
    failures = {
        f"{IID}:3": RuntimeError("broker unavailable"),
        f"{IID}:5": asyncio.TimeoutError("publish timed out"),
    }
    app, js = make_app(failures=failures)
    envelopes = [
        envelope(seq=1),
        envelope(seq=2, v=2),
        envelope(seq=3),
        envelope(seq=4, rtype="bogus"),
        envelope(seq=5),
        envelope(seq=6),
        envelope(seq=7, iid=OTHER_IID),
        envelope(seq=8, kv="1"),
        envelope(seq=9, n=123),
    ]
    with TestClient(app) as client:
        r = client.post("/v1/batch", json={"iid": IID, "envelopes": envelopes}, headers=AUTH)

    assert r.status_code == 200
    body = r.json()
    assert body["stored"] == [1, 6]
    assert body["retry"] == [3, 5]
    assert [(item["seq"], item["reason"]) for item in body["rejected"]] == [
        (2, "bad_version"),
        (4, "unknown_type"),
        (7, "subject_mismatch"),
        (8, "bad_header"),
        (9, "bad_header"),
    ]

    published = {headers["Nats-Msg-Id"]: (subject, json.loads(payload)) for subject, payload, headers in js.published}
    assert set(published) == {f"{IID}:1", f"{IID}:3", f"{IID}:5", f"{IID}:6"}
    assert published[f"{IID}:1"][0] == f"vyana.v1.data.{IID}.hr"
    assert published[f"{IID}:1"][1]["seq"] == 1


def test_duplicate_puback_counts_as_stored():
    app, js = make_app(duplicate_ids={f"{IID}:2"})
    before = ENVELOPES.labels("duplicate")._value.get()
    with TestClient(app) as client:
        r = client.post(
            "/v1/batch",
            json={"iid": IID, "envelopes": [envelope(seq=1), envelope(seq=2)]},
            headers=AUTH,
        )
    assert r.status_code == 200
    assert r.json() == {"stored": [1, 2], "rejected": [], "retry": []}
    assert ENVELOPES.labels("duplicate")._value.get() == before + 1
    assert len(js.published) == 2


def test_503_when_not_ready():
    # NATS disconnected.
    app, js = make_app(connected=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 503
        assert client.post("/v1/register", json=registration(), headers=AUTH).status_code == 503
        r = client.post("/v1/batch", json={"iid": IID, "envelopes": [envelope()]}, headers=AUTH)
        assert r.status_code == 503
    assert js.published == []

    # Connected, but the sealed stream does not exist.
    app, js = make_app(stream_exists=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 503
        assert client.post("/v1/register", json=registration(), headers=AUTH).status_code == 503
        r = client.post("/v1/batch", json={"iid": IID, "envelopes": [envelope()]}, headers=AUTH)
        assert r.status_code == 503
    assert js.published == []
