"""Tests for R06 / ag-status-008: bounded ``read_skill`` and read-only ``load_skill``."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import permission_modes as pm
import pytest

from sonder_runtime.adapters.persistence.agent_lanes import SQLiteAgentLaneStore
from sonder_runtime.adapters.persistence.session_repository import (
    SQLiteSessionRepository,
)
from sonder_runtime.adapters.typed_tool_executor import PackagedToolExecutor
from sonder_runtime.application import live_context
from sonder_runtime.application.agents.interactive_lanes import AgentLaneService
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.context_integration import ContextPlanningFacade
from sonder_runtime.application.live_context import LiveAgentContextProducer
from sonder_runtime.application.ports.model_gateway import ModelResponse
from sonder_runtime.application.ports.model_target import ResolvedModelRoute
from sonder_runtime.application.tools.facade import ReceiptStore, ToolApplicationFacade
from sonder_runtime.application.tools.gateway_contract import (
    ToolGatewayRequest,
    ToolPermission,
    ToolScope,
)
from sonder_runtime.bootstrap import native_mcp, typed_tools
from sonder_runtime.domain.common.errors import InvalidInput


def _write_skill(root: Path, folder: str, name: str, description: str, body: str) -> Path:
    skill_dir = root / folder
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}",
        encoding="utf-8",
    )
    return skill_file


def _compose_tools() -> ToolApplicationFacade:
    return ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        PackagedToolExecutor(),
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
    )


def _skill_request(workspace: Path, arguments: dict[str, object]) -> ToolGatewayRequest:
    descriptor = typed_tools.typed_tool_registry().require("load_skill")
    effects = frozenset(effect.name.lower() for effect in descriptor.effects)
    return ToolGatewayRequest(
        request_id="req-load-skill",
        tool_name="load_skill",
        arguments=arguments,
        scope=ToolScope(
            principal_id="local-owner",
            workspace_roots=(str(workspace),),
            allowed_effects=effects,
            source="worker",
        ),
        permission=ToolPermission(effects),
        execution_world="local",
    )


class _TurnModel:
    """Two-turn deterministic model: calls ``load_skill`` on turn 1, finishes on turn 2."""

    def __init__(self, skill_name: str) -> None:
        self.skill_name = skill_name
        self.requests = []

    def resolve_route(self, request, context):
        del context
        return ResolvedModelRoute(
            "fake",
            "fake-model",
            request.tier,
            request.tier,
            False,
            "fake-tokenizer",
            "fake-template",
            self,
        )

    def generate(self, request, context):
        del context
        self.requests.append(request)
        if len(self.requests) == 1:
            payload = json.dumps({"tool": "load_skill", "arguments": {"name": self.skill_name}})
            return ModelResponse(payload, "fake-model", request.tier, tokens_out=8)
        return ModelResponse("loaded-and-done", "fake-model", request.tier, tokens_out=4)


def test_load_skill_is_registered_read_only_and_safe():
    typed_registry = typed_tools.typed_tool_registry()
    native_registry = native_mcp.native_tool_registry()

    typed_desc = typed_registry.get("load_skill")
    native_desc = native_registry.get("load_skill")
    assert typed_desc is not None
    assert native_desc is not None
    assert typed_desc.traits.is_read_only
    assert native_desc.traits.is_read_only
    assert pm.risk_of("load_skill") == "safe"
    assert "load_skill" in typed_tools.SKILL_TOOLS
    assert "load_skill" in typed_tools.TYPED_TOOLS


def test_agent_turn_sees_skill_catalog_calls_load_skill_and_gets_body(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("PROJECT RULE: keep edits minimal", encoding="utf-8")
    secret_body = "STEP 1: run canary smoke check before rollout.\nSTEP 2: verify digest."
    _write_skill(project, "rollout", "rollout", "Canary rollout procedure", secret_body)

    configured = tmp_path / "configured_skills"
    configured.mkdir()
    _write_skill(
        configured,
        "audit",
        "audit",
        "Configured audit checklist",
        "AUDIT BODY: verify provenance chain.",
    )

    sessions = SQLiteSessionRepository(tmp_path / "sessions.db")
    store = SQLiteAgentLaneStore(tmp_path / "lanes.db", sessions)
    producer = LiveAgentContextProducer(skill_roots={"configured": (configured,)})
    planner = ContextPlanningFacade()
    tools = _compose_tools()
    model = _TurnModel("audit")

    service = AgentLaneService(
        store,
        sessions,
        model,
        tools,
        auto_start=False,
        context_planning=planner,
        live_context=producer,
    )
    assert "load_skill" in service.allowed_tools

    context = local_owner_context(correlation_id="skill-turn", workspace_roots=(tmp_path,))
    lane_id = service.spawn(
        command_id="spawn-skill-turn",
        parent_session_id="parent",
        task="follow the rollout skill",
        workspace_root=str(project),
        context=context,
    )["lane"]["id"]

    service.run_pending(lane_id, context)

    assert len(model.requests) == 2
    first_turn, second_turn = model.requests
    assert "rollout: Canary rollout procedure [project]" in first_turn.system
    assert "audit: Configured audit checklist [configured]" in first_turn.system
    assert '"load_skill"' in first_turn.system
    assert secret_body not in first_turn.system

    history_blob = "\n".join(str(item.get("content", "")) for item in second_turn.history)
    # ``audit`` exists only in the lane producer's configured roots, so this
    # arrives only if the tool resolved the lane-bound producer.
    assert "AUDIT BODY: verify provenance chain." in history_blob
    assert "SKILL_NOT_FOUND" not in history_blob
    assert secret_body not in history_blob
    assert store.read_lane(lane_id)["status"] == "completed"

    # Configured skill is also readable via the lane's producer.
    loaded_configured = producer.read_skill(project, "audit")
    assert "AUDIT BODY: verify provenance chain." in loaded_configured


def test_unknown_skill_names_are_rejected(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _write_skill(project, "known", "known", "Known skill", "KNOWN BODY")

    producer = LiveAgentContextProducer()
    with pytest.raises(KeyError, match="unknown skill"):
        producer.read_skill(project, "missing")
    with pytest.raises(KeyError, match="unknown skill"):
        producer.read_skill(project, "../known")

    tools = _compose_tools()
    for bad_name in ("missing", "../known"):
        receipt = tools.execute(_skill_request(project, {"name": bad_name}))
        assert receipt.success is False
        assert receipt.error_code == "SKILL_NOT_FOUND"
        body = json.loads(receipt.output)
        assert body["ok"] is False
        assert body["error_code"] == "SKILL_NOT_FOUND"


def _link_dir_or_file(outside_dir: Path, outside_file: Path, project: Path) -> str:
    """Create a real symlink or Windows directory junction escaping ``project``."""
    link_dir = project / "escaped_dir"
    try:
        link_dir.symlink_to(outside_dir, target_is_directory=True)
        return "symlink_dir"
    except (OSError, NotImplementedError):
        pass
    link_file_dir = project / "escaped_file"
    link_file_dir.mkdir(exist_ok=True)
    link_file = link_file_dir / "SKILL.md"
    try:
        link_file.symlink_to(outside_file)
        return "symlink_file"
    except (OSError, NotImplementedError):
        link_file_dir.rmdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside_dir), str(link_dir))
        return "junction_dir"
    pytest.skip("neither symlinks nor junctions are supported on this host")


def test_symlink_and_junction_escapes_are_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_skill_dir = outside / "escaped"
    outside_file = _write_skill(
        outside,
        "escaped",
        "escaped",
        "Outside skill",
        "OUTSIDE SECRET BODY",
    )

    project = tmp_path / "project"
    project.mkdir()
    _write_skill(project, "safe", "safe", "Safe skill", "SAFE BODY")

    kind = _link_dir_or_file(outside_skill_dir, outside_file, project)
    assert kind in {"symlink_dir", "symlink_file", "junction_dir"}

    producer = LiveAgentContextProducer()
    with pytest.raises(ValueError, match="untrusted path|must not be a link|incomplete"):
        producer.read_skill(project, "escaped")

    tools = _compose_tools()
    receipt = tools.execute(_skill_request(project, {"name": "escaped"}))
    assert receipt.success is False
    assert receipt.error_code == "UNTRUSTED_SKILL_PATH"
    assert "OUTSIDE SECRET BODY" not in receipt.output


def test_oversized_skill_bodies_are_rejected(tmp_path):
    max_skill_bytes = getattr(live_context, "MAX_SKILL_BYTES", 64 * 1024)
    project = tmp_path / "project"
    project.mkdir()
    _write_skill(
        project,
        "oversized",
        "oversized",
        "Oversized skill",
        "X" * (max_skill_bytes + 1),
    )
    _write_skill(
        project,
        "medium",
        "medium",
        "Medium skill",
        "M" * 256,
    )

    producer = LiveAgentContextProducer()
    with pytest.raises(ValueError, match="exceeds byte limit"):
        producer.read_skill(project, "oversized")
    with pytest.raises(ValueError, match="exceeds byte limit"):
        producer.read_skill(project, "medium", max_bytes=64)

    tools = _compose_tools()
    receipt = tools.execute(_skill_request(project, {"name": "oversized"}))
    assert receipt.success is False
    assert receipt.error_code == "SKILL_TOO_LARGE"

    narrow = tools.execute(_skill_request(project, {"name": "medium", "max_bytes": 64}))
    assert narrow.success is False
    assert narrow.error_code == "SKILL_TOO_LARGE"


def test_native_mcp_serves_load_skill_through_typed_gateway(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sonder_runtime.adapters.security.permission_policy import permission_policy

    monkeypatch.setattr(
        permission_policy,
        "decide_for_caller",
        lambda *_a, **_k: SimpleNamespace(action="allow"),
    )
    project = tmp_path / "project"
    project.mkdir()
    _write_skill(project, "guide", "guide", "Guide skill", "GUIDE CONTENT")

    app = SimpleNamespace(
        config=SimpleNamespace(state=SimpleNamespace(workspace_roots=(str(project),))),
        tools=_compose_tools(),
        tool_executor=None,
    )
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2.0", "capabilities": {"tools": {}}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "load_skill", "arguments": {"name": "guide"}},
        },
    ]
    out = io.StringIO()
    native_mcp.run_native_mcp(
        app,
        input_stream=io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n"),
        output_stream=out,
    )
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    result = responses[1]["result"]
    assert result["isError"] is False
    payload = json.loads(result["output"])
    assert payload["ok"] is True
    assert payload["name"] == "guide"
    assert "GUIDE CONTENT" in payload["content"]


def test_load_skill_has_no_model_supplied_root_argument(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _write_skill(project, "safe", "safe", "Safe skill", "SAFE BODY")
    descriptor = typed_tools.typed_tool_registry().require("load_skill")
    assert "root" not in descriptor.input_schema["properties"]
    try:
        receipt = _compose_tools().execute(
            _skill_request(project, {"name": "safe", "root": str(tmp_path)})
        )
    except InvalidInput:
        return
    assert receipt.success is False
    assert "SAFE BODY" not in receipt.output


def test_refresh_keeps_catalog_when_a_configured_skill_entry_is_linked(tmp_path):
    """The default-on prefix path is not tightened; only load_skill refuses links."""
    outside = tmp_path / "outside"
    _write_skill(outside, "linked", "linked", "Linked skill", "LINKED BODY")
    configured = tmp_path / "configured"
    configured.mkdir()
    _write_skill(configured, "plain", "plain", "Plain skill", "PLAIN BODY")
    try:
        (configured / "linked").symlink_to(outside / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are not supported on this host")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Project rule: keep tests green.\n", encoding="utf-8")

    producer = LiveAgentContextProducer(skill_roots={"configured": (configured,)})
    result = producer.refresh(project)
    assert result.complete is True, result.reason
    with pytest.raises(ValueError, match="untrusted path"):
        producer.read_skill(project, "linked")


def _configured_audit_producer(tmp_path: Path) -> tuple[Path, LiveAgentContextProducer]:
    project = tmp_path / "project"
    project.mkdir()
    configured = tmp_path / "configured_skills"
    configured.mkdir()
    _write_skill(configured, "audit", "audit", "Configured audit checklist", "AUDIT BODY: chain.")
    return project, LiveAgentContextProducer(skill_roots={"configured": (configured,)})


def test_load_skill_uses_the_bound_producer_and_not_a_fresh_one(tmp_path):
    from sonder_runtime.adapters.tool_executor import ToolExecutorAdapter
    from sonder_runtime.application.live_context import (
        bound_live_context,
        current_live_context,
    )

    project, producer = _configured_audit_producer(tmp_path)
    tools = ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        PackagedToolExecutor(ToolExecutorAdapter()),
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
    )
    assert current_live_context() is None
    with bound_live_context(producer):
        assert current_live_context() is producer
        bound = tools.execute(_skill_request(project, {"name": "audit"}))
    assert current_live_context() is None
    assert bound.success is True, (bound.error_code, bound.output)
    assert "AUDIT BODY: chain." in bound.output

    unbound = tools.execute(_skill_request(project, {"name": "audit"}))
    assert unbound.success is False
    assert unbound.error_code == "SKILL_NOT_FOUND"


def test_app_executor_chain_wires_live_context_into_load_skill(tmp_path):
    from sonder_runtime.bootstrap import app as bootstrap_app

    project, producer = _configured_audit_producer(tmp_path)
    tools = ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        bootstrap_app._debug_executor_chain(None, None, live_context=lambda: producer),
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
    )
    receipt = tools.execute(_skill_request(project, {"name": "audit"}))
    assert receipt.success is True, (receipt.error_code, receipt.output)
    assert "AUDIT BODY: chain." in receipt.output

    bare = ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        bootstrap_app._debug_executor_chain(None, None),
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
    )
    assert bare.execute(_skill_request(project, {"name": "audit"})).error_code == "SKILL_NOT_FOUND"
