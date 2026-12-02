"""Resolve a chat turn's top-k from the session and validate the GUI field.

Only the session value exists (``/topk`` or the Settings slider); with none
set nothing is sent and the model/backend default applies.  See
:mod:`sonder_runtime.domain.sampling_top_k`.
"""
from __future__ import annotations

from typing import Any, Callable

from ..application.session.temperature_settings import session_key
from ..application.session.top_k_settings import STORE, top_k_command
from ..domain.common.errors import InvalidInput
from ..domain.sampling_top_k import check_top_k, parse_top_k_setting
from ..domain.request_temperature import validate_request_temperature
from .chat_temperature import http_temperature_owner


def top_k_kwargs(*, session: object = None) -> dict[str, int]:
    """``{"top_k": k}`` when the session set one, else ``{}`` (call shape unchanged)."""
    value = STORE.get(session)
    return {} if value is None else {"top_k": value}


def check_sampling(temperature: object, top_k: object) -> int | None:
    """Validate a request's temperature, then its top-k; return the checked top-k.

    ``None`` means send none.  Top-k is left out of the response-cache identity:
    the cache admits only temperature 0, where it cannot change the result.
    """
    validate_request_temperature(temperature)
    return check_top_k(top_k)


def session_field(raw: object, session: object) -> tuple[bool, int | None]:
    """Check a chat body's ``session_top_k`` (the GUI slider).

    Returns ``(apply, value)``: absent is ``(False, None)`` and leaves the
    session alone (a typed ``/topk`` stays); an integer from 1 to 200 sets it;
    ``"auto"`` is ``(True, None)`` and clears it.  Raises ``InvalidInput`` for
    anything else (bools, floats and other strings included), or when the
    request names no session.  Nothing is stored here.
    """
    if raw is None:
        return False, None
    value = parse_top_k_setting(raw) if isinstance(raw, str) else check_top_k(raw)
    if session_key(session) is None:
        raise InvalidInput("needs a session id in the request's session field")
    return True, value


def store_session_field(
    apply: bool,
    value: int | None,
    session: object,
    context: dict[str, Any] | None,
    principal_fn: Callable[[dict[str, Any]], str],
) -> None:
    """Store a checked ``session_field`` result under the caller's principal."""
    if apply:
        STORE.set(session, value, owner=http_temperature_owner(context, principal_fn))


def slash_topk(
    arg: object,
    session: object,
    context: dict[str, Any] | None,
    principal_fn: Callable[[dict[str, Any]], str],
) -> str:
    """The HTTP ``/topk`` command, bounded per calling principal."""
    return top_k_command(arg, session, owner=http_temperature_owner(context, principal_fn))


__all__ = [
    "check_top_k",
    "session_field",
    "slash_topk",
    "store_session_field",
    "top_k_command",
    "top_k_kwargs",
]
