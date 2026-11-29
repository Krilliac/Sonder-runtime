"""Process-tree cleanup rebuilt from durable state must carry process identity.

After a restart the pid recorded for a job may belong to an unrelated process.
Every request rebuilt from durable records (restart reconciliation, graceful
drain, the in-memory and SQLite registries) carries the recorded
``process_instance_identity`` and is marked ``from_durable_state``; the
supervisor refuses to signal such a request without an identity or when the
identity no longer matches.

Every OS touch point is a fake: the supervisor receives injected ``os``,
``subprocess`` and probe objects, so no real pid is ever probed or signalled.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import PROCESS_ALIVE, PROCESS_DEAD
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.adapters.web.lifecycle import DurableJobObservationSource
from sonder_runtime.application.jobs.durable_registry import (
    DurableJobRegistry,
    ProcessTreeCleanupReceipt,
    ProcessTreeCleanupRequest,
)
from sonder_runtime.application.operations.graceful_drain import (
    DrainStage,
    GracefulDrainCoordinator,
    GracefulDrainRequest,
)
from sonder_runtime.application.operations.startup_reconciliation import (
    RecordKind,
    StartupObservation,
    build_drain_plan,
    recorded_process_identity,
)
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus


RECORDED = "linux:4242:boot-1:starttime-777"
FOREIGN = "linux:4242:boot-1:starttime-999"
FAKE_PID = 4242


class FakeOs:
    """Records every ``killpg``; never reaches the real ``os`` module."""

    name = "posix"

    def __init__(self) -> None:
        self.killpg_calls: list[tuple[int, int]] = []

    def killpg(self, group: int, sig: int) -> None:
        self.killpg_calls.append((group, sig))


class FakeSubprocess:
    """Records every ``run``; never spawns ``taskkill``."""

    DEVNULL = object()
    SubprocessError = RuntimeError

    def __init__(self) -> None:
        self.runs: list[list[str]] = []

    def run(self, argv, **_kwargs):
        self.runs.append(list(argv))
        return SimpleNamespace(returncode=0)


class FakeProbe:
    """Scripted ``probe_process`` stand-in that records its calls."""

    def __init__(self, state: str = PROCESS_ALIVE, observed: str | None = RECORDED) -> None:
        self.state = state
        self.observed = observed
        self.calls: list[tuple[object, str | None]] = []

    def __call__(self, pid: object, expected: str | None) -> tuple[str, str | None]:
        self.calls.append((pid, expected))
        return self.state, self.observed


def _supervisor(platform: str, probe: FakeProbe | None = None):
    fake_os, fake_subprocess = FakeOs(), FakeSubprocess()
    probe = probe or FakeProbe()
    supervisor = ProcessTreeSupervisor(
        os_module=fake_os,
        signal_module=SimpleNamespace(SIGKILL=9),
        subprocess_module=fake_subprocess,
        platform_name=platform,
        process_probe=probe,
    )
    return supervisor, fake_os, fake_subprocess, probe


def _signals(fake_os: FakeOs, fake_subprocess: FakeSubprocess) -> list[object]:
    return [*fake_os.killpg_calls, *fake_subprocess.runs]


def _identity(job_id: str) -> JobIdentity:
    return JobIdentity(job_id, "process", f"op-{job_id}", f"idem-{job_id}")


def _running_job(registry, job_id: str, metadata: dict | None) -> None:
    registry.start(
        _identity(job_id), process_id=FAKE_PID, process_group_id=FAKE_PID,
        metadata=metadata,
    )
    registry.transition(job_id, JobStatus.RUNNING)


# -- supervisor ---------------------------------------------------------------

@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_durable_request_without_identity_is_refused_before_any_probe_or_signal(platform, caplog):
    supervisor, fake_os, fake_subprocess, probe = _supervisor(platform)
    request = ProcessTreeCleanupRequest(
        "job-a", FAKE_PID, FAKE_PID, reason="restart", from_durable_state=True,
    )

    with caplog.at_level("WARNING", logger="sonder_runtime.adapters.process_termination"):
        receipt = supervisor.cleanup(request)

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert receipt.requested is False and receipt.complete is False
    assert "no recorded process identity" in receipt.detail
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "job-a" in logged and str(FAKE_PID) in logged


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_durable_request_with_reused_pid_is_not_signalled(platform):
    # probe_process reports a different live instance at the recorded pid as
    # DEAD for the expected owner, with the replacement's identity.
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        platform, FakeProbe(PROCESS_DEAD, FOREIGN),
    )
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-b", FAKE_PID, FAKE_PID, reason="restart",
        process_identity=RECORDED, from_durable_state=True,
    ))

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert _signals(fake_os, fake_subprocess) == []
    assert receipt.requested is False and receipt.complete is False
    assert "original process is gone" in receipt.detail


def test_durable_request_with_matching_identity_is_cleaned_as_before_posix():
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-c", FAKE_PID, FAKE_PID, reason="restart",
        process_identity=RECORDED, from_durable_state=True,
    ))

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert fake_subprocess.runs == []
    assert receipt.requested and receipt.complete


def test_durable_request_with_matching_identity_is_cleaned_as_before_windows():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("nt")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-d", FAKE_PID, None, reason="restart",
        process_identity=RECORDED, from_durable_state=True,
    ))

    assert fake_subprocess.runs == [["taskkill", "/PID", str(FAKE_PID), "/T", "/F"]]
    assert fake_os.killpg_calls == []
    assert receipt.requested and not receipt.complete


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_live_request_without_identity_keeps_existing_behaviour(platform):
    # A live in-process handle (e.g. MCP with its Popen) cannot have had its
    # pid recycled, so the identity-optional path must be unchanged.
    supervisor, fake_os, fake_subprocess, probe = _supervisor(platform)
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "mcp-provider:4242", FAKE_PID, FAKE_PID if platform == "posix" else None,
        reason="shutdown",
    ))

    assert probe.calls == []
    if platform == "posix":
        assert fake_os.killpg_calls == [(FAKE_PID, 9)]
        assert receipt.requested and receipt.complete
    else:
        assert fake_subprocess.runs == [["taskkill", "/PID", str(FAKE_PID), "/T", "/F"]]
        assert receipt.requested and not receipt.complete


def test_from_durable_state_must_be_boolean():
    with pytest.raises(ValueError, match="from_durable_state"):
        ProcessTreeCleanupRequest("job", 1, None, from_durable_state=1)  # type: ignore[arg-type]


# -- startup reconciliation over the SQLite registry -------------------------

def test_startup_reconciliation_without_identity_sends_no_signal_and_settles_not_contained(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "no-identity", {"launch_state": "attached"})
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert report.cleanup_receipts[0].requested is False
    assert report.interrupted_job_ids == ()
    assert report.uncontained_job_ids == ("no-identity",)
    record = registry.poll("no-identity")
    assert record.status is JobStatus.INTERRUPTED
    assert record.error.startswith("orphan process tree not contained:")
    assert "cleaned" not in record.error

    # Settled once: the next restart does not plan the same cleanup again.
    again = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )
    assert again.plan.cleanup_intents == ()
    assert again.cleanup_receipts == ()
    assert _signals(fake_os, fake_subprocess) == []


def test_startup_reconciliation_with_matching_identity_is_cleaned_as_before(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "matched", {"process_instance_identity": RECORDED})
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert report.interrupted_job_ids == ("matched",)
    assert report.uncontained_job_ids == ()
    assert registry.poll("matched").status is JobStatus.INTERRUPTED
    assert registry.poll("matched").error == "orphan process tree cleaned"


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_startup_reconciliation_with_reused_pid_sends_no_signal(tmp_path, platform):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "reused", {"process_instance_identity": RECORDED})
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        platform, FakeProbe(PROCESS_DEAD, FOREIGN),
    )

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert _signals(fake_os, fake_subprocess) == []
    assert report.uncontained_job_ids == ("reused",)
    record = registry.poll("reused")
    assert record.status is JobStatus.INTERRUPTED
    assert "original process is gone" in record.error


def test_reconcile_request_carries_identity_and_durable_flag(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "carried", {"process_instance_identity": RECORDED})
    seen: list[ProcessTreeCleanupRequest] = []

    class Recorder:
        def cleanup(self, request):
            seen.append(request)
            return ProcessTreeCleanupReceipt(request.job_id, True, complete=True)

    registry.reconcile_with_cleanup(Recorder(), owner_instance_id="old", owner_alive=False)

    assert len(seen) == 1
    assert seen[0].process_identity == RECORDED
    assert seen[0].from_durable_state is True


def test_old_durable_records_without_identity_still_load_and_are_refused(tmp_path):
    # A database written before ``metadata_json`` existed: the schema upgrade
    # adds the column, and the record reads as "no recorded identity".
    database = tmp_path / "legacy.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE durable_job ("
            "job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, operation_id TEXT NOT NULL,"
            "idempotency_key TEXT NOT NULL, parent_job_id TEXT, parent_session_id TEXT,"
            "status TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL, result_json TEXT, error TEXT NOT NULL,"
            "process_id INTEGER, process_group_id INTEGER,"
            "output_next INTEGER NOT NULL DEFAULT 1,"
            "output_dropped_before INTEGER NOT NULL DEFAULT 0)"
        )
        connection.execute(
            "INSERT INTO durable_job (job_id,kind,operation_id,idempotency_key,status,"
            "revision,created_at,updated_at,error,process_id,process_group_id) "
            "VALUES ('legacy','process','op','idem','running',1,'t0','t0','',?,?)",
            (FAKE_PID, FAKE_PID),
        )
    connection.close()

    registry = SQLiteDurableJobRegistry(database)
    view = registry.view("legacy")
    assert view.process_id == FAKE_PID
    assert view.metadata == {}
    assert recorded_process_identity(view.metadata) is None

    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")
    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )
    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert report.uncontained_job_ids == ("legacy",)
    assert registry.poll("legacy").status is JobStatus.INTERRUPTED


@pytest.mark.parametrize("stored", [None, "", "   ", 1234, ["x"], {"a": 1}])
def test_unusable_recorded_identity_reads_as_absent(stored):
    assert recorded_process_identity({"process_instance_identity": stored}) is None
    assert recorded_process_identity(None) is None
    assert recorded_process_identity({"process_instance_identity": RECORDED}) == RECORDED


# -- in-memory durable registry ----------------------------------------------

def test_in_memory_registry_cleanup_request_carries_identity():
    registry = DurableJobRegistry()
    _running_job(registry, "mem", {"process_instance_identity": RECORDED})
    _running_job(registry, "mem-old", None)

    plan = registry.reconcile(owner_instance_id="old", owner_alive=False)
    requests = {
        intent.record_id: registry.cleanup_request(intent)
        for intent in plan.cleanup_intents
    }

    assert requests["mem"].process_identity == RECORDED
    assert requests["mem-old"].process_identity is None
    assert all(request.from_durable_state for request in requests.values())


# -- graceful drain -----------------------------------------------------------

def _drain_coordinator(process_tree) -> GracefulDrainCoordinator:
    class Ok:
        def stop_admission(self, _reason):
            return True

        def announce_deadline(self, _notice):
            return True

        def cancel_descendants(self, _reason):
            return True

        def settle_descendants(self, _deadline):
            return True

    ok = Ok()
    return GracefulDrainCoordinator(
        admission=ok, descendants=ok, deadline_communicator=ok,
        flush=lambda _remaining: True, cleanup=lambda _remaining: True,
        process_tree=process_tree, clock=lambda: 0.0,
    )


def _orphan(record_id: str, identity: str | None) -> StartupObservation:
    return StartupObservation(
        RecordKind.JOB, record_id, "running", owner_instance_id="old",
        owner_alive=False, process_id=FAKE_PID, process_group_id=FAKE_PID,
        process_identity=identity,
    )


def test_graceful_drain_carries_identity_through_to_the_supervisor():
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    result = _drain_coordinator(supervisor).drain(
        GracefulDrainRequest(), observations=[_orphan("drain-ok", RECORDED)],
    )

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert result.stage is DrainStage.COMPLETE
    assert result.clean


def test_graceful_drain_without_identity_refuses_and_stays_incomplete():
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    result = _drain_coordinator(supervisor).drain(
        GracefulDrainRequest(), observations=[_orphan("drain-old", None)],
    )

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert result.stage is DrainStage.INCOMPLETE
    assert not result.clean
    assert result.process_tree[0].requested is False
    assert "no recorded process identity" in result.process_tree[0].detail


def test_drain_observation_source_reads_recorded_identity(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "with-id", {"process_instance_identity": RECORDED})
    _running_job(registry, "without-id", None)

    observations = {
        item.record_id: item
        for item in DurableJobObservationSource(lambda: registry)()
    }

    assert observations["with-id"].process_identity == RECORDED
    assert observations["without-id"].process_identity is None


def test_drain_plan_intent_carries_observation_identity():
    plan = build_drain_plan([_orphan("a", RECORDED), _orphan("b", None)])
    assert [intent.process_identity for intent in plan.cleanup_intents] == [RECORDED, None]


def test_startup_observation_rejects_empty_identity():
    with pytest.raises(ValueError, match="process_identity"):
        _orphan("bad", "  ")
