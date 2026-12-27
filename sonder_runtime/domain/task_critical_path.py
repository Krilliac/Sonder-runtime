"""Bounded, unit-time TaskLedger critical-path projection. No persistence, I/O, or dispatch.

One serialized writer per authenticated ``(account, project, goal)``. The caller
must obtain the ledger under that account and supply a committed revision.
Rebuild on topology changes, out-of-order completions, or event gaps. A normal
single-source completion admits an exact O(log V) packed-maxima update.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

_DONE = frozenset(("completed", "succeeded", "done"))
_RUN = frozenset(("pending", "ready", "queued"))
_LIMIT = 256
_WIDTH = 10  # nine unsigned distance bits (0..256), one borrow guard
_GUARD = 1 << (_WIDTH - 1)
_LOW = _GUARD - 1


class TaskItemProtocol(Protocol):
    @property
    def task_id(self) -> str: ...

    @property
    def dependencies(self) -> tuple[str, ...]: ...

    @property
    def status(self) -> str: ...


class TaskLedgerProtocol(Protocol):
    @property
    def goal_id(self) -> str: ...

    @property
    def items(self) -> tuple[TaskItemProtocol, ...]: ...


@dataclass(frozen=True, slots=True)
class TaskScope:
    """Authenticated ``(account, project, goal)`` binding for one analyzer."""

    account: str
    project: str
    goal: str

    def __post_init__(self) -> None:
        if any(not v.strip() for v in (self.account, self.project, self.goal)):
            raise ValueError("missing task scope")


@dataclass(frozen=True, slots=True)
class TaskMetrics:
    """Unit-time critical-path metrics for one task."""

    earliest_start: int
    depth: int  # remaining longest path starting here, inclusive
    total_slack: int
    unblocks_count: int


@dataclass(frozen=True, slots=True)
class _Graph:
    names: tuple[str, ...]  # highest rank occupies the highest field
    index: Mapping[str, int]
    depths: tuple[int, ...]
    counts: tuple[int, ...]
    ones: int
    guards: int
    runnable: int


def _maximum(a: int, b: int, guards: int) -> int:
    """Elementwise maximum of unsigned fields without crossing a boundary."""
    if a == b or not b:
        return a
    if not a:
        return b
    ge = ((a | guards) - b) & guards
    if ge == guards:
        return a
    if not ge:
        return b
    mask = (ge >> (_WIDTH - 1)) * _LOW
    return b ^ ((a ^ b) & mask)


def _bucket(order: list[int], keys: list[int]) -> list[int]:
    buckets: list[list[int]] = [[] for _ in range(len(keys) + 1)]
    for i in order:
        buckets[keys[i]].append(i)
    return [i for bucket in buckets for i in bucket]


def _compile(ledger: TaskLedgerProtocol) -> tuple[_Graph, list[int], int]:
    items = ledger.items
    n = len(items)
    if not 1 <= n <= _LIMIT:
        raise ValueError("ledger size outside 1..256")
    ids = {t.task_id: i for i, t in enumerate(items)}
    if len(ids) != n or any(not key.strip() for key in ids):
        raise ValueError("invalid task identities")
    children: list[list[int]] = [[] for _ in items]
    incoming: list[int] = []
    for i, item in enumerate(items):
        deps = item.dependencies
        if len(deps) > n or len(set(deps)) != len(deps):
            raise ValueError("invalid dependency list")
        for dep in deps:
            if dep not in ids:
                raise ValueError("missing dependency")
            children[ids[dep]].append(i)
        incoming.append(len(deps))
    # Validate *all* edges, even those passing through terminal items.
    topo = [i for i in range(n) if not incoming[i]]
    for i in topo:
        for j in children[i]:
            incoming[j] -= 1
            if not incoming[j]:
                topo.append(j)
    if len(topo) != n:
        raise ValueError("task ledger dependency cycle")

    # Completed items break paths. Non-runnable unfinished items remain blockers.
    depths = [0] * n
    reach = [0] * n
    counts = [0] * n
    for i in reversed(topo):
        if items[i].status in _DONE:
            continue
        longest = seen = 0
        for j in children[i]:
            seen |= reach[j]
            if depths[j] > longest:
                longest = depths[j]
        depths[i] = longest + 1
        reach[i] = seen | (1 << i)
        counts[i] = seen.bit_count()

    # TaskLedger already guarantees ID order. Normalize other protocol adapters.
    order = list(range(n - 1, -1, -1))
    if any(items[i - 1].task_id > items[i].task_id for i in range(1, n)):
        order.sort(key=lambda k: items[k].task_id, reverse=True)
    order = _bucket(_bucket(order, counts), depths)
    names = tuple(items[i].task_id for i in order)
    index = {key: i for i, key in enumerate(names)}
    ones = ((1 << (_WIDTH * n)) - 1) // ((1 << _WIDTH) - 1)
    guards = ones * _GUARD
    runnable = 0
    base = 1 << (n - 1).bit_length()
    tree = [0] * (base * 2)
    # Row i holds longest path lengths from i to every reachable destination.
    masks = [0] * n
    for i in reversed(topo):
        if not depths[i]:
            continue
        slot = index[items[i].task_id]
        mask = 1 << (_WIDTH * slot)
        row = 0
        for j in children[i]:
            mask |= masks[j]
            row = _maximum(row, tree[base + index[items[j].task_id]], guards)
        tree[base + slot] = row + mask
        masks[i] = mask
        if items[i].status in _RUN:
            runnable |= _GUARD << (_WIDTH * slot)
    for i in range(base - 1, 0, -1):
        tree[i] = _maximum(tree[2 * i], tree[2 * i + 1], guards)
    graph = _Graph(
        names,
        MappingProxyType(index),
        tuple(depths[i] for i in order),
        tuple(counts[i] for i in order),
        ones,
        guards,
        runnable,
    )
    return graph, tree, base


@dataclass(frozen=True, slots=True)
class CriticalPathProjection:
    """Immutable scoped critical-path snapshot bound to one revision."""

    scope: TaskScope
    revision: int
    critical_depth: int
    _graph: _Graph
    _finish: int
    _sources: int

    def metrics(self, task_id: str) -> TaskMetrics:
        g = self._graph
        i = g.index[task_id]
        finish = (self._finish >> (_WIDTH * i)) & _LOW
        if not finish:
            return TaskMetrics(0, 0, 0, 0)
        start = finish - 1
        return TaskMetrics(
            start,
            g.depths[i],
            self.critical_depth - start - g.depths[i],
            g.counts[i],
        )

    def ready_items(self, max_fanout: int = 8) -> tuple[str, ...]:
        """Return ready task IDs ordered by slack asc, unblocks desc, ID asc."""
        _check_fanout(max_fanout)
        g = self._graph
        remaining = self._sources & g.runnable
        result: list[str] = []
        while remaining and len(result) < max_fanout:
            bit = remaining.bit_length() - 1
            result.append(g.names[bit // _WIDTH])
            remaining ^= 1 << bit
        return tuple(result)

    def dependency_batches(self, max_fanout: int = 8) -> tuple[tuple[str, ...], ...]:
        """Ranked remaining levels. Future levels do not confer eligibility."""
        _check_fanout(max_fanout)
        groups: list[list[str]] = [[] for _ in range(self.critical_depth)]
        for i in range(len(self._graph.names) - 1, -1, -1):
            finish = (self._finish >> (_WIDTH * i)) & _LOW
            if finish:
                groups[finish - 1].append(self._graph.names[i])
        return tuple(
            tuple(group[j : j + max_fanout])
            for group in groups
            for j in range(0, len(group), max_fanout)
        )

    def to_dict(self, *, max_fanout: int = 8) -> dict[str, object]:
        """Return a JSON-compatible additive projection summary."""
        ready = self.ready_items(max_fanout=max_fanout)
        metrics_by_task = {
            task_id: {
                "earliest_start": (m := self.metrics(task_id)).earliest_start,
                "remaining_depth": m.depth,
                "total_slack": m.total_slack,
                "unblocks_count": m.unblocks_count,
            }
            for task_id in self._graph.names
        }
        return {
            "schema": "sonder.task-critical-path.v1",
            "revision": self.revision,
            "critical_depth": self.critical_depth,
            "max_fanout": max_fanout,
            "ready_items": list(ready),
            "remaining_batches": [list(batch) for batch in self.dependency_batches(max_fanout=max_fanout)],
            "metrics": metrics_by_task,
        }


def _check_fanout(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("invalid fanout")


def _project(scope: TaskScope, rev: int, g: _Graph, finish: int) -> CriticalPathProjection:
    sources = (g.guards - (finish ^ g.ones)) & g.guards
    depth = g.depths[(sources.bit_length() - 1) // _WIDTH] if sources else 0
    return CriticalPathProjection(scope, rev, depth, g, finish, sources)


class TaskCriticalPathAnalyzer:
    """Single-writer index. Published immutable projections survive updates."""

    def __init__(self, scope: TaskScope) -> None:
        self._scope = scope
        self._view: CriticalPathProjection | None = None
        self._tree: list[int] = []
        self._base = 0

    def _authorize(self, scope: TaskScope, revision: int) -> None:
        if scope != self._scope:
            raise PermissionError("task scope mismatch")
        if type(revision) is not int or revision < 0:
            raise ValueError("invalid revision")

    def analyze(
        self, scope: TaskScope, ledger: TaskLedgerProtocol, revision: int
    ) -> CriticalPathProjection:
        """Install a fresh authoritative snapshot, including after an event gap."""
        self._authorize(scope, revision)
        if ledger.goal_id != scope.goal:
            raise PermissionError("goal mismatch")
        if self._view is not None and revision <= self._view.revision:
            raise ValueError("stale revision")
        graph, tree, base = _compile(ledger)
        view = _project(scope, revision, graph, tree[1])
        self._tree, self._base, self._view = tree, base, view
        return view

    def current(self, scope: TaskScope, revision: int) -> CriticalPathProjection:
        self._authorize(scope, revision)
        if self._view is None or revision != self._view.revision:
            raise ValueError("projection unavailable")
        return self._view

    def complete(
        self, scope: TaskScope, task_id: str, revision: int
    ) -> CriticalPathProjection:
        """Apply one committed source completion. No other active row visits it."""
        self._authorize(scope, revision)
        old = self._view
        if old is None or revision != old.revision + 1:
            raise ValueError("expected contiguous revision")
        g = old._graph
        i = g.index.get(task_id)
        if i is None or not old._sources & (_GUARD << (_WIDTH * i)):
            raise ValueError("completion needs an active source")
        tree = self._tree
        pos = self._base + i
        tree[pos] = 0
        pos //= 2
        while pos:
            tree[pos] = _maximum(tree[pos * 2], tree[pos * 2 + 1], g.guards)
            pos //= 2
        view = _project(scope, revision, g, tree[1])
        self._view = view
        return view


__all__ = [
    "CriticalPathProjection",
    "TaskCriticalPathAnalyzer",
    "TaskItemProtocol",
    "TaskLedgerProtocol",
    "TaskMetrics",
    "TaskScope",
]
