"""Regression tests for in-memory per-account rate limiting on authenticated GET routes."""

from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import threading

import admin_auth
import memory_store
import sonder_runtime.interfaces.http.serve as ts


@contextmanager
def _account_server(monkeypatch, db_path: str):
    if hasattr(ts, "_reset_account_read_rate_limit"):
        ts._reset_account_read_rate_limit()
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: memory_store.connect(db_path))
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [])
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *a, **kw: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *a, **kw: "chat-ok")
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "HOST", "127.0.0.1")
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        if hasattr(ts, "_reset_account_read_rate_limit"):
            ts._reset_account_read_rate_limit()


def _http(port: int, method: str, path: str, *, token: str = "", body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Host": f"127.0.0.1:{port}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, json.loads(resp.read())
    finally:
        conn.close()


def _chat_quota_rows(db_path: str, username: str) -> list[tuple[int, int]]:
    """``(window_start, count)`` rows of the per-account chat quota table."""
    conn = memory_store.connect(db_path)
    try:
        # No table-exists guard: a missing table must fail, not pass vacuously.
        return [
            (int(row[0]), int(row[1]))
            for row in conn.execute(
                "SELECT window_start, count FROM account_rate WHERE username=?",
                (username,),
            ).fetchall()
        ]
    finally:
        conn.close()


def test_authenticated_get_flood_returns_429_without_consuming_chat_budget(
    monkeypatch, tmp_path
):
    db_path = str(tmp_path / "accounts.sqlite")
    conn = memory_store.connect(db_path)
    admin_auth.register(conn, "alice", "fake-alice-pass-123")
    alice_token, _ = admin_auth.login(conn, "alice", "fake-alice-pass-123")
    admin_auth.register(conn, "bob", "fake-bob-pass-456")
    bob_token, _ = admin_auth.login(conn, "bob", "fake-bob-pass-456")
    conn.close()

    with _account_server(monkeypatch, db_path) as port:
        monkeypatch.setattr(ts, "_ACCOUNT_READ_BURST", 6.0)
        monkeypatch.setattr(ts, "_ACCOUNT_READ_REFILL_PER_SECOND", 0.0)

        routes = ("/v1/models", "/v1/commands", "/v1/sonder/whoami")
        for idx in range(6):
            status, _, _ = _http(port, "GET", routes[idx % len(routes)], token=alice_token)
            assert status == 200, idx

        for route in routes:
            throttled, headers, payload = _http(port, "GET", route, token=alice_token)
            assert throttled == 429, (route, throttled, payload)
            assert payload["error"]["type"] == "rate_limit"
            assert "retry-after" in headers

        # Another account has its own read bucket and stays unaffected.
        bob_status, _, _ = _http(port, "GET", "/v1/models", token=bob_token)
        assert bob_status == 200

        # Alice's SQLite chat/inference tier quota (admin_auth ``account_rate``)
        # was NOT touched by the GET flood.
        assert _chat_quota_rows(db_path, "alice") == []

        chat_status, _, chat_payload = _http(
            port,
            "POST",
            "/v1/chat/completions",
            token=alice_token,
            body={"model": "sonder", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert chat_status == 200, chat_payload
        assert chat_payload["choices"][0]["message"]["content"].startswith("chat-ok")
        # The chat POST is what spends the quota: exactly one unit.
        assert sum(count for _, count in _chat_quota_rows(db_path, "alice")) == 1


def test_default_account_read_bucket_is_generous_and_unauthenticated_paths_unchanged(
    monkeypatch, tmp_path
):
    assert ts._ACCOUNT_READ_BURST >= 300.0
    assert ts._ACCOUNT_READ_REFILL_PER_SECOND >= 5.0

    db_path = str(tmp_path / "unauth.sqlite")
    conn = memory_store.connect(db_path)
    admin_auth.register(conn, "alice", "fake-alice-pass-123")
    conn.close()

    with _account_server(monkeypatch, db_path) as port:
        unauth_status, _, _ = _http(port, "GET", "/v1/models")
        assert unauth_status == 401
        missing_status, _, _ = _http(port, "GET", "/v1/definitely-not-a-route")
        assert missing_status == 404
