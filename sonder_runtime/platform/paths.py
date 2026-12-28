"""Canonical filesystem locations for Sonder runtime state.

The root ``sonder_paths`` module is retained as a compatibility alias for
legacy and release tooling. Runtime ownership lives here so packaged code has
one path implementation and one module identity.
"""
from __future__ import annotations

import contextlib
import os
import logging
import ntpath
import platform
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from sonder_runtime.platform.private_files import (
    _EXTENDED_LOCAL_RE as _EXTENDED_LOCAL_RE,
    _strip_extended_or_refuse_prefixed as _strip_extended_or_refuse_prefixed,
    ensure_private_dir,
    parse_local_root as parse_local_root,
    tighten_existing_stores,
    try_parse_local_root as try_parse_local_root,
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:$")
_LEGACY_DB_MIGRATION_POLL_SECONDS = 0.02
_LEGACY_DB_MIGRATION_STALE_LOCK_SECONDS = 30.0
_LEGACY_DB_MIGRATION_LOCK_RELEASE_SECONDS = 5.0
_LEGACY_DB_MIGRATION_WAIT_SECONDS = 30.0
# A live migrator may keep copying past one wait window; waiters keep waiting
# while it is alive, but never past this hard cap.
_LEGACY_DB_MIGRATION_HARD_CAP_SECONDS = 600.0
_LEGACY_DB_MIGRATION_THREAD_LOCK = threading.Lock()
_HOME_OVERRIDE_LOCK = threading.RLock()
_HOME_OVERRIDE: Path | None = None


def configure_home(home: str | os.PathLike[str] | Path) -> None:
    """Set the process-local state home used by subsequent path lookups.

    The override is intentionally kept in memory rather than exported to the
    process environment.  Invalid input errors are deliberately generic so a
    sensitive path is never copied into an exception or log message.
    """
    if not isinstance(home, (str, os.PathLike)):
        raise TypeError("home must be a path-like value")
    raw_home = os.fspath(home)
    if not isinstance(raw_home, str) or not raw_home.strip():
        raise ValueError("home must not be empty")
    configured = Path(raw_home).expanduser()
    with _HOME_OVERRIDE_LOCK:
        global _HOME_OVERRIDE
        _HOME_OVERRIDE = configured


def reset_home() -> None:
    """Clear the process-local home override and restore environment lookup."""
    with _HOME_OVERRIDE_LOCK:
        global _HOME_OVERRIDE
        _HOME_OVERRIDE = None


def _configured_home() -> Path | None:
    """Return an atomic snapshot of the process-local home override."""
    with _HOME_OVERRIDE_LOCK:
        return _HOME_OVERRIDE


def configured_home() -> Path | None:
    """The process-local typed state home, or ``None`` when none is set.

    Callers whose path must agree with another process that may not share
    this process-local override (for example an operator CLI and the
    nightly) use this to detect that the environment alone no longer
    determines ``state_path``.
    """
    return _configured_home()


def windows_system_drive(env=None) -> str:
    """Return the active Windows system drive, falling back only to ``C:``."""
    values = os.environ if env is None else env
    drive = str(values.get("SystemDrive", "")).strip()
    if _WINDOWS_DRIVE_RE.fullmatch(drive):
        return drive.upper()
    root_drive = ntpath.splitdrive(str(values.get("SystemRoot", "")))[0]
    if _WINDOWS_DRIVE_RE.fullmatch(root_drive):
        return root_drive.upper()
    return "C:"


def windows_program_files(*, x86=False, env=None) -> str:
    """Resolve Program Files without embedding a particular machine's drive."""
    values = os.environ if env is None else env
    key = "ProgramFiles(x86)" if x86 else "ProgramFiles"
    configured = str(values.get(key, "")).strip()
    if configured:
        return configured
    leaf = "Program Files (x86)" if x86 else "Program Files"
    return ntpath.join(windows_system_drive(values), "\\", leaf)


def bash_executable(*, env=None, platform_name=None, which=None) -> str | None:
    """Return a Bash that accepts native paths, excluding Windows' WSL shim."""
    values = os.environ if env is None else env
    system = os.name if platform_name is None else platform_name
    finder = shutil.which if which is None else which
    if system == "nt":
        candidates = [
            Path(windows_program_files(env=values)) / "Git" / "bin" / "bash.exe",
            Path(windows_program_files(env=values)) / "Git" / "usr" / "bin" / "bash.exe",
        ]
        local = str(values.get("LOCALAPPDATA", "")).strip()
        if local:
            candidates.extend([
                Path(local) / "Programs" / "Git" / "bin" / "bash.exe",
                Path(local) / "Programs" / "Git" / "usr" / "bin" / "bash.exe",
            ])
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        resolved = finder("bash") or finder("sh")
        if not resolved:
            return None
        normalized = os.path.normcase(os.path.abspath(resolved))
        system_root = str(values.get("SystemRoot", "")).strip()
        blocked_roots = [
            os.path.normcase(os.path.abspath(os.path.join(system_root, "System32")))
            if system_root else "",
            os.path.normcase(os.path.abspath(os.path.join(local, "Microsoft", "WindowsApps")))
            if local else "",
        ]
        if any(root and os.path.commonpath([normalized, root]) == root for root in blocked_roots):
            return None
        return resolved
    return finder("bash") or finder("sh")


def default_machine_home(*, env=None, platform_name=None) -> Path:
    """Return the machine-wide Sonder root for the current operating system."""
    values = os.environ if env is None else env
    override = str(values.get("SONDER_MACHINE_HOME", "")).strip()
    if override:
        return Path(override).expanduser()
    if (os.name if platform_name is None else platform_name) == "nt":
        common = str(values.get("PROGRAMDATA", "")).strip() or str(values.get("ALLUSERSPROFILE", "")).strip()
        if common:
            return Path(common) / "Sonder"
        return Path(ntpath.join(windows_system_drive(values), "\\", "ProgramData", "Sonder"))
    return Path("/opt/sonder")


def macos_default_home(user_home: Path | None = None) -> Path:
    """Use the native macOS location without hiding an existing legacy store."""
    root = Path.home() if user_home is None else Path(user_home)
    native = root / "Library" / "Application Support" / "sonder"
    legacy = root / ".local" / "share" / "sonder"
    if legacy.exists() and not native.exists():
        return legacy
    return native


def env_home_override(env=None) -> str:
    """Return the state-home override from the environment, or ``""``.

    The one documented precedence (docs/wiki/03-configuration.md):
    ``SONDER_STATE_HOME`` first, then ``SONDER_HOME``.  Blank values count as
    unset.  Both ``default_home`` and the typed config use this resolver.
    """
    values = os.environ if env is None else env
    for key in ("SONDER_STATE_HOME", "SONDER_HOME"):
        raw = str(values.get(key, ""))
        if raw.strip():
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
                return raw
            return raw.strip()
    return ""


def default_home() -> Path:
    configured = _configured_home()
    if configured is not None:
        return configured
    return environment_home()


def environment_home() -> Path:
    """The home derived from the environment/OS, ignoring the typed override."""
    override = env_home_override()
    if override:
        return Path(override).expanduser()
    system = platform.system()
    if system == "Windows" or (not system and os.name == "nt"):
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if root:
            return Path(root) / "sonder"
        profile = os.environ.get("USERPROFILE", "").strip()
        if profile:
            return Path(profile) / "AppData" / "Local" / "sonder"
        drive = os.environ.get("SystemDrive", "").strip() or "C:"
        suffix = "" if drive.endswith(("\\", "/")) else os.sep
        return Path(drive + suffix) / "Sonder"
    if system == "Darwin":
        return macos_default_home()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "sonder"
    return Path.home() / ".local" / "share" / "sonder"


def default_workspace_root(*, env=None, platform_name=None) -> Path | None:
    """The app-owned folder that holds work started without a project.

    ``SONDER_DEFAULT_WORKSPACE_ROOT`` (``[state].default_workspace_root``)
    wins.  Otherwise it is ``%USERPROFILE%\\Sonder\\workspaces`` on Windows and
    ``~/Sonder/workspaces`` elsewhere: per user, visible in the user's home
    like Codex's and Claude's app-managed workspaces, and outside the state
    home.  Returns None when no user home is known; the caller must not guess
    one, because the state home's own fallback (``C:\\Sonder``) would contain it.
    """
    values = os.environ if env is None else env
    try:
        override = str(values.get("SONDER_DEFAULT_WORKSPACE_ROOT", "")).strip()
        if override:
            return Path(override).expanduser()
        if (os.name if platform_name is None else platform_name) == "nt":
            profile = str(values.get("USERPROFILE", "")).strip()
        else:
            profile = str(values.get("HOME", "")).strip()
            if not profile and env is None:
                profile = str(Path.home())  # the password database, as Python does
    except (RuntimeError, KeyError):  # expanduser/home() with no user home
        return None
    return Path(profile) / "Sonder" / "workspaces" if profile else None


PROJECTS_FOLDER_NAME = "projects"


def default_projects_root(*, env=None, platform_name=None) -> Path | None:
    """``<default_workspace_root>/projects``: where project folders live.

    A fixed subdirectory of the default workspace root, with no setting of its
    own.  Only a path is returned: nothing is created or touched.  None when
    :func:`default_workspace_root` has no user home to build on.
    """
    root = default_workspace_root(env=env, platform_name=platform_name)
    return None if root is None else root / PROJECTS_FOLDER_NAME


def _home_needs_candidate_traverse() -> bool:
    """A uid-separated selfmod candidate must traverse the home (0711)."""
    return bool(os.environ.get("SONDER_SELFMOD_CANDIDATE_UID", "").strip())


def _ensure_state_home(home: Path) -> Path:
    # The state home holds credentials, sessions and conversations; it is
    # owner-only on POSIX (see ``private_files`` for the exact rules).
    secured = ensure_private_dir(home, traverse=_home_needs_candidate_traverse())
    tighten_existing_stores(secured)
    return secured


def ensure_home() -> Path:
    return _ensure_state_home(default_home())


def state_path(name: str, env_var: str = "") -> str:
    configured = _configured_home()
    if configured is not None:
        _ensure_state_home(configured)
        return str(configured / name)
    if env_var:
        override = os.environ.get(env_var, "").strip()
        if override:
            return str(Path(override).expanduser())
    return str(ensure_home() / name)


def _legacy_memory_db_path() -> Path:
    """Locate the legacy root database while ownership lives in the package."""
    module_path = Path(__file__).resolve()
    # Preserve the historical test/deployment seam that models a root module
    # by replacing __file__ with a path named sonder_paths.py.
    if module_path.name == "sonder_paths.py":
        return module_path.with_name("memory.db")
    return module_path.parents[2] / "memory.db"


def memory_db_path() -> str:
    override = os.environ.get("SONDER_DB", "").strip()
    if override:
        return str(Path(override).expanduser())
    target = ensure_home() / "memory.db"
    legacy = _legacy_memory_db_path()
    if not target.exists() and legacy.exists() and legacy.resolve() != target.resolve():
        # Serialize callers in one process before taking the cross-process
        # lock. This avoids same-process readers keeping a Windows lock file
        # open while the elected migrator is publishing the target.
        if not _acquire_thread_lock_while_live():
            raise TimeoutError(
                "legacy memory migration thread wait timed out; holder pid=%s host=%s"
                % (os.getpid(), platform.node())
            )
        try:
            if not target.exists():
                _migrate_legacy_memory_db(legacy, target)
        finally:
            _LEGACY_DB_MIGRATION_THREAD_LOCK.release()
    return str(target)


def _migration_lock_owner(lock: Path) -> tuple[int | None, float | None]:
    """Read the advisory owner record without trusting a partial crash write."""
    try:
        lines = _migration_owner_record(lock)
        return int(lines[0]), float(lines[1])
    except (OSError, ValueError, IndexError):
        return None, None


def _migration_owner_alive(
    pid: int | None, expected_identity: str | None = None, host: str | None = None,
) -> bool:
    if not pid or pid <= 0:
        return False
    if host and host != platform.node():
        return True
    from sonder_runtime.adapters.process_liveness import PROCESS_DEAD, probe_process

    state, _ = probe_process(pid, expected_identity=expected_identity)
    return state != PROCESS_DEAD


def _migration_owner_record(lock: Path) -> tuple[str, ...]:
    try:
        with lock.open(encoding="ascii") as stream:
            return tuple(stream.read(4096).splitlines())
    except OSError:
        return ()


def _release_migration_lock(lock: Path) -> bool:
    """Delete a migration lock this process owns, retrying Windows races."""
    deadline = time.time() + _LEGACY_DB_MIGRATION_LOCK_RELEASE_SECONDS
    while True:
        try:
            lock.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(_LEGACY_DB_MIGRATION_POLL_SECONDS)


def _reclaim_abandoned_migration_lock(lock: Path) -> bool:
    """Remove a dead or long-abandoned migration lock, never a live owner."""
    pid, started = _migration_lock_owner(lock)
    record = _migration_owner_record(lock)
    identity = (record[3] or None) if len(record) > 3 else None
    host = record[4] if len(record) > 4 else None
    if _migration_owner_alive(pid, identity, host):
        return False
    try:
        age = max(0.0, time.time() - (started or lock.stat().st_mtime))
    except OSError:
        return False
    if age < _LEGACY_DB_MIGRATION_STALE_LOCK_SECONDS:
        return False
    try:
        if _migration_owner_record(lock) != record:
            return False
        if _migration_owner_alive(pid, identity, host):
            return False
        lock.unlink()
        return True
    except OSError:
        return False


def _path_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _migrate_legacy_memory_db(legacy: Path, target: Path) -> None:
    """Copy one legacy SQLite store without racing another startup process."""
    from sonder_runtime.adapters.filesystem.durable_locks import (
        LockTimeout, exclusive_file_lock,
    )

    # Persistent OS lock serializes reclamation as well as publication. The
    # legacy lease remains readable for mixed-version startup diagnostics.
    guard = target.with_name(".%s.legacy-migrate.guard" % target.name)
    hard_deadline = time.monotonic() + _LEGACY_DB_MIGRATION_HARD_CAP_SECONDS
    unknown_holder_retried = False
    while True:
        stack = contextlib.ExitStack()
        try:
            wait_budget = min(
                _LEGACY_DB_MIGRATION_WAIT_SECONDS,
                max(0.0, hard_deadline - time.monotonic()),
            )
            stack.enter_context(exclusive_file_lock(
                guard, timeout=wait_budget,
                purpose="legacy memory database migration",
            ))
        except LockTimeout as exc:
            # A holder that is still alive is presumably still copying: keep
            # waiting (up to the hard cap) instead of failing the startup.
            # ``exc.holder`` is also transiently ``None`` between ``_try_lock``
            # and ``_publish_owner`` or between ``_clear_owner`` and
            # ``_unlock``; give one grace window per unattributed handoff.
            if time.monotonic() >= hard_deadline:
                raise
            if exc.holder is None:
                if unknown_holder_retried:
                    raise
                unknown_holder_retried = True
                continue
            unknown_holder_retried = False
            if not _guard_holder_alive(exc.holder):
                raise
            continue
        break
    with stack:
        _migrate_legacy_memory_db_owned(legacy, target)


def _guard_holder_alive(holder) -> bool:
    if not isinstance(holder, dict):
        return False
    pid = holder.get("pid")
    identity = holder.get("process_identity")
    host = holder.get("host")
    if type(pid) is not int:
        return False
    return _migration_owner_alive(
        pid,
        identity if isinstance(identity, str) else None,
        host if isinstance(host, str) else None,
    )


def _acquire_thread_lock_while_live() -> bool:
    """Acquire the in-process migration lock; its holder is a live thread."""
    hard_deadline = time.monotonic() + _LEGACY_DB_MIGRATION_HARD_CAP_SECONDS
    while True:
        if _LEGACY_DB_MIGRATION_THREAD_LOCK.acquire(
            timeout=_LEGACY_DB_MIGRATION_WAIT_SECONDS,
        ):
            return True
        if time.monotonic() >= hard_deadline:
            return False


def _migrate_legacy_memory_db_owned(legacy: Path, target: Path) -> None:
    from sonder_runtime.adapters.process_liveness import process_identity

    lock = target.with_name(".%s.legacy-migrate.lock" % target.name)
    stage_paths: list[Path] = []
    deadline = time.monotonic() + _LEGACY_DB_MIGRATION_WAIT_SECONDS
    next_report = 0.0
    while not target.exists():
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # The owner publishes the target before releasing the advisory
            # lock.  A waiter must not keep waiting on a live PID after the
            # migration is already complete (notably on Windows, where a
            # concurrent lock-file read can briefly delay unlink).
            if target.exists():
                return
            if _reclaim_abandoned_migration_lock(lock):
                continue
            now = time.monotonic()
            holder = _migration_owner_record(lock)
            if now >= deadline:
                raise TimeoutError("legacy memory migration timed out; holder=%r" % (holder,))
            if now >= next_report:
                logging.getLogger(__name__).warning(
                    "Waiting for legacy memory migration; holder=%r", holder,
                )
                next_report = now + 5.0
            time.sleep(_LEGACY_DB_MIGRATION_POLL_SECONDS)
            continue
        try:
            record = "%d\n%.6f\n%s\n%s\n%s\n" % (
                os.getpid(), time.time(), uuid.uuid4().hex,
                process_identity(os.getpid()) or "", platform.node(),
            )
            os.write(fd, record.encode("ascii"))
            os.fsync(fd)
            if target.exists():
                return
            nonce = uuid.uuid4().hex
            staged_db = target.with_name(".%s.%s.tmp" % (target.name, nonce))
            stage_paths.append(staged_db)
            staged_sidecars: list[tuple[Path, Path]] = []
            # Copy the database and any WAL/SHM sidecars consistently: retry if
            # a concurrent writer updates either file mid-copy so we never pair
            # a database snapshot with a stale or torn -wal.
            for _attempt in range(5):
                before_db = _path_stamp(legacy)
                before_wal = _path_stamp(Path(str(legacy) + "-wal"))
                before_shm = _path_stamp(Path(str(legacy) + "-shm"))
                shutil.copy2(legacy, staged_db)
                staged_sidecars.clear()
                for suffix in ("-shm", "-wal"):
                    source = Path(str(legacy) + suffix)
                    if source.exists():
                        staged = target.with_name(
                            ".%s%s.%s.tmp" % (target.name, suffix, nonce)
                        )
                        shutil.copy2(source, staged)
                        if staged not in stage_paths:
                            stage_paths.append(staged)
                        staged_sidecars.append((staged, Path(str(target) + suffix)))
                after_db = _path_stamp(legacy)
                after_wal = _path_stamp(Path(str(legacy) + "-wal"))
                after_shm = _path_stamp(Path(str(legacy) + "-shm"))
                if (after_db, after_wal, after_shm) == (before_db, before_wal, before_shm):
                    break
            # Never leave a stale -wal/-shm beside a newly migrated database.
            for suffix in ("-shm", "-wal"):
                sidecar_dest = Path(str(target) + suffix)
                if not any(dest == sidecar_dest for _s, dest in staged_sidecars):
                    sidecar_dest.unlink(missing_ok=True)
            published_sidecars: list[Path] = []
            try:
                for staged, destination in staged_sidecars:
                    os.replace(staged, destination)
                    stage_paths.remove(staged)
                    published_sidecars.append(destination)
                os.replace(staged_db, target)
                stage_paths.remove(staged_db)
            except BaseException:
                for destination in published_sidecars:
                    destination.unlink(missing_ok=True)
                raise
            return
        finally:
            for staged in stage_paths:
                try:
                    staged.unlink()
                except OSError:
                    pass
            os.close(fd)
            _release_migration_lock(lock)
