"""Content rules and ``content_hash`` for ``sonder-project/1`` (design 2026-11-30 section 5.3, B2, NB18).

Pure functions over ``bytes`` and ``str``; the caller supplies file bytes (a list of
``(relpath, bytes)`` or ``FileSpec`` entries plus a reader callable), so no I/O happens here.

Content refusals
    ``project_write`` and PUT refuse bytes that start with a PE header (``MZ``), ELF
    (``\\x7fELF``), a Mach-O magic (including ``CAFEBABE``, which is also the Java class magic: both
    are refused, no heuristic), or a Windows shortcut (``L\\0\\0\\0``), whatever the extension.
    Text files must be valid UTF-8; binary assets (images, audio, fonts) are allowed by extension.

``content_hash`` encoding (version 1, stable; do not change without bumping the header)
    ::

        sha256(
          "sonder-project-content/1\\n"
          "files\\n"
          for each file sorted by UTF-8 bytes of relpath:
              relpath_utf8 NUL lowercase_hex_sha256(file bytes) NUL decimal_size "\\n"
          "launch\\n" opt(canonical_json(launch_plan))
          "root\\n"   opt(real_path)
        )
        opt(None) = 0x00;  opt(text) = 0x01 || 8-byte big-endian length || utf-8 bytes

    * It covers **every regular file** the caller lists, with no exclusions: build outputs,
      ``__pycache__``, ``sonder-project.json`` and anything under ``.sonder``, ``.SONDER`` or a
      look-alike such as ``.\\u017fonder`` (different directories on NTFS). Sonder keeps no state
      inside a project folder, so nothing is exempt: a file there can be executed by the project.
    * ``relpath`` is hashed exactly as given: ``/`` separated, no normalisation, no case folding.
      A backslash, a leading ``/``, ``..`` or empty segments raise ``ValueError`` (caller bug). A
      name containing a control character or line separator (NTFS allows U+2028, U+0085, ...)
      cannot be encoded unambiguously, so the result is a refusal (``content_hash == ""``), never
      an exception.
    * Links and hard links, anywhere, are flagged (``links``) and make the result not ``ok``;
      Verify and Play refuse on that. Over ``max_files`` or ``max_bytes`` the hash is withheld.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

HASH_FORMAT = "sonder-project-content/1"
MAX_FINGERPRINT_FILES = 5000
MAX_FINGERPRINT_BYTES = 1 << 30

REASON_LINKS = "project contains links or hard links"
REASON_TOO_LARGE = "project folder too large to fingerprint"
REASON_BAD_NAME = "project contains a file name with control or line-separator characters"

_CONTROL_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})

#: Extensions stored as binary assets (casefolded, with the dot). ``.svg`` is text and not listed.
BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif",
        ".wav", ".mp3", ".ogg", ".oga", ".flac", ".m4a", ".opus",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
    }  # fmt: skip
)

_MACHO_THIN = (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe")
_FAT64_MAGIC = b"\xca\xfe\xba\xbf"
# CAFEBABE is both a universal Mach-O header and a Java class file. Telling them apart needs a
# heuristic, so every file starting with it is refused.
_CAFEBABE = b"\xca\xfe\xba\xbe"

_EXECUTABLE_LABEL = {
    "pe": "a Windows PE executable (MZ header)",
    "elf": "an ELF executable",
    "macho": "a Mach-O executable",
    "cafebabe": "a Mach-O universal binary or Java class file (CAFEBABE header)",
    "lnk": "a Windows shortcut (.lnk)",
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    """Canonical JSON: sorted keys, compact separators, ASCII-only. Stable across platforms."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sniff_executable(data: bytes) -> str | None:
    """Return ``"pe"``, ``"elf"``, ``"macho"``, ``"cafebabe"``, ``"lnk"`` or ``None`` from the leading bytes."""
    head = bytes(data[:4])
    if head[:2] == b"MZ":
        return "pe"
    if head == b"\x7fELF":
        return "elf"
    if head in _MACHO_THIN or head == _FAT64_MAGIC:
        return "macho"
    if head == _CAFEBABE:
        return "cafebabe"
    if head == b"L\x00\x00\x00":
        return "lnk"
    return None


def is_binary_path(path: str) -> bool:
    """True when ``path`` has an extension stored as a binary asset."""
    name = path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return dot > 0 and name[dot:].casefold() in BINARY_EXTENSIONS


@dataclass(frozen=True)
class ContentCheck:
    ok: bool
    code: str = ""
    reason: str = ""


def check_content(path: str, data: bytes) -> ContentCheck:
    """Refuse executable bytes (any extension); require UTF-8 for non-asset files."""
    kind = sniff_executable(data)
    if kind is not None:
        return ContentCheck(
            False,
            "executable_content",
            f"refused '{path}': the content is {_EXECUTABLE_LABEL[kind]}; executables cannot be written "
            "into a project, only produced by its build steps. Write source code instead.",
        )
    if is_binary_path(path):
        return ContentCheck(True)
    try:
        bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        return ContentCheck(
            False,
            "not_utf8",
            f"refused '{path}': text files must be valid UTF-8; for images, audio or fonts use a "
            "known asset extension (png, jpg, wav, ogg, woff2, ...).",
        )
    return ContentCheck(True)


@dataclass(frozen=True)
class FileSpec:
    """A file to fingerprint whose bytes come from the ``reader`` callable."""

    relpath: str
    size: int
    is_link: bool = False
    nlink: int = 1


@dataclass(frozen=True)
class ContentHashResult:
    content_hash: str
    file_count: int
    total_bytes: int
    links: tuple[str, ...] = field(default=())
    refusal: str = ""

    @property
    def ok(self) -> bool:
        """True when the hash may be used for Verify and Play."""
        return self.refusal == ""


def _validate_relpath(rel: str) -> None:
    if not isinstance(rel, str) or rel == "":
        raise ValueError("relpath must be a non-empty string")
    if rel.startswith("/") or "\\" in rel:
        raise ValueError(f"relpath must be relative and use '/': {rel!r}")
    for seg in rel.split("/"):
        if seg in ("", ".", ".."):
            raise ValueError(f"relpath has an empty, '.' or '..' segment: {rel!r}")


def _has_unencodable_char(rel: str) -> bool:
    return any(unicodedata.category(ch) in _CONTROL_CATEGORIES for ch in rel)


def _opt(text: str | None) -> bytes:
    """Unambiguous optional field: ``None`` and every string encode differently."""
    if text is None:
        return b"\x00"
    data = text.encode("utf-8", "surrogatepass")
    return b"\x01" + len(data).to_bytes(8, "big") + data


def compute_content_hash(
    files: Iterable[tuple[str, bytes] | FileSpec],
    *,
    reader: Callable[[str], bytes] | None = None,
    launch_plan: Mapping[str, Any] | str | None = None,
    real_path: str | None = None,
    max_files: int = MAX_FINGERPRINT_FILES,
    max_bytes: int = MAX_FINGERPRINT_BYTES,
) -> ContentHashResult:
    """Compute the project content hash (see the module docstring for the exact encoding).

    ``files`` holds ``(relpath, bytes)`` pairs and/or :class:`FileSpec` entries; the bytes of
    a ``FileSpec`` come from ``reader(relpath)`` and must match ``size``. ``launch_plan`` is the
    resolved launch plan (a mapping, canonicalised here, or an already-canonical string).
    """
    items = list(files)
    for item in items:
        name = item.relpath if isinstance(item, FileSpec) else item[0]
        if isinstance(name, str) and _has_unencodable_char(name):
            return ContentHashResult("", 0, 0, (), REASON_BAD_NAME)

    entries: list[tuple[str, int, bytes | None, bool]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, FileSpec):
            rel, size, data, linked = item.relpath, item.size, None, item.is_link or item.nlink > 1
        else:
            rel, data = item
            size, linked = len(data), False
        _validate_relpath(rel)
        if rel in seen:
            raise ValueError(f"duplicate relpath: {rel!r}")
        seen.add(rel)
        entries.append((rel, size, data, linked))

    total = sum(size for _rel, size, _data, _linked in entries)
    links = tuple(sorted(rel for rel, _s, _d, linked in entries if linked))
    if len(entries) > max_files or total > max_bytes:
        return ContentHashResult("", len(entries), total, links, REASON_TOO_LARGE)

    entries.sort(key=lambda e: e[0].encode("utf-8", "surrogatepass"))
    digest = hashlib.sha256()
    digest.update(HASH_FORMAT.encode("ascii") + b"\nfiles\n")
    for rel, size, data, _linked in entries:
        if data is None:
            if reader is None:
                raise ValueError(f"no reader supplied for {rel!r}")
            data = reader(rel)
            if len(data) != size:
                raise ValueError(f"reader returned {len(data)} bytes for {rel!r}, expected {size}")
        digest.update(rel.encode("utf-8", "surrogatepass") + b"\0")
        digest.update(sha256_hex(data).encode("ascii") + b"\0")
        digest.update(str(size).encode("ascii") + b"\n")
    plan_text = canonical_json(launch_plan) if isinstance(launch_plan, Mapping) else launch_plan
    digest.update(b"launch\n" + _opt(plan_text))
    digest.update(b"root\n" + _opt(real_path))
    return ContentHashResult(
        digest.hexdigest(), len(entries), total, links, REASON_LINKS if links else ""
    )
