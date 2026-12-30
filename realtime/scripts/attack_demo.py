#!/usr/bin/env python3
"""Security demo: verify that the server rejects malicious or broken input.

Connects as a phone over MQTT (paho-mqtt 2.x, TLS) and observes the decrypted
NATS channels (`vyana.internal.rejected` and `vyana.internal.readings.>`) to
check each scenario. Prints a PASS/FAIL table and exits 1 if any scenario fails.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import paho.mqtt.client as mqtt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey  # noqa: E402

from vyana_rt import common  # noqa: E402
from vyana_rt.crypto import (  # noqa: E402
    b64,
    load_org_public,
    new_dek,
    seal_message,
    wrap_dek,
)


class Phone:
    def __init__(self, host: str, port: int, ca: str, username: str, password: str):
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        self.client.username_pw_set(username, password)
        self.client.tls_set(ca_certs=ca)
        self.connected = False
        self.client.on_connect = self._on_connect
        self.host, self.port = host, port

    def _on_connect(self, client, userdata, flags, reason, properties):
        self.connected = not reason.is_failure

    async def connect(self, timeout: float = 10) -> None:
        await asyncio.to_thread(self.client.connect, self.host, self.port, 30)
        self.client.loop_start()
        deadline = time.monotonic() + timeout
        while not self.connected and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if not self.connected:
            raise RuntimeError("MQTT connect failed")

    async def publish(self, topic: str, payload: dict) -> None:
        data = json.dumps(payload, separators=(",", ":"))
        info = self.client.publish(topic, data, qos=1)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"MQTT publish rc={info.rc}")
        await asyncio.to_thread(info.wait_for_publish, 10)

    def close(self) -> None:
        try:
            self.client.disconnect()
        finally:
            self.client.loop_stop()


class Observer:
    def __init__(self):
        self.readings: list[tuple[str, dict]] = []
        self.rejections: list[dict] = []
        self.nc = None

    async def start(self) -> None:
        self.nc = await common.connect("attack-demo")

        async def on_rejected(msg):
            try:
                self.rejections.append(json.loads(msg.data))
            except ValueError:
                pass

        async def on_reading(msg):
            try:
                self.readings.append((msg.subject, json.loads(msg.data)))
            except ValueError:
                pass

        await self.nc.subscribe(common.SUBJ_REJECTED, cb=on_rejected)
        await self.nc.subscribe(f"{common.SUBJ_READINGS}.>", cb=on_reading)

    async def wait_rejection(self, predicate, timeout: float = 10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for r in self.rejections:
                if predicate(r):
                    return r
            await asyncio.sleep(0.05)
        return None

    async def wait_reading(self, predicate, timeout: float = 10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for item in self.readings:
                if predicate(*item):
                    return item
            await asyncio.sleep(0.05)
        return None

    async def close(self) -> None:
        if self.nc:
            await self.nc.drain()


def now_ms() -> int:
    return int(time.time() * 1000)


async def register(phone: Phone, iid: str, dek: bytes, org_public, kv: int = 1) -> None:
    reg = wrap_dek(dek, org_public, iid, kv, "dev-1", ["core"])
    await phone.publish(f"vyana/v1/register/{iid}", reg)


async def query_questdb(sql: str) -> list:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(f"{common.QUESTDB_HTTP}/exec", params={"query": sql})
        r.raise_for_status()
        body = r.json()
    return body.get("dataset", [])


async def run(args: argparse.Namespace) -> int:
    org_public = load_org_public()
    phone = Phone(args.mqtt_host, args.mqtt_port, args.ca, args.username, args.password)
    obs = Observer()
    await obs.start()
    await phone.connect()

    results: list[tuple[str, str, str, bool]] = []

    def add(name: str, expected: str, observed: str, ok: bool) -> None:
        results.append((name, expected, observed, ok))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {observed}", flush=True)

    try:
        # ---- 1. Legit baseline
        iid1, dek1 = str(uuid.uuid4()), new_dek()
        await register(phone, iid1, dek1, org_public)
        await asyncio.sleep(0.7)
        ts1 = now_ms() - 1000
        env1 = seal_message(dek1, iid1, 1, 1, "hr", [{"t": ts1, "bpm": 72}], ts_ms=now_ms())
        await phone.publish(f"vyana/v1/data/{iid1}/hr", env1)
        got = await obs.wait_reading(
            lambda subj, p: p.get("iid") == iid1 and p.get("seq") == 1 and p.get("type") == "hr"
            and subj == f"{common.SUBJ_READINGS}.hr",
            timeout=10,
        )
        add("1 legitimate baseline", "reading on vyana.internal.readings.hr",
            f"received iid={iid1[:8]} seq=1" if got else "no reading",
            got is not None)

        # ---- 2. Tampered ciphertext
        iid2, dek2 = str(uuid.uuid4()), new_dek()
        await register(phone, iid2, dek2, org_public)
        await asyncio.sleep(0.7)
        env2 = seal_message(dek2, iid2, 1, 1, "hr", [{"t": now_ms() - 1000, "bpm": 72}], ts_ms=now_ms())
        ct = bytearray(base64.b64decode(env2["ct"]))
        ct[0] ^= 1
        env2["ct"] = base64.b64encode(bytes(ct)).decode()
        await phone.publish(f"vyana/v1/data/{iid2}/hr", env2)
        rej = await obs.wait_rejection(
            lambda r: r.get("reason") == "bad_tag" and (r.get("iid") == iid2 or r.get("subject", "").endswith(iid2)),
            timeout=10,
        )
        add("2 tampered ciphertext", "reject bad_tag",
            f"reason={rej.get('reason')}" if rej else "no matching rejection", rej is not None)

        # ---- 3. Edited header (seq changed after sealing)
        iid3, dek3 = str(uuid.uuid4()), new_dek()
        await register(phone, iid3, dek3, org_public)
        await asyncio.sleep(0.7)
        env3 = seal_message(dek3, iid3, 1, 1, "hr", [{"t": now_ms() - 1000, "bpm": 72}], ts_ms=now_ms())
        env3["seq"] = 2
        await phone.publish(f"vyana/v1/data/{iid3}/hr", env3)
        rej = await obs.wait_rejection(
            lambda r: r.get("reason") == "bad_tag" and (r.get("iid") == iid3 or r.get("subject", "").endswith(iid3)),
            timeout=10,
        )
        add("3 edited header seq", "reject bad_tag",
            f"reason={rej.get('reason')}" if rej else "no matching rejection", rej is not None)

        # ---- 4. Relabel scenario-1 container under another registered device's topic, iid changed
        iid4, dek4 = str(uuid.uuid4()), new_dek()
        await register(phone, iid4, dek4, org_public)
        await asyncio.sleep(0.7)
        relabel = dict(env1)
        relabel["iid"] = iid4
        await phone.publish(f"vyana/v1/data/{iid4}/hr", relabel)
        rej = await obs.wait_rejection(
            lambda r: r.get("reason") in ("subject_mismatch", "bad_tag")
            and (r.get("iid") == iid4 or r.get("subject", "").endswith(iid4)),
            timeout=10,
        )
        add("4 relabel to another user", "reject subject_mismatch or bad_tag",
            f"reason={rej.get('reason')}" if rej else "no matching rejection", rej is not None)

        # ---- 5. Replay scenario-1 container; must not appear again
        before = len([1 for subj, p in obs.readings
                      if p.get("iid") == iid1 and p.get("seq") == 1 and subj.endswith(".hr")])
        await phone.publish(f"vyana/v1/data/{iid1}/hr", env1)
        await asyncio.sleep(3.0)
        after = len([1 for subj, p in obs.readings
                     if p.get("iid") == iid1 and p.get("seq") == 1 and subj.endswith(".hr")])
        add("5 replay", "no new reading within 3s",
            f"readings before={before} after={after}", after == before)

        # ---- 6. Key overwrite attempt: same (iid1, kv=1) with a different DEK
        other_dek = new_dek()
        await register(phone, iid1, other_dek, org_public)
        rej = await obs.wait_rejection(
            lambda r: r.get("reason") == "key_conflict"
            and r.get("subject") == f"vyana.v1.register.{iid1}",
            timeout=10,
        )
        add("6 key overwrite attempt", "reject key_conflict",
            f"reason={rej.get('reason')}" if rej else "no matching rejection", rej is not None)

        # ---- 7. Wrong org key
        iid7, dek7 = str(uuid.uuid4()), new_dek()
        random_pub = X25519PrivateKey.generate().public_key()
        await register(phone, iid7, dek7, random_pub)
        rej = await obs.wait_rejection(
            lambda r: r.get("reason") == "unwrap_failed"
            and r.get("subject") == f"vyana.v1.register.{iid7}",
            timeout=10,
        )
        add("7 wrong org key", "reject unwrap_failed",
            f"reason={rej.get('reason')}" if rej else "no matching rejection", rej is not None)

        # ---- 8. Unknown device: never decrypted; held for retry (its registration may be late),
        #         finally rejected unknown_key after ~25 min of backoff (worker.UNKNOWN_KEY_RETRIES).
        if args.skip_slow:
            add("8 unknown device", "held for retry, never decrypted", "skipped (--skip-slow)", True)
        else:
            def retries() -> float:
                text = httpx.get("http://localhost:9101/metrics", timeout=5).text
                return sum(float(line.split()[-1]) for line in text.splitlines()
                           if line.startswith('vyana_messages_total{result="retry"}'))
            before = retries()
            iid8, dek8 = str(uuid.uuid4()), new_dek()
            env8 = seal_message(dek8, iid8, 1, 1, "hr", [{"t": now_ms() - 1000, "bpm": 72}], ts_ms=now_ms())
            await phone.publish(f"vyana/v1/data/{iid8}/hr", env8)
            got = await obs.wait_reading(lambda subject, r: r.get("iid") == iid8, timeout=20)
            held = retries() - before
            add("8 unknown device", "held for retry, never decrypted",
                f"decrypted={got is not None}, retries={held:.0f}", got is None and held >= 1)

        # ---- 9. Out-of-range reading: hr 400 accepted, but must not be stored
        iid9, dek9 = str(uuid.uuid4()), new_dek()
        await register(phone, iid9, dek9, org_public)
        await asyncio.sleep(0.7)
        env9 = seal_message(dek9, iid9, 1, 1, "hr", [{"t": now_ms() - 1000, "bpm": 400}], ts_ms=now_ms())
        await phone.publish(f"vyana/v1/data/{iid9}/hr", env9)
        live = await obs.wait_reading(
            lambda subj, p: p.get("iid") == iid9 and p.get("seq") == 1 and p.get("type") == "hr",
            timeout=10,
        )
        live_has_400 = False
        if live is not None:
            payload_readings = live[1].get("readings") or []
            live_has_400 = any(
                isinstance(r, dict) and r.get("bpm") == 400 for r in payload_readings
            )
        rows = await query_questdb("select count() from vitals where metric = 'hr' and value > 220")
        count = int(rows[0][0]) if rows and rows[0] else -1
        ok9 = live is not None and not live_has_400 and count == 0
        observed9 = (
            f"live={'received' if live is not None else 'missing'}, "
            f"live_has_400={live_has_400}, questdb_count={count}"
        )
        add(
            "9 out-of-range readings",
            "accepted, no 400 on live channel, QuestDB count(value > 220) == 0",
            observed9,
            ok9,
        )

        # ---- 10. Forgotten device: delete key, then data and re-registration are rejected
        iid10, dek10 = str(uuid.uuid4()), new_dek()
        await register(phone, iid10, dek10, org_public)
        await asyncio.sleep(0.7)
        env10 = seal_message(dek10, iid10, 1, 1, "hr", [{"t": now_ms() - 1000, "bpm": 72}], ts_ms=now_ms())
        await phone.publish(f"vyana/v1/data/{iid10}/hr", env10)
        baseline10 = await obs.wait_reading(
            lambda subj, p: p.get("iid") == iid10 and p.get("seq") == 1 and p.get("type") == "hr",
            timeout=10,
        )
        delete_resp = None
        try:
            reply = await obs.nc.request(
                common.SUBJ_KEYS_DELETE,
                json.dumps({"iid": iid10}).encode(),
                timeout=10,
            )
            delete_resp = json.loads(reply.data)
        except Exception as e:  # noqa: BLE001
            delete_resp = {"ok": False, "error": str(e)}
        # (a) new valid container with a new seq must be rejected as revoked
        env10b = seal_message(dek10, iid10, 1, 2, "hr", [{"t": now_ms() - 1000, "bpm": 75}], ts_ms=now_ms())
        await phone.publish(f"vyana/v1/data/{iid10}/hr", env10b)
        rej_data = await obs.wait_rejection(
            lambda r: r.get("reason") == "revoked"
            and r.get("subject") == f"vyana.v1.data.{iid10}.hr",
            timeout=10,
        )
        # (b) re-publishing its registration must be rejected as revoked by the key service
        await register(phone, iid10, dek10, org_public)
        rej_reg = await obs.wait_rejection(
            lambda r: r.get("reason") == "revoked"
            and r.get("subject") == f"vyana.v1.register.{iid10}",
            timeout=10,
        )
        ok10 = (
            baseline10 is not None
            and delete_resp is not None
            and bool(delete_resp.get("ok"))
            and rej_data is not None
            and rej_reg is not None
        )
        observed10 = (
            f"baseline={'yes' if baseline10 is not None else 'no'}, "
            f"delete={'ok' if delete_resp and delete_resp.get('ok') else 'failed'}, "
            f"data={'revoked' if rej_data is not None else 'no rejection'}, "
            f"registration={'revoked' if rej_reg is not None else 'no rejection'}"
        )
        add(
            "10 forgotten device",
            "baseline arrives, delete ok, data and re-registration rejected revoked",
            observed10,
            ok10,
        )
    finally:
        phone.close()
        await obs.close()

    print()
    width = max([len(r[0]) for r in results] + [len("Scenario")])
    print(f"{'Scenario':<{width}}  {'Expected':<45}  {'Observed':<40}  Result")
    print(f"{'-' * width}  {'-' * 45}  {'-' * 40}  {'-' * 6}")
    for name, expected, observed, ok in results:
        print(f"{name:<{width}}  {expected:<45}  {observed:<40}  {'PASS' if ok else 'FAIL'}")

    failures = [r for r in results if not r[3]]
    if failures:
        findings = Path(__file__).resolve().parent.parent / "tasks" / "opencode-findings.md"
        try:
            with findings.open("a") as f:
                f.write("\n## attack_demo failures\n")
                for name, expected, observed, _ in failures:
                    f.write(f"- {name}: expected {expected}, observed {observed}\n")
        except OSError:
            pass
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Vyana security demo: verify bad input is rejected.")
    parser.add_argument("--skip-slow", action="store_true",
                        help="skip scenario 8 (unknown device, ~20 s)")
    parser.add_argument("--mqtt-host", default=os.getenv("VYANA_MQTT_HOST", "localhost"))
    parser.add_argument("--mqtt-port", type=int, default=int(os.getenv("VYANA_MQTT_PORT", "8883")))
    parser.add_argument("--ca", default=os.getenv("VYANA_MQTT_CA", "certs/ca.pem"))
    parser.add_argument("--username", default=os.getenv("VYANA_MQTT_USER", "phone"))
    parser.add_argument("--password", default=os.getenv("VYANA_MQTT_PASSWORD", "phone-dev"))
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
