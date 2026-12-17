# Small task: dev TLS certificates script

Create exactly one file: `/Users/shreyitsinha/code/vyana_data/realtime/scripts/dev_certs.sh` (bash, `set -euo pipefail`, executable). Do not edit any other file.

It uses `openssl` (macOS LibreSSL or OpenSSL 3, so it must work with both) to create, in `realtime/certs/` (resolve the path relative to the script's own location):

- `ca.key` and `ca.pem`: a dev CA, EC P-256, valid 825 days, CN "Vyana Dev CA".
- `server.key` and `server.pem`: a server cert signed by that CA, EC P-256, valid 825 days, CN "localhost", with subjectAltName `DNS:localhost, DNS:nats, IP:127.0.0.1`, extendedKeyUsage serverAuth.

Behaviour:

- If `certs/ca.pem` already exists, print "certs exist" and exit 0, unless `--force` is passed.
- Run `chmod 600` on the key files and `chmod 644` on the pem files (the NATS container must read `server.key`, so also make `server.key` 644 and print a warning that this is dev only).
- At the end, verify with `openssl verify -CAfile ca.pem server.pem` and print the SANs.

Run it once to check it works. Reply "DONE" when finished.
