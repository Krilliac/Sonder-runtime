"""The read-only ``repo_ranked_map`` MCP tool (auto-discovered ``*_agent_tools`` registrar).

Indexes a guarded repository root into ``RepositoryIntelligenceFacade`` and
returns a deterministic, token-budgeted ranked map with per-file SHA-256
evidence and symbol relation hits.  It never writes files, executes repository
code, starts subprocesses, or touches the network.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol, TypeVar

from ..adapters.debug_tools_executor import default_path_redactor, redact_paths
from ..adapters.repository_intelligence import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_SYMBOLS,
    DEFAULT_TOKEN_BUDGET,
    ranked_repository_map,
)

_F = TypeVar("_F", bound=Callable[..., object])


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _error(code: str, message: str) -> dict[str, Any]:
    redacted = redact_paths(str(message), default_path_redactor())
    return {"ok": False, "error": {"code": code, "message": redacted[:300]}}


def _redact_payload_errors(payload: dict[str, Any]) -> dict[str, Any]:
    """Redact host paths from per-file indexing errors, as the error path does."""
    redactor = default_path_redactor()
    payload["errors"] = [
        {key: redact_paths(value, redactor) if isinstance(value, str) else value
         for key, value in item.items()} if isinstance(item, dict) else item
        for item in payload.get("errors") or ()
    ]
    return payload


def run_repo_ranked_map(
    arguments: Mapping[str, Any],
    *,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Execute ``repo_ranked_map`` and return a typed JSON-serializable dict; never raises."""
    if not isinstance(arguments, Mapping):
        return _error("invalid_arguments", "arguments must be an object")
    path = arguments.get("path", ".")
    query = arguments.get("query", "")
    token_budget = arguments.get("token_budget", DEFAULT_TOKEN_BUDGET)
    glob = arguments.get("glob", "*")
    language = arguments.get("language", "")
    changed_file = arguments.get("changed_file")
    max_files = arguments.get("max_files", DEFAULT_MAX_FILES)
    max_symbols = arguments.get("max_symbols", DEFAULT_MAX_SYMBOLS)

    if not isinstance(path, str) or not path.strip():
        return _error("invalid_arguments", "path must be a non-empty string")
    if not isinstance(query, str):
        return _error("invalid_arguments", "query must be a string")
    if changed_file is not None and (not isinstance(changed_file, str) or not changed_file.strip()):
        return _error("invalid_arguments", "changed_file must be a non-empty relative path string")
    if isinstance(token_budget, bool) or not isinstance(token_budget, int) or token_budget <= 0:
        return _error("invalid_arguments", "token_budget must be a positive integer")
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files <= 0:
        return _error("invalid_arguments", "max_files must be a positive integer")
    if isinstance(max_symbols, bool) or not isinstance(max_symbols, int) or max_symbols <= 0:
        return _error("invalid_arguments", "max_symbols must be a positive integer")

    try:
        payload = ranked_repository_map(
            path=path,
            query=query,
            token_budget=token_budget,
            glob=str(glob or "*"),
            language=str(language or ""),
            changed_file=changed_file,
            max_files=max_files,
            max_symbols=max_symbols,
            root_guard=root_guard,
            file_guard=file_guard,
        )
        return _redact_payload_errors(payload)
    except PermissionError as exc:
        return _error("root_refused", str(exc))
    except FileNotFoundError as exc:
        return _error("not_found", str(exc))
    except (ValueError, TypeError) as exc:
        return _error("invalid_arguments", str(exc))
    except Exception as exc:  # noqa: BLE001 - a tool reports, it never crashes MCP
        return _error("internal_error", f"{type(exc).__name__}: {exc}")


def register(
    mcp: _McpServer,
    record: Callable[..., Any] | None,
    *,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> None:
    """Register ``repo_ranked_map`` without touching the filesystem at startup."""

    @mcp.tool()
    def repo_ranked_map(
        path: str = ".",
        query: str = "",
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        glob: str = "*",
        language: str = "",
        changed_file: str | None = None,
        max_files: int = DEFAULT_MAX_FILES,
        max_symbols: int = DEFAULT_MAX_SYMBOLS,
    ) -> str:
        """Build a bounded, token-budgeted ranked repository symbol map with SHA-256 file evidence and relation hits. Read-only: indexes guarded repository files without executing code, starting subprocesses, or accessing the network."""
        started = time.time()
        args = {
            "path": path,
            "query": query,
            "token_budget": token_budget,
            "glob": glob,
            "language": language,
            "changed_file": changed_file,
            "max_files": max_files,
            "max_symbols": max_symbols,
        }
        payload = run_repo_ranked_map(args, root_guard=root_guard, file_guard=file_guard)
        ok = bool(payload.get("ok"))
        output = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        if record is not None:
            summary = (
                f"{len(payload.get('entries') or ())} entries, {payload.get('total_tokens', 0)} tokens"
                if ok
                else str((payload.get("error") or {}).get("code") or "error")
            )
            record(
                "repo_ranked_map",
                {"query": query, "token_budget": token_budget, "glob": glob, "language": language},
                ok=ok,
                started=started,
                summary=summary[:200],
                output=output,
            )
        return output


__all__ = ["register", "run_repo_ranked_map"]
