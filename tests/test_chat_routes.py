"""Tests for accurate nonstreaming completion delivery metrics in chat_routes."""
from __future__ import annotations

import pytest

from sonder_runtime.interfaces.http.facades import chat_routes
from sonder_runtime.interfaces.http.facades.model_request import ModelRequestFacade
from tests.test_execution_mode_router import _make_chat_harness


def _setup_metric_harness(monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    monkeypatch.setattr(chat_routes, "rate_limit_account", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(chat_routes, "meter_account_usage", lambda *_a, **_kw: (True, ""))
    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness()
    metrics: list[str] = []
    handler._record_chat_completion_metric = (
        lambda _lifecycle, result, _started: metrics.append(result)
    )
    return handler, serve_mod, deps, payloads, metrics


def test_nonstreaming_delivery_records_ok_when_send_succeeds(monkeypatch):
    handler, serve_mod, deps, payloads, metrics = _setup_metric_harness(monkeypatch)
    handler._send_json = lambda obj, elapsed_ms=None: (payloads.append((200, obj)) or True)

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert len(payloads) == 1
    assert metrics == ["ok"]


def test_nonstreaming_delivery_records_cancelled_when_send_json_returns_false(monkeypatch):
    handler, serve_mod, deps, _payloads, metrics = _setup_metric_harness(monkeypatch)
    handler._send_json = lambda _obj, elapsed_ms=None: False

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert metrics == ["cancelled"]


def test_nonstreaming_delivery_records_cancelled_via_serve_handler_send_json_payload(monkeypatch):
    """The real ``serve.Handler._send_json`` carries a disconnect to the metric."""
    import sonder_runtime.interfaces.http.serve as serve

    handler, serve_mod, deps, _payloads, metrics = _setup_metric_harness(monkeypatch)

    class _ServeLikeHandler:
        _send_json = serve.Handler._send_json

        def _send_json_payload(self, _obj, status=200, headers=None, elapsed_ms=None):
            return False

    bound = _ServeLikeHandler()
    handler._send_json = bound._send_json
    handler._send_json_payload = bound._send_json_payload

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert metrics == ["cancelled"]


def test_nonstreaming_rendering_failure_records_error_and_reraises(monkeypatch):
    handler, serve_mod, deps, _payloads, metrics = _setup_metric_harness(monkeypatch)

    def broken_render(*_a, **_kw):
        raise RuntimeError("serialization boom")

    serve_mod._chat_completion_object = broken_render

    with pytest.raises(RuntimeError, match="serialization boom"):
        chat_routes.handle_chat_completions(
            handler,
            serve_mod,
            {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
            {"role": "admin", "authorized": True, "account": None},
            model_operation="chat.completions",
            request_temperature=None,
            facade=None,
            record_early_chat_metric=lambda _k: None,
            deps=deps,
        )

    assert metrics == ["error"]


def test_responses_rendering_failure_records_error_and_reraises(monkeypatch):
    handler, serve_mod, deps, _payloads, metrics = _setup_metric_harness(monkeypatch)
    # Empty response text causes ModelRequestFacade.render_text to raise ModelFacadeError.
    handler._run_streamable_prompt = lambda *_a, **_kw: type(
        "Turn",
        (),
        {
            "content": "   ",
            "iid": "iid-empty",
            "thinking": "",
            "resolved_model": "bonsai-27b",
            "resolved_tier": "code",
            "cache": "",
            "provider_capture": None,
            "run_source": "chat",
        },
    )()

    with pytest.raises(Exception, match="empty"):
        chat_routes.handle_chat_completions(
            handler,
            serve_mod,
            {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
            {"role": "admin", "authorized": True, "account": None},
            model_operation="responses",
            request_temperature=None,
            facade=ModelRequestFacade(),
            record_early_chat_metric=lambda _k: None,
            deps=deps,
        )

    assert metrics == ["error"]


def test_accountless_chat_request_never_opens_sqlite_db(monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness()
    serve_mod.server._open_db = lambda: pytest.fail(
        "runtime._open_db() must not be called when account is None"
    )

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 200


def test_rate_limit_and_saas_helpers_short_circuit_without_account_before_init():
    import admin_auth
    from sonder_runtime.interfaces.http.facades import saas_auth

    unopened_conn = object()
    assert admin_auth.rate_limit(unopened_conn, None) == (True, "")
    assert admin_auth.meter_usage(unopened_conn, None, 500) == (True, "")
    assert saas_auth.rate_limit_account(unopened_conn, None, admin_auth) == (True, "")
    assert saas_auth.meter_account_usage(unopened_conn, None, admin_auth) == (True, "")
    # No combined helper: it would charge the monthly meter before admission.
    assert not hasattr(saas_auth, "rate_limit_and_meter")


def test_serve_handler_send_json_returns_the_delivery_result():
    """``Handler._send_json`` reports a client disconnect instead of dropping it."""
    import sonder_runtime.interfaces.http.serve as serve

    class _Disconnected:
        def _send_json_payload(self, _obj, status=200, headers=None, elapsed_ms=None):
            return False

    class _Delivered:
        def _send_json_payload(self, _obj, status=200, headers=None, elapsed_ms=None):
            return True

    assert serve.Handler._send_json(_Disconnected(), {"ok": 1}) is False
    assert serve.Handler._send_json(_Delivered(), {"ok": 1}) is True
