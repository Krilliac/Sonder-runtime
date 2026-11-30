"""Native MCP ``sonder/subscribe``: allowlisted, scoped, content-free lane events."""
from __future__ import annotations

import io
import json
import threading

import pytest

from sonder_runtime.adapters.persistence.agent_lanes import SQLiteAgentLaneStore
from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
from sonder_runtime.application.agents.interactive_lanes import AgentLaneService
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelResponse
from sonder_runtime.application.protocol.mcp_compatibility import (
    SUPPORTED_MCP_PROTOCOL_VERSIONS,
    McpCompatibility,
    SubscriptionNotificationRouter,
)
from sonder_runtime.bootstrap.native_mcp import run_native_mcp
from sonder_runtime.domain import events
from sonder_runtime.interfaces.mcp.transport import StdioMcpTransport

TASK_TEXT = "SECRET-TASK-TEXT-do-not-export"
RESULT_TEXT = "SECRET-RESULT-TEXT-do-not-export"
LANE_KINDS = {
    "agent.lane.created", "agent.lane.running", "agent.lane.completed",
    "agent.lane.failed", "agent.lane.stopped",
}


class _Model:
    def generate(self, request, context):
        return ModelResponse(RESULT_TEXT, "fake", request.tier, tokens_out=4)


class _Executor:
    def execute(self, call, context):
        from sonder_runtime.application.ports.tool_executor import ToolResult
        return ToolResult(ok=True, output=call.tool + ":ok", evidence={})


class _Env:
    def __init__(self, tmp_path):
        sessions = SQLiteSessionRepository(tmp_path / "sessions.db")
        self.store = SQLiteAgentLaneStore(tmp_path / "fleet.db", sessions)
        self.service = AgentLaneService(self.store, sessions, _Model(), auto_start=False)
        self.context = local_owner_context(correlation_id="t", workspace_roots=(tmp_path,))
        (tmp_path / "child").mkdir()
        self.root = tmp_path / "child"
        service = self.service

        class _State:
            workspace_roots = ()

        class _Config:
            state = _State()

        self.app = type("App", (), {
            "config": _Config(),
            "tool_executor": _Executor(),
            "agent_lanes": lambda self_: service,
            "close_providers": lambda self_, *, timeout: None,
        })()

    def parent(self) -> dict:
        return self.service.open_model_parent(self.context)

    def spawn(self, parent_session_id: str, command_id: str) -> str:
        workspace = self.root / command_id
        workspace.mkdir()
        receipt = self.service.spawn(
            command_id=command_id, parent_session_id=parent_session_id,
            task=TASK_TEXT, workspace_root=str(workspace), context=self.context,
        )
        return receipt["lane"]["id"]


@pytest.fixture
def env(tmp_path):
    return _Env(tmp_path)


@pytest.fixture
def preserved_domain_bus():
    """Snapshot and restore the process-global bus instead of wiping it."""
    bus = events.get_bus()
    with bus._lock:
        handlers = {k: list(v) for k, v in bus._handlers.items()}
        history = list(bus._history)
    yield bus
    with bus._lock:
        bus._handlers.clear()
        bus._handlers.update(handlers)
        bus._history[:] = history


def _init(capabilities=None) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersions": ["2.0"],
        "capabilities": {"tools": {}, "notifications": {}} if capabilities is None else capabilities,
    }}


def _sub(event: str, parent: dict | None = None, request_id: int = 2) -> dict:
    params: dict = {"event": event}
    if parent is not None:
        params.update(parent_session_id=parent["parent_session_id"],
                      parent_token=parent["parent_token"])
    return {"jsonrpc": "2.0", "id": request_id, "method": "sonder/subscribe", "params": params}


class _Input(io.StringIO):
    """Runs ``on_eof`` once when the client stream is exhausted (mid-serve)."""

    def __init__(self, requests, on_eof=lambda: None):
        super().__init__("\n".join(json.dumps(r) for r in requests) + "\n")
        self._on_eof, self._fired = on_eof, False

    def readline(self, *args):
        line = super().readline(*args)
        if line == "" and not self._fired:
            self._fired = True
            self._on_eof()
        return line


def _serve(app, requests, on_eof=lambda: None) -> tuple[list[dict], str]:
    output = io.StringIO()
    run_native_mcp(app, input_stream=_Input(requests, on_eof), output_stream=output)
    text = output.getvalue()
    return [json.loads(line) for line in text.splitlines()], text


def _notes(rows):
    return [r for r in rows if r.get("method") == "notifications/event"]


def test_initialize_advertises_exportable_kinds(env):
    rows, _ = _serve(env.app, [_init()])
    advertised = rows[0]["result"]["capabilities"]["notifications"]
    assert set(advertised["events"]) == LANE_KINDS


def test_subscribe_refused_for_kinds_outside_allowlist(env):
    parent = env.parent()
    rows, _ = _serve(env.app, [
        _init(), _sub("fleet.agent.done", parent, 2), _sub("*", parent, 3),
        _sub("agent.lane.nonsense", parent, 4),
    ])
    assert all("error" in rows[i] for i in (1, 2, 3)), rows


def test_subscribe_refused_when_notifications_not_negotiated(env):
    parent = env.parent()
    rows, _ = _serve(env.app, [
        _init({"tools": {}}), _sub("agent.lane.completed", parent),
    ])
    assert "error" in rows[1], rows
    assert "not negotiated" in rows[1]["error"]["message"]


def test_subscribe_refused_without_valid_parent_capability(env):
    parent = env.parent()
    bad = {"parent_session_id": parent["parent_session_id"], "parent_token": "x" * 40}
    rows, _ = _serve(env.app, [
        _init(), _sub("agent.lane.completed", None, 2),
        _sub("agent.lane.completed", bad, 3),
    ])
    assert "error" in rows[1] and "error" in rows[2], rows


def test_real_lane_events_are_scoped_to_the_parent_and_content_free(env):
    mine, other = env.parent(), env.parent()
    seen = {}

    def lifecycle():
        seen["mine"] = env.spawn(mine["parent_session_id"], "c-mine")
        seen["other"] = env.spawn(other["parent_session_id"], "c-other")
        env.service.run_pending(seen["mine"], env.context)
        env.service.run_pending(seen["other"], env.context)

    rows, text = _serve(env.app, [
        _init(), _sub("agent.lane.created", mine, 2), _sub("agent.lane.completed", mine, 3),
    ], lifecycle)
    assert rows[1]["result"] == {"subscribed": "agent.lane.created"}
    notes = _notes(rows)
    kinds = [(n["params"]["event"], n["params"]["payload"]["lane_id"]) for n in notes]
    assert ("agent.lane.created", seen["mine"]) in kinds
    assert ("agent.lane.completed", seen["mine"]) in kinds
    assert not [k for k in kinds if k[1] == seen["other"]]
    for note in notes:
        assert set(note["params"]["payload"]) <= {"lane_id"}
    for secret in (TASK_TEXT, RESULT_TEXT, mine["parent_token"], other["parent_token"],
                   mine["parent_session_id"], other["parent_session_id"]):
        assert secret not in text


def test_unsubscribed_client_sees_nothing_from_lane_activity(env):
    mine = env.parent()

    def lifecycle():
        lane = env.spawn(mine["parent_session_id"], "c1")
        env.service.run_pending(lane, env.context)

    rows, _ = _serve(env.app, [_init()], lifecycle)
    assert [r.get("id") for r in rows] == [1]


def test_non_allowlisted_domain_bus_events_never_reach_the_stream(env, preserved_domain_bus):
    parent = env.parent()
    rows, text = _serve(env.app, [_init(), _sub("fleet.agent.done", parent)], lambda: events.emit(
        "fleet.agent.done", "fleet", "a1", {"result": "FREE-TEXT-RESULT", "error": "FREE-TEXT-ERR"},
    ))
    assert not _notes(rows)
    assert "FREE-TEXT" not in text


def test_projection_strips_free_text_fields():
    from sonder_runtime.bootstrap.mcp_lane_notifications import project_lane_fact

    payload = project_lane_fact({
        "lane_id": "lane-1", "sequence": 7, "parent_session_id": "p",
        "task": TASK_TEXT, "result": RESULT_TEXT, "error": "boom", "summary": "s",
    })
    assert payload == {"lane_id": "lane-1"}


def test_stalled_client_cannot_block_the_emitting_thread():
    router = SubscriptionNotificationRouter()
    release = threading.Event()

    class _Stalled(io.StringIO):
        def write(self, text):
            release.wait(20)
            return super().write(text)

    transport = StdioMcpTransport(
        io.StringIO(), _Stalled(),
        compatibility=McpCompatibility(
            server_version="2.0", supported_versions=SUPPORTED_MCP_PROTOCOL_VERSIONS,
            capabilities=("tools", "notifications"),
        ),
        tool_handler=lambda name, arguments: {}, notifications=router,
    )
    transport._dispatch(_init())
    transport._dispatch(_sub("job.updated"))

    def emit_many():
        for i in range(2000):
            router.publish("job.updated", {"n": i})

    emitter = threading.Thread(target=emit_many, daemon=True)
    emitter.start()
    emitter.join(10)
    stalled_emitter = emitter.is_alive()
    release.set()
    transport.close()
    assert not stalled_emitter, "emitter thread blocked on a stalled client"
    assert transport.dropped_notifications > 0


def test_router_mutations_and_publish_use_the_subscription_lock():
    router = SubscriptionNotificationRouter()
    acquired = []

    class _Probe:
        def __init__(self):
            self._inner = threading.Lock()

        def __enter__(self):
            acquired.append(1)
            self._inner.acquire()

        def __exit__(self, *exc):
            self._inner.release()

    router._lock = _Probe()
    router.subscribe("c", "e", lambda event, payload: None)
    router.publish("e", {})
    router.subscriber_count("e")
    router.unsubscribe("c", "e")
    assert len(acquired) >= 4


def test_publish_runs_callbacks_outside_the_lock():
    router = SubscriptionNotificationRouter()
    delivered = []

    def callback(event, payload):
        router.unsubscribe("c")  # would deadlock if publish held the lock
        delivered.append(event)

    router.subscribe("c", "e", callback)
    worker = threading.Thread(target=router.publish, args=("e", {}), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive() and delivered == ["e"]
    assert router.subscriber_count() == 0


def test_lane_listener_skips_payload_work_without_subscribers():
    from sonder_runtime.bootstrap.mcp_lane_notifications import publish_lane_fact

    class _Exploding:
        event_type = "lane.completed"

        @property
        def lane_id(self):
            raise AssertionError("payload built with no subscribers")

    class _Router:
        published = 0

        def subscriber_count(self, event=None):
            return 0

        def publish(self, event, payload):
            self.published += 1

    router = _Router()
    publish_lane_fact(router, _Exploding())
    assert router.published == 0


def test_revoked_parent_grant_cuts_off_mid_subscription_events(env, monkeypatch):
    mine = env.parent()
    seen = {}
    revoke_on_next = False

    def generate(self_, request, context):
        if revoke_on_next:
            env.service.revoke_model_parent(
                mine["parent_session_id"], mine["parent_token"], env.context,
            )
        return ModelResponse(RESULT_TEXT, "fake", request.tier, tokens_out=4)

    monkeypatch.setattr(_Model, "generate", generate)

    def lifecycle():
        nonlocal revoke_on_next
        seen["before"] = env.spawn(mine["parent_session_id"], "c-before")
        env.service.run_pending(seen["before"], env.context)
        seen["mid"] = env.spawn(mine["parent_session_id"], "c-mid-revoke")
        revoke_on_next = True
        env.service.run_pending(seen["mid"], env.context)

    rows, _ = _serve(env.app, [
        _init(),
        _sub("agent.lane.running", mine, 2),
        _sub("agent.lane.completed", mine, 3),
        _sub("agent.lane.failed", mine, 4),
    ], lifecycle)
    delivered = [(n["params"]["event"], n["params"]["payload"]["lane_id"]) for n in _notes(rows)]
    assert ("agent.lane.completed", seen["before"]) in delivered
    assert ("agent.lane.running", seen["mid"]) in delivered
    assert not [
        item for item in delivered
        if item[1] == seen["mid"] and item[0] in ("agent.lane.completed", "agent.lane.failed")
    ]


def test_rotated_parent_grant_cuts_off_old_token_subscription(env):
    mine = env.parent()
    seen = {}

    def lifecycle():
        seen["before"] = env.spawn(mine["parent_session_id"], "c-rot-1")
        env.service.run_pending(seen["before"], env.context)
        env.service.rotate_model_parent(
            mine["parent_session_id"], mine["parent_token"], env.context,
        )
        seen["after"] = env.spawn(mine["parent_session_id"], "c-rot-2")
        env.service.run_pending(seen["after"], env.context)

    rows, _ = _serve(env.app, [
        _init(),
        _sub("agent.lane.created", mine, 2),
        _sub("agent.lane.completed", mine, 3),
    ], lifecycle)
    delivered_ids = {n["params"]["payload"]["lane_id"] for n in _notes(rows)}
    assert seen["before"] in delivered_ids
    assert seen["after"] not in delivered_ids


def test_expired_parent_grant_cuts_off_mid_subscription_events(env, monkeypatch):
    mine = env.parent()
    seen = {}

    def generate(self_, request, context):
        with env.store.transaction() as tx:
            tx.conn.execute(
                "UPDATE agent_lane_parent_grants SET expires=0 WHERE session_id=?",
                (mine["parent_session_id"],),
            )
        return ModelResponse(RESULT_TEXT, "fake", request.tier, tokens_out=4)

    monkeypatch.setattr(_Model, "generate", generate)

    def lifecycle():
        seen["mid"] = env.spawn(mine["parent_session_id"], "c-exp")
        env.service.run_pending(seen["mid"], env.context)

    rows, _ = _serve(env.app, [
        _init(),
        _sub("agent.lane.running", mine, 2),
        _sub("agent.lane.completed", mine, 3),
        _sub("agent.lane.failed", mine, 4),
    ], lifecycle)
    delivered = [(n["params"]["event"], n["params"]["payload"]["lane_id"]) for n in _notes(rows)]
    assert ("agent.lane.running", seen["mid"]) in delivered
    assert not [
        item for item in delivered
        if item[1] == seen["mid"] and item[0] in ("agent.lane.completed", "agent.lane.failed")
    ]


def test_per_parent_unsubscribe_keeps_other_parent_scope_active(env):
    parent_a, parent_b = env.parent(), env.parent()
    seen = {}

    def lifecycle():
        seen["a"] = env.spawn(parent_a["parent_session_id"], "c-unsub-a")
        seen["b"] = env.spawn(parent_b["parent_session_id"], "c-unsub-b")
        env.service.run_pending(seen["a"], env.context)
        env.service.run_pending(seen["b"], env.context)

    unsub_a = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "sonder/unsubscribe",
        "params": {
            "event": "agent.lane.completed",
            "parent_session_id": parent_a["parent_session_id"],
        },
    }
    rows, _ = _serve(env.app, [
        _init(),
        _sub("agent.lane.completed", parent_a, 2),
        _sub("agent.lane.completed", parent_b, 3),
        unsub_a,
    ], lifecycle)
    delivered_ids = [n["params"]["payload"]["lane_id"] for n in _notes(rows)]
    assert seen["a"] not in delivered_ids
    assert seen["b"] in delivered_ids


def test_close_stops_writer_even_when_outbox_stays_full():
    import time

    router = SubscriptionNotificationRouter()

    class _SlowOutput(io.StringIO):
        def write(self, text):
            time.sleep(0.02)
            return super().write(text)

    transport = StdioMcpTransport(
        io.StringIO(), _SlowOutput(),
        compatibility=McpCompatibility(
            server_version="2.0", supported_versions=SUPPORTED_MCP_PROTOCOL_VERSIONS,
            capabilities=("tools", "notifications"),
        ),
        tool_handler=lambda name, arguments: {}, notifications=router,
    )
    transport._dispatch(_init())
    transport._dispatch(_sub("job.updated"))
    for i in range(600):
        router.publish("job.updated", {"n": i})
    writer = transport._writer
    assert writer is not None and writer.is_alive()
    transport.close()
    assert not writer.is_alive()


def test_authorize_rejects_concurrent_grant_rotation_race():
    import time
    from sonder_runtime.bootstrap.mcp_lane_notifications import LaneNotificationPolicy
    from sonder_runtime.interfaces.mcp.transport import McpTransportError

    router = SubscriptionNotificationRouter()
    grant = {"revision": 1, "expires": time.time() + 600, "revoked": False}

    class _RotatingStore:
        def add_fact_listener(self, _cb):
            return lambda: None

        def parent_grant_state(self, _parent):
            return dict(grant)

    def verify_then_rotate(_parent, _token):
        # Token verified against revision 1, then another thread rotates to revision 2
        # before authorize() pins the subscription's GrantScope revision.
        grant["revision"] = 2

    policy = LaneNotificationPolicy(
        router,
        verify_parent=verify_then_rotate,
        store_provider=lambda: _RotatingStore(),
    )
    with pytest.raises(McpTransportError, match="parent authority is invalid"):
        policy.authorize(
            "lane.updated",
            {"parent_session_id": "parent-race", "parent_token": "t" * 32},
        )
