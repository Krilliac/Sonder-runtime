"""Typed evidence for an extension artifact admitted to the registry."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Mapping


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def validate_receipt_path(path: str) -> None:
    """Strict install-time check: absolute local path, no UNC, traversal or streams.

    Not run when a persisted receipt is decoded, so rows written before this
    check existed still load; the registry applies it to every new install.
    """
    if not isinstance(path, str) or not path.strip() or len(path) > 4096:
        raise ValueError("artifact path must be bounded non-empty text")
    if any(ord(ch) < 32 for ch in path):
        raise ValueError("artifact path must not contain control characters")
    win = PureWindowsPath(path)
    posix = PurePosixPath(path)
    if path.startswith(("\\\\", "//")) or win.drive.startswith("\\\\"):
        raise ValueError("artifact path must not be a UNC path")
    if not (posix.is_absolute() or (bool(win.drive) and win.is_absolute())):
        raise ValueError("artifact path must be an absolute local path")
    parts = path.replace("\\", "/").split("/")
    if ".." in parts or "." in parts:
        raise ValueError("artifact path must not contain traversal segments")
    tail = parts[1:] if win.drive else parts
    if any(":" in segment for segment in tail if segment):
        raise ValueError("artifact path must not contain alternate data streams")


@dataclass(frozen=True, slots=True)
class ExtensionArtifactReceipt:
    """Immutable verification evidence bound to one local artifact."""

    path: str
    artifact_digest: str
    byte_count: int
    source: str = ""
    verified: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip() or len(self.path) > 4096:
            raise ValueError("artifact path must be bounded non-empty text")
        if not isinstance(self.artifact_digest, str) or not _SHA256.fullmatch(self.artifact_digest):
            raise ValueError("artifact_digest must be a lowercase SHA-256 digest")
        if isinstance(self.byte_count, bool) or not isinstance(self.byte_count, int) or self.byte_count <= 0:
            raise ValueError("artifact byte_count must be a positive integer")
        if not isinstance(self.source, str) or len(self.source) > 2048:
            raise ValueError("artifact source must be bounded text")
        if not isinstance(self.verified, bool):
            raise TypeError("artifact verified must be boolean")

    @classmethod
    def from_verification(cls, result: Mapping[str, object]) -> "ExtensionArtifactReceipt":
        """Convert the existing artifact-verification result without trusting labels."""
        if not isinstance(result, Mapping) or result.get("ok") is not True:
            raise ValueError("artifact verification did not produce an accepted result")
        path, digest, byte_count = result.get("path"), result.get("sha256"), result.get("bytes")
        if not isinstance(path, str) or not isinstance(digest, str) or not isinstance(byte_count, int):
            raise ValueError("artifact verification omitted bounded identity fields")
        source = result.get("final_url") or result.get("url") or ""
        return cls(path, digest.lower(), byte_count, source if isinstance(source, str) else "")


__all__ = ["ExtensionArtifactReceipt"]
