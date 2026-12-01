"""Borrowed turn DB handles keep real sqlite3.Connection semantics (ag-perf-002).

Inside a chat turn, nested ``_open_db()`` callers share the turn's
thread-local handle. Each borrower must still see its connection behave like
the private one it used to open: ``with conn:`` commits or rolls back, and
``close()`` discards uncommitted work instead of leaving it (and the write
lock) on the shared handle.
"""
from __future__ import annotations

import sqlite3

import pytest

import server
from sonder_runtime.adapters import memory_store


@pytest.fixture
def turn_db(tmp_path, monkeypatch):
    db = tmp_path / "turn.db"
    monkeypatch.setattr(server, "_DB_PATH", str(db))
    setup = memory_store.connect(str(db))
    try:
        setup.execute("CREATE TABLE scratch(v TEXT)")
        setup.commit()
    finally:
        setup.close()
    return db


def _rows(db):
    other = sqlite3.connect(str(db), timeout=0)
    try:
        return [r[0] for r in other.execute("SELECT v FROM scratch ORDER BY rowid")]
    finally:
        other.close()


def _write_from_other_connection(db, value):
    """Take the write lock from a second connection without waiting for it."""
    other = sqlite3.connect(str(db), timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("INSERT INTO scratch(v) VALUES(?)", (value,))
        other.execute("COMMIT")
    finally:
        other.close()


def test_borrowed_with_block_commits_on_success(turn_db):
    with server._turn_db_scope() as outer:
        borrowed = server._open_db()
        assert isinstance(borrowed, server._BorrowedConnection)
        with borrowed:
            borrowed.execute("INSERT INTO scratch(v) VALUES('ok')")
        assert outer.in_transaction is False
        assert _rows(turn_db) == ["ok"]
        borrowed.close()


def test_borrowed_with_block_rolls_back_on_exception(turn_db):
    with server._turn_db_scope() as outer:
        borrowed = server._open_db()
        with pytest.raises(RuntimeError):
            with borrowed:
                borrowed.execute("INSERT INTO scratch(v) VALUES('bad')")
                raise RuntimeError("boom")
        assert outer.in_transaction is False
        assert outer.execute("SELECT COUNT(*) FROM scratch").fetchone()[0] == 0
        borrowed.close()
    assert _rows(turn_db) == []


def test_nested_begin_immediate_write_commits_and_releases_the_lock(turn_db):
    # Scenario A: the _record_failure_pitfall shape.
    with server._turn_db_scope():
        conn = server._open_db()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO scratch(v) VALUES('lesson')")
        finally:
            conn.close()
        # Committed now, not at scope close, and the write lock is free: a
        # second connection that refuses to wait can write immediately.
        assert _rows(turn_db) == ["lesson"]
        _write_from_other_connection(turn_db, "other-writer")
    assert _rows(turn_db) == ["lesson", "other-writer"]


def test_record_failure_pitfall_commits_inside_a_turn_scope(turn_db, monkeypatch):
    monkeypatch.setattr(
        server.reflection, "prepare_pitfall_candidate",
        lambda *_a, **_k: {"status": "candidate"},
    )
    monkeypatch.setattr(server.reflection, "lesson_policy", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_application", lambda: None)

    def store(conn, interaction_id, candidate, policy=None):
        conn.execute("INSERT INTO scratch(v) VALUES(?)", ("pitfall-" + interaction_id,))
        return {"result": "stored", "lesson_id": "L-" + interaction_id}

    monkeypatch.setattr(server.reflection, "store_prepared_lesson", store)

    with server._turn_db_scope():
        lesson_id, note = server._record_failure_pitfall("i1", "task", "resp", "ParseError: x")
        assert (lesson_id, note) == ("L-i1", "")
        assert _rows(turn_db) == ["pitfall-i1"]
        _write_from_other_connection(turn_db, "concurrent")
    assert _rows(turn_db) == ["pitfall-i1", "concurrent"]


def test_failed_nested_write_is_not_committed_by_the_outer_turn(turn_db):
    # Scenario B: a nested writer raises before commit and closes; the turn
    # then commits its own unrelated work on the shared handle.
    with server._turn_db_scope() as outer:
        conn = server._open_db()
        try:
            conn.execute("INSERT INTO scratch(v) VALUES('half-written')")
            raise RuntimeError("writer failed before commit")
        except RuntimeError:
            pass
        finally:
            conn.close()
        outer.execute("INSERT INTO scratch(v) VALUES('unrelated')")
        outer.commit()
    assert _rows(turn_db) == ["unrelated"]


def test_closed_borrowed_view_behaves_like_a_closed_connection(turn_db):
    with server._turn_db_scope() as outer:
        borrowed = server._open_db()
        borrowed.row_factory = None
        borrowed.close()
        borrowed.close()  # idempotent, like sqlite3.Connection.close
        with pytest.raises(sqlite3.ProgrammingError):
            borrowed.execute("SELECT 1")
        # The shared handle is still open and its row_factory was restored.
        assert outer.row_factory is sqlite3.Row
        assert outer.execute("SELECT 1").fetchone()[0] == 1


def test_nested_turn_scope_discards_its_uncommitted_work(turn_db):
    with server._turn_db_scope() as outer:
        with server._turn_db_scope() as inner:
            assert isinstance(inner, server._BorrowedConnection)
            inner.execute("INSERT INTO scratch(v) VALUES('inner-uncommitted')")
        assert outer.in_transaction is False
    assert _rows(turn_db) == []


def test_turn_db_scope_restores_the_outer_pin_after_a_transactional_nested_scope(turn_db):
    with server._turn_db_scope() as outer:
        outer.execute("BEGIN")
        try:
            with server._turn_db_scope() as inner:
                assert inner is not outer
                assert server._TURN_DB.entry == (server._DB_PATH, inner)
            assert server._TURN_DB.entry == (server._DB_PATH, outer)
        finally:
            outer.rollback()
        nested = server._open_db()
        try:
            assert isinstance(nested, server._BorrowedConnection)
            assert object.__getattribute__(nested, "_conn") is outer
        finally:
            nested.close()
    assert getattr(server._TURN_DB, "entry", None) is None
