"""Regression tests for /v1/sonder/launcher-health gating behind TLS reverse proxies."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json

import pytest

import sonder_runtime.domain.launcher_health as sonder_health
import sonder_runtime.interfaces.http.serve as ts
from tests.test_serve_host_policy import API_KEY, _server

FAKE_LAUNCHER_TOKEN = "fake-launcher-health-token-0123456789abcdef"


# Only this test module's literal, so the proxy-case tests fail on a runtime
# that does not know the request-proof header (no import-time AttributeError).
REQUEST_PROOF_HEADER = "X-Sonder-Launcher-Health-Request-Proof"


def _request_proof(token: str, nonce: str) -> str:
    """Independent re-statement of the launcher's request proof (HMAC-SHA256)."""
    message = (
        "contract=sonder-launcher-health-request-hmac-sha256\n"
        f"identity={sonder_health.IDENTITY}\nnonce={nonce}"
    ).encode("ascii")
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _get_launcher_health(
    port: int, nonce: str, *, host: str | None = None, proofs: tuple[str, ...] = (),
):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", sonder_health.PATH, skip_host=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        conn.putheader(sonder_health.NONCE_HEADER, nonce)
        for proof in proofs:
            conn.putheader(REQUEST_PROOF_HEADER, proof)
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


def _proxied_managed_runtime(monkeypatch):
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", True)
    monkeypatch.setattr(ts, "RUNTIME_ROLE", sonder_health.MANAGED_ROLE)
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", FAKE_LAUNCHER_TOKEN)


def test_tls_proxy_launcher_probe_with_request_proof_is_signed(monkeypatch):
    """The documented TLS-proxy setup must not make the launcher see a foreign listener."""
    _proxied_managed_runtime(monkeypatch)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(
            port, nonce, proofs=(_request_proof(FAKE_LAUNCHER_TOKEN, nonce),)
        )

    assert status == 200
    assert sonder_health.payload_matches(
        payload, token=FAKE_LAUNCHER_TOKEN, nonce=nonce, port=port,
        role=sonder_health.MANAGED_ROLE,
    )


@pytest.mark.parametrize("proxied", [True, False])
@pytest.mark.parametrize(
    "proofs",
    [
        pytest.param(("0" * 64,), id="wrong-proof"),
        pytest.param(("not-hex",), id="malformed-proof"),
        pytest.param("wrong-token", id="proof-under-another-token"),
        pytest.param("other-nonce", id="proof-for-another-nonce"),
        pytest.param("duplicate", id="duplicate-proof-headers"),
        pytest.param("upper", id="uppercase-proof"),
    ],
)
def test_bad_request_proof_is_a_generic_404_with_no_identity(monkeypatch, proxied, proofs):
    _proxied_managed_runtime(monkeypatch)
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", proxied)
    nonce = sonder_health.new_nonce()
    good = _request_proof(FAKE_LAUNCHER_TOKEN, nonce)
    proofs = {
        "wrong-token": (_request_proof("x" * 48, nonce),),
        "other-nonce": (_request_proof(FAKE_LAUNCHER_TOKEN, sonder_health.new_nonce()),),
        "duplicate": (good, good),
        "upper": (good.upper(),),
    }.get(proofs, proofs)

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(port, nonce, proofs=proofs)

    assert status == 404
    assert payload == {"error": {"message": "not found", "type": "not_found"}}


def test_tls_proxy_probe_without_proof_leaks_no_pid_or_managed_state(monkeypatch):
    _proxied_managed_runtime(monkeypatch)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(port, nonce)

    assert status == 404
    assert payload == {"error": {"message": "not found", "type": "not_found"}}


def test_request_proof_does_not_open_the_route_to_a_non_loopback_peer(monkeypatch):
    _proxied_managed_runtime(monkeypatch)
    monkeypatch.setattr(ts, "_is_loopback_host", lambda host: False)
    nonce = sonder_health.new_nonce()

    with _server(monkeypatch, api_key=API_KEY) as port:
        status, payload = _get_launcher_health(
            port, nonce, proofs=(_request_proof(FAKE_LAUNCHER_TOKEN, nonce),)
        )

    assert status == 404
    assert "pid" not in payload and "proof" not in payload


def test_request_proof_is_domain_separated_from_the_signed_response():
    """A signed response can never double as a request proof for the same nonce."""
    nonce = sonder_health.new_nonce()
    response = sonder_health.response_payload(FAKE_LAUNCHER_TOKEN, nonce, 11435, pid=7)
    assert response["proof"] != _request_proof(FAKE_LAUNCHER_TOKEN, nonce)


@pytest.mark.parametrize("proxied", [True, False])
def test_launcher_probe_sees_its_runtime_as_healthy_with_or_without_tls_proxy(
    monkeypatch, tmp_path, proxied
):
    """End to end: the real launcher probe against the real handler.

    Before the request proof, a declared TLS proxy made the launcher's own
    loopback probe a 404, recorded as ``foreign_listener`` (start, stop and
    restart refused).
    """
    import sonder_launcher

    _proxied_managed_runtime(monkeypatch)
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", proxied)
    with _server(monkeypatch, api_key=API_KEY) as port:
        controller = sonder_launcher.LauncherController(
            tmp_path, server_host="127.0.0.1", server_port=port,
            db_path=tmp_path / "sonder-launcher.sqlite3",
            health_token_path=tmp_path / "sonder-launcher-health.token",
            health_token=FAKE_LAUNCHER_TOKEN,
        )
        assert controller._server_state() == "healthy"
        monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", "y" * 48)
        assert controller._server_state() == "foreign_listener"
