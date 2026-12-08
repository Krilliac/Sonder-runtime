"""Small, dependency-free safety boundary for paths and archive metadata.

The module validates names before an archive is extracted.  Callers must still
extract through a trusted implementation and re-check the destination while
writing; this module deliberately does not perform filesystem mutation.
"""

from __future__ import annotations

import os
import posixpath
import stat
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable

from .bounded_archives import (
    TarMetadataLimitError,
    ZipCentralDirectoryLimitError,
    open_bounded,
    require_zip_entry_bound,
)


class UnsafePathError(ValueError):
    """Raised when a path cannot be proven safe for the requested operation."""


class ArchiveLimitError(ValueError):
    """Raised when archive metadata exceeds an explicit expansion limit."""


@dataclass(frozen=True)
class ProvenanceLabel:
    source: str
    trust: str = "untrusted"
    content_digest: str | None = None

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise ValueError("provenance source is required")
        if self.trust not in {"untrusted", "reviewed", "trusted"}:
            raise ValueError("unsupported provenance trust label")


@dataclass(frozen=True)
class ArchiveLimits:
    max_entries: int = 10_000
    max_total_bytes: int = 1 << 30
    max_entry_bytes: int = 256 << 20
    max_path_length: int = 4_096

    def __post_init__(self) -> None:
        if min(self.max_entries, self.max_total_bytes, self.max_entry_bytes, self.max_path_length) < 1:
            raise ValueError("archive limits must be positive")


_WINDOWS_DEVICES: frozenset[str] = frozenset({
    "con",
    "prn",
    "aux",
    "nul",
    "conin$",
    "conout$",
    *(f"com{suffix}" for suffix in "0123456789\u00b9\u00b2\u00b3"),
    *(f"lpt{suffix}" for suffix in "0123456789\u00b9\u00b2\u00b3"),
})


def _reject_root_or_drive(value: str) -> None:
    win = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if (
        value.startswith(("/", "\\", "//", "\\\\"))
        or posix.is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or bool(win.anchor)
        or (len(value) >= 2 and value[1] == ":")
    ):
        raise UnsafePathError("absolute, UNC, or drive-qualified archive member path")


def _normalized_member_name(name: str, limit: int) -> str:
    if not isinstance(name, str) or not name or len(name) > limit:
        raise UnsafePathError("archive member name is empty or too long")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise UnsafePathError("archive member contains NUL or control character")
    _reject_root_or_drive(name)
    candidate = name.replace("\\", "/")
    _reject_root_or_drive(candidate)
    while candidate.startswith("./"):
        candidate = candidate[2:]
        if not candidate:
            raise UnsafePathError("archive path traversal")
        _reject_root_or_drive(candidate)
    raw_parts = candidate.split("/")
    if any(part == ".." for part in raw_parts):
        raise UnsafePathError("archive path traversal")
    parts = [part for part in raw_parts if part not in {"", "."}]
    if not parts:
        raise UnsafePathError("archive path traversal")
    for part in parts:
        if ":" in part or any(ord(ch) < 32 for ch in part):
            raise UnsafePathError("archive member contains drive, stream, or control syntax")
        if part.rstrip(" .") != part:
            raise UnsafePathError("archive member has trailing dot or space")
        stem = part.split(".", 1)[0].rstrip(" ").casefold()
        if stem in _WINDOWS_DEVICES:
            raise UnsafePathError("archive member uses reserved device name")
    rejoined = "/".join(parts)
    _reject_root_or_drive(rejoined)
    normalized = posixpath.normpath(rejoined)
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise UnsafePathError("archive path traversal")
    _reject_root_or_drive(normalized)
    return normalized


def _is_reparse_component(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and bool(is_junction()):
        return True
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    attrs = int(getattr(st, "st_file_attributes", 0))
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return bool(attrs & reparse_flag)


def authorized_path(path: str | os.PathLike[str], roots: Iterable[str | os.PathLike[str]]) -> Path:
    """Return a resolved path only when it stays under an authorized root.

    Resolution is performed twice and every existing component is checked for
    symlinks.  This closes common check/use races for metadata validation; the
    eventual writer should use an equivalent no-follow/dir-handle operation.
    """
    raw = Path(path)
    if not raw.is_absolute():
        raise UnsafePathError("authorized paths must be absolute")
    root_paths = [Path(root).resolve(strict=True) for root in roots]
    if not root_paths:
        raise UnsafePathError("at least one authorized root is required")
    # Inspect the spelling supplied by the caller, not the resolved spelling;
    # otherwise a symlink can disappear during resolution.  Missing leaf
    # components are fine, but every existing prefix must be non-link.
    current = Path(raw.anchor)
    for component in raw.parts[1:]:
        current /= component
        try:
            if _is_reparse_component(current):
                raise UnsafePathError("symlink or reparse path component")
        except OSError as exc:
            raise UnsafePathError("path could not be inspected") from exc
    for root in root_paths:
        try:
            candidate = raw.resolve(strict=False)
            candidate.relative_to(root)
            second = raw.resolve(strict=False)
            second.relative_to(root)
            if candidate != second:
                raise UnsafePathError("path changed during validation")
            return candidate
        except (OSError, RuntimeError, ValueError):
            continue
    raise UnsafePathError("path is outside authorized roots")


def validate_archive_members(
    members: Iterable[tuple[str, int, bool]],
    limits: ArchiveLimits = ArchiveLimits(),
) -> tuple[str, ...]:
    """Validate ``(name, size, is_link)`` metadata without opening members."""
    names: list[str] = []
    total = 0
    for index, (name, size, is_link) in enumerate(members, 1):
        if index > limits.max_entries:
            raise ArchiveLimitError("archive entry limit exceeded")
        if is_link:
            raise UnsafePathError("archive links are not permitted")
        if not isinstance(size, int) or size < 0 or size > limits.max_entry_bytes:
            raise ArchiveLimitError("archive member expansion limit exceeded")
        normalized = _normalized_member_name(name, limits.max_path_length)
        total += size
        if total > limits.max_total_bytes:
            raise ArchiveLimitError("archive total expansion limit exceeded")
        names.append(normalized)
    return tuple(names)


def inspect_zip(path: str | os.PathLike[str], limits: ArchiveLimits = ArchiveLimits()) -> tuple[str, ...]:
    try:
        require_zip_entry_bound(path, limits.max_entries)
    except ZipCentralDirectoryLimitError as exc:
        raise ArchiveLimitError(str(exc)) from None
    with zipfile.ZipFile(path) as archive:
        return validate_archive_members(
            ((item.filename, item.file_size, bool((item.external_attr >> 16) & 0o170000 == 0o120000)) for item in archive.infolist()),
            limits,
        )


def inspect_tar(path: str | os.PathLike[str], limits: ArchiveLimits = ArchiveLimits()) -> tuple[str, ...]:
    # Iterate lazily through the bounded reader: validate_archive_members
    # stops at the entry limit, and open_bounded bounds metadata records,
    # chains, and sparse maps before tarfile parses them.
    try:
        with open_bounded(path) as archive:
            return validate_archive_members(
                ((item.name, item.size, item.issym() or item.islnk()) for item in archive),
                limits,
            )
    except TarMetadataLimitError as exc:
        raise ArchiveLimitError("archive metadata exceeds reader bound: %s" % exc) from None
