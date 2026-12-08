"""Regression tests for M06-05: self-hosted.yml admin-bypass merge gate must
stay in parity with ci.yml's container, Linux selfmod isolation, and Windows
focused security/qualification gates, and keep SONDER_HOME isolated under
RUNNER_TEMP.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests.test_release_artifacts import _job_block, _step_block

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _gated_windows_targets(ci_win_job: str) -> set[str]:
    gated_steps = (
        "Exercise managed owner, artifact verifier, and lifecycle regressions",
        "Exercise Windows release smoke script",
        "Exercise native low-integrity selfmod canaries",
        "Exercise the build, debug and host-tool Windows branches",
    )
    targets: set[str] = set()
    for step_name in gated_steps:
        step = _step_block(ci_win_job, step_name)
        assert "continue-on-error: true" not in step
        targets.update(re.findall(r"tests/[A-Za-z0-9_./-]+(?:::[A-Za-z0-9_]+)?", step))
    assert targets
    return targets


def test_self_hosted_windows_covers_all_ci_windows_focused_gated_suites():
    ci_win = _job_block((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"), "windows-focused")
    sh_win = _job_block((WORKFLOWS / "self-hosted.yml").read_text(encoding="utf-8"), "windows")

    expected = _gated_windows_targets(ci_win)
    actual = set(re.findall(r"tests/[A-Za-z0-9_./-]+(?:::[A-Za-z0-9_]+)?", sh_win))
    missing = sorted(expected - actual)
    assert not missing, f"self-hosted.yml windows job omits ci.yml gated suites: {missing}"


def test_self_hosted_includes_container_qualification_and_linux_selfmod_isolation():
    sh = (WORKFLOWS / "self-hosted.yml").read_text(encoding="utf-8")

    container = _job_block(sh, "container-qualification")
    assert "uses: ./.github/workflows/codegen-container-qualification.yml" in container
    assert "github.actor == github.repository_owner" in container
    assert "github.triggering_actor == github.repository_owner" in container

    isolation = _job_block(sh, "linux-selfmod-isolation")
    assert "github.actor == github.repository_owner" in isolation
    assert "github.triggering_actor == github.repository_owner" in isolation
    assert "tests/test_linux_candidate_isolation.py" in isolation
    assert "tests/test_wiring_selfmod_linux_nightly.py" in isolation
    assert '("skipped", "errors", "failures")' in isolation


def test_self_hosted_isolates_and_cleans_sonder_home_under_runner_temp():
    sh = (WORKFLOWS / "self-hosted.yml").read_text(encoding="utf-8")

    linux = _job_block(sh, "linux")
    assert "SONDER_HOME: ${{ runner.temp }}/sonder-home-linux" in linux
    assert '"$SONDER_HOME"' in linux

    windows = _job_block(sh, "windows")
    assert r"SONDER_HOME: ${{ runner.temp }}\sonder-home-windows" in windows
    assert 'Remove-Item -Recurse -Force "$env:SONDER_HOME"' in windows


def test_self_hosted_linux_check_waits_for_container_and_isolation_gates():
    sh = (WORKFLOWS / "self-hosted.yml").read_text(encoding="utf-8")
    linux = _job_block(sh, "linux")
    match = re.search(r"(?m)^    needs:\s*\[([^\]]*)\]", linux)
    assert match, "self-hosted linux job must declare needs: so the watched check waits for the gates"
    needs = {item.strip() for item in match.group(1).split(",")}
    assert {"container-qualification", "linux-selfmod-isolation"} <= needs
