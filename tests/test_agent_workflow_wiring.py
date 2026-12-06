"""R30 wiring contracts: agent_workflow tool, HTTP route, and hypothesis fan-in."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sonder_runtime.adapters.persistence.durable_continuation import (
    SQLiteDurableContinuationRepository,
)
from sonder_runtime.adapters.filesystem.file_ops import _reject_network_path
from sonder_runtime.adapters.subagents import LocalSubagentProvider
from sonder_runtime.application.agents.delegation_service import DelegationService
from sonder_runtime.application.agents.lineage_delegation import WorkspaceAssignment
from sonder_runtime.application.agents.workflow_integration import (
    AgentWorkflowService,
    AgentWorkflowStatus,
)
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.subagents import SubagentBudget
from sonder_runtime.application.subagents.durable_continuation import (
    DurableContinuationService,
)
from sonder_runtime.application.worker_registry.continuation import (
    ContinuationWorkerRegistry,
)
from sonder_runtime.domain.agents.roles import AgentRole
from sonder_runtime.domain.common.errors import Conflict, InvalidInput, NotFound
from sonder_runtime.interfaces.http.facades import account_routes


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compose_durable_workflow(
    tmp_path: Path,
    *,
    fail_first: bool = False,
    step_delay: float = 0.0,
    block_role: str = "",
) -> tuple[
    SQLiteDurableContinuationRepository,
    ContinuationWorkerRegistry,
    DelegationService,
    AgentWorkflowService,
    Path,
    list[tuple[str, str, str]],
]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "workflow_children.sqlite"
    repository = SQLiteDurableContinuationRepository(db_path)
    continuation = DurableContinuationService(repository)
    registry = ContinuationWorkerRegistry(
        repository,
        owner_nonce=continuation.owner_nonce,
        owner_pid=continuation.owner_pid,
        owner_host=continuation.owner_host,
        mutation_lock=continuation.mutation_lock,
    )
    host_budget = SubagentBudget(
        max_children=8,
        max_depth=2,
        max_concurrency=2,
        max_steps=96,
        max_output_tokens=24_000,
        max_wall_seconds=2_400,
    )
    observed_calls: list[tuple[str, str, str]] = []

    def runner_factory(request: Any, _context: Any) -> Any:
        role = dict(request.metadata).get("role", "")
        child_id = str(request.child_id or "")

        def runner(_state: Any, save: Any, _control: Any) -> str:
            observed_calls.append((child_id, role, request.prompt))
            save({"step": 1, "role": role})
            if block_role and role == block_role:
                deadline = time.monotonic() + 30.0
                while not _control.cancelled and time.monotonic() < deadline:
                    time.sleep(0.02)
                raise RuntimeError("blocked step observed cancellation")
            if step_delay:
                time.sleep(step_delay)
            if fail_first and role == "architect":
                raise RuntimeError("planner failed intentionally")
            if ":hyp:1" in child_id:
                return '{"assumptions":["bounded memory"],"suggested_actions":["use tuple index"]}'
            if ":hyp:2" in child_id:
                save({"step": 2, "role": role})
                return '{"assumptions":["linear scan"],"suggested_actions":["scan items"]}'
            if role == "architect":
                return "PLAN: update module.py with bounded index."
            if role == "editor":
                return (
                    "CODER_PRIVATE_RATIONALE: shortcut looks fine.\n"
                    "```diff\n--- a/module.py\n+++ b/module.py\n@@ -1 +1 @@\n-return 0\n+return 1\n```"
                )
            if role == "reviewer":
                return "REVIEW PASS: diff matches spec and evidence."
            return f"{role} completed"

        return runner

    provider = LocalSubagentProvider(continuation, runner_factory=runner_factory)
    delegation = DelegationService(
        provider,
        worker_registry=registry,
        host_root_budget=host_budget,
        register_host_root=lambda root_id, budget, owner_id: provider.register_root(
            root_id, budget, owner_id=owner_id,
        ),
    )
    workflow = AgentWorkflowService(delegation, path_guard=_reject_network_path)
    return repository, registry, delegation, workflow, repo_root, observed_calls


def test_agent_workflow_service_drives_planner_coder_reviewer_with_hypotheses(
    tmp_path: Path,
) -> None:
    _repo, _registry, delegation, workflow, repo_root, observed = _compose_durable_workflow(
        tmp_path
    )
    context = local_owner_context(
        correlation_id="wf-corr-1",
        workspace_roots=(repo_root,),
    )
    workspace = WorkspaceAssignment((str(repo_root),), ())

    dispatch_proposal_calls = 0
    fan_in_calls = 0
    orig_dispatch_proposal = delegation.dispatch_proposal
    orig_fan_in = delegation.fan_in_hypotheses

    def spy_dispatch_proposal(*args: Any, **kwargs: Any) -> Any:
        nonlocal dispatch_proposal_calls
        dispatch_proposal_calls += 1
        return orig_dispatch_proposal(*args, **kwargs)

    def spy_fan_in(*args: Any, **kwargs: Any) -> Any:
        nonlocal fan_in_calls
        fan_in_calls += 1
        return orig_fan_in(*args, **kwargs)

    delegation.dispatch_proposal = spy_dispatch_proposal  # type: ignore[method-assign]
    delegation.fan_in_hypotheses = spy_fan_in  # type: ignore[method-assign]

    def host_verifier(_record: Any, result: Any) -> str:
        return _sha256("verified:" + result.output)

    outcome = workflow.run(
        workflow_id="wf-r30",
        prompt="Implement return 1 in module.py.",
        workspace=workspace,
        context=context,
        roles=("planner", "coder", "reviewer"),
        hypotheses=(
            "evaluate bounded tuple index approach",
            "evaluate linear scan fallback approach",
        ),
        verify_artifact=host_verifier,
        step_verifier=lambda role, _res: (
            (f"{role.value}:verified",),
            ("module.py",) if role is AgentRole.EDITOR else (),
        ),
    )

    assert outcome.state.status is AgentWorkflowStatus.SUCCEEDED
    assert outcome.state.roles == (
        AgentRole.ARCHITECT,
        AgentRole.EDITOR,
        AgentRole.REVIEWER,
    )
    assert tuple(step.role for step in outcome.state.results) == (
        AgentRole.ARCHITECT,
        AgentRole.EDITOR,
        AgentRole.REVIEWER,
    )
    assert dispatch_proposal_calls == 1
    assert fan_in_calls == 1
    assert outcome.hypothesis_outcome is not None
    decision = outcome.hypothesis_outcome.decision
    assert decision.winning_child_id == "wf-r30:hyp:1"
    assert decision.ranking == ("wf-r30:hyp:1", "wf-r30:hyp:2")
    assert decision.reason == "host-verified artifact evidence"
    assert all(item.conclusion == "supported" for item in decision.results)

    prompts_by_role = {role: prompt for child_id, role, prompt in observed if ":hyp:" not in child_id}
    # Coder gets the planner plan + bounded hypothesis digest/winner metadata, never raw child JSON.
    assert "PLAN: update module.py" in prompts_by_role["editor"]
    assert "wf-r30:hyp:1" in prompts_by_role["editor"]
    assert "use tuple index" not in prompts_by_role["editor"]
    # Reviewer gets scoped spec + diff + artifacts + test evidence, never coder rationale.
    assert "Implement return 1 in module.py." in prompts_by_role["reviewer"]
    assert "+return 1" in prompts_by_role["reviewer"]
    assert "module.py" in prompts_by_role["reviewer"]
    assert "editor:verified" in prompts_by_role["reviewer"]
    assert "CODER_PRIVATE_RATIONALE" not in prompts_by_role["reviewer"]


def test_agent_workflow_default_ships_without_speculative_proposals_and_fails_closed(
    tmp_path: Path,
) -> None:
    _repo, _registry, _delegation, workflow, repo_root, observed = _compose_durable_workflow(
        tmp_path / "default"
    )
    context = local_owner_context(
        correlation_id="wf-default",
        workspace_roots=(repo_root,),
    )
    workspace = WorkspaceAssignment((str(repo_root),), ())

    plain = workflow.run(
        workflow_id="wf-plain",
        prompt="Plan, code, and review cleanly.",
        workspace=workspace,
        context=context,
        roles=("planner", "coder", "reviewer"),
    )
    assert plain.state.status is AgentWorkflowStatus.SUCCEEDED
    assert plain.hypothesis_outcome is None
    assert [child_id for child_id, _, _ in observed] == [
        "wf-plain:1:architect",
        "wf-plain:2:editor",
        "wf-plain:3:reviewer",
    ]

    # Without an independent host verifier, fan_in_hypotheses runs and leaves conclusions unresolved.
    unverified_ctx = local_owner_context(
        correlation_id="wf-unverified",
        workspace_roots=(repo_root,),
    )
    unverified = workflow.run(
        workflow_id="wf-unverified",
        prompt="Compare two ideas without host verifier.",
        workspace=workspace,
        context=unverified_ctx,
        roles=("planner", "coder", "reviewer"),
        hypotheses=("first hypothesis path", "second hypothesis path"),
    )
    assert unverified.state.status is AgentWorkflowStatus.SUCCEEDED
    assert unverified.hypothesis_outcome is not None
    assert unverified.hypothesis_outcome.decision.winning_child_id is None
    assert all(
        item.conclusion == "unresolved"
        for item in unverified.hypothesis_outcome.decision.results
    )

    # A failing planner halts immediately without running hypotheses, coder, or reviewer.
    _, _, _, failing_workflow, fail_root, fail_observed = _compose_durable_workflow(
        tmp_path / "failing",
        fail_first=True,
    )
    fail_ctx = local_owner_context(
        correlation_id="wf-fail",
        workspace_roots=(fail_root,),
    )
    failed = failing_workflow.run(
        workflow_id="wf-fail",
        prompt="Trigger planner failure.",
        workspace=WorkspaceAssignment((str(fail_root),), ()),
        context=fail_ctx,
        roles=("planner", "coder", "reviewer"),
        hypotheses=("alpha hypothesis", "beta hypothesis"),
    )
    assert failed.state.status is AgentWorkflowStatus.FAILED
    assert failed.hypothesis_outcome is None
    assert [child_id for child_id, _, _ in fail_observed] == ["wf-fail:1:architect"]


def test_agent_workflow_step_timeout_cancels_child_and_no_later_role_runs(
    tmp_path: Path,
) -> None:
    repository, _registry, _delegation, workflow, repo_root, observed = _compose_durable_workflow(
        tmp_path, block_role="editor",
    )
    context = local_owner_context(
        correlation_id="wf-timeout",
        workspace_roots=(repo_root,),
        timeout_seconds=60.0,
    )
    outcome = workflow.run(
        workflow_id="wf-timeout",
        prompt="Block the coder past its step timeout.",
        workspace=WorkspaceAssignment((str(repo_root),), (str(repo_root),)),
        context=context,
        roles=("planner", "coder", "reviewer"),
        step_timeout=0.5,
    )
    assert outcome.state.status is AgentWorkflowStatus.FAILED
    assert [role for _child, role, _prompt in observed] == ["architect", "editor"]
    assert tuple(step.role for step in outcome.state.results) == (
        AgentRole.ARCHITECT,
        AgentRole.EDITOR,
    )
    record = repository.get("wf-timeout:2:editor")
    assert record is not None
    assert record.cancellation_requested is True
    assert "timed out" in (record.cancellation_reason or "")


def test_agent_workflow_http_route_honours_timeout_under_short_lifecycle_deadline(
    tmp_path: Path,
) -> None:
    from sonder_runtime.interfaces.http.facades import agent_workflow_routes

    _repo, _registry, _delegation, workflow, repo_root, observed = _compose_durable_workflow(
        tmp_path, step_delay=0.4,
    )
    app = SimpleNamespace(agent_workflow_service=lambda: workflow)
    sent: list[tuple[int, dict[str, Any]]] = []

    class _Handler:
        def _correlation(self) -> str:
            return "http-corr-deadline"

        def _send_auth_error(self) -> None:
            sent.append((401, {}))

        def _send_json_payload(
            self, payload: dict[str, Any], status: int = 200, headers: Any = None
        ) -> None:
            del headers
            sent.append((status, payload))

    class _Policy:
        def allow_action(self) -> str:
            return "allow"

        def decide_for_caller(self, _tool: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(action="allow", reason="")

        def forget_spent_approval(self) -> None:
            return None

    serve_mod = SimpleNamespace(
        _serve_logger=SimpleNamespace(exception=lambda *a, **k: None),
        _admin_authorized=lambda _ctx: True,
        # Production's lifecycle context carries a short operation deadline.
        _http_debug_context=lambda _ctx, corr: local_owner_context(
            correlation_id=corr,
            source="http",
            workspace_roots=(repo_root,),
            timeout_seconds=0.3,
        ),
        permission_policy=_Policy(),
    )

    def envelope(code: str, message: str, corr: str, *, retryable: bool = False) -> dict[str, Any]:
        return {"error": {"code": code, "message": message, "correlation_id": corr}}

    agent_workflow_routes.handle_agent_workflow(
        _Handler(),
        serve_mod,
        {
            "prompt": "Run three slow steps under a short lifecycle deadline.",
            "roles": ["planner", "coder", "reviewer"],
            "workflow_id": "http-deadline",
            "timeout_seconds": 30,
        },
        {"authorized": True},
        default_app_fn=lambda: app,
        error_envelope_fn=envelope,
    )
    assert sent[-1][0] == 200, sent[-1]
    assert sent[-1][1]["status"] == "succeeded"
    assert [role for _child, role, _prompt in observed] == ["architect", "editor", "reviewer"]


def test_agent_workflow_caller_roles_are_ordered_and_gate_writes() -> None:
    import pytest

    from sonder_runtime.application.agents.lineage_delegation import IntegrationError
    from sonder_runtime.application.agents.workflow_integration import (
        resolve_caller_workflow_roles,
        workflow_deadline_seconds,
    )

    assert resolve_caller_workflow_roles(("planner", "coder", "reviewer"), allow_write=True) == (
        AgentRole.ARCHITECT,
        AgentRole.EDITOR,
        AgentRole.REVIEWER,
    )
    assert len(resolve_caller_workflow_roles(None, allow_write=True)) == 6
    with pytest.raises(IntegrationError, match="default order"):
        resolve_caller_workflow_roles(("reviewer", "planner"), allow_write=False)
    with pytest.raises(IntegrationError, match="requires the reviewer"):
        resolve_caller_workflow_roles(("editor", "integrator"), allow_write=True)
    # Read-only runs may still choose a shorter chain.
    assert resolve_caller_workflow_roles(("editor", "integrator"), allow_write=False) == (
        AgentRole.EDITOR,
        AgentRole.INTEGRATOR,
    )
    assert workflow_deadline_seconds(role_count=3, hypothesis_count=2, step_timeout=10.0) == 50.0


def test_agent_workflow_mcp_tool_registered_and_drives_planner_coder_reviewer(
    tmp_path: Path,
) -> None:
    from sonder_runtime.bootstrap import agent_workflow_agent_tools
    from sonder_runtime.bootstrap.agent_help_tools import discover_agent_tool_registrars
    from sonder_runtime.bootstrap.generic_agent_dispatch import RECURSIVE_ENTRYPOINTS

    discovered = dict(discover_agent_tool_registrars())
    assert "agent_workflow_agent_tools" in discovered
    assert "agent_workflow" in RECURSIVE_ENTRYPOINTS

    _repo, _registry, _delegation, workflow, repo_root, _observed = _compose_durable_workflow(
        tmp_path
    )
    outside_root = tmp_path / "outside"
    outside_root.mkdir()

    app = SimpleNamespace(
        agent_workflow_service=lambda: workflow,
        config=SimpleNamespace(
            state=SimpleNamespace(workspace_roots=(str(repo_root),))
        ),
    )
    runtime = SimpleNamespace(_APP_GRAPH=app)

    tools: dict[str, Any] = {}
    recorded: list[tuple[str, dict[str, Any], bool]] = []

    class _FakeMcp:
        def tool(self) -> Any:
            def decorator(fn: Any) -> Any:
                tools[fn.__name__] = fn
                return fn

            return decorator

    agent_workflow_agent_tools.register(
        _FakeMcp(),
        lambda name, args, **kw: recorded.append((name, dict(args), bool(kw.get("ok")))),
        runtime=lambda: runtime,
    )
    assert "agent_workflow" in tools

    raw = tools["agent_workflow"](
        prompt="Drive planner, coder, and reviewer.",
        roles=["planner", "coder", "reviewer"],
        hypotheses=["hypothesis alpha", "hypothesis beta"],
        workflow_id="mcp-wf-1",
    )
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["status"] == "succeeded"
    assert payload["roles"] == ["architect", "editor", "reviewer"]
    assert [step["role"] for step in payload["steps"]] == [
        "architect",
        "editor",
        "reviewer",
    ]
    assert payload["hypotheses"] is not None
    assert set(payload["hypotheses"]["ranking"]) == {
        "mcp-wf-1:hyp:1",
        "mcp-wf-1:hyp:2",
    }
    assert payload["read_only"] is True
    assert recorded[-1][0] == "agent_workflow" and recorded[-1][2] is True

    refused_outside = tools["agent_workflow"](
        prompt="Attempt escape.",
        roles=["planner", "coder", "reviewer"],
        workspace_root=str(outside_root),
    )
    assert refused_outside.startswith("ERROR: agent_workflow:")

    writable = json.loads(tools["agent_workflow"](
        prompt="Write-enabled planner, coder, reviewer.",
        roles=["planner", "coder", "reviewer"],
        workflow_id="mcp-wf-write",
        allow_write=True,
    ))
    assert writable["ok"] is True and writable["read_only"] is False

    for bad_roles in (["editor", "integrator"], ["reviewer", "planner"]):
        refused_roles = tools["agent_workflow"](
            prompt="Skip the reviewer.", roles=bad_roles, allow_write=True,
        )
        assert refused_roles.startswith("ERROR: agent_workflow:")


def test_agent_workflow_http_route_drives_planner_coder_reviewer_and_enforces_auth(
    tmp_path: Path,
) -> None:
    from sonder_runtime.interfaces.http.facades.agent_workflow_routes import (
        AGENT_WORKFLOW_ROUTE,
    )

    assert AGENT_WORKFLOW_ROUTE == "/v1/sonder/agent-workflow"
    _repo, _registry, _delegation, workflow, repo_root, _observed = _compose_durable_workflow(
        tmp_path
    )
    outside = tmp_path / "outside"
    outside.mkdir()

    app = SimpleNamespace(
        agent_workflow_service=lambda: workflow,
        config=SimpleNamespace(
            state=SimpleNamespace(workspace_roots=(str(repo_root),))
        ),
    )

    class _FakePolicy:
        def __init__(self, *, allow: bool = True) -> None:
            self.allow = allow
            self.forgotten = 0
            self.arguments: list[dict[str, Any]] = []

        def allow_action(self) -> str:
            return "allow"

        def decide_for_caller(self, tool_name: str, **kwargs: Any) -> Any:
            assert tool_name == "agent_workflow"
            self.arguments.append(dict(kwargs["arguments"]))
            return SimpleNamespace(
                action="allow" if self.allow else "deny",
                reason="denied by plan mode",
            )

        def forget_spent_approval(self) -> None:
            self.forgotten += 1

    class _FakeHandler:
        def __init__(self, auth_ctx: dict[str, Any]) -> None:
            self._auth = auth_ctx
            self.status: int | None = None
            self.body: dict[str, Any] | None = None
            self.auth_errors = 0

        def _correlation(self) -> str:
            return "http-corr-r30"

        def _send_auth_error(self) -> None:
            self.auth_errors += 1
            self.status = 401

        def _send_not_found(self) -> None:
            self.status = 404

        def _send_json_payload(
            self, payload: dict[str, Any], status: int = 200, headers: Any = None
        ) -> None:
            del headers
            self.status = status
            self.body = payload

    policies: list[_FakePolicy] = []

    def make_serve_mod(*, policy_allow: bool = True) -> Any:
        policy = _FakePolicy(allow=policy_allow)
        policies.append(policy)
        return SimpleNamespace(
            _serve_logger=SimpleNamespace(
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
                exception=lambda *a, **k: None,
            ),
            _compute_job_route=lambda _p: None,
            _is_extension_route=lambda _p: False,
            _job_cancel_id=lambda _p: None,
            _admin_authorized=lambda ctx: bool(ctx.get("is_admin")),
            _http_debug_context=lambda _ctx, corr: local_owner_context(
                correlation_id=corr,
                source="http",
                workspace_roots=(repo_root,),
            ),
            permission_policy=policy,
        )

    def error_envelope(
        code: str, message: str, correlation_id: str, *, retryable: bool = False
    ) -> dict[str, Any]:
        return {
            "error": {
                "code": code,
                "message": message,
                "correlation_id": correlation_id,
                "retryable": retryable,
            }
        }

    def invoke(
        req: dict[str, Any],
        auth_ctx: dict[str, Any],
        *,
        policy_allow: bool = True,
    ) -> _FakeHandler:
        handler = _FakeHandler(auth_ctx)
        handled = account_routes.dispatch_post_control_routes(
            handler,
            make_serve_mod(policy_allow=policy_allow),
            AGENT_WORKFLOW_ROUTE,
            req,
            auth_ctx,
            default_app_fn=lambda: app,
            error_envelope_fn=error_envelope,
            conflict_errors=(Conflict,),
            not_found_errors=(NotFound,),
            invalid_input_errors=(InvalidInput, ValueError, TypeError),
        )
        assert handled is True
        return handler

    # 1. Unauthenticated -> 401
    unauth = invoke({"prompt": "hi"}, {"authorized": False})
    assert unauth.status == 401 and unauth.auth_errors == 1

    # 2. Non-admin -> 403
    non_admin = invoke({"prompt": "hi"}, {"authorized": True, "is_admin": False})
    assert non_admin.status == 403

    # 3. Denied by permission mode (e.g. plan mode) -> 403
    plan_denied = invoke(
        {"prompt": "hi"},
        {"authorized": True, "is_admin": True},
        policy_allow=False,
    )
    assert plan_denied.status == 403

    # 4. Spoofed authority field -> 403
    spoofed = invoke(
        {"prompt": "hi", "principal_id": "attacker"},
        {"authorized": True, "is_admin": True},
    )
    assert spoofed.status == 403

    # 5. Out-of-bounds workspace_root -> 403
    escaped = invoke(
        {"prompt": "hi", "workspace_root": str(outside)},
        {"authorized": True, "is_admin": True},
    )
    assert escaped.status == 403

    # 5b. Unknown field -> 400; reordered roles with writes -> 400; UNC workspace -> 403
    unknown = invoke(
        {"prompt": "hi", "surprise": 1}, {"authorized": True, "is_admin": True},
    )
    assert unknown.status == 400
    skipped = invoke(
        {"prompt": "hi", "roles": ["editor", "integrator"], "allow_write": True},
        {"authorized": True, "is_admin": True},
    )
    assert skipped.status == 400
    unc = invoke(
        {"prompt": "hi", "workspace_root": "\\\\host\\share\\x"},
        {"authorized": True, "is_admin": True},
    )
    assert unc.status == 403

    # 6. Valid admin request driving planner, coder, reviewer + hypotheses -> 200
    ok_res = invoke(
        {
            "workflow_id": "http-wf-1",
            "prompt": "Drive planner, coder, and reviewer via HTTP.",
            "roles": ["planner", "coder", "reviewer"],
            "hypotheses": ["check index lookup", "check linear scan"],
        },
        {"authorized": True, "is_admin": True},
    )
    assert ok_res.status == 200
    assert ok_res.body is not None
    assert ok_res.body["ok"] is True
    assert ok_res.body["object"] == "agent_workflow"
    assert ok_res.body["status"] == "succeeded"
    assert ok_res.body["roles"] == ["architect", "editor", "reviewer"]
    assert [step["role"] for step in ok_res.body["steps"]] == [
        "architect",
        "editor",
        "reviewer",
    ]
    assert ok_res.body["hypotheses"] is not None
    assert set(ok_res.body["hypotheses"]["ranking"]) == {
        "http-wf-1:hyp:1",
        "http-wf-1:hyp:2",
    }
    # The approval digest sees the whole validated request, not a subset.
    approved = policies[-1].arguments[-1]
    assert approved["prompt"] == "Drive planner, coder, and reviewer via HTTP."
    assert approved["hypotheses"] == ["check index lookup", "check linear scan"]
    assert approved["timeout_seconds"] == 120.0


def _run_mcp_failed_workflow(tmp_path: Path, **compose: Any) -> tuple[dict[str, Any], str, list[Any]]:
    from sonder_runtime.bootstrap import agent_workflow_agent_tools

    _repo, _registry, _delegation, workflow, repo_root, _observed = _compose_durable_workflow(
        tmp_path, **compose
    )
    app = SimpleNamespace(
        agent_workflow_service=lambda: workflow,
        config=SimpleNamespace(state=SimpleNamespace(workspace_roots=(str(repo_root),))),
    )
    runtime = SimpleNamespace(_APP_GRAPH=app)
    tools: dict[str, Any] = {}
    recorded: list[Any] = []

    class _FakeMcp:
        def tool(self) -> Any:
            def decorator(fn: Any) -> Any:
                tools[fn.__name__] = fn
                return fn

            return decorator

    def record(name: str, args: dict[str, Any], **kw: Any) -> None:
        recorded.append((name, dict(args), bool(kw.get("ok")), str(kw.get("summary"))))

    agent_workflow_agent_tools.register(_FakeMcp(), record, runtime=lambda: runtime)
    kwargs: dict[str, Any] = {
        "prompt": "Run a workflow that fails.",
        "roles": ["planner", "coder", "reviewer"],
        "workflow_id": "mcp-wf-failed",
    }
    if compose.get("block_role"):
        kwargs["timeout_seconds"] = 1.0
    raw = tools["agent_workflow"](**kwargs)
    return json.loads(raw), raw, recorded


def test_agent_workflow_mcp_failed_child_is_not_ok(tmp_path: Path) -> None:
    payload, raw, recorded = _run_mcp_failed_workflow(tmp_path, fail_first=True)
    assert not raw.startswith("ERROR:")
    assert payload["ok"] is False
    assert payload["status"] == "failed"
    assert "architect" in payload["error"] and "failed" in payload["error"]
    assert recorded[-1][0] == "agent_workflow"
    assert recorded[-1][2] is False
    assert recorded[-1][3] != "ok" and "architect" in recorded[-1][3]


def test_agent_workflow_mcp_timed_out_step_is_not_ok(tmp_path: Path) -> None:
    payload, _raw, recorded = _run_mcp_failed_workflow(tmp_path, block_role="editor")
    assert payload["ok"] is False
    assert payload["status"] == "failed"
    assert "editor" in payload["error"]
    assert recorded[-1][2] is False
    assert recorded[-1][3] != "ok"


def _post_http_workflow(tmp_path: Path, **compose: Any) -> tuple[int, dict[str, Any]]:
    from sonder_runtime.interfaces.http.facades import agent_workflow_routes

    _repo, _registry, _delegation, workflow, repo_root, _observed = _compose_durable_workflow(
        tmp_path, **compose
    )
    app = SimpleNamespace(agent_workflow_service=lambda: workflow)
    sent: list[tuple[int, dict[str, Any]]] = []

    class _Handler:
        def _correlation(self) -> str:
            return "http-corr-failed"

        def _send_auth_error(self) -> None:
            sent.append((401, {}))

        def _send_json_payload(
            self, payload: dict[str, Any], status: int = 200, headers: Any = None
        ) -> None:
            del headers
            sent.append((status, payload))

    class _Policy:
        def allow_action(self) -> str:
            return "allow"

        def decide_for_caller(self, _tool: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(action="allow", reason="")

        def forget_spent_approval(self) -> None:
            return None

    serve_mod = SimpleNamespace(
        _serve_logger=SimpleNamespace(exception=lambda *a, **k: None),
        _admin_authorized=lambda _ctx: True,
        _http_debug_context=lambda _ctx, corr: local_owner_context(
            correlation_id=corr, source="http", workspace_roots=(repo_root,),
        ),
        permission_policy=_Policy(),
    )

    def envelope(code: str, message: str, corr: str, *, retryable: bool = False) -> dict[str, Any]:
        return {"error": {"code": code, "message": message, "correlation_id": corr}}

    request: dict[str, Any] = {
        "prompt": "Run a workflow that fails.",
        "roles": ["planner", "coder", "reviewer"],
        "workflow_id": "http-wf-failed",
        "timeout_seconds": 1 if compose.get("block_role") else 30,
    }
    agent_workflow_routes.handle_agent_workflow(
        _Handler(), serve_mod, request, {"authorized": True},
        default_app_fn=lambda: app, error_envelope_fn=envelope,
    )
    return sent[-1]


def test_agent_workflow_http_failed_child_is_not_ok_and_not_2xx(tmp_path: Path) -> None:
    status, body = _post_http_workflow(tmp_path, fail_first=True)
    assert body["ok"] is False
    assert body["status"] == "failed"
    assert not 200 <= status < 300
    assert status == 502


def test_agent_workflow_http_timed_out_step_is_not_ok_and_not_2xx(tmp_path: Path) -> None:
    status, body = _post_http_workflow(tmp_path, block_role="editor")
    assert body["ok"] is False
    assert body["status"] == "failed"
    assert status == 502
