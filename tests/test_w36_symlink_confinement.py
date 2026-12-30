"""Regressions for Wave 36 F-01 (update staging link confinement) and F-02 (generated-model confined read)."""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from sonder_runtime.adapters import model3d_generation
from sonder_runtime.adapters.updates import engine as update_engine
from sonder_runtime.adapters.updates import service as update_service

pytestmark = pytest.mark.unit


def _symlink_or_skip(target: Path, link: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"host cannot create test symlink: {exc}")


def _junction_or_skip(target: Path, link: Path) -> None:
    if os.name != "nt":
        pytest.skip("NTFS junctions are Windows-only")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        pytest.skip(f"host cannot create NTFS junction: {proc.stderr.strip()}")


def _make_tar(path: Path, member_name: str = "payload.txt", data: bytes = b"runtime-w36-canary") -> bytes:
    with tarfile.open(path, "w") as archive:
        info = tarfile.TarInfo(member_name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return data


def test_generated_model_rejects_leaf_symlink_and_linked_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    models = tmp_path / "generated-models"
    models.mkdir()
    (models / "ok.png").write_bytes(b"ok-bytes")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"outside-secret")
    _symlink_or_skip(outside, models / "portal.png")
    monkeypatch.setattr(model3d_generation, "generated_models_dir", lambda: models)

    assert model3d_generation.read_generated_model_bytes("ok.png") == ("ok.png", b"ok-bytes")
    assert model3d_generation.resolve_generated_model_path("portal.png") is None
    assert model3d_generation.read_generated_model_bytes("portal.png") is None
    assert model3d_generation.read_generated_model_bytes("../ok.png") is None

    real_models = tmp_path / "real-models"
    real_models.mkdir()
    (real_models / "ok.png").write_bytes(b"ok-bytes")
    linked_root = tmp_path / "linked-models"
    _symlink_or_skip(real_models, linked_root, directory=True)
    monkeypatch.setattr(model3d_generation, "generated_models_dir", lambda: linked_root)
    assert model3d_generation.resolve_generated_model_path("ok.png") is None
    assert model3d_generation.read_generated_model_bytes("ok.png") is None


def test_safe_extract_rejects_symlinked_dest_and_parent(tmp_path: Path) -> None:
    archive = tmp_path / "bundle.tar"
    _make_tar(archive, "sub/payload.txt")
    outside = tmp_path / "outside"
    outside.mkdir()

    # Pre-existing symlinked destination
    staging = tmp_path / "staging"
    _symlink_or_skip(outside, staging, directory=True)
    with pytest.raises(update_service.ExtractionError, match="already exists"):
        update_service.safe_extract(archive, staging, max_expanded_bytes=4096)
    assert not (outside / "sub").exists()

    # Pre-existing symlinked parent directory
    linked_parent = tmp_path / "linked-parent"
    _symlink_or_skip(outside, linked_parent, directory=True)
    with pytest.raises(update_service.ExtractionError, match="link"):
        update_service.safe_extract(archive, linked_parent / "child", max_expanded_bytes=4096)
    assert not (outside / "child").exists()


def test_safe_extract_nested_and_verify_tree_rejects_linked_root(tmp_path: Path) -> None:
    archive = tmp_path / "nested.tar"
    data = _make_tar(archive, "a/b/c.txt")
    dest = tmp_path / "staged"
    assert update_service.safe_extract(archive, dest, max_expanded_bytes=4096) == len(data)
    assert (dest / "a" / "b" / "c.txt").read_bytes() == data

    linked = tmp_path / "linked-staged"
    _symlink_or_skip(dest, linked, directory=True)
    manifest = update_service.BundleManifest.from_dict({
        "schema_version": 1,
        "bundle_id": "b",
        "version": "1.0.0",
        "commit_sha": "c",
        "channel": "stable",
        "platform": "linux",
        "architecture": "x86_64",
        "package_format": "tar",
        "runtime": {"python_version": "3.11"},
        "state_schema": {},
        "resources": {},
        "entrypoints": {},
        "health_checks": [],
        "rollback": {},
        "files": [{"path": "a/b/c.txt", "length": len(data), "sha256": "0" * 64}],
    })
    assert manifest.verify_tree(linked) == ["staging root is a link"]


def test_safe_extract_rejects_ntfs_junction_dest_and_parent(tmp_path: Path) -> None:
    archive = tmp_path / "junction.tar"
    _make_tar(archive, "sub/payload.txt")
    outside = tmp_path / "outside-j"
    outside.mkdir()

    j_dest = tmp_path / "junction-staging"
    _junction_or_skip(outside, j_dest)
    with pytest.raises(update_service.ExtractionError, match="already exists"):
        update_service.safe_extract(archive, j_dest, max_expanded_bytes=4096)
    assert not (outside / "sub").exists()

    j_parent = tmp_path / "junction-parent"
    _junction_or_skip(outside, j_parent)
    with pytest.raises(update_service.ExtractionError, match="link"):
        update_service.safe_extract(archive, j_parent / "child", max_expanded_bytes=4096)
    assert not (outside / "child").exists()


def test_update_manager_rejects_linked_releases_dir_before_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SONDER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SONDER_UPDATES_DB", str(tmp_path / "updates.db"))
    monkeypatch.setenv("SONDER_UPDATE_ALLOW_UNSIGNED", "1")
    src = tmp_path / "src"
    pkg = src / "sonder_runtime"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text("print('{\"ok\": true}')\n", encoding="utf-8")
    bundle = tmp_path / "bundle"
    update_service.build_bundle(src, bundle, version="2.0.0", channel="stable")

    outside = tmp_path / "outside-releases"
    outside.mkdir()
    releases = tmp_path / "releases"
    _symlink_or_skip(outside, releases, directory=True)

    mgr = update_engine.UpdateManager(
        repository=update_service.UpdateRepository(str(tmp_path / "updates.db")),
        releases_dir=releases,
        current_link=tmp_path / "current",
        backup_target=str(tmp_path / "backups"),
    )
    plan = mgr.import_offline(bundle, allow_unverified=True)
    with pytest.raises(update_service.UpdateError, match="link"):
        mgr.install(
            plan["update_id"],
            confirm=update_engine.confirm_nonce_for(plan),
            allow_unverified=True,
            skip_backup=True,
        )
    assert list(outside.iterdir()) == []
