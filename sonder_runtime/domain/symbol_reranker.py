"""Pure-CPU hybrid code-symbol reranker (R0..R3, 0 mmap, 0.0 MiB GPU VRAM).

Combines structural BM25F (camelCase/snake_case/acronym splitting) with a
256-dimensional signed hash projection quantized into 8 GGML-shaped Q8_0
blocks (34 bytes per block, 272 bytes per row), fused via Reciprocal Rank
Fusion (``R3``, ``k=60``).
"""
from __future__ import annotations

import math
import re
import struct
import zlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

DIM = 256
Q8_BLOCKS = DIM // 32
Q8_BLOCK_BYTES = 34
Q8_STRIDE = Q8_BLOCKS * Q8_BLOCK_BYTES
MAX_SHORTLIST = 256
MAX_QUERY_CHARS = 512
MAX_QUERY_TOKENS = 64
ARMS = (
    "R0_lexical_substring",
    "R1_bm25f_ident_split",
    "R2_hashed_subword_q8_256d",
    "R3_hybrid_rrf_bm25f_plus_q8",
)
IDENTIFIER = re.compile(r"[^\W_]+", re.UNICODE)
CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
STOP = frozenset(
    (
        "a an and are as at be by did do does for from had has have how i in is it "
        "of on or our should that the their them this to was were what when where "
        "which who will with would you"
    ).split()
)
FIELD_WEIGHTS: tuple[float, float, float, float] = (3.0, 1.2, 0.8, 1.4)
FIELD_B: tuple[float, float, float, float] = (0.25, 0.55, 0.40, 0.65)
RRF_K = 60


@dataclass(frozen=True, slots=True)
class QuantizedVector:
    """Eight 34-byte Q8_0 blocks plus precomputed inverse L2 norm."""

    blocks: bytes
    inv_norm: float


def tokens(text: str, *, max_tokens: int | None = None) -> list[str]:
    """Split text into case-folded structural identifier subwords and whole words."""
    terms: list[str] = []
    for word in IDENTIFIER.findall(text):
        pieces = [part.casefold() for part in CASE_BOUNDARY.split(word)]
        for piece in pieces:
            if piece not in STOP:
                terms.append(piece)
                if max_tokens is not None and len(terms) >= max_tokens:
                    return terms
        if len(pieces) > 1:
            terms.append(word.casefold())
            if max_tokens is not None and len(terms) >= max_tokens:
                return terms
    return terms


def _bounded_query_tokens(query: str) -> list[str]:
    capped = query.strip()[:MAX_QUERY_CHARS]
    if not capped:
        return []
    return list(dict.fromkeys(tokens(capped, max_tokens=MAX_QUERY_TOKENS)))


def encode(weighted_fields: Sequence[tuple[Sequence[str], float]]) -> list[float]:
    """Signed feature hashing of whole subwords plus boundary character trigrams."""
    accum = [0.0] * DIM
    for terms, field_weight in weighted_fields:
        if not terms:
            continue
        field_scale = field_weight / math.sqrt(len(terms))
        for term, count in Counter(terms).items():
            term_scale = field_scale * (1.0 + math.log(count))
            bounded = "^" + term + "$"
            trigram_scale = 0.8 * term_scale / math.sqrt(max(1, len(bounded) - 2))
            feature = zlib.crc32(("w:" + term).encode("utf-8"))
            accum[feature & 255] += term_scale if (feature & 256) else -term_scale
            for offset in range(len(bounded) - 2):
                feature = zlib.crc32(("g:" + bounded[offset : offset + 3]).encode("utf-8"))
                accum[feature & 255] += trigram_scale if (feature & 256) else -trigram_scale
    return accum


def quantize(vector: Sequence[float]) -> QuantizedVector:
    """Quantize a 256-dim vector into 8 GGML-shaped Q8_0 blocks."""
    blocks = bytearray()
    norm_sq = 0.0
    for offset in range(0, DIM, 32):
        lanes = vector[offset : offset + 32]
        max_abs = max((abs(v) for v in lanes), default=0.0)
        scale = max_abs / 127.0
        if scale > 0.0:
            quantized = [max(-127, min(127, round(value / scale))) for value in lanes]
        else:
            quantized = [0] * 32
        header = struct.pack("<e", scale)
        stored_scale = float(struct.unpack("<e", header)[0])
        blocks += header + struct.pack("<32b", *quantized)
        norm_sq += stored_scale * stored_scale * sum(value * value for value in quantized)
    inv_norm = 1.0 / math.sqrt(norm_sq) if norm_sq > 0.0 else 0.0
    return QuantizedVector(bytes(blocks), inv_norm)


def q8_0_cosine(query: QuantizedVector, candidate: QuantizedVector) -> float:
    """Pure-CPU cosine similarity between two 8-block Q8_0 rows."""
    if query.inv_norm == 0.0 or candidate.inv_norm == 0.0:
        return 0.0
    qb = query.blocks
    cb = candidate.blocks
    dot = 0.0
    for block_idx in range(Q8_BLOCKS):
        base = block_idx * Q8_BLOCK_BYTES
        q_scale = float(struct.unpack_from("<e", qb, base)[0])
        c_scale = float(struct.unpack_from("<e", cb, base)[0])
        if q_scale == 0.0 or c_scale == 0.0:
            continue
        q_vals = struct.unpack_from("<32b", qb, base + 2)
        c_vals = struct.unpack_from("<32b", cb, base + 2)
        block_dot = sum(a * b for a, b in zip(q_vals, c_vals, strict=True))
        dot += q_scale * c_scale * block_dot
    return dot * query.inv_norm * candidate.inv_norm


def _row_text(row: Mapping[str, object], key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""


class SymbolReranker:
    """Corpus-scoped pure-CPU symbol reranker supporting arms R0..R3."""

    def __init__(
        self,
        symbols: Sequence[Mapping[str, object]],
        *,
        query: str | None = None,
        max_candidates: int = MAX_SHORTLIST,
    ) -> None:
        self.ids: list[str] = [str(row.get("id", "")) for row in symbols]
        raw_fields = [
            (
                _row_text(row, "name"),
                _row_text(row, "signature"),
                _row_text(row, "path"),
                _row_text(row, "context"),
            )
            for row in symbols
        ]
        self.raw: list[tuple[str, str, str, str]] = [
            (name.casefold(), sig.casefold(), path.casefold(), ctx.casefold())
            for name, sig, path, ctx in raw_fields
        ]
        documents = [
            (tokens(name), tokens(sig), tokens(path), tokens(ctx))
            for name, sig, path, ctx in raw_fields
        ]
        count_docs = max(1, len(documents))
        average_len = [
            max(1.0, sum(len(doc[field]) for doc in documents) / count_docs)
            for field in range(4)
        ]
        self.pool_terms: list[frozenset[str]] = [
            frozenset(term for field in doc for term in field) for doc in documents
        ]
        # Bound vector/BM25F preprocessing to <= pool (256) candidates while preserving
        # corpus-wide document-frequency and average-length statistics.
        bound = max(1, min(int(max_candidates), MAX_SHORTLIST))
        if len(documents) <= bound:
            encode_indices: set[int] = set(range(len(documents)))
        elif query is not None and query.strip():
            encode_indices = set(self.pool(query, bound))
        else:
            encode_indices = set(range(bound))
        df: Counter[str] = Counter()
        for terms_set in self.pool_terms:
            df.update(terms_set)
        idf = {
            term: math.log1p((len(documents) - doc_freq + 0.5) / (doc_freq + 0.5))
            for term, doc_freq in df.items()
        }
        empty_vec = QuantizedVector(b"\x00" * Q8_STRIDE, 0.0)
        self.bm: list[dict[str, float]] = [{} for _ in documents]
        self.vectors: list[QuantizedVector] = [empty_vec for _ in documents]
        for idx in sorted(encode_indices):
            fields = documents[idx]
            normalized: dict[str, float] = {}
            for field_terms, weight, b, average in zip(
                fields, FIELD_WEIGHTS, FIELD_B, average_len, strict=True
            ):
                scalar = weight / (1.0 - b + b * len(field_terms) / average)
                for term, term_count in Counter(field_terms).items():
                    normalized[term] = normalized.get(term, 0.0) + scalar * term_count
            self.bm[idx] = {
                term: idf[term] * 2.2 * tf / (1.2 + tf) for term, tf in normalized.items()
            }
            self.vectors[idx] = quantize(encode(list(zip(fields, FIELD_WEIGHTS, strict=True))))

    def pool(self, query: str, size: int = MAX_SHORTLIST) -> list[int]:
        """Shortlist up to ``size`` candidates by unique structural term overlap."""
        bound = max(1, min(int(size), MAX_SHORTLIST))
        unique = set(_bounded_query_tokens(query))
        return sorted(
            range(len(self.ids)),
            key=lambda i: (-len(unique & self.pool_terms[i]), self.ids[i]),
        )[:bound]

    def _ranked_indices(
        self, candidate_indices: Sequence[int], scores: Sequence[float]
    ) -> list[tuple[float, str, int]]:
        return sorted(
            ((-score, self.ids[idx], idx) for idx, score in zip(candidate_indices, scores, strict=True) if score > 0.0),
            key=lambda item: (item[0], item[1], item[2]),
        )

    def rank_indices(
        self,
        query: str,
        *,
        arm: int = 3,
        candidate_indices: Sequence[int] | None = None,
        top_k: int = 10,
    ) -> list[int]:
        """Return ranked row indices (length ``<= top_k``) for ``query``."""
        cleaned = query.strip()[:MAX_QUERY_CHARS]
        if not cleaned or not self.ids:
            return []
        limit = max(1, min(int(top_k), MAX_SHORTLIST))
        if candidate_indices is None:
            ids = self.pool(cleaned, MAX_SHORTLIST)
        else:
            ids = list(candidate_indices)[:MAX_SHORTLIST]
        if not ids:
            return []

        if arm == 0:
            lexical = cleaned.casefold()
            scores = [
                sum(w for w, field in zip(FIELD_WEIGHTS, self.raw[i], strict=True) if lexical in field)
                for i in ids
            ]
            return [idx for _, _, idx in self._ranked_indices(ids, scores)[:limit]]

        query_terms = _bounded_query_tokens(cleaned)
        lexical_scores = (
            [sum(self.bm[i].get(term, 0.0) for term in query_terms) for i in ids]
            if arm in (1, 3)
            else None
        )
        dense_scores = None
        if arm in (2, 3):
            qvec = quantize(encode([(query_terms, 1.0)]))
            dense_scores = [q8_0_cosine(qvec, self.vectors[i]) for i in ids]

        if arm == 1 and lexical_scores is not None:
            return [idx for _, _, idx in self._ranked_indices(ids, lexical_scores)[:limit]]
        if arm == 2 and dense_scores is not None:
            return [idx for _, _, idx in self._ranked_indices(ids, dense_scores)[:limit]]

        fused: dict[int, float] = {}
        for score_vec in (lexical_scores, dense_scores):
            if score_vec is None:
                continue
            for rank_pos, (_, _, idx) in enumerate(self._ranked_indices(ids, score_vec), 1):
                fused[idx] = fused.get(idx, 0.0) + 1.0 / (RRF_K + rank_pos)
        return sorted(fused, key=lambda idx: (-fused[idx], self.ids[idx], idx))[:limit]


def rerank_symbol_rows(
    symbols: Sequence[Mapping[str, object]],
    query: str,
    *,
    top_k: int = 32,
    arm: int = 3,
    shortlist_size: int = MAX_SHORTLIST,
) -> list[int]:
    """Convenience helper returning ranked row indices for authorized symbol rows."""
    if not query.strip() or not symbols:
        return []
    reranker = SymbolReranker(symbols)
    pool = reranker.pool(query, min(MAX_SHORTLIST, shortlist_size))
    return reranker.rank_indices(query, arm=arm, candidate_indices=pool, top_k=top_k)


__all__ = [
    "ARMS",
    "DIM",
    "FIELD_B",
    "FIELD_WEIGHTS",
    "MAX_SHORTLIST",
    "Q8_BLOCK_BYTES",
    "Q8_BLOCKS",
    "Q8_STRIDE",
    "RRF_K",
    "QuantizedVector",
    "SymbolReranker",
    "encode",
    "q8_0_cosine",
    "quantize",
    "rerank_symbol_rows",
    "tokens",
]
