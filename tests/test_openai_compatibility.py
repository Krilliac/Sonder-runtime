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
