"""assetgen/game_forge output must never default to or land inside the source checkout."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

import assetgen  # noqa: E402
import game_forge  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("SONDER_ASSET_WORKSPACE", raising=False)
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", str(tmp_path / "ws"))
    return tmp_path / "ws"


def _inside(path, root):
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:  # different drives
        return False


def test_assetgen_default_root_outside_checkout(home):
    root = assetgen.workspace_root()
    assert not _inside(root, ROOT)
    assert Path(root) == (home / "assetgen").resolve() or Path(root) == home / "assetgen"
    assert os.path.isdir(root)


def test_relative_override_uses_new_default(home, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", "relative/dir")
    root = assetgen.workspace_root()
    assert not _inside(root, ROOT)
    assert Path(root) == home / "assetgen"


def test_checkout_override_refused(home, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(ROOT / "runtime"))
    root = assetgen.workspace_root()
    assert not _inside(root, ROOT)
    assert Path(root) == home / "assetgen"


def test_valid_override_honoured(home, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere"
    target.mkdir()
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(target))
    assert Path(assetgen.workspace_root()) == target


def test_mesh_output_root_follows(home):
    from sonder_runtime.bootstrap import mesh_agent_tools

    class _Rt:
        pass

    rt = _Rt()
    rt.assetgen = assetgen
    out = mesh_agent_tools._output_root(rt, "", "thing")
    assert not _inside(out, ROOT)
    assert _inside(out, home / "assetgen")


def test_forge_root_follows(home):
    assert not _inside(game_forge.forge_root(), ROOT)
    assert _inside(game_forge.project_dir("demo", "python", "2d"), home / "assetgen")
