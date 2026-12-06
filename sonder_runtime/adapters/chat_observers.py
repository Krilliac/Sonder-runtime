"""Best-effort observer hooks of the chat lanes.

``server.py`` is a size-capped control-plane file; its chat lanes report the
resolved target to an optional in-process observer through this one call.
"""
from __future__ import annotations

import functools
import time
from collections.abc import Callable
from typing import Any


def notify(observer: Callable[..., Any] | None, *args: Any) -> None:
    """Call ``observer(*args)`` when one is set; a failing observer never fails the turn."""
    if observer is None:
        return
    try:
        observer(*args)
    except Exception:  # noqa: BLE001, S110  # moved unchanged from server.py
        # Observability must not make a valid model call fail.  The
        # observer is an in-process metadata hook, never model input.
        pass


def timed_model_call(
    observer: Callable[..., Any] | None,
    cloud: bool,
    call: Callable[..., Any],
    /,
    *args: Any,
    text_of: Callable[[Any], Any] | None = None,
    counted: Callable[[Any], bool] | None = None,
    **kwargs: Any,
) -> Any:
    """Run ``call(*args, **kwargs)`` as one backend attempt and report it.

    The observer receives ``(cloud, result, seconds)`` with only the time of
    this call.  ``result`` is ``"error"`` when the call raised or its text
    (``text_of(value)``, default ``value`` or its first item when a tuple)
    starts with ``ERROR``, else ``"ok"``.  When ``counted(value)`` is false
    the call did not reach a backend and nothing is reported.  Exceptions
    propagate unchanged after the sample is reported.
    """
    started = time.monotonic()
    try:
        value = call(*args, **kwargs)
    except BaseException:
        notify(observer, cloud, "error", time.monotonic() - started)
        raise
    if counted is not None and not counted(value):
        return value
    if text_of is not None:
        text = text_of(value)
    else:
        text = value[0] if isinstance(value, tuple) and value else value
    failed = str(text or "").startswith("ERROR")
    notify(observer, cloud, "error" if failed else "ok", time.monotonic() - started)
    return value


def timed_callable(
    observer: Callable[..., Any] | None, cloud: bool, call: Callable[..., Any],
) -> Callable[..., Any]:
    """Return ``call`` reporting one sample per invocation (only that call's time).

    For a tool loop that makes several backend requests with tool execution and
    approval waits between them: each request is one sample and the waits are
    never inside one.  The signature is preserved for keyword introspection.
    With no observer ``call`` is returned unchanged.
    """
    if observer is None:
        return call

    def text_of(value: Any) -> Any:
        message = value[1] if isinstance(value, tuple) and len(value) > 1 else value
        if isinstance(message, dict):
            return message.get("content")
        return message

    @functools.wraps(call)
    def timed(*args: Any, **kwargs: Any) -> Any:
        return timed_model_call(observer, cloud, call, *args, text_of=text_of, **kwargs)

    return timed


__all__ = ["notify", "timed_callable", "timed_model_call"]
