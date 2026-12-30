"""Offline regression tests for extended CPU streaming timeouts and diagnostics."""
from __future__ import annotations

import contextlib
import io
import json
import socket
import threading
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sonder_runtime.adapters import gateway_generation
from sonder_runtime.adapters import legacy_chat_bridge as legacy
from sonder_runtime.adapters.inference import sonder_inference_gateway as si
from sonder_runtime.adapters.inference import sse_stream
from sonder_runtime.application import context as operation
from sonder_runtime.application.chat import provider_bridge, stream_sink
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.interfaces.http.facades import chat_routes

TOTAL = "SONDER_INFERENCE_STREAM_TOTAL_TIMEOUT_SECONDS"
NORMAL = "SONDER_INFERENCE_TIMEOUT_SECONDS"
IDLE = "SONDER_INFERENCE_STREAM_IDLE_TIMEOUT_SECONDS"
FIRST = "SONDER_INFERENCE_STREAM_FIRST_CONTENT_TIMEOUT_SECONDS"
HEALTH = {
    "status": "ready", "api_version": 1, "version": "0.1.0", "synthetic": False,
    "backends": [{"name": "mock", "available": True, "capabilities": ["chat", "streaming"]}],
    "models": [{"id": "cpu", "backend": "mock", "default": True}],
}


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setenv("SONDER_ALLOW_CLOUD", "0")
    monkeypatch.setenv("SONDER_GPU_ADMISSION", "off")
    monkeypatch.delenv("SONDER_GPU_STREAMED_MODELS", raising=False)
    for key in ("SONDER_HOME", "SONDER_STATE_HOME", "SONDER_MACHINE_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "state"))
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda *_: pytest.fail("Unexpected network connection"),
    )
    monkeypatch.setattr(
        si.OpenAICompatibleGateway,
        "_backend_admission",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )
    return SimpleNamespace(
        si=si,
        sse=sse_stream,
        legacy=legacy,
        bridge=provider_bridge,
        sink=stream_sink,
        routes=chat_routes,
        operation=operation,
        context=local_owner_context,
    )


def event(delta, finish=None):
    chunk = {"model": "cpu", "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return b"data: " + json.dumps(chunk).encode() + b"\n\n"


def text(piece):
    return event({"content": piece})


END = event({}, "stop") + b"data: [DONE]\n\n"
PING = b": keep-alive\n\n"
ACTIVE = [(100, text("A")), (100, text("B")), (100, text("C")), (100, text("D") + END)]


class Wire:
    """Fake urllib peer. Drive the actual exchange budget and parser in virtual seconds."""

    def __init__(self, rt, mp):
        self.headers = {"Content-Type": "text/event-stream"}
        self.rt = rt
        self.now = 0.0
        self.sent = []
        self.pieces = []
        self.rows = iter(())
        self.closed = False
        self.buffered = False
        self.disconnected = False
        self.live = rt.sink.LiveTurnStream(self.write)
        mp.setattr(rt.sse, "time", self)
        mp.setattr(rt.operation, "time", self)
        mp.setattr(rt.si, "time", self)
        mp.setattr(rt.si, "_BudgetedHTTPSHandler", lambda budget: None)
        mp.setattr(rt.sse.urllib.request, "build_opener", self.opener)

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration

    def write(self, piece):
        self.pieces.append(piece)
        return not self.disconnected

    def opener(self, *handlers):
        self.budget = next(h._budget for h in handlers if hasattr(h, "_budget"))
        return self

    def open(self, request, *, timeout):
        self.sent.append(request)
        self.timeout = timeout
        assert self.budget._timer.interval == pytest.approx(timeout)
        assert json.loads(request.data)["stream"] is True
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def script(self, steps):
        self.rows = iter((delay if i == 0 else 0, line)
                         for delay, frame in steps
                         for i, line in enumerate(frame.splitlines(keepends=True)))

    def readline(self, _size):
        delay, line = next(self.rows, (0, b""))
        self.now += delay
        if self.now >= self.timeout:
            self.budget._expire()
            if not self.buffered:
                raise OSError("simulated exchange shutdown")
        return line

    def gateway(self, env, **kwargs):
        def health(url, *_):
            if url.endswith("/v1/models"):
                return 404, b"{}"
            assert url.endswith("/v1/sonder/health")
            return 200, json.dumps(HEALTH).encode()

        return self.rt.si.SonderInferenceGateway(
            env=env, monotonic=self.monotonic, get_transport=health,
            request_admission=self.rt.si.HostModelRequestAdmission(None), **kwargs,
        )

    def send(self, steps, env, *, deadline=None, bridged=False):
        self.script(steps)
        rt = self.rt
        gateway = self.gateway(env)
        context = rt.context(correlation_id="stream-test", source="http", timeout_seconds=deadline)
        with rt.sink.armed(self.live):
            if bridged:
                with rt.bridge.bind_rung("sonder_inference", "general") as rung:
                    return rt.legacy.chat_request(
                        gateway, {"messages": [{"role": "user", "content": "hi"}]},
                        rung, context=context,
                    )
            with rt.sink.claimed_for_call():
                return gateway.generate(rt.si.ModelRequest(prompt="hi", tier="general"), context)


@pytest.fixture
def wire(runtime, monkeypatch):
    return Wire(runtime, monkeypatch)


def test_inherited_300s_reproduces_cutoff_despite_deltas(wire):
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="total timeout fired") as err:
        wire.send(ACTIVE, {})
    assert err.value.timeout_kind == "total"
    assert wire.timeout == 300
    assert wire.pieces == ["A", "B"] and len(wire.sent) == 1
    assert wire.closed


def test_live_content_crosses_300_seconds(wire):
    answer = wire.send(ACTIVE, {TOTAL: "3600", IDLE: "120"})
    assert wire.timeout == 3600 and wire.now == 400
    assert answer.text == "".join(wire.pieces) == "ABCD"
    assert len(wire.sent) == 1 and wire.closed
    assert wire.rt.sse.current_stall_limits() == wire.rt.sse.StallLimits()


@pytest.mark.parametrize("delta", [
    {"reasoning_content": "thinking"}, {"reasoning": "more"},
    {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]},
])
def test_hidden_model_deltas_renew_progress(wire, delta):
    # Stop at transport aggregation, before gateway tool-schema validation.
    wire.script([(200, event(delta)), (200, text("answer") + END)])
    with wire.rt.sse.stall_limits(0, 300, progress=300):
        doc = wire.rt.si.direct_post_transport("http://127.0.0.1:1/v1/chat/completions",
                                              {"stream": True}, {}, 900)
    assert doc["choices"][0]["message"]["content"] == "answer"


@pytest.mark.parametrize(("steps", "settings", "kind", "message"), [
    ([(1, text("A")), (31, text("late") + END)], {IDLE: "30"}, "idle", "idle timeout"),
    ([(10, PING), (11, event({"role": "assistant"})), (11, text("late") + END)],
     {FIRST: "30", IDLE: "15"}, "first_content", "first-content timeout"),
    ([(160, PING), (150, PING)], {}, "first_content", "first-content timeout"),
    ([(1, text("A")), (100, PING), (100, event({})), (101, PING)],
     {IDLE: "120"}, "progress", "progress timeout"),
    ([(1, text("A")), (180, event({"tool_calls": [{}]})), (121, text("late"))],
     {}, "progress", "progress timeout"),
    (ACTIVE, {TOTAL: "350"}, "total", "total timeout"),
    (ACTIVE, {TOTAL: "150"}, "total", "total timeout"),
])
def test_typed_timeout_reaches_http_terminal_frame(wire, steps, settings, kind, message):
    rt = wire.rt
    with pytest.raises(rt.legacy.ModelCallError) as raised:
        wire.send(steps, {TOTAL: "3600", **settings}, bridged=True)
    error = raised.value
    assert error.kind == "timeout" and error.timeout_kind == kind
    assert message in error.detail and len(wire.sent) == 1
    assert rt.sse.current_stall_limits() == rt.sse.StallLimits()
    fields = rt.routes._model_timeout_fields(error.restamped(attempts=1, cloud=False))
    handler = SimpleNamespace(wfile=io.BytesIO())
    early = SimpleNamespace(stop=lambda: True, lock=threading.Lock(), completion_id="turn")
    handler._early_stream = early
    adapter = SimpleNamespace(_send_stream_terminal_error=rt.routes.send_stream_terminal_error)
    assert rt.routes.end_early_stream_with_error(
        handler, SimpleNamespace(Handler=adapter), error.detail, "server_error",
        "MODEL_CALL_504", "cpu", **fields,
    )
    frames = handler.wfile.getvalue().split(b"\n\n")
    body = json.loads(frames[0].removeprefix(b"data: "))
    assert body["error"] == {"message": error.detail, "type": "server_error",
                             "code": "MODEL_CALL_504", "timeout_kind": kind}
    assert frames[1:] == [b"data: [DONE]", b""]


def test_smaller_operation_deadline_and_forwarded_header_win(wire):
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="total timeout"):
        wire.send(ACTIVE, {TOTAL: "3600"}, deadline=180)
    assert wire.timeout == 180
    assert int(wire.sent[0].get_header("X-sonder-deadline-ms")) == 180000
    assert wire.pieces == ["A"]


def test_explicit_long_prefill_then_rolling_gap(wire):
    answer = wire.send([(410, text("slow")), (280, text(" CPU") + END)],
                       {TOTAL: "1000", FIRST: "450"})
    assert answer.text == "slow CPU"


def test_disconnect_is_not_a_timeout_or_retry(wire):
    wire.disconnected = True
    with pytest.raises(wire.rt.si.Cancelled):
        wire.send(ACTIVE, {TOTAL: "3600"})
    assert len(wire.sent) == 1 and wire.closed


def test_json_fallback_does_not_gain_the_extended_window(wire, monkeypatch):
    wire.headers = {"Content-Type": "application/json"}

    def read(_size):
        wire.now += 310
        return b'{"model":"cpu","choices":[{"message":{"content":"late"}}]}' if wire.now == 310 else b""

    monkeypatch.setattr(wire, "read", read, raising=False)
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="JSON fallback"):
        wire.send([], {TOTAL: "3600"})


def test_complete_frame_buffered_after_total_is_rejected(wire):
    wire.buffered = True
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="total timeout"):
        wire.send([(10, text("x")), (51, text("late") + END)], {TOTAL: "60"})
    assert wire.pieces == ["x"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_early_socket_timeout_is_distinct_and_sanitized(wire, monkeypatch, wrapped):
    def fail(*args, **kwargs):
        exc = TimeoutError("do-not-echo")
        raise urllib.error.URLError(exc) if wrapped else exc

    monkeypatch.setattr(wire, "open", fail)
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="socket timeout") as raised:
        wire.send([], {TOTAL: "3600"})
    assert raised.value.timeout_kind == "socket"
    assert "do-not-echo" not in str(raised.value)


def test_nonstream_timeout_unchanged(wire):
    seen = []

    def transport(url, payload, headers, timeout):
        seen.append((payload["stream"], timeout))
        return {"model": "cpu", "choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}]}

    rt = wire.rt
    gateway = wire.gateway({TOTAL: "3600", NORMAL: "42"}, transport=transport)
    result = gateway.generate(rt.si.ModelRequest(prompt="hi", tier="general"),
                              rt.context(correlation_id="plain"))
    assert result.text == "plain" and seen == [(False, 42)]


@pytest.mark.parametrize("raw", ["-1", "86401", "nan", "inf", "bad"])
def test_invalid_total_rejected(runtime, raw):
    with pytest.raises(runtime.si.InvalidInput, match=TOTAL):
        runtime.si.config_from_env({TOTAL: raw})


def test_default_zero_and_maximum(runtime):
    for raw, expected in [("", 0), ("0", 0), ("86400", 86400)]:
        cfg = runtime.si.config_from_env({TOTAL: raw})
        assert cfg.stream_total_seconds == expected
    with pytest.raises(runtime.si.InvalidInput):
        runtime.si.SonderInferenceConfig(stream_total_seconds=True)


def test_unclassified_error_retains_original_wire_shape(runtime):
    for kind, value in [("timeout", None), ("timeout", "untrusted"), ("request", "idle")]:
        err = SimpleNamespace(kind=kind, timeout_kind=value)
        assert runtime.routes._model_timeout_fields(err) == {}


def test_gateway_generate_text_forwards_timeout_kind(runtime):
    def fail(_command, _context):
        err = runtime.si.DeadlineExceeded("stream progress timeout fired")
        err.timeout_kind = "progress"
        raise err

    app = SimpleNamespace(chat=SimpleNamespace(complete=fail))
    with pytest.raises(runtime.legacy.ModelCallError) as raised:
        gateway_generation.gateway_generate_text(lambda: app, "hello")
    assert raised.value.kind == "timeout"
    assert raised.value.timeout_kind == "progress"


@pytest.mark.parametrize(("caller", "expected"), [(None, 600), (450, 450)])
def test_preemption_and_backoff_share_the_original_deadline(wire, caller, expected, monkeypatch):
    rt = wire.rt
    attempts = []

    def transport(url, payload, headers, timeout):
        attempts.append((timeout, headers.get("X-Sonder-Deadline-Ms")))
        if len(attempts) == 1:
            wire.sleep(120)
            raise rt.si.SonderInferencePreempted("preempted", retry_after=2)
        return {"model": "cpu", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    gateway = wire.gateway({TOTAL: "600"}, transport=transport, sleep=wire.sleep, random=lambda: 0)
    context = rt.context(correlation_id="retry", timeout_seconds=caller)
    monkeypatch.setattr(type(context.cancellation), "wait", lambda self, delay: wire.sleep(delay))
    with rt.sink.armed(wire.live), rt.sink.claimed_for_call():
        answer = gateway.generate(rt.si.ModelRequest(prompt="hi", tier="general"), context)
    assert answer.text == "ok" and wire.now == 122
    assert attempts == [
        (expected, "450000" if caller else None),
        (expected - 122, "328000" if caller else None),
    ]


def test_admission_wait_consumes_operation_deadline(wire, monkeypatch):
    @contextlib.contextmanager
    def gate(*args):
        wire.sleep(80)
        yield

    monkeypatch.setattr(wire.rt.si.OpenAICompatibleGateway, "_backend_admission", gate)
    with pytest.raises(wire.rt.si.DeadlineExceeded):
        wire.send(ACTIVE, {TOTAL: "3600"}, deadline=170)
    assert wire.timeout == 90
    assert wire.sent[0].get_header("X-sonder-deadline-ms") == "90000"


def test_worker_caches_follow_stream_policy(wire):
    worker = wire.rt.si.PrivateWorkerSpec("https://example.invalid", "", "FAKE_WORKER")
    gateway = wire.gateway({"FAKE_WORKER": "x" * wire.rt.si.MIN_WORKER_TOKEN_LENGTH})
    a = gateway._worker_gateway(wire.rt.si.config_from_env({TOTAL: "700"}), worker)
    b = gateway._worker_gateway(wire.rt.si.config_from_env({TOTAL: "800"}), worker)
    assert a is not b
    assert (a.settings().stream_total_seconds, b.settings().stream_total_seconds) == (700, 800)


def test_watchdog_interrupts_blocked_read_without_a_next_line(wire, monkeypatch):
    # The model sent one delta followed only by comments. Freeze the reader
    # until the real watchdog expires the attached exchange.
    aborted = threading.Event()
    original = wire.rt.sse._abort_exchange

    def abort(budget):
        original(budget)
        aborted.set()

    read = wire.readline

    def block_at_eof(size):
        line = read(size)
        if not line:
            wire.sleep(150)
            assert aborted.wait(3), "watchdog did not trip"
            raise OSError("read interrupted")
        return line

    monkeypatch.setattr(wire.rt.sse, "_abort_exchange", abort)
    monkeypatch.setattr(wire, "readline", block_at_eof)
    with pytest.raises(wire.rt.si.DeadlineExceeded, match="progress timeout"):
        wire.send([(1, text("a")), (200, PING)], {TOTAL: "1200", IDLE: "240"})
    assert aborted.is_set() and wire.budget.expired and wire.closed
    assert wire.pieces == ["a"] and len(wire.sent) == 1


@pytest.mark.parametrize("committed", [True, False])
def test_chat_route_preserves_504_contract(wire, committed):
    """Inject a bridged timeout inside the route's execution block; no server boot."""
    rt = wire.rt
    handler, serve, deps = MagicMock(), MagicMock(), MagicMock()
    handler._turn_stack = None
    handler._early_stream = None
    handler.wfile = io.BytesIO()
    serve.server.ModelCallError = rt.legacy.ModelCallError
    serve.InvalidInput = rt.si.InvalidInput
    serve._last_user_message.return_value = "hi"
    serve._uses_default_model_route.return_value = False
    serve._dangerous_http_slash.return_value = False
    serve._chat_model_selection_error.return_value = None
    serve._hosted_storage_id.return_value = ""
    serve._history_from_messages.return_value = []
    serve._acquire_http_conversation_state.return_value = (MagicMock(), False)
    serve._task_account_scope.return_value = None
    tools = serve.server._http_chat_tools.return_value
    tools.negotiate_client_exec.return_value = (None, None)
    tools.resolve_client_slash_for_request.return_value = None
    deps.image_generation_mod.is_image_generation_model_name.return_value = False
    for policy in (deps.chat_temperature_mod, deps.chat_top_k_mod, deps.chat_effort_mod):
        policy.session_field.return_value = (False, None)
    deps.thinking_controls_mod.begin_reply_truncation.return_value = (False, None)
    deps.lifecycle_mod.AdmissionRejected = RuntimeError
    deps.load_spanda_http.return_value.resolve_spanda_policy.return_value.active = False
    serve.Handler._send_stream_terminal_error = rt.routes.send_stream_terminal_error

    def begin(model):
        handler._early_stream = SimpleNamespace(stop=lambda: True, lock=threading.Lock())

    def finish(*args, **kwargs):
        return rt.routes.end_early_stream_with_error(handler, serve, *args, **kwargs)

    def fail_turn(*args, **kwargs):
        return wire.send([(1, text("a")), (101, PING)], {TOTAL: "600", IDLE: "90"}, bridged=True)

    handler._begin_early_stream.side_effect = begin
    handler._end_early_stream_with_error.side_effect = finish
    serve.server.activity_tracker.response_span.side_effect = fail_turn
    rt.routes.handle_chat_completions(
        handler, serve, {"model": "cpu", "stream": committed, "messages": []},
        {"authorized": True, "account": None}, model_operation="chat", request_temperature=None,
        facade=None, record_early_chat_metric=pytest.fail, deps=deps,
    )
    assert handler._telemetry_error_kind == "timeout"
    assert handler._record_chat_completion_metric.call_args.args[1] == "model_error"
    if committed:
        handler._send_json_payload.assert_not_called()
        raw = handler.wfile.getvalue()
        assert raw.endswith(b"data: [DONE]\n\n")
        payload = json.loads(raw.splitlines()[0].removeprefix(b"data: "))
        assert payload["error"]["code"] == "MODEL_CALL_504"
    else:
        call = handler._send_json_payload.call_args
        assert call.kwargs["status"] == 504
        payload = call.args[0]
    assert payload["error"]["timeout_kind"] == "idle"


@pytest.mark.parametrize(("streaming", "total", "caller", "expected"), [
    (True, "0", None, 26.641),      # inherited 300 s ceiling
    (True, "3600", None, 300),      # separate stream total, bounded repair
    (True, "320", None, 46.641),    # remaining stream ceiling wins
    (True, "3600", 310, 36.641),    # caller wins
    (False, "3600", None, 26.641),  # ordinary non-streaming ceiling
])
def test_empty_at_length_retry_budget_and_diagnosis(wire, streaming, total, caller, expected):
    """Exercise the observed 273.359s + 26.641s split, including the HTTP error bridge."""
    rt = wire.rt
    calls = []

    def send(url, payload, headers, timeout):
        calls.append((payload, timeout))
        if len(calls) == 1:
            wire.sleep(273.359)
            return {"model": "cpu", "sonder": {"warnings": ["empty_content_at_length"]},
                    "choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
        if timeout < 75:
            wire.sleep(timeout)
            raise TimeoutError("private peer text")
        wire.sleep(75)
        return {"model": "cpu", "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]}

    gateway = wire.gateway({TOTAL: total}, transport=send)
    context = rt.context(correlation_id="repair", source="http", timeout_seconds=caller)
    live = rt.sink.armed(wire.live) if streaming else contextlib.nullcontext()
    with live, rt.bridge.bind_rung("sonder_inference", "general") as rung:
        if expected < 75:
            with pytest.raises(rt.legacy.ModelCallError) as exc:
                rt.legacy.chat_request(gateway, {"messages": [{"role": "user", "content": "hi"}]},
                                       rung, context=context)
            assert rt.routes._model_timeout_fields(exc.value) == {"timeout_kind": "empty_length_retry"}
            assert "non-streaming" in exc.value.detail and "private peer text" not in exc.value.detail
            assert f"{expected:.1f}s" in exc.value.detail
        else:
            with rt.sink.claimed_for_call():
                answer = gateway.generate(rt.si.ModelRequest(prompt="hi", tier="general"), context)
            assert answer.text == "answer" and wire.now > 300
            assert gateway.last_response_meta["empty_length_recovered"]
    assert len(calls) == 2 and calls[0][0]["stream"] is streaming
    assert calls[1][0]["stream"] is False and "stream_options" not in calls[1][0]
    assert calls[1][0]["chat_template_kwargs"]["enable_thinking"] is False
    assert calls[1][1] == pytest.approx(expected)
