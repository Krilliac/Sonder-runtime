"""Sanitized operator UX envelopes, tables, and bounded read-only ports.

Provides the shared Wave-17 lane08 display and safety contract used by:
- ``sonder doctor --recovery`` and ``sonder doctor --apply-repair REPAIR_ID``
- ``sonder migrate --rehearse [--home SNAPSHOT]``
- ``sonder backup list --history [--limit N]`` and ``sonder status``
- ``sonder providers status`` and ``sonder gateway diagnostics``

Every string cell passes through :class:`OperatorScrubber` (full
``redactor_for_config`` + Wave-15A ``redact_text`` plus independent
flattened-control/multiline checks and terminal control scrubbing) before
either JSON or human-table formatting.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from sonder_runtime.adapters.persistence.operations_store import read_backup_history_readonly
from sonder_runtime.adapters.persistence.repair_journal import RepairJournal
from sonder_runtime.adapters.persistence.sqlite.job_registry import (
    mark_job_interrupted_cas,
    read_job_by_id_readonly,
    read_unsettled_jobs_readonly,
)
from sonder_runtime.application.operations.durable_repair import (
    DurableRepairExecutor,
    RepairConflict,
    RepairExecution,
    RepairRecoveryRequired,
)
from sonder_runtime.application.operations.startup_reconciliation import (
    DrainAction,
    ReconciliationResult,
    RecordKind,
    StartupObservation,
    reconcile_observation,
    recorded_process_identity,
)
from sonder_runtime.domain.security.redaction import REDACTED, REDACTION_FAILED, redact_text
from sonder_runtime.platform.logging import redactor_for_config

Cell = str | int | bool | None
Row = tuple[Cell, ...]
MAX_HISTORY = 50
MAX_RECOVERY = 50
DEFAULT_HISTORY_LIMIT = 5
MAX_REHEARSAL_ENTRIES = 4096
MAX_REHEARSAL_BYTES = 256 * 1024 * 1024
_UNSAFE_CATS = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_FIELD_LIMIT = 4096
_DISPLAY_LIMIT = 48
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

_CLASSES = frozenset({"healthy", "interrupted", "orphaned", "resumable", "terminal"})
_ACTIONS = frozenset({
    "keep", "resume", "mark_interrupted", "deliver", "cleanup_process_tree", "skip",
})
_KINDS = frozenset({"job", "session", "subagent", "outbox", "activation"})
_BACKUP_STATES = frozenset({"verified", "failed", "pruned", "running", "planned"})
_ERROR_CODES = frozenset({
    "invalid_arguments",
    "repair_conflict",
    "recovery_required",
    "history_unavailable",
    "rehearsal_unavailable",
    "operation_failed",
})
_SAFE_REPAIR_ACTIONS = frozenset({DrainAction.MARK_INTERRUPTED})


class TextRedactor(Protocol):
    """Callable matching ``sonder_runtime.domain.security.redaction.redact_text``."""

    def __call__(
        self,
        text: str,
        *,
        secret_values: Sequence[str],
        path_prefixes: Sequence[str],
    ) -> str: ...


class CleanupReportPort(Protocol):
    @property
    def allowed(self) -> bool: ...
    @property
    def receipt_valid(self) -> bool: ...
    @property
    def migration_ledgers_healthy(self) -> bool: ...
    @property
    def epoch_by_database(self) -> Mapping[str, int | None]: ...
    @property
    def reasons(self) -> tuple[str, ...]: ...


class RehearsalReportPort(Protocol):
    @property
    def failure_boundary(self) -> str: ...
    @property
    def backup_verified(self) -> bool: ...
    @property
    def restore_verified(self) -> bool: ...
    @property
    def crash_recovery_verified(self) -> bool: ...
    @property
    def resume_verified(self) -> bool: ...
    @property
    def epoch2_verified(self) -> bool: ...
    @property
    def cleanup(self) -> CleanupReportPort: ...


class RepairReceiptPort(Protocol):
    @property
    def status(self) -> str: ...
    @property
    def replayed(self) -> bool: ...


class OperatorError(Exception):
    """Structured operator error with a fixed code and optional sanitized detail."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail)
        self.code = code if code in _ERROR_CODES else "operation_failed"


def _single_line(text: str) -> str:
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        ch for ch in text if ch != "\u034f" and unicodedata.category(ch) not in _UNSAFE_CATS
    )


def _is_indirect(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & _REPARSE_ATTR
    )


def _check_ancestors(target: Path, error_code: str) -> None:
    for item in (target, *target.parents):
        try:
            meta = os.lstat(str(item))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OperatorError(error_code, "path could not be inspected") from exc
        if _is_indirect(meta):
            raise OperatorError(error_code, "indirect path segment rejected")


@dataclass(frozen=True, slots=True)
class OperatorScrubber:
    """Redact credentials, known secret values, paths, and terminal controls."""

    redact_fn: TextRedactor = redact_text
    secrets: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    def __call__(self, text: str) -> str:
        if len(text) > _FIELD_LIMIT:
            return "[TEXT OMITTED]"
        try:
            after = self.redact_fn(text, secret_values=self.secrets, path_prefixes=self.paths)
            normalized = _single_line(text)
            if normalized != text:
                flat_secrets = tuple(_single_line(item) for item in self.secrets)
                flat_paths = tuple(_single_line(item) for item in self.paths)
                flat = self.redact_fn(
                    normalized,
                    secret_values=flat_secrets,
                    path_prefixes=flat_paths,
                )
                after = REDACTED if flat != normalized or after != text else flat
            after = _single_line(after).replace("|", "¦")
            return after if len(after) <= _DISPLAY_LIMIT else after[: _DISPLAY_LIMIT - 1] + "…"
        except Exception:
            return REDACTION_FAILED


def config_scrubber(
    config: object | None,
    *,
    extra_paths: Sequence[str] = (),
) -> OperatorScrubber:
    """Build an :class:`OperatorScrubber` backed by ``redactor_for_config`` + env."""
    secrets: set[str] = set()
    paths: set[str] = set()
    home_dir = os.path.expanduser("~")
    if home_dir and home_dir != "~":
        paths.add(home_dir)
    for item in extra_paths:
        if isinstance(item, str) and item.strip():
            paths.add(item)
    base_redactor = redactor_for_config(config, env=os.environ)
    for val in getattr(base_redactor, "_values", ()) or ():
        if isinstance(val, str) and val.strip():
            secrets.add(val)
    for prefix in getattr(base_redactor, "_path_prefixes", ()) or ():
        if isinstance(prefix, str) and prefix.strip():
            paths.add(prefix)
    # Also ensure config.secrets fields are covered even if structural stubs differ.
    import dataclasses

    secrets_obj = getattr(config, "secrets", None)
    if secrets_obj is not None:
        if dataclasses.is_dataclass(secrets_obj) and not isinstance(secrets_obj, type):
            for field_info in dataclasses.fields(secrets_obj):
                val = getattr(secrets_obj, field_info.name, "")
                if isinstance(val, str) and val.strip():
                    secrets.add(val)
        elif isinstance(getattr(secrets_obj, "__dict__", None), dict):
            for val in vars(secrets_obj).values():
                if isinstance(val, str) and val.strip():
                    secrets.add(val)

    def _combined_redact(
        text: str,
        *,
        secret_values: Sequence[str],
        path_prefixes: Sequence[str],
    ) -> str:
        pre = base_redactor.redact(text)
        return redact_text(
            pre,
            secret_values=secret_values,
            path_prefixes=path_prefixes,
        )

    return OperatorScrubber(
        redact_fn=_combined_redact,
        secrets=tuple(sorted(secrets, key=len, reverse=True)),
        paths=tuple(sorted(paths, key=len, reverse=True)),
    )


@dataclass(frozen=True, slots=True)
class OperatorView:
    name: str
    columns: tuple[str, ...]
    rows: tuple[Row, ...]
    state: str = "ready"


def _cell_text(cell: Cell) -> str:
    if cell is None:
        return "—"
    if isinstance(cell, bool):
        return "yes" if cell else "no"
    if isinstance(cell, str) and not cell.strip():
        return json.dumps(cell, ensure_ascii=True)
    return str(cell)


def sanitize_view_rows(view: OperatorView, scrub: OperatorScrubber) -> tuple[Row, ...]:
    """Return rows with every string cell scrubbed once via ``scrub``."""
    if any(len(row) != len(view.columns) for row in view.rows):
        raise ValueError("operator row has the wrong width")
    cleaned: dict[str, str] = {}

    def _safe(cell: Cell) -> Cell:
        if not isinstance(cell, str):
            return cell
        if cell not in cleaned:
            cleaned[cell] = scrub(cell)
        return cleaned[cell]

    return tuple(tuple(_safe(cell) for cell in row) for row in view.rows)


def operator_view_envelope(view: OperatorView, scrub: OperatorScrubber) -> dict[str, object]:
    """Build the versioned JSON envelope dict for ``view``."""
    rows = sanitize_view_rows(view, scrub)
    return {
        "schema_version": 1,
        "view": view.name,
        "state": view.state,
        "rows": [dict(zip(view.columns, row, strict=True)) for row in rows],
    }


def format_operator_view(
    view: OperatorView,
    scrub: OperatorScrubber,
    *,
    as_json: bool,
) -> str:
    """Format ``view`` as strict versioned JSON or an aligned compact table."""
    rows = sanitize_view_rows(view, scrub)
    if as_json:
        return json.dumps(
            {
                "schema_version": 1,
                "view": view.name,
                "state": view.state,
                "rows": [dict(zip(view.columns, row, strict=True)) for row in rows],
            },
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )
    heading = f"{view.name.replace('_', ' ').title()} [{view.state}] ({len(rows)})"
    if not rows:
        return heading
    cells = (view.columns,) + tuple(tuple(_cell_text(cell) for cell in row) for row in rows)
    widths = tuple(max(len(item) for item in column) for column in zip(*cells, strict=True))
    lines = [
        " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in cells
    ]
    return "\n".join((heading, lines[0], "-+-".join("-" * width for width in widths), *lines[1:]))


def format_operator_error(
    code: str,
    detail: str,
    scrub: OperatorScrubber,
    *,
    as_json: bool,
) -> str:
    """Format a structured sanitized operator error view."""
    safe_code = code if code in _ERROR_CODES else "operation_failed"
    view = OperatorView(
        "operator_error",
        ("code", "detail"),
        ((safe_code, detail or None),),
        "failed",
    )
    return format_operator_view(view, scrub, as_json=as_json)


def _choice(value: object, allowed: frozenset[str]) -> str:
    return next((item for item in allowed if value == item), "unknown")


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _count_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def recovery_view(
    decisions: Sequence[ReconciliationResult],
    *,
    truncated: bool = False,
) -> OperatorView:
    """Project durable reconciliation decisions into the operator recovery view."""
    is_truncated = truncated or len(decisions) > MAX_RECOVERY
    state = "preview_truncated" if is_truncated else ("preview" if decisions else "empty")
    rows = tuple(
        (
            _choice(dec.observation.kind, _KINDS),
            dec.observation.record_id,
            _choice(dec.classification, _CLASSES),
            _choice(dec.action, _ACTIONS),
            dec.reason,
        )
        for dec in decisions[:MAX_RECOVERY]
    )
    return OperatorView(
        "durable_repair",
        ("kind", "record_id", "classification", "action", "reason"),
        rows,
        state,
    )


def repair_execution_view(receipt: RepairReceiptPort) -> OperatorView:
    """Project an explicit durable repair execution receipt."""
    return OperatorView(
        "durable_repair_execution",
        ("status", "replayed"),
        ((_choice(receipt.status, frozenset({"applied"})), bool(receipt.replayed)),),
        "ready",
    )


def rehearsal_view(report: RehearsalReportPort) -> OperatorView:
    """Project a disposable migration rehearsal report."""
    checks = (
        ("Backup", bool(report.backup_verified)),
        ("Restore", bool(report.restore_verified)),
        ("Crash recovery", bool(report.crash_recovery_verified)),
        ("Resume", bool(report.resume_verified)),
        ("Epoch 2", bool(report.epoch2_verified)),
        ("Cleanup", bool(report.cleanup.allowed)),
        ("Receipt", bool(report.cleanup.receipt_valid)),
        ("Migration ledgers", bool(report.cleanup.migration_ledgers_healthy)),
    )
    rows: tuple[Row, ...] = (
        ("Fault boundary", report.failure_boundary),
        *checks,
        *((reason, None) for reason in report.cleanup.reasons[:5]),
        *((name, epoch) for name, epoch in sorted(report.cleanup.epoch_by_database.items())),
    )
    state = "verified" if all(result for _, result in checks) else "failed"
    return OperatorView("migration_rehearsal", ("check", "result"), rows, state)


def history_view(
    runs: Sequence[Mapping[str, object]],
    *,
    unavailable: bool = False,
) -> OperatorView:
    """Project backup run history rows without exposing local manifest paths."""
    if unavailable:
        return OperatorView(
            "backup_history",
            ("status", "started_at_utc", "completed_at_utc", "backup_id", "total_bytes", "error_code"),
            (),
            "unavailable",
        )
    rows = tuple(
        (
            _choice(row.get("status"), _BACKUP_STATES),
            _text_or_none(row.get("started_at_utc")),
            _text_or_none(row.get("completed_at_utc")),
            _text_or_none(row.get("backup_id")),
            _count_or_none(row.get("total_bytes")),
            _text_or_none(row.get("error_code")),
        )
        for row in runs[:MAX_HISTORY]
    )
    return OperatorView(
        "backup_history",
        ("status", "started_at_utc", "completed_at_utc", "backup_id", "total_bytes", "error_code"),
        rows,
        "ready" if rows else "empty",
    )


def gateway_coalescing_view(
    snapshot: Mapping[str, object] | None,
    *,
    unavailable: bool = False,
) -> OperatorView:
    """Project process-wide gateway batch coalescing counts (strict numeric allowlist)."""
    columns = ("requests", "prefix_groups", "coalesced_groups", "shared_prefix_chars")
    if unavailable:
        return OperatorView("gateway_coalescing", columns, (), "unavailable")
    if snapshot is None:
        return OperatorView("gateway_coalescing", columns, (), "not_observed")
    indices = snapshot.get("scheduled_indices")
    requests: int | None = None
    if (
        isinstance(indices, (tuple, list))
        and len(indices) <= 64
        and all(type(index) is int for index in indices)
        and sorted(indices) == list(range(len(indices)))
    ):
        requests = len(indices)
    counts = tuple(
        _count_or_none(snapshot.get(key))
        for key in ("prefix_group_count", "coalesced_group_count", "shared_prefix_chars")
    )
    state = "ready" if requests is not None and None not in counts else "unavailable"
    return OperatorView("gateway_coalescing", columns, ((requests, *counts),), state)


def _raise_walk_error(error: OSError) -> None:
    raise error


def validate_rehearsal_source(
    source: Path,
    *,
    scratch_root: Path | None = None,
) -> Path:
    """Validate a quiescent snapshot directory before copying for rehearsal."""
    try:
        candidate = source.absolute()
        scratch_base = (scratch_root if scratch_root is not None else Path(tempfile.gettempdir())).absolute()
        _check_ancestors(candidate, "rehearsal_unavailable")
        _check_ancestors(scratch_base, "rehearsal_unavailable")
        src_real = os.path.realpath(str(candidate))
        src_prefix = src_real if src_real.endswith(os.sep) else src_real + os.sep
        scratch_real = os.path.realpath(str(scratch_base))
        if scratch_real == src_real or scratch_real.startswith(src_prefix):
            raise OperatorError("rehearsal_unavailable", "scratch directory is inside source")
        if not os.path.isdir(src_real):
            raise OperatorError("rehearsal_unavailable", "snapshot directory required")
        total_bytes = 0
        entries = 0
        for base, dirs, files in os.walk(src_real, onerror=_raise_walk_error, followlinks=False):
            base_real = os.path.realpath(base)
            if base_real != src_real and not base_real.startswith(src_prefix):
                raise OperatorError("rehearsal_unavailable", "snapshot entry escapes root")
            for name in (*dirs, *files):
                entries += 1
                item_path = os.path.join(base_real, name)
                metadata = os.lstat(item_path)
                if _is_indirect(metadata) or name.lower().endswith(_SQLITE_SIDECARS):
                    raise OperatorError("rehearsal_unavailable", "indirect entry or SQLite sidecar")
                item_real = os.path.realpath(item_path)
                if not item_real.startswith(src_prefix):
                    raise OperatorError("rehearsal_unavailable", "snapshot entry escapes root")
                if stat.S_ISREG(metadata.st_mode):
                    total_bytes += metadata.st_size
                elif not stat.S_ISDIR(metadata.st_mode):
                    raise OperatorError("rehearsal_unavailable", "unsupported snapshot entry")
                if entries > MAX_REHEARSAL_ENTRIES or total_bytes > MAX_REHEARSAL_BYTES:
                    raise OperatorError("rehearsal_unavailable", "snapshot exceeds rehearsal limits")
        return Path(src_real)
    except OSError as exc:
        raise OperatorError("rehearsal_unavailable", "snapshot could not be read") from exc


def read_quiescent_backup_history(
    database: Path,
    limit: int = DEFAULT_HISTORY_LIMIT,
) -> list[dict[str, object]]:
    """Read backup run history from a sealed operations.db snapshot without side effects."""
    bounded = max(1, min(int(limit), MAX_HISTORY))
    try:
        abs_db = database.absolute()
        abs_home = abs_db.parent.absolute()
        _check_ancestors(abs_home, "history_unavailable")
        _check_ancestors(abs_db, "history_unavailable")
        home_real = os.path.realpath(str(abs_home))
        home_prefix = home_real if home_real.endswith(os.sep) else home_real + os.sep
        db_real = os.path.realpath(str(abs_db))
        if not db_real.startswith(home_prefix):
            raise OperatorError("history_unavailable", "operations snapshot escapes state home")
        try:
            metadata = os.lstat(db_real)
        except FileNotFoundError:
            return []
        if _is_indirect(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise OperatorError("history_unavailable", "operations snapshot must be a regular file")
        return read_backup_history_readonly(
            Path(db_real),
            bounded,
            allowed_root=Path(home_real),
            sidecar_suffixes=_SQLITE_SIDECARS,
        )
    except FileExistsError as exc:
        raise OperatorError("history_unavailable", "snapshot has SQLite sidecars") from exc
    except LookupError as exc:
        raise OperatorError("history_unavailable", "backup history schema unavailable") from exc
    except (OSError, sqlite3.Error) as exc:
        raise OperatorError("history_unavailable", "operations snapshot could not be read") from exc


def _lease_expired(lease_until: object, now_utc: str) -> bool:
    if not isinstance(lease_until, str) or not lease_until.strip():
        return False
    try:
        lease_dt = datetime.fromisoformat(lease_until.strip().replace("Z", "+00:00"))
        now_dt = datetime.fromisoformat(now_utc.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if lease_dt.tzinfo is None:
        lease_dt = lease_dt.replace(tzinfo=timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    return lease_dt.astimezone(timezone.utc) < now_dt.astimezone(timezone.utc)


def _row_to_decision(row: tuple[object, ...], *, now_utc: str) -> ReconciliationResult:
    job_id, status, revision, worker_id, lease_until, process_id, process_group_id, metadata_json = row
    meta: dict[str, object] = {}
    if isinstance(metadata_json, str) and metadata_json:
        try:
            parsed = json.loads(metadata_json)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            meta = parsed
    pid = (
        process_id
        if isinstance(process_id, int) and not isinstance(process_id, bool) and process_id > 0
        else None
    )
    pgid = (
        process_group_id
        if isinstance(process_group_id, int) and not isinstance(process_group_id, bool) and process_group_id > 0
        else None
    )
    rev = revision if type(revision) is int and revision >= 0 else None
    owner_alive: bool | None = False if (worker_id is None or _lease_expired(lease_until, now_utc)) else None
    status_str = str(status)
    obs = StartupObservation(
        kind=RecordKind.JOB,
        record_id=str(job_id),
        status=status_str,
        owner_instance_id=str(worker_id or ""),
        owner_alive=owner_alive,
        checkpoint_available=status_str.lower() in {"paused", "interrupted"},
        retryable=status_str.lower() in {"pending", "paused", "interrupted"},
        process_id=pid,
        process_group_id=pgid,
        process_identity=recorded_process_identity(meta),
        revision=rev,
    )
    return reconcile_observation(obs)


def read_quiescent_recovery_observations(
    home: Path,
    *,
    limit: int = MAX_RECOVERY,
) -> tuple[list[ReconciliationResult], bool]:
    """Read and classify unsettled durable jobs read-only (zero WAL/schema writes)."""
    abs_home = home.absolute()
    abs_db = (abs_home / "jobs.db").absolute()
    _check_ancestors(abs_home, "operation_failed")
    _check_ancestors(abs_db, "operation_failed")
    home_real = os.path.realpath(str(abs_home))
    home_prefix = home_real if home_real.endswith(os.sep) else home_real + os.sep
    db_real = os.path.realpath(str(abs_db))
    if not db_real.startswith(home_prefix):
        raise OperatorError("operation_failed", "jobs snapshot escapes state home")
    try:
        metadata = os.lstat(db_real)
    except FileNotFoundError:
        return [], False
    if _is_indirect(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise OperatorError("operation_failed", "jobs snapshot must be a regular file")
    try:
        rows, truncated = read_unsettled_jobs_readonly(
            Path(db_real),
            limit=limit,
            allowed_root=Path(home_real),
            has_sidecar=False,
        )
    except FileExistsError as exc:
        raise OperatorError("operation_failed", "jobs snapshot has SQLite sidecars") from exc
    except (OSError, sqlite3.Error) as exc:
        raise OperatorError("operation_failed", "jobs snapshot could not be read") from exc
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [_row_to_decision(row, now_utc=now_utc) for row in rows], truncated


def parse_repair_id(repair_id: str) -> tuple[str, int]:
    """Parse ``<record_id>:rev<N>`` safely (allows colons inside ``record_id``)."""
    if not isinstance(repair_id, str) or not repair_id.strip():
        raise OperatorError("invalid_arguments", "repair_id is required")
    if ":rev" not in repair_id:
        raise OperatorError("invalid_arguments", "repair_id must match <record_id>:rev<N>")
    record_id, raw_rev = repair_id.rsplit(":rev", 1)
    if not record_id.strip() or not raw_rev.isascii() or not raw_rev.isdigit():
        raise OperatorError("invalid_arguments", "repair_id must match <record_id>:rev<N>")
    expected_rev = int(raw_rev)
    if expected_rev < 1:
        raise OperatorError("invalid_arguments", "repair revision must be positive")
    return record_id, expected_rev


def execute_owner_bound_repair(
    repair_id: str,
    decision: ReconciliationResult,
    *,
    journal_path: Path,
    effect: Callable[[ReconciliationResult], object],
    allowed_root: Path | None = None,
) -> RepairExecution:
    """Execute one allowlisted local repair via ``DurableRepairExecutor``."""
    if decision.action not in _SAFE_REPAIR_ACTIONS:
        raise OperatorError("repair_conflict", "action is not locally executable")
    executor = DurableRepairExecutor(
        RepairJournal(journal_path, allowed_root=allowed_root)
    )
    try:
        return executor.execute(repair_id, decision, effect)
    except RepairConflict as exc:
        raise OperatorError("repair_conflict", "repair decision conflict") from exc
    except RepairRecoveryRequired as exc:
        raise OperatorError("recovery_required", "repair requires manual reconciliation") from exc
    except ValueError as exc:
        raise OperatorError("invalid_arguments", "invalid repair request") from exc


def apply_local_job_repair(home: Path, repair_id: str) -> RepairExecution:
    """Re-read a durable job by ID and apply a real ``MARK_INTERRUPTED`` CAS repair."""
    target_job_id, expected_rev = parse_repair_id(repair_id)
    abs_home = home.absolute()
    abs_db = (abs_home / "jobs.db").absolute()
    _check_ancestors(abs_home, "operation_failed")
    _check_ancestors(abs_db, "operation_failed")
    home_real = os.path.realpath(str(abs_home))
    home_prefix = home_real if home_real.endswith(os.sep) else home_real + os.sep
    db_real = os.path.realpath(str(abs_db))
    journal_real = os.path.realpath(str(abs_home / "repair_journal.json"))
    if not db_real.startswith(home_prefix) or not journal_real.startswith(home_prefix):
        raise OperatorError("operation_failed", "repair path escapes state home")
    try:
        row = read_job_by_id_readonly(
            Path(db_real),
            target_job_id,
            allowed_root=Path(home_real),
            has_sidecar=False,
        )
    except FileNotFoundError as exc:
        raise OperatorError("repair_conflict", "jobs store unavailable") from exc
    except FileExistsError as exc:
        raise OperatorError("operation_failed", "jobs snapshot has SQLite sidecars") from exc
    except (OSError, sqlite3.Error) as exc:
        raise OperatorError("operation_failed", "jobs snapshot could not be read") from exc
    if row is None:
        raise OperatorError("repair_conflict", "unknown repair target")
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    selected = _row_to_decision(row, now_utc=now_utc)
    if selected.observation.revision != expected_rev:
        raise OperatorError("repair_conflict", "repair revision mismatch")
    if selected.action not in _SAFE_REPAIR_ACTIONS:
        raise OperatorError("repair_conflict", "action is not locally executable")

    def _apply_effect(dec: ReconciliationResult) -> dict[str, object]:
        if dec.observation.revision is None:
            raise OperatorError("repair_conflict", "record revision unavailable")
        if not mark_job_interrupted_cas(
            Path(db_real),
            dec.observation.record_id,
            dec.observation.status,
            dec.observation.revision,
            allowed_root=Path(home_real),
        ):
            raise OperatorError("repair_conflict", "record state changed before apply")
        return {
            "action": dec.action.value,
            "record_id": dec.observation.record_id,
            "previous_revision": dec.observation.revision,
            "revision": dec.observation.revision + 1,
        }

    return execute_owner_bound_repair(
        repair_id,
        selected,
        journal_path=Path(journal_real),
        allowed_root=Path(home_real),
        effect=_apply_effect,
    )


__all__ = [
    "DEFAULT_HISTORY_LIMIT",
    "MAX_HISTORY",
    "MAX_RECOVERY",
    "MAX_REHEARSAL_BYTES",
    "MAX_REHEARSAL_ENTRIES",
    "OperatorError",
    "OperatorScrubber",
    "OperatorView",
    "apply_local_job_repair",
    "config_scrubber",
    "execute_owner_bound_repair",
    "format_operator_error",
    "format_operator_view",
    "gateway_coalescing_view",
    "history_view",
    "operator_view_envelope",
    "parse_repair_id",
    "read_quiescent_backup_history",
    "read_quiescent_recovery_observations",
    "recovery_view",
    "rehearsal_view",
    "repair_execution_view",
    "sanitize_view_rows",
    "validate_rehearsal_source",
]
