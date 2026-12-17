# Vyana data encryption — proof of concept (spec v1)

Reference implementations of the phone side (Dart, `cryptography` package) and the server side (Python, `cryptography` library) of Vyana's data encryption, with a dev key and tests.

| File | What it is |
| --- | --- |
| `vyana_crypto.py` | Server side + a Python phone simulator + security tests |
| `dart/bin/seal.dart` | Phone side, exactly as the app will do it |
| `dev_keys/` | DEV org key pair, created on first run. Git-ignored. **Never use in production.** |

## Run

```bash
cd scripts/crypto_poc

# 1. Create a dev org key pair (prints the public key to pin in debug builds)
uv run --with cryptography python vyana_crypto.py keygen

# 2. Security checks: tamper, header edit, user swap, replay, wrong key
uv run --with cryptography python vyana_crypto.py test

# 3. Walk-through: register a device key, send 3 containers, decrypt them
uv run --with cryptography python vyana_crypto.py demo

# 4. Cross-language check: Dart (phone) seals, Python (server) opens
(cd dart && dart pub get && dart run bin/seal.dart "$(cat ../dev_keys/org_dev_public.b64)") \
  | uv run --with cryptography python vyana_crypto.py open
```

## Scheme

- **Org key pair (X25519).** Public key pinned in the app; private key only on the server.
- **Device data key (DEK).** 32 random bytes per install, in `flutter_secure_storage`.
- **Key registration.** The phone seals the DEK to the org public key: ephemeral X25519 → HKDF-SHA256 (salt = ephemeral pub ‖ org pub, info = `vyana/wrap/v1`) → AES-256-GCM, with `vyana/wrap/v1|installId|keyVersion` as associated data.
- **Each message is its own sealed container.** gzip(JSON readings) → AES-256-GCM with the DEK and a random 12-byte nonce. The header (`iid`, `kv`, `seq`, `type`, `ts`) travels in clear but is bound as associated data (`vyana/msg/v1|iid|kv|seq|type|ts`), so it can't be edited or moved to another user.
- **Duplicates and replays** are caught by `(installId, seq)`.
