"""SQLite-backed durable job registry (JOB-002/003/004)."""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import Any, Callable, Iterable, Iterator, Mapping
from uuid import uuid4

from sonder_runtime.application.execution.world_control import (
    BoundedOutputBuffer, OutputPage, OutputStream, OutputWatermark, SpillReference,
)
from sonder_runtime.application.jobs.durable_registry import (
    CleanupDisposition, DurableJobView, JobRecoveryReport, OutputAppend, ProcessTreeCleanupContract,
    ProcessTreeCleanupReceipt, ProcessTreeCleanupRequest, RootState, _bind_cancel_request_metadata,
    validated_output_batch,
)
from sonder_runtime.application.operations.startup_reconciliation import (
    DrainAction, DrainPlan, ProcessTreeCleanupIntent, ReconciliationClass, ReconciliationResult,
    RecordKind, StartupObservation, build_drain_plan, reconcile_observation,
    recorded_process_identity,
)
from sonder_runtime.application.ports.jobs import (
    JobClaim, JobCompletionReceipt, JobIdentity, JobReconciliationReport,
    JobRecord, JobStatus, MAX_JOB_ATTEMPTS, PROCESS_TREE_NOT_CONTAINED, TERMINAL_JOB_STATUSES,
)
from sonder_runtime.domain.common.errors import (
    CapacityExceeded,
    ConcurrencyConflict,
    DependencyUnavailable,
    IntegrityFailure,
    SonderError,
)


from sonder_runtime.adapters.process_liveness import (
    PROCESS_ALIVE, PROCESS_DEAD, probe_process, recorded_owner_state,
)
from .worker_capacity import SQLiteWorkerCapacity, initialize_capacity_schema


logger = logging.getLogger(__name__)


_DDL = """
CREATE TABLE IF NOT EXISTS durable_process_cleanup (
 job_id TEXT PRIMARY KEY REFERENCES durable_job(job_id) ON DELETE CASCADE,
 evidence TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS durable_job (
    job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, operation_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL, parent_job_id TEXT, parent_session_id TEXT,
    status TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, result_json TEXT, error TEXT NOT NULL,
    process_id INTEGER, process_group_id INTEGER, output_next INTEGER NOT NULL DEFAULT 1,
    output_dropped_before INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT,
    lease_until TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    claim_token TEXT,
    metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS durable_job_parent ON durable_job(parent_job_id);
CREATE INDEX IF NOT EXISTS durable_job_operation ON durable_job(operation_id);
CREATE TABLE IF NOT EXISTS durable_job_output (
    job_id TEXT NOT NULL, sequence INTEGER NOT NULL, stream TEXT NOT NULL,
    data TEXT NOT NULL, spill_json TEXT, PRIMARY KEY(job_id, sequence),
    FOREIGN KEY(job_id) REFERENCES durable_job(job_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS durable_job_receipt (
    job_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    receipt_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY(job_id, attempt),
    FOREIGN KEY(job_id) REFERENCES durable_job(job_id) ON DELETE CASCADE
);
"""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# How long one registry operation waits for a competing writer before it is
# reported as ``ConcurrencyConflict``.  A writer's commit can stall on fsync
# for seconds on a loaded host; the bound exists to fail a wedged store, not to
# turn ordinary contention into an error.
_BUSY_TIMEOUT_SECONDS = 15.0


def _storage_failure(exc: BaseException) -> SonderError:
    """Map SQLite/OS failures without leaking paths or driver vocabulary."""
    message = str(exc).casefold()
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        code &= 0xFF  # extended result codes retain the primary code here

    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or any(
        marker in message
        for marker in (
            "database is locked",
            "database table is locked",
            "database is busy",
        )
    ):
        return ConcurrencyConflict("durable job storage is busy; retry the operation")
    if code == sqlite3.SQLITE_FULL or any(
        marker in message for marker in ("database or disk is full", "disk full", "no space left")
    ):
        return CapacityExceeded("durable job storage has no free capacity")
    if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB} or any(
        marker in message for marker in ("malformed", "not a database", "corrupt")
    ):
        return IntegrityFailure("durable job storage failed integrity validation")
    if isinstance(exc, OSError) and exc.errno in {
        errno.ENOSPC,
        getattr(errno, "EDQUOT", errno.ENOSPC),
    }:
        return CapacityExceeded("durable job storage has no free capacity")
    return DependencyUnavailable("durable job storage is unavailable")


_ProcessProbe = Callable[[object, str | None], tuple[str, str | None]]

# Startup recovery settlement texts (proof mode).  Tests assert them exactly.
RECOVERY_NEVER_RECORDED = "owner process exited before a process was recorded"
RECOVERY_TREE_GONE = "owner process exited; process tree already gone"
RECOVERY_TREE_CLEANED = "owner process exited; orphan process tree cleaned"
RECOVERY_ROOT_ONLY = (
    "owner process exited; root process is gone, descendant absence is unproven on this platform"
)
RECOVERY_ROOT_TERMINATED = (
    "owner process exited; orphan process tree terminated, "
    "descendant absence is unproven on this platform"
)
_EXHAUSTED_REASON = "cleanup attempts exhausted; process still alive"

_CHILD_NEVER_RECORDED = "never_recorded"
_CHILD_GONE = "gone"
_CHILD_ALIVE = "alive"
_CHILD_UNKNOWN = "unknown"
_PROOF_PROCESS_GROUP = "process-group"
_PROOF_PID_REUSED = "pid-reused"
_PROOF_JOB_OBJECT = "job-object-kill-on-close"
_PROOF_ROOT_ONLY = "root-only"
_FULL_TREE_PROOFS = frozenset({_PROOF_PROCESS_GROUP, _PROOF_PID_REUSED, _PROOF_JOB_OBJECT})
_WINDOWS_JOB_PREFIX = "Local\\SonderProcess-"
_SETTLE_TO_INTERRUPTED = frozenset({
    JobStatus.PENDING, JobStatus.CLAIMED, JobStatus.RUNNING, JobStatus.PAUSED,
})
_OWNER_KEYS = ("owner_pid", "owner_identity", "owner_host", "owner_pidns")
_MAX_CLEANUP_ATTEMPTS = 3
_SCAN_PAGE = 256
_ROOT_EXIT_POLL_SECONDS = 2.0
_ROOT_EXIT_POLL_INTERVAL = 0.05


@dataclass(frozen=True, slots=True)
class _ScanRow:
    """One non-terminal record as read by the proof-mode scan (immutable)."""

    rowid: int
    job_id: str
    status: JobStatus
    revision: int
    error: str
    process_id: int | None
    process_group_id: int | None
    metadata: dict[str, Any]
    lease_until: str | None


@dataclass(frozen=True, slots=True)
class _CleanupTarget:
    """A dead owner's record that needs the supervisor."""

    row: _ScanRow
    identity: str | None
    root_exited: bool  # True: only confirm an exited root's process group
    attempts: int
    reason: str


@dataclass(frozen=True, slots=True)
class _ProofScan:
    plan: DrainPlan
    targets: tuple[_CleanupTarget, ...]
    interrupted: tuple[str, ...]
    scanned: int
    max_descendants: int


def _cleanup_attempts(metadata: Mapping[str, Any]) -> int:
    value = metadata.get("recovery_cleanup_attempts")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _cleanup_signalled(metadata: Mapping[str, Any]) -> bool:
    """Whether an earlier recovery cleanup actually requested a signal."""
    return metadata.get("recovery_cleanup_signalled") is True


def _child_identity(row: _ScanRow) -> str | None:
    identity = row.metadata.get("process_instance_identity")
    return identity if isinstance(identity, str) and identity.strip() else None


def _observation(row: _ScanRow, label: str, alive: bool | None) -> StartupObservation:
    return StartupObservation(
        RecordKind.JOB, row.job_id, row.status.value,
        owner_instance_id=label, owner_alive=alive,
        checkpoint_available=row.status in {JobStatus.PAUSED, JobStatus.INTERRUPTED},
        retryable=row.status in {JobStatus.PENDING, JobStatus.PAUSED, JobStatus.INTERRUPTED},
        process_id=row.process_id, process_group_id=row.process_group_id,
    )


def _settled_result(
    observation: StartupObservation, row: _ScanRow, written: JobStatus | None, reason: str,
) -> ReconciliationResult:
    if written is JobStatus.INTERRUPTED and row.status is not JobStatus.INTERRUPTED:
        return ReconciliationResult(
            observation, ReconciliationClass.ORPHANED, True, DrainAction.MARK_INTERRUPTED, reason,
        )
    if written is JobStatus.CANCELLED:
        return ReconciliationResult(
            observation, ReconciliationClass.TERMINAL, False, DrainAction.SKIP, reason,
        )
    return ReconciliationResult(
        observation, ReconciliationClass.ORPHANED, False, DrainAction.KEEP, reason,
    )


class SQLiteDurableJobRegistry(SQLiteWorkerCapacity):
    """Durable implementation of the parent-linked job lifecycle.

    Each mutating operation is transaction-scoped.  Process termination is
    never performed here: recovery emits a bounded request to the injected
    platform supervisor and records interruption only after a complete receipt.
    """

    def __init__(self, db_path: str | Path, *, clock: Callable[[], str] = _now,
                 output_bounds: tuple[int, int] = (256, 64 * 1024),
                 connect_factory: Callable[..., sqlite3.Connection] | None = None) -> None:
        max_events, max_bytes = output_bounds
        if max_events < 1 or max_bytes < 1:
            raise ValueError("output bounds must be positive")
        self._path = Path(db_path)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _storage_failure(exc) from exc
        self._clock, self._max_events, self._max_bytes = clock, max_events, max_bytes
        if connect_factory is not None and not callable(connect_factory):
            raise TypeError("connect_factory must be callable")
        self._connect_factory = connect_factory or owned_sqlite_connect
        self._lock = Lock()
        # ``journal_mode=WAL`` on an existing rollback-mode jobs.db needs an
        # exclusive database lock.  Two processes opening a pre-WAL registry
        # can race for it, so retry that transient conflict (as the fanout
        # store does) instead of failing a concurrent upgrade at startup. Worst
        # case the wait is about 2x ``_BUSY_TIMEOUT_SECONDS``: one busy-timeout
        # inside the final attempt plus the retry deadline before it.
        deadline = time.monotonic() + _BUSY_TIMEOUT_SECONDS
        while True:
            try:
                with self._connect() as connection:
                    # WAL lets readers proceed while a writer commits
                    # (rollback-journal mode blocks every reader for the
                    # writer's whole fsync-bound commit).  The mode is stored
                    # in the file; sidecars are covered by the owned-connection
                    # private-mode pass.
                    mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
                    if mode is None or str(mode[0]).lower() != "wal":
                        logger.warning(
                            "job registry could not enable WAL (journal_mode=%s); "
                            "continuing in that mode",
                            None if mode is None else mode[0],
                        )
                    initialize_schema(connection)
                    initialize_capacity_schema(connection)
                break
            except ConcurrencyConflict:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open one bounded transaction and always release its file handle.

        The injected factory is deliberately narrow: production keeps stdlib
        SQLite while reliability tests can fail a specific statement without
        sleeps, filesystem quotas, or touching an operator database.
        """
        try:
            connection = self._connect_factory(str(self._path), timeout=_BUSY_TIMEOUT_SECONDS)
            with closing(connection):
                connection.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_SECONDS * 1000)}")
                connection.execute("PRAGMA foreign_keys=ON")
                with connection:
                    yield connection
        except (sqlite3.Error, OSError) as exc:
            raise _storage_failure(exc) from exc

    @staticmethod
    def _record(row: tuple[Any, ...] | None) -> JobRecord | None:
        if row is None:
            return None
        job_id, kind, operation, idem, parent, parent_session, status, revision, created, updated, result, error, *_ = row
        identity = JobIdentity(job_id, kind, operation, idem, parent, parent_session)
        attempt = int(row[18]) if len(row) > 18 else 0
        max_attempts = int(row[19]) if len(row) > 19 else 3
        return JobRecord(
            identity, JobStatus(status), revision, created, updated,
            None if result is None else json.loads(result), error,
            attempt, max_attempts,
        )

    def _row(self, connection: sqlite3.Connection, job_id: str) -> tuple[Any, ...] | None:
        return connection.execute(
            "SELECT job_id,kind,operation_id,idempotency_key,parent_job_id,parent_session_id,status,"
            "revision,created_at,updated_at,result_json,error,process_id,process_group_id,output_next,"
            "output_dropped_before,worker_id,lease_until,attempt,max_attempts,claim_token "
            ",metadata_json "
            "FROM durable_job WHERE job_id=?", (job_id,)
        ).fetchone()

    def start(self, identity: JobIdentity, *, parent_job_id: str | None = None,
              process_id: int | None = None, process_group_id: int | None = None,
              max_attempts: int = 3, metadata: Mapping[str, Any] | None = None) -> JobRecord:
        if not isinstance(identity, JobIdentity):
            raise TypeError("identity must be a JobIdentity")
        parent = parent_job_id if parent_job_id is not None else identity.parent_job_id
        if parent == identity.job_id:
            raise ValueError("a job cannot be its own parent")
        if process_id is not None and (isinstance(process_id, bool) or process_id <= 0):
            raise ValueError("process_id must be positive")
        if process_group_id is not None and (isinstance(process_group_id, bool) or process_group_id <= 0):
            raise ValueError("process_group_id must be positive")
        if (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                or not 1 <= max_attempts <= MAX_JOB_ATTEMPTS):
            raise ValueError(f"max_attempts must be between 1 and {MAX_JOB_ATTEMPTS}")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        if parent is not None and parent == identity.parent_job_id:
            pass
        elif parent is not None:
            identity = JobIdentity(identity.job_id, identity.kind, identity.operation_id,
                                   identity.idempotency_key, parent, identity.parent_session_id)
        now = self._clock()
        with self._lock, self._connect() as connection:
            if parent is not None and connection.execute(
                "SELECT 1 FROM durable_job WHERE job_id=?", (parent,)
            ).fetchone() is None:
                raise KeyError(f"parent job {parent!r} not found")
            try:
                connection.execute(
                    "INSERT INTO durable_job(job_id,kind,operation_id,idempotency_key,parent_job_id,parent_session_id,"
                    "status,revision,created_at,updated_at,result_json,error,process_id,process_group_id,max_attempts,metadata_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (identity.job_id, identity.kind, identity.operation_id, identity.idempotency_key,
                     identity.parent_job_id, identity.parent_session_id, JobStatus.PENDING.value, 0,
                     now, now, None, "", process_id, process_group_id, max_attempts,
                     _json(dict(metadata or {}))),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"job {identity.job_id!r} already exists") from exc
        return JobRecord(
            identity, JobStatus.PENDING, 0, now, now,
            attempt=0, max_attempts=max_attempts,
        )

    def _record_process_cleanup(self, job_id, proof):
        from ....application.jobs.durable_registry import _validate_cleanup_evidence

        encoded = _json(proof)
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = self._record(self._row(connection, job_id))
            if record is None:
                raise KeyError("job not found")
            _validate_cleanup_evidence(record, proof)
            prior = connection.execute(
                "SELECT evidence FROM durable_process_cleanup WHERE job_id=?", (job_id,)
            ).fetchone()
            if prior is not None:
                if prior[0] != encoded:
                    raise ValueError("immutable process cleanup evidence conflict")
                return
            connection.execute(
                "INSERT INTO durable_process_cleanup VALUES (?,?)", (job_id, encoded)
            )

    def process_cleanup_proof(self, job_id):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT evidence FROM durable_process_cleanup WHERE job_id=?", (job_id,)
            ).fetchone()
        return None if row is None else json.loads(row[0])

    def attach_process(
        self,
        job_id: str,
        *,
        process_id: int,
        process_group_id: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> JobRecord:
        """Atomically bind process identity to a reserved durable job."""
        if isinstance(process_id, bool) or process_id <= 0:
            raise ValueError("process_id must be positive")
        if process_group_id is not None and (
            isinstance(process_group_id, bool) or process_group_id <= 0
        ):
            raise ValueError("process_group_id must be positive")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None:
                raise KeyError(f"unknown job {job_id!r}")
            if current.is_terminal:
                raise ValueError("cannot attach a process to a terminal job")
            if row[12] is not None:
                raise ValueError("job already has an attached process")
            current_metadata = {} if row[21] is None else json.loads(row[21])
            current_metadata.update(dict(metadata or {}))
            now = self._clock()
            changed = connection.execute(
                "UPDATE durable_job SET process_id=?,process_group_id=?,metadata_json=?,"
                "revision=revision+1,updated_at=? WHERE job_id=? AND revision=? AND process_id IS NULL",
                (
                    process_id,
                    process_group_id,
                    _json(current_metadata),
                    now,
                    job_id,
                    current.revision,
                ),
            ).rowcount
            if changed != 1:
                raise ValueError("job process attachment conflicted")
            record = self._record(self._row(connection, job_id))
            assert record is not None
            return record

    def bind_cancel_request(
        self, job_id: str, *, idempotency_key: str, request_digest: str,
    ) -> None:
        """Durably bind one journaled cancellation request to this job.

        The binding is written in its own ``BEGIN IMMEDIATE`` transaction and
        leaves the record revision unchanged, so revision-bound cleanup
        evidence stays valid.  It records the revision and status read in that
        same transaction, so a verifier can require that the binding preceded
        the terminal transition.  Rebinding a key to another digest is refused.
        """
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            record = self._record(row)
            assert record is not None
            updated = _bind_cancel_request_metadata(
                {} if row[21] is None else json.loads(row[21]),
                idempotency_key, request_digest, record,
            )
            if updated is None:
                return
            changed = connection.execute(
                "UPDATE durable_job SET metadata_json=? WHERE job_id=?",
                (_json(updated), job_id),
            ).rowcount
            if changed != 1:
                raise ValueError("cancel request binding conflicted")

    def create(self, identity: JobIdentity, *, metadata: dict[str, Any] | None = None) -> JobRecord:
        """Satisfy the persistence-neutral JobRegistry creation port."""
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dict when provided")
        max_attempts = 3 if metadata is None else metadata.get("max_attempts", 3)
        return self.start(identity, max_attempts=max_attempts)

    def poll(self, job_id: str) -> JobRecord:
        with self._connect() as connection:
            record = self._record(self._row(connection, job_id))
        if record is None:
            raise KeyError(f"unknown job {job_id!r}")
        return record

    def get(self, job_id: str) -> JobRecord | None:
        with self._connect() as connection:
            return self._record(self._row(connection, job_id))

    def list(self, *, parent_job_id: str | None = None, include_terminal: bool = True,
             limit: int = 100) -> tuple[JobRecord, ...]:
        """Return a bounded durable listing, optionally scoped to one parent."""
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        clauses, args = [], []
        if parent_job_id is not None:
            clauses.append("parent_job_id=?")
            args.append(parent_job_id)
        if not include_terminal:
            clauses.append("status NOT IN (?,?,?)")
            args.extend(status.value for status in TERMINAL_JOB_STATUSES)
        if not clauses:
            clauses.append("1=1")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT job_id,kind,operation_id,idempotency_key,parent_job_id,parent_session_id,status,"
                "revision,created_at,updated_at,result_json,error,process_id,process_group_id,output_next,"
                "output_dropped_before,worker_id,lease_until,attempt,max_attempts,claim_token "
                "FROM durable_job WHERE " + " AND ".join(clauses) +
                " ORDER BY rowid LIMIT ?", (*args, limit)
            ).fetchall()
        return tuple(self._record(row) for row in rows if row is not None)  # type: ignore[misc]

    def iter_kind(
        self,
        kind_prefix: str,
        *,
        include_terminal: bool = True,
        page_size: int = 256,
    ):
        """Page deterministically through every record matching a kind prefix."""
        if not isinstance(kind_prefix, str):
            raise TypeError("kind_prefix must be text")
        if isinstance(page_size, bool) or not 1 <= page_size <= 4096:
            raise ValueError("page_size must be within 1..4096")
        after_rowid = 0
        while True:
            clauses = ["rowid>?", "kind LIKE ? ESCAPE '\\'"]
            escaped = kind_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args: list[Any] = [after_rowid, escaped + "%"]
            if not include_terminal:
                clauses.append("status NOT IN (?,?,?)")
                args.extend(status.value for status in TERMINAL_JOB_STATUSES)
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT rowid,job_id,kind,operation_id,idempotency_key,parent_job_id,parent_session_id,status,"
                    "revision,created_at,updated_at,result_json,error,process_id,process_group_id,output_next,"
                    "output_dropped_before,worker_id,lease_until,attempt,max_attempts,claim_token "
                    "FROM durable_job WHERE " + " AND ".join(clauses) +
                    " ORDER BY rowid LIMIT ?",
                    (*args, page_size),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                after_rowid = int(row[0])
                record = self._record(row[1:])
                if record is not None:
                    yield record
            if len(rows) < page_size:
                return

    def all(self, *, limit: int = 1000) -> tuple[JobRecord, ...]:
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT job_id,kind,operation_id,idempotency_key,parent_job_id,parent_session_id,status,"
                "revision,created_at,updated_at,result_json,error,process_id,process_group_id,output_next,"
                "output_dropped_before,worker_id,lease_until,attempt,max_attempts,claim_token "
                "FROM durable_job ORDER BY rowid LIMIT ?", (limit,)
            ).fetchall()
        return tuple(self._record(row) for row in rows if row is not None)  # type: ignore[misc]

    def view(self, job_id: str) -> DurableJobView:
        with self._connect() as connection:
            row = self._row(connection, job_id)
            record = self._record(row)
            if record is None:
                raise KeyError(f"unknown job {job_id!r}")
            children = tuple(item[0] for item in connection.execute(
                "SELECT job_id FROM durable_job WHERE parent_job_id=? ORDER BY rowid", (job_id,)
            ).fetchall())
        metadata = {} if row[21] is None else json.loads(row[21])
        return DurableJobView(record, record.identity.parent_job_id, children,
                              row[12], row[13], metadata)

    def append_output(self, job_id: str, stream: OutputStream, data: str,
                      *, spill: SpillReference | None = None) -> None:
        self.append_outputs(job_id, (OutputAppend(stream, data, spill),))

    def append_outputs(self, job_id: str, entries: Iterable[OutputAppend]) -> None:
        """Publish several output lines in one transaction, in order.

        Every entry is validated before anything is written.  Each entry
        keeps its own sequence number, exactly as consecutive
        ``append_output`` calls would assign them, and retention is applied
        once to the combined tail.  Retention only ever drops a prefix of the
        combined rows, so the retained tail, ``output_next`` and
        ``output_dropped_before`` equal those of the line-at-a-time path;
        entries that would be dropped within the same batch are not written.
        """
        batch = validated_output_batch(entries)
        encoded = [len(entry.data.encode("utf-8")) for entry in batch]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            if not batch:
                return
            sequence = int(row[14])
            retained = [
                (int(item[0]), int(item[1]))
                for item in connection.execute(
                    "SELECT sequence,length(CAST(data AS BLOB)) FROM durable_job_output "
                    "WHERE job_id=? ORDER BY sequence",
                    (job_id,),
                ).fetchall()
            ]
            combined = retained + [
                (sequence + offset, size) for offset, size in enumerate(encoded)
            ]
            total = sum(size for _, size in combined)
            start = 0
            while start < len(combined) and (
                len(combined) - start > self._max_events or total > self._max_bytes
            ):
                total -= combined[start][1]
                start += 1
            dropped_through = combined[start - 1][0] if start else None
            connection.executemany(
                "INSERT INTO durable_job_output(job_id,sequence,stream,data,spill_json) VALUES (?,?,?,?,?)",
                [
                    (job_id, sequence + offset, entry.stream.value, entry.data,
                     None if entry.spill is None else _json({
                         "digest": entry.spill.digest, "preview": entry.spill.preview,
                         "size": entry.spill.size, "mime_type": entry.spill.mime_type,
                         "owner_id": entry.spill.owner_id,
                     }))
                    for offset, entry in enumerate(batch)
                    if dropped_through is None or sequence + offset > dropped_through
                ],
            )
            connection.execute(
                "UPDATE durable_job SET output_next=? WHERE job_id=?",
                (sequence + len(batch), job_id),
            )
            if dropped_through is not None:
                connection.execute(
                    "DELETE FROM durable_job_output WHERE job_id=? AND sequence<=?",
                    (job_id, dropped_through),
                )
                connection.execute(
                    "UPDATE durable_job SET output_dropped_before=? WHERE job_id=?",
                    (dropped_through, job_id),
                )

    def stream(self, job_id: str, *, after: OutputWatermark | None = None,
               max_events: int = 64, max_bytes: int = 16 * 1024) -> OutputPage:
        if isinstance(max_events, bool) or max_events < 1 or isinstance(max_bytes, bool) or max_bytes < 1:
            raise ValueError("output read bounds must be positive")
        cursor = after or OutputWatermark(0)
        with self._connect() as connection:
            row = self._row(connection, job_id)
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            events = connection.execute(
                "SELECT sequence,stream,data,spill_json FROM durable_job_output WHERE job_id=? AND sequence>? ORDER BY sequence",
                (job_id, cursor.sequence),
            ).fetchall()
            selected = []
            used = 0
            for sequence, stream, data, spill_raw in events:
                size = len(data.encode("utf-8"))
                if selected and (len(selected) >= max_events or used + size > max_bytes):
                    break
                spill = None
                if spill_raw is not None:
                    value = json.loads(spill_raw)
                    spill = SpillReference(value["digest"], value["preview"], value["size"], value["mime_type"], value["owner_id"])
                selected.append((sequence, OutputStream(stream), data, spill))
                used += size
                if len(selected) >= max_events or used >= max_bytes:
                    break
            last = OutputWatermark(selected[-1][0] if selected else cursor.sequence)
            has_more = any(item[0] > last.sequence for item in events)
            truncated = cursor.sequence < row[15]
        from sonder_runtime.application.execution.world_control import OutputEvent
        return OutputPage(tuple(OutputEvent(OutputWatermark(seq), stream, data, spill)
                                for seq, stream, data, spill in selected), last, has_more, truncated)

    def transition(
        self, job_id: str, status: JobStatus, *, result: Any = None, error: str = "",
        expected_revision: int | None = None, expected_status: JobStatus | None = None,
    ) -> JobRecord:
        if not isinstance(status, JobStatus):
            raise TypeError("status must be a JobStatus")
        with self._lock, self._connect() as connection:
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None:
                raise KeyError(f"unknown job {job_id!r}")
            if (
                (expected_revision is not None and current.revision != expected_revision)
                or (expected_status is not None and current.status is not expected_status)
            ):
                return current
            if current.is_terminal:
                return current
            if status is JobStatus.SUCCEEDED and error:
                raise ValueError("successful jobs cannot carry an error")
            now = self._clock()
            connection.execute(
                "UPDATE durable_job SET status=?,revision=?,updated_at=?,result_json=?,error=? "
                "WHERE job_id=? AND revision=? AND status=?",
                (status.value, current.revision + 1, now, None if result is None else _json(result), error,
                 job_id, current.revision, current.status.value),
            )
            return self._record(self._row(connection, job_id))  # type: ignore[return-value]

    @staticmethod
    def _lease_until(now: str, lease_seconds: int) -> str:
        value = datetime.fromisoformat(now.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return (value + timedelta(seconds=lease_seconds)).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _lease_active(value: str | None, now: str) -> bool:
        if not value:
            return False
        current = datetime.fromisoformat(now.replace("Z", "+00:00"))
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry > current

    def claim(self, job_id: str, worker_id: str, *, lease_seconds: int = 300) -> JobClaim | None:
        """Durably claim a non-terminal job for one worker."""
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if isinstance(lease_seconds, bool) or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None:
                return None
            now = self._clock()
            if current.is_terminal or current.attempt >= current.max_attempts:
                return None
            if current.status is JobStatus.CANCELLATION_REQUESTED:
                return None
            if row[16] and self._lease_active(row[17], now):
                return None
            until = self._lease_until(now, lease_seconds)
            claim_token = uuid4().hex
            attempt = current.attempt + 1
            changed = connection.execute(
                "UPDATE durable_job SET status=?,revision=?,updated_at=?,worker_id=?,lease_until=?,"
                "attempt=?,claim_token=? "
                "WHERE job_id=? AND revision=?",
                (JobStatus.CLAIMED.value, current.revision + 1, now, worker_id, until,
                 attempt, claim_token,
                 job_id, current.revision),
            ).rowcount
            return JobClaim(
                job_id, worker_id, until, current.revision + 1,
                claim_token, attempt,
            ) if changed == 1 else None

    def heartbeat(self, job_id: str, worker_id: str, *, lease_seconds: int = 300,
                  claim_token: str | None = None) -> bool:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if isinstance(lease_seconds, bool) or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        if claim_token is not None and (not isinstance(claim_token, str) or not claim_token.strip()):
            raise ValueError("claim_token must be non-empty when provided")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None or current.is_terminal:
                return False
            if current.status is JobStatus.CANCELLATION_REQUESTED:
                return False
            now = self._clock()
            if row[16] != worker_id or not self._lease_active(row[17], now):
                return False
            if claim_token is not None and row[20] != claim_token:
                return False
            until = self._lease_until(now, lease_seconds)
            changed = connection.execute(
                "UPDATE durable_job SET status=?,revision=?,updated_at=?,lease_until=? "
                "WHERE job_id=? AND revision=? AND worker_id=?",
                (JobStatus.RUNNING.value, current.revision + 1, now, until,
                 job_id, current.revision, worker_id),
            ).rowcount
            return changed == 1

    def finish(self, job_id: str, worker_id: str, status: JobStatus, *, result: Any = None,
               error: str = "", claim_token: str | None = None) -> JobRecord | None:
        if not isinstance(status, JobStatus):
            raise TypeError("status must be a JobStatus")
        if status not in TERMINAL_JOB_STATUSES:
            raise ValueError("finish status must be terminal")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if claim_token is not None and (not isinstance(claim_token, str) or not claim_token.strip()):
            raise ValueError("claim_token must be non-empty when provided")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None or current.is_terminal:
                return current
            now = self._clock()
            if row[16] != worker_id or not self._lease_active(row[17], now):
                return None
            if claim_token is not None and row[20] != claim_token:
                return None
            if status is JobStatus.SUCCEEDED and error:
                raise ValueError("successful jobs cannot carry an error")
            changed = connection.execute(
                "UPDATE durable_job SET status=?,revision=?,updated_at=?,result_json=?,error=?,"
                "worker_id=NULL,lease_until=NULL,claim_token=NULL "
                "WHERE job_id=? AND revision=? AND worker_id=?",
                (status.value, current.revision + 1, now,
                 None if result is None else _json(result), error,
                 job_id, current.revision, worker_id),
            ).rowcount
            return self._record(self._row(connection, job_id)) if changed == 1 else None

    @staticmethod
    def _receipt(row: tuple[Any, ...] | None) -> JobCompletionReceipt | None:
        if row is None:
            return None
        job_id, attempt, receipt_key, status, digest, committed_at, revision = row
        return JobCompletionReceipt(
            str(job_id), int(attempt), str(receipt_key), JobStatus(str(status)),
            str(digest), str(committed_at), int(revision),
        )

    @staticmethod
    def _completion_digest(status: JobStatus, result: Any, error: str) -> str:
        payload = _json({"status": status.value, "result": result, "error": error})
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def completion_receipt(
        self, job_id: str, *, attempt: int | None = None,
    ) -> JobCompletionReceipt | None:
        if attempt is not None and (isinstance(attempt, bool) or attempt < 1):
            raise ValueError("attempt must be positive when provided")
        with self._connect() as connection:
            if attempt is None:
                row = connection.execute(
                    "SELECT job_id,attempt,receipt_key,status,payload_digest,committed_at,revision "
                    "FROM durable_job_receipt WHERE job_id=? ORDER BY attempt DESC LIMIT 1",
                    (job_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT job_id,attempt,receipt_key,status,payload_digest,committed_at,revision "
                    "FROM durable_job_receipt WHERE job_id=? AND attempt=?",
                    (job_id, attempt),
                ).fetchone()
        return self._receipt(row)

    def finish_once(
        self,
        job_id: str,
        worker_id: str,
        status: JobStatus,
        *,
        receipt_key: str,
        result: Any = None,
        error: str = "",
        claim_token: str | None = None,
    ) -> JobCompletionReceipt | None:
        """Atomically commit one terminal result and its per-attempt receipt.

        Replaying the same receipt key and payload returns the stored receipt.
        A conflicting key or payload is rejected without changing job state.
        """
        if status not in TERMINAL_JOB_STATUSES:
            raise ValueError("finish status must be terminal")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if not isinstance(receipt_key, str) or not receipt_key.strip():
            raise ValueError("receipt_key must be non-empty")
        if claim_token is not None and (not isinstance(claim_token, str) or not claim_token.strip()):
            raise ValueError("claim_token must be non-empty when provided")
        if status is JobStatus.SUCCEEDED and error:
            raise ValueError("successful jobs cannot carry an error")
        digest = self._completion_digest(status, result, error)
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None:
                return None
            replay_row = connection.execute(
                "SELECT job_id,attempt,receipt_key,status,payload_digest,committed_at,revision "
                "FROM durable_job_receipt WHERE receipt_key=?",
                (receipt_key,),
            ).fetchone()
            replay = self._receipt(replay_row)
            if replay is not None:
                if (replay.job_id, replay.status, replay.payload_digest) != (
                    job_id, status, digest,
                ):
                    raise ValueError("completion receipt key is already committed")
                return replay
            existing_row = connection.execute(
                "SELECT job_id,attempt,receipt_key,status,payload_digest,committed_at,revision "
                "FROM durable_job_receipt WHERE job_id=? AND attempt=?",
                (job_id, current.attempt),
            ).fetchone()
            existing = self._receipt(existing_row)
            if existing is not None:
                if (existing.receipt_key, existing.status, existing.payload_digest) != (
                    receipt_key, status, digest,
                ):
                    raise ValueError("completion receipt conflicts with committed attempt")
                return existing
            if current.is_terminal:
                raise ValueError("terminal job has no matching completion receipt")
            now = self._clock()
            if row[16] != worker_id or not self._lease_active(row[17], now):
                return None
            if claim_token is not None and row[20] != claim_token:
                return None
            revision = current.revision + 1
            changed = connection.execute(
                "UPDATE durable_job SET status=?,revision=?,updated_at=?,result_json=?,error=?,"
                "worker_id=NULL,lease_until=NULL,claim_token=NULL "
                "WHERE job_id=? AND revision=? AND worker_id=?",
                (status.value, revision, now, None if result is None else _json(result),
                 error, job_id, current.revision, worker_id),
            ).rowcount
            if changed != 1:
                return None
            try:
                connection.execute(
                    "INSERT INTO durable_job_receipt(job_id,attempt,receipt_key,status,"
                    "payload_digest,committed_at,revision) VALUES (?,?,?,?,?,?,?)",
                    (job_id, current.attempt, receipt_key, status.value, digest, now, revision),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("completion receipt key is already committed") from exc
            return JobCompletionReceipt(
                job_id, current.attempt, receipt_key, status, digest, now, revision,
            )

    def retry(self, job_id: str, *, expected_revision: int | None = None) -> JobRecord | None:
        """Explicitly requeue a failed/interrupted job within its persisted budget."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            current = self._record(row)
            if current is None:
                return None
            if expected_revision is not None and current.revision != expected_revision:
                return None
            if current.status not in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
                raise ValueError("only failed or interrupted jobs can be retried")
            if current.attempt >= current.max_attempts:
                raise ValueError("job retry budget is exhausted")
            now = self._clock()
            changed = connection.execute(
                "UPDATE durable_job SET status=?,revision=revision+1,updated_at=?,"
                "result_json=NULL,error='',worker_id=NULL,lease_until=NULL,claim_token=NULL "
                "WHERE job_id=? AND revision=?",
                (JobStatus.PENDING.value, now, job_id, current.revision),
            ).rowcount
            return self._record(self._row(connection, job_id)) if changed == 1 else None

    def cancel(
        self,
        job_id: str,
        *,
        reason: str = "cancelled",
        max_descendants: int = 256,
    ) -> tuple[JobRecord, ...]:
        if not reason.strip():
            raise ValueError("cancellation reason is required")
        if isinstance(max_descendants, bool) or max_descendants < 0:
            raise ValueError("max_descendants must be a non-negative integer")
        queue = [job_id]
        ids: list[str] = []
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            while queue:
                current = queue.pop(0)
                if current in ids:
                    continue
                if self._row(connection, current) is None:
                    raise KeyError(f"unknown job {current!r}")
                ids.append(current)
                if len(ids) - 1 > max_descendants:
                    raise ValueError("job cancellation exceeds max_descendants")
                queue.extend(item[0] for item in connection.execute(
                    "SELECT job_id FROM durable_job WHERE parent_job_id=? ORDER BY rowid", (current,)
                ).fetchall())
            now = self._clock()
            for current in ids:
                connection.execute(
                    "UPDATE durable_job SET status=?,revision=revision+1,updated_at=?,error=?,"
                    "worker_id=NULL,lease_until=NULL,claim_token=NULL "
                    "WHERE job_id=? AND status NOT IN (?,?,?)",
                    (JobStatus.CANCELLED.value, now, reason, current,
                     JobStatus.SUCCEEDED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value),
                )
            records = tuple(self._record(self._row(connection, item)) for item in ids)
            return tuple(record for record in records if record is not None)

    def request_cancellation(
        self,
        job_id: str,
        *,
        reason: str = "cancelled",
        max_descendants: int = 256,
    ) -> tuple[JobRecord, ...]:
        """Persist cancellation intent without claiming process quiescence."""
        if not reason.strip():
            raise ValueError("cancellation reason is required")
        if isinstance(max_descendants, bool) or max_descendants < 0:
            raise ValueError("max_descendants must be a non-negative integer")
        queue = [job_id]
        ids: list[str] = []
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            while queue:
                current = queue.pop(0)
                if current in ids:
                    continue
                if self._row(connection, current) is None:
                    raise KeyError(f"unknown job {current!r}")
                ids.append(current)
                if len(ids) - 1 > max_descendants:
                    raise ValueError("job cancellation exceeds max_descendants")
                queue.extend(item[0] for item in connection.execute(
                    "SELECT job_id FROM durable_job WHERE parent_job_id=? ORDER BY rowid",
                    (current,),
                ).fetchall())
            now = self._clock()
            for current in ids:
                connection.execute(
                    "UPDATE durable_job SET status=?,revision=revision+1,updated_at=?,error=? "
                    "WHERE job_id=? AND status NOT IN (?,?,?,?)",
                    (
                        JobStatus.CANCELLATION_REQUESTED.value,
                        now,
                        reason,
                        current,
                        JobStatus.SUCCEEDED.value,
                        JobStatus.FAILED.value,
                        JobStatus.CANCELLED.value,
                        JobStatus.CANCELLATION_REQUESTED.value,
                    ),
                )
            records = tuple(self._record(self._row(connection, item)) for item in ids)
            return tuple(record for record in records if record is not None)

    def collect(self, job_id: str) -> JobRecord:
        record = self.poll(job_id)
        if not record.is_terminal:
            raise ValueError("job is not terminal")
        return record

    def reconcile_stale(
        self, *, now: str | None = None, max_records: int = 100,
    ) -> JobReconciliationReport:
        """Reconcile one bounded page of expired leases with stable diagnostics."""
        if isinstance(max_records, bool) or max_records < 1:
            raise ValueError("max_records must be positive")
        current_time = self._clock() if now is None else now
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT job_id,revision FROM durable_job WHERE status IN (?,?) "
                "AND lease_until IS NOT NULL AND lease_until<=? "
                "ORDER BY lease_until,job_id LIMIT ?",
                (JobStatus.CLAIMED.value, JobStatus.RUNNING.value,
                 current_time, max_records + 1),
            ).fetchall()
            selected = rows[:max_records]
            interrupted: list[str] = []
            for job_id, revision in selected:
                changed = connection.execute(
                    "UPDATE durable_job SET status=?,revision=revision+1,updated_at=?,"
                    "worker_id=NULL,lease_until=NULL,claim_token=NULL "
                    "WHERE job_id=? AND revision=? AND status IN (?,?) AND lease_until<=?",
                    (JobStatus.INTERRUPTED.value, current_time, job_id, revision,
                     JobStatus.CLAIMED.value, JobStatus.RUNNING.value, current_time),
                ).rowcount
                if changed == 1:
                    interrupted.append(str(job_id))
        return JobReconciliationReport(
            len(selected), tuple(interrupted), truncated=len(rows) > max_records,
        )

    def reconcile(self, *, now: str | None = None, max_records: int = 100) -> int:
        """Compatibility projection of bounded stale-lease reconciliation."""
        return self.reconcile_stale(now=now, max_records=max_records).interrupted

    def _unexpired_lease_ids(self, now: str) -> frozenset[str]:
        """Active jobs whose worker lease is still valid: their owner is live."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT job_id FROM durable_job WHERE status IN (?,?) "
                "AND lease_until IS NOT NULL AND lease_until>?",
                (JobStatus.CLAIMED.value, JobStatus.RUNNING.value, now),
            ).fetchall()
        return frozenset(str(row[0]) for row in rows)

    def _update_metadata(self, job_id: str, mutate: Callable[[dict[str, Any]], Any]) -> Any:
        """Merge into one record's metadata without bumping its revision.

        Revision-bound cleanup evidence and compare-and-set callers stay valid.
        Returns whatever *mutate* returns.
        """
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            metadata = {} if row[21] is None else json.loads(row[21])
            if not isinstance(metadata, dict):
                metadata = {}
            result = mutate(metadata)
            connection.execute(
                "UPDATE durable_job SET metadata_json=? WHERE job_id=?",
                (_json(metadata), job_id),
            )
        return result

    def _record_recovery_metadata(self, job_id: str, updates: Mapping[str, Any]) -> None:
        """Record recovery evidence in metadata; the record revision is unchanged."""
        self._update_metadata(job_id, lambda metadata: metadata.update(updates))

    def record_cleanup_attempt(self, job_id: str, *, process_identity: str) -> None:
        """Remember that recovery already issued cleanup for this process identity.

        Blanket-mode marker.  Metadata only: the record revision is unchanged,
        so revision-bound cleanup evidence stays valid.
        """
        if not process_identity.strip():
            raise ValueError("process_identity is required")
        self._record_recovery_metadata(job_id, {"recovery_cleanup_identity": process_identity})

    def _bump_cleanup_attempts(self, job_id: str, *, signalled: bool) -> int:
        """Atomically count one more recovery cleanup try for this record.

        Every try counts toward ``_MAX_CLEANUP_ATTEMPTS``, so a record whose
        cleanup is never requested still stops being retried.  Whether a
        signal was ever requested is kept separately, so outcome text never
        claims a cleanup that did not happen.
        """
        def bump(metadata: dict[str, Any]) -> int:
            attempts = _cleanup_attempts(metadata) + 1
            metadata["recovery_cleanup_attempts"] = attempts
            if signalled:
                metadata["recovery_cleanup_signalled"] = True
            return attempts

        return int(self._update_metadata(job_id, bump))

    @staticmethod
    def _recorded_owner(
        job_id: str, leased: frozenset[str], owner_instance_id: str, owner_alive: bool,
    ) -> tuple[str, bool]:
        """Blanket mode: the caller asserts owner state for every unleased record."""
        if job_id in leased:
            return "lease-holder", True
        return owner_instance_id, owner_alive

    def reconcile_recovery(self, *, owner_instance_id: str = "", owner_alive: bool | None = None,
                           max_records: int = 100, max_process_descendants: int = 64,
                           now: str | None = None,
                           process_probe: _ProcessProbe = probe_process,
                           deadline: float | None = None,
                           max_scan_records: int = 20000,
                           ) -> DrainPlan:
        """Build the bounded process-tree recovery plan for startup.

        Proof mode (``owner_alive=None``, the production path): each record's
        durable launch facts decide, never its status.  Only a record whose
        recorded owner is provably dead is settled; the scan runs newest first
        and stops at ``deadline`` (a ``time.monotonic()`` value) or after
        ``max_scan_records``.  ``max_records`` caps only ``plan.results``.
        Cleanup of live orphans needs a supervisor (``reconcile_with_cleanup``).

        Blanket mode (an explicit ``owner_alive``): the caller asserts owner
        state for every record without a live lease; status-based, unchanged.
        """
        if owner_alive is None:
            return self._proof_scan(
                max_records=max_records, max_process_descendants=max_process_descendants,
                now=now, process_probe=process_probe, deadline=deadline,
                max_scan_records=max_scan_records,
            ).plan
        leased = self._unexpired_lease_ids(self._clock() if now is None else now)
        observations = []
        for record in self.list(include_terminal=False, limit=max_records + 1):
            view = self.view(record.identity.job_id)
            label, alive = self._recorded_owner(
                record.identity.job_id, leased, owner_instance_id, owner_alive,
            )
            observations.append(StartupObservation(
                RecordKind.JOB, record.identity.job_id, record.status.value,
                owner_instance_id=label, owner_alive=alive,
                checkpoint_available=record.status in {JobStatus.PAUSED, JobStatus.INTERRUPTED},
                retryable=record.status in {JobStatus.PENDING, JobStatus.PAUSED, JobStatus.INTERRUPTED},
                process_id=view.process_id, process_group_id=view.process_group_id,
                process_identity=recorded_process_identity(view.metadata),
            ))
        plan = build_drain_plan(observations, max_records=max_records,
                                max_process_descendants=max_process_descendants)
        for item in plan.results:
            if item.action is DrainAction.MARK_INTERRUPTED:
                record = self.poll(item.observation.record_id)
                if (
                    not record.is_terminal
                    and record.status is not JobStatus.INTERRUPTED
                    and record.status is not JobStatus.CANCELLATION_REQUESTED
                ):
                    self.transition(record.identity.job_id, JobStatus.INTERRUPTED)
        return plan

    # -- proof mode ---------------------------------------------------------

    def _scan_unsettled(self) -> Iterator[_ScanRow]:
        """Yield every non-terminal record, newest first, one page per connection.

        Each page is fetched and its connection closed before rows are yielded,
        so settling a row never runs inside a scan transaction.
        """
        before: int | None = None
        terminal = tuple(status.value for status in TERMINAL_JOB_STATUSES)
        marks = ",".join("?" * len(terminal))
        while True:
            clause, args = ("", ()) if before is None else (" AND rowid<?", (before,))
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT rowid,job_id,status,revision,error,process_id,process_group_id,"
                    "metadata_json,lease_until FROM durable_job "
                    "WHERE status NOT IN (" + marks + ")" + clause + " ORDER BY rowid DESC LIMIT ?",
                    (*terminal, *args, _SCAN_PAGE),
                ).fetchall()
            for rowid, job_id, status, revision, error, pid, pgid, raw, lease in rows:
                before = int(rowid)
                try:
                    metadata = {} if raw is None else json.loads(raw)
                except ValueError:
                    metadata = {}
                try:
                    job_status = JobStatus(status)
                except ValueError:
                    logger.warning(
                        "job recovery: skipping %s with unrecognised status %r", job_id, status,
                    )
                    continue
                yield _ScanRow(
                    int(rowid), str(job_id), job_status, int(revision), str(error or ""),
                    None if pid is None else int(pid), None if pgid is None else int(pgid),
                    metadata if isinstance(metadata, dict) else {}, lease,
                )
            if len(rows) < _SCAN_PAGE:
                return

    def _row_leased(self, row: _ScanRow, now: str) -> bool:
        """An unexpired (or unreadable) worker lease: the owner counts as live."""
        if row.status not in (JobStatus.CLAIMED, JobStatus.RUNNING) or not row.lease_until:
            return False
        try:
            return self._lease_active(row.lease_until, now)
        except (TypeError, ValueError):
            return True  # an unreadable lease is never proof of death

    def _owner_state(
        self, row: _ScanRow, now: str, process_probe: _ProcessProbe, cache: dict[str, str],
    ) -> str:
        if self._row_leased(row, now):
            return PROCESS_ALIVE
        key = repr(tuple(row.metadata.get(name) for name in _OWNER_KEYS))
        state = cache.get(key)
        if state is None:
            state = recorded_owner_state(row.metadata, probe=process_probe)
            cache[key] = state
        return state

    @staticmethod
    def _child_state(row: _ScanRow, process_probe: _ProcessProbe) -> tuple[str, bool]:
        """Return ``(child state, pid reused)`` for a record whose owner is dead."""
        if row.process_id is None:
            return _CHILD_NEVER_RECORDED, False
        if row.metadata.get("process_exited_before_fingerprint") == "1":
            return _CHILD_GONE, False
        identity = _child_identity(row)
        if identity is not None:
            state, observed = process_probe(row.process_id, identity)
            if state == PROCESS_DEAD:
                return _CHILD_GONE, observed is not None
            return (_CHILD_ALIVE if state == PROCESS_ALIVE else _CHILD_UNKNOWN), False
        state, _observed = process_probe(row.process_id, None)
        return (_CHILD_GONE if state == PROCESS_DEAD else _CHILD_UNKNOWN), False

    @staticmethod
    def _tree_proof(row: _ScanRow, reused: bool) -> str | None:
        """Proof that the exited root's whole tree is gone; ``None`` when the
        POSIX process group must still be confirmed through the supervisor, which
        only probes it at startup: a group whose root is gone is never signalled."""
        containment = row.metadata.get("containment_identity")
        if isinstance(containment, str) and containment.startswith(_WINDOWS_JOB_PREFIX):
            # Kill-on-close job whose only handle the dead owner held.
            return _PROOF_JOB_OBJECT
        if (
            os.name == "posix" and row.process_group_id is not None
            and row.process_group_id == row.process_id
        ):
            # A pid is never reallocated while a process group with that id exists.
            return _PROOF_PID_REUSED if reused else None
        return _PROOF_ROOT_ONLY

    def _settle_dead_owner(
        self, row: _ScanRow, *, root: str, tree_proof: str | None, cleanup_issued: bool,
    ) -> tuple[JobStatus | None, str]:
        """Apply the owner-dead settlement table to one scanned record.

        Returns ``(status written, reason)``: the new status for a transition,
        ``row.status`` for a marker-only outcome, or ``None`` when the record
        changed under recovery (it is left for the next start).
        """
        full_proof = root == _CHILD_NEVER_RECORDED or tree_proof in _FULL_TREE_PROOFS
        if root == _CHILD_NEVER_RECORDED:
            text = RECOVERY_NEVER_RECORDED
        elif tree_proof in _FULL_TREE_PROOFS:
            text = RECOVERY_TREE_CLEANED if cleanup_issued else RECOVERY_TREE_GONE
        else:
            text = RECOVERY_ROOT_TERMINATED if cleanup_issued else RECOVERY_ROOT_ONLY
        target: JobStatus | None = None
        if row.status in _SETTLE_TO_INTERRUPTED:
            target = JobStatus.INTERRUPTED
        elif row.status is JobStatus.CANCELLATION_REQUESTED and full_proof:
            target = JobStatus.CANCELLED
        revision = row.revision
        written = row.status
        if target is not None:
            record = self.transition(
                row.job_id, target,
                error=(row.error or text) if target is JobStatus.CANCELLED else text,
                expected_revision=row.revision, expected_status=row.status,
            )
            if record.status is not target or record.revision != row.revision + 1:
                return None, "record changed during recovery; left for the next start"
            revision, written = record.revision, target
        self._record_recovery_metadata(row.job_id, {"recovery_outcome": {
            "owner": "dead", "root": root, "tree_proof": tree_proof,
            "cleanup_issued": cleanup_issued, "revision": revision,
        }})
        return written, text

    def _proof_scan(
        self, *, max_records: int, max_process_descendants: int, now: str | None,
        process_probe: _ProcessProbe, deadline: float | None, max_scan_records: int,
    ) -> _ProofScan:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records <= 0:
            raise ValueError("max_records must be positive")
        if (isinstance(max_process_descendants, bool) or not isinstance(max_process_descendants, int)
                or max_process_descendants <= 0):
            raise ValueError("max_process_descendants must be positive")
        if (isinstance(max_scan_records, bool) or not isinstance(max_scan_records, int)
                or max_scan_records <= 0):
            raise ValueError("max_scan_records must be positive")
        current_time = self._clock() if now is None else now
        owner_cache: dict[str, str] = {}
        actionable: list[ReconciliationResult] = []
        passive: list[ReconciliationResult] = []
        targets: list[_CleanupTarget] = []
        interrupted: list[str] = []
        scanned = 0
        stopped = False
        for row in self._scan_unsettled():
            if scanned >= max_scan_records or (deadline is not None and time.monotonic() >= deadline):
                stopped = True
                break
            scanned += 1
            marker = row.metadata.get("recovery_outcome")
            if isinstance(marker, dict) and type(marker.get("revision")) is int \
                    and marker["revision"] == row.revision:
                continue  # already settled or examined at this revision
            owner_pid = row.metadata.get("owner_pid")
            if isinstance(owner_pid, bool) or not isinstance(owner_pid, int):
                # No recorded owner (older builds, REPL/MCP jobs of a live
                # process): classified for the report, never acted on.
                leased = self._row_leased(row, current_time)
                passive.append(reconcile_observation(_observation(
                    row, "lease-holder" if leased else "unrecorded-owner", True if leased else None,
                )))
                continue
            label = f"pid:{owner_pid}"
            owner = self._owner_state(row, current_time, process_probe, owner_cache)
            if owner != PROCESS_DEAD:
                alive = owner == PROCESS_ALIVE
                passive.append(ReconciliationResult(
                    _observation(row, label, True if alive else None),
                    ReconciliationClass.HEALTHY, False, DrainAction.KEEP,
                    "recorded owner is alive" if alive else "recorded owner liveness is unproven; kept",
                ))
                continue
            child, reused = self._child_state(row, process_probe)
            observation = _observation(row, label, False)
            if child == _CHILD_UNKNOWN:
                passive.append(ReconciliationResult(
                    observation, ReconciliationClass.ORPHANED, False, DrainAction.KEEP,
                    "owner process exited; root process state is unproven; kept",
                ))
                continue
            attempts = _cleanup_attempts(row.metadata)
            if child == _CHILD_ALIVE:
                if attempts >= _MAX_CLEANUP_ATTEMPTS:
                    logger.warning(
                        "job recovery: %s still alive after %d cleanup attempts; leaving it",
                        row.job_id, attempts,
                    )
                    passive.append(ReconciliationResult(
                        observation, ReconciliationClass.ORPHANED, False, DrainAction.KEEP,
                        _EXHAUSTED_REASON,
                    ))
                    continue
                reason = "owner process exited; orphan process tree is still alive"
                targets.append(_CleanupTarget(row, _child_identity(row), False, attempts, reason))
                actionable.append(ReconciliationResult(
                    observation, ReconciliationClass.ORPHANED, True,
                    DrainAction.CLEANUP_PROCESS_TREE, reason,
                ))
                continue
            proof = None if child == _CHILD_NEVER_RECORDED else self._tree_proof(row, reused)
            if child == _CHILD_GONE and proof is None:
                reason = "owner process exited; confirming the exited root's process group"
                targets.append(_CleanupTarget(row, _child_identity(row), True, attempts, reason))
                actionable.append(ReconciliationResult(
                    observation, ReconciliationClass.ORPHANED, True,
                    DrainAction.CLEANUP_PROCESS_TREE, reason,
                ))
                continue
            written, reason = self._settle_dead_owner(
                row, root=child, tree_proof=proof, cleanup_issued=_cleanup_signalled(row.metadata),
            )
            if written is JobStatus.INTERRUPTED and row.status is not JobStatus.INTERRUPTED:
                interrupted.append(row.job_id)
            actionable.append(_settled_result(observation, row, written, reason))
        results = actionable + passive
        intents = []
        for target in targets:
            assert target.row.process_id is not None  # targets always have a recorded root
            intents.append(ProcessTreeCleanupIntent(
                target.row.job_id, target.row.process_id, target.row.process_group_id,
                max_process_descendants, target.reason,
                process_identity=_child_identity(target.row),
            ))
        plan = DrainPlan(
            False, False, tuple(results[:max_records]), tuple(intents),
            truncated=stopped or len(results) > max_records,
        )
        return _ProofScan(plan, tuple(targets), tuple(interrupted), scanned, max_process_descendants)

    @staticmethod
    def _await_root_exit(
        process_id: int, identity: str | None, deadline: float, process_probe: _ProcessProbe,
    ) -> bool:
        """Poll the root every 50 ms for up to ``min(2 s, time left)``."""
        window_end = time.monotonic() + min(_ROOT_EXIT_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
        while True:
            state, _observed = process_probe(process_id, identity)
            if state == PROCESS_DEAD:
                return True
            current = time.monotonic()
            if current >= window_end:
                return False
            time.sleep(min(_ROOT_EXIT_POLL_INTERVAL, window_end - current))

    def _proof_cleanup(
        self, supervisor: ProcessTreeCleanupContract, scan: _ProofScan, *, deadline: float,
        cleanup_budget_seconds: float, process_probe: _ProcessProbe,
    ) -> JobRecoveryReport:
        receipts: list[ProcessTreeCleanupReceipt] = []
        interrupted = list(scan.interrupted)
        deferred = 0

        def settle(target: _CleanupTarget, tree_proof: str, cleanup_issued: bool) -> None:
            written, _reason = self._settle_dead_owner(
                target.row, root=_CHILD_GONE, tree_proof=tree_proof, cleanup_issued=cleanup_issued,
            )
            if written is JobStatus.INTERRUPTED and target.row.status is not JobStatus.INTERRUPTED:
                interrupted.append(target.row.job_id)

        for target in sorted(scan.targets, key=lambda item: (item.attempts, -item.row.rowid)):
            if deadline - time.monotonic() < cleanup_budget_seconds:
                deferred += 1
                continue
            row = target.row
            assert row.process_id is not None
            # Startup never signals the group of a root that is already gone: the
            # window since the job ran is unbounded and the pid may be reused.
            request = ProcessTreeCleanupRequest(
                row.job_id, row.process_id, row.process_group_id, scan.max_descendants,
                target.reason, process_identity=target.identity, root_exited=target.root_exited,
                signal_survivors=not target.root_exited,
            )
            receipt = supervisor.cleanup(request)
            if not isinstance(receipt, ProcessTreeCleanupReceipt):
                raise TypeError("process supervisor returned an invalid receipt")
            if receipt.job_id != row.job_id:
                raise ValueError("process supervisor returned a receipt for the wrong job")
            receipts.append(receipt)
            if target.root_exited:
                if receipt.complete:
                    settle(target, _PROOF_PROCESS_GROUP, _cleanup_signalled(row.metadata))
                elif not receipt.requested:
                    # Group not proven absent and never signalled: the conservative
                    # "could not prove or clean" outcome, root gone only.
                    settle(target, _PROOF_ROOT_ONLY, _cleanup_signalled(row.metadata))
                continue
            self._bump_cleanup_attempts(row.job_id, signalled=receipt.requested)
            if receipt.complete:
                settle(target, _PROOF_PROCESS_GROUP, True)
                continue
            if not self._await_root_exit(row.process_id, target.identity, deadline, process_probe):
                continue  # still alive: the next start tries again
            proof = self._tree_proof(row, reused=False)
            if proof is not None:  # a POSIX group is confirmed by the next start
                settle(target, proof, receipt.requested)
        return JobRecoveryReport(
            scan.plan, tuple(receipts), tuple(interrupted),
            deferred_cleanups=deferred, scanned_records=scan.scanned,
        )

    def reconcile_with_cleanup(
        self, supervisor: ProcessTreeCleanupContract, *, max_seconds: float = 30.0,
        cleanup_budget_seconds: float = 6.0, max_scan_records: int = 20000,
        process_probe: _ProcessProbe = probe_process,
        **kwargs: Any,
    ) -> JobRecoveryReport:
        """Settle records whose recorded owner is provably dead; reap live orphans.

        Proof mode (no ``owner_alive``): ``max_seconds`` bounds the scan and
        the cleanups together.  No cleanup starts with less than
        ``cleanup_budget_seconds`` left (the supervisor's 5 s ``taskkill``
        timeout plus margin); those are counted as deferred.  Live orphans are
        cleaned fewest attempts first, newest first, at most three times each,
        and always bound to the recorded process identity.

        Blanket mode (an explicit ``owner_alive``) keeps the earlier
        status-based behaviour.
        """
        if isinstance(max_seconds, bool) or not max_seconds >= 0:
            raise ValueError("max_seconds must be non-negative")
        if isinstance(cleanup_budget_seconds, bool) or not cleanup_budget_seconds >= 0:
            raise ValueError("cleanup_budget_seconds must be non-negative")
        if kwargs.get("owner_alive") is not None:
            return self._blanket_cleanup(
                supervisor, max_seconds=max_seconds, process_probe=process_probe, **kwargs,
            )
        kwargs.pop("owner_alive", None)
        kwargs.pop("owner_instance_id", None)
        max_records = kwargs.pop("max_records", 100)
        max_process_descendants = kwargs.pop("max_process_descendants", 64)
        now = kwargs.pop("now", None)
        if kwargs:  # before any scan: a bad call must leave every record untouched
            raise TypeError(f"unexpected recovery arguments: {sorted(kwargs)}")
        deadline = time.monotonic() + max_seconds
        scan = self._proof_scan(
            max_records=max_records, max_process_descendants=max_process_descendants,
            now=now, process_probe=process_probe, deadline=deadline,
            max_scan_records=max_scan_records,
        )
        return self._proof_cleanup(
            supervisor, scan, deadline=deadline,
            cleanup_budget_seconds=float(cleanup_budget_seconds), process_probe=process_probe,
        )

    def _blanket_cleanup(
        self, supervisor: ProcessTreeCleanupContract, *, max_seconds: float,
        process_probe: _ProcessProbe, **kwargs: Any,
    ) -> JobRecoveryReport:
        """Blanket mode: the caller asserted owner state; status-based.

        A record with no recorded process identity is never signalled.  Cleanup
        is issued at most once per identity unless that exact process instance
        is still alive; the supervisor re-probes the identity before signalling.
        Intents left when ``max_seconds`` elapses stay for the next start.
        """
        plan = self.reconcile_recovery(process_probe=process_probe, **kwargs)
        deadline = time.monotonic() + max_seconds
        receipts: list[ProcessTreeCleanupReceipt] = []
        interrupted: list[str] = []
        uncontained: list[str] = []
        deferred = 0
        for intent in plan.cleanup_intents:
            if time.monotonic() >= deadline:
                deferred += 1
                continue
            # The identity comes from the durable record (same key main's
            # recovery reads).  It is never inferred: a missing identity is
            # handed to the supervisor, which refuses without signalling, and
            # the refusal below settles the record instead of retrying forever.
            identity = intent.process_identity
            root_exited = False
            if identity is not None and (self.view(intent.record_id).metadata or {}).get(
                    "recovery_cleanup_identity") == identity:
                state, _observed = process_probe(intent.process_id, identity)
                if state == PROCESS_DEAD:
                    # Cleanup was requested earlier but never proven complete
                    # (every taskkill receipt, a failed killpg).  The root is
                    # gone, so re-ask only for proof or a refusal that settles
                    # the job: never re-send a signal to a dead root's group.
                    root_exited = True
                elif state != PROCESS_ALIVE:
                    continue
            # Rebuilt from the durable record: the pid may have been recycled
            # since it was recorded.  No live handle is asserted, so the
            # supervisor requires the recorded identity and probes it.
            request = ProcessTreeCleanupRequest(
                intent.record_id, intent.process_id, intent.process_group_id,
                intent.max_descendants, intent.reason,
                process_identity=identity,
                root_exited=root_exited, signal_survivors=not root_exited,
            )
            receipt = supervisor.cleanup(request)
            if not isinstance(receipt, ProcessTreeCleanupReceipt):
                raise TypeError("process supervisor returned an invalid receipt")
            if receipt.job_id != intent.record_id:
                raise ValueError("process supervisor returned a receipt for the wrong job")
            receipts.append(receipt)
            if identity is not None and receipt.requested:
                self.record_cleanup_attempt(intent.record_id, process_identity=identity)
            if receipt.complete:
                record = self.poll(intent.record_id)
                if record.status is JobStatus.CANCELLATION_REQUESTED:
                    self.transition(intent.record_id, JobStatus.CANCELLED, error="orphan process tree cleaned")
                elif not record.is_terminal:
                    self.transition(intent.record_id, JobStatus.INTERRUPTED, error="orphan process tree cleaned")
                    interrupted.append(intent.record_id)
                continue
            disposition = receipt.disposition
            if disposition is CleanupDisposition.ROOT_GONE or (
                disposition is CleanupDisposition.UNCONTAINABLE
                and receipt.root_state is RootState.NOT_PROBED
            ):
                # No signal was sent and none can be: the root is proven gone
                # (probed dead, or the pid now belongs to another process), or
                # there is no recorded identity to probe.  Repeating the same
                # request on every restart cannot change that, so settle the
                # orphan as interrupted with an explicit not-contained error.
                record = self.poll(intent.record_id)
                if (
                    not record.is_terminal
                    and record.status is not JobStatus.INTERRUPTED
                    and record.status is not JobStatus.CANCELLATION_REQUESTED
                ):
                    detail = (receipt.detail or "process-tree cleanup refused")[:200]
                    settled = self.transition(
                        intent.record_id, JobStatus.INTERRUPTED,
                        error=f"orphan {PROCESS_TREE_NOT_CONTAINED}: {detail}",
                        expected_status=record.status,
                    )
                    if settled.status is JobStatus.INTERRUPTED:
                        uncontained.append(intent.record_id)
            elif disposition is CleanupDisposition.UNCONTAINABLE:
                # The probe confirmed the recorded root alive but its tree
                # cannot be contained (no process group, unsupported
                # platform).  It is not gone, so it is not settled: the job
                # stays active and unlisted and the next pass plans again.
                logger.warning(
                    "orphan process tree is alive but cannot be contained; "
                    "leaving the job active: job_id=%r refusal=%s",
                    intent.record_id,
                    receipt.refusal.value if receipt.refusal is not None else None,
                )
            # A RETRY disposition (PROBE_UNKNOWN, an unclassified unrequested
            # receipt, a signal without proof) leaves the job active so the
            # next pass plans cleanup again.
        return JobRecoveryReport(
            plan, tuple(receipts), tuple(interrupted),
            uncontained_job_ids=tuple(uncontained), deferred_cleanups=deferred,
        )


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Create or upgrade the durable-job schema on an existing connection."""
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(_DDL)
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(durable_job)")
    }
    if "worker_id" not in columns:
        connection.execute("ALTER TABLE durable_job ADD COLUMN worker_id TEXT")
    if "lease_until" not in columns:
        connection.execute("ALTER TABLE durable_job ADD COLUMN lease_until TEXT")
    if "attempt" not in columns:
        connection.execute(
            "ALTER TABLE durable_job ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0"
        )
    if "max_attempts" not in columns:
        connection.execute(
            "ALTER TABLE durable_job ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 3"
        )
    if "claim_token" not in columns:
        connection.execute("ALTER TABLE durable_job ADD COLUMN claim_token TEXT")
    if "metadata_json" not in columns:
        connection.execute("ALTER TABLE durable_job ADD COLUMN metadata_json TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS durable_job_stale_lease "
        "ON durable_job(status, lease_until)"
    )


def _strip_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _validate_jobs_db_path(
    db_path: Path,
    *,
    allowed_root: Path | None,
    reject_sidecars: bool,
) -> tuple[str, str]:
    import os
    import stat

    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    abs_db = db_path.absolute()
    base_root = (allowed_root or abs_db.parent).absolute()
    for item in (base_root, *base_root.parents, abs_db, *abs_db.parents):
        try:
            anc = os.lstat(str(item))
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(anc.st_mode) or bool(getattr(anc, "st_file_attributes", 0) & reparse):
            raise OSError("indirect path segment rejected")
    root_real = os.path.realpath(str(base_root))
    root_prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    db_real = os.path.realpath(str(abs_db))
    if not db_real.startswith(root_prefix):
        raise OSError("jobs database escapes allowed root")
    meta = os.lstat(db_real)
    if stat.S_ISLNK(meta.st_mode) or bool(getattr(meta, "st_file_attributes", 0) & reparse) or not stat.S_ISREG(meta.st_mode):
        raise OSError("jobs database must be a regular file")
    if reject_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sc_real = os.path.realpath(db_real + suffix)
            if not sc_real.startswith(root_prefix):
                raise OSError("jobs sidecar escapes allowed root")
            try:
                os.lstat(sc_real)
            except FileNotFoundError:
                continue
            raise FileExistsError(f"jobs snapshot has SQLite sidecar {suffix}")
    clean_db = _strip_extended_prefix(db_real)
    if "\\?\\" in clean_db:
        raise OSError("extended Windows path rejected")
    if not db_real.startswith(root_prefix):
        raise OSError("jobs database escapes allowed root")
    return clean_db, root_prefix


def read_unsettled_jobs_readonly(
    db_path: Path,
    limit: int = 50,
    *,
    allowed_root: Path | None = None,
    has_sidecar: bool = False,
) -> tuple[list[tuple[object, ...]], bool]:
    """Read unsettled ``durable_job`` rows strictly read-only (zero WAL/schema writes)."""
    clean_db, root_prefix = _validate_jobs_db_path(
        db_path,
        allowed_root=allowed_root,
        reject_sidecars=not has_sidecar,
    )
    if not clean_db.startswith(_strip_extended_prefix(root_prefix)):
        raise OSError("jobs database escapes allowed root")
    uri_flags = "?mode=ro" if has_sidecar else "?mode=ro&immutable=1"
    conn = owned_sqlite_connect(Path(clean_db).as_uri() + uri_flags, uri=True)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='durable_job'"
        ).fetchone()
        if found is None:
            return [], False
        rows = conn.execute(
            "SELECT job_id, status, revision, worker_id, lease_until,"
            " process_id, process_group_id, metadata_json"
            " FROM durable_job"
            " WHERE status NOT IN ('succeeded', 'failed', 'cancelled')"
            " ORDER BY updated_at DESC, job_id DESC"
            " LIMIT ?",
            (max(1, int(limit)) + 1,),
        ).fetchall()
    finally:
        conn.close()
    truncated = len(rows) > limit
    return rows[:limit], truncated


def read_job_by_id_readonly(
    db_path: Path,
    job_id: str,
    *,
    allowed_root: Path | None = None,
    has_sidecar: bool = False,
) -> tuple[object, ...] | None:
    """Read one ``durable_job`` row by exact ``job_id`` strictly read-only."""
    clean_db, root_prefix = _validate_jobs_db_path(
        db_path,
        allowed_root=allowed_root,
        reject_sidecars=not has_sidecar,
    )
    if not clean_db.startswith(_strip_extended_prefix(root_prefix)):
        raise OSError("jobs database escapes allowed root")
    uri_flags = "?mode=ro" if has_sidecar else "?mode=ro&immutable=1"
    conn = owned_sqlite_connect(Path(clean_db).as_uri() + uri_flags, uri=True)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='durable_job'"
        ).fetchone()
        if found is None:
            return None
        row = conn.execute(
            "SELECT job_id, status, revision, worker_id, lease_until,"
            " process_id, process_group_id, metadata_json"
            " FROM durable_job"
            " WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return tuple(row) if row is not None else None
    finally:
        conn.close()


def mark_job_interrupted_cas(
    db_path: Path,
    job_id: str,
    expected_status: str,
    expected_revision: int,
    *,
    allowed_root: Path | None = None,
) -> bool:
    """Compare-and-set transition one durable job to ``interrupted`` via ``?mode=rw``."""
    clean_db, root_prefix = _validate_jobs_db_path(
        db_path,
        allowed_root=allowed_root,
        reject_sidecars=False,
    )
    if not clean_db.startswith(_strip_extended_prefix(root_prefix)):
        raise OSError("jobs database escapes allowed root")
    conn = owned_sqlite_connect(Path(clean_db).as_uri() + "?mode=rw", uri=True)
    try:
        with conn:
            cursor = conn.execute(
                "UPDATE durable_job"
                " SET status = 'interrupted', revision = revision + 1, updated_at = ?"
                " WHERE job_id = ? AND status = ? AND revision = ?",
                (_now(), job_id, expected_status, expected_revision),
            )
        return cursor.rowcount == 1
    finally:
        conn.close()


__all__ = [
    "JobRecoveryReport",
    "SQLiteDurableJobRegistry",
    "initialize_schema",
    "mark_job_interrupted_cas",
    "read_job_by_id_readonly",
    "read_unsettled_jobs_readonly",
]
