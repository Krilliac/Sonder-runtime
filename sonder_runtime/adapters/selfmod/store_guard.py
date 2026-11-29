"""Keep the legacy runtime selfmod ledger off the epoch-2 bridge store."""
from __future__ import annotations

import os
from pathlib import Path


def _same_file(first: Path, second: Path) -> bool:
    # realpath resolves symlinks; normcase folds case on Windows only.
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def resolve(state_root: Path, bridge_store: str) -> Path:
    """Return the legacy ledger path for ``SONDER_SELFMOD_DB``.

    An unset or empty variable selects ``<state_root>/selfmod.db``.  An override that
    resolves to ``bridge_store`` (the SPEC-5 epoch-2 ``<home>/selfmod.db``) is
    refused: the legacy code would otherwise open and write that store's file.
    """
    override = os.environ.get("SONDER_SELFMOD_DB", "").strip()
    legacy_default = state_root / "selfmod.db"
    chosen = Path(override).expanduser() if override else legacy_default
    if override and _same_file(chosen, Path(bridge_store)):
        raise RuntimeError(
            f"SONDER_SELFMOD_DB={chosen} resolves to the epoch-2 bridge selfmod store "
            f"{bridge_store}; the legacy runtime selfmod ledger must not open it. Unset "
            f"SONDER_SELFMOD_DB (legacy default: {legacy_default}) or point it at a different file."
        )
    return chosen
