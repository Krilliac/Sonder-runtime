"""Offline auxiliary placement and signed, redacted Observatory plans.

Adapted from Wave-25 ``lane08`` (``igpu_aux_scheduler.py``). The caller supplies
immutable broker evidence and a fresh passive sample. A plan reports a
recommendation and its CPU fallback with ``dry_run=True`` and
``dispatch_authorized=False``. Zero device APIs, zero executor, zero ``mmap``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from threading import Lock
from typing import Protocol, TypeGuard, cast

PLAN_PROTOCOL = "sonder.igpu.schedule_plan/1"
_PLAN_DOMAIN = (PLAN_PROTOCOL + "\n").encode("ascii")
_MAX_PLAN_BYTES = 1024
_MAX_LEASE_BYTES = 8192
_MAX_INTEGER = (1 << 53) - 1

UMA_PRESSURE_LIMIT_BP = 5000
LAUNCH_AMORTIZATION_FLOOR_BYTES = 256 * 1024
THERMAL_TRIP_MILLIC = 85_000
QUEUE_P95_TRIP_US = 250
RECOVERY_TICKS = 3
MAX_SAMPLE_AGE_MS = 500
MIN_GAIN_PERCENT = 10


class Workload(StrEnum):
    W1 = "W1"
    W2 = "W2"
    W3 = "W3"
    W4 = "W4"
    W5 = "W5"
    W6 = "W6"


class Placement(StrEnum):
    CPU_CCD0_VCACHE = "CPU_CCD0_VCACHE"
    CPU_CCD1_BACKGROUND = "CPU_CCD1_BACKGROUND"
    IGPU_RDNA2_AUX = "IGPU_RDNA2_AUX"


class _Reason(StrEnum):
    IGPU_CANDIDATE = "IGPU_CANDIDATE"
    TRAINING_ACTIVE_OR_UNKNOWN = "TRAINING_ACTIVE_OR_UNKNOWN"
    LATENCY_CRITICAL = "LATENCY_CRITICAL"
    TICK_STALE_OR_REPLAYED = "TICK_STALE_OR_REPLAYED"
    TELEMETRY_INVALID = "TELEMETRY_INVALID"
    DEVICE_UNHEALTHY = "DEVICE_UNHEALTHY"
    THERMAL_TRIP = "THERMAL_TRIP"
    LATENCY_TRIP = "LATENCY_TRIP"
    BREAKER_COOLDOWN = "BREAKER_COOLDOWN"
    WDDM_HEADROOM_LOW_OR_UNKNOWN = "WDDM_HEADROOM_LOW_OR_UNKNOWN"
    UMA_PRESSURE_HIGH = "UMA_PRESSURE_HIGH"
    BELOW_LAUNCH_FLOOR = "BELOW_LAUNCH_FLOOR"
    MODEL_GAIN_INSUFFICIENT = "MODEL_GAIN_INSUFFICIENT"
    LEASE_NOT_GRANTED = "LEASE_NOT_GRANTED"
    LEASE_UNVERIFIED = "LEASE_UNVERIFIED"
    LEASE_UMA_BUDGET_EXCEEDED = "LEASE_UMA_BUDGET_EXCEEDED"


@dataclass(frozen=True, slots=True)
class WorkRequest:
    workload: Workload
    payload_bytes: int
    peak_uma_bytes: int
    estimated_igpu_us: int
    estimated_ccd1_us: int


@dataclass(frozen=True, slots=True)
class SchedulerTick:
    tick_id: int
    now_wall_ms: int
    now_mono_ms: int
    sampled_mono_ms: int
    dgpu_training_active: bool | None
    lease_status: str
    uma_pressure_bp: int | None
    wddm_vram_headroom_low: bool | None
    device_healthy: bool | None
    temperature_millic: int | None
    queue_p95_us: int | None


@dataclass(frozen=True, slots=True, repr=False)
class LeaseEvidence:
    token: bytes
    context: bytes
    key: bytes = field(repr=False)
    receipt: Mapping[str, object] = field(repr=False)


class _EventEmitter(Protocol):
    def emit(self, event: object) -> object: ...


LiveAdmissionVerifier = Callable[[bytes, bytes, bytes, Mapping[str, object]], bool]
_PLAN_FIELDS = frozenset({
    "protocol",
    "tick_id",
    "workload",
    "placement",
    "cpu_fallback",
    "reason",
    "breaker_open",
    "dry_run",
    "dispatch_authorized",
    "mac",
})


def _uint(value: object, low: int = 0, high: int = _MAX_INTEGER) -> TypeGuard[int]:
    return type(value) is int and low <= value <= high


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _valid_key(key: object) -> TypeGuard[bytes]:
    return type(key) is bytes and len(key) == 32


def _mac(payload: Mapping[str, object], key: bytes) -> str:
    return hmac.new(key, _PLAN_DOMAIN + _canonical(payload), hashlib.sha256).hexdigest()


def _cpu_fallback(workload: Workload) -> Placement:
    if workload is Workload.W5:
        return Placement.CPU_CCD0_VCACHE
    return Placement.CPU_CCD1_BACKGROUND


def verify_schedule_plan(
    raw: bytes,
    key: bytes,
    *,
    expected_tick_id: int,
) -> dict[str, object] | None:
    """Check the plan HMAC, exact schema and caller-selected tick in a broker session."""
    if (
        type(raw) is not bytes
        or not 0 < len(raw) <= _MAX_PLAN_BYTES
        or not _valid_key(key)
        or not _uint(expected_tick_id)
    ):
        return None
    try:
        parsed: object = json.loads(raw.decode("ascii"))
        if not isinstance(parsed, dict) or set(parsed) != _PLAN_FIELDS or _canonical(parsed) != raw:
            return None
        plan = cast(dict[str, object], parsed)
        tag = plan["mac"]
        if not isinstance(tag, str) or len(tag) != 64 or not tag.isascii():
            return None
        body = {name: value for name, value in plan.items() if name != "mac"}
        if not hmac.compare_digest(tag, _mac(body, key)):
            return None
        tick_id = plan["tick_id"]
        if (
            plan["protocol"] != PLAN_PROTOCOL
            or not _uint(tick_id)
            or tick_id != expected_tick_id
            or plan["dry_run"] is not True
            or plan["dispatch_authorized"] is not False
            or type(plan["breaker_open"]) is not bool
        ):
            return None
        raw_workload = plan["workload"]
        raw_placement = plan["placement"]
        raw_reason = plan["reason"]
        if (
            not isinstance(raw_workload, str)
            or not isinstance(raw_placement, str)
            or not isinstance(raw_reason, str)
        ):
            return None
        workload = Workload(raw_workload)
        fallback = _cpu_fallback(workload)
        placement = Placement(raw_placement)
        reason = _Reason(raw_reason)
        if plan["cpu_fallback"] != fallback:
            return None
        if placement is Placement.IGPU_RDNA2_AUX:
            if (
                workload is Workload.W5
                or plan["breaker_open"] is not False
                or reason is not _Reason.IGPU_CANDIDATE
            ):
                return None
        elif placement is not fallback or reason is _Reason.IGPU_CANDIDATE:
            return None
        return plan
    except (ValueError, TypeError, RecursionError):
        return None


def emit_schedule_plan_event(
    producer: _EventEmitter,
    plan_raw: bytes,
    key: bytes,
    *,
    expected_tick_id: int,
    occurred_at: datetime,
    session_id: str | None = None,
    run_id: str | None = None,
    correlation_id: str | None = None,
) -> bool:
    """Verify a signed schedule plan and emit a redacted Observatory telemetry event."""
    from sonder_runtime.application.ports.telemetry_sink import TelemetryEvent

    verified = verify_schedule_plan(plan_raw, key, expected_tick_id=expected_tick_id)
    if verified is None:
        return False
    event = TelemetryEvent(
        event_code="igpu.schedule_plan",
        occurred_at=occurred_at,
        session_id=session_id,
        run_id=run_id,
        correlation_id=correlation_id,
        fields={"igpu_schedule_plan": verified},
    )
    producer.emit(event)
    return True


class IgpuAuxWorkloadScheduler:
    """One ordered tick stream per isolated adapter and broker session.

    Supply ``verify_live_admission`` from the trusted broker boundary. It
    verifies both the lease and the digest-bound live six-gate receipt. The
    plan key is dedicated to this session and protocol.
    """

    def __init__(
        self,
        plan_key: bytes,
        verify_live_admission: LiveAdmissionVerifier | None = None,
    ) -> None:
        if not _valid_key(plan_key):
            raise ValueError("schedule plan key must be 32 bytes")
        self._plan_key = plan_key
        self._verify_live_admission = verify_live_admission
        self._lock = Lock()
        self._last_tick_id = -1
        self._last_mono_ms = -1
        self._last_sampled_mono_ms = -1
        self._breaker_open = False
        self._healthy_ticks = 0

    def plan(
        self,
        work: WorkRequest,
        tick: SchedulerTick,
        evidence: LeaseEvidence | None = None,
    ) -> bytes:
        """Produce a signed recommendation for one tick without dispatching work."""
        if not isinstance(work.workload, Workload) or not _uint(tick.tick_id):
            raise ValueError("invalid workload or tick identifier")
        with self._lock:
            reason = self._decide(work, tick, evidence)
            fallback = _cpu_fallback(work.workload)
            body: dict[str, object] = {
                "protocol": PLAN_PROTOCOL,
                "tick_id": tick.tick_id,
                "workload": work.workload,
                "placement": Placement.IGPU_RDNA2_AUX if reason is _Reason.IGPU_CANDIDATE else fallback,
                "cpu_fallback": fallback,
                "reason": reason,
                "breaker_open": self._breaker_open,
                "dry_run": True,
                "dispatch_authorized": False,
            }
            body["mac"] = _mac(body, self._plan_key)
            return _canonical(body)

    def _decide(
        self,
        work: WorkRequest,
        tick: SchedulerTick,
        evidence: LeaseEvidence | None,
    ) -> _Reason:
        if tick.tick_id <= self._last_tick_id:
            return _Reason.TICK_STALE_OR_REPLAYED
        self._last_tick_id = tick.tick_id
        hazard = self._observe(tick)
        if tick.dgpu_training_active is not False:
            return _Reason.TRAINING_ACTIVE_OR_UNKNOWN
        if work.workload is Workload.W5:
            return _Reason.LATENCY_CRITICAL
        if hazard is not None:
            return hazard
        if tick.lease_status != "GRANTED_LIVE":
            return _Reason.LEASE_NOT_GRANTED
        if tick.wddm_vram_headroom_low is not False:
            return _Reason.WDDM_HEADROOM_LOW_OR_UNKNOWN
        if not _uint(tick.uma_pressure_bp, high=10_000):
            return _Reason.TELEMETRY_INVALID
        if tick.uma_pressure_bp > UMA_PRESSURE_LIMIT_BP:
            return _Reason.UMA_PRESSURE_HIGH
        if not _uint(work.payload_bytes, low=LAUNCH_AMORTIZATION_FLOOR_BYTES):
            return _Reason.BELOW_LAUNCH_FLOOR
        if (
            not _uint(work.estimated_igpu_us, low=1)
            or not _uint(work.estimated_ccd1_us, low=1)
            or work.estimated_igpu_us * 100 > work.estimated_ccd1_us * (100 - MIN_GAIN_PERCENT)
        ):
            return _Reason.MODEL_GAIN_INSUFFICIENT
        budget_mib = self._verified_budget_mib(tick, evidence)
        if budget_mib is None:
            return _Reason.LEASE_UNVERIFIED
        if not _uint(work.peak_uma_bytes, low=1, high=budget_mib * 1024 * 1024):
            return _Reason.LEASE_UMA_BUDGET_EXCEEDED
        return _Reason.IGPU_CANDIDATE

    def _observe(self, tick: SchedulerTick) -> _Reason | None:
        hazard: _Reason | None = None
        new_sample = False
        if (
            not _uint(tick.now_mono_ms)
            or not _uint(tick.now_wall_ms)
            or not _uint(tick.sampled_mono_ms)
            or tick.now_mono_ms < self._last_mono_ms
            or tick.sampled_mono_ms < self._last_sampled_mono_ms
            or not 0 <= tick.now_mono_ms - tick.sampled_mono_ms <= MAX_SAMPLE_AGE_MS
        ):
            hazard = _Reason.TELEMETRY_INVALID
        else:
            self._last_mono_ms = tick.now_mono_ms
            new_sample = tick.sampled_mono_ms > self._last_sampled_mono_ms
            self._last_sampled_mono_ms = tick.sampled_mono_ms
            if tick.device_healthy is not True:
                hazard = _Reason.DEVICE_UNHEALTHY
            elif not _uint(tick.temperature_millic, high=150_000) or not _uint(tick.queue_p95_us):
                hazard = _Reason.TELEMETRY_INVALID
            elif tick.temperature_millic >= THERMAL_TRIP_MILLIC:
                hazard = _Reason.THERMAL_TRIP
            elif tick.queue_p95_us >= QUEUE_P95_TRIP_US:
                hazard = _Reason.LATENCY_TRIP
        if hazard is not None:
            self._breaker_open = True
            self._healthy_ticks = 0
            return hazard
        if new_sample and self._breaker_open:
            self._healthy_ticks += 1
            if self._healthy_ticks >= RECOVERY_TICKS:
                self._breaker_open = False
        return _Reason.BREAKER_COOLDOWN if self._breaker_open else None

    def _verified_budget_mib(
        self,
        tick: SchedulerTick,
        evidence: LeaseEvidence | None,
    ) -> int | None:
        verifier = self._verify_live_admission
        if evidence is None or verifier is None or not _valid_key(evidence.key):
            return None
        if (
            hmac.compare_digest(evidence.key, self._plan_key)
            or type(evidence.context) is not bytes
            or not 0 < len(evidence.context) <= _MAX_LEASE_BYTES
            or type(evidence.token) is not bytes
            or not 0 < len(evidence.token) <= _MAX_LEASE_BYTES
        ):
            return None
        try:
            context: object = json.loads(evidence.context.decode("ascii"))
            if not isinstance(context, dict):
                return None
            budget: object = context.get("uma_budget_mib")
            if (
                not _uint(budget, low=1)
                or context.get("now_wall_ms") != tick.now_wall_ms
                or context.get("now_mono_ms") != tick.now_mono_ms
            ):
                return None
            if verifier(evidence.token, evidence.context, evidence.key, evidence.receipt) is True:
                return budget
        except Exception:  # noqa: BLE001 - broker verifier failure yields static fallback reason
            # A broker verifier failure always yields a static fallback reason.
            return None
        return None


__all__ = [
    "LAUNCH_AMORTIZATION_FLOOR_BYTES",
    "MAX_SAMPLE_AGE_MS",
    "MIN_GAIN_PERCENT",
    "PLAN_PROTOCOL",
    "QUEUE_P95_TRIP_US",
    "RECOVERY_TICKS",
    "THERMAL_TRIP_MILLIC",
    "UMA_PRESSURE_LIMIT_BP",
    "IgpuAuxWorkloadScheduler",
    "LeaseEvidence",
    "LiveAdmissionVerifier",
    "Placement",
    "SchedulerTick",
    "WorkRequest",
    "Workload",
    "emit_schedule_plan_event",
    "verify_schedule_plan",
]
