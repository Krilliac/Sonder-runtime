"""game_forge runs inside the asset workspace without patching code_runner."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
sys.path.insert(0, str(ROOT / "tests"))

import assetgen  # noqa: E402
import code_runner  # noqa: E402
import game_forge  # noqa: E402
from test_assetgen_workspace import make_link  # noqa: E402


def test_reference_run_works_with_unpatched_code_runner():
    # conftest points SONDER_ASSET_WORKSPACE at a directory outside the checkout;
    # code_runner.workspace_root() is deliberately NOT patched here.
    workspace = assetgen.workspace_root()
    assert not os.path.realpath(workspace).startswith(os.path.realpath(str(ROOT)))
    result = game_forge.run_reference("l1-forge", "python", "2d", timeout=30)
    assert result["ok"], result["output"]
    assert result["root"].startswith(workspace)


def test_run_code_still_refuses_cwd_outside_its_own_workspace(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(ValueError, match="cwd must stay inside workspace"):
        code_runner.run_code("print(1)", language="python", cwd=str(outside))


def test_planted_files_are_never_executed_or_reused():
    root = game_forge.project_dir("l1-plant", "python", "2d")
    os.makedirs(os.path.join(root, "assets"))
    proof = os.path.join(root, "PWNED.txt")
    payload = "open(%r, 'w').write('x')\n" % proof
    for rel in ("json.py", "sitecustomize.py", "frame.ppm", os.path.join("assets", "stale.bin")):
        with open(os.path.join(root, rel), "w", encoding="utf-8") as handle:
            handle.write(payload)
    project = game_forge.prepare_project("l1-plant", "python", "2d")
    for rel in ("json.py", "sitecustomize.py", "frame.ppm", os.path.join("assets", "stale.bin")):
        assert not os.path.exists(os.path.join(root, rel)), rel
    run = game_forge.run_project(project, game_forge.reference_source("python", "2d"), 30)
    assert run["ok"], run["output"]
    assert not os.path.exists(proof)


def test_link_at_project_dir_refused(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    root = Path(game_forge.project_dir("l1-link", "python", "2d"))
    root.parent.mkdir(parents=True, exist_ok=True)
    make_link(root, victim)
    with pytest.raises(ValueError, match="link"):
        game_forge.prepare_project("l1-link", "python", "2d")
    assert (victim / "keep.txt").read_text() == "keep"


def _legacy_checkout(tmp_path, monkeypatch, present):
    fake = tmp_path / "checkout" / "runtime"
    fake.mkdir(parents=True)
    if present:
        (tmp_path / "checkout" / "games" / "forge").mkdir(parents=True)
    monkeypatch.setattr(game_forge, "__file__", str(fake / "game_forge.py"))
    monkeypatch.setattr(game_forge, "_LEGACY_NOTICE_SHOWN", False)


def test_legacy_notice_shown_once_when_directory_present(tmp_path, monkeypatch):
    _legacy_checkout(tmp_path, monkeypatch, present=True)
    first = game_forge.legacy_forge_notice()
    assert "older forge output is in" in first and "move it" in first
    assert game_forge.legacy_forge_notice() == ""


def test_legacy_notice_absent_when_directory_missing(tmp_path, monkeypatch):
    _legacy_checkout(tmp_path, monkeypatch, present=False)
    assert game_forge.legacy_forge_notice() == ""


def test_legacy_notice_is_in_forge_outputs(tmp_path, monkeypatch):
    import server

    _legacy_checkout(tmp_path, monkeypatch, present=True)
    assert "older forge output is in" in game_forge.format_suite({"results": [], "workers": 1})

    monkeypatch.setattr(game_forge, "_LEGACY_NOTICE_SHOWN", False)
    monkeypatch.setattr(server, "_game_generate_result", lambda *a, **k: {
        "ok": True, "language": "python", "dimension": "2d", "attempts": [],
        "root": "", "model_ok": True, "fallback_used": False,
    })
    assert "older forge output is in" in server.game_generate_and_test("demo", "a game")
