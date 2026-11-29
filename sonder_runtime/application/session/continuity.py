"""Bounded durable-session continuity orchestration.

The pure fork/repair/checkpoint contracts remain the authorities for their
individual decisions.  This service only loads a bounded, integrity-checked
repository snapshot and connects those contracts to the canonical session
repository.  Retention execution is represented by append-only privacy
markers; the source history is never updated or deleted.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from ...domain.common.errors import IntegrityFailure, InvalidInput
from ...domain.common.events import DomainEvent
from ...domain.common.ids import SessionId
from ...domain.session_privacy import EventPrivacyClass
from ..context import LOCAL_OWNER, OperationContext
from ..ports.session_repository import SessionRepository, SessionEvent
from .checkpoint_privacy import CHECKPOINT_EVENT, RetentionCandidate, SessionCheckpointPrivacyService
from .checkpoints import ProjectionCheckpoint, checkpoint_projection
from .fork import ForkBoundary, SessionFork, fork_session
from .repair import SessionRepairPlan, plan_session_resume


# Upper bound for one retention marker's canonical payload when the repository
# does not declare a lower ``max_event_payload_bytes``.
_DEFAULT_MARKER_PAYLOAD_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class RetentionExecution:
    """Outcome of one retention run.

    ``applied`` lists exactly the candidates written into ``markers`` by this
    run. ``marker`` is the last marker written (``None`` when nothing was
    written). ``incomplete`` is True only when the service's
    ``max_markers_per_run`` stopped the run with expired events still unmarked;
    a rerun is guaranteed to make progress, so ``while result.incomplete`` loops
    terminate.  Every expired event is marked: a target whose full entry would
    not fit a marker is written as a bounded entry (see ``_bounded_target``).
    """

    session_id: str
    applied: tuple[RetentionCandidate, ...]
    marker: SessionEvent | None
    incomplete: bool = False
    markers: tuple[SessionEvent, ...] = ()


def _encoded_size(value: object) -> int:
    """UTF-8 size of the canonical JSON encoding session repositories store."""
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _event_id_digest(event_id: str) -> str:
    """Fixed-length stand-in for an ``event_id`` too long to store in a marker."""
    return "sha256:" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()


def _bounded_target(item: RetentionCandidate) -> dict[str, object]:
    """Marker entry of bounded size: ``event_id`` becomes its digest.

    Consumers redact by ``sequence`` + ``privacy_class`` only; ``event_id`` is
    just the dedup key, which ``execute_retention`` matches by digest as well.
    ``expires_at_utc`` is dropped because it is not bounded either.
    """
    return {
        "event_id": _event_id_digest(item.event_id), "sequence": item.sequence,
        "privacy_class": item.privacy_class.value,
    }


def _domain_events(events: Iterable[SessionEvent]) -> tuple[DomainEvent, ...]:
    return tuple(
        DomainEvent(
            event_type=event.event_type,
            aggregate_type="session",
            aggregate_id=event.session_id,
            sequence=event.sequence,
            payload=dict(event.payload),
            id=event.event_id,
            created_at=event.occurred_at_utc,
        )
        for event in events
    )


class SessionContinuityService:
    """Canonical, bounded orchestration for production session continuity."""

    RETENTION_MARKER_EVENT = "session.retention.applied"

    def __init__(
        self,
        repository: SessionRepository,
        checkpoint_privacy: SessionCheckpointPrivacyService | None = None,
        *,
        max_events: int = 10_000,
        max_targets_per_marker: int = 1_000,
        max_markers_per_run: int | None = None,
    ) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) or not 1 <= max_events <= 100_000:
            raise ValueError("max_events must be between 1 and 100000")
        if (isinstance(max_targets_per_marker, bool) or not isinstance(max_targets_per_marker, int)
                or max_targets_per_marker < 1):
            raise ValueError("max_targets_per_marker must be a positive integer")
        if max_markers_per_run is not None and (
            isinstance(max_markers_per_run, bool) or not isinstance(max_markers_per_run, int)
            or max_markers_per_run < 1
        ):
            raise ValueError("max_markers_per_run must be a positive integer")
        self._max_targets_per_marker = max_targets_per_marker
        self._max_markers_per_run = max_markers_per_run
        self._repository = repository
        self._checkpoint_privacy = checkpoint_privacy or SessionCheckpointPrivacyService(repository)
        self._max_events = max_events

    def _read_limit(self) -> int:
        adapter_limit = getattr(self._repository, "_max_read_limit", self._max_events)
        if isinstance(adapter_limit, bool) or not isinstance(adapter_limit, int) or adapter_limit < 1:
            adapter_limit = self._max_events
        return min(self._max_events, adapter_limit)

    def _marker_payload_budget(self) -> int:
        """Largest canonical marker payload: the default, lowered to the adapter's bound."""
        bound = getattr(self._repository, "max_event_payload_bytes", None)
        if isinstance(bound, bool) or not isinstance(bound, int) or bound < 1:
            return _DEFAULT_MARKER_PAYLOAD_BYTES
        return min(_DEFAULT_MARKER_PAYLOAD_BYTES, bound)

    @staticmethod
    def _marker_payload(targets: list[dict[str, object]]) -> dict[str, object]:
        return {
            "privacy_class": EventPrivacyClass.PUBLIC_METADATA.value,
            "action": "redact_or_expire",
            "targets": targets,
        }

    def _marker_chunks(
        self, pending: tuple[RetentionCandidate, ...],
    ) -> list[list[tuple[RetentionCandidate, dict[str, object]]]]:
        """Pack targets into markers bounded by target count and payload bytes.

        The size of a packed payload is exact: a JSON list encodes as its items
        joined by commas inside the envelope's ``[]``.  A target whose full entry
        cannot fit a marker on its own (for example an ``event_id`` so long that
        it alone exceeds the budget; the adapter does not bound ``event_id``
        length) is written as a bounded entry instead, so the event is still
        redacted.  If even that does not fit, the budget is smaller than one
        marker entry, so no marker can ever be written: that is a configuration
        error and raises IntegrityFailure before anything is written.
        """
        budget = self._marker_payload_budget()
        envelope = _encoded_size(self._marker_payload([]))
        chunks: list[list[tuple[RetentionCandidate, dict[str, object]]]] = []
        current: list[tuple[RetentionCandidate, dict[str, object]]] = []
        current_size = envelope
        for item in pending:
            target: dict[str, object] = {
                "event_id": item.event_id, "sequence": item.sequence,
                "privacy_class": item.privacy_class.value,
                "expires_at_utc": item.expires_at_utc,
            }
            size = _encoded_size(target)
            if envelope + size > budget:
                target = _bounded_target(item)
                size = _encoded_size(target)
                if envelope + size > budget:
                    raise IntegrityFailure("retention marker payload bound is smaller than one bounded entry")
            added = size + 1 if current else size
            if current and (len(current) >= self._max_targets_per_marker or current_size + added > budget):
                chunks.append(current)
                current, current_size, added = [], envelope, size
            current.append((item, target))
            current_size += added
        if current:
            chunks.append(current)
        return chunks

    def _retention_markers(self, session_id: str) -> tuple[SessionEvent, ...]:
        """Load every retention marker of the session via search + keyset fallback."""
        limit = self._read_limit()
        markers = self._repository.search(
            session_id=session_id, event_type=self.RETENTION_MARKER_EVENT, limit=limit,
        )
        if len(markers) < limit:
            return tuple(markers)
        found: list[SessionEvent] = []
        start, scanned = 1, 0
        max_scan = max(self._max_events, 100_000)
        while True:
            page = self._repository.read_range(session_id, start_sequence=start, limit=limit)
            if not page:
                break
            scanned += len(page)
            if scanned > max_scan:
                raise IntegrityFailure("session history exceeds retention marker scan bound")
            if page[-1].sequence < start:
                raise IntegrityFailure("session read did not advance past its start sequence")
            found.extend(event for event in page if event.event_type == self.RETENTION_MARKER_EVENT)
            if len(page) < limit:
                break
            start = page[-1].sequence + 1
        return tuple(found)

    def _snapshot(self, session_id: str) -> tuple[SessionEvent, ...]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise InvalidInput("session_id must be non-empty")
        limit = self._read_limit()
        events = self._repository.read_range(session_id, limit=limit)
        report = self._repository.inspect_integrity(session_id, limit=limit)
        if not report.valid or report.checked_events != len(events):
            raise IntegrityFailure("session history failed integrity verification")
        if (
            report.first_sequence != (events[0].sequence if events else None)
            or report.last_sequence != (events[-1].sequence if events else None)
        ):
            raise IntegrityFailure("session integrity report does not match continuity snapshot")
        if len(events) == limit:
            raise IntegrityFailure("session history exceeds continuity bound")
        return events

    def fork(
        self,
        session_id: str,
        boundary: ForkBoundary | int,
        *,
        child_session_id: SessionId | None = None,
    ) -> SessionFork:
        """Plan a fork from an integrity-checked durable source stream."""
        events = _domain_events(self._snapshot(session_id))
        return fork_session(events, boundary, child_session_id=child_session_id)

    def resume(self, session_id: str) -> SessionRepairPlan:
        """Plan a safe resume without replaying discarded effectful tails."""
        return plan_session_resume(_domain_events(self._snapshot(session_id)))

    def checkpoint(self, session_id: str, *, projection_version: int = 1,
                   context: OperationContext | None = None) -> ProjectionCheckpoint:
        """Build and durably save a source-pinned projection checkpoint."""
        if context is None or context.principal_id != LOCAL_OWNER or context.expired:
            raise PermissionError("local owner authority is required for checkpoint creation")
        events = tuple(event for event in self._snapshot(session_id)
                       if event.event_type not in {CHECKPOINT_EVENT, self.RETENTION_MARKER_EVENT})
        if not events:
            raise InvalidInput("cannot checkpoint an empty session")
        checkpoint = checkpoint_projection(
            _domain_events(events),
            source_hash=events[-1].event_hash,
            projection_version=projection_version,
        )
        self._checkpoint_privacy.save_checkpoint(checkpoint)
        return checkpoint

    def load_checkpoint(self, session_id: str) -> ProjectionCheckpoint | None:
        """Load only a checkpoint that is current for the verified stream."""
        events = tuple(event for event in self._snapshot(session_id)
                       if event.event_type not in {CHECKPOINT_EVENT, self.RETENTION_MARKER_EVENT})
        if not events:
            return None
        return self._checkpoint_privacy.load_checkpoint(
            session_id,
            source_sequence=events[-1].sequence,
            source_hash=events[-1].event_hash,
        )

    def retention_candidates(
        self, session_id: str, *, now_utc: datetime | None = None, limit: int | None = None,
    ) -> tuple[RetentionCandidate, ...]:
        self._snapshot(session_id)
        return self._checkpoint_privacy.retention_candidates(session_id, now_utc=now_utc, limit=limit)

    def execute_retention(
        self, session_id: str, *, now_utc: datetime | None = None, limit: int | None = None,
        context: OperationContext | None = None,
    ) -> RetentionExecution:
        """Append privacy markers in bounded chunks; never mutate or delete history.

        Every expired, not-yet-marked event is written, split over as many
        markers as needed: each carries at most ``max_targets_per_marker``
        targets and stays under the marker payload byte budget (the repository's
        ``max_event_payload_bytes`` when it declares one).  When the service was
        built with ``max_markers_per_run`` and the backlog needs more markers,
        the run stops after that many, returns ``incomplete=True`` and lists in
        ``applied`` only the targets actually marked; a later call continues
        (already-marked targets are skipped).  A target too large for a full
        entry is marked with a bounded entry (digest ``event_id``).  If an append fails part-way, the
        markers already written stay and a rerun skips their targets.
        """
        if context is None or context.principal_id != LOCAL_OWNER or context.expired:
            raise PermissionError("local owner authority is required for retention execution")
        candidates = self.retention_candidates(session_id, now_utc=now_utc, limit=limit)
        # Keys are (event_id or its digest, sequence): a rerun recognises both entry forms.
        applied_ids: set[tuple[object, object]] = set()
        for event in self._retention_markers(session_id):
            targets = event.payload.get("targets")
            if not isinstance(targets, list):
                raise IntegrityFailure("retention marker envelope is invalid")
            for target in targets:
                if not isinstance(target, dict):
                    raise IntegrityFailure("retention marker target is invalid")
                applied_ids.add((target.get("event_id"), target.get("sequence")))
        pending = tuple(
            candidate for candidate in candidates
            if (candidate.event_id, candidate.sequence) not in applied_ids
            and (_event_id_digest(candidate.event_id), candidate.sequence) not in applied_ids
        )
        if not pending:
            return RetentionExecution(session_id, (), None)
        chunks = self._marker_chunks(pending)
        run = chunks if self._max_markers_per_run is None else chunks[:self._max_markers_per_run]
        markers: list[SessionEvent] = []
        done: list[RetentionCandidate] = []
        for chunk in run:
            markers.append(self._repository.append(
                session_id,
                self.RETENTION_MARKER_EVENT,
                self._marker_payload([target for _, target in chunk]),
            ))
            done.extend(item for item, _ in chunk)
        return RetentionExecution(
            session_id, tuple(done), markers[-1], len(chunks) > len(run), tuple(markers),
        )


__all__ = ["RetentionExecution", "SessionContinuityService"]
