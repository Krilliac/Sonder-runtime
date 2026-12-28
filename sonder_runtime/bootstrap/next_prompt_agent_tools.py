"""Read-only ``next_prompt`` MCP tool (auto-discovered ``*_agent_tools`` registrar).

Predicts ranked, redacted next follow-up prompts using ``NextPromptService.predict``
only: it never writes to ``JsonNextPromptStore`` and never records raw ``last_prompt``
values into tool activity logs.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from typing import Any, Protocol, TypeVar

from ..adapters.persistence.next_prompt_store import JsonNextPromptStore
from ..application.prediction.next_prompt_service import NextPromptService
from ..domain.fanout_redaction import (
    REDACTED_ANSWER,
    REDACTED_PROMPT,
    redact_prompt_echo,
)
from ..domain.next_prompt import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    OUTCOMES,
    PromptPrediction,
    TurnContext,
    _has_private_path_or_redaction,
    has_credential_assignment,
    sanitize_prompt_candidate,
)
from ..domain.security.redaction import REDACTED, redact_text
from ..platform.logging import Redactor, redactor_for_config
from .config_loading import load_config_or_none

NEXT_PROMPT_SCHEMA = "sonder.next-prompt.v1"
MAX_INPUT_PROMPT_CHARS = 4_000
MAX_INPUT_TOOL_CHARS = 128
MAX_TOOL_TAG_CHARS = 64

_INVISIBLE_CATS = frozenset({"Cc", "Cf", "Zl", "Zp"})
_SAFE_TOOL_CHARS_RE = re.compile(r"[^a-z0-9_.-]+")

_F = TypeVar("_F", bound=Callable[..., object])


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message[:300]}}


def _extract_secret_values(config: object | None) -> tuple[str, ...]:
    secrets_obj = getattr(config, "secrets", None)
    if secrets_obj is None:
        return ()
    found: set[str] = set()
    if dataclasses.is_dataclass(secrets_obj) and not isinstance(secrets_obj, type):
        for item in dataclasses.fields(secrets_obj):
            val = getattr(secrets_obj, item.name, "")
            if isinstance(val, str) and val.strip():
                found.add(val)
    elif isinstance(getattr(secrets_obj, "__dict__", None), dict):
        for val in vars(secrets_obj).values():
            if isinstance(val, str) and val.strip():
                found.add(val)
    return tuple(sorted(found, key=len, reverse=True))


def _build_redactor(config: object | None, secret_values: tuple[str, ...]) -> tuple[Redactor, Callable[[str], str]]:
    try:
        base = redactor_for_config(config, env=os.environ) if config is not None else Redactor()
    except Exception:  # noqa: BLE001 - fail back to canonical secret-pattern redactor
        base = Redactor()

    def _redact(text: str) -> str:
        out = text
        for val in secret_values:
            if val in out:
                out = out.replace(val, REDACTED)
        out = base.redact(out)
        return redact_text(out, secret_values=secret_values)

    return base, _redact


def _clean_tool_tag(
    raw_tool: str,
    *,
    raw_prompt: str,
    redact_fn: Callable[[str], str],
    secret_values: tuple[str, ...],
) -> str:
    if not raw_tool:
        return ""
    stripped = "".join(
        ch for ch in raw_tool if ch != "\u034f" and unicodedata.category(ch) not in _INVISIBLE_CATS
    ).strip()
    if not stripped:
        return ""
    if _has_private_path_or_redaction(stripped):
        return ""
    if redact_fn(stripped) != stripped:
        return ""
    echo_checked = redact_prompt_echo(stripped, raw_prompt)
    if echo_checked != stripped or REDACTED_PROMPT in echo_checked or REDACTED_ANSWER in echo_checked:
        return ""
    if any(secret in stripped for secret in secret_values):
        return ""
    # Reject tool strings that look like credential assignments or schemes.
    lowered = stripped.lower()
    if has_credential_assignment(stripped) or "://" in lowered:
        return ""
    normalized = _SAFE_TOOL_CHARS_RE.sub("", lowered)[:MAX_TOOL_TAG_CHARS]
    return normalized.strip("._-")


def _passes_output_guards(
    value: str,
    *,
    raw_prompt: str,
    redact_fn: Callable[[str], str],
    secret_values: tuple[str, ...],
) -> bool:
    if not value or _has_private_path_or_redaction(value):
        return False
    if has_credential_assignment(value):
        return False
    if redact_fn(value) != value:
        return False
    if any(secret in value for secret in secret_values):
        return False
    if raw_prompt:
        checked = redact_prompt_echo(value, raw_prompt)
        if checked != value or REDACTED_PROMPT in checked or REDACTED_ANSWER in checked:
            return False
    return True


def _validate_arguments(
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str, str, str, int]:
    if not isinstance(arguments, Mapping):
        return _error("invalid_arguments", "arguments must be an object"), "", "", "ok", DEFAULT_TOP_K

    raw_prompt = arguments.get("last_prompt", "")
    if raw_prompt is None:
        raw_prompt = ""
    if not isinstance(raw_prompt, str):
        return _error("invalid_arguments", "last_prompt must be a string"), "", "", "ok", DEFAULT_TOP_K
    if len(raw_prompt) > MAX_INPUT_PROMPT_CHARS:
        return (
            _error("invalid_arguments", f"last_prompt exceeds {MAX_INPUT_PROMPT_CHARS} chars"),
            "",
            "",
            "ok",
            DEFAULT_TOP_K,
        )

    raw_tool = arguments.get("last_tool", "")
    if raw_tool is None:
        raw_tool = ""
    if not isinstance(raw_tool, str):
        return _error("invalid_arguments", "last_tool must be a string"), "", "", "ok", DEFAULT_TOP_K
    if len(raw_tool) > MAX_INPUT_TOOL_CHARS:
        return (
            _error("invalid_arguments", f"last_tool exceeds {MAX_INPUT_TOOL_CHARS} chars"),
            "",
            "",
            "ok",
            DEFAULT_TOP_K,
        )

    raw_outcome = arguments.get("outcome", "ok")
    if raw_outcome is None:
        raw_outcome = "ok"
    if not isinstance(raw_outcome, str):
        return _error("invalid_arguments", "outcome must be 'ok' or 'error'"), "", "", "ok", DEFAULT_TOP_K
    outcome = raw_outcome.strip().lower()
    if outcome not in OUTCOMES:
        return _error("invalid_arguments", "outcome must be 'ok' or 'error'"), "", "", "ok", DEFAULT_TOP_K

    raw_top_k = arguments.get("top_k", DEFAULT_TOP_K)
    if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int):
        return (
            _error("invalid_arguments", f"top_k must be an integer between 1 and {MAX_TOP_K}"),
            "",
            "",
            "ok",
            DEFAULT_TOP_K,
        )
    if raw_top_k < 1 or raw_top_k > MAX_TOP_K:
        return (
            _error("invalid_arguments", f"top_k must be between 1 and {MAX_TOP_K}"),
            "",
            "",
            "ok",
            DEFAULT_TOP_K,
        )

    return None, raw_prompt, raw_tool, outcome, raw_top_k


def run_next_prompt(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Run read-only next-prompt prediction with full secret/path/echo redaction."""
    error, raw_prompt, raw_tool, outcome, top_k = _validate_arguments(arguments)
    if error is not None:
        return error

    config = load_config_or_none()
    secret_values = _extract_secret_values(config)
    base_redactor, redact_fn = _build_redactor(config, secret_values)

    try:
        safe_tool = _clean_tool_tag(
            raw_tool,
            raw_prompt=raw_prompt,
            redact_fn=redact_fn,
            secret_values=secret_values,
        )
        # Never forward secret-bearing prompt text into prediction context.
        safe_prompt = (
            raw_prompt
            if _passes_output_guards(
                raw_prompt,
                raw_prompt="",
                redact_fn=redact_fn,
                secret_values=secret_values,
            )
            else ""
        )
        store = JsonNextPromptStore(redactor=base_redactor)
        enable_p6 = os.environ.get("SONDER_ENABLE_P6") == "1"
        service = NextPromptService(store=store, redactor=redact_fn, enable_p6=enable_p6)
        ctx = TurnContext(last_prompt=safe_prompt, last_tool=safe_tool, outcome=outcome)
        preds = service.predict(ctx, top_k=top_k, secret_values=secret_values)
        raw_frontier = arguments.get("frontier_kind")
        frontier_arg = raw_frontier if isinstance(raw_frontier, str) else None
        raw_ci = arguments.get("ci_action")
        ci_arg = raw_ci if isinstance(raw_ci, str) else None
        action_forecast = service.forecast_action(
            ctx,
            frontier_kind=frontier_arg,
            ci_action=ci_arg,
        )
        safe_preds: list[PromptPrediction] = []
        for pred in preds:
            candidate = sanitize_prompt_candidate(pred.prompt, secret_values=secret_values)
            if not candidate:
                continue
            if not _passes_output_guards(
                candidate,
                raw_prompt=raw_prompt,
                redact_fn=redact_fn,
                secret_values=secret_values,
            ):
                continue
            if not _passes_output_guards(
                pred.reason,
                raw_prompt=raw_prompt,
                redact_fn=redact_fn,
                secret_values=secret_values,
            ):
                continue
            safe_preview: str | None = None
            raw_preview = pred.next_step_preview
            if isinstance(raw_preview, str) and raw_preview.strip():
                clean_preview = sanitize_prompt_candidate(raw_preview, secret_values=secret_values)
                if clean_preview and _passes_output_guards(
                    clean_preview,
                    raw_prompt=raw_prompt,
                    redact_fn=redact_fn,
                    secret_values=secret_values,
                ):
                    safe_preview = clean_preview
            safe_preds.append(
                PromptPrediction(
                    prompt=candidate,
                    reason=pred.reason,
                    confidence=pred.confidence,
                    source=pred.source,
                    intent=pred.intent,
                    slots=pred.slots,
                    first_slot_span=pred.first_slot_span,
                    next_step_preview=safe_preview,
                )
            )
        return {
            "ok": True,
            "schema": NEXT_PROMPT_SCHEMA,
            "outcome": outcome,
            "last_tool": safe_tool,
            "count": len(safe_preds),
            "predictions": [item.as_dict() for item in safe_preds],
            "planner_backend": str(action_forecast.get("planner_backend") or "p4_conformal_ctw"),
            "action_forecast": action_forecast,
            "prefetch_hint": action_forecast.get("prefetch_hint"),
        }
    except Exception as exc:  # noqa: BLE001 - a tool reports failures, never crashes MCP
        msg = redact_fn(f"{type(exc).__name__}: {exc}")
        return _error("internal_error", msg)


def native_next_prompt(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Native MCP transport wrapper for ``next_prompt``."""
    result = run_next_prompt(arguments)
    failed = not bool(result.get("ok"))
    return {
        "output": json.dumps(result, ensure_ascii=False),
        "isError": failed,
        "error": "tool_refused" if failed else None,
        "evidence": {"tool": "next_prompt", "schema": NEXT_PROMPT_SCHEMA},
    }


def register(mcp: _McpServer, record: Callable[..., Any] | None) -> None:
    """Register the read-only ``next_prompt`` MCP tool without touching disk at startup."""

    @mcp.tool()
    def next_prompt(
        last_prompt: str = "",
        last_tool: str = "",
        outcome: str = "ok",
        top_k: int = DEFAULT_TOP_K,
    ) -> str:
        """Predict ranked, redacted next follow-up prompts from recent turn context. Read-only: never mutates stored transition history."""
        started = time.time()
        payload = run_next_prompt(
            {
                "last_prompt": last_prompt,
                "last_tool": last_tool,
                "outcome": outcome,
                "top_k": top_k,
            }
        )
        output = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        if record is not None:
            safe_args: dict[str, object] = {
                "last_tool": str(payload.get("last_tool", "")),
                "outcome": str(
                    payload.get(
                        "outcome",
                        outcome.strip().lower()
                        if isinstance(outcome, str) and outcome.strip().lower() in OUTCOMES
                        else "",
                    )
                ),
                "top_k": top_k if (not isinstance(top_k, bool) and isinstance(top_k, int)) else None,
            }
            summary = (
                f"{payload.get('count', 0)} prediction(s)"
                if payload.get("ok")
                else str((payload.get("error") or {}).get("code") or "error")
            )
            record(
                "next_prompt",
                safe_args,
                ok=bool(payload.get("ok")),
                started=started,
                summary=summary[:200],
                output=output,
            )
        return output


__all__ = [
    "MAX_INPUT_PROMPT_CHARS",
    "NEXT_PROMPT_SCHEMA",
    "native_next_prompt",
    "register",
    "run_next_prompt",
]
