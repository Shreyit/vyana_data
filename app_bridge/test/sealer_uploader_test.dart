import 'dart:convert';
import 'dart:io';

import 'package:test/test.dart';
import 'package:vyana_bridge/vyana_bridge.dart';

void main() {
  test('sealed containers open, and any header change breaks them', () async {
    final dek = newDek();
    final env = await sealMessage(dek, 'iid-1', 1, 7, 'hr', [{'t': 1, 'bpm': 60}], tsMs: 1000);
    expect(env.keys.toSet(), {'v', 'iid', 'kv', 'seq', 'type', 'ts', 'n', 'ct'});
    expect(await openMessage(env, dek), [{'t': 1, 'bpm': 60}]);
    for (final change in [{'seq': 8}, {'type': 'spo2'}, {'iid': 'iid-2'}, {'ts': 1001}]) {
      await expectLater(openMessage({...env, ...change}, dek), throwsA(anything), reason: '$change');
    }
  });

  group('uploader against a fake ingest server', () {
    late HttpServer server;
    late Directory dir;
    final behaviour = <String, dynamic>{};
    setUp(() async {
      dir = await Directory.systemTemp.createTemp('bridge');
      server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      server.listen((req) async {
        final body = jsonDecode(await utf8.decoder.bind(req).join()) as Map<String, dynamic>;
        final code = behaviour['code'] as int? ?? 200;
        req.response.statusCode = code;
        if (req.uri.path == '/v1/register') {
          req.response.write(jsonEncode({'stored': true, 'duplicate': false}));
        } else {
          final seqs = [for (final e in body['envelopes'] as List) (e as Map)['seq'] as int];
          final retry = seqs.where((s) => (behaviour['retry'] as Set<int>? ?? {}).contains(s)).toList();
          req.response.write(jsonEncode({'stored': seqs.where((s) => !retry.contains(s)).toList(), 'rejected': [], 'retry': retry}));
          (behaviour['retry'] as Set<int>?)?.clear(); // succeed on the next attempt
        }
        await req.response.close();
      });
    });
    tearDown(() async {
      await server.close(force: true);
      await dir.delete(recursive: true);
      behaviour.clear();
    });

    Future<(JsonFileStore, VyanaUploader)> make() async {
      final store = await JsonFileStore.open('${dir.path}/s.json', newDek: newDek, newIid: () => '11111111-1111-4111-8111-111111111111');
      final up = VyanaUploader(baseUrl: Uri.parse('http://127.0.0.1:${server.port}'), token: 't', maxAttempts: 3);
      return (store, up);
    }

    final history = {'heartRate': [for (var i = 0; i < 3; i++) {'startTimeStamp': 1790000000 + i * 1800, 'heartRate': 60 + i}]};

    test('stored containers leave the outbox and advance the watermark', () async {
      final (store, up) = await make();
      final r = await up.syncHistory(store, history, const RingInfo(macAddress: 'AA:BB'));
      expect(r.stored, 2); // hr + ring
      expect(store.pending(), isEmpty);
      expect(store.watermark.last['hr'], (1790000000 + 3600) * 1000);
      up.close();
    });

    test('a retry seq stays queued, then goes out on the next attempt', () async {
      final (store, up) = await make();
      behaviour['retry'] = {1};
      final r = await up.syncHistory(store, history, const RingInfo(macAddress: 'AA:BB'));
      expect(r.attempts, 2);
      expect(store.pending(), isEmpty);
      up.close();
    });

    test('a 503 keeps everything in the outbox and does not advance the watermark', () async {
      final (store, up) = await make();
      behaviour['code'] = 503;
      final r = await up.uploadPending(store);
      expect(r.stored, 0);
      await store.enqueue('hr', [{'t': 5, 'bpm': 60}], (seq) => sealMessage(store.dek, store.iid, 1, seq, 'hr', [{'t': 5, 'bpm': 60}]));
      final r2 = await up.uploadPending(store);
      expect(r2.stored, 0);
      expect(store.pending().length, 1);
      expect(store.watermark.last['hr'], isNull);
      up.close();
    });

    test('seq numbers survive a restart and never repeat', () async {
      final (store, up) = await make();
      behaviour['code'] = 503;
      await up.syncHistory(store, history, const RingInfo(macAddress: 'AA:BB'));
      final reopened = await JsonFileStore.open('${dir.path}/s.json', newDek: newDek, newIid: () => 'x');
      final seqs = reopened.pending().map((p) => p.envelope['seq']).toList();
      expect(seqs, [1, 2]);
      final next = await reopened.enqueue('hr', [{'t': 9, 'bpm': 61}], (seq) async => {'seq': seq});
      expect(next.envelope['seq'], 3);
      up.close();
    });
  });
}
