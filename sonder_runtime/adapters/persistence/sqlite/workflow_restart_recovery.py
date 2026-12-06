"""SQLite persistence adapter for workflow restart recovery snapshots."""
from __future__ import annotations

import json
import logging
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
SCHEMA_VERSION = 1
WORKFLOW_RECOVERY_DB_ENV = "SONDER_WORKFLOW_RECOVERY_DB"

logger = logging.getLogger(__name__)

_TERMINAL_STATUS_VALUES = tuple(sorted(status.value for status in TERMINAL_STATUSES))

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS workflow_restart_meta (
        key TEXT PRIMARY KEY,
        value INTEGER NOT NULL
    )
    """,
    """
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
        owner_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_workflow_restart_snapshots_status
        ON workflow_restart_snapshots (status, updated_at)
    """,
)


class WorkflowRecoverySchemaError(RuntimeError):
    """Raised when the workflow recovery database has an unrecognized schema."""


def _verify_open_schema(connection: sqlite3.Connection) -> None:
    user_version_row = connection.execute("PRAGMA user_version").fetchone()
    user_version = int(user_version_row[0]) if user_version_row is not None else 0
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if "workflow_restart_meta" not in tables or "workflow_restart_snapshots" not in tables:
        raise WorkflowRecoverySchemaError(
            "workflow recovery store schema is missing required tables"
        )
    meta_row = connection.execute(
        "SELECT value FROM workflow_restart_meta WHERE key='schema_version'"
    ).fetchone()
    if (
        meta_row is None
        or isinstance(meta_row[0], bool)
        or not isinstance(meta_row[0], int)
        or meta_row[0] != SCHEMA_VERSION
    ):
        observed = None if meta_row is None else meta_row[0]
        raise WorkflowRecoverySchemaError(
            f"workflow recovery store schema_version mismatch "
            f"(expected {SCHEMA_VERSION}, got {observed!r})"
        )
    if user_version != SCHEMA_VERSION:
        raise WorkflowRecoverySchemaError(
            f"workflow recovery store user_version mismatch "
            f"(expected {SCHEMA_VERSION}, got {user_version})"
        )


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
            self._ensure_open()

    def _ensure_open(self) -> None:
        with self._lock, self._connect():
            return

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
                connection.execute("BEGIN IMMEDIATE")
                try:
                    user_version_row = connection.execute("PRAGMA user_version").fetchone()
                    user_version = (
                        int(user_version_row[0]) if user_version_row is not None else 0
                    )
                    tables = {
                        str(row[0])
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master "
                            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        ).fetchall()
                    }
                    if not tables and user_version == 0:
                        for statement in _SCHEMA_STATEMENTS:
                            connection.execute(statement)
                        connection.execute(
                            "INSERT INTO workflow_restart_meta(key, value) "
                            "VALUES ('schema_version', ?)",
                            (SCHEMA_VERSION,),
                        )
                        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    else:
                        _verify_open_schema(connection)
                    connection.commit()
                except Exception:
                    if connection.in_transaction:
                        connection.rollback()
                    raise
                self._initialized_paths.add(resolved_key)
            else:
                _verify_open_schema(connection)
            yield connection

    @staticmethod
    def _decode(
        row: tuple[str, str, int, int, str, str, str, str, str, str, str] | None,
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
            owner_json,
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
        owner = json.loads(str(owner_json))
        if not isinstance(owner, dict):
            raise TypeError("workflow snapshot owner_json must decode to an object")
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
            owner=owner,
        )

    def get(self, execution_id: str) -> WorkflowSnapshot | None:
        if not isinstance(execution_id, str) or not execution_id.strip():
            return None
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT execution_id, workflow_id, revision, next_step, status, "
                "state_json, owner_instance_id, result_json, error, "
                "completed_resume_keys_json, owner_json "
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
        owner_json = _encode_json(dict(snapshot.owner))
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
                        "completed_resume_keys_json, owner_json, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                            owner_json,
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
                "completed_resume_keys_json=?, owner_json=?, updated_at=? "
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
                    owner_json,
                    now,
                    snapshot.execution_id,
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return False
            return True

    def list_active(
        self,
        *,
        limit: int = 256,
        include_interrupted: bool = True,
    ) -> tuple[WorkflowSnapshot, ...]:
        """Non-terminal snapshots, oldest first; an undecodable row is skipped."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        excluded = _TERMINAL_STATUS_VALUES
        if not include_interrupted:
            excluded = (*excluded, JobStatus.INTERRUPTED.value)
        placeholders = ",".join("?" for _ in excluded)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT execution_id, workflow_id, revision, next_step, status, "
                "state_json, owner_instance_id, result_json, error, "
                "completed_resume_keys_json, owner_json "
                f"FROM workflow_restart_snapshots WHERE status NOT IN ({placeholders}) "
                "ORDER BY updated_at ASC, execution_id ASC LIMIT ?",
                (*excluded, limit),
            ).fetchall()
        decoded: list[WorkflowSnapshot] = []
        for row in rows:
            try:
                item = self._decode(row)
            except Exception:
                logger.warning(
                    "skipping undecodable workflow snapshot %r", row[0], exc_info=True
                )
                continue
            if item is not None:
                decoded.append(item)
        return tuple(decoded)

    def list_active_page(
        self,
        *,
        after_execution_id: str | None = None,
        limit: int = 256,
        include_interrupted: bool = True,
    ) -> tuple[tuple[WorkflowSnapshot, ...], str | None]:
        """One keyset page of non-terminal snapshots, ordered by ``execution_id``.

        Returns ``(snapshots, next_cursor)``.  ``next_cursor`` is the last raw
        row id of a full page (undecodable rows included, so they cannot stall
        paging) and ``None`` once the table is exhausted.  Paging by id rather
        than ``updated_at`` keeps the walk stable while rows are rewritten.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        excluded = _TERMINAL_STATUS_VALUES
        if not include_interrupted:
            excluded = (*excluded, JobStatus.INTERRUPTED.value)
        placeholders = ",".join("?" for _ in excluded)
        params: list[Any] = list(excluded)
        cursor_clause = ""
        if after_execution_id is not None:
            cursor_clause = "AND execution_id > ? "
            params.append(after_execution_id)
        params.append(limit)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT execution_id, workflow_id, revision, next_step, status, "
                "state_json, owner_instance_id, result_json, error, "
                "completed_resume_keys_json, owner_json "
                f"FROM workflow_restart_snapshots WHERE status NOT IN ({placeholders}) "
                f"{cursor_clause}ORDER BY execution_id ASC LIMIT ?",
                tuple(params),
            ).fetchall()
        decoded: list[WorkflowSnapshot] = []
        for row in rows:
            try:
                item = self._decode(row)
            except Exception:
                logger.warning(
                    "skipping undecodable workflow snapshot %r", row[0], exc_info=True
                )
                continue
            if item is not None:
                decoded.append(item)
        next_cursor = rows[-1][0] if len(rows) == limit else None
        return tuple(decoded), next_cursor

    def prune_terminal(self, *, older_than_seconds: float) -> int:
        """Delete terminal snapshots last updated more than *older_than_seconds* ago."""
        if (
            isinstance(older_than_seconds, bool)
            or not isinstance(older_than_seconds, (int, float))
            or older_than_seconds < 0
        ):
            raise ValueError("older_than_seconds must be a non-negative number")
        placeholders = ",".join("?" for _ in _TERMINAL_STATUS_VALUES)
        cutoff = time.time() - float(older_than_seconds)
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"DELETE FROM workflow_restart_snapshots WHERE status IN ({placeholders}) "
                "AND updated_at < ?",
                (*_TERMINAL_STATUS_VALUES, cutoff),
            )
            return int(cursor.rowcount)


__all__ = [
    "DEFAULT_WORKFLOW_RECOVERY_DB_FILENAME",
    "SCHEMA_VERSION",
    "WORKFLOW_RECOVERY_DB_ENV",
    "SQLiteRestartRecoveryStore",
    "WorkflowRecoverySchemaError",
    "default_workflow_recovery_db_path",
]
