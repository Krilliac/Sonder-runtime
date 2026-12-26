"""Pure Bayesian CI flake-vs-regression triage and bounded ``SubgoalDag``.

Zero I/O, zero ``os.environ``, zero regexes, zero network/shell calls.
Ported from Wave-13 Lane 08 (``reprompt_bayes_ci_and_dag.py``).
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, NamedTuple, Protocol, TypeVar, cast, overload

GAMMA = 0.97
MAX_HISTORY = 512
MAX_STATE = 64_000
DEFAULT_PRIOR = (19.0, 1.0)
HEX = frozenset("0123456789abcdef")
WAIT = "wait_matrix_settle"
RETRY = "advise_targeted_rerun"
FIX = "wake_for_code_fix"
HUMAN = "escalate_human"

_CANCEL = ("cancelled", "canceled", "stale")
_IGNORE = ("neutral", "skipped")
_BAD = ("failure", "timed_out", "startup_failure")
_INFRA = ("runner_timeout", "timeout", "network", "runner_lost", "service_unavailable")

# Columns are regression, flake, cancellation/supersession.
LOSS: dict[str, tuple[float, float, float]] = {
    WAIT: (220.0, 6.0, 0.0),
    RETRY: (180.0, 0.15, 5.0),
    FIX: (0.0, 4.0, 7.0),
    HUMAN: (3.0, 3.8, 1.0),
}

_DAG_MAX_NODES = 64
_DAG_MAX_WATCHES = 256
_DAG_MAX_BYTES = 64_000
_DAG_ALPHABET = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_DAG_KINDS = frozenset({"ci", "task", "timer", "file"})


def _check_key(name: str) -> str:
    if not isinstance(name, str) or not 1 <= len(name) <= 512:
        raise ValueError("invalid check name")
    return hashlib.sha256(name.encode()).hexdigest()[:32]


def _shape(x: object) -> float:
    if (
        isinstance(x, bool)
        or not isinstance(x, (int, float))
        or not 0 < x <= 1e9
        or not math.isfinite(x)
    ):
        raise ValueError("invalid beta parameter")
    return float(x)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


class History:
    """One bounded reliability history per repository (<= 512 checks, < 64 KB)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._checks: dict[str, tuple[float, float]] = {}
        self._bins: list[list[int]] = [[0, 0] for _ in range(18)]

    def prior(self, name: str) -> tuple[float, float]:
        key = _check_key(name)
        with self._lock:
            return self._checks.get(key, DEFAULT_PRIOR)

    def seed(self, name: str, alpha: float, beta: float) -> None:
        key = _check_key(name)
        pair = (_shape(alpha), _shape(beta))
        with self._lock:
            self._checks.pop(key, None)
            if len(self._checks) == MAX_HISTORY:
                del self._checks[next(iter(self._checks))]
            self._checks[key] = pair

    def observe(self, name: str, passed: bool) -> None:
        """Discount evidence per trial towards the fixed Beta(1, 1) base."""
        if type(passed) is not bool:
            raise TypeError("nonboolean outcome")
        with self._lock:
            a, b = self.prior(name)
            self.seed(
                name,
                1.0 + GAMMA * (a - 1.0) + int(passed),
                1.0 + GAMMA * (b - 1.0) + int(not passed),
            )

    def calibrate(self, index: int, raw: float) -> float:
        with self._lock:
            hits, n = self._bins[index]
        return (hits + 12.0 * raw) / (n + 12.0)

    def resolve(self, decision: Triage, regression: bool) -> None:
        """Update calibration once per resolved incident after prediction."""
        i = decision.bin_index
        if type(regression) is not bool or not 0 <= i < len(self._bins):
            raise ValueError("expected a diagnosed failure")
        with self._lock:
            hits, n = self._bins[i]
            if n >= 1_000_000:
                hits, n = hits // 2, n // 2
            self._bins[i] = [hits + int(regression), n + 1]

    def dump(self) -> str:
        with self._lock:
            raw = json.dumps(
                [1, self._checks, self._bins],
                separators=(",", ":"),
                allow_nan=False,
            )
        if len(raw) > MAX_STATE:
            raise ValueError("history overflow")
        return raw

    @classmethod
    def load(cls, raw: str) -> History:
        if not isinstance(raw, str) or len(raw) > MAX_STATE or not raw.isascii():
            raise ValueError("invalid history size")
        try:
            data = json.loads(raw, object_pairs_hook=_unique)
        except RecursionError as exc:
            raise ValueError("excessive nesting") from exc
        if (
            not isinstance(data, list)
            or len(data) != 3
            or type(data[0]) is not int
            or data[0] != 1
            or not isinstance(data[1], dict)
            or len(data[1]) > MAX_HISTORY
            or not isinstance(data[2], list)
            or len(data[2]) != 18
        ):
            raise ValueError("invalid history")
        obj = cls()
        for key, pair in data[1].items():
            if (
                not isinstance(key, str)
                or len(key) != 32
                or not HEX.issuperset(key)
                or not isinstance(pair, list)
                or len(pair) != 2
            ):
                raise ValueError("invalid prior")
            obj._checks[key] = (_shape(pair[0]), _shape(pair[1]))
        bins: list[list[int]] = []
        for cell in data[2]:
            if (
                not isinstance(cell, list)
                or len(cell) != 2
                or type(cell[0]) is not int
                or type(cell[1]) is not int
                or not 0 <= cell[0] <= cell[1] <= 1_000_000
            ):
                raise ValueError("invalid calibration")
            bins.append([cell[0], cell[1]])
        obj._bins = bins
        return obj


class Posterior(NamedTuple):
    deterministic_regression: float
    infra_flake: float
    canceled_superseded: float


@dataclass(frozen=True, slots=True)
class Matrix:
    status: str
    total: int = 0
    failures: tuple[str, ...] = ()
    targets: tuple[int, ...] = ()
    infra: bool = False
    overlap: bool = False
    repeated: bool = False
    discarded: int = 0
    cancelled: int = 0
    attempt: int = 1
    head: str = ""
    run_id: int = 0
    revision: int = 1


@dataclass(frozen=True, slots=True)
class Triage:
    matrix: Matrix
    action: str | None
    posterior: Posterior | None = None
    bin_index: int = -1
    raw_regression: float | None = None

    def advice(self) -> str:
        """Never interpolate untrusted names, logs, paths or job summaries."""
        prefix = f"CI {len(self.matrix.failures)}/{self.matrix.total} failed. "
        if self.action == RETRY:
            ids = ", ".join(str(x) for x in self.matrix.targets[:4])
            target = "job IDs " + ids if ids else "the failed checks"
            if len(self.matrix.failures) > 4:
                target = "the failed checks"
            return prefix + "Rerun " + target + " once. Recheck this head before continuing."
        if self.action == FIX:
            return prefix + "Inspect failing checks against this diff, fix the cause and verify."
        if self.action == HUMAN:
            return "CI needs human review. Keep downstream work blocked."
        return "Wait for the current matrix." if self.action == WAIT else "CI passed."

    def as_dict(self) -> dict[str, object]:
        return {
            "posterior_regression": (
                round(self.posterior.deterministic_regression, 6)
                if self.posterior is not None
                else None
            ),
            "posterior_flake": (
                round(self.posterior.infra_flake, 6)
                if self.posterior is not None
                else None
            ),
            "recommended_action": self.action,
            "failed_checks_count": len(self.matrix.failures),
            "advice": self.advice(),
        }


def _id(x: object) -> int:
    if type(x) is not int or not 0 < x < 2**63:
        raise ValueError("invalid numeric ID or attempt")
    return x


def _head(x: object) -> str:
    if not isinstance(x, str) or not 7 <= len(x) <= 40 or not HEX.issuperset(x.lower()):
        raise ValueError("invalid head SHA")
    return x.lower()


Row = Mapping[str, object]


def _select(rows: list[Row], target: str) -> tuple[list[Row], str]:
    """Select the head first, then the newest run in each replacement group."""
    seen: set[int] = set()
    matched: list[tuple[int, str, Row]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("invalid run")
        raw_sha = row.get("headSha")
        sha = _head(raw_sha) if raw_sha else ""
        if target and not sha.startswith(target):
            continue
        ident = _id(row["databaseId"]) if "databaseId" in row else 0
        if ident and ident in seen:
            raise ValueError("duplicate run")
        seen.add(ident)
        matched.append((ident, sha, row))
    if not matched:
        return [], target
    head = matched[0][1]
    if any(sha != head for _, sha, _ in matched):
        if target or 0 in seen or any(not sha for _, sha, _ in matched):
            raise ValueError("ambiguous head")
        head = max(matched, key=lambda item: item[0])[1]
    selected: list[Row] = []
    newest = max(ident for ident, sha, _ in matched if sha == head)
    groups: dict[tuple[str, object], tuple[int, Row]] = {}
    for ident, sha, row in matched:
        if sha != head:
            continue
        if not ident:
            selected.append(row)
            continue
        field = ""
        value: object = None
        matched_group = False
        for candidate_field in ("concurrencyGroup", "workflowDatabaseId", "workflowName", "name"):
            candidate_val = row.get(candidate_field)
            if candidate_val is not None and candidate_val != "":
                if candidate_field == "workflowDatabaseId":
                    _id(candidate_val)
                elif not isinstance(candidate_val, str):
                    raise TypeError("invalid workflow")
                field = candidate_field
                value = candidate_val
                matched_group = True
                break
        if not matched_group:
            if ident == newest or row.get("conclusion") not in _CANCEL:
                selected.append(row)
            continue
        group = (field, value)
        if group not in groups or groups[group][0] < ident:
            groups[group] = (ident, row)
    selected.extend(row for _, row in groups.values())
    return selected, head


def parse_matrix(
    raw_json: str,
    *,
    target_head_sha: str = "",
    jobs_by_run: Mapping[int, Sequence[Row]] | None = None,
    touched_subsystems: frozenset[str] = frozenset(),
    truncated: bool = False,
) -> Matrix:
    """Parse ``gh run list`` JSON rows (optionally joined with per-run jobs)."""
    if not isinstance(raw_json, str) or len(raw_json) > 2_000_000:
        raise ValueError("invalid CI response")
    try:
        rows = json.loads(raw_json)
    except RecursionError as exc:
        raise ValueError("excessive nesting") from exc
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("invalid run list")
    target = _head(target_head_sha) if target_head_sha != "" else ""
    runs, head = _select(rows, target)
    discarded = len(rows) - len(runs)
    if not runs or truncated:
        return Matrix(
            "superseded" if discarded and not runs else "pending",
            discarded=discarded,
            head=head,
        )
    failed: list[str] = []
    targets: list[int] = []
    signatures: set[str] = set()
    n = 0
    cancelled = 0
    seen_jobs = 0
    last_id = 0
    revision = 1
    failed_attempt = 1
    pending = False
    infra = False
    overlap = False
    repeated = False
    unknown = False
    for run in runs:
        run_id = _id(run["databaseId"]) if "databaseId" in run else 0
        run_attempt = _id(run.get("attempt", 1))
        last_id = max(last_id, run_id)
        revision += run_attempt - 1
        if revision >= 2**63:
            raise ValueError("attempt overflow")
        raw_status = run.get("status")
        run_status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
        raw_result = run.get("conclusion")
        result = raw_result.strip().lower() if isinstance(raw_result, str) else ""
        if run_status != "completed" or not result:
            pending = True
        jobs = jobs_by_run.get(run_id) if jobs_by_run is not None else run.get("jobs")
        flat = jobs is None and jobs_by_run is None and "jobs" not in run
        if result in _CANCEL:
            # Surface already-failed legs attached to a cancelled run instead of masking.
            has_bad_job = False
            if isinstance(jobs, (list, tuple)):
                for cand in jobs:
                    if isinstance(cand, dict):
                        c_out = cand.get("conclusion")
                        c_norm = c_out.strip().lower() if isinstance(c_out, str) else ""
                        if c_norm in _BAD:
                            has_bad_job = True
                            break
            if not has_bad_job:
                cancelled += 1
                continue
        if result in _IGNORE:
            continue
        if result and result != "success" and result not in _BAD and result not in _CANCEL:
            unknown = True
        if flat:
            jobs = (run,)
        if jobs is None or jobs == [] or jobs == ():
            pending = True
            continue
        if not isinstance(jobs, (list, tuple)) or (seen_jobs := seen_jobs + len(jobs)) > 2048:
            raise ValueError("invalid job list")
        before = len(failed)
        for job in jobs:
            if not isinstance(job, dict):
                raise TypeError("invalid job")
            raw_outcome = job.get("conclusion")
            outcome = raw_outcome.strip().lower() if isinstance(raw_outcome, str) else ""
            raw_jstatus = job.get("status", "completed")
            jstatus = raw_jstatus.strip().lower() if isinstance(raw_jstatus, str) else ""
            if jstatus != "completed" or not outcome:
                pending = True
                continue
            if outcome == "success":
                n += 1
                continue
            if outcome in _IGNORE:
                continue
            if outcome in _CANCEL:
                cancelled += 1
                continue
            if outcome not in _BAD:
                unknown = True
                continue
            name = job.get("name") or run.get("workflowName") or "check"
            if not isinstance(name, str) or len(name) > 512:
                raise ValueError("invalid job name")
            n += 1
            failed.append(name)
            if not flat and "databaseId" in job:
                targets.append(_id(job["databaseId"]))
            infra |= outcome != "failure" or job.get("reason") in _INFRA
            area = job.get("subsystem", name)
            overlap |= isinstance(area, str) and area in touched_subsystems
            signature = job.get("signature")
            if isinstance(signature, str) and signature:
                repeated |= signature in signatures
                signatures.add(signature)
        if len(failed) == before and result in _BAD:
            unknown = True
        if len(failed) != before:
            failed_attempt = max(failed_attempt, run_attempt)
            infra |= result in ("timed_out", "startup_failure")
    if pending:
        status = "pending"
    elif unknown:
        status = "uncertain"
    elif failed:
        status = "failed"
    elif cancelled:
        status = "cancelled"
    else:
        status = "passed" if n else "pending"
    return Matrix(
        status,
        n,
        tuple(failed),
        tuple(sorted(targets)),
        infra,
        overlap,
        repeated,
        discarded,
        cancelled,
        failed_attempt,
        head,
        last_id,
        revision,
    )


@lru_cache(maxsize=512)
def _count_log_ratio(n: int, k: int) -> float:
    """Log likelihood ratio of two zero-truncated Beta-Binomials."""
    lg = math.lgamma

    def mass(a: float, b: float) -> float:
        common = lg(a + b) - lg(n + a + b) - lg(b)
        log_zero = common + lg(n + b)
        return common + lg(k + a) - lg(a) + lg(n - k + b) - math.log(-math.expm1(log_zero))

    return mass(1.0, 2.0) - mass(0.35, 6.0)


def minimum_loss(p: Posterior, retry_used: bool = False) -> str:
    best = HUMAN
    risk = math.inf
    for name, (r, f, c) in LOSS.items():
        if name == RETRY and retry_used:
            continue
        cost = r * p[0] + f * p[1] + c * p[2]
        if cost < risk:
            best = name
            risk = cost
    return best


def classify(
    matrix: Matrix,
    history: History | None = None,
    *,
    retry_used: bool = False,
) -> Triage:
    """Classify the conditional cause of an observed CI matrix incident."""
    status = matrix.status
    if status in ("superseded", "cancelled"):
        return Triage(matrix, WAIT if status == "superseded" else HUMAN, Posterior(0.0, 0.0, 1.0))
    if status != "failed":
        return Triage(matrix, {"passed": None, "pending": WAIT}.get(status, HUMAN))
    k = len(matrix.failures)
    if not 1 <= k <= matrix.total <= 2048:
        raise ValueError("invalid matrix")
    score = _count_log_ratio(matrix.total, k)
    score += math.log(0.012 / 0.82) if matrix.infra else math.log(0.988 / 0.18)
    score += math.log(0.8 / 0.12) if matrix.overlap else math.log(0.2 / 0.88)
    if k > 1:
        score += math.log(0.76 / 0.18) if matrix.repeated else math.log(0.24 / 0.82)
    if history is not None:
        evidence = 0.0
        for name in matrix.failures:
            a, b = history.prior(name)
            evidence += max(-2.0, min(2.0, math.log(a) - math.log(b) - math.log(19.0)))
        score += 0.55 * evidence / k
    index = max(0, min(17, math.floor(score) + 9))
    raw = 1.0 / (1.0 + math.exp(-score))
    prob = raw if history is None else history.calibrate(index, raw)
    posterior = Posterior(prob, 1.0 - prob, 0.0)
    return Triage(
        matrix,
        minimum_loss(posterior, retry_used or matrix.attempt > 1),
        posterior,
        index,
        raw,
    )


def evaluate_ci_runs_bayes(
    raw_json: str,
    *,
    target_head_sha: str = "",
    jobs_by_run: Mapping[int, Sequence[Row]] | None = None,
    touched_subsystems: frozenset[str] = frozenset(),
    history: History | None = None,
    retry_used: bool = False,
    truncated: bool = False,
) -> Triage:
    """Parse ``gh run list`` JSON and return Bayesian CI incident triage."""
    matrix = parse_matrix(
        raw_json,
        target_head_sha=target_head_sha,
        jobs_by_run=jobs_by_run,
        touched_subsystems=touched_subsystems,
        truncated=truncated,
    )
    return classify(matrix, history, retry_used=retry_used)


def _dag_identifier(value: object, maximum: int = 24) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or value[0] in ".-"
        or ".." in value
        or any(ch not in _DAG_ALPHABET for ch in value)
    ):
        raise ValueError("invalid symbolic identifier")
    return value


def _dag_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("invalid watch timestamp")
    if not 0 <= value <= 1e15:
        raise ValueError("invalid timestamp range")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("invalid watch timestamp")
    return parsed


def _dag_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


class SnapshotLike(Protocol):
    @property
    def progress_marker(self) -> str: ...

    def digest(self) -> str: ...


class WatchLike(Protocol):
    @property
    def watch_id(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def armed_at(self) -> float: ...

    @property
    def timeout_seconds(self) -> float: ...


class WakeupLike(Protocol):
    @property
    def wakeup_id(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def watch_id(self) -> str: ...

    @property
    def event(self) -> str: ...

    @property
    def prompt(self) -> str: ...

    @property
    def summary(self) -> str: ...

    @property
    def created_at(self) -> float: ...


_D = TypeVar("_D")
_S = TypeVar("_S", bound=SnapshotLike)


def _dag_replace(value: _D, **changes: object) -> _D:
    return cast(_D, replace(cast(Any, value), **changes))


@dataclass(frozen=True)
class _FallbackSnapshot:
    completed_task_ids: tuple[str, ...] = ()
    in_progress_task_ids: tuple[str, ...] = ()
    open_task_count: int = 0
    goal_notes_count: int = 0
    active_goal: str = ""
    progress_marker: str = ""
    awaiting_human: bool = False

    def digest(self) -> str:
        done_markers = sorted(str(x) for x in self.completed_task_ids)
        active_markers = sorted(str(x) for x in self.in_progress_task_ids)
        payload = {
            "done_count": len(done_markers),
            "done_markers": done_markers,
            "active_markers": active_markers,
            "notes_count": max(0, int(self.goal_notes_count)),
            "marker": str(self.progress_marker or ""),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(b"sonder-reprompt-progress-v1:" + encoded).hexdigest()[:16]


@dataclass(frozen=True)
class _DagWakeupMessage:
    wakeup_id: str
    kind: str
    watch_id: str
    event: str
    prompt: str
    summary: str
    created_at: float


@dataclass(frozen=True)
class DagUpdate:
    changed: bool
    node: str
    unlocked: tuple[str, ...]
    ready: tuple[str, ...]
    message: WakeupLike | None = None


@dataclass(frozen=True)
class _DagBinding:
    node: str
    kind: str
    armed_at: float
    deadline: float
    head: str = ""
    advice: str = ""
    last_run: int = 0
    last_revision: int = 0


def _dag_prompt(node: str, unlocked: tuple[str, ...], ready: tuple[str, ...]) -> str:
    def compact(values: tuple[str, ...], budget: int) -> str:
        shown: list[str] = []
        for name in values:
            candidate = ",".join((*shown, name))
            if len(candidate) + 12 > budget:
                break
            shown.append(name)
        omitted = len(values) - len(shown)
        text = ",".join(shown) or "none"
        return text + (f" (+{omitted} more)" if omitted else "")

    if not ready:
        return f"Completed {node}. No ready nodes. Check remaining watches or close the goal."
    if ready == unlocked and len(ready) == 1:
        return f"Completed {node}. Unlocked {ready[0]}. Continue with that step and verify the result."
    prompt = (
        f"Completed {node}. Unlocked {compact(unlocked, 90)}. "
        f"Ready {compact(ready, 130)}. Continue a ready node and verify it."
    )
    return prompt + (" Full list in DagUpdate.ready." if " more)" in prompt else "")


class SubgoalDag:
    """Single-owner bounded DAG (<= 64 nodes) with Kahn O(V+E) cycle rejection."""

    def __init__(self, dependencies: Mapping[str, Sequence[str]]) -> None:
        if not isinstance(dependencies, Mapping) or not 1 <= len(dependencies) <= _DAG_MAX_NODES:
            raise ValueError("DAG requires 1 through 64 nodes")
        names = tuple(sorted(_dag_identifier(name) for name in dependencies))
        if len(set(names)) != len(names):
            raise ValueError("duplicate node identifier")
        deps: dict[str, tuple[str, ...]] = {}
        children: dict[str, list[str]] = {name: [] for name in names}
        for name in names:
            raw = dependencies[name]
            if (
                not isinstance(raw, Sequence)
                or isinstance(raw, (str, bytes))
                or len(raw) > _DAG_MAX_NODES
            ):
                raise ValueError("invalid dependency sequence")
            parents = tuple(_dag_identifier(parent) for parent in raw)
            if len(set(parents)) != len(parents) or any(parent not in children for parent in parents):
                raise ValueError("duplicate or unknown dependency")
            deps[name] = tuple(sorted(parents))
            for parent in parents:
                children[parent].append(name)
        indegrees = {name: len(deps[name]) for name in names}
        queue = deque(name for name in names if not indegrees[name])
        visited = 0
        while queue:
            name = queue.popleft()
            visited += 1
            for child in children[name]:
                indegrees[child] -= 1
                if not indegrees[child]:
                    queue.append(child)
        if visited != len(names):
            raise ValueError("dependency cycle")
        self._plan = hashlib.sha256(_dag_json(deps).encode("ascii")).hexdigest()
        self._names = names
        self._deps = deps
        self._done: set[str] = set()
        self._bindings: dict[str, _DagBinding] = {}
        self._used: set[str] = set()
        self._last_advice_by_node: dict[str, str] = {}

    @property
    def nodes(self) -> tuple[str, ...]:
        return self._names

    @property
    def done(self) -> tuple[str, ...]:
        return tuple(name for name in self._names if name in self._done)

    @property
    def ready(self) -> tuple[str, ...]:
        bound = {binding.node for binding in self._bindings.values()}
        return tuple(
            name
            for name in self._names
            if name not in self._done
            and name not in bound
            and all(parent in self._done for parent in self._deps[name])
        )

    @property
    def bindings(self) -> dict[str, dict[str, object]]:
        return {
            wid: {
                "node": b.node,
                "kind": b.kind,
                "advice": b.advice,
                "last_run": b.last_run,
                "last_revision": b.last_revision,
            }
            for wid, b in sorted(self._bindings.items())
        }

    def status_dict(self) -> dict[str, object]:
        return {
            "nodes": list(self._names),
            "done": list(self.done),
            "ready": list(self.ready),
            "blocked": [
                name
                for name in self._names
                if name not in self._done and name not in self.ready
            ],
            "bindings": self.bindings,
            "node_advice": dict(sorted(self._last_advice_by_node.items())),
            "plan_digest": self._plan[:16],
        }

    def complete(self, node: str) -> DagUpdate:
        if node not in self._deps:
            raise ValueError("unknown node")
        if node in self._done:
            return DagUpdate(False, node, (), self.ready)
        before = set(self.ready)
        if node not in before:
            raise ValueError("node is blocked or watch-bound")
        self._done.add(node)
        self._last_advice_by_node.pop(node, None)
        after = self.ready
        return DagUpdate(
            True, node, tuple(name for name in after if name not in before), after,
        )

    def bind(self, node: str, spec: WatchLike) -> None:
        watch_id = _dag_identifier(spec.watch_id, 48)
        if spec.kind not in _DAG_KINDS:
            raise ValueError("invalid watch kind")
        armed_at = _dag_number(spec.armed_at)
        duration = _dag_number(spec.timeout_seconds)
        if not 1 <= duration <= 86_400 or armed_at + duration > 1e15:
            raise ValueError("invalid watch duration")
        if watch_id in self._used or len(self._used) >= _DAG_MAX_WATCHES:
            raise ValueError("watch ID reused or registration capacity exhausted")
        if node not in self.ready:
            raise ValueError("node is blocked, done, unknown, or watch-bound")
        head = str(getattr(spec, "head_sha", "") or "") if spec.kind == "ci" else ""
        self._bindings[watch_id] = _DagBinding(
            node,
            spec.kind,
            armed_at,
            armed_at + duration,
            _head(head) if head != "" else "",
        )
        self._last_advice_by_node.pop(node, None)
        self._used.add(watch_id)

    def release(self, watch_id: str) -> bool:
        return self._bindings.pop(watch_id, None) is not None

    def record_failure_advice(
        self,
        watch_id: str,
        advice: str,
        *,
        release: bool = False,
    ) -> None:
        """Persist failure advice by node and optionally release the watch binding."""
        state = self._bindings.get(watch_id)
        if state is None:
            return
        clipped = str(advice)[:240]
        self._last_advice_by_node[state.node] = clipped
        if release:
            self._bindings.pop(watch_id, None)
        else:
            self._bindings[watch_id] = replace(state, advice=clipped)

    def ci_poll(
        self,
        watch_id: str,
        raw_json: str,
        *,
        now: float,
        history: History | None = None,
        jobs_by_run: Mapping[int, Sequence[Row]] | None = None,
        touched_subsystems: frozenset[str] = frozenset(),
        truncated: bool = False,
    ) -> DagUpdate:
        """Project a confirmed CI poll into a single DAG transition."""
        state = self._bindings.get(watch_id)
        if (
            state is None
            or state.kind != "ci"
            or not state.armed_at <= _dag_number(now) < state.deadline
        ):
            return DagUpdate(False, "", (), self.ready)
        matrix = parse_matrix(
            raw_json,
            target_head_sha=state.head,
            jobs_by_run=jobs_by_run,
            touched_subsystems=touched_subsystems,
            truncated=truncated,
        )
        version = (matrix.run_id, matrix.revision)
        previous = (state.last_run, state.last_revision)
        if version < previous or (state.advice and version == previous):
            return DagUpdate(False, state.node, (), self.ready)
        decision = classify(matrix, history, retry_used=bool(state.advice))
        action = decision.action
        if action is None:
            msg = _DagWakeupMessage(f"sat:{watch_id}", "ci", watch_id, "wait.satisfied", "", "", now)
            return self.on_wakeup(msg, successful=True)
        if action == WAIT:
            if not state.advice and matrix.run_id:
                self._bindings[watch_id] = replace(
                    state,
                    last_run=matrix.run_id,
                    last_revision=matrix.revision,
                )
            return DagUpdate(False, state.node, (), self.ready)
        if state.advice in (HUMAN, FIX):
            return DagUpdate(False, state.node, (), self.ready)
        msg = _DagWakeupMessage(
            f"ci:{watch_id}:{action}",
            "ci",
            watch_id,
            f"ci.{action}",
            f"Blocked {state.node}. {decision.advice()}",
            action,
            now,
        )
        self._bindings[watch_id] = replace(
            state,
            advice=action,
            last_run=matrix.run_id,
            last_revision=matrix.revision,
        )
        return DagUpdate(False, state.node, (), self.ready, msg)

    def on_wakeup(self, message: WakeupLike, *, successful: bool) -> DagUpdate:
        if type(successful) is not bool:
            raise TypeError("successful must be an explicit boolean")
        binding = self._bindings.get(message.watch_id)
        if binding is None:
            return DagUpdate(False, "", (), self.ready)
        effective_ts = max(_dag_number(message.created_at), binding.armed_at)
        if (
            not successful
            or message.kind != binding.kind
            or message.event != "wait.satisfied"
            or effective_ts >= binding.deadline
        ):
            return DagUpdate(False, binding.node, (), self.ready)
        before = set(self.ready)
        prospective_done = self._done | {binding.node}
        prospective_bound = {
            value.node for watch, value in self._bindings.items() if watch != message.watch_id
        }
        after = tuple(
            name
            for name in self._names
            if name not in prospective_done
            and name not in prospective_bound
            and all(parent in prospective_done for parent in self._deps[name])
        )
        unlocked = tuple(name for name in after if name not in before)
        prompt = _dag_prompt(binding.node, unlocked, after)
        enriched = _dag_replace(message, prompt=prompt, summary=f"Subgoal {binding.node} completed")
        self._done.add(binding.node)
        self._last_advice_by_node.pop(binding.node, None)
        del self._bindings[message.watch_id]
        return DagUpdate(True, binding.node, unlocked, after, enriched)

    @overload
    def snapshot(self, base: None = None) -> SnapshotLike: ...

    @overload
    def snapshot(self, base: _S) -> _S: ...

    def snapshot(self, base: SnapshotLike | None = None) -> SnapshotLike:
        current: SnapshotLike = (
            _FallbackSnapshot(open_task_count=len(self.ready)) if base is None else base
        )
        body = _dag_json([self._plan, self.done])
        marker = hashlib.sha256(body.encode("ascii")).hexdigest()[:24]
        original = current.progress_marker
        if original.startswith("dagv1:") and original[30:31] == "|" and HEX.issuperset(original[6:30]):
            original = original.split("|", 1)[1]
        return _dag_replace(current, progress_marker=f"dagv1:{marker}|{original}")

    def checkpoint(self) -> str:
        indices = {name: index for index, name in enumerate(self._names)}
        payload = {
            "version": 1,
            "nodes": list(self._names),
            "deps": [[indices[parent] for parent in self._deps[name]] for name in self._names],
            "done": [indices[name] for name in self.done],
            "used": sorted(self._used),
            "bindings": [
                [
                    watch,
                    indices[value.node],
                    value.kind,
                    value.armed_at,
                    value.deadline,
                    value.head,
                    value.advice,
                    value.last_run,
                    value.last_revision,
                ]
                for watch, value in sorted(self._bindings.items())
            ],
            "node_advice": {
                k: v[:240] for k, v in sorted(self._last_advice_by_node.items())
            },
        }
        encoded = _dag_json(payload)
        if len(encoded.encode("ascii")) > _DAG_MAX_BYTES:
            raise ValueError("checkpoint exceeds byte bound")
        return encoded

    @classmethod
    def restore(cls, raw: str) -> SubgoalDag:
        if not isinstance(raw, str) or len(raw) > _DAG_MAX_BYTES or not raw.isascii():
            raise ValueError("checkpoint exceeds byte bound")

        def invalid_constant(_value: str) -> None:
            raise ValueError("nonfinite checkpoint constant")

        try:
            data: object = json.loads(raw, object_pairs_hook=_unique, parse_constant=invalid_constant)
        except RecursionError as exc:
            raise ValueError("excessive nesting") from exc
        base_keys = {"version", "nodes", "deps", "done", "used", "bindings"}
        if not isinstance(data, dict) or not (
            set(data) == base_keys or set(data) == (base_keys | {"node_advice"})
        ):
            raise ValueError("invalid checkpoint")
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("unsupported checkpoint version")
        raw_nodes = data["nodes"]
        raw_deps = data["deps"]
        raw_done = data["done"]
        raw_used = data["used"]
        raw_bindings = data["bindings"]
        if (
            not isinstance(raw_nodes, list)
            or not 1 <= len(raw_nodes) <= _DAG_MAX_NODES
            or not isinstance(raw_deps, list)
            or len(raw_deps) != len(raw_nodes)
            or not isinstance(raw_done, list)
            or not isinstance(raw_used, list)
            or len(raw_used) > _DAG_MAX_WATCHES
            or not isinstance(raw_bindings, list)
        ):
            raise ValueError("invalid checkpoint shape")
        names = [_dag_identifier(name) for name in raw_nodes]
        if names != sorted(set(names)):
            raise ValueError("nodes must be unique and sorted")
        dependencies: dict[str, list[str]] = {}
        for index, parents in enumerate(raw_deps):
            if not isinstance(parents, list) or len(parents) > _DAG_MAX_NODES:
                raise ValueError("invalid checkpoint dependency list")
            parent_ids: list[str] = []
            for p_idx in parents:
                if type(p_idx) is not int or not 0 <= p_idx < len(names):
                    raise ValueError("invalid parent index")
                parent_ids.append(names[p_idx])
            dependencies[names[index]] = parent_ids
        dag = cls(dependencies)
        done_set: set[str] = set()
        for d_idx in raw_done:
            if type(d_idx) is not int or not 0 <= d_idx < len(names):
                raise ValueError("invalid done index")
            node = names[d_idx]
            if node in done_set:
                raise ValueError("duplicate done node")
            done_set.add(node)
        for node in done_set:
            if any(parent not in done_set for parent in dag._deps[node]):
                raise ValueError("done set is not dependency-closed")
        dag._done = done_set
        used_set: set[str] = set()
        for watch_id in raw_used:
            clean_wid = _dag_identifier(watch_id, 48)
            if clean_wid in used_set:
                raise ValueError("duplicate used watch id")
            used_set.add(clean_wid)
        dag._used = used_set
        bound_nodes: set[str] = set()
        for entry in raw_bindings:
            if not isinstance(entry, list) or len(entry) != 9:
                raise ValueError("invalid binding entry")
            wid = _dag_identifier(entry[0], 48)
            n_idx = entry[1]
            kind = entry[2]
            armed_at = _dag_number(entry[3])
            deadline = _dag_number(entry[4])
            head = entry[5]
            advice = entry[6]
            last_run = entry[7]
            last_rev = entry[8]
            if (
                wid not in used_set
                or wid in dag._bindings
                or type(n_idx) is not int
                or not 0 <= n_idx < len(names)
                or not isinstance(kind, str)
                or kind not in _DAG_KINDS
                or deadline <= armed_at
                or deadline - armed_at > 86_400
                or not isinstance(head, str)
                or not isinstance(advice, str)
                or len(advice) > 240
                or type(last_run) is not int
                or last_run < 0
                or type(last_rev) is not int
                or last_rev < 0
            ):
                raise ValueError("invalid binding state")
            node = names[n_idx]
            if node in done_set or node in bound_nodes or any(p not in done_set for p in dag._deps[node]):
                raise ValueError("binding violates DAG frontier")
            bound_nodes.add(node)
            dag._bindings[wid] = _DagBinding(
                node,
                kind,
                armed_at,
                deadline,
                _head(head) if head != "" else "",
                advice,
                last_run,
                last_rev,
            )
        raw_node_advice = data.get("node_advice", {})
        if not isinstance(raw_node_advice, dict):
            raise TypeError("invalid node_advice")
        for node_name, adv_text in raw_node_advice.items():
            if (
                not isinstance(node_name, str)
                or node_name not in dag._deps
                or not isinstance(adv_text, str)
                or len(adv_text) > 240
            ):
                raise ValueError("invalid node_advice entry")
            dag._last_advice_by_node[node_name] = adv_text
        return dag


__all__ = [
    "DEFAULT_PRIOR",
    "FIX",
    "GAMMA",
    "HUMAN",
    "LOSS",
    "MAX_HISTORY",
    "MAX_STATE",
    "RETRY",
    "WAIT",
    "DagUpdate",
    "History",
    "Matrix",
    "Posterior",
    "SnapshotLike",
    "SubgoalDag",
    "Triage",
    "WakeupLike",
    "WatchLike",
    "classify",
    "evaluate_ci_runs_bayes",
    "minimum_loss",
    "parse_matrix",
]
