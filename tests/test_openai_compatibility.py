"""Tests for OpenAI compatibility and bounded /v1/responses envelope validation."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from sonder_runtime.application.protocol.openai_compatibility import (
    CompatibilityError,
    OpenAICompatibility,
)
from sonder_runtime.interfaces.http.facades.account_routes import (
    normalize_model_post_route,
)
from sonder_runtime.interfaces.http.facades.model_request import ModelRequestFacade
from sonder_runtime.interfaces.http.facades.slash_helpers import chat_facade_payload


@pytest.mark.parametrize(
    "extra_fields",
    [
        {"previous_response_id": "resp-prev-123"},
        {"previous_response_id": ""},
        {"previous_response_id": 42},
        {"conversation": "conv-123"},
        {"conversation": {"id": "conv-123"}},
        {"conversation_id": "conv-123"},
    ],
)
def test_responses_request_rejects_continuation_fields(extra_fields):
    adapter = OpenAICompatibility()
    payload = {"model": "sonder", "input": "Continue our chat", **extra_fields}
    with pytest.raises(CompatibilityError, match="not supported"):
        adapter.request(payload, operation="responses")


def test_responses_request_rejects_item_reference_continuation():
    adapter = OpenAICompatibility()
    payload = {
        "model": "sonder",
        "input": [
            {"type": "item_reference", "id": "msg_prev_1"},
            {"role": "user", "content": "Follow up"},
        ],
    }
    with pytest.raises(CompatibilityError, match="item_reference"):
        adapter.request(payload, operation="responses")


def test_responses_request_allows_explicit_null_continuation_fields():
    adapter = OpenAICompatibility()
    normalized = adapter.request(
        {
            "model": "sonder",
            "input": "Fresh question",
            "previous_response_id": None,
            "conversation": None,
            "conversation_id": None,
        },
        operation="responses",
    )
    assert normalized.messages == ({"role": "user", "content": "Fresh question"},)
    assert "previous_response_id" not in normalized.options
    assert "conversation" not in normalized.options
    assert "conversation_id" not in normalized.options


@pytest.mark.parametrize(
    "continuation",
    [
        {"previous_response_id": "resp-abc"},
        {"conversation": "conv-abc"},
        {"conversation_id": "conv-abc"},
    ],
)
def test_normalize_model_post_route_returns_400_for_responses_continuation(continuation):
    sent = []

    class _Handler:
        def _correlation(self):
            return "corr-test-1"

        def _send_json_payload(self, payload, *, status=200, headers=None):
            sent.append((status, payload, headers))

    serve_mod = SimpleNamespace(
        _MODEL_REQUEST_FACADE=ModelRequestFacade(),
        _serve_logger=logging.getLogger("test_openai_compatibility"),
        _chat_facade_payload=chat_facade_payload,
        server=SimpleNamespace(validate_request_temperature=lambda v: v),
    )
    lifecycle = SimpleNamespace(coordinator=SimpleNamespace(draining=False))
    req = {"model": "sonder", "input": "Hello again", **continuation}

    handled, _updated, operation, _temp, _facade = normalize_model_post_route(
        _Handler(),
        serve_mod,
        "/v1/responses",
        req,
        {"authorized": True},
        record_early_chat_metric=lambda _kind: None,
        lifecycle_get=lambda: lifecycle,
        error_envelope_fn=lambda *a, **kw: {"error": a},
        invalid_input_cls=ValueError,
    )

    assert handled is True
    assert operation == ""
    assert len(sent) == 1
    status, body, _headers = sent[0]
    assert status == 400
    assert body["error"]["type"] == "invalid_request"
    assert "not supported" in body["error"]["message"]


def test_responses_render_maps_usage_and_incomplete_length_status():
    from sonder_runtime.application.protocol.openai_compatibility import CanonicalResponse

    completed = OpenAICompatibility.render(
        CanonicalResponse(
            operation="responses",
            response_id="resp-1",
            model="sonder",
            text="Complete answer",
            finish_reason="stop",
            usage={"prompt_tokens": 14, "completion_tokens": 6, "total_tokens": 20},
        )
    )
    assert completed["status"] == "completed"
    assert "incomplete_details" not in completed
    assert completed["usage"] == {
        "input_tokens": 14,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 6,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 20,
    }

    truncated = OpenAICompatibility.render(
        CanonicalResponse(
            operation="responses",
            response_id="resp-2",
            model="sonder",
            text="Cut off answer",
            finish_reason="length",
            usage={"prompt_tokens": 14, "completion_tokens": 64, "total_tokens": 78},
        )
    )
    assert truncated["status"] == "incomplete"
    assert truncated["incomplete_details"] == {"reason": "max_output_tokens"}
    assert truncated["usage"] == {
        "input_tokens": 14,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 64,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 78,
    }


def test_model_request_facade_render_text_preserves_usage_and_finish_reason():
    rendered = ModelRequestFacade.render_text(
        "responses",
        "Truncated output",
        "bonsai-27b",
        receipt={"truncated": True},
        usage={"prompt_tokens": 9, "completion_tokens": 32, "total_tokens": 41},
        finish_reason="length",
    )
    assert rendered["object"] == "response"
    assert rendered["status"] == "incomplete"
    assert rendered["incomplete_details"] == {"reason": "max_output_tokens"}
    assert rendered["usage"] == {
        "input_tokens": 9,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 32,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 41,
    }


def test_chat_routes_responses_operation_forwards_usage_and_truncation(monkeypatch):
    import contextlib
    from sonder_runtime.adapters.observability.chat_formatting import chat_usage
    from sonder_runtime.interfaces.http.facades import chat_routes
    from tests.test_execution_mode_router import _make_chat_harness

    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    monkeypatch.setattr(chat_routes, "rate_limit_account", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(chat_routes, "meter_account_usage", lambda *_a, **_kw: (True, ""))

    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness()
    activity_span = {"tokens_in": 12, "tokens_out": 8}
    serve_mod.server.activity_tracker.response_span = (
        lambda *_a, **_kw: contextlib.nullcontext(activity_span)
    )
    deps.chat_formatting_mod = SimpleNamespace(chat_usage=chat_usage)
    deps.thinking_controls_mod.begin_reply_truncation = lambda: ([True], "tok")

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "sonder",
            "messages": [{"role": "user", "content": "Write a short poem."}],
        },
        {"role": "admin", "authorized": True, "account": None},
        model_operation="responses",
        request_temperature=None,
        facade=ModelRequestFacade(),
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 200
    body = payloads[-1][1]
    assert body["object"] == "response"
    assert body["status"] == "incomplete"
    assert body["incomplete_details"] == {"reason": "max_output_tokens"}
    assert body["usage"] == {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 8,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 20,
    }


def test_responses_usage_emits_the_responses_detail_objects():
    """ResponseUsage requires input_tokens_details and output_tokens_details.

    Names checked against openai/openai-openapi (manual_spec) ``ResponseUsage``
    and ``CompletionUsage``: chat ``prompt_tokens_details.cached_tokens`` and
    ``completion_tokens_details.reasoning_tokens`` map to the Responses
    ``input_tokens_details.cached_tokens`` and
    ``output_tokens_details.reasoning_tokens``.
    """
    from sonder_runtime.application.protocol.openai_compatibility import CanonicalResponse

    def usage_of(usage):
        return OpenAICompatibility.render(
            CanonicalResponse(
                operation="responses", response_id="resp-u", model="sonder",
                text="answer", finish_reason="stop", usage=usage,
            )
        )["usage"]

    assert usage_of({
        "prompt_tokens": 14,
        "completion_tokens": 6,
        "total_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 8},
        "completion_tokens_details": {"reasoning_tokens": 4},
    }) == {
        "input_tokens": 14,
        "input_tokens_details": {"cached_tokens": 8},
        "output_tokens": 6,
        "output_tokens_details": {"reasoning_tokens": 4},
        "total_tokens": 20,
    }
    # A backend that reports no breakdown still yields the required shape.
    assert usage_of({"prompt_tokens": 3, "completion_tokens": 2}) == {
        "input_tokens": 3,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 2,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 5,
    }
    # Responses-shaped input passes through without chat-shaped leftovers.
    assert usage_of({
        "input_tokens": 1,
        "input_tokens_details": {"cached_tokens": 1},
        "output_tokens": 1,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 2,
    }) == {
        "input_tokens": 1,
        "input_tokens_details": {"cached_tokens": 1},
        "output_tokens": 1,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 2,
    }


def test_responses_usage_preserves_cache_write_tokens_in_input_tokens_details():
    from sonder_runtime.application.protocol.openai_compatibility import CanonicalResponse

    def usage_of(usage):
        return OpenAICompatibility.render(
            CanonicalResponse(
                operation="responses", response_id="resp-cw", model="sonder",
                text="answer", finish_reason="stop", usage=usage,
            )
        )["usage"]

    # Chat-shaped prompt_tokens_details.cache_write_tokens -> input_tokens_details.cache_write_tokens
    assert usage_of({
        "prompt_tokens": 20,
        "completion_tokens": 5,
        "total_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 6},
    }) == {
        "input_tokens": 20,
        "input_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 6},
        "output_tokens": 5,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 25,
    }
    # Responses-shaped input_tokens_details.cache_write_tokens is preserved (including explicit 0).
    assert usage_of({
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0},
        "output_tokens": 3,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 13,
    }) == {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0},
        "output_tokens": 3,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 13,
    }
    # Top-level cache_write_tokens folds into input_tokens_details without leaking at top level.
    assert usage_of({
        "prompt_tokens": 12,
        "completion_tokens": 4,
        "cache_write_tokens": 9,
    }) == {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 9},
        "output_tokens": 4,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 16,
    }
