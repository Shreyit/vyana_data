"""First-time setup and phone pairing, run in a one-shot container so the host needs only Docker.

    docker compose run --rm setup                       # home computer: writes .env and the certificate
    docker compose run --rm setup --domain example.com  # cloud server with a domain (Let's Encrypt)
    docker compose run --rm setup pair                  # shows the QR code the phone scans

Safe to repeat: existing secrets and the certificate are kept. `--force` replaces them, and then
every phone has to be paired again.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import ipaddress
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(os.environ.get("VYANA_SETUP_DIR", "."))
SERVICE_UID = 10001   # the `vyana` user in the Dockerfile; it must read the TLS key and write the lake
CERT_YEARS = 10
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")
# The leading letter keeps NATS from reading a password such as 12e5... as a number.
SECRETS = {
    "VYANA_INGEST_TOKEN": lambda: secrets.token_urlsafe(32),
    "VYANA_NATS_PASSWORD": lambda: "n" + secrets.token_hex(24),
    "VYANA_MQTT_PASSWORD": lambda: "m" + secrets.token_hex(24),
    "VYANA_GRAFANA_PASSWORD": lambda: "g" + secrets.token_hex(12),
}


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if re.match(r"^[A-Z_]+=", line))
    return {key: value.strip() for key, value in pairs}


def write_env(path: Path, template: Path, values: dict[str, str]) -> None:
    """Set the values and leave every other line, including comments and the user's own settings."""
    left = dict(values)
    lines = []
    for line in (path if path.exists() else template).read_text().splitlines():
        key = line.split("=", 1)[0]
        lines.append(f"{key}={left.pop(key)}" if "=" in line and key in left else line)
    lines += [f"{key}={value}" for key, value in left.items()]
    write_private(path, "\n".join(lines).encode() + b"\n")


def write_private(path: Path, data: bytes) -> None:
    """Readable only by the owner of the project folder, and complete or not written at all."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    give(tmp)
    tmp.replace(path)


def give(path: Path, mode: int = 0o600, uid: int | None = None, gid: int | None = None) -> None:
    """Setup runs as root in a container: hand the file to the person who owns the folder."""
    owner = ROOT.stat()
    try:
        os.chown(path, owner.st_uid if uid is None else uid, owner.st_gid if gid is None else gid)
    except PermissionError:   # not root (tests), or a file system without owners (Windows)
        pass
    os.chmod(path, mode)


def make_certificate(cert_path: Path, key_path: Path) -> None:
    """Self-signed. Phones pin its fingerprint, so the names and the address in it do not matter."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Vyana server")])
    now = datetime.now(timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365 * CERT_YEARS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"), x509.DNSName("ingest"), x509.DNSName("nats"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
        .sign(key, hashes.SHA256()))
    write_private(key_path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    give(key_path, 0o640, gid=SERVICE_UID)
    pem = cert.public_bytes(serialization.Encoding.PEM)
    for path in (cert_path, cert_path.with_name("ca.pem")):   # ca.pem: what curl and the test tools trust
        write_private(path, pem)
        give(path, 0o644)


def fingerprint(cert_path: Path) -> str:
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def valid_host(host: str) -> str:
    if not HOST_RE.match(host):
        raise SystemExit(f"not a host name or IPv4 address: {host!r} (leave out https:// and the port)")
    return host


def init(args) -> None:
    env_path, certs = ROOT / ".env", ROOT / "certs"
    env = read_env(env_path)
    mode = args.mode or env.get("VYANA_MODE") or "plain"
    if env.get("VYANA_MODE") and env["VYANA_MODE"] != mode:
        raise SystemExit(f"this server was set up in {env['VYANA_MODE']} mode. One server keeps one mode: use a "
                         "separate folder (and `docker compose -p <name>`) for the other.")
    values = {"VYANA_MODE": mode}
    if args.host:
        values["VYANA_HOST"] = valid_host(args.host)
    if args.domain is not None:
        values["VYANA_DOMAIN"] = valid_host(args.domain) if args.domain else ""
    domain = values.get("VYANA_DOMAIN", env.get("VYANA_DOMAIN", ""))
    values["COMPOSE_PROFILES"] = ",".join(["domain" if domain else "local"] + (["sealed"] if mode == "sealed" else []))
    created = [key for key in SECRETS if args.force or not env.get(key)]
    values |= {key: SECRETS[key]() for key in created}
    write_env(env_path, ROOT / ".env.example", values)

    certs.mkdir(exist_ok=True)
    give(certs, 0o755)
    lake = ROOT / "lake"   # written by the services; the owner reads it through the group, for dbt
    lake.mkdir(exist_ok=True)
    give(lake, 0o2770, uid=SERVICE_UID)
    cert, key = certs / "server.pem", certs / "server.key"
    new_cert = args.force or not (cert.exists() and key.exists())
    if new_cert:
        make_certificate(cert, key)
        if (certs / "ca.key").exists():   # from scripts/dev_certs.sh; it no longer matches ca.pem
            (certs / "ca.key").rename(certs / "ca.key.old")

    print(f"Settings: .env ({'created ' + ', '.join(created) if created else 'secrets kept'})")
    print(f"Certificate: certs/server.pem ({'created' if new_cert else 'kept'})")
    if args.force and env.get("VYANA_GRAFANA_PASSWORD"):
        print("Grafana keeps its old password until you run:\n"
              "  docker compose exec grafana grafana cli admin reset-admin-password <VYANA_GRAFANA_PASSWORD from .env>")
    print("\nNext:\n  docker compose up -d\n  docker compose run --rm setup pair")


def pairing_uri(env: dict[str, str], host: str | None, cert_path: Path) -> str:
    """vyana://pair?u=<https url>&t=<token>&fp=<sha256 of the certificate>. With a domain, fp is empty
    and the phone checks the certificate the normal way."""
    if env.get("VYANA_DOMAIN"):
        url, fp = f"https://{env['VYANA_DOMAIN']}", ""
    else:
        url, fp = f"https://{valid_host(host or '')}:8443", fingerprint(cert_path)
    return "vyana://pair?" + urlencode({"u": url, "t": env["VYANA_INGEST_TOKEN"], "fp": fp})


def pair(args) -> None:
    import segno

    env_path = ROOT / ".env"
    env = read_env(env_path)
    if not env.get("VYANA_INGEST_TOKEN"):
        raise SystemExit("not set up yet. Run: docker compose run --rm setup")
    if env.get("VYANA_MODE") != "plain":
        raise SystemExit("pairing is for plain mode. For sealed mode see scripts/phone_config.sh")
    host = args.host or env.get("VYANA_HOST")
    if not env.get("VYANA_DOMAIN"):
        if not host and sys.stdin.isatty():
            host = input("This computer's address on your network (for example 192.168.1.20): ").strip()
        if not host:
            raise SystemExit("add this computer's address: docker compose run --rm setup pair --host 192.168.1.20\n"
                             "Find it with: Mac `ipconfig getifaddr en0`, Linux `hostname -I`, Windows `ipconfig`")
        if host != env.get("VYANA_HOST"):
            write_env(env_path, ROOT / ".env.example", {"VYANA_HOST": valid_host(host)})
    uri = pairing_uri(env, host, ROOT / "certs" / "server.pem")
    qr = segno.make(uri, error="m")
    qr.terminal(compact=True)
    png = io.BytesIO()
    qr.save(png, kind="png", scale=8)
    write_private(ROOT / "pairing.png", png.getvalue())
    print(f"Scan this in the Vyana app, or open pairing.png.\n\n{uri}\n\n"
          "Treat the code like a password: anyone who has it can send readings to this server.\n"
          "Delete pairing.png when your phones are paired.")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="setup", description="Set up this Vyana server, or pair a phone with it.")
    p.add_argument("command", nargs="?", choices=["init", "pair"], default="init")
    p.add_argument("--force", action="store_true", help="replace every secret and the certificate")
    p.add_argument("--mode", choices=["plain", "sealed"], help="fixed at first setup (default: plain)")
    p.add_argument("--domain", help="public domain name of this server; empty to go back to a home setup")
    p.add_argument("--host", help="this computer's address on your network, for the pairing code")
    args = p.parse_args(argv)
    pair(args) if args.command == "pair" else init(args)


if __name__ == "__main__":
    main()
