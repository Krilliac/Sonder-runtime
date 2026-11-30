"""Verify windows-focused pytest steps in ci.yml run in parallel via pytest-xdist."""
from __future__ import annotations

from pathlib import Path

import yaml

_CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _step_by_name(job: dict, name: str) -> dict:
    for step in job["steps"]:
        if isinstance(step, dict) and step.get("name") == name:
            return step
    raise AssertionError(f"step not found: {name}")


def test_windows_focused_suites_use_xdist_loadfile():
    workflow = yaml.safe_load(_CI.read_text(encoding="utf-8"))
    win_job = workflow["jobs"]["windows-focused"]

    lifecycle = _step_by_name(
        win_job, "Exercise managed owner, artifact verifier, and lifecycle regressions"
    )
    lifecycle_run = lifecycle["run"]
    assert "-n auto --dist loadfile" in lifecycle_run
    assert "-p tests.fleet_stall_diagnostics" in lifecycle_run
    assert "--fleet-stall-evidence-dir" in lifecycle_run

    devtools = _step_by_name(
        win_job, "Exercise the build, debug and host-tool Windows branches"
    )
    devtools_run = devtools["run"]
    assert "-m pytest -q -rs -n auto --dist loadfile" in devtools_run
