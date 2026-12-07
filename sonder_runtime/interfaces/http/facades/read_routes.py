"""HTTP GET/read route handlers extracted from ``serve.py``.

Covers lifecycle probes, generated-model downloads, compute snapshot/jobs,
extensions, trace projections, sessions, durable jobs, OpenAI model catalog,
admin update status, control-plane snapshots, A2A agent card discovery,
Sonder capabilities/whoami/personas/status/feed, client schema, command bar,
and compute/tool inventory reads.

Imports only ``sonder_runtime.application``, ``sonder_runtime.interfaces``,
and non-IO stdlib modules.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sonder_runtime.application.execution.world_control import OutputWatermark
from .client_protocol import (
    SCHEMA_ROUTE as CLIENT_SCHEMA_ROUTE,
    schema_response as client_schema_response,
)
from .compute_fabric import (
    dispatch_compute_job_artifact,
    dispatch_compute_job_by_idempotency,
    dispatch_compute_job_status,
    dispatch_compute_snapshot,
)
from .compute_inventory import dispatch_compute_inventory
from .config_wiring import HTTPRequestError
from .extensions import dispatch_extension_route
from .host_tools import dispatch_tool_inventory
from .lineage_reconcile import LINEAGE_ROUTE, dispatch_lineage_route
from .observability import dispatch_trace_route
from .operations_events import dispatch_operations_events_route
from .session import dispatch_session_route

AUTH_THROTTLE_LOG_WINDOW_SECONDS = 60.0
AUTH_THROTTLE_LOG_MAX_CLIENTS = 1024
_AUTH_THROTTLE_LOG_LOCK = threading.Lock()
_AUTH_THROTTLE_LOG: OrderedDict[str, tuple[float, int]] = OrderedDict()


def reset_auth_throttle_log() -> None:
    """Clear per-client auth-throttle log dedupe state (for tests)."""
    with _AUTH_THROTTLE_LOG_LOCK:
        _AUTH_THROTTLE_LOG.clear()


def log_auth_rate_limited(
    client: str,
    logger: Any,
    *,
    now: float,
    window_seconds: float = AUTH_THROTTLE_LOG_WINDOW_SECONDS,
    max_clients: int = AUTH_THROTTLE_LOG_MAX_CLIENTS,
) -> None:
    """Emit at most one WARNING per client per *window_seconds*, tracking suppressed count."""
    key = str(client or "")
    suppressed_to_report: int | None = None
    with _AUTH_THROTTLE_LOG_LOCK:
        entry = _AUTH_THROTTLE_LOG.get(key)
        if entry is None:
            while len(_AUTH_THROTTLE_LOG) >= max(1, int(max_clients)):
                _AUTH_THROTTLE_LOG.popitem(last=False)
            _AUTH_THROTTLE_LOG[key] = (now, 0)
            suppressed_to_report = 0
        else:
            last_logged, suppressed = entry
            if now - last_logged < window_seconds:
                _AUTH_THROTTLE_LOG[key] = (last_logged, suppressed + 1)
                return
            _AUTH_THROTTLE_LOG.pop(key, None)
            _AUTH_THROTTLE_LOG[key] = (now, 0)
            suppressed_to_report = suppressed
    if suppressed_to_report:
        logger.warning(
            f"auth rate limit exceeded for client={client!r} (suppressed={suppressed_to_report})"
        )
    else:
        logger.warning(f"auth rate limit exceeded for client={client!r}")


class _DiscardBodyWriter:
    """Sink that discards post-header body bytes during HTTP HEAD responses."""

    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None


def handle_head_request(
    handler: Any,
    serve_mod: Any,
    *,
    web_app_mod: Any,
    web_app_settings: Any,
    is_app_control_route_fn: Callable[[str], bool],
) -> None:
    """Serve HEAD on ``/app/`` and ``/app/preview/*`` static routes; 405 elsewhere."""
    handler._correlation_id = ""
    serve_mod._bind_request_build_principal(None)
    handler._request_started = time.monotonic()
    handler._request_body_consumed = False
    handler._app_control_request = is_app_control_route_fn(getattr(handler, "path", ""))
    handler._memory_replication_request = False
    handler._spanda_headers = None
    if handler._reject_disallowed_host():
        return
    if web_app_mod.handle_web_app(handler, web_app_settings):
        return
    handler._send_json_payload(
        {
            "error": {
                "message": "method not allowed",
                "type": "method_not_allowed",
                "code": "METHOD_NOT_ALLOWED",
            }
        },
        status=405,
        headers={"Allow": "GET, POST, OPTIONS"},
    )


def strip_url_query(
    target: str,
    *,
    urlsplit: Callable[[str], Any],
    urlunsplit: Callable[[tuple[str, str, str, str, str]], str],
) -> str:
    """Drop URL query, fragment, and userinfo before writing access logs."""
    if not target:
        return target
    if any(ch in target for ch in "\t\r\n"):
        head = target.split("?", 1)[0].split("#", 1)[0]
        scheme, sep, rest = head.partition("://")
        if sep:
            authority, slash, path = rest.partition("/")
            if "@" in authority:
                authority = authority.rsplit("@", 1)[1]
            return f"{scheme}://{authority}{slash}{path}"
        return head
    try:
        parts = urlsplit(target)
    except ValueError:
        return target.split("?", 1)[0].split("#", 1)[0]
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _requestline_target(requestline: str) -> str:
    if not requestline:
        return ""
    _method, sep, rest = requestline.partition(" ")
    if not sep:
        return requestline
    target_part, rsep, tail = rest.rpartition(" ")
    if rsep and tail.startswith("HTTP/"):
        return target_part
    return rest


def sanitize_requestline(
    requestline: str,
    *,
    urlsplit: Callable[[str], Any],
    urlunsplit: Callable[[tuple[str, str, str, str, str]], str],
) -> str:
    """Rebuild an HTTP request line without URL query, fragment, or userinfo."""
    if not requestline:
        return requestline
    method, sep, rest = requestline.partition(" ")
    if not sep:
        return strip_url_query(requestline, urlsplit=urlsplit, urlunsplit=urlunsplit)
    target_part, rsep, tail = rest.rpartition(" ")
    if rsep and tail.startswith("HTTP/"):
        clean = strip_url_query(target_part, urlsplit=urlsplit, urlunsplit=urlunsplit)
        return f"{method} {clean} {tail}"
    clean = strip_url_query(rest, urlsplit=urlsplit, urlunsplit=urlunsplit)
    return f"{method} {clean}"


def format_serve_log_line(
    handler: Any,
    fmt: str,
    args: tuple[Any, ...],
    *,
    urlsplit: Callable[[str], Any],
    urlunsplit: Callable[[tuple[str, str, str, str, str]], str],
    private_route_fns: tuple[Callable[[str], bool], ...],
) -> str:
    """Format one sanitized stderr log line for ``Handler.log_message``."""
    candidates = [getattr(handler, "path", "")]
    raw_requestline = getattr(handler, "requestline", "")
    if isinstance(raw_requestline, str) and raw_requestline:
        candidates.append(_requestline_target(raw_requestline))
    if fmt == '"%s" %s %s' and args and isinstance(args[0], str):
        candidates.append(_requestline_target(args[0]))
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        stripped = strip_url_query(candidate, urlsplit=urlsplit, urlunsplit=urlunsplit)
        if any(fn(candidate) or fn(stripped) for fn in private_route_fns):
            return "[sonder_serve] private transfer response\n"
    if fmt == '"%s" %s %s' and args and isinstance(args[0], str):
        args = (
            sanitize_requestline(args[0], urlsplit=urlsplit, urlunsplit=urlunsplit),
            *args[1:],
        )
    message = fmt % args
    if isinstance(raw_requestline, str) and raw_requestline:
        clean_req = sanitize_requestline(
            raw_requestline, urlsplit=urlsplit, urlunsplit=urlunsplit
        )
        if clean_req != raw_requestline:
            message = message.replace(raw_requestline, clean_req).replace(
                repr(raw_requestline), repr(clean_req)
            )
    raw_path = getattr(handler, "path", "")
    if isinstance(raw_path, str) and raw_path:
        clean_path = strip_url_query(raw_path, urlsplit=urlsplit, urlunsplit=urlunsplit)
        if clean_path != raw_path:
            message = message.replace(raw_path, clean_path).replace(
                repr(raw_path), repr(clean_path)
            )
    return "[sonder_serve] %s\n" % message.translate(handler._control_char_table)


ACCOUNT_READ_BURST = 600.0
ACCOUNT_READ_REFILL_PER_SECOND = 10.0
ACCOUNT_READ_MAX_ACCOUNTS = 4096
_ACCOUNT_READ_LOCK = threading.Lock()
_ACCOUNT_READ_BUCKETS: OrderedDict[str, tuple[float, float]] = OrderedDict()


class AccountReadRateLimited(Exception):
    """Raised when an authenticated account exhausts its in-memory GET read budget.

    Raised only from the first auth-context bind of a ``do_GET`` request, and
    ``do_GET`` answers it with 429. Every GET route makes that bind outside any
    ``except Exception`` of its own (checked when this stopped deriving from
    ``BaseException``); a route that wraps it in one must re-raise this.
    """

    def __init__(self, retry_after: int) -> None:
        super().__init__("account read rate limit exceeded")
        self.retry_after = int(retry_after)


def reset_account_read_rate_limit() -> None:
    """Clear per-account GET read rate-limit buckets (for tests)."""
    with _ACCOUNT_READ_LOCK:
        _ACCOUNT_READ_BUCKETS.clear()


def consume_account_read_token(
    account_id: str,
    *,
    now: float,
    burst: float = ACCOUNT_READ_BURST,
    refill_per_second: float = ACCOUNT_READ_REFILL_PER_SECOND,
    max_accounts: int = ACCOUNT_READ_MAX_ACCOUNTS,
) -> tuple[bool, int]:
    """Spend one read token for *account_id*; return ``(allowed, retry_after_s)``."""
    key = str(account_id or "").strip()
    if not key:
        return True, 0
    cap = max(1.0, float(burst))
    rate = max(0.0, float(refill_per_second))
    with _ACCOUNT_READ_LOCK:
        entry = _ACCOUNT_READ_BUCKETS.get(key)
        if entry is None:
            tokens = cap
        else:
            prev_tokens, updated = entry
            tokens = min(cap, prev_tokens + max(0.0, now - updated) * rate)
        if tokens < 1.0:
            _ACCOUNT_READ_BUCKETS[key] = (tokens, now)
            _ACCOUNT_READ_BUCKETS.move_to_end(key)
            retry = 1 if rate <= 0.0 else max(1, int(math.ceil((1.0 - tokens) / rate)))
            return False, retry
        _ACCOUNT_READ_BUCKETS[key] = (tokens - 1.0, now)
        _ACCOUNT_READ_BUCKETS.move_to_end(key)
        while len(_ACCOUNT_READ_BUCKETS) > max(1, int(max_accounts)):
            _ACCOUNT_READ_BUCKETS.popitem(last=False)
        return True, 0


def check_get_account_rate_limit(
    context: Any,
    *,
    account_identity_fn: Callable[[Any], str],
    now: float,
    burst: float = ACCOUNT_READ_BURST,
    refill_per_second: float = ACCOUNT_READ_REFILL_PER_SECOND,
    max_accounts: int = ACCOUNT_READ_MAX_ACCOUNTS,
) -> None:
    """Enforce the in-memory per-account read budget for an authenticated GET."""
    if not isinstance(context, dict) or not context.get("authorized"):
        return
    account = context.get("account")
    if not account:
        return
    owner = account_identity_fn(account)
    if not owner:
        return
    allowed, retry_after = consume_account_read_token(
        owner,
        now=now,
        burst=burst,
        refill_per_second=refill_per_second,
        max_accounts=max_accounts,
    )
    if not allowed:
        raise AccountReadRateLimited(retry_after)


def handle_lifecycle_get(
    handler: Any,
    path: str,
    *,
    lifecycle_get: Callable[[], Any],
    health_facade: Any,
    logger: Any,
) -> bool:
    """SPEC-2 WP3 lifecycle/health/metrics GET routes."""
    lifecycle = lifecycle_get()
    route = health_facade.route(path)
    if route is None:
        return False
    logger.debug(
        f"_handle_lifecycle_get: path={path!r}, requires_auth={route.requires_auth}"
    )
    if route.requires_auth and not handler._peer_is_loopback():
        if handler._auth_rate_limited():
            return True
        if not handler._request_auth_context()["authorized"]:
            logger.debug(f"_handle_lifecycle_get: auth failed for path={path!r}")
            handler._send_auth_error()
            return True
    status, payload = route.render(lifecycle)
    if route.media_type == "application/json":
        handler._send_json_payload(payload, status=status)
        return True
    body = payload
    must_close = bool(handler._close_for_unread_body())
    handler.send_response(200)
    handler._cors()
    if must_close:
        handler.send_header("Connection", "close")
    handler.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
    return True


def handle_ollama_pool_admin(
    handler: Any,
    serve_mod: Any,
    method: str,
    *,
    parse_query: Callable[[str, int], dict[str, list[str]]],
) -> None:
    """Admin-gated ``GET`` / ``POST /v1/sonder/ollama-pool`` handler."""
    if handler._auth_rate_limited():
        return
    context = handler._request_auth_context()
    if not context.get("authorized"):
        handler._send_auth_error()
        return
    if not serve_mod._admin_authorized(context):
        handler._send_json_payload(
            {"error": "authorization"},
            status=403,
            headers={"Cache-Control": "no-store"},
        )
        return
    try:
        if method == "GET":
            values = parse_query(handler.path, 2)
            if set(values) - {"cursor", "page_size"} or any(
                len(v) != 1 for v in values.values()
            ):
                raise ValueError("invalid page query")
            params: dict[str, Any] = {
                key: value[0] for key, value in values.items()
            }
            if "page_size" in params:
                params["page_size"] = int(params["page_size"])
        else:
            params = handler._read_json()
        result, status = serve_mod._ollama_pool_admin_page(context, params)
    except (ValueError, HTTPRequestError):
        result, status = {"error": "invalid_request"}, 400
    handler._send_json_payload(
        result, status=status, headers={"Cache-Control": "no-store"},
    )


def handle_generated_model_get(
    handler: Any,
    path: str,
    *,
    model3d_generation: Any,
    parse_query: Callable[[str], dict[str, list[str]]],
) -> bool:
    """Serve signed or authenticated ``GET /v1/generated-models/<file>`` downloads."""
    if not path.startswith("/v1/generated-models/"):
        return False
    filename = path[len("/v1/generated-models/") :]
    query_params = parse_query(handler.path)
    dl_ticket = (query_params.get("dl") or [""])[0]
    ticket_ok = model3d_generation.verify_model_download_ticket(filename, dl_ticket)
    if not ticket_ok:
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return True
    loaded = model3d_generation.read_generated_model_bytes(filename)
    if loaded is None:
        handler._send_not_found()
        return True
    safe_name, raw_bytes = loaded
    ext = Path(safe_name).suffix.lower()
    ctype = {
        ".glb": "model/gltf-binary",
        ".obj": "text/plain; charset=utf-8",
        ".png": "image/png",
    }.get(ext, "application/octet-stream")
    handler._send_binary_payload(
        raw_bytes,
        content_type=ctype,
        digest=hashlib.sha256(raw_bytes).hexdigest(),
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
    return True


def handle_commands_get(
    handler: Any,
    serve_mod: Any,
    *,
    split_url: Callable[[str], tuple[str, str]],
    parse_qs: Callable[[str], dict[str, list[str]]],
) -> bool:
    """Read-only ``GET /v1/commands[/complete|/help]`` endpoints."""
    raw_path, raw_query = split_url(handler.path)
    route = raw_path.rstrip("/") or "/"
    if route not in ("/v1/commands", "/v1/commands/complete", "/v1/commands/help"):
        return False
    context = handler._request_auth_context()
    if not context["authorized"]:
        handler._send_auth_error()
        return True
    query = parse_qs(raw_query)

    def first(name: str) -> str:
        values = query.get(name) or [""]
        return values[0]

    if route == "/v1/commands/complete":
        payload = serve_mod._commands_complete_payload(
            first("q"), first("limit"), context=context,
        )
    elif route == "/v1/commands/help":
        payload = serve_mod._commands_help_payload(first("topic"), context=context)
    else:
        payload = serve_mod._commands_index_payload(context=context)
    handler._send_json_payload(payload)
    return True


def handle_compute_inventory_read(
    handler: Any,
    serve_mod: Any,
    *,
    default_app_fn: Callable[[], Any],
    parse_query: Callable[[str, int], dict[str, list[str]]],
) -> None:
    """Admin-only ``GET /v1/compute/nodes`` handler."""
    context = handler._request_auth_context()
    if not context["authorized"]:
        handler._send_auth_error()
        return
    if not serve_mod._admin_authorized(context):
        handler._send_json_payload({"error": {"code": "FORBIDDEN"}}, status=403)
        return
    try:
        handler._validate_request_framing()
        if handler._unread_request_body_bytes() != 0:
            raise ValueError("inventory reads do not accept a body")
        query = parse_query(handler.path, 2)
        dispatch_fn: Callable[..., tuple[int, Any]] = dispatch_compute_inventory
        status, body = dispatch_fn(default_app_fn().compute_inventory_page, query)
    except (ValueError, HTTPRequestError):
        status, body = 400, {"error": {"code": "INVALID_INVENTORY_QUERY"}}
    except Exception:
        status, body = 503, {"error": {"code": "COMPUTE_INVENTORY_UNAVAILABLE"}}
    handler._send_json_payload(
        body, status=status, headers={"Cache-Control": "no-store"},
    )


def handle_tool_inventory_read(
    handler: Any,
    serve_mod: Any,
    *,
    service_factory: Callable[[], Any],
    parse_query: Callable[[str, int], dict[str, list[str]]],
) -> None:
    """Admin-only redacted host tool inventory (``GET /v1/tools/inventory``)."""
    context = handler._request_auth_context()
    if not context["authorized"]:
        handler._send_auth_error()
        return
    if not serve_mod._admin_authorized(context):
        handler._send_json_payload({"error": {"code": "FORBIDDEN"}}, status=403)
        return
    try:
        handler._validate_request_framing()
        if handler._unread_request_body_bytes() != 0:
            raise ValueError("tool inventory reads do not accept a body")
        query = parse_query(handler.path, 2)
        status, body = dispatch_tool_inventory(service_factory, query)
    except (ValueError, HTTPRequestError):
        status, body = 400, {"error": {"code": "INVALID_TOOL_INVENTORY_QUERY"}}
    except Exception:
        status, body = 503, {"error": {"code": "TOOL_INVENTORY_UNAVAILABLE"}}
    handler._send_json_payload(
        body, status=status, headers={"Cache-Control": "no-store"},
    )


def _send_admin_forbidden(
    handler: Any, *, envelope_fn: Callable[..., Any] | None = None,
) -> None:
    if envelope_fn is not None:
        handler._send_json_payload(
            envelope_fn(
                "FORBIDDEN",
                "administrator authorization is required",
                handler._correlation(),
                retryable=False,
            ),
            status=403,
        )
    else:
        handler._send_json_payload(
            {
                "error": {
                    "message": "administrator authorization is required",
                    "type": "forbidden",
                    "code": "FORBIDDEN",
                }
            },
            status=403,
        )


def dispatch_authenticated_get(
    handler: Any,
    serve_mod: Any,
    path: str,
    *,
    default_app_fn: Callable[[], Any],
    update_status_fn: Callable[[], Any],
    parse_query: Callable[[str], dict[str, list[str]]],
    raw_query_of: Callable[[str], str],
    error_envelope_fn: Callable[..., Any],
    lifecycle_get: Callable[[], Any],
    personas_mod: Any,
    default_home_fn: Callable[[], Any],
    build_operational_capabilities_fn: Callable[..., Any],
    narrated_status_fn: Callable[..., Any],
    not_found_errors: tuple[type[BaseException], ...],
    invalid_input_errors: tuple[type[BaseException], ...],
) -> None:
    """Dispatch GET routes after developer/inventory/debug routes."""
    logger = serve_mod._serve_logger

    if path == "/v1/compute/snapshot":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        snapshot_factory = default_app_fn().compute_snapshot
        if snapshot_factory is None:
            logger.warning("compute snapshot requested but factory is unavailable")
            handler._send_json_payload(
                {
                    "error": {
                        "message": "compute snapshot is unavailable",
                        "type": "server_error",
                        "code": "COMPUTE_SNAPSHOT_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        try:
            snapshot_result = dispatch_compute_snapshot(snapshot_factory)
        except Exception as exc:
            logger.error(
                f"compute snapshot failed, correlation={handler._correlation()!r}",
                exc_info=True,
            )
            handler.log_error("compute snapshot failed: %s", type(exc).__name__)
            handler._send_json_payload(
                {
                    "error": {
                        "message": "compute snapshot is unavailable",
                        "type": "server_error",
                        "code": "COMPUTE_SNAPSHOT_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        handler._send_json_payload(
            snapshot_result.body, status=snapshot_result.status_code,
        )
        return

    compute_route = serve_mod._compute_job_route(path)
    if compute_route is not None and compute_route[0] in (
        "status",
        "by_idempotency",
        "artifact",
    ):
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        worker_factory = default_app_fn().compute_job_worker
        if worker_factory is None:
            logger.warning("compute job worker requested but factory is unavailable")
            handler._send_json_payload(
                {
                    "error": {
                        "message": "compute job worker is unavailable",
                        "type": "server_error",
                        "code": "COMPUTE_JOB_WORKER_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        operation, identity = compute_route
        job_result: Any = None
        try:
            if operation == "status":
                job_result = dispatch_compute_job_status(worker_factory(), identity)
            elif operation == "by_idempotency":
                job_result = dispatch_compute_job_by_idempotency(
                    worker_factory(), identity,
                )
            else:
                remote_job_id, artifact_name = identity
                artifact_result = dispatch_compute_job_artifact(
                    worker_factory(), remote_job_id, artifact_name,
                )
                artifact = artifact_result.payload
                handler._send_binary_payload(
                    artifact.content,
                    content_type=artifact.receipt.mime_type,
                    digest=artifact.receipt.sha256,
                    status=artifact_result.status_code,
                )
                return
        except not_found_errors:
            handler._send_not_found()
            return
        except invalid_input_errors as error:
            handler._send_json_payload(
                {"error": {"message": str(error), "type": "invalid_request"}},
                status=400,
            )
            return
        except Exception as exc:
            logger.error(
                f"compute job status failed: operation={operation!r}, "
                f"correlation={handler._correlation()!r}",
                exc_info=True,
            )
            handler.log_error("compute job status failed: %s", type(exc).__name__)
            handler._send_json_payload(
                {
                    "error": {
                        "message": "compute job status is unavailable",
                        "type": "server_error",
                        "code": "COMPUTE_JOB_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        if job_result is None:
            handler._send_not_found()
            return
        handler._send_json_payload(job_result.body, status=job_result.status_code)
        return

    if serve_mod._is_extension_route(path):
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        application = default_app_fn()
        facade_factory = application.extension_facade
        if facade_factory is None:
            logger.warning(
                "extension route GET requested but extension facade is unavailable"
            )
            handler._send_json_payload(
                {
                    "error": {
                        "message": "extension facade is unavailable",
                        "type": "server_error",
                        "code": "EXTENSION_FACADE_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        ext_result = dispatch_extension_route(
            facade_factory(), "GET", path, None, serve_mod._extension_authority(context),
        )
        if ext_result is None:
            handler._send_not_found()
            return
        handler._send_json_payload(ext_result.body, status=ext_result.status_code)
        return

    if serve_mod._is_trace_projection_route(path):
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        query = parse_query(handler.path)
        trace_result = dispatch_trace_route(default_app_fn().events, "GET", path, query)
        if trace_result is None:
            handler._send_not_found()
            return
        handler._send_json_payload(trace_result.body, status=trace_result.status_code)
        return

    if path == "/v1/observability/operations-events":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        ops_result = dispatch_operations_events_route(
            default_app_fn().operations_events_page, "GET", path, parse_query(handler.path),
        )
        if ops_result is None:
            handler._send_not_found()
            return
        handler._send_json_payload(
            ops_result.body, status=ops_result.status_code,
            headers={"Cache-Control": "no-store"},
        )
        return

    if path in serve_mod._TELEMETRY_ROUTES:
        handler._handle_telemetry_get(path)
        return

    serve_mod._maybe_live_reload()

    if path == "/v1/sessions" or path.startswith("/v1/sessions/"):
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler)
            return
        facade = serve_mod._SESSION_FACADE
        if facade is None:
            logger.warning("session route requested but session facade is not configured")
            handler._send_json_payload(
                {
                    "error": {
                        "message": "session facade is unavailable",
                        "type": "server_error",
                        "code": "SESSION_FACADE_UNAVAILABLE",
                    }
                },
                status=503,
            )
            return
        query_params = parse_query(handler.path)
        session_result = dispatch_session_route(facade, path, query=query_params)
        if session_result is None:
            handler._send_not_found()
            return
        if path.startswith("/v1/sessions/"):
            parts = path.split("?", 1)[0].rstrip("/")[len("/v1/sessions/") :].split("/")
            if len(parts) == 2 and parts[1] in ("replay", "transcript", "events", "export"):
                op = parts[1]
                needs_fallback = (
                    (
                        op == "replay"
                        and session_result.status_code == 200
                        and isinstance(session_result.body, dict)
                        and session_result.body.get("recovered_sequence") == 0
                    )
                    or (
                        op == "transcript"
                        and session_result.status_code == 404
                    )
                    or (
                        op == "events"
                        and (
                            session_result.status_code == 404
                            or (
                                session_result.status_code == 200
                                and isinstance(session_result.body, dict)
                                and not session_result.body.get("records")
                            )
                        )
                    )
                    or (
                        op == "export"
                        and (
                            session_result.status_code in (404, 409)
                            or (
                                session_result.status_code == 200
                                and isinstance(session_result.body, dict)
                                and not session_result.body.get("events")
                                and not session_result.body.get("steps")
                            )
                        )
                    )
                )
                if needs_fallback:
                    scoped_id = serve_mod._hosted_storage_id(context, parts[0], "session")
                    if scoped_id and scoped_id != parts[0]:
                        alt = dispatch_session_route(
                            facade, f"/v1/sessions/{scoped_id}/{op}", query=query_params,
                        )
                        if alt is not None and alt.status_code == 200 and isinstance(alt.body, dict):
                            if (
                                (op == "replay" and int(alt.body.get("recovered_sequence") or 0) > 0)
                                or op == "transcript"
                                or (op == "events" and bool(alt.body.get("records")))
                                or (
                                    op == "export"
                                    and bool(alt.body.get("events") or alt.body.get("steps"))
                                )
                            ):
                                session_result = alt
        handler._send_json_payload(
            session_result.body, status=session_result.status_code,
        )
        return

    if path == "/v1/jobs" or path.startswith("/v1/jobs/"):
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler, envelope_fn=error_envelope_fn)
            return
        application = default_app_fn()
        stream_job_id = serve_mod._job_subroute_id(path, "/stream")
        result_job_id = serve_mod._job_subroute_id(path, "/result")
        if stream_job_id is not None:
            try:
                after, max_events, max_bytes = serve_mod._job_stream_query(
                    raw_query_of(handler.path)
                )
            except ValueError as error:
                handler._send_json_payload(
                    {"error": {"message": str(error), "type": "invalid_request"}},
                    status=400,
                )
                return
            try:
                page = application.job_registry().stream(
                    stream_job_id,
                    after=OutputWatermark(after),
                    max_events=max_events,
                    max_bytes=max_bytes,
                )
            except KeyError:
                handler._send_not_found()
                return
            handler._send_json_payload({
                "object": "job_output",
                "job_id": stream_job_id,
                "events": [
                    serve_mod._job_output_event_payload(event) for event in page.events
                ],
                "next_watermark": page.next_watermark.sequence,
                "has_more": page.has_more,
                "truncated": page.truncated,
            })
            return
        if result_job_id is not None:
            try:
                record = application.job_registry().collect(result_job_id)
            except KeyError:
                handler._send_not_found()
                return
            except ValueError as error:
                handler._send_json_payload(
                    {"error": {"message": str(error), "type": "conflict"}},
                    status=409,
                )
                return
            handler._send_json_payload({
                "object": "job_result",
                "job_id": result_job_id,
                "status": record.status.value,
                "result": record.result,
                "error": record.error,
                "job": serve_mod._job_record_payload(record),
            })
            return

        service = application.job_service()
        if path == "/v1/jobs":
            query = parse_query(handler.path)
            raw_limit = query.get("limit", ["100"])[-1]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                handler._send_json_payload(
                    {
                        "error": {
                            "message": "limit must be an integer between 1 and 100",
                            "type": "invalid_request",
                        }
                    },
                    status=400,
                )
                return
            if limit < 1 or limit > 100:
                handler._send_json_payload(
                    {
                        "error": {
                            "message": "limit must be an integer between 1 and 100",
                            "type": "invalid_request",
                        }
                    },
                    status=400,
                )
                return
            records = service.list(limit=limit)
            handler._send_json_payload({
                "object": "list",
                "data": [serve_mod._job_record_payload(record) for record in records],
            })
            return
        job_id = serve_mod._job_record_id(path)
        if job_id is None:
            handler._send_not_found()
            return
        try:
            record = service.get(job_id)
        except not_found_errors:
            handler._send_not_found()
            return
        handler._send_json_payload(serve_mod._job_record_payload(record))
        return

    if path == "/v1/models":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        handler._send_json_payload(
            {"object": "list", "data": serve_mod._openai_model_rows()}
        )
        return

    if path == "/v1/admin/updates/status":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler, envelope_fn=error_envelope_fn)
            return
        try:
            payload = update_status_fn()
        except Exception as error:
            logger.error(
                f"update status failed, correlation={handler._correlation()!r}",
                exc_info=True,
            )
            handler.log_error("update status failed: %s", type(error).__name__)
            handler._send_json_payload(
                error_envelope_fn(
                    "INTERNAL",
                    "update status is unavailable",
                    handler._correlation(),
                    retryable=True,
                ),
                status=500,
            )
            return
        handler._send_json_payload(payload)
        return

    if serve_mod._CONTROL_PLANE_FACADE.route(path) is not None:
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler, envelope_fn=error_envelope_fn)
            return
        route = serve_mod._CONTROL_PLANE_FACADE.route(path)
        if serve_mod._CONTROL_PLANE_SERVICE is None:
            handler._send_json_payload({"error": "control_plane_unavailable"}, status=503)
            return
        status, payload = route.render(
            serve_mod._CONTROL_PLANE_SERVICE,
            captured_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        handler._send_json_payload(payload, status=status)
        return

    if serve_mod._A2A_AGENT_CARD_FACADE.route(path) is not None:
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler, envelope_fn=error_envelope_fn)
            return
        base_url = serve_mod._a2a_discovery_base_url()
        if not base_url:
            handler._send_json_payload({"error": "a2a_discovery_unavailable"}, status=503)
            return
        application = default_app_fn()
        registry_factory = application.agent_registry
        if registry_factory is None:
            handler._send_json_payload({"error": "a2a_discovery_unavailable"}, status=503)
            return
        card = serve_mod._A2A_AGENT_CARD_FACADE.card(
            registry_factory().registrations,
            base_url=base_url,
        )
        route = serve_mod._A2A_AGENT_CARD_FACADE.route(path)
        status, payload = route.render(card)
        handler._send_json_payload(payload, status=status)
        return

    if path == "/v1/sonder/capabilities":
        context = handler._request_auth_context()
        if (
            not context.get("authorized")
            and context.get("mode") != "local-open"
            and (
                str(handler.headers.get("Authorization", "") or "").strip()
                or str(handler.headers.get("X-Sonder-Account-Token", "") or "").strip()
            )
        ):
            handler._record_auth_failure("invalid-credentials")
        handler._send_json_payload(serve_mod._capabilities_payload(context))
        return

    if path == "/v1/sonder/whoami":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        handler._send_json_payload(
            serve_mod.server._http_chat_tools().whoami_payload(
                context,
                auth_mode=serve_mod._effective_auth_mode(),
                public_hosting=bool(serve_mod.PUBLIC_HOSTING),
                admin_authorized=serve_mod._admin_authorized(context),
            )
        )
        return

    if path == "/v1/sonder/personas":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        descs = personas_mod.descriptions()
        handler._send_json_payload({
            "default": personas_mod.AUTO,
            "modes": list(personas_mod.MODES),
            "personas": [
                {"name": name, "description": descs.get(name, "")}
                for name in personas_mod.names()
            ],
        })
        return

    if path == "/v1/sonder/status":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        status_query = parse_query(handler.path)
        status_session = str(
            (status_query.get("session") or [""])[0]
            or handler.headers.get("X-Sonder-Session", "")
            or ""
        ).strip()
        status_project = str((status_query.get("project") or [""])[0] or "").strip()
        handler._send_json_payload(
            serve_mod.server._http_chat_tools().sonder_status_payload(
                server=serve_mod.server,
                context=context,
                caps=serve_mod._capabilities_payload(context),
                public_hosting=bool(serve_mod.PUBLIC_HOSTING),
                admin_authorized=serve_mod._admin_authorized(context),
                detail_allowed=serve_mod._execution_feed_detail_allowed(context),
                memory_receiver_configured=(
                    serve_mod._MEMORY_REPLICATION_RECEIVER is not None
                ),
                app_control_binding=serve_mod._APP_CONTROL_BINDING,
                state_home=str(default_home_fn()),
                deployment_payload=lifecycle_get().deployment_payload(),
                build_operational_capabilities=build_operational_capabilities_fn,
                narrate=narrated_status_fn,
                session=status_session,
                project=status_project,
            )
        )
        return

    if path == CLIENT_SCHEMA_ROUTE:
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        status, body = client_schema_response(serve_mod._client_protocol_host())
        handler._send_json_payload(body, status=status)
        return

    if path == "/v1/sonder/feed":
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        handler._send_json_payload(
            serve_mod.server.activity_tracker.live_feed_for_owner(
                serve_mod._feed_request_owner(context)
            )
        )
        return

    if path == LINEAGE_ROUTE:
        context = handler._request_auth_context()
        if not context["authorized"]:
            handler._send_auth_error()
            return
        if not serve_mod._admin_authorized(context):
            _send_admin_forbidden(handler, envelope_fn=error_envelope_fn)
            return
        lineage_result = dispatch_lineage_route(
            default_app_fn().lineage_query, "GET", path, parse_query(handler.path),
        )
        if lineage_result is None:
            handler._send_not_found()
            return
        handler._send_json_payload(
            lineage_result.body,
            status=lineage_result.status_code,
            headers={"Cache-Control": "no-store"},
        )
        return

    if handler._handle_commands_get():
        return
    if handler._handle_approvals_get():
        return
    if handler._handle_permission_mode_get():
        return
    if handler._handle_fanout_get():
        return
    if handler._handle_work_run_request("GET", path):
        return
    handler._send_not_found()


__all__ = [
    "ACCOUNT_READ_BURST",
    "ACCOUNT_READ_MAX_ACCOUNTS",
    "ACCOUNT_READ_REFILL_PER_SECOND",
    "AUTH_THROTTLE_LOG_MAX_CLIENTS",
    "AUTH_THROTTLE_LOG_WINDOW_SECONDS",
    "AccountReadRateLimited",
    "check_get_account_rate_limit",
    "consume_account_read_token",
    "dispatch_authenticated_get",
    "format_serve_log_line",
    "handle_commands_get",
    "handle_compute_inventory_read",
    "handle_generated_model_get",
    "handle_head_request",
    "handle_lifecycle_get",
    "handle_ollama_pool_admin",
    "handle_tool_inventory_read",
    "log_auth_rate_limited",
    "reset_account_read_rate_limit",
    "reset_auth_throttle_log",
    "sanitize_requestline",
    "strip_url_query",
]
