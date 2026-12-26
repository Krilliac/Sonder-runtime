"""Bounded diagnostic trace capture and rendering for completed turns."""
from __future__ import annotations

import collections
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ..prompt_store import current_provenance

if TYPE_CHECKING:
    from typing import TypedDict

    class RecallTraceSummary(TypedDict):
        incomplete: bool
        termination: str
        candidates_examined: int
        candidates_scored: int
        degradation_reasons: list[str]

    class TraceContext(TypedDict, total=False):
        augmented_prompt: str
        lessons: Sequence[str]
        facts_omitted: int
        recall: Mapping[str, object]
        embed_fallback_reason: str

    class TurnTraceRecord(TypedDict):
        ts: str
        model: str
        tier: str
        interaction_id: str
        prompt: str
        augmented_prompt: str
        lessons: list[str]
        facts_omitted: int
        recall: RecallTraceSummary | None
        embed_fallback_reason: str
        response_head: str
        prompts: dict[str, str]


ALLOWED_RECALL_TERMINATIONS = frozenset({
    "complete",
    "row_limit",
    "byte_limit",
    "time_limit",
    "cancelled",
    "unknown",
})
ALLOWED_RECALL_DEGRADATIONS = frozenset({
    "embedding_unavailable_lexical_fallback",
    "freshness_unavailable",
    "outcome_provenance_unavailable",
    "candidate_enumeration_complete",
    "candidate_enumeration_row_limit",
    "candidate_enumeration_byte_limit",
    "candidate_enumeration_time_limit",
    "candidate_enumeration_cancelled",
    "candidate_enumeration_unknown",
})
ALLOWED_EMBED_FALLBACK_REASONS = frozenset({
    "embed_endpoint_unavailable",
    "embed_endpoint_unavailable_local_cpu",
    "external_membership",
    "revision_changed",
    "npu_unavailable",
})

_TURN_TRACES: collections.deque[TurnTraceRecord] = collections.deque(maxlen=8)


def _safe_nonneg_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def sanitize_embed_fallback_reason(value: object) -> str:
    """Return a recognized embedding fallback reason code or ``''``."""
    if isinstance(value, str) and value in ALLOWED_EMBED_FALLBACK_REASONS:
        return value
    return ""


def sanitize_recall_summary(raw: object) -> RecallTraceSummary | None:
    """Project allowlisted scalar recall diagnostics (never cursors or item text)."""
    if not isinstance(raw, Mapping):
        return None
    term_raw = raw.get("termination")
    termination = (
        term_raw
        if isinstance(term_raw, str) and term_raw in ALLOWED_RECALL_TERMINATIONS
        else "unknown"
    )
    reasons_raw = raw.get("degradation_reasons")
    reasons: list[str] = []
    if isinstance(reasons_raw, Sequence) and not isinstance(reasons_raw, (str, bytes)):
        for item in reasons_raw:
            if (
                isinstance(item, str)
                and item in ALLOWED_RECALL_DEGRADATIONS
                and item not in reasons
            ):
                reasons.append(item)
                if len(reasons) >= 16:
                    break
    return {
        "incomplete": bool(raw.get("incomplete", False)),
        "termination": termination,
        "candidates_examined": _safe_nonneg_int(raw.get("candidates_examined")),
        "candidates_scored": _safe_nonneg_int(raw.get("candidates_scored")),
        "degradation_reasons": reasons,
    }


def extract_embed_result(raw: object) -> tuple[object, str]:
    """Return ``(vector, allowlisted_fallback_reason)`` from ``embed_result()``."""
    if not isinstance(raw, Mapping):
        return None, ""
    return raw.get("vector"), sanitize_embed_fallback_reason(raw.get("fallback_reason"))


def recall_summary_from_page(page: object) -> RecallTraceSummary:
    """Build an allowlisted scalar summary from a ``RecallPage`` object."""
    summary = sanitize_recall_summary({
        "incomplete": getattr(page, "incomplete", False),
        "termination": getattr(page, "termination", "unknown"),
        "candidates_examined": getattr(page, "candidates_examined", 0),
        "candidates_scored": getattr(page, "candidates_scored", 0),
        "degradation_reasons": getattr(page, "degradation_reasons", ()),
    })
    assert summary is not None
    return summary


def turn_inspect_extra_lines(turn: Mapping[str, object]) -> list[str]:
    """Return count/scalar-only diagnostic lines for ``turn_inspect``."""
    extra: list[str] = []
    raw_omitted = turn.get("facts_omitted")
    facts_omitted = int(raw_omitted) if isinstance(raw_omitted, int) and not isinstance(raw_omitted, bool) else 0
    if facts_omitted > 0:
        extra.append("  stored facts omitted by the block bound: %d" % facts_omitted)
    recall_line = format_recall_summary_line(turn.get("recall"))
    if recall_line:
        extra.append("  " + recall_line)
    embed_fallback = sanitize_embed_fallback_reason(turn.get("embed_fallback_reason"))
    if embed_fallback:
        extra.append("  embedding fallback: %s" % embed_fallback)
    return extra


def format_recall_summary_line(recall_info: object) -> str:
    """Render one compact allowlisted scalar recall line or ``''``."""
    summary = sanitize_recall_summary(recall_info)
    if summary is None:
        return ""
    reasons = ",".join(summary["degradation_reasons"]) or "none"
    return (
        "recall: incomplete=%s termination=%s examined=%d scored=%d reasons=%s"
        % (
            str(summary["incomplete"]).lower(),
            summary["termination"],
            summary["candidates_examined"],
            summary["candidates_scored"],
            reasons,
        )
    )


def _capture_turn(
    model: str | None,
    tier: str | None,
    trace_ctx: TraceContext | None,
    prompt: str | None,
    response: str | None,
    iid: str | None = None,
) -> None:
    """Keep a bounded, in-memory trace of the most recent completed turns."""
    if not isinstance(trace_ctx, dict):
        return
    try:
        _TURN_TRACES.append({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": str(model or ""),
            "tier": str(tier or ""),
            "interaction_id": str(iid or ""),
            "prompt": str(prompt or "")[:4000],
            "augmented_prompt": str(trace_ctx.get("augmented_prompt") or "")[:16000],
            "lessons": [str(x)[:400] for x in (trace_ctx.get("lessons") or [])][:20],
            "facts_omitted": int(trace_ctx.get("facts_omitted") or 0),
            "recall": sanitize_recall_summary(trace_ctx.get("recall")),
            "embed_fallback_reason": sanitize_embed_fallback_reason(
                trace_ctx.get("embed_fallback_reason")
            ),
            "response_head": str(response or "")[:2000],
            # Which version of each editable prompt the turn used:
            # {name: "default" | "override@<sha256[:8]>"}, bounded by the catalog.
            "prompts": current_provenance(),
        })
    except Exception:
        # Debug bookkeeping must never break the answer path it observes.
        pass


def _format_trace(
    model: str,
    tier: str,
    params: Mapping[str, object],
    trace: TraceContext,
) -> str:
    lessons = trace.get("lessons", [])
    lines = [
        "",
        "=== TRACE (how Sonder Runtime decided) ===",
        "model: %s   tier: %s" % (model, tier),
        "generation params: %r" % (params,),
        "lessons retrieved: %d" % len(lessons),
    ]
    for lesson_text in lessons:
        lines.append("   - %s" % lesson_text)
    prompts = current_provenance()
    if prompts:
        lines.append("prompts: " + ", ".join("%s=%s" % item for item in prompts.items()))
    facts_omitted = int(trace.get("facts_omitted") or 0)
    if facts_omitted:
        lines.append("stored facts omitted by the block bound: %d" % facts_omitted)
    recall_line = format_recall_summary_line(trace.get("recall"))
    if recall_line:
        lines.append(recall_line)
    embed_fallback = sanitize_embed_fallback_reason(trace.get("embed_fallback_reason"))
    if embed_fallback:
        lines.append("embedding fallback: %s" % embed_fallback)
    lines.append("--- exact prompt sent to the model ---")
    lines.append(trace.get("augmented_prompt", ""))
    lines.append("=== END TRACE ===")
    return "\n".join(lines)
