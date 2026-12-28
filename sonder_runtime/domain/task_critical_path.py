"""Bounded, unit-time TaskLedger critical-path projection with incremental deltas.

No persistence, I/O, native DLLs, or dispatch. One serialized writer per
authenticated ``(account, project, goal)``. The caller must obtain the ledger
under that account and supply a committed contiguous revision. Supports
arbitrary status transitions (including completion and reopening) and leaf
subtask appends via dynamic finish/depth/4-word active-descendant reachability
bitmask propagation and finish-histogram horizon tracking.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

_DONE = frozenset(("completed", "succeeded", "done"))
_RUN = frozenset(("pending", "ready", "queued"))
_LIMIT = 256


def _status_class(status: str) -> int:
    if not isinstance(status, str) or not status.strip():
        raise ValueError("invalid task status")
    if status in _DONE:
        return 0
    if status in _RUN:
        return 2
    return 1


def _check_fanout(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("invalid fanout")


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
class CriticalPathProjection:
    """Immutable scoped critical-path snapshot bound to one revision."""

    scope: TaskScope
    revision: int
    critical_depth: int
    _names: tuple[str, ...]
    _index: Mapping[str, int]
    _finish: tuple[int, ...]
    _depths: tuple[int, ...]
    _unblocks: tuple[int, ...]
    _states: tuple[int, ...]

    def metrics(self, task_id: str) -> TaskMetrics:
        i = self._index[task_id]
        finish = self._finish[i]
        if not finish:
            return TaskMetrics(0, 0, 0, 0)
        start = finish - 1
        depth = self._depths[i]
        return TaskMetrics(
            start,
            depth,
            self.critical_depth - start - depth,
            self._unblocks[i],
        )

    def ready_items(self, max_fanout: int = 8) -> tuple[str, ...]:
        """Return ready task IDs ordered by slack asc, unblocks desc, ID asc."""
        _check_fanout(max_fanout)
        finish = self._finish
        depths = self._depths
        unblocks = self._unblocks
        states = self._states
        names = self._names
        horizon = self.critical_depth
        frontier = [
            i
            for i in range(len(names))
            if finish[i] == 1 and states[i] == 2
        ]
        # finish == 1 => start == 0 => slack == horizon - depth; ascending slack
        # is identical to descending depth.
        frontier.sort(
            key=lambda i: (horizon - depths[i], -unblocks[i], names[i])
        )
        return tuple(names[i] for i in frontier[:max_fanout])

    def dependency_batches(self, max_fanout: int = 8) -> tuple[tuple[str, ...], ...]:
        """Ranked remaining levels. Future levels do not confer eligibility."""
        _check_fanout(max_fanout)
        horizon = self.critical_depth
        groups: list[list[int]] = [[] for _ in range(horizon)]
        finish = self._finish
        depths = self._depths
        unblocks = self._unblocks
        names = self._names
        for i in range(len(names)):
            f = finish[i]
            if f:
                groups[f - 1].append(i)
        result: list[tuple[str, ...]] = []
        for level_idx, group in enumerate(groups):
            def _level_key(i: int, start: int = level_idx) -> tuple[int, int, str]:
                return (horizon - start - depths[i], -unblocks[i], names[i])

            group.sort(key=_level_key)
            for offset in range(0, len(group), max_fanout):
                result.append(tuple(names[i] for i in group[offset : offset + max_fanout]))
        return tuple(result)

    def to_dict(self, *, max_fanout: int = 8) -> dict[str, object]:
        """Return a JSON-compatible additive projection summary."""
        ready = self.ready_items(max_fanout=max_fanout)
        ordered_names = sorted(self._names)
        metrics_by_task = {
            task_id: {
                "earliest_start": (m := self.metrics(task_id)).earliest_start,
                "remaining_depth": m.depth,
                "total_slack": m.total_slack,
                "unblocks_count": m.unblocks_count,
            }
            for task_id in ordered_names
        }
        return {
            "schema": "sonder.task-critical-path.v1",
            "revision": self.revision,
            "critical_depth": self.critical_depth,
            "max_fanout": max_fanout,
            "ready_items": list(ready),
            "remaining_batches": [
                list(batch) for batch in self.dependency_batches(max_fanout=max_fanout)
            ],
            "metrics": metrics_by_task,
        }


def _bit_popcount_4w(w0: int, w1: int, w2: int, w3: int) -> int:
    return w0.bit_count() + w1.bit_count() + w2.bit_count() + w3.bit_count()


class _MutableDag:
    """Dynamic topological DAG with 4-word (256-bit) active-descendant masks."""

    __slots__ = (
        "names",
        "index",
        "parents",
        "children",
        "state",
        "finish",
        "depth",
        "unblocks",
        "reach0",
        "reach1",
        "reach2",
        "reach3",
        "hist",
        "horizon",
    )

    def __init__(self, ledger: TaskLedgerProtocol) -> None:
        items = ledger.items
        n = len(items)
        if not 1 <= n <= _LIMIT:
            raise ValueError("ledger size outside 1..256")
        raw_index = {t.task_id: i for i, t in enumerate(items)}
        if len(raw_index) != n or any(
            not isinstance(key, str) or not key.strip() for key in raw_index
        ):
            raise ValueError("invalid task identities")
        raw_children: list[list[int]] = [[] for _ in range(n)]
        incoming: list[int] = [0] * n
        for i, item in enumerate(items):
            deps = item.dependencies
            if len(deps) >= n or len(set(deps)) != len(deps):
                raise ValueError("invalid dependency list")
            for dep in deps:
                dep_idx = raw_index.get(dep)
                if dep_idx is None:
                    raise ValueError("missing dependency")
                raw_children[dep_idx].append(i)
            incoming[i] = len(deps)
        topo = [i for i in range(n) if incoming[i] == 0]
        for i in topo:
            for j in raw_children[i]:
                incoming[j] -= 1
                if incoming[j] == 0:
                    topo.append(j)
        if len(topo) != n:
            raise ValueError("task ledger dependency cycle")

        # Remap vertices into topological order so parent indices < child indices.
        remap = [0] * n
        self.names: list[str] = []
        self.index: dict[str, int] = {}
        self.state: list[int] = []
        for slot, orig in enumerate(topo):
            remap[orig] = slot
            name = items[orig].task_id
            self.names.append(name)
            self.index[name] = slot
            self.state.append(_status_class(items[orig].status))

        self.parents: list[list[int]] = [[] for _ in range(n)]
        self.children: list[list[int]] = [[] for _ in range(n)]
        for slot, orig in enumerate(topo):
            for dep in items[orig].dependencies:
                p = remap[raw_index[dep]]
                self.parents[slot].append(p)
                self.children[p].append(slot)

        self.finish: list[int] = [0] * n
        self.depth: list[int] = [0] * n
        self.unblocks: list[int] = [0] * n
        self.reach0: list[int] = [0] * n
        self.reach1: list[int] = [0] * n
        self.reach2: list[int] = [0] * n
        self.reach3: list[int] = [0] * n
        self.hist: list[int] = [0] * (_LIMIT + 1)
        self.horizon = 0

        for u in range(n):
            if self.state[u] == 0:
                self.finish[u] = 0
                continue
            best = 0
            for p in self.parents[u]:
                fp = self.finish[p]
                if fp > best:
                    best = fp
            fu = best + 1
            self.finish[u] = fu
            self.hist[fu] += 1
            if fu > self.horizon:
                self.horizon = fu

        for u in range(n - 1, -1, -1):
            if self.state[u] == 0:
                continue
            w0 = w1 = w2 = w3 = 0
            longest = 0
            for c in self.children[u]:
                if self.depth[c] > longest:
                    longest = self.depth[c]
                w0 |= self.reach0[c]
                w1 |= self.reach1[c]
                w2 |= self.reach2[c]
                w3 |= self.reach3[c]
            self.depth[u] = longest + 1
            self.unblocks[u] = _bit_popcount_4w(w0, w1, w2, w3)
            word = u >> 6
            bit = 1 << (u & 63)
            if word == 0:
                w0 |= bit
            elif word == 1:
                w1 |= bit
            elif word == 2:
                w2 |= bit
            else:
                w3 |= bit
            self.reach0[u] = w0
            self.reach1[u] = w1
            self.reach2[u] = w2
            self.reach3[u] = w3

    def _set_finish(self, u: int, new_f: int) -> None:
        old_f = self.finish[u]
        if old_f == new_f:
            return
        if old_f:
            self.hist[old_f] -= 1
        if new_f:
            self.hist[new_f] += 1
            if new_f > self.horizon:
                self.horizon = new_f
        self.finish[u] = new_f
        while self.horizon > 0 and self.hist[self.horizon] == 0:
            self.horizon -= 1

    def _recompute_finish_from(self, start: int) -> None:
        n = len(self.names)
        dirty = [False] * n
        dirty[start] = True
        for u in range(start, n):
            if not dirty[u]:
                continue
            if self.state[u] == 0:
                new_f = 0
            else:
                best = 0
                for p in self.parents[u]:
                    fp = self.finish[p]
                    if fp > best:
                        best = fp
                new_f = best + 1
            if new_f != self.finish[u]:
                self._set_finish(u, new_f)
                for c in self.children[u]:
                    dirty[c] = True

    def _recompute_ancestors_from(self, start: int) -> None:
        dirty = [False] * (start + 1)
        dirty[start] = True
        for u in range(start, -1, -1):
            if not dirty[u]:
                continue
            if self.state[u] == 0:
                new_d = 0
                w0 = w1 = w2 = w3 = 0
                new_u = 0
            else:
                longest = 0
                w0 = w1 = w2 = w3 = 0
                for c in self.children[u]:
                    if self.depth[c] > longest:
                        longest = self.depth[c]
                    w0 |= self.reach0[c]
                    w1 |= self.reach1[c]
                    w2 |= self.reach2[c]
                    w3 |= self.reach3[c]
                new_d = longest + 1
                new_u = _bit_popcount_4w(w0, w1, w2, w3)
                word = u >> 6
                bit = 1 << (u & 63)
                if word == 0:
                    w0 |= bit
                elif word == 1:
                    w1 |= bit
                elif word == 2:
                    w2 |= bit
                else:
                    w3 |= bit
            if (
                new_d != self.depth[u]
                or w0 != self.reach0[u]
                or w1 != self.reach1[u]
                or w2 != self.reach2[u]
                or w3 != self.reach3[u]
            ):
                self.depth[u] = new_d
                self.unblocks[u] = new_u
                self.reach0[u] = w0
                self.reach1[u] = w1
                self.reach2[u] = w2
                self.reach3[u] = w3
                for p in self.parents[u]:
                    dirty[p] = True

    def transition(self, slot: int, new_cls: int) -> None:
        old_cls = self.state[slot]
        if old_cls == new_cls:
            return
        self.state[slot] = new_cls
        if (old_cls == 0) != (new_cls == 0):
            # Completion or reopening toggles active path participation.
            self._recompute_finish_from(slot)
            self._recompute_ancestors_from(slot)

    def append_leaf(self, task_id: str, dep_slots: tuple[int, ...], cls: int) -> None:
        n = len(self.names)
        if n >= _LIMIT:
            raise ValueError("ledger size outside 1..256")
        self.names.append(task_id)
        self.index[task_id] = n
        self.state.append(cls)
        self.parents.append(list(dep_slots))
        self.children.append([])
        for p in dep_slots:
            self.children[p].append(n)
        self.finish.append(0)
        self.depth.append(0)
        self.unblocks.append(0)
        self.reach0.append(0)
        self.reach1.append(0)
        self.reach2.append(0)
        self.reach3.append(0)
        if cls != 0:
            best = 0
            for p in dep_slots:
                fp = self.finish[p]
                if fp > best:
                    best = fp
            self._set_finish(n, best + 1)
            self.depth[n] = 1
            self.unblocks[n] = 0
            word = n >> 6
            bit = 1 << (n & 63)
            if word == 0:
                self.reach0[n] = bit
            elif word == 1:
                self.reach1[n] = bit
            elif word == 2:
                self.reach2[n] = bit
            else:
                self.reach3[n] = bit
            for p in dep_slots:
                self._recompute_ancestors_from(p)

    def snapshot(self, scope: TaskScope, revision: int) -> CriticalPathProjection:
        return CriticalPathProjection(
            scope=scope,
            revision=revision,
            critical_depth=self.horizon,
            _names=tuple(self.names),
            _index=MappingProxyType(self.index.copy()),
            _finish=tuple(self.finish),
            _depths=tuple(self.depth),
            _unblocks=tuple(self.unblocks),
            _states=tuple(self.state),
        )


class TaskCriticalPathAnalyzer:
    """Single-writer incremental critical-path index with immutable published views."""

    def __init__(self, scope: TaskScope) -> None:
        self._scope = scope
        self._view: CriticalPathProjection | None = None
        self._dag: _MutableDag | None = None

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
        dag = _MutableDag(ledger)
        view = dag.snapshot(scope, revision)
        self._dag = dag
        self._view = view
        return view

    def current(self, scope: TaskScope, revision: int) -> CriticalPathProjection:
        self._authorize(scope, revision)
        if self._view is None or revision != self._view.revision:
            raise ValueError("projection unavailable")
        return self._view

    def transition(
        self, scope: TaskScope, task_id: str, new_status: str, revision: int
    ) -> CriticalPathProjection:
        """Apply any status transition (including reopen) incrementally."""
        self._authorize(scope, revision)
        old = self._view
        dag = self._dag
        if old is None or dag is None or revision != old.revision + 1:
            raise ValueError("expected contiguous revision")
        slot = dag.index.get(task_id)
        if slot is None:
            raise ValueError("unknown task")
        new_cls = _status_class(new_status)
        dag.transition(slot, new_cls)
        view = dag.snapshot(scope, revision)
        self._view = view
        return view

    def complete(
        self, scope: TaskScope, task_id: str, revision: int
    ) -> CriticalPathProjection:
        """Apply one committed source completion incrementally."""
        self._authorize(scope, revision)
        old = self._view
        dag = self._dag
        if old is None or dag is None or revision != old.revision + 1:
            raise ValueError("expected contiguous revision")
        slot = dag.index.get(task_id)
        if slot is None or dag.finish[slot] != 1:
            raise ValueError("completion needs an active source")
        dag.transition(slot, 0)
        view = dag.snapshot(scope, revision)
        self._view = view
        return view

    def append_leaf(
        self,
        scope: TaskScope,
        task_id: str,
        dependencies: tuple[str, ...],
        status: str,
        revision: int,
    ) -> CriticalPathProjection:
        """Append one validated leaf subtask incrementally (up to 256 vertices)."""
        self._authorize(scope, revision)
        old = self._view
        dag = self._dag
        if old is None or dag is None or revision != old.revision + 1:
            raise ValueError("expected contiguous revision")
        if (
            not isinstance(task_id, str)
            or not task_id.strip()
            or task_id in dag.index
            or type(dependencies) is not tuple
            or len(dependencies) > len(dag.names)
            or len(set(dependencies)) != len(dependencies)
        ):
            raise ValueError("invalid leaf")
        dep_slots_list: list[int] = []
        for dep in dependencies:
            p = dag.index.get(dep)
            if p is None:
                raise ValueError("missing dependency")
            dep_slots_list.append(p)
        cls = _status_class(status)
        dag.append_leaf(task_id, tuple(dep_slots_list), cls)
        view = dag.snapshot(scope, revision)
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
