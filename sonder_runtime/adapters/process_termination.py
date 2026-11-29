"""Bounded process-tree teardown for adapters that own child processes."""
from __future__ import annotations

from collections.abc import Callable
import logging
import os
import signal
import subprocess
from typing import Any

from .process_liveness import PROCESS_ALIVE, PROCESS_DEAD, probe_process
from .process_tree import is_real_popen, terminate_tree

from ..application.jobs.durable_registry import (
    ProcessTreeCleanupReceipt,
    ProcessTreeCleanupRequest,
)


_LOG = logging.getLogger(__name__)


class ProcessTreeSupervisor:
    """Execute bounded, truthful process-tree cleanup requests.

    Windows uses ``taskkill /T`` because it is the OS-owned tree operation.
    POSIX requires an explicit process group; killing only a pid would leave
    descendants alive and therefore cannot satisfy the cleanup contract.
    Dependencies are injectable so the adapter can be tested without creating
    or killing real processes.

    A request rebuilt from durable state (``from_durable_state=True``) names a
    pid recorded before a restart that may since belong to an unrelated
    process.  Such a request is only signalled when it carries the recorded
    process identity and the probe confirms that exact instance is still
    running; without an identity it is refused before any probe or signal.
    Live in-process requests keep the identity-optional behaviour.
    """

    def __init__(
        self,
        *,
        os_module: Any = os,
        signal_module: Any = signal,
        subprocess_module: Any = subprocess,
        platform_name: str | None = None,
        timeout_seconds: float = 5.0,
        process_probe: Callable[[object, str | None], tuple[str, str | None]] = probe_process,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._os = os_module
        self._signal = signal_module
        self._subprocess = subprocess_module
        self._platform = platform_name or getattr(os_module, "name", "")
        self._timeout = float(timeout_seconds)
        if not callable(process_probe):
            raise TypeError("process_probe must be callable")
        self._process_probe = process_probe

    def cleanup(self, request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupReceipt:
        if not isinstance(request, ProcessTreeCleanupRequest):
            raise TypeError("request must be a ProcessTreeCleanupRequest")
        if request.from_durable_state and request.process_identity is None:
            _LOG.warning(
                "refusing durable process-tree cleanup without a recorded "
                "process identity: job_id=%r pid=%d",
                request.job_id, request.process_id,
            )
            return ProcessTreeCleanupReceipt(
                request.job_id, False, complete=False,
                detail=(
                    "refused: durable cleanup request has no recorded process "
                    "identity; the pid may have been reused, so it was not signalled"
                ),
            )
        if request.root_exited and self._platform == "posix":
            if request.process_identity is not None:
                state, observed_identity = self._process_probe(
                    request.process_id, request.process_identity,
                )
                if state != PROCESS_DEAD or observed_identity not in (
                    None, request.process_identity,
                ):
                    return ProcessTreeCleanupReceipt(
                        request.job_id, False, complete=False,
                        detail="root process identity is no longer owned by this job",
                    )
            return self._confirm_exited_group(request)
        if request.process_identity is not None:
            state, observed_identity = self._process_probe(
                request.process_id,
                request.process_identity,
            )
            if (
                state == PROCESS_DEAD
                and observed_identity in (None, request.process_identity)
                and self._platform == "posix"
            ):
                return self._confirm_exited_group(request)
            if state != PROCESS_ALIVE or observed_identity != request.process_identity:
                if (
                    request.from_durable_state
                    and observed_identity is not None
                    and observed_identity != request.process_identity
                ):
                    _LOG.warning(
                        "refusing durable process-tree cleanup: recorded pid now "
                        "belongs to a different process: job_id=%r pid=%d",
                        request.job_id, request.process_id,
                    )
                    return ProcessTreeCleanupReceipt(
                        request.job_id, False, complete=False,
                        detail=(
                            "original process is gone; the recorded pid now "
                            "belongs to a different process and was not signalled"
                        ),
                    )
                return ProcessTreeCleanupReceipt(
                    request.job_id,
                    False,
                    complete=False,
                    detail="process identity is no longer owned by this job",
                )
        if self._platform == "nt":
            return self._windows_cleanup(request)
        if self._platform == "posix":
            return self._posix_cleanup(request)
        return ProcessTreeCleanupReceipt(
            request.job_id, False, complete=False,
            detail="unsupported platform; full process-tree cleanup is unproven",
        )

    def _confirm_exited_group(
        self, request: ProcessTreeCleanupRequest
    ) -> ProcessTreeCleanupReceipt:
        """Prove absence after root reaping; kill surviving group members."""
        if request.process_group_id != request.process_id:
            return ProcessTreeCleanupReceipt(
                request.job_id, False, complete=False,
                detail="recorded root-owned process group is unavailable",
            )
        try:
            self._os.killpg(request.process_group_id, 0)
        except ProcessLookupError:
            return ProcessTreeCleanupReceipt(
                request.job_id, True, complete=True,
                detail="recorded process group is absent after root exit",
            )
        except OSError:
            return ProcessTreeCleanupReceipt(
                request.job_id, False, complete=False,
                detail="root exited but process-group absence is unproven",
            )
        if request.process_identity is None:
            return ProcessTreeCleanupReceipt(
                request.job_id, False, complete=False,
                detail="root identity is unavailable; live group cannot be signalled safely",
            )
        try:
            self._os.killpg(request.process_group_id, self._signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            return ProcessTreeCleanupReceipt(
                request.job_id, True, complete=False,
                detail=f"process-group termination failed: {type(exc).__name__}",
            )
        return ProcessTreeCleanupReceipt(
            request.job_id, True, complete=False,
            detail="surviving process group was signalled; absence awaits proof",
        )

    def _windows_cleanup(self, request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupReceipt:
        try:
            result = self._subprocess.run(
                ["taskkill", "/PID", str(request.process_id), "/T", "/F"],
                stdin=self._subprocess.DEVNULL,
                stdout=self._subprocess.DEVNULL,
                stderr=self._subprocess.DEVNULL,
                timeout=self._timeout,
                check=False,
                shell=False,
            )
        except (OSError, self._subprocess.SubprocessError) as exc:
            return ProcessTreeCleanupReceipt(
                request.job_id, True, complete=False,
                detail=f"taskkill failed: {type(exc).__name__}",
            )
        # taskkill has no retained containment handle or descendant census.
        # Native Job Object owners provide their proof outside this fallback.
        return ProcessTreeCleanupReceipt(
            request.job_id, True, complete=False,
            detail=(
                "taskkill returned success; Windows tree absence remains unproven"
                if getattr(result, "returncode", 1) == 0
                else "taskkill did not confirm tree termination"
            ),
        )

    def _posix_cleanup(self, request: ProcessTreeCleanupRequest) -> ProcessTreeCleanupReceipt:
        if request.process_group_id is None:
            return ProcessTreeCleanupReceipt(
                request.job_id, False, complete=False,
                detail="process_group_id is required to prove descendant cleanup",
            )
        try:
            self._os.killpg(request.process_group_id, self._signal.SIGKILL)
        except ProcessLookupError:
            return ProcessTreeCleanupReceipt(
                request.job_id, True, complete=True,
                detail="process group already exited",
            )
        except OSError as exc:
            return ProcessTreeCleanupReceipt(
                request.job_id, True, complete=False,
                detail=f"process-group termination failed: {type(exc).__name__}",
            )
        return ProcessTreeCleanupReceipt(
            request.job_id, True, complete=True,
            detail="process group termination requested",
        )


def terminate_process_tree(
    proc: Any,
    *,
    os_module: Any = os,
    signal_module: Any = signal,
    subprocess_module: Any = subprocess,
) -> None:
    """Best-effort teardown of a process and its ordinary descendants.

    The optional modules keep the compatibility wrapper testable without
    coupling this adapter to the legacy module's imports.
    """
    if proc.poll() is not None:
        return
    if (
        os_module is os
        and subprocess_module is subprocess
        and is_real_popen(proc)
    ):
        # A real child under the real OS: the tree adapter also reaps the root
        # and escalates; the branches below serve injected test doubles.
        terminate_tree(proc, grace_seconds=0.2, kill_wait_seconds=2.0)
        return
    pid = getattr(proc, "pid", None)
    if os_module.name == "nt" and pid:
        try:
            subprocess_module.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess_module.DEVNULL,
                stdout=subprocess_module.DEVNULL,
                stderr=subprocess_module.DEVNULL,
                timeout=5,
                check=False,
                shell=False,
            )
            return
        except (OSError, subprocess_module.SubprocessError):
            pass
    elif pid:
        try:
            os_module.killpg(pid, signal_module.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


__all__ = ["ProcessTreeSupervisor", "terminate_process_tree"]
