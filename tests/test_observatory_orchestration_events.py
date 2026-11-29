"""Orchestration facts the Observatory detectors and topology consume.

Observatory's retry-storm, no-progress, duplicate-worker and compaction
detectors and its agent topology read ``retry.scheduled``, ``guard.no_progress``,
``agent.spawned|completed|failed|cancelled`` and ``context.compaction.*``.
These tests pin the exact shapes the runtime exports and that no prompt text,
path or secret rides along.
"""
from __future__ import annotations

import contextvars
import inspect
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.chat_run_backend import ToolExecutionResult
from sonder_runtime.adapters.observability.event_bridge import (
    EXPORTED_EVENT_CODES,
    EventSinkTelemetryBridge,
)
from sonder_runtime.application.chat.tool_loop import ChatToolTurn, build_tool_turn_manifest
from sonder_runtime.application.observability import runtime_telemetry as rt
from sonder_runtime.application.session import provider_attempts as attempts
from sonder_runtime.platform.logging import Redactor

PROMPT = "PROMPT-TEXT-never-exported"
SECRET_PATH = "C:/Users/someone/secret-project/main.py"


class ListSink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)

    def types(self):
        return [event.event_code for event in self.events]


@pytest.fixture
def telemetry():
    sink = ListSink()
    runtime = rt.RuntimeTelemetry(
        sink, session_id="rts-0123456789ab", version="0.9.0",
        clock=lambda: datetime(2026, 11, 28, tzinfo=timezone.utc),
    )
    attempts.install_provider_attempt_observer(runtime)
    try:
        yield runtime, sink
    finally:
        attempts.clear_provider_attempt_observer(runtime)


def _dump(events) -> str:
    return json.dumps([[e.event_code, dict(e.fields), e.agent_id, e.task_id] for e in events])


# -- bridge: subagent lifecycle ------------------------------------------------

def _bridge():
    sink = ListSink()
    return EventSinkTelemetryBridge(sink, Redactor()), sink


def test_delegation_accepted_also_exports_agent_spawned_with_salted_task_hash():
    bridge, sink = _bridge()
    detail = {"delegation_id": "dlg-1", "child_id": "child-1", "parent_id": "root-1",
              "role": "editor", "work_digest": "ab" * 32}
    bridge.emit("agent.delegation.accepted", summary=PROMPT, detail=detail,
                correlation_id="req-1", operation_id="dlg-1")
    bridge.emit("agent.delegation.accepted", summary=PROMPT,
                detail={**detail, "delegation_id": "dlg-2", "child_id": "child-2"},
                correlation_id="req-1", operation_id="dlg-2")
    assert sink.types() == ["agent.delegation.accepted", "agent.spawned"] * 2
    spawned_a, spawned_b = sink.events[1], sink.events[3]
    assert spawned_a.agent_id == "child-1" and spawned_b.agent_id == "child-2"
    assert spawned_a.correlation_id == "req-1"
    fields = dict(spawned_a.fields)
    assert fields["parent"] == "root-1" and fields["role"] == "editor"
    assert fields["delegation_id"] == "dlg-1"
    # Same work -> same task_hash (duplicate-worker identity), never the raw digest.
    assert fields["task_hash"] == dict(spawned_b.fields)["task_hash"]
    assert fields["task_hash"] != "ab" * 32 and len(fields["task_hash"]) == 32
    # The pass-through accepted event must not carry the raw digest either.
    assert "ab" * 32 not in _dump(sink.events)
    assert PROMPT not in _dump(sink.events)


def test_different_work_gets_a_different_task_hash():
    bridge, sink = _bridge()
    for index, digest in enumerate(("aa" * 32, "bb" * 32)):
        bridge.emit("agent.delegation.accepted", summary="",
                    detail={"delegation_id": "d%d" % index, "child_id": "c%d" % index,
                            "parent_id": "p", "role": "editor", "work_digest": digest})
    hashes = [dict(e.fields)["task_hash"] for e in sink.events if e.event_code == "agent.spawned"]
    assert len(hashes) == 2 and hashes[0] != hashes[1]


@pytest.mark.parametrize("status,error_code,expected,expected_error", [
    ("succeeded", "", "agent.completed", None),
    ("failed", "WORKER_CRASH", "agent.failed", "WORKER_CRASH"),
    ("timed_out", "DEADLINE_EXCEEDED", "agent.failed", "DEADLINE_EXCEEDED"),
    ("cancelled", "CANCELLED", "agent.cancelled", None),
])
def test_delegation_terminal_maps_to_agent_terminal_events(status, error_code, expected, expected_error):
    bridge, sink = _bridge()
    bridge.emit("agent.delegation.terminal", summary=PROMPT,
                detail={"delegation_id": "dlg-1", "child_id": "child-1", "parent_id": "root-1",
                        "status": status, "error_code": error_code, "steps": 4,
                        "error_message": PROMPT, "output": SECRET_PATH},
                correlation_id="req-1")
    assert sink.types() == [expected]
    event = sink.events[0]
    fields = dict(event.fields)
    assert event.agent_id == "child-1"
    assert fields["terminal_status"] == status and fields["steps"] == 4
    assert fields.get("error_code") == expected_error
    text = _dump(sink.events)
    assert PROMPT not in text and SECRET_PATH not in text


def test_hostile_identifiers_and_free_text_are_dropped():
    bridge, sink = _bridge()
    bridge.emit("agent.delegation.accepted", summary="",
                detail={"delegation_id": "d1", "child_id": SECRET_PATH, "parent_id": "p",
                        "role": PROMPT, "work_digest": "cc" * 32})
    # An unsafe child id cannot identify an agent: no agent.spawned at all.
    assert "agent.spawned" not in sink.types()
    bridge.emit("agent.delegation.accepted", summary="",
                detail={"delegation_id": "d2", "child_id": "c2", "parent_id": SECRET_PATH,
                        "role": PROMPT, "work_digest": "not-hex"})
    spawned = [e for e in sink.events if e.event_code == "agent.spawned"]
    assert len(spawned) == 1
    fields = dict(spawned[0].fields)
    assert "parent" not in fields and "role" not in fields and "task_hash" not in fields
    # The pre-existing pass-through event keeps its original shape: the new
    # detail keys (parent, role, digest) never reach it.
    for event in sink.events:
        assert "parent_id" not in event.fields and "role" not in event.fields
        assert "work_digest" not in event.fields
    translated = [e for e in sink.events if e.event_code == "agent.spawned"]
    assert PROMPT not in _dump(translated) and SECRET_PATH not in _dump(translated)


def test_terminal_with_unknown_status_is_not_exported():
    bridge, sink = _bridge()
    bridge.emit("agent.delegation.terminal", summary="",
                detail={"child_id": "c", "status": "weird"})
    assert sink.events == []


def test_internal_codes_stay_internal():
    assert "agent.delegation.terminal" not in EXPORTED_EVENT_CODES
    bridge, sink = _bridge()
    bridge.emit("subagent.spawned", summary="", detail={"subagent_id": "x"})
    assert sink.events == []


# -- turn-scoped facts: retry, no-progress, compaction -------------------------

def test_provider_retry_is_reported_once_by_the_retrying_frame(telemetry):
    runtime, sink = telemetry
    turn = runtime.begin_turn(turn_id="req-retry", surface="http.chat_completions",
                              stream=False, requested_model="sonder")

    def slow():
        raise TimeoutError("slow")

    with runtime.activate(turn):
        last = None
        for attempt in range(1, 4):
            if last is not None:
                attempts.report_provider_retry("ollama", attempt=attempt, error=last)
            send = slow if attempt < 3 else (lambda: {"model": "m", "message": {"content": "x"}})
            try:
                attempts.dispatch_provider("ollama", "/api/chat", {"model": "m"}, send)
                break
            except TimeoutError as error:
                last = error
    order = [(e.event_code, dict(e.fields)["attempt"]) for e in sink.events
             if e.event_code in ("route.selected", "retry.scheduled")]
    assert order == [("route.selected", 1), ("retry.scheduled", 2), ("route.selected", 2),
                     ("retry.scheduled", 3), ("route.selected", 3)]
    retries = [e for e in sink.events if e.event_code == "retry.scheduled"]
    assert retries[0].correlation_id == "req-retry"
    fields = dict(retries[0].fields)
    assert fields == {"scope": "provider", "attempt": 2, "provider": "ollama",
                      "reason_code": "DEADLINE_EXCEEDED"}
    assert list(fields) == ["scope", "attempt", "provider", "reason_code"]


def test_report_turn_event_whitelists_events_and_fields(telemetry):
    runtime, sink = telemetry
    turn = runtime.begin_turn(turn_id="req-x", surface="a2a", stream=False, requested_model="s")
    with runtime.activate(turn):
        attempts.report_turn_event("guard.no_progress",
                                   {"tool": "file_read", "repeats": 3,
                                    "args_hash": "not a digest " + PROMPT, "args": PROMPT,
                                    "path": SECRET_PATH})
        attempts.report_turn_event("not.a.vocabulary.event", {"x": 1})
    assert sink.types() == ["request.started", "guard.no_progress"]
    fields = dict(sink.events[1].fields)
    assert fields == {"tool": "file_read", "repeats": 3}
    assert PROMPT not in _dump(sink.events) and SECRET_PATH not in _dump(sink.events)


def test_report_turn_event_outside_a_turn_is_a_noop(telemetry):
    _, sink = telemetry
    attempts.report_turn_event("retry.scheduled", {"attempt": 2})
    assert sink.events == []


# -- tool loop wiring ------------------------------------------------------------

class _Allow:
    def decide(self, tool_name, **kwargs):
        return SimpleNamespace(allowed=True, call_id="c", risk="safe", mode="auto",
                               source="allow", reason="")


class _Backend:
    def __init__(self, output="ok"):
        self.output = output

    def backend_for(self, _name):
        return "workspace"

    def execute(self, name, args):
        return ToolExecutionResult(ok=True, output=self.output, backend="workspace",
                                   duration_ms=1, exit_code=0, stdout_preview="",
                                   stderr_preview="", reason="")


def _turn(backend=None):
    manifest = build_tool_turn_manifest(admitted_tools=("file_read",), user_run_command=False, mode="auto")
    return ChatToolTurn(manifest=manifest, tools_payload=[], backend=backend or _Backend(),
                        permission_policy=_Allow())


def _call(path):
    return {"message": {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": "file_read", "arguments": json.dumps({"path": path})}}]}}


def test_tool_loop_exports_no_progress_for_identical_repeated_calls(telemetry):
    runtime, sink = telemetry
    replies = [_call(SECRET_PATH)] * 4 + [{"message": {"role": "assistant", "content": "done"}}]

    def step(_messages, _tools):
        return replies.pop(0)

    turn = runtime.begin_turn(turn_id="req-loop", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn().run(step, system="sys", prompt=PROMPT)
    guards = [e for e in sink.events if e.event_code == "guard.no_progress"]
    assert len(guards) == 1
    fields = dict(guards[0].fields)
    assert fields["tool"] == "file_read" and fields["repeats"] == 3
    assert len(fields["args_hash"]) == 32
    assert SECRET_PATH not in _dump(sink.events) and PROMPT not in _dump(sink.events)


def test_tool_loop_exports_transient_model_retry(telemetry):
    runtime, sink = telemetry
    calls = {"n": 0}

    def step(_messages, _tools):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("slow " + PROMPT)
        return {"message": {"role": "assistant", "content": "done"}}

    turn = runtime.begin_turn(turn_id="req-tr", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn().run(step, system="sys", prompt="hi")
    retries = [e for e in sink.events if e.event_code == "retry.scheduled"]
    assert len(retries) == 1
    fields = dict(retries[0].fields)
    assert fields["scope"] == "model_call" and fields["attempt"] == 2
    assert fields["reason_code"] == "transient"
    assert PROMPT not in _dump(sink.events)


def test_tool_loop_exports_context_compaction_pair(telemetry):
    runtime, sink = telemetry
    calls = {"n": 0}

    def step(_messages, _tools):
        calls["n"] += 1
        if calls["n"] == 1:
            return _call("a.py")
        if calls["n"] == 2:
            raise RuntimeError("context length exceeded")
        return {"message": {"role": "assistant", "content": "done"}}

    turn = runtime.begin_turn(turn_id="req-cc", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn(_Backend("x" * 6000)).run(step, system="sys", prompt="hi")
    compaction = [e for e in sink.events if e.event_code.startswith("context.compaction.")]
    assert [e.event_code for e in compaction] == [
        "context.compaction.started", "context.compaction.completed"]
    started, completed = (dict(e.fields) for e in compaction)
    assert started["compaction_id"] == completed["compaction_id"]
    assert completed["chars_saved"] > 0 and completed["reason_code"] == "context_overflow"
    assert "tokens_before" not in completed


# -- review fixes: exported tool names and single-owner retries -------------------

def _dispatch(fail=None):
    def send():
        if fail is not None:
            raise fail
        return {"model": "m", "message": {"role": "assistant", "content": "done"}}
    return attempts.dispatch_provider("ollama", "/api/chat", {"model": "m"}, send)


def test_no_progress_never_exports_an_unadmitted_model_written_tool_name(telemetry):
    runtime, sink = telemetry
    hostile = "C:/Users/someone/secret-project/main.py"
    bad = {"message": {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": hostile, "arguments": "{}"}}]}}
    replies = [bad] * 4 + [{"message": {"role": "assistant", "content": "done"}}]
    turn = runtime.begin_turn(turn_id="req-bad", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn().run(lambda _m, _t: replies.pop(0), system="sys", prompt="hi")
    guards = [e for e in sink.events if e.event_code == "guard.no_progress"]
    assert len(guards) == 1 and dict(guards[0].fields)["tool"] == "unknown"
    assert "secret-project" not in _dump(sink.events)


def test_tool_loop_retry_through_dispatch_provider_is_one_retry_event(telemetry):
    runtime, sink = telemetry
    calls = {"n": 0}

    def step(_messages, _tools):
        calls["n"] += 1
        return _dispatch(TimeoutError("slow") if calls["n"] == 1 else None)

    turn = runtime.begin_turn(turn_id="req-one", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn().run(step, system="sys", prompt="hi")
    retries = [dict(e.fields) for e in sink.events if e.event_code == "retry.scheduled"]
    assert len(retries) == 1 and retries[0]["scope"] == "model_call"


def test_compaction_resend_through_dispatch_provider_is_not_a_retry(telemetry):
    runtime, sink = telemetry
    calls = {"n": 0}

    def step(_messages, _tools):
        calls["n"] += 1
        if calls["n"] == 1:
            return _call("a.py")
        return _dispatch(RuntimeError("context length exceeded") if calls["n"] == 2 else None)

    turn = runtime.begin_turn(turn_id="req-cmp", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        _turn(_Backend("x" * 6000)).run(step, system="sys", prompt="hi")
    assert "retry.scheduled" not in sink.types()
    assert "context.compaction.completed" in sink.types()


def test_concurrent_sends_sharing_a_turn_are_not_retries(telemetry):
    import contextvars
    import threading

    runtime, sink = telemetry
    turn = runtime.begin_turn(turn_id="req-par", surface="http.chat_completions",
                              stream=False, requested_model="sonder")

    def failing():
        with pytest.raises(TimeoutError):
            _dispatch(TimeoutError("slow"))

    def succeeding():
        _dispatch()

    with runtime.activate(turn):
        for work in (failing, succeeding):
            context = contextvars.copy_context()
            worker = threading.Thread(target=context.run, args=(work,))
            worker.start()
            worker.join()
    assert "retry.scheduled" not in sink.types()


# -- retries are reported only by the frame that re-sends -------------------------

def _retries(sink):
    return [dict(e.fields) for e in sink.events if e.event_code == "retry.scheduled"]


def _swallow(fail):
    try:
        _dispatch(fail)
    except TimeoutError:
        pass


def _begin(runtime, turn_id):
    return runtime.begin_turn(turn_id=turn_id, surface="http.chat_completions",
                              stream=False, requested_model="sonder")


def test_children_run_one_after_another_on_one_thread_are_not_retries(telemetry):
    runtime, sink = telemetry
    idents = []

    def work(fail):
        idents.append(threading.get_ident())
        _swallow(fail)

    with runtime.activate(_begin(runtime, "req-seq")):
        for fail in (TimeoutError("x"), None):
            contextvars.copy_context().run(work, fail)
    # Same thread id, two different logical requests: the condition the
    # send-history inference mistook for a retry really held here.
    assert len(idents) == 2 and len(set(idents)) == 1
    assert sink.types().count("route.selected") == 2
    assert _retries(sink) == []


def test_single_worker_pool_siblings_are_not_retries(telemetry):
    runtime, sink = telemetry
    idents = []

    def work(fail):
        idents.append(threading.get_ident())
        _swallow(fail)

    with runtime.activate(_begin(runtime, "req-pool")):
        with ThreadPoolExecutor(max_workers=1) as pool:
            for fail in (TimeoutError("x"), None):
                pool.submit(contextvars.copy_context().run, work, fail).result()
    assert len(idents) == 2 and idents[0] == idents[1]
    assert sink.types().count("route.selected") == 2
    assert _retries(sink) == []


def test_failed_then_ok_sends_without_a_retry_site_are_not_a_retry(telemetry):
    runtime, sink = telemetry
    with runtime.activate(_begin(runtime, "req-raw")):
        _swallow(TimeoutError("x"))
        _dispatch()
    assert sink.types().count("route.selected") == 2
    assert _retries(sink) == []


def test_interleaved_siblings_do_not_hide_a_real_retry(telemetry):
    runtime, sink = telemetry
    a_failed, b_sent = threading.Event(), threading.Event()
    waited = []

    def child_a():
        _swallow(TimeoutError("x"))
        a_failed.set()
        waited.append(b_sent.wait(10))
        attempts.report_provider_retry("ollama", attempt=2, reason_code="DEADLINE_EXCEEDED")
        _dispatch()

    def child_b():
        waited.append(a_failed.wait(10))
        _dispatch()
        b_sent.set()

    with runtime.activate(_begin(runtime, "req-inter")):
        workers = [threading.Thread(target=contextvars.copy_context().run, args=(work,))
                   for work in (child_a, child_b)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(30)
    assert waited == [True, True]
    assert sink.types().count("route.selected") == 3
    assert _retries(sink) == [{"scope": "provider", "attempt": 2, "provider": "ollama",
                               "reason_code": "DEADLINE_EXCEEDED"}]


def test_cancelled_model_call_retry_emits_nothing_and_leaks_nothing(telemetry):
    runtime, sink = telemetry
    calls = {"n": 0}

    def step(_messages, _tools):
        calls["n"] += 1
        return _dispatch(TimeoutError("slow"))

    loop = _turn()
    loop._sleep_interruptible = lambda seconds, *, started=None: False
    with runtime.activate(_begin(runtime, "req-cancel")):
        with pytest.raises(TimeoutError):
            loop.run(step, system="sys", prompt="hi")
        # A later unrelated send in the same turn inherits nothing.
        _dispatch()
    assert calls["n"] == 1
    assert _retries(sink) == []


class _ScriptedBackend(_Backend):
    def __init__(self, results):
        super().__init__()
        self.results = list(results)
        self.executions = 0

    def execute(self, name, args):
        self.executions += 1
        ok, output = self.results.pop(0)
        return ToolExecutionResult(ok=ok, output=output, backend="workspace",
                                   duration_ms=1, exit_code=0, stdout_preview="",
                                   stderr_preview="", reason="")


@pytest.mark.parametrize("cancel_backoff", [False, True])
def test_tool_retry_reported_only_when_re_executed(telemetry, cancel_backoff):
    runtime, sink = telemetry
    backend = _ScriptedBackend([(False, "database is locked"), (True, "ok")])
    replies = [_call("a.py"), {"message": {"role": "assistant", "content": "done"}}]
    loop = _turn(backend)
    if cancel_backoff:
        loop._sleep_interruptible = lambda seconds, *, started=None: False
    with runtime.activate(_begin(runtime, "req-tool")):
        loop.run(lambda _m, _t: replies.pop(0), system="sys", prompt="hi")
    if cancel_backoff:
        assert backend.executions == 1
        assert _retries(sink) == []
    else:
        assert backend.executions == 2
        assert _retries(sink) == [{"scope": "tool", "attempt": 2,
                                   "reason_code": "transient_tool_error", "tool": "file_read"}]


def test_pool_failover_resend_is_one_provider_retry(telemetry):
    runtime, sink = telemetry
    sends = {"n": 0}

    def send():
        sends["n"] += 1
        if sends["n"] == 1:
            raise TimeoutError("worker timed out")
        return {"model": "m", "message": {"role": "assistant", "content": "done"}}

    def resend(failed):
        return attempts.dispatch_resendable(attempts.dispatch_provider, failed, "sonder-inference",
                                            "/v1/chat/completions", {"model": "m"}, send)

    with runtime.activate(_begin(runtime, "req-failover")):
        failed = []
        with pytest.raises(TimeoutError):
            resend(failed)
        assert failed == ["DEADLINE_EXCEEDED"]
        resend(failed)
    assert _retries(sink) == [{"scope": "provider", "attempt": 2, "provider": "sonder_inference",
                               "reason_code": "DEADLINE_EXCEEDED"}]

    # A fresh per-request list: the first send of another request is no retry.
    before = len(sink.events)
    with runtime.activate(_begin(runtime, "req-fresh")):
        resend([])
    fresh = sink.events[before:]
    assert "route.selected" in [e.event_code for e in fresh]
    assert "retry.scheduled" not in [e.event_code for e in fresh]


def test_retry_reason_code_maps_classified_http_status():
    from sonder_runtime.adapters.model_transport import ModelCallError

    assert attempts._retry_reason_code(ModelCallError("http", "x", status=429)) == "CAPACITY_EXCEEDED"
    assert attempts._retry_reason_code(ModelCallError("http", "x", status=503)) == "DEPENDENCY_UNAVAILABLE"
    assert attempts._retry_reason_code(ModelCallError("http", "x", status=504)) == "DEADLINE_EXCEEDED"
    assert attempts._retry_reason_code(ModelCallError("http", "x", status=400)) == "INVALID_INPUT"
    assert attempts._retry_reason_code(ModelCallError("timeout", "x")) == "DEADLINE_EXCEEDED"
    assert attempts._retry_reason_code(TimeoutError()) == "DEADLINE_EXCEEDED"


def test_retry_detection_keeps_no_send_history():
    assert "get_ident" not in inspect.getsource(rt)
    assert not hasattr(rt.TelemetryTurn, "resend_announced")
    assert not hasattr(rt, "RESEND_NOT_A_RETRY")


# -- server: the _post_model local retry loop --------------------------------------

def _post_model_once_failing(monkeypatch, *, cancel_after_failure=False):
    import urllib.error

    import server
    from sonder_runtime.adapters import model_request_admission

    monkeypatch.setattr(server, "_HOST_MODEL_REQUEST_ADMISSION",
                        model_request_admission.HostModelRequestAdmission.from_environ({}))
    monkeypatch.setattr(server, "_require_ollama_endpoint", lambda **_: None)
    monkeypatch.setenv("SONDER_LOCAL_RETRIES", "1")
    monkeypatch.setenv("SONDER_LOCAL_RETRY_DELAY_MS", "0")
    calls = []

    def provider(_path, _payload, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError(TimeoutError("slow"))
        return {"message": {"content": "ok"}, "done": True}

    monkeypatch.setattr(server, "_post", provider)
    cancel_check = (lambda: bool(calls)) if cancel_after_failure else None
    return server, calls, cancel_check


def test_server_local_model_retry_is_one_provider_retry(telemetry, monkeypatch):
    runtime, sink = telemetry
    server, calls, cancel_check = _post_model_once_failing(monkeypatch)
    with runtime.activate(_begin(runtime, "req-server")):
        _result, attempt = server._post_model("/api/chat", {}, model="sonder:latest", timeout=5,
                                              cancel_check=cancel_check)
    assert attempt == 2 and len(calls) == 2
    assert _retries(sink) == [{"scope": "provider", "attempt": 2, "provider": "sonder_inference",
                               "reason_code": "DEADLINE_EXCEEDED"}]


def test_server_local_model_retry_cancelled_before_resend_emits_nothing(telemetry, monkeypatch):
    from sonder_runtime.adapters.model_transport import ModelCallError

    runtime, sink = telemetry
    server, calls, cancel_check = _post_model_once_failing(monkeypatch, cancel_after_failure=True)
    with runtime.activate(_begin(runtime, "req-server-cancel")):
        with pytest.raises(ModelCallError) as caught:
            server._post_model("/api/chat", {}, model="sonder:latest", timeout=5,
                               cancel_check=cancel_check)
    assert caught.value.kind == "cancelled"
    assert len(calls) == 1
    assert _retries(sink) == []


def test_server_local_model_retry_reports_its_backoff(telemetry, monkeypatch):
    runtime, sink = telemetry
    server, calls, cancel_check = _post_model_once_failing(monkeypatch)
    monkeypatch.setenv("SONDER_LOCAL_RETRY_DELAY_MS", "20")
    with runtime.activate(_begin(runtime, "req-server-delay")):
        _result, attempt = server._post_model("/api/chat", {}, model="sonder:latest", timeout=5,
                                              cancel_check=cancel_check)
    assert attempt == 2 and len(calls) == 2
    assert _retries(sink) == [{"scope": "provider", "attempt": 2, "provider": "sonder_inference",
                               "reason_code": "DEADLINE_EXCEEDED", "delay_ms": 20.0}]


# -- server: _post's worker-pool failover ------------------------------------------

def _two_worker_pool_post(monkeypatch):
    import contextlib
    import io
    import urllib.error

    import server
    from sonder_runtime.adapters.inference.ollama_pool import OllamaWorkerPool

    primary, peer = "http://127.0.0.1:11437", "http://127.0.0.2:11434"
    pool = OllamaWorkerPool(primary, (peer,), admission_timeout_seconds=1,
                            capability_prober=lambda origin: {"models": ["qwen3.6:35b"]})
    pool.refresh_capabilities()
    opened = []

    @contextlib.contextmanager
    def open_url(request, *, timeout, allow_remote=None):
        opened.append(request.full_url)
        if len(opened) == 1:
            # Refused before any response: provably never executed there.
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        yield io.BytesIO(b'{"done": true}')

    monkeypatch.setattr(pool, "open_url", open_url)
    monkeypatch.setattr(server, "OLLAMA_POOL", pool)
    monkeypatch.setattr(server, "BASE", primary)
    monkeypatch.setattr(server, "_record_residency_dispatch", lambda *_a, **_k: None)
    return server, opened


def test_server_pool_failover_resend_is_one_provider_retry(telemetry, monkeypatch):
    runtime, sink = telemetry
    server, opened = _two_worker_pool_post(monkeypatch)
    with runtime.activate(_begin(runtime, "req-pool-failover")):
        result = server._post("/v1/completions", {"model": "qwen3.6:35b", "prompt": "hi"},
                              timeout=10, idempotent=True)
    assert result == {"done": True}
    assert len(opened) == 2 and opened[0] != opened[1]
    observed = [(e.event_code, dict(e.fields)) for e in sink.events
                if e.event_code in ("route.selected", "retry.scheduled")]
    assert [(code, fields["attempt"]) for code, fields in observed] == [
        ("route.selected", 1), ("retry.scheduled", 2), ("route.selected", 2)]
    assert observed[0][1]["status"] == "error" and observed[2][1]["status"] == "ok"
    assert observed[1][1] == {"scope": "provider", "attempt": 2, "provider": "sonder_inference",
                              "reason_code": "DEPENDENCY_UNAVAILABLE"}


def test_server_pool_without_failover_reports_no_retry(telemetry, monkeypatch):
    import urllib.error

    runtime, sink = telemetry
    server, opened = _two_worker_pool_post(monkeypatch)
    with runtime.activate(_begin(runtime, "req-pool-once")):
        with pytest.raises(urllib.error.URLError):
            server._post("/v1/completions", {"model": "qwen3.6:35b", "prompt": "hi"},
                         timeout=10, idempotent=False)
    assert len(opened) == 1
    assert sink.types().count("route.selected") == 1
    assert _retries(sink) == []
