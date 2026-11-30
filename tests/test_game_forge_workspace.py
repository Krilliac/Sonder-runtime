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


def _race_new_run_dirs(tmp_path, monkeypatch, iterations=30, threads=3):
    import threading

    failures = []
    pairs = [("python", "2d"), ("javascript", "2d"), ("python", "3d")][:threads]
    for index in range(iterations):
        fresh = tmp_path / ("ws%d" % index)
        fresh.mkdir()
        monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(fresh))
        barrier = threading.Barrier(len(pairs))

        def work(language, dimension, barrier=barrier):
            parent = game_forge.project_dir("l1-race", language, dimension)
            barrier.wait()
            try:
                run = game_forge._new_run_dir(parent)
                assert os.path.isdir(run)
            except Exception as exc:  # noqa: BLE001 - collected for the assertion
                failures.append(repr(exc))

        workers = [threading.Thread(target=work, args=pair) for pair in pairs]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
    return failures


def test_concurrent_new_run_dir_under_a_shared_parent_does_not_collide(tmp_path, monkeypatch):
    assert _race_new_run_dirs(tmp_path, monkeypatch) == []


def test_reference_suite_prepares_in_parallel_without_mkdir_races(tmp_path, monkeypatch):
    monkeypatch.setattr(
        game_forge, "run_project", lambda project, source, timeout: {"ok": True, "root": project["root"]}
    )
    for index in range(15):
        fresh = tmp_path / ("suite%d" % index)
        fresh.mkdir()
        # assetgen's own realpath containment check can misjudge a path whose
        # tail does not exist yet (an unrelated, pre-existing race); pre-create
        # the pack root so this test isolates the forge directory race.
        (fresh / "artifacts" / "generated").mkdir(parents=True)
        monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(fresh))
        result = game_forge.run_reference_suite("l1-suite-race", max_workers=4)
        errors = [row for row in result["results"] if "ERROR" in str(row.get("output", ""))]
        assert errors == [] and result["ok"], result


def test_a_link_planted_in_the_mkdir_race_window_is_still_refused(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = game_forge.project_dir("l1-race-link", "python", "2d")
    victim = os.path.dirname(parent)
    real_mkdir = os.mkdir

    def racing_mkdir(path, *args, **kwargs):
        if os.path.abspath(path) == os.path.abspath(victim):
            make_link(Path(victim), outside)  # the other thread "won" with a link
            raise FileExistsError(path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(game_forge.os, "mkdir", racing_mkdir)
    with pytest.raises(ValueError, match="link"):
        game_forge._new_run_dir(parent)
    assert list(outside.iterdir()) == []


def test_old_run_dirs_are_pruned_to_the_newest_five_and_links_are_left_alone(tmp_path):
    parent = game_forge.project_dir("l1-prune", "python", "2d")
    os.makedirs(parent)
    names = ["run-20200101T00000%dZ-aaaa000%d" % (n, n) for n in range(8)]
    for name in names:
        os.makedirs(os.path.join(parent, name, "assets"))
    target = tmp_path / "link-target"
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")
    link = Path(parent) / "run-00-link"  # sorts oldest, would be pruned if it were a real dir
    make_link(link, target)
    plain = os.path.join(parent, "notes.txt")
    with open(plain, "w", encoding="utf-8") as handle:
        handle.write("x")
    run = game_forge._new_run_dir(parent)
    left = sorted(n for n in os.listdir(parent) if n.startswith("run-") and n != "run-00-link")
    assert os.path.basename(run) in left
    assert len(left) == game_forge.RUN_KEEP
    assert left[:-1] == names[-(game_forge.RUN_KEEP - 1):]
    assert (target / "keep.txt").is_file()
    assert os.path.lexists(link)
    assert os.path.isfile(plain)


def test_pruning_tolerates_a_concurrent_deleter(tmp_path, monkeypatch):
    import shutil

    parent = game_forge.project_dir("l1-prune-race", "python", "2d")
    os.makedirs(parent)
    for n in range(8):
        os.makedirs(os.path.join(parent, "run-20200101T00000%dZ-bbbb000%d" % (n, n)))
    real_rmtree = shutil.rmtree

    def vanishing(path, *args, **kwargs):
        real_rmtree(path, *args, **kwargs)
        raise FileNotFoundError(path)

    monkeypatch.setattr(game_forge.shutil, "rmtree", vanishing)
    run = game_forge._new_run_dir(parent)
    assert os.path.isdir(run)
