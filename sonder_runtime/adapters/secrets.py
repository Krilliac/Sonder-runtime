"""API-key rotation with an overlap window (SPEC-2 section 5 / WP2).

Rotation writes a new ``SONDER_API_KEY`` into the secrets environment
file and records only the SHA-256 *hash* of the previous key together
with a mandatory expiry in ``SONDER_HOME/secrets/rotation.json`` (mode
0600).  During the overlap window the server accepts current or
previous; after expiry only current.  The plaintext previous key is
never stored, and no command ever prints a key — the operator reads the
new key from the secrets file they already control.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets as _secrets
import stat
import time
from pathlib import Path

from sonder_runtime.platform import paths as runtime_paths
from sonder_runtime.platform import private_files

_LOG = logging.getLogger(__name__)

DEFAULT_OVERLAP_SECONDS = 24 * 3600
MIN_OVERLAP_SECONDS = 60
MAX_OVERLAP_SECONDS = 7 * 24 * 3600

_KEY_LINE = re.compile(r"^\s*SONDER_API_KEY\s*=", re.MULTILINE)


class RotationError(RuntimeError):
    pass


def rotation_state_path() -> Path:
    override = os.environ.get("SONDER_ROTATION_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    return runtime_paths.ensure_home() / "secrets" / "rotation.json"


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _write_private(path: Path, content: str) -> None:
    """Atomically replace ``path`` with ``content`` readable only by its owner.

    The content goes to a fresh, randomly named temporary file next to
    ``path`` and is renamed over it.  On POSIX the temporary file is created
    ``O_EXCL | O_NOFOLLOW`` with mode ``0600``.  On Windows a mode is
    meaningless, so the temporary file is created with a protected
    owner/SYSTEM/Administrators DACL, opened, checked to be that same
    single-link regular file, and its ACL restriction confirmed, all before a
    secret byte is written; any failure raises :class:`RotationError` and
    writes nothing.  The rename keeps the file's own security descriptor, and
    the ACL is re-applied to ``path`` best-effort afterwards (a failure is
    logged, not raised, because ``path`` is already committed on disk).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{_secrets.token_hex(8)}.tmp")
    data = content.encode("utf-8")
    if os.name == "nt":
        try:
            private_files.create_private_windows_file(tmp)
        except OSError as exc:
            # Raised before the cleanup block: a FileExistsError names a file
            # this call did not create, and it must not be unlinked.
            raise RotationError(
                f"could not create a private temporary secret file next to {path}: "
                f"{type(exc).__name__}"
            ) from exc
    try:
        if os.name == "nt":
            fd = _open_private_windows_tmp(tmp)
        else:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(tmp, flags, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    # ``tmp`` already carried the confirmed protected DACL before ``os.replace``
    # (which preserves the file's own security descriptor).  Re-tightening the
    # destination path is best-effort only: raising after ``os.replace`` would
    # abort key rotation after ``path`` was already committed on disk.
    if os.name == "nt":
        try:
            if not private_files.restrict_private_file_acl(path):
                _LOG.warning("post-replace ACL re-check returned False for %s", path)
        except Exception:
            _LOG.warning("post-replace ACL re-check raised for %s", path, exc_info=True)


def _open_private_windows_tmp(tmp: Path) -> int:
    """Open the just-created private ``tmp`` for writing, or raise RotationError.

    The returned descriptor is the caller's to close.  It is checked to name
    the same single-link regular file as ``tmp`` both before and after the
    owner-only ACL is applied, so the restriction confirmed here is the one
    on the file the secret will be written to.
    """
    info = os.lstat(tmp)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RotationError(f"temporary secret path is not an unlinked regular file: {tmp}")
    fd = os.open(tmp, os.O_WRONLY | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            or opened.st_size != 0
        ):
            raise RotationError(f"temporary secret file changed before it was written: {tmp}")
        if not private_files.restrict_private_file_acl(tmp):
            raise RotationError(f"could not restrict the ACL of temporary secret file {tmp}")
        after = os.lstat(tmp)
        if (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino):
            raise RotationError(f"temporary secret file changed before it was written: {tmp}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _create_private_if_missing(path: Path, content: str) -> bool:
    """Atomically create private state without replacing an existing value.

    This is deliberately separate from ``_write_private``.  Some secrets,
    notably the generated account-session HMAC key, must have one stable
    value across simultaneous first starts.  Replacing that file lets two
    processes each hash sessions with a different key during the race.

    The complete content is written and fsynced to a private, randomly named
    temporary file next to ``path`` first, then published with no-replace
    semantics: ``os.link`` on POSIX and ``os.rename`` on Windows both raise
    ``FileExistsError`` when ``path`` already exists.  ``path`` is therefore
    never visible empty or half-written, and a crash or write failure leaves
    nothing at it.  The temporary file is removed on every path.

    Returns ``True`` only to the process that published the file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{_secrets.token_hex(8)}.tmp")
    data = content.encode("utf-8")
    if os.name == "nt":
        try:
            private_files.create_private_windows_file(tmp)
        except OSError as exc:
            # Raised before the cleanup block: a FileExistsError names a file
            # this call did not create, and it must not be unlinked.
            raise RotationError(
                f"could not create a private temporary secret file next to {path}: "
                f"{type(exc).__name__}"
            ) from exc
    try:
        if os.name == "nt":
            fd = _open_private_windows_tmp(tmp)
        else:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(tmp, flags, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            if os.name == "nt":
                # Windows rename never replaces an existing destination, and
                # it keeps the temporary file's protected DACL.
                os.rename(tmp, path)
            else:
                os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def load_rotation_state(path: Path | None = None) -> dict | None:
    state_path = path or rotation_state_path()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("previous_key_sha256"), str):
        return None
    try:
        expiry = float(raw.get("previous_expires_at", 0))
    except (TypeError, ValueError):
        return None
    return {
        "previous_key_sha256": raw["previous_key_sha256"],
        "previous_expires_at": expiry,
        "rotated_at": raw.get("rotated_at"),
    }


def previous_key_valid(
    presented: str, *, state_path: Path | None = None, now: float | None = None
) -> bool:
    """Constant-time check of a presented key against the previous-key hash.

    Returns False once the overlap window has expired — the mandatory
    expiration is enforced here, not by cleanup jobs.
    """
    if not presented:
        return False
    state = load_rotation_state(state_path)
    if state is None:
        return False
    current_time = time.time() if now is None else now
    if current_time >= state["previous_expires_at"]:
        return False
    return hmac.compare_digest(
        _hash_key(presented), state["previous_key_sha256"]
    )


def generate_key() -> str:
    return _secrets.token_urlsafe(32)


def rotate_api_key(
    secrets_file: str | os.PathLike,
    *,
    overlap_seconds: int = DEFAULT_OVERLAP_SECONDS,
    state_path: Path | None = None,
    new_key: str | None = None,
) -> dict:
    """Rotate SONDER_API_KEY in the secrets file; return a redacted report."""
    if not MIN_OVERLAP_SECONDS <= overlap_seconds <= MAX_OVERLAP_SECONDS:
        raise RotationError(
            f"overlap must be {MIN_OVERLAP_SECONDS}..{MAX_OVERLAP_SECONDS} seconds"
        )
    path = Path(secrets_file).expanduser()
    if not path.exists():
        raise RotationError(f"secrets file not found: {path}")
    if not path.is_file():
        # A directory used to reach the mode check below and be misreported
        # as "group/world accessible".
        raise RotationError(f"secrets path is not a regular file: {path}")
    if os.name == "posix":
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            raise RotationError(
                f"secrets file {path} must not be group/world accessible"
            )
    content = path.read_text(encoding="utf-8")

    current = ""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("SONDER_API_KEY="):
            current = stripped.partition("=")[2].strip().strip("'\"")
    replacement = new_key or generate_key()
    if current and hmac.compare_digest(current, replacement):
        raise RotationError("new key must differ from the current key")

    if _KEY_LINE.search(content):
        content = _KEY_LINE.sub("SONDER_API_KEY=", content, count=0)
        # Replace only the value on each SONDER_API_KEY line.
        content = re.sub(
            r"(?m)^(\s*SONDER_API_KEY=).*$",
            lambda m: m.group(1) + replacement,
            content,
        )
    else:
        if content and not content.endswith("\n"):
            content += "\n"
        content += f"SONDER_API_KEY={replacement}\n"
    _write_private(path, content)

    expiry = time.time() + overlap_seconds
    if current:
        _write_private(
            state_path or rotation_state_path(),
            json.dumps(
                {
                    "previous_key_sha256": _hash_key(current),
                    "previous_expires_at": expiry,
                    "rotated_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                    ),
                },
                indent=2,
            ),
        )
    return {
        "secrets_file": str(path),
        "previous_accepted_until": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry)
        )
        if current
        else None,
        "note": "read the new key from the secrets file; it is never printed",
    }
