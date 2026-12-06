"""Run durable-job recovery once at server startup.

Safety does not rest on the instance lock.  Each process job records its
creator (``owner_pid``, a process-instance identity, host and pid namespace)
and the registry acts on a record only when that exact creator is provably
gone from this host; the record's own launch facts, not its status, decide
what happens.  Records with a live or unprovable owner, an unexpired lease,
or no owner metadata (older builds, REPL and MCP-created jobs of a live
process) are left untouched, and cleanup is bound to the recorded process
identity so a recycled pid is never signalled.

The exclusive lock taken here only stops two servers from running recovery at
once.  It is held for the life of the server (the caller closes the supplied
``ExitStack`` last) and is not proof that any owner is dead.

Failures are logged and swallowed: recovery must not stop the server starting.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ..adapters.filesystem.durable_locks import LockTimeout, exclusive_file_lock
from ..adapters.process_liveness import PROCESS_DEAD, recorded_owner_state
from ..application.jobs.durable_registry import JobRecoveryReport
from ..application.ports.jobs import JobStatus
from ..application.workflows.restart_recovery import (
    RestartDecision,
    RestartDisposition,
    RestartRecoveryService,
)

INSTANCE_LOCK_SUFFIX = ".instance.lock"

# Terminal workflow snapshots older than this are deleted at startup.
TERMINAL_WORKFLOW_RETENTION_SECONDS = 30 * 24 * 3600.0
# Rows read per store query by the startup workflow scan; the scan pages
# through every active row, so this bounds memory, not coverage.
STARTUP_SCAN_PAGE_SIZE = 256


def default_lock_path() -> str:
    """Instance lock beside the durable job store this process will reconcile."""
    from ..platform.paths import state_path

    return state_path("jobs.db", "SONDER_JOBS_DB") + INSTANCE_LOCK_SUFFIX


def _has_workflow_recovery(application: Any) -> bool:
    if application is None:
        return False
    if getattr(application, "workflow_restart_recovery", None) is not None:
        return True
    workflows = getattr(application, "workflows", None)
    return callable(getattr(workflows, "recovery_service", None))


def _resolve_workflow_recovery(application: Any) -> RestartRecoveryService | None:
    if application is None:
        return None
    direct = getattr(application, "workflow_restart_recovery", None)
    if callable(direct):
        service = direct()
        return service if isinstance(service, RestartRecoveryService) else None
    if isinstance(direct, RestartRecoveryService):
        return direct
    workflows = getattr(application, "workflows", None)
    getter = getattr(workflows, "recovery_service", None)
    if callable(getter):
        service = getter()
        return service if isinstance(service, RestartRecoveryService) else None
    return None


def _resolve_workflow_instance_id(application: Any) -> str:
    for owner in (application, getattr(application, "workflows", None)):
        candidate = getattr(owner, "instance_id", None)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return f"startup-recovery-{uuid4().hex}"


def _recover_workflows_at_startup(
    application: Any,
    *,
    logger: logging.Logger,
) -> tuple[RestartDecision, ...]:
    """Detect abandoned workflow snapshots and mark them ``INTERRUPTED``.

    Startup intentionally never auto-resumes workflow actions: re-executing
    arbitrary tool/loop steps unattended at boot could repeat external side
    effects.  Callers resume explicitly through
    ``RestartRecoveryService.resume(..., resume_key=...)``.

    A snapshot owned by another instance is marked only when its recorded
    owner process is provably gone from this host.  Snapshots with a live or
    unprovable owner (another server, an MCP or REPL process, older records
    with no owner stamp) are left untouched.  One bad snapshot is logged and
    skipped; it never stops the scan.
    """
    recovery = _resolve_workflow_recovery(application)
    if recovery is None:
        return ()
    instance_id = _resolve_workflow_instance_id(application)
    decisions: list[RestartDecision] = []
    interrupted = 0
    left_alone = 0
    failed = 0
    pages = 0
    cursor: str | None = None
    while True:
        page, cursor = recovery.list_active_page(
            after=cursor,
            limit=STARTUP_SCAN_PAGE_SIZE,
            include_interrupted=False,
        )
        pages += 1
        for snapshot in page:
            try:
                decision = recovery.detect_restart(
                    snapshot.execution_id,
                    instance_id=instance_id,
                )
                decisions.append(decision)
                if (
                    decision.disposition is not RestartDisposition.RESTART_REQUIRED
                    or decision.snapshot.status is JobStatus.INTERRUPTED
                ):
                    continue
                if recorded_owner_state(decision.snapshot.owner) != PROCESS_DEAD:
                    left_alone += 1
                    continue
                recovery.mark_interrupted(
                    snapshot.execution_id,
                    expected_revision=decision.snapshot.revision,
                )
                interrupted += 1
            except Exception:
                failed += 1
                logger.warning(
                    "workflow restart recovery skipped snapshot %s",
                    snapshot.execution_id,
                    exc_info=True,
                )
        if cursor is None:
            break
    try:
        pruned = recovery.prune_terminal(
            older_than_seconds=TERMINAL_WORKFLOW_RETENTION_SECONDS
        )
    except Exception:
        pruned = 0
        logger.warning("workflow terminal snapshot pruning failed", exc_info=True)
    logger.info(
        "workflow restart recovery completed: scanned=%d pages=%d left_alone=%d failed=%d pruned=%d "
        "restart_required=%d interrupted=%d continue=%d",
        len(decisions) + failed,
        pages,
        left_alone,
        failed,
        pruned,
        sum(
            1
            for item in decisions
            if item.disposition is RestartDisposition.RESTART_REQUIRED
        ),
        interrupted,
        sum(
            1
            for item in decisions
            if item.disposition is RestartDisposition.CONTINUE
        ),
    )
    return tuple(decisions)


def recover_jobs_at_startup(
    application: Any,
    *,
    lock_path: str | None = None,
    guard: contextlib.ExitStack,
    logger: logging.Logger,
) -> JobRecoveryReport | None:
    """Reap orphans and reconcile jobs once; return the report, or ``None``.

    ``guard`` receives the instance lock on success and owns its release.
    Thread affinity: call once from the startup thread before work is accepted.
    """
    recover: Callable[..., JobRecoveryReport] | None = getattr(application, "job_recovery", None)
    has_workflow_recovery = _has_workflow_recovery(application)
    if not callable(recover) and not has_workflow_recovery:
        logger.info("job recovery skipped: no application graph with job recovery")
        return None
    try:
        guard.enter_context(exclusive_file_lock(lock_path or default_lock_path(), timeout=0, purpose="runtime-instance"))
    except LockTimeout:
        logger.info("job recovery skipped: another runtime instance holds the instance lock")
        return None
    except Exception:
        logger.warning("job recovery skipped: instance lock unavailable", exc_info=True)
        return None
    report: JobRecoveryReport | None = None
    if callable(recover):
        try:
            report = recover()
            logger.info(
                "job recovery completed: scanned=%d records=%d cleanup_requested=%d cleanup_complete=%d "
                "interrupted=%d deferred=%d truncated=%s",
                report.scanned_records,
                len(report.plan.results),
                len(report.cleanup_receipts),
                sum(1 for receipt in report.cleanup_receipts if receipt.complete),
                len(report.interrupted_job_ids),
                report.deferred_cleanups,
                report.plan.truncated,
            )
        except Exception:
            logger.exception("job recovery failed; continuing startup")
    if has_workflow_recovery:
        try:
            _recover_workflows_at_startup(application, logger=logger)
        except Exception:
            logger.exception("workflow restart recovery failed; continuing startup")
    return report


__all__ = ["INSTANCE_LOCK_SUFFIX", "default_lock_path", "recover_jobs_at_startup"]
