"""Regression tests for M05-04: cmd_drain and fleet_model_bytes HTTP hardening."""
from __future__ import annotations

import http.server
import json
import threading
import types
from unittest import mock

import pytest

import master_orchestrator
from sonder_runtime import __main__ as cli_main

pytestmark = pytest.mark.unit


def _start_server(handler_cls):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port


def test_cmd_drain_bypasses_ambient_http_proxy_and_refuses_redirects(monkeypatch):
    proxy_hits: list[tuple[str, str | None]] = []
    target_hits: list[tuple[str, str | None]] = []

    class _ProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            proxy_hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"drained":true,"via":"proxy"}')

        def log_message(self, *_a):
            pass

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"drained":true,"via":"redirect"}')

        def do_POST(self):
            target_hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"drained":true,"via":"redirect"}')

        def log_message(self, *_a):
            pass

    proxy_srv, proxy_port = _start_server(_ProxyHandler)
    target_srv, target_port = _start_server(_TargetHandler)

    class _DrainRedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/steal-key")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a):
            pass

    drain_srv, drain_port = _start_server(_DrainRedirectHandler)

    fake_config = types.SimpleNamespace(
        server=types.SimpleNamespace(port=drain_port),
        secrets=types.SimpleNamespace(api_key="synth-drain-api-key-123456"),
    )
    monkeypatch.setattr(cli_main, "_load_config", lambda _args: fake_config)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    try:
        rc = cli_main.cmd_drain(types.SimpleNamespace(json=True))
        assert rc == 1
        assert proxy_hits == [], f"ambient proxy intercepted drain key: {proxy_hits}"
        assert target_hits == [], f"redirect target received drain key: {target_hits}"
    finally:
        drain_srv.shutdown()
        drain_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()
        proxy_srv.shutdown()
        proxy_srv.server_close()


def test_fleet_model_bytes_blocks_unconsented_remote_and_redirects_and_bounds_body(monkeypatch):
    from sonder_runtime.bootstrap import delegation_wiring as dw

    monkeypatch.setattr(dw, "fleet_pool_route", lambda _srv: None)
    monkeypatch.setattr(dw, "fleet_model_name", lambda: "target-model")
    monkeypatch.delenv("SONDER_ALLOW_REMOTE_INFERENCE", raising=False)
    monkeypatch.delenv("SONDER_ALLOW_REMOTE_OLLAMA", raising=False)

    # 1. Non-loopback host without SONDER_ALLOW_REMOTE_INFERENCE must never open network.
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "https://remote-si.example.com:11437")
    master_orchestrator._FLEET_MODEL_CACHE = None
    remote_attempts: list[str] = []

    def _record_urlopen(req, *a, **kw):
        remote_attempts.append(getattr(req, "full_url", str(req)))
        raise RuntimeError("blocked by test")

    with mock.patch("urllib.request.urlopen", side_effect=_record_urlopen), \
         mock.patch("sonder_runtime.adapters.inference.ollama_endpoint._OPENER") as mock_opener:
        mock_opener.open.side_effect = _record_urlopen
        assert master_orchestrator.fleet_model_bytes() == 0
    assert remote_attempts == [], f"remote URL was attempted without consent: {remote_attempts}"

    # 2. Loopback redirect must not be followed and direct loopback /v1/models works.
    target_hits: list[str] = []

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            body = json.dumps({"data": [{"id": "target-model", "size": 123456}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    target_srv, target_port = _start_server(_TargetHandler)

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/v1/models")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a):
            pass

    redir_srv, redir_port = _start_server(_RedirectHandler)
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", f"http://127.0.0.1:{redir_port}")
    master_orchestrator._FLEET_MODEL_CACHE = None

    try:
        assert master_orchestrator.fleet_model_bytes() == 0
        assert target_hits == []
        # Direct loopback works and reads model size.
        monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", f"http://127.0.0.1:{target_port}")
        master_orchestrator._FLEET_MODEL_CACHE = None
        assert master_orchestrator.fleet_model_bytes() == 123456
    finally:
        redir_srv.shutdown()
        redir_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()
