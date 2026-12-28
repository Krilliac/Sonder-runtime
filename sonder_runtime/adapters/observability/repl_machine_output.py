"""Opt-in machine-readable turn lines for piped/scripted REPL callers.

The piped REPL output contract is deliberately plain text (answer, then a
``[timing]`` line) and scripts already parse it, so it can never change by
default.  Some callers want structure instead of scraping -- one JSON object
per completed turn, in the spirit of the NDJSON event streams that agent
harnesses expose.  This module owns that opt-in contract:

* ``SONDER_REPL_NDJSON=1`` switches only the *piped* chat-result path to one
  NDJSON line per turn.  Interactive terminals keep their chrome: a human is
  not a JSON consumer, and the flag must not turn the console into one.
* The payload is versioned (``sonder.repl-turn.v1``) and additive-only, the
  same discipline as ``sonder.trace-span.v1``.  Consumers key on ``schema``.
* Lines are single-line, sorted-key, ASCII-safe JSON so any console encoding
  and any line-oriented reader (jq, findstr, PowerShell) can process them.

This is presentation packaging only.  It adds no fields the plain path did
not already print or hand back to the REPL (the answer text, error flag,
timing, feedback offer, and the interaction id the footer previously carried).
"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TypedDict

    class _TurnPayloadRequired(TypedDict):
        schema: str
        label: str
        answer: str
        error: bool
        elapsed_ms: int
        interaction_id: str | None
        feedback_offered: bool
        hint: str

    class TurnPayload(_TurnPayloadRequired, total=False):
        next_prompts: list[dict[str, object]]
        wakeup: dict[str, object]

REPL_TURN_SCHEMA = "sonder.repl-turn.v1"
ENV_FLAG = "SONDER_REPL_NDJSON"


def enabled(environ: Mapping[str, str] | None) -> bool:
    """Whether the caller explicitly opted into NDJSON turn output."""
    try:
        value = (environ or {}).get(ENV_FLAG, "")
    except AttributeError:
        return False
    return str(value).strip() == "1"


def turn_payload(
    answer: str | None,
    *,
    elapsed_ms: float | str | None,
    error: bool = False,
    interaction_id: str | None = None,
    feedback_offered: bool = False,
    label: str | None = "Sonder",
    hint: str | None = "",
    next_prompts: Sequence[Mapping[str, object]] | None = None,
    wakeup: Mapping[str, object] | None = None,
) -> TurnPayload:
    """Build the stable ``sonder.repl-turn.v1`` mapping for one turn.

    ``hint`` carries the same known-failure next step the interactive error
    panel shows (``error_hint_formatting``), so a structured consumer is not
    worse off than a human at the terminal.  It is ``""`` whenever the panel
    would have shown nothing.  ``next_prompts`` is additive and omitted when
    ``None`` so the default schema shape remains unchanged.
    """
    try:
        elapsed = max(0, int(elapsed_ms or 0))
    except (TypeError, ValueError, OverflowError):
        elapsed = 0
    identifier = str(interaction_id) if interaction_id else None
    payload: TurnPayload = {
        "schema": REPL_TURN_SCHEMA,
        "label": str(label or "Sonder"),
        "answer": str(answer or ""),
        "error": bool(error),
        "elapsed_ms": elapsed,
        "interaction_id": identifier,
        "feedback_offered": bool(feedback_offered),
        "hint": str(hint or ""),
    }
    if next_prompts is not None:
        payload["next_prompts"] = [dict(item) for item in next_prompts]
    if wakeup is not None:
        payload["wakeup"] = dict(wakeup)
    return payload


def _sanitize_json_value(value: object) -> object:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in value]
    return value


def ndjson_line(payload: Mapping[str, object]) -> str:
    """Serialize one payload as a single strict, sorted-key ASCII JSON line."""
    sanitized = _sanitize_json_value(dict(payload))
    return json.dumps(
        sanitized, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    )


__all__ = ["ENV_FLAG", "REPL_TURN_SCHEMA", "enabled", "ndjson_line", "turn_payload"]
