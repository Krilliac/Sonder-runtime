"""Export content-free agent-lane lifecycle facts to ``sonder/subscribe`` clients.

Only an explicit allowlist of lane lifecycle kinds can be subscribed to, each
carries only an allowlisted set of identifier fields (never task, result,
error or summary text), and a subscription is bound to one parent session by
the same bearer capability ``agent_lane`` requires.  Nothing is taken from the
domain event bus: those events carry free text and have no parent scope.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Any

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

    def authorize(self, event: str, params: Mapping[str, Any]) -> str:
        """Verify the parent capability and return the subscription scope."""
        parent = params.get("parent_session_id")
        token = params.get("parent_token")
        if (
            not isinstance(parent, str) or not 1 <= len(parent) <= 128
            or not isinstance(token, str) or not 16 <= len(token) <= 256
        ):
            raise McpTransportError("parent authority is invalid")
        try:
            self._verify_parent(parent, token)
        except Exception:
            raise McpTransportError("parent authority is invalid") from None
        self._attach()
        return parent

    def project(
        self, event: str, payload: Mapping[str, Any], scopes: frozenset[str],
    ) -> dict[str, Any] | None:
        if payload.get("parent_session_id") not in scopes:
            return None
        return project_lane_fact(payload, self._redactor)

    def _attach(self) -> None:
        with self._lock:
            if self._listener is not None:
                return
            store = self._store_provider()

            def listener(fact: Any) -> None:
                publish_lane_fact(self._router, fact)

            store.add_fact_listener(listener)
            self._store, self._listener = store, listener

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
