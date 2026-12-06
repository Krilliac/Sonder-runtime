"""The ``agent_workflow`` MCP tool (auto-discovered ``*_agent_tools`` registrar).

Drives ``AgentWorkflowService`` over the runtime's durable ``DelegationService``
for bounded multi-role workflows (e.g. planner -> coder -> reviewer) with
opt-in speculative hypothesis fan-out/fan-in.  Workspace assignments are
read-only by default unless ``allow_write=True`` is explicitly passed, and
every path is confined to the runtime's configured workspace roots.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar

from ..application.agents.lineage_delegation import IntegrationError
from ..application.agents.workflow_integration import (
    AgentWorkflowService,
    AgentWorkflowStatus,
    resolve_caller_workflow_roles,
    workflow_deadline_seconds,
)
from ..application.context import local_owner_context
from ..domain.cloud_access import LEGACY_ERROR_PREFIX
from ..domain.common.errors import SonderError

_F = TypeVar("_F", bound=Callable[..., object])
DEFAULT_WORKFLOW_TIMEOUT_SECONDS = 120.0
MAX_WORKFLOW_TIMEOUT_SECONDS = 600.0


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _graph(runtime: Callable[[], Any] | None) -> Any:
    if runtime is None:
        return None
    server = runtime()
    graph = getattr(server, "_APP_GRAPH", None)
    if graph is None:
        build = getattr(server, "_application", None)
        if callable(build):
            graph = build()
    return graph


def _service(graph: Any) -> AgentWorkflowService | None:
    factory = getattr(graph, "agent_workflow_service", None)
    if callable(factory):
        resolved = factory()
        if isinstance(resolved, AgentWorkflowService):
            return resolved
    if isinstance(factory, AgentWorkflowService):
        return factory
    return None


def _configured_roots(graph: Any) -> tuple[Path, ...]:
    config = getattr(graph, "config", None)
    state = getattr(config, "state", None)
    raw_roots = getattr(state, "workspace_roots", ()) or ()
    out: list[Path] = []
    for item in raw_roots:
        text = str(item or "").strip()
        if text:
            out.append(Path(text).resolve(strict=False))
    return tuple(out)


def _parse_string_list(
    raw: Sequence[str] | str | None,
    *,
    field: str,
) -> tuple[str, ...] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except ValueError as exc:
                raise ValueError(f"{field} JSON array is malformed") from exc
            if not isinstance(parsed, list) or any(not isinstance(x, str) for x in parsed):
                raise ValueError(f"{field} JSON value must be a list of strings")
            items = [x.strip() for x in parsed if x.strip()]
        else:
            items = [part.strip() for part in stripped.split(",") if part.strip()]
    elif isinstance(raw, Sequence):
        if any(not isinstance(x, str) for x in raw):
            raise ValueError(f"{field} must contain only strings")
        items = [x.strip() for x in raw if x.strip()]
    else:
        raise TypeError(f"{field} must be a list of strings or comma-separated text")
    return tuple(items) if items else None


def run_agent_workflow(
    graph_provider: Callable[[], Any],
    prompt: str,
    *,
    roles: Sequence[str] | str | None = None,
    hypotheses: Sequence[str] | str | None = None,
    workspace_root: str = "",
    allow_write: bool = False,
    workflow_id: str = "",
    timeout_seconds: float = DEFAULT_WORKFLOW_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute one bounded workflow call; returns ``{"ok": ...}`` and never raises."""
    try:
        if not isinstance(allow_write, bool):
            raise TypeError("allow_write must be a boolean")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not (1.0 <= float(timeout_seconds) <= MAX_WORKFLOW_TIMEOUT_SECONDS)
        ):
            raise ValueError(
                f"timeout_seconds must be between 1 and {int(MAX_WORKFLOW_TIMEOUT_SECONDS)}"
            )
        graph = graph_provider()
        service = _service(graph)
        if service is None:
            return {"ok": False, "error": "agent workflow service is not composed in this runtime"}
        allowed_roots = _configured_roots(graph)
        assignment = service.resolve_workspace(
            allowed_roots, workspace_root, allow_write=allow_write
        )
        parsed_roles = _parse_string_list(roles, field="roles")
        resolved_roles = resolve_caller_workflow_roles(parsed_roles, allow_write=allow_write)
        parsed_hypotheses = _parse_string_list(hypotheses, field="hypotheses") or ()
        context = local_owner_context(
            correlation_id=f"agent-workflow-{time.monotonic_ns()}",
            source="mcp",
            workspace_roots=allowed_roots,
            timeout_seconds=workflow_deadline_seconds(
                role_count=len(resolved_roles),
                hypothesis_count=len(parsed_hypotheses),
                step_timeout=float(timeout_seconds),
            ),
        )
        outcome = service.run(
            prompt=prompt,
            workspace=assignment,
            context=context,
            workflow_id=workflow_id.strip(),
            roles=resolved_roles,
            hypotheses=parsed_hypotheses,
            step_timeout=float(timeout_seconds),
        )
    except (SonderError, IntegrationError, PermissionError, ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)[:500]}
    except Exception as exc:  # noqa: BLE001 - MCP tools report structured errors
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    payload = outcome.to_payload()
    succeeded = outcome.state.status is AgentWorkflowStatus.SUCCEEDED
    payload["ok"] = succeeded
    if not succeeded:
        failing = next(
            (step for step in outcome.state.results if step.evidence.status.value != "succeeded"),
            None,
        )
        detail = ""
        if failing is not None:
            reason = failing.evidence.failure_reason or failing.evidence.status.value
            detail = f": {failing.role.value}: {reason}"
        payload["error"] = f"workflow {outcome.state.status.value}{detail}"[:500]
    payload["read_only"] = assignment.read_only
    return payload


def register(
    mcp: _McpServer,
    record: Callable[..., Any] | None,
    *,
    runtime: Callable[[], Any] | None = None,
) -> None:
    """Register ``agent_workflow``; resolves the application graph lazily per call."""

    @mcp.tool()
    def agent_workflow(
        prompt: str,
        roles: list[str] | str = "",
        hypotheses: list[str] | str = "",
        workspace_root: str = "",
        allow_write: bool = False,
        workflow_id: str = "",
        timeout_seconds: float = DEFAULT_WORKFLOW_TIMEOUT_SECONDS,
    ) -> str:
        """Run a bounded multi-role agent workflow with optional speculative hypothesis fan-in over durable child lineage.

        roles: ordered subset of the default chain (explorer, architect, editor, verifier, reviewer, integrator); aliases scout/researcher/general, planner/plan, coder/code, tester/build-test. Omit for the whole chain. timeout_seconds applies to each role step and each hypothesis child; the workflow deadline is that value times the number of steps.
        """
        started = time.time()
        payload = run_agent_workflow(
            lambda: _graph(runtime),
            prompt,
            roles=roles,
            hypotheses=hypotheses,
            workspace_root=workspace_root,
            allow_write=allow_write,
            workflow_id=workflow_id,
            timeout_seconds=timeout_seconds,
        )
        ok = payload.get("ok") is True
        # A completed-but-FAILED workflow keeps its full JSON payload (steps, evidence);
        # only calls that never produced a workflow result use the error prefix.
        output = (
            json.dumps(payload, sort_keys=True, ensure_ascii=False)
            if ok or "status" in payload
            else f"{LEGACY_ERROR_PREFIX} agent_workflow: {payload.get('error')}"
        )
        if record is not None:
            record(
                "agent_workflow",
                {
                    "roles": roles,
                    "allow_write": allow_write,
                    "workflow_id": workflow_id,
                    "prompt_chars": len(prompt) if isinstance(prompt, str) else 0,
                    "has_hypotheses": bool(hypotheses),
                },
                ok=ok,
                started=started,
                summary="ok" if ok else str(payload.get("error"))[:200],
                output=output,
            )
        return output


AGENT_WORKFLOW_TOOL = "agent_workflow"

__all__ = [
    "AGENT_WORKFLOW_TOOL",
    "register",
    "run_agent_workflow",
]
