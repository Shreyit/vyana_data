import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:test/test.dart';
import 'package:vyana_bridge/vyana_bridge.dart';

void main() {
  const iid = '11111111-1111-4111-8111-111111111111';
  final fp = 'ab' * 32;

  group('pairing code', () {
    test('a home server: https address, token and certificate pin', () {
      final uri = Uri(scheme: 'vyana', host: 'pair', queryParameters: {'u': 'https://192.168.1.20:8443', 't': 'tok_-1', 'fp': fp.toUpperCase()});
      final config = BridgeConfig.fromPairingUri(' $uri\n');
      expect(config.baseUrl, Uri.parse('https://192.168.1.20:8443'));
      expect([config.token, config.certFingerprint, config.plain, config.isConfigured], ['tok_-1', fp, true, true]);
    });

    test('a server with a domain has no pin', () {
      final config = BridgeConfig.fromPairingUri('vyana://pair?u=https%3A%2F%2Fring.example.com&t=tok&fp=');
      expect([config.ingestUrl, config.certFingerprint], ['https://ring.example.com', '']);
    });

    test('refuses anything else', () {
      for (final bad in [
        '', 'hello', 'https://pair?u=https://a&t=b', 'vyana://other?u=https://a&t=b',
        'vyana://pair?u=http://a&t=b&fp=$fp', 'vyana://pair?u=https://a&fp=$fp', 'vyana://pair?u=https://a&t=b&fp=abc',
      ]) {
        expect(() => BridgeConfig.fromPairingUri(bad), throwsFormatException, reason: bad);
      }
    });
  });

  test('plain container shape matches the contract', () {
    expect(plainMessage(iid, 7, 'hr', [{'t': 1, 'bpm': 60}], tsMs: 1000), {
      'v': 1, 'enc': 'none', 'iid': iid, 'seq': 7, 'type': 'hr', 'ts': 1000, 'readings': [{'t': 1, 'bpm': 60}],
    });
  });

  group('certificate pin', () {
    late Directory dir;
    late HttpServer server;
    late List<Map<String, dynamic>> requests;
    late List<String> paths;

    String pinOf(String name) {
      final pem = File('test/certs/$name.pem').readAsStringSync();
      final der = base64.decode(pem.split('-----')[2].replaceAll('\n', ''));
      return certFingerprint(_Der(der));
    }

    Future<void> serve(String name) async {
      final context = SecurityContext()
        ..useCertificateChain('test/certs/$name.pem')
        ..usePrivateKey('test/certs/$name.key');
      server = await HttpServer.bindSecure(InternetAddress.loopbackIPv4, 0, context);
      server.listen((req) async {
        paths.add(req.uri.path);
        final body = jsonDecode(await utf8.decoder.bind(req).join()) as Map<String, dynamic>;
        requests.add(body);
        req.response.write(jsonEncode({'stored': [for (final e in body['envelopes'] as List) (e as Map)['seq']], 'rejected': [], 'retry': []}));
        await req.response.close();
      }, onError: (_) {}); // refused handshakes
    }

    Future<(JsonFileStore, UploadResult)> sync(String pin) async {
      final store = await JsonFileStore.open('${dir.path}/s.json', newDek: newDek, newIid: () => iid);
      final up = VyanaUploader(baseUrl: Uri.parse('https://127.0.0.1:${server.port}'), token: 't', maxAttempts: 1,
          plain: true, certFingerprint: pin);
      await up.registerIfNeeded(store, const []);
      final result = await up.syncHistory(store, {'heartRate': [{'startTimeStamp': 1790000000, 'heartRate': 60}]},
          const RingInfo(macAddress: 'AA:BB'));
      up.close();
      return (store, result);
    }

    setUp(() async {
      dir = await Directory.systemTemp.createTemp('bridge');
      requests = [];
      paths = [];
    });
    tearDown(() async {
      await server.close(force: true);
      await dir.delete(recursive: true);
    });

    test('the paired server gets plain containers, and no registration', () async {
      await serve('server');
      final (store, result) = await sync(pinOf('server'));
      expect(result.lastError, isNull);
      expect(result.stored, 2); // hr + ring
      expect(paths, ['/v1/batch']);
      final hr = (requests.single['envelopes'] as List).cast<Map<String, dynamic>>().firstWhere((e) => e['type'] == 'hr');
      expect([hr['enc'], hr['readings']], ['none', [{'t': 1790000000000, 'bpm': 60}]]);
      expect(store.pending(), isEmpty);
    });

    for (final name in ['impostor', 'impostor_chain']) {
      test('$name is refused before anything is sent, and the outbox is kept', () async {
        await serve(name);
        final (store, result) = await sync(pinOf('server'));
        expect(result.lastError, contains('HandshakeException'));
        expect(result.stored, 0);
        expect(requests, isEmpty);
        expect(store.pending().length, 2);
        expect(store.watermark.last, isEmpty);
      });
    }

    test('without a pin the platform rules apply, so a self-made certificate is refused', () async {
      await serve('server');
      final (_, result) = await sync('');
      expect(result.lastError, contains('HandshakeException'));
      expect(requests, isEmpty);
    });
  });
}

/// Just enough of a certificate to fingerprint a PEM file.
class _Der implements X509Certificate {
  _Der(this._bytes);
  final List<int> _bytes;
  @override
  dynamic noSuchMethod(Invocation invocation) =>
      invocation.memberName == #der ? Uint8List.fromList(_bytes) : super.noSuchMethod(invocation);
}
