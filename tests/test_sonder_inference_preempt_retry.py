"""Retry of ``preempted`` answers from Sonder Inference (runtime PR R1).

A loopback HTTP server scripts one step per POST (an HTTP error, a JSON
document or an event stream) and records every request's headers.  The
gateway's clock and sleep are injected, so no test waits in real time and the
delays the retry loop chose are asserted exactly.
"""
from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway_module
from sonder_runtime.adapters.inference import sse_stream
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
    SonderInferencePreempted,
    SonderInferenceUnreachable,
    _bumped_priority,
    _error_document_fields,
)
from sonder_runtime.application.chat import provider_bridge as bridge
from sonder_runtime.application.chat import stream_sink
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.domain.common.errors import Cancelled, DependencyUnavailable

MODEL = "qwen3.8:27b"


def _chunk(delta, finish=None):
    return {"id": "chatcmpl-p1", "object": "chat.completion.chunk", "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


ROLE = _chunk({"role": "assistant"})
PREEMPT_EVENT = {"error": {"code": "preempted", "message": "request was preempted"}}


def fail(status, code, retry_after=None, message="x"):
    return ("http", status, code, retry_after, message)


def stream(*events):
    return ("stream", list(events))


def good_stream(text="done"):
    return stream(ROLE, _chunk({"content": text}), _chunk({}, "stop"), "[DONE]")


def good_json(text="done"):
    return ("json", text)


class FakeServer:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests: list[dict] = []
        self.headers: list[dict] = []

    def next_step(self):
        # The last step repeats, so "every attempt fails" is one entry.
        return self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]


@contextmanager
def serving(fake: FakeServer):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, status, document, extra=None):
            body = json.dumps(document).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._json(200, {
                "status": "ready", "api_version": 1, "version": "0.1.0", "synthetic": False,
                "backends": [{"name": "llamaserver", "available": True,
                              "capabilities": ["streaming"]}],
                "models": [{"id": MODEL, "backend": "llamaserver", "default": True}],
            })

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.requests.append(payload)
            fake.headers.append({k.lower(): v for k, v in self.headers.items()})
            step = fake.next_step()
            if step[0] == "http":
                _kind, status, code, retry_after, message = step
                extra = {"Retry-After": retry_after} if retry_after is not None else None
                self._json(status, {"error": {"code": code, "message": message}}, extra)
                return
            if step[0] == "json":
                self._json(200, {
                    "id": "chatcmpl-p1", "object": "chat.completion", "model": MODEL,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": step[1]},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                })
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.close_connection = True
            try:
                for event in step[1]:
                    data = event if isinstance(event, str) else json.dumps(event)
                    self.wfile.write(("data: %s\n\n" % data).encode())
                    self.wfile.flush()
            except OSError:
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


class Clock:
    def __call__(self):
        return 1000.0


def _gateway(url, sleeps):
    """Waits are recorded in ``sleeps`` whether they go through the call's
    cancellation token (the normal case, a context always has one) or the
    injected ``sleep`` (a context without one)."""
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(base_url=url, model="default"), env={},
        monotonic=Clock(), sleep=sleeps.append,
    )
    gateway._test_sleeps = sleeps
    return gateway


def _ctx(timeout=30.0, cancellation=None):
    return local_owner_context(
        correlation_id="turn-1", source="http", timeout_seconds=timeout,
        cancellation=cancellation,
    )


def _generate(gateway, *, timeout=30.0, cancellation=None):
    if cancellation is None:
        cancellation = Token(waits=gateway._test_sleeps)
    return gateway.generate(ModelRequest(prompt="hi", tier="general"),
                            _ctx(timeout, cancellation))


class Recorder:
    def __init__(self):
        self.deltas: list[str] = []

    def write(self, text):
        self.deltas.append(text)
        return True


def _streamed_turn(gateway, recorder):
    live = stream_sink.LiveTurnStream(recorder.write)
    payload = {"model": "ignored", "messages": [{"role": "user", "content": "hi"}]}
    with stream_sink.armed(live), bridge.bind_rung("sonder_inference", "general"):
        _shaped, response = bridge.generate_via_gateway(
            gateway, payload, tier="general",
            context=_ctx(cancellation=Token(waits=gateway._test_sleeps)),
        )
    return live, response


class Token:
    cancelled = False

    def __init__(self, *, cancel_on_wait=False, waits=None):
        self.waits: list[float] = [] if waits is None else waits
        self._cancel_on_wait = cancel_on_wait

    def wait(self, timeout):
        self.waits.append(timeout)
        if self._cancel_on_wait:
            self.cancelled = True
        return self.cancelled


# -- HTTP 503 preempted ------------------------------------------------------


def test_preempted_then_ok_retries_once_and_honours_retry_after():
    fake = FakeServer(fail(503, "preempted", "2"), good_json("recovered"))
    sleeps: list[float] = []
    with serving(fake) as url:
        response = _generate(_gateway(url, sleeps))
    assert response.text == "recovered"
    assert len(fake.requests) == 2
    assert sleeps == [2.0]
    assert fake.requests[0] == fake.requests[1]


@pytest.mark.parametrize("retry_after,expected", [
    ("1", 1.0), ("0", 0.25), ("0.01", 0.25), ("999", 5.0), (None, 1.0),
    ("garbage", 1.0), ("-3", 1.0),
])
def test_retry_after_is_clamped_to_the_documented_window(retry_after, expected):
    fake = FakeServer(fail(503, "preempted", retry_after), good_json())
    sleeps: list[float] = []
    with serving(fake) as url:
        _generate(_gateway(url, sleeps))
    assert sleeps == [expected]


def test_every_attempt_preempted_raises_typed_error_after_three_retries():
    fake = FakeServer(fail(503, "preempted", "1"))
    sleeps: list[float] = []
    with serving(fake) as url:
        with pytest.raises(SonderInferencePreempted) as info:
            _generate(_gateway(url, sleeps))
    assert len(fake.requests) == 4
    assert sleeps == [1.0, 1.0, 1.0]
    error = info.value
    assert error.kind == "preempted" and error.retries == 3
    assert error.mid_stream is False and error.retry_after == 1.0
    assert isinstance(error, DependencyUnavailable)
    assert not isinstance(error, SonderInferenceUnreachable)
    assert not isinstance(error, gateway_module.SonderInferenceOverloaded)


def test_deadline_shorter_than_the_delay_raises_without_sleeping():
    fake = FakeServer(fail(503, "preempted", "3"), good_json())
    sleeps: list[float] = []
    token = Token()
    with serving(fake) as url:
        with pytest.raises(SonderInferencePreempted):
            _generate(_gateway(url, sleeps), timeout=1.0, cancellation=token)
    assert len(fake.requests) == 1
    assert sleeps == [] and token.waits == []


def test_cancellation_during_the_wait_stops_the_retry():
    fake = FakeServer(fail(503, "preempted", "1"), good_json())
    sleeps: list[float] = []
    token = Token(cancel_on_wait=True)
    with serving(fake) as url:
        with pytest.raises(Cancelled):
            _generate(_gateway(url, sleeps), cancellation=token)
    assert len(fake.requests) == 1
    assert token.waits == [1.0] and sleeps == []


def test_the_wait_goes_through_the_cancellation_token_when_there_is_one():
    fake = FakeServer(fail(503, "preempted", "2"), good_json())
    sleeps: list[float] = []
    token = Token()
    with serving(fake) as url:
        _generate(_gateway(url, sleeps), cancellation=token)
    assert token.waits == [2.0] and sleeps == []


def test_without_a_cancellation_token_the_injected_sleep_is_used():
    fake = FakeServer(fail(503, "preempted", "2"), good_json())
    sleeps: list[float] = []
    context = local_owner_context(correlation_id="turn-1", source="http", timeout_seconds=30.0)
    object.__setattr__(context, "cancellation", None)
    with serving(fake) as url:
        gateway = _gateway(url, sleeps)
        response = gateway.generate(ModelRequest(prompt="hi", tier="general"), context)
    assert response.text == "done" and sleeps == [2.0]


def test_preempted_never_marks_health_unavailable_or_opens_a_circuit():
    fake = FakeServer(fail(503, "preempted", "1"))
    with serving(fake) as url:
        gateway = _gateway(url, [])
        with pytest.raises(SonderInferencePreempted):
            _generate(gateway)
        assert gateway._health_cache is not None
        assert gateway._health_cache.state not in ("unavailable", "degraded")
        # The endpoint is still used: the next call goes straight to it.
        fake.steps = [good_json("again")]
        assert _generate(gateway).text == "again"


# -- other 503 codes are unchanged -------------------------------------------


def test_backend_unavailable_is_not_preempted_and_is_not_retried():
    fake = FakeServer(fail(503, "backend_unavailable", message="backend crashed"))
    sleeps: list[float] = []
    with serving(fake) as url:
        gateway = _gateway(url, sleeps)
        with pytest.raises(DependencyUnavailable) as info:
            _generate(gateway)
    assert not isinstance(info.value, (SonderInferencePreempted, SonderInferenceUnreachable))
    assert len(fake.requests) == 1 and sleeps == []


def test_not_ready_stays_unreachable_and_degrades_the_health_cache():
    fake = FakeServer(fail(503, "not_ready"))
    sleeps: list[float] = []
    with serving(fake) as url:
        gateway = _gateway(url, sleeps)
        with pytest.raises(SonderInferenceUnreachable):
            _generate(gateway)
        assert gateway._health_cache.state == "degraded"
    assert len(fake.requests) == 1 and sleeps == []


def test_busy_timeout_keeps_its_single_retry():
    fake = FakeServer(fail(503, "backend_unavailable", message="read timed out"))
    sleeps: list[float] = []
    with serving(fake) as url:
        with pytest.raises(DependencyUnavailable) as info:
            _generate(_gateway(url, sleeps))
    assert info.value.kind == "busy_timeout"
    assert len(fake.requests) == 2 and sleeps == [5.0]


# -- mid-stream error events -------------------------------------------------


def test_error_event_before_any_delta_is_retried():
    fake = FakeServer(stream(ROLE, PREEMPT_EVENT), good_stream("second try"))
    sleeps: list[float] = []
    recorder = Recorder()
    with serving(fake) as url:
        live, response = _streamed_turn(_gateway(url, sleeps), recorder)
    assert response.text == "second try"
    assert len(fake.requests) == 2 and sleeps == [1.0]
    assert all(request["stream"] is True for request in fake.requests)
    assert recorder.deltas == ["second try"]
    assert live.forwarded == "second try"


def test_error_event_after_deltas_is_typed_mid_stream_and_never_retried():
    fake = FakeServer(stream(ROLE, _chunk({"content": "Hel"}), _chunk({"content": "lo"}),
                             PREEMPT_EVENT), good_stream())
    sleeps: list[float] = []
    recorder = Recorder()
    with serving(fake) as url:
        with pytest.raises(SonderInferencePreempted) as info:
            _streamed_turn(_gateway(url, sleeps), recorder)
    assert info.value.mid_stream is True
    assert info.value.retries == 0
    assert len(fake.requests) == 1 and sleeps == []
    assert recorder.deltas == ["Hel", "lo"]
    assert "preempted" in str(info.value)


def test_other_error_events_stay_plain_dependency_failures():
    fake = FakeServer(stream(ROLE, _chunk({"content": "a"}),
                             {"error": {"code": "backend_unavailable", "message": "died"}}))
    sleeps: list[float] = []
    with serving(fake) as url:
        with pytest.raises(DependencyUnavailable) as info:
            _streamed_turn(_gateway(url, sleeps), Recorder())
    assert type(info.value) is sse_stream.StreamErrorEvent
    assert info.value.code == "backend_unavailable"
    assert "died" in str(info.value)
    assert len(fake.requests) == 1 and sleeps == []


def test_stream_error_event_carries_code_message_and_mid_stream_flag():
    def consume(*events):
        body = "".join("data: %s\n\n" % json.dumps(event) for event in events)
        return sse_stream.consume_event_stream(
            io.BytesIO(body.encode()), None, limit=1 << 20,
            error_fields=_error_document_fields,
        )

    with pytest.raises(sse_stream.StreamErrorEvent) as early:
        consume(ROLE, PREEMPT_EVENT)
    assert (early.value.code, early.value.message, early.value.mid_stream) == (
        "preempted", "request was preempted", False)
    with pytest.raises(sse_stream.StreamErrorEvent) as late:
        consume(ROLE, _chunk({"content": "x"}), PREEMPT_EVENT)
    assert late.value.mid_stream is True
    with pytest.raises(sse_stream.StreamErrorEvent) as late_tool:
        consume(ROLE, _chunk({"tool_calls": [{"index": 0, "id": "c", "function": {
            "name": "f", "arguments": "{"}}]}), PREEMPT_EVENT)
    assert late_tool.value.mid_stream is True
    with pytest.raises(sse_stream.StreamErrorEvent) as bare:
        consume({"error": {}})
    assert bare.value.code == "" and "(error)" in str(bare.value)


# -- X-Sonder-Priority bump --------------------------------------------------


@pytest.mark.parametrize("original,expected", [
    ("3", ["3", "4", "5", "6"]),
    ("15", ["15", "16", "16", "16"]),
    ("-2", ["-2", "-1", "0", "1"]),
    ("16", ["16", "16", "16", "16"]),
])
def test_each_retry_raises_an_integer_priority_by_one_capped_at_the_maximum(
        monkeypatch, original, expected):
    monkeypatch.setattr(gateway_module, "correlation_headers",
                        lambda context: {"X-Sonder-Priority": original})
    fake = FakeServer(fail(503, "preempted", "1"))
    with serving(fake) as url:
        with pytest.raises(SonderInferencePreempted):
            _generate(_gateway(url, []))
    assert [h["x-sonder-priority"] for h in fake.headers] == expected


def test_class_name_priority_is_sent_unchanged_on_every_attempt():
    fake = FakeServer(fail(503, "preempted", "1"))
    with serving(fake) as url:
        with pytest.raises(SonderInferencePreempted):
            _generate(_gateway(url, []))
    assert [h["x-sonder-priority"] for h in fake.headers] == ["interactive"] * 4


def test_the_bump_does_not_leak_into_the_next_call(monkeypatch):
    monkeypatch.setattr(gateway_module, "correlation_headers",
                        lambda context: {"X-Sonder-Priority": "3"})
    fake = FakeServer(fail(503, "preempted", "1"), good_json(), good_json())
    with serving(fake) as url:
        gateway = _gateway(url, [])
        _generate(gateway)
        _generate(gateway)
    assert [h["x-sonder-priority"] for h in fake.headers] == ["3", "4", "3"]


def test_bumped_priority_helper():
    assert _bumped_priority("0", 0) == "0"
    assert _bumped_priority("+4", 2) == "6"
    assert _bumped_priority("subagent", 3) == "subagent"
    assert _bumped_priority("background", 1) == "background"


# -- Responses client classifier ----------------------------------------------


def test_responses_client_classifies_preempted_without_changing_other_503s():
    from sonder_runtime.adapters.inference import sonder_responses_client as responses

    def body(code):
        return json.dumps({"error": {"code": code, "message": "m"}}).encode()

    preempted = responses._classify_http_error(503, body("preempted"))
    assert isinstance(preempted, SonderInferencePreempted) and preempted.mid_stream is False
    assert not isinstance(preempted, (SonderInferenceUnreachable, responses.CapacityExceeded))
    overloaded = responses._classify_http_error(503, body("overloaded"))
    assert isinstance(overloaded, responses.CapacityExceeded)
    other = responses._classify_http_error(503, body("backend_unavailable"))
    assert type(other) is DependencyUnavailable


def test_responses_client_mid_stream_preempted_event_is_typed():
    from sonder_runtime.adapters.inference import sonder_responses_client as responses

    frame = json.dumps({"error": {"code": "preempted", "message": "gone"}})
    with pytest.raises(SonderInferencePreempted) as info:
        responses._parse_sse_frame("error", frame)
    assert info.value.mid_stream is True
    with pytest.raises(DependencyUnavailable) as plain:
        responses._parse_sse_frame("error", json.dumps({"error": {"code": "x", "message": "y"}}))
    assert type(plain.value) is DependencyUnavailable
