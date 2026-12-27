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

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .task_reprompt_hooks import LedgerLike

import hashlib
import json
import logging
import math
import os
import stat
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar, cast

_HookT = TypeVar("_HookT")

from sonder_runtime.application.loop_steering import SteeringCommand
from sonder_runtime.application.ports.runtime_threads import Thread as owned_runtime_thread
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
from .reprompt_file_guard import (
    WorkspaceRoot,
    probe_confined_file_detail,
    validate_relative_path,
    verify_workspace_root,
)
from .reprompt_journal import JournalError, JournalWriteError, RePromptJournal

_MAX_MAILBOX = 64
_MAX_SEEN_WAKEUPS = 1024
_MAX_AUTO_CLAIMS = 3
_MAX_COUNTER = (1 << 63) - 1
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_HEX_LOWER = frozenset("0123456789abcdef")
_JOURNAL_WATCH_KINDS = frozenset({"ci", "task", "file", "timer"})
_JOURNAL_EVENTS = frozenset({"wait.satisfied", "wait.expired", "reprompt.armed"})
_SUCCESS_TASK_STATES = frozenset({"completed", "done", "succeeded"})
logger = logging.getLogger(__name__)


def _check_id(value: object, limit: int) -> str:
    if type(value) is not str or not 1 <= len(value) <= limit or not _ID_CHARS.issuperset(value):
        raise JournalError("invalid journal identifier")
    return value


def _check_fields(value: object, names: set[str]) -> dict[str, object]:
    if type(value) is not dict or value.keys() != names:
        raise JournalError("invalid journal record fields")
    return cast(dict[str, object], value)


def _check_int(value: object, low: int = 0, high: int = _MAX_COUNTER) -> int:
    if type(value) is not int or not low <= value <= high:
        raise JournalError("invalid journal integer")
    return value


def _check_num(value: object, low: float, high: float) -> float:
    if type(value) not in (int, float):
        raise JournalError("invalid journal number")
    as_f = float(cast(int | float, value))
    if not math.isfinite(as_f) or not low <= as_f <= high:
        raise JournalError("invalid journal number")
    return as_f


def _root_anchor_digest(root: WorkspaceRoot | None) -> str:
    if root is None:
        return ""
    return hashlib.sha256(f"{root.final_path}\0{root.identity!r}".encode("utf-8")).hexdigest()


def _auto_claim_digest(spec: WaitWatchSpec) -> str:
    target = (
        spec.kind,
        spec.repo.lower(),
        spec.branch,
        spec.head_sha.lower(),
        spec.task_id,
        spec.relpath.replace("\\", "/").lower(),
        float(spec.delay_seconds),
    )
    return hashlib.sha256(json.dumps(target, separators=(",", ":")).encode("ascii")).hexdigest()


def _capture_root_safely(path: Path | None) -> WorkspaceRoot | None:
    if path is None:
        return None
    try:
        return WorkspaceRoot.capture(path)
    except OSError:
        return None


def _safe_dag_copy(dag: SubgoalDag | None) -> SubgoalDag | None:
    if dag is None:
        return None
    return SubgoalDag.restore(dag.checkpoint())


def _safe_dag_for_journal(
    dag: SubgoalDag | None,
    watches: Mapping[str, _WatchState],
) -> dict[str, object] | None:
    if dag is None:
        return None
    raw_obj = cast(dict[str, object], json.loads(dag.checkpoint()))
    raw_obj["node_advice"] = {}
    sanitized_bindings: list[object] = []
    raw_bindings = cast(list[object], raw_obj.get("bindings", []))
    for entry in raw_bindings:
        item = list(cast(list[object], entry))
        wid = str(item[0])
        ws = watches.get(wid)
        if ws is None:
            continue
        spec = ws.spec
        # Strip advice strings and wall deadlines; bind strictly to relative timeout.
        sanitized_bindings.append([
            wid,
            item[1],
            spec.kind,
            0,
            float(spec.timeout_seconds),
            spec.head_sha.lower(),
            "",
            0,
            0,
        ])
    raw_obj["bindings"] = sanitized_bindings
    return raw_obj


def _recovered_prompt_for(watch_id: str, event: str) -> str:
    if event == "reprompt.armed":
        return "Recovered armed continuation; verify pending work."
    if event == "wait.expired":
        return f"Recovered expired watch {watch_id}."
    return f"Recovered satisfied watch {watch_id}."


def _recovered_summary_for(watch_id: str, event: str) -> str:
    if event == "reprompt.armed":
        return "recovered armed continuation"
    if event == "wait.expired":
        return f"recovered watch {watch_id} expired"
    return f"recovered watch {watch_id} satisfied"


@dataclass
class _WatchState:
    spec: WaitWatchSpec
    empty_seen_polls: int = 0
    last_file_sig: tuple[int, int] | None = None
    stable_polls: int = 0
    last_poll_at: float = 0.0
    last_poll_mono: float = 0.0
    poll_count: int = 0


def _default_redactor(text: str) -> str:
    from sonder_runtime.domain.security.redaction import redact_text

    return redact_text(text)


def _opaque_project_key(project: str) -> str:
    """Hash project / workspace-root identifiers before persisting in journals."""
    raw = str(project or "default")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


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
        raw_join = os.path.join(ws_real, relpath)
        if hasattr(os.path, "isjunction") and os.path.isjunction(raw_join):
            return False, None, "junction refused"
        target_real = os.path.normcase(
            _normalize_win_final_path(os.path.realpath(raw_join))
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
        # Upgrade with dual-handle volume-serial & 64-bit file-index reopen check.
        try:
            root_anchor = WorkspaceRoot.capture(ws_real)
        except OSError:
            return False, None, "root_capture_failed"
        obs, guard_err = probe_confined_file_detail(root_anchor, relpath)
        if obs is None:
            return False, None, guard_err or "handle_verification_failed"
        if st.st_ino and int(st.st_ino) != obs.identity.file_index:
            return False, None, "file_index_mismatch"
        if obs.size != int(st.st_size):
            return False, None, "file_size_changed_during_probe"
        return True, (int(obs.size), int(obs.mtime_ns)), ""
    except OSError:
        return False, None, "stat_failed"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class _JournaledTaskHookProxy:
    """Service-lock-serialized copy-on-write proxy for ``TaskRePromptHookBridge`` (S-04).

    Never exposes the raw mutable bridge; every mutation clones the bridge,
    mutates the clone, commits the journal envelope, and publishes only after
    durable commit succeeds.
    """

    __slots__ = ("_service",)

    def __init__(self, service: RePromptWakeupService) -> None:
        self._service = service

    @property
    def project_key(self) -> str:
        return cast(str, self._service._read_task_hooks(lambda b: b.project_key))

    @property
    def root_epoch(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.root_epoch))

    @property
    def dag_epoch(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.dag_epoch))

    @property
    def cancel_epoch(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.cancel_epoch))

    @property
    def epochs(self) -> tuple[int, int, int]:
        return cast("tuple[int, int, int]", self._service._read_task_hooks(lambda b: b.epochs))

    @property
    def revision(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.revision))

    @property
    def sequence(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.sequence))

    @property
    def generation(self) -> int:
        return cast(int, self._service._read_task_hooks(lambda b: b.generation))

    @property
    def watches(self) -> Mapping[str, object]:
        from types import MappingProxyType

        return cast("Mapping[str, object]", self._service._read_task_hooks(lambda b: MappingProxyType(dict(b.watches))))

    @property
    def previous(self) -> Mapping[str, str]:
        from types import MappingProxyType

        return cast("Mapping[str, str]", self._service._read_task_hooks(lambda b: MappingProxyType(dict(b.previous))))

    @property
    def previous_ready(self) -> tuple[str, ...]:
        return cast("tuple[str, ...]", self._service._read_task_hooks(lambda b: tuple(b.previous_ready)))

    @property
    def outbox(self) -> tuple[object, ...]:
        return cast("tuple[object, ...]", self._service._read_task_hooks(lambda b: tuple(b.outbox)))

    @property
    def inbox(self) -> Mapping[int, object]:
        from types import MappingProxyType

        return cast("Mapping[int, object]", self._service._read_task_hooks(lambda b: MappingProxyType(dict(b.inbox))))

    @property
    def critical_depth(self) -> int | None:
        return cast("int | None", self._service._read_task_hooks(lambda b: b.critical_depth))

    @property
    def critical_ready(self) -> tuple[tuple[str, int, int], ...]:
        return cast(
            "tuple[tuple[str, int, int], ...]",
            self._service._read_task_hooks(lambda b: tuple(b.critical_ready)),
        )

    def register(self, watch_id: str, kind: str, *, task_id: str | None = None) -> object:
        return self._service.register_task_hook(watch_id, kind, task_id=task_id)

    def cancel_watch(self, watch_id: str) -> bool:
        return self._service.cancel_task_hook(watch_id)

    def cancel(self) -> None:
        self._service._mutate_task_hooks(lambda b: b.cancel())

    def bump_dag(self) -> None:
        self._service._mutate_task_hooks(lambda b: b.bump_dag())

    def observe(
        self,
        project_id: str,
        revision: int,
        ledger: LedgerLike,
        *,
        source_epochs: tuple[int, int, int],
    ) -> int:
        return self._service.observe_task_hooks(
            project_id, revision, ledger, source_epochs=source_epochs
        )

    def deliver_one(self) -> object | None:
        return self._service.deliver_task_hook()

    def acknowledge(self, delivery_id: int, epochs: tuple[int, int, int]) -> bool:
        return self._service.acknowledge_task_hook(delivery_id, epochs)

    def actionable_deliveries(self) -> tuple[object, ...]:
        return cast("tuple[object, ...]", self._service._read_task_hooks(lambda b: b.actionable_deliveries()))

    def wakeup(self, delivery_id: int, created_at: float) -> WakeupMessage | None:
        return cast("WakeupMessage | None", self._service._read_task_hooks(lambda b: b.wakeup(delivery_id, created_at)))

    def snapshot_view(
        self,
        ledger: LedgerLike | None,
        *,
        p6_commands: Sequence[tuple[str, int]] = (),
        max_fanout: int = 8,
    ) -> object:
        return cast(
            object,
            self._service._read_task_hooks(
                lambda b: b.snapshot_view(ledger, p6_commands=p6_commands, max_fanout=max_fanout)
            ),
        )

    def to_payload(self) -> list[object]:
        return cast("list[object]", self._service._read_task_hooks(lambda b: b.to_payload()))

    def dump(self) -> str:
        return cast(str, self._service._read_task_hooks(lambda b: b.dump()))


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
        monotonic_clock: Callable[[], float] | None = None,
        watcher_interval_seconds: float = 0.25,
        auto_start_watcher: bool = False,
        planner: P4ConformalCtwPlanner | None = None,
        auto_wake_ledger: AutoWakeLedger | None = None,
        auto_watch_enabled: bool = False,
        auto_watch_receipt_sink: Callable[[str], None] | None = None,
        journal: RePromptJournal | None = None,
        journal_path: Path | str | None = None,
        journal_scope: str = "default",
        journal_secrets: tuple[str, ...] = (),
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
        self._workspace_anchor: WorkspaceRoot | None = _capture_root_safely(self._workspace_root)
        self._ci_runner = ci_runner
        self._task_status_lookup = task_status_lookup
        self._progress_provider = progress_provider
        self._redactor = redactor if redactor is not None else _default_redactor
        self._clock = clock if clock is not None else time.time
        self._monotonic = monotonic_clock if monotonic_clock is not None else time.monotonic
        self._auto_start_watcher = bool(auto_start_watcher)

        if journal is not None:
            self._journal: RePromptJournal | None = journal
        elif journal_path is not None:
            self._journal = RePromptJournal(Path(journal_path), secret_values=journal_secrets)
        else:
            self._journal = None
        self._journal_scope = _check_id(journal_scope, 96) if self._journal is not None else journal_scope
        self._journal_poisoned = False

        self._lock = threading.RLock()
        self._watches: dict[str, _WatchState] = {}
        self._watch_mono: dict[str, tuple[float, float]] = {}
        self._polling_watch_ids: set[str] = set()
        self._mailbox: deque[WakeupMessage] = deque()
        self._mailbox_meta: dict[str, tuple[int, int, int, str, bool, bool]] = {}
        self._mailbox_seq: dict[str, int] = {}
        self._seen_wakeup_ids: OrderedDict[str, None] = OrderedDict()
        self._inflight_wakeup_id: str | None = None
        self._root_epoch = 0
        self._dag_epoch = 0
        self._cancel_epoch = 0
        self._outbox_seq = 0
        self._steer_seq = 0
        self._delivered_wakeups_count = 0
        self._expired_watches_count = 0
        self._dispatched_hooks_count = 0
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
        self._auto_claims: tuple[str, ...] = ()
        self._task_hooks: object | None = None
        self._decoded_task_hooks_pending: object | None = None
        self._recipe_engine: object | None = None
        self._kv_prefix_hook: Any | None = None
        self._kv_prefix_hook_name: str | None = None
        self._kv_prefix_hook_scope: Any | None = None
        self._kv_prefix_hook_recipe_scope_key: str | None = None
        self._kv_prefix_idle_input: tuple[Any, Any, Any] | tuple[Any, Any, Any, int] | None = None
        self._decoded_recipes_pending: tuple[str, str, str, str] | None = None
        if self._journal is not None:
            self._init_or_recover_journal_locked()
        self._register_hooks()
        with self._lock:
            has_watches = bool(self._watches)
        if has_watches:
            self._maybe_start_watcher()

    def _mono_now(self) -> float:
        raw = self._monotonic()
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            raise ValueError("monotonic clock must return a finite number")
        return float(raw)

    def _assert_journal_live_locked(self) -> None:
        if self._journal_poisoned:
            raise RuntimeError("journal committed with an I/O error; reopen the service")

    def _build_journal_payload_locked(
        self,
        *,
        root_epoch: int | None = None,
        dag_epoch: int | None = None,
        cancel_epoch: int | None = None,
        armed: bool | None = None,
        dag: SubgoalDag | None = None,
        use_dag_override: bool = False,
        watches: Mapping[str, _WatchState] | None = None,
        watch_mono: Mapping[str, tuple[float, float]] | None = None,
        mailbox: Sequence[WakeupMessage] | None = None,
        mailbox_meta: Mapping[str, tuple[int, int, int, str, bool, bool]] | None = None,
        mailbox_seq: Mapping[str, int] | None = None,
        outbox_seq: int | None = None,
        auto_claims: tuple[str, ...] | None = None,
        auto_watch_ids: AbstractSet[str] | None = None,
        anchor_digest: str | None = None,
        task_hooks_override: object | None = None,
        use_task_hooks_override: bool = False,
        recipes_override: object | None = None,
        use_recipes_override: bool = False,
    ) -> dict[str, object]:
        eff_re = self._root_epoch if root_epoch is None else root_epoch
        eff_de = self._dag_epoch if dag_epoch is None else dag_epoch
        eff_ce = self._cancel_epoch if cancel_epoch is None else cancel_epoch
        eff_armed = bool(self._tracker.status_dict().get("armed")) if armed is None else bool(armed)
        eff_dag = dag if use_dag_override else self._dag
        eff_watches = self._watches if watches is None else watches
        eff_mono = self._watch_mono if watch_mono is None else watch_mono
        eff_mailbox = list(self._mailbox) if mailbox is None else list(mailbox)
        eff_meta = self._mailbox_meta if mailbox_meta is None else mailbox_meta
        eff_mseq = self._mailbox_seq if mailbox_seq is None else mailbox_seq
        eff_seq = self._outbox_seq if outbox_seq is None else outbox_seq
        eff_claims = self._auto_claims if auto_claims is None else auto_claims
        eff_auto = self._auto_watch_ids if auto_watch_ids is None else auto_watch_ids
        eff_anchor = _root_anchor_digest(self._workspace_anchor) if anchor_digest is None else anchor_digest

        mono_now = self._mono_now()
        encoded_watches: list[dict[str, object]] = []
        for wid, ws in eff_watches.items():
            sp = ws.spec
            exp_m, timer_m = eff_mono.get(
                wid,
                (mono_now + sp.timeout_seconds, mono_now + sp.delay_seconds),
            )
            remaining = min(float(sp.timeout_seconds), max(0.0, exp_m - mono_now))
            timer_rem = min(float(sp.delay_seconds), max(0.0, timer_m - mono_now))
            encoded_watches.append({
                "spec": {
                    "watch_id": sp.watch_id,
                    "kind": sp.kind,
                    "timeout_seconds": float(sp.timeout_seconds),
                    "subgoal_id": sp.subgoal_id,
                    "repo": sp.repo,
                    "branch": sp.branch,
                    "head_sha": sp.head_sha,
                    "task_id": sp.task_id,
                    "relpath": sp.relpath,
                    "delay_seconds": float(sp.delay_seconds),
                    "poll_interval_seconds": float(sp.poll_interval_seconds),
                    "automatic": wid in eff_auto,
                    "min_bytes": int(sp.min_bytes),
                    "settle_polls": int(sp.settle_polls),
                    "allow_empty": bool(sp.allow_empty),
                    "empty_grace_polls": int(sp.empty_grace_polls),
                },
                "remaining": remaining,
                "timer_remaining": timer_rem,
            })

        encoded_outbox: list[dict[str, object]] = []
        for msg in eff_mailbox:
            meta = eff_meta.get(
                msg.wakeup_id,
                (eff_re, eff_de, eff_ce, "", False, msg.kind == "file"),
            )
            seq_val = eff_mseq.get(msg.wakeup_id, 0)
            if seq_val <= 0:
                continue
            encoded_outbox.append({
                "sequence": seq_val,
                "epochs": {
                    "root_epoch": meta[0],
                    "dag_epoch": meta[1],
                    "cancel_epoch": meta[2],
                },
                "watch_id": msg.watch_id,
                "kind": msg.kind,
                "event": msg.event,
            })

        payload_out: dict[str, object] = {
            "scope": self._journal_scope,
            "root": eff_anchor,
            "epochs": {
                "root_epoch": eff_re,
                "dag_epoch": eff_de,
                "cancel_epoch": eff_ce,
            },
            "armed": eff_armed,
            "dag": _safe_dag_for_journal(eff_dag, eff_watches),
            "watches": encoded_watches,
            "outbox": encoded_outbox,
            "sequence": eff_seq,
            "auto_claims": list(eff_claims),
        }
        eff_hooks = task_hooks_override if use_task_hooks_override else self._task_hooks
        if eff_hooks is not None:
            to_payload = getattr(eff_hooks, "to_payload", None)
            if callable(to_payload):
                payload_out["task_hooks"] = to_payload()
        eff_recipes = recipes_override if use_recipes_override else self._recipe_engine
        if eff_recipes is not None:
            scope = getattr(eff_recipes, "scope", None)
            dump_fn = getattr(eff_recipes, "dump", None)
            if scope is not None and callable(dump_fn):
                eff_ep = (eff_re, eff_de, eff_ce)
                payload_out["reprompt_recipes"] = {
                    "principal": scope.principal,
                    "project": scope.project,
                    "goal": scope.goal,
                    "blob": dump_fn(scope, eff_ep),
                }
        return payload_out

    def _commit_journal_locked(self, payload: dict[str, object]) -> None:
        if self._journal is None:
            return
        self._assert_journal_live_locked()
        try:
            self._journal.save(payload)
        except JournalWriteError as exc:
            if exc.committed:
                self._journal_poisoned = True
            raise

    def _decode_journal_payload_locked(
        self,
        payload: dict[str, object],
        mono_now: float,
        wall_now: float,
    ) -> tuple[
        int,
        int,
        int,
        bool,
        SubgoalDag | None,
        dict[str, _WatchState],
        dict[str, tuple[float, float]],
        set[str],
        list[WakeupMessage],
        dict[str, tuple[int, int, int, str, bool, bool]],
        dict[str, int],
        int,
        tuple[str, ...],
    ]:
        base_keys = {"scope", "root", "epochs", "armed", "dag", "watches", "outbox", "sequence", "auto_claims"}
        allowed_keys = set(base_keys)
        if "task_hooks" in payload:
            allowed_keys.add("task_hooks")
        if "reprompt_recipes" in payload:
            allowed_keys.add("reprompt_recipes")
        data = _check_fields(payload, allowed_keys)
        self._decoded_task_hooks_pending = None
        self._decoded_recipes_pending = None
        decoded_hooks: object | None = None
        if "task_hooks" in data:
            from .task_reprompt_hooks import TaskRePromptHookBridge

            try:
                decoded_hooks = TaskRePromptHookBridge.from_payload(data["task_hooks"])
            except ValueError as exc:
                raise JournalError(f"invalid task_hooks section: {exc}") from exc
        decoded_recipes_raw: tuple[str, str, str, str] | None = None
        if "reprompt_recipes" in data:
            rec_obj = _check_fields(data["reprompt_recipes"], {"principal", "project", "goal", "blob"})
            rec_principal = rec_obj["principal"]
            rec_project = rec_obj["project"]
            rec_goal = rec_obj["goal"]
            rec_blob = rec_obj["blob"]
            if (
                type(rec_principal) is not str
                or type(rec_project) is not str
                or type(rec_goal) is not str
                or type(rec_blob) is not str
            ):
                raise JournalError("invalid reprompt_recipes section types")
            decoded_recipes_raw = (rec_principal, rec_project, rec_goal, rec_blob)
        expected_anchor = _root_anchor_digest(self._workspace_anchor)
        if data["scope"] != self._journal_scope or data["root"] != expected_anchor:
            raise JournalError("journal scope or workspace anchor mismatch")
        ep_row = _check_fields(data["epochs"], {"root_epoch", "dag_epoch", "cancel_epoch"})
        root_ep = _check_int(ep_row["root_epoch"])
        dag_ep = _check_int(ep_row["dag_epoch"])
        cancel_ep = _check_int(ep_row["cancel_epoch"])
        outer_epochs = (root_ep, dag_ep, cancel_ep)
        if decoded_hooks is not None:
            hook_epochs = getattr(decoded_hooks, "epochs", None)
            if hook_epochs != outer_epochs:
                raise JournalError("task_hooks epochs disagree with journal envelope epochs")
        if decoded_recipes_raw is not None:
            from .reprompt_recipes import RePromptRecipeEngine, RecipeScope

            try:
                RePromptRecipeEngine.load(
                    RecipeScope(decoded_recipes_raw[0], decoded_recipes_raw[1], decoded_recipes_raw[2]),
                    outer_epochs,
                    self._redactor,
                    decoded_recipes_raw[3],
                )
            except (PermissionError, ValueError) as exc:
                raise JournalError(f"invalid reprompt_recipes section: {exc}") from exc
        if type(data["armed"]) is not bool:
            raise JournalError("invalid armed flag")
        armed = bool(data["armed"])
        seq = _check_int(data["sequence"])
        raw_claims = data["auto_claims"]
        if type(raw_claims) is not list or len(raw_claims) > _MAX_AUTO_CLAIMS:
            raise JournalError("invalid auto_claims")
        claims_list: list[str] = []
        for item in raw_claims:
            if type(item) is not str or len(item) != 64 or not _HEX_LOWER.issuperset(item):
                raise JournalError("invalid auto_claim digest")
            claims_list.append(item)
        if len(set(claims_list)) != len(claims_list):
            raise JournalError("duplicate auto_claims")
        claims = tuple(claims_list)

        raw_watches = data["watches"]
        if type(raw_watches) is not list or len(raw_watches) > MAX_ACTIVE_WATCHES:
            raise JournalError("invalid watches list")
        watches: dict[str, _WatchState] = {}
        watch_mono: dict[str, tuple[float, float]] = {}
        auto_ids: set[str] = set()
        expected_spec_keys = {
            "watch_id", "kind", "timeout_seconds", "subgoal_id", "repo", "branch",
            "head_sha", "task_id", "relpath", "delay_seconds", "poll_interval_seconds",
            "automatic", "min_bytes", "settle_polls", "allow_empty", "empty_grace_polls",
        }
        for raw_w in raw_watches:
            w_row = _check_fields(raw_w, {"spec", "remaining", "timer_remaining"})
            s_row = _check_fields(w_row["spec"], expected_spec_keys)
            wid = _check_id(s_row["watch_id"], 48)
            kind = s_row["kind"]
            if type(kind) is not str or kind not in _JOURNAL_WATCH_KINDS:
                raise JournalError("invalid watch kind")
            timeout = _check_num(s_row["timeout_seconds"], 1.0, 86_400.0)
            poll_interval = _check_num(s_row["poll_interval_seconds"], 0.01, 86_400.0)
            delay = _check_num(s_row["delay_seconds"], 0.0, timeout)
            subgoal = cast(str, s_row["subgoal_id"])
            if subgoal != "":
                _check_id(subgoal, 24)
            repo = cast(str, s_row["repo"])
            branch = cast(str, s_row["branch"])
            head_sha = cast(str, s_row["head_sha"])
            task_id = cast(str, s_row["task_id"])
            relpath = cast(str, s_row["relpath"])
            if type(s_row["automatic"]) is not bool or type(s_row["allow_empty"]) is not bool:
                raise JournalError("invalid watch boolean")
            automatic = bool(s_row["automatic"])
            allow_empty = bool(s_row["allow_empty"])
            min_bytes = _check_int(s_row["min_bytes"], 0, 10_000_000_000)
            settle_polls = _check_int(s_row["settle_polls"], 1, 100)
            empty_grace = _check_int(s_row["empty_grace_polls"], 1, 100)
            if kind == "ci":
                if not (is_valid_gh_repo(repo) and is_valid_git_branch(branch) and is_valid_hex_sha(head_sha)):
                    raise JournalError("invalid CI watch selector")
            elif kind == "task":
                if not is_valid_task_id(task_id):
                    raise JournalError("invalid task watch selector")
            elif kind == "file":
                if not expected_anchor:
                    raise JournalError("file watch requires workspace root anchor")
                try:
                    validate_relative_path(relpath)
                except ValueError as exc:
                    raise JournalError("invalid file watch selector") from exc
            elif kind == "timer":
                if not 1.0 <= delay < timeout:
                    raise JournalError("invalid timer delay")
            rem = _check_num(w_row["remaining"], 0.0, timeout)
            timer_rem = _check_num(w_row["timer_remaining"], 0.0, delay)
            if wid in watches or timer_rem > rem:
                raise JournalError("inconsistent watch timing or duplicate id")
            elapsed = timeout - rem
            spec = WaitWatchSpec(
                watch_id=wid,
                kind=kind,
                resume_prompt=_recovered_prompt_for(wid, "wait.satisfied"),
                armed_at=wall_now - elapsed,
                poll_interval_seconds=poll_interval,
                timeout_seconds=timeout,
                repo=repo,
                branch=branch,
                head_sha=head_sha.lower(),
                allow_empty=allow_empty,
                empty_grace_polls=empty_grace,
                task_id=task_id,
                relpath=relpath,
                min_bytes=min_bytes,
                settle_polls=settle_polls,
                delay_seconds=delay,
                subgoal_id=subgoal,
            )
            if automatic:
                if _auto_claim_digest(spec) not in claims:
                    raise JournalError("automatic watch missing ledger claim")
                auto_ids.add(wid)
            watches[wid] = _WatchState(spec=spec)
            watch_mono[wid] = (mono_now + rem, mono_now + timer_rem)

        dag: SubgoalDag | None = None
        if data["dag"] is not None:
            raw_dag = _check_fields(
                data["dag"],
                {"version", "nodes", "deps", "done", "used", "bindings", "node_advice"},
            )
            if raw_dag["node_advice"] != {}:
                raise JournalError("recovered DAG must not contain advice text")
            expected_bound = {wid: ws.spec for wid, ws in watches.items() if ws.spec.subgoal_id}
            raw_bindings = raw_dag["bindings"]
            if type(raw_bindings) is not list or len(raw_bindings) != len(expected_bound):
                raise JournalError("recovered DAG binding count mismatch")
            try:
                dag = SubgoalDag.restore(json.dumps(raw_dag, ensure_ascii=True, allow_nan=False))
            except (ValueError, TypeError) as exc:
                raise JournalError("invalid recovered DAG checkpoint") from exc
            for entry in raw_bindings:
                if type(entry) is not list or len(entry) != 9:
                    raise JournalError("invalid recovered DAG binding entry")
                b_wid, n_idx, b_kind, b_origin, b_deadline, b_head, b_advice, b_run, b_rev = entry
                if type(b_wid) is not str:
                    raise JournalError("invalid binding watch id")
                sp_opt = expected_bound.pop(b_wid, None)
                if (
                    sp_opt is None
                    or type(n_idx) is not int
                    or not 0 <= n_idx < len(dag.nodes)
                    or dag.nodes[n_idx] != sp_opt.subgoal_id
                    or b_kind != sp_opt.kind
                    or b_origin != 0
                    or float(b_deadline) != float(sp_opt.timeout_seconds)
                    or b_head != sp_opt.head_sha.lower()
                    or b_advice != ""
                    or b_run != 0
                    or b_rev != 0
                ):
                    raise JournalError("recovered DAG binding disagrees with watch spec")
        elif any(ws.spec.subgoal_id for ws in watches.values()):
            raise JournalError("recovered subgoal watch lacks DAG")

        raw_outbox = data["outbox"]
        if type(raw_outbox) is not list or len(raw_outbox) > _MAX_MAILBOX:
            raise JournalError("invalid outbox list")
        mailbox: list[WakeupMessage] = []
        mailbox_meta: dict[str, tuple[int, int, int, str, bool, bool]] = {}
        mailbox_seq: dict[str, int] = {}
        prev_seq = 0
        for row in raw_outbox:
            o_row = _check_fields(row, {"sequence", "epochs", "watch_id", "kind", "event"})
            item_seq = _check_int(o_row["sequence"], 1)
            if item_seq <= prev_seq or item_seq > seq:
                raise JournalError("outbox sequence out of order")
            prev_seq = item_seq
            oe_row = _check_fields(o_row["epochs"], {"root_epoch", "dag_epoch", "cancel_epoch"})
            if (
                _check_int(oe_row["root_epoch"]) != root_ep
                or _check_int(oe_row["dag_epoch"]) != dag_ep
                or _check_int(oe_row["cancel_epoch"]) != cancel_ep
            ):
                raise JournalError("outbox envelope epoch mismatch")
            o_wid = cast(str, o_row["watch_id"])
            o_kind = cast(str, o_row["kind"])
            o_event = cast(str, o_row["event"])
            if o_event not in _JOURNAL_EVENTS:
                raise JournalError("invalid outbox event")
            if o_event in ("wait.satisfied", "wait.expired"):
                _check_id(o_wid, 48)
                if o_kind not in _JOURNAL_WATCH_KINDS:
                    raise JournalError("invalid outbox watch kind")
            elif o_wid != "" or o_kind != "reprompt":
                raise JournalError("invalid reprompt outbox record")
            prefix = "rp" if o_event == "reprompt.armed" else ("sat" if o_event == "wait.satisfied" else "expired")
            msg_id = f"{prefix}-recovered-{item_seq}"
            msg = WakeupMessage(
                wakeup_id=msg_id,
                kind=o_kind,
                watch_id=o_wid,
                event=o_event,
                prompt=_recovered_prompt_for(o_wid, o_event),
                summary=_recovered_summary_for(o_wid, o_event),
                created_at=wall_now,
            )
            mailbox.append(msg)
            mailbox_meta[msg_id] = (root_ep, dag_ep, cancel_ep, "", False, o_kind == "file")
            mailbox_seq[msg_id] = item_seq
        if not armed and any(item.event == "reprompt.armed" for item in mailbox):
            raise JournalError("disarmed journal cannot retain reprompt.armed outbox entries")
        # Assign only after scope, root, epochs, watches, and outbox ALL validate cleanly.
        self._decoded_task_hooks_pending = decoded_hooks
        self._decoded_recipes_pending = decoded_recipes_raw
        return (
            root_ep,
            dag_ep,
            cancel_ep,
            armed,
            dag,
            watches,
            watch_mono,
            auto_ids,
            mailbox,
            mailbox_meta,
            mailbox_seq,
            seq,
            claims,
        )

    def _init_or_recover_journal_locked(self) -> None:
        assert self._journal is not None
        persisted = self._journal.load()
        if persisted is None:
            payload = self._build_journal_payload_locked()
            self._commit_journal_locked(payload)
            return
        mono_now = self._mono_now()
        wall_now = self._now()
        (
            root_ep,
            dag_ep,
            cancel_ep,
            armed,
            dag,
            watches,
            watch_mono,
            auto_ids,
            mailbox,
            mailbox_meta,
            mailbox_seq,
            seq,
            claims,
        ) = self._decode_journal_payload_locked(persisted, mono_now, wall_now)
        # Advance all three epochs on recovery so stale pre-crash tickets/previews cannot match.
        new_root_ep = _check_int(root_ep + 1)
        new_dag_ep = _check_int(dag_ep + 1)
        new_cancel_ep = _check_int(cancel_ep + 1)
        recovered_hooks = self._decoded_task_hooks_pending
        if recovered_hooks is not None:
            sync_ep = getattr(recovered_hooks, "sync_recovery_epochs", None)
            if callable(sync_ep):
                sync_ep(new_root_ep, new_dag_ep, new_cancel_ep)
        recovered_recipes: object | None = None
        if self._decoded_recipes_pending is not None:
            from .reprompt_recipes import RePromptRecipeEngine, RecipeScope

            rp_principal, rp_project, rp_goal, rp_blob = self._decoded_recipes_pending
            recovered_recipes = RePromptRecipeEngine.load(
                RecipeScope(rp_principal, rp_project, rp_goal),
                (root_ep, dag_ep, cancel_ep),
                self._redactor,
                rp_blob,
                recovery_epochs=(new_root_ep, new_dag_ep, new_cancel_ep),
            )
        restamped_meta: dict[str, tuple[int, int, int, str, bool, bool]] = {
            mid: (new_root_ep, new_dag_ep, new_cancel_ep, meta[3], meta[4], meta[5])
            for mid, meta in mailbox_meta.items()
        }
        # Persist the epoch-advanced recovered snapshot before exposing state to callers.
        payload = self._build_journal_payload_locked(
            root_epoch=new_root_ep,
            dag_epoch=new_dag_ep,
            cancel_epoch=new_cancel_ep,
            armed=armed,
            dag=dag,
            use_dag_override=True,
            watches=watches,
            watch_mono=watch_mono,
            mailbox=mailbox,
            mailbox_meta=restamped_meta,
            mailbox_seq=mailbox_seq,
            outbox_seq=seq,
            auto_claims=claims,
            auto_watch_ids=auto_ids,
            task_hooks_override=recovered_hooks,
            use_task_hooks_override=True,
            recipes_override=recovered_recipes,
            use_recipes_override=True,
        )
        self._commit_journal_locked(payload)
        self._task_hooks = recovered_hooks
        self._decoded_task_hooks_pending = None
        self._recipe_engine = recovered_recipes
        self._decoded_recipes_pending = None
        self._root_epoch = new_root_ep
        self._dag_epoch = new_dag_ep
        self._cancel_epoch = new_cancel_ep
        self._dag = dag
        self._watches = watches
        self._watch_mono = watch_mono
        self._auto_watch_ids = auto_ids
        self._mailbox = deque(mailbox)
        self._mailbox_meta = restamped_meta
        self._mailbox_seq = mailbox_seq
        for m in mailbox:
            self._seen_wakeup_ids[m.wakeup_id] = None
        self._outbox_seq = seq
        self._auto_claims = claims
        if armed:
            self._tracker.arm(now=wall_now)

    @property
    def epochs(self) -> tuple[int, int, int]:
        with self._lock:
            return (self._root_epoch, self._dag_epoch, self._cancel_epoch)

    @property
    def journal_enabled(self) -> bool:
        return self._journal is not None

    @property
    def outbox_sequence(self) -> int:
        with self._lock:
            return self._outbox_seq

    def _read_task_hooks(self, fn: Callable[[Any], _HookT]) -> _HookT:
        with self._lock:
            if self._task_hooks is None:
                raise RuntimeError("task hooks are not attached")
            return fn(self._task_hooks)

    def _mutate_task_hooks(self, fn: Callable[[Any], _HookT]) -> _HookT:
        with self._lock:
            if self._task_hooks is None:
                raise RuntimeError("task hooks are not attached")
            self._assert_journal_live_locked()
            clone_fn = getattr(self._task_hooks, "clone", None)
            candidate = clone_fn() if callable(clone_fn) else self._task_hooks
            result = fn(candidate)
            if self._journal is not None:
                payload = self._build_journal_payload_locked(
                    task_hooks_override=candidate,
                    use_task_hooks_override=True,
                )
                self._commit_journal_locked(payload)
            self._task_hooks = candidate
            return result

    def register_task_hook(
        self, watch_id: str, kind: str, *, task_id: str | None = None
    ) -> object:
        return cast(
            object,
            self._mutate_task_hooks(
                lambda b: b.register(watch_id, kind, task_id=task_id)
            ),
        )

    def cancel_task_hook(self, watch_id: str) -> bool:
        return bool(self._mutate_task_hooks(lambda b: b.cancel_watch(watch_id)))

    def observe_task_hooks(
        self,
        project_id: str,
        revision: int,
        ledger: LedgerLike,
        *,
        source_epochs: tuple[int, int, int],
    ) -> int:
        return int(
            self._mutate_task_hooks(
                lambda b: b.observe(project_id, revision, ledger, source_epochs=source_epochs)
            )
        )

    def deliver_task_hook(self) -> object | None:
        return cast("object | None", self._mutate_task_hooks(lambda b: b.deliver_one()))

    def acknowledge_task_hook(
        self, delivery_id: int, epochs: tuple[int, int, int]
    ) -> bool:
        return bool(self._mutate_task_hooks(lambda b: b.acknowledge(delivery_id, epochs)))

    def attach_task_hooks(self, project_id: str) -> _JournaledTaskHookProxy:
        """Attach task hooks and return a journal-committing copy-on-write proxy (S-04)."""
        from .task_reprompt_hooks import TaskRePromptHookBridge

        with self._lock:
            if self._task_hooks is None:
                bridge = TaskRePromptHookBridge(project_id)
                bridge.root_epoch = self._root_epoch
                bridge.dag_epoch = self._dag_epoch
                bridge.cancel_epoch = self._cancel_epoch
                if self._journal is not None:
                    payload = self._build_journal_payload_locked(
                        task_hooks_override=bridge,
                        use_task_hooks_override=True,
                    )
                    self._commit_journal_locked(payload)
                self._task_hooks = bridge
            return _JournaledTaskHookProxy(self)

    def _clone_and_sync_recipes_locked(self, epochs: tuple[int, int, int]) -> object | None:
        engine = self._recipe_engine
        if engine is None:
            return None
        clone_fn = getattr(engine, "clone", None)
        candidate = clone_fn() if callable(clone_fn) else engine
        sync_fn = getattr(candidate, "sync_recovery_epochs", None)
        if callable(sync_fn):
            sync_fn(epochs)
        return candidate

    def _ensure_recipe_engine_locked(
        self, principal: str, project: str, goal: str
    ) -> object:
        from .reprompt_recipes import RePromptRecipeEngine, RecipeScope

        epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
        scope = RecipeScope(principal, project, goal)
        if self._recipe_engine is None:
            engine = RePromptRecipeEngine(scope, epochs, self._redactor)
            if self._journal is not None:
                payload = self._build_journal_payload_locked(
                    recipes_override=engine,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
            self._recipe_engine = engine
        else:
            existing_scope = getattr(self._recipe_engine, "scope", None)
            if existing_scope != scope:
                raise PermissionError("recipe scope mismatch")
        return self._recipe_engine

    def _mutate_recipes(
        self,
        principal: str,
        project: str,
        goal: str,
        fn: Callable[[Any, Any, tuple[int, int, int]], Any],
    ) -> Any:
        from .reprompt_recipes import RecipeScope

        scope = RecipeScope(principal, project, goal)
        with self._lock:
            self._assert_journal_live_locked()
            engine = self._ensure_recipe_engine_locked(principal, project, goal)
            epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
            clone_fn = getattr(engine, "clone", None)
            candidate = clone_fn() if callable(clone_fn) else engine
            result = fn(candidate, scope, epochs)
            if self._journal is not None:
                payload = self._build_journal_payload_locked(
                    recipes_override=candidate,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
            self._recipe_engine = candidate
            return result

    def _normalize_authorized_scope(self, authorized_scope: Any) -> str:
        from .reprompt_recipes import RecipeScope

        if isinstance(authorized_scope, RecipeScope):
            return authorized_scope.key()
        if (
            isinstance(authorized_scope, tuple)
            and len(authorized_scope) == 3
            and all(isinstance(v, str) for v in authorized_scope)
        ):
            p_val, proj_val, g_val = authorized_scope
            return RecipeScope(p_val, _opaque_project_key(proj_val), g_val).key()
        raise ValueError("authorized_scope must be a RecipeScope or (principal, project, goal)")

    def bind_kv_prefix_hook(
        self,
        hook: Any,
        scope: Any,
        *,
        authorized_scope: Any | None = None,
    ) -> None:
        """Bind a session-scoped ``NextPromptKvPrefixHook`` for ``/hooks`` management.

        When ``authorized_scope`` is supplied (a ``RecipeScope`` or a
        ``(principal, project, goal)`` 3-tuple), only callers matching that
        hashed scope may inspect, remove, or replace the bound hook.
        """
        recipe_scope_key = (
            self._normalize_authorized_scope(authorized_scope)
            if authorized_scope is not None
            else None
        )
        with self._lock:
            self._kv_prefix_hook = hook
            self._kv_prefix_hook_scope = scope
            self._kv_prefix_hook_recipe_scope_key = recipe_scope_key

    def update_kv_prefix_authorized_scope(self, authorized_scope: Any) -> None:
        """Synchronize the authorized KV-hook recipe scope when the REPL changes workspace.

        Revokes any active KV prefix hint outside ``self._lock`` when the
        normalized ``RecipeScope`` changes so a pin from the prior scope cannot
        linger until TTL.
        """
        recipe_scope_key = self._normalize_authorized_scope(authorized_scope)
        pending_revoke: tuple[Callable[[Any], Any], Any] | None = None
        with self._lock:
            prev_key = self._kv_prefix_hook_recipe_scope_key
            self._kv_prefix_hook_recipe_scope_key = recipe_scope_key
            if prev_key is not None and prev_key != recipe_scope_key:
                self._kv_prefix_idle_input = None
                kv_hook = self._kv_prefix_hook
                kv_scope = self._kv_prefix_hook_scope
                if kv_hook is not None and kv_scope is not None:
                    revoke_fn = getattr(kv_hook, "revoke_now", None)
                    if callable(revoke_fn):
                        pending_revoke = (revoke_fn, kv_scope)
        if pending_revoke is not None:
            pending_revoke[0](pending_revoke[1])

    def kv_prefix_status_summary(self, *, authorized_scope: Any) -> dict[str, object]:
        """Return strictly read-only, ``RecipeScope``-authorized KV prewarm status.

        Foreign scopes receive ``status="unauthorized_scope"`` with zero leaked
        counts, digests, or calibration metrics (``S-KV-CROSS-SCOPE``).
        """
        caller_key = self._normalize_authorized_scope(authorized_scope)
        with self._lock:
            kv_hook = self._kv_prefix_hook
            kv_owner_key = self._kv_prefix_hook_recipe_scope_key
        if kv_hook is None:
            return {
                "status": "unbound",
                "authorized": True,
                "enabled": False,
                "lease_state": "idle",
                "has_gate": False,
                "calibration": None,
            }
        if kv_owner_key is None or kv_owner_key != caller_key:
            return {
                "status": "unauthorized_scope",
                "authorized": False,
                "enabled": False,
                "lease_state": "masked",
                "has_gate": False,
                "calibration": None,
            }
        summary_fn = getattr(kv_hook, "status_summary", None)
        if callable(summary_fn):
            try:
                raw_summary = summary_fn()
            except PermissionError:
                return {
                    "status": "owner_thread_unavailable",
                    "authorized": True,
                    "enabled": False,
                    "lease_state": "idle",
                    "has_gate": False,
                    "calibration": None,
                }
            if isinstance(raw_summary, Mapping):
                out = dict(raw_summary)
                out["status"] = "ok"
                out["authorized"] = True
                return out
        return {
            "status": "ok",
            "authorized": True,
            "enabled": bool(getattr(kv_hook, "enabled", False)),
            "lease_state": "idle",
            "has_gate": False,
            "calibration": None,
        }

    def reprompt_hooks_status_summary(self, *, authorized_scope: Any) -> dict[str, object]:
        """Return strictly read-only, non-mutating, ``RecipeScope``-authorized hook counters."""
        try:
            caller_key = self._normalize_authorized_scope(authorized_scope)
        except ValueError:
            return {
                "status": "unauthorized_scope",
                "authorized": False,
                "active_watches": 0,
                "pending_wakeups": 0,
                "delivered_wakeups": 0,
                "expired_watches": 0,
                "task_dag_nodes": 0,
                "recipe_count": 0,
                "dispatched_hooks": 0,
            }
        with self._lock:
            kv_owner_key = self._kv_prefix_hook_recipe_scope_key
            recipe_engine = self._recipe_engine
            recipe_scope = getattr(recipe_engine, "scope", None) if recipe_engine is not None else None
            recipe_owner_key: str | None = None
            if recipe_scope is not None:
                key_fn = getattr(recipe_scope, "key", None)
                if callable(key_fn):
                    raw_key = key_fn()
                    if isinstance(raw_key, str):
                        recipe_owner_key = raw_key
            if (kv_owner_key is not None and kv_owner_key != caller_key) or (
                recipe_owner_key is not None and recipe_owner_key != caller_key
            ):
                return {
                    "status": "unauthorized_scope",
                    "authorized": False,
                    "active_watches": 0,
                    "pending_wakeups": 0,
                    "delivered_wakeups": 0,
                    "expired_watches": 0,
                    "task_dag_nodes": 0,
                    "recipe_count": 0,
                    "dispatched_hooks": 0,
                }
            dag = self._dag
            dag_nodes = len(dag.nodes) if dag is not None else 0
            raw_recipe_count = getattr(recipe_engine, "recipe_count", 0) if recipe_engine is not None else 0
            recipe_count = raw_recipe_count if type(raw_recipe_count) is int and raw_recipe_count >= 0 else 0
            return {
                "status": "ok",
                "authorized": True,
                "active_watches": len(self._watches),
                "pending_wakeups": len(self._mailbox),
                "delivered_wakeups": self._delivered_wakeups_count,
                "expired_watches": self._expired_watches_count,
                "task_dag_nodes": dag_nodes,
                "recipe_count": recipe_count,
                "dispatched_hooks": self._dispatched_hooks_count,
            }

    def set_kv_prefix_idle_input(
        self,
        selection: Any,
        policy: Any,
        decision: Any,
        *,
        turn: int | None = None,
    ) -> None:
        """Supply the latest authorized ``(selection, policy, decision[, turn])`` for idle ticks."""
        with self._lock:
            self._kv_prefix_idle_input = (
                (selection, policy, decision)
                if turn is None
                else (selection, policy, decision, turn)
            )

    def reprompt_recipe(
        self,
        *,
        principal: str,
        project: str,
        goal: str,
        line: str,
    ) -> str:
        """Execute one bounded ``/hooks`` / ``reprompt_recipe`` command.

        Read-only ``list`` / ``explain`` and malformed commands perform ZERO
        journal writes or engine allocations (R1 BLOCKING 3).
        """
        import re as _re
        import shlex

        from .reprompt_recipes import KINDS, RecipeScope

        if not isinstance(line, str) or len(line) > 4096 or len(line.encode("utf-8")) > 4096:
            raise ValueError("command byte bound")
        try:
            parts = shlex.split(line)
        except ValueError:
            raise ValueError("invalid hooks syntax") from None
        if not parts or parts[0] not in ("/hooks", "reprompt_recipe"):
            raise ValueError("expected hooks command")
        project_digest = _opaque_project_key(project)
        scope = RecipeScope(principal, project_digest, goal)
        scope_key = scope.key()
        if len(parts) == 3 and parts[1] == "explain":
            target = parts[2]
            with self._lock:
                kv_name = self._kv_prefix_hook_name
                kv_hook = self._kv_prefix_hook
                kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                kv_scope_ok = kv_owner_key is None or kv_owner_key == scope_key
            if kv_name is not None and target == kv_name and kv_scope_ok:
                status = "enabled" if (kv_hook is not None and getattr(kv_hook, "enabled", False)) else "disabled"
                return (
                    f"{kv_name} when_idle_prewarm_prefix ({status}): "
                    "P4 calibrated confidence and precision >= 0.975 with FDR < 0.025. "
                    "Fresh NORMAL/low idle admission and current staged prefix required. "
                    "Pin existing checkpoint only (sonder.runtime.kv_prefix_hint/1). TTL <= 15000 ms."
                )
            if target not in KINDS:
                raise ValueError("unknown recipe kind")
            explanations = {
                "when_all_ready_wave_done": "Capture the next ready wave and notify when every captured task succeeds.",
                "when_critical_blocker_cleared": "Notify when the selected critical blocker becomes dependency-ready or succeeds.",
                "when_verifier_gate_fails_twice": "Suggest human review after two consecutive distinct failed verifier attempts. A success resets the count.",
                "periodic_goal_checkpoint": "Notify once after the configured logical tick interval. Missed intervals coalesce.",
                "when_idle_prewarm_prefix": "P4 calibrated confidence and precision >= 0.975 with FDR < 0.025. Fresh NORMAL/low idle admission and current staged prefix required. Pin existing checkpoint only (sonder.runtime.kv_prefix_hint/1). TTL <= 15000 ms.",
            }
            return explanations[target]
        if len(parts) == 2 and parts[1] == "list":
            with self._lock:
                engine = self._recipe_engine
                kv_name = self._kv_prefix_hook_name
                kv_hook = self._kv_prefix_hook
                kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                kv_scope_ok = kv_owner_key is None or kv_owner_key == scope_key
                if engine is None:
                    base = "No recipes registered."
                else:
                    epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
                    list_fn = getattr(engine, "list", None)
                    base = str(list_fn(scope, epochs)) if callable(list_fn) else "No recipes registered."
            if kv_name is not None and kv_hook is not None and kv_scope_ok and getattr(kv_hook, "enabled", False):
                kv_line = f"{kv_name} when_idle_prewarm_prefix enabled"
                return kv_line if base == "No recipes registered." else f"{base}\n{kv_line}"
            return base
        if len(parts) == 3 and parts[1] == "remove":
            name = parts[2]
            with self._lock:
                is_kv_target = self._kv_prefix_hook_name is not None and name == self._kv_prefix_hook_name
                kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                kv_scope_ok = kv_owner_key is None or kv_owner_key == scope_key
                has_engine = self._recipe_engine is not None
                if is_kv_target and not kv_scope_ok:
                    raise PermissionError("recipe scope mismatch")
            # Execute the authorized recipe engine mutation FIRST so a
            # PermissionError cannot clear hook state or invoke revoke_now.
            engine_result: str | None = None
            if has_engine:
                engine_result = str(
                    self._mutate_recipes(
                        principal,
                        project_digest,
                        goal,
                        lambda eng, sc, ep: eng.command(sc, ep, line),
                    )
                )
            matched_kv = False
            pending_revoke: tuple[Any, Any] | None = None
            with self._lock:
                if self._kv_prefix_hook_name is not None and name == self._kv_prefix_hook_name:
                    kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                    if kv_owner_key is not None and kv_owner_key != scope_key:
                        raise PermissionError("recipe scope mismatch")
                    matched_kv = True
                    kv_hook = self._kv_prefix_hook
                    kv_scope = self._kv_prefix_hook_scope
                    self._kv_prefix_hook_name = None
                    self._kv_prefix_idle_input = None
                    if kv_hook is not None and kv_scope is not None:
                        revoke_fn = getattr(kv_hook, "revoke_now", None)
                        if callable(revoke_fn):
                            pending_revoke = (revoke_fn, kv_scope)
            # Always invoke revocation callback strictly OUTSIDE self._lock.
            if pending_revoke is not None:
                pending_revoke[0](pending_revoke[1])
            if engine_result is not None:
                return engine_result
            return "Recipe removed." if matched_kv else "Recipe unavailable."
        elif not (4 <= len(parts) <= 7 and parts[1] == "add" and parts[3] in KINDS):
            raise ValueError("use hooks list, add, explain or remove")
        if len(parts) >= 4 and parts[1] == "add" and parts[3] == "when_idle_prewarm_prefix":
            if len(parts) != 4 or _re.fullmatch(r"[A-Za-z0-9_-]{1,32}", parts[2]) is None:
                raise ValueError("invalid prewarm hook name or options")
            with self._lock:
                kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                if kv_owner_key is not None and kv_owner_key != scope_key:
                    raise PermissionError("recipe scope mismatch")
            # Perform authorized recipe engine mutation FIRST so a foreign
            # scope raises PermissionError before any hook state changes or
            # revoke_now calls occur.
            res = str(
                self._mutate_recipes(
                    principal,
                    project_digest,
                    goal,
                    lambda eng, sc, ep: eng.command(sc, ep, line),
                )
            )
            old_revoke: tuple[Any, Any] | None = None
            with self._lock:
                kv_owner_key = self._kv_prefix_hook_recipe_scope_key
                if kv_owner_key is not None and kv_owner_key != scope_key:
                    # Roll back the newly added recipe before raising PermissionError.
                    mismatch = True
                else:
                    mismatch = False
                    prev_name = self._kv_prefix_hook_name
                    prev_scope_key = self._kv_prefix_hook_recipe_scope_key
                    prev_idle_input = self._kv_prefix_idle_input
                    kv_hook = self._kv_prefix_hook
                    kv_scope = self._kv_prefix_hook_scope
                    if prev_name is not None and prev_name != parts[2]:
                        if kv_hook is not None and kv_scope is not None:
                            revoke_fn = getattr(kv_hook, "revoke_now", None)
                            if callable(revoke_fn):
                                old_revoke = (revoke_fn, kv_scope)
                        self._kv_prefix_hook_name = None
                        self._kv_prefix_idle_input = None
            if mismatch:
                try:
                    self._mutate_recipes(
                        principal,
                        project_digest,
                        goal,
                        lambda eng, sc, ep: eng.command(sc, ep, f"/hooks remove {parts[2]}"),
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise PermissionError("recipe scope mismatch")
            if old_revoke is not None:
                old_revoke[0](old_revoke[1])
            try:
                if kv_hook is not None and kv_scope is not None:
                    kv_hook.command(f"/hooks add {parts[2]} when_idle_prewarm_prefix", kv_scope)
            except BaseException:
                # Roll back the newly committed recipe ONLY when it was newly added;
                # on a failed re-add of the same name, keep the prior recipe intact.
                if prev_name != parts[2]:
                    try:
                        self._mutate_recipes(
                            principal,
                            project_digest,
                            goal,
                            lambda eng, sc, ep: eng.command(sc, ep, f"/hooks remove {parts[2]}"),
                        )
                    except Exception:  # noqa: BLE001
                        pass
                if kv_hook is not None and kv_scope is not None:
                    rollback_revoke = getattr(kv_hook, "revoke_now", None)
                    if callable(rollback_revoke):
                        rollback_revoke(kv_scope)
                    if prev_name is not None:
                        try:
                            kv_hook.command(
                                f"/hooks add {prev_name} when_idle_prewarm_prefix",
                                kv_scope,
                            )
                        except Exception:
                            prev_name = None
                with self._lock:
                    self._kv_prefix_hook_name = prev_name
                    self._kv_prefix_hook_recipe_scope_key = prev_scope_key
                    self._kv_prefix_idle_input = prev_idle_input
                raise
            with self._lock:
                self._kv_prefix_hook_name = parts[2]
                self._kv_prefix_hook_recipe_scope_key = scope_key
            return res
        return str(
            self._mutate_recipes(
                principal,
                project_digest,
                goal,
                lambda eng, sc, ep: eng.command(sc, ep, line),
            )
        )

    def observe_recipes(
        self,
        *,
        principal: str,
        project: str,
        goal: str,
        snapshot: object,
        tick: int,
    ) -> tuple[object, ...]:
        """Observe one committed task snapshot in the journaled recipe engine."""
        return tuple(
            self._mutate_recipes(
                principal,
                _opaque_project_key(project),
                goal,
                lambda eng, scope, epochs: eng.observe(scope, epochs, snapshot, tick=tick),
            )
        )

    def recipe_verifier_result(
        self,
        *,
        principal: str,
        project: str,
        goal: str,
        recipe_id: str,
        task_id: str,
        attempt: int,
        passed: bool,
        summary: str = "",
    ) -> tuple[object, ...]:
        """Record one verifier attempt result in the journaled recipe engine."""
        return tuple(
            self._mutate_recipes(
                principal,
                _opaque_project_key(project),
                goal,
                lambda eng, scope, epochs: eng.verifier_result(
                    scope,
                    epochs,
                    recipe_id,
                    task_id=task_id,
                    attempt=attempt,
                    passed=passed,
                    summary=summary,
                ),
            )
        )

    def recipe_checkpoint_tick(
        self,
        *,
        principal: str,
        project: str,
        goal: str,
        tick: int,
    ) -> tuple[object, ...]:
        """Advance logical tick for periodic goal checkpoints transactionally."""
        return tuple(
            self._mutate_recipes(
                principal,
                _opaque_project_key(project),
                goal,
                lambda eng, scope, epochs: eng.checkpoint_tick(scope, epochs, tick=tick),
            )
        )

    def actionable_next_snapshot(
        self,
        ledger: LedgerLike | None = None,
        *,
        p6_commands: Sequence[tuple[str, int]] = (),
    ) -> dict[str, object]:
        """Strictly read-only snapshot for ``/tasks --next`` and ``status --next``.

        Never calls ``peek_idle_envelope``, ``ack_wakeup``, or mutates epochs.
        """
        from .task_reprompt_hooks import (
            COMMANDS,
            ActionableNextView,
            TaskRePromptHookBridge,
            _opaque,
            format_actionable_next_panel,
        )

        with self._lock:
            epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
            hooks = self._task_hooks
            if isinstance(hooks, TaskRePromptHookBridge):
                view = hooks.snapshot_view(ledger, p6_commands=p6_commands)
            else:
                safe_cmds = tuple(
                    (a, s)
                    for a, s in p6_commands[:3]
                    if a in COMMANDS and type(s) is int and 0 <= s <= 2047
                )
                view = ActionableNextView(
                    active_ids=(),
                    ready_ids=(),
                    blocked_summary=(),
                    blocked_count=0,
                    dispatch_wave=(),
                    p6_commands=safe_cmds,
                    watch_ids=tuple(_opaque(wid)[:8] for wid in sorted(self._watches)[:4]),
                    watch_count=len(self._watches),
                    epochs=epochs,
                )
        return {
            "view": view.to_redacted_dict(),
            "panel": format_actionable_next_panel(view),
            "epochs": epochs,
        }

    @staticmethod
    def read_published_actionable_next(
        journal_path: Path | str,
        *,
        ledger: LedgerLike | None = None,
        p6_commands: Sequence[tuple[str, int]] = (),
    ) -> dict[str, object] | None:
        """Strictly read-only inspection of a persisted journal without opening a writer."""
        from .task_reprompt_hooks import (
            COMMANDS,
            ActionableNextView,
            TaskRePromptHookBridge,
            _opaque,
            format_actionable_next_panel,
        )

        target = Path(journal_path)
        if not target.exists():
            return None
        try:
            persisted = RePromptJournal(target).load()
        except (JournalError, OSError, ValueError):
            return None
        if not isinstance(persisted, Mapping):
            return None
        raw_epochs = persisted.get("epochs")
        if isinstance(raw_epochs, Mapping):
            ep = (
                int(raw_epochs.get("root_epoch", 0)) if type(raw_epochs.get("root_epoch", 0)) is int else 0,
                int(raw_epochs.get("dag_epoch", 0)) if type(raw_epochs.get("dag_epoch", 0)) is int else 0,
                int(raw_epochs.get("cancel_epoch", 0)) if type(raw_epochs.get("cancel_epoch", 0)) is int else 0,
            )
        else:
            ep = (0, 0, 0)
        safe_cmds = tuple(
            (a, s)
            for a, s in p6_commands[:3]
            if a in COMMANDS and type(s) is int and 0 <= s <= 2047
        )
        raw_hooks = persisted.get("task_hooks")
        if raw_hooks is not None:
            try:
                bridge = TaskRePromptHookBridge.from_payload(raw_hooks)
            except ValueError:
                return None
            view = bridge.snapshot_view(ledger, p6_commands=safe_cmds)
        else:
            raw_watches = persisted.get("watches")
            watch_ids: list[str] = []
            if isinstance(raw_watches, list):
                for entry in raw_watches:
                    spec = entry.get("spec") if isinstance(entry, Mapping) else None
                    wid = spec.get("watch_id") if isinstance(spec, Mapping) else None
                    if isinstance(wid, str) and wid:
                        watch_ids.append(_opaque(wid)[:8])
            view = ActionableNextView(
                active_ids=(),
                ready_ids=(),
                blocked_summary=(),
                blocked_count=0,
                dispatch_wave=(),
                p6_commands=safe_cmds,
                watch_ids=tuple(sorted(watch_ids)[:4]),
                watch_count=len(watch_ids),
                epochs=ep,
            )
        return {
            "available": True,
            "reason": "published_journal",
            "view": view.to_redacted_dict(),
            "panel": format_actionable_next_panel(view),
            "epochs": ep,
        }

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
                self._mailbox_seq.pop(msg.wakeup_id, None)
                if self._inflight_wakeup_id == msg.wakeup_id:
                    self._inflight_wakeup_id = None
            else:
                kept.append(msg)
        self._mailbox = kept
        return removed

    def set_workspace_root(self, path: Path | str | None) -> None:
        new_root = Path(path) if path else None
        new_anchor = _capture_root_safely(new_root)
        with self._lock:
            new_root_ep = self._root_epoch + 1
            stale_ids = [
                wid for wid, state in self._watches.items() if state.spec.kind == "file"
            ]
            stale_set = set(stale_ids)
            next_hooks: object | None = None
            if self._task_hooks is not None:
                clone_fn = getattr(self._task_hooks, "clone", None)
                next_hooks = clone_fn() if callable(clone_fn) else self._task_hooks
                sync_root = getattr(next_hooks, "sync_root_epoch", None)
                if callable(sync_root):
                    sync_root(new_root_ep)
            next_recipes: object | None = None
            if self._recipe_engine is not None:
                r_clone = getattr(self._recipe_engine, "clone", None)
                next_recipes = r_clone() if callable(r_clone) else self._recipe_engine
                r_sync_root = getattr(next_recipes, "sync_root_epoch", None)
                if callable(r_sync_root):
                    new_proj_digest = _opaque_project_key(str(new_root) if new_root else "default")
                    r_sync_root(new_root_ep, new_project=new_proj_digest)
                else:
                    next_recipes = self._clone_and_sync_recipes_locked((new_root_ep, self._dag_epoch, self._cancel_epoch))
            if self._journal is not None:
                kept_watches = {wid: ws for wid, ws in self._watches.items() if wid not in stale_set}
                kept_mono = {wid: tm for wid, tm in self._watch_mono.items() if wid not in stale_set}
                dag_copy = _safe_dag_copy(self._dag)
                if dag_copy is not None:
                    for wid in stale_ids:
                        dag_copy.release(wid)
                payload = self._build_journal_payload_locked(
                    root_epoch=new_root_ep,
                    dag=dag_copy,
                    use_dag_override=True,
                    watches=kept_watches,
                    watch_mono=kept_mono,
                    mailbox=(),
                    mailbox_meta={},
                    mailbox_seq={},
                    anchor_digest=_root_anchor_digest(new_anchor),
                    task_hooks_override=next_hooks,
                    use_task_hooks_override=True,
                    recipes_override=next_recipes,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
                self._workspace_root = new_root
                self._workspace_anchor = new_anchor
                self._root_epoch = new_root_ep
                self._task_hooks = next_hooks
                self._recipe_engine = next_recipes
                self._dag = dag_copy
                self._watches = kept_watches
                self._watch_mono = kept_mono
                for wid in stale_ids:
                    self._auto_watch_ids.discard(wid)
                self._mailbox.clear()
                self._mailbox_meta.clear()
                self._mailbox_seq.clear()
                self._inflight_wakeup_id = None
                return
            self._workspace_root = new_root
            self._workspace_anchor = new_anchor
            self._root_epoch = new_root_ep
            self._task_hooks = next_hooks
            self._recipe_engine = next_recipes
            for wid in stale_ids:
                self._watches.pop(wid, None)
                self._watch_mono.pop(wid, None)
                self._auto_watch_ids.discard(wid)
                if self._dag is not None:
                    self._dag.release(wid)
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
                    self.add_task_watch(target.handle, subgoal_id=target.subgoal_id, _automatic=True)
                elif target.kind == "file":
                    with self._lock:
                        ws_root = self._workspace_root
                    if ws_root is None or turn.workspace_root is None:
                        return False
                    if os.path.normcase(os.path.realpath(str(ws_root))) != os.path.normcase(
                        os.path.realpath(str(turn.workspace_root))
                    ):
                        return False
                    self.add_file_watch(target.handle, subgoal_id=target.subgoal_id, _automatic=True)
                else:
                    # Exact PR/run watches require a branch+head resolver; fail closed without one.
                    return False
            except (ValueError, TypeError, OSError):
                return False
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
            self._assert_journal_live_locked()
            cur = self._tracker.policy
            validated_policy = RePromptPolicy(
                max_reprompts=cur.max_reprompts if max_reprompts is None else max_reprompts,
                max_wall_seconds=cur.max_wall_seconds,
                cooldown_seconds=cur.cooldown_seconds,
                max_consecutive_no_progress=cur.max_consecutive_no_progress,
                max_consecutive_failures=cur.max_consecutive_failures,
                mode=cur.mode if mode is None else mode,
            ).normalized()
            if self._journal is not None:
                payload = self._build_journal_payload_locked(armed=(validated_policy.mode != "off"))
                self._commit_journal_locked(payload)
            self._tracker.arm(
                safe_objective,
                max_reprompts=validated_policy.max_reprompts,
                mode=validated_policy.mode,
                now=ts,
            )
            self._repair_active = False
            self._last_flake_probability = None
            return self._tracker.status_dict(now=ts)

    def pause(self, reason: str = "paused") -> dict[str, object]:
        with self._lock:
            self._assert_journal_live_locked()
            self._tracker.pause(self._scrub(reason))
            return self._tracker.status_dict(now=self._now())

    def resume(self, *, now: float | None = None) -> dict[str, object]:
        ts = self._now(now)
        with self._lock:
            self._assert_journal_live_locked()
            self._tracker.resume(now=ts)
            return self._tracker.status_dict(now=ts)

    def _clone_and_mutate_hooks_locked(self, action: str) -> object | None:
        hooks = self._task_hooks
        if hooks is None:
            return None
        clone_fn = getattr(hooks, "clone", None)
        target = clone_fn() if callable(clone_fn) else hooks
        mut_fn = getattr(target, action, None)
        if callable(mut_fn):
            mut_fn()
        return target

    def cancel(self) -> dict[str, object]:
        with self._lock:
            new_cancel_ep = self._cancel_epoch + 1
            if self._journal is not None:
                dag_copy = _safe_dag_copy(self._dag)
                if dag_copy is not None:
                    for wid in tuple(self._watches):
                        dag_copy.release(wid)
                next_hooks = self._clone_and_mutate_hooks_locked("cancel")
                next_recipes = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, self._dag_epoch, new_cancel_ep)
                )
                payload = self._build_journal_payload_locked(
                    cancel_epoch=new_cancel_ep,
                    armed=False,
                    dag=dag_copy,
                    use_dag_override=True,
                    watches={},
                    watch_mono={},
                    mailbox=(),
                    mailbox_meta={},
                    mailbox_seq={},
                    task_hooks_override=next_hooks,
                    use_task_hooks_override=True,
                    recipes_override=next_recipes,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
                self._task_hooks = next_hooks
                self._recipe_engine = next_recipes
                self._tracker.cancel()
                self._cancel_epoch = new_cancel_ep
                self._dag = dag_copy
                self._watches.clear()
                self._watch_mono.clear()
                self._auto_watch_ids.clear()
                self._mailbox.clear()
                self._mailbox_meta.clear()
                self._mailbox_seq.clear()
                self._inflight_wakeup_id = None
                self._polling_watch_ids.clear()
                self._planner_context = ()
                self._last_ci_action = None
                self._last_retry_used = False
                self._repair_active = False
                self._last_flake_probability = None
                return self._status_with_planner_locked(now=self._now())
            self._tracker.cancel()
            self._cancel_epoch = new_cancel_ep
            if self._task_hooks is not None:
                cancel_fn = getattr(self._task_hooks, "cancel", None)
                if callable(cancel_fn):
                    cancel_fn()
            if self._recipe_engine is not None:
                self._recipe_engine = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, self._dag_epoch, new_cancel_ep)
                )
            removed_auto_ids = set(self._auto_watch_ids)
            for wid in tuple(self._auto_watch_ids):
                self._watches.pop(wid, None)
                self._watch_mono.pop(wid, None)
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
            new_dag_ep = self._dag_epoch + 1
            old_dag_ids = {
                wid for wid, state in self._watches.items() if state.spec.subgoal_id
            }
            if self._journal is not None:
                kept_watches = {wid: ws for wid, ws in self._watches.items() if wid not in old_dag_ids}
                kept_mono = {wid: tm for wid, tm in self._watch_mono.items() if wid not in old_dag_ids}
                next_hooks = self._clone_and_mutate_hooks_locked("bump_dag")
                next_recipes = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, new_dag_ep, self._cancel_epoch)
                )
                payload = self._build_journal_payload_locked(
                    dag_epoch=new_dag_ep,
                    dag=dag,
                    use_dag_override=True,
                    watches=kept_watches,
                    watch_mono=kept_mono,
                    mailbox=(),
                    mailbox_meta={},
                    mailbox_seq={},
                    task_hooks_override=next_hooks,
                    use_task_hooks_override=True,
                    recipes_override=next_recipes,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
                self._task_hooks = next_hooks
                self._recipe_engine = next_recipes
                self._dag_epoch = new_dag_ep
                self._watches = kept_watches
                self._watch_mono = kept_mono
                for wid in old_dag_ids:
                    self._auto_watch_ids.discard(wid)
                self._mailbox.clear()
                self._mailbox_meta.clear()
                self._mailbox_seq.clear()
                self._inflight_wakeup_id = None
                self._dag = dag
                self._planner_context = ()
                self._last_ci_action = None
                self._last_retry_used = False
                self._repair_active = False
                self._last_flake_probability = None
                return dag.status_dict()
            self._dag_epoch = new_dag_ep
            if self._task_hooks is not None:
                bump_fn = getattr(self._task_hooks, "bump_dag", None)
                if callable(bump_fn):
                    bump_fn()
            if self._recipe_engine is not None:
                self._recipe_engine = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, new_dag_ep, self._cancel_epoch)
                )
            for wid in old_dag_ids:
                self._watches.pop(wid, None)
                self._watch_mono.pop(wid, None)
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
            new_dag_ep = self._dag_epoch + 1
            old_dag_ids = {
                wid for wid, state in self._watches.items() if state.spec.subgoal_id
            }
            if self._journal is not None:
                kept_watches = {wid: ws for wid, ws in self._watches.items() if wid not in old_dag_ids}
                kept_mono = {wid: tm for wid, tm in self._watch_mono.items() if wid not in old_dag_ids}
                next_hooks = self._clone_and_mutate_hooks_locked("bump_dag")
                next_recipes = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, new_dag_ep, self._cancel_epoch)
                )
                payload = self._build_journal_payload_locked(
                    dag_epoch=new_dag_ep,
                    dag=None,
                    use_dag_override=True,
                    watches=kept_watches,
                    watch_mono=kept_mono,
                    mailbox=(),
                    mailbox_meta={},
                    mailbox_seq={},
                    task_hooks_override=next_hooks,
                    use_task_hooks_override=True,
                    recipes_override=next_recipes,
                    use_recipes_override=True,
                )
                self._commit_journal_locked(payload)
                self._task_hooks = next_hooks
                self._recipe_engine = next_recipes
                self._dag_epoch = new_dag_ep
                self._watches = kept_watches
                self._watch_mono = kept_mono
                for wid in old_dag_ids:
                    self._auto_watch_ids.discard(wid)
                self._mailbox.clear()
                self._mailbox_meta.clear()
                self._mailbox_seq.clear()
                self._inflight_wakeup_id = None
                self._dag = None
                self._planner_context = ()
                self._last_ci_action = None
                self._last_retry_used = False
                self._repair_active = False
                self._last_flake_probability = None
                return
            self._dag_epoch = new_dag_ep
            if self._task_hooks is not None:
                bump_fn = getattr(self._task_hooks, "bump_dag", None)
                if callable(bump_fn):
                    bump_fn()
            if self._recipe_engine is not None:
                self._recipe_engine = self._clone_and_sync_recipes_locked(
                    (self._root_epoch, new_dag_ep, self._cancel_epoch)
                )
            for wid in old_dag_ids:
                self._watches.pop(wid, None)
                self._watch_mono.pop(wid, None)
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

    def _register_watch_locked(self, spec: WaitWatchSpec, *, automatic: bool = False) -> None:
        self._ensure_capacity_locked()
        mono_now = self._mono_now()
        watch_mono = (mono_now + spec.timeout_seconds, mono_now + spec.delay_seconds)
        new_claims = self._auto_claims
        if automatic:
            digest = _auto_claim_digest(spec)
            if digest in new_claims or len(new_claims) >= _MAX_AUTO_CLAIMS:
                raise ValueError("automatic watch budget or deduplication limit")
            new_claims = (*new_claims, digest)
        if self._journal is not None:
            dag_copy = _safe_dag_copy(self._dag) if spec.subgoal_id else self._dag
            if spec.subgoal_id:
                if dag_copy is None:
                    raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
                dag_copy.bind(spec.subgoal_id, spec)
            prospective_watches = dict(self._watches)
            prospective_watches[spec.watch_id] = _WatchState(spec=spec)
            prospective_mono = dict(self._watch_mono)
            prospective_mono[spec.watch_id] = watch_mono
            prev_auto = spec.watch_id in self._auto_watch_ids
            if automatic:
                self._auto_watch_ids.add(spec.watch_id)
            try:
                payload = self._build_journal_payload_locked(
                    dag=dag_copy,
                    use_dag_override=True,
                    watches=prospective_watches,
                    watch_mono=prospective_mono,
                    auto_claims=new_claims,
                )
                self._commit_journal_locked(payload)
            except BaseException:
                if automatic and not prev_auto:
                    self._auto_watch_ids.discard(spec.watch_id)
                raise
            self._dag = dag_copy
            self._watches = prospective_watches
            self._watch_mono = prospective_mono
            self._auto_claims = new_claims
            return
        if spec.subgoal_id:
            if self._dag is None:
                raise ValueError("subgoal_id requires an active DAG (call set_dag first)")
            self._dag.bind(spec.subgoal_id, spec)
        self._watches[spec.watch_id] = _WatchState(spec=spec)
        self._watch_mono[spec.watch_id] = watch_mono
        if automatic:
            self._auto_watch_ids.add(spec.watch_id)
            self._auto_claims = new_claims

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
            self._register_watch_locked(spec)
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
        _automatic: bool = False,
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
            self._register_watch_locked(spec, automatic=_automatic)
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
        _automatic: bool = False,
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
            self._register_watch_locked(spec, automatic=_automatic)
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
        if effective_timeout > MAX_TIMER_DELAY_SECONDS or not (delay < effective_timeout):
            raise ValueError(
                f"timer delay_seconds ({delay}) must be strictly less than "
                f"timeout_seconds ({effective_timeout}) and at most {MAX_TIMER_DELAY_SECONDS}"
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
            self._register_watch_locked(spec)
        self._maybe_start_watcher()
        return spec

    def cancel_watch(self, watch_id: str) -> int:
        with self._lock:
            new_cancel_ep = self._cancel_epoch + 1
            if self._journal is not None:
                if watch_id == "all":
                    removed_ids = list(self._watches)
                    dag_copy = _safe_dag_copy(self._dag)
                    if dag_copy is not None:
                        for wid in removed_ids:
                            dag_copy.release(wid)
                    kept_mb = [m for m in self._mailbox if not m.watch_id]
                    kept_meta = {m.wakeup_id: self._mailbox_meta[m.wakeup_id] for m in kept_mb if m.wakeup_id in self._mailbox_meta}
                    kept_seq = {m.wakeup_id: self._mailbox_seq[m.wakeup_id] for m in kept_mb if m.wakeup_id in self._mailbox_seq}
                    payload = self._build_journal_payload_locked(
                        cancel_epoch=new_cancel_ep,
                        dag=dag_copy,
                        use_dag_override=True,
                        watches={},
                        watch_mono={},
                        mailbox=kept_mb,
                        mailbox_meta=kept_meta,
                        mailbox_seq=kept_seq,
                    )
                    self._commit_journal_locked(payload)
                    self._cancel_epoch = new_cancel_ep
                    self._dag = dag_copy
                    self._watches.clear()
                    self._watch_mono.clear()
                    self._auto_watch_ids.clear()
                    self._mailbox = deque(kept_mb)
                    self._mailbox_meta = kept_meta
                    self._mailbox_seq = kept_seq
                    if self._inflight_wakeup_id not in kept_meta:
                        self._inflight_wakeup_id = None
                    return len(removed_ids)
                existed = watch_id in self._watches
                prospective_watches = {wid: ws for wid, ws in self._watches.items() if wid != watch_id}
                prospective_mono = {wid: tm for wid, tm in self._watch_mono.items() if wid != watch_id}
                dag_copy = _safe_dag_copy(self._dag)
                if existed and dag_copy is not None:
                    dag_copy.release(watch_id)
                kept_mb = [m for m in self._mailbox if m.watch_id != watch_id]
                kept_meta = {m.wakeup_id: self._mailbox_meta[m.wakeup_id] for m in kept_mb if m.wakeup_id in self._mailbox_meta}
                kept_seq = {m.wakeup_id: self._mailbox_seq[m.wakeup_id] for m in kept_mb if m.wakeup_id in self._mailbox_seq}
                payload = self._build_journal_payload_locked(
                    cancel_epoch=new_cancel_ep,
                    dag=dag_copy,
                    use_dag_override=True,
                    watches=prospective_watches,
                    watch_mono=prospective_mono,
                    mailbox=kept_mb,
                    mailbox_meta=kept_meta,
                    mailbox_seq=kept_seq,
                )
                self._commit_journal_locked(payload)
                self._cancel_epoch = new_cancel_ep
                self._dag = dag_copy
                self._watches = prospective_watches
                self._watch_mono = prospective_mono
                self._auto_watch_ids.discard(watch_id)
                self._mailbox = deque(kept_mb)
                self._mailbox_meta = kept_meta
                self._mailbox_seq = kept_seq
                if self._inflight_wakeup_id not in kept_meta:
                    self._inflight_wakeup_id = None
                return 1 if existed else 0
            self._cancel_epoch = new_cancel_ep
            if watch_id == "all":
                removed_ids = list(self._watches)
                self._watches.clear()
                self._watch_mono.clear()
                self._auto_watch_ids.clear()
                if self._dag is not None:
                    for wid in removed_ids:
                        self._dag.release(wid)
                self._purge_mailbox_locked(lambda msg, _meta: bool(msg.watch_id))
                return len(removed_ids)
            removed = self._watches.pop(watch_id, None) is not None
            self._watch_mono.pop(watch_id, None)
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
        persist: bool = True,
    ) -> bool:
        if msg.wakeup_id in self._seen_wakeup_ids:
            return False
        if len(self._mailbox) >= _MAX_MAILBOX:
            return False
        next_seq = self._outbox_seq + 1
        meta = (
            self._root_epoch,
            self._dag_epoch,
            self._cancel_epoch,
            subgoal_id,
            bool(is_auto),
            (msg.kind == "file") if is_file is None else bool(is_file),
        )
        if self._journal is not None and persist:
            prospective_mb = [*self._mailbox, msg]
            prospective_meta = dict(self._mailbox_meta)
            prospective_meta[msg.wakeup_id] = meta
            prospective_seq = dict(self._mailbox_seq)
            prospective_seq[msg.wakeup_id] = next_seq
            payload = self._build_journal_payload_locked(
                mailbox=prospective_mb,
                mailbox_meta=prospective_meta,
                mailbox_seq=prospective_seq,
                outbox_seq=next_seq,
            )
            self._commit_journal_locked(payload)
        self._seen_wakeup_ids[msg.wakeup_id] = None
        while len(self._seen_wakeup_ids) > _MAX_SEEN_WAKEUPS:
            self._seen_wakeup_ids.popitem(last=False)
        self._outbox_seq = next_seq
        self._mailbox.append(msg)
        self._mailbox_meta[msg.wakeup_id] = meta
        self._mailbox_seq[msg.wakeup_id] = next_seq
        return True

    def _commit_transition_locked(
        self,
        *,
        watch_id: str,
        msg: WakeupMessage,
        subgoal_id: str,
        is_file: bool,
        dag_copy: SubgoalDag | None,
        use_dag_override: bool,
    ) -> bool:
        if msg.wakeup_id in self._seen_wakeup_ids or len(self._mailbox) >= _MAX_MAILBOX:
            return False
        next_seq = self._outbox_seq + 1
        is_auto = watch_id in self._auto_watch_ids
        meta = (
            self._root_epoch,
            self._dag_epoch,
            self._cancel_epoch,
            subgoal_id,
            is_auto,
            is_file,
        )
        prospective_watches = {wid: ws for wid, ws in self._watches.items() if wid != watch_id}
        prospective_mono = {wid: tm for wid, tm in self._watch_mono.items() if wid != watch_id}
        if self._journal is not None:
            prospective_mb = [*self._mailbox, msg]
            prospective_meta = dict(self._mailbox_meta)
            prospective_meta[msg.wakeup_id] = meta
            prospective_seq = dict(self._mailbox_seq)
            prospective_seq[msg.wakeup_id] = next_seq
            payload = self._build_journal_payload_locked(
                dag=dag_copy,
                use_dag_override=use_dag_override,
                watches=prospective_watches,
                watch_mono=prospective_mono,
                mailbox=prospective_mb,
                mailbox_meta=prospective_meta,
                mailbox_seq=prospective_seq,
                outbox_seq=next_seq,
            )
            self._commit_journal_locked(payload)
        self._seen_wakeup_ids[msg.wakeup_id] = None
        while len(self._seen_wakeup_ids) > _MAX_SEEN_WAKEUPS:
            self._seen_wakeup_ids.popitem(last=False)
        self._outbox_seq = next_seq
        self._mailbox.append(msg)
        self._mailbox_meta[msg.wakeup_id] = meta
        self._mailbox_seq[msg.wakeup_id] = next_seq
        if use_dag_override:
            self._dag = dag_copy
        self._watches = prospective_watches
        self._watch_mono = prospective_mono
        self._auto_watch_ids.discard(watch_id)
        if msg.event == "wait.expired":
            self._expired_watches_count += 1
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
        due_probes: list[tuple[str, WaitWatchSpec, int, Path | None, WorkspaceRoot | None, int, int, int]] = []

        with self._lock:
            self._assert_journal_live_locked()
            mono_now = self._mono_now()
            ci_runner = self._ci_runner
            task_lookup = self._task_status_lookup
            ws_root = self._workspace_root
            ws_anchor = self._workspace_anchor
            snap_root_epoch = self._root_epoch
            snap_dag_epoch = self._dag_epoch
            snap_cancel_epoch = self._cancel_epoch
            for watch_id in list(self._watches):
                state = self._watches.get(watch_id)
                if state is None or watch_id in self._polling_watch_ids:
                    continue
                spec = state.spec
                if self._journal is not None and watch_id in self._watch_mono:
                    mono_exp, mono_timer = self._watch_mono[watch_id]
                    is_expired = mono_now >= mono_exp
                    is_timer_due = mono_now >= mono_timer
                else:
                    is_expired = ts >= (spec.armed_at + spec.timeout_seconds)
                    is_timer_due = ts >= (spec.armed_at + spec.delay_seconds)
                if is_expired:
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
                    dag_copy = _safe_dag_copy(self._dag) if (self._dag is not None and spec.subgoal_id) else self._dag
                    use_dag = self._dag is not None and bool(spec.subgoal_id)
                    if use_dag and dag_copy is not None:
                        dag_copy.release(watch_id)
                    if self._commit_transition_locked(
                        watch_id=watch_id,
                        msg=msg,
                        subgoal_id=spec.subgoal_id,
                        is_file=(spec.kind == "file"),
                        dag_copy=dag_copy,
                        use_dag_override=use_dag,
                    ):
                        emitted.append(msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                if spec.kind == "timer":
                    if is_timer_due:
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
                        use_dag = self._dag is not None and bool(spec.subgoal_id)
                        dag_copy = _safe_dag_copy(self._dag) if use_dag else self._dag
                        if use_dag and dag_copy is not None:
                            dag_upd = dag_copy.on_wakeup(msg, successful=True)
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
                        if self._commit_transition_locked(
                            watch_id=watch_id,
                            msg=msg,
                            subgoal_id=spec.subgoal_id,
                            is_file=False,
                            dag_copy=dag_copy,
                            use_dag_override=use_dag,
                        ):
                            emitted.append(msg)
                            if self._bound_facade is not None and self._bound_turn_id:
                                to_steer.append((self._bound_facade, self._bound_turn_id, msg))
                    continue

                # Respect poll_interval_seconds for external probes (monotonic for journal watches).
                if state.poll_count > 0:
                    use_mono_poll = self._journal is not None and watch_id in self._watch_mono
                    poll_elapsed = (
                        (mono_now - state.last_poll_mono)
                        if use_mono_poll
                        else (ts - state.last_poll_at)
                    )
                    if poll_elapsed < spec.poll_interval_seconds:
                        continue

                self._polling_watch_ids.add(watch_id)
                due_probes.append(
                    (
                        watch_id,
                        spec,
                        state.empty_seen_polls,
                        ws_root,
                        ws_anchor,
                        snap_root_epoch,
                        snap_dag_epoch,
                        snap_cancel_epoch,
                    )
                )

        # Run external probes strictly OUTSIDE self._lock.
        probe_results: list[tuple[str, str, object, int, int, int]] = []
        for watch_id, spec, empty_seen, probe_ws, probe_anchor, p_root_ep, p_dag_ep, p_cancel_ep in due_probes:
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
                            from sonder_runtime.domain.reprompt_bayes_dag import (
                                evaluate_ci_runs_bayes,
                            )

                            if spec.subgoal_id:
                                matrix = parse_matrix(
                                    raw_json,
                                    target_head_sha=spec.head_sha,
                                )
                                with self._lock:
                                    triage = classify(matrix, history=self._ci_history)
                            else:
                                with self._lock:
                                    triage = evaluate_ci_runs_bayes(
                                        raw_json,
                                        target_head_sha=spec.head_sha,
                                        history=self._ci_history,
                                        retry_used=empty_seen > 0,
                                    )
                                matrix = triage.matrix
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
                                triage_info = triage.as_dict()
                            elif matrix.status == "cancelled":
                                triage_info = triage.as_dict()
                        except (ValueError, TypeError, OverflowError):
                            triage_info = None
                    probe_results.append(
                        (watch_id, "ci", (verdict, summary, counts, triage_info, raw_json), p_root_ep, p_dag_ep, p_cancel_ep)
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
                    if probe_anchor is not None and not verify_workspace_root(probe_anchor):
                        probe_results.append(
                            (watch_id, "file", (False, None, "workspace root identity changed"), p_root_ep, p_dag_ep, p_cancel_ep)
                        )
                        continue
                    probe_res = _probe_confined_file(probe_ws, spec.relpath)
                    if probe_anchor is not None and not verify_workspace_root(probe_anchor):
                        probe_res = (False, None, "workspace root identity changed")
                    probe_results.append(
                        (watch_id, "file", probe_res, p_root_ep, p_dag_ep, p_cancel_ep)
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("watch probe error: %s", type(exc).__name__)
                probe_results.append((watch_id, "error", None, p_root_ep, p_dag_ep, p_cancel_ep))

        # Re-acquire lock to commit probe outcomes atomically.
        with self._lock:
            commit_mono = self._mono_now() if probe_results else 0.0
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
                state.last_poll_mono = commit_mono
                state.poll_count += 1
                pending_msg: WakeupMessage | None = None
                dag_successful: bool | None = None
                dag_failure_advice = ""
                dag_ci_raw_json: str | None = None

                if kind == "ci" and isinstance(result, tuple):
                    verdict, summary, counts = result[0], result[1], result[2]
                    triage_info = result[3] if len(result) > 3 and isinstance(result[3], dict) else None
                    dag_ci_raw_json = (
                        result[4]
                        if len(result) > 4 and isinstance(result[4], str) and spec.subgoal_id
                        else None
                    )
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
                    use_dag = self._dag is not None and dag_successful is not None and bool(spec.subgoal_id)
                    dag_copy = _safe_dag_copy(self._dag) if use_dag else self._dag
                    if use_dag and dag_copy is not None and dag_successful is not None:
                        dag_poll_used = False
                        if kind == "ci" and dag_ci_raw_json is not None:
                            try:
                                dag_update = dag_copy.ci_poll(
                                    spec.watch_id,
                                    dag_ci_raw_json,
                                    now=ts,
                                    history=self._ci_history,
                                )
                                dag_poll_used = True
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
                            except (ValueError, TypeError, OverflowError):
                                dag_poll_used = False
                            if dag_poll_used and not dag_successful:
                                dag_copy.record_failure_advice(
                                    spec.watch_id,
                                    dag_failure_advice or "watch completed without verified success",
                                    release=True,
                                )
                        if not dag_poll_used:
                            if dag_successful:
                                dag_update = dag_copy.on_wakeup(candidate_msg, successful=True)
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
                                dag_copy.record_failure_advice(
                                    spec.watch_id,
                                    dag_failure_advice or "watch completed without verified success",
                                    release=True,
                                )
                    if self._commit_transition_locked(
                        watch_id=watch_id,
                        msg=candidate_msg,
                        subgoal_id=spec.subgoal_id,
                        is_file=(spec.kind == "file"),
                        dag_copy=dag_copy,
                        use_dag_override=use_dag,
                    ):
                        emitted.append(candidate_msg)
                        if self._bound_facade is not None and self._bound_turn_id:
                            to_steer.append((self._bound_facade, self._bound_turn_id, candidate_msg))

        # Project steering and dispatch lifecycle hooks strictly OUTSIDE self._lock.
        for facade, turn_id, msg in to_steer:
            self._project_steering(facade, turn_id, msg)
        for msg in emitted:
            self._hooks.dispatch(msg.event, msg.as_dict())
            with self._lock:
                self._dispatched_hooks_count += 1
        with self._lock:
            kv_hook = self._kv_prefix_hook
            kv_input = self._kv_prefix_idle_input
        if kv_hook is not None and kv_input is not None and getattr(kv_hook, "enabled", False):
            try:
                if len(kv_input) == 4:
                    kv_hook.when_idle(kv_input[0], kv_input[1], kv_input[2], turn=kv_input[3])
                else:
                    kv_hook.when_idle(kv_input[0], kv_input[1], kv_input[2])
            except Exception as exc:  # noqa: BLE001
                logger.debug("kv prefix idle hook skipped: %s", type(exc).__name__)
        return tuple(emitted)

    def enqueue_wakeup(self, msg: WakeupMessage) -> bool:
        with self._lock:
            return self._enqueue_locked(msg)

    def peek_idle_wakeup(self) -> WakeupMessage | None:
        with self._lock:
            self._assert_journal_live_locked()
            if not self._mailbox:
                return None
            head = self._mailbox[0]
            self._inflight_wakeup_id = head.wakeup_id
            return head

    def peek_idle_envelope(self) -> tuple[WakeupMessage, int, tuple[int, int, int]] | None:
        """Return head wakeup alongside its durable sequence and current owner epochs."""
        with self._lock:
            self._assert_journal_live_locked()
            if not self._mailbox:
                return None
            head = self._mailbox[0]
            seq = self._mailbox_seq.get(head.wakeup_id, 0)
            epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
            self._inflight_wakeup_id = head.wakeup_id
            return head, seq, epochs

    def ack_wakeup(
        self,
        wakeup_id: str,
        *,
        epochs: tuple[int, int, int] | None = None,
        sequence: int | None = None,
    ) -> bool:
        with self._lock:
            if not self._mailbox:
                return False
            current_epochs = (self._root_epoch, self._dag_epoch, self._cancel_epoch)
            if epochs is not None and epochs != current_epochs:
                return False
            head = self._mailbox[0]
            if head.wakeup_id != wakeup_id:
                return False
            meta = self._mailbox_meta.get(wakeup_id)
            if meta is not None and meta[:3] != current_epochs and self._journal is not None:
                return False
            if sequence is not None and self._mailbox_seq.get(wakeup_id) != sequence:
                return False
            if self._journal is not None:
                kept_mb = list(self._mailbox)[1:]
                kept_meta = {k: v for k, v in self._mailbox_meta.items() if k != wakeup_id}
                kept_seq = {k: v for k, v in self._mailbox_seq.items() if k != wakeup_id}
                payload = self._build_journal_payload_locked(
                    mailbox=kept_mb,
                    mailbox_meta=kept_meta,
                    mailbox_seq=kept_seq,
                )
                self._commit_journal_locked(payload)
            self._mailbox.popleft()
            self._mailbox_meta.pop(wakeup_id, None)
            self._mailbox_seq.pop(wakeup_id, None)
            if self._inflight_wakeup_id == wakeup_id:
                self._inflight_wakeup_id = None
            self._delivered_wakeups_count += 1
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

            thread = owned_runtime_thread(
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
