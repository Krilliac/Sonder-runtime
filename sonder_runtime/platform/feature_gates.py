"""Point-of-action consent gates for the ``[features]`` switches.

``sonder_runtime.__main__`` projects ``[features].training``, ``.npu`` and
``.source_modification`` into ``SONDER_TRAINING``, ``SONDER_NPU`` and
``SONDER_SOURCE_MODIFICATION`` once at startup. Gated entry points call
:func:`require` (or :func:`refusal`) at the moment of action, so the answer
always reflects the environment the process is running under.

A missing variable means the feature is allowed: that is the behaviour before
these switches were read, and it keeps embedded and test use working.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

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
    return values.get(name, "").strip().lower() not in _OFF_VALUES


def require(feature: str, action: str, *, environ: Mapping[str, str] | None = None) -> None:
    """Raise :class:`FeatureDisabled` when ``feature`` is off."""
    if not enabled(feature, environ=environ):
        raise FeatureDisabled(feature, action)


def refusal(feature: str, action: str, *, environ: Mapping[str, str] | None = None) -> str | None:
    """Return the structured refusal message when off, else ``None``."""
    if enabled(feature, environ=environ):
        return None
    return str(FeatureDisabled(feature, action))
