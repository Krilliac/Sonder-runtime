"""Execution backend for ``ChatToolTurn`` tool calls (``run_code``, ``tool_search``, workspace)."""
from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sonder_runtime.adapters.security import role_tool_policy
from sonder_runtime.application.agents.delegation_runtime import can_delegate
from sonder_runtime.application.chat.tool_loop import _accepts_kwarg
from sonder_runtime.domain.agents.delegation import DELEGATION_TOOLS
from sonder_runtime.domain.agents.tool_help import match_catalog_tools, tool_help_text
from sonder_runtime.domain.chat_tools import (
    catalog_entry_to_ollama_tool,
    run_clock_now_tool,
    run_final_tool,
    run_generate_thinking_tool,
    tool_backend_label,
)
from sonder_runtime.domain.cloud_access import LEGACY_ERROR_PREFIX, has_legacy_error_prefix


@dataclass(frozen=True)
class ToolExecutionResult:
    """Bounded observation and receipt fields for one executed chat tool call."""

    ok: bool
    output: str
    backend: str
    duration_ms: int = 0
    exit_code: int | None = None
    timed_out: bool = False
    stdout_preview: str = ""
    stderr_preview: str = ""
    reason: str = ""


def _filtered_catalog(
    catalog: Mapping[str, Any],
    blocked_tools: frozenset[str],
    permission_policy: Any,
) -> dict[str, Any]:
    mode = ""
    try:
        mode = str(permission_policy.current_mode() or "")
    except Exception:
        mode = ""
    allow_delegation = can_delegate()
    out: dict[str, Any] = {}
    for name, meta in (catalog or {}).items():
        if name in blocked_tools or str(name).startswith("admin_"):
            continue
        if not allow_delegation and name in DELEGATION_TOOLS:
            continue
        if role_tool_policy.agent_refusal(name):
            continue
        if mode == "plan":
            try:
                if not permission_policy.decide(name, interactive=False, record=False).allowed:
                    continue
            except Exception:
                continue
        out[name] = meta
    return out


def format_agent_gate_refusal(name: str, decision: Any) -> str:
    """Render the standing HOST POLICY observation for a permission gate denial."""
    if getattr(decision, "source", "") == "fence":
        msg = (
            f"{LEGACY_ERROR_PREFIX} HOST POLICY: tool '{name}' is refused because this worker's "
            f"authority to produce effects is gone ({decision.reason}). Stop and report what "
            "was and was not done; do not retry."
        )
        return msg
    remedy = ""
    if getattr(decision, "call_id", "") and getattr(decision, "source", "") == "unattended":
        call = decision.call_id
        remedy = (
            f" This exact call is recorded as pending call {call}; an operator can "
            f"approve it once at the console (/approve {call}), or over HTTP when "
            f"authenticated as an admin (POST /v1/approvals/{call}, or "
            f"POST /v1/approvals/deny/{call} to decline; local-open servers refuse HTTP "
            "approvals), after which one unchanged retry runs."
        )
    msg = (
        f"{LEGACY_ERROR_PREFIX} HOST POLICY: tool '{name}' is refused by the active permission "
        f"gate ({decision.reason}, mode={decision.mode}, risk={decision.risk}). This is the host's "
        "standing policy, not a transient failure: retrying it unchanged will be refused again. "
        "Do not route around this refusal with another tool or a host program; "
        f"finalize with what you have and say what was refused.{remedy}"
    )
    return msg


class ChatRunBackend:
    """Dispatches chat tool calls through host permission gates and runtime executors."""

    def __init__(
        self,
        *,
        dispatch_agent_tool: Callable[..., str],
        catalog_provider: Callable[[], Mapping[str, Any]],
        permission_policy: Any,
        blocked_tools: frozenset[str],
        container_active: Callable[[], bool] | None = None,
        project_root: str = "",
    ) -> None:
        self._dispatch_agent_tool = dispatch_agent_tool
        self._catalog_provider = catalog_provider
        self._permission_policy = permission_policy
        self._blocked_tools = frozenset(blocked_tools)
        self._container_active = container_active
        self._project_root = str(project_root or "")

    def backend_for(self, tool_name: str) -> str:
        active = False
        if self._container_active is not None:
            try:
                active = bool(self._container_active())
            except Exception:
                active = False
        return tool_backend_label(tool_name, container_active=active)

    def resolve_catalog_tool(self, tool_name: str) -> dict[str, Any] | None:
        """Return a sanitized OpenAI/Ollama schema if ``tool_name`` is permitted in the catalog."""
        name = str(tool_name or "").strip().lstrip("/")
        if not name or name in {"tool_search", "tool_help", "docs"}:
            return None
        catalog = _filtered_catalog(
            self._catalog_provider(), self._blocked_tools, self._permission_policy,
        )
        entry = catalog.get(name)
        if not isinstance(entry, Mapping):
            return None
        return catalog_entry_to_ollama_tool(name, entry)

    def search_catalog_tools(
        self,
        *,
        query: str = "",
        name: str = "",
        limit: int = 8,
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        """Search the filtered catalog and return ``(ok, help_text, matched_ollama_tools)``."""
        catalog = _filtered_catalog(
            self._catalog_provider(), self._blocked_tools, self._permission_policy,
        )
        target_name = str(name or "").strip()
        query_text = str(query or "").strip()
        if target_name and target_name not in catalog:
            return False, f"{LEGACY_ERROR_PREFIX} tool '{target_name}' is not available in this turn.", []
        help_fn: Any = tool_help_text
        text = str(help_fn(name=target_name, query=query_text or ("" if target_name else "read"), catalog=catalog))
        ok = not has_legacy_error_prefix(text)
        matched_names = match_catalog_tools(
            name=target_name,
            query=query_text or ("" if target_name else "read"),
            catalog=catalog,
            limit=limit,
        )
        schemas = [
            catalog_entry_to_ollama_tool(matched, catalog[matched])
            for matched in matched_names
            if matched in catalog and isinstance(catalog[matched], Mapping)
        ]
        return ok, text, schemas

    def execute(self, tool_name: str, args: Mapping[str, Any]) -> ToolExecutionResult:
        started = time.monotonic()
        backend = self.backend_for(tool_name)
        name = str(tool_name or "").strip().lstrip("/")
        if name == "generate_thinking":
            return ToolExecutionResult(
                ok=True,
                output=run_generate_thinking_tool(args),
                backend=backend,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        if name == "final":
            final_ok, final_output = run_final_tool(args)
            return ToolExecutionResult(
                ok=final_ok,
                output=final_output,
                backend=backend,
                duration_ms=int((time.monotonic() - started) * 1000),
                reason="" if final_ok else final_output[:200],
            )
        if name == "clock_now":
            return ToolExecutionResult(
                ok=True,
                output=run_clock_now_tool(args),
                backend=backend,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        if name == "docs":
            query = str(args.get("query") or args.get("q") or "").strip()
            raw_limit = args.get("limit")
            try:
                limit = int(raw_limit) if raw_limit is not None and type(raw_limit) is not bool else 6
            except (TypeError, ValueError, OverflowError):
                limit = 6
            limit = max(1, min(limit, 12))
            ok, text, _matched = self.search_catalog_tools(query=query, limit=limit)
            return ToolExecutionResult(
                ok=ok,
                output=text,
                backend=backend,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        if name in {"tool_search", "tool_help"}:
            query = str(args.get("query") or args.get("q") or "").strip()
            target_name = str(args.get("name") or "").strip()
            catalog = _filtered_catalog(
                self._catalog_provider(), self._blocked_tools, self._permission_policy,
            )
            if target_name and target_name not in catalog:
                text = f"{LEGACY_ERROR_PREFIX} tool '{target_name}' is not available in this turn."
                ok = False
            else:
                help_fn: Any = tool_help_text
                text = str(help_fn(name=target_name, query=query or "read", catalog=catalog))
                ok = not has_legacy_error_prefix(text)
            return ToolExecutionResult(
                ok=ok,
                output=text,
                backend=backend,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        extra_roots = self._project_root if self._project_root else ""
        raw = str(
            self._dispatch_agent_tool(
                name,
                dict(args),
                allow_web=True,
                read_only=False,
                allow_location=False,
                repository_extra_roots=extra_roots,
            )
            or ""
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        ok = not has_legacy_error_prefix(raw) and not raw.lstrip().startswith("refused")
        timed_out = bool(re.search(r"(?im)(?:^status:\s*timed[_ ]?out\b|\btimed out\b)", raw))
        exit_code: int | None = None
        rc_match = re.search(r"(?im)^[ \t]*returncode:\s*(-?\d+)\b", raw)
        if rc_match is not None:
            try:
                exit_code = int(rc_match.group(1))
            except ValueError:
                exit_code = None
        if ok and name in {
            "run_code", "run_project", "script_run", "workspace_run",
            "test_run", "lint_run", "format_code", "typecheck_run", "build_run",
        }:
            if (
                timed_out
                or (exit_code is not None and exit_code != 0)
                or re.search(r"(?im)^[ \t]*status:\s*(?:failed|error|timed[_ ]?out)\b", raw)
                or re.search(r"(?im)^[ \t]*ok:\s*false\b", raw)
            ):
                ok = False
        if exit_code is None and ok:
            exit_code = 0
        return ToolExecutionResult(
            ok=ok,
            output=raw,
            backend=backend,
            duration_ms=duration_ms,
            exit_code=exit_code,
            timed_out=timed_out,
            stdout_preview=raw[:500] if ok else "",
            stderr_preview=raw[:500] if not ok else "",
            reason="" if ok else raw[:240],
        )


def resolve_agent_project_scope(project: object) -> tuple[str, str]:
    """Resolve a project directory while preserving bare checklist namespaces."""
    from sonder_runtime.adapters.filesystem import file_ops as _file_ops

    text = str(project or "").strip()
    if not text:
        return "", ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        msg = f"{LEGACY_ERROR_PREFIX} invalid agent project root: control characters are not permitted"
        return "", msg
    try:
        cleaned = _file_ops._reject_network_path(text)
        expanded = os.path.expanduser(cleaned)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in expanded):
            msg = f"{LEGACY_ERROR_PREFIX} invalid agent project root: control characters are not permitted"
            return "", msg
        expanded = _file_ops._reject_network_path(expanded)
        candidate = os.path.realpath(os.path.abspath(expanded))
        if os.path.isdir(candidate):
            return candidate, ""
        path_like = (
            os.path.isabs(expanded)
            or bool(re.match(r"^[A-Za-z]:", expanded))
            or expanded.startswith((".", "~"))
            or "/" in expanded
            or "\\" in expanded
            or os.path.exists(candidate)
        )
        if path_like:
            msg = f"{LEGACY_ERROR_PREFIX} invalid agent project root: path does not name an existing directory: {candidate}"
            return "", msg
    except (OSError, ValueError) as exc:
        msg = f"{LEGACY_ERROR_PREFIX} invalid agent project root: {exc}"
        return "", msg
    return "", ""


def _safe_token_count(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else 0
    try:
        parsed = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return max(0, int(parsed)) if math.isfinite(parsed) else 0


def _extract_backend_usage(out: Any) -> dict[str, int]:
    if not isinstance(out, Mapping):
        return {"tokens_in": 0, "tokens_out": 0}
    usage_obj = out.get("usage")
    usage_map: Mapping[str, Any] = usage_obj if isinstance(usage_obj, Mapping) else {}
    tokens_in = 0
    for candidate in (
        out.get("prompt_eval_count"),
        usage_map.get("tokens_in"),
        usage_map.get("prompt_tokens"),
        usage_map.get("prompt_eval_count"),
        usage_map.get("input_tokens"),
        out.get("prompt_tokens"),
    ):
        val = _safe_token_count(candidate)
        if val > 0:
            tokens_in = val
            break
    tokens_out = 0
    for candidate in (
        out.get("eval_count"),
        usage_map.get("tokens_out"),
        usage_map.get("completion_tokens"),
        usage_map.get("eval_count"),
        usage_map.get("output_tokens"),
        out.get("completion_tokens"),
    ):
        val = _safe_token_count(candidate)
        if val > 0:
            tokens_out = val
            break
    return {"tokens_in": tokens_in, "tokens_out": tokens_out}


_KNOWN_FINISH_REASONS = frozenset({
    "stop", "length", "content_filter", "tool_calls", "function_call",
})


def _extract_finish_reason(out: Any) -> str:
    if not isinstance(out, Mapping):
        return ""
    candidates: list[Any] = [out.get("finish_reason"), out.get("done_reason")]
    choices = out.get("choices")
    if isinstance(choices, (list, tuple)) and choices and isinstance(choices[0], Mapping):
        candidates.append(choices[0].get("finish_reason"))
    for raw in candidates:
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in _KNOWN_FINISH_REASONS:
                return norm
    return ""


def run_chat_tool_turn(
    turn: Any,
    *,
    chat_request: Callable[..., tuple[dict[str, Any], Any]],
    model: str,
    cloud: bool,
    options: Mapping[str, Any],
    keep_alive: Any,
    system: str,
    prompt: str,
    history: list[dict[str, Any]] | None,
) -> Any:
    """Execute ``turn`` against ``server._chat_request`` and return ``ChatToolOutcome``."""
    accepts_timeout = _accepts_kwarg(chat_request, "timeout")
    accepts_cancel = _accepts_kwarg(chat_request, "cancel_check")

    def step(
        messages: list[dict[str, Any]],
        tools_payload: list[dict[str, Any]] | None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": dict(options),
        }
        if not cloud and keep_alive is not None:
            payload["keep_alive"] = keep_alive
        call_kwargs: dict[str, Any] = {
            "model": model,
            "cloud": cloud,
            "tools": tools_payload,
            "return_message": True,
            "accept_native_tool_calls": True,
        }
        if timeout is not None and math.isfinite(timeout):
            bounded_timeout = max(0.001, float(timeout))
            if accepts_timeout:
                call_kwargs["timeout"] = bounded_timeout
        is_aborted_fn = getattr(turn, "_is_aborted", None)
        if accepts_cancel and callable(is_aborted_fn):
            call_kwargs["cancel_check"] = is_aborted_fn
        out, message = chat_request(payload, **call_kwargs)
        msg_dict = message if isinstance(message, Mapping) else {"role": "assistant", "content": str(message or "")}
        out_map: Mapping[str, Any] = out if isinstance(out, Mapping) else {}
        meta: dict[str, Any] = {"model": out_map.get("model") or model}
        finish_reason = _extract_finish_reason(out_map)
        if finish_reason:
            meta["finish_reason"] = finish_reason
            meta["done_reason"] = finish_reason
        return {
            "message": dict(msg_dict),
            "usage": _extract_backend_usage(out_map),
            "meta": meta,
        }

    return turn.run(step, system=system, prompt=prompt, history=history)


def maybe_answer_chat_tools(
    *,
    chat_request: Callable[..., tuple[dict[str, Any], Any]],
    model: str,
    cloud: bool,
    temperature: float | None,
    num_predict: int,
    num_ctx: int | None,
    keep_alive: Any,
    local_options_fn: Callable[..., Mapping[str, Any]],
    system: str,
    prompt: str,
    history: list[dict[str, Any]] | None,
    top_k: int | None = None,
) -> tuple[bool, str | None]:
    """If an active ``ChatToolTurn`` with callable tools is bound, run it and return ``(True, content)``."""
    from sonder_runtime.application.chat import tool_loop as _chat_tool_loop
    active = _chat_tool_loop.current_turn()
    if active is None or not active.manifest.tools:
        return False, None
    tool_opts = (
        {"num_predict": num_predict, **({} if temperature is None else {"temperature": temperature})}
        if cloud else local_options_fn(temperature, num_predict, num_ctx)
    )
    if top_k is not None:  # unset: send none, the model default applies
        tool_opts = {**tool_opts, "top_k": top_k}
    outcome = run_chat_tool_turn(
        active,
        chat_request=chat_request,
        model=model,
        cloud=cloud,
        options=tool_opts,
        keep_alive=None if cloud else keep_alive,
        system=system,
        prompt=prompt,
        history=history,
    )
    return True, str(outcome.content)


def wrap_chat_tools_generate(
    fallback_gen: Callable[..., str],
    *,
    chat_request: Callable[..., tuple[dict[str, Any], Any]],
    model: str,
    cloud: bool,
    temperature: float | None,
    num_predict: int,
    num_ctx: int | None,
    keep_alive: Any,
    local_options_fn: Callable[..., Mapping[str, Any]],
    system: str,
    top_k: int | None = None,
) -> Callable[..., str]:
    """Wrap ``fallback_gen`` so active ``ChatToolTurn`` runs inside ``orchestrator`` learning."""

    def _gen(aug_prompt: str, hist: list[dict[str, Any]] | None = None) -> str:
        handled, tool_reply = maybe_answer_chat_tools(
            chat_request=chat_request,
            model=model,
            cloud=cloud,
            temperature=temperature,
            num_predict=num_predict,
            num_ctx=num_ctx,
            keep_alive=keep_alive,
            local_options_fn=local_options_fn,
            system=system,
            prompt=aug_prompt,
            history=hist,
            top_k=top_k,
        )
        if handled:
            _gen.__dict__["last_response_meta"] = None
            for attr in ("last_tokens_in", "last_tokens_out", "last_token_source"):
                _gen.__dict__[attr] = None
            return str(tool_reply or "")
        out = fallback_gen(aug_prompt, hist) if hist else fallback_gen(aug_prompt)
        _gen.__dict__["last_response_meta"] = getattr(fallback_gen, "last_response_meta", None)
        for attr in ("last_tokens_in", "last_tokens_out", "last_token_source"):
            _gen.__dict__[attr] = getattr(fallback_gen, attr, None)
        return out

    return _gen


def retrieve_recalls_compat(
    recall_service: Any,
    conn: Any,
    prompt: str,
    *,
    qv: Any,
    exclude_session: Any,
    project: Any,
    embedding_model: Any,
    embedding_revision: Any,
    summary_fn: Callable[[Any], Any],
) -> tuple[list[Any], Any]:
    """Retrieve recalls via ``retrieve_page`` or fallback ``retrieve`` on test doubles."""
    retrieve_page_fn = getattr(recall_service, "retrieve_page", None)
    if callable(retrieve_page_fn):
        page = retrieve_page_fn(
            conn,
            prompt,
            qv=qv,
            exclude_session=exclude_session,
            project=project,
            embedding_model=embedding_model,
            embedding_revision=embedding_revision,
        )
        return list(page.results), summary_fn(page)
    retrieve_fn = getattr(recall_service, "retrieve", None)
    if callable(retrieve_fn):
        rows = retrieve_fn(conn, prompt, qv=qv, exclude_session=exclude_session, project=project)
        return list(rows or ()), None
    return [], None


__all__ = [
    "ChatRunBackend",
    "ToolExecutionResult",
    "format_agent_gate_refusal",
    "maybe_answer_chat_tools",
    "resolve_agent_project_scope",
    "retrieve_recalls_compat",
    "run_chat_tool_turn",
    "wrap_chat_tools_generate",
]
