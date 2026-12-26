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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sonder_runtime.application.loop_steering import SteeringCommand
from sonder_runtime.domain.ctw_next_prompt import state_id
from sonder_runtime.domain.factored_ctw_planner import (
    FRONTIERS,
    P4ConformalCtwPlanner,
    Signal,
    forecast_summary,
    infer_frontier_kind,
    signal_for,
)
from sonder_runtime.domain.implicit_wait_detector import (
    AutoWakeLedger,
    Controls as ImplicitControls,
    ImplicitInFlightWaitDetector,
    Target as ImplicitTarget,
    Turn as ImplicitTurn,
)
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.domain.reprompt_bayes_dag import (
    History as CiBayesHistory,
)
from sonder_runtime.domain.reprompt_bayes_dag import (
    SubgoalDag,
    classify,
    parse_matrix,
)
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
_SUCCESS_TASK_STATES = frozenset({"completed", "done", "succeeded"})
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


def _normalize_win_final_path(path_str: str) -> str:
    """Strip Windows extended-length prefixes (``\\\\?\\`` / ``\\\\?\\UNC\\``)."""
    if path_str[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _opened_fd_final_path(fd: int) -> tuple[str | None, bool, str]:
    """Verify the opened descriptor itself is a non-reparse regular file and return its final path."""
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes
            import msvcrt

            get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
            win_dll = getattr(ctypes, "WinDLL", None)
            if not callable(get_osfhandle) or not callable(win_dll):
                return None, False, "win32_api_unavailable"
            handle = int(get_osfhandle(fd))
            if handle in (-1, 0):
                return None, False, "invalid_handle"

            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", ctypes.wintypes.DWORD),
                    ("dwHighDateTime", ctypes.wintypes.DWORD),
                ]

            class _ByHandleFileInfo(ctypes.Structure):
                _fields_ = [
                    ("dwFileAttributes", ctypes.wintypes.DWORD),
                    ("ftCreationTime", _FileTime),
                    ("ftLastAccessTime", _FileTime),
                    ("ftLastWriteTime", _FileTime),
                    ("dwVolumeSerialNumber", ctypes.wintypes.DWORD),
                    ("nFileSizeHigh", ctypes.wintypes.DWORD),
                    ("nFileSizeLow", ctypes.wintypes.DWORD),
                    ("nNumberOfLinks", ctypes.wintypes.DWORD),
                    ("nFileIndexHigh", ctypes.wintypes.DWORD),
                    ("nFileIndexLow", ctypes.wintypes.DWORD),
                ]

            kernel32 = win_dll("kernel32", use_last_error=True)
            kernel32.GetFileInformationByHandle.argtypes = [
                ctypes.wintypes.HANDLE,
                ctypes.POINTER(_ByHandleFileInfo),
            ]
            kernel32.GetFileInformationByHandle.restype = ctypes.wintypes.BOOL
            info = _ByHandleFileInfo()
            if not kernel32.GetFileInformationByHandle(
                ctypes.wintypes.HANDLE(handle), ctypes.byref(info)
            ):
                return None, False, "handle_info_failed"
            reparse_attr = 0x400
            dir_attr = 0x10
            if info.dwFileAttributes & reparse_attr:
                return None, False, "reparse_handle_refused"
            if info.dwFileAttributes & dir_attr:
                return None, False, "directory_handle_refused"

            kernel32.GetFinalPathNameByHandleW.argtypes = [
                ctypes.wintypes.HANDLE,
                ctypes.wintypes.LPWSTR,
                ctypes.wintypes.DWORD,
                ctypes.wintypes.DWORD,
            ]
            kernel32.GetFinalPathNameByHandleW.restype = ctypes.wintypes.DWORD
            cap = 1024
            buf = ctypes.create_unicode_buffer(cap)
            needed = int(
                kernel32.GetFinalPathNameByHandleW(
                    ctypes.wintypes.HANDLE(handle), buf, cap, 0
                )
            )
            if needed == 0:
                return None, False, "final_path_failed"
            if needed >= cap:
                if needed > 32768:
                    return None, False, "final_path_too_long"
                cap = needed + 1
                buf = ctypes.create_unicode_buffer(cap)
                needed = int(
                    kernel32.GetFinalPathNameByHandleW(
                        ctypes.wintypes.HANDLE(handle), buf, cap, 0
                    )
                )
                if needed == 0 or needed >= cap:
                    return None, False, "final_path_failed"
            return _normalize_win_final_path(buf.value), True, ""
        except (OSError, ValueError, ImportError):
            return None, False, "handle_check_error"
    proc_fd = f"/proc/self/fd/{fd}"
    if os.path.exists(proc_fd):
        try:
            return os.path.realpath(proc_fd), True, ""
        except OSError:
            return None, False, "proc_fd_failed"
    return None, True, ""


def _probe_confined_file(
    workspace_root: Path,
    relpath: str,
) -> tuple[bool, tuple[int, int] | None, str]:
    """Stat a workspace-confined regular file safely (containment barrier first)."""
    if not is_valid_relpath(relpath):
        return False, None, "invalid relative path"
    try:
        ws_real = os.path.normcase(
            _normalize_win_final_path(os.path.realpath(str(workspace_root)))
        )
        ws_prefix = ws_real if ws_real.endswith(os.sep) else ws_real + os.sep
        target_real = os.path.normcase(
            _normalize_win_final_path(os.path.realpath(os.path.join(ws_real, relpath)))
        )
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
        final_path, ok, err_reason = _opened_fd_final_path(fd)
        if not ok:
            return False, None, err_reason
        if final_path is not None:
            resolved_handle = os.path.normcase(
                _normalize_win_final_path(os.path.realpath(final_path))
            )
            if not resolved_handle.startswith(ws_prefix):
                return False, None, "opened handle escapes workspace"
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
        planner: P4ConformalCtwPlanner | None = None,
        auto_wake_ledger: AutoWakeLedger | None = None,
        auto_watch_enabled: bool = False,
        auto_watch_receipt_sink: Callable[[str], None] | None = None,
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
        self._mailbox_meta: dict[str, tuple[int, int, int, str, bool, bool]] = {}
        self._seen_wakeup_ids: OrderedDict[str, None] = OrderedDict()
        self._inflight_wakeup_id: str | None = None
        self._root_epoch = 0
        self._dag_epoch = 0
        self._cancel_epoch = 0
        self._steer_seq = 0
        self._bound_facade: Any | None = None
        self._bound_turn_id: str | None = None

        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._hook_prefix = f"reprompt_{uuid.uuid4().hex[:8]}"
        self._dag: SubgoalDag | None = None
        self._ci_history = CiBayesHistory()
        self._planner = planner if planner is not None else P4ConformalCtwPlanner()
        self._planner_context: tuple[Signal, ...] = ()
        self._last_ci_action: str | None = None
        self._last_retry_used: bool = False
        self._repair_active: bool = False
        self._last_flake_probability: float | None = None
        self._auto_wake_ledger = (
            auto_wake_ledger if auto_wake_ledger is not None else AutoWakeLedger()
        )
        self._auto_watch_detector = ImplicitInFlightWaitDetector(self._auto_wake_ledger)
        self._auto_watch_enabled = bool(auto_watch_enabled)
        self._auto_watch_receipt_sink = auto_watch_receipt_sink
        self._auto_watch_ids: set[str] = set()
        self._register_hooks()

    @property
    def hooks(self) -> LifecycleHookRegistry:
        return self._hooks

    def _purge_mailbox_locked(
        self,
        predicate: Callable[[WakeupMessage, tuple[int, int, int, str, bool, bool]], bool],
    ) -> int:
        kept: deque[WakeupMessage] = deque()
        removed = 0
        for msg in self._mailbox:
            meta = self._mailbox_meta.get(
                msg.wakeup_id,
                (self._root_epoch, self._dag_epoch, self._cancel_epoch, "", False, msg.kind == "file"),
            )
            if predicate(msg, meta):
                removed += 1
                self._mailbox_meta.pop(msg.wakeup_id, None)
                if self._inflight_wakeup_id == msg.wakeup_id:
                    self._inflight_wakeup_id = None
            else:
                kept.append(msg)
        self._mailbox = kept
        return removed

    def set_workspace_root(self, path: Path | str | None) -> None:
        with self._lock:
            self._workspace_root = Path(path) if path else None
            self._root_epoch += 1
            stale_ids = [
                wid for wid, state in self._watches.items() if state.spec.kind == "file"
            ]
            for wid in stale_ids:
                self._watches.pop(wid, None)
                self._auto_watch_ids.discard(wid)
                if self._dag is not None:
                    self._dag.release(wid)
            stale_set = set(stale_ids)
            self._purge_mailbox_locked(
                lambda msg, meta: meta[5]
                or msg.kind == "file"
                or (bool(msg.watch_id) and msg.watch_id in stale_set)
            )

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
        decision = self.on_turn_end(snapshot, outcome=outcome)
        implicit_turn = payload.get("implicit_wait_turn")
        if (
            self._auto_watch_enabled
            and not decision.should_reprompt
            and event in ("turn.completed", "turn.stopped")
            and isinstance(implicit_turn, ImplicitTurn)
        ):
            self.evaluate_implicit_wait(implicit_turn)

    def evaluate_implicit_wait(
        self,
        turn: ImplicitTurn,
        *,
        live_controls: Callable[[], ImplicitControls] | None = None,
        emit: Callable[[str], None] | None = None,
    ) -> ImplicitTarget | None:
        """Evaluate an end-of-turn snapshot and arm at most one verified watch."""
        def _live() -> ImplicitControls:
            if live_controls is not None:
                ctrl = live_controls()
            else:
                ctrl = turn.controls
            with self._lock:
                paused = bool(self._tracker.status_dict(now=self._now()).get("paused"))
                has_explicit = any(wid not in self._auto_watch_ids for wid in self._watches)
            return ImplicitControls(
                human_input_required=ctrl.human_input_required,
                typing=ctrl.typing,
                repl_buffer=ctrl.repl_buffer,
                paused=ctrl.paused or paused,
                opt_out=ctrl.opt_out,
                explicit_watch=ctrl.explicit_watch or has_explicit,
            )

        def _register(target: ImplicitTarget) -> bool:
            try:
                if target.kind == "task":
                    spec = self.add_task_watch(target.handle, subgoal_id=target.subgoal_id)
                elif target.kind == "file":
                    with self._lock:
                        ws_root = self._workspace_root
                    if ws_root is None or turn.workspace_root is None:
                        return False
                    if os.path.normcase(os.path.realpath(str(ws_root))) != os.path.normcase(
                        os.path.realpath(str(turn.workspace_root))
                    ):
                        return False
                    spec = self.add_file_watch(target.handle, subgoal_id=target.subgoal_id)
                else:
                    # Exact PR/run watches require a branch+head resolver; fail closed without one.
                    return False
            except (ValueError, TypeError, OSError):
                return False
            with self._lock:
                self._auto_watch_ids.add(spec.watch_id)
            return True

        sink = emit if emit is not None else (self._auto_watch_receipt_sink or (lambda _line: None))
        return self._auto_watch_detector.try_arm(turn, _live, _register, sink)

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
            self._repair_active = False
            self._last_flake_probability = None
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
            self._cancel_epoch += 1
            removed_auto_ids = set(self._auto_watch_ids)
            for wid in tuple(self._auto_watch_ids):
                self._watches.pop(wid, None)
                if self._dag is not None:
                    self._dag.release(wid)
            self._auto_watch_ids.clear()
            self._purge_mailbox_locked(
                lambda msg, meta: msg.kind == "reprompt"
                or meta[4]
                or (bool(msg.watch_id) and msg.watch_id in removed_auto_ids)
            )
            self._planner_context = ()
            self._last_ci_action = None
            self._last_retry_used = False
            self._repair_active = False
            self._last_flake_probability = None
            return self._status_with_planner_locked(now=self._now())

    def _planner_forecast_locked(
        self,
        *,
        last_prompt: str = "",
        last_tool: str = "",
        outcome: str = "ok",
        frontier_kind: str | None = None,
    ) -> dict[str, object]:
        ready_nodes = self._dag.ready if self._dag is not None else ()
        frontier = (
            frontier_kind
            if isinstance(frontier_kind, str) and frontier_kind in FRONTIERS
            else infer_frontier_kind(ready_nodes, last_prompt, last_tool)
        )
        safe_prompt = self._redactor(last_prompt) if last_prompt else ""
        if safe_prompt != last_prompt:
            safe_prompt = ""
        last_state: int | None = None
        if safe_prompt or last_tool:
            last_state = state_id(
                TurnContext(last_prompt=safe_prompt, last_tool=last_tool, outcome=outcome)
            )
        sig = signal_for(
            frontier,
            self._last_ci_action,
            last_state,
            retry_used=self._last_retry_used,
            repair_active=self._repair_active,
        )
        if sig is None:
            sig = signal_for(
                frontier,
                None,
                last_state,
                retry_used=self._last_retry_used,
                repair_active=self._repair_active,
            )
        assert sig is not None  # frontier validated in FRONTIERS
        if self._planner_context and sig.last_state is not None:
            ctx_seq: tuple[Signal, ...] = (*self._planner_context[-4:], sig)
        else:
            ctx_seq = (sig,)
        plan = self._planner.predict(ctx_seq)
        return forecast_summary(plan, signal=sig, cold=self._planner.is_cold)

    def _status_with_planner_locked(self, *, now: float) -> dict[str, object]:
        status = self._tracker.status_dict(now=now)
        status["planner"] = self._planner_forecast_locked()
        return status

    def reprompt_status_details(self, *, now: float | None = None) -> dict[str, object]:
        """Compact read-only snapshot for ``/reprompt status --details`` (no prompts/paths)."""
        ts = self._now(now)
        with self._lock:
            status = self._status_with_planner_locked(now=ts)
            next_due: float | None = None
            for ws in self._watches.values():
                if ws.spec.kind == "timer":
                    due = max(0.0, (ws.spec.armed_at + ws.spec.delay_seconds) - ts)
                    next_due = due if next_due is None else min(next_due, due)
            dag_info = self._dag.status_dict() if self._dag is not None else {
                "ready": [],
                "blocked": [],
            }
            raw_ready = dag_info.get("ready")
            raw_blocked = dag_info.get("blocked")
            ready_items = raw_ready if isinstance(raw_ready, list) else []
            blocked_items = raw_blocked if isinstance(raw_blocked, list) else []
            ready_list = ready_items[:8]
            blocked_count = len(blocked_items)
            status["details"] = {
                "active_watches": len(self._watches),
                "auto_watches": sum(1 for wid in self._auto_watch_ids if wid in self._watches),
                "pending_wakeups": len(self._mailbox),
                "next_timer_due_seconds": round(next_due, 1) if next_due is not None else None,
                "last_flake_probability": (
                    round(self._last_flake_probability, 4)
                    if self._last_flake_probability is not None
                    else None
                ),
                "dag_ready": ready_list,
                "dag_ready_count": len(ready_items),
                "dag_blocked_count": blocked_count,
                "wait_reason": (
                    "paused"
                    if status.get("paused")
                    else ("watches_active" if self._watches else ("armed" if status.get("armed") else "idle"))
                ),
            }
            return status

    def planner_forecast(
        self,
        *,
        last_prompt: str = "",
        last_tool: str = "",
        outcome: str = "ok",
        frontier_kind: str | None = None,
    ) -> dict[str, object]:
        """Return read-only P4 Conformal CTW action forecast."""
        with self._lock:
            return self._planner_forecast_locked(
                last_prompt=last_prompt,
                last_tool=last_tool,
                outcome=outcome,
                frontier_kind=frontier_kind,
            )

    @property
    def planner(self) -> P4ConformalCtwPlanner:
        return self._planner

    def reprompt_status(self, *, now: float | None = None) -> dict[str, object]:
        ts = self._now(now)
        with self._lock:
            return self._status_with_planner_locked(now=ts)

    def set_dag(self, dependencies: Mapping[str, Sequence[str]]) -> dict[str, object]:
        """Install a validated bounded ``SubgoalDag`` (rejects cycles via Kahn)."""
        dag = SubgoalDag(dependencies)
        with self._lock:
            self._dag_epoch += 1
            old_dag_ids = {
                wid for wid, state in self._watches.items() if state.spec.subgoal_id
            }
            for wid in old_dag_ids:
                self._watches.pop(wid, None)
                self._auto_watch_ids.discard(wid)
            self._purge_mailbox_locked(
                lambda msg, meta: bool(meta[3])
                or (bool(msg.watch_id) and msg.watch_id in old_dag_ids)
            )
            self._dag = dag
            self._planner_context = ()
            self._last_ci_action = None
            self._last_retry_used = False
            self._repair_active = False
            self._last_flake_probability = None
            return dag.status_dict()

    def clear_dag(self) -> None:
        with self._lock:
            self._dag_epoch += 1
            old_dag_ids = {
                wid for wid, state in self._watches.items() if state.spec.subgoal_id
            }
            for wid in old_dag_ids:
                self._watches.pop(wid, None)
                self._auto_watch_ids.discard(wid)
            self._purge_mailbox_locked(
                lambda msg, meta: bool(meta[3])
                or (bool(msg.watch_id) and msg.watch_id in old_dag_ids)
            )
            self._dag = None
            self._planner_context = ()
            self._last_ci_action = None
            self._last_retry_used = False
            self._repair_active = False
            self._last_flake_probability = None

    def dag_status(self) -> dict[str, object]:
        with self._lock:
            if self._dag is None:
                return {"configured": False, "nodes": [], "done": [], "ready": [], "blocked": [], "bindings": {}}
            status = self._dag.status_dict()
            status["configured"] = True
            return status

    @property
    def ci_triage_history(self) -> CiBayesHistory:
        return self._ci_history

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
            effective_snapshot = self._dag.snapshot(snapshot) if self._dag is not None else snapshot
            decision = self._tracker.evaluate_turn_end(
                effective_snapshot,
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
        subgoal_id: str = "",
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
        clean_subgoal = subgoal_id.strip()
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
            subgoal_id=clean_subgoal,
        )
        with self._lock:
            self._ensure_capacity_locked()
            if clean_subgoal:
                if self._dag is None:
                    raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
                self._dag.bind(clean_subgoal, spec)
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
        subgoal_id: str = "",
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
        clean_subgoal = subgoal_id.strip()
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("task"),
            kind="task",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=interval,
            timeout_seconds=timeout,
            task_id=task_id,
            subgoal_id=clean_subgoal,
        )
        with self._lock:
            self._ensure_capacity_locked()
            if clean_subgoal:
                if self._dag is None:
                    raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
                self._dag.bind(clean_subgoal, spec)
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
        subgoal_id: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        with self._lock:
            if self._workspace_root is None:
                raise ValueError("workspace_root is required for file watches")
        if not is_valid_relpath(relpath):
            raise ValueError("invalid workspace-relative file path")
        min_b = _require_int_range("min_bytes", min_bytes, low=0, high=10_000_000_000)
        settle = _require_int_range("settle_polls", settle_polls, low=1, high=10)
        interval = _require_finite_float(
            "poll_interval_seconds", poll_interval_seconds, low=0.5, high=300.0,
        )
        timeout = _require_finite_float(
            "timeout_seconds", timeout_seconds, low=1.0, high=86_400.0,
        )
        ts = self._now(now)
        clean_rel = relpath.strip().replace("\\", "/")
        prompt = self._scrub_prompt(
            resume_prompt or f"Inspect settled output file {clean_rel}."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        clean_subgoal = subgoal_id.strip()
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
            subgoal_id=clean_subgoal,
        )
        with self._lock:
            self._ensure_capacity_locked()
            if clean_subgoal:
                if self._dag is None:
                    raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
                self._dag.bind(clean_subgoal, spec)
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def add_timer_watch(
        self,
        delay_seconds: float,
        *,
        timeout_seconds: float | None = None,
        resume_prompt: str = "",
        subgoal_id: str = "",
        now: float | None = None,
    ) -> WaitWatchSpec:
        delay = _require_finite_float(
            "delay_seconds",
            delay_seconds,
            low=MIN_TIMER_DELAY_SECONDS,
            high=MAX_TIMER_DELAY_SECONDS,
        )
        effective_timeout = (
            _require_finite_float(
                "timeout_seconds", timeout_seconds, low=1.0, high=MAX_TIMER_DELAY_SECONDS,
            )
            if timeout_seconds is not None
            else max(delay + 10.0, DEFAULT_WATCH_TIMEOUT_SECONDS)
        )
        ts = self._now(now)
        prompt = self._scrub_prompt(
            resume_prompt or "Scheduled timer fired; resume pending verification."
        )
        if not prompt:
            raise ValueError("resume_prompt cannot be empty or a slash command")
        clean_subgoal = subgoal_id.strip()
        spec = WaitWatchSpec(
            watch_id=self._new_watch_id("timer"),
            kind="timer",
            resume_prompt=prompt,
            armed_at=ts,
            poll_interval_seconds=1.0,
            timeout_seconds=effective_timeout,
            delay_seconds=delay,
            subgoal_id=clean_subgoal,
        )
        with self._lock:
            self._ensure_capacity_locked()
            if clean_subgoal:
                if self._dag is None:
                    raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
                self._dag.bind(clean_subgoal, spec)
            self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._maybe_start_watcher()
        return spec

    def cancel_watch(self, watch_id: str) -> int:
        with self._lock:
            self._cancel_epoch += 1
            if watch_id == "all":
                removed_ids = list(self._watches)
                self._watches.clear()
                self._auto_watch_ids.clear()
                if self._dag is not None:
                    for wid in removed_ids:
                        self._dag.release(wid)
                self._purge_mailbox_locked(lambda msg, _meta: bool(msg.watch_id))
                return len(removed_ids)
            removed = self._watches.pop(watch_id, None) is not None
            self._auto_watch_ids.discard(watch_id)
            if removed and self._dag is not None:
                self._dag.release(watch_id)
            self._purge_mailbox_locked(lambda msg, _meta: msg.watch_id == watch_id)
            return 1 if removed else 0

    def list_watches(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(state.spec.as_dict() for state in self._watches.values())

    # -- Evaluation & Two-Phase Mailbox --------------------------------------

    def _enqueue_locked(
        self,
        msg: WakeupMessage,
        *,
        subgoal_id: str = "",
        is_auto: bool = False,
        is_file: bool | None = None,
    ) -> bool:
        if msg.wakeup_id in self._seen_wakeup_ids:
            return False
        if len(self._mailbox) >= _MAX_MAILBOX:
            return False
        self._seen_wakeup_ids[msg.wakeup_id] = None
        while len(self._seen_wakeup_ids) > _MAX_SEEN_WAKEUPS:
            self._seen_wakeup_ids.popitem(last=False)
        self._mailbox.append(msg)
        self._mailbox_meta[msg.wakeup_id] = (
            self._root_epoch,
            self._dag_epoch,
            self._cancel_epoch,
            subgoal_id,
            bool(is_auto),
            (msg.kind == "file") if is_file is None else bool(is_file),
        )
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
        due_probes: list[tuple[str, WaitWatchSpec, int, Path | None, int, int, int]] = []

        with self._lock:
            ci_runner = self._ci_runner
            task_lookup = self._task_status_lookup
            ws_root = self._workspace_root
            snap_root_epoch = self._root_epoch
            snap_dag_epoch = self._dag_epoch
            snap_cancel_epoch = self._cancel_epoch
            for watch_id in list(self._watches):
                state = self._watches.get(watch_id)
                if state is None or watch_id in self._polling_watch_ids:
                    continue
                spec = state.spec
                deadline = spec.armed_at + spec.timeout_seconds
                if ts >= deadline:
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
                    if self._enqueue_locked(
                        msg,
                        subgoal_id=spec.subgoal_id,
                        is_auto=(watch_id in self._auto_watch_ids),
                        is_file=(spec.kind == "file"),
                    ):
                        self._watches.pop(watch_id, None)
                        self._auto_watch_ids.discard(watch_id)
                        if self._dag is not None and spec.subgoal_id:
                            self._dag.release(watch_id)
                        emitted.append(msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                if spec.kind == "timer":
                    if ts >= spec.armed_at + spec.delay_seconds:
                        msg = WakeupMessage(
                            wakeup_id=f"sat:{spec.watch_id}",
                            kind="timer",
                            watch_id=spec.watch_id,
                            event="wait.satisfied",
                            prompt=self._scrub_prompt(spec.resume_prompt),
                            summary=self._scrub(f"timer fired after {spec.delay_seconds:.1f}s"),
                            created_at=ts,
                        )
                        if msg.wakeup_id in self._seen_wakeup_ids or len(self._mailbox) >= _MAX_MAILBOX:
                            continue
                        if self._dag is not None and spec.subgoal_id:
                            dag_upd = self._dag.on_wakeup(msg, successful=True)
                            if dag_upd.message is not None and isinstance(dag_upd.message, WakeupMessage):
                                msg = WakeupMessage(
                                    wakeup_id=dag_upd.message.wakeup_id,
                                    kind=dag_upd.message.kind,
                                    watch_id=dag_upd.message.watch_id,
                                    event=dag_upd.message.event,
                                    prompt=self._scrub_prompt(dag_upd.message.prompt),
                                    summary=self._scrub(dag_upd.message.summary),
                                    created_at=dag_upd.message.created_at,
                                )
                        if self._enqueue_locked(
                            msg,
                            subgoal_id=spec.subgoal_id,
                            is_auto=(watch_id in self._auto_watch_ids),
                            is_file=False,
                        ):
                            self._watches.pop(watch_id, None)
                            self._auto_watch_ids.discard(watch_id)
                            emitted.append(msg)
                            if self._bound_facade is not None and self._bound_turn_id:
                                to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                # Respect poll_interval_seconds for external probes.
                if state.poll_count > 0 and (ts - state.last_poll_at) < spec.poll_interval_seconds:
                    continue

                self._polling_watch_ids.add(watch_id)
                due_probes.append(
                    (
                        watch_id,
                        spec,
                        state.empty_seen_polls,
                        ws_root,
                        snap_root_epoch,
                        snap_dag_epoch,
                        snap_cancel_epoch,
                    )
                )

        # Run external probes strictly OUTSIDE self._lock.
        probe_results: list[tuple[str, str, object, int, int, int]] = []
        for watch_id, spec, empty_seen, probe_ws, p_root_ep, p_dag_ep, p_cancel_ep in due_probes:
            try:
                if spec.kind == "ci":
                    if ci_runner is None:
                        probe_results.append((watch_id, "skip", None, p_root_ep, p_dag_ep, p_cancel_ep))
                        continue
                    try:
                        raw_json = ci_runner(spec.repo, spec.branch, 10)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("ci watch poll failed: %s", type(exc).__name__)
                        probe_results.append((watch_id, "error", None, p_root_ep, p_dag_ep, p_cancel_ep))
                        continue
                    verdict, summary, counts = evaluate_ci_runs_json(
                        raw_json,
                        head_sha=spec.head_sha,
                        empty_seen_polls=empty_seen + 1,
                        allow_empty=spec.allow_empty,
                        empty_grace_polls=spec.empty_grace_polls,
                    )
                    triage_info: dict[str, object] | None = None
                    if verdict == "satisfied":
                        try:
                            matrix = parse_matrix(
                                raw_json,
                                target_head_sha=spec.head_sha,
                            )
                            if matrix.status == "passed":
                                counts = {
                                    "total": matrix.total,
                                    "running": 0,
                                    "successful": matrix.total,
                                    "failing": 0,
                                }
                                summary = (
                                    f"CI completed: total={matrix.total} "
                                    f"ok={matrix.total} fail=0 "
                                    f"sha={matrix.head[:7] or spec.head_sha[:7] or '-'}"
                                )
                            elif matrix.status == "failed":
                                failed_n = len(matrix.failures)
                                counts = {
                                    "total": matrix.total,
                                    "running": 0,
                                    "successful": matrix.total - failed_n,
                                    "failing": failed_n,
                                }
                                with self._lock:
                                    triage = classify(matrix, history=self._ci_history)
                                triage_info = triage.as_dict()
                            elif matrix.status == "cancelled":
                                with self._lock:
                                    triage = classify(matrix, history=self._ci_history)
                                triage_info = triage.as_dict()
                        except (ValueError, TypeError, OverflowError):
                            triage_info = None
                    probe_results.append(
                        (watch_id, "ci", (verdict, summary, counts, triage_info), p_root_ep, p_dag_ep, p_cancel_ep)
                    )
                elif spec.kind == "task":
                    if task_lookup is None:
                        probe_results.append((watch_id, "skip", None, p_root_ep, p_dag_ep, p_cancel_ep))
                        continue
                    try:
                        status = task_lookup(spec.task_id)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("task watch poll failed: %s", type(exc).__name__)
                        probe_results.append((watch_id, "error", None, p_root_ep, p_dag_ep, p_cancel_ep))
                        continue
                    probe_results.append((watch_id, "task", status, p_root_ep, p_dag_ep, p_cancel_ep))
                elif spec.kind == "file":
                    if probe_ws is None:
                        probe_results.append((watch_id, "skip", None, p_root_ep, p_dag_ep, p_cancel_ep))
                        continue
                    probe_results.append(
                        (watch_id, "file", _probe_confined_file(probe_ws, spec.relpath), p_root_ep, p_dag_ep, p_cancel_ep)
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("watch probe error: %s", type(exc).__name__)
                probe_results.append((watch_id, "error", None, p_root_ep, p_dag_ep, p_cancel_ep))

        # Re-acquire lock to commit probe outcomes atomically.
        with self._lock:
            for watch_id, kind, result, p_root_ep, p_dag_ep, p_cancel_ep in probe_results:
                self._polling_watch_ids.discard(watch_id)
                state = self._watches.get(watch_id)
                if state is None:
                    continue  # cancelled while probing
                spec = state.spec
                if kind == "file" and p_root_ep != self._root_epoch:
                    continue  # workspace root changed while probing
                if spec.subgoal_id and p_dag_ep != self._dag_epoch:
                    continue  # DAG replaced while probing
                if p_cancel_ep != self._cancel_epoch:
                    continue  # cancel epoch advanced while probing
                state.last_poll_at = ts
                state.poll_count += 1
                pending_msg: WakeupMessage | None = None
                dag_successful: bool | None = None
                dag_failure_advice = ""

                if kind == "ci" and isinstance(result, tuple):
                    verdict, summary, counts = result[0], result[1], result[2]
                    triage_info = result[3] if len(result) > 3 and isinstance(result[3], dict) else None
                    if isinstance(counts, Mapping) and counts.get("total", 0) == 0:
                        state.empty_seen_polls += 1
                    if verdict == "satisfied":
                        failing_count = int(counts.get("failing", 0)) if isinstance(counts, Mapping) else 0
                        total_count = int(counts.get("total", 0)) if isinstance(counts, Mapping) else 0
                        dag_successful = (failing_count == 0 and total_count > 0)
                        prompt_text = f"{spec.resume_prompt} ({summary})"
                        summary_text = str(summary)
                        if triage_info is not None:
                            flake_raw = triage_info.get("posterior_flake")
                            if (
                                isinstance(flake_raw, (int, float))
                                and not isinstance(flake_raw, bool)
                                and math.isfinite(flake_raw)
                            ):
                                self._last_flake_probability = float(flake_raw)
                            action_val = str(triage_info.get("recommended_action") or "")
                            if action_val in (
                                "advise_targeted_rerun",
                                "wake_for_code_fix",
                                "escalate_human",
                            ):
                                self._last_ci_action = action_val
                                self._last_retry_used = (
                                    action_val == "advise_targeted_rerun"
                                    and bool(triage_info.get("retry_used", False))
                                )
                                if action_val == "wake_for_code_fix":
                                    self._repair_active = True
                            elif dag_successful:
                                self._last_ci_action = None
                                self._last_retry_used = False
                                self._repair_active = False
                            if action_val:
                                summary_text = f"{summary_text}; triage={action_val}"
                            advice_val = str(triage_info.get("advice") or "")
                            if advice_val:
                                prompt_text = f"{prompt_text} {advice_val}"
                                dag_failure_advice = advice_val
                        elif dag_successful:
                            self._last_ci_action = None
                            self._last_retry_used = False
                            self._repair_active = False
                        pending_msg = WakeupMessage(
                            wakeup_id=f"sat:{spec.watch_id}",
                            kind="ci",
                            watch_id=spec.watch_id,
                            event="wait.satisfied",
                            prompt=self._scrub_prompt(prompt_text),
                            summary=self._scrub(summary_text),
                            created_at=ts,
                            triage=triage_info,
                        )
                elif kind == "task":
                    norm = str(result or "").strip().lower()
                    if norm in TERMINAL_TASK_STATES:
                        dag_successful = norm in _SUCCESS_TASK_STATES
                        dag_failure_advice = "" if dag_successful else f"task reached {norm}"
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
                                dag_successful = True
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
                    # Commit watch retirement and DAG advancement atomically with mailbox enqueue.
                    if pending_msg.wakeup_id in self._seen_wakeup_ids or len(self._mailbox) >= _MAX_MAILBOX:
                        continue
                    candidate_msg = pending_msg
                    if self._dag is not None and dag_successful is not None and spec.subgoal_id:
                        if dag_successful:
                            dag_update = self._dag.on_wakeup(candidate_msg, successful=True)
                            if dag_update.message is not None and isinstance(dag_update.message, WakeupMessage):
                                candidate_msg = WakeupMessage(
                                    wakeup_id=dag_update.message.wakeup_id,
                                    kind=dag_update.message.kind,
                                    watch_id=dag_update.message.watch_id,
                                    event=dag_update.message.event,
                                    prompt=self._scrub_prompt(dag_update.message.prompt),
                                    summary=self._scrub(dag_update.message.summary),
                                    created_at=dag_update.message.created_at,
                                    triage=dag_update.message.triage,
                                )
                        else:
                            self._dag.record_failure_advice(
                                spec.watch_id,
                                dag_failure_advice or "watch completed without verified success",
                                release=True,
                            )
                    if self._enqueue_locked(
                        candidate_msg,
                        subgoal_id=spec.subgoal_id,
                        is_auto=(watch_id in self._auto_watch_ids),
                        is_file=(spec.kind == "file"),
                    ):
                        self._watches.pop(watch_id, None)
                        self._auto_watch_ids.discard(watch_id)
                        emitted.append(candidate_msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, candidate_msg))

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
            self._mailbox_meta.pop(wakeup_id, None)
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
