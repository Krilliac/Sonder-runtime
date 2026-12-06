"""Provider-neutral multi-role agent workflow orchestration (AGENT-010).

This module owns workflow state transitions only.  Child execution remains
owned by ``SubagentProvider`` implementations and durable parent/child
lineage remains owned by the provider's persistence adapter.  Every dispatch
still passes through ``DelegationService``, so preset budgets, workspace
containment, and result evidence cannot be bypassed by the workflow.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType

from sonder_runtime.application.agents.delegation_service import (
    DelegatedResult,
    DelegationService,
    TerminalChildWorkerRegistry,
)
from sonder_runtime.application.agents.lineage_delegation import (
    DelegationRequest,
    DelegationStatus,
    IntegrationError,
    LineageRecord,
    ResultEvidence,
    WorkspaceAssignment,
    complete_builtin_presets,
    default_role_workflow,
)
from sonder_runtime.application.agents.recursive_delegation import (
    MAX_PROPOSALS,
    DescendantDispatch,
    HypothesisDecision,
    NeedsDelegation,
    SpecialistRequest,
)
from sonder_runtime.application.artifacts.readiness import ArtifactReadiness
from sonder_runtime.application.context import OperationContext
from sonder_runtime.application.ports.subagents import (
    SubagentBudget,
    SubagentHandle,
    SubagentResult,
    SubagentStatus,
)
from sonder_runtime.application.ports.worker_registry import (
    WorkerExecutionContract,
    WorkerRecord,
)
from sonder_runtime.domain.agents.roles import AgentRole

logger = logging.getLogger(__name__)

MAX_WORKFLOW_ID_CHARS = 128
MAX_WORKFLOW_PROMPT_CHARS = 16_000
MAX_STEP_OUTPUT_PREVIEW_CHARS = 4_000
CANCEL_GRACE_SECONDS = 5.0

ROLE_ALIASES: Mapping[str, AgentRole] = MappingProxyType({
    "explorer": AgentRole.EXPLORER,
    "scout": AgentRole.EXPLORER,
    "researcher": AgentRole.EXPLORER,
    "general": AgentRole.EXPLORER,
    "architect": AgentRole.ARCHITECT,
    "planner": AgentRole.ARCHITECT,
    "plan": AgentRole.ARCHITECT,
    "editor": AgentRole.EDITOR,
    "coder": AgentRole.EDITOR,
    "code": AgentRole.EDITOR,
    "verifier": AgentRole.VERIFIER,
    "tester": AgentRole.VERIFIER,
    "build-test": AgentRole.VERIFIER,
    "reviewer": AgentRole.REVIEWER,
    "integrator": AgentRole.INTEGRATOR,
})


def resolve_workflow_roles(
    roles: Iterable[AgentRole | str] | None = None,
) -> tuple[AgentRole, ...]:
    """Normalize role enums or standard role aliases into a unique non-empty tuple."""
    if roles is None:
        return default_role_workflow().topological_order()
    if isinstance(roles, (str, bytes)):
        raise IntegrationError("workflow roles must be an iterable of role names, not a bare string")
    resolved: list[AgentRole] = []
    for raw in roles:
        if isinstance(raw, AgentRole):
            resolved.append(raw)
            continue
        if not isinstance(raw, str) or not raw.strip():
            raise IntegrationError("workflow role must be a non-empty role name")
        role = ROLE_ALIASES.get(raw.strip().lower())
        if role is None:
            raise IntegrationError(f"unknown workflow role: {raw!r}")
        resolved.append(role)
    ordered = tuple(resolved)
    if not ordered or len(set(ordered)) != len(ordered):
        raise IntegrationError("workflow roles must be unique and non-empty")
    return ordered


def resolve_caller_workflow_roles(
    roles: Iterable[AgentRole | str] | None,
    *,
    allow_write: bool,
) -> tuple[AgentRole, ...]:
    """Validate roles chosen by an HTTP or MCP caller against the default graph.

    A caller may drop roles but never reorder them, and may not reach the
    integrator with write access unless the reviewer also runs.  Trusted
    in-process composition keeps using :func:`resolve_workflow_roles`.
    """
    resolved = resolve_workflow_roles(roles)
    if roles is not None:
        default_order = default_role_workflow().topological_order()
        positions = [default_order.index(role) for role in resolved]
        if positions != sorted(positions):
            raise IntegrationError(
                "workflow roles must follow the default order: "
                + ", ".join(role.value for role in default_order)
            )
    if (
        allow_write
        and AgentRole.INTEGRATOR in resolved
        and AgentRole.REVIEWER not in resolved
    ):
        raise IntegrationError("a write workflow with an integrator requires the reviewer role")
    return resolved


def workflow_deadline_seconds(
    *,
    role_count: int,
    hypothesis_count: int,
    step_timeout: float,
) -> float:
    """Total wall-clock allowance: ``step_timeout`` per role and per hypothesis child."""
    if role_count < 1 or hypothesis_count < 0 or step_timeout <= 0:
        raise IntegrationError("workflow deadline inputs are out of bounds")
    return float(step_timeout) * (role_count + hypothesis_count)


class AgentWorkflowStatus(str, Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class WorkflowStepResult:
    """The evidence-backed result of one role in the workflow."""

    role: AgentRole
    delegation_id: str
    child_id: str
    evidence: ResultEvidence


@dataclass(frozen=True, slots=True)
class AgentWorkflowState:
    """Immutable state projection safe to checkpoint alongside durable lineage."""

    workflow_id: str
    root_id: str
    operation_id: str
    roles: tuple[AgentRole, ...]
    status: AgentWorkflowStatus
    active_role: AgentRole | None
    active_delegation_id: str | None
    revision: int = 0
    results: tuple[WorkflowStepResult, ...] = ()
    task_prompt: str = ""
    review_diff: str = ""

    def __post_init__(self) -> None:
        for name in ("workflow_id", "root_id", "operation_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise IntegrationError(f"{name} must be non-empty")
            if len(value) > MAX_WORKFLOW_ID_CHARS:
                raise IntegrationError(f"{name} exceeds its bound")
        if not self.roles or len(set(self.roles)) != len(self.roles):
            raise IntegrationError("workflow roles must be unique and non-empty")
        if self.revision < 0 or len(self.results) > len(self.roles):
            raise IntegrationError("workflow revision/results are out of bounds")
        if self.status is AgentWorkflowStatus.RUNNING:
            if self.active_role is None or not self.active_delegation_id:
                raise IntegrationError("running workflow requires an active delegation")
        elif self.active_role is not None or self.active_delegation_id is not None:
            raise IntegrationError("terminal workflow cannot have an active delegation")

    @property
    def next_role(self) -> AgentRole | None:
        if len(self.results) >= len(self.roles):
            return None
        return self.roles[len(self.results)]


@dataclass(frozen=True, slots=True)
class WorkflowDispatch:
    state: AgentWorkflowState
    request: DelegationRequest
    handle: SubagentHandle


@dataclass(frozen=True, slots=True)
class WorkflowAdvance:
    state: AgentWorkflowState
    completed: DelegatedResult
    next_dispatch: WorkflowDispatch | None = None


@dataclass(frozen=True, slots=True)
class WorkflowHypothesisOutcome:
    """Sealed outcome of opt-in speculative child proposals and fan-in."""

    proposal: NeedsDelegation
    dispatched: tuple[DescendantDispatch, ...]
    decision: HypothesisDecision

    def to_payload(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal.proposal_id,
            "parent_child_id": self.proposal.parent_child_id,
            "winning_child_id": self.decision.winning_child_id,
            "ranking": list(self.decision.ranking),
            "reason": self.decision.reason,
            "results": [
                {
                    "child_id": item.child_id,
                    "status": item.status.value,
                    "conclusion": item.conclusion,
                    "output_digest": item.output_digest,
                    "steps": item.usage.steps,
                    "failure_code": item.failure_code,
                    "verifier_receipts": list(item.verifier_receipts),
                }
                for item in self.decision.results
            ],
        }


@dataclass(frozen=True, slots=True)
class WorkflowRunResult:
    """End-to-end result of running a multi-role agent workflow."""

    state: AgentWorkflowState
    steps: tuple[DelegatedResult, ...]
    hypothesis_outcome: WorkflowHypothesisOutcome | None = None

    def to_payload(self) -> dict[str, object]:
        return {
            "workflow_id": self.state.workflow_id,
            "root_id": self.state.root_id,
            "operation_id": self.state.operation_id,
            "status": self.state.status.value,
            "roles": [role.value for role in self.state.roles],
            "revision": self.state.revision,
            "steps": [
                {
                    "role": step_state.role.value,
                    "delegation_id": step_state.delegation_id,
                    "child_id": step_state.child_id,
                    "status": step_state.evidence.status.value,
                    "output_digest": step_state.evidence.output_digest,
                    "usage_steps": step_state.evidence.usage_steps,
                    "verification": list(step_state.evidence.verification),
                    "artifacts": list(step_state.evidence.artifacts),
                    "failure_reason": step_state.evidence.failure_reason,
                    "output": (
                        delegated.result.output[:MAX_STEP_OUTPUT_PREVIEW_CHARS]
                        if delegated.result.status is SubagentStatus.SUCCEEDED
                        else ""
                    ),
                }
                for step_state, delegated in zip(
                    self.state.results, self.steps, strict=True
                )
            ],
            "hypotheses": (
                self.hypothesis_outcome.to_payload()
                if self.hypothesis_outcome is not None
                else None
            ),
        }


class AgentWorkflowService:
    """Advance the independently routed, evidence-backed role workflow."""

    def __init__(
        self,
        delegation: DelegationService,
        *,
        roles: Iterable[AgentRole | str] | None = None,
        path_guard: Callable[[str], str] | None = None,
    ) -> None:
        self._delegation = delegation
        self._path_guard = path_guard
        catalog = {preset.role: preset for preset in complete_builtin_presets()}
        ordered = resolve_workflow_roles(roles)
        if any(role not in catalog for role in ordered):
            raise IntegrationError("workflow role has no built-in preset")
        self._roles = ordered
        self._presets = catalog

    @property
    def roles(self) -> tuple[AgentRole, ...]:
        return self._roles

    def resolve_workspace(
        self,
        allowed_roots: Sequence[Path],
        workspace_root: str,
        *,
        allow_write: bool,
    ) -> WorkspaceAssignment:
        """Confine a caller workspace to the configured roots (MCP and HTTP share this).

        The composition root injects ``file_ops._reject_network_path`` as the
        path guard.  It runs on the raw text before any filesystem call, so a
        UNC or device spelling never reaches ``Path.resolve``.  Without a
        guard a caller-chosen ``workspace_root`` is refused (fail closed).
        """
        roots = tuple(root.resolve(strict=False) for root in allowed_roots)
        if not roots:
            raise PermissionError("no workspace roots are configured for agent workflows")
        text = workspace_root.strip()
        if text:
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in workspace_root):
                raise PermissionError("workspace path contains control characters")
            if self._path_guard is None:
                raise PermissionError("workspace_root is unavailable without a path guard")
            target = Path(self._path_guard(text)).resolve(strict=False)
            if not any(target == root or root in target.parents for root in roots):
                raise PermissionError("workspace_root is outside the configured workspace roots")
            read_roots: tuple[str, ...] = (str(target),)
        else:
            read_roots = tuple(str(root) for root in roots)
        return WorkspaceAssignment(read_roots, read_roots if allow_write else ())

    def start(
        self,
        *,
        workflow_id: str,
        root_id: str,
        parent_id: str,
        prompt: str,
        workspace: WorkspaceAssignment,
        context: OperationContext,
    ) -> WorkflowDispatch:
        """Create and dispatch the explorer (or configured first) role."""
        logger.debug(f"AgentWorkflowService.start: workflow_id={workflow_id!r}, root_id={root_id!r}, first_role={self._roles[0].value!r}, num_roles={len(self._roles)}")
        logger.info(f"agent workflow starting: workflow_id={workflow_id!r}, roles={[r.value for r in self._roles]}, first_role={self._roles[0].value!r}")
        self._required(workflow_id, "workflow_id")
        self._required(root_id, "root_id")
        self._required(parent_id, "parent_id")
        self._prompt(prompt)
        state = AgentWorkflowState(
            workflow_id, root_id, context.correlation_id, self._roles,
            AgentWorkflowStatus.RUNNING, self._roles[0],
            f"{workflow_id}:delegation:1",
            task_prompt=prompt,
        )
        return self._dispatch(state, parent_id=parent_id, prompt=prompt, workspace=workspace, context=context)

    def advance(
        self,
        dispatch: WorkflowDispatch,
        result: SubagentResult,
        *,
        verification: Iterable[str] = (),
        artifacts: Iterable[str] = (),
        context: OperationContext,
    ) -> WorkflowAdvance:
        """Integrate one result and dispatch the next role when safe.

        A failed, cancelled, or timed-out child terminates the workflow and
        cannot cause a later editor or integrator to run.
        """
        advance, _ = self._advance_step(
            dispatch,
            result,
            verification=verification,
            artifacts=artifacts,
            context=context,
        )
        return advance

    def explore_hypotheses(
        self,
        parent_request: DelegationRequest,
        parent_result: SubagentResult,
        *,
        hypotheses: Sequence[str] = (),
        proposal: NeedsDelegation | None = None,
        workflow_id: str = "",
        timeout: float | None = 60.0,
        artifact_readiness: Iterable[ArtifactReadiness] | None = None,
        verify_artifact: Callable[[WorkerRecord, SubagentResult], str] | None = None,
        context: OperationContext,
    ) -> WorkflowHypothesisOutcome:
        """Dispatch bounded speculative siblings under an integrated parent and fan in."""
        registry = self._delegation.worker_registry
        if not isinstance(registry, TerminalChildWorkerRegistry):
            raise IntegrationError("hypothesis exploration requires a durable child registry")
        resolved_proposal = proposal
        if resolved_proposal is None:
            resolved_proposal = self._build_hypothesis_proposal(
                parent_request,
                parent_result,
                hypotheses=hypotheses,
                workflow_id=workflow_id,
                registry=registry,
            )
        dispatched = self._delegation.dispatch_proposal(
            parent_request, parent_result, resolved_proposal, context=context,
        )
        child_results: dict[str, SubagentResult] = {}
        try:
            for item in dispatched:
                child_res = item.handle.result(timeout=timeout)
                self._delegation.integrate(item.request, child_res)
                child_results[item.request.lineage.child_id] = child_res
        except TimeoutError:
            for item in dispatched:
                if item.request.lineage.child_id not in child_results:
                    item.handle.cancel(reason="hypothesis exploration timed out")
            raise
        if artifact_readiness is not None:
            resolved_readiness: tuple[ArtifactReadiness, ...] = tuple(artifact_readiness)
        elif verify_artifact is not None:
            built: list[ArtifactReadiness] = []
            for item in dispatched:
                child_id = item.request.lineage.child_id
                child_res = child_results[child_id]
                if child_res.status is not SubagentStatus.SUCCEEDED:
                    continue
                record = registry.get(child_id)
                if record is None:
                    raise IntegrationError("hypothesis worker disappeared before readiness verification")
                source_rev = hashlib.sha256(record.launch.prompt.encode("utf-8")).hexdigest()
                receipt = verify_artifact(record, child_res)
                built.append(ArtifactReadiness.from_content(
                    child_id,
                    resolved_proposal.proposal_id,
                    child_res.output,
                    source_revision=source_rev,
                    verifier_receipt=receipt,
                ))
            resolved_readiness = tuple(built)
        else:
            resolved_readiness = ()
        decision = self._delegation.fan_in_hypotheses(
            resolved_proposal,
            dispatched,
            artifact_readiness=resolved_readiness,
            verify_artifact=verify_artifact,
        )
        return WorkflowHypothesisOutcome(resolved_proposal, dispatched, decision)

    def run(
        self,
        *,
        prompt: str,
        workspace: WorkspaceAssignment,
        context: OperationContext,
        workflow_id: str = "",
        root_id: str = "",
        parent_id: str = "",
        roles: Iterable[AgentRole | str] | None = None,
        hypotheses: Sequence[str] = (),
        proposal: NeedsDelegation | None = None,
        step_timeout: float | None = 120.0,
        artifact_readiness: Iterable[ArtifactReadiness] | None = None,
        verify_artifact: Callable[[WorkerRecord, SubagentResult], str] | None = None,
        step_verifier: Callable[
            [AgentRole, SubagentResult], tuple[tuple[str, ...], tuple[str, ...]]
        ] | None = None,
    ) -> WorkflowRunResult:
        """Run a bounded role workflow to completion with opt-in hypothesis fan-in."""
        runner = (
            self
            if roles is None
            else AgentWorkflowService(self._delegation, roles=roles, path_guard=self._path_guard)
        )
        effective_wf_id = (
            self._required(workflow_id, "workflow_id")
            if workflow_id
            else f"wf-{uuid.uuid4().hex[:16]}"
        )
        if self._delegation.requires_host_root:
            host_root = DelegationService.root_id_for_context(context)
            effective_root = self._required(root_id, "root_id") if root_id else host_root
            effective_parent = self._required(parent_id, "parent_id") if parent_id else effective_root
        else:
            default_root = (
                DelegationService.root_id_for_context(context)
                if context.correlation_id and context.principal_id
                else f"root-{effective_wf_id}"
            )
            effective_root = self._required(root_id, "root_id") if root_id else default_root
            effective_parent = self._required(parent_id, "parent_id") if parent_id else effective_root

        first_dispatch = runner.start(
            workflow_id=effective_wf_id,
            root_id=effective_root,
            parent_id=effective_parent,
            prompt=prompt,
            workspace=workspace,
            context=context,
        )
        dispatch: WorkflowDispatch | None = first_dispatch
        steps: list[DelegatedResult] = []
        hypothesis_outcome: WorkflowHypothesisOutcome | None = None
        last_state = first_dispatch.state
        step_index = 0
        while dispatch is not None:
            active_role = dispatch.state.active_role
            if active_role is None:
                raise IntegrationError("running workflow dispatch has no active role")
            result = self._await_step_result(dispatch.handle, step_timeout)
            verification: Iterable[str] = ()
            artifacts: Iterable[str] = ()
            if step_verifier is not None and result.status is SubagentStatus.SUCCEEDED:
                verification, artifacts = step_verifier(active_role, result)
            run_hypotheses = step_index == 0 and (proposal is not None or bool(hypotheses))
            advance, outcome = runner._advance_step(
                dispatch,
                result,
                verification=verification,
                artifacts=artifacts,
                hypotheses=hypotheses if run_hypotheses else (),
                proposal=proposal if run_hypotheses else None,
                step_timeout=step_timeout,
                artifact_readiness=artifact_readiness if run_hypotheses else None,
                verify_artifact=verify_artifact if run_hypotheses else None,
                context=context,
            )
            steps.append(advance.completed)
            if outcome is not None:
                hypothesis_outcome = outcome
            last_state = advance.state
            dispatch = advance.next_dispatch
            step_index += 1
        return WorkflowRunResult(
            state=last_state,
            steps=tuple(steps),
            hypothesis_outcome=hypothesis_outcome,
        )

    @staticmethod
    def _await_step_result(
        handle: SubagentHandle,
        timeout: float | None,
    ) -> SubagentResult:
        """Wait for one step; a timed-out child is cancelled before the error surfaces.

        Cancellation is cooperative.  When the child reaches its cancelled
        terminal state within the grace period the caller integrates that
        result and the workflow terminates as FAILED; otherwise the original
        ``TimeoutError`` propagates, but only after the cancel was requested,
        so no later role runs and the child is not left holding write roots.
        """
        try:
            return handle.result(timeout=timeout)
        except TimeoutError:
            handle.cancel(reason="workflow step timed out")
            try:
                return handle.result(timeout=CANCEL_GRACE_SECONDS)
            except TimeoutError:
                raise TimeoutError(
                    "workflow step timed out and the child did not stop after cancellation"
                ) from None

    def _advance_step(
        self,
        dispatch: WorkflowDispatch,
        result: SubagentResult,
        *,
        verification: Iterable[str] = (),
        artifacts: Iterable[str] = (),
        hypotheses: Sequence[str] = (),
        proposal: NeedsDelegation | None = None,
        step_timeout: float | None = 60.0,
        artifact_readiness: Iterable[ArtifactReadiness] | None = None,
        verify_artifact: Callable[[WorkerRecord, SubagentResult], str] | None = None,
        context: OperationContext,
    ) -> tuple[WorkflowAdvance, WorkflowHypothesisOutcome | None]:
        logger.debug(f"AgentWorkflowService.advance: workflow_id={dispatch.state.workflow_id!r}, active_role={dispatch.state.active_role!r}, result_status={result.status.value!r}")
        state = dispatch.state
        if state.active_delegation_id != dispatch.request.delegation_id:
            raise IntegrationError("dispatch is not the active workflow delegation")
        completed = self._delegation.integrate(
            dispatch.request, result, verification=verification, artifacts=artifacts,
        )
        active_role = state.active_role
        if active_role is None:
            raise IntegrationError("workflow has no active role")
        step = WorkflowStepResult(
            active_role, dispatch.request.delegation_id, result.child_id, completed.evidence,
        )
        success = completed.evidence.status is DelegationStatus.SUCCEEDED
        results = state.results + (step,)
        if not success:
            logger.error(f"workflow step failed, terminating workflow: workflow_id={state.workflow_id!r}, role={active_role.value!r}, delegation_id={dispatch.request.delegation_id!r}, completed_steps={len(results)}/{len(state.roles)}")
            logger.warning(f"workflow step failed, terminating workflow: workflow_id={state.workflow_id!r}, role={active_role.value!r}, completed_steps={len(results)}/{len(state.roles)}")
            logger.info(f"agent workflow step failed: workflow_id={state.workflow_id!r}, role={active_role.value!r}, terminating workflow")
            logger.debug(f"AgentWorkflowService.advance: workflow {state.workflow_id!r} step failed, terminating")
            terminal = AgentWorkflowState(
                state.workflow_id, state.root_id, state.operation_id, state.roles,
                AgentWorkflowStatus.FAILED, None, None, state.revision + 1, results,
                state.task_prompt, state.review_diff,
            )
            return WorkflowAdvance(terminal, completed), None

        outcome: WorkflowHypothesisOutcome | None = None
        handoff_output = completed.result.output
        if proposal is not None or hypotheses:
            outcome = self.explore_hypotheses(
                dispatch.request,
                result,
                hypotheses=hypotheses,
                proposal=proposal,
                workflow_id=state.workflow_id,
                timeout=step_timeout,
                artifact_readiness=artifact_readiness,
                verify_artifact=verify_artifact,
                context=context,
            )
            handoff_output = (
                f"{handoff_output}\n\n{self._format_hypothesis_handoff(outcome.decision)}"
            )

        next_role = state.roles[len(results)] if len(results) < len(state.roles) else None
        if next_role is None:
            logger.info(f"agent workflow succeeded: workflow_id={state.workflow_id!r}, completed_steps={len(results)}/{len(state.roles)}")
            logger.debug(f"AgentWorkflowService.advance: workflow {state.workflow_id!r} all roles complete, succeeding")
            terminal = AgentWorkflowState(
                state.workflow_id, state.root_id, state.operation_id, state.roles,
                AgentWorkflowStatus.SUCCEEDED, None, None, state.revision + 1, results,
                state.task_prompt, state.review_diff,
            )
            return WorkflowAdvance(terminal, completed), outcome

        review_diff = self._diff(completed.result.output) or state.review_diff
        next_state = AgentWorkflowState(
            state.workflow_id, state.root_id, state.operation_id, state.roles,
            AgentWorkflowStatus.RUNNING, next_role,
            f"{state.workflow_id}:delegation:{len(results) + 1}",
            state.revision + 1, results, state.task_prompt, review_diff,
        )
        next_prompt = self._next_prompt(
            next_role,
            handoff_output,
            task_spec=state.task_prompt,
            artifacts=tuple(dict.fromkeys(item for s in results for item in s.evidence.artifacts)),
            test_evidence=tuple(dict.fromkeys(item for s in results for item in s.evidence.verification)),
            candidate_diff=review_diff,
        )
        if len(next_prompt) > MAX_WORKFLOW_PROMPT_CHARS * 0.9:
            logger.warning(f"workflow prompt approaching size limit: workflow_id={state.workflow_id!r}, prompt_len={len(next_prompt)}/{MAX_WORKFLOW_PROMPT_CHARS}")
        logger.info(f"agent workflow advancing: workflow_id={state.workflow_id!r}, next_role={next_role.value!r}, step={len(results)+1}/{len(state.roles)}")
        logger.debug(f"AgentWorkflowService.advance: workflow {state.workflow_id!r} advancing to next_role={next_role.value!r}, step={len(results)+1}/{len(state.roles)}")
        next_dispatch = self._dispatch(
            next_state,
            parent_id=dispatch.request.lineage.parent_id,
            depth=dispatch.request.lineage.depth,
            prompt=next_prompt,
            workspace=dispatch.request.workspace, context=context,
        )
        return WorkflowAdvance(next_dispatch.state, completed, next_dispatch), outcome

    def _build_hypothesis_proposal(
        self,
        parent_request: DelegationRequest,
        parent_result: SubagentResult,
        *,
        hypotheses: Sequence[str],
        workflow_id: str,
        registry: TerminalChildWorkerRegistry,
    ) -> NeedsDelegation:
        if isinstance(hypotheses, (str, bytes)) or not 2 <= len(hypotheses) <= MAX_PROPOSALS:
            raise IntegrationError(
                f"hypothesis search requires between 2 and {MAX_PROPOSALS} prompts"
            )
        prefix = (
            workflow_id.strip()
            or parent_request.delegation_id.partition(":delegation:")[0]
            or parent_request.delegation_id
        )
        parent_id = parent_request.lineage.child_id
        parent_record = registry.get(parent_id)
        root_record = registry.get(parent_request.lineage.root_id)
        if parent_record is None or root_record is None:
            raise IntegrationError("recursive parent and root must be durably registered")
        parent_limits = dict(parent_record.launch.budgets)
        root_limits = dict(root_record.launch.budgets)
        max_steps = parent_limits.get("max_steps")
        max_tokens = parent_limits.get("max_output_tokens")
        max_wall = parent_limits.get("max_wall_seconds")
        if (
            not isinstance(max_steps, int)
            or not isinstance(max_tokens, int)
            or not isinstance(max_wall, (int, float))
        ):
            raise IntegrationError("recursive parent requires finite resource ceilings")
        used_tokens = (
            parent_result.usage.output_tokens
            if parent_result.usage.output_tokens is not None
            else len(parent_result.output.encode("utf-8"))
        )
        count = len(hypotheses)
        rem_steps = max_steps - parent_result.usage.steps
        rem_tokens = max_tokens - used_tokens
        rem_wall = float(max_wall) - float(parent_result.usage.wall_seconds or 0)
        if rem_steps < count or rem_tokens < count or rem_wall < count:
            raise IntegrationError("recursive parent has insufficient remaining budget")

        def _int_bound(mapping: Mapping[str, object], key: str, default: int) -> int:
            raw = mapping.get(key)
            return int(raw) if isinstance(raw, int) else default

        child_budget = SubagentBudget(
            max_steps=min(6, rem_steps // count),
            max_output_tokens=min(1_000, rem_tokens // count),
            max_wall_seconds=float(max(1, min(60, int(rem_wall // count)))),
            max_children=min(
                2,
                _int_bound(root_limits, "max_children", 2),
                _int_bound(parent_limits, "max_children", 2),
            ),
            max_depth=min(
                2,
                _int_bound(root_limits, "max_depth", 2),
                _int_bound(parent_limits, "max_depth", 2),
            ),
            max_concurrency=min(
                3,
                _int_bound(root_limits, "max_concurrency", 2),
                _int_bound(parent_limits, "max_concurrency", 2),
            ),
        )
        read_only_workspace = WorkspaceAssignment(parent_request.workspace.read_roots, ())
        contract = WorkerExecutionContract(
            task_scope=f"{prefix}:hypothesis",
            speculative_lane=True,
        )
        specialists: list[SpecialistRequest] = []
        for index, raw_prompt in enumerate(hypotheses, 1):
            prompt_text = self._prompt(raw_prompt)
            normalized = " ".join(prompt_text.casefold().split())
            digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            specialists.append(
                SpecialistRequest(
                    child_id=f"{prefix}:hyp:{index}",
                    preset="researcher",
                    prompt=prompt_text,
                    workspace=read_only_workspace,
                    budget=child_budget,
                    contract=contract,
                    hypothesis_digest=digest,
                    speculative_lane_id=f"{prefix}:lane:{index}",
                )
            )
        return NeedsDelegation(
            parent_child_id=parent_id,
            source_output_digest=ResultEvidence.digest(parent_result.output),
            specialists=tuple(specialists),
            proposal_id=f"{prefix}:hypotheses",
        )

    @staticmethod
    def _format_hypothesis_handoff(decision: HypothesisDecision) -> str:
        lines = [
            "Hypothesis fan-in summary (evidence digests only):",
            f"- winning_child_id: {decision.winning_child_id or 'none'}",
            f"- ranking: {', '.join(decision.ranking)}",
            f"- reason: {decision.reason}",
        ]
        for item in decision.results:
            lines.append(
                f"- {item.child_id}: conclusion={item.conclusion}, "
                f"output_digest={item.output_digest}, steps={item.usage.steps}"
            )
        return "\n".join(lines)

    def _dispatch(
        self,
        state: AgentWorkflowState,
        *,
        parent_id: str,
        depth: int = 1,
        prompt: str,
        workspace: WorkspaceAssignment,
        context: OperationContext,
    ) -> WorkflowDispatch:
        logger.debug(f"AgentWorkflowService._dispatch: workflow_id={state.workflow_id!r}, active_role={state.active_role!r}")
        role = state.active_role
        if role is None:
            raise IntegrationError("cannot dispatch a terminal workflow")
        preset = self._presets[role]
        child_id = f"{state.workflow_id}:{len(state.results) + 1}:{role.value}"
        delegation_id = f"{state.workflow_id}:delegation:{len(state.results) + 1}"
        lineage = LineageRecord(
            f"{state.workflow_id}:lineage:{len(state.results) + 1}",
            state.root_id, parent_id, child_id, depth,
            preset.name, role, workspace, sequence=len(state.results),
        )
        request = DelegationRequest(
            delegation_id, lineage, self._prompt(prompt), preset, workspace,
            ("agent-workflow", role.value),
        )
        handle = self._delegation.dispatch(request, context)
        active = AgentWorkflowState(
            state.workflow_id, state.root_id, state.operation_id, state.roles,
            state.status, role, delegation_id, state.revision, state.results,
            state.task_prompt, state.review_diff,
        )
        return WorkflowDispatch(active, request, handle)

    @staticmethod
    def _required(value: str, field: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_WORKFLOW_ID_CHARS:
            raise IntegrationError(f"{field} is empty or exceeds its bound")
        return value.strip()

    @staticmethod
    def _prompt(value: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_WORKFLOW_PROMPT_CHARS:
            raise IntegrationError("workflow prompt is empty or exceeds its bound")
        return value

    @staticmethod
    def _diff(output: str) -> str:
        return "\n\n".join(re.findall(
            r"```diff\s*\n(.*?)```", output, flags=re.IGNORECASE | re.DOTALL,
        )).strip()

    @staticmethod
    def _next_prompt(
        role: AgentRole,
        previous_output: str,
        *,
        task_spec: str = "",
        artifacts: Iterable[str] = (),
        test_evidence: Iterable[str] = (),
        candidate_diff: str = "",
    ) -> str:
        if role.value in {"verifier", "reviewer", "critic"}:
            # The scoped roles receive only the task/spec, candidate
            # diff/artifact material, and independently recorded test facts.
            # Implementer rationale is intentionally not a prompt field.
            diff = candidate_diff or AgentWorkflowService._diff(previous_output)
            candidate = diff or "(no structured diff supplied; review artifact references only)"
            artifact_lines = "\n".join(str(item) for item in artifacts)
            prompt = (
                f"Continue the agent workflow as the {role.value} role.\n"
                f"Task/spec:\n{task_spec}\n\n"
                f"Diff/artifacts:\n{candidate}\n{artifact_lines}\n\n"
                f"Test evidence:\n{chr(10).join(str(item) for item in test_evidence)}"
            )
            return AgentWorkflowService._prompt(prompt)
        prefix = f"Continue the agent workflow as the {role.value} role. Previous role result:\n"
        return AgentWorkflowService._prompt(prefix + previous_output)


__all__ = [
    "ROLE_ALIASES",
    "AgentWorkflowService",
    "AgentWorkflowState",
    "AgentWorkflowStatus",
    "WorkflowAdvance",
    "WorkflowDispatch",
    "WorkflowHypothesisOutcome",
    "WorkflowRunResult",
    "WorkflowStepResult",
    "resolve_workflow_roles",
]
