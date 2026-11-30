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


class _FakeSpawnedProcess:
    pid = 4242

    def __init__(self) -> None:
        self._done = False

    def poll(self):
        return 0 if self._done else None

    def wait(self, timeout=None):
        self._done = True
        return 0

    def kill(self):
        self._done = True


class _NoopCleanup:
    def cleanup(self, request):
        from sonder_runtime.application.jobs.durable_registry import ProcessTreeCleanupReceipt

        return ProcessTreeCleanupReceipt(request.job_id, True, complete=True)


class _NoopMemoryLimiter:
    def apply(self, process, limit_bytes):
        raise AssertionError("unexpected memory limit")


@pytest.mark.parametrize("durable", [True, False], ids=["sqlite", "in_memory"])
def test_subprocess_job_provider_publishes_running_state_after_start(tmp_path, durable):
    from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
    from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
    from sonder_runtime.application.jobs.durable_registry import DurableJobRegistry

    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db") if durable else DurableJobRegistry()
    proc = _FakeSpawnedProcess()
    provider = SubprocessJobProvider(
        registry,
        process_cleanup=_NoopCleanup(),
        launcher=lambda *_a, **_kw: proc,
        platform_name="posix",
        memory_limiter=_NoopMemoryLimiter(),
        process_identity_resolver=lambda _pid: "child-fingerprint",
    )
    started = provider.start(
        ProcessJobRequest(
            _identity("spawned-running"),
            ("python", "-c", "pass"),
            max_descendants=4,
        )
    )

    assert started.record.status is JobStatus.RUNNING
    assert registry.poll("spawned-running").status is JobStatus.RUNNING

    waited = provider.wait("spawned-running")
    assert waited.record.status is JobStatus.SUCCEEDED


def test_concurrent_registry_instances_serialize_output_sequence_allocation(tmp_path):
    import threading
    from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_connect
    from sonder_runtime.application.execution.world_control import OutputStream, OutputWatermark
    from sonder_runtime.platform.runtime_threads import Thread

    database = tmp_path / "jobs.db"
    seed = SQLiteDurableJobRegistry(database)
    seed.start(_identity("shared-output"))

    pre_insert_barrier = threading.Barrier(2, timeout=0.25)

    class _RendezvousConnection(sqlite3.Connection):
        def executemany(self, sql, seq_of_parameters, /):
            if "INSERT INTO durable_job_output" in sql:
                try:
                    pre_insert_barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return super().executemany(sql, seq_of_parameters)

    def connect_with_rendezvous(path: str, **kwargs):
        conn = owned_connect(path, factory=_RendezvousConnection, **kwargs)
        return conn

    reg_a = SQLiteDurableJobRegistry(database, connect_factory=connect_with_rendezvous)
    reg_b = SQLiteDurableJobRegistry(database, connect_factory=connect_with_rendezvous)
    errors: list[BaseException] = []
    start_gate = threading.Barrier(2)

    def writer(reg: SQLiteDurableJobRegistry, label: str) -> None:
        try:
            start_gate.wait(timeout=5)
            reg.append_output("shared-output", OutputStream.STDOUT, f"line-{label}")
        except BaseException as exc:
            errors.append(exc)

    t1 = Thread(target=writer, args=(reg_a, "a"))
    t2 = Thread(target=writer, args=(reg_b, "b"))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert errors == []
    page = seed.stream("shared-output", after=OutputWatermark(0), max_events=10)
    assert [event.watermark.sequence for event in page.events] == [1, 2]
    assert {event.data for event in page.events} == {"line-a", "line-b"}

