"""A backup must carry the served-action admission receipts across a restore.

``create_backup`` copied the migrations-registry stores, the epoch-2 domain
databases and the runtime policy, but not ``served_action_receipts.db``.  A
restored home then started with an empty receipt table, so a client retry of
an Idempotency-Key that was already ``completed`` (inside the TTL) or left
``started`` (crash evidence only an operator may clear) was admitted again as
a fresh ``claimed`` action and ran twice.
"""
from __future__ import annotations

import pytest

from sonder_runtime.__main__ import main
from sonder_runtime.adapters import backup as backup_adapter
from sonder_runtime.adapters.persistence import served_action_receipts as receipts
from sonder_runtime.platform import paths as platform_paths

_ENV = (
    "SONDER_CONFIG", "SONDER_SECRETS", "SONDER_DB", "SONDER_FLEET_DB",
    "SONDER_SERVED_ACTION_RECEIPTS_DB",
)


@pytest.fixture
def adopted_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    # ``main`` exports SONDER_STATE_HOME into os.environ; registering it with
    # monkeypatch first restores it after the test.
    for name in ("SONDER_HOME", "SONDER_STATE_HOME"):
        monkeypatch.setenv(name, str(home))
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    assert main(["migrate", "--json"]) == 0
    assert main(["migrate", "--adopt-epoch2", "--json"]) == 0
    capsys.readouterr()
    # ``main`` pins a process-local home; let the environment decide paths
    # again so the receipt store and the restore target can be switched.
    platform_paths.reset_home()
    receipts.reset_for_tests()
    yield home
    receipts.reset_for_tests()


def _record_receipts():
    assert receipts.claim("key-started") == "claimed"
    assert receipts.claim("key-completed") == "claimed"
    receipts.finish("key-completed")


def _restore_and_point_at(result, restored, monkeypatch):
    backup_adapter.restore_to_empty(result.path, restored)
    for name in ("SONDER_HOME", "SONDER_STATE_HOME"):
        monkeypatch.setenv(name, str(restored))
    monkeypatch.delenv("SONDER_SERVED_ACTION_RECEIPTS_DB", raising=False)
    receipts.reset_for_tests()


def test_restore_keeps_started_and_completed_receipts(adopted_home, tmp_path, monkeypatch):
    _record_receipts()

    result = backup_adapter.create_backup(tmp_path / "backups")
    assert backup_adapter.verify_backup(result.path) == []
    _restore_and_point_at(result, tmp_path / "restored", monkeypatch)

    assert receipts.claim("key-started") == "started"
    assert receipts.claim("key-completed") == "completed"


def test_backup_reads_receipts_from_the_env_override_path(
    adopted_home, tmp_path, monkeypatch,
):
    override = tmp_path / "elsewhere" / "receipts.db"
    monkeypatch.setenv("SONDER_SERVED_ACTION_RECEIPTS_DB", str(override))
    receipts.reset_for_tests()
    _record_receipts()
    assert override.exists()

    result = backup_adapter.create_backup(tmp_path / "backups")
    assert backup_adapter.verify_backup(result.path) == []
    _restore_and_point_at(result, tmp_path / "restored", monkeypatch)

    assert receipts.claim("key-started") == "started"
    assert receipts.claim("key-completed") == "completed"
