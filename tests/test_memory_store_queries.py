"""SQL pushdown and query-efficiency tests for memory_store and callers."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import server
from sonder_runtime.adapters import embeddings, memory_store
from sonder_runtime.interfaces.http.facades import slash_helpers


def test_session_turns_limit_pushes_order_and_limit_into_sql():
    conn = memory_store.connect(":memory:")
    try:
        for i in range(15):
            memory_store.log_interaction(
                conn,
                f"t{i}",
                f"task {i}",
                "",
                f"resp {i}",
                "code",
                session_id="S1",
            )
        sql_seen: list[str] = []
        conn.set_trace_callback(sql_seen.append)
        try:
            recent = memory_store.session_turns(conn, "S1", limit=4)
        finally:
            conn.set_trace_callback(None)

        assert [row["id"] for row in recent] == ["t11", "t12", "t13", "t14"]
        assert any("ORDER BY ts DESC, rowid DESC LIMIT" in stmt for stmt in sql_seen), sql_seen
        assert memory_store.session_turns(conn, "S1", limit=0) == []
        all_turns = memory_store.session_turns(conn, "S1")
        assert len(all_turns) == 15
        assert [row["id"] for row in all_turns[:2]] == ["t0", "t1"]
    finally:
        conn.close()


def test_server_side_history_passes_limit_to_session_turns():
    seen_limits: list[int | None] = []

    def fake_turns(_conn, _sid, *, limit=None):
        seen_limits.append(limit)
        return [
            {"id": str(i), "task": f"q{i}", "response": f"a{i}"}
            for i in range(limit or 10)
        ]

    class _Conn:
        def close(self):
            pass

    serve_mod = SimpleNamespace(
        _SESSION_FACADE=None,
        _strip_footer=lambda text: text,
        _serve_logger=SimpleNamespace(warning=lambda *a, **k: None),
        server=SimpleNamespace(
            _resolve_session=lambda name: "sid-1",
            _open_db=lambda: _Conn(),
        ),
    )

    history = slash_helpers.server_side_history(
        serve_mod, "demo", limit=3, session_turns_fn=fake_turns,
    )
    assert seen_limits == [3]
    assert len(history) == 6

    # Backwards-compatibility: 2-arg stub without limit still works.
    legacy_history = slash_helpers.server_side_history(
        serve_mod,
        "demo",
        limit=2,
        session_turns_fn=lambda _c, _s: [
            {"id": str(i), "task": f"q{i}", "response": f"a{i}"} for i in range(5)
        ],
    )
    assert len(legacy_history) == 4
    assert legacy_history[-1]["content"] == "a4"


def test_facts_for_project_newest_first_limit_and_skip_embedding():
    conn = memory_store.connect(":memory:")
    try:
        blob = b"\x01\x02\x03\x04" * 64
        for i in range(10):
            memory_store.add_fact(conn, f"f{i}", "proj", f"fact {i}", embedding=blob)

        sql_seen: list[str] = []
        conn.set_trace_callback(sql_seen.append)
        try:
            newest = memory_store.facts_for_project(
                conn, "proj", limit=3, newest_first=True, include_embedding=False,
            )
        finally:
            conn.set_trace_callback(None)

        assert [row["id"] for row in newest] == ["f9", "f8", "f7"]
        assert all("embedding" not in row for row in newest)
        assert any("ORDER BY ts DESC, rowid DESC LIMIT" in stmt for stmt in sql_seen), sql_seen
        assert all("embedding" not in stmt for stmt in sql_seen), sql_seen

        assert memory_store.facts_for_project(conn, "proj", limit=0) == []

        default_rows = memory_store.facts_for_project(conn, "proj")
        assert len(default_rows) == 10
        assert [row["id"] for row in default_rows[:2]] == ["f0", "f1"]
        assert default_rows[0]["embedding"] == blob
    finally:
        conn.close()


def test_server_answer_queries_project_facts_newest_first_without_embedding(monkeypatch):
    conn = memory_store.connect(":memory:")
    try:
        for i in range(5):
            memory_store.add_fact(conn, f"f{i}", "proj", f"fact {i}", embedding=b"\x00" * 32)
        monkeypatch.setattr(embeddings, "embed", lambda _text: None)
        monkeypatch.setattr(server, "_make_generate", lambda *a, **k: (lambda _prompt: "ok"))
        monkeypatch.setattr(server, "_preference_facts", lambda *a, **k: [])
        monkeypatch.setattr(server.retriever, "retrieve", lambda *a, **k: [])

        calls: list[dict] = []
        real_facts = memory_store.facts_for_project

        def spy_facts(c, proj, **kwargs):
            calls.append({"project": proj, "kwargs": kwargs})
            return real_facts(c, proj, **kwargs)

        monkeypatch.setattr(memory_store, "facts_for_project", spy_facts)
        _resp, _iid, trace = server._answer(
            conn, "hello", "model", "system", 0.2, 64, 1024,
            "sess", "proj", None, trace=True,
        )
        assert calls
        assert calls[0]["kwargs"].get("newest_first") is True
        assert calls[0]["kwargs"].get("include_embedding") is False
        assert "fact 4" in trace["augmented_prompt"]
    finally:
        conn.close()


def test_connect_skips_wal_pragma_and_init_db_after_first_init(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "repeat.db"
    executed_per_open: list[list[str]] = []
    real_owned = memory_store.owned_sqlite_connect

    def tracing_owned(path, **kwargs):
        conn = real_owned(path, **kwargs)
        log: list[str] = []
        executed_per_open.append(log)
        conn.set_trace_callback(log.append)
        return conn

    init_calls = []
    real_init = memory_store.init_db

    def spy_init(conn):
        init_calls.append(1)
        return real_init(conn)

    monkeypatch.setattr(memory_store, "owned_sqlite_connect", tracing_owned)
    monkeypatch.setattr(memory_store, "init_db", spy_init)

    c1 = memory_store.connect(str(db))
    c1.close()
    assert len(init_calls) == 1
    assert any("journal_mode=WAL" in s for s in executed_per_open[0])

    c2 = memory_store.connect(str(db))
    try:
        assert len(init_calls) == 1
        assert not any("journal_mode" in s for s in executed_per_open[1]), executed_per_open[1]
        assert any("busy_timeout=30000" in s for s in executed_per_open[1]), executed_per_open[1]
        c2.set_trace_callback(None)
        assert c2.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert c2.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        c2.close()

    # Replacing the file with a fresh empty DB must trigger re-initialization.
    db.unlink()
    c3 = memory_store.connect(str(db))
    c3.close()
    assert len(init_calls) == 2
    assert any("journal_mode=WAL" in s for s in executed_per_open[2])


def test_turn_db_scope_reuses_thread_local_handle_and_closes_on_exit(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "turn_reuse.db"
    monkeypatch.setattr(server, "_DB_PATH", str(db))

    connect_calls = []
    real_connect = memory_store.connect

    def spy_connect(path=":memory:", check_same_thread=True):
        connect_calls.append(path)
        return real_connect(path, check_same_thread=check_same_thread)

    monkeypatch.setattr(memory_store, "connect", spy_connect)

    with server._turn_db_scope() as outer:
        assert len(connect_calls) == 1
        nested1 = server._open_db()
        memory_store.add_fact(nested1, "f1", "proj", "hello")
        nested1.close()
        assert len(connect_calls) == 1

        # Outer connection must still be open after nested close().
        assert [r["id"] for r in memory_store.facts_for_project(outer, "proj")] == ["f1"]

        # Inside an active transaction on outer, nested _open_db must open a
        # separate short-lived connection instead of sharing the open tx.
        outer.execute("BEGIN")
        try:
            separate = server._open_db()
            try:
                assert len(connect_calls) == 2
            finally:
                separate.close()
        finally:
            outer.rollback()

    # Exiting _turn_db_scope must close the real underlying connection.
    with pytest.raises(sqlite3.ProgrammingError):
        outer.execute("SELECT 1")
