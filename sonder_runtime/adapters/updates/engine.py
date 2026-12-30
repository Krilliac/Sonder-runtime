"""Staged installation, atomic activation, and rollback (SPEC-4 WP4/WP5).

Drives an update plan through the SPEC-4 state machine with the SPEC-2
gates in order: trust revalidation, compatibility preflight, verified
backup, drain, staged extraction (never in place), migration, health
checks, atomic pointer switch, commit — and rollback on any activation
failure.  Every step lands in the durable update journal.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from ..filesystem.durable_locks import exclusive_file_lock
from ..filesystem.links import is_link_or_junction
from ..persistence import migrations as sonder_migrations
import sonder_runtime.adapters.updates.service as sonder_updates
from ...platform import paths as sonder_paths
from ...platform import version as sonder_version
from .service import (
    BundleManifest,
    CANCELLABLE_STATES,
    CompatibilityError,
    TrustError,
    UpdateError,
    UpdateRepository,
    check_compatibility,
    current_architecture,
    current_platform,
    safe_extract,
    stage_remote_archive,
    verify_bundle_trust,
    _sha256_file,
)

logger = logging.getLogger(__name__)


def default_releases_dir() -> Path:
    override = os.environ.get("SONDER_RELEASES_DIR", "").strip()
    return Path(override).expanduser() if override else sonder_paths.default_machine_home() / "releases"


def default_current_link() -> Path:
    override = os.environ.get("SONDER_CURRENT_LINK", "").strip()
    return Path(override).expanduser() if override else sonder_paths.default_machine_home() / "current"


# Per-file and aggregate ceilings for the TUF metadata snapshot.  python-tuf's
# own defaults cap root at 512 KB and targets at 5 MB, so these only stop an
# operator-supplied directory from turning the snapshot into an unbounded copy.
_MAX_METADATA_FILE_BYTES = 16 * 1024 * 1024
_MAX_METADATA_TOTAL_BYTES = 64 * 1024 * 1024

# Runs inside ``python -I -S`` for migrate and health checks.  -I ignores every
# PYTHON* variable (PYTHONPATH, PYTHONSTARTUP, ...), the user site and the
# working directory; -S stops ``site`` from importing ``sitecustomize`` or
# ``usercustomize`` from anywhere on the path.
#
# -S also skips ``site.venv()``, so in the child ``sys.prefix`` stays at the
# base interpreter and ``sysconfig`` names the base install's site-packages,
# not the venv's.  The parent, which did run ``site``, therefore passes its own
# prefixes and site directories as a JSON argument (``_release_site_layout``).
# The launcher restores ``sys.prefix``/``sys.exec_prefix`` as ``site.venv()``
# would and adds exactly those directories.  They are added while the release
# is not yet on the path, so the interpreter's .pth import lines resolve
# against the stdlib and installed packages only; the release directories are
# then inserted ahead of site-packages, so release code wins every later
# import.  Only ``-m module``, ``-c code`` and ``script`` invocations are
# accepted; anything else exits 2.
_RELEASE_LAUNCHER = """\
import json, os, runpy, site, sys
release = sys.argv[1]
layout = json.loads(sys.argv[2])
args = sys.argv[3:]
sys.prefix = layout["prefix"]
sys.exec_prefix = layout["exec_prefix"]
_split = len(sys.path)
for _dir in layout["sitedirs"]:
    site.addsitedir(_dir)
sys.path[_split:_split] = [release, os.path.join(release, "runtime"), os.path.join(release, "scripts")]
if len(args) >= 2 and args[0] == "-m":
    sys.argv = [args[1], *args[2:]]
    runpy.run_module(args[1], run_name="__main__", alter_sys=True)
elif len(args) >= 2 and args[0] == "-c":
    sys.argv = ["-c", *args[2:]]
    exec(compile(args[1], "<string>", "exec"), {"__name__": "__main__", "__builtins__": __builtins__})
elif args and not args[0].startswith("-"):
    sys.argv = list(args)
    runpy.run_path(os.path.join(release, args[0]), run_name="__main__")
else:
    sys.stderr.write("release launcher: unsupported interpreter arguments\\n")
    raise SystemExit(2)
"""


def _release_site_layout() -> str:
    """This interpreter's prefixes and site directories, as launcher JSON.

    Computed in the parent, which ran ``site`` and so ``site.venv()``: when
    running from a venv, ``sys.prefix`` is the venv and
    ``site.getsitepackages()`` lists the venv's site-packages (plus the base
    install's only if the venv enables system site packages).  The user site
    is left out, as ``-I`` would.  Pure function of interpreter state; no I/O
    beyond ``isdir`` checks.
    """
    import site as _site

    sitedirs = [d for d in dict.fromkeys(_site.getsitepackages()) if os.path.isdir(d)]
    return json.dumps(
        {"prefix": sys.prefix, "exec_prefix": sys.exec_prefix, "sitedirs": sitedirs}
    )


def _copy_regular_file(source: Path, destination: Path, *, limit: int) -> int:
    """Copy ``source`` into a new ``destination``; return the bytes copied.

    The source is opened once and judged by ``fstat`` on that descriptor, so
    a FIFO, device or directory is refused without reading it (O_NONBLOCK
    keeps a POSIX FIFO open from blocking), and a source that grows past
    ``limit`` bytes is refused instead of filling the disk.
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(source, flags)
    with open(descriptor, "rb") as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
            raise TrustError(f"bundle entry {source.name!r} is not a regular file")
        copied = 0
        with open(destination, "xb") as writer:
            for chunk in iter(lambda: reader.read(1 << 20), b""):
                copied += len(chunk)
                if copied > limit:
                    raise TrustError(
                        f"bundle entry {source.name!r} exceeds its {limit} byte bound"
                    )
                writer.write(chunk)
    return copied


def _same_path(left: str | os.PathLike, right: str | os.PathLike) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def confirm_nonce_for(plan: dict) -> str:
    """The explicit confirmation nonce for install/rollback (R-M6)."""
    return plan["update_id"][-8:]


def _release_order(version: str) -> tuple[tuple[int, ...], tuple[int, int, int, int]]:
    """Order numeric releases and development/alpha/beta/rc previews."""
    match = re.fullmatch(
        r"v?(\d+(?:\.\d+){1,3})(?:(?:-|\.)?(a|alpha|b|beta|rc)[.-]?(\d+))?"
        r"(?:\.dev(\d+))?(?:\+[A-Za-z0-9.-]+)?",
        version, re.IGNORECASE,
    )
    if match is None:
        raise UpdateError(f"release version {version!r} cannot be ordered safely")
    number = tuple(int(part) for part in match.group(1).split("."))
    number += (0,) * (4 - len(number))
    stage = (match.group(2) or "").lower()
    rank = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2, "": 3}[stage]
    dev = match.group(4)
    if dev is not None and not stage:
        rank = -1
    return number, (rank, int(match.group(3) or 0), int(dev is None), int(dev or 0))


class UpdateManager:
    def __init__(
        self,
        *,
        repository: UpdateRepository | None = None,
        releases_dir: Path | None = None,
        current_link: Path | None = None,
        backup_target: str | None = None,
        operations=None,
        drain_hook=None,
        restart_hook=None,
        health_timeout: float = 120.0,
    ) -> None:
        self.repository = repository or UpdateRepository()
        self.releases_dir = Path(releases_dir or default_releases_dir())
        self.current_link = Path(current_link or default_current_link())
        self._backup_target = backup_target
        self._operations = operations
        self._drain_hook = drain_hook
        self._restart_hook = restart_hook
        self._health_timeout = health_timeout
        if self._activation_intent_path().exists():
            self.releases_dir.mkdir(parents=True, exist_ok=True)
            with exclusive_file_lock(self._activation_lock_path(), purpose="update activation"):
                self._reconcile_activation_locked()

    # -- helpers -----------------------------------------------------------

    def _ops(self):
        if self._operations is None:
            try:
                from ..persistence.operations_store import OperationsStore

                self._operations = OperationsStore()
            except Exception:
                return None
        return self._operations

    def _event(self, code: str, summary: str, detail: dict, *, severity="INFO",
               operation_id: str | None = None) -> None:
        ops = self._ops()
        if ops is None:
            return
        try:
            ops.record_event(
                component="updates", event_code=code, severity=severity,
                summary=summary, detail=detail, operation_id=operation_id,
            )
        except Exception:
            pass

    def _current_release_id(self) -> str:
        active = self.repository.release_by_status("active")
        if active:
            return active["release_id"]
        return "rel_source_checkout"

    def _require_forward_release(self, version: str) -> None:
        accepted_versions = self.repository.accepted_versions()
        if not accepted_versions:
            return
        candidate = _release_order(version)
        for accepted in accepted_versions:
            if candidate < _release_order(accepted):
                raise UpdateError(
                    f"bundle {version} is older than accepted release {accepted}; "
                    "use the explicit rollback workflow"
                )

    def _activation_lock_path(self) -> Path:
        return self.releases_dir / ".activation.lock"

    def _activation_intent_path(self) -> Path:
        return self.releases_dir / ".activation-intent.json"

    def _sync_release_dir(self) -> None:
        try:
            descriptor = os.open(self.releases_dir, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            # Windows does not allow fsync on a directory handle.
            if os.name != "nt":
                raise

    def _write_activation_intent(self, intent: dict) -> None:
        path = self._activation_intent_path()
        temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(intent, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            self._sync_release_dir()
        finally:
            temporary.unlink(missing_ok=True)

    def _clear_activation_intent(self) -> None:
        self._activation_intent_path().unlink()
        self._sync_release_dir()

    def _reconcile_activation_locked(self) -> None:
        path = self._activation_intent_path()
        if not path.exists():
            return
        try:
            intent = json.loads(path.read_text(encoding="utf-8"))
            old_id, new_id = intent["from_release_id"], intent["to_release_id"]
            old_path, new_path = intent["from_path"], intent["to_path"]
            if not new_id or not new_path:
                raise ValueError("incomplete activation intent")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise UpdateError("activation intent cannot be reconciled") from exc
        active = self.repository.release_by_status("active")
        active_id = active["release_id"] if active else None
        pointer = sonder_updates._read_pointer(self.current_link)
        if active_id not in (old_id, new_id) or pointer not in (old_path, new_path):
            raise UpdateError("activation pointer and release records need operator recovery")
        desired = new_path if active_id == new_id else old_path
        if pointer != desired:
            if desired is None:
                if self.current_link.is_symlink():
                    self.current_link.unlink()
                self.current_link.with_name(self.current_link.name + ".pointer").unlink(missing_ok=True)
            else:
                self._switch_pointer(Path(desired))
            if sonder_updates._read_pointer(self.current_link) != desired:
                raise UpdateError("activation pointer could not be reconciled")
        update_id = intent.get("update_id")
        if update_id:
            plan = self.repository.get_plan(update_id)
            if plan["status"] == "health_check":
                if active_id == new_id:
                    self.repository.advance(plan, "committed")
                else:
                    plan = self.repository.advance(plan, "rolling_back",
                                                   error_code="ACTIVATION_INTERRUPTED")
                    self.repository.advance(plan, "failed")
        self._clear_activation_intent()

    def _reconcile_if_needed(self) -> None:
        if self._activation_intent_path().exists():
            with exclusive_file_lock(self._activation_lock_path(), purpose="update activation"):
                self._reconcile_activation_locked()

    def _assert_activation_consistent(self) -> None:
        active = self.repository.release_by_status("active")
        # The host installer creates current before the update repository has
        # ever recorded an activation. Preserve that bootstrap pointer until
        # the first managed release is committed.
        if active is None and not self.repository.accepted_versions():
            return
        expected = active["install_path"] if active else None
        if sonder_updates._read_pointer(self.current_link) != expected:
            raise UpdateError("active release pointer and records disagree; recovery required")

    # -- import / check ----------------------------------------------------

    def stage_remote_bundle_archive(
        self,
        url: str,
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
        """Stage a remote update archive under ``releases_dir/.downloads``.

        Delegates to :func:`stage_remote_archive` (backed by
        :func:`resumable_download`) so SSRF pinning, signed length/SHA-256
        verification, validator-gated ``.partial`` resume, and destination
        confinement are enforced in the live ``UpdateManager`` surface.
        """
        downloads_dir = self.releases_dir / ".downloads"
        return stage_remote_archive(
            url,
            downloads_dir,
            archive_name=archive_name,
            expected_length=expected_length,
            expected_sha256=expected_sha256,
            validators=validators,
            chunk_size=chunk_size,
            max_bytes=max_bytes,
            max_seconds=max_seconds,
            opener=opener,
        )

    def import_offline(
        self,
        bundle_dir: str | os.PathLike,
        *,
        channel: str = "stable",
        allow_unverified: bool = False,
        idempotency_key: str | None = None,
    ) -> dict:
        """Verify an offline bundle and persist an AVAILABLE/BLOCKED plan."""
        self._reconcile_if_needed()
        self._assert_activation_consistent()
        bundle = Path(bundle_dir).expanduser().resolve()
        manifest = BundleManifest.load(bundle / "manifest.json")
        trust_mode = verify_bundle_trust(
            bundle, manifest, allow_unverified=allow_unverified
        )
        self._require_forward_release(manifest["version"])
        archive_info = manifest.get("archive") or {}
        archive = self._locate_archive(bundle, archive_info)
        actual = _sha256_file(archive)
        if actual != archive_info.get("sha256"):
            raise TrustError(
                f"archive hash mismatch for {archive.name}: refusing bundle"
            )
        if archive.stat().st_size != archive_info.get("length"):
            raise TrustError(f"archive length mismatch for {archive.name}")

        self.releases_dir.mkdir(parents=True, exist_ok=True)
        problems = check_compatibility(
            manifest, releases_dir=self.releases_dir
        )
        plan = self.repository.create_plan(
            channel=channel,
            source_kind="offline",
            source_ref=str(bundle),
            from_release_id=self._current_release_id(),
            target_version=manifest["version"],
            target_manifest_sha256=manifest.sha256(),
            status="planned",
            idempotency_key=idempotency_key,
        )
        if plan["status"] != "planned":
            return plan  # idempotent replay of an existing plan
        plan = self.repository.advance(plan, "checking")
        if problems:
            plan = self.repository.advance(
                plan, "blocked",
                error_code="INCOMPATIBLE",
                error_detail="; ".join(problems)[:512],
            )
            self._event(
                "UPDATE_BLOCKED", "bundle incompatible",
                {"version": manifest["version"], "problems": len(problems)},
                severity="WARNING", operation_id=plan["update_id"],
            )
        else:
            plan = self.repository.advance(plan, "available")
            self._event(
                "UPDATE_AVAILABLE", "bundle imported and verified",
                {"version": manifest["version"], "trust": trust_mode},
                operation_id=plan["update_id"],
            )
        return plan

    def _locate_archive(self, bundle: Path, archive_info: dict) -> Path:
        name = archive_info.get("name", "")
        # Archive names are manifest data and must never alter the directory
        # selected by the update operator.  Checking only POSIX separators is
        # insufficient on Windows: ``C:\\...`` and ``\\\\server\\share`` are
        # absolute there, while ``foo\\bar`` changes the bundle-relative
        # location.  Reject both platform separator spellings (and NTFS ADS
        # syntax) on every host so a bundle has one portable interpretation.
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or "\\" in name
            or ":" in name
            or "\x00" in name
            or name.startswith(".")
        ):
            raise UpdateError("manifest lacks a valid archive name")
        for candidate in (bundle / "targets" / name, bundle / name):
            if candidate.is_file():
                return candidate
        raise UpdateError(f"bundle archive {name!r} not found in {bundle}")

    def _manifest_for(self, plan: dict) -> tuple[BundleManifest, Path]:
        bundle = Path(plan["source_ref"])
        manifest = BundleManifest.load(bundle / "manifest.json")
        if manifest.sha256() != plan["target_manifest_sha256"]:
            raise TrustError(
                "bundle manifest changed since the plan was verified"
            )
        return manifest, bundle

    def _snapshot_bundle(
        self, bundle: Path, plan: dict, private: Path
    ) -> tuple[BundleManifest, Path]:
        """Copy the operator's bundle into ``private`` exactly once.

        Trust, hash and extraction then all read this private snapshot, so
        a bundle directory changed after any of those checks cannot change
        what is installed (the operator path is never re-read).  Copied:
        ``manifest.json``, the regular files of ``metadata/`` (TUF), and the
        archive as ``targets/<name>``.  The snapshot's manifest must still
        be the one the plan verified at import.
        """
        _copy_regular_file(
            bundle / "manifest.json", private / "manifest.json",
            limit=_MAX_METADATA_FILE_BYTES,
        )
        manifest = BundleManifest.load(private / "manifest.json")
        if manifest.sha256() != plan["target_manifest_sha256"]:
            raise TrustError("bundle manifest changed since the plan was verified")
        metadata = bundle / "metadata"
        if metadata.is_dir():
            (private / "metadata").mkdir()
            total = 0
            with os.scandir(metadata) as entries:
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    total += _copy_regular_file(
                        Path(entry.path), private / "metadata" / entry.name,
                        limit=_MAX_METADATA_FILE_BYTES,
                    )
                    if total > _MAX_METADATA_TOTAL_BYTES:
                        raise TrustError("bundle metadata exceeds its size bound")
        archive_info = manifest.get("archive") or {}
        length = archive_info.get("length")
        if type(length) is not int or length < 0:
            raise TrustError("manifest lacks a valid archive length")
        source = self._locate_archive(bundle, archive_info)
        (private / "targets").mkdir()
        archive = private / "targets" / source.name
        _copy_regular_file(source, archive, limit=length)
        return manifest, archive

    def _replaceable_failed_release(self, path: Path) -> bool:
        """True when ``path`` holds only a failed (rolled-back) release.

        Such a directory is retained evidence (R-M11), not something any
        pointer, rollback or recovery path may use: no record other than
        ``failed`` names it and ``current`` does not point at it.
        """
        pointer = sonder_updates._read_pointer(self.current_link)
        if pointer and _same_path(pointer, path):
            return False
        records = [
            record for record in self.repository.list_releases()
            if record["install_path"] and _same_path(record["install_path"], path)
        ]
        return bool(records) and all(record["status"] == "failed" for record in records)

    def _release_dir_for(self, manifest: BundleManifest, plan: dict) -> Path:
        """Pick a fresh release directory for this install.

        A retry of a bundle whose earlier install rolled back finds that
        attempt's directory still present.  It is kept as evidence and never
        reused (it may hold whatever the failed migrate wrote); the retry gets
        its own directory instead.  Any other existing directory is refused.
        """
        version = manifest["version"]
        sha8 = manifest["commit_sha"][:8] if manifest["commit_sha"] != "unknown" else plan["update_id"][-8:]
        canonical = self.releases_dir / f"{version}-{sha8}"
        if not os.path.lexists(canonical):
            return canonical
        if not self._replaceable_failed_release(canonical):
            raise UpdateError(f"release directory {canonical} already exists")
        retry = self.releases_dir / f"{version}-{sha8}-{plan['update_id'][-8:]}"
        if os.path.lexists(retry):
            raise UpdateError(f"release directory {retry} already exists")
        return retry

    # -- install -----------------------------------------------------------

    def install(
        self, update_id: str, *, confirm: str,
        allow_unverified: bool = False, skip_backup: bool = False,
    ) -> dict:
        if os.path.lexists(self.releases_dir) and is_link_or_junction(self.releases_dir):
            raise UpdateError("releases directory is a link")
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self._activation_lock_path(), purpose="update activation"):
            self._reconcile_activation_locked()
            self._assert_activation_consistent()
            return self._install_locked(
                update_id, confirm=confirm, allow_unverified=allow_unverified,
                skip_backup=skip_backup,
            )

    def _install_locked(
        self,
        update_id: str,
        *,
        confirm: str,
        allow_unverified: bool = False,
        skip_backup: bool = False,
    ) -> dict:
        plan = self.repository.get_plan(update_id)
        if plan["status"] != "available":
            raise UpdateError(
                f"plan {update_id} is {plan['status']}, not available"
            )
        if confirm != confirm_nonce_for(plan):
            raise UpdateError(
                "confirmation nonce mismatch; run `update status` for the "
                "required nonce"
            )
        manifest, bundle = self._manifest_for(plan)
        self._require_forward_release(manifest["version"])
        ops = self._ops()
        owner = f"update-{os.getpid()}"
        if ops is not None:
            ops.acquire_maintenance_lock(
                "update", owner_id=owner,
                reason=f"installing {manifest['version']}",
                ttl_seconds=2 * 3600,
            )
        step = 0
        staging: Path | None = None
        private: Path | None = None
        final_dir: Path | None = None
        backup_path: Path | None = None
        migration_started = False
        pre_migration_state: dict[str, dict] | None = None
        activation_begun = False
        try:
            if os.path.lexists(self.releases_dir) and is_link_or_junction(self.releases_dir):
                raise UpdateError("releases directory is a link")
            # downloading/verified/staged: offline bundles are already local;
            # the "download" is one copy into a private snapshot that trust,
            # hash and extraction all read (the operator path is not re-read).
            plan = self.repository.advance(plan, "downloading")
            private = Path(tempfile.mkdtemp(
                prefix=f".bundle-{plan['update_id']}-", dir=self.releases_dir
            ))
            manifest, archive = self._snapshot_bundle(bundle, plan, private)
            step += 1
            self.repository.record_step(
                update_id, step, "revalidate-trust", "ok",
                evidence={"archive": archive.name},
            )
            verify_bundle_trust(
                private, manifest, allow_unverified=allow_unverified
            )
            archive_info = manifest.get("archive") or {}
            if _sha256_file(archive) != archive_info.get("sha256"):
                raise TrustError("archive hash changed since import")
            if archive.stat().st_size != archive_info.get("length"):
                raise TrustError("archive length changed since import")
            plan = self.repository.advance(plan, "verified")

            # Stage: extract into a fresh directory, never in place (R-M8).
            final_dir = self._release_dir_for(manifest, plan)
            staging = self.releases_dir / f".staging-{plan['update_id']}-{secrets.token_hex(12)}"
            budget = max(
                int(manifest["resources"].get("installed_bytes", 0)) * 2,
                64 * 1024 * 1024,
            )
            step += 1
            written = safe_extract(archive, staging, max_expanded_bytes=budget)
            problems = manifest.verify_tree(staging)
            if problems:
                raise UpdateError(
                    "staged tree failed manifest verification: "
                    + "; ".join(problems[:5])
                )
            self.repository.record_step(
                update_id, step, "stage-and-verify", "ok",
                evidence={"bytes": written, "files": len(manifest["files"])},
            )
            plan = self.repository.advance(plan, "staged")

            # Preflight: compatibility + disk, again, this close to commit.
            plan = self.repository.advance(plan, "preflight")
            problems = check_compatibility(
                manifest, releases_dir=self.releases_dir
            )
            step += 1
            if problems:
                self.repository.record_step(
                    update_id, step, "preflight", "failed",
                    evidence={"problems": problems[:5]},
                    error_code="INCOMPATIBLE",
                )
                plan = self.repository.advance(
                    plan, "blocked", error_code="INCOMPATIBLE",
                    error_detail="; ".join(problems)[:512],
                )
                raise CompatibilityError("; ".join(problems))
            self.repository.record_step(update_id, step, "preflight", "ok")

            # Verified backup (R-M9) before anything irreversible.
            plan = self.repository.advance(plan, "backing_up")
            step += 1
            backup_id = None
            if skip_backup:
                self.repository.record_step(
                    update_id, step, "backup", "skipped",
                    evidence={"reason": "explicitly skipped by operator"},
                )
            else:
                import importlib
                default_app = importlib.import_module("sonder_runtime.bootstrap.app").default_app

                target = self._backup_target or str(
                    Path(sonder_migrations.store_db_paths()["operations"])
                    .parent / "backups"
                )
                try:
                    result = default_app().backup.create(target)
                    backup_id = result.backup_id
                    raw_path = getattr(result, "path", None)
                    if raw_path is not None:
                        backup_path = Path(raw_path)
                    else:
                        import sonder_runtime.adapters.backup as sonder_backup

                        for entry in sonder_backup.list_backups(target):
                            if entry.get("backup_id") == backup_id:
                                backup_path = Path(entry["path"])
                                break
                    self.repository.record_step(
                        update_id, step, "backup", "ok",
                        evidence={"backup_id": backup_id},
                    )
                except Exception as exc:
                    self.repository.record_step(
                        update_id, step, "backup", "failed",
                        error_code=type(exc).__name__,
                    )
                    plan = self.repository.advance(
                        plan, "failed", error_code="BACKUP_FAILED",
                        error_detail=type(exc).__name__,
                    )
                    raise UpdateError(
                        "backup failed; inspect local update diagnostics"
                    ) from exc
            plan = self.repository.advance(plan, "draining", backup_id=backup_id)

            # Drain the runtime (hook provided by the caller when a live
            # service is running; command-line installs run stopped).
            step += 1
            if self._drain_hook is not None:
                self._drain_hook()
                self.repository.record_step(update_id, step, "drain", "ok")
            else:
                self.repository.record_step(
                    update_id, step, "drain", "skipped",
                    evidence={"reason": "no running service attached"},
                )
            plan = self.repository.advance(plan, "installing")

            # Atomic publish of the staged tree into the versioned path.
            step += 1
            os.rename(staging, final_dir)
            staging = None
            self.repository.record_step(
                update_id, step, "install", "ok",
                evidence={"path": str(final_dir)},
            )
            plan = self.repository.advance(plan, "migrating")

            # Bundles never ship a venv (DEFAULT_BUNDLE_EXCLUDES), yet the
            # systemd units run <current>/venv/bin/python.  Carry the active
            # release's venv forward so the switch cannot strand the units.
            step += 1
            venv_problem = self._carry_venv_forward(final_dir)
            if venv_problem:
                self.repository.record_step(
                    update_id, step, "venv-link", "failed",
                    error_code="VENV_LINK_FAILED",
                    evidence={"problem": venv_problem},
                )
                return self._roll_back_activation(
                    plan, final_dir, step, error_code="VENV_LINK_FAILED",
                )

            # Run migrations using the target release's code (R-M9).
            step += 1
            pre_migration_state = self._snapshot_store_states()
            migration_started = True
            try:
                migrate_result = self._run_in_release(
                    final_dir, ["-m", "sonder_runtime", "migrate", "--json"],
                    timeout=self._health_timeout,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                self.repository.record_step(
                    update_id, step, "migrate", "failed",
                    error_code="MIGRATION_FAILED",
                    evidence={"error": type(exc).__name__},
                )
                return self._roll_back_activation(
                    plan, final_dir, step,
                    error_code="MIGRATION_FAILED",
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            if migrate_result.returncode != 0:
                self.repository.record_step(
                    update_id, step, "migrate", "failed",
                    error_code="MIGRATION_FAILED",
                    evidence={"rc": migrate_result.returncode},
                )
                return self._roll_back_activation(
                    plan, final_dir, step,
                    error_code="MIGRATION_FAILED",
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            # This step asked for `--json` and then threw the answer away,
            # accepting exit 0 as proof that the schema was migrated. It is not.
            # A release whose `migrations/` directory was missing from the
            # bundle exits 0 with nothing discovered and nothing applied, and
            # used to journal "ok" and activate.
            migrate_problems = self._migration_problems(migrate_result.stdout)
            if migrate_problems:
                self.repository.record_step(
                    update_id, step, "migrate", "failed",
                    error_code="MIGRATION_FAILED",
                    evidence={"rc": 0, "problems": migrate_problems[:5]},
                )
                return self._roll_back_activation(
                    plan, final_dir, step,
                    error_code="MIGRATION_FAILED",
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            self.repository.record_step(update_id, step, "migrate", "ok")
            plan = self.repository.advance(plan, "health_check")

            # Health checks from the manifest, run against the new release.
            step += 1
            skipped_checks: list[str] = []
            health_problems = self._run_health_checks(
                manifest, final_dir, skipped=skipped_checks
            )
            if health_problems:
                self.repository.record_step(
                    update_id, step, "health-check", "failed",
                    evidence={"problems": health_problems[:5]},
                    error_code="HEALTH_FAILED",
                )
                return self._roll_back_activation(
                    plan, final_dir, step,
                    error_code="HEALTH_FAILED",
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            executed = len(manifest["health_checks"]) - len(skipped_checks)
            if executed > 0:
                self.repository.record_step(
                    update_id, step, "health-check", "ok",
                    evidence={"executed": executed, "skipped": skipped_checks},
                )
            else:
                # No check actually ran, so an empty problem list is not a
                # pass: a manifest carrying only http checks (skipped because
                # the offline install runs stopped) used to journal
                # health-check "ok" and activate a release nothing verified.
                self.repository.record_step(
                    update_id, step, "health-check", "skipped",
                    evidence={
                        "reason": "manifest declares no runnable health check",
                        "skipped": skipped_checks,
                    },
                )

            # Atomic pointer switch (R-M10).
            self._require_forward_release(manifest["version"])
            step += 1
            active = self.repository.release_by_status("active")
            release_id = f"rel_{plan['update_id'][4:]}"
            # From here the activation intent owns recovery (reconcile); the
            # failure handler below must not roll back underneath it.
            activation_begun = True
            self._write_activation_intent({
                "kind": "install", "update_id": update_id,
                "from_release_id": active["release_id"] if active else None,
                "from_path": sonder_updates._read_pointer(self.current_link),
                "to_release_id": release_id, "to_path": str(final_dir),
            })
            previous_target = self._switch_pointer(final_dir)
            self.repository.record_step(
                update_id, step, "activate", "ok",
                evidence={
                    "current": str(final_dir),
                    "previous": previous_target or "",
                },
            )

            # Book-keeping: releases table, then COMMITTED.
            self.repository.commit_activation(
                expected_active_id=active["release_id"] if active else None,
                target_release_id=release_id,
                new_release=dict(
                    version=manifest["version"],
                    commit_sha=manifest["commit_sha"],
                    platform_name=manifest["platform"],
                    architecture=manifest["architecture"],
                    install_path=str(final_dir),
                    manifest_sha256=plan["target_manifest_sha256"],
                    state_schema=manifest["state_schema"],
                    rollback=dict(manifest.get("rollback") or {}),
                ),
            )
            plan = self.repository.advance(plan, "committed")
            self._clear_activation_intent()
            self._event(
                "UPDATE_COMMITTED", f"release {manifest['version']} active",
                {"version": manifest["version"], "release_id": release_id},
                operation_id=update_id,
            )
            if self._restart_hook is not None:
                self._restart_hook()
            return plan
        except Exception as exc:
            if not activation_begun:
                self._settle_failed_install(
                    update_id, final_dir, step, exc,
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            raise
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            if private is not None:
                shutil.rmtree(private, ignore_errors=True)
            if ops is not None:
                ops.release_maintenance_lock("update", owner_id=owner)

    def _settle_failed_install(
        self,
        update_id: str,
        final_dir: Path | None,
        step: int,
        exc: Exception,
        *,
        migration_started: bool = False,
        backup_path: Path | None = None,
        pre_migration_state: dict[str, dict] | None = None,
    ) -> None:
        """Drive a plan stranded by an unexpected pre-activation exception to
        a terminal state.  Best effort: the original exception is re-raised by
        the caller, so a secondary failure here must not mask it."""
        try:
            plan = self.repository.get_plan(update_id)
            status = plan["status"]
            detail = type(exc).__name__
            early = {
                "downloading": "DOWNLOAD_FAILED",
                "verified": "STAGE_FAILED",
                "staged": "STAGE_FAILED",
                "preflight": "PREFLIGHT_FAILED",
                "backing_up": "BACKUP_FAILED",
            }
            if status in early:
                # Nothing was published yet: the staging directory is removed
                # by the caller, so failing the plan is the whole settlement
                # and the same bundle can be imported and installed again.
                code = "TRUST_FAILED" if isinstance(exc, TrustError) else early[status]
                self.repository.record_step(
                    update_id, step + 1, f"{status}-exception", "failed",
                    error_code=code, evidence={"error": detail},
                )
                self.repository.advance(
                    plan, "failed", error_code=code, error_detail=detail,
                )
            elif status in {"installing", "migrating", "health_check"} and final_dir is not None:
                code = {
                    "installing": "INSTALL_FAILED",
                    "migrating": "MIGRATION_FAILED",
                    "health_check": "HEALTH_FAILED",
                }[status]
                self.repository.record_step(
                    update_id, step + 1, "install-exception", "failed",
                    error_code=code, evidence={"error": detail},
                )
                self._roll_back_activation(
                    plan, final_dir, step + 1,
                    error_code=code,
                    migration_started=migration_started,
                    backup_path=backup_path,
                    pre_migration_state=pre_migration_state,
                )
            elif status == "draining":
                self.repository.record_step(
                    update_id, step, "drain", "failed", error_code="DRAIN_FAILED",
                )
                self.repository.advance(
                    plan, "failed", error_code="DRAIN_FAILED", error_detail=detail,
                )
            elif status == "rolling_back":
                self.repository.advance(plan, "failed", error_detail=detail)
        except Exception:
            logger.exception("could not settle update %s after %s", update_id, type(exc).__name__)

    @staticmethod
    def _store_status_read_only(store: str, db_paths: dict[str, str]):
        """Inspect one store's migration ledger without writing to it.

        ``sonder_migrations.status`` opens a read-write connection and runs the
        ledger DDL, so it creates a missing database (and its
        ``schema_migrations`` table).  Rollback verification must never do
        that: it would recreate the stores a rollback just removed.  A missing
        database reads as "no migrations applied".
        """
        return sonder_migrations.status_read_only(store, db_paths[store])

    def _snapshot_store_states(self) -> dict[str, dict]:
        """Record each store's existence and applied migrations before ``migrate``."""
        snapshot: dict[str, dict] = {}
        db_paths = sonder_migrations.store_db_paths()
        for store in sonder_migrations.STORE_NAMES:
            db_path = Path(db_paths[store])
            exists = db_path.exists()
            applied: tuple[str, ...] = ()
            unknown: tuple[str, ...] = ()
            readable = True
            if exists:
                try:
                    st = self._store_status_read_only(store, db_paths)
                    applied = tuple(st.applied)
                    unknown = tuple(st.unknown)
                except Exception:
                    readable = False
            snapshot[store] = {
                "path": db_path,
                "exists": exists,
                "applied": applied,
                "unknown": unknown,
                "readable": readable,
            }
        return snapshot

    @staticmethod
    def _live_backup_target_map() -> dict[str, Path]:
        """Map backup state filenames (``<name>``) to their live on-disk paths."""
        import sonder_runtime.adapters.backup as sonder_backup
        import sonder_runtime.adapters.runtime_policy as runtime_policy

        targets: dict[str, Path] = {}
        for store, db_path in sonder_migrations.store_db_paths().items():
            if store == "updates":
                continue
            targets[f"{store}.db"] = Path(db_path)
        home = sonder_paths.default_home()
        for filename in sonder_backup.EPOCH2_DATABASES:
            targets.setdefault(filename, home / filename)
        for filename, env_var in sonder_backup.AUXILIARY_STATE_DATABASES:
            targets.setdefault(filename, Path(sonder_paths.state_path(filename, env_var)))
        targets[sonder_backup.EPOCH2_RECEIPT_NAME] = home / sonder_backup.EPOCH2_RECEIPT_NAME
        targets["runtime_policy.json"] = Path(runtime_policy.policy_path())
        return targets

    @staticmethod
    def _atomic_restore_file(source: Path, destination: Path, expected_sha256: str) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{destination.name}.rollback-", dir=str(destination.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            shutil.copy2(source, temp_path)
            if _sha256_file(temp_path) != expected_sha256:
                raise UpdateError(f"restored backup file corrupt: {destination.name}")
            os.replace(temp_path, destination)
            if destination.suffix == ".db":
                for suffix in ("-wal", "-shm"):
                    destination.with_name(destination.name + suffix).unlink(missing_ok=True)
        finally:
            temp_path.unlink(missing_ok=True)

    def _restore_post_migration_state(
        self,
        plan: dict,
        *,
        backup_path: Path | None,
        pre_migration_state: dict[str, dict] | None,
    ) -> tuple[bool, str, dict]:
        """Restore non-``updates`` live state from the pre-install backup and verify schemas."""
        import sonder_runtime.adapters.backup as sonder_backup

        restored_files: list[str] = []
        removed_new_stores: list[str] = []
        if backup_path is not None:
            problems = sonder_backup.verify_backup(backup_path)
            if problems:
                return (
                    False,
                    "pre-install backup failed verification during rollback",
                    {"backup_id": plan.get("backup_id"), "problems": problems[:5]},
                )
            try:
                manifest = json.loads((backup_path / "manifest.json").read_text(encoding="utf-8"))
                target_map = self._live_backup_target_map()
                for entry in manifest.get("files") or []:
                    rel = Path(entry["path"])
                    if rel.name == "updates.db":
                        continue
                    live_target = target_map.get(rel.name)
                    if live_target is None:
                        continue
                    source_member = sonder_backup._contained_member(backup_path, rel)
                    if source_member is None:
                        return (
                            False,
                            f"backup member missing during rollback: {rel.name}",
                            {"backup_id": plan.get("backup_id"), "member": rel.name},
                        )
                    self._atomic_restore_file(source_member, live_target, entry["sha256"])
                    restored_files.append(rel.name)
                if pre_migration_state:
                    for store, info in pre_migration_state.items():
                        if store == "updates" or info["exists"]:
                            continue
                        db_path = info["path"]
                        if db_path.exists():
                            db_path.unlink(missing_ok=True)
                            for suffix in ("-wal", "-shm"):
                                db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
                            removed_new_stores.append(f"{store}.db")
            except Exception as exc:
                return (
                    False,
                    f"state restore failed ({type(exc).__name__}); manual restore from backup required",
                    {"backup_id": plan.get("backup_id"), "error": type(exc).__name__},
                )

        # Verify every live store is compatible with pre-migration / active schema.
        active = self.repository.release_by_status("active")
        active_schema = (active or {}).get("state_schema") or {}
        schema_problems: list[str] = []
        db_paths = sonder_migrations.store_db_paths()
        for store in sonder_migrations.STORE_NAMES:
            try:
                st = self._store_status_read_only(store, db_paths)
            except Exception as exc:
                schema_problems.append(f"{store}: unreadable ({type(exc).__name__})")
                continue
            if st.unknown:
                schema_problems.append(f"{store}: unknown migrations {list(st.unknown)}")
            if st.checksum_mismatches:
                schema_problems.append(
                    f"{store}: checksum mismatches {list(st.checksum_mismatches)}"
                )
            if pre_migration_state and store in pre_migration_state:
                before = pre_migration_state[store]
                added = sorted(set(st.applied) - set(before["applied"]))
                if added:
                    schema_problems.append(f"{store}: forward migrations still applied {added}")
            if active_schema and f"{store}_target" in active_schema:
                target = int(active_schema[f"{store}_target"])
                if len(st.applied) > target:
                    schema_problems.append(
                        f"{store}: schema ({len(st.applied)}) exceeds active release ({target})"
                    )
        if schema_problems:
            detail = (
                "live state retains forward migrations after rollback; "
                "state restore from backup is required: " + "; ".join(schema_problems[:5])
            )
            return (
                False,
                detail[:512],
                {
                    "backup_id": plan.get("backup_id"),
                    "problems": schema_problems[:5],
                    "restored_files": restored_files,
                },
            )
        return (
            True,
            "",
            {
                "backup_id": plan.get("backup_id"),
                "restored_files": restored_files,
                "removed_new_stores": removed_new_stores,
            },
        )

    def _roll_back_activation(
        self,
        plan: dict,
        failed_dir: Path,
        step: int,
        *,
        error_code: str,
        migration_started: bool = False,
        backup_path: Path | None = None,
        pre_migration_state: dict[str, dict] | None = None,
    ) -> dict:
        """Migration/health failure after staging: restore pre-migration state
        when migrations ran, retain the failed release for evidence (R-M11),
        and record."""
        plan = self.repository.advance(
            plan, "rolling_back", error_code=error_code
        )
        release_id = f"rel_{plan['update_id'][4:]}"
        self.repository.record_release(
            release_id=release_id,
            version=plan["target_version"],
            commit_sha="unknown",
            platform_name=current_platform(),
            architecture=current_architecture(),
            install_path=str(failed_dir),
            status="failed",
            manifest_sha256=plan["target_manifest_sha256"],
            state_schema={},
        )
        if migration_started:
            restored_ok, restore_detail, restore_evidence = self._restore_post_migration_state(
                plan,
                backup_path=backup_path,
                pre_migration_state=pre_migration_state,
            )
            if not restored_ok:
                self.repository.record_step(
                    plan["update_id"], step + 1, "state-restore", "failed",
                    error_code="ROLLBACK_REQUIRES_STATE_RESTORE",
                    evidence=restore_evidence,
                )
                plan = self.repository.advance(
                    plan,
                    "failed",
                    error_code="ROLLBACK_REQUIRES_STATE_RESTORE",
                    error_detail=restore_detail,
                )
                self._event(
                    "UPDATE_ROLLBACK_REQUIRES_STATE_RESTORE",
                    f"activation failed ({error_code}) and live state requires restore",
                    {
                        "error_code": error_code,
                        "failed_release": str(failed_dir),
                        **restore_evidence,
                    },
                    severity="ERROR",
                    operation_id=plan["update_id"],
                )
                return plan
            if restore_evidence.get("restored_files") or restore_evidence.get("removed_new_stores"):
                self.repository.record_step(
                    plan["update_id"], step + 1, "state-restore", "ok",
                    evidence=restore_evidence,
                )
        plan = self.repository.advance(plan, "rolled_back")
        self._event(
            "UPDATE_ROLLED_BACK",
            f"activation failed ({error_code}); previous release retained",
            {"error_code": error_code, "failed_release": str(failed_dir)},
            severity="WARNING", operation_id=plan["update_id"],
        )
        return plan

    def _switch_pointer(self, target: Path) -> str | None:
        """Atomically point ``current`` at ``target``; return the old target.

        Delegates to the portable activation helper so unprivileged Windows
        (no directory-symlink right) falls back to an atomic pointer file
        (R-M10, R-M18 handoff safety).
        """
        return sonder_updates.switch_active_pointer(self.current_link, target)

    def _carry_venv_forward(self, release_dir: Path) -> str | None:
        """Link the active release's ``venv`` into ``release_dir``.

        Returns a problem string, or None when nothing was needed or the link
        was made.  The link targets the resolved real venv so repeated
        updates never build a chain through retired releases.
        """
        active = sonder_updates._read_pointer(self.current_link)
        if not active:
            return None
        previous = Path(active) / "venv"
        link = release_dir / "venv"
        if link.exists() or link.is_symlink() or not previous.is_dir():
            return None
        try:
            os.symlink(previous.resolve(), link, target_is_directory=True)
        except OSError as exc:
            return f"cannot link venv: {type(exc).__name__}"
        return None

    def _run_in_release(
        self, release_dir: Path, args: list[str], *, timeout: float
    ) -> subprocess.CompletedProcess:
        """Run ``python <args>`` against ``release_dir``'s code, isolated.

        ``-I -S`` plus ``_RELEASE_LAUNCHER`` replace the old PYTHONPATH
        injection, which put the release first on the path while ``site``
        was still enabled, so a release-level ``sitecustomize.py`` or ``.pth``
        ran before the requested command.  Because -S skips ``site.venv()``,
        this process's prefixes and site directories travel as a launcher
        argument, so the child imports from the same (venv) site-packages
        this interpreter uses.  The environment is inherited
        unchanged for the SONDER_* settings the commands read; -I makes the
        child ignore PYTHON* variables, so ``-X utf8`` pins the stdout
        encoding the parent decodes.  ``-B`` keeps the run from writing
        ``__pycache__`` into the release, so the published tree stays exactly
        the verified manifest tree.
        """
        return subprocess.run(
            [
                sys.executable, "-I", "-S", "-B", "-X", "utf8",
                "-c", _RELEASE_LAUNCHER, str(release_dir), _release_site_layout(), *args,
            ],
            cwd=release_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    @staticmethod
    def _migration_problems(stdout: str) -> list[str]:
        """Read the `migrate --json` payload the step already pays for.

        Returns the reasons this migration cannot be called done. An empty list
        means every store reported a healthy ledger, no pending work, and -- the
        part exit code 0 can never show -- that this build actually had
        migrations to discover.
        """
        text = (stdout or "").strip()
        if not text:
            return ["migrate produced no output to verify"]
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return ["migrate output was not readable JSON: %r" % text[:200]]
        if not isinstance(payload, dict) or not payload:
            return ["migrate reported no stores; nothing was verified"]

        problems: list[str] = []
        discovered_total = 0
        for store, row in payload.items():
            if not isinstance(row, dict):
                problems.append(f"{store}: malformed migration report")
                continue
            for field in ("applied", "pending", "unknown", "checksum_mismatches"):
                if not isinstance(row.get(field), list):
                    problems.append(f"{store}: migration report omits {field!r}")
            if "discovered" not in row:
                problems.append(f"{store}: migration report omits 'discovered'")
                continue
            try:
                discovered_total += int(row["discovered"])
            except (TypeError, ValueError):
                problems.append(f"{store}: 'discovered' is not a count")
            for field, label in (
                ("pending", "still pending after migrate"),
                ("unknown", "recorded but unknown to this build"),
                ("checksum_mismatches", "checksum mismatch"),
            ):
                values = row.get(field)
                if isinstance(values, list) and values:
                    problems.append(
                        "%s: %s: %s" % (store, label, ", ".join(str(v) for v in values[:5]))
                    )
        if not problems and discovered_total == 0:
            # Every store found zero migrations. `migrations/` is packaged
            # beside sonder_migrations.py, so this means the release shipped
            # without it and the migrate step was a no-op that exited 0.
            problems.append(
                "no store discovered any migration; this release appears to have "
                "shipped without its migrations/ directory, so the migrate step "
                "verified nothing"
            )
        return problems

    def _run_health_checks(
        self,
        manifest: BundleManifest,
        release_dir: Path,
        *,
        skipped: list[str] | None = None,
    ) -> list[str]:
        """Run the manifest's health checks; append skipped ones to ``skipped``.

        An empty problem list alone cannot tell the caller whether every check
        passed or no check ran, so the skips are reported out of band.
        """
        problems: list[str] = []
        for check in manifest["health_checks"]:
            kind = check.get("kind")
            if kind == "command":
                raw_argv = check.get("argv", [])
                if not raw_argv:
                    problems.append("health check with empty argv")
                    continue
                # V1 defense-in-depth: even though manifest.json is now a
                # signed TUF target, constrain argv[0] to the release's own
                # interpreter placeholder ("{python}") so a compromised or
                # mistaken manifest can never execute an arbitrary external
                # program during health_check. The check always runs against
                # the target release's code via _run_in_release.
                if raw_argv[0] != "{python}":
                    problems.append(
                        f"health check argv[0] {raw_argv[0]!r} is not the "
                        "release interpreter ('{python}'); refusing to "
                        "execute an external program"
                    )
                    continue
                argv = [
                    sys.executable if part == "{python}" else part
                    for part in raw_argv
                ]
                timeout = float(
                    check.get("timeout_seconds", self._health_timeout)
                )
                try:
                    result = self._run_in_release(
                        release_dir, argv[1:], timeout=timeout
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    problems.append(f"{argv[0]}: {type(exc).__name__}")
                    continue
                if result.returncode != 0:
                    problems.append(
                        f"{' '.join(argv[:3])}... exited {result.returncode}"
                    )
            elif kind == "http":
                # HTTP checks need the service running on the verification
                # port; the offline CLI install runs stopped, so record the
                # skip rather than fake a pass.
                if skipped is not None:
                    skipped.append(str(check.get("url") or "http"))
                continue
            else:
                problems.append(f"unknown health check kind {kind!r}")
        return problems

    # -- rollback (operator-initiated, R-M11) ------------------------------

    def rollback(self, *, confirm: str) -> dict:
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self._activation_lock_path(), purpose="update activation"):
            self._reconcile_activation_locked()
            self._assert_activation_consistent()
            return self._rollback_locked(confirm=confirm)

    def _assert_code_rollback_compatible(
        self, active: dict | None, previous: dict
    ) -> None:
        """Refuse code-only rollback when manifest rollback policy or live schemas require state restore."""
        prev_version = str(previous.get("version") or "")
        policy = (active or {}).get("rollback") or {}
        if policy.get("code_rollback_supported") is False:
            raise UpdateError(
                f"active release {(active or {}).get('version', 'unknown')} does not support "
                "code-only rollback; state restore from backup is required"
            )
        min_compat = str(policy.get("minimum_compatible_previous_version") or "").strip()
        if min_compat and _release_order(prev_version) < _release_order(min_compat):
            raise UpdateError(
                f"previous release {prev_version} is below minimum_compatible_previous_version "
                f"{min_compat}; state restore from backup is required"
            )
        restore_below = str(policy.get("requires_state_restore_below") or "").strip()
        if restore_below and _release_order(prev_version) < _release_order(restore_below):
            raise UpdateError(
                f"rolling back to {prev_version} requires state restore from backup "
                f"(below {restore_below})"
            )
        prev_schema = previous.get("state_schema") or {}
        db_paths = sonder_migrations.store_db_paths()
        for store in sonder_migrations.STORE_NAMES:
            try:
                st = self._store_status_read_only(store, db_paths)
            except Exception as exc:
                raise UpdateError(
                    f"store {store} schema could not be read ({type(exc).__name__}); "
                    "refusing code-only rollback"
                ) from exc
            if st.unknown:
                raise UpdateError(
                    f"store {store} has unknown migrations ({list(st.unknown)}); "
                    "state restore from backup is required"
                )
            if st.checksum_mismatches:
                raise UpdateError(
                    f"store {store} migration history was modified "
                    f"({list(st.checksum_mismatches)}); refusing code-only rollback"
                )
            if prev_schema:
                target = int(prev_schema.get(f"{store}_target", 0))
                if len(st.applied) > target:
                    raise UpdateError(
                        f"store {store} schema ({len(st.applied)}) is newer than previous "
                        f"release {prev_version} supports ({target}); "
                        "state restore from backup is required"
                    )

    def _rollback_locked(self, *, confirm: str) -> dict:
        active = self.repository.release_by_status("active")
        previous = self.repository.release_by_status("previous")
        if previous is None:
            raise UpdateError("no previous release is recorded to roll back to")
        if confirm != previous["release_id"][-8:]:
            raise UpdateError(
                "confirmation nonce mismatch; pass the last 8 characters of "
                f"the previous release id ({previous['release_id']})"
            )
        target = Path(previous["install_path"])
        if not target.is_dir():
            raise UpdateError(
                f"previous release directory {target} is missing; "
                "state restore from backup is required"
            )
        self._assert_code_rollback_compatible(active, previous)
        self._write_activation_intent({
            "kind": "rollback", "from_release_id": active["release_id"] if active else None,
            "from_path": sonder_updates._read_pointer(self.current_link),
            "to_release_id": previous["release_id"], "to_path": str(target),
        })
        self._switch_pointer(target)
        self.repository.commit_activation(
            expected_active_id=active["release_id"] if active else None,
            target_release_id=previous["release_id"],
        )
        self._clear_activation_intent()
        self._event(
            "UPDATE_ROLLED_BACK",
            f"operator rollback to {previous['version']}",
            {"release_id": previous["release_id"],
             "version": previous["version"]},
            severity="WARNING",
        )
        if self._restart_hook is not None:
            self._restart_hook()
        return self.repository.release_by_status("active")

    # -- cancel / status ---------------------------------------------------

    def cancel(self, update_id: str) -> dict:
        plan = self.repository.get_plan(update_id)
        if plan["status"] not in CANCELLABLE_STATES:
            raise UpdateError(
                f"plan in state {plan['status']} can no longer be cancelled"
            )
        return self.repository.advance(plan, "cancelled")

    def status(self) -> dict:
        build = sonder_version.build_info()
        # Symlink or pointer-file fallback, whichever this platform used.
        current_target = sonder_updates._read_pointer(self.current_link)
        plans = self.repository.list_plans(limit=10)
        return {
            "running_version": build.version,
            "running_commit": build.commit_sha,
            "platform": current_platform(),
            "architecture": current_architecture(),
            "current_link": str(self.current_link),
            "current_target": current_target,
            "active_release": self.repository.release_by_status("active"),
            "previous_release": self.repository.release_by_status("previous"),
            "plans": [
                {
                    **{k: p[k] for k in (
                        "update_id", "status", "channel", "target_version",
                        "created_at_utc", "error_code",
                    )},
                    "confirm_nonce": confirm_nonce_for(p)
                    if p["status"] == "available" else None,
                }
                for p in plans
            ],
        }
