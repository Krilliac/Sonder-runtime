"""Bounded JSON-RPC transport for the provider-neutral MCP contracts."""
from __future__ import annotations

import inspect
import json
import logging
import math
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, TextIO

logger = logging.getLogger(__name__)

from ...application.protocol.mcp_compatibility import (
    LegacyMcpContract, McpCompatibility, McpNegotiation, McpNegotiationError,
    SubscriptionNotificationRouter,
)
from ...application.protocol.mcp_tasks import McpTaskInvalidInput, McpTaskNotFound
from ...application.tools.generated_catalogs import GeneratedCatalogs
from ...application.ports.runtime_threads import Thread as owned_runtime_thread
from ...application.ports.tool_registry import ToolDescriptor


# Capabilities this transport serves only when the client advertised them too:
# the Tasks methods below are gated on the negotiated overlap.
_CLIENT_OPT_IN_CAPABILITIES = frozenset({"tasks"})
# Notifications waiting for the writer thread. A client that stops reading
# fills this and further notifications are dropped (and counted) instead of
# blocking the thread that produced the event.
_NOTIFICATION_QUEUE_MAX = 256
_WRITER_JOIN_SECONDS = 5.0
_RESPONSE_FLUSH_SECONDS = 0.5


@dataclass(frozen=True)
class McpTransportLimits:
    max_frame_bytes: int = 256_000
    max_tools: int = 256
    max_arguments_bytes: int = 64_000
    max_exchange_bytes: int = 1_024_000
    max_json_depth: int = 256
    max_discard_bytes: int = 16 * 1024 * 1024

    def __post_init__(self) -> None:
        if any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in (
            self.max_frame_bytes, self.max_tools, self.max_arguments_bytes,
            self.max_exchange_bytes, self.max_json_depth, self.max_discard_bytes,
        )):
            raise ValueError("MCP transport limits must be positive integers")


class McpTransportError(ValueError):
    """A bounded transport or protocol violation."""


class McpDiscardLimitExceeded(McpTransportError):
    """An oversized frame exceeded max_discard_bytes while discarding to newline."""


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _check_json_nesting_depth(raw: str, max_depth: int) -> None:
    """Reject deeply nested JSON frames before json.loads (Python 3.14+ parses 10k+)."""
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
                raise McpTransportError("MCP frame exceeds max_json_depth")
        elif ch in "}]" and depth > 0:
            depth -= 1


class _MethodNotFound(KeyError):
    """The request named a JSON-RPC method this transport does not serve."""


class McpProvider(Protocol):
    """Provider-neutral one-shot MCP exchange port.

    Implementations own their process/socket lifecycle.  The interface only
    carries the newline-delimited MCP bytes as text, so stream and subprocess
    providers share the same bounded exchange path without importing one
    another.
    """

    def run(self, request: str) -> tuple[str, str]:
        """Exchange a complete request stream and return stdout/stderr."""


class BoundedMcpProviderExchange:
    """Adapt any one-shot provider to the bounded MCP exchange boundary.

    The exchange deliberately does not decode, reorder, or filter JSON-RPC
    messages.  This preserves negotiated notifications and lets providers
    use the same stream semantics as :class:`StdioMcpTransport`.
    """

    def __init__(self, provider: McpProvider, *, limits: McpTransportLimits | None = None) -> None:
        if not callable(getattr(provider, "run", None)):
            raise ValueError("MCP provider must expose a callable run method")
        self._provider = provider
        self._limits = limits or McpTransportLimits()
        self._supported_run_kwargs = self._discover_run_kwargs(provider.run)

    @staticmethod
    def _discover_run_kwargs(run_fn: Any) -> frozenset[str]:
        candidates = (
            "cancel_check",
            "deadline_monotonic",
            "max_output_bytes",
            "max_stderr_bytes",
        )
        try:
            params = inspect.signature(run_fn).parameters
        except (TypeError, ValueError):
            return frozenset()
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return frozenset(candidates)
        return frozenset(
            name for name in candidates
            if name in params and params[name].kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        )

    def exchange(
        self,
        request: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
        deadline_monotonic: float | None = None,
    ) -> tuple[str, str]:
        if not isinstance(request, str):
            raise TypeError("MCP provider request must be text")
        if deadline_monotonic is not None and (
            isinstance(deadline_monotonic, bool)
            or not isinstance(deadline_monotonic, (int, float))
            or not math.isfinite(deadline_monotonic)
        ):
            raise ValueError("MCP provider deadline_monotonic must be a finite number")
        try:
            request_bytes = len(request.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise McpTransportError("MCP request is not valid UTF-8") from exc
        logger.debug(f"provider exchange request_bytes={request_bytes}")
        exchange_ratio = request_bytes / self._limits.max_exchange_bytes if self._limits.max_exchange_bytes else 1.0
        if exchange_ratio >= 0.8 and request_bytes <= self._limits.max_exchange_bytes:
            logger.warning(
                f"MCP provider request approaching size limit: "
                f"{request_bytes}/{self._limits.max_exchange_bytes} bytes ({exchange_ratio:.0%})"
            )
        if request_bytes > self._limits.max_exchange_bytes:
            raise McpTransportError("MCP request exceeds max_exchange_bytes")
        run_kwargs: dict[str, Any] = {}
        if "max_output_bytes" in self._supported_run_kwargs:
            run_kwargs["max_output_bytes"] = self._limits.max_exchange_bytes
        if "max_stderr_bytes" in self._supported_run_kwargs:
            run_kwargs["max_stderr_bytes"] = self._limits.max_exchange_bytes
        if cancel_check is not None and "cancel_check" in self._supported_run_kwargs:
            run_kwargs["cancel_check"] = cancel_check
        if deadline_monotonic is not None and "deadline_monotonic" in self._supported_run_kwargs:
            run_kwargs["deadline_monotonic"] = deadline_monotonic
        try:
            stdout, stderr = self._provider.run(request, **run_kwargs)
        except ValueError as exc:
            if getattr(exc, "is_output_limit", False):
                raise McpTransportError("MCP response exceeds max_exchange_bytes") from exc
            raise
        if not isinstance(stdout, str) or not isinstance(stderr, str):
            raise McpTransportError("MCP provider must return text stdout and stderr")
        try:
            response_bytes = len(stdout.encode("utf-8"))
            stderr_bytes = len(stderr.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise McpTransportError("MCP response is not valid UTF-8") from exc
        resp_ratio = response_bytes / self._limits.max_exchange_bytes if self._limits.max_exchange_bytes else 1.0
        if resp_ratio >= 0.8 and response_bytes <= self._limits.max_exchange_bytes:
            logger.warning(
                f"MCP provider response approaching size limit: "
                f"{response_bytes}/{self._limits.max_exchange_bytes} bytes ({resp_ratio:.0%})"
            )
        if response_bytes > self._limits.max_exchange_bytes:
            raise McpTransportError("MCP response exceeds max_exchange_bytes")
        if stderr_bytes > self._limits.max_exchange_bytes:
            raise McpTransportError("MCP stderr exceeds max_exchange_bytes")
        logger.debug(f"provider exchange completed response_bytes={response_bytes}")
        return stdout, stderr


class StdioMcpTransport:
    """Serve newline-delimited JSON-RPC over injectable text-like streams."""

    def __init__(
        self, input_stream: TextIO, output_stream: TextIO, *,
        compatibility: McpCompatibility, tool_catalog: Any = (), tool_handler: Any,
        task_handler: Any = None,
        legacy_contract: LegacyMcpContract | None = None,
        notifications: SubscriptionNotificationRouter | None = None,
        subscription_policy: Any = None,
        connection_id: str = "stdio", limits: McpTransportLimits | None = None,
        server_info_version: str | None = None,
    ) -> None:
        if not connection_id or not callable(getattr(input_stream, "readline", None)):
            raise ValueError("MCP transport requires an input stream and connection id")
        if not callable(getattr(output_stream, "write", None)):
            raise ValueError("MCP transport requires a writable output stream")
        if legacy_contract is not None and legacy_contract not in compatibility.legacy_contracts:
            raise McpTransportError(
                "legacy MCP transport declaration is not registered with compatibility"
            )
        self._input, self._output = input_stream, output_stream
        self._compatibility, self._handler = compatibility, tool_handler
        self._task_handler = task_handler
        self._legacy_contract = legacy_contract
        self._router, self._connection_id = notifications, connection_id
        self._limits = limits or McpTransportLimits()
        if server_info_version is not None and (
            not isinstance(server_info_version, str) or not server_info_version.strip()
        ):
            raise ValueError("MCP serverInfo version must be a non-empty string")
        # ``serverInfo.version`` names the implementation build. Callers that
        # predate this argument keep the historical negotiated contract label.
        self._server_info_version = server_info_version
        self._negotiation: McpNegotiation | None = None
        self._write_lock = threading.Lock()
        self._closing = False
        self._closed = False
        # ``subscription_policy`` (optional) exposes ``events`` (the exportable
        # kinds), ``authorize(event, params) -> scope`` which raises to refuse,
        # and ``project(event, payload, scopes) -> dict | None`` which returns
        # the outbound payload or None to withhold it from this connection.
        self._policy = subscription_policy
        self._scopes: dict[str, set[Any]] = {}
        self._scope_lock = threading.Lock()
        self._outbox: queue.Queue[Any] = queue.Queue(maxsize=_NOTIFICATION_QUEUE_MAX)
        self._writer: threading.Thread | None = None
        self._writer_lock = threading.Lock()
        self._drop_lock = threading.Lock()
        self.dropped_notifications = 0
        self._catalog = self._build_catalog(tool_catalog)
        if len(self._catalog) > self._limits.max_tools:
            raise McpTransportError("tool catalog exceeds max_tools")
        catalog_ratio = len(self._catalog) / self._limits.max_tools if self._limits.max_tools else 1.0
        if catalog_ratio >= 0.8:
            logger.warning(
                f"tool catalog approaching limit: {len(self._catalog)}/{self._limits.max_tools} "
                f"tools ({catalog_ratio:.0%}), connection_id={self._connection_id!r}"
            )
        logger.debug(
            f"StdioMcpTransport initialized connection_id={self._connection_id!r} "
            f"tools={len(self._catalog)}"
        )
        logger.info(f"MCP transport ready connection_id={self._connection_id!r}, tools={len(self._catalog)}")

    def _build_catalog(self, source: Any) -> tuple[dict[str, Any], ...]:
        if hasattr(source, "mcp"):
            source = source.mcp
        if isinstance(source, Mapping) and "tools" in source:
            tools = source["tools"]
        elif hasattr(source, "list_all"):
            tools = GeneratedCatalogs.generate(source).mcp["tools"]
        else:
            tools = source
        result = []
        for tool in tools or ():
            if len(result) >= self._limits.max_tools:
                raise McpTransportError("tool catalog exceeds max_tools")
            if isinstance(tool, Mapping):
                item = dict(tool)
                item.setdefault("inputSchema", {"type": "object"})
                item.setdefault("description", "")
                item.setdefault("name", "")
            elif isinstance(tool, ToolDescriptor):
                item = {"name": tool.name, "description": tool.description,
                        "inputSchema": dict(tool.input_schema or {"type": "object"})}
            else:
                item = {"name": str(getattr(tool, "name", "")),
                        "description": str(getattr(tool, "description", "")),
                        "inputSchema": dict(getattr(tool, "input_schema", {}) or {"type": "object"})}
            if not isinstance(item["name"], str) or not item["name"].strip():
                raise McpTransportError("tool catalog contains an invalid name")
            result.append(item)
        names = [item["name"] for item in result]
        if len(set(names)) != len(names):
            raise McpTransportError("tool catalog contains duplicate names")
        return tuple(sorted(result, key=lambda item: item["name"]))

    @property
    def negotiation(self) -> McpNegotiation | None:
        return self._negotiation

    def close(self) -> None:
        """Flush queued notifications, mark closed, detach active subscriptions."""
        self._closing = True
        self._detach()
        self._stop_writer()
        # A plain store, not the write lock: a client that stopped reading can
        # leave the writer holding that lock inside a blocked write, and closing
        # must not wait on it.
        self._closed = True

    def _detach(self) -> None:
        if self._router is not None:
            self._router.unsubscribe(self._connection_id)
        with self._scope_lock:
            self._scopes.clear()

    @staticmethod
    def _scope_matches_parent(scope: Any, parent_session_id: str) -> bool:
        return getattr(scope, "parent_session_id", scope) == parent_session_id

    def _ensure_writer(self) -> None:
        with self._writer_lock:
            if self._writer is None and not self._closed:
                self._writer = owned_runtime_thread(
                    target=self._drain_outbox, daemon=True,
                    name=f"mcp-notify-{self._connection_id}",
                )
                self._writer.start()

    def _stop_writer(self) -> None:
        with self._writer_lock:
            writer = self._writer
        if writer is None or writer is threading.current_thread():
            return
        queued = False
        try:
            self._outbox.put_nowait(None)
            queued = True
        except queue.Full:
            pass
        if queued:
            writer.join(_RESPONSE_FLUSH_SECONDS)
        if writer.is_alive():
            self._closed = True
            while True:
                try:
                    self._outbox.get_nowait()
                    self._outbox.task_done()
                except queue.Empty:
                    break
            try:
                self._outbox.put_nowait(None)
            except queue.Full:
                pass
            writer.join(_WRITER_JOIN_SECONDS)
        if not writer.is_alive():
            with self._writer_lock:
                if self._writer is writer:
                    self._writer = None

    def flush_notifications(self, timeout: float = 5.0) -> bool:
        """Wait until queued notifications were written or dropped."""
        deadline = time.monotonic() + timeout
        while self._outbox.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.001)
        return True

    def _drain_outbox(self) -> None:
        while True:
            item = self._outbox.get()
            try:
                if item is None or self._closed:
                    return
                self._deliver(item)
            finally:
                self._outbox.task_done()
            if self._closed:
                return

    def _deliver(self, item: Mapping[str, Any]) -> None:
        try:
            self._write(item)
        except McpTransportError as exc:
            logger.warning(
                f"dropping MCP notification connection_id={self._connection_id!r}: {exc}"
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                f"closing broken MCP transport during notification "
                f"connection_id={self._connection_id!r}: {type(exc).__name__}"
            )
            self._closed = True
            self._detach()
        except Exception as exc:
            logger.warning(
                f"dropping MCP notification connection_id={self._connection_id!r}: "
                f"{type(exc).__name__}"
            )

    def serve(self) -> int:
        logger.info(f"MCP serve loop started connection_id={self._connection_id!r}")
        logger.debug(f"serve loop starting connection_id={self._connection_id!r}")
        count = 0
        try:
            while True:
                try:
                    raw = self._input.readline(self._limits.max_frame_bytes + 1)
                except UnicodeDecodeError as exc:
                    logger.error(
                        f"MCP transport decode error connection_id={self._connection_id!r}: {exc}",
                        exc_info=True,
                    )
                    count += 1
                    self._write_response_or_fallback(
                        self._error(None, -32700, "MCP frame is not UTF-8")
                    )
                    break
                except (OSError, ValueError) as exc:
                    logger.warning(
                        f"MCP input stream closed connection_id={self._connection_id!r}: "
                        f"{type(exc).__name__}"
                    )
                    break
                if raw in (b"", ""):
                    break
                oversized = self._oversized(raw)
                if not oversized and (
                    raw.strip() == b"" if isinstance(raw, bytes) else raw.strip() == ""
                ):
                    continue
                count += 1
                abort_stream = False
                try:
                    if oversized:
                        # readline stopped mid-line: discard the rest of this line
                        # so its tail is never read back as a separate frame.
                        initial_bytes = (
                            len(raw)
                            if isinstance(raw, bytes)
                            else len(raw.encode("utf-8", errors="replace"))
                        )
                        self._discard_rest_of_line(initial_bytes=initial_bytes)
                        raise McpTransportError("MCP frame exceeds max_frame_bytes")
                    response = self._dispatch(self._decode_frame(raw))
                except McpDiscardLimitExceeded as exc:
                    logger.error(
                        f"MCP transport discard limit exceeded connection_id={self._connection_id!r}: {exc}",
                        exc_info=True,
                    )
                    response = self._error(None, -32700, str(exc))
                    abort_stream = True
                except McpTransportError as exc:
                    logger.error(
                        f"MCP transport protocol error connection_id={self._connection_id!r}: {exc}",
                        exc_info=True,
                    )
                    response = self._error(None, -32700, str(exc))
                if response is not None:
                    if not self._write_response_or_fallback(response):
                        break
                if abort_stream:
                    break
        finally:
            self.close()
            logger.debug(f"serve loop ended connection_id={self._connection_id!r} frames_processed={count}")
            logger.info(f"MCP serve loop ended connection_id={self._connection_id!r}, frames_processed={count}")
        return count

    def _write_response_or_fallback(self, response: dict[str, Any]) -> bool:
        """Write a response or degrade to a bounded error. Returns False if stream broke."""
        # Notifications produced while this request was handled go out first, so
        # a client sees them before the response. The wait is bounded: a client
        # that stopped reading must not hold the serve loop here indefinitely.
        self.flush_notifications(_RESPONSE_FLUSH_SECONDS)
        try:
            self._write(response)
            return True
        except McpTransportError as exc:
            # An oversized result must not end the session; answer
            # the request with a bounded error instead.
            logger.error(
                f"MCP response dropped connection_id={self._connection_id!r}: {exc}"
            )
            fallbacks = (
                self._error(response.get("id"), -32603, str(exc)),
                self._error(None, -32603, str(exc)),
                self._error(None, -32603, "response too large"),
            )
            for candidate in fallbacks:
                try:
                    self._write(candidate)
                    return True
                except McpTransportError:
                    continue
                except (OSError, ValueError) as write_exc:
                    logger.warning(
                        f"MCP output stream closed connection_id={self._connection_id!r}: "
                        f"{type(write_exc).__name__}"
                    )
                    return False
            logger.error(
                f"MCP fallback error exceeded max_frame_bytes connection_id={self._connection_id!r}"
            )
            return True
        except (OSError, ValueError) as exc:
            logger.warning(
                f"MCP output stream closed connection_id={self._connection_id!r}: "
                f"{type(exc).__name__}"
            )
            return False

    def _oversized(self, raw: str | bytes) -> bool:
        """Whether readline hit the frame bound before the line ended."""
        newline = b"\n" if isinstance(raw, bytes) else "\n"
        return len(raw) > self._limits.max_frame_bytes and not raw.endswith(newline)

    def _discard_rest_of_line(self, *, initial_bytes: int = 0) -> None:
        discarded = initial_bytes
        limit = self._limits.max_discard_bytes
        if discarded > limit:
            raise McpDiscardLimitExceeded(
                "oversized MCP frame exceeded max_discard_bytes; aborting stream"
            )
        while True:
            try:
                chunk = self._input.readline(self._limits.max_frame_bytes + 1)
            except UnicodeDecodeError as exc:
                raise McpDiscardLimitExceeded(
                    "oversized MCP frame is not valid UTF-8; aborting stream"
                ) from exc
            except (OSError, ValueError):
                return
            if chunk in (b"", ""):
                return
            discarded += (
                len(chunk)
                if isinstance(chunk, bytes)
                else len(chunk.encode("utf-8", errors="replace"))
            )
            if chunk.endswith(b"\n" if isinstance(chunk, bytes) else "\n"):
                return
            if discarded > limit:
                raise McpDiscardLimitExceeded(
                    "oversized MCP frame exceeded max_discard_bytes; aborting stream"
                )

    def _decode_frame(self, raw: str | bytes) -> dict[str, Any]:
        if isinstance(raw, bytes):
            if len(raw) > self._limits.max_frame_bytes:
                raise McpTransportError("MCP frame exceeds max_frame_bytes")
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise McpTransportError("MCP frame is not UTF-8") from exc
        try:
            encoded_size = len(raw.encode("utf-8"))
        except UnicodeEncodeError as exc:  # a lone surrogate in a text stream
            raise McpTransportError("MCP frame is not UTF-8") from exc
        if encoded_size > self._limits.max_frame_bytes:
            raise McpTransportError("MCP frame exceeds max_frame_bytes")
        _check_json_nesting_depth(raw, self._limits.max_json_depth)
        try:
            value = json.loads(raw, parse_constant=_reject_json_constant)
        except (TypeError, ValueError, RecursionError) as exc:
            # ValueError covers JSONDecodeError, non-finite constants, and an
            # integer past the int-conversion digit limit; RecursionError is
            # deep nesting. serve() handles only McpTransportError, so anything
            # else from one short hostile line used to end the session.
            raise McpTransportError("invalid JSON-RPC frame") from exc
        if not isinstance(value, dict):
            raise McpTransportError("JSON-RPC frame must be an object")
        return value

    def _dispatch(self, request: dict[str, Any]) -> dict[str, Any] | None:
        request_id = request.get("id")
        notification = "id" not in request
        logger.debug(f"dispatch method={request.get('method')!r} notification={notification}")
        id_valid = notification or self._valid_id(request_id)
        if request.get("jsonrpc") != "2.0" or not id_valid:
            return self._error(request_id if id_valid else None, -32600, "invalid request")
        method = request.get("method")
        if not isinstance(method, str) or not method or len(method) > 128:
            return self._error(request_id, -32600, "invalid method")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "params must be an object")
        try:
            result = self._call(method, params)
        except McpNegotiationError as exc:
            return None if notification else self._error(request_id, -32001, str(exc))
        except McpTransportError as exc:
            return None if notification else self._error(request_id, -32602, str(exc))
        except McpTaskInvalidInput as exc:
            return None if notification else self._error(request_id, -32602, str(exc))
        except McpTaskNotFound as exc:
            return None if notification else self._error(request_id, -32601, str(exc))
        except _MethodNotFound as exc:
            if notification:
                logger.debug(
                    f"ignoring unsupported MCP notification method={method!r}, "
                    f"connection_id={self._connection_id!r}"
                )
                return None
            return self._error(request_id, -32601, "method not found: %s" % exc.args[0])
        except KeyError as exc:
            if method == "tools/call" and len(exc.args) == 1 and exc.args[0] == params.get("name"):
                return None if notification else self._error(request_id, -32601, str(exc))
            logger.error(
                f"unhandled KeyError in MCP handler method={method!r}, "
                f"connection_id={self._connection_id!r}",
                exc_info=True,
            )
            return None if notification else self._error(request_id, -32603, "internal MCP handler error")
        except Exception:
            logger.error(
                f"unhandled exception in MCP handler method={method!r}, "
                f"connection_id={self._connection_id!r}",
                exc_info=True,
            )
            return None if notification else self._error(request_id, -32603, "internal MCP handler error")
        if notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        logger.debug(f"_call method={method!r}")
        if method == "ping":
            # MCP liveness check: valid in any session state, empty result.
            return {}
        if method == "initialize":
            versions = params.get("protocolVersions", params.get("protocolVersion"))
            if isinstance(versions, str):
                versions = (versions,)
            if not isinstance(versions, (list, tuple)) or not all(isinstance(v, str) for v in versions):
                raise McpNegotiationError("initialize requires protocolVersions")
            capabilities = params.get("capabilities", {})
            if not isinstance(capabilities, dict):
                raise McpNegotiationError("client capabilities must be an object")
            self._negotiation = self._compatibility.negotiate(
                tuple(versions),
                client_capabilities=tuple(str(k) for k in capabilities),
                legacy_contract=self._legacy_contract,
            )
            logger.debug(
                f"MCP negotiation agreed version={self._negotiation.agreed_version!r} "
                f"capabilities={sorted(self._negotiation.capabilities)}"
            )
            logger.info(
                f"MCP session negotiated version={self._negotiation.agreed_version!r}, "
                f"capabilities={sorted(self._negotiation.capabilities)}"
            )
            # Advertise what this server supports, not the intersection with
            # the client's own capability keys: MCP capabilities are declared
            # per side, and a client that sent ``{}`` would otherwise be told
            # this server has no tools. A capability this session serves only
            # on the client's opt-in (MCP Tasks) is advertised only once
            # negotiated, so the result never promises a method that the
            # session would then refuse.
            negotiated = set(self._negotiation.capabilities)
            advertised = [
                name for name in self._negotiation.server_capabilities
                if name not in _CLIENT_OPT_IN_CAPABILITIES or name in negotiated
            ]
            return {"protocolVersion": self._negotiation.agreed_version,
                    "capabilities": {
                        name: self._capability_detail(name) for name in advertised
                    },
                    "serverInfo": {
                        "name": "sonder-runtime",
                        "version": self._server_info_version
                        or self._negotiation.server_version,
                    }}
        if self._negotiation is None:
            raise McpTransportError("initialize is required")
        if method == "notifications/initialized":
            return {}
        if method in {"tasks/get", "tasks/cancel", "tasks/update"}:
            if "tasks" not in (self._negotiation.capabilities if self._negotiation else ()):
                raise McpTransportError("MCP Tasks capability was not negotiated")
            if not callable(self._task_handler):
                raise McpTransportError("MCP Tasks handler is not configured")
            result = self._task_handler(method, params)
            if not isinstance(result, Mapping):
                raise McpTransportError("MCP Tasks handler returned an invalid result")
            return dict(result)
        if method == "tools/list":
            return {"tools": list(self._catalog)}
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            logger.debug(f"tools/call name={name!r}")
            if not isinstance(name, str) or not name:
                raise McpTransportError("tools/call requires name")
            if not isinstance(arguments, dict):
                raise McpTransportError("tools/call arguments must be an object")
            try:
                encoded_args = json.dumps(
                    arguments, separators=(",", ":"), allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise McpTransportError("tool arguments must be finite JSON") from exc
            if len(encoded_args) > self._limits.max_arguments_bytes:
                raise McpTransportError("tool arguments exceed max_arguments_bytes")
            value = self._handler(name, arguments) if callable(self._handler) else self._handler.handle(name, arguments)
            if self._negotiation is not None and self._negotiation.agreed_version != "2.0":
                return self._standard_tool_result(value)
            return dict(value) if isinstance(value, Mapping) else {"output": value}
        if method == "sonder/subscribe":
            event = params.get("event")
            logger.debug(f"sonder/subscribe event={event!r} connection_id={self._connection_id!r}")
            if "notifications" not in self._negotiation.capabilities:
                raise McpTransportError("MCP notifications capability was not negotiated")
            if (
                self._router is None
                or not isinstance(event, str)
                or not event.strip()
                or len(event) > 128
            ):
                raise McpTransportError("subscription router and event are required")
            if self._policy is not None:
                if event not in self._policy.events:
                    raise McpTransportError("event is not available for subscription")
                scope = self._policy.authorize(event, params)
                scope_parent = getattr(scope, "parent_session_id", None)
                with self._scope_lock:
                    bucket = self._scopes.setdefault(event, set())
                    if isinstance(scope_parent, str):
                        stale = {
                            item for item in bucket
                            if self._scope_matches_parent(item, scope_parent)
                        }
                        bucket.difference_update(stale)
                    bucket.add(scope)
            self._router.subscribe(self._connection_id, event, self._on_notification)
            self._ensure_writer()
            return {"subscribed": event}
        if method == "sonder/unsubscribe":
            event = params.get("event")
            parent_session_id = params.get("parent_session_id")
            if parent_session_id is not None and (
                not isinstance(parent_session_id, str)
                or not 1 <= len(parent_session_id) <= 128
            ):
                raise McpTransportError("parent_session_id must be a non-empty string")
            logger.debug(f"sonder/unsubscribe event={event!r} connection_id={self._connection_id!r}")
            if isinstance(parent_session_id, str):
                empty_events: list[str] = []
                with self._scope_lock:
                    target_events = [event] if isinstance(event, str) else list(self._scopes)
                    for ev in target_events:
                        bucket = self._scopes.get(ev)
                        if bucket is None:
                            if isinstance(event, str):
                                empty_events.append(ev)
                            continue
                        matching = {
                            item for item in bucket
                            if self._scope_matches_parent(item, parent_session_id)
                        }
                        bucket.difference_update(matching)
                        if not bucket:
                            self._scopes.pop(ev, None)
                            empty_events.append(ev)
                if self._router is not None:
                    for ev in empty_events:
                        self._router.unsubscribe(self._connection_id, ev)
                return {"unsubscribed": event}
            if self._router is not None:
                self._router.unsubscribe(self._connection_id, event if isinstance(event, str) else None)
            with self._scope_lock:
                if isinstance(event, str):
                    self._scopes.pop(event, None)
                else:
                    self._scopes.clear()
            return {"unsubscribed": event}
        raise _MethodNotFound(method)

    def _capability_detail(self, name: str) -> dict[str, Any]:
        if name == "notifications" and self._policy is not None:
            return {"events": sorted(self._policy.events)}
        return {}

    @staticmethod
    def _valid_id(value: Any) -> bool:
        return value is None or (isinstance(value, (str, int)) and not isinstance(value, bool))

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @staticmethod
    def _standard_tool_result(value: Any) -> dict[str, Any]:
        """Render standard MCP CallToolResult without changing legacy 2.0."""
        if isinstance(value, Mapping) and "content" in value:
            return dict(value)
        structured = dict(value) if isinstance(value, Mapping) else {"value": value}
        return {
            "content": [{
                "type": "text",
                "text": json.dumps(
                    structured, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                ),
            }],
            "structuredContent": structured,
        }

    def _write(self, value: Mapping[str, Any]) -> None:
        try:
            encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise McpTransportError("MCP response must be finite JSON") from exc
        if len(encoded.encode("utf-8")) > self._limits.max_frame_bytes:
            raise McpTransportError("MCP response exceeds max_frame_bytes")
        with self._write_lock:
            if self._closed:
                raise McpTransportError("MCP transport is closed")
            self._output.write(encoded + "\n")
            flush = getattr(self._output, "flush", None)
            if callable(flush):
                flush()

    def _on_notification(self, event: str, payload: Mapping[str, Any]) -> None:
        """Queue one notification for the writer thread; never blocks the caller."""
        if self._closed or self._closing:
            return
        try:
            outbound: Mapping[str, Any] | None = payload
            if self._policy is not None:
                with self._scope_lock:
                    scopes = frozenset(self._scopes.get(event, ()))
                check_fn = getattr(self._policy, "check_and_project", None)
                if callable(check_fn):
                    outbound, dead_scopes = check_fn(event, payload, scopes)
                    if dead_scopes:
                        with self._scope_lock:
                            bucket = self._scopes.get(event)
                            if bucket is not None:
                                bucket.difference_update(dead_scopes)
                                empty = not bucket
                                if empty:
                                    del self._scopes[event]
                            else:
                                empty = False
                        if empty and self._router is not None:
                            self._router.unsubscribe(self._connection_id, event)
                else:
                    outbound = self._policy.project(event, payload, scopes)
            if outbound is None:
                return
            frame = {"jsonrpc": "2.0", "method": "notifications/event",
                     "params": {"event": event, "payload": dict(outbound)}}
        except Exception as exc:
            logger.warning(
                f"dropping MCP notification event={event!r} "
                f"connection_id={self._connection_id!r}: {type(exc).__name__}"
            )
            return
        self._ensure_writer()
        try:
            self._outbox.put_nowait(frame)
        except queue.Full:
            with self._drop_lock:
                self.dropped_notifications += 1
                first = self.dropped_notifications == 1
            if first:
                logger.warning(
                    f"MCP client is not reading; dropping notifications "
                    f"connection_id={self._connection_id!r}"
                )


__all__ = ["McpTransportError", "McpTransportLimits", "StdioMcpTransport"]
