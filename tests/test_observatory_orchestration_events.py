"""Orchestration facts the Observatory detectors and topology consume.

Observatory's retry-storm, no-progress, duplicate-worker and compaction
detectors and its agent topology read ``retry.scheduled``, ``guard.no_progress``,
``agent.spawned|completed|failed|cancelled`` and ``context.compaction.*``.
These tests pin the exact shapes the runtime exports and that no prompt text,
path or secret rides along.
"""
from __future__ import annotations

import json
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

def test_retry_scheduled_emitted_when_a_failed_attempt_is_followed_by_another(telemetry):
    runtime, sink = telemetry
    turn = runtime.begin_turn(turn_id="req-retry", surface="http.chat_completions",
                              stream=False, requested_model="sonder")
    with runtime.activate(turn):
        with pytest.raises(TimeoutError):
            attempts.dispatch_provider("ollama", "/api/chat", {"model": "m"},
                                       lambda: (_ for _ in ()).throw(TimeoutError("slow")))
        attempts.dispatch_provider("ollama", "/api/chat", {"model": "m"},
                                   lambda: {"model": "m", "message": {"content": "x"}})
    retries = [e for e in sink.events if e.event_code == "retry.scheduled"]
    assert len(retries) == 1
    assert retries[0].correlation_id == "req-retry"
    fields = dict(retries[0].fields)
    assert fields["attempt"] == 2 and fields["provider"] == "ollama"
    assert fields["reason_code"] == "DEADLINE_EXCEEDED"
    assert fields["scope"] == "provider"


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
