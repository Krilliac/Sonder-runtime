"""W3C ``traceparent`` is sent to Sonder-Inference only, and only when valid."""
from __future__ import annotations

import dataclasses
import json
import re

import pytest

from sonder_runtime.adapters.inference.openrouter_gateway import OpenRouterGateway
from sonder_runtime.adapters.inference.sonder_inference_gateway import correlation_headers
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.observability.trace_context import TraceParent
from sonder_runtime.application.ports.model_gateway import ModelRequest

from sonder_runtime.application.context import current_operation_context
from tests.test_observatory_http_routes import (
    _application, _open_chat, _request, _serve, local_open,  # noqa: F401
)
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
    assert value.startswith("00-%s-" % TRACE) and value.endswith("-01")
    assert value.split("-")[2] != SPAN  # a child span, not the caller's id
    again = correlation_headers(ctx)["traceparent"]
    assert again.split("-")[1] == TRACE and again != value  # fresh span per request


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


def _chat_to_si(monkeypatch, inbound):
    """POST a chat turn with ``inbound`` traceparent; return the SI POST headers."""
    fake = FakeInference()

    def fake_answer(prompt, history, **kwargs):
        _gateway(fake).generate(
            ModelRequest(prompt="x", tier="fast"), current_operation_context(),
        )
        return "ok"

    _open_chat(monkeypatch, fake_answer)
    body = json.dumps({"model": "sonder", "messages": [{"role": "user", "content": "hi"}]})
    headers = {"Content-Type": "application/json"}
    if inbound is not None:
        headers["traceparent"] = inbound
    with _serve(monkeypatch, _application()) as port:
        status, _, payload = _request(port, "POST", "/v1/chat/completions",
                                      body=body, headers=headers)
    assert status == 200, payload
    return fake.posts[0][2]


@pytest.mark.usefixtures("local_open")
def test_inbound_valid_traceparent_reaches_si_as_child_span(monkeypatch):
    sent = _chat_to_si(monkeypatch, "00-%s-%s-01" % (TRACE, SPAN))
    version, trace, span, flags = sent["traceparent"].split("-")
    assert (version, trace, flags) == ("00", TRACE, "01")
    assert re.fullmatch(r"[0-9a-f]{16}", span) and span != SPAN


@pytest.mark.usefixtures("local_open")
def test_unknown_trace_flags_are_zeroed_on_the_si_request(monkeypatch):
    # W3C Trace Context: only the sampled bit is defined; others go out as 0.
    sent = _chat_to_si(monkeypatch, "00-%s-%s-ff" % (TRACE, SPAN))
    assert sent["traceparent"].split("-")[3] == "01"
    sent = _chat_to_si(monkeypatch, "00-%s-%s-fe" % (TRACE, SPAN))
    assert sent["traceparent"].split("-")[3] == "00"


@pytest.mark.parametrize("inbound", [
    "garbage", "00-%s-%s-01" % (TRACE.upper(), SPAN), "00-%s-%s-01" % ("0" * 32, SPAN),
    "ff-%s-%s-01" % (TRACE, SPAN),
])
@pytest.mark.usefixtures("local_open")
def test_inbound_malformed_traceparent_sends_nothing_to_si(monkeypatch, inbound):
    assert "traceparent" not in _chat_to_si(monkeypatch, inbound)


@pytest.mark.usefixtures("local_open")
def test_no_inbound_traceparent_is_never_minted(monkeypatch):
    assert "traceparent" not in _chat_to_si(monkeypatch, None)
