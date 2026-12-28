"""Zero-regex O(N+E) implicit in-flight wait detector for RePrompt watches.

Ported from Wave-15B ``lane12`` (``implicit_wait_detector.py``). Enforces all
six fail-closed anti-runaway invariants:
1. Human control: never arms on human questions, approval prompts, or missing
   ``Controls.human_input_required=False``.
2. Evidence: prose selects or vetoes only typed handles from active tasks,
   current-turn CI tool traces, or confined workspace artifact manifests.
3. Deduplication & budget: ``AutoWakeLedger`` caps auto-wakeups at 3 per
   ``(session_id, goal_digest)`` across at most 1,024 goals.
4. Typing & policy: aborts on typing, non-empty REPL buffer, pause, opt-out,
   or an existing explicit watch (rechecked pre- and post-claim).
5. Handle safety: strict ASCII component allowlist (zero traversal, control
   chars, shell syntax, or Windows device names); ``Artifact`` checks ``lstat``
   + ``FILE_ATTRIBUTE_REPARSE_POINT`` + ``is_symlink`` + ``is_junction``
   BEFORE ``realpath`` confinement.
6. Transparency: emits exactly one receipt line only after registration
   succeeds: ``[auto-watch armed: <kind> <handle> (/reprompt cancel to disarm)]``.

Zero regex imports, zero shell/network calls, zero ambient clock.
"""
from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Final, Literal, NamedTuple

_REPARSE_ATTR: Final = 0x400


@dataclass(frozen=True, slots=True)
class Controls:
    human_input_required: bool
    typing: bool = False
    repl_buffer: str = ""
    paused: bool = False
    opt_out: bool = False
    explicit_watch: bool = False

    def clear(self) -> bool:
        return (
            self.human_input_required is False
            and self.typing is False
            and self.repl_buffer == ""
            and self.paused is False
            and self.opt_out is False
            and self.explicit_watch is False
        )


class Task(NamedTuple):
    task_id: str
    status: str
    subgoal_id: str = ""


class CheckCall(NamedTuple):
    """Normalized invocation + observed status, never a shell command or stdout."""

    tool: str
    repo: str
    status: str
    pr_number: int | None = None
    run_id: int | None = None
    subgoal_id: str = ""


class Dag(NamedTuple):
    ready: tuple[str, ...] = ()
    waiting: tuple[str, ...] = ()
    bound: tuple[str, ...] = ()


_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
_DEVICES = frozenset(
    ("CON", "PRN", "AUX", "NUL", *(f"{p}{i}" for p in ("COM", "LPT") for i in range(10)))
)


def _part(value: str, limit: int) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= limit
        and value[0] not in ".-"
        and not value.endswith(".")
        and ".." not in value
        and not value.strip(_CHARS)
    )


def _relative(path: str) -> bool:
    return (
        type(path) is str
        and 0 < len(path) <= 512
        and all(
            _part(p, 255) and p.partition(".")[0].upper() not in _DEVICES
            for p in path.split("/")
        )
    )


def _is_link_or_reparse(path: Path, info: os.stat_result) -> bool:
    is_junc = hasattr(os.path, "isjunction") and os.path.isjunction(str(path))
    return (
        stat.S_ISLNK(info.st_mode)
        or is_junc
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)
    )


@dataclass(frozen=True, slots=True)
class Artifact:
    """Trusted manifest entry for expected output. Only the leaf may be missing."""

    root: Path
    relpath: str
    subgoal_id: str = ""

    def __post_init__(self) -> None:
        if not _relative(self.relpath) or not self.root.is_absolute():
            raise ValueError("invalid artifact")
        root_info = self.root.lstat()
        if _is_link_or_reparse(self.root, root_info):
            raise ValueError("linked artifact root")
        root = self.root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("invalid root")
        root_real = os.path.normcase(os.path.realpath(str(self.root)))
        root_prefix = root_real.rstrip(os.sep) + os.sep
        candidate = root
        parts = self.relpath.split("/")
        for idx, part in enumerate(parts):
            candidate /= part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                if idx == len(parts) - 1:
                    break
                raise
            if _is_link_or_reparse(candidate, info):
                raise ValueError("linked artifact component")
            cand_real = os.path.normcase(os.path.realpath(str(candidate)))
            if not cand_real.startswith(root_prefix):
                raise ValueError("artifact outside workspace")
            if idx < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise ValueError("not a directory")
            if idx == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
                raise ValueError("not a file")
        object.__setattr__(self, "root", root)


@dataclass(frozen=True, slots=True)
class Turn:
    session_id: str
    goal_digest: str
    text: str
    controls: Controls
    tasks: tuple[Task, ...] = ()
    calls: tuple[CheckCall, ...] = ()
    dag: Dag = Dag()
    artifacts: tuple[Artifact, ...] = ()
    workspace_root: Path | None = None
    event: str = "turn.completed"


class Target(NamedTuple):
    kind: Literal["task", "ci", "file"]
    handle: str
    subgoal_id: str = ""
    repo: str = ""
    pr_number: int | None = None
    run_id: int | None = None


def _ci(call: CheckCall) -> Target | None:
    if type(call.repo) is not str or len(call.repo) > 201:
        return None
    owner, _, name = call.repo.partition("/")
    if not _part(owner, 100) or not _part(name, 100):
        return None
    pr, run = call.pr_number, call.run_id
    if (pr is None) == (run is None) or (call.tool == "gh pr checks" and pr is None):
        return None
    number = pr if pr is not None else run
    if type(number) is not int or not 0 < number < 2**63:
        return None
    repo = call.repo.lower()
    handle = f"{repo}#{'pr' if pr is not None else 'run'}-{number}"
    return Target("ci", handle, call.subgoal_id, repo, pr, run)


def _evidence(turn: Turn) -> list[Target]:
    dag = turn.dag
    if (
        len(turn.tasks) + len(turn.calls) + len(turn.artifacts) > 64
        or max(len(dag.ready), len(dag.waiting), len(dag.bound)) > 64
    ):
        return []
    targets: list[Target] = []
    task_ids: set[str] = set()
    for task in turn.tasks:
        if not _part(task.task_id, 128) or task.task_id in task_ids:
            return []
        task_ids.add(task.task_id)
        if task.status == "RUNNING":
            targets.append(Target("task", task.task_id, task.subgoal_id))
    for call in turn.calls:
        if call.tool not in ("gh pr checks", "ci_watch_runner"):
            continue
        if call.status not in ("PENDING", "QUEUED", "IN_PROGRESS", "RUNNING"):
            return []
        target = _ci(call)
        if target is None:
            return []
        targets.append(target)
    for artifact in turn.artifacts:
        if artifact.root != turn.workspace_root or not _relative(artifact.relpath):
            return []
        targets.append(Target("file", artifact.relpath, artifact.subgoal_id))
    for target in targets:
        node = target.subgoal_id
        if node != "" and (not _part(node, 24) or node not in dag.ready or node in dag.bound):
            return []
    return targets


_FOLD = bytearray(256)
for _byte in b"abcdefghijklmnopqrstuvwxyz0123456789._-/#\n":
    _FOLD[_byte] = _byte
for _byte in b"ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _FOLD[_byte] = _byte + 32
for _byte in b" \t,:;!()[]*'":
    _FOLD[_byte] = 32
_FOLD[96] = 96
_TABLE: Final = bytes(_FOLD)
_HUMAN = frozenset(
    b"you your yours user human approval approve permission consent confirm confirmation "
    b"authorize authorization authorise authorisation input clarify clarification choose "
    b"choice decision please reply feedback signoff sign-off may should question tell "
    b"let need guidance advise respond go-ahead review reviewer can could would "
    b"accept agree acknowledgement instructions select decide provide reprompt "
    b"auto-reprompt".split()
)
_VETO = _HUMAN.union(
    b"no not never nothing neither don doesn didn cannot couldn won without avoid "
    b"cancel cancelled canceled pause paused later optionally optional "
    b"might if example examples quoted hypothetical previously earlier past was "
    b"were waited finished completed done already passed failed succeeded resolved "
    b"merged green over ended stopped-waiting blocked-by-user ready-to-merge".split()
)
_WAIT = frozenset(
    b"wait waiting awaiting pending queued running underway monitoring watching polling".split()
)
_STALL = frozenset(b"stall stalled stopping stopped blocked parked yielding suspended".split())
_CI = frozenset(b"ci pr checks check workflow pipeline actions run".split())
_TASK = frozenset(b"task job build background worker process".split())
_FILE = frozenset(b"artifact file output report".split())
_TASK_LINKS = _WAIT.union(b"is has still to for in remains will and on result status".split())
_ID_PREFIX = (b"task-", b"job-", b"task_", b"job_")


def _closing(text: str) -> list[bytes] | None:
    if type(text) is not str or len(text) > 262_144:
        return None
    if not text.isascii():
        text = text.replace("\u2019", "'").replace("\u2014", " ").replace("\u2013", " ")
        if not text.isascii():
            return None
    data = text.replace("\r\n", "\n").encode("ascii").translate(_TABLE)
    if (
        b"\0" in data
        or b"```" in data
        or b".." in data
        or b"approv" in data
        or b"confirm" in data
        or b"permission" in data
    ):
        return None
    data = data.replace(b"`", b" ").strip()
    if b"\n" in data:
        end = data.rfind(b"\n")
        while end >= 0 and len(data) - end <= 1025:
            start = data.rfind(b"\n", 0, end)
            if not data[start + 1 : end].strip():
                prefix = data[:start].replace(b".", b" ").replace(b"-", b" ")
                if not _HUMAN.isdisjoint(prefix.split()):
                    return None
                data = data[end + 1 :]
                break
            end = start
    if len(data) > 1024:
        return None
    if b"#" in data:
        for piece in data.split(b"#")[1:]:
            if not piece[:1].isdigit():
                return None
        data = data.replace(b"#", b" ")
    words = [token.rstrip(b".") for token in data.split()]
    if not _VETO.isdisjoint(words):
        return None
    if b"complete" in words and b"to complete" not in data:
        return None
    return words


def _unique(options: list[Target]) -> Target | None:
    return options[0] if len(options) == 1 else None


def _select_ci(words: list[bytes], options: list[Target]) -> Target | None:
    number = repo = b""
    for word in words:
        if word[:1].isdigit():
            if number or not word.isdigit():
                return None
            number = word
        elif b"/" in word:
            if repo and repo != word:
                return None
            repo = word
    wants_pr = b"pr" in words or b"request" in words
    wants_run = b"run" in words and not wants_pr
    return _unique([
        t
        for t in options
        if t.kind == "ci"
        and (not wants_pr or t.pr_number is not None)
        and (not wants_run or t.run_id is not None)
        and (not number or number == str(t.pr_number or t.run_id).encode("ascii"))
        and (not repo or repo == t.repo.encode("ascii"))
    ])


def _select_task(words: list[bytes], options: list[Target]) -> Target | None:
    name = previous = b""
    for word in words:
        if word.startswith(_ID_PREFIX) or (
            previous in (b"task", b"job") and word not in _TASK_LINKS
        ):
            if name and name != word:
                return None
            name = word
        previous = word
    return _unique([
        t
        for t in options
        if t.kind == "task" and (not name or name == t.handle.lower().encode("ascii"))
    ])


def _select(words: list[bytes], options: list[Target], turn: Turn) -> Target | None:
    stall = False
    fallback: set[bytes] | None = None
    nodes: set[bytes] | None = None
    for i, word in enumerate(words):
        if word in _STALL:
            stall = True
        if word not in _WAIT and not (word == b"flight" and i and words[i - 1] == b"in"):
            continue
        window = words[max(0, i - 6) : i + 7]
        if not _CI.isdisjoint(window):
            if any(t.kind == "ci" for t in options):
                return _select_ci(words, options)
            break
        if not _FILE.isdisjoint(window) or any(b"/" in w for w in window):
            paths = [w for w in words if b"/" in w or b"." in w]
            return _unique([
                t
                for t in options
                if t.kind == "file" and (not paths or paths == [t.handle.lower().encode("ascii")])
            ])
        if not _TASK.isdisjoint(window) or any(w.startswith(_ID_PREFIX) for w in window):
            return _select_task(words, options)
        if fallback is None:
            fallback = {t.handle.lower().encode("ascii") for t in options if t.kind != "ci"}
            nodes = {t.subgoal_id.lower().encode("ascii") for t in options if t.subgoal_id}
        if not fallback.isdisjoint(window):
            return _unique([
                t
                for t in options
                if t.kind != "ci" and t.handle.lower().encode("ascii") in window
            ])
        if nodes and not nodes.isdisjoint(window):
            stall = True
    if b"background" in words:
        for i, word in enumerate(words):
            if word in (b"launched", b"started"):
                launch = words[max(0, i - 6) : i + 7]
                if b"background" in launch and any(w.startswith(_ID_PREFIX) for w in launch):
                    return _select_task(words, options)
    if stall or (not words and turn.event == "turn.stopped"):
        if not _CI.isdisjoint(words) or not _TASK.isdisjoint(words) or not _FILE.isdisjoint(words):
            return None
        return _unique([
            t
            for t in options
            if t.subgoal_id and (turn.event == "turn.stopped" or t.subgoal_id in turn.dag.waiting)
        ])
    return None


class AutoWakeLedger:
    """Shared deduplication and budget ledger (max 3 auto-wakeups per goal)."""

    max_auto_wakeups_per_goal: Final = 3

    def __init__(self) -> None:
        self._lock = Lock()
        self._claims: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def claim(self, turn: Turn, target: Target) -> bool:
        goal = (turn.session_id, turn.goal_digest)
        handle = os.path.normcase(target.handle) if target.kind == "file" else target.handle
        key = (target.kind, handle)
        with self._lock:
            claims = self._claims.get(goal)
            if claims is None:
                if len(self._claims) >= 1024:
                    return False
                claims = self._claims[goal] = []
            if len(claims) >= self.max_auto_wakeups_per_goal or key in claims:
                return False
            claims.append(key)
            return True


class ImplicitInFlightWaitDetector:
    """Zero-regex O(N+E) detector pairing closing prose with typed runtime evidence."""

    def __init__(self, ledger: AutoWakeLedger) -> None:
        self._ledger = ledger

    @staticmethod
    def detect(turn: Turn) -> Target | None:
        """Pure preview. Never register a preview directly."""
        if (
            not turn.controls.clear()
            or turn.event not in ("turn.completed", "turn.stopped")
            or not _part(turn.session_id, 128)
            or not _part(turn.goal_digest, 128)
        ):
            return None
        options = _evidence(turn)
        if not options:
            return None
        words = _closing(turn.text)
        return None if words is None else _select(words, options, turn)

    def try_arm(
        self,
        turn: Turn,
        live: Callable[[], Controls],
        register: Callable[[Target], bool],
        emit: Callable[[str], None],
    ) -> Target | None:
        """Charge claim before registration and emit receipt iff registration succeeds."""
        target = self.detect(turn)
        if target is None or not live().clear() or not self._ledger.claim(turn, target):
            return None
        if not live().clear() or register(target) is not True:
            return None
        emit(f"[auto-watch armed: {target.kind} {target.handle} (/reprompt cancel to disarm)]")
        return target


__all__ = [
    "Artifact",
    "AutoWakeLedger",
    "CheckCall",
    "Controls",
    "Dag",
    "ImplicitInFlightWaitDetector",
    "Target",
    "Task",
    "Turn",
]
