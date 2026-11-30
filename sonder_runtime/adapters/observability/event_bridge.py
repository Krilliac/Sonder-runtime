"""Bridge selected EventSink events into the redacting telemetry export.

The EventSink is the durable audit path (operations.db) and carries free text
in ``summary`` and arbitrary structure in ``detail``.  Only an explicit
allowlist of content-free application event codes crosses into live
telemetry; everything else -- including authentication failures, which can
carry client addresses, and permission receipts, which name paths -- stays
local.  For bridged events ``summary`` is never exported and ``detail`` is
sanitized with the LocalObservabilitySink field rules before it reaches the
``RedactingTelemetrySink``.

A second, translating path serves Observatory's agent topology and its
duplicate-worker detector: the internal ``agent.delegation.accepted`` and
``agent.delegation.terminal`` codes also produce ``agent.spawned`` and
``agent.completed|failed|cancelled``.  Those events are built field by field
from identifiers that pass the correlation-id grammar, a closed status map and
a keyed digest of the work; nothing is copied through, so prompt text, paths,
error messages and secrets cannot reach the stream.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping

from ...application.observability.runtime_telemetry import (
    salted_digest,
    sanitize_correlation_id,
)
from ...application.ports.telemetry_sink import TelemetryEvent, TelemetrySink
from ...domain.agents.roles import AgentRole
from ..local_observability import SEVERITIES, sanitize_event_detail

EXPORTED_EVENT_CODES = frozenset({
    "model.escalation.decided",
    "model.escalation.outcome",
    "agent.delegation.accepted",
})


_DIGEST_RAW = frozenset("0123456789abcdef")
_TERMINAL_CODES = {
    "succeeded": "agent.completed",
    "failed": "agent.failed",
    "timed_out": "agent.failed",
    "cancelled": "agent.cancelled",
}
_AGENT_ROLES = frozenset(role.value for role in AgentRole)


@dataclass(frozen=True)
class _Translated:
    event_code: str
    fields: Mapping[str, object]
    agent_id: str


def _identifier(value: object) -> str | None:
    return sanitize_correlation_id(value)


def _role(value: object) -> str | None:
    return value if isinstance(value, str) and value in _AGENT_ROLES else None


def _work_digest(value: object) -> str | None:
    if isinstance(value, str) and 32 <= len(value) <= 128 and set(value) <= _DIGEST_RAW:
        return salted_digest(value)
    return None


def _spawned(detail: Mapping[str, object]) -> list[_Translated]:
    child = _identifier(detail.get("child_id"))
    if child is None:
        return []
    fields: dict[str, object] = {}
    for key, value in (
        ("delegation_id", _identifier(detail.get("delegation_id"))),
        ("parent", _identifier(detail.get("parent_id"))),
        ("role", _role(detail.get("role"))),
        ("task_hash", _work_digest(detail.get("work_digest"))),
    ):
        if value is not None:
            fields[key] = value
    return [_Translated("agent.spawned", fields, child)]


def _terminal(detail: Mapping[str, object]) -> list[_Translated]:
    child = _identifier(detail.get("child_id"))
    status = detail.get("status")
    code = _TERMINAL_CODES.get(status) if isinstance(status, str) else None
    if child is None or code is None:
        return []
    fields: dict[str, object] = {"terminal_status": status}
    delegation = _identifier(detail.get("delegation_id"))
    if delegation is not None:
        fields["delegation_id"] = delegation
    steps = detail.get("steps")
    if type(steps) is int and 0 <= steps <= 1_000_000:
        fields["steps"] = steps
    error = detail.get("error_code")
    if code == "agent.failed" and isinstance(error, str):
        clean = _identifier(error)
        if clean is not None:
            fields["error_code"] = clean
    return [_Translated(code, fields, child)]


_TRANSLATORS: Mapping[str, Callable[[Mapping[str, object]], list[_Translated]]] = {
    "agent.delegation.accepted": _spawned,
    "agent.delegation.terminal": _terminal,
}
# Detail keys consumed only by the translators above (the work digest in
# particular); the pass-through event keeps its original shape without them.
_WITHHELD_DETAIL = frozenset({"work_digest", "parent_id", "role"})


class EventSinkTelemetryBridge:
    """EventSink-shaped delegate that forwards allowlisted codes to telemetry."""

    def __init__(
        self,
        telemetry: TelemetrySink,
        redactor,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if telemetry is None or redactor is None:
            raise TypeError("telemetry sink and redactor are required")
        self._telemetry = telemetry
        self._redactor = redactor
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.rejected_events = 0

    def emit(
        self,
        event_code: str,
        *,
        summary: str,
        detail: dict | None = None,
        severity: str = "INFO",
        correlation_id: str | None = None,
        operation_id: str | None = None,
    ) -> None:
        del summary  # free text: never exported
        translator = _TRANSLATORS.get(event_code)
        if event_code not in EXPORTED_EVENT_CODES and translator is None:
            return
        level = severity.upper() if isinstance(severity, str) else "INFO"
        level = level if level in SEVERITIES else "INFO"
        correlation = sanitize_correlation_id(correlation_id)
        run = sanitize_correlation_id(operation_id)
        source = detail if type(detail) is dict else {}
        if event_code in EXPORTED_EVENT_CODES:
            try:
                fields = sanitize_event_detail(
                    {k: v for k, v in source.items() if k not in _WITHHELD_DETAIL},
                    self._redactor,
                )
                fields["severity"] = level
                self._telemetry.emit(TelemetryEvent(
                    event_code=event_code,
                    occurred_at=self._clock(),
                    fields=fields,
                    correlation_id=correlation,
                    run_id=run,
                    level=level,
                ))
            except Exception:
                self.rejected_events += 1
        if translator is not None:
            try:
                for item in translator(source):
                    out_level = "WARNING" if item.event_code == "agent.failed" else level
                    self._telemetry.emit(TelemetryEvent(
                        event_code=item.event_code,
                        occurred_at=self._clock(),
                        fields={**item.fields, "severity": out_level},
                        correlation_id=correlation,
                        run_id=run,
                        agent_id=item.agent_id,
                        level=out_level,
                    ))
            except Exception:
                self.rejected_events += 1


class TeeEventSink:
    """Deliver each event to the authoritative sink, then to optional siblings.

    The primary is called first with the untouched event and its exceptions
    propagate exactly as before; a sibling can neither suppress nor fail the
    durable write.
    """

    def __init__(self, primary, *siblings) -> None:
        if primary is None:
            raise TypeError("a primary EventSink is required")
        self._primary = primary
        self._siblings = tuple(sibling for sibling in siblings if sibling is not None)

    def emit(self, event_code: str, **kwargs) -> None:
        try:
            self._primary.emit(event_code, **kwargs)
        finally:
            for sibling in self._siblings:
                try:
                    sibling.emit(event_code, **kwargs)
                except Exception:
                    pass


__all__ = ["EXPORTED_EVENT_CODES", "EventSinkTelemetryBridge", "TeeEventSink"]
