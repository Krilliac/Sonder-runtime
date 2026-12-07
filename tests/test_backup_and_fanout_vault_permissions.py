"""Regression tests for M05-09: backup low-integrity/POSIX hardening and fanout.key atomic private creation."""
from __future__ import annotations

import concurrent.futures
import os
import sqlite3
import stat
from pathlib import Path

import pytest

import fanout_prompt_vault as vault
from sonder_runtime.adapters import backup as sonder_backup
from sonder_runtime.adapters import secrets as sonder_secrets
from sonder_runtime.adapters.persistence.sqlite import bridge_migration
from sonder_runtime.platform import private_files


def _dacl_protected_and_owner(path: Path) -> tuple[bool, str]:
    sddl = private_files._windows_sddl(str(path), private_files._DACL_SECURITY_INFORMATION)
    owner = private_files._windows_owner_sid(str(path))
    return sddl.startswith("D:P("), owner


@pytest.fixture()
def isolated_backup_home(tmp_path, monkeypatch):
    home = tmp_path / "sonder-home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_DB", str(home / "memory.db"))
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(home / "autopilot.db"))
    monkeypatch.setenv("SONDER_FLEET_DB", str(home / "fleet.db"))
    monkeypatch.setenv("SONDER_OPERATIONS_DB", str(home / "operations.db"))
    monkeypatch.setenv("SONDER_QUEUED_ACTION_DB", str(home / "queued_actions.db"))
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(home / "runtime_policy.json"))
    (home / "runtime_policy.json").write_text('{"mode": "strict"}\n', encoding="utf-8")
    conn = sqlite3.connect(str(home / "memory.db"))
    try:
        conn.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO facts (body) VALUES ('private-fact')")
        conn.commit()
    finally:
        conn.close()
    return home


def test_backups_directory_is_in_state_secret_inventory(tmp_path):
    home = tmp_path / "home"
    bdir = home / "backups" / "20261207T000000Z-1.0-abc" / "state"
    bdir.mkdir(parents=True)
    backup_db = bdir / "memory.db"
    backup_db.write_bytes(b"sqlite-copy")
    pre_dir = home / "backups" / "pre-epoch2-2026-12-07T00-00-00"
    pre_dir.mkdir(parents=True)
    pre_db = pre_dir / "memory.db"
    pre_db.write_bytes(b"pre-epoch2-copy")

    assert "backups" in private_files._SECRET_DIRECTORIES
    listed = {Path(p) for p in private_files.state_secret_files(home)}
    assert backup_db in listed
    assert pre_db in listed


@pytest.mark.skipif(os.name != "nt", reason="Windows MIC and DACL hardening")
def test_backup_artifacts_and_pre_epoch2_are_not_low_integrity_readable(isolated_backup_home):
    home = isolated_backup_home
    target = home / "backups"
    result = sonder_backup.create_backup(target)

    expected_dirs = [target, result.path, result.path / "state"]
    expected_files = [
        result.path / "manifest.json",
        result.path / "checksums.sha256",
        result.path / "state" / "memory.db",
        result.path / "state" / "operations.db",
        result.path / "state" / "runtime_policy.json",
    ]
    user_sid = private_files._windows_user_sid()
    for directory in expected_dirs:
        assert not private_files.low_integrity_readable(directory), directory
        protected, owner = _dacl_protected_and_owner(directory)
        assert protected, directory
        assert owner == user_sid
    for artifact in expected_files:
        assert artifact.is_file(), artifact
        assert not private_files.low_integrity_readable(artifact), artifact
        protected, owner = _dacl_protected_and_owner(artifact)
        assert protected, artifact
        assert owner == user_sid

    # Bridge pre-epoch2 safety copies must also be protected on Windows.
    pre_dir = target / "pre-epoch2-2026-12-07T00-00-00"
    copied = bridge_migration._backup_db(home / "memory.db", pre_dir)
    assert copied is not None
    assert not private_files.low_integrity_readable(pre_dir)
    assert not private_files.low_integrity_readable(copied)


@pytest.mark.skipif(os.name != "nt", reason="Windows MIC and DACL hardening")
def test_protect_state_and_tighten_cover_backups_and_post_tighten_secrets(tmp_path):
    home = tmp_path / "state-home"
    (home / "secrets").mkdir(parents=True)
    loose_backup = home / "backups" / "20261207T000000Z-1.0-old" / "state"
    loose_backup.mkdir(parents=True)
    loose_db = loose_backup / "memory.db"
    loose_db.write_bytes(b"legacy-backup-copy")
    assert private_files.low_integrity_readable(loose_db)

    # protect_state_from_low_integrity must find and label pre-existing loose backups.
    assert private_files.protect_state_from_low_integrity(home) == []
    assert not private_files.low_integrity_readable(loose_db)

    # tighten_existing_stores must apply an inheritable no-read-up label to secrets/ and backups/.
    private_files.tighten_existing_stores(home)
    assert not private_files.low_integrity_readable(home / "secrets")
    assert not private_files.low_integrity_readable(home / "backups")

    # A file created inside secrets/ AFTER startup tightening inherits no-read-up.
    later_secret = home / "secrets" / "post-tighten.key"
    later_secret.write_bytes(b"post-tighten-secret")
    assert not private_files.low_integrity_readable(later_secret)


@pytest.mark.skipif(not private_files.supported(), reason="POSIX mode hardening")
def test_backup_artifacts_have_private_posix_modes(isolated_backup_home):
    home = isolated_backup_home
    os.chmod(home / "runtime_policy.json", 0o644)
    prev = os.umask(0o022)
    try:
        target = home / "backups"
        result = sonder_backup.create_backup(target)
    finally:
        os.umask(prev)

    for directory in (target, result.path, result.path / "state"):
        assert stat.S_IMODE(os.lstat(directory).st_mode) & 0o077 == 0, directory
    for artifact in (
        result.path / "manifest.json",
        result.path / "checksums.sha256",
        result.path / "state" / "memory.db",
        result.path / "state" / "runtime_policy.json",
    ):
        assert stat.S_IMODE(os.lstat(artifact).st_mode) & 0o077 == 0, artifact


def test_fanout_vault_uses_atomic_private_creation_and_handles_concurrency(tmp_path, monkeypatch):
    key_file = tmp_path / "secrets" / "fanout.key"
    monkeypatch.setenv("SONDER_FANOUT_KEY_FILE", str(key_file))
    vault.reset_cache_for_tests()

    calls: list[Path] = []
    real_create = sonder_secrets._create_private_if_missing

    def _recording_create(path: Path, content: str) -> bool:
        calls.append(Path(path))
        return real_create(path, content)

    monkeypatch.setattr(sonder_secrets, "_create_private_if_missing", _recording_create)

    def _worker(idx: int) -> str:
        vault.reset_cache_for_tests()
        return vault.encrypt_prompt(f"concurrent-prompt-{idx}")

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            tokens = list(pool.map(_worker, range(8)))
        assert calls, "fanout_prompt_vault._create_key must publish via secrets._create_private_if_missing"
        vault.reset_cache_for_tests()
        for idx, tok in enumerate(tokens):
            assert vault.decrypt_prompt(tok) == f"concurrent-prompt-{idx}"

        if os.name == "nt":
            assert not private_files.low_integrity_readable(key_file.parent)
            assert not private_files.low_integrity_readable(key_file)
            protected, owner = _dacl_protected_and_owner(key_file)
            assert protected
            assert owner == private_files._windows_user_sid()
        elif private_files.supported():
            assert stat.S_IMODE(os.lstat(key_file.parent).st_mode) & 0o077 == 0
            assert stat.S_IMODE(os.lstat(key_file).st_mode) & 0o077 == 0
    finally:
        vault.reset_cache_for_tests()


def test_backup_uses_private_helpers_on_all_platforms(isolated_backup_home, monkeypatch):
    """Verify create_backup routes directories and metadata/policy files through private_files."""
    home = isolated_backup_home
    ensured: list[Path] = []
    restricted: list[Path] = []
    real_ensure = private_files.ensure_private_dir
    real_restrict = private_files.restrict_to_owner

    def _rec_ensure(path, **kw):
        ensured.append(Path(path))
        return real_ensure(path, **kw)

    def _rec_restrict(path, **kw):
        restricted.append(Path(path))
        return real_restrict(path, **kw)

    monkeypatch.setattr(private_files, "ensure_private_dir", _rec_ensure)
    monkeypatch.setattr(private_files, "restrict_to_owner", _rec_restrict)

    target = home / "backups"
    result = sonder_backup.create_backup(target)
    assert any(p.resolve() == target.resolve() for p in ensured)
    restricted_names = {p.name for p in restricted}
    assert {"manifest.json", "checksums.sha256", "runtime_policy.json"} <= restricted_names
    assert sonder_backup.verify_backup(result.path) == []
