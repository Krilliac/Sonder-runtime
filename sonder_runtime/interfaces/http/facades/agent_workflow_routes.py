"""Authenticated HTTP handler for ``POST /v1/sonder/agent-workflow``.

Runs ``AgentWorkflowService`` over the composed durable ``DelegationService``
using the caller's authenticated HTTP authority and configured workspace roots.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from sonder_runtime.application.agents.lineage_delegation import IntegrationError
from sonder_runtime.application.agents.workflow_integration import (
    AgentWorkflowService,
    AgentWorkflowStatus,
    resolve_caller_workflow_roles,
    workflow_deadline_seconds,
)
from sonder_runtime.application.context import OperationContext
from sonder_runtime.application.errors import SonderError

AGENT_WORKFLOW_ROUTE = "/v1/sonder/agent-workflow"
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 600.0

_FORBIDDEN_FIELDS = frozenset({
    "principal_id",
    "author",
    "context",
    "root_id",
    "parent_id",
    "cloud_allowed",
    "remote_ollama_allowed",
    "private_node_allowed",
})
_ALLOWED_FIELDS = frozenset({
    "prompt",
    "roles",
    "hypotheses",
    "workspace_root",
    "allow_write",
    "workflow_id",
    "timeout_seconds",
})


def _parse_string_sequence(value: Any, name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"{name} must be a list of non-empty strings")
    if not value:
        raise ValueError(f"{name} must not be empty when supplied")
    return tuple(item.strip() for item in value)


def handle_agent_workflow(
    handler: Any,
    serve_mod: Any,
    req: dict[str, Any],
    auth_context: dict[str, Any],
    *,
    default_app_fn: Callable[[], Any],
    error_envelope_fn: Callable[..., Any],
) -> None:
    """Authorize and execute ``POST /v1/sonder/agent-workflow``."""
    if not auth_context.get("authorized"):
        handler._send_auth_error()
        return
    if not serve_mod._admin_authorized(auth_context):
        handler._send_json_payload(
            error_envelope_fn(
                "FORBIDDEN",
                "administrator authorization is required",
                handler._correlation(),
                retryable=False,
            ),
            status=403,
        )
        return
    if not isinstance(req, dict):
        handler._send_json_payload(
            {"error": {"message": "request body must be an object", "type": "invalid_request"}},
            status=400,
        )
        return
    if _FORBIDDEN_FIELDS.intersection(req):
        handler._send_json_payload(
            error_envelope_fn(
                "FORBIDDEN",
                "workflow authority is inherited from authenticated HTTP context",
                handler._correlation(),
                retryable=False,
            ),
            status=403,
        )
        return
    unknown = set(req) - _ALLOWED_FIELDS
    if unknown:
        handler._send_json_payload(
            {
                "error": {
                    "message": "unknown workflow fields: " + ", ".join(sorted(unknown)),
                    "type": "invalid_request",
                }
            },
            status=400,
        )
        return

    policy = serve_mod.permission_policy
    try:
        prompt = req.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        allow_write = req.get("allow_write", False)
        if not isinstance(allow_write, bool):
            raise TypeError("allow_write must be a boolean")
        workspace_root = req.get("workspace_root", "")
        if not isinstance(workspace_root, str) or len(workspace_root) > 1024:
            raise ValueError("workspace_root must be bounded text")
        workflow_id = req.get("workflow_id", "")
        if not isinstance(workflow_id, str) or len(workflow_id) > 128:
            raise ValueError("workflow_id must be bounded text")
        raw_timeout = req.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or not (1.0 <= float(raw_timeout) <= MAX_TIMEOUT_SECONDS)
        ):
            raise ValueError(f"timeout_seconds must be between 1 and {int(MAX_TIMEOUT_SECONDS)}")
        step_timeout = float(raw_timeout)

        roles = _parse_string_sequence(req.get("roles"), "roles")
        hypotheses = _parse_string_sequence(req.get("hypotheses"), "hypotheses") or ()
        resolved_roles = resolve_caller_workflow_roles(roles, allow_write=allow_write)

        # The approval call_id digests these arguments, so they must carry the
        # whole validated request: approving one call never approves another.
        decision = policy.decide_for_caller(
            "agent_workflow",
            interactive=False,
            gate_control_exempt=False,
            surface="http",
            arguments={
                "prompt": prompt,
                "roles": list(roles) if roles is not None else None,
                "hypotheses": list(hypotheses),
                "allow_write": allow_write,
                "workflow_id": workflow_id.strip(),
                "workspace_root": workspace_root.strip(),
                "timeout_seconds": step_timeout,
            },
        )
        if decision is not None and decision.action != policy.allow_action():
            handler._send_json_payload(
                error_envelope_fn(
                    "FORBIDDEN",
                    str(getattr(decision, "reason", "") or "denied by runtime permission policy"),
                    handler._correlation(),
                    retryable=False,
                ),
                status=403,
            )
            return

        application = default_app_fn()
        service_factory = getattr(application, "agent_workflow_service", None)
        service = service_factory() if callable(service_factory) else None
        if not isinstance(service, AgentWorkflowService):
            handler._send_json_payload(
                {
                    "error": {
                        "message": "agent workflow service is unavailable",
                        "type": "server_error",
                        "code": "AGENT_WORKFLOW_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return

        op_context: OperationContext = serve_mod._http_debug_context(
            auth_context, handler._correlation()
        )
        # The lifecycle context carries a short default deadline that every
        # durable child inherits; widen it to the caller's per-step timeout
        # times the number of steps so the request's timeout_seconds governs.
        total_seconds = workflow_deadline_seconds(
            role_count=len(resolved_roles),
            hypothesis_count=len(hypotheses),
            step_timeout=step_timeout,
        )
        op_context = replace(op_context, deadline_monotonic=time.monotonic() + total_seconds)
        assignment = service.resolve_workspace(
            op_context.workspace_roots, workspace_root, allow_write=allow_write
        )
        outcome = service.run(
            prompt=prompt,
            workspace=assignment,
            context=op_context,
            workflow_id=workflow_id.strip(),
            roles=resolved_roles,
            hypotheses=hypotheses,
            step_timeout=step_timeout,
        )
    except PermissionError as exc:
        handler._send_json_payload(
            error_envelope_fn(
                "FORBIDDEN",
                str(exc),
                handler._correlation(),
                retryable=False,
            ),
            status=403,
        )
        return
    except (IntegrationError, ValueError, TypeError) as exc:
        handler._send_json_payload(
            {"error": {"message": str(exc), "type": "invalid_request"}},
            status=400,
        )
        return
    except SonderError as exc:
        handler._send_json_payload(
            {"error": {"message": str(exc), "type": "workflow_error", "code": exc.code}},
            status=400,
        )
        return
    except Exception:
        serve_mod._serve_logger.exception(
            "agent workflow HTTP request failed, correlation=%r",
            handler._correlation(),
        )
        handler._send_json_payload(
            {
                "error": {
                    "message": "agent workflow execution failed",
                    "type": "server_error",
                    "code": "AGENT_WORKFLOW_FAILED",
                }
            },
            status=503,
        )
        return
    finally:
        policy.forget_spent_approval()

    body = outcome.to_payload()
    succeeded = outcome.state.status is AgentWorkflowStatus.SUCCEEDED
    body["ok"] = succeeded
    body["object"] = "agent_workflow"
    body["read_only"] = assignment.read_only
    # A FAILED workflow (failed child or step timeout) is a 502, not a 2xx; the
    # body still carries the full step evidence under ``status``/``steps``.
    handler._send_json_payload(body, status=200 if succeeded else 502)


__all__ = ["AGENT_WORKFLOW_ROUTE", "handle_agent_workflow"]
