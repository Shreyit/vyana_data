import 'package:test/test.dart';
import 'package:vyana_bridge/vyana_bridge.dart';

void main() {
  test('an empty build is not configured, so sharing stays off', () {
    const config = BridgeConfig(ingestUrl: '', token: '', orgPublicKeyB64: '');
    expect(config.isConfigured, isFalse);
  });

  test('reads phone_config.json keys', () {
    final config = BridgeConfig.fromJson({
      'VYANA_INGEST_URL': 'https://10.0.0.5:8443',
      'VYANA_INGEST_TOKEN': 'phone-dev',
      'VYANA_ORG_PUBLIC_KEY': 'AAAA',
    });
    expect(config.isConfigured, isTrue);
    expect(config.baseUrl.port, 8443);
    expect(config.securityContext(), isNull, reason: 'no dev CA: use the platform trusted roots');
  });

  test('refuses plain http', () {
    const config = BridgeConfig(ingestUrl: 'http://10.0.0.5:8443', token: 't', orgPublicKeyB64: 'AAAA');
    expect(() => config.baseUrl, throwsArgumentError);
  });
}
