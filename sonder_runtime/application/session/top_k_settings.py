"""Per-session top-k sampling, set with ``/topk`` or the GUI slider.

Same shape as :mod:`sonder_runtime.application.session.temperature_settings`:
held in memory per conversation thread in a bounded, owner-fair LRU map, so a
restart returns every thread to ``auto`` (the model/backend default).  ``None``
is never stored: ``/topk auto`` removes the entry.
"""
from __future__ import annotations

from ...domain.common.errors import InvalidInput
from ...domain.sampling_top_k import (
    TOP_K_MAX,
    TOP_K_MIN,
    check_top_k,
    format_top_k,
    parse_top_k_setting,
)
from .temperature_settings import SessionTemperatureStore, session_key


class SessionTopKStore(SessionTemperatureStore):
    """Thread-safe, bounded map of session id -> top-k (owner-fair LRU)."""

    _check = staticmethod(check_top_k)
    _noun = "top-k"

    # The base class is typed for floats; the stored values are the ints that
    # check_top_k returns, so these narrow the return type only.
    def get(self, session: object) -> int | None:
        value = super().get(session)
        return None if value is None else int(value)

    def set(
        self, session: object, value: object, *, owner: object = "",
    ) -> int | None:
        """Store ``value`` (``None`` clears it); return what is now stored."""
        stored = super().set(session, value, owner=owner)
        return None if stored is None else int(stored)


STORE = SessionTopKStore()

USAGE = "usage: /topk [%d-%d|auto]  (shows the value with no argument)" % (TOP_K_MIN, TOP_K_MAX)


def top_k_command(arg: object, session: object, *,
                  store: SessionTopKStore | None = None,
                  owner: object = "") -> str:
    """Handle ``/topk``: show, set (``/topk 40``) or clear (``/topk auto``)."""
    target = STORE if store is None else store
    text = str(arg if arg is not None else "").strip()
    key = session_key(session)
    if not text:
        value = target.get(key)
        if value is not None:
            return "top-k: %s (source: session)" % format_top_k(value)
        return ("top-k: auto (source: preset; the model's own default applies). "
                + USAGE)
    if key is None:
        return ("refused /topk: this turn has no conversation session to keep it on "
                "(pass a session id, e.g. session=\"main\")")
    try:
        value = parse_top_k_setting(text)
    except InvalidInput as error:
        return "refused /topk: %s. %s" % (error, USAGE)
    stored = target.set(key, value, owner=owner)
    if stored is None:
        return "top-k: auto for this session (the model default applies)"
    return "top-k: %s for this session" % format_top_k(stored)


__all__ = [
    "STORE",
    "SessionTopKStore",
    "USAGE",
    "top_k_command",
]
