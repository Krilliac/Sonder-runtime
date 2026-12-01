"""The generic file tools do not reach project folders (design B8/Q6, lane L19).

``<default_workspace_root>/projects`` and every root a registered provider names
are refused for reads and mutations, by name, by link spelling and by hard-link
identity, unless the user lists that folder (or a folder inside it) as a file
root.  Everything else under the default workspace behaves as before.
"""
import os
import subprocess
from pathlib import Path

import pytest

import sonder_runtime.adapters.filesystem.file_ops as file_ops
import sonder_runtime.adapters.filesystem.workbench as workbench
from sonder_runtime.platform import paths as runtime_paths

NEEDLE = "zebra-needle-7431"


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.ws = tmp_path / "ws"
        self.projects = self.ws / "projects"
        self.alpha = self.projects / "alpha_project_long"
        self.beta = self.projects / "beta_project_long"
        self.notes = self.ws / "notes"
        for folder in (self.alpha, self.beta, self.notes):
            folder.mkdir(parents=True)
        self.secret = self.alpha / "project_file.txt"
        self.secret.write_text(NEEDLE + " inside alpha", encoding="utf-8")
        (self.beta / "other.txt").write_text(NEEDLE + " inside beta", encoding="utf-8")
        self.project_file = self.secret
        self.ordinary = self.notes / "plain.txt"
        self.ordinary.write_text(NEEDLE + " ordinary", encoding="utf-8")

    def roots(self, monkeypatch, *extra):
        monkeypatch.setenv(
            "SONDER_FILE_ROOTS", os.pathsep.join(str(item) for item in (self.ws, *extra)),
        )


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(tmp_path)
    monkeypatch.setattr(file_ops, "workspace_root", lambda: tmp_path / "checkout")
    monkeypatch.setattr(file_ops.sonder_paths, "default_home", lambda: tmp_path / "state")
    monkeypatch.delenv("SONDER_FILE_ROOTS_FILE", raising=False)
    monkeypatch.delenv("SONDER_FILE_BYPASS", raising=False)
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", str(w.ws))
    w.roots(monkeypatch)
    registered = []
    original = file_ops.register_protected_roots_provider

    def register(provider):
        registered.append(provider)
        original(provider)

    w.register = register
    yield w
    for provider in registered:
        file_ops.unregister_protected_roots_provider(provider)


def refused(action):
    with pytest.raises(PermissionError, match="project"):
        action()


def test_default_projects_root_is_a_path_only(tmp_path):
    root = runtime_paths.default_projects_root(env={"SONDER_DEFAULT_WORKSPACE_ROOT": str(tmp_path / "w")})
    assert root == tmp_path / "w" / "projects"
    assert not root.exists()


def test_direct_path_refused_for_every_generic_tool(world):
    target = str(world.secret)
    refused(lambda: file_ops.read_file(target))
    refused(lambda: file_ops.write_file(target, "x", mode="overwrite"))
    refused(lambda: file_ops.write_file(str(world.alpha / "new.txt"), "x"))
    refused(lambda: file_ops.edit_file(target, NEEDLE, "x"))
    refused(lambda: file_ops.make_directory(str(world.alpha / "sub")))
    refused(lambda: file_ops.delete_path(target, dry_run=False, confirm="DELETE %s" % world.secret.resolve()))
    refused(lambda: file_ops.copy_file(str(world.ordinary), str(world.alpha / "copy.txt")))
    refused(lambda: file_ops.copy_file(target, str(world.notes / "copy.txt")))
    refused(lambda: file_ops.move_file(target, str(world.notes / "moved.txt")))
    refused(lambda: file_ops.inspect_data(target))
    refused(lambda: file_ops.find_files("*", str(world.alpha)))
    refused(lambda: workbench.text_search(NEEDLE, root=str(world.alpha)))
    refused(lambda: file_ops.require_read_access(target))
    refused(lambda: file_ops.resolve_repository_read_path(target))
    with pytest.raises(file_ops.BatchWriteError) as caught:
        file_ops.batch_write_files([
            {"path": str(world.alpha / "b.txt"), "content": "x", "mode": "create"},
        ])
    assert "project" in str(caught.value.report["results"][0]).lower()
    assert world.secret.read_text(encoding="utf-8").startswith(NEEDLE)
    assert not (world.alpha / "new.txt").exists()
    assert not (world.alpha / "b.txt").exists()


def test_developer_token_and_bypass_do_not_unlock(world):
    refused(lambda: file_ops.write_file(str(world.secret), "x", mode="overwrite", developer_authorized=True))
    refused(lambda: file_ops.read_file(str(world.secret), developer_authorized=True))
    refused(lambda: file_ops.read_file(str(world.secret), bypass=True))
    refused(lambda: file_ops.write_file(str(world.secret), "x", mode="overwrite", bypass=True))


def test_relative_path_with_dotdot_refused(world, monkeypatch):
    monkeypatch.setattr(file_ops, "workspace_root", lambda: world.notes)
    refused(lambda: file_ops.read_file("../projects/alpha_project_long/project_file.txt"))
    refused(lambda: file_ops.read_file("./../notes/../projects/alpha_project_long/project_file.txt"))


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive file names are a Windows rule")
def test_case_variant_refused(world):
    variant = str(world.secret).replace("projects", "PROJECTS").replace("alpha", "ALPHA")
    refused(lambda: file_ops.read_file(variant))
    refused(lambda: file_ops.write_file(variant, "x", mode="overwrite"))


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are a Windows feature")
def test_short_name_spelling_refused(world):
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(world.secret), buf, 1024)
    short = buf.value
    if not short or "~" not in short:
        pytest.skip("8.3 short names are disabled on this volume")
    refused(lambda: file_ops.read_file(short))
    refused(lambda: file_ops.write_file(short, "x", mode="overwrite"))


def test_junction_into_projects_refused(world):
    link = world.notes / "jn"
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(world.alpha), str(link))
        except Exception:
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(world.alpha)],
                capture_output=True,
            )
            if made.returncode != 0:
                pytest.skip("cannot create a junction here")
    else:
        try:
            os.symlink(world.alpha, link, target_is_directory=True)
        except OSError:
            pytest.skip("cannot create a link here")
    refused(lambda: file_ops.read_file(str(link / "project_file.txt")))
    refused(lambda: file_ops.write_file(str(link / "project_file.txt"), "x", mode="overwrite"))
    refused(lambda: file_ops.find_files("*", str(link)))
    assert world.secret.read_text(encoding="utf-8").startswith(NEEDLE)


def test_symlink_into_projects_refused(world):
    link = world.notes / "sl.txt"
    try:
        os.symlink(world.secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("creating a symlink needs a privilege this account lacks")
    refused(lambda: file_ops.read_file(str(link)))
    refused(lambda: file_ops.write_file(str(link), "x", mode="overwrite"))


def test_hard_link_to_a_project_file_refused(world):
    link = world.notes / "hard.txt"
    try:
        os.link(world.secret, link)
    except OSError:
        pytest.skip("hard links are not available here")
    refused(lambda: file_ops.read_file(str(link)))
    refused(lambda: file_ops.write_file(str(link), "x", mode="overwrite"))
    hits = workbench.text_search(NEEDLE, root=str(world.notes), include_ignored=True)
    assert any("plain.txt" in match["path"] for match in hits["matches"])
    assert all("hard.txt" not in match["path"] for match in hits["matches"])
    assert all("inside alpha" not in match["text"] for match in hits["matches"])


def test_hard_link_with_no_project_alias_still_reads(world):
    plain = world.notes / "twin.txt"
    try:
        os.link(world.ordinary, plain)
    except OSError:
        pytest.skip("hard links are not available here")
    assert NEEDLE in file_ops.read_file(str(plain))["text"]


def test_text_search_from_the_workspace_skips_projects(world):
    out = workbench.text_search(NEEDLE, root=str(world.ws), include_ignored=True)
    paths = [match["path"] for match in out["matches"]]
    assert any("plain.txt" in item for item in paths)
    dump = repr(out)
    assert "inside alpha" not in dump and "inside beta" not in dump
    assert "project_file" not in dump and "other.txt" not in dump and "alpha_project_long" not in dump


def test_directory_walks_from_the_workspace_skip_projects(world):
    found = file_ops.find_files("*", str(world.ws), include_ignored=True)
    dump = repr(found)
    assert "plain.txt" in dump
    assert "alpha_project_long" not in dump and "project_file" not in dump
    tree = repr(workbench.directory_tree(str(world.ws), include_ignored=True))
    assert "alpha_project_long" not in tree and "project_file" not in tree
    inventory = repr(workbench.workspace_inventory(str(world.ws), include_ignored=True))
    assert "alpha_project_long" not in inventory and "project_file" not in inventory


def test_ordinary_workspace_files_unaffected(world):
    assert NEEDLE in file_ops.read_file(str(world.ordinary))["text"]
    file_ops.write_file(str(world.notes / "fresh.txt"), "hello")
    file_ops.edit_file(str(world.notes / "fresh.txt"), "hello", "bye")
    assert (world.notes / "fresh.txt").read_text(encoding="utf-8") == "bye"
    file_ops.copy_file(str(world.notes / "fresh.txt"), str(world.notes / "fresh2.txt"))
    assert file_ops.find_files("fresh*", str(world.notes))["results"]
    # A name that merely contains the word is not the projects folder.
    other = world.ws / "my_projects"
    other.mkdir()
    file_ops.write_file(str(other / "ok.txt"), "fine")
    sibling = world.ws / "projects2"
    sibling.mkdir()
    file_ops.write_file(str(sibling / "ok.txt"), "fine")


def test_projects_folder_is_not_created_as_a_side_effect(world, tmp_path, monkeypatch):
    bare = tmp_path / "bare_ws"
    bare.mkdir()
    (bare / "x.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("SONDER_DEFAULT_WORKSPACE_ROOT", str(bare))
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(bare))
    refused(lambda: file_ops.write_file(str(bare / "projects" / "p" / "f.txt"), "x"))
    refused(lambda: file_ops.read_file(str(bare / "projects" / "p" / "f.txt")))
    file_ops.find_files("*", str(bare))
    workbench.text_search("x", root=str(bare))
    assert not (bare / "projects").exists()


def test_listing_the_projects_folder_unlocks_it(world, monkeypatch):
    world.roots(monkeypatch, world.projects)
    assert NEEDLE in file_ops.read_file(str(world.secret))["text"]
    file_ops.write_file(str(world.alpha / "made.txt"), "ok")
    assert (world.alpha / "made.txt").read_text(encoding="utf-8") == "ok"
    out = workbench.text_search(NEEDLE, root=str(world.projects), include_ignored=True)
    assert out["matches"]
    names = repr(file_ops.find_files("*", str(world.projects), include_ignored=True))
    assert "project_file" in names


def test_listing_a_subfolder_unlocks_only_that_subfolder(world, monkeypatch):
    world.roots(monkeypatch, world.alpha)
    assert NEEDLE in file_ops.read_file(str(world.secret))["text"]
    refused(lambda: file_ops.read_file(str(world.beta / "other.txt")))


def test_listing_only_the_workspace_does_not_unlock(world, monkeypatch):
    world.roots(monkeypatch, world.ws, str(world.ws) + os.sep)
    refused(lambda: file_ops.read_file(str(world.secret)))


def test_extra_roots_never_unlock_even_with_bypass_or_a_developer_token(world):
    target = str(world.project_file)
    extra = str(world.projects)
    refused(lambda: file_ops.read_file(target, extra_roots=extra, bypass=True))
    refused(lambda: file_ops.read_file(target, extra_roots=extra, developer_authorized=True))
    refused(lambda: file_ops.write_file(target, "x", mode="overwrite", extra_roots=extra, bypass=True))
    refused(lambda: file_ops.write_file(
        target, "x", mode="overwrite", extra_roots=extra, bypass=True, developer_authorized=True,
    ))
    refused(lambda: file_ops.resolve_repository_read_path(target, extra_roots=extra))
    refused(lambda: workbench.text_search(NEEDLE, root=str(world.projects), extra_roots=extra, bypass=True))
    assert world.project_file.read_text(encoding="utf-8").startswith(NEEDLE)


def test_a_one_shot_reach_scope_unlocks(world):
    with file_ops.reach_scope(lambda: str(world.projects)):
        assert NEEDLE in file_ops.read_file(str(world.project_file))["text"]
    refused(lambda: file_ops.read_file(str(world.project_file)))


def test_recursive_delete_of_an_ancestor_is_refused_even_with_a_developer_token(world):
    refused(lambda: file_ops.delete_path(
        str(world.ws), recursive=True, dry_run=False, confirm="DELETE %s" % world.ws.resolve(),
        developer_authorized=True,
    ))
    refused(lambda: file_ops.delete_path(
        str(world.projects), recursive=True, dry_run=False, confirm="DELETE %s" % world.projects.resolve(),
        developer_authorized=True,
    ))
    assert world.project_file.exists()


# ---- linked project folders through the provider hook -------------------------------------

@pytest.fixture
def linked(world, monkeypatch):
    folder = world.tmp / "elsewhere" / "my_game_folder"
    folder.mkdir(parents=True)
    (folder / "main.txt").write_text(NEEDLE + " linked", encoding="utf-8")
    world.roots(monkeypatch, folder.parent)
    world.register(lambda: [str(folder)])
    world.linked = folder
    return folder


def test_linked_root_is_refused_when_registered(linked, world):
    refused(lambda: file_ops.read_file(str(linked / "main.txt")))
    refused(lambda: file_ops.write_file(str(linked / "main.txt"), "x", mode="overwrite"))
    refused(lambda: file_ops.write_file(str(linked / "new.txt"), "x"))
    refused(lambda: file_ops.find_files("*", str(linked)))
    assert file_ops.protected_project_roots()[-1] == file_ops._resolve_best_effort(linked)
    out = workbench.text_search(NEEDLE, root=str(linked.parent), include_ignored=True)
    assert "main.txt" not in repr(out) and "linked" not in repr(out["matches"])
    assert "my_game_folder" not in repr(file_ops.find_files("*", str(linked.parent), include_ignored=True))


def test_linked_root_is_allowed_again_when_listed(linked, world, monkeypatch):
    world.roots(monkeypatch, linked)
    assert NEEDLE in file_ops.read_file(str(linked / "main.txt"))["text"]
    file_ops.write_file(str(linked / "new.txt"), "ok")


def test_linked_root_by_hard_link_spelling(linked, world):
    link = linked.parent / "alias.txt"
    try:
        os.link(linked / "main.txt", link)
    except OSError:
        pytest.skip("hard links are not available here")
    refused(lambda: file_ops.read_file(str(link)))
    refused(lambda: file_ops.write_file(str(link), "x", mode="overwrite"))


def test_linked_root_by_junction_spelling(linked, world):
    link = world.notes / "linked_jn"
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(linked), str(link))
        except Exception:
            pytest.skip("cannot create a junction here")
    else:
        try:
            os.symlink(linked, link, target_is_directory=True)
        except OSError:
            pytest.skip("cannot create a link here")
    refused(lambda: file_ops.read_file(str(link / "main.txt")))
    with pytest.raises(PermissionError):
        file_ops.write_file(str(link / "main.txt"), "x", mode="overwrite")


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive file names are a Windows rule")
def test_linked_root_case_variant(linked):
    refused(lambda: file_ops.read_file(str(linked / "main.txt").upper()))


def test_no_provider_protects_only_the_default_root(world, monkeypatch):
    other = world.tmp / "elsewhere" / "my_game_folder"
    other.mkdir(parents=True)
    (other / "main.txt").write_text("plain", encoding="utf-8")
    world.roots(monkeypatch, other.parent)
    assert file_ops.protected_project_roots() == (file_ops._resolve_best_effort(world.projects),)
    assert file_ops.read_file(str(other / "main.txt"))["text"] == "plain"
    file_ops.write_file(str(other / "new.txt"), "fine")
    refused(lambda: file_ops.read_file(str(world.secret)))


def test_provider_failure_after_success_keeps_the_last_list_and_logs_once(world, caplog):
    folder = world.tmp / "elsewhere" / "my_game_folder"
    folder.mkdir(parents=True)
    (folder / "main.txt").write_text("linked", encoding="utf-8")
    state = {"fail": False}

    def provider():
        if state["fail"]:
            raise RuntimeError("registry unreadable")
        return [str(folder)]

    world.register(provider)
    refused(lambda: file_ops.read_file(str(folder / "main.txt")))
    state["fail"] = True
    with caplog.at_level("WARNING", logger=file_ops.__name__):
        for _ in range(3):
            refused(lambda: file_ops.read_file(str(folder / "main.txt")))
            refused(lambda: file_ops.write_file(str(folder / "main.txt"), "x", mode="overwrite"))
            refused(lambda: file_ops.read_file(str(world.secret)))
    warnings = [record for record in caplog.records if "protected roots provider failed" in record.message]
    assert len(warnings) == 1 and "last good list" in warnings[0].message
    # Ordinary mutations keep working: the last list still classifies every path.
    file_ops.write_file(str(world.notes / "still_fine.txt"), "ok")
    state["fail"] = False
    refused(lambda: file_ops.read_file(str(folder / "main.txt")))


def test_provider_that_never_answered_refuses_mutations_but_keeps_ordinary_reads(world):
    def provider():
        raise RuntimeError("registry unreadable")

    world.register(provider)
    with pytest.raises(PermissionError, match="protected folder registry"):
        file_ops.write_file(str(world.notes / "b.txt"), "x")
    with pytest.raises(file_ops.BatchWriteError) as caught:
        file_ops.batch_write_files([{"path": str(world.notes / "c.txt"), "content": "x", "mode": "create"}])
    assert "protected folder registry" in str(caught.value.report["results"][0])
    assert not (world.notes / "b.txt").exists() and not (world.notes / "c.txt").exists()
    assert NEEDLE in file_ops.read_file(str(world.ordinary))["text"]
    refused(lambda: file_ops.read_file(str(world.secret)))


def test_provider_returning_a_bad_entry_counts_as_a_failure(world):
    world.register(lambda: ["relative/path"])
    with pytest.raises(PermissionError, match="protected folder registry"):
        file_ops.write_file(str(world.notes / "z.txt"), "x")


def test_register_requires_a_callable():
    with pytest.raises(TypeError):
        file_ops.register_protected_roots_provider("nope")


def test_an_empty_provider_answer_drops_the_earlier_roots(world):
    folder = world.tmp / "elsewhere" / "my_game_folder"
    folder.mkdir(parents=True)
    state = {"roots": [str(folder)]}
    world.register(lambda: list(state["roots"]))
    assert file_ops._resolve_best_effort(folder) in file_ops.protected_project_roots()
    state["roots"] = []
    assert file_ops._resolve_best_effort(folder) not in file_ops.protected_project_roots()


# ---- tools that write through the read resolvers (provider never answered) -------------------

@pytest.fixture
def unknown_registry(world, monkeypatch):
    folder = world.tmp / "elsewhere" / "linked"
    folder.mkdir(parents=True)
    world.roots(monkeypatch, folder.parent)

    def provider():
        raise RuntimeError("registry down")

    world.register(provider)
    world.linked = folder
    return folder


def test_json_patch_apply_refused_while_the_registry_never_answered(unknown_registry):
    import sonder_runtime.adapters.filesystem.json_patch as json_patch

    target = unknown_registry / "data.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    with pytest.raises(PermissionError, match="protected folder registry"):
        json_patch.patch_json(
            str(target), [{"op": "replace", "path": "/a", "value": 2}], mode="apply",
        )
    assert target.read_text(encoding="utf-8") == '{"a": 1}'


def test_text_patch_apply_refused_while_the_registry_never_answered(unknown_registry):
    import sonder_runtime.adapters.filesystem.text_patch as text_patch

    target = unknown_registry / "t.txt"
    target.write_text("hello\n", encoding="utf-8")
    patch = "--- a/t.txt\n+++ b/t.txt\n@@ -1 +1 @@\n-hello\n+patched\n"
    with pytest.raises(PermissionError, match="protected folder registry"):
        text_patch.text_patch(str(unknown_registry), patch, apply=True)
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_archive_extract_and_create_refused_while_the_registry_never_answered(unknown_registry, world):
    import zipfile

    import archive_create
    import sonder_runtime.adapters.inspection.archive_tools as archive_tools

    bundle = world.notes / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("a.txt", "a")
    with pytest.raises(PermissionError, match="protected folder registry"):
        archive_tools.extract_archive(str(bundle), str(unknown_registry / "out"))
    assert not (unknown_registry / "out").exists()
    (unknown_registry / "src.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError, match="protected folder registry"):
        archive_create.create_archive(str(unknown_registry), ["src.txt"], "made.zip")
    assert not (unknown_registry / "made.zip").exists()


def test_data_convert_output_refused_while_the_registry_never_answered(unknown_registry):
    import data_convert

    source = unknown_registry / "in.json"
    source.write_text('[{"name": "a", "id": 1}]', encoding="utf-8")
    with pytest.raises(Exception, match="protected folder registry"):
        data_convert.convert_data(source, unknown_registry / "out.csv", ["name", "id"], apply=True)
    assert not (unknown_registry / "out.csv").exists()


def test_json_patch_refuses_a_listed_registry_folder_until_the_user_lists_it(world, monkeypatch):
    import sonder_runtime.adapters.filesystem.json_patch as json_patch

    folder = world.tmp / "elsewhere" / "linked"
    folder.mkdir(parents=True)
    target = folder / "data.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    world.roots(monkeypatch, folder.parent)
    world.register(lambda: [str(folder)])
    with pytest.raises(PermissionError, match="project"):
        json_patch.patch_json(str(target), [{"op": "replace", "path": "/a", "value": 2}], mode="apply")
    world.roots(monkeypatch, folder)
    json_patch.patch_json(str(target), [{"op": "replace", "path": "/a", "value": 2}], mode="apply")
    assert '"a": 2' in target.read_text(encoding="utf-8")


# ---- hard-link identity: cost and false positives --------------------------------------------

def _hard_pair(directory, name):
    first = directory / (name + ".txt")
    first.write_text(NEEDLE + " " + name, encoding="utf-8")
    second = directory / (name + "_l.txt")
    try:
        os.link(first, second)
    except OSError:
        pytest.skip("hard links are not available here")
    return first, second


def test_hard_linked_files_outside_the_folder_do_not_rescan_the_root(world, monkeypatch):
    big = world.alpha / "big"
    big.mkdir()
    for index in range(300):
        (big / ("f%04d" % index)).touch()
    store = world.notes / "store"
    store.mkdir()
    pairs = [_hard_pair(store, "m%d" % index) for index in range(8)]
    projects = world.projects.resolve()
    scans = []
    real = os.scandir

    def counting(path="."):
        resolved = Path(path).resolve()
        if resolved == projects or projects in resolved.parents:
            scans.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", counting)
    # Freeze the caches' clock so a slow host cannot let the index TTL lapse mid-run.
    monkeypatch.setattr(file_ops, "_monotonic", lambda: 1000.0)
    file_ops._LINK_INDEX.clear()
    file_ops._ROOTS_SNAPSHOT = None
    with file_ops.read_policy_snapshot():  # the control-plane inventory is not what is measured
        for first, second in pairs:
            assert NEEDLE in file_ops.read_file(str(first))["text"]
            assert NEEDLE in file_ops.read_file(str(second))["text"]
    workbench.text_search(NEEDLE, root=str(world.notes), include_ignored=True)
    if os.name == "nt":
        assert scans == []
    else:
        # One index build walks each folder once (4 folders here), not once per file.
        assert len(scans) <= 6


def test_a_hard_linked_file_outside_a_huge_folder_is_still_readable(world, monkeypatch):
    for index in range(40):
        (world.alpha / ("f%02d" % index)).touch()
    monkeypatch.setattr(file_ops, "_HARD_LINK_SCAN_LIMIT", 10)
    first, _second = _hard_pair(world.notes, "outside")
    assert NEEDLE in file_ops.read_file(str(first))["text"]
    if os.name != "nt":
        with pytest.raises(PermissionError, match="could not rule out a hard link"):
            file_ops.write_file(str(first), "x", mode="overwrite")


def test_a_hard_link_into_the_folder_is_refused(world):
    first = world.alpha / "shared.txt"
    first.write_text(NEEDLE, encoding="utf-8")
    outside = world.notes / "shared_out.txt"
    try:
        os.link(first, outside)
    except OSError:
        pytest.skip("hard links are not available here")
    refused(lambda: file_ops.read_file(str(outside)))


@pytest.mark.skipif(os.name != "nt", reason="the Windows name-listing branch")
def test_unreadable_link_names_let_reads_through_and_refuse_writes(world, monkeypatch):
    first, _second = _hard_pair(world.notes, "unlisted")
    monkeypatch.setattr(file_ops, "_windows_link_names", lambda path: None)
    assert NEEDLE in file_ops.read_file(str(first))["text"]
    with pytest.raises(PermissionError, match="could not rule out a hard link") as caught:
        file_ops.write_file(str(first), "x", mode="overwrite")
    assert "other names could not be read" in str(caught.value)
    assert NEEDLE in first.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="the POSIX index branch")
def test_a_too_large_folder_names_its_cause(world, monkeypatch):
    for index in range(40):
        (world.alpha / ("f%02d" % index)).touch()
    monkeypatch.setattr(file_ops, "_HARD_LINK_SCAN_LIMIT", 10)
    first, _second = _hard_pair(world.notes, "outside2")
    with pytest.raises(PermissionError, match="too large to index"):
        file_ops.write_file(str(first), "x", mode="overwrite")


@pytest.mark.skipif(os.name != "nt", reason="the Windows volume prefix")
def test_the_volume_prefix_is_the_drive_for_an_ordinary_path(world):
    prefix = file_ops._windows_volume_prefix(world.notes)
    assert prefix.upper() == os.path.splitdrive(str(world.notes))[0].upper()
