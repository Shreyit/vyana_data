"""Setup and pairing: generated secrets, idempotence, the pairing URI and the certificate pin."""

from __future__ import annotations

import shutil
import socket
import ssl
import stat
import threading
from pathlib import Path

import pytest

from vyana_rt import replay, setup

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


@pytest.fixture
def server(tmp_path, monkeypatch):
    shutil.copy(EXAMPLE, tmp_path / ".env.example")
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    return tmp_path


def test_setup_fills_every_secret_and_is_idempotent(server):
    setup.main([])
    env = setup.read_env(server / ".env")
    assert all(len(env[key]) >= 25 for key in setup.SECRETS)
    assert len({env[key] for key in setup.SECRETS}) == len(setup.SECRETS)
    assert (env["VYANA_MODE"], env["COMPOSE_PROFILES"], env["VYANA_BIND"]) == ("plain", "local", "0.0.0.0")
    assert stat.S_IMODE((server / ".env").stat().st_mode) == 0o600
    before = [(server / f).read_bytes() for f in (".env", "certs/server.pem", "certs/server.key")]
    setup.main([])
    assert before == [(server / f).read_bytes() for f in (".env", "certs/server.pem", "certs/server.key")]


def test_force_replaces_secrets_but_keeps_the_users_settings(server):
    setup.main([])
    old, fp = setup.read_env(server / ".env"), setup.fingerprint(server / "certs/server.pem")
    text = (server / ".env").read_text().replace("VYANA_BIND=0.0.0.0", "VYANA_BIND=127.0.0.1") + "MY_NOTE=keep\n"
    (server / ".env").write_text(text)
    setup.main(["--force"])
    new = setup.read_env(server / ".env")
    assert all(new[key] != old[key] for key in setup.SECRETS)
    assert (new["VYANA_BIND"], new["MY_NOTE"]) == ("127.0.0.1", "keep")
    assert setup.fingerprint(server / "certs/server.pem") != fp


def test_mode_is_fixed_at_first_setup(server):
    setup.main(["--mode", "sealed"])
    assert setup.read_env(server / ".env")["COMPOSE_PROFILES"] == "local,sealed"
    setup.main([])
    with pytest.raises(SystemExit):
        setup.main(["--mode", "plain", "--force"])


def test_pairing_code_round_trip(server):
    setup.main([])
    with pytest.raises(SystemExit):
        setup.main(["pair", "--host", "https://192.168.1.20"])
    setup.main(["pair", "--host", "192.168.1.20"])
    env = setup.read_env(server / ".env")
    assert env["VYANA_HOST"] == "192.168.1.20"
    uri = setup.pairing_uri(env, env["VYANA_HOST"], server / "certs/server.pem")
    assert replay.parse_pairing_uri(uri) == ("https://192.168.1.20:8443", env["VYANA_INGEST_TOKEN"],
                                             setup.fingerprint(server / "certs/server.pem"))
    assert (server / "pairing.png").read_bytes().startswith(b"\x89PNG")
    assert stat.S_IMODE((server / "pairing.png").stat().st_mode) == 0o600


def test_domain_pairing_has_no_pin(server):
    setup.main(["--domain", "ring.example.com"])
    env = setup.read_env(server / ".env")
    assert env["COMPOSE_PROFILES"] == "domain"
    uri = setup.pairing_uri(env, None, server / "certs/server.pem")
    assert replay.parse_pairing_uri(uri) == ("https://ring.example.com", env["VYANA_INGEST_TOKEN"], "")


@pytest.mark.parametrize("uri", ["https://x/?u=https://a&t=b", "vyana://pair?u=http://a&t=b",
                                 "vyana://pair?u=https://a&t=", "vyana://pair?u=https://a&t=b&fp=abc"])
def test_bad_pairing_codes_are_refused(uri):
    with pytest.raises(SystemExit):
        replay.parse_pairing_uri(uri)


def test_python_client_pins_the_certificate(server):
    setup.main([])
    pem, key = server / "certs/server.pem", server / "certs/server.key"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key)
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                raw, _ = listener.accept()
            except OSError:
                return
            try:
                context.wrap_socket(raw, server_side=True).close()
            except OSError:
                pass

    threading.Thread(target=serve, daemon=True).start()
    host, port = listener.getsockname()
    url = f"https://{host}:{port}"
    try:
        with pytest.raises(SystemExit):
            replay.pinned_context(url, "0" * 64)
        pinned = replay.pinned_context(url, setup.fingerprint(pem))
        with socket.create_connection((host, port)) as raw, pinned.wrap_socket(raw, server_hostname="other.name") as tls:
            assert tls.version() == "TLSv1.3"
        setup.main(["--force"])   # a different certificate with the same name
        context.load_cert_chain(pem, key)
        with socket.create_connection((host, port)) as raw, pytest.raises(ssl.SSLCertVerificationError):
            pinned.wrap_socket(raw, server_hostname=host)
    finally:
        listener.close()
