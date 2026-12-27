"""Scoped, byte-bounded browser project dependency verifier (Rank #5).

Composes ``sonder_runtime.domain.projects.browser_refs.analyze_browser_project``
over a safe project directory reader that rejects symlinks/reparse escapes and
produces a digest-bound verification report.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from ..domain.projects.browser_refs import BrowserRefReport, analyze_browser_project

_TEXT_SUFFIXES = frozenset({".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".json", ".svg"})
_REPARSE_ATTR = 0x400
DEFAULT_MAX_FILES = 512
DEFAULT_MAX_FILE_BYTES = 512 * 1024
DEFAULT_MAX_TOTAL_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class BrowserProjectVerificationReport:
    """Digest-bound verification result for a browser project directory."""

    entry: str
    ok: bool
    file_count: int
    total_text_bytes: int
    content_digest: str
    missing: tuple[tuple[str, str], ...]
    external_hosts: tuple[str, ...]
    cycles: tuple[tuple[str, ...], ...]
    problems: tuple[str, ...]
    total_asset_bytes: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": "sonder.browser-project-verification.v1",
            "entry": self.entry,
            "ok": self.ok,
            "file_count": self.file_count,
            "total_text_bytes": self.total_text_bytes,
            "total_asset_bytes": self.total_asset_bytes,
            "content_digest": self.content_digest,
            "missing": [list(pair) for pair in self.missing],
            "external_hosts": list(self.external_hosts),
            "cycles": [list(cycle) for cycle in self.cycles],
            "problems": list(self.problems),
        }


def _is_reparse_or_link(path: Path, root_prefix: str) -> bool:
    root_norm = root_prefix.rstrip(os.sep)
    try:
        cand_abs = os.path.normcase(os.path.abspath(str(path)))
        if cand_abs != root_norm and not cand_abs.startswith(root_prefix):
            return True
        resolved = os.path.normcase(os.path.realpath(str(path)))
        if resolved != root_norm and not resolved.startswith(root_prefix):
            return True
        info = os.lstat(cand_abs)
    except OSError:
        return True
    return bool(stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR))


def verify_browser_project_dir(
    root: Path | str,
    *,
    entry: str = "index.html",
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> BrowserProjectVerificationReport:
    """Verify HTML/CSS/ESM references in a confined project directory."""
    root_path = Path(root).resolve()
    root_norm = os.path.normcase(str(root_path))
    root_prefix = root_norm.rstrip(os.sep) + os.sep
    all_paths: list[str] = []
    texts: dict[str, str] = {}
    problems: list[str] = []
    total_text_bytes = 0
    total_asset_bytes = 0
    hasher = hashlib.sha256()

    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if not _is_reparse_or_link(Path(dirpath) / d, root_prefix)
        )
        for fname in sorted(filenames):
            if len(all_paths) >= max_files:
                problems.append(f"project exceeds max_files limit ({max_files})")
                break
            candidate = Path(dirpath) / fname
            if _is_reparse_or_link(candidate, root_prefix):
                problems.append(f"skipped symlink/reparse entry '{fname}'")
                continue
            resolved_norm = os.path.normcase(os.path.realpath(str(candidate)))
            if not resolved_norm.startswith(root_prefix):
                problems.append(f"path escape refused for '{fname}'")
                continue
            rel = candidate.relative_to(root_path).as_posix()
            all_paths.append(rel)
            is_text = candidate.suffix.lower() in _TEXT_SUFFIXES
            if not resolved_norm.startswith(root_prefix):
                raise ValueError(f"path escape refused for '{rel}'")
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd: int | None = None
            try:
                fd = os.open(resolved_norm, flags)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                    problems.append(f"refused non-regular or hardlinked file '{rel}'")
                    continue
                if st.st_size > max_file_bytes:
                    problems.append(f"file '{rel}' exceeds max_file_bytes ({max_file_bytes})")
                    continue
                remaining = max_total_bytes - (total_text_bytes + total_asset_bytes)
                if remaining <= 0 or st.st_size > remaining:
                    problems.append(f"project bytes exceed max_total_bytes ({max_total_bytes})")
                    continue
                read_cap = min(max_file_bytes, remaining) + 1
                if is_text:
                    chunks: list[bytes] = []
                    bytes_read = 0
                    while bytes_read < read_cap:
                        chunk = os.read(fd, min(65536, read_cap - bytes_read))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        bytes_read += len(chunk)
                    raw = b"".join(chunks)
                    if len(raw) > max_file_bytes:
                        problems.append(f"file '{rel}' exceeds max_file_bytes ({max_file_bytes})")
                        continue
                    if total_text_bytes + total_asset_bytes + len(raw) > max_total_bytes:
                        problems.append(f"project bytes exceed max_total_bytes ({max_total_bytes})")
                        continue
                    total_text_bytes += len(raw)
                    hasher.update(rel.encode("utf-8"))
                    hasher.update(b"\0")
                    hasher.update(raw)
                    hasher.update(b"\0")
                    texts[rel] = raw.decode("utf-8", errors="replace")
                else:
                    file_hasher = hashlib.sha256()
                    bytes_read = 0
                    while bytes_read < read_cap:
                        chunk = os.read(fd, min(65536, read_cap - bytes_read))
                        if not chunk:
                            break
                        bytes_read += len(chunk)
                        if bytes_read <= max_file_bytes and (
                            total_text_bytes + total_asset_bytes + bytes_read <= max_total_bytes
                        ):
                            file_hasher.update(chunk)
                    if bytes_read > max_file_bytes:
                        problems.append(f"file '{rel}' exceeds max_file_bytes ({max_file_bytes})")
                        continue
                    if total_text_bytes + total_asset_bytes + bytes_read > max_total_bytes:
                        problems.append(f"project bytes exceed max_total_bytes ({max_total_bytes})")
                        continue
                    total_asset_bytes += bytes_read
                    hasher.update(rel.encode("utf-8"))
                    hasher.update(f"\0bin\0{bytes_read}\0".encode("ascii"))
                    hasher.update(file_hasher.digest())
                    hasher.update(b"\0")
            except OSError:
                problems.append(f"unreadable file '{rel}'")
                continue
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        if len(all_paths) >= max_files:
            break

    report: BrowserRefReport = analyze_browser_project(
        entry,
        texts,
        all_paths=all_paths,
    )
    all_problems = tuple((*problems, *report.problems))
    digest_input = json.dumps(
        {"entry": entry, "files": sorted(all_paths), "content": hasher.hexdigest()},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return BrowserProjectVerificationReport(
        entry=entry,
        ok=not all_problems,
        file_count=len(all_paths),
        total_text_bytes=total_text_bytes,
        total_asset_bytes=total_asset_bytes,
        content_digest=hashlib.sha256(digest_input).hexdigest(),
        missing=report.missing,
        external_hosts=report.external_hosts,
        cycles=report.module_graph.cycles,
        problems=all_problems,
    )


__all__ = [
    "BrowserProjectVerificationReport",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "verify_browser_project_dir",
]
