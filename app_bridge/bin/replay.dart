// Dart equivalent of `vyana-replay`: upload a real ring history through HTTPS ingest, as the app will.
//   dart run bin/replay.dart ../../vyana_app/test/fixtures_real_history.json --name dart1
//   dart run bin/replay.dart FILE --pair 'vyana://pair?u=...'   # plain mode, as a paired phone
//   dart run bin/replay.dart FILE --config ../realtime/certs/phone_config.json   # exactly what a phone build uses
import 'dart:convert';
import 'dart:io';

import 'package:vyana_bridge/vyana_bridge.dart';

String _uuid4() {
  final b = randomBytes(16);
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  final h = b.map((x) => x.toRadixString(16).padLeft(2, '0')).join();
  return '${h.substring(0, 8)}-${h.substring(8, 12)}-${h.substring(12, 16)}-${h.substring(16, 20)}-${h.substring(20)}';
}

Future<void> main(List<String> argv) async {
  String opt(String name, String fallback) {
    final i = argv.indexOf('--$name');
    return i >= 0 && i + 1 < argv.length ? argv[i + 1] : fallback;
  }

  final positional = [for (var i = 0; i < argv.length; i++) if (!argv[i].startsWith('--') && (i == 0 || !argv[i - 1].startsWith('--'))) argv[i]];
  if (positional.isEmpty) {
    stderr.writeln('usage: dart run bin/replay.dart <history.json> [--name N] [--pair URI] [--config phone_config.json] [--url U] [--ca PEM] [--org-pub B64FILE] [--token T] [--mac MAC]');
    exit(2);
  }
  final history = jsonDecode(await File(positional.first).readAsString()) as Map<String, dynamic>;
  final store = await JsonFileStore.open('.replay_dart/${opt('name', 'dart1')}.json', newDek: newDek, newIid: _uuid4);
  final configPath = opt('config', '');
  final BridgeConfig config;
  if (opt('pair', '').isNotEmpty) {
    config = BridgeConfig.fromPairingUri(opt('pair', ''));
  } else if (configPath.isNotEmpty) {
    config = BridgeConfig.fromJson(jsonDecode(await File(configPath).readAsString()) as Map<String, dynamic>);
  } else {
    config = BridgeConfig(
        ingestUrl: opt('url', 'https://localhost:8443'), token: opt('token', 'phone-dev'),
        orgPublicKeyB64: await File(opt('org-pub', '../crypto_poc/dev_keys/org_dev_public.b64')).readAsString(),
        devCaPem: await File(opt('ca', '../realtime/certs/ca.pem')).readAsString());
  }
  final uploader = config.uploader();
  final orgPub = config.orgPublicKey;
  try {
    final wasRegistered = store.registered;
    await uploader.registerIfNeeded(store, orgPub);
    final offset = DateTime.now().timeZoneOffset.inMinutes;
    final result = await uploader.syncHistory(store, history, RingInfo(
        macAddress: opt('mac', 'AA:BB:CC:DD:EE:03'), firmware: '2.14', battery: 80, platform: Platform.operatingSystem,
        appVersion: 'bridge-replay', sdkVersion: '0.2.7', tz: opt('tz', 'Asia/Kolkata'), tzOffsetMin: offset == 0 ? 330 : offset));
    print(const JsonEncoder.withIndent('  ').convert({'iid': store.iid, 'registered_now': !wasRegistered && store.registered, ...result.toJson()}));
  } finally {
    uploader.close();
  }
}
