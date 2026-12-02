"""Tests for cached/indexed lesson embedding lookup in runtime/retriever.py."""
from __future__ import annotations

import os
import subprocess
import sys

import retriever
from sonder_runtime.adapters import embeddings, memory_store


_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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


def _run_in_other_process(tmp_path, code, *args):
    """Run ``code`` in a fresh interpreter: a second Sonder process on the DB."""
    env = dict(os.environ)
    env["SONDER_HOME"] = str(tmp_path / "other-process-home")
    env["PYTHONPATH"] = os.pathsep.join([_REPO_ROOT, os.path.join(_REPO_ROOT, "runtime")])
    result = subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _rank(conn, query):
    return retriever._semantic_rank_with_compatibility(
        conn, query, limit=5, embedding_model="m1", embedding_revision="r1",
    )


_REEMBED_L1 = (
    "import sqlite3, struct, sys\n"
    "c = sqlite3.connect(sys.argv[1])\n"
    "c.execute('UPDATE lessons SET embedding=? WHERE id=?', "
    "(struct.pack('<3f', 0.0, 0.0, 1.0), 'L1'))\n"
    "c.commit()\n"
    "c.close()\n"
)

_CORRUPT_L1_THEN_SELF_HEAL = (
    "import sqlite3, struct, sys\n"
    "db = sys.argv[1]\n"
    "c = sqlite3.connect(db)\n"
    "c.execute('UPDATE lessons SET embedding=? WHERE id=?', "
    "(struct.pack('<2f', float('nan'), 1.0), 'L1'))\n"
    "c.commit()\n"
    "c.close()\n"
    "import self_heal\n"
    # Only the memory store is in scope: never let the child judge or rewrite
    # file-backed config of whatever home it resolves.
    "self_heal._check_file_backed_config = lambda: []\n"
    "self_heal._check_venv = lambda: []\n"
    "self_heal._repair_file_backed_config = lambda issue: None\n"
    "_after, actions = self_heal.repair(db, apply=True)\n"
    "print('|'.join(actions))\n"
)


def test_reembed_from_another_process_is_seen_without_clearing_the_cache(tmp_path):
    db = str(tmp_path / "memory.db")
    conn = memory_store.connect(db)
    try:
        memory_store.add_lesson(
            conn, "L1", "alpha", _blob([1.0, 0.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=3,
        )
        memory_store.add_lesson(
            conn, "L2", "beta", _blob([0.6, 0.8, 0.0]), "i2",
            embedding_model="m1", embedding_revision="r1", embedding_dim=3,
        )
        assert _rank(conn, [1.0, 0.0, 0.0]) == (["L1", "L2"], True)  # cached now
    finally:
        conn.close()

    # Another process re-embeds L1 in place: same row count, same ids.
    _run_in_other_process(tmp_path, _REEMBED_L1, db)

    conn = memory_store.connect(db)
    try:
        assert _rank(conn, [1.0, 0.0, 0.0]) == (["L2", "L1"], True)
        assert _rank(conn, [0.0, 0.0, 1.0])[0][0] == "L1"
    finally:
        conn.close()


def test_self_heal_repair_in_another_process_is_reflected_in_retrieval(tmp_path):
    db = str(tmp_path / "memory.db")
    conn = memory_store.connect(db)
    try:
        memory_store.add_lesson(
            conn, "L1", "alpha", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        memory_store.add_lesson(
            conn, "L2", "beta", _blob([0.6, 0.8]), "i2",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        assert _rank(conn, [1.0, 0.0]) == (["L1", "L2"], True)  # cached now
    finally:
        conn.close()

    out = _run_in_other_process(tmp_path, _CORRUPT_L1_THEN_SELF_HEAL, db)
    assert "cleared bad embedding for lesson L1" in out

    conn = memory_store.connect(db)
    try:
        row = conn.execute("SELECT embedding FROM lessons WHERE id='L1'").fetchone()
        assert row[0] is None
        assert _rank(conn, [1.0, 0.0]) == (["L2"], True)
    finally:
        conn.close()


_VERSION_TRIGGERS = {
    "lesson_vector_version_on_insert",
    "lesson_vector_version_on_delete",
    "lesson_vector_version_on_update",
}


def test_existing_database_without_version_triggers_gets_them_on_connect(tmp_path):
    db = str(tmp_path / "memory.db")
    conn = memory_store.connect(db)
    try:
        # Make it look like a database initialized by a build before the
        # persisted lesson version existed.
        for name in sorted(_VERSION_TRIGGERS):
            conn.execute("DROP TRIGGER %s" % name)
        conn.execute("DROP TABLE lesson_vector_version")
        conn.execute("PRAGMA user_version=0")
        conn.commit()
        assert memory_store.lessons_cache_fingerprint(conn) is None
    finally:
        conn.close()

    conn = memory_store.connect(db)
    try:
        triggers = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='lessons'"
            )
        }
        assert _VERSION_TRIGGERS <= triggers
        _key, (epoch, start) = memory_store.lessons_cache_fingerprint(conn)
        memory_store.add_lesson(
            conn, "L1", "one", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        _key, (epoch_after, after_insert) = memory_store.lessons_cache_fingerprint(conn)
        assert epoch_after == epoch and after_insert > start

        # A rolled-back re-embed does not move the version; a committed one does.
        conn.execute("UPDATE lessons SET embedding=? WHERE id='L1'", (_blob([0.0, 1.0]),))
        conn.rollback()
        assert memory_store.lessons_cache_fingerprint(conn)[1][1] == after_insert
        conn.execute("UPDATE lessons SET embedding=? WHERE id='L1'", (_blob([0.0, 1.0]),))
        conn.commit()
        after_update = memory_store.lessons_cache_fingerprint(conn)[1][1]
        assert after_update > after_insert
        # A text-only edit changes no vector and does not invalidate the cache.
        conn.execute("UPDATE lessons SET text='renamed' WHERE id='L1'")
        conn.commit()
        assert memory_store.lessons_cache_fingerprint(conn)[1][1] == after_update
        assert memory_store.delete_lesson(conn, "L1") is True
        assert memory_store.lessons_cache_fingerprint(conn)[1][1] > after_update
    finally:
        conn.close()


def test_in_memory_databases_are_never_served_from_the_shared_vector_cache():
    # id(conn) is reused once a connection is collected, so an in-memory DB has
    # no stable process-wide key and must not be cached across connections.
    conn = memory_store.connect(":memory:")
    try:
        memory_store.add_lesson(
            conn, "L1", "one", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        assert memory_store.lessons_cache_fingerprint(conn) is None
        retriever.clear_lesson_vector_cache()
        ranked, compat = retriever._semantic_rank_with_compatibility(
            conn, [1.0, 0.0], limit=5, embedding_model="m1", embedding_revision="r1",
        )
        assert compat is True and ranked == ["L1"]
        assert retriever._LESSON_VECTOR_CACHE == {}
    finally:
        conn.close()


def test_retriever_has_no_untested_numpy_branch():
    assert not hasattr(retriever, "_np")


def test_restore_over_backup_then_write_does_not_collide_with_cached_version(tmp_path):
    """Restoring a backup and performing the same count of writes must not hit a stale cache."""
    import shutil

    db = tmp_path / "memory.db"
    backup = tmp_path / "memory.db.bak"

    conn = memory_store.connect(str(db))
    try:
        memory_store.add_lesson(
            conn, "L1", "one", _blob([1.0, 0.0]), "i1",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        memory_store.add_lesson(
            conn, "L2", "two", _blob([0.0, 1.0]), "i2",
            embedding_model="m1", embedding_revision="r1", embedding_dim=2,
        )
        # Ensure WAL is checkpointed into the main file before copying backup.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    shutil.copy2(db, backup)

    # Branch A (live): flip L1 to match [0, 1] and L2 to match [1, 0], and cache it.
    conn = memory_store.connect(str(db))
    try:
        conn.execute(
            "UPDATE lessons SET embedding=? WHERE id='L1'", (_blob([0.0, 1.0]),),
        )
        conn.commit()
        fp_live = memory_store.lessons_cache_fingerprint(conn)
        assert _rank(conn, [1.0, 0.0])[0][0] == "L2"  # cached at fp_live
    finally:
        conn.close()

    # Restore backup over live DB, then make 1 different write (same write count!).
    for suffix in ("-wal", "-shm"):
        sidecar = tmp_path / ("memory.db" + suffix)
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(backup, db)

    conn = memory_store.connect(str(db))
    try:
        conn.execute(
            "UPDATE lessons SET embedding=? WHERE id='L2'", (_blob([0.0, 1.0]),),
        )
        conn.commit()
        fp_restored = memory_store.lessons_cache_fingerprint(conn)
        assert fp_restored != fp_live
        # L1 is still [1.0, 0.0] in the restored DB, so L1 MUST rank first (not stale L2).
        assert _rank(conn, [1.0, 0.0])[0][0] == "L1"
    finally:
        conn.close()
