"""Source-modification consent refusal that settles as "not applied".

``[features].source_modification`` is checked before any selfmod stage writes
anything, so a refusal is provably benign.  Raising it as
:class:`~.stage_refusal.SelfmodStageNotApplied` lets the stage journal settle
the intent ``failed`` with a ``:not-applied`` receipt instead of leaving it
uncertain and fencing the run, so a retry after enabling the switch works.
"""
from __future__ import annotations

from sonder_runtime.platform import feature_gates

from sonder_runtime.application.selfmod.stage_refusal import SelfmodStageNotApplied


class SourceModificationDisabled(feature_gates.FeatureDisabled, SelfmodStageNotApplied):
    """``FeatureDisabled`` that the selfmod stage journal treats as not applied."""


def require_source_modification(action: str) -> None:
    """Raise :class:`SourceModificationDisabled` when the switch is off."""
    allowed, problem = feature_gates.evaluate(feature_gates.SOURCE_MODIFICATION)
    if not allowed:
        raise SourceModificationDisabled(feature_gates.SOURCE_MODIFICATION, action, problem)


def refusal(action: str) -> str | None:
    """Refusal text when ``[features].source_modification`` is off, else ``None``."""
    return feature_gates.refusal(feature_gates.SOURCE_MODIFICATION, action)


__all__ = ["SourceModificationDisabled", "refusal", "require_source_modification"]
