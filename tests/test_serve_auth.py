from contextlib import contextmanager
import http.client
import io
import json
import os
import socket
import threading

import pytest

import sonder_runtime.interfaces.http.serve as ts
import sonder_runtime.platform.config as runtime_config
import sonder_health


@pytest.fixture(autouse=True)
def _isolate_http_model_discovery(monkeypatch, _configure_http_legacy_boundary):
    # Contract tests supply their own model fakes. Default discovery must not
    # contact a host Ollama worker or depend on a prior request's live cache.
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [])


@pytest.mark.parametrize("mode,role,key,allowed", [
    ("local-open", None, False, True), ("api-key", None, True, True),
    ("account", "user", False, False), ("account", "developer", False, False),
    ("account", "admin", False, True), ("both", "user", True, False),
    ("both", "admin", True, True),
])
def test_pool_admin_http_detail_obeys_administrator_boundary(monkeypatch, mode, role, key, allowed):
    from sonder_runtime.adapters.inference.ollama_pool import OllamaWorkerPool
    probes = []
    pool = OllamaWorkerPool("http://127.0.0.1:11434", capability_prober=lambda origin: probes.append(origin) or {"models": ()})
    monkeypatch.setattr(ts._legacy_runtime(), "OLLAMA_POOL", pool)
    context = {"mode": mode, "authorized": True, "api_key": key,
               "account": {"username": "caller", "role": role} if role else None}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    if not allowed:
        monkeypatch.setattr(pool, "validate_status_request", lambda **k: pytest.fail("unauthorized pool call"))
    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "POST", "/v1/sonder/ollama-pool", body='{"refresh":true,"page_size":1}',
                                   headers={"Content-Type": "application/json"})
    assert status == (200 if allowed else 403), body
    assert len(probes) == (1 if allowed else 0)
    if allowed:
        page = json.loads(body)
        assert page["schema_version"] == 2
        assert len(page["workers"]) == 1
        assert page["serialized_bytes"] == len(json.dumps(page).encode("utf-8"))
    else:
        assert json.loads(body) == {"error": "authorization"}


def test_pool_admin_generic_tool_cannot_bypass_role_gate():
    context = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "reader", "role": "user"}}
    assert ts._http_tool_refusal(("ollama_pool_admin_status",), "/ollama_pool_admin_status", context)


def test_pool_admin_http_rejects_probe_overrides_and_bad_cursors_without_io(monkeypatch):
    from sonder_runtime.adapters.inference.ollama_pool import OllamaWorkerPool
    pool = OllamaWorkerPool("http://127.0.0.1:11434", capability_prober=lambda _: pytest.fail("unexpected probe"))
    monkeypatch.setattr(ts._legacy_runtime(), "OLLAMA_POOL", pool)
    context = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "owner", "role": "admin"}}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    with _http_server(monkeypatch) as port:
        for payload in ({"refresh": True, "probe_batch_size": 128}, {"refresh": True, "cursor": "invalid"}):
            status, _, body = _request(port, "POST", "/v1/sonder/ollama-pool", body=json.dumps(payload),
                                       headers={"Content-Type": "application/json"})
            assert status == 400, body
            assert json.loads(body) == {"error": "invalid_request"}


def test_pool_http_cached_pages_bind_cursors_to_current_admin_before_refresh(monkeypatch):
    from sonder_runtime.adapters.inference.ollama_pool import OllamaWorkerPool
    pool = OllamaWorkerPool("http://127.0.0.1:11434", ("http://127.0.0.1:11435",),
                           capability_prober=lambda _: pytest.fail("unexpected probe"))
    monkeypatch.setattr(ts._legacy_runtime(), "OLLAMA_POOL", pool)
    context = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "owner-a", "role": "admin"}}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, "GET", "/v1/sonder/ollama-pool?page_size=1")
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        cursor = json.loads(body)["next_cursor"]
        context["account"]["username"] = "owner-b"
        status, _, body = _request(port, "POST", "/v1/sonder/ollama-pool",
                                   body=json.dumps({"refresh": True, "cursor": cursor}),
                                   headers={"Content-Type": "application/json"})
        assert status == 400
        assert json.loads(body) == {"error": "invalid_request"}
        context["account"]["username"] = "owner-a"
        status, _, body = _request(port, "GET", "/v1/sonder/ollama-pool?cursor=" + cursor)
        assert status == 200
        assert json.loads(body)["complete"] is True


@pytest.mark.parametrize('mode', ['account', 'both', 'either', 'api-key', 'local-open'])
def test_logout_revokes_only_explicit_session_with_safe_retry(monkeypatch, tmp_path, mode):
    import admin_auth
    import memory_store
    path = str(tmp_path / 'logout.sqlite')
    conn = memory_store.connect(path)
    admin_auth.register(conn, 'owner', 'password123')
    first, _ = admin_auth.login(conn, 'owner', 'password123')
    second, _ = admin_auth.login(conn, 'owner', 'password123')
    conn.close()
    monkeypatch.setattr(ts._legacy_runtime(), '_open_db', lambda: memory_store.connect(path))
    monkeypatch.setattr(ts, 'AUTH_MODE', mode)
    monkeypatch.setattr(ts, 'API_KEY', '' if mode == 'local-open' else 'deployment-key')
    monkeypatch.setattr(ts, 'REQUIRE_ACCOUNT', False)
    monkeypatch.setattr(ts.Handler, '_auth_rate_limited', lambda self: False)
    headers = {'Content-Type': 'application/json',
               'Authorization': 'Bearer deployment-key',
               'X-Sonder-Account-Token': first}
    with _http_server(monkeypatch) as port:
        for _ in range(2):
            status, response_headers, body = _request(
                port, 'POST', '/v1/sonder/logout', body='{}', headers=headers)
            assert status == 200, body
            assert json.loads(body) == {'ok': True}
            assert response_headers['Cache-Control'] == 'no-store'
        status, _, _ = _request(port, 'POST', '/v1/sonder/logout', body='{}',
                                headers={'Authorization': 'Bearer ' + second})
        assert status == 401  # No fallback from deployment bearer to session.
    conn = memory_store.connect(path)
    try:
        assert admin_auth.authenticate(conn, first) is None
        assert admin_auth.authenticate(conn, second) is not None
    finally:
        conn.close()


@pytest.mark.parametrize('body,headers,expected', [
    ('{}', {'X-Sonder-Account-Token': 'session'}, 401),
    ('{"token":"another-session"}', {'X-Sonder-Account-Token': 'session',
                                    'Authorization': 'Bearer deployment-key'}, 400),
    (' ' * 1025, {'X-Sonder-Account-Token': 'session',
                 'Authorization': 'Bearer deployment-key'}, 413),
])
def test_logout_refuses_missing_deployment_key_or_body_target(monkeypatch, body, headers, expected):
    monkeypatch.setattr(ts, 'AUTH_MODE', 'both')
    monkeypatch.setattr(ts, 'API_KEY', 'deployment-key')
    monkeypatch.setattr(ts, 'REQUIRE_ACCOUNT', False)
    monkeypatch.setattr(ts, '_auth_account', lambda header: None)
    monkeypatch.setattr(ts.Handler, '_auth_rate_limited', lambda self: False)
    monkeypatch.setattr(ts._legacy_runtime(), '_open_db', lambda: pytest.fail('must not open revocation store'))
    with _http_server(monkeypatch) as port:
        status, response_headers, _ = _request(port, 'POST', '/v1/sonder/logout',
                                              body=body, headers={
                                                  'Content-Type': 'application/json', **headers})
        assert status == expected
        assert response_headers['Cache-Control'] == 'no-store'


def test_logout_store_unavailable_is_controlled_and_does_not_authenticate_target(monkeypatch):
    monkeypatch.setattr(ts, 'AUTH_MODE', 'account')
    monkeypatch.setattr(ts, 'REQUIRE_ACCOUNT', False)
    monkeypatch.setattr(ts, '_auth_account', lambda header: pytest.fail('no target lookup'))
    monkeypatch.setattr(ts.Handler, '_auth_rate_limited', lambda self: pytest.fail('no failed-auth bucket'))
    def unavailable():
        raise OSError('private database failure details')
    monkeypatch.setattr(ts._legacy_runtime(), '_open_db', unavailable)
    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, 'POST', '/v1/sonder/logout', body='{}',
                                        headers={'Content-Type': 'application/json',
                                                 'X-Sonder-Account-Token': 'private-session'})
        assert status == 503
        assert headers['Cache-Control'] == 'no-store'
        assert json.loads(body) == {'ok': False, 'message': 'session revocation unavailable'}


def test_logout_admission_is_bounded_and_released_after_failure(monkeypatch):
    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ts, '_ACCOUNT_LOGOUT_ADMISSION', gate)
    monkeypatch.setattr(ts, 'AUTH_MODE', 'local-open')
    monkeypatch.setattr(ts, 'API_KEY', '')
    monkeypatch.setattr(ts, 'REQUIRE_ACCOUNT', False)
    def unavailable():
        raise OSError('unavailable')
    monkeypatch.setattr(ts._legacy_runtime(), '_open_db', unavailable)
    headers = {'Content-Type': 'application/json', 'X-Sonder-Account-Token': 'session'}
    with _http_server(monkeypatch) as port:
        assert gate.acquire(blocking=False)
        try:
            status, response_headers, _ = _request(
                port, 'POST', '/v1/sonder/logout', body='{}', headers=headers)
            assert status == 429
            assert response_headers['Cache-Control'] == 'no-store'
        finally:
            gate.release()
        for _ in range(2):
            status, _, _ = _request(port, 'POST', '/v1/sonder/logout', body='{}', headers=headers)
            assert status == 503
            assert gate.acquire(timeout=5)
            gate.release()


def test_local_log_dashboard_requires_direct_loopback_and_no_tls_proxy(monkeypatch):
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    assert ts._local_log_dashboard_allowed("127.0.0.1") is True
    assert ts._local_log_dashboard_allowed("203.0.113.10") is False

    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", True)
    assert ts._local_log_dashboard_allowed("127.0.0.1") is False


def _lifecycle_handler(peer, *, host_trusted=True):
    handler = ts.Handler.__new__(ts.Handler)
    handler.client_address = (peer, 50000)
    handler._host_trusted = host_trusted
    handler.headers = {}
    events = []
    handler._auth_rate_limited = lambda: False
    handler._request_auth_context = lambda: {"authorized": False}
    handler._send_auth_error = lambda: events.append("401")
    handler._send_json_payload = lambda payload, status=200: events.append(status)
    return handler, events


def test_lifecycle_loopback_bypass_is_off_behind_a_declared_proxy(monkeypatch):
    """G1464: behind a loopback reverse proxy every peer is 127.0.0.1."""
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    direct, events = _lifecycle_handler("127.0.0.1")
    assert direct._peer_is_loopback() is True
    assert direct._handle_lifecycle_get("/version") is True
    assert events == [200]
    untrusted_host, _ = _lifecycle_handler("127.0.0.1", host_trusted=False)
    assert untrusted_host._peer_is_loopback() is False

    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", True)
    for path in ("/ready", "/health", "/version"):
        proxied, events = _lifecycle_handler("127.0.0.1")
        assert proxied._peer_is_loopback() is False
        assert proxied._handle_lifecycle_get(path) is True
        assert events == ["401"], path


def test_check_auth_open_when_no_key():
    assert ts.check_auth("", "") is True


def test_admin_account_rejection_is_structured_http_error(monkeypatch):
    """A rejected admin mutation must not be represented as a successful POST.

    The REPL/MCP wrapper deliberately returns legacy ``ERROR:`` text, but the
    direct HTTP route is consumed by programmatic clients and must preserve a
    non-2xx status plus the standard error object.
    """
    admin = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "admin", "role": "admin"},
    }
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda _self: admin)
    monkeypatch.setattr(
        ts._legacy_runtime(), "admin_set_account",
        lambda **_kwargs: "ERROR: unknown account",
    )
    request = json.dumps({"username": "missing"}).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/sonder/admin/account", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body) == {
        "error": {"message": "unknown account", "type": "invalid_request"},
    }
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


def test_query_string_does_not_change_openai_route_or_terminal_metric(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: "answer")
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions?trace=example", body=request,
            headers={"Content-Type": "application/json"},
        )
        models_status, _, models_body = _request(port, "GET", "/v1/models?trace=example")

    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"].startswith("answer")
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert models_status == 200
    assert json.loads(models_body)["object"] == "list"


def test_chat_content_excludes_terminal_activity_block(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    answer = (
        "pin-ok\n\n=== ACTIVITY (observable work) ===\n"
        "response: complete\n=== END ACTIVITY ===\n\n"
        + ts.server.FOOTER_PREFIX + "r000001]"
    )
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: answer)
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    content = json.loads(body)["choices"][0]["message"]["content"]
    assert content == "pin-ok"
    assert "=== ACTIVITY" not in content


def test_chat_usage_comes_from_the_current_request_span(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)

    def answer(*_args, **_kwargs):
        ts.server.activity_tracker.record_model_call(
            "model:latest", tokens_in=23, tokens_out=5,
        )
        return "answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", answer)
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert json.loads(body)["usage"] == {
        "prompt_tokens": 23, "completion_tokens": 5, "total_tokens": 28,
    }


def test_chat_completion_activity_comes_from_its_own_span(monkeypatch):
    monkeypatch.setattr(
        ts.server.activity_tracker, "public_snapshot",
        lambda **_kwargs: {"latest": {"id": "r_other"}},
    )
    activity = {
        "id": "r_current", "label": "chat:sonder", "surface": "http",
        "model": "sonder", "status": "complete", "started_ts": "now",
        "events": [], "files": [],
    }

    payload = ts._chat_completion_object("answer", activity_response=activity)

    assert payload["sonder_activity"]["id"] == "r_current"


def test_stream_options_include_current_request_usage_in_terminal_chunk(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)

    def answer(*_args, **_kwargs):
        ts.server.activity_tracker.record_model_call(
            "model:latest", tokens_in=23, tokens_out=5,
        )
        return "answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", answer)
    request = json.dumps({
        "model": "sonder", "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    chunks = [
        json.loads(line[6:]) for line in body.decode("utf-8").splitlines()
        if line.startswith("data: {")
    ]
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == {
        "prompt_tokens": 23, "completion_tokens": 5, "total_tokens": 28,
    }


def test_stream_includes_the_current_request_activity_in_terminal_chunk(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)

    def answer(*_args, **_kwargs):
        ts.server.activity_tracker.record_model_call("model:latest")
        return "answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", answer)
    request = json.dumps({
        "model": "sonder", "stream": True,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    chunks = [
        json.loads(line[6:]) for line in body.decode("utf-8").splitlines()
        if line.startswith("data: {")
    ]
    assert chunks[-1]["sonder_activity"]["model_calls"] == 1


@pytest.mark.parametrize("model", [None, 7, True, {}, []])
def test_chat_rejects_non_string_model_before_selector_routing(monkeypatch, model):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    request = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body)["error"] == {
        "message": "model must be a string", "type": "invalid_request",
    }
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


@pytest.mark.parametrize("stream", ["false", 1, {}, []])
def test_chat_rejects_non_boolean_stream_before_response_routing(monkeypatch, stream):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    request = json.dumps({
        "model": "sonder",
        "stream": stream,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body)["error"] == {
        "message": "stream must be a boolean", "type": "invalid_request",
    }
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


@pytest.mark.parametrize(
    ("stream_options", "message"),
    [
        (None, "stream_options must be an object"),
        ([], "stream_options must be an object"),
        ({"include_usage": "yes"}, "stream_options.include_usage must be a boolean"),
    ],
)
def test_chat_rejects_invalid_stream_options_before_response_routing(
        monkeypatch, stream_options, message):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    request = json.dumps({
        "model": "sonder", "stream": True, "stream_options": stream_options,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body)["error"] == {
        "message": message, "type": "invalid_request",
    }
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


@pytest.mark.parametrize("raw_request", [
    b'{"model":"sonder","stream":true,"stream":false,"messages":[]}',
    b'{"model":"sonder","messages":[{"role":"user","role":"system","content":"hello"}]}',
])
def test_http_rejects_duplicate_json_object_keys_before_chat_routing(monkeypatch, raw_request):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(
        ts._legacy_runtime(), "answer_with_history",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not route malformed JSON")),
    )
    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=raw_request,
            headers={"Content-Type": "application/json"},
        )
    assert status == 400
    assert json.loads(body)["error"] == {
        "message": "request JSON must not contain duplicate object keys",
        "type": "invalid_request",
    }


@pytest.mark.parametrize("constant", [b"NaN", b"Infinity", b"-Infinity"])
def test_http_rejects_nonfinite_json_numbers_before_chat_routing(monkeypatch, constant):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    request = b'{"model":"sonder","temperature":' + constant + b',"messages":[]}'
    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )
    assert status == 400
    assert json.loads(body)["error"] == {
        "message": "request body must contain valid JSON",
        "type": "invalid_request",
    }


@pytest.mark.parametrize("response_format", [
    {"type": "json_schema", "json_schema": {"name": "result", "schema": {"type": "object"}}},
    {"type": "json_schema", "json_schema": {
        "name": "result", "strict": True,
        "schema": {"type": "number", "minimum": float("nan")},
    }},
    None,
    "json_object",
    [],
    {"type": "json_schema", "json_schema": {
        "name": "result", "strict": True,
        "schema": {"type": "array", "uniqueItems": True},
    }},
    {"type": "json_schema", "json_schema": {
        "name": "result", "strict": True,
        "schema": {
            "type": "array", "uniqueItems": True,
            "maxItems": ts._STRUCTURED_UNIQUE_ITEMS_MAX_ITEMS + 1,
        },
    }},
])
def test_chat_rejects_invalid_response_format_before_routing(monkeypatch, response_format):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    calls = []
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: calls.append("prewarm"))
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *_args, **_kwargs: calls.append("model") or "answer")
    request = json.dumps({
        "model": "sonder",
        "response_format": response_format,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body)["error"]["type"] == "invalid_request"
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert calls == []


def test_response_format_accepts_an_arbitrarily_large_finite_integer_bound():
    schema = ts._response_format_schema({
        "type": "json_schema",
        "json_schema": {
            "name": "large_integer",
            "strict": True,
            "schema": {"type": "integer", "minimum": 10 ** 400},
        },
    })

    assert schema["minimum"] == 10 ** 400


def test_response_format_accepts_unique_items_at_the_host_safe_cap():
    schema = ts._response_format_schema({
        "type": "json_schema",
        "json_schema": {
            "name": "bounded_unique_array",
            "strict": True,
            "schema": {
                "type": "array",
                "uniqueItems": True,
                "maxItems": ts._STRUCTURED_UNIQUE_ITEMS_MAX_ITEMS,
                "items": {"type": "integer"},
            },
        },
    })

    assert schema["maxItems"] == ts._STRUCTURED_UNIQUE_ITEMS_MAX_ITEMS


def test_chat_response_format_uses_isolated_direct_model_path(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    seen = {}
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    monkeypatch.setattr(ts._legacy_runtime(), "structured_answer_with_history", lambda prompt, history, schema, **kwargs: (
        seen.update(prompt=prompt, history=history, schema=schema, kwargs=kwargs) or '{"ok":true}'
    ))
    monkeypatch.setattr(ts, "_handle_slash", lambda *_args, **_kwargs: pytest.fail("control path ran"))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *_args, **_kwargs: pytest.fail("web path ran"))
    request = json.dumps({
        "model": "sonder", "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": "return json"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, "POST", "/v1/chat/completions", body=request, headers={"Content-Type": "application/json"})

    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(body)["choices"][0]["message"]["content"] == '{"ok":true}'
    assert seen["schema"] == {"type": "object"}


def test_chat_response_format_rejects_slash_route_without_model_call(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: pytest.fail("prewarm ran"))
    request = json.dumps({
        "model": "sonder", "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": "/status"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "POST", "/v1/chat/completions", body=request, headers={"Content-Type": "application/json"})

    assert status == 400
    assert json.loads(body)["error"]["message"] == "response_format is unavailable for slash/tool/control routes"


def test_chat_response_format_streams_the_validated_direct_model_content(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    monkeypatch.setattr(ts._legacy_runtime(), "structured_answer_with_history", lambda *_args, **_kwargs: '{"answer":"yes"}')
    request = json.dumps({
        "model": "sonder", "stream": True,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "answer", "strict": True,
            "schema": {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "string"}}, "additionalProperties": False},
        }},
        "messages": [{"role": "user", "content": "return json"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, "POST", "/v1/chat/completions", body=request, headers={"Content-Type": "application/json"})

    assert status == 200
    assert headers["Content-Type"].startswith("text/event-stream")
    assert '"content": "{\\"answer\\":\\"yes\\"}"' in body.decode("utf-8")


def test_chat_false_stream_returns_json_not_sse(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: "answer")
    request = json.dumps({
        "model": "sonder",
        "stream": False,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(body)["choices"][0]["message"]["content"].startswith("answer")


def test_chat_normal_assistant_content_is_not_character_truncated(monkeypatch):
    """Receipt previews must not collapse a normal OpenAI response to `...`."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    answer = "begin:" + ("x" * 32_000) + ":end"
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: answer)
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": "long reply"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    # The normal conversation surface may append the configured activity
    # footer, but it must preserve the full assistant content before it.
    assert json.loads(body)["choices"][0]["message"]["content"].startswith(answer)


def test_chat_null_stream_uses_non_streaming_default(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: "answer")
    request = json.dumps({
        "model": "sonder",
        "stream": None,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(body)["choices"][0]["message"]["content"].startswith("answer")


@pytest.mark.parametrize(
    "body, headers, expected_result",
    [
        (b"{not json", {"Content-Type": "application/json"}, "malformed_request"),
        (
            json.dumps({"model": "sonder", "messages": [{"role": "user", "content": "hello"}]}).encode("utf-8"),
            {"Content-Type": "application/json"},
            "unauthenticated",
        ),
    ],
)
def test_early_chat_failures_record_one_terminal_metric(
    monkeypatch, body, headers, expected_result,
):
    recorded = []
    monkeypatch.setattr(ts, "API_KEY", "required-key")
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(
        ts.Handler, "_record_chat_completion_metric",
        lambda _self, _lifecycle, result, _started: recorded.append(result),
    )

    with _http_server(monkeypatch) as port:
        status, _, _ = _request(
            port, "POST", "/v1/chat/completions", body=body, headers=headers,
        )

    assert status in (400, 401)
    assert recorded == [expected_result]


def test_check_auth_bearer_match():
    assert ts.check_auth("Bearer s3cret", "s3cret") is True


def test_check_auth_raw_match():
    assert ts.check_auth("s3cret", "s3cret") is True


def test_check_auth_wrong_key():
    assert ts.check_auth("Bearer wrong", "s3cret") is False


def test_check_auth_missing_header_when_key_set():
    assert ts.check_auth("", "s3cret") is False


def test_authorized_requires_account_when_flag_set(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda header: None)

    assert ts._authorized("") is False


def test_authorized_accepts_account_when_flag_set(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda header: {"username": "u"})

    assert ts._authorized("Bearer token") is True


@pytest.mark.parametrize("account", [
    {"role": "user"},
    {"username": ""},
    {"username": "u" * 129},
    {"username": "bad\x00identity"},
])
def test_malformed_account_identity_fails_auth_closed(monkeypatch, account):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda _header: account)

    context = ts._auth_context("Bearer token")
    assert context["authorized"] is False
    assert context["account"] is None


def test_principal_derivation_refuses_identity_fallback_collision():
    with pytest.raises(PermissionError, match="identity is unavailable"):
        ts._state_principal({"account": {"role": "user"}})


def test_execution_feed_detail_requires_flag_developer_and_non_local_open(
    monkeypatch,
):
    monkeypatch.setenv("SONDER_EXECUTION_FEED_DETAIL", "1")
    ordinary = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"role": "user"},
    }
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"role": "developer"},
    }
    owner_key = {
        "mode": "api-key", "authorized": True, "api_key": True,
        "account": None,
    }
    local_open = {
        "mode": "local-open", "authorized": True, "api_key": False,
        "account": None,
    }

    assert ts._execution_feed_detail_allowed(ordinary) is False
    assert ts._execution_feed_detail_allowed(developer) is True
    assert ts._execution_feed_detail_allowed(owner_key) is True
    assert ts._execution_feed_detail_allowed(local_open) is False
    monkeypatch.setenv("SONDER_EXECUTION_FEED_DETAIL", "true")
    assert ts._execution_feed_detail_allowed(developer) is False


def test_system_operation_roles_separate_authentication_from_authority():
    """An ordinary account never gains global-policy authority by prompting."""
    ordinary = {"mode": "account", "authorized": True, "api_key": False,
                "account": {"username": "ordinary", "role": "user"}}
    developer = {"mode": "account", "authorized": True, "api_key": False,
                 "account": {"username": "dev", "role": "developer"}}
    admin = {"mode": "account", "authorized": True, "api_key": False,
             "account": {"username": "admin", "role": "admin"}}
    assert "administrator" in ts._system_operation_authority_error(
        "permission_mode_change", ordinary,
    )
    assert "developer" in ts._system_operation_authority_error(
        "workspace_execution", ordinary,
    )
    assert ts._system_operation_authority_error("workspace_execution", developer) == ""
    assert ts._system_operation_authority_error("permission_mode_change", admin) == ""


@pytest.mark.parametrize(
    "tool_name",
    [
        "set_context_size",
        "unload",
        "update_emotion_vectors",
        "tune_emotion_vectors",
        "learn_preference",
        "workflow_run",
    ],
)
def test_catalogued_global_controls_require_admin_on_shared_http(
    monkeypatch, tool_name,
):
    monkeypatch.setattr(
        ts.permission_modes, "decide_for_caller", lambda *_args, **_kwargs: None,
    )
    ordinary = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "ordinary", "role": "user"},
    }
    admin = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "admin", "role": "admin"},
    }
    local_open = {
        "mode": "local-open", "authorized": True, "api_key": False,
        "account": None,
    }

    assert "administrator" in ts._http_tool_refusal(
        (tool_name,), "/" + tool_name, context=ordinary,
    )
    admin_result = ts._http_tool_refusal(
        (tool_name,), "/" + tool_name, context=admin,
    )
    if tool_name in ts._ACCOUNT_UNSCOPED_SAVED_WORKFLOW_TOOLS:
        # The process-wide saved-workflow store is closed to every hosted
        # account, admin included. The authority and role checks run before
        # the account boundary, so reaching this refusal proves the admin gate
        # passed.
        assert "account-scoped saved workflows are not available" in admin_result
        assert "administrator" not in admin_result
    else:
        assert admin_result == ""
    assert ts._http_tool_refusal(
        (tool_name,), "/" + tool_name, context=local_open,
    ) == ""


_BOUNDARY_ADMIN = {
    "mode": "account", "authorized": True, "api_key": False,
    "account": {"username": "admin", "role": "admin"},
}
_BOUNDARY_ORDINARY = {
    "mode": "account", "authorized": True, "api_key": False,
    "account": {"username": "ordinary", "role": "user"},
}
_BOUNDARY_LOCAL_OPEN = {
    "mode": "local-open", "authorized": True, "api_key": False,
    "account": None,
}


def test_tool_authority_refusal_applies_account_task_boundary_after_role_checks(
    monkeypatch,
):
    """The final boundary pass refuses unscoped tools for hosted accounts only."""
    monkeypatch.setattr(
        ts.permission_modes, "decide_for_caller", lambda *_args, **_kwargs: None,
    )

    def refusal(tool, context):
        return ts._http_tool_authority_refusal((tool,), "/" + tool, context)

    task_boundary = "account-scoped task state is not available"
    workflow_boundary = "account-scoped saved workflows are not available"
    for tool, boundary in (
        ("master_status", task_boundary), ("workflow_run", workflow_boundary),
    ):
        admin_result = refusal(tool, _BOUNDARY_ADMIN)
        assert boundary in admin_result
        assert "administrator" not in admin_result
        # Authority and role checks run first, so an ordinary account sees
        # that refusal and never the boundary message.
        ordinary_result = refusal(tool, _BOUNDARY_ORDINARY)
        assert ordinary_result != ""
        assert boundary not in ordinary_result
        assert refusal(tool, _BOUNDARY_LOCAL_OPEN) == ""
        assert refusal(tool, None) == ""
    assert "administrator" in refusal("workflow_run", _BOUNDARY_ORDINARY)
    assert "not available to this account role" in refusal(
        "master_status", _BOUNDARY_ORDINARY,
    )


def test_dump_slash_refused_for_hosted_admin_and_runs_for_local_open(monkeypatch):
    """/dump gathers master_status, so a hosted account must not reach it."""
    monkeypatch.setattr(
        ts.permission_modes, "decide_for_caller", lambda *_args, **_kwargs: None,
    )
    # /dump's chain also hits the global-memory refusal, which would mask the
    # task boundary; neutralise it so this test isolates the boundary pass.
    monkeypatch.setattr(ts, "_account_global_memory_refusal", lambda *_a, **_k: "")
    calls = []
    monkeypatch.setattr(
        ts, "_dump_chat", lambda **kwargs: calls.append(kwargs) or "dump written",
    )

    refused = ts._handle_slash(
        "/dump", state=ts.ConversationState(), context=_BOUNDARY_ADMIN,
    )
    assert "account-scoped task state is not available" in refused
    assert "administrator" not in refused
    assert calls == []

    allowed = ts._handle_slash(
        "/dump", state=ts.ConversationState(), context=_BOUNDARY_LOCAL_OPEN,
    )
    assert allowed == "dump written"
    assert len(calls) == 1


def test_shared_workflow_inventory_requires_lifecycle_authority(monkeypatch):
    """A saved workflow is shared operator data, not a user's status view."""
    monkeypatch.setattr(
        ts.permission_modes, "decide_for_caller", lambda *_args, **_kwargs: None,
    )
    ordinary = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "ordinary", "role": "user"},
    }
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "developer", "role": "developer"},
    }
    calls = []
    monkeypatch.setattr(ts._legacy_runtime(), "workflow_list", lambda: calls.append(True) or "workflows")

    refused = ts._dispatch_catalogued_tool(
        "/workflow_list", ts.ConversationState(), context=ordinary,
    )
    assert "developer or administrator authorization is required" in refused
    assert calls == []

    denied_developer = ts._dispatch_catalogued_tool(
        "/workflow_list", ts.ConversationState(), context=developer,
    )
    assert "account-scoped saved workflows are not available" in denied_developer
    assert calls == []


@pytest.mark.parametrize(
    "command, mutation",
    (
        ("/emotion status", "set warmth=0.3"),
        ("/preferences list", "learn concise"),
        ("/contextsize", "1m"),
        ("/runtime status", "set code=example"),
        ("/models", "reset"),
    ),
)
def test_read_only_global_control_aliases_follow_the_role_allowlist(
    monkeypatch, command, mutation,
):
    monkeypatch.setattr(
        ts.permission_modes, "decide_for_caller", lambda *_args, **_kwargs: None,
    )
    ordinary = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "ordinary", "role": "user"},
    }
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "dev", "role": "developer"},
    }
    cmd, _, argument = command.partition(" ")
    # The read-only status branch is open to a developer account; a user-role
    # account is held to the role tool allowlist (deny by default).
    assert ts._http_slash_refusal(cmd, argument, context=developer) == ""
    assert "not available to this account role" in ts._http_slash_refusal(
        cmd, argument, context=ordinary,
    )
    assert "administrator" in ts._http_slash_refusal(
        cmd, mutation, context=ordinary,
    )


@pytest.mark.parametrize("action_type", ("emotion_update", "emotion_tune", "learn_preference", "unload"))
def test_loop_global_controls_require_admin_on_shared_http(action_type):
    ordinary = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "ordinary", "role": "user"},
    }
    admin = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "admin", "role": "admin"},
    }
    payload = json.dumps([{"type": action_type}])
    assert "administrator" in ts._loop_global_operation_refusal(payload, ordinary)
    assert ts._loop_global_operation_refusal(payload, admin) == ""


@contextmanager
def _http_server(monkeypatch):
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    # Do what serve.run() does before it binds, so the first request does not
    # pay it inside the handler (a cold app-graph import is ~5 s and the
    # operations store is migrated on first use; together they outlasted this
    # client's 5 s timeout under load).
    ts._live_telemetry_application(build=True)
    warm_operations = getattr(ts.sonder_lifecycle.get(), "operations", None)
    if callable(warm_operations):  # some tests install a minimal fake lifecycle
        warm_operations()
    # Build both real catalogs before the client's five-second deadline.
    # Slash dispatch and permission lookup must not rely on a worker's history.
    ts.command_catalog.http_slash_tools()
    ts.command_catalog.catalog()
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, body=None, headers=None, timeout=5):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    payload = response.read()
    result = response.status, dict(response.getheaders()), payload
    conn.close()
    return result


def test_chat_keepalive_requests_receive_distinct_correlation_ids(monkeypatch):
    """A response ID names one HTTP request, not a reused socket handler."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ts._legacy_runtime(), "answer_with_history", lambda *args, **kwargs: "answer",
    )
    # BaseHTTPRequestHandler defaults to HTTP/1.0, but deployments can opt
    # into HTTP/1.1 keep-alive (and its handler reuse) by setting this normal
    # stdlib class attribute.
    monkeypatch.setattr(ts.Handler, "protocol_version", "HTTP/1.1")
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        received = []
        try:
            for _ in range(2):
                conn.request(
                    "POST", "/v1/chat/completions", body=request,
                    headers={"Content-Type": "application/json"},
                )
                response = conn.getresponse()
                payload = json.loads(response.read())
                assert response.status == 200
                assert response.getheader("X-Sonder-Correlation-Id") == (
                    payload["sonder_receipt"]["request_id"]
                )
                received.append(payload["sonder_receipt"]["request_id"])
        finally:
            conn.close()

    assert received[0] != received[1]


def test_admin_drain_idempotency_key_is_scoped_to_authenticated_principal(monkeypatch):
    """A shared hosted deployment must not replay an admin's cached receipt."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda _self: False)

    def account_for(header):
        token = ts._bearer_token(header)
        return {"username": token, "role": "admin"}

    monkeypatch.setattr(ts, "_auth_account", account_for)
    keys = []

    class FakeLifecycle:
        def idempotent(self, key, _factory):
            keys.append(key)
            return {"draining": True, "correlation_id": "stable"}

    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: FakeLifecycle())
    headers = {"Content-Type": "application/json", "Idempotency-Key": "same-key"}
    with _http_server(monkeypatch) as port:
        for token in ("admin-a", "admin-b", "admin-a"):
            status, _, body = _request(
                port, "POST", "/v1/admin/drain", body=b"{}",
                headers={**headers, "Authorization": "Bearer " + token},
            )
            assert status == 202
            assert json.loads(body)["draining"] is True

    assert keys[0] != keys[1]
    assert keys[0] == keys[2]
    assert all(key.startswith("hi-") and "same-key" not in key for key in keys)


def test_served_source_update_requires_admin_but_check_remains_read_only(every_tool_allowed_by_rule, monkeypatch):
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "developer", "role": "developer"},
    }
    admin = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "admin", "role": "admin"},
    }
    monkeypatch.setattr(ts._legacy_runtime(), "control_command", lambda prompt, **_kwargs: "ran " + prompt)

    for command in ("/update", "/updatesource apply"):
        refused = ts._handle_slash(command, context=developer)
        assert refused.startswith("refused "), refused
        assert "administrator" in refused
        assert ts._handle_slash(command, context=admin).startswith("ran ")

    assert ts._handle_slash("/updatecheck", context=developer).startswith("ran ")


def test_served_runtime_stash_aliases_delegate_after_action_sensitive_gates(every_tool_allowed_by_rule, monkeypatch):
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "developer", "role": "developer"},
    }
    admin = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "admin", "role": "admin"},
    }
    monkeypatch.setattr(ts._legacy_runtime(), "control_command", lambda prompt, **_kwargs: "ran " + prompt)

    assert ts._handle_slash("/stash", context=developer) == "ran /stash"
    for command in ("/stash save", "/runtime-stash pop"):
        refused = ts._handle_slash(command, context=developer)
        assert refused.startswith("refused "), refused
        assert "administrator" in refused
        assert ts._handle_slash(command, context=admin).startswith("ran ")


def test_system_status_uses_projected_activity_and_shared_feed(
    monkeypatch, tmp_path,
):
    from dataclasses import replace
    from sonder_runtime.bootstrap import app as bootstrap_app
    from sonder_runtime.platform.artifact_mobility_config import ArtifactMobilityConfig
    from sonder_runtime.platform.artifact_mobility_source_config import (
        ArtifactMobilitySourceConfig,
    )
    from sonder_runtime.platform.config import SonderConfig

    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setenv("SONDER_EXECUTION_FEED_DETAIL", "1")
    ts.server.activity_tracker.reset_for_tests()
    response_ids = []
    for label in ("first", "second"):
        with ts.server.activity_tracker.response_span(
            "http-" + label, "private prose token=prompt-secret",
        ) as response:
            response_ids.append(response["id"])
            ts.server.activity_tracker.record_tool_result(
                "file_write",
                {"path": str(tmp_path / "private" / (label + ".txt")),
                 "content": "api_key=argument-secret"},
                output="CLIENT_SECRET=output-secret",
            )
            if label == "second":
                ts.server.activity_tracker.record_event(
                    "npu_fallback_handled",
                    capability="embeddings",
                    reason="ram_gate",
                    operation_mode="execution",
                    fallback_handler="ollama",
                    handler_state="handled",
                    raw_error="C:\\private\\model token=npu-secret",
                )
    monkeypatch.setattr(ts._legacy_runtime(), "status", lambda: "ready")
    monkeypatch.setattr(ts._legacy_runtime(), "sonder_stats", lambda: "stats")
    monkeypatch.setattr(ts._legacy_runtime(), "learn_tiers", lambda: "tiers")
    monkeypatch.setattr(ts._legacy_runtime(), "system_improvement_report", lambda: "ok")
    monkeypatch.setattr(ts._legacy_runtime(), "context_health_data", lambda: {})
    monkeypatch.setattr(ts.server.context_policy, "policy", lambda *_: {})
    monkeypatch.setattr(ts.server.master_orchestrator, "snapshot", lambda: {
        "active_agents": 0, "running_agents": 0, "queued_agents": 0,
        "active_model_calls": 0,
    })
    monkeypatch.setattr(ts.server.autopilot_controller, "snapshot", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "runtime_policy_data", lambda: {})
    monkeypatch.setattr(ts.server.selfmod, "status_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "mcp_runtime_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "learning_health_data", lambda: {})
    monkeypatch.setattr(ts.server.sonder_paths, "default_home", lambda: tmp_path)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})

    class ComposedApplication:
        config = replace(
            SonderConfig(),
            artifact_mobility=ArtifactMobilityConfig(enabled=True),
            artifact_mobility_source=ArtifactMobilitySourceConfig(enabled=True),
        )
        memory_replication = None

        @staticmethod
        def provider_health_data():
            return ()

        @staticmethod
        def _artifact_mobility_available():
            return True

    monkeypatch.setattr(bootstrap_app, "default_app", lambda: ComposedApplication())
    monkeypatch.setattr(ts._legacy_runtime(), "npu_fallback_status_data", lambda: {
        "schema_version": 1,
        "known": True,
        "capabilities": {
            "routing": {
                "policy_mode": "shadow", "role": "observer",
                "local_fallback_handler": "ollama",
            },
            "embeddings": {
                "policy_mode": "prefer", "role": "executor",
                "local_fallback_handler": "ollama",
            },
        },
        "last_fallback": {
            "capability": "embeddings", "reason": "ram_gate",
            "operation_mode": "execution", "fallback_handler": "ollama",
            "handler_state": "handled", "count": 1,
        },
        "reason_counts": {"ram_gate": 1},
    })

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, "GET", "/v1/sonder/status")

    text = body.decode("utf-8")
    payload = json.loads(text)
    assert status == 200
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert payload["activity"]["projected"] is True
    assert payload["activity"]["detail_enabled"] is False
    assert payload["execution"]["feed"]["schema_version"] == 1
    assert payload["execution"]["feed"]["events"]
    assert payload["npu_fallback"]["last_fallback"] == {
        "capability": "embeddings", "reason": "ram_gate",
        "operation_mode": "execution", "fallback_handler": "ollama",
        "handler_state": "handled", "count": 1,
    }
    assert payload["deployment"]["profile"] == "single-host"
    assert payload["deployment"]["profile_id"] == "single-pc"
    assert payload["deployment"]["configured_members"] == ["local"]
    assert payload["deployment"]["capabilities"]["automatic_takeover"][
        "available"
    ] is False
    recovery_posture = payload["deployment"]["recovery_posture"]
    assert recovery_posture["automatic_takeover_available"] is False
    assert recovery_posture["automatic_failback_available"] is False
    assert recovery_posture["independent_witness_required"] is True
    assert "independent witness" in recovery_posture["reason"]
    capabilities = payload["operational_capabilities"]
    assert capabilities["schema_version"] == 1
    assert capabilities["inference"]["request_level_pooling"]["available"] is False
    assert capabilities["inference"]["model_sharding"]["available"] is False
    assert capabilities["mobility"]["memory_replication_transport"]["available"] is False
    assert capabilities["mobility"]["automatic_takeover_available"] is False
    assert capabilities["mobility"]["automatic_failback_available"] is False
    assert capabilities["mobility"]["automatic_artifact_migration"]["available"] is False
    assert capabilities["mobility"]["fixed_peer_artifact_copy"]["available"] is True
    npu_event = next(
        row for row in payload["execution"]["feed"]["events"]
        if row["kind"] == "npu_fallback_handled"
    )
    assert npu_event["reason"] == "ram_gate"
    assert npu_event["fallback_handler"] == "ollama"
    feed_response_ids = {
        row["response_id"] for row in payload["execution"]["feed"]["events"]
    }
    assert set(response_ids).issubset(feed_response_ids)
    for secret in (
        "private prose", "prompt-secret", "argument-secret", "output-secret",
        "npu-secret", str(tmp_path / "private"),
    ):
        assert secret not in text


def test_system_status_fails_closed_for_invalid_direct_artifact_mobility_config(
    monkeypatch, tmp_path,
):
    """Status must not promise a peer copy which dispatch will reject."""
    from dataclasses import replace
    from types import SimpleNamespace
    from sonder_runtime.bootstrap import app as bootstrap_app
    from sonder_runtime.bootstrap.artifact_mobility import compose_artifact_mobility
    from sonder_runtime.platform.artifact_mobility_config import ArtifactMobilityConfig
    from sonder_runtime.platform.artifact_mobility_source_config import (
        ArtifactMobilitySourceConfig,
    )
    from sonder_runtime.platform.config import Secrets, SonderConfig, StateConfig

    source_path = tmp_path / "private-source"
    peer_origin = "https://private-peer.example:9443"
    peer_key = "private-peer-key-" + "c" * 32
    valid = SonderConfig(
        state=StateConfig(home=str(tmp_path / "state")),
        artifact_mobility_source=ArtifactMobilitySourceConfig(
            enabled=True,
            store_dir=str(source_path),
            principal_id="principal-a",
            project_id="project-a",
            source_owner_id="owner-a",
        ),
        artifact_mobility=ArtifactMobilityConfig(
            enabled=True,
            destination_label="node-one",
            destination_origin=peer_origin,
            destination_tls_certificate_sha256="a" * 64,
            expected_recipient_attestation_sha256="b" * 64,
            destination_credential_id="private-generation",
        ),
        secrets=Secrets(artifact_mobility_peer_key=peer_key),
    )
    _, _, _, valid_available, valid_close = compose_artifact_mobility(lambda: valid)
    try:
        assert valid_available() is True
    finally:
        valid_close()

    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "status", lambda: "ready")
    monkeypatch.setattr(ts._legacy_runtime(), "sonder_stats", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "learn_tiers", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "system_improvement_report", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "context_health_data", lambda: {})
    monkeypatch.setattr(ts.server.context_policy, "policy", lambda *_: {})
    monkeypatch.setattr(ts.server.master_orchestrator, "snapshot", lambda: {})
    monkeypatch.setattr(ts.server.autopilot_controller, "snapshot", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "runtime_policy_data", lambda: {})
    monkeypatch.setattr(ts.server.selfmod, "status_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "mcp_runtime_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "npu_fallback_status_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "learning_health_data", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})
    monkeypatch.setattr(ts.server.activity_tracker, "snapshot", lambda: {})
    monkeypatch.setattr(
        ts.server.activity_tracker, "public_snapshot", lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(ts._legacy_runtime(), "execution_status_data", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(ts.server.OLLAMA_POOL, "summary", lambda: None)

    invalid_configs = (
        replace(
            valid,
            artifact_mobility_source=replace(
                valid.artifact_mobility_source, principal_id=""
            ),
        ),
        replace(valid, secrets=replace(valid.secrets, artifact_mobility_peer_key="")),
    )
    for config in invalid_configs:
        _, _, _, available, close = compose_artifact_mobility(lambda: config)
        application = SimpleNamespace(
            config=config,
            memory_replication=None,
            provider_health_data=lambda: (),
            _artifact_mobility_available=available,
        )
        monkeypatch.setattr(bootstrap_app, "default_app", lambda: application)
        try:
            with _http_server(monkeypatch) as port:
                status, _, body = _request(port, "GET", "/v1/sonder/status")
        finally:
            close()
        text = body.decode("utf-8")
        assert status == 200
        payload = json.loads(text)
        assert payload["operational_capabilities"]["mobility"][
            "fixed_peer_artifact_copy"
        ]["available"] is False
        for private in (peer_origin, peer_key, str(source_path)):
            assert private not in text


def test_ordinary_hosted_account_cannot_read_global_operations_dashboard(monkeypatch):
    """A normal served account must not learn another account's work/state."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(
        ts, "_auth_account",
        lambda _header: {"username": "ordinary", "role": "user"},
    )
    forbidden = []

    def global_only(name):
        def reject(*_args, **_kwargs):
            forbidden.append(name)
            raise AssertionError("ordinary account read global " + name)
        return reject

    monkeypatch.setattr(ts._legacy_runtime(), "status", global_only("status"))
    monkeypatch.setattr(ts._legacy_runtime(), "sonder_stats", global_only("stats"))
    monkeypatch.setattr(ts.server.master_orchestrator, "snapshot", global_only("agents"))
    monkeypatch.setattr(ts.server.autopilot_controller, "snapshot", global_only("autopilot"))
    monkeypatch.setattr(ts.server.activity_tracker, "snapshot", global_only("activity"))
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {"code": "local-code"})

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "GET",
            "/v1/sonder/status",
            headers={"Authorization": "Bearer ordinary-token"},
        )

    payload = json.loads(body)
    assert status == 200
    assert forbidden == []
    assert payload["status"] == "restricted"
    assert payload["account"] == {"username": "ordinary", "role": "user"}
    assert payload["models"] == [
        {"id": "sonder", "owned_by": "local"},
        {"id": "code", "owned_by": "local"},
    ]
    assert payload["operational"]["available"] is False
    for key in (
        "stats", "agents", "activity", "execution", "autopilot", "db_path",
        "state_home", "learning_health", "runtime_policy",
    ):
        assert key not in payload


@pytest.mark.parametrize(("messages", "message"), [
    ([None], "messages[0] must be an object"),
    (["junk"], "messages[0] must be an object"),
    ({"role": "user", "content": "hello"}, "messages must be an array"),
    (
        [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        "messages[0].content must be a string",
    ),
    ([{"content": "hello"}], "messages[0].role is required"),
    ([{"role": "user"}], "messages[0].content is required"),
    (
        [{"role": "tool", "content": "tool output"}],
        "messages[0].role must be one of",
    ),
    ([{"role": "system", "content": "system only"}], "non-empty user message"),
    ([{"role": "user", "content": "   "}], "non-empty user message"),
])
def test_chat_rejects_invalid_messages_with_structured_400(
    monkeypatch, messages, message,
):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    request = json.dumps({"model": "sonder", "messages": messages}).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={"Content-Type": "application/json"},
        )

    payload = json.loads(body)
    assert status == 400
    assert payload["error"]["type"] == "invalid_request"
    assert message in payload["error"]["message"]
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


def test_chat_accepts_valid_text_messages_and_forwards_history(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    forwarded = []

    def fake_answer(prompt, history, **kwargs):
        forwarded.append((prompt, history))
        return "VALID ANSWER"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    messages = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "follow up"},
    ]
    request = json.dumps({"model": "sonder", "messages": messages}).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={"Content-Type": "application/json"},
    )

    assert status == 200
    payload = json.loads(body)
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert payload["sonder_elapsed_ms"] == int(headers["X-Sonder-Elapsed-Ms"])
    assert payload["choices"][0]["message"]["content"].startswith(
        "VALID ANSWER"
    )
    assert forwarded == [(
        "follow up",
        [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
        ],
    )]


def test_chat_success_receipt_uses_actual_generation_target(monkeypatch):
    """The receipt reports the accepted target, not the client selector."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)

    def fake_answer(prompt, history, *, target_observer=None, **kwargs):
        target_observer("actual-model:latest", "code", False)
        return "receipt answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    request = json.dumps({
        "model": "code", "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    payload = json.loads(body)
    receipt = payload["sonder_receipt"]
    assert receipt["request_id"].startswith("req_")
    assert headers["X-Sonder-Correlation-Id"] == receipt["request_id"]
    assert receipt["elapsed_ms"] == payload["sonder_elapsed_ms"]
    assert receipt["model"] == "actual-model:latest"
    assert receipt["tier"] == "code"
    assert "hello" not in json.dumps(receipt)


def test_models_response_includes_elapsed_header(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(port, "GET", "/v1/models")

    assert status == 200
    assert json.loads(body)["object"] == "list"
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0


def test_models_response_lists_discovered_chat_models_not_nonchat_catalog_entries(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "cloud_allowed", lambda: False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {"code": "gemma3:12b"})
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [
        ("gemma3:12b", {"name": "gemma3:12b", "capabilities": ["chat"]}),
        ("cloud-code:cloud", {"name": "cloud-code:cloud", "capabilities": ["chat"]}),
        ("nomic-embed-text:latest", {"capabilities": "embedding"}),
        ("llava:latest", {"name": "llava:latest"}),
    ])

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/models")

    assert status == 200
    rows = json.loads(body)["data"]
    assert [row["id"] for row in rows] == ["sonder", "code", "gemma3:12b"]
    assert "nomic-embed-text:latest" not in {row["id"] for row in rows}
    assert "llava:latest" not in {row["id"] for row in rows}


def test_models_response_hides_discovered_cloud_models_without_opt_in(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "cloud_allowed", lambda: False)
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [
        ("local:latest", {"capabilities": ["chat"]}),
        ("provider-cloud:latest", {"capabilities": ["chat"]}),
    ])

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/models")

    assert status == 200
    assert [row["id"] for row in json.loads(body)["data"]] == ["sonder", "local:latest"]


def test_models_response_hides_tier_bound_to_declared_embedding_model(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {
        "code": "nomic-embed-text:latest",
    })
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [
        ("nomic-embed-text:latest", {"capabilities": ["embedding"]}),
    ])

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/models")

    assert status == 200
    assert [row["id"] for row in json.loads(body)["data"]] == ["sonder"]


def test_models_rows_say_which_provider_serves_each_route(monkeypatch):
    """Non-admin routing labels: provider and served model ids per row only."""
    from types import SimpleNamespace

    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "cloud_allowed", lambda: False)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {
        "general": "qwen3:14b", "code": "gemma3:12b",
    })
    monkeypatch.setattr(ts._legacy_runtime(), "discovered_model_records", lambda: [
        ("gemma3:12b", {"name": "gemma3:12b", "capabilities": ["chat"]}),
    ])
    targets = {"sonder": ("qwen3:14b", False, True, "general"),
               "general": ("qwen3:14b", False, False, "general"),
               "code": ("gemma3:12b", False, True, "code")}
    monkeypatch.setattr(ts._legacy_runtime(), "_serve_target", lambda tier, _strict: targets[tier])
    monkeypatch.setattr(
        ts._legacy_runtime(), "_bridge_provider_for_tier",
        lambda label, cloud=False: "sonder_inference" if label == "general" else None,
    )
    gateway = SimpleNamespace(served_tier_models=lambda: {
        "sonder_inference": {"general": "qwen3:14b-si", "code": "qwen3:14b-si"},
    })
    monkeypatch.setattr(
        ts, "_live_telemetry_application",
        lambda **_kw: SimpleNamespace(model_gateway=gateway),
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/models")

    assert status == 200
    rows = {row["id"]: row for row in json.loads(body)["data"]}
    assert list(rows) == ["sonder", "general", "code", "gemma3:12b"]
    assert rows["sonder"]["sonder"] == {
        "kind": "route", "provider": "sonder_inference", "served_model": "qwen3:14b-si"}
    assert rows["general"]["sonder"] == {
        "kind": "route", "provider": "sonder_inference", "served_model": "qwen3:14b-si"}
    assert rows["code"]["sonder"] == {
        "kind": "route", "provider": "ollama", "served_model": "gemma3:12b"}
    assert rows["gemma3:12b"]["sonder"] == {"kind": "model", "provider": "ollama"}
    assert rows["general"]["owned_by"] == "local"
    assert b"http" not in body


@pytest.mark.parametrize(
    ("selector", "record", "expected"),
    [
        ("nomic-embed-text:latest", {"capabilities": ["embedding"]}, "not chat-capable"),
        ("missing-model", None, "unknown model 'missing-model'"),
    ],
)
def test_chat_rejects_unusable_explicit_model_before_prewarm(monkeypatch, selector, record, expected):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "_request_model_selector", lambda _model: selector)
    monkeypatch.setattr(ts._legacy_runtime(), "_serve_target", lambda *_args: (None, False, False, None))
    monkeypatch.setattr(
        ts._legacy_runtime(), "resolve_discovered_model_record",
        lambda _selector: (selector, record) if record is not None else None,
    )
    calls = []
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: calls.append("prewarm"))
    request = json.dumps({
        "model": selector,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert expected in json.loads(body)["error"]["message"]
    assert json.loads(body)["error"]["type"] == "invalid_request"
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert calls == []


@pytest.mark.parametrize(
    ("serve_target", "record_resolver", "expected_status", "expected_text"),
    [
        ((None, True, False, "cloud-disabled"), None, 403, "cloud model access is disabled"),
        (None, RuntimeError("catalog unavailable"), 503, "catalog is temporarily unavailable"),
    ],
)
def test_chat_rejects_disabled_cloud_or_catalog_outage_before_prewarm(
    monkeypatch, serve_target, record_resolver, expected_status, expected_text,
):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "_request_model_selector", lambda _model: "selected:latest")
    if serve_target is not None:
        monkeypatch.setattr(ts._legacy_runtime(), "_serve_target", lambda *_args: serve_target)
    else:
        monkeypatch.setattr(ts._legacy_runtime(), "_serve_target", lambda *_args: (None, False, False, None))
    if isinstance(record_resolver, Exception):
        def fail_resolver(_selector):
            raise record_resolver
        monkeypatch.setattr(ts._legacy_runtime(), "resolve_discovered_model_record", fail_resolver)
    else:
        monkeypatch.setattr(ts._legacy_runtime(), "resolve_discovered_model_record", lambda _selector: None)
    calls = []
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: calls.append("prewarm"))
    request = json.dumps({
        "model": "selected:latest",
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == expected_status
    assert expected_text in json.loads(body)["error"]["message"]
    assert calls == []


def test_http_developer_fanout_uses_authorized_internal_path(monkeypatch):
    """An API-key owner must not be rejected by MCP's token-only gate."""
    api_key = "k" * 32
    monkeypatch.setattr(ts, "API_KEY", api_key)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(), "_model_fanout_authorized",
        lambda prompt, scope, **_kwargs: calls.append((prompt, scope)) or '{"models_answered": 1}',
    )
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "ask all local models: summarize this"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        )

    assert status == 200
    assert calls == [("summarize this", "local")]
    assert json.loads(body)["choices"][0]["message"]["content"].startswith('{"models_answered": 1}')
    payload = json.loads(body)
    assert json.loads(payload["choices"][0]["message"]["content"]) == {"models_answered": 1}
    assert not payload.get("sonder_receipt", {}).get("chat_work")


def test_http_explicit_model_suppresses_natural_fanout_routing(monkeypatch):
    """A model field is authoritative over a natural-language fanout wrapper."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "_request_model_selector", lambda model: model)
    monkeypatch.setattr(ts, "_chat_model_selection_error", lambda _selector: None)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "_model_fanout_authorized",
        lambda *_args, **_kwargs: pytest.fail("fanout routing must not run"),
    )
    seen = {}

    def answer(prompt, history, **kwargs):
        seen.update(prompt=prompt, tier=kwargs["tier"])
        return "answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", answer)
    request = json.dumps({
        "model": "fast",
        "messages": [{"role": "user", "content": "ask all local models: summarize this"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"] == "answer"
    assert seen == {"prompt": "ask all local models: summarize this", "tier": "fast"}


def test_http_explicit_model_bypasses_control_dispatchers(monkeypatch):
    """A selected model receives text no command claims; only the slash
    dispatcher stays open to it (a recognised command runs as a command)."""
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "_request_model_selector", lambda model: model)
    monkeypatch.setattr(ts, "_chat_model_selection_error", lambda _selector: None)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    slash_calls = []
    monkeypatch.setattr(
        ts, "_handle_slash",
        lambda prompt, *_args, **kwargs: slash_calls.append((prompt, kwargs["selected_model"])),
    )
    monkeypatch.setattr(ts, "_handle_feedback", lambda *_args, **_kwargs: pytest.fail("feedback dispatch must not run"))
    monkeypatch.setattr(ts, "_handle_intent", lambda *_args, **_kwargs: pytest.fail("intent dispatch must not run"))
    monkeypatch.setattr(ts, "_handle_work_intent", lambda *_args, **_kwargs: pytest.fail("work dispatch must not run"))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *_args, **_kwargs: pytest.fail("web dispatch must not run"))
    seen = {}

    def answer(prompt, history, **kwargs):
        seen.update(prompt=prompt, tier=kwargs["tier"])
        return "selected-model answer"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", answer)
    request = json.dumps({
        "model": "cloud-general",
        "messages": [{"role": "user", "content": "/hardware"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"] == "selected-model answer"
    assert seen == {"prompt": "/hardware", "tier": "cloud-general"}
    assert slash_calls == [("/hardware", True)]


def test_http_developer_natural_ensemble_uses_fixed_local_tiers(monkeypatch):
    """The whole-turn wrapper cannot be reclassified before its own dispatch."""
    api_key = "k" * 32
    monkeypatch.setattr(ts, "API_KEY", api_key)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    monkeypatch.setattr(ts, "_handle_feedback", lambda *_args, **_kwargs: pytest.fail("ensemble reached feedback"))
    monkeypatch.setattr(ts, "_handle_intent", lambda *_args, **_kwargs: pytest.fail("ensemble reached work intent"))
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(), "ensemble_answer",
        lambda prompt, **kwargs: calls.append((prompt, kwargs)) or "two local answers",
    )
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "use code and reasoning ensemble to review this patch"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        )

    assert status == 200
    assert calls and calls[0][0] == "review this patch"
    assert calls[0][1]["tiers"] == "code,reasoning"
    assert calls[0][1]["require_all_tiers"] is True
    assert json.loads(body)["choices"][0]["message"]["content"].startswith("two local answers")


def test_http_fanout_wrapper_is_not_reclassified_as_work_or_feedback(monkeypatch):
    """The extracted fanout question is data, not an independent control turn."""
    api_key = "k" * 32
    monkeypatch.setattr(ts, "API_KEY", api_key)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts, "_handle_feedback", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("fanout must not reach feedback")))
    monkeypatch.setattr(ts, "_handle_intent", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("fanout must not reach work intent")))
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(), "_model_fanout_authorized",
        lambda prompt, scope, **_kwargs: calls.append((prompt, scope)) or '{"models_answered": 1}',
    )
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "ask all available models to run this code"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, _ = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        )

    assert status == 200
    assert calls == [("run this code", "all")]


@pytest.mark.parametrize("phrase", [
    "run python:3.12: reproduce this issue",
    "run python:3.12 model to reproduce this issue",
    "run using powershell:7 for reproduce this issue",
    "run ruby:3.3: reproduce this issue",
    "run using java:21 for reproduce this issue",
])
def test_http_bare_interpreter_tags_stay_on_normal_work_route(monkeypatch, phrase):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    prewarmed = []
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda model: prewarmed.append(model))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *_args, **_kwargs: None)
    intents = []
    monkeypatch.setattr(
        ts, "_handle_intent", lambda content, **_kwargs: intents.append(content) or None,
    )
    monkeypatch.setattr(ts, "_handle_work_intent", lambda *_args, **_kwargs: None)
    seen = []
    monkeypatch.setattr(
        ts._legacy_runtime(), "answer_with_history",
        lambda prompt, _history, **_kwargs: seen.append(prompt) or "answer",
    )
    request = json.dumps({
        "model": "sonder", "messages": [{"role": "user", "content": phrase}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"].startswith("answer")
    assert prewarmed == [""]
    assert intents == [phrase]
    assert seen == [phrase]


def test_http_fanout_lifecycle_is_owner_scoped(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(
        ts, "_auth_account",
        lambda header: {"username": "dev-a" if "a-token" in header else "dev-b", "role": "developer"},
    )
    owner_a = ts._fanout_request_owner({"account": {"username": "dev-a"}, "api_key": False})
    run = {"id": "fan-owned", "request_owner": owner_a}
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: run)
    monkeypatch.setattr(ts._legacy_runtime(), "_fanout_receipt", lambda run_id: {"run_id": run_id, "status": "completed"})

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "GET", "/v1/fanout/fan-owned",
            headers={"Authorization": "Bearer a-token"},
        )
        denied, _, denied_body = _request(
            port, "GET", "/v1/fanout/fan-owned",
            headers={"Authorization": "Bearer b-token"},
        )

    assert status == 200
    assert json.loads(body)["run_id"] == "fan-owned"
    assert denied == 404
    assert json.loads(denied_body)["error"]["type"] == "not_found"


def test_http_recent_fanout_summaries_are_owner_scoped(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(
        ts, "_auth_account",
        lambda header: {"username": "dev-a" if "a-token" in header else "dev-b", "role": "developer"},
    )
    captured = []
    monkeypatch.setattr(
        ts.server.fanout_store, "recent_run_summaries",
        lambda **kwargs: captured.append(kwargs) or [{"run_id": "fan-owned", "status": "completed"}],
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "GET", "/v1/fanout?limit=7&include_finished=false",
            headers={"Authorization": "Bearer a-token"},
        )

    assert status == 200
    assert json.loads(body)["runs"][0]["run_id"] == "fan-owned"
    assert captured == [{
        "request_owner": ts._fanout_request_owner({"account": {"username": "dev-a"}, "api_key": False}),
        "include_finished": False, "limit": 7,
    }]


def test_http_recent_fanout_rejects_oversized_numeric_limit(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(
        ts.server.fanout_store, "recent_run_summaries",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not query store")),
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/fanout?limit=" + "9" * 5000)

    assert status == 400
    assert "limit must be an integer" in json.loads(body)["error"]["message"]


@pytest.mark.parametrize("query, message", [
    ("limit=1&limit=2", "limit must be supplied at most once"),
    ("include_finished=true&include_finished=false", "include_finished must be supplied at most once"),
])
def test_http_recent_fanout_rejects_duplicate_query_parameters(monkeypatch, query, message):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(
        ts.server.fanout_store, "recent_run_summaries",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not query store")),
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(port, "GET", "/v1/fanout?" + query)

    assert status == 400
    assert json.loads(body)["error"]["message"] == message


def test_http_recent_fanout_admin_and_local_open_are_unscoped(monkeypatch):
    captured = []
    monkeypatch.setattr(
        ts.server.fanout_store, "recent_run_summaries",
        lambda **kwargs: captured.append(kwargs) or [{"run_id": "fan-operational"}],
    )

    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda _header: {"username": "admin", "role": "admin"})
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(port, "GET", "/v1/fanout", headers={"Authorization": "Bearer admin-token"})
    assert status == 200
    assert captured.pop() == {"request_owner": None, "include_finished": True, "limit": 20}

    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(port, "GET", "/v1/fanout")
    assert status == 200
    assert captured.pop() == {"request_owner": None, "include_finished": True, "limit": 20}


def test_http_fanout_cancel_requires_developer_and_uses_owned_run(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda _header: {"username": "dev", "role": "developer"})
    owner = ts._fanout_request_owner({"account": {"username": "dev"}, "api_key": False})
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: {"id": "fan-owned", "request_owner": owner})
    cancelled = []
    monkeypatch.setattr(ts.server.fanout_store, "request_cancel", lambda run_id: cancelled.append(run_id) or {})
    monkeypatch.setattr(ts._legacy_runtime(), "_fanout_receipt", lambda run_id: {"run_id": run_id, "status": "cancelled"})
    request = json.dumps({}).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/fanout/fan-owned/cancel", body=request,
            headers={"Content-Type": "application/json", "Authorization": "Bearer dev-token"},
        )

    assert status == 200
    assert cancelled == ["fan-owned"]
    assert json.loads(body)["status"] == "cancelled"


def test_fanout_owner_key_is_stable_without_raw_or_redactable_principal():
    context = {"account": {"username": "api_key=alice-secret", "role": "developer"}, "api_key": False}
    owner = ts._fanout_request_owner(context)

    assert owner.startswith("fo-")
    assert "alice" not in owner and "api_key" not in owner
    assert owner == ts._fanout_request_owner(context)
    assert ts._fanout_request_role(context) == "developer"


def test_http_fanout_resume_requires_literal_boolean(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(ts, "_auth_account", lambda _header: {"username": "dev", "role": "developer"})
    owner = ts._fanout_request_owner({"account": {"username": "dev"}, "api_key": False})
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: {"id": "fan-owned", "request_owner": owner})
    monkeypatch.setattr(
        ts.server.fanout_store, "resume_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("resume must not run")),
    )
    request = json.dumps({"retry_unknown": "false"}).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/fanout/fan-owned/resume", body=request,
            headers={"Content-Type": "application/json", "Authorization": "Bearer dev-token"},
        )

    assert status == 400
    assert "retry_unknown must be a boolean" in json.loads(body)["error"]["message"]


def test_http_fanout_synthesis_requires_owned_developer_receipt(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    monkeypatch.setattr(
        ts, "_auth_account",
        lambda header: {"username": "dev-a" if "a-token" in header else "dev-b", "role": "developer"},
    )
    owner = ts._fanout_request_owner({"account": {"username": "dev-a"}, "api_key": False})
    run = {"id": "fan-owned", "request_owner": owner}
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: run)
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(), "_fanout_synthesize_run",
        lambda received, model, admit=None: (
            (admit() if admit is not None else None)
            or calls.append((received, model))
            or {"run_id": received["id"], "synth_model": model or "local-code", "answer": "local synthesis"}
        ),
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/fanout/fan-owned/synthesize",
            body=json.dumps({"synth_model": "local-code"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer a-token"},
        )
        denied, _, denied_body = _request(
            port, "POST", "/v1/fanout/fan-owned/synthesize", body=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer b-token"},
        )

    assert status == 200
    assert json.loads(body)["answer"] == "local synthesis"
    assert calls == [(run, "local-code")]
    assert denied == 404
    assert json.loads(denied_body)["error"]["type"] == "not_found"


def test_http_fanout_synthesis_rejects_untyped_or_extra_payload_before_generation(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: {"id": "fan-local"})
    monkeypatch.setattr(
        ts._legacy_runtime(), "_fanout_synthesize_run",
        lambda *_args: (_ for _ in ()).throw(AssertionError("generation must not run")),
    )

    with _http_server(monkeypatch) as port:
        wrong_type, _, wrong_body = _request(
            port, "POST", "/v1/fanout/fan-local/synthesize",
            body=json.dumps({"synth_model": ["not-a-model"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        extra, _, extra_body = _request(
            port, "POST", "/v1/fanout/fan-local/synthesize",
            body=json.dumps({"synth_model": "local", "retry_unknown": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    assert wrong_type == 400
    assert "synth_model must be a string" in json.loads(wrong_body)["error"]["message"]
    assert extra == 400
    assert "accepts only synth_model" in json.loads(extra_body)["error"]["message"]


def test_http_fanout_synthesis_maps_safe_model_failures(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts.server.fanout_store, "get_run", lambda _run_id: {"id": "fan-local"})
    monkeypatch.setattr(
        ts._legacy_runtime(), "_fanout_synthesize_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ts.server.ModelCallError(
            "timeout", "local synthesis timed out", retry_after_seconds=0,
        )),
    )

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/fanout/fan-local/synthesize", body=b"{}",
            headers={"Content-Type": "application/json"},
        )

    assert status == 504
    assert headers["Retry-After"] == "0"
    assert json.loads(body)["error"] == {
        "message": "local synthesis timed out", "type": "server_error",
    }


def test_http_fanout_synthesis_applies_account_rate_limit(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", True)
    account = {"username": "dev", "role": "developer"}
    monkeypatch.setattr(ts, "_auth_account", lambda _header: account)
    owner = ts._fanout_request_owner({"account": account, "api_key": False})
    monkeypatch.setattr(
        ts.server.fanout_store, "get_run",
        lambda _run_id: {"id": "fan-owned", "request_owner": owner},
    )
    rate_calls = []
    monkeypatch.setattr(
        ts.admin_auth, "rate_limit",
        lambda _conn, received: rate_calls.append(received) or (False, "rate limit exceeded"),
    )
    monkeypatch.setattr(
        ts._legacy_runtime(), "_fanout_synthesize_run",
        lambda *_args: (_ for _ in ()).throw(AssertionError("generation must not run")),
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/fanout/fan-owned/synthesize", body=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer dev-token"},
        )

    assert status == 429
    assert json.loads(body)["error"] == {"message": "rate limit exceeded", "type": "rate_limit"}
    assert rate_calls == [account]


def test_http_todo_command_preserves_task_text_contract(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "_DB_PATH", str(tmp_path / "http-task.db"))
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *args, **kwargs: None)
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "/todo add HTTP visible task"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    content = json.loads(body)["choices"][0]["message"]["content"]
    assert status == 200
    assert content.startswith("task created\n  ")
    assert "HTTP visible task" in content


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_type", "retry_after"),
    [
        (
            ts.server.ModelCallError(
                "http", "context length exceeded", status=400,
            ),
            400,
            "invalid_request_error",
            None,
        ),
        (
            ts.server.ModelCallError(
                "transport", "connection reset", transient=True,
                attempts=2,
            ),
            503,
            "server_error",
            "1",
        ),
        (
            ts.server.ModelCallError(
                "timeout", "request timed out", transient=True,
                attempts=1,
            ),
            504,
            "server_error",
            "1",
        ),
        (
            ts.server.ModelCallError(
                "http", "upstream request timeout", transient=True,
                status=408, attempts=2,
            ),
            504,
            "server_error",
            "1",
        ),
    ],
)
def test_chat_maps_typed_model_failures_to_http_errors(
    monkeypatch, error, expected_status, expected_type, retry_after,
):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "answer_with_history",
        lambda *args, **kwargs: (_ for _ in ()).throw(error),
    )
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={"Content-Type": "application/json"},
        )

    payload = json.loads(body)
    assert status == expected_status
    assert payload["error"] == {
        "message": error.detail,
        "type": expected_type,
    }
    assert headers.get("Retry-After") == retry_after
    assert int(headers["X-Sonder-Elapsed-Ms"]) >= 0
    assert "choices" not in payload


def test_stream_exposes_same_elapsed_header_as_terminal_chunk():
    class StreamProbe:
        def __init__(self):
            self.headers = {}
            self.wfile = io.BytesIO()
            self.close_connection = False

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            pass

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

    probe = StreamProbe()
    probe._correlation_id = "req_stream"
    receipt = {
        "request_id": "req_stream", "elapsed_ms": 37,
        "model": "actual-model:latest", "tier": "code",
    }
    assert ts.Handler._send_stream(
        probe, "hello", "sonder", iid="stream", elapsed_ms=37,
        receipt=receipt,
    )

    body = probe.wfile.getvalue().decode("utf-8")
    assert probe.headers["X-Sonder-Elapsed-Ms"] == "37"
    assert probe.headers["X-Sonder-Correlation-Id"] == "req_stream"
    assert '"sonder_elapsed_ms": 37' in body
    assert '"sonder_receipt": {"request_id": "req_stream"' in body
    assert body.endswith("data: [DONE]\n\n")


def test_stream_applies_configured_idle_write_timeout(monkeypatch):
    class Connection:
        def __init__(self):
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value

    class StreamProbe:
        def __init__(self):
            self.headers = {}
            self.wfile = io.BytesIO()
            self.close_connection = False
            self.connection = Connection()

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            pass

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

    monkeypatch.setattr(ts, "STREAM_IDLE_TIMEOUT_SECONDS", 19)
    probe = StreamProbe()
    assert ts.Handler._send_stream(probe, "hello", "sonder")
    assert probe.connection.timeout == 19


def test_stream_swallows_a_client_disconnect_during_headers():
    class StreamProbe:
        def __init__(self):
            self.headers = {}
            self.close_connection = False
            self.wfile = io.BytesIO()

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            return None

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            raise ConnectionResetError("client closed the socket")

    probe = StreamProbe()
    assert ts.Handler._send_stream(probe, "hello", "sonder") is False
    assert probe.close_connection is True
    assert probe.wfile.getvalue() == b""


def test_stream_terminalizes_internal_failure_after_content_event(monkeypatch):
    class StreamProbe:
        def __init__(self):
            self.headers = {}
            self.wfile = io.BytesIO()
            self.close_connection = False

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            pass

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

        def log_error(self, _fmt, *_args):
            pass

    real_chunk = ts._chunk
    calls = []

    def fail_after_content(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("finish chunk failed")
        return real_chunk(*args, **kwargs)

    monkeypatch.setattr(ts, "_chunk", fail_after_content)
    probe = StreamProbe()
    assert ts.Handler._send_stream(probe, "partial", "sonder", iid="broken") is None

    payloads = [
        json.loads(line[6:])
        for line in probe.wfile.getvalue().decode("utf-8").splitlines()
        if line.startswith("data: {")
    ]
    assert payloads[0]["choices"][0]["delta"]["content"] == "partial"
    assert payloads[-1] == {
        "id": "chatcmpl-broken",
        "object": "error",
        "model": "sonder",
        "error": {
            "message": "stream interrupted before completion",
            "type": "server_error",
            "code": "STREAM_INTERRUPTED",
        },
    }
    assert probe.wfile.getvalue().endswith(b"data: [DONE]\n\n")
    assert probe.close_connection is True


def test_chat_records_terminal_stream_failure_as_non_success(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts._legacy_runtime(), "prewarm_model", lambda *_args: None)
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", lambda *_args, **_kwargs: "answer")
    recorded = []
    monkeypatch.setattr(
        ts.Handler, "_record_chat_completion_metric",
        lambda _self, _lifecycle, result, _started: recorded.append(result),
    )

    def terminal_failure(self, _content, _model, **_kwargs):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(b'data: {"error":{"type":"server_error"}}\n\ndata: [DONE]\n\n')
        return None

    monkeypatch.setattr(ts.Handler, "_send_stream", terminal_failure)
    request = json.dumps({
        "model": "sonder", "stream": True,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")
    with _http_server(monkeypatch) as port:
        status, _headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    assert body.endswith(b"data: [DONE]\n\n")
    assert recorded == ["stream_error"]


def test_json_payload_swallows_a_client_disconnect_during_headers():
    class JsonProbe:
        def __init__(self):
            self.headers = {}

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            return None

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            raise ConnectionAbortedError("client closed the socket")

    assert ts.Handler._send_json_payload(JsonProbe(), {"ok": True}) is False


def test_handler_swallows_a_client_reset_before_http_request_parsing(monkeypatch):
    probe = object.__new__(ts.Handler)
    probe.close_connection = False

    def peer_reset(_self):
        raise ConnectionResetError("client closed before request parsing")

    monkeypatch.setattr(ts.BaseHTTPRequestHandler, "handle", peer_reset)

    ts.Handler.handle(probe)

    assert probe.close_connection is True


def test_stream_preserves_long_normal_assistant_content():
    class StreamProbe:
        def __init__(self):
            self.headers = {}
            self.wfile = io.BytesIO()
            self.close_connection = False

        def send_response(self, status):
            assert status == 200

        def _cors(self):
            pass

        def send_header(self, name, value):
            self.headers[name] = value

        def end_headers(self):
            pass

    answer = "begin:" + ("x" * 200_000) + ":end"
    probe = StreamProbe()
    probe._correlation_id = "req_stream_long"

    assert ts.Handler._send_stream(probe, answer, "sonder", iid="stream-long")

    payloads = [
        json.loads(line[6:])
        for line in probe.wfile.getvalue().decode("utf-8").splitlines()
        if line.startswith("data: {")
    ]
    assembled = "".join(
        payload["choices"][0]["delta"].get("content", "")
        for payload in payloads
    )
    assert assembled == answer


def test_chat_forwards_hosted_throttle_delay_and_explanation(monkeypatch):
    error = ts.server.ModelCallError(
        "http", "quota temporarily exhausted", status=429, cloud=True,
        retry_after_seconds=17,
    )
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    # This test exercises a provider-side 429.  Enable the separate operator
    # cloud consent gate so early selector preflight reaches the mocked model
    # transport rather than correctly denying cloud use first.
    monkeypatch.setenv("SONDER_ALLOW_CLOUD", "1")

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ts._legacy_runtime(), "answer_with_history",
        lambda *args, **kwargs: (_ for _ in ()).throw(error),
    )
    request = json.dumps({
        "model": "cloud-general",
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, headers, body = _request(
            port, "POST", "/v1/chat/completions", body=request,
            headers={"Content-Type": "application/json"},
        )

    payload = json.loads(body)
    assert status == 429
    assert headers["Retry-After"] == "17"
    assert "not retried automatically" in payload["error"]["message"]
    assert "after about 17s" in payload["error"]["message"]


def test_api_key_mode_cannot_be_bypassed_by_account_token(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "k" * 32)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "_auth_account", lambda header: {"role": "admin"})
    assert ts._authorized("Bearer account-token") is False
    assert ts._authorized("Bearer " + ("k" * 32)) is True


def test_non_loopback_bind_fails_without_strong_auth(monkeypatch):
    monkeypatch.delenv("SONDER_ALLOW_NON_LOOPBACK_PROXY_BACKEND", raising=False)
    with pytest.raises(RuntimeError):
        ts._validate_bind_security(
            "0.0.0.0", api_key="", auth_mode="local-open", auth_secret="",
            tls_terminated_by_proxy=True,
        )
    with pytest.raises(RuntimeError, match="TLS-terminating"):
        ts._validate_bind_security(
            "0.0.0.0", api_key="k" * 32, auth_mode="api-key", auth_secret="",
            tls_terminated_by_proxy=False,
        )
    # M-09: tls_terminated_by_proxy=True requires loopback host unless explicitly opted in.
    with pytest.raises(RuntimeError, match="loopback host"):
        ts._validate_bind_security(
            "0.0.0.0", api_key="k" * 32, auth_mode="api-key", auth_secret="",
            tls_terminated_by_proxy=True,
        )
    ts._validate_bind_security(
        "127.0.0.1", api_key="k" * 32, auth_mode="api-key", auth_secret="",
        tls_terminated_by_proxy=True,
    )
    monkeypatch.setenv("SONDER_ALLOW_NON_LOOPBACK_PROXY_BACKEND", "1")
    ts._validate_bind_security(
        "0.0.0.0", api_key="k" * 32, auth_mode="api-key", auth_secret="",
        tls_terminated_by_proxy=True,
    )
    ts._validate_bind_security(
        "127.0.0.1", api_key="", auth_mode="local-open", auth_secret=""
    )


def test_bind_gate_rejects_host_subclass_before_unsafe_or_loopback_checks(monkeypatch):
    class PretendLoopback(str):
        def strip(self, chars=None):
            return "127.0.0.1"

    calls = []
    monkeypatch.setattr(
        ts.unsafe_lab,
        "require_startup",
        lambda **kwargs: calls.append(kwargs),
    )

    with pytest.raises(RuntimeError, match="exact builtin string"):
        ts._validate_bind_security(
            PretendLoopback("0.0.0.0"),
            api_key="k" * 32,
            auth_mode="api-key",
            auth_secret="",
            tls_terminated_by_proxy=True,
        )

    assert calls == []


def test_bind_gate_rejects_subclassed_api_key_before_length_check():
    class LongKey(str):
        def __len__(self):
            return runtime_config.MIN_API_KEY_LENGTH

    with pytest.raises(RuntimeError, match="API key must be an exact builtin string"):
        ts._validate_bind_security(
            "0.0.0.0",
            api_key=LongKey("short"),
            auth_mode="api-key",
            auth_secret="",
            tls_terminated_by_proxy=True,
        )


def test_bind_gate_rejects_subclassed_account_secret_before_length_check():
    class LongSecret(str):
        def __len__(self):
            return ts.MIN_ACCOUNT_SECRET_LENGTH

    with pytest.raises(RuntimeError, match="auth secret must be an exact builtin string"):
        ts._validate_bind_security(
            "0.0.0.0",
            api_key="",
            auth_mode="account",
            auth_secret=LongSecret("short"),
            tls_terminated_by_proxy=True,
        )


def test_bind_gate_rejects_nonboolean_tls_proxy_declaration():
    with pytest.raises(RuntimeError, match="TLS proxy declaration must be a boolean"):
        ts._validate_bind_security(
            "0.0.0.0",
            api_key="k" * runtime_config.MIN_API_KEY_LENGTH,
            auth_mode="api-key",
            auth_secret="",
            tls_terminated_by_proxy=1,
        )


def test_bind_gate_rejects_subclassed_global_mode_before_effective_mode(monkeypatch):
    class ExplodingMode(str):
        def __eq__(self, other):
            raise AssertionError("the final bind gate must not compare a subclassed mode")

    monkeypatch.setattr(ts, "AUTH_MODE", ExplodingMode("api-key"))
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_SECRET", "")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    with pytest.raises(RuntimeError, match="bind auth mode must be an exact builtin string"):
        ts._validate_bind_security("127.0.0.1")


def test_typed_config_rejects_subclassed_mode_before_loopback_downgrade():
    from sonder_runtime.platform.config import Secrets, ServerConfig, SonderConfig

    class PretendApiKey(str):
        def __eq__(self, other):
            return other == "api-key"

    config = SonderConfig(
        server=ServerConfig(host="127.0.0.1", auth_mode=PretendApiKey("account")),
        secrets=Secrets(api_key=""),
    )

    with pytest.raises(RuntimeError, match="bind auth mode must be an exact builtin string"):
        ts.configure_typed_config(config)


def test_sonder_health_requires_exact_private_loopback_challenge(monkeypatch):
    token = "health-proof-" + ("x" * 32)
    nonce = sonder_health.new_nonce()
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", token)
    monkeypatch.setattr(ts, "RUNTIME_ROLE", sonder_health.MANAGED_ROLE)

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "GET",
            sonder_health.PATH,
            headers={sonder_health.NONCE_HEADER: nonce},
        )

    assert status == 200
    payload = json.loads(body)
    assert payload == sonder_health.response_payload(
        token, nonce, port, pid=os.getpid()
    )
    assert sonder_health.payload_matches(
        payload, token=token, nonce=nonce, port=port
    )
    assert set(payload) == {
        "identity", "service", "version", "role", "pid", "port", "nonce", "proof",
    }
    assert token not in body.decode("utf-8")


@pytest.mark.parametrize(
    ("configured", "nonce"),
    [
        ("", ""),
        ("x" * 31, "0" * 64),
        ("x" * 32, ""),
        ("x" * 32, "not-a-valid-nonce"),
        ("x" * 32, "A" * 64),
    ],
)
def test_sonder_health_failure_is_indistinguishable(
    monkeypatch,
    configured,
    nonce,
):
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", configured)
    headers = (
        {sonder_health.NONCE_HEADER: nonce}
        if nonce
        else {}
    )

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port, "GET", sonder_health.PATH, headers=headers,
        )

    assert status == 404
    assert json.loads(body) == {
        "error": {"message": "not found", "type": "not_found"}
    }


def test_sonder_health_rejects_non_loopback_client(monkeypatch):
    token = "x" * 32
    nonce = sonder_health.new_nonce()
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", token)
    monkeypatch.setattr(ts, "_is_loopback_host", lambda host: False)

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "GET",
            sonder_health.PATH,
            headers={sonder_health.NONCE_HEADER: nonce},
        )

    assert status == 404
    assert "identity" not in body.decode("utf-8")


def test_sonder_health_rejects_legacy_and_main_api_credentials(monkeypatch):
    token = "x" * 32
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", token)

    with _http_server(monkeypatch) as port:
        for headers in (
            {"Authorization": "Bearer " + token},
            {"X-Sonder-Launcher-Health-Token": token},
        ):
            status, _, body = _request(
                port,
                "GET",
                sonder_health.PATH,
                headers=headers,
            )
            assert status == 404
            assert "identity" not in body.decode("utf-8")


def test_sonder_health_nonce_is_header_only(monkeypatch):
    token = "x" * 32
    nonce = sonder_health.new_nonce()
    monkeypatch.setattr(ts, "LAUNCHER_HEALTH_TOKEN", token)

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "GET",
            sonder_health.PATH + "?nonce=" + nonce,
        )

    assert status == 404
    assert "proof" not in body.decode("utf-8")
    assert sonder_health.request_path_matches(sonder_health.PATH)
    assert sonder_health.request_path_matches(sonder_health.PATH + "/")
    assert not sonder_health.request_path_matches(sonder_health.PATH + "//")


def test_sonder_health_payload_validator_rejects_tampering_or_replay():
    token = "x" * 32
    nonce = "0" * 64
    payload = sonder_health.response_payload(token, nonce, 11435, pid=123)

    def matches(candidate, **overrides):
        return sonder_health.payload_matches(
            candidate,
            token=overrides.get("token", token),
            nonce=overrides.get("nonce", nonce),
            port=overrides.get("port", 11435),
        )

    assert matches(payload)
    assert not matches({**payload, "extra": True})
    assert not matches({**payload, "service": "other"})
    assert not matches({**payload, "pid": 124})
    assert not matches({**payload, "proof": "f" * 64})
    assert not matches(payload, port=11436)
    assert not matches(payload, nonce="1" * 64)
    assert not matches(payload, token="y" * 32)


def test_cors_denies_hostile_origin_and_echoes_only_allowlisted(monkeypatch):
    monkeypatch.setattr(ts, "CORS_ORIGINS", frozenset({"https://allowed.example"}))
    with _http_server(monkeypatch) as port:
        status, headers, _ = _request(
            port, "OPTIONS", "/v1/chat/completions",
            headers={"Origin": "https://hostile.example"},
        )
        assert status == 403
        assert "Access-Control-Allow-Origin" not in headers
        status, headers, _ = _request(
            port, "OPTIONS", "/v1/chat/completions",
            headers={"Origin": "https://allowed.example"},
        )
        assert status == 204
        assert headers["Access-Control-Allow-Origin"] == "https://allowed.example"
        assert headers["Vary"] == "Origin"
        assert headers["Access-Control-Expose-Headers"] == (
            "X-Sonder-Elapsed-Ms, X-Sonder-Correlation-Id, X-Sonder-Spanda-Rsc, "
            "X-Sonder-Spanda-Clusters, X-Sonder-Spanda-Decision, X-Sonder-Spanda-Uncertain"
        )
        assert "X-Sonder-Spanda" in headers["Access-Control-Allow-Headers"]
        assert "Idempotency-Key" in headers["Access-Control-Allow-Headers"]
        status, _, _ = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=b"{}",
            headers={
                "Origin": "https://hostile.example",
                "Content-Type": "application/json",
            },
        )
        assert status == 403


def test_post_body_limit_and_content_type_return_real_4xx(monkeypatch):
    monkeypatch.setattr(ts, "MAX_REQUEST_BYTES", 4)
    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "POST",
            "/missing",
            body=b'{"123":4}',
            headers={"Content-Type": "application/json"},
        )
        assert status == 413
        assert json.loads(body)["error"]["type"] == "invalid_request"
        status, _, body = _request(
            port,
            "POST",
            "/missing",
            body=b"{}",
            headers={"Content-Type": "text/plain"},
        )
        assert status == 415
        assert "Traceback" not in body.decode("utf-8")


def test_chat_rejects_non_object_location_hint(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    request = json.dumps({
        "messages": [{"role": "user", "content": "weather in my area"}],
        "location_consent": True,
        "location_hint": "not-an-object",
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 400
    assert json.loads(body)["error"]["message"] == "location_hint must be an object"


def test_chat_forwards_consent_and_client_location_to_web_router(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    calls = []

    def fake_web(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return "GROUNDED WEATHER"

    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", fake_web)
    monkeypatch.setattr(
        ts._legacy_runtime(), "answer_with_history",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("model called")),
    )
    hint = {
        "city": "Chicago",
        "region": "Illinois",
        "country": "United States",
        "timezone": "America/Chicago",
    }
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "weather in my area"}],
        "location_consent": True,
        "location_hint": hint,
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={"Content-Type": "application/json"},
        )

    assert status == 200
    content = json.loads(body)["choices"][0]["message"]["content"]
    assert "GROUNDED WEATHER" in content
    assert calls[0][0] == "weather in my area"
    assert calls[0][1]["location_consent"] is True
    assert calls[0][1]["location_hint"] == hint
    assert calls[0][1]["allow_server_location_lookup"] is True


def test_chat_hosted_proxy_request_never_uses_server_ip_for_location(monkeypatch):
    """A loopback TLS proxy is not evidence that its caller is local."""
    monkeypatch.setattr(ts, "API_KEY", "x" * 32)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(ts.admin_auth, "rate_limit", lambda conn, account: (True, ""))
    calls = []

    def fake_web(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return "LOCATION REQUIRED"

    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", fake_web)
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "weather in my area"}],
        "location_consent": True,
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={
                "Authorization": "Bearer " + "x" * 32,
                "Content-Type": "application/json",
            },
        )

    assert status == 200
    assert "LOCATION REQUIRED" in json.loads(body)["choices"][0]["message"]["content"]
    assert calls[0][1]["location_consent"] is True
    assert calls[0][1]["location_hint"] is None
    assert calls[0][1]["allow_server_location_lookup"] is False


def test_dangerous_slash_denied_before_handler(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(
        ts, "_auth_account", lambda header: {"username": "u", "role": "user"}
    )
    called = []
    monkeypatch.setattr(ts, "_handle_slash", lambda *args, **kwargs: called.append(True))
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": "/run"}],
    }).encode("utf-8")
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={
                "Authorization": "Bearer account-token",
                "Content-Type": "application/json",
            },
        )
    assert status == 403
    assert called == []


@pytest.mark.parametrize(
    "prompt",
    [
        "use model phi4: /run",
        "run using phi4:latest: /run",
        "ask all available models for /run",
        "ask with qwen2.5-coder:14b to /run",
    ],
)
def test_wrapped_dangerous_slash_is_denied_before_handler(monkeypatch, prompt):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(
        ts, "_auth_account", lambda header: {"username": "u", "role": "user"}
    )
    called = []
    monkeypatch.setattr(ts, "_handle_slash", lambda *args, **kwargs: called.append(True))
    request = json.dumps({
        "model": "sonder",
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={
                "Authorization": "Bearer account-token",
                "Content-Type": "application/json",
            },
        )
    assert status == 400
    assert called == []


@pytest.mark.parametrize(
    "prompt",
    [
        "/asset kit logo and sound",
        "/forge suite",
        "/game python 2d demo | platformer",
        "/gamefleet demos | varied games",
    ],
)
def test_artifact_and_game_commands_require_developer_access(prompt):
    assert ts._dangerous_http_slash(prompt) is True


@pytest.mark.parametrize(
    "prompt",
    ["run it", "train yourself", "trace on", "strict on"],
)
def test_ordinary_account_cannot_trigger_natural_control_intents(
    monkeypatch, prompt
):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(
        ts,
        "_auth_account",
        lambda header: {"username": "u", "role": "user"},
    )
    intent_calls = []
    monkeypatch.setattr(
        ts,
        "_handle_intent",
        lambda *args, **kwargs: intent_calls.append((args, kwargs)) or "CONTROL",
    )

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(
        ts.admin_auth, "rate_limit", lambda conn, account: (True, "")
    )
    # The fake connection has no tables: the metering step is faked with it.
    monkeypatch.setattr(
        ts.admin_auth, "meter_usage", lambda conn, account, tokens: (True, "")
    )
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "answer_with_history",
        lambda *args, **kwargs: "model answer\n\n[interaction_id: abc123]",
    )
    request = json.dumps({
        "model": "sonder",
        "session": "ordinary-user-chat",
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        status, _, body = _request(
            port,
            "POST",
            "/v1/chat/completions",
            body=request,
            headers={
                "Authorization": "Bearer account-token",
                "Content-Type": "application/json",
            },
        )

    assert status == 200
    assert intent_calls == []
    assert "model answer" in json.loads(body)["choices"][0]["message"]["content"]


def test_durable_session_and_project_ids_are_principal_scoped(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "account")

    def account_for(header):
        token = ts._bearer_token(header)
        return {"username": token.split("-", 1)[0], "role": "user"}

    monkeypatch.setattr(ts, "_auth_account", account_for)

    class FakeConnection:
        def close(self):
            pass

    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: FakeConnection())
    monkeypatch.setattr(
        ts.admin_auth, "rate_limit", lambda conn, account: (True, "")
    )
    # The fake connection has no tables: the metering step is faked with it.
    monkeypatch.setattr(
        ts.admin_auth, "meter_usage", lambda conn, account, tokens: (True, "")
    )
    forwarded = []

    def fake_answer(prompt, history, **kwargs):
        forwarded.append((kwargs["session"], kwargs["project"], kwargs["augment"]))
        return "answer\n\n[interaction_id: abc123]"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    request = json.dumps({
        "model": "sonder",
        "session": "common-session",
        "project": "common-project",
        "messages": [{"role": "user", "content": "hello"}],
    }).encode("utf-8")

    with _http_server(monkeypatch) as port:
        for token in ("alice-token", "bob-token", "alice-token"):
            status, _, _ = _request(
                port,
                "POST",
                "/v1/chat/completions",
                body=request,
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            assert status == 200

    assert forwarded[0] == forwarded[2]
    assert forwarded[0][:2] != forwarded[1][:2]
    assert all(session != "common-session" for session, _, _ in forwarded)
    assert all(project != "common-project" for _, project, _ in forwarded)
    assert all(augment is False for _, _, augment in forwarded)


def test_account_catalogued_global_memory_tools_are_refused(monkeypatch):
    """Hosted accounts must not query or influence the shared legacy corpus."""
    context = {
        "mode": "account",
        "authorized": True,
        "account": {"username": "alice", "role": "user"},
    }
    local = {"mode": "local-open", "authorized": True, "account": None}
    tools = (
        "memory_search", "apply_learned", "sonder_sessions", "session_export",
        "memory_export", "learning_health_status", "evaluation_history_status",
        "sonder_remember_fact", "sonder_forget_fact", "record_outcome",
        "learn_from_example",
    )
    for tool in tools:
        refused = ts._http_tool_refusal((tool,), "/" + tool, context)
        assert "global memory tool is local-operator only" in refused
        assert ts._account_global_memory_refusal(tool, local) == ""


def test_deployment_gating_summary_covers_every_auth_mode(monkeypatch):
    """Every mode _effective_auth_mode() can return must have an authority line.

    This is the guard against _DEVELOPER_AUTHORITY_BY_MODE drifting out of step
    with _developer_authorized(): a new mode would otherwise render "unknown".
    """
    for mode in ("local-open", "api-key", "account", "both", "either"):
        monkeypatch.setattr(ts, "AUTH_MODE", mode)
        monkeypatch.setattr(ts, "API_KEY", "" if mode == "local-open" else "k" * 32)
        monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
        summary = ts._deployment_gating_summary()
        assert "effective auth mode : %s" % mode in summary
        assert "unknown" not in summary


def test_deployment_gating_summary_counts_conditionally_gated_names(monkeypatch):
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "API_KEY", "")
    summary = ts._deployment_gating_summary()
    # /autopilot and /auto are gated by action, not by set membership, so the
    # reported count must exceed the frozenset's size.
    expected = len(ts.DANGEROUS_HTTP_SLASH_COMMANDS | ts._CONDITIONALLY_GATED_SLASH)
    assert expected > len(ts.DANGEROUS_HTTP_SLASH_COMMANDS)
    assert "gated slash names   : %d" % expected in summary


def test_deployment_gating_summary_reports_the_bound_port(monkeypatch):
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "BOUND_PORT", 11439)
    assert "11439" in ts._deployment_gating_summary()


def test_deployment_gating_summary_warns_only_when_open(monkeypatch):
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    assert "holds developer" in ts._deployment_gating_summary()

    monkeypatch.setattr(ts, "API_KEY", "k" * 32)
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    assert "holds developer" not in ts._deployment_gating_summary()


def test_bind_gate_tracks_the_named_minimum_key_length(monkeypatch):
    """The bind-time gate must read MIN_API_KEY_LENGTH, not a copy of its value.

    It was a bare literal 24, so raising the named constant would have hardened
    sonder_config.validate and left this gate -- the one that actually decides
    whether a non-loopback listener opens -- at the old minimum.
    """
    monkeypatch.setattr(runtime_config, "MIN_API_KEY_LENGTH", 40)
    monkeypatch.setenv("SONDER_ALLOW_NON_LOOPBACK_PROXY_BACKEND", "1")

    with pytest.raises(RuntimeError):
        ts._validate_bind_security(
            "0.0.0.0", api_key="k" * 30, auth_mode="api-key", auth_secret="",
            tls_terminated_by_proxy=True,
        )
    ts._validate_bind_security(
        "0.0.0.0", api_key="k" * 40, auth_mode="api-key", auth_secret="",
        tls_terminated_by_proxy=True,
    )


def test_handler_declares_a_bounded_connection_timeout():
    """Handler declared no timeout, so StreamRequestHandler never set one and a
    stalled connection held its thread forever -- before any auth ran."""
    assert isinstance(ts.Handler.timeout, (int, float))
    assert 0 < ts.Handler.timeout <= 300


def test_stalled_connection_is_dropped_rather_than_holding_its_thread(monkeypatch):
    """Proves the mechanism the attribute above relies on: socketserver applies
    Handler.timeout to the connection and the stalled read closes it."""
    stalling = type("StallTimeoutHandler", (ts.Handler,), {"timeout": 0.5})
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), stalling)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=10)
        try:
            # A request line with no terminating blank line: the server parks in
            # rfile.readline() waiting for headers that never come.
            sock.sendall(b"GET /v1/models HTTP/1.1\r\n")
            sock.settimeout(10)
            assert sock.recv(4096) == b"", "connection should be closed, not held open"
        finally:
            sock.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("headers, message", [
    (
        b"Content-Length: 2\r\nContent-Length: 2\r\n",
        b"multiple Content-Length headers are not supported",
    ),
    (
        b"Transfer-Encoding: \r\nContent-Length: 2\r\n",
        b"transfer encoding is not supported",
    ),
])
def test_http_body_parser_rejects_ambiguous_framing_headers(
    monkeypatch, headers, message,
):
    """Raw duplicate/empty framing fields must fail before routing.

    ``http.client`` collapses request headers, so exercise the wire-level
    boundary directly. The endpoint itself is intentionally unknown: a
    correctly framed request would reach routing and return 404, whereas a
    malformed request must return its framing error first.
    """
    with _http_server(monkeypatch) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                b"POST /not-a-route HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + headers
                + b"Connection: close\r\n\r\n{}"
            )
            response = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk

    assert response.startswith(b"HTTP/1.0 400"), response
    assert message in response


def test_admin_drain_rejects_ambiguous_framing_before_dispatch(monkeypatch):
    called = []

    def drain(self):
        called.append(True)
        self._send_json_payload({"drained": True})

    monkeypatch.setattr(ts.Handler, "_handle_admin_drain", drain)
    with _http_server(monkeypatch) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                b"POST /v1/admin/drain HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 0\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            response = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk

    assert response.startswith(b"HTTP/1.0 400"), response
    assert b"multiple Content-Length headers are not supported" in response
    assert called == []


@pytest.mark.parametrize("key_headers", [
    [("Idempotency-Key", "k" * 513)],
    [("Idempotency-Key", "first"), ("Idempotency-Key", "second")],
])
def test_unusable_idempotency_key_is_rejected_not_silently_ignored(monkeypatch, key_headers):
    """An over-long or repeated Idempotency-Key must not run the action unguarded.

    The replay helper cannot bind a key longer than its bound, and a repeated
    header lets a proxy and this server disagree on which key applies.  Either
    used to execute the mutation without replay protection, so a client retry
    re-applied an action it had been promised would run once.
    """
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    applied = []
    monkeypatch.setattr(ts.permission_policy, "set_mode", lambda mode: applied.append(mode))
    monkeypatch.setattr(ts.permission_policy, "set_global_mode", lambda mode: applied.append(mode))
    # local-open is held to non-escalating changes (see test_permission_mode_local_open).
    monkeypatch.setattr(ts.permission_policy, "set_mode_without_escalation",
                        lambda mode: applied.append(mode))
    body = b'{"mode":"plan"}'
    with _http_server(monkeypatch) as port:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/v1/permission-mode")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            for name, value in key_headers:
                conn.putheader(name, value)
            conn.endheaders(body)
            response = conn.getresponse()
            status, payload = response.status, response.read()
        finally:
            conn.close()
    assert status == 400, payload
    assert b"Idempotency-Key" in payload
    assert applied == []


@pytest.mark.parametrize("configured_lifecycle", [False, True],
                         ids=["cold-default", "cold-after-typed-configuration"])
def test_bounded_idempotency_key_still_replays(
    monkeypatch, isolated_default_runtime, configured_lifecycle,
):
    # A worker can inherit typed lifecycle settings while the compatibility
    # application graph is still cold. Build it before serving either request:
    # composing it inside the first response would replace the replay cache.
    bootstrap = isolated_default_runtime
    monkeypatch.setattr(ts._legacy_runtime(), "_APP_GRAPH", None)
    monkeypatch.setattr(ts.sonder_lifecycle, "_instance", None)
    monkeypatch.setattr(ts.sonder_lifecycle, "_configured_config", None)
    if configured_lifecycle:
        ts.sonder_lifecycle.configure(runtime_config.SonderConfig())
    assert bootstrap.built_default_app() is None
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    monkeypatch.setattr(ts.served_action_receipts, "claim", lambda *a, **k: "claimed")
    monkeypatch.setattr(ts.served_action_receipts, "finish", lambda *a, **k: None)
    applied = []
    monkeypatch.setattr(ts.permission_policy, "set_mode", lambda mode: applied.append(mode))
    monkeypatch.setattr(ts.permission_policy, "set_global_mode", lambda mode: applied.append(mode))
    # local-open is held to non-escalating changes (see test_permission_mode_local_open).
    monkeypatch.setattr(ts.permission_policy, "set_mode_without_escalation",
                        lambda mode: applied.append(mode))
    headers = {"Content-Type": "application/json", "Idempotency-Key": "b" * 512}
    try:
        with _http_server(monkeypatch) as port:
            for _ in range(2):
                status, _, payload = _request(port, "POST", "/v1/permission-mode",
                                              body='{"mode":"plan"}', headers=headers)
                assert status == 200, payload
    finally:
        bootstrap.close_default_runtime_resources(timeout=5)
    assert applied == ["plan"]


def test_http_register_forwards_hosted_bootstrap_policy(monkeypatch, tmp_path):
    """POST /v1/sonder/register must reach the engine's hosted policy.

    The HTTP route passes the hosted-registration policy as keyword-only
    arguments (``trusted_local=False`` plus the bootstrap secret, the
    additional-registration opt-in and the acting account). The account
    provider once accepted only ``(conn, username, password)``, so every
    registration raised TypeError and answered 500.
    """
    import admin_auth
    import memory_store
    secret = "bootstrap-secret-123456"
    monkeypatch.setenv("SONDER_BOOTSTRAP_SECRET", secret)
    path = str(tmp_path / "register.sqlite")
    monkeypatch.setattr(ts._legacy_runtime(), "_open_db", lambda: memory_store.connect(path))
    monkeypatch.setattr(ts, "AUTH_MODE", "account")
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "ALLOW_REGISTRATION", False)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    body = json.dumps({"username": "owner", "password": "password123"})
    headers = {"Content-Type": "application/json"}
    with _http_server(monkeypatch) as port:
        # Without the one-use secret the hosted bootstrap is refused, which
        # proves trusted_local=False reached the engine (a trusted local
        # caller would have been admitted).
        status, _, payload = _request(port, "POST", "/v1/sonder/register",
                                      body=body, headers=headers)
        assert status == 403, payload
        status, _, payload = _request(
            port, "POST", "/v1/sonder/register", body=body,
            headers={**headers, "X-Sonder-Bootstrap-Secret": secret})
        assert status == 201, payload
        assert json.loads(payload)["account"]["role"] == "admin"
        # The secret is spent and additional registration is not enabled.
        other = json.dumps({"username": "second", "password": "password123"})
        status, _, payload = _request(
            port, "POST", "/v1/sonder/register", body=other,
            headers={**headers, "X-Sonder-Bootstrap-Secret": secret})
        assert status == 403, payload
    conn = memory_store.connect(path)
    try:
        assert admin_auth.login(conn, "owner", "password123")[0]
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1
    finally:
        conn.close()


# --- http-auth-routing lane ---------------------------------------------------


def _spy_auth_limiter(monkeypatch, *, reserve=True):
    """Replace the live lifecycle's limiter calls with recorders.

    The process lifecycle's buckets are shared across tests; spying keeps this
    test from depending on, or draining, another test's budget.
    """
    lifecycle = ts.sonder_lifecycle.get()
    calls = {"failures": [], "reserved": 0, "refunded": 0}

    def record(peer, reason, *, charge=True):
        calls["failures"].append((reason, charge))

    def reserve_attempt(peer):
        calls["reserved"] += 1
        return reserve

    def refund(peer):
        calls["refunded"] += 1

    monkeypatch.setattr(lifecycle, "record_auth_failure", record)
    monkeypatch.setattr(lifecycle, "reserve_auth_attempt", reserve_attempt)
    monkeypatch.setattr(lifecycle, "refund_auth_attempt", refund)
    return calls


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_pool_admin_bad_credentials_are_counted_and_throttled(monkeypatch, method):
    """G1468/G1469: the pool route is dispatched before the general limiter,
    so it must throttle and count failed credentials itself."""
    calls = _spy_auth_limiter(monkeypatch)
    context = {"mode": "api-key", "authorized": False, "api_key": False, "account": None}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    body = '{"page_size":1}' if method == "POST" else None
    headers = {"Content-Type": "application/json"} if method == "POST" else {}
    with _http_server(monkeypatch) as port:
        status, _, payload = _request(port, method, "/v1/sonder/ollama-pool",
                                      body=body, headers=headers)
        assert status == 401, payload
        assert calls["failures"] == [("invalid-credentials", True)]

        def throttled(self):
            ts.login_throttle_http.send_throttled(self)
            return True

        monkeypatch.setattr(ts.Handler, "_auth_rate_limited", throttled)
        monkeypatch.setattr(ts.Handler, "_request_auth_context",
                            lambda self: pytest.fail("credential checked while throttled"))
        status, _, payload = _request(port, method, "/v1/sonder/ollama-pool",
                                      body=body, headers=headers)
        assert status == 429, payload


def test_logout_deployment_key_check_reserves_and_counts_failures(monkeypatch):
    """G1473: a wrong deployment key on logout is a counted, throttled failure."""
    monkeypatch.setattr(ts, "AUTH_MODE", "both")
    monkeypatch.setattr(ts, "API_KEY", "deployment-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts, "_auth_account", lambda header: None)
    monkeypatch.setattr(ts._legacy_runtime(), "_open_db",
                        lambda: pytest.fail("must not open revocation store"))
    calls = _spy_auth_limiter(monkeypatch)
    base = {"Content-Type": "application/json", "X-Sonder-Account-Token": "session"}
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(port, "POST", "/v1/sonder/logout", body="{}",
                                headers={**base, "Authorization": "Bearer wrong-key"})
        assert status == 401
        assert calls["reserved"] == 1
        assert calls["failures"] == [("invalid-credentials", False)]
        assert calls["refunded"] == 0

        # A matching key refunds its reservation (the body is then refused).
        status, _, _ = _request(port, "POST", "/v1/sonder/logout",
                                body='{"token":"other"}',
                                headers={**base, "Authorization": "Bearer deployment-key"})
        assert status == 400
        assert calls["reserved"] == 2
        assert calls["refunded"] == 1
        assert len(calls["failures"]) == 1

    calls = _spy_auth_limiter(monkeypatch, reserve=False)
    monkeypatch.setattr(ts, "check_auth", lambda *a: pytest.fail("key checked while throttled"))
    with _http_server(monkeypatch) as port:
        status, _, _ = _request(port, "POST", "/v1/sonder/logout", body="{}",
                                headers={**base, "Authorization": "Bearer guess"})
        assert status == 429
        assert calls["failures"] == []


@pytest.mark.parametrize("role", ["user", "developer", "admin"])
@pytest.mark.parametrize("action_type", ["memory_search", "learning_health", "apply_learned"])
def test_loop_global_memory_actions_refused_for_hosted_accounts(role, action_type):
    """G1443: the /loop spelling meets the same global-memory account check
    as the /<tool> spelling, for every account role."""
    account = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": role, "role": role}}
    local = {"mode": "local-open", "authorized": True, "api_key": False, "account": None}
    payload = json.dumps([{"type": action_type}])
    refused = ts._loop_global_operation_refusal(payload, account)
    assert refused.startswith("refused /loop")
    assert "global memory tool is local-operator only" in refused
    assert ts._loop_global_operation_refusal(payload, local) == ""


@pytest.mark.parametrize("role", ["user", "developer", "admin"])
@pytest.mark.parametrize("tool", ["memory_quality_repair", "memory_privacy_repair"])
def test_global_memory_repair_tools_refused_for_hosted_accounts(role, tool):
    """The repair tools rewrite the shared lesson table, like their report
    siblings read it: hosted accounts of every role are refused on both the
    direct and the /loop spelling; the local operator is not."""
    account = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": role, "role": role}}
    local = {"mode": "local-open", "authorized": True, "api_key": False, "account": None}
    refused = ts._http_tool_refusal((tool,), "/" + tool, account)
    assert "global memory tool is local-operator only" in refused
    payload = json.dumps([{"type": tool, "apply": True}])
    refused = ts._loop_global_operation_refusal(payload, account)
    assert refused.startswith("refused /loop")
    assert "global memory tool is local-operator only" in refused
    assert ts._account_global_memory_refusal(tool, local) == ""
    assert ts._loop_global_operation_refusal(payload, local) == ""


class _ThinHandlerSpy:
    def __init__(self):
        self.bodies = []

    def handle(self, request):
        from sonder_runtime.interfaces.http.handlers import Response
        self.bodies.append(json.loads(request.body))
        return Response(200, {"ok": True})


@pytest.mark.parametrize("path", ["/v1/recall", "/v1/outcome", "/v1/thin-extension"])
def test_thin_handlers_apply_per_tool_account_checks(monkeypatch, path):
    """G1478: thin handlers run against the shared memory corpus, so a hosted
    account is refused like /recall and /record_outcome; an unmapped handler
    requires administrator authority."""
    spy = _ThinHandlerSpy()
    monkeypatch.setattr(ts, "_THIN_HANDLERS", {path: spy})
    context = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "dev", "role": "developer"}}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    with _http_server(monkeypatch) as port:
        status, _, payload = _request(port, "POST", path, body='{"task":"x"}',
                                      headers={"Content-Type": "application/json"})
    assert status == 403, payload
    err = json.loads(payload)["error"]
    assert (err["code"] if isinstance(err, dict) else err) == "FORBIDDEN"
    assert spy.bodies == []


def test_thin_handler_receives_already_parsed_body_without_rereading(monkeypatch):
    """G1478: the POST path has already consumed the body via _read_json; the
    thin handler must get that body instead of blocking on a second read."""
    spy = _ThinHandlerSpy()
    monkeypatch.setattr(ts, "_THIN_HANDLERS", {"/v1/recall": spy})
    context = {"mode": "local-open", "authorized": True, "api_key": False, "account": None}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    with _http_server(monkeypatch) as port:
        status, _, payload = _request(port, "POST", "/v1/recall",
                                      body='{"task":"find it","k":3}',
                                      headers={"Content-Type": "application/json"})
    assert status == 200, payload
    assert spy.bodies == [{"task": "find it", "k": 3}]


def _plan_mode_decisions(monkeypatch):
    import permission_modes

    def decide(tool, **kwargs):
        return permission_modes.decide(
            tool, mode=permission_modes.PLAN, interactive=False, record=False,
            arguments=kwargs.get("arguments"), rule_lookup=lambda name: None,
        )

    monkeypatch.setattr(ts.permission_policy, "decide_for_caller", decide)


@pytest.mark.parametrize("intent,slash", [({"train": 3}, "/train 3"), ({"run": True}, "/run")])
def test_natural_language_intents_meet_the_slash_permission_gate(monkeypatch, intent, slash):
    """G1458: "practice 3 tasks" / "run it" must be refused wherever /train
    and /run are, and the gate must see the caller's auth context."""
    _plan_mode_decisions(monkeypatch)
    monkeypatch.setattr(ts.intents, "classify", lambda value: dict(intent))
    monkeypatch.setattr(ts, "_do_train", lambda n: pytest.fail("train ran under plan"))
    monkeypatch.setattr(ts.code_runner, "run_code",
                        lambda *a, **k: pytest.fail("code ran under plan"))
    seen = []
    real_refusal = ts._http_slash_refusal

    def recording_refusal(cmd, argument="", context=None, arguments=None):
        seen.append((cmd, context))
        return real_refusal(cmd, argument, context=context, arguments=arguments)

    monkeypatch.setattr(ts, "_http_slash_refusal", recording_refusal)
    context = {"mode": "api-key", "authorized": True, "api_key": True, "account": None}
    messages = [{"role": "assistant", "content": "```python\nprint(1)\n```"}]
    slash_refusal = ts._handle_slash(slash, messages=messages, context=context)
    assert slash_refusal.startswith("refused /")
    # The mode gate holds whoever the caller is.
    assert ts._handle_intent("do it", messages=messages).startswith("refused /")
    seen.clear()
    output = ts._handle_intent("do it", messages=messages, context=context)
    assert output == slash_refusal
    assert seen == [(slash.split()[0], context)]


def test_responses_endpoint_does_not_execute_slash_control_commands(monkeypatch):
    """POST /v1/responses is model-only and must not reach control_command via answer_with_history."""
    import selfmod
    import server as srv
    import permission_modes

    orig_rule = permission_modes._rule_action_for
    monkeypatch.setattr(
        permission_modes, "_rule_action_for",
        lambda tool, args=None: (permission_modes.ALLOW, "allow") if tool == "selfmod" else orig_rule(tool, args),
    )
    mutated = []
    monkeypatch.setattr(
        selfmod, "set_enabled",
        lambda flag: mutated.append(flag) or {"enabled": flag},
    )
    developer = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "developer", "role": "developer"},
    }
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda _self: developer)
    monkeypatch.setattr(ts._legacy_runtime(), "available_tiers", lambda: {})
    monkeypatch.setattr(ts._legacy_runtime(), "chat_web_response", lambda *a, **kw: None)
    monkeypatch.setattr(ts._legacy_runtime(), "route_computer_use", lambda *a, **kw: None)

    seen_prompts = []

    def fake_answer(prompt, history, **kwargs):
        # Invoke real control_command the same way _answer_with_history_impl does.
        cmd = srv.control_command(prompt)
        if cmd is not None:
            return cmd
        seen_prompts.append(prompt)
        return "model-reply"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    body = json.dumps({"model": "sonder", "input": "/selfmod disable"}).encode("utf-8")
    with _http_server(monkeypatch) as port:
        status, _, payload = _request(
            port, "POST", "/v1/responses", body=body,
            headers={"Content-Type": "application/json"},
        )
    assert status == 200, payload
    assert mutated == []
    assert seen_prompts == ["/selfmod disable"]



_PROXY_STRONG_API = "k" * runtime_config.MIN_API_KEY_LENGTH
_PROXY_STRONG_ACCOUNT = "s" * ts.MIN_ACCOUNT_SECRET_LENGTH


@pytest.mark.parametrize(
    ("mode", "api_key", "secret"),
    [
        ("api-key", "short", ""),
        ("account", "", "short"),
        ("both", _PROXY_STRONG_API, "short"),
        ("both", "short", _PROXY_STRONG_ACCOUNT),
        ("either", _PROXY_STRONG_API, ""),
        ("local-open", "", ""),
        ("local-open", _PROXY_STRONG_API, _PROXY_STRONG_ACCOUNT),
    ],
)
@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_behind_tls_proxy_requires_strong_credentials(host, mode, api_key, secret):
    with pytest.raises(RuntimeError, match="tls_terminated_by_proxy requires"):
        ts._validate_bind_security(
            host, api_key=api_key, auth_mode=mode, auth_secret=secret,
            tls_terminated_by_proxy=True,
        )


@pytest.mark.parametrize(
    ("mode", "api_key", "secret"),
    [
        ("api-key", _PROXY_STRONG_API, ""),
        ("account", "", _PROXY_STRONG_ACCOUNT),
        ("both", _PROXY_STRONG_API, _PROXY_STRONG_ACCOUNT),
        ("either", _PROXY_STRONG_API, _PROXY_STRONG_ACCOUNT),
    ],
)
def test_loopback_behind_tls_proxy_accepts_strong_credentials(mode, api_key, secret):
    ts._validate_bind_security(
        "127.0.0.1", api_key=api_key, auth_mode=mode, auth_secret=secret,
        tls_terminated_by_proxy=True,
    )


@pytest.mark.parametrize(
    ("mode", "api_key", "secret"),
    [
        ("api-key", "short", ""),
        ("account", "", "short"),
        ("local-open", "", ""),
    ],
)
def test_loopback_without_tls_proxy_keeps_local_dev_credentials(mode, api_key, secret):
    ts._validate_bind_security(
        "127.0.0.1", api_key=api_key, auth_mode=mode, auth_secret=secret,
        tls_terminated_by_proxy=False,
    )


def test_loopback_proxy_refusal_names_the_short_credential_without_values():
    with pytest.raises(RuntimeError) as excinfo:
        ts._validate_bind_security(
            "127.0.0.1", api_key="shortvalue", auth_mode="both",
            auth_secret=_PROXY_STRONG_ACCOUNT,
            tls_terminated_by_proxy=True,
        )
    message = str(excinfo.value)
    assert f"SONDER_API_KEY must be at least {runtime_config.MIN_API_KEY_LENGTH}" in message
    assert "SONDER_AUTH_SECRET" not in message
    assert "local-open" not in message
    assert "shortvalue" not in message

    with pytest.raises(RuntimeError, match="local-open is never allowed behind a proxy"):
        ts._validate_bind_security(
            "127.0.0.1", api_key="", auth_mode="local-open", auth_secret="",
            tls_terminated_by_proxy=True,
        )
