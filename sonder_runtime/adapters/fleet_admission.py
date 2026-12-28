"""Sample trusted fleet totals and gate the shared model transport before dispatch."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from threading import Lock
from typing import Any

from ..application.context import OperationContext
from ..application.ports.model_gateway import Embedding, ModelGateway, ModelRequest, ModelResponse
from ..domain.backpressure import BackpressureChain
from ..domain.common.errors import CapacityExceeded, DependencyUnavailable
from ..domain.fleet_pressure import BAND_LOW, BANDS, PressureTracker
from ..domain.scheduler_partition import (
    PartitionDescriptor,
    PartitionRouter,
    PartitionRoutingError,
)
from .execution import effect_fence


def compare_shadow_partition_route(
    descriptors: Sequence[PartitionDescriptor],
    session_key: str,
    *,
    current_owner: str | None = None,
    protocol_version: int = 1,
) -> dict[str, object]:
    """Read-only shadow routing comparison using ``PartitionRouter``.

    Fails closed when no active partition is eligible and never mutates live
    admission ownership.
    """
    try:
        router = PartitionRouter(descriptors, protocol_version=protocol_version)
        selected = router.route(session_key)
    except PartitionRoutingError as exc:
        return {
            "eligible": False,
            "shadow_partition_id": None,
            "shadow_owner_id": None,
            "matches_current_owner": False if current_owner is not None else None,
            "active_count": 0,
            "reason": str(exc),
        }
    return {
        "eligible": True,
        "shadow_partition_id": selected.partition_id,
        "shadow_owner_id": selected.owner_id,
        "matches_current_owner": (
            selected.owner_id == current_owner if current_owner is not None else None
        ),
        "active_count": len(router.active_partitions),
        "reason": "ok",
    }


def _snapshot() -> Mapping[str, object]:
    from .persistence.fleet_store import snapshot

    # Totals count *all* active workers independently of the paginated row limit.
    from ..application.orchestration.capacity import ABSOLUTE_MAX_AGENTS

    return snapshot(include_finished=False, limit=ABSOLUTE_MAX_AGENTS + 1)


class FleetPressureSource:
    """Same counts and EWMA as fleet telemetry. Called under the chain's lock."""

    def __init__(
        self, snapshot: Callable[[], Mapping[str, object]] = _snapshot,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._snapshot = snapshot
        self._clock = clock
        self._tracker = PressureTracker()
        self._reserved_tracker = PressureTracker()
        self._reservations: frozenset[str] = frozenset()
        self._next = float("-inf")
        self._band = BAND_LOW

    def __call__(self) -> str:
        now = self._clock()
        if now >= self._next:
            self._refresh(now)
        # The orchestrator marks an inline/worker call active *before* dispatch.
        # Only the matching live host fence can claim that one reservation.
        agent = effect_fence.current_fleet_agent_id()
        if agent and agent in self._reservations and not effect_fence.check_all():
            return self._reserved_tracker.band
        return self._band

    def _refresh(self, now: float) -> None:
        try:
            data = self._snapshot()
        except (OSError, sqlite3.Error) as exc:
            raise DependencyUnavailable("fleet pressure unavailable") from exc
        active = data.get("active_model_calls")
        capacity = data.get("worker_slots_total")
        if type(capacity) is int and capacity == 0:
            capacity = data.get("running_agents")
        if type(active) is not int or type(capacity) is not int or active < 0 or capacity < 0:
            raise DependencyUnavailable("invalid fleet pressure totals")
        rows = data.get("agents")
        self._reservations = frozenset(
            row["id"] for row in rows
            if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            and row.get("status") == "running" and row.get("in_model_call") is True
            and not row.get("cancel_requested")
        ) if isinstance(rows, list) and active else frozenset()
        self._band = self._tracker.update(active, max(1, capacity), ts=now).band
        self._reserved_tracker.update(max(0, active - 1), max(1, capacity), ts=now)
        self._next = now + 1.0


class PressureGateway:
    """Synchronize one chain per composed gateway. Never hold its lock over inference."""

    def __init__(self, inner: ModelGateway, source: Callable[[], str]) -> None:
        self._inner = inner
        self._lock = Lock()

        def trusted_band() -> str:
            band = source()
            if band not in BANDS:
                raise DependencyUnavailable("unknown fleet pressure")
            return band

        self._chain = BackpressureChain(trusted_band)

    @property
    def inner(self) -> ModelGateway:
        return self._inner

    def pressure_counts(self) -> dict[str, int]:
        with self._lock:
            return self._chain.snapshot()

    def admit(self, context: OperationContext | None) -> None:
        # Retry identity comes from the host, never from model options or prompt text.
        key = context.correlation_id if context is not None else "unscoped"
        with self._lock:
            verdict = self._chain.check(key)
        if not verdict.admitted:
            raise CapacityExceeded("model admission deferred by fleet pressure")

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        self.admit(context)
        return self._inner.generate(request, context)

    def embed(self, texts: Sequence[str], context: OperationContext, **kwargs: Any) -> Sequence[Embedding]:
        self.admit(context)
        return self._inner.embed(texts, context, **kwargs)

    def stream(self, request: ModelRequest, context: OperationContext, **kwargs: Any) -> Any:
        inner_stream = getattr(self._inner, "stream", None)
        if not callable(inner_stream):
            raise AttributeError("stream")

        def _guarded_stream() -> Any:
            # Perform exactly one admission check immediately before transport execution.
            self.admit(context)
            source = inner_stream(request, context, **kwargs)
            yield from source

        return _guarded_stream()

    _GUARDED_OPTIONAL_METHODS = frozenset(
        {"generate_batch", "generate_strict_alias", "infill", "score", "rerank"}
    )

    def __getattr__(self, name: str) -> Any:
        # Keep optional capabilities optional. Pool attachment walks _inner directly.
        if name.startswith("_") or name == "attach_ollama_pool":
            raise AttributeError(name)
        method = getattr(self._inner, name)
        if not callable(method):
            return method
        if name not in self._GUARDED_OPTIONAL_METHODS:
            # Fail closed: never forward unknown callable methods without admission.
            raise AttributeError(name)

        def guarded(*args: Any, **kwargs: Any) -> object:
            index = 2 if name == "rerank" else 1
            context = kwargs.get("context", args[index] if len(args) > index else None)
            self.admit(context)
            return method(*args, **kwargs)

        return guarded
