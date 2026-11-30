"""Durable job registry WAL mode, busy-timeout, and concurrency tests."""
from __future__ import annotations

from contextlib import closing
import sqlite3

import pytest

from sonder_runtime.adapters.persistence.sqlite import job_registry as job_registry_module
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus
from tests.fixtures.fault_injection import SQLiteFaultConnector


pytestmark = pytest.mark.unit


def _identity(job_id: str) -> JobIdentity:
    return JobIdentity(job_id, "compute-test", f"op-{job_id}", f"idem-{job_id}")


def test_job_registry_enables_wal_and_raises_busy_timeout(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("wal-check"))

    with closing(sqlite3.connect(database)) as check:
        mode = check.execute("PRAGMA journal_mode").fetchone()
    assert mode is not None and str(mode[0]).lower() == "wal"
    assert getattr(job_registry_module, "_BUSY_TIMEOUT_SECONDS", 0.0) >= 15.0


def test_wal_conversion_retries_a_transient_lock_on_first_open(tmp_path):
    database = tmp_path / "jobs.db"
    connector = SQLiteFaultConnector()
    connector.fail_next(
        "execute",
        sqlite3.OperationalError("database is locked"),
        statement_contains="journal_mode",
    )

    registry = SQLiteDurableJobRegistry(database, connect_factory=connector)

    assert connector.calls == 2
    registry.start(_identity("after-wal-retry"))
    assert registry.get("after-wal-retry") is not None
    with closing(sqlite3.connect(database)) as check:
        assert str(check.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"


def test_job_registry_read_is_not_blocked_by_a_writer_holding_the_database(tmp_path):
    """A writer stalled mid-commit must not fail a concurrent reader with ConcurrencyConflict."""
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("held-read"))
    writer = sqlite3.connect(database, isolation_level=None)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        record = registry.get("held-read")
        assert record is not None and record.status is JobStatus.PENDING
        assert registry.get("missing") is None
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert registry.get("held-read") is not None
