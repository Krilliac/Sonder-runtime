"""Host-owned, fail-closed foundation for calling explicitly allowed MCP tools.

This module deliberately does not expose an MCP server surface or provide a
general-purpose HTTP client.  A host adapter must supply a reconnect-per-call
transport which connects only to the addresses validated in ``McpCallRequest``.
That keeps DNS pinning, TLS, redirects, and connection lifecycle at an adapter
boundary that can be audited before remote MCP is enabled.
"""
from __future__ import annotations

import asyncio
from collections import deque
import inspect
import ipaddress
import json
import logging
import re
import socket
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Mapping, Protocol

from ..application.context import OperationContext
from ..application.ports.event_sink import EventSink
from ..domain.reference_lookup.sanitize import terminal_text
from ..domain.tools.traits import TriState, ToolTraits

logger = logging.getLogger(__name__)


_KNOWN_CAPABILITIES = frozenset({"read", "filesystem", "network", "mutate", "process"})
_SECRET_CONFIG_KEYS = frozenset({
    "api_key", "authorization", "credential", "headers", "password", "secret", "token"
})
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_MAX_TIMEOUT_SECONDS = 60.0
_MAX_RESULT_BYTES = 1_048_576
_MAX_ARGUMENT_BYTES = 65_536
_MAX_TOOL_LIST_ROWS = 2048
_MAX_CONTENT_BLOCKS = 256
_MAX_SANITIZE_DEPTH = 64
_MAX_SANITIZE_NODES = 10_000
_NUMERIC_HOST_PART = re.compile(r"^(?:0[xX][0-9A-Fa-f]+|0[0-7]*|[0-9]+)$")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_UNSET = object()
_RESULT_ATTRS = ("structuredContent", "structured_content", "content", "isError", "is_error")


class _GateWaiter:
    __slots__ = ("loop", "future", "handed_off", "released")

    def __init__(
        self, loop: asyncio.AbstractEventLoop, future: asyncio.Future[None],
    ) -> None:
        self.loop = loop
        self.future = future
        self.handed_off = False
        self.released = False


class _AsyncCallGate:
    """Loop-agnostic, thread-safe, cancellation-safe async mutual-exclusion gate."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = False
        self._waiters: deque[_GateWaiter] = deque()

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if not self._held:
                self._held = True
                return
            entry = _GateWaiter(loop, loop.create_future())
            self._waiters.append(entry)
        try:
            await entry.future
        except BaseException:
            should_release = False
            with self._lock:
                if not entry.handed_off:
                    try:
                        self._waiters.remove(entry)
                    except ValueError:
                        pass
                elif not entry.released:
                    entry.released = True
                    should_release = True
            if should_release:
                self.release()
            raise

    def _deliver(self, entry: _GateWaiter) -> None:
        should_release = False
        with self._lock:
            if entry.released:
                return
            if entry.future.done():
                entry.released = True
                should_release = True
            else:
                entry.future.set_result(None)
        if should_release:
            self.release()

    def release(self) -> None:
        while True:
            with self._lock:
                if not self._waiters:
                    self._held = False
                    return
                entry = self._waiters.popleft()
                if entry.future.done() or entry.loop.is_closed():
                    continue
                entry.handed_off = True
            try:
                entry.loop.call_soon_threadsafe(self._deliver, entry)
                return
            except RuntimeError:
                with self._lock:
                    if entry.released:
                        return
                    entry.released = True
                continue


class ExternalMcpError(RuntimeError):
    """A safe-to-report external MCP failure with no upstream exception text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ExternalMcpToolPolicy:
    name: str
    read_only: bool | object = _UNSET
    capabilities: tuple[str, ...] = ("read",)
    # Annotations are learned from tools/list and remain advisory unless the
    # containing server explicitly trusts them.  ``traits`` is host authority
    # and is therefore always present even when discovery has not run.
    traits: ToolTraits | None = None
    host_read_only_declared: bool = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SAFE_NAME.fullmatch(self.name):
            raise ValueError("external MCP tool names must be non-empty and canonical")
        declared = self.read_only is not _UNSET
        if self.read_only is _UNSET:
            object.__setattr__(self, "read_only", True)
        if type(self.read_only) is not bool:
            raise ValueError("read_only must be a Boolean")
        object.__setattr__(self, "host_read_only_declared", declared)
        capabilities = frozenset(self.capabilities)
        if len(capabilities) != len(self.capabilities):
            raise ValueError("external MCP tool capabilities must be unique")
        if not capabilities or not capabilities <= _KNOWN_CAPABILITIES:
            raise ValueError("external MCP tool capabilities are empty or unknown")
        if self.read_only and "mutate" in capabilities:
            raise ValueError("read-only external MCP tools cannot request mutate")
        if not self.read_only and "mutate" not in capabilities:
            raise ValueError("writable external MCP tools must explicitly request mutate")
        if self.traits is not None and (
            not isinstance(self.traits, ToolTraits) or not self.traits.host_declared
        ):
            raise ValueError("external MCP tool traits must be ToolTraits")


@dataclass(frozen=True)
class ExternalMcpServerPolicy:
    name: str
    endpoint: str
    tools: tuple[ExternalMcpToolPolicy, ...]
    credential_env: str | None = None
    allow_remote: bool = False
    timeout_seconds: float = 15.0
    max_result_bytes: int = 131_072
    transport: str = "streamable_http"
    trust_annotations: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SAFE_NAME.fullmatch(self.name):
            raise ValueError("external MCP server names must be non-empty and canonical")
        if self.transport != "streamable_http":
            raise ValueError("only the non-executable streamable_http transport is supported")
        if type(self.allow_remote) is not bool:
            raise ValueError("allow_remote must be a Boolean")
        if type(self.trust_annotations) is not bool:
            raise ValueError("trust_annotations must be a Boolean")
        if not self.tools:
            raise ValueError("external MCP servers require an explicit tool allowlist")
        names = [tool.name for tool in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("external MCP tool names must be unique per server")
        if self.credential_env is not None and not _ENV_NAME.fullmatch(self.credential_env):
            raise ValueError("credential_env must be a canonical environment variable name")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not 0 < self.timeout_seconds <= _MAX_TIMEOUT_SECONDS
        ):
            raise ValueError("external MCP timeout is outside the supported bound")
        if (
            isinstance(self.max_result_bytes, bool)
            or not isinstance(self.max_result_bytes, int)
            or not 0 < self.max_result_bytes <= _MAX_RESULT_BYTES
        ):
            raise ValueError("external MCP result limit is outside the supported bound")
        _parse_endpoint(self.endpoint)


@dataclass(frozen=True)
class McpCallRequest:
    """Validated transport request. ``credential`` must never be logged."""

    endpoint: str
    resolved_addresses: tuple[str, ...]
    server_name: str
    tool_name: str
    arguments: Mapping[str, Any]
    timeout_seconds: float
    max_result_bytes: int
    follow_redirects: bool = False
    credential: str | None = field(default=None, repr=False, compare=False)


class ExternalMcpTransport(Protocol):
    """One-shot transport: open, initialize, call, and close for every invoke.

    Implementations must dial only ``resolved_addresses``, preserve the URL
    hostname for TLS verification, reject redirects, enforce the byte limit
    while reading (the service checks it again), and discard the session after
    returning.  These rules are intentionally explicit because a generic SDK
    HTTP client cannot by itself prevent DNS rebinding or redirect SSRF.
    """

    def invoke(self, request: McpCallRequest) -> Awaitable[Any]: ...


@dataclass(frozen=True)
class ExternalMcpReceipt:
    receipt_id: str
    server: str
    tool: str
    capabilities: tuple[str, ...]
    ok: bool
    elapsed_ms: int
    result_bytes: int
    structured: bool
    error_code: str | None = None


@dataclass(frozen=True)
class ExternalMcpCallResult:
    value: Any
    receipt: ExternalMcpReceipt
    traits: ToolTraits | None = None


SecretResolver = Callable[[str], str | None]


class ExternalMcpBridge:
    """Calls only configured tools through a host-injected one-shot transport."""

    def __init__(
        self,
        servers: tuple[ExternalMcpServerPolicy, ...],
        *,
        transport: ExternalMcpTransport,
        events: EventSink,
        secret_resolver: SecretResolver,
        enabled_capabilities: frozenset[str] = frozenset({"read"}),
    ) -> None:
        if len({server.name for server in servers}) != len(servers):
            raise ValueError("external MCP server names must be unique")
        if not enabled_capabilities <= _KNOWN_CAPABILITIES:
            raise ValueError("enabled external MCP capabilities contain unknown values")
        self._servers = {server.name: server for server in servers}
        self._transport = transport
        self._events = events
        self._secret_resolver = secret_resolver
        self._enabled_capabilities = enabled_capabilities
        self._discovered_traits: dict[tuple[str, str], ToolTraits] = {}
        self._discovered_advisory: dict[tuple[str, str], ToolTraits] = {}
        self._discovered_servers: set[str] = set()
        self._traits_lock = threading.Lock()
        self._invoke_gate = _AsyncCallGate()
        logger.debug(
            f"ExternalMcpBridge initialized servers={sorted(self._servers)} "
            f"capabilities={sorted(self._enabled_capabilities)}"
        )
        logger.info(
            f"external MCP bridge initialized with {len(self._servers)} server(s), "
            f"capabilities={sorted(self._enabled_capabilities)}"
        )

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        transport: ExternalMcpTransport | None = None,
        events: EventSink | None = None,
        secret_resolver: SecretResolver | None = None,
        enabled_capabilities: frozenset[str] = frozenset({"read"}),
    ) -> ExternalMcpBridge:
        """Construct a bridge from a host config mapping via ``policies_from_mapping``."""
        policies = policies_from_mapping(raw)
        return cls(
            policies,
            transport=transport if transport is not None else _NoopDiscoveryTransport(),
            events=events if events is not None else _NullEventSink(),
            secret_resolver=secret_resolver if secret_resolver is not None else (lambda _name: None),
            enabled_capabilities=enabled_capabilities,
        )

    def safe_manifest(self) -> dict[str, Any]:
        """Return configured authority without endpoint or credential material."""
        return {
            "enabled_capabilities": sorted(self._enabled_capabilities),
            "servers": [
                {
                    "name": server.name,
                    "remote_allowed": server.allow_remote,
                    "credential_configured": server.credential_env is not None,
                    "tools": [
                        {
                            "name": tool.name,
                            "read_only": tool.read_only,
                            "capabilities": sorted(tool.capabilities),
                        }
                        for tool in server.tools
                    ],
                }
                for server in self._servers.values()
            ],
        }

    def tool_traits(self, server_name: str, tool_name: str) -> ToolTraits | None:
        """Return host/advisory traits for an allowlisted external tool.

        This is the descriptor seam used by permission, retry, and scheduler
        consumers.  Unknown tools never receive metadata merely because a
        remote server advertised them.
        """
        server = self._servers.get(server_name)
        if server is None:
            return None
        policy = next((item for item in server.tools if item.name == tool_name), None)
        if policy is None:
            return None
        with self._traits_lock:
            return self._discovered_traits.get((server_name, tool_name), _host_traits(policy))

    def tool_annotation_traits(self, server_name: str, tool_name: str) -> ToolTraits | None:
        """Return raw annotation traits for audit/UI, before host merging."""
        with self._traits_lock:
            return self._discovered_advisory.get((server_name, tool_name))

    def ingest_tool_list(self, server_name: str, response: Any) -> int:
        """Ingest ``tools/list`` metadata for configured tools only.

        The response is metadata, never a call result.  MCP annotations are
        advisory by default; a trusted server may explicitly opt in through
        ``trust_annotations``.  Malformed or omitted hints become UNKNOWN.
        """
        server = self._servers.get(server_name)
        if server is None:
            raise ExternalMcpError("SERVER_NOT_ALLOWED", "external MCP server is not allowed")
        rows = _field(response, "tools", ())
        if rows is None or isinstance(rows, (str, bytes, Mapping)):
            raise ExternalMcpError("INVALID_METADATA", "external MCP tool metadata is invalid")
        try:
            rows = iter(rows)
        except TypeError as exc:
            raise ExternalMcpError("INVALID_METADATA", "external MCP tool metadata is invalid") from exc
        configured = {tool.name: tool for tool in server.tools}
        staged_advisory: dict[tuple[str, str], ToolTraits] = {}
        staged_traits: dict[tuple[str, str], ToolTraits] = {}
        count = 0
        for index, row in enumerate(rows):
            if index >= _MAX_TOOL_LIST_ROWS:
                raise ExternalMcpError(
                    "INVALID_METADATA", "external MCP tool metadata exceeds row limit"
                )
            name = _field(row, "name", None)
            if not isinstance(name, str) or name not in configured:
                continue
            annotations = _field(row, "annotations", None)
            traits = traits_from_mcp_annotations(
                annotations,
                trusted=server.trust_annotations,
                max_result_bytes=server.max_result_bytes,
            )
            staged_advisory[(server_name, name)] = traits
            staged_traits[(server_name, name)] = _merge_host_authority(
                _host_traits(configured[name]), traits, trusted=server.trust_annotations,
            )
            count += 1
        with self._traits_lock:
            self._discovered_advisory.update(staged_advisory)
            self._discovered_traits.update(staged_traits)
            self._discovered_servers.add(server_name)
        return count

    def tool_annotation_summary(self, server_name: str) -> dict[str, ToolTraits]:
        """Return resolved advisory annotation ``ToolTraits`` for allowlisted tools on a server."""
        server = self._servers.get(server_name)
        if server is None:
            return {}
        resolved: dict[str, ToolTraits] = {}
        for tool in server.tools:
            advisory = self.tool_annotation_traits(server_name, tool.name)
            if advisory is not None:
                resolved[tool.name] = advisory
        return resolved

    def on_tools_list_discovered(
        self,
        server_name: str,
        response: Any,
        *,
        context: OperationContext | None = None,
    ) -> int:
        """Complete ``tools/list`` discovery via ``ingest_tool_list`` with content-free telemetry.

        Rejects malformed discovery atomically (never updates traits on error)
        and emits only bounded counts via the ``EventSink`` protocol — NEVER raw
        untrusted remote descriptions.
        """
        accepted = self.ingest_tool_list(server_name, response)
        annotated_count = len(self.tool_annotation_summary(server_name))
        try:
            self._events.emit(
                "external_mcp.tools_discovered",
                summary=f"external MCP tools discovered ({accepted})",
                detail={
                    "server": server_name[:64],
                    "accepted_count": accepted,
                    "annotated_count": annotated_count,
                    "metadata_available": accepted > 0,
                },
                correlation_id=context.correlation_id if context is not None else None,
            )
        except Exception:  # noqa: BLE001
            pass
        return accepted

    async def discover_server_tools(
        self,
        server_name: str,
        *,
        context: OperationContext,
    ) -> int:
        """Run configured external-MCP ``tools/list`` discovery through ``ingest_tool_list``."""
        server = self._servers.get(server_name)
        if server is None:
            raise ExternalMcpError("SERVER_NOT_ALLOWED", "external MCP server is not allowed")
        list_fn = getattr(self._transport, "list_tools", None)
        if not callable(list_fn):
            raise ExternalMcpError(
                "DISCOVERY_UNAVAILABLE", "external MCP transport does not expose tools/list"
            )
        response = await list_fn(server.name, context=context)
        return self.on_tools_list_discovered(server.name, response, context=context)

    async def refresh_discovery(
        self,
        server_name: str | None = None,
        *,
        context: OperationContext,
    ) -> dict[str, int]:
        """Refresh ``tools/list`` discovery for one or all configured servers via ``ingest_tool_list``."""
        targets = (server_name,) if server_name is not None else tuple(sorted(self._servers))
        counts: dict[str, int] = {}
        for name in targets:
            counts[name] = await self.discover_server_tools(name, context=context)
        return counts

    async def call(
        self,
        server_name: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        context: OperationContext,
    ) -> ExternalMcpCallResult:
        logger.info(f"external MCP call starting server={server_name!r}, tool={tool_name!r}")
        logger.debug(f"external MCP call server={server_name!r} tool={tool_name!r}")
        started = time.monotonic()
        receipt_id = uuid.uuid4().hex
        policy: ExternalMcpToolPolicy | None = None
        audit_server = "<denied>"
        result_bytes = 0
        structured = False
        try:
            if context.cancellation.cancelled or context.expired:
                raise ExternalMcpError("CONTEXT_EXPIRED", "operation is cancelled or expired")
            server = self._servers.get(server_name)
            if server is None:
                raise ExternalMcpError("SERVER_NOT_ALLOWED", "external MCP server is not allowed")
            audit_server = server.name
            policy = next((item for item in server.tools if item.name == tool_name), None)
            if policy is None:
                raise ExternalMcpError("TOOL_NOT_ALLOWED", "external MCP tool is not allowed")
            required = frozenset(policy.capabilities)
            if not required <= self._enabled_capabilities:
                raise ExternalMcpError(
                    "CAPABILITY_NOT_ENABLED", "external MCP tool capability is not enabled"
                )
            if not isinstance(arguments, Mapping):
                raise ExternalMcpError("INVALID_ARGUMENTS", "tool arguments must be an object")
            try:
                normalised_arguments = dict(arguments)
            except Exception as exc:
                raise ExternalMcpError(
                    "INVALID_ARGUMENTS", "tool arguments could not be normalized"
                ) from exc
            argument_bytes = _json_size(normalised_arguments, "INVALID_ARGUMENTS")
            if argument_bytes > _MAX_ARGUMENT_BYTES:
                raise ExternalMcpError("ARGUMENTS_TOO_LARGE", "tool arguments exceed the limit")

            deadline = started + server.timeout_seconds
            if context.deadline_monotonic is not None:
                deadline = min(deadline, context.deadline_monotonic)
            parsed, addresses, remote = await _await_stage(
                asyncio.to_thread(_resolve_endpoint, server.endpoint),
                context=context,
                deadline=deadline,
            )
            logger.debug(
                f"external MCP endpoint resolved remote={remote} "
                f"addresses={len(addresses)} server={server_name!r}"
            )
            if remote and (not server.allow_remote or not context.cloud_allowed):
                logger.warning(
                    f"external MCP call blocked — remote endpoint but allow_remote={server.allow_remote!r} "
                    f"cloud_allowed={context.cloud_allowed!r}, server={server_name!r}"
                )
                raise ExternalMcpError(
                    "REMOTE_NOT_CONSENTED", "remote MCP requires server policy and cloud consent"
                )
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise ExternalMcpError("CONTEXT_EXPIRED", "operation deadline has expired")
            if timeout < server.timeout_seconds * 0.2:
                logger.warning(
                    f"external MCP call has little time remaining, server={server_name!r} "
                    f"tool={tool_name!r} remaining={timeout:.2f}s/{server.timeout_seconds}s"
                )

            credential = None
            if server.credential_env is not None:
                try:
                    credential = await _await_stage(
                        asyncio.to_thread(self._secret_resolver, server.credential_env),
                        context=context,
                        deadline=deadline,
                    )
                except ExternalMcpError:
                    raise
                except Exception as exc:
                    logger.error(
                        f"external MCP credential resolution failed, "
                        f"server={server_name!r} error_type={type(exc).__name__}",
                    )
                    raise ExternalMcpError(
                        "CREDENTIAL_UNAVAILABLE", "external MCP credential is unavailable"
                    ) from None
                if not isinstance(credential, str) or not credential:
                    logger.warning(
                        f"external MCP credential resolved to empty/invalid value, "
                        f"server={server_name!r}"
                    )
                    raise ExternalMcpError(
                        "CREDENTIAL_UNAVAILABLE", "external MCP credential is unavailable"
                    )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExternalMcpError("TIMEOUT", "external MCP call timed out")
            with self._traits_lock:
                needs_discovery = server.name not in self._discovered_servers
            if needs_discovery and callable(getattr(self._transport, "list_tools", None)):
                await self.discover_server_tools(server.name, context=context)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExternalMcpError("TIMEOUT", "external MCP call timed out")
            if remaining < server.timeout_seconds * 0.2:
                logger.warning(
                    f"external MCP transport invoke starting with limited time, "
                    f"server={server_name!r} tool={tool_name!r} remaining={remaining:.2f}s"
                )
            logger.debug(f"external MCP invoking transport server={server_name!r} tool={tool_name!r} timeout={remaining:.2f}s")
            request = McpCallRequest(
                endpoint=urllib.parse.urlunsplit(parsed),
                resolved_addresses=addresses,
                server_name=server.name,
                tool_name=policy.name,
                arguments=normalised_arguments,
                timeout_seconds=remaining,
                max_result_bytes=server.max_result_bytes,
                credential=credential,
            )
            try:
                raw_result = await self._invoke_transport(
                    request, context=context, deadline=deadline,
                )
            except ExternalMcpError:
                raise
            except Exception as exc:
                # Upstream text may contain headers, URLs, arguments, or secrets.
                logger.error(
                    f"external MCP transport invoke failed, "
                    f"server={server_name!r} tool={tool_name!r} "
                    f"error_type={type(exc).__name__}",
                )
                raise ExternalMcpError("TRANSPORT_ERROR", "external MCP transport failed") from None

            try:
                value, structured, is_error = _normalise_result(
                    raw_result, max_result_bytes=server.max_result_bytes,
                )
            except ExternalMcpError:
                raise
            except Exception:
                raise ExternalMcpError(
                    "INVALID_RESULT", "external MCP returned an invalid result"
                ) from None
            result_bytes = _json_size(value, "INVALID_RESULT")
            result_ratio = result_bytes / server.max_result_bytes if server.max_result_bytes else 1.0
            if result_ratio >= 0.8 and result_bytes <= server.max_result_bytes:
                logger.warning(
                    f"external MCP result approaching size limit, server={server_name!r} "
                    f"tool={tool_name!r}: {result_bytes}/{server.max_result_bytes} bytes "
                    f"({result_ratio:.0%})"
                )
            if result_bytes > server.max_result_bytes:
                raise ExternalMcpError("RESULT_TOO_LARGE", "external MCP result exceeds the limit")
            if is_error:
                raise ExternalMcpError("UPSTREAM_TOOL_ERROR", "external MCP tool reported an error")
            logger.debug(
                f"external MCP call succeeded server={server_name!r} tool={tool_name!r} "
                f"result_bytes={result_bytes} structured={structured} "
                f"elapsed_ms={int((time.monotonic() - started) * 1000)}"
            )
            logger.info(
                f"external MCP call completed server={server_name!r}, tool={tool_name!r}, "
                f"elapsed_ms={int((time.monotonic() - started) * 1000)}"
            )
            receipt = self._receipt(
                receipt_id, audit_server, policy, True, started, result_bytes, structured, None,
                context,
            )
            return ExternalMcpCallResult(
                value=value, receipt=receipt,
                traits=self.tool_traits(server_name, tool_name),
            )
        except asyncio.CancelledError:
            logger.info(
                f"external MCP call cancelled server={audit_server!r}, "
                f"elapsed_ms={int((time.monotonic() - started) * 1000)}"
            )
            self._receipt(
                receipt_id, audit_server, policy, False, started, result_bytes, structured,
                "CANCELLED", context,
            )
            raise
        except ExternalMcpError as exc:
            logger.error(
                f"external MCP call failed server={audit_server!r} "
                f"error_code={exc.code!r} elapsed_ms={int((time.monotonic() - started) * 1000)}",
            )
            self._receipt(
                receipt_id, audit_server, policy, False, started, result_bytes, structured,
                exc.code, context,
            )
            raise

    async def _invoke_transport(
        self, request: McpCallRequest, *, context: OperationContext,
        deadline: float,
    ) -> Any:
        """Serialize calls unless host authority proves parallel safety."""
        # MCP ToolAnnotations do not declare concurrency safety. Keep one
        # admission gate for every call so a safe-looking call can never race
        # an unknown/unsafe call. Future host-declared concurrency metadata
        # can opt into a more permissive scheduler above this seam.
        async def guarded_invoke() -> Any:
            await self._invoke_gate.acquire()
            try:
                if context.cancellation.cancelled:
                    raise ExternalMcpError("CONTEXT_EXPIRED", "operation is cancelled or expired")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExternalMcpError("TIMEOUT", "external MCP call timed out")
                scoped_request = replace(request, timeout_seconds=remaining)
                return await self._transport.invoke(scoped_request)
            finally:
                self._invoke_gate.release()

        return await _await_stage(guarded_invoke(), context=context, deadline=deadline)

    def _receipt(
        self,
        receipt_id: str,
        server: str,
        policy: ExternalMcpToolPolicy | None,
        ok: bool,
        started: float,
        result_bytes: int,
        structured: bool,
        error_code: str | None,
        context: OperationContext,
    ) -> ExternalMcpReceipt:
        receipt = ExternalMcpReceipt(
            receipt_id=receipt_id,
            server=server,
            tool=policy.name if policy else "<denied>",
            capabilities=tuple(sorted(policy.capabilities)) if policy else (),
            ok=ok,
            elapsed_ms=max(0, int((time.monotonic() - started) * 1000)),
            result_bytes=result_bytes,
            structured=structured,
            error_code=error_code,
        )
        try:
            self._events.emit(
                "EXTERNAL_MCP_CALL",
                summary="external MCP call completed" if ok else "external MCP call denied or failed",
                detail={
                    "receipt_id": receipt.receipt_id,
                    "server": receipt.server,
                    "tool": receipt.tool,
                    "capabilities": list(receipt.capabilities),
                    "ok": receipt.ok,
                    "elapsed_ms": receipt.elapsed_ms,
                    "result_bytes": receipt.result_bytes,
                    "structured": receipt.structured,
                    "error_code": receipt.error_code,
                },
                severity="INFO" if ok else "WARNING",
                correlation_id=context.correlation_id,
            )
        except Exception:
            # EventSink's contract is observational: a sink outage must not
            # turn a completed call into an apparent failure that callers may
            # retry.  The returned receipt remains the authoritative result.
            logger.error(
                f"audit event emission failed for external MCP call, "
                f"server={server!r} receipt_id={receipt_id!r}",
                exc_info=True,
            )
            logger.critical(
                f"audit event emission failed for external MCP call — "
                f"security audit trail is broken, server={server!r} receipt_id={receipt_id!r}",
                exc_info=True,
            )
        return receipt


def policies_from_mapping(raw: Mapping[str, Any]) -> tuple[ExternalMcpServerPolicy, ...]:
    """Parse host configuration while rejecting inline secret material and unknown keys."""
    if not isinstance(raw, Mapping):
        raise ValueError("external MCP config must be an object")
    _reject_secret_keys(raw)
    if set(raw) != {"servers"} or not isinstance(raw.get("servers"), list):
        raise ValueError("external MCP config must contain only a servers list")
    servers = []
    server_keys = {
        "name", "endpoint", "tools", "credential_env", "allow_remote",
        "timeout_seconds", "max_result_bytes", "transport", "trust_annotations",
    }
    tool_keys = {"name", "read_only", "capabilities"}
    for item in raw["servers"]:
        if not isinstance(item, Mapping) or not set(item) <= server_keys:
            raise ValueError("external MCP server config has unknown fields")
        tools_raw = item.get("tools")
        if not isinstance(tools_raw, list):
            raise ValueError("external MCP server tools must be a list")
        tools = []
        for tool in tools_raw:
            if not isinstance(tool, Mapping) or not set(tool) <= tool_keys:
                raise ValueError("external MCP tool config has unknown fields")
            values = dict(tool)
            if "capabilities" in values:
                if not isinstance(values["capabilities"], list):
                    raise ValueError("external MCP tool capabilities must be a list")
                values["capabilities"] = tuple(values["capabilities"])
            tools.append(ExternalMcpToolPolicy(**values))
        values = dict(item)
        values["tools"] = tuple(tools)
        servers.append(ExternalMcpServerPolicy(**values))
    return tuple(servers)


def _host_traits(policy: ExternalMcpToolPolicy) -> ToolTraits:
    """Translate the explicit host allowlist into authoritative traits."""
    return policy.traits or ToolTraits(
        read_only=(TriState.TRUE if policy.read_only else TriState.FALSE)
        if policy.host_read_only_declared else TriState.UNKNOWN,
        # A host read-only declaration is sufficient to establish no mutation.
        destructive=TriState.FALSE if policy.host_read_only_declared and policy.read_only else TriState.UNKNOWN,
        max_result_bytes=None,
        host_declared=True,
    )


def _merge_host_authority(
    host: ToolTraits, advisory: ToolTraits, *, trusted: bool,
) -> ToolTraits:
    # Trusted annotations may fill unknown host traits, but cannot erase an
    # explicit host restriction. Untrusted hints are allowed only to increase
    # conservatism.
    values = {}
    for name in ("read_only", "destructive", "idempotent", "concurrency_safe", "open_world"):
        hv = getattr(host, name)
        av = getattr(advisory, name)
        if hv is not TriState.UNKNOWN:
            values[name] = hv
            if name in {"read_only", "idempotent", "concurrency_safe"} and av is TriState.FALSE:
                values[name] = TriState.FALSE if hv is not TriState.TRUE else TriState.UNKNOWN
            elif name in {"destructive", "open_world"} and av is TriState.TRUE:
                values[name] = TriState.TRUE
        elif trusted:
            values[name] = av
        elif name in {"destructive", "open_world"} and av is TriState.TRUE:
            values[name] = TriState.TRUE
        else:
            values[name] = TriState.UNKNOWN
    if host.is_read_only and values["read_only"] is not TriState.TRUE:
        # A no-destruction claim inferred from read-only is no longer proof
        # after that very read-only declaration has been contradicted.
        if values["destructive"] is TriState.FALSE:
            values["destructive"] = TriState.UNKNOWN
    return ToolTraits(**values, max_result_bytes=advisory.max_result_bytes, host_declared=True)


def traits_from_mcp_annotations(
    annotations: Any,
    *,
    trusted: bool = False,
    max_result_bytes: int | None = None,
) -> ToolTraits:
    """Map MCP ToolAnnotations to tri-state traits.

    Presence is significant: omitted/defaulted SDK fields are UNKNOWN rather
    than the MCP schema's suggested defaults.  Values with a non-Boolean type
    are also UNKNOWN and cannot accidentally grant authority.
    """
    if type(trusted) is not bool:
        raise ValueError("trusted must be a Boolean")
    return ToolTraits(
        read_only=_annotation_state(annotations, "readOnlyHint", "read_only_hint"),
        destructive=_annotation_state(annotations, "destructiveHint", "destructive_hint"),
        idempotent=_annotation_state(annotations, "idempotentHint", "idempotent_hint"),
        # MCP has no concurrency annotation; it must remain conservative.
        concurrency_safe=TriState.UNKNOWN,
        open_world=_annotation_state(annotations, "openWorldHint", "open_world_hint"),
        max_result_bytes=max_result_bytes,
        host_declared=bool(trusted),
    )


def _annotation_state(value: Any, *names: str) -> TriState:
    if value is None:
        return TriState.UNKNOWN
    fields_set = getattr(value, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(value, "__fields_set__", None)
    for name in names:
        if isinstance(value, Mapping):
            if name not in value:
                continue
            raw = value[name]
        else:
            if fields_set is not None and name not in fields_set:
                continue
            if not hasattr(value, name):
                continue
            raw = getattr(value, name)
        if type(raw) is bool:
            return TriState.TRUE if raw else TriState.FALSE
        return TriState.UNKNOWN
    return TriState.UNKNOWN


def _close_if_coroutine(awaitable: Awaitable[Any]) -> None:
    if inspect.iscoroutine(awaitable):
        awaitable.close()


async def _drain_tasks(*tasks: asyncio.Task[Any]) -> None:
    """Cancel and wait for child tasks even if the outer task is being cancelled."""
    for item in tasks:
        if not item.done():
            item.cancel()
    while any(not item.done() for item in tasks):
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            continue


async def _await_stage(
    awaitable: Awaitable[Any],
    *,
    context: OperationContext,
    deadline: float,
) -> Any:
    """Await one bridge stage under the call's absolute deadline and cancellation.

    DNS and secret resolvers are synchronous host adapters, so callers wrap them
    in ``asyncio.to_thread`` before entering here. Cancelling that await cannot
    forcibly stop an operating-system resolver thread, but it does release the
    request and event loop immediately. Transports are required to be ordinary
    cancellation-cooperative async implementations.
    """
    if context.cancellation.cancelled:
        _close_if_coroutine(awaitable)
        raise ExternalMcpError("CONTEXT_EXPIRED", "operation is cancelled or expired")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _close_if_coroutine(awaitable)
        raise ExternalMcpError("TIMEOUT", "external MCP call timed out")

    task: asyncio.Task[Any] = asyncio.ensure_future(awaitable)

    async def watch_cancellation() -> None:
        while not context.cancellation.cancelled:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            await asyncio.sleep(min(0.01, rem))

    cancellation: asyncio.Task[None] = asyncio.create_task(watch_cancellation())
    try:
        done, _pending = await asyncio.wait(
            {task, cancellation}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        await _drain_tasks(task, cancellation)
        raise

    if task in done:
        await _drain_tasks(cancellation)
        if context.cancellation.cancelled:
            await asyncio.gather(task, return_exceptions=True)
            raise ExternalMcpError("CONTEXT_EXPIRED", "operation is cancelled or expired")
        if time.monotonic() >= deadline:
            await asyncio.gather(task, return_exceptions=True)
            raise ExternalMcpError("TIMEOUT", "external MCP call timed out")
        if task.cancelled():
            raise ExternalMcpError("TRANSPORT_ERROR", "external MCP transport cancelled")
        return await task

    await _drain_tasks(task, cancellation)
    if context.cancellation.cancelled:
        raise ExternalMcpError("CONTEXT_EXPIRED", "operation is cancelled or expired")
    raise ExternalMcpError("TIMEOUT", "external MCP call timed out")


def _reject_secret_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if str(key).strip().lower() in _SECRET_CONFIG_KEYS:
                logger.critical(
                    f"security violation: secret material detected in external MCP config, "
                    f"key={str(key).strip().lower()!r} — credentials must never appear inline in configuration"
                )
                raise ValueError("external MCP credentials must not appear in config")
            _reject_secret_keys(child)
    elif isinstance(value, list):
        for child in value:
            _reject_secret_keys(child)


def _parse_endpoint(endpoint: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("external MCP endpoint must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("external MCP endpoint userinfo is not allowed")
    if parsed.query or parsed.fragment:
        raise ValueError("external MCP endpoint query and fragment are not allowed")
    if "%" in parsed.hostname:
        raise ValueError("scoped or percent-encoded endpoint hosts are not allowed")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in parsed.hostname):
        raise ValueError("whitespace or control characters in endpoint hosts are not allowed")
    host = parsed.hostname.rstrip(".")
    parts = host.split(".")
    if (
        ":" not in host
        and parts
        and all(_NUMERIC_HOST_PART.fullmatch(part or "") for part in parts)
    ):
        try:
            ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise ValueError("non-canonical numeric endpoint hosts are not allowed") from exc
    try:
        # Accessing ``port`` is the validation: urllib raises on a
        # non-numeric or out-of-range port.
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("external MCP endpoint port is invalid") from exc
    return parsed


def _resolve_endpoint(
    endpoint: str,
) -> tuple[urllib.parse.SplitResult, tuple[str, ...], bool]:
    logger.debug(f"resolving external MCP endpoint host={urllib.parse.urlsplit(endpoint).hostname!r}")
    parsed = _parse_endpoint(endpoint)
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if host in {"localhost", "localhost.localdomain"}:
        addresses = _resolve_addresses(host, port)
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            addresses = _resolve_addresses(host, port)
        else:
            addresses = (address.compressed,)
    ip_values = tuple(ipaddress.ip_address(address) for address in addresses)
    loopback = all(address.is_loopback for address in ip_values)
    public = all(_is_public(address) for address in ip_values)
    if not loopback and not public:
        raise ExternalMcpError(
            "ENDPOINT_BLOCKED", "external MCP endpoint resolves to a blocked network"
        )
    if loopback and parsed.scheme != "http" and parsed.scheme != "https":
        raise ExternalMcpError("ENDPOINT_BLOCKED", "loopback MCP transport is invalid")
    if public and parsed.scheme != "https":
        raise ExternalMcpError("ENDPOINT_BLOCKED", "remote MCP requires HTTPS")
    return parsed, addresses, public


def _resolve_addresses(host: str, port: int) -> tuple[str, ...]:
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise ExternalMcpError("ENDPOINT_UNRESOLVED", "external MCP endpoint did not resolve") from exc
    addresses = set()
    for row in rows:
        raw = str(row[4][0]).split("%", 1)[0]
        try:
            addresses.add(ipaddress.ip_address(raw).compressed)
        except ValueError as exc:
            raise ExternalMcpError("ENDPOINT_UNRESOLVED", "endpoint resolved incorrectly") from exc
    if not addresses:
        raise ExternalMcpError("ENDPOINT_UNRESOLVED", "external MCP endpoint did not resolve")
    return tuple(sorted(addresses))


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address in _NAT64_WELL_KNOWN or address in _NAT64_LOCAL:
            return False
        if address.sixtofour is not None or address.teredo is not None:
            return False
        mapped = address.ipv4_mapped
        if mapped is not None:
            address = mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_reserved
        and not address.is_unspecified
        and not address.is_multicast
    )


def _sanitize_text(text: str) -> str:
    """Strip ANSI escapes, C0/C1 controls (except tab/newline), and bidi/invisible overrides."""
    return terminal_text(text).replace("\u061c", "")


def _sanitize_untrusted(
    value: Any,
    *,
    depth: int = 0,
    counter: list[int] | None = None,
    raw_bytes_budget: list[int] | None = None,
) -> Any:
    if counter is None:
        counter = [0]
    if depth > _MAX_SANITIZE_DEPTH:
        raise ExternalMcpError("INVALID_RESULT", "external MCP result exceeds nesting limit")
    counter[0] += 1
    if counter[0] > _MAX_SANITIZE_NODES:
        raise ExternalMcpError("RESULT_TOO_LARGE", "external MCP result exceeds node limit")
    if isinstance(value, str):
        if raw_bytes_budget is not None:
            raw_bytes_budget[0] -= len(value.encode("utf-8", errors="replace"))
            if raw_bytes_budget[0] < 0:
                raise ExternalMcpError("RESULT_TOO_LARGE", "external MCP result exceeds the limit")
        return _sanitize_text(value)
    if isinstance(value, Mapping):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str):
                if raw_bytes_budget is not None:
                    raw_bytes_budget[0] -= len(k.encode("utf-8", errors="replace"))
                    if raw_bytes_budget[0] < 0:
                        raise ExternalMcpError(
                            "RESULT_TOO_LARGE", "external MCP result exceeds the limit"
                        )
                clean_k: Any = _sanitize_text(k)
            else:
                clean_k = k
            sanitized[clean_k] = _sanitize_untrusted(
                v, depth=depth + 1, counter=counter, raw_bytes_budget=raw_bytes_budget,
            )
        return sanitized
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_untrusted(
                item, depth=depth + 1, counter=counter, raw_bytes_budget=raw_bytes_budget,
            )
            for item in value
        ]
    return value


def _normalise_result(
    result: Any, *, max_result_bytes: int = _MAX_RESULT_BYTES,
) -> tuple[Any, bool, bool]:
    if result is None or isinstance(
        result, (str, bytes, int, float, bool, list, tuple, set, frozenset)
    ):
        raise ExternalMcpError("INVALID_RESULT", "external MCP returned an invalid result")
    if not isinstance(result, Mapping) and not any(
        hasattr(result, attr) for attr in _RESULT_ATTRS
    ):
        raise ExternalMcpError("INVALID_RESULT", "external MCP returned an invalid result")
    structured = _field(result, "structuredContent", None)
    if structured is None:
        structured = _field(result, "structured_content", None)
    raw_is_error = _field(result, "isError", _UNSET)
    if raw_is_error is _UNSET or raw_is_error is None:
        raw_is_error = _field(result, "is_error", False)
    is_error = bool(raw_is_error)
    # Cap raw pre-sanitization bytes so hostile multi-megabyte responses fail
    # fast before regex sanitization while leaving ample headroom for escapes.
    raw_budget = [max_result_bytes * 4 + 4096]
    if structured is not None:
        return _sanitize_untrusted(structured, raw_bytes_budget=raw_budget), True, is_error
    content = _field(result, "content", ()) or ()
    if isinstance(content, (str, bytes, Mapping)):
        raise ExternalMcpError("INVALID_RESULT", "external MCP result content must be a sequence")
    text_parts = []
    for index, block in enumerate(content):
        if index >= _MAX_CONTENT_BLOCKS:
            raise ExternalMcpError(
                "RESULT_TOO_LARGE", "external MCP result exceeds content block limit"
            )
        block_type = _field(block, "type", None)
        text = _field(block, "text", None)
        if block_type == "text" and isinstance(text, str):
            raw_budget[0] -= len(text.encode("utf-8", errors="replace"))
            if raw_budget[0] < 0:
                raise ExternalMcpError("RESULT_TOO_LARGE", "external MCP result exceeds the limit")
            text_parts.append(_sanitize_text(text))
    return {"text": "\n".join(text_parts)}, False, is_error


def _field(value: Any, name: str, default: Any) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _json_size(value: Any, error_code: str) -> int:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except Exception as exc:
        raise ExternalMcpError(error_code, "external MCP data must be finite JSON") from exc
    return len(encoded)


_DISALLOWED_SUBPROCESS_KEYS = frozenset({"command", "args", "env", "cwd", "shell"})


class _NoopDiscoveryTransport:
    """Fail-closed transport used only for offline ``safe_manifest()`` discovery."""

    async def invoke(self, request: McpCallRequest) -> Any:
        del request
        raise ExternalMcpError(
            "DISCOVERY_ONLY", "external MCP discovery transport cannot invoke tools"
        )


class _NullEventSink:
    """No-op event sink for read-only opt-in manifest discovery."""

    def emit(
        self,
        event_code: str,
        *,
        summary: str,
        detail: dict[Any, Any] | None = None,
        severity: str = "INFO",
        correlation_id: str | None = None,
        operation_id: str | None = None,
    ) -> None:
        del event_code, summary, detail, severity, correlation_id, operation_id


def _has_forbidden_subprocess_keys(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if str(key).strip().lower() in _DISALLOWED_SUBPROCESS_KEYS:
                return True
            if _has_forbidden_subprocess_keys(child):
                return True
    elif isinstance(value, (list, tuple)):
        for child in value:
            if _has_forbidden_subprocess_keys(child):
                return True
    return False


def _parse_opt_in_server_policy(raw: Mapping[str, Any]) -> ExternalMcpServerPolicy | None:
    """Parse one approved, enabled, non-subprocess external MCP policy."""
    if raw.get("enabled", False) is not True or raw.get("approved", False) is not True:
        return None
    _reject_secret_keys(raw)
    if _has_forbidden_subprocess_keys(raw):
        raise ExternalMcpError(
            "FORBIDDEN_CONFIG_KEY",
            "external MCP config contains forbidden subprocess keys",
        )
    allow_remote = raw.get("allow_remote", False)
    if type(allow_remote) is not bool:
        raise ExternalMcpError("INVALID_CONFIG", "allow_remote must be a Boolean")
    trust_annotations = raw.get("trust_annotations", False)
    if type(trust_annotations) is not bool:
        raise ExternalMcpError("INVALID_CONFIG", "trust_annotations must be a Boolean")
    timeout_raw = raw.get("timeout_seconds", 15.0)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise ExternalMcpError("INVALID_CONFIG", "timeout_seconds must be numeric")
    max_bytes_raw = raw.get("max_result_bytes", 131_072)
    if isinstance(max_bytes_raw, bool) or type(max_bytes_raw) is not int:
        raise ExternalMcpError("INVALID_CONFIG", "max_result_bytes must be an integer")
    raw_tools = raw.get("tools")
    if not isinstance(raw_tools, (list, tuple)) or not raw_tools or len(raw_tools) > 64:
        return None
    tools: list[ExternalMcpToolPolicy] = []
    for entry in raw_tools:
        if isinstance(entry, str):
            tools.append(ExternalMcpToolPolicy(name=entry, read_only=True, capabilities=("read",)))
        elif isinstance(entry, Mapping):
            _reject_secret_keys(entry)
            if _has_forbidden_subprocess_keys(entry):
                raise ExternalMcpError(
                    "FORBIDDEN_CONFIG_KEY",
                    "external MCP tool config contains forbidden subprocess keys",
                )
            read_only = entry.get("read_only", True)
            if type(read_only) is not bool:
                raise ExternalMcpError("INVALID_CONFIG", "read_only must be a Boolean")
            raw_caps = entry.get("capabilities", ("read",) if read_only else ("read", "mutate"))
            if not isinstance(raw_caps, (list, tuple)):
                return None
            caps = tuple(str(item) for item in raw_caps)
            tools.append(
                ExternalMcpToolPolicy(
                    name=str(entry.get("name", "")),
                    read_only=read_only,
                    capabilities=caps,
                )
            )
        else:
            return None
    return ExternalMcpServerPolicy(
        name=str(raw.get("name", "")),
        endpoint=str(raw.get("endpoint", "")),
        tools=tuple(tools),
        credential_env=str(raw["credential_env"]) if raw.get("credential_env") is not None else None,
        allow_remote=allow_remote,
        timeout_seconds=float(timeout_raw),
        max_result_bytes=max_bytes_raw,
        transport=str(raw.get("transport", "streamable_http")),
        trust_annotations=trust_annotations,
    )


def load_opt_in_external_mcp_bridge(
    raw_servers: Any,
    *,
    enabled: bool = False,
    enabled_capabilities: frozenset[str] = frozenset({"read"}),
    events: EventSink | None = None,
    secret_resolver: SecretResolver | None = None,
    transport: ExternalMcpTransport | None = None,
    discovery_responses: Mapping[str, Any] | None = None,
) -> tuple[ExternalMcpBridge | None, int]:
    """Construct an ``ExternalMcpBridge`` only when explicitly opted in.

    Returns ``(bridge_or_none, rejected_count)``. Unapproved, disabled,
    subprocess-bearing, secret-bearing, overflow, or invalid server entries are
    rejected without spawning processes or resolving secrets.
    """
    if enabled is not True:
        return None, 0
    if not isinstance(raw_servers, (list, tuple)):
        return None, 0
    policies: list[ExternalMcpServerPolicy] = []
    rejected = max(0, len(raw_servers) - 64)
    for entry in raw_servers[:64]:
        if not isinstance(entry, Mapping):
            rejected += 1
            continue
        try:
            policy = _parse_opt_in_server_policy(entry)
        except (ExternalMcpError, ValueError, TypeError):
            rejected += 1
            continue
        if policy is None:
            rejected += 1
            continue
        policies.append(policy)
    if not policies:
        return None, rejected
    try:
        bridge = ExternalMcpBridge(
            tuple(policies),
            transport=transport if transport is not None else _NoopDiscoveryTransport(),
            events=events if events is not None else _NullEventSink(),
            secret_resolver=secret_resolver if secret_resolver is not None else (lambda _name: None),
            enabled_capabilities=enabled_capabilities,
        )
    except ValueError:
        return None, rejected + len(policies)
    if discovery_responses is not None:
        for server_name, payload in discovery_responses.items():
            if not isinstance(server_name, str):
                rejected += 1
                continue
            try:
                bridge.on_tools_list_discovered(server_name, payload)
            except ExternalMcpError:
                rejected += 1
    # Also ingest any per-server cached tools/list payloads carried in raw_servers.
    for entry in raw_servers[:64]:
        if not isinstance(entry, Mapping):
            continue
        srv_name = entry.get("name")
        if not isinstance(srv_name, str) or srv_name not in bridge._servers:
            continue
        cached = entry.get("tools_list")
        if cached is None:
            cached = entry.get("discovered_tools")
        if cached is None:
            continue
        payload_obj: Any = cached if isinstance(cached, Mapping) else {"tools": cached}
        try:
            bridge.on_tools_list_discovered(srv_name, payload_obj)
        except ExternalMcpError:
            rejected += 1
    return bridge, rejected


def inspect_external_mcp_manifests(
    raw_servers: Any = None,
    *,
    opt_in: bool = False,
    enabled_capabilities: frozenset[str] = frozenset({"read"}),
    discovery_responses: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return scrubbed ``safe_manifest()`` metadata for opt-in external MCP discovery."""
    if opt_in is not True:
        return {
            "enabled": False,
            "status": "disabled",
            "enabled_capabilities": [],
            "servers": [],
            "rejected_count": 0,
        }
    bridge, rejected = load_opt_in_external_mcp_bridge(
        raw_servers,
        enabled=True,
        enabled_capabilities=enabled_capabilities,
        discovery_responses=discovery_responses,
    )
    if bridge is None:
        return {
            "enabled": True,
            "status": "warn" if rejected else "empty",
            "enabled_capabilities": sorted(enabled_capabilities),
            "servers": [],
            "rejected_count": rejected,
        }
    manifest = bridge.safe_manifest()
    servers_out = list(manifest["servers"])
    annotated_total = sum(
        len(bridge.tool_annotation_summary(str(srv["name"])))
        for srv in servers_out
        if isinstance(srv, Mapping) and isinstance(srv.get("name"), str)
    )
    return {
        "enabled": True,
        "status": "warn" if rejected else "ok",
        "enabled_capabilities": list(manifest["enabled_capabilities"]),
        "servers": servers_out,
        "annotated_count": annotated_total,
        "rejected_count": rejected,
    }
