"""The read-only ``code_infill`` MCP tool (auto-discovered ``*_agent_tools`` registrar).

``code_infill`` asks the model bound to a tier (default ``code``) for the code
between a prefix and a suffix using fill-in-the-middle (FIM) through Sonder
Inference.  It returns the generated middle as text and never writes a file or
runs anything; the caller decides what to do with it.  The call is refused with
a clear error when the bound model's endpoint does not advertise the ``fim``
capability.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from ..application.code_infill import CodeInfillService
from ..application.context import local_owner_context
from ..application.ports.code_infill import (
    DEFAULT_INFILL_MAX_TOKENS,
    DEFAULT_INFILL_STOP,
    DEFAULT_INFILL_TIER,
)
from ..domain.cloud_access import LEGACY_ERROR_PREFIX
from ..domain.common.errors import SonderError

_F = TypeVar("_F", bound=Callable[..., object])
INFILL_TIMEOUT_SECONDS = 120.0


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _service(runtime: Callable[[], Any] | None) -> CodeInfillService | None:
    """The composed ``CodeInfillService`` from the runtime's application graph, if any."""
    if runtime is None:
        return None
    server = runtime()
    graph = getattr(server, "_APP_GRAPH", None)
    if graph is None:
        build = getattr(server, "_application", None)
        if callable(build):
            graph = build()
    service = getattr(graph, "code_infill", None)
    return service if isinstance(service, CodeInfillService) else None


def run_infill(
    service_provider: Callable[[], CodeInfillService | None],
    prefix: str,
    suffix: str,
    *,
    language: str = "",
    max_tokens: int = DEFAULT_INFILL_MAX_TOKENS,
    tier: str = DEFAULT_INFILL_TIER,
) -> dict[str, Any]:
    """The tool body: ``{"ok": True, ...}`` or ``{"ok": False, "error": ...}``; never raises."""
    try:
        service = service_provider()
        if service is None:
            return {"ok": False, "error": "code infill is not composed in this runtime"}
        context = local_owner_context(
            correlation_id="code-infill-%d" % time.monotonic_ns(),
            source="mcp", timeout_seconds=INFILL_TIMEOUT_SECONDS,
        )
        response = service.infill(
            prefix, suffix, context, language=language.strip() or None,
            max_tokens=max_tokens, tier=tier.strip() or DEFAULT_INFILL_TIER,
            stop=DEFAULT_INFILL_STOP,
        )
    except (SonderError, ValueError) as exc:
        return {"ok": False, "error": str(exc)[:500]}
    except Exception as exc:  # noqa: BLE001 - a tool reports, it never crashes the server
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
    return {
        "ok": True,
        "text": response.text,
        "model": response.model,
        "tier": tier.strip() or DEFAULT_INFILL_TIER,
        "language": language.strip() or None,
        "finish_reason": response.finish_reason,
        "endpoint": response.endpoint,
    }


def register(
    mcp: _McpServer,
    record: Callable[..., Any] | None,
    *,
    runtime: Callable[[], Any] | None = None,
) -> None:
    """Register ``code_infill``; the application graph is read per call, never at startup."""

    @mcp.tool()
    def code_infill(
        prefix: str,
        suffix: str = "",
        language: str = "",
        max_tokens: int = DEFAULT_INFILL_MAX_TOKENS,
        tier: str = DEFAULT_INFILL_TIER,
    ) -> str:
        """Fill in the middle of code: given the text before the cursor (prefix) and after it (suffix), return the code the bound tier model (default 'code') writes between them using fill-in-the-middle. Read-only: it returns text and never writes files. Fails clearly when the bound model's server does not advertise the 'fim' capability."""
        started = time.time()
        payload = run_infill(
            lambda: _service(runtime), prefix, suffix, language=language,
            max_tokens=max_tokens, tier=tier,
        )
        ok = bool(payload.get("ok"))
        output = (
            json.dumps(payload, sort_keys=True, ensure_ascii=False) if ok
            else "%s code_infill: %s" % (LEGACY_ERROR_PREFIX, payload.get("error"))
        )
        if record is not None:
            record(
                "code_infill",
                {"language": language, "max_tokens": max_tokens, "tier": tier,
                 "prefix_chars": len(prefix), "suffix_chars": len(suffix)},
                ok=ok, started=started,
                summary="ok" if ok else str(payload.get("error"))[:200], output=output,
            )
        return output


__all__ = ["register", "run_infill"]
