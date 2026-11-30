"""Project path rules for ``sonder-project/1`` (design 2026-11-30 section 5.3, B5, NB10).

A project path is relative, uses ``/`` and is validated **after** NFC normalisation. URL
decoding happens exactly once, at the boundary, through :func:`decode_url_path_once` (or
:func:`check_url_path`, which decodes once and then validates); :func:`check_project_path`
never decodes.

Every refusal carries a stable ``code`` (the table in ``tests/fixtures/project_paths.json``
is shared with the web frame's JavaScript validator) and a ``reason`` written for the model:
it names the offending path and what to change.

Pure functions over ``str``; stdlib only; no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

MAX_SEGMENTS = 12
MAX_PATH_CHARS = 200
MAX_SEGMENT_CHARS = 80

#: Directories that hold build output only. They are never written by ``project_write`` and are
#: hidden from display and zip. They still count towards ``content_hash`` (B2).
FIXED_IGNORE_DIRS: frozenset[str] = frozenset(
    {"bin", "obj", "build", "target", "out", "dist", "__pycache__", "node_modules", ".git"}
)

#: Sonder's own state directory (top level only). Reserved for Sonder; excluded from ``content_hash``.
SONDER_DIR = ".sonder"
#: Written only by Sonder from validated manifest fields.
MANIFEST_FILENAME = "sonder-project.json"

#: B5: extensions Explorer interprets (can make it contact other machines). Compared casefolded.
SHELL_METADATA_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".library-ms",
        ".url",
        ".lnk",
        ".searchconnector-ms",
        ".search-ms",
        ".scf",
        ".website",
        ".appref-ms",
        ".theme",
        ".themepack",
        ".desktopthemepack",
    }
)
SHELL_METADATA_NAMES: frozenset[str] = frozenset({"desktop.ini", "autorun.inf", "folder.htt", "thumbs.db"})

#: Windows device names (casefolded). A segment is a device name when the text before its first
#: dot, with trailing spaces removed, is in this set.
DEVICE_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    | {f"com{d}" for d in "0123456789¹²³"}
    | {f"lpt{d}" for d in "0123456789¹²³"}
)

_PERCENT = re.compile(rb"%([0-9A-Fa-f]{2})")
_SHORT_NAME = re.compile(r"[^.]{1,6}~[0-9]")
_DRIVE = re.compile(r"[A-Za-z]:")
_BAD_CHARS = frozenset('<>"|?*')
_CONTROL_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})


@dataclass(frozen=True)
class PathCheck:
    """Outcome of validating one path. ``path`` is the NFC form when ``ok``, else ``""``."""

    ok: bool
    path: str = ""
    code: str = ""
    reason: str = ""


class ProjectPathError(ValueError):
    """Raised by :func:`require_project_path`; ``str(err)`` is the model-facing reason."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _show(text: str) -> str:
    """Printable form of ``text`` for a refusal: invisible characters become ``\\uXXXX``."""
    out: list[str] = []
    for ch in text[:80]:
        cat = unicodedata.category(ch)
        if cat in _CONTROL_CATEGORIES or cat == "Cf":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    shown = "".join(out)
    return shown + ("..." if len(text) > 80 else "")


def _refuse(code: str, shown: str, why: str) -> PathCheck:
    return PathCheck(False, "", code, f"refused '{shown}': {why}")


def normalize_path(raw: str) -> str:
    """NFC-normalise ``raw``. Raises ``TypeError`` for non-strings."""
    return unicodedata.normalize("NFC", raw)


def is_device_name(segment: str) -> bool:
    """True for a Windows device name, with or without extension (``con .txt``, ``COM¹``)."""
    stem = segment.split(".", 1)[0].rstrip(" ")
    return stem.casefold() in DEVICE_NAMES


def is_shell_metadata_name(name: str) -> bool:
    """True when the last path segment ``name`` is a refused Explorer shell-metadata file (B5)."""
    folded = unicodedata.normalize("NFC", name).casefold()
    if folded in SHELL_METADATA_NAMES:
        return True
    return any(folded.endswith(ext) for ext in SHELL_METADATA_EXTENSIONS)


def is_fixed_ignored(path: str) -> bool:
    """True when any segment of ``path`` is a fixed-ignore directory (display and zip filter)."""
    parts = normalize_path(path).split("/")
    return any(p.casefold() in FIXED_IGNORE_DIRS for p in parts)


def check_project_path(raw: str, *, allow_fixed_ignore: bool = False) -> PathCheck:
    """Validate one project-relative path.

    ``allow_fixed_ignore`` lifts only the fixed-ignore-directory rule; it is for manifest
    ``cwd`` values and build-output ``argv[0]`` targets, which legitimately name ``bin/``.
    """
    if not isinstance(raw, str) or raw == "":
        return PathCheck(False, "", "empty", "path must be a non-empty string")
    path = normalize_path(raw)
    shown = _show(path)

    for ch in path:
        cat = unicodedata.category(ch)
        if cat in _CONTROL_CATEGORIES:
            return _refuse("control", shown, "control characters are not allowed in project paths; remove them.")
        if cat == "Cf":
            return _refuse(
                "format_char",
                shown,
                "invisible Unicode format characters (bidi controls, zero-width characters, BOM) "
                "are not allowed in project paths; use plain visible characters.",
            )

    if path.startswith("/"):
        return _refuse("absolute", shown, "paths must be relative to the project root; remove the leading '/'.")
    if _DRIVE.match(path):
        return _refuse("drive", shown, "drive letters are not allowed; use a path relative to the project root.")
    if "\\" in path:
        return _refuse("backslash", shown, "use '/' as the path separator; backslashes and UNC paths are not allowed.")
    if ":" in path:
        return _refuse("colon", shown, "':' is not allowed in project paths (it names drives and NTFS streams).")

    segments = path.split("/")
    for seg in segments:
        if seg == "":
            return _refuse("empty_segment", shown, "empty path segment; remove doubled or trailing '/'.")
        if seg == ".":
            return _refuse("dot_segment", shown, "'.' segments are not allowed; write the path without them.")
        if seg == "..":
            return _refuse("dotdot", shown, "'..' segments are not allowed; paths cannot leave the project.")

    if len(segments) > MAX_SEGMENTS:
        return _refuse("too_deep", shown, f"at most {MAX_SEGMENTS} path segments are allowed; flatten the layout.")
    if len(path) > MAX_PATH_CHARS:
        return _refuse("too_long", shown, f"paths are limited to {MAX_PATH_CHARS} characters; shorten the names.")

    for seg in segments:
        if len(seg) > MAX_SEGMENT_CHARS:
            return _refuse(
                "segment_too_long", shown, f"each path segment is limited to {MAX_SEGMENT_CHARS} characters."
            )
        if any(ch in _BAD_CHARS for ch in seg):
            return _refuse("bad_char", shown, "the characters < > \" | ? * are not allowed in project paths.")
        if seg.endswith((".", " ")):
            return _refuse(
                "trailing_dot_space", shown, "path segments cannot end with a dot or a space (Windows drops them)."
            )
        if is_device_name(seg):
            return _refuse(
                "device_name",
                shown,
                f"'{_show(seg)}' is a reserved Windows device name (CON, PRN, AUX, NUL, COM0-9, LPT0-9, "
                "CONIN$, CONOUT$, CLOCK$); rename it.",
            )
        if _SHORT_NAME.match(seg):
            return _refuse(
                "short_name",
                shown,
                f"'{_show(seg)}' looks like a Windows 8.3 short name (like PROGRA~1); choose a different name.",
            )
        if not allow_fixed_ignore and seg.casefold() in FIXED_IGNORE_DIRS:
            return _refuse(
                "ignored_dir",
                shown,
                f"'{_show(seg)}' is a directory Sonder reserves for build output "
                "(bin, obj, build, target, out, dist, __pycache__, node_modules, .git); use another name.",
            )

    if segments[0].casefold() == SONDER_DIR:
        return _refuse("reserved", shown, "the '.sonder/' directory is reserved for Sonder; use another directory.")
    if len(segments) == 1 and segments[0].casefold() == MANIFEST_FILENAME:
        return _refuse(
            "reserved",
            shown,
            "sonder-project.json is written only by Sonder; change the manifest argument of project_write instead.",
        )
    if is_shell_metadata_name(segments[-1]):
        return _refuse(
            "shell_metadata",
            shown,
            "Windows shell-metadata files are not allowed in projects "
            "(they can make Explorer contact other machines); use a plain text or image file.",
        )
    return PathCheck(True, path)


def require_project_path(raw: str, *, allow_fixed_ignore: bool = False) -> str:
    """Return the NFC path or raise :class:`ProjectPathError`."""
    result = check_project_path(raw, allow_fixed_ignore=allow_fixed_ignore)
    if not result.ok:
        raise ProjectPathError(result.code, result.reason)
    return result.path


def decode_url_path_once(raw: str) -> str:
    """Percent-decode ``raw`` exactly once (UTF-8, strict). ``%252e`` becomes ``%2e``, not ``.``.

    ``+`` is left alone (this is a path, not a query). Raises ``UnicodeDecodeError`` when the
    decoded bytes are not valid UTF-8. Implemented here because the domain layer may not import
    ``urllib`` (architecture contract); the rule is RFC 3986 percent-decoding.
    """
    data = raw.encode("utf-8", "surrogatepass")
    return _PERCENT.sub(lambda m: bytes([int(m.group(1), 16)]), data).decode("utf-8")


def check_url_path(raw: str, *, allow_fixed_ignore: bool = False) -> PathCheck:
    """Decode once, then validate. The HTTP boundary calls this and nothing else decodes."""
    if not isinstance(raw, str):
        return PathCheck(False, "", "empty", "path must be a non-empty string")
    try:
        decoded = decode_url_path_once(raw)
    except UnicodeDecodeError:
        return PathCheck(False, "", "bad_encoding", f"refused '{_show(raw)}': the percent-encoding is not valid UTF-8.")
    return check_project_path(decoded, allow_fixed_ignore=allow_fixed_ignore)


def fold_key(path: str) -> str:
    """Case- and Unicode-insensitive identity of a path (NFC, then casefold)."""
    return normalize_path(path).casefold()


def find_collisions(paths: Iterable[str]) -> list[tuple[str, str]]:
    """Pairs of paths that name the same file on a case-insensitive file system.

    Also reports a path that is both a file and a directory prefix of another path
    (``a`` and ``a/b.txt``). Pairs are ``(earlier, later)`` in input order.
    """
    items = [normalize_path(p) for p in paths]
    first: dict[str, str] = {}
    found: list[tuple[str, str]] = []
    for path in items:
        key = path.casefold()
        if key in first:
            found.append((first[key], path))
        else:
            first[key] = path
    for path in items:
        parts = path.casefold().split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in first:
                pair = (first[prefix], path)
                if pair not in found:
                    found.append(pair)
    return found
