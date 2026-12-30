"""Scoped Play application action wrapping ``domain.projects.play_plan.build_play_plan``.

Resolves an authorized project inside its canonical root using explicit inline
``startswith`` confinement barriers (for both POSIX and Windows case-folded
paths), rejects symlinks, NTFS junctions/reparse points, and hard links
(``st_nlink != 1``), validates manifest and bounded on-disk content SHA-256,
resolves allowlisted toolchains strictly from filtered ``PATH`` entries (never
via CWD), binds ``(executable, argv, cwd, content_hash)`` to an approval
digest checked with ``hmac.compare_digest``, and submits only approved plans
to an injected process-host port.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Protocol

from sonder_runtime.domain.projects.exe_rules import (
    TOOLCHAIN_ALLOWLIST,
    filter_path_entries,
    search_candidate_names,
)
from sonder_runtime.domain.projects.manifest import ProjectManifest, parse_manifest
from sonder_runtime.domain.projects.play_plan import (
    LaunchPlan,
    approval_digest,
    build_play_plan,
    build_smoke_plan,
)

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_CONTENT_FILE_BYTES = 16 * 1024 * 1024
_MAX_CONTENT_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_CONTENT_FILES = 1024
_MAX_CONTENT_DIRS = 256
_MAX_CONTENT_DEPTH = 16
_MAX_MANIFEST_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class PlayRunOutcome:
    """Bounded outcome returned by a play process host."""

    ok: bool
    status: str
    exit_code: int | None = None
    reason: str = ""
    approval_sha256: str = ""


class PlayProcessHost(Protocol):
    """Port for executing an explicitly approved console/desktop launch plan."""

    def launch(
        self,
        plan: LaunchPlan,
        *,
        resolved_executable: str,
        resolved_cwd: str,
        approval_sha256: str,
    ) -> PlayRunOutcome: ...


def _is_link_or_reparse_stat(st: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(st.st_mode)
        or (getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
    )


def _check_no_link_chain(root_real: str, rel_parts: Sequence[str], *, label: str) -> None:
    """Walk each component under ``root_real`` rejecting symlinks/junctions/reparse points."""
    root_pfx = root_real.rstrip(os.sep) + os.sep
    root_pfx_nc = os.path.normcase(root_pfx)
    current = root_real
    for part in rel_parts:
        if not part or part in (".", "..") or "\\" in part or "/" in part or ":" in part:
            raise PermissionError(f"invalid {label} component")
        current = os.path.normpath(os.path.join(current, part))
        if not current.startswith(root_pfx) or not os.path.normcase(current).startswith(root_pfx_nc):
            raise PermissionError(f"{label} escapes allowed root")
        st = os.lstat(current)
        if _is_link_or_reparse_stat(st):
            raise PermissionError(f"refusing symlink or junction in {label}")


def _open_confined_regular_read(path_real: str, root_real: str, *, max_bytes: int, label: str) -> tuple[int, os.stat_result]:
    """Open a regular single-link file confined strictly under ``root_real``."""
    root_pfx = root_real.rstrip(os.sep) + os.sep
    if not path_real.startswith(root_pfx) or not os.path.normcase(path_real).startswith(os.path.normcase(root_pfx)):
        raise PermissionError(f"{label} escapes allowed root")
    linfo = os.lstat(path_real)
    if _is_link_or_reparse_stat(linfo) or not stat.S_ISREG(linfo.st_mode) or linfo.st_nlink != 1:
        raise PermissionError(f"refusing unsafe or hard-linked {label}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path_real, flags)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or (st.st_dev, st.st_ino) != (linfo.st_dev, linfo.st_ino)
        ):
            raise PermissionError(f"{label} changed identity or link count")
        if st.st_size > max_bytes:
            raise ValueError(f"{label} exceeds byte cap")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def compute_project_content_sha256(
    project_root: Path,
    *,
    max_files: int = _MAX_CONTENT_FILES,
    max_dirs: int = _MAX_CONTENT_DIRS,
    max_depth: int = _MAX_CONTENT_DEPTH,
) -> str:
    """Compute a deterministic SHA-256 digest over confined regular files in ``project_root``.

    Fails closed on any symlink, NTFS junction/reparse point, hard-linked file
    (``st_nlink != 1``), entry-count/depth ceiling, or byte-cap violation.
    """
    if (
        type(max_files) is not int or max_files < 1
        or type(max_dirs) is not int or max_dirs < 1
        or type(max_depth) is not int or max_depth < 0
    ):
        raise ValueError("content inventory bounds must be valid integers")
    root_real = os.path.realpath(str(project_root))
    root_lstat = os.lstat(str(project_root))
    if _is_link_or_reparse_stat(root_lstat) or not stat.S_ISDIR(root_lstat.st_mode):
        raise PermissionError("refusing unsafe project root directory")
    root_pfx = root_real.rstrip(os.sep) + os.sep
    root_pfx_nc = os.path.normcase(root_pfx)

    entries: list[tuple[str, str]] = []
    seen_dirs = 0
    stack: list[tuple[str, int]] = [(root_real, 0)]
    while stack:
        dirpath, depth = stack.pop()
        child_dirs: list[tuple[str, str]] = []
        with os.scandir(dirpath) as it:
            for item in it:
                dpath = os.path.normpath(item.path)
                if not dpath.startswith(root_pfx) or not os.path.normcase(dpath).startswith(root_pfx_nc):
                    raise PermissionError("entry escapes project root")
                st = os.lstat(dpath)
                if _is_link_or_reparse_stat(st):
                    raise PermissionError("project contains symlink or junction entry")
                if stat.S_ISDIR(st.st_mode):
                    seen_dirs += 1
                    if seen_dirs > max_dirs:
                        raise ValueError("project directory count exceeds ceiling")
                    if depth + 1 > max_depth:
                        raise ValueError("project directory depth exceeds ceiling")
                    dreal = os.path.realpath(dpath)
                    if not dreal.startswith(root_pfx) or not os.path.normcase(dreal).startswith(root_pfx_nc):
                        raise PermissionError("directory resolves outside project root")
                    child_dirs.append((item.name, dreal))
                elif stat.S_ISREG(st.st_mode):
                    if st.st_nlink != 1:
                        raise PermissionError("project contains symlink, junction, or hard-linked file")
                    if len(entries) >= max_files:
                        raise ValueError("project file count exceeds ceiling")
                    freal = os.path.realpath(dpath)
                    if not freal.startswith(root_pfx) or not os.path.normcase(freal).startswith(root_pfx_nc):
                        raise PermissionError("file resolves outside project root")
                    rel = os.path.relpath(freal, root_real).replace("\\", "/")
                    entries.append((rel, freal))
                else:
                    raise PermissionError("project contains unsupported special file")
        for _, dreal in sorted(child_dirs, key=lambda pair: pair[0], reverse=True):
            stack.append((dreal, depth + 1))

    digest = hashlib.sha256()
    total_bytes = 0
    for rel, freal in sorted(entries, key=lambda pair: pair[0]):
        digest.update(rel.encode("utf-8") + b"\0")
        fd, st = _open_confined_regular_read(
            freal, root_real, max_bytes=_MAX_CONTENT_FILE_BYTES, label="project file"
        )
        file_len = 0
        try:
            if total_bytes + st.st_size > _MAX_CONTENT_TOTAL_BYTES:
                raise ValueError("project content exceeds total byte cap")
            digest.update(int(st.st_size).to_bytes(8, "big"))
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                file_len += len(chunk)
                total_bytes += len(chunk)
                if file_len > _MAX_CONTENT_FILE_BYTES or total_bytes > _MAX_CONTENT_TOTAL_BYTES:
                    raise ValueError("project content exceeds byte cap")
                digest.update(chunk)
        finally:
            os.close(fd)
        if file_len != st.st_size:
            raise PermissionError("project file size changed during hashing")
    return digest.hexdigest()


@contextmanager
def _pinned_executable_handle(path: str) -> Iterator[tuple[int, str, tuple[int, int, int]]]:
    """Open executable with share-mode excluding WRITE/DELETE (Windows) or O_NOFOLLOW (POSIX)."""
    if os.name == "nt":
        import ctypes
        import msvcrt

        win_dll = getattr(ctypes, "WinDLL", None)
        if not callable(win_dll):
            raise PermissionError("ctypes.WinDLL unavailable")
        k32 = win_dll("kernel32", use_last_error=True)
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
        k32.GetFinalPathNameByHandleW.argtypes = (
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        )
        k32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        k32.CloseHandle.argtypes = (ctypes.c_void_p,)
        k32.CloseHandle.restype = ctypes.c_int
        invalid = ctypes.c_void_p(-1).value
        # GENERIC_READ (0x80000000), FILE_SHARE_READ (0x1 — blocks WRITE/DELETE),
        # OPEN_EXISTING (3), FILE_FLAG_OPEN_REPARSE_POINT (0x200000) | FILE_ATTRIBUTE_NORMAL (0x80)
        handle = k32.CreateFileW(path, 0x80000000, 0x00000001, None, 3, 0x00200080, None)
        if not handle or handle == invalid:
            raise PermissionError("cannot pin executable handle")
        final_buf = ctypes.create_unicode_buffer(1024)
        final_n = int(k32.GetFinalPathNameByHandleW(handle, final_buf, len(final_buf), 0))
        if final_n <= 0 or final_n >= len(final_buf):
            k32.CloseHandle(handle)
            raise PermissionError("cannot resolve pinned executable final path")
        final_path = final_buf.value
        if final_path.startswith("\\\\?\\UNC\\"):
            final_path = "\\\\" + final_path[8:]
        elif final_path.startswith("\\\\?\\"):
            final_path = final_path[4:]
        if os.path.normcase(os.path.normpath(final_path)) != os.path.normcase(os.path.normpath(os.path.realpath(path))):
            k32.CloseHandle(handle)
            raise PermissionError("executable final path changed or traverses a reparse point")
        try:
            open_osf = getattr(msvcrt, "open_osfhandle", None)
            if not callable(open_osf):
                raise OSError("msvcrt.open_osfhandle unavailable")
            fd = int(open_osf(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0)))
        except OSError:
            k32.CloseHandle(handle)
            raise PermissionError("cannot bind pinned executable handle") from None
    else:
        linfo = os.lstat(path)
        if _is_link_or_reparse_stat(linfo) or not stat.S_ISREG(linfo.st_mode) or linfo.st_nlink != 1:
            raise PermissionError("refusing unsafe executable")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if _is_link_or_reparse_stat(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise PermissionError("executable must be a single-link regular file")
        os.lseek(fd, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
        yield fd, digest.hexdigest(), (int(st.st_dev), int(st.st_ino), int(total))
    finally:
        os.close(fd)


_SAFE_SNAP_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,12}\Z")


def _snapshot_from_fd(fd: int, suffix: str, expected_sha256: str) -> tuple[str, str]:
    """Copy pinned executable bytes into an immutable private snapshot directory."""
    if suffix != "" and _SAFE_SNAP_SUFFIX.fullmatch(suffix) is None:
        raise PermissionError("refusing unsafe executable suffix")
    snap_dir = tempfile.mkdtemp(prefix="sonder-play-snap-")
    try:
        snap_dir_real = os.path.realpath(snap_dir)
        snap_pfx = snap_dir_real.rstrip(os.sep) + os.sep
        snap_path = os.path.normpath(os.path.join(snap_dir_real, f"entry{suffix}"))
        if not snap_path.startswith(snap_pfx) or not os.path.normcase(snap_path).startswith(os.path.normcase(snap_pfx)):
            raise PermissionError("snapshot path escapes root")
        os.lseek(fd, 0, os.SEEK_SET)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        out_fd = os.open(snap_path, flags, 0o500)
        digest = hashlib.sha256()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                digest.update(chunk)
                view = memoryview(chunk)
                written = 0
                while written < len(chunk):
                    n = os.write(out_fd, view[written:])
                    if n <= 0:
                        raise OSError("short write")
                    written += n
        finally:
            os.close(out_fd)
        if digest.hexdigest() != expected_sha256:
            raise PermissionError("executable snapshot digest mismatch")
        if os.name != "nt":
            os.chmod(snap_path, 0o500)
        return snap_dir_real, snap_path
    except BaseException:
        shutil.rmtree(snap_dir, ignore_errors=True)
        raise


class ProjectPlayService:
    """Application service for safe, approval-bound project Play execution."""

    def __init__(
        self,
        allowed_root: Path,
        host: PlayProcessHost,
        *,
        path_entries: Iterable[str] | None = None,
        excluded_prefixes: Iterable[str] | None = None,
    ) -> None:
        self._allowed_root_real = os.path.realpath(str(allowed_root))
        self._allowed_root_pfx = self._allowed_root_real.rstrip(os.sep) + os.sep
        self._allowed_root_pfx_nc = os.path.normcase(self._allowed_root_pfx)
        self._host = host
        self._path_entries = tuple(path_entries) if path_entries is not None else None
        self._excluded_prefixes = (
            tuple(excluded_prefixes)
            if excluded_prefixes is not None
            else (sys.prefix, sys.exec_prefix)
        )

    def _resolve_project_dir(self, project_rel: str) -> str:
        if not isinstance(project_rel, str) or not project_rel or "\\" in project_rel or ":" in project_rel:
            raise PermissionError("invalid project scope path")
        if project_rel.startswith("/") or project_rel == ".":
            raise PermissionError("project path escapes allowed root")
        parts = [p for p in project_rel.split("/")]
        if any(p in ("", ".", "..") for p in parts):
            raise PermissionError("project path escapes allowed root")
        cand_norm = os.path.normpath(os.path.join(self._allowed_root_real, *parts))
        if (
            not cand_norm.startswith(self._allowed_root_pfx)
            or not os.path.normcase(cand_norm).startswith(self._allowed_root_pfx_nc)
        ):
            raise PermissionError("project path escapes allowed root")
        _check_no_link_chain(self._allowed_root_real, parts, label="project path")
        proj_real = os.path.realpath(cand_norm)
        if (
            not proj_real.startswith(self._allowed_root_pfx)
            or not os.path.normcase(proj_real).startswith(self._allowed_root_pfx_nc)
        ):
            raise PermissionError("project path escapes allowed root")
        if not os.path.isdir(proj_real):
            raise FileNotFoundError("project directory not found")
        return proj_real

    def _resolve_cwd(self, proj_real: str, rel_cwd: str) -> str:
        if not rel_cwd:
            return proj_real
        if "\\" in rel_cwd or ":" in rel_cwd or rel_cwd.startswith("/"):
            raise PermissionError("invalid project working directory")
        parts = rel_cwd.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise PermissionError("project working directory escapes project root")
        proj_pfx = proj_real.rstrip(os.sep) + os.sep
        proj_pfx_nc = os.path.normcase(proj_pfx)
        cwd_norm = os.path.normpath(os.path.join(proj_real, *parts))
        if cwd_norm != proj_real and (
            not cwd_norm.startswith(proj_pfx)
            or not os.path.normcase(cwd_norm).startswith(proj_pfx_nc)
        ):
            raise PermissionError("project working directory escapes project root")
        _check_no_link_chain(proj_real, parts, label="working directory")
        cwd_real = os.path.realpath(cwd_norm)
        if cwd_real != proj_real and (
            not cwd_real.startswith(proj_pfx)
            or not os.path.normcase(cwd_real).startswith(proj_pfx_nc)
        ):
            raise PermissionError("project working directory escapes project root")
        if not os.path.isdir(cwd_real):
            raise FileNotFoundError("project working directory not found")
        return cwd_real

    def _resolve_executable(self, proj_real: str, plan: LaunchPlan, *, platform: str) -> str:
        argv0 = plan.argv[0]
        if plan.built_from_project:
            if "\\" in argv0 or ":" in argv0 or argv0.startswith("/"):
                raise PermissionError("invalid project executable path")
            parts = argv0.split("/")
            if any(p in ("", ".", "..") for p in parts):
                raise PermissionError("executable escapes project root")
            proj_pfx = proj_real.rstrip(os.sep) + os.sep
            proj_pfx_nc = os.path.normcase(proj_pfx)
            exe_norm = os.path.normpath(os.path.join(proj_real, *parts))
            if not exe_norm.startswith(proj_pfx) or not os.path.normcase(exe_norm).startswith(proj_pfx_nc):
                raise PermissionError("executable escapes project root")
            _check_no_link_chain(proj_real, parts, label="executable")
            exe_real = os.path.realpath(exe_norm)
            if not exe_real.startswith(proj_pfx) or not os.path.normcase(exe_real).startswith(proj_pfx_nc):
                raise PermissionError("executable escapes project root")
            fd, _st = _open_confined_regular_read(
                exe_real, proj_real, max_bytes=_MAX_CONTENT_FILE_BYTES * 8, label="executable"
            )
            os.close(fd)
            return exe_real

        # Toolchain binary: NEVER resolve against CWD; enforce allowlist + filtered PATH.
        if argv0 not in TOOLCHAIN_ALLOWLIST:
            raise PermissionError(f"toolchain '{argv0}' is not allowlisted")
        raw_entries = self._path_entries if self._path_entries is not None else ()
        real_entries: list[str] = []
        for entry in raw_entries:
            if entry and os.path.isabs(entry):
                try:
                    resolved_entry = os.path.realpath(entry)
                except OSError:
                    continue
                real_entries.append(resolved_entry)
        safe_dirs = filter_path_entries(
            real_entries,
            project_root=proj_real,
            runtime_cwd=os.path.realpath(os.getcwd()),
            excluded_prefixes=[os.path.realpath(p) for p in self._excluded_prefixes if p],
            platform=platform,
        )
        candidates = search_candidate_names(argv0, platform)
        for directory in safe_dirs:
            dir_real = os.path.realpath(directory)
            dir_pfx = dir_real.rstrip(os.sep) + os.sep
            dir_pfx_nc = os.path.normcase(dir_pfx)
            for cname in candidates:
                cand_norm = os.path.normpath(os.path.join(dir_real, cname))
                if not cand_norm.startswith(dir_pfx) or not os.path.normcase(cand_norm).startswith(dir_pfx_nc):
                    continue
                try:
                    st = os.lstat(cand_norm)
                except OSError:
                    continue
                if _is_link_or_reparse_stat(st) or not stat.S_ISREG(st.st_mode):
                    continue
                cand_real = os.path.realpath(cand_norm)
                if not cand_real.startswith(dir_pfx) or not os.path.normcase(cand_real).startswith(dir_pfx_nc):
                    continue
                return cand_real
        raise FileNotFoundError(f"allowlisted toolchain '{argv0}' not found on safe PATH")

    def _prepare_resolved(
        self,
        *,
        project_id: str,
        project_rel: str,
        manifest: ProjectManifest | None = None,
        platform: str = "windows",
        smoke: bool = False,
    ) -> tuple[LaunchPlan, str, str, str, str]:
        proj_real = self._resolve_project_dir(project_rel)
        resolved_manifest = manifest
        if resolved_manifest is None:
            proj_pfx = proj_real.rstrip(os.sep) + os.sep
            manifest_norm = os.path.normpath(os.path.join(proj_real, "sonder-project.json"))
            if (
                not manifest_norm.startswith(proj_pfx)
                or not os.path.normcase(manifest_norm).startswith(os.path.normcase(proj_pfx))
            ):
                raise PermissionError("manifest escapes project root")
            _check_no_link_chain(proj_real, ("sonder-project.json",), label="manifest")
            manifest_real = os.path.realpath(manifest_norm)
            if (
                not manifest_real.startswith(proj_pfx)
                or not os.path.normcase(manifest_real).startswith(os.path.normcase(proj_pfx))
            ):
                raise PermissionError("manifest escapes project root")
            fd, st = _open_confined_regular_read(
                manifest_real, proj_real, max_bytes=_MAX_MANIFEST_BYTES, label="manifest"
            )
            try:
                raw_bytes = os.read(fd, int(st.st_size) + 1)
            finally:
                os.close(fd)
            parsed = parse_manifest(raw_bytes.decode("utf-8"), platform=platform)
            if parsed.manifest is None:
                reasons = "; ".join(issue.reason for issue in parsed.errors[:4])
                raise ValueError(f"invalid project manifest: {reasons}")
            resolved_manifest = parsed.manifest
        plan_result = (
            build_smoke_plan(resolved_manifest, platform=platform)
            if smoke else build_play_plan(resolved_manifest, platform=platform)
        )
        if not plan_result.ok or plan_result.plan is None:
            raise ValueError(plan_result.refusal or "project play plan refused")
        plan = plan_result.plan
        content_hash = compute_project_content_sha256(Path(proj_real))
        resolved_exe = self._resolve_executable(proj_real, plan, platform=platform)
        resolved_cwd = self._resolve_cwd(proj_real, plan.cwd)
        digest = approval_digest(
            project_id=project_id,
            content_hash=content_hash,
            exe=resolved_exe,
            argv=plan.argv,
            cwd=resolved_cwd,
        )
        if smoke:
            # The base digest binds project, content, executable, full argv and
            # resolved cwd. Canonical plan JSON adds purpose, relative cwd and
            # sorted environment, but omits the smoke timeout.
            payload = f"project_smoke\0{digest}\0{plan.timeout_s}\0{plan.canonical_json(resolved_exe)}"
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return plan, content_hash, digest, resolved_exe, resolved_cwd

    def prepare_smoke_approval_digest(
        self,
        *,
        project_id: str,
        project_rel: str,
        manifest: ProjectManifest | None = None,
        platform: str = "windows",
    ) -> tuple[LaunchPlan, str, str]:
        """Prepare an offline smoke approval only. It cannot authorize ordinary Play."""
        plan, content_hash, digest, _exe, _cwd = self._prepare_resolved(
            project_id=project_id, project_rel=project_rel, manifest=manifest,
            platform=platform, smoke=True,
        )
        return plan, content_hash, digest

    def prepare_approval_digest(
        self,
        *,
        project_id: str,
        project_rel: str,
        manifest: ProjectManifest | None = None,
        platform: str = "windows",
    ) -> tuple[LaunchPlan, str, str]:
        """Build a play plan and return ``(plan, content_sha256, approval_sha256)``."""
        plan, content_hash, digest, _exe, _cwd = self._prepare_resolved(
            project_id=project_id,
            project_rel=project_rel,
            manifest=manifest,
            platform=platform,
        )
        return plan, content_hash, digest

    def launch_approved(
        self,
        *,
        project_id: str,
        project_rel: str,
        expected_approval_digest: str,
        expected_content_sha256: str,
        manifest: ProjectManifest | None = None,
        platform: str = "windows",
        extra_args_rejected: Sequence[str] = (),
    ) -> PlayRunOutcome:
        """Verify content & approval digests before submitting a console/desktop play plan."""
        if extra_args_rejected:
            return PlayRunOutcome(False, "refused", reason="extra launch arguments are not allowed")
        try:
            plan, actual_content_hash, actual_approval, resolved_exe, resolved_cwd = (
                self._prepare_resolved(
                    project_id=project_id,
                    project_rel=project_rel,
                    manifest=manifest,
                    platform=platform,
                )
            )
        except (PermissionError, FileNotFoundError, ValueError) as exc:
            return PlayRunOutcome(False, "refused", reason=str(exc))
        if not hmac.compare_digest(actual_content_hash, expected_content_sha256):
            return PlayRunOutcome(
                False,
                "stale_content",
                reason="project content digest changed since approval",
            )
        if not hmac.compare_digest(actual_approval, expected_approval_digest):
            return PlayRunOutcome(
                False,
                "approval_mismatch",
                reason="approval digest does not match launch plan",
            )
        snap_dir: str | None = None
        try:
            # Verify junction-free cwd containment and pin executable handle through launch.
            cwd_real = os.path.realpath(resolved_cwd)
            if (
                not cwd_real.startswith(self._allowed_root_pfx)
                or not os.path.normcase(cwd_real).startswith(self._allowed_root_pfx_nc)
            ):
                return PlayRunOutcome(False, "stale_content", reason="project cwd changed before launch")
            cwd_st = os.lstat(cwd_real)
            if _is_link_or_reparse_stat(cwd_st) or not stat.S_ISDIR(cwd_st.st_mode):
                return PlayRunOutcome(False, "stale_content", reason="project cwd became unsafe before launch")
            with _pinned_executable_handle(resolved_exe) as (exe_fd, exe_sha256, exe_ident):
                exe_real = os.path.realpath(resolved_exe)
                if os.path.normcase(exe_real) != os.path.normcase(os.path.normpath(resolved_exe)):
                    return PlayRunOutcome(False, "stale_content", reason="executable path changed before launch")
                in_project = (
                    exe_real.startswith(self._allowed_root_pfx)
                    and os.path.normcase(exe_real).startswith(self._allowed_root_pfx_nc)
                )
                launch_exe = resolved_exe
                if in_project:
                    suffix = os.path.splitext(exe_real)[1]
                    snap_dir, launch_exe = _snapshot_from_fd(exe_fd, suffix, exe_sha256)
                # Final re-verification right at the host launch entry boundary.
                post_content_hash = compute_project_content_sha256(Path(cwd_real))
                if not hmac.compare_digest(post_content_hash, expected_content_sha256):
                    return PlayRunOutcome(
                        False,
                        "stale_content",
                        reason="project content changed at launch boundary",
                    )
                post_st = os.lstat(resolved_exe)
                if (
                    _is_link_or_reparse_stat(post_st)
                    or not stat.S_ISREG(post_st.st_mode)
                    or post_st.st_nlink != 1
                    or (int(post_st.st_dev), int(post_st.st_ino), int(post_st.st_size)) != exe_ident
                ):
                    return PlayRunOutcome(
                        False,
                        "stale_content",
                        reason="executable identity changed at launch boundary",
                    )
                return self._host.launch(
                    plan,
                    resolved_executable=launch_exe,
                    resolved_cwd=cwd_real,
                    approval_sha256=actual_approval,
                )
        except (PermissionError, FileNotFoundError, OSError, ValueError) as exc:
            return PlayRunOutcome(
                False,
                "stale_content",
                reason=f"launch verification failed: {exc.__class__.__name__}",
            )
        finally:
            if snap_dir is not None:
                shutil.rmtree(snap_dir, ignore_errors=True)


__all__ = [
    "PlayProcessHost",
    "PlayRunOutcome",
    "ProjectPlayService",
    "compute_project_content_sha256",
]
