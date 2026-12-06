"""Export content-free agent-lane lifecycle facts to ``sonder/subscribe`` clients.

Only an explicit allowlist of lane lifecycle kinds can be subscribed to, each
carries only an allowlisted set of identifier fields (never task, result,
error or summary text), and a subscription is bound to one parent session by
the same bearer capability ``agent_lane`` requires.  Nothing is taken from the
domain event bus: those events carry free text and have no parent scope.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from ..adapters.local_observability import sanitize_event_detail
from ..application.protocol.mcp_compatibility import SubscriptionNotificationRouter
from ..interfaces.mcp.transport import McpTransportError
from ..platform.logging import Redactor

# Lane store event type -> exported notification kind.
LANE_EVENT_KINDS: Mapping[str, str] = {
    "lane.created": "agent.lane.created",
    "lane.running": "agent.lane.running",
    "lane.completed": "agent.lane.completed",
    "lane.failed": "agent.lane.failed",
    "lane.stopped": "agent.lane.stopped",
}
EXPORTED_KINDS = frozenset(LANE_EVENT_KINDS.values())
# Fields a subscriber may receive. Everything else is dropped at projection.
# Not the store sequence: it is a fleet-wide rowid and would reveal other
# parents' lane activity to a subscriber.
EXPORTED_FIELDS = ("lane_id",)


def publish_lane_fact(router: SubscriptionNotificationRouter, fact: Any) -> None:
    """Publish one committed lane fact; build nothing when nobody listens."""
    kind = LANE_EVENT_KINDS.get(fact.event_type)
    if kind is None or router.subscriber_count(kind) == 0:
        return
    router.publish(kind, {
        "lane_id": fact.lane_id,
        "parent_session_id": fact.parent_session_id,
    })


def project_lane_fact(
    payload: Mapping[str, Any], redactor: Redactor | None = None,
) -> dict[str, Any]:
    """Reduce a router payload to the exportable, sanitized identifier fields."""
    chosen = {name: payload[name] for name in EXPORTED_FIELDS if name in payload}
    return sanitize_event_detail(chosen, redactor if redactor is not None else Redactor())


class GrantScope(NamedTuple):
    """Bound parent subscription scope pinned to the authorized grant revision."""

    parent_session_id: str
    revision: int


class LaneNotificationPolicy:
    """Subscription policy for :class:`StdioMcpTransport` (see its protocol)."""

    def __init__(
        self,
        router: SubscriptionNotificationRouter,
        *,
        verify_parent: Callable[[str, str], None],
        store_provider: Callable[[], Any],
        redactor: Redactor | None = None,
    ) -> None:
        self.events = EXPORTED_KINDS
        self._router = router
        self._verify_parent = verify_parent
        self._store_provider = store_provider
        self._redactor = redactor
        self._lock = threading.Lock()
        self._store: Any = None
        self._listener: Callable[[Any], None] | None = None

    def authorize(self, event: str, params: Mapping[str, Any]) -> GrantScope:
        """Verify the parent capability and return the revision-pinned subscription scope."""
        parent = params.get("parent_session_id")
        token = params.get("parent_token")
        if (
            not isinstance(parent, str) or not 1 <= len(parent) <= 128
            or not isinstance(token, str) or not 16 <= len(token) <= 256
        ):
            raise McpTransportError("parent authority is invalid")
        store = self._attach()
        state_before = self._read_grant_state(store, parent)
        if state_before is None or state_before["revoked"] or state_before["expires"] <= time.time():
            raise McpTransportError("parent authority is invalid")
        try:
            self._verify_parent(parent, token)
        except Exception:
            raise McpTransportError("parent authority is invalid") from None
        state_after = self._read_grant_state(store, parent)
        if (
            state_after is None
            or state_after["revoked"]
            or state_after["expires"] <= time.time()
            or state_after["revision"] != state_before["revision"]
        ):
            raise McpTransportError("parent authority is invalid")
        return GrantScope(parent_session_id=parent, revision=state_after["revision"])

    @staticmethod
    def _read_grant_state(store: Any, parent: str) -> Mapping[str, Any] | None:
        reader = getattr(store, "parent_grant_state", None)
        if not callable(reader):
            return None
        state = reader(parent)
        return state if isinstance(state, Mapping) else None

    def _scope_is_live(self, scope: Any) -> bool:
        if isinstance(scope, GrantScope):
            parent, expected_revision = scope.parent_session_id, scope.revision
        elif isinstance(scope, str):
            parent, expected_revision = scope, None
        else:
            return False
        store = self._store or self._store_provider()
        if not callable(getattr(store, "parent_grant_state", None)):
            return expected_revision is None
        state = store.parent_grant_state(parent)
        if state is None or state["revoked"] or state["expires"] <= time.time():
            return False
        if expected_revision is not None and state["revision"] != expected_revision:
            return False
        return True

    def check_and_project(
        self, event: str, payload: Mapping[str, Any], scopes: frozenset[Any],
    ) -> tuple[dict[str, Any] | None, frozenset[Any]]:
        parent = payload.get("parent_session_id")
        matching = [
            scope for scope in scopes
            if getattr(scope, "parent_session_id", scope) == parent
        ]
        if not matching:
            return None, frozenset()
        live = False
        dead: list[Any] = []
        for scope in matching:
            if self._scope_is_live(scope):
                live = True
            else:
                dead.append(scope)
        if not live:
            return None, frozenset(dead)
        return project_lane_fact(payload, self._redactor), frozenset(dead)

    def project(
        self, event: str, payload: Mapping[str, Any], scopes: frozenset[Any],
    ) -> dict[str, Any] | None:
        outbound, _ = self.check_and_project(event, payload, scopes)
        return outbound

    def _attach(self) -> Any:
        with self._lock:
            if self._listener is not None:
                return self._store
            store = self._store_provider()

            def listener(fact: Any) -> None:
                publish_lane_fact(self._router, fact)

            store.add_fact_listener(listener)
            self._store, self._listener = store, listener
            return store

    def close(self) -> None:
        with self._lock:
            store, listener = self._store, self._listener
            self._store = self._listener = None
        if store is not None and listener is not None:
            store.remove_fact_listener(listener)


__all__ = [
    "EXPORTED_KINDS", "LANE_EVENT_KINDS", "LaneNotificationPolicy",
    "project_lane_fact", "publish_lane_fact",
]
