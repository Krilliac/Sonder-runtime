"""Process-tree cleanup must never signal a pid that may have been reused.

After a restart the pid recorded for a job may belong to an unrelated process.
A ``ProcessTreeCleanupRequest`` therefore requires the recorded
``process_instance_identity`` (which the supervisor probes) unless its caller
asserts ``live_handle=True`` because it holds the ``Popen`` it launched.  Every
request rebuilt from durable records (restart reconciliation, graceful drain,
the in-memory and SQLite registries, a cancel of a restored job) carries the
identity and no live handle.  Unsignalled receipts carry a typed
``CleanupRefusal``: deterministic refusals settle the job as not contained,
``PROBE_UNKNOWN`` leaves it active so the next pass retries.

Every OS touch point is a fake: the supervisor receives injected ``os``,
``subprocess`` and probe objects, so no real pid is ever probed or signalled.
"""
from __future__ import annotations

import ast
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import (
    PROCESS_ALIVE, PROCESS_DEAD, PROCESS_UNKNOWN,
)
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
from sonder_runtime.adapters.web.lifecycle import DurableJobObservationSource
from sonder_runtime.application.capabilities.jobs import JobRegistryService
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.jobs.durable_registry import (
    CleanupRefusal,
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
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus


# Real fingerprint formats from ``adapters.process_liveness``:
# ``linux:<boot_id>:<starttime>`` and ``windows:<creation FILETIME>``.
BOOT_ID = "3f1c2a9e-8b7d-4e21-9a55-0c6d1e2f3a4b"
RECORDED = f"linux:{BOOT_ID}:777"
FOREIGN = f"linux:{BOOT_ID}:999"
WIN_RECORDED = "windows:133758012345678901"
WIN_FOREIGN = "windows:133758019999999999"
FAKE_PID = 4242

_RECORDED_FOR = {"posix": RECORDED, "nt": WIN_RECORDED}
_FOREIGN_FOR = {"posix": FOREIGN, "nt": WIN_FOREIGN}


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


class FakeTimer:
    """Records scheduled provider retries instead of starting threads."""

    def __init__(self, scheduled: list["FakeTimer"], delay, function, args=()):
        self.delay = delay
        self.function = function
        self.args = args
        self.daemon = False
        self.cancelled = False
        scheduled.append(self)

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        self.function(*self.args)


def _supervisor(platform: str, probe: FakeProbe | None = None):
    fake_os, fake_subprocess = FakeOs(), FakeSubprocess()
    probe = probe or FakeProbe(observed=_RECORDED_FOR[platform])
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


def _running_job(registry, job_id: str, metadata: dict | None, *, group: int | None = FAKE_PID) -> None:
    registry.start(
        _identity(job_id), process_id=FAKE_PID, process_group_id=group,
        metadata=metadata,
    )
    registry.transition(job_id, JobStatus.RUNNING)


# -- request / receipt / refusal types -----------------------------------------

def test_live_handle_must_be_boolean():
    with pytest.raises(ValueError, match="live_handle"):
        ProcessTreeCleanupRequest("job", 1, None, live_handle=1)  # type: ignore[arg-type]


def test_request_defaults_to_no_live_handle():
    assert ProcessTreeCleanupRequest("job", 1, None).live_handle is False


def test_only_probe_unknown_refusal_is_retryable():
    assert {r for r in CleanupRefusal if not r.is_deterministic} == {CleanupRefusal.PROBE_UNKNOWN}


def test_receipt_refusal_is_typed_and_only_on_unrequested_receipts():
    with pytest.raises(ValueError, match="refus"):
        ProcessTreeCleanupReceipt("job", True, refusal=CleanupRefusal.NO_PGID)
    with pytest.raises(ValueError, match="CleanupRefusal"):
        ProcessTreeCleanupReceipt("job", False, refusal="no_pgid")  # type: ignore[arg-type]


# -- supervisor ---------------------------------------------------------------

@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_request_without_identity_or_live_handle_is_refused_before_any_probe_or_signal(platform, caplog):
    supervisor, fake_os, fake_subprocess, probe = _supervisor(platform)
    request = ProcessTreeCleanupRequest("job-a", FAKE_PID, FAKE_PID, reason="restart")

    with caplog.at_level("WARNING", logger="sonder_runtime.adapters.process_termination"):
        receipt = supervisor.cleanup(request)

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert receipt.requested is False and receipt.complete is False
    assert receipt.refusal is CleanupRefusal.NO_IDENTITY
    assert "no recorded process identity" in receipt.detail
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "job-a" in logged and str(FAKE_PID) in logged


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_request_with_reused_pid_is_not_signalled(platform):
    # probe_process reports a different live instance at the recorded pid as
    # DEAD for the expected owner, with the replacement's identity.
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        platform, FakeProbe(PROCESS_DEAD, _FOREIGN_FOR[platform]),
    )
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-b", FAKE_PID, FAKE_PID, reason="restart",
        process_identity=_RECORDED_FOR[platform],
    ))

    assert probe.calls == [(FAKE_PID, _RECORDED_FOR[platform])]
    assert _signals(fake_os, fake_subprocess) == []
    assert receipt.requested is False and receipt.complete is False
    assert receipt.refusal is CleanupRefusal.IDENTITY_FOREIGN
    assert "original process is gone" in receipt.detail


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("probe_result", [
    (PROCESS_UNKNOWN, None),
    (PROCESS_ALIVE, None),  # alive, but its identity could not be read
])
def test_unreadable_identity_is_a_retryable_refusal_with_truthful_detail(platform, probe_result):
    supervisor, fake_os, fake_subprocess, probe = _supervisor(platform, FakeProbe(*probe_result))
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-u", FAKE_PID, FAKE_PID, reason="restart",
        process_identity=_RECORDED_FOR[platform],
    ))

    assert probe.calls == [(FAKE_PID, _RECORDED_FOR[platform])]
    assert _signals(fake_os, fake_subprocess) == []
    assert receipt.requested is False
    assert receipt.refusal is CleanupRefusal.PROBE_UNKNOWN
    assert not receipt.refusal.is_deterministic
    assert "could not be checked" in receipt.detail
    assert "no longer owned" not in receipt.detail


def test_matching_identity_without_process_group_is_a_no_pgid_refusal():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("posix")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-g", FAKE_PID, None, reason="restart", process_identity=RECORDED,
    ))

    assert _signals(fake_os, fake_subprocess) == []
    assert receipt.refusal is CleanupRefusal.NO_PGID


def test_unsupported_platform_is_a_typed_refusal():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("posix")
    supervisor._platform = "other"
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-o", FAKE_PID, FAKE_PID, process_identity=RECORDED,
    ))
    assert _signals(fake_os, fake_subprocess) == []
    assert receipt.refusal is CleanupRefusal.UNSUPPORTED_PLATFORM


def test_request_with_matching_identity_is_cleaned_as_before_posix():
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-c", FAKE_PID, FAKE_PID, reason="restart", process_identity=RECORDED,
    ))

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert fake_subprocess.runs == []
    assert receipt.requested and receipt.complete and receipt.refusal is None


def test_request_with_matching_identity_is_cleaned_as_before_windows():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("nt")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-d", FAKE_PID, None, reason="restart", process_identity=WIN_RECORDED,
    ))

    assert fake_subprocess.runs == [["taskkill", "/PID", str(FAKE_PID), "/T", "/F"]]
    assert fake_os.killpg_calls == []
    assert receipt.requested and not receipt.complete


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_live_handle_request_without_identity_keeps_existing_behaviour(platform):
    # A caller holding the Popen it launched cannot have had its pid
    # recycled, so the identity-optional path is unchanged for it.
    supervisor, fake_os, fake_subprocess, probe = _supervisor(platform)
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "mcp-provider:4242", FAKE_PID, FAKE_PID if platform == "posix" else None,
        reason="shutdown", live_handle=True,
    ))

    assert probe.calls == []
    if platform == "posix":
        assert fake_os.killpg_calls == [(FAKE_PID, 9)]
        assert receipt.requested and receipt.complete
    else:
        assert fake_subprocess.runs == [["taskkill", "/PID", str(FAKE_PID), "/T", "/F"]]
        assert receipt.requested and not receipt.complete


# -- cancel of a restored job (JobRegistryService.cancel_with_cleanup) ---------

def _service_with_job(tmp_path, metadata, probe: FakeProbe | None = None):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "restored", metadata)
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix", probe)
    return registry, JobRegistryService(registry, process_cleanup=supervisor), fake_os, fake_subprocess, probe


@pytest.mark.parametrize("metadata", [
    {"launch_state": "attached"},          # identity never recorded
    {"process_instance_identity": ""},     # exited before it was fingerprinted
    {"process_instance_identity": None},
])
def test_service_cancel_of_restored_job_without_identity_sends_no_signal(tmp_path, metadata):
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(tmp_path, metadata)

    result = service.cancel_with_cleanup("restored", "operator")

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert "ValueError" not in result.detail
    assert result.cleanup_completed is False
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
    assert result.detail.startswith("process tree not contained")
    assert registry.poll("restored").status is JobStatus.CANCELLED


def test_service_cancel_of_restored_job_with_foreign_identity_sends_no_signal(tmp_path):
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(
        tmp_path, {"process_instance_identity": RECORDED}, FakeProbe(PROCESS_DEAD, FOREIGN),
    )

    result = service.cancel_with_cleanup("restored", "operator")

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert _signals(fake_os, fake_subprocess) == []
    assert result.cleanup_completed is False
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.IDENTITY_FOREIGN
    assert registry.poll("restored").status is JobStatus.CANCELLED


def test_service_cancel_of_restored_job_with_matching_identity_signals(tmp_path):
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(
        tmp_path, {"process_instance_identity": RECORDED},
    )

    result = service.cancel_with_cleanup("restored", "operator")

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert result.cleanup_completed is True
    assert registry.poll("restored").status is JobStatus.CANCELLED


def test_service_cancel_with_unknown_probe_stays_requested_for_retry(tmp_path):
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(
        tmp_path, {"process_instance_identity": RECORDED}, FakeProbe(PROCESS_UNKNOWN, None),
    )

    result = service.cancel_with_cleanup("restored", "operator")

    assert _signals(fake_os, fake_subprocess) == []
    assert result.cleanup_completed is False
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.PROBE_UNKNOWN
    assert registry.poll("restored").status is JobStatus.CANCELLATION_REQUESTED


def test_service_cancel_marks_only_named_jobs_as_live(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "held", {"launch_state": "attached"})
    seen: list[ProcessTreeCleanupRequest] = []

    class Recorder:
        def cleanup(self, request):
            seen.append(request)
            return ProcessTreeCleanupReceipt(request.job_id, True, complete=True)

    service = JobRegistryService(registry, process_cleanup=Recorder())
    service.cancel_with_cleanup("held", "operator", live_handle_job_ids=("held",))
    assert seen[0].live_handle is True and seen[0].process_identity is None

    with pytest.raises(InvalidInput):
        service.cancel_with_cleanup("held", "operator", live_handle_job_ids="held")


# -- cancel through SubprocessJobProvider (the production path) ----------------

class _Process:
    pid = FAKE_PID

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def _restored_provider(tmp_path, recorded: str | None, probe: FakeProbe):
    """Start a job in one provider, then reopen it in a fresh one (a restart)."""
    database = tmp_path / "jobs.db"
    first_cleanup = SimpleNamespace(
        cleanup=lambda request: pytest.fail("the first provider must not clean up"),
    )
    first = SubprocessJobProvider(
        SQLiteDurableJobRegistry(database),
        process_cleanup=first_cleanup,
        launcher=lambda _argv, **_kwargs: _Process(),
        platform_name="posix",
        process_identity_resolver=lambda _pid: recorded,
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer([], *a, **k),
    )
    first.start(ProcessJobRequest(
        JobIdentity("restored", "process", "execute", "idem-restored"),
        ("python", "-c", "pass"),
    ))

    reopened = SQLiteDurableJobRegistry(database)
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix", probe)
    scheduled: list[FakeTimer] = []
    second = SubprocessJobProvider(
        reopened,
        process_cleanup=supervisor,
        launcher=lambda _argv, **_kwargs: pytest.fail("no launch after restart"),
        platform_name="posix",
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer(scheduled, *a, **k),
    )
    return reopened, second, fake_os, fake_subprocess, probe, scheduled


def test_provider_cancel_of_restored_job_without_identity_sends_no_signal_and_settles(tmp_path):
    registry, provider, fake_os, fake_subprocess, probe, scheduled = _restored_provider(
        tmp_path, None, FakeProbe(),
    )

    result = provider.cancel("restored", "operator stop")

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert result.cleanup_completed is False
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
    assert registry.poll("restored").status is JobStatus.CANCELLED
    # The scheduled retry finds a settled job and stops; nothing loops.
    assert len(scheduled) == 1
    scheduled[0].fire()
    assert len(scheduled) == 1
    assert _signals(fake_os, fake_subprocess) == []


def test_provider_cancel_of_restored_job_with_foreign_identity_sends_no_signal(tmp_path):
    registry, provider, fake_os, fake_subprocess, probe, _scheduled = _restored_provider(
        tmp_path, RECORDED, FakeProbe(PROCESS_DEAD, FOREIGN),
    )

    result = provider.cancel("restored", "operator stop")

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert _signals(fake_os, fake_subprocess) == []
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.IDENTITY_FOREIGN
    assert registry.poll("restored").status is JobStatus.CANCELLED


def test_provider_cancel_of_restored_job_with_matching_identity_signals(tmp_path):
    registry, provider, fake_os, fake_subprocess, probe, _scheduled = _restored_provider(
        tmp_path, RECORDED, FakeProbe(PROCESS_ALIVE, RECORDED),
    )

    result = provider.cancel("restored", "operator stop")

    assert probe.calls == [(FAKE_PID, RECORDED)]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert result.cleanup_completed is True
    assert registry.poll("restored").status is JobStatus.CANCELLED


def test_provider_cancel_of_restored_job_with_unknown_probe_retries_without_signal(tmp_path):
    registry, provider, fake_os, fake_subprocess, probe, scheduled = _restored_provider(
        tmp_path, RECORDED, FakeProbe(PROCESS_UNKNOWN, None),
    )

    result = provider.cancel("restored", "operator stop")

    assert result.cleanup_completed is False
    assert registry.poll("restored").status is JobStatus.CANCELLATION_REQUESTED
    assert len(scheduled) == 1
    scheduled[0].fire()
    assert len(probe.calls) == 2
    assert len(scheduled) == 2
    assert _signals(fake_os, fake_subprocess) == []
    assert registry.poll("restored").status is JobStatus.CANCELLATION_REQUESTED


def test_provider_cancel_with_stored_empty_identity_raises_no_value_error(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "fp-empty", {
        "process_instance_identity": "", "process_exited_before_fingerprint": "1",
    })
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")
    scheduled: list[FakeTimer] = []
    provider = SubprocessJobProvider(
        registry,
        process_cleanup=supervisor,
        launcher=lambda _argv, **_kwargs: pytest.fail("no launch"),
        platform_name="posix",
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer(scheduled, *a, **k),
    )

    result = provider.cancel("fp-empty", "operator stop")

    assert "ValueError" not in result.detail
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
    assert _signals(fake_os, fake_subprocess) == [] and probe.calls == []
    assert registry.poll("fp-empty").status is JobStatus.CANCELLED


def test_provider_cancel_with_live_handle_keeps_identity_optional_cleanup():
    seen: list[ProcessTreeCleanupRequest] = []

    class Recorder:
        def cleanup(self, request):
            seen.append(request)
            return ProcessTreeCleanupReceipt(request.job_id, True, complete=True)

    provider = SubprocessJobProvider(
        DurableJobRegistry(),
        process_cleanup=Recorder(),
        launcher=lambda _argv, **_kwargs: _Process(),
        platform_name="posix",
        process_identity_resolver=lambda _pid: None,
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer([], *a, **k),
    )
    provider.start(ProcessJobRequest(
        JobIdentity("live", "process", "execute", "idem-live"), ("python", "-c", "pass"),
    ))

    result = provider.cancel("live", "operator stop")

    assert result.cleanup_completed is True
    assert seen[0].live_handle is True and seen[0].process_identity is None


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
    assert report.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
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


def test_startup_reconciliation_with_unknown_probe_keeps_job_active_and_retries(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "unknown", {"process_instance_identity": RECORDED})
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        "posix", FakeProbe(PROCESS_UNKNOWN, None),
    )

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert _signals(fake_os, fake_subprocess) == []
    assert report.cleanup_receipts[0].refusal is CleanupRefusal.PROBE_UNKNOWN
    assert report.uncontained_job_ids == () and report.interrupted_job_ids == ()
    assert registry.poll("unknown").status is JobStatus.RUNNING

    # The next pass plans the same cleanup again and, once the probe can read
    # the identity, cleans it.
    probe.state, probe.observed = PROCESS_ALIVE, RECORDED
    again = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )
    assert [intent.record_id for intent in again.plan.cleanup_intents] == ["unknown"]
    assert fake_os.killpg_calls == [(FAKE_PID, 9)]
    assert registry.poll("unknown").status is JobStatus.INTERRUPTED


def test_startup_reconciliation_with_unclassified_refusal_keeps_job_active(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "unclassified", {"process_instance_identity": RECORDED})

    class Unclassified:
        def cleanup(self, request):
            return ProcessTreeCleanupReceipt(request.job_id, False, detail="not now")

    report = registry.reconcile_with_cleanup(
        Unclassified(), owner_instance_id="old", owner_alive=False,
    )
    assert report.uncontained_job_ids == ()
    assert registry.poll("unclassified").status is JobStatus.RUNNING


def test_startup_reconciliation_without_process_group_settles_not_contained(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "no-pgid", {"process_instance_identity": RECORDED}, group=None)
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert _signals(fake_os, fake_subprocess) == []
    assert report.cleanup_receipts[0].refusal is CleanupRefusal.NO_PGID
    assert report.uncontained_job_ids == ("no-pgid",)
    assert registry.poll("no-pgid").status is JobStatus.INTERRUPTED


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
    _running_job(registry, "reused", {"process_instance_identity": _RECORDED_FOR[platform]})
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        platform, FakeProbe(PROCESS_DEAD, _FOREIGN_FOR[platform]),
    )

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert probe.calls == [(FAKE_PID, _RECORDED_FOR[platform])]
    assert _signals(fake_os, fake_subprocess) == []
    assert report.uncontained_job_ids == ("reused",)
    record = registry.poll("reused")
    assert record.status is JobStatus.INTERRUPTED
    assert "original process is gone" in record.error


def test_reconcile_request_carries_identity_and_no_live_handle(tmp_path):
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
    assert seen[0].live_handle is False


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
    assert not any(request.live_handle for request in requests.values())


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


# -- call-site guard ------------------------------------------------------------

# Every ``ProcessTreeCleanupRequest`` construction (and every call passing
# ``live_handle``) in sonder_runtime, keyed by file and enclosing function.
#   "live":    asserts ``live_handle=True``; the caller holds the Popen it launched.
#   "durable": no live handle; the supervisor requires and probes the identity.
#   "per-job": ``live_handle`` is computed per job from handles the caller holds.
# A new or moved site fails here until someone reviews and classifies it.
REVIEWED_CLEANUP_REQUEST_SITES = {
    ("sonder_runtime/adapters/execution/process_jobs.py",
     "SubprocessJobProvider._quiesce_exited_group"): "live",
    ("sonder_runtime/adapters/mcp_subprocess.py",
     "McpSubprocessProvider._terminate_and_join"): "live",
    ("sonder_runtime/adapters/mcp_subprocess.py",
     "McpSubprocessProvider._terminate"): "live",
    ("sonder_runtime/adapters/persistence/sqlite/job_registry.py",
     "SQLiteDurableJobRegistry.reconcile_with_cleanup"): "durable",
    ("sonder_runtime/application/capabilities/jobs.py",
     "JobRegistryService.cancel_with_cleanup"): "per-job",
    ("sonder_runtime/application/jobs/durable_registry.py",
     "DurableJobRegistry.cleanup_request"): "durable",
    ("sonder_runtime/application/operations/graceful_drain.py",
     "_cleanup_request"): "durable",
}


class _CleanupRequestSites(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.sites: list[tuple[str, str]] = []
        self.aliases: list[str] = []

    def _visit_scope(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _visit_scope

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "ProcessTreeCleanupRequest" and alias.asname not in (None, alias.name):
                self.aliases.append(alias.asname)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        live = next((kw.value for kw in node.keywords if kw.arg == "live_handle"), None)
        if name == "ProcessTreeCleanupRequest" or live is not None:
            if live is None or (isinstance(live, ast.Constant) and live.value is False):
                kind = "durable"
            elif isinstance(live, ast.Constant) and live.value is True:
                kind = "live"
            else:
                kind = "per-job"
            self.sites.append((".".join(self.scope), kind))
        self.generic_visit(node)


def test_every_cleanup_request_construction_is_reviewed():
    repo = Path(__file__).resolve().parents[1]
    found: dict[tuple[str, str], str] = {}
    aliases: list[str] = []
    for path in sorted((repo / "sonder_runtime").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "ProcessTreeCleanupRequest" not in source and "live_handle" not in source:
            continue
        visitor = _CleanupRequestSites()
        visitor.visit(ast.parse(source, filename=str(path)))
        relative = path.relative_to(repo).as_posix()
        aliases.extend(f"{relative}: {alias}" for alias in visitor.aliases)
        for scope, kind in visitor.sites:
            key = (relative, scope)
            assert key not in found or found[key] == kind, key
            found[key] = kind

    assert aliases == [], "aliased ProcessTreeCleanupRequest imports hide call sites"
    assert found == REVIEWED_CLEANUP_REQUEST_SITES
