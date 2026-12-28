"""Consistent, verified, atomically-published backup adapter (SPEC-2 section 13).

Layout of one backup:

    <target>/<UTC timestamp>-<version>-<backup_id>/
      manifest.json
      state/
        memory.db
        autopilot.db
        fleet.db
        operations.db
        automation.db / selfmod.db / training.db   (epoch-2 domain stores)
        served_action_receipts.db                  (auxiliary state stores)
        epoch2_adoption_receipt.json
        runtime_policy.json
      checksums.sha256

Live SQLite databases are copied with the online backup API so a backup
taken during runtime activity is still consistent.  The staging directory
is verified file-by-file before one atomic rename publishes it; retention
runs only after the new backup is verified, and never removes the last
verified backup.
"""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import sonder_runtime.adapters.runtime_policy as runtime_policy
import sonder_runtime.adapters.persistence.migrations as sonder_migrations
from sonder_runtime.platform import version as sonder_version
from sonder_runtime.adapters.persistence.operations_store import OperationsStore
from ..platform import paths as platform_paths
from ..platform import private_files
from .persistence.sqlite.bridge_migration import (
    EPOCH,
    EPOCH2_DATABASES,
    check_epoch,
    require_epoch_2,
)
from ..domain.common.errors import MigrationRequired

MANIFEST_FORMAT_VERSION = 1
MAX_MANIFEST_BYTES = 1 << 20
MAX_MANIFEST_FILES = 64
MAX_MANIFEST_PATH_CHARS = 256
EPOCH2_RECEIPT_NAME = "epoch2_adoption_receipt.json"
# (filename, env override) for state databases with an inline schema that are
# neither migrations-registry stores nor epoch-2 domain databases.  Losing the
# served-action receipts on restore would admit a retried Idempotency-Key that
# already completed, or was left ``started`` by a crash, as a fresh action.
AUXILIARY_STATE_DATABASES = (
    ("served_action_receipts.db", "SONDER_SERVED_ACTION_RECEIPTS_DB"),
)


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupResult:
    backup_id: str
    path: Path
    total_bytes: int
    file_count: int


def _utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


# create_backup publishes ``<_utc_stamp()>-<version>-<backup_id>``.
_PUBLISHED_NAME_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z-.+-(?P<backup_id>[^-]+)")


def _is_published_backup(name: str, manifest: dict) -> bool:
    """True only for a directory create_backup could have published.

    Retention deletes what listing returns, so a foreign folder that merely
    holds a ``manifest.json`` (``webapp/manifest.json``) must not qualify:
    the name must follow the published layout, the manifest must carry the
    supported ``format_version``, and its ``backup_id`` must match the name.
    """
    match = _PUBLISHED_NAME_RE.fullmatch(name)
    backup_id = manifest.get("backup_id")
    return (
        match is not None
        and manifest.get("format_version") == MANIFEST_FORMAT_VERSION
        and isinstance(backup_id, str)
        and match.group("backup_id") == backup_id
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_path(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _is_link_or_junction(path: Path) -> bool:
    """Reject indirections that can move a backup member or restore target."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _contained_member(root: Path, relative: Path) -> Path | None:
    """Return a resolved member only when it remains below ``root``."""
    try:
        resolved_root = root.resolve(strict=True)
        resolved_member = (root / relative).resolve(strict=True)
        if os.path.commonpath((str(resolved_root), str(resolved_member))) != str(
            resolved_root
        ):
            return None
        return resolved_member
    except (OSError, RuntimeError, ValueError):
        return None


def _harden_private_dir(path: Path) -> None:
    """Apply owner-only POSIX mode and Windows protected DACL + no-read-up label."""
    private_files.ensure_private_dir(path)
    if os.name == "nt":
        private_files.protect_private_dir_windows(path)


def _harden_private_file(path: Path) -> None:
    """Apply owner-only POSIX mode and Windows protected DACL + no-read-up label."""
    private_files.restrict_to_owner(path)
    if os.name == "nt":
        private_files.protect_private_file_windows(path)


def _write_private_text(path: Path, text: str) -> None:
    """Create a fresh UTF-8 file with owner-only permissions from creation."""
    data = text.encode("utf-8")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(path, flags, private_files.PRIVATE_FILE_MODE)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    _harden_private_file(path)


def _copy_private_file(source: Path, destination: Path) -> None:
    """Copy file bytes into a fresh owner-only destination without copying loose modes."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    with source.open("rb") as src_fh:
        fd = os.open(destination, flags, private_files.PRIVATE_FILE_MODE)
        try:
            dst_fh = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with dst_fh:
            shutil.copyfileobj(src_fh, dst_fh)
    _harden_private_file(destination)


def _online_backup_sqlite(source: str, destination: Path) -> None:
    _harden_private_dir(destination.parent)
    try:
        source_path = Path(source).expanduser().resolve(strict=True)
    except OSError as exc:
        raise BackupError(
            f"authoritative database became unavailable: {type(exc).__name__}"
        ) from exc
    # Opening read-only prevents a source-disappearance race from silently
    # creating and then backing up a new empty database.
    src = owned_sqlite_connect(source_path.as_uri() + "?mode=ro", uri=True)
    try:
        src.execute("PRAGMA query_only=ON")
        src.execute("PRAGMA busy_timeout=5000")
        dst = owned_sqlite_connect(str(destination))
        try:
            src.backup(dst)
            dst.commit()
            # A copied WAL-mode header can make a later read-only open create
            # -wal/-shm sidecars in the backup directory.  The online backup is
            # already a standalone image, so publish it in rollback-journal
            # mode with no unmanifested companions.
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    _harden_private_file(destination)


def _schema_versions(state_dir: Path) -> dict:
    """Describe the copied images without touching live or missing stores."""
    versions: dict[str, dict] = {}
    known = sonder_migrations.store_db_paths()
    for db_file in sorted(state_dir.glob("*.db")):
        store = db_file.stem
        if store not in known:
            continue
        status = sonder_migrations.status_read_only(
            store, str(db_file), immutable=True
        )
        versions[store] = {
            "applied": list(status.applied),
            "pending": list(status.pending),
        }
    return versions


def create_backup(
    target: str | os.PathLike,
    *,
    operations: OperationsStore | None = None,
) -> BackupResult:
    """Run the full SPEC-2 backup algorithm against the live state."""
    target_input = Path(target).expanduser()
    private_files.ensure_private_dir(target_input)
    # Anchor all later staging, verification, publication, and cleanup to the
    # canonical directory.  A stable symlink/junction spelling is fine, but a
    # later swap of that alias cannot redirect the already-derived paths.
    target_dir = target_input.resolve(strict=True)
    _harden_private_dir(target_dir)

    build = sonder_version.build_info()
    ops = operations or OperationsStore()
    owner = f"backup-{os.getpid()}"
    ops.acquire_maintenance_lock(
        "backup", owner_id=owner, reason="backup in progress", ttl_seconds=3600
    )
    backup_id = ops.start_backup_run(build.version)
    staging = target_dir / f".staging-{backup_id}"
    try:
        staging.mkdir(mode=private_files.PRIVATE_DIR_MODE, exist_ok=False)
        _harden_private_dir(staging)
        state_dir = staging / "state"
        state_dir.mkdir(mode=private_files.PRIVATE_DIR_MODE, exist_ok=False)
        _harden_private_dir(state_dir)

        copied: list[Path] = []
        for store, db_path in sonder_migrations.store_db_paths().items():
            if not Path(db_path).exists():
                continue
            destination = state_dir / f"{store}.db"
            _online_backup_sqlite(db_path, destination)
            copied.append(destination)

        # ``serve`` refuses a home unless every epoch-2 domain database is
        # present and stamped (require_epoch_2), so a standard backup must
        # carry all of them plus the adoption receipt; otherwise a restored
        # home cannot start.  They live in the state home, not the
        # migrations registry.
        home = platform_paths.default_home()
        captured = {path.name for path in copied}
        for filename in EPOCH2_DATABASES:
            if filename in captured:
                continue
            source = home / filename
            if not source.exists():
                continue
            destination = state_dir / filename
            _online_backup_sqlite(str(source), destination)
            copied.append(destination)
        # Stores outside both registries whose loss changes behaviour after a
        # restore.  ``state_path`` honours each store's env override.
        captured = {path.name for path in copied}
        for filename, env_var in AUXILIARY_STATE_DATABASES:
            if filename in captured:
                continue
            source = Path(platform_paths.state_path(filename, env_var))
            if not source.exists():
                continue
            destination = state_dir / filename
            _online_backup_sqlite(str(source), destination)
            copied.append(destination)
        receipt = home / EPOCH2_RECEIPT_NAME
        if receipt.exists():
            if _is_link_or_junction(receipt) or not receipt.is_file():
                raise BackupError(
                    f"{EPOCH2_RECEIPT_NAME} is not a regular file"
                )
            destination = state_dir / EPOCH2_RECEIPT_NAME
            _copy_private_file(receipt, destination)
            copied.append(destination)

        policy_file = runtime_policy.policy_path()
        if policy_file.exists():
            destination = state_dir / "runtime_policy.json"
            _copy_private_file(policy_file, destination)
            copied.append(destination)

        if not copied:
            raise BackupError("no authoritative state found to back up")

        for path in copied:
            _fsync_path(path)
        _fsync_path(state_dir)

        files = []
        total_bytes = 0
        for path in sorted(copied):
            size = path.stat().st_size
            total_bytes += size
            files.append(
                {
                    "path": path.relative_to(staging).as_posix(),
                    "size": size,
                    "sha256": _sha256_file(path),
                    "classification": "private",
                }
            )
        now = time.time()
        manifest = {
            "format_version": MANIFEST_FORMAT_VERSION,
            "backup_id": backup_id,
            # Microsecond precision so backups taken within the same second
            # still order deterministically in list/prune.
            "created_at_utc": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.gmtime(now)
            )
            + f".{int((now % 1) * 1_000_000):06d}Z",
            "application_version": build.version,
            "commit_sha": build.commit_sha,
            # The offline recovery rehearsal binds a state image to the
            # exact source revision that created it.  Keep a version fallback
            # for source checkouts without Git metadata; older manifests are
            # still accepted by the verifier and the rehearsal adapter.
            "source_revision": (
                build.commit_sha
                if build.commit_sha and build.commit_sha != "unknown"
                else f"version:{build.version}"
            ),
            "schema_versions": _schema_versions(state_dir),
            "files": files,
        }
        manifest_path = staging / "manifest.json"
        _write_private_text(
            manifest_path,
            json.dumps(manifest, indent=2, ensure_ascii=False),
        )
        checksums = staging / "checksums.sha256"
        _write_private_text(
            checksums,
            "".join(f"{f['sha256']}  {f['path']}\n" for f in files)
            + f"{_sha256_file(manifest_path)}  manifest.json\n",
        )
        _fsync_path(manifest_path)
        _fsync_path(checksums)
        _fsync_path(staging)

        problems = _verify_directory(staging)
        if problems:
            raise BackupError("staged backup failed verification: " + "; ".join(problems))

        final_name = f"{_utc_stamp()}-{build.version}-{backup_id}"
        final_path = target_dir / final_name
        os.rename(staging, final_path)
        _fsync_path(target_dir)

        ops.finish_backup_run(
            backup_id,
            status="verified",
            manifest_path=str(final_path / "manifest.json"),
            total_bytes=total_bytes,
        )
        ops.record_event(
            component="backup",
            event_code="BACKUP_COMPLETED",
            summary=f"backup {backup_id} verified",
            detail={
                "backup_id": backup_id,
                "files": len(files),
                "total_bytes": total_bytes,
            },
            operation_id=backup_id,
        )
        return BackupResult(
            backup_id=backup_id,
            path=final_path,
            total_bytes=total_bytes,
            file_count=len(files),
        )
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            ops.finish_backup_run(
                backup_id, status="failed", error_code=type(exc).__name__
            )
            ops.record_event(
                component="backup",
                event_code="BACKUP_FAILED",
                severity="ERROR",
                summary=f"backup {backup_id} failed",
                detail={"backup_id": backup_id, "error": type(exc).__name__},
                operation_id=backup_id,
            )
        except Exception:
            pass
        raise
    finally:
        ops.release_maintenance_lock("backup", owner_id=owner)


def _verify_directory(backup_dir: Path) -> list[str]:
    problems: list[str] = []
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        return ["missing manifest.json"]
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return ["manifest.json is not a regular file"]
    try:
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            return ["manifest.json exceeds the size limit"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return [f"manifest.json unreadable: {type(exc).__name__}"]
    if not isinstance(manifest, dict):
        return ["manifest.json root must be an object"]
    if manifest.get("format_version") != MANIFEST_FORMAT_VERSION:
        problems.append(
            f"unsupported manifest format_version {manifest.get('format_version')!r}"
        )
        return problems
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        problems.append("manifest lists no files")
        return problems
    if len(files) > MAX_MANIFEST_FILES:
        return ["manifest lists too many files"]
    expected_checksums: list[str] = []
    restored_names: set[str] = set()
    state_dir = backup_dir / "state"
    if _is_link_or_junction(state_dir) or not state_dir.is_dir():
        return ["state directory is missing or indirect"]
    for entry in files:
        if not isinstance(entry, dict):
            problems.append("manifest file entry must be an object")
            continue
        rel = entry.get("path")
        if not isinstance(rel, str) or not rel or len(rel) > MAX_MANIFEST_PATH_CHARS:
            problems.append("manifest contains an invalid file path")
            continue
        rel_path = Path(rel)
        member = backup_dir / rel_path
        if (
            ".." in rel_path.parts
            or rel_path.is_absolute()
            or len(rel_path.parts) != 2
            or rel_path.parts[0] != "state"
        ):
            problems.append(f"manifest path escapes backup: {rel!r}")
            continue
        if _is_link_or_junction(member):
            problems.append(f"backup member is not a regular file: {rel}")
            continue
        contained_member = _contained_member(backup_dir, rel_path)
        if contained_member is None:
            problems.append(f"backup member escapes backup: {rel}")
            continue
        if rel_path.name in restored_names:
            problems.append(f"duplicate restore filename {rel_path.name!r}")
            continue
        restored_names.add(rel_path.name)
        if not member.exists():
            problems.append(f"missing file {rel}")
            continue
        if not member.is_file():
            problems.append(f"backup member is not a regular file: {rel}")
            continue
        expected_size = entry.get("size")
        expected_hash = entry.get("sha256")
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size < 0
            or not isinstance(expected_hash, str)
            or len(expected_hash) != 64
            or any(ch not in "0123456789abcdef" for ch in expected_hash)
        ):
            problems.append(f"invalid metadata for {rel}")
            continue
        size = member.stat().st_size
        if size != expected_size:
            problems.append(f"size mismatch for {rel}")
            continue
        if _sha256_file(member) != expected_hash:
            problems.append(f"checksum mismatch for {rel}")
            continue
        expected_checksums.append(f"{expected_hash}  {rel}\n")
        if rel_path.suffix == ".db":
            problems.extend(_sqlite_backup_problems(member, rel_path.name))
            store = rel_path.stem
            if store in sonder_migrations.store_db_paths():
                try:
                    status = sonder_migrations.status_read_only(
                        store, str(member), immutable=True
                    )
                except (OSError, sqlite3.DatabaseError) as exc:
                    problems.append(
                        f"{rel_path.name}: migration ledger unreadable "
                        f"({type(exc).__name__})"
                    )
                else:
                    if status.unknown:
                        problems.append(
                            f"{rel_path.name}: schema newer than this build"
                        )
                    if status.checksum_mismatches:
                        problems.append(
                            f"{rel_path.name}: migration history modified"
                        )
                    schema_versions = manifest.get("schema_versions")
                    recorded_schema = (
                        schema_versions.get(store)
                        if isinstance(schema_versions, dict)
                        else None
                    )
                    actual_schema = {
                        "applied": list(status.applied),
                        "pending": list(status.pending),
                    }
                    if recorded_schema != actual_schema:
                        problems.append(
                            f"{rel_path.name}: manifest schema version mismatch"
                        )
        elif rel_path.name == EPOCH2_RECEIPT_NAME:
            try:
                receipt = json.loads(member.read_text(encoding="utf-8"))
                if not isinstance(receipt, dict):
                    problems.append(
                        f"{EPOCH2_RECEIPT_NAME} root must be an object"
                    )
            except (OSError, UnicodeError, ValueError) as exc:
                problems.append(
                    f"{EPOCH2_RECEIPT_NAME} unreadable: " + type(exc).__name__
                )
        elif rel_path.name == "runtime_policy.json":
            try:
                policy = json.loads(member.read_text(encoding="utf-8"))
                if not isinstance(policy, dict):
                    problems.append("runtime_policy.json root must be an object")
            except (OSError, UnicodeError, ValueError) as exc:
                problems.append(
                    "runtime_policy.json unreadable: " + type(exc).__name__
                )
    try:
        unlisted = sorted(
            child.name
            for child in state_dir.iterdir()
            if child.name not in restored_names
        )
    except OSError as exc:
        problems.append(f"state directory unreadable: {type(exc).__name__}")
    else:
        if unlisted:
            problems.append(
                f"state directory contains {len(unlisted)} unlisted entr"
                + ("y" if len(unlisted) == 1 else "ies")
            )
    checksums_path = backup_dir / "checksums.sha256"
    if checksums_path.is_symlink() or not checksums_path.is_file():
        problems.append("checksums.sha256 is missing or not a regular file")
    else:
        try:
            if checksums_path.stat().st_size > MAX_MANIFEST_BYTES:
                problems.append("checksums.sha256 exceeds the size limit")
            else:
                expected_checksums.append(
                    f"{_sha256_file(manifest_path)}  manifest.json\n"
                )
                if checksums_path.read_text(encoding="utf-8") != "".join(
                    expected_checksums
                ):
                    problems.append("checksums.sha256 does not match manifest")
        except (OSError, UnicodeError):
            problems.append("checksums.sha256 is unreadable")
    return problems


def _sqlite_backup_problems(path: Path, label: str) -> list[str]:
    """Return content-free SQLite corruption findings for one copied image."""
    problems: list[str] = []
    try:
        uri = path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
        conn = owned_sqlite_connect(uri, uri=True)
        try:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute("PRAGMA quick_check").fetchall()
            if rows != [("ok",)]:
                problems.append(
                    f"{label}: quick_check reported {len(rows) or 1} problem(s)"
                )
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                problems.append(f"{label}: foreign key violations")
        finally:
            conn.close()
    except (OSError, sqlite3.DatabaseError) as exc:
        problems.append(f"{label}: SQLite unreadable ({type(exc).__name__})")
    return problems


def verify_backup(backup_dir: str | os.PathLike) -> list[str]:
    """Return a list of problems; an empty list means the backup verifies."""
    return _verify_directory(Path(backup_dir).expanduser())


def recent_backup_runs(
    limit: int = 10,
    *,
    operations: OperationsStore | None = None,
    redact_paths: bool = False,
) -> list[dict[str, object]]:
    """Return recent backup runs recorded in ``OperationsStore`` via ``list_backup_runs``.

    When ``operations`` is omitted and ``operations.db`` does not yet exist on
    disk, returns ``[]`` without creating a fresh database file as a read side
    effect. When ``redact_paths=True``, raw ``manifest_path`` filesystem paths
    are replaced with a content-free ``has_manifest`` boolean.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise BackupError("backup run limit must be a positive integer")
    bounded = min(limit, 500)
    ops = operations
    if ops is None:
        db_path = Path(sonder_migrations.store_db_paths()["operations"])
        if _is_link_or_junction(db_path) or not db_path.is_file():
            return []
        ops = OperationsStore(str(db_path))
    runs = ops.list_backup_runs(limit=bounded)
    if not redact_paths:
        return [dict(row) for row in runs]
    redacted: list[dict[str, object]] = []
    for row in runs:
        redacted.append(
            {
                "backup_id": row.get("backup_id"),
                "started_at_utc": row.get("started_at_utc"),
                "completed_at_utc": row.get("completed_at_utc"),
                "status": row.get("status"),
                "application_version": row.get("application_version"),
                "has_manifest": bool(row.get("manifest_path")),
                "total_bytes": row.get("total_bytes"),
                "error_code": row.get("error_code"),
            }
        )
    return redacted


def _parse_created_at(value: object) -> datetime.datetime | None:
    """Return the manifest's creation instant in UTC, or ``None``.

    Manifests written by :func:`create_backup` carry an ISO-8601 UTC stamp
    with microseconds; older or hand-written manifests may omit the fraction.
    Comparing the parsed instant (not the raw string) keeps mixed precision
    in true chronological order, and a missing or unparseable stamp is
    reported as ``None`` so callers can rank it as the oldest entry instead
    of letting a string such as ``"unknown"`` sort above every real date.
    A stamp whose offset puts it outside the representable UTC range is
    treated the same way, so one malformed manifest cannot make listing or
    pruning of the whole target raise.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=datetime.timezone.utc)
        # An offset stamp at the edge of the datetime range (for example
        # ``0001-01-01T00:00:00+01:00``) parses but cannot be expressed in
        # UTC; it is as unusable as an unparseable stamp.
        return parsed.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


PRE_EPOCH2_PREFIX = "pre-epoch2-"
_PRE_EPOCH2_NAME = re.compile(
    r"^pre-epoch2-(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})(\.\d{1,6})?"
)


def _pre_epoch2_entry(child: Path) -> dict | None:
    """Describe a raw ``migrate --adopt-epoch2`` safety copy, if ``child`` is one.

    The epoch-2 bridge copies the pre-adoption databases into
    ``<home>/backups/pre-epoch2-<UTC ISO time>`` before touching them. Those
    directories carry no manifest, so they never verify as restorable standard
    backups, but they live in the default backup target and must participate
    in retention instead of accumulating forever. A directory whose name does
    not carry a parseable timestamp is ignored (never listed, never pruned).
    """
    match = _PRE_EPOCH2_NAME.match(child.name)
    if match is None:
        return None
    day, hour, minute, second, fraction = match.groups()
    micros = (fraction or ".0")[1:].ljust(6, "0")
    try:
        files = sum(
            1 for member in child.iterdir()
            if member.suffix == ".db" and member.is_file()
            and not _is_link_or_junction(member)
        )
    except OSError:
        return None
    created_at = f"{day}T{hour}:{minute}:{second}.{micros}Z"
    return {
        "path": str(child),
        "backup_id": child.name,
        "created_at_utc": created_at,
        "created_at_valid": _parse_created_at(created_at) is not None,
        "application_version": "unknown",
        "files": files,
        "kind": "pre-epoch2",
    }


def _protected_pre_epoch2(backups: list[dict], newest_verified: str | None) -> set[str]:
    """Pre-epoch2 copies that retention must keep.

    A raw pre-epoch2 copy is the only recovery point for the state that existed
    before adoption until a verified standard backup supersedes it. Every such
    copy at least as new as the newest verified standard backup (or all of
    them, when no standard backup verifies) is therefore protected.

    Instants are compared parsed, not as raw strings, so mixed precision or
    offset stamps order chronologically. A newest verified backup without a
    parseable ``created_at_utc`` cannot prove it supersedes anything, so it
    protects every pre-epoch2 copy, as does a copy whose own stamp does not
    parse.
    """
    cutoff = next(
        (
            _parse_created_at(e["created_at_utc"])
            for e in backups if e["path"] == newest_verified
        ),
        None,
    )
    protected: set[str] = set()
    for e in backups:
        if e.get("kind") != "pre-epoch2":
            continue
        created = _parse_created_at(e["created_at_utc"])
        if cutoff is None or created is None or created >= cutoff:
            protected.add(e["path"])
    return protected


def list_backups(target: str | os.PathLike) -> list[dict]:
    """Return published backups newest first.

    Each entry reports ``created_at_valid``; entries whose manifest lacks a
    parseable ``created_at_utc`` are listed after every dated backup, so
    ``backups[0]`` is the newest dated backup whenever one exists.
    """
    target_dir = Path(target).expanduser()
    if not target_dir.is_dir():
        return []
    ranked: list[tuple[tuple, dict]] = []
    for child in sorted(target_dir.iterdir()):
        if (
            child.name.startswith(".staging-")
            or _is_link_or_junction(child)
            or not child.is_dir()
        ):
            continue
        if child.name.startswith(PRE_EPOCH2_PREFIX):
            legacy = _pre_epoch2_entry(child)
            if legacy is not None:
                ranked.append((_rank_key(legacy), legacy))
            continue
        manifest_path = child / "manifest.json"
        if (
            _is_link_or_junction(manifest_path)
            or not manifest_path.is_file()
        ):
            continue
        try:
            if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
                continue
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        if not _is_published_backup(child.name, manifest):
            continue
        files = manifest.get("files")
        backup_id = manifest.get("backup_id")
        created_at = manifest.get("created_at_utc")
        application_version = manifest.get("application_version")
        created_instant = _parse_created_at(created_at)
        entry = {
            "path": str(child),
            "backup_id": backup_id if isinstance(backup_id, str) else "unknown",
            "created_at_utc": (
                created_at if isinstance(created_at, str) else "unknown"
            ),
            "created_at_valid": created_instant is not None,
            "application_version": (
                application_version
                if isinstance(application_version, str)
                else "unknown"
            ),
            "files": len(files) if isinstance(files, list) else 0,
        }
        ranked.append((_rank_key(entry), entry))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [entry for _key, entry in ranked]


def _rank_key(entry: dict) -> tuple:
    """Sort key (used with ``reverse=True``): dated entries of every kind by
    parsed instant, then undated entries after all of them."""
    created = _parse_created_at(entry["created_at_utc"])
    if created is None:
        return (0, 0.0, entry["path"])
    return (1, created.timestamp(), entry["path"])


def _newest_verified(backups: list[dict]) -> str | None:
    """Return the path of the first entry of ``backups`` that verifies."""
    for entry in backups:
        if not verify_backup(entry["path"]):
            return entry["path"]
    return None


def prune_backups(target: str | os.PathLike, *, keep: int) -> list[str]:
    """Remove oldest backups beyond ``keep``; never removes the newest
    verified backup.  Backups without a parseable ``created_at_utc`` rank
    as the oldest, so they never take a keep slot from a dated backup.
    Tiered daily/weekly/monthly retention arrives with
    the WP7 scheduler; this primitive is deliberately conservative."""
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise BackupError("retention must keep at least one backup")
    backups = list_backups(target)
    verified_newest = _newest_verified(backups)
    protected = _protected_pre_epoch2(backups, verified_newest)
    # Standard backups keep exactly the retention they had before pre-epoch2
    # copies were listed: their rank is computed among standard backups only,
    # so a raw (unrestorable) pre-epoch2 copy never displaces a verified
    # standard backup from a ``keep`` slot. A pre-epoch2 copy is ranked in the
    # merged listing and is removed only when it falls outside ``keep`` and is
    # no longer protected.
    retained = {
        e["path"] for e in [b for b in backups if not _is_pre_epoch2(b)][:keep]
    }
    retained.update(
        e["path"] for e in backups[:keep] if _is_pre_epoch2(e)
    )
    removed = []
    for entry in backups:
        if (
            entry["path"] in retained
            or entry["path"] == verified_newest
            or entry["path"] in protected
        ):
            continue
        candidate = Path(entry["path"])
        if _is_link_or_junction(candidate) or not candidate.is_dir():
            continue
        shutil.rmtree(candidate)
        removed.append(entry["path"])
    return removed


def _is_pre_epoch2(entry: dict) -> bool:
    return entry.get("kind") == "pre-epoch2"


def _tier_winners(
    backups: list[dict], daily: int, weekly: int, monthly: int
) -> set[str]:
    """Newest entry of each of the last ``daily`` days, ``weekly`` ISO weeks
    and ``monthly`` months (``backups`` is newest first). An entry without a
    parseable ``created_at_utc`` belongs to no window."""
    day_buckets: dict[str, str] = {}
    week_buckets: dict[str, str] = {}
    month_buckets: dict[str, str] = {}
    for entry in backups:  # newest first; undated entries come last
        created = _parse_created_at(entry["created_at_utc"])
        if created is None:
            continue
        day = created.date().isoformat()
        month = day[:7]
        iso = created.date().isocalendar()
        week = f"{iso.year}-W{iso.week:02d}"
        day_buckets.setdefault(day, entry["path"])
        week_buckets.setdefault(week, entry["path"])
        month_buckets.setdefault(month, entry["path"])
    winners = set(list(day_buckets.values())[:daily])
    winners.update(list(week_buckets.values())[:weekly])
    winners.update(list(month_buckets.values())[:monthly])
    return winners


def prune_backups_tiered(
    target: str | os.PathLike,
    *,
    daily: int = 7,
    weekly: int = 4,
    monthly: int = 6,
) -> list[str]:
    """Grandfather-father-son retention (SPEC-2 section 3 backup config).

    Keeps the newest backup of each of the last ``daily`` days, the newest
    of each of the last ``weekly`` ISO weeks, and the newest of each of the
    last ``monthly`` months.  The newest verified backup is always kept.
    A backup whose manifest has no parseable ``created_at_utc`` belongs to
    no retention window and is removed unless it is that newest verified
    backup.
    """
    tiers = (daily, weekly, monthly)
    if any(
        isinstance(value, bool) or not isinstance(value, int)
        for value in tiers
    ):
        raise BackupError("retention tiers must be integers")
    if min(tiers) < 1:
        raise BackupError("every retention tier must keep at least one backup")
    backups = list_backups(target)
    if not backups:
        return []

    keep: set[str] = set()
    newest_verified = _newest_verified(backups)
    if newest_verified:
        keep.add(newest_verified)
    keep.update(_protected_pre_epoch2(backups, newest_verified))

    # Buckets for standard backups are computed among standard backups only
    # (unchanged retention); a raw pre-epoch2 copy is kept when it would win a
    # bucket in the merged listing, but it never displaces a standard backup.
    standard = [b for b in backups if not _is_pre_epoch2(b)]
    keep.update(_tier_winners(standard, daily, weekly, monthly))
    keep.update(
        path for path in _tier_winners(backups, daily, weekly, monthly)
        if path not in {b["path"] for b in standard}
    )

    removed = []
    for entry in backups:
        if entry["path"] in keep:
            continue
        candidate = Path(entry["path"])
        if _is_link_or_junction(candidate) or not candidate.is_dir():
            continue
        shutil.rmtree(candidate)
        removed.append(entry["path"])
    return removed


def restore_smoke(backup_dir: str | os.PathLike) -> list[str]:
    """Restore into a disposable directory and prove the state is usable.

    Checks performed on the restored copy: manifest verification, SQLite
    ``PRAGMA integrity_check`` and ``PRAGMA foreign_key_check`` on every
    database, and migration-ledger health (no unknown or tampered
    migrations).  Returns a list of problems; empty means the smoke passed.
    """
    import tempfile

    problems = verify_backup(backup_dir)
    if problems:
        return [f"verification: {p}" for p in problems]
    with tempfile.TemporaryDirectory(prefix="sonder-restore-smoke-") as tmp:
        dest = Path(tmp) / "state"
        try:
            restore_to_empty(backup_dir, dest)
        except BackupError as exc:
            return [f"restore: {exc}"]
        for db_file in sorted(dest.glob("*.db")):
            conn = owned_sqlite_connect(str(db_file))
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if row is None or row[0] != "ok":
                    problems.append(
                        f"{db_file.name}: integrity_check {row[0] if row else 'empty'}"
                    )
                if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    problems.append(f"{db_file.name}: foreign key violations")
            finally:
                conn.close()
            store = db_file.stem
            if store in sonder_migrations.store_db_paths():
                status = sonder_migrations.status(store, str(db_file))
                if status.unknown:
                    problems.append(
                        f"{db_file.name}: schema newer than this build "
                        f"({list(status.unknown)})"
                    )
                if status.checksum_mismatches:
                    problems.append(
                        f"{db_file.name}: migration history modified"
                    )
        problems.extend(_epoch2_serve_problems(dest))
    return problems


def _epoch2_serve_problems(restored: Path) -> list[str]:
    """Fail the smoke when ``serve`` would refuse the restored home.

    A home whose memory.db was adopted at the SPEC-5 epoch must restore every
    epoch-2 domain database, or ``serve`` exits with MigrationRequired.  A
    wholly pre-epoch2 image is restorable data that still needs
    ``migrate --adopt-epoch2`` (documented in the runbook), not a broken
    backup, so it is not reported here.
    """
    try:
        if check_epoch(restored / "memory.db") != EPOCH:
            return []
        require_epoch_2(restored)
    except MigrationRequired as exc:
        return [f"epoch: serve would refuse the restored home ({exc})"]
    except (OSError, sqlite3.DatabaseError) as exc:
        return [f"epoch: adoption state unreadable ({type(exc).__name__})"]
    return []


def restore_to_empty(
    backup_dir: str | os.PathLike, destination: str | os.PathLike
) -> list[str]:
    """Restore a verified backup's state files into an *empty* directory.

    Pointer switching / service stop-start is an operator runbook step;
    this function refuses a non-empty destination so it can never clobber
    a live SONDER_HOME.
    """
    try:
        source = Path(backup_dir).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BackupError(
            "backup failed verification: backup directory is unavailable"
        ) from exc
    manifest_path = source / "manifest.json"
    try:
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise BackupError(
                "backup failed verification: manifest.json exceeds the size limit"
            )
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except BackupError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise BackupError(
            "backup failed verification: manifest unreadable: "
            + type(exc).__name__
        ) from exc
    problems = verify_backup(source)
    if problems:
        raise BackupError(
            "backup failed verification: " + "; ".join(problems)
        )
    try:
        if manifest_path.read_bytes() != manifest_bytes:
            raise BackupError("backup changed during verification")
    except OSError as exc:
        raise BackupError("backup changed during verification") from exc
    dest_input = Path(destination).expanduser()
    if _is_link_or_junction(dest_input):
        raise BackupError("restore destination must not be a symlink or junction")
    # Keep staging beside the destination even when the caller supplied a
    # relative spelling such as ``.``.  Using Path(".").parent would place the
    # staging directory inside the destination and make the later publication
    # fail because the destination was no longer empty.
    dest = dest_input.resolve(strict=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    existed = dest.exists()
    if existed and (not dest.is_dir() or any(dest.iterdir())):
        raise BackupError("restore destination is not empty")
    import tempfile

    staging = Path(
        tempfile.mkdtemp(prefix=f".{dest.name}.restore-", dir=dest.parent)
    )
    removed_existing = False
    cwd_was_destination = False
    try:
        restored = []
        for entry in manifest["files"]:
            rel = Path(entry["path"])
            source_member = _contained_member(source, rel)
            if source_member is None or _is_link_or_junction(source / rel):
                raise BackupError(f"backup member changed: {rel.name}")
            target_path = staging / rel.name
            shutil.copy2(source_member, target_path)
            if _sha256_file(target_path) != entry["sha256"]:
                raise BackupError(f"restored file corrupt: {rel.name}")
            _fsync_path(target_path)
            restored.append(str(dest / rel.name))
        _fsync_path(staging)
        try:
            cwd_was_destination = Path.cwd().resolve() == dest
        except OSError:
            pass
        if cwd_was_destination:
            # Windows refuses to remove the process CWD.  The restore command
            # is synchronous, so briefly anchor it in the already-resolved
            # parent while atomically replacing the empty destination, then
            # return it to the newly published directory.
            os.chdir(dest.parent)
        try:
            if existed:
                dest.rmdir()
                removed_existing = True
            os.rename(staging, dest)
            _fsync_path(dest.parent)
        finally:
            if cwd_was_destination and dest.is_dir():
                os.chdir(dest)
        return restored
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if removed_existing and not dest.exists():
            dest.mkdir()
        if cwd_was_destination and dest.is_dir():
            os.chdir(dest)
        raise
