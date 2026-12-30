import 'dart:convert';
import 'dart:io';

import 'package:test/test.dart';
import 'package:vyana_bridge/vyana_bridge.dart';

final fixturePath = Platform.environment['VYANA_FIXTURE'] ?? '../../vyana_app/test/fixtures_real_history.json';

void main() {
  final history = jsonDecode(File(fixturePath).readAsStringSync()) as Map<String, dynamic>;
  final golden = jsonDecode(File('test/golden/expected_readings.json').readAsStringSync()) as Map<String, dynamic>;

  test('convert() matches the Python adapter exactly on the real ring capture', () {
    final (readings, skipped) = convert(history);
    expect(jsonDecode(jsonEncode(readings)), equals(golden['readings']));
    expect(skipped, equals(golden['skipped']));
  });

  test('ringId() matches the Python HMAC', () async {
    expect(await ringId('AA:BB:CC:DD:EE:01', List<int>.generate(32, (i) => i)), golden['ring_id']);
    expect(await ringId('aa:bb:cc:dd:ee:01 ', List<int>.generate(32, (i) => i)), golden['ring_id']);
  });

  test('zeros are never sent', () {
    final (readings, skipped) = convert({
      'heartRate': [{'startTimeStamp': 1790000000, 'heartRate': 0}],
      'combined': [{'startTimeStamp': 1790000000, 'bloodOxygen': 0, 'hrv': 0, 'respirationRate': 0, 'temperature': 0}],
    });
    expect(readings, isEmpty);
    expect(skipped['hr_zero'], 1);
  });

  test('after confirming everything, a re-sync sends only the 2-day sleep/steps window', () {
    final (readings, _) = convert(history);
    final w = Watermark();
    for (final (type, items) in containers(readings)) {
      w.confirm(type, items.map((r) => r['t'] as int).reduce((a, b) => a > b ? a : b));
    }
    final again = w.filter(readings);
    expect(again.keys.toSet(), {'sleep', 'steps'});
    expect(again['steps']!.length, 26);
    expect(again['sleep']!.length, 78);
  });

  test('containers hold at most 500 readings, sorted by time', () {
    final (readings, _) = convert(history);
    final chunks = containers(readings).toList();
    expect(chunks.every((c) => c.$2.length <= maxPerContainer), isTrue);
    final sleep = chunks.where((c) => c.$1 == 'sleep').expand((c) => c.$2).map((r) => r['t'] as int).toList();
    expect(sleep, orderedEquals([...sleep]..sort()));
  });
}
