"""One resolver for the user-global ``sonder.toml`` / ``sonder.env`` locations.

The server resolves these paths once at startup (CLI flag, then environment,
then the per-user home) and records them here, so later in-process readers
(bootstrap tools, doctor) read the very files the server validated instead of
re-deriving a location that may differ once ``[state].home`` is applied.
"""
from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from pathlib import Path

_LOCK = threading.Lock()
_RECORDED: tuple[str | None, str | None] | None = None


def explicit_config_path(
    explicit: str | None, env_name: str, env: Mapping[str, str] | None = None
) -> str | None:
    """Return the CLI/environment path (``~`` expanded), or ``None`` when unset."""
    if explicit:
        return os.path.expanduser(explicit)
    values = os.environ if env is None else env
    configured = values.get(env_name, "").strip()
    return os.path.expanduser(configured) if configured else None


def resolve_config_file(
    explicit: str | None, env_name: str, filename: str, home: Path
) -> str | None:
    """Resolve one config file: explicit path, else ``home/filename`` if present.

    An explicit path is authoritative and returned even when missing so the
    typed loader reports it; the conventional file is optional.
    """
    chosen = explicit_config_path(explicit, env_name)
    if chosen is not None:
        return chosen
    candidate = home / filename
    return str(candidate) if candidate.is_file() else None


def record_config_paths(toml_path: str | None, secrets_path: str | None) -> None:
    """Record the paths the server loaded (``None`` means no file was used)."""
    global _RECORDED
    with _LOCK:
        _RECORDED = (toml_path, secrets_path)


def recorded_config_paths() -> tuple[str | None, str | None] | None:
    """Return the recorded ``(toml, secrets)`` paths, or ``None`` before startup."""
    with _LOCK:
        return _RECORDED


def reset_config_paths() -> None:
    """Forget the recorded paths (tests and re-initialisation)."""
    global _RECORDED
    with _LOCK:
        _RECORDED = None
