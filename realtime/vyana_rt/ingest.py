"""HTTPS ingest service for mobile outboxes (`vyana-ingest`).

Accepts envelopes over HTTPS and publishes them to the JetStream stream. A request is
acknowledged only after JetStream confirms storage. Shape checks only; the worker validates
the readings themselves.

VYANA_MODE=plain (default) accepts only `enc: "none"` envelopes and has no registration.
VYANA_MODE=sealed accepts registrations and sealed envelopes, never decrypts them, and refuses
plaintext, so a phone can never be downgraded without noticing.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
from typing import Any

from nats.js.errors import KeyNotFoundError
from prometheus_client import Counter
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import common
from .crypto import MAX_PLAINTEXT
from .questdb_schema import MAX_READINGS, READING_TYPES

log = common.setup_logging("ingest")

REQUESTS = Counter("vyana_ingest_requests_total", "HTTPS ingest requests", ["endpoint", "code"])
ENVELOPES = Counter("vyana_ingest_envelopes_total", "Envelopes processed by ingest", ["result"])

MAX_BATCH_BYTES = 5 * 1024 * 1024
MAX_ENVELOPES = 200
MAX_REGISTRATION_BYTES = 16 * 1024
PUBLISH_CONCURRENCY = 20
PUBLISH_TIMEOUT_S = 5.0
DEV_TOKEN = "phone-dev"


def upload_token(mode: str) -> str:
    """This server's upload token. Plain mode has no other check on who writes, so it refuses to
    start without a real one (VYANA_DEV=1 allows the well-known dev token)."""
    token = os.environ.get("VYANA_INGEST_TOKEN") or os.environ.get("VYANA_INGEST_DEV_TOKEN") or ""
    if mode == "plain" and token in ("", DEV_TOKEN) and os.environ.get("VYANA_DEV") != "1":
        raise SystemExit("VYANA_INGEST_TOKEN is not set. Create one with: docker compose run --rm setup")
    return token or DEV_TOKEN


def authorize(request: Request, expected: str) -> str | None:
    """Return the authenticated caller identity, or None. One token per server for now."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    if not hmac.compare_digest(token.encode(), expected.encode()):
        return None
    return token


class IngestService:
    def __init__(self, nc=None, js=None, revoked_kv=None):
        self.nc = nc
        self.js = js
        self.revoked_kv = revoked_kv   # plain mode only; in sealed mode the key service refuses them

    async def is_revoked(self, iid: str) -> bool:
        if self.revoked_kv is None:
            return False
        try:
            await asyncio.wait_for(self.revoked_kv.get(iid), timeout=2)
            return True
        except KeyNotFoundError:
            return False

    async def ready(self) -> bool:
        if self.nc is None or self.js is None or not getattr(self.nc, "is_connected", False):
            return False
        try:
            await asyncio.wait_for(self.js.stream_info(common.STREAM), timeout=2)
            return True
        except Exception:  # noqa: BLE001 - missing stream or transient NATS failure means not ready
            return False

    async def publish_register(self, iid: str, kv: int, body: bytes):
        return await asyncio.wait_for(
            self.js.publish(
                f"vyana.v1.register.{iid}",
                body,
                headers={"Nats-Msg-Id": f"reg:{iid}:{kv}"},
            ),
            timeout=PUBLISH_TIMEOUT_S,
        )

    async def publish_envelope(self, iid: str, env: dict):
        subject = f"vyana.v1.data.{iid}.{env['type']}"
        payload = json.dumps(env, separators=(",", ":")).encode()
        return await asyncio.wait_for(
            self.js.publish(
                subject,
                payload,
                headers={"Nats-Msg-Id": f"{iid}:{env['seq']}"},
            ),
            timeout=PUBLISH_TIMEOUT_S,
        )


def _json(endpoint: str, status: int, payload: dict, headers: dict[str, str] | None = None) -> JSONResponse:
    REQUESTS.labels(endpoint, str(status)).inc()
    return JSONResponse(payload, status_code=status, headers=headers)


def _unauthorized(endpoint: str) -> JSONResponse:
    return _json(endpoint, 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})


async def _read_limited(request: Request, limit: int) -> bytes | None:
    """Read the body, returning None as soon as it is known to exceed `limit` bytes."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > limit:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_object(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _valid_registration(reg: dict) -> bool:
    iid = reg.get("iid")
    if reg.get("v") != 1 or isinstance(reg.get("v"), bool):
        return False
    if not isinstance(iid, str) or not common.IID_RE.match(iid):
        return False
    if type(reg.get("kv")) is not int or reg["kv"] < 1:
        return False
    if not all(isinstance(reg.get(k), str) for k in ("epk", "n", "ct")):
        return False
    return True


def _envelope_error(env: Any, iid: str, mode: str) -> str | None:
    if not isinstance(env, dict):
        return "bad_envelope"
    if env.get("v") != 1 or isinstance(env.get("v"), bool):
        return "bad_version"
    if env.get("iid") != iid:
        return "subject_mismatch"
    rtype = env.get("type")
    if not isinstance(rtype, str) or rtype not in READING_TYPES:
        return "unknown_type"
    if mode == "plain":
        return _plain_error(env)
    if "enc" in env:
        return "plaintext_not_allowed" if env["enc"] == "none" else "bad_header"
    if not all(type(env.get(k)) is int for k in ("kv", "seq", "ts")):
        return "bad_header"
    if not all(isinstance(env.get(k), str) for k in ("n", "ct")):
        return "bad_header"
    return None


def _plain_error(env: dict) -> str | None:
    if env.get("enc") != "none":
        return "sealed_not_allowed"
    if not all(type(env.get(k)) is int for k in ("seq", "ts")) or env["seq"] < 1:
        return "bad_header"
    readings = env.get("readings")
    if not isinstance(readings, list) or not 0 < len(readings) <= MAX_READINGS:
        return "bad_payload"
    # NATS refuses messages over 1 MB, which would otherwise come back as an endless retry.
    if len(json.dumps(env, separators=(",", ":"))) > MAX_PLAINTEXT:
        return "bad_payload"
    return None


def create_app(service: IngestService | None = None, mode: str = "sealed", token: str = DEV_TOKEN) -> Starlette:
    svc = service or IngestService()

    async def healthz(request: Request) -> JSONResponse:
        if await svc.ready():
            return _json("/healthz", 200, {"ok": True})
        return _json("/healthz", 503, {"ok": False, "error": "not_ready"})

    async def register(request: Request) -> JSONResponse:
        endpoint = "/v1/register"
        if authorize(request, token) is None:
            return _unauthorized(endpoint)
        if mode == "plain":   # no device keys to register; the phone just starts uploading
            return _json(endpoint, 404, {"stored": False, "error": "registration_not_used"})
        if not await svc.ready():
            return _json(endpoint, 503, {"stored": False, "error": "not_ready"})
        body = await _read_limited(request, MAX_REGISTRATION_BYTES)
        if body is None:
            return _json(endpoint, 413, {"stored": False, "error": "body_too_large"})
        reg = _parse_object(body)
        if reg is None or not _valid_registration(reg):
            return _json(endpoint, 400, {"stored": False, "error": "bad_registration"})
        iid, kv = reg["iid"], reg["kv"]
        try:
            ack = await svc.publish_register(iid, kv, body)
        except Exception as exc:  # noqa: BLE001 - no acknowledgement means the phone must retry
            log.warning("registration publish failed for %s: %r", iid, exc)
            return _json(endpoint, 503, {"stored": False, "error": "publish_failed"})
        duplicate = bool(getattr(ack, "duplicate", False))
        return _json(endpoint, 200, {"stored": True, "duplicate": duplicate})

    async def batch(request: Request) -> JSONResponse:
        endpoint = "/v1/batch"
        if authorize(request, token) is None:
            return _unauthorized(endpoint)
        if not await svc.ready():
            return _json(endpoint, 503, {"error": "not_ready"})

        raw = await _read_limited(request, MAX_BATCH_BYTES)
        if raw is None:
            return _json(endpoint, 413, {"error": "body_too_large"})
        body = _parse_object(raw)
        if body is None:
            return _json(endpoint, 400, {"error": "bad_json"})
        iid = body.get("iid")
        envelopes = body.get("envelopes")
        if not isinstance(iid, str) or not common.IID_RE.match(iid) or not isinstance(envelopes, list):
            return _json(endpoint, 400, {"error": "bad_batch"})
        if len(envelopes) > MAX_ENVELOPES:
            return _json(endpoint, 413, {"error": "too_many_envelopes"})
        try:
            if await svc.is_revoked(iid):
                return _json(endpoint, 403, {"error": "revoked"})
        except Exception as exc:  # noqa: BLE001 - cannot tell, so do not store; the phone retries
            log.warning("revocation check failed for %s: %r", iid, exc)
            return _json(endpoint, 503, {"error": "not_ready"})

        rejected: list[dict] = []
        valid: list[dict] = []
        for env in envelopes:
            reason = _envelope_error(env, iid, mode)
            if reason is not None:
                seq = env.get("seq") if isinstance(env, dict) else None
                rejected.append({"seq": seq, "reason": reason})
                ENVELOPES.labels("rejected").inc()
            else:
                valid.append(env)

        semaphore = asyncio.Semaphore(PUBLISH_CONCURRENCY)

        async def publish_one(env: dict) -> tuple[str, int]:
            try:
                async with semaphore:
                    ack = await svc.publish_envelope(iid, env)
            except Exception as exc:  # noqa: BLE001 - failed/timed out publishes go back to the outbox
                log.warning("batch publish failed for %s seq=%s: %r", iid, env["seq"], exc)
                ENVELOPES.labels("retry").inc()
                return "retry", env["seq"]
            if bool(getattr(ack, "duplicate", False)):
                ENVELOPES.labels("duplicate").inc()
            else:
                ENVELOPES.labels("stored").inc()
            return "stored", env["seq"]

        outcomes = await asyncio.gather(*(publish_one(env) for env in valid))
        stored = [seq for result, seq in outcomes if result == "stored"]
        retry = [seq for result, seq in outcomes if result == "retry"]
        return _json(endpoint, 200, {"stored": stored, "rejected": rejected, "retry": retry})

    async def http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    async def unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unexpected error handling %s %s", request.method, request.url.path)
        return JSONResponse({"error": "internal_error"}, status_code=500)

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/v1/register", register, methods=["POST"]),
            Route("/v1/batch", batch, methods=["POST"]),
        ],
        exception_handlers={
            StarletteHTTPException: http_exception,
            Exception: unhandled_exception,
        },
    )
    return app


async def run(host: str, port: int, cert: str | None, key: str | None) -> None:
    import uvicorn

    mode = common.require_mode()
    token = upload_token(mode)
    nc = await common.connect("ingest")
    js = nc.jetstream()
    service = IngestService(nc, js, await js.key_value(common.REVOKED_BUCKET) if mode == "plain" else None)
    app = create_app(service, mode, token)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        ssl_certfile=cert,
        ssl_keyfile=key,
        log_level=os.environ.get("VYANA_LOG_LEVEL", "info").lower(),
    )
    server = uvicorn.Server(config)
    if cert is None:
        log.warning("serving plain HTTP: only a TLS proxy on the same private network may reach this port")
    log.info("ingest ready on %s://%s:%s (%s mode)", "https" if cert else "http", host, port, mode)
    try:
        await server.serve()
    finally:
        await common.close(nc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Vyana HTTPS ingest service")
    parser.add_argument("--host", default=os.environ.get("VYANA_INGEST_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("VYANA_INGEST_PORT", "8443")))
    parser.add_argument("--cert", default=os.environ.get("VYANA_INGEST_CERT", "certs/server.pem"))
    parser.add_argument("--key", default=os.environ.get("VYANA_INGEST_KEY", "certs/server.key"))
    parser.add_argument("--no-tls", action="store_true", help="serve HTTP, for use behind a TLS proxy (Caddy) only")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    common.start_metrics("VYANA_INGEST_METRICS_PORT", 9103, "HTTPS ingest")
    cert, key = (None, None) if args.no_tls else (args.cert, args.key)
    asyncio.run(run(args.host, args.port, cert, key))


if __name__ == "__main__":
    main()
