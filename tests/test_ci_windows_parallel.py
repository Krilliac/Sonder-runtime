"""Verify windows-focused pytest steps: lifecycle serial, devtools under xdist."""
from __future__ import annotations

from pathlib import Path

from tests.test_release_artifacts import _job_block, _step_block

_CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_windows_lifecycle_serial_and_devtools_parallel():
    ci = _CI.read_text(encoding="utf-8")
    win_job = _job_block(ci, "windows-focused")

    lifecycle = _step_block(
        win_job, "Exercise managed owner, artifact verifier, and lifecycle regressions"
    )
    # Parallel runs of this step timed out (300 s faulthandler in
    # test_app_recovery_http.py) and crashed a worker; it must stay serial.
    flat = " ".join(lifecycle.split())
    assert "-n auto" not in flat
    assert "--dist" not in flat
    assert "-p tests.fleet_stall_diagnostics" in lifecycle
    assert "--fleet-stall-evidence-dir" in lifecycle

    devtools = _step_block(
        win_job, "Exercise the build, debug and host-tool Windows branches"
    )
    assert "-n auto --dist loadfile" in " ".join(devtools.split())

    # The serial choice is documented where the step is defined.
    assert "stays serial" in win_job
