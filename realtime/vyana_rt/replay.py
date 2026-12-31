"""Replay a real PRANA ring history through the exact path the app will use (`vyana-replay`).

    ring history JSON (app's RingHistory / vyana_app test fixture)
    → ring_adapter.convert → watermark filter → ≤500 readings per container → seal (sealed mode only)
    → HTTPS POST /v1/batch (≤200 containers) → keep only what the server confirms → advance watermark

The phone's state (install ID, device key, next seq, watermark) lives in .replay/<name>.json, standing
in for flutter_secure_storage plus the Drift outbox tables.

    uv run vyana-replay FILE --pair 'vyana://pair?u=...'   # plain mode, as a paired phone. Repeat for a re-sync:
                                                           # only new readings + the 2-day window are sent
    uv run vyana-replay FILE                  # sealed mode, against a dev server
    uv run vyana-replay FILE --shift-to-now   # move the capture so it ends now (for live dashboards)
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from . import ring_adapter as ra
from .crypto import b64, load_org_public, new_dek, plain_message, seal_message, unb64, wrap_dek

STATE_DIR = Path(".replay")
BATCH = 200


def load_state(name: str) -> dict:
    path = STATE_DIR / f"{name}.json"
    if path.exists():
        return json.loads(path.read_text())
    return {"iid": str(uuid.uuid4()), "kv": 1, "dek": b64(new_dek()), "next_seq": 1, "registered": False,
            "watermark": {}, "consent": ["core", "ai_local"]}


def save_state(name: str, state: dict) -> None:
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    path = STATE_DIR / f"{name}.json"
    path.write_text(json.dumps(state, indent=2))
    os.chmod(path, 0o600)


def parse_pairing_uri(uri: str) -> tuple[str, str, str]:
    """(url, token, certificate fingerprint) from the setup QR code. An empty fingerprint means the
    certificate is checked the normal way (a server with a domain)."""
    parts = urlsplit(uri)
    q = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    url, token, fp = q.get("u", ""), q.get("t", ""), q.get("fp", "").lower()
    if (parts.scheme, parts.netloc) != ("vyana", "pair") or urlsplit(url).scheme != "https" or not token:
        raise SystemExit("not a Vyana pairing code")
    if fp and not re.fullmatch(r"[0-9a-f]{64}", fp):
        raise SystemExit("bad certificate fingerprint in the pairing code")
    return url, token, fp


def pinned_context(url: str, fp: str) -> ssl.SSLContext:
    """Trust exactly one certificate: fetch what the server presents, compare its SHA-256 with the
    pairing code (nothing has been sent yet), then allow only that certificate from here on."""
    host, port = urlsplit(url).hostname, urlsplit(url).port or 443
    probe = ssl.create_default_context()
    probe.check_hostname, probe.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=10) as raw, probe.wrap_socket(raw, server_hostname=host) as tls:
        der = tls.getpeercert(binary_form=True)
    if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), fp):
        raise SystemExit("the server's certificate does not match the pairing code; nothing was sent")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False   # the pin identifies the server, whatever its address is today
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    return context


def shift_history(history: dict, offset_s: int) -> dict:
    """Move every timestamp by offset_s seconds (recursively for sleep detail)."""
    def move(obj):
        if isinstance(obj, list):
            return [move(x) for x in obj]
        if isinstance(obj, dict):
            return {k: (v + offset_s if k in ("startTimeStamp", "endTimeStamp") and isinstance(v, int) else move(v))
                    for k, v in obj.items()}
        return obj
    return move(history)


def newest_ts(history: dict) -> int:
    best = 0
    for items in history.values():
        for r in items if isinstance(items, list) else []:
            best = max(best, r.get("endTimeStamp") or 0, r.get("startTimeStamp") or 0)
    return best


def run(args, history: dict | None = None) -> dict:
    """One sync. `history` is what the ring returned; without it, read args.history from disk."""
    if history is None:
        history = json.loads(Path(args.history).read_text())
    if getattr(args, "shift_to_now", False):
        history = shift_history(history, int(time.time()) - 300 - newest_ts(history))
    state = load_state(args.name)
    dek = unb64(state["dek"])   # plain mode uses it only to hash the ring's MAC
    url, token, plain = args.url, args.token, args.plain or bool(args.pair)
    if args.pair:
        url, token, fp = parse_pairing_uri(args.pair)
        verify = pinned_context(url, fp) if fp else True
    else:
        verify = args.ca
    client = httpx.Client(base_url=url, verify=verify, timeout=30, headers={"Authorization": f"Bearer {token}"})
    report = {"iid": state["iid"], "registered_now": False}

    if not plain and not state["registered"]:
        reg = wrap_dek(dek, load_org_public(), state["iid"], state["kv"], "dev-1", state["consent"])
        r = client.post("/v1/register", json=reg)
        r.raise_for_status()
        state["registered"] = report["registered_now"] = True
        save_state(args.name, state)

    readings, skipped = ra.convert(history)
    watermark = ra.Watermark(state["watermark"])
    fresh = watermark.filter(readings)
    now_ms = int(time.time() * 1000)
    fresh["ring"] = [{"t": now_ms, "ring_id": ra.ring_id(args.mac, dek), "device_type": "ring",
                      "firmware": args.firmware, "battery": args.battery, "platform": args.platform,
                      "app_version": "replay", "sdk_version": "0.2.7", "tz": args.tz,
                      "tz_offset_min": args.tz_offset_min}]

    def pack(seq: int, rtype: str, items: list) -> dict:
        if plain:
            return plain_message(state["iid"], seq, rtype, items)
        return seal_message(dek, state["iid"], state["kv"], seq, rtype, items)

    # Outbox: pack every container now, with seq allocated and persisted before sending.
    outbox = []
    for rtype, items in ra.containers(fresh):
        outbox.append((rtype, items, pack(state["next_seq"], rtype, items)))
        state["next_seq"] += 1
    save_state(args.name, state)

    stored = rejected = retried = 0
    pending = outbox
    for attempt in range(3):
        retry_next = []
        for i in range(0, len(pending), BATCH):
            chunk = pending[i:i + BATCH]
            resp = client.post("/v1/batch", json={"iid": state["iid"], "envelopes": [e for _, _, e in chunk]})
            resp.raise_for_status()
            body = resp.json()
            ok, retry = set(body["stored"]), set(body["retry"])
            for rtype, items, env in chunk:
                if env["seq"] in ok:
                    stored += 1
                    if rtype != "ring":
                        watermark.confirm(rtype, items)
                elif env["seq"] in retry:
                    retry_next.append((rtype, items, env))
            rejected += len(body["rejected"])
        pending = retry_next
        retried += len(pending)
        if not pending:
            break
        time.sleep(2 ** attempt)
    state["watermark"] = watermark.last
    save_state(args.name, state)
    report.update({
        "readings_in_ring_buffer": sum(len(v) for v in readings.values()),
        "readings_sent": sum(len(v) for k, v in fresh.items()),
        "sent_by_type": {k: len(v) for k, v in sorted(fresh.items())},
        "skipped_on_phone": skipped, "containers": len(outbox), "stored": stored,
        "rejected_by_ingest": rejected, "still_pending": len(pending), "retried": retried,
    })
    return report


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="Replay a real ring history through HTTPS ingest, like the app will.")
    p.add_argument("history", help="ring history JSON (vyana_app/test/fixtures_real_history.json format)")
    p.add_argument("--name", default="ring1", help="simulated install (state kept in .replay/<name>.json)")
    p.add_argument("--pair", metavar="URI", help="pairing code from `setup pair`: sets the server, token and "
                                                 "certificate pin, and uploads in plain mode")
    p.add_argument("--plain", action="store_true", help="plain mode with --url, --ca and --token")
    p.add_argument("--url", default=os.getenv("VYANA_INGEST_URL", "https://localhost:8443"))
    p.add_argument("--ca", default=os.getenv("VYANA_INGEST_CA", "certs/ca.pem"))
    p.add_argument("--token", default=os.getenv("VYANA_INGEST_TOKEN") or os.getenv("VYANA_INGEST_DEV_TOKEN", "phone-dev"))
    p.add_argument("--shift-to-now", action="store_true", help="move the capture so its newest record is 5 min ago")
    p.add_argument("--mac", default="AA:BB:CC:DD:EE:01", help="ring MAC (hashed before sending, never sent raw)")
    p.add_argument("--firmware", default="2.14")
    p.add_argument("--battery", type=int, default=80)
    p.add_argument("--platform", default="android")
    p.add_argument("--tz", default="Asia/Kolkata")
    p.add_argument("--tz-offset-min", type=int, default=330)
    print(json.dumps(run(p.parse_args(argv)), indent=2))


if __name__ == "__main__":
    main()
