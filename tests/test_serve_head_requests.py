"""Regression tests for HEAD requests on /app/, /app/preview/sandbox.html, and non-static routes."""

from __future__ import annotations

import http.client

import pytest

import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.interfaces.http import web_app
from tests.test_serve_host_policy import API_KEY, _server
from tests.web_app_fixtures import DEFAULT_FILES, write_release


@pytest.fixture()
def bundle(tmp_path):
    web_app.clear_cache()
    files = {
        **DEFAULT_FILES,
        "preview/sandbox.html": (
            b"<!doctype html><html><head><title>Preview Sandbox</title></head>"
            b"<body><div id='root'></div></body></html>"
        ),
    }
    write_release(tmp_path, files=files)
    yield tmp_path
    web_app.clear_cache()


def _enable(monkeypatch, root, *, enabled=True):
    monkeypatch.setattr(ts, "_WEB_APP", web_app.WebAppSettings(enabled, root))


def _request(port: int, method: str, path: str, *, host: str | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        for name, value in (headers or {}).items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        conn.close()


def test_head_app_root_and_preview_sandbox_match_get_headers_with_empty_body(monkeypatch, bundle):
    _enable(monkeypatch, bundle)
    with _server(monkeypatch) as port:
        for route in ("/app/", "/app/preview/sandbox.html"):
            get_status, get_headers, get_body = _request(port, "GET", route)
            head_status, head_headers, head_body = _request(port, "HEAD", route)

            assert get_status == 200
            assert len(get_body) > 0
            assert head_status == 200
            assert head_body == b""
            assert head_headers["content-length"] == get_headers["content-length"] == str(len(get_body))
            assert head_headers["content-type"] == get_headers["content-type"]
            assert head_headers["etag"] == get_headers["etag"]
            assert head_headers["cache-control"] == get_headers["cache-control"]
            assert (
                head_headers["content-security-policy"]
                == get_headers["content-security-policy"]
            )
            route_headers = (
                web_app.SANDBOX_HEADERS
                if route == "/app/preview/sandbox.html"
                else web_app.SECURITY_HEADERS
            )
            for sec_name, _sec_val in route_headers:
                key = sec_name.lower()
                assert head_headers[key] == get_headers[key], (route, sec_name)
            if route == "/app/preview/sandbox.html":
                # Deliberate: the sandbox page is framed (frame-ancestors 'self').
                assert "x-frame-options" not in head_headers
                assert "x-frame-options" not in get_headers


def test_head_keepalive_does_not_leak_body_bytes_onto_connection(monkeypatch, bundle):
    _enable(monkeypatch, bundle)
    with _server(monkeypatch) as port:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("HEAD", "/app/preview/sandbox.html", headers={"Host": f"127.0.0.1:{port}"})
            r1 = conn.getresponse()
            b1 = r1.read()
            assert r1.status == 200
            assert b1 == b""

            conn.request("GET", "/app/preview/sandbox.html", headers={"Host": f"127.0.0.1:{port}"})
            r2 = conn.getresponse()
            b2 = r2.read()
            assert r2.status == 200
            assert b2.startswith(b"<!doctype html>")
        finally:
            conn.close()


def test_head_other_routes_and_disabled_app_return_405_with_allow_header(monkeypatch, bundle):
    _enable(monkeypatch, bundle)
    with _server(monkeypatch, api_key=API_KEY) as port:
        for route in ("/v1/models", "/live", "/not-an-app-route"):
            status, headers, body = _request(port, "HEAD", route)
            assert status == 405, (route, status)
            assert "allow" in headers
            assert "GET" in headers["allow"]
            assert body == b""

    _enable(monkeypatch, bundle, enabled=False)
    with _server(monkeypatch) as port:
        status, headers, body = _request(port, "HEAD", "/app/")
        assert status == 405
        assert "allow" in headers
        assert body == b""
