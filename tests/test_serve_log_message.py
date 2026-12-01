"""Regression tests for query-string stripping and control-char escaping in Handler.log_message."""

from __future__ import annotations

from contextlib import contextmanager
import socket
import threading

import sonder_runtime.interfaces.http.serve as ts


class _Metric:
    def labels(self, **_kwargs):
        return self

    def inc(self, *_args, **_kwargs):
        return None

    def observe(self, *_args, **_kwargs):
        return None


class _Metrics:
    requests_total = _Metric()
    request_duration_seconds = _Metric()


class _Lifecycle:
    metrics = _Metrics()

    def idempotent(self, _key, factory, **_kwargs):
        return factory()

    def auth_attempt_allowed(self, _peer):
        return True

    def record_auth_failure(self, _peer, _reason):
        return None

    def live_payload(self):
        return {"status": "alive"}


@contextmanager
def _live_server(monkeypatch):
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(ts, "API_KEY", "k" * 40)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "HOST", "127.0.0.1")
    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: _Lifecycle())
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _raw_http(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)


def test_log_message_strips_dl_and_token_queries_across_routes(monkeypatch, capsys):
    with _live_server(monkeypatch) as port:
        _raw_http(
            port,
            (
                f"GET /v1/generated-models/chair.glb?dl=fake-dl-ticket-001 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        _raw_http(
            port,
            (
                f"GET /v1/models?token=fake-query-token-002&extra=val#frag-secret HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )
        _raw_http(
            port,
            (
                f"GET /v1/projects/proj-1/files/readme.md?dl=fake-project-ticket-003 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii"),
        )

    err = capsys.readouterr().err
    assert '"GET /v1/generated-models/chair.glb HTTP/1.1"' in err
    assert '"GET /v1/models HTTP/1.1"' in err
    assert '"GET /v1/projects/proj-1/files/readme.md HTTP/1.1"' in err
    for secret in (
        "dl=",
        "fake-dl-ticket-001",
        "token=",
        "fake-query-token-002",
        "extra=val",
        "frag-secret",
        "fake-project-ticket-003",
    ):
        assert secret not in err


def test_log_message_escapes_esc_and_control_chars_in_path(monkeypatch, capsys):
    with _live_server(monkeypatch) as port:
        _raw_http(
            port,
            b"GET /v1/\x1b[31mmodels\x07?token=fake-esc-secret HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii"),
        )

    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert "\x07" not in err
    assert "\\x1b[31mmodels\\x07" in err
    assert "fake-esc-secret" not in err
    assert "token=" not in err


def test_log_message_escapes_c1_and_newlines_and_strips_malformed_query(monkeypatch, capsys):
    handler = object.__new__(ts.Handler)
    handler.path = "/v1/status\x9b2J\nforged?dl=fake-c1-ticket"
    handler.requestline = "GET " + handler.path + " HTTP/1.1"
    handler.log_message('"%s" %s %s', handler.requestline, "404", "-")
    direct_err = capsys.readouterr().err
    assert "\x9b" not in direct_err
    assert "\\x9b2J\\x0aforged" in direct_err
    assert "fake-c1-ticket" not in direct_err
    assert direct_err.count("\n") == 1

    with _live_server(monkeypatch) as port:
        _raw_http(
            port,
            b"GET /v1/models?token=fake-space separated-secret HTTP/1.1\r\n\r\n",
        )
    wire_err = capsys.readouterr().err
    assert "fake-space" not in wire_err
    assert "separated-secret" not in wire_err


def test_log_message_preserves_private_transfer_redaction(capsys):
    for route in (
        "/v1/artifacts/private-id?secret=do-not-log",
        "/v1/memory/replication/batches",
        "/v1/app-control/bindings?binding_id=secret-binding",
    ):
        handler = object.__new__(ts.Handler)
        handler.path = route
        handler.log_message('"%s" %s %s', "GET " + route, "403", "-")
    err = capsys.readouterr().err
    assert "private-id" not in err
    assert "do-not-log" not in err
    assert "secret-binding" not in err
    assert err.count("[sonder_serve] private transfer response\n") == 3
