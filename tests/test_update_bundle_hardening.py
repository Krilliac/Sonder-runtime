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
