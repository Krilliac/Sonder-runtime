"""Durable, digest-addressed retention for minimized evaluation failures.

Each :class:`MinimizedFailure` is written as ``<digest>.json`` in one
directory.  Loading re-verifies the trajectory, step, record digests and
divergence consistency, so a corrupted or inconsistent file is refused rather
than replayed.  The digests are integrity checks, not tamper-proofing: anyone
who can write the directory can recompute them.

Writers are serialized by an exclusive ``.lock`` file created with
``O_CREAT | O_EXCL`` and holding a random per-acquisition token, so the
capacity check, the no-overwrite check, and the atomic rename happen as one
critical section.  Ownership is by token:

* release deletes the lock only if it still holds this writer's token;
* a lock older than ``STALE_LOCK_SECONDS`` is broken by first renaming it to a
  unique sidecar (an atomic step only one waiter can win), then checking the
  sidecar still holds the token that was judged stale.  If a new holder had
  replaced the lock in between, its lock is restored with a no-overwrite link
  instead of being discarded.

Temporary files older than ``STALE_TEMPORARY_SECONDS`` are cleaned on write.
The lock is advisory and assumes cooperating writers on one host.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sonder_runtime.application.evaluation.divergence import (
    MAX_RETAINED_FAILURES,
    DivergenceError,
    MinimizedFailure,
)

MAX_FAILURE_BYTES = 1024 * 1024
STALE_LOCK_SECONDS = 60.0
STALE_TEMPORARY_SECONDS = 300.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_NAME = ".lock"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TEMPORARY = re.compile(r"^[0-9a-f]{64}\.json\..+\.tmp$")


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_disallowed_file_stat(st: os.stat_result) -> bool:
    """Reject non-regular files, symlinks/reparse points, and unexpected hardlinks."""
    if not stat.S_ISREG(st.st_mode):
        return True
    if st.st_nlink != 1:
        return True
    attrs = int(getattr(st, "st_file_attributes", 0))
    return (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) != 0


def _open_nofollow_readonly(path: Path, *, base_real: str | None = None) -> int:
    """Open *path* read-only without following a final-component symlink/reparse point."""
    if not base_real:
        raise DivergenceError("retained failure base directory is required")
    raw_path = os.path.normpath(str(path))
    base_real_norm = os.path.realpath(str(base_real))
    base_pfx = base_real_norm.rstrip("\\/") + os.sep
    base_nc = os.path.normcase(base_pfx)
    if not raw_path.startswith(base_pfx) or not os.path.normcase(raw_path).startswith(base_nc):
        raise DivergenceError("failure path escapes retained failure directory")
    if sys.platform == "win32" and os.name == "nt":
        import ctypes
        import msvcrt

        generic_read = 0x80000000
        file_share_read = 0x00000001
        open_existing = 3
        file_flag_open_reparse_point = 0x00200000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        )
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel32.CreateFileW(
            raw_path,
            generic_read,
            file_share_read,
            None,
            open_existing,
            file_flag_open_reparse_point,
            None,
        )
        invalid_handle = ctypes.c_void_p(-1).value
        if not handle or handle == invalid_handle:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFileW failed for {path.name}")
        try:
            fd = int(msvcrt.open_osfhandle(int(handle), os.O_RDONLY))
        except Exception:
            kernel32.CloseHandle(handle)
            raise
        return fd
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.open(raw_path, flags)


class JsonMinimizedFailureStore:
    """File-backed :class:`MinimizedFailureStore` implementation."""

    def __init__(
        self,
        directory: str | Path,
        *,
        max_failures: int = MAX_RETAINED_FAILURES,
        max_bytes: int = MAX_FAILURE_BYTES,
        lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        if type(max_failures) is not int or not 1 <= max_failures <= MAX_RETAINED_FAILURES:
            raise DivergenceError(f"max_failures must be within 1..{MAX_RETAINED_FAILURES}")
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_FAILURE_BYTES:
            raise DivergenceError(f"max_bytes must be within 1..{MAX_FAILURE_BYTES}")
        if (
            isinstance(lock_timeout_seconds, bool) or not isinstance(lock_timeout_seconds, (int, float))
            or not 0 < lock_timeout_seconds <= 60
        ):
            raise DivergenceError("lock_timeout_seconds must be within (0, 60]")
        self.directory = Path(directory)
        self._max_failures = max_failures
        self._max_bytes = max_bytes
        self._lock_timeout = float(lock_timeout_seconds)

    def _path(self, failure_digest: str) -> Path:
        if not isinstance(failure_digest, str) or _DIGEST.fullmatch(failure_digest) is None:
            raise DivergenceError("failure digest must be a lowercase SHA-256 hex digest")
        base_real = os.path.realpath(str(self.directory))
        base_pfx = base_real.rstrip(os.sep) + os.sep
        cand = os.path.normpath(os.path.join(base_real, f"{failure_digest}.json"))
        if not cand.startswith(base_pfx) or not os.path.normcase(cand).startswith(os.path.normcase(base_pfx)):
            raise DivergenceError("failure path escapes retained failure directory")
        return Path(cand)

    @staticmethod
    def _read_token(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def _break_stale_lock(self, lock: Path, observed_token: str | None) -> bool:
        """Remove ``lock`` only if it still holds ``observed_token``.

        The rename to a unique sidecar is atomic, so of several waiters that
        judged the same lock stale, exactly one moves it.  The mover then checks
        the token; if the file it moved is a newer holder's lock, it is put back
        with a no-overwrite link rather than deleted.
        """
        sidecar = lock.with_name(f"{lock.name}.{secrets.token_hex(8)}.stale")
        try:
            os.rename(lock, sidecar)
        except FileNotFoundError:
            return False
        except OSError:
            return False
        try:
            if self._read_token(sidecar) == observed_token:
                return True
            try:
                os.link(sidecar, lock)
            except OSError:
                pass
            return False
        finally:
            try:
                sidecar.unlink()
            except OSError:
                pass

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock = self.directory / _LOCK_NAME
        token = secrets.token_hex(16)
        deadline = time.monotonic() + self._lock_timeout
        while True:
            try:
                descriptor = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                # Only open a lock to read its token once it is stale: on
                # Windows an open reader makes the holder's unlink fail.
                try:
                    stale = time.time() - lock.stat().st_mtime > STALE_LOCK_SECONDS
                except FileNotFoundError:
                    continue
                except OSError:
                    stale = False
                if stale and self._break_stale_lock(lock, self._read_token(lock)):
                    continue
                if time.monotonic() >= deadline:
                    raise DivergenceError("minimized failure store lock is held by another writer") from None
                time.sleep(0.02)
                continue
            except PermissionError as exc:
                # On Windows, opening a lock whose unlink is still pending
                # (another handle is open) fails with PermissionError: treat
                # it as held.  Elsewhere it is a real permission problem.
                # Chain the error so a real ACL problem stays visible.
                if sys.platform != "win32":
                    raise
                if time.monotonic() >= deadline:
                    raise DivergenceError(
                        "minimized failure store lock is held by another writer"
                        " (or the store directory denies writes)"
                    ) from exc
                time.sleep(0.02)
                continue
            try:
                os.write(descriptor, token.encode("ascii"))
            finally:
                os.close(descriptor)
            break
        try:
            yield
        finally:
            self._release(lock, token)

    def _release(self, lock: Path, token: str) -> None:
        """Delete the lock only if it still holds ``token``.

        A concurrent reader (a waiter checking a stale lock) can make the
        delete fail transiently on Windows, so it is retried for a bounded time
        rather than silently leaking the lock.
        """
        deadline = time.monotonic() + max(self._lock_timeout, 1.0)
        while True:
            owner = self._read_token(lock)
            if owner is not None and owner != token:
                return
            try:
                lock.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise DivergenceError("could not release the minimized failure store lock") from None
                time.sleep(0.01)

    def _clean_stale_temporaries(self) -> None:
        now = time.time()
        for entry in self.directory.iterdir():
            if entry.is_file() and _TEMPORARY.match(entry.name):
                try:
                    if now - entry.stat().st_mtime > STALE_TEMPORARY_SECONDS:
                        entry.unlink()
                except OSError:
                    pass

    def _read_verified_bytes(self, path: Path) -> bytes:
        """Verify lstat/fstat identity, no reparse/symlink/hardlink, and read bounded bytes."""
        base_real = os.path.realpath(str(self.directory))
        base_pfx = base_real.rstrip("\\/") + os.sep
        base_nc = os.path.normcase(base_pfx)
        cand_str = os.path.normpath(str(path))
        if not cand_str.startswith(base_pfx) or not os.path.normcase(cand_str).startswith(base_nc):
            raise DivergenceError("failure path escapes retained failure directory")
        try:
            lst = os.lstat(cand_str)
        except OSError as exc:
            raise DivergenceError("retained failure is unreadable") from exc
        if _is_disallowed_file_stat(lst):
            raise DivergenceError("retained failure must be a regular single-link file (no symlink/reparse point)")
        if not 1 <= lst.st_size <= self._max_bytes:
            raise DivergenceError("retained failure is empty or exceeds the byte bound")
        try:
            fd = _open_nofollow_readonly(Path(cand_str), base_real=base_real)
        except DivergenceError:
            raise
        except OSError as exc:
            raise DivergenceError("retained failure is unreadable") from exc
        try:
            fst = os.fstat(fd)
            if _is_disallowed_file_stat(fst):
                raise DivergenceError("retained failure must be a regular single-link file (no symlink/reparse point)")
            if (fst.st_dev, fst.st_ino, fst.st_size) != (lst.st_dev, lst.st_ino, lst.st_size):
                raise DivergenceError("retained failure identity changed while opening")
            if not 1 <= fst.st_size <= self._max_bytes:
                raise DivergenceError("retained failure is empty or exceeds the byte bound")
            chunks: list[bytes] = []
            total = 0
            limit = self._max_bytes + 1
            while total < limit:
                chunk = os.read(fd, min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total != fst.st_size or not 1 <= total <= self._max_bytes:
                raise DivergenceError("retained failure size mismatch or exceeds the byte bound")
            return b"".join(chunks)
        except DivergenceError:
            raise
        except OSError as exc:
            raise DivergenceError("retained failure is unreadable") from exc
        finally:
            os.close(fd)

    def retain(self, failure: MinimizedFailure) -> str:
        digest = failure.digest
        path = self._path(digest)
        encoded = (
            json.dumps(failure.as_dict(), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        ).encode("utf-8")
        if len(encoded) > self._max_bytes:
            raise DivergenceError("minimized failure exceeds the retention byte bound")
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._locked():
            self._clean_stale_temporaries()
            store_dir = os.path.realpath(str(self.directory))
            store_pfx = store_dir.rstrip("\\/") + os.sep
            store_pfx_nc = os.path.normcase(store_pfx)
            dest_str = os.path.normpath(str(path))
            if not dest_str.startswith(store_pfx) or not os.path.normcase(dest_str).startswith(store_pfx_nc):
                raise DivergenceError("failure path escapes retained failure directory")
            existing_lst: os.stat_result | None
            try:
                existing_lst = os.lstat(dest_str)
            except FileNotFoundError:
                existing_lst = None
            except OSError as exc:
                raise DivergenceError("retained failure destination is unreadable") from exc
            if existing_lst is not None:
                if _is_disallowed_file_stat(existing_lst):
                    raise DivergenceError("retained failure destination must not be a symlink, reparse point, or hardlink")
                if self.load(digest).digest != digest:
                    raise DivergenceError("retained failure name does not match its content")
                return digest
            if len(self.digests()) >= self._max_failures:
                raise DivergenceError("minimized failure store is full")
            descriptor, temporary = tempfile.mkstemp(prefix=".failure.", suffix=".tmp", dir=store_dir)
            try:
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                if not dest_str.startswith(store_pfx) or not os.path.normcase(dest_str).startswith(store_pfx_nc):
                    raise DivergenceError("failure path escapes retained failure directory")
                os.replace(temporary, dest_str)
            except Exception:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        return digest

    def load(self, failure_digest: str) -> MinimizedFailure:
        path = self._path(failure_digest)
        try:
            raw = self._read_verified_bytes(path)
            payload = json.loads(raw.decode("utf-8"))
        except DivergenceError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise DivergenceError("retained failure is unreadable") from exc
        failure = MinimizedFailure.from_dict(payload)
        if failure.digest != failure_digest:
            raise DivergenceError("retained failure name does not match its content")
        return failure

    def digests(self) -> tuple[str, ...]:
        if not self.directory.is_dir():
            return ()
        names: list[str] = []
        for entry in self.directory.iterdir():
            if not (entry.name.endswith(".json") and _DIGEST.match(entry.name[:-5])):
                continue
            try:
                lst = os.lstat(entry)
            except OSError:
                continue
            if _is_disallowed_file_stat(lst):
                continue
            names.append(entry.name[:-5])
        return tuple(sorted(names))


__all__ = ["MAX_FAILURE_BYTES", "JsonMinimizedFailureStore"]
