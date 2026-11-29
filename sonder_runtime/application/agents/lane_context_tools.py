"""Model-directed context management for interactive lanes.

Two lane tools let a lane's model manage its own session history, behind the
``features.model_directed_compaction`` flag (off by default):

``context_compact``
    Replace a contiguous range of the lane's own session history with a
    summary the model writes.  The range is compacted through
    ``SessionCompactionService.compact`` with a ``ModelSummaryCompactionEngine``,
    so every existing check (range contiguity, engine validation, the
    independent critical-retention gate) runs before ``compaction.completed``
    is appended.  Later provider requests replay the validated summary
    instead of the covered events (``AgentLaneService._history``).

``context_recall``
    Return original events by ``start_sequence``/``end_sequence`` (exact
    payloads) or by literal ``query`` (newest matches first, each marked with
    the summary that covers it).  Output is bounded and any cut is marked.

Scope rules, all enforced here from the chain-verified session snapshot:

* the session is the lane's own ``session_id``; no argument can name another;
* the *in-flight boundary* is the newest ``model.requested`` event: the
  request whose response is being executed.  A range must end before it, so
  the current turn (its request, response, tool intent and this tool's own
  receipt) is never compacted or recalled;
* a compaction range may not contain a ``compaction.completed`` event or
  overlap any existing summary range: live replay rejects overlapping
  summaries (and the service rejects a source range that contains a
  summary), so nesting is refused up front instead of breaking later
  requests;
* a compaction range may not split one tool call (``call_id``) across its
  edge, otherwise the uncovered half would re-attach the covered output.

Thread affinity: every function is stateless and runs on the lane worker
thread that owns the lane; callers pass the verified snapshot they read.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..compaction import SessionCompactionError, SessionCompactionService
from ..compaction.model_summary import (
    MAX_MODEL_SUMMARY_BYTES,
    ModelSummaryCompactionEngine,
)
from ..compaction.session_service import _json_value
from ..ports.session_repository import SessionEvent

CONTEXT_COMPACT = "context_compact"
CONTEXT_RECALL = "context_recall"
CONTEXT_TOOL_NAMES = frozenset({CONTEXT_COMPACT, CONTEXT_RECALL})

MAX_COMPACT_RANGE_EVENTS = 1_000
"""Lane cap on one compaction range; the service's ``max_events`` also applies."""
MAX_RECALL_RANGE_EVENTS = 200
MAX_RECALL_LIMIT = 50
DEFAULT_RECALL_LIMIT = 20
MAX_RECALL_OUTPUT_BYTES = 6 * 1024
"""Bound on one recall result, kept well under the lane history byte budget."""
MAX_QUERY_CHARS = 256
_PREFIX_BYTES = 1_024
_ENVELOPE_RESERVE_BYTES = 768
_MAX_LISTED_OMISSIONS = 32
_CALL_TYPES = frozenset({
    "tool.requested", "tool.started", "tool.result", "tool.completed", "tool.failed",
})
REFUSED = "CONTEXT_TOOL_REFUSED"


class ContextToolError(ValueError):
    """A refusal reported to the model as a failed tool result."""


@dataclass(frozen=True, slots=True)
class ContextToolReceipt:
    """Receipt shape the lane commits like any other tool receipt.

    Immutable; ``output`` is a JSON-ready mapping owned by the receipt.
    """

    success: bool
    output: Mapping[str, Any]
    error_code: str | None = None


def context_tool_schemas() -> tuple[dict[str, Any], ...]:
    """The model-visible schemas (stable text: part of the reusable prefix)."""
    return (
        {
            "description": (
                "Replace a range of this lane's earlier history (the [seq N] labels) with "
                "your own summary in later requests. Originals stay stored; context_recall "
                "returns them. Events that record failures, constraints or requirements "
                "must stay: list their sequences in keep_sequences (kept verbatim). The "
                "range must end before the current request and must not overlap an earlier "
                "summary. Useful when the context line of each turn shows the history "
                "budget close to full."
            ),
            "effects": [],
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["start_sequence", "end_sequence", "summary"],
                "properties": {
                    "start_sequence": {"type": "integer", "minimum": 1},
                    "end_sequence": {"type": "integer", "minimum": 1},
                    "summary": {
                        "type": "string", "minLength": 1,
                        "maxLength": MAX_MODEL_SUMMARY_BYTES,
                    },
                    "keep_sequences": {
                        "type": "array", "items": {"type": "integer", "minimum": 1},
                        "maxItems": MAX_COMPACT_RANGE_EVENTS,
                    },
                },
            },
            "name": CONTEXT_COMPACT,
        },
        {
            "description": (
                "Return original events of this lane's history: by start_sequence and "
                "end_sequence (exact payloads), or by query (literal text; each match names "
                "the summary covering it). Output is bounded and marked when cut."
            ),
            "effects": [],
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "start_sequence": {"type": "integer", "minimum": 1},
                    "end_sequence": {"type": "integer", "minimum": 1},
                    "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RECALL_LIMIT},
                },
            },
            "name": CONTEXT_RECALL,
        },
    )


def budget_hint(history: Sequence[Mapping[str, Any]], *, budget_bytes: int,
                max_entries: int) -> str:
    """Neutral per-turn budget line (dynamic: never in the stable prefix)."""
    used = sum(len(str(item.get("content", "")).encode("utf-8")) for item in history)
    return (
        f"\n[context: history uses about {used} of {budget_bytes} bytes and "
        f"{len(history)} of {max_entries} entries]"
    )


def _int(arguments: Mapping[str, Any], key: str) -> int:
    value = arguments.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ContextToolError(f"{key} must be a positive integer")
    return value


def _check_keys(arguments: Mapping[str, Any], allowed: frozenset[str]) -> None:
    if not isinstance(arguments, Mapping):
        raise ContextToolError("arguments must be an object")
    if "session_id" in arguments:
        raise ContextToolError(
            "context tools act only on this lane's own session; session_id is not accepted"
        )
    unknown = sorted(str(key) for key in arguments if key not in allowed)
    if unknown:
        raise ContextToolError("unknown arguments: " + ", ".join(unknown[:8]))


def in_flight_boundary(events: Sequence[SessionEvent]) -> int:
    """Sequence of the newest ``model.requested``: the current turn's start."""
    for event in reversed(events):
        if event.event_type == "model.requested":
            return event.sequence
    raise ContextToolError("the current request is not recorded; nothing can be compacted yet")


def _range(arguments: Mapping[str, Any], boundary: int) -> tuple[int, int]:
    start = _int(arguments, "start_sequence")
    end = _int(arguments, "end_sequence")
    if end < start:
        raise ContextToolError("end_sequence must not be before start_sequence")
    if end >= boundary:
        raise ContextToolError(
            f"range must end before sequence {boundary} (the current request); "
            f"end_sequence {end} is part of the in-flight turn"
        )
    return start, end


def _summary_ranges(events: Sequence[SessionEvent]) -> tuple[tuple[int, int, int, str], ...]:
    """(summary sequence, start, end, event id) of every summary, newest first."""
    ranges = []
    for event in events:
        if event.event_type != "compaction.completed":
            continue
        source = event.payload.get("source_range")
        if not isinstance(source, Mapping):
            continue
        start, end = source.get("start_sequence"), source.get("end_sequence")
        if type(start) is int and type(end) is int:
            ranges.append((event.sequence, start, end, event.event_id))
    return tuple(sorted(ranges, reverse=True))


def _covering(ranges, sequence: int, compaction_event_id: str | None = None):
    for summary_sequence, start, end, event_id in ranges:
        if compaction_event_id is not None and event_id != compaction_event_id:
            continue
        if start <= sequence <= end:
            return {
                "summary_sequence": summary_sequence,
                "compaction_event_id": event_id,
                "start_sequence": start,
                "end_sequence": end,
            }
    return None


def _sequence_names(message: str, events: Sequence[SessionEvent]) -> str:
    """Rewrite ``<event_id>:`` prefixes as sequences the model can act on."""
    for event in events:
        message = message.replace(
            f"{event.event_id}:", f"sequence {event.sequence} ({event.event_type}):",
        )
    return message


def compact_range(
    compaction: SessionCompactionService,
    session_id: str,
    events: Sequence[SessionEvent],
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Run ``context_compact``; returns the result or raises ContextToolError."""
    _check_keys(arguments, frozenset({
        "start_sequence", "end_sequence", "summary", "keep_sequences",
    }))
    boundary = in_flight_boundary(events)
    start, end = _range(arguments, boundary)
    count = end - start + 1
    if count > MAX_COMPACT_RANGE_EVENTS:
        raise ContextToolError(
            f"range covers {count} events; at most {MAX_COMPACT_RANGE_EVENTS} per call"
        )
    summary = arguments.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ContextToolError("summary must be non-empty text")
    if len(summary.encode("utf-8")) > MAX_MODEL_SUMMARY_BYTES:
        raise ContextToolError(f"summary exceeds {MAX_MODEL_SUMMARY_BYTES} bytes")
    raw_keep = arguments.get("keep_sequences", [])
    if not isinstance(raw_keep, list) or any(
        isinstance(item, bool) or not isinstance(item, int) for item in raw_keep
    ):
        raise ContextToolError("keep_sequences must be a list of integers")
    keep = tuple(dict.fromkeys(raw_keep))
    outside = [item for item in keep if not start <= item <= end]
    if outside:
        raise ContextToolError(
            "keep_sequences outside the range: " + ", ".join(str(i) for i in outside[:16])
        )
    by_sequence = {event.sequence: event for event in events}
    selected = [by_sequence.get(sequence) for sequence in range(start, end + 1)]
    if any(event is None for event in selected):
        raise ContextToolError("range is not available in this lane's session history")
    for event in selected:
        if event.event_type == "compaction.completed":
            raise ContextToolError(
                f"range contains an earlier summary (sequence {event.sequence}); "
                "summaries cannot be nested"
            )
    for summary_sequence, prior_start, prior_end, _ in _summary_ranges(events):
        if start <= prior_end and end >= prior_start:
            raise ContextToolError(
                f"range overlaps the summary at sequence {summary_sequence} "
                f"(covering {prior_start}-{prior_end}); summaries cannot overlap"
            )
    calls = {
        event.payload.get("call_id") for event in selected
        if event.event_type in _CALL_TYPES and isinstance(event.payload.get("call_id"), str)
    }
    for event in events:
        if (
            not start <= event.sequence <= end
            and event.event_type in _CALL_TYPES
            and event.payload.get("call_id") in calls
        ):
            raise ContextToolError(
                f"range splits tool call {event.payload['call_id']}: sequence "
                f"{event.sequence} ({event.event_type}) is outside it"
            )
    engine = ModelSummaryCompactionEngine(summary, keep_sequences=keep)
    try:
        appended = compaction.compact(
            session_id, start_sequence=start, end_sequence=end, engine=engine,
        )
    except SessionCompactionError as exc:
        message = _sequence_names(str(exc), selected)
        if "critical history" in message:
            message += (
                ". Add those sequences to keep_sequences (they are kept verbatim) and retry"
            )
        raise ContextToolError(message) from exc
    return {
        "compacted": True,
        "start_sequence": start,
        "end_sequence": end,
        "replaced_events": count,
        "kept_sequences": sorted(keep),
        "summary_sequence": appended.sequence,
        "compaction_event_id": appended.event_id,
    }


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _item(event: SessionEvent, covered_by) -> dict[str, Any]:
    return {
        "sequence": event.sequence,
        "event_id": event.event_id,
        "event_type": event.event_type,
        "covered_by": covered_by,
        "payload": _json_value(event.payload),
    }


def _truncated_item(item: Mapping[str, Any]) -> dict[str, Any]:
    encoded = _canonical(item["payload"])
    prefix = encoded[:_PREFIX_BYTES].decode("utf-8", errors="ignore")
    return {
        "sequence": item["sequence"],
        "event_id": item["event_id"],
        "event_type": item["event_type"],
        "covered_by": item["covered_by"],
        "payload_truncated": True,
        "payload_bytes": len(encoded),
        "payload_sha256": hashlib.sha256(encoded).hexdigest(),
        "payload_prefix": prefix,
    }


def _bounded(items: Sequence[dict[str, Any]], omitted_before: Sequence[int]) -> tuple[list, list]:
    """Whole items while they fit; the first item alone may be cut, visibly."""
    budget = MAX_RECALL_OUTPUT_BYTES - _ENVELOPE_RESERVE_BYTES
    kept: list[dict[str, Any]] = []
    used = 0
    omitted = list(omitted_before)
    for index, item in enumerate(items):
        size = len(_canonical(item))
        if used + size <= budget:
            kept.append(item)
            used += size
            continue
        if not kept:
            kept.append(_truncated_item(item))
            omitted.extend(other["sequence"] for other in items[index + 1:])
        else:
            omitted.extend(other["sequence"] for other in items[index:])
        break
    return kept, omitted


def recall(
    compaction: SessionCompactionService,
    session_id: str,
    events: Sequence[SessionEvent],
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Run ``context_recall``; returns the bounded result or raises ContextToolError."""
    _check_keys(arguments, frozenset({"start_sequence", "end_sequence", "query", "limit"}))
    boundary = in_flight_boundary(events)
    limit = arguments.get("limit", DEFAULT_RECALL_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RECALL_LIMIT:
        raise ContextToolError(f"limit must be an integer from 1 to {MAX_RECALL_LIMIT}")
    has_range = "start_sequence" in arguments or "end_sequence" in arguments
    has_query = "query" in arguments
    if has_range == has_query:
        raise ContextToolError("give either start_sequence and end_sequence, or query")
    ranges = _summary_ranges(events)
    truncated_items: list[int] = []
    if has_range:
        start, end = _range(arguments, boundary)
        count = end - start + 1
        if count > MAX_RECALL_RANGE_EVENTS:
            raise ContextToolError(
                f"range covers {count} events; at most {MAX_RECALL_RANGE_EVENTS} per recall"
            )
        selected = [event for event in events if start <= event.sequence <= end]
        items = [_item(event, _covering(ranges, event.sequence)) for event in selected[:limit]]
        truncated_items = [event.sequence for event in selected[limit:]]
        result: dict[str, Any] = {
            "mode": "range", "start_sequence": start, "end_sequence": end,
            "matched": len(selected),
        }
    else:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
            raise ContextToolError(f"query must be 1-{MAX_QUERY_CHARS} characters of text")
        in_flight = sum(1 for event in events if event.sequence >= boundary)
        try:
            matches = compaction.search_compacted(
                session_id, query, limit=min(limit + in_flight + 1, 1_000),
            )
        except SessionCompactionError as exc:
            raise ContextToolError(str(exc)) from exc
        prior = [match for match in matches if match.event.sequence < boundary]
        items = [
            _item(
                match.event,
                None if match.compaction_event_id is None
                else _covering(ranges, match.event.sequence, match.compaction_event_id),
            )
            for match in prior[:limit]
        ]
        result = {"mode": "query", "query": query, "matched": len(prior)}
    kept, omitted = _bounded(items, ())
    omitted = omitted + truncated_items
    cut = any(item.get("payload_truncated") for item in kept)
    result["events"] = kept
    result["returned"] = len(kept)
    result["truncated"] = bool(omitted) or cut
    if result["truncated"]:
        listed = ", ".join(str(item) for item in omitted[:_MAX_LISTED_OMISSIONS])
        more = len(omitted) - _MAX_LISTED_OMISSIONS
        result["truncation"] = (
            "[recall truncated: returned "
            + f"{len(kept)} of {result['matched']} events within {MAX_RECALL_OUTPUT_BYTES} bytes"
            + (f"; omitted sequences {listed}" if omitted else "")
            + (f" and {more} more" if more > 0 else "")
            + ("; the first event's payload was cut (payload_prefix)" if cut else "")
            + "; recall a narrower range or a smaller limit]"
        )
    return result


__all__ = [
    "CONTEXT_COMPACT",
    "CONTEXT_RECALL",
    "CONTEXT_TOOL_NAMES",
    "DEFAULT_RECALL_LIMIT",
    "MAX_COMPACT_RANGE_EVENTS",
    "MAX_QUERY_CHARS",
    "MAX_RECALL_LIMIT",
    "MAX_RECALL_OUTPUT_BYTES",
    "MAX_RECALL_RANGE_EVENTS",
    "REFUSED",
    "ContextToolError",
    "ContextToolReceipt",
    "budget_hint",
    "compact_range",
    "context_tool_schemas",
    "in_flight_boundary",
    "recall",
]
