"""The client only talks HTTPS, to a server whose certificate it trusts, and never follows redirects."""

import http.server
import io
import json
import ssl
import subprocess
import threading
import urllib.error
from pathlib import Path

import pytest

from swint import cli, client, connect, login

MAKE_CERT = Path(__file__).resolve().parents[2] / "scripts" / "make-cert.sh"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, self.headers["Authorization"]))
        if self.server.redirect:
            self.send_response(302)
            self.send_header("Location", self.server.redirect)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"accepted": 0}')

    def log_message(self, *a):
        pass


@pytest.fixture
def server(tmp_path):
    subprocess.run([str(MAKE_CERT), "127.0.0.1", str(tmp_path / "tls")], check=True)
    s = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    s.seen, s.redirect = [], None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "tls" / "server.crt", tmp_path / "tls" / "server.key")
    s.socket = ctx.wrap_socket(s.socket, server_side=True)
    s.ca = (tmp_path / "tls" / "ca.crt").read_text()
    s.url = f"https://127.0.0.1:{s.server_port}"
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def post(url, ca):
    t = client.Transport(url, "swint_test_key", interval=0.01, ca=ca)
    try:
        return t.post({})
    finally:
        t.close()


def test_trusted_server(server):
    assert post(server.url, server.ca) == {"accepted": 0}
    assert server.seen == [("/v1/ingest", "Bearer swint_test_key")]


def test_a_newer_client_is_told_once(server, monkeypatch):
    said = []
    t = client.Transport(server.url, "swint_test_key", interval=0.01, ca=server.ca, tell=said.append)
    assert t.ask("/v1/swarms/find", {"name": "x"}) == {"accepted": 0} and server.seen[-1][0] == "/v1/swarms/find"
    monkeypatch.setattr("swint.__version__", "0.1.0.dev2")
    for reply in (
        {},
        {"client": "0.0.9"},
        {"client": "0.1.0.dev2"},
        {"client": "0.1.0.dev1"},
        {"client": "9.x"},
        {"client": "9.0\x1b[31m"},
        {"client": 9},
    ):
        t._compare(reply)
    assert said == []
    t._compare({"client": "0.1.0"})
    t._compare({"client": "0.1.0"})
    t.close()
    assert len(said) == 1 and "0.1.0; this is 0.1.0.dev2" in said[0] and "the way you installed it" in said[0]
    newer = [
        (a, b)
        for a, b in (("0.1.0.dev10", "0.1.0.dev9"), ("0.1.1.dev1", "0.1.0"), ("0.10.0", "0.9.9"))
        if client.newer(a, b) == a and not client.newer(b, a)
    ]
    assert len(newer) == 3


def test_untrusted_certificate_is_refused_before_the_key_is_sent(server):
    with pytest.raises(urllib.error.URLError) as e:
        post(server.url, None)
    assert isinstance(e.value.reason, ssl.SSLCertVerificationError)
    assert server.seen == []


def test_login_says_what_to_do_about_the_certificate(server):
    with pytest.raises(login.Failed, match="Install Certificates.command.*--ca"):
        login.ask(server.url, None, (), None)
    assert server.seen == []


def test_certificate_for_another_address_is_refused(server):
    with pytest.raises(urllib.error.URLError) as e:
        post(server.url.replace("127.0.0.1", "localhost"), server.ca)
    assert isinstance(e.value.reason, ssl.SSLCertVerificationError)
    assert server.seen == []


def test_redirects_are_refused(server):
    server.redirect = server.url + "/elsewhere"
    with pytest.raises(urllib.error.HTTPError) as e:
        post(server.url, server.ca)
    assert e.value.code == 302
    assert len(server.seen) == 1


@pytest.mark.parametrize("url", ["http://10.0.0.1:8443", "10.0.0.1:8443", "https://", "ftp://x"])
def test_plain_http_is_refused(url):
    with pytest.raises(ValueError):
        client.Transport(url, "swint_test_key")


def test_login_stores_ca_and_rejects_http(tmp_path, server, monkeypatch):
    cfg = tmp_path / "cfg" / "config.json"
    monkeypatch.setattr(connect, "CONFIG", cfg)
    monkeypatch.setattr(client, "CONFIG", cfg)
    for v in ("SWINT_URL", "SWINT_API_KEY", "SWINT_CA"):
        monkeypatch.delenv(v, raising=False)
    ca = tmp_path / "tls" / "ca.crt"
    monkeypatch.setattr("sys.stdin", io.StringIO("swint_ab_secret\n"))
    with pytest.raises(SystemExit):
        cli.main(["login", "--url", "http://10.0.0.1:8080"])
    assert not cfg.exists()
    cli.main(["login", "--url", server.url, "--ca", str(ca)])
    assert cfg.stat().st_mode & 0o777 == 0o600
    assert json.loads(cfg.read_text())["ca"] == server.ca
    assert client.settings() == (server.url, "swint_ab_secret", server.ca)


def test_make_cert_is_idempotent_and_follows_the_ip(tmp_path):
    d = tmp_path / "c"
    run = lambda ip: subprocess.run([str(MAKE_CERT), ip, str(d)], check=True)
    run("10.0.0.1")
    ca, crt = (d / "ca.crt").read_bytes(), (d / "server.crt").read_bytes()
    run("10.0.0.1")
    assert (d / "server.crt").read_bytes() == crt
    run("10.0.0.2")
    assert (d / "server.crt").read_bytes() != crt and (d / "ca.crt").read_bytes() == ca
    assert all((d / k).stat().st_mode & 0o077 == 0 for k in ("ca.key", "server.key"))
