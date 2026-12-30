// Certificate pinning for a server that made its own certificate (home setup). The pairing code holds
// the SHA-256 of that certificate, so the phone trusts it and nothing else, whatever the address is.
import 'dart:io';

import 'package:cryptography/dart.dart';

/// SHA-256 of the certificate (DER) as lowercase hex, the `fp` in the pairing code.
String certFingerprint(X509Certificate cert) => const DartSha256()
    .hashSync(cert.der)
    .bytes
    .map((b) => b.toRadixString(16).padLeft(2, '0'))
    .join();

/// An HttpClient that talks only to the server whose certificate has [fingerprint].
///
/// No system roots are trusted, so every certificate goes through badCertificateCallback. That callback
/// may be shown any certificate of the chain the server sent, so the certificate the connection really
/// uses is compared again before the first request byte (and the upload token) is written.
HttpClient pinnedHttpClient(String fingerprint) {
  bool matches(X509Certificate? cert) => cert != null && certFingerprint(cert) == fingerprint;
  final context = SecurityContext(withTrustedRoots: false);
  return HttpClient(context: context)
    ..badCertificateCallback = ((cert, host, port) => matches(cert))
    ..findProxy = ((_) => 'DIRECT')
    ..connectionFactory = (uri, proxyHost, proxyPort) async {
      if (uri.scheme != 'https') throw ArgumentError('a pinned server must use https, got "$uri"');
      final task = await SecureSocket.startConnect(uri.host, uri.port, context: context, onBadCertificate: matches);
      final checked = task.socket.then((socket) {
        if (matches(socket.peerCertificate)) return socket;
        socket.destroy();
        throw const HandshakeException('the server certificate does not match the pairing code');
      });
      return ConnectionTask.fromSocket(checked, task.cancel);
    };
}
