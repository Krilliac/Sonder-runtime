"""Read-only SQLite task status lookup adapter for ``RePromptWakeupService``.

Strictly bounded (``LIMIT 1``, parameterized ``?``, ``mode=ro``,
``PRAGMA query_only = ON``, ``contextlib.closing``): never creates ``SONDER_HOME``
or missing DB files, never mutates rows, never claims leases, and never triggers
migrations.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import cast

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect
from sonder_runtime.domain.reprompt_wakeup import is_valid_task_id
from sonder_runtime.platform import paths as runtime_paths

_SQLITE_TIMEOUT_SECONDS = 2.0

_TERMINAL_STATUS_ALIASES: dict[str, str] = {
    "complete": "completed",
    "finished": "completed",
    "success": "succeeded",
    "fail": "failed",
    "err": "error",
    "cancel": "cancelled",
}

_STORE_QUERIES: tuple[tuple[str, str], ...] = (
    ("fleet_agents", "SELECT status FROM fleet_agents WHERE id = ? LIMIT 1"),
    ("autopilot_runs", "SELECT status FROM autopilot_runs WHERE id = ? LIMIT 1"),
    ("tasks", "SELECT status FROM tasks WHERE id = ? LIMIT 1"),
)


def _normalize_status(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    return _TERMINAL_STATUS_ALIASES.get(normalized, normalized)


def _resolve_state_db_readonly(filename: str, env_var: str) -> Path:
    """Resolve a state DB path purely without calling ``ensure_home()``."""
    configured = runtime_paths.configured_home()
    if configured is not None:
        return configured / filename
    override = os.environ.get(env_var, "").strip()
    if override:
        return Path(override).expanduser()
    return runtime_paths.default_home() / filename


def _resolve_fleet_db_path() -> Path:
    return _resolve_state_db_readonly("fleet.db", "SONDER_FLEET_DB")


def _resolve_autopilot_db_path() -> Path:
    return _resolve_state_db_readonly("autopilot.db", "SONDER_AUTOPILOT_DB")


def _resolve_tasks_db_path() -> Path:
    override = os.environ.get("SONDER_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return runtime_paths.default_home() / "memory.db"


def _query_status_readonly(db_path: Path, query: str, task_id: str) -> str | None:
    try:
        if not db_path.is_file():
            return None
        resolved = db_path.resolve()
        uri = f"{resolved.as_uri()}?mode=ro"
        connect_fn = cast("Callable[..., sqlite3.Connection]", owned_sqlite_connect)
        with contextlib.closing(
            connect_fn(uri, uri=True, timeout=_SQLITE_TIMEOUT_SECONDS)
        ) as conn:
            conn.execute("PRAGMA query_only = ON")
            row = conn.execute(query, (task_id,)).fetchone()
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return None
    if row is None or not row:
        return None
    return _normalize_status(row[0])


def default_task_status_lookup(task_id: str) -> str | None:
    """Look up a task's current status read-only across persisted Sonder stores.

    Checks ``fleet.db`` (``fleet_agents``), ``autopilot.db``
    (``autopilot_runs``), and ``memory.db`` (``tasks``) in order without
    creating directories or database files. Returns ``None`` if ``task_id`` is
    invalid, stores are absent or uninitialized, or no matching row exists.
    """
    if not is_valid_task_id(task_id):
        return None
    resolvers = (
        (_resolve_fleet_db_path, _STORE_QUERIES[0][1]),
        (_resolve_autopilot_db_path, _STORE_QUERIES[1][1]),
        (_resolve_tasks_db_path, _STORE_QUERIES[2][1]),
    )
    for resolve_path, query in resolvers:
        try:
            db_path = resolve_path()
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            continue
        status = _query_status_readonly(db_path, query, task_id)
        if status is not None:
            return status
    return None


__all__ = ["default_task_status_lookup"]
