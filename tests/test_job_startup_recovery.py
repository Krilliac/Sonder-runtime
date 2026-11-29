"""Startup job recovery: per-record owner proof, pid-reuse safety, serve wiring."""
from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.adapters.filesystem.durable_locks import LockTimeout, exclusive_file_lock
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import PROCESS_DEAD, probe_process
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.application.jobs.durable_registry import JobRecoveryReport
from sonder_runtime.application.operations.startup_reconciliation import DrainPlan
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus
from sonder_runtime.bootstrap.job_startup_recovery import recover_jobs_at_startup

_LOG = logging.getLogger("test.job_startup_recovery")
_REPO = Path(__file__).resolve().parents[1]

# A REPL-style owner: a separate process that creates a real process job through
# the provider (never taking the server's instance lock), then stays alive.
_OWNER_SCRIPT = """
import os, subprocess, sys, time
from pathlib import Path
from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus

database, job_id, workdir = sys.argv[1], sys.argv[2], Path(sys.argv[3])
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
provider.start(ProcessJobRequest(
    JobIdentity(job_id, "mcp-provider", "op-owner", "idem-" + job_id),
    (sys.executable, "-c", tree, str(workdir / "grandchild.pid")),
    cwd=workdir, max_descendants=4,
))
registry.transition(job_id, JobStatus.RUNNING)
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


class _CountingSupervisor:
    """The real supervisor, recording every cleanup request it is asked to run."""

    def __init__(self) -> None:
        self.inner = ProcessTreeSupervisor(platform_name=os.name, timeout_seconds=5)
        self.requests: list = []

    def cleanup(self, request):
        self.requests.append(request)
        return self.inner.cleanup(request)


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

    def __init__(self, tmp_path: Path, job_id: str) -> None:
        self.job_id = job_id
        self.database = tmp_path / "jobs.db"
        script = tmp_path / "owner.py"
        script.write_text(_OWNER_SCRIPT)
        env = dict(os.environ, PYTHONPATH=str(_REPO))
        self.process = subprocess.Popen(
            [sys.executable, str(script), str(self.database), job_id, str(tmp_path)],
            cwd=str(_REPO), env=env,
        )
        _wait_until(lambda: (tmp_path / "ready").exists(), "owner never became ready", 60)
        self.grandchild = int((tmp_path / "grandchild.pid").read_text())
        view = SQLiteDurableJobRegistry(self.database).view(job_id)
        self.root = int(view.process_id)

    def die(self) -> None:
        """The owning runtime dies without cleanup; its tree stays behind."""
        self.process.kill()
        self.process.wait(timeout=10)

    def close(self) -> None:
        self.die()
        for pid in (self.root, self.grandchild):
            if not _dead(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, 9)


@pytest.fixture
def owner(tmp_path):
    created = _Owner(tmp_path, "startup-orphan")
    try:
        yield created
    finally:
        created.close()


def test_live_non_server_owner_is_not_reaped(owner, tmp_path):
    supervisor = _CountingSupervisor()
    report, registry = _recover(owner.database, supervisor, tmp_path)
    assert report is not None
    assert supervisor.requests == []
    assert report.interrupted_job_ids == ()
    assert registry.poll(owner.job_id).status is JobStatus.RUNNING
    assert not _dead(owner.root)
    assert not _dead(owner.grandchild)


def test_dead_owner_record_is_reaped_with_its_identity(owner, tmp_path):
    owner.die()
    supervisor = _CountingSupervisor()
    report, registry = _recover(owner.database, supervisor, tmp_path)
    assert report is not None
    assert len(supervisor.requests) == 1
    assert supervisor.requests[0].process_identity  # bound to the recorded process instance
    _wait_until(lambda: _dead(owner.root) and _dead(owner.grandchild), "tree was not reaped")
    if os.name == "nt":
        # taskkill /T reaps the tree, but without a retained Job Object the
        # receipt is incomplete, so the record must not claim cleanup.
        assert report.cleanup_receipts[0].complete is False
        assert report.interrupted_job_ids == ()
        assert registry.poll(owner.job_id).status is JobStatus.RUNNING
    else:
        assert report.cleanup_receipts[0].complete is True
        assert report.interrupted_job_ids == (owner.job_id,)
        assert registry.poll(owner.job_id).status is JobStatus.INTERRUPTED


def test_second_start_does_not_reissue_cleanup(owner, tmp_path):
    """Runs on Windows too, where the record stays RUNNING after the first pass."""
    owner.die()
    supervisor = _CountingSupervisor()
    first, _ = _recover(owner.database, supervisor, tmp_path)
    assert first is not None and len(supervisor.requests) == 1
    _wait_until(lambda: _dead(owner.root), "root was not reaped")
    second, registry = _recover(owner.database, supervisor, tmp_path)
    assert second is not None
    assert len(supervisor.requests) == 1, "cleanup was re-issued for a dead identity"
    assert second.cleanup_receipts == ()
    metadata = registry.view(owner.job_id).metadata
    assert metadata["recovery_cleanup_identity"] == supervisor.requests[0].process_identity


def _attach_foreign_process(tmp_path: Path, metadata: dict, job_id: str):
    """A RUNNING record bound to a live, unrelated process (a reused pid)."""
    database = tmp_path / "jobs.db"
    registry = SQLiteDurableJobRegistry(database)
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    registry.start(JobIdentity(job_id, "mcp-provider", "op-foreign", "idem-" + job_id))
    registry.attach_process(
        job_id, process_id=bystander.pid,
        process_group_id=bystander.pid if os.name == "posix" else None, metadata=metadata,
    )
    registry.transition(job_id, JobStatus.RUNNING)
    return database, bystander


def _dead_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(timeout=30)
    return finished.pid


def test_identity_mismatch_never_kills_the_process_now_using_the_pid(tmp_path):
    database, bystander = _attach_foreign_process(tmp_path, {
        "owner_pid": _dead_pid(), "owner_identity": "gone-owner",
        "process_instance_identity": "identity-of-the-old-job-process",
    }, "reused-pid")
    try:
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert len(supervisor.requests) == 1
        assert supervisor.requests[0].process_identity == "identity-of-the-old-job-process"
        assert report.cleanup_receipts[0].requested is False
        assert report.cleanup_receipts[0].complete is False
        assert bystander.poll() is None
        assert registry.poll("reused-pid").status is JobStatus.RUNNING
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


def test_record_without_process_identity_is_never_signalled(tmp_path):
    database, bystander = _attach_foreign_process(tmp_path, {
        "owner_pid": _dead_pid(), "owner_identity": "gone-owner",
    }, "no-identity")
    try:
        supervisor = _CountingSupervisor()
        report, _ = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert supervisor.requests == []
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


def test_record_without_owner_metadata_is_left_untouched(tmp_path):
    """Older-build records name no owner: unknown is never treated as dead."""
    database, bystander = _attach_foreign_process(tmp_path, {
        "process_instance_identity": "recorded-identity",
    }, "legacy-record")
    try:
        supervisor = _CountingSupervisor()
        report, registry = _recover(database, supervisor, tmp_path)
        assert report is not None
        assert supervisor.requests == []
        assert report.interrupted_job_ids == ()
        assert registry.poll("legacy-record").status is JobStatus.RUNNING
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


def test_unexpired_lease_protects_a_record_whose_recorded_owner_is_gone(tmp_path):
    database, bystander = _attach_foreign_process(tmp_path, {
        "owner_pid": _dead_pid(), "owner_identity": "gone-owner",
        "process_instance_identity": "recorded-identity",
    }, "leased")
    try:
        import sqlite3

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
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


def test_cleanup_deadline_defers_remaining_intents(tmp_path):
    database, bystander = _attach_foreign_process(tmp_path, {
        "owner_pid": _dead_pid(), "owner_identity": "gone-owner",
        "process_instance_identity": "recorded-identity",
    }, "deferred")
    try:
        supervisor = _CountingSupervisor()
        registry = SQLiteDurableJobRegistry(database)
        report = registry.reconcile_with_cleanup(supervisor, max_seconds=0.0)
        assert report.deferred_cleanups == 1
        assert supervisor.requests == []
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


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


def _run_serve_main(monkeypatch, tmp_path, application, *, during_shutdown=None):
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
    monkeypatch.setattr(ts, "_WORK_RUNNER", SimpleNamespace(reconcile=lambda: None))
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
