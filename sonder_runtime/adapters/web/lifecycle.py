"""Production lifecycle and admission layer for the HTTP adapter.

SPEC-2 WP3/WP4.  The stdlib HTTP server in sonder_serve.py stays; this
module owns everything production-shaped around it:

- the process/dependency state (ServiceStateTracker) and drain
  coordination (ShutdownCoordinator),
- ``/live``, ``/ready``, ``/health``, ``/version``, ``/metrics``,
- ``POST /v1/admin/drain`` with idempotency keys,
- bounded HTTP concurrency with queue-depth rejection and admission
  deadlines,
- the authentication-failure token bucket,
- the standard error envelope with correlation IDs,
- operations-store audit events for security-sensitive actions,
- systemd readiness notification (sd_notify) where available.

Everything is lazily initialised so importing this module has no side
effects; the legacy ``python sonder_serve.py`` path keeps working and
adopts the production behavior on first use.
"""
from __future__ import annotations

from dataclasses import replace

from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread

import json
import logging
import os
import socket
import threading
import time
import urllib.request
import uuid
from collections import deque
from collections.abc import Callable, Iterable

from sonder_runtime.adapters.inference import ollama_endpoint
from sonder_runtime.platform import version as sonder_version
from sonder_runtime.platform.config import SonderConfig, validate_deployment
from sonder_runtime.domain.deployment_topology import DeploymentStatus
from sonder_runtime.application.lifecycle import process_state_number
from sonder_runtime.application.context import OperationContext, local_owner_context
from sonder_runtime.application.operations.admission_gate import (
    AdmissionClosed,
    RuntimeAdmissionGate,
)
from sonder_runtime.application.operations.graceful_drain import (
    DrainStage,
    GracefulDrainCoordinator,
    GracefulDrainRequest,
    GracefulDrainResult,
)
from sonder_runtime.application.operations.tracing_health import (
    BoundedTracer,
    HealthSnapshot,
    TraceRecord,
    health_snapshot,
)
from sonder_runtime.application.operations.startup_reconciliation import (
    RecordKind,
    StartupObservation,
    build_drain_plan,
    recorded_process_identity,
)
from sonder_runtime.platform.metrics import MetricsRegistry
from sonder_runtime.platform.service_state import (
    DependencyState,
    ProcessState,
    ServiceStateTracker,
)
from sonder_runtime.platform.shutdown import ShutdownCoordinator

# Maintenance lock classes that block new application work entirely.
BLOCKING_MAINTENANCE_LOCKS = ("update", "restore", "migration")

# Closed metric/diagnostic vocabulary.  Request content, owner identities, and
# free-text failure messages never enter telemetry labels or snapshots.
_ADMISSION_REJECTION_CODES = frozenset({
    "ADMISSION_TIMEOUT",
    "CAPACITY_EXHAUSTED",
    "DRAINING",
    "MAINTENANCE_MODE",
    "OWNER_CAPACITY_EXHAUSTED",
})

_AUTH_BUCKET_CAPACITY = 10
_AUTH_BUCKET_REFILL_PER_SECOND = 0.5  # one new attempt every 2s after burst

_LOG = logging.getLogger(__name__)


class _BoundedTraceBuffer:
    """Process-local trace sink; it never exports or persists request content."""

    def __init__(self, maximum: int = 256) -> None:
        self._records = deque(maxlen=maximum)
        self._lock = threading.Lock()

    def export(self, record: TraceRecord) -> None:
        with self._lock:
            self._records.append(record)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            records = tuple(self._records)
        return {
            "retained": len(records),
            "max_records": self._records.maxlen,
            "export": "disabled",
            "records": tuple(
                {
                    "trace_id": item.trace_id,
                    "span_id": item.span_id,
                    "operation": item.operation,
                    "status": item.status,
                    "duration_ms": item.duration_ms,
                    "labels": dict(item.labels),
                    "redaction_applied": item.redaction_applied,
                }
                for item in records
            ),
        }


class LifecycleAdmissionBridge:
    """Adapt the existing shutdown admission state to OPS-005."""

    def __init__(self, coordinator: ShutdownCoordinator, tracker: ServiceStateTracker,
                 admission: RuntimeAdmissionGate) -> None:
        self._coordinator = coordinator
        self._tracker = tracker
        self._admission = admission

    def stop_admission(self, reason: str) -> bool:
        if not isinstance(reason, str) or not reason.strip():
            return False
        self._admission.stop_admission(reason)
        with self._coordinator._lock:
            if self._coordinator._draining.is_set():
                return True
            self._coordinator._draining.set()
        self._coordinator.cancellation.cancel()
        try:
            self._tracker.transition(ProcessState.DRAINING, reason)
        except Exception:
            return False
        return True


class LifecycleDescendantBridge:
    """Cancel cooperators and settle the lifecycle's counted mutations."""

    def __init__(self, coordinator: ShutdownCoordinator) -> None:
        self._coordinator = coordinator

    def cancel_descendants(self, reason: str) -> bool:
        del reason
        self._coordinator.cancellation.cancel()
        return self._coordinator.cancellation.cancelled

    def settle_descendants(self, deadline_monotonic: float) -> bool:
        with self._coordinator._idle:
            while self._coordinator._active_mutations > 0:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    return False
                self._coordinator._idle.wait(min(remaining, 0.5))
            return True


class LifecycleDeadlineBridge:
    """Record the deadline notice through the lifecycle audit surface."""

    def __init__(self, lifecycle: "RuntimeLifecycle") -> None:
        self._lifecycle = lifecycle
        self.last_notice = None

    def announce_deadline(self, notice) -> bool:
        self.last_notice = notice
        self._lifecycle.record_event(
            component="lifecycle",
            event_code="DRAIN_DEADLINE_ANNOUNCED",
            summary=notice.reason,
            detail={
                "deadline_monotonic": notice.deadline_monotonic,
                "timeout_seconds": notice.timeout_seconds,
            },
        )
        return True


class LifecycleFlushBridge:
    """Run the flush hooks registered on the existing shutdown coordinator."""

    def __init__(self, coordinator: ShutdownCoordinator) -> None:
        self._coordinator = coordinator

    def __call__(self, remaining_seconds: float) -> bool:
        del remaining_seconds
        for hook in tuple(self._coordinator._flush_hooks):
            try:
                hook()
            except Exception:
                return False
        return True


class LifecycleCleanupBridge:
    """Prove the lifecycle has no counted mutation left to clean up."""

    def __init__(self, coordinator: ShutdownCoordinator) -> None:
        self._coordinator = coordinator

    def __call__(self, remaining_seconds: float) -> bool:
        del remaining_seconds
        return (
            self._coordinator.cancellation.cancelled
            and self._coordinator.active_mutations == 0
        )


class DurableJobObservationSource:
    """Bounded durable job observations with unknown owner liveness."""

    def __init__(self, registry_factory: Callable[[], object], *, max_records: int = 101) -> None:
        if max_records < 1:
            raise ValueError("max_records must be positive")
        self._registry_factory = registry_factory
        self._max_records = max_records

    def __call__(self) -> tuple[StartupObservation, ...]:
        registry = self._registry_factory()
        records = registry.all(limit=self._max_records)
        observations = []
        for record in records:
            view = registry.view(record.identity.job_id)
            observations.append(StartupObservation(
                RecordKind.JOB,
                record.identity.job_id,
                record.status.value,
                # The registry view intentionally does not expose owner
                # liveness. Unknown is safer than claiming a process orphan.
                owner_alive=None,
                checkpoint_available=record.status.value in {"paused", "interrupted"},
                retryable=record.status.value in {"pending", "paused", "interrupted"},
                process_id=view.process_id,
                process_group_id=view.process_group_id,
                process_identity=recorded_process_identity(view.metadata),
            ))
        return tuple(observations)


class ProductionGracefulDrainBridge:
    """Production OPS-005 component bundle backed by existing lifecycle state."""

    def __init__(
        self,
        lifecycle: "RuntimeLifecycle",
        observation_source: DurableJobObservationSource,
        process_tree,
    ) -> None:
        self.observations = observation_source
        self.coordinator = GracefulDrainCoordinator(
            admission=LifecycleAdmissionBridge(
                lifecycle.coordinator, lifecycle.tracker, lifecycle.admission,
            ),
            descendants=LifecycleDescendantBridge(lifecycle.coordinator),
            deadline_communicator=LifecycleDeadlineBridge(lifecycle),
            flush=LifecycleFlushBridge(lifecycle.coordinator),
            cleanup=LifecycleCleanupBridge(lifecycle.coordinator),
            process_tree=process_tree,
        )


def _build_production_graceful_drain_bridge(lifecycle: "RuntimeLifecycle"):
    """Build the production bridge only when all adapter imports are present."""
    try:
        from sonder_runtime.adapters.persistence.sqlite.job_registry import (
            SQLiteDurableJobRegistry,
        )
        from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor
        from sonder_runtime.platform.paths import state_path
    except Exception:
        return None

    def registry_factory():
        return SQLiteDurableJobRegistry(state_path("jobs.db", "SONDER_JOBS_DB"))

    source = DurableJobObservationSource(registry_factory)
    return ProductionGracefulDrainBridge(
        lifecycle,
        source,
        ProcessTreeSupervisor(),
    )


class AdmissionRejected(Exception):
    def __init__(self, status: int, code: str, message: str, *, retryable: bool):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


def error_envelope(
    code: str, message: str, correlation_id: str, *, retryable: bool
) -> dict:
    """SPEC-2 WP4 envelope, plus the legacy "type" key OpenAI clients read."""
    legacy_type = {
        "CAPACITY_EXHAUSTED": "rate_limit_error",
        "OWNER_CAPACITY_EXHAUSTED": "rate_limit_error",
        "ADMISSION_TIMEOUT": "server_error",
        "MAINTENANCE_MODE": "server_error",
        "DRAINING": "server_error",
        "AUTH_RATE_LIMITED": "rate_limit_error",
        "WORK_CAPACITY_EXHAUSTED": "rate_limit_error",
        "UNAUTHENTICATED": "auth",
    }.get(code, "server_error")
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id,
            "retryable": retryable,
            "type": legacy_type,
        }
    }


def new_correlation_id() -> str:
    return "req_" + uuid.uuid4().hex


class _TokenBucket:
    __slots__ = ("tokens", "updated")

    def __init__(self) -> None:
        self.tokens = float(_AUTH_BUCKET_CAPACITY)
        self.updated = time.monotonic()


class RuntimeLifecycle:
    """One per process.  Access through :func:`get`."""

    def __init__(
        self,
        *,
        max_concurrent_requests: int | None = None,
        queue_depth: int | None = None,
        metrics_enabled: bool | None = None,
        admission_timeout_seconds: float = 10.0,
        drain_deadline_seconds: float = 25.0,
        owner_max_inflight: int | None = None,
        ollama_probe_interval_seconds: float | None = None,
        ollama_probe_timeout_seconds: float | None = None,
        startup_reconciler: Callable[[], int] | None = None,
        graceful_drain_coordinator: GracefulDrainCoordinator | None = None,
        graceful_drain_observations: Callable[[], Iterable[StartupObservation]] | None = None,
        deployment_status: DeploymentStatus | None = None,
    ) -> None:
        self._deployment_status = deployment_status or DeploymentStatus()
        def _env_int(name: str, default: int) -> int:
            try:
                return max(1, int(os.environ.get(name, default)))
            except (TypeError, ValueError):
                return default

        self.tracker = ServiceStateTracker()
        self.tracker.register_dependency("inference", required=True)
        self.admission = RuntimeAdmissionGate()
        self._trace_buffer = _BoundedTraceBuffer()
        self.tracer = BoundedTracer(self._trace_buffer)
        self.coordinator = ShutdownCoordinator(
            self.tracker, drain_deadline_seconds=drain_deadline_seconds
        )
        self._interrupted_drain_lock = threading.Lock()
        self._interrupted_drain_recorded = False
        self.coordinator.add_interrupted_hook(self._record_interrupted_drain)
        self.metrics = MetricsRegistry(
            enabled=(
                metrics_enabled
                if metrics_enabled is not None
                else os.environ.get("SONDER_METRICS", "1").strip().lower()
                in ("1", "true", "yes", "on")
            )
        )
        build = sonder_version.build_info()
        self.metrics.set_build_info(build.version, build.commit_sha)
        self._build = build

        self._max_concurrent = max_concurrent_requests or _env_int(
            "SONDER_MAX_CONCURRENT_REQUESTS", 4
        )
        self._queue_depth = queue_depth or _env_int("SONDER_QUEUE_DEPTH", 32)
        self._admission_timeout = admission_timeout_seconds
        self._drain_deadline_seconds = drain_deadline_seconds
        env_startup = _env_int("SONDER_INFERENCE_STARTUP_TIMEOUT_SECONDS", 60)
        self._ollama_probe_interval = (
            ollama_probe_interval_seconds
            if ollama_probe_interval_seconds is not None
            else max(1.0, env_startup / 4)
        )
        self._ollama_probe_timeout = (
            ollama_probe_timeout_seconds
            if ollama_probe_timeout_seconds is not None
            else max(1.0, env_startup / 12)
        )
        self._slots = threading.BoundedSemaphore(self._max_concurrent)
        self._waiters = 0
        self._active_requests = 0
        self._queue_high_watermark = 0
        self._admission_lock = threading.Lock()
        self._admission_telemetry_lock = threading.Lock()
        self._admission_wait_samples = 0
        self._admission_wait_seconds_total = 0.0
        self._admission_wait_seconds_max = 0.0
        self._admission_rejections = {
            code: 0 for code in sorted(_ADMISSION_REJECTION_CODES)
        }
        self._admission_rejections["other"] = 0
        self.metrics.admission_capacity.labels(kind="active").set(
            self._max_concurrent
        )
        self.metrics.admission_capacity.labels(kind="queue").set(
            self._queue_depth
        )
        # One authenticated principal must never occupy every slot and queue
        # position at once; the default cap always leaves the majority of
        # total admission capacity to other owners.
        configured_owner_cap = (
            owner_max_inflight
            if owner_max_inflight is not None
            else _env_int(
                "SONDER_OWNER_MAX_INFLIGHT",
                max(1, (self._max_concurrent + self._queue_depth) // 4),
            )
        )
        # An override at or above total capacity would negate the fairness
        # bound entirely, so whenever total capacity exceeds one the
        # effective cap is clamped strictly below it: at least one admission
        # position always remains for a different owner.  With a total
        # capacity of one there is no second position to reserve and the cap
        # floors at one admission.
        total_capacity = self._max_concurrent + self._queue_depth
        if total_capacity > 1:
            self._owner_max_inflight = max(
                1, min(configured_owner_cap, total_capacity - 1)
            )
        else:
            self._owner_max_inflight = 1
        self._owner_inflight: dict[str, int] = {}

        self._auth_buckets: dict[str, _TokenBucket] = {}
        self._auth_lock = threading.Lock()

        self._ops_store = None
        self._ops_lock = threading.Lock()
        self._ops_failed = False

        self._maintenance_cache: tuple[float, tuple[str, ...]] = (0.0, ())

        self._idempotency: dict[str, dict] = {}
        self._idempotency_inflight: dict[str, threading.Event] = {}
        self._idempotency_lock = threading.Lock()

        self._probe_thread: threading.Thread | None = None
        self._probe_stop = threading.Event()
        self._probe_lock = threading.Lock()
        self._probe_state_changed = threading.Condition(self._probe_lock)
        self._probe_starting = False
        self._startup_reconciler = startup_reconciler
        self._startup_reconciled = 0
        self._graceful_drain_coordinator = graceful_drain_coordinator
        self._graceful_drain_observations = graceful_drain_observations
        self._drain_lock = threading.Lock()
        if (
            self._graceful_drain_coordinator is None
            and self._graceful_drain_observations is None
        ):
            bridge = _build_production_graceful_drain_bridge(self)
            if bridge is not None:
                self._graceful_drain_coordinator = bridge.coordinator
                self._graceful_drain_observations = bridge.observations

    # -- operations store (lazy, never fatal) ------------------------------

    def operations(self):
        if self._ops_failed:
            return None
        with self._ops_lock:
            if self._ops_store is None:
                try:
                    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
                    from sonder_runtime.adapters.persistence.operations_store import OperationsStore

                    sonder_migrations.migrate_store("operations")
                    self._ops_store = OperationsStore()
                except Exception:
                    # Audit storage being broken must not take chat down,
                    # but it is visible through /health.
                    self._ops_failed = True
                    return None
            return self._ops_store

    def _record_interrupted_drain(self) -> None:
        """Idempotently journal a single terminal interrupted-drain receipt (Rank #7)."""
        with self._interrupted_drain_lock:
            if self._interrupted_drain_recorded:
                return
            self._interrupted_drain_recorded = True
        self.record_event(
            component="lifecycle",
            event_code="DRAIN_INTERRUPTED",
            severity="WARNING",
            summary="graceful drain deadline expired with active mutations",
            detail={"active_mutations": int(self.coordinator.active_mutations)},
        )

    def retire_session_checkpoints(
        self,
        store: object,
        session_id: str,
        *,
        terminal_durable: bool = True,
    ) -> dict[str, object]:
        """Reclaim checkpoints for an explicitly retired session (Rank #11)."""
        from sonder_runtime.adapters.persistence.checkpoint_store import (
            CheckpointStore,
        )
        from sonder_runtime.adapters.persistence.checkpoint_store import (
            retire_session_checkpoints as _retire_checkpoints,
        )

        if not isinstance(store, CheckpointStore):
            return {"deleted_checkpoints": 0, "status": "invalid_store"}
        result = _retire_checkpoints(
            store,
            session_id,
            terminal_durable=terminal_durable,
            audit_event=lambda code, detail: self.record_event(
                component="lifecycle",
                event_code=code,
                summary="session checkpoint retirement",
                detail=detail,
            ),
        )
        return result

    def record_event(self, **kwargs) -> None:
        store = self.operations()
        if store is None:
            return
        try:
            store.record_event(**kwargs)
        except Exception:
            pass

    def operation_context(
        self, correlation_id: str, auth_context: dict | None = None,
        *, timeout_seconds: float = 30.0, trace_parent=None,
    ) -> OperationContext:
        """Create the typed context carried by the live HTTP boundary.

        ``trace_parent`` is a validated inbound W3C ``TraceParent`` or None.
        """
        auth = auth_context or {}
        account = auth.get("account") or {}
        role = account.get("role") if isinstance(account, dict) else None
        auth_level = role if role in {"user", "developer", "admin"} else "local"
        if auth_level == "admin" and account.get("via_api_key"):
            # An account's API key never carries admin authority (admin_auth.require).
            auth_level = "developer"
        principal = account.get("username") if isinstance(account, dict) else None
        context = local_owner_context(
            correlation_id=correlation_id,
            source="http",
            auth_level=auth_level,
            timeout_seconds=timeout_seconds,
            cancellation=self.coordinator.cancellation,
            trace_parent=trace_parent,
        )
        if principal:
            return OperationContext(
                correlation_id=context.correlation_id,
                principal_id=str(principal),
                auth_level=context.auth_level,
                source=context.source,
                deadline_monotonic=context.deadline_monotonic,
                cancellation=context.cancellation,
                trace_parent=trace_parent,
            )
        return context

    def trace_operation(
        self, context: OperationContext, *, operation: str, status: str,
        duration_ms: float, labels: dict[str, object] | None = None,
    ) -> TraceRecord:
        return self.tracer.emit(
            context,
            operation=operation,
            status=status,
            duration_ms=duration_ms,
            labels=labels,
        )

    def telemetry_snapshot(self) -> dict[str, object]:
        return self._trace_buffer.snapshot()

    # -- startup / shutdown ------------------------------------------------

    @staticmethod
    def _reconcile_startup_records() -> int:
        from sonder_runtime.adapters.persistence.sqlite.job_registry import (
            SQLiteDurableJobRegistry,
        )
        from sonder_runtime.adapters.persistence.autopilot_repository import (
            AutopilotRepository,
        )
        from sonder_runtime.adapters.persistence import fleet_store
        from sonder_runtime.platform.paths import state_path

        now_epoch = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch))
        registry = SQLiteDurableJobRegistry(
            state_path("jobs.db", "SONDER_JOBS_DB")
        )
        jobs = registry.reconcile(now=now_iso)
        autopilot = AutopilotRepository().reconcile_stale_runs(now_epoch)
        fleet = fleet_store.reconcile_stale_owners(now=now_epoch)
        return jobs + autopilot + int(fleet.get("interrupted", 0))

    def reconcile_startup(self) -> int:
        """Reconcile durable work before the process can publish READY."""
        reconciler = self._startup_reconciler or self._reconcile_startup_records
        return int(reconciler())

    def startup(self, *, run_migrations: bool = True) -> None:
        """STARTING -> MIGRATING -> READY, used by the serve entry point."""
        snapshot = self.tracker.snapshot()
        if snapshot.process is not ProcessState.STARTING:
            return
        self.tracker.transition(ProcessState.MIGRATING, "applying migrations")
        if run_migrations:
            import sonder_runtime.adapters.persistence.migrations as sonder_migrations

            sonder_migrations.migrate_all()
        try:
            self._startup_reconciled = self.reconcile_startup()
        except Exception as exc:
            self.tracker.transition(
                ProcessState.RECOVERY_REQUIRED,
                f"startup reconciliation failed: {type(exc).__name__}",
            )
            self.metrics.process_state.set(_state_number(self.tracker))
            raise
        self.tracker.transition(ProcessState.READY, "startup complete")
        self.metrics.process_state.set(_state_number(self.tracker))
        self.tracker.add_listener(
            lambda snap: self.metrics.process_state.set(_state_number(self.tracker))
        )
        self.coordinator.install_signal_handlers(self.drain)
        self.record_event(
            component="lifecycle",
            event_code="PROCESS_READY",
            summary="runtime ready",
            detail={
                "version": self._build.version,
                "jobs_reconciled": self._startup_reconciled,
            },
        )
        sd_notify("READY=1")

    def adopt_legacy_start(self) -> None:
        """A request arrived without startup(): the legacy script path.

        The process is demonstrably serving, so record the transition
        rather than reporting STARTING forever.
        """
        snapshot = self.tracker.snapshot()
        if snapshot.process is ProcessState.STARTING:
            self.tracker.transition(ProcessState.MIGRATING, "legacy start")
            self.tracker.transition(ProcessState.READY, "legacy start adopted")

    def begin_inference_probe(self, *, interval_seconds: float | None = None) -> None:
        with self._probe_state_changed:
            if (
                self._probe_stop.is_set()
                or self._probe_thread is not None
                or self._probe_starting
            ):
                return
            self._probe_starting = True
        interval = (
            interval_seconds
            if interval_seconds is not None
            else self._ollama_probe_interval
        )

        def probe_loop() -> None:
            while not self._probe_stop.wait(interval):
                self._invoke_probe_once()

        try:
            self._invoke_probe_once()
        except BaseException:
            with self._probe_state_changed:
                self._probe_starting = False
                self._probe_state_changed.notify_all()
            raise
        with self._probe_state_changed:
            try:
                if self._probe_stop.is_set():
                    return
                thread = owned_runtime_thread(
                    target=probe_loop, daemon=True, name="sonder-inference-probe"
                )
                self._probe_thread = thread
                thread.start()
            finally:
                self._probe_starting = False
                self._probe_state_changed.notify_all()

    begin_ollama_probe = begin_inference_probe

    def probe_inference_once(self, timeout: float | None = None) -> bool:
        timeout = timeout if timeout is not None else self._ollama_probe_timeout
        detail = ""
        try:
            si_origin = (
                os.environ.get("SONDER_INFERENCE_BASE_URL", "").strip()
                or ollama_endpoint.configured_origin()
            ).rstrip("/")
            if "://" not in si_origin:
                si_origin = "http://" + si_origin
            url = si_origin + "/v1/sonder/health"
            from sonder_runtime.adapters.inference.sonder_inference_gateway import (
                si_auth_headers,
            )
            with ollama_endpoint.open_url(
                urllib.request.Request(url, headers=si_auth_headers(si_origin), method="GET"),
                timeout=timeout,
            ) as response:
                raw = response.read(262_145)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                state = (
                    str(payload.get("status") or payload.get("state") or "").strip().lower()
                    if isinstance(payload, dict) else ""
                )
                healthy = response.status == 200 and state == "ready"
                if not healthy:
                    detail = f"state={state or 'unknown'}"
        except Exception:
            healthy = False
            detail = "probe failed"
        self.tracker.set_dependency(
            "inference",
            DependencyState.READY if healthy else DependencyState.UNAVAILABLE,
            "" if healthy else (detail or "probe failed"),
        )
        return healthy

    probe_ollama_once = probe_inference_once

    def _invoke_probe_once(self) -> bool:
        default_fn = _DEFAULT_PROBE_INFERENCE_ONCE
        if (
            "probe_inference_once" in self.__dict__
            or getattr(type(self), "probe_inference_once", None) is not default_fn
        ):
            return self.probe_inference_once()
        if (
            "probe_ollama_once" in self.__dict__
            or getattr(type(self), "probe_ollama_once", None) is not default_fn
        ):
            return self.probe_ollama_once()
        return self.probe_inference_once()

    def stop_probe(self) -> bool:
        """Signal and bounded-join the probe before retiring this lifecycle."""
        self._probe_stop.set()
        deadline = time.monotonic() + max(0.0, self._ollama_probe_timeout)
        with self._probe_state_changed:
            while self._probe_starting:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._probe_state_changed.wait(remaining)
            thread = self._probe_thread
        if thread is not None and thread is not threading.current_thread():
            # The probe loop waits on the stop event, so this normally returns
            # immediately.  Bound the rare in-flight HTTP probe by its own
            # configured request deadline rather than leaking an old endpoint
            # into a later typed configuration.
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return thread is None or not thread.is_alive()

    def drain(self, reason: str = "drain requested") -> bool:
        if not self._drain_lock.acquire(blocking=False):
            return False
        try:
            return self._drain_locked(reason)
        finally:
            self._drain_lock.release()

    def _drain_locked(self, reason: str) -> bool:
        self.record_event(
            component="lifecycle",
            event_code="DRAIN_REQUESTED",
            summary=reason,
        )
        sd_notify("STOPPING=1")
        if self._graceful_drain_coordinator is not None:
            result = self.drain_gracefully(reason)
            if not result.flush_completed:
                self._finish_unflushed_drain(
                    interrupted=not result.descendants_settled,
                )
            try:
                self.tracker.transition(
                    ProcessState.STOPPING,
                    "drain complete" if result.clean else "drain deadline expired",
                )
            except Exception:
                pass
            return result.clean
        clean = self.coordinator.drain(reason=reason)
        try:
            probe_stopped = self.stop_probe()
        except Exception:
            probe_stopped = False
        return clean and probe_stopped

    def _finish_unflushed_drain(self, *, interrupted: bool) -> None:
        """Run the shutdown hooks a graceful drain did not reach.

        The graceful coordinator refuses every barrier once its deadline has
        expired, and the flush barrier is what stops the HTTP listener. A
        request still running at the deadline (a long routed workbench turn)
        therefore left the process DRAINING with its listener open forever:
        SIGTERM never ended it. The drain result stays truthfully unclean;
        this only restores the legacy coordinator's guarantee that the
        interrupted and flush hooks run once the deadline has passed.
        As there, interrupted hooks run only when in-flight work did not
        settle; a flush that merely failed does not mark work interrupted.
        """
        if interrupted:
            for hook in tuple(self.coordinator._interrupted_hooks):
                try:
                    hook()
                except Exception:
                    _LOG.warning("drain interrupted hook failed", exc_info=True)
        for hook in tuple(self.coordinator._flush_hooks):
            try:
                hook()
            except Exception:
                _LOG.warning("drain flush hook failed", exc_info=True)

    def drain_gracefully(
        self,
        reason: str = "graceful shutdown requested",
        *,
        deadline_seconds: float | None = None,
        observations: Iterable[StartupObservation] | None = None,
    ) -> GracefulDrainResult:
        """Run the explicit OPS-005 bridge and report its barriers truthfully."""
        request = GracefulDrainRequest(
            reason=reason,
            deadline_seconds=(
                self._drain_deadline_seconds
                if deadline_seconds is None else deadline_seconds
            ),
        )
        plan = build_drain_plan(())
        coordinator = self._graceful_drain_coordinator
        if coordinator is None:
            result = GracefulDrainResult(
                request=request,
                stage=DrainStage.INCOMPLETE,
                admission_stopped=False,
                deadline_announced=False,
                descendants_cancelled=False,
                descendants_settled=False,
                flush_completed=False,
                cleanup_completed=False,
                process_tree=(),
                plan=plan,
                errors=(
                    "graceful drain bridge is not configured; "
                    "legacy ShutdownCoordinator remains authoritative",
                ),
            )
        else:
            try:
                selected_observations = (
                    tuple(self._graceful_drain_observations())
                    if observations is None and self._graceful_drain_observations is not None
                    else tuple(observations or ())
                )
                result = coordinator.drain(
                    request,
                    observations=selected_observations,
                )
            except Exception as exc:
                result = GracefulDrainResult(
                    request=request,
                    stage=DrainStage.INCOMPLETE,
                    admission_stopped=False,
                    deadline_announced=False,
                    descendants_cancelled=False,
                    descendants_settled=False,
                    flush_completed=False,
                    cleanup_completed=False,
                    process_tree=(),
                    plan=plan,
                    errors=(f"graceful drain bridge: {type(exc).__name__}",),
                )
        try:
            probe_stopped = self.stop_probe()
        except Exception as exc:
            probe_stopped = False
            probe_error = f"ollama probe stop: {type(exc).__name__}"
        else:
            probe_error = "ollama probe did not stop"
        if not probe_stopped:
            return replace(
                result,
                cleanup_completed=False,
                errors=result.errors + (probe_error,),
            )
        return result

    # -- admission ---------------------------------------------------------

    def _record_admission_rejection(self, code: str) -> None:
        reason = code if code in _ADMISSION_REJECTION_CODES else "other"
        with self._admission_telemetry_lock:
            self._admission_rejections[reason] += 1
        self.metrics.admission_rejections_total.labels(reason=reason).inc()

    def _observe_admission_wait(self, elapsed_seconds: float) -> None:
        elapsed = max(0.0, float(elapsed_seconds))
        with self._admission_telemetry_lock:
            self._admission_wait_samples += 1
            self._admission_wait_seconds_total += elapsed
            self._admission_wait_seconds_max = max(
                self._admission_wait_seconds_max, elapsed
            )
        self.metrics.admission_queue_wait_seconds.observe(elapsed)

    def admission_telemetry_snapshot(self) -> dict[str, object]:
        """Return bounded, content-free admission and resource telemetry."""
        with self._admission_lock:
            active = self._active_requests
            queued = self._waiters
            high_watermark = self._queue_high_watermark
        with self._admission_telemetry_lock:
            samples = self._admission_wait_samples
            total = self._admission_wait_seconds_total
            maximum = self._admission_wait_seconds_max
            rejections = dict(self._admission_rejections)
        return {
            "active_requests": active,
            "active_limit": self._max_concurrent,
            "available_slots": max(0, self._max_concurrent - active),
            "queued_requests": queued,
            "queue_limit": self._queue_depth,
            "queue_high_watermark": high_watermark,
            "queue_wait_samples": samples,
            "queue_wait_seconds_total": round(total, 6),
            "queue_wait_seconds_average": round(total / samples, 6) if samples else 0.0,
            "queue_wait_seconds_max": round(maximum, 6),
            "rejections": rejections,
        }

    def blocking_maintenance(self) -> tuple[str, ...]:
        now = time.monotonic()
        cached_at, cached = self._maintenance_cache
        if now - cached_at < 2.0:
            return cached
        active: tuple[str, ...] = ()
        store = self.operations()
        if store is not None:
            try:
                active = tuple(
                    lock["lock_name"]
                    for lock in store.active_maintenance_locks()
                    if lock["lock_name"] in BLOCKING_MAINTENANCE_LOCKS
                )
            except Exception:
                active = ()
        self._maintenance_cache = (now, active)
        return active

    def acquire_request_slot(self, *, mutating: bool = True, owner: str = ""):
        """Context manager running the SPEC-2 admission algorithm.

        ``owner`` is an opaque per-principal key used only for in-memory
        fairness accounting: an owner already at its in-flight cap is refused
        with an owner-scoped 429 *before* it consumes a queue position, so a
        single principal can never occupy every slot and queue slot at once.
        An empty owner (local-open deployments: one operator, no second party
        to protect) is bounded only by the global limits.  Owner keys are
        never persisted and never used as metric labels.
        """
        lifecycle = self

        class _Slot:
            def __init__(self) -> None:
                self._acquired = False
                self._counted_mutation = False
                self._counted_owner = False

            def _release_owner(self) -> None:
                if not self._counted_owner:
                    return
                self._counted_owner = False
                with lifecycle._admission_lock:
                    remaining = lifecycle._owner_inflight.get(owner, 0) - 1
                    if remaining > 0:
                        lifecycle._owner_inflight[owner] = remaining
                    else:
                        # Remove entries at zero so the map stays bounded by
                        # concurrently active owners.
                        lifecycle._owner_inflight.pop(owner, None)

            @staticmethod
            def _rejection(
                status: int, code: str, message: str, *, retryable: bool
            ) -> AdmissionRejected:
                lifecycle._record_admission_rejection(code)
                return AdmissionRejected(
                    status, code, message, retryable=retryable
                )

            def __enter__(self):
                if mutating:
                    try:
                        lifecycle.admission.admit()
                    except AdmissionClosed as exc:
                        raise self._rejection(
                            503, "DRAINING", str(exc), retryable=True,
                        ) from exc
                    blocked = lifecycle.blocking_maintenance()
                    if blocked:
                        raise self._rejection(
                            503,
                            "MAINTENANCE_MODE",
                            "maintenance in progress: " + ", ".join(blocked),
                            retryable=True,
                        )
                    if lifecycle.coordinator.draining:
                        raise self._rejection(
                            503,
                            "DRAINING",
                            "the runtime is draining for shutdown",
                            retryable=True,
                        )
                with lifecycle._admission_lock:
                    if owner:
                        held = lifecycle._owner_inflight.get(owner, 0)
                        if held >= lifecycle._owner_max_inflight:
                            raise self._rejection(
                                429,
                                "OWNER_CAPACITY_EXHAUSTED",
                                "this account has reached its concurrent "
                                "request limit",
                                retryable=True,
                            )
                    if lifecycle._waiters >= lifecycle._queue_depth:
                        raise self._rejection(
                            429,
                            "CAPACITY_EXHAUSTED",
                            "the runtime is at its configured concurrency limit",
                            retryable=True,
                        )
                    lifecycle._waiters += 1
                    lifecycle._queue_high_watermark = max(
                        lifecycle._queue_high_watermark, lifecycle._waiters
                    )
                    lifecycle.metrics.admission_queue_depth.set(
                        lifecycle._waiters
                    )
                    lifecycle.metrics.admission_queue_high_watermark.set(
                        lifecycle._queue_high_watermark
                    )
                    if owner:
                        lifecycle._owner_inflight[owner] = held + 1
                        self._counted_owner = True
                wait_started = time.monotonic()
                try:
                    acquired = lifecycle._slots.acquire(
                        timeout=lifecycle._admission_timeout
                    )
                except BaseException:
                    with lifecycle._admission_lock:
                        lifecycle._waiters -= 1
                        lifecycle.metrics.admission_queue_depth.set(
                            lifecycle._waiters
                        )
                    lifecycle._observe_admission_wait(
                        time.monotonic() - wait_started
                    )
                    self._release_owner()
                    raise
                with lifecycle._admission_lock:
                    lifecycle._waiters -= 1
                    lifecycle.metrics.admission_queue_depth.set(
                        lifecycle._waiters
                    )
                    if acquired:
                        lifecycle._active_requests += 1
                lifecycle._observe_admission_wait(
                    time.monotonic() - wait_started
                )
                if not acquired:
                    self._release_owner()
                    raise self._rejection(
                        504,
                        "ADMISSION_TIMEOUT",
                        "no execution slot became available in time",
                        retryable=True,
                    )
                self._acquired = True
                lifecycle.metrics.active_requests.inc()
                if mutating:
                    if lifecycle.coordinator.begin_mutation():
                        self._counted_mutation = True
                    else:
                        # Lost the drain race while queued for a slot: give
                        # the slot and owner count back and reject, rather
                        # than run a mutation the drain barriers cannot see.
                        self.__exit__(None, None, None)
                        raise self._rejection(
                            503,
                            "DRAINING",
                            "the runtime is draining for shutdown",
                            retryable=True,
                        )
                return self

            def __exit__(self, exc_type, exc, tb):
                if self._counted_mutation:
                    lifecycle.coordinator.end_mutation()
                if self._acquired:
                    lifecycle.metrics.active_requests.dec()
                    with lifecycle._admission_lock:
                        lifecycle._active_requests -= 1
                    lifecycle._slots.release()
                self._release_owner()
                return False

        return _Slot()

    # -- authentication failure limiting -----------------------------------

    def auth_attempt_allowed(self, peer: str) -> bool:
        with self._auth_lock:
            bucket = self._auth_buckets.get(peer)
            if bucket is None:
                return True
            now = time.monotonic()
            bucket.tokens = min(
                _AUTH_BUCKET_CAPACITY,
                bucket.tokens
                + (now - bucket.updated) * _AUTH_BUCKET_REFILL_PER_SECOND,
            )
            bucket.updated = now
            return bucket.tokens >= 1.0

    def _refilled_auth_bucket(self, peer: str) -> _TokenBucket:
        """Caller holds ``_auth_lock``."""
        bucket = self._auth_buckets.setdefault(peer, _TokenBucket())
        now = time.monotonic()
        bucket.tokens = min(
            _AUTH_BUCKET_CAPACITY,
            bucket.tokens
            + (now - bucket.updated) * _AUTH_BUCKET_REFILL_PER_SECOND,
        )
        bucket.updated = now
        return bucket

    def reserve_auth_attempt(self, peer: str) -> bool:
        """Atomically spend one token before a credential check runs.

        Check and consume are one locked step, so concurrent attempts from
        one address cannot all pass the check while queued behind a slow
        verify.  Pair with :meth:`refund_auth_attempt` on success.
        """
        with self._auth_lock:
            bucket = self._refilled_auth_bucket(peer)
            if bucket.tokens < 1.0:
                return False
            bucket.tokens -= 1.0
            if len(self._auth_buckets) > 4096:
                for key in list(self._auth_buckets)[:2048]:
                    del self._auth_buckets[key]
            return True

    def refund_auth_attempt(self, peer: str) -> None:
        with self._auth_lock:
            bucket = self._auth_buckets.get(peer)
            if bucket is not None:
                bucket.tokens = min(float(_AUTH_BUCKET_CAPACITY), bucket.tokens + 1.0)

    def record_auth_failure(self, peer: str, reason: str, *, charge: bool = True) -> None:
        """Count a failure; ``charge=False`` when a reservation already paid."""
        with self._auth_lock:
            bucket = self._refilled_auth_bucket(peer)
            if charge:
                bucket.tokens = max(0.0, bucket.tokens - 1.0)
            if len(self._auth_buckets) > 4096:
                # Bound memory under address-spraying.
                for key in list(self._auth_buckets)[:2048]:
                    del self._auth_buckets[key]
        self.metrics.auth_failures_total.labels(reason=reason).inc()
        self.record_event(
            component="http",
            event_code="AUTH_FAILED",
            severity="WARNING",
            summary=f"authentication failed ({reason})",
            detail={"reason": reason, "peer_class": _peer_class(peer)},
        )

    # -- idempotency -------------------------------------------------------

    def idempotent(self, key: str, factory, *, cache_ttl_seconds=None,
                   cache_result=None) -> dict:
        """Return the recorded response for ``key`` or compute and record.

        ``cache_ttl_seconds`` lets a durable caller keep process-local replay
        results no longer than its durable receipt. ``cache_result`` can opt a
        retryable refusal out of the completed-result cache while preserving
        same-key in-flight coalescing.
        """
        if not key:
            return factory()
        while True:
            with self._idempotency_lock:
                cached = self._idempotency.get(key)
                if cached is not None:
                    result, expires_at = cached
                    if expires_at is None or time.monotonic() < expires_at:
                        return result
                    self._idempotency.pop(key, None)
                pending = self._idempotency_inflight.get(key)
                if pending is None:
                    pending = threading.Event()
                    self._idempotency_inflight[key] = pending
                    break
            # Only the first request executes the side effect for this key.
            pending.wait()
        try:
            result = factory()
        except BaseException:
            with self._idempotency_lock:
                self._idempotency_inflight.pop(key).set()
            raise
        with self._idempotency_lock:
            if len(self._idempotency) > 1024:
                self._idempotency.clear()
            should_cache = cache_result(result) if cache_result else True
            if should_cache:
                try:
                    ttl = None if cache_ttl_seconds is None else max(
                        0.0, float(cache_ttl_seconds)
                    )
                except (TypeError, ValueError):
                    ttl = None
                self._idempotency[key] = (
                    result, None if ttl is None else time.monotonic() + ttl,
                )
            self._idempotency_inflight.pop(key).set()
            return result

    # -- endpoint payloads -------------------------------------------------

    def live_payload(self) -> dict:
        return {"status": "alive"}

    def _ensure_ollama_dependency_probed(self) -> None:
        """Start or refresh the SI health probe if readiness is still unknown."""
        snapshot = self.tracker.snapshot()
        dep = next((d for d in snapshot.dependencies if d.name == "inference"), None)
        if dep is None or dep.state is not DependencyState.UNKNOWN:
            return
        self.begin_inference_probe()
        still = next(
            (d for d in self.tracker.snapshot().dependencies if d.name == "inference"),
            None,
        )
        if still is not None and still.state is DependencyState.UNKNOWN:
            self.probe_inference_once()

    def ready_payload(self) -> tuple[int, dict]:
        self.adopt_legacy_start()
        self._ensure_ollama_dependency_probed()
        ready, reason = self.tracker.ready_for_traffic()
        return (200 if ready else 503), {
            "ready": ready,
            "reason": reason,
            "state": self.tracker.snapshot().process.value,
        }

    def health_payload(self) -> dict:
        self.adopt_legacy_start()
        self._ensure_ollama_dependency_probed()
        snapshot = self.tracker.snapshot()
        payload = snapshot.as_dict()
        payload["build"] = self._build.as_dict()
        payload["deployment"] = self._deployment_status.as_dict()
        payload["draining"] = self.coordinator.draining
        payload["active_mutations"] = self.coordinator.active_mutations
        payload["operations_store"] = (
            "unavailable" if self._ops_failed else "ok"
        )
        ready, ready_reason = self.tracker.ready_for_traffic()
        typed_health: HealthSnapshot = health_snapshot(
            live=snapshot.process not in {ProcessState.FAILED, ProcessState.STOPPING},
            ready=ready,
            dependencies={dep.name: dep.state.value for dep in snapshot.dependencies},
            degraded=snapshot.process is ProcessState.DEGRADED,
            draining=self.coordinator.draining,
            recovery_required=snapshot.process is ProcessState.RECOVERY_REQUIRED,
            detail=ready_reason,
        )
        payload["typed_health"] = typed_health.as_dict()
        admission = self.admission.snapshot()
        payload["admission"] = {
            "accepting": admission.accepting,
            "stop_reason": admission.stop_reason,
            "accepted": admission.accepted,
            "rejected": admission.rejected,
            "resources": self.admission_telemetry_snapshot(),
        }
        payload["telemetry"] = self.telemetry_snapshot()
        try:
            from ..accelerators.npu.service import cached_warmup_status

            payload["npu"] = {"warmup": cached_warmup_status()}
        except Exception:
            pass
        try:
            import sonder_runtime.adapters.persistence.migrations as sonder_migrations

            payload["schemas"] = {
                store: {
                    "applied": len(status.applied),
                    "pending": len(status.pending),
                    "healthy": status.healthy,
                }
                for store, status in sonder_migrations.status_all().items()
            }
        except Exception as exc:
            payload["schemas"] = {"error": type(exc).__name__}
        return payload

    def deployment_payload(self) -> dict:
        """Return the configured deployment projection without probing services.

        The legacy status dashboard is assembled separately from the lifecycle
        health endpoint.  Keep this read-only projection cheap and side-effect
        free so polling the dashboard cannot start reconciliation, touch the
        Ollama probe, or change admission state.
        """
        return self._deployment_status.as_dict()

    def version_payload(self) -> dict:
        return self._build.as_dict()


# Compatibility name retained for lifecycle callers and tests.
_DEFAULT_PROBE_INFERENCE_ONCE = RuntimeLifecycle.probe_inference_once
_state_number = process_state_number


def _peer_class(peer: str) -> str:
    import ipaddress

    try:
        return "loopback" if ipaddress.ip_address(peer).is_loopback else "remote"
    except ValueError:
        return "unknown"


def sd_notify(message: str) -> None:
    """Best-effort systemd readiness notification (Type=notify support)."""
    path = os.environ.get("NOTIFY_SOCKET", "")
    if not path:
        return
    try:
        address = "\0" + path[1:] if path.startswith("@") else path
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.connect(address)
            sock.send(message.encode("utf-8"))
        finally:
            sock.close()
    except OSError:
        pass


_instance: RuntimeLifecycle | None = None
_instance_lock = threading.Lock()
_configured_config: SonderConfig | None = None


def configure(config: SonderConfig | None) -> None:
    """Bind typed runtime settings without constructing the lazy singleton."""
    global _configured_config
    if config is not None and not isinstance(config, SonderConfig):
        raise TypeError("config must be a SonderConfig when provided")
    if config is not None:
        validate_deployment(config)
    with _instance_lock:
        if _configured_config is config:
            return
        if _instance is not None:
            # Do not publish a replacement while an old endpoint probe still
            # runs.  Dropping the singleton first loses the only lifecycle
            # reference that can prove the old probe has stopped.
            if not _instance.stop_probe():
                raise RuntimeError("configured lifecycle probe did not stop before replacement")
        _configured_config = config
        _reset_instance()


def _reset_instance() -> RuntimeLifecycle | None:
    global _instance
    previous = _instance
    _instance = None
    return previous


def get() -> RuntimeLifecycle:
    global _instance
    with _instance_lock:
        if _instance is None:
            config = _configured_config
            if config is None:
                _instance = RuntimeLifecycle()
            else:
                startup_timeout = config.inference.startup_timeout_seconds
                _instance = RuntimeLifecycle(
                    deployment_status=DeploymentStatus(
                        profile=config.deployment.profile,
                        local_node=config.compute.node_id,
                        peers=tuple(node.node_id for node in config.compute.nodes),
                        preferred_primary=config.deployment.preferred_primary,
                        allow_remote_compute=config.compute.allow_remote,
                    ),
                    max_concurrent_requests=config.capacity.http_requests,
                    queue_depth=config.capacity.queue_depth,
                    metrics_enabled=config.observability.metrics_enabled,
                    owner_max_inflight=(
                        config.server.owner_max_inflight
                        or max(1, (config.capacity.http_requests + config.capacity.queue_depth) // 4)
                    ),
                    ollama_probe_interval_seconds=max(1.0, startup_timeout / 4),
                    ollama_probe_timeout_seconds=max(1.0, startup_timeout / 12),
                )
        return _instance


def reset_for_tests() -> None:
    global _configured_config, _CHECKPOINT_STORE
    with _instance_lock:
        if _instance is not None and not _instance.stop_probe():
            raise RuntimeError("configured lifecycle probe did not stop before reset")
        _configured_config = None
        _reset_instance()
    with _CHECKPOINT_STORE_LOCK:
        _CHECKPOINT_STORE = None


_CHECKPOINT_STORE: object | None = None
_CHECKPOINT_STORE_LOCK = threading.Lock()


def _get_checkpoint_store() -> object | None:
    """Return the lazily composed durable CheckpointStore, or None if unavailable."""
    global _CHECKPOINT_STORE
    with _CHECKPOINT_STORE_LOCK:
        if _CHECKPOINT_STORE is not None:
            return _CHECKPOINT_STORE
        try:
            from sonder_runtime.adapters.persistence.checkpoint_store import (
                CheckpointStore,
            )

            explicit_path = os.environ.get("SONDER_CHECKPOINT_DB", "").strip()
            if explicit_path:
                _CHECKPOINT_STORE = CheckpointStore(explicit_path)
            else:
                from sonder_runtime.adapters.persistence import (
                    migrations as sonder_migrations,
                )

                ops_path = sonder_migrations.store_db_paths()["operations"]
                _CHECKPOINT_STORE = CheckpointStore(
                    os.path.join(os.path.dirname(ops_path), "checkpoints.db")
                )
        except Exception:  # noqa: BLE001 - optional durable store degrades to None
            return None
        return _CHECKPOINT_STORE


def retire_http_session_checkpoints(session_id: str) -> dict[str, object] | None:
    """Best-effort checkpoint cleanup when a terminal session is retired or replaced (Rank #11)."""
    store = _get_checkpoint_store()
    if store is None or not session_id:
        return None
    try:
        return get().retire_session_checkpoints(store, session_id, terminal_durable=True)
    except Exception:  # noqa: BLE001 - session replacement must not abort on cleanup error
        _LOG.debug("session checkpoint retirement failed when retiring session", exc_info=True)
        return None
