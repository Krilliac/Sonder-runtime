"""Thread-local SQLite handle shared by the nested store opens of one chat turn.

Turn-handle rule: inside ``turn_db_scope`` the scope's connection is shared with
every nested ``_open_db()`` caller in the turn. Commit (or roll back) the turn's
own writes on it before calling anything that may open the store; a borrower's
commit, rollback or close acts on whatever is uncommitted on the shared handle,
exactly as it would on its own connection.

Callers enter the scopes (see ``enter_all``) inside their ``try``, so a failing
open of one scope still unwinds the ones already entered: the system-context
pin is released even when the turn-DB open raises.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from typing import Any

DbPath = str | os.PathLike[str]

# Per-thread pin: ``entry`` is ``(db_path, connection)`` while a scope is open.
TURN_DB = threading.local()


class BorrowedConnection:
    """A borrower's view of the current turn's thread-local SQLite handle.

    It behaves like the private ``sqlite3.Connection`` the borrower would
    otherwise have opened: ``with conn:`` commits on success and rolls back on
    an exception, and ``close()`` discards any transaction the borrower left
    open (``sqlite3.Connection.close`` does not commit), restores connection
    attributes the borrower changed, and detaches the view so later use raises
    ``ProgrammingError`` exactly as a closed connection does. Only the shared
    handle itself stays open; the turn scope closes it.

    Borrowed only when the shared handle has no open transaction (see
    ``borrowable_handle``), so any transaction open at ``close()`` was
    opened after the borrow, i.e. by this borrower in the sequential nested
    call pattern this serves; a turn must not leave its own uncommitted writes
    on the shared handle across a nested borrower's lifetime, since the
    borrower's commit/rollback/close acts on them exactly as it would on a
    private connection's. Thread affinity: the shared handle is
    thread-local and ``check_same_thread=True``; never pass a view across
    threads.
    """

    __slots__ = ("_conn", "_closed", "_saved_attrs")

    def __init__(self, conn: sqlite3.Connection) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_saved_attrs", {})

    def _target(self) -> sqlite3.Connection:
        if object.__getattribute__(self, "_closed"):
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        conn: sqlite3.Connection = object.__getattribute__(self, "_conn")
        return conn

    def close(self) -> None:
        if object.__getattribute__(self, "_closed"):
            return None
        object.__setattr__(self, "_closed", True)
        conn = object.__getattribute__(self, "_conn")
        saved = object.__getattribute__(self, "_saved_attrs")
        try:
            if conn.in_transaction:
                conn.rollback()
        finally:
            for name, value in saved.items():
                setattr(conn, name, value)
            saved.clear()
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_target")(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        conn = object.__getattribute__(self, "_target")()
        saved = object.__getattribute__(self, "_saved_attrs")
        if name not in saved:
            saved[name] = getattr(conn, name)
        setattr(conn, name, value)

    def __enter__(self) -> BorrowedConnection:
        object.__getattribute__(self, "_target")()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        # sqlite3.Connection.__exit__: commit on success, roll back on error,
        # never suppress the exception.
        result: bool = object.__getattribute__(self, "_target")().__exit__(exc_type, exc, tb)
        return result


def borrowable_handle(db_path: DbPath) -> sqlite3.Connection | None:
    """The turn's shared handle when a borrower may use it, else None.

    Never lend a handle with an open transaction: the borrower's commit,
    rollback or close would act on work it does not own.
    """
    active = getattr(TURN_DB, "entry", None)
    if (
        active is not None
        and active[0] == db_path
        and not getattr(active[1], "in_transaction", False)
    ):
        handle: sqlite3.Connection = active[1]
        return handle
    return None


def borrow_or_open(
    db_path: DbPath,
    connect: Callable[..., sqlite3.Connection],
    **connect_kwargs: Any,
) -> sqlite3.Connection | BorrowedConnection:
    """A borrowed view of the turn's shared handle, else ``connect(db_path, **kwargs)``."""
    shared = borrowable_handle(db_path)
    if shared is not None:
        return BorrowedConnection(shared)
    return connect(db_path, **connect_kwargs)


@contextlib.contextmanager
def turn_db_scope(
    db_path: DbPath, open_db: Callable[[], sqlite3.Connection]
) -> Iterator[sqlite3.Connection | BorrowedConnection]:
    """Reuse one thread-local SQLite handle across nested open_db calls in a turn.

    Nested callers get a borrowed view (see ``BorrowedConnection``) when
    targeting the same DB path and no transaction is open on the shared
    handle; otherwise a fresh connection from ``open_db`` is opened and pinned
    for the inner scope, and the outer pin is restored when that scope exits.
    The real handle is always closed on exit.
    """
    shared = borrowable_handle(db_path)
    if shared is not None:
        borrowed = BorrowedConnection(shared)
        try:
            yield borrowed
        finally:
            borrowed.close()
        return
    previous = getattr(TURN_DB, "entry", None)
    conn = open_db()
    # Only a real connection is pinned (a test double opened through a
    # patched open_db is used as-is, as before the turn scope existed).
    entry = (db_path, conn) if isinstance(conn, sqlite3.Connection) else None
    if entry is not None:
        TURN_DB.entry = entry
    try:
        yield conn
    finally:
        try:
            if entry is not None and getattr(TURN_DB, "entry", None) is entry:
                TURN_DB.entry = previous
        finally:
            conn.close()


def scope_factory(
    get_db_path: Callable[[], DbPath],
    get_open_db: Callable[[], Callable[[], sqlite3.Connection]],
) -> Callable[[], contextlib.AbstractContextManager[sqlite3.Connection | BorrowedConnection]]:
    """A ``turn_db_scope`` taking its path and opener from callables at each call.

    The callables are resolved when the scope is entered, so a caller that
    rebinds its path or opener (a test patching them) still steers the scope.
    """
    def scope() -> contextlib.AbstractContextManager[sqlite3.Connection | BorrowedConnection]:
        return turn_db_scope(get_db_path(), get_open_db())
    return scope


def bindings(
    get_db_path: Callable[[], DbPath],
    get_open_db: Callable[[], Callable[[], sqlite3.Connection]],
) -> tuple[
    Callable[[], contextlib.AbstractContextManager[sqlite3.Connection | BorrowedConnection]],
    threading.local,
    type[BorrowedConnection],
]:
    """``(scope, TURN_DB, BorrowedConnection)`` for a host module that re-exports them.

    ``scope`` resolves the path and opener through the callables on every call.
    """
    return scope_factory(get_db_path, get_open_db), TURN_DB, BorrowedConnection


def enter_all(
    stack: contextlib.ExitStack, *managers: contextlib.AbstractContextManager[Any]
) -> Any:
    """Enter each context manager on ``stack`` in order; return the last one's value."""
    value = None
    for manager in managers:
        value = stack.enter_context(manager)
    return value
