"""Pure bounded declarative RePrompt recipes for a serialized owner.

Ported from Wave-23 ``lane05`` (``reprompt_recipes.py``). All mutable state
belongs to one engine and one owner thread. No function opens files, starts
watchers, runs commands, or uses a clock. The host authenticates scope, supplies
committed snapshots, and persists ``dump`` atomically under the RePrompt owner
lock before publishing events. Identifiers leave this boundary only as digests.
The supplied redactor is trusted and must fail closed.
"""
from __future__ import annotations

import hashlib
import json
import shlex
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, cast

RecipeKind = Literal[
    "when_all_ready_wave_done",
    "when_critical_blocker_cleared",
    "when_verifier_gate_fails_twice",
    "periodic_goal_checkpoint",
    "when_idle_prewarm_prefix",
]
HookKind = Literal[
    "on_task_unblocked",
    "on_batch_ready",
    "on_task_failed",
    "on_all_complete",
]
KINDS: tuple[RecipeKind, ...] = (
    "when_all_ready_wave_done",
    "when_critical_blocker_cleared",
    "when_verifier_gate_fails_twice",
    "periodic_goal_checkpoint",
    "when_idle_prewarm_prefix",
)
DONE = frozenset(("done", "completed", "succeeded"))
RUNNABLE = frozenset(("pending", "ready", "queued"))
STATUSES = DONE | RUNNABLE | {
    "in_progress",
    "blocked",
    "failed",
    "error",
    "cancelled",
    "canceled",
}
MAX_JOURNAL_BYTES = 128 * 1024
MAX_RECIPES = 16
MAX_EVENTS = 64
MAX_TASKS = 256
MAX_COUNTER = 1_000_000_000
DEFAULT_JOURNAL_RESERVE_BYTES = 96 * 1024
Epochs = tuple[int, int, int]


def _key(value: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 4096
        or not value.strip()
        or len(value.encode("utf-8")) > 4096
    ):
        raise ValueError("identifier must be bounded text")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _digest(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 24
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise ValueError("invalid identifier digest")
    return value


def _integer(value: object, low: int = 0) -> int:
    if type(value) is not int or not low <= value <= MAX_COUNTER:
        raise ValueError("invalid bounded integer")
    return value


def _epochs(value: object) -> Epochs:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("invalid epochs")
    return (_integer(value[0]), _integer(value[1]), _integer(value[2]))


def _kind(value: object) -> RecipeKind:
    if not isinstance(value, str) or value not in KINDS:
        raise ValueError("unknown recipe kind")
    return value


@dataclass(frozen=True, slots=True)
class RecipeScope:
    principal: str
    project: str
    goal: str

    def key(self) -> str:
        for value in (self.principal, self.project, self.goal):
            _key(value)
        return _key(
            json.dumps((self.principal, self.project, self.goal), separators=(",", ":"))
        )


@dataclass(frozen=True, slots=True)
class RecipeSpec:
    recipe_id: str
    kind: RecipeKind
    task_ids: tuple[str, ...] = ()
    interval_ticks: int = 10
    summary: str = ""


@dataclass(frozen=True, slots=True)
class RecipeTask:
    task_id: str
    status: str
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecipeSnapshot:
    revision: int
    tasks: tuple[RecipeTask, ...]
    ready_ids: tuple[str, ...]
    critical_blocker_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecipeEvent:
    sequence: int
    recipe_key: str
    kind: RecipeKind
    epochs: Epochs
    action: str
    summary: str
    scope_key: str


@dataclass(frozen=True, slots=True)
class WatchPlan:
    """An edge notification hint. Engine conditions require the full snapshot."""

    watch_id: str
    kind: HookKind


class TaskBridgePort(Protocol):
    @property
    def project_key(self) -> str: ...

    @property
    def epochs(self) -> Epochs: ...

    def register(
        self, watch_id: str, kind: HookKind, *, task_id: str | None = None
    ) -> object: ...

    def cancel_watch(self, watch_id: str) -> bool: ...


@dataclass(slots=True)
class _State:
    key: str
    kind: RecipeKind
    tasks: tuple[str, ...]
    interval: int
    summary: str
    wave: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    last_attempt: int = -1
    failures: int = 0
    escalated: bool = False
    next_tick: int = 0

    def payload(self) -> list[object]:
        return [
            self.key,
            self.kind,
            list(self.tasks),
            self.interval,
            self.summary,
            list(self.wave),
            list(self.blockers),
            self.last_attempt,
            self.failures,
            self.escalated,
            self.next_tick,
        ]


def _keys(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_TASKS:
        raise ValueError("invalid bounded identifier list")
    result = tuple(_digest(item) for item in value)
    if len(set(result)) != len(result):
        raise ValueError("duplicate identifier")
    return result


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate journal field")
    return result


class RePromptRecipeEngine:
    """One principal, project, and goal. Host serializes every operation.

    Operations allocate bounded tuples and copy at most sixteen recipe states.
    No shell action is representable. ``ask_human`` and ``next_task`` are
    suggested actions only.
    """

    def __init__(
        self,
        scope: RecipeScope,
        epochs: Epochs,
        redactor: Callable[[str], str],
        *,
        journal_reserve_bytes: int = DEFAULT_JOURNAL_RESERVE_BYTES,
    ) -> None:
        self._scope = scope
        self._scope_key = scope.key()
        self._epochs = _epochs(epochs)
        self._redactor = redactor
        self._journal_reserve = _integer(journal_reserve_bytes)
        if self._journal_reserve >= MAX_JOURNAL_BYTES:
            raise ValueError("journal reservation leaves no recipe space")
        self._states: dict[str, _State] = {}
        self._outbox: list[RecipeEvent] = []
        self._revision = -1
        self._tick = 0
        self._sequence = 0

    @property
    def scope(self) -> RecipeScope:
        return self._scope

    @property
    def scope_key(self) -> str:
        return self._scope_key

    @property
    def bridge_project_id(self) -> str:
        return "recipes-" + self._scope_key

    @property
    def epochs(self) -> Epochs:
        return self._epochs

    @property
    def journal_reserve_bytes(self) -> int:
        return self._journal_reserve

    @property
    def recipe_count(self) -> int:
        return len(self._states)

    def clone(self) -> RePromptRecipeEngine:
        """Return an independent deep copy for copy-on-write journal commits."""
        return RePromptRecipeEngine.load(
            self._scope,
            self._epochs,
            self._redactor,
            self.dump(self._scope, self._epochs),
            journal_reserve_bytes=self._journal_reserve,
        )

    def sync_root_epoch(self, new_root_epoch: int, *, new_project: str | None = None) -> None:
        """Advance ``root_epoch`` in lockstep with outer service, clearing stale runtime state."""
        advanced = _integer(new_root_epoch)
        if advanced < self._epochs[0]:
            raise ValueError("root epoch rollback refused")
        if new_project is not None:
            _key(new_project)
            self._scope = RecipeScope(self._scope.principal, new_project, self._scope.goal)
            self._scope_key = self._scope.key()
        self._epochs = (advanced, self._epochs[1], self._epochs[2])
        self._outbox = []
        for state in self._states.values():
            state.wave = ()
            state.blockers = ()
            state.last_attempt = -1
            state.failures = 0
            state.escalated = False
            state.next_tick = state.interval
        self._revision = -1
        self._tick = 0

    def sync_recovery_epochs(self, recovery_epochs: Epochs) -> None:
        """Advance all three epochs on recovery and clear stale epoch-bound messages."""
        advanced = _epochs(recovery_epochs)
        if any(new < old for new, old in zip(advanced, self._epochs, strict=True)):
            raise ValueError("recovery must not roll back epochs")
        self._epochs = advanced
        self._outbox = []
        for state in self._states.values():
            state.wave = ()
            state.blockers = ()
            state.last_attempt = -1
            state.failures = 0
            state.escalated = False
            state.next_tick = state.interval
        self._revision = -1
        self._tick = 0

    def _authorize(self, scope: RecipeScope, epochs: Epochs) -> None:
        if scope.key() != self._scope_key or _epochs(epochs) != self._epochs:
            raise PermissionError("recipe scope or epoch mismatch")

    def _scrub(self, value: str) -> str:
        if (
            not isinstance(value, str)
            or len(value) > 4096
            or len(value.encode("utf-8")) > 4096
        ):
            raise ValueError("summary byte bound")
        try:
            result = self._redactor(value)
            normalized = " ".join(
                "".join(
                    " " if unicodedata.category(c).startswith("C") else c for c in result
                ).split()
            )
            result = self._redactor(normalized)
        except Exception:
            raise ValueError("redaction failed") from None
        if not isinstance(result, str) or len(result.encode("utf-8")) > 2048:
            raise ValueError("redacted summary byte bound")
        if (
            "[REDACTION_FAILED]" in result
            or any(unicodedata.category(c).startswith("C") for c in result)
            or "\u2028" in result
            or "\u2029" in result
        ):
            raise ValueError("redaction failed")
        return result

    def _safe_dump(
        self,
        states: dict[str, _State],
        events: list[RecipeEvent],
        revision: int,
        tick: int,
        sequence: int,
    ) -> str:
        recipes: list[list[object]] = []
        for key in sorted(states):
            row = states[key].payload()
            row[4] = self._scrub(states[key].summary)
            recipes.append(row)
        payload: dict[str, object] = {
            "schema": "RPR1",
            "scope": self._scope_key,
            "epochs": list(self._epochs),
            "reserved_bytes": self._journal_reserve,
            "revision": revision,
            "tick": tick,
            "sequence": sequence,
            "recipes": recipes,
            "outbox": [
                [
                    e.sequence,
                    e.recipe_key,
                    e.kind,
                    list(e.epochs),
                    e.action,
                    self._scrub(e.summary),
                    e.scope_key,
                ]
                for e in events
            ],
        }
        raw = json.dumps(
            payload,
            separators=(",", ":"),
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )
        if len(raw.encode("ascii")) + self._journal_reserve > MAX_JOURNAL_BYTES:
            raise ValueError("recipe journal full")
        return raw

    def add(self, scope: RecipeScope, epochs: Epochs, spec: RecipeSpec) -> str:
        self._authorize(scope, epochs)
        key = _key(spec.recipe_id)
        kind = _kind(spec.kind)
        if key in self._states:
            raise ValueError("recipe already exists")
        if len(self._states) >= MAX_RECIPES or len(spec.task_ids) > MAX_TASKS:
            raise ValueError("recipe bound")
        tasks = tuple(_key(t) for t in spec.task_ids)
        if len(set(tasks)) != len(tasks):
            raise ValueError("duplicate task")
        if (
            kind in ("when_critical_blocker_cleared", "when_verifier_gate_fails_twice")
            and len(tasks) != 1
        ):
            raise ValueError("recipe requires one task")
        if kind in ("periodic_goal_checkpoint", "when_idle_prewarm_prefix") and tasks:
            raise ValueError("recipe uses session or goal scope")
        interval = _integer(spec.interval_ticks, 1)
        if kind != "periodic_goal_checkpoint" and interval != 10:
            raise ValueError("interval is only supported for checkpoints")
        next_tick = _integer(self._tick + interval)
        state = _State(
            key, kind, tasks, interval, self._scrub(spec.summary), next_tick=next_tick
        )
        candidate = dict(self._states)
        candidate[key] = state
        self._safe_dump(
            candidate, self._outbox, self._revision, self._tick, self._sequence
        )
        self._states = candidate
        return key

    def remove(self, scope: RecipeScope, epochs: Epochs, recipe_id: str) -> bool:
        self._authorize(scope, epochs)
        key = recipe_id if recipe_id in self._states else _key(recipe_id)
        if key not in self._states:
            return False
        del self._states[key]
        self._outbox = [event for event in self._outbox if event.recipe_key != key]
        return True

    def _plans(self, state: _State) -> tuple[WatchPlan, ...]:
        kinds: tuple[HookKind, ...]
        if state.kind == "when_all_ready_wave_done":
            kinds = ("on_task_unblocked", "on_all_complete")
        elif state.kind == "when_critical_blocker_cleared":
            kinds = ("on_task_unblocked",)
        elif state.kind == "when_verifier_gate_fails_twice":
            kinds = ("on_task_failed",)
        else:
            kinds = ()
        return tuple(
            WatchPlan("recipe-" + state.key + "-" + kind, kind) for kind in kinds
        )

    def compile_watches(self, scope: RecipeScope, epochs: Epochs) -> tuple[WatchPlan, ...]:
        self._authorize(scope, epochs)
        return tuple(
            plan for key in sorted(self._states) for plan in self._plans(self._states[key])
        )

    def attach_bridge(
        self, scope: RecipeScope, epochs: Epochs, bridge: TaskBridgePort
    ) -> tuple[str, ...]:
        """Install on a host-owned bridge clone, then atomically commit both."""
        self._authorize(scope, epochs)
        if bridge.project_key != _key(self.bridge_project_id) or bridge.epochs != self._epochs:
            raise PermissionError("bridge scope or epoch mismatch")
        plans = self.compile_watches(scope, epochs)
        for plan in plans:
            bridge.register(plan.watch_id, plan.kind)
        return tuple(plan.watch_id for plan in plans)

    def detach_recipe_watches(
        self,
        scope: RecipeScope,
        epochs: Epochs,
        recipe_id: str,
        bridge: TaskBridgePort,
    ) -> int:
        self._authorize(scope, epochs)
        if bridge.project_key != _key(self.bridge_project_id) or bridge.epochs != self._epochs:
            raise PermissionError("bridge scope or epoch mismatch")
        key = recipe_id if recipe_id in self._states else _key(recipe_id)
        state = self._states.get(key)
        if state is None:
            return 0
        return sum(bridge.cancel_watch(plan.watch_id) for plan in self._plans(state))

    def _event(
        self, state: _State, sequence: int, text: str, action: str
    ) -> RecipeEvent:
        return RecipeEvent(
            _integer(sequence, 1),
            state.key,
            state.kind,
            self._epochs,
            action,
            self._scrub(text + (" " + state.summary if state.summary else "")),
            self._scope_key,
        )

    def observe(
        self,
        scope: RecipeScope,
        epochs: Epochs,
        snapshot: RecipeSnapshot,
        *,
        tick: int,
    ) -> tuple[RecipeEvent, ...]:
        self._authorize(scope, epochs)
        revision = _integer(snapshot.revision)
        now = _integer(tick)
        if revision <= self._revision or now < self._tick:
            raise ValueError("stale snapshot or clock")
        if not 1 <= len(snapshot.tasks) <= MAX_TASKS:
            raise ValueError("task count bound")
        states = {_key(t.task_id): t.status for t in snapshot.tasks}
        if len(states) != len(snapshot.tasks) or any(
            s not in STATUSES for s in states.values()
        ):
            raise ValueError("invalid task snapshot")
        expected_ready: set[str] = set()
        dependencies: dict[str, tuple[str, ...]] = {}
        for task in snapshot.tasks:
            key = _key(task.task_id)
            if len(task.dependencies) > MAX_TASKS:
                raise ValueError("task dependency bound")
            deps = tuple(_key(dep) for dep in task.dependencies)
            if (
                len(deps) > MAX_TASKS
                or len(set(deps)) != len(deps)
                or any(dep not in states for dep in deps)
            ):
                raise ValueError("invalid task dependencies")
            dependencies[key] = deps
            if task.status in RUNNABLE and all(states[dep] in DONE for dep in deps):
                expected_ready.add(key)
        incoming = {key: len(deps) for key, deps in dependencies.items()}
        children: dict[str, list[str]] = {key: [] for key in states}
        for key, deps in dependencies.items():
            for dep in deps:
                children[dep].append(key)
        queue = [key for key, count in incoming.items() if count == 0]
        for key in queue:
            for child in children[key]:
                incoming[child] -= 1
                if incoming[child] == 0:
                    queue.append(child)
        if len(queue) != len(states):
            raise ValueError("cyclic task snapshot")
        if (
            len(snapshot.ready_ids) > MAX_TASKS
            or len(snapshot.critical_blocker_ids) > MAX_TASKS
        ):
            raise ValueError("projection bound")
        ready = tuple(_key(t) for t in snapshot.ready_ids)
        critical = tuple(_key(t) for t in snapshot.critical_blocker_ids)
        if len(set(ready)) != len(ready) or set(ready) != expected_ready:
            raise ValueError("inexact ready projection")
        if len(set(critical)) != len(critical) or any(t not in states for t in critical):
            raise ValueError("invalid critical projection")
        candidate: dict[str, _State] = {}
        emitted: list[RecipeEvent] = []
        for key, old in self._states.items():
            state = _State(
                old.key,
                old.kind,
                old.tasks,
                old.interval,
                old.summary,
                old.wave,
                old.blockers,
                old.last_attempt,
                old.failures,
                old.escalated,
                old.next_tick,
            )
            if any(task not in states for task in state.tasks):
                raise ValueError("registered task absent from snapshot")
            text = ""
            if state.kind == "when_all_ready_wave_done":
                if state.wave and all(states.get(t) in DONE for t in state.wave):
                    text = "Ready wave completed. Review verification evidence and the next wave."
                    state.wave = ()
                if not state.wave:
                    state.wave = tuple(
                        t for t in ready if not state.tasks or t in state.tasks
                    )
            elif state.kind == "when_critical_blocker_cleared":
                if any(
                    t in expected_ready or states.get(t) in DONE for t in state.blockers
                ):
                    text = "Critical blocker cleared. Review newly available work."
                state.blockers = tuple(
                    t
                    for t in state.tasks
                    if t in critical
                    and states[t] not in DONE
                    and t not in expected_ready
                )
            elif state.kind == "periodic_goal_checkpoint" and now >= state.next_tick:
                text = "Goal checkpoint due. Review progress, remaining work and verification."
                state.next_tick = _integer(now + state.interval)
            if text:
                emitted.append(
                    self._event(
                        state, self._sequence + len(emitted) + 1, text, "next_task"
                    )
                )
            candidate[key] = state
        events = self._outbox + emitted
        if len(events) > MAX_EVENTS:
            raise ValueError("recipe outbox full")
        sequence = self._sequence + len(emitted)
        self._safe_dump(candidate, events, revision, now, sequence)
        self._states, self._outbox = candidate, events
        self._revision, self._tick, self._sequence = revision, now, sequence
        return tuple(emitted)

    def verifier_result(
        self,
        scope: RecipeScope,
        epochs: Epochs,
        recipe_id: str,
        *,
        task_id: str,
        attempt: int,
        passed: bool,
        summary: str = "",
    ) -> tuple[RecipeEvent, ...]:
        self._authorize(scope, epochs)
        key = recipe_id if recipe_id in self._states else _key(recipe_id)
        old = self._states.get(key)
        if old is None or old.kind != "when_verifier_gate_fails_twice":
            raise ValueError("verifier recipe unavailable")
        if old.tasks != (_key(task_id),):
            raise PermissionError("wrong verifier gate")
        current_attempt = _integer(attempt)
        if current_attempt <= old.last_attempt or type(passed) is not bool:
            raise ValueError("stale or invalid verifier attempt")
        clean_summary = self._scrub(summary)
        if old.last_attempt >= 0 and current_attempt != old.last_attempt + 1:
            raise ValueError("missing verifier result")
        failures = 0 if passed else min(2, old.failures + 1)
        state = _State(
            old.key,
            old.kind,
            old.tasks,
            old.interval,
            old.summary,
            old.wave,
            old.blockers,
            current_attempt,
            failures,
            False if passed else old.escalated,
            old.next_tick,
        )
        emitted: list[RecipeEvent] = []
        if failures == 2 and not state.escalated:
            emitted.append(
                self._event(
                    state,
                    self._sequence + 1,
                    "Verifier gate failed twice. Escalate for human review. "
                    + clean_summary,
                    "ask_human",
                )
            )
            state.escalated = True
        candidate = dict(self._states)
        candidate[key] = state
        events = self._outbox + emitted
        if len(events) > MAX_EVENTS:
            raise ValueError("recipe outbox full")
        sequence = self._sequence + len(emitted)
        self._safe_dump(candidate, events, self._revision, self._tick, sequence)
        self._states, self._outbox, self._sequence = candidate, events, sequence
        return tuple(emitted)

    def checkpoint_tick(
        self, scope: RecipeScope, epochs: Epochs, *, tick: int
    ) -> tuple[RecipeEvent, ...]:
        """Advance host logical time without requiring a new ledger revision."""
        self._authorize(scope, epochs)
        now = _integer(tick)
        if now < self._tick:
            raise ValueError("stale checkpoint tick")
        candidate = dict(self._states)
        emitted: list[RecipeEvent] = []
        for key, old in self._states.items():
            if old.kind != "periodic_goal_checkpoint" or now < old.next_tick:
                continue
            state = _State(
                old.key,
                old.kind,
                old.tasks,
                old.interval,
                old.summary,
                old.wave,
                old.blockers,
                old.last_attempt,
                old.failures,
                old.escalated,
                _integer(now + old.interval),
            )
            emitted.append(
                self._event(
                    state,
                    self._sequence + len(emitted) + 1,
                    "Goal checkpoint due. Review progress, remaining work and verification.",
                    "next_task",
                )
            )
            candidate[key] = state
        events = self._outbox + emitted
        if len(events) > MAX_EVENTS:
            raise ValueError("recipe outbox full")
        sequence = self._sequence + len(emitted)
        self._safe_dump(candidate, events, self._revision, now, sequence)
        self._states, self._outbox, self._tick, self._sequence = (
            candidate,
            events,
            now,
            sequence,
        )
        return tuple(emitted)

    def pending(self, scope: RecipeScope, epochs: Epochs) -> tuple[RecipeEvent, ...]:
        self._authorize(scope, epochs)
        return tuple(
            RecipeEvent(
                e.sequence,
                e.recipe_key,
                e.kind,
                e.epochs,
                e.action,
                self._scrub(e.summary),
                e.scope_key,
            )
            for e in self._outbox
        )

    def acknowledge(self, scope: RecipeScope, epochs: Epochs, sequence: int) -> bool:
        self._authorize(scope, epochs)
        _integer(sequence, 1)
        if not any(e.sequence == sequence for e in self._outbox):
            return False
        self._outbox = [e for e in self._outbox if e.sequence != sequence]
        return True

    def list(self, scope: RecipeScope, epochs: Epochs) -> str:
        self._authorize(scope, epochs)
        rows = [
            f"{s.key} {s.kind} tasks={len(s.tasks)} interval={s.interval} {self._scrub(s.summary)}".rstrip()
            for _, s in sorted(self._states.items())
        ]
        return "\n".join(rows) if rows else "No recipes registered."

    def explain(self, scope: RecipeScope, epochs: Epochs, kind: str) -> str:
        self._authorize(scope, epochs)
        selected = _kind(kind)
        explanations = {
            "when_all_ready_wave_done": "Capture the next ready wave and notify when every captured task succeeds.",
            "when_critical_blocker_cleared": "Notify when the selected critical blocker becomes dependency-ready or succeeds.",
            "when_verifier_gate_fails_twice": "Suggest human review after two consecutive distinct failed verifier attempts. A success resets the count.",
            "periodic_goal_checkpoint": "Notify once after the configured logical tick interval. Missed intervals coalesce.",
            "when_idle_prewarm_prefix": "P4 calibrated confidence and precision >= 0.975 with FDR < 0.025. Fresh NORMAL idle admission and current staged prefix required. Pin existing checkpoint only (sonder.runtime.kv_prefix_hint/1). TTL <= 15000 ms.",
        }
        return explanations[selected]

    def command(self, scope: RecipeScope, epochs: Epochs, line: str) -> str:
        self._authorize(scope, epochs)
        if not isinstance(line, str) or len(line) > 4096 or len(line.encode("utf-8")) > 4096:
            raise ValueError("command byte bound")
        try:
            parts = shlex.split(line)
        except ValueError:
            raise ValueError("invalid hooks syntax") from None
        if not parts or parts[0] not in ("/hooks", "reprompt_recipe"):
            raise ValueError("expected hooks command")
        if len(parts) == 2 and parts[1] == "list":
            return self.list(scope, epochs)
        if len(parts) == 3 and parts[1] == "explain":
            return self.explain(scope, epochs, parts[2])
        if len(parts) == 3 and parts[1] == "remove":
            return (
                "Recipe removed."
                if self.remove(scope, epochs, parts[2])
                else "Recipe unavailable."
            )
        if 4 <= len(parts) <= 7 and parts[1] == "add":
            kind = _kind(parts[3])
            options: dict[str, str] = {}
            for part in parts[4:]:
                name, separator, value = part.partition("=")
                if (
                    not separator
                    or name not in ("tasks", "interval", "summary")
                    or name in options
                ):
                    raise ValueError("invalid recipe option")
                options[name] = value
            if "interval" in options and kind != "periodic_goal_checkpoint":
                raise ValueError("interval is only supported for checkpoints")
            if "tasks" in options and kind in ("periodic_goal_checkpoint", "when_idle_prewarm_prefix"):
                raise ValueError("recipe uses session or goal scope")
            try:
                interval = int(options.get("interval", "10"))
            except ValueError:
                raise ValueError("invalid recipe interval") from None
            tasks = tuple(options["tasks"].split(",")) if "tasks" in options else ()
            key = self.add(
                scope,
                epochs,
                RecipeSpec(parts[2], kind, tasks, interval, options.get("summary", "")),
            )
            return "Recipe added " + key + ". " + self.explain(scope, epochs, kind)
        raise ValueError("use hooks list, add, explain or remove")

    def reprompt_recipe(
        self, scope: RecipeScope, epochs: Epochs, spec: RecipeSpec
    ) -> str:
        return self.add(scope, epochs, spec)

    def dump(self, scope: RecipeScope, epochs: Epochs) -> str:
        self._authorize(scope, epochs)
        candidate: dict[str, _State] = {}
        for key, old in self._states.items():
            candidate[key] = _State(
                old.key,
                old.kind,
                old.tasks,
                old.interval,
                self._scrub(old.summary),
                old.wave,
                old.blockers,
                old.last_attempt,
                old.failures,
                old.escalated,
                old.next_tick,
            )
        return self._safe_dump(
            candidate, self._outbox, self._revision, self._tick, self._sequence
        )

    @classmethod
    def load(
        cls,
        scope: RecipeScope,
        epochs: Epochs,
        redactor: Callable[[str], str],
        raw: str,
        *,
        recovery_epochs: Epochs | None = None,
        journal_reserve_bytes: int = DEFAULT_JOURNAL_RESERVE_BYTES,
    ) -> RePromptRecipeEngine:
        if not isinstance(raw, str) or not raw.isascii() or len(raw) > MAX_JOURNAL_BYTES:
            raise ValueError("journal byte bound")
        try:
            value: object = json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            raise ValueError("invalid recipe journal") from None
        if not isinstance(value, dict) or set(value) != {
            "schema",
            "scope",
            "epochs",
            "revision",
            "tick",
            "sequence",
            "recipes",
            "outbox",
            "reserved_bytes",
        }:
            raise ValueError("invalid journal fields")
        data = cast(dict[str, object], value)
        engine = cls(
            scope, epochs, redactor, journal_reserve_bytes=journal_reserve_bytes
        )
        if _integer(data["reserved_bytes"]) != engine._journal_reserve:
            raise ValueError("journal reservation mismatch")
        if (
            data["schema"] != "RPR1"
            or _digest(data["scope"]) != engine._scope_key
            or _epochs(data["epochs"]) != engine._epochs
        ):
            raise PermissionError("journal scope or epoch mismatch")
        engine._revision = _integer(data["revision"], -1)
        engine._tick = _integer(data["tick"])
        engine._sequence = _integer(data["sequence"])
        recipes = data["recipes"]
        if not isinstance(recipes, list) or len(recipes) > MAX_RECIPES:
            raise ValueError("recipe count bound")
        for row in recipes:
            if (
                not isinstance(row, list)
                or len(row) != 11
                or not isinstance(row[4], str)
                or type(row[9]) is not bool
            ):
                raise ValueError("invalid recipe row")
            state = _State(
                _digest(row[0]),
                _kind(row[1]),
                _keys(row[2]),
                _integer(row[3], 1),
                engine._scrub(row[4]),
                _keys(row[5]),
                _keys(row[6]),
                _integer(row[7], -1),
                _integer(row[8]),
                row[9],
                _integer(row[10]),
            )
            if state.key in engine._states or state.failures > 2:
                raise ValueError("inconsistent recipe state")
            if state.kind != "periodic_goal_checkpoint" and state.interval != 10:
                raise ValueError("invalid interval option")
            if state.kind != "when_all_ready_wave_done" and state.wave:
                raise ValueError("invalid captured wave")
            if state.kind != "when_critical_blocker_cleared" and state.blockers:
                raise ValueError("invalid captured blockers")
            if state.kind != "when_verifier_gate_fails_twice" and (
                state.last_attempt != -1 or state.failures or state.escalated
            ):
                raise ValueError("invalid verifier state")
            if state.escalated != (state.failures == 2) or (
                state.failures and state.last_attempt < 0
            ):
                raise ValueError("invalid escalation state")
            if state.kind == "periodic_goal_checkpoint" and state.next_tick <= engine._tick:
                raise ValueError("invalid checkpoint deadline")
            if (
                state.kind
                in ("when_critical_blocker_cleared", "when_verifier_gate_fails_twice")
                and len(state.tasks) != 1
            ):
                raise ValueError("invalid scoped recipe")
            if state.kind in ("periodic_goal_checkpoint", "when_idle_prewarm_prefix") and state.tasks:
                raise ValueError("invalid checkpoint or prewarm scope")
            if state.tasks and not set(state.wave + state.blockers) <= set(state.tasks):
                raise ValueError("invalid recipe targets")
            engine._states[state.key] = state
        events = data["outbox"]
        if not isinstance(events, list) or len(events) > MAX_EVENTS:
            raise ValueError("outbox count bound")
        last_sequence = 0
        for row in events:
            if not isinstance(row, list) or len(row) != 7 or not isinstance(row[5], str):
                raise ValueError("invalid event row")
            sequence, key, kind = _integer(row[0], 1), _digest(row[1]), _kind(row[2])
            event_epochs = _epochs(row[3])
            action = row[4]
            source = engine._states.get(key)
            if (
                sequence <= last_sequence
                or sequence > engine._sequence
                or source is None
                or source.kind != kind
            ):
                raise ValueError("inconsistent journal event")
            expected_action = (
                "ask_human" if kind == "when_verifier_gate_fails_twice" else "next_task"
            )
            if (
                action != expected_action
                or event_epochs != engine._epochs
                or _digest(row[6]) != engine._scope_key
            ):
                raise ValueError("invalid action or event epochs")
            engine._outbox.append(
                RecipeEvent(
                    sequence,
                    key,
                    kind,
                    event_epochs,
                    expected_action,
                    engine._scrub(row[5]),
                    engine._scope_key,
                )
            )
            last_sequence = sequence
        if recovery_epochs is not None:
            advanced = _epochs(recovery_epochs)
            if any(new <= old for new, old in zip(advanced, engine._epochs, strict=True)):
                raise ValueError("recovery must advance every epoch")
            engine.sync_recovery_epochs(advanced)
        engine.dump(scope, engine._epochs)
        return engine


__all__ = [
    "DEFAULT_JOURNAL_RESERVE_BYTES",
    "DONE",
    "Epochs",
    "HookKind",
    "KINDS",
    "MAX_COUNTER",
    "MAX_EVENTS",
    "MAX_JOURNAL_BYTES",
    "MAX_RECIPES",
    "MAX_TASKS",
    "RUNNABLE",
    "RePromptRecipeEngine",
    "RecipeEvent",
    "RecipeKind",
    "RecipeScope",
    "RecipeSnapshot",
    "RecipeSpec",
    "RecipeTask",
    "STATUSES",
    "TaskBridgePort",
    "WatchPlan",
]
