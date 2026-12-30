"""Signed engine distribution and update manager (SPEC-4).

This module owns the update domain: the durable update plan state
machine, bundle manifests, adversarial-safe archive extraction, staged
installation into versioned release directories, atomic activation, and
rollback — all integrated with the SPEC-2 gates (maintenance locks,
verified backup, drain, migration, health checks).

Trust model: release metadata verification uses The Update Framework
client (python-tuf) when installed; the offline hash-only path exists for
development and air-gapped bootstrap and must be explicitly enabled with
``SONDER_UPDATE_ALLOW_UNSIGNED=1`` — production channels require TUF
(R-M1).  No custom signature parsing is implemented here.

Nothing in this module ever overwrites the active release in place
(R-M8) and the active-release pointer changes atomically (R-M10).
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import math
import os
import platform as _platform
import shutil
import sqlite3
import stat
import sys
import tarfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import sonder_runtime.adapters.persistence.migrations as sonder_migrations
from sonder_runtime.adapters.confined_read import ConfinedReadRefused, PinnedDirectory
from sonder_runtime.adapters.filesystem.links import is_link_or_junction
from sonder_runtime.adapters.security_eval import repo_reader as _repo_reader
from sonder_runtime.application.security.bounded_archives import (
    TarMetadataLimitError,
    open_bounded,
)
import sonder_runtime.platform.version as sonder_version

MANIFEST_SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# State machine (SPEC-4 section 7) — pure data, validated transitions.
# ---------------------------------------------------------------------------

STATES = (
    "planned", "checking", "available", "downloading", "verified", "staged",
    "preflight", "backing_up", "draining", "installing", "migrating",
    "health_check", "committed", "rolling_back", "rolled_back", "blocked",
    "failed", "cancelled",
)

TRANSITIONS: dict[str, frozenset[str]] = {
    "planned": frozenset({"checking", "cancelled"}),
    "checking": frozenset({"available", "blocked"}),
    "available": frozenset({"downloading", "cancelled"}),
    # Every pre-activation phase can fail terminally: an exception while
    # verifying, staging or preflighting must never strand the plan in a
    # non-terminal state that blocks a retry of the same bundle.
    "downloading": frozenset({"verified", "failed", "cancelled"}),
    "verified": frozenset({"staged", "failed", "cancelled"}),
    "staged": frozenset({"preflight", "failed", "cancelled"}),
    "preflight": frozenset({"blocked", "backing_up", "failed"}),
    "backing_up": frozenset({"draining", "failed"}),
    "draining": frozenset({"installing", "failed"}),
    "installing": frozenset({"migrating", "rolling_back"}),
    "migrating": frozenset({"health_check", "rolling_back"}),
    "health_check": frozenset({"committed", "rolling_back"}),
    "rolling_back": frozenset({"rolled_back", "failed"}),
    "committed": frozenset(),
    "rolled_back": frozenset(),
    "blocked": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

TERMINAL_STATES = frozenset(
    {"committed", "rolled_back", "blocked", "failed", "cancelled"}
)
# Cancellation is allowed only before drain/install begins (SPEC-4 §7).
CANCELLABLE_STATES = frozenset(
    {"planned", "available", "downloading", "verified", "staged"}
)


class UpdateError(RuntimeError):
    pass


class InvalidUpdateTransition(UpdateError):
    def __init__(self, current: str, requested: str) -> None:
        super().__init__(f"update may not move {current} -> {requested}")
        self.current = current
        self.requested = requested


class ConcurrencyConflict(UpdateError):
    pass


class TrustError(UpdateError):
    pass


class CompatibilityError(UpdateError):
    pass


class ExtractionError(UpdateError):
    pass


def validate_transition(current: str, requested: str) -> None:
    if current not in TRANSITIONS:
        raise InvalidUpdateTransition(current, requested)
    if requested not in TRANSITIONS[current]:
        raise InvalidUpdateTransition(current, requested)


# ---------------------------------------------------------------------------
# Platform identity
# ---------------------------------------------------------------------------

def current_platform() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform in ("win32", "cygwin"):
        return "windows"
    return sys.platform


def current_architecture() -> str:
    machine = _platform.machine().lower()
    return {
        "amd64": "x86_64", "x86_64": "x86_64",
        "aarch64": "arm64", "arm64": "arm64",
    }.get(machine, machine)


# ---------------------------------------------------------------------------
# Bundle manifest (SPEC-4 section 4)
# ---------------------------------------------------------------------------

_REQUIRED_MANIFEST_KEYS = (
    "schema_version", "bundle_id", "version", "commit_sha", "channel",
    "platform", "architecture", "package_format", "runtime",
    "state_schema", "resources", "entrypoints", "health_checks",
    "rollback", "files",
)


@dataclass(frozen=True)
class BundleManifest:
    raw: dict

    @classmethod
    def from_dict(cls, raw: dict) -> "BundleManifest":
        if not isinstance(raw, dict):
            raise UpdateError("manifest must be a JSON object")
        missing = [k for k in _REQUIRED_MANIFEST_KEYS if k not in raw]
        if missing:
            raise UpdateError(f"manifest missing keys: {missing}")
        if raw["schema_version"] != MANIFEST_SCHEMA_VERSION:
            raise UpdateError(
                f"unsupported manifest schema_version {raw['schema_version']!r}"
            )
        files = raw["files"]
        if not isinstance(files, list) or not files:
            raise UpdateError("manifest lists no files")
        for entry in files:
            if not isinstance(entry, dict) or not all(
                k in entry for k in ("path", "length", "sha256")
            ):
                raise UpdateError(f"invalid manifest file entry: {entry!r}")
            member = Path(entry["path"])
            if member.is_absolute() or ".." in member.parts:
                raise UpdateError(
                    f"manifest path escapes bundle: {entry['path']!r}"
                )
        rollback = raw["rollback"]
        if not isinstance(rollback, dict):
            raise UpdateError("manifest rollback policy must be an object")
        if (
            "code_rollback_supported" in rollback
            and not isinstance(rollback["code_rollback_supported"], bool)
        ):
            raise UpdateError("manifest rollback.code_rollback_supported must be a boolean")
        return cls(raw=raw)

    @classmethod
    def load(cls, path: str | os.PathLike) -> "BundleManifest":
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UpdateError(f"cannot read manifest {path}: {exc}") from None
        return cls.from_dict(raw)

    def __getitem__(self, key):
        return self.raw[key]

    def get(self, key, default=None):
        return self.raw.get(key, default)

    def sha256(self) -> str:
        canonical = json.dumps(self.raw, sort_keys=True).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def verify_tree(self, root: str | os.PathLike) -> list[str]:
        """Verify the tree holds exactly the manifest's files.

        Every listed file must be a regular file with the declared length,
        hash and (on POSIX, where exec bits exist) mode, and the tree must
        hold nothing else: an unlisted file, link or other non-directory
        entry is a problem, because anything in a staged release is
        importable by the code that runs from it.
        """
        problems: list[str] = []
        base = Path(root)
        if os.path.lexists(base) and is_link_or_junction(base):
            problems.append("staging root is a link")
            return problems
        listed: set[str] = set()
        for entry in self.raw["files"]:
            listed.add(PurePath(entry["path"]).as_posix())
            member = base / entry["path"]
            if os.path.lexists(member) and is_link_or_junction(member):
                problems.append(f"not a regular file {entry['path']}")
                continue
            try:
                info = member.lstat()
            except OSError:
                problems.append(f"missing file {entry['path']}")
                continue
            if not stat.S_ISREG(info.st_mode):
                problems.append(f"not a regular file {entry['path']}")
                continue
            size = info.st_size
            if size != entry["length"]:
                problems.append(
                    f"length mismatch {entry['path']}: {size} != {entry['length']}"
                )
                continue
            if _sha256_file(member) != entry["sha256"]:
                problems.append(f"hash mismatch {entry['path']}")
                continue
            mode_problem = _mode_problem(entry, info.st_mode)
            if mode_problem:
                problems.append(mode_problem)
        problems.extend(_unlisted_entries(base, listed))
        return problems


def _mode_problem(entry: dict, st_mode: int) -> str | None:
    """Compare a file's mode with the manifest's declared ``mode``.

    Bundles carry one bit of mode information (executable or not, as
    ``0755``/``0644``) and extraction writes exactly that, so the owner exec
    bit and the setuid/setgid/sticky bits must match.  Windows has no exec
    bits in ``st_mode``, so only the declaration's syntax is checked there.
    Manifests that predate the field carry no ``mode`` and are not judged.
    """
    declared = entry.get("mode")
    if declared is None:
        return None
    if (
        not isinstance(declared, str)
        or not 3 <= len(declared) <= 4
        or any(char not in "01234567" for char in declared)
    ):
        return f"invalid mode {declared!r} for {entry['path']}"
    if os.name != "posix":
        return None
    wanted = int(declared, 8)
    actual = stat.S_IMODE(st_mode)
    if (actual & 0o100) != (wanted & 0o100) or (actual & 0o7000) != (wanted & 0o7000):
        return f"mode mismatch {entry['path']}: {actual:04o} != {declared}"
    return None


def _unlisted_entries(base: Path, listed: set[str]) -> list[str]:
    """Every non-directory entry under ``base`` the manifest does not list.

    Directory links (symlinks, NTFS junctions) are reported and never
    descended.  A directory that cannot be read is a problem too: a walk
    that silently skipped it would report a clean tree it never inspected.
    """
    problems: list[str] = []
    if not base.is_dir():
        return problems

    def _unreadable(error: OSError) -> None:
        problems.append(f"cannot inspect {error.filename}: {type(error).__name__}")

    for dirpath, dirnames, filenames in os.walk(base, onerror=_unreadable):
        here = Path(dirpath)
        for name in list(dirnames):
            candidate = here / name
            if is_link_or_junction(candidate):
                dirnames.remove(name)
                problems.append(
                    f"unlisted link {candidate.relative_to(base).as_posix()}"
                )
        for name in filenames:
            relative = (here / name).relative_to(base).as_posix()
            if relative not in listed:
                problems.append(f"unlisted file {relative}")
    return problems


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


DEFAULT_BUNDLE_EXCLUDES = (
    ".git", "__pycache__", "venv", ".pytest_cache", "node_modules",
    "memory.db", "*.db", "*.db-wal", "*.db-shm", "sonder-personal-lora",
    "combined_personal.jsonl",
)


def build_bundle(
    source_dir: str | os.PathLike,
    output_dir: str | os.PathLike,
    *,
    version: str | None = None,
    channel: str = "stable",
    platform_name: str | None = None,
    architecture: str | None = None,
    health_checks: list | None = None,
    minimum_compatible_previous_version: str = "",
    code_rollback_supported: bool = True,
    requires_state_restore_below: str = "",
    excludes: tuple[str, ...] = DEFAULT_BUNDLE_EXCLUDES,
) -> dict:
    """Build a release bundle: tar.gz archive + manifest (SPEC-4 WP3).

    Returns {"archive": path, "manifest": path, "manifest_sha256": ...}.
    """
    import fnmatch

    source = Path(source_dir).resolve()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    build = sonder_version.build_info()
    version = version or build.version
    plat = platform_name or current_platform()
    arch = architecture or current_architecture()

    def excluded(rel: Path) -> bool:
        for part in rel.parts:
            for pattern in excludes:
                if fnmatch.fnmatch(part, pattern):
                    return True
        return False

    files = []
    members: list[Path] = []
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(source)
        if excluded(rel):
            continue
        files.append(
            {
                "path": str(rel),
                "length": path.stat().st_size,
                "sha256": _sha256_file(path),
                "mode": "0755" if os.access(path, os.X_OK) else "0644",
            }
        )
        members.append(rel)
    if not files:
        raise UpdateError(f"no files to bundle under {source}")

    archive_name = f"sonder-engine-{version}.tar.gz"
    archive_path = out / archive_name
    with tarfile.open(archive_path, "w:gz") as tar:
        for rel in members:
            tar.add(source / rel, arcname=str(rel), recursive=False)

    schema_targets = {
        store: len(sonder_migrations.discover_migrations(store))
        for store in sonder_migrations.STORE_NAMES
    }
    manifest_raw = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "bundle_id": f"sonder-engine-{version}-{plat}-{arch}",
        "version": version,
        "commit_sha": build.commit_sha,
        "channel": channel,
        "platform": plat,
        "architecture": arch,
        "package_format": "tar.gz",
        "minimum_os": "",
        "runtime": {
            "kind": "venv",
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        },
        "state_schema": {
            **{f"{store}_min": 0 for store in schema_targets},
            **{f"{store}_target": count for store, count in schema_targets.items()},
        },
        "ollama": {"minimum_version": "", "required": True},
        "resources": {
            "download_bytes": archive_path.stat().st_size,
            "installed_bytes": sum(f["length"] for f in files),
            "minimum_free_bytes": sum(f["length"] for f in files) * 3,
        },
        "entrypoints": {
            "service": "sonder_runtime",
            "updater_helper": "sonder_runtime",
        },
        "health_checks": health_checks
        if health_checks is not None
        else [
            {
                "kind": "command",
                "argv": [
                    "{python}", "-m", "sonder_runtime", "status", "--json"
                ],
                "timeout_seconds": 60,
            }
        ],
        "rollback": {
            "code_rollback_supported": bool(code_rollback_supported),
            "minimum_compatible_previous_version":
                minimum_compatible_previous_version,
            "requires_state_restore_below": requires_state_restore_below,
        },
        "archive": {
            "name": archive_name,
            "length": archive_path.stat().st_size,
            "sha256": _sha256_file(archive_path),
        },
        "files": files,
    }
    manifest = BundleManifest.from_dict(manifest_raw)
    manifest_path = out / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_raw, indent=2, sort_keys=True), encoding="utf-8"
    )
    return {
        "archive": str(archive_path),
        "manifest": str(manifest_path),
        "manifest_sha256": manifest.sha256(),
    }


# ---------------------------------------------------------------------------
# Adversarially-safe extraction (SPEC-4 section 9)
# ---------------------------------------------------------------------------

def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _reject_nonpublic_source_fallback(url: str) -> None:
    """Minimal public-host check used only when web_tools cannot be imported.

    web_tools is stdlib-only and normally importable; this fail-closed
    fallback keeps loopback/private update origins refused even if it is not.
    """
    import ipaddress
    import socket
    import urllib.parse

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise TrustError("update source must be an http(s) URL")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        raise TrustError("update source host is not public")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise TrustError("update source has an invalid port") from None
    try:
        candidates = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise TrustError(
                "update source host could not be resolved"
            ) from None
        candidates = [
            ipaddress.ip_address(str(row[4][0]).split("%", 1)[0])
            for row in rows
            if row[4]
        ]
    for ip in candidates or []:
        mapped = getattr(ip, "ipv4_mapped", None) or ip
        if not (
            mapped.is_global and not mapped.is_private and not mapped.is_loopback
            and not mapped.is_link_local and not mapped.is_reserved
            and not mapped.is_unspecified and not mapped.is_multicast
        ):
            raise TrustError("update source resolves to a non-public address")


def _assert_public_update_source(url: str):
    """SSRF hardening (V2): refuse non-public/loopback update origins.

    The update download URL is routed through the same public-address
    validation web_tools uses for the agent's fetch path. Returns the tuple
    of pre-validated pinned addresses (for the pinned opener) or ``None`` when
    validation is skipped. An operator running an internal or air-gapped
    mirror on a private address can opt out with
    ``SONDER_UPDATE_ALLOW_INSECURE_SOURCE=1`` (mirroring the unsigned-bundle
    escape hatch); the default fails closed. Downloaded bytes remain
    length+SHA-256+TUF gated regardless.
    """
    if _env_flag("SONDER_UPDATE_ALLOW_INSECURE_SOURCE"):
        return None
    try:
        import web_tools
    except Exception:
        web_tools = None
    if web_tools is not None:
        try:
            _parsed, addresses = web_tools._validated_public_target(url)
        except ValueError as exc:
            raise TrustError(
                f"refusing update download from non-public source: {exc}"
            ) from None
        return addresses
    _reject_nonpublic_source_fallback(url)
    return None


def _default_opener(u, h):
    """Open an update download URL after public-address validation/pinning.

    Reuses web_tools' resolve-once-then-pin approach so the update fetch is
    not a blind-SSRF primitive against internal hosts. When pinning is
    unavailable (``addresses is None``), fails closed unless the operator
    explicitly enabled ``SONDER_UPDATE_ALLOW_INSECURE_SOURCE=1``, in which
    case redirects are still disabled.
    """
    import urllib.request

    addresses = _assert_public_update_source(u)
    req = urllib.request.Request(u, headers=h)
    if addresses:
        # Once we hold pinned addresses the pinned open is the ONLY open.
        import web_tools

        req._sonder_addresses = addresses
        return web_tools._urlopen(req, timeout=120)
    if not _env_flag("SONDER_UPDATE_ALLOW_INSECURE_SOURCE"):
        raise TrustError("refusing unpinned update download without public address pinning")

    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise TrustError("refusing redirect on unpinned update download")

    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=120)


def _redact_url(url: str) -> str:
    """Drop URL credentials, path segments, query strings, and fragments before error reporting."""
    import urllib.parse

    try:
        parsed = urllib.parse.urlsplit(str(url))
        host = parsed.hostname or ""
        port = parsed.port
        scheme = parsed.scheme
        path = parsed.path
    except ValueError:
        return "<invalid-url>"
    if not scheme or not host:
        return "<invalid-url>"
    host_display = f"[{host}]" if ":" in host else host
    netloc = f"{host_display}:{port}" if port is not None else host_display
    if path and path != "/":
        redacted_path = "/<redacted-path>"
    elif path == "/":
        redacted_path = "/"
    else:
        redacted_path = ""
    return f"{scheme}://{netloc}{redacted_path}"


_STAGING_SUBDIR = ".sonder-update-staging"
_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_DELETE = 0x00010000
_WIN_OPEN_EXISTING = 3
_WIN_CREATE_NEW = 1
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_FILE_SHARE_READ = 0x00000001
_WIN_FILE_BEGIN = 0
_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_FILE_RENAME_INFO_CLASS = 3
_WIN_FILE_RENAME_INFO_EX_CLASS = 22
_WIN_FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x00000001
_WIN_FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x00000002
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_ERROR_NOT_SUPPORTED = 50
_WIN_ERROR_FILE_NOT_FOUND = 2
_WIN_ERROR_PATH_NOT_FOUND = 3
_WIN_ERROR_ALREADY_EXISTS = 183
_WIN_ERROR_FILE_EXISTS = 80


@dataclass(frozen=True, slots=True)
class _HandleStat:
    """Stat-like snapshot read directly from an open Win32 handle."""

    st_mode: int
    st_dev: int
    st_ino: int
    st_nlink: int
    st_size: int
    st_file_attributes: int


def _strip_win_extended_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _win32_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = (ctypes.c_void_p,)
    k32.CloseHandle.restype = ctypes.c_int
    k32.GetFileInformationByHandle.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    k32.GetFileInformationByHandle.restype = ctypes.c_int
    k32.GetFinalPathNameByHandleW.argtypes = (
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
    )
    k32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
    k32.SetFilePointerEx.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.c_uint32,
    )
    k32.SetFilePointerEx.restype = ctypes.c_int
    k32.ReadFile.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    )
    k32.ReadFile.restype = ctypes.c_int
    k32.SetFileInformationByHandle.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    k32.SetFileInformationByHandle.restype = ctypes.c_int
    k32.GetCurrentProcess.argtypes = ()
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.LocalFree.argtypes = (ctypes.c_void_p,)
    k32.LocalFree.restype = ctypes.c_void_p
    return k32


class _WinByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTimeLow", ctypes.c_uint32),
        ("ftCreationTimeHigh", ctypes.c_uint32),
        ("ftLastAccessTimeLow", ctypes.c_uint32),
        ("ftLastAccessTimeHigh", ctypes.c_uint32),
        ("ftLastWriteTimeLow", ctypes.c_uint32),
        ("ftLastWriteTimeHigh", ctypes.c_uint32),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


def _win32_current_user_sid() -> str | None:
    """Return the current process user SID string for restrictive staging DACLs."""
    try:
        k32 = _win32_kernel32()
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        adv.OpenProcessToken.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))
        adv.OpenProcessToken.restype = ctypes.c_int
        adv.GetTokenInformation.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        )
        adv.GetTokenInformation.restype = ctypes.c_int
        adv.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p))
        adv.ConvertSidToStringSidW.restype = ctypes.c_int
        token = ctypes.c_void_p()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            return None
        try:
            needed = ctypes.c_uint32(0)
            adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return None
            buf = ctypes.create_string_buffer(needed.value)
            if not adv.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
                return None
            sid_ptr = ctypes.c_void_p.from_buffer_copy(buf.raw[: ctypes.sizeof(ctypes.c_void_p)])
            str_sid = ctypes.c_wchar_p()
            if not adv.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid)):
                return None
            try:
                return str_sid.value
            finally:
                k32.LocalFree(str_sid)
        finally:
            k32.CloseHandle(token)
    except (OSError, AttributeError, ValueError):
        return None


def _win32_mark_handle_delete_on_close(handle: int) -> bool:
    """Mark an exclusively locked Win32 handle for deletion via FileDispositionInfo."""
    import struct as _struct

    k32 = _win32_kernel32()
    buf = ctypes.create_string_buffer(_struct.pack("<B", 1))
    # FileDispositionInfo = 4
    return bool(k32.SetFileInformationByHandle(handle, 4, buf, 1))


def _apply_restrictive_staging_acl(staging_dir: str) -> None:
    """Restrict updater staging directory permissions to owner/SYSTEM/Administrators (fail-closed)."""
    if os.name != "nt":
        os.chmod(staging_dir, 0o700)
        return
    sid = _win32_current_user_sid()
    if not sid:
        raise UpdateError("cannot resolve current user SID for updater staging ACL")
    sddl = f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{sid})"
    try:
        k32 = _win32_kernel32()
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        )
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
        adv.GetSecurityDescriptorDacl.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_int),
        )
        adv.GetSecurityDescriptorDacl.restype = ctypes.c_int
        adv.SetNamedSecurityInfoW.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        adv.SetNamedSecurityInfoW.restype = ctypes.c_uint32
        sd = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            raise UpdateError(f"cannot build updater staging security descriptor: winerror={ctypes.get_last_error()}")
        try:
            present = ctypes.c_int(0)
            defaulted = ctypes.c_int(0)
            dacl = ctypes.c_void_p()
            if not adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
                raise UpdateError(f"cannot extract updater staging DACL: winerror={ctypes.get_last_error()}")
            if not present.value:
                raise UpdateError("updater staging DACL missing")
            # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION = 0x80000004
            rc = int(adv.SetNamedSecurityInfoW(staging_dir, 1, 0x80000004, None, None, dacl, None))
            if rc != 0:
                raise UpdateError(f"cannot apply restrictive updater staging ACL: winerror={rc}")
        finally:
            k32.LocalFree(sd)
    except UpdateError:
        raise
    except (OSError, AttributeError, ValueError) as exc:
        raise UpdateError(f"updater staging ACL enforcement failed: {exc.__class__.__name__}") from None


def _ensure_staging_dir(dest_parent: str, root_real: str, parent_identity: tuple[int, int]) -> tuple[str, tuple[int, int]]:
    """Ensure updater-owned staging subdirectory inside ``dest_parent`` with restrictive ACL."""
    root_pfx = root_real.rstrip(os.sep) + os.sep
    root_pfx_nc = os.path.normcase(root_pfx)
    dest_parent_real = os.path.realpath(dest_parent)
    dest_parent_pfx = dest_parent_real.rstrip(os.sep) + os.sep
    dest_parent_pfx_nc = os.path.normcase(dest_parent_pfx)
    if _is_reparse_or_link(dest_parent):
        raise UpdateError("refusing symlink download parent directory")
    pst = os.lstat(dest_parent)
    if (pst.st_dev, pst.st_ino) != parent_identity:
        raise UpdateError("download parent directory changed before staging")
    staging_norm = os.path.normpath(os.path.join(dest_parent_real, _STAGING_SUBDIR))
    if not staging_norm.startswith(dest_parent_pfx) or not os.path.normcase(staging_norm).startswith(dest_parent_pfx_nc):
        raise UpdateError("update staging directory escapes parent directory")
    if os.path.lexists(staging_norm):
        if _is_reparse_or_link(staging_norm):
            raise UpdateError("refusing symlink or reparse update staging directory")
        sst = os.lstat(staging_norm)
        if not stat.S_ISDIR(sst.st_mode):
            raise UpdateError("update staging path is not a directory")
    else:
        os.mkdir(staging_norm, 0o700)
        if _is_reparse_or_link(staging_norm):
            raise UpdateError("refusing symlink or reparse update staging directory")
    staging_real = os.path.realpath(staging_norm)
    if (
        not staging_real.startswith(dest_parent_pfx)
        or not os.path.normcase(staging_real).startswith(dest_parent_pfx_nc)
        or not staging_real.startswith(root_pfx)
        or not os.path.normcase(staging_real).startswith(root_pfx_nc)
    ):
        raise UpdateError("update staging directory escapes allowed directory")
    sst_pre_acl = os.lstat(staging_real)
    if _is_reparse_or_link(staging_real) or not stat.S_ISDIR(sst_pre_acl.st_mode):
        raise UpdateError("refusing unsafe update staging directory")
    _apply_restrictive_staging_acl(staging_real)
    sst_final = os.lstat(staging_real)
    if (
        _is_reparse_or_link(staging_real)
        or not stat.S_ISDIR(sst_final.st_mode)
        or (sst_final.st_dev, sst_final.st_ino) != (sst_pre_acl.st_dev, sst_pre_acl.st_ino)
    ):
        raise UpdateError("refusing unsafe update staging directory")
    return staging_real, (sst_final.st_dev, sst_final.st_ino)


def _win32_handle_final_path(k32, handle: int) -> str:
    buf = ctypes.create_unicode_buffer(1024)
    n = k32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
    if n == 0 or n >= len(buf):
        raise UpdateError("cannot resolve final path for open staging handle")
    return _strip_win_extended_prefix(buf.value)


def _win32_inspect_handle(k32, handle: int, label: str, *, confined_dir: str | None = None) -> _HandleStat:
    info = _WinByHandleFileInformation()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise UpdateError(f"cannot inspect handle for {label}")
    attrs = int(info.dwFileAttributes)
    if attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT:
        raise UpdateError(f"refusing symlink or reparse {label}")
    if attrs & _WIN_FILE_ATTRIBUTE_DIRECTORY:
        raise UpdateError(f"refusing directory {label}")
    links = int(info.nNumberOfLinks)
    if links != 1:
        raise UpdateError(f"refusing hard-linked or irregular {label}")
    final_path = _win32_handle_final_path(k32, handle)
    if confined_dir is not None:
        pfx = os.path.realpath(confined_dir).rstrip(os.sep) + os.sep
        final_norm = os.path.normpath(final_path)
        if not os.path.normcase(final_norm).startswith(os.path.normcase(pfx)):
            raise UpdateError(f"{label} resolves outside staging directory")
    size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
    ino = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    return _HandleStat(
        st_mode=stat.S_IFREG | 0o600,
        st_dev=int(info.dwVolumeSerialNumber),
        st_ino=ino,
        st_nlink=links,
        st_size=size,
        st_file_attributes=attrs,
    )


def _win32_open_no_reparse(
    path: str,
    *,
    desired_access: int,
    share_mode: int,
    creation_disposition: int,
    label: str,
    confined_dir: str | None = None,
) -> tuple[int, _HandleStat]:
    """Open a regular single-link file without following reparse points (Win32 atomic open)."""
    k32 = _win32_kernel32()
    handle = k32.CreateFileW(
        path,
        desired_access,
        share_mode,
        None,
        creation_disposition,
        _WIN_FILE_FLAG_OPEN_REPARSE_POINT | _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not handle or handle == _WIN_INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        raise UpdateError(f"cannot safely open {label}: winerror={err}")
    try:
        hst = _win32_inspect_handle(k32, handle, label, confined_dir=confined_dir)
        return int(handle), hst
    except BaseException:
        k32.CloseHandle(handle)
        raise


def _win32_sha256_handle(handle: int) -> tuple[str, int]:
    """Stream-hash SHA-256 directly through an already-opened locked Win32 handle."""
    k32 = _win32_kernel32()
    new_pos = ctypes.c_int64(0)
    if not k32.SetFilePointerEx(handle, 0, ctypes.byref(new_pos), _WIN_FILE_BEGIN):
        raise UpdateError("cannot rewind staging handle for verification")
    digest = hashlib.sha256()
    buf_size = 1 << 20
    buf = ctypes.create_string_buffer(buf_size)
    read_count = ctypes.c_uint32(0)
    total = 0
    while True:
        if not k32.ReadFile(handle, buf, buf_size, ctypes.byref(read_count), None):
            raise UpdateError(f"cannot read staging handle: winerror={ctypes.get_last_error()}")
        n = int(read_count.value)
        if n == 0:
            break
        digest.update(buf.raw[:n])
        total += n
    return digest.hexdigest(), total


def _win32_rename_pinned_handle(handle: int, dst_path: str) -> None:
    """Rename an open handle atomically while keeping its exclusive lock held."""
    import struct as _struct

    k32 = _win32_kernel32()
    name_bytes = dst_path.encode("utf-16-le")
    name_len = len(name_bytes)
    # Try FileRenameInfoEx (POSIX replace semantics) first, then FileRenameInfo.
    for info_class, flags_or_replace in (
        (_WIN_FILE_RENAME_INFO_EX_CLASS, _WIN_FILE_RENAME_FLAG_REPLACE_IF_EXISTS | _WIN_FILE_RENAME_FLAG_POSIX_SEMANTICS),
        (_WIN_FILE_RENAME_INFO_CLASS, 1),
    ):
        # x64 layout: 4-byte flags/ReplaceIfExists + 4-byte pad + 8-byte RootDirectory + 4-byte FileNameLength + UTF-16LE name
        payload_len = 20 + name_len + 2
        buf = ctypes.create_string_buffer(payload_len)
        _struct.pack_into("<I4xQI", buf, 0, flags_or_replace, 0, name_len)
        ctypes.memmove(ctypes.addressof(buf) + 20, name_bytes, name_len)
        if k32.SetFileInformationByHandle(handle, info_class, buf, payload_len):
            return
        err = ctypes.get_last_error()
        if info_class == _WIN_FILE_RENAME_INFO_EX_CLASS and err in (
            _WIN_ERROR_INVALID_PARAMETER,
            _WIN_ERROR_NOT_SUPPORTED,
        ):
            continue
        raise UpdateError(f"handle-pinned publish rename failed: winerror={err}")


def _is_reparse_or_link(path: str) -> bool:
    """Return True if ``path`` is a symlink, junction, or Windows reparse point."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if is_link_or_junction(path):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return bool(
        stat.S_ISLNK(st.st_mode)
        or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    )


def _open_staging_flags(base_flags: int) -> int:
    return (
        base_flags
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )


def _verify_single_link_regular(st: os.stat_result, label: str) -> None:
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise UpdateError(f"refusing hard-linked or irregular {label}")


def _safe_unlink_if_same(path: str, expected_st: os.stat_result) -> None:
    try:
        current = os.lstat(path)
    except OSError:
        return
    if (current.st_dev, current.st_ino) == (expected_st.st_dev, expected_st.st_ino):
        try:
            os.unlink(path)
        except OSError:
            pass


def _sha256_fd(fd: int) -> str:
    """Stream-hash an already-opened, identity-verified descriptor without reopening by path."""
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _open_existing_single_link_read(
    path: str, label: str, *, confined_dir: str | None = None
) -> tuple[int, os.stat_result | _HandleStat]:
    if os.name == "nt":
        import msvcrt

        k32 = _win32_kernel32()
        handle, hst = _win32_open_no_reparse(
            path,
            desired_access=_WIN_GENERIC_READ,
            share_mode=_WIN_FILE_SHARE_READ,
            creation_disposition=_WIN_OPEN_EXISTING,
            label=label,
            confined_dir=confined_dir,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            k32.CloseHandle(handle)
            raise UpdateError(f"cannot bind handle for {label}: {exc.__class__.__name__}") from None
        return fd, hst
    if _is_reparse_or_link(path):
        raise UpdateError(f"refusing symlink {label}")
    flags = _open_staging_flags(os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UpdateError(f"cannot safely open {label}: {exc.__class__.__name__}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            _safe_unlink_if_same(path, st)
            raise UpdateError(f"refusing hard-linked or irregular {label}")
        return fd, st
    except UpdateError:
        raise
    except OSError as exc:
        os.close(fd)
        raise UpdateError(f"cannot stat {label}: {exc.__class__.__name__}") from None


def _open_existing_single_link_append(
    path: str, label: str, *, confined_dir: str | None = None
) -> tuple[int, os.stat_result | _HandleStat]:
    if os.name == "nt":
        import msvcrt

        k32 = _win32_kernel32()
        # FILE_APPEND_DATA (0x4) | SYNCHRONIZE (0x100000) | FILE_READ_ATTRIBUTES (0x80)
        handle, hst = _win32_open_no_reparse(
            path,
            desired_access=0x00000004 | 0x00100000 | 0x00000080,
            share_mode=0,
            creation_disposition=_WIN_OPEN_EXISTING,
            label=label,
            confined_dir=confined_dir,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            k32.CloseHandle(handle)
            raise UpdateError(f"cannot bind handle for {label} resume: {exc.__class__.__name__}") from None
        return fd, hst
    if _is_reparse_or_link(path):
        raise UpdateError(f"refusing symlink {label}")
    flags = _open_staging_flags(os.O_WRONLY | os.O_APPEND)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UpdateError(f"cannot safely open {label} for resume: {exc.__class__.__name__}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            os.close(fd)
            _safe_unlink_if_same(path, st)
            raise UpdateError(f"refusing hard-linked or irregular {label}")
        return fd, st
    except UpdateError:
        raise
    except OSError as exc:
        os.close(fd)
        raise UpdateError(f"cannot stat {label}: {exc.__class__.__name__}") from None


def _open_exclusive_new_file(
    path: str, label: str, *, confined_dir: str | None = None
) -> tuple[int, os.stat_result | _HandleStat]:
    if os.path.lexists(path):
        if _is_reparse_or_link(path):
            raise UpdateError(f"refusing symlink {label}")
        st_existing = os.lstat(path)
        if not stat.S_ISREG(st_existing.st_mode) or st_existing.st_nlink != 1:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise UpdateError(f"refusing hard-linked or irregular {label}")
        os.unlink(path)
    if os.name == "nt":
        import msvcrt

        k32 = _win32_kernel32()
        handle, hst = _win32_open_no_reparse(
            path,
            desired_access=_WIN_GENERIC_WRITE | _WIN_GENERIC_READ,
            share_mode=0,
            creation_disposition=_WIN_CREATE_NEW,
            label=label,
            confined_dir=confined_dir,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            k32.CloseHandle(handle)
            try:
                os.unlink(path)
            except OSError:
                pass
            raise UpdateError(f"cannot bind handle for {label}: {exc.__class__.__name__}") from None
        return fd, hst
    flags = _open_staging_flags(os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise UpdateError(f"cannot exclusively create {label}: {exc.__class__.__name__}") from None
    try:
        st = os.fstat(fd)
        _verify_single_link_regular(st, label)
        return fd, st
    except BaseException:
        os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _read_validator_sidecar(path: str, *, confined_dir: str) -> dict:
    """Bound both the initial size and the bytes read if the file grows."""
    fd, st = _open_existing_single_link_read(
        path, "validator sidecar", confined_dir=confined_dir
    )
    try:
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            if st.st_size > 65_536:
                raise UpdateError("validator sidecar exceeds inspection limit")
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            raise UpdateError("validator sidecar exceeds inspection limit")
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    return parsed if isinstance(parsed, dict) else {}


def _atomic_write_sidecar(
    sidecar_path: str,
    payload: dict[str, str],
    *,
    parent_identity: tuple[int, int] | None = None,
) -> None:
    if os.path.lexists(sidecar_path):
        if _is_reparse_or_link(sidecar_path):
            raise UpdateError("refusing symlink validator sidecar")
        st_existing = os.lstat(sidecar_path)
        if not stat.S_ISREG(st_existing.st_mode) or st_existing.st_nlink != 1:
            _safe_unlink_if_same(sidecar_path, st_existing)
            raise UpdateError("refusing hard-linked or irregular validator sidecar")
    sidecar_parent = os.path.dirname(sidecar_path)
    tmp_path = f"{sidecar_path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd, _ = _open_exclusive_new_file(tmp_path, "validator sidecar temp file", confined_dir=sidecar_parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as vf:
            vf.write(json.dumps(payload))
            vf.flush()
        if parent_identity is not None:
            if _is_reparse_or_link(sidecar_parent):
                raise UpdateError("validator sidecar parent directory became a symlink")
            pst = os.lstat(sidecar_parent)
            if (pst.st_dev, pst.st_ino) != parent_identity:
                raise UpdateError("validator sidecar parent directory changed")
        os.replace(tmp_path, sidecar_path)
    except BaseException:
        try:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _extract_response_validators(response) -> dict[str, str]:
    """Extract normalized ETag / Last-Modified validators from an HTTP response."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return {}
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return {}
    extracted: dict[str, str] = {}
    for header_name, key in (("ETag", "etag"), ("Last-Modified", "last_modified")):
        value = getter(header_name)
        if value is None:
            value = getter(header_name.lower())
        if isinstance(value, str) and value.strip():
            extracted[key] = value.strip()
    return extracted


def resumable_download(
    url: str,
    destination: str | os.PathLike,
    *,
    expected_length: int | None = None,
    expected_sha256: str | None = None,
    validators: dict | None = None,
    chunk_size: int = 1 << 20,
    max_bytes: int = 4 * (1 << 30),
    max_seconds: float = 300.0,
    opener=None,
    destination_root: str | os.PathLike | None = None,
) -> dict:
    """Download ``url`` to ``destination`` resuming a prior ``.partial`` file.

    SPEC-4 section 9: HTTP Range is used only when the server's validators
    (ETag / Last-Modified) match those persisted from the interrupted
    attempt, so a changed upstream never resumes onto stale bytes — the
    partial is discarded and the download restarts. The caller must supply
    the signed target length; the stream is bounded before every write, and
    length and SHA-256 are verified after assembly. Returns transfer evidence.

    ``opener`` is injected for testing; it takes (url, headers) and returns
    a context-manager response with ``.status``, ``.headers``, ``.read``.
    The default opener validates the source is a public host and pins the
    connection (V2 SSRF hardening).
    """
    if type(expected_length) is not int or expected_length < 0:
        raise UpdateError("a signed expected download length is required")
    if type(max_bytes) is not int or max_bytes < 1 or expected_length > max_bytes:
        raise UpdateError("download length exceeds the absolute limit")
    if (type(chunk_size) is not int or chunk_size < 1 or
            isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or
            not math.isfinite(max_seconds) or max_seconds <= 0):
        raise ValueError("download chunk size and deadline must be positive")
    deadline = time.monotonic() + max_seconds

    dest_norm = os.path.normpath(os.path.abspath(os.fspath(destination)))
    if destination_root is not None:
        root_real = os.path.realpath(os.fspath(destination_root))
    else:
        root_real = os.path.realpath(os.path.dirname(dest_norm))
    root_pfx = root_real.rstrip(os.sep) + os.sep
    if not dest_norm.startswith(root_pfx) or not os.path.normcase(dest_norm).startswith(os.path.normcase(root_pfx)):
        raise UpdateError("download destination escapes allowed directory")
    if _is_reparse_or_link(dest_norm):
        raise UpdateError(f"refusing symlink download destination: {os.path.basename(dest_norm)}")
    dest_real = os.path.realpath(dest_norm)
    if not dest_real.startswith(root_pfx) or not os.path.normcase(dest_real).startswith(os.path.normcase(root_pfx)):
        raise UpdateError("download destination escapes allowed directory")

    dest_parent = os.path.dirname(dest_real)
    if dest_parent != root_real and (
        not dest_parent.startswith(root_pfx)
        or not os.path.normcase(dest_parent).startswith(os.path.normcase(root_pfx))
    ):
        raise UpdateError("download parent directory escapes allowed directory")
    os.makedirs(dest_parent, exist_ok=True)
    if _is_reparse_or_link(dest_parent):
        raise UpdateError("refusing symlink download parent directory")
    parent_st_initial = os.lstat(dest_parent)
    parent_identity = (parent_st_initial.st_dev, parent_st_initial.st_ino)

    root_pfx_nc = os.path.normcase(root_pfx)
    # Refuse pre-existing symlink/hard-link legacy partials sitting directly in dest_parent.
    for legacy_path, legacy_label in (
        (dest_real + ".partial", "partial download"),
        (dest_real + ".partial.validators.json", "validator sidecar"),
    ):
        if os.path.lexists(legacy_path):
            if _is_reparse_or_link(legacy_path):
                raise UpdateError(f"refusing symlink {legacy_label}")
            legacy_st = os.lstat(legacy_path)
            _verify_single_link_regular(legacy_st, legacy_label)

    staging_dir, staging_identity = _ensure_staging_dir(dest_parent, root_real, parent_identity)
    staging_pfx = staging_dir.rstrip(os.sep) + os.sep
    staging_pfx_nc = os.path.normcase(staging_pfx)
    base_name = os.path.basename(dest_real)
    partial_norm = os.path.normpath(os.path.join(staging_dir, base_name + ".partial"))
    sidecar_norm = os.path.normpath(os.path.join(staging_dir, base_name + ".partial.validators.json"))
    if (
        not partial_norm.startswith(staging_pfx)
        or not sidecar_norm.startswith(staging_pfx)
        or not os.path.normcase(partial_norm).startswith(staging_pfx_nc)
        or not os.path.normcase(sidecar_norm).startswith(staging_pfx_nc)
    ):
        raise UpdateError("download staging path escapes updater staging directory")
    if _is_reparse_or_link(partial_norm) or _is_reparse_or_link(sidecar_norm):
        raise UpdateError("refusing symlink partial or validator sidecar")
    partial_real = os.path.realpath(partial_norm)
    sidecar_real = os.path.realpath(sidecar_norm)
    if (
        not partial_real.startswith(staging_pfx)
        or not sidecar_real.startswith(staging_pfx)
        or not os.path.normcase(partial_real).startswith(staging_pfx_nc)
        or not os.path.normcase(sidecar_real).startswith(staging_pfx_nc)
    ):
        raise UpdateError("download staging path escapes updater staging directory")

    legacy_partial = dest_real + ".partial"
    legacy_sidecar = dest_real + ".partial.validators.json"
    if not os.path.lexists(partial_real) and os.path.lexists(legacy_partial):
        lp_fd, lp_st = _open_existing_single_link_read(
            legacy_partial, "partial download", confined_dir=dest_parent
        )
        oversized_legacy = False
        migrated_fd = -1
        try:
            if int(lp_st.st_size) > expected_length:
                os.close(lp_fd)
                lp_fd = -1
                os.unlink(legacy_partial)
                if os.path.lexists(legacy_sidecar):
                    os.unlink(legacy_sidecar)
                raise UpdateError("partial download exceeds signed length")
            migrate_validators = not os.path.lexists(sidecar_real) and os.path.lexists(legacy_sidecar)
            if migrate_validators:
                legacy_val_obj = _read_validator_sidecar(legacy_sidecar, confined_dir=dest_parent)
            migrated_fd, _migrated_st = _open_exclusive_new_file(
                partial_real, "partial download", confined_dir=staging_dir
            )
            copied_bytes = 0
            with os.fdopen(lp_fd, "rb") as lpf:
                lp_fd = -1
                with os.fdopen(migrated_fd, "wb") as mf:
                    migrated_fd = -1
                    while True:
                        chunk = lpf.read(65_536)
                        if not chunk:
                            break
                        copied_bytes += len(chunk)
                        if copied_bytes > expected_length:
                            oversized_legacy = True
                            break
                        mf.write(chunk)
                    if not oversized_legacy:
                        mf.flush()
        finally:
            if lp_fd >= 0:
                os.close(lp_fd)
            if migrated_fd >= 0:
                os.close(migrated_fd)
        if oversized_legacy:
            if os.path.lexists(partial_real):
                os.unlink(partial_real)
            if os.path.lexists(legacy_partial):
                os.unlink(legacy_partial)
            if os.path.lexists(legacy_sidecar):
                os.unlink(legacy_sidecar)
            raise UpdateError("partial download exceeds signed length")
        os.unlink(legacy_partial)
        if migrate_validators and not os.path.lexists(sidecar_real):
            if legacy_val_obj:
                _atomic_write_sidecar(
                    sidecar_real, legacy_val_obj, parent_identity=staging_identity
                )
            if os.path.lexists(legacy_sidecar):
                os.unlink(legacy_sidecar)

    prior_validators = {}
    if os.path.lexists(sidecar_real):
        prior_validators = _read_validator_sidecar(sidecar_real, confined_dir=staging_dir)

    have = 0
    if os.path.lexists(partial_real):
        pfd, pst = _open_existing_single_link_read(
            partial_real, "partial download", confined_dir=staging_dir
        )
        os.close(pfd)
        have = int(pst.st_size)
    if have > expected_length:
        os.unlink(partial_real)
        if os.path.lexists(sidecar_real):
            os.unlink(sidecar_real)
        raise UpdateError("partial download exceeds signed length")
    resume = False
    if have and validators and prior_validators:
        # Resume only when every recorded validator still matches.
        resume = all(
            prior_validators.get(k) == v for k, v in validators.items()
        ) and prior_validators == dict(validators)
    if not resume and have:
        # Upstream changed (or no validators): discard stale partial and sidecar.
        os.unlink(partial_real)
        if os.path.lexists(sidecar_real):
            os.unlink(sidecar_real)
        have = 0

    headers = {}
    if resume and have:
        headers["Range"] = "bytes=%d-" % have

    open_fn = opener or _default_opener
    resumed = False
    safe_url = _redact_url(url)
    try:
        response_ctx = open_fn(url, headers)
    except (TrustError, UpdateError):
        raise
    except Exception as exc:
        raise UpdateError(
            f"download failed for {safe_url}: {exc.__class__.__name__}"
        ) from None
    partial_identity: tuple[int, int] | None = None
    with response_ctx as response:
        status = getattr(response, "status", 200)
        if resume and have and status == 206:
            resumed = True
            sink_fd, sink_st = _open_existing_single_link_append(
                partial_real, "partial download", confined_dir=staging_dir
            )
            if sink_st.st_size != have:
                os.close(sink_fd)
                raise UpdateError("partial download size changed before resume")
        else:
            # 200 (server ignored Range or fresh start): create exclusively.
            have = 0
            sink_fd, sink_st = _open_exclusive_new_file(
                partial_real, "partial download", confined_dir=staging_dir
            )
        partial_identity = (sink_st.st_dev, sink_st.st_ino)
        persisted_validators = dict(validators) if validators else _extract_response_validators(response)
        if persisted_validators:
            try:
                _atomic_write_sidecar(sidecar_real, persisted_validators, parent_identity=staging_identity)
            except BaseException:
                os.close(sink_fd)
                if not resumed and os.path.lexists(partial_real):
                    _safe_unlink_if_same(partial_real, sink_st)
                raise
        written = have
        try:
            with os.fdopen(sink_fd, "ab" if resumed else "wb") as sink:
                while True:
                    if time.monotonic() >= deadline:
                        raise UpdateError("download exceeded total deadline")
                    chunk = response.read(chunk_size)
                    if time.monotonic() >= deadline:
                        raise UpdateError("download exceeded total deadline")
                    if not chunk:
                        break
                    if written + len(chunk) > expected_length:
                        raise UpdateError("download exceeds signed length")
                    sink.write(chunk)
                    written += len(chunk)
                sink.flush()
        except UpdateError:
            if os.path.lexists(partial_real):
                os.unlink(partial_real)
            if os.path.lexists(sidecar_real):
                os.unlink(sidecar_real)
            raise

    if os.name == "nt":
        k32 = _win32_kernel32()
        handle, verify_hst = _win32_open_no_reparse(
            partial_real,
            desired_access=_WIN_GENERIC_READ | _WIN_DELETE,
            share_mode=0,
            creation_disposition=_WIN_OPEN_EXISTING,
            label="staged archive",
            confined_dir=staging_dir,
        )
        total = int(verify_hst.st_size)
        actual_sha256: str | None = None
        length_mismatch = False
        hash_mismatch = False
        deleted_via_handle = False
        try:
            if partial_identity is not None and (verify_hst.st_dev, verify_hst.st_ino) != partial_identity:
                raise UpdateError("staged partial identity changed before verification")
            if expected_length is not None and total != expected_length:
                length_mismatch = True
            elif expected_sha256 is not None:
                actual_sha256, hashed_len = _win32_sha256_handle(handle)
                if hashed_len != total:
                    raise UpdateError("staged archive size changed during verification")
                if actual_sha256 != expected_sha256:
                    hash_mismatch = True
            if length_mismatch or hash_mismatch:
                deleted_via_handle = _win32_mark_handle_delete_on_close(handle)
            else:
                if _is_reparse_or_link(dest_parent):
                    raise UpdateError("download parent directory became a symlink before publish")
                parent_st_publish = os.lstat(dest_parent)
                if (parent_st_publish.st_dev, parent_st_publish.st_ino) != parent_identity:
                    raise UpdateError("download parent directory changed before publish")
                if _is_reparse_or_link(dest_real):
                    raise UpdateError("refusing symlink download destination before publish")
                dest_publish = os.path.realpath(dest_real)
                if (
                    not dest_publish.startswith(root_pfx)
                    or not os.path.normcase(dest_publish).startswith(root_pfx_nc)
                ):
                    raise UpdateError("download destination escapes allowed directory before publish")
                _win32_inspect_handle(k32, handle, "staged archive", confined_dir=staging_dir)
                # Handle-pinned rename executes while share_mode=0 still locks the verified bytes.
                _win32_rename_pinned_handle(handle, dest_publish)
        finally:
            k32.CloseHandle(handle)
        if length_mismatch:
            if not deleted_via_handle and os.path.lexists(partial_real):
                _safe_unlink_if_same(partial_real, verify_hst)
            if os.path.lexists(sidecar_real):
                try:
                    os.unlink(sidecar_real)
                except OSError:
                    pass
            raise UpdateError(
                "downloaded length %d != expected %d" % (total, expected_length)
            )
        if hash_mismatch:
            if not deleted_via_handle and os.path.lexists(partial_real):
                _safe_unlink_if_same(partial_real, verify_hst)
            if os.path.lexists(sidecar_real):
                try:
                    os.unlink(sidecar_real)
                except OSError:
                    pass
            raise TrustError("downloaded hash mismatch for %s" % os.path.basename(dest_real))
    else:
        verify_fd, verify_st = _open_existing_single_link_read(
            partial_real, "partial download", confined_dir=staging_dir
        )
        actual_sha256 = None
        try:
            total = int(verify_st.st_size)
            if partial_identity is not None and (verify_st.st_dev, verify_st.st_ino) != partial_identity:
                raise UpdateError("staged partial identity changed before verification")
            if expected_length is not None and total != expected_length:
                actual_sha256 = None
            elif expected_sha256 is not None:
                actual_sha256 = _sha256_fd(verify_fd)
            if expected_length is not None and total != expected_length:
                pass
            elif expected_sha256 is not None and actual_sha256 != expected_sha256:
                pass
            else:
                if _is_reparse_or_link(dest_parent):
                    raise UpdateError("download parent directory became a symlink before publish")
                parent_st_publish = os.lstat(dest_parent)
                if (parent_st_publish.st_dev, parent_st_publish.st_ino) != parent_identity:
                    raise UpdateError("download parent directory changed before publish")
                if _is_reparse_or_link(dest_real):
                    raise UpdateError("refusing symlink download destination before publish")
                dest_publish = os.path.realpath(dest_real)
                if (
                    not dest_publish.startswith(root_pfx)
                    or not os.path.normcase(dest_publish).startswith(root_pfx_nc)
                ):
                    raise UpdateError("download destination escapes allowed directory before publish")
                final_st = os.lstat(partial_real)
                _verify_single_link_regular(final_st, "staged archive")
                if partial_identity is not None and (final_st.st_dev, final_st.st_ino) != partial_identity:
                    raise UpdateError("staged archive identity changed before publish")
                os.replace(partial_real, dest_publish)
        finally:
            os.close(verify_fd)
        if expected_length is not None and total != expected_length:
            if os.path.lexists(partial_real):
                _safe_unlink_if_same(partial_real, verify_st)
            if os.path.lexists(sidecar_real):
                os.unlink(sidecar_real)
            raise UpdateError(
                "downloaded length %d != expected %d" % (total, expected_length)
            )
        if expected_sha256 is not None and actual_sha256 != expected_sha256:
            if os.path.lexists(partial_real):
                _safe_unlink_if_same(partial_real, verify_st)
            if os.path.lexists(sidecar_real):
                os.unlink(sidecar_real)
            raise TrustError("downloaded hash mismatch for %s" % os.path.basename(dest_real))
    if os.path.lexists(sidecar_real):
        os.unlink(sidecar_real)
    return {
        "path": dest_real,
        "bytes": total,
        "resumed": resumed,
        "resumed_from": have if resumed else 0,
    }


def _validate_archive_filename(archive_name: str) -> str:
    """Accept only a single portable archive filename without path segments."""
    if (
        not isinstance(archive_name, str)
        or not archive_name
        or "/" in archive_name
        or "\\" in archive_name
        or ":" in archive_name
        or "\x00" in archive_name
        or archive_name.startswith(".")
    ):
        raise UpdateError("archive name must be a single portable filename")
    return archive_name


def stage_remote_archive(
    url: str,
    destination_dir: str | os.PathLike,
    *,
    archive_name: str,
    expected_length: int,
    expected_sha256: str,
    validators: dict | None = None,
    chunk_size: int = 1 << 20,
    max_bytes: int = 4 * (1 << 30),
    max_seconds: float = 300.0,
    opener=None,
) -> dict:
    """Fetch and verify a remote update archive into ``destination_dir``.

    Routes every production remote download through :func:`resumable_download`
    so SSRF pinning (V2), signed length/SHA-256 verification, validator-gated
    ``.partial`` resume, and destination confinement always apply.
    """
    name = _validate_archive_filename(archive_name)
    root_real = os.path.realpath(os.fspath(destination_dir))
    os.makedirs(root_real, exist_ok=True)
    root_pfx = root_real.rstrip(os.sep) + os.sep
    root_pfx_nc = os.path.normcase(root_pfx)
    cand_norm = os.path.normpath(os.path.join(root_real, name))
    if not cand_norm.startswith(root_pfx) or not os.path.normcase(cand_norm).startswith(root_pfx_nc):
        raise UpdateError("staged archive path escapes destination directory")
    if _is_reparse_or_link(cand_norm):
        raise UpdateError(f"refusing symlink staged archive target: {name}")
    dest_real = os.path.realpath(cand_norm)
    if not dest_real.startswith(root_pfx) or not os.path.normcase(dest_real).startswith(root_pfx_nc):
        raise UpdateError("staged archive path escapes destination directory")
    return resumable_download(
        url,
        cand_norm,
        expected_length=expected_length,
        expected_sha256=expected_sha256,
        validators=validators,
        chunk_size=chunk_size,
        max_bytes=max_bytes,
        max_seconds=max_seconds,
        opener=opener,
        destination_root=root_real,
    )


def switch_active_pointer(
    current_link: str | os.PathLike, target: str | os.PathLike
) -> str | None:
    """Atomically repoint ``current_link`` at ``target`` (R-M10).

    POSIX and platforms with symlink privilege get an atomic symlink swap
    via os.replace. Where a directory symlink cannot be created (typical
    unprivileged Windows), fall back to writing the target path into a
    ``<link>.pointer`` file and replacing atomically — the launcher reads
    that pointer. Either way the switch is atomic and returns the prior
    target (or None).
    """
    link = Path(current_link)
    link.parent.mkdir(parents=True, exist_ok=True)
    previous = _read_pointer(link)

    temp = link.with_name(link.name + ".new-%d" % os.getpid())
    try:
        temp.unlink()
    except FileNotFoundError:
        pass
    pointer = link.with_name(link.name + ".pointer")
    try:
        os.symlink(target, temp, target_is_directory=True)
        try:
            os.replace(temp, link)
        except OSError:
            # Windows cannot rename over an existing directory symlink, so
            # the second and every later switch would land in the pointer
            # file while the stale symlink kept winning reads. Drop the old
            # link and retry so the switch actually takes effect.
            if not link.is_symlink():
                raise
            link.unlink()
            os.replace(temp, link)
        # The symlink now owns the switch; a pointer file left behind by an
        # earlier unprivileged run must not shadow a future read.
        try:
            pointer.unlink()
        except OSError:
            pass
        return previous
    except (OSError, NotImplementedError):
        # Symlink unavailable/unprivileged: atomic pointer-file fallback.
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        # A pointer file can be left behind by an earlier unprivileged run
        # while a privileged symlink is still active.  Preserve it before the
        # fallback overwrites it so a failure to retire the symlink cannot
        # leave a hidden new target that becomes active later.  Read it only
        # here: a successful symlink switch never needs the stale bytes.
        previous_pointer = None
        if link.is_symlink():
            try:
                previous_pointer = pointer.read_bytes() if pointer.is_file() else None
            except OSError as exc:
                raise UpdateError(
                    "cannot preserve the existing pointer file before the "
                    "fallback switch"
                ) from exc
        temp_ptr = pointer.with_name(pointer.name + ".new-%d" % os.getpid())
        temp_ptr.write_text(str(target), encoding="utf-8")
        os.replace(temp_ptr, pointer)
        # A stale symlink from a previously-privileged run must not shadow
        # the fresh pointer file.
        if link.is_symlink():
            try:
                link.unlink()
            except OSError as exc:
                # `_read_pointer` prefers a symlink, so accepting this state
                # would journal the new release as active while launchers
                # still select the old one.  Restore the fallback file as
                # well: otherwise it could activate unexpectedly once the
                # stale symlink disappears.
                try:
                    if previous_pointer is None:
                        pointer.unlink()
                    else:
                        restore = pointer.with_name(
                            pointer.name + ".restore-%d" % os.getpid()
                        )
                        restore.write_bytes(previous_pointer)
                        os.replace(restore, pointer)
                except OSError:
                    # The activation has already failed closed.  Keep the
                    # original unlink failure as the useful operator error.
                    pass
                raise UpdateError(
                    "cannot activate pointer fallback while the existing "
                    "current symlink cannot be removed"
                ) from exc
        if link.is_symlink():
            raise UpdateError(
                "pointer fallback is shadowed by an existing current symlink"
            )
        return previous


def _strip_extended_prefix(path: str) -> str:
    """Drop Windows' extended-length prefix from a readlink result.

    os.readlink on Windows returns ``\\\\?\\C:\\...`` (or ``\\\\?\\UNC\\...``)
    for directory symlinks; consumers compare against plain configured paths,
    so the prefix must not leak out of the pointer reader.
    """
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[len("\\\\?\\UNC\\"):]
    if path.startswith("\\\\?\\"):
        return path[len("\\\\?\\"):]
    return path


def _read_pointer(link: Path) -> str | None:
    """Resolve the current target from either a symlink or a pointer file."""
    if link.is_symlink():
        return _strip_extended_prefix(os.readlink(link))
    pointer = link.with_name(link.name + ".pointer")
    if pointer.is_file():
        return pointer.read_text(encoding="utf-8").strip() or None
    return None


MAX_EXTRACT_MEMBERS = 50_000
# Wall-clock ceiling for one staging call (validation walk plus writes).
# Walking the 50,000-member cap costs tens of seconds of CPU; the deadline
# keeps a hostile but trust-verified bundle from holding the updater longer.
MAX_EXTRACT_SECONDS = 300.0
MAX_MEMBER_NAME_CHARS = 1_024
_WINDOWS_DEVICE_STEMS = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *("com%s" % suffix for suffix in "0123456789¹²³"),
    *("lpt%s" % suffix for suffix in "0123456789¹²³"),
})


def _collision_key(value: str) -> str:
    """Key under which case-folding and normalizing filesystems collide."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


def _ensure_no_link_ancestors(directory: Path) -> None:
    """Reject any existing symlink or junction along ``directory`` and its ancestors."""
    for candidate in (directory, *directory.parents):
        if os.path.lexists(candidate) and is_link_or_junction(candidate):
            raise ExtractionError("staging parent passes through a link")


def safe_extract(
    archive_path: str | os.PathLike,
    destination: str | os.PathLike,
    *,
    max_expanded_bytes: int,
    max_members: int = MAX_EXTRACT_MEMBERS,
    max_seconds: float = MAX_EXTRACT_SECONDS,
) -> int:
    """Extract a tar archive refusing traversal, links, devices, non-portable
    names, duplicates, more than ``max_members`` members, expansion beyond
    ``max_expanded_bytes``, and work beyond ``max_seconds`` of wall time.
    Every member is validated before any byte is written.  Returns bytes
    written."""
    if type(max_members) is not int or max_members < 1:
        raise ValueError("max_members must be a positive integer")
    if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or not max_seconds > 0:
        raise ValueError("max_seconds must be a positive number")
    deadline = time.monotonic() + float(max_seconds)
    dest = Path(os.path.abspath(str(destination)))
    if not dest.name or dest.name in (".", ".."):
        raise ExtractionError("staging destination must name a leaf directory")
    if os.path.lexists(dest):
        raise ExtractionError("staging destination already exists")
    _ensure_no_link_ancestors(dest.parent)
    try:
        tar = open_bounded(archive_path)
    except TarMetadataLimitError as exc:
        raise ExtractionError(f"archive metadata exceeds reader bound: {exc}") from None
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise ExtractionError(f"cannot open archive: {exc}") from None
    try:
        with tar:
            plan = _plan_members(tar, max_expanded_bytes, max_members, deadline)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _ensure_no_link_ancestors(dest.parent)
            if not dest.parent.is_dir():
                raise ExtractionError("staging parent is not a directory")
            parent_real = Path(os.path.realpath(str(dest.parent)))
            _ensure_no_link_ancestors(parent_real)
            try:
                with PinnedDirectory(parent_real, parent_real) as parent_pin:
                    if os.name == "nt":
                        dest_path = os.path.join(parent_pin._path, dest.name)
                        try:
                            os.mkdir(dest_path)
                        except FileExistsError as exc:
                            raise ExtractionError("staging destination already exists") from exc
                    else:
                        try:
                            os.mkdir(dest.name, dir_fd=parent_pin._fd)
                        except FileExistsError as exc:
                            raise ExtractionError("staging destination already exists") from exc
                        dest_path = os.path.join(parent_pin._path, dest.name)
                    with PinnedDirectory(parent_pin._path, dest_path) as dest_pin:
                        written = _extract_members(tar, dest_pin, plan, deadline)
            except ConfinedReadRefused as exc:
                raise ExtractionError(f"staging directory confinement failed: {exc}") from None
    except ExtractionError:
        raise
    except TarMetadataLimitError as exc:
        raise ExtractionError(f"archive metadata exceeds reader bound: {exc}") from None
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise ExtractionError(f"corrupt or truncated archive: {exc}") from None
    return written


def _portable_member_parts(name: object) -> tuple[str, ...]:
    """Return the POSIX components of a member name valid on every host.

    Names are judged by the strictest host: Windows drive-relative
    (``C:x``), UNC, backslash, alternate-data-stream (``a:b``), reserved
    device, and trailing dot/space spellings are rejected even on POSIX so a
    bundle stages identically everywhere.
    """
    if not isinstance(name, str) or not name or len(name) > MAX_MEMBER_NAME_CHARS:
        raise ExtractionError(f"archive member name is empty or too long: {name!r}")
    if "\x00" in name or "\\" in name:
        raise ExtractionError(f"archive path uses NUL or backslash syntax: {name!r}")
    trimmed = name[:-1] if name.endswith("/") else name
    windows = PureWindowsPath(trimmed)
    if (
        not trimmed
        or trimmed.startswith("/")
        or PurePosixPath(trimmed).is_absolute()
        or windows.is_absolute()
        or windows.drive
        or windows.anchor
    ):
        raise ExtractionError(f"archive path escapes staging: {name!r}")
    parts = tuple(trimmed.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise ExtractionError(f"archive path escapes staging: {name!r}")
    for part in parts:
        if ":" in part or any(ord(char) < 32 for char in part):
            raise ExtractionError(
                f"archive path uses colon or control syntax: {name!r}"
            )
        if part.rstrip(" .") != part:
            raise ExtractionError(
                f"archive path has a trailing dot/space component: {name!r}"
            )
        # Windows ignores trailing spaces before the extension ("CON .txt").
        if part.split(".", 1)[0].rstrip(" ").casefold() in _WINDOWS_DEVICE_STEMS:
            raise ExtractionError(
                f"archive path uses a reserved device name: {name!r}"
            )
    return parts


def _require_before(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise ExtractionError("archive staging exceeded its time ceiling")


def _plan_members(
    tar, max_expanded_bytes: int, max_members: int, deadline: float,
) -> list:
    """Validate every member (and the aggregate) before extraction starts.

    Walking a compressed TAR decompresses each payload to reach the next
    header, so the member-count and payload-byte bounds are checked per
    member.  Header metadata (long names, PAX records) is bounded
    separately by ``open_bounded`` before ``tarfile`` reads it.
    """
    plan: list = []
    total = 0
    exact: set[str] = set()
    folded_types: dict[str, str] = {}
    folded_components: dict[str, str] = {}
    for member in tar:
        _require_before(deadline)
        if len(plan) >= max_members:
            raise ExtractionError(
                f"archive exceeds the {max_members} member bound"
            )
        name = member.name
        parts = _portable_member_parts(name)
        if member.issym() or member.islnk():
            raise ExtractionError(f"archive contains a link: {name!r}")
        if member.isdev() or member.isfifo():
            raise ExtractionError(
                f"archive contains a device/fifo: {name!r}"
            )
        is_directory = member.isdir()
        if not is_directory and not member.isfile():
            raise ExtractionError(
                f"archive contains unsupported member type: {name!r}"
            )
        if member.size < 0:
            raise ExtractionError(f"negative member size: {name!r}")
        normalized = "/".join(parts)
        folded = _collision_key(normalized)
        if not is_directory:
            if normalized in exact or folded in folded_types:
                raise ExtractionError(
                    f"archive has duplicate or case-colliding member: {name!r}"
                )
            exact.add(normalized)
            total += member.size
            if total > max_expanded_bytes:
                raise ExtractionError(
                    f"archive expands beyond the {max_expanded_bytes} byte "
                    "budget"
                )
        elif folded_types.get(folded) == "file":
            raise ExtractionError(
                f"archive has duplicate or case-colliding member: {name!r}"
            )
        folded_types[folded] = "directory" if is_directory else "file"
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            previous = folded_components.setdefault(_collision_key(prefix), prefix)
            if previous != prefix:
                raise ExtractionError(
                    f"archive has case-colliding path components: {name!r}"
                )
        plan.append((member, parts))
    for normalized in exact:
        parts = normalized.split("/")
        for index in range(1, len(parts)):
            if folded_types.get(_collision_key("/".join(parts[:index]))) == "file":
                raise ExtractionError(
                    "archive file member is an ancestor of another: "
                    f"{normalized!r}"
                )
    return plan


def _extract_members(tar, dest_pin: PinnedDirectory, plan: list, deadline: float) -> int:
    """Extract validated members anchored to ``dest_pin`` without following links."""
    written = 0
    max_cached_dirs = 64
    with contextlib.ExitStack() as stack:
        if os.name == "nt":
            win_pins: dict[tuple[str, ...], PinnedDirectory] = {(): dest_pin}

            def _ensure_win_dir(parts: tuple[str, ...]) -> PinnedDirectory:
                if parts in win_pins:
                    return win_pins[parts]
                parent_pin = _ensure_win_dir(parts[:-1])
                sub_path = os.path.join(parent_pin._path, parts[-1])
                if os.path.lexists(sub_path):
                    if is_link_or_junction(sub_path) or not os.path.isdir(sub_path):
                        raise ExtractionError(f"archive directory path is not a directory: {'/'.join(parts)!r}")
                else:
                    try:
                        os.mkdir(sub_path)
                    except FileExistsError:
                        if is_link_or_junction(sub_path) or not os.path.isdir(sub_path):
                            raise ExtractionError(
                                f"archive directory path is not a directory: {'/'.join(parts)!r}"
                            ) from None
                pin = stack.enter_context(PinnedDirectory(dest_pin._path, sub_path))
                if len(win_pins) >= max_cached_dirs:
                    for key in list(win_pins):
                        if key != () and key != parts[:-1]:
                            win_pins.pop(key).close()
                            break
                win_pins[parts] = pin
                return pin

            for member, parts in plan:
                _require_before(deadline)
                name = member.name
                if member.isdir():
                    _ensure_win_dir(parts)
                    continue
                written += member.size
                parent_pin = _ensure_win_dir(parts[:-1])
                target_path = os.path.join(parent_pin._path, parts[-1])
                source = tar.extractfile(member)
                if source is None:
                    raise ExtractionError(f"unreadable member: {name!r}")
                open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
                fd = os.open(target_path, open_flags, 0o644)
                try:
                    actual = _repo_reader._opened_handle_path(fd)
                    if actual is None or _repo_reader._norm(actual) != _repo_reader._norm(target_path):
                        raise ExtractionError(f"archive path escapes staging: {name!r}")
                    with source, os.fdopen(fd, "wb", closefd=False) as sink:
                        remaining = member.size
                        while remaining > 0:
                            chunk = source.read(min(1 << 20, remaining))
                            if not chunk:
                                raise ExtractionError(f"truncated member: {name!r}")
                            sink.write(chunk)
                            remaining -= len(chunk)
                finally:
                    os.close(fd)
        else:
            posix_fds: dict[tuple[str, ...], int] = {(): dest_pin._fd}
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )

            def _ensure_posix_dir(parts: tuple[str, ...]) -> int:
                if parts in posix_fds:
                    return posix_fds[parts]
                parent_fd = _ensure_posix_dir(parts[:-1])
                part = parts[-1]
                try:
                    os.mkdir(part, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                fd = os.open(part, dir_flags, dir_fd=parent_fd)
                if len(posix_fds) >= max_cached_dirs:
                    for key in list(posix_fds):
                        if key != () and key != parts[:-1]:
                            old_fd = posix_fds.pop(key)
                            os.close(old_fd)
                            break
                posix_fds[parts] = fd
                return fd

            def _close_posix_fds() -> None:
                for key, fd in list(posix_fds.items()):
                    if key != ():
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                posix_fds.clear()

            stack.callback(_close_posix_fds)

            file_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            for member, parts in plan:
                _require_before(deadline)
                name = member.name
                if member.isdir():
                    _ensure_posix_dir(parts)
                    continue
                written += member.size
                parent_fd = _ensure_posix_dir(parts[:-1])
                source = tar.extractfile(member)
                if source is None:
                    raise ExtractionError(f"unreadable member: {name!r}")
                fd = os.open(parts[-1], file_flags, 0o644, dir_fd=parent_fd)
                try:
                    with source, os.fdopen(fd, "wb", closefd=False) as sink:
                        remaining = member.size
                        while remaining > 0:
                            chunk = source.read(min(1 << 20, remaining))
                            if not chunk:
                                raise ExtractionError(f"truncated member: {name!r}")
                            sink.write(chunk)
                            remaining -= len(chunk)
                    mode = 0o755 if member.mode & 0o100 else 0o644
                    os.fchmod(fd, mode)
                finally:
                    os.close(fd)
    return written


# ---------------------------------------------------------------------------
# Trust (SPEC-4 section 1) — TUF when available, gated hash-only otherwise
# ---------------------------------------------------------------------------

def verify_bundle_trust(
    bundle_dir: Path, manifest: BundleManifest, *, allow_unverified: bool
) -> str:
    """Verify the bundle's trust chain.  Returns the trust mode used.

    A ``metadata/`` directory with TUF metadata triggers full TUF
    verification via python-tuf (never custom signature parsing).  Without
    it, the gated unsigned path requires BOTH the caller flag and the
    ``SONDER_UPDATE_ALLOW_UNSIGNED=1`` environment gate.
    """
    metadata_dir = bundle_dir / "metadata"
    if metadata_dir.is_dir():
        try:
            from tuf.ngclient import Updater  # noqa: F401
        except ImportError:
            raise TrustError(
                "bundle carries TUF metadata but python-tuf is not "
                "installed; install the pinned 'tuf' dependency"
            ) from None
        return _verify_with_tuf(bundle_dir, manifest)
    env_gate = os.environ.get(
        "SONDER_UPDATE_ALLOW_UNSIGNED", ""
    ).strip().lower() in ("1", "true", "yes", "on")
    if not (allow_unverified and env_gate):
        raise TrustError(
            "bundle has no TUF metadata; unsigned bundles require both "
            "--allow-unverified and SONDER_UPDATE_ALLOW_UNSIGNED=1 and are "
            "not acceptable for production channels"
        )
    return "unsigned-explicitly-allowed"


def _local_file_fetcher_class():
    """Build a filesystem-backed TUF fetcher (import-guarded)."""
    from tuf.api import exceptions as tuf_exceptions
    from tuf.ngclient import FetcherInterface

    class _LocalFileFetcher(FetcherInterface):
        """Reads metadata/targets from local paths for offline bundles.

        Maps a missing file to a 404 DownloadHTTPError so python-tuf's
        root-rotation walk (which probes N+1.root.json) terminates cleanly
        instead of raising an unhandled download error.
        """

        def _fetch(self, url):
            # base_urls were passed as plain directory paths, so url is a
            # filesystem path (with any file:// prefix stripped defensively).
            path = url[7:] if url.startswith("file://") else url
            candidate = Path(path)
            if not candidate.is_file():
                # Root rotation asks for N.root.json. Publishers ship the
                # current root as root.json, so serve it when it is exactly
                # version N; python-tuf still verifies it against N-1's keys.
                name = candidate.name
                prefix = name.split(".", 1)[0]
                if name.endswith(".root.json") and prefix.isdigit():
                    current = candidate.with_name("root.json")
                    try:
                        current_bytes = current.read_bytes()
                        version = json.loads(current_bytes)["signed"]["version"]
                    except (OSError, ValueError, KeyError, TypeError):
                        version = None
                    if version == int(prefix):
                        return iter((current_bytes,))
                raise tuf_exceptions.DownloadHTTPError(
                    f"not found: {path}", 404
                )
            data = candidate.read_bytes()

            def _chunks():
                yield data

            return _chunks()

    return _LocalFileFetcher


TRUSTED_ROOT_ENV = "SONDER_UPDATE_TRUSTED_ROOT"


def _trusted_root_path() -> Path:
    """The operator-installed TUF root that anchors every offline bundle.

    ``SONDER_UPDATE_TRUSTED_ROOT`` names it explicitly; otherwise it is
    ``<SONDER_HOME>/updates/trusted_root.json``. A bundle's own
    ``metadata/root.json`` is never a trust anchor: whoever builds a bundle
    would then choose the keys that verify it.
    """
    configured = os.environ.get(TRUSTED_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    from sonder_runtime.platform import paths as platform_paths

    return platform_paths.default_home() / "updates" / "trusted_root.json"


def _trusted_metadata_dir() -> Path:
    """Persistent TUF metadata for the configured trust anchor.

    Keyed by the anchor's digest so replacing the operator root starts a fresh
    chain. Persisting it lets root rotation build on previously accepted
    roots and makes python-tuf refuse metadata older than versions it has
    already accepted (a replayed older bundle).
    """
    root_path = _trusted_root_path()
    if not root_path.is_file():
        raise TrustError(
            f"no trusted TUF root is configured: install the vendor's "
            f"root.json at {root_path} or set {TRUSTED_ROOT_ENV}; a bundle's "
            f"own root.json is never trusted"
        )
    anchor = root_path.read_bytes()
    from sonder_runtime.platform import paths as platform_paths

    cache = (
        platform_paths.default_home() / "updates" / "tuf-metadata"
        / hashlib.sha256(anchor).hexdigest()[:16]
    )
    cache.mkdir(parents=True, exist_ok=True)
    trusted = cache / "root.json"
    if not trusted.is_file():
        trusted.write_bytes(anchor)
    return cache


def _verify_with_tuf(bundle_dir: Path, manifest: BundleManifest) -> str:
    """Full TUF verification of the archive target from local metadata."""
    import tempfile

    from tuf.ngclient import Updater

    _LocalFileFetcher = _local_file_fetcher_class()

    if not (bundle_dir / "metadata" / "root.json").is_file():
        raise TrustError("TUF metadata directory lacks root.json")
    metadata_cache = _trusted_metadata_dir()
    archive_info = manifest.get("archive") or {}
    target_name = archive_info.get("name", "")
    if not target_name:
        raise TrustError("manifest lacks archive target name")
    with tempfile.TemporaryDirectory(prefix="sonder-tuf-") as tmp:
        try:
            targets_dir = (
                bundle_dir / "targets"
                if (bundle_dir / "targets").is_dir()
                else bundle_dir
            )
            updater = Updater(
                # Trusted, persistent metadata anchored at the operator root;
                # the bundle only supplies newer metadata to verify against it.
                metadata_dir=str(metadata_cache),
                metadata_base_url=str(bundle_dir / "metadata") + "/",
                target_dir=str(Path(tmp) / "targets"),
                target_base_url=str(targets_dir) + "/",
                # Offline bundles are local files; the default HTTP fetcher
                # cannot read them and, crucially, the root-rotation walk
                # needs a missing N.root.json to read as 404 so it
                # terminates. _LocalFileFetcher provides both.
                fetcher=_LocalFileFetcher(),
                # None: start from the cache's root.json (the operator anchor
                # or a root already rotated from it), never the bundle's.
                bootstrap=None,
            )
            updater.refresh()
            info = updater.get_targetinfo(target_name)
            if info is None:
                raise TrustError(
                    f"target {target_name!r} is not in the signed metadata"
                )
            local = bundle_dir / "targets" / target_name
            if not local.is_file():
                local = bundle_dir / target_name
            info.verify_length_and_hashes(local.read_bytes())
            # V1: manifest.json drives install behavior (health_checks argv,
            # entrypoints, resource budgets), so it must itself be a signed
            # target. Verify the exact on-disk bytes that BundleManifest.load
            # read (bundle_dir/manifest.json) against the signed metadata
            # BEFORE any manifest field is consumed. A mirror that pairs a
            # legitimately signed archive with a malicious manifest.json is
            # refused here.
            manifest_info = updater.get_targetinfo("manifest.json")
            if manifest_info is None:
                raise TrustError(
                    "manifest.json is not a signed TUF target; refusing "
                    "bundle (a signed archive with an unsigned manifest is a "
                    "signature-bypass-to-execution path)"
                )
            manifest_local = bundle_dir / "manifest.json"
            if not manifest_local.is_file():
                raise TrustError("bundle is missing manifest.json")
            manifest_info.verify_length_and_hashes(manifest_local.read_bytes())
        except TrustError:
            raise
        except Exception as exc:
            raise TrustError(f"TUF verification failed: {exc}") from None
    return "tuf"


# ---------------------------------------------------------------------------
# Compatibility (R-M17)
# ---------------------------------------------------------------------------

def check_compatibility(
    manifest: BundleManifest,
    *,
    releases_dir: Path,
    platform_name: str | None = None,
    architecture: str | None = None,
) -> list[str]:
    problems: list[str] = []
    plat = platform_name or current_platform()
    arch = architecture or current_architecture()
    if manifest["platform"] != plat:
        problems.append(
            f"bundle is for {manifest['platform']}, this host is {plat}"
        )
    if manifest["architecture"] != arch:
        problems.append(
            f"bundle is for {manifest['architecture']}, this host is {arch}"
        )
    wanted = str(manifest["runtime"].get("python_version", "")).strip()
    have = f"{sys.version_info.major}.{sys.version_info.minor}"
    if wanted:
        parts = wanted.split(".")
        if (
            len(parts) < 2
            or not (parts[0].isdigit() and parts[1].isdigit())
            or (int(parts[0]), int(parts[1]))
            != (sys.version_info.major, sys.version_info.minor)
        ):
            problems.append(f"bundle needs Python {wanted}, host has {have}")
    # State schema: the bundle must not require newer state than it ships.
    state_schema = manifest["state_schema"]
    for store in sonder_migrations.STORE_NAMES:
        try:
            status = sonder_migrations.status(store)
        except Exception as exc:
            # Fail CLOSED. `continue` skipped the only downgrade guard in the
            # update path, and the engine reads an empty `problems` list as
            # "compatible" and advances the plan to install. A store that
            # cannot be read during an update is exactly when this check
            # matters most. The disk check below already fails closed
            # (`except OSError: free = 0`), and sonder_preflight calls this
            # same API with "a broken store must fail preflight, not crash it".
            problems.append(
                f"store {store} schema could not be read ({exc}); refusing to "
                f"assume it is compatible"
            )
            continue
        # `unknown` is the real future-schema signal: migrations the ledger has
        # applied that this build does not ship. A count comparison misses it --
        # after a partial rollback `applied` can SHRINK below target while
        # unknown is non-empty, so the count passes and the downgrade proceeds.
        if status.unknown:
            problems.append(
                f"store {store} has migrations this bundle does not ship "
                f"({list(status.unknown)}); forward recovery required"
            )
        if status.checksum_mismatches:
            problems.append(
                f"store {store} migration history was modified "
                f"({list(status.checksum_mismatches)}); refusing to update"
            )
        target = int(state_schema.get(f"{store}_target", 0))
        if len(status.applied) > target:
            problems.append(
                f"store {store} schema ({len(status.applied)}) is newer than "
                f"the bundle supports ({target}); forward recovery required"
            )
    minimum_free = int(manifest["resources"].get("minimum_free_bytes", 0))
    try:
        free = shutil.disk_usage(releases_dir).free
    except OSError:
        free = 0
    if minimum_free and free < minimum_free:
        problems.append(
            f"insufficient disk: need {minimum_free}, have {free}"
        )
    return problems


# ---------------------------------------------------------------------------
# Durable repository over updates.db
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class UpdateRepository:
    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or sonder_migrations.store_db_paths()["updates"]
        status = sonder_migrations.status("updates", self._db_path)
        if not status.current:
            sonder_migrations.migrate_store("updates", self._db_path)

    def _connect(self) -> sqlite3.Connection:
        return sonder_migrations.open_connection(self._db_path)

    # -- plans -------------------------------------------------------------

    def create_plan(
        self,
        *,
        channel: str,
        source_kind: str,
        source_ref: str,
        from_release_id: str,
        target_version: str,
        target_manifest_sha256: str,
        status: str,
        idempotency_key: str | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> dict:
        if idempotency_key:
            existing = self.plan_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        update_id = f"upd_{uuid.uuid4().hex}"
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO update_plan (update_id, idempotency_key, channel,"
                " source_kind, source_ref, from_release_id, target_version,"
                " target_manifest_sha256, status, revision, created_at_utc,"
                " updated_at_utc, error_code, error_detail_redacted)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (
                    update_id, idempotency_key, channel, source_kind,
                    source_ref, from_release_id, target_version,
                    target_manifest_sha256, status, now, now, error_code,
                    error_detail,
                ),
            )
        except sqlite3.IntegrityError:
            existing = self.plan_by_idempotency_key(idempotency_key or "")
            if existing is not None:
                return existing
            raise
        finally:
            conn.close()
        return self.get_plan(update_id)

    _PLAN_KEYS = (
        "update_id", "idempotency_key", "channel", "source_kind",
        "source_ref", "from_release_id", "target_version",
        "target_manifest_sha256", "status", "revision", "created_at_utc",
        "updated_at_utc", "backup_id", "error_code", "error_detail_redacted",
    )

    def _row_to_plan(self, row) -> dict:
        return dict(zip(self._PLAN_KEYS, row))

    def get_plan(self, update_id: str) -> dict:
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {', '.join(self._PLAN_KEYS)} FROM update_plan"
                " WHERE update_id = ?",
                (update_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise UpdateError(f"unknown update plan {update_id!r}")
        return self._row_to_plan(row)

    def plan_by_idempotency_key(self, key: str) -> dict | None:
        if not key:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {', '.join(self._PLAN_KEYS)} FROM update_plan"
                " WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_plan(row) if row else None

    def list_plans(self, limit: int = 20) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {', '.join(self._PLAN_KEYS)} FROM update_plan"
                " ORDER BY created_at_utc DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        finally:
            conn.close()
        return [self._row_to_plan(row) for row in rows]

    def advance(
        self,
        plan: dict,
        next_status: str,
        *,
        backup_id: str | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> dict:
        """Compare-and-set transition; exactly one row must change."""
        validate_transition(plan["status"], next_status)
        conn = self._connect()
        try:
            cursor = conn.execute(
                "UPDATE update_plan SET status = ?, revision = revision + 1,"
                " updated_at_utc = ?,"
                " backup_id = COALESCE(?, backup_id),"
                " error_code = COALESCE(?, error_code),"
                " error_detail_redacted = COALESCE(?, error_detail_redacted)"
                " WHERE update_id = ? AND status = ? AND revision = ?",
                (
                    next_status, _utc_now(), backup_id, error_code,
                    error_detail, plan["update_id"], plan["status"],
                    plan["revision"],
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrencyConflict(
                    f"update {plan['update_id']} moved concurrently "
                    f"(expected {plan['status']} rev {plan['revision']})"
                )
        finally:
            conn.close()
        return self.get_plan(plan["update_id"])

    # -- step journal (R-M12) ---------------------------------------------

    def record_step(
        self,
        update_id: str,
        step_no: int,
        step_name: str,
        status: str,
        *,
        evidence: dict | None = None,
        error_code: str | None = None,
        attempt: int = 1,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO update_step (update_id, step_no,"
                " step_name, status, started_at_utc, completed_at_utc,"
                " attempt, evidence_json, error_code)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    update_id, step_no, step_name, status, _utc_now(),
                    _utc_now() if status in ("ok", "failed", "skipped")
                    else None,
                    attempt,
                    json.dumps(evidence or {}, ensure_ascii=False),
                    error_code,
                ),
            )
        finally:
            conn.close()

    def steps(self, update_id: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT step_no, step_name, status, attempt, evidence_json,"
                " error_code FROM update_step WHERE update_id = ?"
                " ORDER BY step_no, attempt",
                (update_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "step_no": r[0], "step_name": r[1], "status": r[2],
                "attempt": r[3], "evidence": json.loads(r[4]),
                "error_code": r[5],
            }
            for r in rows
        ]

    # -- installed releases ------------------------------------------------

    def record_release(
        self,
        *,
        release_id: str,
        version: str,
        commit_sha: str,
        platform_name: str,
        architecture: str,
        install_path: str,
        status: str,
        manifest_sha256: str,
        state_schema: dict,
        rollback: dict | None = None,
    ) -> None:
        schema_payload = dict(state_schema)
        if rollback is not None:
            schema_payload["_rollback"] = dict(rollback)
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO installed_release (release_id,"
                " version, commit_sha, platform, architecture, install_path,"
                " activated_at_utc, status, manifest_sha256,"
                " state_schema_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    release_id, version, commit_sha, platform_name,
                    architecture, install_path, _utc_now(), status,
                    manifest_sha256, json.dumps(schema_payload),
                ),
            )
        finally:
            conn.close()

    def set_release_status(self, release_id: str, status: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE installed_release SET status = ?,"
                " activated_at_utc = ? WHERE release_id = ?",
                (status, _utc_now(), release_id),
            )
        finally:
            conn.close()

    def release_by_status(self, status: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT release_id, version, commit_sha, platform,"
                " architecture, install_path, activated_at_utc, status,"
                " manifest_sha256, state_schema_json FROM installed_release"
                " WHERE status = ? ORDER BY activated_at_utc DESC LIMIT 1",
                (status,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        keys = (
            "release_id", "version", "commit_sha", "platform",
            "architecture", "install_path", "activated_at_utc", "status",
            "manifest_sha256",
        )
        record = dict(zip(keys, row[:9], strict=True))
        try:
            parsed_schema = json.loads(row[9]) if row[9] else {}
        except ValueError:
            parsed_schema = {}
        if not isinstance(parsed_schema, dict):
            parsed_schema = {}
        raw_rollback = parsed_schema.pop("_rollback", None)
        record["state_schema"] = parsed_schema
        record["rollback"] = dict(raw_rollback) if isinstance(raw_rollback, dict) else {}
        return record

    def list_releases(self) -> list[dict]:
        """Every recorded release's id, install path and status."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT release_id, install_path, status FROM installed_release"
            ).fetchall()
        finally:
            conn.close()
        return [
            {"release_id": row[0], "install_path": row[1], "status": row[2]}
            for row in rows
        ]

    def accepted_versions(self) -> tuple[str, ...]:
        """Installed releases remain the monotonic floor after rollback."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT version FROM installed_release WHERE status != 'failed'"
            ).fetchall()
        finally:
            conn.close()
        return tuple(row[0] for row in rows)

    def commit_activation(
        self, *, expected_active_id: str | None,
        target_release_id: str, new_release: dict | None = None,
    ) -> None:
        """Change both release statuses in one SQLite transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT release_id FROM installed_release WHERE status = 'active'"
            ).fetchone()
            if (active[0] if active else None) != expected_active_id:
                raise ConcurrencyConflict("active release changed during activation")
            if expected_active_id:
                conn.execute(
                    "UPDATE installed_release SET status = 'previous' WHERE release_id = ?",
                    (expected_active_id,),
                )
            if new_release is None:
                changed = conn.execute(
                    "UPDATE installed_release SET status = 'active', activated_at_utc = ?"
                    " WHERE release_id = ? AND status = 'previous'",
                    (_utc_now(), target_release_id),
                )
                if changed.rowcount != 1:
                    raise UpdateError("rollback release is no longer previous")
            else:
                schema_payload = dict(new_release["state_schema"])
                if new_release.get("rollback") is not None:
                    schema_payload["_rollback"] = dict(new_release["rollback"])
                conn.execute(
                    "INSERT INTO installed_release (release_id, version, commit_sha,"
                    " platform, architecture, install_path, activated_at_utc, status,"
                    " manifest_sha256, state_schema_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                    (
                        target_release_id, new_release["version"],
                        new_release["commit_sha"], new_release["platform_name"],
                        new_release["architecture"], new_release["install_path"],
                        _utc_now(), new_release["manifest_sha256"],
                        json.dumps(schema_payload),
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()
