"""Read-only HTTP presentation for the durable operations event log."""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)

ROUTE = "/v1/observability/operations-events"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
_MAX_CURSOR = 128

# ``reader(limit=..., cursor=...)`` returns ``{"events": [...], "next_cursor": str | None}``
# and raises ``ValueError`` for a cursor it does not recognise.
OperationsEventsReader = Callable[..., dict[str, object]]


@dataclass(frozen=True, slots=True)
class OperationsEventsResult:
    body: dict[str, object]
    status_code: int = 200


def _error(message: str, kind: str, status: int) -> OperationsEventsResult:
    return OperationsEventsResult({"error": {"message": message, "type": kind}}, status)


def dispatch_operations_events_route(
    reader: OperationsEventsReader | None,
    method: str,
    path: str,
    query: Mapping[str, Sequence[str]] | None = None,
) -> OperationsEventsResult | None:
    """List recorded operations events, newest first, one bounded page at a time."""
    if path != ROUTE:
        return None
    if method != "GET":
        return _error("method not allowed", "invalid_request", 405)
    bounded_query = query or {}
    limit_values = bounded_query.get("limit", (str(DEFAULT_LIMIT),))
    cursor_values = bounded_query.get("cursor", ())
    if len(limit_values) != 1 or len(cursor_values) > 1:
        return _error("limit and cursor must be supplied once", "invalid_request", 400)
    try:
        limit = int(limit_values[0])
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        return _error(
            f"limit must be an integer between 1 and {MAX_LIMIT}", "invalid_request", 400
        )
    cursor = cursor_values[0] if cursor_values else None
    if cursor is not None and not 0 < len(cursor) <= _MAX_CURSOR:
        return _error("cursor is invalid", "invalid_request", 400)
    if not callable(reader):
        return _error("operations events are unavailable", "server_error", 503)
    try:
        page = reader(limit=limit, cursor=cursor)
        events = page["events"]
        next_cursor = page.get("next_cursor")
    except ValueError:
        return _error("cursor is invalid", "invalid_request", 400)
    except Exception:
        logger.error("operations events read failed", exc_info=True)
        return _error("operations events read failed", "server_error", 500)
    return OperationsEventsResult(
        {
            "object": "operations_events",
            "events": events,
            "next_cursor": next_cursor,
            "limit": limit,
        }
    )


__all__ = [
    "ROUTE",
    "OperationsEventsResult",
    "dispatch_operations_events_route",
]
