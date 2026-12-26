"""P5.2 passive joint workspace ranker. One model per principal and project.

Packaged from Wave-18 ``lane05`` (``p5_2_workspace_predictor.py``) onto the
existing pure-domain :class:`~sonder_runtime.domain.factored_ctw_planner.P4ConformalCtwPlanner`.
Inputs are display labels only. This module performs zero I/O, zero
``os.environ`` access, zero ambient clock reads, and never runs Git.

CRITICAL POLICY BOUNDARY:
- **P4** (``P4ConformalCtwPlanner``) remains the SOLE proactive prefetch /
  suggestion gate.
- **P5.2** is strictly passive: ``Decision.prefetch`` and
  ``Decision.suggestion`` are always ``None``, and
  ``allow_proactive_suggestion`` must remain ``False``.
- ``Decision.notice`` is display-only repeat text for explicit human
  escalation and never authorizes execution or tool calls.
"""
from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from typing import NamedTuple, Self, TypeAlias

from sonder_runtime.domain.factored_ctw_planner import (
    _P4_HEADER,
    ACTIONS,
    Context,
    Frozen,
    P4ConformalCtwPlanner,
    Signal,
    Vector,
    p4_cell,
)

TARGET_RANKER_BACKEND = "p5_2_workspace"
CAPACITY = 64
P5_MAX_NODES = 160
P5_MAX_TARGET_CHARS = 128
MAX_SNAPSHOT_BYTES = 48 * 1024
_FRAME = struct.Struct("<4sHBB4d")
_NO_PREDECESSOR = 128  # S3 only: last S2 label failed current admission
_RECORD = struct.Struct("<BId")
_P4_BOUND = _P4_HEADER.size + 1280 * 9 + 80 * 80 + P5_MAX_NODES * 78 + 32
_COMMON = _FRAME.size + _P4_BOUND + 32
S2_BOUND = _COMMON + CAPACITY * 50 + 5 * (1 + CAPACITY) + _RECORD.size * 5 * (6 + CAPACITY * 3)
SNAPSHOT_BOUND = _COMMON + CAPACITY * (2 + P5_MAX_TARGET_CHARS)
_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/")
_DEVICES = frozenset(
    (
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(10)),
        *(f"lpt{i}" for i in range(10)),
    )
)
_SECRET = (
    "github_pat_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "glpat-",
    "gocspx-",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "sk_live_",
    "rk_live_",
    "sk_test_",
    "rk_test_",
    "sk-proj-",
    "hf_",
    "npm_",
    "pypi-",
    "ya29.",
    "akia",
    "asia",
)
_TEST_DIRS = ("tests", "test", "__tests__", "e2e")
_CPP = (".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh")
_TS = (".ts", ".tsx", ".js", ".jsx")
_DOC = (".md", ".rst", ".txt")
_CODE = (".py", *_TS, *_CPP)
_STATUS = frozenset(
    (
        " M",
        " T",
        " D",
        "M ",
        "T ",
        "A ",
        "D ",
        "MM",
        "MT",
        "MD",
        "TM",
        "TT",
        "TD",
        "AM",
        "AT",
        "AD",
        "??",
    )
)
MAX_GIT_STATUS_BYTES = 65536
MAX_DIRTY_ENTRIES = 256


def _check(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid workspace or predictor input")


def is_safe_slot_target(value: object) -> bool:
    """Whole-field grammar. No decoding, stripping, normalization or extraction."""
    if type(value) is not str or not 1 <= len(value) <= P5_MAX_TARGET_CHARS:
        return False
    if not _SAFE.issuperset(value) or ".." in value:
        return False
    for segment in value.lower().split("/"):
        if (
            not segment
            or segment.startswith((".", "-"))
            or segment.endswith(".")
            or segment.partition(".")[0] in _DEVICES
        ):
            return False
        if segment in ("id_rsa", "id_ed25519", "credentials", "credentials.json"):
            return False
        if segment.endswith((".pem", ".key", ".p12", ".pfx")):
            return False
        if len(segment) >= 16 and (
            segment.startswith(("sk-", *_SECRET))
            or any(tag in segment for tag in _SECRET[:16])
        ):
            return False
    return True


def _legacy_label(value: str) -> bool:
    # S2 used this larger grammar. Its alphabet excludes all assignment
    # separators, schemes, whitespace, quotes, controls and non-ASCII.
    return (
        1 <= len(value) <= 48
        and _SAFE.issuperset(value)
        and not value.startswith(("/", ".", "-"))
        and ".." not in value
        and all(part and part != "." for part in value.split("/"))
    )


def _parts(path: str) -> tuple[int, str, str]:
    """Return role, case-preserving stem and language for a validated label."""
    parent, _, name = path.rpartition("/")
    base, dot, ext = name.rpartition(".")
    if not dot:
        base = name
    suffix = dot + ext.lower()
    lang = "ts" if suffix in _TS else "cpp" if suffix in _CPP else "py"
    if suffix in _DOC:
        return 3, base, "doc"
    if not dot and name.startswith("check_"):
        return 2, name[6:], "py"
    if not dot and (name.startswith("test_") or name.endswith("_test")):
        lang = "cpp"
    if base.startswith("test_"):
        return 1, base[5:], lang
    if base.endswith("_test"):
        return 1, base[:-5], lang
    if base.endswith(".test"):
        return 1, base[:-5], lang
    if base.endswith(".spec"):
        return 2, base[:-5], lang
    if suffix in (".h", ".hpp", ".hh"):
        return 2, base, lang
    if any(part in _TEST_DIRS for part in parent.split("/")):
        return 1, base, lang
    return 0, base, lang


def infer_target_role_and_stem(target: str) -> tuple[int, str]:
    """0 source, 1 unit test, 2 companion (spec/header/check), 3 documentation."""
    _check(is_safe_slot_target(target))
    kind, stem, _ = _parts(target)
    return kind, stem


class Siblings(NamedTuple):
    source: str
    test: str
    companion: str
    doc: str


def _project(target: str, role: int, stem: str, language: str) -> Siblings:
    """Project a conventional layout, retaining the exact input in its own role."""
    if not stem or not (
        target.lower().endswith((*_CODE, *_DOC))
        or target.startswith(("check_", "test_"))
        or target.endswith("_test")
    ):
        return Siblings(target, target, target, target)
    dirs = target.split("/")[:-1]
    boundary = next((i for i, d in enumerate(dirs) if d in ("src", "docs", *_TEST_DIRS)), -1)
    prefix = "/".join(dirs[:boundary]) + "/" if boundary > 0 else ""
    rel = "/".join((*dirs[boundary + 1 :], stem)) if boundary >= 0 else stem
    source = prefix + "src/" + rel
    test = prefix + "tests/" + rel
    aux = prefix + "check_" + stem
    if language == "ts":
        source += ".ts"
        test += ".test.ts"
        aux = prefix + "e2e/" + rel + ".spec.ts"
    else:
        ext = ".cpp" if language == "cpp" else ".py"
        source += ext
        test = test[: -len(stem)] + "test_" + stem + ext
        if language == "cpp":
            aux = source[:-4] + ".hpp"
    names = [source, test, aux, prefix + "docs/" + rel + ".md"]
    names[role] = target
    return Siblings(*(name if is_safe_slot_target(name) else target for name in names))


def infer_siblings(target: str) -> Siblings:
    """Convention-only projection. A proposed label conveys no evidence of existence."""
    _check(is_safe_slot_target(target))
    return _project(target, *_parts(target))


class WorkspaceIndex:
    """Optional transient lookup built from a trusted, already scoped path inventory.

    Only unique same-language stems supply cross-directory links. When there
    are multiple candidates an exact conventional path may disambiguate them.
    Unresolved roles fall back to the input file in inventory mode.
    """

    def __init__(self, paths: Iterable[str]) -> None:
        _check(not isinstance(paths, (str, bytes)))
        self._paths: set[str] = set()
        self._by_key: dict[tuple[str, str, int], str | None] = {}
        for path in paths:
            _check(is_safe_slot_target(path))
            if path in self._paths:
                continue
            self._paths.add(path)
            role, stem, lang = _parts(path)
            key = (lang, stem, role)
            self._by_key[key] = None if key in self._by_key else path

    def resolve(self, target: str) -> Siblings:
        _check(is_safe_slot_target(target))
        role, stem, lang = _parts(target)
        if lang == "doc":
            options = [code for code in ("py", "ts", "cpp") if (code, stem, 0) in self._by_key]
            if len(options) == 1:
                lang = options[0]
        default = _project(target, role, stem, lang)
        names: list[str] = []
        for i, candidate in enumerate(default):
            key = ("doc" if i == 3 else lang, stem, i)
            names.append(
                candidate
                if candidate in self._paths or i == role
                else self._by_key.get(key) or target
            )
        return Siblings(*names)


def _branch(header: str) -> str:
    _check(header.startswith("## "))
    ref = header[3:]
    if ref == "HEAD (no branch)":
        return ""
    for initial in ("No commits yet on ", "Initial commit on "):
        if ref.startswith(initial):
            ref = ref[len(initial) :]
            break
    local, tracking, upstream = ref.partition("...")
    _check(is_safe_slot_target(local))
    if tracking:
        remote, stats, detail = upstream.partition(" [")
        _check(is_safe_slot_target(remote))
        if stats:
            _check(detail.endswith("]"))
            parts = detail[:-1].split(", ")
            if parts != ["gone"]:
                _check(1 <= len(parts) <= 2)
                for item in parts:
                    direction, _, n = item.partition(" ")
                    _check(direction in ("ahead", "behind") and n.isdecimal() and len(n) <= 10)
                if len(parts) == 2:
                    _check(parts[0].startswith("ahead ") and parts[1].startswith("behind "))
    # Never turn a branch string into a file. It may only break ties among dirties.
    return local.rsplit("/", 1)[-1]


def _failure(value: str, runner: str | None) -> None:
    _check(is_safe_slot_target(value))
    role, stem, lang = _parts(value)
    _check(bool(stem))
    if lang == "py":
        _check(runner in (None, "pytest") and role == 1 and value.endswith(".py"))
    elif lang == "ts":
        _check(runner in (None, "vitest") and role in (1, 2))
    else:
        _check(lang == "cpp" and runner in (None, "ctest") and role == 1)


@dataclass(frozen=True, slots=True, repr=False)
class WorkspaceSignal:
    """One complete, bounded status batch. Never attach a raw log, command or prompt."""

    dirty: tuple[str, ...] = ()
    failure: str | None = None
    branch: str = ""
    runner: str | None = None

    def __post_init__(self) -> None:
        _check(type(self.dirty) is tuple and len(self.dirty) <= MAX_DIRTY_ENTRIES)
        _check(type(self.branch) is str and (not self.branch or is_safe_slot_target(self.branch)))
        _check(self.runner is None or type(self.runner) is str)
        if self.failure is not None:
            _failure(self.failure, self.runner)
        else:
            _check(self.runner is None)
        for path in self.dirty:
            _check(is_safe_slot_target(path))
        _check(len(set(self.dirty)) == len(self.dirty))

    @classmethod
    def from_git_porcelain_z(
        cls,
        raw_bytes: bytes,
        *,
        failure: str | None = None,
        runner: str | None = None,
    ) -> Self:
        """Strict subset of ``git status --porcelain=v1 -z -b --no-renames``.

        Deleted paths and untracked directory summaries carry no positive
        evidence. Malformed/unsupported fields invalidate the whole batch.
        """
        _check(
            type(raw_bytes) is bytes
            and 1 <= len(raw_bytes) <= MAX_GIT_STATUS_BYTES
            and raw_bytes.endswith(b"\0")
            and raw_bytes.isascii()
            and raw_bytes.count(b"\0") <= MAX_DIRTY_ENTRIES + 1
        )
        parts = raw_bytes[:-1].decode("ascii").split("\0")
        branch = _branch(parts[0])
        dirty: list[str] = []
        seen: set[str] = set()
        for record in parts[1:]:
            xy = record[:2]
            _check(xy in _STATUS and record[2:3] == " ")
            path = record[3:]
            directory = xy == "??" and path.endswith("/")
            if directory:
                path = path[:-1]
            _check(is_safe_slot_target(path) and path not in seen)
            seen.add(path)
            if not directory and "D" not in xy:
                dirty.append(path)
        return cls(tuple(dirty), failure, branch, runner)


EMPTY = WorkspaceSignal()

Rank: TypeAlias = tuple[float, int, str]
SlotRow: TypeAlias = tuple[tuple[float, str], ...]
_ROWS = (0, 1, 2, 3, 0, 4, 5, 0, 6, 3)
_MODULE_CAP = CAPACITY // 4


class Decision(NamedTuple):
    top: tuple[Rank, ...]
    probabilities: Vector
    notice: tuple[str, str] | None = None
    prefetch: None = None
    suggestion: None = None

    def tab_fill(self, rank: int = 0) -> tuple[str, str] | None:
        if type(rank) is not int or not 0 <= rank < len(self.top):
            return None
        _, action, name = self.top[rank]
        return ACTIONS[action], name


def _weights(n: int, strong: bool) -> Vector:
    first, second = (0.94, 0.035) if strong else (0.80, 0.09)
    out = [(1.0 - first - second) / n] * n
    out[0] += first
    out[min(1, n - 1)] += second
    return tuple(out)


_WEIGHTS = tuple(
    tuple(_weights(n, strong) for n in range(1, _MODULE_CAP + 1))
    for strong in (False, True)
)


def _row(mass: dict[str, float]) -> SlotRow:
    return tuple(sorted(((v, name) for name, v in mass.items()), reverse=True))


class _View:
    """Prepared conditional rows, never serialized. Merge all path collisions."""

    __slots__ = ("modules", "last", "strong", "rows")

    def __init__(
        self,
        modules: tuple[Siblings, ...],
        last: str,
        strong: bool,
        failed: str | None = None,
    ) -> None:
        self.modules = modules
        self.last = last
        self.strong = strong
        self.rows: tuple[SlotRow, ...] = ((),) * 7
        if not modules:
            return
        n = len(modules)
        weights = _WEIGHTS[strong][n - 1]
        inspect: dict[str, float] = {}
        implement: dict[str, float] = {}
        tests: dict[str, float] = {}
        companion: dict[str, float] = {}
        docs: dict[str, float] = {}
        repeat: dict[str, float] = {last: 0.96} if last else {}
        for (src, test, aux, doc), w in zip(modules, weights, strict=True):
            inspect[src] = inspect.get(src, 0.0) + 0.82 * w
            inspect[test] = inspect.get(test, 0.0) + 0.18 * w
            implement[src] = implement.get(src, 0.0) + 0.93 * w
            implement[test] = implement.get(test, 0.0) + 0.07 * w
            tests[test] = tests.get(test, 0.0) + (0.89 * w + 0.11 / n)
            companion[aux] = companion.get(aux, 0.0) + w
            docs[doc] = docs.get(doc, 0.0) + w
            repeat[test] = repeat.get(test, 0.0) + (0.04 * w if last else w)
        rerun = _row(repeat)
        # An explicit failed test can seed a rerun even when no prior
        # observation exists. It never becomes a human-repeat predecessor.
        test_again = ((1.0, failed),) if failed and not last else rerun
        self.rows = (
            _row(inspect),
            _row(implement),
            _row(tests),
            _row(companion),
            _row(docs),
            test_again,
            ((1.0, last),) if last else rerun,
        )


_BLANK = _View((), "", False)


def _rank(probabilities: Vector, view: _View) -> tuple[Rank, ...]:
    if not view.modules:
        return ()
    best: list[Rank] = []
    # A fourth action can still win. No later product can exceed pa.
    for a in sorted(range(len(probabilities)), key=probabilities.__getitem__, reverse=True):
        pa = probabilities[a]
        row = view.rows[_ROWS[a]]
        if len(best) == 3:
            if pa < best[2][0]:
                break
            if pa * row[0][0] < best[2][0]:
                continue
        for w, name in row[:3]:
            best.append((pa * w, a, name))
        best.sort(reverse=True)
        del best[3:]
    return tuple(best)


class P5TargetPredictor:
    """Scoped 64-observation vocabulary plus transient sibling projections."""

    def __init__(
        self,
        fit: Frozen | None = None,
        cutoffs: Vector = (1.0,) * 4,
        *,
        allow_proactive_suggestion: bool = False,
        index: WorkspaceIndex | None = None,
    ) -> None:
        _check(allow_proactive_suggestion is False)
        _check(len(cutoffs) == 4 and all(math.isfinite(q) and 0.0 <= q <= 1.0 for q in cutoffs))
        self.cutoffs = tuple(cutoffs)  # preserve S2 metadata, never authorize a hint
        self._p4 = P4ConformalCtwPlanner(fit, max_nodes=P5_MAX_NODES)
        _check(self._p4.k == len(ACTIONS))
        self._support = tuple(sum(row) for row in self._p4.frozen.rows)
        self._index = index
        self._ring: dict[str, int] = {}
        self._families: dict[str, Siblings] = {}
        self._last = ""
        self._run = 0
        self.migration_dropped_slots = 0  # diagnostic for this load only
        self._history = self._live = self._boot = _BLANK
        self._strong_history: _View | None = None

    @property
    def active(self) -> tuple[int, ...]:
        return tuple(self._ring.values())

    @property
    def active_targets(self) -> tuple[str, ...]:
        return tuple(self._ring)

    @property
    def turns(self) -> int:
        return self._p4.turns

    @property
    def action_planner(self) -> P4ConformalCtwPlanner:
        return self._p4

    def _resolve(self, target: str) -> Siblings:
        known = self._families.get(target)
        if known is not None:
            return known
        if self._index is not None:
            return self._index.resolve(target)
        return infer_siblings(target)

    def _reset(self) -> None:
        # The ordered ring alone determines history, including after restore.
        modules = tuple(dict.fromkeys(self._families[k] for k in reversed(self._ring)))[:_MODULE_CAP]
        if self._history.last != self._last or self._history.modules != modules:
            self._history = _View(modules, self._last, False)
            self._strong_history = None
        self._live, self._boot = self._history, _BLANK

    def refresh(self, workspace: WorkspaceSignal = EMPTY) -> None:
        """Replace transient input. Call with no arguments to invalidate it."""
        self._live, self._boot = self._history, _BLANK
        _check(type(workspace) is WorkspaceSignal)
        if not workspace.dirty and not workspace.failure:
            return
        fail = self._resolve(workspace.failure) if workspace.failure else None
        dirty = tuple(dict.fromkeys(self._resolve(name) for name in workspace.dirty))
        cue = next((m for m in dirty if _parts(m.source)[1] == workspace.branch), None)
        # No previously observed slot participates in a session-start view.
        order: dict[Siblings, None] = {}
        if cue is not None:
            order[cue] = None
        if fail is not None and (not dirty or fail in dirty):
            order[fail] = None
        order.update(dict.fromkeys(dirty))
        if fail is not None:
            order[fail] = None
        boot = tuple(order)[:_MODULE_CAP]
        strong = len(dirty) == 1 or cue is not None
        self._boot = _View(boot, "", strong, workspace.failure)
        if not self._last:
            self._live = self._boot
            return
        prev = self._families[self._last]
        focus = prev if len(dirty) > 1 and not cue and fail not in dirty and prev in dirty else boot[0]
        modules = tuple(dict.fromkeys((focus, prev, *boot, *self._history.modules)))[:_MODULE_CAP]
        if modules != self._history.modules:
            self._live = _View(modules, self._last, strong)
        elif strong:
            # Only a reweighting of the durable history. Never cache an
            # external name in this reusable view, even across equal strings.
            if self._strong_history is None:
                self._strong_history = _View(self._history.modules, self._last, True)
            self._live = self._strong_history

    def conditional(self, action: int, start: bool) -> SlotRow:
        _check(type(action) is int and 0 <= action < len(ACTIONS))
        return (self._boot if start else self._live).rows[_ROWS[action]]

    def predict(self, history: Context) -> Decision:
        probabilities = self._p4.predict(history).probabilities
        flags = history[-2].bits if len(history) > 1 and self._p4.frozen.memory else 0
        key = p4_cell(history[-1], flags)
        sig = history[-1]
        start = sig.last_state is None
        top = _rank(probabilities, self._boot if start else self._live)
        notice = None
        if (
            sig.incident == 3
            and not start
            and not self._p4.is_cold
            and self._last
            and top
            and top[0][1] == 8
            and probabilities.index(max(probabilities)) == 8
            and top[0][2] == self._last
            and top[0][0] >= 0.50
            and top[0][0] >= 2 * max((*probabilities[:8], probabilities[9]))
            and self._support[key] >= 16
        ):
            # P4 constrains this regime to ask_human. Bound every competitor
            # by its whole action mass so an overlay cannot grant the notice.
            notice = ("ask_human", self._last)
        return Decision(top, probabilities, notice)

    def rank_targets(
        self,
        history: Context,
        *,
        action: str | None = None,
        limit: int = 5,
    ) -> tuple[dict[str, object], ...]:
        cap = max(1, min(CAPACITY, int(limit)))
        if action is None:
            top = self.predict(history).top[:cap]
        else:
            _check(type(action) is str and action in ACTIONS)
            a = ACTIONS.index(action)
            row = self.conditional(a, history[-1].last_state is None)
            top = tuple((w, a, name) for w, name in row[:cap])
        return tuple(
            {"rank": i, "action": ACTIONS[a], "target": name, "probability": round(w, 6)}
            for i, (w, a, name) in enumerate(top, 1)
        )

    def observe(self, history: Context, action: str, target: str) -> None:
        _check(is_safe_slot_target(target) and type(action) is str and action in ACTIONS)
        family = self._resolve(target)
        self._p4.observe(history, action)
        slot = self._ring.pop(target, None)
        if slot is None:
            if len(self._ring) == CAPACITY:
                old = next(iter(self._ring))
                slot = self._ring.pop(old)
                del self._families[old]
            else:
                used = self._ring.values()
                slot = len(self._ring)
                if slot in used:  # sparse IDs after a filtered S2 import
                    slot = next(i for i in range(CAPACITY) if i not in used)
        self._ring[target] = slot
        self._families[target] = family
        self._run = (
            min(3, self._run + 1)
            if target == self._last and history[-1].last_state is not None
            else 1
        )
        self._last = target
        self._reset()

    def dumps(self) -> bytes:
        """S3 stores P4 and observed identifiers in LRU order, never derived paths."""
        p4 = self._p4.dumps_bytes()
        run = _NO_PREDECESSOR if self.turns and not self._last else self._run
        out = bytearray(_FRAME.pack(b"P5S3", len(p4), len(self._ring), run, *self.cutoffs))
        out.extend(p4)
        for name, slot in self._ring.items():
            out.extend((slot, len(name)))
            out.extend(name.encode("ascii"))
        _check(len(out) + 32 <= SNAPSHOT_BOUND <= MAX_SNAPSHOT_BYTES)
        return bytes(out) + hashlib.sha256(out).digest()

    @classmethod
    def loads(cls, raw: bytes, *, index: WorkspaceIndex | None = None) -> Self:
        """Migrate S2 after checking its complete graph. Preserve the P4 state and LRU."""
        _check(type(raw) is bytes and _FRAME.size + 32 <= len(raw) <= max(S2_BOUND, SNAPSHOT_BOUND))
        _check(hashlib.sha256(raw[:-32]).digest() == raw[-32:])
        magic, size, n, run, *cuts = _FRAME.unpack_from(raw)
        _check(magic in (b"P5S2", b"P5S3") and n <= CAPACITY)
        legacy = magic == b"P5S2"
        pos, end = _FRAME.size, len(raw) - 32
        _check(pos + size <= end and size <= _P4_BOUND)
        action = P4ConformalCtwPlanner.loads_bytes(raw[pos : pos + size], max_nodes=P5_MAX_NODES)
        model = cls(action.frozen, tuple(cuts), index=index)
        model._p4 = action
        pos += size
        missing = not legacy and run == _NO_PREDECESSOR
        _check(
            n <= model.turns
            and (
                (n == model.turns == run == 0)
                or (missing and n < model.turns)
                or (n > 0 and 1 <= run <= min(3, action._session_n))
            )
        )
        ids: set[int] = set()
        names: set[str] = set()
        for _ in range(n):
            _check(pos + 2 <= end)
            slot, length = raw[pos], raw[pos + 1]
            pos += 2
            _check(
                slot < CAPACITY
                and slot not in ids
                and 1 <= length <= (48 if legacy else P5_MAX_TARGET_CHARS)
            )
            _check(pos + length <= end and raw[pos : pos + length].isascii())
            name = raw[pos : pos + length].decode("ascii")
            _check(name not in names)
            names.add(name)
            pos += length
            ids.add(slot)
            if legacy:
                _check(_legacy_label(name))
            if not is_safe_slot_target(name):
                _check(legacy)
                model.migration_dropped_slots += 1
                model._last = ""
                continue
            model._ring[name] = slot
            model._families[name] = model._resolve(name)
            model._last = name
        if legacy:
            for _ in range(5):
                for source in range(-1, n):
                    _check(pos < end)
                    count = raw[pos]
                    pos += 1
                    _check(count <= (6 if source < 0 else 3))
                    seen: set[int] = set()
                    stamp = 0
                    for _ in range(count):
                        _check(pos + _RECORD.size <= end)
                        dest, tick, value = _RECORD.unpack_from(raw, pos)
                        pos += _RECORD.size
                        _check(dest in ids and dest not in seen and stamp < tick <= model.turns)
                        _check(1.0 <= value <= (9.0 if source < 0 else 71.0))
                        seen.add(dest)
                        stamp = tick
        _check(pos == end)
        if missing:
            model._last = ""
        model._run = run if model._last else 0
        model._reset()
        _check(legacy or model.dumps() == raw)
        return model


P52 = P5TargetPredictor

__all__ = [
    "CAPACITY",
    "EMPTY",
    "MAX_DIRTY_ENTRIES",
    "MAX_GIT_STATUS_BYTES",
    "MAX_SNAPSHOT_BYTES",
    "P52",
    "P5_MAX_NODES",
    "P5_MAX_TARGET_CHARS",
    "S2_BOUND",
    "SNAPSHOT_BOUND",
    "TARGET_RANKER_BACKEND",
    "Decision",
    "P5TargetPredictor",
    "Rank",
    "Siblings",
    "Signal",
    "SlotRow",
    "WorkspaceIndex",
    "WorkspaceSignal",
    "infer_siblings",
    "infer_target_role_and_stem",
    "is_safe_slot_target",
]
