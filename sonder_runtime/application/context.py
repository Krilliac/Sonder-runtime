"""Request-scoped immutable operation context (SPEC-2 §6, SPEC-3 R-M7).

Principal, privilege, source, deadline, cancellation, workspace roots,
and consent travel together explicitly. All privileged entry points
accept this context or create one through an audited factory; the
compatibility factory below constructs the local-owner context existing
REPL calls imply.
"""
from __future__ import annotations

import hashlib
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Mapping, Literal, Protocol

if TYPE_CHECKING:
    from .observability.trace_context import TraceParent


class CancellationToken(Protocol):
    """Cooperative cancellation signal (implemented by the shutdown layer)."""

    @property
    def cancelled(self) -> bool: ...

    def wait(self, timeout: float | None = None) -> bool: ...


class _NeverCancelled:
    @property
    def cancelled(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        if timeout:
            # Match Event.wait: positive timeouts wait; negative ones return.
            time.sleep(max(timeout, 0.0))
        return False


AuthLevel = Literal["local", "user", "developer", "admin"]
Source = Literal["http", "mcp", "repl", "worker", "system"]

# The single-owner principal every surface defaults to until multi-user
# authorization exists (SPEC-3 R-M14: the seam, not the implementation).
LOCAL_OWNER = "owner"


@dataclass(frozen=True)
class OperationContext:
    correlation_id: str
    principal_id: str
    auth_level: AuthLevel
    source: Source
    deadline_monotonic: float | None
    cancellation: CancellationToken
    workspace_roots: tuple[Path, ...] = ()
    cloud_allowed: bool = False
    remote_ollama_allowed: bool = False
    # Tri-state consent for operator-approved private Sonder Inference workers.
    # ``None`` is the legacy "unspecified" value: placement then treats workers
    # as allowed (the operator already opted in via the worker list plus
    # SONDER_ALLOW_REMOTE_INFERENCE=1).  ``False`` is an explicit refusal and
    # may only ever be narrowed to, never widened from.
    private_node_allowed: bool | None = None
    # The canonical session that owns durable model/tool/job evidence.  This
    # is optional for one-shot calls, but long-running coding runs bind it so
    # subprocess jobs can be replayed with the same conversation.
    session_id: str | None = None
    # The W3C trace context of this turn, when a surface supplied a valid one.
    # Only the Sonder-Inference gateway propagates it (never to third-party
    # clouds); ``None`` means no ``traceparent`` is sent.
    trace_parent: TraceParent | None = None
    # The task, job or lane this call serves, when the caller knows one.
    # Sent to Sonder Inference as X-Sonder-Task-Id only if it is a valid id.
    task_id: str | None = None

    @property
    def remaining_seconds(self) -> float | None:
        if self.deadline_monotonic is None:
            return None
        return max(0.0, self.deadline_monotonic - time.monotonic())

    @property
    def expired(self) -> bool:
        remaining = self.remaining_seconds
        return remaining is not None and remaining <= 0.0


def local_owner_context(
    *,
    correlation_id: str,
    source: Source = "repl",
    auth_level: AuthLevel = "local",
    workspace_roots: tuple[Path, ...] = (),
    cloud_allowed: bool = False,
    remote_ollama_allowed: bool = False,
    private_node_allowed: bool | None = None,
    timeout_seconds: float | None = None,
    cancellation: CancellationToken | None = None,
    session_id: str | None = None,
    trace_parent: TraceParent | None = None,
) -> OperationContext:
    """Audited factory for the single-owner local context."""
    if session_id is not None and (
        not isinstance(session_id, str) or not session_id.strip()
    ):
        raise ValueError("session_id must be non-empty when supplied")
    return OperationContext(
        correlation_id=correlation_id,
        principal_id=LOCAL_OWNER,
        auth_level=auth_level,
        source=source,
        deadline_monotonic=(
            time.monotonic() + timeout_seconds
            if timeout_seconds is not None
            else None
        ),
        cancellation=cancellation or _NeverCancelled(),
        workspace_roots=workspace_roots,
        cloud_allowed=cloud_allowed,
        remote_ollama_allowed=remote_ollama_allowed,
        private_node_allowed=private_node_allowed,
        session_id=session_id,
        trace_parent=trace_parent,
    )


def inbound_trace_kwargs(headers: Mapping[str, str]) -> dict[str, TraceParent]:
    """``{"trace_parent": ctx}`` for a valid inbound ``traceparent``, else ``{}``.

    Never mints a context: absent or malformed input yields no keyword at all.
    """
    from .observability.trace_context import parse_traceparent

    parsed = parse_traceparent(headers.get("traceparent"))
    return {} if parsed is None else {"trace_parent": parsed}


# The ambient context is the one a surface (HTTP chat, A2A) already built for
# the current turn.  It is published, never manufactured: code that finds none
# must build its own audited context rather than invent an identity.  A
# ContextVar keeps concurrent handler threads isolated, and because it lives in
# this package module a live reload of ``server.py`` cannot replace it while a
# binding is in flight.
_AMBIENT_OPERATION_CONTEXT: ContextVar[OperationContext | None] = ContextVar(
    "sonder_ambient_operation_context", default=None,
)


@contextmanager
def bind_operation_context(context: OperationContext) -> Iterator[OperationContext]:
    """Publish ``context`` as the ambient operation for the enclosed block."""
    if not isinstance(context, OperationContext):
        raise TypeError("an OperationContext is required")
    token = _AMBIENT_OPERATION_CONTEXT.set(context)
    try:
        yield context
    finally:
        _AMBIENT_OPERATION_CONTEXT.reset(token)


def current_operation_context() -> OperationContext | None:
    """Return the ambient operation context bound by the enclosing surface."""
    return _AMBIENT_OPERATION_CONTEXT.get()


_TASK_ID_VALUE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_ACTIVE_TASK_ID: ContextVar[str | None] = ContextVar("sonder_active_task_id", default=None)


def safe_task_id(raw: object) -> str | None:
    """A wire-safe task id for ``raw``: itself if it fits, else a stable hash.

    Sonder Inference accepts ``[A-Za-z0-9._:-]{1,128}`` for X-Sonder-Task-Id.
    An id outside that alphabet (spaces, non-ASCII, CR/LF, too long) is mapped
    to ``task-`` plus 16 hex digits of its SHA-256, so the same task always
    gets the same id and no raw text reaches a header.  Empty or non-string
    input gives ``None``.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    if _TASK_ID_VALUE.fullmatch(raw):
        return raw
    return "task-" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


@contextmanager
def bind_task_id(task_id: object) -> Iterator[str | None]:
    """Mark the enclosed block as running on behalf of one task, job or lane.

    Model calls built inside the block carry the (made-safe) id as
    ``task_id``.  A ContextVar keeps concurrent task threads isolated.
    """
    safe = safe_task_id(task_id)
    token = _ACTIVE_TASK_ID.set(safe)
    try:
        yield safe
    finally:
        _ACTIVE_TASK_ID.reset(token)


def current_task_id() -> str | None:
    """The task id bound by the enclosing task executor, if any."""
    return _ACTIVE_TASK_ID.get()


def narrow_private_node(
    requested: bool | None, ceiling: bool | None,
) -> bool | None:
    """Combine private-node consent so it can only narrow, never widen.

    ``False`` on either side wins; ``None`` (legacy/unspecified) yields to the
    other side; ``True`` survives only when no side says ``False``.
    """
    if requested is False or ceiling is False:
        return False
    if requested is None:
        return ceiling
    if ceiling is None:
        return requested
    return True
