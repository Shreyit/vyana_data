// The containers the phone sends. Plain mode: plainMessage. Sealed mode: spec v1 sealing, byte-compatible with realtime/vyana_rt/crypto.py and crypto_poc/dart/bin/seal.dart.
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:cryptography/cryptography.dart';

final _rng = Random.secure();
List<int> randomBytes(int n) => List<int>.generate(n, (_) => _rng.nextInt(256));

final _aes = AesGcm.with256bits();
final _hkdf = Hkdf(hmac: Hmac.sha256(), outputLength: 32);

/// A new 32-byte device key. Keep it in flutter_secure_storage (iOS `first_unlock`).
List<int> newDek() => randomBytes(32);

/// Seals the device key so only the org private key can open it (sent once, at opt-in).
Future<Map<String, Object>> wrapDek(List<int> dek, List<int> orgPub, String installId, int kv, String kid,
    {List<String>? consent}) async {
  final eph = await X25519().newKeyPair();
  final ephPub = (await eph.extractPublicKey()).bytes;
  final shared = await X25519()
      .sharedSecretKey(keyPair: eph, remotePublicKey: SimplePublicKey(orgPub, type: KeyPairType.x25519));
  final kek =
      await _hkdf.deriveKey(secretKey: shared, nonce: [...ephPub, ...orgPub], info: utf8.encode('vyana/wrap/v1'));
  final nonce = randomBytes(12);
  final box = await _aes.encrypt(dek, secretKey: kek, nonce: nonce, aad: utf8.encode('vyana/wrap/v1|$installId|$kv'));
  return {
    'v': 1, 'iid': installId, 'kv': kv, 'kid': kid,
    'epk': base64.encode(ephPub), 'n': base64.encode(nonce),
    'ct': base64.encode([...box.cipherText, ...box.mac.bytes]),
    if (consent != null) 'consent': consent,
  };
}

/// One sealed container holding readings of one type. The header stays readable for routing but is
/// bound into the AES-GCM tag, so changing iid, kv, seq, type or ts makes it fail to open.
Future<Map<String, Object>> sealMessage(List<int> dek, String installId, int kv, int seq, String type,
    List<Map<String, Object?>> readings, {int? tsMs}) async {
  final ts = tsMs ?? DateTime.now().millisecondsSinceEpoch;
  final payload = gzip.encode(utf8.encode(jsonEncode(readings)));
  final nonce = randomBytes(12);
  final box = await _aes.encrypt(payload,
      secretKey: SecretKey(dek), nonce: nonce, aad: utf8.encode('vyana/msg/v1|$installId|$kv|$seq|$type|$ts'));
  return {
    'v': 1, 'iid': installId, 'kv': kv, 'seq': seq, 'type': type, 'ts': ts,
    'n': base64.encode(nonce), 'ct': base64.encode([...box.cipherText, ...box.mac.bytes]),
  };
}

/// Plain mode: one readable container. Only HTTPS protects it on the way to the user's own server.
Map<String, Object> plainMessage(String installId, int seq, String type, List<Map<String, Object?>> readings,
        {int? tsMs}) =>
    {
      'v': 1, 'enc': 'none', 'iid': installId, 'seq': seq, 'type': type,
      'ts': tsMs ?? DateTime.now().millisecondsSinceEpoch, 'readings': readings,
    };

/// Opens a container (used in tests; the real decryption happens only on the server).
Future<List<dynamic>> openMessage(Map<String, dynamic> env, List<int> dek) async {
  final raw = base64.decode(env['ct'] as String);
  final box = SecretBox(raw.sublist(0, raw.length - 16),
      nonce: base64.decode(env['n'] as String), mac: Mac(raw.sublist(raw.length - 16)));
  final aad = utf8.encode('vyana/msg/v1|${env['iid']}|${env['kv']}|${env['seq']}|${env['type']}|${env['ts']}');
  final plain = await _aes.decrypt(box, secretKey: SecretKey(dek), aad: aad);
  return jsonDecode(utf8.decode(gzip.decode(plain))) as List<dynamic>;
}
