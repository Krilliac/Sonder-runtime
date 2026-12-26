"""Bounded atomic journal transport for one RePrompt owner in a private directory.

Ported from Wave-16 ``lane06`` (``reprompt_journal.py``). The caller owns
application projection and serialization under its state lock. A successful
``os.replace`` commits the new generation; :attr:`JournalWriteError.committed`
distinguishes post-commit failures from pre-commit failures.

Security invariants:
- Strictly bounded at ``MAX_JOURNAL_BYTES`` (131,072 bytes) canonical ASCII JSON
  with SHA-256 integrity checksum.
- Unique same-directory temporary file + flush + ``os.fsync`` + atomic
  ``os.replace`` (plus parent directory ``fsync`` on POSIX).
- Rejects duplicate JSON keys, non-finite numbers, excessive nesting/size,
  secret-bearing field names, configured literal secrets, and any credential
  assignment pattern (via linear-time :func:`has_credential_assignment`).
- Refuses symlinks, reparse points, and hard-linked files on load.
- Never reads ``os.environ`` or logs payload content.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import cast

from sonder_runtime.domain.next_prompt import has_credential_assignment

MAX_JOURNAL_BYTES = 128 * 1024
MAX_DEPTH = 24
MAX_ITEMS = 16_384
VERSION = 1
_REPARSE_ATTR = 0x400
_SECRET_FIELD_PARTS = frozenset({
    "token", "secret", "password", "passwd", "pwd", "pass", "passphrase",
    "credential", "credentials", "cookie", "apikey",
})
_SECRET_FIELD_NAMES = frozenset({
    "authorization",
    "api_key",
    "apikey",
    "auth_token",
    "private_key",
    "access_key",
    "auth_header",
    "secret_key",
    "signing_key",
    "encryption_key",
    "master_key",
    "session_key",
    "passphrase",
    "credentials",
    "prompt",
    "resume_prompt",
    "summary",
    "advice",
    "node_advice_text",
})
_HEX_LOWER = frozenset("0123456789abcdef")


class JournalError(ValueError):
    """A journal or proposed payload violates the bounded transport contract."""


class JournalWriteError(OSError):
    """Write failed, carrying whether atomic replacement already committed."""

    def __init__(self, *, committed: bool) -> None:
        super().__init__(
            "journal write failed after commit"
            if committed
            else "journal write failed before commit"
        )
        self.committed = committed


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise JournalError("duplicate journal key")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> object:
    raise JournalError("nonfinite journal number")


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise JournalError("invalid journal encoding") from exc


def _split_identifier_words(key: str) -> str:
    """Split camelCase/PascalCase/kebab/snake identifiers into underscore tokens."""
    out: list[str] = []
    prev_lower = False
    for ch in key:
        if ch in ("-", "_", " ", "."):
            out.append("_")
            prev_lower = False
        elif ch.isupper() and prev_lower:
            out.append("_")
            out.append(ch.lower())
            prev_lower = False
        else:
            out.append(ch.casefold())
            prev_lower = ch.islower() or ch.isdigit()
    return "".join(out)


def _check_secret_field_name(key: str) -> None:
    label = _split_identifier_words(key)
    if label in _SECRET_FIELD_NAMES or _SECRET_FIELD_PARTS.intersection(label.split("_")):
        raise JournalError("journal contains a secret-bearing field")


def _assert_not_link_or_reparse(path: Path, *, allow_missing: bool) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return
        raise JournalError("journal path inaccessible") from None
    except OSError as exc:
        raise JournalError("journal path inaccessible") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)
        or (hasattr(os.path, "isjunction") and os.path.isjunction(str(path)))
    ):
        raise JournalError("journal target must not be a link or reparse point")


def _verify_opened_journal_handle_windows(descriptor: int) -> None:
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    import msvcrt

    get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
    win_dll = getattr(ctypes, "WinDLL", None)
    if not callable(get_osfhandle) or not callable(win_dll):
        raise JournalError("journal Windows handle verification unavailable")
    handle = int(get_osfhandle(descriptor))
    if handle in (-1, 0):
        raise JournalError("journal handle invalid")

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _ByHandleInfo(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FileTime),
            ("ftLastAccessTime", _FileTime),
            ("ftLastWriteTime", _FileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleInfo),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    info = _ByHandleInfo()
    if not kernel32.GetFileInformationByHandle(wintypes.HANDLE(handle), ctypes.byref(info)):
        raise JournalError("journal handle metadata check failed")
    attrs = int(info.dwFileAttributes)
    if (attrs & _REPARSE_ATTR) or (attrs & 0x10):
        raise JournalError("journal handle must be a non-reparse regular file")


def _check_tree(value: object, secrets: tuple[str, ...]) -> None:
    """Iteratively validate JSON data and reject secrets/credentials before write."""
    pending: list[tuple[object, int]] = [(value, 0)]
    items = 0
    text_units = 0
    while pending:
        item, depth = pending.pop()
        items += 1
        if depth > MAX_DEPTH or items > MAX_ITEMS:
            raise JournalError("journal structure exceeds bounds")
        if type(item) is str:
            text = item
            text_units += len(text)
            if text_units > MAX_JOURNAL_BYTES:
                raise JournalError("journal text exceeds bounds")
            if secrets and any(secret in text for secret in secrets):
                raise JournalError("journal contains a configured secret")
            if has_credential_assignment(text):
                raise JournalError("journal contains a credential assignment")
        elif item is None or type(item) is bool:
            continue
        elif type(item) is int:
            if item.bit_length() > 128:
                raise JournalError("journal integer exceeds bounds")
        elif type(item) is float:
            if not math.isfinite(item):
                raise JournalError("nonfinite journal number")
        elif type(item) is list:
            sequence = cast(list[object], item)
            if len(sequence) > MAX_ITEMS - items - len(pending):
                raise JournalError("journal structure exceeds bounds")
            pending.extend((child, depth + 1) for child in sequence)
        elif type(item) is dict:
            mapping = cast(dict[object, object], item)
            if len(mapping) > (MAX_ITEMS - items - len(pending)) // 2:
                raise JournalError("journal structure exceeds bounds")
            for key, child in mapping.items():
                if type(key) is not str:
                    raise JournalError("journal keys must be strings")
                _check_secret_field_name(key)
                pending.append((key, depth + 1))
                pending.append((child, depth + 1))
        else:
            raise JournalError("journal value is not JSON data")


class RePromptJournal:
    """Bounded atomic JSON journal for one owner path in a private directory."""

    def __init__(
        self,
        path: Path,
        *,
        secret_values: tuple[str, ...] = (),
        fault: Callable[[str], None] | None = None,
    ) -> None:
        if any(type(secret) is not str or not secret for secret in secret_values):
            raise JournalError("configured secrets must be nonempty strings")
        self.path = Path(path)
        self._secrets = tuple(secret_values)
        self._fault = fault

    def _stage(self, name: str) -> None:
        if self._fault is not None:
            self._fault(name)

    def load(self) -> dict[str, object] | None:
        """Read only the committed target with a strict 128 KiB read bound."""
        if not self.path.exists():
            try:
                self.path.lstat()
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise JournalError("journal path inaccessible") from exc
        _assert_not_link_or_reparse(self.path, allow_missing=True)
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(self.path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise JournalError("journal open refused") from exc
        try:
            _verify_opened_journal_handle_windows(descriptor)
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink > 1
                or info.st_size > MAX_JOURNAL_BYTES
            ):
                raise JournalError("journal file exceeds bounds or is not a unique regular file")
            chunks: list[bytes] = []
            remaining = MAX_JOURNAL_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(descriptor)
        if not raw or len(raw) > MAX_JOURNAL_BYTES:
            raise JournalError("journal file exceeds bounds or is empty")
        try:
            decoded: object = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_invalid_constant,
            )
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise JournalError("invalid journal JSON") from exc
        if type(decoded) is not dict:
            raise JournalError("invalid journal envelope")
        envelope = cast(dict[str, object], decoded)
        if set(envelope) != {"version", "payload", "sha256"}:
            raise JournalError("unknown journal schema")
        if type(envelope["version"]) is not int or envelope["version"] != VERSION:
            raise JournalError("unsupported journal version")
        payload = envelope["payload"]
        digest = envelope["sha256"]
        if type(payload) is not dict or type(digest) is not str:
            raise JournalError("invalid journal envelope types")
        payload_dict = cast(dict[str, object], payload)
        digest_str = digest
        _check_tree(payload_dict, self._secrets)
        if len(digest_str) != 64 or not _HEX_LOWER.issuperset(digest_str):
            raise JournalError("invalid journal checksum")
        if hashlib.sha256(_canonical(payload_dict)).hexdigest() != digest_str:
            raise JournalError("journal checksum mismatch")
        if _canonical(envelope) != raw:
            raise JournalError("journal encoding is not canonical")
        return payload_dict

    def save(self, payload: dict[str, object]) -> None:
        """Flush a unique same-directory temp file then atomically replace target."""
        if type(payload) is not dict:
            raise JournalError("journal payload must be an object")
        _check_tree(payload, self._secrets)
        body = _canonical(payload)
        envelope: dict[str, object] = {
            "version": VERSION,
            "payload": payload,
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        raw = _canonical(envelope)
        if len(raw) > MAX_JOURNAL_BYTES:
            raise JournalError("journal exceeds byte bound")
        temporary: str | None = None
        committed = False
        _assert_not_link_or_reparse(self.path.parent, allow_missing=True)
        _assert_not_link_or_reparse(self.path, allow_missing=True)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _assert_not_link_or_reparse(self.path.parent, allow_missing=False)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=self.path.parent,
            )
            try:
                stream = os.fdopen(descriptor, "wb")
            except BaseException:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                raise
            with stream:
                self._stage("after_temp_create")
                stream.write(raw)
                self._stage("after_write")
                stream.flush()
                os.fsync(stream.fileno())
                self._stage("after_fsync")
            self._stage("before_replace")
            _assert_not_link_or_reparse(self.path, allow_missing=True)
            os.replace(temporary, self.path)
            committed = True
            self._stage("after_replace")
            if os.name != "nt":
                parent_fd = os.open(
                    self.path.parent,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
        except Exception as exc:
            raise JournalWriteError(committed=committed) from exc
        finally:
            if temporary is not None and not committed:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass


__all__ = [
    "MAX_DEPTH",
    "MAX_ITEMS",
    "MAX_JOURNAL_BYTES",
    "VERSION",
    "JournalError",
    "JournalWriteError",
    "RePromptJournal",
]
