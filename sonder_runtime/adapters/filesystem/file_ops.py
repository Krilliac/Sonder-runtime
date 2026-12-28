"""Guarded filesystem operations for Sonder tools.

Default policy is intentionally conservative: read/write/delete are limited to
approved roots, file sizes are bounded, and deletes dry-run unless explicitly
confirmed. Broader system access requires an explicit bypass decision by the
server layer.
"""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

import ast
import contextlib
import contextvars
import fnmatch
import functools
import hashlib
import importlib.machinery
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import textwrap
import threading
import time
from bisect import bisect_left
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import sonder_runtime.adapters.git_discovery as git_discovery
import sonder_runtime.adapters.filesystem.operator_only_paths as _operator_only
import sonder_runtime.adapters.filesystem.path_aliases as _path_aliases
from sonder_runtime.platform import paths as runtime_paths
from sonder_runtime.platform.policy_roots import (
    EXTENDED_LOCAL_RE as _EXTENDED_LOCAL_RE,
    try_parse_policy_root as _parse_policy_root,
)
from sonder_runtime.adapters.security.control_plane_paths import live_control_plane_inventory
from sonder_runtime.adapters.filesystem.intent_executor import (
    execute_delete as _execute_delete_intent,
    same_identity as _same_identity,
)
from sonder_runtime.application.security.race_resistant_paths import (
    DestructiveTargetLimits,
    PlatformCapabilityError,
    RaceResistanceError,
    check_destructive_targets,
)

# Preserve the packaged filesystem adapter's historical attribute shape while
# callers migrate from the old root ``sonder_paths`` name.  This is an alias
# to the canonical platform module, not a second path implementation.
sonder_paths = runtime_paths


MAX_READ_BYTES = 256_000
MAX_WRITE_BYTES = 1_000_000
MAX_TRANSFER_BYTES = 64 * 1024 * 1024
MAX_BATCH_FILES = 32
MAX_BATCH_BYTES = 4_000_000
MAX_BATCH_SNAPSHOT_BYTES = 4_000_000
MAX_BATCH_JSON_BYTES = MAX_BATCH_BYTES + 128_000
MAX_FIND_RESULTS = 200
# Ceiling on the pre-write/pre-delete snapshot decode (see _read_text_if_file).
MAX_SNAPSHOT_BYTES = MAX_WRITE_BYTES
SNAPSHOT_CHUNK_BYTES = 1 << 16
DEFAULT_ROOTS_FILE = "file_roots.local"
CONTROL_CONFIG_FILES = {
    "file_roots.local", "permissions.json", "workflows.json",
    "emotion_vectors.json", "system_profile.md",
    # The persisted autonomy mode. Raising it is attended-only
    # (permission_modes.unattended_escalation_refusal); a mutation-class write
    # of this file would restore ``auto`` at the next start and bypass that.
    "permission_mode.json",
}
SECRET_FILES = {
    ".credentials.json", ".netrc", ".token", "auth.json",
    "credentials.json", "secrets.json", "token.json",
    # OpenSSH private keys carry no secret suffix.
    "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk", "id_rsa",
}
# Each secret-name list is split in two: the BASE rules that existed before the
# token-store coverage change, and the ADDED rules. Archive extraction refuses
# on the base rules only (see ``_is_base_secret_path``); every other guard uses
# the union. ``_is_secret_path(x) == _is_base_secret_path(x) or added(x)``.
BASE_SECRET_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx"})
ADDED_SECRET_SUFFIXES = frozenset({".kdbx"})
SECRET_SUFFIXES = set(BASE_SECRET_SUFFIXES | ADDED_SECRET_SUFFIXES)
BASE_SENSITIVE_READ_DIRECTORIES = frozenset({
    ".git", ".ssh", ".aws", ".azure", ".gnupg", ".kube",
})
ADDED_SENSITIVE_READ_DIRECTORIES = frozenset({".gcloud"})
SENSITIVE_READ_DIRECTORIES = set(
    BASE_SENSITIVE_READ_DIRECTORIES | ADDED_SENSITIVE_READ_DIRECTORIES
)
# Credential stores the direct read tools (file_read, file_read_range,
# data_inspect, image_inspect, file_copy/move sources) deny by default even
# inside an allowed root, and even with a developer token or bypass: a key
# pair or cloud credential is never ordinary workspace content. The one way
# to read one is an operator-configured root that *names* it -- the store's
# directory itself (``~/.ssh``), a path inside it, or the exact file
# (``/proj/.env``) listed in ``file_roots.local`` or ``SONDER_FILE_ROOTS``.
# See ``credential_read_component``.
CREDENTIAL_READ_DIRECTORIES = frozenset({
    ".ssh", ".aws", ".azure", ".gcloud", ".gnupg", ".kube",
})
BASE_CREDENTIAL_READ_FILES = frozenset({
    ".netrc", "_netrc", ".git-credentials", ".pgpass",
    "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk", "id_rsa",
})
ADDED_CREDENTIAL_READ_FILES = frozenset({
    # Package-registry / tool tokens and cluster credentials, by well-known name.
    ".npmrc", ".pypirc", "kubeconfig", ".terraformrc", "terraform.rc",
    "credentials.tfrc.json", ".boto", ".s3cfg", ".htpasswd", ".vault-token",
    # GCP service-account key files and application-default credentials.
    "service-account.json", "service_account.json", "serviceaccount.json",
    "application_default_credentials.json",
})
CREDENTIAL_READ_FILES = BASE_CREDENTIAL_READ_FILES | ADDED_CREDENTIAL_READ_FILES
# Credential stores recognised by extension (password databases).
CREDENTIAL_READ_SUFFIXES = ADDED_SECRET_SUFFIXES
# (directory, file) pairs whose file is a credential store only in context.
CREDENTIAL_READ_PAIRS = frozenset({
    (".docker", "config.json"), (".git", "config"),
    (".cargo", "credentials.toml"), (".cargo", "credentials"),
    (".gem", "credentials"),
    (".m2", "settings.xml"), (".m2", "settings-security.xml"),
    # GitHub CLI on Windows: %APPDATA%/GitHub CLI/hosts.yml
    ("github cli", "hosts.yml"),
})
# Consecutive (directory, directory) pairs that are a credential store as a
# whole (``~/.config/gcloud`` holds credentials.db and access_tokens.db), and
# (directory, directory, file) triples for a single token file in a shared
# directory (``~/.config/gh/hosts.yml``; ``gh/config.yml`` stays readable).
CREDENTIAL_READ_DIRECTORY_PAIRS = frozenset({
    (".config", "gcloud"),
    # Google Cloud SDK on Windows: %APPDATA%/gcloud (under .../AppData/Roaming).
    # Never the bare word "gcloud": that would refuse ordinary project folders.
    ("roaming", "gcloud"),
})
CREDENTIAL_READ_TRIPLES = frozenset({
    (".config", "gh", "hosts.yml"),
    (".config", "glab-cli", "config.yml"),
})
# TUF release-publisher private keys written by ``tools/tuf_repo.py`` under
# ``<repo>/keystore/<role>_<index>.json``. Classified as both secret and
# credential-store material only under a ``keystore`` parent so ordinary user
# files outside a TUF keystore remain unaffected.
_TUF_KEYSTORE_FILE_RE = re.compile(r"^(?:root|targets|snapshot|timestamp)_\d+\.json$")
# Sonder's own first-party packages below the install root. The mutation guard
# used to recognize Sonder modules only by ``parent == root``, which was true
# when every module sat directly in the install directory. The SPEC-3 Phase 5
# extraction moved live control logic into ``sonder_runtime`` and ``runtime``
# (which has no ``__init__.py`` so ``_has_package_init`` returns False). Both
# must stay protected against unauthenticated mutations.
RUNTIME_PACKAGE_DIRS = ("sonder_runtime", "runtime")
# First-party code outside that package which the runtime imports or runs:
# selfmod imports ``scripts.selfmod_linux_isolation``/``scripts.selfmod_oracle``
# into its own process, the nightly jobs execute ``scripts/*.py`` and
# ``scripts/run-nightly.ps1``, migrations run at store open, the pytest gate
# imports ``tools/tuf_repo.py`` and ``tests/conftest.py``. Any of these
# written by an ordinary mutation-class call is code execution with runtime
# privileges at the next run -- the same hole the root-level clause closes.
#
# The pytest gates collect ``testpaths = tests proposals`` (pytest.ini). pytest
# imports every test module, nested ``conftest.py`` and ``__init__`` there, and
# runs any ``test*.txt`` file as a doctest by default; tests also load their
# own fixture files. So every file in both trees (PYTEST_COLLECTED_DIRS) is
# protected, whatever its suffix, not only ``tests/conftest.py``.
#
# pytest's configuration decides what is collected and which plugins load
# (``addopts = -p <module>``, ``testpaths``, ``python_files``), so a config
# file it would pick up is code execution at the next gate. For each argument
# (the invocation directory when there are none) pytest checks that path and
# then each parent, nearest first, and uses the first file in it that holds
# pytest configuration, trying the names in PYTEST_CONFIG_FILES' order
# (pytest 9.2: ``_pytest/config/findpaths.py``, CONFIG_LOADERS_BY_NAME and
# locate_config). A bare ``python -m pytest`` from the root therefore reads
# the root's files, where a new ``pytest.toml`` outranks the existing
# ``pytest.ini``, and a targeted run (``pytest tests/test_x.py``) would read a
# ``tests/pytest.ini`` before the root's. These names are protected beside the
# root (matched case-insensitively), and every ``.ini``/``.cfg``/``.toml``
# file is protected inside the first-party code trees.
FIRST_PARTY_CODE_DIRS = ("scripts", "migrations", "tools", "tests", "proposals", "runtime", "packaging")
FIRST_PARTY_CODE_FILES = (("tests", "conftest.py"),)
PYTEST_COLLECTED_DIRS = ("tests", "proposals")
PYTEST_CONFIG_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
FIRST_PARTY_CONFIG_SUFFIXES = frozenset({".ini", ".cfg", ".toml"})
# Python binary/bytecode/import-hook extensions that shadow or load code when
# placed inside first-party runtime or tool directories.
FIRST_PARTY_BINARY_SUFFIXES = frozenset({".pyd", ".pyc", ".pyo", ".pyw", ".pth", ".so", ".dll"})
# Installed-distribution metadata. ``importlib.metadata`` scans every
# ``sys.path`` entry for children whose lower-cased name ends in one of these
# (``Lookup`` in ``importlib/metadata/__init__.py``), and ``python -m pytest``
# from the root puts the root on ``sys.path``. pytest then loads every
# ``[pytest11]`` entry point it finds there as a plugin before collection, with
# no config change, so such a directory beside the root names a module (for
# example one in a namespace portion, see ``_is_root_import_path``) that runs at
# the next gate. A direct child of the root with one of these suffixes, and
# everything inside it, is protected.
DISTRIBUTION_METADATA_SUFFIXES = (".dist-info", ".egg-info")
# What the import system loads as a module from a directory on ``sys.path``:
# source (``.py``, and ``.pyw`` on Windows), cached bytecode (``__pycache__``)
# and extension modules. The install root is ``sys.path[0]`` for the runtime
# and its scripts, so any of these in the root, or in a top-level regular
# package under it, shadows or replaces a module the runtime imports. Built
# from this interpreter's own loader suffixes (reduced to the last dotted part,
# which is what ``Path.suffix`` compares: ``.cp312-win_amd64.pyd`` -> ``.pyd``)
# plus every platform's spelling, so a guard decision never depends on which
# platform the runtime happens to run on.
PYTHON_MODULE_SUFFIXES = frozenset(
    {"." + suffix.rsplit(".", 1)[-1].casefold() for suffix in importlib.machinery.all_suffixes()}
    | {".py", ".pyw", ".pyc", ".pyd", ".so"}
)
# The runtime's own interpreter environment under the install root. A ``.pth``
# or ``sitecustomize.py`` in its site-packages, or any module there, runs in
# the runtime process at the next start.
INTERPRETER_ENVIRONMENT_DIRS = ("venv", ".venv")
_INTERPRETER_LIBRARY_KEYS = ("stdlib", "platstdlib", "purelib", "platlib")
# Package data the runtime loads as policy (model_tool_policy.json holds the
# tool-lane floor). It replaced Python constants that the ``.py`` clause below
# protected, so it keeps that protection whatever its suffix.
RUNTIME_PACKAGE_DATA_DIR = Path(__file__).resolve().parents[1] / "data"
# Launchers and scripts a host shell runs directly.
EXECUTABLE_SCRIPT_SUFFIXES = frozenset({".py", ".pyw", ".cmd", ".bat", ".ps1", ".psm1", ".sh"})
# Repository metadata a later git command executes from (hooks, config with
# core.fsmonitor / filter / diff / merge drivers). Never an ordinary mutation.
GIT_METADATA_DIRECTORIES = frozenset({".git"})
_BATCH_WRITE_LOCK = threading.RLock()


class BatchWriteError(RuntimeError):
    """A rejected or rolled-back multi-file write with structured details."""

    def __init__(self, message: str, report: dict):
        super().__init__(message)
        self.report = report


def _line_count(text: str) -> int:
    if not text:
        return 0
    return len(text.splitlines()) or 1


def _read_text_if_file(path: Path) -> str | None:
    """Decoded contents of *path*, or ``None`` when it is too large to snapshot.

    This snapshot is line-delta bookkeeping, not data the caller asked for, so
    it must never cost more memory than the operation it annotates. It used to
    decode the whole existing file with no cap at all, on a path reachable with
    no credentials and no destructive intent: ``file_delete`` defaults to
    ``dry_run=True`` and still ran the snapshot before returning, and
    ``workspace_root()`` (which holds a 478 MB CUDA DLL under ``venv/``) is an
    unconditional allowed root. ``errors="replace"`` turns each invalid byte
    into U+FFFD, which forces CPython off its Latin-1 string representation, so
    478 MB of binary decoded to ~956 MB of UCS-2 held alongside the 478 MB
    source -- and ``_line_count`` then split it on every \\n, \\r, \\x0b, \\x0c,
    \\x85, U+2028 and U+2029 in that binary into a list of millions of strs. A
    few concurrent previews were enough to swap or OOM the server. The cap is
    ``MAX_WRITE_BYTES`` rather than something smaller so the equality and
    concatenation the callers do with this value stay exact for every input a
    write could actually produce.
    """
    if not path.exists() or not path.is_file():
        return ""
    try:
        if path.stat().st_size > MAX_SNAPSHOT_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _line_count_on_disk(path: Path) -> int:
    """Exact line count for *path* without holding the file in memory.

    Streams the bytes so an oversized file (the case where
    ``_read_text_if_file`` declines to decode) still reports a real count
    instead of a zero that reads like an empty file.
    """
    if not path.exists() or not path.is_file():
        return 0
    count = 0
    tail = b""
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(SNAPSHOT_CHUNK_BYTES)
                if not chunk:
                    break
                count += chunk.count(b"\n")
                tail = chunk[-1:]
    except OSError:
        return 0
    # A final line with no terminating newline still counts, matching
    # ``str.splitlines``.
    if tail and tail != b"\n":
        count += 1
    return count


def workspace_root() -> Path:
    """Sonder's own checkout: the base for relative paths with no project scope.

    This module used to live at the repository root, where "the directory of
    this file" *was* the checkout. The strangler migration moved it four
    levels down and the expression silently started naming
    ``sonder_runtime/adapters/filesystem`` -- measured 2026-09-03, when an
    agent's ``ledger/core.py`` resolved to a path inside the adapter package.
    The directory that contains the ``sonder_runtime`` package is the
    checkout (or the installed payload), so name it explicitly.
    """
    return Path(__file__).resolve().parents[3]


def inside_allowed_roots(path, extra_roots: str = "") -> bool:
    """Whether ``path`` lies inside a root the deployment already exposes."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, ValueError):
        return False
    return any(_is_inside(resolved, root) for root in allowed_roots(extra_roots))


def _validated_state_home() -> Path | None:
    """The validated local state home, or ``None`` when unsafe.

    Refuses UNC, device/NT, relative, and drive-root spellings lexically BEFORE
    any ``resolve()`` or filesystem call can open an SMB share; strips a valid
    local extended-length prefix (``\\\\?\\C:\\...``).
    """
    try:
        raw = runtime_paths.default_home()
    except (OSError, RuntimeError, ValueError):
        return None
    return _parse_policy_root(os.fspath(raw), expand_user=True)


def _split_roots(raw: str) -> list[Path]:
    roots: list[Path] = []
    for item in (raw or "").split(os.pathsep):
        parsed = _parse_policy_root(item)
        if parsed is not None:
            roots.append(parsed)
    return roots


def roots_file_path() -> Path:
    raw_configured = os.environ.get("SONDER_FILE_ROOTS_FILE", "")
    if raw_configured.strip():
        parsed = runtime_paths.try_parse_local_root(raw_configured, expand_user=True)
        if parsed is None:
            raise PermissionError(
                "refusing unsafe SONDER_FILE_ROOTS_FILE path "
                "(UNC, device/NT, relative, or drive-root spelling)"
            )
        return parsed
    home = _validated_state_home()
    if home is None:
        raise PermissionError(
            "refusing unsafe SONDER_HOME/SONDER_STATE_HOME path "
            "(UNC, device/NT, relative, or drive-root spelling)"
        )
    return home / DEFAULT_ROOTS_FILE


def _roots_from_file() -> list[Path]:
    try:
        lines = roots_file_path().read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    roots: list[Path] = []
    for line in lines:
        value = line.strip()
        if value and not value.startswith("#"):
            parsed = _parse_policy_root(value)
            if parsed is not None:
                roots.append(parsed)
    return roots


# Reach granted to the call in flight on this context: providers that answer
# with the extra roots a one-shot approval covered (see ``reach_scope``).
# Every root resolution goes through ``allowed_roots``, so a provider's roots
# are honoured everywhere and containment is still checked against them; no
# provider ever switches the check off the way ``bypass`` does.
_CALL_REACH: contextvars.ContextVar[tuple] = contextvars.ContextVar(
    "sonder_call_reach", default=(),
)
_MANAGED_ROOTS: contextvars.ContextVar[tuple] = contextvars.ContextVar(
    "sonder_managed_file_roots", default=(),
)


@contextlib.contextmanager
def managed_root_scope(provider):
    """Private host attenuation, checked live even for bypass file requests.

    Providers return the currently admitted project roots. Nested scopes only
    intersect authority; failures are never treated as missing restrictions.
    """
    if not callable(provider) or len(_MANAGED_ROOTS.get()) >= 16:
        raise PermissionError("bounded private managed root provider required")
    token = _MANAGED_ROOTS.set(_MANAGED_ROOTS.get() + (provider,))
    try:
        yield
    finally:
        _MANAGED_ROOTS.reset(token)


def _attenuate_managed_roots(roots):
    for provider in _MANAGED_ROOTS.get():
        values = provider()
        if not isinstance(values, tuple) or not 1 <= len(values) <= 16:
            raise PermissionError("current managed project roots unavailable")
        ceiling = []
        for value in values:
            if not isinstance(value, (str, Path)):
                raise PermissionError("invalid managed project root")
            path = Path(value)
            if not path.is_absolute() or not path.is_dir():
                raise PermissionError("managed project root unavailable")
            ceiling.append(path.resolve())
        roots = list(dict.fromkeys(
            child if child.is_relative_to(parent) else parent
            for parent in roots for child in ceiling
            if child.is_relative_to(parent) or parent.is_relative_to(child)
        ))
        if not roots:
            raise PermissionError("managed project has no current file grant")
    return roots


@contextlib.contextmanager
def reach_scope(provider):
    """Honour ``provider()``'s roots for the calls inside the body.

    ``provider`` is called at resolution time, not at entry, so a surface can
    install the scope around a whole call -- gate and handler -- and the
    roots appear only once the gate has actually spent an approval for the
    call. Installed by the surfaces that decide a call and by the native MCP
    surface; nothing a caller sends can install one.
    """
    token = _CALL_REACH.set(_CALL_REACH.get() + (provider,))
    try:
        yield
    finally:
        _CALL_REACH.reset(token)


def _reach_roots() -> list[Path]:
    roots: list[Path] = []
    for provider in _CALL_REACH.get():
        try:
            granted = provider()
        except Exception:
            continue
        roots.extend(_split_roots(granted if isinstance(granted, str) else ""))
    return roots


def allowed_roots(extra_roots: str = "") -> list[Path]:
    return _attenuate_managed_roots(_unattenuated_roots(extra_roots))


def _unattenuated_roots(extra_roots: str = "") -> list[Path]:
    """The granted roots before any managed-root scope narrows them.

    The project-folder protection reads these: a root that only a managed
    scope selected is the host's own admission, not a folder the user listed.
    """
    roots: list[Path] = [workspace_root()]
    home = _validated_state_home()
    if home is not None:
        roots.append(home)
    roots.extend(_split_roots(os.environ.get("SONDER_FILE_ROOTS", "")))
    roots.extend(_roots_from_file())
    roots.extend(_split_roots(extra_roots))
    roots.extend(_reach_roots())
    out: list[Path] = []
    for root in roots:
        parsed_pre = runtime_paths.try_parse_local_root(os.fspath(root), expand_user=True)
        if parsed_pre is None:
            continue
        try:
            resolved = parsed_pre.resolve()
        except OSError:
            resolved = _normalized_absolute(parsed_pre)
        parsed = _parse_policy_root(str(resolved), expand_user=False)
        if parsed is None:
            continue
        if parsed not in out:
            out.append(parsed)
    return out


def lane_grant_roots(configured=()) -> tuple[str, ...]:
    """The root set the local-owner agent lane context is scoped to.

    It is ``allowed_roots()`` minus the two roots no caller may be handed as a
    work area: the state home and Sonder's own checkout. What remains is the
    configured ``[state].workspace_roots`` (*configured*), ``SONDER_FILE_ROOTS``,
    the ``file_roots.local`` file and the default workspace root, so a folder
    that the read tools already reach is also a folder a lane may be scoped to.
    Whether a lane may *write* there is still decided per call by the
    permission mode and the caller's role, not by this list. A managed root
    scope in force narrows the set exactly as it narrows ``allowed_roots``.

    The local-owner lane context (``server._agent_lane_context``) is scoped to
    this set and also inherits the configured remote-Ollama consent
    (decision 14); a non-owner caller never reaches that context, so neither
    widens anyone else's reach. HTTP principals are NOT scoped to this set:
    ``serve._http_workspace_roots`` hands an admin caller only the configured
    ``[state].workspace_roots`` (resolved) and anyone else ``()``.
    """
    excluded: list[Path] = []
    excluded_candidates: list[Path] = [workspace_root()]
    home = _validated_state_home()
    if home is not None:
        excluded_candidates.append(home)
    for root in excluded_candidates:
        try:
            resolved_excluded = root.resolve()
        except OSError:
            resolved_excluded = _normalized_absolute(root)
        parsed_excluded = _parse_policy_root(str(resolved_excluded), expand_user=False)
        excluded.append(parsed_excluded if parsed_excluded is not None else resolved_excluded)
    explicit: list[Path] = []
    for item in configured or ():
        if item is None:
            continue
        parsed = _parse_policy_root(str(item))
        if parsed is not None:
            explicit.append(parsed)
    roots: list[Path] = []
    roots.extend(_split_roots(os.environ.get("SONDER_FILE_ROOTS", "")))
    roots.extend(_roots_from_file())
    default_root = None
    with contextlib.suppress(RuntimeError, OSError, ValueError):
        default_root = runtime_paths.default_workspace_root()
    if default_root is not None:
        parsed_default = _parse_policy_root(os.fspath(default_root))
        if parsed_default is not None and parsed_default.is_dir():
            roots.append(parsed_default)
    out: list[str] = []
    for root in explicit + roots:
        try:
            resolved = root.resolve()
        except OSError:
            resolved = _normalized_absolute(root)
        parsed_resolved = _parse_policy_root(str(resolved), expand_user=False)
        if parsed_resolved is None:
            continue
        text = str(parsed_resolved)
        # An operator's own [state].workspace_roots entry is kept as written;
        # only the ambient sources may not hand out the state home or checkout.
        if text in out or (root not in explicit and parsed_resolved in excluded):
            continue
        out.append(text)
    return tuple(str(root) for root in _attenuate_managed_roots([Path(text) for text in out]))


# An absolute path a prompt may name as its project directory: a drive path or
# a rooted POSIX path. The look-behinds keep URL schemes ("https://") and words
# joined by slashes ("and/or") from matching.
_NAMED_DIRECTORY = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|(?<![\w:./\\-])/)[^\s'\"<>|?*`]*"
)


def _unc_or_device(token: str) -> bool:
    """Whether *token* starts with two separators (UNC or device namespace)."""
    return len(token) >= 2 and token[0] in "/\\" and token[1] in "/\\"


def named_directory(text: str, roots: "tuple[object, ...] | list[object]" = ()) -> str:
    """The first directory *text* names inside *roots*, or ``""``.

    *roots* is the caller's own grant (for the HTTP surfaces
    ``serve._http_workspace_roots``: the configured ``[state].workspace_roots``
    for an owner/admin and ``()`` for anyone else), never ``allowed_roots()``, so prompt text can
    never select the state home or Sonder's checkout. Empty *roots* returns
    ``""`` without touching the filesystem.

    Prompt text is untrusted, so containment is decided on the lexical
    spelling BEFORE the filesystem is touched (as ``DelegationService`` does
    for a requested workspace). A token that is shorter than three
    characters, holds a NUL, starts with two separators (UNC or device path)
    or lies lexically outside every root is skipped without any I/O: the
    answer never depends on whether such a path exists, and prompt text can
    never make the host open a remote share. Only an in-root candidate is
    resolved, and the resolved directory must still lie inside the same
    roots (resolved) so a link beneath a root cannot lead out. Bypass mode
    widens nothing here.
    """
    granted = [str(root) for root in (roots or ()) if str(root).strip()]
    if not granted:
        return ""
    prefixes: tuple[str, ...] | None = None
    resolved_prefixes: tuple[str, ...] | None = None
    for match in _NAMED_DIRECTORY.finditer(str(text or "")):
        token = match.group(0).rstrip(".,;:)]}")
        if len(token) < 3 or "\0" in token or _unc_or_device(token):
            continue
        try:
            if prefixes is None:
                prefixes = tuple(
                    os.path.join(os.path.normcase(os.path.abspath(root)), "") for root in granted
                )
            lexical = os.path.join(os.path.normcase(os.path.abspath(token)), "")
        except (OSError, ValueError):
            continue
        if not lexical.startswith(prefixes):
            continue
        try:
            if resolved_prefixes is None:
                resolved_prefixes = tuple(
                    os.path.join(os.path.normcase(os.path.realpath(root)), "") for root in granted
                )
            resolved = os.path.realpath(os.path.abspath(token))
            inside = os.path.join(os.path.normcase(resolved), "").startswith(resolved_prefixes)
            if inside and os.path.isdir(resolved):
                return resolved
        except (OSError, ValueError):
            continue
    return ""


def bypass_enabled() -> bool:
    if os.environ.get("SONDER_FILE_BYPASS", "").strip().lower() in (
        "1", "true", "yes", "on"
    ):
        return True
    try:
        from sonder_runtime.adapters.security.permission_policy import permission_policy
        return bool(permission_policy.bypass_root_containment_active())
    except Exception:
        return False


def _normalized_absolute(path: Path) -> Path:
    """Absolute form of *path* with ``.``/``..`` collapsed lexically.

    This is the fallback every ``resolve()`` call in this module degrades to,
    and it exists because a bare ``Path.absolute()`` fallback makes containment
    *more permissive* than the ``resolve()`` it replaces. ``absolute()`` does
    not normalize ``..``, and ``_is_inside`` compares raw strings through
    ``os.path.commonpath``, which treats ``..`` as an ordinary path component --
    so ``<root>/../../../Windows/System32/config/SAM`` reads as *inside*
    ``<root>`` when ``resolve()`` would have placed it firmly outside.

    Lexical collapse is not symlink-aware, but on this branch ``resolve()`` has
    already failed so no symlink information is available at all. Collapsing can
    only move a path OUT of a root (``a/link/../..`` shortens), never into one,
    so the degraded branch is never weaker than the normal one. ``normpath``
    also clamps ``..`` at a drive or UNC share root exactly as ``resolve()``
    does, so the two agree on the escaping cases that matter here.
    """
    return Path(os.path.normpath(path.absolute()))


def _resolve_best_effort(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except OSError:
        return _normalized_absolute(path.expanduser())


def _safe_env_path(raw: str, *, base: Path) -> Path | None:
    """Resolve an env-supplied path override after refusing UNC/device/NT spellings."""
    raw_text = str(raw or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_text):
        return None
    text = raw_text.strip()
    if not text:
        return None
    try:
        cleaned = runtime_paths._strip_extended_or_refuse_prefixed(text)
        expanded = str(Path(cleaned).expanduser())
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in expanded):
            return None
        cleaned_expanded = runtime_paths._strip_extended_or_refuse_prefixed(expanded)
    except (RuntimeError, ValueError):
        return None
    candidate = Path(cleaned_expanded)
    if not candidate.is_absolute():
        candidate = base / candidate
    is_junction = getattr(os.path, "isjunction", None)
    for ancestor in (*reversed(candidate.parents), candidate):
        if ancestor.parent == ancestor:
            continue
        try:
            is_link = ancestor.is_symlink() or (
                is_junction is not None and is_junction(ancestor)
            )
        except OSError:
            return None
        if is_link:
            try:
                runtime_paths._strip_extended_or_refuse_prefixed(os.readlink(ancestor))
            except (OSError, ValueError):
                return None
    resolved = _resolve_best_effort(candidate)
    try:
        cleaned_resolved = runtime_paths._strip_extended_or_refuse_prefixed(os.fspath(resolved))
    except ValueError:
        return None
    return Path(cleaned_resolved)


def _workspace_config_path(env_name: str, default_name: str) -> Path:
    raw = os.environ.get(env_name, "")
    if raw.strip():
        resolved = _safe_env_path(raw, base=workspace_root())
        if resolved is not None:
            return resolved
    return _resolve_best_effort(workspace_root() / default_name)


def _control_plane_paths() -> set[Path]:
    root = _resolve_best_effort(workspace_root())
    home_candidate = _validated_state_home()
    home = _resolve_best_effort(home_candidate) if home_candidate is not None else None
    paths: set[Path] = {
        root / DEFAULT_ROOTS_FILE,
        root / "permissions.json",
        _workspace_config_path("SONDER_WORKFLOWS", "workflows.json"),
        _workspace_config_path("SONDER_EMOTION_VECTORS", "emotion_vectors.json"),
        _workspace_config_path("SONDER_SYSTEM_PROFILE", "system_profile.md"),
    }
    try:
        paths.add(_resolve_best_effort(roots_file_path()))
    except PermissionError:
        pass
    if home is not None:
        paths.add(home / "permissions.json")
    db_override = os.environ.get("SONDER_DB", "")
    if db_override.strip():
        db = _safe_env_path(db_override, base=Path.cwd())
        if db is not None:
            paths.update({
                db, Path(str(db) + "-wal"), Path(str(db) + "-shm"), Path(str(db) + "-journal"),
            })
    elif home is not None:
        db = home / "memory.db"
        paths.update({
            db, Path(str(db) + "-wal"), Path(str(db) + "-shm"), Path(str(db) + "-journal"),
        })
    paths.update({
        root / "memory.db", root / "memory.db-wal", root / "memory.db-shm", root / "memory.db-journal",
    })
    # Fanout receipts are executable runtime state: even a custom file name
    # must not turn them into an ordinary SQLite target.  Keep the override
    # resolution identical to SONDER_DB above so a relative override is also
    # protected at the process' actual working directory.
    fanout_override = os.environ.get("SONDER_FANOUT_DB", "")
    if fanout_override.strip():
        fanout_db = _safe_env_path(fanout_override, base=Path.cwd())
        if fanout_db is not None:
            paths.update({
                fanout_db, Path(str(fanout_db) + "-wal"), Path(str(fanout_db) + "-shm"), Path(str(fanout_db) + "-journal"),
            })
    elif home is not None:
        fanout_db = home / "fanout.db"
        paths.update({
            fanout_db, Path(str(fanout_db) + "-wal"), Path(str(fanout_db) + "-shm"), Path(str(fanout_db) + "-journal"),
        })
    paths.update({
        root / "fanout.db", root / "fanout.db-wal", root / "fanout.db-shm", root / "fanout.db-journal",
    })
    if home_candidate is not None:
        try:
            paths.update(live_control_plane_inventory().exact_files)
        except PermissionError:
            pass
    return {_resolve_best_effort(path) for path in paths}


def _is_secret_path(path: PurePath) -> bool:
    """True for a secret file name: the base rules plus the added token stores."""
    if _is_base_secret_path(path):
        return True
    return (
        path.name.lower() in ADDED_CREDENTIAL_READ_FILES
        or path.suffix.lower() in ADDED_SECRET_SUFFIXES
    )


def _is_base_secret_path(path: PurePath) -> bool:
    """The secret-name rules that existed before the token-store additions.

    Archive extraction refuses on exactly this predicate, so an archive that
    could be extracted before still can, and one that was refused still is.
    Names flagged only by the added rules (``.npmrc``, ``kubeconfig``, ...) are
    left to the read guard: ordinary repositories ship them.
    """
    name = path.name.lower()
    suffix = path.suffix.lower()
    # BASE_CREDENTIAL_READ_FILES is the original direct-read deny list; folding
    # it in here keeps archive/scan/compare exclusions from drifting behind it.
    if (
        name in SECRET_FILES
        or name in BASE_CREDENTIAL_READ_FILES
        or suffix in BASE_SECRET_SUFFIXES
    ):
        return True
    if name in {".env", ".envrc"} or name.startswith(".env.") or suffix == ".env":
        # ``secrets.env`` / ``prod.env`` / ``sonder.env`` carry the same
        # KEY=VALUE credentials as ``.env``; only the name differs.
        return True
    if path.parent.name.lower() == "keystore" and _TUF_KEYSTORE_FILE_RE.fullmatch(name):
        return True
    return (
        suffix in {".cfg", ".ini", ".json", ".toml", ".txt", ".yaml", ".yml"}
        and ("credential" in name or "secret" in name)
    )


def _protection_spelling(path: Path) -> Path:
    """The resolved, ordinary spelling the protection checks compare (``path_aliases.normal_spelling``).

    Raises ``ValueError`` or ``OSError`` for a spelling with no ordinary form;
    the callers below then treat the path as protected.
    """
    if _path_aliases.win32_alias_component(path):
        raise ValueError("path uses another spelling of a Windows file name")
    return _path_aliases.normal_spelling(_resolve_best_effort(path))


_POLICY_SNAPSHOT: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    "sonder_read_policy_snapshot", default=None,
)


@contextlib.contextmanager
def read_policy_snapshot():
    """Resolve the control-plane inventory once for the read checks in the body.

    ``resolve_repository_read_path`` re-derives the live control-plane inventory
    on every call (hundreds of path resolutions, ~150 ms), which makes a scan that
    guards thousands of files unusable. Inside this scope the inventory and the
    exact control files are resolved once, at entry, and reused. Nothing else is
    relaxed: every other check still runs per path. A control path that changes
    while the scope is open is not seen until the next scope, so keep it to one
    bounded read-only operation. Scopes do not nest; an inner one reuses the outer
    snapshot. Failures at entry propagate and no snapshot is installed.
    """
    if _POLICY_SNAPSHOT.get() is not None:
        yield
        return
    snapshot = (_control_plane_paths(), live_control_plane_inventory(), {})
    token = _POLICY_SNAPSHOT.set(snapshot)
    try:
        yield
    finally:
        _POLICY_SNAPSHOT.reset(token)


def _current_control_paths() -> set[Path]:
    snapshot = _POLICY_SNAPSHOT.get()
    return snapshot[0] if snapshot is not None else _control_plane_paths()


def _current_control_inventory():
    snapshot = _POLICY_SNAPSHOT.get()
    return snapshot[1] if snapshot is not None else live_control_plane_inventory()


def _is_sensitive_control_path(path: Path, *, allow_added_token_stores: bool = False) -> bool:
    try:
        path = _protection_spelling(path)
    except (OSError, ValueError):
        return True  # a namespace with no ordinary spelling cannot be judged by name
    name = path.name.lower()
    secret_match = _is_base_secret_path(path) if allow_added_token_stores else _is_secret_path(path)
    return (
        path in _current_control_paths()
        or _current_control_inventory().protects(path)
        or name in CONTROL_CONFIG_FILES
        or name in {
            "memory.db", "memory.db-wal", "memory.db-shm",
            # Durable fanout receipts contain sealed execution state.  They
            # are runtime control state, never user data for sqlite_mutate.
            "fanout.db", "fanout.db-wal", "fanout.db-shm",
        }
        or secret_match
    )


def _alias_anchor_directories() -> set[Path]:
    """Directories an alias is mapped back through (``path_aliases.local_equivalent``)."""
    anchors = {path.parent for path in _control_plane_paths()}
    anchors.update({_resolve_best_effort(RUNTIME_PACKAGE_DATA_DIR), _resolve_best_effort(workspace_root())})
    return anchors


def _identity_protected_files() -> set[Path]:
    """The exact protected files a hard link or a UNC alias is compared with by identity."""
    files = set(_control_plane_paths())
    try:
        files.update(entry for entry in _resolve_best_effort(RUNTIME_PACKAGE_DATA_DIR).iterdir() if entry.is_file())
    except OSError:
        pass
    return files


def _is_protected_mutation_path(path: Path, *, allow_added_token_stores: bool = False) -> bool:
    """Whether ``path`` is protected control-plane state, under any of its names.

    Decided by name first.  A path a name check can miss (a UNC spelling, or a
    file with several hard links; ``path_aliases.may_alias``) is mapped back
    to its ordinary name through a known directory and compared by file
    identity with the exact protected files.
    """
    try:
        path = _protection_spelling(path)
    except (OSError, ValueError):
        return True  # a namespace with no ordinary spelling cannot be judged by name
    if _is_protected_by_name(path, allow_added_token_stores=allow_added_token_stores):
        return True
    if not _path_aliases.may_alias(path):
        return False
    local = _path_aliases.local_equivalent(path, _alias_anchor_directories())
    if local is not None and local != path and _is_protected_by_name(
        local, allow_added_token_stores=allow_added_token_stores
    ):
        return True
    return _path_aliases.same_file_as_any(path, _identity_protected_files())


_EXACT_MODULE_SUFFIXES: tuple[str, ...] = tuple(
    sorted(set(importlib.machinery.all_suffixes()) | set(PYTHON_MODULE_SUFFIXES))
)


def _has_package_init(directory: Path) -> bool:
    return any((directory / ("__init__" + suffix)).is_file() for suffix in _EXACT_MODULE_SUFFIXES)


@functools.lru_cache(maxsize=1)
def _namespace_site_dirs() -> tuple[Path, ...]:
    """Directories where an installed distribution can place a top-level namespace portion.

    sysconfig's ``purelib`` and ``platlib``, the user site when it is enabled,
    and ``site.getsitepackages()`` for the active prefix and for
    ``sys.base_prefix``. A distribution installs a PEP 420 portion directly in
    one of these. ``sys.prefix``/``sys.base_prefix`` themselves (which
    ``getsitepackages`` returns on Windows), the stdlib, ``DLLs``, ``include``
    and ``Scripts`` are dropped: their children (``Lib``, ``tcl``, ``Doc``,
    ``libs``, ...) are interpreter layout, not installed packages.

    Directories reached only through a ``.pth`` line (pywin32's
    ``site-packages\\win32`` and ``win32\\lib``, an editable install's source
    tree) and other ``sys.path`` entries are not added: a distribution's
    namespace portion lives directly in purelib/platlib, and the children of a
    ``.pth`` interior directory (``lib``, ``libs``, ``include``, ``test``) are
    ordinary names a nested project uses. A ``.pth`` directory that is itself
    one of the site directories above still counts, and the ``.pth``-added
    directory itself, when it sits directly in a site directory with no
    ``__init__`` (``site-packages\\win32``), is a portion like any other.
    """
    import site
    import sysconfig

    paths = sysconfig.get_paths()
    found: list[str] = [paths[key] for key in ("purelib", "platlib") if paths.get(key)]
    if getattr(site, "ENABLE_USER_SITE", False):
        found.append(site.getusersitepackages())
    getsitepackages = getattr(site, "getsitepackages", None)
    if getsitepackages is not None:
        found.extend(getsitepackages())
        found.extend(getsitepackages([sys.base_prefix]))
    layout = [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
    layout.extend(
        paths[key]
        for key in ("stdlib", "platstdlib", "include", "platinclude", "scripts", "data")
        if paths.get(key)
    )
    layout.extend(os.path.join(prefix, "DLLs") for prefix in (sys.prefix, sys.base_prefix))
    excluded = {os.path.normcase(str(_resolve_best_effort(Path(item)))) for item in layout}
    seen: set[str] = set()
    places: list[Path] = []
    for item in found:
        place = _resolve_best_effort(Path(item))
        key = os.path.normcase(str(place))
        if key in excluded or key in seen:
            continue
        seen.add(key)
        places.append(place)
    return tuple(places)


def _import_case_relaxed() -> bool:
    """Whether FileFinder matches names case-insensitively in this environment.

    Mirrors ``importlib._bootstrap_external._relax_case``: only on Windows,
    Cygwin and macOS, only when ``PYTHONCASEOK`` is set and ``-E`` is not.
    """
    return (
        sys.platform.startswith(("win", "cygwin", "darwin"))
        and not sys.flags.ignore_environment
        and "PYTHONCASEOK" in os.environ
    )


def _directory_mtime_ns(place: Path) -> int | None:
    try:
        return os.stat(place).st_mtime_ns
    except (OSError, ValueError):
        return None


def _normalize_import_filename(file_name: str) -> str:
    """Match ``FileFinder._fill_cache()`` suffix lowercasing on Windows."""
    if not sys.platform.startswith("win"):
        return file_name
    stem, dot, suffix = file_name.partition(".")
    return f"{stem}.{suffix.lower()}" if dot else file_name


def _module_name_of(file_name: str, suffixes: tuple[str, ...]) -> str | None:
    """The module a file named ``file_name`` provides to FileFinder, or None."""
    normalized = _normalize_import_filename(file_name)
    for suffix in suffixes:
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            return normalized[: -len(suffix)]
    return None


def _classify_site_directory(directory: str, suffixes: tuple[str, ...], init_names: frozenset[str]) -> str:
    """Classify a site-directory child: ``"regular"``, ``"portion"`` or ``""``.

    ``"regular"`` is a directory with an ``__init__`` module file (a regular
    package); ``"portion"`` is a PEP 420 namespace portion.

    A portion holds at least one module file or subpackage directory and no
    ``__init__`` module file. The ``__init__`` stat FileFinder does is
    case-insensitive on Windows, and ``FileFinder._fill_cache()`` lowercases
    filename suffixes after the first ``.`` on Windows, so both are mirrored
    here.
    """
    fold = os.name == "nt"
    has_content = False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                try:
                    is_file = entry.is_file()
                    is_dir = not is_file and entry.is_dir()
                except OSError:
                    continue
                if is_file and (name.casefold() if fold else name) in init_names:
                    return "regular"
                if has_content:
                    continue
                if is_dir:
                    has_content = name.isidentifier() and name != "__pycache__"
                elif is_file:
                    has_content = _normalize_import_filename(name).endswith(suffixes)
    except (OSError, ValueError):
        return ""
    return "portion" if has_content else ""


# Per-place top-level site-directory listing cache:
# {normcase_place: (mtime_ns, exact_dirs, lower_dirs, exact_modules, lower_modules)}
_SiteListing = tuple[
    int | None,
    frozenset[str],
    dict[str, tuple[str, ...]],
    frozenset[str],
    frozenset[str],
]
_SITE_LISTING_CACHE: dict[str, _SiteListing] = {}


def _scan_site_directory_listing(
    place: Path,
    stamp: int | None,
    suffixes: tuple[str, ...],
) -> _SiteListing:
    exact_dirs: set[str] = set()
    lower_dirs_map: dict[str, list[str]] = {}
    exact_modules: set[str] = set()
    lower_modules: set[str] = set()
    try:
        with os.scandir(place) as entries:
            listing = list(entries)
    except (OSError, ValueError):
        return (stamp, frozenset(), {}, frozenset(), frozenset())
    for entry in listing:
        name = entry.name
        try:
            is_dir = entry.is_dir()
            is_file = not is_dir and entry.is_file()
        except OSError:
            continue
        if is_file:
            module = _module_name_of(name, suffixes)
            if module is not None:
                exact_modules.add(module)
                lower_modules.add(module.lower())
            continue
        if not is_dir or not name.isidentifier() or name == "__pycache__":
            continue
        exact_dirs.add(name)
        lower_dirs_map.setdefault(name.lower(), []).append(name)
    return (
        stamp,
        frozenset(exact_dirs),
        {k: tuple(v) for k, v in lower_dirs_map.items()},
        frozenset(exact_modules),
        frozenset(lower_modules),
    )


def _site_directory_listing(place: Path, suffixes: tuple[str, ...]) -> _SiteListing:
    """Top-level directory and module-file names in ``place``, revalidated via ``st_mtime_ns``.

    Inside ``read_policy_snapshot()``, each site directory is stat'ed at most
    once per snapshot so bulk scans stay O(1) per file. Outside a snapshot
    (including every mutation call), ``os.stat(place)`` always runs so newly
    installed distributions are visible immediately with no blind TTL window.
    """
    place_key = os.path.normcase(str(place))
    snapshot = _POLICY_SNAPSHOT.get()
    snapshot_cache = snapshot[2] if snapshot is not None and len(snapshot) > 2 else None
    if snapshot_cache is not None and place_key in snapshot_cache:
        return snapshot_cache[place_key]
    stamp = _directory_mtime_ns(place)
    cached = _SITE_LISTING_CACHE.get(place_key)
    if cached is not None and cached[0] == stamp:
        listing = cached
    else:
        listing = _scan_site_directory_listing(place, stamp, suffixes)
        _SITE_LISTING_CACHE[place_key] = listing
    if snapshot_cache is not None:
        snapshot_cache[place_key] = listing
    return listing


def _matches_namespace_in_group(
    name: str,
    group: list[tuple[Path, _SiteListing]],
    *,
    relaxed: bool,
    suffixes: tuple[str, ...],
    init_names: frozenset[str],
) -> bool:
    """Whether ``name`` is an unshadowed PEP 420 portion across ``group``."""
    lookup = name.lower() if relaxed else name
    has_portion = False
    for place, listing in group:
        _stamp, exact_dirs, lower_dirs, exact_modules, lower_modules = listing
        if lookup in (lower_modules if relaxed else exact_modules):
            return False
        matched_dirs = lower_dirs.get(lookup, ()) if relaxed else ((name,) if name in exact_dirs else ())
        for entry_name in matched_dirs:
            kind = _classify_site_directory(str(place / entry_name), suffixes, init_names)
            if kind == "regular":
                return False
            if kind == "portion":
                has_portion = True
    return has_portion


def _is_installed_namespace_package(name: str, root: Path) -> bool:
    """Whether top-level directory ``name`` under ``root`` joins an installed namespace package.

    A directory under ``root`` with no ``__init__`` becomes the leading
    portion of namespace package ``name`` when ``python -m pytest`` puts the
    root first on ``sys.path``, so it can add or shadow submodules of an
    installed namespace package (the venv's ``opentelemetry``, which ``mcp``
    imports). ``name`` is the directory's on-disk spelling (the caller passes
    a resolved path) and is matched the way FileFinder matches it: exactly,
    or lower-cased under ``PYTHONCASEOK``. Only portions in the site
    directories count (``_namespace_site_dirs()``).

    Top-level listings per site directory are cached by ``st_mtime_ns`` (and
    once per ``read_policy_snapshot``); whenever ``name`` matches an existing
    site-directory child, that child is classified live on disk so in-place
    transitions (adding the first module or removing ``__init__.py``) are seen
    immediately. Active ``sys.path`` site directories and inactive site
    directories (such as ``sys.base_prefix`` site-packages in an isolated venv)
    are evaluated separately so a regular package in an inactive site directory
    cannot falsely shadow an active venv namespace portion.
    """
    if not name.isidentifier() or name.casefold() == "__pycache__":
        return False
    relaxed = _import_case_relaxed()
    places = tuple(place for place in _namespace_site_dirs() if not _is_inside(root, place))
    if not places:
        return False
    suffixes = tuple(importlib.machinery.all_suffixes())
    lookup = name.lower() if relaxed else name
    place_listings = [(place, _site_directory_listing(place, suffixes)) for place in places]
    if not any(
        (lookup in listing[2]) if relaxed else (lookup in listing[1])
        for _place, listing in place_listings
    ):
        return False
    fold = os.name == "nt"
    init_names = frozenset(
        ("__init__" + suffix).casefold() if fold else "__init__" + suffix for suffix in suffixes
    )
    active_sys_path = {
        os.path.normcase(str(_resolve_best_effort(Path(entry))))
        for entry in sys.path
        if entry
    }
    active_group = [
        item for item in place_listings if os.path.normcase(str(item[0])) in active_sys_path
    ]
    inactive_group = [
        item for item in place_listings if os.path.normcase(str(item[0])) not in active_sys_path
    ]
    if active_group and _matches_namespace_in_group(
        name, active_group, relaxed=relaxed, suffixes=suffixes, init_names=init_names
    ):
        return True
    if inactive_group and _matches_namespace_in_group(
        name, inactive_group, relaxed=relaxed, suffixes=suffixes, init_names=init_names
    ):
        return True
    return False


def _is_root_import_path(path: Path, root: Path) -> bool:
    """Whether ``path`` is a module the runtime can import from the install root.

    True for a module, its cached bytecode or an extension module directly in
    the root, anything of that kind in a first-party code directory or the
    runtime package, the ``__init__`` that would make a new top-level directory
    a regular package, every module inside an existing top-level regular
    package (one with an ``__init__`` module), and every module (including
    ``__pycache__`` bytecode and subpackage ``__init__`` files) inside a
    top-level directory whose exact name is a PEP 420 namespace portion
    installed in a site directory (``_is_installed_namespace_package``; the
    interpreter layout under ``sys.prefix``/``sys.base_prefix`` and
    directories reached only through a ``.pth`` line do not count).

    An ordinary nested user project with no top-level ``__init__`` whose
    top-level directory is not the name of an installed namespace portion
    (``lib``, ``doc``, ``include``, ``tcl``, ...) stays editable. This guard
    also protects pytest config names beside the root and in the first-party
    code trees, and ``*.dist-info``/``*.egg-info`` directories beside the root
    (``DISTRIBUTION_METADATA_SUFFIXES``); importing
    an unrelated new namespace-only name explicitly (for example via an
    optional import or ``PYTEST_ADDOPTS``), or metadata/config outside the root
    and first-party trees, remain outside this path guard.
    """
    if path.suffix.casefold() not in PYTHON_MODULE_SUFFIXES:
        return False
    directory = path.parent
    if directory.name.casefold() == "__pycache__":
        directory = directory.parent
    if directory == root:
        return True
    if any(_is_inside(path, root / name) for name in (*RUNTIME_PACKAGE_DIRS, *FIRST_PARTY_CODE_DIRS)):
        return True
    try:
        package = root / directory.relative_to(root).parts[0]
    except ValueError:
        return False
    # The import system finds a package's ``__init__`` with a case-insensitive
    # stat on Windows (``pkg/__INIT__.py`` makes ``pkg`` a regular package),
    # and under any module suffix (``__init__.pyw``, ``__init__.pyc``, ...).
    if directory == package and path.name.split(".", 1)[0].casefold() == "__init__":
        return True
    if _has_package_init(package):
        return True
    return _is_installed_namespace_package(package.name, root)


@functools.lru_cache(maxsize=1)
def _interpreter_library_dirs() -> tuple[Path, ...]:
    """The running interpreter's library directories.

    The base installation (``sys.base_prefix``, which holds the stdlib, and on
    Windows the ``DLLs`` directory and the prefix itself that ``sys.path``
    lists), the active venv, sysconfig's stdlib and site-packages paths, and
    the user site when it is enabled. Other ``sys.path`` entries are not added.
    """
    import site
    import sysconfig

    found: list[str] = [sys.base_prefix]
    if sys.prefix != sys.base_prefix:
        found.append(sys.prefix)
    paths = sysconfig.get_paths()
    found.extend(paths[key] for key in _INTERPRETER_LIBRARY_KEYS if paths.get(key))
    if getattr(site, "ENABLE_USER_SITE", False):
        found.append(site.getusersitepackages())
    return tuple(_resolve_best_effort(Path(item)) for item in found)


def _is_interpreter_environment_path(path: Path) -> bool:
    """Whether writing ``path`` changes code the runtime's interpreter loads at start.

    ``<root>/venv`` and ``<root>/.venv`` as a whole, and the running
    interpreter's library directories (``_interpreter_library_dirs``). A
    directory that holds the install root itself is skipped, so an unusual
    layout never puts the whole workspace under this rule. Kept outside
    ``_is_protected_mutation_path`` so reading library source stays allowed,
    and enforced across mutation guards (single-file mutations, recursive
    delete, batch preflight, archive extraction, patch and formatter scopes).
    """
    root = _resolve_best_effort(workspace_root())
    places = [root / name for name in INTERPRETER_ENVIRONMENT_DIRS]
    places.extend(place for place in _interpreter_library_dirs() if not _is_inside(root, place))
    return any(_is_inside(path, place) for place in places)


def _is_protected_interpreter_environment(path: Path) -> bool:
    """Spelling-safe interpreter-environment check that fails closed on odd namespaces."""
    try:
        spelled = _protection_spelling(path)
    except (OSError, ValueError):
        return True
    return _is_interpreter_environment_path(spelled)


def _is_protected_by_name(path: Path, *, allow_added_token_stores: bool = False) -> bool:
    if _is_sensitive_control_path(path, allow_added_token_stores=allow_added_token_stores):
        return True
    if _is_inside(path, _resolve_best_effort(RUNTIME_PACKAGE_DATA_DIR)):
        return True
    return _is_runtime_code_by_name(path, _resolve_best_effort(workspace_root()))


def _is_runtime_code_path(path: Path) -> bool:
    """Whether writing ``path`` creates or changes code the runtime imports or runs.

    The code clauses of the mutation guard alone (root and first-party modules
    and scripts, top-level regular packages, portions of installed PEP 420
    namespace packages, every file under ``tests``/``proposals``, the pytest
    configuration names beside the root, any ``.ini``/``.cfg``/``.toml`` in
    the first-party code trees, and distribution metadata directories beside
    the root), without its secret-name rules. ``archive_tools`` checks each
    extracted member with it: an archive may carry a ``.npmrc`` (its own
    policy), never a module the runtime would import. A spelling with no
    ordinary form is refused.
    """
    try:
        path = _protection_spelling(path)
    except (OSError, ValueError):
        return True
    return _is_runtime_code_by_name(path, _resolve_best_effort(workspace_root()))


def _is_distribution_metadata_path(path: Path, root: Path) -> bool:
    """Whether ``path`` is, or is inside, a ``*.dist-info``/``*.egg-info`` child of ``root``.

    ``importlib.metadata`` matches the lower-cased name; casefold is checked
    too, so no case spelling it would match is missed.
    """
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    if not parts:
        return False
    top = parts[0]
    return top.lower().endswith(DISTRIBUTION_METADATA_SUFFIXES) or top.casefold().endswith(
        DISTRIBUTION_METADATA_SUFFIXES
    )


def _is_runtime_code_by_name(path: Path, root: Path) -> bool:
    clean_name = path.name.split(":", 1)[0].rstrip(". ")
    clean_path = Path(clean_name)
    suffix = clean_path.suffix.lower()
    stem = clean_path.stem.lower()
    if path.parent == root and clean_name.lower() in PYTEST_CONFIG_FILES:
        return True
    if _is_distribution_metadata_path(path, root):
        return True
    if any(_is_inside(path, root / name) for name in PYTEST_COLLECTED_DIRS):
        return True
    if suffix in FIRST_PARTY_CONFIG_SUFFIXES and any(
        _is_inside(path, root / name) for name in FIRST_PARTY_CODE_DIRS
    ):
        return True
    if suffix in FIRST_PARTY_BINARY_SUFFIXES and (
        path.parent == root
        or any(
            _is_inside(path, root / name)
            for name in (*FIRST_PARTY_CODE_DIRS, *RUNTIME_PACKAGE_DIRS)
        )
        or any(
            (
                path.parent == root / parent
                and (
                    stem == Path(name).stem.lower()
                    or clean_name.lower().startswith(Path(name).stem.lower() + ".")
                )
            )
            or (
                path.parent == root / parent / "__pycache__"
                and clean_name.lower().startswith(Path(name).stem.lower() + ".")
            )
            for parent, name in FIRST_PARTY_CODE_FILES
        )
    ):
        return True
    if _is_root_import_path(path, root):
        return True
    if suffix not in EXECUTABLE_SCRIPT_SUFFIXES:
        return False
    # Sonder's own modules and launchers: directly in the install root, or
    # inside its first-party code directories (RUNTIME_PACKAGE_DIRS for
    # ``.py``, FIRST_PARTY_CODE_DIRS for any script). A *nested user project*
    # under the root stays editable -- only code Sonder itself imports or runs
    # is added, so this closes the hole without widening the guard over
    # ordinary workspace code.
    if path.parent == root:
        return True
    if any(path == root / parent / name for parent, name in FIRST_PARTY_CODE_FILES):
        return True
    if any(_is_inside(path, root / name) for name in FIRST_PARTY_CODE_DIRS):
        return True
    return suffix == ".py" and any(
        _is_inside(path, root / name) for name in RUNTIME_PACKAGE_DIRS
    )


def _git_metadata_component(path: Path) -> str:
    """The repository-metadata component of *path* ("" when there is none)."""
    for part in path.parts:
        if part.casefold() in GIT_METADATA_DIRECTORIES:
            return part
    return ""


def _policy_file_refusal(path: Path, *, holding: bool) -> PermissionError | None:
    """The refusal for changing a model tool policy file (``operator_only_paths``), or None.

    Given before any developer token is honoured.  ``holding`` also refuses a
    directory that holds one (a recursive delete).  A spelling with no
    ordinary form cannot be compared, so it is refused.
    """
    try:
        spelled = _protection_spelling(path)
        files = _operator_only.locate(RUNTIME_PACKAGE_DATA_DIR, _resolve_best_effort)
        blocked = _operator_only.is_policy_file(spelled, files) or (
            holding and _operator_only.holds_policy_file(spelled, files)
        )
    except (OSError, ValueError):
        blocked = True
    if not blocked:
        return None
    return PermissionError(
        "refusing to mutate protected Sonder control-plane path %s: the model tool policy "
        "files change only from the attended operator console, with or without a developer token"
        % path
    )


def _sensitive_dir_component(path: Path) -> str:
    """The sensitive directory component of *path* relative to containing roots, or ""."""
    resolved = _resolve_best_effort(path)
    containing = [
        root
        for root in (_resolve_best_effort(item) for item in allowed_roots())
        if resolved == root or _is_inside(resolved, root)
    ]
    if not containing:
        for part in resolved.parts[1:]:
            if part.lower() in SENSITIVE_READ_DIRECTORIES:
                return part.lower()
        return ""
    sensitive = ""
    for root in containing:
        if resolved == root:
            parts: tuple[str, ...] = ()
        else:
            try:
                parts = resolved.relative_to(root).parts
            except ValueError:
                parts = resolved.parts[1:]
        match = next(
            (part.lower() for part in parts if part.lower() in SENSITIVE_READ_DIRECTORIES),
            "",
        )
        if not match:
            return ""
        sensitive = sensitive or match
    return sensitive


def _sensitive_mutation_component(path: Path) -> str:
    """The sensitive directory or credential-store component of *path*, or "".

    Checked relative to the containing allowed root(s) so an operator root
    that explicitly names a sensitive directory (for example ``~/.ssh``) stays
    writable. When *path* lies outside every allowed root (a bypass call), its
    full absolute components are inspected so bypass never opens sensitive
    directories.
    """
    sensitive = _sensitive_dir_component(path)
    if sensitive:
        return sensitive
    return credential_read_component(path)


def _require_mutation_access(
    path: Path,
    developer_authorized: bool,
    *,
    allow_added_token_stores: bool = False,
    member_parts: list[str] | tuple[str, ...] | None = None,
) -> None:
    refusal = _policy_file_refusal(path, holding=False)
    if refusal is not None:
        raise refusal
    # Every tool that writes ends here, including those that resolve their
    # target through the read resolvers (json_patch, text_patch, archive
    # extract and create, sqlite_mutate): a project folder is refused first,
    # whatever the developer token says.
    require_not_project_folder(path, mutation=True)
    if developer_authorized:
        return
    if _git_metadata_component(path) or _git_metadata_component(_resolve_best_effort(path)):
        # A hook, or a core.fsmonitor / filter / merge-driver entry, written
        # here is a host program the next git command runs: execution reached
        # through a mutation-class call. Refused like other control state.
        raise PermissionError(
            "refusing to mutate git repository metadata %s "
            "without an authenticated developer token" % path
        )
    if _is_protected_mutation_path(path, allow_added_token_stores=allow_added_token_stores):
        # The path goes before the phrase: "token: <path>" reads as a
        # credential to the output redactor, and this message is shown and
        # audited through it on every surface.
        raise PermissionError(
            "refusing to mutate protected Sonder control-plane path %s "
            "without an authenticated developer token" % path
        )
    try:
        environment = _is_interpreter_environment_path(_protection_spelling(path))
    except (OSError, ValueError):
        environment = True
    if environment:
        # A .pth, sitecustomize.py or any module in the interpreter's library
        # or venv directories runs in the runtime process at its next start.
        raise PermissionError(
            f"refusing to mutate the Python interpreter environment path {path} "
            "without an authenticated developer token"
        )
    if allow_added_token_stores and member_parts is not None:
        sensitive = _sensitive_dir_component(path)
        if not sensitive:
            cred = credential_read_component(path)
            if cred and not credential_part(member_parts):
                sensitive = cred
    else:
        sensitive = _sensitive_mutation_component(path)
    if sensitive:
        # The path goes before the phrase: "token: <path>" reads as a
        # credential to the output redactor.
        raise PermissionError(
            "refusing to mutate sensitive directory or credential store path %s (%s) "
            "without an authenticated developer token" % (path, sensitive)
        )
    links = _path_aliases.hard_link_count(_resolve_best_effort(path))
    if links > 1:
        # An in-place write through one name changes the file under every
        # name, and the others can be anywhere on the volume (a protected
        # file included), so a hard-linked target is never written here.
        raise PermissionError(
            "refusing to mutate %s: it is a hard link (%d names for one file), so "
            "the change would reach every other name; remove the extra names or "
            "use an authenticated developer token" % (path, links)
        )


# ---- Project folders ------------------------------------------------------------
#
# ``<default_workspace_root>/projects`` and every folder a registered provider
# names (linked project folders) belong to the project tools.  The generic file
# tools refuse them for reads and mutations, whatever the developer token or
# bypass say, unless the user listed that folder (or a folder inside it) as a
# file root.  Listing an ancestor, the default workspace included, does not
# unlock them, and neither does a call's own ``extra_roots``: the only unlocks
# are ``SONDER_FILE_ROOTS``, the roots file (``[state].workspace_roots``) and
# the one-shot ``/approve`` reach scope.  The check runs where a path is
# resolved (``resolve_path``, ``resolve_repository_read_path``) and in
# ``_require_mutation_access`` (every tool that writes through the read
# resolvers ends there), and again in the directory walks and the
# read-sensitive-file predicate so a search from a parent folder never reaches
# them.

_PROJECT_ROOT_PROVIDERS: list = []
_PROJECT_ROOT_LOCK = threading.Lock()
_PROVIDER_LAST_GOOD: dict = {}
_PROVIDER_WARNED: set = set()
_ROOTS_SNAPSHOT: tuple | None = None
_ROOTS_GENERATION = 0
_ROOTS_TTL_SECONDS = 1.0
_HARD_LINK_SCAN_LIMIT = 50_000
_LINK_INDEX: dict = {}
_LINK_INDEX_TTL_SECONDS = 2.0
_monotonic = time.monotonic  # one clock for the project-folder caches (tests freeze it)


def _invalidate_project_caches_locked() -> None:
    global _ROOTS_SNAPSHOT, _ROOTS_GENERATION
    _ROOTS_SNAPSHOT = None
    _ROOTS_GENERATION += 1
    _LINK_INDEX.clear()


def register_protected_roots_provider(provider) -> None:
    """Add a callable returning absolute folders the generic file tools must not reach.

    Called at each protection decision with no argument; it must return an
    iterable of absolute local paths and be cheap and thread-safe.  It must
    RAISE when it cannot read its registry, and return ``[]`` only when nothing
    is linked: an empty list drops the roots it returned before.  Registering
    the same callable twice is a no-op.  With no provider registered only the
    default projects folder is protected.  If a provider raises (or returns a
    bad entry) the list it last returned successfully is kept and one warning is
    logged per failure streak; a provider that has never succeeded makes every
    mutation refuse (reads still judge by the default folder).
    """
    if not callable(provider):
        raise TypeError("a protected roots provider must be callable")
    with _PROJECT_ROOT_LOCK:
        if provider not in _PROJECT_ROOT_PROVIDERS:
            _PROJECT_ROOT_PROVIDERS.append(provider)
        _invalidate_project_caches_locked()


def unregister_protected_roots_provider(provider) -> None:
    with _PROJECT_ROOT_LOCK:
        if provider in _PROJECT_ROOT_PROVIDERS:
            _PROJECT_ROOT_PROVIDERS.remove(provider)
        _PROVIDER_LAST_GOOD.pop(provider, None)
        _PROVIDER_WARNED.discard(provider)
        _invalidate_project_caches_locked()


def _linked_project_roots() -> tuple[tuple[Path, ...], bool]:
    """The providers' roots (resolved) and whether every provider has ever answered.

    A provider that fails contributes the list it last returned successfully
    (the answer stays complete).  One that has never succeeded makes the answer
    incomplete (``False``), which refuses mutations.
    """
    with _PROJECT_ROOT_LOCK:
        providers = tuple(_PROJECT_ROOT_PROVIDERS)
    found: list[Path] = []
    complete = True
    for provider in providers:
        try:
            current: list[Path] = []
            for value in provider():
                if not isinstance(value, (str, os.PathLike)):
                    raise TypeError("a protected root must be a path")
                parsed = _parse_policy_root(os.fspath(value))
                if parsed is None:
                    raise ValueError("a protected root must be an absolute local path")
                current.append(_resolve_best_effort(parsed))
            with _PROJECT_ROOT_LOCK:
                if provider in _PROJECT_ROOT_PROVIDERS:
                    _PROVIDER_LAST_GOOD[provider] = tuple(current)
                    _PROVIDER_WARNED.discard(provider)
        except Exception as exc:
            with _PROJECT_ROOT_LOCK:
                last = _PROVIDER_LAST_GOOD.get(provider)
                first_failure = provider not in _PROVIDER_WARNED
                if provider in _PROJECT_ROOT_PROVIDERS:
                    _PROVIDER_WARNED.add(provider)
            if first_failure:
                import logging

                logging.getLogger(__name__).warning(
                    "protected roots provider failed (%s: %s); %s", type(exc).__name__, exc,
                    "using its last good list" if last is not None
                    else "it has never answered, so file mutations are refused",
                )
            if last is None:
                complete = False
            else:
                found.extend(last)
            continue
        found.extend(current)
    return tuple(dict.fromkeys(found)), complete


def _default_projects_root_resolved() -> Path | None:
    try:
        root = runtime_paths.default_projects_root()
    except (OSError, RuntimeError, ValueError):
        return None
    if root is None:
        return None
    parsed = _parse_policy_root(os.fspath(root))
    return _resolve_best_effort(parsed if parsed is not None else root)


def _project_roots(*, cached: bool = False) -> tuple[tuple[Path, ...], bool]:
    global _ROOTS_SNAPSHOT
    key = None
    generation = _ROOTS_GENERATION
    if cached:
        key = (
            os.environ.get("SONDER_DEFAULT_WORKSPACE_ROOT", ""),
            os.environ.get("USERPROFILE", ""), os.environ.get("HOME", ""),
        )
        snapshot = _ROOTS_SNAPSHOT
        if (
            snapshot is not None and snapshot[0] == key and snapshot[4] == generation
            and _monotonic() < snapshot[1]
        ):
            return snapshot[2], snapshot[3]
    default = _default_projects_root_resolved()
    linked, ok = _linked_project_roots()
    roots = tuple(dict.fromkeys(([default] if default is not None else []) + list(linked)))
    if cached:
        with _PROJECT_ROOT_LOCK:
            if generation == _ROOTS_GENERATION:  # a register or unregister made this answer stale
                _ROOTS_SNAPSHOT = (key, _monotonic() + _ROOTS_TTL_SECONDS, roots, ok, generation)
    return roots, ok


def protected_project_roots() -> tuple[Path, ...]:
    """The default projects folder plus every provider's folder, resolved.

    Nothing is created.  A failing provider contributes its last good list.
    """
    return _project_roots()[0]


def protected_roots_status() -> dict[str, object]:
    """Return a content-free count summary of protected project roots (zero raw paths)."""
    roots = protected_project_roots()
    return {
        "protected_root_count": len(roots),
        "configured": len(roots) > 0,
    }


_WIN_LINK_API: tuple | None = None


def _windows_link_api() -> tuple:
    """kernel32's name-enumeration and volume calls with their prototypes, built once."""
    global _WIN_LINK_API
    api = _WIN_LINK_API
    if api is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        find_first = kernel32.FindFirstFileNameW
        find_first.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR]
        find_first.restype = ctypes.c_void_p
        find_next = kernel32.FindNextFileNameW
        find_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR]
        find_next.restype = wintypes.BOOL
        find_close = kernel32.FindClose
        find_close.argtypes = [ctypes.c_void_p]
        volume_path = kernel32.GetVolumePathNameW
        volume_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        volume_path.restype = wintypes.BOOL
        api = _WIN_LINK_API = (find_first, find_next, find_close, volume_path)
    return api


def _windows_volume_prefix(path: Path) -> str:
    """The volume root of *path* without its trailing separator: ``D:`` or a mount folder."""
    import ctypes

    fallback = os.path.splitdrive(os.path.abspath(path))[0]
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        if _windows_link_api()[3](os.fspath(path), buffer, 1024):
            return buffer.value.rstrip("\\/") or fallback
    except (OSError, AttributeError):
        pass
    return fallback


def _windows_link_names(path: Path) -> list[str] | None:
    """Every name of the file at *path*, volume-relative (``\\dir\\name``), or None when unreadable."""
    import ctypes
    from ctypes import wintypes

    find_first, find_next, find_close, _volume_path = _windows_link_api()
    invalid = ctypes.c_void_p(-1).value
    more_data, end_of_names = 234, 38
    size = 1024
    names: list[str] = []
    handle = None
    for _attempt in range(4):
        buffer = ctypes.create_unicode_buffer(size)
        length = wintypes.DWORD(size)
        handle = find_first(os.fspath(path), 0, ctypes.byref(length), buffer)
        if handle is not None and handle != invalid:
            break
        handle = None
        if ctypes.get_last_error() != more_data:
            return None
        size = max(size * 2, int(length.value) + 1)
    if handle is None:
        return None
    try:
        names.append(buffer.value)
        while True:
            length = wintypes.DWORD(size)
            if find_next(handle, ctypes.byref(length), buffer):
                names.append(buffer.value)
                continue
            error = ctypes.get_last_error()
            if error == end_of_names:
                return names
            if error == more_data:
                size = max(size * 2, int(length.value) + 1)
                buffer = ctypes.create_unicode_buffer(size)
                continue
            return None
    finally:
        find_close(handle)


def _link_index(root: Path) -> tuple[int, frozenset] | None:
    """``(st_dev, {(st_dev, st_ino)})`` of the regular files under *root* with more than one name.

    Built once per roots snapshot (``_LINK_INDEX_TTL_SECONDS``) and shared by every
    file checked meanwhile.  None when the root holds more than
    ``_HARD_LINK_SCAN_LIMIT`` entries (the answer is then unknown).
    """
    now = _monotonic()
    with _PROJECT_ROOT_LOCK:
        cached = _LINK_INDEX.get(root)
        generation = _ROOTS_GENERATION
    if cached is not None and now < cached[0]:
        return cached[1]
    try:
        device = os.stat(root).st_dev
    except (OSError, ValueError):
        entry: tuple[int, frozenset] | None = (0, frozenset())
    else:
        keys: set = set()
        scanned = 0
        entry = (device, frozenset())
        pending = [root]
        overflow = False
        while pending and not overflow:
            base = pending.pop()
            try:
                with os.scandir(base) as scan:
                    entries = list(scan)
            except OSError:
                continue
            for item in entries:
                scanned += 1
                if scanned > _HARD_LINK_SCAN_LIMIT:
                    overflow = True
                    break
                try:
                    if item.is_symlink():
                        continue
                    if item.is_dir(follow_symlinks=False):
                        if not _is_reparse_point(Path(item.path)):
                            pending.append(Path(item.path))
                        continue
                    status = os.lstat(item.path)
                except OSError:
                    continue
                if stat.S_ISREG(status.st_mode) and status.st_nlink > 1:
                    keys.add((status.st_dev, status.st_ino))
        entry = None if overflow else (device, frozenset(keys))
    with _PROJECT_ROOT_LOCK:
        if generation == _ROOTS_GENERATION:
            _LINK_INDEX[root] = (now + _LINK_INDEX_TTL_SECONDS, entry)
    return entry


def _hard_link_hit(path: Path, roots) -> tuple[Path | None, str]:
    """``(root the file has another name under or None, why the answer is unknown or "")``.

    Only a regular file with more than one name is looked at.  On Windows its own
    names are listed (cost: the number of names).  Elsewhere the file is compared
    with a per-root index of multi-name files, and a root on another device is
    skipped.  "Unknown" means the root was too large to index (or the names could
    not be listed); callers refuse mutations then and let reads through.
    """
    if _path_aliases.hard_link_count(path) < 2:
        return None, ""
    if os.name == "nt":
        names = _windows_link_names(path)
        if names is None:
            return None, "the file's other names could not be read (for example on a network volume)"
        prefix = _windows_volume_prefix(path)
        for name in names:
            full = Path(prefix + name)
            for root in roots:
                if _is_inside(full, root):
                    return root, ""
        return None, ""
    try:
        status = os.stat(path)
    except (OSError, ValueError):
        return None, ""
    unknown = ""
    for root in roots:
        index = _link_index(root)
        if index is None:
            unknown = "the project folder %s is too large to index" % root
            continue
        device, keys = index
        if status.st_dev == device and (status.st_dev, status.st_ino) in keys:
            return root, ""
    return None, unknown


def _project_folder_hit(
    path: Path, roots, *, identity: bool, files: bool,
) -> tuple[tuple[Path, Path | None] | None, str]:
    """``((root, spelling under it or None for a hard link) or None, why the hard-link answer is unknown or "")``."""
    for root in roots:
        if _is_inside(path, root):
            return (root, path), ""
        if identity:
            # An 8.3 spelling or another name for a directory above the path:
            # the same directory as *root*, found by identity.
            equivalent = _path_aliases.local_equivalent(path, [root])
            if equivalent is not None:
                return (root, equivalent), ""
    if files:
        linked, unknown = _hard_link_hit(path, roots)
        if linked is not None:
            return (linked, None), ""
        return None, unknown
    return None, ""


def _listed_grants() -> list[Path]:
    """The roots the user listed: ``SONDER_FILE_ROOTS``, the roots file and the one-shot reach scope.

    Never a call's own ``extra_roots``: bypass mode and a developer token forward
    those, so counting them would let either unlock a project folder.
    """
    out: list[Path] = []
    for root in (
        *_split_roots(os.environ.get("SONDER_FILE_ROOTS", "")),
        *_roots_from_file(),
        *_reach_roots(),
    ):
        resolved = _resolve_best_effort(root)
        if resolved not in out:
            out.append(resolved)
    return out


def _project_root_listed(root: Path, spelled: Path | None, grants) -> bool:
    for grant in grants:
        grant = _resolve_best_effort(grant)
        if not _is_inside(grant, root):
            continue  # an ancestor of the project folder never unlocks it
        if spelled is None:
            if _is_inside(root, grant):
                return True
        elif _is_inside(spelled, grant):
            return True
    return False


def require_not_project_folder(path: Path, *, mutation: bool = False) -> None:
    """Refuse *path* when it is inside a project folder the user has not listed.

    A mutation is refused outright while a provider that has never answered is
    registered, and when a hard link into a project folder cannot be ruled out;
    a provider that answered before keeps its last list.
    """
    roots, answered = _project_roots()
    if mutation and not answered:
        raise PermissionError(
            "refusing to change %s: the protected folder registry has not answered, so the "
            "file tools cannot tell whether it is inside a project folder; try again later" % path
        )
    if not roots:
        return
    resolved = _resolve_best_effort(Path(path))
    hit, unknown = _project_folder_hit(resolved, roots, identity=True, files=True)
    if hit is None:
        if unknown and mutation:
            raise PermissionError(
                "refusing to change %s: could not rule out a hard link into a project folder "
                "(%s); project folders are managed by project tools" % (path, unknown)
            )
        return
    root, spelled = hit
    if _project_root_listed(root, spelled, _listed_grants()):
        return
    raise PermissionError(
        "refusing to %s %s: it is inside the project folder %s. Projects are managed by "
        "project tools, not the generic file tools. To allow the file tools there, list "
        "that folder in [state].workspace_roots" % ("change" if mutation else "read", path, root)
    )


def is_protected_projects_path(path, *, files: bool = False) -> bool:
    """Whether a walk or content search must skip *path* as part of an unlisted project folder.

    Name based (no link is followed by the walks that call it) and cheap.  With
    ``files`` a regular file that has another name inside a project folder counts too.
    """
    roots, _answered = _project_roots(cached=True)
    if not roots:
        return False
    try:
        candidate = Path(os.path.abspath(os.fspath(path)))
    except (OSError, ValueError, TypeError):
        return False
    hit, _unknown = _project_folder_hit(candidate, roots, identity=False, files=files)
    if hit is None:
        return False
    return not _project_root_listed(hit[0], hit[1], _listed_grants())


def _require_no_project_ancestor_delete(resolved: Path) -> None:
    """Refuse a recursive delete of a folder that holds an unlisted project folder."""
    roots, _answered = _project_roots()
    grants = None
    for root in roots:
        if root == resolved or not _is_inside(root, resolved):
            continue
        if grants is None:
            grants = _listed_grants()
        if not _project_root_listed(root, None, grants):
            raise PermissionError(
                "refusing to delete %s: it holds the project folder %s. Projects are managed "
                "by project tools, not the generic file tools" % (resolved, root)
            )


def _is_personal_corpus(path: Path) -> bool:
    """True for the local personal chat/training corpus.

    ``combined_personal.jsonl`` (and a ``sonder-personal-lora`` adapter tree)
    hold raw personal conversation/training data. They are not part of the
    control-plane classifier that guards mutations, but for *reads* they are
    first-class secrets: relaying their contents out is a confidentiality
    breach, so the direct read tools must gate them like any other secret.
    """
    if path.name.lower() == "combined_personal.jsonl":
        return True
    if any(part.lower() == "sonder-personal-lora" for part in path.parts):
        return True
    # Project folders are read-sensitive too: a content search must not return
    # a line from a file inside one, or from a hard link to such a file.
    return is_protected_projects_path(path, files=True)


def _is_protected_read_path(path: Path) -> bool:
    """Paths whose CONTENTS are secret/control state and must not be read.

    Mirrors the mutation classifier (``_is_protected_mutation_path`` --
    secrets, control-plane config/state, and the runtime's own code: root and
    first-party modules and scripts, top-level regular packages, portions of
    installed PEP 420 namespace packages, every file under
    ``tests``/``proposals``, the pytest configuration and distribution
    metadata beside the root) and adds the personal corpus, which is
    read-sensitive even though writing it is not itself
    control-plane-protected. Writes already refuse the mutation set; reads
    previously refused none of it -- this closes that asymmetry.
    """
    path = _resolve_best_effort(path)
    return _is_protected_mutation_path(path) or _is_personal_corpus(path)


def _is_env_file(name: str) -> bool:
    return name == ".env" or name == ".envrc" or name.startswith(".env.")


def _credential_part(parts) -> str:
    """The credential-store component in *parts*, or "" when there is none."""
    lowered = [str(part).lower() for part in parts]
    last = len(lowered) - 1
    for index, part in enumerate(lowered):
        if part in CREDENTIAL_READ_DIRECTORIES:
            return part
        if index < last and (part, lowered[index + 1]) in CREDENTIAL_READ_PAIRS:
            return "%s/%s" % (part, lowered[index + 1])
        if (
            index < last
            and part == "keystore"
            and index + 1 == last
            and _TUF_KEYSTORE_FILE_RE.fullmatch(lowered[index + 1])
        ):
            return "%s/%s" % (part, lowered[index + 1])
        if index < last and (part, lowered[index + 1]) in CREDENTIAL_READ_DIRECTORY_PAIRS:
            return "%s/%s" % (part, lowered[index + 1])
        if index + 1 < last and (part, lowered[index + 1], lowered[index + 2]) in CREDENTIAL_READ_TRIPLES:
            return "%s/%s/%s" % (part, lowered[index + 1], lowered[index + 2])
        if index == last and (
            part in CREDENTIAL_READ_FILES
            or _is_env_file(part)
            or Path(part).suffix in CREDENTIAL_READ_SUFFIXES
        ):
            return part
    return ""


# Public names for the two path predicates, for callers outside this module (the security-eval
# repo reader). The private names stay: this module and existing callers use them.
is_secret_path = _is_secret_path
credential_part = _credential_part


def credential_read_component(path: Path) -> str:
    """Why reading *path* would expose a credential store ("" if it would not).

    The classification is made relative to every operator-configured root
    that contains the path: when one of those roots already lies inside the
    store (or is the file itself) the operator has named it explicitly and the
    read is allowed. A path outside every root (a bypass read) is judged on
    its full absolute form, so bypass never unlocks a credential store.
    """
    resolved = _resolve_best_effort(path)
    containing = [
        root for root in (_resolve_best_effort(item) for item in allowed_roots())
        if resolved == root or _is_inside(resolved, root)
    ]
    if not containing:
        return _credential_part(resolved.parts[1:])
    found = ""
    for root in containing:
        lowered_root = [part.lower() for part in root.parts]
        if any(part in CREDENTIAL_READ_DIRECTORIES for part in lowered_root):
            # The root is the store (``~/.ssh``) or lies inside it: named.
            return ""
        if any(
            pair in CREDENTIAL_READ_DIRECTORY_PAIRS
            for pair in zip(lowered_root, lowered_root[1:], strict=False)
        ):
            # The root is a whole-directory store (``~/.config/gcloud``) or
            # lies inside it: named.
            return ""
        if resolved == root:
            return ""
        # A pair or triple rule names its parent directories, so a root set at
        # or inside those parents (``<proj>/.config``, ``~/.config/gh``) must
        # not hide them: judge the root's trailing components plus the rest.
        relative = resolved.relative_to(root).parts
        part = _credential_part(tuple(root.parts[-2:]) + tuple(relative))
        if not part:
            return ""
        found = found or part
    return found


def is_credential_store(path) -> bool:
    """Whether a walk must skip *path* as a credential store.

    The entries ``credential_read_component`` names are the ones ``file_read``
    refuses whatever the token or bypass, so a walk (a tree listing, a file
    find, a script search, a secret scan) never lists or opens them either.
    The name-only ``_credential_part`` runs first and the root-aware check
    only on a hit, because ``credential_read_component`` resolves every
    allowed root per call. A store an operator root names stays visible.
    """
    candidate = Path(path)
    if is_protected_projects_path(candidate):
        return True  # an unlisted project folder is skipped by every walk too
    return bool(_credential_part(candidate.parts) and credential_read_component(candidate))


def credential_path_component(root: Path, relative_parts) -> str:
    """Credential-store component for *relative_parts* below *root* ("" if none).

    For callers that hold a project root and member paths below it (archive
    creation): the root's last two directories count, so a root set inside a
    store (``<proj>/.config`` with member ``gcloud/credentials.db``) cannot be
    used to hide it. Unlike ``credential_read_component`` this never consults
    the operator's allowed roots: a root that names the store (``~/.ssh``,
    ``~/.config/gcloud``) unlocks reading it there, but does not make the
    store archivable, because an archive can be moved out of that root.
    """
    return _credential_part(tuple(Path(root).parts[-2:]) + tuple(relative_parts))


def _require_credential_read_access(path: Path) -> None:
    component = credential_read_component(path)
    if component:
        # The path goes before the phrase so the output redactor never reads
        # "token: <path>" as a credential assignment.
        raise PermissionError(
            # Keeps the established "protected Sonder secret/control-plane"
            # and "secret or control state" phrasing callers match on.
            "refusing to read protected Sonder secret/control-plane path %s: "
            "%s is a credential store (secret or control state), denied by "
            "default even with a developer token or bypass. To allow it, add "
            "that exact file or directory as a file root (file_roots.local or "
            "SONDER_FILE_ROOTS)" % (path, component)
        )


def _require_read_access(path: Path, authorized: bool) -> None:
    """Refuse a non-authorized read of a secret/control-plane path.

    ``authorized`` is the developer-token OR bypass signal (mirroring the
    escape hatch the write guard honors for a developer token). Fails closed
    with a clear error; an unclassified workspace file is never affected.
    Credential stores (``CREDENTIAL_READ_*``) are refused first and are not
    opened by that escape hatch; only a root that names them allows them.
    """
    _require_credential_read_access(path)
    if _is_protected_read_path(path) and not authorized:
        raise PermissionError(
            "refusing to read protected Sonder secret/control-plane path %s "
            "without an authenticated developer token or bypass" % path
        )


def require_read_access(
    path: str,
    *,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
    mutation: bool = False,
) -> Path:
    """Resolve *path* and enforce the secret/control-plane read guard.

    Public entry point for read tools whose bodies live outside this module
    (line-range and image inspection in ``workbench``) so they get the same
    fail-closed guard as ``read_file`` / ``inspect_data``. Returns the
    resolved path when the read is permitted.
    """
    p = resolve_path(path, extra_roots=extra_roots, bypass=bypass, mutation=mutation)
    _require_read_access(p, developer_authorized or bypass)
    return p


def _is_inside(path: Path, root: Path) -> bool:
    """True when *path* is contained in *root*.

    Both operands are normalized first. ``os.path.commonpath`` is purely
    lexical and treats ``..`` as an ordinary component, so an un-normalized
    argument makes containment answer YES for a path that escapes -- see
    ``_normalized_absolute``. Callers normally pass resolved paths (for which
    ``normpath`` is a no-op), but this is the single primitive every containment
    decision in the module funnels through, so it must not depend on every
    caller having normalized correctly.

    ``normcase`` is part of that normalization on Windows, where the filesystem
    is case-insensitive but ``commonpath`` is not: ``commonpath`` of
    ``C:\\WORK\\sub`` and ``C:\\work`` returns ``C:\\WORK``, which does not equal
    the root, so a genuinely contained path was refused with no explanation.
    It fails closed, so it never allowed an escape -- but a guard that denies
    legitimate reads based on how the caller happened to spell a drive letter is
    still wrong. On POSIX ``normcase`` is the identity, so nothing changes there.
    """
    path_text = os.path.normcase(os.path.normpath(str(path)))
    root_text = os.path.normcase(os.path.normpath(str(root)))
    try:
        return os.path.commonpath([path_text, root_text]) == root_text
    except ValueError:
        return False


def _foreign_absolute(raw: str) -> bool:
    """True when *raw* is absolute in a path flavor the host cannot resolve.

    A Windows drive/UNC path (``C:\\x``, ``\\\\server\\share``) on POSIX -- or a
    POSIX-rooted path on Windows -- is absolute in a syntax the native ``Path``
    does not understand, so ``Path()`` silently treats it as a *relative* name
    and rebases it under the workspace, defeating every containment check. We
    must recognize these escaping forms independent of host OS and reject them
    outright rather than let them masquerade as workspace-relative reads.
    """
    windows = PureWindowsPath(raw)
    windows_absolute = bool(windows.drive or windows.anchor)
    posix_absolute = PurePosixPath(raw).is_absolute()
    native_absolute = Path(raw).is_absolute()
    # Absolute in some flavor, yet the native OS disagrees => foreign/escaping.
    return (windows_absolute or posix_absolute) and not native_absolute


def resolve_repository_read_path(
    path: str,
    *,
    allow_workspace_root: bool = False,
    reject_sensitive: bool = True,
    extra_roots: str = "",
    mutation: bool = False,
) -> Path:
    """Resolve an agent read path inside an AUTHORIZED root.

    A relative path resolves against the workspace root, as before. An absolute
    path is accepted only when it lands inside one of the roots the operator
    already authorized for the guarded file tools (``allowed_roots()`` --
    i.e. ``file_roots.local`` / ``SONDER_FILE_ROOTS``).

    Previously ANY absolute path was rejected outright ("must be relative") and
    the only root was Sonder's own install directory, so a repository-scoped
    agent could never read the repository it was pointed at -- while the failure
    message told the operator to authorize it in ``file_roots.local``, which
    this resolver never consulted. That made the whole delegated repository lane
    unusable on any external repo. Authorized roots are now honored here too;
    every other guard (no escaping a root, no secrets, no .git/.ssh/control
    state) is unchanged, so this grants nothing the operator has not already
    granted the direct file tools.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("repository path must be a non-empty path")
    try:
        # Before any stat/resolve: a UNC or device spelling must never reach
        # the filesystem (an SMB connection can leak NTLM credentials). An
        # extended-length local path comes back with its prefix stripped.
        raw = _reject_network_path(path.strip())
    except PermissionError:
        raise PermissionError(
            "repository path uses a UNC, device or network spelling"
        ) from None
    _require_plain_name_spelling(raw)
    if _foreign_absolute(raw):
        # e.g. a Windows drive/UNC path reaching a POSIX host: Path() would
        # rebase it under the workspace and pass containment. Reject it as an
        # escaping absolute regardless of which OS we are running on.
        raise PermissionError(
            "repository path uses a non-native absolute form "
            "(Windows drive/UNC or foreign root) and escapes the workspace: %s"
            % raw
        )
    candidate = Path(raw)
    expanded = candidate.expanduser()
    windows_candidate = PureWindowsPath(raw)
    is_absolute = bool(
        candidate.is_absolute() or expanded.is_absolute()
        or candidate.drive or candidate.anchor
        or windows_candidate.is_absolute() or windows_candidate.drive
    )

    workspace = _resolve_best_effort(workspace_root())
    if is_absolute:
        resolved = _resolve_best_effort(expanded)
        roots = [_resolve_best_effort(root) for root in allowed_roots(extra_roots)]
        root = next((r for r in roots if _is_inside(resolved, r) or resolved == r), None)
        if root is None:
            raise PermissionError(
                "repository path is outside every authorized root; add it to "
                "file_roots.local or pass a path relative to the workspace"
            )
    else:
        root = workspace
        resolved = _resolve_best_effort(root / candidate)
        if not _is_inside(resolved, root) and resolved != root:
            raise PermissionError("repository path escapes the workspace root")

    require_not_project_folder(resolved, mutation=mutation)
    if resolved == root and not allow_workspace_root:
        raise PermissionError("repository file path must resolve below its root")
    if reject_sensitive:
        relative = resolved.relative_to(root) if resolved != root else Path(".")
        if (
            _is_sensitive_control_path(resolved)
            or any(part.lower() in SENSITIVE_READ_DIRECTORIES for part in relative.parts)
            or credential_read_component(resolved)
            or _is_personal_corpus(resolved)
        ):
            raise PermissionError("repository path is secret or control state")
    return resolved


def _requested_path(path: str) -> Path:
    cleaned = _reject_network_path(path)
    _require_plain_name_spelling(cleaned)
    candidate = Path(cleaned).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_root() / candidate
    return candidate.absolute()


def _is_reparse_point(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PermissionError("could not safely inspect path metadata: %s" % path) from exc
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


# Public name for walks outside this module (the secret scan).
is_reparse_point = _is_reparse_point


def _require_no_reparse_components(path: Path) -> None:
    current = path
    while True:
        if _is_reparse_point(current):
            raise PermissionError(
                "refusing file operation through a symlink or junction: %s"
                % current
            )
        parent = current.parent
        if parent == current:
            return
        current = parent


def _require_safe_recursive_delete(
    requested: Path,
    resolved: Path,
    *,
    extra_roots: str,
    bypass: bool,
    developer_authorized: bool,
) -> None:
    refusal = _policy_file_refusal(resolved, holding=True)
    if refusal is not None:
        raise refusal
    _require_no_project_ancestor_delete(resolved)
    if developer_authorized:
        return
    _require_no_reparse_components(requested)
    configured_roots = allowed_roots(extra_roots if bypass else "")
    for configured in configured_roots:
        configured = _resolve_best_effort(configured)
        if resolved == configured or _is_inside(configured, resolved):
            raise PermissionError(
                "refusing recursive deletion of an allowed/configured root without "
                "an authenticated developer token: %s" % configured
            )
    if not resolved.exists() or not resolved.is_dir():
        return
    pending = [resolved]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise PermissionError(
                "could not safely inspect recursive delete tree: %s" % current
            ) from exc
        for entry in entries:
            child = Path(entry.path)
            try:
                if entry.is_symlink() or _is_reparse_point(child):
                    raise PermissionError(
                        "refusing recursive deletion of a tree containing a symlink "
                        "or junction (%s) without an authenticated developer token" % child
                    )
                if (
                    _is_sensitive_control_path(child)
                    or _is_protected_mutation_path(child)
                    or _is_protected_interpreter_environment(child)
                    or _sensitive_mutation_component(child)
                ):
                    raise PermissionError(
                        "refusing recursive deletion of a tree containing protected "
                        "control state (%s) without an authenticated developer token" % child
                    )
                if entry.is_dir(follow_symlinks=False):
                    pending.append(child)
            except PermissionError:
                raise
            except OSError as exc:
                raise PermissionError(
                    "could not safely inspect recursive delete entry: %s" % child
                ) from exc


def _guard_delete_entry(child: Path) -> None:
    """Veto removal of a descendant that the recursive preflight would refuse."""
    if _is_reparse_point(child):
        raise PermissionError("refusing to traverse symlink or junction: %s" % child)
    if (
        _is_sensitive_control_path(child)
        or _is_protected_mutation_path(child)
        or _is_protected_interpreter_environment(child)
        or _sensitive_mutation_component(child)
    ):
        raise PermissionError("refusing to delete protected control state: %s" % child)


def _delete_tree_guarded(path: Path) -> None:
    """Pathname tree delete for Windows, which has no stdlib dir_fd primitives.

    POSIX deletes use ``_delete_through_intent``.  This walk re-checks each
    entry for reparse points and protected state immediately before removing
    it, which narrows but does not close the check/use window.
    """
    if _is_reparse_point(path):
        raise PermissionError("refusing to traverse symlink or junction: %s" % path)
    try:
        entries = list(os.scandir(path))
    except OSError as exc:
        raise PermissionError("could not safely traverse delete tree: %s" % path) from exc
    for entry in entries:
        child = Path(entry.path)
        try:
            if entry.is_symlink():
                raise PermissionError("refusing to traverse symlink or junction: %s" % child)
            _guard_delete_entry(child)
            if entry.is_dir(follow_symlinks=False):
                _delete_tree_guarded(child)
                child.rmdir()
            else:
                child.unlink()
        except PermissionError:
            raise
        except OSError as exc:
            raise PermissionError("could not safely delete tree entry: %s" % child) from exc


def _delete_tree_developer(root: Path) -> None:
    """Remove the tree under ``root`` for a developer token, never following a link.

    A symlink or junction is removed itself and not entered, so a link to a
    policy folder deletes the link and nothing behind it.  Every regular file
    is compared, by name and by file identity, with the model tool policy
    files before anything is removed, so a hard link to one refuses the
    whole delete rather than half of it.
    """
    files = _operator_only.locate(RUNTIME_PACKAGE_DATA_DIR, _resolve_best_effort)
    pending = [root]
    entries: list[tuple[Path, bool, bool]] = []  # (path, is_link, is_directory), parents before children
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as scanned:
                listed = list(scanned)
        except OSError as exc:
            raise PermissionError("could not safely traverse delete tree: %s" % current) from exc
        for entry in listed:
            child = Path(entry.path)
            link = entry.is_symlink() or _is_reparse_point(child)
            directory = not link and entry.is_dir(follow_symlinks=False)
            entries.append((child, link, directory))
            if directory:
                pending.append(child)
            elif not link:
                try:
                    blocked = _operator_only.is_policy_file(_protection_spelling(child), files)
                except (OSError, ValueError):
                    blocked = True
                if blocked:
                    raise PermissionError(
                        "refusing to delete a tree holding a model tool policy file (%s); "
                        "those files change only from the attended operator console" % child
                    )
    for child, link, directory in reversed(entries):
        try:
            if link:
                # A directory link (a junction, or a directory symlink on Windows) is removed with rmdir.
                if os.name == "nt" and child.is_dir():
                    os.rmdir(child)
                else:
                    os.unlink(child)
            elif directory:
                os.rmdir(child)
            else:
                os.unlink(child)
        except OSError as exc:
            raise PermissionError("could not safely delete tree entry: %s" % child) from exc


# A delete target may sit at most this many components below its authorized
# root.  This bounds the target's distance from the root; the executor's own
# MAX_TREE_DEPTH separately bounds how deep it walks below the target.
_MAX_DELETE_TARGET_DEPTH = 256


def _delete_intent_roots(target: Path, *, extra_roots: str, bypass: bool) -> list[Path]:
    """Authorized roots a descriptor-relative delete may walk from.

    These mirror ``resolve_path``: the configured roots, plus the filesystem
    anchor only when an explicit bypass without managed roots already let the
    target resolve outside them.  The walk from the anchor still opens every
    component with ``O_NOFOLLOW``.
    """
    roots = [_resolve_best_effort(root) for root in allowed_roots(extra_roots if bypass else "")]
    if bypass and not _MANAGED_ROOTS.get():
        roots.append(Path(target.anchor))
    return roots


def _delete_through_intent(
    target: Path,
    *,
    recursive: bool,
    extra_roots: str,
    bypass: bool,
) -> None:
    """Delete a preflighted target through the race-resistant POSIX executor.

    The pathname checks in ``delete_path`` decide *what* may be deleted; this
    step performs the removal from an authorized-root descriptor, one
    ``O_NOFOLLOW`` component at a time, so a symlink swapped into any
    component after those checks is refused rather than followed.
    """
    try:
        expected = os.lstat(target)
        roots = _delete_intent_roots(target, extra_roots=extra_roots, bypass=bypass)
        # Resolve the target once: it must sit under an authorized root, not
        # be the root, and be at most _MAX_DELETE_TARGET_DEPTH components
        # below it.  The checked target goes straight to the executor.
        (checked,) = check_destructive_targets(
            [target], roots,
            DestructiveTargetLimits(max_depth=_MAX_DELETE_TARGET_DEPTH),
        )
        _execute_delete_intent(
            checked,
            recursive=recursive,
            expected=expected,
            entry_guard=_guard_delete_entry,
        )
    except PlatformCapabilityError:
        raise
    except PermissionError:
        raise
    except (RaceResistanceError, OSError) as exc:
        raise PermissionError(
            "refusing delete: target could not be removed race-safely (%s): %s"
            % (exc, target)
        ) from exc


_WINDOWS_RESERVED_DEVICE_BASENAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{suffix}" for suffix in "0123456789¹²³"),
    *(f"LPT{suffix}" for suffix in "0123456789¹²³"),
})


def _windows_reserved_device_component(path: str) -> str:
    """The first component of *path* naming a Windows reserved device, or ``""``."""
    if os.name != "nt":
        return ""
    windows = PureWindowsPath(os.fspath(path))
    parts = windows.parts[1:] if windows.anchor else windows.parts
    for part in parts:
        if part in (".", ".."):
            continue
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_DEVICE_BASENAMES:
            return part
    return ""


def _require_plain_name_spelling(path: str) -> None:
    """Refuse a caller's raw text that Windows reads as another name (``x.``, ``x ``, ``x::$DATA``)
    or a reserved DOS device name (``CON``, ``NUL``, ``AUX``, ``PRN``, ``COM1``-``9``, ``LPT1``-``9``).

    ``Path.resolve`` trims those before any comparison, so the protected-path
    checks would see an ordinary name; the raw text is what must be refused.
    """
    alias = _path_aliases.win32_alias_component(path)
    if alias:
        raise PermissionError(
            "refusing path with a Windows alias component (%r): a trailing dot or space or a ':' "
            "names the same file as its trimmed spelling" % alias
        )
    device = _windows_reserved_device_component(path)
    if device:
        raise PermissionError(
            "refusing path with a Windows reserved device name (%r)" % device
        )


def reject_network_path(path: str) -> str:
    """Refuse a UNC / extended / device-namespace spelling before any filesystem call.

    ``Path.resolve`` (and even ``lstat``) on ``//host/share`` opens an SMB
    connection and can leak NTLM credentials before a containment check runs.
    Covers both slash flavours of the UNC, extended (``//?/``), device (``//./``) and NT (``/??/``) forms.
    Every entry point must call this first, so no ``lstat``/``is_symlink``/``stat``/``resolve``
    ever sees a caller-supplied network path.

    A legitimate extended-length local path (``\\\\?\\D:\\x`` or ``//?/D:/x``) is
    returned with the prefix stripped (``D:\\x``); callers must use the return
    value for the rest of their checks. Any other ``\\\\?\\`` form (``UNC``,
    ``GLOBALROOT``, ``Volume{``...) is refused.
    """
    text = str(path).strip()
    extended = _EXTENDED_LOCAL_RE.match(text)
    if extended:
        return text[extended.start(1):]
    flat = text.replace("/", "\\")
    if flat.startswith(("\\\\", "\\??\\")):
        raise PermissionError("refusing a UNC or network path spelling")
    return path


_reject_network_path = reject_network_path


def resolve_path(
    path: str, *, extra_roots: str = "", bypass: bool | None = None, mutation: bool = False,
) -> Path:
    effective_bypass = bypass_enabled() if bypass is None else bool(bypass)
    if not (path or "").strip():
        raise ValueError("empty path")
    path = _reject_network_path(path)
    if _foreign_absolute(path.strip()):
        raise PermissionError("path uses a foreign absolute path form")
    _require_plain_name_spelling(path)
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_root() / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = _normalized_absolute(candidate)
    require_not_project_folder(resolved, mutation=mutation)
    roots = allowed_roots(extra_roots if effective_bypass else "")
    if effective_bypass and not _MANAGED_ROOTS.get():
        return resolved
    if any(_is_inside(resolved, root) for root in roots):
        return resolved
    raise PermissionError(
        "path is outside allowed roots. Set SONDER_FILE_ROOTS or use an approved admin/dev bypass."
    )


def resolve_mutation_path(
    path: str,
    *,
    extra_roots: str = "",
    bypass: bool | None = None,
) -> Path:
    """Resolve a mutation target without accepting a reparse-point spelling.

    ``resolve_path`` deliberately follows links so read-only callers get the
    canonical path for containment checks.  That is not an acceptable default
    for a mutation: ``file_delete('alias')`` used to resolve a workspace link
    and remove its target, while a write/edit could silently modify the link
    target.  Reject the lexical path whenever it contains a symlink or Windows
    junction, then resolve and recheck the canonical result.  Transfer and
    batch paths already do this; this shared entry point gives single-file
    mutations the same rule.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("empty path")
    path = _reject_network_path(path)
    if _foreign_absolute(path.strip()):
        raise PermissionError("path uses a foreign absolute path form")
    requested = _requested_path(path)
    _require_no_reparse_components(requested)
    resolved = resolve_path(path, extra_roots=extra_roots, bypass=bypass, mutation=True)
    _require_no_reparse_components(resolved)
    return resolved


def policy_text(*, bypass: bool = False, extra_roots: str = "") -> str:
    lines = [
        "filesystem policy",
        "  mode: %s" % ("bypass" if bypass else "guarded"),
        "  delete default: dry-run unless confirm matches DELETE <path>",
        "  max read bytes: %d" % MAX_READ_BYTES,
        "  max write bytes: %d" % MAX_WRITE_BYTES,
        "  max transfer bytes: %d" % MAX_TRANSFER_BYTES,
        "  roots:",
    ]
    for root in allowed_roots(extra_roots if bypass else ""):
        lines.append("    - %s" % root)
    lines.extend([
        "  hot roots file: %s" % roots_file_path(),
        "  env bypass: SONDER_FILE_BYPASS=1",
        "  one call beyond the roots: /approve <call id> (the approved call's extra_roots are honoured once)",
        "  env extra roots: SONDER_FILE_ROOTS=<path%spath>" % os.pathsep,
    ])
    return "\n".join(lines)


def find_files(
    query: str = "*",
    root: str = "",
    *,
    max_results: int = 50,
    extra_roots: str = "",
    bypass: bool = False,
    include_ignored: bool = False,
) -> dict:
    root_path = resolve_path(root or ".", extra_roots=extra_roots, bypass=bypass)
    if not root_path.exists():
        raise FileNotFoundError("search root not found: %s" % root_path)
    if not root_path.is_dir():
        raise ValueError("root is not a directory: %s" % root_path)
    pattern = (query or "*").strip() or "*"
    limit = max(1, min(MAX_FIND_RESULTS, int(max_results or 50)))
    results = []
    enforce_git_visibility = not include_ignored
    visible = (
        git_discovery.visible_paths(root_path)
        if enforce_git_visibility else None
    )

    def finish(truncated: bool) -> dict:
        if enforce_git_visibility:
            git_discovery.require_unchanged(root_path, visible)
        return {
            "root": str(root_path), "query": pattern, "results": results,
            "truncated": truncated, "limit": limit,
        }

    for base, dirs, files in os.walk(root_path):
        base_path = Path(base)
        dirs[:] = [
            name for name in dirs
            if name not in {".git", ".pytest_cache", "venv", "__pycache__"}
            and not _is_reparse_point(base_path / name)
            and not is_credential_store(base_path / name)
            and (
                visible is None
                or os.path.normcase(
                    str((base_path / name).relative_to(root_path))
                ) in visible
            )
        ]
        names = dirs + files
        for name in names:
            path = Path(base) / name
            rel = str(path.relative_to(root_path))
            if visible is not None and os.path.normcase(rel) not in visible:
                continue
            if _is_reparse_point(path):
                continue
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern) or pattern.lower() in rel.lower():
                if is_credential_store(path):
                    # Judged only on a match: a credential store is never
                    # listed, and the walk does not pay for it per entry.
                    continue
                results.append({
                    "path": str(path),
                    "relative": rel,
                    "type": "dir" if path.is_dir() else "file",
                    "bytes": path.stat().st_size if path.is_file() else 0,
                })
                if len(results) >= limit:
                    # Hit the cap with the walk unfinished: more may match.
                    # Signal it so counting callers don't silently undercount.
                    return finish(True)
    return finish(False)


def read_file(
    path: str,
    *,
    max_bytes: int = MAX_READ_BYTES,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    p = resolve_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_read_access(p, developer_authorized or bypass)
    if not p.exists():
        raise FileNotFoundError("file not found: %s" % p)
    if p.is_dir():
        raise ValueError("%s is a directory; use directory_tree or file_find" % p)
    if not p.is_file():
        raise ValueError("path is not a file: %s" % p)
    size = p.stat().st_size
    limit = max(1, min(MAX_READ_BYTES, int(max_bytes or MAX_READ_BYTES)))
    with p.open("rb") as handle:
        data = handle.read(limit)
    text = data.decode("utf-8", errors="replace")
    return {"path": str(p), "bytes": size, "truncated": size > limit, "text": text}


def make_directory(
    path: str,
    *,
    parents: bool = True,
    exist_ok: bool = True,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    p = resolve_mutation_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_mutation_access(p, developer_authorized)
    existed = p.exists()
    if existed and not p.is_dir():
        raise FileExistsError("directory path is an existing file: %s" % p)
    p.mkdir(parents=bool(parents), exist_ok=bool(exist_ok))
    return {
        "path": str(p),
        "action": "directory_exists" if existed else "create_directory",
        "created": not existed,
        "parents": bool(parents),
        "bytes": 0,
        "lines_added": 0,
        "lines_edited": 0,
        "lines_deleted": 0,
    }


def _resolve_transfer_path(
    raw_path: str,
    *,
    label: str,
    extra_roots: str,
    bypass: bool,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError("%s must be an explicit non-empty file path" % label)
    raw_path = _reject_network_path(raw_path.strip())
    if _foreign_absolute(raw_path):
        raise PermissionError("%s uses a foreign absolute path form" % label)
    requested = _requested_path(raw_path)
    _require_no_reparse_components(requested)
    resolved = resolve_path(raw_path, extra_roots=extra_roots, bypass=bypass, mutation=True)
    _require_no_reparse_components(resolved)
    roots = allowed_roots(extra_roots if bypass else "")
    root = next(
        (
            _resolve_best_effort(candidate)
            for candidate in roots
            if resolved == _resolve_best_effort(candidate)
            or _is_inside(resolved, _resolve_best_effort(candidate))
        ),
        None,
    )
    if root is None:
        raise PermissionError("%s is outside every allowed root" % label)
    relative = resolved.relative_to(root) if resolved != root else Path(".")
    sensitive_component = next(
        (
            part
            for part in relative.parts
            if part.lower() in SENSITIVE_READ_DIRECTORIES
        ),
        None,
    )
    if sensitive_component is not None:
        raise PermissionError(
            "%s may not access sensitive directory %s" % (label, sensitive_component)
        )
    if _is_sensitive_control_path(resolved):
        raise PermissionError("%s is sensitive Sonder control state" % label)
    return resolved


class _DirectoryAnchor:
    """Keep an allowed directory anchored while names below it are changed.

    POSIX operations use descriptor-relative syscalls. Windows' stdlib exposes
    no dir-fd operations, so the fallback verifies the directory file identity
    immediately before and after each path operation and fails closed if the
    name was rebound. Holding source file descriptors still anchors all bytes
    read on every platform.
    """

    def __init__(self, path: Path, expected: os.stat_result):
        self.path = path
        self.expected = expected
        self.fd: int | None = None
        self._windows_handle = None

    def __enter__(self):
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            create_file = kernel32.CreateFileW
            create_file.argtypes = [
                ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p,
            ]
            create_file.restype = ctypes.c_void_p
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int
            # FILE_LIST_DIRECTORY makes NTFS enforce share-access checks so
            # omitting FILE_SHARE_DELETE actually blocks directory rename/delete
            # (a metadata-only dwDesiredAccess=0 open does not).
            handle = create_file(
                str(self.path),
                0x00000001 | 0x00000080,  # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES
                0x00000001 | 0x00000002,  # share read/write, never delete
                None,
                3,  # OPEN_EXISTING
                0x02000000 | 0x00200000,  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
                None,
            )
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ctypes.WinError(ctypes.get_last_error())
            self._windows_handle = (kernel32, handle)
        try:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                fd = os.open(self.path, flags)
            except PermissionError:
                if os.name != "nt":
                    raise
            else:
                actual = os.fstat(fd)
                if not _same_identity(actual, self.expected):
                    os.close(fd)
                    raise PermissionError(
                        "validated transfer directory changed before use"
                    )
                self.fd = fd
            self.validate()
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_args):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self._windows_handle is not None:
            kernel32, handle = self._windows_handle
            kernel32.CloseHandle(handle)
            self._windows_handle = None

    @property
    def descriptor_relative(self) -> bool:
        required = (os.open, os.unlink, os.link, os.replace)
        return self.fd is not None and all(
            operation in os.supports_dir_fd for operation in required
        )

    def validate(self) -> None:
        _require_no_reparse_components(self.path)
        current = self.path.lstat()
        if not stat.S_ISDIR(current.st_mode) or not _same_identity(current, self.expected):
            raise PermissionError("validated transfer directory changed during operation")
        if self.fd is not None and not _same_identity(os.fstat(self.fd), current):
            raise PermissionError("validated transfer directory handle no longer matches path")

    def create_temp(self, destination_name: str) -> tuple[int, str, Path]:
        prefix = ".%s.sonder-transfer-" % destination_name
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0)
        if self.descriptor_relative:
            for _ in range(100):
                name = prefix + secrets.token_hex(8)
                try:
                    fd = os.open(name, flags, 0o600, dir_fd=self.fd)
                except FileExistsError:
                    continue
                try:
                    self.validate()
                except Exception:
                    os.close(fd)
                    os.unlink(name, dir_fd=self.fd)
                    raise
                return fd, name, self.path / name
            raise FileExistsError("could not allocate a unique transfer temporary file")
        self.validate()
        fd, raw_path = tempfile.mkstemp(prefix=prefix, dir=str(self.path))
        path = Path(raw_path)
        try:
            self.validate()
        except Exception:
            os.close(fd)
            try:
                self.validate()
                path.unlink()
            except (OSError, PermissionError):
                pass
            raise
        return fd, path.name, path

    def chmod(self, name: str, mode: int) -> None:
        if self.fd is not None and os.chmod in os.supports_dir_fd:
            os.chmod(name, mode, dir_fd=self.fd)
            self.validate()
            return
        self.validate()
        os.chmod(self.path / name, mode)
        self.validate()

    def unlink(self, name: str) -> None:
        if self.descriptor_relative:
            os.unlink(name, dir_fd=self.fd)
            self.validate()
            return
        self.validate()
        (self.path / name).unlink()
        self.validate()

    def link_name(self, source_name: str, destination_name: str) -> None:
        if self.descriptor_relative:
            os.link(
                source_name, destination_name,
                src_dir_fd=self.fd, dst_dir_fd=self.fd,
                follow_symlinks=False,
            )
            self.validate()
            return
        self.validate()
        os.link(
            self.path / source_name,
            self.path / destination_name,
            follow_symlinks=False,
        )
        self.validate()

    def replace_name(self, source_name: str, destination_name: str) -> None:
        if self.descriptor_relative:
            os.replace(
                source_name, destination_name,
                src_dir_fd=self.fd, dst_dir_fd=self.fd,
            )
            self.validate()
            return
        self.validate()
        os.replace(self.path / source_name, self.path / destination_name)
        self.validate()

    def publish(self, temp_name: str, destination_name: str, *, overwrite: bool) -> None:
        if self.descriptor_relative:
            if overwrite:
                os.replace(
                    temp_name, destination_name,
                    src_dir_fd=self.fd, dst_dir_fd=self.fd,
                )
            else:
                os.link(
                    temp_name, destination_name,
                    src_dir_fd=self.fd, dst_dir_fd=self.fd,
                    follow_symlinks=False,
                )
                os.unlink(temp_name, dir_fd=self.fd)
            self.validate()
            return
        self.validate()
        temp_path = self.path / temp_name
        destination = self.path / destination_name
        if overwrite:
            os.replace(temp_path, destination)
        else:
            # Hard-link publication is atomic and fails with EEXIST. Unlike a
            # closed reservation followed by replace, it never clobbers a name
            # another process installed during the copy.
            os.link(temp_path, destination, follow_symlinks=False)
            temp_path.unlink()
        self.validate()


def _windows_open_source(source: Path) -> int:
    import ctypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        str(source),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ; deny writes, deletes, and renames
        None,
        3,  # OPEN_EXISTING
        0x00200000 | 0x08000000,  # OPEN_REPARSE_POINT | SEQUENTIAL_SCAN
        None,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(
            handle, os.O_RDONLY | getattr(os, "O_BINARY", 0),
        )
    except Exception:
        kernel32.CloseHandle(handle)
        raise


def _open_validated_source(
    source: Path,
    expected: os.stat_result,
    anchor: _DirectoryAnchor | None = None,
):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if os.name == "nt":
        fd = _windows_open_source(source)
    elif anchor is not None and anchor.fd is not None and os.open in os.supports_dir_fd:
        fd = os.open(source.name, flags, dir_fd=anchor.fd)
    else:
        fd = os.open(source, flags)
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not _same_identity(actual, expected):
            raise PermissionError("validated transfer source changed before open")
        if actual.st_size > MAX_TRANSFER_BYTES:
            raise ValueError(
                "source exceeds max transfer bytes (%d): %s"
                % (MAX_TRANSFER_BYTES, source)
            )
        return os.fdopen(fd, "rb", closefd=True), actual
    except Exception:
        os.close(fd)
        raise


def _require_source_identity(source: Path, expected: os.stat_result) -> None:
    _require_no_reparse_components(source)
    current = source.lstat()
    if (
        not stat.S_ISREG(current.st_mode)
        or not _same_identity(current, expected)
        or current.st_size != expected.st_size
        or current.st_mtime_ns != expected.st_mtime_ns
    ):
        raise PermissionError("validated transfer source changed during operation")
    if current.st_size > MAX_TRANSFER_BYTES:
        raise ValueError(
            "source changed and exceeds max transfer bytes (%d): %s"
            % (MAX_TRANSFER_BYTES, source)
        )


def _require_open_source_unchanged(
    source_stream,
    source: Path,
    expected: os.stat_result,
    bytes_read: int,
) -> None:
    current = os.fstat(source_stream.fileno())
    if (
        not _same_identity(current, expected)
        or current.st_size != bytes_read
        or current.st_size > MAX_TRANSFER_BYTES
        or current.st_mtime_ns != expected.st_mtime_ns
    ):
        raise PermissionError("validated transfer source changed while it was read")
    _require_source_identity(source, expected)


def _prepare_transfer(
    source: str,
    destination: str,
    *,
    overwrite: bool,
    moving: bool,
    extra_roots: str,
    bypass: bool,
    developer_authorized: bool,
) -> tuple[
    Path, Path, os.stat_result, os.stat_result, os.stat_result,
    os.stat_result | None, bool,
]:
    src = _resolve_transfer_path(
        source, label="source", extra_roots=extra_roots, bypass=bypass,
    )
    dst = _resolve_transfer_path(
        destination, label="destination", extra_roots=extra_roots, bypass=bypass,
    )
    _require_read_access(src, developer_authorized or bypass)
    _require_mutation_access(dst, developer_authorized)
    if moving:
        _require_mutation_access(src, developer_authorized)
    if not src.exists():
        raise FileNotFoundError("source file not found: %s" % src)
    if not src.is_file():
        raise ValueError("source must be a regular file: %s" % src)
    if src == dst:
        raise ValueError("source and destination must be different files")
    source_stat = src.lstat()
    source_parent_stat = src.parent.lstat()
    if source_stat.st_size > MAX_TRANSFER_BYTES:
        raise ValueError(
            "source exceeds max transfer bytes (%d): %s" % (MAX_TRANSFER_BYTES, src)
        )
    if not dst.parent.exists() or not dst.parent.is_dir():
        raise FileNotFoundError("destination parent directory does not exist: %s" % dst.parent)
    _require_no_reparse_components(dst.parent)
    destination_parent_stat = dst.parent.lstat()
    destination_exists = dst.exists()
    destination_stat = dst.lstat() if destination_exists else None
    if destination_exists:
        if not dst.is_file():
            raise ValueError("destination must be a regular file: %s" % dst)
        try:
            if os.path.samefile(src, dst):
                raise ValueError("source and destination identify the same file")
        except OSError:
            pass
        if not overwrite:
            raise FileExistsError(
                "destination exists (set overwrite=true to replace): %s" % dst
            )
    return (
        src, dst, source_stat, source_parent_stat,
        destination_parent_stat, destination_stat, destination_exists,
    )


def _atomic_copy_bytes(
    source_stream,
    source_stat: os.stat_result,
    destination: Path,
    destination_anchor: _DirectoryAnchor,
    *,
    overwrite: bool,
    pre_publish=None,
) -> tuple[str, int]:
    temp_name = None
    digest = hashlib.sha256()
    try:
        temp_fd, temp_name, _temp_path = destination_anchor.create_temp(destination.name)
        source_stream.seek(0)
        with os.fdopen(temp_fd, "wb") as outgoing:
            total = 0
            while True:
                chunk = source_stream.read(SNAPSHOT_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_TRANSFER_BYTES:
                    raise ValueError("source changed and exceeded max transfer bytes")
                digest.update(chunk)
                outgoing.write(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        destination_anchor.chmod(temp_name, stat.S_IMODE(source_stat.st_mode))
        if pre_publish is not None:
            pre_publish(total)
        destination_anchor.publish(
            temp_name, destination.name, overwrite=overwrite,
        )
        temp_name = None
        return digest.hexdigest(), total
    finally:
        if temp_name is not None:
            try:
                destination_anchor.unlink(temp_name)
            except (FileNotFoundError, PermissionError):
                pass


def copy_file(
    source: str,
    destination: str,
    *,
    overwrite: bool = False,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    if type(overwrite) is not bool:
        raise ValueError("overwrite must be a boolean")
    (
        src, dst, source_stat, _source_parent_stat,
        destination_parent_stat, destination_stat, destination_exists,
    ) = _prepare_transfer(
        source,
        destination,
        overwrite=bool(overwrite),
        moving=False,
        extra_roots=extra_roots,
        bypass=bypass,
        developer_authorized=developer_authorized,
    )
    with (
        _DirectoryAnchor(src.parent, _source_parent_stat) as source_anchor,
        _DirectoryAnchor(dst.parent, destination_parent_stat) as destination_anchor,
    ):
        source_stream, opened_stat = _open_validated_source(
            src, source_stat, source_anchor,
        )
        with source_stream:
            digest, total = _atomic_copy_bytes(
                source_stream,
                opened_stat,
                dst,
                destination_anchor,
                # Replace only the destination validated by _prepare_transfer:
                # an absent one publishes through the no-clobber hard link, and
                # an existing one must still be that same file at publication.
                overwrite=destination_exists,
                pre_publish=lambda bytes_read: (
                    _require_open_source_unchanged(
                        source_stream, src, opened_stat, bytes_read,
                    ),
                    _require_destination_identity(dst, destination_stat),
                ),
            )
    return {
        "action": "copy",
        "bytes": total,
        "destination": str(dst),
        "overwrite": bool(overwrite),
        "path": str(dst),
        "replaced": destination_exists,
        "sha256": digest,
        "source": str(src),
    }


def _move_backup(anchor: _DirectoryAnchor, destination_name: str) -> str:
    prefix = ".%s.sonder-move-backup-" % destination_name
    for _ in range(100):
        backup_name = prefix + secrets.token_hex(8)
        try:
            anchor.link_name(destination_name, backup_name)
        except FileExistsError:
            continue
        return backup_name
    raise FileExistsError("could not allocate a unique move rollback name")


def _rollback_move(
    anchor: _DirectoryAnchor,
    destination_name: str,
    backup_name: str | None,
) -> None:
    try:
        anchor.unlink(destination_name)
    except FileNotFoundError:
        pass
    if backup_name is not None:
        anchor.replace_name(backup_name, destination_name)


def _require_destination_identity(
    destination: Path,
    expected: os.stat_result | None,
) -> None:
    if expected is None:
        return
    _require_no_reparse_components(destination)
    current = destination.lstat()
    if not stat.S_ISREG(current.st_mode) or not _same_identity(current, expected):
        raise PermissionError("validated transfer destination changed during operation")


def move_file(
    source: str,
    destination: str,
    *,
    overwrite: bool = False,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    if type(overwrite) is not bool:
        raise ValueError("overwrite must be a boolean")
    (
        src, dst, source_stat, source_parent_stat,
        destination_parent_stat, destination_stat, destination_exists,
    ) = _prepare_transfer(
        source,
        destination,
        overwrite=bool(overwrite),
        moving=True,
        extra_roots=extra_roots,
        bypass=bypass,
        developer_authorized=developer_authorized,
    )
    backup_name = None
    with (
        _DirectoryAnchor(src.parent, source_parent_stat) as source_anchor,
        _DirectoryAnchor(dst.parent, destination_parent_stat) as destination_anchor,
    ):
        published = False
        if destination_exists:
            _require_destination_identity(dst, destination_stat)
            backup_name = _move_backup(destination_anchor, dst.name)
        try:
            source_stream, opened_stat = _open_validated_source(
                src, source_stat, source_anchor,
            )
            with source_stream:
                digest, total = _atomic_copy_bytes(
                    source_stream,
                    opened_stat,
                    dst,
                    destination_anchor,
                    overwrite=destination_exists,
                    pre_publish=lambda bytes_read: (
                        _require_open_source_unchanged(
                            source_stream, src, opened_stat, bytes_read,
                        ),
                        _require_destination_identity(dst, destination_stat),
                    ),
                )
                published = True
                try:
                    _require_open_source_unchanged(
                        source_stream, src, opened_stat, total,
                    )
                except Exception:
                    _rollback_move(destination_anchor, dst.name, backup_name)
                    backup_name = None
                    published = False
                    raise
            try:
                _require_source_identity(src, opened_stat)
                source_anchor.unlink(src.name)
            except Exception:
                _rollback_move(destination_anchor, dst.name, backup_name)
                backup_name = None
                raise
            if backup_name is not None:
                try:
                    destination_anchor.unlink(backup_name)
                except OSError:
                    # Restore both names if even rollback-backup cleanup fails.
                    destination_source_stat = dst.lstat()
                    restore_stream, restore_stat = _open_validated_source(
                        dst, destination_source_stat, destination_anchor,
                    )
                    with restore_stream:
                        _atomic_copy_bytes(
                            restore_stream,
                            restore_stat,
                            src,
                            source_anchor,
                            overwrite=False,
                            pre_publish=lambda bytes_read: _require_open_source_unchanged(
                                restore_stream, dst, restore_stat, bytes_read,
                            ),
                        )
                    _rollback_move(destination_anchor, dst.name, backup_name)
                    backup_name = None
                    raise
                backup_name = None
        except Exception:
            if backup_name is not None and not published:
                try:
                    destination_anchor.unlink(backup_name)
                except OSError:
                    pass
            raise
    return {
        "action": "move",
        "bytes": total,
        "destination": str(dst),
        "method": "copy-delete",
        "overwrite": bool(overwrite),
        "path": str(dst),
        "replaced": destination_exists,
        "sha256": digest,
        "source": str(src),
    }


def write_file(
    path: str,
    content: str,
    *,
    mode: str = "create",
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    p = resolve_mutation_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_mutation_access(p, developer_authorized)
    before = _read_text_if_file(p)
    before_lines = _line_count(before) if before is not None else _line_count_on_disk(p)
    data = (content or "").encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError("content exceeds max write bytes")
    mode = (mode or "create").lower()
    if mode not in {"create", "overwrite", "append"}:
        raise ValueError("mode must be create, overwrite, or append")
    if p.is_dir():
        raise ValueError("%s is a directory; cannot write file to a directory path" % p)
    if mode == "create" and p.exists():
        raise FileExistsError("file exists (use mode=overwrite to replace): %s" % p)
    missing_parents = []
    cursor = p.parent
    while not cursor.exists():
        missing_parents.append(str(cursor))
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    p.parent.mkdir(parents=True, exist_ok=True)
    if mode == "append":
        with p.open("a", encoding="utf-8", newline="") as f:
            f.write(content or "")
    else:
        p.write_text(content or "", encoding="utf-8", newline="")
    if mode != "append":
        after_lines = _line_count(content or "")
    elif before is not None:
        after_lines = _line_count(before + (content or ""))
    else:
        # Oversized existing file: never concatenate it just to count lines.
        after_lines = before_lines + _line_count(content or "")
    if mode in {"create", "append"}:
        lines_added = _line_count(content or "")
        lines_deleted = 0
        lines_edited = 0
        action = "create" if mode == "create" else "append"
    else:
        lines_added = max(0, after_lines - before_lines)
        lines_deleted = max(0, before_lines - after_lines)
        lines_edited = min(before_lines, after_lines) if before != (content or "") else 0
        action = "overwrite"
    written_bytes = p.stat().st_size if mode == "append" else len(data)
    return {
        "path": str(p),
        "bytes": written_bytes,
        "mode": mode,
        "action": action,
        "lines_before": before_lines,
        "lines_after": after_lines,
        "lines_added": lines_added,
        "lines_edited": lines_edited,
        "lines_deleted": lines_deleted,
        "created_directories": list(reversed(missing_parents)),
    }


def _batch_payload(operations):
    if isinstance(operations, str):
        if (
            len(operations) > MAX_BATCH_JSON_BYTES
            or len(operations.encode("utf-8")) > MAX_BATCH_JSON_BYTES
        ):
            raise ValueError("operations JSON exceeds max batch input bytes")
        try:
            operations = json.loads(operations)
        except (TypeError, ValueError) as exc:
            raise ValueError("operations_json must be valid JSON") from exc
    if not isinstance(operations, list):
        raise ValueError("operations must be a JSON list")
    if not operations:
        raise ValueError("operations list must not be empty")
    if len(operations) > MAX_BATCH_FILES:
        raise ValueError("operations exceeds max file count (%d)" % MAX_BATCH_FILES)
    return operations


def _batch_requested_path(path: str) -> Path:
    """Return the lexical requested path used for reparse-point checks."""
    cleaned = _reject_network_path(path)
    _require_plain_name_spelling(cleaned)
    candidate = Path(cleaned).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_root() / candidate
    return candidate.absolute()


def _batch_preflight(
    operations,
    *,
    extra_roots: str,
    bypass: bool,
) -> tuple[list[dict], int]:
    prepared = []
    results = []
    seen = set()
    seen_existing_identities = set()
    aggregate_bytes = 0
    snapshot_bytes = 0
    for index, operation in enumerate(operations):
        row = {"index": index, "status": "rejected"}
        try:
            if not isinstance(operation, dict):
                raise ValueError("operation must be an object")
            unknown = sorted(set(operation) - {"path", "content", "mode"})
            if unknown:
                raise ValueError(
                    "unsupported operation field(s): %s" % ", ".join(unknown)
                )
            path = operation.get("path")
            content = operation.get("content")
            mode = operation.get("mode")
            if not isinstance(path, str) or not path.strip():
                raise ValueError("path must be a non-empty string")
            path = _reject_network_path(path)
            if _foreign_absolute(path.strip()):
                raise PermissionError("path uses a non-native absolute form")
            if not isinstance(content, str):
                raise ValueError("content must be a string")
            if mode not in {"create", "overwrite"}:
                raise ValueError("mode must explicitly be create or overwrite")
            encoded = content.encode("utf-8")
            if len(encoded) > MAX_WRITE_BYTES:
                raise ValueError("content exceeds max write bytes")
            aggregate_bytes += len(encoded)
            if aggregate_bytes > MAX_BATCH_BYTES:
                raise ValueError(
                    "aggregate content exceeds max batch bytes (%d)"
                    % MAX_BATCH_BYTES
                )
            requested = _batch_requested_path(path)
            _require_no_reparse_components(requested)
            resolved = resolve_path(
                path, extra_roots=extra_roots, bypass=bypass, mutation=True,
            )
            authorized_roots = allowed_roots(extra_roots if bypass else "")
            authorized_root = next((
                root for root in authorized_roots
                if resolved == root or _is_inside(resolved, root)
            ), None)
            if authorized_root is None:
                raise PermissionError("path is outside every authorized root")
            # Batch writes are intended for ordinary project files.  Unlike the
            # developer-token escape hatch on the single-file tools, a batch
            # can never include runtime control state or credential material.
            relative = resolved.relative_to(authorized_root)
            if (
                _is_protected_mutation_path(resolved)
                or _is_protected_interpreter_environment(resolved)
                or _sensitive_mutation_component(resolved)
                or any(
                    part.lower() in SENSITIVE_READ_DIRECTORIES
                    for part in relative.parts
                )
            ):
                raise PermissionError("batch target is secret or control state")
            key = os.path.normcase(os.path.normpath(str(resolved)))
            if key in seen:
                raise ValueError("duplicate batch target")
            seen.add(key)
            exists = resolved.exists()
            metadata = None
            if exists:
                metadata = resolved.stat()
                if not resolved.is_file() or _is_reparse_point(resolved):
                    raise ValueError("batch target exists but is not a regular file")
                identity = (metadata.st_dev, metadata.st_ino)
                if metadata.st_ino and identity in seen_existing_identities:
                    raise ValueError("duplicate batch target by file identity")
                if metadata.st_ino:
                    seen_existing_identities.add(identity)
                if metadata.st_nlink > 1:
                    raise PermissionError(
                        "batch target is a hard link (%d names for one file)" % metadata.st_nlink
                    )
            if mode == "create" and exists:
                raise FileExistsError("file exists; use mode=overwrite")
            if mode == "overwrite" and not exists:
                raise FileNotFoundError("overwrite target does not exist")
            original = b""
            if exists:
                size = metadata.st_size
                if size > MAX_WRITE_BYTES:
                    raise ValueError("existing file exceeds rollback snapshot bytes")
                snapshot_bytes += size
                if snapshot_bytes > MAX_BATCH_SNAPSHOT_BYTES:
                    raise ValueError(
                        "existing files exceed aggregate rollback snapshot bytes (%d)"
                        % MAX_BATCH_SNAPSHOT_BYTES
                    )
                original = resolved.read_bytes()
            missing_parents = []
            cursor = resolved.parent
            while not cursor.exists():
                missing_parents.append(cursor)
                if cursor.parent == cursor:
                    break
                cursor = cursor.parent
            row.update({
                "path": str(resolved), "mode": mode, "status": "ready",
                "bytes": len(encoded),
            })
            prepared.append({
                "index": index,
                "path": resolved,
                "requested_path": path,
                "content": content,
                "mode": mode,
                "existed": exists,
                "original": original,
                "identity": (
                    (metadata.st_dev, metadata.st_ino)
                    if metadata is not None and metadata.st_ino else None
                ),
                "missing_parents": missing_parents,
            })
        except (OSError, TypeError, ValueError) as exc:
            row["error"] = str(exc)
        results.append(row)
    rejected = [row for row in results if row["status"] == "rejected"]
    if rejected:
        report = {
            "ok": False,
            "transaction": "not_started",
            "count": len(operations),
            "aggregate_bytes": aggregate_bytes,
            "snapshot_bytes": snapshot_bytes,
            "results": results,
        }
        raise BatchWriteError(
            "batch prevalidation rejected %d operation(s)" % len(rejected), report,
        )
    return prepared, aggregate_bytes, snapshot_bytes


def _rollback_batch(prepared: list[dict]) -> list[dict]:
    rollback = []
    for item in reversed(prepared):
        path = item["path"]
        row = {"index": item["index"], "path": str(path), "restored": False}
        try:
            _require_no_reparse_components(path)
            if _resolve_best_effort(path) != path:
                raise OSError("rollback target resolution changed")
            if item["existed"]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(item["original"])
                row.update({"restored": True, "action": "restore"})
            elif path.exists():
                if not path.is_file() or _is_reparse_point(path):
                    raise OSError("created target is no longer a regular file")
                path.unlink()
                row.update({"restored": True, "action": "remove_created"})
            else:
                row.update({"restored": True, "action": "already_absent"})
        except OSError as exc:
            row["error"] = str(exc)
        rollback.append(row)
    directories = {
        directory
        for item in prepared
        for directory in item["missing_parents"]
    }
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    rollback.sort(key=lambda row: row["index"])
    return rollback


def batch_write_files(
    operations,
    *,
    extra_roots: str = "",
    bypass: bool = False,
) -> dict:
    """Apply a bounded create/overwrite list with best-effort rollback.

    Every target, payload, mode, and rollback snapshot is validated before the
    first call to ``write_file``.  This function never permits append semantics,
    protected control/secret targets, duplicate targets, or reparse components.
    """
    payload = _batch_payload(operations)
    with _BATCH_WRITE_LOCK:
        prepared, aggregate_bytes, snapshot_bytes = _batch_preflight(
            payload, extra_roots=extra_roots, bypass=bypass,
        )
        results = []
        attempted_count = 0
        try:
            for item in prepared:
                _require_no_reparse_components(
                    _batch_requested_path(item["requested_path"])
                )
                if resolve_path(
                    item["requested_path"],
                    extra_roots=extra_roots,
                    bypass=bypass,
                    mutation=True,
                ) != item["path"]:
                    raise PermissionError("batch target resolution changed after preflight")
                if item["identity"] is not None:
                    current = item["path"].stat()
                    if (current.st_dev, current.st_ino) != item["identity"]:
                        raise PermissionError("batch target identity changed after preflight")
                result = write_file(
                    item["requested_path"],
                    item["content"],
                    mode=item["mode"],
                    extra_roots=extra_roots,
                    bypass=bypass,
                    developer_authorized=False,
                )
                results.append({
                    "index": item["index"],
                    "path": result["path"],
                    "mode": item["mode"],
                    "status": "written",
                    "action": result["action"],
                    "bytes": result["bytes"],
                    "lines_added": result.get("lines_added", 0),
                    "lines_edited": result.get("lines_edited", 0),
                    "lines_deleted": result.get("lines_deleted", 0),
                    "created_directories": result.get("created_directories", []),
                })
                attempted_count += 1
        except Exception as exc:
            attempted = prepared[:attempted_count]
            rollback = _rollback_batch(attempted)
            complete = all(row["restored"] for row in rollback)
            rolled_back = {row["index"]: row for row in rollback}
            transaction_results = []
            written_by_index = {row["index"]: row for row in results}
            failed_index = prepared[attempted_count]["index"]
            for item in prepared:
                index = item["index"]
                if index in written_by_index:
                    row = dict(written_by_index[index])
                    row["status"] = (
                        "rolled_back"
                        if rolled_back.get(index, {}).get("restored")
                        else "rollback_failed"
                    )
                elif index == failed_index:
                    row = {
                        "index": index, "path": str(item["path"]),
                        "mode": item["mode"], "status": "failed",
                        "error": str(exc),
                    }
                else:
                    row = {
                        "index": index, "path": str(item["path"]),
                        "mode": item["mode"], "status": "not_attempted",
                    }
                transaction_results.append(row)
            report = {
                "ok": False,
                "transaction": "rolled_back" if complete else "rollback_incomplete",
                "count": len(prepared),
                "aggregate_bytes": aggregate_bytes,
                "snapshot_bytes": snapshot_bytes,
                "failed_index": failed_index,
                "error": str(exc),
                "results": transaction_results,
                "rollback": rollback,
            }
            raise BatchWriteError("batch write failed: %s" % exc, report) from exc
    return {
        "ok": True,
        "transaction": "committed",
        "count": len(results),
        "aggregate_bytes": aggregate_bytes,
        "snapshot_bytes": snapshot_bytes,
        "results": results,
    }


def edit_file(
    path: str,
    old: str,
    new: str,
    *,
    count: int = 1,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    p = resolve_mutation_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_mutation_access(p, developer_authorized)
    _require_read_access(p, developer_authorized or bypass)
    if old == "":
        raise ValueError("old text must not be empty")
    # Decode without universal-newline translation. Replacing original slices
    # preserves bytes outside the edited span, including mixed line endings.
    if not p.exists():
        raise FileNotFoundError("file not found: %s" % p)
    if p.is_dir():
        raise ValueError("%s is a directory; use directory_tree or file_find" % p)
    if not p.is_file():
        raise ValueError("path is not a file: %s" % p)
    if p.stat().st_size > MAX_READ_BYTES:
        raise ValueError("file too large for safe text edit")
    try:
        raw = p.read_bytes()
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("file is not valid UTF-8 text") from exc
    if len(raw) > MAX_READ_BYTES:
        raise ValueError("file too large for safe text edit")
    max_count = max(1, min(1000, int(count or 1)))

    def normalise(value: str) -> str:
        return value.replace("\r\n", "\n").replace("\r", "\n")

    normal = normalise(text)
    wanted = normalise(old)
    replacement = normalise(new or "")
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    eol = "\r\n" if crlf > lf and crlf >= cr else ("\n" if lf >= cr else "\r")

    # Return offsets in the normalized view.  Exact matching is deliberately
    # tried first; the whitespace tiers are only a fallback and therefore can
    # never make an otherwise exact edit ambiguous.
    def exact_matches() -> list[tuple[int, int, int]]:
        found, cursor = [], 0
        while True:
            start = normal.find(wanted, cursor)
            if start < 0:
                return found
            line = normal.count("\n", 0, start) + 1
            found.append((start, start + len(wanted), line))
            cursor = start + max(1, len(wanted))

    def line_matches(mode: str) -> list[tuple[int, int, int]]:
        source_lines = normal.split("\n")
        old_lines = wanted.split("\n")
        trailing_newline = wanted.endswith("\n")
        if trailing_newline:
            old_lines.pop()
        starts, cursor = [], 0
        for line in source_lines:
            starts.append(cursor)
            cursor += len(line) + 1
        transform = (str.rstrip if mode == "rstrip" else str.strip)
        expected = [transform(line) for line in old_lines]
        found = []
        index = 0
        while index <= len(source_lines) - len(old_lines):
            block = [transform(line) for line in source_lines[index:index + len(old_lines)]]
            if block == expected:
                last = index + len(old_lines) - 1
                end = starts[last] + len(source_lines[last])
                if not trailing_newline or last < len(source_lines) - 1:
                    found.append((starts[index], end + int(trailing_newline), index + 1))
                    index += len(old_lines)
                    continue
            index += 1
        return found

    matches = exact_matches()
    tier = "exact"
    if not matches:
        matches = line_matches("rstrip")
        tier = "rstrip"
    if not matches:
        matches = line_matches("strip")
        tier = "strip"
    if not matches:
        raise ValueError("old text not found")
    if len(matches) > max_count:
        lines = ", ".join(str(item[2]) for item in matches[:8])
        raise ValueError(
            "old text matches %d places (lines %s); include more context or set count"
            % (len(matches), lines)
        )

    def indent_replacement(value: str, start: int) -> str:
        if tier == "exact":
            return value
        first_line = normal.split("\n")[normal.count("\n", 0, start)]
        indent = re.match(r"[ \t]*", first_line).group(0)
        return textwrap.indent(textwrap.dedent(value), indent)

    # Apply from right to left, avoiding offset shifts.  Each replacement uses
    # the file's dominant EOL while untouched slices retain their originals.
    next_text = text
    # Only CRLF changes character offsets. Index those boundaries once rather
    # than rescanning the complete prefix for every replacement.
    crlf_offsets = [match.start() - index for index, match in enumerate(re.finditer("\r\n", text))]

    def map_offset(offset: int) -> int:
        return offset + bisect_left(crlf_offsets, offset)

    changes = [(start, end, line, indent_replacement(replacement, start))
               for start, end, line in matches]
    for start, end, _line, value in reversed(changes):
        raw_start, raw_end = map_offset(start), map_offset(end)
        value = value.replace("\n", eol)
        next_text = next_text[:raw_start] + value + next_text[raw_end:]
    result = write_file(
        path,
        next_text,
        mode="overwrite",
        extra_roots=extra_roots,
        bypass=bypass,
        developer_authorized=developer_authorized,
    )
    replacements = min(len(matches), max_count)
    result["replacements"] = min(len(matches), max_count)
    result["action"] = "edit"
    result["lines_added"] = _line_count(new or "") * replacements
    result["lines_deleted"] = _line_count(old or "") * replacements
    result["lines_edited"] = replacements
    if tier != "exact":
        result["note"] = "matched with normalised whitespace"
    suffix = p.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(next_text.encode("utf-8"), filename=str(p))
            result["syntax"] = "ok"
        except SyntaxError as exc:
            result["syntax"] = "SyntaxError line %s: %s" % (exc.lineno, exc.msg)
    elif suffix == ".json":
        try:
            json.loads(next_text.encode("utf-8"))
            result["syntax"] = "ok"
        except json.JSONDecodeError as exc:
            result["syntax"] = "JSONDecodeError line %s: %s" % (exc.lineno, exc.msg)
    lines = normalise(next_text).splitlines()
    echo_numbers, delta = set(), 0
    for start, end, line, value in changes:
        changed_line = line + delta
        extent = max(1, len(value.splitlines()))
        echo_numbers.update(range(max(1, changed_line - 3),
                                  min(len(lines), changed_line + extent - 1 + 3) + 1))
        delta += value.count("\n") - normal[start:end].count("\n")
    numbers = sorted(echo_numbers)
    result["text"] = "\n".join("%6d  %s" % (number, lines[number - 1]) for number in numbers[:60])
    if len(numbers) > 60:
        result["echo_truncated"] = True
    return result


def delete_path(
    path: str,
    *,
    recursive: bool = False,
    dry_run: bool = True,
    confirm: str = "",
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    requested = _requested_path(path)
    p = resolve_mutation_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_mutation_access(p, developer_authorized)
    if recursive:
        _require_safe_recursive_delete(
            requested,
            p,
            extra_roots=extra_roots,
            bypass=bypass,
            developer_authorized=developer_authorized,
        )
    exists = p.exists()
    line_count = _line_count_on_disk(p)
    required = "DELETE %s" % p
    if dry_run or confirm != required:
        return {
            "path": str(p),
            "exists": exists,
            "dry_run": True,
            "deleted": False,
            "lines_deleted": 0,
            "would_delete_lines": line_count,
            "required_confirm": required,
        }
    if not exists:
        return {
            "path": str(p),
            "exists": False,
            "dry_run": False,
            "deleted": False,
            "lines_deleted": 0,
        }
    is_directory = p.is_dir()
    if is_directory and not recursive:
        raise ValueError("directory delete requires recursive=True")
    if not developer_authorized and os.name != "nt":
        # POSIX: remove through the descriptor-relative executor. A host that
        # lacks the dir_fd/O_NOFOLLOW primitives raises PlatformCapabilityError
        # instead of falling back to the pathname operations below.
        _delete_through_intent(
            p, recursive=recursive, extra_roots=extra_roots, bypass=bypass,
        )
    elif is_directory:
        # Developer-authorized deletes and Windows keep the pathname walk.
        # Windows has no stdlib dir_fd primitives; its guarantee is the
        # reparse-point checks, not check/use race resistance.
        if developer_authorized:
            _delete_tree_developer(p)
        else:
            _delete_tree_guarded(p)
        p.rmdir()
    else:
        p.unlink()
    return {
        "path": str(p),
        "exists": True,
        "dry_run": False,
        "deleted": True,
        "action": "delete",
        "lines_deleted": line_count,
    }


# --- structured data inspection ---------------------------------------------

INSPECT_PREVIEW_ITEMS = 20
# Wall-clock bound on the SQLite preview's row counts.
INSPECT_SQLITE_SECONDS = 5.0
INSPECT_PREVIEW_CHARS = 2000
# Walking a compressed TAR decompresses every payload to reach the next
# header; previews stop at these bounds and report counts as floors.
INSPECT_MAX_ARCHIVE_MEMBERS = 10_000
INSPECT_MAX_ARCHIVE_SCAN_BYTES = 64 * 1024 * 1024


class _InspectSizeError(Exception):
    """Raised when a file exceeds the inspection byte budget."""


def _inspect_text_payload(p: Path, max_bytes: int) -> str:
    size = p.stat().st_size
    if size > max_bytes:
        raise _InspectSizeError(size)
    return p.read_text(encoding="utf-8", errors="replace")


def _inspect_json(p: Path, max_bytes: int) -> dict:
    import json

    payload = json.loads(_inspect_text_payload(p, max_bytes))
    out = {"kind": "json", "type": type(payload).__name__}
    if isinstance(payload, dict):
        keys = list(payload.keys())
        out["keys"] = ", ".join(str(k) for k in keys[:INSPECT_PREVIEW_ITEMS])
        out["key_count"] = len(keys)
    elif isinstance(payload, list):
        out["items"] = len(payload)
        if payload and isinstance(payload[0], dict):
            out["item_keys"] = ", ".join(
                str(k) for k in list(payload[0].keys())[:INSPECT_PREVIEW_ITEMS]
            )
    preview = json.dumps(payload, ensure_ascii=False, indent=2)
    out["text"] = preview[:INSPECT_PREVIEW_CHARS] + (
        "\n… (truncated)" if len(preview) > INSPECT_PREVIEW_CHARS else ""
    )
    return out


def _inspect_jsonl(p: Path, max_bytes: int) -> dict:
    import json

    text = _inspect_text_payload(p, max_bytes)
    lines = [line for line in text.splitlines() if line.strip()]
    out = {"kind": "jsonl", "records": len(lines)}
    if lines:
        try:
            first = json.loads(lines[0])
            if isinstance(first, dict):
                out["record_keys"] = ", ".join(
                    str(k) for k in list(first.keys())[:INSPECT_PREVIEW_ITEMS]
                )
        except ValueError:
            out["note"] = "first line is not valid JSON"
    return out


def _inspect_toml(p: Path, max_bytes: int) -> dict:
    import tomllib

    size = p.stat().st_size
    if size > max_bytes:
        raise _InspectSizeError(size)
    with p.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise _InspectSizeError(len(raw))
    payload = tomllib.loads(raw.decode("utf-8"))
    tables = list(payload.keys())
    return {
        "kind": "toml",
        "tables": ", ".join(tables[:INSPECT_PREVIEW_ITEMS]),
        "table_count": len(tables),
    }


def _inspect_yaml(p: Path, max_bytes: int) -> dict:
    try:
        import yaml  # optional dependency
    except ImportError:
        return {
            "kind": "yaml",
            "note": "PyYAML is not installed; showing raw head only",
            "text": _inspect_text_payload(p, max_bytes)[:INSPECT_PREVIEW_CHARS],
        }
    payload = yaml.safe_load(_inspect_text_payload(p, max_bytes))
    out = {"kind": "yaml", "type": type(payload).__name__}
    if isinstance(payload, dict):
        out["keys"] = ", ".join(
            str(k) for k in list(payload.keys())[:INSPECT_PREVIEW_ITEMS]
        )
    elif isinstance(payload, list):
        out["items"] = len(payload)
    return out


def _inspect_csv(p: Path, max_bytes: int, delimiter: str) -> dict:
    import csv
    import io

    text = _inspect_text_payload(p, max_bytes)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = list(reader)
    out = {
        "kind": "tsv" if delimiter == "\t" else "csv",
        "rows": max(0, len(rows) - 1),
    }
    if rows:
        out["columns"] = ", ".join(rows[0][:INSPECT_PREVIEW_ITEMS])
        out["column_count"] = len(rows[0])
        if len(rows) > 1:
            sample = rows[1][:INSPECT_PREVIEW_ITEMS]
            out["sample_row"] = ", ".join(
                cell[:40] for cell in sample
            )
    return out


def _inspect_sqlite(p: Path) -> dict:
    import sqlite3
    import time
    from urllib.parse import quote

    # SQLite percent-decodes a URI path and ends it at '?' or '#', so the
    # checked name is encoded: a file named "memory.db#.db" or "x%2F..%2Fa.db"
    # must open itself read-only, not a sibling (with mode=ro cut off).
    uri = "file:%s?mode=ro" % quote(p.as_posix(), safe="/:")
    conn = owned_sqlite_connect(uri, uri=True)
    closing = threading.Lock()
    closed = threading.Event()
    timer: threading.Timer | None = None

    def _interrupt() -> None:
        with closing:
            if not closed.is_set():
                conn.interrupt()

    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        # COUNT(*) over an untrusted database is a full scan per table; past
        # the deadline every remaining count is interrupted and shown as "?".
        # The progress handler refuses each later statement as it starts; a
        # single long scan runs inside one opcode the handler never sees, so
        # a timer interrupts it (``interrupt`` may be called from any thread).
        deadline = time.monotonic() + INSPECT_SQLITE_SECONDS
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1)
        timer = threading.Timer(max(0.0, INSPECT_SQLITE_SECONDS), _interrupt)
        timer.daemon = True
        timer.start()
        counts = {}
        for table in tables[:INSPECT_PREVIEW_ITEMS]:
            try:
                counts[table] = conn.execute(
                    'SELECT COUNT(*) FROM "%s"' % table.replace('"', '""')
                ).fetchone()[0]
            except sqlite3.Error:
                counts[table] = "?"
    finally:
        if timer is not None:
            timer.cancel()
        with closing:
            closed.set()
            conn.close()
    return {
        "kind": "sqlite",
        "tables": len(tables),
        "text": "\n".join(
            "%s: %s rows" % (name, counts[name]) for name in counts
        ) or "(no tables)",
    }


class ArchivePreviewRejected(ValueError):
    """An archive preview stopped because the archive exceeds a reader bound."""


def _inspect_zip(p: Path) -> dict:
    import zipfile

    from sonder_runtime.application.security.bounded_archives import (
        ZipCentralDirectoryLimitError,
        require_zip_entry_bound,
        zip_central_directory,
    )

    # Read only the end-of-central-directory record first: zipfile builds
    # one ZipInfo per declared entry when it opens the archive.
    declared, _directory_bytes = zip_central_directory(p)
    if declared > INSPECT_MAX_ARCHIVE_MEMBERS:
        return {
            "kind": "zip",
            "members": declared,
            "expanded_bytes": None,
            "truncated": True,
            "text": "(central directory declares %d entries; preview limit is %d)"
            % (declared, INSPECT_MAX_ARCHIVE_MEMBERS),
        }
    # Also bound the central-directory size (names, extra fields, comments)
    # before zipfile parses it; raises ZipCentralDirectoryLimitError.
    try:
        require_zip_entry_bound(p, INSPECT_MAX_ARCHIVE_MEMBERS)
    except ZipCentralDirectoryLimitError as exc:
        raise ArchivePreviewRejected(
            "zip preview rejected: central directory exceeds reader bound: %s" % exc
        ) from None
    with zipfile.ZipFile(p) as archive:
        names = archive.namelist()
        total = sum(info.file_size for info in archive.infolist())
    listing = "\n".join(names[:INSPECT_PREVIEW_ITEMS])
    if len(names) > INSPECT_PREVIEW_ITEMS:
        listing += "\n… (%d more)" % (len(names) - INSPECT_PREVIEW_ITEMS)
    return {
        "kind": "zip",
        "members": len(names),
        "expanded_bytes": total,
        "truncated": False,
        "text": listing,
    }


def _inspect_tar(p: Path) -> dict:
    from sonder_runtime.application.security.bounded_archives import (
        TarMetadataLimitError,
        open_bounded,
    )

    names = []
    expanded = 0
    truncated = False
    try:
        with open_bounded(p) as archive:
            # Iterate instead of getmembers(): stop before decompressing past
            # the scan budget or collecting an unbounded member list.
            for member in archive:
                names.append(member.name)
                expanded += max(0, int(member.size))
                if (
                    len(names) >= INSPECT_MAX_ARCHIVE_MEMBERS
                    or expanded >= INSPECT_MAX_ARCHIVE_SCAN_BYTES
                ):
                    # Do not peek at the next header: reaching it would
                    # decompress this member's payload.  Stopping here means
                    # the counts may be incomplete, so they are floors.
                    truncated = True
                    break
    except TarMetadataLimitError as exc:
        raise ArchivePreviewRejected(
            "tar preview rejected: metadata exceeds reader bound: %s" % exc
        ) from None
    listing = "\n".join(names[:INSPECT_PREVIEW_ITEMS])
    if len(names) > INSPECT_PREVIEW_ITEMS:
        listing += "\n… (%d more)" % (len(names) - INSPECT_PREVIEW_ITEMS)
    if truncated:
        listing += "\n… (scan stopped at preview bound; counts are floors)"
    return {
        "kind": "tar",
        "members": len(names),
        "expanded_bytes": expanded,
        "truncated": truncated,
        "text": listing,
    }


def _inspect_ini(p: Path, max_bytes: int) -> dict:
    import configparser

    parser = configparser.ConfigParser()
    parser.read_string(_inspect_text_payload(p, max_bytes))
    sections = parser.sections()
    return {
        "kind": "ini",
        "sections": ", ".join(sections[:INSPECT_PREVIEW_ITEMS]),
        "section_count": len(sections),
    }


_INSPECTORS = {
    ".json": lambda p, m: _inspect_json(p, m),
    ".jsonl": lambda p, m: _inspect_jsonl(p, m),
    ".ndjson": lambda p, m: _inspect_jsonl(p, m),
    ".toml": lambda p, m: _inspect_toml(p, m),
    ".yaml": lambda p, m: _inspect_yaml(p, m),
    ".yml": lambda p, m: _inspect_yaml(p, m),
    ".csv": lambda p, m: _inspect_csv(p, m, ","),
    ".tsv": lambda p, m: _inspect_csv(p, m, "\t"),
    ".db": lambda p, m: _inspect_sqlite(p),
    ".sqlite": lambda p, m: _inspect_sqlite(p),
    ".sqlite3": lambda p, m: _inspect_sqlite(p),
    ".zip": lambda p, m: _inspect_zip(p),
    ".tar": lambda p, m: _inspect_tar(p),
    ".tgz": lambda p, m: _inspect_tar(p),
    ".ini": lambda p, m: _inspect_ini(p, m),
    ".cfg": lambda p, m: _inspect_ini(p, m),
}


def inspect_data(
    path: str,
    *,
    max_bytes: int = MAX_READ_BYTES,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict:
    """Structured, read-only preview of a data file inside allowed roots.

    Understands JSON/JSONL/TOML/YAML/CSV/TSV/SQLite/ZIP/TAR/INI by suffix
    and falls back to text statistics or a binary signature preview. Never
    executes content and never returns more than a bounded preview.
    """
    p = resolve_path(path, extra_roots=extra_roots, bypass=bypass)
    _require_read_access(p, developer_authorized or bypass)
    if not p.exists():
        raise ValueError("no such file: %s" % p)
    if p.is_dir():
        raise ValueError("%s is a directory; use directory_tree" % p)
    size = p.stat().st_size
    suffix = p.suffix.lower()
    if suffix == ".gz" and p.name.lower().endswith(".tar.gz"):
        suffix = ".tgz"
    base = {"path": str(p), "bytes": size}
    inspector = _INSPECTORS.get(suffix)
    if inspector is not None:
        try:
            result = inspector(p, max_bytes)
        except _InspectSizeError:
            # Size-guard failures are caller errors: surface them, do not
            # swallow into a soft result.
            raise ValueError(
                "file is %d bytes; inspection parses at most %d"
                % (size, max_bytes)
            )
        except Exception as exc:
            # Malformed content (bad JSON/TOML/CSV, corrupt archive) is a
            # reportable finding, not a crash.
            result = {
                "kind": suffix.lstrip("."),
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:200]),
            }
        base.update(result)
        return base
    # Unknown suffix: text stats when it decodes, binary signature otherwise.
    head = p.open("rb").read(min(size, 4096))
    if b"\x00" in head:
        base.update({
            "kind": "binary",
            "signature": head[:16].hex(" "),
        })
        return base
    if size > max_bytes:
        base.update({"kind": "text", "note": "too large to scan fully"})
        return base
    text = p.read_text(encoding="utf-8", errors="replace")
    base.update({
        "kind": "text",
        "lines": _line_count(text),
        "text": text[:INSPECT_PREVIEW_CHARS] + (
            "\n… (truncated)" if len(text) > INSPECT_PREVIEW_CHARS else ""
        ),
    })
    return base
