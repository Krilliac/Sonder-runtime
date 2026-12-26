"""Dual-handle volume-serial & 64-bit file-index confinement for file watches.

Ported from Wave-16 ``lane06`` (``reprompt_file_guard.py``) with a strict POSIX
``O_NOFOLLOW`` + ``(st_dev, st_ino)`` fallback.

On Windows:
- Opens a root directory handle with delete sharing denied
  (``FILE_SHARE_READ | FILE_SHARE_WRITE``).
- Opens the candidate handle with delete sharing denied and checks
  ``GetFileType == FILE_TYPE_DISK``, non-directory, non-reparse point.
- Reads the candidate's **opened-handle** ``GetFinalPathNameByHandleW``,
  checks separator-delimited case-sensitive containment beneath ``root.final_path``
  and matching ``dwVolumeSerialNumber``.
- Reopens that final path and verifies matching ``(dwVolumeSerialNumber,
  (nFileIndexHigh << 32) | nFileIndexLow)`` and final path on both handles, plus
  rechecks the root handle's captured identity and final path before returning.

On POSIX:
- Opens root dir with ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW``, candidate with
  ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK``, checks ``S_ISREG``, checks resolved
  containment beneath ``root.final_path``, reopens final path, and verifies
  matching ``(st_dev, st_ino)`` and root identity before returning.

Zero ``os.environ``, zero regexes, zero file-content reads.
"""
from __future__ import annotations

import ctypes
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_READ_WRITE = 0x0001 | 0x0002
_OPEN_EXISTING = 3
_FILE_TYPE_DISK = 1
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WINDOWS_EPOCH_TICKS = 116444736000000000
_MAX_FINAL_PATH_CHARS = 32768
_RESERVED_COMPONENTS = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{digit}" for digit in "123456789\u00b9\u00b2\u00b3"}
    | {f"LPT{digit}" for digit in "123456789\u00b9\u00b2\u00b3"}
)


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Volume serial / device ID and 64-bit file index / inode from an open handle."""

    volume_serial: int
    file_index: int


@dataclass(frozen=True, slots=True)
class FileObservation:
    """Metadata from one validated regular-file handle, with no file content."""

    size: int
    mtime_ns: int
    identity: FileIdentity


@dataclass(frozen=True, slots=True)
class WorkspaceRoot:
    """Captured directory identity, validated anew on every probe."""

    path: Path
    final_path: str
    identity: FileIdentity

    @classmethod
    def capture(cls, path: Path | str) -> WorkspaceRoot:
        """Bind a caller-trusted existing local directory to its handle identity."""
        absolute = os.path.abspath(os.fspath(path))
        if os.name == "nt":
            handle = _win_open_handle(absolute, directory=True)
            try:
                info = _win_information(handle)
                if not int(info.dwFileAttributes) & _FILE_ATTRIBUTE_DIRECTORY:
                    raise OSError("workspace root is not a directory")
                final_path = _win_final_path(handle)
                identity = _win_identity(info)
                return cls(Path(absolute), final_path, identity)
            finally:
                _win_close_handle(handle)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(absolute, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise OSError("workspace root is not a directory")
            final_path = os.path.realpath(f"/proc/self/fd/{fd}") if os.path.exists(f"/proc/self/fd/{fd}") else os.path.realpath(absolute)
            if len(final_path) > 1:
                final_path = final_path.rstrip(os.sep)
            return cls(Path(absolute), final_path, FileIdentity(int(st.st_dev), int(st.st_ino)))
        finally:
            os.close(fd)


def validate_relative_path(relative: str) -> None:
    """Require a bounded, unambiguous relative file selector (zero regex)."""
    if type(relative) is not str or not 1 <= len(relative) <= 2048:
        raise ValueError("file selector must be a bounded nonempty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in relative):
        raise ValueError("file selector contains a control character")
    if any(char in relative for char in ':<>"|?*'):
        raise ValueError("file selector contains a special Windows character")
    components = relative.replace("/", "\\").split("\\")
    for component in components:
        if not component or component in {".", ".."}:
            raise ValueError("file selector contains an empty or dot component")
        if component[-1] in {".", " "}:
            raise ValueError("file selector contains a trailing-dot/space alias")
        if len(component) > 255:
            raise ValueError("file selector component exceeds 255 characters")
        basename = component.split(".", 1)[0].upper()
        if basename in _RESERVED_COMPONENTS:
            raise ValueError("file selector contains a reserved device basename")


_WIN_KERNEL32: Any | None = None
_WIN_HANDLE_INFO_CLS: type[ctypes.Structure] | None = None


def _ensure_win32() -> tuple[Any, type[ctypes.Structure]]:
    global _WIN_KERNEL32, _WIN_HANDLE_INFO_CLS
    if _WIN_KERNEL32 is not None and _WIN_HANDLE_INFO_CLS is not None:
        return _WIN_KERNEL32, _WIN_HANDLE_INFO_CLS
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _HandleInformation(ctypes.Structure):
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

    win_dll = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll):
        raise OSError("WinDLL unavailable")
    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_HandleInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    _WIN_KERNEL32 = kernel32
    _WIN_HANDLE_INFO_CLS = _HandleInformation
    return kernel32, _HandleInformation


def _win_raise_last_error() -> None:
    win_err = getattr(ctypes, "WinError", None)
    get_err = getattr(ctypes, "get_last_error", None)
    if callable(win_err) and callable(get_err):
        raise cast(OSError, win_err(get_err()))
    raise OSError("Win32 handle operation failed")


def _win_open_handle(path: str, *, directory: bool, open_reparse: bool = False) -> int:
    kernel32, _ = _ensure_win32()
    flags = _FILE_FLAG_BACKUP_SEMANTICS if directory else 0
    if open_reparse:
        flags |= _FILE_FLAG_OPEN_REPARSE_POINT
    create_file = cast(Callable[..., int | None], kernel32.CreateFileW)
    handle = create_file(
        path,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_READ_WRITE,
        None,
        _OPEN_EXISTING,
        flags,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        _win_raise_last_error()
    return int(cast(int, handle))


def _open_file(path: str) -> int:
    """Single candidate-open seam used by deterministic confinement tests."""
    return _win_open_handle(path, directory=False, open_reparse=True)


def _win_close_handle(handle: int) -> None:
    kernel32, _ = _ensure_win32()
    close_handle = cast(Callable[[int], int], kernel32.CloseHandle)
    close_handle(handle)


def _win_information(handle: int) -> Any:
    kernel32, info_cls = _ensure_win32()
    get_information = cast(Callable[..., int], kernel32.GetFileInformationByHandle)
    info = info_cls()
    if not get_information(handle, ctypes.byref(info)):
        _win_raise_last_error()
    return info


def _win_identity(info: Any) -> FileIdentity:
    index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    if index == 0:
        raise OSError("filesystem returned an unusable file index")
    return FileIdentity(int(info.dwVolumeSerialNumber), index)


def _win_final_path(handle: int) -> str:
    kernel32, _ = _ensure_win32()
    get_final_path = cast(Callable[..., int], kernel32.GetFinalPathNameByHandleW)
    buffer = ctypes.create_unicode_buffer(_MAX_FINAL_PATH_CHARS)
    length = int(get_final_path(handle, buffer, len(buffer), 0))
    if not 0 < length < len(buffer):
        raise OSError("final handle path unavailable or too long")
    path = buffer.value
    if (
        len(path) < 7
        or path[:4] != "\\\\?\\"
        or not path[4].isascii()
        or not path[4].isalpha()
        or path[5:7] != ":\\"
    ):
        raise OSError("only local DOS-volume final paths are supported")
    return path.rstrip("\\") if len(path) > 7 else path


def _win_root_matches(root: WorkspaceRoot, handle: int) -> bool:
    info = _win_information(handle)
    return (
        bool(int(info.dwFileAttributes) & _FILE_ATTRIBUTE_DIRECTORY)
        and _win_identity(info) == root.identity
        and _win_final_path(handle) == root.final_path
    )


def verify_workspace_root(root: WorkspaceRoot) -> bool:
    """Confirm ``root`` still resolves to the exact captured directory identity."""
    if os.name == "nt":
        handle: int | None = None
        try:
            handle = _win_open_handle(root.final_path, directory=True)
            return _win_root_matches(root, handle)
        except OSError:
            return False
        finally:
            if handle is not None:
                _win_close_handle(handle)
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(root.final_path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            return False
        actual_final = (
            os.path.realpath(f"/proc/self/fd/{fd}")
            if os.path.exists(f"/proc/self/fd/{fd}")
            else os.path.realpath(root.final_path)
        )
        if len(actual_final) > 1:
            actual_final = actual_final.rstrip(os.sep)
        return (
            FileIdentity(int(st.st_dev), int(st.st_ino)) == root.identity
            and actual_final == root.final_path
        )
    except OSError:
        return False
    finally:
        os.close(fd)


def _probe_windows(root: WorkspaceRoot, relative: str) -> tuple[FileObservation | None, str]:
    root_handle: int | None = None
    file_handle: int | None = None
    identity_handle: int | None = None
    try:
        validate_relative_path(relative)
        root_handle = _win_open_handle(root.final_path, directory=True)
        if not _win_root_matches(root, root_handle):
            return None, "workspace root identity changed"
        separator = "" if root.final_path.endswith("\\") else "\\"
        root_prefix = root.final_path + separator
        candidate = os.path.normpath(root_prefix + relative.replace("/", "\\"))
        # Inline CodeQL py/path-injection containment barrier before open.
        if not candidate.startswith(root_prefix) or len(candidate) <= len(root_prefix):
            return None, "handle_verification_failed"
        file_handle = _open_file(candidate)
        kernel32, _ = _ensure_win32()
        get_file_type = cast(Callable[[int], int], kernel32.GetFileType)
        if int(get_file_type(file_handle)) != _FILE_TYPE_DISK:
            return None, "not_disk_file"
        info = _win_information(file_handle)
        attrs = int(info.dwFileAttributes)
        if attrs & _FILE_ATTRIBUTE_DIRECTORY:
            return None, "directory_handle_refused"
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return None, "reparse_handle_refused"
        identity = _win_identity(info)
        final_path = os.path.normpath(_win_final_path(file_handle))
        # Inline CodeQL py/path-injection containment barrier before reopen.
        if (
            identity.volume_serial != root.identity.volume_serial
            or not final_path.startswith(root_prefix)
            or len(final_path) <= len(root_prefix)
        ):
            return None, "handle_verification_failed"
        identity_handle = _win_open_handle(final_path, directory=False, open_reparse=True)
        id_info = _win_information(identity_handle)
        if (
            (int(id_info.dwFileAttributes) & _FILE_ATTRIBUTE_REPARSE_POINT)
            or _win_identity(id_info) != identity
            or os.path.normpath(_win_final_path(identity_handle)) != final_path
            or os.path.normpath(_win_final_path(file_handle)) != final_path
            or not _win_root_matches(root, root_handle)
        ):
            return None, "handle identity mismatch on reopen"
        ticks = (
            int(info.ftLastWriteTime.dwHighDateTime) << 32
        ) | int(info.ftLastWriteTime.dwLowDateTime)
        obs = FileObservation(
            size=(int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow),
            mtime_ns=(ticks - _WINDOWS_EPOCH_TICKS) * 100,
            identity=identity,
        )
        return obs, ""
    except ValueError:
        return None, "invalid relative path"
    except OSError:
        return None, "handle_verification_failed"
    finally:
        for handle in (identity_handle, file_handle, root_handle):
            if handle is not None:
                try:
                    _win_close_handle(handle)
                except OSError:
                    pass


def _probe_posix(root: WorkspaceRoot, relative: str) -> tuple[FileObservation | None, str]:
    root_fd: int | None = None
    file_fd: int | None = None
    identity_fd: int | None = None
    try:
        validate_relative_path(relative)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        root_fd = os.open(root.final_path, dir_flags)
        rst = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(rst.st_mode)
            or FileIdentity(int(rst.st_dev), int(rst.st_ino)) != root.identity
        ):
            return None, "workspace root identity changed"
        root_real = os.path.realpath(root.final_path)
        root_prefix = root_real if root_real.endswith("/") else root_real + "/"
        rel_posix = relative.replace("\\", "/")
        parts = rel_posix.split("/")
        cur = root_real
        for parent_part in parts[:-1]:
            cur = os.path.normpath(os.path.join(cur, parent_part))
            if not cur.startswith(root_prefix) or len(cur) <= len(root_prefix):
                return None, "handle_verification_failed"
            pinfo = os.lstat(cur)
            if stat.S_ISLNK(pinfo.st_mode) or not stat.S_ISDIR(pinfo.st_mode):
                return None, "handle_verification_failed"
        candidate = os.path.normpath(os.path.join(root_real, rel_posix))
        # Inline CodeQL py/path-injection containment barrier before open.
        if not candidate.startswith(root_prefix) or len(candidate) <= len(root_prefix):
            return None, "handle_verification_failed"
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        file_fd = os.open(candidate, open_flags)
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not_regular_file"
        identity = FileIdentity(int(st.st_dev), int(st.st_ino))
        if identity.volume_serial != root.identity.volume_serial:
            return None, "handle_verification_failed"
        proc_fd = f"/proc/self/fd/{file_fd}"
        final_path = os.path.realpath(proc_fd) if os.path.exists(proc_fd) else os.path.realpath(candidate)
        # Inline CodeQL py/path-injection containment barrier before reopen.
        if not final_path.startswith(root_prefix) or len(final_path) <= len(root_prefix):
            return None, "handle_verification_failed"
        identity_fd = os.open(final_path, open_flags)
        ist = os.fstat(identity_fd)
        if (
            not stat.S_ISREG(ist.st_mode)
            or FileIdentity(int(ist.st_dev), int(ist.st_ino)) != identity
        ):
            return None, "handle identity mismatch on reopen"
        rst_after = os.fstat(root_fd)
        if FileIdentity(int(rst_after.st_dev), int(rst_after.st_ino)) != root.identity:
            return None, "workspace root identity changed"
        return FileObservation(
            size=int(st.st_size),
            mtime_ns=int(st.st_mtime_ns),
            identity=identity,
        ), ""
    except ValueError:
        return None, "invalid relative path"
    except OSError:
        return None, "handle_verification_failed"
    finally:
        for fd in (identity_fd, file_fd, root_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def probe_confined_file(
    root: WorkspaceRoot,
    relative: str,
) -> FileObservation | None:
    """Observe a regular file whose opened-handle final path and identity stay inside ``root``."""
    obs, _reason = probe_confined_file_detail(root, relative)
    return obs


def probe_confined_file_detail(
    root: WorkspaceRoot,
    relative: str,
) -> tuple[FileObservation | None, str]:
    """Same as :func:`probe_confined_file`, also returning a failure reason code."""
    if os.name == "nt":
        return _probe_windows(root, relative)
    return _probe_posix(root, relative)


__all__ = [
    "FileIdentity",
    "FileObservation",
    "WorkspaceRoot",
    "probe_confined_file",
    "probe_confined_file_detail",
    "validate_relative_path",
    "verify_workspace_root",
]
