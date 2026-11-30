"""LaunchPlan data type and approval digest (design sections 10.1, 10.3)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from sonder_runtime.domain.projects import manifest as M
from sonder_runtime.domain.projects import play_plan as PP


def _m(**over):
    raw = {
        "schema": "sonder-project/1",
        "name": "game",
        "title": "Game",
        "kind": "desktop",
        "language": "python",
        "entry": "main.py",
        "run": {"cmd": ["python", "main.py", "--fast"], "cwd": "src"},
        "smoke": {"args": ["--smoke"], "env": {"SONDER_SMOKE": "1", "SDL_VIDEODRIVER": "dummy"}, "timeout_s": 15},
    }
    raw.update(over)
    res = M.parse_manifest(raw)
    assert res.ok, res.errors
    return res.manifest


def _browser():
    return M.parse_manifest(
        {"schema": "sonder-project/1", "name": "b", "kind": "browser", "entry": "index.html"}
    ).manifest


def test_play_plan_desktop() -> None:
    res = PP.build_play_plan(_m())
    assert res.ok and res.refusal == ""
    p = res.plan
    assert p.purpose == "play" and p.kind == "desktop"
    assert p.argv == ("python", "main.py", "--fast")
    assert p.argv0_kind == "toolchain" and p.cwd == "src"
    assert p.new_console is False
    assert p.env == () and p.timeout_s is None


def test_play_plan_console_gets_a_console() -> None:
    p = PP.build_play_plan(_m(kind="console")).plan
    assert p.new_console is True and p.kind == "console"


def test_play_plan_project_exe_flagged() -> None:
    p = PP.build_play_plan(_m(run={"cmd": ["bin/Game.exe"], "cwd": ""})).plan
    assert p.argv0_kind == "project" and p.built_from_project is True
    assert PP.build_play_plan(_m()).plan.built_from_project is False


def test_browser_has_no_launch_plan() -> None:
    m = _browser()
    res = PP.build_play_plan(m)
    assert not res.ok and res.plan is None
    assert "browser" in res.refusal and "sandbox" in res.refusal
    assert not PP.build_smoke_plan(m).ok


def test_missing_run_is_refused() -> None:
    m = dataclasses.replace(_browser(), kind="console")  # run None, bypassing manifest validation
    res = PP.build_play_plan(m)
    assert not res.ok and "run" in res.refusal


def test_plan_revalidates_argv0_even_if_manifest_was_built_by_hand() -> None:
    m = _m()
    bad = dataclasses.replace(m, run=dataclasses.replace(m.run, cmd=("cmd", "/c", "calc")))
    res = PP.build_play_plan(bad)
    assert not res.ok and "cmd" in res.refusal
    noext = dataclasses.replace(m, run=dataclasses.replace(m.run, cmd=("bin/game",)))
    assert not PP.build_play_plan(noext).ok  # extensionless on windows
    assert PP.build_play_plan(noext, platform="posix").ok


def test_smoke_plan() -> None:
    p = PP.build_smoke_plan(_m()).plan
    assert p.purpose == "smoke"
    assert p.argv == ("python", "main.py", "--fast", "--smoke")
    assert p.env == (("SDL_VIDEODRIVER", "dummy"), ("SONDER_SMOKE", "1"))
    assert p.timeout_s == 15
    assert p.new_console is False
    none = PP.build_smoke_plan(dataclasses.replace(_m(), smoke=None))
    assert not none.ok and "smoke" in none.refusal


def test_plan_is_immutable_and_hashable() -> None:
    p = PP.build_play_plan(_m()).plan
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.cwd = "x"  # type: ignore[misc]
    assert hash(p) == hash(PP.build_play_plan(_m()).plan)


def test_canonical_json_binds_resolved_exe() -> None:
    p = PP.build_play_plan(_m()).plan
    a = p.canonical_json("C:\\Python313\\python.exe")
    assert a != p.canonical_json("C:\\Other\\python.exe")
    data = json.loads(a)
    assert data["exe"] == "C:\\Python313\\python.exe"
    assert data["argv"] == ["python", "main.py", "--fast"]
    assert data["cwd"] == "src" and data["purpose"] == "play"
    assert a == p.canonical_json("C:\\Python313\\python.exe")
    assert ": " not in a and ", " not in a  # compact separators
    with pytest.raises(ValueError):
        p.canonical_json("")
    with pytest.raises(ValueError):
        p.canonical_json("python.exe")  # must be absolute


def test_absolute_exe_accepts_posix_drive_and_unc() -> None:
    p = PP.build_play_plan(_m()).plan
    assert p.canonical_json("/usr/bin/python3")
    assert p.canonical_json("C:/Python313/python.exe")
    assert p.canonical_json("\\\\srv\\share\\python.exe")


def test_rooted_without_drive_and_device_namespace_are_not_absolute() -> None:
    p = PP.build_play_plan(_m()).plan
    for bad in ("\\foo\\python.exe", "\\\\?\\C:\\py\\python.exe", "\\\\.\\C:\\py\\python.exe", "//?/C:/py/python.exe", "C:python.exe", "rel\\python.exe"):
        with pytest.raises(ValueError):
            p.canonical_json(bad)


@pytest.mark.parametrize("platform", ["win32", "nt", "Windows", "", None])
def test_plan_builders_fail_closed_on_unknown_platform(platform) -> None:
    with pytest.raises(ValueError):
        PP.build_play_plan(_m(), platform=platform)
    with pytest.raises(ValueError):
        PP.build_smoke_plan(_m(), platform=platform)
    with pytest.raises(ValueError):
        PP.build_play_plan(_browser(), platform=platform)


def test_approval_digest_is_length_prefixed() -> None:
    base = dict(project_id="p_1", content_hash="h", exe="C:\\py.exe", argv=("a", "b"), cwd="src")
    d = PP.approval_digest(**base)
    assert len(d) == 64 and d == PP.approval_digest(**base)
    for field, other in (
        ("project_id", "p_2"),
        ("content_hash", "h2"),
        ("exe", "C:\\py2.exe"),
        ("argv", ("a", "c")),
        ("cwd", "lib"),
    ):
        assert PP.approval_digest(**{**base, field: other}) != d, field
    # field boundaries cannot be shifted
    assert PP.approval_digest(**{**base, "argv": ("a b",)}) != d
    assert PP.approval_digest(**{**base, "argv": ("a", "b", "")}) != d
    assert PP.approval_digest(project_id="p_", content_hash="1h", exe="C:\\py.exe", argv=("a", "b"), cwd="src") != d


def test_exe_digest_and_argv_digest_helpers() -> None:
    assert PP.exe_digest("C:\\py.exe") != PP.exe_digest("C:\\py2.exe")
    assert PP.argv_digest(("a", "b")) != PP.argv_digest(("a b",))
    assert len(PP.argv_digest(())) == 64
