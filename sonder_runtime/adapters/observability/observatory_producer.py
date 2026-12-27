"""Runtime as an Observatory live producer (live producer protocol v1).

``ObservatoryProducer`` is both the ``TelemetrySink`` at the end of the
redacting export chain and the ``TelemetryFeed`` the HTTP stream routes read.
It turns each already-redacted ``TelemetryEvent`` into one
``sonder.observatory.event/1`` envelope line, numbers it (contiguous per
process instance, from 0), and appends it to a bounded ring.

Guarantees the protocol depends on:

* ``emit`` does no I/O, never raises, and holds the ring lock only to number
  and append one pre-serialized line, so its cost does not depend on how many
  subscribers exist or how slow they are.
* Subscribers are cursors into the ring.  A subscriber that falls behind loses
  its oldest undelivered events; the loss is reported to that subscriber only
  (``FeedBatch.lost``) and counted as ``subscriber_dropped_events``.  It is not
  a producer drop and is never published as ``telemetry.dropped``.
* ``telemetry.dropped`` reports events the producer itself could not sequence
  (an envelope that failed to serialize), with a cumulative count.
"""
from __future__ import annotations

import collections
import itertools
import json
import secrets
import socket
import sys
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from ...application.ports.telemetry_feed import (
    FeedBatch,
    FeedEvent,
    ResumeGap,
    SubscriberLimitReached,
    rfc3339_millis,
)
from ...application.ports.telemetry_sink import TelemetryEvent

if TYPE_CHECKING:
    from collections.abc import Callable

EVENT_SCHEMA = "sonder.observatory.event/1"
DISCOVERY_SCHEMA = "sonder.telemetry.producer/1"
PRODUCER_NAME = "sonder-runtime"
PRODUCER_ROLE = "runtime"
DEFAULT_BUFFER = 4096
MIN_BUFFER = 256
MAX_BUFFER = 65536
DEFAULT_MAX_SUBSCRIBERS = 8
EVENTS_PATH = "/v1/observability/events"
DISCOVERY_PATH = "/.well-known/sonder-telemetry"
ECOSYSTEM_PATH = "/v1/sonder/ecosystem"
TRACE_PATH = "/v1/observability/trace"
SAMPLING_LEVEL = "metrics"
TEXT_CAPTURE = "none"
VOCABULARIES = {"sonder.runtime.events": 1}

MAX_SAFE_MONO_NS = (1 << 53) - 1  # 9_007_199_254_740_991 (IEEE-754 safe int)
MAX_ATTR_DEPTH = 7  # top-level attributes dict + 7 levels <= Observatory max depth 8
MAX_ATTR_ARRAY_LEN = 128
MAX_ATTR_KEYS = 64
MAX_ATTR_NODES = 240  # headroom below Observatory's MAX_ATTRIBUTE_NODES = 256
MAX_ATTR_STRING_LEN = 1024


_TASK_SCHEDULE_SUMMARY_SCHEMA = "sonder.task-schedule-summary.v1"
_TASK_SCHEDULE_SUMMARY_FIELDS = frozenset({
    "schema",
    "ready_count",
    "blocked_count",
    "batch_count",
    "max_fanout",
    "schedule_digest",
})
_HEX_LOWER = frozenset("0123456789abcdef")


def project_task_schedule_summary_v1(
    summary: Mapping[str, object],
) -> dict[str, object] | None:
    """Validate and project closed 6-field ``sonder.task-schedule-summary.v1`` (Seam 5)."""
    if not isinstance(summary, Mapping):
        return None
    if set(summary.keys()) != _TASK_SCHEDULE_SUMMARY_FIELDS:
        return None
    if summary.get("schema") != _TASK_SCHEDULE_SUMMARY_SCHEMA:
        return None
    ready = summary.get("ready_count")
    blocked = summary.get("blocked_count")
    batches = summary.get("batch_count")
    max_fanout = summary.get("max_fanout")
    digest = summary.get("schedule_digest")
    for val in (ready, blocked, batches, max_fanout):
        if type(val) is not int or val < 0 or val > 10_000:
            return None
    if max_fanout == 0:
        return None
    if (
        type(digest) is not str
        or len(digest) != 64
        or not _HEX_LOWER.issuperset(digest)
    ):
        return None
    return {
        "schema": _TASK_SCHEDULE_SUMMARY_SCHEMA,
        "ready_count": ready,
        "blocked_count": blocked,
        "batch_count": batches,
        "max_fanout": max_fanout,
        "schedule_digest": digest,
    }


def clamp_attributes(attributes: Mapping[str, object]) -> dict[str, object]:
    """Clamp event attributes to Observatory structural bounds without rejecting frames.

    Counts every emitted container/scalar node *including* ``_truncated``
    markers so the returned mapping never exceeds ``MAX_ATTR_NODES`` (<= 240,
    safely below Observatory's 256 total-node ceiling).
    """
    truncated = False
    # Reserve 1 node for the root attributes dict and 1 for an optional top-level _truncated bool.
    budget = MAX_ATTR_NODES - 2
    nodes = 0

    def _visit(value: object, depth: int) -> object:
        nonlocal truncated, nodes
        if nodes >= budget:
            truncated = True
            return None
        if value is None or isinstance(value, (bool, int, float)):
            nodes += 1
            return value
        if isinstance(value, str):
            nodes += 1
            if len(value) > MAX_ATTR_STRING_LEN:
                truncated = True
                return value[: MAX_ATTR_STRING_LEN - 3] + "..."
            return value
        if isinstance(value, Mapping):
            if depth >= MAX_ATTR_DEPTH:
                truncated = True
                # Only attach nested marker if budget allows both dict and bool node.
                if nodes + 2 <= budget:
                    nodes += 2
                    return {"_truncated": True}
                nodes += 1
                return {}
            nodes += 1
            out: dict[str, object] = {}
            for key, item in value.items():
                if len(out) >= MAX_ATTR_KEYS or nodes >= budget:
                    truncated = True
                    break
                sk = str(key)
                if len(sk) > MAX_ATTR_STRING_LEN:
                    truncated = True
                    sk = sk[: MAX_ATTR_STRING_LEN - 3] + "..."
                out[sk] = _visit(item, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            if depth >= MAX_ATTR_DEPTH:
                truncated = True
                nodes += 1
                return []
            nodes += 1
            if len(value) > MAX_ATTR_ARRAY_LEN:
                truncated = True
                slice_items = value[:MAX_ATTR_ARRAY_LEN]
            else:
                slice_items = value
            arr: list[object] = []
            for item in slice_items:
                if nodes >= budget:
                    truncated = True
                    break
                arr.append(_visit(item, depth + 1))
            return arr
        # Preserve non-JSON objects so json.dumps rejects and drops the event.
        nodes += 1
        return value

    clamped: dict[str, object] = {}
    for key, item in attributes.items():
        if len(clamped) >= MAX_ATTR_KEYS - 1 or nodes >= budget:
            truncated = True
            break
        sk = str(key)
        if len(sk) > MAX_ATTR_STRING_LEN:
            truncated = True
            sk = sk[: MAX_ATTR_STRING_LEN - 3] + "..."
        clamped[sk] = _visit(item, 1)
    if truncated:
        clamped["_truncated"] = True
    return clamped


def clamp_buffer(value: object) -> int:
    """Clamp a configured ring size to the supported 256..65536 range."""
    try:
        number = int(cast(int, value))
    except (TypeError, ValueError):
        return DEFAULT_BUFFER
    return max(MIN_BUFFER, min(MAX_BUFFER, number))


def parse_event_id(value: object) -> tuple[str, int] | None:
    """Split ``<instance_id>-<sequence>`` at the last ``-``."""
    if not isinstance(value, str) or "-" not in value:
        return None
    instance, _, raw = value.strip().rpartition("-")
    if not instance or not raw.isdigit() or len(raw) > 19:
        return None
    return instance, int(raw)


class _Subscription:
    """One cursor into the producer ring (see TelemetrySubscription)."""

    def __init__(self, producer: ObservatoryProducer, next_sequence: int,
                 gap: ResumeGap | None) -> None:
        self._producer = producer
        self._next = next_sequence
        self._gap = gap
        self._closed = False
        # Set when the producer closes this subscription: events sequenced
        # before that point are still delivered (session.ended and the final
        # telemetry.dropped are emitted just before a close), then the batch
        # reports ``closed``.  A subscriber that closes itself drains nothing.
        self._close_at: int | None = None

    @property
    def resume_gap(self) -> ResumeGap | None:
        return self._gap

    @property
    def closed(self) -> bool:
        return self._closed

    def _end_locked(self) -> int:
        end = self._producer._next_sequence
        if self._closed:
            end = min(end, self._close_at if self._close_at is not None else self._next)
        return end

    def next_batch(self, timeout: float, *, limit: int = 256) -> FeedBatch:
        producer = self._producer
        limit = max(1, min(int(limit), 4096))
        deadline = time.monotonic() + max(0.0, float(timeout))
        with producer._cond:
            while self._next >= self._end_locked():
                if self._closed:
                    return FeedBatch(closed=True)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return FeedBatch()
                producer._cond.wait(remaining)
            end = self._end_locked()
            oldest = producer._oldest_locked()
            lost = 0
            if self._next < oldest:
                lost = oldest - self._next
                producer._subscriber_dropped += lost
                self._next = oldest
            count = max(0, min(limit, end - self._next))
            start = self._next - oldest
            events = tuple(itertools.islice(producer._ring, start, start + count))
            self._next += len(events)
        return FeedBatch(events=events, lost=lost)

    def close(self) -> None:
        producer = self._producer
        with producer._cond:
            if not self._closed:
                self._closed = True
                producer._subscribers.discard(self)
                producer._cond.notify_all()


# ``mono_ns`` is advertised as the host-monotonic clock shared by every
# producer on this host, so Observatory merges Runtime and Inference streams by
# it.  On Windows that clock is QueryPerformanceCounter (MSVC steady_clock,
# which Inference uses); CPython before 3.13 implements time.monotonic_ns with
# GetTickCount64 (15.6 ms steps, offset tens of ms from QPC), while
# time.perf_counter_ns is QPC on every Windows CPython.  Elsewhere
# time.monotonic_ns is CLOCK_MONOTONIC, the same clock steady_clock reads.
host_monotonic_ns: Callable[[], int] = (
    time.perf_counter_ns if sys.platform == "win32" else time.monotonic_ns
)


class ObservatoryProducer:
    """Bounded Observatory producer: TelemetrySink in, TelemetryFeed out."""

    def __init__(
        self,
        *,
        version: str,
        capacity: int = DEFAULT_BUFFER,
        max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS,
        node_id: str | None = None,
        instance_hex: str | None = None,
        monotonic_ns: Callable[[], int] = host_monotonic_ns,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        hex12 = instance_hex or secrets.token_hex(6)
        if len(hex12) != 12 or any(c not in "0123456789abcdef" for c in hex12):
            raise ValueError("instance_hex must be 12 lowercase hex characters")
        self._instance_id = "rt-" + hex12
        self._session_id = "rts-" + hex12
        self._version = str(version or "")
        self._node_id = node_id if node_id is not None else socket.gethostname()
        self._capacity = clamp_buffer(capacity)
        self._max_subscribers = max(1, min(int(max_subscribers), 64))
        self._monotonic_ns = monotonic_ns
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._producer_block = {
            "name": PRODUCER_NAME,
            "version": self._version,
            "node_id": self._node_id,
            "instance_id": self._instance_id,
            "role": PRODUCER_ROLE,
            "synthetic": False,
        }
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._ring: collections.deque[FeedEvent] = collections.deque(maxlen=self._capacity)
        self._next_sequence = 0
        self._dropped = 0
        self._subscriber_dropped = 0
        self._subscribers: set[_Subscription] = set()
        self._reporting_drop = threading.local()
        self._mono_origin: int | None = None
        self._last_mono_ns: int = 0

    # -- identity ------------------------------------------------------------

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def version(self) -> str:
        return self._version

    @property
    def capacity(self) -> int:
        return self._capacity

    # -- TelemetrySink ---------------------------------------------------------

    def _body(self, event: TelemetryEvent) -> str:
        run_id = event.run_id if event.run_id is not None else event.operation_id
        body = {
            "schema": EVENT_SCHEMA,
            "event_type": event.event_code,
            "wall_time": rfc3339_millis(event.occurred_at),
            "session_id": event.session_id or self._session_id,
            "run_id": run_id,
            "request_id": event.correlation_id,
            "agent_id": event.agent_id,
            "task_id": event.task_id,
            "producer": self._producer_block,
            "sampling": {"level": SAMPLING_LEVEL, "sampled": True},
            "attributes": clamp_attributes(event.fields),
        }
        text = json.dumps(body, separators=(",", ":"), allow_nan=False,
                          ensure_ascii=False)
        if "\n" in text or "\r" in text:
            # json.dumps escapes control characters; this is a guard against
            # a future serializer change breaking one-envelope-per-line.
            raise ValueError("envelope serialized across lines")
        return text

    def emit(self, event: TelemetryEvent) -> None:
        try:
            body = self._body(event)
        except Exception:
            self._record_drop()
            return
        # Everything but the ids and the clock is serialized outside the lock;
        # the lock covers numbering, one clock read and one append, so the
        # emission cost is constant.  ``mono_ns`` is read under the same lock
        # that assigns ``sequence``, so ordering by (mono_ns, sequence) -- as
        # Observatory replays -- always agrees with ordering by sequence.
        rest = body[1:]
        with self._cond:
            try:
                raw_mono = int(self._monotonic_ns())
            except Exception:
                mono_ns = None
            else:
                if self._mono_origin is None and (raw_mono < 0 or raw_mono > MAX_SAFE_MONO_NS // 2):
                    self._mono_origin = raw_mono
                if self._mono_origin is not None:
                    rebased = raw_mono - self._mono_origin
                    mono_ns = max(self._last_mono_ns, min(MAX_SAFE_MONO_NS, max(0, rebased)))
                else:
                    mono_ns = max(self._last_mono_ns, min(MAX_SAFE_MONO_NS, raw_mono))
                self._last_mono_ns = mono_ns
                sequence = self._next_sequence
                self._next_sequence += 1
                event_id = "%s-%d" % (self._instance_id, sequence)
                line = '{"event_id":"%s","sequence":%d,"mono_ns":%d,%s' % (
                    event_id, sequence, mono_ns, rest,
                )
                self._ring.append(FeedEvent(event_id, sequence, line))
                if self._subscribers:
                    self._cond.notify_all()
        if mono_ns is None:
            # A clock that cannot be read drops the event before it is
            # numbered (and counts it), like an unserializable envelope.
            self._record_drop()

    def _record_drop(self, *, final: bool = False) -> None:
        with self._lock:
            if not final:
                self._dropped += 1
            dropped, emitted = self._dropped, self._next_sequence
        if getattr(self._reporting_drop, "active", False):
            return
        self._reporting_drop.active = True
        try:
            self.emit(TelemetryEvent(
                event_code="telemetry.dropped",
                occurred_at=self._clock(),
                fields={
                    "dropped_events": dropped,
                    "emitted_events": emitted,
                    "queue_capacity": self._capacity,
                    "final": final,
                },
                redaction_applied=True,
            ))
        finally:
            self._reporting_drop.active = False

    def report_final(self) -> None:
        """Emit a final ``telemetry.dropped`` when this instance ever dropped."""
        with self._lock:
            dropped = self._dropped
        if dropped:
            self._record_drop(final=True)

    # -- TelemetryFeed ---------------------------------------------------------

    def _oldest_locked(self) -> int:
        return self._ring[0].sequence if self._ring else self._next_sequence

    def subscribe(
        self, *, last_event_id: str | None = None, since_now: bool = False,
    ) -> _Subscription:
        with self._cond:
            if len(self._subscribers) >= self._max_subscribers:
                raise SubscriberLimitReached(
                    "telemetry subscriber limit reached (%d)" % self._max_subscribers
                )
            oldest = self._oldest_locked()
            gap = None
            if since_now:
                start = self._next_sequence
            else:
                start = oldest
                parsed = parse_event_id(last_event_id)
                if parsed is not None and parsed[0] == self._instance_id:
                    requested = parsed[1] + 1
                    if oldest <= requested <= self._next_sequence:
                        start = requested
                    elif requested < oldest:
                        gap = ResumeGap(requested, oldest - 1)
            subscription = _Subscription(self, start, gap)
            self._subscribers.add(subscription)
            return subscription

    def stats(self) -> Mapping[str, int]:
        with self._lock:
            return {
                "subscribers": len(self._subscribers),
                "max_subscribers": self._max_subscribers,
                "emitted_events": self._next_sequence,
                "dropped_events": self._dropped,
                "subscriber_dropped_events": self._subscriber_dropped,
                "retained_events": len(self._ring),
                "buffer_capacity": self._capacity,
            }

    def discovery(self, *, auth_required: bool) -> Mapping[str, object]:
        with self._lock:
            retained = len(self._ring)
            oldest = self._ring[0].sequence if self._ring else None
            next_sequence = self._next_sequence
        return {
            "schema": DISCOVERY_SCHEMA,
            "producer": dict(self._producer_block),
            "event_schema": EVENT_SCHEMA,
            "streams": [
                {"transport": "sse", "url": EVENTS_PATH},
                {"transport": "ndjson", "url": EVENTS_PATH + "?format=ndjson"},
            ],
            "resume": {
                "header": "Last-Event-ID",
                "query": "last_event_id",
                "retained_events": retained,
                "oldest_sequence": oldest,
                "next_sequence": next_sequence,
            },
            "auth": {"required": bool(auth_required), "schemes": ["bearer"]},
            "clock": {"mono_ns": "host-monotonic"},
            "sampling_level": SAMPLING_LEVEL,
            "text_capture": TEXT_CAPTURE,
            "links": {"ecosystem": ECOSYSTEM_PATH, "trace": TRACE_PATH},
            "vocabularies": dict(VOCABULARIES),
            "stats": dict(self.stats()),
        }

    def emit_task_schedule_summary(
        self,
        summary: Mapping[str, object],
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> bool:
        """Emit closed count-only 6-field ``attributes['task_schedule_summary']`` (Seam 5)."""
        projected = project_task_schedule_summary_v1(summary)
        if projected is None:
            return False
        event = TelemetryEvent(
            event_code="task.schedule.summary",
            occurred_at=self._clock(),
            session_id=session_id,
            run_id=run_id,
            correlation_id=correlation_id,
            fields={"task_schedule_summary": projected},
        )
        self.emit(event)
        return True

    def emit_acceleration_status(
        self,
        report: Mapping[str, object],
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> bool:
        """Emit scrubbed, content-free ``sonder.runtime.acceleration_status/1`` event."""
        from ...application.observability.acceleration_status import (
            ACCELERATION_STATUS_SCHEMA,
            build_acceleration_status,
        )
        from ...application.observability.prediction_reprompt_status import (
            normalize_kv_hint_inspect,
            normalize_w2_tier_plan,
        )

        if not isinstance(report, Mapping) or report.get("schema") != ACCELERATION_STATUS_SCHEMA:
            return False
        expected_keys = {
            "schema",
            "headline",
            "authorized_scope_ok",
            "prewarm",
            "scheduler",
            "prepacker",
            "sonder_inference",
            "npu_diagnostics",
            "pool_capabilities",
        }
        if set(report.keys()) != expected_keys:
            return False
        prewarm = report.get("prewarm")
        if not isinstance(prewarm, Mapping):
            return False
        auth_ok = report.get("authorized_scope_ok")
        if type(auth_ok) is not bool:
            return False
        if prewarm.get("status") == "unauthorized_scope" and (prewarm.get("authorized") is True or auth_ok):
            return False
        if auth_ok != (prewarm.get("authorized") is not False):
            return False
        scheduler = report.get("scheduler")
        prepacker = report.get("prepacker")
        si = report.get("sonder_inference")
        if si is not None:
            if not isinstance(si, Mapping):
                return False
            si_allowed = {
                "available",
                "w2_repack",
                "cplm",
                "speculative_distribution",
                "kv_hint_inspect",
                "w2_tier_plan",
            }
            if not set(si.keys()).issubset(si_allowed):
                return False
            if "kv_hint_inspect" in si and si.get("kv_hint_inspect") is not None:
                if not auth_ok:
                    return False
                raw_si_insp = si.get("kv_hint_inspect")
                if not isinstance(raw_si_insp, Mapping) or normalize_kv_hint_inspect(raw_si_insp) is None:
                    return False
            if "w2_tier_plan" in si and si.get("w2_tier_plan") is not None:
                raw_si_plan = si.get("w2_tier_plan")
                if not isinstance(raw_si_plan, Mapping) or normalize_w2_tier_plan(raw_si_plan) is None:
                    return False
        pool_raw = report.get("pool_capabilities")
        npu_raw = report.get("npu_diagnostics")
        pool_seq = tuple(str(x) for x in pool_raw[:16]) if isinstance(pool_raw, list) else ()
        normalized = build_acceleration_status(
            prewarm=prewarm,
            scheduler=scheduler if isinstance(scheduler, Mapping) else None,
            prepacker=prepacker if isinstance(prepacker, Mapping) else None,
            sonder_inference=si if isinstance(si, Mapping) else None,
            npu_diagnostics_line=str(npu_raw or ""),
            pool_capability_lines=pool_seq,
        )
        event = TelemetryEvent(
            event_code="runtime.acceleration.status",
            occurred_at=self._clock(),
            session_id=session_id,
            run_id=run_id,
            correlation_id=correlation_id,
            fields={"acceleration_status": normalized},
            redaction_applied=True,
        )
        self.emit(event)
        return True

    def emit_prediction_reprompt_status(
        self,
        report: Mapping[str, object],
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> bool:
        """Emit scrubbed, content-free ``sonder.runtime.prediction_reprompt_status/1`` event."""
        from ...application.observability.prediction_reprompt_status import (
            PREDICTION_REPROMPT_STATUS_SCHEMA,
            build_prediction_reprompt_status,
            normalize_kv_hint_inspect,
            normalize_w2_tier_plan,
        )

        if not isinstance(report, Mapping) or report.get("schema") != PREDICTION_REPROMPT_STATUS_SCHEMA:
            return False
        expected_top = {
            "schema",
            "headline",
            "authorized_scope_ok",
            "prediction",
            "kv_prefix_hook",
            "reprompt_hooks",
            "w2_bundle",
        }
        allowed_top = expected_top | {"kv_hint_inspect", "w2_tier_plan"}
        report_keys = set(report.keys())
        if not expected_top.issubset(report_keys) or not report_keys.issubset(allowed_top):
            return False
        auth_ok = report.get("authorized_scope_ok")
        if type(auth_ok) is not bool:
            return False
        norm_kv_inspect: dict[str, object] | None = None
        if "kv_hint_inspect" in report and report.get("kv_hint_inspect") is not None:
            if not auth_ok:
                return False
            raw_insp = report.get("kv_hint_inspect")
            if not isinstance(raw_insp, Mapping):
                return False
            norm_kv_inspect = normalize_kv_hint_inspect(raw_insp)
            if norm_kv_inspect is None:
                return False
        norm_w2_plan: dict[str, object] | None = None
        if "w2_tier_plan" in report and report.get("w2_tier_plan") is not None:
            raw_plan = report.get("w2_tier_plan")
            if not isinstance(raw_plan, Mapping):
                return False
            norm_w2_plan = normalize_w2_tier_plan(raw_plan)
            if norm_w2_plan is None:
                return False
        pred = report.get("prediction")
        kv = report.get("kv_prefix_hook")
        rp = report.get("reprompt_hooks")
        w2 = report.get("w2_bundle")
        expected_pred = {
            "status",
            "authorized",
            "p6_passive_enabled",
            "total_observations",
            "top1_hits",
            "top1_misses",
            "stale_revokes",
            "hit_rate",
            "p4_armed",
            "p4_wilson_lcb",
        }
        expected_kv = {
            "status",
            "lease_state",
            "active_generation",
            "revocations_emitted",
            "revocations_http_200",
            "revocations_failed",
            "last_revoke_generation",
            "fdr_upper_bound",
            "scope_sha256_prefix",
        }
        expected_rp = {
            "status",
            "active_watches",
            "pending_wakeups",
            "delivered_wakeups",
            "expired_watches",
            "task_dag_nodes",
            "recipe_count",
            "dispatched_hooks",
        }
        expected_w2 = {
            "status",
            "schema",
            "format",
            "blocks",
            "had32_groups",
            "wire_bytes",
            "execution_tier",
        }
        if not isinstance(pred, Mapping) or set(pred.keys()) != expected_pred:
            return False
        if not isinstance(kv, Mapping) or set(kv.keys()) != expected_kv:
            return False
        if not isinstance(rp, Mapping) or set(rp.keys()) != expected_rp:
            return False
        if w2 is not None and (not isinstance(w2, Mapping) or set(w2.keys()) != expected_w2):
            return False
        if type(pred.get("authorized")) is not bool or pred.get("authorized") is not auth_ok:
            return False
        normalized = build_prediction_reprompt_status(
            authorized_scope_ok=auth_ok,
            prediction=pred,
            kv_prefix_hook=kv,
            reprompt_hooks=rp,
            w2_bundle=w2,
            headline=str(report.get("headline") or ""),
            kv_hint_inspect=norm_kv_inspect,
            w2_tier_plan=norm_w2_plan,
        )
        event = TelemetryEvent(
            event_code="runtime.prediction_reprompt.status",
            occurred_at=self._clock(),
            session_id=session_id,
            run_id=run_id,
            correlation_id=correlation_id,
            fields={"prediction_reprompt_status": normalized},
            redaction_applied=True,
        )
        self.emit(event)
        return True

    def close_subscribers(self) -> None:
        """Close every open subscription (drain/shutdown); new ones still work.

        Each closed subscription first receives the events sequenced before
        the close, so an event emitted just before it (``session.ended``)
        reaches every connected subscriber.
        """
        with self._cond:
            for subscription in list(self._subscribers):
                # Everything sequenced so far (session.ended included) is
                # still delivered; the stream ends after it.
                subscription._close_at = self._next_sequence
                subscription._closed = True
            self._subscribers.clear()
            self._cond.notify_all()


__all__ = [
    "DEFAULT_BUFFER",
    "DEFAULT_MAX_SUBSCRIBERS",
    "DISCOVERY_PATH",
    "DISCOVERY_SCHEMA",
    "ECOSYSTEM_PATH",
    "EVENTS_PATH",
    "EVENT_SCHEMA",
    "MAX_BUFFER",
    "MIN_BUFFER",
    "ObservatoryProducer",
    "PRODUCER_NAME",
    "clamp_buffer",
    "parse_event_id",
    "project_task_schedule_summary_v1",
    "rfc3339_millis",
]
