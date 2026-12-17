"""Vyana data encryption — reference implementation and test harness (spec v1).

Phone side and server side of the same scheme, so the team can generate a dev
key, encrypt messages exactly as the app will, and decrypt them as the server
will. The Dart implementation in the app must produce byte-compatible output.

Scheme
  Org key pair     X25519. Public key is pinned in the app; private key stays on the server.
  Device data key  32 random bytes per install (DEK), kept in flutter_secure_storage.
  Key wrap         ephemeral X25519 + HKDF-SHA256 + AES-256-GCM (an HPKE-style sealed box).
  Each message     its own sealed container: AES-256-GCM(DEK), random 12-byte nonce,
                   header fields bound as associated data so nothing can be swapped or edited.

Usage (uv run --with cryptography python vyana_crypto.py <command>)
  keygen   create a DEV org key pair in ./dev_keys/
  demo     simulate one phone: register its key, send 3 messages, decrypt them as the server
  test     run the security checks (tamper, swap, replay, wrong key)
  open     read JSON lines from stdin ({"register": …} / {"message": …}) and decrypt them,
           e.g. the Dart phone reference:
           (cd dart && dart run bin/seal.dart "$(cat ../dev_keys/org_dev_public.b64)") | uv run --with cryptography python vyana_crypto.py open
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

WRAP_INFO = b"vyana/wrap/v1"
KEY_DIR = Path(__file__).parent / "dev_keys"


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def raw_pub(k: X25519PublicKey) -> bytes:
    return k.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


# ---------------------------------------------------------------- key wrapping


def wrap_aad(install_id: str, key_version: int) -> bytes:
    return f"vyana/wrap/v1|{install_id}|{key_version}".encode()


def wrap_dek(dek: bytes, org_pub: X25519PublicKey, install_id: str, key_version: int, kid: str) -> dict:
    """Phone: seal the device key so only the org private key can open it."""
    eph = X25519PrivateKey.generate()
    eph_pub = raw_pub(eph.public_key())
    shared = eph.exchange(org_pub)
    kek = HKDF(hashes.SHA256(), 32, salt=eph_pub + raw_pub(org_pub), info=WRAP_INFO).derive(shared)
    nonce = os.urandom(12)
    sealed = AESGCM(kek).encrypt(nonce, dek, wrap_aad(install_id, key_version))
    return {"v": 1, "iid": install_id, "kv": key_version, "kid": kid,
            "epk": b64(eph_pub), "n": b64(nonce), "ct": b64(sealed)}


def unwrap_dek(reg: dict, org_priv: X25519PrivateKey) -> bytes:
    """Server: open a sealed device key."""
    eph_pub = unb64(reg["epk"])
    shared = org_priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    kek = HKDF(hashes.SHA256(), 32, salt=eph_pub + raw_pub(org_priv.public_key()), info=WRAP_INFO).derive(shared)
    return AESGCM(kek).decrypt(unb64(reg["n"]), unb64(reg["ct"]), wrap_aad(reg["iid"], reg["kv"]))


# ------------------------------------------------------------ message containers


def msg_aad(h: dict) -> bytes:
    return f"vyana/msg/v1|{h['iid']}|{h['kv']}|{h['seq']}|{h['type']}|{h['ts']}".encode()


def seal_message(dek: bytes, install_id: str, key_version: int, seq: int, rtype: str, readings: list) -> dict:
    """Phone: one sealed container holding one user's readings."""
    header = {"v": 1, "iid": install_id, "kv": key_version, "seq": seq, "type": rtype,
              "ts": int(time.time() * 1000)}
    payload = gzip.compress(json.dumps(readings, separators=(",", ":")).encode())
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, payload, msg_aad(header))
    return {**header, "n": b64(nonce), "ct": b64(ct)}


def open_message(env: dict, dek: bytes) -> list:
    """Server: verify and decrypt one container. Raises if anything was altered."""
    payload = AESGCM(dek).decrypt(unb64(env["n"]), unb64(env["ct"]), msg_aad(env))
    return json.loads(gzip.decompress(payload))


@dataclass
class Receiver:
    """Server-side state: unwrapped keys (cached in memory) and seen seq numbers per device.

    Real-time delivery can arrive out of order or twice (retries), so duplicates are
    detected with a seen-set rather than by requiring seq to always increase."""
    org_priv: X25519PrivateKey
    keys: dict
    seen: dict

    def register(self, reg: dict) -> None:
        self.keys[(reg["iid"], reg["kv"])] = unwrap_dek(reg, self.org_priv)

    def receive(self, env: dict) -> list:
        dek = self.keys[(env["iid"], env["kv"])]
        readings = open_message(env, dek)
        seen = self.seen.setdefault(env["iid"], set())
        if env["seq"] in seen:
            raise ValueError(f"replay or duplicate: seq {env['seq']}")
        seen.add(env["seq"])
        return readings


# ------------------------------------------------------------------- commands


def keygen() -> None:
    KEY_DIR.mkdir(exist_ok=True)
    priv = X25519PrivateKey.generate()
    raw_priv = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                  serialization.NoEncryption())
    (KEY_DIR / "org_dev_private.b64").write_text(b64(raw_priv) + "\n")
    (KEY_DIR / "org_dev_public.b64").write_text(b64(raw_pub(priv.public_key())) + "\n")
    os.chmod(KEY_DIR / "org_dev_private.b64", 0o600)
    print(f"DEV org key pair written to {KEY_DIR}/")
    print(f"  public  (pin in debug app builds): {b64(raw_pub(priv.public_key()))}")
    print("  private (server only, never commit): org_dev_private.b64")


def load_dev_keys() -> X25519PrivateKey:
    if not (KEY_DIR / "org_dev_private.b64").exists():
        keygen()
    return X25519PrivateKey.from_private_bytes(unb64((KEY_DIR / "org_dev_private.b64").read_text().strip()))


def demo() -> None:
    org_priv = load_dev_keys()
    org_pub = org_priv.public_key()

    # --- phone, at opt-in
    install_id, kv = "6f1c2a9e-demo", 1
    dek = os.urandom(32)
    reg = wrap_dek(dek, org_pub, install_id, kv, kid="dev-1")
    print("1. Phone registers its sealed device key:\n", json.dumps(reg, indent=2))

    # --- phone, streaming
    msgs = [seal_message(dek, install_id, kv, seq, "hr",
                         [{"t": int(time.time() * 1000) + i * 1000, "bpm": 60 + seq + i} for i in range(5)])
            for seq in (1, 2, 3)]
    print("\n2. Phone sends a sealed container (what the server and network see):\n",
          json.dumps(msgs[0], indent=2))

    # --- server
    rx = Receiver(org_priv, {}, {})
    rx.register(reg)
    print("\n3. Server unwraps the device key and opens each container:")
    for m in msgs:
        print(f"   seq {m['seq']} →", rx.receive(m))


def test() -> None:
    org_priv = load_dev_keys()
    org_pub = org_priv.public_key()
    a_dek, b_dek = os.urandom(32), os.urandom(32)
    rx = Receiver(org_priv, {}, {})
    rx.register(wrap_dek(a_dek, org_pub, "user-a", 1, "dev-1"))
    rx.register(wrap_dek(b_dek, org_pub, "user-b", 1, "dev-1"))

    def expect_fail(name, fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"  PASS  {name}  ({type(e).__name__})")
            return
        print(f"  FAIL  {name}: was accepted")
        sys.exit(1)

    ok = seal_message(a_dek, "user-a", 1, 1, "hr", [{"bpm": 61}])
    assert rx.receive(ok) == [{"bpm": 61}]
    print("  PASS  valid message decrypts")

    tampered = dict(ok, seq=2, ct=b64(bytes([unb64(ok["ct"])[0] ^ 1]) + unb64(ok["ct"])[1:]))
    expect_fail("tampered ciphertext rejected", lambda: rx.receive(tampered))
    expect_fail("edited header (type hr→spo2) rejected", lambda: rx.receive(dict(ok, seq=3, type="spo2")))
    expect_fail("user A's container relabelled as user B rejected", lambda: rx.receive(dict(ok, iid="user-b")))
    expect_fail("replayed message rejected", lambda: rx.receive(ok))
    wrong_org = X25519PrivateKey.generate()
    expect_fail("wrong org key cannot unwrap",
                lambda: unwrap_dek(wrap_dek(a_dek, org_pub, "user-a", 1, "dev-1"), wrong_org))
    print("All checks passed.")


def open_stdin() -> None:
    rx = Receiver(load_dev_keys(), {}, {})
    for line in sys.stdin:
        item = json.loads(line)
        if "register" in item:
            rx.register(item["register"])
            print(f"registered key for {item['register']['iid']}")
        else:
            m = item["message"]
            print(f"seq {m['seq']} from {m['iid']} →", rx.receive(m))


if __name__ == "__main__":
    {"keygen": keygen, "demo": demo, "test": test, "open": open_stdin}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: print(__doc__))()
