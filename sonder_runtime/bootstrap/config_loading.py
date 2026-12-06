"""Configuration loading helpers for read-only bootstrap checks.

The bootstrap layer owns the intentionally defensive boundary used by health
surfaces: configuration may be unavailable or invalid, and callers that only
need an optional snapshot should receive ``None`` rather than an exception.
The typed configuration loader remains the owner of parsing and validation;
this module owns the bootstrap-facing diagnostic policy around that loader.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, cast

from sonder_runtime.platform import paths
from sonder_runtime.platform.config_files import (
    recorded_config_paths,
    resolve_config_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sonder_runtime.platform.config import SonderConfig

logger = logging.getLogger(__name__)


def _resolved_paths() -> tuple[str | None, str | None]:
    """Return the ``(toml, secrets)`` paths the server itself loaded.

    The server records the paths it resolved (CLI flag, environment, home) once
    at startup; those are authoritative, including "no file".  Before that (a
    standalone doctor run) fall back to ``SONDER_CONFIG``/``SONDER_SECRETS``,
    then to the environment-derived home, never the typed ``[state].home``
    override, which would point at a file the server never loaded.
    """
    recorded = recorded_config_paths()
    if recorded is not None:
        return recorded
    home = paths.environment_home()
    return (
        resolve_config_file(None, "SONDER_CONFIG", "sonder.toml", home),
        resolve_config_file(None, "SONDER_SECRETS", "sonder.env", home),
    )


def _stamp(path: str | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


_cache: tuple[object, tuple[object, ...], SonderConfig] | None = None


def _load(sonder_config: Any) -> SonderConfig:
    """Load the typed config from the resolved files, reusing an unchanged parse.

    The cache key is the loader, both paths with their (mtime, size) and the
    ``SONDER_*`` environment, so editing a file or the environment reloads.
    """
    global _cache
    toml_path, secrets_path = _resolved_paths()
    key: tuple[object, ...] = (
        toml_path,
        _stamp(toml_path),
        secrets_path,
        _stamp(secrets_path),
        tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("SONDER_"))),
    )
    loader = sonder_config.load_config
    cached = _cache
    if cached is not None and cached[0] is loader and cached[1] == key:
        return cached[2]
    cfg = cast("SonderConfig", loader(toml_path, secrets_path=secrets_path))
    _cache = (loader, key, cfg)
    return cfg


def load_config_or_none() -> SonderConfig | None:
    """Return the production configuration when available, otherwise ``None``."""
    logger.debug("load_config_or_none: attempting config load")
    try:
        from sonder_runtime.platform import config as sonder_config
    except Exception as exc:
        logger.error(f"platform config module import failed, falling back to defaults", exc_info=True)
        logger.warning(f"configuration unavailable, falling back to defaults: platform config import failed ({type(exc).__name__})")
        logger.debug(f"load_config_or_none: platform config import failed: {exc}")
        return None
    try:
        cfg = _load(sonder_config)
        logger.debug(f"load_config_or_none: config loaded, profile={getattr(cfg, 'profile', '?')!r}")
        return cfg
    except Exception as exc:
        logger.error(f"configuration load failed, falling back to defaults", exc_info=True)
        logger.warning(f"configuration unavailable, falling back to defaults: config load raised {type(exc).__name__}")
        logger.debug(f"load_config_or_none: config load raised: {exc}")
        return None


def check_config() -> Callable[[], dict[str, str]]:
    """Return a read-only doctor check for the production configuration."""
    logger.debug("check_config: building config check callable")
    try:
        from sonder_runtime.platform import config as sonder_config
        from sonder_runtime.adapters.config_validation import (
            validated_config_check,
        )
    except Exception as exc:
        logger.error(f"config validation imports failed, doctor config check will be skipped", exc_info=True)
        logger.warning(f"config validation check unavailable, doctor will skip: {type(exc).__name__}")
        logger.debug(f"check_config: import failed, returning skipped: {exc}")
        # Python unbinds ``exc`` when the except block exits, so the deferred
        # check must close over the rendered detail rather than the exception.
        detail = "sonder_config unavailable (%s)" % exc
        return lambda: {"status": "skipped", "detail": detail}

    def check() -> dict[str, str]:
        logger.debug("check_config: executing config validation")
        try:
            config = _load(sonder_config)
        except sonder_config.ConfigError as exc:
            logger.error(f"configuration is invalid, doctor check reports failure", exc_info=True)
            logger.warning(f"configuration is invalid: {exc}")
            logger.debug(f"check_config: config invalid: {exc}")
            return {"status": "fail", "detail": "config invalid: %s" % exc}
        except Exception as exc:
            logger.error(f"configuration load failed during doctor check", exc_info=True)
            logger.warning(f"configuration load failed during doctor check: {type(exc).__name__}")
            logger.debug(f"check_config: config load failed: {exc}")
            return {"status": "skipped", "detail": "config load failed (%s)" % exc}
        result = cast(
            "Callable[[SonderConfig], Callable[[], dict[str, str]]]",
            validated_config_check,
        )(config)()
        logger.debug(f"check_config: result status={result.get('status', '?')!r}")
        return result

    return check


__all__ = ["check_config", "load_config_or_none"]
