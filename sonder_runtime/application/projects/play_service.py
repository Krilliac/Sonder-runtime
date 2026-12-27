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
import stat
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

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
)

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_CONTENT_FILE_BYTES = 16 * 1024 * 1024
_MAX_CONTENT_TOTAL_BYTES = 64 * 1024 * 1024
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


def compute_project_content_sha256(project_root: Path) -> str:
    """Compute a deterministic SHA-256 digest over confined regular files in ``project_root``.

    Fails closed on any symlink, NTFS junction/reparse point, hard-linked file
    (``st_nlink != 1``), or byte-cap violation.
    """
    root_real = os.path.realpath(str(project_root))
    root_lstat = os.lstat(str(project_root))
    if _is_link_or_reparse_stat(root_lstat) or not stat.S_ISDIR(root_lstat.st_mode):
        raise PermissionError("refusing unsafe project root directory")
    root_pfx = root_real.rstrip(os.sep) + os.sep
    root_pfx_nc = os.path.normcase(root_pfx)

    entries: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for dname in dirnames:
            dpath = os.path.normpath(os.path.join(dirpath, dname))
            if not dpath.startswith(root_pfx) or not os.path.normcase(dpath).startswith(root_pfx_nc):
                raise PermissionError("directory escapes project root")
            dst = os.lstat(dpath)
            if _is_link_or_reparse_stat(dst) or not stat.S_ISDIR(dst.st_mode):
                raise PermissionError("project contains symlink or junction directory")
        for fname in filenames:
            fpath = os.path.normpath(os.path.join(dirpath, fname))
            if not fpath.startswith(root_pfx) or not os.path.normcase(fpath).startswith(root_pfx_nc):
                raise PermissionError("file escapes project root")
            fst = os.lstat(fpath)
            if _is_link_or_reparse_stat(fst) or not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                raise PermissionError("project contains symlink, junction, or hard-linked file")
            freal = os.path.realpath(fpath)
            if not freal.startswith(root_pfx) or not os.path.normcase(freal).startswith(root_pfx_nc):
                raise PermissionError("file resolves outside project root")
            rel = os.path.relpath(freal, root_real).replace("\\", "/")
            entries.append((rel, freal))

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
        plan_result = build_play_plan(resolved_manifest, platform=platform)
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
        return plan, content_hash, digest, resolved_exe, resolved_cwd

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
        return self._host.launch(
            plan,
            resolved_executable=resolved_exe,
            resolved_cwd=resolved_cwd,
            approval_sha256=actual_approval,
        )


__all__ = [
    "PlayProcessHost",
    "PlayRunOutcome",
    "ProjectPlayService",
    "compute_project_content_sha256",
]
