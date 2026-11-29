"""Find an external SDK tool (flutter, dart) that actually runs on this host.

``shutil.which`` is not enough under WSL: the Windows PATH is appended by
interop, so ``which("flutter")`` can return ``/mnt/c/.../flutter/bin/flutter``,
a Windows checkout whose CRLF bash scripts fail with ``$'\\r': command not
found``.  A test that needs the tool should skip when no runnable one exists,
not fail on the host's PATH layout.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys

_WINDOWS_DRIVE_MOUNT = re.compile(r"^/mnt/[A-Za-z](/|$)")


def _is_wsl() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    return bool(os.environ.get("WSL_DISTRO_NAME")) or "microsoft" in platform.release().lower()


def _search_path() -> str | None:
    """PATH without WSL's Windows drive mounts (``None`` keeps the default PATH)."""
    if not _is_wsl():
        return None
    entries = os.environ.get("PATH", "").split(os.pathsep)
    return os.pathsep.join(entry for entry in entries if not _WINDOWS_DRIVE_MOUNT.match(entry))


def runnable_tool(name: str, *candidates: str, timeout: float = 120) -> tuple[str | None, str]:
    """Return ``(path, "")`` for a ``name`` whose ``--version`` exits 0, else ``(None, reason)``.

    ``candidates`` are extra paths tried after the PATH lookup (for example
    ``$FLUTTER_ROOT/bin/flutter``).  Under WSL, Windows drive mounts are
    neither searched nor accepted as candidates.
    """
    found = shutil.which(name, path=_search_path())
    tried = [found] if found else []
    tried += [c for c in candidates if c and os.path.isfile(c)]
    if _is_wsl():
        tried = [c for c in tried if not _WINDOWS_DRIVE_MOUNT.match(c)]
    if not tried:
        note = " (Windows /mnt paths ignored under WSL)" if _is_wsl() else ""
        return None, f"{name} is not on PATH{note}"
    reasons = []
    for path in tried:
        try:
            probe = subprocess.run(
                [path, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, check=False,
                env={**os.environ, "CI": "true"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            reasons.append(f"{path} --version: {exc}")
            continue
        if probe.returncode == 0:
            return path, ""
        tail = (probe.stderr or probe.stdout or "").strip().splitlines()[-1:] or [""]
        reasons.append(f"{path} --version exited {probe.returncode}: {tail[0][:200]}")
    return None, f"no runnable {name}: {'; '.join(reasons)}"
