"""The bridge migration must enforce the migration-safety contract."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from sonder_runtime.platform import paths as runtime_paths

from sonder_runtime.__main__ import main
from sonder_runtime.adapters.persistence.sqlite import bridge_migration
from sonder_runtime.application.persistence.migration_safety import (
    BackupVerificationError,
    FutureSchemaError,
    MigrationSafetyError,
)


def _legacy_home(tmp_path: Path, epoch: int | None = None,
                 updates_epoch: int | None = None) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    if updates_epoch is not None:
        up = sqlite3.connect(home / "updates.db")
        up.execute("CREATE TABLE schema_epoch (epoch INTEGER NOT NULL, "
                   "completed_at TEXT NOT NULL, source_version TEXT NOT NULL)")
        up.execute("INSERT INTO schema_epoch VALUES (?, 'now', 'future')", (updates_epoch,))
        up.commit()
        up.close()
    conn = sqlite3.connect(home / "memory.db")
    conn.execute("CREATE TABLE interactions (id INTEGER)")
    if epoch is not None:
        conn.execute("CREATE TABLE schema_epoch (epoch INTEGER NOT NULL, "
                     "completed_at TEXT NOT NULL, source_version TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_epoch VALUES (?, 'now', 'future')", (epoch,))
    conn.commit()
    conn.close()
    return home


def test_future_epoch_state_is_refused_before_any_write(tmp_path):
    home = _legacy_home(tmp_path, epoch=3)
    with pytest.raises(FutureSchemaError):
        bridge_migration.run_bridge_migration(home)
    assert not (home / "backups").exists()
    assert not (home / "automation.db").exists()
    assert not (home / "epoch2_adoption_receipt.json").exists()


def test_unverifiable_backup_stops_migration_before_domain_writes(tmp_path, monkeypatch):
    home = _legacy_home(tmp_path)

    def refuse(*args, **kwargs):
        raise BackupVerificationError("forced")

    monkeypatch.setattr(bridge_migration, "verify_backup_before_migration", refuse)
    with pytest.raises(BackupVerificationError):
        bridge_migration.run_bridge_migration(home)
    assert not (home / "automation.db").exists()
    assert not (home / "epoch2_adoption_receipt.json").exists()


def test_normal_migration_still_adopts(tmp_path):
    home = _legacy_home(tmp_path)
    receipt = bridge_migration.run_bridge_migration(home)
    assert receipt.epoch == 2
    assert (home / "epoch2_adoption_receipt.json").exists()


def test_future_epoch_in_updates_db_only_is_refused(tmp_path):
    home = _legacy_home(tmp_path, updates_epoch=3)
    with pytest.raises(FutureSchemaError, match="updates.db"):
        bridge_migration.run_bridge_migration(home)
    assert not (home / "backups").exists()
    assert not (home / "automation.db").exists()


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes()
            for p in home.rglob("*") if p.is_file()}


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_adopt_epoch2_refuses_future_epoch_cleanly(tmp_path, capsys, as_json):
    home = _legacy_home(tmp_path, epoch=3)
    before = _snapshot(home)
    argv = ["migrate", "--adopt-epoch2", "--set", f"state.home={home}"]
    if as_json:
        argv.append("--json")
    try:
        assert main(argv) == 1
    finally:
        runtime_paths.reset_home()
    out, err = capsys.readouterr()
    assert "migration refused:" in err
    assert "memory.db" in err
    if as_json:
        payload = json.loads(out)
        assert payload["error"] == "FutureSchemaError"
        assert "memory.db" in payload["message"]
    else:
        assert out == ""
    assert _snapshot(home) == before
    assert not (home / "backups").exists()
    assert not (home / "automation.db").exists()


def test_backup_verifier_reports_missing_copy(tmp_path):
    backup = tmp_path / "b"
    backup.mkdir()
    problems = bridge_migration._BackupCopyVerifier(("memory.db",)).verify(backup)
    assert problems == ["missing backup copy: memory.db"]


def test_backup_verifier_reports_non_database_copy_without_raising(tmp_path):
    backup = tmp_path / "b"
    backup.mkdir()
    (backup / "memory.db").write_bytes(b"this is not sqlite" * 100)
    problems = bridge_migration._BackupCopyVerifier(("memory.db",)).verify(backup)
    assert problems == ["backup copy is not a readable database: memory.db"]


def test_backup_verifier_accepts_good_copy_and_leaves_no_sidecars(tmp_path):
    backup = tmp_path / "b"
    backup.mkdir()
    conn = sqlite3.connect(backup / "memory.db")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    assert bridge_migration._BackupCopyVerifier(("memory.db",)).verify(backup) == []
    assert sorted(p.name for p in backup.iterdir()) == ["memory.db"]


def test_symlinked_database_is_not_refused(tmp_path):
    home = _legacy_home(tmp_path)
    real = tmp_path / "real_memory.db"
    (home / "memory.db").replace(real)
    try:
        (home / "memory.db").symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert bridge_migration.run_bridge_migration(home).epoch == 2


def _corrupting_backup(mode):
    real = bridge_migration._backup_db

    def wrapped(db_path, backup_dir):
        dest = real(db_path, backup_dir)
        if dest is not None and dest.name == "memory.db":
            if mode == "delete":
                dest.unlink()
            else:
                dest.write_bytes(b"not sqlite" * 200)
        return dest

    return wrapped


@pytest.mark.parametrize("mode", ["delete", "garbage"])
def test_real_verifier_stops_migration_when_copy_is_bad(tmp_path, monkeypatch, mode):
    home = _legacy_home(tmp_path)
    monkeypatch.setattr(bridge_migration, "_backup_db", _corrupting_backup(mode))
    with pytest.raises(BackupVerificationError, match="memory.db"):
        bridge_migration.run_bridge_migration(home)
    assert not (home / "automation.db").exists()
    assert not (home / "epoch2_adoption_receipt.json").exists()


class _BadIntegrityConnection(sqlite3.Connection):
    def execute(self, sql, *args):
        if sql.strip().upper().startswith("PRAGMA INTEGRITY_CHECK"):
            return super().execute("SELECT '*** in database main ***'")
        return super().execute(sql, *args)


def _bad_integrity_connect(path, *args, **kwargs):
    uri = bool(kwargs.get("uri"))
    if str(path).endswith("?mode=ro"):
        return sqlite3.connect(path, *args, **kwargs)
    return sqlite3.connect(path, factory=_BadIntegrityConnection, uri=uri)


def test_failed_integrity_check_is_a_backup_verification_error(tmp_path, monkeypatch):
    home = _legacy_home(tmp_path)
    monkeypatch.setattr(bridge_migration, "owned_sqlite_connect", _bad_integrity_connect)
    with pytest.raises(BackupVerificationError, match="integrity"):
        bridge_migration._backup_db(home / "memory.db", tmp_path / "bk")


def test_cli_refuses_failed_integrity_check_cleanly(tmp_path, monkeypatch, capsys):
    home = _legacy_home(tmp_path)
    monkeypatch.setattr(bridge_migration, "owned_sqlite_connect", _bad_integrity_connect)
    try:
        assert main(["migrate", "--adopt-epoch2", "--json",
                     "--set", f"state.home={home}"]) == 1
    finally:
        runtime_paths.reset_home()
    out, err = capsys.readouterr()
    assert "migration refused:" in err
    assert "integrity" in err
    assert json.loads(out)["error"] == "BackupVerificationError"
    assert not (home / "automation.db").exists()


def test_cli_refuses_failed_backup_cleanly(tmp_path, monkeypatch, capsys):
    home = _legacy_home(tmp_path)
    monkeypatch.setattr(bridge_migration, "_backup_db", _corrupting_backup("garbage"))
    try:
        assert main(["migrate", "--adopt-epoch2", "--json",
                     "--set", f"state.home={home}"]) == 1
    finally:
        runtime_paths.reset_home()
    out, err = capsys.readouterr()
    assert "migration refused:" in err
    assert json.loads(out)["error"] == "BackupVerificationError"
    assert not (home / "automation.db").exists()


def test_corrupt_store_is_refused_not_traceback(tmp_path):
    home = _legacy_home(tmp_path)
    (home / "updates.db").write_bytes(b"not sqlite at all" * 100)
    with pytest.raises(MigrationSafetyError, match="updates.db"):
        bridge_migration.run_bridge_migration(home)
    assert not (home / "backups").exists()


def test_existing_automation_db_is_backed_up_on_resume(tmp_path):
    home = _legacy_home(tmp_path)
    conn = sqlite3.connect(home / "automation.db")
    conn.execute("CREATE TABLE marker (x)")
    conn.commit()
    conn.close()
    receipt = bridge_migration.run_bridge_migration(home)
    assert (Path(receipt.backup_path) / "automation.db").is_file()
