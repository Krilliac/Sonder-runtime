"""Which top-k a chat turn samples with, and the range rule for it.

Top-k limits sampling to the ``k`` most likely tokens.  It is an integer from
``TOP_K_MIN`` to ``TOP_K_MAX``; ``None`` means unset, so the model/backend
default applies (nothing is sent).  Mirrors
:mod:`sonder_runtime.domain.sampling_temperature`, minus the request and lane
sources: only the session value (``/topk`` or the GUI slider) exists.
"""
from __future__ import annotations

from .common.errors import InvalidInput
from .sampling_temperature import AUTO_WORDS

TOP_K_MIN = 1
TOP_K_MAX = 200
_SHOWN_MAX = 80  # an oversized value is not echoed back in full


def _shown(value: object) -> str:
    try:
        text = repr(value)
    except ValueError:  # an int past the str-conversion digit limit
        text = "<%s too large to show>" % type(value).__name__
    return text if len(text) <= _SHOWN_MAX else text[:_SHOWN_MAX - 3] + "..."


def check_top_k(value: object) -> int | None:
    """Return ``value`` as an int in range, ``None`` for unset, or raise ``InvalidInput``.

    Booleans, floats (even ``40.0``) and strings are refused: the wire value
    is a JSON integer.  Text goes through :func:`parse_top_k_setting`.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not TOP_K_MIN <= value <= TOP_K_MAX:
        raise InvalidInput(
            "top_k must be a whole number from %d to %d, got %s" % (TOP_K_MIN, TOP_K_MAX, _shown(value))
        )
    return int(value)


def parse_top_k_setting(text: object) -> int | None:
    """Parse a ``/topk`` argument: a whole number in range, or ``auto`` (``None``)."""
    raw = str(text if text is not None else "").strip()
    if not raw:
        raise InvalidInput("say a top-k from %d to %d, or auto" % (TOP_K_MIN, TOP_K_MAX))
    if raw.lower() in AUTO_WORDS:
        return None
    # ASCII digits only: int() would also take "4_0", "+40" and non-ASCII digits.
    if not (raw.isascii() and raw.isdigit()):
        raise InvalidInput(
            "top_k must be a whole number from %d to %d, got %s" % (TOP_K_MIN, TOP_K_MAX, _shown(raw))
        )
    return check_top_k(int(raw))


def format_top_k(value: int | None) -> str:
    return "auto" if value is None else str(int(value))


__all__ = [
    "TOP_K_MAX",
    "TOP_K_MIN",
    "check_top_k",
    "format_top_k",
    "parse_top_k_setting",
]
