"""The runtime consumes Sonder-Inference's ``sonder`` response meta object.

Contract: Sonder-Inference ``docs/SERVER.md`` ("Non-streaming response" and
the streaming final chunk) -- ``sonder: {api_version, request_id, session_id,
backend, synthetic, token_counts_from_backend, warnings?}``.  These tests use
fake SI responses (no network) for both shapes and prove that the request id
reaches the provider-attempt telemetry, backend-counted usage is preferred
over a local estimate, warnings are logged once per request, and an absent or
malformed meta object leaves behaviour unchanged.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from sonder_runtime.adapters.inference import si_response_meta
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
    _error_document_fields,
)
from sonder_runtime.adapters.inference.sse_stream import _Aggregate
from sonder_runtime.application.chat.provider_bridge import ollama_shape
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.observability import runtime_telemetry as rt
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.application.session import provider_attempts as attempts

PROMPT = "PROMPT-TEXT-never-logged"


def _health():
    return {
        "status": "ready", "api_version": 1, "version": "0.1.0", "synthetic": False,
        "backends": [{"name": "mock", "available": True, "capabilities": ["chat"]}],
        "models": [{"id": "mock", "backend": "mock", "default": True}],
    }


class Fake:
    def __init__(self, document):
        self.document = document
        self.posts = 0

    def get(self, url, headers, timeout):
        if "/v1/sonder/health" in url:
            return 200, json.dumps(_health()).encode()
        if "/v1/sonder/identity" in url:
            return 404, b"{}"
        return 404, json.dumps({"error": {"code": "not_found", "message": "no"}}).encode()

    def post(self, url, payload, headers, timeout):
        self.posts += 1
        return json.loads(json.dumps(self.document))


def _sonder(**overrides):
    meta = {"api_version": 1, "request_id": "req-si-42", "session_id": "s1",
            "backend": "mock", "synthetic": False, "token_counts_from_backend": True}
    meta.update(overrides)
    return {key: value for key, value in meta.items() if value is not None}


def _document(*, sonder=None, usage=None, timings=None):
    body = {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "mock",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                     "finish_reason": "stop"}],
    }
    if usage is not None:
        body["usage"] = usage
    if timings is not None:
        body["timings"] = timings
    if sonder is not None:
        body["sonder"] = sonder
    return body


def _streamed(*, sonder, usage=None):
    """Fold real SSE chunks (final chunk carries timings + sonder) into one document."""
    final = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "mock",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    if usage is not None:
        final["usage"] = usage
    if sonder is not None:
        final["sonder"] = sonder
    chunks = [
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "mock",
         "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "mock",
         "choices": [{"index": 0, "delta": {"content": "hi"}}]},
        final,
    ]
    aggregate = _Aggregate(None)
    for chunk in chunks:
        aggregate.event(json.dumps(chunk), _error_document_fields)
    aggregate.event("[DONE]", _error_document_fields)
    return aggregate.document()


def _generate(document):
    fake = Fake(document)
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        monotonic=lambda: 1000.0,
        wall_clock=lambda: datetime(2026, 9, 26, tzinfo=timezone.utc),
    )
    response = gateway.generate(
        ModelRequest(prompt=PROMPT, tier="fast"),
        local_owner_context(correlation_id="turn-1", source="http", cloud_allowed=False,
                            timeout_seconds=30.0),
    )
    return gateway, response


USAGE = {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}


# -- 1. request id -----------------------------------------------------------


@pytest.mark.parametrize("shape", ["json", "stream"])
def test_si_request_id_is_carried_on_the_response_and_meta(shape):
    if shape == "json":
        document = _document(sonder=_sonder(), usage=USAGE)
    else:
        document = _streamed(sonder=_sonder(), usage=USAGE)
    gateway, response = _generate(document)
    assert response.upstream_request_id == "req-si-42"
    assert gateway.last_response_meta["upstream_request_id"] == "req-si-42"
    assert ollama_shape(response)["upstream_request_id"] == "req-si-42"


class _Observer:
    def __init__(self):
        self.finished = []

    def provider_send_started(self, provider, operation, model):
        return object()

    def provider_send_finished(self, handle, *, model=None, prompt_tokens=None,
                               completion_tokens=None, error_code=None, timings=None,
                               upstream_request_id=None):
        self.finished.append(upstream_request_id)


def test_dispatch_provider_reports_the_upstream_id_to_the_observer():
    _gateway, response = _generate(_document(sonder=_sonder(), usage=USAGE))
    observer = _Observer()
    attempts.install_provider_attempt_observer(observer)
    try:
        attempts.dispatch_provider(
            "sonder-inference", "/api/chat", {"model": "mock"},
            lambda: ollama_shape(response),
        )
    finally:
        attempts.clear_provider_attempt_observer(observer)
    assert observer.finished == ["req-si-42"]


class _Sink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


def _route_fields(reply):
    sink = _Sink()
    clock = iter(range(0, 10_000))
    runtime = rt.RuntimeTelemetry(
        sink, session_id="rts-0123456789ab", version="0.9.0",
        clock=lambda: datetime(2026, 9, 26, tzinfo=timezone.utc),
        monotonic=lambda: next(clock) / 1000.0,
    )
    attempts.install_provider_attempt_observer(runtime)
    try:
        turn = runtime.begin_turn(turn_id="req-abc123", surface="http.chat_completions",
                                  stream=False, requested_model="sonder")
        with runtime.activate(turn):
            attempts.dispatch_provider("sonder-inference", "/api/chat", {"model": "mock"},
                                       lambda: reply)
        runtime.finish_turn(turn, outcome="completed", http_status=200)
    finally:
        attempts.clear_provider_attempt_observer(runtime)
    return next(e.fields for e in sink.events if e.event_code == "route.selected")


def test_route_selected_carries_the_si_request_id_for_correlation():
    _gateway, response = _generate(_document(sonder=_sonder(), usage=USAGE))
    fields = _route_fields(ollama_shape(response))
    assert fields["upstream_request_id"] == "req-si-42"
    assert fields["provider"] == "sonder_inference"
    assert PROMPT not in json.dumps(dict(fields))


@pytest.mark.parametrize("bad", ["has space", "x" * 129, "semi;colon", "new\nline", ""])
def test_route_selected_drops_an_unsafe_upstream_id(bad):
    fields = _route_fields({"model": "mock", "message": {"content": "x"},
                            "prompt_eval_count": 1, "eval_count": 1,
                            "upstream_request_id": bad})
    assert "upstream_request_id" not in fields


# -- 2. backend-counted usage is preferred over a local estimate ----------------


def test_backend_counted_total_completes_a_missing_side():
    usage = {"prompt_tokens": 4, "total_tokens": 10}
    gateway, response = _generate(_document(sonder=_sonder(), usage=usage))
    assert (response.tokens_in, response.tokens_out) == (4, 6)
    assert gateway.last_response_meta["token_counts_from_backend"] is True
    shaped = ollama_shape(response)
    assert (shaped["prompt_eval_count"], shaped["eval_count"]) == (4, 6)


def test_streamed_backend_counts_without_usage_come_from_timings():
    # Final chunk without ``usage`` (include_usage off): SI's timings carry the
    # backend counts, and the flag is recorded for the turn.
    document = _streamed(sonder=_sonder(), usage=None)
    document["timings"] = {"prompt_n": 4, "predicted_n": 6, "total_ms": 5.0}
    gateway, response = _generate(document)
    assert (response.tokens_in, response.tokens_out) == (4, 6)
    assert gateway.last_response_meta["token_counts_from_backend"] is True


@pytest.mark.parametrize("flag", [False, None, "yes"])
def test_without_the_backend_flag_a_missing_side_stays_missing(flag):
    sonder = _sonder(token_counts_from_backend=flag)
    _gateway, response = _generate(
        _document(sonder=sonder, usage={"prompt_tokens": 4, "total_tokens": 10}))
    assert (response.tokens_in, response.tokens_out) == (4, None)


def test_absent_meta_keeps_the_current_counts_behaviour():
    _gateway, response = _generate(
        _document(sonder=None, usage={"prompt_tokens": 4, "total_tokens": 10}))
    assert (response.tokens_in, response.tokens_out) == (4, None)


def test_an_inconsistent_total_is_not_used_even_when_backend_counted():
    _gateway, response = _generate(
        _document(sonder=_sonder(), usage={"prompt_tokens": 12, "total_tokens": 10}))
    assert (response.tokens_in, response.tokens_out) == (12, None)


def test_present_counts_are_never_overridden_by_the_total():
    _gateway, response = _generate(_document(
        sonder=_sonder(), usage={"prompt_tokens": 4, "completion_tokens": 5,
                                 "total_tokens": 99}))
    assert (response.tokens_in, response.tokens_out) == (4, 5)


# -- 3. warnings: bounded log, no prompt text, once per request ---------------


@pytest.mark.parametrize("shape", ["json", "stream"])
def test_warnings_are_logged_once_per_request_id(shape, caplog):
    sonder = _sonder(warnings=["empty_content_at_length", "reasoning_budget_ignored"])
    make = (lambda: _document(sonder=sonder, usage=USAGE)) if shape == "json" \
        else (lambda: _streamed(sonder=sonder, usage=USAGE))
    gateway, _ = _generate(make())
    caplog.set_level(logging.WARNING)
    caplog.clear()
    _generate(make())
    texts = [r.getMessage() for r in caplog.records if "reported warnings" in r.getMessage()]
    assert len(texts) == 1
    assert "req-si-42" in texts[0] and "empty_content_at_length" in texts[0]
    assert PROMPT not in texts[0]
    # The same gateway answering the same id again stays silent (dedup).
    fake = Fake(make())
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        monotonic=lambda: 1000.0,
        wall_clock=lambda: datetime(2026, 9, 26, tzinfo=timezone.utc),
    )
    ctx = local_owner_context(correlation_id="turn-1", source="http", cloud_allowed=False,
                              timeout_seconds=30.0)
    caplog.clear()
    gateway.generate(ModelRequest(prompt=PROMPT, tier="fast"), ctx)
    gateway.generate(ModelRequest(prompt=PROMPT, tier="fast"), ctx)
    again = [r for r in caplog.records if "reported warnings" in r.getMessage()]
    assert len(again) == 1


def test_warnings_are_bounded_and_control_characters_stripped():
    meta = si_response_meta.parse_si_meta({"sonder": {
        "request_id": "r", "warnings": ["a\nb" + "z" * 500] + [f"w{i}" for i in range(50)]
        + [7, None, {"x": 1}]}})
    assert meta is not None
    assert len(meta.warnings) == 8
    assert all(len(w) <= 120 and "\n" not in w for w in meta.warnings)


def test_a_new_request_id_logs_again(caplog):
    deduper = si_response_meta.WarningDeduper(logging.getLogger("t"), "si")
    caplog.set_level(logging.WARNING, logger="t")
    one = si_response_meta.SiResponseMeta("a", None, ("w",))
    two = si_response_meta.SiResponseMeta("b", None, ("w",))
    assert deduper.report(one) and not deduper.report(one) and deduper.report(two)


def test_warnings_enforce_code_grammar_and_drop_freeform_prompt_text():
    meta = si_response_meta.parse_si_meta({
        "sonder": {
            "request_id": "req-warn-1",
            "warnings": [
                f"echoed {PROMPT}",
                "freeform text with spaces",
                "bad\x00code",
                "x" * 65,
                "valid_code:1.0-ok",
            ],
        }
    })
    assert meta is not None
    assert meta.warnings == ("valid_code:1.0-ok",)
    assert PROMPT not in repr(meta)


# -- absent / malformed meta never changes behaviour or raises -----------------


@pytest.mark.parametrize("sonder", [
    None, "garbage", 7, [], ["request_id"], {}, {"request_id": 5},
    {"request_id": ["x"], "warnings": "not-a-list", "token_counts_from_backend": "true"},
    {"request_id": "bad id with spaces", "warnings": [1, 2, None]},
    {"request_id": "x" * 1000},
])
@pytest.mark.parametrize("shape", ["json", "stream"])
def test_absent_or_malformed_meta_fails_soft(sonder, shape, caplog):
    if isinstance(sonder, str) and shape == "stream":
        pytest.skip("the stream aggregator itself owns non-object extras")
    document = (_document(sonder=sonder, usage=USAGE) if shape == "json"
                else _streamed(sonder=sonder, usage=USAGE))
    caplog.set_level(logging.WARNING)
    gateway, response = _generate(document)
    assert response.text == "hi" and response.model == "mock"
    assert (response.tokens_in, response.tokens_out) == (4, 6)
    assert response.upstream_request_id is None
    assert "upstream_request_id" not in ollama_shape(response)
    assert "upstream_request_id" not in gateway.last_response_meta
    assert not [r for r in caplog.records if "reported warnings" in r.getMessage()]
