"""Exact prompt token counts from Sonder Inference ``POST /v1/tokenize``.

The context-fit router sizes a turn against a tier's window.  Its default
estimate is characters / 4, which can be far off for code, CJK text or
unusual vocabularies.  When the start tier is a Sonder Inference tier, this
module asks that endpoint for the model's own count.

Every call goes through :meth:`SonderInferenceGateway.post_tokenize`, so it
shares the gateway's endpoint policy, consent rule (a prompt never leaves the
machine unless the operation context allows it), credentials, correlation
headers and transport.  It never contacts any other provider.

The answer is advisory.  :func:`count_tokens` returns ``None`` (the caller
keeps its estimate) on every failure: text over :data:`MAX_TEXT_BYTES`, a
disabled switch, a refused consent, a timeout, a connection error, a non-2xx
status, or a response without a ``tokens`` list.  It never raises.  A 501
(a backend without a tokenizer) is remembered per (endpoint, model) for
:data:`UNSUPPORTED_TTL_SECONDS`, any other failure for
:data:`FAILURE_TTL_SECONDS`, so neither is retried on every turn.

Thread affinity: callable from any thread.  The result cache and the 501
memory are guarded by one lock; the HTTP call is made outside it.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Protocol


class _EndpointSettings(Protocol):
    @property
    def base_url(self) -> str: ...


class SupportsTokenize(Protocol):
    """The part of ``SonderInferenceGateway`` this module uses."""

    def settings(self) -> _EndpointSettings: ...

    def post_tokenize(self, model: str, text: str, *, timeout: float) -> dict[str, Any]: ...

ENV_SWITCH = "SONDER_SI_TOKENIZE"
_OFF_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
TIMEOUT_SECONDS = 2.0
MAX_TEXT_BYTES = 4 * 1024 * 1024
CACHE_ENTRIES = 256
UNSUPPORTED_TTL_SECONDS = 300.0
FAILURE_TTL_SECONDS = 30.0
_UNSUPPORTED_ENTRIES = 32

_lock = threading.Lock()
_cache: OrderedDict[tuple[str, str, str], int] = OrderedDict()
_unsupported: OrderedDict[tuple[str, str], float] = OrderedDict()
_clock: Callable[[], float] = time.monotonic


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """False only when ``SONDER_SI_TOKENIZE`` is set to an off value (default on)."""
    source = os.environ if env is None else env
    return str(source.get(ENV_SWITCH, "1")).strip().lower() not in _OFF_VALUES


def clear() -> None:
    """Drop the result cache and the unsupported-endpoint memory (tests)."""
    with _lock:
        _cache.clear()
        _unsupported.clear()


def _status_of(exc: BaseException) -> int | None:
    """HTTP status the gateway kept as the cause of a mapped error, if any."""
    code = getattr(exc.__cause__, "code", None)
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _remember_unsupported(key: tuple[str, str], seconds: float) -> None:
    with _lock:
        _unsupported[key] = max(_unsupported.get(key, 0.0), _clock() + seconds)
        _unsupported.move_to_end(key)
        while len(_unsupported) > _UNSUPPORTED_ENTRIES:
            _unsupported.popitem(last=False)


def _is_unsupported(key: tuple[str, str]) -> bool:
    with _lock:
        until = _unsupported.get(key)
        if until is None:
            return False
        if _clock() >= until:
            del _unsupported[key]
            return False
        return True


def count_tokens(gateway: SupportsTokenize, model: str, text: str) -> int | None:
    """Token count of ``text`` for ``model`` on ``gateway``'s endpoint, or ``None``."""
    try:
        return _count(gateway, model, text)
    except Exception:  # noqa: BLE001 - advisory: any failure keeps the estimate
        return None


def _count(gateway: SupportsTokenize, model: str, text: str) -> int | None:
    if not enabled(getattr(gateway, "_env", None)) or not model or not text:
        return None
    raw = text.encode("utf-8", "replace")
    if len(raw) > MAX_TEXT_BYTES:
        return None
    settings = gateway.settings()
    endpoint = settings.base_url
    pair = (endpoint, model)
    key = (endpoint, model, hashlib.sha256(raw).hexdigest())
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    if _is_unsupported(pair):
        return None
    try:
        data = gateway.post_tokenize(model, text, timeout=TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - mapped below, never propagated
        # A missing tokenizer (501) is remembered for minutes; a timeout, a
        # refusal or an unreachable endpoint briefly, so a down endpoint does
        # not cost every in-band turn the full timeout.
        _remember_unsupported(
            pair, UNSUPPORTED_TTL_SECONDS if _status_of(exc) == 501 else FAILURE_TTL_SECONDS,
        )
        return None
    tokens = data.get("tokens") if isinstance(data, Mapping) else None
    if not isinstance(tokens, list):
        return None
    count = len(tokens)
    with _lock:
        _cache[key] = count
        _cache.move_to_end(key)
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)
    return count


__all__ = ["count_tokens", "enabled", "clear"]
