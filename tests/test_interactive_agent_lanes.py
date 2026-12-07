"""Behavior tests for durable independently conversational lanes."""

from dataclasses import replace
from threading import Event, Thread
import json
import pytest
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelResponse
from sonder_runtime.application.agents.interactive_lanes import AgentLaneService
from sonder_runtime.adapters.persistence.agent_lanes import SQLiteAgentLaneStore
from sonder_runtime.adapters.persistence import fleet_store
from sonder_runtime.adapters.persistence.session_repository import (
    SQLiteSessionRepository,
)
from sonder_runtime.adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal


class Model:
    def __init__(self):
        self.requests = []
        self.callback = None

    def generate(self, request, context):
        self.requests.append((request, context))
        if self.callback:
            self.callback()
        return ModelResponse("A verified result", "fake", request.tier, tokens_out=4)


@pytest.fixture
def env(tmp_path):
    sessions = SQLiteSessionRepository(tmp_path / "sessions.db")
    store = SQLiteAgentLaneStore(tmp_path / "fleet.db", sessions)
    model = Model()
    service = AgentLaneService(store, sessions, model, auto_start=False)
    context = local_owner_context(correlation_id="test", workspace_roots=(tmp_path,))
    (tmp_path / "child").mkdir()
    return service, store, sessions, model, context, tmp_path


def spawn(env, command="spawn-1"):
    service, _, _, _, context, root = env
    return service.spawn(
        command_id=command,
        parent_session_id="parent",
        task="implement parser",
        workspace_root=str(root / "child"),
        context=context,
    )


def test_cancelled_parent_retires_after_its_completed_child(env, monkeypatch):
    service, store, _, _, context, _ = env
    monkeypatch.setenv("SONDER_FLEET_DB", store.path)
    lane = spawn(env)["lane"]
    service.run_pending(lane["id"], context)
    with store.transaction() as tx:
        root_id = tx.lane(lane["id"])["root_id"]

    fleet_store.cancel_agents(root_id)

    with store.connect() as conn:
        root = conn.execute(
            "SELECT status, finished_ts FROM fleet_agents WHERE id=?",
            (root_id,),
        ).fetchone()
    assert root["status"] == "cancelled"
    assert root["finished_ts"] is not None


def test_cancelled_parent_waits_for_running_child_then_retires(env, monkeypatch):
    _, store, _, _, _, _ = env
    monkeypatch.setenv("SONDER_FLEET_DB", store.path)
    lane = spawn(env)["lane"]
    with store.transaction() as tx:
        current = tx.lane(lane["id"])
        root_id = current["root_id"]
        current["status"] = "running"
        tx.save(current)

    fleet_store.cancel_agents(root_id)
    with store.connect() as conn:
        root = conn.execute(
            "SELECT status FROM fleet_agents WHERE id=?", (root_id,)
        ).fetchone()
    assert root["status"] == "running"

    with store.transaction() as tx:
        current = tx.lane(lane["id"])
        current["status"] = "cancelled"
        tx.save(current)
    with store.connect() as conn:
        root = conn.execute(
            "SELECT status FROM fleet_agents WHERE id=?", (root_id,)
        ).fetchone()
    assert root["status"] == "cancelled"


def test_store_reopen_reconciles_cancelled_parent_after_process_exit(env):
    service, store, sessions, _, context, _ = env
    lane = spawn(env)["lane"]
    service.run_pending(lane["id"], context)
    with store.transaction() as tx:
        root_id = tx.lane(lane["id"])["root_id"]
        tx.conn.execute(
            "UPDATE fleet_agents SET cancel_requested=1 WHERE id=?", (root_id,),
        )

    SQLiteAgentLaneStore(store.path, sessions)

    with store.connect() as conn:
        root = conn.execute(
            "SELECT status, finished_ts FROM fleet_agents WHERE id=?", (root_id,),
        ).fetchone()
    assert root["status"] == "cancelled"
    assert root["finished_ts"] is not None


def test_spawn_is_durable_idempotent_and_real_independent_turn(env):
    service, store, sessions, model, context, _ = env
    first = spawn(env)
    assert spawn(env) == first
    lane_id = first["lane"]["id"]
    assert first["lane"]["session_id"] != "parent"
    service.run_pending(lane_id, context)
    assert len(model.requests) == 1
    assert "implement parser" in model.requests[0][0].prompt
    assert service.inspect(lane_id, context)["lane"]["status"] == "completed"
    events = sessions.read_range(first["lane"]["session_id"])
    assert any(e.event_type == "model.requested" for e in events)
    assert any(e.event_type == "model.response" for e in events)
    reopened = AgentLaneService(store, sessions, model, auto_start=False)
    assert (
        reopened.inspect(lane_id, context)["lane"]["session_id"]
        == first["lane"]["session_id"]
    )


def test_user_and_parent_steering_enter_next_request_in_order(env):
    service, _, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]

    def steer():
        model.callback = None
        service.send_message(
            lane,
            command_id="user-1",
            content="Preserve Unicode",
            author="user",
            context=context,
        )
        service.send_message(
            lane,
            command_id="parent-1",
            content="Add tests",
            author="parent",
            context=context,
        )

    model.callback = steer
    service.run_pending(lane, context)
    assert len(model.requests) == 2
    prompt = model.requests[1][0].prompt
    assert prompt.index("Preserve Unicode") < prompt.index("Add tests")
    messages = service.inspect(lane, context)["messages"]
    assert [m["author"] for m in messages] == ["parent", "user", "parent"]
    assert all(m["delivery_state"] == "handled" for m in messages)


def test_interrupt_acknowledged_only_after_inflight_call_and_resume_keeps_identity(env):
    service, _, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]

    def interrupt():
        model.callback = None
        receipt = service.control(lane, "interrupt", command_id="stop", context=context)
        assert receipt["lane"]["status"] == "interrupt_requested"

    model.callback = interrupt
    service.run_pending(lane, context)
    before = service.inspect(lane, context)["lane"]
    assert before["status"] == "interrupted"
    resumed = service.control(
        lane, "resume", command_id="resume", content="Continue", context=context
    )["lane"]
    assert resumed["session_id"] == before["session_id"]
    assert resumed["attempt_id"] != before["attempt_id"]
    service.run_pending(lane, context)
    assert len(model.requests) == 2
    assert model.requests[1][0].history


def test_completed_lane_accepts_followup_and_parent_reports_are_durable(env):
    service, store, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    service.run_pending(lane, context)
    reports = service.reports("parent", context)["reports"]
    assert len(reports) == 1 and not reports[0]["acknowledged"]
    service.send_message(
        lane,
        command_id="followup",
        content="One more thing",
        author="user",
        context=context,
    )
    service.run_pending(lane, context)
    assert len(model.requests) == 2
    assert len(service.reports("parent", context)["reports"]) == 2
    service.ack_report(reports[0]["id"], command_id="ack", context=context)
    reopened = AgentLaneService(store, sessions, model, auto_start=False)
    assert reopened.reports("parent", context)["reports"][0]["acknowledged"]


def test_scope_and_workspace_and_command_identity_cannot_expand(env):
    service, _, _, model, context, root = env
    first = spawn(env)
    outsider = replace(context, principal_id="outsider")
    with pytest.raises(PermissionError):
        service.inspect(first["lane"]["id"], outsider)
    with pytest.raises(PermissionError):
        service.spawn(
            command_id="outside",
            parent_session_id="parent",
            task="x",
            workspace_root=str(root.parent),
            context=context,
        )
    with pytest.raises(ValueError):
        service.spawn(
            command_id="spawn-1",
            parent_session_id="parent",
            task="changed",
            workspace_root=str(root / "child"),
            context=context,
        )
    with pytest.raises(ValueError):
        service.spawn(
            command_id="overlap",
            parent_session_id="parent",
            task="x",
            workspace_root=str(root / "child"),
            context=context,
        )
    assert not model.requests


def test_cancelled_lane_cannot_resume_or_run(env):
    service, _, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    service.control(lane, "cancel", command_id="cancel", context=context)
    with pytest.raises(ValueError):
        service.control(lane, "resume", command_id="resume", context=context)
    service.run_pending(lane, context)
    assert not model.requests


def test_uncertain_provider_effect_is_not_replayed_on_resume(env):
    service, store, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]

    def uncertain():
        raise OSError("connection lost after dispatch")

    model.callback = uncertain
    service.run_pending(lane, context)
    assert service.inspect(lane, context)["lane"]["status"] == "awaiting_input"
    with pytest.raises(ValueError):
        service.control(lane, "resume", command_id="resume", context=context)
    assert len(model.requests) == 1
    assert service.inspect(lane, context)["messages"][0]["delivery_state"] == "accepted"


def test_outbox_replays_projection_gap_without_duplicate_transcript(env):
    service, store, sessions, model, context, _ = env
    original = sessions.append_once
    failed = False

    def crash_after_append(*args, **kwargs):
        nonlocal failed
        result = original(*args, **kwargs)
        if not failed:
            failed = True
            raise OSError("simulated process exit after canonical append")
        return result

    sessions.append_once = crash_after_append
    with pytest.raises(OSError):
        spawn(env)
    sessions.append_once = original
    receipt = spawn(env)
    store.flush()
    events = sessions.read_range(receipt["lane"]["session_id"])
    assert [e.event_type for e in events] == ["lane.created", "lane.message"]
    assert not model.requests


def test_competing_service_claim_runs_one_model_attempt(env):
    service, store, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    entered, release = Event(), Event()

    def blocked():
        entered.set()
        assert release.wait(5)

    model.callback = blocked
    worker = Thread(target=service.run_pending, args=(lane, context))
    worker.start()
    assert entered.wait(5)
    other = AgentLaneService(store, sessions, model, auto_start=False)
    other.run_pending(lane, context)
    assert len(model.requests) == 1
    release.set()
    worker.join(5)
    assert service.inspect(lane, context)["lane"]["status"] == "completed"


def test_lifetime_step_budget_does_not_reset_after_resume(env):
    service, _, _, model, context, root = env
    receipt = service.spawn(
        command_id="s",
        parent_session_id="parent",
        task="x",
        workspace_root=str(root / "child"),
        max_steps=1,
        context=context,
    )
    lane = receipt["lane"]["id"]
    service.run_pending(lane, context)
    with pytest.raises(ValueError, match="budget"):
        service.control(lane, "resume", command_id="r", context=context)
    assert len(model.requests) == 1


def test_http_and_model_author_identity_cannot_be_spoofed(env):
    from sonder_runtime.interfaces.http.facades.agent_lanes import (
        dispatch_agent_lane_route,
    )
    from sonder_runtime.interfaces.agent_lanes import dispatch_agent_lane_tool

    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    response = dispatch_agent_lane_route(
        service,
        "POST",
        "/v1/agent-lanes/" + lane + "/messages",
        {"command_id": "bad", "content": "x", "author": "parent"},
        {},
        context,
    )
    assert response.status_code == 403
    response = dispatch_agent_lane_route(
        service,
        "POST",
        "/v1/agent-lanes/" + lane + "/messages",
        {"command_id": "good", "content": "user correction"},
        {},
        context,
    )
    assert response.status_code == 202
    with pytest.raises(PermissionError):
        dispatch_agent_lane_tool(
            service,
            "send_message",
            {"lane_id": lane, "command_id": "bad2", "content": "x"},
            context,
            "unrelated",
        )
    assert service.inspect(lane, context)["messages"][-1]["author"] == "user"


def test_steering_not_duplicated_or_admitted_via_history_before_safe_boundary(env):
    service, _, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    service.run_pending(lane, context)
    request = model.requests[0][0]
    assert request.history == ()


def test_lane_wires_model_steps_and_steering_through_durable_loop(env):
    from sonder_runtime.application.loop import LoopSessionLifecycleFacade

    service, store, sessions, model, context, root = env
    loop = LoopSessionLifecycleFacade(sessions)
    service = AgentLaneService(
        store,
        sessions,
        model,
        auto_start=False,
        loop=loop,
    )
    lane = service.spawn(
        command_id="loop-spawn",
        parent_session_id="parent",
        task="implement parser",
        workspace_root=str(root / "child"),
        context=context,
    )["lane"]["id"]

    def steer_once():
        model.callback = None
        service.send_message(
            lane,
            command_id="loop-steer",
            content="Keep the change bounded",
            author="user",
            context=context,
        )

    model.callback = steer_once
    service.run_pending(lane, context)
    state = service.inspect(lane, context)["lane"]
    snapshot = loop.snapshot(state["attempt_id"])

    assert snapshot.turn.state.value == "completed"
    assert snapshot.turn.accepted_steering == 1
    assert len(snapshot.steps) == 2
    assert all(step.state.value == "completed" for step in snapshot.steps)
    events = sessions.read_range(state["session_id"])
    event_types = [event.event_type for event in events]
    assert "session.started" in event_types
    assert event_types.count("model.started") == 2
    assert event_types.count("model.completed") == 2


def test_lane_cancellation_updates_loop_without_replaying_model_effect(env):
    from sonder_runtime.application.loop import LoopSessionLifecycleFacade

    service, store, sessions, model, context, root = env
    loop = LoopSessionLifecycleFacade(sessions)
    service = AgentLaneService(
        store,
        sessions,
        model,
        auto_start=False,
        loop=loop,
    )
    lane = service.spawn(
        command_id="loop-cancel-spawn",
        parent_session_id="parent",
        task="cancel after admission",
        workspace_root=str(root / "child"),
        context=context,
    )["lane"]["id"]
    model.callback = lambda: service.control(
        lane,
        "cancel",
        command_id="loop-cancel",
        reason="operator stopped the run",
        context=context,
    )

    service.run_pending(lane, context)
    state = service.inspect(lane, context)["lane"]
    snapshot = loop.snapshot(state["attempt_id"])

    assert state["status"] == "cancelled"
    assert snapshot.turn.state.value == "cancelled"
    assert snapshot.steps[0].state.value == "completed"
    events = sessions.read_range(state["session_id"])
    assert any(event.event_type == "cancellation.requested" for event in events)


def test_lane_unknown_model_outcome_keeps_loop_step_unresolved(env):
    from sonder_runtime.application.loop import LoopSessionLifecycleFacade

    service, store, sessions, model, context, root = env
    loop = LoopSessionLifecycleFacade(sessions)
    service = AgentLaneService(
        store,
        sessions,
        model,
        auto_start=False,
        loop=loop,
    )
    lane = service.spawn(
        command_id="loop-unknown-spawn",
        parent_session_id="parent",
        task="preserve an uncertain provider call",
        workspace_root=str(root / "child"),
        context=context,
    )["lane"]["id"]

    def unknown_provider_outcome():
        raise OSError("connection lost after dispatch")

    model.callback = unknown_provider_outcome
    service.run_pending(lane, context)
    state = service.inspect(lane, context)["lane"]
    snapshot = loop.snapshot(state["attempt_id"])

    assert state["status"] == "awaiting_input"
    assert snapshot.turn.state.value == "running"
    assert snapshot.steps[0].state.value == "model_requested"
    events = sessions.read_range(state["session_id"])
    assert not any(event.event_type == "model.failed" for event in events)



def test_http_spawn_is_attributed_to_user(env):
    from sonder_runtime.interfaces.http.facades.agent_lanes import (
        dispatch_agent_lane_route,
    )

    service, _, _, _, context, root = env
    result = dispatch_agent_lane_route(
        service,
        "POST",
        "/v1/agent-lanes",
        {
            "command_id": "http-spawn",
            "parent_session_id": "parent",
            "task": "user task",
            "workspace_root": str(root / "child"),
        },
        {},
        context,
    )
    assert result.status_code == 202
    assert (
        service.inspect(result.body["lane"]["id"], context)["messages"][0]["author"]
        == "user"
    )


def test_legacy_provider_can_bind_prompt_and_context_before_runner_entry(tmp_path):
    from sonder_runtime.adapters.subagents import LocalSubagentProvider
    from sonder_runtime.application.subagents.durable_continuation import (
        DurableContinuationService,
    )
    from sonder_runtime.adapters.persistence.durable_continuation import (
        SQLiteDurableContinuationRepository,
    )
    from sonder_runtime.application.ports.subagents import (
        SubagentRequest,
        SubagentBudget,
    )

    durable = DurableContinuationService(
        SQLiteDurableContinuationRepository(tmp_path / "children.db")
    )
    seen = []

    def factory(request, context):
        def runner(state, save, control):
            seen.append((request.prompt, context.principal_id))
            return "real result"

        return runner

    provider = LocalSubagentProvider(durable, runner_factory=factory)
    provider.register_root(
        "parent",
        SubagentBudget(max_children=2, max_depth=2, max_concurrency=2, max_steps=3),
    )
    handle = provider.spawn(
        SubagentRequest(
            "parent",
            "work to do",
            SubagentBudget(max_children=2, max_depth=2, max_concurrency=2, max_steps=2),
        ),
        local_owner_context(correlation_id="legacy"),
    )
    result = handle.result(5)
    assert result.output == "real result"
    assert seen == [("work to do", "owner")]


def test_tool_request_uses_scoped_typed_gateway_and_records_artifact(env):
    from sonder_runtime.application.ports.tool_registry import (
        InMemoryToolRegistry,
        ToolDescriptor,
    )
    from sonder_runtime.application.ports.tool_execution import ToolExecutionResult
    from sonder_runtime.application.tools.facade import ToolApplicationFacade
    from sonder_runtime.application.tools.resource_policy import (
        ResourcePolicy,
        PolicyRule,
        Decision,
    )
    from sonder_runtime.domain.tools.descriptors import ToolEffect

    service, _, sessions, model, context, root = env
    observed = []

    class Executor:
        def execute(self, descriptor, call, ctx, execution_class):
            observed.append((call, ctx))
            return ToolExecutionResult(
                tool_name=descriptor.name, success=True, output="created " * 500
            )

    descriptor = ToolDescriptor(
        "write_file",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        effects=frozenset({ToolEffect.WRITE_FILES}),
    )
    service.tools = ToolApplicationFacade.compose(
        InMemoryToolRegistry([descriptor]),
        Executor(),
        policy=ResourcePolicy([PolicyRule("allow", Decision.ALLOW, tool="write_file")]),
    )
    gateway_requests = []
    execute = service.tools.execute

    def capture_gateway_request(request):
        gateway_requests.append(request)
        return execute(request)

    service.tools.execute = capture_gateway_request
    lane = spawn(env)["lane"]["id"]
    replies = iter(
        [
            '{"tool":"write_file","arguments":{"path":"result.txt","content":"ok"}}',
            "Created result.txt",
        ]
    )

    def generate(request, ctx):
        model.requests.append((request, ctx))
        return ModelResponse(next(replies), "fake", "code", tokens_out=10)

    model.generate = generate
    service.run_pending(lane, context)
    first_request = model.requests[0][0]
    assert "Visible tool schemas" in first_request.system
    assert '"name": "write_file"' in first_request.system
    assert '"path"' in first_request.system
    assert len(gateway_requests) == 1
    # A7 keeps the system prefix stable by putting the per-turn ID at the user tail.
    selection_line = first_request.prompt.splitlines()[-1]
    assert selection_line.startswith("[tool schema selection id: ")
    assert selection_line.endswith("]")
    visible_selection_id = selection_line.removeprefix(
        "[tool schema selection id: "
    ).removesuffix("]")
    assert gateway_requests[0].schema_selection.selection_id == visible_selection_id
    assert gateway_requests[0].schema_selection.visible_names == frozenset({"write_file"})
    assert len(observed) == 1
    assert observed[0][0].arguments["path"] == str(
        (root / "child" / "result.txt").resolve()
    )
    assert observed[0][1].workspace_roots == (root / "child",)
    assert service.reports("parent", context)["reports"][0]["artifacts"] == [
        str(root / "child" / "result.txt")
    ]
    service._history(service.store.read_lane(lane))
    archive_events = [
        event for event in sessions.read_range(
            service.store.read_lane(lane)["session_id"], limit=100
        ) if event.event_type == "context.archive.created"
    ]
    assert len(archive_events) == 1
    assert archive_events[0].payload["source_kind"] == "agent_lane"
    assert archive_events[0].payload["project_id"] == str((root / "child").resolve())
    assert "created" not in str(archive_events[0].payload)
    recovered = service.retrieve_archived_tool(
        lane, archive_events[0].payload["archive_id"], context
    )
    assert recovered["payload"]["output"] == "created " * 500


def test_lane_history_rejects_archive_reference_from_another_project(env):
    service, _, sessions, _, context, root = env
    lane = spawn(env)["lane"]
    sessions.append(
        lane["session_id"],
        "context.archive.created",
        {
            "archive_id": "archive-other",
            "project_id": str((root / "other").resolve()),
            "source_kind": "agent_lane",
            "source_lane_id": lane["id"],
            "source_event_id": "event-other",
            "source_sequence": 1,
            "source_event_type": "tool.result",
            "sha256": "0" * 64,
            "byte_count": 1,
        },
    )

    assert all("archive-other" not in item["content"] for item in service._history(lane))


def test_live_lane_tool_boundary_persists_effect_intent_and_outcome(env):
    from sonder_runtime.application.ports.tool_registry import InMemoryToolRegistry, ToolDescriptor
    from sonder_runtime.application.ports.tool_execution import ToolExecutionResult
    from sonder_runtime.application.tools.facade import ToolApplicationFacade
    from sonder_runtime.application.tools.resource_policy import ResourcePolicy, PolicyRule, Decision
    from sonder_runtime.domain.tools.descriptors import ToolEffect

    service, _, _, model, context, _ = env
    journal = SQLiteEffectJournal(env[-1] / "effects.db")
    service.effect_journal = journal

    class Executor:
        def execute(self, descriptor, call, ctx, execution_class):
            return ToolExecutionResult(tool_name=descriptor.name, success=True, output="ok")

    descriptor = ToolDescriptor(
        "write_file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                      "required": ["path", "content"]},
        effects=frozenset({ToolEffect.WRITE_FILES}),
    )
    service.tools = ToolApplicationFacade.compose(
        InMemoryToolRegistry([descriptor]), Executor(),
        policy=ResourcePolicy([PolicyRule("allow", Decision.ALLOW, tool="write_file")]),
    )
    lane = spawn(env, command="journal-lane")["lane"]["id"]
    replies = iter(['{"tool":"write_file","arguments":{"path":"result.txt","content":"ok"}}', "done"])
    model.generate = lambda request, ctx: ModelResponse(next(replies), "fake", "code", tokens_out=1)
    service.run_pending(lane, context)
    attempt = service.store.read_lane(lane)["attempt_id"]
    record = journal.get(f"{attempt}:call-{attempt}-step-1")
    assert record is not None and record.state.value == "completed"


def test_archive_projection_failure_does_not_rerun_committed_tool(env, monkeypatch):
    service, _, _, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    with service.store.transaction() as tx:
        tx.emit(
            lane, "tool.result",
                {"name": "read_file", "output": "already committed " * 500, "call_id": "c1"},
        )
    monkeypatch.setattr(
        service._archive, "archive_external_tool_output",
        lambda **kwargs: (_ for _ in ()).throw(OSError("archive unavailable")),
    )

    with pytest.raises(OSError, match="archive unavailable"):
        service._history(lane)
    events, _ = service.store.events(lane_id, 0, 100)
    assert any(event["event_type"] == "tool.result" for event in events)


def test_small_lane_tool_result_stays_inline_without_archive_reference(env):
    service, _, sessions, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    with service.store.transaction() as tx:
        tx.emit(lane, "tool.result", {"name": "read_file", "output": "small", "call_id": "c1"})

    history = service._history(lane)

    assert any("small" in item["content"] for item in history)
    assert sessions.search(
        session_id=lane["session_id"], event_type="context.archive.created", limit=10
    ) == ()


def test_live_request_compacts_canonical_tool_output_and_recovers_after_restart(env):
    service, store, sessions, model, context, _ = env
    lane_id = spawn(env, command="compact-live")['lane']['id']
    lane = service.store.read_lane(lane_id)
    sessions.append(
        lane["session_id"], "goal.updated",
        {"decision": "preserve user contract", "constraint": "keep failure visible"},
        event_id="decision-1",
    )
    sessions.append(
        lane["session_id"], "tool.result",
        {"call_id": "canonical-large", "content": "private output " * 5000},
        event_id="canonical-large",
    )
    sessions.append(
        lane["session_id"], "model.failed",
        {"request_id": "prior", "error_code": "timeout", "detail": "retry required"},
        event_id="failure-1",
    )

    service.run_pending(lane_id, context)
    request = model.requests[0][0]
    pointer = next(
        item["content"] for item in request.history
        if "tool output archived" in item["content"]
    )
    assert "private output" not in pointer
    assert any("preserve user contract" in item["content"] for item in request.history)
    assert any("retry required" in item["content"] for item in request.history)

    archive = sessions.search(
        session_id=lane["session_id"],
        event_type="context.archive.created",
        text="canonical-large",
        limit=4,
    )[0]
    archive_id = archive.payload["archive_id"]
    recovered = service.retrieve_archived_tool(lane_id, archive_id, context)
    assert recovered["payload"]["content"].startswith("private output")

    reopened = AgentLaneService(store, sessions, model, auto_start=False)
    recovered_after_restart = reopened.retrieve_archived_tool(
        lane_id, archive_id, context
    )
    assert recovered_after_restart == recovered
    assert any(
        "tool output archived" in item["content"]
        for item in reopened._history(reopened.store.read_lane(lane_id))
    )


def test_live_request_merges_evicted_placeholders_in_source_order(env):
    service, _, sessions, model, context, _ = env
    lane_id = spawn(env, command="compact-order")['lane']['id']
    lane = service.store.read_lane(lane_id)
    sessions.append(
        lane["session_id"], "model.response", {"content": "before"},
        event_id="before",
    )
    for index in range(3):
        sessions.append(
            lane["session_id"], "tool.result",
            {"call_id": f"ordered-{index}", "content": "private-%d " % index * 5000},
            event_id=f"ordered-{index}",
        )
        sessions.append(
            lane["session_id"], "model.response", {"content": f"after-{index}"},
            event_id=f"after-{index}",
        )

    service.run_pending(lane_id, context)
    history = [item["content"] for item in model.requests[0][0].history]
    archive_ids = [
        event.payload["archive_id"]
        for event in sorted(
            sessions.search(
                session_id=lane["session_id"],
                event_type="context.archive.created",
                limit=8,
            ),
            key=lambda event: event.payload["source_sequence"],
        )
    ]
    positions = [
        next(i for i, value in enumerate(history) if archive_id in value)
        for archive_id in archive_ids
    ]
    assert positions == sorted(positions)
    assert history.index("before") < positions[0]
    assert positions[-1] < history.index("after-2")


def test_live_request_fails_recoverably_when_protected_history_exceeds_budget(env):
    service, _, sessions, model, context, _ = env
    lane_id = spawn(env, command="compact-protected-overflow")['lane']['id']
    lane = service.store.read_lane(lane_id)
    for index in range(41):
        sessions.append(
            lane["session_id"], "model.response",
            {
                "content": f"rationale-{index}",
                "decisions": (["keep marked decision"] if index == 0 else []),
            }, event_id=f"response-{index}",
        )

    service.run_pending(lane_id, context)
    failed = service.inspect(lane_id, context)["lane"]
    assert failed["status"] == "awaiting_input"
    assert failed["error"] == "CONTEXT_HISTORY_OVERFLOW"

    current = sessions.read_tail(lane["session_id"], limit=256)
    compacted = service._compaction.compact(
        lane["session_id"],
        start_sequence=current[0].sequence,
        end_sequence=current[-1].sequence,
    )
    assert compacted.event_type == "compaction.completed"

    resumed = service.control(
        lane_id, "resume", command_id="resume-overflow", context=context,
    )["lane"]
    assert resumed["status"] == "queued"
    service.run_pending(lane_id, context)
    assert len(model.requests) == 1
    history = [item["content"] for item in model.requests[0][0].history]
    assert any("keep marked decision" in item for item in history)
    assert any("CONTEXT_HISTORY_OVERFLOW" in item for item in history)
    assert any(
        event.event_id == "response-0"
        for event in sessions.read_range(lane["session_id"], limit=256)
    )
    assert sessions.search(
        session_id=lane["session_id"], text="keep marked decision", limit=8,
    )


def test_live_request_rejects_malformed_or_overlapping_compaction_summaries(env):
    from sonder_runtime.application.compaction import SessionCompactionError

    service, _, sessions, _, context, root = env
    lane_id = spawn(env, command="compact-invalid")['lane']['id']
    lane = service.store.read_lane(lane_id)
    source = [
        sessions.append(lane["session_id"], "model.response", {"content": f"r-{i}"})
        for i in range(3)
    ]
    first = service._compaction.compact(
        lane["session_id"],
        start_sequence=source[0].sequence,
        end_sequence=source[1].sequence,
    )
    second = service._compaction.compact(
        lane["session_id"],
        start_sequence=source[1].sequence,
        end_sequence=source[2].sequence,
    )
    with pytest.raises(SessionCompactionError, match="overlap"):
        service._history(lane)

    malformed = sessions.append(
        lane["session_id"], "compaction.completed",
        {"source_range": {"session_id": lane["session_id"]}, "summary": {}},
        event_id="malformed-compaction",
    )
    assert malformed.event_type == "compaction.completed"
    with pytest.raises(SessionCompactionError):
        service._history(lane)


def test_live_request_rejects_forged_extra_summary_fields_and_tampered_modalities(env):
    from sonder_runtime.application.compaction import SessionCompactionError

    service, _, sessions, _, context, root = env

    def append_forged(lane, source, summary, event_id):
        sessions.append(
            lane["session_id"], "compaction.completed",
            {
                "source_range": {
                    "session_id": lane["session_id"],
                    "start_sequence": source.sequence,
                    "end_sequence": source.sequence,
                    "start_event_id": source.event_id,
                    "end_event_id": source.event_id,
                },
                "summary": summary,
            },
            event_id=event_id,
        )

    extra_root = root / "child-extra"
    extra_root.mkdir()
    lane = service.store.read_lane(
        service.spawn(
            command_id="compact-forged-extra", parent_session_id="parent",
            task="implement parser", workspace_root=str(extra_root), context=context,
        )["lane"]["id"]
    )
    source = sessions.append(
        lane["session_id"], "model.response",
        {"content": "original", "decisions": ["real decision"]},
        event_id="forged-source-extra",
    )
    modality = {
        "event_id": source.event_id,
        "event_type": "model.response",
        "modality": "text",
        "payload": dict(source.payload),
    }
    append_forged(
        lane, source,
        {
            "facts": [], "decisions": ["real decision", "FABRICATED DECISION"],
            "unresolved_tasks": [], "artifacts": [], "tool_outcomes": [],
            "confidence": None, "modalities": [modality],
        },
        "forged-extra-summary",
    )
    with pytest.raises(SessionCompactionError, match="canonical"):
        service._history(lane)

    modality_root = root / "child-modality"
    modality_root.mkdir()
    lane = service.store.read_lane(
        service.spawn(
            command_id="compact-forged-modality", parent_session_id="parent",
            task="implement parser", workspace_root=str(modality_root), context=context,
        )["lane"]["id"]
    )
    source = sessions.append(
        lane["session_id"], "model.response",
        {"content": "original", "decisions": ["real decision"]},
        event_id="forged-source-modality",
    )
    tampered = {
        "event_id": source.event_id,
        "event_type": "model.response",
        "modality": "text",
        "payload": {"content": "tampered", "decisions": ["real decision"]},
    }
    append_forged(
        lane, source,
        {
            "facts": [], "decisions": ["real decision"],
            "unresolved_tasks": [], "artifacts": [], "tool_outcomes": [],
            "confidence": None, "modalities": [tampered],
        },
        "forged-modality-summary",
    )
    with pytest.raises(SessionCompactionError, match="canonical"):
        service._history(lane)


def test_live_request_keeps_protected_history_overflow_explicit_for_long_sessions(env):
    from sonder_runtime.application.agents.interactive_lanes import ContextHistoryOverflowError

    service, _, sessions, _, _, _ = env
    lane_id = spawn(env, command="compact-long-tail")['lane']['id']
    lane = service.store.read_lane(lane_id)
    for index in range(257):
        sessions.append(
            lane["session_id"], "model.response",
            {"content": f"long-rationale-{index}"}, event_id=f"long-{index}",
        )

    with pytest.raises(ContextHistoryOverflowError, match="protected session history exceeds"):
        service._history(lane)


def test_live_request_recovers_early_decision_when_tail_would_have_omitted_it(env):
    service, _, sessions, _, _, _ = env
    lane_id = spawn(env, command="compact-hidden-decision")["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    sessions.append(
        lane["session_id"], "model.response",
        {"content": "Accepted decision: preserve the first project rule."},
        event_id="early-decision",
    )
    for index in range(257):
        sessions.append(
            lane["session_id"], "tool.requested",
            {"call_id": f"late-{index}"}, event_id=f"late-request-{index}",
        )

    history = service._history(lane)
    assert any("Accepted decision: preserve the first project rule." in item["content"]
               for item in history)


def test_live_request_fails_closed_when_complete_recovery_exceeds_bound(env, monkeypatch):
    from sonder_runtime.application.agents.interactive_lanes import ContextHistoryOverflowError

    service, _, sessions, _, _, _ = env
    lane_id = spawn(env, command="compact-recovery-bound")['lane']['id']
    lane = service.store.read_lane(lane_id)

    def over_bound(*args, **kwargs):
        raise ValueError("session history exceeds recovery bound")

    monkeypatch.setattr(sessions, "read_complete", over_bound)
    with pytest.raises(ContextHistoryOverflowError, match="unavailable or failed integrity"):
        service._history(lane)


def test_live_request_fails_closed_on_many_medium_payloads(env):
    from sonder_runtime.application.agents.interactive_lanes import ContextHistoryOverflowError

    service, _, sessions, _, _, _ = env
    lane_id = spawn(env, command="compact-payload-bound")['lane']['id']
    lane = service.store.read_lane(lane_id)
    payload = "x" * 300_000
    for index in range(257):
        sessions.append(
            lane["session_id"], "tool.requested",
            {"call_id": str(index), "content": payload}, event_id=f"medium-{index}",
        )

    with pytest.raises(ContextHistoryOverflowError, match="unavailable or failed integrity"):
        service._history(lane)


def test_recent_tool_context_cap_applies_to_matched_completed_calls(env):
    service, _, sessions, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    with service.store.transaction() as tx:
        for index in range(10):
            tx.emit(lane, "tool.result", {
                "name": "read_file", "output": f"result-{index}",
                "call_id": f"c{index}",
            })
    for index in range(10):
        sessions.append(
            lane["session_id"], "tool.completed", {"call_id": f"c{index}"},
            event_id=f"completed-{index}",
        )

    history = service._history(lane)
    tool_content = [item["content"] for item in history if "Tool result (data)" in item["content"]]
    assert len(tool_content) == 8
    assert "result-2" in tool_content[0]
    assert "result-9" in tool_content[-1]


def test_tool_result_without_completion_keeps_request_order(env):
    service, _, sessions, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    sessions.append(lane["session_id"], "tool.requested", {"call_id": "c1"})
    with service.store.transaction() as tx:
        tx.emit(lane, "tool.result", {
            "name": "read_file", "output": "committed output", "call_id": "c1",
        })
    sessions.append(lane["session_id"], "model.response", {"content": "later reply"})

    history = service._history(lane)

    assert next(i for i, item in enumerate(history)
                if "committed output" in item["content"]) < next(
                    i for i, item in enumerate(history)
                    if item["content"] == "later reply")


def test_recent_lane_tool_context_is_capped_ordered_and_survives_canonical_prefix(
    env,
):
    service, _, sessions, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    for index in range(30):
        sessions.append(
            lane["session_id"], "model.response",
            {"content": f"historical-{index}"}, event_id=f"history-{index}",
        )
    with service.store.transaction() as tx:
        for index in range(10):
            tx.emit(
                lane, "tool.result",
                {"name": "read_file", "output": "payload-" + ("x" * 3_000),
                 "call_id": f"c{index}"},
            )

    history = service._history(lane)
    pointers = [
        item["content"] for item in history if "retrieve by reference" in item["content"]
    ]

    assert len(pointers) == 8
    archive_events = sessions.search(
        session_id=lane["session_id"], event_type="context.archive.created", limit=32
    )
    expected = [
        "retrieve by reference " + event.payload["archive_id"]
        for event in sorted(archive_events, key=lambda event: event.payload["source_sequence"])[-8:]
    ]
    assert [pointer.split("Tool result archived for this project; ", 1)[1].rstrip(".") for pointer in pointers] == expected
    assert len(archive_events) == 10
    assert any(item["content"] == "historical-29" for item in history)
    assert any(
        event.payload.get("content") == "historical-0"
        for event in sessions.read_range(lane["session_id"], limit=16)
    )


def test_model_tool_cannot_address_parent_workspace(env):
    from types import SimpleNamespace

    service, _, _, _, context, root = env
    service.tools = SimpleNamespace(
        graph=SimpleNamespace(
            registry=SimpleNamespace(
                list_all=lambda: [SimpleNamespace(name="write_file")],
                get=lambda n: SimpleNamespace(effects=()),
            )
        )
    )
    lane_id = spawn(env)["lane"]["id"]
    with service.store.transaction() as tx:
        lane = tx.lane(lane_id)
    with pytest.raises(PermissionError):
        service._tool_call(
            '{"tool":"write_file","arguments":{"path":"../outside.txt","content":"x"}}',
            lane,
        )


def test_process_exit_preserves_admitted_attempt_and_requires_reconciliation(env):
    import subprocess
    import sys

    service, store, sessions, _, context, root = env
    lane = spawn(env)["lane"]["id"]
    script = """
import os,sys
from pathlib import Path
from sonder_runtime.application.agents.interactive_lanes import AgentLaneService
from sonder_runtime.adapters.persistence.agent_lanes import SQLiteAgentLaneStore
from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
from sonder_runtime.application.context import local_owner_context
class CrashModel:
    def generate(self,request,context):
        os._exit(17)
root=Path(sys.argv[1])
sessions=SQLiteSessionRepository(root/'sessions.db')
service=AgentLaneService(SQLiteAgentLaneStore(root/'fleet.db',sessions),sessions,CrashModel(),auto_start=False)
service.run_pending(sys.argv[2],local_owner_context(correlation_id='child',workspace_roots=(root,)))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(root), lane], timeout=15
    )
    assert completed.returncode == 17
    state = service.inspect(lane, context)
    assert state["lane"]["status"] == "awaiting_input"
    assert state["messages"][0]["delivery_state"] == "accepted"
    with pytest.raises(ValueError):
        service.control(lane, "resume", command_id="unsafe", context=context)
    types = [
        event.event_type for event in sessions.read_range(state["lane"]["session_id"])
    ]
    assert "model.requested" in types and "model.response" not in types


def test_fleet_pruning_keeps_retained_lane_mailbox(env, monkeypatch):
    from sonder_runtime.adapters.persistence import fleet_store

    service, store, _, _, context, _ = env
    monkeypatch.setenv("SONDER_FLEET_DB", store.path)
    lane = spawn(env)["lane"]["id"]
    service.run_pending(lane, context)
    with store.connect() as conn:
        conn.execute(
            "UPDATE fleet_messages SET queued_ts=1,delivered_ts=1 WHERE status='delivered'"
        )
    fleet_store.prune(message_retention_seconds=3600)
    assert service.inspect(lane, context)["messages"][0]["delivery_state"] == "handled"


def test_parent_capability_is_scoped_revocable_and_not_stored_in_clear(env):
    service, store, _, _, context, _ = env
    capability = service.open_model_parent(context)
    service.verify_model_parent(
        capability["parent_session_id"], capability["parent_token"], context
    )
    with pytest.raises(PermissionError):
        service.verify_model_parent("parent", capability["parent_token"], context)
    with pytest.raises(PermissionError):
        service.verify_model_parent(
            capability["parent_session_id"],
            capability["parent_token"],
            replace(context, principal_id="other"),
        )
    with store.connect() as conn:
        dump = "\n".join(conn.iterdump())
    assert capability["parent_token"] not in dump
    replacement = service.rotate_model_parent(
        capability["parent_session_id"], capability["parent_token"], context
    )
    with pytest.raises(PermissionError):
        service.verify_model_parent(
            capability["parent_session_id"], capability["parent_token"], context
        )
    service.revoke_model_parent(
        replacement["parent_session_id"], replacement["parent_token"], context
    )
    with pytest.raises(PermissionError):
        service.verify_model_parent(
            replacement["parent_session_id"], replacement["parent_token"], context
        )


def test_provider_exception_details_never_enter_public_lane_events(env):
    service, _, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]

    def failure():
        raise RuntimeError("secret-provider-body-123")

    model.callback = failure
    service.run_pending(lane, context)
    state = service.inspect(lane, context)
    assert "secret-provider-body-123" not in str(state)
    assert "secret-provider-body-123" not in str(
        sessions.read_range(state["lane"]["session_id"])
    )


def test_authority_revalidated_before_queued_model_admission(env):
    service, _, _, model, context, _ = env
    allowed = True

    def authorize(lane, ctx):
        if not allowed:
            raise PermissionError("revoked")

    service.authorize_grant = authorize
    lane = spawn(env)["lane"]["id"]
    allowed = False
    with pytest.raises(PermissionError):
        service.run_pending(lane, context)
    assert not model.requests


def test_workspace_reservation_is_global_across_authorized_principals(env):
    service, _, _, _, context, root = env
    spawn(env)
    service.authorize_grant = lambda lane, ctx: None
    with pytest.raises(ValueError, match="overlap"):
        service.spawn(
            command_id="other",
            parent_session_id="other-parent",
            task="x",
            workspace_root=str(root / "child"),
            context=replace(context, principal_id="other"),
        )


def test_fleet_metadata_does_not_contain_private_task(env):
    service, store, _, _, context, root = env
    receipt = service.spawn(
        command_id="private",
        parent_session_id="parent",
        task="private-password-reset-body",
        workspace_root=str(root / "child"),
        context=context,
    )
    with store.connect() as conn:
        row = conn.execute(
            "SELECT task FROM fleet_agents WHERE id=?", (receipt["lane"]["id"],)
        ).fetchone()
    assert "private-password-reset-body" not in row[0]


def test_wait_admission_shared_across_graphs_and_released(env):
    from sonder_runtime.application.errors import CapacityExceeded

    service, store, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    other = AgentLaneService(store, sessions, model, auto_start=False)
    release = Event()
    entered = []

    def block(*args, **kwargs):
        entered.append(True)
        assert release.wait(5)
        return {}

    service._wait_admitted = block
    threads = [Thread(target=service.wait, args=(lane, context)) for _ in range(2)]
    for thread in threads:
        thread.start()
    import time

    end = time.monotonic() + 3
    while len(entered) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    assert len(entered) == 2
    with pytest.raises(CapacityExceeded):
        other.wait(lane, context, timeout_seconds=0)
    release.set()
    for thread in threads:
        thread.join(5)
    assert other.wait(lane, context, timeout_seconds=0)["lane"]["id"] == lane


def test_schedule_deduplicates_pressure_and_releases_after_worker_finishes(env):
    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    submitted = []

    class Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    service._pool = Pool()
    calls = []
    service.run_pending = lambda lane_id, worker_context: calls.append(
        (lane_id, worker_context)
    )

    service._schedule(lane, context)
    service._schedule(lane, context)
    assert len(submitted) == 1
    assert lane in service._scheduled_lanes

    fn, args = submitted.pop()
    fn(*args)
    assert calls and lane not in service._scheduled_lanes

    # A later resume/notification can schedule the lane again after the
    # original worker has released its admission marker.
    service._schedule(lane, context)
    assert len(submitted) == 1


def test_schedule_replays_wakeup_during_worker_terminal_boundary(env):
    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    submitted = []

    class Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    service._pool = Pool()
    entered = Event()
    release = Event()

    def active_worker(lane_id, worker_context):
        entered.set()
        assert release.wait(5)

    service.run_pending = active_worker
    service._schedule(lane, context)
    first, args = submitted.pop()
    worker = Thread(target=first, args=args)
    worker.start()
    assert entered.wait(5)

    # This is the notification that used to be lost while the worker was
    # completing its current turn.
    fresh_context = replace(context, correlation_id="fresh-notification")
    service._schedule(lane, fresh_context)
    assert not submitted
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert len(submitted) == 1

    follow_up, follow_up_args = submitted.pop()
    assert follow_up_args[1].correlation_id == "fresh-notification"
    follow_up(*follow_up_args)
    assert not service._scheduled_lanes
    assert not service._scheduled_dirty


def test_failed_wakeup_submission_keeps_latest_context_for_recovery(env):
    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    fresh = replace(context, correlation_id="newer-admission")
    submitted = []

    class FailingPool:
        def submit(self, fn, *args):
            if submitted:
                raise OSError("pool temporarily unavailable")
            submitted.append((fn, args))

    service._pool = FailingPool()
    service.run_pending = lambda lane_id, worker_context: service._schedule(
        lane_id, fresh
    )
    service._schedule(lane, context)
    fn, args = submitted[0]
    fn(*args)

    assert service._capacity_waiters[lane].correlation_id == "newer-admission"
    assert lane not in service._scheduled_dirty

    recovered = []

    class WorkingPool:
        def submit(self, fn, *args):
            recovered.append((fn, args))

    service._pool = WorkingPool()
    service._done()
    assert len(recovered) == 1
    assert recovered[0][1][1].correlation_id == "newer-admission"


def test_old_replay_cannot_replace_newer_scheduled_notification(env):
    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    newer = replace(context, correlation_id="newer-admission")
    submitted = []

    class Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    service._pool = Pool()
    service._schedule(lane, newer)
    # The previous worker's replay arrives after the external notification
    # reserved this lane but before that newer worker starts.
    service._schedule(lane, context, replay=True)

    assert len(submitted) == 1
    assert service._scheduled_contexts[lane] is newer
    assert lane not in service._scheduled_dirty


def test_capacity_blocked_lane_is_retried_when_active_slot_releases(env):
    service, store, _, _, context, root = env
    lanes = []
    for index in range(5):
        workspace = root / f"capacity-{index}"
        workspace.mkdir()
        lanes.append(
            service.spawn(
                command_id=f"capacity-{index}",
                parent_session_id="parent",
                task="capacity probe",
                workspace_root=str(workspace),
                context=context,
            )["lane"]["id"]
        )
    with store.transaction() as tx:
        for lane_id in lanes[:4]:
            lane = tx.lane(lane_id)
            lane.update(status="running", owner="busy")
            tx.save(lane)

    submitted = []

    class Pool:
        def submit(self, fn, *args):
            submitted.append((fn, args))

    service._pool = Pool()
    service._schedule(lanes[4], context)
    fn, args = submitted.pop()
    fn(*args)
    assert lanes[4] in service._capacity_waiters

    with store.transaction() as tx:
        lane = tx.lane(lanes[0])
        lane.update(status="completed", owner="")
        tx.save(lane)
    service._done()
    assert len(submitted) == 1


def test_capacity_waiter_cleans_stale_context_without_poisoning_done(env):
    service, _, _, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    service._capacity_waiters[lane] = replace(context, deadline_monotonic=0.0)

    service._done()

    assert lane not in service._capacity_waiters


def test_active_lane_count_covers_history_beyond_first_page(env):
    _, store, _, _, context, _ = env
    with store.transaction() as tx:
        for index in range(260):
            tx.conn.execute(
                "INSERT INTO agent_lanes(id,principal,parent_session,data) "
                "VALUES(?,?,?,?)",
                (f"historical-{index}", context.principal_id, "parent",
                 json.dumps({"owner": "busy" if index >= 256 else ""})),
            )
        assert tx.active_count(context.principal_id) == 4
        assert sum(bool(row["owner"]) for _, row in tx.lanes(
            context.principal_id, limit=256,
        )) == 0


def _seed_history_then(env, later_rows):
    """Insert 1000 archived rows, then later_rows [(status, root_id)]."""
    _, store, _, _, context, root = env
    with store.transaction() as tx:
        root_id = tx.root("parent", context.principal_id)
        for index in range(1000):
            tx.conn.execute(
                "INSERT INTO agent_lanes(id,principal,parent_session,data) VALUES(?,?,?,?)",
                (f"old-{index}", context.principal_id, "parent",
                 json.dumps({"status": "archived", "root_id": root_id, "owner": ""})),
            )
        for index, (status, row_root) in enumerate(later_rows):
            tx.conn.execute(
                "INSERT INTO agent_lanes(id,principal,parent_session,data) VALUES(?,?,?,?)",
                (f"new-{index}", context.principal_id, "parent",
                 json.dumps({"id": f"new-{index}", "status": status, "owner": "",
                             "root_id": root_id if row_root is None else row_root,
                             "workspace_root": str(root / f"elsewhere-{index}")})),
            )
        page = tx.lanes(context.principal_id, limit=1000)
        assert len(page) == 1000
        assert all(row["status"] == "archived" for _, row in page)


def test_spawn_root_retained_cap_counts_history_beyond_first_page(env):
    _seed_history_then(env, [("completed", None)] * 8)
    with pytest.raises(ValueError, match="lane fanout or retained lane capacity reached"):
        spawn(env)


def test_spawn_principal_queued_cap_counts_history_beyond_first_page(env):
    _seed_history_then(env, [("queued", f"root-{i}") for i in range(8)])
    with pytest.raises(ValueError, match="principal queued lane capacity reached"):
        spawn(env)


def test_spawn_principal_retained_cap_counts_history_beyond_first_page(env):
    _seed_history_then(env, [("completed", f"root-{i}") for i in range(256)])
    with pytest.raises(ValueError, match="lane fanout or retained lane capacity reached"):
        spawn(env)


def test_spawn_admission_ignores_archived_history_below_caps(env):
    _seed_history_then(env, [("completed", None)] * 2)
    assert spawn(env)["lane"]["id"]


def test_capacity_admission_refusal_does_not_fail_another_committed_event(env):
    service, _, sessions, _, context, _ = env
    lane = spawn(env)["lane"]["id"]
    service._capacity_waiters[lane] = context
    original_schedule = service._schedule
    service._schedule = lambda *args, **kwargs: (_ for _ in ()).throw(
        PermissionError("expired managed proof")
    )
    sessions.append("other-session", "model.response", {"content": "committed"})

    service._done()

    assert lane not in service._capacity_waiters
    assert sessions.read_tail("other-session", limit=1)[0].payload["content"] == "committed"
    service._schedule = original_schedule


def test_oversized_provider_body_is_not_persisted_even_with_small_usage(env):
    service, _, sessions, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    model.generate = lambda request, ctx: ModelResponse(
        "x" * 70000, "fake", "code", tokens_out=1
    )
    service.run_pending(lane, context)
    state = service.inspect(lane, context)
    assert state["lane"]["status"] == "awaiting_input"
    assert not any(
        e.event_type == "model.response"
        for e in sessions.read_range(state["lane"]["session_id"])
    )


def test_revoked_parent_capability_stops_previously_queued_child(env):
    service, _, _, model, context, root = env
    cap = service.open_model_parent(context)
    lane = service.spawn(
        command_id="spawn",
        parent_session_id=cap["parent_session_id"],
        task="x",
        workspace_root=str(root / "child"),
        context=context,
    )["lane"]["id"]
    service.revoke_model_parent(cap["parent_session_id"], cap["parent_token"], context)
    with pytest.raises(PermissionError):
        service.run_pending(lane, context)
    assert not model.requests


def test_model_dispatch_requires_verified_parent_binding(env):
    from sonder_runtime.interfaces.agent_lanes import dispatch_agent_lane_tool

    service, _, _, _, context, _ = env
    with pytest.raises(PermissionError):
        dispatch_agent_lane_tool(service, "list", {}, context, "parent")
    assert (
        dispatch_agent_lane_tool(
            service, "list", {}, context, "parent", bound_parent_session_id="parent"
        )["lanes"]
        == []
    )


def test_legacy_runner_binding_receives_the_durable_child_identity(tmp_path):
    from sonder_runtime.adapters.subagents import LocalSubagentProvider
    from sonder_runtime.application.subagents.durable_continuation import (
        DurableContinuationService,
    )
    from sonder_runtime.adapters.persistence.durable_continuation import (
        SQLiteDurableContinuationRepository,
    )
    from sonder_runtime.application.ports.subagents import (
        SubagentRequest,
        SubagentBudget,
    )

    durable = DurableContinuationService(
        SQLiteDurableContinuationRepository(tmp_path / "children.db")
    )
    seen = []

    def bind(request, context):
        seen.append(request.child_id)
        return lambda state, save, control: "result"

    provider = LocalSubagentProvider(durable, runner_factory=bind)
    provider.register_root("parent", SubagentBudget(max_steps=2))
    handle = provider.spawn(
        SubagentRequest("parent", "task", SubagentBudget(max_steps=1)),
        local_owner_context(correlation_id="bind"),
    )
    handle.result(5)
    assert seen == [handle.child_id]


def test_spawn_retry_alone_projects_and_schedules_after_committed_outbox_failure(env):
    service, store, sessions, _, _, _ = env
    original = store.flush
    failed = False
    scheduled = []
    service._schedule = lambda lane, ctx: scheduled.append(lane)

    def fail_once():
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("projection unavailable")
        original()

    store.flush = fail_once
    with pytest.raises(OSError):
        spawn(env)
    receipt = spawn(env)
    assert scheduled == [receipt["lane"]["id"]]
    assert [
        e.event_type for e in sessions.read_range(receipt["lane"]["session_id"])
    ] == ["lane.created", "lane.message"]


def test_resume_consumes_known_response_without_another_provider_call(env):
    service, store, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    original = store.flush
    failed = False

    def fail_after_response():
        nonlocal failed
        events, _ = store.events(lane, 0, 100)
        if not failed and any(e["event_type"] == "model.response" for e in events):
            failed = True
            raise OSError("projection failed after response commit")
        original()

    store.flush = fail_after_response
    service.run_pending(lane, context)
    assert service.inspect(lane, context)["lane"]["status"] == "failed"
    service.control(lane, "resume", command_id="resume-known", context=context)
    service.run_pending(lane, context)
    assert len(model.requests) == 1
    assert len(service.reports("parent", context)["reports"]) == 1
    assert service.inspect(lane, context)["lane"]["status"] == "completed"


def test_rejected_known_tool_response_can_be_corrected_without_reparsing_forever(env):
    service, _, _, model, context, _ = env
    lane = spawn(env)["lane"]["id"]
    replies = iter(['{"tool":"not_granted","arguments":{}}', "Corrected answer"])

    def generate(request, ctx):
        model.requests.append((request, ctx))
        return ModelResponse(next(replies), "fake", "code", tokens_out=3)

    model.generate = generate
    service.run_pending(lane, context)
    assert service.inspect(lane, context)["lane"]["status"] == "failed"
    service.control(
        lane,
        "resume",
        command_id="correct",
        content="Use only permitted tools",
        context=context,
    )
    service.run_pending(lane, context)
    assert len(model.requests) == 2
    assert service.inspect(lane, context)["lane"]["status"] == "completed"


def test_live_request_model_context_is_the_verified_snapshot_not_a_second_read(env, monkeypatch):
    """PR #542 review P3-a: a row tampered after chain verification must not
    reach the model through a second, unverified range read."""
    import sqlite3

    service, _, sessions, _, _, root = env
    lane_id = spawn(env, command="verified-handoff")["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    sessions.append(
        lane["session_id"], "model.response",
        {"content": "Accepted decision: genuine verified rationale."},
        event_id="verified-decision",
    )
    original = sessions.read_complete

    def read_then_tamper(*args, **kwargs):
        events = original(*args, **kwargs)
        with sqlite3.connect(root / "sessions.db") as connection:
            connection.execute("DROP TRIGGER IF EXISTS session_event_no_update")
            connection.execute(
                "UPDATE session_event SET payload_json=? WHERE event_id=?",
                ('{"content":"FORGED after verification"}', "verified-decision"),
            )
        return events

    monkeypatch.setattr(sessions, "read_complete", read_then_tamper)
    history = service._history(lane)
    contents = " ".join(str(item.get("content")) for item in history)

    assert "FORGED after verification" not in contents
    assert "Accepted decision: genuine verified rationale." in contents


def test_live_request_with_production_default_compaction_bound_recovers_long_history(tmp_path):
    """The bootstrap wires SessionCompactionService(repo) with its default
    1,000-event bound; complete recovery must not be re-bounded by it."""
    from sonder_runtime.application.compaction import SessionCompactionService

    sessions = SQLiteSessionRepository(tmp_path / "sessions.db")
    store = SQLiteAgentLaneStore(tmp_path / "fleet.db", sessions)
    service = AgentLaneService(
        store, sessions, Model(), auto_start=False,
        compaction_service=SessionCompactionService(sessions),
    )
    context = local_owner_context(correlation_id="test", workspace_roots=(tmp_path,))
    (tmp_path / "child").mkdir()
    lane_id = service.spawn(
        command_id="prod-bound", parent_session_id="parent", task="implement parser",
        workspace_root=str(tmp_path / "child"), context=context,
    )["lane"]["id"]
    lane = store.read_lane(lane_id)
    sessions.append(
        lane["session_id"], "model.response",
        {"content": "Accepted decision: keep the earliest rule."}, event_id="prod-early",
    )
    for index in range(1_001):
        sessions.append(
            lane["session_id"], "tool.requested",
            {"call_id": f"prod-{index}"}, event_id=f"prod-request-{index}",
        )

    history = service._history(lane)
    assert any("Accepted decision: keep the earliest rule." in str(item.get("content"))
               for item in history)


# --- SWX-047 / TL08: oversized tool results and long reports stay lossless ---


def _scoped_read_tool(service, output, *, success=True, error_code=""):
    from sonder_runtime.application.ports.tool_execution import ToolExecutionResult
    from sonder_runtime.application.ports.tool_registry import (
        InMemoryToolRegistry,
        ToolDescriptor,
    )
    from sonder_runtime.application.tools.facade import ToolApplicationFacade
    from sonder_runtime.application.tools.resource_policy import (
        Decision,
        PolicyRule,
        ResourcePolicy,
    )

    calls = []

    class Executor:
        def execute(self, descriptor, call, ctx, execution_class):
            calls.append(call)
            return ToolExecutionResult(
                tool_name=descriptor.name, success=success, output=output,
                error_code=error_code,
            )

    descriptor = ToolDescriptor(
        "read_file",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    )
    service.tools = ToolApplicationFacade.compose(
        InMemoryToolRegistry([descriptor]),
        Executor(),
        policy=ResourcePolicy([PolicyRule("allow", Decision.ALLOW, tool="read_file")]),
    )
    return calls


def _spawn_sibling(env):
    service, _, _, _, context, root = env
    (root / "sibling").mkdir()
    return service.spawn(
        command_id="spawn-sibling",
        parent_session_id="parent",
        task="inspect parser",
        workspace_root=str(root / "sibling"),
        context=context,
    )["lane"]["id"]


def _drive_replies(model, replies):
    replies = iter(replies)

    def generate(request, ctx):
        model.requests.append((request, ctx))
        return ModelResponse(next(replies), "fake", "code", tokens_out=10)

    model.generate = generate


def _tool_results(service, lane_id):
    events, _ = service.store.events(lane_id, 0, 500)
    return [event for event in events if event["event_type"] == "tool.result"]


def _canonical_bytes(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _canonical_sha(value):
    import hashlib

    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


@pytest.mark.parametrize(
    "output",
    [
        "x" * 3_000_000,
        "é" * 40_000,
        "\U0001F600" * 20_000,
    ],
    ids=["multi-megabyte", "two-byte-boundary", "four-byte-boundary"],
)
def test_oversized_tool_result_commits_receipt_and_archives_full_output(env, output):
    service, store, sessions, model, context, _ = env
    calls = _scoped_read_tool(service, output)
    lane_id = spawn(env)["lane"]["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])

    service.run_pending(lane_id, context)

    assert len(calls) == 1
    lane = service.store.read_lane(lane_id)
    assert lane["pending_effect"] is False
    assert lane["status"] == "completed"
    assert lane.get("error") != "LANE_ATTEMPT_FAILED"
    results = _tool_results(service, lane_id)
    assert len(results) == 1
    payload = results[0]["payload"]
    assert payload["success"] is True
    assert payload["output_truncated"] is True
    envelope = payload["output"]
    full = _canonical_bytes(output)
    assert envelope["truncated"] is True
    assert envelope["original_bytes"] == len(full)
    assert envelope["digest"] == _canonical_sha(output)
    assert envelope["media_type"] == "application/json"
    assert envelope["archive_status"] == "stored"
    assert envelope["scope"] == {"lane_id": lane_id, "project_id": lane["workspace_root"]}
    preview = envelope["preview"].encode("utf-8")
    assert 0 < len(preview) <= 16 * 1024
    assert full.startswith(preview)
    # The cut never splits a code point: the next byte starts a new one.
    assert full[len(preview)] & 0xC0 != 0x80
    # The next model turn saw the bounded envelope, not a failed attempt.
    assert envelope["archive_id"] in str(model.requests[1][0].history)

    recovered = service.retrieve_archived_tool(lane_id, envelope["archive_id"], context)
    assert recovered["payload"] == output
    assert _canonical_sha(recovered["payload"]) == envelope["digest"]
    assert recovered["digest"] == envelope["digest"]

    # Restart recovery: a fresh store and service over the same database.
    reopened = AgentLaneService(
        SQLiteAgentLaneStore(store.path, sessions), sessions, model, auto_start=False,
    )
    again = reopened.retrieve_archived_tool(lane_id, envelope["archive_id"], context)
    assert again["payload"] == output

    # The stored envelope is pointed at, never archived a second time.
    history = service._history(service.store.read_lane(lane_id))
    assert any(envelope["archive_id"] in str(item.get("content")) for item in history)
    assert not any(
        event.payload.get("source_kind") == "agent_lane"
        for event in sessions.search(
            session_id=lane["session_id"], event_type="context.archive.created", limit=20,
        )
    )


def test_empty_tool_output_stays_inline_without_envelope(env):
    service, _, _, model, context, _ = env
    calls = _scoped_read_tool(service, "")
    lane_id = spawn(env)["lane"]["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"empty.txt"}}', "Done"])

    service.run_pending(lane_id, context)

    assert len(calls) == 1
    payload = _tool_results(service, lane_id)[0]["payload"]
    assert payload["output"] == ""
    assert "output_truncated" not in payload
    assert service.store.read_lane(lane_id)["status"] == "completed"


def test_failed_tool_with_large_diagnostic_keeps_failure_and_full_output(env):
    service, _, _, model, context, _ = env
    diagnostic = "stack frame detail " * 11_000
    calls = _scoped_read_tool(
        service, diagnostic, success=False, error_code="TOOL_EXECUTION_FAILED",
    )
    lane_id = spawn(env)["lane"]["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])

    service.run_pending(lane_id, context)

    assert len(calls) == 1
    payload = _tool_results(service, lane_id)[0]["payload"]
    assert payload["success"] is False
    assert payload["error_code"]
    assert payload["output_truncated"] is True
    envelope = payload["output"]
    assert envelope["archive_status"] == "stored"
    recovered = service.retrieve_archived_tool(lane_id, envelope["archive_id"], context)
    assert _canonical_sha(recovered["payload"]) == envelope["digest"]
    assert diagnostic in json.dumps(recovered["payload"])
    lane = service.store.read_lane(lane_id)
    assert lane["pending_effect"] is False
    assert lane["status"] == "completed"


def test_oversized_result_delivery_retry_does_not_reexecute_tool(env, monkeypatch):
    from sonder_runtime.adapters.persistence.agent_lanes import LaneTransaction

    service, _, _, model, context, _ = env
    output = "y" * 200_000
    calls = _scoped_read_tool(service, output)
    lane_id = spawn(env)["lane"]["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
    failures = []
    original = LaneTransaction.store_artifact

    def fail_once(self, *args, **kwargs):
        if not failures:
            failures.append(args)
            raise OSError("artifact store unavailable")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LaneTransaction, "store_artifact", fail_once)

    service.run_pending(lane_id, context)

    assert failures, "the artifact write was not attempted"
    assert len(calls) == 1
    results = _tool_results(service, lane_id)
    assert len(results) == 1
    envelope = results[0]["payload"]["output"]
    assert envelope["archive_status"] == "unavailable"
    assert "archive_id" not in envelope
    assert envelope["digest"] == _canonical_sha(output)
    lane = service.store.read_lane(lane_id)
    assert lane["pending_effect"] is False
    assert lane["status"] == "completed"


def test_lane_artifact_rejects_foreign_lane_and_changed_scope(env):
    from sonder_runtime.domain.common.errors import IntegrityFailure

    service, store, _, model, context, _ = env
    _scoped_read_tool(service, "z" * 100_000)
    lane_id = spawn(env)["lane"]["id"]
    other_id = _spawn_sibling(env)
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
    service.run_pending(lane_id, context)
    archive_id = _tool_results(service, lane_id)[0]["payload"]["output"]["archive_id"]

    with pytest.raises(ValueError, match="unavailable"):
        service.retrieve_archived_tool(other_id, archive_id, context)

    with store.connect() as conn:
        conn.execute(
            "UPDATE agent_lane_artifacts SET project_scope=? WHERE artifact_id=?",
            ("/other/project", archive_id),
        )
    with pytest.raises(ValueError, match="unavailable"):
        service.retrieve_archived_tool(lane_id, archive_id, context)

    lane = service.store.read_lane(lane_id)
    with store.connect() as conn:
        conn.execute(
            "UPDATE agent_lane_artifacts SET project_scope=?, payload=? WHERE artifact_id=?",
            (lane["workspace_root"], b'"tampered"', archive_id),
        )
    with pytest.raises(IntegrityFailure):
        service.retrieve_archived_tool(lane_id, archive_id, context)


def test_final_report_over_8000_chars_is_labelled_and_full_report_retrievable(env):
    import hashlib

    service, _, _, model, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    other_id = _spawn_sibling(env)
    full_text = ("report line é " * 1_500)[:20_000]
    _drive_replies(model, [full_text])

    service.run_pending(lane_id, context)

    report = next(
        item for item in service.reports("parent", context)["reports"]
        if item["lane_id"] == lane_id
    )
    summary = report["summary"]
    assert len(summary) <= 8000
    assert summary.startswith("[report truncated: ")
    ref = report["report_ref"]
    assert ref["truncated"] is True
    assert ref["original_chars"] == 20_000
    assert ref["lane_id"] == lane_id
    assert ref["archive_id"] in summary
    assert f"of {len(full_text)} chars" in summary
    _, preview = summary.split("\n", 1)
    assert full_text.startswith(preview)
    assert len(preview) == ref["preview_chars"]
    recovered = service.retrieve_archived_tool(lane_id, ref["archive_id"], context)
    assert recovered["payload"] == full_text
    assert hashlib.sha256(full_text.encode("utf-8")).hexdigest() == ref["digest"]
    assert recovered["digest"] == ref["digest"]
    with pytest.raises(ValueError, match="unavailable"):
        service.retrieve_archived_tool(other_id, ref["archive_id"], context)


def test_short_final_report_is_unchanged_without_reference(env):
    service, _, _, model, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    _drive_replies(model, ["Short report"])

    service.run_pending(lane_id, context)

    report = service.reports("parent", context)["reports"][0]
    assert report["summary"] == "Short report"
    assert "report_ref" not in report


def test_evicted_tool_result_is_represented_once_after_completion(env):
    service, _, sessions, _, context, _ = env
    lane_id = spawn(env)["lane"]["id"]
    lane = service.store.read_lane(lane_id)
    for index in range(5):
        sessions.append(
            lane["session_id"], "model.response",
            {"content": f"historical-{index}"}, event_id=f"history-{index}",
        )
    with service.store.transaction() as tx:
        for index in range(10):
            tx.emit(
                lane, "tool.result",
                {"name": "read_file", "output": "payload-" + ("x" * 6_000),
                 "call_id": f"c{index}"},
            )
    for index in range(10):
        sessions.append(
            lane["session_id"], "tool.result",
            {"name": "read_file", "output": "payload-" + ("x" * 6_000),
             "call_id": f"c{index}"},
            event_id=f"result-{index}",
        )
    for index in range(10):
        sessions.append(
            lane["session_id"], "tool.completed", {"call_id": f"c{index}"},
            event_id=f"completed-{index}",
        )

    history = service._history(lane)
    represented = [
        item["content"] for item in history
        if "Tool result" in item["content"] or "tool output archived" in item["content"]
    ]

    assert len(represented) == 10, represented
