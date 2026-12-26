"""Bounded ``reprompt_watch`` MCP tool (auto-discovered ``*_agent_tools`` registrar).

Allows agents inside Sonder to inspect status, arm/pause/resume autonomous
RePrompt continuation, or register CI/task/file/timer wakeup watches cleanly.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, TypeVar

from ..adapters.ci_watch_runner import default_ci_runner
from ..adapters.task_watch_lookup import default_task_status_lookup
from ..application.lifecycle_hooks import RePromptWakeupService
from ..domain.reprompt_wakeup import (
    MAX_OBJECTIVE_CHARS,
    MAX_PROMPT_CHARS,
    MAX_REPROMPTS_CAP,
    MIN_REPROMPTS_CAP,
    sanitize_summary,
)

REPROMPT_WATCH_SCHEMA = "sonder.reprompt-watch.v1"
VALID_ACTIONS = frozenset({
    "status",
    "arm_reprompt",
    "watch",
    "pause",
    "resume",
    "cancel",
    "set_dag",
    "clear_dag",
    "dag_status",
})

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_SERVICE: RePromptWakeupService | None = None
_SCOPED_SERVICES: OrderedDict[str, RePromptWakeupService] = OrderedDict()
_MAX_SCOPED_SERVICES = 64
_MAX_SCOPE_KEY_CHARS = 128

_F = TypeVar("_F", bound=Callable[..., object])


class _McpServer(Protocol):
    def tool(self) -> Callable[[_F], _F]: ...


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": sanitize_summary(message, max_chars=240)}}


def _get_default_service() -> RePromptWakeupService:
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = RePromptWakeupService(
                workspace_root=Path.cwd(),
                ci_runner=default_ci_runner,
                task_status_lookup=default_task_status_lookup,
                auto_start_watcher=True,
            )
        return _DEFAULT_SERVICE


def _validate_scope_part(name: str, value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    cleaned = value.strip()
    if len(cleaned) > _MAX_SCOPE_KEY_CHARS:
        raise ValueError(f"{name} exceeds {_MAX_SCOPE_KEY_CHARS} chars")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{name} contains invalid control characters")
    return cleaned


def _is_service_idle(svc: RePromptWakeupService) -> bool:
    if svc.list_watches():
        return False
    if svc.pending_count() > 0:
        return False
    return not bool(svc.reprompt_status().get("armed"))


def _get_service_for_scope(session_id: str = "", scope_id: str = "") -> RePromptWakeupService:
    clean_session = _validate_scope_part("session_id", session_id)
    clean_scope = _validate_scope_part("scope_id", scope_id)
    if not clean_session and not clean_scope:
        return _get_default_service()
    key = f"{len(clean_session)}:{clean_session}|{len(clean_scope)}:{clean_scope}"
    with _DEFAULT_LOCK:
        existing = _SCOPED_SERVICES.get(key)
        if existing is not None:
            _SCOPED_SERVICES.move_to_end(key)
            return existing
    # Construct outside _DEFAULT_LOCK so watcher thread startup never blocks peers.
    candidate = RePromptWakeupService(
        workspace_root=Path.cwd(),
        ci_runner=default_ci_runner,
        task_status_lookup=default_task_status_lookup,
        auto_start_watcher=False,
    )
    evicted: RePromptWakeupService | None = None
    chosen: RePromptWakeupService
    created = False
    limit_hit = False
    with _DEFAULT_LOCK:
        existing = _SCOPED_SERVICES.get(key)
        if existing is not None:
            _SCOPED_SERVICES.move_to_end(key)
            chosen = existing
        else:
            if len(_SCOPED_SERVICES) >= _MAX_SCOPED_SERVICES:
                evict_key: str | None = None
                for k, svc in _SCOPED_SERVICES.items():
                    if _is_service_idle(svc):
                        evict_key = k
                        break
                if evict_key is None:
                    limit_hit = True
                    chosen = candidate
                else:
                    evicted = _SCOPED_SERVICES.pop(evict_key)
            if not limit_hit:
                _SCOPED_SERVICES[key] = candidate
                chosen = candidate
                created = True
    if evicted is not None:
        evicted.close()
    if limit_hit:
        candidate.close()
        raise RuntimeError("active scoped watch session limit reached")
    if created:
        chosen.start_watcher()
    else:
        candidate.close()
    return chosen


def reset_default_service_for_tests() -> None:
    global _DEFAULT_SERVICE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is not None:
            _DEFAULT_SERVICE.close()
        _DEFAULT_SERVICE = None
        scoped = list(_SCOPED_SERVICES.values())
        _SCOPED_SERVICES.clear()
    for svc in scoped:
        svc.close()


def run_reprompt_watch(
    arguments: Mapping[str, Any],
    *,
    service: RePromptWakeupService | None = None,
    session_id: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any]:
    """Execute one bounded ``reprompt_watch`` action with strict validation."""
    if not isinstance(arguments, Mapping):
        return _error("invalid_arguments", "arguments must be an object")
    raw_action = arguments.get("action", "status")
    if not isinstance(raw_action, str):
        return _error("invalid_arguments", "action must be a string")
    action = raw_action.strip().lower()
    if action not in VALID_ACTIONS:
        return _error("invalid_arguments", f"unsupported action: {action}")

    if service is not None:
        svc = service
    else:
        try:
            eff_session = (
                _validate_scope_part("session_id", session_id)
                if session_id is not None
                else _validate_scope_part("session_id", arguments.get("session_id"))
            )
            eff_scope = (
                _validate_scope_part("scope_id", scope_id)
                if scope_id is not None
                else _validate_scope_part("scope_id", arguments.get("scope_id"))
            )
        except ValueError as exc:
            return _error("invalid_arguments", str(exc))
        try:
            svc = _get_service_for_scope(eff_session, eff_scope)
        except RuntimeError:
            return _error("limit_exceeded", "active scoped watch session limit reached")
    try:
        if action == "status":
            planner_info = svc.planner_forecast()
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "reprompt": svc.reprompt_status(),
                "watches": list(svc.list_watches()),
                "pending_wakeups": svc.pending_count(),
                "dag": svc.dag_status(),
                "planner_backend": str(planner_info.get("planner_backend") or "p4_conformal_ctw"),
                "planner": planner_info,
                "prefetch_hint": planner_info.get("prefetch_hint"),
            }
        if action == "dag_status":
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "dag": svc.dag_status(),
            }
        if action == "set_dag":
            raw_deps = arguments.get("dependencies")
            if not isinstance(raw_deps, Mapping):
                return _error("invalid_arguments", "dependencies must be an object mapping node ids to lists")
            status = svc.set_dag(raw_deps)
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "dag": status,
            }
        if action == "arm_reprompt":
            raw_obj = arguments.get("objective", "")
            if raw_obj is None:
                raw_obj = ""
            if not isinstance(raw_obj, str):
                return _error("invalid_arguments", "objective must be a string")
            if len(raw_obj) > MAX_OBJECTIVE_CHARS:
                return _error(
                    "invalid_arguments",
                    f"objective exceeds {MAX_OBJECTIVE_CHARS} chars",
                )
            objective = raw_obj
            raw_max = arguments.get("max_reprompts")
            max_reprompts: int | None = None
            if raw_max is not None:
                if isinstance(raw_max, bool) or not isinstance(raw_max, int):
                    return _error("invalid_arguments", "max_reprompts must be an integer")
                if not (MIN_REPROMPTS_CAP <= raw_max <= MAX_REPROMPTS_CAP):
                    return _error(
                        "invalid_arguments",
                        f"max_reprompts must be between {MIN_REPROMPTS_CAP} and {MAX_REPROMPTS_CAP}",
                    )
                max_reprompts = raw_max
            status = svc.arm(objective, max_reprompts=max_reprompts)
            return {"ok": True, "schema": REPROMPT_WATCH_SCHEMA, "reprompt": status}
        if action == "pause":
            raw_reason = arguments.get("reason", "paused")
            if raw_reason is None:
                raw_reason = "paused"
            if not isinstance(raw_reason, str) or len(raw_reason) > 240:
                return _error("invalid_arguments", "reason must be a string of at most 240 chars")
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "reprompt": svc.pause(raw_reason or "paused"),
            }
        if action == "resume":
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "reprompt": svc.resume(),
            }
        if action == "cancel":
            raw_wid = arguments.get("watch_id")
            if raw_wid is not None and not isinstance(raw_wid, str):
                return _error("invalid_arguments", "watch_id must be a string")
            if isinstance(raw_wid, str) and len(raw_wid) > 64:
                return _error("invalid_arguments", "watch_id exceeds 64 chars")
            if isinstance(raw_wid, str) and raw_wid.strip():
                removed = svc.cancel_watch(raw_wid.strip())
                return {
                    "ok": True,
                    "schema": REPROMPT_WATCH_SCHEMA,
                    "removed_watches": removed,
                }
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "reprompt": svc.cancel(),
                "removed_watches": svc.cancel_watch("all"),
            }
        if action == "clear_dag":
            svc.clear_dag()
            return {
                "ok": True,
                "schema": REPROMPT_WATCH_SCHEMA,
                "dag": svc.dag_status(),
            }

        # action == "watch"
        raw_kind = arguments.get("kind", "")
        if not isinstance(raw_kind, str):
            return _error("invalid_arguments", "kind must be a string")
        kind = raw_kind.strip().lower()
        raw_resume = arguments.get("resume_prompt", "")
        if raw_resume is None:
            raw_resume = ""
        if not isinstance(raw_resume, str) or len(raw_resume) > MAX_PROMPT_CHARS:
            return _error(
                "invalid_arguments",
                f"resume_prompt must be a string of at most {MAX_PROMPT_CHARS} chars",
            )
        resume_prompt = raw_resume
        timeout_raw = arguments.get("timeout_seconds", 1800.0)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
            return _error("invalid_arguments", "timeout_seconds must be a number")
        timeout_seconds = float(timeout_raw)

        if kind == "ci":
            spec = svc.add_ci_watch(
                repo=str(arguments.get("repo") or ""),
                branch=str(arguments.get("branch") or ""),
                head_sha=str(arguments.get("head_sha") or ""),
                timeout_seconds=timeout_seconds,
                allow_empty=bool(arguments.get("allow_empty", False)),
                resume_prompt=resume_prompt,
                subgoal_id=str(arguments.get("subgoal_id") or ""),
            )
        elif kind == "task":
            spec = svc.add_task_watch(
                str(arguments.get("task_id") or ""),
                timeout_seconds=timeout_seconds,
                resume_prompt=resume_prompt,
                subgoal_id=str(arguments.get("subgoal_id") or ""),
            )
        elif kind == "file":
            spec = svc.add_file_watch(
                str(arguments.get("relpath") or ""),
                timeout_seconds=timeout_seconds,
                resume_prompt=resume_prompt,
                subgoal_id=str(arguments.get("subgoal_id") or ""),
            )
        elif kind == "timer":
            raw_delay = arguments.get("delay_seconds")
            if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float)):
                return _error("invalid_arguments", "delay_seconds must be a number")
            spec = svc.add_timer_watch(
                float(raw_delay),
                timeout_seconds=timeout_seconds,
                resume_prompt=resume_prompt,
                subgoal_id=str(arguments.get("subgoal_id") or ""),
            )
        else:
            return _error("invalid_arguments", f"unsupported watch kind: {kind}")

        return {"ok": True, "schema": REPROMPT_WATCH_SCHEMA, "watch": spec.as_dict()}
    except ValueError as exc:
        return _error("invalid_arguments", str(exc))
    except Exception as exc:  # noqa: BLE001
        return _error("internal_error", f"internal error ({type(exc).__name__})")


def native_reprompt_watch(
    arguments: Mapping[str, Any],
    *,
    session_id: str | None = None,
    scope_id: str | None = None,
) -> dict[str, Any]:
    """Native MCP transport wrapper for ``reprompt_watch``."""
    result = run_reprompt_watch(arguments, session_id=session_id, scope_id=scope_id)
    failed = not bool(result.get("ok"))
    return {
        "output": json.dumps(result, ensure_ascii=False),
        "isError": failed,
        "error": "tool_refused" if failed else None,
        "evidence": {"tool": "reprompt_watch", "schema": REPROMPT_WATCH_SCHEMA},
    }


def register(mcp: _McpServer, record: Callable[..., Any] | None) -> None:
    """Register the ``reprompt_watch`` MCP tool."""

    @mcp.tool()
    def reprompt_watch(
        action: str = "status",
        kind: str = "",
        objective: str = "",
        max_reprompts: int | None = None,
        repo: str = "",
        branch: str = "",
        head_sha: str = "",
        task_id: str = "",
        relpath: str = "",
        delay_seconds: float | None = None,
        timeout_seconds: float = 1800.0,
        allow_empty: bool = False,
        resume_prompt: str = "",
        watch_id: str = "",
        subgoal_id: str = "",
        session_id: str = "",
        scope_id: str = "",
        dependencies: dict[str, list[str]] | None = None,
    ) -> str:
        """Manage RePrompt continuation and async-wait wakeup watches (ci, task, file, timer)."""
        started = time.time()
        args: dict[str, Any] = {
            "action": action,
            "kind": kind,
            "objective": objective,
            "repo": repo,
            "branch": branch,
            "head_sha": head_sha,
            "task_id": task_id,
            "relpath": relpath,
            "timeout_seconds": timeout_seconds,
            "allow_empty": allow_empty,
            "resume_prompt": resume_prompt,
            "watch_id": watch_id,
            "subgoal_id": subgoal_id,
            "session_id": session_id,
            "scope_id": scope_id,
        }
        if dependencies is not None:
            args["dependencies"] = dependencies
        if max_reprompts is not None:
            args["max_reprompts"] = max_reprompts
        if delay_seconds is not None:
            args["delay_seconds"] = delay_seconds
        payload = run_reprompt_watch(args)
        output = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        if record is not None:
            record(
                "reprompt_watch",
                {"action": action, "kind": kind},
                ok=bool(payload.get("ok")),
                started=started,
                summary=str(action)[:200],
                output=output,
            )
        return output


__all__ = [
    "REPROMPT_WATCH_SCHEMA",
    "VALID_ACTIONS",
    "native_reprompt_watch",
    "register",
    "reset_default_service_for_tests",
    "run_reprompt_watch",
]
