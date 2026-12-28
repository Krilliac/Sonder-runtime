"""``python -m sonder_runtime editor-stdio`` -- bounded newline-delimited editor transport.

Wires ``EditorStdioTransport`` to the editor interchange protocol and the
bounded ``RepositoryIntelligenceFacade`` ranked-map projection.  All file
operations stay strictly contained inside ``--root``; ``rules/export`` is off
by default and requires the explicit ``--allow-export`` opt-in.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from ..adapters.filesystem.file_ops import (
    reject_network_path,
    resolve_repository_read_path,
)
from ..adapters.filesystem.links import is_link_or_junction
from ..application.protocol.editor_interop import (
    CancellationRequest,
    EditorInteropError,
    ImplementationInfo,
    ProtocolEnvelope,
    RuleDocument,
    export_documents,
    import_documents,
)
from ..interfaces.editor.transport import (
    EditorStdioTransport,
    EditorTransportError,
    EditorTransportLimits,
)
from ..platform.version import runtime_version
from .repo_ranked_map_agent_tools import run_repo_ranked_map

_READ_ONLY_CAPABILITIES = frozenset({"cancel", "rules.import", "repository.ranked_map"})


def _resolve_editor_root(raw_root: str) -> Path:
    if not isinstance(raw_root, str) or not raw_root.strip():
        raise ValueError("editor-stdio --root must be a non-empty directory path")
    cleaned = reject_network_path(raw_root.strip())
    candidate = Path(cleaned).expanduser()
    try:
        os.lstat(candidate)
    except FileNotFoundError as exc:
        raise ValueError("editor-stdio --root must be an existing directory") from exc
    if is_link_or_junction(candidate):
        raise ValueError("editor-stdio --root must not be a symlink or junction")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("editor-stdio --root must be an existing directory")
    return resolved


def _confined_guard(root: Path, *, allow_root: bool) -> Callable[[str], str]:
    base = Path(os.path.realpath(root))

    def guard(raw: str) -> str:
        cleaned = reject_network_path(raw)
        resolved = resolve_repository_read_path(
            cleaned,
            allow_workspace_root=allow_root,
            reject_sensitive=True,
            extra_roots=str(base),
        )
        target = Path(os.path.realpath(resolved))
        if target != base and not target.is_relative_to(base):
            raise PermissionError("path is outside editor-stdio root")
        return str(target)

    return guard


def build_editor_handler(
    root: Path,
    *,
    allow_export: bool = False,
) -> Callable[[ProtocolEnvelope], Mapping[str, Any]]:
    """Return a bounded editor request handler confined to ``root``."""
    resolved_root = Path(os.path.realpath(root))
    root_guard = _confined_guard(resolved_root, allow_root=True)
    file_guard = _confined_guard(resolved_root, allow_root=False)

    def handle(envelope: ProtocolEnvelope) -> Mapping[str, Any]:
        message_type = envelope.message_type
        payload = envelope.payload

        if message_type == "session/ping":
            return {"ok": True, "status": "ok"}

        if message_type == "rules/import":
            paths = payload.get("paths")
            if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
                raise EditorTransportError("rules/import requires a list of string paths")
            try:
                docs = import_documents(resolved_root, paths)
            except EditorInteropError as exc:
                raise EditorTransportError(str(exc)) from exc
            return {
                "documents": [
                    {
                        "path": doc.path,
                        "kind": doc.kind,
                        "content": doc.content,
                        "sha256": doc.digest,
                    }
                    for doc in docs
                ],
                "count": len(docs),
            }

        if message_type == "rules/export":
            if not allow_export:
                raise EditorTransportError("rules/export is disabled (pass --allow-export to enable)")
            raw_docs = payload.get("documents")
            if not isinstance(raw_docs, list):
                raise EditorTransportError("rules/export requires a list of documents")
            export_docs: list[RuleDocument] = []
            try:
                for item in raw_docs:
                    if not isinstance(item, Mapping):
                        raise EditorInteropError("each document must be an object")
                    export_docs.append(RuleDocument(
                        str(item.get("path", "")),
                        str(item.get("content", "")),
                        str(item.get("kind", "")),
                    ))
                written = export_documents(resolved_root, export_docs)
            except EditorInteropError as exc:
                raise EditorTransportError(str(exc)) from exc
            return {"written": list(written), "count": len(written)}

        if message_type == "repository/ranked_map":
            rel_path = payload.get("path", ".")
            if not isinstance(rel_path, str) or not rel_path.strip():
                raise EditorTransportError("repository/ranked_map path must be a non-empty string")
            try:
                cleaned_rel = reject_network_path(rel_path.strip())
            except PermissionError as exc:
                raise EditorTransportError(str(exc)) from exc
            if Path(cleaned_rel).is_absolute():
                raise EditorTransportError("repository/ranked_map path must be relative to editor root")
            target = (resolved_root / cleaned_rel).resolve()
            if target != resolved_root and not target.is_relative_to(resolved_root):
                raise EditorTransportError("repository/ranked_map path escapes editor root")
            args: dict[str, Any] = {
                "path": str(target),
                "query": payload.get("query", ""),
                "token_budget": payload.get("token_budget", 2000),
                "glob": payload.get("glob", "*"),
                "language": payload.get("language", ""),
            }
            if "changed_file" in payload:
                args["changed_file"] = payload["changed_file"]
            if "max_files" in payload:
                args["max_files"] = payload["max_files"]
            if "max_symbols" in payload:
                args["max_symbols"] = payload["max_symbols"]
            result = run_repo_ranked_map(args, root_guard=root_guard, file_guard=file_guard)
            if not result.get("ok"):
                err = result.get("error") or {}
                raise EditorTransportError(str(err.get("message") or "repository ranked map failed"))
            return result

        raise EditorTransportError(f"unsupported editor message_type: {message_type}")

    return handle


def serve_editor_stdio(
    input_stream: TextIO,
    output_stream: TextIO,
    *,
    root: str | Path,
    allow_export: bool = False,
    limits: EditorTransportLimits | None = None,
    cancellation_handler: Callable[[CancellationRequest], None] | None = None,
) -> int:
    """Run ``EditorStdioTransport`` over ``input_stream``/``output_stream``."""
    resolved_root = _resolve_editor_root(str(root))
    capabilities = (
        _READ_ONLY_CAPABILITIES | frozenset({"rules.export"})
        if allow_export
        else _READ_ONLY_CAPABILITIES
    )
    server = ImplementationInfo("sonder-runtime", runtime_version(), capabilities)
    transport = EditorStdioTransport(
        input_stream,
        output_stream,
        server=server,
        handler=build_editor_handler(resolved_root, allow_export=allow_export),
        cancellation_handler=cancellation_handler,
        limits=limits,
    )
    return transport.serve()


def cmd_editor_stdio(args: argparse.Namespace) -> int:
    """CLI handler for ``python -m sonder_runtime editor-stdio``."""
    try:
        limits = EditorTransportLimits(
            max_frame_bytes=args.max_frame_bytes,
            max_messages=args.max_messages,
        )
        serve_editor_stdio(
            sys.stdin,
            sys.stdout,
            root=args.root,
            allow_export=bool(args.allow_export),
            limits=limits,
        )
    except (OSError, PermissionError, ValueError, TypeError) as exc:
        print(f"editor-stdio: {exc}", file=sys.stderr)
        return 2
    return 0


def add_parser(sub: Any) -> None:
    defaults = EditorTransportLimits()
    parser = sub.add_parser(
        "editor-stdio",
        help="run the bounded newline-delimited editor interchange stdio transport",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory confining editor operations (default: current directory)",
    )
    parser.add_argument(
        "--allow-export",
        action="store_true",
        help="explicitly enable rules/export writes inside --root (off by default)",
    )
    parser.add_argument(
        "--max-frame-bytes",
        type=int,
        default=defaults.max_frame_bytes,
        help=f"maximum bytes per JSON frame (default: {defaults.max_frame_bytes})",
    )
    parser.add_argument(
        "--max-messages",
        type=int,
        default=defaults.max_messages,
        help=f"maximum frames processed per session (default: {defaults.max_messages})",
    )
    parser.set_defaults(func=cmd_editor_stdio)


__all__ = ["add_parser", "build_editor_handler", "cmd_editor_stdio", "serve_editor_stdio"]
