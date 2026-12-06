"""Guarded, bounded filesystem adapter for ``RepositoryIntelligenceFacade``.

Reuses ``sonder_runtime.adapters.symbol_index`` for guarded discovery, symlink/
TOCTOU refusal, sensitive-file checks, and AST/regex symbol extraction so there
is a single symbol-indexing implementation in the codebase.  No repository code
is executed, no subprocess is started, and no network access occurs.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..application.repository_intelligence import (
    FileEvidence,
    RankedRepositoryMap,
    RepositoryIntelligenceFacade,
    SymbolRecord,
)
from .symbol_index import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_SYMBOLS,
    DEFAULT_MAX_TOTAL_BYTES,
    EXTENSION_LANGUAGES,
    HARD_MAX_FILE_BYTES,
    HARD_MAX_FILES,
    HARD_MAX_SYMBOLS,
    HARD_MAX_TOTAL_BYTES,
    index_repository,
)

DEFAULT_TOKEN_BUDGET = 2_000
HARD_MAX_TOKEN_BUDGET = 100_000


def _positive_int(value: Any, name: str, *, default: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return min(value, maximum)


def build_repository_facade(
    path: str = ".",
    *,
    glob: str = "*",
    language: str = "",
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_symbols: int = DEFAULT_MAX_SYMBOLS,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> tuple[RepositoryIntelligenceFacade, dict[str, Any]]:
    """Index a guarded repository tree into a bounded ``RepositoryIntelligenceFacade``."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    data = index_repository(
        path.strip(),
        glob=glob,
        language=language,
        max_files=_positive_int(
            max_files, "max_files", default=DEFAULT_MAX_FILES, maximum=HARD_MAX_FILES,
        ),
        max_total_bytes=_positive_int(
            max_total_bytes, "max_total_bytes",
            default=DEFAULT_MAX_TOTAL_BYTES, maximum=HARD_MAX_TOTAL_BYTES,
        ),
        max_file_bytes=_positive_int(
            max_file_bytes, "max_file_bytes",
            default=DEFAULT_MAX_FILE_BYTES, maximum=HARD_MAX_FILE_BYTES,
        ),
        max_symbols=_positive_int(
            max_symbols, "max_symbols",
            default=DEFAULT_MAX_SYMBOLS, maximum=HARD_MAX_SYMBOLS,
        ),
        include_digests=True,
        include_relations=True,
        root_guard=root_guard,
        file_guard=file_guard,
    )
    records = [
        SymbolRecord(
            symbol_id=f"{row['path']}:{row['line']}:{row['kind']}:{row['name']}",
            name=row["name"],
            kind=row["kind"],
            language=row["language"],
            evidence=FileEvidence(row["path"], row["sha256"]),
            line=row["line"],
            signature=str(row.get("signature") or ""),
            imports=tuple(row.get("imports") or ()),
            inheritance=tuple(row.get("inheritance") or ()),
            calls=tuple(row.get("calls") or ()),
        )
        for row in data["symbols"]
    ]
    stats: dict[str, Any] = {
        "files_scanned": data["files"],
        "bytes_scanned": data["bytes"],
        "symbols_indexed": len(records),
        "truncated": data["truncated"],
        "truncation_reasons": list(data["truncation_reasons"]),
        "errors": list(data["errors"]),
    }
    return RepositoryIntelligenceFacade(records), stats


def format_ranked_map_payload(
    facade: RepositoryIntelligenceFacade,
    ranked: RankedRepositoryMap,
    stats: Mapping[str, Any],
) -> dict[str, Any]:
    """Format a ``RankedRepositoryMap`` into the stable JSON payload."""
    return {
        "ok": True,
        "object": "repository_map",
        "generation": facade.generation,
        "query": ranked.query,
        "token_budget": ranked.token_budget,
        "total_tokens": ranked.total_tokens,
        "files_scanned": int(stats.get("files_scanned", 0)),
        "bytes_scanned": int(stats.get("bytes_scanned", 0)),
        "symbols_indexed": int(stats.get("symbols_indexed", 0)),
        "truncated": bool(stats.get("truncated", False)),
        "truncation_reasons": list(stats.get("truncation_reasons", ())),
        "errors": list(stats.get("errors", ())),
        "entries": [
            {
                "symbol_id": entry.record.symbol_id,
                "name": entry.record.name,
                "kind": entry.record.kind,
                "language": entry.record.language,
                "path": entry.record.file_path,
                "line": entry.record.line,
                "signature": entry.record.signature,
                "score": entry.score,
                "relation_hits": list(entry.relation_hits),
                "sha256": entry.record.evidence.sha256,
                "git_revision": entry.record.evidence.git_revision,
            }
            for entry in ranked.entries
        ],
    }


def ranked_repository_map(
    path: str = ".",
    *,
    query: str = "",
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    glob: str = "*",
    language: str = "",
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_symbols: int = DEFAULT_MAX_SYMBOLS,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a bounded facade for ``path`` and return its ranked repository map."""
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    budget = _positive_int(
        token_budget, "token_budget",
        default=DEFAULT_TOKEN_BUDGET, maximum=HARD_MAX_TOKEN_BUDGET,
    )
    facade, stats = build_repository_facade(
        path,
        glob=glob,
        language=language,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
        max_file_bytes=max_file_bytes,
        max_symbols=max_symbols,
        root_guard=root_guard,
        file_guard=file_guard,
    )
    ranked = facade.ranked_map(query, token_budget=budget)
    return format_ranked_map_payload(facade, ranked, stats)


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_SYMBOLS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_TOKEN_BUDGET",
    "EXTENSION_LANGUAGES",
    "build_repository_facade",
    "format_ranked_map_payload",
    "ranked_repository_map",
]
