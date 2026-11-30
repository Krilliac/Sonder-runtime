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
    from sonder_runtime.adapters import asset_workspace

    pack = assetgen.generate_pack("l1-pack", "2d", "arcane", 7)
    assert _inside(pack["root"], home / "assetgen")
    assert asset_workspace.rebase("artifacts/generated/l1-pack") == os.path.join(
        assetgen.workspace_root(), "artifacts", "generated", "l1-pack")
    assert asset_workspace.rebase("notes/readme.md") == "notes/readme.md"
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

# --- one read chokepoint for the asset workspace (round 4) -------------------------

import hashlib  # noqa: E402
import json  # noqa: E402
import types  # noqa: E402

from sonder_runtime.adapters import asset_workspace  # noqa: E402
from sonder_runtime.adapters.filesystem import file_ops  # noqa: E402

REL = "artifacts/generated/"


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def pack(home, monkeypatch):
    """A generated pack in the default workspace, with no broad read root configured."""
    monkeypatch.delenv("SONDER_FILE_ROOTS", raising=False)
    monkeypatch.delenv("SONDER_FILE_ROOTS_FILE", raising=False)
    return Path(assetgen.generate_pack("l1-pack", "2d", "arcane", 7)["root"])


@pytest.fixture
def evil(home, tmp_path, monkeypatch):
    """A junction under artifacts/generated pointing at a .ssh folder holding real files."""
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(tmp_path))
    source = Path(assetgen.generate_pack("l1-src", "2d", "arcane", 7)["root"])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    for name in ("tiles.png", "pickup.wav", "document.docx"):
        shutil.copyfile(source / name, ssh / name)
    link = Path(assetgen.workspace_root()) / "artifacts" / "generated" / "evil"
    make_link(link, ssh)
    return types.SimpleNamespace(link=link, ssh=ssh, sha=_sha(ssh / "tiles.png"))


def test_junction_to_credential_folder_refused_through_the_server(evil):
    import server

    with pytest.raises(PermissionError):  # control: the guard refuses the real location
        file_ops.require_read_access(str(evil.ssh / "tiles.png"))
    out = server.image_inspect(REL + "evil/tiles.png")
    assert out.startswith("ERROR") and "credential store" in out
    assert evil.sha not in out


def test_junction_to_credential_folder_refused_through_the_executor(evil):
    from sonder_runtime.adapters.tool_executor import ToolExecutorAdapter
    from sonder_runtime.application.context import local_owner_context
    from sonder_runtime.application.ports.tool_executor import ToolCall

    executor = ToolExecutorAdapter()
    context = local_owner_context(correlation_id="l1")
    for arguments in ({"path": REL + "evil/tiles.png"},
                      {"path": REL + "evil/tiles.png", "developer_authorized": True}):
        result = executor.execute(ToolCall(tool="image_inspect", arguments=arguments), context)
        assert result.ok is False
        assert evil.sha not in (result.output or "")
        assert evil.sha not in json.dumps(result.evidence or {}, default=str)


def _tool_calls(server, spelling):
    return {
        "image_inspect": lambda: server.image_inspect(spelling + "/tiles.png"),
        "media_inspect": lambda: server.media_inspect(spelling + "/pickup.wav"),
        "document_extract": lambda: server.document_extract(spelling + "/document.docx"),
        "artifact_ground": lambda: server.artifact_ground(spelling),
        "artifact_verify": lambda: server.artifact_verify(spelling),
    }


def _refused(out: str) -> bool:
    lowered = out.lower()
    return any(word in lowered for word in ("error", "refused", "rejected", "outside"))


def test_junction_refused_by_all_five_tools_without_a_broad_root(evil, monkeypatch):
    import server

    monkeypatch.delenv("SONDER_FILE_ROOTS")
    good = Path(assetgen.generate_pack("l1-good", "2d", "arcane", 7)["root"])
    assert "PNG" in server.image_inspect(REL + good.name + "/tiles.png")  # control: the workspace itself is readable
    for spelling in (REL + "evil", str(evil.link)):
        for tool, call in _tool_calls(server, spelling).items():
            out = call()
            assert evil.sha not in out, (tool, spelling)
            assert _refused(out) and "verification: pass" not in out.lower(), (tool, spelling, out)


def test_default_config_all_five_tools_read_the_pack_and_prefer_it_to_a_checkout_decoy(
    pack, tmp_path, monkeypatch
):
    import server

    assert not file_ops.inside_allowed_roots(pack)  # the pack is NOT a general read root
    fake = tmp_path / "fake-checkout"
    decoy = fake / "artifacts" / "generated" / pack.name
    decoy.mkdir(parents=True)
    for name in ("tiles.png", "pickup.wav", "document.docx", "manifest.json"):
        (decoy / name).write_bytes(b"decoy-" + name.encode())
    monkeypatch.setattr(file_ops, "workspace_root", lambda: fake)
    real = {name: _sha(pack / name) for name in ("tiles.png", "pickup.wav", "document.docx")}
    for spelling in (REL + pack.name, str(pack)):
        verified = server.artifact_verify(spelling)
        assert "artifact verification: PASS" in verified and str(pack) in verified
        ground = server.artifact_ground(spelling)
        assert not ground.startswith("ERROR") and "decoy" not in ground.lower(), ground
        image = server.image_inspect(spelling + "/tiles.png")
        assert real["tiles.png"] in image and "PNG" in image
        assert real["pickup.wav"] in server.media_inspect(spelling + "/pickup.wav")
        assert real["document.docx"] in server.document_extract(spelling + "/document.docx")


def test_workspace_is_readable_but_never_writable_or_generally_readable(pack):
    import sqlite3

    import server
    import sqlite_mutate

    import_ok = server.image_inspect(REL + pack.name + "/tiles.png")  # positive control: readable
    assert "PNG" in import_ok
    with pytest.raises(PermissionError, match="outside allowed roots"):
        file_ops.write_file(str(pack / "x.txt"), "x")
    with pytest.raises(PermissionError, match="outside allowed roots"):
        file_ops.read_file(str(pack / "manifest.json"))
    database = pack / "data.db"
    connection = sqlite3.connect(str(database))
    connection.execute("create table t (a)")
    connection.commit()
    connection.close()
    with pytest.raises(Exception, match="outside allowed roots"):
        sqlite_mutate.mutate_sqlite(str(database), "INSERT INTO t (a) VALUES (?)", "[1]", mode="preview")
    (pack / ".env").write_text("SECRET=1")  # regression guard, not a RED proof
    assert server.image_inspect(str(pack / ".env")).startswith("ERROR")


def test_native_executor_matches_the_server_without_importing_assetgen(pack, tmp_path):
    import server

    expected = _sha(pack / "tiles.png")
    relative = REL + pack.name + "/tiles.png"
    assert expected in server.image_inspect(relative)
    script = "\n".join([
        "import sys, json",
        "sys.path.insert(0, %r)" % str(ROOT),
        "from sonder_runtime.adapters.tool_executor import ToolExecutorAdapter",
        "from sonder_runtime.application.context import local_owner_context",
        "from sonder_runtime.application.ports.tool_executor import ToolCall",
        "assert 'assetgen' not in sys.modules",
        "r = ToolExecutorAdapter().execute(ToolCall(tool='image_inspect', arguments={'path': %r}),"
        " local_owner_context(correlation_id='n'))" % relative,
        "assert 'assetgen' not in sys.modules",
        "print(json.dumps({'ok': r.ok, 'out': r.output}))",
    ])
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          cwd=str(tmp_path), env=dict(os.environ))
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True and expected in payload["out"]


def test_rebase_fails_closed_and_names_the_legacy_location(home, tmp_path, monkeypatch):
    import server
    from sonder_runtime.platform import paths

    monkeypatch.delenv("SONDER_FILE_ROOTS", raising=False)
    fake = tmp_path / "fake-checkout"
    legacy = fake / "artifacts" / "generated" / "old-pack"
    legacy.mkdir(parents=True)
    (legacy / "tiles.png").write_bytes(b"old")
    monkeypatch.setattr(file_ops, "workspace_root", lambda: fake)
    for out in (server.artifact_verify(REL + "old-pack"), server.image_inspect(REL + "old-pack/tiles.png")):
        assert out.startswith("ERROR") and "older pack" in out
        assert str(legacy) in out and str(home / "assetgen") in out
    assert asset_workspace.rebase("notes/a.md") == "notes/a.md"
    monkeypatch.setattr(paths, "default_workspace_root", lambda **_: None)
    with pytest.raises(assetgen.AssetWorkspaceError):
        asset_workspace.rebase(REL + "x")
    for tool, call in _tool_calls(server, REL + "x").items():
        assert _refused(call()), tool


def test_absolute_paths_keep_the_roots_rule(home, tmp_path, monkeypatch):
    import server

    allowed = tmp_path / "roots"
    (allowed / "ws").mkdir(parents=True)
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(allowed))
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(allowed / "ws"))
    inside = Path(assetgen.generate_pack("l1-abs", "2d", "arcane", 7)["root"])
    for tool, call in _tool_calls(server, str(inside)).items():
        out = call()
        assert not _refused(out), (tool, out)
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("tiles.png", "pickup.wav", "document.docx", "manifest.json"):
        shutil.copyfile(inside / name, outside / name)
    for tool, call in _tool_calls(server, str(outside)).items():
        out = call()
        assert _refused(out) and "verification: pass" not in out.lower(), (tool, out)


def test_check_root_refuses_projects_credential_pathsep_and_network_overrides(home, tmp_path, monkeypatch):
    bad = [
        home / "projects" / "ws",
        tmp_path / ".ssh" / "ws",
        tmp_path / ("a" + os.pathsep + "b"),
    ]
    for path in bad:
        path.mkdir(parents=True, exist_ok=True)
    for path in bad:
        monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(path))
        with pytest.raises(assetgen.AssetWorkspaceError):
            assetgen.workspace_root()
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", "\\\\server\\share\\ws")
    with pytest.raises(assetgen.AssetWorkspaceError):
        assetgen.workspace_root()


def test_override_refuses_a_drive_root(home, monkeypatch):
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", os.path.abspath(os.sep))
    with pytest.raises(assetgen.AssetWorkspaceError, match="root"):
        assetgen.workspace_root()
    if os.name == "nt":
        monkeypatch.setenv("SONDER_ASSET_WORKSPACE", os.path.splitdrive(os.getcwd())[0] + "\\")
        with pytest.raises(assetgen.AssetWorkspaceError, match="root"):
            assetgen.workspace_root()


def test_override_refuses_the_user_home_itself_but_not_a_folder_in_it(home, tmp_path, monkeypatch):
    fake_home = tmp_path / "fakehome"
    (fake_home / "stuff").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(fake_home))
    with pytest.raises(assetgen.AssetWorkspaceError, match="home"):
        assetgen.workspace_root()
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(fake_home / "stuff"))
    assert assetgen.workspace_root() == str(fake_home / "stuff")


def test_override_refuses_a_folder_that_contains_the_projects_folder(home, monkeypatch):
    (home / "projects").mkdir(parents=True)
    for override in (home, home.parent):
        monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(override))
        with pytest.raises(assetgen.AssetWorkspaceError, match="projects"):
            assetgen.workspace_root()
    sibling = home / "assetgen-elsewhere"
    sibling.mkdir()
    monkeypatch.setenv("SONDER_ASSET_WORKSPACE", str(sibling))
    assert assetgen.workspace_root() == str(sibling)


def test_reads_never_create_the_default_workspace(home, monkeypatch):
    monkeypatch.delenv("SONDER_ASSET_WORKSPACE", raising=False)
    root = assetgen.read_workspace_root()
    assert root == str(home / "assetgen")
    assert not (home / "assetgen").exists() and not home.exists()
    assert asset_workspace.read_root() == root
    assert not (home / "assetgen").exists()
    assert asset_workspace.rebase("artifacts/generated/x.png") == os.path.join(
        root, "artifacts", "generated", "x.png"
    )
    assert not (home / "assetgen").exists()
    assetgen.workspace_root()
    assert (home / "assetgen").is_dir()
