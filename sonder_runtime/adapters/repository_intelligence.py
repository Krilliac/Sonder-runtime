"""Guarded, bounded filesystem adapter for ``RepositoryIntelligenceFacade``.

Discovery, symlink refusal, sensitive-file guards, and bounded file reads live
here in the adapter layer so ``application.repository_intelligence`` stays pure
and in-memory.  No repository code is executed, no subprocess is started, and
no network access occurs.
"""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ..application.repository_intelligence import (
    FileEvidence,
    RankedRepositoryMap,
    RepositoryIntelligenceFacade,
    SymbolRecord,
    digest_bytes,
)
from .filesystem import file_ops

DEFAULT_MAX_FILES = 200
HARD_MAX_FILES = 1_000
DEFAULT_MAX_TOTAL_BYTES = 2_000_000
HARD_MAX_TOTAL_BYTES = 10_000_000
DEFAULT_MAX_FILE_BYTES = 256_000
HARD_MAX_FILE_BYTES = 1_000_000
DEFAULT_MAX_SYMBOLS = 2_000
HARD_MAX_SYMBOLS = 10_000
DEFAULT_TOKEN_BUDGET = 2_000
HARD_MAX_TOKEN_BUDGET = 100_000
HARD_MAX_DISCOVERY_ENTRIES = 20_000
HARD_MAX_ERRORS = 100

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "target",
    ".tox", ".eggs", ".idea", ".vscode",
})

EXTENSION_LANGUAGES: Mapping[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp",
    ".cs": "csharp",
    ".rs": "rust",
    ".go": "go",
    ".dart": "dart",
}

_SUPPORTED_LANGUAGES = frozenset(EXTENSION_LANGUAGES.values())
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

_REGEX_PATTERNS: Mapping[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "javascript": (
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
    ),
    "typescript": (
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
        ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
        ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
    ),
    "c": (
        ("struct", re.compile(r"^\s*(?:typedef\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("enum", re.compile(r"^\s*(?:typedef\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("function", re.compile(r"^\s*(?:static\s+|inline\s+|extern\s+)*[A-Za-z_][A-Za-z0-9_*\s]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{")),
    ),
    "cpp": (
        ("class", re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("enum", re.compile(r"^\s*enum(?:\s+class)?\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("function", re.compile(r"^\s*(?:virtual\s+|static\s+|inline\s+|constexpr\s+)*[A-Za-z_][A-Za-z0-9_:<>~*\s&]+\s+([A-Za-z_][A-Za-z0-9_:~]*)\s*\([^;]*\)\s*(?:const\s*)?\{")),
    ),
    "csharp": (
        ("class", re.compile(r"^\s*(?:public|private|protected|internal|sealed|abstract|static|partial|\s)+(?:class|struct|record|interface)\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("enum", re.compile(r"^\s*(?:public|private|protected|internal|\s)+enum\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ),
    "rust": (
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("trait", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("function", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ),
    "go": (
        ("type", re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface)\b")),
        ("function", re.compile(r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")),
    ),
    "dart": (
        ("class", re.compile(r"^\s*(?:abstract\s+|base\s+|final\s+|sealed\s+)*class\s+([A-Za-z_][A-Za-z0-9_]*)")),
        ("enum", re.compile(r"^\s*enum\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ),
}


def _bounded_int(value: Any, name: str, *, default: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return min(value, maximum)


def _normalize_language(language: str) -> str:
    cleaned = str(language or "").strip().casefold()
    if cleaned in ("", "auto"):
        return ""
    if cleaned not in _SUPPORTED_LANGUAGES:
        allowed = ", ".join(sorted(_SUPPORTED_LANGUAGES))
        raise ValueError(f"unsupported language {language!r} (expected auto or one of: {allowed})")
    return cleaned


def _is_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_ATTR)


def _default_root_guard(path: str) -> str:
    resolved = file_ops.resolve_repository_read_path(
        path, allow_workspace_root=True, reject_sensitive=True,
    )
    return str(resolved)


def _default_file_guard(root: str) -> Callable[[str], str]:
    def guard(path: str) -> str:
        resolved = file_ops.resolve_repository_read_path(
            path, allow_workspace_root=False, reject_sensitive=True, extra_roots=root,
        )
        return str(resolved)

    return guard


def _read_bounded_file(path: Path, max_bytes: int) -> bytes:
    if _is_reparse(path):
        raise PermissionError("symlink or junction is not indexed")
    fd = os.open(path, _READ_FLAGS)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("target is not a regular file")
        if info.st_size > max_bytes:
            raise ValueError(f"file exceeds byte limit ({info.st_size} > {max_bytes})")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise ValueError(f"file grew beyond byte limit ({max_bytes})")
    return data


def _iter_source_files(root: Path, pattern: str) -> Iterator[tuple[Path, str] | tuple[None, str, str]]:
    """Yield ``(path, relative_posix)`` deterministically without following symlinks."""
    if root.is_file():
        if fnmatch.fnmatch(root.name, pattern):
            yield root, root.name
        return
    visited = 0
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda item: item.name)
        except OSError as exc:
            rel = current.relative_to(root).as_posix() if current != root else "."
            yield None, rel, str(exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            visited += 1
            if visited > HARD_MAX_DISCOVERY_ENTRIES:
                yield None, "", "__DISCOVERY_LIMIT__"
                return
            candidate = Path(entry.path)
            rel = candidate.relative_to(root).as_posix()
            if _is_reparse(candidate):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in _SKIP_DIRS:
                        continue
                    subdirs.append(candidate)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError as exc:
                yield None, rel, str(exc)
                continue
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(entry.name, pattern):
                yield candidate, rel
        stack.extend(reversed(subdirs))


def _node_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _collect_calls(node: ast.AST) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            callee = _node_name(child.func)
            if callee and callee not in seen:
                seen.add(callee)
                names.append(callee)
    return tuple(names)


def _python_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = [arg.arg for arg in node.args.posonlyargs] + [arg.arg for arg in node.args.args]
    if node.args.vararg is not None:
        args.append(f"*{node.args.vararg.arg}")
    args.extend(arg.arg for arg in node.args.kwonlyargs)
    if node.args.kwarg is not None:
        args.append(f"**{node.args.kwarg.arg}")
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({', '.join(args)})"


def _extract_python_records(
    text: str, evidence: FileEvidence, limit: int,
) -> tuple[list[SymbolRecord], bool]:
    tree = ast.parse(text)
    module_imports: list[str] = []
    seen_imports: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name and alias.name not in seen_imports:
                    seen_imports.add(alias.name)
                    module_imports.append(alias.name)
        elif isinstance(stmt, ast.ImportFrom):
            base = stmt.module or ""
            if base and base not in seen_imports:
                seen_imports.add(base)
                module_imports.append(base)
            for alias in stmt.names:
                if alias.name and alias.name != "*" and alias.name not in seen_imports:
                    seen_imports.add(alias.name)
                    module_imports.append(alias.name)
    imports_tuple = tuple(module_imports)

    records: list[SymbolRecord] = []

    def add_record(record: SymbolRecord) -> bool:
        if len(records) >= limit:
            return False
        records.append(record)
        return True

    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            bases = tuple(name for name in (_node_name(base) for base in stmt.bases) if name)
            sig = f"class {stmt.name}({', '.join(bases)})" if bases else f"class {stmt.name}"
            if not add_record(SymbolRecord(
                symbol_id=f"{evidence.path}:{stmt.lineno}:class:{stmt.name}",
                name=stmt.name,
                kind="class",
                language="python",
                evidence=evidence,
                line=stmt.lineno,
                signature=sig,
                imports=imports_tuple,
                inheritance=bases,
            )):
                return records, True
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qualified = f"{stmt.name}.{member.name}"
                    if not add_record(SymbolRecord(
                        symbol_id=f"{evidence.path}:{member.lineno}:method:{qualified}",
                        name=qualified,
                        kind="method",
                        language="python",
                        evidence=evidence,
                        line=member.lineno,
                        signature=_python_signature(member),
                        imports=imports_tuple,
                        inheritance=bases,
                        calls=_collect_calls(member),
                    )):
                        return records, True
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not add_record(SymbolRecord(
                symbol_id=f"{evidence.path}:{stmt.lineno}:function:{stmt.name}",
                name=stmt.name,
                kind="function",
                language="python",
                evidence=evidence,
                line=stmt.lineno,
                signature=_python_signature(stmt),
                imports=imports_tuple,
                calls=_collect_calls(stmt),
            )):
                return records, True
    return records, False


def _extract_regex_records(
    text: str, language: str, evidence: FileEvidence, limit: int,
) -> tuple[list[SymbolRecord], bool]:
    patterns = _REGEX_PATTERNS.get(language, ())
    records: list[SymbolRecord] = []
    seen: set[tuple[int, str, str]] = set()
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        for kind, pattern in patterns:
            match = pattern.match(raw_line)
            if not match:
                continue
            name = match.group(1)
            key = (line_no, kind, name)
            if key in seen:
                continue
            if len(records) >= limit:
                return records, True
            seen.add(key)
            records.append(SymbolRecord(
                symbol_id=f"{evidence.path}:{line_no}:{kind}:{name}",
                name=name,
                kind=kind,
                language=language,
                evidence=evidence,
                line=line_no,
                signature=raw_line.strip()[:200],
            ))
    return records, False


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
    raw_path = file_ops._reject_network_path(path.strip())
    pattern = str(glob or "*").strip() or "*"
    selected_language = _normalize_language(language)
    limits = {
        "max_files": _bounded_int(max_files, "max_files", default=DEFAULT_MAX_FILES, maximum=HARD_MAX_FILES),
        "max_total_bytes": _bounded_int(
            max_total_bytes, "max_total_bytes",
            default=DEFAULT_MAX_TOTAL_BYTES, maximum=HARD_MAX_TOTAL_BYTES,
        ),
        "max_file_bytes": _bounded_int(
            max_file_bytes, "max_file_bytes",
            default=DEFAULT_MAX_FILE_BYTES, maximum=HARD_MAX_FILE_BYTES,
        ),
        "max_symbols": _bounded_int(
            max_symbols, "max_symbols", default=DEFAULT_MAX_SYMBOLS, maximum=HARD_MAX_SYMBOLS,
        ),
    }

    candidate_input = Path(raw_path).expanduser()
    if _is_reparse(candidate_input):
        raise PermissionError("symlink or junction root is not indexed")
    resolved_root = Path((root_guard or _default_root_guard)(raw_path))
    if not resolved_root.exists():
        raise FileNotFoundError("repository path not found")
    if not (resolved_root.is_dir() or resolved_root.is_file()):
        raise ValueError("repository path is not a file or directory")
    if _is_reparse(resolved_root):
        raise PermissionError("symlink or junction root is not indexed")

    guard_for_files = file_guard or _default_file_guard(str(resolved_root))
    scope_cm = file_ops.read_policy_snapshot() if file_guard is None else contextlib.nullcontext()

    stats: dict[str, Any] = {
        "files_scanned": 0,
        "bytes_scanned": 0,
        "symbols_indexed": 0,
        "truncated": False,
        "truncation_reasons": [],
        "errors": [],
    }
    records: list[SymbolRecord] = []

    def truncate(reason: str) -> None:
        stats["truncated"] = True
        if reason not in stats["truncation_reasons"]:
            stats["truncation_reasons"].append(reason)

    def add_error(relative: str, message: str) -> bool:
        if len(stats["errors"]) >= HARD_MAX_ERRORS:
            truncate("max_errors")
            return False
        stats["errors"].append({"path": relative, "error": message[:240]})
        return True

    with scope_cm:
        for item in _iter_source_files(resolved_root, pattern):
            if len(item) == 3:
                _, relative, error = item
                if error == "__DISCOVERY_LIMIT__":
                    truncate("max_discovery_entries")
                    break
                if not add_error(relative, error):
                    break
                continue
            candidate, relative = item
            detected = EXTENSION_LANGUAGES.get(candidate.suffix.casefold(), "")
            if not detected or (selected_language and detected != selected_language):
                continue
            if stats["files_scanned"] >= limits["max_files"]:
                truncate("max_files")
                break
            try:
                guarded = Path(guard_for_files(str(candidate)))
                remaining_bytes = limits["max_total_bytes"] - stats["bytes_scanned"]
                if remaining_bytes <= 0:
                    truncate("max_total_bytes")
                    break
                payload = _read_bounded_file(
                    guarded, min(limits["max_file_bytes"], remaining_bytes),
                )
            except (OSError, PermissionError, ValueError) as exc:
                if not add_error(relative, str(exc)):
                    break
                continue
            stats["files_scanned"] += 1
            stats["bytes_scanned"] += len(payload)
            try:
                text = payload.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                if not add_error(relative, f"invalid UTF-8 at byte {exc.start}"):
                    break
                continue
            remaining_symbols = limits["max_symbols"] - len(records)
            if remaining_symbols <= 0:
                truncate("max_symbols")
                break
            evidence = FileEvidence(relative, digest_bytes(payload))
            try:
                extracted, overflow = (
                    _extract_python_records(text, evidence, remaining_symbols)
                    if detected == "python"
                    else _extract_regex_records(text, detected, evidence, remaining_symbols)
                )
            except SyntaxError as exc:
                if not add_error(
                    relative,
                    f"syntax error at line {exc.lineno or '?'}: {exc.msg or 'invalid Python'}",
                ):
                    break
                continue
            records.extend(extracted)
            if overflow:
                truncate("max_symbols")
                break

    stats["symbols_indexed"] = len(records)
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
    budget = _bounded_int(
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
