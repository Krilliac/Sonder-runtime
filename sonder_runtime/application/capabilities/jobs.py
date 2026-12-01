"""WP3-SEAM-010 application services for jobs and resumable workflows.

Services enforce the application contract and delegate durability to ports.
They intentionally do not know about existing persistence stores.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...domain.common.errors import ConcurrencyConflict, InvalidInput, NotFound
from ..execution.world_control import OutputPage, OutputStream, OutputWatermark, SpillReference
from ..jobs.durable_registry import (
    CleanupDisposition,
    ProcessTreeCleanupContract,
    ProcessTreeCleanupReceipt,
    ProcessTreeCleanupRequest,
)
from ..ports.jobs import (
    JobClaim, JobCompletionReceipt, JobIdentity, JobReconciliationReport,
    JobRecord, JobRegistry, JobStatus, MAX_JOB_ATTEMPTS, PROCESS_TREE_NOT_CONTAINED,
    WorkflowCheckpoint, WorkflowDefinition, WorkflowRepository, WorkflowResume,
)
from ..jobs.session_lifecycle import JobRegistryLifecycleAdapter
from ..operations.startup_reconciliation import recorded_process_identity


# Longest cancellation reason kept in front of the not-contained marker.  The
# reason is clipped; the marker and the job list after it never are.
_MAX_NOT_CONTAINED_REASON = 200
_NOT_CONTAINED_SUFFIX = "; " + PROCESS_TREE_NOT_CONTAINED


def _not_contained_error(reason: str, entries: list[str]) -> str:
    """``<reason>; process tree not contained: <job>: <refusal>[; ...]``.

    Retries pass the stored error back as the reason, so any existing marker
    suffix is stripped first and the marker never repeats.
    """
    base = reason.split(_NOT_CONTAINED_SUFFIX, 1)[0].strip() or "cancelled"
    return (
        f"{base[:_MAX_NOT_CONTAINED_REASON]}{_NOT_CONTAINED_SUFFIX}: "
        + "; ".join(entries)
    )


@dataclass(frozen=True, slots=True)
class JobCancellationResult:
    """Cancellation plus the bounded process-cleanup proof, if requested.

    ``uncontained`` is final: the job was parked (still cancellation-
    requested) or settled (cancelled) with the not-contained marker in its
    error, and no retry of the same request can prove the tree gone.
    """

    records: tuple[JobRecord, ...]
    cleanup_receipts: tuple[ProcessTreeCleanupReceipt, ...] = ()
    cleanup_completed: bool = False
    detail: str = ""
    uncontained: bool = False


class JobRegistryService:
    """Validate requests and expose a single leased job lifecycle."""

    def __init__(
        self,
        port: JobRegistry,
        *,
        process_cleanup: ProcessTreeCleanupContract | None = None,
        lifecycle: JobRegistryLifecycleAdapter | None = None,
    ) -> None:
        self._port = port
        self._process_cleanup = process_cleanup
        self._lifecycle = lifecycle

    def create(self, identity: JobIdentity, *, metadata: dict[str, Any] | None = None) -> JobRecord:
        record = self._port.create(identity, metadata=metadata)
        if self._lifecycle is not None:
            self._lifecycle.record(record)
        return record

    def start(
        self,
        identity: JobIdentity,
        *,
        parent_job_id: str | None = None,
        process_id: int | None = None,
        process_group_id: int | None = None,
        max_attempts: int | None = None,
    ) -> JobRecord:
        """Start a durable job when the backing adapter exposes the richer seam."""
        starter = getattr(self._port, "start", None)
        if not callable(starter):
            return self.create(identity)
        kwargs = {
            "parent_job_id": parent_job_id,
            "process_id": process_id,
            "process_group_id": process_group_id,
        }
        if max_attempts is not None:
            if (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                    or not 1 <= max_attempts <= MAX_JOB_ATTEMPTS):
                raise InvalidInput(
                    f"max_attempts must be between 1 and {MAX_JOB_ATTEMPTS}"
                )
            kwargs["max_attempts"] = max_attempts
        record = starter(identity, **kwargs)
        if self._lifecycle is not None:
            self._lifecycle.record(record)
        return record

    def get(self, job_id: str) -> JobRecord:
        job = self._port.get(job_id)
        if job is None:
            raise NotFound(f"job {job_id!r} not found")
        return job

    def poll(self, job_id: str) -> JobRecord:
        """Poll using the durable vocabulary while preserving get semantics."""
        return self.get(job_id)

    def stream(
        self,
        job_id: str,
        *,
        after: OutputWatermark | None = None,
        max_events: int = 64,
        max_bytes: int = 16 * 1024,
    ) -> OutputPage:
        """Read one bounded durable output page."""
        reader = getattr(self._port, "stream", None)
        if not callable(reader):
            raise InvalidInput("job output streaming is not supported")
        return reader(job_id, after=after, max_events=max_events, max_bytes=max_bytes)

    def append_output(
        self,
        job_id: str,
        stream: OutputStream,
        data: str,
        *,
        spill: SpillReference | None = None,
    ) -> None:
        """Persist output and forward the newly appended event to session history."""
        writer = getattr(self._port, "append_output", None)
        if not callable(writer):
            raise InvalidInput("job output is not supported")
        before = self.stream(job_id)
        writer(job_id, stream, data, spill=spill)
        for event in self.stream(job_id, after=before.next_watermark).events:
            if self._lifecycle is not None:
                self._lifecycle.record_output(self.get(job_id), event)

    def list(self, *, include_terminal: bool = True, limit: int = 100) -> tuple[JobRecord, ...]:
        if limit < 1:
            raise InvalidInput("limit must be positive")
        return self._port.list(include_terminal=include_terminal, limit=limit)

    def cancel(
        self, job_id: str, reason: str = "cancelled", *,
        max_descendants: int | None = None,
    ) -> tuple[JobRecord, ...]:
        """Cancel through the durable adapter's optional capability."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise InvalidInput("job_id is required")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidInput("cancellation reason is required")
        cancel = getattr(self._port, "cancel", None)
        if not callable(cancel):
            raise InvalidInput("job cancellation is not supported")
        try:
            if max_descendants is None:
                records = cancel(job_id, reason=reason)
            else:
                if isinstance(max_descendants, bool) or max_descendants < 0:
                    raise InvalidInput("max_descendants must be a non-negative integer")
                records = cancel(
                    job_id, reason=reason, max_descendants=max_descendants,
                )
        except KeyError as exc:
            raise NotFound(f"job {job_id!r} not found") from exc
        records = tuple(records)
        if self._lifecycle is not None:
            self._lifecycle.record_many(records)
        return records

    def request_cancellation(
        self,
        job_id: str,
        reason: str = "cancelled",
        *,
        max_descendants: int = 256,
    ) -> tuple[JobRecord, ...]:
        """Persist cancellation intent without claiming process cleanup."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise InvalidInput("job_id is required")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidInput("cancellation reason is required")
        if isinstance(max_descendants, bool) or max_descendants < 0:
            raise InvalidInput("max_descendants must be a non-negative integer")
        request = getattr(self._port, "request_cancellation", None)
        if not callable(request):
            raise InvalidInput("durable cancellation intent is not supported")
        try:
            records = tuple(request(
                job_id,
                reason=reason,
                max_descendants=max_descendants,
            ))
        except KeyError as exc:
            raise NotFound(f"job {job_id!r} not found") from exc
        if self._lifecycle is not None:
            self._lifecycle.record_many(records)
        return records

    def cancel_with_cleanup(
        self,
        job_id: str,
        reason: str = "cancelled",
        *,
        process_cleanup: ProcessTreeCleanupContract | None = None,
        max_descendants: int = 64,
        live_handle_job_ids: Iterable[str] = (),
        exited_root_job_ids: Iterable[str] = (),
    ) -> JobCancellationResult:
        """Cancel descendants and request bounded cleanup for known processes.

        The existing ``cancel`` contract remains unchanged. Cleanup is an
        opt-in application capability: when no supervisor or process metadata
        is available, the result explicitly remains incomplete rather than
        claiming that an operating-system process tree was cleaned.

        The pid read from the registry may have been recorded before a
        restart and since reused.  Each request therefore carries the recorded
        process identity and asserts no live handle, so the supervisor probes
        that identity or refuses.  A caller names a job in
        ``live_handle_job_ids`` when it holds an unreaped in-process handle to
        that job's process, and in ``exited_root_job_ids`` when it has reaped
        that handle (the root is proven exited); both assert a live handle.

        Each receipt's ``disposition`` decides the outcome.  ``RETRY`` (and any
        incomplete receipt for a job in ``live_handle_job_ids``) leaves the job
        cancellation-requested for the caller to retry.  ``UNCONTAINABLE`` (the
        root may still be alive) parks it: it stays cancellation-requested with
        the not-contained marker in its error and ``uncontained=True``.
        ``ROOT_GONE`` settles it: it is cancelled with the marker,
        ``cleanup_completed=False`` and ``uncontained=True``.
        """
        if isinstance(max_descendants, bool) or max_descendants < 1:
            raise InvalidInput("max_descendants must be positive")
        if isinstance(live_handle_job_ids, (str, bytes)):
            raise InvalidInput("live_handle_job_ids must be a collection of job ids")
        if isinstance(exited_root_job_ids, (str, bytes)):
            raise InvalidInput("exited_root_job_ids must be a collection of job ids")
        live_handles = frozenset(live_handle_job_ids)
        exited_roots = frozenset(exited_root_job_ids)
        records = self.request_cancellation(
            job_id,
            reason,
            max_descendants=max_descendants,
        )
        supervisor = process_cleanup if process_cleanup is not None else self._process_cleanup
        if supervisor is None:
            return JobCancellationResult(records, detail="process cleanup contract is not configured")

        view = getattr(self._port, "view", None)
        if not callable(view):
            return JobCancellationResult(records, detail="job process metadata is not available")

        receipts: list[ProcessTreeCleanupReceipt] = []
        gone: list[str] = []
        parked: list[str] = []
        not_contained: list[str] = []
        for record in records:
            try:
                metadata = view(record.identity.job_id)
                process_id = getattr(metadata, "process_id", None)
                if process_id is None:
                    return JobCancellationResult(
                        records, tuple(receipts), False,
                        "job process metadata does not contain a process id",
                    )
                live = record.identity.job_id in live_handles
                exited = record.identity.job_id in exited_roots
                receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
                    record.identity.job_id,
                    process_id,
                    getattr(metadata, "process_group_id", None),
                    max_descendants,
                    reason,
                    # ``""`` (exited before it could be fingerprinted), a
                    # missing key and malformed values all read as None.
                    recorded_process_identity(getattr(metadata, "metadata", None)),
                    root_exited=exited,
                    live_handle=live or exited,
                ))
                if not isinstance(receipt, ProcessTreeCleanupReceipt):
                    return JobCancellationResult(
                        records, tuple(receipts), False,
                        "process cleanup returned an invalid receipt",
                    )
                if receipt.job_id != record.identity.job_id:
                    return JobCancellationResult(
                        records, tuple(receipts), False,
                        "process cleanup receipt identified the wrong job",
                    )
                receipts.append(receipt)
                disposition = receipt.disposition
                if disposition is CleanupDisposition.COMPLETE:
                    continue
                if live or disposition is CleanupDisposition.RETRY:
                    return JobCancellationResult(
                        records, tuple(receipts), False,
                        receipt.detail or "process-tree cleanup is incomplete",
                    )
                refusal = receipt.refusal.value if receipt.refusal is not None else "refused"
                not_contained.append(f"{record.identity.job_id}: {refusal}")
                if disposition is CleanupDisposition.ROOT_GONE:
                    gone.append(record.identity.job_id)
                else:
                    parked.append(record.identity.job_id)
            except Exception as exc:
                return JobCancellationResult(
                    records, tuple(receipts), False,
                    f"process-tree cleanup failed: {type(exc).__name__}",
                )
        if parked:
            text = _not_contained_error(reason, not_contained)
            detail = f"{PROCESS_TREE_NOT_CONTAINED} (no signal sent; parked): " + "; ".join(not_contained)
            transition = getattr(self._port, "transition", None)
            if not callable(transition):
                return JobCancellationResult(records, tuple(receipts), False, detail)
            parked_records: list[JobRecord] = []
            for record in records:
                if (
                    record.status is JobStatus.CANCELLATION_REQUESTED
                    and PROCESS_TREE_NOT_CONTAINED not in (record.error or "")
                ):
                    record = transition(
                        record.identity.job_id,
                        JobStatus.CANCELLATION_REQUESTED,
                        error=text,
                        expected_status=JobStatus.CANCELLATION_REQUESTED,
                    )
                    if self._lifecycle is not None:
                        self._lifecycle.record(record)
                parked_records.append(record)
            return JobCancellationResult(
                tuple(parked_records), tuple(receipts), False, detail, uncontained=True,
            )
        if gone:
            text = _not_contained_error(reason, not_contained)
            cancelled = self.cancel(job_id, text, max_descendants=max_descendants)
            return JobCancellationResult(
                cancelled, tuple(receipts), False,
                f"{PROCESS_TREE_NOT_CONTAINED} (no signal sent; root gone): "
                + "; ".join(not_contained),
                uncontained=True,
            )
        cancelled = self.cancel(
            job_id,
            reason,
            max_descendants=max_descendants,
        )
        return JobCancellationResult(cancelled, tuple(receipts), True)

    def claim(self, job_id: str, worker_id: str, *, lease_seconds: int = 300) -> JobClaim:
        if not worker_id.strip() or lease_seconds <= 0:
            raise InvalidInput("worker_id is required and lease_seconds must be positive")
        claim = self._port.claim(job_id, worker_id, lease_seconds=lease_seconds)
        if claim is None:
            raise ConcurrencyConflict(f"job {job_id!r} could not be claimed")
        return claim

    def heartbeat(
        self, job_id: str, worker_id: str, *, lease_seconds: int = 300,
        claim_token: str | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {"lease_seconds": lease_seconds}
        if claim_token is not None:
            kwargs["claim_token"] = claim_token
        if not self._port.heartbeat(job_id, worker_id, **kwargs):
            raise ConcurrencyConflict(f"job {job_id!r} heartbeat rejected")

    def finish(
        self, job_id: str, worker_id: str, status: JobStatus, *, result: Any = None,
        error: str = "", claim_token: str | None = None,
    ) -> JobRecord:
        if status not in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}:
            raise InvalidInput("finish requires a terminal job status")
        kwargs = {"result": result, "error": error}
        if claim_token is not None:
            kwargs["claim_token"] = claim_token
        job = self._port.finish(job_id, worker_id, status, **kwargs)
        if job is None:
            raise ConcurrencyConflict(f"job {job_id!r} finish rejected")
        if self._lifecycle is not None:
            self._lifecycle.record(job)
        return job

    def finish_once(
        self, job_id: str, worker_id: str, status: JobStatus, *, receipt_key: str,
        result: Any = None, error: str = "", claim_token: str | None = None,
    ) -> JobCompletionReceipt:
        """Commit and replay an adapter-backed exactly-once attempt receipt."""
        finisher = getattr(self._port, "finish_once", None)
        if not callable(finisher):
            raise InvalidInput("exactly-once completion receipts are not supported")
        receipt = finisher(
            job_id, worker_id, status, receipt_key=receipt_key,
            result=result, error=error, claim_token=claim_token,
        )
        if receipt is None:
            raise ConcurrencyConflict(f"job {job_id!r} receipt commit rejected")
        if self._lifecycle is not None:
            self._lifecycle.record(self.get(job_id))
        return receipt

    def retry(self, job_id: str, *, expected_revision: int | None = None) -> JobRecord:
        retry = getattr(self._port, "retry", None)
        if not callable(retry):
            raise InvalidInput("job retry is not supported")
        try:
            record = retry(job_id, expected_revision=expected_revision)
        except KeyError as exc:
            raise NotFound(f"job {job_id!r} not found") from exc
        if record is None:
            raise ConcurrencyConflict(f"job {job_id!r} retry rejected")
        if self._lifecycle is not None:
            self._lifecycle.record(record)
        return record

    def reconcile(self, *, now: str | None = None, max_records: int = 100) -> int:
        if isinstance(max_records, bool) or max_records < 1:
            raise InvalidInput("max_records must be positive")
        bounded = getattr(self._port, "reconcile_stale", None)
        if callable(bounded):
            return bounded(now=now, max_records=max_records).interrupted
        # Compatibility for adapters implementing the original unbounded port.
        return self._port.reconcile(now=now)

    def reconcile_report(
        self, *, now: str | None = None, max_records: int = 100,
    ) -> JobReconciliationReport:
        reconcile = getattr(self._port, "reconcile_stale", None)
        if not callable(reconcile):
            raise InvalidInput("stale-worker reconciliation diagnostics are not supported")
        return reconcile(now=now, max_records=max_records)

    def recover(
        self,
        *,
        owner_instance_id: str = "",
        owner_alive: bool | None = None,
        max_records: int = 100,
        max_process_descendants: int = 64,
    ) -> Any:
        """Run the adapter's bounded restart recovery with configured cleanup."""
        if self._process_cleanup is None:
            raise InvalidInput("process cleanup contract is not configured")
        recover = getattr(self._port, "reconcile_with_cleanup", None)
        if not callable(recover):
            raise InvalidInput("job recovery is not supported")
        return recover(
            self._process_cleanup,
            owner_instance_id=owner_instance_id,
            owner_alive=owner_alive,
            max_records=max_records,
            max_process_descendants=max_process_descendants,
        )


class ResumableWorkflowEngine:
    """Workflow protocol backed by a job registry and monotonic checkpoints."""

    def __init__(self, jobs: JobRegistryService, checkpoints: WorkflowRepository) -> None:
        self._jobs = jobs
        self._checkpoints = checkpoints

    def start(self, identity: JobIdentity, definition: WorkflowDefinition) -> JobRecord:
        if identity.kind != "workflow":
            raise InvalidInput("workflow jobs must use identity.kind='workflow'")
        existing = self._jobs._port.get(identity.job_id)
        if existing is not None:
            if existing.identity != identity:
                raise ConcurrencyConflict(f"workflow {identity.job_id!r} identity conflict")
            if self._checkpoints.get_checkpoint(identity.job_id) is None:
                raise ConcurrencyConflict(
                    f"workflow {identity.job_id!r} has no durable checkpoint"
                )
            return existing
        job = self._jobs.create(identity, metadata={"workflow_id": definition.workflow_id, "version": definition.version})
        checkpoint = WorkflowCheckpoint(job.identity.job_id, 0, 0)
        saved = self._checkpoints.save_checkpoint(checkpoint, expected_sequence=-1)
        if saved is None:
            raise ConcurrencyConflict(f"workflow {job.identity.job_id!r} checkpoint already exists")
        return job

    def resume(self, job_id: str, worker_id: str, *, lease_seconds: int = 300) -> WorkflowResume:
        claim = self._jobs.claim(job_id, worker_id, lease_seconds=lease_seconds)
        job = self._jobs.get(job_id)
        checkpoint = self._checkpoints.get_checkpoint(job_id)
        if checkpoint is None:
            raise NotFound(f"workflow checkpoint for {job_id!r} not found")
        return WorkflowResume(job, checkpoint, claim)

    def checkpoint(
        self, job_id: str, worker_id: str, *, next_step: int, state: dict[str, Any],
        completed_step_id: str | None = None, claim_token: str | None = None,
    ) -> WorkflowCheckpoint:
        self._jobs.heartbeat(job_id, worker_id, claim_token=claim_token)
        current = self._checkpoints.get_checkpoint(job_id)
        if current is None:
            raise NotFound(f"workflow checkpoint for {job_id!r} not found")
        if next_step < current.next_step:
            raise InvalidInput("workflow checkpoints cannot move backwards")
        candidate = WorkflowCheckpoint(job_id, current.sequence + 1, next_step, dict(state), completed_step_id)
        saved = self._checkpoints.save_checkpoint(candidate, expected_sequence=current.sequence)
        if saved is None:
            raise ConcurrencyConflict(f"workflow {job_id!r} checkpoint conflict")
        return saved

    def finish(
        self, job_id: str, worker_id: str, status: JobStatus, *, result: Any = None,
        error: str = "", claim_token: str | None = None,
    ) -> JobRecord:
        return self._jobs.finish(
            job_id, worker_id, status, result=result, error=error,
            claim_token=claim_token,
        )


__all__ = ["JobCancellationResult", "JobRegistryService", "ResumableWorkflowEngine"]
