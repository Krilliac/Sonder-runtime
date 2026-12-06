from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.filesystem import workflow_store
from sonder_runtime.adapters.filesystem.durable_locks import exclusive_file_lock
from sonder_runtime.adapters.persistence.sqlite.workflow_restart_recovery import (
    SCHEMA_VERSION,
    SQLiteRestartRecoveryStore,
    WorkflowRecoverySchemaError,
    default_workflow_recovery_db_path,
)
from sonder_runtime.adapters.workflow_loop_runner import LoopRunnerAdapter
from sonder_runtime.application.ports.jobs import JobStatus
from sonder_runtime.application.workflows import (
    RestartDisposition,
    RestartRecoveryService,
    WorkflowService,
    WorkflowSnapshot,
)
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.bootstrap.job_startup_recovery import recover_jobs_at_startup
from sonder_runtime.platform import paths as runtime_paths

_LOG = logging.getLogger("test.workflow_restart_recovery_wired")


class _MemoryWorkflowRepo:
    def __init__(self) -> None:
        self._workflows: dict[str, dict] = {}

    def ensure(self):
        return self._workflows, "workflows.json"

    def save(self, name: str, actions, description: str = ""):
        normalized = self.normalize_name(name)
        self._workflows[normalized] = {
            "actions": list(actions),
            "description": description,
        }
        return self._workflows[normalized], "workflows.json"

    def get(self, name: str):
        return self._workflows.get(self.normalize_name(name))

    def delete(self, name: str):
        return self._workflows.pop(self.normalize_name(name), None) is not None, "workflows.json"

    def normalize_name(self, name: str) -> str:
        return name.strip().lower()

    def format(self, workflows) -> str:
        return f"count={len(workflows)}"


class _SimulatedCrash(BaseException):
    """Stand-in for an abrupt process exit mid-workflow."""


def test_sqlite_store_uses_runtime_state_path_helpers(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state-home"
    monkeypatch.setenv("SONDER_HOME", str(state_dir))
    monkeypatch.delenv("SONDER_STATE_HOME", raising=False)
    monkeypatch.delenv("SONDER_WORKFLOW_RECOVERY_DB", raising=False)
    runtime_paths.reset_home()

    store = SQLiteRestartRecoveryStore()
    expected = state_dir / "workflow_recovery.db"
    assert Path(default_workflow_recovery_db_path()) == expected
    assert store.database_path == expected

    override_db = tmp_path / "custom" / "override_recovery.db"
    monkeypatch.setenv("SONDER_WORKFLOW_RECOVERY_DB", str(override_db))
    assert Path(default_workflow_recovery_db_path()) == override_db
    assert store.database_path == override_db


def test_sqlite_store_compare_and_set_roundtrip_and_active_filter(tmp_path: Path) -> None:
    db_path = tmp_path / "workflow_recovery.db"
    writer = SQLiteRestartRecoveryStore(db_path)
    reader = SQLiteRestartRecoveryStore(db_path)

    initial = WorkflowSnapshot(
        workflow_id="deploy",
        execution_id="exec-1",
        revision=0,
        next_step=0,
        status=JobStatus.RUNNING,
        state={"cursor": 0},
        owner_instance_id="inst-a",
    )
    assert writer.get("exec-1") is None
    assert writer.compare_and_set(initial, expected_revision=0) is False
    assert writer.compare_and_set(initial, expected_revision=-1) is True
    assert writer.compare_and_set(initial, expected_revision=-1) is False

    loaded = reader.get("exec-1")
    assert loaded == initial
    assert [snap.execution_id for snap in reader.list_active()] == ["exec-1"]

    recovery = RestartRecoveryService(writer)
    stepped = recovery.checkpoint(
        "exec-1",
        instance_id="inst-a",
        next_step=2,
        state={"cursor": 2, "items": ["a", "b"]},
    )
    assert stepped.revision == 1
    assert reader.get("exec-1") == stepped

    resumed = recovery.resume(
        "exec-1",
        instance_id="inst-b",
        resume_key="rk-1",
        run=lambda snap: {"resumed_from": snap.next_step},
    )
    assert resumed.value == {"resumed_from": 2}
    assert reader.get("exec-1").completed_resume_keys == {"rk-1": {"resumed_from": 2}}

    finished = recovery.finish(
        "exec-1",
        instance_id="inst-b",
        status=JobStatus.SUCCEEDED,
        result={"done": True},
    )
    assert finished.status is JobStatus.SUCCEEDED
    assert reader.get("exec-1") == finished
    assert reader.list_active() == ()


def test_workflow_service_run_records_step_and_terminal_snapshots(tmp_path: Path) -> None:
    store = SQLiteRestartRecoveryStore(tmp_path / "workflow_recovery.db")
    recovery = RestartRecoveryService(store)
    repo = _MemoryWorkflowRepo()
    repo.save("pipeline", [{"type": "step_a"}, {"type": "step_b"}], "two-step flow")
    service = WorkflowService(
        repo,
        LoopRunnerAdapter(),
        restart_recovery=recovery,
        instance_id="worker-1",
    )

    observed_during_run: list[WorkflowSnapshot] = []

    def dispatch(action: dict) -> dict:
        active = store.list_active()
        assert len(active) == 1
        observed_during_run.append(active[0])
        return {"ok": True, "type": action["type"], "summary": "ok", "output": ""}

    result = service.run("pipeline", dispatch, max_iterations=1)
    assert result.ok is True
    execution_id = result.evidence["workflow_execution_id"]
    assert [snap.next_step for snap in observed_during_run] == [0, 1]
    assert all(snap.status is JobStatus.RUNNING for snap in observed_during_run)
    assert all(snap.owner_instance_id == "worker-1" for snap in observed_during_run)

    terminal = recovery.snapshot(execution_id)
    assert terminal.status is JobStatus.SUCCEEDED
    assert terminal.next_step == 2
    assert terminal.revision == 3
    assert store.list_active() == ()
    assert (
        recovery.detect_restart(execution_id, instance_id="worker-2").disposition
        is RestartDisposition.TERMINAL
    )


def test_workflow_service_run_records_failed_and_cancelled_terminal_snapshots(
    tmp_path: Path,
) -> None:
    store = SQLiteRestartRecoveryStore(tmp_path / "workflow_recovery.db")
    recovery = RestartRecoveryService(store)
    repo = _MemoryWorkflowRepo()
    repo.save("flaky", [{"type": "step_a"}, {"type": "step_b"}], "flaky flow")
    service = WorkflowService(
        repo,
        LoopRunnerAdapter(),
        restart_recovery=recovery,
        instance_id="worker-1",
    )

    failed = service.run(
        "flaky",
        lambda action: {"ok": False, "type": action["type"], "summary": "boom", "output": ""},
        max_iterations=1,
        stop_on_failure=True,
    )
    assert failed.ok is False
    failed_snap = recovery.snapshot(failed.evidence["workflow_execution_id"])
    assert failed_snap.status is JobStatus.FAILED
    assert failed_snap.error

    cancelled = service.run(
        "flaky",
        lambda action: {"ok": True, "type": action["type"], "summary": "ok", "output": ""},
        max_iterations=1,
        cancel_check=lambda: True,
    )
    assert cancelled.ok is False
    cancelled_snap = recovery.snapshot(cancelled.evidence["workflow_execution_id"])
    assert cancelled_snap.status is JobStatus.CANCELLED
    assert cancelled_snap.error
    assert store.list_active() == ()


def test_composed_application_and_startup_recovery_detect_and_resume_abandoned_workflow(
    monkeypatch, tmp_path: Path,
) -> None:
    state_home = tmp_path / "sonder-home"
    monkeypatch.setenv("SONDER_HOME", str(state_home))
    monkeypatch.delenv("SONDER_STATE_HOME", raising=False)
    monkeypatch.delenv("SONDER_WORKFLOW_RECOVERY_DB", raising=False)
    monkeypatch.delenv("SONDER_WORKFLOWS", raising=False)
    monkeypatch.setattr(workflow_store, "workspace_root", lambda: str(tmp_path))
    bootstrap_app.reset_for_tests()

    try:
        app1 = bootstrap_app.build_application()
        assert not (state_home / "workflow_recovery.db").exists()

        saved = app1.workflows.save(
            "etl_job",
            json.dumps([{"type": "extract"}, {"type": "load"}]),
            "recoverable workflow",
        )
        assert saved.ok is True

        executed: list[str] = []

        def crashing_dispatch(action: dict) -> dict:
            if action["type"] == "load":
                raise _SimulatedCrash("power loss before step 2 finished")
            executed.append(action["type"])
            return {"ok": True, "type": action["type"], "summary": "done", "output": ""}

        with pytest.raises(_SimulatedCrash):
            app1.workflows.run("etl_job", crashing_dispatch, max_iterations=1)

        assert executed == ["extract"]
        store = SQLiteRestartRecoveryStore()
        active_before = store.list_active()
        assert len(active_before) == 1
        abandoned = active_before[0]
        assert abandoned.workflow_id == "etl_job"
        assert abandoned.next_step == 1
        assert abandoned.status is JobStatus.RUNNING
        assert abandoned.owner_instance_id == app1.workflows.instance_id

        app2 = bootstrap_app.build_application()
        assert app2.workflows.instance_id != app1.workflows.instance_id

        recovery2 = app2.workflow_restart_recovery()
        detect_calls: list[tuple[str, str]] = []
        original_detect = recovery2.detect_restart

        def spy_detect_restart(execution_id: str, *, instance_id: str):
            detect_calls.append((execution_id, instance_id))
            return original_detect(execution_id, instance_id=instance_id)

        monkeypatch.setattr(recovery2, "detect_restart", spy_detect_restart)

        with contextlib.ExitStack() as guard:
            report = recover_jobs_at_startup(
                app2,
                lock_path=str(state_home / "jobs.db.instance.lock"),
                guard=guard,
                logger=_LOG,
            )
        assert report is not None
        assert detect_calls == [(abandoned.execution_id, app2.workflows.instance_id)]

        after_startup = recovery2.snapshot(abandoned.execution_id)
        assert after_startup.status is JobStatus.INTERRUPTED
        assert after_startup.next_step == 1
        assert (
            original_detect(
                abandoned.execution_id,
                instance_id=app2.workflows.instance_id,
            ).disposition
            is RestartDisposition.RESTART_REQUIRED
        )

        resumed_steps: list[int] = []
        first_resume = recovery2.resume(
            abandoned.execution_id,
            instance_id=app2.workflows.instance_id,
            resume_key="recover-step-1",
            run=lambda snap: resumed_steps.append(snap.next_step) or {"loaded": True},
        )
        replay_resume = recovery2.resume(
            abandoned.execution_id,
            instance_id=app2.workflows.instance_id,
            resume_key="recover-step-1",
            run=lambda _snap: resumed_steps.append(999),
        )
        assert first_resume.value == {"loaded": True}
        assert replay_resume.replayed is True
        assert resumed_steps == [1]

        recovery2.finish(
            abandoned.execution_id,
            instance_id=app2.workflows.instance_id,
            status=JobStatus.SUCCEEDED,
            result=first_resume.value,
        )
        assert store.list_active() == ()
    finally:
        bootstrap_app.reset_for_tests()


def test_startup_recovery_skips_workflow_detect_restart_when_instance_lock_held(
    tmp_path: Path,
) -> None:
    store = SQLiteRestartRecoveryStore(tmp_path / "workflow_recovery.db")
    recovery = RestartRecoveryService(store)
    recovery.start("demo", "exec-locked", instance_id="inst-1", state={"step": 0})

    calls: list[str] = []
    app = SimpleNamespace(
        job_recovery=lambda **_kw: calls.append("jobs"),
        workflow_restart_recovery=lambda: calls.append("workflows") or recovery,
        workflows=SimpleNamespace(instance_id="inst-2"),
    )
    lock = str(tmp_path / "jobs.db.instance.lock")
    with exclusive_file_lock(lock, timeout=1, purpose="other-instance"), contextlib.ExitStack() as guard:
        result = recover_jobs_at_startup(app, lock_path=lock, guard=guard, logger=_LOG)

    assert result is None
    assert calls == []
    assert recovery.snapshot("exec-locked").status is JobStatus.RUNNING


class _FailingStore:
    """Store whose operations raise at a chosen stage (`start`, `checkpoint`, or `finish`)."""

    def __init__(self, fail_stage: str) -> None:
        self.fail_stage = fail_stage
        self._records: dict[str, WorkflowSnapshot] = {}

    def get(self, execution_id: str) -> WorkflowSnapshot | None:
        return self._records.get(execution_id)

    def compare_and_set(
        self,
        snapshot: WorkflowSnapshot,
        *,
        expected_revision: int,
    ) -> bool:
        if self.fail_stage == "start" and expected_revision == -1:
            raise OSError("recovery db unwritable on start")
        if (
            self.fail_stage == "checkpoint"
            and expected_revision >= 0
            and snapshot.status is JobStatus.RUNNING
        ):
            raise OSError("recovery db locked on checkpoint")
        if self.fail_stage == "finish" and snapshot.status in {
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }:
            raise OSError("recovery db locked on finish")
        current = self._records.get(snapshot.execution_id)
        actual = -1 if current is None else current.revision
        if actual != expected_revision:
            return False
        self._records[snapshot.execution_id] = snapshot
        return True


def test_failing_recovery_store_is_logged_and_never_aborts_workflow_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo = _MemoryWorkflowRepo()
    repo.save("resilient", [{"type": "step_1"}, {"type": "step_2"}], "resilient flow")

    def _broken_factory() -> RestartRecoveryService:
        raise OSError("recovery init failed")

    for stage in ("factory", "start", "checkpoint", "finish"):
        caplog.clear()
        recovery_arg = (
            _broken_factory
            if stage == "factory"
            else RestartRecoveryService(_FailingStore(stage))
        )

        service = WorkflowService(
            repo,
            LoopRunnerAdapter(),
            restart_recovery=recovery_arg,
            instance_id=f"worker-{stage}",
        )
        dispatched: list[str] = []

        with caplog.at_level(logging.WARNING, logger="sonder_runtime.application.workflows.use_cases"):
            result = service.run(
                "resilient",
                lambda action, sink=dispatched: sink.append(action["type"])
                or {"ok": True, "type": action["type"], "summary": "ok", "output": ""},
                max_iterations=1,
            )

        assert result.ok is True, f"workflow run failed when recovery failed at {stage}"
        assert dispatched == ["step_1", "step_2"]
        assert any(record.levelno >= logging.WARNING for record in caplog.records), (
            f"expected warning log when recovery failed at {stage}"
        )

    class _ExplodingRunner:
        def run(self, actions, dispatch, **options):
            raise RuntimeError("runner boom")

        def format(self, _result):
            return ""

    caplog.clear()
    failing_finish_service = WorkflowService(
        repo,
        _ExplodingRunner(),
        restart_recovery=RestartRecoveryService(_FailingStore("finish")),
        instance_id="worker-runner-boom",
    )
    with caplog.at_level(logging.WARNING, logger="sonder_runtime.application.workflows.use_cases"):
        boom_result = failing_finish_service.run("resilient", lambda _a: {"ok": True})
    assert boom_result.ok is False
    assert boom_result.error_code == "WORKFLOW_ERROR"
    assert any(record.levelno >= logging.WARNING for record in caplog.records)


class _ContendedCASStore:
    """CAS store that detects overlapping checkpoint reads from concurrent threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, WorkflowSnapshot] = {}
        self.in_flight_gets = 0
        self.max_concurrent_gets = 0
        self._overlap = threading.Event()
        self.recorded_steps: list[int] = []

    def get(self, execution_id: str) -> WorkflowSnapshot | None:
        with self._lock:
            self.in_flight_gets += 1
            self.max_concurrent_gets = max(
                self.max_concurrent_gets,
                self.in_flight_gets,
            )
            if self.in_flight_gets >= 2:
                self._overlap.set()
        self._overlap.wait(timeout=0.05)
        try:
            with self._lock:
                return self._records.get(execution_id)
        finally:
            with self._lock:
                self.in_flight_gets -= 1

    def compare_and_set(
        self,
        snapshot: WorkflowSnapshot,
        *,
        expected_revision: int,
    ) -> bool:
        with self._lock:
            current = self._records.get(snapshot.execution_id)
            actual = -1 if current is None else current.revision
            if actual != expected_revision:
                return False
            self._records[snapshot.execution_id] = snapshot
            if expected_revision >= 0 and snapshot.status is JobStatus.RUNNING:
                self.recorded_steps.append(snapshot.next_step)
            return True


def test_concurrent_runner_tracked_dispatch_serializes_step_checkpoints() -> None:
    repo = _MemoryWorkflowRepo()
    repo.save("parallel_flow", [{"type": "a"}, {"type": "b"}], "concurrent actions")

    class _ParallelRunner:
        def run(self, actions, dispatch, **options):
            with ThreadPoolExecutor(max_workers=len(actions)) as pool:
                futures = [pool.submit(dispatch, action) for action in actions]
                rows = [future.result(timeout=5.0) for future in futures]
            return {
                "ok": all(row.get("ok") is True for row in rows),
                "cancelled": False,
                "iterations": [{"iteration": 1, "ok": True, "actions": rows}],
                "stop_reason": "done",
            }

        def format(self, _result):
            return "parallel ok"

    barrier = threading.Barrier(2, timeout=5.0)
    store = _ContendedCASStore()
    recovery = RestartRecoveryService(store)
    service = WorkflowService(
        repo,
        _ParallelRunner(),
        restart_recovery=recovery,
        instance_id="worker-concurrent",
    )

    def concurrent_dispatch(action: dict) -> dict:
        barrier.wait()
        return {"ok": True, "type": action["type"], "summary": "ok", "output": ""}

    result = service.run("parallel_flow", concurrent_dispatch, max_iterations=1)
    assert result.ok is True
    execution_id = result.evidence["workflow_execution_id"]
    terminal = recovery.snapshot(execution_id)
    assert store.recorded_steps == [1, 2]
    assert store.max_concurrent_gets == 1
    assert terminal.status is JobStatus.SUCCEEDED
    assert terminal.next_step == 2
    assert terminal.revision == 3
    assert terminal.result["completed_steps"] == 2


def test_sqlite_store_writes_and_checks_schema_version_row_on_open(
    tmp_path: Path,
) -> None:
    assert SCHEMA_VERSION == 1
    assert issubclass(WorkflowRecoverySchemaError, RuntimeError)

    db_path = tmp_path / "versioned_recovery.db"
    SQLiteRestartRecoveryStore(db_path)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM workflow_restart_meta WHERE key='schema_version'"
        ).fetchone()
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
    assert row == (SCHEMA_VERSION,)
    assert user_ver == SCHEMA_VERSION

    # Re-opening a valid database succeeds.
    reopened = SQLiteRestartRecoveryStore(db_path)
    assert reopened.get("missing") is None

    # Mismatched schema_version row fails closed on open (both eager and lazy).
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE workflow_restart_meta SET value=99 WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(WorkflowRecoverySchemaError, match="schema"):
        SQLiteRestartRecoveryStore(db_path)
    lazy_store = SQLiteRestartRecoveryStore(lambda: db_path)
    with pytest.raises(WorkflowRecoverySchemaError, match="schema"):
        lazy_store.get("exec-1")

    # Restore row, then mismatch PRAGMA user_version -> also fails closed on open.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE workflow_restart_meta SET value=1 WHERE key='schema_version'")
        conn.execute("PRAGMA user_version=99")
        conn.commit()
    with pytest.raises(WorkflowRecoverySchemaError, match="schema|user_version"):
        SQLiteRestartRecoveryStore(db_path)

    # Pre-existing SQLite file without workflow_restart_meta fails closed on open.
    unversioned = tmp_path / "unversioned.db"
    with sqlite3.connect(unversioned) as conn:
        conn.execute("CREATE TABLE stray_table (id TEXT PRIMARY KEY)")
        conn.commit()
    with pytest.raises(WorkflowRecoverySchemaError, match="schema"):
        SQLiteRestartRecoveryStore(unversioned)



