"""Read-only HTTP lineage query and admin worker-effect reconciliation routes.

Pure HTTP presentation facade: imports only stdlib and exposes bounded query
and reconciliation dispatchers wired by ``read_routes.py`` and
``account_routes.py``.
"""
from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_RECONCILE_ADMISSION = threading.Lock()

_MAX_ECHOED_NAMES = 8
_MAX_ECHOED_NAME_LEN = 64


def _echo_names(names: Sequence[str]) -> str:
    """Bounded list of caller-supplied key names for an error message."""
    shown = [str(name)[:_MAX_ECHOED_NAME_LEN] for name in names[:_MAX_ECHOED_NAMES]]
    if len(names) > _MAX_ECHOED_NAMES:
        shown.append("...")
    return ", ".join(shown)


LINEAGE_ROUTE = "/v1/sonder/lineage"
RECONCILE_ROUTE = "/v1/admin/worker-effects/reconcile"

LINEAGE_DEFAULT_LIMIT = 100
LINEAGE_MAX_LIMIT = 1000
LINEAGE_DEFAULT_MAX_DEPTH = 32
LINEAGE_MAX_DEPTH = 32
_MAX_FILTER_LEN = 128

_ALLOWED_LINEAGE_PARAMS = frozenset(
    {"root_id", "status", "kind", "node_id", "include_root", "max_depth", "limit"}
)
_RECONCILE_INT_LIMITS: dict[str, tuple[int, int]] = {
    "page_limit": (1, 1000),
    "max_pages": (1, 100),
    "max_runs": (1, 256),
}
_RECONCILE_FLOAT_LIMITS: dict[str, tuple[float, float]] = {
    "time_budget_seconds": (0.0, 60.0),
    "verifier_timeout_seconds": (0.0, 10.0),
}
_ALLOWED_RECONCILE_FIELDS = frozenset(_RECONCILE_INT_LIMITS) | frozenset(
    _RECONCILE_FLOAT_LIMITS
)


@dataclass(frozen=True, slots=True)
class LineageReconcileResult:
    body: dict[str, Any]
    status_code: int = 200
    headers: tuple[tuple[str, str], ...] = ()


def _error(
    message: str,
    kind: str,
    status: int,
    *,
    code: str | None = None,
    headers: tuple[tuple[str, str], ...] = (),
) -> LineageReconcileResult:
    payload: dict[str, Any] = {"message": message, "type": kind}
    if code is not None:
        payload["code"] = code
    return LineageReconcileResult({"error": payload}, status, headers=headers)


def _single_param(
    query: Mapping[str, Sequence[str]],
    name: str,
    *,
    max_len: int = _MAX_FILTER_LEN,
) -> str | None:
    if name not in query:
        return None
    values = query[name]
    if len(values) != 1:
        raise ValueError(f"{name} must be supplied once")
    value = str(values[0]).strip()
    if not value or len(value) > max_len:
        raise ValueError(f"{name} must be a non-empty string of at most {max_len} characters")
    return value


def _parse_bool_param(raw: str, name: str) -> bool:
    lowered = raw.lower()
    if lowered in ("true", "1"):
        return True
    if lowered in ("false", "0"):
        return False
    raise ValueError(f"{name} must be a boolean")


def _parse_int_param(raw: str, name: str, minimum: int, maximum: int) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def serialize_lineage_node(node: Any) -> dict[str, Any]:
    """Serialize one content-free ``LineageNode`` for HTTP JSON responses."""
    return {
        "node_id": node.node_id,
        "parent_id": node.parent_id,
        "root_id": node.root_id,
        "kind": node.kind,
        "status": node.status,
        "depth": int(node.depth),
        "operation_id": node.operation_id,
        "parent_session_id": node.parent_session_id,
        "revision": int(node.revision),
    }


def dispatch_lineage_route(
    query_factory: Callable[[], Any] | None,
    method: str,
    path: str,
    query: Mapping[str, Sequence[str]] | None = None,
) -> LineageReconcileResult | None:
    """Dispatch ``GET /v1/sonder/lineage`` over ``Application.lineage_query``."""
    if path != LINEAGE_ROUTE:
        return None
    if method != "GET":
        return _error("method not allowed", "invalid_request", 405)
    params = query or {}
    unknown = sorted(key for key in params if key not in _ALLOWED_LINEAGE_PARAMS)
    if unknown:
        return _error(
            f"unknown query parameter: {_echo_names(unknown)}",
            "invalid_request",
            400,
        )
    try:
        limit_raw = _single_param(params, "limit", max_len=16)
        limit = (
            _parse_int_param(limit_raw, "limit", 1, LINEAGE_MAX_LIMIT)
            if limit_raw is not None
            else LINEAGE_DEFAULT_LIMIT
        )
        node_id = _single_param(params, "node_id")
        root_id = _single_param(params, "root_id")
        status = _single_param(params, "status", max_len=64)
        kind = _single_param(params, "kind", max_len=64)
        include_root_raw = _single_param(params, "include_root", max_len=16)
        max_depth_raw = _single_param(params, "max_depth", max_len=16)
        if node_id is not None:
            if any(val is not None for val in (root_id, status, kind)):
                raise ValueError("node_id cannot be combined with root_id, status, or kind")
            include_root = (
                _parse_bool_param(include_root_raw, "include_root")
                if include_root_raw is not None
                else False
            )
            max_depth = (
                _parse_int_param(max_depth_raw, "max_depth", 0, LINEAGE_MAX_DEPTH)
                if max_depth_raw is not None
                else LINEAGE_DEFAULT_MAX_DEPTH
            )
        else:
            if include_root_raw is not None or max_depth_raw is not None:
                raise ValueError("include_root and max_depth require node_id")
            include_root = False
            max_depth = LINEAGE_DEFAULT_MAX_DEPTH
    except ValueError as exc:
        return _error(str(exc), "invalid_request", 400)

    if not callable(query_factory):
        return _error(
            "lineage query is unavailable",
            "server_error",
            503,
            code="LINEAGE_UNAVAILABLE",
        )
    try:
        service = query_factory()
        if node_id is not None:
            nodes = service.descendants(
                node_id,
                include_root=include_root,
                max_depth=max_depth,
                limit=limit,
            )
        elif any(val is not None for val in (root_id, status, kind)):
            nodes = service.operator_query(
                root_id=root_id,
                status=status,
                kind=kind,
                limit=limit,
            )
        else:
            nodes = service.snapshot(limit=limit)
    except ValueError:
        return _error("invalid lineage query parameters", "invalid_request", 400)
    except Exception:
        logger.exception("lineage query failed")
        return _error(
            "lineage query failed",
            "server_error",
            500,
            code="LINEAGE_QUERY_FAILED",
        )
    serialized = [serialize_lineage_node(node) for node in nodes]
    return LineageReconcileResult(
        {
            "object": "lineage",
            "nodes": serialized,
            "count": len(serialized),
            "limit": limit,
        },
        200,
    )


def dispatch_worker_effect_reconcile_route(
    reconcile_fn: Callable[..., Any] | None,
    method: str,
    path: str,
    payload: Any = None,
) -> LineageReconcileResult | None:
    """Dispatch ``POST /v1/admin/worker-effects/reconcile``."""
    if path != RECONCILE_ROUTE:
        return None
    if method != "POST":
        return _error("method not allowed", "invalid_request", 405)
    body = {} if payload is None else payload
    if not isinstance(body, Mapping):
        return _error("request body must be a JSON object", "invalid_request", 400)
    unknown = sorted(str(key) for key in body if key not in _ALLOWED_RECONCILE_FIELDS)
    if unknown:
        return _error(
            f"unknown field: {_echo_names(unknown)}",
            "invalid_request",
            400,
        )
    limits: dict[str, Any] = {}
    for name, (minimum, maximum) in _RECONCILE_INT_LIMITS.items():
        if name not in body:
            continue
        value = body[name]
        if type(value) is not int or not minimum <= value <= maximum:
            return _error(
                f"{name} must be an integer between {minimum} and {maximum}",
                "invalid_request",
                400,
            )
        limits[name] = value
    for name, (f_min, f_max) in _RECONCILE_FLOAT_LIMITS.items():
        if name not in body:
            continue
        value = body[name]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not f_min < float(value) <= f_max
        ):
            return _error(
                f"{name} must be a number in ({f_min}, {f_max}]",
                "invalid_request",
                400,
            )
        limits[name] = float(value)

    if not callable(reconcile_fn):
        return _error(
            "worker effect reconciliation is unavailable",
            "server_error",
            503,
            code="WORKER_EFFECT_RECONCILIATION_UNAVAILABLE",
        )
    if not _RECONCILE_ADMISSION.acquire(blocking=False):
        return _error(
            "worker effect reconciliation already in progress",
            "rate_limit",
            429,
            code="RECONCILIATION_IN_PROGRESS",
            headers=(("Retry-After", "1"),),
        )
    try:
        report = reconcile_fn(**limits)
    except Exception:
        logger.exception("worker effect reconciliation failed")
        return _error(
            "worker effect reconciliation failed",
            "server_error",
            503,
            code="WORKER_EFFECT_RECONCILIATION_FAILED",
        )
    finally:
        _RECONCILE_ADMISSION.release()
    summary = (
        dict(report.summary())
        if callable(getattr(report, "summary", None))
        else {}
    )
    foreign_runs = [str(run_id) for run_id in getattr(report, "foreign_runs", ())]
    failed_runs = [
        {"run_id": str(run_id), "reason": str(reason)}
        for run_id, reason in getattr(report, "failed_runs", ())
    ]
    return LineageReconcileResult(
        {
            "object": "worker_effect_reconciliation",
            "summary": summary,
            "foreign_runs": foreign_runs,
            "failed_runs": failed_runs,
            "truncated": bool(getattr(report, "truncated", False)),
            "deferred": str(getattr(report, "deferred", "") or ""),
        },
        200,
    )


__all__ = [
    "LINEAGE_ROUTE",
    "RECONCILE_ROUTE",
    "LineageReconcileResult",
    "dispatch_lineage_route",
    "dispatch_worker_effect_reconcile_route",
    "serialize_lineage_node",
]
