"""Guarded, bounded filesystem adapter for ``RepositoryIntelligenceFacade``.

Reuses ``sonder_runtime.adapters.symbol_index`` for guarded discovery, symlink/
TOCTOU refusal, sensitive-file checks, and AST/regex symbol extraction so there
is a single symbol-indexing implementation in the codebase.  No repository code
is executed, no subprocess is started, and no network access occurs.
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from ..application.repository_intelligence import (
    FileEvidence,
    RankedRepositoryMap,
    RepositoryIntelligenceFacade,
    SymbolRecord,
)
from .filesystem import file_ops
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
    _open_guarded_binary,
    extract_python_symbols,
    extract_regex_symbols,
    index_repository,
    normalize_language,
)

DEFAULT_TOKEN_BUDGET = 2_000
HARD_MAX_TOKEN_BUDGET = 100_000
_MAX_CACHED_FACADES = 16
_FACADE_CACHE_LOCK = threading.Lock()
_FACADE_CACHE: OrderedDict[
    tuple[str, str, str, int, int, int, int],
    tuple[RepositoryIntelligenceFacade, threading.Lock, dict[str, Any]],
] = OrderedDict()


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


def update_repository_file_index(
    facade: RepositoryIntelligenceFacade,
    evidence: FileEvidence,
    records: Iterable[SymbolRecord] = (),
    *,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    """Incrementally replace or delete one file's symbols without full rediscovery (Rank #3)."""
    previous_generation = facade.generation
    next_generation = facade.replace_file(
        evidence,
        records,
        expected_generation=expected_generation,
    )
    return {
        "ok": True,
        "path": evidence.path,
        "sha256": evidence.sha256,
        "previous_generation": previous_generation,
        "generation": next_generation,
        "applied": next_generation > previous_generation,
    }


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


def _authorize_repo_root(
    raw_root: str,
    root_guard: Callable[[str], str] | None,
) -> str:
    """Authorize ``raw_root`` and reject symlinked roots purely lexically (no lstat on raw input)."""
    if not isinstance(raw_root, str) or not raw_root.strip() or "\x00" in raw_root:
        raise ValueError("path must be a non-empty string")
    cleaned = file_ops.reject_network_path(raw_root.strip())
    if cleaned.startswith("\\\\"):
        raise PermissionError("repository root uses a network or device path")
    allowed_exact: tuple[str, ...]
    allowed_pfxs: tuple[str, ...]
    if root_guard is not None:
        auth_str = str(root_guard(cleaned))
        auth_str = file_ops.reject_network_path(auth_str)
        root_real = os.path.normcase(os.path.realpath(auth_str))
        allowed_exact = (root_real,)
        allowed_pfxs = (root_real.rstrip(os.sep) + os.sep,)
    else:
        auth_path = file_ops.resolve_repository_read_path(
            cleaned,
            allow_workspace_root=True,
            reject_sensitive=True,
        )
        root_real = os.path.normcase(os.path.realpath(str(auth_path)))
        base_roots = [file_ops.workspace_root(), *file_ops.allowed_roots()]
        norm_bases = [os.path.normcase(os.path.realpath(str(base))) for base in base_roots]
        allowed_exact = tuple(norm_bases)
        allowed_pfxs = tuple(base.rstrip(os.sep) + os.sep for base in norm_bases)
    matched_exact = next((b for b in allowed_exact if root_real == b), None)
    if matched_exact is not None:
        root_real = matched_exact
    elif not root_real.startswith(allowed_pfxs):
        raise PermissionError("repository root outside allowed workspace")

    expanded = os.path.expanduser(cleaned)
    if os.path.isabs(expanded):
        lex_abs = expanded
    else:
        lex_abs = os.path.join(str(file_ops.workspace_root()), expanded)
    lexical = os.path.normcase(os.path.normpath(os.path.abspath(lex_abs)))
    if lexical != root_real:
        raise PermissionError("symbol index root traverses a symlink or junction")
    return root_real


def _apply_incremental_file_change(
    facade: RepositoryIntelligenceFacade,
    root_path: str,
    changed_file: str,
    *,
    language: str,
    max_file_bytes: int,
    max_symbols: int,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
    authorized_root_real: str | None = None,
) -> dict[str, Any]:
    if not isinstance(changed_file, str) or not changed_file.strip() or "\x00" in changed_file:
        raise ValueError("changed_file must be a non-empty relative path")
    rel_norm = changed_file.strip().replace("\\", "/")
    if rel_norm.startswith("/") or ":" in rel_norm:
        raise ValueError("changed_file must be relative to the repository root")
    parts = rel_norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("changed_file must not contain empty or traversal segments")
    root_real = (
        authorized_root_real
        if authorized_root_real is not None
        else _authorize_repo_root(root_path, root_guard)
    )
    root_pfx = root_real.rstrip(os.sep) + os.sep
    expected_p = os.path.normcase(os.path.join(root_real, *parts))
    real_p = os.path.normcase(os.path.realpath(expected_p))
    if not real_p.startswith(root_pfx) or real_p != expected_p:
        raise PermissionError("changed_file escapes repository root or traverses a link")

    if not os.path.lexists(real_p):
        evidence = FileEvidence(rel_norm, "0" * 64)
        return update_repository_file_index(facade, evidence, ())

    lang = normalize_language(language) if language else EXTENSION_LANGUAGES.get(Path(rel_norm).suffix.lower(), "")
    with _open_guarded_binary(Path(real_p), "", file_guard=file_guard) as handle:
        raw = handle.read(max_file_bytes + 1)
    if len(raw) > max_file_bytes:
        raise ValueError("changed_file exceeds max_file_bytes")
    digest = hashlib.sha256(raw).hexdigest()
    evidence = FileEvidence(rel_norm, digest)
    text = raw.decode("utf-8", errors="replace")
    if lang == "python":
        extracted, _overflow = extract_python_symbols(text, max_symbols, include_relations=True)
    elif lang:
        extracted, _overflow = extract_regex_symbols(text, lang, max_symbols, include_signature=True)
    else:
        extracted = []
    records = [
        SymbolRecord(
            symbol_id=f"{rel_norm}:{row['line']}:{row['kind']}:{row['name']}",
            name=row["name"],
            kind=row["kind"],
            language=lang or "unknown",
            evidence=evidence,
            line=row["line"],
            signature=str(row.get("signature") or ""),
            imports=tuple(row.get("imports") or ()),
            inheritance=tuple(row.get("inheritance") or ()),
            calls=tuple(row.get("calls") or ()),
        )
        for row in extracted
    ]
    return update_repository_file_index(facade, evidence, records)


def ranked_repository_map(
    path: str = ".",
    *,
    query: str = "",
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    glob: str = "*",
    language: str = "",
    changed_file: str | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_symbols: int = DEFAULT_MAX_SYMBOLS,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a bounded facade for ``path`` and return its ranked repository map.

    When ``changed_file`` is provided and a cached facade exists for the same
    ``(root, glob, language)``, updates only that file via ``replace_file``
    without full tree rediscovery.
    """
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    budget = _positive_int(
        token_budget, "token_budget",
        default=DEFAULT_TOKEN_BUDGET, maximum=HARD_MAX_TOKEN_BUDGET,
    )
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    root_real = _authorize_repo_root(path, root_guard)
    eff_max_files = _positive_int(
        max_files, "max_files",
        default=DEFAULT_MAX_FILES, maximum=HARD_MAX_FILES,
    )
    eff_max_total_bytes = _positive_int(
        max_total_bytes, "max_total_bytes",
        default=DEFAULT_MAX_TOTAL_BYTES, maximum=HARD_MAX_TOTAL_BYTES,
    )
    eff_max_file_bytes = _positive_int(
        max_file_bytes, "max_file_bytes",
        default=DEFAULT_MAX_FILE_BYTES, maximum=HARD_MAX_FILE_BYTES,
    )
    eff_max_symbols = _positive_int(
        max_symbols, "max_symbols",
        default=DEFAULT_MAX_SYMBOLS, maximum=HARD_MAX_SYMBOLS,
    )
    cache_key = (
        root_real,
        glob,
        language,
        eff_max_files,
        eff_max_total_bytes,
        eff_max_file_bytes,
        eff_max_symbols,
    )
    cached: tuple[RepositoryIntelligenceFacade, threading.Lock, dict[str, Any]] | None = None
    if changed_file is not None:
        with _FACADE_CACHE_LOCK:
            cached = _FACADE_CACHE.get(cache_key)
            if cached is not None:
                _FACADE_CACHE.move_to_end(cache_key)
    if cached is not None and changed_file is not None:
        facade, entry_lock, stats = cached
        with entry_lock:
            _apply_incremental_file_change(
                facade,
                root_real,
                changed_file,
                language=language,
                max_file_bytes=eff_max_file_bytes,
                max_symbols=eff_max_symbols,
                root_guard=root_guard,
                file_guard=file_guard,
                authorized_root_real=root_real,
            )
            ranked = facade.ranked_map(query, token_budget=budget)
            return format_ranked_map_payload(facade, ranked, stats)

    facade_root_guard = (lambda _p: root_real) if root_guard is not None else None
    facade, stats = build_repository_facade(
        root_real,
        glob=glob,
        language=language,
        max_files=eff_max_files,
        max_total_bytes=eff_max_total_bytes,
        max_file_bytes=eff_max_file_bytes,
        max_symbols=eff_max_symbols,
        root_guard=facade_root_guard,
        file_guard=file_guard,
    )
    entry_lock = threading.Lock()
    with _FACADE_CACHE_LOCK:
        _FACADE_CACHE[cache_key] = (facade, entry_lock, stats)
        _FACADE_CACHE.move_to_end(cache_key)
        while len(_FACADE_CACHE) > _MAX_CACHED_FACADES:
            _FACADE_CACHE.popitem(last=False)
    with entry_lock:
        ranked = facade.ranked_map(query, token_budget=budget)
        return format_ranked_map_payload(facade, ranked, stats)


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_SYMBOLS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_TOKEN_BUDGET",
    "build_repository_facade",
    "format_ranked_map_payload",
    "ranked_repository_map",
    "update_repository_file_index",
]
