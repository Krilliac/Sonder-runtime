"""RED tests for the update-bundle security/robustness findings (items 4 and 7).

Item 4: the operator-supplied bundle path is re-read for trust, hash and
extraction (TOCTOU); ``verify_tree`` accepts files the manifest never listed
and ignores ``mode``; the migrate subprocess puts the release directory first
on ``PYTHONPATH`` and imports ``site`` from it.

Item 7: an exception in the downloading/verified/staged/preflight/backing_up
phases strands the plan in a non-terminal state, and a retry of the same bundle
after a rolled-back install raises because the release directory still exists.

The tests are behavioural: they drive ``UpdateManager.import_offline`` and
``UpdateManager.install`` against a tiny stdlib-only stub release, so they do
not depend on how a fix is implemented.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import site
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import sonder_runtime.adapters.updates.engine as engine
import sonder_runtime.adapters.updates.service as updates_service
from sonder_runtime.adapters.updates.engine import UpdateManager, confirm_nonce_for
from sonder_runtime.adapters.updates.service import (
    BundleManifest,
    UpdateError,
    build_bundle,
    safe_extract,
)
from sonder_runtime.platform import paths as runtime_paths

COMMIT = "feedface00112233"  # fixed so every install of one bundle targets one release dir

# A release whose `-m sonder_runtime migrate --json` reports one healthy store
# and whose `status --json` exits 0, unless STUB_MIGRATE_FAIL=1 is set.
_STUB_MAIN = '''\
import json
import os
import sys

if "migrate" in sys.argv:
    if os.environ.get("STUB_MIGRATE_FAIL") == "1":
        sys.exit(3)
    print(json.dumps({"operations": {
        "applied": ["001"], "pending": [], "unknown": [],
        "checksum_mismatches": [], "discovered": 1,
    }}))
'''

# Runs at interpreter start-up only when `site` imports it from a directory on
# sys.path.  It records where it ran, beside itself, so the evidence survives
# any environment scrubbing a fix might do.
_SITECUSTOMIZE = '''\
import os

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "SITECUSTOMIZE_RAN"), "w") as fh:
    fh.write("ran")
'''


@pytest.fixture(autouse=True)
def _update_env(tmp_path, monkeypatch):
    runtime_paths.reset_home()
    home = tmp_path / "home"
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_OPERATIONS_DB", str(home / "operations.db"))
    monkeypatch.setenv("SONDER_UPDATES_DB", str(home / "updates.db"))
    monkeypatch.setenv("SONDER_UPDATE_ALLOW_UNSIGNED", "1")
    monkeypatch.delenv("STUB_MIGRATE_FAIL", raising=False)
    yield
    runtime_paths.reset_home()


def _make_bundle(tmp_path: Path, *, with_sitecustomize: bool = False) -> Path:
    src = tmp_path / "src"
    pkg = src / "sonder_runtime"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(_STUB_MAIN, encoding="utf-8")
    if with_sitecustomize:
        (src / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    bundle = tmp_path / "bundle"
    build_bundle(src, bundle, version="2.1.0")
    manifest_path = bundle / "manifest.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw["commit_sha"] = COMMIT
    manifest_path.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")
    return bundle


def _archive_path(bundle: Path) -> Path:
    raw = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    name = raw["archive"]["name"]
    for candidate in (bundle / "targets" / name, bundle / name):
        if candidate.is_file():
            return candidate
    raise AssertionError(f"archive {name} not found under {bundle}")


def _archive_with_extra(archive: Path, extra_name: str, payload: bytes) -> bytes:
    """Return the same archive plus one unlisted member, as raw tar.gz bytes."""
    out = io.BytesIO()
    with tarfile.open(archive, "r:gz") as src, tarfile.open(fileobj=out, mode="w:gz") as dst:
        for member in src.getmembers():
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        info = tarfile.TarInfo(extra_name)
        info.size = len(payload)
        info.mode = 0o644
        dst.addfile(info, io.BytesIO(payload))
    return out.getvalue()


def _rewrite_archive_and_manifest(bundle: Path, data: bytes) -> None:
    """Replace the archive and make the manifest agree with it (an attacker who
    controls the bundle directory can do both; the file list is left untouched)."""
    archive = _archive_path(bundle)
    archive.write_bytes(data)
    manifest_path = bundle / "manifest.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw["archive"]["length"] = archive.stat().st_size
    raw["archive"]["sha256"] = updates_service._sha256_file(archive)
    manifest_path.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")


def _manager(tmp_path: Path) -> UpdateManager:
    return UpdateManager(
        repository=updates_service.UpdateRepository(str(tmp_path / "updates.db")),
        releases_dir=tmp_path / "releases",
        current_link=tmp_path / "current",
        backup_target=str(tmp_path / "backups"),
        health_timeout=60.0,
    )


def _install(manager: UpdateManager, plan: dict) -> dict:
    return manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True, skip_backup=True,
    )


def _import(manager: UpdateManager, bundle: Path) -> dict:
    plan = manager.import_offline(bundle, allow_unverified=True)
    assert plan["status"] == "available", plan
    return plan


def _all_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_sanity_stub_bundle_installs_and_commits(tmp_path):
    """Control: the stub release installs cleanly, so later failures are the
    injected ones and not a broken fixture."""
    bundle = _make_bundle(tmp_path)
    manager = _manager(tmp_path)
    done = _install(manager, _import(manager, bundle))
    assert done["status"] == "committed", done


# ---------------------------------------------------------------------------
# Item 4: bundle TOCTOU
# ---------------------------------------------------------------------------

def test_bundle_swapped_after_hash_check_is_not_extracted(tmp_path, monkeypatch):
    bundle = _make_bundle(tmp_path)
    archive = _archive_path(bundle)
    evil = _archive_with_extra(archive, "evil.py", b"raise SystemExit('owned')\n")
    manager = _manager(tmp_path)
    plan = _import(manager, bundle)

    swapped = {"done": False}
    real_extract = engine.safe_extract

    def swap_then_extract(path, *args, **kwargs):
        # The operator-supplied bundle changes after trust + hash were checked
        # and before extraction opens its archive.
        archive.write_bytes(evil)
        swapped["done"] = True
        return real_extract(path, *args, **kwargs)

    monkeypatch.setattr(engine, "safe_extract", swap_then_extract)
    try:
        _install(manager, plan)
    except UpdateError:
        pass  # refusing the swapped bundle is also acceptable
    assert swapped["done"], "extraction hook never ran; the test proved nothing"
    leaked = [f for f in _all_files(tmp_path / "releases") if Path(f).name == "evil.py"]
    assert leaked == [], f"swapped bundle content was extracted into the release area: {leaked}"


def test_install_uses_one_private_copy_for_trust_hash_and_extraction(tmp_path, monkeypatch):
    bundle = _make_bundle(tmp_path)
    archive = _archive_path(bundle).resolve()
    manager = _manager(tmp_path)
    plan = _import(manager, bundle)

    opened: list[Path] = []
    real_extract = engine.safe_extract

    def record(path, *args, **kwargs):
        opened.append(Path(path).resolve())
        return real_extract(path, *args, **kwargs)

    monkeypatch.setattr(engine, "safe_extract", record)
    _install(manager, plan)
    assert opened, "safe_extract was never called"
    assert archive not in opened, "extraction re-read the operator-supplied archive path"
    assert bundle.resolve() not in [p for o in opened for p in o.parents], (
        "extraction read from inside the operator-supplied bundle directory"
    )


# ---------------------------------------------------------------------------
# Item 4: verify_tree strictness
# ---------------------------------------------------------------------------

def _staged_tree(tmp_path: Path):
    bundle = _make_bundle(tmp_path)
    manifest = BundleManifest.load(bundle / "manifest.json")
    staged = tmp_path / "staged"
    safe_extract(_archive_path(bundle), staged, max_expanded_bytes=64 * 1024 * 1024)
    assert manifest.verify_tree(staged) == [], "control: a faithful tree must verify"
    return manifest, staged


@pytest.mark.parametrize("extra", ["evil.py", "sonder_runtime/evil.py", "deep/er/evil.pth"])
def test_verify_tree_rejects_unlisted_file(tmp_path, extra):
    manifest, staged = _staged_tree(tmp_path)
    target = staged / extra
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("import os\n", encoding="utf-8")
    problems = manifest.verify_tree(staged)
    assert problems, f"verify_tree accepted unlisted file {extra}"
    assert any("evil" in p for p in problems), problems


def test_install_refuses_archive_carrying_an_unlisted_file(tmp_path):
    bundle = _make_bundle(tmp_path)
    data = _archive_with_extra(_archive_path(bundle), "evil.py", b"raise SystemExit('owned')\n")
    _rewrite_archive_and_manifest(bundle, data)
    manager = _manager(tmp_path)
    plan = _import(manager, bundle)
    with pytest.raises(UpdateError, match="manifest verification"):
        _install(manager, plan)
    leaked = [f for f in _all_files(tmp_path / "releases") if Path(f).name == "evil.py"]
    assert leaked == [], f"unlisted file reached a release directory: {leaked}"
    assert not (tmp_path / "current").exists() and not (tmp_path / "current.pointer").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX exec bits are not representable in Windows st_mode")
def test_verify_tree_enforces_manifest_mode(tmp_path):
    manifest, staged = _staged_tree(tmp_path)
    entry = manifest.raw["files"][0]
    assert entry["mode"] == "0644"
    os.chmod(staged / entry["path"], 0o755)  # tree no longer matches the manifest mode
    problems = manifest.verify_tree(staged)
    assert any("mode" in p for p in problems), problems


# ---------------------------------------------------------------------------
# Item 4: migrate subprocess isolation
# ---------------------------------------------------------------------------

def test_migrate_subprocess_does_not_import_site_from_the_release_dir(tmp_path):
    """A release must not get code execution in the migrate subprocess by
    shipping sitecustomize.py at its top level (release dir first on
    PYTHONPATH + site enabled).  The subprocess runs with -I -S."""
    bundle = _make_bundle(tmp_path, with_sitecustomize=True)
    manager = _manager(tmp_path)
    plan = _import(manager, bundle)
    try:
        _install(manager, plan)
    except UpdateError:
        pass  # a fix may also refuse an unlisted/odd file; the marker is the evidence
    ran = [f for f in _all_files(tmp_path / "releases") if Path(f).name == "SITECUSTOMIZE_RAN"]
    assert ran == [], f"release sitecustomize.py ran inside the migrate subprocess: {ran}"
    # The stub must actually have been exercised, or the absence proves nothing.
    assert _all_files(tmp_path / "releases"), "no release directory was staged"


# ---------------------------------------------------------------------------
# Item 7: early-phase exceptions strand the plan
# ---------------------------------------------------------------------------

def _raise_on_advance(manager: UpdateManager, monkeypatch, target: str, armed: dict):
    real_advance = manager.repository.advance

    def advance(plan, status, **kwargs):
        if armed["on"] and status == target:
            raise RuntimeError(f"injected failure entering {target}")
        return real_advance(plan, status, **kwargs)

    monkeypatch.setattr(manager.repository, "advance", advance)


def _inject(phase: str, manager: UpdateManager, monkeypatch, armed: dict) -> None:
    if phase == "downloading":
        def boom(*_a, **_k):
            if armed["on"]:
                raise updates_service.TrustError("injected trust failure")
            return "unsigned-explicitly-allowed"
        monkeypatch.setattr(engine, "verify_bundle_trust", boom)
    elif phase == "verified":
        real = engine.safe_extract

        def boom(*a, **k):
            if armed["on"]:
                raise updates_service.ExtractionError("injected extraction failure")
            return real(*a, **k)
        monkeypatch.setattr(engine, "safe_extract", boom)
    elif phase == "staged":
        _raise_on_advance(manager, monkeypatch, "preflight", armed)
    elif phase == "preflight":
        real = engine.check_compatibility

        def boom(*a, **k):
            if armed["on"]:
                raise RuntimeError("injected preflight failure")
            return real(*a, **k)
        monkeypatch.setattr(engine, "check_compatibility", boom)
    elif phase == "backing_up":
        _raise_on_advance(manager, monkeypatch, "draining", armed)
    else:  # pragma: no cover - parametrisation guard
        raise AssertionError(phase)


@pytest.mark.parametrize("phase", ["downloading", "verified", "staged", "preflight", "backing_up"])
def test_exception_in_early_phase_leaves_a_terminal_retryable_failed_plan(tmp_path, monkeypatch, phase):
    bundle = _make_bundle(tmp_path)
    manager = _manager(tmp_path)
    plan = _import(manager, bundle)
    armed = {"on": True}
    _inject(phase, manager, monkeypatch, armed)

    with pytest.raises((RuntimeError, UpdateError)):
        _install(manager, plan)

    stranded = manager.repository.get_plan(plan["update_id"])
    assert stranded["status"] == "failed", (
        f"exception while {phase} left the plan {stranded['status']!r}, not terminal 'failed'"
    )
    assert stranded["status"] in updates_service.TERMINAL_STATES

    # Retryable: the same bundle imports again and installs once the fault is gone.
    armed["on"] = False
    retry = _import(manager, bundle)
    assert retry["update_id"] != plan["update_id"]
    done = _install(manager, retry)
    assert done["status"] == "committed", done


# ---------------------------------------------------------------------------
# Item 7: retry of the same bundle after a rolled-back install
# ---------------------------------------------------------------------------

def test_retry_of_same_bundle_after_rollback_succeeds(tmp_path, monkeypatch):
    bundle = _make_bundle(tmp_path)
    manager = _manager(tmp_path)

    monkeypatch.setenv("STUB_MIGRATE_FAIL", "1")
    first = _install(manager, _import(manager, bundle))
    assert first["status"] == "rolled_back", first
    assert first["error_code"] == "MIGRATION_FAILED"
    stale = [p for p in (tmp_path / "releases").iterdir() if not p.name.startswith(".")]
    assert stale, "control: the rolled-back release directory is expected to be retained"

    monkeypatch.delenv("STUB_MIGRATE_FAIL")
    retry_plan = _import(manager, bundle)
    done = _install(manager, retry_plan)  # used to raise "release directory ... already exists"
    assert done["status"] == "committed", done
    active = manager.repository.release_by_status("active")
    assert active is not None and active["version"] == "2.1.0"
    manifest = BundleManifest.load(bundle / "manifest.json")
    assert manifest.verify_tree(active["install_path"]) == [], (
        "the retried release must be a faithful extraction, not leftovers of the failed attempt"
    )


def test_retry_after_rollback_does_not_reuse_unlisted_leftovers(tmp_path, monkeypatch):
    bundle = _make_bundle(tmp_path)
    manager = _manager(tmp_path)
    monkeypatch.setenv("STUB_MIGRATE_FAIL", "1")
    first = _install(manager, _import(manager, bundle))
    assert first["status"] == "rolled_back", first
    candidates = [p for p in (tmp_path / "releases").iterdir() if not p.name.startswith(".")]
    assert len(candidates) == 1, candidates
    stale_dir = candidates[0]
    (stale_dir / "leftover_from_failed_attempt.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.delenv("STUB_MIGRATE_FAIL")
    done = _install(manager, _import(manager, bundle))
    assert done["status"] == "committed", done
    active = manager.repository.release_by_status("active")
    assert "leftover_from_failed_attempt.py" not in _all_files(Path(active["install_path"]))


# ---------------------------------------------------------------------------
# Item 4 follow-up: -I -S must still see the running venv's site-packages
# ---------------------------------------------------------------------------

_VENV_PROBE = '''\
import sys

MARK = "venv-only-probe-ok"

if __name__ == "__main__":
    print(MARK, sys.prefix)
'''

# A release-shipped module with the same name as the one the venv's .pth
# imports.  If the .pth line ever resolves against the release, this runs.
_RELEASE_PTH_SHADOW = '''\
import os

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "PTH_SHADOW_RAN"), "w") as fh:
    fh.write("ran")
'''

_VENV_PARENT = '''\
import json, sys
from pathlib import Path
from sonder_runtime.adapters.updates.engine import UpdateManager
from sonder_runtime.adapters.updates.service import UpdateRepository

root = Path(sys.argv[1])
release = root / "release"
manager = UpdateManager(
    repository=UpdateRepository(str(root / "updates-child.db")),
    releases_dir=root / "releases-child",
    current_link=root / "current-child",
)
out = {}
for key, args in (
    ("dash_c", ["-c", "import sys, venv_only_probe; print(venv_only_probe.MARK, sys.prefix)"]),
    ("dash_m", ["-m", "venv_only_probe"]),
):
    result = manager._run_in_release(release, args, timeout=120)
    out[key] = {"rc": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
out["parent_prefix"] = sys.prefix
print(json.dumps(out))
'''


def test_release_subprocess_imports_from_the_running_venv(tmp_path):
    """The migrate step and {python} health checks run ``sys.executable -I -S``.
    -S skips ``site.venv()``, so without help the child resolves the BASE
    interpreter's site-packages and never sees what the venv installed.  Run
    ``_run_in_release`` from a venv parent and import a module that exists only
    in that venv, both as ``-c`` and as ``-m`` (the migrate form)."""
    venv_dir = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv_dir)],
        check=True, capture_output=True, timeout=300,
    )
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert venv_python.exists(), venv_python
    purelib = Path(subprocess.run(
        [str(venv_python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True, timeout=60,
    ).stdout.strip())
    assert purelib.is_dir(), purelib
    base_sitedirs = [Path(d).resolve() for d in site.getsitepackages()]
    assert purelib.resolve() not in base_sitedirs, "control: the venv must have its own site-packages"

    # Venv-only probe module, plus a .pth that makes the runtime and its deps
    # importable in the venv parent (the test interpreter may itself be a venv).
    (purelib / "venv_only_probe.py").write_text(_VENV_PROBE, encoding="utf-8")
    (purelib / "venv_pth_hook.py").write_text("", encoding="utf-8")
    repo_root = Path(engine.__file__).resolve().parents[3]
    pth_lines = [str(repo_root), *(str(d) for d in base_sitedirs if d.is_dir()), "import venv_pth_hook"]
    (purelib / "zz_sonder_test.pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")
    for name in ("venv_only_probe", "venv_pth_hook"):
        assert not any((Path(d) / f"{name}.py").exists() for d in base_sitedirs), (
            f"control: {name} must not exist outside the venv"
        )

    release = tmp_path / "release"
    release.mkdir()
    (release / "venv_pth_hook.py").write_text(_RELEASE_PTH_SHADOW, encoding="utf-8")

    parent = subprocess.run(
        [str(venv_python), "-I", "-c", _VENV_PARENT, str(tmp_path)],
        capture_output=True, text=True, timeout=300, cwd=str(tmp_path),
    )
    assert parent.returncode == 0, parent.stderr
    out = json.loads(parent.stdout.strip().splitlines()[-1])
    venv_prefix = os.path.normcase(str(venv_dir.resolve()))
    assert os.path.normcase(str(Path(out["parent_prefix"]).resolve())) == venv_prefix, (
        "control: the parent must really be running from the venv", out["parent_prefix"]
    )
    for key in ("dash_c", "dash_m"):
        row = out[key]
        assert row["rc"] == 0, (key, row["stderr"])
        mark, _, child_prefix = row["stdout"].strip().partition(" ")
        assert mark == "venv-only-probe-ok", (key, row)
        assert os.path.normcase(str(Path(child_prefix).resolve())) == venv_prefix, (
            f"{key}: child sys.prefix is not the venv", child_prefix
        )
    assert not (release / "PTH_SHADOW_RAN").exists(), (
        "a venv .pth import line resolved to a release-shipped module"
    )


def test_verify_tree_does_not_require_path_is_junction(tmp_path, monkeypatch):
    """Path.is_junction is Python 3.12+; the supported floor is 3.11."""
    manifest, staged = _staged_tree(tmp_path)
    (staged / "sub" / "dir").mkdir(parents=True)
    monkeypatch.delattr(Path, "is_junction", raising=False)
    assert not hasattr(Path, "is_junction")
    assert manifest.verify_tree(staged) == []


def _make_junction(link: Path, target: Path) -> None:
    done = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, check=False,
    )
    if done.returncode != 0 or not link.exists():
        pytest.skip(f"cannot create a junction here: {done.stdout}{done.stderr}")


_needs_junctions = pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")


@_needs_junctions
@pytest.mark.parametrize("has_is_junction", [False, True], ids=["no-is_junction", "is_junction"])
def test_verify_tree_reports_unlisted_junction(tmp_path, monkeypatch, has_is_junction):
    """A junction inside the staged tree is an unlisted link, with or without Path.is_junction."""
    manifest, staged = _staged_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "payload.py").write_text("raise SystemExit('owned')\n", encoding="utf-8")
    _make_junction(staged / "jx", outside)
    if not has_is_junction:
        monkeypatch.delattr(Path, "is_junction", raising=False)
        assert not hasattr(Path, "is_junction")
    problems = manifest.verify_tree(staged)
    assert "unlisted link jx" in problems, problems
    assert not any("payload.py" in p for p in problems), f"walk descended into the junction: {problems}"


@_needs_junctions
@pytest.mark.parametrize("has_is_junction", [False, True], ids=["no-is_junction", "is_junction"])
def test_verify_tree_reports_listed_directory_replaced_by_junction(tmp_path, monkeypatch, has_is_junction):
    """A listed directory swapped for a junction to identical files outside the tree is refused."""
    manifest, staged = _staged_tree(tmp_path)
    outside = tmp_path / "outside_pkg"
    package = staged / "sonder_runtime"
    shutil.copytree(package, outside)
    shutil.rmtree(package)
    _make_junction(package, outside)
    if not has_is_junction:
        monkeypatch.delattr(Path, "is_junction", raising=False)
        assert not hasattr(Path, "is_junction")
    problems = manifest.verify_tree(staged)
    assert "unlisted link sonder_runtime" in problems, problems


def test_is_link_or_junction_plain_entries_are_not_links(tmp_path):
    from sonder_runtime.adapters.filesystem.links import is_link_or_junction

    (tmp_path / "plain").mkdir()
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    assert is_link_or_junction(tmp_path / "plain") is False
    assert is_link_or_junction(tmp_path / "file.txt") is False


@_needs_junctions
@pytest.mark.parametrize("has_is_junction", [False, True], ids=["no-is_junction", "is_junction"])
def test_is_link_or_junction_detects_junction(tmp_path, monkeypatch, has_is_junction):
    from sonder_runtime.adapters.filesystem.links import is_link_or_junction

    target = tmp_path / "target"
    target.mkdir()
    _make_junction(tmp_path / "jx", target)
    if not has_is_junction:
        monkeypatch.delattr(Path, "is_junction", raising=False)
    assert is_link_or_junction(tmp_path / "jx") is True
    assert is_link_or_junction(str(tmp_path / "jx")) is True


def test_is_link_or_junction_detects_symlink(tmp_path):
    from sonder_runtime.adapters.filesystem.links import is_link_or_junction

    target = tmp_path / "target"
    target.mkdir()
    try:
        (tmp_path / "sl").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"cannot create a symlink here: {error}")
    assert is_link_or_junction(tmp_path / "sl") is True


def test_is_link_or_junction_fails_closed_on_oserror(tmp_path, monkeypatch):
    import sonder_runtime.adapters.filesystem.links as links

    assert links.is_link_or_junction(tmp_path / "missing") is True

    (tmp_path / "plain").mkdir()

    def _denied(path, *args, **kwargs):
        raise PermissionError(13, "denied", str(path))

    monkeypatch.setattr(links.os, "lstat", _denied)
    assert links.is_link_or_junction(tmp_path / "plain") is True
