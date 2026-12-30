// Where the bridge sends data, and which server certificate it trusts.
//
// Plain mode: everything comes from the pairing code of the user's own server (BridgeConfig.fromPairingUri),
// scanned in the app or compiled into a test build:
//   flutter run --dart-define=VYANA_PAIRING_URI='vyana://pair?u=...'
//
// Sealed mode: a debug app build gets these from the file realtime/scripts/phone_config.sh writes:
//   flutter run --dart-define-from-file=<vyana_data>/realtime/certs/phone_config.json
// A production build passes only VYANA_INGEST_URL, VYANA_INGEST_TOKEN and VYANA_ORG_PUBLIC_KEY: with no
// VYANA_DEV_CA_PEM, the phone's normal trusted roots verify the server's real certificate.
import 'dart:convert';
import 'dart:io';

import 'uploader.dart';

class BridgeConfig {
  const BridgeConfig({required this.ingestUrl, required this.token, required this.orgPublicKeyB64,
      this.devCaPem = '', this.plain = false, this.certFingerprint = ''});

  /// The QR code from `docker compose run --rm setup pair`:
  ///   vyana://pair?u=<https url>&t=<upload token>&fp=<sha256 of the server certificate>
  /// `fp` is empty for a server with a domain, whose certificate the phone checks the normal way.
  factory BridgeConfig.fromPairingUri(String text) {
    final uri = Uri.tryParse(text.trim());
    if (uri == null || uri.scheme != 'vyana' || uri.host != 'pair') {
      throw const FormatException('not a Vyana pairing code');
    }
    final url = uri.queryParameters['u'] ?? '', token = uri.queryParameters['t'] ?? '';
    final fp = (uri.queryParameters['fp'] ?? '').toLowerCase();
    final server = Uri.tryParse(url);
    if (server == null || server.scheme != 'https' || server.host.isEmpty) {
      throw const FormatException('the pairing code has no https server address');
    }
    if (token.isEmpty) throw const FormatException('the pairing code has no upload token');
    if (fp.isNotEmpty && !RegExp(r'^[0-9a-f]{64}$').hasMatch(fp)) {
      throw const FormatException('the pairing code has a bad certificate fingerprint');
    }
    return BridgeConfig(ingestUrl: url, token: token, orgPublicKeyB64: '', plain: true, certFingerprint: fp);
  }

  /// Values compiled in with --dart-define / --dart-define-from-file. Empty when the build has none,
  /// in which case [isConfigured] is false and the app should keep sharing switched off.
  factory BridgeConfig.fromEnvironment() {
    const pairing = String.fromEnvironment('VYANA_PAIRING_URI');
    if (pairing.isNotEmpty) return BridgeConfig.fromPairingUri(pairing);
    return const BridgeConfig(
      ingestUrl: String.fromEnvironment('VYANA_INGEST_URL'),
      token: String.fromEnvironment('VYANA_INGEST_TOKEN'),
      orgPublicKeyB64: String.fromEnvironment('VYANA_ORG_PUBLIC_KEY'),
      devCaPem: String.fromEnvironment('VYANA_DEV_CA_PEM'),
    );
  }

  /// The same keys, read from phone_config.json (for the replay CLI and tests).
  factory BridgeConfig.fromJson(Map<String, dynamic> j) => BridgeConfig(
        ingestUrl: j['VYANA_INGEST_URL'] as String? ?? '',
        token: j['VYANA_INGEST_TOKEN'] as String? ?? '',
        orgPublicKeyB64: j['VYANA_ORG_PUBLIC_KEY'] as String? ?? '',
        devCaPem: j['VYANA_DEV_CA_PEM'] as String? ?? '',
      );

  final String ingestUrl, token, orgPublicKeyB64, devCaPem, certFingerprint;
  final bool plain;

  bool get isConfigured => ingestUrl.isNotEmpty && token.isNotEmpty && (plain || orgPublicKeyB64.isNotEmpty);

  List<int> get orgPublicKey => base64.decode(orgPublicKeyB64.trim());

  Uri get baseUrl {
    final uri = Uri.parse(ingestUrl);
    // In plain mode HTTPS is the only protection; in sealed mode it still protects the token and metadata.
    if (uri.scheme != 'https') throw ArgumentError('VYANA_INGEST_URL must be https, got "$ingestUrl"');
    return uri;
  }

  /// With a dev CA, trust only that CA (not the system roots), so the dev build talks to our test
  /// server and nothing else. Without one, null: HttpClient uses the platform's trusted roots.
  SecurityContext? securityContext() {
    if (devCaPem.trim().isEmpty) return null;
    return SecurityContext(withTrustedRoots: false)..setTrustedCertificatesBytes(utf8.encode(devCaPem));
  }

  VyanaUploader uploader() => VyanaUploader(
      baseUrl: baseUrl, token: token, context: securityContext(), plain: plain, certFingerprint: certFingerprint);
}
