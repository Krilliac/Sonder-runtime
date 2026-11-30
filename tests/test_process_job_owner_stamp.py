"""The provider's owner stamp, and deadline timers versus recovery settlement."""
from __future__ import annotations

import os
import platform
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_liveness import process_identity
from sonder_runtime.application.execution.process_jobs import ProcessJobRequest
from sonder_runtime.application.jobs.durable_registry import (
    DurableJobRegistry,
    ProcessTreeCleanupReceipt,
)
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus

E3 = "owner process exited; root process is gone, descendant absence is unproven on this platform"


class _Process:
    pid = 77

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        return None


class _Cleanup:
    def __init__(self) -> None:
        self.requests = []

    def cleanup(self, request):
        self.requests.append(request)
        return ProcessTreeCleanupReceipt(request.job_id, True, complete=False, detail="recorded")


class _MemoryLimiter:
    def apply(self, process, limit_bytes):
        raise AssertionError("no memory limit was requested")


class _Timer:
    created: list["_Timer"] = []

    def __init__(self, delay, callback, args=()):
        self.delay = delay
        self.callback = callback
        self.args = args
        self.daemon = False
        _Timer.created.append(self)

    def start(self):
        return None

    def cancel(self):
        return None


def _own_pidns() -> str:
    if sys.platform.startswith("linux"):
        return os.readlink("/proc/self/ns/pid")
    return ""


def _dead_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(timeout=30)
    return finished.pid


def _stale(identity: str) -> str:
    head, _, tail = identity.rpartition(":")
    return f"{head}:{int(tail) + 1}" if tail.isdigit() else identity + "0"


# 17
def test_start_stamps_this_process_as_owner_and_stays_pending():
    registry = DurableJobRegistry()
    provider = SubprocessJobProvider(
        registry, process_cleanup=_Cleanup(), launcher=lambda *_a, **_k: _Process(),
        platform_name="posix", memory_limiter=_MemoryLimiter(),
        # The injected resolver fingerprints the child only, never the owner.
        process_identity_resolver=lambda _pid: "fake-child-identity",
    )
    job_id = "owner-stamp"
    provider.start(ProcessJobRequest(
        JobIdentity(job_id, "process", "execute", "idem-owner-stamp"),
        ("python", "-c", "pass"), max_descendants=2,
    ))
    view = registry.view(job_id)
    assert view.record.status is JobStatus.PENDING
    assert view.metadata["owner_pid"] == os.getpid()
    assert view.metadata["owner_identity"] == process_identity(os.getpid())
    assert view.metadata["owner_identity"] != "fake-child-identity"
    assert view.metadata["owner_host"] == platform.node()
    assert view.metadata["owner_pidns"] == _own_pidns()
    assert view.metadata["process_instance_identity"] == "fake-child-identity"
    provider.wait(job_id)


# 18
def test_recovery_settled_deadline_record_keeps_its_error_after_the_timer_fires(tmp_path):
    registry = SQLiteDurableJobRegistry(tmp_path / "jobs.db")
    own = process_identity(os.getpid())
    assert own
    job_id = "settled-deadline"
    registry.start(JobIdentity(job_id, "process", "execute", "idem-settled"), metadata={
        "owner_pid": _dead_pid(), "owner_identity": _stale(own),
        "owner_host": platform.node(), "owner_pidns": _own_pidns(),
        "hard_deadline_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        "max_descendants": 2, "launch_state": "reserved",
    })
    registry.attach_process(job_id, process_id=_dead_pid(), metadata={
        "launch_state": "attached", "process_instance_identity": _stale(own),
    })
    registry.reconcile_with_cleanup(_Cleanup())
    settled = registry.poll(job_id)
    assert settled.status is JobStatus.INTERRUPTED and settled.error == E3

    _Timer.created.clear()
    SubprocessJobProvider(
        registry, process_cleanup=_Cleanup(), launcher=lambda *_a, **_k: _Process(),
        platform_name=os.name, memory_limiter=_MemoryLimiter(), timer_factory=_Timer,
    )
    timers = [timer for timer in _Timer.created if timer.args == (job_id,)]
    assert timers, "the persisted deadline was not re-armed"
    timers[-1].callback(*timers[-1].args)

    after = registry.poll(job_id)
    assert after.status is JobStatus.INTERRUPTED
    assert after.error == E3
    assert after.revision == settled.revision
