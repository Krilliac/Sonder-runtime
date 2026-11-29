"""Read side of the durable operations event log for the HTTP surface."""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict

from sonder_runtime.adapters.persistence.operations_store import OperationsStore
from sonder_runtime.platform.logging import Redactor


def operations_events_reader(
    redactor: Redactor,
    *,
    store_factory: Callable[..., OperationsStore] = OperationsStore,
) -> Callable[..., dict[str, object]]:
    """Return ``page(limit=, cursor=)`` over ``operations.db``.

    The store is opened on the first read, so composing a runtime never
    touches the database.  The returned callable is thread-safe.
    """
    lock = threading.Lock()
    holder: list[OperationsStore] = []

    def page(*, limit: int = 50, cursor: str | None = None) -> dict[str, object]:
        with lock:
            if not holder:
                holder.append(store_factory(redactor=redactor))
            store = holder[0]
        events, next_cursor = store.list_events(limit, cursor)
        return {"events": [asdict(event) for event in events], "next_cursor": next_cursor}

    return page
