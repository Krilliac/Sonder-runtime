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

from ..adapters.filesystem.durable_locks import LockTimeout, exclusive_file_lock
from ..application.jobs.durable_registry import JobRecoveryReport

INSTANCE_LOCK_SUFFIX = ".instance.lock"


def default_lock_path() -> str:
    """Instance lock beside the durable job store this process will reconcile."""
    from ..platform.paths import state_path

    return state_path("jobs.db", "SONDER_JOBS_DB") + INSTANCE_LOCK_SUFFIX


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
    if not callable(recover):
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
        logger.error("job recovery failed; continuing startup", exc_info=True)
        return None
    return report


__all__ = ["INSTANCE_LOCK_SUFFIX", "default_lock_path", "recover_jobs_at_startup"]
