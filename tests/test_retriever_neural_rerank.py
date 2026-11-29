"""Neural rerank wiring in retriever.retrieve_with_ids (flag SONDER_NEURAL_RERANK).

The gateway is a fake: live /v1/rerank is not exercised here.
"""
import pytest

import memory_store as ms
import retriever as r
import sonder_runtime.adapters.embeddings as e
from sonder_runtime.application.ports.model_gateway import RerankScore
from sonder_runtime.domain.common.errors import DeadlineExceeded

QUERY = [1.0, 0.0]
TASK = "release the lock safely"


class FakeReranker:
    def __init__(self, order=None, error=None, partial=None):
        self.order = order
        self.error = error
        self.partial = partial
        self.calls = []

    def rerank(self, query, documents, context=None, *, model=None, top_n=None):
        self.calls.append(
            {"query": query, "documents": list(documents), "context": context, "top_n": top_n}
        )
        if self.error is not None:
            raise self.error
        picked = self.order if self.partial is None else self.order[: self.partial]
        # Highest score first for the first entry of `order` (document texts).
        return tuple(
            RerankScore(
                index=documents.index(text),
                relevance_score=float(len(picked) - rank),
                model="fake-rerank",
            )
            for rank, text in enumerate(picked)
        )


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("SONDER_MMR_LAMBDA", "1")
    monkeypatch.delenv("SONDER_NEURAL_RERANK", raising=False)
    c = ms.connect(":memory:")
    # Cosine to QUERY: alpha 1.0 > beta ~0.9 > gamma ~0.8, so MMR order is a, b, g.
    ms.add_lesson(c, "a", "alpha lesson text", e.to_blob([1.0, 0.0]), "i")
    ms.add_lesson(c, "b", "beta lesson text", e.to_blob([0.9, 0.4359]), "i")
    ms.add_lesson(c, "g", "gamma lesson text", e.to_blob([0.8, 0.6]), "i")
    return c


def _ids(conn, **kwargs):
    rows = r.retrieve_with_ids(
        conn, TASK, k=3, embed_fn=lambda _t: QUERY, min_sim=0.5, **kwargs
    )
    return [row["id"] for row in rows]


def test_flag_off_never_calls_gateway(conn):
    fake = FakeReranker(order=["gamma lesson text"])
    assert _ids(conn, reranker=fake) == ["a", "b", "g"]
    assert fake.calls == []


def test_flag_on_order_follows_rerank_scores(conn, monkeypatch):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    fake = FakeReranker(
        order=["gamma lesson text", "beta lesson text", "alpha lesson text"]
    )
    assert _ids(conn, reranker=fake) == ["g", "b", "a"]
    assert len(fake.calls) == 1
    assert fake.calls[0]["query"] == TASK
    assert sorted(fake.calls[0]["documents"]) == [
        "alpha lesson text", "beta lesson text", "gamma lesson text",
    ]
    assert fake.calls[0]["context"] is not None
    assert fake.calls[0]["context"].deadline_monotonic is not None


def test_flag_on_partial_rerank_never_loses_candidates(conn, monkeypatch):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    fake = FakeReranker(
        order=["gamma lesson text", "beta lesson text", "alpha lesson text"],
        partial=1,
    )
    assert _ids(conn, reranker=fake) == ["g", "a", "b"]


@pytest.mark.parametrize(
    "error", [DeadlineExceeded("slow"), RuntimeError("boom"), TimeoutError("t")]
)
def test_rerank_error_falls_back_to_mmr(conn, monkeypatch, error):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    fake = FakeReranker(error=error)
    assert _ids(conn, reranker=fake) == ["a", "b", "g"]
    assert len(fake.calls) == 1


def test_flag_on_without_reranker_and_unavailable_gateway_uses_mmr(conn, monkeypatch):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    monkeypatch.setattr(r, "_default_neural_reranker", lambda: None)
    assert _ids(conn) == ["a", "b", "g"]


def test_rerank_timeout_env_is_bounded(monkeypatch):
    monkeypatch.setenv("SONDER_NEURAL_RERANK_TIMEOUT", "9999")
    assert r._neural_rerank_timeout() == r.NEURAL_RERANK_MAX_TIMEOUT
    monkeypatch.setenv("SONDER_NEURAL_RERANK_TIMEOUT", "junk")
    assert r._neural_rerank_timeout() == r.NEURAL_RERANK_DEFAULT_TIMEOUT
    monkeypatch.setenv("SONDER_NEURAL_RERANK_TIMEOUT", "-1")
    assert r._neural_rerank_timeout() == r.NEURAL_RERANK_DEFAULT_TIMEOUT


class BadIndexReranker:
    def __init__(self, indexes):
        self.indexes = indexes
        self.calls = 0

    def rerank(self, query, documents, context=None, *, model=None, top_n=None):
        self.calls += 1
        return tuple(
            RerankScore(index=i, relevance_score=float(10 - n), model="fake-rerank")
            for n, i in enumerate(self.indexes)
        )


@pytest.mark.parametrize("indexes", [[7, 0], [1, 1]])
def test_malformed_rerank_output_falls_back_to_mmr(conn, monkeypatch, indexes):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    fake = BadIndexReranker(indexes)
    assert _ids(conn, reranker=fake) == ["a", "b", "g"]
    assert fake.calls == 1


def test_pool_larger_than_gateway_cap_reranks_head_and_tops_up(conn, monkeypatch):
    import sonder_runtime.adapters.inference.sonder_inference_gateway as gw

    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    monkeypatch.setattr(gw, "MAX_RERANK_DOCUMENTS", 2)
    fake = FakeReranker(order=["beta lesson text", "alpha lesson text"])
    # Only the two most similar candidates (alpha, beta) are sent; gamma is
    # not lost: it is topped up from the MMR order.
    assert _ids(conn, reranker=fake) == ["b", "a", "g"]
    assert sorted(fake.calls[0]["documents"]) == ["alpha lesson text", "beta lesson text"]


def test_fallback_logs_without_memory_text(conn, monkeypatch, caplog):
    monkeypatch.setenv("SONDER_NEURAL_RERANK", "1")
    with caplog.at_level("INFO", logger="retriever"):
        _ids(conn, reranker=FakeReranker(error=RuntimeError("boom")))
    msgs = [m.getMessage() for m in caplog.records]
    assert any("neural rerank failed" in m for m in msgs)
    assert not any("lesson text" in m for m in msgs)
