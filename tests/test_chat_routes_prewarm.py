"""Tests ensuring model prewarming only runs after request validation and admission."""
from __future__ import annotations

import contextlib

import pytest

from sonder_runtime.interfaces.http.facades import chat_routes
from tests.test_execution_mode_router import _make_chat_harness


def _setup_prewarm_harness(*, developer_authorized: bool = False):
    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness(
        developer_authorized=developer_authorized
    )
    prewarm_calls: list[str] = []
    serve_mod.server.prewarm_model = lambda selector: prewarm_calls.append(selector)
    serve_mod.admin_auth.rate_limit = lambda *_a, **_kw: (True, "")
    serve_mod.admin_auth.meter_usage = lambda *_a, **_kw: (True, "")
    serve_mod.admin_auth.CHAT_REQUEST_TOKEN_ESTIMATE = 500
    deps.context_policy_parse_strict = lambda v: int(v) if str(v).isdigit() else None
    deps.personas_mod.normalize_selection = lambda v: v if v == "auto" else None
    deps.lifecycle_mod.error_envelope = (
        lambda code, msg, corr, retryable=False: {
            "error": {
                "code": code,
                "message": msg,
                "correlation_id": corr,
                "retryable": retryable,
            }
        }
    )
    return handler, serve_mod, deps, payloads, prewarm_calls


@pytest.mark.parametrize(
    ("bad_fields", "expected_status"),
    [
        ({"context_size": "invalid-size"}, 400),
        ({"location_hint": "not-an-object"}, 400),
        ({"persona": "missing-persona"}, 400),
        ({"execution_mode": "bogus-mode"}, 400),
        ({"execution_mode": "ensemble"}, 403),
        ({"history": "invalid-history"}, 400),
    ],
)
def test_invalid_requests_do_not_trigger_prewarm_model(
    monkeypatch, bad_fields, expected_status
):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    handler, serve_mod, deps, payloads, prewarm_calls = _setup_prewarm_harness()

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "code",
            "messages": [{"role": "user", "content": "Hello"}],
            **bad_fields,
        },
        {"role": "user", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == expected_status
    assert prewarm_calls == []


def test_admission_rejected_request_does_not_trigger_prewarm_model(monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    handler, serve_mod, deps, payloads, prewarm_calls = _setup_prewarm_harness()

    @contextlib.contextmanager
    def reject_slot(_lifecycle):
        exc = deps.lifecycle_mod.AdmissionRejected("chat slots full")
        exc.code = "OVERLOADED"
        raise exc
        yield  # pragma: no cover

    deps.acquire_chat_slot = reject_slot

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "code", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "user", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 503
    assert prewarm_calls == []


def test_admitted_request_prewarms_once_and_tolerates_prewarm_failure(monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    handler, serve_mod, deps, payloads, prewarm_calls = _setup_prewarm_harness()

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "code", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "user", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert payloads[-1][0] == 200
    assert prewarm_calls == ["code"]

    def failing_prewarm(_selector: str):
        raise RuntimeError("prewarm transport down")

    serve_mod.server.prewarm_model = failing_prewarm
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "code", "messages": [{"role": "user", "content": "Still works"}]},
        {"role": "user", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert payloads[-1][0] == 200
