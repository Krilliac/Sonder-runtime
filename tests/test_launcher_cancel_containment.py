"""Test and build launchers must not report an uncontained tree as cleaned.

A cancel can settle a job (CANCELLED) while its process tree is not proven
contained; the durable error then carries the "process tree not contained"
marker and the provider result says ``uncontained``.  Both launchers read a
terminal record as cleanup proof, so they must check that marker, and an
``uncontained`` result is final.

Every collaborator is a fake: no process is launched, probed or signalled.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.build import launcher as build_launcher
from sonder_runtime.adapters.testing import launcher as testing_launcher
from sonder_runtime.application.ports.jobs import (
    PROCESS_TREE_NOT_CONTAINED, JobIdentity, JobRecord, JobStatus,
)


class _Provider:
    """Returns one scripted cancellation result."""

    def __init__(self, result) -> None:
        self.result = result
        self.cancels: list[tuple[str, str]] = []

    def cancel(self, job_id: str, reason: str = "cancelled"):
        self.cancels.append((job_id, reason))
        return self.result


class _Registry:
    """Serves one scripted record and counts every read (a poll)."""

    def __init__(self, record: JobRecord | None) -> None:
        self.record = record
        self.gets = 0

    def get(self, job_id: str) -> JobRecord | None:
        self.gets += 1
        return self.record


def _record(status: JobStatus, error: str = "") -> JobRecord:
    return JobRecord(JobIdentity("job-1", "test", "op", "idem"), status, 3, error=error)


def _build(provider, registry, tmp_path):
    return build_launcher.ProcessBuildLauncher(
        lambda: provider, lambda: registry,
        executable_guard=lambda path: path, run_root=str(tmp_path),
    )


def _test(provider, registry, tmp_path):
    return testing_launcher.ProcessTestLauncher(
        lambda: provider, lambda: registry,
        executable_guard=lambda path: path, report_root=str(tmp_path),
    )


_LAUNCHERS = [
    pytest.param(build_launcher, _build, id="build"),
    pytest.param(testing_launcher, _test, id="testing"),
]

_MARKED = f"operator; {PROCESS_TREE_NOT_CONTAINED}: job-1: no_identity"


@pytest.fixture(autouse=True)
def _short_proof_window(monkeypatch):
    monkeypatch.setattr(build_launcher, "_CANCEL_PROOF_SECONDS", 0.05)
    monkeypatch.setattr(testing_launcher, "_CANCEL_PROOF_SECONDS", 0.05)


@pytest.mark.parametrize(("module", "make"), _LAUNCHERS)
def test_completed_cleanup_is_cleaned(module, make, tmp_path):
    registry = _Registry(_record(JobStatus.CANCELLATION_REQUESTED))
    launcher = make(_Provider(SimpleNamespace(cleanup_completed=True, uncontained=False)), registry, tmp_path)

    assert launcher.cancel("job-1", "operator") is True
    assert registry.gets == 0


@pytest.mark.parametrize(("module", "make"), _LAUNCHERS)
def test_uncontained_result_is_not_cleaned_and_skips_the_poll(module, make, tmp_path):
    # A terminal record would read as proof if the launcher polled it.
    registry = _Registry(_record(JobStatus.CANCELLED))
    launcher = make(_Provider(SimpleNamespace(cleanup_completed=False, uncontained=True)), registry, tmp_path)

    assert launcher.cancel("job-1", "operator") is False
    assert registry.gets == 0


@pytest.mark.parametrize(("module", "make"), _LAUNCHERS)
def test_non_terminal_record_is_not_cleaned(module, make, tmp_path):
    registry = _Registry(_record(JobStatus.CANCELLATION_REQUESTED))
    launcher = make(_Provider(SimpleNamespace(cleanup_completed=False, uncontained=False)), registry, tmp_path)

    assert launcher.cancel("job-1", "operator") is False
    assert registry.gets >= 1


@pytest.mark.parametrize(("module", "make"), _LAUNCHERS)
def test_terminal_record_with_marker_is_not_cleaned(module, make, tmp_path):
    registry = _Registry(_record(JobStatus.CANCELLED, _MARKED))
    launcher = make(_Provider(SimpleNamespace(cleanup_completed=False, uncontained=False)), registry, tmp_path)

    assert launcher.cancel("job-1", "operator") is False
    assert registry.gets == 1


@pytest.mark.parametrize(("module", "make"), _LAUNCHERS)
def test_terminal_record_without_marker_is_cleaned(module, make, tmp_path):
    registry = _Registry(_record(JobStatus.CANCELLED, "operator"))
    launcher = make(_Provider(SimpleNamespace(cleanup_completed=False, uncontained=False)), registry, tmp_path)

    assert launcher.cancel("job-1", "operator") is True
    assert registry.gets == 1
