"""SPEC-2 section 8: durable, redacted operations events and locks."""
from __future__ import annotations

import json
import sqlite3

import pytest

from sonder_logging import Redactor
from sonder_runtime.adapters.persistence.operations_store import MaintenanceLockHeld, OperationsStore

pytestmark = pytest.mark.unit


@pytest.fixture()
def store(tmp_path):
    return OperationsStore(
        str(tmp_path / "operations.db"),
        redactor=Redactor(env={"SONDER_API_KEY": "secret-op-key-4321"}),
    )


def test_event_roundtrip(store):
    event = store.record_event(
        component="http",
        event_code="AUTH_FAILED",
        severity="WARNING",
        summary="authentication failed",
        detail={"reason": "bad-key", "attempts": 3},
        correlation_id="req_1",
        principal_id="owner",
    )
    events = store.recent_events()
    assert any(e.event_id == event.event_id for e in events)
    found = next(e for e in events if e.event_id == event.event_id)
    assert found.event_code == "AUTH_FAILED"
    assert found.detail["attempts"] == 3


def test_event_detail_is_redacted(store, tmp_path):
    store.record_event(
        component="http",
        event_code="AUTH_FAILED",
        summary="key secret-op-key-4321 rejected",
        detail={"presented": "secret-op-key-4321"},
    )
    conn = sqlite3.connect(str(tmp_path / "operations.db"))
    try:
        rows = conn.execute(
            "SELECT summary, detail_json FROM operation_event"
        ).fetchall()
    finally:
        conn.close()
    dumped = json.dumps(rows)
    assert "secret-op-key-4321" not in dumped


def test_invalid_severity_rejected(store):
    with pytest.raises(ValueError):
        store.record_event(
            component="x", event_code="Y", severity="LOUD", summary="s"
        )


def test_maintenance_lock_conflict_and_release(store):
    store.acquire_maintenance_lock(
        "backup", owner_id="proc-1", reason="backup running"
    )
    with pytest.raises(MaintenanceLockHeld):
        store.acquire_maintenance_lock(
            "backup", owner_id="proc-2", reason="second backup"
        )
    assert store.release_maintenance_lock("backup", owner_id="proc-2") is False
    assert store.release_maintenance_lock("backup", owner_id="proc-1") is True
    store.acquire_maintenance_lock(
        "backup", owner_id="proc-2", reason="now free"
    )


def test_expired_maintenance_lock_reclaimed(store, tmp_path):
    store.acquire_maintenance_lock(
        "update", owner_id="proc-1", reason="stale", ttl_seconds=1
    )
    # Simulate expiry by rewriting the expiry timestamp into the past.
    conn = sqlite3.connect(str(tmp_path / "operations.db"))
    try:
        conn.execute(
            "UPDATE maintenance_lock SET expires_at_utc = '2000-01-01T00:00:00Z'"
        )
        conn.commit()
    finally:
        conn.close()
    store.acquire_maintenance_lock(
        "update", owner_id="proc-2", reason="reclaim"
    )
    locks = store.active_maintenance_locks()
    assert [l["owner_id"] for l in locks if l["lock_name"] == "update"] == [
        "proc-2"
    ]


def test_backup_run_lifecycle(store):
    backup_id = store.start_backup_run("0.9.0")
    store.finish_backup_run(
        backup_id, status="verified", manifest_path="/x/manifest.json",
        total_bytes=1234,
    )
    runs = store.list_backup_runs()
    assert runs[0]["backup_id"] == backup_id
    assert runs[0]["status"] == "verified"
    assert runs[0]["total_bytes"] == 1234
    with pytest.raises(ValueError):
        store.finish_backup_run("bkp_missing", status="failed")
    with pytest.raises(ValueError):
        store.finish_backup_run(backup_id, status="running")


def test_prune_events(store):
    store.record_event(component="x", event_code="OLD", summary="old")
    # Nothing is older than 1 day yet.
    assert store.prune_events(retention_days=1) == 0


def test_event_redacts_windows_paths_escaped_secrets_credential_keys_and_metadata(tmp_path):
    win_root = r"C:\Work\private_repo"
    quoted_secret = 'sec"ret\\value999'
    plain_secret = "plainsecret999"
    redactor = Redactor(
        secret_values=(quoted_secret, plain_secret),
        path_prefixes=(win_root,),
    )
    op_store = OperationsStore(str(tmp_path / "operations.db"), redactor=redactor)

    evt = op_store.record_event(
        component=f"comp-{plain_secret}",
        event_code=f"code-{plain_secret}",
        summary=f"failed in {win_root}\\src\\app.py",
        detail={
            "path": f"{win_root}\\src\\app.py",
            "quoted_sec": quoted_secret,
            "api_key": "raw_key_abcdef1234",
            "other_field": "important_diag",
        },
        correlation_id=f"corr-{plain_secret}",
        principal_id=f"user-{plain_secret}",
        operation_id=f"op-{plain_secret}",
    )

    assert win_root not in evt.detail["path"]
    assert "[WORKSPACE]" in evt.detail["path"]
    assert quoted_secret not in evt.detail["quoted_sec"]
    assert evt.detail["api_key"] == "[REDACTED]"
    assert evt.detail["other_field"] == "important_diag"
    for field_val in (evt.component, evt.event_code, evt.correlation_id, evt.principal_id, evt.operation_id):
        assert field_val is not None and plain_secret not in field_val

    # Verify DB rows and both readers (recent_events and list_events) are also clean,
    # including a legacy unredacted row inserted directly into SQLite.
    with sqlite3.connect(str(tmp_path / "operations.db")) as conn:
        conn.execute(
            "INSERT INTO operation_event (event_id, occurred_at_utc, component,"
            " event_code, severity, correlation_id, principal_id, operation_id,"
            " summary, detail_json, redaction_version)"
            " VALUES ('evt_legacy', '2020-01-01T00:00:00Z', ?, ?, 'INFO', ?, ?, ?, ?, ?, 0)",
            (
                f"comp-{plain_secret}",
                f"code-{plain_secret}",
                f"corr-{plain_secret}",
                f"user-{plain_secret}",
                f"op-{plain_secret}",
                f"legacy {win_root}\\a.py",
                json.dumps({
                    "path": f"{win_root}\\a.py",
                    "quoted_sec": quoted_secret,
                    "api_key": "raw_legacy_key_999",
                    "keep": "still_here",
                }),
            ),
        )

    for reader_events in (op_store.recent_events(10), op_store.list_events(10)[0]):
        legacy = next(e for e in reader_events if e.event_id == "evt_legacy")
        assert win_root not in legacy.detail["path"]
        assert quoted_secret not in legacy.detail["quoted_sec"]
        assert legacy.detail["api_key"] == "[REDACTED]"
        assert legacy.detail["keep"] == "still_here"
        for field_val in (
            legacy.component, legacy.event_code, legacy.correlation_id,
            legacy.principal_id, legacy.operation_id,
        ):
            assert field_val is not None and plain_secret not in field_val

