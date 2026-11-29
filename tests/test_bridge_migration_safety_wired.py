"""The bridge migration must enforce the migration-safety contract."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sonder_runtime.adapters.persistence.sqlite import bridge_migration
from sonder_runtime.application.persistence.migration_safety import (
    BackupVerificationError,
    FutureSchemaError,
)


def _legacy_home(tmp_path: Path, epoch: int | None = None) -> Path:
    home = tmp_path / "home"
    home.mkdir()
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
