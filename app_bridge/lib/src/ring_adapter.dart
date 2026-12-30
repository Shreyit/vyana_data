// PRANA ring history (vyana_sdk queryDeviceHealthData buckets) → pipeline readings (contract v1.1).
// A 1:1 port of realtime/vyana_rt/ring_adapter.py, checked against its output in test/adapter_test.dart.
//
// Input is the shape the app already holds in RingHistory (as in vyana_app/test/fixtures_real_history.json):
//   {"steps": [...], "sleep": [...], "heartRate": [...], "bloodPressure": [...],
//    "combined": [...], "invasive": [...], "sport": [...]}
//
// Rules:
// - Ring timestamps are epoch seconds (true UTC); readings use epoch ms.
// - 0 means "not measured" and is never sent.
// - combined.heartRate and combined BP are always 0 (they have their own buckets), so they are ignored.
// - Sleep stages: 0xF1 deep, 0xF2 light, 0xF3 rem, 0xF4 awake.
// - Every sync returns the ring's whole buffer, so Watermark drops what was already confirmed. Sleep and
//   steps are re-sent for 2 days; the server upserts, so re-sending replaces rather than duplicates.
import 'dart:convert';

import 'package:cryptography/cryptography.dart';

typedef Reading = Map<String, Object?>;

const sleepStage = {0xF1: 'deep', 0xF2: 'light', 0xF3: 'rem', 0xF4: 'awake'};
const bpMode = {0: 'single', 1: 'monitor', 2: 'inflated'};
const _invasive = {
  'bloodGlucose': ('glucose', 'bloodGlucoseMode'),
  'uricAcid': ('uric_acid', 'uricAcidMode'),
  'bloodKetone': ('ketone', 'bloodKetoneMode'),
  'totalCholesterol': ('total_cholesterol', 'bloodFatMode'),
  'hdlCholesterol': ('hdl', 'bloodFatMode'),
  'ldlCholesterol': ('ldl', 'bloodFatMode'),
  'triglycerides': ('triglycerides', 'bloodFatMode'),
};
const resendWindowMs = 2 * 86400 * 1000;
const maxPerContainer = 500;

int _ms(Object? seconds) => (seconds as num).toInt() * 1000;

/// A real measurement: a number and not the ring's 0 placeholder.
bool present(Object? x) => x is num && x != 0;

int _int(Object? x) => x is num ? x.toInt() : 0;

/// Stable, private ring identifier: HMAC-SHA256(install secret, MAC) → 16 hex chars.
/// The raw MAC never leaves the phone.
Future<String> ringId(String mac, List<int> installSecret) async {
  final mac0 = await Hmac.sha256()
      .calculateMac(utf8.encode(mac.trim().toUpperCase()), secretKey: SecretKey(installSecret));
  return mac0.bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join().substring(0, 16);
}

/// Converts every bucket. Returns (readings by type, skipped counts by reason).
(Map<String, List<Reading>>, Map<String, int>) convert(Map<String, dynamic> history) {
  final out = <String, List<Reading>>{};
  final skipped = <String, int>{};
  void add(String type, Reading r) => (out[type] ??= []).add(r);
  void skip(String reason) => skipped[reason] = (skipped[reason] ?? 0) + 1;
  List<Map<String, dynamic>> bucket(String name) =>
      [for (final r in (history[name] as List? ?? const [])) (r as Map).cast<String, dynamic>()];

  for (final r in bucket('steps')) {
    final start = r['startTimeStamp'], end = r['endTimeStamp'];
    if (!(present(start) && present(end) && (end as num) > (start as num))) {
      skip('steps_bad_interval');
      continue;
    }
    final reading = <String, Object?>{'t': _ms(start), 'count': _int(r['step']), 'dur_s': (end - start).toInt()};
    if (present(r['distance'])) reading['distance_m'] = r['distance'];
    if (present(r['calories'])) reading['kcal'] = r['calories'];
    add('steps', reading);
  }

  for (final r in bucket('heartRate')) {
    if (present(r['heartRate'])) {
      add('hr', {'t': _ms(r['startTimeStamp']), 'bpm': _int(r['heartRate'])});
    } else {
      skip('hr_zero');
    }
  }

  for (final r in bucket('bloodPressure')) {
    if (present(r['systolicBloodPressure']) && present(r['diastolicBloodPressure'])) {
      add('bp', {
        't': _ms(r['startTimeStamp']),
        'sys': _int(r['systolicBloodPressure']),
        'dia': _int(r['diastolicBloodPressure']),
        'mode': bpMode[r['mode']] ?? 'single',
      });
    } else {
      skip('bp_zero');
    }
  }

  for (final r in bucket('combined')) {
    final t = _ms(r['startTimeStamp']);
    for (final (src, type, key) in const [
      ('bloodOxygen', 'spo2', 'pct'),
      ('hrv', 'hrv', 'rmssd_ms'),
      ('respirationRate', 'resp', 'brpm'),
      ('temperature', 'temp', 'celsius'),
    ]) {
      if (present(r[src])) {
        add(type, {'t': t, key: r[src]});
      } else {
        skip('combined_${src}_zero');
      }
    }
    if (present(r['bloodGlucose'])) {
      add('biomarker', {'t': t, 'marker': 'glucose', 'value': r['bloodGlucose'], 'mode': 'estimated'});
    }
  }

  for (final r in bucket('invasive')) {
    final t = _ms(r['startTimeStamp']);
    _invasive.forEach((src, spec) {
      final (marker, modeField) = spec;
      if (present(r[src])) {
        // mode 0 is the ring's own optical estimate; anything else is passed on as unknown.
        final mode = (r[modeField] ?? 0) == 0 ? 'estimated' : 'unknown';
        add('biomarker', {'t': t, 'marker': marker, 'value': r[src], 'mode': mode});
      }
    });
  }

  for (final s in bucket('sleep')) {
    for (final seg in (s['detail'] as List? ?? const [])) {
      final m = (seg as Map).cast<String, dynamic>();
      final stage = sleepStage[m['sleepType']];
      if (stage == null || !present(m['duration'])) {
        skip('sleep_unknown_stage');
        continue;
      }
      final start = (m['startTimeStamp'] as num).toInt();
      add('sleep', {'t': start * 1000, 'end': (start + (m['duration'] as num).toInt()) * 1000, 'stage': stage});
    }
  }

  for (final r in bucket('sport')) {
    final start = r['startTimeStamp'], end = r['endTimeStamp'];
    if (!(present(start) && present(end) && (end as num) > (start as num))) {
      skip('sport_bad_interval');
      continue;
    }
    add('sport', {
      't': _ms(start), 'end': _ms(end), 'sport_type': _int(r['sportType']),
      'steps': r['step'] ?? 0, 'distance_m': r['distance'] ?? 0, 'kcal': r['calories'] ?? 0,
      'hr_avg': r['heartRate'] ?? 0, 'hr_min': r['minimumHeartRate'] ?? 0, 'hr_max': r['maximumHeartRate'] ?? 0,
    });
  }
  return (out, skipped);
}

/// Per-type newest reading time (epoch ms) the server has confirmed. Store it with the outbox.
class Watermark {
  Watermark([Map<String, int>? last]) : last = {...?last};
  final Map<String, int> last;

  Map<String, List<Reading>> filter(Map<String, List<Reading>> readings) {
    final fresh = <String, List<Reading>>{};
    readings.forEach((type, items) {
      var mark = last[type] ?? 0;
      if (type == 'sleep' || type == 'steps') mark -= resendWindowMs;
      final keep = [for (final r in items) if ((r['t'] as int) > mark) r];
      if (keep.isNotEmpty) fresh[type] = keep;
    });
    return fresh;
  }

  void confirm(String type, int newestT) {
    if (newestT > (last[type] ?? 0)) last[type] = newestT;
  }

  Map<String, int> toJson() => last;
  factory Watermark.fromJson(Map<String, dynamic> j) => Watermark(j.map((k, v) => MapEntry(k, (v as num).toInt())));
}

/// (type, readings) chunks of at most [maxPerContainer], types in sorted order, oldest first.
Iterable<(String, List<Reading>)> containers(Map<String, List<Reading>> readings) sync* {
  for (final type in readings.keys.toList()..sort()) {
    final items = [...readings[type]!]..sort((a, b) => (a['t'] as int).compareTo(b['t'] as int));
    for (var i = 0; i < items.length; i += maxPerContainer) {
      yield (type, items.sublist(i, i + maxPerContainer > items.length ? items.length : i + maxPerContainer));
    }
  }
}
