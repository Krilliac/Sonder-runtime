"""Bounded app-control wire failures and per-request reply accounting context."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_REPLY_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "app_control_reply_context", default=None,
)


class ControlError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


@contextmanager
def app_control_reply_context():
    """Scope reply accounting flags (authenticated owner, shared-auth charging) to one HTTP request."""
    state: dict[str, Any] = {
        "charge_auth_bucket": True,
        "authenticated": False,
        "owner_key": None,
    }
    token = _REPLY_CONTEXT.set(state)
    try:
        yield state
    finally:
        _REPLY_CONTEXT.reset(token)


def note_app_control_authenticated(owner_key: str) -> None:
    """Mark the active app-control request as authenticated for *owner_key*."""
    state = _REPLY_CONTEXT.get()
    if state is not None:
        state["authenticated"] = True
        state["owner_key"] = str(owner_key)


def note_app_control_stale_session() -> None:
    """Mark a 401 as a known expired/revoked session so polling does not trip the shared auth bucket."""
    state = _REPLY_CONTEXT.get()
    if state is not None:
        state["charge_auth_bucket"] = False


def note_app_control_auth_failure() -> None:
    """Force a 401 (e.g. failed enroll password) to charge both global and shared auth buckets."""
    state = _REPLY_CONTEXT.get()
    if state is not None:
        state["charge_auth_bucket"] = True
        state["authenticated"] = False
