"""REPL presentation and parsing facade for ``/next`` next-prompt predictions."""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from sonder_runtime.application.prediction import MAX_TOP_K, PromptPrediction

NEXT_USAGE = "usage: /next [<1-5> | --preview <1-5> | --json]"


@dataclass(frozen=True)
class NextCommand:
    """Parsed ``/next`` slash command."""

    action: str  # "list" | "exec" | "preview" | "json" | "usage"
    index: int | None = None
    error: str = ""


def parse_next_command(arg: str) -> NextCommand:
    """Parse arguments to ``/next`` deterministically."""
    tokens = str(arg or "").strip().split()
    if not tokens:
        return NextCommand(action="list")
    if len(tokens) == 1:
        tok = tokens[0]
        if tok == "--json":
            return NextCommand(action="json")
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= MAX_TOP_K:
                return NextCommand(action="exec", index=idx)
        return NextCommand(action="usage", error=NEXT_USAGE)
    if len(tokens) == 2 and tokens[0] == "--preview" and tokens[1].isdigit():
        idx = int(tokens[1])
        if 1 <= idx <= MAX_TOP_K:
            return NextCommand(action="preview", index=idx)
    return NextCommand(action="usage", error=NEXT_USAGE)


def render_predictions(
    predictions: Sequence[PromptPrediction],
    *,
    as_json: bool = False,
) -> str:
    """Render ranked next-prompt predictions as numbered text or JSON."""
    if as_json:
        return json.dumps(
            {"predictions": [item.as_dict() for item in predictions]},
            indent=2,
            ensure_ascii=True,
        )
    if not predictions:
        return "Next-prompt predictions: none available"
    lines = ["Next-prompt predictions (read-only; run `/next <n>` to execute):"]
    for idx, item in enumerate(predictions, start=1):
        pct = round(item.confidence * 100)
        lines.append(f"  [{idx}] {item.prompt}  ({pct}%, {item.reason})")
    return "\n".join(lines)


def render_prediction_preview(prediction: PromptPrediction) -> str:
    """Render one prediction with an optional concise 2-step chain preview."""
    base = str(prediction.prompt)
    follow = getattr(prediction, "next_step_preview", None)
    if isinstance(follow, str) and follow.strip():
        return f"{base}\nthen: {follow.strip()}"
    return base


def select_prediction(
    predictions: Sequence[PromptPrediction],
    index: int,
) -> PromptPrediction | None:
    """Return the 1-indexed prediction or ``None`` if out of range."""
    if 1 <= index <= len(predictions):
        return predictions[index - 1]
    return None


def composer_suggestion_texts(
    predictions: Sequence[PromptPrediction],
    *,
    min_confidence: float = 0.55,
    limit: int = 3,
) -> tuple[str, ...]:
    """Extract up to ``limit`` high-confidence prompts for the empty composer."""
    cap = max(0, int(limit))
    if cap == 0:
        return ()
    threshold = float(min_confidence)
    selected: list[str] = []
    for item in predictions:
        if float(item.confidence) < threshold:
            continue
        prompt = str(item.prompt or "").strip()
        if not prompt:
            continue
        selected.append(prompt)
        if len(selected) >= cap:
            break
    return tuple(selected)


__all__ = [
    "NEXT_USAGE",
    "NextCommand",
    "composer_suggestion_texts",
    "parse_next_command",
    "render_prediction_preview",
    "render_predictions",
    "select_prediction",
]
