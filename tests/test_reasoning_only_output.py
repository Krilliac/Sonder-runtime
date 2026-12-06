"""A completed reply with reasoning but no answer is a model-output error.

A thinking model that spends its whole budget on reasoning returns
``content == ""`` with ``reasoning_content`` set.  The provider is healthy, so
this must never be classified as provider unavailability (HTTP 503,
``provider_unavailable``), and the reasoning must never become the answer.
"""
from __future__ import annotations

import pytest

from sonder_runtime.application.chat import provider_bridge as bridge
from sonder_runtime.application.ports.model_gateway import ModelRequest, require_model_text
from sonder_runtime.application.routing import tier_escalation
from sonder_runtime.domain.common.errors import DependencyUnavailable, SonderError
from tests.test_sonder_inference_native_tools import FakeInference, _ctx, _gateway

REASONING = "Let me think about this at length before answering."


def _reply(content, *, reasoning=REASONING, finish="stop"):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return {
        "id": "c1",
        "object": "chat.completion",
        "model": "qwen3.8:27b",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 40},
        "sonder": {"api_version": 1},
    }


def _failure(content, **kwargs) -> SonderError:
    fake = FakeInference(chat=lambda payload: _reply(content, **kwargs))
    with pytest.raises(SonderError) as caught:
        _gateway(fake).generate(ModelRequest(prompt="hi", tier="code"), _ctx())
    return caught.value


@pytest.mark.parametrize("content", ["", "   ", None])
def test_reasoning_only_reply_is_not_dependency_unavailable(content):
    error = _failure(content)
    assert not isinstance(error, DependencyUnavailable)
    assert error.code == "MODEL_OUTPUT_EMPTY"
    assert error.retryable is False
    assert "reasoning" in str(error)
    assert "max_tokens" in str(error)
    assert REASONING not in str(error)


def test_empty_reply_without_reasoning_is_not_dependency_unavailable():
    error = _failure("", reasoning=None)
    assert not isinstance(error, DependencyUnavailable)
    assert error.code == "MODEL_OUTPUT_EMPTY"


def test_bridge_classifies_reasoning_only_reply_as_502_model_output_empty():
    failure = bridge.classify_failure(_failure(""), provider="sonder_inference")
    assert failure.kind == "model_output_empty"
    assert failure.status == 502
    assert "unavailable" not in failure.detail
    assert REASONING not in failure.detail


def test_model_output_empty_is_terminal_not_a_provider_outage():
    failure = bridge.classify_failure(_failure(""), provider="sonder_inference")
    assert failure.kind != bridge.PROVIDER_UNAVAILABLE_KIND
    assert tier_escalation.failure_reason(error=failure) is None


def test_non_text_provider_output_stays_dependency_unavailable():
    with pytest.raises(DependencyUnavailable):
        require_model_text(123)
