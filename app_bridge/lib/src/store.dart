// Phone-side state for the bridge: install identity, device key, sequence numbers, watermark and the
// outbox of sealed containers waiting for the server's confirmation.
//
// Rule: a seq is allocated and saved together with its sealed container BEFORE any network call, so a
// crash can never reuse a seq or lose a container. Next to each container the outbox holds its newest
// reading time. In sealed mode the containers are encrypted. In plain mode they are readable until the
// server confirms them, so in the app this table needs the same protection as the local ring history.
//
// In the app, back this with Drift (bump the schema version) and keep the device key in
// flutter_secure_storage (iOS accessibility `first_unlock`, so background syncs can read it):
//
//   CREATE TABLE sync_state  (key TEXT PRIMARY KEY, value TEXT NOT NULL);
//     -- iid, kv, next_seq, registered, consent, watermark (JSON)
//   CREATE TABLE sync_outbox (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, newest_t INTEGER NOT NULL,
//                             envelope TEXT NOT NULL, created_at INTEGER NOT NULL,
//                             attempts INTEGER NOT NULL DEFAULT 0);
import 'dart:convert';
import 'dart:io';

import 'ring_adapter.dart';

class PendingEnvelope {
  PendingEnvelope(this.type, this.newestT, this.envelope);
  final String type;
  final int newestT; // newest reading time inside, to advance the watermark once confirmed
  final Map<String, Object?> envelope;

  Map<String, Object?> toJson() => {'type': type, 'newest_t': newestT, 'envelope': envelope};
  factory PendingEnvelope.fromJson(Map<String, dynamic> j) => PendingEnvelope(
      j['type'] as String, (j['newest_t'] as num).toInt(), (j['envelope'] as Map).cast<String, Object?>());
}

abstract class BridgeStore {
  String get iid;
  int get kv;
  List<int> get dek;
  List<String> get consent;
  bool get registered;
  set registered(bool value);
  Watermark get watermark;

  /// Seals with the next seq and persists both in one step. Returns the stored container.
  Future<PendingEnvelope> enqueue(String type, List<Reading> readings,
      Future<Map<String, Object>> Function(int seq) seal);
  List<PendingEnvelope> pending();
  Future<void> confirm(Iterable<int> seqs); // stored by the server: remove and advance the watermark
  Future<void> drop(Iterable<int> seqs); // rejected by the server: remove without advancing
  Future<void> save();
}

/// JSON-file store for the CLI and tests (temp file + rename, so a crash never leaves half a file).
class JsonFileStore implements BridgeStore {
  JsonFileStore._(this._file, this._state);

  final File _file;
  final Map<String, dynamic> _state;

  static Future<JsonFileStore> open(String path, {required List<int> Function() newDek,
      required String Function() newIid, List<String> consent = const ['core', 'ai_local']}) async {
    final file = File(path);
    if (await file.exists()) {
      return JsonFileStore._(file, jsonDecode(await file.readAsString()) as Map<String, dynamic>);
    }
    final store = JsonFileStore._(file, {
      'iid': newIid(), 'kv': 1, 'dek': base64.encode(newDek()), 'next_seq': 1, 'registered': false,
      'consent': consent, 'watermark': <String, int>{}, 'outbox': <String, dynamic>{},
    });
    await store.save();
    return store;
  }

  @override
  String get iid => _state['iid'] as String;
  @override
  int get kv => (_state['kv'] as num).toInt();
  @override
  List<int> get dek => base64.decode(_state['dek'] as String);
  @override
  List<String> get consent => (_state['consent'] as List).cast<String>();
  @override
  bool get registered => _state['registered'] as bool;
  @override
  set registered(bool value) => _state['registered'] = value;
  @override
  Watermark get watermark => _watermark ??= Watermark.fromJson((_state['watermark'] as Map).cast<String, dynamic>());
  Watermark? _watermark;

  Map<String, dynamic> get _outbox => (_state['outbox'] as Map).cast<String, dynamic>();

  @override
  Future<PendingEnvelope> enqueue(String type, List<Reading> readings,
      Future<Map<String, Object>> Function(int seq) seal) async {
    final seq = (_state['next_seq'] as num).toInt();
    final newest = readings.map((r) => r['t'] as int).reduce((a, b) => a > b ? a : b);
    final item = PendingEnvelope(type, newest, await seal(seq));
    final outbox = _outbox..['$seq'] = item.toJson();
    _state['outbox'] = outbox;
    _state['next_seq'] = seq + 1;
    await save();
    return item;
  }

  @override
  List<PendingEnvelope> pending() {
    final items = _outbox.entries.toList()..sort((a, b) => int.parse(a.key).compareTo(int.parse(b.key)));
    return [for (final e in items) PendingEnvelope.fromJson((e.value as Map).cast<String, dynamic>())];
  }

  @override
  Future<void> confirm(Iterable<int> seqs) async {
    final outbox = _outbox;
    for (final seq in seqs) {
      final raw = outbox.remove('$seq');
      if (raw == null) continue;
      final item = PendingEnvelope.fromJson((raw as Map).cast<String, dynamic>());
      if (item.type != 'ring') watermark.confirm(item.type, item.newestT);
    }
    _state['outbox'] = outbox;
    await save();
  }

  @override
  Future<void> drop(Iterable<int> seqs) async {
    final outbox = _outbox;
    for (final seq in seqs) {
      outbox.remove('$seq');
    }
    _state['outbox'] = outbox;
    await save();
  }

  @override
  Future<void> save() async {
    if (_watermark != null) _state['watermark'] = _watermark!.toJson();
    await _file.parent.create(recursive: true);
    final tmp = File('${_file.path}.tmp');
    await tmp.writeAsString(const JsonEncoder.withIndent('  ').convert(_state), flush: true);
    await tmp.rename(_file.path);
  }
}
