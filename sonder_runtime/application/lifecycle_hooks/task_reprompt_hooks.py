"""Bounded single-owner TaskLedger -> RePrompt hook coordinator.

Strictly scoped to one opaque ``project_key`` (principal + workspace + goal).
Designed to be serialized under ``RePromptWakeupService``'s owner lock and
persisted inside the versioned ``task_hooks`` section of ``RePromptJournal``
within the 128 KiB journal / 64-entry mailbox budget.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from sonder_runtime.domain.reprompt_wakeup import WakeupMessage

HookKind = Literal[
    "on_task_unblocked",
    "on_batch_ready",
    "on_task_failed",
    "on_all_complete",
]
KINDS: tuple[HookKind, ...] = (
    "on_task_unblocked",
    "on_batch_ready",
    "on_task_failed",
    "on_all_complete",
)
DONE = frozenset({"done", "completed", "succeeded"})
RUNNABLE = frozenset({"pending", "ready", "queued"})
FAILED = frozenset({"failed", "error"})
KNOWN_STATUSES = DONE | RUNNABLE | FAILED | {"in_progress", "cancelled", "blocked", "canceled"}
MAX_TASKS = 256
MAX_WATCHES = 32
MAX_MESSAGES = 64  # matches RePromptWakeupService._MAX_MAILBOX
MAX_CHECKPOINT_BYTES = 96 * 1024  # headroom inside 128 KiB RePromptJournal
SCHEMA_VERSION = "TRH3"
COMMANDS = frozenset(
    {
        "code_fix",
        "run_tests",
        "git_status",
        "commit",
        "next_task",
        "edit_file",
        "inspect_error",
        "read_file",
        "review_diff",
        "wait",
        "other",
        "inspect",
        "implement",
        "test",
        "ci_watch",
        "review",
        "doc_sync",
        "rerun",
        "diagnose",
        "ask_human",
        "build",
    }
)


class TaskLike(Protocol):
    @property
    def task_id(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def dependencies(self) -> tuple[str, ...]: ...


class LedgerLike(Protocol):
    @property
    def items(self) -> Sequence[TaskLike]: ...

    def ready_items(self, *, max_fanout: int = 8) -> Sequence[TaskLike]: ...

    def blocked_dependencies(self) -> Mapping[str, tuple[str, ...]]: ...

    def dependency_batches(self, *, max_fanout: int = 8) -> tuple[tuple[str, ...], ...]: ...


def _opaque(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise ValueError("identifier must be bounded text")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _natural(value: object, maximum: int = 1_000_000_000) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid bounded integer")
    return value


def _key(value: object) -> str:
    if not isinstance(value, str) or len(value) != 24:
        raise ValueError("invalid opaque identifier")
    if any(ch not in "0123456789abcdef" for ch in value):
        raise ValueError("invalid opaque identifier")
    return value


def _keys(value: object, limit: int = MAX_TASKS) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("invalid identifier list")
    keys = tuple(_key(item) for item in value)
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate identifier")
    return keys


def _kind(value: object) -> HookKind:
    if value not in KINDS:
        raise ValueError("invalid hook kind")
    return value


@dataclass(frozen=True, slots=True)
class HookWatch:
    """Actor-owned immutable registration bound to root, DAG, and cancel epochs."""

    watch_key: str
    kind: HookKind
    task_key: str | None
    generation: int
    root_epoch: int
    dag_epoch: int
    cancel_epoch: int


@dataclass(frozen=True, slots=True)
class WakeupDelivery:
    """Immutable acceptance record. Commands are suggestions only, never execution."""

    delivery_id: int
    kind: HookKind
    targets: tuple[str, ...]
    watch_key: str
    generation: int
    root_epoch: int
    dag_epoch: int
    cancel_epoch: int
    command: str


@dataclass(frozen=True, slots=True)
class ActionableNextView:
    """Immutable read-only snapshot for ``/tasks --next`` and ``status --next``."""

    active_ids: tuple[str, ...]
    ready_ids: tuple[str, ...]
    blocked_summary: tuple[tuple[str, tuple[str, ...]], ...]
    blocked_count: int | None
    dispatch_wave: tuple[str, ...]
    p6_commands: tuple[tuple[str, int], ...]
    watch_ids: tuple[str, ...]
    watch_count: int
    epochs: tuple[int, int, int]
    critical_depth: int | None = None
    critical_ready: tuple[tuple[str, int, int], ...] = ()

    def to_redacted_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "active": list(self.active_ids),
            "ready": list(self.ready_ids),
            "blocked_count": self.blocked_count,
            "blocked": [
                {"task": tid, "waits": list(deps)} for tid, deps in self.blocked_summary
            ],
            "dispatch_wave": list(self.dispatch_wave),
            "p6_hints": [{"action": a, "slot": s} for a, s in self.p6_commands],
            "watch_count": self.watch_count,
            "watches": list(self.watch_ids),
            "epochs": {
                "root_epoch": self.epochs[0],
                "dag_epoch": self.epochs[1],
                "cancel_epoch": self.epochs[2],
            },
        }
        if self.critical_depth is not None:
            payload["critical_depth"] = self.critical_depth
            payload["critical_ready"] = [
                {"task": tid, "total_slack": slack, "unblocks_count": unblocks}
                for tid, slack, unblocks in self.critical_ready
            ]
        return payload


class TaskRePromptHookBridge:
    """Bounded deterministic task-edge hook registry and outbox/inbox."""

    def __init__(self, project_id: str) -> None:
        self.project_key = _opaque(project_id)
        self.root_epoch = 0
        self.dag_epoch = 0
        self.cancel_epoch = 0
        self.revision = -1
        self.sequence = 0
        self.generation = 0
        self.watches: dict[str, HookWatch] = {}
        self.previous: dict[str, str] = {}
        self.previous_ready: tuple[str, ...] = ()
        self.outbox: list[WakeupDelivery] = []
        self.inbox: dict[int, WakeupDelivery] = {}
        self.superseded: set[int] = set()
        self.discarded_stale = 0
        self.critical_depth: int | None = None
        self.critical_ready: tuple[tuple[str, int, int], ...] = ()
        self.blocked_count: int | None = None
        self.blocked_summary: tuple[tuple[str, tuple[str, ...]], ...] = ()
        self.actionable_ready: tuple[str, ...] = ()

    @property
    def epochs(self) -> tuple[int, int, int]:
        return (self.root_epoch, self.dag_epoch, self.cancel_epoch)

    def register(self, watch_id: str, kind: HookKind, *, task_id: str | None = None) -> HookWatch:
        key = _opaque(watch_id)
        _kind(kind)
        if key not in self.watches and len(self.watches) >= MAX_WATCHES:
            raise ValueError("watch registry full")
        self.generation += 1
        watch = HookWatch(
            key,
            kind,
            _opaque(task_id) if task_id is not None else None,
            self.generation,
            self.root_epoch,
            self.dag_epoch,
            self.cancel_epoch,
        )
        self.watches[key] = watch
        return watch

    def cancel_watch(self, watch_id: str) -> bool:
        return self.watches.pop(_opaque(watch_id), None) is not None

    def clone(self) -> TaskRePromptHookBridge:
        """Return an independent copy for copy-on-write journal commits."""
        return TaskRePromptHookBridge.from_payload(self.to_payload())

    def cancel(self) -> None:
        self.cancel_epoch += 1
        self.watches.clear()

    def bump_dag(self) -> None:
        self.dag_epoch += 1
        self.watches.clear()
        self.revision = -1
        self.previous.clear()
        self.previous_ready = ()
        self.critical_depth = None
        self.critical_ready = ()
        self.blocked_count = None
        self.blocked_summary = ()
        self.actionable_ready = ()

    def sync_root_epoch(self, root_epoch: int) -> None:
        """Advance ``root_epoch`` in lockstep with outer service, clearing root-bound state (S-05)."""
        _natural(root_epoch)
        if root_epoch < self.root_epoch:
            raise ValueError("root epoch rollback refused")
        self.root_epoch = root_epoch
        self.watches.clear()
        self.outbox.clear()
        self.inbox.clear()
        self.superseded.clear()
        self.revision = -1
        self.previous.clear()
        self.previous_ready = ()
        self.critical_depth = None
        self.critical_ready = ()
        self.blocked_count = None
        self.blocked_summary = ()
        self.actionable_ready = ()

    def sync_recovery_epochs(self, root_epoch: int, dag_epoch: int, cancel_epoch: int) -> None:
        """Advance epochs on journal recovery, preserving only still-live entries."""
        _natural(root_epoch)
        _natural(dag_epoch)
        _natural(cancel_epoch)
        old_epochs = self.epochs
        self.root_epoch = root_epoch
        self.dag_epoch = dag_epoch
        self.cancel_epoch = cancel_epoch
        restamped_watches: dict[str, HookWatch] = {}
        for wid, w in self.watches.items():
            if (w.root_epoch, w.dag_epoch, w.cancel_epoch) == old_epochs:
                restamped_watches[wid] = HookWatch(
                    w.watch_key,
                    w.kind,
                    w.task_key,
                    w.generation,
                    root_epoch,
                    dag_epoch,
                    cancel_epoch,
                )
        self.watches = restamped_watches
        restamped_outbox: list[WakeupDelivery] = []
        for item in self.outbox:
            if (item.root_epoch, item.dag_epoch, item.cancel_epoch) == old_epochs and item.watch_key in self.watches:
                restamped_outbox.append(
                    WakeupDelivery(
                        item.delivery_id,
                        item.kind,
                        item.targets,
                        item.watch_key,
                        item.generation,
                        root_epoch,
                        dag_epoch,
                        cancel_epoch,
                        item.command,
                    )
                )
        self.outbox = restamped_outbox
        restamped_inbox: dict[int, WakeupDelivery] = {}
        for did, item in self.inbox.items():
            if (item.root_epoch, item.dag_epoch, item.cancel_epoch) == old_epochs and item.watch_key in self.watches:
                restamped_inbox[did] = WakeupDelivery(
                    item.delivery_id,
                    item.kind,
                    item.targets,
                    item.watch_key,
                    item.generation,
                    root_epoch,
                    dag_epoch,
                    cancel_epoch,
                    item.command,
                )
        self.inbox = restamped_inbox
        live = set(self.inbox) | {item.delivery_id for item in self.outbox}
        self.superseded &= live

    def _current(self, item: WakeupDelivery) -> bool:
        watch = self.watches.get(item.watch_key)
        return (
            item.root_epoch == self.root_epoch
            and item.dag_epoch == self.dag_epoch
            and item.cancel_epoch == self.cancel_epoch
            and watch is not None
            and watch.generation == item.generation
            and watch.root_epoch == self.root_epoch
            and watch.dag_epoch == self.dag_epoch
            and watch.cancel_epoch == self.cancel_epoch
            and watch.kind == item.kind
        )

    def observe(
        self,
        project_id: str,
        revision: int,
        ledger: LedgerLike,
        *,
        source_epochs: tuple[int, int, int],
    ) -> int:
        """Translate immutable scoped ledger revisions into deterministic wakeup edges.

        Failed tasks NEVER satisfy DAG prerequisites.  ``on_batch_ready`` emits
        at most eight actually dependency-ready tasks in ledger order.
        """
        if source_epochs != self.epochs or _opaque(project_id) != self.project_key:
            return 0
        _natural(revision)
        if revision <= self.revision:
            return 0
        if not 1 <= len(ledger.items) <= MAX_TASKS:
            raise ValueError("ledger item bound")
        states = {_opaque(item.task_id): item.status for item in ledger.items}
        if len(states) != len(ledger.items):
            raise ValueError("duplicate task identifier")
        if any(status not in KNOWN_STATUSES for status in states.values()):
            raise ValueError("unknown task status")
        ready = tuple(_opaque(item.task_id) for item in ledger.ready_items(max_fanout=MAX_TASKS))
        if len(set(ready)) != len(ready) or any(key not in states for key in ready):
            raise ValueError("invalid ready projection")
        edges: list[tuple[HookKind, tuple[str, ...]]] = []
        for key, status in sorted(states.items()):
            if status in FAILED and self.previous.get(key) not in FAILED:
                edges.append(("on_task_failed", (key,)))
        for key in ready:
            if key not in self.previous_ready and self.revision >= 0:
                edges.append(("on_task_unblocked", (key,)))
        if ready and ready[:8] != self.previous_ready[:8]:
            edges.append(("on_batch_ready", ready[:8]))
        if all(status in DONE for status in states.values()) and (
            not self.previous or not all(status in DONE for status in self.previous.values())
        ):
            edges.append(("on_all_complete", ()))
        messages: list[WakeupDelivery] = []
        sequence = self.sequence
        for kind, targets in edges:
            for key, watch in sorted(self.watches.items()):
                if (
                    watch.kind != kind
                    or watch.root_epoch != self.root_epoch
                    or watch.dag_epoch != self.dag_epoch
                    or watch.cancel_epoch != self.cancel_epoch
                    or (watch.task_key is not None and watch.task_key not in targets)
                ):
                    continue
                sequence += 1
                command = (
                    "inspect_error"
                    if kind == "on_task_failed"
                    else ("git_status" if kind == "on_all_complete" else "next_task")
                )
                messages.append(
                    WakeupDelivery(
                        sequence,
                        kind,
                        targets,
                        key,
                        watch.generation,
                        self.root_epoch,
                        self.dag_epoch,
                        self.cancel_epoch,
                        command,
                    )
                )
        if len(self.outbox) + len(messages) > MAX_MESSAGES:
            raise ValueError("outbox full; source revision remains unacknowledged")
        self.outbox.extend(messages)
        self.sequence = sequence
        self.previous = states
        self.previous_ready = ready
        self.revision = revision
        blocked = ledger.blocked_dependencies()
        self.blocked_count = len(blocked)
        self.blocked_summary = tuple(
            (_opaque(tid)[:8], tuple(_opaque(d)[:8] for d in deps[:3]))
            for tid, deps in sorted(blocked.items())[:3]
        )
        try:
            from sonder_runtime.domain.task_critical_path import (
                TaskCriticalPathAnalyzer,
                TaskLedgerProtocol,
                TaskScope,
            )

            goal_id = str(getattr(ledger, "goal_id", "") or self.project_key)
            scope = TaskScope(account="local", project=self.project_key, goal=goal_id)
            proj = TaskCriticalPathAnalyzer(scope).analyze(
                scope, cast(TaskLedgerProtocol, ledger), revision=revision
            )
            self.critical_depth = proj.critical_depth
            ranked_ids = proj.ready_items(max_fanout=8)
            self.actionable_ready = tuple(_opaque(tid)[:8] for tid in ranked_ids)
            self.critical_ready = tuple(
                (
                    _opaque(tid)[:8],
                    proj.metrics(tid).total_slack,
                    proj.metrics(tid).unblocks_count,
                )
                for tid in ranked_ids
            )
        except Exception:
            self.critical_depth = None
            self.critical_ready = ()
            self.actionable_ready = tuple(k[:8] for k in ready[:8])
        for pending in (*self.outbox, *self.inbox.values()):
            if self._current(pending) and not self._relevant(pending):
                self.superseded.add(pending.delivery_id)
        return len(messages)

    def _relevant(self, item: WakeupDelivery) -> bool:
        if item.delivery_id in self.superseded or not self._current(item):
            return False
        if item.kind == "on_task_failed":
            return len(item.targets) == 1 and self.previous.get(item.targets[0]) in FAILED
        if item.kind == "on_task_unblocked":
            return len(item.targets) == 1 and item.targets[0] in self.previous_ready
        if item.kind == "on_batch_ready":
            return bool(item.targets) and item.targets == self.previous_ready[:8]
        return bool(self.previous) and all(s in DONE for s in self.previous.values())

    def deliver_one(self) -> WakeupDelivery | None:
        """Accept the head outbox delivery into the inbox if still fenced and relevant."""
        if not self.outbox:
            return None
        item = self.outbox.pop(0)
        if not self._current(item):
            if item.delivery_id not in self.inbox:
                self.superseded.discard(item.delivery_id)
            self.discarded_stale += 1
            return None
        if item.delivery_id in self.inbox:
            return None
        if len(self.inbox) >= MAX_MESSAGES:
            self.outbox.insert(0, item)
            raise ValueError("inbox full; consumer acknowledgement required")
        self.inbox[item.delivery_id] = item
        return item

    def actionable_deliveries(self) -> tuple[WakeupDelivery, ...]:
        return tuple(item for item in self.inbox.values() if self._relevant(item))

    def wakeup(self, delivery_id: int, created_at: float) -> WakeupMessage | None:
        item = self.inbox.get(delivery_id)
        if item is None or not self._relevant(item):
            return None
        prompt = {
            "on_task_failed": "Inspect the failure before resuming dependent work.",
            "on_batch_ready": "Review the next dependency-ready wave.",
            "on_task_unblocked": "Review the newly unblocked task.",
            "on_all_complete": "Review the completed goal and verification evidence.",
        }[item.kind]
        label = item.kind + " " + " ".join(key[:8] for key in item.targets)
        return WakeupMessage(
            f"task-{self.project_key}-{delivery_id}",
            "task",
            item.watch_key,
            "wait.satisfied",
            prompt,
            label.strip(),
            created_at,
        )

    def acknowledge(self, delivery_id: int, epochs: tuple[int, int, int]) -> bool:
        if (
            epochs != self.epochs
            or delivery_id not in self.inbox
            or any(row.delivery_id == delivery_id for row in self.outbox)
        ):
            return False
        del self.inbox[delivery_id]
        self.superseded.discard(delivery_id)
        return True

    def to_payload(self) -> list[object]:
        def _msg(item: WakeupDelivery) -> list[object]:
            return [
                item.delivery_id,
                item.kind,
                list(item.targets),
                item.watch_key,
                item.generation,
                item.root_epoch,
                item.dag_epoch,
                item.cancel_epoch,
                item.command,
            ]

        payload: list[object] = [
            SCHEMA_VERSION,
            self.project_key,
            self.root_epoch,
            self.dag_epoch,
            self.cancel_epoch,
            self.revision,
            self.sequence,
            self.generation,
            [
                [w.watch_key, w.kind, w.task_key, w.generation, w.root_epoch, w.dag_epoch, w.cancel_epoch]
                for _, w in sorted(self.watches.items())
            ],
            dict(self.previous),
            list(self.previous_ready),
            [_msg(item) for item in self.outbox],
            [_msg(item) for item in self.inbox.values()],
            self.discarded_stale,
            sorted(self.superseded),
        ]
        has_actionable = (
            self.blocked_count is not None
            or bool(self.blocked_summary)
            or bool(self.actionable_ready)
        )
        if self.critical_depth is not None or has_actionable:
            payload.append(
                [
                    self.critical_depth,
                    [[tid, slack, unblocks] for tid, slack, unblocks in self.critical_ready[:8]],
                ]
                if self.critical_depth is not None
                else None
            )
        if has_actionable:
            payload.append([
                self.blocked_count,
                [[tid, list(deps[:3])] for tid, deps in self.blocked_summary[:3]],
                list(self.actionable_ready[:8]),
            ])
        return payload

    def dump(self) -> str:
        raw = json.dumps(self.to_payload(), separators=(",", ":"), sort_keys=True, allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_CHECKPOINT_BYTES:
            raise ValueError("checkpoint byte bound; apply backpressure")
        return raw

    @classmethod
    def from_payload(cls, value: object) -> TaskRePromptHookBridge:
        if not isinstance(value, list) or len(value) not in (15, 16, 17) or value[0] != SCHEMA_VERSION:
            raise ValueError("unsupported task_hooks checkpoint")
        data = cast(list[object], value)
        obj = cls.__new__(cls)
        obj.project_key = _key(data[1])
        obj.root_epoch = _natural(data[2])
        obj.dag_epoch = _natural(data[3])
        obj.cancel_epoch = _natural(data[4])
        if type(data[5]) is not int or not -1 <= data[5] <= 1_000_000_000:
            raise ValueError("invalid revision")
        obj.revision = data[5]
        obj.sequence = _natural(data[6])
        obj.generation = _natural(data[7])
        obj.watches = {}
        registrations = data[8]
        if not isinstance(registrations, list) or len(registrations) > MAX_WATCHES:
            raise ValueError("watch bound")
        for row in registrations:
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError("invalid watch")
            watch = HookWatch(
                _key(row[0]),
                _kind(row[1]),
                None if row[2] is None else _key(row[2]),
                _natural(row[3]),
                _natural(row[4]),
                _natural(row[5]),
                _natural(row[6]),
            )
            if (
                watch.watch_key in obj.watches
                or watch.generation > obj.generation
                or watch.root_epoch > obj.root_epoch
                or watch.dag_epoch > obj.dag_epoch
                or watch.cancel_epoch > obj.cancel_epoch
            ):
                raise ValueError("invalid watch generation")
            obj.watches[watch.watch_key] = watch
        previous = data[9]
        if not isinstance(previous, dict) or len(previous) > MAX_TASKS:
            raise ValueError("task bound")
        obj.previous = {}
        for k, status in previous.items():
            if not isinstance(status, str) or status not in KNOWN_STATUSES:
                raise ValueError("invalid status")
            obj.previous[_key(k)] = status
        obj.previous_ready = _keys(data[10])
        if any(k not in obj.previous for k in obj.previous_ready):
            raise ValueError("invalid ready checkpoint")

        def _messages(raw_list: object) -> list[WakeupDelivery]:
            if not isinstance(raw_list, list) or len(raw_list) > MAX_MESSAGES:
                raise ValueError("message bound")
            result: list[WakeupDelivery] = []
            ids: set[int] = set()
            for row in raw_list:
                if (
                    not isinstance(row, list)
                    or len(row) != 9
                    or type(row[8]) is not str
                    or row[8] not in COMMANDS
                ):
                    raise ValueError("invalid message")
                identifier = _natural(row[0])
                if identifier in ids or not 1 <= identifier <= obj.sequence:
                    raise ValueError("invalid message identifier")
                ids.add(identifier)
                msg = WakeupDelivery(
                    identifier,
                    _kind(row[1]),
                    _keys(row[2]),
                    _key(row[3]),
                    _natural(row[4]),
                    _natural(row[5]),
                    _natural(row[6]),
                    _natural(row[7]),
                    row[8],
                )
                if (
                    msg.generation > obj.generation
                    or msg.root_epoch > obj.root_epoch
                    or msg.dag_epoch > obj.dag_epoch
                    or msg.cancel_epoch > obj.cancel_epoch
                ):
                    raise ValueError("future message epoch")
                result.append(msg)
            return result

        obj.outbox = _messages(data[11])
        obj.inbox = {item.delivery_id: item for item in _messages(data[12])}
        for item in obj.outbox:
            if item.delivery_id in obj.inbox and item != obj.inbox[item.delivery_id]:
                raise ValueError("inconsistent replay message")
        obj.discarded_stale = _natural(data[13])
        retired = data[14]
        if not isinstance(retired, list) or len(retired) > 2 * MAX_MESSAGES:
            raise ValueError("invalid retirement set")
        obj.superseded = {_natural(entry) for entry in retired}
        live = set(obj.inbox) | {item.delivery_id for item in obj.outbox}
        if not obj.superseded <= live or retired != sorted(obj.superseded):
            raise ValueError("invalid retired identifier")
        obj.critical_depth = None
        obj.critical_ready = ()
        obj.blocked_count = None
        obj.blocked_summary = ()
        obj.actionable_ready = ()
        if len(data) >= 16 and data[15] is not None:
            cp_raw = data[15]
            if (
                not isinstance(cp_raw, list)
                or len(cp_raw) != 2
                or type(cp_raw[0]) is not int
                or not 0 <= cp_raw[0] <= MAX_TASKS
                or not isinstance(cp_raw[1], list)
                or len(cp_raw[1]) > 8
            ):
                raise ValueError("invalid critical path summary")
            parsed_ready: list[tuple[str, int, int]] = []
            for entry in cp_raw[1]:
                if (
                    not isinstance(entry, list)
                    or len(entry) != 3
                    or not isinstance(entry[0], str)
                    or not 1 <= len(entry[0]) <= 16
                    or any(ch not in "0123456789abcdef" for ch in entry[0])
                    or type(entry[1]) is not int
                    or not 0 <= entry[1] <= MAX_TASKS
                    or type(entry[2]) is not int
                    or not 0 <= entry[2] <= MAX_TASKS
                ):
                    raise ValueError("invalid critical path entry")
                parsed_ready.append((entry[0], entry[1], entry[2]))
            obj.critical_depth = cp_raw[0]
            obj.critical_ready = tuple(parsed_ready)
            obj.actionable_ready = tuple(tid[:8] for tid, _, _ in parsed_ready)
        if len(data) == 17:
            act_raw = data[16]
            if not isinstance(act_raw, list) or len(act_raw) != 3:
                raise ValueError("invalid actionable next summary")
            bc_raw, bsum_raw, aready_raw = act_raw
            if bc_raw is not None and (type(bc_raw) is not int or not 0 <= bc_raw <= MAX_TASKS):
                raise ValueError("invalid blocked_count")
            if not isinstance(bsum_raw, list) or len(bsum_raw) > 3:
                raise ValueError("invalid blocked_summary")
            parsed_bsum: list[tuple[str, tuple[str, ...]]] = []
            for bentry in bsum_raw:
                if (
                    not isinstance(bentry, list)
                    or len(bentry) != 2
                    or not isinstance(bentry[0], str)
                    or not 1 <= len(bentry[0]) <= 16
                    or any(ch not in "0123456789abcdef" for ch in bentry[0])
                    or not isinstance(bentry[1], list)
                    or len(bentry[1]) > 3
                    or any(
                        not isinstance(d, str)
                        or not 1 <= len(d) <= 16
                        or any(ch not in "0123456789abcdef" for ch in d)
                        for d in bentry[1]
                    )
                ):
                    raise ValueError("invalid blocked_summary entry")
                parsed_bsum.append((bentry[0], tuple(str(d) for d in bentry[1])))
            if (
                not isinstance(aready_raw, list)
                or len(aready_raw) > 8
                or any(
                    not isinstance(tid, str)
                    or not 1 <= len(tid) <= 16
                    or any(ch not in "0123456789abcdef" for ch in tid)
                    for tid in aready_raw
                )
            ):
                raise ValueError("invalid actionable_ready summary")
            obj.blocked_count = bc_raw
            obj.blocked_summary = tuple(parsed_bsum)
            if aready_raw:
                obj.actionable_ready = tuple(str(tid)[:8] for tid in aready_raw)
        return obj

    @classmethod
    def load(cls, raw: str) -> TaskRePromptHookBridge:
        if not isinstance(raw, str) or not raw.isascii() or len(raw) > MAX_CHECKPOINT_BYTES:
            raise ValueError("checkpoint byte bound")

        def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
            out = dict(pairs)
            if len(out) != len(pairs):
                raise ValueError("duplicate key")
            return out

        try:
            parsed: object = json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError) as exc:
            raise ValueError("invalid checkpoint") from exc
        return cls.from_payload(parsed)

    def snapshot_view(
        self,
        ledger: LedgerLike | None,
        *,
        p6_commands: Sequence[tuple[str, int]] = (),
        max_fanout: int = 8,
    ) -> ActionableNextView:
        """Strictly read-only immutable view; never mutates epochs, outbox, or inbox."""
        critical_depth: int | None = None
        critical_ready: tuple[tuple[str, int, int], ...] = ()
        blocked_count: int | None
        if ledger is not None:
            ready = ledger.ready_items(max_fanout=max_fanout)
            blocked = ledger.blocked_dependencies()
            active = [item for item in ledger.items if item.status == "in_progress"]
            active_ids = tuple(_opaque(item.task_id)[:8] for item in active[:3])
            ready_ids = tuple(_opaque(item.task_id)[:8] for item in ready)
            blocked_summary = tuple(
                (_opaque(tid)[:8], tuple(_opaque(d)[:8] for d in deps[:3]))
                for tid, deps in sorted(blocked.items())[:3]
            )
            blocked_count = len(blocked)
            try:
                from sonder_runtime.domain.task_critical_path import (
                    TaskCriticalPathAnalyzer,
                    TaskLedgerProtocol,
                    TaskScope,
                )

                goal_id = str(getattr(ledger, "goal_id", "") or self.project_key)
                scope = TaskScope(account="local", project=self.project_key, goal=goal_id)
                proj = TaskCriticalPathAnalyzer(scope).analyze(
                    scope, cast(TaskLedgerProtocol, ledger), revision=0
                )
                critical_depth = proj.critical_depth
                ranked_ids = proj.ready_items(max_fanout=max_fanout)
                ready_ids = tuple(_opaque(tid)[:8] for tid in ranked_ids)
                critical_ready = tuple(
                    (
                        _opaque(tid)[:8],
                        proj.metrics(tid).total_slack,
                        proj.metrics(tid).unblocks_count,
                    )
                    for tid in ranked_ids
                )
            except Exception:
                critical_depth = None
                critical_ready = ()
        else:
            active_ids = ()
            ordered_ready = (
                self.actionable_ready
                or tuple(tid for tid, _, _ in self.critical_ready)
                or self.previous_ready
            )
            ready_ids = tuple(k[:8] for k in ordered_ready[:max_fanout])
            blocked_summary = self.blocked_summary[:3]
            blocked_count = self.blocked_count
            critical_depth = self.critical_depth
            critical_ready = self.critical_ready[:max_fanout]
        safe_cmds: list[tuple[str, int]] = []
        for action, slot in p6_commands[:3]:
            if action in COMMANDS and type(slot) is int and 0 <= slot <= 2047:
                safe_cmds.append((action, slot))
        watch_ids = tuple(w.watch_key[:8] for _, w in sorted(self.watches.items())[:4])
        return ActionableNextView(
            active_ids=active_ids,
            ready_ids=ready_ids,
            blocked_summary=blocked_summary,
            blocked_count=blocked_count,
            dispatch_wave=ready_ids,
            p6_commands=tuple(safe_cmds),
            watch_ids=watch_ids,
            watch_count=len(self.watches),
            epochs=self.epochs,
            critical_depth=critical_depth,
            critical_ready=critical_ready,
        )


def format_actionable_next_panel(
    view: ActionableNextView | None = None,
    *,
    ledger: LedgerLike | None = None,
    ranked_commands: Sequence[tuple[str, int]] = (),
    active_watches: Sequence[str] = (),
    max_fanout: int = 8,
) -> str:
    """Format the compact redacted actionable-next operator panel."""
    if view is None:
        if ledger is None or not 1 <= max_fanout <= 8 or not 1 <= len(ledger.items) <= MAX_TASKS:
            return "Sonder actionable next\nStatus unavailable"
        ready = ledger.ready_items(max_fanout=max_fanout)
        blocked = ledger.blocked_dependencies()
        active = [item for item in ledger.items if item.status == "in_progress"]
        view = ActionableNextView(
            active_ids=tuple(_opaque(item.task_id)[:8] for item in active[:3]),
            ready_ids=tuple(_opaque(item.task_id)[:8] for item in ready),
            blocked_summary=tuple(
                (_opaque(tid)[:8], tuple(_opaque(d)[:8] for d in deps[:3]))
                for tid, deps in sorted(blocked.items())[:3]
            ),
            blocked_count=len(blocked),
            dispatch_wave=tuple(_opaque(item.task_id)[:8] for item in ready),
            p6_commands=tuple(
                (a, s)
                for a, s in ranked_commands[:3]
                if a in COMMANDS and type(s) is int and 0 <= s <= 2047
            ),
            watch_ids=tuple(_opaque(w)[:8] for w in active_watches[:4]),
            watch_count=len(active_watches),
            epochs=(0, 0, 0),
        )
    blocked_part = ", ".join(
        f"{tid} waits {','.join(deps)}" for tid, deps in view.blocked_summary
    )
    cmds_part = " | ".join(f"{a} slot={s}" for a, s in view.p6_commands) or "none"
    rows = [
        "Sonder actionable next",
        "Active " + (", ".join(view.active_ids) or "none"),
        "Ready " + (", ".join(view.ready_ids) or "none"),
        f"Blocked {'unknown' if view.blocked_count is None else view.blocked_count}"
        + (f" | {blocked_part}" if blocked_part else ""),
        "Dispatch wave " + (",".join(view.dispatch_wave) or "none"),
        "P6 " + cmds_part,
        f"Watches {view.watch_count}" + (f" | {', '.join(view.watch_ids)}" if view.watch_ids else ""),
    ]
    if view.critical_depth is not None:
        cp_part = ", ".join(
            f"{tid}(s={slack},u={unblocks})" for tid, slack, unblocks in view.critical_ready[:4]
        )
        rows.append(
            f"Critical depth={view.critical_depth}" + (f" | {cp_part}" if cp_part else "")
        )
    rows.append("Commands /tasks --next | /next | /reprompt | /watch")
    return "\n".join(rows)


__all__ = [
    "ActionableNextView",
    "COMMANDS",
    "DONE",
    "FAILED",
    "HookKind",
    "HookWatch",
    "KINDS",
    "KNOWN_STATUSES",
    "LedgerLike",
    "MAX_CHECKPOINT_BYTES",
    "MAX_MESSAGES",
    "MAX_TASKS",
    "MAX_WATCHES",
    "RUNNABLE",
    "SCHEMA_VERSION",
    "TaskLike",
    "TaskRePromptHookBridge",
    "WakeupDelivery",
    "format_actionable_next_panel",
]
