"""Two accounts over real HTTP: one account's /topk and session_top_k cannot
read, change or evict another account's session top-k."""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import json
import threading

import pytest

from sonder_runtime.application.session import top_k_settings
from sonder_runtime.application.session.top_k_settings import SessionTopKStore
from sonder_runtime.interfaces.http import serve as ts


def _account(name: str) -> dict[str, object]:
    return {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": name, "role": "user"},
    }


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SessionTopKStore:
    small = SessionTopKStore(max_sessions=8, max_per_owner=4)
    monkeypatch.setattr(top_k_settings, "STORE", small)
    monkeypatch.setattr(ts._chat_top_k, "STORE", small)
    return small


@contextmanager
def _multi_account_http_server(monkeypatch: pytest.MonkeyPatch):
    accounts = {
        "tok-alice": {"username": "alice", "role": "user"},
        "tok-bob": {"username": "bob", "role": "user"},
    }
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(
        ts, "_auth_account",
        lambda header: accounts.get((header or "").removeprefix("Bearer ").strip()),
    )
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *a, **k: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *a, **k: "answer")
    ts._legacy_runtime()._application()
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _post_chat_as(port: int, token: str, **fields: object) -> tuple[int, dict]:
    body = json.dumps({"messages": [{"role": "user", "content": "hello"}], **fields})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(
            "POST", "/v1/chat/completions", body=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_http_slash_topk_churn_does_not_evict_another_account_session(store):
    alice, bob = _account("alice"), _account("bob")
    alice_storage = ts._hosted_storage_id(alice, "alice-chat", "session")
    assert "40" in ts._handle_slash("/topk 40", context=alice, storage_session=alice_storage)
    assert store.get(alice_storage) == 40

    for idx in range(20):
        bob_storage = ts._hosted_storage_id(bob, f"bob-{idx}", "session")
        ts._handle_slash("/topk 5", context=bob, storage_session=bob_storage)

    assert store.get(alice_storage) == 40
    assert "40" in ts._handle_slash("/topk", context=alice, storage_session=alice_storage)


def test_same_session_name_is_a_separate_top_k_per_account(store):
    alice, bob = _account("alice"), _account("bob")
    alice_storage = ts._hosted_storage_id(alice, "shared-name", "session")
    bob_storage = ts._hosted_storage_id(bob, "shared-name", "session")
    assert alice_storage != bob_storage
    ts._handle_slash("/topk 40", context=alice, storage_session=alice_storage)
    ts._handle_slash("/topk 7", context=bob, storage_session=bob_storage)
    assert store.get(alice_storage) == 40
    assert store.get(bob_storage) == 7
    ts._handle_slash("/topk auto", context=bob, storage_session=bob_storage)
    assert store.get(alice_storage) == 40
    assert store.get(bob_storage) is None


def test_http_post_session_top_k_churn_does_not_evict_another_account(store, monkeypatch):
    alice_storage = ts._hosted_storage_id(_account("alice"), "alice-chat", "session")
    with _multi_account_http_server(monkeypatch) as port:
        status, _ = _post_chat_as(port, "tok-alice", model="sonder", session="alice-chat", session_top_k=40)
        assert status == 200
        assert store.get(alice_storage) == 40

        for idx in range(20):
            status, _ = _post_chat_as(port, "tok-bob", model="sonder", session=f"bob-{idx}", session_top_k=5)
            assert status == 200

    assert store.get(alice_storage) == 40


def test_http_post_top_k_owner_wiring_is_what_protects_alice(store, monkeypatch):
    """Mutation guard: without owner wiring the same churn evicts alice."""
    monkeypatch.setattr(ts._chat_top_k, "http_temperature_owner", lambda *_a: "")
    alice_storage = ts._hosted_storage_id(_account("alice"), "alice-chat", "session")
    with _multi_account_http_server(monkeypatch) as port:
        status, _ = _post_chat_as(port, "tok-alice", model="sonder", session="alice-chat", session_top_k=40)
        assert status == 200
        assert store.get(alice_storage) == 40

        for idx in range(20):
            status, _ = _post_chat_as(port, "tok-bob", model="sonder", session=f"bob-{idx}", session_top_k=5)
            assert status == 200

    assert store.get(alice_storage) is None
