// HTTPS uploader: register once, then send the outbox in batches and keep only what the server has not
// confirmed. Uses dart:io HttpClient, like the app (no extra networking packages).
//
// Server API (realtime/vyana_rt/ingest.py):
//   POST /v1/register  registration JSON                      → {"stored": true, "duplicate": bool}
//                      (sealed mode only; a plain-mode server answers 404)
//   POST /v1/batch     {"iid", "envelopes": [≤200]}            → {"stored": [seq], "rejected": [...], "retry": [seq]}
//   Any non-200 (401, 403 revoked, 413, 503, network error) → keep everything and try again later.
import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'pinning.dart';
import 'ring_adapter.dart';
import 'sealer.dart';
import 'store.dart';

const maxEnvelopesPerBatch = 200;

/// Ring and phone details sent with every sync. The MAC is only used to derive ring_id on the phone.
class RingInfo {
  const RingInfo({required this.macAddress, this.deviceType = 'ring', this.firmware = '', this.battery,
      this.platform = '', this.appVersion = '', this.sdkVersion = '', this.tz = '', this.tzOffsetMin});
  final String macAddress;
  final String deviceType, firmware, platform, appVersion, sdkVersion, tz;
  final int? battery, tzOffsetMin;
}

class UploadResult {
  int containers = 0, stored = 0, rejected = 0, attempts = 0;
  int pending = 0;
  int readingsInBuffer = 0, readingsSent = 0;
  Map<String, int> sentByType = {}, skippedOnPhone = {};
  String? lastError;

  Map<String, Object?> toJson() => {
        'readings_in_ring_buffer': readingsInBuffer, 'readings_sent': readingsSent, 'sent_by_type': sentByType,
        'skipped_on_phone': skippedOnPhone, 'containers': containers, 'stored': stored,
        'rejected_by_ingest': rejected, 'still_pending': pending, 'attempts': attempts,
        if (lastError != null) 'last_error': lastError,
      };
}

class VyanaUploader {
  VyanaUploader({required this.baseUrl, required this.token, SecurityContext? context,
      this.maxAttempts = 3, this.timeout = const Duration(seconds: 30), this.plain = false, String certFingerprint = ''})
      : _http = (certFingerprint.isEmpty ? HttpClient(context: context) : pinnedHttpClient(certFingerprint))
          ..connectionTimeout = const Duration(seconds: 10);

  final Uri baseUrl;
  final String token;
  final int maxAttempts;
  final Duration timeout;

  /// Plain mode: no registration, readable containers over HTTPS. Must match the server's mode.
  final bool plain;
  final HttpClient _http;

  void close() => _http.close(force: true);

  Future<(int, Map<String, dynamic>?)> _post(String path, Object body) async {
    final req = await _http.postUrl(baseUrl.resolve(path)).timeout(timeout);
    req.headers
      ..contentType = ContentType.json
      ..set(HttpHeaders.authorizationHeader, 'Bearer $token');
    req.add(utf8.encode(jsonEncode(body)));
    final resp = await req.close().timeout(timeout);
    final text = await resp.transform(utf8.decoder).join();
    Map<String, dynamic>? json;
    try {
      json = jsonDecode(text) as Map<String, dynamic>;
    } on FormatException {
      json = null;
    }
    return (resp.statusCode, json);
  }

  /// Sealed mode: sends the wrapped device key once. Does nothing in plain mode. Safe to call on every sync.
  Future<void> registerIfNeeded(BridgeStore store, List<int> orgPublicKey) async {
    if (plain || store.registered) return;
    final reg = await wrapDek(store.dek, orgPublicKey, store.iid, store.kv, 'dev-1', consent: store.consent);
    final (code, body) = await _post('/v1/register', reg);
    if (code != 200 || body?['stored'] != true) {
      throw HttpException('registration not stored (HTTP $code)');
    }
    store.registered = true;
    await store.save();
  }

  /// Call after every ring sync with the RingHistory buckets.
  Future<UploadResult> syncHistory(BridgeStore store, Map<String, dynamic> history, RingInfo info) async {
    final result = UploadResult();
    final (readings, skipped) = convert(history);
    result.readingsInBuffer = readings.values.fold(0, (n, l) => n + l.length);
    result.skippedOnPhone = skipped;
    final fresh = store.watermark.filter(readings);
    fresh['ring'] = [
      {
        't': DateTime.now().millisecondsSinceEpoch, 'ring_id': await ringId(info.macAddress, store.dek),
        'device_type': info.deviceType, 'firmware': info.firmware, 'battery': info.battery,
        'platform': info.platform, 'app_version': info.appVersion, 'sdk_version': info.sdkVersion,
        'tz': info.tz, 'tz_offset_min': info.tzOffsetMin,
      }
    ];
    result.sentByType = {for (final k in (fresh.keys.toList()..sort())) k: fresh[k]!.length};
    result.readingsSent = result.sentByType.values.fold(0, (a, b) => a + b);
    for (final (type, items) in containers(fresh)) {
      await store.enqueue(type, items, (seq) async =>
          plain ? plainMessage(store.iid, seq, type, items) : await sealMessage(store.dek, store.iid, store.kv, seq, type, items));
      result.containers++;
    }
    return uploadPending(store, result);
  }

  /// Sends whatever is in the outbox. Never throws for network trouble: unsent containers stay queued.
  Future<UploadResult> uploadPending(BridgeStore store, [UploadResult? into]) async {
    final result = into ?? UploadResult();
    for (var attempt = 0; attempt < maxAttempts; attempt++) {
      final queue = store.pending();
      if (queue.isEmpty) break;
      result.attempts++;
      var retryLater = false;
      for (var i = 0; i < queue.length; i += maxEnvelopesPerBatch) {
        final chunk = queue.sublist(i, (i + maxEnvelopesPerBatch).clamp(0, queue.length));
        try {
          final (code, body) =
              await _post('/v1/batch', {'iid': store.iid, 'envelopes': [for (final p in chunk) p.envelope]});
          if (code != 200 || body == null) {
            result.lastError = 'HTTP $code${body?['error'] == null ? '' : ' (${body!['error']})'}';
            retryLater = true;
            break;
          }
          final stored = (body['stored'] as List).cast<int>();
          final rejected = [for (final r in body['rejected'] as List) (r as Map)['seq']].whereType<int>().toList();
          await store.confirm(stored);
          await store.drop(rejected); // malformed on our side; resending would never succeed
          result.stored += stored.length;
          result.rejected += rejected.length;
          if ((body['retry'] as List).isNotEmpty) retryLater = true;
        } on Exception catch (e) {
          result.lastError = e.toString();
          retryLater = true;
          break;
        }
      }
      if (!retryLater) break;
      if (attempt + 1 < maxAttempts) await Future<void>.delayed(Duration(milliseconds: 500 * (1 << attempt)));
    }
    result.pending = store.pending().length;
    return result;
  }
}
