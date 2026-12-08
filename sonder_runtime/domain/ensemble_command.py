"""Pure handling of the ``/ensemble [tiers=a,b] <question>`` command argument."""
from __future__ import annotations

from collections.abc import Callable

ENSEMBLE_USAGE = "usage: /ensemble [tiers=a,b] <question>"
_ENSEMBLE_EMPTY_USAGE = (
    "usage: /ensemble <question>   (polls several local tiers, then compounds one answer)"
)


def split_ensemble_tiers(arg: str | None) -> tuple[str, str]:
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


def run_ensemble_command(
    arg: str | None, answer: Callable[..., str], project: Callable[[], str]
) -> str:
    """Run ``/ensemble``: parse the optional tiers selector, then ``answer``.

    ``project`` is resolved only once a question is present. ``tiers`` is
    forwarded only when the caller supplied it.
    """
    if not str(arg or "").strip():
        return _ENSEMBLE_EMPTY_USAGE
    tiers, question = split_ensemble_tiers(arg)
    if not question:
        return ENSEMBLE_USAGE
    return answer(question, project=project(), **({"tiers": tiers} if tiers else {}))
