"""run_native_mcp wires the notification router: subscribe works end to end."""
from __future__ import annotations

import io
import json
import threading

from sonder_runtime.bootstrap.native_mcp import run_native_mcp
from sonder_runtime.domain import events


class _Executor:
    def execute(self, call, context):
        from sonder_runtime.application.ports.tool_executor import ToolResult
        return ToolResult(ok=True, output=call.tool + ":ok", evidence={})


def _app():
    class _State:
        workspace_roots = ()

    class _Config:
        state = _State()

    return type("App", (), {
        "config": _Config(),
        "tool_executor": _Executor(),
        "close_providers": lambda self, *, timeout: None,
    })()


_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersions": ["2.0"], "capabilities": {"tools": {}, "notifications": {}},
}}


def _sub(event: str, request_id: int = 2) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "sonder/subscribe",
            "params": {"event": event}}


class _Input(io.StringIO):
    """Runs ``on_eof`` once when the client stream is exhausted (mid-serve)."""

    def __init__(self, requests, on_eof):
        super().__init__("\n".join(json.dumps(r) for r in requests) + "\n")
        self._on_eof, self._fired = on_eof, False

    def readline(self, *args):
        line = super().readline(*args)
        if line == "" and not self._fired:
            self._fired = True
            self._on_eof()
        return line


def _rows(output: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_subscribe_succeeds_and_receives_domain_event():
    events.reset()
    output = io.StringIO()
    run_native_mcp(_app(), input_stream=_Input(
        [_INIT, _sub("fleet.agent.done")],
        lambda: events.emit("fleet.agent.done", "fleet", "a1", {"ok": True}),
    ), output_stream=output)
    rows = _rows(output)
    assert rows[1]["result"] == {"subscribed": "fleet.agent.done"}
    note = rows[2]
    assert note["method"] == "notifications/event"
    assert note["params"]["event"] == "fleet.agent.done"
    assert note["params"]["payload"]["source_id"] == "a1"
    assert note["params"]["payload"]["data"] == {"ok": True}


def test_unsubscribed_client_sees_no_notifications_and_bridge_detached():
    events.reset()
    output = io.StringIO()
    run_native_mcp(_app(), input_stream=_Input(
        [_INIT, _sub("other.kind")],
        lambda: events.emit("fleet.agent.done", "fleet", "a1"),
    ), output_stream=output)
    rows = _rows(output)
    assert [r.get("id") for r in rows] == [1, 2]
    assert events.get_bus().handler_count("*") == 0


def test_concurrent_events_never_corrupt_framing():
    events.reset()
    output = io.StringIO()
    per_thread, threads_n = 50, 4

    def burst():
        def work():
            for i in range(per_thread):
                events.emit("burst", "t", str(i), {"pad": "x" * 200})
        workers = [threading.Thread(target=work) for _ in range(threads_n)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    run_native_mcp(_app(), input_stream=_Input([_INIT, _sub("burst")], burst),
                   output_stream=output)
    lines = output.getvalue().splitlines()
    rows = [json.loads(line) for line in lines]  # any interleaving fails here
    notes = [r for r in rows if r.get("method") == "notifications/event"]
    assert len(notes) == per_thread * threads_n
