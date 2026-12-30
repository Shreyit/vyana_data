Throwaway certificates and keys for `plain_mode_test.dart`. No server uses them.

- `server`: the pinned certificate.
- `impostor`: another certificate with the same name.
- `impostor_chain`: a certificate that claims `server` as its issuer and sends `server.pem` along with it.
