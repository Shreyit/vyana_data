"""Key service: the only process that holds the org private key.

- Consumes phone registrations from VYANA_SEALED, unwraps each device key (DEK) and keeps it
  in memory. Only the still-wrapped registration is persisted (VYANA_KEYS bucket).
- Answers `vyana.internal.keys.get` for the decrypt worker.
- Answers `vyana.internal.keys.delete` to crypto-shred a user: drops their keys and purges
  their sealed messages from the stream.

First registration for an (iid, kv) wins. A different key for the same (iid, kv) is rejected,
so nobody can overwrite another user's key; rotation uses a new key version.
"""

from __future__ import annotations

import asyncio
import binascii
import json
import os
import signal
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from nats.errors import TimeoutError as NatsTimeout
from nats.js.api import ConsumerConfig
from nats.js.errors import KeyNotFoundError, NoKeysError
from prometheus_client import Counter, Gauge
from questdb import Sender

from . import common
from .crypto import b64, load_org_private, unwrap_dek

log = common.setup_logging("keyservice")

REGISTERED = Counter("vyana_keys_registered_total", "Device keys registered")
REJECTED = Counter("vyana_keys_rejected_total", "Registrations rejected", ["reason"])
KNOWN = Gauge("vyana_keys_known", "Device keys currently held")


async def bucket_keys(kv) -> list[str]:
    try:
        return await kv.keys()
    except NoKeysError:
        return []


class KeyService:
    def __init__(self, nc, js, kv, revoked_kv, org_priv):
        self.nc, self.js, self.kv, self.revoked_kv, self.org_priv = nc, js, kv, revoked_kv, org_priv
        self.deks: dict[tuple[str, int], bytes] = {}
        self.revoked: set[str] = set()
        self.unrecorded: list[dict] = []   # device rows QuestDB has not accepted yet

    async def load(self) -> None:
        self.revoked = set(await bucket_keys(self.revoked_kv))
        regs = [json.loads((await self.kv.get(key)).value) for key in await bucket_keys(self.kv)]
        for reg in regs:
            self.deks[(reg["iid"], reg["kv"])] = unwrap_dek(reg, self.org_priv)
        KNOWN.set(len(self.deks))
        self.record_devices(regs)  # idempotent (DEDUP on ts, iid); fills gaps if QuestDB was down
        log.info("loaded %d device keys", len(self.deks))

    def check(self, subject: str, reg) -> str | None:
        """Return a rejection reason, or None if the registration is acceptable."""
        iid = subject.rsplit(".", 1)[-1]
        if not isinstance(reg, dict):
            return "bad_json"
        if iid in self.revoked:
            return "revoked"
        if reg.get("v") != 1:
            return "bad_version"
        if reg.get("iid") != iid or not common.IID_RE.match(iid):
            return "bad_iid"
        if type(reg.get("kv")) is not int or not 1 <= reg["kv"] <= 1_000_000:
            return "bad_kv"
        if not all(isinstance(reg.get(k), str) for k in ("epk", "n", "ct")):
            return "bad_fields"
        consent = reg.get("consent", ["core"])
        if (not isinstance(consent, list) or not all(isinstance(c, str) for c in consent)
                or "core" not in consent or not set(consent) <= common.CONSENT_VALUES):
            return "bad_consent"
        return None

    async def register(self, subject: str, reg: dict) -> str | None:
        if reason := self.check(subject, reg):
            return reason
        try:
            dek = unwrap_dek(reg, self.org_priv)
        except (InvalidTag, ValueError, KeyError, binascii.Error):
            return "unwrap_failed"
        if len(dek) != 32:
            return "unwrap_failed"
        key = (reg["iid"], reg["kv"])
        if key in self.deks:
            return None if self.deks[key] == dek else "key_conflict"
        reg = {**reg, "registered_at": int(datetime.now(timezone.utc).timestamp() * 1000)}
        await self.kv.put(f"{reg['iid']}.{reg['kv']}", json.dumps(reg).encode())
        self.deks[key] = dek
        REGISTERED.inc()
        KNOWN.set(len(self.deks))
        self.record_devices([reg])
        log.info("registered %s kv=%s consent=%s", reg["iid"], reg["kv"], reg.get("consent", ["core"]))
        return None

    def record_devices(self, regs: list[dict]) -> None:
        """Consent is needed downstream (e.g. AI access), so it goes to QuestDB `devices`.
        Rows QuestDB refuses are kept and retried every minute (and rewritten at every start)."""
        regs = self.unrecorded + regs
        self.unrecorded = []
        if not regs:
            return
        try:
            with Sender.from_conf(f"http::addr={common.QUESTDB_HTTP.split('://')[-1]};") as s:
                for reg in regs:
                    at = reg.get("registered_at", 0)
                    s.row("devices", symbols={"iid": reg["iid"]},
                          columns={"kv": reg["kv"], "consent": ",".join(reg.get("consent", ["core"]))},
                          at=datetime.fromtimestamp(at / 1000, tz=timezone.utc))
        except Exception as e:  # noqa: BLE001
            self.unrecorded = regs
            log.warning("could not record %d device(s) in QuestDB yet (will retry): %s", len(regs), e)

    async def forget(self, iid: str) -> int:
        """Crypto-shred. Safe to repeat: the revocation is written first, then every key version
        found in the bucket (not just in memory) is purged, then the install's sealed messages."""
        await self.revoked_kv.put(iid, str(int(datetime.now(timezone.utc).timestamp())).encode())
        self.revoked.add(iid)
        await self.nc.publish(common.SUBJ_FORGET, json.dumps({"iid": iid}).encode())  # workers drop caches
        versions = {k for k in await bucket_keys(self.kv) if k.startswith(f"{iid}.")}
        versions |= {f"{a}.{b}" for a, b in self.deks if a == iid}
        for key in versions:
            try:
                await self.kv.purge(key)
            except KeyNotFoundError:
                pass
        for k in [k for k in self.deks if k[0] == iid]:
            del self.deks[k]
        if any(k.startswith(f"{iid}.") for k in await bucket_keys(self.kv)):
            raise RuntimeError(f"key versions for {iid} still present after purge")
        for subject in (f"vyana.v1.register.{iid}", f"vyana.v1.data.{iid}.>"):
            await self.js.purge_stream(common.STREAM, subject=subject)
        KNOWN.set(len(self.deks))
        log.info("forgot %s (%d key versions)", iid, len(versions))
        return len(versions)


async def run() -> None:
    nc = await common.connect("keyservice")
    js = nc.jetstream()
    await common.ensure_stream_and_bucket(js)
    svc = KeyService(nc, js, await js.key_value(common.KEYS_BUCKET), await js.key_value(common.REVOKED_BUCKET),
                     load_org_private())
    await svc.load()

    async def on_get(msg):
        try:
            req = json.loads(msg.data)
            dek = svc.deks.get((req["iid"], int(req["kv"])))
            if req["iid"] in svc.revoked:
                resp = {"ok": False, "error": "revoked"}
            else:
                resp = {"ok": True, "dek": b64(dek)} if dek else {"ok": False, "error": "unknown_key"}
        except (ValueError, KeyError, TypeError):
            resp = {"ok": False, "error": "bad_request"}
        await msg.respond(json.dumps(resp).encode())

    async def on_delete(msg):
        try:
            iid = json.loads(msg.data)["iid"]
            if not common.IID_RE.match(iid):
                raise ValueError
            resp = {"ok": True, "deleted": await svc.forget(iid)}
        except (ValueError, KeyError, TypeError):
            resp = {"ok": False, "error": "bad_request"}
        except Exception as e:  # noqa: BLE001 - caller must see the failure and retry
            log.error("forget failed: %s", e)
            resp = {"ok": False, "error": f"failed: {e}"}
        await msg.respond(json.dumps(resp).encode())

    await nc.subscribe(common.SUBJ_KEYS_GET, cb=on_get)
    await nc.subscribe(common.SUBJ_KEYS_DELETE, cb=on_delete)

    sub = await js.pull_subscribe("vyana.v1.register.>", durable="keyservice", stream=common.STREAM,
                                  config=ConsumerConfig(ack_wait=30, max_deliver=5))
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("key service ready")
    last_retry = asyncio.get_running_loop().time()

    while not stop.is_set():
        if svc.unrecorded and asyncio.get_running_loop().time() - last_retry > 60:
            last_retry = asyncio.get_running_loop().time()
            svc.record_devices([])
        try:
            msgs = await sub.fetch(50, timeout=1)
        except NatsTimeout:
            continue
        for msg in msgs:
            try:
                reason = await svc.register(msg.subject, json.loads(msg.data))
            except ValueError:
                reason = "bad_json"
            except Exception as e:  # noqa: BLE001 - one bad registration must not stop the service
                log.warning("malformed registration on %s: %r", msg.subject, e)
                reason = "malformed"
            if reason:
                REJECTED.labels(reason).inc()
                log.warning("rejected registration on %s: %s", msg.subject, reason)
                await nc.publish(common.SUBJ_REJECTED,
                                 json.dumps({"subject": msg.subject, "reason": reason}).encode())
            await msg.ack()
    await common.close(nc)


def main() -> None:
    common.start_metrics("VYANA_KEYSERVICE_METRICS_PORT", 9102, "key service")
    asyncio.run(run())


if __name__ == "__main__":
    main()
