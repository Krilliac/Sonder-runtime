"""Tests for compute artifact spool eviction via plan_artifact_gc and managed HTTP runtime."""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from sonder_runtime.application.compute_fabric import jobs as jobs_module
from sonder_runtime.application.compute_fabric.artifact_spool import (
    PrivateDirectoryAnchor,
)
from sonder_runtime.application.compute_fabric.jobs import (
    ArgumentPolicy,
    ComputeJobWorker,
    JobCatalogEntry,
    RemoteJobEnvelope,
)
from sonder_runtime.application.execution.process_jobs import (
    ProcessJobStart,
    ProcessJobWait,
)
from sonder_runtime.application.ports.jobs import JobIdentity, JobRecord, JobStatus
from sonder_runtime.bootstrap import managed_http_runtime
from sonder_runtime.domain.artifact_retention import (
    ArtifactGcAction,
    ArtifactGcReason,
    ArtifactReferencePage,
    ArtifactTombstone,
    ArtifactTombstoneKind,
)
from sonder_runtime.domain.common.errors import NotFound
from sonder_runtime.domain.compute_fabric import WorkloadKind


@pytest.fixture(autouse=True)
def _isolated_spools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private_tmp = tmp_path / "system-temp"
    private_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private_tmp))
    snapshot_root = tmp_path / ".compute-artifact-snapshots"
    monkeypatch.setattr(
        ComputeJobWorker,
        "_artifact_stage_base",
        staticmethod(lambda: snapshot_root),
    )


class _Provider:
    def __init__(self, *, terminal: bool = True) -> None:
        self.terminal = terminal

    def start(self, request):
        return ProcessJobStart(
            JobRecord(request.identity, status=JobStatus.RUNNING),
            process_id=101,
            process_group_id=101,
        )

    def wait(self, job_id: str, *, timeout=None):
        status = JobStatus.SUCCEEDED if self.terminal else JobStatus.RUNNING
        return ProcessJobWait(
            JobRecord(
                JobIdentity(job_id, "compute-test", "controller-job", "idem"),
                status=status,
                revision=2,
            ),
            exit_code=0 if self.terminal else None,
        )


def _entry() -> JobCatalogEntry:
    return JobCatalogEntry(
        entry_id="pytest",
        workload=WorkloadKind.TEST,
        program=sys.executable,
        fixed_args=("-m", "pytest"),
        argument_policy=ArgumentPolicy.RELATIVE_PATHS_AND_TEST_SELECTORS,
        workspace_mappings=frozenset({"sonder"}),
        artifact_paths=("report.json",),
    )


def _envelope(idem: str = "idem-1", controller: str = "controller-1") -> RemoteJobEnvelope:
    return RemoteJobEnvelope.create(
        controller_job_id=controller,
        idempotency_key=idem,
        workload=WorkloadKind.TEST,
        catalog_entry_id="pytest",
        workspace_mapping="sonder",
        relative_cwd="tests",
        arguments=("test_unit.py",),
        deadline_seconds=60,
        idempotent=True,
    )


def _stage_dir(worker: ComputeJobWorker, remote_job_id: str) -> Path:
    key = hashlib.sha256(remote_job_id.encode("utf-8")).hexdigest()
    return worker._artifact_root.path / key


def _write_tombstone(
    worker: ComputeJobWorker,
    remote_job_id: str,
    kind: ArtifactTombstoneKind,
    reason: str,
) -> None:
    """Persist a tombstone bound to the stage's full identity (as an operator tool would)."""
    directory = _stage_dir(worker, remote_job_id)
    far_future = datetime.now(timezone.utc) + timedelta(days=3650)
    entry = worker._inspect_spool_directory_locked(directory, now=far_future)[0]
    marker = ArtifactTombstone(
        artifact_id=entry.artifact_id,
        digest=entry.digest,
        version=entry.version,
        kind=kind,
        revision=entry.revision,
        created_at=datetime.now(timezone.utc),
        reason=reason,
    )
    stage, _ = worker._artifact_root.child(directory.name)
    with stage:
        stage.write_json_once("tombstone.json", worker._serialize_tombstone(marker))


class _ReversedScandir:
    """Directory listing in reverse order, as an arbitrary POSIX scandir may return."""

    def __init__(self, items) -> None:
        self._items = items

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def __iter__(self):
        return iter(self._items)

    def close(self) -> None:
        return None


def test_expired_terminal_spool_is_evicted_via_plan_artifact_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b'{"passed":true}')

    calls: list[object] = []
    real_plan = jobs_module.plan_artifact_gc

    def spy_plan(*args, **kwargs):
        result = real_plan(*args, **kwargs)
        calls.append(result)
        return result

    monkeypatch.setattr(jobs_module, "plan_artifact_gc", spy_plan)

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=60,
    )
    try:
        started = worker.submit(_envelope("idem-expired"))
        completed = worker.status(started.remote_job_id)
        assert len(completed.artifacts) == 1

        stage = _stage_dir(worker, started.remote_job_id)
        assert stage.is_dir()
        old = datetime.now(timezone.utc) - timedelta(seconds=300)
        os.utime(stage / "receipt.json", (old.timestamp(), old.timestamp()))

        calls.clear()
        plan = worker.run_artifact_gc()

        assert len(calls) == 1
        assert plan.complete is True
        assert len(plan.decisions) == 1
        decision = plan.decisions[0]
        assert decision.action is ArtifactGcAction.DELETE
        assert decision.reason is ArtifactGcReason.ELIGIBLE
        assert decision.tombstone is not None
        assert not stage.exists()
        with pytest.raises(NotFound):
            worker.read_artifact(started.remote_job_id, "report.json")
    finally:
        worker.close()


def test_live_job_reference_retains_aged_spool_stage(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=False),
        artifact_retention_seconds=10,
    )
    try:
        running = worker.submit(_envelope("idem-live"))
        with worker._artifact_stage(running) as anchor:
            assert anchor.exists("binding.json")
        stage = _stage_dir(worker, running.remote_job_id)
        old = datetime.now(timezone.utc) - timedelta(seconds=600)
        os.utime(stage / "binding.json", (old.timestamp(), old.timestamp()))

        plan = worker.run_artifact_gc()
        assert len(plan.decisions) == 1
        assert plan.decisions[0].action is ArtifactGcAction.RETAIN
        assert plan.decisions[0].reason is ArtifactGcReason.LIVE_JOB_REFERENCE
        assert stage.is_dir()

        total, jobs = worker._artifact_spool_usage_locked(exclude_job="unrelated-job")
        assert (total, jobs) == (0, 1)
        assert stage.is_dir()
    finally:
        worker.close()


def test_retention_and_deletion_tombstones_govern_spool_eviction(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"payload-bytes")

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=3600,
    )
    try:
        job_hold = worker.submit(_envelope("idem-hold", "ctrl-hold"))
        worker.status(job_hold.remote_job_id)
        stage_hold = _stage_dir(worker, job_hold.remote_job_id)

        job_purge = worker.submit(_envelope("idem-purge", "ctrl-purge"))
        worker.status(job_purge.remote_job_id)
        stage_purge = _stage_dir(worker, job_purge.remote_job_id)

        # Age the held stage beyond retention window, but pin it with RETENTION tombstone.
        old = datetime.now(timezone.utc) - timedelta(seconds=7200)
        os.utime(stage_hold / "receipt.json", (old.timestamp(), old.timestamp()))
        _write_tombstone(
            worker,
            job_hold.remote_job_id,
            ArtifactTombstoneKind.RETENTION,
            "incident forensic hold",
        )

        # Keep stage_purge fresh inside retention window, but mark DELETION tombstone.
        _write_tombstone(
            worker,
            job_purge.remote_job_id,
            ArtifactTombstoneKind.DELETION,
            "operator purge",
        )

        plan = worker.run_artifact_gc()
        by_id = {d.artifact_id: d for d in plan.decisions}
        assert by_id[stage_hold.name].action is ArtifactGcAction.RETAIN
        assert by_id[stage_hold.name].reason is ArtifactGcReason.RETENTION_TOMBSTONE
        assert by_id[stage_purge.name].action is ArtifactGcAction.DELETE
        assert by_id[stage_purge.name].reason is ArtifactGcReason.DELETION_TOMBSTONE

        assert stage_hold.is_dir()
        assert worker.read_artifact(job_hold.remote_job_id, "report.json").content == b"payload-bytes"
        assert not stage_purge.exists()
    finally:
        worker.close()


def test_incomplete_reference_scan_defers_spool_eviction(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"keep-on-incomplete")

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=10,
    )
    try:
        job = worker.submit(_envelope("idem-defer"))
        worker.status(job.remote_job_id)
        stage = _stage_dir(worker, job.remote_job_id)
        old = datetime.now(timezone.utc) - timedelta(seconds=600)
        os.utime(stage / "receipt.json", (old.timestamp(), old.timestamp()))

        plan = worker.run_artifact_gc(references=ArtifactReferencePage((), complete=False))
        assert plan.complete is False
        assert plan.decisions[0].action is ArtifactGcAction.DEFER
        assert plan.decisions[0].reason is ArtifactGcReason.REFERENCE_SCAN_INCOMPLETE
        assert stage.is_dir()
    finally:
        worker.close()


def test_managed_http_runtime_runs_compute_artifact_gc_on_ready_and_interval(
    tmp_path: Path,
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"managed-gc")

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry())},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=30,
    )
    try:
        first = worker.submit(_envelope("idem-m1", "ctrl-m1"))
        worker.status(first.remote_job_id)
        first_stage = _stage_dir(worker, first.remote_job_id)
        expired_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).timestamp()
        os.utime(first_stage / "receipt.json", (expired_ts, expired_ts))

        second = worker.submit(_envelope("idem-m2", "ctrl-m2"))
        worker.status(second.remote_job_id)
        second_stage = _stage_dir(worker, second.remote_job_id)

        application = SimpleNamespace(built_compute_job_worker=lambda: worker)
        now_mono = [100.0]
        step = [0]

        def read_pending():
            step[0] += 1
            if step[0] == 1:
                # Readiness pass should already have evicted first_stage and kept second_stage.
                assert not first_stage.exists()
                assert second_stage.is_dir()
                os.utime(second_stage / "receipt.json", (expired_ts, expired_ts))
                now_mono[0] += 60.0
                return None
            return SimpleNamespace(action="stop")

        drains: list[str] = []
        errors: list[str] = []
        ready_marks: list[str] = []
        gc_runs: list[object] = []

        def run_gc():
            plan = managed_http_runtime.run_compute_artifact_gc(application)
            gc_runs.append(plan)
            return plan

        managed_http_runtime._run_control_loop(
            stopped=Event(),
            is_ready=lambda: True,
            mark_ready=lambda: ready_marks.append("READY"),
            read_pending=read_pending,
            drain=drains.append,
            on_error=lambda err: errors.append(type(err).__name__),
            run_artifact_gc=run_gc,
            artifact_gc_interval=30.0,
            clock=lambda: now_mono[0],
            poll_interval=0.0,
        )

        assert ready_marks == ["READY"]
        assert drains == ["owned runtime stop"]
        assert errors == []
        assert len(gc_runs) == 2
        assert not first_stage.exists()
        assert not second_stage.exists()
    finally:
        worker.close()


def test_managed_gc_never_builds_the_compute_worker() -> None:
    built: list[str] = []

    def factory():
        built.append("built")
        raise AssertionError("GC must not build the compute worker")

    application = SimpleNamespace(
        compute_job_worker=factory, built_compute_job_worker=lambda: None
    )
    assert managed_http_runtime.run_compute_artifact_gc(application) is None
    assert built == []


def test_fresh_stages_are_scanned_without_reading_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "report.json").write_bytes(b"fresh")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=3600,
    )
    try:
        first = worker.submit(_envelope("idem-fresh", "ctrl-fresh"))
        worker.status(first.remote_job_id)
        reads: list[str] = []
        real_read = PrivateDirectoryAnchor.read_bytes

        def spy_read(self, name, *, max_bytes):
            reads.append(name)
            return real_read(self, name, max_bytes=max_bytes)

        monkeypatch.setattr(PrivateDirectoryAnchor, "read_bytes", spy_read)
        total, jobs = worker._artifact_spool_usage_locked(exclude_job="unrelated-job")
        assert jobs == 1 and total > 0
        assert reads == []
    finally:
        worker.close()


@pytest.mark.parametrize("crash_after", [1, 2, 3, 4])
def test_partial_delete_crash_leaves_a_reclaimable_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_after: int
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "report.json").write_bytes(b"crash-me")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=60,
    )
    try:
        job = worker.submit(_envelope("idem-crash", "ctrl-crash"))
        worker.status(job.remote_job_id)
        stage = _stage_dir(worker, job.remote_job_id)
        assert (stage / "binding.json").is_file() and (stage / "receipt.json").is_file()
        old = datetime.now(timezone.utc) - timedelta(seconds=600)
        for marker in ("binding.json", "receipt.json"):
            os.utime(stage / marker, (old.timestamp(), old.timestamp()))

        real_scandir = os.scandir

        def reversed_scandir(path="."):
            with real_scandir(path) as listing:
                return _ReversedScandir(list(listing)[::-1])

        real_unlink = PrivateDirectoryAnchor.unlink
        calls = [0]

        def crashing_unlink(self, name):
            calls[0] += 1
            if calls[0] > crash_after:
                raise OSError("simulated crash during deletion")
            return real_unlink(self, name)

        monkeypatch.setattr(os, "scandir", reversed_scandir)
        monkeypatch.setattr(PrivateDirectoryAnchor, "unlink", crashing_unlink)
        with pytest.raises(OSError, match="simulated crash"):
            worker.run_artifact_gc()
        monkeypatch.setattr(PrivateDirectoryAnchor, "unlink", real_unlink)

        plan = worker.run_artifact_gc()
        assert [d.action for d in plan.decisions] == [ArtifactGcAction.DELETE]
        assert not stage.exists()
    finally:
        worker.close()


def test_close_compute_drops_the_closed_worker(tmp_path: Path) -> None:
    from sonder_runtime.bootstrap.app import build_application
    from sonder_runtime.platform.config import (
        ComputeConfig,
        ComputeJobConfig,
        SonderConfig,
        StateConfig,
    )

    home = tmp_path / "state"
    home.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = SonderConfig(
        state=StateConfig(home=str(home), workspace_roots=(str(workspace),)),
        compute=ComputeConfig(jobs=(
            ComputeJobConfig(
                job_id="local-build", workload="build", program=sys.executable,
                workspace_mappings=("ws",),
            ),
        )),
    )
    app = build_application(config=config)
    assert app.built_compute_job_worker() is None
    first = app.compute_job_worker()
    assert app.built_compute_job_worker() is first
    app.close_compute()
    assert app.built_compute_job_worker() is None
    second = app.compute_job_worker()
    assert second is not first
    app.close_compute()


def test_poll_failure_is_logged_and_the_stage_is_retained(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    (tmp_path / "tests").mkdir()
    provider = _Provider(terminal=False)

    def _broken_poll(job_id: str):
        raise RuntimeError("synthetic provider outage")

    provider.poll = _broken_poll  # type: ignore[attr-defined]
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
        artifact_retention_seconds=10,
    )
    try:
        running = worker.submit(_envelope("idem-poll"))
        with worker._artifact_stage(running) as anchor:
            assert anchor.exists("binding.json")
        stage = _stage_dir(worker, running.remote_job_id)
        old = datetime.now(timezone.utc) - timedelta(seconds=600)
        os.utime(stage / "binding.json", (old.timestamp(), old.timestamp()))
        # Forget the in-memory receipt so the stage is resolved through provider.poll.
        with worker._lock:
            worker._by_job.clear()

        with caplog.at_level(logging.WARNING, logger=jobs_module.logger.name):
            plan = worker.run_artifact_gc()

        assert stage.is_dir()
        assert plan.decisions[0].action is ArtifactGcAction.DEFER
        records = [r for r in caplog.records if "poll" in r.getMessage()]
        assert records, "poll failure must be logged"
        assert records[0].exc_info is not None
    finally:
        worker.close()


def test_corrupt_tombstone_does_not_block_other_stages(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"payload-bytes")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=60,
    )
    try:
        bad = worker.submit(_envelope("idem-bad", "ctrl-bad"))
        worker.status(bad.remote_job_id)
        good = worker.submit(_envelope("idem-good", "ctrl-good"))
        worker.status(good.remote_job_id)
        bad_stage = _stage_dir(worker, bad.remote_job_id)
        good_stage = _stage_dir(worker, good.remote_job_id)
        (bad_stage / "tombstone.json").write_bytes(b"{not json")
        old = datetime.now(timezone.utc) - timedelta(seconds=300)
        os.utime(good_stage / "receipt.json", (old.timestamp(), old.timestamp()))

        with caplog.at_level(logging.WARNING, logger=jobs_module.logger.name):
            plan = worker.run_artifact_gc()

        assert not good_stage.exists()
        assert bad_stage.is_dir()
        assert bad_stage.name not in {d.artifact_id for d in plan.decisions}
        assert any(bad_stage.name in r.getMessage() for r in caplog.records)
        # The corrupt stage is still counted for admission.
        total, jobs = worker._artifact_spool_usage_locked(exclude_job="unrelated")
        assert jobs == 1
    finally:
        worker.close()


def test_stage_changed_after_inspection_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"payload-bytes")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=60,
    )
    try:
        started = worker.submit(_envelope("idem-toctou"))
        worker.status(started.remote_job_id)
        stage = _stage_dir(worker, started.remote_job_id)
        old = datetime.now(timezone.utc) - timedelta(seconds=300)
        os.utime(stage / "receipt.json", (old.timestamp(), old.timestamp()))

        real_fp = ComputeJobWorker._stage_fingerprint
        calls = {"n": 0}

        def racing_fp(directory: Path):
            calls["n"] += 1
            if calls["n"] == 1:  # the pre-delete recheck
                fresh = datetime.now(timezone.utc)
                os.utime(directory / "receipt.json", (fresh.timestamp(), fresh.timestamp()))
            return real_fp(directory)

        monkeypatch.setattr(ComputeJobWorker, "_stage_fingerprint", staticmethod(racing_fp))
        plan = worker.run_artifact_gc()

        assert calls["n"] >= 1
        assert plan.decisions[0].action is ArtifactGcAction.DELETE
        assert stage.is_dir(), "stage touched after inspection must survive"
    finally:
        worker.close()


def test_decision_key_mismatch_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_bytes(b"payload-bytes")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=_Provider(terminal=True),
        artifact_retention_seconds=60,
    )
    try:
        started = worker.submit(_envelope("idem-key"))
        worker.status(started.remote_job_id)
        stage = _stage_dir(worker, started.remote_job_id)
        old = datetime.now(timezone.utc) - timedelta(seconds=300)
        os.utime(stage / "receipt.json", (old.timestamp(), old.timestamp()))

        real_plan = jobs_module.plan_artifact_gc

        def stale_key_plan(*args, **kwargs):
            plan = real_plan(*args, **kwargs)
            decisions = tuple(
                replace(
                    d,
                    version=d.version + "-stale",
                    tombstone=(
                        None
                        if d.tombstone is None
                        else replace(d.tombstone, version=d.version + "-stale")
                    ),
                )
                for d in plan.decisions
            )
            return replace(plan, decisions=decisions)

        monkeypatch.setattr(jobs_module, "plan_artifact_gc", stale_key_plan)
        worker.run_artifact_gc()
        assert stage.is_dir()
    finally:
        worker.close()
