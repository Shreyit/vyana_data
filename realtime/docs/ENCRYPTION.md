# Vyana encryption and decryption

[Real-time README](../README.md) · [Protocol contracts](../CONTRACTS.md) · [Crypto implementation](../vyana_rt/crypto.py) · [Dart ↔ Python proof of concept](../../crypto_poc/README.md)

Vyana uses separate keys for device registration and for reading batches. **Registration uses the organization's public key to protect the device key. The device key encrypts and decrypts the readings.** TLS also protects the connection between the phone and the broker.

```text
Registration
Phone device key → wrap using the organization public key → sealed registration
                                                     ↓
                      Key service uses organization private key to unwrap the device key

Reading batches
Readings → JSON → gzip → AES-256-GCM with device key → MQTT over TLS → JetStream
                                                                         ↓
                        QuestDB ← validate ← decompress ← worker verifies and decrypts
```

## 1. Register the device key

1. The phone installation generates a random **32-byte device encryption key**, or **DEK**. The simulator stores it in its local device profile, which serves as a stand-in for the phone's secure storage.
2. The phone generates an **ephemeral X25519 key pair** for the registration. X25519 combines its ephemeral private key with the organization's public key to produce a shared secret.
3. **HKDF-SHA256** turns that secret into a 32-byte **key encryption key**, or **KEK**. The code uses both public keys as the salt and a versioned context string for the wrapping operation.
4. **AES-256-GCM** encrypts and authenticates the DEK using the KEK and a fresh 12-byte nonce. The install ID and key version are bound to the ciphertext as **additional authenticated data**, or **AAD**.
5. The registration carries the ephemeral **public** key, nonce, and wrapped DEK. The key service combines that public key with the organization's private key, derives the same KEK, checks the authentication tag, and unwraps the DEK. The persisted key record holds the wrapped registration.

The v1 registration carries consent separately from the authenticated install ID and key version.

## 2. Seal and send batches

1. The phone groups readings of one type into a JSON array and compresses it with **gzip**.
2. It encrypts the compressed bytes using **AES-256-GCM**, the device's DEK, and a new random 12-byte nonce.
3. This time the AAD covers the install ID, key version, per-device sequence number, reading type, and sealing timestamp. Think of it as a shipping label that stays readable to the broker but is checked when the worker opens the batch. Changing any of those fields causes the authentication check to fail.
4. The device stores the sealed envelope in its SQLite outbox and sends it over MQTT with TLS. JetStream stores the encrypted contents for later processing. Base64 represents the nonce and ciphertext as JSON-friendly text.

## 3. Verify, decrypt, and store

1. The worker checks that the topic's install ID and type match the envelope. It obtains the matching DEK from the key service or its local cache. The organization private key stays with the key service.
2. The worker reconstructs the AAD and calls AES-GCM decrypt. A successful authentication check confirms that the ciphertext and bound header match the DEK. A failed check rejects the batch.
3. It decompresses with a size limit, parses the readings, and checks their values. Sequence numbers help detect repeated batches. QuestDB has deduplication keys for stored readings.
4. The worker writes validated readings to QuestDB and publishes them to the internal live feed. JetStream holds the sealed record, while QuestDB and the downstream archive contain decoded reading values.

For a heart-rate batch, the worker might decrypt two samples, check that both values fall within the supported range, and write two rows into `vitals`. Grafana queries those rows through QuestDB. For more on message delivery, authorization and the local test boundaries, see the [architecture notes](ARCHITECTURE.md).
