// Phone-side reference for Vyana data encryption (spec v1), using the
// `cryptography` package the app will use. Prints a key registration and
// three sealed containers as JSON lines, for the Python server side to open:
//   dart run bin/seal.dart <org_public_key_b64> | python ../vyana_crypto.py open
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:cryptography/cryptography.dart';

final _rng = Random.secure();
List<int> _random(int n) => List<int>.generate(n, (_) => _rng.nextInt(256));

final _aes = AesGcm.with256bits();
final _hkdf = Hkdf(hmac: Hmac.sha256(), outputLength: 32);

/// Seals the device key so only the org private key can open it.
Future<Map<String, Object>> wrapDek(List<int> dek, List<int> orgPub, String installId, int kv, String kid) async {
  final eph = await X25519().newKeyPair();
  final ephPub = (await eph.extractPublicKey()).bytes;
  final shared = await X25519().sharedSecretKey(
      keyPair: eph, remotePublicKey: SimplePublicKey(orgPub, type: KeyPairType.x25519));
  final kek = await _hkdf.deriveKey(
      secretKey: shared, nonce: [...ephPub, ...orgPub], info: utf8.encode('vyana/wrap/v1'));
  final nonce = _random(12);
  final box = await _aes.encrypt(dek,
      secretKey: kek, nonce: nonce, aad: utf8.encode('vyana/wrap/v1|$installId|$kv'));
  return {
    'v': 1, 'iid': installId, 'kv': kv, 'kid': kid,
    'epk': base64.encode(ephPub), 'n': base64.encode(nonce),
    'ct': base64.encode([...box.cipherText, ...box.mac.bytes]),
  };
}

/// One sealed container holding one user's readings.
Future<Map<String, Object>> sealMessage(
    List<int> dek, String installId, int kv, int seq, String type, List<Object> readings) async {
  final ts = DateTime.now().millisecondsSinceEpoch;
  final payload = gzip.encode(utf8.encode(jsonEncode(readings)));
  final nonce = _random(12);
  final box = await _aes.encrypt(payload,
      secretKey: SecretKey(dek), nonce: nonce,
      aad: utf8.encode('vyana/msg/v1|$installId|$kv|$seq|$type|$ts'));
  return {
    'v': 1, 'iid': installId, 'kv': kv, 'seq': seq, 'type': type, 'ts': ts,
    'n': base64.encode(nonce), 'ct': base64.encode([...box.cipherText, ...box.mac.bytes]),
  };
}

Future<void> main(List<String> args) async {
  final orgPub = base64.decode(args.single.trim());
  const installId = 'dart-phone-test';
  final dek = _random(32);
  print(jsonEncode({'register': await wrapDek(dek, orgPub, installId, 1, 'dev-1')}));
  for (var seq = 1; seq <= 3; seq++) {
    final now = DateTime.now().millisecondsSinceEpoch;
    print(jsonEncode({'message': await sealMessage(dek, installId, 1, seq, 'hr', [
      for (var i = 0; i < 3; i++) {'t': now + i * 1000, 'bpm': 70 + seq + i}
    ])}));
  }
}
