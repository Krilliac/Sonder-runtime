"""``LaunchPlan``: manifest + platform -> an unresolved launch description (design 2026-11-30 section 10.1).

The plan keeps ``argv[0]`` exactly as the manifest wrote it (a toolchain name or a project-relative
``.exe``). Resolving it to an absolute executable is an adapter step (L7); once resolved, the
absolute path is bound into :meth:`LaunchPlan.canonical_json` (an input of ``content_hash``) and
into :func:`approval_digest` (the Play approval, section 10.3).

Pure stdlib; no I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from sonder_runtime.domain.projects.exe_rules import classify_argv0, require_platform
from sonder_runtime.domain.projects.manifest import Command, ProjectManifest

PLAY = "play"
SMOKE = "smoke"
APPROVAL_TAG = "project_play"

_UNC = re.compile(r"\\\\[^\\/?.][^\\/]*\\[^\\/]+")
_DRIVE_ABS = re.compile(r"[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class LaunchPlan:
    """What would be launched, before resolution. Immutable and hashable.

    ``new_console`` is True for ``console`` kind (own console window); ``desktop`` kind runs with
    no console and its output goes to a log. ``timeout_s`` is set for smoke plans only.
    """

    project_name: str
    kind: str
    purpose: str
    argv: tuple[str, ...]
    argv0_kind: str
    built_from_project: bool
    cwd: str
    env: tuple[tuple[str, str], ...] = ()
    new_console: bool = False
    timeout_s: int | None = None

    def canonical_json(self, resolved_exe: str) -> str:
        """Canonical JSON binding the resolved absolute executable (input to ``content_hash``)."""
        if not _is_absolute(resolved_exe):
            raise ValueError("resolved_exe must be an absolute path")
        return json.dumps(
            {
                "argv": list(self.argv),
                "cwd": self.cwd,
                "env": [list(pair) for pair in self.env],
                "exe": resolved_exe,
                "purpose": self.purpose,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )


@dataclass(frozen=True)
class PlanResult:
    plan: LaunchPlan | None
    refusal: str = ""

    @property
    def ok(self) -> bool:
        return self.plan is not None


def _is_absolute(path: str) -> bool:
    """Absolute for a resolved executable: a drive path (either slash), a UNC share or a POSIX ``/..``.

    Not absolute (refused): rooted-without-drive (one leading backslash), drive-relative (``C:foo``)
    and the Win32 device namespaces (``//?/``, ``//./`` in either slash style), consistent with
    ``paths.py``, which refuses leading separators and drive-relative forms.
    """
    if path.startswith("/") and not path.startswith("//"):
        return True
    flat = path.replace("/", "\\")
    if flat.startswith(("\\\\?\\", "\\\\.\\")):
        return False
    if flat.startswith("\\\\"):
        return _UNC.match(flat) is not None
    if flat.startswith("\\"):
        return False
    return _DRIVE_ABS.match(path) is not None


def _refuse(text: str) -> PlanResult:
    return PlanResult(None, text)


def _argv0(cmd: Command, platform: str) -> tuple[str, bool] | str:
    decision = classify_argv0(cmd.cmd[0], platform=platform) if cmd.cmd else None
    if decision is None:
        return "the run command is empty"
    if not decision.ok:
        return decision.reason
    return decision.kind, decision.built_from_project


def build_play_plan(manifest: ProjectManifest, *, platform: str = "windows") -> PlanResult:
    """Launch plan for the user-initiated Play of a console or desktop project."""
    require_platform(platform)
    if manifest.kind == "browser":
        return _refuse(
            "browser projects are played in the web app's sandboxed frame, not launched as a program."
        )
    if manifest.run is None:
        return _refuse(f"{manifest.kind} project '{manifest.name}' has no 'run' command in its manifest.")
    checked = _argv0(manifest.run, platform)
    if isinstance(checked, str):
        return _refuse(checked)
    kind0, built = checked
    return PlanResult(
        LaunchPlan(
            project_name=manifest.name,
            kind=manifest.kind,
            purpose=PLAY,
            argv=manifest.run.cmd,
            argv0_kind=kind0,
            built_from_project=built,
            cwd=manifest.run.cwd,
            new_console=manifest.kind == "console",
        )
    )


def build_smoke_plan(manifest: ProjectManifest, *, platform: str = "windows") -> PlanResult:
    """Launch plan for the offline smoke run: the run command plus ``smoke.args`` and ``smoke.env``."""
    require_platform(platform)
    if manifest.kind == "browser":
        return _refuse("browser projects are smoke-checked in a browser, not as a launched program.")
    if manifest.run is None:
        return _refuse(f"{manifest.kind} project '{manifest.name}' has no 'run' command in its manifest.")
    if manifest.smoke is None:
        return _refuse(f"project '{manifest.name}' has no 'smoke' configuration in its manifest.")
    checked = _argv0(manifest.run, platform)
    if isinstance(checked, str):
        return _refuse(checked)
    kind0, built = checked
    return PlanResult(
        LaunchPlan(
            project_name=manifest.name,
            kind=manifest.kind,
            purpose=SMOKE,
            argv=manifest.run.cmd + manifest.smoke.args,
            argv0_kind=kind0,
            built_from_project=built,
            cwd=manifest.run.cwd,
            env=tuple(sorted(manifest.smoke.env)),
            new_console=False,
            timeout_s=manifest.smoke.timeout_s,
        )
    )


def _field(data: bytes) -> bytes:
    return len(data).to_bytes(8, "big") + data


def _text(value: str) -> bytes:
    return _field(value.encode("utf-8", "surrogatepass"))


def _argv_bytes(argv: Sequence[str]) -> bytes:
    return len(argv).to_bytes(8, "big") + b"".join(_text(a) for a in argv)


def exe_digest(exe: str) -> str:
    return hashlib.sha256(_text(exe)).hexdigest()


def argv_digest(argv: Sequence[str]) -> str:
    return hashlib.sha256(_argv_bytes(argv)).hexdigest()


def approval_digest(*, project_id: str, content_hash: str, exe: str, argv: Sequence[str], cwd: str) -> str:
    """sha256 over length-prefixed ``"project_play" | project_id | content_hash | exe | argv | cwd``.

    Every field is prefixed with its 8-byte big-endian length (argv with its element count, then
    each element length-prefixed), so no two distinct inputs share an encoding.
    """
    payload = (
        _text(APPROVAL_TAG)
        + _text(project_id)
        + _text(content_hash)
        + _text(exe)
        + _argv_bytes(argv)
        + _text(cwd)
    )
    return hashlib.sha256(payload).hexdigest()
