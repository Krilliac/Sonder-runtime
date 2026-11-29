"""Point-of-action consent gates for the ``[features]`` switches.

``sonder_runtime.__main__`` projects ``[features].training``, ``.npu`` and
``.source_modification`` into ``SONDER_TRAINING``, ``SONDER_NPU`` and
``SONDER_SOURCE_MODIFICATION`` once at startup. Gated entry points call
:func:`require` (or :func:`refusal`) at the moment of action, so the answer
always reflects the environment the process is running under.

A variable that is absent falls back to ``[features]`` in the same
``sonder.toml`` the server would load (``SONDER_CONFIG``, else
``<state home>/sonder.toml``). That covers the entry points that never run
``sonder_runtime.__main__`` (``scripts/selfmod_forever.py``,
``scripts/nightly_*.py``, ``runtime/adaptive_training.py``). With no variable
and no file the feature is allowed, which keeps embedded and test use working.
A file that exists but cannot be parsed refuses (fail closed). A variable that
is set always wins over the file.
"""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path

SOURCE_MODIFICATION = "source_modification"
TRAINING = "training"
NPU = "npu"

_ENV_VARS: dict[str, str] = {
    SOURCE_MODIFICATION: "SONDER_SOURCE_MODIFICATION",
    TRAINING: "SONDER_TRAINING",
    NPU: "SONDER_NPU",
}
_OFF_VALUES = frozenset({"0", "false", "no", "off"})
ERROR_CODE = "feature_disabled"

_BLOCKS: dict[str, str] = {
    SOURCE_MODIFICATION: "self-modification plan, candidate edit and deploy",
    TRAINING: "adaptive training start",
    NPU: "NPU acceleration (effective mode is forced off)",
}
_LOG = logging.getLogger(__name__)
_file_cache: dict[str, tuple[int, dict[str, object] | None]] = {}


class FeatureDisabled(PermissionError):
    """Raised when an action needs a ``[features]`` switch that is off."""

    code = ERROR_CODE

    def __init__(self, feature: str, action: str) -> None:
        self.feature = feature
        self.action = action
        super().__init__(
            "%s: %s refused because [features].%s is false; set %s = true "
            "in sonder.toml and restart to allow it"
            % (ERROR_CODE, action, feature, feature)
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "error": ERROR_CODE,
            "feature": self.feature,
            "action": self.action,
            "message": str(self),
        }


def enabled(feature: str, *, environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``feature`` is allowed; absent means allowed."""
    try:
        name = _ENV_VARS[feature]
    except KeyError:
        raise ValueError("unknown gated feature: %r" % (feature,)) from None
    values = os.environ if environ is None else environ
    raw = values.get(name)
    if raw is None or not raw.strip():
        if environ is not None:
            return True
        return _file_value(feature)
    return raw.strip().lower() not in _OFF_VALUES


def _config_path(env: Mapping[str, str]) -> Path | None:
    raw = env.get("SONDER_CONFIG", "").strip()
    if raw:
        return Path(raw).expanduser()
    from sonder_runtime.platform.paths import default_home

    return default_home() / "sonder.toml"


def _file_value(feature: str) -> bool:
    """Read ``[features].<feature>`` from the config file; absent means allowed."""
    try:
        path = _config_path(os.environ)
        if path is None or not path.is_file():
            return True
        stamp = path.stat().st_mtime_ns
        cached = _file_cache.get(str(path))
        if cached is None or cached[0] != stamp:
            try:
                with path.open("rb") as handle:
                    section = tomllib.load(handle).get("features")
                parsed: dict[str, object] | None = section if isinstance(section, dict) else {}
            except (OSError, tomllib.TOMLDecodeError):
                parsed = None
            cached = (stamp, parsed)
            _file_cache[str(path)] = cached
        if cached[1] is None:
            return False
        value = cached[1].get(feature, True)
        return value if isinstance(value, bool) else str(value).strip().lower() not in _OFF_VALUES
    except OSError:
        return True


def effective_npu_note() -> str:
    """Short reason string for status output when the npu gate forces it off."""
    return "forced off by [features].npu"


def warn_disabled(features: object, log: logging.Logger | None = None) -> tuple[str, ...]:
    """Log one warning per switch that is false; return the switch names.

    ``features`` is the loaded ``FeaturesConfig``. Installs that shipped the
    old ``sonder.toml.example`` (all three false) lose these features after
    upgrading, so the startup log names each key and what it blocks.
    """
    logger = log or _LOG
    off = []
    for feature in (SOURCE_MODIFICATION, TRAINING, NPU):
        if getattr(features, feature, True) is False:
            off.append(feature)
            logger.warning(
                "[features].%s = false: this blocks %s; set %s = true in "
                "sonder.toml and restart to allow it",
                feature, _BLOCKS[feature], feature,
            )
    return tuple(off)


def require(feature: str, action: str, *, environ: Mapping[str, str] | None = None) -> None:
    """Raise :class:`FeatureDisabled` when ``feature`` is off."""
    if not enabled(feature, environ=environ):
        raise FeatureDisabled(feature, action)


def refusal(feature: str, action: str, *, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the structured refusal message when off, else ``None``."""
    if enabled(feature, environ=environ):
        return None
    return str(FeatureDisabled(feature, action))
