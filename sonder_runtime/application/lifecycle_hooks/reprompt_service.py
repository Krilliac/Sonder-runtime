"""Thread-safe RePrompt continuation and async-wait wakeup service.

Built directly on :class:`LifecycleHookRegistry` so turn lifecycle events
(``turn.completed``, ``turn.stopped``, ``turn.failed``, ``turn.cancelled``,
``turn.interrupted``) drive continuation and wakeup delivery through one
canonical hook seam.

Delivers wakeups via a two-phase peek/commit mailbox:
* :meth:`peek_idle_wakeup` returns the oldest pending wakeup without removing
  it from the queue (marking it in-flight).
* :meth:`ack_wakeup` commits and removes it once accepted for execution
  (at-most-once per ``wakeup_id`` / ``watch_id``).
* :meth:`release_wakeup` un-pins it if the human typed or interrupted instead,
  preserving external watch results.
"""
from __future__ import annotations

import logging
import math
import os
import stat
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sonder_runtime.application.loop_steering import SteeringCommand
from sonder_runtime.domain.reprompt_wakeup import (
    DEFAULT_EMPTY_GRACE_POLLS,
    DEFAULT_FILE_SETTLE_POLLS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_WATCH_TIMEOUT_SECONDS,
    MAX_ACTIVE_WATCHES,
    MAX_TIMER_DELAY_SECONDS,
    MIN_TIMER_DELAY_SECONDS,
    TERMINAL_TASK_STATES,
    ProgressSnapshot,
    RePromptDecision,
    RePromptPolicy,
    RePromptTracker,
    WaitWatchSpec,
    WakeupMessage,
    evaluate_ci_runs_json,
    is_valid_gh_repo,
    is_valid_git_branch,
    is_valid_hex_sha,
    is_valid_relpath,
    is_valid_task_id,
    sanitize_summary,
    sanitize_wakeup_prompt,
)

from .registry import LifecycleHookRegistry

_MAX_MAILBOX = 64
_MAX_SEEN_WAKEUPS = 1024
logger = logging.getLogger(__name__)


@dataclass
class _WatchState:
    spec: WaitWatchSpec
    empty_seen_polls: int = 0
    last_file_sig: tuple[int, int] | None = None
    stable_polls: int = 0
    last_poll_at: float = 0.0
    poll_count: int = 0


def _default_redactor(text: str) -> str:
    return text


def _require_finite_float(name: str, value: object, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")  # noqa: TRY004 - explicit ValueError contract
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(parsed) or not (low <= parsed <= high):
        raise ValueError(f"{name} must be finite and between {low} and {high}")
    return parsed


def _require_int_range(name: str, value: object, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")  # noqa: TRY004 - explicit ValueError contract
    if not (low <= value <= high):
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _probe_confined_file(
    workspace_root: Path,
    relpath: str,
) -> tuple[bool, tuple[int, int] | None, str]:
    """Stat a workspace-confined regular file safely (containment barrier first)."""
    if not is_valid_relpath(relpath):
        return False, None, "invalid relative path"
    try:
        ws_real = os.path.normcase(os.path.realpath(str(workspace_root)))
        ws_prefix = ws_real if ws_real.endswith(os.sep) else ws_real + os.sep
        target_real = os.path.normcase(os.path.realpath(os.path.join(ws_real, relpath)))
    except OSError:
        return False, None, "unresolvable"
    if not target_real.startswith(ws_prefix):
        return False, None, "path escapes workspace"
    if hasattr(os.path, "isjunction") and os.path.isjunction(target_real):
        return False, None, "junction refused"

    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(target_real, flags)
    except FileNotFoundError:
        return False, None, "missing"
    except OSError:
        return False, None, "open_failed"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, None, "not_regular_file"
        return True, (int(st.st_size), int(st.st_mtime_ns)), ""
    except OSError:
        return False, None, "stat_failed"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class RePromptWakeupService:
    """Coordinates autonomous RePrompt continuation and async-wait wakeups."""

    def __init__(
        self,
        *,
        hooks: LifecycleHookRegistry | None = None,
        policy: RePromptPolicy | None = None,
        workspace_root: Path | str | None = None,
        ci_runner: Callable[[str, str, int], str] | None = None,
        task_status_lookup: Callable[[str], str | None] | None = None,
        progress_provider: Callable[[], ProgressSnapshot] | None = None,
        redactor: Callable[[str], str] | None = None,
        clock: Callable[[], float] | None = None,
        watcher_interval_seconds: float = 0.25,
        auto_start_watcher: bool = False,
    ) -> None:
        self._watcher_interval = _require_finite_float(
            "watcher_interval_seconds",
            watcher_interval_seconds,
            low=0.05,
            high=60.0,
        )
        self._hooks = hooks if hooks is not None else LifecycleHookRegistry()
        self._tracker = RePromptTracker(policy=policy)
        self._workspace_root = Path(workspace_root) if workspace_root is not None else None
        self._ci_runner = ci_runner
        self._task_status_lookup = task_status_lookup
        self._progress_provider = progress_provider
        self._redactor = redactor if redactor is not None else _default_redactor
        self._clock = clock if clock is not None else time.time
        self._auto_start_watcher = bool(auto_start_watcher)

        self._lock = threading.RLock()
        self._watches: dict[str, _WatchState] = {}
        self._polling_watch_ids: set[str] = set()
        self._mailbox: deque[WakeupMessage] = deque()
        self._seen_wakeup_ids: OrderedDict[str, None] = OrderedDict()
        self._inflight_wakeup_id: str | None = None
        self._steer_seq = 0
        self._bound_facade: Any | None = None
        self._bound_turn_id: str | None = None

        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._hook_prefix = f"reprompt_{uuid.uuid4().hex[:8]}"
        self._register_hooks()

    @property
    def hooks(self) -> LifecycleHookRegistry:
        return self._hooks

    def set_workspace_root(self, path: Path | str | None) -> None:
        with self._lock:
            self._workspace_root = Path(path) if path else None

    def get_workspace_root(self) -> Path | None:
        with self._lock:
            return self._workspace_root

    def _now(self, override: float | None = None) -> float:
        raw = self._clock() if override is None else override
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError("clock timestamp must be a finite number")  # noqa: TRY004 - explicit ValueError contract
        try:
            val = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("clock timestamp must be a finite number") from exc
        if not math.isfinite(val):
            raise ValueError("clock timestamp must be finite")
        return val

    def _scrub(self, text: str) -> str:
        return sanitize_summary(self._redactor(text), max_chars=500)

    def _scrub_prompt(self, text: str) -> str:
        return sanitize_wakeup_prompt(self._redactor(text))

    def _register_hooks(self) -> None:
        self._hooks.register(
            f"{self._hook_prefix}.completed",
            "turn.completed",
            self._on_turn_end,
            priority=50,
        )
        self._hooks.register(
            f"{self._hook_prefix}.stopped",
            "turn.stopped",
            self._on_turn_end,
            priority=50,
        )
        self._hooks.register(
            f"{self._hook_prefix}.failed",
            "turn.failed",
            self._on_turn_end,
            priority=50,
        )
        self._hooks.register(
            f"{self._hook_prefix}.cancelled",
            "turn.cancelled",
            self._on_turn_cancelled,
            priority=50,
        )
        self._hooks.register(
            f"{self._hook_prefix}.interrupted",
            "turn.interrupted",
            self._on_turn_cancelled,
            priority=50,
        )

    def _on_turn_cancelled(self, _event: str, _payload: Mapping[str, Any]) -> None:
        self.pause("interrupted")

    def _on_turn_end(self, event: str, payload: Mapping[str, Any]) -> None:
        outcome = "error" if event == "turn.failed" else str(payload.get("outcome") or "ok")
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, ProgressSnapshot):
            if self._progress_provider is not None:
                snapshot = self._progress_provider()
            else:
                snapshot = ProgressSnapshot()
        self.on_turn_end(snapshot, outcome=outcome)

    def bind_loop_facade(self, facade: Any | None, turn_id: str | None) -> None:
        with self._lock:
            self._bound_facade = facade
            self._bound_turn_id = turn_id

    # -- RePrompt controls ---------------------------------------------------

    def arm(
        self,
        objective: str = "",
        *,
        max_reprompts: int | None = None,
        mode: str | None = None,
        now: float | None = None,
    ) -> dict[str, object]:
        ts = self._now(now)
        safe_objective = self._scrub_prompt(objective) if objective else ""
        with self._lock:
            self._tracker.arm(
                safe_objective,
                max_reprompts=max_reprompts,
                mode=mode,
                now=ts,
            )
            return self._tracker.status_dict(now=ts)

    def pause(self, reason: str = "paused") -> dict[str, object]:
        with self._lock:
            self._tracker.pause(self._scrub(reason))
            return self._tracker.status_dict(now=self._now())

    def resume(self, *, now: float | None = None) -> dict[str, object]:
        ts = self._now(now)
        with self._lock:
            self._tracker.resume(now=ts)
            return self._tracker.status_dict(now=ts)

    def cancel(self) -> dict[str, object]:
        with self._lock:
            self._tracker.cancel()
            return self._tracker.status_dict(now=self._now())

    def reprompt_status(self, *, now: float | None = None) -> dict[str, object]:
        ts = self._now(now)
        with self._lock:
            return self._tracker.status_dict(now=ts)

    def on_turn_end(
        self,
        snapshot: ProgressSnapshot,
        *,
        outcome: str = "ok",
        now: float | None = None,
        next_prompt: str = "",
    ) -> RePromptDecision:
        ts = self._now(now)
        projected: tuple[Any, str, WakeupMessage] | None = None
        with self._lock:
            decision = self._tracker.evaluate_turn_end(
                snapshot,
                outcome=outcome,
                now=ts,
                next_prompt=next_prompt,
            )
            if decision.should_reprompt and decision.prompt:
                epoch = self._tracker.arm_epoch
                msg = WakeupMessage(
                    wakeup_id=f"rp-e{epoch}-n{decision.reprompt_count}-{decision.progress_digest}",
                    kind="reprompt",
                    watch_id="",
                    event="reprompt.armed",
                    prompt=self._scrub_prompt(decision.prompt),
                    summary=sanitize_summary(
                        f"reprompt {decision.reprompt_count}/{self._tracker.policy.max_reprompts}"
                    ),
                    created_at=ts,
                )
                if self._enqueue_locked(msg) and self._bound_facade is not None and self._bound_turn_id:
                    projected = (self._bound_facade, self._bound_turn_id, msg)
        if projected is not None:
            self._project_steering(projected[0], projected[1], projected[2])
        return decision

    # -- Watch registration --------------------------------------------------

    def _new_watch_id(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:8]}"

    def _ensure_capacity_locked(self) -> None:
        if len(self._watches) >= MAX_ACTIVE_WATCHES:
            raise ValueError(f"active watch limit reached ({MAX_ACTIVE_WATCHES})")

    def _maybe_start_watcher(self) -> None:
        if self._auto_start_watcher:
            self.start_watcher()

    def add_ci_watch(
        self,
        *,
        repo: str,
        branch: str,
        head_sha: str = "",
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        timeout_seconds: float = DEFAULT_WATCH_TIMEOUT_SECONDS,
        allow_empty: bool = False,
        empty_grace_polls: int = DEFAULT_EMPTY_GRACE_POLLS,
        resume_prompt: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        if not is_valid_gh_repo(repo):
            raise ValueError("invalid GitHub repo (expected owner/name)")
        if not is_valid_git_branch(branch):
            raise ValueError("invalid git branch name")
        if not is_valid_hex_sha(head_sha):
            raise ValueError("invalid head_sha (expected 7..40 hex chars)")
        interval = _require_finite_float("poll_interval_seconds", poll_interval_seconds, low=1.0, high=300.0)
        timeout = _require_finite_float("timeout_seconds", timeout_seconds, low=1.0, high=86_400.0)
        grace = _require_int_range("empty_grace_polls", empty_grace_polls, low=1, high=100)
        ts = self._now(now)
        prompt = self._scrub_prompt(
            resume_prompt or f"Inspect finished CI checks for {repo} on {branch}."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("ci"),
            kind="ci",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=interval,
            timeout_seconds=timeout,
            repo=repo,
            branch=branch,
            head_sha=head_sha.lower(),
            allow_empty=bool(allow_empty),
            empty_grace_polls=grace,
        )
        with self._lock:
            self._ensure_capacity_locked()
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def add_task_watch(
        self,
        task_id: str,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        timeout_seconds: float = DEFAULT_WATCH_TIMEOUT_SECONDS,
        resume_prompt: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        if not is_valid_task_id(task_id):
            raise ValueError("invalid task_id")
        interval = _require_finite_float("poll_interval_seconds", poll_interval_seconds, low=0.5, high=300.0)
        timeout = _require_finite_float("timeout_seconds", timeout_seconds, low=1.0, high=86_400.0)
        ts = self._now(now)
        prompt = self._scrub_prompt(
            resume_prompt or f"Inspect terminal status for task {task_id}."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("task"),
            kind="task",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=interval,
            timeout_seconds=timeout,
            task_id=task_id,
        )
        with self._lock:
            self._ensure_capacity_locked()
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def add_file_watch(
        self,
        relpath: str,
        *,
        min_bytes: int = 1,
        settle_polls: int = DEFAULT_FILE_SETTLE_POLLS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        timeout_seconds: float = DEFAULT_WATCH_TIMEOUT_SECONDS,
        resume_prompt: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        with self._lock:
            if self._workspace_root is None:
                raise ValueError("workspace_root is required for file watches")
        if not is_valid_relpath(relpath):
            raise ValueError("invalid workspace-relative file path")
        min_b = _require_int_range("min_bytes", min_bytes, low=0, high=10_000_000_000)
        settle = _require_int_range("settle_polls", settle_polls, low=1, high=10)
        interval = _require_finite_float("poll_interval_seconds", poll_interval_seconds, low=0.5, high=300.0)
        timeout = _require_finite_float("timeout_seconds", timeout_seconds, low=1.0, high=86_400.0)
        ts = self._now(now)
        clean_rel = relpath.strip().replace("\\", "/")
        prompt = self._scrub_prompt(
            resume_prompt or f"Inspect settled output file {clean_rel}."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("file"),
            kind="file",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=interval,
            timeout_seconds=timeout,
            relpath=clean_rel,
            min_bytes=min_b,
            settle_polls=settle,
        )
        with self._lock:
            self._ensure_capacity_locked()
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def add_timer_watch(
        self,
        delay_seconds: float,
        *,
        timeout_seconds: float | None = None,
        resume_prompt: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        delay = _require_finite_float(
            "delay_seconds",
            delay_seconds,
            low=MIN_TIMER_DELAY_SECONDS,
            high=MAX_TIMER_DELAY_SECONDS,
        )
        effective_timeout = (
            _require_finite_float("timeout_seconds", timeout_seconds, low=1.0, high=MAX_TIMER_DELAY_SECONDS)
            if timeout_seconds is not None
            else max(delay + 10.0, DEFAULT_WATCH_TIMEOUT_SECONDS)
        )
        ts = self._now(now)
        prompt = self._scrub_prompt(
            resume_prompt or "Scheduled timer fired; resume pending verification."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("timer"),
            kind="timer",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=1.0,
            timeout_seconds=effective_timeout,
            delay_seconds=delay,
        )
        with self._lock:
            self._ensure_capacity_locked()
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def cancel_watch(self, watch_id: str) -> int:
        with self._lock:
            if watch_id == "all":
                count = len(self._watches)
                self._watches.clear()
                return count
            return 1 if self._watches.pop(watch_id, None) is not None else 0

    def list_watches(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(state.spec.as_dict() for state in self._watches.values())

    # -- Evaluation & Two-Phase Mailbox --------------------------------------

    def _enqueue_locked(self, msg: WakeupMessage) -> bool:
        if msg.wakeup_id in self._seen_wakeup_ids:
            return False
        if len(self._mailbox) >= _MAX_MAILBOX:
            return False
        self._seen_wakeup_ids[msg.wakeup_id] = None
        while len(self._seen_wakeup_ids) > _MAX_SEEN_WAKEUPS:
            self._seen_wakeup_ids.popitem(last=False)
        self._mailbox.append(msg)
        return True

    def _project_steering(self, facade: Any, turn_id: str, msg: WakeupMessage) -> None:
        try:
            with self._lock:
                self._steer_seq += 1
                seq = self._steer_seq
            cmd = SteeringCommand.follow_up(msg.wakeup_id, seq, msg.prompt)
            facade.steer(cmd, turn_id=turn_id)
        except Exception as exc:  # noqa: BLE001 - steering projection must never abort wakeup enqueue
            logger.debug("reprompt steering projection skipped: %s", type(exc).__name__)

    def tick(self, *, now: float | None = None) -> tuple[WakeupMessage, ...]:
        """Deterministically evaluate due watches with lock-free external probes."""
        ts = self._now(now)
        emitted: list[WakeupMessage] = []
        to_steer: list[tuple[Any, str, WakeupMessage]] = []
        due_probes: list[tuple[str, WaitWatchSpec, int, Path | None]] = []

        with self._lock:
            ci_runner = self._ci_runner
            task_lookup = self._task_status_lookup
            ws_root = self._workspace_root
            for watch_id in list(self._watches):
                state = self._watches.get(watch_id)
                if state is None or watch_id in self._polling_watch_ids:
                    continue
                spec = state.spec
                deadline = spec.armed_at + spec.timeout_seconds
                if ts >= deadline:
                    self._watches.pop(watch_id, None)
                    msg = WakeupMessage(
                        wakeup_id=f"expired:{spec.watch_id}",
                        kind=spec.kind,
                        watch_id=spec.watch_id,
                        event="wait.expired",
                        prompt=self._scrub_prompt(
                            f"Watch {spec.watch_id} ({spec.kind}) timed out: {spec.resume_prompt}"
                        ),
                        summary=self._scrub(f"{spec.kind} watch {spec.watch_id} expired"),
                        created_at=ts,
                    )
                    if self._enqueue_locked(msg):
                        emitted.append(msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                if spec.kind == "timer":
                    if ts >= spec.armed_at + spec.delay_seconds:
                        self._watches.pop(watch_id, None)
                        msg = WakeupMessage(
                            wakeup_id=f"sat:{spec.watch_id}",
                            kind="timer",
                            watch_id=spec.watch_id,
                            event="wait.satisfied",
                            prompt=self._scrub_prompt(spec.resume_prompt),
                            summary=self._scrub(f"timer fired after {spec.delay_seconds:.1f}s"),
                            created_at=ts,
                        )
                        if self._enqueue_locked(msg):
                            emitted.append(msg)
                            if self._bound_facade is not None and self._bound_turn_id:
                                to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                # Respect poll_interval_seconds for external probes.
                if state.poll_count > 0 and (ts - state.last_poll_at) < spec.poll_interval_seconds:
                    continue

                self._polling_watch_ids.add(watch_id)
                due_probes.append((watch_id, spec, state.empty_seen_polls, ws_root))

        # Run external probes strictly OUTSIDE self._lock.
        probe_results: list[tuple[str, str, object]] = []
        for watch_id, spec, empty_seen, probe_ws in due_probes:
            try:
                if spec.kind == "ci":
                    if ci_runner is None:
                        probe_results.append((watch_id, "skip", None))
                        continue
                    try:
                        raw_json = ci_runner(spec.repo, spec.branch, 10)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("ci watch poll failed: %s", type(exc).__name__)
                        probe_results.append((watch_id, "error", None))
                        continue
                    verdict, summary, counts = evaluate_ci_runs_json(
                        raw_json,
                        head_sha=spec.head_sha,
                        empty_seen_polls=empty_seen + 1,
                        allow_empty=spec.allow_empty,
                        empty_grace_polls=spec.empty_grace_polls,
                    )
                    probe_results.append((watch_id, "ci", (verdict, summary, counts)))
                elif spec.kind == "task":
                    if task_lookup is None:
                        probe_results.append((watch_id, "skip", None))
                        continue
                    try:
                        status = task_lookup(spec.task_id)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("task watch poll failed: %s", type(exc).__name__)
                        probe_results.append((watch_id, "error", None))
                        continue
                    probe_results.append((watch_id, "task", status))
                elif spec.kind == "file":
                    if probe_ws is None:
                        probe_results.append((watch_id, "skip", None))
                        continue
                    probe_results.append((watch_id, "file", _probe_confined_file(probe_ws, spec.relpath)))
            except Exception as exc:  # noqa: BLE001
                logger.debug("watch probe error: %s", type(exc).__name__)
                probe_results.append((watch_id, "error", None))

        # Re-acquire lock to commit probe outcomes atomically.
        with self._lock:
            for watch_id, kind, result in probe_results:
                self._polling_watch_ids.discard(watch_id)
                state = self._watches.get(watch_id)
                if state is None:
                    continue  # cancelled while probing
                state.last_poll_at = ts
                state.poll_count += 1
                spec = state.spec
                pending_msg: WakeupMessage | None = None

                if kind == "ci" and isinstance(result, tuple):
                    verdict, summary, counts = result
                    if isinstance(counts, Mapping) and counts.get("total", 0) == 0:
                        state.empty_seen_polls += 1
                    if verdict == "satisfied":
                        pending_msg = WakeupMessage(
                            wakeup_id=f"sat:{spec.watch_id}",
                            kind="ci",
                            watch_id=spec.watch_id,
                            event="wait.satisfied",
                            prompt=self._scrub_prompt(f"{spec.resume_prompt} ({summary})"),
                            summary=self._scrub(str(summary)),
                            created_at=ts,
                        )
                elif kind == "task":
                    norm = str(result or "").strip().lower()
                    if norm in TERMINAL_TASK_STATES:
                        summary = f"task {spec.task_id} reached {norm}"
                        pending_msg = WakeupMessage(
                            wakeup_id=f"sat:{spec.watch_id}",
                            kind="task",
                            watch_id=spec.watch_id,
                            event="wait.satisfied",
                            prompt=self._scrub_prompt(f"{spec.resume_prompt} ({summary})"),
                            summary=self._scrub(summary),
                            created_at=ts,
                        )
                elif kind == "file" and isinstance(result, tuple):
                    ok, sig, _reason = result
                    if not ok or sig is None:
                        state.last_file_sig = None
                        state.stable_polls = 0
                    else:
                        size, mtime_ns = sig
                        if size < spec.min_bytes:
                            state.last_file_sig = None
                            state.stable_polls = 0
                        else:
                            if state.last_file_sig == (size, mtime_ns):
                                state.stable_polls += 1
                            else:
                                state.last_file_sig = (size, mtime_ns)
                                state.stable_polls = 1
                            if state.stable_polls >= spec.settle_polls:
                                summary = f"file settled: {spec.relpath} ({size} bytes)"
                                pending_msg = WakeupMessage(
                                    wakeup_id=f"sat:{spec.watch_id}",
                                    kind="file",
                                    watch_id=spec.watch_id,
                                    event="wait.satisfied",
                                    prompt=self._scrub_prompt(f"{spec.resume_prompt} ({summary})"),
                                    summary=self._scrub(summary),
                                    created_at=ts,
                                )

                if pending_msg is not None:
                    self._watches.pop(watch_id, None)
                    if self._enqueue_locked(pending_msg):
                        emitted.append(pending_msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, pending_msg))

        # Project steering and dispatch lifecycle hooks strictly OUTSIDE self._lock.
        for facade, turn_id, msg in to_steer:
            self._project_steering(facade, turn_id, msg)
        for msg in emitted:
            self._hooks.dispatch(msg.event, msg.as_dict())
        return tuple(emitted)

    def enqueue_wakeup(self, msg: WakeupMessage) -> bool:
        with self._lock:
            return self._enqueue_locked(msg)

    def peek_idle_wakeup(self) -> WakeupMessage | None:
        with self._lock:
            if not self._mailbox:
                return None
            head = self._mailbox[0]
            self._inflight_wakeup_id = head.wakeup_id
            return head

    def ack_wakeup(self, wakeup_id: str) -> bool:
        with self._lock:
            if not self._mailbox:
                return False
            if self._mailbox[0].wakeup_id != wakeup_id:
                return False
            self._mailbox.popleft()
            if self._inflight_wakeup_id == wakeup_id:
                self._inflight_wakeup_id = None
            return True

    def release_wakeup(self, wakeup_id: str) -> None:
        with self._lock:
            if self._inflight_wakeup_id == wakeup_id:
                self._inflight_wakeup_id = None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._mailbox)

    # -- Optional daemon watcher thread --------------------------------------

    def start_watcher(self) -> None:
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._stop_event.clear()

            def _loop() -> None:
                while not self._stop_event.is_set():
                    with self._lock:
                        has_watches = bool(self._watches)
                    if has_watches:
                        self.tick()
                    self._stop_event.wait(self._watcher_interval)

            thread = threading.Thread(
                target=_loop,
                name="sonder-reprompt-watcher",
                daemon=True,
            )
            self._watcher_thread = thread
            thread.start()

    def close(self) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._watcher_thread
            self._watcher_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        for suffix in ("completed", "stopped", "failed", "cancelled", "interrupted"):
            self._hooks.unregister(f"{self._hook_prefix}.{suffix}")


__all__ = ["RePromptWakeupService"]
