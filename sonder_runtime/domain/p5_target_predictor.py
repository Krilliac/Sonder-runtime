"""Pure P5 discounted sticky Dirichlet ``(action, target_slot)`` conditional ranker.

Ported from Wave-16 ``lane05`` (``p5_predictor.py``) and extended for real
workspace paths with a bounded 64-slot dynamic LRU vocabulary (still strictly
``<= 48 KiB`` per snapshot). Reuses
:class:`sonder_runtime.domain.factored_ctw_planner.P4ConformalCtwPlanner` with
a compact 160-node budget (enforced across both construction and snapshot
restore).

CRITICAL POLICY BOUNDARY:
- **P4** (``P4ConformalCtwPlanner``) remains the SOLE proactive prefetch /
  suggestion gate (0 wrong hints on held-out calibration).
- **P5** is used strictly for **passive composer ``<slot>`` target ranking**
  (``Alt+N`` / slot fill order) and ``/next`` (``--preview`` / ``--json``)
  ranked target-slot candidates. ``P5Forecast.suggestion`` is always ``None``
  unless explicitly opted into for isolated research testing.

Security invariants:
- Zero I/O, zero ``os.environ``, zero ambient clock, zero regexes.
- Strict whole-field admission (``1..48`` printable ASCII, no traversal, no
  absolute paths, no control/format chars, and linear-time
  :func:`has_credential_assignment` screening) before any mutation.
- Strictly isolated per project scope by the caller (``NextPromptService``).
"""
from __future__ import annotations

import hashlib
import math
import struct
import unicodedata
from collections.abc import Callable
from typing import NamedTuple, Self, TypeAlias

from sonder_runtime.domain.factored_ctw_planner import (
    _P4_CELLS,
    _P4_HEADER,
    ACTIONS,
    Context,
    Frozen,
    P4ConformalCtwPlanner,
    Plan,
    Vector,
)
from sonder_runtime.domain.next_prompt import has_credential_assignment

TARGET_RANKER_BACKEND = "p5_sticky_dirichlet"
P5_MAX_NODES = 160
P5_MAX_TARGET_CHARS = 48
CAPACITY = 64
MAX_SNAPSHOT_BYTES = 48 * 1024

# Closed public reference vocabulary (40 module stems x 4 roles = 160 entries).
_MODULES = (
    "cache", "codec", "parser", "lexer", "cursor", "stream", "buffer", "index",
    "planner", "queue", "scheduler", "router", "runner", "worker", "adapter", "store",
    "model", "schema", "format", "layout", "metrics", "events", "render", "widget",
    "catalog", "search", "filter", "sort", "report", "export", "config", "client",
    "server", "batch", "dataset", "loader", "mapper", "validator", "timer", "clock",
)
CATALOG: tuple[str, ...] = tuple(
    name
    for module in _MODULES
    for name in (
        f"src/{module}.py",
        f"tests/test_{module}.py",
        f"check_{module}",
        f"docs/{module}.md",
    )
)
_IDS: dict[str, int] = {name: i for i, name in enumerate(CATALOG)}
_INVISIBLE_CATS = frozenset({"Cc", "Cf", "Zl", "Zp"})
_SAFE_TARGET_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/"
)
_DOC_EXTS = (".md", ".rst", ".txt")
_CODE_EXTS = (
    ".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go",
    ".c", ".h", ".cpp", ".hpp", ".dart", ".toml", ".json", ".yaml", ".yml",
)

# Role mapping for the 10 canonical P4 actions.
# Role 4 repeats the previous concrete target without projecting its artifact kind.
_ROLE: tuple[int, ...] = (0, 0, 1, 2, 0, 3, 4, 0, 4, 2)
_ROLES = 5
_STICK: tuple[float, ...] = (1.6, 3.4, 2.8, 1.5, 2.6, 0.6, 13.0, 1.2, 4.0, 1.0)
_PROJECT: tuple[float, ...] = (4.0, 8.0, 11.0, 7.0, 6.0, 6.0, 0.0, 8.0, 0.0, 6.0)
_RECENT = 6
_DEGREE = 3
# Finite-horizon exponential decay kernels (stamps count completed turns).
_SHORT: tuple[float, ...] = tuple(2.0 ** (-d / 5.0) for d in range(256)) + (0.0,)
_LONG: tuple[float, ...] = tuple(2.0 ** (-d / 48.0) for d in range(1024)) + (0.0,)

_Counts: TypeAlias = dict[int, tuple[int, float]]
SlotRow: TypeAlias = list[tuple[float, int]]  # descending (probability, slot ID)
Rank: TypeAlias = tuple[float, int, int]  # (joint probability, action ID, slot ID)
Pair: TypeAlias = tuple[int, int]

# P5S2 frame: magic(4) + p4_len(H) + active_count(B) + run(B) + cutoffs(4d)
_FRAME = struct.Struct("<4sHBB4d")
_RECORD = struct.Struct("<BId")
_MAGIC = b"P5S2"
_P4_BOUND = _P4_HEADER.size + 1280 * 9 + 80 * 80 + P5_MAX_NODES * 78 + 32
# Worst case: frame + P4 + 64 * (1-byte id + 1-byte len + 48-byte name) + lengths + records + sha256
SNAPSHOT_BOUND: int = (
    _FRAME.size
    + _P4_BOUND
    + CAPACITY * (2 + P5_MAX_TARGET_CHARS)
    + _ROLES * (1 + CAPACITY)
    + _RECORD.size * _ROLES * (_RECENT + CAPACITY * _DEGREE)
    + 32
)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid P5 target predictor state")


def is_safe_slot_target(value: object) -> bool:
    """Validate a bounded safe workspace-relative or catalog target slot identifier."""
    if type(value) is not str:
        return False
    if not 1 <= len(value) <= P5_MAX_TARGET_CHARS:
        return False
    if not value.isascii():
        return False
    if any(ch not in _SAFE_TARGET_CHARS for ch in value):
        return False
    if any(
        ord(ch) < 32
        or ord(ch) == 127
        or unicodedata.category(ch) in _INVISIBLE_CATS
        for ch in value
    ):
        return False
    if value.startswith(("/", ".", "-")):
        return False
    if "//" in value or ".." in value:
        return False
    parts = value.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return False
    return not has_credential_assignment(value)


def target_id(value: object) -> int:
    """Exact whole-field admission against the closed public reference catalog."""
    if type(value) is str and is_safe_slot_target(value):
        index = _IDS.get(value)
        if index is not None:
            return index
    raise ValueError("unapproved target")


def infer_target_role_and_stem(target: str) -> tuple[int, str]:
    """Infer artifact role (0=src, 1=test, 2=check, 3=doc) and lowercase module stem."""
    lowered = target.lower()
    base = lowered.rsplit("/", 1)[-1]
    if base.startswith("check_"):
        return 2, base[6:]
    if lowered.startswith("docs/") or base.endswith(_DOC_EXTS):
        stem = base
        for ext in _DOC_EXTS:
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
                break
        return 3, stem
    if base.startswith("test_") or lowered.startswith("tests/") or base.endswith("_test.py"):
        stem = base
        for ext in _CODE_EXTS:
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
                break
        if stem.startswith("test_"):
            stem = stem[5:]
        elif stem.endswith("_test"):
            stem = stem[:-5]
        return 1, stem
    stem = base
    for ext in _CODE_EXTS:
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    return 0, stem


def _touch(row: _Counts, slot: int, now: int, decay: Vector, limit: int) -> None:
    last, weight = row.pop(slot, (now, 0.0))
    if len(row) == limit:
        del row[next(iter(row))]
    row[slot] = now, 1.0 + weight * decay[min(now - last, len(decay) - 1)]


class _Sketch:
    """One 64-slot dynamic LRU ring, role marginals ``R_{rs}``, and co-edit graph ``G_{rjs}``."""

    def __init__(self) -> None:
        self.active: dict[int, None] = {}
        self.slot_names: dict[int, str] = {}
        self.name_to_slot: dict[str, int] = {}
        self.slot_meta: dict[int, tuple[int, str]] = {}
        self.recent: list[_Counts] = [{} for _ in range(_ROLES)]
        self.graph: dict[tuple[int, int], _Counts] = {}
        self.run = 0
        self.turn = 0
        self.last = -1
        self.leaders: tuple[int, ...] = ()
        self.evidence: list[dict[int, float]] = []

    def _allocate_slot(self, name: str) -> tuple[int, bool]:
        existing = self.name_to_slot.get(name)
        if existing is not None:
            return existing, False
        if len(self.active) < CAPACITY:
            for candidate in range(CAPACITY):
                if candidate not in self.active:
                    return candidate, True
        victim = next(iter(self.active))
        self._evict(victim)
        return victim, True

    def _evict(self, victim: int) -> None:
        del self.active[victim]
        old_name = self.slot_names.pop(victim, None)
        if old_name is not None:
            self.name_to_slot.pop(old_name, None)
        self.slot_meta.pop(victim, None)
        for r, marginal in enumerate(self.recent):
            marginal.pop(victim, None)
            self.graph.pop((r, victim), None)
        for edges in self.graph.values():
            edges.pop(victim, None)

    def name_of(self, slot: int) -> str:
        return self.slot_names.get(slot, "")

    def update(self, action: int, target_name: str, start: bool) -> None:
        prev = -1 if start else self.last
        role = _ROLE[action]
        self.turn += 1
        slot, admitted = self._allocate_slot(target_name)
        self.run = min(3, self.run + 1) if slot == prev else 1
        if not admitted:
            del self.active[slot]
        self.active[slot] = None
        if admitted:
            self.slot_names[slot] = target_name
            self.name_to_slot[target_name] = slot
            self.slot_meta[slot] = infer_target_role_and_stem(target_name)
            self.leaders = tuple(sorted(self.active, reverse=True)[:3])
        self.last = slot
        _touch(self.recent[role], slot, self.turn, _SHORT, _RECENT)
        if prev >= 0 and prev in self.active:
            edges = self.graph.setdefault((role, prev), {})
            _touch(edges, slot, self.turn, _LONG, _DEGREE)
        self._index()

    def _find_sibling(self, prev_slot: int, target_role: int) -> int | None:
        prev_meta = self.slot_meta.get(prev_slot)
        if prev_meta is None:
            return None
        prev_stem = prev_meta[1]
        if not prev_stem:
            return None
        # Prefer the most recently touched matching sibling in the 64-slot ring.
        matched: int | None = None
        for sid in self.active:
            meta = self.slot_meta.get(sid)
            if meta is not None and meta[0] == target_role and meta[1] == prev_stem:
                matched = sid
        return matched

    def _index(self) -> None:
        """Maintain the five shared decayed sufficient-statistic rows for this tick."""
        now = self.turn
        rows: list[dict[int, float]] = []
        for r, marginal in enumerate(self.recent):
            values = {
                s: 0.55 * w * _SHORT[min(now - t, 256)]
                for s, (t, w) in marginal.items()
            }
            edges = self.graph.get((r, self.last))
            if edges:
                for s, (stamp, count) in edges.items():
                    values[s] = values.get(s, 0.0) + 1.4 * count * _LONG[min(now - stamp, 1024)]
            for s in self.leaders:
                values.setdefault(s, 0.0)
            rows.append(values)
        self.evidence = rows

    def row(self, action: int, start: bool, compact: bool = True) -> SlotRow:
        """Rank positive increments plus the three highest-ID floor candidates."""
        n = len(self.active)
        if not n:
            return []
        role = _ROLE[action]
        if start:
            mass = {
                s: 0.55 * w * _SHORT[min(self.turn - t, 256)]
                for s, (t, w) in self.recent[role].items()
            }
            for s in self.leaders:
                mass.setdefault(s, 0.0)
        else:
            mass = self.evidence[role].copy()
            prev = self.last
            if prev in self.active:
                mass[prev] = mass.get(prev, 0.0) + _STICK[action] * (1.0, 1.0, 1.2, 1.35)[self.run]
                if role < 4:
                    projected = self._find_sibling(prev, role)
                    if projected is not None:
                        mass[projected] = mass.get(projected, 0.0) + _PROJECT[action]
        scale = 1.0 / (0.85 + sum(mass.values()))
        floor = 0.85 / n
        if not compact:
            for s in self.active:
                mass.setdefault(s, 0.0)
        result = [((w + floor) * scale, s) for s, w in mass.items()]
        result.sort(reverse=True)
        return result


class P5Forecast(NamedTuple):
    """Joint ``(action, target_slot)`` forecast with proactive suggestions gated off."""

    plan: Plan
    top: tuple[Rank, ...]
    members: tuple[Pair, ...] | None
    suggestion: tuple[str, str] | None

    def covers(self, action: int, slot: int) -> bool:
        return self.members is None or (action, slot) in self.members


def rank_joint(
    plan: Plan,
    row: Callable[[int, bool], SlotRow],
    start: bool,
    q: float,
    expand: Callable[[int, bool], SlotRow] | None = None,
    *,
    name_lookup: Callable[[int], str] | None = None,
    allow_proactive_suggestion: bool = False,
) -> P5Forecast:
    """Exact top-3 joint ranking and margin set; proactive suggestions disabled by default."""
    p = plan.probabilities
    best: list[Rank] = []
    visited: list[tuple[int, SlotRow]] = []
    peak = 0.0
    for a in sorted(range(len(p)), key=p.__getitem__, reverse=True):
        pa = p[a]
        if len(best) >= 3 and pa < best[2][0] and (peak <= q or peak - pa > q):
            break
        scores = row(a, start)
        if not scores:
            return P5Forecast(plan, (), None, None)
        visited.append((a, scores))
        for w, s in scores[:3]:
            best.append((pa * w, a, s))
        best.sort(reverse=True)
        del best[3:]
        peak = best[0][0]
    if peak <= q:
        return P5Forecast(plan, tuple(best), None, None)
    selected: list[Pair] = []
    for a, scores in visited:
        if expand is not None and peak - p[a] * scores[-1][0] <= q:
            scores = expand(a, start)
        for w, s in scores:
            if peak - p[a] * w > q:
                break
            selected.append((a, s))
    suggestion: tuple[str, str] | None = None
    if allow_proactive_suggestion and len(selected) == 1 and plan.prefetch is not None:
        a, s = selected[0]
        if a == plan.top[0] and ACTIONS[a] == plan.action:
            resolved = name_lookup(s) if name_lookup is not None else (CATALOG[s] if s < len(CATALOG) else "")
            if resolved:
                suggestion = ACTIONS[a], resolved
    return P5Forecast(plan, tuple(best), tuple(selected), suggestion)


class P5TargetPredictor:
    """Per-project P5 discounted sticky Dirichlet conditional target-slot ranker."""

    def __init__(
        self,
        fit: Frozen | None = None,
        cutoffs: Vector = (1.0,) * 4,
        *,
        allow_proactive_suggestion: bool = False,
    ) -> None:
        self._p4 = P4ConformalCtwPlanner(fit, max_nodes=P5_MAX_NODES)
        _require(self._p4.k == len(ACTIONS))
        _require(len(cutoffs) == 4 and all(math.isfinite(q) and 0.0 <= q <= 1.0 for q in cutoffs))
        _require(type(allow_proactive_suggestion) is bool)
        self.cutoffs = tuple(cutoffs)
        self._allow_proactive_suggestion = allow_proactive_suggestion
        self._sketch = _Sketch()

    @property
    def active(self) -> tuple[int, ...]:
        return tuple(self._sketch.active)

    @property
    def active_targets(self) -> tuple[str, ...]:
        return tuple(self._sketch.slot_names[i] for i in self._sketch.active)

    @property
    def turns(self) -> int:
        return self._sketch.turn

    @property
    def action_planner(self) -> P4ConformalCtwPlanner:
        return self._p4

    def conditional(self, action: int, start: bool) -> SlotRow:
        return self._sketch.row(action, start, compact=False)

    def predict(self, history: Context) -> P5Forecast:
        """Return exact top-3 ``(action, target_slot)`` ranking (passive by default)."""
        plan = self._p4.predict(history)
        signal = history[-1]
        return rank_joint(
            plan,
            self._sketch.row,
            signal.last_state is None,
            self.cutoffs[signal.incident],
            self.conditional,
            name_lookup=self._sketch.name_of,
            allow_proactive_suggestion=self._allow_proactive_suggestion,
        )

    def rank_targets(
        self,
        history: Context,
        *,
        action: str | None = None,
        limit: int = 5,
    ) -> tuple[dict[str, object], ...]:
        """Return passive ranked target-slot candidates for composer ``<slot>`` / ``/next``."""
        cap = max(1, min(CAPACITY, int(limit)))
        if action is not None and action in ACTIONS:
            action_idx = ACTIONS.index(action)
            start = history[-1].last_state is None
            rows = self.conditional(action_idx, start)[:cap]
            return tuple(
                {
                    "rank": idx,
                    "action": action,
                    "target": self._sketch.name_of(slot_idx),
                    "probability": round(float(prob), 6),
                }
                for idx, (prob, slot_idx) in enumerate(rows, start=1)
                if self._sketch.name_of(slot_idx)
            )
        forecast = self.predict(history)
        return tuple(
            {
                "rank": idx,
                "action": ACTIONS[action_idx],
                "target": self._sketch.name_of(slot_idx),
                "probability": round(float(prob), 6),
            }
            for idx, (prob, action_idx, slot_idx) in enumerate(forecast.top[:cap], start=1)
            if self._sketch.name_of(slot_idx)
        )

    def observe(self, history: Context, action: str, target: str) -> None:
        """Validate safe target admission before updating P4 and the sticky Dirichlet sketch."""
        if not is_safe_slot_target(target):
            raise ValueError("unapproved target")
        if type(action) is not str or action not in ACTIONS:
            raise ValueError("unapproved action")
        self._p4.observe(history, action)
        self._sketch.update(ACTIONS.index(action), target, history[-1].last_state is None)

    def dumps(self) -> bytes:
        """Canonical little-endian binary snapshot (<= 48 KiB) with SHA-256."""
        p4 = self._p4.dumps_bytes()
        z = self._sketch
        out = bytearray(_FRAME.pack(_MAGIC, len(p4), len(z.active), z.run, *self.cutoffs))
        out.extend(p4)
        for slot_id in z.active:
            raw_name = z.slot_names[slot_id].encode("ascii")
            _require(1 <= len(raw_name) <= P5_MAX_TARGET_CHARS)
            out.append(slot_id)
            out.append(len(raw_name))
            out.extend(raw_name)
        for role, marginal in enumerate(z.recent):
            for source in (-1, *z.active):
                row = marginal if source < 0 else z.graph.get((role, source), {})
                out.append(len(row))
                for s, (stamp, weight) in row.items():
                    out.extend(_RECORD.pack(s, stamp, weight))
        out.extend(hashlib.sha256(out).digest())
        _require(len(out) <= SNAPSHOT_BOUND <= MAX_SNAPSHOT_BYTES)
        return bytes(out)

    @classmethod
    def loads(cls, raw: bytes) -> Self:
        """Restore canonical P5 binary snapshot, enforcing ``P5_MAX_NODES`` and safety."""
        _require(type(raw) is bytes and _FRAME.size + 32 <= len(raw) <= SNAPSHOT_BOUND)
        _require(hashlib.sha256(raw[:-32]).digest() == raw[-32:])
        magic, size, n, run, *cuts = _FRAME.unpack_from(raw)
        _require(magic == _MAGIC and n <= CAPACITY)
        pos = _FRAME.size
        end = len(raw) - 32
        _require(pos + size <= end)
        action = P4ConformalCtwPlanner.loads_bytes(raw[pos : pos + size], max_nodes=P5_MAX_NODES)
        model = cls(action.frozen, tuple(cuts))
        model._p4 = action
        z = model._sketch
        z.turn = action.turns
        pos += size
        ids: list[int] = []
        seen_names: set[str] = set()
        for _ in range(n):
            _require(pos + 2 <= end)
            slot_id = raw[pos]
            name_len = raw[pos + 1]
            pos += 2
            _require(slot_id < CAPACITY and slot_id not in z.active)
            _require(1 <= name_len <= P5_MAX_TARGET_CHARS and pos + name_len <= end)
            raw_name = raw[pos : pos + name_len]
            pos += name_len
            try:
                decoded_name = raw_name.decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError("non-ASCII target in snapshot") from exc
            _require(is_safe_slot_target(decoded_name) and decoded_name not in seen_names)
            seen_names.add(decoded_name)
            ids.append(slot_id)
            z.active[slot_id] = None
            z.slot_names[slot_id] = decoded_name
            z.name_to_slot[decoded_name] = slot_id
            z.slot_meta[slot_id] = infer_target_role_and_stem(decoded_name)
        _require(n <= z.turn)
        _require((n == z.turn == run == 0) or (n > 0 and 1 <= run <= min(3, z.turn)))
        z.leaders = tuple(sorted(ids, reverse=True)[:3])
        z.last = ids[-1] if ids else -1
        z.run = run
        for role in range(_ROLES):
            for source in (-1, *ids):
                _require(pos < end)
                length = raw[pos]
                pos += 1
                _require(length <= (_RECENT if source < 0 else _DEGREE))
                row: _Counts = {}
                last = 0
                for _ in range(length):
                    _require(pos + _RECORD.size <= end)
                    slot, stamp, weight = _RECORD.unpack_from(raw, pos)
                    pos += _RECORD.size
                    _require(slot in z.active and slot not in row and last < stamp <= z.turn)
                    _require(1.0 <= weight <= (9.0 if source < 0 else 71.0))
                    last = stamp
                    row[slot] = stamp, weight
                if source < 0:
                    z.recent[role] = row
                elif row:
                    z.graph[role, source] = row
        z._index()
        _require(pos == end and model.dumps() == raw)
        return model


P5_P4_CELLS = _P4_CELLS

__all__ = [
    "CAPACITY",
    "CATALOG",
    "MAX_SNAPSHOT_BYTES",
    "P5_MAX_NODES",
    "P5_MAX_TARGET_CHARS",
    "P5_P4_CELLS",
    "SNAPSHOT_BOUND",
    "TARGET_RANKER_BACKEND",
    "P5Forecast",
    "P5TargetPredictor",
    "Pair",
    "Rank",
    "SlotRow",
    "infer_target_role_and_stem",
    "is_safe_slot_target",
    "rank_joint",
    "target_id",
]
