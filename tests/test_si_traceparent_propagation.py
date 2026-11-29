"""W3C ``traceparent`` is sent to Sonder-Inference only, and only when valid."""
from __future__ import annotations

import dataclasses
import re

import pytest

from sonder_runtime.adapters.inference.openrouter_gateway import OpenRouterGateway
from sonder_runtime.adapters.inference.sonder_inference_gateway import correlation_headers
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.observability.trace_context import TraceParent
from sonder_runtime.application.ports.model_gateway import ModelRequest

from tests.test_sonder_inference_gateway import FakeInference, _gateway

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"
WELL_FORMED = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")


def _ctx(trace_parent=None):
    return local_owner_context(
        correlation_id="turn-1", source="http", timeout_seconds=30.0,
        trace_parent=trace_parent,
    )


def test_si_request_carries_well_formed_traceparent_with_context():
    fake = FakeInference()
    ctx = _ctx(TraceParent(trace_id=TRACE, parent_id=SPAN, flags=1))
    _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), ctx)
    value = fake.posts[0][2]["traceparent"]
    assert WELL_FORMED.fullmatch(value)
    assert value == "00-%s-%s-01" % (TRACE, SPAN)


def test_no_context_means_no_header():
    fake = FakeInference()
    _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert "traceparent" not in fake.posts[0][2]
    assert "traceparent" not in correlation_headers(_ctx())


@pytest.mark.parametrize("bad", [
    TraceParent(trace_id="0" * 32, parent_id=SPAN),
    TraceParent(trace_id=TRACE, parent_id="0" * 16),
    TraceParent(trace_id=TRACE.upper(), parent_id=SPAN),
    TraceParent(trace_id=TRACE[:-1], parent_id=SPAN),
    TraceParent(trace_id=TRACE, parent_id=SPAN, flags=256),
    TraceParent(trace_id=TRACE, parent_id=SPAN, flags="zz"),
    "00-%s-%s-01" % (TRACE, SPAN),
    object(),
])
def test_malformed_context_sends_no_header(bad):
    ctx = dataclasses.replace(_ctx(), trace_parent=bad)
    assert "traceparent" not in correlation_headers(ctx)


def test_third_party_provider_never_gets_traceparent():
    ctx = _ctx(TraceParent(trace_id=TRACE, parent_id=SPAN, flags=1))
    gateway = OpenRouterGateway(env={
        "SONDER_ALLOW_CLOUD": "1", "OPENROUTER_API_KEY": "k",
        "SONDER_OPENROUTER_MODEL": "meta-llama/llama-3.3-70b-instruct",
    }, policy_models=None)
    assert "traceparent" not in {
        name.lower() for name in gateway._attribution_headers(ctx)
    }
