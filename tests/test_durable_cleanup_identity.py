"""Process-tree cleanup must never signal a pid that may have been reused.

After a restart the pid recorded for a job may belong to an unrelated process.
A ``ProcessTreeCleanupRequest`` therefore requires the recorded
``process_instance_identity`` (which the supervisor probes) unless its caller
asserts ``live_handle=True`` because it holds the ``Popen`` it launched.  Every
request rebuilt from durable records (restart reconciliation, graceful drain,
the in-memory and SQLite registries, a cancel of a restored job) carries the
identity and no live handle.  Every receipt carries a ``RootState`` and
unsignalled ones a typed ``CleanupRefusal``; callers act on its
``disposition``: a root that may be alive parks the job, a root proven gone
settles it as not contained, and ``RETRY`` leaves it active.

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
from sonder_runtime.application.capabilities.jobs import JobRegistryService, _not_contained_error
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.jobs.durable_registry import (
    CleanupDisposition,
    CleanupRefusal,
    DurableJobRegistry,
    ProcessTreeCleanupReceipt,
    ProcessTreeCleanupRequest,
    RootState,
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
from sonder_runtime.application.ports.jobs import (
    PROCESS_TREE_NOT_CONTAINED, JobIdentity, JobStatus, process_tree_not_contained,
)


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
    """Records every ``killpg``; never reaches the real ``os`` module.

    ``group_absent=True`` makes the signal-0 existence check report the
    process group gone (``ProcessLookupError``).
    """

    name = "posix"

    def __init__(self, *, group_absent: bool = False) -> None:
        self.killpg_calls: list[tuple[int, int]] = []
        self.group_absent = group_absent

    def killpg(self, group: int, sig: int) -> None:
        self.killpg_calls.append((group, sig))
        if sig == 0 and self.group_absent:
            raise ProcessLookupError(group)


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


def _supervisor(platform: str, probe: FakeProbe | None = None, *, group_absent: bool = False):
    fake_os, fake_subprocess = FakeOs(group_absent=group_absent), FakeSubprocess()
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


def test_live_handle_cannot_be_passed_positionally():
    # Test 17: a positional True must not silently assert a live handle.
    with pytest.raises(TypeError):
        ProcessTreeCleanupRequest(  # type: ignore[misc]
            "job", 1, None, 64, "reason", None, False, True,
        )


def test_receipt_root_state_is_typed():
    with pytest.raises(ValueError, match="RootState"):
        ProcessTreeCleanupReceipt("job", False, root_state="dead")  # type: ignore[arg-type]


_GONE = CleanupDisposition.ROOT_GONE
_PARK = CleanupDisposition.UNCONTAINABLE
_RETRY = CleanupDisposition.RETRY


@pytest.mark.parametrize(("receipt", "expected"), [
    (ProcessTreeCleanupReceipt("j", True, complete=True), CleanupDisposition.COMPLETE),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.NO_IDENTITY,
                               root_state=RootState.NOT_PROBED), _PARK),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.NO_PGID,
                               root_state=RootState.ALIVE), _PARK),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.UNSUPPORTED_PLATFORM,
                               root_state=RootState.ALIVE), _PARK),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.IDENTITY_FOREIGN,
                               root_state=RootState.FOREIGN), _GONE),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.ROOT_GONE,
                               root_state=RootState.DEAD), _GONE),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.NO_PGID,
                               root_state=RootState.DEAD), _GONE),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.NO_IDENTITY,
                               root_state=RootState.DEAD), _GONE),
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.PROBE_UNKNOWN,
                               root_state=RootState.UNKNOWN), _RETRY),
    (ProcessTreeCleanupReceipt("j", False, root_state=RootState.ALIVE), _RETRY),
    (ProcessTreeCleanupReceipt("j", True, complete=False, root_state=RootState.DEAD), _RETRY),
    # A deterministic refusal whose root state is unknown is still retried.
    (ProcessTreeCleanupReceipt("j", False, refusal=CleanupRefusal.NO_PGID,
                               root_state=RootState.UNKNOWN), _RETRY),
])
def test_disposition_table(receipt, expected):
    # Test 1: every row of the outcome model.
    assert receipt.disposition is expected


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


def _site_cases():
    """(platform, request kwargs, probe, refusal, root_state) per supervisor site."""
    cases = []
    for platform in ("posix", "nt"):
        recorded, foreign = _RECORDED_FOR[platform], _FOREIGN_FOR[platform]
        cases += [
            pytest.param(platform, {}, FakeProbe(PROCESS_ALIVE, recorded),
                         CleanupRefusal.NO_IDENTITY, RootState.NOT_PROBED,
                         id=f"{platform}-up-front-refusal"),
            pytest.param(platform, {"process_identity": recorded}, FakeProbe(PROCESS_DEAD, foreign),
                         CleanupRefusal.IDENTITY_FOREIGN, RootState.FOREIGN,
                         id=f"{platform}-foreign"),
            pytest.param(platform, {"process_identity": recorded}, FakeProbe(PROCESS_UNKNOWN, None),
                         CleanupRefusal.PROBE_UNKNOWN, RootState.UNKNOWN,
                         id=f"{platform}-unknown"),
            pytest.param(platform, {"process_identity": recorded}, FakeProbe(PROCESS_ALIVE, None),
                         CleanupRefusal.PROBE_UNKNOWN, RootState.UNKNOWN,
                         id=f"{platform}-alive-unreadable"),
            pytest.param(platform, {"live_handle": True}, FakeProbe(PROCESS_ALIVE, recorded),
                         None, RootState.NOT_PROBED,
                         id=f"{platform}-live-handle-not-probed"),
            pytest.param(platform, {"process_identity": recorded}, FakeProbe(PROCESS_ALIVE, recorded),
                         None, RootState.ALIVE,
                         id=f"{platform}-probed-alive-signalled"),
        ]
    cases += [
        pytest.param("nt", {"process_identity": WIN_RECORDED}, FakeProbe(PROCESS_DEAD, None),
                     CleanupRefusal.ROOT_GONE, RootState.DEAD, id="nt-probe-dead"),
        pytest.param("nt", {"process_identity": WIN_RECORDED}, FakeProbe(PROCESS_DEAD, WIN_RECORDED),
                     CleanupRefusal.ROOT_GONE, RootState.DEAD, id="nt-probe-dead-same-identity"),
        pytest.param("posix", {"process_identity": RECORDED, "group": None},
                     FakeProbe(PROCESS_ALIVE, RECORDED),
                     CleanupRefusal.NO_PGID, RootState.ALIVE, id="posix-no-pgid-after-alive"),
        pytest.param("other", {"process_identity": RECORDED}, FakeProbe(PROCESS_ALIVE, RECORDED),
                     CleanupRefusal.UNSUPPORTED_PLATFORM, RootState.ALIVE,
                     id="unsupported-after-alive"),
        pytest.param("posix", {"process_identity": RECORDED}, FakeProbe(PROCESS_DEAD, None),
                     None, RootState.DEAD, id="posix-probe-dead-confirm-group"),
        pytest.param("posix", {"process_identity": RECORDED, "root_exited": True, "live_handle": True},
                     FakeProbe(PROCESS_ALIVE, RECORDED),
                     None, RootState.ALIVE, id="posix-root-exited-but-alive-fallthrough"),
        pytest.param("posix", {"root_exited": True, "live_handle": True, "group": 77},
                     FakeProbe(PROCESS_ALIVE, RECORDED),
                     CleanupRefusal.NO_PGID, RootState.DEAD, id="posix-exited-group-not-root-owned"),
    ]
    return cases


@pytest.mark.parametrize(("platform", "kwargs", "probe", "refusal", "root_state"), _site_cases())
def test_supervisor_sets_root_state_at_every_site(platform, kwargs, probe, refusal, root_state):
    # Test 2: the root_state and refusal each supervisor site reports.
    kwargs = dict(kwargs)
    group = kwargs.pop("group", FAKE_PID)
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        "posix" if platform == "other" else platform, probe,
    )
    supervisor._platform = platform
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-s", FAKE_PID, group, reason="restart", **kwargs,
    ))
    assert receipt.refusal is refusal
    assert receipt.root_state is root_state


def test_windows_exited_root_with_live_handle_is_never_signalled():
    # Test 3: the root was reaped; on Windows there is no group to check, and
    # the pid may already be reused, so neither taskkill nor a probe runs.
    supervisor, fake_os, fake_subprocess, probe = _supervisor("nt")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-x", FAKE_PID, None, reason="root exited", root_exited=True, live_handle=True,
    ))
    assert fake_subprocess.runs == [] and fake_os.killpg_calls == []
    assert probe.calls == []
    assert receipt.requested is False
    assert receipt.refusal is CleanupRefusal.ROOT_GONE
    assert receipt.root_state is RootState.DEAD
    assert receipt.disposition is CleanupDisposition.ROOT_GONE


def test_posix_exited_root_without_identity_only_checks_the_group():
    # Test 4: the group is still alive but no identity proves it is ours.
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")
    receipt = supervisor.cleanup(ProcessTreeCleanupRequest(
        "job-y", FAKE_PID, FAKE_PID, reason="root exited", root_exited=True, live_handle=True,
    ))
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]
    assert fake_subprocess.runs == [] and probe.calls == []
    assert receipt.refusal is CleanupRefusal.NO_IDENTITY
    assert receipt.root_state is RootState.DEAD
    assert receipt.disposition is CleanupDisposition.ROOT_GONE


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

def _service_with_job(
    tmp_path, metadata, probe: FakeProbe | None = None, *,
    platform: str = "posix", group: int | None = FAKE_PID,
):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "restored", metadata, group=group)
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        "posix" if platform == "other" else platform, probe,
    )
    supervisor._platform = platform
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
    assert result.uncontained is True
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
    assert result.detail.startswith("process tree not contained")
    # The root may still be alive: parked, not cancelled.
    record = registry.poll("restored")
    assert record.status is JobStatus.CANCELLATION_REQUESTED
    assert process_tree_not_contained(record)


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


_PARKED_CASES = [
    pytest.param({"process_instance_identity": RECORDED}, FakeProbe(PROCESS_ALIVE, RECORDED),
                 "posix", None, CleanupRefusal.NO_PGID, id="alive-matching-no-pgid"),
    pytest.param({"process_instance_identity": RECORDED}, FakeProbe(PROCESS_ALIVE, RECORDED),
                 "other", FAKE_PID, CleanupRefusal.UNSUPPORTED_PLATFORM, id="unsupported-platform"),
    pytest.param({"launch_state": "attached"}, FakeProbe(),
                 "posix", FAKE_PID, CleanupRefusal.NO_IDENTITY, id="no-identity"),
]


@pytest.mark.parametrize(("metadata", "probe", "platform", "group", "refusal"), _PARKED_CASES)
def test_service_cancel_parks_a_root_that_may_be_alive(tmp_path, metadata, probe, platform, group, refusal):
    # Tests 5 and 6: no signal, the job stays cancellation-requested with the
    # marker, it cannot be claimed, and a repeat cancel changes nothing.
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(
        tmp_path, metadata, probe, platform=platform, group=group,
    )

    result = service.cancel_with_cleanup("restored", "operator")

    assert _signals(fake_os, fake_subprocess) == []
    assert result.cleanup_completed is False
    assert result.uncontained is True
    assert result.cleanup_receipts[0].refusal is refusal
    record = registry.poll("restored")
    assert record.status is JobStatus.CANCELLATION_REQUESTED
    assert record.error == f"operator; {PROCESS_TREE_NOT_CONTAINED}: restored: {refusal.value}"
    assert registry.claim("restored", "worker") is None

    again = service.cancel_with_cleanup("restored", record.error)
    assert again.uncontained is True
    after = registry.poll("restored")
    assert after.revision == record.revision
    assert after.error == record.error
    assert _signals(fake_os, fake_subprocess) == []


@pytest.mark.parametrize(("platform", "probe"), [
    pytest.param("posix", FakeProbe(PROCESS_DEAD, FOREIGN), id="posix-foreign"),
    pytest.param("nt", FakeProbe(PROCESS_DEAD, WIN_FOREIGN), id="nt-foreign"),
    pytest.param("nt", FakeProbe(PROCESS_DEAD, None), id="nt-dead"),
])
def test_service_cancel_settles_a_root_proven_gone(tmp_path, platform, probe):
    # Test 7: the root is gone, so the job is cancelled, but its tree is not
    # proven contained.
    registry, service, fake_os, fake_subprocess, probe = _service_with_job(
        tmp_path, {"process_instance_identity": _RECORDED_FOR[platform]}, probe,
        platform=platform,
    )

    result = service.cancel_with_cleanup("restored", "operator")

    assert _signals(fake_os, fake_subprocess) == []
    assert result.cleanup_completed is False
    assert result.uncontained is True
    record = registry.poll("restored")
    assert record.status is JobStatus.CANCELLED
    assert process_tree_not_contained(record)
    assert record.error.startswith(f"operator; {PROCESS_TREE_NOT_CONTAINED}: restored: ")


@pytest.mark.parametrize("receipt_kwargs", [
    pytest.param({"refusal": CleanupRefusal.NO_IDENTITY, "root_state": RootState.DEAD}, id="root-gone"),
    pytest.param({"refusal": CleanupRefusal.NO_PGID, "root_state": RootState.ALIVE}, id="uncontainable"),
])
def test_service_cancel_with_live_handle_always_retries_an_incomplete_receipt(tmp_path, receipt_kwargs):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "held", {"launch_state": "attached"})

    class Refusing:
        def cleanup(self, request):
            return ProcessTreeCleanupReceipt(request.job_id, False, **receipt_kwargs)

    service = JobRegistryService(registry, process_cleanup=Refusing())
    result = service.cancel_with_cleanup("held", "operator", live_handle_job_ids=("held",))

    assert result.uncontained is False and result.cleanup_completed is False
    record = registry.poll("held")
    assert record.status is JobStatus.CANCELLATION_REQUESTED
    assert not process_tree_not_contained(record)


def test_not_contained_error_strips_marker_and_clips_only_the_reason():
    # Retries pass the stored error back as the reason.
    long_reason = "r" * 500 + f"; {PROCESS_TREE_NOT_CONTAINED}: earlier: no_identity"

    error = _not_contained_error(long_reason, ["restored: no_identity", "child: no_pgid"])

    assert error == (
        "r" * 200 + f"; {PROCESS_TREE_NOT_CONTAINED}: restored: no_identity; child: no_pgid"
    )
    assert error.count(PROCESS_TREE_NOT_CONTAINED) == 1

    short = _not_contained_error(
        f"operator; {PROCESS_TREE_NOT_CONTAINED}: earlier: no_identity", ["restored: no_pgid"],
    )
    assert short == f"operator; {PROCESS_TREE_NOT_CONTAINED}: restored: no_pgid"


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
    """Popen double with an explicit ``returncode`` (None until reaped)."""

    pid = FAKE_PID

    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self):
        pass


def _reopen(database, supervisor, scheduled: list) -> SubprocessJobProvider:
    """A provider over an existing database, as after a restart."""
    return SubprocessJobProvider(
        SQLiteDurableJobRegistry(database),
        process_cleanup=supervisor,
        launcher=lambda _argv, **_kwargs: pytest.fail("no launch after restart"),
        platform_name="posix",
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer(scheduled, *a, **k),
    )


def _restored_provider(
    tmp_path, recorded: str | None, probe: FakeProbe, *,
    deadline_seconds: int | None = None, returncode: int | None = None,
):
    """Start a job in one provider, then reopen it in a fresh one (a restart)."""
    database = tmp_path / "jobs.db"
    first_cleanup = SimpleNamespace(
        cleanup=lambda request: pytest.fail("the first provider must not clean up"),
    )
    first = SubprocessJobProvider(
        SQLiteDurableJobRegistry(database),
        process_cleanup=first_cleanup,
        launcher=lambda _argv, **_kwargs: _Process(returncode),
        platform_name="posix",
        process_identity_resolver=lambda _pid: recorded,
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer([], *a, **k),
    )
    first.start(ProcessJobRequest(
        JobIdentity("restored", "process", "execute", "idem-restored"),
        ("python", "-c", "pass"),
        deadline_seconds=deadline_seconds,
    ))

    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix", probe)
    scheduled: list[FakeTimer] = []
    second = _reopen(database, supervisor, scheduled)
    return second._registry, second, fake_os, fake_subprocess, probe, scheduled


def test_provider_cancel_of_restored_job_without_identity_sends_no_signal_and_settles(tmp_path):
    registry, provider, fake_os, fake_subprocess, probe, scheduled = _restored_provider(
        tmp_path, None, FakeProbe(),
    )

    result = provider.cancel("restored", "operator stop")

    assert _signals(fake_os, fake_subprocess) == []
    assert probe.calls == []
    assert result.cleanup_completed is False
    assert result.uncontained is True
    assert result.cleanup_receipts[0].refusal is CleanupRefusal.NO_IDENTITY
    # Parked: the root may be alive, so no retry timer loops on it.
    assert registry.poll("restored").status is JobStatus.CANCELLATION_REQUESTED
    assert scheduled == []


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
    assert registry.poll("fp-empty").status is JobStatus.CANCELLATION_REQUESTED
    assert result.uncontained is True and scheduled == []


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


class _Recording:
    """Delegates to a fake-driven supervisor and keeps every request."""

    def __init__(self, supervisor) -> None:
        self.supervisor = supervisor
        self.requests: list[ProcessTreeCleanupRequest] = []

    def cleanup(self, request):
        self.requests.append(request)
        return self.supervisor.cleanup(request)


def _owning_provider(
    tmp_path, *, platform: str = "posix", returncode: int | None = 0,
    group_absent: bool = False, deadline_seconds: int | None = None,
):
    """A provider holding the handle of the job it launched (no identity)."""
    supervisor, fake_os, fake_subprocess, probe = _supervisor(
        platform, group_absent=group_absent,
    )
    recording = _Recording(supervisor)
    scheduled: list[FakeTimer] = []
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    provider = SubprocessJobProvider(
        registry,
        process_cleanup=recording,
        launcher=lambda _argv, **_kwargs: _Process(returncode),
        platform_name=platform,
        process_identity_resolver=lambda _pid: None,
        memory_limiter=SimpleNamespace(apply=lambda *_a: None),
        timer_factory=lambda *a, **k: FakeTimer(scheduled, *a, **k),
    )
    provider.start(ProcessJobRequest(
        JobIdentity("owned", "process", "execute", "idem-owned"),
        ("python", "-c", "pass"),
        deadline_seconds=deadline_seconds,
    ))
    return registry, provider, recording, fake_os, fake_subprocess, probe, scheduled


def test_provider_cancel_with_unreaped_handle_asserts_a_live_handle(tmp_path):
    # Test 10.
    registry, provider, recording, *_rest = _owning_provider(tmp_path, returncode=None)

    provider.cancel("owned", "operator stop")

    assert recording.requests[0].live_handle is True
    assert recording.requests[0].root_exited is False


def test_provider_cancel_with_reaped_handle_and_absent_group_completes(tmp_path):
    # Test 11.
    registry, provider, recording, fake_os, fake_subprocess, probe, scheduled = _owning_provider(
        tmp_path, group_absent=True,
    )

    result = provider.cancel("owned", "operator stop")

    assert recording.requests[0].root_exited is True
    assert recording.requests[0].live_handle is True
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]
    assert result.cleanup_completed is True
    assert registry.poll("owned").status is JobStatus.CANCELLED
    assert "owned" not in provider._processes


def test_provider_cancel_with_reaped_handle_and_live_group_settles_without_signal(tmp_path):
    # Test 12: the root is reaped, its group is still alive and no identity
    # proves the group is ours, so it is never SIGKILLed.
    registry, provider, recording, fake_os, fake_subprocess, probe, scheduled = _owning_provider(
        tmp_path, deadline_seconds=60,
    )
    assert len(scheduled) == 1  # the hard-deadline timer from start
    stale = scheduled[0]

    result = provider.cancel("owned", "operator stop")

    assert fake_os.killpg_calls == [(FAKE_PID, 0)]
    assert fake_subprocess.runs == []
    record = registry.poll("owned")
    assert record.status is JobStatus.CANCELLED
    assert process_tree_not_contained(record)
    assert result.cleanup_completed is False and result.uncontained is True
    assert provider._owns_cleanup_resources("owned") is False
    assert len(scheduled) == 1 and stale.cancelled
    stale.fire()
    assert len(scheduled) == 1
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]


def test_provider_cancel_with_reaped_handle_on_windows_settles_without_taskkill(tmp_path):
    # Test 13.
    registry, provider, recording, fake_os, fake_subprocess, probe, scheduled = _owning_provider(
        tmp_path, platform="nt",
    )

    result = provider.cancel("owned", "operator stop")

    assert recording.requests[0].root_exited is True
    assert fake_subprocess.runs == [] and fake_os.killpg_calls == [] and probe.calls == []
    assert registry.poll("owned").status is JobStatus.CANCELLED
    assert result.uncontained is True
    assert provider._owns_cleanup_resources("owned") is False
    assert scheduled == []


def test_parked_restored_job_stays_requested_across_another_restart(tmp_path):
    # Test 14: an exited-before-fingerprint job (identity "") with a deadline.
    registry, provider, fake_os, fake_subprocess, probe, scheduled = _restored_provider(
        tmp_path, None, FakeProbe(), deadline_seconds=60, returncode=0,
    )
    assert registry.view("restored").metadata.get("hard_deadline_at")

    result = provider.cancel("restored", "operator stop")

    assert result.uncontained is True
    assert registry.poll("restored").status is JobStatus.CANCELLATION_REQUESTED
    assert scheduled == []

    again: list[FakeTimer] = []
    fresh = _reopen(tmp_path / "jobs.db", _supervisor("posix")[0], again)
    record = fresh._registry.poll("restored")
    assert record.status is JobStatus.CANCELLATION_REQUESTED
    assert process_tree_not_contained(record)
    assert again == []
    assert _signals(fake_os, fake_subprocess) == []


def test_wait_on_settled_job_with_reaped_handle_and_live_group_schedules_nothing(tmp_path):
    # Test 15.
    registry, provider, recording, fake_os, fake_subprocess, probe, scheduled = _owning_provider(
        tmp_path,
    )
    registry.request_cancellation("owned", reason="operator")
    registry.cancel("owned", reason="operator")

    waited = provider.wait("owned", timeout=0)

    assert waited.record.status is JobStatus.CANCELLED
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]
    assert scheduled == []
    assert "owned" not in provider._processes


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


def test_startup_reconciliation_with_alive_root_and_no_process_group_stays_active(tmp_path, caplog):
    # Test 8: the probe confirmed the root alive, so it is not settled as gone.
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "no-pgid", {"process_instance_identity": RECORDED}, group=None)
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix")

    with caplog.at_level("WARNING", logger="sonder_runtime.adapters.persistence.sqlite.job_registry"):
        report = registry.reconcile_with_cleanup(
            supervisor, owner_instance_id="old", owner_alive=False,
        )

    assert _signals(fake_os, fake_subprocess) == []
    assert report.cleanup_receipts[0].refusal is CleanupRefusal.NO_PGID
    assert report.cleanup_receipts[0].root_state is RootState.ALIVE
    assert report.uncontained_job_ids == () and report.interrupted_job_ids == ()
    assert registry.poll("no-pgid").status is JobStatus.RUNNING
    assert "no-pgid" in " ".join(record.getMessage() for record in caplog.records)

    again = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )
    assert [intent.record_id for intent in again.plan.cleanup_intents] == ["no-pgid"]
    assert _signals(fake_os, fake_subprocess) == []


def test_startup_reconciliation_with_windows_dead_root_settles_not_contained(tmp_path):
    # Test 9.
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "nt-dead", {"process_instance_identity": WIN_RECORDED}, group=None)
    supervisor, fake_os, fake_subprocess, probe = _supervisor("nt", FakeProbe(PROCESS_DEAD, None))

    report = registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False,
    )

    assert _signals(fake_os, fake_subprocess) == []
    assert report.uncontained_job_ids == ("nt-dead",)
    record = registry.poll("nt-dead")
    assert record.status is JobStatus.INTERRUPTED
    assert process_tree_not_contained(record)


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

# Every ``ProcessTreeCleanupRequest`` construction, and every call passing
# ``live_handle`` or ``root_exited``, in sonder_runtime, keyed by file and
# enclosing function.  Each such call contributes one kind for ``live_handle``
# and one for ``root_exited``, classified the same way:
#   "live":    the keyword is the constant True (for ``live_handle``: the
#              caller holds the Popen it launched);
#   "durable": the keyword is absent or the constant False (for
#              ``live_handle``: the supervisor requires and probes the
#              identity);
#   "per-job": the value is computed per job from handles the caller holds.
# The value is the sorted tuple of every kind found under the key.  A new or
# moved site fails here until someone reviews and classifies it.
REVIEWED_CLEANUP_REQUEST_SITES = {
    ("sonder_runtime/adapters/execution/process_jobs.py",
     "SubprocessJobProvider._exited_group_outcome"): ("durable", "live", "live"),
    ("sonder_runtime/adapters/mcp_subprocess.py",
     "McpSubprocessProvider._terminate_and_join"): ("durable", "durable", "live"),
    ("sonder_runtime/adapters/mcp_subprocess.py",
     "McpSubprocessProvider._terminate"): ("durable", "durable", "live"),
    ("sonder_runtime/adapters/persistence/sqlite/job_registry.py",
     "SQLiteDurableJobRegistry._blanket_cleanup"): ("durable", "per-job", "per-job"),
    ("sonder_runtime/adapters/persistence/sqlite/job_registry.py",
     "SQLiteDurableJobRegistry._proof_cleanup"): ("durable", "per-job", "per-job"),
    ("sonder_runtime/application/capabilities/jobs.py",
     "JobRegistryService.cancel_with_cleanup"): ("durable", "per-job", "per-job"),
    ("sonder_runtime/application/jobs/durable_registry.py",
     "DurableJobRegistry.cleanup_request"): ("durable", "durable", "durable"),
    ("sonder_runtime/application/operations/graceful_drain.py",
     "_cleanup_request"): ("durable", "durable", "durable"),
}

_CLASSIFIED_KEYWORDS = ("live_handle", "root_exited", "signal_survivors")
_REQUEST = "ProcessTreeCleanupRequest"


def _keyword_kind(value) -> str:
    if value is None or (isinstance(value, ast.Constant) and value.value is False):
        return "durable"
    if isinstance(value, ast.Constant) and value.value is True:
        return "live"
    return "per-job"


def _annotation_nodes(tree: ast.AST) -> set[int]:
    """ids of every node inside a type annotation or a typing subscript."""
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            roots.extend(a.annotation for a in (
                *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                *(x for x in (node.args.vararg, node.args.kwarg) if x is not None),
            ) if a.annotation is not None)
            if node.returns is not None:
                roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        elif isinstance(node, ast.Subscript):
            roots.append(node.slice)
    return {id(child) for root in roots for child in ast.walk(root)}


class _CleanupRequestSites(ast.NodeVisitor):
    def __init__(self, tree: ast.AST) -> None:
        self.scope: list[str] = []
        self.sites: list[tuple[str, str]] = []
        self.aliases: list[str] = []
        self.violations: list[str] = []
        self._allowed: set[int] = _annotation_nodes(tree)

    def _where(self, node) -> str:
        return f"{'.'.join(self.scope) or '<module>'}:{getattr(node, 'lineno', '?')}"

    def _visit_scope(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _visit_scope

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == _REQUEST and alias.asname not in (None, alias.name):
                self.aliases.append(alias.asname)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg in _CLASSIFIED_KEYWORDS}
        if name == _REQUEST or keywords:
            if any(kw.arg is None for kw in node.keywords):
                self.violations.append(f"** keywords hide the classification at {self._where(node)}")
            for keyword in _CLASSIFIED_KEYWORDS:
                self.sites.append((".".join(self.scope), _keyword_kind(keywords.get(keyword))))
        if name == _REQUEST:
            self._allowed.add(id(func))
        if isinstance(func, ast.Name) and func.id == "isinstance" and len(node.args) == 2:
            self._allowed.update(id(child) for child in ast.walk(node.args[1]))
        self.generic_visit(node)

    def _reference(self, node, name: str) -> None:
        if name == _REQUEST and id(node) not in self._allowed:
            self.violations.append(f"{_REQUEST} referenced outside a call at {self._where(node)}")

    def visit_Name(self, node: ast.Name) -> None:
        self._reference(node, node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._reference(node, node.attr)
        self.generic_visit(node)


def _scan_cleanup_request_sites(source: str, filename: str = "<test>"):
    tree = ast.parse(source, filename=filename)
    visitor = _CleanupRequestSites(tree)
    visitor.visit(tree)
    found: dict[str, list[str]] = {}
    for scope, kind in visitor.sites:
        found.setdefault(scope, []).append(kind)
    return {scope: tuple(sorted(kinds)) for scope, kinds in found.items()}, visitor.aliases, visitor.violations


def test_every_cleanup_request_construction_is_reviewed():
    repo = Path(__file__).resolve().parents[1]
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    aliases: list[str] = []
    violations: list[str] = []
    for path in sorted((repo / "sonder_runtime").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not any(token in source for token in (_REQUEST, *_CLASSIFIED_KEYWORDS)):
            continue
        relative = path.relative_to(repo).as_posix()
        sites, file_aliases, file_violations = _scan_cleanup_request_sites(source, str(path))
        aliases.extend(f"{relative}: {alias}" for alias in file_aliases)
        violations.extend(f"{relative}: {item}" for item in file_violations)
        for scope, kinds in sites.items():
            found[(relative, scope)] = kinds

    assert aliases == [], "aliased ProcessTreeCleanupRequest imports hide call sites"
    assert violations == []
    assert found == REVIEWED_CLEANUP_REQUEST_SITES


@pytest.mark.parametrize(("source", "problem"), [
    ("ProcessTreeCleanupRequest('j', 1, None, **options)\n", "** keywords"),
    ("factory = ProcessTreeCleanupRequest\n", "referenced outside a call"),
    ("partial(ProcessTreeCleanupRequest, live_handle=True)\n", "referenced outside a call"),
    ("replace(request, **changes, root_exited=True)\n", "** keywords"),
])
def test_cleanup_request_guard_rejects_hidden_sites(source, problem):
    _sites, _aliases, violations = _scan_cleanup_request_sites(source)
    assert any(problem in item for item in violations), violations


def test_cleanup_request_guard_accepts_calls_imports_isinstance_and_annotations():
    source = (
        "from x import ProcessTreeCleanupRequest\n"
        "Factory = Callable[[str], ProcessTreeCleanupRequest | None]\n"
        "def f(request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupRequest:\n"
        "    assert isinstance(request, ProcessTreeCleanupRequest)\n"
        "    return ProcessTreeCleanupRequest('j', 1, None, root_exited=flag)\n"
    )
    sites, _aliases, violations = _scan_cleanup_request_sites(source)
    assert violations == []
    assert sites == {"f": ("durable", "durable", "per-job")}


# -- merge regressions: exited roots with no recorded identity -------------------
#
# Proof-mode startup recovery sends ``root_exited=True, signal_survivors=False``
# for an exited root whose identity was never recorded.  Such a request can never
# signal, so the supervisor must still run the signal-0 group-absence probe
# instead of refusing it for the missing identity.

def _exited_request(**overrides) -> ProcessTreeCleanupRequest:
    values = dict(
        job_id="noid", process_id=FAKE_PID, process_group_id=FAKE_PID,
        process_identity=None, root_exited=True, signal_survivors=False,
    )
    values.update(overrides)
    return ProcessTreeCleanupRequest(**values)


def test_identityless_exited_root_with_absent_group_is_proven_without_signalling():
    supervisor, fake_os, fake_subprocess, probe = _supervisor("posix", group_absent=True)

    receipt = supervisor.cleanup(_exited_request())

    assert receipt.complete is True and receipt.refusal is None
    assert receipt.root_state is RootState.DEAD
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]
    assert fake_subprocess.runs == [] and probe.calls == []


def test_identityless_exited_root_with_live_group_is_reported_never_signalled():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("posix", group_absent=False)

    receipt = supervisor.cleanup(_exited_request())

    assert receipt.complete is False and receipt.requested is False
    assert receipt.disposition is CleanupDisposition.RETRY
    assert fake_os.killpg_calls == [(FAKE_PID, 0)]  # signal 0 only, never SIGKILL
    assert fake_subprocess.runs == []


def test_identityless_exited_root_that_may_signal_is_still_refused():
    supervisor, fake_os, fake_subprocess, _probe = _supervisor("posix", group_absent=True)

    receipt = supervisor.cleanup(_exited_request(signal_survivors=True))

    assert receipt.refusal is CleanupRefusal.NO_IDENTITY
    assert _signals(fake_os, fake_subprocess) == []


@pytest.mark.skipif(__import__("os").name != "posix", reason="process groups are POSIX-only")
@pytest.mark.parametrize("cancel", [False, True])
def test_registry_settles_identityless_exited_root_with_absent_group(tmp_path, cancel):
    from tests import test_job_startup_recovery as startup

    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    registry.start(startup._identity("noid"), metadata=startup._dead_owner())
    registry.transition("noid", JobStatus.RUNNING)
    if cancel:
        registry.transition("noid", JobStatus.CANCELLATION_REQUESTED)
    pid = startup._dead_pid()
    startup._attach(
        registry, "noid", process_id=pid, process_group_id=pid,
        process_instance_identity="", process_exited_before_fingerprint="1",
    )
    supervisor, fake_os, _subprocess, _probe = _supervisor("posix", group_absent=True)

    registry.reconcile_with_cleanup(supervisor)

    record = registry.poll("noid")
    assert record.status is (JobStatus.CANCELLED if cancel else JobStatus.INTERRUPTED)
    assert registry.view("noid").metadata["recovery_outcome"]["tree_proof"] == "process-group"
    assert fake_os.killpg_calls == [(pid, 0)]


# -- blanket-mode cleanup markers -----------------------------------------------

class _ScriptedSupervisor:
    """Records requests and answers each with the next scripted receipt factory."""

    def __init__(self, *factories) -> None:
        self.factories = list(factories)
        self.requests: list[ProcessTreeCleanupRequest] = []

    def cleanup(self, request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupReceipt:
        self.requests.append(request)
        return self.factories.pop(0)(request)


def _refused(request):
    return ProcessTreeCleanupReceipt(
        request.job_id, False, complete=False, detail="refused",
        refusal=CleanupRefusal.PROBE_UNKNOWN, root_state=RootState.UNKNOWN,
    )


def _requested_incomplete(request):
    return ProcessTreeCleanupReceipt(request.job_id, True, complete=False, detail="requested")


def _root_gone(request):
    return ProcessTreeCleanupReceipt(
        request.job_id, False, complete=False, detail="root gone",
        refusal=CleanupRefusal.ROOT_GONE, root_state=RootState.DEAD,
    )


def _blanket(registry, supervisor, probe):
    return registry.reconcile_with_cleanup(
        supervisor, owner_instance_id="old", owner_alive=False, process_probe=probe,
    )


def test_blanket_refused_receipt_writes_no_marker_and_is_retried(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "refused", {"process_instance_identity": RECORDED})
    supervisor = _ScriptedSupervisor(_refused, _refused)
    probe = FakeProbe(PROCESS_ALIVE, RECORDED)

    _blanket(registry, supervisor, probe)
    assert "recovery_cleanup_identity" not in (registry.view("refused").metadata or {})
    _blanket(registry, supervisor, probe)

    assert len(supervisor.requests) == 2
    assert all(not r.root_exited and r.signal_survivors for r in supervisor.requests)
    assert registry.poll("refused").status is JobStatus.RUNNING


def test_blanket_requested_receipt_writes_marker(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "asked", {"process_instance_identity": RECORDED})
    supervisor = _ScriptedSupervisor(_requested_incomplete)

    _blanket(registry, supervisor, FakeProbe(PROCESS_ALIVE, RECORDED))

    assert registry.view("asked").metadata["recovery_cleanup_identity"] == RECORDED


def test_blanket_marked_identity_that_died_is_settled_without_resignalling(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    _running_job(registry, "died", {"process_instance_identity": RECORDED})
    supervisor = _ScriptedSupervisor(_requested_incomplete, _root_gone)

    _blanket(registry, supervisor, FakeProbe(PROCESS_ALIVE, RECORDED))
    assert registry.poll("died").status is JobStatus.RUNNING
    report = _blanket(registry, supervisor, FakeProbe(PROCESS_DEAD, None))

    second = supervisor.requests[1]
    assert second.root_exited is True and second.signal_survivors is False
    assert registry.poll("died").status is JobStatus.INTERRUPTED
    assert report.uncontained_job_ids == ("died",)
