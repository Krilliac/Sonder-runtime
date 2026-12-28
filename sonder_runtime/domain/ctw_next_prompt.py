"""Bounded Sparse-Dirichlet Context-Tree Weighting (CTW, M3) workflow predictor.

Pure stdlib, zero I/O, zero ``os.environ``, zero ambient clock, zero regexes.
The caller owns the session boundary, clock, and persistence store.

Context representation:
- Public ``predict`` / ``record`` accept oldest-to-newest state IDs in ``0..254``.
- Internally the trie indexes up to ``depth <= 5`` newest-first states left-padded
  with distinguished start-padding state ``255`` so early events never grant free
  split evidence.
- Output alphabet uses ``K <= 256`` non-recycled template slots.
- Project-scoped trees are keyed strictly by validated 16-hex SHA-256 scope
  digests (zero raw paths or repository names).
- Willems log-evidence recursion stores ``e_s = log E_s`` and ``u_s = log S_s``;
  bounded non-global leaf LRU eviction freezes retired child evidence in ``u_s``
  so ancestor normalization ``sum_y R_s(y) == 1.0`` is preserved exactly.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import struct
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from heapq import nlargest
from typing import Protocol, Self, TypeAlias, cast

MAX_NODES = 2048
MAX_TEMPLATES = 256
MAX_BYTES = 256 * 1024
MAX_DEPTH = 5
DEFAULT_HALF_LIFE_DAYS = 14.0
DEFAULT_PROJECT_BOOST = 2.5
DEFAULT_TAU_SHOW = 0.75
_BODY_LIMIT = 141_000
_TEXT_LIMIT = 65_536
_ROOT = 65535
_PROJECT = 65534
_PAD = 255
_NODE = struct.Struct("<HB5dHH")  # parent, edge, time, E, S, scale, sum, nnz, LRU rank
_CELL = struct.Struct("<Bd")
CTW_SCHEMA = "sonder.ctw.v1"
_LOG2 = math.log(2.0)
_MAX_TURNS = 2**52
_HEX = frozenset("0123456789abcdef")
_SECONDS_PER_DAY = 86_400.0
_REBASE_SCALE_FLOOR = 1e-100
_PREFIXES = (
    "bearer", "authorization", "cookie", "private key", "-----begin", "[redact",
    "[workspace]", "<redacted", "github_pat_", "ghp_", "gho_", "ghu_",
    "ghs_", "ghr_", "glpat-", "pypi-", "ya29.", "sk_live_", "rk_live_",
    "sk_test_", "rk_test_", "gocspx-", "xoxb-", "xoxa-", "xoxp-", "xoxr-",
    "xoxs-", "eyj", "password", "passwd", "passphrase", "api_key", "apikey",
    "secret", "credential", "access_token",
)
_KEY_TOKEN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_AWS_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_TOKEN_STRIP_CHARS = " \t\r\n'\"`()[]{}<>,.;:!?"


def _has_credential_token(text: str) -> bool:
    """Strict O(N) token and sub-token boundary check (zero regex, zero slicing)."""
    for raw_tok in text.split():
        tok = raw_tok.strip(_TOKEN_STRIP_CHARS).casefold()
        n = len(tok)
        if not n:
            continue
        start = 0
        while start < n:
            if tok[start] not in _KEY_TOKEN_CHARS:
                start += 1
                continue
            if (
                tok.startswith("sk-", start)
                or tok.startswith("hf_", start)
                or tok.startswith("npm_", start)
            ):
                end = start + 3
                while end < n and tok[end] in _KEY_TOKEN_CHARS:
                    end += 1
                if end - (start + 3) >= 16:
                    return True
            sep = n
            for idx in range(start, n):
                if tok[idx] in "-_." or tok[idx] not in _KEY_TOKEN_CHARS:
                    sep = idx
                    break
            seg_len = sep - start
            if seg_len == 20 and (
                tok.startswith("asia", start) or tok.startswith("akia", start)
            ):
                all_aws = True
                has_digit = False
                for idx in range(start + 4, sep):
                    ch = tok[idx]
                    if ch not in _AWS_KEY_CHARS:
                        all_aws = False
                        break
                    if ch.isdigit():
                        has_digit = True
                if all_aws and has_digit:
                    return True
            elif seg_len >= 24 and tok.startswith("aiza", start):
                if all(tok[idx] in _KEY_TOKEN_CHARS for idx in range(start + 4, sep)):
                    return True
            start = sep + 1
    return False

Redactor: TypeAlias = Callable[[str], str]


class CTWContext(Protocol):
    """Minimal read-only context protocol consumed by ``WorkflowPredictor``."""

    @property
    def last_prompt(self) -> str: ...

    @property
    def last_tool(self) -> str: ...

    def normalized_outcome(self) -> str: ...

    def resolved_scope_id(self) -> str: ...


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid workflow state")


def _nat(x: object, maximum: int = _MAX_TURNS) -> int:
    if type(x) is not int or not 0 <= x <= maximum:
        raise ValueError("invalid integer")
    return x


def _real(x: object, upper: float = 1e18) -> float:
    if type(x) not in (float, int) or not isinstance(x, (int, float)) or not 0 <= x <= upper:
        raise ValueError("invalid number")
    return float(x)


def _scope(value: str) -> str:
    _check(type(value) is str and (value == "" or (len(value) == 16 and _HEX.issuperset(value))))
    return value


def _blocked(text: str, forbidden_values: tuple[str, ...], redactor: Redactor | None) -> bool:
    if any(val and val in text for val in forbidden_values):
        return True
    if redactor is not None:
        try:
            return redactor(text) != text
        except Exception:  # noqa: BLE001 - fail closed on redactor errors
            return True
    return False


def sanitize_ctw_prompt(
    text: str,
    *,
    secret_values: Iterable[str] = (),
    redactor: Redactor | None = None,
) -> str:
    """Conservative template language guard. Never truncates before checking."""
    if type(text) is not str or not 1 <= len(text) <= 240 or not text.isprintable():
        return ""
    if "\u034f" in text or any(c in text for c in "\\:=@~"):
        return ""
    if not text.isascii() and (
        unicodedata.normalize("NFKC", text) != text
        or any(unicodedata.category(c).startswith("M") for c in text)
    ):
        return ""
    cleaned = " ".join(text.split())
    key = cleaned.casefold()
    if (
        not cleaned
        or ("/" in key.replace("pass/fail", ""))
        or any(p in key for p in _PREFIXES)
        or _has_credential_token(cleaned)
    ):
        return ""
    forbidden = tuple(secret_values)
    if _blocked(text, forbidden, redactor) or (
        cleaned != text and _blocked(cleaned, forbidden, redactor)
    ):
        return ""
    return cleaned


_INTENTS = ("", "debug", "test", "build", "review", "ops", "edit", "research", "general")
_WORDS = tuple(
    frozenset(s.split())
    for s in (
        "error fail failed failure crash traceback exception bug fix broken panic timeout flake regression leak",
        "test tests pytest ctest vitest unittest spec coverage assert repro red green smoke",
        "build compile cmake ninja cargo tsc vite bundle link linker msbuild msvc ubt uht",
        "review diff audit security codeql lint ruff mypy gate gates eslint check verify",
        "doctor preflight status health config backup restore migrate deploy drain update diagnostics",
        "edit patch implement refactor write add update change wire rename create port upgrade close",
        "search find read inspect explain trace map analyze analyse list show where why how locate",
    )
)
_TOOLS = tuple(
    s.split()
    for s in (
        "test pytest ctest vitest unittest",
        "build compile cmake ninja cargo",
        "edit write patch append mkdir delete rename",
        "git commit branch rebase merge stash log",
        "review audit lint mypy ruff diff check gate",
        "doctor preflight status config backup restore migrate drain",
        "read list search grep find inspect digest tools env",
        "run exec shell cmd powershell bash",
    )
)


def _intent_index(text: str) -> int:
    words = set("".join(c if c.isascii() and c.isalnum() else " " for c in text.lower()).split())
    best, idx = 0, 8 if words else 0
    for i, keywords in enumerate(_WORDS, 1):
        n = len(words & keywords)
        if n > best:
            best, idx = n, i
    return idx


def state_id(ctx: CTWContext) -> int:
    """Map ``(intent, tool_family, outcome)`` into a bounded state ID ``0..161``."""
    tool = ctx.last_tool[:256].lower()
    family = next((i for i, group in enumerate(_TOOLS, 1) if any(t in tool for t in group)), 0)
    return 2 * (9 * _intent_index(ctx.last_prompt[:240]) + family) + int(
        ctx.normalized_outcome() == "error"
    )


def _find_slots(text: str) -> tuple[tuple[int, int, str], ...]:
    slots: list[tuple[int, int, str]] = []
    for i, c in enumerate(text):
        if c != "<" or (i and text[i - 1] == "<"):
            continue
        end = text.find(">", i + 1, i + 34)
        if end <= i + 1 or text[end + 1 : end + 2] == ">":
            continue
        name = text[i + 1 : end]
        if name.isascii() and name[0].isalpha() and all(ch.isalnum() or ch in "_-" for ch in name):
            slots.append((i, end + 1, name))
    return tuple(slots)


@dataclass(frozen=True, slots=True)
class CTWPromptCandidate:
    """Lightweight CTW candidate returned before domain conversion."""

    prompt: str
    confidence: float
    intent: str
    slots: tuple[str, ...]
    first_slot_span: tuple[int, int] | None
    source: str = "learned"
    reason: str = "learned workflow [ctw]"
    next_step_preview: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "prompt": self.prompt,
            "confidence": round(self.confidence, 3),
            "intent": self.intent,
            "source": self.source,
            "reason": self.reason,
            "slots": list(self.slots),
            "first_slot_span": list(self.first_slot_span) if self.first_slot_span else None,
            "next_step_preview": self.next_step_preview,
        }


@dataclass(frozen=True, slots=True)
class Forecast:
    """CTW predictive distribution with calibrated top-3 footer gate metrics."""

    probabilities: tuple[float, ...]
    top: tuple[int, ...]
    raw_hit: float
    hit_probability: float
    entropy_bits: float
    bin_id: int
    show: bool

    @property
    def raw_top3_mass(self) -> float:
        return self.raw_hit

    @property
    def calibrated_top3_mass(self) -> float:
        return self.hit_probability

    @property
    def footer_eligible(self) -> bool:
        return self.show


class HitCalibrator:
    """10x2 (raw top-3 mass x half-max entropy) prequential reliability table."""

    def __init__(self) -> None:
        self.trials = [0] * 20
        self.hits = [0] * 20

    def estimate(self, mass: float, entropy: float, size: int) -> tuple[int, float]:
        half_max_entropy = 0.5 * math.log2(size) if size > 1 else 0.0
        index = min(9, max(0, int(10 * mass))) + 10 * int(entropy > half_max_entropy)
        return index, (self.hits[index] + 4.0 * mass) / (self.trials[index] + 4.0)

    def learn(self, index: int, hit: bool) -> None:
        self.trials[index] += 1
        self.hits[index] += int(hit)


@dataclass(slots=True, eq=False)
class _Node:
    parent: _Node | None
    edge: int
    scope: str
    depth: int
    children: dict[int, _Node] = field(default_factory=lambda: dict[int, _Node]())
    counts: dict[int, float] = field(default_factory=lambda: dict[int, float]())
    timestamp: float = 0.0
    log_e: float = 0.0
    log_split: float = 0.0
    scale: float = 1.0
    total: float = 0.0

    def stop(self, depth: int) -> float:
        if self.depth == depth:
            return 1.0
        delta = self.log_split - self.log_e
        if delta > 0.0:
            odds = math.exp(-delta)
            return odds / (1.0 + odds)
        return 1.0 / (1.0 + math.exp(delta))

    def log_w(self, depth: int) -> float:
        if self.depth == depth:
            return self.log_e
        return (
            max(self.log_e, self.log_split)
            + math.log1p(math.exp(-abs(self.log_e - self.log_split)))
            - _LOG2
        )


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=True,
    )


def _text_cost(text: str) -> int:
    return len(_canonical_json(text).encode("utf-8")) + 1


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    _check(len(out) == len(pairs))
    return out


def _reject_nonfinite(_token: str) -> None:
    raise ValueError("invalid constant")


class WorkflowPredictor:
    """Sparse-Dirichlet CTW (M3) predictor with scoped transfer and decay.

    Use ``mode='ctw'`` for M3, ``'py'`` for M2 (interpolated Kneser-Ney), or
    ``'ngram'`` for M1 (trigram, requires ``depth=2``).
    """

    def __init__(
        self,
        templates: Sequence[str] = (),
        *,
        alphabet_size: int = MAX_TEMPLATES,
        depth: int = MAX_DEPTH,
        mode: str = "ctw",
        sparse: bool = True,
        concentration: float = 1.0,
        discount: float = 0.6,
        half_life_days: float | None = DEFAULT_HALF_LIFE_DAYS,
        tau_show: float = DEFAULT_TAU_SHOW,
        project_boost: float = DEFAULT_PROJECT_BOOST,
        max_nodes: int = MAX_NODES,
        redactor: Redactor | None = None,
        secret_values: Iterable[str] = (),
    ) -> None:
        self.size = _nat(alphabet_size, MAX_TEMPLATES)
        self.depth = _nat(depth, MAX_DEPTH)
        self.max_nodes = _nat(max_nodes, MAX_NODES)
        _check(self.max_nodes >= 2 * (self.depth + 1))
        _check(1 <= self.size and len(templates) <= self.size and type(sparse) is bool)
        _check(mode in ("ctw", "py", "ngram") and (mode != "ngram" or depth == 2))
        self.mode = mode
        self.sparse = sparse
        self.beta = _real(concentration, 1024.0)
        self.discount = _real(discount, 1.0)
        self.boost = _real(project_boost, 100.0)
        self.tau_show = _real(tau_show, 1.0)
        _check(self.beta >= 1e-6 and 0.0 < self.discount < 1.0 and self.boost >= 1.0)
        if half_life_days is not None:
            _check(_real(half_life_days, 1e9) >= 1e-9)
        self.half_life_days = None if half_life_days is None else float(half_life_days)
        self.redactor = redactor
        self._names: list[str] = []
        self._ids: dict[str, int] = {}
        self._text_bytes = 0
        forbidden = tuple(secret_values)
        for name in templates:
            _check(
                bool(name)
                and sanitize_ctw_prompt(name, secret_values=forbidden, redactor=redactor) == name
            )
            _check(name.casefold() not in self._ids and self._register(name))
        self._root = _Node(None, 0, "", 0)
        self._projects: dict[str, _Node] = {}
        self._scope_templates: OrderedDict[str, set[int]] = OrderedDict()
        self._unscoped_templates: set[int] = set()
        self._scoped_only_templates: set[int] = set()
        self._leaves: OrderedDict[_Node, None] = OrderedDict()
        self.node_count = 1
        self._cost = _NODE.size
        self.evictions = 0
        self.turn_counter = 0
        self.log_probability = 0.0
        self._time = 0.0
        self.calibration = HitCalibrator()
        self._history: tuple[int, ...] = ()
        self._active_scope = ""

    def reset_session(self) -> None:
        self._history = ()
        self._active_scope = ""

    @property
    def templates(self) -> tuple[str, ...]:
        return tuple(self._names)

    @property
    def log_w(self) -> float:
        return self._root.log_w(self.depth)

    def _register(self, name: str) -> bool:
        cost = _text_cost(name)
        if len(self._names) >= self.size or self._text_bytes + cost > _TEXT_LIMIT:
            return False
        self._text_bytes += cost
        self._ids[name.casefold()] = len(self._names)
        self._names.append(name)
        return True

    def _edges(self, history: Sequence[int]) -> tuple[int, ...]:
        n = min(self.depth, len(history))
        return tuple(_nat(history[-i], 254) for i in range(1, n + 1)) + (_PAD,) * (self.depth - n)

    def _path(self, edges: tuple[int, ...], scope: str) -> list[_Node]:
        node = self._projects.get(scope) if scope else self._root
        if node is None:
            return []
        path = [node]
        for edge in edges:
            child = node.children.get(edge)
            if child is None:
                break
            path.append(child)
            node = child
        return path

    def _reserve(self, paths: list[list[_Node]], y: int) -> None:
        """Pre-reserve paths via non-global leaf LRU eviction with frozen ``log_split``."""
        new = sum(self.depth + 1 - len(path) for path in paths)
        extra = new * (_NODE.size + _CELL.size)
        protected: set[_Node] = set()
        for path in paths:
            if not path:
                extra += 8
            for node in path:
                protected.add(node)
                if y not in node.counts:
                    extra += _CELL.size
        while self.node_count + new > self.max_nodes or self._cost + extra > _BODY_LIMIT:
            victim = next(node for node in self._leaves if node not in protected)
            del self._leaves[victim]
            parent = victim.parent
            if parent is None:
                del self._projects[victim.scope]
                self._cost -= 8
            else:
                del parent.children[victim.edge]
                if not parent.children and parent is not self._root:
                    self._leaves[parent] = None
            # ``log_split`` already retains the retired child's frozen evidence.
            self._cost -= _NODE.size + _CELL.size * len(victim.counts)
            self.node_count -= 1
            self.evictions += 1

    def _extend(self, path: list[_Node], edges: tuple[int, ...], scope: str, now: float = 0.0) -> None:
        if not path:
            root = _Node(None, 0, scope, 0, timestamp=now)
            self._projects[scope] = root
            path.append(root)
            self.node_count += 1
            self._cost += _NODE.size + 8
        parent = path[-1]
        self._leaves.pop(parent, None)
        for edge in edges[parent.depth :]:
            child = _Node(parent, edge, scope, parent.depth + 1, timestamp=now)
            parent.children[edge] = child
            path.append(child)
            parent = child
            self.node_count += 1
            self._cost += _NODE.size
        if parent is not self._root:
            self._leaves[parent] = None

    def _scale(self, node: _Node, now: float, half: float | None) -> float:
        if half is None or now <= node.timestamp or self.mode == "py":
            return node.scale
        return node.scale * math.exp2((node.timestamp - now) / (_SECONDS_PER_DAY * half))

    def _coeff(self, node: _Node, scale: float, boost: float) -> tuple[float, float, float]:
        """Return ``(a, b, c)`` with ``q(y) = a * stored_count + b * seen + c * base(y)``."""
        total = node.total * scale
        beta = self.beta * (4.0 / boost if node.scope else 1.0)
        inv = 1.0 / (total + beta)
        types = len(node.counts)
        if self.mode == "py":
            return inv, -self.discount * inv, (beta + self.discount * types) * inv
        mix = 0.25 * min(1.0, total) if self.sparse and self.mode == "ctw" else 0.0
        return scale * inv, beta * mix * inv / max(1, types), beta * (1.0 - mix) * inv

    def _vector(
        self,
        path: list[_Node],
        now: float,
        base: list[float] | None,
        half: float | None,
        boost: float,
    ) -> list[float]:
        p = [0.0] * self.size
        remain = 1.0
        prior = 1.0 if self.mode == "py" else 0.0
        if self.mode == "ngram":
            path = path[-1:]
        for node in path:
            scale = self._scale(node, now, half)
            a, b, c = self._coeff(node, scale, boost)
            if self.mode == "ctw":
                weight = remain * node.stop(self.depth)
                remain -= weight
            else:
                weight = 1.0
            if self.mode == "py":
                p = [c * x for x in p]
                prior *= c
            else:
                prior += weight * c
            a *= weight
            b *= weight
            for idx, count in node.counts.items():
                p[idx] += a * count + b
        if self.mode == "ctw":
            prior += remain
        elif not path:
            prior = 1.0
        if base is None:
            u = prior / self.size
            return [x + u for x in p]
        return [x + prior * g for x, g in zip(p, base, strict=True)]

    def _update(self, path: list[_Node], y: int, now: float, base: float) -> float:
        """Scalar O(D) bottom-up Willems CTW ratio update."""
        ratio = base
        is_new = True
        for node in reversed(path):
            scale = self._scale(node, now, self.half_life_days)
            counts = node.counts
            old = counts.get(y, 0.0)
            if self.mode == "ctw":
                a, b, c = self._coeff(node, scale, self.boost)
                local = min(1.0, a * old + (b if old else 0.0) + c * base)
                stop = node.stop(self.depth)
                node.log_e += math.log(local)
                if node.depth < self.depth:
                    node.log_split += math.log(ratio)
                ratio = min(1.0, stop * local + (1.0 - stop) * ratio)
            elif self.mode == "py" and not is_new:
                break
            if scale < _REBASE_SCALE_FLOOR:
                new_counts = {i: n * scale for i, n in counts.items() if n * scale > 0.0}
                self._cost -= _CELL.size * (len(counts) - len(new_counts))
                node.counts = counts = new_counts
                scale = 1.0
                node.total = math.fsum(counts.values())
                old = counts.get(y, 0.0)
            node.scale = scale
            node.timestamp = now
            is_new = not old
            if is_new:
                self._cost += _CELL.size
            increment = 1.0 / scale
            counts[y] = old + increment
            node.total += increment
        return ratio

    def _is_foreign_only(
        self,
        idx: int,
        scope: str,
        now: float,
        half: float | None,
    ) -> bool:
        del now, half  # membership is exact and invariant to query half_life_days
        if not scope:
            return False
        if idx in self._scope_templates.get(scope, ()):
            return False
        if idx in self._unscoped_templates:
            return False
        if idx in self._scoped_only_templates:
            return True
        return any(idx in tmpl_set for proj_scope, tmpl_set in self._scope_templates.items() if proj_scope != scope)

    def _forecast(
        self,
        edges: tuple[int, ...],
        scope: str,
        now: float,
        half: float | None,
        boost: float,
        forbidden: tuple[str, ...],
        *,
        allow_cross_project_prompts: bool = False,
    ) -> Forecast:
        global_path = self._path(edges, "")
        p = self._vector(global_path, now, None, half, boost)
        active_path = global_path
        if scope:
            active_path = self._path(edges, scope)
            p = self._vector(active_path, now, p, half, boost)
        ids = range(len(self._names))
        isolate_scopes = bool(scope and not allow_cross_project_prompts)
        if forbidden or self.redactor is not None or isolate_scopes:
            chosen: list[int] = []
            for i in sorted(ids, key=p.__getitem__, reverse=True):
                if isolate_scopes and self._is_foreign_only(i, scope, now, half):
                    continue
                if not _blocked(self._names[i], forbidden, self.redactor):
                    chosen.append(i)
                    if len(chosen) == 3:
                        break
            top = tuple(chosen)
        else:
            top = tuple(nlargest(3, ids, key=p.__getitem__))
        mass = min(1.0, math.fsum(p[i] for i in top))
        entropy = -math.fsum(x * math.log2(x) for x in p if x > 0.0)
        key, estimate = self.calibration.estimate(mass, entropy, self.size)
        d = min(self.depth, 1)
        known = len(active_path) > d and (
            active_path[d].total * self._scale(active_path[d], now, half) >= 1.0
        )
        eligible = bool(top) and known and mass >= self.tau_show and estimate >= self.tau_show
        return Forecast(tuple(p), top, mass, estimate, entropy, key, eligible)

    def predict(
        self,
        history: Sequence[int],
        *,
        scope_id: str = "",
        now_ts: float | None = None,
        secret_values: Iterable[str] = (),
    ) -> Forecast:
        if now_ts is None:
            now = self._time
        else:
            if type(now_ts) not in (float, int) or not isinstance(now_ts, (int, float)):
                raise ValueError("invalid number")
            now_val = float(now_ts)
            if not math.isfinite(now_val) or now_val > 1e18:
                raise ValueError("invalid number")
            now = max(self._time, max(0.0, now_val))
        return self._forecast(
            self._edges(history),
            _scope(scope_id),
            now,
            self.half_life_days,
            self.boost,
            tuple(secret_values),
        )

    def record(
        self,
        history: Sequence[int],
        prompt: str,
        *,
        scope_id: str = "",
        now_ts: float | None = None,
        secret_values: Iterable[str] = (),
        learn_gate: bool = True,
    ) -> bool:
        """Refuse invalid input or exhausted slots. Never recycles template IDs."""
        forbidden = tuple(secret_values)
        text = sanitize_ctw_prompt(prompt, secret_values=forbidden, redactor=self.redactor)
        if not text or self.turn_counter >= _MAX_TURNS:
            return False
        try:
            edges = self._edges(history)
            scope = _scope(scope_id)
            now = self._time if now_ts is None else max(self._time, _real(now_ts))
        except (ValueError, TypeError, OverflowError):
            return False
        forecast: Forecast | None = None
        if learn_gate or self.mode != "ctw":
            forecast = self._forecast(edges, scope, now, self.half_life_days, self.boost, forbidden)
        key = text.casefold()
        if key not in self._ids and not self._register(text):
            return False
        y = self._ids[key]
        if scope:
            if y not in self._unscoped_templates:
                self._scoped_only_templates.add(y)
            bucket = self._scope_templates.get(scope)
            if bucket is None:
                bucket = set()
                self._scope_templates[scope] = bucket
            bucket.add(y)
            self._scope_templates.move_to_end(scope)
            while len(self._scope_templates) > self.max_nodes:
                self._scope_templates.popitem(last=False)
        else:
            self._unscoped_templates.add(y)
            self._scoped_only_templates.discard(y)
        paths = [self._path(edges, "")]
        if scope:
            paths.append(self._path(edges, scope))
        self._reserve(paths, y)
        probability = 1.0 / self.size
        for order, path in enumerate(paths):
            self._extend(path, edges, scope if order else "", now=now)
            probability = self._update(path, y, now, probability)
        if forecast is not None:
            if learn_gate:
                self.calibration.learn(forecast.bin_id, y in forecast.top)
            if self.mode != "ctw":
                probability = forecast.probabilities[y]
        self.log_probability += math.log(probability)
        self._time = now
        self.turn_counter += 1
        return True

    def _context(self, ctx: CTWContext, scope_id: str | None) -> tuple[tuple[int, ...], str]:
        scope = _scope(ctx.resolved_scope_id() if scope_id is None else scope_id)
        prefix = self._history if self._active_scope == scope else ()
        return prefix + (state_id(ctx),), scope

    def has_effective_state_match(
        self,
        ctx: CTWContext,
        *,
        now_ts: float | None = None,
        half_life_days: float | None = None,
        scope_id: str | None = None,
    ) -> bool:
        """Return ``True`` when the latest state has >= 1 effective observation."""
        if not self.turn_counter:
            return False
        try:
            history, scope = self._context(ctx, scope_id)
            now = self._time if now_ts is None else max(self._time, _real(now_ts))
            half = self.half_life_days if half_life_days is None else _real(half_life_days, 1e9)
            _check(half is None or half >= 1e-9)
            edges = self._edges(history)
        except (TypeError, ValueError, OverflowError):
            return False
        d = min(self.depth, 1)
        g_path = self._path(edges, "")
        if len(g_path) > d and g_path[d].total * self._scale(g_path[d], now, half) >= 1.0:
            return True
        if scope:
            p_path = self._path(edges, scope)
            if len(p_path) > d and p_path[d].total * self._scale(p_path[d], now, half) >= 1.0:
                return True
        return False

    def observe(
        self,
        prev_ctx: CTWContext,
        next_prompt: str,
        *,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        scope_id: str | None = None,
    ) -> bool:
        try:
            history, scope = self._context(prev_ctx, scope_id)
        except (ValueError, UnicodeError, TypeError):
            return False
        ok = self.record(
            history,
            next_prompt,
            scope_id=scope,
            now_ts=now_ts,
            secret_values=secret_values,
        )
        if ok:
            self._history = history[-(self.depth - 1) :] if self.depth > 1 else ()
            self._active_scope = scope
        return ok

    def forecast_for_context(
        self,
        ctx: CTWContext,
        *,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        half_life_days: float | None = None,
        scope_id: str | None = None,
        project_boost: float | None = None,
    ) -> Forecast | None:
        if not self.turn_counter:
            return None
        try:
            history, scope = self._context(ctx, scope_id)
            now = self._time if now_ts is None else max(self._time, _real(now_ts))
            half = self.half_life_days if half_life_days is None else _real(half_life_days, 1e9)
            boost = self.boost if project_boost is None else _real(project_boost, 100.0)
            _check((half is None or half >= 1e-9) and boost >= 1.0)
            return self._forecast(
                self._edges(history),
                scope,
                now,
                half,
                boost,
                tuple(secret_values),
            )
        except (TypeError, ValueError, OverflowError):
            return None

    def score_candidates(
        self,
        ctx: CTWContext,
        *,
        limit: int = 5,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        half_life_days: float | None = None,
        scope_id: str | None = None,
        project_boost: float | None = None,
        footer: bool = False,
        allow_cross_project_prompts: bool = False,
    ) -> tuple[CTWPromptCandidate, ...]:
        """Score top-k CTW candidates; ``footer=True`` enforces ``footer_eligible``."""
        if not self.turn_counter:
            return ()
        forbidden = tuple(secret_values)
        try:
            history, scope = self._context(ctx, scope_id)
            now = self._time if now_ts is None else max(self._time, _real(now_ts))
            half = self.half_life_days if half_life_days is None else _real(half_life_days, 1e9)
            boost = self.boost if project_boost is None else _real(project_boost, 100.0)
            _check((half is None or half >= 1e-9) and boost >= 1.0)
            _check(type(limit) is int and limit > 0)
            forecast = self._forecast(
                self._edges(history),
                scope,
                now,
                half,
                boost,
                forbidden,
                allow_cross_project_prompts=allow_cross_project_prompts,
            )
        except (TypeError, ValueError, OverflowError):
            return ()
        if footer and (not forecast.footer_eligible or limit < len(forecast.top)):
            return ()
        order: Sequence[int] = forecast.top[:limit]
        isolate_scopes = bool(scope and not allow_cross_project_prompts)
        if limit > 3 and not footer:
            order = nlargest(
                min(5, limit),
                (
                    i
                    for i, name in enumerate(self._names)
                    if not (isolate_scopes and self._is_foreign_only(i, scope, now, half))
                    and not _blocked(name, forbidden, self.redactor)
                ),
                key=forecast.probabilities.__getitem__,
            )
        reason = (
            f"learned workflow [ctw] (r={forecast.raw_top3_mass:.2f}, "
            f"cal={forecast.calibrated_top3_mass:.2f})"
        )
        result: list[CTWPromptCandidate] = []
        for i in order:
            prompt = self._names[i]
            slots = _find_slots(prompt)
            result.append(
                CTWPromptCandidate(
                    prompt=prompt,
                    confidence=forecast.probabilities[i],
                    intent=_INTENTS[_intent_index(prompt)],
                    slots=tuple(s[2] for s in slots),
                    first_slot_span=slots[0][:2] if slots else None,
                    source="learned",
                    reason=reason,
                )
            )
        return tuple(result)

    def composer_suggestions(
        self,
        ctx: CTWContext,
        *,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        allow_cross_project_prompts: bool = False,
    ) -> tuple[str, ...]:
        """Return calibrated footer picks directly (bypasses heuristic merging)."""
        return tuple(
            item.prompt
            for item in self.score_candidates(
                ctx,
                limit=3,
                secret_values=secret_values,
                now_ts=now_ts,
                footer=True,
                allow_cross_project_prompts=allow_cross_project_prompts,
            )
        )

    def _pack(self) -> bytes:
        body = bytearray()
        ranks = {node: i for i, node in enumerate(self._leaves, 1)}
        queue = [self._root, *self._projects.values()]
        indices: dict[_Node, int] = {}
        for i, node in enumerate(queue):
            indices[node] = i
            parent = indices[node.parent] if node.parent else (_PROJECT if node.scope else _ROOT)
            body.extend(
                _NODE.pack(
                    parent,
                    node.edge,
                    node.timestamp,
                    node.log_e,
                    node.log_split,
                    node.scale,
                    node.total,
                    len(node.counts),
                    ranks.get(node, 0),
                )
            )
            if parent == _PROJECT:
                body.extend(bytes.fromhex(node.scope))
            for y, n in node.counts.items():
                body.extend(_CELL.pack(y, n))
            queue.extend(node.children.values())
        _check(len(body) == self._cost <= _BODY_LIMIT and len(queue) == self.node_count <= self.max_nodes)
        return bytes(body)

    def to_dict(self) -> dict[str, object]:
        for name in self._names:
            _check(bool(sanitize_ctw_prompt(name, redactor=self.redactor)))
        body = base64.b64encode(self._pack()).decode("ascii")
        obj: dict[str, object] = {
            "schema": CTW_SCHEMA,
            "size": self.size,
            "depth": self.depth,
            "mode": self.mode,
            "sparse": self.sparse,
            "concentration": self.beta,
            "discount": self.discount,
            "half": self.half_life_days,
            "boost": self.boost,
            "tau": self.tau_show,
            "names": list(self._names),
            "body": body,
            "time": self._time,
            "turns": self.turn_counter,
            "evictions": self.evictions,
            "logp": self.log_probability,
            "history": list(self._history),
            "scope": self._active_scope,
            "trials": self.calibration.trials.copy(),
            "hits": self.calibration.hits.copy(),
            "unscoped": sorted(idx for idx in self._unscoped_templates if 0 <= idx < len(self._names)),
            "scoped_only": sorted(
                idx
                for idx in self._scoped_only_templates
                if 0 <= idx < len(self._names) and idx not in self._unscoped_templates
            ),
        }
        obj["check"] = hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()
        return obj

    def dumps(self) -> str:
        data = _canonical_json(self.to_dict())
        _check(len(data.encode("utf-8")) < MAX_BYTES)
        return data

    def _unpack(
        self,
        body: bytes,
        *,
        unscoped: Iterable[int] | None = None,
        scoped_only: Iterable[int] | None = None,
    ) -> None:
        _check(_NODE.size <= len(body) <= _BODY_LIMIT)
        offset = 0
        nodes: list[_Node] = []
        leaves: dict[int, _Node] = {}
        while offset < len(body):
            _check(len(nodes) < self.max_nodes)
            parent, edge, ts, le, ls, scale, total, nnz, rank = _NODE.unpack_from(body, offset)
            offset += _NODE.size
            if parent == _ROOT:
                _check(not nodes and edge == 0 and rank == 0)
                node = self._root
            elif parent == _PROJECT:
                scope = _scope(body[offset : offset + 8].hex())
                offset += 8
                _check(bool(nodes and scope) and edge == 0 and scope not in self._projects)
                node = _Node(None, 0, scope, 0)
                self._projects[scope] = node
            else:
                _check(parent < len(nodes))
                up = nodes[parent]
                _check(up.depth < self.depth and edge not in up.children)
                _check(up.edge != _PAD or edge == _PAD)
                node = _Node(up, edge, up.scope, up.depth + 1)
                up.children[edge] = node
            _check(0.0 <= ts <= self._time and _REBASE_SCALE_FLOOR <= scale <= 1.0)
            _check(-1e20 <= le <= 0.0 and -1e20 <= ls <= 0.0 and 0.0 <= total <= 1e117)
            _check(node.depth < self.depth or ls == 0.0)
            _check(self.mode == "ctw" or (le == 0.0 and ls == 0.0))
            _check(nnz <= len(self._names) and (nnz > 0 or (not nodes and not self.turn_counter)))
            node.timestamp = ts
            node.log_e = le
            node.log_split = ls
            node.scale = scale
            node.total = total
            for _ in range(nnz):
                idx, count = _CELL.unpack_from(body, offset)
                offset += _CELL.size
                _check(idx < len(self._names) and idx not in node.counts and 0.0 < count <= 1e117)
                _check(self.mode != "py" or (scale == 1.0 and count.is_integer()))
                node.counts[idx] = count
            _check(math.isclose(math.fsum(node.counts.values()), total, rel_tol=1e-10))
            _check(scale * total <= self.turn_counter * (1.0 + 1e-10))
            if rank:
                _check(rank not in leaves)
                leaves[rank] = node
            nodes.append(node)
        _check(bool(nodes) and bool(self._root.counts) == bool(self.turn_counter))
        _check(set(leaves.values()) == {n for n in nodes[1:] if not n.children})
        for n in nodes:
            live = math.fsum(c.log_w(self.depth) for c in n.children.values())
            _check(n.log_split <= live + 1e-8 * (1.0 + abs(live)))
        self._leaves = OrderedDict((leaves[i + 1], None) for i in range(len(leaves)))
        self._scope_templates = OrderedDict(
            (proj_scope, set(proj_node.counts.keys()))
            for proj_scope, proj_node in self._projects.items()
        )
        while len(self._scope_templates) > self.max_nodes:
            self._scope_templates.popitem(last=False)
        if unscoped is not None and scoped_only is not None:
            self._unscoped_templates = set(unscoped)
            self._scoped_only_templates = set(scoped_only) - self._unscoped_templates
            for proj_node in self._projects.values():
                for idx in proj_node.counts:
                    if idx not in self._unscoped_templates:
                        self._scoped_only_templates.add(idx)
        else:
            # Legacy v1 payloads lack explicit scoping provenance: fail closed
            # so templates from evicted foreign scopes never leak cross-scope.
            self._unscoped_templates = set()
            self._scoped_only_templates = set(self._root.counts.keys())
            for proj_node in self._projects.values():
                self._scoped_only_templates.update(proj_node.counts.keys())
        self._cost = len(body)
        self.node_count = len(nodes)

    @classmethod
    def from_dict(
        cls,
        raw: object,
        *,
        secret_values: Iterable[str] = (),
        redactor: Redactor | None = None,
        max_nodes: int = MAX_NODES,
    ) -> Self:
        """Fail closed as a whole. Never recovers a partial vocabulary or tree."""
        try:
            if not isinstance(raw, dict):
                raise TypeError("invalid workflow state")
            obj = cast(dict[str, object], raw).copy()
            _check(len(obj) in (21, 23))
            has_provenance = len(obj) == 23
            checksum = obj.pop("check")
            payload = _canonical_json(obj).encode("utf-8")
            _check(len(payload) < MAX_BYTES and hashlib.sha256(payload).hexdigest() == checksum)
            names = obj["names"]
            mode = obj["mode"]
            sparse = obj["sparse"]
            body = obj["body"]
            if (
                obj["schema"] != CTW_SCHEMA
                or not isinstance(names, list)
                or not isinstance(mode, str)
                or type(sparse) is not bool
                or not isinstance(body, str)
            ):
                raise ValueError
            half = obj["half"]
            model = cls(
                cast(list[str], names),
                alphabet_size=_nat(obj["size"]),
                depth=_nat(obj["depth"]),
                mode=mode,
                sparse=sparse,
                concentration=_real(obj["concentration"]),
                discount=_real(obj["discount"]),
                half_life_days=None if half is None else _real(half),
                project_boost=_real(obj["boost"]),
                tau_show=_real(obj["tau"]),
                max_nodes=max_nodes,
                redactor=redactor,
                secret_values=secret_values,
            )
            model.turn_counter = _nat(obj["turns"])
            model._time = _real(obj["time"])
            model.evictions = _nat(obj["evictions"], 12 * model.turn_counter)
            logp = obj["logp"]
            if type(logp) is not float or not -1e20 <= logp <= 0.0:
                raise ValueError
            model.log_probability = logp
            hist = obj["history"]
            scope = obj["scope"]
            if not isinstance(hist, list) or not isinstance(scope, str):
                raise TypeError("invalid workflow state")
            _check(len(hist) <= max(0, model.depth - 1))
            model._history = tuple(_nat(x, 254) for x in cast(list[object], hist))
            model._active_scope = _scope(scope)
            trials = obj["trials"]
            hits = obj["hits"]
            if not isinstance(trials, list) or not isinstance(hits, list):
                raise TypeError("invalid workflow state")
            trial_values = cast(list[object], trials)
            hit_values = cast(list[object], hits)
            _check(len(trial_values) == len(hit_values) == 20)
            model.calibration.trials = [_nat(t) for t in trial_values]
            _check(sum(model.calibration.trials) <= model.turn_counter)
            model.calibration.hits = [
                _nat(h, t) for h, t in zip(hit_values, model.calibration.trials, strict=True)
            ]
            unscoped_arg: list[int] | None = None
            scoped_only_arg: list[int] | None = None
            if has_provenance:
                raw_unscoped = obj["unscoped"]
                raw_scoped_only = obj["scoped_only"]
                if not isinstance(raw_unscoped, list) or not isinstance(raw_scoped_only, list):
                    raise TypeError("invalid workflow state")
                max_tid = len(model._names) - 1
                unscoped_arg = (
                    [_nat(x, max_tid) for x in cast(list[object], raw_unscoped)]
                    if raw_unscoped
                    else []
                )
                scoped_only_arg = (
                    [_nat(x, max_tid) for x in cast(list[object], raw_scoped_only)]
                    if raw_scoped_only
                    else []
                )
                _check(len(unscoped_arg) == len(set(unscoped_arg)))
                _check(len(scoped_only_arg) == len(set(scoped_only_arg)))
                _check(set(unscoped_arg).isdisjoint(scoped_only_arg))
            model._unpack(
                base64.b64decode(body, validate=True),
                unscoped=unscoped_arg,
                scoped_only=scoped_only_arg,
            )
            return model
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError, struct.error):
            return cls(max_nodes=max_nodes, redactor=redactor)

    @classmethod
    def loads(
        cls,
        raw: object,
        *,
        secret_values: Iterable[str] = (),
        redactor: Redactor | None = None,
        max_nodes: int = MAX_NODES,
    ) -> Self:
        try:
            if not isinstance(raw, (str, bytes)) or len(raw) >= MAX_BYTES:
                raise ValueError
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            _check(len(text.encode("utf-8")) < MAX_BYTES)
            obj: object = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_reject_nonfinite)
            return cls.from_dict(
                obj,
                secret_values=secret_values,
                redactor=redactor,
                max_nodes=max_nodes,
            )
        except (ValueError, TypeError, OverflowError, RecursionError):
            return cls(max_nodes=max_nodes, redactor=redactor)


__all__ = [
    "CTW_SCHEMA",
    "DEFAULT_HALF_LIFE_DAYS",
    "DEFAULT_PROJECT_BOOST",
    "DEFAULT_TAU_SHOW",
    "MAX_BYTES",
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_TEMPLATES",
    "CTWContext",
    "CTWPromptCandidate",
    "Forecast",
    "HitCalibrator",
    "WorkflowPredictor",
    "sanitize_ctw_prompt",
    "state_id",
]
