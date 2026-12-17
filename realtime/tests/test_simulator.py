import json
from types import SimpleNamespace
from unittest.mock import Mock

import paho.mqtt.client as mqtt
import pytest
from cryptography.exceptions import InvalidTag

from vyana_rt import crypto
from vyana_rt.simulator import DAY, Outbox, Physiology, Publisher, arguments, devices, history_batches


@pytest.fixture
def device_pool(tmp_path, monkeypatch):
    private = crypto.X25519PrivateKey.generate()
    monkeypatch.setattr(crypto, "load_org_public", private.public_key)
    outbox = Outbox(tmp_path)
    [(device, physiology)] = devices(tmp_path, 1, outbox)
    yield outbox, device, physiology, private
    outbox.close()


def test_generator_ranges_and_cadence():
    day = 20_000 * DAY
    physiology = Physiology("b99f8cbb-a7e1-437a-97ad-03decb1a5cb3")
    points = {}
    sleep = []
    sessions = []
    ranges = {"hr": ("bpm", 30, 220), "hrv": ("rmssd_ms", 5, 250),
              "spo2": ("pct", 80, 100), "resp": ("brpm", 6, 40)}
    for tick in range(day + 10, day + 3 * DAY + 1, 10):
        for kind, readings in physiology.tick(tick):
            assert 1 <= len(readings) <= 500
            points.setdefault(kind, []).extend(readings)
            if kind in ranges:
                field, low, high = ranges[kind]
                assert all(low <= row[field] <= high for row in readings)
            elif kind == "steps":
                assert all(0 <= row["count"] <= row["dur_s"] * 5 and row["dur_s"] == 60 for row in readings)
            elif kind == "sleep":
                assert {row["stage"] for row in readings} == {"light", "deep", "rem", "awake"}
                assert all(a["end"] == b["t"] for a, b in zip(readings, readings[1:]))
                assert readings[-1]["end"] == tick * 1000
                sleep.append(readings)
            else:
                row = readings[0]
                assert row["kind"] in {"meditation", "breathwork", "yoga"}
                assert row["t"] < row["end"] == tick * 1000
                sessions += readings

    assert len(sleep) == 3 and sessions
    for kind, cadence in {"hr": 5, "hrv": 300, "spo2": 60, "resp": 60, "steps": 60}.items():
        assert len(points[kind]) == 3 * DAY // cadence
        assert all(b["t"] - a["t"] == cadence * 1000
                   for a, b in zip(points[kind], points[kind][1:]))

    batches = list(history_batches(physiology, day, day + 3600))
    assert sum(len(readings) for kind, readings in batches if kind == "hr") == 720
    assert all(len(readings) <= 500 for _, readings in batches)


def test_sealed_containers_and_next_sequence(device_pool):
    outbox, device, _, private = device_pool
    [(reg_id, kind, topic, payload)] = outbox.ready(10)
    assert kind == "register" and topic == f"vyana/v1/register/{device['iid']}"
    reg = json.loads(payload)
    dek = crypto.unwrap_dek(reg, private)
    assert dek == crypto.unb64(device["dek"])
    assert reg["consent"] == device["consent"]

    readings = [{"t": 1_760_000_000_000, "bpm": 68}]
    outbox.enqueue(device, [("hr", readings), ("hr", readings)], arguments([]))
    assert len(outbox.ready(10)) == 1
    outbox.ack(reg_id)
    for expected, (_, _, topic, payload) in enumerate(outbox.ready(10), start=1):
        message = json.loads(payload)
        assert topic == f"vyana/v1/data/{device['iid']}/hr"
        assert message["seq"] == expected
        assert crypto.open_message(message, dek) == readings

    # SQLite carries the committed next sequence even if the device JSON is stale.
    path = outbox.directory / f"{device['iid']}.json"
    record = json.loads(path.read_text())
    assert record["next_seq"] == 3
    path.write_text(json.dumps({**record, "next_seq": 1}))
    [(reloaded, _)] = devices(outbox.directory, 1, outbox)
    assert reloaded["iid"] == device["iid"]
    assert reloaded["next_seq"] == 3
    assert outbox.counts() == {"hr": 2}


def test_outbox_persists_until_mocked_puback(device_pool):
    original, device, _, _ = device_pool
    original.enqueue(device, [("hr", [{"t": 0, "bpm": 70}])], arguments(["--dup-rate", "1"]))
    resumed = Outbox(original.directory)
    try:
        client = Mock()
        client.publish.side_effect = [SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS, mid=mid) for mid in (1, 2, 3)]
        publisher = Publisher(client, resumed, rate=250)
        publisher.flush()
        client.publish.assert_not_called()

        success = SimpleNamespace(is_failure=False)
        client.on_connect(client, None, None, success, None)
        publisher.flush()
        client.publish.assert_called_once()
        assert resumed.counts() == {"register": 1, "hr": 2}
        assert client.publish.call_args.kwargs == {"qos": 1}

        client.on_disconnect(client, None, None, success, None)
        publisher.flush()
        assert client.publish.call_count == 1
        assert resumed.counts() == {"register": 1, "hr": 2}
        client.on_connect(client, None, None, success, None)
        client.on_publish(client, None, 1, success, None)
        publisher.flush()
        assert resumed.counts() == {"hr": 2}

        first = client.publish.call_args
        client.on_publish(client, None, 2, success, None)
        publisher.flush()
        assert resumed.counts() == {"hr": 1}
        assert client.publish.call_args == first
        client.on_publish(client, None, 3, success, None)
        publisher.flush()
        assert resumed.counts() == {}
    finally:
        resumed.close()


def test_tamper_and_delay(device_pool, monkeypatch):
    outbox, device, _, _ = device_pool
    outbox.ack(outbox.ready(1)[0][0])
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr("vyana_rt.simulator.time.time", lambda: clock.now)
    outbox.enqueue(device, [("hr", [{"t": 0, "bpm": 70}])],
                  arguments(["--tamper-rate", "1", "--reorder-rate", "1"]))
    assert outbox.ready(1) == []
    clock.now += 5
    [(_, _, _, payload)] = outbox.ready(1)
    with pytest.raises(InvalidTag):
        crypto.open_message(json.loads(payload), crypto.unb64(device["dek"]))
