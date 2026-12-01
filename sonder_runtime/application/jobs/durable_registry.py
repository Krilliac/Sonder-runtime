"""Parent-linked durable job registry (REMAINING-JOB-002-004).

The registry is the application seam shared by generic jobs, workflows, and
execution-world adapters.  It keeps immutable job records, bounded output,
and restart observations together; a persistence adapter can replace the
reference store without changing the lifecycle contract.  Process cleanup is
an explicit platform contract.  This module creates and validates cleanup
requests but never claims to terminate an operating-system process itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from threading import RLock
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, Protocol

from ..execution.world_control import (
    BoundedOutputBuffer,
    OutputPage,
    OutputStream,
    OutputWatermark,
    SpillReference,
)
from ..operations.startup_reconciliation import (
    DrainAction,
    DrainPlan,
    ProcessTreeCleanupIntent,
    RecordKind,
    StartupObservation,
    build_drain_plan,
    recorded_process_identity,
)
from ..ports.jobs import (
    JobIdentity, JobRecord, JobStatus, MAX_JOB_ATTEMPTS, TERMINAL_JOB_STATUSES,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Upper bound on the entries one ``append_outputs`` call may carry, so one
# registry transaction stays bounded whatever a producer hands it.
MAX_OUTPUT_APPEND_BATCH = 4096


@dataclass(frozen=True, slots=True)
class OutputAppend:
    """One output line for ``append_outputs``, validated like ``append_output``."""

    stream: OutputStream
    data: str
    spill: SpillReference | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.stream, OutputStream) or not isinstance(self.data, str):
            raise TypeError("stream and data are required")
        if self.spill is not None and not isinstance(self.spill, SpillReference):
            raise TypeError("spill must be a SpillReference")


def validated_output_batch(entries: Iterable[OutputAppend]) -> tuple[OutputAppend, ...]:
    """Validate a whole batch before any of it is published."""
    if isinstance(entries, (str, bytes)):
        raise TypeError("output entries must be OutputAppend values")
    batch = tuple(entries)
    if len(batch) > MAX_OUTPUT_APPEND_BATCH:
        raise ValueError(f"output batch exceeds {MAX_OUTPUT_APPEND_BATCH} entries")
    if not all(isinstance(entry, OutputAppend) for entry in batch):
        raise TypeError("output entries must be OutputAppend values")
    return batch


class CleanupRefusal(str, Enum):
    """Typed reason a supervisor sent no signal for a cleanup request.

    Callers decide what to do with a refused request from the receipt's
    ``disposition``, never from this value alone and never from the free-text
    ``detail``.  ``is_deterministic`` answers only "can a retry of the
    identical request change the outcome"; it does not say whether the tree is
    gone (``NO_PGID`` and ``UNSUPPORTED_PLATFORM`` follow a probe that found
    the root alive).  ``PROBE_UNKNOWN`` means the process identity could not
    be checked, so the request must be retried.  ``ROOT_GONE`` means the root
    was proven gone before any signal could be sent.
    """

    NO_IDENTITY = "no_identity"
    IDENTITY_FOREIGN = "identity_foreign"
    PROBE_UNKNOWN = "probe_unknown"
    NO_PGID = "no_pgid"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    ROOT_GONE = "root_gone"

    @property
    def is_deterministic(self) -> bool:
        """True when retrying the identical request cannot change the outcome."""
        return self is not CleanupRefusal.PROBE_UNKNOWN


class RootState(str, Enum):
    """What the supervisor knew about the recorded root when it answered.

    ``NOT_PROBED``: no identity probe ran.  ``ALIVE``: the probe confirmed the
    recorded instance is running.  ``DEAD``: the root is proven exited (probe
    or an in-process reaped handle).  ``FOREIGN``: the recorded pid now
    belongs to another process, so the original root is gone.  ``UNKNOWN``:
    the probe could not tell.
    """

    NOT_PROBED = "not_probed"
    ALIVE = "alive"
    DEAD = "dead"
    FOREIGN = "foreign"
    UNKNOWN = "unknown"


class CleanupDisposition(str, Enum):
    """What a caller must do with a cleanup receipt.

    ``COMPLETE``: the tree is proven gone.  ``RETRY``: the outcome may change,
    keep the job active and ask again.  ``ROOT_GONE``: the root is proven gone
    but its tree is not proven contained; settle the job as not contained.
    ``UNCONTAINABLE``: the root may still be alive and no retry of the same
    request can contain it; park the job without a signal.
    """

    COMPLETE = "complete"
    RETRY = "retry"
    ROOT_GONE = "root_gone"
    UNCONTAINABLE = "uncontainable"


@dataclass(frozen=True, slots=True)
class ProcessTreeCleanupRequest:
    """Bounded request handed to a platform process supervisor.

    By default a request is treated as naming a pid that may have been
    recycled since it was recorded (restart reconciliation, graceful drain,
    a cancel of a restored job): a supervisor must refuse to signal it unless
    ``process_identity`` is present and the probe confirms that exact process
    instance.  ``live_handle=True`` (keyword-only) is an assertion by the
    caller that it holds a live, in-process handle to the process (for
    example the ``Popen`` it launched), so the pid cannot have been reused;
    only then may the request omit ``process_identity``.  Every construction
    site is classified in ``tests/test_durable_cleanup_identity.py``.
    """

    job_id: str
    process_id: int
    process_group_id: int | None
    max_descendants: int = 64
    reason: str = "job cancelled"
    process_identity: str | None = None
    root_exited: bool = False
    live_handle: bool = field(default=False, kw_only=True)
    # False: when the exited root's group still exists, report it and never signal it.
    signal_survivors: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if not self.job_id.strip() or self.process_id <= 0:
            raise ValueError("job_id and positive process_id are required")
        if self.process_group_id is not None and self.process_group_id <= 0:
            raise ValueError("process_group_id must be positive")
        if isinstance(self.max_descendants, bool) or self.max_descendants < 1:
            raise ValueError("max_descendants must be positive")
        if not self.reason.strip():
            raise ValueError("cleanup reason is required")
        if self.process_identity is not None and not self.process_identity.strip():
            raise ValueError("process identity must be non-empty when provided")
        if type(self.root_exited) is not bool:
            raise ValueError("root_exited must be a Boolean")
        if type(self.live_handle) is not bool:
            raise ValueError("live_handle must be a Boolean")
        if type(self.signal_survivors) is not bool:
            raise ValueError("signal_survivors must be a Boolean")


@dataclass(frozen=True, slots=True)
class ProcessTreeCleanupReceipt:
    """Truthful result returned by a platform cleanup adapter.

    ``refusal`` is set only when no signal was sent and says why; ``None`` on
    an unrequested receipt means the reason is not classified, which callers
    must treat as retryable.  ``root_state`` records what the supervisor knew
    about the recorded root.  Callers act on ``disposition``.
    """

    job_id: str
    requested: bool
    descendants_seen: int = 0
    descendants_terminated: int = 0
    complete: bool = False
    detail: str = ""
    refusal: CleanupRefusal | None = None
    root_state: RootState = RootState.NOT_PROBED

    def __post_init__(self) -> None:
        if not isinstance(self.root_state, RootState):
            raise ValueError("root_state must be a RootState")
        if self.refusal is not None:
            if not isinstance(self.refusal, CleanupRefusal):
                raise ValueError("refusal must be a CleanupRefusal")
            if self.requested:
                raise ValueError("a refused cleanup cannot also be requested")
        if self.descendants_seen < 0 or self.descendants_terminated < 0:
            raise ValueError("cleanup counts cannot be negative")
        if self.descendants_terminated > self.descendants_seen:
            raise ValueError("terminated descendants cannot exceed seen descendants")
        if self.complete and not self.requested:
            raise ValueError("complete cleanup requires a requested cleanup")
        if self.complete and self.descendants_terminated != self.descendants_seen:
            raise ValueError("complete cleanup requires every seen descendant terminated")

    @property
    def disposition(self) -> CleanupDisposition:
        """Classify this receipt for cancel, reconcile and drain callers."""
        if self.complete:
            return CleanupDisposition.COMPLETE
        if self.requested or self.refusal is None or not self.refusal.is_deterministic:
            return CleanupDisposition.RETRY
        if self.root_state in (RootState.DEAD, RootState.FOREIGN):
            return CleanupDisposition.ROOT_GONE
        if self.root_state in (RootState.ALIVE, RootState.NOT_PROBED):
            return CleanupDisposition.UNCONTAINABLE
        return CleanupDisposition.RETRY


@dataclass(frozen=True, slots=True)
class JobRecoveryReport:
    """Typed result of bounded restart reconciliation and cleanup.

    ``interrupted_job_ids`` lists jobs written as interrupted by recovery.  In
    proof mode that includes records settled on a refusal or with only the
    root's death proven (the settlement outcome is recorded on the job);
    ``uncontained_job_ids`` is always empty there.  In blanket mode
    ``interrupted_job_ids`` lists jobs whose orphan tree cleanup was proven
    complete, and ``uncontained_job_ids`` lists jobs settled as interrupted
    although no signal was sent because the supervisor returned a
    deterministic ``CleanupRefusal`` (no recorded identity, the recorded pid
    now belongs to another process, no process group, unsupported platform);
    their process tree is not proven contained.  A ``PROBE_UNKNOWN`` refusal
    or an unclassified unrequested receipt leaves the job active so the next
    pass retries it.
    """

    plan: DrainPlan
    cleanup_receipts: tuple[ProcessTreeCleanupReceipt, ...]
    interrupted_job_ids: tuple[str, ...]
    uncontained_job_ids: tuple[str, ...] = ()
    deferred_cleanups: int = 0
    # Records the proof-mode scan examined (0 in blanket mode).
    scanned_records: int = 0


class ProcessTreeCleanupContract(Protocol):
    """Platform-owned process-tree cleanup operation."""

    def cleanup(self, request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupReceipt: ...


@dataclass(frozen=True, slots=True)
class DurableJobView:
    """A registry record plus bounded execution metadata."""

    record: JobRecord
    parent_job_id: str | None
    child_job_ids: tuple[str, ...]
    process_id: int | None = None
    process_group_id: int | None = None
    metadata: Mapping[str, Any] | None = None


class DurableJobRegistry:
    """Thread-safe reference registry for all durable job surfaces.

    The reference implementation is intentionally in-memory, but its public
    operations use immutable records and monotonic revisions so a durable
    adapter can implement the same compare-and-set behavior.  A cancelled
    parent propagates cancellation to every descendant in stable order.
    """

    def __init__(self, *, clock: Callable[[], str] = _now, output_bounds: tuple[int, int] = (256, 64 * 1024)) -> None:
        max_events, max_bytes = output_bounds
        if max_events < 1 or max_bytes < 1:
            raise ValueError("output bounds must be positive")
        self._clock = clock
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._records: dict[str, JobRecord] = {}
        self._children: dict[str, list[str]] = {}
        self._outputs: dict[str, BoundedOutputBuffer] = {}
        self._processes: dict[str, tuple[int, int | None]] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._cleanup_evidence: dict[str, str] = {}
        self._lock = RLock()

    def _record_process_cleanup(self, job_id: str, proof: Mapping[str, Any]) -> None:
        """Provider-internal evidence sink; never exposed as a job mutation tool."""
        import json

        with self._lock:
            record = self.poll(job_id)
            _validate_cleanup_evidence(record, proof)
            encoded = json.dumps(proof, sort_keys=True, separators=(",", ":"))
            previous = self._cleanup_evidence.get(job_id)
            if previous is not None and previous != encoded:
                raise ValueError("immutable process cleanup evidence conflict")
            self._cleanup_evidence[job_id] = encoded

    def process_cleanup_proof(self, job_id: str) -> dict[str, Any] | None:
        import json

        with self._lock:
            value = self._cleanup_evidence.get(job_id)
            if value is None:
                return None
            loaded = json.loads(value)
            return loaded if isinstance(loaded, dict) else None

    def start(
        self,
        identity: JobIdentity,
        *,
        parent_job_id: str | None = None,
        process_id: int | None = None,
        process_group_id: int | None = None,
        max_attempts: int = 3,
        metadata: Mapping[str, Any] | None = None,
    ) -> JobRecord:
        """Create one pending job and validate its parent before publication."""
        if not isinstance(identity, JobIdentity):
            raise TypeError("identity must be a JobIdentity")
        parent = parent_job_id if parent_job_id is not None else identity.parent_job_id
        if parent == identity.job_id:
            raise ValueError("a job cannot be its own parent")
        with self._lock:
            if identity.job_id in self._records:
                raise ValueError(f"job {identity.job_id!r} already exists")
            if parent is not None and parent not in self._records:
                raise KeyError(f"parent job {parent!r} not found")
            if process_id is not None and process_id <= 0:
                raise ValueError("process_id must be positive")
            if process_group_id is not None and process_group_id <= 0:
                raise ValueError("process_group_id must be positive")
            if (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                    or not 1 <= max_attempts <= MAX_JOB_ATTEMPTS):
                raise ValueError(f"max_attempts must be between 1 and {MAX_JOB_ATTEMPTS}")
            if metadata is not None and not isinstance(metadata, Mapping):
                raise TypeError("metadata must be a mapping")
            if parent != identity.parent_job_id:
                identity = replace(identity, parent_job_id=parent)
            now = self._clock()
            record = JobRecord(
                identity, JobStatus.PENDING, 0, now, now,
                attempt=0, max_attempts=max_attempts,
            )
            self._records[identity.job_id] = record
            self._children.setdefault(identity.job_id, [])
            if parent is not None:
                self._children.setdefault(parent, []).append(identity.job_id)
            self._outputs[identity.job_id] = BoundedOutputBuffer(
                max_events=self._max_events, max_bytes=self._max_bytes
            )
            if process_id is not None:
                self._processes[identity.job_id] = (process_id, process_group_id)
            self._metadata[identity.job_id] = dict(metadata or {})
            return record

    def attach_process(
        self,
        job_id: str,
        *,
        process_id: int,
        process_group_id: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> JobRecord:
        """Attach one owned process to a previously reserved durable job."""
        if isinstance(process_id, bool) or process_id <= 0:
            raise ValueError("process_id must be positive")
        if process_group_id is not None and (
            isinstance(process_group_id, bool) or process_group_id <= 0
        ):
            raise ValueError("process_group_id must be positive")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        with self._lock:
            current = self.poll(job_id)
            if current.is_terminal:
                raise ValueError("cannot attach a process to a terminal job")
            if job_id in self._processes:
                raise ValueError("job already has an attached process")
            self._processes[job_id] = (process_id, process_group_id)
            self._metadata[job_id].update(dict(metadata or {}))
            updated = replace(
                current,
                revision=current.revision + 1,
                updated_at=self._clock(),
            )
            self._records[job_id] = updated
            return updated

    def bind_cancel_request(
        self, job_id: str, *, idempotency_key: str, request_digest: str,
    ) -> None:
        """Durably bind one journaled cancellation request to this job.

        The record revision is unchanged: revision-bound cleanup evidence
        published earlier must stay valid, and the binding is not a lifecycle
        transition.
        """
        with self._lock:
            record = self.poll(job_id)
            updated = _bind_cancel_request_metadata(
                self._metadata.get(job_id), idempotency_key, request_digest, record,
            )
            if updated is not None:
                self._metadata[job_id] = updated

    def list(
        self,
        *,
        parent_job_id: str | None = None,
        include_terminal: bool = True,
        limit: int = 100,
    ) -> tuple[JobRecord, ...]:
        """Return a bounded, stable listing optionally scoped to one parent."""
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        with self._lock:
            ids = tuple(self._children.get(parent_job_id, ())) if parent_job_id is not None else tuple(self._records)
            values = tuple(self._records[job_id] for job_id in ids)
            if parent_job_id is None:
                values = tuple(self._records.values())
            if not include_terminal:
                values = tuple(record for record in values if record.status not in TERMINAL_JOB_STATUSES)
            return values[:limit]

    def iter_kind(
        self,
        kind_prefix: str,
        *,
        include_terminal: bool = True,
        page_size: int = 256,
    ) -> Iterator[JobRecord]:
        """Iterate a stable kind-scoped snapshot without a fixed recovery cap."""
        if not isinstance(kind_prefix, str):
            raise TypeError("kind_prefix must be text")
        if isinstance(page_size, bool) or not 1 <= page_size <= 4096:
            raise ValueError("page_size must be within 1..4096")
        with self._lock:
            records = tuple(
                record
                for record in self._records.values()
                if record.identity.kind.startswith(kind_prefix)
                and (include_terminal or not record.is_terminal)
            )
        for offset in range(0, len(records), page_size):
            yield from records[offset:offset + page_size]

    def poll(self, job_id: str) -> JobRecord:
        with self._lock:
            try:
                return self._records[job_id]
            except KeyError as exc:
                raise KeyError(f"unknown job {job_id!r}") from exc

    def view(self, job_id: str) -> DurableJobView:
        with self._lock:
            record = self.poll(job_id)
            process = self._processes.get(job_id)
            process_id, process_group_id = process if process is not None else (None, None)
            return DurableJobView(
                record,
                record.identity.parent_job_id,
                tuple(self._children.get(job_id, ())),
                process_id,
                process_group_id,
                dict(self._metadata.get(job_id, {})),
            )

    def stream(
        self,
        job_id: str,
        *,
        after: OutputWatermark | None = None,
        max_events: int = 64,
        max_bytes: int = 16 * 1024,
    ) -> OutputPage:
        with self._lock:
            self.poll(job_id)
            return self._outputs[job_id].read(after, max_events=max_events, max_bytes=max_bytes)

    def append_output(
        self,
        job_id: str,
        stream: OutputStream,
        data: str,
        *,
        spill: SpillReference | None = None,
    ) -> None:
        with self._lock:
            self.poll(job_id)
            self._outputs[job_id].append(stream, data, spill=spill)

    def append_outputs(self, job_id: str, entries: Iterable[OutputAppend]) -> None:
        """Publish several output lines atomically, in order.

        Every entry is validated before the first is appended, and the
        registry lock is held for the whole batch, so a reader observes
        either none or all of it.  Each entry goes through ``append_output``:
        sequence numbers, retention and any per-line override behave exactly
        as if the lines had been appended one at a time.
        """
        batch = validated_output_batch(entries)
        with self._lock:
            self.poll(job_id)
            for entry in batch:
                self.append_output(job_id, entry.stream, entry.data, spill=entry.spill)

    def transition(
        self,
        job_id: str,
        status: JobStatus,
        *,
        result: Any = None,
        error: str = "",
        expected_revision: int | None = None,
        expected_status: JobStatus | None = None,
    ) -> JobRecord:
        """Publish a monotonic state transition for an adapter/worker."""
        if not isinstance(status, JobStatus):
            raise TypeError("status must be a JobStatus")
        with self._lock:
            current = self.poll(job_id)
            if (
                (expected_revision is not None and current.revision != expected_revision)
                or (expected_status is not None and current.status is not expected_status)
            ):
                return current
            if current.is_terminal:
                return current
            if status is JobStatus.SUCCEEDED and error:
                raise ValueError("successful jobs cannot carry an error")
            attempt = current.attempt
            if status is JobStatus.RUNNING and current.status is not JobStatus.RUNNING:
                if attempt >= current.max_attempts:
                    raise ValueError("job retry budget is exhausted")
                attempt += 1
            now = self._clock()
            updated = replace(
                current, status=status, revision=current.revision + 1,
                updated_at=now, result=result, error=error, attempt=attempt,
            )
            self._records[job_id] = updated
            return updated

    def cancel(
        self,
        job_id: str,
        *,
        reason: str = "cancelled",
        max_descendants: int = 256,
    ) -> tuple[JobRecord, ...]:
        """Cancel a job and all descendants, returning stable changed records."""
        if not reason.strip():
            raise ValueError("cancellation reason is required")
        if isinstance(max_descendants, bool) or max_descendants < 0:
            raise ValueError("max_descendants must be a non-negative integer")
        with self._lock:
            self.poll(job_id)
            ids: list[str] = []
            queue = [job_id]
            while queue:
                current_id = queue.pop(0)
                ids.append(current_id)
                if len(ids) - 1 > max_descendants:
                    raise ValueError("job cancellation exceeds max_descendants")
                queue.extend(self._children.get(current_id, ()))
            changed: list[JobRecord] = []
            for current_id in ids:
                current = self._records[current_id]
                if current.is_terminal:
                    changed.append(current)
                    continue
                changed.append(self.transition(current_id, JobStatus.CANCELLED, error=reason))
            return tuple(changed)

    def request_cancellation(
        self,
        job_id: str,
        *,
        reason: str = "cancelled",
        max_descendants: int = 256,
    ) -> tuple[JobRecord, ...]:
        """Persist a nonterminal cancellation intent before OS cleanup."""
        if not reason.strip():
            raise ValueError("cancellation reason is required")
        if isinstance(max_descendants, bool) or max_descendants < 0:
            raise ValueError("max_descendants must be a non-negative integer")
        with self._lock:
            self.poll(job_id)
            ids: list[str] = []
            queue = [job_id]
            while queue:
                current_id = queue.pop(0)
                ids.append(current_id)
                if len(ids) - 1 > max_descendants:
                    raise ValueError("job cancellation exceeds max_descendants")
                queue.extend(self._children.get(current_id, ()))
            records: list[JobRecord] = []
            for current_id in ids:
                current = self._records[current_id]
                if current.is_terminal or current.status is JobStatus.CANCELLATION_REQUESTED:
                    records.append(current)
                    continue
                records.append(self.transition(
                    current_id,
                    JobStatus.CANCELLATION_REQUESTED,
                    error=reason,
                ))
            return tuple(records)

    def retry(self, job_id: str, *, expected_revision: int | None = None) -> JobRecord | None:
        """Explicitly requeue failed or interrupted work within its retry budget."""
        with self._lock:
            current = self.poll(job_id)
            if expected_revision is not None and current.revision != expected_revision:
                return None
            if current.status not in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
                raise ValueError("only failed or interrupted jobs can be retried")
            if current.attempt >= current.max_attempts:
                raise ValueError("job retry budget is exhausted")
            updated = replace(
                current, status=JobStatus.PENDING, revision=current.revision + 1,
                updated_at=self._clock(), result=None, error="",
            )
            self._records[job_id] = updated
            return updated

    def collect(self, job_id: str) -> JobRecord:
        record = self.poll(job_id)
        if not record.is_terminal:
            raise ValueError("job is not terminal")
        return record

    def reconcile(
        self,
        *,
        owner_instance_id: str = "",
        owner_alive: bool | None = None,
        max_records: int = 100,
        max_process_descendants: int = 64,
    ) -> DrainPlan:
        """Classify active records after restart and return bounded cleanup intents."""
        with self._lock:
            observations = []
            for record in self._records.values():
                process = self._processes.get(record.identity.job_id)
                observations.append(StartupObservation(
                    RecordKind.JOB,
                    record.identity.job_id,
                    record.status.value,
                    owner_instance_id=owner_instance_id,
                    owner_alive=owner_alive,
                    checkpoint_available=record.status in {JobStatus.PAUSED, JobStatus.INTERRUPTED},
                    retryable=record.status in {JobStatus.PENDING, JobStatus.PAUSED, JobStatus.INTERRUPTED},
                    process_id=process[0] if process else None,
                    process_group_id=process[1] if process else None,
                    process_identity=recorded_process_identity(
                        self._metadata.get(record.identity.job_id)
                    ),
                ))
            plan = build_drain_plan(observations, max_records=max_records, max_process_descendants=max_process_descendants)
            for result in plan.results:
                if result.action is DrainAction.MARK_INTERRUPTED:
                    current = self._records[result.observation.record_id]
                    if (
                        not current.is_terminal
                        and current.status is not JobStatus.INTERRUPTED
                        and current.status is not JobStatus.CANCELLATION_REQUESTED
                    ):
                        self._records[current.identity.job_id] = replace(
                            current, status=JobStatus.INTERRUPTED, revision=current.revision + 1, updated_at=self._clock()
                        )
            return plan

    @staticmethod
    def cleanup_request(intent: ProcessTreeCleanupIntent) -> ProcessTreeCleanupRequest:
        if intent.process_id <= 0:
            raise ValueError("cleanup intent must contain a positive process id")
        return ProcessTreeCleanupRequest(
            intent.record_id, intent.process_id, intent.process_group_id,
            intent.max_descendants, intent.reason,
            process_identity=intent.process_identity,
        )


__all__ = [
    "CANCEL_REQUEST_BOUND_STATES", "CANCEL_REQUEST_DIGESTS", "CleanupDisposition", "CleanupRefusal",
    "DurableJobRegistry", "DurableJobView", "JobRecoveryReport",
    "MAX_CANCEL_REQUEST_BINDINGS", "MAX_OUTPUT_APPEND_BATCH", "OutputAppend",
    "ProcessTreeCleanupContract",
    "ProcessTreeCleanupReceipt", "ProcessTreeCleanupRequest", "RootState", "validated_output_batch",
]


def _validate_cleanup_evidence(record: JobRecord, proof: Mapping[str, Any]) -> None:
    if (
        not record.is_terminal
        or proof.get("job_id") != record.identity.job_id
        or proof.get("job_revision") != record.revision
        or proof.get("parent_session_id") != record.identity.parent_session_id
        or proof.get("status") != record.status.value
        or not all(
            proof.get(k) is True
            for k in ("process_exited", "containment_empty", "resources_released")
        )
    ):
        raise ValueError(
            "process cleanup evidence does not match terminal job identity"
        )


# Metadata key holding durable cancellation-request bindings for one job:
# ``{idempotency_key: request_sha256}``.  A worker writes the binding after its
# cancel intent is journaled and before it asks the provider to cancel, so a
# host verifier can later tie a terminal ``cancelled`` record to the exact
# journaled request.  The key names no worker family; bindings are write-once.
CANCEL_REQUEST_DIGESTS = "cancel_request_digests"
# Companion metadata key, written in the same update as each binding:
# ``{idempotency_key: {"revision": int, "status": str}}`` records the job
# record's revision and lifecycle status at the moment the request was bound.
# Terminal statuses are absorbing, so a binding made while the record was not
# terminal orders any later terminal transition after the binding; a binding
# made on an already-terminal record cannot show that this request caused (or
# was even admitted before) that outcome.
CANCEL_REQUEST_BOUND_STATES = "cancel_request_bound_states"
MAX_CANCEL_REQUEST_BINDINGS = 32
_CANCEL_KEY_MAX = 256


def _bind_cancel_request_metadata(
    metadata: Mapping[str, Any] | None,
    idempotency_key: str,
    request_digest: str,
    record: JobRecord,
) -> dict[str, Any] | None:
    """Return metadata with one new cancel binding, or ``None`` if unchanged.

    Rebinding a key to the same digest is an idempotent no-op that keeps the
    originally bound record state.  Rebinding it to another digest, malformed
    stored bindings, or exceeding the bound are refused, so the durable
    evidence can only ever name one request per key.  Each new binding also
    records ``record``'s revision and status at bind time under
    ``CANCEL_REQUEST_BOUND_STATES``.
    """
    if (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or len(idempotency_key) > _CANCEL_KEY_MAX
    ):
        raise ValueError("cancel binding idempotency key must be non-empty and bounded")
    if (
        not isinstance(request_digest, str)
        or len(request_digest) != 64
        or any(char not in "0123456789abcdef" for char in request_digest)
    ):
        raise ValueError("cancel binding request digest must be lowercase SHA-256 hex")
    current = dict(metadata or {})
    bindings = current.get(CANCEL_REQUEST_DIGESTS, {})
    if not isinstance(bindings, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in bindings.items()
    ):
        raise ValueError("stored cancel request bindings are malformed")
    bound_states = current.get(CANCEL_REQUEST_BOUND_STATES, {})
    if not isinstance(bound_states, dict) or not all(
        isinstance(key, str) and isinstance(value, dict)
        for key, value in bound_states.items()
    ):
        raise ValueError("stored cancel request bound states are malformed")
    prior = bindings.get(idempotency_key)
    if prior is not None:
        if prior != request_digest:
            raise ValueError("cancel request binding conflicts with a prior request")
        return None
    if len(bindings) >= MAX_CANCEL_REQUEST_BINDINGS:
        raise ValueError("cancel request bindings are exhausted for this job")
    revision = record.revision
    if type(revision) is not int or revision < 1:
        raise ValueError("cancel binding requires a positive record revision")
    current[CANCEL_REQUEST_DIGESTS] = {**bindings, idempotency_key: request_digest}
    current[CANCEL_REQUEST_BOUND_STATES] = {
        **bound_states,
        idempotency_key: {"revision": revision, "status": record.status.value},
    }
    return current
