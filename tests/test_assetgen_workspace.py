"""assetgen/game_forge output must never default to or land inside the source checkout."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

import assetgen  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Unset-override case with the default workspace root redirected into tmp_path."""
    monkeypatch.delenv("SONDER_ASSET_WORKSPACE", raising=False)
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", str(tmp_path / "ws"))
    return tmp_path / "ws"


def _inside(path, root):
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:  # different drives
        return False


def make_link(link: Path, target: Path) -> None:
    """Junction on Windows, symlink elsewhere; skips when neither can be created."""
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            pytest.skip("cannot create a junction: %s" % result.stderr)
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            pytest.skip("cannot create a symlink: %s" % exc)


def test_assetgen_default_root_outside_checkout(home):
    root = assetgen.workspace_root()
    assert not _inside(root, ROOT)
    assert Path(root) == home / "assetgen"
    assert os.path.isdir(root)


def test_relative_override_refused(home, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", "relative/dir")
    with pytest.raises(assetgen.AssetWorkspaceError, match="SONDER_ASSET_WORKSPACE"):
        assetgen.workspace_root()
    assert not (home / "assetgen").exists()


def test_checkout_override_refused(home, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(ROOT / "runtime"))
    with pytest.raises(assetgen.AssetWorkspaceError, match="source checkout"):
        assetgen.workspace_root()


def test_not_a_directory_override_refused(home, tmp_path, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(tmp_path / "does-not-exist"))
    with pytest.raises(assetgen.AssetWorkspaceError, match="not an existing directory"):
        assetgen.workspace_root()
    plain_file = tmp_path / "file.txt"
    plain_file.write_text("x")
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(plain_file))
    with pytest.raises(assetgen.AssetWorkspaceError, match="not an existing directory"):
        assetgen.workspace_root()


def test_valid_override_honoured(home, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere"
    target.mkdir()
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(target))
    assert Path(assetgen.workspace_root()) == target


def test_plain_git_repo_outside_checkout_accepted(home, tmp_path, monkeypatch):
    repo = tmp_path / "someone-elses-project"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(repo))
    assert Path(assetgen.workspace_root()) == repo


def test_junction_override_refused(home, tmp_path, monkeypatch):
    real = tmp_path / "real-ws"
    real.mkdir()
    link = tmp_path / "linked-ws"
    make_link(link, real)
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(link))
    with pytest.raises(assetgen.AssetWorkspaceError, match="link"):
        assetgen.workspace_root()


def test_link_component_in_override_refused(home, tmp_path, monkeypatch):
    real = tmp_path / "real-parent"
    (real / "child").mkdir(parents=True)
    link = tmp_path / "linked-parent"
    make_link(link, real)
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(link / "child"))
    with pytest.raises(assetgen.AssetWorkspaceError, match="link"):
        assetgen.workspace_root()


def test_no_home_refuses(monkeypatch):
    from sonder_runtime.platform import paths

    monkeypatch.delenv("SONDER_ASSET_WORKSPACE", raising=False)
    monkeypatch.setattr(paths, "default_workspace_root", lambda **_: None)
    with pytest.raises(assetgen.AssetWorkspaceError, match="no user home"):
        assetgen.workspace_root()


def test_relative_default_root_refused_and_nothing_created(home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", "rel/ws")
    with pytest.raises(assetgen.AssetWorkspaceError, match="absolute"):
        assetgen.workspace_root()
    assert not (tmp_path / "rel").exists()


def test_default_root_inside_checkout_refused_and_nothing_created(home, monkeypatch):
    inside = ROOT / "zz-l1-should-not-exist" / "ws"
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", str(inside))
    with pytest.raises(assetgen.AssetWorkspaceError, match="source checkout"):
        assetgen.workspace_root()
    assert not inside.parent.exists()


def test_default_root_makedirs_failure_is_clear(home, monkeypatch):
    def boom(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "makedirs", boom)
    with pytest.raises(assetgen.AssetWorkspaceError, match="cannot create"):
        assetgen.workspace_root()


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
    import game_forge

    assert not _inside(game_forge.forge_root(), ROOT)
    assert _inside(game_forge.project_dir("demo", "python", "2d"), home / "assetgen")


def test_relative_artifact_path_resolves_against_asset_workspace(home):
    import server
    from sonder_runtime.adapters import artifact_grounding

    pack = assetgen.generate_pack("l1-pack", "2d", "arcane", 7)
    assert _inside(pack["root"], home / "assetgen")
    assert artifact_grounding.resolve_asset_relative("artifacts/generated/l1-pack", assetgen.workspace_root) == os.path.join(
        assetgen.workspace_root(), "artifacts", "generated", "l1-pack")
    assert artifact_grounding.resolve_asset_relative("notes/readme.md", assetgen.workspace_root) == "notes/readme.md"
    assert "artifact verification: PASS" in server.artifact_verify("artifacts/generated/l1-pack")


def test_invalid_workspace_is_reported_as_tool_error(home, monkeypatch):
    import server

    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", "relative/dir")
    out = server.artifact_verify("artifacts/generated/x")
    assert out.startswith("ERROR:") and "SONDER_ASSET_WORKSPACE" in out


def test_home_behind_a_junction_is_accepted_but_a_link_below_home_is_refused(tmp_path, monkeypatch):
    real_home = tmp_path / "real-home"
    (real_home / "ws").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    home_link = tmp_path / "home-link"
    make_link(home_link, real_home)
    make_link(real_home / "below", other)
    monkeypatch.setenv("USERPROFILE", str(home_link))
    monkeypatch.setenv("HOME", str(home_link))
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(home_link / "ws"))
    assert Path(assetgen.workspace_root()) == home_link / "ws"
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(home_link / "below"))
    with pytest.raises(assetgen.AssetWorkspaceError, match="link"):
        assetgen.workspace_root()


def test_default_root_uses_the_same_link_rule(tmp_path, monkeypatch):
    real_home = tmp_path / "real-home"
    (real_home / "Sonder" / "workspaces").mkdir(parents=True)
    home_link = tmp_path / "home-link"
    make_link(home_link, real_home)
    monkeypatch.delenv("SONDER_ASSET_WORKSPACE", raising=False)
    monkeypatch.setenv("USERPROFILE", str(home_link))
    monkeypatch.setenv("HOME", str(home_link))
    monkeypatch.delenv("SONDER_DEFAULT_WORKSPACE_ROOT", raising=False)
    assert Path(assetgen.workspace_root()) == home_link / "Sonder" / "workspaces" / "assetgen"
    # a link below home on the default path is refused by the same rule
    other = tmp_path / "other"
    other.mkdir()
    shutil.rmtree(real_home / "Sonder" / "workspaces")
    make_link(real_home / "Sonder" / "workspaces", other)
    with pytest.raises(assetgen.AssetWorkspaceError, match="link"):
        assetgen.workspace_root()


def test_one_relative_path_names_one_file_in_every_artifact_tool(home, tmp_path, monkeypatch):
    import server

    pack = assetgen.generate_pack("l1-same", "2d", "arcane", 7)
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(home / "assetgen"))
    assert _inside(pack["root"], home / "assetgen")
    # A stale decoy at the same relative path under the process working directory.
    decoy = tmp_path / "cwd" / "artifacts" / "generated" / "l1-same"
    decoy.mkdir(parents=True)
    for name in ("tiles.png", "pickup.wav", "document.docx"):
        (decoy / name).write_bytes(b"decoy")
    monkeypatch.chdir(tmp_path / "cwd")
    rel = "artifacts/generated/l1-same/"
    assert "artifact verification: PASS" in server.artifact_verify(rel[:-1])
    image = server.image_inspect(rel + "tiles.png")
    assert "PNG" in image and "unknown" not in image
    media = server.media_inspect(rel + "pickup.wav")
    assert "refused" not in media and "wav" in media.lower()
    document = server.document_extract(rel + "document.docx")
    assert "refused" not in document
