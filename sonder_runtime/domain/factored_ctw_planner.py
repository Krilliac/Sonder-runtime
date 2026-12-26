"""Pure P3 Factored Frontier-Bayes Joint CTW next-action planner.

Ported from Wave-14 ``lane05`` (``ctw_dag_joint_planner.py``). Zero I/O, zero
``os.environ``, zero ambient clock, zero regexes. Single writer per scope.

Model summary:
- First trie edge uses the product code ``(frontier_ready_kind f_t, ci_regime r_t, prev_state s_{t-1})``.
- Depths 2..5 use canonical workflow state history ``s_{t-2..t-5}`` (padded with ``255``).
- Shared hierarchical Dirichlet prior tables ``G_t -> F_t -> B_t -> q_v`` transfer
  evidence across subtrees and give informative phase/incident anchors on cold starts.
- Exact convex mixture normalization (no post-hoc vector renormalization).
- Bottom-up Kahan-compensated log-evidence telescoping (``W'_v / W_v == R_v(y_t)``).
- 2,048-node LRU leaf eviction pins active-path ancestors and never divides out
  retired child lifetimes so telescoping holds identically across evictions.
- Compact ASCII JSON snapshot ``sonder.factored-ctw.v1`` (SHA-256 integrity check,
  max <= 216,297 bytes by omitting the root node's always-zero header triple).
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import struct
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Self, TypeAlias

PLANNER_BACKEND = "p3_factored_ctw"
FACTORED_CTW_SCHEMA = "sonder.factored-ctw.v1"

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
)
_READY: dict[str, tuple[str, ...]] = {
    "implement": ("inspect", "implement", "build", "diagnose"),
    "test": ("test", "build", "diagnose", "inspect"),
    "ci_watch": ("ci_watch", "inspect", "diagnose"),
    "review": ("review", "inspect"),
    "doc_sync": ("doc_sync", "inspect"),
}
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
DEPTH = 5
_K = len(ACTIONS)
_PAD = 255
_LIMIT = 2**32 - 1
_LOG2 = math.log(2.0)
_JOINT = len(FRONTIERS) * len(REGIMES)
_BINS = 20
_HEADER = struct.Struct("<BHQ")  # expanded, node_count, evictions
_ROW = struct.Struct("<10I")
_CELL = struct.Struct("<II")
_ROOT_NODE = struct.Struct("<4d10I")  # root always has parent=edge=rank=0 (saves 6 bytes)
_NODE = struct.Struct("<HHH4d10I")  # parent, edge, LRU rank, two compensated logs, counts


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

    def __post_init__(self) -> None:
        _require(type(self.frontier) is str and self.frontier in FRONTIERS)
        _require(type(self.regime) is str and self.regime in REGIMES)
        _require(type(self.retry_used) is bool)
        s = self.last_state
        _require(s is None or (type(s) is int and 0 <= s <= 254))

    @property
    def pair(self) -> int:
        return FRONTIERS.index(self.frontier) * len(REGIMES) + REGIMES.index(self.regime)

    @property
    def state(self) -> int:
        return _PAD if self.last_state is None else self.last_state

    @property
    def product(self) -> int:
        return (self.pair + 1) * 256 + self.state


def signal_for(
    frontier: str | None,
    ci_action: str | None,
    last_state: int | None,
    *,
    retry_used: bool = False,
) -> Signal | None:
    """Map known ``Triage.action`` constants. Suppress pending or unknown events."""
    if frontier not in FRONTIERS or ci_action not in _CI_ACTIONS:
        return None
    return Signal(frontier, _CI_ACTIONS[ci_action], last_state, retry_used)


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


def context_edges(history: Context, *, expanded: bool = False) -> tuple[int, ...]:
    """P3 keeps only the latest enriched edge. P2 expands every real edge."""
    if not 1 <= len(history) <= DEPTH or any(s.last_state is None for s in history[1:]):
        raise ValueError("supply 1..5 signals with a start marker only at the beginning")
    older = tuple(s.product if expanded else s.state for s in reversed(history[:-1]))
    return (history[-1].product,) + older + (_PAD,) * (DEPTH - len(history))


@dataclass(frozen=True, slots=True)
class Plan:
    probabilities: tuple[float, ...]
    top: tuple[int, ...]  # unmasked model ranking for scoring
    action: str  # constrained next-step advice
    prompt: str
    prefetch: str | None
    trials: int
    calibrated_precision: float | None
    lower_bound: float | None


def forecast_summary(
    plan: Plan,
    *,
    signal: Signal | None = None,
    cold: bool = True,
) -> dict[str, object]:
    """Compact read-only JSON-safe forecast summary for REPL and MCP surfaces."""
    return {
        "planner_backend": PLANNER_BACKEND,
        "action": plan.action,
        "prompt": plan.prompt,
        "prefetch_hint": None if cold else plan.prefetch,
        "frontier": signal.frontier if signal is not None else None,
        "regime": signal.regime if signal is not None else None,
        "top_actions": [
            {"action": ACTIONS[idx], "probability": round(plan.probabilities[idx], 6)}
            for idx in plan.top
        ],
        "probabilities": {
            ACTIONS[idx]: round(prob, 6) for idx, prob in enumerate(plan.probabilities)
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
    """Online reliability of eligible top-1 calls, including withheld hints."""

    def __init__(self) -> None:
        self.cells: list[tuple[int, int]] = [(0, 0)] * (_K * _BINS)

    def plan(self, signal: Signal, probabilities: tuple[float, ...]) -> Plan:
        order = sorted(range(_K), key=probabilities.__getitem__, reverse=True)
        allowed = _READY[signal.frontier]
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
        # Kahan summation. Retain the corrections across snapshot boundaries.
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
    """P3 by default. ``expanded=True`` selects the naive product-alphabet P2."""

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
        """Global -> phase -> phase/regime smoothing, all before the observation."""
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
        # Only the last existing path node can be a leaf. Pin it for the update.
        parent = path[-1]
        self._leaves.pop(parent, None)
        missing = DEPTH - parent.depth
        while self.node_count + missing > MAX_NODES:
            victim, _ = self._leaves.popitem(last=False)
            ancestor = victim.parent
            if ancestor is None:
                raise RuntimeError("cannot evict the root")
            del ancestor.children[victim.edge]
            # Its contribution is frozen in ancestor.split, even upon re-entry.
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
        # q_i = a n_i + b 1[n_i>0] + c B_i. P2 retains M3's seen-type bonus.
        if self.expanded:
            inv = 1.0 / (node.total + 1)
            if node.distinct:
                return inv, 0.25 * inv / node.distinct, 0.75 * inv
            return inv, 0.0, inv
        inv = 1.0 / (node.total + 4)
        return inv, 0.0, 4 * inv

    def _forecast(self, path: list[_Node], signal: Signal, base: tuple[float, ...]) -> Plan:
        # Accumulate stop weights once; a missing subtree predicts exactly B.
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
        """Score and learn one observed action. Return its pre-update probability."""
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
        """Canonical compact JSON (<= 216,297 bytes). Caller owns bounded session history."""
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
        """Restore a trusted local snapshot, rejecting corruption or bad graph structure."""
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


JointPlanner = FactoredFrontierCtwPlanner

__all__ = [
    "ACTIONS",
    "DEPTH",
    "FACTORED_CTW_SCHEMA",
    "FRONTIERS",
    "MAX_BYTES",
    "MAX_NODES",
    "MAX_SNAPSHOT_BYTES",
    "MIN_PRECISION",
    "MIN_TRIALS",
    "PLANNER_BACKEND",
    "PROMPTS",
    "REGIMES",
    "TAU_PREFETCH",
    "Context",
    "FactoredFrontierCtwPlanner",
    "HintPolicy",
    "JointPlanner",
    "Plan",
    "Signal",
    "context_edges",
    "forecast_summary",
    "infer_frontier_kind",
    "signal_for",
]
