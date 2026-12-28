"""REPL presentation and parsing facade for ``/next`` next-prompt predictions."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sonder_runtime.application.prediction import MAX_TOP_K, NextPromptService, PromptPrediction, TurnContext

NEXT_USAGE = "usage: /next [<1-5> | --preview <1-5> | --json | --observe <action> <target>]"


@dataclass(frozen=True)
class NextCommand:
    """Parsed ``/next`` slash command."""

    action: str  # "list" | "exec" | "preview" | "json" | "observe" | "usage"
    index: int | None = None
    error: str = ""
    choice: tuple[str, str] | None = None


def parse_next_command(arg: str) -> NextCommand:
    """Parse arguments to ``/next`` deterministically."""
    tokens = str(arg or "").strip().split()
    if not tokens:
        return NextCommand(action="list")
    if len(tokens) == 3 and tokens[0] == "--observe":
        return NextCommand(action="observe", choice=(tokens[1], tokens[2]))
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


def record_choice(command: NextCommand, service: NextPromptService, ctx: TurnContext) -> bool:
    """Record only an explicit user choice. Never infer observations from suggestions."""
    if command.action != "observe" or command.choice is None:
        return False
    action, target = command.choice
    return service.observe_target(ctx, action, target, require_persistence=True)


def rank_slot_fill_candidates(
    prediction: PromptPrediction,
    target_candidates: Sequence[Mapping[str, object]],
    *,
    limit: int = 5,
) -> tuple[str, ...]:
    """Return passive ordered ``Alt+N`` / composer ``<slot>`` target candidates."""
    cap = max(0, int(limit))
    if cap == 0 or not target_candidates:
        return ()
    seen: set[str] = set()
    ordered: list[str] = []
    for row in target_candidates:
        raw_target = row.get("target")
        if not isinstance(raw_target, str) or not raw_target or raw_target in seen:
            continue
        seen.add(raw_target)
        ordered.append(raw_target)
        if len(ordered) >= cap:
            break
    return tuple(ordered)


def render_predictions(
    predictions: Sequence[PromptPrediction],
    *,
    as_json: bool = False,
    forecast: Mapping[str, object] | None = None,
    target_candidates: Sequence[Mapping[str, object]] | None = None,
    p5_snapshot_present: bool | None = None,
) -> str:
    """Render ranked next-prompt predictions as numbered text or JSON."""
    resolved_targets: list[dict[str, object]] = []
    if target_candidates is not None:
        resolved_targets = [dict(row) for row in target_candidates]
    elif forecast is not None:
        raw_targets = forecast.get("target_slot_candidates")
        if isinstance(raw_targets, list):
            resolved_targets = [
                dict(row) for row in raw_targets if isinstance(row, Mapping)
            ]
    ranker_backend = (
        str(forecast.get("target_ranker_backend") or "p5_2_workspace")
        if forecast is not None
        else "p5_2_workspace"
    )
    if as_json:
        payload: dict[str, object] = {"predictions": [item.as_dict() for item in predictions]}
        if forecast is not None:
            payload["planner_backend"] = str(forecast.get("planner_backend") or "p4_conformal_ctw")
            payload["action_forecast"] = dict(forecast)
            payload["prefetch_hint"] = forecast.get("prefetch_hint")
            payload["target_ranker_backend"] = ranker_backend
            payload["target_slot_candidates"] = resolved_targets
        elif resolved_targets:
            payload["target_ranker_backend"] = ranker_backend
            payload["target_slot_candidates"] = resolved_targets
        if resolved_targets:
            top = resolved_targets[0]
            top_action = top.get("action")
            top_target = top.get("target")
            if isinstance(top_action, str) and top_action and isinstance(top_target, str) and top_target:
                payload["tab_fill"] = {"action": top_action, "target": top_target}
        if p5_snapshot_present is not None:
            payload["p5_snapshot_present"] = bool(p5_snapshot_present)
        return json.dumps(
            payload,
            indent=2,
            ensure_ascii=True,
        )
    if not predictions:
        return "Next-prompt predictions: none available"
    lines = ["Next-prompt predictions (read-only; run `/next <n>` to execute):"]
    for idx, item in enumerate(predictions, start=1):
        pct = round(item.confidence * 100)
        lines.append(f"  [{idx}] {item.prompt}  ({pct}%, {item.reason})")
    if forecast is not None:
        backend = str(forecast.get("planner_backend") or "p4_conformal_ctw")
        action = str(forecast.get("action") or "")
        hint = forecast.get("prefetch_hint")
        top_actions = forecast.get("top_actions")
        top_pct = ""
        if isinstance(top_actions, list) and top_actions and isinstance(top_actions[0], Mapping):
            raw_prob = top_actions[0].get("probability")
            if isinstance(raw_prob, (int, float)) and not isinstance(raw_prob, bool):
                top_pct = f" ({round(float(raw_prob) * 100)}%)"
        hint_part = f" prefetch={hint}" if isinstance(hint, str) and hint else ""
        lines.append(f"  planner [{backend}]: action={action}{top_pct}{hint_part}")
    if resolved_targets:
        formatted_targets: list[str] = []
        for row in resolved_targets[:3]:
            t_name = str(row.get("target") or "")
            raw_p = row.get("probability")
            if not t_name:
                continue
            if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool):
                formatted_targets.append(f"{t_name} ({round(float(raw_p) * 100)}%)")
            else:
                formatted_targets.append(t_name)
        if formatted_targets:
            lines.append(f"  targets [{ranker_backend}]: {', '.join(formatted_targets)}")
    return "\n".join(lines)


def render_prediction_preview(
    prediction: PromptPrediction,
    *,
    target_candidates: Sequence[Mapping[str, object]] = (),
) -> str:
    """Render one prediction with optional 2-step chain and passive ``<slot>`` targets."""
    parts = [str(prediction.prompt)]
    follow = getattr(prediction, "next_step_preview", None)
    if isinstance(follow, str) and follow.strip():
        parts.append(f"then: {follow.strip()}")
    slot_fills = rank_slot_fill_candidates(prediction, target_candidates, limit=5)
    if slot_fills:
        parts.append(f"slots (Alt+N): {', '.join(slot_fills)}")
    return "\n".join(parts)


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
    "record_choice",
    "rank_slot_fill_candidates",
    "render_prediction_preview",
    "render_predictions",
    "select_prediction",
]
