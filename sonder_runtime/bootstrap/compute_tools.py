"""Compute fabric tool descriptors and typed executor composition.

Extracts the ``compute_*`` bindings (``compute_submit``, ``compute_status``,
``compute_cancel``, ``compute_artifact_fetch``) into one bootstrap seam shared
by the typed tool gateway and native MCP transport.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

from ..application.compute_fabric.jobs import DigestBoundInput, RemoteJobEnvelope
from ..application.context import OperationContext
from ..application.ports.tool_execution import ToolExecutionResult
from ..application.ports.tool_registry import ToolCall, ToolDescriptor
from ..domain.compute_fabric import PlacementPolicy, WorkloadKind, WorkloadRequest
from ..domain.tools.descriptors import ExecutionClass

logger = logging.getLogger(__name__)

COMPUTE_TYPED_TOOLS = (
    "compute_submit",
    "compute_status",
    "compute_cancel",
    "compute_artifact_fetch",
)

COMPUTE_WORKLOADS = [
    "analysis",
    "build",
    "container",
    "embedding",
    "encode",
    "fuzz",
    "index",
    "render",
    "service",
    "storage",
    "test",
    "training",
]

_BOOL = {"type": "boolean"}

COMPUTE_TOOL_DESCRIPTORS = (
    ToolDescriptor(
        "compute_submit",
        "Place one bounded catalog job locally or on an explicitly authorized private node",
        {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                "workload": {"type": "string", "enum": COMPUTE_WORKLOADS},
                "catalog_entry_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "workspace_mapping": {"type": "string", "minLength": 1, "maxLength": 128},
                "relative_cwd": {"type": "string", "minLength": 1, "maxLength": 4096},
                "arguments": {"type": "array", "items": {"type": "string"}, "maxItems": 64},
                "environment": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "maxProperties": 32,
                },
                "input_artifacts": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "minLength": 1, "maxLength": 4096},
                            "size_bytes": {"type": "integer", "minimum": 0, "maximum": 1 << 40},
                            "sha256": {"type": "string", "minLength": 64, "maxLength": 64},
                        },
                        "required": ["name", "size_bytes", "sha256"],
                        "additionalProperties": False,
                    },
                },
                "deadline_seconds": {"type": "integer", "minimum": 1, "maximum": 86_400},
                "idempotent": _BOOL,
                "allow_remote": _BOOL,
                "allow_local_fallback": _BOOL,
                "placement_policy": {
                    "type": "string",
                    "enum": ["local-only", "prefer-remote", "rank-all"],
                },
            },
            "required": [
                "request_id",
                "workload",
                "catalog_entry_id",
                "workspace_mapping",
                "allow_remote",
            ],
            "additionalProperties": False,
        },
    ),
    ToolDescriptor(
        "compute_status",
        "Read one previously placed compute job",
        {
            "type": "object",
            "properties": {
                "controller_job_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            "required": ["controller_job_id"],
            "additionalProperties": False,
        },
    ),
    ToolDescriptor(
        "compute_cancel",
        "Cancel one previously placed compute job and prove cleanup",
        {
            "type": "object",
            "properties": {
                "controller_job_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "reason": {"type": "string", "minLength": 1, "maxLength": 512},
            },
            "required": ["controller_job_id", "reason"],
            "additionalProperties": False,
        },
    ),
    ToolDescriptor(
        "compute_artifact_fetch",
        "Fetch one small digest-verified compute artifact through the authenticated transport",
        {
            "type": "object",
            "properties": {
                "controller_job_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "name": {"type": "string", "minLength": 1, "maxLength": 4096},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": 80_000},
            },
            "required": ["controller_job_id", "name"],
            "additionalProperties": False,
        },
    ),
)


def compute_result(
    service_factory: Callable[[], Any] | None,
    name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Execute one ``compute_*`` tool call and return its structured envelope."""
    if not callable(service_factory):
        logger.warning(f"compute tool {name!r} called but compute fabric is not configured")
        return {
            "output": "compute fabric is not configured",
            "isError": True,
            "error": "DependencyUnavailable",
            "evidence": {},
        }
    try:
        service = service_factory()
        if service is None:
            logger.warning(f"compute tool {name!r} called but compute fabric is not configured")
            return {
                "output": "compute fabric is not configured",
                "isError": True,
                "error": "DependencyUnavailable",
                "evidence": {},
            }
        if name == "compute_submit":
            kind = WorkloadKind(str(arguments["workload"]))
            request_id = str(arguments["request_id"])
            idempotency_key = str(arguments.get("idempotency_key", request_id))
            workspace = str(arguments["workspace_mapping"])
            allow_remote = bool(arguments["allow_remote"])
            allow_local_fallback = bool(arguments.get("allow_local_fallback", False))
            idempotent = bool(arguments.get("idempotent", False))
            request = WorkloadRequest(
                request_id=request_id,
                kind=kind,
                workspace_mapping=workspace,
                allow_remote=allow_remote,
                allow_local_fallback=allow_local_fallback,
                placement_policy=(
                    PlacementPolicy(str(arguments["placement_policy"]))
                    if "placement_policy" in arguments
                    else None
                ),
                idempotent=idempotent,
            )
            environment = arguments.get("environment", {})
            if not isinstance(environment, dict):
                raise ValueError("environment must be an object")
            envelope = RemoteJobEnvelope.create(
                controller_job_id=request_id,
                idempotency_key=idempotency_key,
                workload=kind,
                catalog_entry_id=str(arguments["catalog_entry_id"]),
                workspace_mapping=workspace,
                relative_cwd=str(arguments.get("relative_cwd", ".")),
                arguments=tuple(str(item) for item in arguments.get("arguments", ())),
                environment=tuple(sorted((str(k), str(v)) for k, v in environment.items())),
                deadline_seconds=int(arguments.get("deadline_seconds", 300)),
                idempotent=idempotent,
                input_artifacts=tuple(
                    DigestBoundInput(**dict(item))
                    for item in arguments.get("input_artifacts", ())
                ),
            )
            submission = service.submit(request, envelope)
        elif name == "compute_status":
            submission = service.status(str(arguments["controller_job_id"]))
        elif name == "compute_artifact_fetch":
            payload = service.fetch_artifact(
                str(arguments["controller_job_id"]),
                str(arguments["name"]),
                max_bytes=int(arguments.get("max_bytes", 80_000)),
            )
            artifact = payload.receipt
            output = {
                "name": artifact.name,
                "size_bytes": artifact.size_bytes,
                "mime_type": artifact.mime_type,
                "sha256": artifact.sha256,
                "content_base64": base64.b64encode(payload.content).decode("ascii"),
            }
            return {
                "output": json.dumps(output, sort_keys=True, separators=(",", ":")),
                "isError": False,
                "error": None,
                "evidence": {"sha256": artifact.sha256},
            }
        elif name == "compute_cancel":
            submission = service.cancel(
                str(arguments["controller_job_id"]),
                reason=str(arguments["reason"]),
            )
        else:
            raise ValueError(f"unsupported compute tool: {name}")
    except Exception as exc:
        logger.exception(
            f"compute operation failed, tool={name!r}, error={type(exc).__name__}"
        )
        return {
            "output": str(exc),
            "isError": True,
            "error": type(exc).__name__,
            "evidence": {},
        }
    receipt = submission.receipt
    result_payload = {
        "node_id": submission.node_id,
        "remote_job_id": receipt.remote_job_id,
        "controller_job_id": receipt.controller_job_id,
        "idempotency_key": receipt.idempotency_key,
        "state": receipt.state,
        "request_sha256": receipt.request_sha256,
        "artifacts": [
            {
                "name": artifact.name,
                "size_bytes": artifact.size_bytes,
                "mime_type": artifact.mime_type,
                "sha256": artifact.sha256,
            }
            for artifact in receipt.artifacts
        ],
        "output_preview": receipt.output_preview,
        "output_watermark": receipt.output_watermark,
        "output_truncated": receipt.output_truncated,
    }
    return {
        "output": json.dumps(result_payload, sort_keys=True, separators=(",", ":")),
        "isError": False,
        "error": None,
        "evidence": {
            "node_id": submission.node_id,
            "request_sha256": receipt.request_sha256,
        },
    }


class ComputeToolExecutor:
    """Serve ``compute_*`` tools through the typed gateway; delegate all others."""

    NAMES = frozenset(COMPUTE_TYPED_TOOLS)

    def __init__(
        self,
        service_factory: Callable[[], Any] | None,
        fallback: Any,
    ) -> None:
        self._service_factory = service_factory
        self._fallback = fallback

    def execute(
        self,
        descriptor: ToolDescriptor,
        call: ToolCall,
        context: OperationContext,
        execution_class: ExecutionClass,
    ) -> ToolExecutionResult:
        name = descriptor.name
        if name not in self.NAMES:
            res: ToolExecutionResult = self._fallback.execute(
                descriptor, call, context, execution_class
            )
            return res
        started = time.monotonic()
        if context.expired:
            return ToolExecutionResult(
                tool_name=name,
                success=False,
                output="operation deadline exceeded",
                error_code="DeadlineExceeded",
                error="operation deadline exceeded",
                duration_ms=0,
            )
        if context.cancellation is not None and context.cancellation.cancelled:
            return ToolExecutionResult(
                tool_name=name,
                success=False,
                output="operation cancelled",
                error_code="Cancelled",
                error="operation cancelled",
                duration_ms=0,
            )
        envelope = compute_result(self._service_factory, name, dict(call.arguments))
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        failed = bool(envelope.get("isError"))
        out_text = str(envelope.get("output") or "")
        code = str(envelope.get("error") or ("error" if failed else ""))
        return ToolExecutionResult(
            tool_name=name,
            success=not failed,
            output=out_text,
            error_code=code if failed else "",
            error=out_text if failed else "",
            duration_ms=elapsed,
            metadata={"evidence": dict(envelope.get("evidence") or {})},
        )


def compute_tool_executor(
    service_factory: Callable[[], Any] | None,
    fallback: Any,
) -> ComputeToolExecutor:
    """Compose ``ComputeToolExecutor`` over ``fallback``."""
    return ComputeToolExecutor(service_factory, fallback)


__all__ = [
    "COMPUTE_TOOL_DESCRIPTORS",
    "COMPUTE_TYPED_TOOLS",
    "COMPUTE_WORKLOADS",
    "ComputeToolExecutor",
    "compute_result",
    "compute_tool_executor",
]
