"""Bounded JSON-lines host for an extension running in a child process.

The child protocol is intentionally small:

* it writes ``{"type": "ready"}`` during startup;
* the host writes ``{"id": ..., "method": ..., "params": ...}`` per call;
* the child writes one JSON object with the same ``id`` per call.

The host owns the child lifetime.  A timeout, malformed response, oversized
line, or unexpected exit tears the process down before a bounded recovery
attempt.  This module is standard-library only and does not load extension
code in-process.
"""
from __future__ import annotations

from sonder_runtime.domain.reference_lookup.sanitize import terminal_text
from sonder_runtime.platform.logging import child_environment
from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread
from sonder_runtime.platform.runtime_threads import ThreadOwnershipRefused

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
from typing import Any, Mapping, Sequence

from .memory_limits import (
    ExtensionMemoryLimitError,
    MemoryLimiter,
    NativeExtensionMemoryLimiter,
)

logger = logging.getLogger(__name__)

_MAX_JSON_DEPTH = 256
_MAX_SANITIZE_NODES = 10_000

# Declared permissions are validated here and the one the host can enforce at
# the OS level is "subprocess": without it the child runs in a Windows job
# object that allows no process besides the interpreter itself.  That job
# object exists only on Windows: elsewhere (and with an injected popen or
# limiter) nothing caps the child's processes, the host logs that once and
# reports it through ``ExtensionHost.process_containment_enforced``.  The other
# declared permissions (network, filesystem.*, native, ...) are recorded for
# the grant path but NOT enforced: an in-process Python hook is not a security
# boundary, so this module does not pretend to fence file or network access.
KNOWN_EXTENSION_PERMISSIONS = frozenset({
    "network",
    "filesystem",
    "filesystem.read",
    "filesystem.write",
    "read",
    "write",
    "subprocess",
    "native",
})


def _validate_permissions(permissions: Sequence[str] | None) -> tuple[str, ...]:
    if permissions is None:
        return ()
    if isinstance(permissions, (str, bytes)):
        raise TypeError("extension permissions must be a sequence of strings")
    normalized: list[str] = []
    for item in permissions:
        if not isinstance(item, str) or not item:
            raise ValueError("extension permissions must be non-empty strings")
        if item not in KNOWN_EXTENSION_PERMISSIONS:
            raise ValueError(f"unsupported extension permission: {item!r}")
        if item not in normalized:
            normalized.append(item)
    return tuple(normalized)


def _platform_supports_job_containment() -> bool:
    """Return whether this platform has the job-object process containment.

    The POSIX variant would need a ``preexec_fn`` in a multithreaded server
    and a ``/proc`` scan per launch, so POSIX keeps the plain memory-limit
    path and the declared ``subprocess`` permission is not enforced there.
    """
    return os.name == "nt"


def _venv_launcher_extra_processes(executable: str) -> int:
    """Return how many extra processes a Windows venv launcher legitimately adds.

    ``<venv>/Scripts/python.exe`` is a redirector that starts the base
    interpreter as a child, so a job limited to one process would kill the
    extension before its handshake.  A launcher is recognised by the
    ``pyvenv.cfg`` that sits beside its ``Scripts`` directory.
    """
    if os.name != "nt":
        return 0
    resolved = shutil.which(executable) or executable
    try:
        return 1 if (Path(resolved).resolve().parent.parent / "pyvenv.cfg").is_file() else 0
    except OSError:
        return 0


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _check_json_nesting_depth(raw: str, max_depth: int = _MAX_JSON_DEPTH) -> None:
    if raw.count("{") + raw.count("[") <= max_depth:
        return
    depth = 0
    in_string = False
    escape = False
    for ch in raw:
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ExtensionHostProtocolError("extension response exceeds maximum JSON depth")
        elif ch in "}]" and depth > 0:
            depth -= 1


def _sanitize_text(text: str) -> str:
    return terminal_text(text).replace("\u061c", "")


def _sanitize_untrusted(
    value: Any, *, depth: int = 0, counter: list[int] | None = None,
) -> Any:
    if counter is None:
        counter = [0]
    if depth > _MAX_JSON_DEPTH:
        raise ExtensionHostProtocolError("extension response exceeds maximum nesting depth")
    counter[0] += 1
    if counter[0] > _MAX_SANITIZE_NODES:
        raise ExtensionHostProtocolError("extension response exceeds maximum node count")
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, Mapping):
        return {
            (_sanitize_text(k) if isinstance(k, str) else k): _sanitize_untrusted(
                v, depth=depth + 1, counter=counter,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_untrusted(item, depth=depth + 1, counter=counter) for item in value]
    return value


def _safe_child_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Return a secret-scrubbed environment for extension child processes."""
    if env is None:
        return child_environment()
    scrubbed = child_environment(env)
    if os.name == "nt":
        present = {key.upper() for key in scrubbed}
        for key in ("SYSTEMROOT", "WINDIR"):
            if key not in present and key in os.environ:
                scrubbed[key] = os.environ[key]
    return scrubbed


class ExtensionHostError(RuntimeError):
    """Base error for a failed extension-host lifecycle or protocol exchange."""


class ExtensionHostTimeout(ExtensionHostError, TimeoutError):
    """The child exceeded the bounded startup or call window."""


class ExtensionHostCrashed(ExtensionHostError):
    """The child exited unexpectedly or exceeded its recovery budget."""


class ExtensionHostProtocolError(ExtensionHostError):
    """The child violated the JSON-lines host protocol."""


class ExtensionHostOutputLimit(ExtensionHostProtocolError):
    """A single child output line exceeded the configured byte bound."""


@dataclass(frozen=True, slots=True)
class ExtensionHostLimits:
    """Finite process and protocol limits.

    ``max_restarts`` counts recovery launches after the initial launch.
    ``max_crashes`` counts unexpected non-zero exits.  A timeout or protocol
    failure may consume restart budget, but only a non-zero exit consumes
    crash budget.
    """

    startup_timeout_seconds: float = 2.0
    call_timeout_seconds: float = 5.0
    max_output_bytes: int = 64 * 1024
    max_restarts: int = 2
    max_crashes: int = 3
    memory_limit_bytes: int | None = None
    permissions: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        for value, name in (
            (self.startup_timeout_seconds, "startup_timeout_seconds"),
            (self.call_timeout_seconds, "call_timeout_seconds"),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be a positive number")
        for value, name in (
            (self.max_output_bytes, "max_output_bytes"),
            (self.max_restarts, "max_restarts"),
            (self.max_crashes, "max_crashes"),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.max_output_bytes < 2:
            raise ValueError("max_output_bytes must allow a JSON line and newline")
        if self.memory_limit_bytes is not None and (
            isinstance(self.memory_limit_bytes, bool)
            or not isinstance(self.memory_limit_bytes, int)
            or self.memory_limit_bytes <= 0
        ):
            raise ValueError("memory_limit_bytes must be a positive integer when set")
        if self.permissions is not None:
            if not isinstance(self.permissions, tuple):
                raise TypeError("permissions must be a tuple of strings when set")
            _validate_permissions(self.permissions)


@dataclass(frozen=True, slots=True)
class ExtensionHostStats:
    """Safe lifecycle counters; command lines and environment are excluded."""

    launches: int = 0
    restarts: int = 0
    crashes: int = 0
    calls: int = 0


class ExtensionHost:
    """Run an extension behind a bounded, restartable JSON-lines boundary."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        limits: ExtensionHostLimits | None = None,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        permissions: Sequence[str] | None = None,
        popen=subprocess.Popen,
        memory_limiter: MemoryLimiter | None = None,
    ) -> None:
        if not argv or any(not isinstance(item, str) or not item for item in argv):
            raise ValueError("extension host argv must contain non-empty strings")
        if env is not None and any(
            not isinstance(key, str) or not key or not isinstance(value, str)
            for key, value in env.items()
        ):
            raise ValueError("extension host environment must contain string pairs")
        self._argv = tuple(argv)
        self._limits = limits or ExtensionHostLimits()
        effective_permissions = (
            permissions if permissions is not None else self._limits.permissions
        )
        self._permissions = _validate_permissions(effective_permissions)
        self._cwd = Path(cwd) if cwd is not None else None
        self._env = dict(env) if env is not None else None
        self._popen = popen
        self._memory_limiter = memory_limiter or NativeExtensionMemoryLimiter()
        self._process: subprocess.Popen[bytes] | None = None
        self._memory_token = None
        self._launches = 0
        self._restarts = 0
        self._crashes = 0
        self._calls = 0
        self._next_id = 1
        self._containment_gap_reported = False
        self._lock = threading.RLock()

    @property
    def stats(self) -> ExtensionHostStats:
        return ExtensionHostStats(self._launches, self._restarts, self._crashes, self._calls)

    @property
    def process_containment_enforced(self) -> bool:
        """Whether launches run inside the OS job object that caps child processes.

        False means the declared ``subprocess`` permission is not enforced:
        the child may start any number of processes.
        """
        return self._containment_gap() is None

    def _containment_gap(self) -> str | None:
        if not _platform_supports_job_containment():
            return "platform has no job-object containment"
        if self._popen is not subprocess.Popen:
            return "custom popen"
        if not isinstance(self._memory_limiter, NativeExtensionMemoryLimiter):
            return "non-native memory limiter"
        return None

    def start(self) -> None:
        """Launch the child and require its bounded startup handshake."""
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return
            if self._process is not None:
                self._discard_process(self._process)
                self._process = None
            self._launch_ready(recovery=False)

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Send one request and return its matching JSON object.

        Failed calls are not replayed because an extension method may have
        side effects.  The host is recovered for an explicit subsequent call
        when the restart/crash budget permits it.
        """
        if not isinstance(method, str) or not method:
            raise ValueError("extension method must be a non-empty string")
        if params is not None and not isinstance(params, Mapping):
            raise TypeError("extension params must be a mapping")
        with self._lock:
            self.start()
            process = self._require_process()
            request_id = self._next_id
            self._next_id += 1
            request = {"id": request_id, "method": method, "params": dict(params or {})}
            try:
                self._write_json(process, request)
                result = self._read_json(process, self._limits.call_timeout_seconds)
            except ExtensionHostError:
                self._recover_after_failure(process)
                raise
            self._calls += 1
            if result.get("id") != request_id:
                self._recover_after_failure(process)
                raise ExtensionHostProtocolError("extension response id did not match request")
            return result

    def close(self) -> None:
        """Terminate and reap the child, if running."""
        with self._lock:
            process = self._process
            if process is not None:
                self._discard_process(process)
                self._process = None

    def _launch_ready(self, *, recovery: bool) -> None:
        if recovery:
            if self._restarts >= self._limits.max_restarts:
                raise ExtensionHostCrashed("extension restart budget exhausted")
            self._restarts += 1
        popen_kwargs: dict[str, Any] = {
            "cwd": self._cwd,
            "env": _safe_child_env(self._env),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        }
        # Job-object containment is Windows-only (see
        # _platform_supports_job_containment); without it the launch keeps the
        # plain memory-limit path and says so once per host.
        containment_gap = self._containment_gap()
        use_native_containment = containment_gap is None
        if containment_gap is not None and not self._containment_gap_reported:
            self._containment_gap_reported = True
            logger.warning(
                f"extension process containment not enforced, reason={containment_gap!r}, "
                f"declared_permissions={self._permissions!r}: the subprocess permission is not "
                f"enforced and the extension may start any number of processes"
            )
        process_limit = (
            16 if "subprocess" in self._permissions
            else 1 + _venv_launcher_extra_processes(self._argv[0])
        )
        if self._popen is subprocess.Popen:
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                popen_kwargs["start_new_session"] = True
        if use_native_containment:
            containment_opts = self._memory_limiter.launch_options(
                self._limits.memory_limit_bytes, process_limit,
            )
            if "creationflags" in containment_opts:
                popen_kwargs["creationflags"] = (
                    popen_kwargs.get("creationflags", 0) | containment_opts["creationflags"]
                )
            if "preexec_fn" in containment_opts:
                popen_kwargs["preexec_fn"] = containment_opts["preexec_fn"]
        process = self._popen(list(self._argv), **popen_kwargs)
        self._process = process
        self._launches += 1
        try:
            if use_native_containment:
                self._memory_token = self._memory_limiter.apply_process_limits(
                    process,
                    self._limits.memory_limit_bytes,
                    process_limit,
                )
                self._memory_limiter.resume(process)
            elif self._limits.memory_limit_bytes is not None:
                self._memory_token = self._memory_limiter.apply(
                    process, self._limits.memory_limit_bytes
                )
            ready = self._read_json(process, self._limits.startup_timeout_seconds)
            if ready != {"type": "ready"}:
                raise ExtensionHostProtocolError("extension startup response must be {type: ready}")
        except (ExtensionHostError, ExtensionMemoryLimitError):
            self._discard_process(process)
            self._process = None
            if process.returncode not in (None, 0):
                self._crashes += 1
            raise

    def _recover_after_failure(self, process: subprocess.Popen[bytes]) -> None:
        self._discard_process(process)
        crashed = process.returncode not in (None, 0)
        if self._process is process:
            self._process = None
        if crashed:
            self._crashes += 1
            if self._crashes > self._limits.max_crashes:
                raise ExtensionHostCrashed("extension crash budget exhausted")
        if self._restarts >= self._limits.max_restarts:
            return
        try:
            self._launch_ready(recovery=True)
        except (ExtensionHostError, ExtensionMemoryLimitError):
            # Preserve the original bounded failure; the next explicit call
            # can observe the exhausted/remaining recovery state.
            self._process = None

    def _require_process(self) -> subprocess.Popen[bytes]:
        process = self._process
        if process is None or process.poll() is not None:
            raise ExtensionHostCrashed("extension process is not running")
        if process.stdin is None or process.stdout is None:
            raise ExtensionHostError("extension process pipes are unavailable")
        return process

    def _write_json(self, process: subprocess.Popen[bytes], value: Mapping[str, Any]) -> None:
        payload = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8") + b"\n"
        if len(payload) > self._limits.max_output_bytes:
            raise ExtensionHostOutputLimit("extension request exceeds output byte bound")
        try:
            process.stdin.write(payload)  # type: ignore[union-attr]
            process.stdin.flush()  # type: ignore[union-attr]
        except (BrokenPipeError, OSError) as exc:
            raise ExtensionHostCrashed("extension process pipe closed") from exc

    def _read_json(self, process: subprocess.Popen[bytes], timeout: float) -> dict[str, Any]:
        if process.stdout is None:
            raise ExtensionHostError("extension stdout pipe is unavailable")
        result_queue: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1)

        def reader() -> None:
            try:
                line = process.stdout.readline(self._limits.max_output_bytes + 1)
                if not line:
                    raise ExtensionHostCrashed("extension closed stdout before a response")
                if len(line) > self._limits.max_output_bytes or not line.endswith(b"\n"):
                    raise ExtensionHostOutputLimit("extension output exceeds byte bound")
                line = line.rstrip(b"\r\n")
                try:
                    text = line.decode("utf-8")
                    _check_json_nesting_depth(text, _MAX_JSON_DEPTH)
                    value = json.loads(text, parse_constant=_reject_json_constant)
                except ExtensionHostError:
                    raise
                except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                    raise ExtensionHostProtocolError("extension response was not valid JSON") from exc
                if not isinstance(value, dict):
                    raise ExtensionHostProtocolError("extension response must be a JSON object")
                value = _sanitize_untrusted(value)
                result_queue.put(("value", value))
            except ExtensionHostError as exc:
                result_queue.put(("error", exc))
            except OSError:
                result_queue.put(("error", ExtensionHostCrashed("extension stdout read failed")))
            except Exception:
                result_queue.put(("error", ExtensionHostProtocolError("extension response could not be parsed")))

        try:
            thread = owned_runtime_thread(target=reader, name="sonder-extension-reader", daemon=True)
            thread.start()
        except ThreadOwnershipRefused as exc:
            # Surface as a host failure so launch/call discard the child
            # instead of keeping one whose response nobody read.
            raise ExtensionHostError("extension reader worker was refused") from exc
        try:
            kind, value = result_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise ExtensionHostTimeout("extension exceeded its bounded timeout") from exc
        if kind == "error":
            raise value  # type: ignore[misc]
        if not isinstance(value, dict):
            raise ExtensionHostProtocolError("extension response must be a JSON object")
        return value

    def _discard_process(self, process: subprocess.Popen[bytes]) -> None:
        token = self._memory_token if self._process is process else None
        if token is not None:
            self._memory_token = None
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        if token is not None:
            try:
                token.close()
            except Exception:
                pass
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


__all__ = [
    "ExtensionHost",
    "ExtensionHostCrashed",
    "ExtensionHostError",
    "ExtensionHostLimits",
    "ExtensionHostOutputLimit",
    "ExtensionHostProtocolError",
    "ExtensionHostStats",
    "ExtensionHostTimeout",
    "KNOWN_EXTENSION_PERMISSIONS",
]
