"""Spec v1 sealing and opening, the same scheme as ../../crypto_poc/vyana_crypto.py.

Phone side: new_dek, wrap_dek, seal_message. Server side: unwrap_dek, open_message.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import time
import zlib
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

WRAP_INFO = b"vyana/wrap/v1"
DEV_KEY_DIR = Path(__file__).resolve().parents[2] / "crypto_poc" / "dev_keys"


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def raw_pub(k: X25519PublicKey) -> bytes:
    return k.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def load_org_private() -> X25519PrivateKey:
    path = Path(os.environ.get("VYANA_ORG_PRIV_FILE", DEV_KEY_DIR / "org_dev_private.b64"))
    return X25519PrivateKey.from_private_bytes(unb64(path.read_text().strip()))


def load_org_public() -> X25519PublicKey:
    path = Path(os.environ.get("VYANA_ORG_PUB_FILE", DEV_KEY_DIR / "org_dev_public.b64"))
    return X25519PublicKey.from_public_bytes(unb64(path.read_text().strip()))


def new_dek() -> bytes:
    return os.urandom(32)


# ---------------------------------------------------------------- key wrapping


def wrap_aad(install_id: str, key_version: int) -> bytes:
    return f"vyana/wrap/v1|{install_id}|{key_version}".encode()


def wrap_dek(dek: bytes, org_pub: X25519PublicKey, install_id: str, key_version: int, kid: str,
             consent: list[str] | None = None) -> dict:
    """Phone: seal the device key so only the org private key can open it."""
    eph = X25519PrivateKey.generate()
    eph_pub = raw_pub(eph.public_key())
    kek = HKDF(hashes.SHA256(), 32, salt=eph_pub + raw_pub(org_pub), info=WRAP_INFO).derive(eph.exchange(org_pub))
    nonce = os.urandom(12)
    sealed = AESGCM(kek).encrypt(nonce, dek, wrap_aad(install_id, key_version))
    reg = {"v": 1, "iid": install_id, "kv": key_version, "kid": kid,
           "epk": b64(eph_pub), "n": b64(nonce), "ct": b64(sealed)}
    if consent is not None:
        reg["consent"] = consent
    return reg


def unwrap_dek(reg: dict, org_priv: X25519PrivateKey) -> bytes:
    """Server: open a sealed device key. Raises InvalidTag if it was not sealed to this org key."""
    eph_pub = unb64(reg["epk"])
    shared = org_priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    kek = HKDF(hashes.SHA256(), 32, salt=eph_pub + raw_pub(org_priv.public_key()), info=WRAP_INFO).derive(shared)
    return AESGCM(kek).decrypt(unb64(reg["n"]), unb64(reg["ct"]), wrap_aad(reg["iid"], reg["kv"]))


# ------------------------------------------------------------ message containers


def msg_aad(h: dict) -> bytes:
    return f"vyana/msg/v1|{h['iid']}|{h['kv']}|{h['seq']}|{h['type']}|{h['ts']}".encode()


def seal_message(dek: bytes, install_id: str, key_version: int, seq: int, rtype: str, readings: list,
                 ts_ms: int | None = None) -> dict:
    """Phone: one sealed container holding readings of one type."""
    header = {"v": 1, "iid": install_id, "kv": key_version, "seq": seq, "type": rtype,
              "ts": ts_ms if ts_ms is not None else int(time.time() * 1000)}
    payload = gzip.compress(json.dumps(readings, separators=(",", ":")).encode())
    nonce = os.urandom(12)
    return {**header, "n": b64(nonce), "ct": b64(AESGCM(dek).encrypt(nonce, payload, msg_aad(header)))}


def plain_message(install_id: str, seq: int, rtype: str, readings: list, ts_ms: int | None = None) -> dict:
    """Phone, plain mode: one readable container. Only TLS protects it on the way to the server."""
    return {"v": 1, "enc": "none", "iid": install_id, "seq": seq, "type": rtype,
            "ts": ts_ms if ts_ms is not None else int(time.time() * 1000), "readings": readings}


MAX_PLAINTEXT = 1_000_000  # bytes after gunzip; a 500-reading container is ~30 KB


def open_message(env: dict, dek: bytes, max_plaintext: int = MAX_PLAINTEXT) -> list:
    """Server: verify and decrypt one container. Raises InvalidTag if anything was altered,
    ValueError if the decompressed payload is larger than max_plaintext (gzip bomb)."""
    payload = AESGCM(dek).decrypt(unb64(env["n"]), unb64(env["ct"]), msg_aad(env))
    d = zlib.decompressobj(wbits=31)
    plain = d.decompress(payload, max_plaintext + 1)
    if len(plain) > max_plaintext or d.unconsumed_tail:
        raise ValueError("payload too large")
    return json.loads(plain)
