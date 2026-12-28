"""Bounded host adapter producing validated P5.2 :class:`WorkspaceSignal` values.

Runs read-only ``git -c core.fsmonitor=false status --porcelain=v1 -z -b --no-renames``
strictly outside any prediction service lock, with stripped ``GIT_*`` environment
variables, ``GIT_CEILING_DIRECTORIES``, closed stdin, strict timeout, and
bounded stdout length. Never logs or returns raw Git output or unredacted
secrets; fails closed to :data:`EMPTY` on any error.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from sonder_runtime.domain.p5_2_workspace_predictor import (
    EMPTY,
    MAX_GIT_STATUS_BYTES,
    WorkspaceSignal,
)
from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread

STATUS_TIMEOUT_SECONDS = 5.0
_LOCALE_VARIABLES = ("LANG", "LANGUAGE")
_STATUS_ARGS = (
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "status",
    "--porcelain=v1",
    "-z",
    "-b",
    "--no-renames",
)


def _clean_git_env(ceiling_dir: str) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("GIT_", "LC_"))
        and name.upper() not in _LOCALE_VARIABLES
    }
    env.update(
        {
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CEILING_DIRECTORIES": ceiling_dir,
        }
    )
    return env


def _read_bounded_stdout(
    proc: subprocess.Popen[bytes],
    max_bytes: int,
    timeout: float,
) -> bytes | None:
    """Read at most ``max_bytes + 1`` from ``proc.stdout`` within ``timeout`` seconds."""
    stdout = proc.stdout
    if stdout is None:
        return None
    chunks: list[bytes] = []
    overflow = False

    def _drain() -> None:
        nonlocal overflow
        total = 0
        try:
            while True:
                chunk = stdout.read(min(8192, (max_bytes + 1) - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    overflow = True
                    break
                chunks.append(chunk)
        except OSError:
            overflow = True

    reader = owned_runtime_thread(target=_drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    reader.join(timeout=max(0.0, deadline - time.monotonic()))
    if reader.is_alive() or overflow:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None
    remaining = max(0.0, deadline - time.monotonic())
    try:
        rc = proc.wait(timeout=remaining)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None
    if rc != 0:
        return None
    return b"".join(chunks)


def collect_workspace_signal(
    workspace_root: Path | str,
    *,
    allowed_root: Path | str,
    failure: str | None = None,
    runner: str | None = None,
    redactor: Callable[[str], str] | None = None,
    timeout_seconds: float = STATUS_TIMEOUT_SECONDS,
) -> WorkspaceSignal:
    """Collect a bounded, validated :class:`WorkspaceSignal` for a workspace directory.

    Call strictly outside ``NextPromptService._planner_lock``. ``allowed_root``
    is required so workspace discovery stays strictly confined. Returns
    :data:`EMPTY` on any missing binary, timeout, non-finite timeout, non-zero
    exit, oversized output, parse failure, redactor mismatch, or confinement refusal.
    """
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
    ):
        return EMPTY
    timeout = max(0.1, min(30.0, float(timeout_seconds)))
    git_bin = shutil.which("git")
    if not git_bin:
        return EMPTY
    try:
        real_root = os.path.normcase(os.path.realpath(str(allowed_root)))
        root_pfx = real_root.rstrip(os.sep) + os.sep
        real_ws = os.path.normcase(os.path.realpath(str(workspace_root)))
        if real_ws != real_root and not real_ws.startswith(root_pfx):
            return EMPTY
        if not os.path.isdir(real_ws):
            return EMPTY
    except OSError:
        return EMPTY
    try:
        real_root = os.path.normcase(os.path.realpath(str(allowed_root)))
        root_pfx = real_root.rstrip(os.sep) + os.sep
        real_ws = os.path.normcase(os.path.realpath(str(workspace_root)))
        if real_ws != real_root and not real_ws.startswith(root_pfx):
            return EMPTY
        proc = subprocess.Popen(
            [git_bin, *_STATUS_ARGS],
            cwd=real_ws,
            env=_clean_git_env(real_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        return EMPTY
    try:
        raw = _read_bounded_stdout(proc, MAX_GIT_STATUS_BYTES, timeout)
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    if not raw or len(raw) > MAX_GIT_STATUS_BYTES:
        return EMPTY
    try:
        signal = WorkspaceSignal.from_git_porcelain_z(
            raw,
            failure=failure,
            runner=runner,
        )
    except ValueError:
        return EMPTY
    if redactor is not None:
        fields = (*signal.dirty, *(x for x in (signal.failure, signal.branch) if x))
        try:
            for item in fields:
                if redactor(item) != item:
                    return EMPTY
        except Exception:  # noqa: BLE001 - fail closed on redactor errors
            return EMPTY
    return signal


__all__ = ["STATUS_TIMEOUT_SECONDS", "collect_workspace_signal"]
