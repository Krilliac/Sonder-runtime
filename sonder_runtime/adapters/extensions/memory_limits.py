"""Native memory limits for extension child processes.

The adapter deliberately exposes only enforcement, not RSS sampling.  A
 requested limit either gets attached to the child before it is admitted to
 the extension protocol, or startup fails.  Windows uses a Job Object process
 memory limit. Linux uses ``resource.prlimit`` for a hard address-space limit
 and a live systemd manager for descendant-owning process jobs; platforms
 without a native adapter remain explicitly unsupported.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import ntpath
import os
import re
import shutil
import subprocess
import time
from typing import Callable, Mapping, Protocol
from threading import Event, Lock, RLock


class ExtensionMemoryLimitError(RuntimeError):
    """A requested child memory limit could not be enforced."""


class ExtensionMemoryLimitUnsupported(ExtensionMemoryLimitError):
    """The current platform has no native enforcement adapter."""


class MemoryLimitToken(Protocol):
    def close(self) -> None: ...


class MemoryLimiter(Protocol):
    def apply(self, process: object, limit_bytes: int) -> MemoryLimitToken: ...


@dataclass(frozen=True, slots=True)
class ProcessContainmentResult:
    """Proof that a job-owned OS containment unit is empty."""

    complete: bool
    forced: bool = False
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PreparedProcessContainment:
    """Pre-execution argv/options plus the owning containment token."""

    argv: tuple[str, ...]
    launch_options: dict
    token: MemoryLimitToken | None = None
    post_attach_required: bool = False
    metadata: tuple[tuple[str, str], ...] = ()


class _WindowsJobToken:
    def __init__(self, handle, close_handle, *, identity="", terminate=None) -> None:
        self._handle = handle
        self._close_handle = close_handle
        self.identity = identity
        self._terminate = terminate
        self._quiescent_proved = False
        self._published = False
        self._lock = RLock()
        self._force_requested = Event()
        self._process_handles = []
        self._last_observation = None
        self._last_member_pids: tuple[int, ...] = ()
        self._last_member_images: tuple[tuple[int, str], ...] = ()
        self._member_images_by_pid: dict[int, str] = {}
        self._proof_failed = False

    @property
    def cleanup_observation(self):
        """Last bounded accounting/handle wait results, without PID inference."""
        return self._last_observation

    @staticmethod
    def _forced_cleanup_detail(member_images: tuple[tuple[int, str], ...]) -> str:
        parts = []
        for pid, image in member_images[:256]:
            basename = ntpath.basename(str(image)) or "?"
            safe_image = "".join(
                character if 32 <= ord(character) < 127 else "?"
                for character in basename
            )
            parts.append(f"{int(pid)}={safe_image[:128] or '?'}")
        return ("observed before forced cleanup: " + ",".join(parts))[:4096]

    def _remember_member_images(self, member_pids: tuple[int, ...], image_lookup) -> None:
        current = {}
        for pid in member_pids[:256]:
            image = self._member_images_by_pid.get(pid)
            if image is None:
                image = image_lookup(pid)
            current[pid] = image or "?"
        self._member_images_by_pid = current
        self._last_member_images = tuple((pid, current[pid]) for pid in member_pids[:256])

    def _observe(self):
        import ctypes
        from ctypes import wintypes

        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_longlong * 4),
                        ("faults", wintypes.DWORD), ("total", wintypes.DWORD),
                        ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]

        class Members(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD),
                        ("pids", ctypes.c_size_t * 256)]

        kernel = ctypes.windll.kernel32
        query = kernel.QueryInformationJobObject
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                          wintypes.DWORD, ctypes.c_void_p]
        query.restype = wintypes.BOOL
        wait = kernel.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        opened = kernel.OpenProcess
        opened.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        opened.restype = wintypes.HANDLE
        belongs = kernel.IsProcessInJob
        belongs.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        belongs.restype = wintypes.BOOL
        try:
            query_image = kernel.QueryFullProcessImageNameW
            query_image.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                    ctypes.POINTER(wintypes.DWORD)]
            query_image.restype = wintypes.BOOL
        except AttributeError:
            query_image = None

        def image_basename(handle):
            if query_image is None:
                return "?"
            # Windows executable basenames are bounded well below this size;
            # keep the diagnostic query itself bounded per member.
            buffer = ctypes.create_unicode_buffer(1024)
            length = wintypes.DWORD(len(buffer))
            if not query_image(handle, 0, buffer, ctypes.byref(length)):
                return "?"
            basename = ntpath.basename(buffer.value[:length.value])
            if not basename:
                return "?"
            safe = "".join(
                character if 32 <= ord(character) < 127 else "?"
                for character in basename
            )
            return safe[:128] or "?"

        members = Members()
        if not query(self._handle, 3, ctypes.byref(members), ctypes.sizeof(members), None):
            raise ExtensionMemoryLimitError("owned job membership query failed")
        if members.assigned > 256 or members.listed != members.assigned:
            raise ExtensionMemoryLimitError("owned job membership exceeds proof bound")
        self._last_member_pids = tuple(int(pid) for pid in members.pids[:members.listed])
        member_handles = {}
        for pid in members.pids[:members.listed]:
            known_handle = next(
                (handle for saved_pid, handle in self._process_handles
                 if saved_pid == pid and wait(handle, 0) == 258),
                None,
            )
            if known_handle is not None:
                member_handles[int(pid)] = known_handle
                continue
            if len(self._process_handles) >= 256:
                raise ExtensionMemoryLimitError("owned process handle proof capacity exhausted")
            handle = opened(0x100000 | 0x1000, False, pid)
            if not handle:
                raise ExtensionMemoryLimitError("owned process handle unavailable")
            member = wintypes.BOOL()
            if not belongs(handle, self._handle, ctypes.byref(member)) or not member.value:
                self._close_handle(handle)
                raise ExtensionMemoryLimitError("observed process membership cannot be proved")
            self._process_handles.append((pid, handle))
            member_handles[int(pid)] = handle
        self._remember_member_images(
            self._last_member_pids,
            lambda pid: image_basename(member_handles[pid]),
        )
        accounting = Accounting()
        if not query(self._handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
            raise ExtensionMemoryLimitError("job accounting query failed")
        if not self._process_handles:
            raise ExtensionMemoryLimitError("owned root process handle missing")
        return accounting.active, tuple(int(wait(handle, 0)) for _, handle in self._process_handles)

    def quiesce(self, *, force: bool, exit_grace: float = 0.0) -> ProcessContainmentResult:
        """Require empty accounting AND signaled retained exact process handles.

        ``exit_grace`` lets members that are already on their way out finish
        before ``force`` terminates the job.  After a console root exits
        cleanly, its own ``conhost.exe`` stays a job member for a moment.
        Forcing at once recorded that clean exit as a forced cleanup.
        """
        import ctypes
        from ctypes import wintypes
        started = time.monotonic()
        grace = max(0.0, float(exit_grace))
        force_after = started + grace
        deadline = started + 3 + grace
        forced = False
        forced_member_images: tuple[tuple[int, str], ...] = ()
        # Set before taking the lock so a caller blocked behind another
        # thread's grace loop still preempts that grace.
        if force and grace <= 0.0:
            self._force_requested.set()
        force_seen = False
        with self._lock:
            if self._handle is None:
                return ProcessContainmentResult(False, detail="job handle is no longer held")
            while time.monotonic() < deadline:
                if not force_seen and self._force_requested.is_set():
                    force_seen = True
                    deadline = min(deadline, time.monotonic() + 3)
                try:
                    active, states = self._observe()
                    self._last_observation = (active, states)
                except ExtensionMemoryLimitError:
                    self._proof_failed = True
                    active, states = -1, ()
                if (not self._proof_failed and active == 0 and states
                        and all(state == 0 for state in states)):
                    self._quiescent_proved = True
                    detail = ""
                    if forced:
                        detail = self._forced_cleanup_detail(forced_member_images)
                    return ProcessContainmentResult(True, forced=forced, detail=detail)
                if any(state not in (0, 258) for state in states):
                    self._proof_failed = True
                # Accounting and process signaling can settle in either order.
                # Permission to force cleanup is not evidence it is necessary.
                needs_termination = self._proof_failed or (active > 0 and 258 in states)
                if (force and not forced and needs_termination
                        and (self._proof_failed or self._force_requested.is_set()
                             or time.monotonic() >= force_after)):
                    forced_member_images = self._last_member_images or tuple(
                        (pid, "?") for pid in self._last_member_pids
                    )
                    if not self._terminate_job():
                        return ProcessContainmentResult(False, detail="owned job termination failed")
                    forced = True
                if self._proof_failed:
                    return ProcessContainmentResult(False, forced=forced,
                                                    detail="owned process handle proof unavailable")
                if needs_termination and not force:
                    return ProcessContainmentResult(False, detail="owned job still contains processes")
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            return ProcessContainmentResult(False, forced=forced,
                                            detail="owned job cleanup deadline elapsed")

    def _terminate_job(self):
        if self._terminate is not None:
            return self._terminate(self._handle)
        import ctypes
        from ctypes import wintypes
        terminate = ctypes.windll.kernel32.TerminateJobObject
        terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
        terminate.restype = wintypes.BOOL
        return terminate(self._handle, 1)

    def _release_handles(self):
        while self._process_handles:
            _, process_handle = self._process_handles[-1]
            if not self._close_handle(process_handle):
                raise ExtensionMemoryLimitError("owned process handle close failed")
            self._process_handles.pop()
        if self._handle:
            result = self._close_handle(self._handle)
            if result is not None and not result:
                raise ExtensionMemoryLimitError("owned job handle close failed")
            self._handle = None

    def _abort_unregistered(self):
        """Release a failed attachment; this never certifies quiescence."""
        with self._lock:
            if self._published:
                raise ExtensionMemoryLimitError("published job requires proven cleanup")
            errors = []
            try:
                if self._handle:
                    if not self._terminate_job():
                        errors.append("termination failed")
            except Exception:
                errors.append("termination unavailable")
            # No published owner can retry this token. Attempt every release,
            # including the kill-on-close Job, even if another handle fails.
            for member in tuple(self._process_handles):
                try:
                    if not self._close_handle(member[1]):
                        raise ExtensionMemoryLimitError("process close failed")
                    self._process_handles.remove(member)
                except Exception:
                    errors.append("process handle release failed")
            if self._handle:
                try:
                    result = self._close_handle(self._handle)
                    if result is not None and not result:
                        raise ExtensionMemoryLimitError("job close failed")
                    self._handle = None
                except Exception:
                    errors.append("job handle release failed")
            if errors:
                raise ExtensionMemoryLimitError("unregistered job cleanup incomplete: " + "; ".join(errors))

    def close(self) -> None:
        with self._lock:
            if self._handle and not self._quiescent_proved:
                if not self.quiesce(force=True).complete:
                    obs = self.cleanup_observation
                    suffix = "" if obs is None else f" (last observation: active={obs[0]})"
                    raise ExtensionMemoryLimitError("Windows job is not proven quiescent" + suffix)
            self._release_handles()


class _PosixLimitToken:
    """The child owns the prlimit after application; there is no parent handle."""

    def close(self) -> None:
        return None


class _SystemdScopeToken:
    """Own and prove one transient Linux scope's cgroup lifecycle."""

    _QUIESCENT_STATES = frozenset({"inactive", "failed", "missing"})

    def __init__(
        self,
        *,
        unit_name: str,
        systemctl: str,
        user_scope: bool,
        runner: Callable[..., object],
        monotonic: Callable[[], float],
        sleeper: Callable[[float], None],
        timeout_seconds: float = 5.0,
    ) -> None:
        self.unit_name = unit_name
        self._systemctl = systemctl
        self._user_scope = user_scope
        self._runner = runner
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._timeout = timeout_seconds
        self._closed = False

    def _command(self, *arguments: str) -> list[str]:
        command = [self._systemctl]
        if self._user_scope:
            command.append("--user")
        command.extend(("--no-ask-password", *arguments))
        return command

    def _run(self, *arguments: str):
        return self._runner(
            self._command(*arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=self._timeout,
            check=False,
        )

    def _state(self) -> tuple[str | None, str]:
        try:
            result = self._run(
                "show", "--property=ActiveState", "--value", self.unit_name,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"systemctl show failed: {type(exc).__name__}"
        output = str(getattr(result, "stdout", "") or "").strip().lower()
        detail = str(getattr(result, "stderr", "") or "").strip()
        if getattr(result, "returncode", 1) == 0 and output:
            return output, detail
        missing_text = f"{output}\n{detail}".lower()
        if any(marker in missing_text for marker in (
            "not found", "could not be found", "does not exist", "not loaded",
        )):
            return "missing", detail
        return None, detail or "systemctl did not report scope state"

    def quiesce(self, *, force: bool, exit_grace: float = 0.0) -> ProcessContainmentResult:
        # ``exit_grace`` is a Windows job-object concern; a systemd scope is
        # already settled through its own state below.
        del exit_grace
        state, detail = self._state()
        if state in self._QUIESCENT_STATES:
            return ProcessContainmentResult(True, detail=f"scope is {state}")
        if not force:
            return ProcessContainmentResult(False, detail=detail or f"scope is {state}")
        try:
            killed = self._run("kill", "--signal=SIGKILL", self.unit_name)
        except (OSError, subprocess.SubprocessError) as exc:
            return ProcessContainmentResult(
                False, forced=True,
                detail=f"systemctl scope kill failed: {type(exc).__name__}",
            )
        kill_detail = str(getattr(killed, "stderr", "") or "").strip()
        if getattr(killed, "returncode", 1) != 0:
            missing_text = kill_detail.lower()
            if not any(marker in missing_text for marker in (
                "not found", "could not be found", "does not exist", "not loaded",
            )):
                return ProcessContainmentResult(
                    False, forced=True,
                    detail=kill_detail or "systemctl scope kill was not acknowledged",
                )
        deadline = self._monotonic() + self._timeout
        while True:
            state, detail = self._state()
            if state in self._QUIESCENT_STATES:
                return ProcessContainmentResult(
                    True, forced=True, detail=f"scope cleanup reached {state}",
                )
            if self._monotonic() >= deadline:
                return ProcessContainmentResult(
                    False, forced=True,
                    detail=detail or f"scope remained {state or 'unproven'}",
                )
            self._sleeper(0.05)

    def close(self) -> None:
        if self._closed:
            return
        result = self.quiesce(force=True)
        if not result.complete:
            raise ExtensionMemoryLimitError(result.detail or "scope cleanup is incomplete")
        self._closed = True


_PROC_ROOT = "/proc"


def _proc_uid_threads(status_path: str, uid: int) -> int:
    """Threads of one /proc process whose real uid is *uid* (0 when gone or other)."""
    try:
        with open(status_path, encoding="ascii", errors="replace") as handle:
            text = handle.read(8192)
    except OSError:
        return 0
    real_uid = None
    threads = 1
    for line in text.splitlines():
        if line.startswith("Uid:"):
            fields = line.split()
            if len(fields) > 1 and fields[1].isdigit():
                real_uid = int(fields[1])
        elif line.startswith("Threads:"):
            fields = line.split()
            if len(fields) > 1 and fields[1].isdigit():
                threads = int(fields[1])
    return threads if real_uid == uid else 0


_PROCESS_JOB_SUPPORT_TTL_SECONDS = 30.0
_PROCESS_JOB_SUPPORT_CACHE_MAX_ENTRIES = 8
_PROCESS_JOB_SUPPORT_CACHE_LOCK = Lock()
_PROCESS_JOB_SUPPORT_CACHE: dict[tuple[str, str, bool], tuple[float, tuple[bool, str]]] = {}
_DEFAULT_WHICH = shutil.which
_DEFAULT_COMMAND_RUNNER = subprocess.run
_DEFAULT_MONOTONIC = time.monotonic


def clear_process_job_support_cache() -> None:
    """Clear the bounded shared POSIX ``process_job_support`` TTL cache."""
    with _PROCESS_JOB_SUPPORT_CACHE_LOCK:
        _PROCESS_JOB_SUPPORT_CACHE.clear()


class NativeExtensionMemoryLimiter:
    """Apply an OS-owned hard limit to one extension process."""

    def __init__(
        self,
        *,
        os_module=os,
        resource_module=None,
        platform_name=None,
        which: Callable[[str], str | None] = _DEFAULT_WHICH,
        command_runner: Callable[..., object] = _DEFAULT_COMMAND_RUNNER,
        monotonic: Callable[[], float] = _DEFAULT_MONOTONIC,
        sleeper: Callable[[float], None] = time.sleep,
        systemd_user: bool | None = None,
    ) -> None:
        self._os = os_module
        self._resource = resource_module
        self._platform_name = platform_name if platform_name is not None else os_module.name
        self._which = which
        self._command_runner = command_runner
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._systemd_user = systemd_user
        self._process_job_support_lock = Lock()
        self._process_job_support_cache: dict[tuple[str, str, bool], tuple[float, tuple[bool, str]]] = {}

    def _uses_default_probes(self) -> bool:
        return (
            self._os is os
            and self._which is _DEFAULT_WHICH
            and self._command_runner is _DEFAULT_COMMAND_RUNNER
            and self._monotonic is _DEFAULT_MONOTONIC
        )

    def _systemd_user_scope(self) -> bool:
        user_scope = self._systemd_user
        if user_scope is not None:
            return bool(user_scope)
        environ = getattr(self._os, "environ", os.environ)
        configured = str(environ.get("SONDER_COMPUTE_SYSTEMD_USER", "")).strip().lower()
        if configured:
            if configured not in {"0", "1", "false", "true", "no", "yes"}:
                raise ExtensionMemoryLimitError(
                    "SONDER_COMPUTE_SYSTEMD_USER must be a boolean"
                )
            return configured in {"1", "true", "yes"}
        getuid = getattr(self._os, "geteuid", None)
        return not callable(getuid) or int(getuid()) != 0

    def _systemd_tools(self) -> tuple[str, str, bool]:
        systemd_run = self._which("systemd-run")
        systemctl = self._which("systemctl")
        if not systemd_run or not systemctl:
            raise ExtensionMemoryLimitUnsupported(
                "strong POSIX process containment requires systemd-run and systemctl"
            )
        return systemd_run, systemctl, self._systemd_user_scope()

    def _probe_systemd_manager(
        self, systemctl: str, *, user_scope: bool,
    ) -> tuple[bool, str]:
        command = [systemctl]
        if user_scope:
            command.append("--user")
        command.extend(("--no-ask-password", "is-system-running"))
        try:
            result = self._command_runner(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"systemd manager probe failed: {type(exc).__name__}"
        state = str(getattr(result, "stdout", "") or "").strip().lower()
        if state in {"running", "degraded"}:
            return True, f"systemd manager is {state}"
        detail = str(getattr(result, "stderr", "") or "").strip()
        if not detail:
            detail = state or "no manager state was reported"
        # Avoid turning an arbitrary helper response into an unbounded error.
        detail = " ".join(detail.split())[:240]
        return False, f"systemd manager is unavailable: {detail}"

    def _cached_process_job_support(
        self,
        systemctl: str,
        *,
        user_scope: bool,
        refresh: bool,
    ) -> tuple[bool, str]:
        use_shared = self._uses_default_probes()
        lock = _PROCESS_JOB_SUPPORT_CACHE_LOCK if use_shared else self._process_job_support_lock
        cache = _PROCESS_JOB_SUPPORT_CACHE if use_shared else self._process_job_support_cache
        clock = time.monotonic if use_shared else self._monotonic
        cache_key = (str(self._platform_name), str(systemctl), bool(user_scope))
        now = float(clock())
        with lock:
            if not refresh:
                entry = cache.get(cache_key)
                if entry is not None:
                    cached_at, cached_result = entry
                    age = now - cached_at
                    if 0.0 <= age < _PROCESS_JOB_SUPPORT_TTL_SECONDS:
                        return cached_result
                    cache.pop(cache_key, None)
        result = self._probe_systemd_manager(systemctl, user_scope=user_scope)
        store_time = float(clock())
        with lock:
            expired = [
                key
                for key, (cached_at, _value) in cache.items()
                if (store_time - cached_at) >= _PROCESS_JOB_SUPPORT_TTL_SECONDS
                or store_time < cached_at
            ]
            for key in expired:
                cache.pop(key, None)
            cache.pop(cache_key, None)
            while len(cache) >= _PROCESS_JOB_SUPPORT_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(cache))
                cache.pop(oldest_key, None)
            cache[cache_key] = (store_time, result)
        return result

    def process_job_support(self, *, refresh: bool = False) -> tuple[bool, str]:
        """Report whether strong descendant-owning jobs can start now."""
        if self._platform_name == "nt":
            return True, "Windows Job Objects are available"
        if self._platform_name != "posix":
            return False, "native process containment is unsupported on this platform"
        try:
            _, systemctl, user_scope = self._systemd_tools()
        except ExtensionMemoryLimitError as exc:
            return False, str(exc)
        return self._cached_process_job_support(
            systemctl,
            user_scope=user_scope,
            refresh=refresh,
        )

    def containment_capabilities(self, *, refresh: bool = False) -> dict[str, object]:
        """Return a read-only readiness snapshot for native process containment."""
        supported, detail = self.process_job_support(refresh=refresh)
        return {
            "platform": self._platform_name,
            "job_scope_supported": bool(supported),
            "detail": detail,
        }

    def prepare_process_job(
        self,
        job_id: str,
        argv: tuple[str, ...],
        memory_limit_bytes: int | None,
        process_limit: int,
    ) -> PreparedProcessContainment:
        """Prepare a job-scoped hard process/memory boundary before execution."""
        if not isinstance(job_id, str) or not job_id:
            raise ExtensionMemoryLimitError("job id is required for native containment")
        if not argv or any(not isinstance(item, str) or not item for item in argv):
            raise ExtensionMemoryLimitError("contained argv must be non-empty")
        if isinstance(process_limit, bool) or process_limit < 1:
            raise ExtensionMemoryLimitError("process limit must be positive")
        if self._platform_name == "nt":
            return PreparedProcessContainment(
                argv=tuple(argv),
                launch_options={
                    "creationflags": getattr(subprocess, "CREATE_SUSPENDED", 0x00000004),
                },
                post_attach_required=True,
            )
        if self._platform_name != "posix":
            raise ExtensionMemoryLimitUnsupported(
                "native process containment is unsupported on this platform"
            )
        systemd_run, systemctl, user_scope = self._systemd_tools()
        manager_available, manager_detail = self._probe_systemd_manager(
            systemctl, user_scope=user_scope,
        )
        if not manager_available:
            raise ExtensionMemoryLimitUnsupported(
                "strong POSIX process containment requires a live systemd manager: "
                + manager_detail
            )
        unit_stem = "sonder-compute-" + hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:20]
        unit_name = unit_stem + ".scope"
        wrapped = [systemd_run]
        if user_scope:
            wrapped.append("--user")
        wrapped.extend((
            "--no-ask-password",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={unit_stem}",
            f"--property=TasksMax={process_limit}",
        ))
        if memory_limit_bytes is not None:
            wrapped.append(f"--property=MemoryMax={memory_limit_bytes}")
        wrapped.extend(("--", *argv))
        token = _SystemdScopeToken(
            unit_name=unit_name,
            systemctl=systemctl,
            user_scope=bool(user_scope),
            runner=self._command_runner,
            monotonic=self._monotonic,
            sleeper=self._sleeper,
        )
        return PreparedProcessContainment(
            argv=tuple(wrapped),
            launch_options={},
            token=token,
            metadata=(
                ("containment_kind", "systemd_scope"),
                ("containment_unit", unit_name),
                ("containment_user", "1" if user_scope else "0"),
            ),
        )

    def isolated_process_environment(self, prepared, argv, environment):
        """Support only the audited catalog environment before scope admission.

        Values never enter argv. Arbitrary secret or loader environments require
        a separate contained transport and are refused by this wrapper profile.
        """
        if self._platform_name != "posix":
            return prepared
        if type(prepared.token) is not _SystemdScopeToken or not argv or prepared.argv[-len(argv):] != tuple(argv):
            raise ExtensionMemoryLimitError("exact prepared systemd command required")
        allowed = {"PATH", "LANG", "PYTHONIOENCODING", "PYTHONNOUSERSITE", "TEMP", "TMP"}
        if any(key not in allowed for key in environment):
            raise ExtensionMemoryLimitUnsupported("isolated systemd environment contains unsupported keys")
        prefix = prepared.argv[:-len(argv)]
        if not prefix or prefix[-1] != "--":
            raise ExtensionMemoryLimitError("prepared command boundary is missing")
        env_program = self._which("env")
        if not env_program or not env_program.startswith("/"):
            raise ExtensionMemoryLimitUnsupported("isolated systemd launch requires an absolute env executable")
        wrapper_environment = dict(environment)
        removed = ("-u", "INVOCATION_ID")
        if prepared.token._user_scope:
            uid = self._os.geteuid()
            if type(uid) is not int or uid < 0:
                raise ExtensionMemoryLimitError("current effective user identity is unavailable")
            wrapper_environment["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
            removed = ("-u", "DBUS_SESSION_BUS_ADDRESS", *removed)
        return replace(prepared,
            argv=(*prefix, env_program, *removed, "--", *argv),
            launch_options={**prepared.launch_options, "env": wrapper_environment})

    def restore_process_job(
        self,
        job_id: str,
        metadata: Mapping[str, object],
    ) -> MemoryLimitToken | None:
        """Rebuild control of a durable systemd scope after provider restart."""
        if metadata.get("containment_kind") != "systemd_scope":
            return None
        unit_name = metadata.get("containment_unit")
        user_value = metadata.get("containment_user")
        expected_unit = (
            "sonder-compute-"
            + hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:20]
            + ".scope"
        )
        if (
            not isinstance(unit_name, str)
            or not re.fullmatch(r"sonder-compute-[0-9a-f]{20}\.scope", unit_name)
            or user_value not in {"0", "1"}
        ):
            raise ExtensionMemoryLimitError("persisted systemd scope metadata is invalid")
        if unit_name != expected_unit:
            raise ExtensionMemoryLimitError(
                "persisted systemd scope does not belong to this job"
            )
        systemctl = self._which("systemctl")
        if not systemctl:
            raise ExtensionMemoryLimitUnsupported(
                "restoring strong POSIX containment requires systemctl"
            )
        return _SystemdScopeToken(
            unit_name=unit_name,
            systemctl=systemctl,
            user_scope=user_value == "1",
            runner=self._command_runner,
            monotonic=self._monotonic,
            sleeper=self._sleeper,
        )

    def apply(self, process: object, limit_bytes: int) -> MemoryLimitToken:
        if self._platform_name == "nt":
            return self._apply_windows(process, limit_bytes)
        if self._platform_name == "posix":
            return self._apply_posix(process, limit_bytes)
        raise ExtensionMemoryLimitUnsupported(
            "native extension memory enforcement is unsupported on this platform"
        )

    def launch_options(
        self,
        memory_limit_bytes: int | None,
        process_limit: int,
    ) -> dict:
        """Return limits that must be installed before child code executes."""
        if isinstance(process_limit, bool) or process_limit < 1:
            raise ExtensionMemoryLimitError("process limit must be positive")
        if self._platform_name == "nt":
            return {"creationflags": getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)}
        if self._platform_name != "posix":
            raise ExtensionMemoryLimitUnsupported(
                "native process containment is unsupported on this platform"
            )
        resource = self._resource
        if resource is None:
            try:
                import resource as resource_module
            except ImportError as exc:
                raise ExtensionMemoryLimitUnsupported(
                    "native POSIX process containment is unavailable"
                ) from exc
            resource = resource_module
        rlimit_as = getattr(resource, "RLIMIT_AS", None)
        rlimit_nproc = getattr(resource, "RLIMIT_NPROC", None)
        if rlimit_nproc is None or (
            memory_limit_bytes is not None and rlimit_as is None
        ):
            raise ExtensionMemoryLimitUnsupported(
                "required POSIX resource limits are unavailable"
            )
        nproc_limit = self._nproc_limit(resource, rlimit_nproc, process_limit)

        def install_limits() -> None:
            if memory_limit_bytes is not None:
                resource.setrlimit(
                    rlimit_as,
                    (memory_limit_bytes, memory_limit_bytes),
                )
            resource.setrlimit(
                rlimit_nproc,
                (nproc_limit, nproc_limit),
            )

        return {"preexec_fn": install_limits}

    def _nproc_limit(self, resource, rlimit_nproc, process_limit: int) -> int:
        """RLIMIT_NPROC for a child of a shared uid: a runaway-fork backstop.

        RLIMIT_NPROC is charged against every task (process or thread) of the
        real uid, not against the child's own descendants. Setting it to
        *process_limit* alone made every fork of the child fail with EAGAIN
        whenever the runtime's uid already ran that many tasks (a desktop
        session, or a CI runner whose agent shares the uid), while root, which
        the kernel exempts, never noticed.

        The child cannot tell its own tasks from the uid's other work, and
        that work (sibling jobs, the runtime's own threads) keeps changing
        while the child runs, so a limit of "current count + process_limit"
        still starved children whenever siblings started tasks after the
        count was taken. The limit therefore also leaves the uid room to
        double its current work: a runaway fork loop is still stopped within
        a bounded multiple of the uid's steady state, and never above the
        limits the runtime itself runs under. An exact per-job task cap is
        the systemd scope's ``TasksMax`` (``prepare_process_job``) or the
        Windows Job Object; this limit does not claim to be one.
        """
        in_use = self._uid_task_count()
        if in_use is None:
            raise ExtensionMemoryLimitUnsupported(
                "the per-uid task count RLIMIT_NPROC is charged against is unavailable"
            )
        limit = 2 * in_use + process_limit
        infinity = getattr(resource, "RLIM_INFINITY", -1)
        getrlimit = getattr(resource, "getrlimit", None)
        if callable(getrlimit):
            for current in getrlimit(rlimit_nproc):
                if current != infinity and current >= 0:
                    limit = min(limit, int(current))
        return limit

    def _uid_task_count(self) -> int | None:
        """Tasks the kernel charges to this process's real uid, or None."""
        getuid = getattr(self._os, "getuid", None)
        if not callable(getuid):
            return None
        uid = int(getuid())
        proc = _PROC_ROOT
        if os.path.isdir(os.path.join(proc, "self", "task")):
            # Linux counts threads: sum each process's Threads for this real uid.
            total = 0
            try:
                entries = os.listdir(proc)
            except OSError:
                return None
            for entry in entries:
                if not entry.isdigit():
                    continue
                total += _proc_uid_threads(os.path.join(proc, entry, "status"), uid)
            return total
        # BSD and macOS charge processes, not threads: count them with ps.
        ps = self._which("ps")
        if not ps:
            return None
        try:
            result = self._command_runner(
                [ps, "-A", "-o", "ruid="], capture_output=True, text=True,
                timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if getattr(result, "returncode", 1) != 0:
            return None
        values = str(getattr(result, "stdout", "") or "").split()
        return sum(1 for value in values if value.strip() == str(uid))

    def apply_process_limits(
        self,
        process: object,
        memory_limit_bytes: int | None,
        process_limit: int,
    ) -> MemoryLimitToken:
        """Attach post-create OS ownership while the Windows child is suspended."""
        if self._platform_name == "nt":
            return self._apply_windows_job(
                process,
                memory_limit_bytes=memory_limit_bytes,
                process_limit=process_limit,
            )
        if self._platform_name == "posix":
            return _PosixLimitToken()
        raise ExtensionMemoryLimitUnsupported(
            "native process containment is unsupported on this platform"
        )

    def resume(self, process: object) -> None:
        if self._platform_name != "nt":
            return
        import ctypes

        handle = getattr(process, "_handle", None)
        if not handle:
            raise ExtensionMemoryLimitError("process has no native Windows handle")
        resume = ctypes.windll.ntdll.NtResumeProcess
        resume.argtypes = [ctypes.c_void_p]
        resume.restype = ctypes.c_long
        status = int(resume(ctypes.c_void_p(int(handle))))
        if status != 0:
            raise ExtensionMemoryLimitError(
                f"NtResumeProcess failed with status {status}"
            )

    def _apply_posix(self, process: object, limit_bytes: int) -> MemoryLimitToken:
        resource = self._resource
        if resource is None:
            try:
                import resource as resource_module
            except ImportError as exc:
                raise ExtensionMemoryLimitUnsupported(
                    "native extension memory enforcement is unsupported on this platform"
                ) from exc
            resource = resource_module
        prlimit = getattr(resource, "prlimit", None)
        rlimit_as = getattr(resource, "RLIMIT_AS", None)
        pid = getattr(process, "pid", None)
        if prlimit is None or rlimit_as is None or not isinstance(pid, int):
            raise ExtensionMemoryLimitUnsupported(
                "native POSIX address-space enforcement is unavailable"
            )
        try:
            prlimit(pid, rlimit_as, (limit_bytes, limit_bytes))
        except (OSError, ValueError) as exc:
            raise ExtensionMemoryLimitError(
                f"setting native POSIX memory limit failed: {exc}"
            ) from exc
        return _PosixLimitToken()

    @staticmethod
    def _apply_windows(process: object, limit_bytes: int) -> MemoryLimitToken:
        return NativeExtensionMemoryLimiter._apply_windows_job(
            process,
            memory_limit_bytes=limit_bytes,
            process_limit=None,
        )

    @staticmethod
    def _apply_windows_job(
        process: object,
        *,
        memory_limit_bytes: int | None,
        process_limit: int | None,
    ) -> MemoryLimitToken:
        import ctypes
        import ctypes.wintypes as wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimitInformation),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        handle = getattr(process, "_handle", None)
        if not handle:
            raise ExtensionMemoryLimitError("extension process has no native Windows handle")
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        class BasicAccountingInformation(ctypes.Structure):
            # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (JobObjectInformationClass=1).
            _fields_ = [
                (name, ctypes.c_longlong)
                for name in (
                    "TotalUserTime",
                    "TotalKernelTime",
                    "ThisPeriodTotalUserTime",
                    "ThisPeriodTotalKernelTime",
                )
            ]
            _fields_ += [
                (name, wintypes.DWORD)
                for name in (
                    "TotalPageFaultCount",
                    "TotalProcesses",
                    "ActiveProcesses",
                    "TotalTerminatedProcesses",
                )
            ]

        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        import uuid

        job_name = "Local\\SonderProcess-" + uuid.uuid4().hex
        job = kernel32.CreateJobObjectW(None, job_name)
        if not job:
            raise ExtensionMemoryLimitError("CreateJobObjectW failed")
        info = ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = 0x00002000
        if memory_limit_bytes is not None:
            info.BasicLimitInformation.LimitFlags |= 0x00000200
            info.JobMemoryLimit = memory_limit_bytes
        if process_limit is not None:
            info.BasicLimitInformation.LimitFlags |= 0x00000008
            info.BasicLimitInformation.ActiveProcessLimit = process_limit
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            raise ExtensionMemoryLimitError("SetInformationJobObject failed")
        if not kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(handle))):
            kernel32.CloseHandle(job)
            raise ExtensionMemoryLimitError("AssignProcessToJobObject failed")
        token = _WindowsJobToken(job, kernel32.CloseHandle, identity=job_name)
        # Retain the suspended root before any user code or descendant can run.
        try:
            token._observe()
        except BaseException:
            token._abort_unregistered()
            raise
        token._published = True
        return token


__all__ = [
    "ExtensionMemoryLimitError",
    "ExtensionMemoryLimitUnsupported",
    "MemoryLimiter",
    "MemoryLimitToken",
    "NativeExtensionMemoryLimiter",
    "PreparedProcessContainment",
    "ProcessContainmentResult",
    "clear_process_job_support_cache",
]
