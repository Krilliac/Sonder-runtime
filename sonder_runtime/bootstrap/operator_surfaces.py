"""Pure operator-surface helpers for retained-agent mailboxes, pools, and MCP manifests."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

MAX_RETAINED_LIST_LIMIT = 100
MAX_RETAINED_RECEIVE_LIMIT = 32
MAX_RETAINED_MESSAGE_CHARS = 8000
_REDACTION_UNAVAILABLE = "[redaction unavailable]"


def default_scrubber(
    *, config: Any = None, redact: Callable[[str], str] | None = None,
) -> Callable[[str], str]:
    """Return a fail-closed string scrubber using ``redact`` or config redactor."""
    if redact is not None:
        def _custom(text: str) -> str:
            try:
                return str(redact(str(text)))
            except Exception:
                return _REDACTION_UNAVAILABLE
        return _custom
    try:
        from ..platform.logging import redactor_for_config
        redactor = redactor_for_config(config)

        def _cfg_scrub(text: str) -> str:
            try:
                return str(redactor.redact(str(text)))
            except Exception:
                return _REDACTION_UNAVAILABLE
        return _cfg_scrub
    except Exception:
        return lambda _text: _REDACTION_UNAVAILABLE


def scrub_refresh_results(
    raw_results: Any,
    *,
    config: Any = None,
    redact: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Scrub every key and string value in a pool ``refresh_inventory`` result."""
    if raw_results is None:
        return None
    scrub = default_scrubber(config=config, redact=redact)
    if not isinstance(raw_results, Mapping):
        return {"result": scrub(str(raw_results))}
    out: dict[str, Any] = {}
    for key, value in raw_results.items():
        safe_key = scrub(str(key))
        out[safe_key] = scrub(str(value)) if isinstance(value, str) else value
    return out


def redact_retained_message_preview(
    text: str,
    *,
    limit: int = 240,
    config: Any = None,
    redact: Callable[[str], str] | None = None,
) -> str:
    """Return a bounded, fail-closed credential-redacted single-line preview."""
    raw = str(text or "")
    scrub = default_scrubber(config=config, redact=redact)
    try:
        redacted = scrub(raw)
    except Exception:
        redacted = _REDACTION_UNAVAILABLE
    cap = max(16, min(int(limit), 1024))
    single_line = " ".join(redacted.split())
    return single_line[:cap] + ("..." if len(single_line) > cap else "")


def validate_retained_message_body(
    message: str, *, max_chars: int = MAX_RETAINED_MESSAGE_CHARS,
) -> str:
    """Validate and trim a bounded retained-agent message body."""
    body = str(message or "").strip()
    bound = min(int(max_chars), MAX_RETAINED_MESSAGE_CHARS)
    if not body:
        raise ValueError("message body is required")
    if len(body) > bound:
        raise ValueError("message body exceeds %s characters" % bound)
    return body


def annotate_retained_receipt(
    receipt: dict[str, Any],
    *,
    config: Any = None,
    redact: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Copy a mailbox receipt and attach a fail-closed redacted ``preview``."""
    out = dict(receipt)
    if "body" in out:
        out["preview"] = redact_retained_message_preview(
            str(out["body"]), config=config, redact=redact,
        )
    return out


def format_agents_command(
    arg: str,
    *,
    master_status: Callable[[], str],
    discover: Callable[..., list[dict[str, Any]]],
    send: Callable[..., dict[str, Any]],
    receive: Callable[..., list[dict[str, Any]]],
    project: str = "",
    config: Any = None,
    redact: Callable[[str], str] | None = None,
) -> str:
    """Dispatch and format ``/agents`` subcommands including retained-agent mailbox ops."""
    scrub = default_scrubber(config=config, redact=redact)
    raw = str(arg or "").strip()
    if not raw or raw.lower() in {"status", "list"}:
        return master_status()
    parts = raw.split(None, 4)
    action = parts[0].lower()
    try:
        if action == "discover":
            parent_id = parts[1] if len(parts) > 1 else ""
            rows = discover(project=project, parent_id=parent_id)
            if not rows:
                return "No retained agents found in scope."
            lines = [f"Retained agents ({len(rows)}):"]
            for row in rows:
                lines.append(
                    f"  {row.get('id', '?')}  role={row.get('role', '?')}  "
                    f"status={row.get('status', '?')}  parent={row.get('parent_id') or '-'}"
                )
            return "\n".join(lines)
        if action == "send":
            if len(parts) < 5:
                return (
                    "usage: /agents send <sender-id> <recipient-id> "
                    "<follow_up|steer> <message>"
                )
            sender_id, recipient_id, mode, body = parts[1], parts[2], parts[3], parts[4]
            receipt = send(sender_id, recipient_id, body, mode=mode, project=project)
            return (
                f"Queued {receipt.get('mode', mode)} message "
                f"{receipt.get('message_id', '?')} for {recipient_id}: "
                f"{scrub(str(receipt.get('preview', '')))}"
            )
        if action == "receive":
            if len(parts) < 2:
                return "usage: /agents receive <recipient-id> [limit]"
            recipient_id = parts[1]
            limit = int(parts[2]) if len(parts) > 2 else 8
            receipts = receive(recipient_id, project=project, limit=limit)
            if not receipts:
                return f"No queued messages for {recipient_id}."
            lines = [f"Delivered messages ({len(receipts)}):"]
            for item in receipts:
                lines.append(
                    f"  [{item.get('mode', '?')}] {item.get('message_id', '?')}: "
                    f"{scrub(str(item.get('preview', '')))}"
                )
            return "\n".join(lines)
    except (PermissionError, ValueError, RuntimeError) as exc:
        return f"refused ({type(exc).__name__}): {scrub(str(exc))}"
    return (
        "usage: /agents [status|discover [parent-id]|"
        "send <sender> <recipient> <follow_up|steer> <msg>|"
        "receive <recipient> [limit]]"
    )


def format_providers_command(
    pool: Any,
    arg: str,
    *,
    fetch_tags: Callable[[str], object],
    config: Any = None,
    redact: Callable[[str], str] | None = None,
) -> str:
    """Render ``/providers [status|refresh]`` over an ``OllamaWorkerPool``."""
    scrub = default_scrubber(config=config, redact=redact)
    action = str(arg or "status").strip().lower() or "status"
    if action not in {"status", "refresh"}:
        return "usage: /providers [status|refresh]"
    lines: list[str] = []
    if action == "refresh":
        try:
            refreshed = scrub_refresh_results(
                pool.refresh_inventory(fetch_tags), config=config, redact=redact,
            )
            lines.append(
                "Inventory refresh: "
                + ", ".join(f"{k}={v}" for k, v in sorted((refreshed or {}).items()))
            )
        except Exception as exc:
            lines.append(f"Inventory refresh unavailable: {type(exc).__name__}")
    try:
        lines.extend(scrub(line) for line in pool.operator_status_lines())
    except Exception as exc:
        lines.append(f"Ollama pool status unavailable: {type(exc).__name__}")
    return "\n".join(lines) if lines else "Ollama pool status unavailable."


def inspect_external_mcp_from_config(cfg: Any) -> str:
    """Render scrubbed JSON ``safe_manifest()`` state according to config opt-in."""
    from ..adapters.external_mcp import inspect_external_mcp_manifests

    mcp_cfg = getattr(cfg, "external_mcp", None) if cfg is not None else None
    raw_servers = getattr(mcp_cfg, "servers", None) if mcp_cfg is not None else None
    opt_in = bool(getattr(mcp_cfg, "enabled", False)) if mcp_cfg is not None else False
    discovery = getattr(mcp_cfg, "discovery_responses", None) if mcp_cfg is not None else None
    report = inspect_external_mcp_manifests(
        raw_servers,
        opt_in=opt_in,
        discovery_responses=discovery if isinstance(discovery, Mapping) else None,
    )
    return json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True)


def require_global_retained_access(
    op_name: str, refusal_fn: Callable[[str, Any, Any], Any], live_reload: Any, scope_fn: Any,
) -> None:
    """Fail closed when an account-scoped caller attempts global retained-agent ops."""
    refusal = refusal_fn(op_name, live_reload, scope_fn)
    if refusal:
        raise PermissionError(str(refusal))


def make_server_operator_surfaces(
    server_mod: Any,
) -> tuple[
    Callable[..., list[dict[str, Any]]],
    Callable[..., dict[str, Any]],
    Callable[..., list[dict[str, Any]]],
    Callable[..., str],
    Callable[..., str],
]:
    """Bind clean multi-line operator-surface functions dynamically to ``server``."""

    def _cfg() -> Any:
        return getattr(getattr(server_mod, "_APP_GRAPH", None), "config", None)

    def _retained_discover(
        *, project: str = "", parent_id: str = "", include_finished: bool = True, limit: int = 50,
    ) -> list[dict[str, Any]]:
        require_global_retained_access(
            "retained_agents_discover",
            server_mod._loop_helpers_core.account_global_state_refusal,
            server_mod._maybe_live_reload,
            server_mod.active_task_account_scope,
        )
        return server_mod.master_orchestrator.discover_retained_agents(  # type: ignore[no-any-return]
            project=project, parent_id=parent_id, include_finished=include_finished, limit=limit,
        )

    def _retained_send(
        sender_id: str,
        recipient_id: str,
        message: str,
        *,
        mode: str = "follow_up",
        project: str = "",
    ) -> dict[str, Any]:
        require_global_retained_access(
            "retained_agent_send",
            server_mod._loop_helpers_core.account_global_state_refusal,
            server_mod._maybe_live_reload,
            server_mod.active_task_account_scope,
        )
        return server_mod.master_orchestrator.send_retained_agent_message(  # type: ignore[no-any-return]
            sender_id, recipient_id, message, mode=mode, project=project,
        )

    def _retained_receive(
        recipient_id: str, *, project: str = "", limit: int = 8,
    ) -> list[dict[str, Any]]:
        require_global_retained_access(
            "retained_agent_receive",
            server_mod._loop_helpers_core.account_global_state_refusal,
            server_mod._maybe_live_reload,
            server_mod.active_task_account_scope,
        )
        return server_mod.master_orchestrator.receive_retained_agent_messages(  # type: ignore[no-any-return]
            recipient_id, project=project, limit=limit,
        )

    def _agents_command(arg: str = "", *, project: str = "") -> str:
        return format_agents_command(
            arg,
            master_status=server_mod.master_status,
            discover=server_mod.retained_agents_discover,
            send=server_mod.retained_agent_send,
            receive=server_mod.retained_agent_receive,
            project=project,
            config=_cfg(),
        )

    def _providers_command(arg: str = "") -> str:
        return format_providers_command(
            server_mod.OLLAMA_POOL,
            arg,
            fetch_tags=lambda origin: server_mod._pool_member_tags(origin, timeout=3.0),
            config=_cfg(),
        )

    return _retained_discover, _retained_send, _retained_receive, _agents_command, _providers_command
