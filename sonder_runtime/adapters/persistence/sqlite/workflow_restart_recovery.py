"""SQLite persistence adapter for workflow restart recovery snapshots."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any

from sonder_runtime.adapters.persistence.owned_sqlite import (
    transaction as owned_sqlite_transaction,
)
from sonder_runtime.application.ports.jobs import JobStatus
from sonder_runtime.application.workflows.restart_recovery import (
    TERMINAL_STATUSES,
    WorkflowSnapshot,
)

DEFAULT_WORKFLOW_RECOVERY_DB_FILENAME = "workflow_recovery.db"
WORKFLOW_RECOVERY_DB_ENV = "SONDER_WORKFLOW_RECOVERY_DB"

_TERMINAL_STATUS_VALUES = tuple(sorted(status.value for status in TERMINAL_STATUSES))

_DDL = """
CREATE TABLE IF NOT EXISTS workflow_restart_snapshots (
    execution_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    next_step INTEGER NOT NULL,
    status TEXT NOT NULL,
    state_json TEXT NOT NULL,
    owner_instance_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    error TEXT NOT NULL,
    completed_resume_keys_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_workflow_restart_snapshots_status
    ON workflow_restart_snapshots (status, updated_at);
"""


def default_workflow_recovery_db_path() -> str:
    """Resolve the workflow recovery SQLite path via runtime state helpers."""
    from sonder_runtime.platform.paths import state_path

    return state_path(DEFAULT_WORKFLOW_RECOVERY_DB_FILENAME, WORKFLOW_RECOVERY_DB_ENV)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


def _encode_json(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), default=str)


class SQLiteRestartRecoveryStore:
    """Transactional SQLite compare-and-set store for ``WorkflowSnapshot``."""

    def __init__(
        self,
        db_path: str | os.PathLike[str] | Callable[[], str | os.PathLike[str]] | None = None,
    ) -> None:
        self._lock = Lock()
        self._initialized_paths: set[str] = set()
        if db_path is None:
            self._path_resolver: Callable[[], str | os.PathLike[str]] = (
                default_workflow_recovery_db_path
            )
        elif callable(db_path):
            self._path_resolver = db_path
        else:
            fixed = Path(db_path)
            self._path_resolver = lambda: fixed
            with self._lock, self._connect() as _connection:
                pass

    @property
    def database_path(self) -> Path:
        return Path(self._path_resolver())

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        path = self.database_path
        path.parent.mkdir(parents=True, exist_ok=True)
        resolved_key = str(path.resolve())
        needs_init = resolved_key not in self._initialized_paths or not path.exists()
        with owned_sqlite_transaction(str(path), timeout=5.0) as connection:
            connection.execute("PRAGMA busy_timeout=5000")
            if needs_init:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript(_DDL)
                self._initialized_paths.add(resolved_key)
            yield connection

    @staticmethod
    def _decode(
        row: tuple[str, str, int, int, str, str, str, str, str, str] | None,
    ) -> WorkflowSnapshot | None:
        if row is None:
            return None
        (
            execution_id,
            workflow_id,
            revision,
            next_step,
            status_raw,
            state_json,
            owner_instance_id,
            result_json,
            error,
            completed_resume_keys_json,
        ) = row
        state = json.loads(str(state_json))
        if not isinstance(state, dict):
            raise TypeError("workflow snapshot state_json must decode to an object")
        resume_keys = json.loads(str(completed_resume_keys_json))
        if not isinstance(resume_keys, dict):
            raise TypeError(
                "workflow snapshot completed_resume_keys_json must decode to an object"
            )
        result = json.loads(str(result_json))
        return WorkflowSnapshot(
            workflow_id=str(workflow_id),
            execution_id=str(execution_id),
            revision=int(revision),
            next_step=int(next_step),
            status=JobStatus(str(status_raw)),
            state=state,
            owner_instance_id=str(owner_instance_id),
            result=result,
            error=str(error),
            completed_resume_keys=resume_keys,
        )

    def get(self, execution_id: str) -> WorkflowSnapshot | None:
        if not isinstance(execution_id, str) or not execution_id.strip():
            return None
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT execution_id, workflow_id, revision, next_step, status, "
                "state_json, owner_instance_id, result_json, error, "
                "completed_resume_keys_json "
                "FROM workflow_restart_snapshots WHERE execution_id=?",
                (execution_id,),
            ).fetchone()
        return self._decode(row)

    def compare_and_set(
        self,
        snapshot: WorkflowSnapshot,
        *,
        expected_revision: int,
    ) -> bool:
        if not isinstance(snapshot, WorkflowSnapshot):
            raise TypeError("snapshot must be a WorkflowSnapshot")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
            raise TypeError("expected_revision must be an integer")
        if expected_revision < -1:
            return False
        if expected_revision == -1 and snapshot.revision != 0:
            return False
        if expected_revision >= 0 and snapshot.revision != expected_revision + 1:
            return False

        state_json = _encode_json(dict(snapshot.state))
        result_json = _encode_json(snapshot.result)
        resume_keys_json = _encode_json(dict(snapshot.completed_resume_keys))
        now = time.time()

        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM workflow_restart_snapshots WHERE execution_id=?",
                (snapshot.execution_id,),
            ).fetchone()
            actual_revision = -1 if row is None else int(row[0])
            if actual_revision != expected_revision:
                connection.rollback()
                return False
            if row is None:
                try:
                    connection.execute(
                        "INSERT INTO workflow_restart_snapshots ("
                        "execution_id, workflow_id, revision, next_step, status, "
                        "state_json, owner_instance_id, result_json, error, "
                        "completed_resume_keys_json, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            snapshot.execution_id,
                            snapshot.workflow_id,
                            snapshot.revision,
                            snapshot.next_step,
                            snapshot.status.value,
                            state_json,
                            snapshot.owner_instance_id,
                            result_json,
                            snapshot.error,
                            resume_keys_json,
                            now,
                        ),
                    )
                except sqlite3.IntegrityError:
                    connection.rollback()
                    return False
                return True

            cursor = connection.execute(
                "UPDATE workflow_restart_snapshots SET "
                "workflow_id=?, revision=?, next_step=?, status=?, state_json=?, "
                "owner_instance_id=?, result_json=?, error=?, "
                "completed_resume_keys_json=?, updated_at=? "
                "WHERE execution_id=? AND revision=?",
                (
                    snapshot.workflow_id,
                    snapshot.revision,
                    snapshot.next_step,
                    snapshot.status.value,
                    state_json,
                    snapshot.owner_instance_id,
                    result_json,
                    snapshot.error,
                    resume_keys_json,
                    now,
                    snapshot.execution_id,
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return False
            return True

    def list_active(self, *, limit: int = 256) -> tuple[WorkflowSnapshot, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        placeholders = ",".join("?" for _ in _TERMINAL_STATUS_VALUES)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT execution_id, workflow_id, revision, next_step, status, "
                "state_json, owner_instance_id, result_json, error, "
                "completed_resume_keys_json "
                f"FROM workflow_restart_snapshots WHERE status NOT IN ({placeholders}) "
                "ORDER BY updated_at ASC, execution_id ASC LIMIT ?",
                (*_TERMINAL_STATUS_VALUES, limit),
            ).fetchall()
        decoded = tuple(self._decode(row) for row in rows)
        return tuple(item for item in decoded if item is not None)


__all__ = [
    "DEFAULT_WORKFLOW_RECOVERY_DB_FILENAME",
    "WORKFLOW_RECOVERY_DB_ENV",
    "SQLiteRestartRecoveryStore",
    "default_workflow_recovery_db_path",
]
