"""Wire proof that external-membership worker POSTs carry the allowlisted X-Sonder-* headers."""
from __future__ import annotations

import io
import socket
import urllib.request

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sonder_runtime.adapters.inference import external_membership as module
from sonder_runtime.adapters.inference.external_membership import (
    ExternalMembershipSource,
)
from sonder_runtime.adapters.inference.si_pool_headers import si_pool_headers
from sonder_runtime.adapters.inference.si_text_capture import ENV_ALLOW_TEXT_CAPTURE
from tests.test_external_inference_membership import (  # noqa: F401  (autouse fixture)
    NOW,
    ORIGIN,
    configuration,
    credentials,
    private_authority_material,
)


@pytest.fixture
def wire(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    config = configuration(tmp_path)
    (tmp_path / "authority" / "signer.pem").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    source = ExternalMembershipSource(config, credentials(tmp_path), clock=lambda: NOW)
    sent: list[bytes] = []

    class Channel:
        def settimeout(self, value): pass
        def connect(self, address): pass
        def sendall(self, data): sent.append(data)
        def close(self): pass
        def getpeercert(self): return {"subjectAltName": (("DNS", "worker.example"),)}
        def makefile(self, *_a, **_kw):
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    class Context:
        check_hostname = True
        verify_mode = None
        def load_verify_locations(self, **kwargs): pass
        def load_cert_chain(self, **kwargs): pass
        def wrap_socket(self, channel, *, server_hostname): return channel

    monkeypatch.setattr(module.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.2", port))])
    monkeypatch.setattr(module.socket, "socket", lambda *_a, **_kw: Channel())
    monkeypatch.setattr(module.ssl, "SSLContext", lambda *_a: Context())
    yield source, sent
    source.close(timeout=2)


def _post(source, headers):
    request = urllib.request.Request(
        ORIGIN + "/v1/chat/completions", data=b'{"messages":[]}', headers=headers, method="POST")
    return source.open_worker_url(request, timeout=5)


def test_worker_post_forwards_allowlisted_headers(wire, monkeypatch):
    source, sent = wire
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    headers = si_pool_headers(ORIGIN, remaining=1.5)
    headers["X-Sonder-Local-Only"] = "1"
    headers["X-Evil"] = "x"
    headers["Authorization"] = "Bearer leaked"
    _post(source, headers)
    request = sent[0]
    assert b"X-Sonder-No-Capture: 1\r\n" in request
    assert b"X-Sonder-Local-Only: 1\r\n" in request
    assert b"X-Sonder-Deadline-Ms: 1500\r\n" in request
    assert b"X-Evil" not in request and b"leaked" not in request


def test_worker_post_omits_no_capture_on_operator_opt_in(wire, monkeypatch):
    source, sent = wire
    monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    _post(source, si_pool_headers(ORIGIN))
    assert b"X-Sonder-No-Capture" not in sent[0]


def test_worker_post_refuses_header_injection(wire):
    source, sent = wire
    with pytest.raises(module.MembershipSourceError):
        _post(source, {"X-Sonder-Task-Id": "a\r\nX-Injected: 1"})
    assert sent == []


@pytest.mark.parametrize(
    "bad_headers",
    [
        {"X-Sonder-Task-Id": "a\r\nX-Injected: 1"},
        {"X-Sonder-Task-Id": "bad\x00nul"},
        {"X-Sonder-Task-Id": "bad\ttab"},
        {"X-Sonder-Task-Id": "bad space"},
        {"X-Sonder-Task-Id": "x" * 129},
        {"X-Sonder-Deadline-Ms": "not-digits"},
        {"X-Sonder-Deadline-Ms": str(2**31)},
        {"X-Sonder-Deadline-Ms": "0"},
        {"X-Sonder-No-Capture": "yes"},
        {"X-Sonder-Local-Only": "true"},
    ],
)
def test_worker_post_validates_headers_before_resolve_or_tls_connect(wire, monkeypatch, bad_headers):
    source, sent = wire
    resolved: list[tuple[object, object]] = []
    connected: list[object] = []

    def fail_resolve(host, port, **kw):
        resolved.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.2", port))]

    class SpyChannel:
        def settimeout(self, value): pass
        def connect(self, address): connected.append(address)
        def sendall(self, data): sent.append(data)
        def close(self): pass
        def getpeercert(self): return {"subjectAltName": (("DNS", "worker.example"),)}
        def makefile(self, *_a, **_kw):
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    monkeypatch.setattr(module.socket, "getaddrinfo", fail_resolve)
    monkeypatch.setattr(module.socket, "socket", lambda *_a, **_kw: SpyChannel())

    with pytest.raises(module.MembershipSourceError):
        _post(source, bad_headers)
    assert connected == []
    assert resolved == []
    assert sent == []


def test_retrieve_validates_method_path_and_body_before_connect(wire, monkeypatch):
    source, _sent = wire
    connected: list[object] = []

    class SpyChannel:
        def settimeout(self, value): pass
        def connect(self, address): connected.append(address)
        def sendall(self, data): pass
        def close(self): pass
        def getpeercert(self): return {"subjectAltName": (("DNS", "registry.example"),)}
        def makefile(self, *_a, **_kw):
            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    monkeypatch.setattr(module.socket, "socket", lambda *_a, **_kw: SpyChannel())
    policy = source._source_policy
    for kwargs in (
        {"path": "/v1/membership", "method": "DELETE", "timeout": 2, "max_bytes": 1024},
        {"path": "no-leading-slash", "method": "GET", "timeout": 2, "max_bytes": 1024},
        {"path": "/v1/bad\x00path", "method": "GET", "timeout": 2, "max_bytes": 1024},
        {"path": "/v1/membership", "method": "POST", "data": b"x" * 1048577, "timeout": 2, "max_bytes": 1024},
    ):
        with pytest.raises(module.MembershipSourceError):
            source._transport.retrieve(policy, **kwargs)
    assert connected == []

