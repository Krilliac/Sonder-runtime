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
A file that exists but cannot be read or parsed refuses (fail closed) with a
reason naming the path and error, as does an explicit ``SONDER_CONFIG`` that
names a missing file. The file is re-read on every call (it is tiny). A variable that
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
_warned: set[tuple[str, str]] = set()


class FeatureDisabled(PermissionError):
    """Raised when an action needs a ``[features]`` switch that is off."""

    code = ERROR_CODE

    def __init__(self, feature: str, action: str, problem: str | None = None) -> None:
        self.feature = feature
        self.action = action
        self.problem = problem
        if problem:
            text = "%s: %s refused: %s; fix the file or set %s" % (
                ERROR_CODE, action, problem, _ENV_VARS[feature]
            )
        else:
            text = (
                "%s: %s refused because [features].%s is false; set %s = true "
                "in sonder.toml and restart to allow it"
                % (ERROR_CODE, action, feature, feature)
            )
        super().__init__(text)

    def __reduce__(self) -> tuple[object, ...]:
        return (type(self), (self.feature, self.action, self.problem))

    def to_dict(self) -> dict[str, str]:
        return {
            "error": ERROR_CODE,
            "feature": self.feature,
            "action": self.action,
            "message": str(self),
        }


def evaluate(
    feature: str, *, environ: Mapping[str, str] | None = None
) -> tuple[bool, str | None]:
    """Return ``(allowed, problem)``.

    ``problem`` is set only when the switch could not be read (corrupt or
    unreadable config, or an explicit ``SONDER_CONFIG`` that does not exist);
    the answer is then ``False`` (fail closed) and ``problem`` is the reason.
    """
    try:
        name = _ENV_VARS[feature]
    except KeyError:
        raise ValueError("unknown gated feature: %r" % (feature,)) from None
    values = os.environ if environ is None else environ
    raw = values.get(name)
    if raw is None or not raw.strip():
        if environ is not None:
            return True, None
        return _file_value(feature)
    return raw.strip().lower() not in _OFF_VALUES, None


def enabled(feature: str, *, environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``feature`` is allowed (absent variable: see :func:`evaluate`)."""
    return evaluate(feature, environ=environ)[0]


def _config_path(env: Mapping[str, str]) -> tuple[Path, bool]:
    """Return the config path and whether it was named explicitly."""
    from sonder_runtime.platform.config_files import explicit_config_path

    raw = explicit_config_path(None, "SONDER_CONFIG", env)
    if raw:
        return Path(raw), True
    from sonder_runtime.platform.paths import default_home

    return default_home() / "sonder.toml", False


def _warn_once(path: Path, problem: str) -> None:
    key = (str(path), problem)
    if key in _warned:
        return
    _warned.add(key)
    _LOG.warning("%s", problem)


def _file_value(feature: str) -> tuple[bool, str | None]:
    """Read ``[features].<feature>`` from the config file (never cached)."""
    path, explicit = _config_path(os.environ)
    try:
        with path.open("rb") as handle:
            section = tomllib.load(handle).get("features")
    except FileNotFoundError:
        if explicit:
            problem = "SONDER_CONFIG points to %s, which does not exist" % path
            _warn_once(path, problem)
            return False, problem
        return True, None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        # UnicodeDecodeError: tomllib decodes before parsing, so a UTF-16 file
        # (Windows PowerShell 5.1 `>` / Out-File) lands here, not in TOMLDecodeError.
        problem = "cannot read [features] from %s: %s: %s" % (path, type(exc).__name__, exc)
        _warn_once(path, problem)
        return False, problem
    if section is None:
        return True, None
    # The server's typed loader rejects a non-table [features] and non-bool
    # switches, so the fallback refuses them too rather than guessing.
    if not isinstance(section, dict):
        problem = f"[features] in {path} is not a table"
        _warn_once(path, problem)
        return False, problem
    value = section.get(feature, True)
    if not isinstance(value, bool):
        shown = value if isinstance(value, (int, float)) else type(value).__name__
        problem = f"[features].{feature} in {path} must be true or false, got {shown!r}"
        _warn_once(path, problem)
        return False, problem
    return value, None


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
    allowed, problem = evaluate(feature, environ=environ)
    if not allowed:
        raise FeatureDisabled(feature, action, problem)


def refusal(feature: str, action: str, *, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the structured refusal message when off, else ``None``."""
    allowed, problem = evaluate(feature, environ=environ)
    if allowed:
        return None
    return str(FeatureDisabled(feature, action, problem))
