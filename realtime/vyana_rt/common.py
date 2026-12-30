"""Settings and NATS bootstrap shared by the server-side services (see ../CONTRACTS.md)."""

from __future__ import annotations

import logging
import os
import re

import nats
from nats.js.api import KeyValueConfig, StorageType, StreamConfig
from nats.js.errors import BucketNotFoundError, NoKeysError, NotFoundError

NATS_URL = os.environ.get("VYANA_NATS_URL", "nats://localhost:4222")
NATS_USER = os.environ.get("VYANA_NATS_USER", "svc")
NATS_PASSWORD = os.environ.get("VYANA_NATS_PASSWORD", "svc-dev")
QUESTDB_HTTP = os.environ.get("VYANA_QUESTDB_HTTP", "http://localhost:9000")

# One mode per server. plain: readings arrive readable inside HTTPS (self-hosted, the default).
# sealed: readings are end-to-end encrypted by the phone and need the key service.
MODE = os.environ.get("VYANA_MODE") or "plain"
MODES = ("plain", "sealed")

STREAM = "VYANA_SEALED"   # name kept for compatibility; in plain mode it holds plain envelopes
STREAM_SUBJECTS = ["vyana.v1.register.>", "vyana.v1.data.>"]
STREAM_MAX_AGE_S = 30 * 24 * 3600
KEYS_BUCKET = "VYANA_KEYS"
REVOKED_BUCKET = "VYANA_REVOKED"   # key = iid; a forgotten install can never register again

SUBJ_KEYS_GET = "vyana.internal.keys.get"
SUBJ_KEYS_DELETE = "vyana.internal.keys.delete"
SUBJ_READINGS = "vyana.internal.readings"
SUBJ_REJECTED = "vyana.internal.rejected"
SUBJ_FORGET = "vyana.internal.forget"
SUBJ_WORKER_CONTROL = "vyana.internal.worker.control"

IID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
CONSENT_VALUES = {"core", "ai_local", "ai_cloud"}


def require_mode() -> str:
    """The configured mode, or exit: a typo must never fall back to accepting plaintext."""
    if MODE not in MODES:
        raise SystemExit(f"VYANA_MODE must be one of {', '.join(MODES)}, got {MODE!r}")
    return MODE


def setup_logging(name: str) -> logging.Logger:
    logging.basicConfig(level=os.environ.get("VYANA_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logging.getLogger(name)


async def connect(name: str):
    return await nats.connect(NATS_URL, user=NATS_USER, password=NATS_PASSWORD, name=name,
                              max_reconnect_attempts=-1, drain_timeout=5)


def start_metrics(port_env: str, default: int, service: str) -> None:
    """Expose Prometheus metrics; exit with a clear message if another copy already runs."""
    from prometheus_client import start_http_server
    port = int(os.environ.get(port_env, str(default)))
    try:
        start_http_server(port)
    except OSError:
        raise SystemExit(f"Port {port} is already in use - another {service} is probably still running.\n"
                         f"Find it with: lsof -nP -iTCP:{port} -sTCP:LISTEN   (stop it, or set {port_env})") from None


async def close(nc) -> None:
    """Drain on shutdown; fall back to a plain close if a pending pull fetch blocks the drain."""
    try:
        await nc.drain()
    except Exception:  # noqa: BLE001
        await nc.close()


async def bucket_keys(kv) -> list[str]:
    try:
        return await kv.keys()
    except NoKeysError:
        return []


async def ensure_stream_and_bucket(js) -> None:
    """Create the sealed-message stream and the key bucket if they do not exist. Idempotent."""
    config = StreamConfig(name=STREAM, subjects=STREAM_SUBJECTS, storage=StorageType.FILE,
                          max_age=STREAM_MAX_AGE_S,
                          duplicate_window=3600)  # an upload retried within an hour is stored once (Nats-Msg-Id)
    try:
        await js.stream_info(STREAM)
        await js.update_stream(config)
    except NotFoundError:
        await js.add_stream(config)
    for bucket in (KEYS_BUCKET, REVOKED_BUCKET):
        try:
            await js.key_value(bucket)
        except BucketNotFoundError:
            await js.create_key_value(KeyValueConfig(bucket=bucket, history=1, storage=StorageType.FILE))
