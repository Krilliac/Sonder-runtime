"""In-process diagnostic report for model-call retries, tool-use recoveries, and circuit breakers."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sonder_runtime.adapters.backup import recent_backup_runs
from sonder_runtime.adapters.extensions.memory_limits import NativeExtensionMemoryLimiter
from sonder_runtime.adapters.git_mutation_guard import guard_snapshot
from sonder_runtime.domain.resilience import GLOBAL_CIRCUIT_BREAKER, GLOBAL_TELEMETRY

if TYPE_CHECKING:
    from sonder_runtime.adapters.persistence.operations_store import OperationsStore


def runtime_resilience_check(
    probe_key: str | None = None,
    *,
    include_backup_runs: bool = False,
    backup_runs_limit: int = 5,
    operations: OperationsStore | None = None,
) -> dict[str, Any]:
    """Return bounded telemetry of model retries, context compactions, arg repairs, loop breaks, and open circuits."""
    telem = GLOBAL_TELEMETRY.snapshot()
    cb = GLOBAL_CIRCUIT_BREAKER.snapshot()
    counters = telem.get("counters") or {}
    recommendations: list[str] = []
    if counters.get("context_compaction_retry", 0) > 0:
        recommendations.append("Context overflows were auto-recovered via compaction; prefer targeted file_read_range / text_search over reading entire large files.")
    if counters.get("repeated_tool_loop_hint", 0) > 0:
        recommendations.append("Repeated identical tool calls were intercepted; call plan_fallback to switch strategies earlier.")
    if counters.get("model_call_failed", 0) > counters.get("model_call_recovered", 0):
        recommendations.append("Unrecovered model-call failures occurred; verify local inference endpoints (:11438 / :11437) with sonder-stack.ps1 -Action Status.")
    open_keys = sorted((cb.get("open_circuits") or {}).keys())
    if open_keys:
        recommendations.append(f"Active circuit breakers open: {', '.join(open_keys)}.")
    result: dict[str, Any] = {
        "ok": True,
        "healthy": not bool(open_keys),
        "telemetry": telem,
        "circuit_breaker": cb,
        "git_mutation_guard": guard_snapshot(redact_paths=True),
        "extension_containment": NativeExtensionMemoryLimiter().containment_capabilities(),
        "recommendations": recommendations,
    }
    if probe_key:
        result["probe"] = {
            "key": probe_key,
            "open": GLOBAL_CIRCUIT_BREAKER.is_open(probe_key),
        }
    if include_backup_runs:
        result["backup_runs"] = recent_backup_runs(
            limit=backup_runs_limit,
            operations=operations,
            redact_paths=True,
        )
    return result


__all__ = ["runtime_resilience_check"]
