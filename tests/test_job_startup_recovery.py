"""Startup job recovery: durable launch facts prove owner death, serve wiring.

Production process jobs stay PENDING with an attached process; nothing here
transitions them to RUNNING, so recovery has to key on the launch facts.
"""
from __future__ import annotations

import contextlib
import logging
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sonder_runtime.adapters.persistence.sqlite.job_registry as job_registry_module
import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.adapters.filesystem.durable_locks import LockTimeout, exclusive_file_lock
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import (
    PROCESS_ALIVE, PROCESS_DEAD, PROCESS_UNKNOWN, probe_process, process_identity,
)
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.application.jobs.durable_registry import (
    JobRecoveryReport, ProcessTreeCleanupReceipt,
)
from sonder_runtime.application.operations.startup_reconciliation import DrainPlan
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus
from sonder_runtime.bootstrap.job_startup_recovery import recover_jobs_at_startup

_LOG = logging.getLogger("test.job_startup_recovery")
_REPO = Path(__file__).resolve().parents[1]

E1 = "owner process exited before a process was recorded"
E2A = "owner process exited; process tree already gone"
E2B = "owner process exited; orphan process tree cleaned"
E3 = "owner process exited; root process is gone, descendant absence is unproven on this platform"
E_TERMINATED = (
    "owner process exited; orphan process tree terminated, "
    "descendant absence is unproven on this platform"
)

# A REPL-style owner: a separate process that creates a real process job through
# the provider only (no manual status change, never taking the server's
# instance lock), then stays alive until killed.
_OWNER_SCRIPT = """
import os, sys, time
from pathlib import Path
from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.ports.jobs import JobIdentity

database, job_id, workdir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
memory_limit = int(sys.argv[4]) if len(sys.argv) > 4 else None
tree = (
    "import subprocess, sys, time\\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\\n"
    "time.sleep(120)\\n"
)
registry = SQLiteDurableJobRegistry(database)
provider = SubprocessJobProvider(
    registry, process_cleanup=ProcessTreeSupervisor(platform_name=os.name),
    platform_name=os.name,
)
try:
    provider.start(ProcessJobRequest(
        JobIdentity(job_id, "mcp-provider", "op-owner", "idem-" + job_id),
        (sys.executable, "-c", tree, str(workdir / "grandchild.pid")),
        cwd=workdir, max_descendants=4, memory_limit_bytes=memory_limit,
    ))
except Exception as exc:
    (workdir / "start-error").write_text(repr(exc))
    raise
while not (workdir / "grandchild.pid").exists():
    time.sleep(0.05)
(workdir / "ready").write_text("1")
time.sleep(120)
"""


def _dead(pid: int) -> bool:
    return probe_process(pid)[0] == PROCESS_DEAD


def _wait_until(predicate, what: str, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(what)


def _own_pidns() -> str:
    if sys.platform.startswith("linux"):
        try:
            return os.readlink("/proc/self/ns/pid")
        except OSError:
            return ""
    return ""


def _own_identity() -> str:
    identity = process_identity(os.getpid())
    assert identity, "this host cannot fingerprint processes"
    return identity


def _stale_identity(identity: str | None = None) -> str:
    """Same format as a real identity, but a different process instance."""
    real = identity or _own_identity()
    stale = re.sub(r"(\d+)$", lambda match: str(int(match.group(1)) + 1), real)
    assert stale != real
    return stale


def _owner_metadata(pid: int, identity: str, **overrides) -> dict:
    """The owner stamp a provider on this host writes."""
    metadata = {
        "owner_pid": pid, "owner_identity": identity,
        "owner_host": platform.node(), "owner_pidns": _own_pidns(),
    }
    metadata.update(overrides)
    return metadata


def _dead_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(timeout=30)
    return finished.pid


def _dead_owner(**overrides) -> dict:
    return _owner_metadata(_dead_pid(), _stale_identity(), **overrides)


def _identity(job_id: str) -> JobIdentity:
    return JobIdentity(job_id, "mcp-provider", "op-" + job_id, "idem-" + job_id)


def _recovery_keys(metadata) -> list[str]:
    return sorted(key for key in (metadata or {}) if key.startswith("recovery_"))


class _CountingSupervisor:
    """The real supervisor, recording every cleanup request it is asked to run."""

    def __init__(self) -> None:
        self.inner = ProcessTreeSupervisor(platform_name=os.name, timeout_seconds=5)
        self.requests: list = []

    def cleanup(self, request):
        self.requests.append(request)
        return self.inner.cleanup(request)


class _RecordingSupervisor:
    """Never touches a process: records requests and reports an unfinished cleanup."""

    def __init__(self, *, complete: bool = False) -> None:
        self.complete = complete
        self.requests: list = []

    def cleanup(self, request):
        self.requests.append(request)
        return ProcessTreeCleanupReceipt(request.job_id, True, complete=self.complete, detail="recorded")


class _FakeClock:
    """Stands in for the registry module's ``time``: sleeping only advances it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


def _recover(database: Path, supervisor, tmp_path: Path, guard=None):
    registry = SQLiteDurableJobRegistry(database)
    application = SimpleNamespace(
        job_recovery=lambda **kwargs: registry.reconcile_with_cleanup(supervisor, **kwargs),
    )
    with contextlib.ExitStack() as stack:
        report = recover_jobs_at_startup(
            application, lock_path=str(tmp_path / "jobs.db.instance.lock"),
            guard=stack if guard is None else guard, logger=_LOG,
        )
    return report, registry


class _Owner:
    """A live owning process plus the job tree it created."""

    def __init__(self, tmp_path: Path, job_id: str, *, memory_limit_bytes: int | None = None) -> None:
        self.job_id = job_id
        self.database = tmp_path / "jobs.db"
        self.root: int | None = None
        self.grandchild: int | None = None
        script = tmp_path / "owner.py"
        script.write_text(_OWNER_SCRIPT)
        env = dict(os.environ, PYTHONPATH=str(_REPO))
        argv = [sys.executable, str(script), str(self.database), job_id, str(tmp_path)]
        if memory_limit_bytes is not None:
            argv.append(str(memory_limit_bytes))
        self.process = subprocess.Popen(argv, cwd=str(_REPO), env=env)
        self.start_error = ""
        _wait_until(
            lambda: (tmp_path / "ready").exists() or (tmp_path / "start-error").exists(),
            "owner never became ready", 60,
        )
        if (tmp_path / "start-error").exists():
            self.start_error = (tmp_path / "start-error").read_text()
            return
        self.grandchild = int((tmp_path / "grandchild.pid").read_text())
        view = SQLiteDurableJobRegistry(self.database).view(job_id)
        self.root = int(view.process_id)
        # Fingerprints taken while the tree is alive: close() only ever kills
        # a process that still matches, never a reused pid.
        self.identities = {
            pid: process_identity(pid) for pid in (self.root, self.grandchild)
        }

    def die(self) -> None:
        """The owning runtime dies without cleanup; its tree stays behind."""
        self.process.kill()
        self.process.wait(timeout=10)

    def close(self) -> None:
        self.die()
        for pid, identity in getattr(self, "identities", {}).items():
            if identity is None:
                continue  # never fingerprinted: not provably ours, so never signalled
            state, observed = probe_process(pid, identity)
            if state == PROCESS_ALIVE and observed == identity:
                with contextlib.suppress(OSError):
                    os.kill(pid, 9)


@pytest.fixture
def owner(tmp_path):
    created = _Owner(tmp_path, "startup-orphan")
    try:
        yield created
    finally:
        created.close()


# 1
def test_dead_owner_production_job_is_reaped_and_settled(owner, tmp_path):
    registry = SQLiteDurableJobRegistry(owner.database)
    view = registry.view(owner.job_id)
    # The provider publishes a launched job RUNNING with an attached process.
    assert view.record.status is JobStatus.RUNNING
    assert view.metadata["launch_state"] == "attached"
    assert not _dead(owner.root) and not _dead(owner.grandchild)
    recorded_identity = view.metadata["process_instance_identity"]
    assert recorded_identity

    owner.die()
    supervisor = _CountingSupervisor()
    report, registry = _recover(owner.database, supervisor, tmp_path)

    assert report is not None
    assert len(supervisor.requests) == 1
    assert supervisor.requests[0].process_identity == recorded_identity
    _wait_until(lambda: _dead(owner.root) and _dead(owner.grandchild), "tree was not reaped")
    record = registry.poll(owner.job_id)
    assert record.status is JobStatus.INTERRUPTED
    assert report.interrupted_job_ids == (owner.job_id,)
    assert record.error == (E_TERMINATED if os.name == "nt" else E2B)
    outcome = registry.view(owner.job_id).metadata["recovery_outcome"]
    assert outcome["owner"] == "dead" and outcome["cleanup_issued"] is True
    assert outcome["revision"] == record.revision


# 2
def test_live_owner_production_job_is_not_touched(owner, tmp_path):
    supervisor = _CountingSupervisor()
    report, registry = _recover(owner.database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()
    view = registry.view(owner.job_id)
    assert view.record.status is JobStatus.RUNNING
    assert _recovery_keys(view.metadata) == []
    assert not _dead(owner.root)
    assert not _dead(owner.grandchild)


# 3
def test_second_start_is_a_no_op(owner, tmp_path):
    owner.die()
    supervisor = _CountingSupervisor()
    first, registry = _recover(owner.database, supervisor, tmp_path)
    assert first is not None and len(supervisor.requests) == 1
    assert first.interrupted_job_ids == (owner.job_id,)
    revision = registry.poll(owner.job_id).revision
    second, registry = _recover(owner.database, supervisor, tmp_path)
    assert second is not None
    assert len(supervisor.requests) == 1, "cleanup was re-issued for a settled record"
    assert second.cleanup_receipts == ()
    assert second.interrupted_job_ids == ()
    assert registry.poll(owner.job_id).revision == revision


# 4
def test_dead_owner_before_attach_is_interrupted(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("reserved"), metadata=_dead_owner(launch_state="reserved"))
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    record = registry.poll("reserved")
    assert record.status is JobStatus.INTERRUPTED
    assert record.error == E1
    assert report.interrupted_job_ids == ("reserved",)


def _attach(registry, job_id, *, process_id, process_group_id=None, **metadata):
    registry.attach_process(
        job_id, process_id=process_id, process_group_id=process_group_id,
        metadata={"launch_state": "attached", **metadata},
    )


# 5
def test_dead_owner_child_already_gone_without_group_is_root_only(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("gone"), metadata=_dead_owner())
    _attach(registry, "gone", process_id=_dead_pid(), process_instance_identity=_stale_identity())
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    record = registry.poll("gone")
    assert record.status is JobStatus.INTERRUPTED
    # No process group was recorded: only the root's exit is provable.
    assert record.error == E3
    assert registry.view("gone").metadata["recovery_outcome"]["tree_proof"] == "root-only"


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_dead_owner_child_already_gone_with_absent_group_is_proven(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("gone-group"), metadata=_dead_owner())
    pid = _dead_pid()
    _attach(registry, "gone-group", process_id=pid, process_group_id=pid,
            process_instance_identity=_stale_identity())
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert len(supervisor.requests) == 1 and supervisor.requests[0].root_exited is True
    record = registry.poll("gone-group")
    assert record.status is JobStatus.INTERRUPTED
    assert record.error == E2A
    assert registry.view("gone-group").metadata["recovery_outcome"]["tree_proof"] == "process-group"


def _bystander():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


def _stop(process) -> None:
    process.kill()
    process.wait(timeout=10)


# 6
def test_child_pid_reused_by_a_live_bystander_is_never_signalled(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    bystander = _bystander()
    try:
        _wait_until(lambda: process_identity(bystander.pid) is not None, "bystander has no identity")
        registry.start(_identity("reused"), metadata=_dead_owner())
        _attach(registry, "reused", process_id=bystander.pid,
                process_group_id=bystander.pid if os.name == "posix" else None,
                process_instance_identity=_stale_identity(process_identity(bystander.pid)))
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert supervisor.requests == []
        assert bystander.poll() is None
        record = registry.poll("reused")
        assert record.status is JobStatus.INTERRUPTED
        expected_proof = "pid-reused" if os.name == "posix" else "root-only"
        assert registry.view("reused").metadata["recovery_outcome"]["tree_proof"] == expected_proof
        assert record.error == (E2A if os.name == "posix" else E3)
    finally:
        _stop(bystander)


# 7
def test_attached_record_without_process_identity_is_never_signalled(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    bystander = _bystander()
    try:
        registry.start(_identity("no-identity"), metadata=_dead_owner())
        _attach(registry, "no-identity", process_id=bystander.pid)
        revision = registry.poll("no-identity").revision
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert supervisor.requests == []
        assert bystander.poll() is None
        view = registry.view("no-identity")
        assert view.record.status is JobStatus.PENDING
        assert view.record.revision == revision
        assert _recovery_keys(view.metadata) == []
    finally:
        _stop(bystander)


# 8
def test_empty_owner_identity_settles_only_a_dead_owner_pid(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("dead-anon"), metadata=_owner_metadata(_dead_pid(), ""))
    registry.start(_identity("live-anon"), metadata=_owner_metadata(os.getpid(), ""))
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert registry.poll("dead-anon").status is JobStatus.INTERRUPTED
    assert registry.poll("dead-anon").error == E1
    live = registry.view("live-anon")
    assert live.record.status is JobStatus.PENDING
    assert _recovery_keys(live.metadata) == []
    assert report.interrupted_job_ids == ("dead-anon",)


# 9
def test_unknown_owner_probe_leaves_the_record_untouched(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    metadata = _dead_owner()
    registry.start(_identity("unknown-owner"), metadata=metadata)

    def probe(pid, identity=None):
        if pid == metadata["owner_pid"]:
            return PROCESS_UNKNOWN, None
        return probe_process(pid, identity)

    supervisor = _RecordingSupervisor()
    report = registry.reconcile_with_cleanup(supervisor, process_probe=probe)
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()
    view = registry.view("unknown-owner")
    assert view.record.status is JobStatus.PENDING
    assert _recovery_keys(view.metadata) == []


# 10
def test_owner_pid_reused_by_a_bystander_counts_as_dead(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    bystander = _bystander()
    try:
        _wait_until(lambda: process_identity(bystander.pid) is not None, "bystander has no identity")
        registry.start(_identity("owner-reused"), metadata=_owner_metadata(
            bystander.pid, _stale_identity(process_identity(bystander.pid)),
        ))
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert registry.poll("owner-reused").status is JobStatus.INTERRUPTED
        assert registry.poll("owner-reused").error == E1
        assert bystander.poll() is None
    finally:
        _stop(bystander)


def _foreign_prefix_identity() -> str:
    own = _own_identity()
    return "linux:00000000-0000-0000-0000-000000000000:1" if own.startswith("windows:") else "windows:1"


# 11
@pytest.mark.parametrize("variant", ["foreign-host", "missing-host", "other-pidns", "foreign-prefix"])
def test_owner_death_is_not_provable_across_hosts(tmp_path, variant):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    metadata = _dead_owner()
    if variant == "foreign-host":
        metadata["owner_host"] = platform.node() + "-elsewhere"
    elif variant == "missing-host":
        del metadata["owner_host"]
    elif variant == "other-pidns":
        metadata["owner_pidns"] = metadata["owner_pidns"] + "pid:[4026531836]-other"
    else:
        metadata["owner_identity"] = _foreign_prefix_identity()
    registry.start(_identity("foreign"), metadata=metadata)
    supervisor = _RecordingSupervisor()
    report = registry.reconcile_with_cleanup(supervisor)
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()
    view = registry.view("foreign")
    assert view.record.status is JobStatus.PENDING
    assert _recovery_keys(view.metadata) == []


# 12
def test_cancellation_requested_never_recorded_is_cancelled(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    registry.start(_identity("cr-never"), metadata=_dead_owner())
    registry.request_cancellation("cr-never", reason="user asked to stop")
    supervisor = _RecordingSupervisor()
    report = registry.reconcile_with_cleanup(supervisor)
    record = registry.poll("cr-never")
    assert record.status is JobStatus.CANCELLED
    assert record.error == "user asked to stop"
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()


def test_cancellation_requested_live_child_gets_cleanup(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    bystander = _bystander()
    try:
        _wait_until(lambda: process_identity(bystander.pid) is not None, "bystander has no identity")
        identity = process_identity(bystander.pid)
        registry.start(_identity("cr-live"), metadata=_dead_owner())
        _attach(registry, "cr-live", process_id=bystander.pid, process_instance_identity=identity)
        registry.request_cancellation("cr-live", reason="user asked to stop")
        supervisor = _RecordingSupervisor()
        report = registry.reconcile_with_cleanup(supervisor)
        assert [request.job_id for request in supervisor.requests] == ["cr-live"]
        assert supervisor.requests[0].process_identity == identity
        assert supervisor.requests[0].root_exited is False
        assert len(report.cleanup_receipts) == 1
        # The fake supervisor killed nothing: the record waits for the next start.
        assert registry.poll("cr-live").status is JobStatus.CANCELLATION_REQUESTED
        assert registry.view("cr-live").metadata["recovery_cleanup_attempts"] == 1
    finally:
        _stop(bystander)


def test_cancellation_requested_root_only_stays_requested_with_marker(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    registry.start(_identity("cr-root-only"), metadata=_dead_owner())
    _attach(registry, "cr-root-only", process_id=_dead_pid(), process_instance_identity=_stale_identity())
    registry.request_cancellation("cr-root-only", reason="user asked to stop")
    revision = registry.poll("cr-root-only").revision
    supervisor = _RecordingSupervisor()
    registry.reconcile_with_cleanup(supervisor)
    view = registry.view("cr-root-only")
    # Root exit after an incomplete cancellation is not proof of the tree.
    assert view.record.status is JobStatus.CANCELLATION_REQUESTED
    assert view.record.revision == revision
    assert view.metadata["recovery_outcome"]["tree_proof"] == "root-only"
    assert view.metadata["recovery_outcome"]["revision"] == revision
    assert supervisor.requests == []


class _DecliningSupervisor:
    """Signals nothing and says so; ``on_cleanup`` simulates the root exiting by itself."""

    def __init__(self, on_cleanup=None) -> None:
        self.on_cleanup = on_cleanup
        self.requests: list = []

    def cleanup(self, request):
        self.requests.append(request)
        if self.on_cleanup is not None:
            self.on_cleanup()
        return ProcessTreeCleanupReceipt(request.job_id, False, complete=False, detail="declined")


def test_unrequested_cleanup_counts_toward_the_cap_but_is_not_claimed(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    bystander = _bystander()
    try:
        _wait_until(lambda: process_identity(bystander.pid) is not None, "bystander has no identity")
        registry.start(_identity("declined"), metadata=_dead_owner())
        _attach(registry, "declined", process_id=bystander.pid,
                process_instance_identity=process_identity(bystander.pid))
        supervisor = _DecliningSupervisor(on_cleanup=lambda: _stop(bystander))
        registry.reconcile_with_cleanup(supervisor)
        assert len(supervisor.requests) == 1
        view = registry.view("declined")
        # The try counts toward the retry cap; no signal is recorded.
        assert view.metadata["recovery_cleanup_attempts"] == 1
        assert "recovery_cleanup_signalled" not in view.metadata
        assert view.record.status is JobStatus.INTERRUPTED
        # Nothing was signalled, so the text must not claim termination.
        assert view.record.error == E3
        assert view.metadata["recovery_outcome"]["cleanup_issued"] is False
    finally:
        _stop(bystander)


def test_never_requested_cleanup_stops_after_the_cap(tmp_path):
    # A live root whose cleanup is declined every time (e.g. no recorded group)
    # must not be retried on every start forever.
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    bystander = _bystander()
    try:
        _wait_until(lambda: process_identity(bystander.pid) is not None, "bystander has no identity")
        registry.start(_identity("stuck"), metadata=_dead_owner())
        _attach(registry, "stuck", process_id=bystander.pid,
                process_instance_identity=process_identity(bystander.pid))
        supervisor = _DecliningSupervisor()
        for _ in range(4):
            registry.reconcile_with_cleanup(supervisor, max_seconds=30.0, cleanup_budget_seconds=0.0)
        assert len(supervisor.requests) == 3
        view = registry.view("stuck")
        assert view.metadata["recovery_cleanup_attempts"] == 3
        assert "recovery_cleanup_signalled" not in view.metadata
        assert view.record.status is not JobStatus.INTERRUPTED
    finally:
        _stop(bystander)


def test_unexpected_kwargs_are_rejected_before_any_record_is_touched(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    registry.start(_identity("untouched"), metadata=_dead_owner(launch_state="reserved"))
    revision = registry.poll("untouched").revision
    with pytest.raises(TypeError, match="unexpected recovery arguments"):
        registry.reconcile_with_cleanup(_RecordingSupervisor(), bogus=1)
    view = registry.view("untouched")
    assert view.record.status is JobStatus.PENDING
    assert view.record.revision == revision
    assert _recovery_keys(view.metadata) == []


def test_unrecognised_status_row_is_skipped_with_one_warning(tmp_path, caplog):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("odd"), metadata=_dead_owner(launch_state="reserved"))
    registry.start(_identity("fine"), metadata=_dead_owner(launch_state="reserved"))
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE durable_job SET status='from-the-future' WHERE job_id='odd'")
    with caplog.at_level(logging.WARNING, logger=job_registry_module.logger.name):
        registry.reconcile_with_cleanup(_RecordingSupervisor())
    assert registry.poll("fine").status is JobStatus.INTERRUPTED
    with contextlib.closing(sqlite3.connect(database)) as connection:
        row = connection.execute(
            "SELECT status, metadata_json FROM durable_job WHERE job_id='odd'").fetchone()
    assert row[0] == "from-the-future" and "recovery_outcome" not in (row[1] or "")
    warnings = [r for r in caplog.records if "unrecognised status" in r.getMessage()]
    assert len(warnings) == 1 and "odd" in warnings[0].getMessage()


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_startup_never_signals_a_group_whose_root_is_gone(tmp_path, monkeypatch):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("group-alive"), metadata=_dead_owner())
    # A group leader that exited while a member keeps the group alive.
    leader = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess, sys\n"
         "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
         "print(c.pid, flush=True)"],
        stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    real_killpg = os.killpg
    calls: list = []
    try:
        member = int(leader.stdout.readline())
        leader.wait(timeout=30)
        leader.stdout.close()
        assert _dead(leader.pid)
        real_killpg(leader.pid, 0)  # the group is alive without its root
        _attach(registry, "group-alive", process_id=leader.pid, process_group_id=leader.pid,
                process_instance_identity=_stale_identity())

        def recording_killpg(group, sig):
            calls.append((group, sig))
            return real_killpg(group, sig) if sig == 0 else None

        monkeypatch.setattr(os, "killpg", recording_killpg)
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert len(supervisor.requests) == 1 and supervisor.requests[0].root_exited is True
        assert [call for call in calls if call[1] != 0] == [], "a group with a gone root was signalled"
        real_killpg(leader.pid, 0)  # still alive: nothing was sent to it
        record = registry.poll("group-alive")
        assert record.status is JobStatus.INTERRUPTED
        assert record.error == E3
        outcome = registry.view("group-alive").metadata["recovery_outcome"]
        assert outcome["tree_proof"] == "root-only" and outcome["cleanup_issued"] is False
        assert "recovery_cleanup_attempts" not in registry.view("group-alive").metadata
        assert member > 0
    finally:
        with contextlib.suppress(OSError):
            real_killpg(leader.pid, 9)


# 13
def test_unsettled_records_cannot_crowd_out_a_new_orphan(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    live_owner = _owner_metadata(os.getpid(), _own_identity())
    for index in range(300):
        registry.start(_identity(f"live-{index:03d}"), metadata=live_owner)
    registry.start(_identity("new-orphan"), metadata=_dead_owner())
    registry.transition("new-orphan", JobStatus.RUNNING)
    report = registry.reconcile_with_cleanup(_RecordingSupervisor(), max_records=100)
    assert registry.poll("new-orphan").status is JobStatus.INTERRUPTED
    assert "new-orphan" in report.interrupted_job_ids
    assert registry.poll("live-000").status is JobStatus.PENDING


def _live_orphan(registry, job_id, *, owner_pid, owner_identity, child_pid, attempts=None):
    metadata = _owner_metadata(owner_pid, owner_identity)
    if attempts is not None:
        metadata["recovery_cleanup_attempts"] = attempts
    registry.start(_identity(job_id), metadata=metadata)
    _attach(registry, job_id, process_id=child_pid, process_instance_identity="child-" + job_id)


def test_live_orphans_are_cleaned_fewest_attempts_first(tmp_path, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(job_registry_module, "time", clock)
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    owner_pid, owner_identity = 4_000_000, _stale_identity()
    _live_orphan(registry, "exhausted", owner_pid=owner_pid, owner_identity=owner_identity,
                 child_pid=4_100_000, attempts=3)
    for index in range(3):
        _live_orphan(registry, f"retried-{index}", owner_pid=owner_pid, owner_identity=owner_identity,
                     child_pid=4_100_001 + index, attempts=2)
    _live_orphan(registry, "fresh", owner_pid=owner_pid, owner_identity=owner_identity,
                 child_pid=4_100_010)

    def probe(pid, identity=None):
        return (PROCESS_DEAD, None) if pid == owner_pid else (PROCESS_ALIVE, identity)

    supervisor = _RecordingSupervisor()
    report = registry.reconcile_with_cleanup(supervisor, process_probe=probe)
    assert [request.job_id for request in supervisor.requests] == [
        "fresh", "retried-2", "retried-1", "retried-0",
    ]
    exhausted = [result for result in report.plan.results if result.observation.record_id == "exhausted"]
    assert exhausted and exhausted[0].reason == "cleanup attempts exhausted; process still alive"
    assert registry.view("exhausted").metadata["recovery_cleanup_attempts"] == 3
    assert registry.view("fresh").metadata["recovery_cleanup_attempts"] == 1


# 14
def test_deadline_covers_the_scan_and_reserves_a_cleanup_budget(tmp_path, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(job_registry_module, "time", clock)
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    owner_identity = _stale_identity()
    for index in range(20):
        _live_orphan(registry, f"orphan-{index:02d}", owner_pid=5_000_000 + index,
                     owner_identity=owner_identity, child_pid=6_000_000 + index)

    def probe(pid, identity=None):
        clock.now += 1.0  # every probe costs a second of the recovery budget
        return (PROCESS_ALIVE, identity) if pid >= 6_000_000 else (PROCESS_DEAD, None)

    supervisor = _RecordingSupervisor()
    report = registry.reconcile_with_cleanup(supervisor, max_seconds=10.0, process_probe=probe)
    assert report.plan.truncated is True
    assert 0 < report.scanned_records < 20
    assert report.deferred_cleanups >= 1
    assert supervisor.requests == []


@pytest.mark.parametrize(("max_seconds", "issued"), [(7.0, False), (9.0, True)])
def test_no_cleanup_starts_inside_the_cleanup_budget(tmp_path, monkeypatch, max_seconds, issued):
    clock = _FakeClock()
    monkeypatch.setattr(job_registry_module, "time", clock)
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _live_orphan(registry, "orphan", owner_pid=5_000_000, owner_identity=_stale_identity(),
                 child_pid=6_000_000)

    def probe(pid, identity=None):
        clock.now += 1.0
        return (PROCESS_ALIVE, identity) if pid >= 6_000_000 else (PROCESS_DEAD, None)

    supervisor = _RecordingSupervisor()
    # The scan spends 2 s (owner + child probe); cleanup needs 6 s of headroom.
    report = registry.reconcile_with_cleanup(
        supervisor, max_seconds=max_seconds, cleanup_budget_seconds=6.0, process_probe=probe,
    )
    assert report.scanned_records == 1
    assert (len(supervisor.requests) == 1) is issued
    assert report.deferred_cleanups == (0 if issued else 1)


# 15
def test_ownerless_running_and_pending_records_are_kept(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("ownerless-running"))
    registry.transition("ownerless-running", JobStatus.RUNNING)
    registry.start(_identity("ownerless-pending"))
    _attach(registry, "ownerless-pending", process_id=_dead_pid(), process_instance_identity=_stale_identity())
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()
    assert registry.poll("ownerless-running").status is JobStatus.RUNNING
    assert registry.poll("ownerless-pending").status is JobStatus.PENDING
    for job_id in ("ownerless-running", "ownerless-pending"):
        assert _recovery_keys(registry.view(job_id).metadata) == []


def test_unexpired_lease_protects_a_record_whose_recorded_owner_is_gone(tmp_path):
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    registry.start(_identity("leased"), metadata=_dead_owner())
    registry.transition("leased", JobStatus.RUNNING)
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE durable_job SET lease_until=? WHERE job_id=?",
            ("9999-01-01T00:00:00+00:00", "leased"),
        )
    supervisor = _CountingSupervisor()
    report, registry = _recover(database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    assert registry.poll("leased").status is JobStatus.RUNNING


# 16
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object containment")
def test_kill_on_close_job_object_proves_the_tree_gone(tmp_path):
    owner = _Owner(tmp_path, "contained-orphan", memory_limit_bytes=512 * 1024 * 1024)
    try:
        if owner.start_error:
            pytest.skip(f"nested Job Object containment is unavailable here: {owner.start_error}")
        view = SQLiteDurableJobRegistry(owner.database).view(owner.job_id)
        assert view.metadata["containment_identity"].startswith("Local\\SonderProcess-")
        assert not _dead(owner.root) and not _dead(owner.grandchild)
        owner.die()
        # The kernel kills the job when the owner's only handle closes.
        _wait_until(lambda: _dead(owner.root) and _dead(owner.grandchild),
                    "kill-on-close did not end the tree")
        supervisor = _CountingSupervisor()
        report, registry = _recover(owner.database, supervisor, tmp_path)
        assert report is not None
        assert supervisor.requests == []
        record = registry.poll(owner.job_id)
        assert record.status is JobStatus.INTERRUPTED
        assert record.error == E2A
        outcome = registry.view(owner.job_id).metadata["recovery_outcome"]
        assert outcome["tree_proof"] == "job-object-kill-on-close"
        assert outcome["cleanup_issued"] is False
    finally:
        owner.close()


def test_second_instance_skips_recovery_while_the_lock_is_held(tmp_path):
    lock = str(tmp_path / "jobs.db.instance.lock")
    calls = []
    with exclusive_file_lock(lock, timeout=1, purpose="other-server"), contextlib.ExitStack() as guard:
        report = recover_jobs_at_startup(
            SimpleNamespace(job_recovery=lambda **kw: calls.append(kw)),
            lock_path=lock, guard=guard, logger=_LOG,
        )
    assert report is None and calls == []


def test_recovery_failure_is_logged_and_does_not_raise(tmp_path, caplog):
    def explode(**_kwargs):
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger=_LOG.name), contextlib.ExitStack() as guard:
        report = recover_jobs_at_startup(
            SimpleNamespace(job_recovery=explode),
            lock_path=str(tmp_path / "x.lock"), guard=guard, logger=_LOG,
        )
    assert report is None
    assert "job recovery failed" in caplog.text


def test_missing_application_is_logged_at_info(caplog):
    with caplog.at_level(logging.INFO, logger=_LOG.name), contextlib.ExitStack() as guard:
        assert recover_jobs_at_startup(None, guard=guard, logger=_LOG) is None
    assert any(r.levelno == logging.INFO and "skipped" in r.getMessage() for r in caplog.records)


def _run_serve_main(monkeypatch, tmp_path, application, *, during_shutdown=None, work_runner=None):
    """Run serve.main to the listener with every heavy collaborator replaced."""
    def drain(_reason):
        if during_shutdown is not None:
            during_shutdown("drain")
        return True

    lifecycle = SimpleNamespace(
        startup=lambda **_kwargs: None,
        begin_ollama_probe=lambda: None,
        stop_probe=lambda: None,
        coordinator=SimpleNamespace(add_flush_hook=lambda _hook: None, draining=False),
        drain=drain,
    )

    class _Listener:
        def __init__(self, *_args):
            pass

        def serve_forever(self):
            return None

        def server_close(self):
            if during_shutdown is not None:
                during_shutdown("listener-close")

    import sonder_runtime.bootstrap.app as bootstrap_app

    for name in ("_ARTIFACT_TRANSFER_BINDING", "_APP_CONTROL_BINDING",
                 "_MEMORY_REPLICATION_RECEIVER", "_MEMORY_REPLICATION_SERVICE",
                 "_SESSION_FACADE", "_CONTROL_PLANE_SERVICE"):
        monkeypatch.setattr(ts, name, None)
    monkeypatch.setenv("SONDER_JOBS_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setattr(bootstrap_app, "default_app", lambda config=None: application)
    monkeypatch.setattr(ts, "configure_session_facade", lambda _facade: None)
    monkeypatch.setattr(ts, "configure_control_plane_service", lambda _service: None)
    monkeypatch.setattr(ts, "configure_memory_replication_service", lambda *_a, **_k: None)
    monkeypatch.setattr(ts, "_detach_memory_replication_route", lambda **_k: None)
    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: lifecycle)
    monkeypatch.setattr(ts, "_validate_bind_security", lambda _host, **_kwargs: None)
    monkeypatch.setattr(ts, "_machine_host_names", lambda: None)
    monkeypatch.setattr(ts, "_selected_listener_port", lambda _config: 0)
    if work_runner is None:
        work_runner = SimpleNamespace(
            reconcile=lambda: None,
            start_periodic_reconcile=lambda: 0,
            start_periodic_reconcile_logged=lambda _logger: None,
            stop_periodic_reconcile=lambda: None,
        )
    monkeypatch.setattr(ts, "_WORK_RUNNER", work_runner)
    monkeypatch.setattr(ts, "_register_telemetry_drain", lambda *_a, **_k: False)
    monkeypatch.setattr(ts, "_live_telemetry_application", lambda: None)
    monkeypatch.setattr(ts, "_warn_if_local_open", lambda: None)
    monkeypatch.setattr(ts.command_catalog, "http_slash_tools", lambda: None)
    monkeypatch.setattr(ts.command_catalog, "catalog", lambda: None)
    monkeypatch.setattr(ts._legacy_runtime(), "runtime_source_update_status",
                        lambda refresh=False: "status")
    monkeypatch.setattr(ts.startup_prewarm, "start_default_model_prewarm", lambda **_k: True)
    ts.main(None, _server_factory=_Listener, _close_default_resources=False)


def _recording_application(job_recovery):
    return SimpleNamespace(
        session_http_facade=lambda: object(),
        control_plane_snapshot_service=object(),
        memory_replication=None,
        job_recovery=job_recovery,
    )


_EMPTY_REPORT = JobRecoveryReport(DrainPlan(False, False, (), ()), (), ())


def test_serve_main_runs_job_recovery_exactly_once(monkeypatch, tmp_path):
    calls = []

    def recover(**kwargs):
        calls.append(kwargs)
        return _EMPTY_REPORT

    _run_serve_main(monkeypatch, tmp_path, _recording_application(recover))
    # No blanket owner_alive: liveness is proven per record by the registry.
    assert calls == [{}]
    with exclusive_file_lock(str(tmp_path / "jobs.db.instance.lock"), timeout=1):
        pass  # main() released it on the way out


def test_serve_main_still_starts_when_recovery_raises(monkeypatch, tmp_path):
    calls = []

    def explode(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("recovery failure must not stop startup")

    _run_serve_main(monkeypatch, tmp_path, _recording_application(explode))
    assert len(calls) == 1


def test_instance_lock_is_held_through_drain_and_listener_close(monkeypatch, tmp_path):
    lock = str(tmp_path / "jobs.db.instance.lock")
    held = {}

    def probe(stage):
        try:
            with exclusive_file_lock(lock, timeout=0):
                held[stage] = False
        except LockTimeout:
            held[stage] = True

    _run_serve_main(monkeypatch, tmp_path, _recording_application(lambda **_k: _EMPTY_REPORT),
                    during_shutdown=probe)
    assert held == {"drain": True, "listener-close": True}


def test_shutdown_cleanup_survives_a_runner_without_a_stop_method(monkeypatch, tmp_path):
    lock = str(tmp_path / "jobs.db.instance.lock")
    held = {}

    def probe(stage):
        try:
            with exclusive_file_lock(lock, timeout=0):
                held[stage] = False
        except LockTimeout:
            held[stage] = True

    runner = SimpleNamespace(
        reconcile=lambda: None,
        start_periodic_reconcile=lambda: 0,
        start_periodic_reconcile_logged=lambda _logger: None,
    )
    with pytest.raises(RuntimeError, match="work-reconciler"):
        _run_serve_main(monkeypatch, tmp_path, _recording_application(lambda **_k: _EMPTY_REPORT),
                        during_shutdown=probe, work_runner=runner)
    # Drain and listener close still ran, under the lock, despite the missing method.
    assert held == {"drain": True, "listener-close": True}
    with exclusive_file_lock(lock, timeout=1):
        pass
