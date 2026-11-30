"""``argv[0]`` policy for project programs (design 2026-11-30 section 10.1a, B3).

Pure decision functions. The resolver that searches ``PATH`` and touches the file system is
L7 (``adapters/projects/exe_resolver.py``); it calls these functions for every decision so the
policy has one definition:

* ``argv[0]`` is a toolchain name from :data:`TOOLCHAIN_ALLOWLIST`, **or** a project-relative
  path to a built executable (``.exe`` on Windows, extensionless on POSIX only).
* Script and shortcut extensions (:data:`REFUSED_EXTENSIONS`) are refused anywhere, as targets
  or as resolution results. Shell and launcher names (:data:`REFUSED_PROGRAMS`) are refused.
* There is no ``PATHEXT`` expansion: only ``<name>.exe`` (Windows) or ``<name>`` (POSIX) is a
  search candidate, so ``python.bat``, ``node.cmd`` and shims are skipped.
* ``PATH`` entries that are empty, ``.``, relative, inside the project, equal to the runtime's
  current directory or under Sonder's own prefixes are dropped before the search. That filter
  compares spellings only: **L7 must resolve each entry to its real path before calling it**.
* ``platform`` is exactly ``"windows"`` or ``"posix"``; anything else raises ``ValueError``.
* :func:`msvcrt_quote` is the reference command-line quoter for the Windows launchers; see its
  docstring for the ``argv[0]`` limit (no backslash escapes in the first token).
"""

from __future__ import annotations

import ntpath
import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass

from sonder_runtime.domain.projects.paths import check_project_path

#: Toolchains a manifest may name as ``argv[0]``. Resolved from ``PATH`` only.
TOOLCHAIN_ALLOWLIST: frozenset[str] = frozenset(
    {"python", "node", "dotnet", "cl", "g++", "gcc", "clang", "clang++", "cmake", "go", "cargo", "rustc",
     "javac", "java", "lua", "love"}  # fmt: skip
)

#: Bare program names refused as ``argv[0]`` (shells, package managers, the ``py`` launcher that
#: re-dispatches, downloaders, installers). Compared casefolded, with or without ``.exe``.
REFUSED_PROGRAMS: frozenset[str] = frozenset(
    {"cmd", "powershell", "pwsh", "bash", "sh", "npm", "npx", "pip", "py", "curl", "wget", "msiexec"}
)

#: Extensions refused in ``argv[0]`` (casefolded, with the dot).
REFUSED_EXTENSIONS: frozenset[str] = frozenset(
    {".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".lnk",
     ".scr", ".msi", ".msp", ".hta", ".cpl", ".pif"}  # fmt: skip
)

_DRIVE = re.compile(r"[A-Za-z]:")


@dataclass(frozen=True)
class ArgvDecision:
    """Result of :func:`classify_argv0`.

    ``kind`` is ``"toolchain"`` or ``"project"`` when ``ok``. ``built_from_project`` marks a
    project-relative executable (the approval flags it prominently, NB18).
    """

    ok: bool
    kind: str = ""
    value: str = ""
    code: str = ""
    reason: str = ""
    built_from_project: bool = False


def _fail(code: str, argv0: str, why: str) -> ArgvDecision:
    return ArgvDecision(False, "", "", code, f"refused program '{argv0}': {why}")


def _extension(name: str) -> str:
    """Casefolded extension of the last path component, ignoring trailing dots/spaces."""
    last = name.replace("\\", "/").rsplit("/", 1)[-1].rstrip(" .")
    dot = last.rfind(".")
    return last[dot:].casefold() if dot > 0 else ""


PLATFORMS: tuple[str, ...] = ("windows", "posix")


def require_platform(platform: str) -> str:
    """Return ``platform`` if it is exactly ``"windows"`` or ``"posix"``; otherwise raise ``ValueError``.

    Fails closed: ``"win32"``, ``"nt"``, ``"Windows"`` or ``""`` must never silently select the
    POSIX rules (which accept extensionless targets).
    """
    if not isinstance(platform, str) or platform not in PLATFORMS:
        raise ValueError(f"platform must be 'windows' or 'posix', got {platform!r}")
    return platform


def classify_argv0(argv0: str, *, platform: str = "windows") -> ArgvDecision:
    """Decide whether ``argv0`` is acceptable. ``platform`` is ``"windows"`` or ``"posix"`` (else ``ValueError``)."""
    require_platform(platform)
    if not isinstance(argv0, str) or argv0 == "":
        return _fail("empty", str(argv0 or ""), "argv[0] must be a toolchain name or a project-relative .exe path.")
    if argv0 in TOOLCHAIN_ALLOWLIST:
        return ArgvDecision(True, "toolchain", argv0)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in argv0):
        return _fail("bad_path", argv0.encode("unicode_escape").decode("ascii"), "control characters are not allowed.")
    if argv0.startswith(("/", "\\")) or _DRIVE.match(argv0):
        return _fail(
            "absolute_path", argv0,
            "absolute paths are not allowed; name a toolchain (python, node, ...) or a path inside the project.",
        )  # fmt: skip
    ext = _extension(argv0)
    if ext in REFUSED_EXTENSIONS:
        return _fail(
            "refused_extension", argv0,
            f"'{ext}' programs (scripts, shortcuts, installers) are never run; build a .exe or use a toolchain.",
        )  # fmt: skip
    bare = "/" not in argv0 and "\\" not in argv0
    if bare:
        stem = argv0[:-4] if argv0.casefold().endswith(".exe") else argv0
        if stem.casefold() in REFUSED_PROGRAMS:
            return _fail(
                "refused_program", argv0,
                "shells, package managers and launchers cannot be run; call the toolchain directly "
                f"(allowed: {', '.join(sorted(TOOLCHAIN_ALLOWLIST))}).",
            )  # fmt: skip
    check = check_project_path(argv0, allow_fixed_ignore=True)
    if not check.ok:
        return _fail("bad_path", argv0, check.reason.split(": ", 1)[-1])
    last = check.path.rsplit("/", 1)[-1].casefold()
    shadowed = last[:-4] if last.endswith(".exe") else last
    if shadowed in TOOLCHAIN_ALLOWLIST and (last.endswith(".exe") or platform == "posix"):
        return _fail(
            "toolchain_shadow", argv0,
            f"'{shadowed}' is a toolchain name; a project program must not be named like one "
            "(it would be confused with the real toolchain). Rename the built program.",
        )  # fmt: skip
    if platform == "windows":
        if ext == ".exe":
            return ArgvDecision(True, "project", check.path, built_from_project=True)
        if ext == "":
            return _fail(
                "extensionless_target", argv0,
                "a project program must end in .exe on Windows; name a toolchain or a built .exe.",
            )  # fmt: skip
        return _fail("not_exe", argv0, f"'{ext}' is not a runnable program; a project program must end in .exe.")
    if ext == "":
        return ArgvDecision(True, "project", check.path, built_from_project=True)
    return _fail("not_exe", argv0, f"'{ext}' is not a runnable program; use an extensionless built binary.")


def toolchain_file_name(name: str, platform: str) -> str:
    """File name searched for toolchain ``name``: ``name.exe`` on Windows, ``name`` on POSIX."""
    return f"{name}.exe" if require_platform(platform) == "windows" else name


def search_candidate_names(name: str, platform: str) -> tuple[str, ...]:
    """The only file names the PATH search may accept. No PATHEXT expansion."""
    return (toolchain_file_name(name, platform),)


def accepts_search_candidate(filename: str, name: str, platform: str) -> bool:
    """True when directory entry ``filename`` is the one acceptable candidate for ``name``."""
    wanted = toolchain_file_name(name, platform)
    if platform == "windows":
        return filename.casefold() == wanted.casefold()
    return filename == wanted


def not_found_reason(name: str, platform: str) -> str:
    if require_platform(platform) == "windows":
        return f"{name}.exe not found on PATH (shims such as .bat/.cmd are not run)"
    return f"{name} not found on PATH"


def _norm(path: str, platform: str) -> str:
    if platform == "windows":
        return ntpath.normcase(ntpath.normpath(path))
    return posixpath.normcase(posixpath.normpath(path))


def _is_absolute(path: str, platform: str) -> bool:
    if platform == "windows":
        drive, rest = ntpath.splitdrive(path)
        return bool(drive) and rest[:1] in ("\\", "/")
    return path.startswith("/")


def _untrustworthy_windows_spelling(entry: str) -> bool:
    flat = entry.replace("/", "\\")
    if flat.startswith(("\\\\?\\", "\\\\.\\")):
        return True
    # A colon anywhere after the drive letter is an NTFS stream or index-allocation spelling
    # (D:\proj::$INDEX_ALLOCATION\bin, D:\proj:\bin) that names the same directory.
    if ":" in flat[2:]:
        return True
    return any(part not in (".", "..") and part.endswith((".", " ")) for part in flat.split("\\"))


def _within(norm_path: str, norm_root: str, sep: str) -> bool:
    root = norm_root if norm_root.endswith(sep) else norm_root + sep
    return norm_path == norm_root or norm_path.startswith(root)


def filter_path_entries(
    entries: Iterable[str],
    *,
    project_root: str,
    runtime_cwd: str,
    excluded_prefixes: Iterable[str],
    platform: str = "windows",
) -> list[str]:
    """Drop PATH entries the toolchain search must never use (B3). Returns the survivors in order.

    Dropped: empty, ``.``, non-absolute entries; the project folder and everything under it;
    the runtime's current directory (the directory itself); every directory at or under each of
    ``excluded_prefixes`` (``sys.prefix``, ``sys.exec_prefix``, the Sonder install). Callers pass
    real paths; this function does not touch the file system.

    **This compares spellings only.** L7 must resolve every entry (and the project root, cwd and
    prefixes) to its real path (``os.path.realpath`` / ``GetFinalPathNameByHandle``) *before*
    calling this, so junctions, symlinks and 8.3 names cannot hide an excluded directory. On
    Windows, entries that use the Win32 device namespaces (the ``//?/`` and ``//./`` prefixes in
    either slash style), or that have a component ending in a dot or a space (Win32 strips
    those, so ``D:/proj./bin`` names ``D:/proj/bin``), are dropped outright because their
    spelling cannot be trusted.
    """
    require_platform(platform)
    sep = "\\" if platform == "windows" else "/"
    project = _norm(project_root, platform)
    cwd = _norm(runtime_cwd, platform)
    prefixes = [_norm(p, platform) for p in excluded_prefixes if p]
    kept: list[str] = []
    for entry in entries:
        if not entry or entry == "." or not _is_absolute(entry, platform):
            continue
        if platform == "windows" and _untrustworthy_windows_spelling(entry):
            continue
        norm = _norm(entry, platform)
        if _within(norm, project, sep) or norm == cwd or any(_within(norm, p, sep) for p in prefixes):
            continue
        kept.append(entry)
    return kept


def _quote_one(arg: str) -> str:
    if arg and not any(ch in arg for ch in ' \t\n\v"'):
        return arg
    out = ['"']
    backslashes = 0
    for ch in arg:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            out.append("\\" * (backslashes * 2 + 1) + '"')
            backslashes = 0
        else:
            out.append("\\" * backslashes + ch)
            backslashes = 0
    out.append("\\" * (backslashes * 2) + '"')
    return "".join(out)


def msvcrt_quote(argv: Iterable[str]) -> str:
    """Quote ``argv`` into one command line that MSVCRT / ``CommandLineToArgvW`` parses back exactly.

    Reference for the Windows launchers (no ``cmd.exe`` is involved, so ``& | ^ %`` need no
    escaping). Raises ``ValueError`` for an argument containing NUL.

    **``argv[0]`` limit (L7 / L16 / L17 must keep it):** ``CommandLineToArgvW`` and the MSVCRT
    startup code parse the first token without backslash escapes (it ends at the next ``"`` or,
    unquoted, at whitespace). So ``argv[0]`` is wrapped in plain quotes with no escaping, and an
    ``argv[0]`` that contains ``"``, or that ends in a backslash while containing a space, cannot be
    represented and raises ``ValueError``. Callers pass the resolved absolute executable path as
    ``argv[0]`` (and as the application name), which validated project paths never make ambiguous.
    """
    parts: list[str] = []
    for index, arg in enumerate(argv):
        if "\0" in arg:
            raise ValueError("argument contains NUL")
        parts.append(_quote_argv0(arg) if index == 0 else _quote_one(arg))
    return " ".join(parts)


def _quote_argv0(arg: str) -> str:
    """``argv[0]`` is parsed WITHOUT backslash escapes: quote it plain, refuse what cannot round-trip."""
    if '"' in arg:
        raise ValueError('argv[0] must not contain a double quote')
    needs_quotes = arg == "" or any(ch in arg for ch in " \t\n\v")
    if needs_quotes and arg.endswith("\\") and " " in arg:
        raise ValueError("argv[0] must not end in a backslash when it contains a space")
    return f'"{arg}"' if needs_quotes else arg
