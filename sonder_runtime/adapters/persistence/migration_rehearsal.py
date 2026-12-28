"""Non-destructive rehearsal of the epoch-2 bridge migration.

The rehearsal copies an operator-selected home into disposable directories and
invokes the existing bridge migration there.  It never changes the supplied
home.  The failed run is stopped at an explicit migration boundary, then two
independent recovery paths are proven against it: its pre-migration backup
can be restored, and the interrupted copy itself can simply be resumed in
place (an operator retrying a failed ``sonder migrate --adopt-epoch2`` does
the latter, not a restore). A third, uninterrupted copy is allowed to
complete and is checked by the application-owned epoch gate.
"""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from sonder_runtime.adapters.persistence.sqlite.bridge_migration import (
    EPOCH,
    EPOCH2_DATABASES,
    check_epoch,
    run_bridge_migration,
)
from sonder_runtime.adapters.persistence.epoch_adoption import (
    Epoch2CleanupReport,
    check_epoch2_cleanup,
)


BRIDGE_DATABASES = (
    "memory.db",
    "autopilot.db",
    "fleet.db",
    "operations.db",
    "updates.db",
)


class RehearsalError(RuntimeError):
    """The migration rehearsal could not establish its evidence."""


@dataclass(frozen=True)
class RehearsalReport:
    source_home: str
    failure_boundary: str
    backup_verified: bool
    restore_verified: bool
    crash_recovery_verified: bool
    resume_verified: bool
    epoch2_verified: bool
    cleanup: Epoch2CleanupReport


def _digest(path: Path) -> str:
    """Logical digest of a SQLite database: integrity check plus ordered dump.

    The bridge backup uses the SQLite backup API, so a backup member is not
    byte-identical to its source; equality of content is what is compared.
    """
    conn = owned_sqlite_connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RehearsalError(f"integrity check failed: {path.name}")
        h = hashlib.sha256()
        for statement in conn.iterdump():
            h.update(statement.encode("utf-8", "surrogatepass"))
            h.update(bytes([10]))
        return h.hexdigest()
    finally:
        conn.close()


_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_MAX_SNAPSHOT_ENTRIES = 4096
_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024


def _is_indirect_entry(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & _REPARSE_ATTR
    )


def _raise_walk_error(error: OSError) -> None:
    raise error


def _check_ancestors_no_indirect(target: Path) -> None:
    for item in (target, *target.parents):
        try:
            meta = os.lstat(str(item))
        except FileNotFoundError:
            continue
        if _is_indirect_entry(meta):
            raise RehearsalError("source home or scratch path contains an indirect entry")


def _validate_snapshot_tree(source: Path, *, scratch_root: Path | None) -> tuple[str, str]:
    _check_ancestors_no_indirect(source)
    scratch_base = (scratch_root if scratch_root is not None else Path(tempfile.gettempdir())).absolute()
    _check_ancestors_no_indirect(scratch_base)
    src_real = os.path.realpath(str(source))
    src_prefix = src_real if src_real.endswith(os.sep) else src_real + os.sep
    scratch_real = os.path.realpath(str(scratch_base))
    if scratch_real == src_real or scratch_real.startswith(src_prefix):
        raise RehearsalError("rehearsal scratch directory must be outside source home")
    entries = 0
    total_bytes = 0
    for base, dirs, files in os.walk(src_real, onerror=_raise_walk_error, followlinks=False):
        base_real = os.path.realpath(base)
        if base_real != src_real and not base_real.startswith(src_prefix):
            raise RehearsalError("source home entry escapes snapshot root")
        for name in (*dirs, *files):
            entries += 1
            item_path = os.path.join(base_real, name)
            metadata = os.lstat(item_path)
            if _is_indirect_entry(metadata):
                raise RehearsalError(f"source home contains an indirect entry: {name}")
            item_real = os.path.realpath(item_path)
            if not item_real.startswith(src_prefix):
                raise RehearsalError("source home entry escapes snapshot root")
            if name.lower().endswith(_SQLITE_SIDECARS):
                raise RehearsalError(f"source home contains an active SQLite sidecar: {name}")
            if stat.S_ISREG(metadata.st_mode):
                total_bytes += metadata.st_size
            elif not stat.S_ISDIR(metadata.st_mode):
                raise RehearsalError(f"source home contains unsupported entry: {name}")
            if entries > _MAX_SNAPSHOT_ENTRIES or total_bytes > _MAX_SNAPSHOT_BYTES:
                raise RehearsalError("source home exceeds rehearsal size or entry limit")
    return src_real, scratch_real


def _copy_regular_file(src_file: str, dst_file: str, src_prefix: str, dst_prefix: str) -> None:
    src_real = os.path.realpath(src_file)
    dst_real = os.path.realpath(dst_file)
    if not src_real.startswith(src_prefix):
        raise RehearsalError("source file escapes snapshot root")
    if not dst_real.startswith(dst_prefix):
        raise RehearsalError("destination file escapes rehearsal scratch root")
    meta = os.lstat(src_real)
    if _is_indirect_entry(meta) or not stat.S_ISREG(meta.st_mode):
        raise RehearsalError("source entry is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    in_fd = os.open(src_real, flags)
    try:
        if not stat.S_ISREG(os.fstat(in_fd).st_mode):
            raise RehearsalError("source entry is not a regular file")
        out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        out_fd = os.open(dst_real, out_flags, 0o600)
        try:
            with os.fdopen(in_fd, "rb") as src_h, os.fdopen(out_fd, "wb") as dst_h:
                in_fd = -1
                out_fd = -1
                shutil.copyfileobj(src_h, dst_h, length=1024 * 1024)
        finally:
            if out_fd >= 0:
                os.close(out_fd)
    finally:
        if in_fd >= 0:
            os.close(in_fd)


def _copy_tree_safe(src_dir: str, dst_dir: str, src_prefix: str, dst_prefix: str, counts: list[int]) -> None:
    src_real = os.path.realpath(src_dir)
    dst_real = os.path.realpath(dst_dir)
    src_root = src_prefix.rstrip(os.sep)
    dst_root = dst_prefix.rstrip(os.sep)
    if src_real != src_root and not src_real.startswith(src_prefix):
        raise RehearsalError("source directory escapes snapshot root")
    if dst_real != dst_root and not dst_real.startswith(dst_prefix):
        raise RehearsalError("destination directory escapes rehearsal scratch root")
    os.mkdir(dst_real)
    with os.scandir(src_real) as it:
        for entry in it:
            counts[0] += 1
            if counts[0] > _MAX_SNAPSHOT_ENTRIES:
                raise RehearsalError("source home exceeds rehearsal entry limit")
            if entry.name.lower().endswith(_SQLITE_SIDECARS):
                raise RehearsalError(f"source home contains an active SQLite sidecar: {entry.name}")
            child_meta = os.lstat(entry.path)
            if _is_indirect_entry(child_meta):
                raise RehearsalError(f"source home contains an indirect entry: {entry.name}")
            child_src_real = os.path.realpath(entry.path)
            child_dst_real = os.path.realpath(os.path.join(dst_real, entry.name))
            if not child_src_real.startswith(src_prefix):
                raise RehearsalError("source entry escapes snapshot root")
            if not child_dst_real.startswith(dst_prefix):
                raise RehearsalError("destination entry escapes rehearsal scratch root")
            if stat.S_ISDIR(child_meta.st_mode):
                _copy_tree_safe(child_src_real, child_dst_real, src_prefix, dst_prefix, counts)
            elif stat.S_ISREG(child_meta.st_mode):
                counts[1] += child_meta.st_size
                if counts[1] > _MAX_SNAPSHOT_BYTES:
                    raise RehearsalError("source home exceeds rehearsal byte limit")
                _copy_regular_file(child_src_real, child_dst_real, src_prefix, dst_prefix)
            else:
                raise RehearsalError(f"source home contains unsupported entry: {entry.name}")


def _copy_home(source: Path, destination: Path) -> None:
    src_real = os.path.realpath(str(source))
    dst_real = os.path.realpath(str(destination))
    src_prefix = src_real if src_real.endswith(os.sep) else src_real + os.sep
    dst_prefix = dst_real if dst_real.endswith(os.sep) else dst_real + os.sep
    _copy_tree_safe(src_real, dst_real, src_prefix, dst_prefix, [0, 0])


def _original_digests(home: Path) -> dict[str, str]:
    return {
        name: _digest(home / name)
        for name in BRIDGE_DATABASES
        if (home / name).is_file()
    }


def _epoch_row_count(db_path: Path) -> int:
    """Count ledger rows for ``EPOCH``; a resumed migration must add at most one."""
    if not db_path.is_file():
        return 0
    conn = owned_sqlite_connect(str(db_path))
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "schema_epoch" not in tables:
            return 0
        return conn.execute(
            "SELECT count(*) FROM schema_epoch WHERE epoch = ?", (EPOCH,)
        ).fetchone()[0]
    finally:
        conn.close()


def _backup_dirs(home: Path) -> tuple[Path, ...]:
    root = home / "backups"
    return tuple(sorted(root.glob("pre-epoch2-*"))) if root.is_dir() else ()


def _verify_and_restore(
    backup: Path,
    expected: Mapping[str, str],
    destination: Path,
) -> bool:
    """Verify bridge backup members (by logical content) and restore them into an empty directory."""
    destination.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    for name, digest in expected.items():
        member = backup / name
        if not member.is_file() or member.is_symlink():
            return False
        target = destination / name
        try:
            if _digest(member) != digest:
                return False
            shutil.copy2(member, target)
            if _digest(target) != digest:
                return False
        except sqlite3.DatabaseError:
            return False
        seen.add(name)
    # A bridge backup must not silently invent a database absent from the
    # source.  This also makes restore coverage explicit in the report.
    unexpected = {
        child.name for child in backup.iterdir()
        if child.is_file() and child.name.endswith(".db") and child.name not in seen
    }
    return not unexpected


def rehearse_bridge_migration(
    source_home: str | Path,
    *,
    failure_boundary: str = "after_data_adoption",
    version: str = "rehearsal-epoch2",
    scratch_root: str | Path | None = None,
) -> RehearsalReport:
    """Run crash/recovery and successful epoch-2 checks on disposable copies.

    ``source_home`` is read-only input.  The bridge's own backup format is
    checked member-by-member, and restoration is performed into a fresh
    directory.  No delete, rename, or migration is directed at the supplied
    home.
    """
    raw_source = Path(source_home).expanduser().absolute()
    raw_scratch = Path(scratch_root).expanduser().absolute() if scratch_root is not None else None
    try:
        src_real, scratch_real = _validate_snapshot_tree(raw_source, scratch_root=raw_scratch)
    except OSError as exc:
        raise RehearsalError("source home could not be inspected") from exc
    if not os.path.isdir(src_real):
        raise RehearsalError("source home must be a directory")
    source = Path(src_real)
    if not failure_boundary.strip():
        raise RehearsalError("failure_boundary must be non-empty")

    with tempfile.TemporaryDirectory(
        prefix="sonder-migration-rehearsal-",
        dir=scratch_real,
    ) as tmp:
        root = Path(tmp)
        failed = root / "failed"
        successful = root / "successful"
        _copy_home(source, failed)
        _copy_home(source, successful)
        # Digests come from a disposable copy so the supplied home is never
        # opened by SQLite here.
        expected = _original_digests(failed)

        class InjectedCrash(RuntimeError):
            pass

        def stop_at(boundary: str) -> None:
            if boundary == failure_boundary:
                raise InjectedCrash(boundary)

        try:
            run_bridge_migration(failed, version=version, step_hook=stop_at)
        except InjectedCrash:
            pass
        else:
            raise RehearsalError(
                f"fault injection boundary was not reached: {failure_boundary}"
            )

        backups = _backup_dirs(failed)
        if len(backups) != 1:
            raise RehearsalError("failed rehearsal did not produce exactly one backup")
        backup = backups[0]
        restored = root / "restored"
        backup_verified = _verify_and_restore(backup, expected, restored)
        if not backup_verified:
            raise RehearsalError("pre-migration backup or restore verification failed")

        # Recovery evidence is kept separate from the failed copy: a real
        # operator restore also targets a fresh state root and never overlays
        # a live, possibly partially migrated directory.
        recovery = root / "recovered"
        crash_recovery_verified = _verify_and_restore(backup, expected, recovery)
        if not crash_recovery_verified:
            raise RehearsalError("crash recovery restore proof failed")

        # An operator retrying a failed `sonder migrate --adopt-epoch2` does
        # not restore from backup -- they just run it again against the
        # interrupted home. Prove that path directly: some domains may
        # already be stamped at EPOCH from before the injected crash, and
        # resuming must not append a second ledger row to them.
        pre_resume_rows = {
            name: _epoch_row_count(failed / name) for name in EPOCH2_DATABASES
        }
        run_bridge_migration(failed, version=f"{version}-resumed")
        resume_verified = all(
            check_epoch(failed / name) == EPOCH for name in EPOCH2_DATABASES
        ) and all(
            _epoch_row_count(failed / name) == 1 for name in EPOCH2_DATABASES
        )
        if not resume_verified:
            raise RehearsalError(
                "resuming the interrupted migration in place did not reach a "
                "clean epoch-2 state (pre-resume ledger rows: "
                f"{pre_resume_rows})"
            )

        run_bridge_migration(successful, version=version)
        cleanup = check_epoch2_cleanup(successful)
        if not cleanup.allowed:
            raise RehearsalError("epoch-2 cleanup checks failed: " + "; ".join(cleanup.reasons))
        epoch2_verified = all(
            check_epoch(successful / name) == 2
            for name in ("memory.db", "automation.db", "operations.db", "selfmod.db", "training.db")
        )
        if not epoch2_verified:
            raise RehearsalError("successful rehearsal did not stamp epoch 2 everywhere")

        return RehearsalReport(
            str(source), failure_boundary, backup_verified, True,
            crash_recovery_verified, resume_verified, epoch2_verified, cleanup,
        )


__all__ = ["BRIDGE_DATABASES", "RehearsalError", "RehearsalReport", "rehearse_bridge_migration"]
