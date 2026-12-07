"""Tests for ClientAgentServer connection caps, auth-failure throttling, and minimum token length."""
from __future__ import annotations

import http.client
import json
import socket
import threading
from pathlib import Path

import pytest

from sonder_runtime.interfaces.client_agent import create_client_agent_server
from sonder_runtime.interfaces.client_agent.__main__ import main as cli_main

STRONG_TOKEN = "a" * 32


def _http_get(port: int, path: str, *, token: str | None = None) -> tuple[int, dict[str, str], dict | None]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        body = json.loads(raw.decode("utf-8")) if raw else None
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    finally:
        conn.close()


def test_cli_refuses_explicit_tokens_shorter_than_32_chars(tmp_path: Path, monkeypatch, capsys):
    from sonder_runtime.interfaces.client_agent import __main__ as cli_mod
    from sonder_runtime.interfaces.client_agent import ClientAgentPolicy

    class _FakeServer:
        token = "short"
        allowed_origins = frozenset()
        server_address = ("127.0.0.1", 0)

        def __init__(self, workspace_root: Path):
            self.policy = ClientAgentPolicy(workspace_root=workspace_root, mode="manual")

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return

    monkeypatch.setattr(
        cli_mod,
        "create_client_agent_server",
        lambda **kw: _FakeServer(kw["workspace_root"]),
    )

    rc_arg = cli_main(["--workspace", str(tmp_path), "--token", "too-short-token"])
    err_arg = capsys.readouterr().err
    assert rc_arg == 2
    assert "32" in err_arg

    monkeypatch.setenv("SONDER_CLIENT_AGENT_TOKEN", "env-short-12345")
    rc_env = cli_main(["--workspace", str(tmp_path)])
    err_env = capsys.readouterr().err
    assert rc_env == 2
    assert "32" in err_env


def test_create_client_agent_server_enforces_min_token_length_when_requested(tmp_path: Path):
    with pytest.raises(ValueError, match="32"):
        create_client_agent_server(
            workspace_root=tmp_path,
            port=0,
            token="short-token",
            enforce_min_token_length=True,
        )


def test_auth_failure_throttling_blocks_after_repeated_bad_tokens(tmp_path: Path):
    now = [100.0]
    srv = create_client_agent_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        token=STRONG_TOKEN,
        clock=lambda: now[0],
    )
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(10):
            status, _, _ = _http_get(port, "/v1/client-agent/status", token="wrong-token")
            assert status == 401

        # Once the failure threshold is reached, failing attempts receive 429.
        for bad in ("wrong-token", None):
            status_throttled, hdrs, body = _http_get(port, "/v1/client-agent/status", token=bad)
            assert status_throttled == 429
            assert "retry-after" in hdrs
            assert body is not None and body["ok"] is False

        # The valid token is never locked out by someone else's failures (a
        # stale client polling with an old token must not deny the real one),
        # and its success does not reset the throttle on the failing caller.
        status_ok, _, body_ok = _http_get(port, "/v1/client-agent/status", token=STRONG_TOKEN)
        assert status_ok == 200
        assert body_ok is not None and body_ok["ok"] is True
        status_still, _, _ = _http_get(port, "/v1/client-agent/status", token="wrong-token")
        assert status_still == 429

        # /health stays reachable while auth is throttled.
        health_status, _, _ = _http_get(port, "/health")
        assert health_status == 200

        # Advancing past the 30s backoff lets failing attempts be answered 401 again.
        now[0] += 31.0
        status_bad, _, _ = _http_get(port, "/v1/client-agent/status", token="wrong-token")
        assert status_bad == 401
        status_ok, _, body_ok = _http_get(port, "/v1/client-agent/status", token=STRONG_TOKEN)
        assert status_ok == 200
        assert body_ok is not None and body_ok["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3.0)


def test_valid_token_success_does_not_reset_the_failure_count(tmp_path: Path):
    now = [100.0]
    srv = create_client_agent_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        token=STRONG_TOKEN,
        clock=lambda: now[0],
    )
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # A legitimate client polling between guesses must not keep wiping the
        # count that throttles the guesser.
        for _ in range(9):
            assert _http_get(port, "/v1/client-agent/status", token="wrong-token")[0] == 401
            assert _http_get(port, "/v1/client-agent/status", token=STRONG_TOKEN)[0] == 200
        assert _http_get(port, "/v1/client-agent/status", token="wrong-token")[0] == 401
        assert _http_get(port, "/v1/client-agent/status", token="wrong-token")[0] == 429
        assert _http_get(port, "/v1/client-agent/status", token=STRONG_TOKEN)[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3.0)


def test_connection_cap_rejects_excess_concurrent_sockets(tmp_path: Path):
    srv = create_client_agent_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        token=STRONG_TOKEN,
        max_connections=2,
    )
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    held_sockets: list[socket.socket] = []
    try:
        # Hold all 2 slots open mid-request-line so handler threads stay occupied.
        for _ in range(2):
            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            sock.sendall(b"GET /health ")
            held_sockets.append(sock)

        # Wait briefly for accept thread to hand both sockets to worker threads.
        deadline = 2.0
        import time

        t0 = time.monotonic()
        while srv._connection_slots._value > 0 and time.monotonic() - t0 < deadline:
            time.sleep(0.01)

        status, _, body = _http_get(port, "/health")
        assert status == 503
        assert body is not None and body["error"]["code"] == "TOO_MANY_CONNECTIONS"

        # Closing held sockets frees the slots so subsequent requests succeed.
        for sock in held_sockets:
            sock.close()
        held_sockets.clear()
        t0 = time.monotonic()
        while srv._connection_slots._value < 2 and time.monotonic() - t0 < deadline:
            time.sleep(0.01)

        status_after, _, _ = _http_get(port, "/health")
        assert status_after == 200
    finally:
        for sock in held_sockets:
            try:
                sock.close()
            except OSError:
                pass
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3.0)


def test_failed_auth_applies_per_failure_delay_while_valid_token_does_not(tmp_path):
    from io import BytesIO
    from sonder_runtime.interfaces.client_agent.executor import ClientAgentPolicy
    from sonder_runtime.interfaces.client_agent.server import build_wsgi_app

    token = "valid-client-agent-token-" + "x" * 20
    sleeps: list[float] = []
    app = build_wsgi_app(
        policy=ClientAgentPolicy(workspace_root=tmp_path),
        token=token,
        sleep=sleeps.append,
    )

    def _call(supplied: str) -> int:
        status_holder: list[str] = []
        env = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/v1/client-agent/status",
            "HTTP_HOST": "127.0.0.1:11439",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_X_SONDER_CLIENT_AGENT_TOKEN": supplied,
            "wsgi.input": BytesIO(b""),
        }
        list(app(env, lambda status, _headers: status_holder.append(status)))
        return int(status_holder[0].split()[0])

    assert _call("wrong-token") == 401
    assert len(sleeps) == 1 and sleeps[0] > 0.0

    assert _call(token) == 200
    assert len(sleeps) == 1
