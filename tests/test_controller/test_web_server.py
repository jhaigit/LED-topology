"""ControllerWSGIServer: a stalled client must not block anyone else."""

import socket
import ssl
import threading
import time

import pytest
from flask import Flask

from ltp_controller.security import ensure_self_signed_cert
from ltp_controller.web.server import ControllerWSGIServer


@pytest.fixture
def tls_server(tmp_path):
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    ensure_self_signed_cert(cert, key)
    app = Flask(__name__)

    @app.get("/ping")
    def ping():
        return "pong"

    srv = ControllerWSGIServer(
        "127.0.0.1", 0, app, ssl_context=(str(cert), str(key)), handshake_timeout=2.0
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _https_get(port, path="/ping", timeout=3.0):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname="localhost") as s:
            s.sendall(f"GET {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode())
            data = b""
            while chunk := s.recv(4096):
                data += chunk
    return data


def test_https_request_served(tls_server):
    assert _https_get(tls_server.port).endswith(b"pong")


def test_stalled_clients_do_not_block_others(tls_server):
    # Several connections that never send a byte (a phone's preconnects).
    idle = [socket.create_connection(("127.0.0.1", tls_server.port)) for _ in range(3)]
    try:
        t0 = time.monotonic()
        assert _https_get(tls_server.port, timeout=1.5).endswith(b"pong")
        assert time.monotonic() - t0 < 1.0
    finally:
        for s in idle:
            s.close()


def test_stalled_client_is_dropped_after_handshake_timeout(tls_server):
    s = socket.create_connection(("127.0.0.1", tls_server.port))
    s.settimeout(5.0)
    t0 = time.monotonic()
    assert s.recv(1) == b""  # server closed it
    assert 1.5 < time.monotonic() - t0 < 4.0
    s.close()


def test_plain_http_redirected_to_https(tls_server):
    with socket.create_connection(("127.0.0.1", tls_server.port), timeout=3) as s:
        s.sendall(b"GET /sinks?x=1 HTTP/1.1\r\nHost: block:8080\r\n\r\n")
        data = b""
        while chunk := s.recv(4096):
            data += chunk
    assert data.startswith(b"HTTP/1.1 301")
    assert b"Location: https://block:8080/sinks?x=1\r\n" in data


def test_plain_http_header_injection_not_echoed(tls_server):
    with socket.create_connection(("127.0.0.1", tls_server.port), timeout=3) as s:
        s.sendall(b"GET /a\rLocation:x HTTP/1.1\r\nHost: block\r\n\r\n")
        data = s.recv(4096)
    assert data == b""  # closed without an answer
