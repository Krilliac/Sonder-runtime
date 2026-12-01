"""Verify build-apps.yml executes the compiled Dart-to-JS browser probes in CI."""
from __future__ import annotations

from pathlib import Path

from tests.test_release_artifacts import _job_block, _step_block

_ROOT = Path(__file__).resolve().parents[1]
_BUILD_APPS = _ROOT / ".github" / "workflows" / "build-apps.yml"


def test_build_apps_web_job_compiles_and_executes_browser_probes():
    workflow = _BUILD_APPS.read_text(encoding="utf-8")
    web_job = _job_block(workflow, "web")
    run_scripts = _step_block(web_job, "Run compiled web probes (dart2js + Node)")

    assert "dart compile js" in run_scripts, "web job must compile Dart browser probes to JS"
    for probe in ("test/agent_command_id_web.dart", "test/local_manager_web_probe.dart"):
        assert probe in run_scripts, f"web job must execute {probe}"
        assert (_ROOT / "app" / probe).is_file(), f"probe missing: app/{probe}"
    assert "PASS:" in run_scripts, "web job must assert PASS output from each probe"
    assert "globalThis.self = globalThis" in run_scripts, (
        "Node execution of dart2js output must bind globalThis.self so async continuations run"
    )
