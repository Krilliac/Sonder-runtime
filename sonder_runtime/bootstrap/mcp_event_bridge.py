"""Bridge the in-process domain event bus into MCP ``sonder/subscribe`` clients."""
from __future__ import annotations

from collections.abc import Callable

from ..application.protocol.mcp_compatibility import SubscriptionNotificationRouter
from ..domain import events as domain_events


def attach_event_bridge(
    router: SubscriptionNotificationRouter,
    bus: domain_events.EventBus | None = None,
) -> Callable[[], None]:
    """Forward every domain event to ``router`` and return a detach function.

    Events are delivered only to connections that subscribed to the event kind;
    with no subscribers ``router.publish`` is a no-op, so unsubscribed clients
    see no change.  The bus isolates handler failures from publishers.
    """
    target = bus if bus is not None else domain_events.get_bus()

    def forward(event: domain_events.Event) -> None:
        router.publish(event.kind, {
            "source_type": event.source_type,
            "source_id": event.source_id,
            "data": dict(event.data),
            "timestamp": event.timestamp,
        })

    target.subscribe("*", forward)

    def detach() -> None:
        target.unsubscribe("*", forward)

    return detach


__all__ = ["attach_event_bridge"]
