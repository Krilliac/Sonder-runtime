"""Regression tests for /v1/sonder/launcher-health gating behind TLS reverse proxies."""

from __future__ import annotations

import http.client
import json

import sonder_runtime.domain.launcher_health as sonder_health
import sonder_runtime.interfaces.http.serve as ts
from tests.test_serve_host_policy import API_KEY, _server

FAKE_LAUNCHER_TOKEN = "fake-launcher-health-token-0123456789abcdef"


def _get_launcher_health(port: int, nonce: str, *, host: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", sonder_health.PATH, skip_host=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        conn.putheader(sonder_health.NONCE_HEADER, nonce)
        conn.endheaders()
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_direct_loopback_non_proxy_signs_launcher_health_challenge(monkeypatch):
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    monkeypatch.setattr(ts, "RUNTIME_ROLE", sonder_health.MANAGED_ROLE)
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", FAKE_LAUNCHER_TOKEN)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(port, nonce)

    assert status == 200
    assert sonder_health.payload_matches(
        payload,
        token=FAKE_LAUNCHER_TOKEN,
        nonce=nonce,
        port=port,
        role=sonder_health.MANAGED_ROLE,
    )


def test_tls_terminated_by_proxy_blocks_launcher_health_on_loopback_peer(monkeypatch):
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", True)
    monkeypatch.setattr(ts, "RUNTIME_ROLE", sonder_health.MANAGED_ROLE)
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", FAKE_LAUNCHER_TOKEN)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(port, nonce)

    assert status == 404
    assert "proof" not in payload
    assert "pid" not in payload


def test_untrusted_host_header_blocks_launcher_health_on_credentialed_listener(monkeypatch):
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    monkeypatch.setattr(ts, "RUNTIME_ROLE", sonder_health.MANAGED_ROLE)
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", FAKE_LAUNCHER_TOKEN)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(
            port, nonce, host=f"untrusted.public.example:{port}"
        )

    assert status == 404
    assert "proof" not in payload
    assert "pid" not in payload
