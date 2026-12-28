"""Passive P6 outcome- and TaskLedger-conditioned predictor overlay.

Pure domain code built on the checkout's ``P4ConformalCtwPlanner`` (read-only
probability seam) and ``P5TargetPredictor``.  Keeps ``P4`` as the sole
proactive authority: ``Forecast.prefetch`` and ``Forecast.suggestion`` are
always ``None`` (diagnostic pre-warming remains OFF per the Wave-21 lane04
FDR finding of 10.50% upper bound vs 2.5% target).
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NamedTuple, Self

from sonder_runtime.domain.factored_ctw_planner import (
    ACTIONS,
    Context,
    Frozen,
    P4ConformalCtwPlanner,
    Vector,
    p4_cell,
)
from sonder_runtime.domain.p5_2_workspace_predictor import (
    EMPTY,
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_BOUND,
    Decision,
    P5TargetPredictor,
    Rank,
    WorkspaceIndex,
    WorkspaceSignal,
    is_safe_slot_target,
)
from sonder_runtime.domain.task_ledger import TaskLedger

P6_BOUND = SNAPSHOT_BOUND + 4 + 16 + 32  # 38,936 bytes (<= 49,152 B)
P6_MAGIC = b"P6S1"
MAX_FILES = 2048
_HEX = frozenset("0123456789abcdef")
_UNSAFE = (
    "secret",
    "passwd",
    "password",
    "credential",
    "bearer",
    "privatekey",
    "accesskey",
    "apikey",
    "token",
    "authorization",
    "cookie",
    "id_rsa",
    "sk-",
    "hf_",
    "npm_",
    "eyj",
    "akia",
    "xox",
    "ghp_",
    "glpat-",
)
_COMPILED = (".cpp", ".cc", ".cxx", ".hpp", ".h", ".hh", ".ts", ".tsx", ".py")
_VERBS: dict[str, str] = {
    "compiler": "code_fix",
    "pytest": "run_tests",
    "gate": "git_status",
    "status": "commit",
}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid scoped forecast input")


@dataclass(frozen=True, slots=True)
class Stamp:
    scope: str
    session: int
    turn: int
    revision: int

    def __post_init__(self) -> None:
        _require(type(self.scope) is str and len(self.scope) == 16 and _HEX.issuperset(self.scope))
        _require(
            all(
                type(n) is int and 0 <= n < 2**63
                for n in (self.session, self.turn, self.revision)
            )
        )


@dataclass(frozen=True, slots=True, repr=False)
class Outcome:
    """Single structured runner outcome record (never raw stderr or full cmd)."""

    stamp: Stamp
    runner: str
    exit_code: int
    signature: str
    deterministic: bool = True


@dataclass(frozen=True, slots=True, repr=False)
class TaskHint:
    stamp: Stamp
    kind: str
    target: str


def project_task(
    stamp: Stamp,
    previous: TaskLedger | None,
    current: TaskLedger,
    bindings: Mapping[str, str],
) -> TaskHint | None:
    """Project an active or newly unblocked task hint using explicit bindings."""
    if previous is not None and previous.goal_id != current.goal_id:
        return None
    active = current.ready_items(max_fanout=2, runnable_statuses=frozenset({"in_progress"}))
    if active:
        if len(active) != 1:
            return None
        return TaskHint(stamp, "active", bindings.get(active[0].task_id, ""))
    if previous is None:
        return None
    blocked = previous.blocked_dependencies()
    for item in current.ready_items():
        if item.task_id in blocked:
            return TaskHint(stamp, "unblocked", bindings.get(item.task_id, ""))
    return None


class Inventory:
    """Exact allowlisted, redactor-approved project file inventory."""

    def __init__(self, scope: str, paths: tuple[str, ...]) -> None:
        _require(type(paths) is tuple and 1 <= len(paths) <= MAX_FILES)
        self.scope = Stamp(scope, 0, 0, 0).scope
        self.ids: dict[str, int] = {}
        for i, name in enumerate(paths):
            _require(is_safe_slot_target(name) and name not in self.ids)
            lower = name.lower()
            _require(not any(marker in lower for marker in _UNSAFE))
            self.ids[name] = i
        self.index = WorkspaceIndex(paths)
        self.families = {name: self.index.resolve(name) for name in paths}

    def accepts(self, path: str) -> bool:
        return type(path) is str and 0 < len(path) <= 128 and path in self.ids

    def diagnostic(self, event: Outcome) -> str | None:
        """Exact single-diagnostic grammar without regex or free-form log scans."""
        text = event.signature
        if (
            type(text) is not str
            or not 1 <= len(text) <= 192
            or not text.isascii()
            or type(event.exit_code) is not int
            or not 1 <= event.exit_code <= 255
            or event.deterministic is not True
            or type(event.runner) is not str
            or len(event.runner) > 12
        ):
            return None
        if event.runner == "compiler":
            fields = text.split(":")
            if (
                len(fields) not in (3, 4)
                or fields[-1] != " error"
                or not fields[0].endswith(_COMPILED)
            ):
                return None
            for n in fields[1:-1]:
                if not (1 <= len(n) <= 7 and n.isdecimal() and n[0] != "0"):
                    return None
            path = fields[0]
        elif event.runner == "pytest" and text.startswith("FAILED "):
            path, sep, case = text[7:].partition("::")
            if (
                not path.endswith(".py")
                or not sep
                or not case.startswith("test_")
                or not 5 < len(case) <= 48
                or not case.isidentifier()
                or not path.rsplit("/", 1)[-1].startswith("test_")
            ):
                return None
        else:
            return None
        return path if self.accepts(path) else None


class Forecast(NamedTuple):
    """Passive ranking overlay. ``prefetch`` and ``suggestion`` stay ``None``."""

    top: tuple[Rank, ...]
    action: int
    basis: str
    shadow: bool = False
    prefetch: None = None
    suggestion: None = None


class _Projection:
    """Derived read-only cache built strictly through P4's public read seam."""

    def __init__(self, planner: P4ConformalCtwPlanner) -> None:
        self.planner = planner
        self.rows: list[Vector] = []
        self.turns = -1
        self.partial: tuple[float, ...] = ()
        self.remainder = 1.0
        self.prior = 0.0
        self.update(None)

    def update(self, history: Context | None) -> None:
        planner = self.planner
        if planner.is_cold:
            self.rows.clear()
        elif history and self.rows and planner.turns == self.turns + 1:
            flags = history[-2].bits if len(history) > 1 and planner.frozen.memory else 0
            key = p4_cell(history[-1], flags)
            self.rows[key] = planner.read_only_base_row(key)
        else:
            self.rows = [planner.read_only_base_row(k) for k in range(len(planner.frozen.rows))]
        self.turns = planner.turns
        self.partial, self.remainder, self.prior = planner.read_only_root_terms()

    def probabilities(self, history: Context) -> Vector:
        planner = self.planner
        if self.turns != planner.turns:
            self.update(None)
        if not self.rows:
            return planner.predict(history).probabilities
        return planner.read_only_probabilities(
            history,
            base_rows=self.rows,
            root_partial=self.partial,
            root_remainder=self.remainder,
            root_prior=self.prior,
        )


def _joint(base: P5TargetPredictor, p: Vector, order: list[int], start: bool) -> tuple[Rank, ...]:
    """Exact P5.2 products with upper-bound pruning matching P5.2 tie-breaking."""
    first, second, third = order[:3]
    row = base.conditional(first, start)
    if not row:
        return ()
    pa = p[first]
    best: list[Rank] = [(pa * w, first, name) for w, name in row[:3]]
    if len(best) == 3 and best[2][0] > p[second]:
        return tuple(best)
    pb = p[second]
    for w, name in base.conditional(second, start)[:3]:
        best.append((pb * w, second, name))
    best.sort(reverse=True)
    if len(best) >= 3 and best[2][0] > p[third]:
        return tuple(best[:3])
    for a in order[2:]:
        if len(best) >= 3 and best[2][0] > p[a]:
            break
        for w, name in base.conditional(a, start)[:3]:
            best.append((p[a] * w, a, name))
        best.sort(reverse=True)
        del best[3:]
    return tuple(best[:3])


def _promote(
    base: Decision,
    action: int,
    path: str,
    kind: str,
    bonus: float,
    shadow: bool = False,
) -> Forecast:
    top = base.top
    if top and top[0][1] == action and top[0][2] == path:
        return Forecast(top, action, kind, shadow, None, None)
    best: Rank = (bonus, action, path)
    if len(top) >= 2 and top[1][1] == action and top[1][2] == path:
        return Forecast((best, top[0], *top[2:]), action, kind, shadow, None, None)
    return Forecast((best, *top[:2]), action, kind, shadow, None, None)


class P6Predictor:
    """Scoped passive P6 predictor overlay (diagnostic pre-warming strictly OFF)."""

    def __init__(self, inventory: Inventory, fit: Frozen | None = None) -> None:
        self.inventory = inventory
        self.base = P5TargetPredictor(fit, allow_proactive_suggestion=False, index=inventory.index)
        self._cache = _Projection(self.base.action_planner)
        self._failed_source: str | None = None

    def refresh(self, scope: str, workspace: WorkspaceSignal = EMPTY) -> None:
        self._failed_source = None
        self.base.refresh()
        _require(scope == self.inventory.scope and type(workspace) is WorkspaceSignal)
        _require(all(self.inventory.accepts(x) for x in workspace.dirty))
        _require(workspace.failure is None or self.inventory.accepts(workspace.failure))
        self.base.refresh(workspace)
        if workspace.failure:
            self._failed_source = self.inventory.families[workspace.failure].source

    def _fuse(
        self,
        history: Context,
        base: Decision,
        now: Stamp,
        outcome: Outcome | None = None,
        task: TaskHint | None = None,
        action: int = -1,
    ) -> Forecast:
        if now.scope != self.inventory.scope or now.turn != self.base.turns:
            raise ValueError("scope or turn mismatch")
        sig = history[-1]
        if sig.incident == 3:
            return Forecast(tuple(row for row in base.top if row[1] == 8), 8, "human", False, None, None)
        if sig.incident == 1:
            allowed = (3,) if sig.retry_used else (6, 7)
            top = tuple(row for row in base.top if row[1] in allowed)
            return Forecast(top, top[0][1] if top else allowed[0], "retry_policy", False, None, None)
        if (
            outcome is not None
            and type(outcome) is Outcome
            and (outcome.stamp is now or outcome.stamp == now)
            and type(outcome.runner) is str
            and len(outcome.runner) <= 12
            and type(outcome.exit_code) is int
            and sig.last_state is not None
        ):
            kind = outcome.runner
            if outcome.exit_code != 0:
                path = self.inventory.diagnostic(outcome)
                if path and kind == "compiler" and sig.phase == 0:
                    return _promote(base, 1, path, kind, 1.95, True)
                if path and kind == "pytest" and sig.phase == 1 and not sig.retry_used:
                    return _promote(base, 2, path, kind, 1.90, True)
            elif (
                not sig.incident
                and sig.phase == 3
                and kind in ("gate", "status")
                and outcome.deterministic is True
                and self.inventory.accepts(outcome.signature)
            ):
                return _promote(base, 0 if kind == "gate" else 4, outcome.signature, kind, 1.65)
        if action < 0:
            p = base.probabilities
            action = p.index(max(p))
        if (
            sig.incident == 2
            and action == 1
            and sig.phase == 0
            and outcome is None
            and self._failed_source
        ):
            return _promote(base, action, self._failed_source, "failed_sibling", 1.50)
        if (
            not sig.repair_active
            and not sig.incident
            and sig.phase in (0, 1)
            and task is not None
            and type(task) is TaskHint
            and (task.stamp is now or task.stamp == now)
            and type(task.kind) is str
            and task.kind in ("unblocked", "active")
            and self.inventory.accepts(task.target)
            and action in (0, 1, 2)
        ):
            target = self.inventory.families[task.target].test if action == 2 else task.target
            return _promote(base, action, target, task.kind, 1.35)
        return Forecast(base.top, action, "p52", False, None, None)

    def predict(
        self,
        history: Context,
        now: Stamp,
        outcome: Outcome | None = None,
        task: TaskHint | None = None,
    ) -> Forecast:
        p = self._cache.probabilities(history)
        order = sorted(range(len(p)), key=p.__getitem__, reverse=True)
        top = _joint(self.base, p, order, history[-1].last_state is None)
        return self._fuse(history, Decision(top, p), now, outcome, task, order[0])

    def commands(self, result: Forecast) -> tuple[tuple[str, int], ...]:
        return tuple(
            ((_VERBS.get(result.basis, ACTIONS[a]) if i == 0 else ACTIONS[a]), self.inventory.ids[name])
            for i, (_, a, name) in enumerate(result.top)
        )

    def observe(self, now: Stamp, history: Context, action: str, name: str) -> None:
        _require(
            now.scope == self.inventory.scope
            and now.turn == self.base.turns
            and self.inventory.accepts(name)
        )
        self.base.observe(history, action, name)
        self._cache.update(history)
        self._failed_source = None

    def dumps(self) -> bytes:
        """Serialize scoped ``P6S1`` envelope (<= 38,936 bytes) with SHA-256 digest."""
        data = P6_MAGIC + self.inventory.scope.encode("ascii") + self.base.dumps()
        _require(len(data) + 32 <= P6_BOUND <= MAX_SNAPSHOT_BYTES)
        return data + hashlib.sha256(data).digest()

    @classmethod
    def loads(cls, raw: bytes, inventory: Inventory, *, legacy_scope: str | None = None) -> Self:
        """Load ``P6S1`` or verify and migrate a same-scope ``P5S3`` snapshot."""
        _require(type(raw) is bytes and 4 <= len(raw) <= P6_BOUND)
        inner = raw
        if raw[:4] == P6_MAGIC:
            _require(
                len(raw) >= 56
                and raw[4:20] == inventory.scope.encode("ascii")
                and raw[-32:] == hashlib.sha256(raw[:-32]).digest()
            )
            inner = raw[20:-32]
        else:
            _require(legacy_scope == inventory.scope)
        _require(inner[:4] == b"P5S3")
        model = cls(inventory)
        model.base = P5TargetPredictor.loads(inner, index=inventory.index)
        model._cache = _Projection(model.base.action_planner)
        _require(all(inventory.accepts(name) for name in model.base.active_targets))
        return model


__all__ = [
    "Forecast",
    "Inventory",
    "MAX_FILES",
    "Outcome",
    "P6Predictor",
    "P6_BOUND",
    "P6_MAGIC",
    "Stamp",
    "TaskHint",
    "project_task",
]
