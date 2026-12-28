"""Adapter: SQLite-backed checkpoint storage.

Moved from domain.automation.checkpoint to satisfy the architecture rule
that sqlite3.connect calls live only in the adapters layer.
"""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import transaction as owned_sqlite_transaction  # isort: skip

from contextlib import contextmanager  # isort: skip
import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from sonder_runtime.domain.automation.checkpoint import Checkpoint

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

_DEFAULT_MAX_CHECKPOINTS = 20


class CheckpointStore:
    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS checkpoints (
        checkpoint_id TEXT PRIMARY KEY,
        session_id    TEXT NOT NULL,
        step_index    INTEGER NOT NULL,
        status        TEXT NOT NULL,
        context_json  TEXT NOT NULL DEFAULT '{}',
        created_at    REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_cp_session
        ON checkpoints (session_id, step_index);
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        max_checkpoints: int = _DEFAULT_MAX_CHECKPOINTS,
    ) -> None:
        self._db_path = str(db_path)
        self._max_checkpoints = max(1, max_checkpoints)
        self._lock = threading.Lock()
        self._memory_rows: tuple[tuple[object, ...], ...] = ()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        path = self._db_path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Each operation closes on its constructing thread. In-memory mode
        # retains only canonical rows between operations, never a SQLite handle
        # belonging to a worker that may have exited. The existing store lock
        # serializes snapshot replacement; failed transactions retain old rows.
        with owned_sqlite_transaction(path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(self._SCHEMA)
            if path == ":memory:":
                conn.executemany("INSERT INTO checkpoints VALUES (?,?,?,?,?,?)", self._memory_rows)
            yield conn
            if path == ":memory:":
                rows = tuple(tuple(row) for row in conn.execute("SELECT * FROM checkpoints"))
        if path == ":memory:":
            self._memory_rows = rows

    def save(self, checkpoint: Checkpoint) -> str:
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(checkpoint_id, session_id, step_index, status, "
                "context_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    checkpoint.checkpoint_id,
                    checkpoint.session_id,
                    checkpoint.step_index,
                    checkpoint.status,
                    json.dumps(checkpoint.context, default=str),
                    checkpoint.created_at,
                ),
            )
            self._prune(conn, checkpoint.session_id)
            conn.commit()
        return checkpoint.checkpoint_id

    def latest(self, session_id: str) -> Checkpoint | None:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE session_id=? "
                "ORDER BY step_index DESC, created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_checkpoint(row)

    def get(self, checkpoint_id: str) -> Checkpoint | None:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id=?",
                (checkpoint_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_checkpoint(row)

    def list_checkpoints(
        self, session_id: str, limit: int = 10,
    ) -> list[Checkpoint]:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        bounded = max(1, min(limit, 1000))
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM checkpoints WHERE session_id=? "
                "ORDER BY step_index DESC, created_at DESC LIMIT ?",
                (session_id, bounded),
            ).fetchall()
        return [self._row_to_checkpoint(r) for r in rows]

    def delete(self, checkpoint_id: str) -> bool:
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM checkpoints WHERE checkpoint_id=?",
                (checkpoint_id,),
            )
            conn.commit()
        return cursor.rowcount > 0

    def clear_session(self, session_id: str) -> int:
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM checkpoints WHERE session_id=?",
                (session_id,),
            )
            conn.commit()
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._memory_rows = ()

    def _prune(self, conn: sqlite3.Connection, session_id: str) -> None:
        conn.execute(
            "DELETE FROM checkpoints WHERE session_id=? "
            "AND checkpoint_id NOT IN ("
            "  SELECT checkpoint_id FROM checkpoints "
            "  WHERE session_id=? "
            "  ORDER BY step_index DESC, created_at DESC "
            "  LIMIT ?"
            ")",
            (session_id, session_id, self._max_checkpoints),
        )

    @staticmethod
    def _row_to_checkpoint(row: sqlite3.Row) -> Checkpoint:
        raw_context = row["context_json"]
        try:
            parsed = json.loads(raw_context)
        except (TypeError, ValueError):
            logger.warning(
                "checkpoint %r has malformed context_json; degrading to empty context",
                row["checkpoint_id"],
            )
            parsed = {}
        if not isinstance(parsed, dict):
            logger.warning(
                "checkpoint %r context_json is not a JSON object; degrading to empty context",
                row["checkpoint_id"],
            )
            parsed = {}
        return Checkpoint(
            checkpoint_id=row["checkpoint_id"],
            session_id=row["session_id"],
            step_index=row["step_index"],
            status=row["status"],
            context=parsed,
            created_at=row["created_at"],
        )


def can_resume(session_id: str, store: CheckpointStore) -> bool:
    cp = store.latest(session_id)
    return cp is not None and cp.status not in ("completed", "failed", "cancelled")


def resume_point(session_id: str, store: CheckpointStore) -> int:
    cp = store.latest(session_id)
    if cp is None:
        return 0
    return cp.step_index


def retire_session_checkpoints(
    store: CheckpointStore,
    session_id: str,
    *,
    terminal_durable: bool = True,
    audit_event: Callable[[str, dict[str, object]], object] | None = None,
) -> dict[str, object]:
    """Clear retained checkpoints after terminal session state is durable (Rank #11).

    Returns bounded ``{deleted_checkpoints, status}`` lifecycle telemetry and
    reports a retryable failure status without leaking exception text or state.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        return {"deleted_checkpoints": 0, "status": "invalid_session_id"}
    if terminal_durable is not True:
        return {"deleted_checkpoints": 0, "status": "deferred_non_terminal"}
    retained: list[Checkpoint] = []
    if callable(audit_event):
        try:
            retained = store.list_checkpoints(session_id, limit=1)
        except Exception:  # noqa: BLE001 - malformed row must not block retirement
            retained = []
    try:
        deleted = int(store.clear_session(session_id))
    except Exception:  # noqa: BLE001 - retryable retirement reports bounded status
        safe_sid = session_id.replace("\r", " ").replace("\n", " ")[:64]
        logger.warning("session checkpoint retirement failed for session_id=%r", safe_sid)
        if callable(audit_event):
            try:
                audit_event("SESSION_CHECKPOINT_CLEANUP_RETRYABLE", {"deleted_checkpoints": 0, "status": "retryable_error"})
            except Exception:
                logger.debug("checkpoint cleanup audit emit failed", exc_info=True)
        return {"deleted_checkpoints": 0, "status": "retryable_error"}
    status = "cleared" if deleted > 0 else "empty"
    if callable(audit_event):
        try:
            detail: dict[str, object] = {"deleted_checkpoints": deleted, "status": status}
            if retained:
                detail["last_step_index"] = retained[0].step_index
            audit_event("SESSION_CHECKPOINT_CLEARED", detail)
        except Exception:
            logger.debug("checkpoint cleared audit emit failed", exc_info=True)
    return {"deleted_checkpoints": deleted, "status": status}


__all__ = [
    "CheckpointStore",
    "can_resume",
    "resume_point",
    "retire_session_checkpoints",
]
