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
