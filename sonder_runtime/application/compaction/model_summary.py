"""Model-written compaction summaries for model-directed compaction.

An interactive lane may let its own model replace a range of its session
history with a summary the model writes (``context_compact``).  The model
text itself cannot be verified, so everything else about the summary is:

* the structured fields (facts, decisions, unresolved tasks, artifacts, tool
  outcomes, confidence) are exactly the deterministic projection of the
  source range -- the engine copies them, the model never edits them;
* every retained event is exactly the current deterministic projection of
  one source event of the range (verbatim, or a digest-bound reference for
  bulky tool output), in source order, without duplicates -- the model only
  chooses *which* events to keep (``keep_sequences``), never their content;
* :func:`critical_retention_problems` passes: a failure, constraint,
  requirement or structured value the model did not keep refuses the
  summary, naming the event, so the model can retry with it kept;
* the narrative is non-empty and bounded by ``MAX_MODEL_SUMMARY_BYTES``.

The same checks run when the summary is produced, again in
``SessionCompactionService.compact`` independently of the engine, and again
on every replay (``validate_persisted_event``), so a stored event that was
edited out of band fails closed instead of reaching the provider.

Which summaries are *active* (shown instead of their ranges) is decided by
one rule, :func:`resolve_active_summaries`, used by live replay, by
``SessionCompactionService.compact`` before it appends, and by the lane tool:
a later model summary whose range completely covers earlier active summaries
supersedes them; any other overlap is refused. The rule reads the ordered log
only, so it gives the same answer after a restart.

Thread-safety: the engine holds only immutable configuration and is safe to
share; :func:`model_summary_problems` is pure.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from uuid import uuid4

from ..compaction_retention import (
    STRUCTURED_FIELDS,
    _plain,
    critical_retention_problems,
    summarized_modality,
)
from ..ports.compaction import (
    CompactionEvent,
    CompactionRequest,
    CompactionResult,
    CompactionSummary,
    CompactionValidation,
    CompactionValidationError,
    SessionHistoryEvent,
    validate_compaction_result,
)
from ..ports.session_repository import SessionEvent
from .engine import canonical_summary

MODEL_SUMMARY_AUTHOR = "model"
"""Top-level ``summary_author`` of a persisted model-written summary."""

MAX_MODEL_SUMMARY_BYTES = 8 * 1024
"""Upper bound on the UTF-8 size of one model-written narrative."""

LANE_PROTECTED_HISTORY_TYPES = frozenset({
    "lane.message", "goal.created", "goal.updated", "goal.completed",
    "model.failed", "tool.failed", "lane.control",
})
"""Session event types an interactive lane always shows (its protected history).

``AgentLaneService`` imports this set as its own ``_PROTECTED_HISTORY_TYPES``,
so the lane's protection and the model-summary rule below cannot drift apart:
an operator or parent instruction (``lane.message``), a goal, a lane control
or a failure is never replaced by model text. A model summary must keep every
such event of its range verbatim (``keep_sequences``), and replay re-checks it.
"""

_CRITICAL_PREFIX = "critical history missing from summary: "


def _source_events(request: CompactionRequest) -> tuple[SessionHistoryEvent, ...]:
    source = request.source_range
    return tuple(
        event for event in request.history
        if source.start_sequence <= event.sequence <= source.end_sequence
    )


def _structured(request: CompactionRequest) -> CompactionSummary:
    # The narrative replaces prose, never the token budget of the structured
    # projection; ``max_summary_tokens`` bounds the deterministic engine only.
    return canonical_summary(replace(request, max_summary_tokens=None))


def _projection(item: SessionHistoryEvent) -> tuple[object, ...]:
    return (item.event_id, item.event_type, item.modality, _plain(item.payload))


def protected_event_problems(
    events: Iterable[SessionHistoryEvent], summary: CompactionSummary,
) -> tuple[str, ...]:
    """Every lane-protected source event the summary does not keep."""
    kept = {item.event_id for item in summary.modalities}
    return tuple(
        f"{event.event_id}: protected lane event omitted"
        for event in events
        if event.event_type in LANE_PROTECTED_HISTORY_TYPES and event.event_id not in kept
    )


def model_summary_problems(
    request: CompactionRequest,
    summary: CompactionSummary,
    *,
    max_narrative_bytes: int = MAX_MODEL_SUMMARY_BYTES,
) -> tuple[str, ...]:
    """Every reason ``summary`` may not replace ``request``'s source range.

    Pure and deterministic. An empty tuple means the summary is acceptable.
    Critical-retention problems are reported verbatim (``<event_id>: ...``)
    so a caller can map them back to sequences for the model.
    """
    problems: list[str] = []
    narrative = summary.narrative
    if not isinstance(narrative, str) or not narrative.strip():
        problems.append("model summary narrative is required")
    elif len(narrative.encode("utf-8")) > max_narrative_bytes:
        problems.append(
            f"model summary narrative exceeds {max_narrative_bytes} bytes"
        )
    events = _source_events(request)
    canonical = _structured(request)
    for field in STRUCTURED_FIELDS:
        if tuple(getattr(summary, field)) != tuple(getattr(canonical, field)):
            problems.append(f"summary {field} differ from the source range")
    if summary.confidence != canonical.confidence:
        problems.append("summary confidence differs from the source range")
    expected: dict[str, tuple[int, SessionHistoryEvent]] = {}
    for index, event in enumerate(events):
        projected = summarized_modality(event)
        if projected is not None:
            expected[event.event_id] = (index, projected)
    last_index = -1
    seen: set[str] = set()
    for item in summary.modalities:
        found = expected.get(item.event_id)
        if found is None:
            problems.append(f"{item.event_id}: kept event is not a source event of the range")
            continue
        index, projected = found
        if item.event_id in seen or index <= last_index:
            problems.append(f"{item.event_id}: kept events must be unique and in source order")
            continue
        seen.add(item.event_id)
        last_index = index
        if _projection(item) != _projection(projected):
            problems.append(f"{item.event_id}: kept event differs from its source event")
    problems.extend(critical_retention_problems(events, summary))
    problems.extend(protected_event_problems(events, summary))
    return tuple(dict.fromkeys(problems))


def describe_problems(problems: Iterable[str], critical: Iterable[str] = ()) -> str:
    """One bounded error text; critical omissions come first, with the shared prefix."""
    values = tuple(problems)
    critical_set = frozenset(critical)
    critical_values = tuple(item for item in values if item in critical_set)
    other = tuple(item for item in values if item not in critical_values)
    parts = []
    if critical_values:
        parts.append(_CRITICAL_PREFIX + "; ".join(critical_values[:8]))
    if other:
        parts.append("model summary refused: " + "; ".join(other[:8]))
    return " | ".join(parts)


class ModelSummaryCompactionEngine:
    """``CompactionEngine`` that uses a model-written narrative.

    ``keep_sequences`` names the source events retained verbatim (through
    the same projection as the deterministic engine, so bulky tool output
    becomes a digest-bound reference).  Ownership: the engine copies its
    arguments; one instance may serve several requests.
    """

    def __init__(
        self,
        narrative: str,
        *,
        keep_sequences: Iterable[int] = (),
        event_id_factory: Callable[[], str] | None = None,
        max_narrative_bytes: int = MAX_MODEL_SUMMARY_BYTES,
        admission: Callable[[CompactionRequest, CompactionSummary], Iterable[str]]
        | None = None,
    ) -> None:
        if not isinstance(narrative, str):
            raise CompactionValidationError("model summary narrative must be text")
        keep = tuple(keep_sequences)
        if any(isinstance(item, bool) or not isinstance(item, int) for item in keep):
            raise CompactionValidationError("keep_sequences must be integers")
        if isinstance(max_narrative_bytes, bool) or not isinstance(max_narrative_bytes, int) \
                or max_narrative_bytes < 1:
            raise ValueError("max_narrative_bytes must be positive")
        self._narrative = narrative
        self._keep = frozenset(keep)
        self._event_id_factory = event_id_factory or (lambda: f"compaction-{uuid4().hex}")
        self._max_narrative_bytes = max_narrative_bytes
        # Write-time policy of the caller (for example the lane's size and
        # protected-budget limits). Its problems refuse the summary before
        # anything is appended; replay does not depend on it.
        self._admission = admission

    def compact(self, request: CompactionRequest) -> CompactionResult:
        events = _source_events(request)
        outside = sorted(self._keep - {event.sequence for event in events})
        if outside:
            raise CompactionValidationError(
                "keep_sequences outside the source range: "
                + ", ".join(str(item) for item in outside[:16])
            )
        canonical = _structured(request)
        modalities = tuple(
            projected for event in events
            if event.sequence in self._keep
            and (projected := summarized_modality(event)) is not None
        )
        if not self._narrative.strip():
            raise CompactionValidationError("model summary narrative is required")
        summary = CompactionSummary(
            facts=canonical.facts, decisions=canonical.decisions,
            unresolved_tasks=canonical.unresolved_tasks, artifacts=canonical.artifacts,
            tool_outcomes=canonical.tool_outcomes, modalities=modalities,
            confidence=canonical.confidence, narrative=self._narrative,
        )
        event = CompactionEvent(
            self._event_id_factory(), request.session_id, request.source_range, summary,
        )
        result = CompactionResult(
            request.session_id, request.source_range, summary, event,
            self._evaluate(request, summary),
        )
        validate_compaction_result(request, result)
        return result

    def validate(self, request: CompactionRequest, result: CompactionResult) -> CompactionValidation:
        validate_compaction_result(request, result)
        return self._evaluate(request, result.summary)

    def _evaluate(
        self, request: CompactionRequest, summary: CompactionSummary,
    ) -> CompactionValidation:
        problems = model_summary_problems(
            request, summary, max_narrative_bytes=self._max_narrative_bytes,
        )
        if self._admission is not None and not problems:
            problems = tuple(self._admission(request, summary))
        expected = tuple(dict.fromkeys(
            fact for event in _source_events(request)
            for fact in _strings(event.payload.get("facts"))
        ))
        retained = tuple(fact for fact in expected if fact in summary.facts)
        missing = tuple(fact for fact in expected if fact not in summary.facts)
        if problems:
            events = _source_events(request)
            critical = (
                critical_retention_problems(events, summary)
                + protected_event_problems(events, summary)
            )
            return CompactionValidation(
                False, retained, missing, describe_problems(problems, critical),
            )
        return CompactionValidation(
            True, retained, missing, "model summary and critical history retained",
        )


@dataclass(frozen=True, slots=True)
class SummaryRange:
    """The range one persisted ``compaction.completed`` event replaces.

    Immutable value; ``summary_sequence`` is the sequence of the summary
    event itself (its position in the ordered log), ``start``/``end`` the
    inclusive source range, ``model_authored`` whether the payload carries
    ``summary_author``.
    """

    summary_sequence: int
    start: int
    end: int
    event_id: str
    model_authored: bool


def summary_range_of(event: SessionEvent) -> SummaryRange:
    """The :class:`SummaryRange` of one ``compaction.completed`` event.

    Reads only the source range and author marker; the summary itself is
    validated separately (``validate_persisted_event``). Raises
    ``CompactionValidationError`` when the range is missing or malformed.
    """
    source = event.payload.get("source_range")
    if not isinstance(source, Mapping):
        raise CompactionValidationError("persisted compaction source range is malformed")
    start, end = source.get("start_sequence"), source.get("end_sequence")
    if type(start) is not int or type(end) is not int or start < 1 or end < start:
        raise CompactionValidationError("persisted compaction source range is invalid")
    return SummaryRange(
        event.sequence, start, end, event.event_id, "summary_author" in event.payload,
    )


def resolve_active_summaries(ranges: Iterable[SummaryRange]) -> tuple[SummaryRange, ...]:
    """The summaries shown in place of their ranges, ordered by ``start``.

    Summaries are applied in log order (``summary_sequence``). A summary that
    overlaps no active summary becomes active. A model-authored summary whose
    range completely contains every active summary it overlaps supersedes
    them (they stop being shown; their events stay in the log). Any other
    overlap -- a partial overlap, a range strictly inside an active one, or an
    engine-written summary over an active one -- raises
    ``CompactionValidationError``.

    Pure and deterministic: the result depends only on the set of ranges, not
    on the order they are passed in. Cost is O(n * active) for n summaries.
    """
    active: list[SummaryRange] = []
    for item in sorted(ranges, key=lambda value: value.summary_sequence):
        hit = [
            prior for prior in active
            if prior.start <= item.end and item.start <= prior.end
        ]
        if hit and (
            not item.model_authored
            or any(not (item.start <= prior.start and prior.end <= item.end) for prior in hit)
        ):
            raise CompactionValidationError("compaction ranges overlap")
        active = [prior for prior in active if prior not in hit]
        active.append(item)
    return tuple(sorted(active, key=lambda value: value.start))


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return ()


__all__ = [
    "LANE_PROTECTED_HISTORY_TYPES",
    "MAX_MODEL_SUMMARY_BYTES", "MODEL_SUMMARY_AUTHOR", "ModelSummaryCompactionEngine",
    "SummaryRange", "describe_problems", "model_summary_problems",
    "resolve_active_summaries", "summary_range_of",
]
