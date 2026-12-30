"""Composition-root wiring for HTTP/MCP chat-tool turns, slash runners, and work-run refusals."""
from __future__ import annotations

import hashlib
import inspect
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import sonder_runtime.adapters.image_generation as _image_generation
from sonder_runtime.adapters.chat_run_backend import ChatRunBackend, resolve_agent_project_scope
from sonder_runtime.adapters.persistence import http_work_runs
from sonder_runtime.adapters.security import permission_receipts, role_tool_policy
from sonder_runtime.adapters.security import powershell_gate as _powershell_gate
from sonder_runtime.application.agents import delegation_runtime as _delegation
from sonder_runtime.application.chat.tool_loop import ChatToolTurn, build_tool_turn_manifest
from sonder_runtime.bootstrap import agent_help_tools as _agent_help_tools
from sonder_runtime.bootstrap import generic_agent_dispatch as _generic_agent_dispatch
from sonder_runtime.domain.agents.delegation import DELEGATION_TOOLS
from sonder_runtime.domain.chat_tools import (
    CORE_CHAT_TOOL_DEFINITIONS,
    ORRERY_PURE_DISCOVERY_TOOLS,
    ChatToolRecord,
    chat_tools_payload,
    parse_tool_arguments,
    preview_tool_arguments,
)
from sonder_runtime.domain import public_policy as _public_policy
from sonder_runtime.domain.cloud_access import LEGACY_ERROR_PREFIX
from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.client_tools import (
    CLIENT_DELEGATABLE_TOOLS,
    CLIENT_DELEGATABLE_TOOL_DEFINITIONS,
    CLIENT_EXEC_HEADER,
    TOOL_BACKEND_CLIENT,
    client_tool_risk,
    client_tools_payload,
    complete_client_run_plan,
    resolve_client_slash_command,
)
from sonder_runtime.interfaces.http.client_tools import DEFAULT_NON_STREAM_HANDOFF_TTL_SECONDS
from sonder_runtime.platform.runtime_threads import run_bounded

_TOOL_CAPABILITY_PROBE_TIMEOUT_SECONDS = 1.5


def slash_run_arguments(
    cmd: str,
    sources: Callable[[], Any],
    extract: Callable[[Any], Any],
) -> dict[str, Any] | None:
    """Extract ``{code, language}`` for any ``/run*`` command (PowerShell or Python)."""
    if cmd not in _powershell_gate.RUN_COMMANDS:
        return None
    fn: Any = _powershell_gate.runnable_arguments
    result = fn(sources(), extract)
    return dict(result) if isinstance(result, Mapping) else None


def audit_mode_transition(
    previous: str,
    current: str,
    *,
    surface: str,
    actor: str,
    confirmed: bool = False,
) -> None:
    permission_receipts.emit_mode_transition(
        previous, current, surface=surface, actor=actor, confirmed=confirmed,
    )


def _model_lookup_key(name: object) -> str:
    text = str(name or "").strip().casefold()
    return text[:-7] if text.endswith(":latest") else text


def _normalized_model_names(raw: object) -> set[str]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        return set()
    names: set[str] = set()
    for item in raw:
        key = _model_lookup_key(item)
        if key:
            names.add(key)
    return names


def _match_supports_tools_mapping(supports: object, keys: set[str]) -> bool | None:
    if not isinstance(supports, Mapping):
        return None
    saw_false = False
    for name, flag in supports.items():
        if _model_lookup_key(name) not in keys or not isinstance(flag, bool):
            continue
        if flag is True:
            return True
        saw_false = True
    return False if saw_false else None


def _pool_cached_tool_support(
    pool: Any,
    candidates: list[str],
    keys: set[str],
) -> bool | None:
    """Tri-state cached tool lookup from ``OLLAMA_POOL`` without performing I/O."""
    if pool is None:
        return None
    saw_false = False
    snapshots_fn = getattr(pool, "snapshots", None)
    if callable(snapshots_fn):
        try:
            for snap in snapshots_fn():
                if getattr(snap, "healthy", True) is False:
                    continue
                verdict = _match_supports_tools_mapping(
                    getattr(snap, "supports_tools", None),
                    keys,
                )
                if verdict is True:
                    return True
                if verdict is False:
                    saw_false = True
        except Exception:
            pass
    if saw_false:
        return False
    lookup_fn = getattr(pool, "model_supports_tools", None)
    if callable(lookup_fn):
        for candidate in candidates:
            try:
                try:
                    result = lookup_fn(candidate, probe=False)
                except TypeError:
                    result = lookup_fn(candidate)
            except Exception:
                continue
            if result is True:
                return True
            if result is False:
                saw_false = True
        if saw_false:
            return False
    return None


def _find_inference_gateways(server: Any) -> list[Any]:
    roots: list[Any] = []
    for direct_attr in ("sonder_inference_gateway", "model_gateway"):
        direct = getattr(server, direct_attr, None)
        if direct is not None:
            roots.append(direct)
    graph = getattr(server, "_APP_GRAPH", None)
    if graph is None and not hasattr(server, "_APP_GRAPH"):
        app_fn = getattr(server, "_application", None)
        if callable(app_fn):
            try:
                graph = app_fn()
            except Exception:
                graph = None
    if graph is None and hasattr(server, "_APP_GRAPH") and getattr(server, "__name__", "") == "server":
        try:
            from sonder_runtime.bootstrap.app import built_default_app

            graph = built_default_app()
        except Exception:
            graph = None
    if graph is not None:
        gw = getattr(graph, "model_gateway", None)
        if gw is not None:
            roots.append(gw)
    found: list[Any] = []
    seen: set[int] = set()
    queue: list[Any] = list(roots)
    while queue:
        cand = queue.pop(0)
        if cand is None or id(cand) in seen:
            continue
        seen.add(id(cand))
        if (
            callable(getattr(cand, "unified_worker_status", None))
            or getattr(cand, "tool_capable_models", None) is not None
        ):
            found.append(cand)
        for map_attr in ("providers", "_providers"):
            providers = getattr(cand, map_attr, None)
            if isinstance(providers, Mapping):
                queue.extend(providers.values())
        for attr in (
            "_inner",
            "inner",
            "_gateway",
            "gateway",
            "_primary",
            "primary",
            "_fallback",
            "fallback",
        ):
            nested = getattr(cand, attr, None)
            if nested is not None and id(nested) not in seen:
                queue.append(nested)
    return found


def _call_unified_worker_status(unified_fn: Callable[..., Any], pool: Any) -> Any:
    try:
        sig = inspect.signature(unified_fn)
        params: Mapping[str, inspect.Parameter] = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True
    kwargs: dict[str, Any] = {}
    if accepts_var_kw or "ollama_pool" in params:
        kwargs["ollama_pool"] = pool
    if "gateway_rows" in params:
        kwargs["gateway_rows"] = []
    try:
        return unified_fn(**kwargs)
    except TypeError:
        return unified_fn()


def _gateway_tool_support(
    server: Any,
    pool: Any,
    keys: set[str],
) -> bool | None:
    """Check attached ``sonder_inference`` gateway(s) for ``tool_capable_models`` / worker flags."""
    saw_false = False
    for gw in _find_inference_gateways(server):
        raw_direct = getattr(gw, "tool_capable_models", None)
        if callable(raw_direct):
            try:
                raw_direct = raw_direct()
            except Exception:
                raw_direct = None
        if keys & _normalized_model_names(raw_direct):
            return True
        unified_fn = getattr(gw, "unified_worker_status", None)
        if not callable(unified_fn):
            continue
        try:
            status = _call_unified_worker_status(unified_fn, pool)
        except Exception:
            continue
        if not isinstance(status, Mapping):
            continue
        if keys & _normalized_model_names(status.get("tool_capable_models")):
            return True
        pool_section = status.get("pool")
        if isinstance(pool_section, Mapping):
            if keys & _normalized_model_names(pool_section.get("tool_capable_models")):
                return True
        workers = status.get("workers")
        if isinstance(workers, Iterable) and not isinstance(workers, (str, bytes)):
            for row in workers:
                if not isinstance(row, Mapping):
                    continue
                if row.get("healthy", True) is False:
                    continue
                verdict = _match_supports_tools_mapping(row.get("supports_tools"), keys)
                if verdict is True:
                    return True
                if verdict is False:
                    saw_false = True
    return False if saw_false else None


def _pool_has_unprobed_snapshots(pool: Any) -> bool:
    snapshots_fn = getattr(pool, "snapshots", None)
    if not callable(snapshots_fn):
        return False
    try:
        snaps = list(snapshots_fn())
    except Exception:
        return False
    if not snaps:
        return True
    for snap in snaps:
        if getattr(snap, "healthy", True) is False:
            continue
        supports = getattr(snap, "supports_tools", None)
        if not isinstance(supports, Mapping) or not supports:
            return True
        if getattr(snap, "capabilities_stale", False) is True:
            return True
    return False


def _probe_pool_tool_support(
    pool: Any,
    candidates: list[str],
    keys: set[str],
) -> tuple[bool | None, bool]:
    """Run a bounded cached capability probe on ``pool``; return ``(verdict, probed)``."""
    if pool is None:
        return None, False
    lookup_fn = getattr(pool, "model_supports_tools", None)
    if callable(lookup_fn):
        can_probe = bool(getattr(pool, "has_capability_prober", True))
        if not can_probe:
            return None, False
        saw_false = False
        probed = False
        for candidate in candidates:
            try:
                try:
                    result = lookup_fn(
                        candidate,
                        probe=True,
                        probe_timeout=_TOOL_CAPABILITY_PROBE_TIMEOUT_SECONDS,
                    )
                except TypeError:
                    try:
                        result = lookup_fn(candidate, probe=True)
                    except TypeError:
                        result = lookup_fn(candidate)
                probed = True
            except Exception:
                continue
            if result is True:
                return True, True
            if result is False:
                saw_false = True
        return (False if saw_false else None), probed
    refresh_fn = getattr(pool, "refresh_capabilities", None)
    if callable(refresh_fn) and _pool_has_unprobed_snapshots(pool):
        try:
            run_bounded(
                lambda: refresh_fn(),
                _TOOL_CAPABILITY_PROBE_TIMEOUT_SECONDS,
                name="sonder-chat-tools-pool-refresh",
            )
        except Exception:
            pass
        return _pool_cached_tool_support(pool, candidates, keys), True
    return None, False


def _model_supports_tools(server: Any, model: str) -> bool:
    candidates: list[str] = []
    raw_model = str(model or "").strip()
    if raw_model:
        candidates.append(raw_model)
    resolve_fn = getattr(server, "_serve_target", None)
    if callable(resolve_fn) and raw_model:
        try:
            try:
                resolved = resolve_fn(raw_model, False)
            except TypeError:
                resolved = resolve_fn(raw_model)
            resolved_name = resolved[0] if isinstance(resolved, tuple) and resolved else resolved
            if isinstance(resolved_name, str) and resolved_name.strip() and resolved_name.strip() not in candidates:
                candidates.append(resolved_name.strip())
        except Exception:
            pass
    keys = {_model_lookup_key(c) for c in candidates if _model_lookup_key(c)}
    if not keys:
        return False
    extra_models = {
        _model_lookup_key(item)
        for item in str(os.environ.get("SONDER_CHAT_TOOL_MODELS", "") or "").split(",")
        if item.strip()
    }
    if keys & extra_models:
        return True
    try:
        pool = getattr(server, "OLLAMA_POOL", None)
    except DependencyUnavailable:
        pool = None
    cached_verdict = _pool_cached_tool_support(pool, candidates, keys)
    if cached_verdict is not None:
        return cached_verdict
    gateway_verdict = _gateway_tool_support(server, pool, keys)
    if gateway_verdict is not None:
        return gateway_verdict
    if bool(getattr(pool, "enabled", False)):
        probed_verdict, probed = _probe_pool_tool_support(pool, candidates, keys)
        if probed_verdict is not None:
            return probed_verdict
        if probed:
            return False
    try:
        records_fn = getattr(server, "_runtime_installed_model_records", None)
        has_cap_fn = getattr(server, "_runtime_model_has_capability", None)
    except DependencyUnavailable:
        return False
    if not callable(records_fn) or not callable(has_cap_fn):
        return False
    try:
        records = records_fn()
        if any(bool(has_cap_fn(c, "tools", records)) for c in candidates):
            return True
        configured_backend = str(os.environ.get("SONDER_MODEL_BACKEND", "") or "").strip().lower()
        if configured_backend in {"sonder-inference", "sonder_inference"} and isinstance(records, Mapping):
            for rec_name, rec_val in records.items():
                if _model_lookup_key(rec_name) not in keys or not isinstance(rec_val, Mapping):
                    continue
                sonder_ext = rec_val.get("sonder")
                if not isinstance(sonder_ext, Mapping):
                    continue
                if (
                    sonder_ext.get("tool_calling") is True
                    or sonder_ext.get("prompt_injected_tools_ready") is True
                    or sonder_ext.get("server_prompt_injected_tools") is True
                ):
                    return True
                posture = sonder_ext.get("tool_calling_posture")
                if isinstance(posture, Mapping) and (
                    posture.get("native_tools") is True
                    or posture.get("server_prompt_injected_tools") is True
                ):
                    return True
                features = sonder_ext.get("features")
                if isinstance(features, Mapping) and features.get("tool_calling") is True:
                    return True
        return False
    except Exception:
        return False


def _container_running(server: Any = None) -> bool:
    try:
        runner = getattr(server, "code_runner", None) if server is not None else None
        fn: Any = getattr(runner, "container_enabled", None) if runner is not None else None
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def _sse_comment_writer(
    handler: Any,
    explicit_fn: Callable[[], None] | None = None,
) -> Callable[[], None] | None:
    """Return an SSE heartbeat comment writer safe to call during broker waits."""
    if explicit_fn is not None:
        return explicit_fn
    early = getattr(handler, "_early_stream", None)
    wfile = getattr(handler, "wfile", None)
    if early is None or wfile is None:
        return None

    def _write_comment() -> None:
        if early.client_gone:
            return
        with early.lock:
            if early.client_gone:
                return
            try:
                wfile.write(b": keep-alive\n\n")
                flush = getattr(wfile, "flush", None)
                if callable(flush):
                    flush()
            except (OSError, ValueError):
                early.client_gone = True

    return _write_comment


def _wait_for_client_result(
    broker: Any,
    call_id: str,
    *,
    timeout_seconds: float | None = None,
    heartbeat_interval: float = 5.0,
    on_wait: Callable[[], None] | None = None,
    is_aborted: Callable[[], bool] | None = None,
) -> Any:
    """Invoke ``broker.wait_for_result`` forwarding supported abort/heartbeat kwargs."""
    wait_fn = broker.wait_for_result
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(wait_fn)
        params: Mapping[str, inspect.Parameter] = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True
    if timeout_seconds is not None and (accepts_var_kw or "timeout_seconds" in params):
        kwargs["timeout_seconds"] = timeout_seconds
    if accepts_var_kw or "heartbeat_interval" in params:
        kwargs["heartbeat_interval"] = heartbeat_interval
    if on_wait is not None and (accepts_var_kw or "on_wait" in params):
        kwargs["on_wait"] = on_wait
    if is_aborted is not None and (accepts_var_kw or "is_aborted" in params):
        kwargs["is_aborted"] = is_aborted
    return wait_fn(call_id, **kwargs)


def _deny_host_dispatch(tool_name: str, *_args: Any, **_kwargs: Any) -> str:
    msg = (
        f"{LEGACY_ERROR_PREFIX} HOST POLICY: host tool '{tool_name}' is unavailable on a "
        "client-execution-only turn."
    )
    return msg


def _mcp_catalog(mcp: Any) -> Mapping[str, Any]:
    fn: Any = _agent_help_tools.catalog_for
    result = fn(mcp)
    return dict(result) if isinstance(result, Mapping) else {}


def _dynamic_blocked_tools(server: Any, account_blocked: frozenset[str] = frozenset()) -> frozenset[str]:
    """Operator, admin, direct-only, and recursive entrypoints never dynamically admitted."""
    return (
        frozenset(getattr(server, "_AGENT_SYSTEM_OPERATOR_TOOLS", ()))
        | account_blocked
        | (_generic_agent_dispatch.RECURSIVE_ENTRYPOINTS - DELEGATION_TOOLS)
        | _generic_agent_dispatch.ADMIN_NAMES
        | _generic_agent_dispatch.DIRECT_ONLY_NAMES
    )


def _plan_allows_tool(permission_policy: Any, name: str) -> bool:
    """Return True iff ``name`` is permitted in read-only ``plan`` mode."""
    try:
        decision = permission_policy.decide(name, interactive=False, record=False)
        if (
            name in ORRERY_PURE_DISCOVERY_TOOLS
            and getattr(decision, "risk", "") == "unclassified"
            and getattr(decision, "source", "") in {"unclassified", "mode"}
        ):
            decision = permission_policy.decide("tool_help", interactive=False, record=False)
        return bool(getattr(decision, "allowed", False))
    except Exception:
        return False


def build_http_chat_tool_turn(
    *,
    server: Any,
    permission_policy: Any,
    handler: Any,
    chunk_fn: Callable[..., str],
    write_tool_chunk_fn: Callable[..., bool] | None = None,
    wait_for_approval_fn: Callable[..., str] | None = None,
    model: str,
    project: str,
    stream: bool,
    authorized_tools: bool,
    write_agent_chunk_fn: Callable[..., bool] | None = None,
    write_agent_board_chunk_fn: Callable[..., bool] | None = None,
    stream_module: Any = None,
    wait_timeout_seconds: float = 120.0,
    allow_system_tools: bool = False,
    client_exec: bool = False,
    client_broker: Any = None,
    client_principal: str = "",
    client_session: str = "",
    write_sse_comment_fn: Callable[[], None] | None = None,
    account_scope: str | None = None,
) -> ChatToolTurn | None:
    """Build a ``ChatToolTurn`` for an HTTP chat completion if enabled and capable."""
    if stream_module is not None:
        write_tool_chunk_fn = write_tool_chunk_fn or getattr(stream_module, "write_tool_chunk", None)
        write_agent_chunk_fn = write_agent_chunk_fn or getattr(stream_module, "write_agent_chunk", None)
        write_agent_board_chunk_fn = write_agent_board_chunk_fn or getattr(stream_module, "write_agent_board_chunk", None)
        wait_for_approval_fn = wait_for_approval_fn or getattr(stream_module, "wait_for_approval", None)
    flag = str(os.environ.get("SONDER_CHAT_TOOLS", "1")).strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return None
    use_client_exec = bool(client_exec and client_broker is not None)
    if not authorized_tools and not use_client_exec:
        return None
    from sonder_runtime.adapters import reference_lookup_lanes as _ref_lookup
    if _ref_lookup.lookup_turn(model):
        return None
    try:
        mode = str(permission_policy.current_mode() or "")
    except Exception:
        mode = ""
    if not _model_supports_tools(server, model):
        return None
    depth = _delegation.current_depth()
    account_blocked = (
        frozenset(getattr(server, "_ACCOUNT_SCOPED_AGENT_BLOCKED_TOOLS", ()))
        if account_scope is not None
        else frozenset()
    )
    if use_client_exec and not authorized_tools:
        admitted = [item.name for item in CLIENT_DELEGATABLE_TOOL_DEFINITIONS]
        tools_payload = client_tools_payload()
        turn_client_tools = CLIENT_DELEGATABLE_TOOLS
    elif use_client_exec:
        admitted_core = [
            item.name for item in CORE_CHAT_TOOL_DEFINITIONS
            if not role_tool_policy.agent_refusal(item.name)
            and item.name not in account_blocked
            and (depth == 0 or item.name not in DELEGATION_TOOLS)
            and (mode != "plan" or _plan_allows_tool(permission_policy, item.name))
        ]
        admitted = list(dict.fromkeys([*admitted_core, *(d.name for d in CLIENT_DELEGATABLE_TOOL_DEFINITIONS)]))
        core_non_client = [
            item.to_ollama_tool()
            for item in CORE_CHAT_TOOL_DEFINITIONS
            if item.name in admitted_core and item.name not in CLIENT_DELEGATABLE_TOOLS
        ]
        tools_payload = [*client_tools_payload(), *core_non_client]
        turn_client_tools = CLIENT_DELEGATABLE_TOOLS
    else:
        admitted = [
            item.name for item in CORE_CHAT_TOOL_DEFINITIONS
            if not role_tool_policy.agent_refusal(item.name)
            and item.name not in account_blocked
            and (depth == 0 or item.name not in DELEGATION_TOOLS)
            and (mode != "plan" or _plan_allows_tool(permission_policy, item.name))
        ]
        tools_payload = chat_tools_payload(allowed_names=admitted, depth=depth)
        turn_client_tools = frozenset()
    if not admitted:
        return None
    container_active = _container_running(server) if authorized_tools else False
    manifest = build_tool_turn_manifest(
        admitted_tools=admitted,
        user_run_command=bool(authorized_tools and mode != "plan"),
        mode=("manual" if use_client_exec and not authorized_tools else (mode or "manual")),
        container_active=container_active,
        dynamic_discovery=bool(authorized_tools and "tool_search" in admitted),
        image_generation_configured=_image_generation.is_image_generation_configured(),
    )
    resolved_project_root = ""
    if authorized_tools and project:
        resolver = getattr(server, "served_work_project", None)
        if callable(resolver):
            try:
                resolved_project_root = str(resolver(project) or "")
            except Exception:
                resolved_project_root = ""
    blocked_tools = _dynamic_blocked_tools(server, account_blocked)
    if authorized_tools and account_scope is not None:
        boundary_fn = getattr(server, "scoped_task_account_boundary", None)

        def _scoped_host_dispatch(*args: Any, **kwargs: Any) -> str:
            if callable(boundary_fn):
                with boundary_fn(account_scope):
                    return str(server._agent_dispatch(*args, **kwargs))
            return str(server._agent_dispatch(*args, **kwargs))

        dispatch_fn: Callable[..., str] = _scoped_host_dispatch
    else:
        dispatch_fn = server._agent_dispatch if authorized_tools else _deny_host_dispatch
    backend = ChatRunBackend(
        dispatch_agent_tool=dispatch_fn,
        catalog_provider=(lambda: _mcp_catalog(server.mcp)) if authorized_tools else (lambda: {}),
        permission_policy=permission_policy,
        blocked_tools=blocked_tools,
        container_active=lambda: container_active,
        project_root=resolved_project_root,
    )
    early = getattr(handler, "_early_stream", None)
    iid = str(getattr(early, "completion_id", "") or "") or uuid.uuid4().hex[:12]

    def on_event(payload: dict[str, Any]) -> None:
        if stream and write_tool_chunk_fn is not None:
            write_tool_chunk_fn(handler, chunk_fn, iid=iid, model=model, payload=payload)

    def on_agent_ev(payload: dict[str, Any]) -> None:
        if stream and write_agent_chunk_fn is not None:
            write_agent_chunk_fn(handler, chunk_fn, iid=iid, model=model, payload=payload)

    def on_board_ev(payload: dict[str, Any]) -> None:
        if stream and write_agent_board_chunk_fn is not None:
            write_agent_board_chunk_fn(handler, chunk_fn, iid=iid, model=model, payload=payload)

    handoffs: list[dict[str, Any]] = []

    def delegate_client(tool_name: str, args: dict[str, Any]) -> tuple[str, ChatToolRecord]:
        """Run one tool on the caller's PC.

        Streamed: wait in this turn for the client's posted result and give it
        to the model. Non-streamed: a one-way handoff. The turn ends with the
        call in ``sonder_receipt.client_tool_handoff``; the result endpoint
        still validates and records the client's outcome, but the server does
        not feed that posted result back to the model in this turn or the next --
        a client that wants the model to see it sends it in its next message.
        """
        call = client_broker.create_call(
            principal=client_principal,
            session=client_session,
            tool=tool_name,
            args=args,
            risk=client_tool_risk(tool_name),
            timeout_seconds=wait_timeout_seconds if stream else DEFAULT_NON_STREAM_HANDOFF_TTL_SECONDS,
            mode="stream" if stream else "handoff",
        )
        if not stream:
            handoffs.append(call.handoff_metadata())
            record = ChatToolRecord(
                call_id=call.call_id,
                tool=tool_name,
                status="awaiting_client_result",
                backend=TOOL_BACKEND_CLIENT,
                reason="non-stream client execution handoff",
            )
            msg = (
                f"CLIENT TOOL HANDOFF ({call.call_id}): tool '{tool_name}' requires execution on "
                f"the client PC (result endpoint /v1/client-tools/{call.call_id}/result). "
                "Its result is not returned to you in this turn. Stop calling tools and "
                "report the pending client handoff."
            )
            return msg, record
        on_event(call.sse_event("awaiting_client_result"))
        outcome = _wait_for_client_result(
            client_broker,
            call.call_id,
            timeout_seconds=wait_timeout_seconds,
            heartbeat_interval=5.0,
            on_wait=_sse_comment_writer(handler, write_sse_comment_fn),
            is_aborted=(lambda: bool(early.client_gone)) if early is not None else None,
        )
        on_event(call.sse_event(outcome.status))
        if outcome.denied:
            obs = f"CLIENT TOOL DENIED: user declined {tool_name} ({call.call_id})."
            if outcome.error:
                obs += f" {outcome.error}"
        elif outcome.ok:
            obs = outcome.output or "(no output)"
        else:
            obs = f"CLIENT TOOL ERROR ({outcome.status}): {outcome.error or outcome.output or 'failed'}"
        record = ChatToolRecord(
            call_id=call.call_id,
            tool=tool_name,
            status=outcome.status,
            backend=TOOL_BACKEND_CLIENT,
            duration_ms=outcome.elapsed_ms,
            stdout_preview=outcome.output[:240] if outcome.ok else "",
            stderr_preview=outcome.error[:240] if not outcome.ok else "",
            reason=outcome.error[:200] if not outcome.ok else "",
        )
        return obs, record
    def wait_hook(tool_name: str, call_id: str, _decision: Any, preview: dict[str, Any]) -> str:
        ledger = permission_policy.approval_ledger()
        if ledger is None:
            return "expired"
        pending = None
        try:
            pending = ledger.resolve_call(call_id)
        except Exception:
            pending = None
        digest = (
            str(getattr(pending, "digest", "") or "")
            or str(server.permission_modes.call_digest(tool_name, preview.get("arguments") or {}))
        )
        if wait_for_approval_fn is None:
            return "expired"
        return wait_for_approval_fn(
            ledger,
            tool_name,
            digest,
            call_id,
            timeout_seconds=wait_timeout_seconds,
            is_aborted=(lambda: bool(early.client_gone)) if early is not None else None,
        )

    return ChatToolTurn(
        manifest=manifest,
        tools_payload=tools_payload,
        backend=backend,
        permission_policy=permission_policy,
        blocked_tools=blocked_tools,
        on_tool_event=on_event if (stream and write_tool_chunk_fn is not None) else None,
        on_agent_event=on_agent_ev if (stream and write_agent_chunk_fn is not None) else None,
        on_board_event=on_board_ev if (stream and write_agent_board_chunk_fn is not None) else None,
        wait_for_approval=wait_hook if (stream and wait_for_approval_fn is not None) else None,
        is_aborted=(lambda: bool(early.client_gone)) if early is not None else None,
        role_refusal=role_tool_policy.agent_refusal,
        allow_system_tools=allow_system_tools and authorized_tools and account_scope is None,
        allow_dynamic_catalog=bool(authorized_tools),
        client_exec_tools=turn_client_tools,
        client_exec_only=bool(use_client_exec and not authorized_tools),
        delegate_client_tool=delegate_client if use_client_exec else None,
        client_handoffs=handoffs,
    )


def account_default_project(context: Mapping[str, Any] | None, principal: str) -> str:
    """Return an isolated per-account fallback project namespace for slash commands."""
    if not (context or {}).get("account"):
        return ""
    material = "default-project\0" + str(principal or "")
    return "http-project-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def auth_response_extra_fields(
    account: Mapping[str, Any] | None,
    *,
    public_hosting: bool,
) -> dict[str, Any]:
    role = str((account or {}).get("role") or "user").strip().lower()
    return {
        "role": role,
        "public_hosting": bool(public_hosting),
        "client_exec_supported": True,
        "allowed_features": _public_policy.allowed_features_for_role(
            role,
            public_hosting=bool(public_hosting),
            client_exec_supported=True,
        ),
    }


def _feature_role(role: str, account: Any) -> str:
    """The role whose features a caller holds: an account's API key never holds
    admin (``admin_auth.require``), so an admin account's key gets a developer's."""
    if role == "admin" and isinstance(account, Mapping) and account.get("via_api_key"):
        return "developer"
    return role


def capabilities_payload(
    context: Mapping[str, Any] | None,
    *,
    auth_mode: str,
    public_hosting: bool,
    allow_registration: bool,
    require_account: bool,
    admin_authorized: bool,
) -> dict[str, Any]:
    authorized = bool(isinstance(context, Mapping) and context.get("authorized"))
    account = (context or {}).get("account") if authorized else None
    role = ""
    if authorized and isinstance(account, Mapping) and account.get("role"):
        role = str(account.get("role")).strip().lower()
    elif authorized:
        role = "admin" if admin_authorized else "user"
    effective_role = _feature_role(role, account) or ("admin" if auth_mode == "local-open" else "user")
    from sonder_runtime.adapters.security.permission_policy import permission_policy as _perm_policy

    payload: dict[str, Any] = {
        "object": "capabilities",
        "auth_mode": auth_mode,
        "public_hosting": bool(public_hosting),
        "registration_enabled": bool(allow_registration or public_hosting),
        "require_account": bool(require_account or auth_mode in ("account", "both")),
        "client_exec_supported": True,
        "client_exec_header": CLIENT_EXEC_HEADER,
        "client_result_endpoint": "/v1/client-tools/{call_id}/result",
        "client_delegatable_tools": sorted(CLIENT_DELEGATABLE_TOOLS),
        "client_owns_tool_policy": True,
        "host_bypass_allowed": bool(effective_role == "admin"),
        "unattended_refused_risks": sorted(_perm_policy.unattended_refused_risks()),
        "allowed_features": _public_policy.allowed_features_for_role(
            effective_role,
            public_hosting=bool(public_hosting),
            client_exec_supported=True,
        ),
    }
    if role:
        payload["role"] = role
    if authorized and isinstance(account, Mapping) and account.get("username"):
        payload["username"] = str(account["username"])
    return payload


def whoami_payload(
    context: Mapping[str, Any] | None,
    *,
    auth_mode: str,
    public_hosting: bool,
    admin_authorized: bool,
) -> dict[str, Any]:
    account = dict((context or {}).get("account") or {})
    role = str(account.get("role") or ("admin" if admin_authorized else "user")).strip().lower()
    feature_role = _feature_role(role, account)
    return {
        "ok": True,
        "username": str(account.get("username") or ""),
        "role": role,
        "auth_mode": auth_mode,
        "public_hosting": bool(public_hosting),
        "client_exec_supported": True,
        "host_bypass_allowed": bool(feature_role == "admin"),
        "allowed_features": _public_policy.allowed_features_for_role(
            feature_role,
            public_hosting=bool(public_hosting),
            client_exec_supported=True,
        ),
        "account": account,
    }


def negotiate_client_exec(
    req: Mapping[str, Any],
    headers: Any,
    *,
    public_hosting: bool,
    restricted_role: str | None,
) -> tuple[bool, str | None]:
    """Validate and resolve ``(client_exec, validation_error)`` for a chat request."""
    raw_client_tools = req.get("client_tools")
    if raw_client_tools is not None and not isinstance(raw_client_tools, bool):
        return False, "client_tools must be a boolean"
    header_val = str(headers.get(CLIENT_EXEC_HEADER, "") or "").strip().lower()
    if raw_client_tools is False or header_val in ("0", "false", "no", "off"):
        return False, None
    if raw_client_tools is True or header_val in ("1", "true", "yes", "on"):
        return True, None
    return bool(public_hosting and restricted_role is not None), None


def resolve_client_slash_for_request(
    prompt: str,
    *,
    client_exec: bool,
    model_operation: str,
) -> Any:
    if not client_exec or model_operation == "responses":
        return None
    return resolve_client_slash_command(prompt)


def run_client_slash_turn(
    handler: Any,
    plan: Any,
    *,
    broker: Any,
    principal: str,
    session: str,
    model: str,
    stream: bool,
    chunk_fn: Callable[..., str],
    write_tool_chunk_fn: Callable[..., bool],
    slash_records: list[dict[str, Any]],
    slash_handoffs: list[dict[str, Any]],
    write_sse_comment_fn: Callable[[], None] | None = None,
    wait_timeout_seconds: float | None = None,
    prompt: str | None = None,
    run_sources: Callable[[], Iterable[str]] | None = None,
    extract_runnable: Callable[[str], Mapping[str, Any] | None] | None = None,
) -> tuple[str, str | None]:
    """Execute one client-delegatable slash command via ``ClientToolBroker``."""
    if plan.tool == "run_code" and prompt is not None:
        if extract_runnable is None:
            return "Client code extraction is unavailable.", None

        def sources() -> Iterable[str]:
            if run_sources is not None:
                yield from run_sources()

        plan, error = complete_client_run_plan(
            plan, prompt, sources=sources(), extract=extract_runnable,
        )
        if error:
            return error, None
    call = broker.create_call(
        principal=principal,
        session=session,
        tool=plan.tool,
        args=plan.args,
        risk=plan.risk,
        mode="stream" if stream else "handoff",
    )
    if not stream:
        slash_handoffs.append(call.handoff_metadata())
        reply = (
            f"Client execution required for /{plan.tool} "
            f"(call_id {call.call_id}). Submit result to "
            f"/v1/client-tools/{call.call_id}/result."
        )
        return reply, None
    response_iid: str | None = None
    handler._begin_early_stream(model)
    try:
        early = getattr(handler, "_early_stream", None)
        iid = str(getattr(early, "completion_id", "") or "") or uuid.uuid4().hex[:12]
        write_tool_chunk_fn(
            handler, chunk_fn, iid=iid, model=model,
            payload=call.sse_event("awaiting_client_result"),
        )
        outcome = _wait_for_client_result(
            broker,
            call.call_id,
            timeout_seconds=wait_timeout_seconds,
            heartbeat_interval=5.0,
            on_wait=_sse_comment_writer(handler, write_sse_comment_fn),
            is_aborted=(lambda: bool(early.client_gone)) if early is not None else None,
        )
        write_tool_chunk_fn(
            handler, chunk_fn, iid=iid, model=model,
            payload=call.sse_event(outcome.status),
        )
        response_iid = iid
    finally:
        handler._pause_early_stream()
    if outcome.denied:
        reply = f"Client declined {plan.tool} ({call.call_id})."
        if outcome.error:
            reply += f" {outcome.error}"
    elif outcome.ok:
        reply = outcome.output or "(no output)"
    else:
        reply = f"Client tool error ({outcome.status}): {outcome.error or outcome.output or 'failed'}"
    slash_records.append({
        "call_id": call.call_id,
        "tool": plan.tool,
        "status": outcome.status,
        "backend": TOOL_BACKEND_CLIENT,
        "duration_ms": outcome.elapsed_ms,
    })
    return reply, response_iid


def sonder_status_payload(
    *,
    server: Any,
    context: Mapping[str, Any],
    caps: Mapping[str, Any],
    public_hosting: bool,
    admin_authorized: bool,
    detail_allowed: bool,
    memory_receiver_configured: bool,
    app_control_binding: Any,
    state_home: str,
    deployment_payload: Any,
    build_operational_capabilities: Callable[..., Any],
    narrate: Callable[[dict[str, Any]], Any],
    session: str = "",
    project: str = "",
) -> Any:
    """Build the ``GET /v1/sonder/status`` payload for restricted or admin callers."""
    account = context.get("account") or {}
    models = [
        {"id": "sonder", "owned_by": "local"},
        *[
            {
                "id": tier_name,
                "owned_by": "cloud" if server._is_cloud_tier(tier_name, model) else "local",
            }
            for tier_name, model in server.available_tiers().items()
        ],
    ]
    if not admin_authorized:
        return {
            "status": "restricted",
            "account": account,
            "public_hosting": bool(public_hosting),
            "client_exec_supported": True,
            "allowed_features": caps["allowed_features"],
            "capabilities": caps,
            "models": models,
            "operational": {
                "available": False,
                "reason": "host-wide diagnostics require administrator authorization",
            },
        }
    agents = server.master_orchestrator.snapshot()
    activity_source = server.activity_tracker.snapshot()
    activity = server.activity_tracker.public_snapshot(
        activity_source, include_detail=detail_allowed,
    )
    from sonder_runtime.bootstrap.app import default_app

    application: Any = default_app()
    memory_replication_service = getattr(application, "memory_replication", None)
    memory_replication_status = (
        memory_replication_service.status()
        if memory_replication_service is not None
        else None
    )
    fixed_peer_artifact_copy_configured = False
    artifact_availability = getattr(application, "_artifact_mobility_available", None)
    if callable(artifact_availability):
        try:
            fixed_peer_artifact_copy_configured = bool(artifact_availability())
        except Exception:
            fixed_peer_artifact_copy_configured = False
    try:
        inference_pool_status = server.OLLAMA_POOL.summary()
    except Exception:
        inference_pool_status = None
    payload: dict[str, Any] = {
        "status": server.status(),
        "providers": list(application.provider_health_data()),
        "stats": server.sonder_stats(),
        "learn_tiers": server.learn_tiers(),
        "improvements": server.system_improvement_report(),
        "context": (
            server.context_health_data(session=session, project=project)
            if (session or project)
            else server.context_health_data()
        ),
        "context_policy": server.context_policy.policy(server.SESSION_NUM_CTX),
        "agents": agents,
        "execution": server.execution_status_data(
            agents, activity_source, include_detail=detail_allowed,
        ),
        "autopilot": server.autopilot_controller.snapshot(),
        "runtime_policy": server.runtime_policy_data(),
        "selfmod": server.selfmod.status_data(),
        "mcp_runtime": server.mcp_runtime_data(),
        "npu_fallback": server.npu_fallback_status_data(),
        "learning_health": server.learning_health_data(),
        "memory_replication": memory_replication_status,
        "operational_capabilities": build_operational_capabilities(
            config=getattr(application, "config", None),
            inference_pool_status=inference_pool_status,
            memory_receiver_configured=memory_receiver_configured,
            memory_replication_status=memory_replication_status,
            managed_work_configured=(
                app_control_binding is not None
                and getattr(app_control_binding, "_work_binding", None) is not None
            ),
            fixed_peer_artifact_copy_configured=fixed_peer_artifact_copy_configured,
        ),
        "activity": activity,
        "db_path": getattr(server, "_DB_PATH", ""),
        "state_home": state_home,
        "deployment": deployment_payload,
        "account": account,
        "public_hosting": bool(public_hosting),
        "client_exec_supported": True,
        "allowed_features": caps["allowed_features"],
        "capabilities": caps,
        "models": models,
    }
    return narrate(payload)


def maybe_open_mcp_chat_tool_turn(
    *,
    server: Any,
    permission_policy: Any,
    model: str,
    cloud: bool,
    project: str,
) -> ChatToolTurn | None:
    """Open a ``ChatToolTurn`` for MCP ``sonder()`` when model supports native tools."""
    flag = str(os.environ.get("SONDER_CHAT_TOOLS", "1")).strip().lower()
    if flag in {"0", "false", "no", "off"} or cloud:
        return None
    from sonder_runtime.adapters import reference_lookup_lanes as _ref_lookup
    if _ref_lookup.lookup_turn(model):
        return None
    try:
        mode = str(permission_policy.current_mode() or "")
    except Exception:
        mode = ""
    if not _model_supports_tools(server, model):
        return None
    depth = _delegation.current_depth()
    admitted = [
        item.name for item in CORE_CHAT_TOOL_DEFINITIONS
        if not role_tool_policy.agent_refusal(item.name)
        and (depth == 0 or item.name not in DELEGATION_TOOLS)
        and (mode != "plan" or _plan_allows_tool(permission_policy, item.name))
    ]
    if not admitted:
        return None
    container_active = _container_running(server)
    manifest = build_tool_turn_manifest(
        admitted_tools=admitted,
        user_run_command=(mode != "plan"),
        mode=mode or "manual",
        container_active=container_active,
        dynamic_discovery=("tool_search" in admitted),
        image_generation_configured=_image_generation.is_image_generation_configured(),
    )
    resolved_project_root, _ = resolve_agent_project_scope(project)
    blocked_tools = _dynamic_blocked_tools(server)
    backend = ChatRunBackend(
        dispatch_agent_tool=server._agent_dispatch,
        catalog_provider=lambda: _mcp_catalog(server.mcp),
        permission_policy=permission_policy,
        blocked_tools=blocked_tools,
        container_active=lambda: container_active,
        project_root=resolved_project_root,
    )
    return ChatToolTurn(
        manifest=manifest,
        tools_payload=chat_tools_payload(allowed_names=admitted, depth=depth),
        backend=backend,
        permission_policy=permission_policy,
        blocked_tools=blocked_tools,
        role_refusal=role_tool_policy.agent_refusal,
        allow_dynamic_catalog=True,
    )


def record_work_run_pending_refusal(
    run_id: str,
    decision: Any,
    tool_name: str,
    arguments: Mapping[str, Any] | str | None,
    *,
    refusal_receipt_fn: Callable[..., dict[str, Any] | None],
    mode_label: str = "",
    modes_allowing: tuple[str, ...] | list[str] = (),
) -> None:
    """Record ``pending_refusal`` onto the active ``http_work_runs`` row if ``run_id`` is set."""
    if not run_id:
        return
    receipt = refusal_receipt_fn(decision, mode_label=mode_label, modes_allowing=modes_allowing)
    if receipt is None:
        return
    parsed_args = arguments if isinstance(arguments, Mapping) else parse_tool_arguments(arguments)
    preview = preview_tool_arguments(tool_name, parsed_args)
    receipt.update({
        "detail": preview["detail"],
        "detail_truncated": preview["detail_truncated"],
        "detail_chars": preview["detail_chars"],
        "bidi_warning": preview["bidi_warning"],
        "bidi_chars": preview["bidi_chars"],
    })
    try:
        http_work_runs.set_narration(run_id, pending_refusal=receipt)
    except Exception:
        pass


def clear_work_run_pending_refusal(run_id: str) -> None:
    """Clear any ``pending_refusal`` once an operator approves or a run resumes."""
    if not run_id:
        return
    try:
        http_work_runs.set_narration(run_id, clear_pending_refusal=True)
    except Exception:
        pass


__all__ = [
    "audit_mode_transition",
    "build_http_chat_tool_turn",
    "clear_work_run_pending_refusal",
    "maybe_open_mcp_chat_tool_turn",
    "record_work_run_pending_refusal",
    "slash_run_arguments",
]
