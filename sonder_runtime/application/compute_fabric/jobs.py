"""Catalog-bound remote compute job contracts and worker orchestration."""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import hashlib

logger = logging.getLogger(__name__)
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat as stat_module
import tempfile
from threading import RLock
from typing import Any, Callable, Mapping

from ..execution.process_jobs import ProcessJobProvider, ProcessJobRequest
from ..execution.effect_journal import EffectJournalError, EffectState
from ..execution.worker_bindings import AuthenticatedWorkerBinding, journaled_effect, _digest as _effect_request_digest
from ..ports.jobs import JobIdentity
from ...domain.artifact_retention import (
    ArtifactCacheEntry,
    ArtifactCachePage,
    ArtifactGcAction,
    ArtifactGcPlan,
    ArtifactGcPolicy,
    ArtifactReference,
    ArtifactReferenceKind,
    ArtifactReferencePage,
    ArtifactReferenceState,
    ArtifactTombstone,
    ArtifactTombstoneKind,
    ArtifactTombstonePage,
    plan_artifact_gc,
)
from ...domain.common.errors import CapacityExceeded, Conflict, DependencyUnavailable, InvalidInput, NotFound
from ...domain.compute_fabric import WorkloadKind
from .capacity import WorkerBudget, WorkerCapacity, bounded_positive
from .artifact_spool import (
    ArtifactSpoolConflict,
    ArtifactSpoolError,
    PrivateDirectoryAnchor,
)
from .spool_budget import (
    counted_directories, locked_spool, reap_stale_directories,
    reap_stray_spool_files, regular_file_bytes,
)


_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENVIRONMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_OPTION = re.compile(r"^--?[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_BOUNDED_OPTION_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TERMINAL_RECEIPT_STATES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
_REMOTE_JOB_STATES = frozenset({
    "pending", "claimed", "running", "paused", "cancelling",
    "cancellation_requested", "succeeded", "failed", "cancelled", "interrupted",
})
MAX_COMPUTE_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_COMPUTE_ARTIFACTS = 256
DEFAULT_MAX_INPUT_STAGING_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_MAX_INPUT_SPOOL_BYTES = 32 * 1024 * 1024 * 1024
DEFAULT_MAX_ARTIFACT_SPOOL_BYTES = 32 * 1024 * 1024 * 1024
DEFAULT_MAX_ARTIFACT_SPOOL_JOBS = 1024
DEFAULT_ARTIFACT_RETENTION_SECONDS = 14 * 86400
MIN_COMPUTE_DISK_HEADROOM_BYTES = 512 * 1024 * 1024
_ARTIFACT_LOCK_STRIPES = 64
_SPOOL_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SPOOL_SNAPSHOT_FILE = re.compile(r"[0-9a-f]{64}|snapshot-[a-z0-9_]+\.part")
_SPOOL_ALLOWED_FILE = re.compile(
    r"[0-9a-f]{64}|snapshot-[a-z0-9_]+\.part|binding\.json|receipt\.json|tombstone\.json"
)
# Upper bound on journaled cancellation attempts for one compute job.  Each
# retry needs every earlier attempt settled, so this also bounds the keyed
# journal lookups a cancel performs to derive its attempt identity.
MAX_COMPUTE_CANCEL_ATTEMPTS = 32


def _identity(value: str, label: str) -> str:
    if not isinstance(value, str) or not _IDENTITY.fullmatch(value):
        raise ValueError(f"{label} must be a bounded stable identity")
    return value


def _open_regular_file(path: Path, refuse: Callable[[], Exception]):
    """Open ``path`` for binary reading only when it is a regular file.

    The open uses ``O_NONBLOCK`` where the platform has it, so a FIFO at
    ``path`` cannot block the caller (and any lock it holds) waiting for a
    writer; the descriptor is checked with ``fstat`` and blocking mode is
    restored before the stream is returned. Anything that is not a regular
    file is closed and ``refuse()`` is raised. The caller owns the stream.
    """
    nonblock = getattr(os, "O_NONBLOCK", 0)
    flags = (os.O_RDONLY | nonblock | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_CLOEXEC", 0))
    descriptor = os.open(path, flags)
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            raise refuse()
        if nonblock:
            import fcntl

            current = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            fcntl.fcntl(descriptor, fcntl.F_SETFL, current & ~nonblock)
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def _relative(value: str, label: str, *, allow_dot: bool = True) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        raise ValueError(f"{label} must be a bounded relative path")
    normalized = value.replace("\\", "/")
    if normalized == ".":
        if allow_dot:
            return normalized
        raise ValueError(f"{label} must name a relative artifact")
    path = PurePosixPath(normalized)
    if (
        not path.parts
        or normalized.startswith("/")
        or ":" in path.parts[0]
        or ".." in path.parts
    ):
        raise ValueError(f"{label} must not escape its workspace")
    return normalized


def _digest(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class _SpoolTombstoneInvalid(InvalidInput):
    """A stage tombstone is unreadable or bound to another job."""


class ArgumentPolicy(StrEnum):
    NONE = "none"
    BOUNDED = "bounded"
    RELATIVE_PATHS_AND_TEST_SELECTORS = "relative-paths-and-test-selectors"


@dataclass(frozen=True, slots=True)
class DigestBoundInput:
    name: str
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        _relative(self.name, "input artifact name", allow_dot=False)
        if (
            isinstance(self.size_bytes, bool)
            or not isinstance(self.size_bytes, int)
            or not 0 <= self.size_bytes <= 1 << 40
        ):
            raise ValueError("input artifact size must be within 0..2^40")
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise ValueError("input artifact digest must be SHA-256")


@dataclass(frozen=True, slots=True)
class JobCatalogEntry:
    entry_id: str
    workload: WorkloadKind
    program: str
    fixed_args: tuple[str, ...] = ()
    argument_policy: ArgumentPolicy = ArgumentPolicy.NONE
    environment_allowlist: frozenset[str] = frozenset()
    workspace_mappings: frozenset[str] = frozenset()
    allowed_flags: frozenset[str] = frozenset()
    allowed_bounded_options: frozenset[str] = frozenset()
    allowed_relative_path_options: frozenset[str] = frozenset()
    memory_limit_bytes: int | None = None
    artifact_paths: tuple[str, ...] = ()
    memory_reservation_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.memory_reservation_bytes is not None:
            bounded_positive(self.memory_reservation_bytes, "catalog memory reservation")
        _identity(self.entry_id, "catalog entry id")
        if self.workload is WorkloadKind.INFERENCE:
            raise ValueError("inference remains owned by the model gateway")
        if (
            not isinstance(self.program, str)
            or not self.program
            or len(self.program) > 4096
            or "\x00" in self.program
            or not (
                PurePosixPath(self.program).is_absolute()
                or PureWindowsPath(self.program).is_absolute()
            )
        ):
            raise ValueError("catalog program must be an absolute bounded path")
        if len(self.fixed_args) > 64 or any(
            not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value
            for value in self.fixed_args
        ):
            raise ValueError("catalog fixed_args exceeds its bound")
        if not isinstance(self.argument_policy, ArgumentPolicy):
            raise ValueError("catalog argument_policy is invalid")
        if len(self.environment_allowlist) > 32 or any(
            not _ENVIRONMENT.fullmatch(value) for value in self.environment_allowlist
        ):
            raise ValueError("catalog environment allowlist is invalid")
        for mapping in self.workspace_mappings:
            _identity(mapping, "catalog workspace mapping")
        option_sets = (
            self.allowed_flags,
            self.allowed_bounded_options,
            self.allowed_relative_path_options,
        )
        if any(not _OPTION.fullmatch(option) for values in option_sets for option in values):
            raise ValueError("catalog options must be bounded option names")
        if any(left & right for index, left in enumerate(option_sets) for right in option_sets[index + 1:]):
            raise ValueError("catalog option names must have one value policy")
        if self.memory_limit_bytes is not None and (
            isinstance(self.memory_limit_bytes, bool)
            or not isinstance(self.memory_limit_bytes, int)
            or not 1 <= self.memory_limit_bytes <= 1 << 50
        ):
            raise ValueError("catalog memory_limit_bytes must be within 1..2^50")
        if len(self.artifact_paths) > MAX_COMPUTE_ARTIFACTS:
            raise ValueError(
                f"catalog artifact path count exceeds {MAX_COMPUTE_ARTIFACTS}"
            )
        normalized_artifacts = [
            _relative(path, "catalog artifact path", allow_dot=False)
            for path in self.artifact_paths
        ]
        if len(normalized_artifacts) != len(set(normalized_artifacts)):
            raise ValueError("catalog artifact paths must be unique")

    def argv_for(self, arguments: tuple[str, ...]) -> tuple[str, ...]:
        _validate_arguments(
            arguments,
            self.argument_policy,
            allowed_flags=self.allowed_flags,
            allowed_bounded_options=self.allowed_bounded_options,
            allowed_relative_path_options=self.allowed_relative_path_options,
        )
        return (self.program, *self.fixed_args, *arguments)

    def environment_for(
        self,
        environment: tuple[tuple[str, str], ...],
    ) -> tuple[tuple[str, str], ...]:
        seen: set[str] = set()
        for key, value in environment:
            if key not in self.environment_allowlist:
                raise ValueError(f"environment key {key!r} is not allowed by the catalog")
            if key in seen:
                raise ValueError("environment keys must be unique")
            if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
                raise ValueError("environment value exceeds its bound")
            seen.add(key)
        return tuple(sorted(environment))


def _validate_arguments(
    arguments: tuple[str, ...],
    policy: ArgumentPolicy,
    *,
    allowed_flags: frozenset[str] = frozenset(),
    allowed_bounded_options: frozenset[str] = frozenset(),
    allowed_relative_path_options: frozenset[str] = frozenset(),
) -> None:
    if not isinstance(arguments, tuple) or len(arguments) > 64 or any(
        not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value
        for value in arguments
    ):
        raise ValueError("arguments exceed their bound")
    if policy is ArgumentPolicy.NONE and arguments:
        raise ValueError("catalog entry does not accept arguments")
    for value in arguments:
        if value.startswith("-"):
            option, separator, option_value = value.partition("=")
            if not _OPTION.fullmatch(option):
                raise ValueError("argument option name is invalid")
            if not separator:
                if option not in allowed_flags:
                    raise ValueError(f"argument option {option!r} is not allowed by the catalog")
                continue
            if option in allowed_bounded_options:
                if not _BOUNDED_OPTION_VALUE.fullmatch(option_value):
                    raise ValueError(f"argument option {option!r} has an invalid bounded value")
                continue
            if option in allowed_relative_path_options:
                _relative(option_value, f"argument option {option!r}")
                continue
            raise ValueError(f"argument option {option!r} is not allowed by the catalog")
        if policy is ArgumentPolicy.RELATIVE_PATHS_AND_TEST_SELECTORS:
            path_part = value.split("::", 1)[0]
            _relative(path_part, "argument")
        elif policy is ArgumentPolicy.BOUNDED:
            _relative(value, "argument")


def _validate_envelope_arguments(arguments: tuple[str, ...]) -> None:
    """Validate transport shape without granting any catalog option authority."""
    if not isinstance(arguments, tuple) or len(arguments) > 64 or any(
        not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value
        for value in arguments
    ):
        raise ValueError("arguments exceed their bound")
    for value in arguments:
        if value.startswith("-"):
            option = value.partition("=")[0]
            if not _OPTION.fullmatch(option):
                raise ValueError("argument option name is invalid")
            continue
        _relative(value.split("::", 1)[0], "argument")


def _relative_argument_paths(
    entry: JobCatalogEntry,
    arguments: tuple[str, ...],
) -> tuple[str, ...]:
    paths: list[str] = []
    for value in arguments:
        if value.startswith("-"):
            option, separator, option_value = value.partition("=")
            if separator and option in entry.allowed_relative_path_options:
                paths.append(option_value)
        elif entry.argument_policy is ArgumentPolicy.RELATIVE_PATHS_AND_TEST_SELECTORS:
            paths.append(value.split("::", 1)[0])
        elif entry.argument_policy is ArgumentPolicy.BOUNDED:
            # A positional (e.g. cmake --build <dir>) may name a path; resolve-
            # contain it so a workspace symlink cannot point it outside.
            paths.append(value)
    return tuple(paths)


@dataclass(frozen=True, slots=True)
class RemoteJobEnvelope:
    controller_job_id: str
    idempotency_key: str
    workload: WorkloadKind
    catalog_entry_id: str
    workspace_mapping: str
    relative_cwd: str
    arguments: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]
    deadline_seconds: int
    idempotent: bool
    request_sha256: str
    input_artifacts: tuple[DigestBoundInput, ...] = ()

    @classmethod
    def create(
        cls,
        *,
        controller_job_id: str,
        idempotency_key: str,
        workload: WorkloadKind,
        catalog_entry_id: str,
        workspace_mapping: str,
        relative_cwd: str = ".",
        arguments: tuple[str, ...] = (),
        environment: tuple[tuple[str, str], ...] = (),
        deadline_seconds: int = 300,
        idempotent: bool = False,
        input_artifacts: tuple[DigestBoundInput, ...] = (),
    ) -> "RemoteJobEnvelope":
        values = {
            "controller_job_id": controller_job_id,
            "idempotency_key": idempotency_key,
            "workload": workload,
            "catalog_entry_id": catalog_entry_id,
            "workspace_mapping": workspace_mapping,
            "relative_cwd": relative_cwd,
            "arguments": arguments,
            "environment": environment,
            "deadline_seconds": deadline_seconds,
            "idempotent": idempotent,
            "input_artifacts": input_artifacts,
        }
        canonical = cls._canonical_values(**values)
        return cls(**values, request_sha256=_digest(canonical))

    @staticmethod
    def _canonical_values(**values: Any) -> dict[str, Any]:
        _identity(values["controller_job_id"], "controller_job_id")
        _identity(values["idempotency_key"], "idempotency_key")
        if not isinstance(values["workload"], WorkloadKind):
            raise ValueError("workload is invalid")
        if values["workload"] is WorkloadKind.INFERENCE:
            raise ValueError("inference remains owned by the model gateway")
        _identity(values["catalog_entry_id"], "catalog_entry_id")
        _identity(values["workspace_mapping"], "workspace_mapping")
        relative_cwd = _relative(values["relative_cwd"], "relative_cwd")
        arguments = values["arguments"]
        _validate_envelope_arguments(arguments)
        environment = values["environment"]
        if not isinstance(environment, tuple) or len(environment) > 32:
            raise ValueError("environment exceeds its bound")
        seen: set[str] = set()
        for pair in environment:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("environment entries must be key/value pairs")
            key, value = pair
            if not isinstance(key, str) or not _ENVIRONMENT.fullmatch(key) or key in seen:
                raise ValueError("environment keys must be unique valid names")
            if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
                raise ValueError("environment value exceeds its bound")
            seen.add(key)
        deadline = values["deadline_seconds"]
        if isinstance(deadline, bool) or not isinstance(deadline, int) or not 1 <= deadline <= 86_400:
            raise ValueError("deadline_seconds must be within 1..86400")
        if not isinstance(values["idempotent"], bool):
            raise ValueError("idempotent must be boolean")
        input_artifacts = values["input_artifacts"]
        if (
            not isinstance(input_artifacts, tuple)
            or len(input_artifacts) > 64
            or any(not isinstance(item, DigestBoundInput) for item in input_artifacts)
        ):
            raise ValueError("input artifacts must be a bounded typed tuple")
        names = [item.name for item in input_artifacts]
        if len(names) != len(set(names)):
            raise ValueError("input artifact names must be unique")
        if sum(item.size_bytes for item in input_artifacts) > 1 << 40:
            raise ValueError("input artifact total exceeds 2^40 bytes")
        return {
            "controller_job_id": values["controller_job_id"],
            "idempotency_key": values["idempotency_key"],
            "workload": values["workload"].value,
            "catalog_entry_id": values["catalog_entry_id"],
            "workspace_mapping": values["workspace_mapping"],
            "relative_cwd": relative_cwd,
            "arguments": list(arguments),
            "environment": [list(pair) for pair in sorted(environment)],
            "deadline_seconds": deadline,
            "idempotent": values["idempotent"],
            "input_artifacts": [
                {"name": item.name, "size_bytes": item.size_bytes, "sha256": item.sha256}
                for item in sorted(input_artifacts, key=lambda item: item.name)
            ],
        }

    def __post_init__(self) -> None:
        self.verify()

    def canonical(self) -> dict[str, Any]:
        return self._canonical_values(
            controller_job_id=self.controller_job_id,
            idempotency_key=self.idempotency_key,
            workload=self.workload,
            catalog_entry_id=self.catalog_entry_id,
            workspace_mapping=self.workspace_mapping,
            relative_cwd=self.relative_cwd,
            arguments=self.arguments,
            environment=self.environment,
            deadline_seconds=self.deadline_seconds,
            idempotent=self.idempotent,
            input_artifacts=self.input_artifacts,
        )

    def verify(self) -> None:
        if not isinstance(self.request_sha256, str) or not _SHA256.fullmatch(self.request_sha256):
            raise ValueError("request digest must be a SHA-256 value")
        if _digest(self.canonical()) != self.request_sha256:
            raise ValueError("request digest does not match the envelope")


@dataclass(frozen=True, slots=True)
class RemoteArtifactReceipt:
    name: str
    size_bytes: int
    mime_type: str
    sha256: str

    def __post_init__(self) -> None:
        _relative(self.name, "artifact name", allow_dot=False)
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int) or self.size_bytes < 0:
            raise ValueError("artifact size must be non-negative")
        if not isinstance(self.mime_type, str) or not self.mime_type or len(self.mime_type) > 255:
            raise ValueError("artifact MIME type must be bounded")
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise ValueError("artifact digest must be SHA-256")


@dataclass(frozen=True, slots=True)
class RemoteArtifactPayload:
    receipt: RemoteArtifactReceipt
    content: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, RemoteArtifactReceipt):
            raise TypeError("artifact payload requires a receipt")
        if not isinstance(self.content, bytes):
            raise TypeError("artifact payload content must be bytes")
        if len(self.content) != self.receipt.size_bytes:
            raise ValueError("artifact payload size does not match its receipt")
        if hashlib.sha256(self.content).hexdigest() != self.receipt.sha256:
            raise ValueError("artifact payload digest does not match its receipt")


@dataclass(frozen=True, slots=True)
class RemoteJobReceipt:
    worker_id: str
    remote_job_id: str
    controller_job_id: str
    idempotency_key: str
    request_sha256: str
    state: str
    process_id: int | None = None
    artifacts: tuple[RemoteArtifactReceipt, ...] = ()
    output_preview: str = ""
    output_watermark: int = 0
    output_truncated: bool = False
    artifact_error: str = ""

    def __post_init__(self) -> None:
        for value, label in (
            (self.worker_id, "worker_id"),
            (self.remote_job_id, "remote_job_id"),
            (self.controller_job_id, "controller_job_id"),
            (self.idempotency_key, "idempotency_key"),
        ):
            _identity(value, label)
        if not _SHA256.fullmatch(self.request_sha256):
            raise ValueError("receipt request digest must be SHA-256")
        if self.state not in _REMOTE_JOB_STATES:
            raise ValueError("receipt state is not a recognized bounded state")
        if self.process_id is not None and (
            isinstance(self.process_id, bool) or not isinstance(self.process_id, int) or self.process_id < 1
        ):
            raise ValueError("receipt process id must be positive")
        if len(self.artifacts) > MAX_COMPUTE_ARTIFACTS:
            raise ValueError("receipt artifact count exceeds its bound")
        if not isinstance(self.output_preview, str) or len(
            self.output_preview.encode("utf-8")
        ) > 16 * 1024:
            raise ValueError("receipt output preview exceeds its bound")
        if (
            isinstance(self.output_watermark, bool)
            or not isinstance(self.output_watermark, int)
            or self.output_watermark < 0
        ):
            raise ValueError("receipt output watermark must be non-negative")
        if not isinstance(self.output_truncated, bool):
            raise ValueError("receipt output truncation flag must be boolean")
        if not isinstance(self.artifact_error, str) or len(self.artifact_error) > 512:
            raise ValueError("receipt artifact error must be a bounded string")


def validate_remote_job_receipt(
    receipt: RemoteJobReceipt,
    *,
    worker_id: str,
    controller_job_id: str | None = None,
    idempotency_key: str | None = None,
    request_sha256: str | None = None,
    remote_job_id: str | None = None,
) -> RemoteJobReceipt:
    """Fail closed unless a receipt belongs to the exact requested operation."""
    if not isinstance(receipt, RemoteJobReceipt):
        raise DependencyUnavailable("compute job response is not a receipt")
    expected = (
        ("worker identity", receipt.worker_id, worker_id),
        ("controller identity", receipt.controller_job_id, controller_job_id),
        ("idempotency identity", receipt.idempotency_key, idempotency_key),
        ("request digest", receipt.request_sha256, request_sha256),
        ("remote job identity", receipt.remote_job_id, remote_job_id),
    )
    for label, actual, wanted in expected:
        if wanted is not None and actual != wanted:
            raise DependencyUnavailable(f"compute job receipt {label} mismatch")
    return receipt


class ComputeJobWorker:
    def __init__(
        self,
        *,
        worker_id: str,
        catalog: Mapping[str, JobCatalogEntry],
        workspace_mappings: Mapping[str, Path],
        provider: ProcessJobProvider,
        capacity: WorkerCapacity | None = None,
        budget: WorkerBudget | Callable[[], WorkerBudget] | None = None,
        reservation_seconds: int = 30,
        effect_binding: AuthenticatedWorkerBinding | None = None,
        max_input_staging_bytes: int = DEFAULT_MAX_INPUT_STAGING_BYTES,
        max_input_spool_bytes: int = DEFAULT_MAX_INPUT_SPOOL_BYTES,
        max_artifact_spool_bytes: int = DEFAULT_MAX_ARTIFACT_SPOOL_BYTES,
        max_artifact_spool_jobs: int = DEFAULT_MAX_ARTIFACT_SPOOL_JOBS,
        artifact_retention_seconds: int = DEFAULT_ARTIFACT_RETENTION_SECONDS,
        min_disk_headroom_bytes: int = MIN_COMPUTE_DISK_HEADROOM_BYTES,
    ) -> None:
        _identity(worker_id, "worker_id")
        if set(catalog) != {entry.entry_id for entry in catalog.values()}:
            raise ValueError("catalog keys must exactly match entry identities")
        roots: dict[str, Path] = {}
        for name, root in workspace_mappings.items():
            _identity(name, "workspace mapping")
            resolved = Path(root).resolve()
            if not resolved.is_absolute():
                raise ValueError("workspace mapping roots must be absolute")
            roots[name] = resolved
        if (capacity is None) != (budget is None):
            raise ValueError("worker capacity and budget must be configured together")
        bounded_positive(reservation_seconds, "reservation_seconds", 300)
        for name, value, upper in (
            ("max_input_staging_bytes", max_input_staging_bytes, 1 << 40),
            ("max_input_spool_bytes", max_input_spool_bytes, 1 << 40),
            ("max_artifact_spool_bytes", max_artifact_spool_bytes, 1 << 40),
            ("min_disk_headroom_bytes", min_disk_headroom_bytes, 1 << 40),
        ):
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError(f"{name} must be within 1..{upper}")
        if max_input_staging_bytes > max_input_spool_bytes:
            raise ValueError("per-job input staging limit exceeds spool limit")
        if type(max_artifact_spool_jobs) is not int or not 1 <= max_artifact_spool_jobs <= 4096:
            raise ValueError("max_artifact_spool_jobs must be within 1..4096")
        if (type(artifact_retention_seconds) is not int
                or not 1 <= artifact_retention_seconds <= 30 * 86400):
            raise ValueError("artifact_retention_seconds must be within 1..30 days")
        self._max_input_staging_bytes = max_input_staging_bytes
        self._max_input_spool_bytes = max_input_spool_bytes
        self._max_artifact_spool_bytes = max_artifact_spool_bytes
        self._max_artifact_spool_jobs = max_artifact_spool_jobs
        self._artifact_retention_seconds = artifact_retention_seconds
        self._min_disk_headroom_bytes = min_disk_headroom_bytes
        self._capacity = capacity
        self._budget = budget
        self._reservation_seconds = reservation_seconds
        self.worker_id = worker_id
        self._catalog = dict(catalog)
        self._workspaces = roots
        self._provider = provider
        if effect_binding is not None and not isinstance(
            effect_binding, AuthenticatedWorkerBinding
        ):
            raise TypeError("effect_binding must be an AuthenticatedWorkerBinding")
        self._effect_binding = effect_binding
        self._by_idempotency: dict[str, RemoteJobReceipt] = {}
        self._by_job: dict[str, RemoteJobReceipt] = {}
        self._artifact_context: dict[
            str, tuple[Path, Path, tuple[str, ...]]
        ] = {}
        self._input_stages: dict[str, Path] = {}
        self._lock = RLock()
        self._artifact_locks = tuple(RLock() for _ in range(_ARTIFACT_LOCK_STRIPES))
        try:
            self._artifact_root = PrivateDirectoryAnchor.open_base(
                self._artifact_stage_base()
            )
        except (ArtifactSpoolError, OSError) as exc:
            raise InvalidInput("private compute artifact spool is unsafe") from exc
        if self._effect_binding is not None:
            self._effect_binding.recover_before_restart()
        self._rehydrate()
        logger.info(f"compute job worker initialized: worker_id={worker_id!r}, catalog_entries={sorted(catalog.keys())}, workspace_mappings={sorted(roots.keys())}")

    def _rehydrate(self) -> None:
        recover = getattr(self._provider, "recover", None)
        if not callable(recover):
            return
        for view in recover(kind_prefix="compute-", limit=1024):
            record = view.record
            metadata = getattr(view, "metadata", None) or {}
            if metadata.get("compute_worker_id") != self.worker_id:
                continue
            controller_job_id = metadata.get("compute_controller_job_id")
            request_sha256 = metadata.get("compute_request_sha256")
            if not isinstance(controller_job_id, str) or not isinstance(request_sha256, str):
                continue
            try:
                receipt = RemoteJobReceipt(
                    worker_id=self.worker_id,
                    remote_job_id=record.identity.job_id,
                    controller_job_id=controller_job_id,
                    idempotency_key=record.identity.idempotency_key,
                    request_sha256=request_sha256,
                    state=record.status.value,
                    process_id=getattr(view, "process_id", None),
                )
            except ValueError:
                continue
            prior = self._by_idempotency.get(receipt.idempotency_key)
            if prior is not None and prior.request_sha256 != receipt.request_sha256:
                logger.critical(f"durable compute idempotency metadata is inconsistent: idempotency_key={receipt.idempotency_key!r}, worker_id={self.worker_id!r} — state corruption detected during rehydration")
                raise Conflict("durable compute idempotency metadata is inconsistent")
            self._by_idempotency[receipt.idempotency_key] = receipt
            self._by_job[receipt.remote_job_id] = receipt
            catalog_entry_id = metadata.get("compute_catalog_entry_id")
            workspace_mapping = metadata.get("compute_workspace_mapping")
            relative_cwd = metadata.get("compute_relative_cwd")
            entry = self._catalog.get(catalog_entry_id)
            root = self._workspaces.get(workspace_mapping)
            if (
                entry is not None
                and root is not None
                and isinstance(relative_cwd, str)
            ):
                cwd = (root / relative_cwd).resolve()
                if cwd.is_relative_to(root):
                    self._artifact_context[receipt.remote_job_id] = (
                        root, cwd, entry.artifact_paths,
                    )
            raw_stage = metadata.get("compute_input_stage")
            if isinstance(raw_stage, str) and raw_stage:
                stage = Path(raw_stage).resolve()
                base = self._input_stage_base().resolve()
                if stage.is_relative_to(base) and stage.is_dir():
                    self._input_stages[receipt.remote_job_id] = stage

    def submit(self, envelope: RemoteJobEnvelope) -> RemoteJobReceipt:
        if self._effect_binding is not None:
            with self._lock:
                prior = self._by_idempotency.get(envelope.idempotency_key)
            if prior is not None:
                if prior.request_sha256 != envelope.request_sha256:
                    raise Conflict("idempotency key is already bound to another request")
                return prior
            # A catalog or path refusal cannot have launched a process. Reject
            # it before admitting an effect intent, which otherwise becomes
            # uncertain and fences every later compute submission.
            self._validated_launch(envelope)
            self._reject_occupied_capacity_before_intent(envelope)
            return journaled_effect(
                self._effect_binding,
                operation_id=f"compute-submit:{self.worker_id}:{envelope.idempotency_key}",
                idempotency_key=envelope.idempotency_key,
                request=envelope,
                invoke=lambda: self._submit_unjournaled(envelope),
                receipt_key=lambda result: result.remote_job_id,
                reconciliation="idempotent",
            )
        return self._submit_unjournaled(envelope)

    def _reject_occupied_capacity_before_intent(self, envelope: RemoteJobEnvelope) -> None:
        """Avoid an effect intent for a known admission-only capacity refusal.

        The durable reservation remains the authoritative race-safe gate in
        ``_submit_unjournaled``.  This read-only check prevents a caller from
        turning a clearly occupied slot into an uncertain effect that blocks
        a later retry after the running job is cancelled.
        """
        if self._capacity is None:
            return
        entry = self._catalog.get(envelope.catalog_entry_id)
        list_capacity = getattr(self._capacity, "list_capacity", None)
        if entry is None or not callable(list_capacity):
            return
        budget = self._budget() if callable(self._budget) else self._budget
        demand = budget.memory_bytes if entry.memory_reservation_bytes is None else entry.memory_reservation_bytes
        if budget.memory_bytes == 0 or demand > budget.memory_bytes:
            raise CapacityExceeded("worker RAM budget is unconfigured or insufficient")
        rows = list_capacity(host_id=budget.host_id, limit=256)
        if len(rows) >= 256:
            return  # The transactional reservation remains authoritative.
        now = datetime.now(timezone.utc)
        occupied = tuple(
            row for row in rows
            if row.state == "dispatched" or (
                row.state == "reserved" and datetime.fromisoformat(row.expires_at) > now
            )
        )
        if (
            len(occupied) >= budget.max_jobs
            or sum(row.memory_bytes for row in occupied) + demand > budget.memory_bytes
        ):
            raise CapacityExceeded("worker catalog capacity is occupied")

    def _validated_launch(self, envelope: RemoteJobEnvelope):
        """Check deterministic launch inputs without admitting an effect."""
        try:
            envelope.verify()
        except (TypeError, ValueError) as exc:
            raise InvalidInput(f"compute job envelope digest/shape is invalid: {exc}") from exc
        entry = self._catalog.get(envelope.catalog_entry_id)
        if entry is None:
            raise InvalidInput("compute job catalog entry is not configured")
        if entry.workload is not envelope.workload:
            raise InvalidInput("compute job workload does not match its catalog entry")
        if envelope.workspace_mapping not in entry.workspace_mappings:
            raise InvalidInput("compute job workspace is not allowed by its catalog entry")
        root = self._workspaces.get(envelope.workspace_mapping)
        if root is None:
            raise InvalidInput("compute job workspace mapping is not configured")
        try:
            cwd = (root / envelope.relative_cwd).resolve()
            if not cwd.is_relative_to(root):
                raise ValueError("workspace escape")
            argv = entry.argv_for(envelope.arguments)
            for relative_path in _relative_argument_paths(entry, envelope.arguments):
                resolved_argument = (cwd / relative_path).resolve()
                if not resolved_argument.is_relative_to(root):
                    raise ValueError("argument path would escape its configured workspace")
            environment = entry.environment_for(envelope.environment)
        except ValueError as exc:
            raise InvalidInput(str(exc)) from exc
        return entry, root, cwd, argv, environment

    def _submit_unjournaled(self, envelope: RemoteJobEnvelope) -> RemoteJobReceipt:
        logger.debug(f"ComputeJobWorker.submit: worker_id={self.worker_id!r}, catalog_entry={envelope.catalog_entry_id!r}, idempotency_key={envelope.idempotency_key!r}, workload={envelope.workload.value!r}")
        try:
            envelope.verify()
        except (TypeError, ValueError) as exc:
            raise InvalidInput(f"compute job envelope digest/shape is invalid: {exc}") from exc
        with self._lock:
            prior = self._by_idempotency.get(envelope.idempotency_key)
            if prior is not None:
                if prior.request_sha256 != envelope.request_sha256:
                    raise Conflict("idempotency key is already bound to another request")
                logger.warning(f"returning prior compute job for duplicate idempotency key: idempotency_key={envelope.idempotency_key!r}, state={prior.state!r}")
                return prior
        entry, root, cwd, argv, environment = self._validated_launch(envelope)
        remote_job_id = "cf-" + hashlib.sha256(
            f"{self.worker_id}\x00{envelope.idempotency_key}".encode("utf-8")
        ).hexdigest()[:24]
        input_stage = None
        if envelope.input_artifacts:
            try:
                requested = sum(item.size_bytes for item in envelope.input_artifacts)
                if requested > self._max_input_staging_bytes:
                    raise ValueError("input staging exceeds the per-job limit")
                with PrivateDirectoryAnchor.open_base(self._input_stage_base()) as input_root:
                    spool = input_root.path
                    with locked_spool(spool):
                        # Stages older than any job deadline (<= 1 day) are leftovers.
                        input_root.validate()
                        reap_stale_directories(spool, max_age_seconds=2 * 86400)
                        reap_stray_spool_files(spool)
                        stages = tuple(counted_directories(spool, max_directories=64))
                        if len(stages) >= 64:
                            raise ValueError("input staging exceeds the stage count limit")
                        occupied = sum(regular_file_bytes(path) for path in stages)
                        if occupied + requested > self._max_input_spool_bytes:
                            raise ValueError("input staging exceeds the aggregate limit")
                        if shutil.disk_usage(spool).free < requested + self._min_disk_headroom_bytes:
                            raise ValueError("input staging lacks disk space headroom")
                        input_root.validate()
                        input_stage, argv = self._stage_inputs(
                            remote_job_id, root, cwd, argv, envelope.input_artifacts,
                        )
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
            except ArtifactSpoolError as exc:
                raise InvalidInput("private compute input spool is unsafe") from exc
            except OSError as exc:
                raise InvalidInput("input staging budget is unavailable") from exc
        request = ProcessJobRequest(
            identity=JobIdentity(
                job_id=remote_job_id,
                kind=f"compute-{envelope.workload.value}",
                operation_id=envelope.controller_job_id,
                idempotency_key=envelope.idempotency_key,
            ),
            argv=argv,
            cwd=cwd,
            environment=environment,
            deadline_seconds=envelope.deadline_seconds,
            memory_limit_bytes=entry.memory_limit_bytes,
            require_job_scope=True,
            metadata=(
                ("compute_worker_id", self.worker_id),
                ("compute_controller_job_id", envelope.controller_job_id),
                ("compute_request_sha256", envelope.request_sha256),
                # Persist the *journal* request identity independently of the
                # envelope's canonical transport digest. A verifier must bind
                # the actual admitted intent to this durable process record.
                ("compute_effect_request_digest", _effect_request_digest(envelope)),
                ("compute_catalog_entry_id", envelope.catalog_entry_id),
                ("compute_workspace_mapping", envelope.workspace_mapping),
                ("compute_relative_cwd", envelope.relative_cwd),
                ("compute_input_stage", "" if input_stage is None else str(input_stage)),
            ),
        )
        with self._lock:
            prior = self._by_idempotency.get(envelope.idempotency_key)
            if prior is not None:
                if prior.request_sha256 != envelope.request_sha256:
                    if input_stage is not None:
                        self._remove_input_stage(input_stage)
                    raise Conflict("idempotency key is already bound to another request")
                if input_stage is not None:
                    self._remove_input_stage(input_stage)
                return prior
            # Keep reservation, process creation, and receipt publication in one
            # worker critical section. The provider durably reserves the stable
            # job identity before it creates the process, so concurrent callers
            # cannot execute the same idempotency key twice.
            if self._capacity is not None:
                try:
                    reservation = self._capacity.reserve_capacity(
                        self._budget() if callable(self._budget) else self._budget,
                        remote_job_id, envelope.request_sha256,
                        entry.memory_reservation_bytes,
                        lease_seconds=self._reservation_seconds,
                    )
                except Exception:
                    if input_stage is not None:
                        self._remove_input_stage(input_stage)
                    raise
                request = replace(request, capacity_token=reservation.token)
            try:
                started = self._provider.start(request)
            except Exception:
                logger.error(f"compute job start failed: remote_job_id={remote_job_id!r}, catalog_entry={envelope.catalog_entry_id!r}, workload={envelope.workload.value!r}", exc_info=True)
                logger.warning(f"compute job start failed: remote_job_id={remote_job_id!r}, catalog_entry={envelope.catalog_entry_id!r}", exc_info=True)
                if input_stage is not None:
                    self._remove_input_stage(input_stage)
                poll = getattr(self._provider, "poll", None)
                if callable(poll):
                    try:
                        failed_record = poll(remote_job_id)
                    except Exception:
                        failed_record = None
                    failed_status = getattr(failed_record, "status", None)
                    failed_state = getattr(failed_status, "value", None)
                    if failed_state in {
                        "failed", "cancellation_requested", "cancelled", "interrupted",
                    }:
                        failed = RemoteJobReceipt(
                            worker_id=self.worker_id,
                            remote_job_id=remote_job_id,
                            controller_job_id=envelope.controller_job_id,
                            idempotency_key=envelope.idempotency_key,
                            request_sha256=envelope.request_sha256,
                            state=failed_state,
                            process_id=None,
                        )
                        self._by_idempotency[envelope.idempotency_key] = failed
                        self._by_job[remote_job_id] = failed
                raise
            receipt = RemoteJobReceipt(
                worker_id=self.worker_id,
                remote_job_id=remote_job_id,
                controller_job_id=envelope.controller_job_id,
                idempotency_key=envelope.idempotency_key,
                request_sha256=envelope.request_sha256,
                state=started.record.status.value,
                process_id=started.process_id,
            )
            logger.info(f"compute job submitted: remote_job_id={remote_job_id!r}, catalog_entry={envelope.catalog_entry_id!r}, workload={envelope.workload.value!r}, state={receipt.state!r}")
            logger.debug(f"ComputeJobWorker.submit: job started, remote_job_id={remote_job_id!r}, state={receipt.state!r}, process_id={receipt.process_id}")
            self._by_idempotency[envelope.idempotency_key] = receipt
            self._by_job[remote_job_id] = receipt
            self._artifact_context[remote_job_id] = (
                root, cwd, entry.artifact_paths,
            )
            if input_stage is not None:
                self._input_stages[remote_job_id] = input_stage
        return receipt

    def _collect_artifacts(self, receipt: RemoteJobReceipt) -> RemoteJobReceipt:
        if receipt.artifacts or receipt.state not in {
            "succeeded", "failed", "cancelled", "interrupted",
        }:
            return receipt
        context = self._artifact_context.get(receipt.remote_job_id)
        if context is None:
            return receipt
        root, cwd, artifact_paths = context
        artifact_lock = self._artifact_lock_for(receipt.remote_job_id)
        with artifact_lock, locked_spool(self._artifact_root.path):
            used_bytes, jobs = self._artifact_spool_usage_locked(
                exclude_job=receipt.remote_job_id,
            )
            job_key = hashlib.new("sha256", receipt.remote_job_id.encode("utf-8")).hexdigest()
            if (not (self._artifact_root.path / job_key).exists()
                    and jobs >= self._max_artifact_spool_jobs):
                raise InvalidInput("compute artifact spool job limit exceeded")
            with self._artifact_stage(receipt) as stage:
                durable = self._load_artifact_manifest(stage, receipt)
                if durable is not None:
                    return self._with_artifacts(receipt, durable)
                artifacts: list[RemoteArtifactReceipt] = []
                created_snapshots: list[str] = []
                try:
                    for relative_path in artifact_paths:
                        candidate = (cwd / relative_path).resolve()
                        if not candidate.is_relative_to(root):
                            raise InvalidInput(
                                "catalog artifact would escape its configured workspace"
                            )
                        snapshot_name = self._artifact_snapshot_name(
                            receipt.request_sha256, relative_path,
                        )
                        if stage.exists(snapshot_name):
                            raise Conflict(
                                "compute artifact snapshot exists without a request-bound receipt"
                            )
                        try:
                            size_bytes, sha256 = self._snapshot_artifact(
                                stage, root, candidate, snapshot_name,
                                max_copy_bytes=self._max_artifact_spool_bytes - used_bytes,
                                min_free_bytes=self._min_disk_headroom_bytes,
                            )
                        except FileNotFoundError:
                            continue
                        except ArtifactSpoolConflict as exc:
                            raise Conflict(str(exc)) from exc
                        except (ArtifactSpoolError, OSError) as exc:
                            raise InvalidInput(
                                "catalog artifact could not be snapshotted"
                            ) from exc
                        created_snapshots.append(snapshot_name)
                        mime_type = (
                            mimetypes.guess_type(candidate.name)[0]
                            or "application/octet-stream"
                        )
                        artifacts.append(RemoteArtifactReceipt(
                            name=relative_path,
                            size_bytes=size_bytes,
                            mime_type=mime_type,
                            sha256=sha256,
                        ))
                        used_bytes += size_bytes
                    self._publish_artifact_manifest(stage, receipt, tuple(artifacts))
                except Exception:
                    for snapshot_name in created_snapshots:
                        stage.unlink(snapshot_name)
                    raise
                return self._with_artifacts(receipt, tuple(artifacts))

    @staticmethod
    def _with_artifacts(
        receipt: RemoteJobReceipt,
        artifacts: tuple[RemoteArtifactReceipt, ...],
    ) -> RemoteJobReceipt:
        return RemoteJobReceipt(
            worker_id=receipt.worker_id,
            remote_job_id=receipt.remote_job_id,
            controller_job_id=receipt.controller_job_id,
            idempotency_key=receipt.idempotency_key,
            request_sha256=receipt.request_sha256,
            state=receipt.state,
            process_id=receipt.process_id,
            artifacts=artifacts,
            output_preview=receipt.output_preview,
            output_watermark=receipt.output_watermark,
            output_truncated=receipt.output_truncated,
        )

    def close(self) -> None:
        """Release anchored spool directory handles owned by this worker."""
        self._artifact_root.close()

    @staticmethod
    def _artifact_stage_base() -> Path:
        return Path(tempfile.gettempdir()) / "sonder-compute-artifacts"

    @staticmethod
    def _spool_unlink_rank(name: str) -> tuple[int, str]:
        order = {"binding.json": 1, "receipt.json": 2, "tombstone.json": 3}
        return (order.get(name, 0), name)

    @staticmethod
    def _snapshot_revision(items: tuple[Any, ...]) -> int:
        digest = hashlib.new("sha256", repr(items).encode("utf-8")).digest()
        return max(1, int.from_bytes(digest[:7], "big"))

    @staticmethod
    def _serialize_tombstone(marker: ArtifactTombstone) -> dict[str, Any]:
        return {
            "artifact_id": marker.artifact_id,
            "digest": marker.digest,
            "version": marker.version,
            "kind": marker.kind.value,
            "revision": marker.revision,
            "created_at": marker.created_at.isoformat(),
            "reason": marker.reason,
        }

    @staticmethod
    def _read_stage_tombstone(
        stage: PrivateDirectoryAnchor,
        *,
        expected_artifact_id: str,
    ) -> ArtifactTombstone:
        try:
            raw = stage.read_bytes("tombstone.json", max_bytes=16 * 1024)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise TypeError("tombstone payload must be an object")
            marker = ArtifactTombstone(
                artifact_id=payload["artifact_id"],
                digest=payload["digest"],
                version=payload["version"],
                kind=ArtifactTombstoneKind(payload["kind"]),
                revision=payload["revision"],
                created_at=datetime.fromisoformat(payload["created_at"]),
                reason=payload["reason"],
            )
        except (ArtifactSpoolError, KeyError, OSError, TypeError, UnicodeError, ValueError) as exc:
            raise _SpoolTombstoneInvalid("compute artifact spool tombstone is invalid") from exc
        if marker.artifact_id != expected_artifact_id:
            raise _SpoolTombstoneInvalid(
                "compute artifact spool tombstone belongs to another job"
            )
        return marker

    @staticmethod
    def _stage_fingerprint(directory: Path) -> tuple[str | None, int, int] | None:
        try:
            stage_bytes = 0
            with os.scandir(directory) as entries:
                for item in entries:
                    if not item.is_file(follow_symlinks=False):
                        return None
                    if _SPOOL_SNAPSHOT_FILE.fullmatch(item.name):
                        stage_bytes += item.stat(follow_symlinks=False).st_size
            marker = directory / "receipt.json"
            if not marker.exists():
                marker = directory / "binding.json"
            if marker.is_symlink():
                return None
            if marker.exists():
                if not marker.is_file():
                    return None
                return (marker.name, marker.stat().st_mtime_ns, stage_bytes)
            return (None, directory.lstat().st_mtime_ns, stage_bytes)
        except OSError:
            return None

    def _inspect_spool_directory_locked(
        self,
        directory: Path,
        *,
        now: datetime,
    ) -> tuple[
        ArtifactCacheEntry,
        int,
        str | None,
        ArtifactTombstone | None,
        tuple[str | None, int, int],
    ]:
        if not re.fullmatch(r"[0-9a-f]{64}", directory.name):
            raise InvalidInput("compute artifact spool contains an invalid job")
        stage_bytes = 0
        has_tombstone = False
        with os.scandir(directory) as entries:
            for item in entries:
                if not item.is_file(follow_symlinks=False):
                    raise InvalidInput("compute artifact spool contains an unsafe file")
                if _SPOOL_SNAPSHOT_FILE.fullmatch(item.name):
                    stage_bytes += item.stat(follow_symlinks=False).st_size
                elif item.name == "tombstone.json":
                    has_tombstone = True
                elif item.name not in {"binding.json", "receipt.json"}:
                    raise InvalidInput("compute artifact spool contains an unexpected file")
        marker = directory / "receipt.json"
        if not marker.exists():
            marker = directory / "binding.json"
        if marker.is_symlink():
            raise InvalidInput("compute artifact spool binding is unavailable")
        marker_exists = marker.exists()
        if marker_exists and not marker.is_file():
            raise InvalidInput("compute artifact spool binding is unavailable")

        stage_tombstone: ArtifactTombstone | None = None
        remote_job_id: str | None = None
        marker_stat = marker.stat() if marker_exists else None
        # Only a stage past its idle window, or one already carrying a
        # tombstone, can be a deletion candidate: only those pay for reading
        # and hashing the marker.  Every other stage is a stat-only entry that
        # plan_artifact_gc retains for its retention window regardless.
        needs_identity = has_tombstone or (
            marker_stat is not None
            and now - (_SPOOL_EPOCH + timedelta(seconds=marker_stat.st_mtime))
            >= timedelta(seconds=self._artifact_retention_seconds)
        )
        raw_marker = b""
        if has_tombstone or (marker_exists and needs_identity):
            stage, _ = self._artifact_root.child(directory.name)
            with stage:
                if has_tombstone:
                    stage_tombstone = self._read_stage_tombstone(
                        stage, expected_artifact_id=directory.name,
                    )
                if marker_exists and needs_identity:
                    try:
                        raw_marker = stage.read_bytes(marker.name, max_bytes=256 * 1024)
                    except (ArtifactSpoolError, OSError) as exc:
                        raise InvalidInput(
                            "compute artifact spool binding is unavailable"
                        ) from exc
        if marker_stat is not None:
            stamp = marker_stat.st_mtime
            prefix = "receipt" if marker.name == "receipt.json" else "binding"
            version = f"{prefix}-v1"
            if needs_identity:
                digest = hashlib.new("sha256", raw_marker).hexdigest()
                try:
                    parsed = json.loads(raw_marker.decode("utf-8"))
                except (UnicodeError, ValueError):
                    parsed = None
            else:
                digest = hashlib.new(
                    "sha256",
                    f"{marker.name}:{marker_stat.st_size}:{marker_stat.st_mtime_ns}".encode(),
                ).hexdigest()
                parsed = None
            if isinstance(parsed, dict):
                req_sha = parsed.get("request_sha256")
                if isinstance(req_sha, str) and _SHA256.fullmatch(req_sha):
                    version = f"{prefix}-{req_sha[:48]}"
                raw_job_id = parsed.get("remote_job_id")
                if isinstance(raw_job_id, str) and _IDENTITY.fullmatch(raw_job_id):
                    remote_job_id = raw_job_id
            entry_revision = max(
                1, (marker_stat.st_mtime_ns ^ stage_bytes) & ((1 << 62) - 1),
            )
            fingerprint: tuple[str | None, int, int] = (
                marker.name, marker_stat.st_mtime_ns, stage_bytes,
            )
        else:
            # An interrupted stage (crash or I/O failure between creating the
            # directory and writing binding.json), or a stage with a persisted
            # tombstone: age it by the directory itself so it is planned cleanly.
            dir_stat = directory.lstat()
            stamp = dir_stat.st_mtime
            if stage_tombstone is not None:
                digest = stage_tombstone.digest
                version = stage_tombstone.version
                entry_revision = stage_tombstone.revision
            else:
                digest = directory.name
                version = "interrupted-v1"
                entry_revision = max(1, dir_stat.st_mtime_ns & ((1 << 62) - 1))
            fingerprint = (None, dir_stat.st_mtime_ns, stage_bytes)

        entry = ArtifactCacheEntry(
            artifact_id=directory.name,
            digest=digest,
            version=version,
            size_bytes=stage_bytes,
            last_accessed_at=_SPOOL_EPOCH + timedelta(seconds=stamp),
            revision=entry_revision,
        )
        return entry, stage_bytes, remote_job_id, stage_tombstone, fingerprint

    def _discover_spool_references(
        self,
        candidates: tuple[ArtifactCacheEntry, ...],
        stage_meta: Mapping[str, tuple[Path, int, str | None, tuple[str | None, int, int]]],
        *,
        excluded_artifact_id: str,
        exclude_job: str,
        reference_needed: frozenset[str],
    ) -> ArtifactReferencePage:
        with self._lock:
            by_job = dict(self._by_job)
        by_key = {
            hashlib.new("sha256", job_id.encode("utf-8")).hexdigest(): receipt
            for job_id, receipt in by_job.items()
        }
        poll = getattr(self._provider, "poll", None)
        discovered: list[ArtifactReference] = []
        for entry in candidates:
            if excluded_artifact_id and entry.artifact_id == excluded_artifact_id:
                owner_id = (
                    exclude_job
                    if _IDENTITY.fullmatch(exclude_job)
                    else f"exclude-{excluded_artifact_id[:32]}"
                )
                discovered.append(
                    ArtifactReference(
                        owner_id=owner_id,
                        owner_kind=ArtifactReferenceKind.JOB,
                        state=ArtifactReferenceState.LIVE,
                        artifact_id=entry.artifact_id,
                        digest=entry.digest,
                        version=entry.version,
                        revision=1,
                    )
                )
                continue
            if entry.artifact_id not in reference_needed:
                # Inside its retention window and without a tombstone the stage
                # is retained whatever its owner says; skip receipt lookups and
                # provider polls for it.
                continue
            _dir, _bytes, marker_job_id, _fp = stage_meta[entry.artifact_id]
            receipt = by_key.get(entry.artifact_id)
            if receipt is None and marker_job_id is not None:
                receipt = by_job.get(marker_job_id)
            if receipt is not None:
                if receipt.state in _TERMINAL_RECEIPT_STATES:
                    state = ArtifactReferenceState.RELEASED
                elif receipt.state in _REMOTE_JOB_STATES:
                    state = ArtifactReferenceState.LIVE
                else:
                    state = ArtifactReferenceState.UNKNOWN
                discovered.append(
                    ArtifactReference(
                        owner_id=receipt.remote_job_id,
                        owner_kind=ArtifactReferenceKind.JOB,
                        state=state,
                        artifact_id=entry.artifact_id,
                        digest=entry.digest,
                        version=entry.version,
                        revision=1,
                    )
                )
                continue
            if marker_job_id is not None and callable(poll):
                try:
                    polled = poll(marker_job_id)
                except (KeyError, NotFound):
                    polled = None
                except Exception:  # noqa: BLE001 - unprovable poll state must fail closed
                    logger.warning(
                        "compute stage poll failed for %s", marker_job_id, exc_info=True
                    )
                    discovered.append(
                        ArtifactReference(
                            owner_id=marker_job_id,
                            owner_kind=ArtifactReferenceKind.JOB,
                            state=ArtifactReferenceState.UNKNOWN,
                            artifact_id=entry.artifact_id,
                            digest=entry.digest,
                            version=entry.version,
                            revision=1,
                        )
                    )
                    continue
                if polled is not None:
                    polled_state = getattr(getattr(polled, "status", None), "value", None)
                    if polled_state in _TERMINAL_RECEIPT_STATES:
                        state = ArtifactReferenceState.RELEASED
                    elif polled_state in _REMOTE_JOB_STATES:
                        state = ArtifactReferenceState.LIVE
                    else:
                        state = ArtifactReferenceState.UNKNOWN
                    discovered.append(
                        ArtifactReference(
                            owner_id=marker_job_id,
                            owner_kind=ArtifactReferenceKind.JOB,
                            state=state,
                            artifact_id=entry.artifact_id,
                            digest=entry.digest,
                            version=entry.version,
                            revision=1,
                        )
                    )
        items = tuple(discovered)
        return ArtifactReferencePage(
            items,
            complete=len(items) <= 4096,
            revision=self._snapshot_revision(items),
        )

    def _evict_and_measure_spool_locked(
        self,
        *,
        exclude_job: str,
        now: datetime | None = None,
        references: ArtifactReferencePage | None = None,
        tombstones: ArtifactTombstonePage | None = None,
        enforce_budget: bool,
    ) -> tuple[int, int, ArtifactGcPlan]:
        root = self._artifact_root.path
        reap_stray_spool_files(root)
        current = datetime.now(timezone.utc) if now is None else now
        excluded = (
            hashlib.new("sha256", exclude_job.encode("utf-8")).hexdigest()
            if exclude_job
            else ""
        )

        raw_candidates: list[ArtifactCacheEntry] = []
        discovered_tombstones: list[ArtifactTombstone] = []
        stage_meta: dict[str, tuple[Path, int, str | None, tuple[str | None, int, int]]] = {}
        quarantined_bytes = 0
        quarantined_jobs = 0
        for directory in counted_directories(root, max_directories=4096):
            try:
                entry, stage_bytes, remote_job_id, stage_tombstone, fingerprint = (
                    self._inspect_spool_directory_locked(directory, now=current)
                )
            except _SpoolTombstoneInvalid:
                # A corrupt tombstone may be a retention hold, so the stage is
                # never planned for deletion; it still counts toward admission
                # and must not block reclamation of the other stages.
                logger.warning(
                    "compute artifact spool stage %s has an invalid tombstone; "
                    "skipping it for this GC pass",
                    directory.name,
                    exc_info=True,
                )
                fp = self._stage_fingerprint(directory)
                quarantined_bytes += fp[2] if fp is not None else 0
                quarantined_jobs += 1
                continue
            raw_candidates.append(entry)
            stage_meta[entry.artifact_id] = (
                directory, stage_bytes, remote_job_id, fingerprint,
            )
            if stage_tombstone is not None:
                discovered_tombstones.append(stage_tombstone)

        candidates = tuple(sorted(raw_candidates, key=lambda item: item.key))
        candidate_revision = self._snapshot_revision(candidates)
        if references is None:
            idle_after = timedelta(seconds=self._artifact_retention_seconds)
            tombstoned_ids = {item.artifact_id for item in discovered_tombstones}
            reference_page = self._discover_spool_references(
                candidates,
                stage_meta,
                excluded_artifact_id=excluded,
                exclude_job=exclude_job,
                reference_needed=frozenset(
                    entry.artifact_id
                    for entry in candidates
                    if entry.artifact_id in tombstoned_ids
                    or current - entry.last_accessed_at >= idle_after
                ),
            )
        else:
            extra_refs = list(references.items)
            if excluded:
                for entry in candidates:
                    if entry.artifact_id == excluded:
                        owner_id = (
                            exclude_job
                            if _IDENTITY.fullmatch(exclude_job)
                            else f"exclude-{excluded[:32]}"
                        )
                        extra_refs.append(
                            ArtifactReference(
                                owner_id=owner_id,
                                owner_kind=ArtifactReferenceKind.JOB,
                                state=ArtifactReferenceState.LIVE,
                                artifact_id=entry.artifact_id,
                                digest=entry.digest,
                                version=entry.version,
                                revision=1,
                            )
                        )
            reference_page = ArtifactReferencePage(
                tuple(extra_refs),
                complete=references.complete,
                next_cursor=references.next_cursor,
                revision=references.revision,
            )

        if tombstones is None:
            tombstone_items = tuple(discovered_tombstones)
            tombstone_page = ArtifactTombstonePage(
                tombstone_items,
                complete=len(tombstone_items) <= 4096,
                revision=self._snapshot_revision(tombstone_items),
            )
        else:
            tombstone_page = tombstones

        policy = ArtifactGcPolicy(
            max_candidates=256,
            max_references=4096,
            max_tombstones=4096,
            minimum_idle_seconds=self._artifact_retention_seconds,
        )
        if not candidates:
            plan = plan_artifact_gc(
                ArtifactCachePage((), complete=True, revision=candidate_revision),
                reference_page,
                tombstone_page,
                now=current,
                policy=policy,
            )
        else:
            all_decisions = []
            scanned_candidates = 0
            last_plan: ArtifactGcPlan | None = None
            for offset in range(0, len(candidates), policy.max_candidates):
                chunk = candidates[offset : offset + policy.max_candidates]
                has_more = offset + policy.max_candidates < len(candidates)
                next_cursor = (
                    candidates[offset + policy.max_candidates].artifact_id
                    if has_more
                    else None
                )
                page = ArtifactCachePage(
                    chunk,
                    complete=not has_more,
                    next_cursor=next_cursor,
                    revision=candidate_revision,
                )
                last_plan = plan_artifact_gc(
                    page,
                    reference_page,
                    tombstone_page,
                    now=current,
                    policy=policy,
                )
                all_decisions.extend(last_plan.decisions)
                scanned_candidates += last_plan.scanned_candidates
            assert last_plan is not None
            plan = (
                last_plan
                if len(candidates) <= policy.max_candidates
                else ArtifactGcPlan(
                    decisions=tuple(all_decisions),
                    candidate_revision=last_plan.candidate_revision,
                    reference_revision=last_plan.reference_revision,
                    tombstone_revision=last_plan.tombstone_revision,
                    complete=last_plan.complete,
                    next_cursor=last_plan.next_cursor,
                    scanned_candidates=scanned_candidates,
                    scanned_references=last_plan.scanned_references,
                    scanned_tombstones=last_plan.scanned_tombstones,
                )
            )

        decisions_by_id = {item.artifact_id: item for item in plan.decisions}
        total = quarantined_bytes
        jobs = quarantined_jobs
        for entry in candidates:
            directory, stage_bytes, _job_id, expected_fp = stage_meta[entry.artifact_id]
            decision = decisions_by_id.get(entry.artifact_id)
            if (
                decision is not None
                and decision.action is ArtifactGcAction.DELETE
                and decision.key == entry.key
                and self._stage_fingerprint(directory) == expected_fp
            ):
                stage, _ = self._artifact_root.child(directory.name)
                with stage:
                    stage_files: list[str] = []
                    for item in os.scandir(stage.path):
                        if (
                            not item.is_file(follow_symlinks=False)
                            or not _SPOOL_ALLOWED_FILE.fullmatch(item.name)
                        ):
                            raise InvalidInput(
                                "compute artifact spool contains an unsafe file"
                            )
                        stage_files.append(item.name)
                    if decision.tombstone is not None and "tombstone.json" not in stage_files:
                        stage.write_json_once(
                            "tombstone.json",
                            self._serialize_tombstone(decision.tombstone),
                        )
                        stage_files.append("tombstone.json")
                    # Snapshots first, then the identity markers in a fixed
                    # order with the tombstone last, so a crash part-way leaves
                    # a stage whose identity is still derivable (from the
                    # remaining marker, or from the tombstone alone).
                    for filename in sorted(
                        stage_files, key=self._spool_unlink_rank
                    ):
                        stage.unlink(filename)
                os.rmdir(directory)
                continue
            jobs += 1
            total += stage_bytes
            if enforce_budget and total > self._max_artifact_spool_bytes:
                raise InvalidInput("compute artifact spool exceeds its aggregate limit")
        return total, jobs, plan

    def run_artifact_gc(
        self,
        *,
        now: datetime | None = None,
        references: ArtifactReferencePage | None = None,
        tombstones: ArtifactTombstonePage | None = None,
    ) -> ArtifactGcPlan:
        """Plan and apply reference-aware artifact retention GC on the spool."""
        with locked_spool(self._artifact_root.path):
            _total, _jobs, plan = self._evict_and_measure_spool_locked(
                exclude_job="",
                now=now,
                references=references,
                tombstones=tombstones,
                enforce_budget=False,
            )
            return plan

    def _artifact_spool_usage_locked(self, *, exclude_job: str) -> tuple[int, int]:
        """Count published and interrupted bytes; expire receipts via plan_artifact_gc.

        Retention is fourteen days by default. Once expired and unreferenced,
        both the receipt and snapshot are removed; callers must treat the old
        artifact as unavailable.
        """
        total, jobs, _plan = self._evict_and_measure_spool_locked(
            exclude_job=exclude_job,
            enforce_budget=True,
        )
        return total, jobs

    @staticmethod
    def _artifact_snapshot_name(request_sha256: str, name: str) -> str:
        return hashlib.new(
            "sha256", f"{request_sha256}\x00{name}".encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _artifact_binding(receipt: RemoteJobReceipt) -> dict[str, str]:
        return {
            "worker_id": receipt.worker_id,
            "remote_job_id": receipt.remote_job_id,
            "controller_job_id": receipt.controller_job_id,
            "idempotency_key": receipt.idempotency_key,
            "request_sha256": receipt.request_sha256,
        }

    def _artifact_lock_for(self, remote_job_id: str) -> RLock:
        stripe = int.from_bytes(
            hashlib.new("sha256", remote_job_id.encode("utf-8")).digest()[:8], "big"
        ) % len(self._artifact_locks)
        return self._artifact_locks[stripe]

    def _artifact_stage(self, receipt: RemoteJobReceipt, *, create: bool = True) -> PrivateDirectoryAnchor:
        binding = self._artifact_binding(receipt)
        job_key = hashlib.new(
            "sha256", receipt.remote_job_id.encode("utf-8")
        ).hexdigest()
        if not create and not (self._artifact_root.path / job_key).is_dir():
            raise FileNotFoundError("compute artifact snapshot has expired")
        try:
            stage, created = self._artifact_root.child(job_key)
        except (ArtifactSpoolError, OSError) as exc:
            raise InvalidInput("private compute artifact job spool is unsafe") from exc
        if created:
            try:
                stage.write_json_once("binding.json", binding)
            except FileExistsError:
                pass
        try:
            raw = stage.read_bytes("binding.json", max_bytes=16 * 1024)
            observed = json.loads(raw.decode("utf-8"))
        except FileNotFoundError as exc:
            stage.close()
            raise Conflict("compute artifact spool is not request-bound") from exc
        except (ArtifactSpoolError, OSError, UnicodeError, ValueError) as exc:
            stage.close()
            raise InvalidInput("compute artifact spool binding is invalid") from exc
        if observed != binding:
            stage.close()
            logger.critical(f"compute artifact spool binding mismatch: remote_job_id={receipt.remote_job_id!r}, worker_id={receipt.worker_id!r} — private spool integrity violated")
            raise Conflict("compute artifact spool belongs to a different request")
        return stage

    def _load_artifact_manifest(
        self,
        stage: PrivateDirectoryAnchor,
        receipt: RemoteJobReceipt,
    ) -> tuple[RemoteArtifactReceipt, ...] | None:
        if not stage.exists("receipt.json"):
            return None
        try:
            raw = stage.read_bytes("receipt.json", max_bytes=256 * 1024)
            value = json.loads(raw.decode("utf-8"))
        except (ArtifactSpoolError, OSError, UnicodeError, ValueError) as exc:
            raise InvalidInput("compute artifact snapshot receipt is invalid") from exc
        expected = self._artifact_binding(receipt)
        if not isinstance(value, dict) or any(
            value.get(key) != wanted for key, wanted in expected.items()
        ):
            raise Conflict("compute artifact snapshot receipt belongs to a different request")
        rows = value.get("artifacts")
        if not isinstance(rows, list) or len(rows) > MAX_COMPUTE_ARTIFACTS:
            raise InvalidInput("compute artifact snapshot receipt is invalid")
        artifacts: list[RemoteArtifactReceipt] = []
        for row in rows:
            if not isinstance(row, dict):
                raise InvalidInput("compute artifact snapshot receipt is invalid")
            try:
                artifact = RemoteArtifactReceipt(
                    name=row["name"],
                    size_bytes=row["size_bytes"],
                    mime_type=row["mime_type"],
                    sha256=row["sha256"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise InvalidInput("compute artifact snapshot receipt is invalid") from exc
            snapshot_name = self._artifact_snapshot_name(
                receipt.request_sha256, artifact.name,
            )
            try:
                with stage.open_read(snapshot_name) as stream:
                    size_bytes, digest = self._copy_stable_stream(
                        stream, root=stage.path,
                    )
            except (ArtifactSpoolError, OSError) as exc:
                raise InvalidInput("compute artifact snapshot is unavailable") from exc
            if size_bytes != artifact.size_bytes or digest != artifact.sha256:
                raise InvalidInput("compute artifact snapshot does not match its receipt")
            artifacts.append(artifact)
        return tuple(artifacts)

    def _publish_artifact_manifest(
        self,
        stage: PrivateDirectoryAnchor,
        receipt: RemoteJobReceipt,
        artifacts: tuple[RemoteArtifactReceipt, ...],
    ) -> None:
        value: dict[str, Any] = self._artifact_binding(receipt)
        value["artifacts"] = [
            {
                "name": artifact.name,
                "size_bytes": artifact.size_bytes,
                "mime_type": artifact.mime_type,
                "sha256": artifact.sha256,
            }
            for artifact in artifacts
        ]
        try:
            stage.write_json_once("receipt.json", value)
        except FileExistsError:
            durable = self._load_artifact_manifest(stage, receipt)
            if durable != artifacts:
                raise Conflict("compute artifact snapshot receipt publication raced")

    @staticmethod
    def _opened_file_path(stream) -> Path:
        """Return the kernel-resolved path for an already-open file handle."""
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            import msvcrt

            handle = msvcrt.get_osfhandle(stream.fileno())
            get_final_path = ctypes.WinDLL(
                "kernel32", use_last_error=True,
            ).GetFinalPathNameByHandleW
            get_final_path.argtypes = (
                wintypes.HANDLE,
                wintypes.LPWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
            )
            get_final_path.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32_768)
            length = get_final_path(handle, buffer, len(buffer), 0)
            if length == 0 or length >= len(buffer):
                raise OSError(ctypes.get_last_error(), "open file path is unavailable")
            value = buffer.value
            if value.startswith("\\\\?\\UNC\\"):
                value = "\\\\" + value[8:]
            elif value.startswith("\\\\?\\"):
                value = value[4:]
            return Path(value)
        proc_path = Path(f"/proc/self/fd/{stream.fileno()}")
        if proc_path.exists():
            value = os.readlink(proc_path)
            if value.endswith(" (deleted)"):
                raise OSError("open file was unlinked during snapshot")
            return Path(value)
        if hasattr(os, "uname") and os.uname().sysname == "Darwin":
            import fcntl

            value = fcntl.fcntl(stream.fileno(), 50, b"\0" * 4096)
            return Path(value.split(b"\0", 1)[0].decode("utf-8"))
        raise OSError("kernel-resolved open file paths are unsupported")

    @classmethod
    def _copy_stable_stream(cls, stream, *, root: Path, target=None,
                            max_copy_bytes: int = MAX_COMPUTE_ARTIFACT_BYTES) -> tuple[int, str]:
        opened_path = cls._opened_file_path(stream)
        if not opened_path.is_relative_to(root):
            raise InvalidInput("catalog artifact opened outside its configured workspace")
        digest = hashlib.sha256()
        total = 0
        before = os.fstat(stream.fileno())
        if not stat_module.S_ISREG(before.st_mode):
            raise InvalidInput("catalog artifact is not a regular file")
        if before.st_size > MAX_COMPUTE_ARTIFACT_BYTES:
            raise InvalidInput("catalog artifact exceeds the transport limit")
        if target is not None and before.st_size > max_copy_bytes:
            raise InvalidInput("compute artifact spool aggregate limit exceeded")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            total += len(block)
            if total > MAX_COMPUTE_ARTIFACT_BYTES:
                raise InvalidInput("catalog artifact exceeds the transport limit")
            if target is not None and total > max_copy_bytes:
                raise InvalidInput("compute artifact spool aggregate limit exceeded")
            digest.update(block)
            if target is not None:
                target.write(block)
        after = os.fstat(stream.fileno())
        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        )
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        )
        if total != before.st_size or before_identity != after_identity:
            raise InvalidInput("catalog artifact changed while hashing")
        return total, digest.hexdigest()

    @classmethod
    def _snapshot_artifact(
        cls,
        stage: PrivateDirectoryAnchor,
        root: Path,
        candidate: Path,
        snapshot_name: str,
        *,
        max_copy_bytes: int = MAX_COMPUTE_ARTIFACT_BYTES,
        min_free_bytes: int = MIN_COMPUTE_DISK_HEADROOM_BYTES,
    ) -> tuple[int, str]:
        """Copy one contained stable handle into a private immutable snapshot."""
        descriptor, temporary_name = stage.create_temporary()
        try:
            with os.fdopen(descriptor, "wb") as target:
                target_path = cls._opened_file_path(target)
                if not target_path.is_relative_to(stage.path):
                    raise InvalidInput("compute artifact snapshot escaped its private root")
                with _open_regular_file(candidate, lambda: InvalidInput(
                    "catalog artifact is not a regular file"
                )) as source:
                    size = os.fstat(source.fileno()).st_size
                    if shutil.disk_usage(stage.path).free < size + min_free_bytes:
                        raise InvalidInput("compute artifact spool lacks disk space headroom")
                    result = cls._copy_stable_stream(
                        source, root=root, target=target,
                        max_copy_bytes=max_copy_bytes,
                    )
                target.flush()
                os.fsync(target.fileno())
            try:
                stage.publish(temporary_name, snapshot_name)
            except FileExistsError as exc:
                raise ArtifactSpoolConflict(
                    "compute artifact snapshot publication raced"
                ) from exc
            return result
        except Exception:
            try:
                if stage.exists(temporary_name):
                    stage.unlink(temporary_name)
            except OSError:
                pass
            raise

    def _project_output(self, receipt: RemoteJobReceipt) -> RemoteJobReceipt:
        stream = getattr(self._provider, "stream", None)
        if not callable(stream):
            return receipt
        try:
            page = stream(
                receipt.remote_job_id,
                max_events=32,
                max_bytes=16 * 1024,
            )
            preview = "".join(event.data for event in page.events)
            encoded = preview.encode("utf-8")
            if len(encoded) > 16 * 1024:
                preview = encoded[: 16 * 1024].decode("utf-8", errors="ignore")
            watermark = page.next_watermark.sequence
            truncated = bool(page.truncated or page.has_more)
        except Exception:
            return receipt
        return RemoteJobReceipt(
            worker_id=receipt.worker_id,
            remote_job_id=receipt.remote_job_id,
            controller_job_id=receipt.controller_job_id,
            idempotency_key=receipt.idempotency_key,
            request_sha256=receipt.request_sha256,
            state=receipt.state,
            process_id=receipt.process_id,
            artifacts=receipt.artifacts,
            output_preview=preview,
            output_watermark=watermark,
            output_truncated=truncated,
        )

    @staticmethod
    def _input_stage_base() -> Path:
        return Path(tempfile.gettempdir()) / "sonder-compute-inputs"

    @classmethod
    def _stage_inputs(
        cls,
        remote_job_id: str,
        root: Path,
        cwd: Path,
        argv: tuple[str, ...],
        inputs: tuple[DigestBoundInput, ...],
    ) -> tuple[Path, tuple[str, ...]]:
        """Copy verified bytes to a private snapshot and bind argv to it."""
        stage = Path(tempfile.mkdtemp(
            prefix=f"{remote_job_id}-",
            dir=cls._input_stage_base(),
        )).resolve()
        replacements: dict[str, str] = {}
        try:
            for index, expected in enumerate(inputs):
                candidate = (cwd / expected.name).resolve()
                if not candidate.is_relative_to(root):
                    raise ValueError("input artifact would escape its configured workspace")
                destination = stage / f"{index:02d}-{Path(expected.name).name}"
                digest = hashlib.sha256()
                size = 0
                try:
                    with _open_regular_file(candidate, lambda: ValueError(
                        "input artifact is not a regular file"
                    )) as source, destination.open("xb") as target:
                        opened_path = cls._opened_file_path(source)
                        if not opened_path.is_relative_to(root):
                            raise ValueError(
                                "input artifact opened outside its configured workspace"
                            )
                        before = os.fstat(source.fileno())
                        if not stat_module.S_ISREG(before.st_mode):
                            raise ValueError("input artifact is not a regular file")
                        if before.st_size != expected.size_bytes:
                            raise ValueError(
                                "input artifact size does not match its digest contract"
                            )
                        for block in iter(lambda: source.read(1024 * 1024), b""):
                            size += len(block)
                            if size > expected.size_bytes:
                                raise ValueError(
                                    "input artifact size does not match its digest contract"
                                )
                            digest.update(block)
                            target.write(block)
                        after = os.fstat(source.fileno())
                        before_identity = (
                            before.st_dev,
                            before.st_ino,
                            before.st_size,
                            before.st_mtime_ns,
                        )
                        after_identity = (
                            after.st_dev,
                            after.st_ino,
                            after.st_size,
                            after.st_mtime_ns,
                        )
                        if size != before.st_size or before_identity != after_identity:
                            raise ValueError("input artifact changed while staging")
                except ValueError:
                    raise
                except OSError as exc:
                    raise ValueError("input artifact could not be staged") from exc
                if size != expected.size_bytes:
                    raise ValueError("input artifact size does not match its digest contract")
                if digest.hexdigest() != expected.sha256:
                    raise ValueError("input artifact digest does not match its contract")
                try:
                    destination.chmod(0o400)
                except OSError as exc:
                    raise ValueError("staged input could not be made read-only") from exc
                replacements[expected.name.replace("\\", "/")] = str(destination)
            rewritten: list[str] = []
            consumed: set[str] = set()
            for item in argv:
                normalized = item.replace("\\", "/")
                replacement = replacements.get(normalized)
                if replacement is None:
                    rewritten.append(item)
                else:
                    rewritten.append(replacement)
                    consumed.add(normalized)
            if consumed != set(replacements):
                raise ValueError(
                    "every digest-bound input must be an explicit catalog argument"
                )
            return stage, tuple(rewritten)
        except Exception:
            cls._remove_input_stage(stage)
            raise

    @staticmethod
    def _remove_input_stage(stage: Path) -> None:
        def make_writable_and_retry(function, path, _error) -> None:
            os.chmod(path, 0o700)
            function(path)

        try:
            with PrivateDirectoryAnchor.open_base(ComputeJobWorker._input_stage_base()) as root:
                resolved = stage.resolve()
                if resolved.parent != root.path or not resolved.is_dir():
                    return
                root.validate()
                shutil.rmtree(resolved, onerror=make_writable_and_retry)
        except (ArtifactSpoolError, OSError):
            # Cleanup failure cannot rewrite execution truth. Leave the stage
            # untouched for later maintenance.
            return

    def _cleanup_input_stage(self, remote_job_id: str) -> None:
        stage = self._input_stages.pop(remote_job_id, None)
        if stage is not None:
            self._remove_input_stage(stage)

    def status(self, remote_job_id: str) -> RemoteJobReceipt:
        logger.debug(f"ComputeJobWorker.status: remote_job_id={remote_job_id!r}")
        _identity(remote_job_id, "remote_job_id")
        with self._lock:
            receipt = self._by_job.get(remote_job_id)
        if receipt is None:
            raise NotFound("compute job was not found")
        wait = getattr(self._provider, "wait", None)
        if callable(wait) and receipt.state in {
            "pending",
            "running",
            "cancelling",
            "cancellation_requested",
        }:
            try:
                outcome = wait(remote_job_id, timeout=0)
                record = outcome.record
            except KeyError:
                poll = getattr(self._provider, "poll", None)
                if not callable(poll):
                    raise
                record = poll(remote_job_id)
            refreshed = RemoteJobReceipt(
                worker_id=receipt.worker_id,
                remote_job_id=receipt.remote_job_id,
                controller_job_id=receipt.controller_job_id,
                idempotency_key=receipt.idempotency_key,
                request_sha256=receipt.request_sha256,
                state=record.status.value,
                process_id=receipt.process_id,
                artifacts=receipt.artifacts,
                output_preview=receipt.output_preview,
                output_watermark=receipt.output_watermark,
                output_truncated=receipt.output_truncated,
            )
            with self._lock:
                self._by_job[remote_job_id] = refreshed
                self._by_idempotency[receipt.idempotency_key] = refreshed
            receipt = refreshed
        terminal = receipt.state in _TERMINAL_RECEIPT_STATES
        try:
            receipt = self._project_output(receipt)
            try:
                receipt = self._collect_artifacts(receipt)
                if receipt.artifact_error:
                    receipt = replace(receipt, artifact_error="")
            except (InvalidInput, ArtifactSpoolError, OSError) as exc:
                if not terminal:
                    raise
                logger.error(
                    f"compute job artifact collection failed: remote_job_id={remote_job_id!r}, error={exc}"
                )
                receipt = replace(
                    receipt, artifact_error=str(exc)[:512] or type(exc).__name__
                )
        finally:
            if terminal:
                self._cleanup_input_stage(remote_job_id)
        if terminal:
            if receipt.state in {"failed", "interrupted"}:
                logger.error(f"compute job reached terminal failure state: remote_job_id={remote_job_id!r}, state={receipt.state!r}")
                logger.warning(f"compute job reached terminal failure state: remote_job_id={remote_job_id!r}, state={receipt.state!r}")
            if receipt.output_truncated:
                logger.warning(f"compute job output was truncated: remote_job_id={remote_job_id!r}")
            logger.info(f"compute job terminal: remote_job_id={remote_job_id!r}, state={receipt.state!r}, artifacts={len(receipt.artifacts)}")
        with self._lock:
            self._by_job[remote_job_id] = receipt
            self._by_idempotency[receipt.idempotency_key] = receipt
        return receipt

    def by_idempotency(self, idempotency_key: str) -> RemoteJobReceipt | None:
        _identity(idempotency_key, "idempotency_key")
        with self._lock:
            return self._by_idempotency.get(idempotency_key)

    def read_artifact(
        self,
        remote_job_id: str,
        name: str,
        *,
        max_bytes: int = MAX_COMPUTE_ARTIFACT_BYTES,
    ) -> RemoteArtifactPayload:
        logger.debug(f"ComputeJobWorker.read_artifact: remote_job_id={remote_job_id!r}, name={name!r}, max_bytes={max_bytes}")
        if (
            isinstance(max_bytes, bool)
            or not 1 <= max_bytes <= MAX_COMPUTE_ARTIFACT_BYTES
        ):
            raise InvalidInput("artifact read bound must be within 1..64MiB")
        receipt = self.status(remote_job_id)
        artifact = next((item for item in receipt.artifacts if item.name == name), None)
        if artifact is None:
            raise NotFound("compute artifact was not found")
        if artifact.size_bytes > max_bytes:
            raise InvalidInput("compute artifact exceeds the requested read bound")
        snapshot_name = self._artifact_snapshot_name(
            receipt.request_sha256, artifact.name,
        )
        try:
            with self._artifact_lock_for(remote_job_id), locked_spool(self._artifact_root.path):
                with self._artifact_stage(receipt, create=False) as stage:
                    with stage.open_read(snapshot_name) as stream:
                        opened_path = self._opened_file_path(stream)
                        if not opened_path.is_relative_to(stage.path):
                            raise InvalidInput(
                                "compute artifact snapshot escaped its private root"
                            )
                        before = os.fstat(stream.fileno())
                        if not stat_module.S_ISREG(before.st_mode):
                            raise InvalidInput(
                                "compute artifact snapshot is not a regular file"
                            )
                        content = stream.read(artifact.size_bytes + 1)
                        after = os.fstat(stream.fileno())
        except (ArtifactSpoolError, OSError) as exc:
            raise NotFound("compute artifact is unavailable") from exc
        before_identity = (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
        )
        after_identity = (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        )
        if (
            len(content) != artifact.size_bytes
            or before_identity != after_identity
        ):
            raise InvalidInput("compute artifact snapshot changed after publication")
        try:
            return RemoteArtifactPayload(artifact, content)
        except ValueError as exc:
            raise InvalidInput("compute artifact snapshot changed after publication") from exc

    def cancel(self, remote_job_id: str, reason: str = "cancelled") -> RemoteJobReceipt:
        if self._effect_binding is not None:
            _identity(remote_job_id, "remote_job_id")
            # Journal refusals come first: they describe durable state that a
            # restarted worker without in-memory job knowledge must honour.
            attempt = self._next_cancel_attempt(remote_job_id)
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
                raise InvalidInput("cancellation reason must be non-empty and bounded")
            with self._lock:
                known = remote_job_id in self._by_job
            if not known:
                # Nothing can be cancelled, so no effect intent is admitted.
                raise NotFound("compute job was not found")
            operation_id, idempotency_key = self._cancel_attempt_identity(
                remote_job_id, attempt,
            )
            request = {"remote_job_id": remote_job_id, "reason": reason}
            return journaled_effect(
                self._effect_binding,
                operation_id=operation_id,
                idempotency_key=idempotency_key,
                request=request,
                invoke=lambda: self._cancel_bound(
                    remote_job_id, reason, idempotency_key,
                    _effect_request_digest(request),
                ),
                receipt_key=lambda result: f"{result.remote_job_id}:{result.state}",
                reconciliation="idempotent",
            )
        return self._cancel_unjournaled(remote_job_id, reason)

    def _cancel_attempt_identity(self, remote_job_id: str, attempt: int) -> tuple[str, str]:
        """Return ``(operation_id, idempotency_key)`` for one cancel attempt.

        Attempt 1 keeps the historical identity byte-for-byte, so journals
        written before per-attempt identities count as the first attempt.  The
        remote job id is always the final ``:``-segment of the operation id;
        identities cannot contain ``:``, so the forms cannot collide.
        """
        if attempt == 1:
            return (
                f"compute-cancel:{self.worker_id}:{remote_job_id}",
                f"cancel:{remote_job_id}",
            )
        return (
            f"compute-cancel:{self.worker_id}:attempt-{attempt}:{remote_job_id}",
            f"cancel:{remote_job_id}:attempt-{attempt}",
        )

    def _next_cancel_attempt(self, remote_job_id: str) -> int:
        """Derive the next cancel attempt for a job from durable journal state.

        A retry is admitted only when every earlier attempt is settled and
        none of them already reported a completed cancellation.  An ``intent``
        or ``uncertain`` attempt may still be acting on the provider, so it
        refuses until trusted reconciliation settles it.  Concurrent callers
        that derive the same attempt collide on its journal identity, and the
        journal admits at most one of them.
        """
        binding = self._effect_binding
        if binding is None:
            raise EffectJournalError("cancel attempt identity requires an effect binding")
        lookup = getattr(binding.journal, "get", None)
        if not callable(lookup):
            raise EffectJournalError(
                "compute cancel attempt identity requires a keyed effect journal"
            )
        cancelled_receipt = f"{remote_job_id}:cancelled"
        for attempt in range(1, MAX_COMPUTE_CANCEL_ATTEMPTS + 1):
            operation_id, _ = self._cancel_attempt_identity(remote_job_id, attempt)
            prior = lookup(f"{binding.run_id}:{operation_id}")
            if prior is None:
                return attempt
            if prior.run_id != binding.run_id or prior.operation_id != operation_id:
                raise EffectJournalError("compute cancel attempt identity conflicts with the journal")
            if prior.state in {EffectState.INTENT, EffectState.UNCERTAIN}:
                raise EffectJournalError(
                    "a prior cancellation attempt for this compute job is unresolved; "
                    "it requires reconciliation before a retry"
                )
            if prior.state is EffectState.COMPLETED and prior.receipt_key == cancelled_receipt:
                raise EffectJournalError("compute job cancellation already completed")
        raise EffectJournalError("compute job cancellation attempts are exhausted")

    def _cancel_bound(
        self, remote_job_id: str, reason: str, idempotency_key: str, request_digest: str,
    ) -> RemoteJobReceipt:
        """Record durable cancel-request evidence, then cancel.

        Runs inside the journaled effect, after the intent committed.  A
        provider that owns a durable job registry binds the exact journaled
        request digest to the job before any cancellation is requested; the
        host ``compute-cancel`` verifier accepts only a terminal cancelled,
        cleaned record carrying that binding.  A provider without durable
        bindings still cancels, and a crash before its receipt then stays
        fenced because no verifier proof can exist.
        """
        bind = getattr(self._provider, "bind_cancel_request", None)
        if callable(bind):
            bind(
                remote_job_id,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
            )
        return self._cancel_unjournaled(remote_job_id, reason)

    def _cancel_unjournaled(self, remote_job_id: str, reason: str = "cancelled") -> RemoteJobReceipt:
        logger.debug(f"ComputeJobWorker.cancel: remote_job_id={remote_job_id!r}, reason={reason!r}")
        receipt = self.status(remote_job_id)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise InvalidInput("cancellation reason must be non-empty and bounded")
        # "cancelled" is deliberately excluded: a job cancelled by another path
        # (e.g. deadline) is not proof of this operator cancel, and the effect
        # reconciliation fence requires it to stay "cancellation_requested"
        # until this request's own cleanup is proven.
        if receipt.state in _TERMINAL_RECEIPT_STATES - {"cancelled"}:
            logger.info(f"compute job already terminal; cancel ignored: remote_job_id={remote_job_id!r}, state={receipt.state!r}")
            return receipt
        result = self._provider.cancel(remote_job_id, reason=reason)
        cleanup_completed = bool(getattr(result, "cleanup_completed", False))
        if isinstance(result, Mapping):
            cleanup_completed = bool(
                result.get("cleanup_completed", result.get("quiescent", False))
            )
        if not cleanup_completed:
            logger.warning(f"compute job cancellation pending cleanup: remote_job_id={remote_job_id!r}, reason={reason!r}")
        cancelled = RemoteJobReceipt(
            worker_id=receipt.worker_id,
            remote_job_id=receipt.remote_job_id,
            controller_job_id=receipt.controller_job_id,
            idempotency_key=receipt.idempotency_key,
            request_sha256=receipt.request_sha256,
            state="cancelled" if cleanup_completed else "cancellation_requested",
            process_id=receipt.process_id,
            artifacts=receipt.artifacts,
            output_preview=receipt.output_preview,
            output_watermark=receipt.output_watermark,
            output_truncated=receipt.output_truncated,
        )
        with self._lock:
            self._by_job[remote_job_id] = cancelled
            self._by_idempotency[receipt.idempotency_key] = cancelled
        cancelled = self._project_output(cancelled)
        cancelled = self._collect_artifacts(cancelled)
        if cancelled.state in {"cancelled", "interrupted"}:
            self._cleanup_input_stage(remote_job_id)
        logger.info(f"compute job cancelled: remote_job_id={remote_job_id!r}, state={cancelled.state!r}")
        with self._lock:
            self._by_job[remote_job_id] = cancelled
            self._by_idempotency[receipt.idempotency_key] = cancelled
        return cancelled


__all__ = [
    "ArgumentPolicy",
    "ComputeJobWorker",
    "DigestBoundInput",
    "JobCatalogEntry",
    "MAX_COMPUTE_ARTIFACTS",
    "MAX_COMPUTE_ARTIFACT_BYTES",
    "MAX_COMPUTE_CANCEL_ATTEMPTS",
    "RemoteArtifactReceipt",
    "RemoteArtifactPayload",
    "RemoteJobEnvelope",
    "RemoteJobReceipt",
    "validate_remote_job_receipt",
]
