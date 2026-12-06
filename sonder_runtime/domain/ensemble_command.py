"""Pure parsing of the ``/ensemble [tiers=a,b] <question>`` command argument."""
from __future__ import annotations

ENSEMBLE_USAGE = "usage: /ensemble [tiers=a,b] <question>"


def split_ensemble_tiers(arg):
    """Return ``(tiers, question)`` from a command argument.

    ``tiers`` is the comma list from an optional leading ``tiers=`` token, or
    ``""`` when absent. ``question`` is the remaining text, stripped.
    """
    text = str(arg or "").strip()
    tiers = ""
    if text.lower().startswith("tiers="):
        head, _, rest = text.partition(" ")
        tiers = head.split("=", 1)[1]
        text = rest.strip()
    return tiers, text
