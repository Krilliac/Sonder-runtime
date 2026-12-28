"""Deterministic composition root (SPEC-3 R-M8).

Runtime variants are assembled here â€” never through import-time global
initialization. Importing this module creates no directories, opens no
databases, reads no mutable environment state, starts no threads, probes
no hardware, and contacts no services; construction happens inside
``build_application`` and services stay lazy until first use.
"""
from __future__ import annotations

import atexit
import importlib
import logging
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from threading import RLock
from time import monotonic, time_ns
from typing import Any, NoReturn

logger = logging.getLogger(__name__)

from ..adapters.application_lifecycle import ApplicationLifecycle
from ..adapters.backup_gateway import LegacyBackupGateway
from ..adapters.evaluation_history_reader import EvaluationHistoryReaderAdapter
from ..adapters.execution.durable_output import DurableExecutionOutput, SQLiteSpillStore
from ..adapters.execution.process_jobs import SubprocessJobProvider
from ..adapters.extensions.host import ExtensionHost
from ..adapters.inference import ollama_endpoint
from ..adapters.inference.code_infill_gateway import SonderInferenceCodeInfillGateway
from ..adapters.inference.ollama_vision import OllamaVisionGateway
from ..adapters.inspection_executor import InspectionExecutorAdapter
from ..application.ports.model_target import target_resolver_without_identity
from ..adapters.local_observability import LocalObservabilitySink
from ..adapters.model_gateway_factory import build_model_gateway
from ..adapters.operations_event_sink import OperationsEventSink
from ..adapters.operations_events_reader import operations_events_reader as _operations_events_reader
from ..adapters.observability.event_bridge import TeeEventSink
from ..adapters.persistence.autopilot_repository import AutopilotRepository
from ..adapters.persistence.durable_continuation import (
    SQLiteDurableContinuationRepository,
)
from ..adapters.persistence.fleet_registry import FleetStoreRegistryAdapter
from ..adapters.persistence.session_repository import SQLiteSessionRepository
from ..adapters.process_liveness import current_process_owner
from ..adapters.persistence.sqlite.extensions import SQLiteExtensionStateRepository
from ..adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from ..adapters.persistence.sqlite.workflow_checkpoints import (
    SQLiteWorkflowCheckpointRepository,
)
from ..adapters.persistence.sqlite.workflow_restart_recovery import (
    SQLiteRestartRecoveryStore,
)
from ..adapters.persistence.tool_audit import (
    DurableToolAuditRepository,
    ToolAuditLimits,
)
from ..adapters.preference_adapters import (
    LegacyPreferenceRepository,
    NullPreferenceEventSink,
)
from ..adapters.preference_codec import PreferenceCodecAdapter
from ..adapters.process_probe import ProcessProbeAdapter
from ..adapters.process_termination import ProcessTreeSupervisor
from ..adapters.provider_bindings import ProviderBindings, provider_bindings_from_env
from ..adapters.recall_gateway import LegacyRecallGateway
from ..adapters.model_tool_policy import shipped_floor
from ..adapters.model_list_consumers import values as model_list_values
from ..adapters.runtime_policy_repository import RuntimePolicyRepository
from ..adapters.security import permission_receipts
from ..adapters.subagents import LocalSubagentProvider
from ..adapters.system_clock import SystemClock
from ..adapters.tool_executor import ToolExecutorAdapter
from ..adapters.typed_tool_executor import PackagedToolExecutor
from ..adapters.unit_of_work import UnitOfWorkAdapter
from ..adapters.vision_input import FileVisionInputProvider
from ..adapters.web_provider import LegacyWebProvider
from ..adapters.workflow_loop_runner import LoopRunnerAdapter
from ..adapters.workflow_repository import WorkflowRepositoryAdapter
from ..application.agent_registry.unified import UnifiedAgentRegistryService
from ..application.agents.delegation_service import DelegationService
from ..application.agents.durable_lineage import DurableLineageQuery
from ..application.agents.workflow_integration import AgentWorkflowService
from ..application.backup import BackupService
from ..application.capabilities.jobs import JobRegistryService, ResumableWorkflowEngine
from ..application.chat.handle_chat import ChatService
from ..application.compaction import SessionCompactionService
from ..application.compute_fabric.jobs import (
    ArgumentPolicy,
    ComputeJobWorker,
    JobCatalogEntry,
)
from ..application.compute_fabric.registry import ComputeNodeRegistry
from ..application.compute_fabric.service import ComputeFabricService
from ..application.context import OperationContext
from ..application.context_integration import ContextPlanningFacade
from ..application.control_plane import ControlPlaneSnapshotService
from ..application.evaluation_history import EvaluationHistoryService
from ..application.execution.process_jobs import ProcessJobProvider
from ..application.execution.world_providers import (
    ConfiguredRemoteWorld,
    ContainerWorldConfig,
    GuardedContainerWorld,
    RemoteWorldConfig,
)
from ..application.extensions.experiments import (
    EphemeralExperimentManager,
    StartupAuthority,
)
from ..application.extensions.facade import ExtensionApplicationFacade
from ..application.extensions.provenance_inventory import ProvenanceInventory, SignatureVerifier
from ..application.extensions.registry import ExtensionRegistry
from ..application.inspection import InspectionService
from ..application.jobs.durable_registry import JobRecoveryReport
from ..application.jobs.session_lifecycle import (
    JobRegistryLifecycleAdapter,
    JobSessionLifecycleRecorder,
)
from ..application.memory import MemoryLearningFacade
from ..application.ports.clock import Clock
from ..application.ports.event_sink import EventSink
from ..application.ports.jobs import JobRegistry
from ..application.ports.model_gateway import ModelGateway
from ..application.ports.preferences import (
    ConnectionFactory,
    PreferenceModuleProvider,
)
from ..application.ports.process_probe import ProcessProbe
from ..application.ports.repositories import AutomationRepository, UnitOfWork
from ..application.ports.session_repository import SessionRepository
from ..application.ports.specialized_lifecycle import (
    ActivationRequest,
    ActivationResult,
    DeploymentResult,
    TrainingRequest,
)
from ..application.ports.tool_executor import ToolExecutor
from ..application.ports.web import WebProvider
from ..application.preferences import PreferenceService
from ..application.provider_overrides import ProviderOverrideService
from ..application.providers import (
    EmbeddingLifecycleAdapter,
    ProviderLifecycleError,
    ScopedProviderRegistry,
    SpecializedProviderBundle,
    TrainingLifecycleAdapter,
    UpdateLifecycleAdapter,
    wire_specialized_providers,
)
from ..application.recall import RecallService
from ..application.runtime_policy.use_cases import RuntimePolicyService
from ..application.selfmod.selfmod_service import GuardedLegacySelfmodService
from ..application.session import (
    SessionCaptureService,
    SessionCheckpointPrivacyService,
    SessionContinuityService,
)
from ..application.protocol.facade import ProtocolApplicationFacade
from ..application.session.http_facade import HttpSessionFacade
from ..application.subagents.durable_continuation import DurableContinuationService
from ..application.tools.facade import (
    PatternOutputRedactor,
    ReceiptStore,
    ToolApplicationFacade,
)
from ..application.code_infill import CodeInfillService
from ..application.vision import VisionService
from ..application.workflows.restart_recovery import RestartRecoveryService
from ..application.workflows.use_cases import WorkflowService
from ..domain.compute_fabric import (
    ComputeCapability,
    ComputeNode,
    ComputePlacementScheduler,
    NodeHealth,
    NodeSnapshot,
    PlacementPolicy,
    WorkloadKind,
)
from ..domain.provider_override_policy import ProviderOverridePolicy
from ..platform import paths as runtime_paths
from ..platform.config import SonderConfig
from .artifact_mobility_source import ArtifactMobilitySourceBinding
from .build_tools import build_permission_resolvers, build_tool_executor
from .debug_tools import debug_permission_resolvers, debug_tool_executor
from .developer_tools import DeveloperToolPermissionEvaluator, developer_tool_executor
from .compute_tools import compute_tool_executor
from .typed_tools import POLICY_NAMES, typed_tool_policy, typed_tool_registry

PROFILES = ("workstation-local", "server-private")


from .application_graph import Application


def compose_memory_unit_of_work(
    config: SonderConfig,
    *,
    unit_of_work_type=UnitOfWorkAdapter,
):
    """Compose the live memory transaction factory for one runtime config.

    Authoritative fact activation is tied to the same configuration that
    declares the local memory source and project scope.  The returned factory
    captures those immutable startup values so every application transaction
    uses the same source fence and scope; activation still runs inside each
    unit-of-work enter, where legacy rows can fail closed before any write.
    """
    if not isinstance(config, SonderConfig):
        raise TypeError("config must be a SonderConfig")
    if not callable(unit_of_work_type):
        raise TypeError("unit_of_work_type must be callable")
    if not config.memory_replication.enabled:
        return unit_of_work_type

    from ..adapters.persistence.sqlite.authoritative_memory import (
        SQLiteAuthoritativeFactSource,
    )

    fact_source = SQLiteAuthoritativeFactSource(
        config.memory_replication.local_node_id,
        project_scope=config.memory_replication.project_scope,
    )

    def memory_unit_of_work(db_path=None):
        return unit_of_work_type(
            db_path, authoritative_fact_source=fact_source,
        )

    return memory_unit_of_work



# Compatibility name for callers that used the bootstrap-private selector.
_build_model_gateway = build_model_gateway


def _compose_developer_tools(config, runtime_redactor, get_job_registry, get_process_job_provider):
    """Compose the developer-tool services, or None when this build lacks them.

    The inventory (host_tools) and digest (diagnostics) packages are optional
    at this seam: a runtime without them keeps every other tool and reports
    the developer tools as unavailable. Composition itself is lazy.
    """
    try:
        from .developer_tools import compose_developer_tools
        from .diagnostics import compose_output_digest_service
        from .host_tools import compose_host_tool_inventory, install_agent_brief_summary
    except ImportError:
        logger.warning("developer tools are not composed: a required package is missing",
                       exc_info=True)
        return None
    try:
        inventory = compose_host_tool_inventory(config, redactor=runtime_redactor)
        install_agent_brief_summary(inventory)
        digest = compose_output_digest_service(get_job_registry, redactor=runtime_redactor)
        return compose_developer_tools(
            config=config, inventory=inventory, digest=digest,
            process_job_provider=get_process_job_provider,
            job_registry=get_job_registry, redactor=runtime_redactor,
        )
    except Exception:
        logger.error("developer tools could not be composed; they will report unavailable",
                     exc_info=True)
        return None


def _compose_build_tools(config, runtime_redactor, developer_tools, get_job_registry,
                         get_process_job_provider, grants, *, tools_getter, model_gateway_getter,
                         effect_binding_factory=None):
    """Compose the C++ build tools, or None when this build lacks them.

    They sit on the developer tools' inventory and digest; without those, or
    without the build packages, the build tools report unavailable and every
    other tool is unaffected. Composition itself is lazy (no probes, reads or
    launches), and a failure here never blocks the runtime.
    """
    if developer_tools is None:
        return None
    try:
        from .build_tools import compose_build_tools, install_build_brief
    except ImportError:
        logger.warning("build tools are not composed: a required package is missing",
                       exc_info=True)
        return None
    try:
        services = compose_build_tools(
            config=config, inventory=developer_tools.inventory, digest=developer_tools.digest,
            process_job_provider=get_process_job_provider, job_registry=get_job_registry,
            redactor=runtime_redactor, grants=grants, tools_getter=tools_getter,
            model_gateway_getter=model_gateway_getter,
            effect_binding_factory=effect_binding_factory,
        )
        if services is not None:
            install_build_brief(services, developer_tools.inventory)
        return services
    except Exception:
        logger.error("build tools could not be composed; they will report unavailable",
                     exc_info=True)
        return None


def _recover_interrupted_build_fixes(build_tools, *, peer_hosts_live) -> tuple[str, ...]:
    """Mark build fixes a crash left unfinished as interrupted, once, at startup.

    Runs after the worker effect journal's startup reconciliation, so every
    journaled fix edit is already proven or fenced; ``recover()`` only
    rewrites the stale pre-image manifest status and the registry job, and
    never retries or reverts an edit. A failure is logged by exception type
    and never blocks composition: the fix then keeps reporting its stored
    status until the next start, and ``build_fix_restore`` still works.

    ``recover()`` can tell only this process's own runs from a crashed
    predecessor's, and the manifests and job registry are shared by every
    runtime process on the node. So, like the journal pass, the step is
    deferred (fail closed) while ``peer_hosts_live()`` reports another live
    runtime process or cannot tell (it raises): a live peer's fix is never
    marked interrupted under it. ``peer_hosts_live`` also registers this
    process's own host lease first, so a later peer sees this one.
    """
    fix = getattr(build_tools, "fix", None)
    if fix is None:
        return ()
    try:
        deferred = bool(peer_hosts_live())
    except Exception as exc:  # noqa: BLE001 - cannot tell: a peer may be live
        logger.info("startup build-fix recovery deferred: runtime peers could not be "
                    "checked: %s", type(exc).__name__)
        return ()
    if deferred:
        logger.info("startup build-fix recovery deferred: another runtime process is live")
        return ()
    try:
        interrupted = tuple(fix.recover())
    except Exception as exc:  # noqa: BLE001 - startup continues; restore still works
        logger.warning("startup build-fix recovery failed; unfinished fixes keep their stored "
                       "status: %s", type(exc).__name__)
        return ()
    if interrupted:
        logger.info("startup build-fix recovery marked %d unfinished fix(es) interrupted",
                    len(interrupted))
    return interrupted


def _build_fix_peer_hosts_live() -> bool:
    """Whether another runtime process holds a worker-effects host lease.

    Takes this process's own lease first (a process that can run a fix must be
    visible to a peer's startup recovery). Raises ``OSError`` when the leases
    cannot be read; the caller treats that as "a peer may be live".
    """
    from ..adapters.persistence.worker_effect_hosts import host_lease
    from ..platform.paths import state_path

    lease = host_lease(state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB"))
    return lease.live_peers() > 0


def _compose_debug_tools(config, runtime_redactor, developer_tools, get_job_registry,
                         get_process_job_provider):
    """Compose the crash/profile digest tools, or None when this build lacks them.

    They need the host tool inventory (from the developer tools) and the
    pure crash/profile readers; a runtime without either keeps every other
    tool and reports the debug tools as unavailable. Composition is lazy.
    """
    inventory = getattr(developer_tools, "inventory", None)
    if inventory is None:
        return None
    try:
        from .debug_tools import compose_debug_tools
        from .diagnostics import job_output_reader
    except ImportError:
        logger.warning("debug tools are not composed: a required package is missing",
                       exc_info=True)
        return None
    try:
        return compose_debug_tools(
            config=config, inventory=inventory,
            digest_output_reader=job_output_reader(get_job_registry),
            test_runs=getattr(developer_tools, "test_runs", None),
            process_job_provider=get_process_job_provider,
            job_registry=get_job_registry, redactor=runtime_redactor,
        )
    except Exception:
        logger.error("debug tools could not be composed; they will report unavailable",
                     exc_info=True)
        return None


def _build_grant_registry():
    """The in-process build-fix grant registry (never persisted)."""
    from ..adapters.security.permission_policy import permission_policy
    from .build_tools import BuildFixGrantRegistry

    return BuildFixGrantRegistry(current_mode=lambda: permission_policy.current_mode())


def _debug_executor_chain(
    debug_tools, developer_tools, *, live_context=None, compute_service=None
):
    """Compute -> Debug -> Developer -> Packaged: each serves its own names, then delegates.

    The build tools' executor sits in front of this chain (``build_tool_executor``).
    """
    return compute_tool_executor(
        compute_service,
        debug_tool_executor(
            debug_tools,
            developer_tool_executor(
                developer_tools,
                PackagedToolExecutor(ToolExecutorAdapter(live_context=live_context)),
            ),
        ),
    )


def _report_provider_fallback(from_provider, to_provider, reason_code, _context) -> None:
    """``PreSendFallbackGateway`` observer: announce the fallback as ``route.changed``.

    A pre-send refusal (cached health not ready) never reaches
    ``dispatch_provider``, so without this the Runtime stream would show the
    fallback's Ollama attempt with no route change.  It forwards to whichever
    telemetry observer is installed; with export disabled it does nothing.
    """
    from ..application.session.provider_attempts import report_provider_fallback

    report_provider_fallback(from_provider, to_provider, reason_code)


@dataclass(frozen=True)
class _LiveTelemetry:
    """The composed Observatory export chain, or all-None when disabled."""

    telemetry: object | None = None
    producer: object | None = None
    event_bridge: object | None = None
    close: Callable[[], None] | None = None


def _observability_settings(config: SonderConfig | None):
    """Typed ``[observability]`` for this graph, env-folded when untyped."""
    if config is not None:
        return config.observability
    from ..domain.common.errors import InvalidInput
    from ..platform.config import ObservabilityConfig, apply_observability_environment

    errors: list[str] = []
    settings = apply_observability_environment(
        ObservabilityConfig(), dict(os.environ), errors,
    )
    if errors:
        raise InvalidInput("; ".join(errors))
    return settings


def _compose_live_telemetry(
    config: SonderConfig | None, redactor, provider_bindings: ProviderBindings,
) -> _LiveTelemetry:
    """Compose producer -> redacting sink -> vocabulary, and its observer.

    Nothing here performs I/O or starts a thread: the producer is an
    in-memory ring read only by the admin-gated HTTP stream routes.
    """
    settings = _observability_settings(config)
    if not settings.live_export:
        logger.info("Observatory live telemetry export disabled")
        return _LiveTelemetry()
    from ..adapters.observability.event_bridge import EventSinkTelemetryBridge
    from ..adapters.observability.observatory_producer import ObservatoryProducer
    from ..application.capabilities.observability import RedactingTelemetrySink
    from ..application.observability.runtime_telemetry import RuntimeTelemetry
    from ..application.session.provider_attempts import (
        clear_provider_attempt_observer,
        install_provider_attempt_observer,
    )
    from ..platform.version import VERSION

    producer = ObservatoryProducer(
        version=VERSION,
        capacity=settings.live_export_buffer,
        max_subscribers=settings.live_export_max_subscribers,
    )
    sink = RedactingTelemetrySink(producer, redactor)
    telemetry = RuntimeTelemetry(sink, session_id=producer.session_id, version=VERSION)
    projection = provider_bindings.status_projection()
    projection.setdefault("fallbacks", dict(getattr(provider_bindings, "fallbacks", {}) or {}))
    telemetry.session_started(projection)
    install_provider_attempt_observer(telemetry)
    from ..application.tasks.use_cases import set_default_task_schedule_emitter

    set_default_task_schedule_emitter(producer.emit_task_schedule_summary)
    closed = False

    def close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        set_default_task_schedule_emitter(None)
        clear_provider_attempt_observer(telemetry)
        stats = producer.stats()
        telemetry.session_ended(
            emitted_events=stats["emitted_events"],
            dropped_events=stats["dropped_events"],
        )
        producer.report_final()
        producer.close_subscribers()

    logger.info(
        f"Observatory live telemetry export enabled, instance={producer.instance_id!r}, "
        f"buffer={producer.capacity}"
    )
    return _LiveTelemetry(
        telemetry=telemetry,
        producer=producer,
        event_bridge=EventSinkTelemetryBridge(sink, redactor),
        close=close,
    )


def save_linked_projects_registry(
    state_home: str | os.PathLike[str],
    roots: Sequence[str | os.PathLike[str]],
) -> Path:
    """Atomically write validated absolute project roots to ``<state_home>/linked_projects.json``."""
    import json as _json
    import stat as _stat
    import tempfile as _tempfile

    home_real = os.path.realpath(os.fspath(state_home))
    home_pfx = home_real.rstrip("\\/") + os.sep
    home_pfx_nc = os.path.normcase(home_pfx)
    os.makedirs(home_real, exist_ok=True)
    validated: list[str] = []
    for raw in roots:
        val = os.fspath(raw)
        if not isinstance(val, str) or not val.strip() or not os.path.isabs(val):
            raise ValueError("linked project root must be a non-empty absolute path")
        validated.append(val)
    encoded = (_json.dumps(validated, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(encoded) > 1_048_576:
        raise ValueError("linked_projects.json exceeds 1 MiB limit")
    dest_str = os.path.normpath(os.path.join(home_real, "linked_projects.json"))
    if not dest_str.startswith(home_pfx) or not os.path.normcase(dest_str).startswith(home_pfx_nc):
        raise ValueError("linked_projects.json escapes state home")
    try:
        existing_st = os.lstat(dest_str)
    except FileNotFoundError:
        existing_st = None
    if existing_st is not None and (
        _stat.S_ISLNK(existing_st.st_mode)
        or not _stat.S_ISREG(existing_st.st_mode)
        or existing_st.st_nlink != 1
        or (int(getattr(existing_st, "st_file_attributes", 0)) & 0x400) != 0
    ):
        raise ValueError("linked_projects.json destination must be a regular non-symlink single-link file")
    fd, tmp_name = _tempfile.mkstemp(prefix=".linked-projects.", suffix=".tmp", dir=home_real)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if not dest_str.startswith(home_pfx) or not os.path.normcase(dest_str).startswith(home_pfx_nc):
            raise ValueError("linked_projects.json escapes state home")
        os.replace(tmp_name, dest_str)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return Path(dest_str)


def build_application(
    profile: str = "workstation-local",
    *,
    config: SonderConfig | None = None,
    preference_connection_factory: ConnectionFactory | None = None,
    preference_module_provider: PreferenceModuleProvider | None = None,
    session_capture_service: SessionCaptureService | None = None,
    extension_startup_authority: StartupAuthority | None = None,
    unrestricted_selfmod: bool = False,
    embedding_provider=None,
    training_backend=None,
    update_activator=None,
    extension_provenance: ProvenanceInventory | None = None,
    extension_signature_verifier: SignatureVerifier | None = None,
    control_plane_snapshot_service: ControlPlaneSnapshotService | None = None,
    child_repository_factory=None,
    responses_client: object | None = None,
    protected_roots_provider: Any | None = None,
    project_registry: Any | None = None,
    _artifact_mobility_source_binding: ArtifactMobilitySourceBinding | None = None,
) -> Application:
    """Assemble one application graph for the selected profile.

    Entry points call this exactly once. As SPEC-3 phases extract more
    bounded contexts, their services join this graph; until then the
    legacy adapters wrap the root modules.
    """
    logger.info(f"build_application starting, profile={profile!r}")
    logger.debug(f"build_application starting, profile={profile!r}, config_provided={config is not None}")
    inference_pool = inference_membership = None
    if config is None and any(name.startswith("SONDER_CHILD_STORAGE_") for name in os.environ):
        # Compatibility entrypoints must not ignore an explicit backend opt-in.
        from ..platform.config import load_config
        config = load_config()
    if config is not None:
        if not isinstance(config, SonderConfig):
            raise TypeError("config must be a SonderConfig when provided")
        from ..platform.config import validate_deployment
        validate_deployment(config)
        effective_allow_remote = bool(config.inference.allow_remote or config.ollama.allow_remote)
        from ..platform.config import validate_membership_config
        validate_membership_config(config.membership, config.secrets, allow_remote=effective_allow_remote)
        from ..platform.child_storage_config import child_storage_errors
        from ..platform.config import ConfigError
        child_errors = child_storage_errors(config)
        if child_errors:
            raise ConfigError(child_errors)
        profile = config.profile
        logger.info(f"config applied, effective profile={profile!r}")
        logger.debug(
            "config supplied, effective profile=%r, typed_home_configured=%s",
            profile,
            bool(config.state.home),
        )
        if config.state.home:
            # Keep typed startup state process-local.  This must happen before
            # any lazy persistence factory can resolve a database path, and
            # must not be translated through the mutable process environment.
            runtime_paths.configure_home(config.state.home)
        from ..platform.config import ignored_ollama_url
        ignored_url = ignored_ollama_url(config.ollama.url, config.inference.url)
        if ignored_url:
            logger.warning(
                "Ignoring deprecated [ollama].url (%s); using [inference].url (%s)",
                ignored_url,
                config.inference.url,
            )
        ollama_endpoint.configure_typed_endpoint(config.inference.url)
        ollama_endpoint.configure_typed_ca_bundle(
            config.inference.ca_bundle or config.ollama.ca_bundle
        )
        from ..adapters.inference import ollama_pool
        logger.info(f"ollama pool configured, workers={len(config.ollama.workers)}, allow_remote={effective_allow_remote}")
        logger.debug(f"configuring ollama pool: workers={len(config.ollama.workers)}, allow_remote={effective_allow_remote}")
        ollama_pool.configure_typed_workers(
            config.ollama.workers,
            allow_remote=effective_allow_remote,
            trusted_origins=config.ollama.trusted_origins,
            failure_threshold=config.ollama.worker_failure_threshold,
            cooldown_seconds=config.ollama.worker_cooldown_seconds,
            admission_timeout_ms=config.ollama.worker_admission_timeout_ms,
            capability_ttl_seconds=config.ollama.worker_capability_ttl_seconds,
            probe_timeout_ms=config.ollama.worker_probe_timeout_ms,
            max_inflight_per_worker=config.ollama.worker_max_inflight,
            queue_depth=config.ollama.worker_queue_depth,
            max_workers=config.ollama.worker_pool_max_workers,
            capability_probe_parallelism=(
                config.ollama.worker_capability_probe_parallelism
            ),
            capability_probe_batch_size=config.ollama.worker_capability_probe_batch_size,
            status_page_size=config.ollama.worker_status_page_size,
        )
        from ..adapters.inference import gpu_admission
        gpu_admission.configure_typed_gpu_admission(config.gpu_admission)
        from ..adapters.inference.static_membership import StaticMembershipSource
        from ..application.inference_membership.controller import MembershipController
        membership_clock = lambda: datetime.now(timezone.utc)
        inference_pool = ollama_pool.from_environment(config.inference.url)
        source_limits = high_water_store = None
        if config.membership.mode == "external":
            from ..adapters.inference.external_membership import (
                ExternalMembershipSource,
            )
            from ..adapters.inference.membership_high_water import (
                MembershipHighWaterStore,
            )
            from ..application.ports.inference_membership import MembershipSourceLimits
            source = ExternalMembershipSource(config.membership, config.secrets, clock=membership_clock)
            high_water_store = MembershipHighWaterStore(runtime_paths.default_home() / "inference-membership" / "high-water.json",
                cluster_id=config.membership.cluster_id, issuer_id=config.membership.issuer_id, clock=membership_clock)
            source_limits = MembershipSourceLimits(max_advertisements=config.membership.snapshot_max_advertisements,
                                                  max_bytes=config.membership.snapshot_max_bytes)
            interval = config.membership.refresh_interval_seconds
            inference_pool.configure_external_source(source, probe_timeout_seconds=config.ollama.worker_probe_timeout_ms / 1000)
        else:
            from dataclasses import replace as _dc_replace
            static_cfg = _dc_replace(
                config.ollama,
                url=config.inference.url,
                allow_remote=bool(config.inference.allow_remote or config.ollama.allow_remote),
            )
            source = StaticMembershipSource(static_cfg, clock=membership_clock)
            interval = max(1, min(30, config.ollama.worker_capability_ttl_seconds / 2))
        inference_membership = MembershipController(
            source, inference_pool, clock=membership_clock,
            cluster_id=source.cluster_id, issuer_id=source.issuer_id,
            refresh_interval_seconds=interval, high_water_store=high_water_store, source_limits=source_limits,
        )
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; expected {PROFILES}")
    logger.debug("configuring runtime lifecycle")
    from ..adapters.web import lifecycle as runtime_lifecycle
    runtime_lifecycle.configure(config)
    memory_replication_service = None
    if config is not None:
        # This constructs only a local policy owner.  It opens no database or
        # peer connection until its explicit receiver or replicate_once call.
        from .memory_replication import compose_memory_replication_service

        # compose_memory_unit_of_work() activates the authoritative fact
        # source for this same scope and memory database whenever
        # replication is enabled, so a receiver here could never land a
        # peer fact; the service refuses to expose one.
        memory_replication_service = compose_memory_replication_service(
            config, authoritative_fact_scope_owned=True,
        )
    # Keep the transitional provider behind lazy closures: composing the
    # application must not import the historical root module.
    logger.debug("resolving legacy model provider factories")
    from .legacy_model import lazy_legacy_model_provider_factories
    target_resolver, generate_factory = lazy_legacy_model_provider_factories()
    # SPEC-3 Phase 3: the real transport adapter behind the port â€” consent
    # enforced against the OperationContext, driver errors mapped into the
    # domain taxonomy. Backend is Ollama by default, selectable via env.
    provider_registry = ScopedProviderRegistry()

    # The default embedding delegate is the existing local adapter.  It is
    # wrapped by the typed lifecycle shell so cancellation/deadline and
    # publication health are visible before it reaches the model gateway.
    if embedding_provider is None:
        # The local adapter is the default, so this is an INFO startup fact.
        logger.info("no embedding provider supplied, falling back to local legacy adapter")
        import sonder_runtime.adapters.embeddings as legacy_embeddings

        def embedding_provider(request, context):
            # The legacy adapter owns a generic endpoint transport, not the
            # externally admitted pool. It cannot inherit membership authority.
            if config is not None and config.membership.mode == "external":
                raise RuntimeError("default embeddings unavailable in external membership mode")
            timeout = context.remaining_seconds
            timeout = 30.0 if timeout is None else max(0.001, timeout)
            vectors = []
            for text in request.texts:
                if context.cancellation.cancelled or context.expired:
                    break
                vector = legacy_embeddings.embed(text, timeout=timeout, model=request.model or None)
                if vector is None:
                    raise RuntimeError("embedding dependency unavailable")
                vectors.append(vector)
            return vectors

    logger.debug(f"wiring provider adapters: embedding=custom({embedding_provider is not None}), training={training_backend is not None}, update={update_activator is not None}")
    embedding_adapter = EmbeddingLifecycleAdapter(embedding_provider)
    training_adapter = TrainingLifecycleAdapter(training_backend) if training_backend is not None else None
    update_adapter = UpdateLifecycleAdapter(update_activator) if update_activator is not None else None
    # Absent attended backends remain unpublished rather than represented by a
    # fake provider.  This preserves the existing fail-closed policy.
    # Partial publication is intentional: absent attended training/update
    # backends remain absent and therefore fail closed.  If one is supplied,
    # require the other so the production path cannot be half-composed.
    if (training_adapter is None) != (update_adapter is None):
        logger.critical(f"provider composition is internally contradictory: training_adapter={training_adapter is not None}, update_adapter={update_adapter is not None} -- they must be supplied together")
        raise ValueError("training_backend and update_activator must be supplied together")
    logger.debug("wiring specialized providers into registry")
    specialized_bundle = wire_specialized_providers(
        provider_registry,
        embedding=embedding_adapter,
        training=training_adapter,
        update=update_adapter,
    )

    logger.debug("resolving provider bindings from environment")
    try:
        provider_bindings = provider_bindings_from_env()
    except ValueError as exc:
        from ..domain.common.errors import InvalidInput

        raise InvalidInput(str(exc)) from exc
    logger.info(f"provider bindings resolved, provider={provider_bindings.default_generation_provider!r}")
    logger.debug("building model gateway")
    from ..adapters.fleet_admission import FleetPressureSource

    raw_gateway = build_model_gateway(
        provider_bindings,
        target_resolver=target_resolver,
        generate_factory=generate_factory,
        embedding_provider=embedding_adapter,
        fallback_observer=_report_provider_fallback,
        pressure_source=FleetPressureSource(),
    )
    logger.info("model gateway built")
    # Best-effort, nonblocking local NPU warmup once provider configuration is committed.
    try:
        from ..adapters.accelerators.npu import service as npu_service

        npu_service.warm_if_enabled(once_per_config=True)
    except Exception:
        logger.debug("optional NPU startup warmup skipped", exc_info=True)
    # ``gateway`` is the checked handle every consumer gets by default: it
    # refuses a tool-lane-denied model before the request reaches the shared
    # gateway.  Only the named text consumers below (Application.model_gateway,
    # which serves chat, A2A, offloads and replay, and ChatService) are handed
    # ``raw_gateway``; tests/support/generation_call_sites.py counts its uses.
    # ChatService holds it through ServedTierGateway (a blocked model never
    # serves a tier); the legacy bridge, Application.model_gateway's
    # generating consumer, applies the same rule itself (legacy_chat_bridge).
    from ..adapters.tool_lane_gateway import ServedTierGateway, ToolLaneGateway

    gateway = ToolLaneGateway(
        raw_gateway, resolve_target=target_resolver, bindings=provider_bindings,
    )
    logger.debug("composing vision service and context planning facade")
    vision = VisionService(
        FileVisionInputProvider(),
        OllamaVisionGateway(target_resolver=target_resolver, provider_bindings=provider_bindings),
    )
    # Code infill (FIM) is a Sonder Inference capability whose output the caller
    # inserts, so it goes through the checked ToolLaneGateway.infill (provider
    # binding, deny list before the POST, served-model judgement after).
    code_infill = CodeInfillService(SonderInferenceCodeInfillGateway(gateway))
    # Provider-neutral context planning is part of the live application graph;
    # hardware measurements remain an explicit adapter input at call time.
    context_planning = ContextPlanningFacade()
    if config is not None and config.state.workspace_roots:
        try:
            from sonder_runtime.adapters.filesystem.incremental_context_packer import (
                IncrementalContextPacker,
                PackScope,
                default_redaction_policy,
            )
            from sonder_runtime.adapters.filesystem.speculative_turn_prepacker import (
                SpeculativeTurnPrepacker,
            )
            from sonder_runtime.application.ports.speculative_turn_prepacker import (
                PackScope as PrepackScope,
            )

            _ws_root = Path(config.state.workspace_roots[0]).resolve()
            if _ws_root.is_dir():
                _bootstrap_scope = PackScope(
                    account="local",
                    project=str(_ws_root),
                    session="bootstrap",
                    prefix_identity="bootstrap-v1",
                )
                context_planning.bind_incremental_packer(
                    _bootstrap_scope,
                    IncrementalContextPacker(_ws_root, _bootstrap_scope),
                )
                context_planning.set_default_incremental_scope(
                    _bootstrap_scope,
                    policy=default_redaction_policy(epoch=1),
                )
                _prepack_scope = PrepackScope(
                    account="local",
                    project=str(_ws_root),
                    session="bootstrap",
                    prefix_identity="bootstrap-v1",
                )
                context_planning.bind_prepacker(
                    _prepack_scope,
                    SpeculativeTurnPrepacker(_ws_root, _prepack_scope, link_domain_closed=False),
                )
        except (OSError, ValueError):
            logger.debug("optional incremental context packer binding skipped", exc_info=True)
    session_repository: SQLiteSessionRepository | None = None
    canonical_session_capture: SessionCaptureService | None = session_capture_service
    compaction_service: SessionCompactionService | None = None
    session_checkpoint_privacy: SessionCheckpointPrivacyService | None = None
    session_continuity: SessionContinuityService | None = None
    session_http: HttpSessionFacade | None = None
    job_registry: SQLiteDurableJobRegistry | None = None
    job_service: JobRegistryService | None = None
    process_job_provider: ProcessJobProvider | None = None
    process_cleanup: ProcessTreeSupervisor | None = None
    spill_output: DurableExecutionOutput | None = None
    worker_effect_journal = None
    # One host-owned epoch identifies this composition instance.  It is
    # deliberately generated here instead of accepting identity values from
    # any application caller; a new process therefore cannot silently
    # reattach an older worker's unresolved intent.
    worker_owner_epoch = time_ns()
    workflow_engine: ResumableWorkflowEngine | None = None
    workflow_restart_recovery: RestartRecoveryService | None = None
    agent_registry: UnifiedAgentRegistryService | None = None
    extension_registry: ExtensionRegistry | None = None
    experiment_manager: EphemeralExperimentManager | None = None
    extension_facade: ExtensionApplicationFacade | None = None
    selfmod_service: GuardedLegacySelfmodService | None = None
    compute_registry: ComputeNodeRegistry | None = None
    compute_snapshot_source = None
    compute_job_worker: ComputeJobWorker | None = None
    compute_service: ComputeFabricService | None = None
    compute_remote_snapshot_source = None
    compute_remote_transport = None
    compute_refresh_coordinator = None
    compute_composition_lock = RLock()

    def compute_component(operation):
        # Registry, source, worker, service and coordinator form one graph.
        # Reentrancy permits lazy dependencies to call each other. Remote probes
        # runs outside this lock; close shares it with coordinator publication.
        @wraps(operation)
        def synchronized(*args, **kwargs):
            with compute_composition_lock:
                return operation(*args, **kwargs)
        return synchronized
    effective_config = config or SonderConfig()

    def get_worker_effect_journal():
        """Return the single durable journal shared by direct worker adapters."""
        nonlocal worker_effect_journal
        if worker_effect_journal is None:
            from ..adapters.execution.compute_effect_verifier import (
                DurableComputeCancelVerifier,
                DurableComputeSubmitVerifier,
                DurableLocalProcessStartVerifier,
            )
            from ..adapters.execution.subagent_dispatch_verifier import (
                DurableSubagentDispatchVerifier,
            )
            from ..adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal
            from ..platform.paths import state_path

            from ..adapters.persistence.worker_effect_hosts import host_lease

            verifiers = {
                "process-start": DurableLocalProcessStartVerifier(get_job_registry),
                "compute-submit": DurableComputeSubmitVerifier(get_job_registry),
                # A cancel is proven only by a terminal cancelled, cleaned
                # record carrying the exact journaled cancel-request binding.
                "compute-cancel": DurableComputeCancelVerifier(get_job_registry),
                "subagent-dispatch": DurableSubagentDispatchVerifier(
                    get_continuation_repository
                ),
            }
            try:
                from ..adapters.build.fix_effect_verifier import BuildFixEditVerifier
            except ImportError:
                # Without the build package no fix can journal an edit.
                pass
            else:
                # A build-fix edit is proven from the edited file's current
                # SHA-256 against the journaled before/after digests.
                verifiers["build-fix"] = BuildFixEditVerifier()
            journal_path = state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB")
            # Register this process as a live journal host before any intent
            # can be admitted, so a peer's startup reconciliation never claims
            # this process's in-flight effects.  Failure refuses the journal.
            host_lease(journal_path)
            worker_effect_journal = SQLiteEffectJournal(
                journal_path, reconciliation_verifiers=verifiers,
            )
        return worker_effect_journal

    # Worker families this composition owns.  Startup reconciliation only
    # claims unresolved intents admitted by one of these identities.
    worker_families = ("process", "compute", "subagent", "selfmod", "build-fix")

    def worker_id_for(family: str) -> str:
        return f"{family}:{effective_config.compute.node_id}"

    # Runs every runtime process on this node shares.  Their owner row holds
    # one epoch, so a process claims one only while holding its run lease.
    node_shared_runs = frozenset({"runtime:process-jobs", "runtime:compute-jobs"})

    def claim_node_shared_run(run_id: str, worker_id: str) -> None:
        """Take the per-run lease before this process claims a shared run.

        Raises ``PeerWorkerLive`` while another live local runtime process
        holds it (it composed that worker first), so the peer's owner epoch
        and in-flight intents are never touched.  Other runs need no lease.
        """
        if run_id not in node_shared_runs:
            return
        from ..adapters.persistence.worker_effect_hosts import acquire_run_lease
        from ..application.execution.worker_bindings import PeerWorkerLive
        from ..platform.paths import state_path

        journal_path = state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB")
        try:
            held = acquire_run_lease(journal_path, run_id, worker_id)
        except OSError as exc:
            # The lease cannot be proven free: fail closed.
            raise PeerWorkerLive(run_id, worker_id) from exc
        if not held:
            refuse_peer_owned_run(run_id, worker_id)

    def refuse_peer_owned_run(run_id: str, worker_id: str) -> NoReturn:
        from ..application.execution.worker_bindings import PeerWorkerLive

        events.emit(
            "worker.effects.peer_owned",
            summary="worker run is owned by a live peer runtime process",
            detail={"run_id": run_id, "worker_id": worker_id},
            severity="WARNING",
        )
        raise PeerWorkerLive(run_id, worker_id)

    @contextmanager
    def reconcile_node_shared_run(run_id: str, worker_id: str) -> Iterator[None]:
        """Hold a shared run's lease only while the startup pass reconciles it.

        The pass binds the run transiently and leaves no in-flight intent, so
        the lease is released afterwards (unless a worker composition in this
        process took it meanwhile).  Holding it for the process lifetime would
        keep every peer from composing that worker, and could split the
        process and compute leases between two processes so that neither can
        compose the compute worker.  Refused like ``claim_node_shared_run``.
        """
        if run_id not in node_shared_runs:
            yield
            return
        from ..adapters.persistence.worker_effect_hosts import transient_run_lease
        from ..application.execution.worker_bindings import PeerWorkerLive
        from ..platform.paths import state_path

        journal_path = state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB")
        with ExitStack() as stack:
            try:
                held = stack.enter_context(
                    transient_run_lease(journal_path, run_id, worker_id)
                )
            except OSError as exc:
                raise PeerWorkerLive(run_id, worker_id) from exc
            if not held:
                refuse_peer_owned_run(run_id, worker_id)
            yield

    def worker_binding(*, family: str, scope: str, run_id: str):
        """Compose an authenticated binding from host-owned worker metadata.

        ``auto_reconcile`` makes every restart of a production worker offer
        unresolved intents to the journal's trusted verifiers (bounded) before
        refusing; unprovable intents stay fenced.  A node-shared run is bound
        only after this process holds its run lease (``PeerWorkerLive``
        otherwise), because the provider claims the owner in its constructor.
        """
        from ..application.execution.worker_bindings import AuthenticatedWorkerBinding

        if family not in worker_families:
            raise ValueError(f"unknown worker family: {family!r}")
        journal = get_worker_effect_journal()
        integrity = journal.inspect_chain_integrity()
        if integrity["valid"] is not True:
            logger.error(
                "worker effect journal integrity check failed: code=%s seq=%s head=%s",
                integrity["diagnostic_code"],
                integrity["first_broken_seq"],
                integrity["inspected_head"],
            )
            raise RuntimeError(
                f"worker effect journal integrity check failed: {integrity['diagnostic_code']}"
            )
        worker_id = worker_id_for(family)
        claim_node_shared_run(run_id, worker_id)
        return AuthenticatedWorkerBinding(
            journal, run_id, worker_id,
            worker_owner_epoch, scope, auto_reconcile=True,
        )

    worker_effect_reconciliation_report = None

    def recover_worker_effects(run_id: str, *, live_workers: dict[str, int], max_records: int = 100):
        """Verified worker recovery requiring a fresh hash-chain check before claiming integrity."""
        return get_worker_effect_journal().recover_verified(
            run_id, live_workers=live_workers, max_records=max_records
        )

    def reconcile_worker_effects(**limits):
        """Bounded verifier reconciliation of unresolved worker effects.

        Called once at composition and available to operators.  It reads the
        journal only when the durable file already exists (a fresh install
        has nothing to reconcile), never executes an effect, and leaves every
        unprovable intent fenced.  The durable receipt of a proof is the
        journal's ``verified:`` detail; the pass also emits a content-free
        ``worker.effects.reconciled`` operations event.
        """
        nonlocal worker_effect_reconciliation_report
        from ..application.execution.effect_reconciliation import (
            StartupReconciliationReport,
            reconcile_unresolved_effects,
        )
        from ..platform.paths import state_path

        if worker_effect_journal is None and not Path(
            state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB")
        ).is_file():
            worker_effect_reconciliation_report = StartupReconciliationReport()
            return worker_effect_reconciliation_report
        journal = get_worker_effect_journal()
        integrity = journal.inspect_chain_integrity()
        if integrity["valid"] is not True:
            logger.error(
                "worker effect journal integrity check failed: code=%s seq=%s head=%s",
                integrity["diagnostic_code"],
                integrity["first_broken_seq"],
                integrity["inspected_head"],
            )
            raise RuntimeError(
                f"worker effect journal integrity check failed: {integrity['diagnostic_code']}"
            )
        from ..adapters.persistence.worker_effect_hosts import host_lease

        lease = host_lease(state_path("worker-effects.db", "SONDER_WORKER_EFFECTS_DB"))

        def peer_hosts_live():
            # Worker identities are per node, not per process: while another
            # local runtime process holds its lease, its in-flight intents are
            # indistinguishable from a crashed predecessor's, so the pass is
            # deferred (fail closed) to that worker's own pre-restart path.
            return lease.live_peers() > 0

        owned = frozenset(worker_id_for(family) for family in worker_families)
        pending, _more = journal.unresolved_page(limit=100)
        if any(intent.operation_id.startswith("subagent-dispatch:") for intent in pending):
            # Compose the durable child store on this thread first; the
            # verifier later reads it from its bounded worker thread.
            get_continuation_repository()

        def emit(code, detail):
            events.emit(
                code, summary="worker effect reconciliation", detail=detail,
                severity="WARNING" if (
                    detail.get("fenced") or detail.get("failed_runs") or detail.get("deferred")
                ) else "INFO",
            )

        worker_effect_reconciliation_report = reconcile_unresolved_effects(
            journal, owner_epoch=worker_owner_epoch, owns_worker=owned.__contains__,
            emit=emit, peer_hosts_live=peer_hosts_live,
            claim_guard=reconcile_node_shared_run,
            # This process's own in-flight intents (current epoch) are live,
            # not a crashed predecessor's: an operator-triggered pass must not
            # fence them.
            live_workers={worker: worker_owner_epoch for worker in owned},
            **limits,
        )
        return worker_effect_reconciliation_report

    def _compose_subagent_binding(run_id: str):
        binding = worker_binding(
            family="subagent",
            scope="local-subagents",
            run_id=f"subagent:{run_id}",
        )
        binding.recover_before_restart()
        return binding

    def get_continuation_repository():
        """Lazy durable child store read by the subagent-dispatch verifier."""
        if continuation_repository is None:
            get_delegation_service()
        return continuation_repository

    def _compose_selfmod_binding(run_id: str):
        binding = worker_binding(
            family="selfmod",
            scope="selfmod-mutation",
            run_id=f"selfmod:{run_id}",
        )
        binding.recover_before_restart()
        return binding

    compute_scheduler = ComputePlacementScheduler(
        snapshot_ttl=timedelta(seconds=effective_config.compute.snapshot_ttl_seconds)
    )
    continuation_repository = None
    delegation_lock = RLock()
    delegation_closed = False
    continuation_service: DurableContinuationService | None = None
    subagent_provider: LocalSubagentProvider | None = None
    delegation: DelegationService | None = None
    interactive_lanes = None
    agent_workflow: AgentWorkflowService | None = None
    lineage: DurableLineageQuery | None = None

    # One reentrant lock serialises the lazily built session/job/process
    # singletons; they call each other, so a single lock avoids ordering cycles.
    durable_lazy_lock = RLock()

    def get_session_repository() -> SessionRepository:
        nonlocal session_repository
        with durable_lazy_lock:
            if session_repository is None:
                from ..platform.paths import state_path

                database = os.environ.get("SONDER_SESSIONS_DB", "").strip()
                if not database:
                    database = state_path("sessions.db", "SONDER_SESSIONS_DB")
                logger.debug(f"lazy-init session repository at {database!r}")
                logger.info("session repository initialized")
                session_repository = SQLiteSessionRepository(
                    database
                )
            return session_repository

    evaluation_service = None
    evaluation_lock = RLock()

    def get_evaluation_service():
        nonlocal evaluation_service
        with evaluation_lock:
            if evaluation_service is None:
                from ..platform.paths import state_path
                from .evaluation import compose_evaluation_service

                # No repository/tool/memory corpus source is silently claimed
                # as covered; the host must supply bounded readers first.
                evaluation_service = compose_evaluation_service(
                    get_session_repository(),
                    failure_directory=state_path("evaluation/failures"),
                )
            return evaluation_service

    def get_job_registry() -> JobRegistry:
        nonlocal job_registry
        with durable_lazy_lock:
            if job_registry is None:
                from ..platform.paths import state_path
                db_path = state_path("jobs.db", "SONDER_JOBS_DB")
                logger.debug(f"lazy-init job registry at {db_path!r}")
                logger.info("job registry initialized")
                job_registry = SQLiteDurableJobRegistry(db_path)
            return job_registry

    def get_session_capture_service() -> SessionCaptureService:
        nonlocal canonical_session_capture
        if canonical_session_capture is None:
            logger.debug("lazy-init session capture service")
            from ..platform.logging import redactor_for_config as _session_redactor

            # Durable session events are redacted by the same redactor the
            # logs and tool audit use (known secret values + shapes).
            canonical_session_capture = SessionCaptureService(
                get_session_repository(),
                redact=_session_redactor(config or SonderConfig()).redact,
            )
        return canonical_session_capture

    def get_compaction_service() -> SessionCompactionService:
        nonlocal compaction_service
        if compaction_service is None:
            compaction_service = SessionCompactionService(get_session_repository())
        return compaction_service

    def get_session_checkpoint_privacy_service() -> SessionCheckpointPrivacyService:
        nonlocal session_checkpoint_privacy
        if session_checkpoint_privacy is None:
            from ..adapters.persistence.session_checkpoint_privacy import (
                build_session_checkpoint_privacy_adapter,
            )

            session_checkpoint_privacy = build_session_checkpoint_privacy_adapter(
                get_session_repository()
            )
        return session_checkpoint_privacy

    def get_session_http_facade() -> HttpSessionFacade:
        nonlocal session_http
        if session_http is None:
            from ..platform.version import runtime_version

            session_http = HttpSessionFacade(
                get_session_repository(), max_replay_events=1_000,
                continuity=get_session_continuity_service(),
                agent_version=runtime_version(),
            )
        return session_http

    def get_session_continuity_service() -> SessionContinuityService:
        nonlocal session_continuity
        if session_continuity is None:
            session_continuity = SessionContinuityService(
                get_session_repository(), get_session_checkpoint_privacy_service(),
            )
        return session_continuity

    def get_job_service() -> JobRegistryService:
        nonlocal job_service, process_cleanup
        with durable_lazy_lock:
            if job_service is None:
                logger.debug("lazy-init job registry service")
                logger.info("job registry service initialized")
                if process_cleanup is None:
                    process_cleanup = ProcessTreeSupervisor()
                lifecycle = JobRegistryLifecycleAdapter(
                    JobSessionLifecycleRecorder(get_session_repository())
                )
                job_service = JobRegistryService(
                    get_job_registry(),
                    process_cleanup=process_cleanup,
                    lifecycle=lifecycle,
                )
            return job_service

    def get_process_job_provider() -> ProcessJobProvider:
        nonlocal process_job_provider, process_cleanup, spill_output
        with durable_lazy_lock:
            if process_job_provider is None:
                logger.debug("lazy-init subprocess job provider")
                logger.info("subprocess job provider initialized")
                from ..platform.paths import state_path
                if process_cleanup is None:
                    process_cleanup = ProcessTreeSupervisor()
                spill_output = DurableExecutionOutput(
                    SQLiteSpillStore(state_path("execution-spill.db", "SONDER_SPILL_DB"))
                )
                process_job_provider = SubprocessJobProvider(
                    get_job_registry(),
                    process_cleanup=process_cleanup,
                    lifecycle=get_job_service()._lifecycle,
                    output=spill_output,
                    max_concurrent_processes=effective_config.capacity.tool_processes,
                    effect_binding=worker_binding(
                        family="process",
                        scope="process-jobs",
                        run_id="runtime:process-jobs",
                    ),
                )
            return process_job_provider

    @compute_component
    def get_compute_registry() -> ComputeNodeRegistry:
        nonlocal compute_registry
        if compute_registry is None:
            logger.debug(f"lazy-init compute registry, node_id={effective_config.compute.node_id!r}, remote_nodes={len(effective_config.compute.nodes)}")
            logger.info(f"compute registry initialized, node_id={effective_config.compute.node_id!r}, remote_nodes={len(effective_config.compute.nodes)}")
            local_workloads = frozenset(
                item for item in WorkloadKind if item is not WorkloadKind.INFERENCE
            )
            mapping_names = {"default"}
            for root in effective_config.state.workspace_roots:
                mapping_names.add(Path(root).resolve().name)
            local = ComputeNode(
                node_id=effective_config.compute.node_id,
                origin=None,
                local=True,
                allowed_workloads=local_workloads,
                configured_capabilities=frozenset(ComputeCapability),
                workspace_mappings=frozenset(mapping_names),
            )
            remote = tuple(
                ComputeNode(
                    node_id=node.node_id,
                    origin=node.origin,
                    local=False,
                    allowed_workloads=frozenset(
                        WorkloadKind(item) for item in node.workloads
                    ),
                    configured_capabilities=frozenset(
                        ComputeCapability(item) for item in node.capabilities
                    ),
                    workspace_mappings=frozenset(node.workspace_mappings),
                    preference_weight=node.preference_weight,
                )
                for node in effective_config.compute.nodes
            )
            compute_registry = ComputeNodeRegistry(
                (local, *remote),
                snapshot_ttl=timedelta(
                    seconds=effective_config.compute.snapshot_ttl_seconds
                ),
            )
        return compute_registry

    @compute_component
    def get_compute_snapshot() -> NodeSnapshot:
        nonlocal compute_snapshot_source
        if compute_snapshot_source is None:
            from ..adapters.compute_fabric.local_snapshot import (
                LocalComputeSnapshotSource,
            )

            storage_path = Path(
                effective_config.state.home or runtime_paths.default_home()
            )
            compute_snapshot_source = LocalComputeSnapshotSource(
                storage_path=storage_path,
                active_jobs=lambda: sum(
                    1
                    for record in get_job_service().list(limit=1024)
                    if record.status.value in {"pending", "running", "cancelling"}
                ),
            )
        registry = get_compute_registry()
        snapshot = compute_snapshot_source.snapshot(
            registry.get_node(effective_config.compute.node_id),
            now=datetime.now(timezone.utc),
        )
        return registry.observe(snapshot)

    @compute_component
    def get_compute_job_worker() -> ComputeJobWorker:
        nonlocal compute_job_worker
        if compute_job_worker is None:
            catalog = {
                job.job_id: JobCatalogEntry(
                    entry_id=job.job_id,
                    workload=WorkloadKind(job.workload),
                    program=job.program,
                    fixed_args=job.fixed_args,
                    argument_policy=ArgumentPolicy(job.argument_policy),
                    environment_allowlist=frozenset(job.environment_allowlist),
                    workspace_mappings=frozenset(job.workspace_mappings),
                    allowed_flags=frozenset(job.allowed_flags),
                    allowed_bounded_options=frozenset(job.allowed_bounded_options),
                    allowed_relative_path_options=frozenset(
                        job.allowed_relative_path_options
                    ),
                    memory_limit_bytes=job.memory_limit_bytes,
                    memory_reservation_bytes=job.memory_reservation_bytes,
                    artifact_paths=job.artifact_paths,
                )
                for job in effective_config.compute.jobs
            }
            roots: dict[str, Path] = {}
            for raw_root in effective_config.state.workspace_roots:
                root = Path(raw_root).resolve()
                if root.name in roots:
                    raise ValueError(
                        "compute workspace root basenames must be unique"
                    )
                roots[root.name] = root
            roots["default"] = (
                Path(effective_config.state.workspace_roots[0]).resolve()
                if effective_config.state.workspace_roots
                else Path.cwd().resolve()
            )
            from ..application.compute_fabric.capacity import (
                WorkerBudget,
                measured_worker_budget,
            )

            def worker_budget() -> WorkerBudget:
                configured = effective_config.compute.worker_memory_budget_bytes
                if configured is None:
                    return measured_worker_budget(
                        get_compute_snapshot(), effective_config.compute.worker_host_id,
                    )
                return WorkerBudget(
                    effective_config.compute.worker_host_id, configured,
                    effective_config.compute.worker_max_jobs,
                )

            compute_job_worker = ComputeJobWorker(
                worker_id=effective_config.compute.node_id,
                catalog=catalog,
                workspace_mappings=roots,
                provider=get_process_job_provider(),
                capacity=get_job_registry(),
                budget=worker_budget,
                reservation_seconds=effective_config.compute.worker_reservation_seconds,
                max_input_staging_bytes=effective_config.compute.max_input_staging_bytes,
                max_input_spool_bytes=effective_config.compute.max_input_spool_bytes,
                max_artifact_spool_bytes=effective_config.compute.max_artifact_spool_bytes,
                max_artifact_spool_jobs=effective_config.compute.max_artifact_spool_jobs,
                artifact_retention_seconds=effective_config.compute.artifact_retention_seconds,
                min_disk_headroom_bytes=effective_config.compute.min_disk_headroom_bytes,
                effect_binding=worker_binding(
                    family="compute",
                    scope="compute-jobs",
                    run_id="runtime:compute-jobs",
                ),
            )
        return compute_job_worker

    def get_compute_refresh_coordinator():
        nonlocal compute_remote_snapshot_source, compute_refresh_coordinator
        if not effective_config.compute.allow_remote:
            raise PermissionError("remote compute is disabled by host configuration")
        if not effective_config.secrets.api_key:
            raise ValueError("remote compute requires SONDER_API_KEY")
        with compute_composition_lock:
            if compute_refresh_coordinator is None:
                from ..adapters.compute_fabric.http_client import (
                    HttpsComputeSnapshotSource,
                )
                from ..application.compute_fabric.coordinator import (
                    ComputeRefreshCoordinator,
                )
                compute_remote_snapshot_source = HttpsComputeSnapshotSource(
                    api_key=effective_config.secrets.api_key,
                    timeout_seconds=effective_config.compute.probe_timeout_ms / 1000.0,
                )
                registry = get_compute_registry()
                compute_refresh_coordinator = ComputeRefreshCoordinator(registry, compute_remote_snapshot_source,
                    now=lambda: datetime.now(timezone.utc), refresh_after=registry.snapshot_ttl / 2)
            return compute_refresh_coordinator

    def refresh_compute_snapshots(request=None) -> None:
        get_compute_snapshot()
        if not effective_config.compute.nodes or not effective_config.compute.allow_remote:
            return
        if request is not None and (request.local_only or not request.allow_remote
                                    or request.placement_policy is PlacementPolicy.LOCAL_ONLY):
            return
        get_compute_refresh_coordinator().refresh(request)

    def compute_refresh_page(*, limit=32, cursor=None):
        return get_compute_refresh_coordinator().refresh_page(limit=limit, cursor=cursor)

    def close_compute(timeout=None):
        nonlocal compute_refresh_coordinator, compute_job_worker
        with compute_composition_lock:
            if compute_refresh_coordinator is not None:
                compute_refresh_coordinator.close(timeout=timeout)
                compute_refresh_coordinator = None
            if compute_job_worker is not None:
                compute_job_worker.close()
                compute_job_worker = None

    def compute_inventory_page(*, limit=32, cursor=None):
        # Inventory reads never trigger network/hardware probing or enrollment.
        return get_compute_registry().inventory_page(now=datetime.now(timezone.utc), limit=limit, cursor=cursor)

    @compute_component
    def get_compute_service() -> ComputeFabricService:
        nonlocal compute_service, compute_remote_transport
        if compute_service is None:
            logger.debug(f"lazy-init compute fabric service, remote_nodes={len(effective_config.compute.nodes)}")
            logger.info(f"compute fabric service initialized, remote_nodes={len(effective_config.compute.nodes)}")
            if effective_config.compute.nodes and not effective_config.secrets.api_key:
                raise ValueError("remote compute requires SONDER_API_KEY")
            if compute_remote_transport is None:
                from ..adapters.compute_fabric.http_client import (
                    HttpsComputeJobTransport,
                )

                if not effective_config.secrets.api_key:
                    logger.warning("compute transport initialized without API key, remote dispatch will fail")
                compute_remote_transport = HttpsComputeJobTransport(
                    api_key=(
                        effective_config.secrets.api_key
                        or "local-compute-only"
                    ),
                )
            compute_service = ComputeFabricService(
                registry=get_compute_registry(),
                scheduler=compute_scheduler,
                transport=compute_remote_transport,
                local_worker=get_compute_job_worker(),
                now=lambda: datetime.now(timezone.utc),
                refresh_candidates=refresh_compute_snapshots,
                placement_registry=get_job_registry(),
                metrics=runtime_lifecycle.get().metrics,
            )
        return compute_service

    def recover_jobs(**kwargs: object) -> JobRecoveryReport:
        """Reconcile durable process jobs through the typed tree supervisor."""
        nonlocal process_cleanup
        if process_cleanup is None:
            process_cleanup = ProcessTreeSupervisor()
        return get_job_registry().reconcile_with_cleanup(process_cleanup, **kwargs)

    def get_workflow_engine() -> ResumableWorkflowEngine:
        nonlocal workflow_engine
        if workflow_engine is None:
            logger.debug("lazy-init resumable workflow engine")
            logger.info("resumable workflow engine initialized")
            from ..platform.paths import state_path

            workflow_engine = ResumableWorkflowEngine(
                get_job_service(),
                SQLiteWorkflowCheckpointRepository(
                    state_path("jobs.db", "SONDER_JOBS_DB")
                ),
            )
        return workflow_engine

    def get_workflow_restart_recovery() -> RestartRecoveryService:
        nonlocal workflow_restart_recovery
        with durable_lazy_lock:
            if workflow_restart_recovery is None:
                workflow_restart_recovery = RestartRecoveryService(
                    SQLiteRestartRecoveryStore()
                )
            return workflow_restart_recovery

    def get_agent_registry() -> UnifiedAgentRegistryService:
        nonlocal agent_registry
        if agent_registry is None:
            logger.debug("lazy-init agent registry and registering workbench modes")
            logger.info("agent registry initialized")
            agent_registry = UnifiedAgentRegistryService(FleetStoreRegistryAdapter())
            agent_registry.register_workbench_modes()
        return agent_registry

    typed_tools_ref: dict = {}
    live_context_instance = None

    def get_live_context():
        nonlocal live_context_instance
        if live_context_instance is None:
            from ..application.live_context import LiveAgentContextProducer

            live_context_instance = LiveAgentContextProducer.from_config(effective_config)
        return live_context_instance

    def resolve_compute_service():
        app_instance = typed_tools_ref.get("app")
        factory = (
            getattr(app_instance, "compute_service", None)
            if app_instance is not None
            else get_compute_service
        )
        return factory() if callable(factory) else None

    def get_agent_lanes():
        nonlocal interactive_lanes
        if interactive_lanes is None:
            from ..adapters.persistence.agent_lanes import SQLiteAgentLaneStore
            from ..adapters.persistence.fleet_store import database_path
            from ..adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal
            from ..application.agents.interactive_lanes import AgentLaneService
            from ..platform.paths import state_path
            sessions = get_session_repository()
            lane_tools = tools
            lane_test_catalog = None
            catalog_path = os.environ.get("SONDER_LANE_TEST_TARGETS_FILE", "").strip()
            if catalog_path:
                from ..adapters.lane_tests import LaneTestCatalog
                from .lane_tests import compose_lane_test_tools
                lane_test_catalog = LaneTestCatalog.load(catalog_path)
                lane_tools = compose_lane_test_tools(
                    tools, lane_test_catalog, get_process_job_provider(), audit=tool_audit,
                    files=build_tool_executor(
                        build_tools,
                        _debug_executor_chain(
                            debug_tools,
                            developer_tools,
                            live_context=get_live_context,
                            compute_service=resolve_compute_service,
                        ),
                        grants=build_grants,
                    ),
                    developer_tools=developer_tools,
                    resolvers={**build_permission_resolvers(build_tools, grants=build_grants),
                               **debug_permission_resolvers(debug_tools)},
                    grant_authorities=(build_grants,),
                )
            def authorize_lane_grant(lane, context):
                from ..adapters.filesystem.file_ops import allowed_roots
                from ..application.context import LOCAL_OWNER
                from ..application.agents.delegation import is_creation_workspace
                if lane_test_catalog is not None:
                    lane_test_catalog.require_current()
                if context.principal_id != LOCAL_OWNER:
                    raise PermissionError("account lanes require a configured live account authorizer")
                root = Path(lane['workspace_root']).resolve()
                if not (any(root == current.resolve() or current.resolve() in root.parents
                            for current in allowed_roots()) or is_creation_workspace(
                                lane, context, effective_config.state.home or Path(state_path("creations")).parent)):
                    raise PermissionError("configured workspace grant was removed")
            from ..adapters import prompt_store
            from .strategy import (
                compose_workbench_strategy_observer,
                try_compose_strategy_memory,
                try_configured_strategy_rollout,
                try_configured_strategy_trace,
            )
            lane_store = SQLiteAgentLaneStore(database_path(), sessions)
            strategy_rollout = try_configured_strategy_rollout()
            strategy_trace = try_configured_strategy_trace(strategy_rollout)
            strategy_memory = try_compose_strategy_memory(
                strategy_trace, lambda: memory_unit_of_work,
            )
            from ..adapters.workspace_reality import GitWorkspaceReality
            interactive_lanes = AgentLaneService(
                lane_store, sessions, gateway, lane_tools,
                authorize_grant=authorize_lane_grant,
                allowed_tools=tuple(item.name for item in lane_tools.graph.registry.list_all()),
                context_planning=context_planning,
                live_context=get_live_context(),
                effect_journal=SQLiteEffectJournal(
                    state_path("agent-effects.db", "SONDER_AGENT_EFFECTS_DB")
                ),
                compaction_service=get_compaction_service(),
                strategy_observer=compose_workbench_strategy_observer(
                    strategy_trace, strategy_memory, strategy_rollout, lane_store,
                ),
                prompts=prompt_store.render,
                workspace_reality=GitWorkspaceReality(),
                model_directed_compaction=(
                    effective_config.features.model_directed_compaction
                ),
            )
        return interactive_lanes

    def get_delegation_service() -> DelegationService:
        nonlocal continuation_repository, continuation_service, subagent_provider, delegation
        with delegation_lock:
            if delegation_closed:
                raise ProviderLifecycleError('delegation service is closed')
            if delegation is None:
                from .child_storage import compose_child_repository
                if child_repository_factory is None:
                    continuation_repository = compose_child_repository(config or SonderConfig())
                else:
                    from .child_storage import HostChildRepositoryFactory
                    if not isinstance(child_repository_factory, HostChildRepositoryFactory):
                        raise TypeError("child repository factory requires trusted host composition")
                    continuation_repository = child_repository_factory(config or SonderConfig())
                from ..adapters.persistence.durable_continuation import (
                    SQLiteJournalProvenanceSource,
                )
                from ..application.subagents.checkpoint_provenance import (
                    JournalProvenanceStamp,
                    ProvenanceBinding,
                )
                # Every durable child checkpoint is stamped with the effect
                # journal position it relies on.  The journal identity is
                # minted here, by trusted composition, and nowhere else.
                provenance_journal = SQLiteJournalProvenanceSource(
                    get_worker_effect_journal(), create_identity=True,
                )

                def child_provenance_binding(subject):
                    # Same run, worker and epoch as _compose_subagent_binding;
                    # the stamp refuses unless that epoch is the current owner.
                    return ProvenanceBinding(
                        f"subagent:{subject.child_id}", worker_id_for("subagent"),
                        worker_owner_epoch,
                    )

                from ..adapters.workspace_reality import GitWorkspaceReality
                continuation_service = DurableContinuationService(
                    continuation_repository,
                    checkpoint_provenance=JournalProvenanceStamp(
                        provenance_journal, child_provenance_binding,
                    ),
                    workspace_reality=GitWorkspaceReality(),
                )
                from .continuation_recovery import ContinuationRecoveryGate

                continuation_recovery = ContinuationRecoveryGate(continuation_service)
                from ..application.worker_registry.continuation import (
                    ContinuationWorkerRegistry,
                )
                worker_registry = ContinuationWorkerRegistry(
                    continuation_repository,
                    owner_nonce=continuation_service.owner_nonce,
                    owner_pid=continuation_service.owner_pid,
                    owner_host=continuation_service.owner_host,
                    mutation_lock=continuation_service.mutation_lock,
                    admission_gate=continuation_recovery.require_ready,
                )
                from ..adapters.conversational_subagents import (
                    conversational_runner_factory,
                )
                from ..adapters.execution.subagent_dispatch_verifier import (
                    DurableSubagentDispatchVerifier,
                )
                subagent_provider = LocalSubagentProvider(
                    continuation_service,
                    runner_factory=conversational_runner_factory(
                        gateway, get_session_repository(), get_session_capture_service(),
                    ),
                    effect_binding_factory=(
                        lambda request, _context: _compose_subagent_binding(
                            request.child_id or request.parent_id
                        )
                    ),
                    dispatch_verifier=DurableSubagentDispatchVerifier(
                        lambda: continuation_repository
                    ),
                    provenance_journal=provenance_journal,
                    continuation_admission=continuation_recovery.require_ready,
                )
                from ..application.ports.subagents import SubagentBudget

                host_capacity = effective_config.capacity
                host_budget = SubagentBudget(
                    max_children=host_capacity.delegation_max_children,
                    max_depth=host_capacity.delegation_max_depth,
                    max_concurrency=host_capacity.delegation_max_concurrency,
                    max_steps=host_capacity.delegation_max_steps,
                    max_output_tokens=host_capacity.delegation_max_output_tokens,
                    max_wall_seconds=host_capacity.delegation_max_wall_seconds,
                )
                provider = subagent_provider
                delegation = DelegationService(
                    provider, events, worker_registry,
                    host_root_budget=host_budget,
                    register_host_root=lambda root_id, budget, owner_id: provider.register_root(
                        root_id, budget, owner_id=owner_id,
                    ),
                )
                logger.info("delegation service initialized")
            return delegation

    def close_delegation(timeout=None):
        context_planning.close_incremental_resources()
        nonlocal delegation_closed
        timeout = 5 if timeout is None else max(0, timeout)
        started = monotonic()
        with delegation_lock:
            delegation_closed = True
            service, repository = continuation_service, continuation_repository
        if service is None:
            return
        stop = getattr(repository, 'stop_admissions', None)
        if stop is not None:
            stop()
        if not service.close(timeout):
            raise ProviderLifecycleError('child runner cleanup is incomplete')
        close = getattr(repository, 'close', None)
        if close is not None:
            remaining = 5 if timeout is None else max(0, timeout - (monotonic() - started))
            if not close(runners_stopped=True, timeout=remaining):
                raise ProviderLifecycleError('child storage cleanup is incomplete')

    def get_agent_workflow_service() -> AgentWorkflowService:
        nonlocal agent_workflow
        if agent_workflow is None:
            from ..adapters.filesystem.file_ops import _reject_network_path

            agent_workflow = AgentWorkflowService(
                get_delegation_service(), path_guard=_reject_network_path,
            )
            logger.info("agent workflow service initialized")
        return agent_workflow

    def get_lineage_query() -> DurableLineageQuery:
        nonlocal lineage
        if lineage is None:
            get_delegation_service()
            lineage = DurableLineageQuery(
                jobs=get_job_registry(),
                children=continuation_repository,
            )
            logger.info("lineage query service initialized")
        return lineage

    def get_extension_registry() -> ExtensionRegistry:
        nonlocal extension_registry
        if extension_registry is None:
            logger.debug("lazy-init extension registry")
            from ..platform.paths import state_path
            extension_registry = ExtensionRegistry(
                provenance=extension_provenance or ProvenanceInventory.build([]),
                repository=SQLiteExtensionStateRepository(state_path("extensions.db", "SONDER_EXTENSIONS_DB")),
                signature_verifier=extension_signature_verifier,
            )
        return extension_registry

    def get_experiment_manager() -> EphemeralExperimentManager:
        nonlocal experiment_manager
        if experiment_manager is None:
            logger.debug(f"lazy-init experiment manager, startup_authority_provided={extension_startup_authority is not None}")
            # The application service owns lifecycle state and receives only
            # the typed child-host boundary from this composition root.  No
            # experiment may start unless an entrypoint explicitly supplies
            # an authority; the default is deliberately fail-closed.
            authorize = (
                extension_startup_authority
                if extension_startup_authority is not None
                else (lambda _definition: False)
            )
            if extension_startup_authority is None:
                logger.warning("no extension startup authority supplied, all experiment starts will be denied (fail-closed)")

            def host_factory(definition, directory):
                from ..adapters.extensions.host import ExtensionHostLimits

                raw_limits = definition.limits
                memory_limit = (
                    raw_limits.memory_limit_bytes
                    if raw_limits is not None and hasattr(raw_limits, "memory_limit_bytes")
                    else None
                )
                if isinstance(raw_limits, ExtensionHostLimits):
                    host_limits = ExtensionHostLimits(
                        startup_timeout_seconds=raw_limits.startup_timeout_seconds,
                        call_timeout_seconds=raw_limits.call_timeout_seconds,
                        max_output_bytes=raw_limits.max_output_bytes,
                        max_restarts=raw_limits.max_restarts,
                        max_crashes=raw_limits.max_crashes,
                        memory_limit_bytes=raw_limits.memory_limit_bytes,
                        permissions=definition.permissions,
                    )
                elif raw_limits is not None or definition.permissions or definition.extension_id is not None:
                    host_limits = ExtensionHostLimits(
                        memory_limit_bytes=memory_limit,
                        permissions=definition.permissions,
                    )
                else:
                    host_limits = None
                return ExtensionHost(
                    definition.argv,
                    limits=host_limits,
                    cwd=directory,
                    env=dict(definition.environment),
                )

            experiment_manager = EphemeralExperimentManager(
                authorize,
                host_factory=host_factory,
            )
        return experiment_manager

    def get_extension_facade() -> ExtensionApplicationFacade:
        nonlocal extension_facade
        if extension_facade is None:
            extension_facade = ExtensionApplicationFacade(
                get_extension_registry(), get_experiment_manager()
            )
        return extension_facade

    def get_selfmod_service() -> GuardedLegacySelfmodService:
        nonlocal selfmod_service
        if selfmod_service is None:
            # The root module remains the mutation/recovery authority. Keep
            # its import lazy and behind this bootstrap-only port so the
            # application service remains free of legacy dependencies.
            class _LegacySelfmodModulePort:
                def __getattr__(self, name: str):
                    return getattr(importlib.import_module("selfmod"), name)

            if unrestricted_selfmod:
                logger.warning("self-modification service running in UNRESTRICTED mode, safety guards bypassed")
            selfmod_service = GuardedLegacySelfmodService(
                _LegacySelfmodModulePort(), unrestricted=unrestricted_selfmod,
                effect_binding_factory=(
                    lambda run_id: _compose_selfmod_binding(run_id)
                ),
            )
        return selfmod_service

    def unavailable_section(name: str):
        """Expose an honest section state when no owning port is composed."""
        return lambda: ({
            "available": False,
            "section": name,
            "reason": "owning application port is not composed",
        },)

    def session_section():
        events = get_session_repository().search(limit=1024)
        latest: dict[str, object] = {}
        for event in events:
            latest[event.session_id] = event
        return tuple({
            "session_id": event.session_id,
            "last_sequence": event.sequence,
            "last_event_type": event.event_type,
            "occurred_at_utc": event.occurred_at_utc,
        } for event in latest.values())

    def job_section():
        return tuple({
            "job_id": record.identity.job_id,
            "kind": record.identity.kind,
            "status": record.status.value,
            "revision": record.revision,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        } for record in get_job_service().list(limit=1024))

    def task_section():
        import sonder_runtime.adapters.memory_store as memory_store

        state_home = os.environ.get("SONDER_STATE_HOME", "").strip()
        database = (
            str(Path(state_home).expanduser() / "memory.db")
            if state_home else runtime_paths.memory_db_path()
        )
        connection = memory_store.connect(database)
        try:
            rows = memory_store.list_tasks(
                connection, limit=200, include_done=True,
            )
        finally:
            connection.close()
        return tuple({
            "id": row.get("id", ""),
            "title": row.get("title", ""),
            "status": row.get("status", ""),
            "priority": row.get("priority", 0),
            "project": row.get("project", ""),
            "owner": row.get("owner", ""),
            "parent_id": row.get("parent_id", ""),
        } for row in rows)

    def approval_section():
        from ..adapters.persistence import queued_actions

        connection = queued_actions.connect()
        try:
            records = queued_actions.list_actions(connection, limit=256)
        finally:
            connection.close()
        return tuple({
            "approval_id": record.id,
            "action_type": record.action_type,
            "proposed_by": record.proposed_by.value,
            "execution_scope": record.execution_scope,
            "state": record.state.value,
            "version": record.version,
            "created": record.created,
            "updated": record.updated,
        } for record in records)

    def context_section():
        assembly = context_planning.last_good()
        if assembly is None:
            return unavailable_section("context")()
        return ({
            "available": True,
            "model": assembly.plan.model,
            "input_budget_tokens": assembly.plan.input_budget_tokens,
            "selected_tokens": assembly.selected_tokens,
            "sections": {
                name: len(selection.selected)
                for name, selection in assembly.selections.items()
            },
            "has_prefix_manifest": assembly.prefix is not None,
            "has_replay_manifest": assembly.replay is not None,
        },)

    def memory_explanation_section():
        return tuple({
            "memory_class": memory_class.value,
            "write_min_confidence": policy.write_min_confidence,
            "write_requires_provenance": policy.write_requires_provenance,
            "write_requires_evidence_or_confirmation": (
                policy.write_requires_explicit_or_evidence
            ),
            "retrieval_enabled": policy.retrieval_enabled,
            "retrieval_requires_scope": policy.retrieval_requires_scope,
            "default_max_age_seconds": (
                policy.default_max_age.total_seconds()
                if policy.default_max_age is not None else None
            ),
            "promotion_enabled": policy.promotion_enabled,
            "export_allowed": policy.export_allowed,
            "deletion_allowed": policy.deletion_allowed,
            "private_by_default": policy.private_by_default,
        } for memory_class, policy in sorted(
            memory_facade.policy.policies.items(), key=lambda item: item[0].value
        ))

    def update_section():
        try:
            read_update_status = importlib.import_module(
                "sonder_runtime.adapters.updates.control_plane"
            ).read_update_status
            status = read_update_status()
        except Exception:
            logger.error("update status check failed, control plane module failed to load or execute", exc_info=True)
            logger.warning("update status unavailable, control plane module failed to load or execute")
            return unavailable_section("updates")()
        return ({
            "available": True,
            "running_version": status.get("running_version", ""),
            "running_commit": status.get("running_commit", ""),
            "platform": status.get("platform", ""),
            "plan_count": len(status.get("plans", ())),
            "has_active_release": status.get("active_release") is not None,
            "has_previous_release": status.get("previous_release") is not None,
        },)

    def selfmod_section():
        rows = get_selfmod_service().list_runs(limit=64)
        return tuple({
            "run_id": row.get("id", ""),
            "phase": row.get("phase", ""),
            "objective": str(row.get("objective", ""))[:256],
            "approved": bool(row.get("approval_given", False)),
            "tests_passed": bool(row.get("tests_passed", False)),
        } for row in rows)

    def startup_authority_section():
        experiments = get_experiment_manager().snapshot()
        return ({
            "authority": "extension_startup",
            "configured": True,
            "experiment_count": len(experiments),
            "running_count": sum(1 for item in experiments if item.state == "running"),
        },)

    memory_unit_of_work = compose_memory_unit_of_work(effective_config)

    memory_facade = MemoryLearningFacade(
        memory_unit_of_work,
        recall_service=RecallService(LegacyRecallGateway()),
    )

    def agent_section():
        return tuple({
            "name": registration.name,
            "role": registration.role,
            "mutation_policy": registration.mutation_policy,
            "default_tier": registration.default_tier,
        } for registration in get_agent_registry().registrations)

    def provider_section():
        return tuple({
            "provider_id": report.provider_id,
            "status": report.status.value,
            "detail": report.detail,
            "checked_at": report.checked_at,
        } for report in (
            provider.provider.health()
            for provider in provider_registry.providers()
        ))

    def training_section():
        reports = tuple(
            provider.provider.health()
            for provider in provider_registry.providers()
            if "training" in provider.provider_id.casefold()
        )
        if not reports:
            return unavailable_section("training")()
        return tuple({
            "available": True,
            "provider_id": report.provider_id,
            "status": report.status.value,
            "detail": report.detail,
            "checked_at": report.checked_at,
        } for report in reports)

    def extension_section():
        return tuple({
            "extension_id": record.extension_id,
            "scope": record.scope.value,
            "project_id": record.project_id,
            "version": record.version,
            "enabled": record.enabled,
            "health_state": record.health_state.value,
            "crash_count": record.crash_count,
        } for record in get_extension_registry().snapshot().records)

    def compute_fabric_section():
        registry = get_compute_registry()
        try:
            get_compute_snapshot()
        except Exception as exc:
            logger.error(f"local compute snapshot probe failed, node health will report unknown", exc_info=True)
            logger.warning(f"local compute snapshot probe failed: {type(exc).__name__}, node health will report unknown")
            local_error = type(exc).__name__
        else:
            local_error = ""
        now = datetime.now(timezone.utc)
        rows = []
        for node in registry.configured_nodes():
            observed = registry.last_observation(node.node_id)
            rows.append({
                "node_id": node.node_id,
                "local": node.local,
                "configured": True,
                "observed": observed is not None,
                "stale": registry.is_stale(node.node_id, now=now),
                "health": observed.health.value if observed is not None else "unknown",
                "observed_at": (
                    observed.observed_at.isoformat() if observed is not None else None
                ),
                "received_at": (
                    observed.received_at.isoformat()
                    if observed is not None and observed.received_at is not None
                    else None
                ),
                "active_jobs": observed.active_jobs if observed is not None else None,
                "workloads": sorted(item.value for item in node.allowed_workloads),
                "capabilities": sorted(
                    item.value
                    for item in (
                        observed.effective_capabilities
                        if observed is not None else frozenset()
                    )
                ),
                "evidence_ref": observed.evidence_ref if observed is not None else None,
                "probe_error": (
                    local_error if node.local else registry.last_probe_error(node.node_id) or ""
                ),
            })
        return tuple(rows)

    def lineage_section():
        try:
            query = get_lineage_query()
            nodes = query.snapshot(limit=200)
            return tuple(
                {"node_id": n.node_id, "parent_id": n.parent_id, "root_id": n.root_id,
                 "kind": n.kind, "status": n.status, "depth": n.depth}
                for n in nodes
            )
        except Exception:
            logger.debug("lineage section snapshot failed", exc_info=True)
            return ()

    default_control_plane_service = control_plane_snapshot_service or ControlPlaneSnapshotService({
        "sessions": session_section,
        "plans": task_section,
        "approvals": approval_section,
        "jobs": job_section,
        "agents": agent_section,
        "model_hardware": provider_section,
        "context": context_section,
        "memory_explanations": memory_explanation_section,
        "extensions": extension_section,
        "training": training_section,
        "selfmod": selfmod_section,
        "updates": update_section,
        "health": provider_section,
        "startup_authorities": startup_authority_section,
        "compute_fabric": compute_fabric_section,
        "lineage": lineage_section,
    })

    # Bounded process-local counters/recent events decorate the durable
    # operations.db sink; they never replace its audit authority. Unattended
    # permission decisions leave their content-free receipts on this same
    # sink, replacing the default the legacy module installs when it loads
    # before a graph exists.
    from ..platform.logging import redactor_for_config

    runtime_redactor = redactor_for_config(config or SonderConfig())
    live_telemetry = _compose_live_telemetry(
        config, runtime_redactor, provider_bindings,
    )
    # Host-owned linked-project protected roots provider (Wave-10 #3).
    # Uses explicit provider, composed project_registry, or the real local
    # <state_home>/linked_projects.json store (returns () when absent/empty,
    # raises if an existing store file is malformed/unreadable per file_ops.py).
    from ..adapters.filesystem.file_ops import (
        register_protected_roots_provider,
        unregister_protected_roots_provider,
    )

    _host_protected_roots_cb: Any | None = None
    if protected_roots_provider is not None:
        _host_protected_roots_cb = protected_roots_provider
    elif project_registry is not None:
        _linked_fn = getattr(project_registry, "linked_roots", None)
        if not callable(_linked_fn):
            _linked_fn = getattr(project_registry, "list_linked_roots", None)
        if callable(_linked_fn):
            def _registry_roots_provider(_fn: Any = _linked_fn) -> tuple[str, ...]:
                return tuple(str(r) for r in _fn())

            _host_protected_roots_cb = _registry_roots_provider
    else:
        import json as _json
        import stat as _stat

        from ..adapters.evaluation_failure_corpus import _open_nofollow_readonly

        _state_home = Path(
            effective_config.state.home or runtime_paths.default_home()
        )
        _home_real = os.path.realpath(str(_state_home))
        _home_pfx = _home_real.rstrip("\\/") + os.sep
        _home_pfx_nc = os.path.normcase(_home_pfx)
        _MAX_LINKED_PROJECTS_BYTES = 1_048_576

        def _default_linked_projects_provider(
            _base: str = _home_real,
            _pfx: str = _home_pfx,
            _pfx_nc: str = _home_pfx_nc,
        ) -> tuple[str, ...]:
            store_cand = os.path.normpath(os.path.join(_base, "linked_projects.json"))
            if not store_cand.startswith(_pfx) or not os.path.normcase(store_cand).startswith(_pfx_nc):
                raise ValueError("linked_projects.json escapes state home")
            try:
                st = os.lstat(store_cand)
            except FileNotFoundError:
                return ()
            if (
                _stat.S_ISLNK(st.st_mode)
                or not _stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or (int(getattr(st, "st_file_attributes", 0)) & 0x400) != 0
            ):
                raise ValueError("linked_projects.json must be a regular non-symlink single-link file")
            if st.st_size > _MAX_LINKED_PROJECTS_BYTES:
                raise ValueError("linked_projects.json exceeds 1 MiB limit")
            fd = _open_nofollow_readonly(Path(store_cand), base_real=_base)
            try:
                fst = os.fstat(fd)
                if (
                    not _stat.S_ISREG(fst.st_mode)
                    or fst.st_nlink != 1
                    or (int(getattr(fst, "st_file_attributes", 0)) & 0x400) != 0
                    or (fst.st_dev, fst.st_ino, fst.st_size) != (st.st_dev, st.st_ino, st.st_size)
                ):
                    raise ValueError("linked_projects.json identity changed while opening")
                chunks: list[bytes] = []
                total = 0
                while total <= _MAX_LINKED_PROJECTS_BYTES:
                    chunk = os.read(fd, min(65536, _MAX_LINKED_PROJECTS_BYTES + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total != fst.st_size or total > _MAX_LINKED_PROJECTS_BYTES:
                    raise ValueError("linked_projects.json size changed or exceeds 1 MiB limit")
                raw_bytes = b"".join(chunks)
            finally:
                os.close(fd)
            raw_obj = _json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(raw_obj, list):
                raise ValueError("linked_projects.json must contain a JSON list of absolute paths")
            roots: list[str] = []
            for item in raw_obj:
                if not isinstance(item, str) or not item.strip() or not os.path.isabs(item):
                    raise ValueError("linked_projects.json entries must be non-empty absolute paths")
                roots.append(item)
            return tuple(roots)

        _host_protected_roots_cb = _default_linked_projects_provider
    if _host_protected_roots_cb is not None:
        register_protected_roots_provider(_host_protected_roots_cb)

    # Bounded instance-scoped live fleet snapshot subscriber (Wave-10 #15).
    def _on_fleet_snapshot(snap: object, agent_id: object, event: object) -> None:
        if not isinstance(snap, Mapping):
            return
        pressure_obj = snap.get("pressure")
        raw_band: object = None
        if isinstance(pressure_obj, Mapping):
            raw_band = pressure_obj.get("band")
        elif pressure_obj is not None:
            raw_band = getattr(pressure_obj, "band", None)
        if hasattr(raw_band, "value"):
            raw_band = getattr(raw_band, "value", None)
        pressure_band = str(raw_band)[:32] if isinstance(raw_band, str) and raw_band.strip() else "UNKNOWN"
        fleet_emit = getattr(live_telemetry.telemetry, "fleet_snapshot", None)
        if callable(fleet_emit):
            fleet_emit(
                transition=str(event or "")[:64],
                running_agents=int(snap.get("running_agents") or 0),
                queued_agents=int(snap.get("queued_agents") or 0),
                pressure_band=pressure_band,
                has_agent=bool(agent_id),
            )

    _master_orchestrator: Any | None
    try:
        _master_orchestrator = importlib.import_module("runtime.master_orchestrator")
        _master_orchestrator.subscribe_fleet_snapshots(_on_fleet_snapshot)
        _fleet_subscribed = True
    except Exception:  # noqa: BLE001
        _master_orchestrator = None
        _fleet_subscribed = False

    _orig_telemetry_close = live_telemetry.close
    _host_hooks_torn_down = False

    def _close_with_host_hooks() -> None:
        nonlocal _host_hooks_torn_down
        if not _host_hooks_torn_down:
            _host_hooks_torn_down = True
            if _host_protected_roots_cb is not None:
                try:
                    unregister_protected_roots_provider(_host_protected_roots_cb)
                except Exception:  # noqa: BLE001
                    pass
            if _fleet_subscribed and _master_orchestrator is not None:
                try:
                    _master_orchestrator.unsubscribe_fleet_snapshots(_on_fleet_snapshot)
                except Exception:  # noqa: BLE001
                    pass
        _orig_telemetry_close()

    # Seam 7: publish closed content-free runtime.prepacker.status events
    # from the live bound prepackers on ContextPlanningFacade (self._prepackers).
    _emit_prepacker = getattr(live_telemetry.telemetry, "prepacker_status", None)
    if callable(_emit_prepacker):
        def _publish_prepacker_snapshot(snap: dict[str, object]) -> None:
            raw_digest = snap.get("prefix_sha256")
            _emit_prepacker(
                status=str(snap.get("status") or "cold"),
                file_count=int(snap.get("file_count") or 0) if isinstance(snap.get("file_count"), int) else 0,
                wire_bytes=int(snap.get("wire_bytes") or 0) if isinstance(snap.get("wire_bytes"), int) else 0,
                block_count=int(snap.get("block_count") or 0) if isinstance(snap.get("block_count"), int) else 0,
                dirty_blocks=int(snap.get("dirty_blocks") or 0) if isinstance(snap.get("dirty_blocks"), int) else 0,
                cold_reads=int(snap.get("cold_reads") or 0) if isinstance(snap.get("cold_reads"), int) else 0,
                hot_reads=int(snap.get("hot_reads") or 0) if isinstance(snap.get("hot_reads"), int) else 0,
                prefix_sha256=raw_digest if isinstance(raw_digest, str) else None,
                link_domain_closed=bool(snap.get("link_domain_closed", False)),
            )

        context_planning.set_prepacker_status_listener(_publish_prepacker_snapshot)
        _initial_snaps = context_planning.prepacker_status_snapshots()
        if not _initial_snaps:
            _emit_prepacker(status="disabled", link_domain_closed=False)
        else:
            for _snap in _initial_snaps:
                _publish_prepacker_snapshot(_snap)

    operations_events_page = _operations_events_reader(runtime_redactor)
    # Wire Rank #11 route.outcome telemetry emitter onto any composed gateway facade / raw gateway.
    _route_outcome_emitter = getattr(live_telemetry.telemetry, "route_outcome", None)
    if callable(_route_outcome_emitter):
        _seen_gateways: set[int] = set()
        _cur_gw: Any = gateway
        while _cur_gw is not None and id(_cur_gw) not in _seen_gateways:
            _seen_gateways.add(id(_cur_gw))
            _setter = getattr(_cur_gw, "set_route_telemetry_emitter", None)
            if callable(_setter):
                _setter(_route_outcome_emitter)
            _cur_gw = getattr(_cur_gw, "_gateway", None)
    # The export bridge is a sibling of the durable sink inside the local
    # inspection decorator: LocalObservabilitySink itself still has no
    # exporter, and operations.db still receives every event first.
    events = LocalObservabilitySink(
        TeeEventSink(
            OperationsEventSink(redactor=runtime_redactor),
            live_telemetry.event_bridge,
        ),
        redactor=runtime_redactor,
    )
    permission_receipts.install(lambda: events)

    # The typed tool boundary for the workbench file families (the reads and
    # the mutations). The resource policy admits exactly those families; the
    # permission-modes evaluator makes the operator's standing policy the
    # second gate on every typed call that was not already decided by the
    # surface forwarding it; every receipt is durable before it is visible.
    logger.debug("composing typed tool application facade")
    tool_audit = DurableToolAuditRepository(
        runtime_paths.state_path(
            os.path.join("audit", "tool-receipts.jsonl"), "SONDER_TOOL_AUDIT",
        ),
        redactor=runtime_redactor,
        limits=ToolAuditLimits(),
    )

    # Developer tools: host tool inventory, structured test runs and the
    # output digest. Composition is lazy -- nothing probes, reads a project or
    # launches here -- and a runtime that cannot compose them still serves
    # every other tool; their surfaces then report them as unavailable.
    developer_tools = _compose_developer_tools(
        config, runtime_redactor, get_job_registry, get_process_job_provider,
    )
    # Crash and profile digests (bootstrap/debug_tools.py), over the same
    # inventory, job registry and process provider; None when unavailable.
    debug_tools = _compose_debug_tools(
        config, runtime_redactor, developer_tools, get_job_registry, get_process_job_provider,
    )

    # C++ build tools (bootstrap/build_tools.py): build model, build jobs and
    # the bounded build-fix loop, in front of the developer tools. The grant
    # registry holds the narrow authority a build_fix approval mints for its
    # own in-scope writes; the fix loop's typed writes reach this facade
    # through the getter once it exists.
    build_grants = _build_grant_registry()
    build_tools = _compose_build_tools(
        config, runtime_redactor, developer_tools, get_job_registry, get_process_job_provider,
        build_grants, tools_getter=lambda: typed_tools_ref.get("tools"),
        model_gateway_getter=lambda: gateway,  # build_fix applies model patches
        # Every fix edit is a ``build-fix`` effect in the worker effect
        # journal, under this host's worker identity and owner epoch.
        effect_binding_factory=lambda run_id, scope: worker_binding(
            family="build-fix", scope=scope, run_id=run_id,
        ),
    )

    tools = ToolApplicationFacade.compose(
        typed_tool_registry(),
        build_tool_executor(
            build_tools,
            _debug_executor_chain(
                debug_tools,
                developer_tools,
                live_context=get_live_context,
                compute_service=resolve_compute_service,
            ),
            grants=build_grants,
        ),
        policy=typed_tool_policy(),
        redactor=PatternOutputRedactor(runtime_redactor.redact),
        receipts=ReceiptStore(),
        audit=tool_audit,
        permissions=(DeveloperToolPermissionEvaluator(
            developer_tools, policy_names=POLICY_NAMES,
            resolvers={**build_permission_resolvers(build_tools, grants=build_grants),
                       **debug_permission_resolvers(debug_tools)},
            grant_authorities=(build_grants,),
        ),),
    )
    typed_tools_ref["tools"] = tools
    responses_client_instance = responses_client
    responses_client_lock = RLock()

    def get_responses_client():
        nonlocal responses_client_instance
        with responses_client_lock:
            if responses_client_instance is None:
                from ..adapters.inference.sonder_inference_gateway import (
                    config_from_env as _inference_config_from_env,
                )
                from ..adapters.inference.sonder_responses_client import (
                    MAX_TIMEOUT_SECONDS as _MAX_RESPONSES_TIMEOUT,
                    SonderResponsesClient,
                    SonderResponsesConfig,
                )
                inf_cfg = _inference_config_from_env()
                responses_cfg = SonderResponsesConfig(
                    base_url=inf_cfg.base_url,
                    model=inf_cfg.model,
                    api_key=inf_cfg.api_key,
                    allow_remote=inf_cfg.allow_remote,
                    ca_bundle=inf_cfg.ca_bundle,
                    timeout_seconds=min(
                        float(inf_cfg.timeout_seconds),
                        float(_MAX_RESPONSES_TIMEOUT),
                    ),
                )
                responses_client_instance = SonderResponsesClient(responses_cfg)
            return responses_client_instance

    # The portable client/SDK schema (API-007/008) is derived from the same
    # served tool catalog, so its digest changes exactly when that catalog
    # does.  The facade is deny-by-default: the hosting interface supplies
    # authorization and owns any stream it opens on it.
    protocol = ProtocolApplicationFacade.compose(tools.catalogs)

    from .artifact_mobility import compose_artifact_mobility
    mobility_binding, mobility_status, mobility_list, mobility_available, mobility_close = (
        compose_artifact_mobility(lambda: config,
            source_binding=_artifact_mobility_source_binding)
    )

    logger.info(f"application graph assembled, profile={profile!r}")
    logger.debug(f"assembling Application graph for profile={profile!r}")
    application = Application(
        profile=profile,
        runtime_policy=RuntimePolicyService(RuntimePolicyRepository(), shipped_floor, model_list_values),
        provider_bindings=provider_bindings,
        model_gateway=raw_gateway,  # text consumers only (see above)
        provider_registry=provider_registry,
        provider_overrides=ProviderOverrideService(
            ProviderOverridePolicy({item.provider_id: item.provider_id for item in provider_registry.providers()})
        ),
        specialized_providers=specialized_bundle,
        chat=ChatService(
            ServedTierGateway(raw_gateway, bindings=provider_bindings),
            session_capture_service,
            chat_default_tier=lambda: target_resolver_without_identity(target_resolver)("sonder", None).tier_label or "sonder",
            strict_alias_provider_available="ollama" in provider_bindings.required_providers,
            session_capture_factory=(
                None
                if session_capture_service is not None
                else get_session_capture_service
            ),
        ),
        automation=AutopilotRepository(),
        # A UnitOfWork is per-transaction, so the graph exposes a factory, not
        # a singleton; each call opens and owns its own connection scope.
        unit_of_work=memory_unit_of_work,
        tool_executor=ToolExecutorAdapter(live_context=get_live_context),
        tools=tools,
        protocol=protocol,
        tool_audit=tool_audit,
        process_probe=ProcessProbeAdapter(),
        events=events,
        clock=SystemClock(),
        backup=BackupService(LegacyBackupGateway()),
        inspections=InspectionService(InspectionExecutorAdapter()),
        recall=RecallService(LegacyRecallGateway()),
        memory=memory_facade,
        evaluation_history=EvaluationHistoryService(
            EvaluationHistoryReaderAdapter()
        ),
        evaluation_service=get_evaluation_service,
        preferences=PreferenceService(
            LegacyPreferenceRepository(preference_connection_factory),
            PreferenceCodecAdapter(preference_module_provider),
            NullPreferenceEventSink(),
        ),
        workflows=WorkflowService(
            WorkflowRepositoryAdapter(),
            LoopRunnerAdapter(),
            restart_recovery=get_workflow_restart_recovery,
            owner_stamp=current_process_owner,
        ),
        workflow_restart_recovery=get_workflow_restart_recovery,
        session_repository=get_session_repository,
        session_capture_service=get_session_capture_service,
        session_checkpoint_privacy_service=get_session_checkpoint_privacy_service,
        session_continuity_service=get_session_continuity_service,
        session_http_facade=get_session_http_facade,
        compaction_service=get_compaction_service,
        job_registry=get_job_registry,
        job_service=get_job_service,
        memory_replication=memory_replication_service,
        process_job_provider=get_process_job_provider,
        job_recovery=recover_jobs,
        worker_effect_reconciliation=reconcile_worker_effects,
        worker_effect_recovery=recover_worker_effects,
        workflow_engine=get_workflow_engine,
        agent_registry=get_agent_registry,
        config=config,
        vision=vision,
        code_infill=code_infill,
        web_provider=LegacyWebProvider(),
        extension_registry=get_extension_registry,
        experiment_manager=get_experiment_manager,
        extension_facade=get_extension_facade,
        selfmod_service=get_selfmod_service,
        context_planning=context_planning,
        control_plane_snapshot_service=default_control_plane_service,
        compute_registry=get_compute_registry,
        compute_snapshot=get_compute_snapshot,
        compute_scheduler=compute_scheduler,
        compute_job_worker=get_compute_job_worker,
        built_compute_job_worker=lambda: compute_job_worker,
        compute_service=get_compute_service,
        compute_inventory_page=compute_inventory_page,
        operations_events_page=operations_events_page,
        compute_refresh_page=compute_refresh_page,
        close_compute=close_compute,
        close_delegation=close_delegation,
        artifact_mobility_status=mobility_status,
        artifact_mobility_list=mobility_list,
        close_artifact_mobility=mobility_close,
        _artifact_mobility_binding=mobility_binding,
        _artifact_mobility_available=mobility_available,
        inference_pool=inference_pool,
        inference_membership=inference_membership,
        delegation_service=get_delegation_service,
        agent_lanes=get_agent_lanes,
        agent_workflow_service=get_agent_workflow_service,
        lineage_query=get_lineage_query,
        container_world_provider=GuardedContainerWorld(
            ContainerWorldConfig(world_id="default-container", image="sonder-sandbox:latest"),
        ),
        remote_world_provider=None,
        developer_tools=developer_tools,
        debug_tools=debug_tools,
        telemetry=live_telemetry.telemetry,
        telemetry_feed=live_telemetry.producer,
        close_telemetry=_close_with_host_hooks,
        responses_client=get_responses_client,
    )
    typed_tools_ref["app"] = application
    if config is not None and config.child_storage.backend == 'postgresql':
        try:
            application.delegation_service()
        except Exception:
            application.close_providers(timeout=5)
            raise
    try:
        # Runtime startup: resolve what the host can prove about effects a
        # crashed predecessor left unresolved.  Failure is logged and leaves
        # every fence in place (fail closed); it does not block composition.
        reconcile_worker_effects()
    except Exception as exc:  # noqa: BLE001 - fences remain; restart path retries
        logger.warning(
            "startup worker effect reconciliation failed; unresolved effects stay fenced: %s",
            type(exc).__name__,
        )
    # After the journal proof: mark build fixes a crashed predecessor left
    # "running"/"planned" as interrupted (never retried, never reverted), but
    # only while no other runtime process is live on this state.
    _recover_interrupted_build_fixes(build_tools, peer_hosts_live=_build_fix_peer_hosts_live)
    if inference_pool is not None:
        ollama_pool.configure_typed_pool(inference_pool)
        from .pool_wiring import attach_pool_to_gateway
        attach_pool_to_gateway(raw_gateway, inference_pool)
    return application


_default_config: SonderConfig | None = None
_default_runtime_close_lock = RLock()
_default_runtime_closing = False
_default_application_close = None
_default_compute_close = None
_default_delegation_close = None
_default_memory_replication_close = None
_default_artifact_mobility_close = None
_default_inference_close = None
_default_inference_pool_close = None
_owned_default_application = None


def close_default_compute(timeout=None):
    with _default_runtime_close_lock:
        if _default_runtime_closing:
            raise RuntimeError("default application cleanup is in progress")
        if _default_application_close is not None:
            raise RuntimeError("full default graph owns compute cleanup")
        close = _default_compute_close
    if close is not None:
        close(timeout=timeout)


def _clear_default_runtime_callbacks_locked():
    """Drop every callback while the default-runtime lock is held."""
    global _default_application_close, _default_compute_close
    global _default_delegation_close, _default_memory_replication_close
    global _default_artifact_mobility_close, _default_inference_close
    global _default_inference_pool_close
    _default_application_close = None
    _default_compute_close = None
    _default_delegation_close = None
    _default_memory_replication_close = None
    _default_artifact_mobility_close = None
    _default_inference_close = None
    _default_inference_pool_close = None


def _bind_default_runtime_callbacks_locked(application: Application) -> None:
    """Publish exactly one graph's cleanup callbacks under the lifecycle lock."""
    global _default_application_close, _default_compute_close
    global _default_delegation_close, _default_memory_replication_close
    global _default_artifact_mobility_close, _default_inference_close
    global _default_inference_pool_close
    _default_application_close = application.close_providers
    _default_compute_close = application.close_compute
    _default_delegation_close = application.close_delegation
    _default_memory_replication_close = getattr(
        getattr(application, "memory_replication", None), "close", None,
    )
    _default_artifact_mobility_close = application.close_artifact_mobility
    controller = application.inference_membership
    _default_inference_close = controller.close if controller is not None else None
    drain = getattr(application.inference_pool, "drain", None)
    _default_inference_pool_close = drain if callable(drain) else None


def _claim_default_runtime_cleanup():
    """Atomically detach one default graph for its sole cleanup owner."""
    global _default_runtime_closing, _default_application_close
    global _default_compute_close, _default_delegation_close
    global _default_memory_replication_close, _default_artifact_mobility_close
    global _default_inference_close, _default_inference_pool_close
    with _default_runtime_close_lock:
        if _default_runtime_closing:
            return None
        application_close = _default_application_close
        artifact_close = _default_artifact_mobility_close
        delegation_close = _default_delegation_close
        compute_close = _default_compute_close
        memory_replication_close = _default_memory_replication_close
        inference_close = _default_inference_close
        inference_pool_close = _default_inference_pool_close
        _clear_default_runtime_callbacks_locked()
        if not any((application_close, artifact_close, delegation_close,
                    compute_close, memory_replication_close, inference_close,
                    inference_pool_close)):
            return None
        _default_runtime_closing = True
        return (
            application_close,
            artifact_close,
            delegation_close,
            compute_close,
            memory_replication_close,
            inference_close,
            inference_pool_close,
        )


def _finish_default_runtime_cleanup():
    """Retire a closed lazy graph so it can never be rebound."""
    global _default_runtime_closing
    with _default_runtime_close_lock:
        try:
            if _owned_default_application is None:
                _application_lifecycle.reset()
        finally:
            _default_runtime_closing = False


def _run_claimed_default_runtime_cleanup(claim, *, timeout):
    """Run one detached cleanup outside the lifecycle lock."""
    (application_close, artifact_close, delegation_close, compute_close,
     memory_replication_close, inference_close, inference_pool_close) = claim
    try:
        if application_close is not None:
            application = getattr(application_close, "__self__", None)
            try:
                if type(application) is Application:
                    from .legacy_interfaces import detach_owned_application

                    detach_owned_application(application)
            finally:
                # The legacy handoff is compatibility bookkeeping.  A busy
                # legacy lock must never prevent the exact graph from closing
                # its providers and leaving inference admission live.
                application_close(timeout=timeout)
            return
        started = monotonic()
        try:
            if artifact_close is not None:
                artifact_close()
        finally:
            try:
                if delegation_close is not None:
                    delegation_close(timeout=timeout)
            finally:
                try:
                    if compute_close is not None:
                        compute_close(timeout=max(0, timeout - (monotonic() - started)))
                finally:
                    try:
                        if memory_replication_close is not None:
                            memory_replication_close()
                    finally:
                        try:
                            if inference_pool_close is not None and not inference_pool_close(
                                timeout_seconds=min(30, max(0, timeout - (monotonic() - started)))
                            ):
                                raise TimeoutError("inference worker pool has not drained")
                        finally:
                            if inference_close is not None and not inference_close(
                                timeout=min(30, max(0, timeout - (monotonic() - started)))
                            ):
                                raise TimeoutError("inference membership refresh has not stopped")
    finally:
        _finish_default_runtime_cleanup()


def start_inference_membership(application) -> bool:
    """Start static worker membership for a long-lived owner surface.

    Static configuration names its remote workers directly, and their
    snapshot is signed in-process without any source I/O. Without this loop
    a configured remote worker stays in probation forever, because only the
    controller can admit it. Construction still starts nothing; the serving
    entrypoints (serve, MCP, REPL) are the owners that opt in here. External
    membership keeps its explicit, operator-driven lifecycle.
    """
    controller = getattr(application, "inference_membership", None)
    pool = getattr(application, "inference_pool", None)
    config = getattr(application, "config", None)
    if controller is None or pool is None or config is None:
        return False
    if config.membership.mode == "external" or not pool.has_configured_remote_workers:
        return False
    controller.start(refresh_now=True)
    return True


def close_default_runtime_resources(timeout=5):
    """Close only the already composed default graph, without creating one."""
    timeout = 5 if timeout is None else max(0, timeout)
    # A composed Application has one authoritative close path.  The claim
    # makes provider unregister non-repeatable even across host/atexit races.
    claim = _claim_default_runtime_cleanup()
    if claim is None:
        return
    _run_claimed_default_runtime_cleanup(claim, timeout=timeout)


def _close_default_at_exit():
    try:
        close_default_runtime_resources(timeout=5)
    except Exception:
        logger.error("default runtime cleanup incomplete; recovery proof may be required")


atexit.register(_close_default_at_exit)



def _build_default_application() -> Application:
    if _default_config is None:
        return build_application()
    return build_application(config=_default_config)


_application_lifecycle = ApplicationLifecycle(_build_default_application)


def install_owned_application(application: Application) -> None:
    """Private required-new child composition; never an external factory seam."""
    global _owned_default_application, _default_config
    if type(application) is not Application or type(application.config) is not SonderConfig:
        raise TypeError("exact configured Application required")
    from .legacy_interfaces import require_inference_application
    require_inference_application(application)
    with _default_runtime_close_lock:
        if _default_runtime_closing:
            raise RuntimeError("default application cleanup is in progress")
        _application_lifecycle.install_owned(application)
        _owned_default_application = application
        _default_config = application.config
        _bind_default_runtime_callbacks_locked(application)


def stop_owned_application(application: Application) -> None:
    """Freeze compatibility lookup; the live host still owns actual cleanup."""
    with _default_runtime_close_lock:
        if application is not _owned_default_application:
            raise RuntimeError("exact owned Application required")
        if _default_runtime_closing:
            raise RuntimeError("default application cleanup is in progress")
        _application_lifecycle.stop_owned(application)
        _clear_default_runtime_callbacks_locked()
    # Detach before the managed resource ledger reaches its provider closer.
    # This prevents a later compatibility path from retaining a closed graph.
    from .legacy_interfaces import detach_owned_application

    detach_owned_application(application)


def built_default_app() -> Application | None:
    """The default graph if one is already built; never composes one.

    Observability paths use this so describing a request can never be the
    reason a whole application graph gets constructed.
    """
    application = _application_lifecycle.current()
    return application if type(application) is Application else None


def default_app(*, config: SonderConfig | None = None) -> Application:
    """Process-wide default graph for compatibility shims."""
    logger.debug(f"default_app called, config_provided={config is not None}")
    global _default_config
    from .legacy_interfaces import require_inference_application
    if config is not None:
        if type(config) is not SonderConfig:
            raise TypeError("config must be a SonderConfig when provided")
    while True:
        claim = None
        with _default_runtime_close_lock:
            if _default_runtime_closing:
                # A caller may not replace the selected configuration or bind
                # callbacks while another owner has detached the old graph.
                raise RuntimeError("default application cleanup is in progress")
            if _owned_default_application is not None:
                if config is not None and config is not _owned_default_application.config:
                    raise RuntimeError("owned application config selection is immutable")
                application = _application_lifecycle.get()
                require_inference_application(application)
                return application
            if config is not None and _default_config is not config:
                # Explicit entrypoint configuration is startup authority.  A
                # bound prior graph must finish its cleanup before a different
                # configuration can build or publish a replacement.
                claim = _claim_default_runtime_cleanup()
                if claim is None:
                    _default_config = config
                    _application_lifecycle.reset()
            if claim is None:
                application = _application_lifecycle.get()
                if type(application) is not Application:
                    raise ValueError("invalid legacy membership binding: exact default Application required")
                if (application.config is not None or application.inference_pool is not None
                        or application.inference_membership is not None):
                    require_inference_application(application)
                if config is not None and application.config is not config:
                    logger.critical("default application was already built with a different config object -- process-wide state is inconsistent and cannot be recovered")
                    raise RuntimeError("default application was already built without this config")
                _bind_default_runtime_callbacks_locked(application)
                return application
        # Cleanup deliberately runs outside the selector lock; default_app
        # refuses admission during this interval and then retries selection.
        _run_claimed_default_runtime_cleanup(claim, timeout=5)


def _artifact_mobility_operator_application() -> Application:
    """Use only the host's existing exact graph or canonical first-start files.

    No caller arguments or environment configuration selectors enter this path.
    Once composed, the default/owned graph pins this authority until host reset.
    """
    if _owned_default_application is not None or _default_config is not None:
        application = default_app()
    else:
        from .artifact_mobility import _load_mobility_host_config
        application = default_app(config=_load_mobility_host_config())
    if type(application) is not Application or type(application.config) is not SonderConfig:
        from ..application.artifacts.mobility import MobilityJournalError
        raise MobilityJournalError("UNAVAILABLE")
    return application


def reset_for_tests() -> None:
    global _default_config
    claim = None
    with _default_runtime_close_lock:
        if _owned_default_application is not None:
            raise RuntimeError("owned application cannot be reset")
        if _default_runtime_closing:
            raise RuntimeError("default application cleanup is in progress")
        claim = _claim_default_runtime_cleanup()
    if claim is not None:
        _run_claimed_default_runtime_cleanup(claim, timeout=5)
    with _default_runtime_close_lock:
        if _default_runtime_closing:
            raise RuntimeError("default application cleanup is in progress")
        _clear_default_runtime_callbacks_locked()
        _default_config = None
        _application_lifecycle.reset()
    runtime_paths.reset_home()
    ollama_endpoint.reset_typed_endpoint()
