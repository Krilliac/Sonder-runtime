"""Path rules for sonder-project/1 (design 2026-11-30 section 5.3, B5, NB10)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sonder_runtime.domain.projects import paths as P

_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "project_paths.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("path", _FIXTURE["valid"])
def test_valid_paths_accepted(path: str) -> None:
    result = P.check_project_path(path)
    assert result.ok, (path, result.code, result.reason)
    assert result.path == path
    assert result.code == ""


@pytest.mark.parametrize("case", _FIXTURE["invalid"], ids=lambda c: repr(c["path"]))
def test_invalid_paths_refused_with_code_and_reason(case: dict) -> None:
    result = P.check_project_path(case["path"])
    assert not result.ok
    assert result.code == case["code"], (case["path"], result.code)
    assert len(result.reason) > 15
    assert result.path == ""


@pytest.mark.parametrize("case", _FIXTURE["normalised"], ids=lambda c: repr(c["raw"]))
def test_nfc_normalisation(case: dict) -> None:
    result = P.check_project_path(case["raw"])
    assert result.ok
    assert result.path == case["path"]


@pytest.mark.parametrize("pair", _FIXTURE["collisions"], ids=lambda p: "|".join(p))
def test_case_and_unicode_collisions(pair: list) -> None:
    found = P.find_collisions(pair)
    assert len(found) == 1


@pytest.mark.parametrize("pair", _FIXTURE["no_collision"], ids=lambda p: "|".join(p))
def test_no_false_collisions(pair: list) -> None:
    assert P.find_collisions(pair) == []


def test_file_and_directory_share_a_name_collision() -> None:
    assert P.find_collisions(["a", "a/b.txt"]) != []
    assert P.find_collisions(["A", "a/b.txt"]) != []


@pytest.mark.parametrize("case", _FIXTURE["url_decode"], ids=lambda c: c["raw"])
def test_url_decode_exactly_once_then_validate(case: dict) -> None:
    result = P.check_url_path(case["raw"])
    if "path" in case:
        assert result.ok, result
        assert result.path == case["path"]
    else:
        assert not result.ok
        assert result.code == case["code"]


def test_decode_once_does_not_decode_twice() -> None:
    assert P.decode_url_path_once("a%252e") == "a%2e"


def test_length_limits() -> None:
    assert P.check_project_path("/".join(["a"] * 12)).ok
    deep = P.check_project_path("/".join(["a"] * 13))
    assert deep.code == "too_deep"
    assert P.check_project_path("a" * 80).ok
    assert P.check_project_path("a" * 81).code == "segment_too_long"
    # 12 segments of 16 + 11 separators = 203 > 200
    assert P.check_project_path("/".join(["b" * 16] * 12)).code == "too_long"
    assert P.check_project_path("/".join(["b" * 15] * 12)).ok  # 191


def test_non_string_refused() -> None:
    assert P.check_project_path(None).code == "empty"  # type: ignore[arg-type]
    assert P.check_project_path(b"a").code == "empty"  # type: ignore[arg-type]


def test_shell_metadata_message_is_actionable() -> None:
    result = P.check_project_path("assets/x.url")
    assert result.reason == (
        "refused 'assets/x.url': Windows shell-metadata files are not allowed in projects "
        "(they can make Explorer contact other machines); use a plain text or image file."
    )


def test_every_refusal_names_the_path_or_rule() -> None:
    for case in _FIXTURE["invalid"]:
        reason = P.check_project_path(case["path"]).reason
        assert reason.startswith("refused ") or reason.startswith("path "), reason


def test_fixed_ignore_dirs_constant_and_cwd_exemption() -> None:
    assert P.FIXED_IGNORE_DIRS == frozenset(
        {"bin", "obj", "build", "target", "out", "dist", "__pycache__", "node_modules", ".git"}
    )
    assert P.check_project_path("bin/Game.exe").code == "ignored_dir"
    assert P.check_project_path("bin/Game.exe", allow_fixed_ignore=True).ok
    # Other rules still apply when the exemption is on.
    assert P.check_project_path("bin/con.txt", allow_fixed_ignore=True).code == "device_name"


def test_is_fixed_ignored_for_display_and_zip() -> None:
    assert P.is_fixed_ignored("src/__pycache__/x.pyc")
    assert P.is_fixed_ignored("BIN/x")
    assert not P.is_fixed_ignored("src/main.py")


def test_shell_metadata_sets() -> None:
    assert {".library-ms", ".url", ".lnk", ".searchconnector-ms", ".search-ms", ".scf"} <= P.SHELL_METADATA_EXTENSIONS
    assert {"desktop.ini", "autorun.inf"} <= P.SHELL_METADATA_NAMES
    assert P.is_shell_metadata_name("DESKTOP.INI")
    assert P.is_shell_metadata_name("x.SearchConnector-MS")
    assert not P.is_shell_metadata_name("curl")
    assert not P.is_shell_metadata_name("desktop.ini.txt")


def test_device_name_helper() -> None:
    assert P.is_device_name("con .txt")
    assert P.is_device_name("COM\u00b9")
    assert P.is_device_name("CONIN$")
    assert not P.is_device_name("console")
    assert not P.is_device_name("com10")


def test_require_project_path_raises_with_code() -> None:
    assert P.require_project_path("src/a.js") == "src/a.js"
    with pytest.raises(P.ProjectPathError) as err:
        P.require_project_path("../a")
    assert err.value.code == "dotdot"
    assert str(err.value)
