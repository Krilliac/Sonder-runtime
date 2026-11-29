"""Keep the legacy runtime selfmod ledger off the epoch-2 bridge store.

The legacy ledger lives at ``<state_root>/selfmod.db``.  The SPEC-5 epoch-2
bridge store is ``<default_home>/selfmod.db``.  They differ by default, but
either ``SONDER_SELFMOD_DB`` or ``SONDER_SELFMOD_HOME`` (when the process has
no configured home, ``state_root`` is that variable verbatim) can make the
legacy path land on the bridge file.  Both routes are refused here.

Not covered: an explicit ``run_bridge_migration(home)`` whose ``home`` differs
from ``default_home()`` creates its bridge store somewhere this module cannot
know about.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from sonder_runtime.platform.paths import default_home

_ENV = "SONDER_SELFMOD_DB"


class SelfmodStoreCollision(RuntimeError):
    """The legacy selfmod ledger path resolves to the epoch-2 bridge store."""


def bridge_store_path() -> Path:
    """The epoch-2 bridge store path; never creates directories."""
    return default_home() / "selfmod.db"


def _same_file(first: Path, second: Path) -> bool:
    try:
        if first.exists() and second.exists():
            return os.path.samefile(first, second)  # also catches hard links
    except OSError:
        pass
    # realpath resolves symlinks; normcase folds case on Windows only.
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def resolve(state_root: Path) -> Path:
    """Return the legacy ledger path, refusing the bridge store's file."""
    override = os.environ.get(_ENV, "").strip()
    chosen = Path(override).expanduser() if override else state_root / "selfmod.db"
    bridge = bridge_store_path()
    if _same_file(chosen, bridge):
        source = f"{_ENV}={override}" if override else f"SONDER_SELFMOD_HOME={state_root}"
        raise SelfmodStoreCollision(
            f"{source} makes the legacy runtime selfmod ledger {chosen} the same file as the "
            f"epoch-2 bridge selfmod store {bridge}; refusing to open it. Unset {_ENV}, and "
            f"point SONDER_SELFMOD_HOME (legacy default: <home>/selfmod) at a directory other "
            f"than the state home."
        )
    return chosen


def refused_status(database_path: Callable[[], Path], backups_root: Callable[[], Path]) -> dict[str, Any] | None:
    """A status mapping reporting the refusal, or ``None`` when the path is fine."""
    try:
        database_path()
    except SelfmodStoreCollision as exc:
        return {
            "enabled": False, "mode": "unavailable", "retention_days": 0, "retention_bytes": 0,
            "database": "", "database_refused": str(exc), "backup_root": str(backups_root()),
            "active": 0, "deployed": 0, "rollback_points": 0, "total_runs": 0,
            "runs_shown": 0, "runs": [],
        }
    return None
