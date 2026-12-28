"""Pure RePrompt continuation policy and async-wait wakeup contracts.

Zero I/O, zero ``os.environ``, zero regexes (strict linear ASCII scans only),
zero database access. Imports only stdlib and ``sonder_runtime.domain``.
"""
from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from sonder_runtime.domain.security.redaction import redact_text

MAX_ACTIVE_WATCHES = 32
MAX_REPROMPTS_CAP = 64
MIN_REPROMPTS_CAP = 1
DEFAULT_MAX_REPROMPTS = 8
MIN_WALL_SECONDS = 10.0
MAX_WALL_SECONDS = 86_400.0
DEFAULT_MAX_WALL_SECONDS = 3600.0
DEFAULT_COOLDOWN_SECONDS = 0.5
DEFAULT_MAX_NO_PROGRESS = 2
DEFAULT_MAX_FAILURES = 2
MAX_PROMPT_CHARS = 500
MAX_OBJECTIVE_CHARS = 300
MAX_SUMMARY_CHARS = 240
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_WATCH_TIMEOUT_SECONDS = 1800.0
MIN_TIMER_DELAY_SECONDS = 1.0
MAX_TIMER_DELAY_SECONDS = 86_400.0
DEFAULT_EMPTY_GRACE_POLLS = 3
DEFAULT_FILE_SETTLE_POLLS = 2

VALID_MODES = frozenset({"off", "auto", "goal_and_tasks"})
VALID_WATCH_KINDS = frozenset({"ci", "task", "file", "timer"})
TERMINAL_TASK_STATES = frozenset({
    "completed",
    "done",
    "succeeded",
    "failed",
    "cancelled",
    "canceled",
    "error",
    "interrupted",
    "retried",
    "task_drift",
})

_INVISIBLE_CATS = frozenset({"Cc", "Cf", "Zl", "Zp"})
_REPO_PART_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_BRANCH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_TASK_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")
_DIGEST_PREFIX = b"sonder-reprompt-progress-v1:"
_DIGEST_LEN = 16


def _safe_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        as_float = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return as_float if math.isfinite(as_float) else None


def _safe_int(value: object, default: int, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


def _clamp_float(value: object, default: float, *, low: float, high: float) -> float:
    parsed = _safe_finite_float(value)
    if parsed is None:
        return default
    return max(low, min(high, parsed))


def _strip_controls(text: str) -> str:
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        " " if ch in ("\r", "\n", "\t") else (
            "" if (ch == "\u034f" or unicodedata.category(ch) in _INVISIBLE_CATS) else ch
        )
        for ch in text
    )


def sanitize_wakeup_prompt(text: object, *, max_chars: int = MAX_PROMPT_CHARS) -> str:
    """Scrub secrets/paths, flatten control chars, and refuse leading slash."""
    if not isinstance(text, str):
        return ""
    flat = " ".join(_strip_controls(text).split()).strip()
    if not flat or flat.startswith("/"):
        return ""
    scrubbed = redact_text(flat)
    return scrubbed[: max(1, int(max_chars))].strip()


def sanitize_summary(text: object, *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    if not isinstance(text, str):
        return ""
    flat = " ".join(_strip_controls(text).split()).strip()
    if not flat:
        return ""
    return redact_text(flat)[: max(1, int(max_chars))].strip()


def is_valid_gh_repo(repo: object) -> bool:
    """Validate ``owner/name`` strictly (zero regex, blocks flag injection)."""
    if not isinstance(repo, str):
        return False
    parts = repo.split("/")
    if len(parts) != 2:
        return False
    for part in parts:
        if not (1 <= len(part) <= 100):
            return False
        if part.startswith(("-", ".")) or ".." in part:
            return False
        if not all(ch in _REPO_PART_CHARS for ch in part):
            return False
    return True


def is_valid_git_branch(branch: object) -> bool:
    """Validate git branch name strictly (zero regex, blocks flag injection)."""
    if not isinstance(branch, str) or not (1 <= len(branch) <= 200):
        return False
    if branch.startswith(("-", "/")) or branch.endswith(("/", ".")):
        return False
    if ".." in branch or "//" in branch:
        return False
    return all(ch in _BRANCH_CHARS for ch in branch)


def is_valid_hex_sha(sha: object) -> bool:
    """Accept empty string or 7..40 ASCII hex characters."""
    if not isinstance(sha, str):
        return False
    if sha == "":
        return True
    return 7 <= len(sha) <= 40 and all(ch in _HEX_CHARS for ch in sha)


def is_valid_task_id(task_id: object) -> bool:
    if not isinstance(task_id, str) or not (1 <= len(task_id) <= 128):
        return False
    if task_id.startswith("-"):
        return False
    return all(ch in _TASK_ID_CHARS for ch in task_id)


def is_valid_relpath(relpath: object) -> bool:
    """Validate a workspace-relative file path (no absolute prefix, colon, newline, or ``..``)."""
    if not isinstance(relpath, str):
        return False
    cleaned = relpath.strip()
    if (
        not cleaned
        or len(cleaned) > 512
        or "\x00" in cleaned
        or "\r" in cleaned
        or "\n" in cleaned
        or ":" in cleaned
    ):
        return False
    if cleaned.startswith(("/", "\\")):
        return False
    normalized = cleaned.replace("\\", "/")
    segments = normalized.split("/")
    if any(seg == ".." for seg in segments):
        return False
    return any(seg not in ("", ".") for seg in segments)


def evaluate_ci_runs_json(
    raw_json: str,
    *,
    head_sha: str = "",
    empty_seen_polls: int = 0,
    allow_empty: bool = False,
    empty_grace_polls: int = DEFAULT_EMPTY_GRACE_POLLS,
) -> tuple[str, str, dict[str, int]]:
    """Evaluate ``gh run list --json`` output using ``scripts/ci_watch.py`` schema.

    Applies the post-push empty-list guard: while ``total == 0``, stays in
    ``"waiting"`` unless ``allow_empty=True`` and ``empty_seen_polls`` reached
    ``empty_grace_polls``.
    """
    try:
        data = json.loads(raw_json or "[]")
    except (ValueError, TypeError, RecursionError):
        return "error", "invalid CI run list JSON", {"total": 0, "running": 0, "successful": 0, "failing": 0}
    if not isinstance(data, list):
        return "error", "CI run list JSON must be a list", {"total": 0, "running": 0, "successful": 0, "failing": 0}

    sha_prefix = head_sha.strip().lower()
    matched: list[Mapping[str, object]] = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        item_sha = str(item.get("headSha") or "").strip().lower()
        if sha_prefix and not item_sha.startswith(sha_prefix):
            continue
        matched.append(item)

    total = len(matched)
    running = 0
    successful = 0
    failing = 0
    short_sha = sha_prefix[:7]
    for run in matched:
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        if not short_sha:
            raw_sha = str(run.get("headSha") or "").strip().lower()
            if raw_sha:
                short_sha = raw_sha[:7]
        if status != "completed":
            running += 1
        elif conclusion == "success":
            successful += 1
        elif conclusion == "skipped":
            continue
        else:
            failing += 1

    counts = {
        "total": total,
        "running": running,
        "successful": successful,
        "failing": failing,
    }
    sha_label = short_sha or "-"
    if total == 0:
        grace = _safe_int(empty_grace_polls, DEFAULT_EMPTY_GRACE_POLLS, low=1, high=100)
        if allow_empty and empty_seen_polls >= grace:
            return "satisfied", f"CI empty after grace ({grace} polls, sha={sha_label})", counts
        return "waiting", f"CI awaiting runs (sha={sha_label}, poll={empty_seen_polls})", counts
    if running > 0:
        return (
            "waiting",
            f"CI running={running}/{total} (ok={successful}, fail={failing}, sha={sha_label})",
            counts,
        )
    return (
        "satisfied",
        f"CI completed: total={total} ok={successful} fail={failing} sha={sha_label}",
        counts,
    )


@dataclass(frozen=True)
class RePromptPolicy:
    """Five fail-closed anti-runaway ceilings for autonomous continuation."""

    max_reprompts: int = DEFAULT_MAX_REPROMPTS
    max_wall_seconds: float = DEFAULT_MAX_WALL_SECONDS
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    max_consecutive_no_progress: int = DEFAULT_MAX_NO_PROGRESS
    max_consecutive_failures: int = DEFAULT_MAX_FAILURES
    mode: str = "goal_and_tasks"

    def normalized(self) -> RePromptPolicy:
        mode_val = self.mode if self.mode in VALID_MODES else "goal_and_tasks"
        return RePromptPolicy(
            max_reprompts=_safe_int(
                self.max_reprompts,
                DEFAULT_MAX_REPROMPTS,
                low=MIN_REPROMPTS_CAP,
                high=MAX_REPROMPTS_CAP,
            ),
            max_wall_seconds=_clamp_float(
                self.max_wall_seconds,
                DEFAULT_MAX_WALL_SECONDS,
                low=MIN_WALL_SECONDS,
                high=MAX_WALL_SECONDS,
            ),
            cooldown_seconds=_clamp_float(
                self.cooldown_seconds,
                DEFAULT_COOLDOWN_SECONDS,
                low=0.0,
                high=3600.0,
            ),
            max_consecutive_no_progress=_safe_int(
                self.max_consecutive_no_progress,
                DEFAULT_MAX_NO_PROGRESS,
                low=1,
                high=16,
            ),
            max_consecutive_failures=_safe_int(
                self.max_consecutive_failures,
                DEFAULT_MAX_FAILURES,
                low=1,
                high=16,
            ),
            mode=mode_val,
        )


@dataclass(frozen=True)
class ProgressSnapshot:
    """Sanitized progress inputs hashed to detect stuck no-progress loops."""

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
        notes_count = 0
        if not isinstance(self.goal_notes_count, bool):
            try:
                notes_count = max(0, int(self.goal_notes_count))
            except (TypeError, ValueError, OverflowError):
                notes_count = 0
        payload = {
            "done_count": len(done_markers),
            "done_markers": done_markers,
            "active_markers": active_markers,
            "notes_count": notes_count,
            "marker": str(self.progress_marker or ""),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(_DIGEST_PREFIX + encoded).hexdigest()[:_DIGEST_LEN]


@dataclass(frozen=True)
class RePromptDecision:
    """Outcome of evaluating whether to enqueue an automatic continuation."""

    should_reprompt: bool
    prompt: str = ""
    reason: str = ""
    halt_reason: str = ""
    reprompt_count: int = 0
    progress_digest: str = ""


class RePromptTracker:
    """Stateful turn-end evaluator enforcing all 5 fail-closed ceilings."""

    def __init__(self, policy: RePromptPolicy | None = None) -> None:
        self._policy = (policy or RePromptPolicy()).normalized()
        self._armed = False
        self._paused = False
        self._halt_reason = ""
        self._objective = ""
        self._armed_at: float | None = None
        self._last_reprompt_at: float | None = None
        self._arm_epoch = 0
        self._reprompt_count = 0
        self._consecutive_no_progress = 0
        self._consecutive_failures = 0
        self._last_digest = ""

    @property
    def policy(self) -> RePromptPolicy:
        return self._policy

    @property
    def arm_epoch(self) -> int:
        return self._arm_epoch

    def arm(
        self,
        objective: str = "",
        *,
        max_reprompts: int | None = None,
        mode: str | None = None,
        now: float | None = None,
    ) -> None:
        policy = self._policy
        if max_reprompts is not None or mode is not None:
            policy = RePromptPolicy(
                max_reprompts=policy.max_reprompts if max_reprompts is None else max_reprompts,
                max_wall_seconds=policy.max_wall_seconds,
                cooldown_seconds=policy.cooldown_seconds,
                max_consecutive_no_progress=policy.max_consecutive_no_progress,
                max_consecutive_failures=policy.max_consecutive_failures,
                mode=policy.mode if mode is None else mode,
            ).normalized()
        self._policy = policy
        self._arm_epoch += 1
        self._objective = sanitize_wakeup_prompt(objective, max_chars=MAX_OBJECTIVE_CHARS)
        self._armed = policy.mode != "off"
        self._paused = False
        self._halt_reason = ""
        self._armed_at = _safe_finite_float(now)
        self._last_reprompt_at = None
        self._reprompt_count = 0
        self._consecutive_no_progress = 0
        self._consecutive_failures = 0
        self._last_digest = ""

    def pause(self, reason: str = "paused") -> None:
        self._paused = True
        self._halt_reason = sanitize_summary(reason, max_chars=64) or "paused"

    def resume(self, *, now: float | None = None) -> None:
        if self._policy.mode == "off":
            return
        self._paused = False
        self._halt_reason = ""
        self._consecutive_failures = 0
        self._consecutive_no_progress = 0
        if self._armed_at is None:
            self._armed_at = _safe_finite_float(now)

    def cancel(self) -> None:
        self._armed = False
        self._paused = False
        self._halt_reason = ""
        self._objective = ""
        self._armed_at = None
        self._last_reprompt_at = None
        self._reprompt_count = 0
        self._consecutive_no_progress = 0
        self._consecutive_failures = 0
        self._last_digest = ""

    def evaluate_turn_end(
        self,
        snapshot: ProgressSnapshot,
        *,
        outcome: str = "ok",
        now: float | None = None,
        next_prompt: str = "",
    ) -> RePromptDecision:
        digest = snapshot.digest()
        if not self._armed or self._policy.mode == "off":
            return RePromptDecision(False, reason="disarmed", reprompt_count=self._reprompt_count, progress_digest=digest)
        if self._paused:
            return RePromptDecision(
                False,
                reason="paused",
                halt_reason=self._halt_reason,
                reprompt_count=self._reprompt_count,
                progress_digest=digest,
            )
        if snapshot.awaiting_human:
            return RePromptDecision(False, reason="awaiting_human", reprompt_count=self._reprompt_count, progress_digest=digest)

        has_work = bool(
            snapshot.active_goal.strip()
            or (not isinstance(snapshot.open_task_count, bool) and snapshot.open_task_count > 0)
            or self._objective
        )
        if not has_work:
            return RePromptDecision(False, reason="no_open_work", reprompt_count=self._reprompt_count, progress_digest=digest)

        norm_outcome = str(outcome or "ok").strip().lower()
        if norm_outcome in ("error", "fail", "failed"):
            self._consecutive_failures += 1
        else:
            self._consecutive_failures = 0

        if self._consecutive_failures >= self._policy.max_consecutive_failures:
            self._paused = True
            self._halt_reason = "repeated_failure_ceiling"
            return RePromptDecision(
                False,
                reason="halted",
                halt_reason=self._halt_reason,
                reprompt_count=self._reprompt_count,
                progress_digest=digest,
            )

        now_val = _safe_finite_float(now)
        if self._armed_at is None and now_val is not None:
            self._armed_at = now_val
        if self._armed_at is not None and now_val is not None:
            elapsed = max(0.0, now_val - self._armed_at)
            if elapsed >= self._policy.max_wall_seconds:
                self._paused = True
                self._halt_reason = "max_wall_seconds_ceiling"
                return RePromptDecision(
                    False,
                    reason="halted",
                    halt_reason=self._halt_reason,
                    reprompt_count=self._reprompt_count,
                    progress_digest=digest,
                )

        if self._reprompt_count >= self._policy.max_reprompts:
            self._paused = True
            self._halt_reason = "max_reprompts_ceiling"
            return RePromptDecision(
                False,
                reason="halted",
                halt_reason=self._halt_reason,
                reprompt_count=self._reprompt_count,
                progress_digest=digest,
            )

        if self._last_reprompt_at is not None and now_val is not None:
            since_last = max(0.0, now_val - self._last_reprompt_at)
            if since_last < self._policy.cooldown_seconds:
                return RePromptDecision(
                    False,
                    reason="cooldown",
                    reprompt_count=self._reprompt_count,
                    progress_digest=digest,
                )

        if self._last_digest and digest == self._last_digest:
            self._consecutive_no_progress += 1
            if self._consecutive_no_progress >= self._policy.max_consecutive_no_progress:
                self._paused = True
                self._halt_reason = "no_progress_ceiling"
                return RePromptDecision(
                    False,
                    reason="halted",
                    halt_reason=self._halt_reason,
                    reprompt_count=self._reprompt_count,
                    progress_digest=digest,
                )
        else:
            self._consecutive_no_progress = 0

        raw_prompt = (
            next_prompt
            or (f"Continue toward objective: {self._objective}" if self._objective else "")
            or (f"Continue active goal: {snapshot.active_goal}" if snapshot.active_goal.strip() else "")
            or "Continue the remaining open task(s) and verify your progress."
        )
        safe_prompt = sanitize_wakeup_prompt(raw_prompt)
        if not safe_prompt:
            return RePromptDecision(False, reason="unsafe_prompt", reprompt_count=self._reprompt_count, progress_digest=digest)

        self._reprompt_count += 1
        self._last_digest = digest
        self._last_reprompt_at = now_val
        return RePromptDecision(
            True,
            prompt=safe_prompt,
            reason="reprompt_armed",
            reprompt_count=self._reprompt_count,
            progress_digest=digest,
        )

    def status_dict(self, *, now: float | None = None) -> dict[str, object]:
        now_val = _safe_finite_float(now)
        elapsed = (
            round(max(0.0, now_val - self._armed_at), 2)
            if (self._armed_at is not None and now_val is not None)
            else 0.0
        )
        return {
            "armed": self._armed,
            "paused": self._paused,
            "arm_epoch": self._arm_epoch,
            "mode": self._policy.mode,
            "objective": self._objective,
            "reprompt_count": self._reprompt_count,
            "max_reprompts": self._policy.max_reprompts,
            "elapsed_seconds": elapsed,
            "max_wall_seconds": self._policy.max_wall_seconds,
            "cooldown_seconds": self._policy.cooldown_seconds,
            "consecutive_no_progress": self._consecutive_no_progress,
            "max_consecutive_no_progress": self._policy.max_consecutive_no_progress,
            "consecutive_failures": self._consecutive_failures,
            "max_consecutive_failures": self._policy.max_consecutive_failures,
            "halt_reason": self._halt_reason,
        }


@dataclass(frozen=True)
class WaitWatchSpec:
    """Immutable spec for one async-wait watch (``ci``, ``task``, ``file``, ``timer``)."""

    watch_id: str
    kind: str
    resume_prompt: str
    armed_at: float
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    timeout_seconds: float = DEFAULT_WATCH_TIMEOUT_SECONDS
    repo: str = ""
    branch: str = ""
    head_sha: str = ""
    allow_empty: bool = False
    empty_grace_polls: int = DEFAULT_EMPTY_GRACE_POLLS
    task_id: str = ""
    relpath: str = ""
    min_bytes: int = 1
    settle_polls: int = DEFAULT_FILE_SETTLE_POLLS
    delay_seconds: float = 0.0
    subgoal_id: str = ""

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "watch_id": self.watch_id,
            "kind": self.kind,
            "resume_prompt": sanitize_wakeup_prompt(self.resume_prompt),
            "armed_at": round(float(self.armed_at), 3),
            "poll_interval_seconds": round(float(self.poll_interval_seconds), 3),
            "timeout_seconds": round(float(self.timeout_seconds), 3),
        }
        if self.kind == "ci":
            payload["repo"] = self.repo
            payload["branch"] = self.branch
            if self.head_sha:
                payload["head_sha"] = self.head_sha
        elif self.kind == "task":
            payload["task_id"] = self.task_id
        elif self.kind == "file":
            payload["relpath"] = sanitize_summary(self.relpath, max_chars=240)
            payload["min_bytes"] = int(self.min_bytes)
            payload["settle_polls"] = int(self.settle_polls)
        elif self.kind == "timer":
            payload["delay_seconds"] = round(float(self.delay_seconds), 3)
        if self.subgoal_id:
            payload["subgoal_id"] = self.subgoal_id
        return payload


@dataclass(frozen=True)
class WakeupMessage:
    """One redacted wakeup event ready for the REPL idle composer or loop steer."""

    wakeup_id: str
    kind: str
    watch_id: str
    event: str
    prompt: str
    summary: str
    created_at: float
    triage: Mapping[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "wakeup_id": self.wakeup_id,
            "kind": self.kind,
            "watch_id": self.watch_id,
            "event": self.event,
            "prompt": self.prompt,
            "summary": self.summary,
            "created_at": round(float(self.created_at), 3),
        }
        if self.triage is not None:
            payload["triage"] = dict(self.triage)
        return payload


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_EMPTY_GRACE_POLLS",
    "DEFAULT_FILE_SETTLE_POLLS",
    "DEFAULT_MAX_FAILURES",
    "DEFAULT_MAX_NO_PROGRESS",
    "DEFAULT_MAX_REPROMPTS",
    "DEFAULT_MAX_WALL_SECONDS",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_WATCH_TIMEOUT_SECONDS",
    "MAX_ACTIVE_WATCHES",
    "MAX_REPROMPTS_CAP",
    "MAX_TIMER_DELAY_SECONDS",
    "MIN_REPROMPTS_CAP",
    "MIN_TIMER_DELAY_SECONDS",
    "TERMINAL_TASK_STATES",
    "VALID_MODES",
    "VALID_WATCH_KINDS",
    "ProgressSnapshot",
    "RePromptDecision",
    "RePromptPolicy",
    "RePromptTracker",
    "WaitWatchSpec",
    "WakeupMessage",
    "evaluate_ci_runs_json",
    "is_valid_gh_repo",
    "is_valid_git_branch",
    "is_valid_hex_sha",
    "is_valid_relpath",
    "is_valid_task_id",
    "sanitize_summary",
    "sanitize_wakeup_prompt",
]
