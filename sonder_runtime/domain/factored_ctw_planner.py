"""Pure P4 Calibrated Regime-Memory Frontier-Bayes CTW + Mondrian Conformal Planner.

Upgrades Wave-14 ``P3`` (``FactoredFrontierCtwPlanner``, preserved for backward
compatibility and ``sonder.factored-ctw.v1`` snapshot loading) with Wave-15
``lane04`` ``P4`` (``P4ConformalCtwPlanner``, ``sonder.factored-ctw.v2``):

- Second edge carries compact regime/repair memory bits ``b_{t-1}`` (4 banks x 256)
  so ``code_fix`` repair follow-ups stay distinguished without bloating the tree.
- Empirical Beta+Dirichlet cell prior (effective size 32) with smooth cold-start
  Platt/session-odds logit temperature (turns < 8) and preamble convention reserve.
- Exact convex mixture normalization (no post-hoc renormalization).
- Bottom-up Kahan-compensated log-evidence telescoping preserving residuals through
  the final log-sum-exp (``0.0`` telescoping error across 30,000+ evictions).
- Mondrian split-conformal prefetch gate (exact 39/40 order statistic, default
  cutoff 1.0 disarms hints when uncalibrated, training-support veto).
- Compact ASCII JSON snapshot ``sonder.factored-ctw.v2`` (zlib + SHA-256 of raw
  binary payload, bounded decompression <= 220 KiB, non-finite/tamper fail-closed,
  typically 40-80 KiB and strictly <= 190 KiB).

Zero I/O, zero ``os.environ``, zero ambient clock, zero regexes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import struct
import zlib
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Self, TypeAlias

PLANNER_BACKEND = "p4_conformal_ctw"
P3_PLANNER_BACKEND = "p3_factored_ctw"
FACTORED_CTW_SCHEMA = "sonder.factored-ctw.v1"
P4_SCHEMA = "sonder.factored-ctw.v2"

FRONTIERS = ("implement", "test", "ci_watch", "review", "doc_sync")
REGIMES = ("green", "flake_rerun", "code_fix", "human_escalate")
ACTIONS = (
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
)
EXTENDED_ACTIONS = (*ACTIONS, "lint")
PROMPTS = (
    "Inspect the relevant code and its callers.",
    "Implement the next ready change and keep the diff focused.",
    "Check the impacted tests and report any failures.",
    "Check the current head's CI matrix and wait for a settled result.",
    "Review the ready diff against the acceptance criteria.",
    "Sync the affected documentation with the verified behavior.",
    "Consider one targeted rerun after confirming the same head and retry budget.",
    "Inspect the failing checks and isolate the cause before changing code.",
    "Pause downstream work and request human review.",
    "Check the build for the affected target.",
    "Check the lint findings for the affected files.",
)
_READY_STR: dict[str, tuple[str, ...]] = {
    "implement": ("inspect", "implement", "build", "diagnose"),
    "test": ("test", "build", "diagnose", "inspect"),
    "ci_watch": ("ci_watch", "inspect", "diagnose"),
    "review": ("review", "inspect"),
    "doc_sync": ("doc_sync", "inspect"),
}
_READY_P4: tuple[tuple[int, ...], ...] = (
    (0, 1, 9, 7, 10),
    (2, 9, 7, 0),
    (3, 0, 7),
    (4, 0),
    (5, 0),
)
_HINT_P4: tuple[str | None, ...] = ("ctx_pack", "test_impact", None, "ctx_pack", None)
_INCIDENT: dict[str, str] = {
    "flake_rerun": "rerun",
    "code_fix": "diagnose",
    "human_escalate": "ask_human",
}
_CI_ACTIONS: dict[str | None, str] = {
    None: "green",
    "advise_targeted_rerun": "flake_rerun",
    "wake_for_code_fix": "code_fix",
    "escalate_human": "human_escalate",
}
_HINTS: dict[str, str] = {
    "implement": "ctx_pack",
    "review": "ctx_pack",
    "test": "test_impact",
}

TAU_PREFETCH = 0.85
MIN_PRECISION = 0.92
MIN_TRIALS = 64
MAX_NODES = 2048
MAX_BYTES = 256 * 1024
MAX_SNAPSHOT_BYTES = 216_297
P4_MAX_RAW_BYTES = 220 * 1024
P4_MAX_SNAPSHOT_BYTES = 190 * 1024
P4_ALPHA = 0.025
DEPTH = 5
_K = len(ACTIONS)
_PAD = 255
_PAD_PATH = (_PAD,) * DEPTH
_LIMIT = 2**32 - 1
_LOG2 = math.log(2.0)
_JOINT = len(FRONTIERS) * len(REGIMES)
_P4_CELLS = 4 * _JOINT
_P4_MASS = 16.0
_BINS = 20

# P3 binary layouts (v1)
_HEADER = struct.Struct("<BHQ")  # expanded, node_count, evictions
_ROW = struct.Struct("<10I")
_CELL = struct.Struct("<II")
_ROOT_NODE = struct.Struct("<4d10I")
_NODE = struct.Struct("<HHH4d10I")

# P4 binary header (v2)
_P4_MAGIC = b"P4CTW02"
_P4_HEADER = struct.Struct("<7sB??HQII4d")


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid factored CTW planner state")


def _reject_nonfinite(_token: str) -> None:
    raise ValueError("non-finite JSON constant not allowed")


@dataclass(frozen=True, slots=True)
class Signal:
    """Current ready kind, observed regime, and PREVIOUS canonical workflow state."""

    frontier: str
    regime: str
    last_state: int | None = None
    retry_used: bool = False  # safety override only, never a predictive feature
    repair_active: bool = False  # carried through repair verification and CI
    phase: int = field(init=False)
    incident: int = field(init=False)
    state: int = field(init=False)
    pair: int = field(init=False)
    product: int = field(init=False)
    bits: int = field(init=False)

    def __post_init__(self) -> None:
        _require(type(self.frontier) is str and self.frontier in FRONTIERS)
        _require(type(self.regime) is str and self.regime in REGIMES)
        _require(type(self.retry_used) is bool and type(self.repair_active) is bool)
        s = self.last_state
        _require(s is None or (type(s) is int and 0 <= s < _PAD))
        phase = FRONTIERS.index(self.frontier)
        incident = REGIMES.index(self.regime)
        state = _PAD if s is None else s
        pair = phase * len(REGIMES) + incident
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "incident", incident)
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "pair", pair)
        object.__setattr__(self, "product", (pair + 1) * 256 + state)
        object.__setattr__(self, "bits", int(incident != 0) * 2 + int(self.repair_active or incident == 2))


def signal_for(
    frontier: str | None,
    ci_action: str | None,
    last_state: int | None,
    *,
    retry_used: bool = False,
    repair_active: bool = False,
) -> Signal | None:
    """Map known ``Triage.action`` constants. Suppress pending or unknown events."""
    if frontier not in FRONTIERS or ci_action not in _CI_ACTIONS:
        return None
    return Signal(
        frontier,
        _CI_ACTIONS[ci_action],
        last_state,
        retry_used=retry_used,
        repair_active=repair_active,
    )


_FRONTIER_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ci_watch", ("ci", "watch", "matrix", "gate", "gates", "checks")),
    ("doc_sync", ("doc", "docs", "readme", "changelog", "catalog")),
    ("review", ("review", "reviews", "audit", "diff", "inspect")),
    ("test", ("test", "tests", "pytest", "ctest", "vitest", "unittest", "verify", "smoke")),
    ("implement", ("impl", "implement", "edit", "fix", "patch", "build", "compile", "wire")),
)


def infer_frontier_kind(
    ready_nodes: Sequence[str] = (),
    last_prompt: str = "",
    last_tool: str = "",
) -> str:
    """Infer a canonical frontier kind from ready DAG nodes or sanitized context."""
    for node in ready_nodes:
        if not isinstance(node, str):
            continue
        cleaned = node.strip().lower()
        if cleaned in FRONTIERS:
            return cleaned
        parts = cleaned.replace("-", "_").replace(".", "_").split("_")
        for kind, tokens in _FRONTIER_TOKENS:
            if any(part in tokens for part in parts):
                return kind
    tool_low = last_tool[:128].lower() if isinstance(last_tool, str) else ""
    for kind, tokens in _FRONTIER_TOKENS:
        if any(tok in tool_low for tok in tokens):
            return kind
    prompt_low = last_prompt[:240].lower() if isinstance(last_prompt, str) else ""
    words = set(
        "".join(ch if ch.isascii() and ch.isalnum() else " " for ch in prompt_low).split()
    )
    for kind, tokens in _FRONTIER_TOKENS:
        if any(tok in words for tok in tokens):
            return kind
    return "implement"


Context: TypeAlias = tuple[Signal, ...]
Vector: TypeAlias = tuple[float, ...]
CountRow: TypeAlias = tuple[int, ...]


def context_edges(history: Context, *, expanded: bool = False) -> tuple[int, ...]:
    """P3 keeps only the latest enriched edge. P2 expands every real edge."""
    if not 1 <= len(history) <= DEPTH or any(s.last_state is None for s in history[1:]):
        raise ValueError("supply 1..5 signals with a start marker only at the beginning")
    older = tuple(s.product if expanded else s.state for s in reversed(history[:-1]))
    return (history[-1].product,) + older + (_PAD,) * (DEPTH - len(history))


def context_edges_p4(history: Context, *, memory: bool = True) -> CountRow:
    """P4 edge encoding: e1=(f,r,s_{t-1}), e2=(b_{t-1},s_{t-2}), e3..5=s_{t-3..5}."""
    n = len(history)
    if not 1 <= n <= DEPTH or any(h.last_state is None for h in history[1:]):
        raise ValueError("need 1..5 signals with a start marker only at the beginning")
    now = history[-1].product
    if n == 1:
        return (now, _PAD, _PAD, _PAD, _PAD)
    prev = history[-2]
    second = prev.state + (prev.bits << 8 if memory else 0)
    if n == 5:
        return (now, second, history[2].state, history[1].state, history[0].state)
    return (now, second, *(h.state for h in reversed(history[:-2])), *_PAD_PATH[n:])


def p4_cell(signal: Signal, flags: int) -> int:
    return (4 * signal.phase + signal.incident) * 4 + flags


def conformal_quantile(scores: list[float]) -> float:
    """Exact 39/40 split-conformal order statistic (alpha=0.025) with conservative sentinel."""
    k = (39 * (len(scores) + 1) + 39) // 40
    return 1.0 if k > len(scores) else sorted(scores)[k - 1]


@dataclass(frozen=True, slots=True)
class Frozen:
    """Proper-fit sufficient statistics plus Mondrian split-conformal cutoffs.

    Strength is indexed by green phase and previous state. A cutoff of ``1.0``
    disarms the corresponding regime (including uncalibrated deployment).
    """

    rows: tuple[CountRow, ...]
    strength: Vector
    cutoffs: Vector = (1.0,) * 4
    memory: bool = True
    supported: bytes = bytes(1280)

    def __post_init__(self) -> None:
        _require(len(self.rows) == _P4_CELLS and len(self.rows[0]) in (10, 11))
        _require(
            all(
                len(row) == len(self.rows[0])
                and sum(row) <= _LIMIT
                and all(type(x) is int and x >= 0 for x in row)
                for row in self.rows
            )
        )
        _require(len(self.strength) == 5 * 256 and len(self.cutoffs) == 4)
        _require(len(self.supported) == 1280 and max(self.supported) <= 1)
        _require(all(math.isfinite(x) and 0.0 <= x <= 1.0 for x in self.strength + self.cutoffs))

    @classmethod
    def empty(cls, k: int = 10) -> Self:
        _require(k in (10, 11))
        return cls(((0,) * k,) * _P4_CELLS, (0.0,) * (5 * 256))

    def score(self, signal: Signal, label: int) -> float:
        """Nonconformity score for one candidate label (independent of mutable CTW)."""
        if signal.incident or _HINT_P4[signal.phase] is None or label == signal.phase + 1:
            return 0.0
        return self.strength[signal.phase * 256 + signal.state]

    def hint(self, signal: Signal, top: int, confidence: float) -> str | None:
        """Emit read-only hint iff singleton matches, supported, and strictly > cutoff."""
        if signal.incident or top != signal.phase + 1 or confidence < TAU_PREFETCH:
            return None
        key = signal.phase * 256 + signal.state
        if self.supported[key] and self.strength[key] > self.cutoffs[signal.incident]:
            return _HINT_P4[signal.phase]
        return None


@dataclass(frozen=True, slots=True)
class Plan:
    probabilities: tuple[float, ...]
    top: tuple[int, ...]  # unmasked model ranking for scoring
    action: str  # constrained next-step advice
    prompt: str
    prefetch: str | None
    trials: int = 0
    calibrated_precision: float | None = None
    lower_bound: float | None = None


def forecast_summary(
    plan: Plan,
    *,
    signal: Signal | None = None,
    cold: bool = True,
    backend: str = PLANNER_BACKEND,
) -> dict[str, object]:
    """Compact read-only JSON-safe forecast summary for REPL and MCP surfaces."""
    catalogue = EXTENDED_ACTIONS if len(plan.probabilities) == len(EXTENDED_ACTIONS) else ACTIONS
    return {
        "planner_backend": backend,
        "action": plan.action,
        "prompt": plan.prompt,
        "prefetch_hint": None if cold else plan.prefetch,
        "frontier": signal.frontier if signal is not None else None,
        "regime": signal.regime if signal is not None else None,
        "top_actions": [
            {"action": catalogue[idx], "probability": round(plan.probabilities[idx], 6)}
            for idx in plan.top
        ],
        "probabilities": {
            catalogue[idx]: round(prob, 6) for idx, prob in enumerate(plan.probabilities)
        },
        "trials": plan.trials,
        "calibrated_precision": (
            round(plan.calibrated_precision, 6)
            if plan.calibrated_precision is not None
            else None
        ),
        "lower_bound": (
            round(plan.lower_bound, 6) if plan.lower_bound is not None else None
        ),
        "cold": cold,
    }


def _candidate(signal: Signal, top: int, p: float) -> int | None:
    if (
        p < TAU_PREFETCH
        or signal.regime != "green"
        or ACTIONS[top] != signal.frontier
        or signal.frontier not in _HINTS
    ):
        return None
    return top * _BINS + min(_BINS - 1, int(p * _BINS))


class HintPolicy:
    """Online reliability policy for legacy P3 (``FactoredFrontierCtwPlanner``)."""

    def __init__(self) -> None:
        self.cells: list[tuple[int, int]] = [(0, 0)] * (_K * _BINS)

    def plan(self, signal: Signal, probabilities: tuple[float, ...]) -> Plan:
        order = sorted(range(_K), key=probabilities.__getitem__, reverse=True)
        allowed = _READY_STR[signal.frontier]
        if signal.regime == "human_escalate":
            allowed = ("ask_human",)
        elif signal.regime == "code_fix":
            allowed = ("diagnose", "implement") if signal.frontier == "implement" else ("diagnose",)
        elif signal.regime == "flake_rerun":
            allowed = ("ci_watch",) if signal.retry_used else ("rerun", "diagnose")
        chosen = next(ACTIONS[i] for i in order if ACTIONS[i] in allowed)
        index = _candidate(signal, order[0], probabilities[order[0]])
        hint: str | None = None
        estimate: float | None = None
        lower: float | None = None
        n = 0
        if index is not None:
            n, hits = self.cells[index]
            estimate = (hits + 1) / (n + 2)
            if n:
                rate, z = hits / n, 1.96
                margin = z * math.sqrt(n * rate * (1 - rate) + z * z / 4)
                lower = (hits + z * z / 2 - margin) / (n + z * z)
                if n >= MIN_TRIALS and min(estimate, lower) >= MIN_PRECISION:
                    hint = _HINTS[signal.frontier]
        return Plan(
            probabilities,
            tuple(order[:3]),
            chosen,
            PROMPTS[ACTIONS.index(chosen)],
            hint,
            n,
            estimate,
            lower,
        )

    def learn(self, signal: Signal, plan: Plan, actual: int) -> None:
        top = plan.top[0]
        index = _candidate(signal, top, plan.probabilities[top])
        if index is not None:
            n, hits = self.cells[index]
            self.cells[index] = n + 1, hits + int(actual == top)


def _zeros() -> list[int]:
    return [0] * _K


@dataclass(eq=False, slots=True)
class _Node:
    parent: _Node | None
    edge: int
    depth: int
    children: dict[int, _Node] = field(default_factory=lambda: dict[int, _Node]())
    counts: list[int] = field(default_factory=_zeros)
    total: int = 0
    distinct: int = 0
    local: float = 0.0
    local_err: float = 0.0
    split: float = 0.0
    split_err: float = 0.0

    def stop(self) -> float:
        if self.depth == DEPTH:
            return 1.0
        diff = self.split - self.local
        u = math.exp(-abs(diff))
        return (u if diff > 0 else 1.0) / (1.0 + u)

    def add_logs(self, q: float, child: float) -> None:
        dx = math.log(q) - self.local_err
        updated = self.local + dx
        self.local_err = (updated - self.local) - dx
        self.local = updated
        if self.depth < DEPTH:
            dx = math.log(child) - self.split_err
            updated = self.split + dx
            self.split_err = (updated - self.split) - dx
            self.split = updated


class FactoredFrontierCtwPlanner:
    """Wave-14 P3 planner (kept for backward compatibility and v1 snapshot loads)."""

    def __init__(self, *, expanded: bool = False) -> None:
        _require(type(expanded) is bool)
        self.expanded = expanded
        self._root = _Node(None, 0, 0)
        self._leaves: OrderedDict[_Node, None] = OrderedDict()
        self._joint: list[list[int]] = [_zeros() for _ in range(_JOINT)]
        self._phase: list[list[int]] = [_zeros() for _ in FRONTIERS]
        self._policy = HintPolicy()
        self.node_count = 1
        self.evictions = 0

    @property
    def turns(self) -> int:
        return self._root.total

    @property
    def is_cold(self) -> bool:
        return self.turns < MIN_TRIALS

    @property
    def log_w(self) -> float:
        e, s = self._root.local, self._root.split
        return max(e, s) + math.log1p(math.exp(-abs(e - s))) - _LOG2

    def base(self, signal: Signal) -> tuple[float, ...]:
        if self.expanded:
            return (1 / _K,) * _K
        pair = signal.pair
        phase = self._phase[pair // len(REGIMES)]
        joint = self._joint[pair]
        anchor = ACTIONS.index(signal.frontier)
        incident = ACTIONS.index(_INCIDENT.get(signal.regime, signal.frontier))
        g = 2.0 / (self.turns + 1)
        f = 4.0 / (sum(phase) + 6)
        j = 1.0 / (sum(joint) + 8)
        out: list[float] = []
        for i, count in enumerate(self._root.counts):
            prior = (count + 1 / _K) * g + 4 * (i == anchor)
            out.append((joint[i] + 4 * (i == incident) + (phase[i] + prior) * f) * j)
        return tuple(out)

    def _path(self, edges: tuple[int, ...]) -> list[_Node]:
        node = self._root
        path = [node]
        for edge in edges:
            child = node.children.get(edge)
            if child is None:
                break
            path.append(child)
            node = child
        return path

    def _reserve(self, path: list[_Node], edges: tuple[int, ...]) -> None:
        parent = path[-1]
        self._leaves.pop(parent, None)
        missing = DEPTH - parent.depth
        while self.node_count + missing > MAX_NODES:
            victim, _ = self._leaves.popitem(last=False)
            ancestor = victim.parent
            if ancestor is None:
                raise RuntimeError("cannot evict the root")
            del ancestor.children[victim.edge]
            if not ancestor.children and ancestor is not parent and ancestor is not self._root:
                self._leaves[ancestor] = None
            self.node_count -= 1
            self.evictions += 1
        for edge in edges[parent.depth :]:
            child = _Node(parent, edge, parent.depth + 1)
            parent.children[edge] = child
            path.append(child)
            self.node_count += 1
            parent = child
        self._leaves[parent] = None

    def _coeff(self, node: _Node) -> tuple[float, float, float]:
        if self.expanded:
            inv = 1.0 / (node.total + 1)
            if node.distinct:
                return inv, 0.25 * inv / node.distinct, 0.75 * inv
            return inv, 0.0, inv
        inv = 1.0 / (node.total + 4)
        return inv, 0.0, 4 * inv

    def _forecast(self, path: list[_Node], signal: Signal, base: tuple[float, ...]) -> Plan:
        p = [0.0] * _K
        remain, prior = 1.0, 0.0
        for node in path:
            weight = remain * node.stop()
            remain -= weight
            a, b, c = self._coeff(node)
            prior += weight * c
            a *= weight
            b *= weight
            for i, count in enumerate(node.counts):
                if count:
                    p[i] += a * count + b
        prior += remain
        return self._policy.plan(signal, tuple(x + prior * u for x, u in zip(p, base, strict=True)))

    def predict(self, history: Context) -> Plan:
        edges = context_edges(history, expanded=self.expanded)
        return self._forecast(self._path(edges), history[-1], self.base(history[-1]))

    def observe(self, history: Context, actual: str) -> float:
        edges = context_edges(history, expanded=self.expanded)
        y = ACTIONS.index(actual)
        if self.turns >= _LIMIT:
            raise OverflowError("start a new model epoch")
        path = self._path(edges)
        signal = history[-1]
        base = self.base(signal)
        plan = self._forecast(path, signal, base)
        self._reserve(path, edges)
        ratio = base[y]
        for node in reversed(path):
            a, b, c = self._coeff(node)
            old = node.counts[y]
            local = a * old + (b if old else 0.0) + c * base[y]
            stop = node.stop()
            node.add_logs(local, ratio)
            ratio = stop * local + (1.0 - stop) * ratio
            node.counts[y] += 1
            node.total += 1
            node.distinct += int(not old)
        if not self.expanded:
            pair = signal.pair
            self._joint[pair][y] += 1
            self._phase[pair // len(REGIMES)][y] += 1
        self._policy.learn(signal, plan, y)
        return ratio

    def dumps(self) -> str:
        data = bytearray(_HEADER.pack(self.expanded, self.node_count, self.evictions))
        for row in self._joint:
            data.extend(_ROW.pack(*row))
        for cell in self._policy.cells:
            data.extend(_CELL.pack(*cell))
        rank = {leaf: j for j, leaf in enumerate(self._leaves, 1)}
        queue: list[tuple[int, _Node]] = [(0, self._root)]
        for i, (parent, node) in enumerate(queue):
            if i == 0:
                data.extend(
                    _ROOT_NODE.pack(
                        node.local, node.local_err, node.split, node.split_err, *node.counts
                    )
                )
            else:
                data.extend(
                    _NODE.pack(
                        parent,
                        node.edge,
                        rank.get(node, 0),
                        node.local,
                        node.local_err,
                        node.split,
                        node.split_err,
                        *node.counts,
                    )
                )
            queue.extend((i, node.children[k]) for k in sorted(node.children))
        body = base64.b64encode(data).decode("ascii")
        encoded = json.dumps(
            [FACTORED_CTW_SCHEMA, hashlib.sha256(data).hexdigest(), body],
            separators=(",", ":"),
        )
        _require(len(encoded) <= MAX_SNAPSHOT_BYTES)
        return encoded

    @classmethod
    def loads(cls, raw: str) -> Self:
        _require(type(raw) is str and len(raw) <= MAX_SNAPSHOT_BYTES and raw.isascii())
        try:
            obj = json.loads(raw, parse_constant=_reject_nonfinite)
            _require(
                isinstance(obj, list)
                and len(obj) == 3
                and obj[0] == FACTORED_CTW_SCHEMA
                and type(obj[1]) is str
                and type(obj[2]) is str
            )
            data = base64.b64decode(obj[2], validate=True)
            _require(hashlib.sha256(data).hexdigest() == obj[1])
            expanded, size, evictions = _HEADER.unpack_from(data)
            _require(expanded in (0, 1) and 1 <= size <= MAX_NODES)
            model = cls(expanded=bool(expanded))
            model.node_count, model.evictions = size, evictions
            model._restore(data)
            _require(model.dumps() == raw)
            return model
        except (TypeError, struct.error, RecursionError, OverflowError, ValueError) as exc:
            raise ValueError("invalid factored CTW snapshot") from exc

    def _restore(self, data: bytes) -> None:
        pos = _HEADER.size
        for j in range(_JOINT):
            row = list(_ROW.unpack_from(data, pos))
            pos += _ROW.size
            self._joint[j] = row
            for i, count in enumerate(row):
                self._phase[j // len(REGIMES)][i] += count
        for k in range(len(self._policy.cells)):
            n, hits = _CELL.unpack_from(data, pos)
            pos += _CELL.size
            _require(hits <= n)
            self._policy.cells[k] = n, hits
        expected_size = pos + _ROOT_NODE.size + (self.node_count - 1) * _NODE.size
        _require(expected_size == len(data))
        nodes: list[_Node] = []
        ranked: dict[int, _Node] = {}
        for k in range(self.node_count):
            if k == 0:
                e, ec, s, sc, *counts = _ROOT_NODE.unpack_from(data, pos)
                pos += _ROOT_NODE.size
                node = self._root
            else:
                parent, edge, rank, e, ec, s, sc, *counts = _NODE.unpack_from(data, pos)
                pos += _NODE.size
                _require(parent < k)
                p = nodes[parent]
                _require(p.depth < DEPTH and edge not in p.children)
                if not p.depth:
                    _require(1 <= edge // 256 <= _JOINT)
                elif p.edge % 256 == _PAD:
                    _require(edge == _PAD)
                elif self.expanded:
                    _require(edge == _PAD or 1 <= edge // 256 <= _JOINT)
                else:
                    _require(edge <= _PAD)
                node = _Node(p, edge, p.depth + 1)
                p.children[edge] = node
                if rank:
                    _require(rank not in ranked)
                    ranked[rank] = node
            _require(
                all(math.isfinite(v) for v in (e, ec, s, sc))
                and e <= 0
                and s <= 0
                and abs(ec) <= math.ulp(e)
                and abs(sc) <= math.ulp(s)
            )
            _require(node.depth < DEPTH or s == sc == 0)
            node.local, node.local_err, node.split, node.split_err = e, ec, s, sc
            node.counts, node.total = counts, sum(counts)
            node.distinct = sum(bool(v) for v in counts)
            _require(node.total <= _LIMIT and (k == 0 or node.total > 0))
            if node.total == 0:
                _require(e == 0.0 and ec == 0.0 and s == 0.0 and sc == 0.0)
            else:
                if self.expanded:
                    min_p = 0.75 / ((node.total + 1) * _K)
                else:
                    turns_est = max(node.total, 1)
                    # Note: self.turns is _root.total (populated at k == 0).
                    g_root = self._root.total if k > 0 else node.total
                    min_base = (1.0 / _K) * (2.0 / (g_root + 1)) * (4.0 / (g_root + 6)) * (1.0 / (g_root + 8))
                    min_p = (4.0 / (turns_est + 4)) * min_base
                lower_bound = node.total * math.log(min_p)
                slack = 1e-6 * (1.0 + abs(lower_bound))
                _require(e >= lower_bound - slack)
                _require(node.depth == DEPTH or s >= lower_bound - slack)
            nodes.append(node)
        _require(set(ranked) == set(range(1, len(ranked) + 1)))
        _require(set(ranked.values()) == {n for n in nodes[1:] if not n.children})
        self._leaves = OrderedDict((ranked[i], None) for i in sorted(ranked))
        for node in nodes:
            for i, count in enumerate(node.counts):
                _require(sum(c.counts[i] for c in node.children.values()) <= count)
        for i, count in enumerate(self._root.counts):
            _require(sum(row[i] for row in self._phase) == (0 if self.expanded else count))
        _require(sum(n for n, _ in self._policy.cells) <= self.turns)
        _require(self.node_count + self.evictions <= 1 + DEPTH * self.turns)


@dataclass(eq=False, slots=True)
class _P4Node:
    parent: _P4Node | None
    edge: int
    depth: int
    children: dict[int, _P4Node] = field(default_factory=lambda: dict[int, _P4Node]())
    counts: dict[int, int] = field(default_factory=lambda: dict[int, int]())
    total: int = 0
    local: float = 0.0
    split: float = 0.0
    lc: float = 0.0
    sc: float = 0.0

    def stop(self) -> float:
        if self.depth == DEPTH:
            return 1.0
        diff = self.split - self.local
        u = math.exp(-abs(diff))
        return (u if diff > 0 else 1.0) / (1.0 + u)

    def update(self, y: int, local: float, child: float) -> None:
        dx = math.log(local) - self.lc
        v = self.local + dx
        self.lc = (v - self.local) - dx
        self.local = v
        if self.depth != DEPTH:
            dx = math.log(child) - self.sc
            v = self.split + dx
            self.sc = (v - self.split) - dx
            self.split = v
        self.counts[y] = self.counts.get(y, 0) + 1
        self.total += 1


@dataclass(slots=True)
class _Tracker:
    anchor: int
    prior: Vector
    hits: float
    misses: float
    counts: list[int]
    n: int = 0


def _make_tracker(key: int, row: CountRow) -> _Tracker:
    """Empirical Beta hyperparameters and a Dirichlet law given a miss."""
    f, r = divmod(key // 4, 4)
    anchor = (f + 1, 6, 7, 8)[r]
    total = sum(row)
    if total and key & 2 and r:
        anchor = max(range(len(row)), key=row.__getitem__)
    scale = 32.0 / (total + 3.0)
    hits = (row[anchor] + 2.0) * scale
    misses = (total - row[anchor] + 1.0) * scale
    other = 1.0 / (len(row) - 1)
    prior = tuple(0.0 if i == anchor else (x + other) * scale for i, x in enumerate(row))
    return _Tracker(anchor, prior, hits, misses, [0] * len(row))


class P4ConformalCtwPlanner:
    """Wave-15 P4 Calibrated Regime-Memory Frontier-Bayes CTW + Mondrian gate."""

    def __init__(
        self,
        frozen: Frozen | None = None,
        *,
        adaptive: bool = True,
        max_nodes: int = MAX_NODES,
    ) -> None:
        _require(type(adaptive) is bool)
        _require(type(max_nodes) is int and 1 <= max_nodes <= MAX_NODES)
        self.frozen = frozen if frozen is not None else Frozen.empty()
        self.adaptive = adaptive
        self._max_nodes = max_nodes
        self.k = len(self.frozen.rows[0])
        self._root = _P4Node(None, 0, 0)
        self._leaves: OrderedDict[_P4Node, None] = OrderedDict()
        self._rows: dict[int, _Tracker] = {}
        self._session_n = 0
        self._session_hits = 0
        self.node_count = 1
        self.evictions = 0

    @property
    def turns(self) -> int:
        return self._root.total

    @property
    def is_cold(self) -> bool:
        return self.turns < 8

    @property
    def log_w(self) -> float:
        a, b = self._root.local, self._root.split
        ac, bc = self._root.lc, self._root.sc
        gap = math.fsum((a, -ac, -b, bc))
        return math.fsum(
            (a if gap >= 0 else b, -ac if gap >= 0 else -bc, math.log1p(math.exp(-abs(gap))), -_LOG2)
        )

    def _base(self, key: int, start: bool) -> tuple[Vector, float, _Tracker]:
        row = self._rows.get(key)
        if row is None:
            row = _make_tracker(key, self.frozen.rows[key])
        a = row.anchor
        h = row.counts[a] if self.adaptive else 0
        m = row.misses + (row.n - h if self.adaptive else 0)
        kappa = (row.hits + h) / m
        cold = self.adaptive and self._root.total < 8
        w = 0.0
        if cold:
            n, hits = (0, 0) if start else (self._session_n, self._session_hits)
            w = (1.0 - self._root.total / 8.0) ** 2
            relative = (6.0 + hits) / (3.0 * (2.0 + n - hits))
            kappa = math.exp((math.log(kappa) + w * math.log(relative)) / (1.0 + 0.25 * w))
        inv = 1.0 / (1.0 + kappa)
        scale = inv / m
        if self.adaptive and row.n:
            counts = row.counts
            p = [(x + counts[i]) * scale for i, x in enumerate(row.prior)]
        else:
            p = [x * scale for x in row.prior]
        if cold and key < 4:
            mix = 0.25 * w
            p = [x * (1.0 - mix) for x in p]
            share = inv * mix / (self.k - 8)
            p[0] += share
            p[9] += share
            if self.k == 11:
                p[10] += share
        p[a] = kappa * inv
        return tuple(p), kappa, row

    def prior(self, history: Context) -> tuple[Vector, float]:
        edges = context_edges_p4(history, memory=self.frozen.memory)
        base, kappa, _ = self._base(p4_cell(history[-1], edges[1] >> 8), edges[0] % 256 == _PAD)
        return base, kappa

    def read_only_base_row(self, key: int) -> Vector:
        """Return the read-only non-cold prior vector for one P4 cell key (0..79)."""
        _require(type(key) is int and 0 <= key < len(self.frozen.rows))
        return self._base(key, False)[0]

    def read_only_root_terms(self) -> tuple[tuple[float, ...], float, float]:
        """Return immutable ``(partial_probs, remainder, prior_mass)`` for the CTW root."""
        root = self._root
        weight = root.stop()
        scale = weight / (root.total + _P4_MASS)
        remainder = 1.0 - weight
        prior_mass = scale * _P4_MASS
        partial = [0.0] * self.k
        for i, count in root.counts.items():
            partial[i] = scale * count
        return tuple(partial), remainder, prior_mass

    def read_only_probabilities(
        self,
        history: Context,
        *,
        base_rows: tuple[Vector, ...] | list[Vector],
        root_partial: tuple[float, ...],
        root_remainder: float,
        root_prior: float,
    ) -> Vector:
        """Evaluate depth-5 CTW action probabilities using a caller-held read cache.

        Read-only: never mutates tree nodes, LRU leaves, or session counters.
        """
        if not history:
            raise ValueError("empty history")
        edges = context_edges_p4(history, memory=self.frozen.memory)
        base = base_rows[p4_cell(history[-1], edges[1] >> 8)]
        p = list(root_partial)
        remain = root_remainder
        prior = root_prior
        node = self._root
        for edge in edges:
            child = node.children.get(edge)
            if child is None:
                prior += remain
                break
            node = child
            weight = remain * node.stop()
            remain -= weight
            scale = weight / (node.total + _P4_MASS)
            prior += scale * _P4_MASS
            for i, count in node.counts.items():
                p[i] += scale * count
        for i, probability in enumerate(base):
            p[i] += prior * probability
        return tuple(p)

    def predict(self, history: Context) -> Plan:
        if not history:
            raise ValueError("empty history")
        sig = history[-1]
        edges = context_edges_p4(history, memory=self.frozen.memory)
        key = p4_cell(sig, edges[1] >> 8)
        base, _, _ = self._base(key, sig.last_state is None)
        p = [0.0] * self.k
        remain, prior = 1.0, 0.0
        node = self._root
        while True:
            weight = remain * node.stop()
            remain -= weight
            scale = weight / (node.total + _P4_MASS)
            prior += scale * _P4_MASS
            for i, count in node.counts.items():
                p[i] += scale * count
            if node.depth == DEPTH:
                break
            child = node.children.get(edges[node.depth])
            if child is None:
                prior += remain
                break
            node = child
        for i, value in enumerate(base):
            p[i] += prior * value
        order = sorted(range(self.k), key=p.__getitem__, reverse=True)
        top = order[0]
        allowed: CountRow = _READY_P4[sig.phase]
        if sig.incident == 3:
            allowed = (8,)
        elif sig.incident == 2:
            allowed = (7, 1) if sig.phase == 0 else (7,)
        elif sig.incident == 1:
            allowed = (3,) if sig.retry_used else (6, 7)
        chosen = top if top in allowed else next(j for j in order if j in allowed)
        tracker = self._rows.get(key)
        trials = tracker.n if tracker is not None else 0
        return Plan(
            tuple(p),
            tuple(order[:3]),
            EXTENDED_ACTIONS[chosen],
            PROMPTS[chosen],
            self.frozen.hint(sig, top, p[top]),
            trials,
        )

    def _reserve(self, edges: CountRow) -> list[_P4Node]:
        node = self._root
        path = [node]
        for edge in edges:
            child = node.children.get(edge)
            if child is None:
                break
            path.append(child)
            node = child
        self._leaves.pop(node, None)
        while self.node_count + DEPTH - node.depth > self._max_nodes:
            victim, _ = self._leaves.popitem(last=False)
            parent = victim.parent
            if parent is None:
                raise RuntimeError("cannot evict root")
            del parent.children[victim.edge]
            if not parent.children and parent is not node and parent is not self._root:
                self._leaves[parent] = None
            self.node_count -= 1
            self.evictions += 1
        for edge in edges[node.depth :]:
            child = _P4Node(node, edge, node.depth + 1)
            node.children[edge] = child
            path.append(child)
            node = child
            self.node_count += 1
        self._leaves[node] = None
        return path

    def observe(self, history: Context, actual: str) -> float:
        y = EXTENDED_ACTIONS.index(actual, 0, self.k)
        if self.turns >= _LIMIT:
            raise OverflowError("start a new epoch")
        edges = context_edges_p4(history, memory=self.frozen.memory)
        sig = history[-1]
        key = p4_cell(sig, edges[1] >> 8)
        base, _, row = self._base(key, sig.last_state is None)
        ratio = base[y]
        pseudo = _P4_MASS * ratio
        for node in reversed(self._reserve(edges)):
            q = (node.counts.get(y, 0) + pseudo) / (node.total + _P4_MASS)
            stop = node.stop()
            node.update(y, q, ratio)
            ratio = stop * q + (1.0 - stop) * ratio
        self._rows[key] = row
        row.counts[y] += 1
        row.n += 1
        if sig.last_state is None:
            self._session_n = 0
            self._session_hits = 0
        self._session_n += 1
        self._session_hits += int(y == row.anchor)
        return ratio

    def dumps_bytes(self) -> bytes:
        """Canonical little-endian binary snapshot (<= 190 KiB)."""
        fit = self.frozen
        data = bytearray(
            _P4_HEADER.pack(
                _P4_MAGIC,
                self.k,
                fit.memory,
                self.adaptive,
                self.node_count,
                self.evictions,
                self._session_n,
                self._session_hits,
                *fit.cutoffs,
            )
        )
        data.extend(struct.pack("<1280d", *fit.strength))
        data.extend(fit.supported)
        rows = struct.Struct(f"<{self.k}I")
        for key, counts in enumerate(fit.rows):
            data.extend(rows.pack(*counts))
            tracked = self._rows.get(key)
            data.extend(rows.pack(*(tracked.counts if tracked else (0,) * self.k)))
        layout = struct.Struct(f"<HHH4d{self.k}I")
        rank = {leaf: i for i, leaf in enumerate(self._leaves, 1)}
        queue: list[tuple[int, _P4Node]] = [(0, self._root)]
        for index, (parent, node) in enumerate(queue):
            data.extend(
                layout.pack(
                    parent,
                    node.edge,
                    rank.get(node, 0),
                    node.local,
                    node.lc,
                    node.split,
                    node.sc,
                    *(node.counts.get(i, 0) for i in range(self.k)),
                )
            )
            queue.extend((index, node.children[e]) for e in sorted(node.children))
        data.extend(hashlib.sha256(data).digest())
        _require(len(data) <= P4_MAX_SNAPSHOT_BYTES)
        return bytes(data)

    @classmethod
    def loads_bytes(cls, raw: bytes, *, max_nodes: int = MAX_NODES) -> Self:
        """Restore canonical P4 binary snapshot, rejecting corruption or bad structure."""
        _require(type(max_nodes) is int and 1 <= max_nodes <= MAX_NODES)
        _require(
            type(raw) is bytes
            and _P4_HEADER.size + 32 <= len(raw) <= P4_MAX_RAW_BYTES
            and hashlib.sha256(raw[:-32]).digest() == raw[-32:]
        )
        magic, k, memory, adaptive, size, evictions, n, hits, *cuts = _P4_HEADER.unpack_from(raw)
        _require(magic == _P4_MAGIC and k in (10, 11) and 1 <= size <= max_nodes and hits <= n)
        rows = struct.Struct(f"<{k}I")
        layout = struct.Struct(f"<HHH4d{k}I")
        pos = _P4_HEADER.size + 1280 * 9
        _require(len(raw) == pos + _P4_CELLS * 2 * rows.size + size * layout.size + 32)
        strength = struct.unpack_from("<1280d", raw, _P4_HEADER.size)
        fit: list[CountRow] = []
        counts: list[CountRow] = []
        for _ in range(_P4_CELLS):
            fit.append(rows.unpack_from(raw, pos))
            counts.append(rows.unpack_from(raw, pos + rows.size))
            pos += rows.size * 2
        model = cls(
            Frozen(
                tuple(fit),
                strength,
                tuple(cuts),
                memory,
                raw[_P4_HEADER.size + 1280 * 8 : _P4_HEADER.size + 1280 * 9],
            ),
            adaptive=adaptive,
            max_nodes=max_nodes,
        )
        model._session_n, model._session_hits = n, hits
        model.node_count, model.evictions = size, evictions
        for key, row in enumerate(counts):
            if sum(row):
                tracker = _make_tracker(key, fit[key])
                tracker.counts, tracker.n = list(row), sum(row)
                model._rows[key] = tracker
        nodes: list[_P4Node] = []
        ranks: dict[int, _P4Node] = {}
        for i in range(size):
            parent, edge, rank, e, ec, s, sc, *values = layout.unpack_from(raw, pos)
            pos += layout.size
            if i == 0:
                _require(parent == edge == rank == 0)
                node = model._root
            else:
                _require(parent < i)
                p = nodes[parent]
                _require(p.depth < DEPTH and edge not in p.children)
                if p.depth == 0:
                    _require(1 <= edge // 256 <= 20)
                elif p.edge % 256 == _PAD:
                    _require(edge == _PAD)
                else:
                    _require(edge < (1024 if p.depth == 1 and memory else 256))
                node = _P4Node(p, edge, p.depth + 1)
                p.children[edge] = node
            _require(
                all(math.isfinite(x) for x in (e, ec, s, sc))
                and e <= 0
                and s <= 0
                and abs(ec) <= math.ulp(e)
                and abs(sc) <= math.ulp(s)
                and (node.depth != DEPTH or s == sc == 0)
            )
            node.local, node.lc, node.split, node.sc = e, ec, s, sc
            node.counts = {j: x for j, x in enumerate(values) if x}
            node.total = sum(values)
            _require(node.total <= _LIMIT and (not i or node.total > 0))
            nodes.append(node)
            if rank:
                _require(rank not in ranks)
                ranks[rank] = node
        _require(set(ranks) == set(range(1, len(ranks) + 1)))
        _require(set(ranks.values()) == {v for v in nodes[1:] if not v.children})
        model._leaves = OrderedDict((ranks[j], None) for j in sorted(ranks))
        for node in nodes:
            if node.children:
                for j in range(k):
                    _require(
                        sum(c.counts.get(j, 0) for c in node.children.values())
                        <= node.counts.get(j, 0)
                    )
        for j in range(k):
            _require(sum(r[j] for r in counts) == model._root.counts.get(j, 0))
        _require(n <= model.turns and size + evictions <= 1 + DEPTH * model.turns)
        _require(model.dumps_bytes() == raw)
        return model

    def dumps(self) -> str:
        """Compact ASCII JSON envelope ``sonder.factored-ctw.v2`` (<= 190 KiB)."""
        raw = self.dumps_bytes()
        compressed = zlib.compress(raw, level=6)
        body = base64.b64encode(compressed).decode("ascii")
        encoded = json.dumps(
            [P4_SCHEMA, hashlib.sha256(raw).hexdigest(), body],
            separators=(",", ":"),
        )
        _require(len(encoded) <= P4_MAX_SNAPSHOT_BYTES)
        return encoded

    @classmethod
    def loads(cls, raw: str) -> Self:
        """Restore a ``sonder.factored-ctw.v2`` ASCII JSON snapshot fail-closed."""
        _require(type(raw) is str and len(raw) <= P4_MAX_SNAPSHOT_BYTES and raw.isascii())
        try:
            obj = json.loads(raw, parse_constant=_reject_nonfinite)
            _require(
                isinstance(obj, list)
                and len(obj) == 3
                and obj[0] == P4_SCHEMA
                and type(obj[1]) is str
                and type(obj[2]) is str
            )
            compressed = base64.b64decode(obj[2], validate=True)
            decompressor = zlib.decompressobj()
            data = decompressor.decompress(compressed, P4_MAX_RAW_BYTES + 1)
            _require(
                len(data) <= P4_MAX_RAW_BYTES
                and not decompressor.unconsumed_tail
                and decompressor.eof
                and not decompressor.unused_data
            )
            _require(hashlib.sha256(data).hexdigest() == obj[1])
            model = cls.loads_bytes(data)
            _require(model.dumps() == raw)
            return model
        except (TypeError, struct.error, RecursionError, OverflowError, ValueError, zlib.error) as exc:
            raise ValueError("invalid P4 factored CTW snapshot") from exc


def load_factored_ctw_snapshot(raw: str) -> P4ConformalCtwPlanner | FactoredFrontierCtwPlanner:
    """Load either ``sonder.factored-ctw.v2`` (P4) or legacy ``v1`` (P3) fail-closed."""
    _require(type(raw) is str and len(raw) <= MAX_SNAPSHOT_BYTES and raw.isascii())
    try:
        obj = json.loads(raw, parse_constant=_reject_nonfinite)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid factored CTW snapshot") from exc
    if isinstance(obj, list) and len(obj) == 3:
        if obj[0] == P4_SCHEMA:
            _require(len(raw) <= P4_MAX_SNAPSHOT_BYTES and type(obj[1]) is str and type(obj[2]) is str)
            try:
                compressed = base64.b64decode(obj[2], validate=True)
                decompressor = zlib.decompressobj()
                data = decompressor.decompress(compressed, P4_MAX_RAW_BYTES + 1)
                _require(
                    len(data) <= P4_MAX_RAW_BYTES
                    and not decompressor.unconsumed_tail
                    and decompressor.eof
                    and not decompressor.unused_data
                )
                _require(hashlib.sha256(data).hexdigest() == obj[1])
                model_p4 = P4ConformalCtwPlanner.loads_bytes(data)
                _require(model_p4.dumps() == raw)
                return model_p4
            except (TypeError, struct.error, RecursionError, OverflowError, ValueError, zlib.error) as exc:
                raise ValueError("invalid P4 factored CTW snapshot") from exc
        if obj[0] == FACTORED_CTW_SCHEMA:
            return FactoredFrontierCtwPlanner.loads(raw)
    raise ValueError("unsupported factored CTW snapshot schema")


JointPlanner = FactoredFrontierCtwPlanner

__all__ = [
    "ACTIONS",
    "DEPTH",
    "EXTENDED_ACTIONS",
    "FACTORED_CTW_SCHEMA",
    "FRONTIERS",
    "MAX_BYTES",
    "MAX_NODES",
    "MAX_SNAPSHOT_BYTES",
    "MIN_PRECISION",
    "MIN_TRIALS",
    "P3_PLANNER_BACKEND",
    "P4_ALPHA",
    "P4_MAX_RAW_BYTES",
    "P4_MAX_SNAPSHOT_BYTES",
    "P4_SCHEMA",
    "PLANNER_BACKEND",
    "PROMPTS",
    "REGIMES",
    "TAU_PREFETCH",
    "Context",
    "FactoredFrontierCtwPlanner",
    "Frozen",
    "HintPolicy",
    "JointPlanner",
    "P4ConformalCtwPlanner",
    "Plan",
    "Signal",
    "conformal_quantile",
    "context_edges",
    "context_edges_p4",
    "forecast_summary",
    "infer_frontier_kind",
    "load_factored_ctw_snapshot",
    "p4_cell",
    "signal_for",
]
