"""Lesson and fact writes pass the memory policy write gate."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import server
from runtime import reflection
from sonder_runtime.adapters import embeddings, memory_store as ms
from sonder_runtime.application.memory.memory_policy import (
    MemoryClass,
    MemoryPolicy,
    RetrievalDisposition,
    WriteDecision,
)
from sonder_runtime.domain.common.errors import InvalidInput

_LESSON = "Use collections.deque for O(1) queue pops."


def _candidate():
    return {
        "status": "candidate",
        "lesson_id": "prepared-id",
        "text": _LESSON,
        "embedding": None,
        "embedding_blob": None,
        "embedding_model": None,
        "embedding_revision": None,
        "embedding_dim": None,
    }


def _store(interaction_id):
    conn = ms.connect(":memory:")
    conn.execute("BEGIN IMMEDIATE")
    result = reflection.store_prepared_lesson(conn, interaction_id, _candidate())
    conn.commit()
    return conn, result


def test_legitimate_lesson_write_still_passes_the_gate():
    conn, result = _store("source-id")
    assert result["result"] == "stored"
    assert ms.get_lesson_text(conn, "prepared-id") == _LESSON


def test_lesson_without_provenance_is_refused_and_not_stored():
    conn, result = _store("   ")
    assert result == {
        "terminal_state": ms.DISTILLATION_NO_LESSON,
        "result": "memory_policy_refused",
    }
    assert conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0


def test_maybe_add_lesson_surfaces_refusal_as_exception():
    from sonder_runtime.application.memory.write_gate import MemoryWriteRefused

    conn = ms.connect(":memory:")
    with pytest.raises(MemoryWriteRefused, match="provenance is required"):
        reflection.maybe_add_lesson(
            conn, " ", "task", "response", "tests_passed",
            offload_fn=lambda **kw: _LESSON, embed_fn=lambda t: None,
        )
    assert conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0


@pytest.fixture
def legacy_surface(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setattr(embeddings, "embed", lambda _text: None)
    return tmp_path / "memory.db"


def test_legitimate_fact_write_still_passes_the_gate(legacy_surface):
    assert server.sonder_remember_fact("deploy target is staging-1").startswith(
        "Remembered fact"
    )


def test_fact_write_refused_by_the_application_policy_surfaces_and_stores_nothing(
    legacy_surface, monkeypatch,
):
    app = server._application()

    def refuse(memory_class, **kwargs):
        from sonder_runtime.application.memory.memory_policy import MemoryClass

        return WriteDecision(
            RetrievalDisposition.EXCLUDE, MemoryClass(memory_class), ("test refusal",),
        )

    monkeypatch.setattr(app.memory, "policy", SimpleNamespace(write=refuse))
    with pytest.raises(InvalidInput, match="test refusal"):
        server.sonder_remember_fact("deploy target is staging-9")
    conn = ms.connect(str(legacy_surface))
    try:
        assert ms.facts_for_project(conn, "default") == []
    finally:
        conn.close()


class _RefusingPolicy(MemoryPolicy):
    def write(self, memory_class, **kwargs):
        return WriteDecision(
            RetrievalDisposition.EXCLUDE, MemoryClass(memory_class), ("test refusal",),
        )


def test_store_prepared_lesson_honours_an_injected_policy():
    conn = ms.connect(":memory:")
    conn.execute("BEGIN IMMEDIATE")
    result = reflection.store_prepared_lesson(
        conn, "source-id", _candidate(), policy=_RefusingPolicy(),
    )
    conn.commit()
    assert result["result"] == "memory_policy_refused"
    assert conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0


def test_lesson_refused_by_the_application_policy_stores_nothing(
    legacy_surface, monkeypatch,
):
    monkeypatch.setattr(server._application().memory, "policy", _RefusingPolicy())
    monkeypatch.setattr(
        server.reflection, "prepare_pitfall_candidate", lambda *a, **k: _candidate(),
    )
    lesson_id, note = server._record_failure_pitfall(
        "source-id", "task", "response", "boom",
    )
    assert lesson_id == ""
    assert note == "pitfall lesson refused by the memory policy"
    conn = ms.connect(str(legacy_surface))
    try:
        assert conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0] == 0
    finally:
        conn.close()
