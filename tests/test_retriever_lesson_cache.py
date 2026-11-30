"""Tests for cached/indexed lesson embedding lookup in runtime/retriever.py."""
from __future__ import annotations

import retriever
from sonder_runtime.adapters import embeddings, memory_store


def _blob(vec):
    return embeddings.to_blob(vec)


def test_semantic_rank_uses_cached_vectors_without_full_table_scan(tmp_path, monkeypatch):
    db = tmp_path / "memory.db"
    conn1 = memory_store.connect(str(db))
    try:
        memory_store.add_lesson(
            conn1, "L1", "alpha lesson text", _blob([1.0, 0.0, 0.0]), "i1",
            embedding_model="nomic", embedding_revision="rev1", embedding_dim=3,
        )
        memory_store.add_lesson(
            conn1, "L2", "beta lesson text", _blob([0.0, 1.0, 0.0]), "i2",
            embedding_model="nomic", embedding_revision="rev1", embedding_dim=3,
        )
        memory_store.add_lesson(
            conn1, "L3", "other model lesson", _blob([1.0, 0.0, 0.0]), "i3",
            embedding_model="other", embedding_revision="rev1", embedding_dim=3,
        )

        all_lessons_calls = []
        orig_all = memory_store.all_lessons

        def spy_all(conn):
            all_lessons_calls.append(1)
            return orig_all(conn)

        monkeypatch.setattr(memory_store, "all_lessons", spy_all)

        ranked1, compat1 = retriever._semantic_rank_with_compatibility(
            conn1, [0.9, 0.1, 0.0], limit=5,
            embedding_model="nomic", embedding_revision="rev1",
        )
        assert compat1 is True
        assert ranked1 == ["L1", "L2"]
        assert all_lessons_calls == []

        # Simulate a normal chat turn writing to interactions (not lessons) and
        # opening a fresh connection for the next turn.
        memory_store.log_interaction(conn1, "turn-1", "hi", "", "hello", "code")
    finally:
        conn1.close()

    conn2 = memory_store.connect(str(db))
    try:
        sql_seen = []
        conn2.set_trace_callback(sql_seen.append)
        try:
            ranked2, compat2 = retriever._semantic_rank_with_compatibility(
                conn2, [0.1, 0.9, 0.0], limit=5,
                embedding_model="nomic", embedding_revision="rev1",
            )
        finally:
            conn2.set_trace_callback(None)

        assert compat2 is True
        assert ranked2 == ["L2", "L1"]
        assert all_lessons_calls == []
        # Cache hit on conn2 must NOT scan embedding blobs from lessons!
        assert not any("embedding" in stmt.lower() for stmt in sql_seen), sql_seen
    finally:
        conn2.close()


def test_lesson_embedding_cache_invalidates_on_insert_update_delete(tmp_path):
    db = tmp_path / "memory.db"
    conn = memory_store.connect(str(db))
    try:
        memory_store.add_lesson(
            conn, "L1", "first", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        memory_store.add_lesson(
            conn, "L2", "second", _blob([0.0, 1.0]), "i2",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        ranked, compat = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert compat is True and ranked[0] == "L1"

        # Insert a closer lesson -> cache must invalidate.
        memory_store.add_lesson(
            conn, "L3", "third", _blob([1.0, 0.0]), "i3",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        ranked_after_insert, _ = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert "L3" in ranked_after_insert

        # Update L2's embedding in-place -> cache must invalidate even though
        # row count and max(rowid) are unchanged.
        memory_store.refresh_lesson_embedding(
            conn, "L2", _blob([0.0, -1.0]), "m1", revision="r1", dimension=2,
        )
        ranked_after_update, _ = retriever._semantic_rank_with_compatibility(
            conn, [0.0, -1.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert ranked_after_update[0] == "L2"

        # Delete L2 -> cache must invalidate.
        assert memory_store.delete_lesson(conn, "L2") is True
        ranked_after_delete, _ = retriever._semantic_rank_with_compatibility(
            conn, [0.0, -1.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert "L2" not in ranked_after_delete
    finally:
        conn.close()


def test_lesson_embedding_cache_preserves_exclude_ids_and_provenance(tmp_path):
    db = tmp_path / "memory.db"
    conn = memory_store.connect(str(db))
    try:
        memory_store.add_lesson(
            conn, "L1", "one", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        ranked, compat = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5, exclude_ids={"L1"},
            embedding_model="m1", embedding_revision="r1",
        )
        assert ranked == [] and compat is False

        ranked_wrong_model, compat_wrong_model = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5,
            embedding_model="m2", embedding_revision="r1",
        )
        assert ranked_wrong_model == [] and compat_wrong_model is False

        ranked_wrong_rev, compat_wrong_rev = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5,
            embedding_model="m1", embedding_revision="r2",
        )
        assert ranked_wrong_rev == [] and compat_wrong_rev is False

        # Uncommitted insert must be visible inside tx and not leak on rollback.
        conn.execute("BEGIN")
        memory_store.insert_lesson_in_transaction(
            conn, "L_TX", "uncommitted", _blob([0.0, 1.0]), "i_tx",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        ranked_tx, compat_tx = retriever._semantic_rank_with_compatibility(
            conn, [0.0, 1.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert compat_tx is True and ranked_tx[0] == "L_TX"
        conn.rollback()

        ranked_post_rb, compat_post_rb = retriever._semantic_rank_with_compatibility(
            conn, [0.0, 1.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert compat_post_rb is True and "L_TX" not in ranked_post_rb
    finally:
        conn.close()
