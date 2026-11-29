"""Startup job recovery: orphan reaping, owner safety, idempotency, serve wiring."""
from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.filesystem.durable_locks import exclusive_file_lock
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import PROCESS_DEAD, probe_process
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.jobs.durable_registry import JobRecoveryReport
from sonder_runtime.application.operations.startup_reconciliation import DrainPlan
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus
from sonder_runtime.bootstrap.job_startup_recovery import recover_jobs_at_startup

_LOG = logging.getLogger("test.job_startup_recovery")

# Parent starts a grandchild, records its pid, then sleeps: a two-level tree.
_TREE_SCRIPT = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def _dead(pid: int) -> bool:
    return probe_process(pid)[0] == PROCESS_DEAD


def _wait_for_file(path: Path) -> int:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError("grandchild pid was never recorded")


def _application(database: Path, cleanup: ProcessTreeSupervisor) -> SimpleNamespace:
    """Mirror bootstrap.app.recover_jobs over a freshly reopened registry."""
    reopened = SQLiteDurableJobRegistry(database)
    return SimpleNamespace(
        job_recovery=lambda **kwargs: reopened.reconcile_with_cleanup(cleanup, **kwargs),
        registry=reopened,
    )


def _start_tree_job(tmp_path: Path, job_id: str):
    database = tmp_path / "jobs.db"
    cleanup = ProcessTreeSupervisor(platform_name=os.name, timeout_seconds=5)
    first = SQLiteDurableJobRegistry(database)
    provider = SubprocessJobProvider(first, process_cleanup=cleanup, platform_name=os.name)
    pid_file = tmp_path / "grandchild.pid"
    provider.start(ProcessJobRequest(
        JobIdentity(job_id, "mcp-provider", "op-startup", f"idem-{job_id}"),
        (sys.executable, "-c", _TREE_SCRIPT, str(pid_file)),
        cwd=tmp_path,
        max_descendants=4,
    ))
    first.transition(job_id, JobStatus.RUNNING)
    return database, cleanup, provider, _wait_for_file(pid_file)


def _kill_leftovers(provider: SubprocessJobProvider, job_id: str, grandchild: int) -> None:
    process = provider._processes.get(job_id)
    if process is not None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
    if not _dead(grandchild):
        with contextlib.suppress(OSError):
            os.kill(grandchild, 9)


def test_startup_recovery_reaps_orphan_tree_after_owner_dies(tmp_path):
    job_id = "startup-orphan"
    database, cleanup, provider, grandchild = _start_tree_job(tmp_path, job_id)
    root_pid = provider._processes[job_id].pid
    guard = contextlib.ExitStack()
    try:
        # The owning runtime "dies": its in-memory registry/provider are
        # abandoned without cleanup; only the durable record and the live
        # processes remain.
        application = _application(database, cleanup)
        report = recover_jobs_at_startup(
            application, lock_path=str(tmp_path / "jobs.db.instance.lock"),
            guard=guard, logger=_LOG,
        )
        assert report is not None
        assert len(report.cleanup_receipts) == 1
        assert report.cleanup_receipts[0].requested is True
        provider._processes[job_id].wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not _dead(grandchild):
            time.sleep(0.05)
        assert _dead(root_pid)
        assert _dead(grandchild)
        if os.name == "nt":
            # taskkill /T reaps the tree, but without a retained Job Object the
            # receipt stays incomplete, so the record must not claim cleanup.
            assert report.cleanup_receipts[0].complete is False
            assert report.interrupted_job_ids == ()
            assert application.registry.poll(job_id).status is JobStatus.RUNNING
        else:
            assert report.cleanup_receipts[0].complete is True
            assert report.interrupted_job_ids == (job_id,)
            assert application.registry.poll(job_id).status is JobStatus.INTERRUPTED
    finally:
        guard.close()
        _kill_leftovers(provider, job_id, grandchild)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows receipts stay incomplete, so a second pass re-runs taskkill; "
    "idempotence is asserted against the POSIX process-group proof",
)
def test_startup_recovery_is_idempotent(tmp_path):
    job_id = "startup-idem"
    database, cleanup, provider, grandchild = _start_tree_job(tmp_path, job_id)
    try:
        lock = str(tmp_path / "jobs.db.instance.lock")
        application = _application(database, cleanup)
        first = recover_jobs_at_startup(
            application, lock_path=lock, guard=contextlib.ExitStack(), logger=_LOG)
        assert first is not None and first.interrupted_job_ids == (job_id,)
        second = recover_jobs_at_startup(
            application, lock_path=lock, guard=contextlib.ExitStack(), logger=_LOG)
        assert second is not None
        assert second.cleanup_receipts == ()
        assert second.interrupted_job_ids == ()
        assert application.registry.poll(job_id).status is JobStatus.INTERRUPTED
    finally:
        _kill_leftovers(provider, job_id, grandchild)


def test_recovery_leaves_jobs_alone_while_another_instance_holds_the_lock(tmp_path):
    job_id = "startup-live-owner"
    database, cleanup, provider, grandchild = _start_tree_job(tmp_path, job_id)
    lock = str(tmp_path / "jobs.db.instance.lock")
    guard = contextlib.ExitStack()
    try:
        application = _application(database, cleanup)
        with exclusive_file_lock(lock, timeout=1, purpose="other-live-instance"):
            report = recover_jobs_at_startup(application, lock_path=lock, guard=guard, logger=_LOG)
        assert report is None
        assert provider._processes[job_id].poll() is None
        assert not _dead(grandchild)
        assert application.registry.poll(job_id).status is JobStatus.RUNNING
    finally:
        guard.close()
        _kill_leftovers(provider, job_id, grandchild)


def test_registry_keeps_records_whose_owner_is_declared_alive(tmp_path):
    job_id = "startup-declared-alive"
    database, cleanup, provider, grandchild = _start_tree_job(tmp_path, job_id)
    try:
        report = SQLiteDurableJobRegistry(database).reconcile_with_cleanup(
            cleanup, owner_instance_id="live-instance", owner_alive=True,
        )
        assert report.cleanup_receipts == ()
        assert provider._processes[job_id].poll() is None
        assert not _dead(grandchild)
        assert SQLiteDurableJobRegistry(database).poll(job_id).status is JobStatus.RUNNING
    finally:
        _kill_leftovers(provider, job_id, grandchild)


def test_recovery_failure_is_logged_and_does_not_raise(tmp_path, caplog):
    def explode(**_kwargs):
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger=_LOG.name):
        report = recover_jobs_at_startup(
            SimpleNamespace(job_recovery=explode),
            lock_path=str(tmp_path / "x.lock"), guard=contextlib.ExitStack(), logger=_LOG,
        )
    assert report is None
    assert "job recovery failed" in caplog.text


def _run_serve_main(monkeypatch, tmp_path, application):
    """Run serve.main to the listener with every heavy collaborator replaced."""
    lifecycle = SimpleNamespace(
        startup=lambda **_kwargs: None,
        begin_ollama_probe=lambda: None,
        stop_probe=lambda: None,
        coordinator=SimpleNamespace(add_flush_hook=lambda _hook: None, draining=False),
        drain=lambda _reason: True,
    )

    class _Listener:
        def __init__(self, *_args):
            pass

        def serve_forever(self):
            return None

        def server_close(self):
            return None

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


def test_serve_main_runs_job_recovery_exactly_once(monkeypatch, tmp_path):
    calls = []
    empty = JobRecoveryReport(DrainPlan(False, False, (), ()), (), ())

    def recover(**kwargs):
        calls.append(kwargs)
        return empty

    application = _recording_application(recover)
    _run_serve_main(monkeypatch, tmp_path, application)
    assert calls == [{"owner_alive": False}]
    # main() closed its guard, so the instance lock is free again.
    with exclusive_file_lock(str(tmp_path / "jobs.db.instance.lock"), timeout=1):
        pass


def test_serve_main_still_starts_when_recovery_raises(monkeypatch, tmp_path):
    calls = []

    def explode(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("recovery failure must not stop startup")

    _run_serve_main(monkeypatch, tmp_path, _recording_application(explode))
    assert len(calls) == 1
