"""Saved-workflow use cases independent of MCP and legacy storage modules."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import inspect
import json
import logging
from threading import Lock
from typing import Any
from uuid import uuid4

from ..loop.durable_control import DurableLoopControl
from ..ports.jobs import JobStatus
from ..ports.tool_executor import ToolResult
from ..ports.specialized_lifecycle import CleanupResult
from ..ports.workflows import LoopRunner, WorkflowRepository
from .restart_recovery import RestartRecoveryService

logger = logging.getLogger(__name__)


def _failure(message: object, code: str = "INVALID_INPUT") -> ToolResult:
    return ToolResult(ok=False, output=str(message), error_code=code)


def render_workflow_result(result: ToolResult) -> str:
    """Preserve the historical MCP text while status remains explicitly typed."""
    if result.ok or result.evidence.get("legacy_raw_output") is True:
        return result.output
    return "ERROR: %s" % result.output


def _repository_failure(exc: Exception) -> ToolResult:
    code = (
        "STORAGE_ERROR"
        if isinstance(exc, (OSError, json.JSONDecodeError))
        else "INVALID_INPUT"
    )
    return _failure(exc, code)


class WorkflowService:
    def __init__(
        self,
        repository: WorkflowRepository,
        runner: LoopRunner,
        *,
        loop_control: DurableLoopControl | None = None,
        restart_recovery: (
            RestartRecoveryService
            | Callable[[], RestartRecoveryService]
            | None
        ) = None,
        instance_id: str | None = None,
        owner_stamp: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._loop_control = loop_control or DurableLoopControl()
        self._restart_recovery = restart_recovery
        # Supplies this process's identity (pid, fingerprint, host) so startup
        # recovery can prove an owner gone; without it owners stay unprovable.
        self._owner_stamp = owner_stamp
        self._instance_id = (
            instance_id.strip()
            if isinstance(instance_id, str) and instance_id.strip()
            else f"workflow-instance-{uuid4().hex}"
        )

    @property
    def instance_id(self) -> str:
        return self._instance_id

    def recovery_service(self) -> RestartRecoveryService | None:
        if callable(self._restart_recovery):
            return self._restart_recovery()
        return self._restart_recovery

    def list(self) -> ToolResult:
        try:
            workflows, path = self._repository.ensure()
        except (OSError, ValueError) as exc:
            return _repository_failure(exc)
        return ToolResult(
            ok=True,
            output="workflows: %s\n\n%s" % (
                path, self._repository.format(workflows),
            ),
        )

    def save(
        self, name: str, actions_json: str, description: str = ""
    ) -> ToolResult:
        try:
            parsed = json.loads(actions_json)
        except (json.JSONDecodeError, TypeError) as exc:
            return _failure("actions_json is not valid JSON: %s" % exc)
        actions = parsed.get("actions") if isinstance(parsed, dict) else parsed
        try:
            workflow, path = self._repository.save(name, actions, description)
            normalized = self._repository.normalize_name(name)
        except (OSError, ValueError) as exc:
            return _repository_failure(exc)
        return ToolResult(
            ok=True,
            output="Saved workflow '%s' to %s (%d actions)." % (
                normalized, path, len(workflow["actions"]),
            ),
        )

    def run(
        self,
        name: str,
        dispatch: Callable[[dict], dict],
        *,
        max_iterations: int = 1,
        stop_on_failure: bool = True,
        stop_on_success: bool = False,
        delay_seconds: float = 0,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ToolResult:
        try:
            workflow = self._repository.get(name)
        except (OSError, ValueError) as exc:
            return _repository_failure(exc)
        if workflow is None:
            return _failure("no workflow named '%s'." % name, "NOT_FOUND")
        normalized_name = self._repository.normalize_name(name)
        node_id = "workflow:%s:%s" % (
            normalized_name, uuid4().hex,
        )
        node = self._loop_control.cancellation.create_child(node_id=node_id)
        try:
            recovery = self.recovery_service()
        except Exception:
            logger.warning(
                "workflow restart recovery unavailable for %s; continuing without snapshots",
                node_id,
                exc_info=True,
            )
            recovery = None
        owner: dict[str, Any] = {}
        if recovery is not None and self._owner_stamp is not None:
            try:
                owner = dict(self._owner_stamp())
            except Exception:
                logger.warning(
                    "workflow owner stamp unavailable for %s; owner stays unprovable",
                    node_id,
                    exc_info=True,
                )
        completed_steps = 0
        recovery_lock = Lock()
        total_actions = (
            len(workflow["actions"])
            if isinstance(workflow.get("actions"), list)
            else 0
        )
        if recovery is not None:
            try:
                recovery.start(
                    normalized_name,
                    node_id,
                    instance_id=self._instance_id,
                    state={
                        "completed_steps": 0,
                        "max_iterations": max_iterations,
                        "total_actions": total_actions,
                    },
                    owner=owner,
                )
            except Exception:
                logger.warning(
                    "workflow restart recovery start snapshot failed for %s; continuing without snapshots",
                    node_id,
                    exc_info=True,
                )
                recovery = None

        def finish_recovery(
            status: JobStatus,
            *,
            result_payload: object = None,
            error_message: str = "",
        ) -> None:
            if recovery is None:
                return
            with recovery_lock:
                try:
                    recovery.finish(
                        node_id,
                        instance_id=self._instance_id,
                        status=status,
                        result=result_payload,
                        error=error_message,
                    )
                except Exception:
                    logger.warning(
                        "workflow restart recovery finish snapshot failed for %s; continuing run",
                        node_id,
                        exc_info=True,
                    )

        def durable_cancel_check() -> bool:
            if node.cancelled:
                return True
            if cancel_check is None:
                return False
            try:
                requested = bool(cancel_check())
            except Exception:
                requested = True
            if requested:
                node.cancel(reason="workflow cancellation requested")
            return node.cancelled

        cleanup = getattr(self._runner, "cleanup", None)
        if not callable(cleanup):
            cleanup = lambda _timeout: CleanupResult(
                "workflow-loop", True, True, "loop runner has no external resources"
            )
        self._loop_control.bind(
            node_id,
            "workflow-loop:%s" % node_id,
            cancel=lambda _reason: True,
            cleanup=cleanup,
        )
        options = {
            "max_iterations": max_iterations,
            "stop_on_failure": stop_on_failure,
            "stop_on_success": stop_on_success,
            "delay_seconds": delay_seconds,
        }
        try:
            parameters = inspect.signature(self._runner.run).parameters
            accepts_cancel_check = (
                "cancel_check" in parameters
                or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
            )
        except (TypeError, ValueError):
            accepts_cancel_check = True
        if accepts_cancel_check:
            options["cancel_check"] = durable_cancel_check
        def tracked_dispatch(action: dict) -> dict:
            nonlocal completed_steps
            step_result = dispatch(action)
            action_type = (
                action.get("type", "") if isinstance(action, dict) else ""
            )
            step_ok = (
                isinstance(step_result, dict)
                and step_result.get("ok") is True
            )
            with recovery_lock:
                completed_steps += 1
                step_number = completed_steps
                if recovery is not None:
                    try:
                        recovery.checkpoint(
                            node_id,
                            instance_id=self._instance_id,
                            next_step=step_number,
                            state={
                                "completed_steps": step_number,
                                "max_iterations": max_iterations,
                                "total_actions": total_actions,
                                "last_action_type": str(action_type),
                                "last_action_ok": step_ok,
                            },
                            owner=owner,
                        )
                    except Exception:
                        logger.warning(
                            "workflow restart recovery checkpoint failed for %s; continuing run",
                            node_id,
                            exc_info=True,
                        )
            return step_result

        effective_dispatch = tracked_dispatch if recovery is not None else dispatch
        try:
            result = self._runner.run(
                workflow["actions"],
                effective_dispatch,
                **options,
            )
        except Exception as exc:
            error_detail = f"{exc.__class__.__name__}: {exc}"
            finish_recovery(
                JobStatus.FAILED,
                error_message=error_detail.strip() or "workflow runner failed",
            )
            return _failure(
                f"workflow runner failed: {error_detail}",
                "WORKFLOW_ERROR",
            )
        if not isinstance(result, dict):
            finish_recovery(
                JobStatus.FAILED,
                error_message="workflow runner returned an invalid result",
            )
            return _failure(
                "workflow runner returned an invalid result",
                "WORKFLOW_ERROR",
            )
        cancellation_evidence = {}
        cancellation_error = ""
        if result.get("cancelled") is True:
            if not node.cancelled:
                node.cancel(reason="workflow loop reported cancellation")
            cleanup_error = ""
            try:
                reports = self._loop_control.cancel_and_cleanup(
                    node_id, reason="workflow cancellation cleanup", timeout=0
                )
                cleanup_complete = bool(reports) and all(
                    report.conforms for report in reports
                )
            except Exception as exc:
                reports = ()
                cleanup_complete = False
                cleanup_error = "%s: %s" % (exc.__class__.__name__, exc)
            cancellation_evidence = {
                "cancelled": True,
                "cleanup_complete": cleanup_complete,
                **({"cleanup_error": cleanup_error} if cleanup_error else {}),
                "reports": [
                    {
                        "target_id": report.target_id,
                        "cancelled": report.cancelled,
                        "quiescent": report.quiescent,
                        "resources_released": report.resources_released,
                        "detail": report.detail,
                    }
                    for report in reports
                ],
            }
            if not cleanup_complete:
                cancellation_error = "CLEANUP_INCOMPLETE"
        header = "workflow: %s\n%s\n" % (
            normalized_name,
            workflow.get("description") or "(no description)",
        )
        ok = result.get("ok") is True
        if recovery is not None:
            if result.get("cancelled") is True:
                cancel_reason = (
                    cancellation_error
                    or str(result.get("stop_reason") or "")
                ).strip() or "workflow cancelled"
                finish_recovery(JobStatus.CANCELLED, error_message=cancel_reason)
            elif ok:
                with recovery_lock:
                    final_steps = completed_steps
                finish_recovery(
                    JobStatus.SUCCEEDED,
                    result_payload={
                        "ok": True,
                        "completed_steps": final_steps,
                        "iterations": len(result.get("iterations") or ()),
                        "stop_reason": str(result.get("stop_reason") or ""),
                    },
                )
            else:
                fail_reason = (
                    str(result.get("stop_reason") or "").strip()
                    or "workflow failed"
                )
                finish_recovery(JobStatus.FAILED, error_message=fail_reason)
        return ToolResult(
            ok=ok,
            output=header + self._runner.format(result),
            error_code="" if ok else (cancellation_error or (
                "CANCELLED" if result.get("cancelled") else "WORKFLOW_FAILED"
            )),
            # Legacy MCP workflow_run returned the formatted loop report even
            # when an action failed; keep that wire text while exposing typed
            # failure to application callers.
            evidence={
                "legacy_raw_output": True,
                "workflow_execution_id": node_id,
                **(
                    {"workflow_cancellation": cancellation_evidence}
                    if cancellation_evidence
                    else {}
                ),
            },
        )

    def delete(self, name: str) -> ToolResult:
        try:
            existed, path = self._repository.delete(name)
            normalized = self._repository.normalize_name(name)
        except (OSError, ValueError) as exc:
            return _repository_failure(exc)
        if not existed:
            return ToolResult(
                ok=True,
                output=(
                    "No workflow named '%s' existed. File unchanged except "
                    "normalization: %s" % (name, path)
                ),
            )
        return ToolResult(
            ok=True,
            output="Deleted workflow '%s' from %s." % (normalized, path),
        )
