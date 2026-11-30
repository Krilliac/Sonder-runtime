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


def test_planted_files_in_earlier_run_dir_are_never_executed_or_reused():
    parent = game_forge.project_dir("l1-plant", "python", "2d")
    os.makedirs(os.path.join(parent, "run-old", "assets"))
    proof = os.path.join(parent, "PWNED.txt")
    payload = "open(%r, 'w').write('x')" % proof + chr(10)
    planted = ("json.py", "sitecustomize.py", "frame.ppm", os.path.join("assets", "stale.bin"))
    for rel in planted:
        with open(os.path.join(parent, "run-old", rel), "w", encoding="utf-8") as handle:
            handle.write(payload)
    project = game_forge.prepare_project("l1-plant", "python", "2d")
    assert os.path.basename(project["root"]) != "run-old"
    assert os.path.dirname(project["root"]) == parent
    for rel in planted:  # left exactly as planted: never deleted, never copied
        assert os.path.isfile(os.path.join(parent, "run-old", rel)), rel
        assert not os.path.exists(os.path.join(project["root"], rel))
    run = game_forge.run_project(project, game_forge.reference_source("python", "2d"), 30)
    assert run["ok"], run["output"]
    assert not os.path.exists(proof)


def test_two_runs_get_two_directories():
    first = game_forge.prepare_project("l1-twice", "python", "2d")
    second = game_forge.prepare_project("l1-twice", "python", "2d")
    assert first["root"] != second["root"]
    assert os.path.isdir(first["root"]) and os.path.isdir(second["root"])
    assert os.path.dirname(first["root"]) == os.path.dirname(second["root"])


def test_run_dir_must_not_pre_exist(monkeypatch):
    parent = game_forge.project_dir("l1-exists", "python", "2d")
    monkeypatch.setattr(game_forge.secrets, "token_hex", lambda n: "fixed")
    import datetime as real
    import types

    monkeypatch.setattr(game_forge, "datetime", types.SimpleNamespace(
        datetime=types.SimpleNamespace(now=lambda tz=None: real.datetime(2026, 1, 1, tzinfo=tz)),
        timezone=real.timezone,
    ))
    game_forge.prepare_project("l1-exists", "python", "2d")
    with pytest.raises(FileExistsError):
        game_forge.prepare_project("l1-exists", "python", "2d")
    assert os.path.isdir(parent)


@pytest.mark.parametrize("linked", ["games", "games/forge"])
def test_link_in_project_path_refused_and_target_untouched(tmp_path, linked):
    victim = tmp_path / "victim"
    keep = victim / "l1-link" / "python-2d" / "keep.txt"
    if linked == "games":
        keep = victim / "forge" / "l1-link" / "python-2d" / "keep.txt"
    keep.parent.mkdir(parents=True)
    keep.write_text("keep")
    workspace = Path(assetgen.workspace_root())
    link = workspace / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    make_link(link, victim)
    with pytest.raises(ValueError, match="link"):
        game_forge.prepare_project("l1-link", "python", "2d")
    assert keep.read_text() == "keep"
    assert sorted(p.name for p in keep.parent.iterdir()) == ["keep.txt"]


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


def test_assets_dir_junction_and_source_link_are_refused_and_rerun_overwrites(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    victim.mkdir()
    parent = Path(game_forge.project_dir("l1-toctou", "python", "2d"))
    parent.mkdir(parents=True)
    prepared = parent / "run-prepared"
    prepared.mkdir()
    make_link(prepared / "assets", victim)  # pre-planted before forge copies assets
    monkeypatch.setattr(game_forge, "_new_run_dir", lambda _parent: str(prepared))
    with pytest.raises((ValueError, OSError)):
        game_forge.prepare_project("l1-toctou", "python", "2d")
    assert list(victim.iterdir()) == []  # nothing was written through the junction

    monkeypatch.undo()
    project = game_forge.prepare_project("l1-toctou", "python", "2d")
    keep = victim / "keep.txt"
    keep.write_text("keep")
    source = Path(project["source"])
    if source.exists():
        source.unlink()
    make_link(source, victim)  # the source name is a junction/symlink to a directory
    with pytest.raises(ValueError, match="link|regular"):
        game_forge.save_source(project, "x = 1")
    assert keep.read_text() == "keep" and sorted(p.name for p in victim.iterdir()) == ["keep.txt"]

    if os.path.isdir(source) and not os.path.islink(source):
        os.rmdir(source)  # remove the junction itself (never its target)
    else:
        source.unlink()
    second = game_forge.prepare_project("l1-toctou", "python", "2d")
    game_forge.save_source(second, "first = 1")
    game_forge.save_source(second, "second = 2")
    assert Path(second["source"]).read_text(encoding="utf-8").strip() == "second = 2"
    assert not [p for p in Path(second["root"]).iterdir() if p.name.endswith(".tmp")]
