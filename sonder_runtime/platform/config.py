"""Typed, deterministic, fail-closed production configuration loader.

SPEC-2 section 3: this module is the sole production configuration source.
Precedence, lowest to highest:

    built-in safe defaults
    < profile TOML
    < secrets environment file
    < process environment (compatibility variables)
    < explicit command-line overrides

Secrets are never accepted in TOML — a secret key in the TOML file is a
validation error, not a convenience.  Validation collects *all* errors so
an operator fixes a configuration in one pass, and no caller may open a
listener until ``load_config`` returns without errors.

The hot-reloadable runtime policy (runtime_policy.py) stays separate on
purpose: it may pick model aliases and routing lanes but can never widen
network, filesystem, credential, or cloud permissions.
"""
from __future__ import annotations

import difflib

import ipaddress
import logging
import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from sonder_runtime.platform import paths as sonder_paths
from sonder_runtime.platform.policy_roots import (
    PolicyRootError,
    parse_policy_root,
    try_parse_policy_root,
)
from sonder_runtime.platform.secret_presence import redact_presence
from sonder_runtime.platform.security_eval_config import (
    SecurityEvalConfig,
    security_eval_config_from_env,
)
from sonder_runtime.platform.artifact_transfer_config import (
    ArtifactTransferConfig,
    artifact_transfer_errors,
    private_store_path,
)
from sonder_runtime.platform.artifact_mobility_config import (
    ArtifactMobilityConfig,
    artifact_mobility_errors,
)
from sonder_runtime.platform.artifact_mobility_source_config import ArtifactMobilitySourceConfig
from sonder_runtime.platform.artifact_mobility_source_config import (
    artifact_mobility_source_errors,
)
from sonder_runtime.platform.app_control_config import AppControlConfig, app_control_errors
from sonder_runtime.platform.computer_use_config import ComputerUseConfig, computer_use_errors
from sonder_runtime.platform.health_alerts_config import HealthAlertsConfig, health_alerts_errors
from sonder_runtime.platform.control_state_rehearsal_config import (
    ControlStateRehearsalConfig,
    control_state_rehearsal_errors,
)
from sonder_runtime.platform.child_storage_config import (
    ChildStorageConfig, child_storage_errors, apply_child_storage_environment,
)
from sonder_runtime.platform.memory_replication_config import (
    MemoryReplicationConfig,
    MemoryReplicationPeerConfig,
    memory_replication_errors,
)
from sonder_runtime.platform.spanda_config import SpandaConfig, spanda_errors
from sonder_runtime.platform.claim_check_config import ClaimCheckConfig, claim_check_errors
from sonder_runtime.platform.playbooks_config import PlaybooksConfig, playbooks_errors
from sonder_runtime.platform.batch_jobs_config import BatchJobsConfig, batch_jobs_errors
from sonder_runtime.platform.gpu_admission_config import (
    GpuAdmissionConfig, apply_gpu_admission_environment, gpu_admission_errors,
)
from sonder_runtime.platform import unsafe_lab_policy
from sonder_runtime.platform.rpc_sharding_config import (
    RPC_PEERS_ENV,
    RpcShardingConfigError,
    rpc_peer_allowlist,
)
from sonder_runtime.platform.config_environment import (
    EnvironmentFileError,
    env_bool,
    env_bool_checked,
    env_int,
    parse_env_file as _parse_env_file,
)
PROFILES = ("workstation-local", "server-private")

_COMPUTE_WORKLOADS = frozenset({
    "build", "test", "index", "analysis", "fuzz", "embedding", "training",
    "render", "encode", "service", "container", "storage", "inference",
})
_COMPUTE_CAPABILITIES = frozenset({
    "cpu", "ram", "cuda", "ollama", "llamacpp", "docker", "podman", "kvm",
    "cmake", "msvc", "clang", "clangd", "clang-tidy", "sccache", "distcc",
    "pytest", "embeddings", "qlora", "ffmpeg", "blender", "storage", "database",
})

# Keys that must only ever arrive through the secrets environment file or
# process environment.  Their presence in TOML fails validation.
SECRET_ENV_KEYS = (
    "SONDER_MEMBERSHIP_CLIENT_CERT_FILE",
    "SONDER_MEMBERSHIP_CLIENT_KEY_FILE",
    "SONDER_API_KEY",
    "SONDER_ARTIFACT_TRANSFER_KEY",
    "SONDER_MEMORY_REPLICATION_KEY",
    "SONDER_MEMORY_REPLICATION_STATE_INTEGRITY_KEY",
    "SONDER_ARTIFACT_MOBILITY_PEER_KEY",
    "SONDER_AUTH_SECRET",
    "SONDER_BACKUP_KEY_FILE",
    "SONDER_LAUNCHER_HEALTH_TOKEN",
    "SONDER_LAUNCHER_TOKEN",
    "SONDER_LAUNCHER_KEY",
    "SONDER_CONTROL_STATE_REHEARSAL_API_KEY",
    "SONDER_HEALTH_ALERT_NTFY_URL",
)
_SECRET_TOML_KEYS = frozenset(
    {
        "api_key",
        "artifact_transfer_key",
        "artifact_mobility_peer_key",
        "memory_replication_key",
        "memory_replication_state_integrity_key",
        "membership_client_cert_file",
        "membership_client_key_file",
        "control_state_rehearsal_key",
        "health_alert_ntfy_url",
        "auth_secret",
        "backup_key",
        "backup_key_file",
        "secret",
        "token",
    }
)

MIN_API_KEY_LENGTH = 24

# Backups carry no encryption or key-based authentication. The environment
# variable is still scrubbed from child processes (``SECRET_ENV_KEYS``) but a
# non-empty value fails configuration instead of being silently ignored.
BACKUP_KEY_FILE_UNSUPPORTED = (
    "SONDER_BACKUP_KEY_FILE is not supported: backups are not encrypted or "
    "key-authenticated; unset it and protect the backup target with "
    "filesystem permissions or an encrypted volume"
)

# Auth modes that mint/verify account session tokens (as opposed to the plain
# API-key or local-open profiles).  These key an HMAC with the auth secret.
ACCOUNT_BEARING_AUTH_MODES = ("account", "both", "either")

# The historical public development secret.  admin_auth no longer falls back to
# it, but if an operator has pinned it explicitly we refuse to start any
# account-bearing mode with it (belt-and-suspenders with the >=32-char rule).
BUILTIN_DEV_AUTH_SECRET = "sonder-local-dev-secret"


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 11435
    auth_mode: str = "api-key"
    max_request_bytes: int = 1_048_576
    max_concurrent_requests: int = 4
    request_timeout_seconds: int = 300
    stream_idle_timeout_seconds: int = 60
    cors_origins: tuple[str, ...] = ()
    require_account: bool = False
    allow_registration: bool = False
    public_hosting: bool = False
    reasoning_audience: str = "developer"
    session_state_limit: int = 128
    session_state_owner_limit: int = 32
    # Zero selects the deterministic derived cap from HTTP capacity.
    owner_max_inflight: int = 0
    train_max_n: int = 500
    trusted_proxy_cidrs: tuple[str, ...] = ("127.0.0.1/32", "::1/128")
    # Explicit operator declaration that a TLS-terminating proxy fronts any
    # non-loopback exposure.  Loopback binding never needs it; non-loopback
    # binding is rejected without it.
    tls_terminated_by_proxy: bool = False
    # Public names (``host`` or ``host:port``) clients or a proxy may put in
    # the Host header besides loopback names.  Everything else is refused
    # with 421 before routing (DNS-rebinding defence).
    allowed_hosts: tuple[str, ...] = ()
    # Serve the Flutter web build at /app/ from the HTTP server.  Off by
    # default; ``web_app_dir`` must be absolute and empty selects
    # <state home>/web_app (written by scripts/build_web_app.py).
    web_app_enabled: bool = False
    web_app_dir: str = ""
    # Routed HTTP work (workbench/fleet/autopilot chat turns): how long the
    # request waits before answering with a work-run id, the wall-clock budget
    # after which the run may no longer change anything, and how many such
    # runs may execute at once.
    work_wait_seconds: int = 240
    work_budget_seconds: int = 1800
    work_max_running: int = 2
    # Live routed runs in total, parked-on-approval ones included.  0 means
    # max(8, work_max_running).
    work_max_live: int = 0
    # SSE keep-alive comment interval while a streamed chat turn generates.
    stream_heartbeat_seconds: int = 10
    # Load the default chat model as soon as the listener is bound so the first
    # chat never waits on a cold load (SONDER_PREWARM_ON_START).  Still gated by
    # the global prewarm switch and by GPU admission.
    prewarm_on_start: bool = True
    # Pre-build and register the A2A JSON-RPC handler once at HTTP startup
    # (SONDER_A2A_PREBUILD_HANDLER) instead of building lazily per request.
    # Off by default.  Does NOT disable POST /a2a or GET /.well-known/agent-card.json;
    # both routes remain admin-gated regardless of this setting.
    a2a_prebuild_handler: bool = False


@dataclass(frozen=True)
class StateConfig:
    home: str = ""
    workspace_roots: tuple[str, ...] = ()
    minimum_free_disk_bytes: int = 5_368_709_120
    sqlite_busy_timeout_ms: int = 5_000
    # Console work with no folder selected gets a dated folder in the default
    # workspace root instead of a question (SONDER_AUTO_WORKSPACE).
    auto_workspace: bool = True
    # The app-owned root for work started without a project; empty means
    # %USERPROFILE%\Sonder\workspaces or ~/Sonder/workspaces
    # (SONDER_DEFAULT_WORKSPACE_ROOT).  Managed console work grants it by design.
    default_workspace_root: str = ""


@dataclass(frozen=True)
class ContextConfig:
    """Explicit read-only roots for live instruction and skill discovery."""

    instruction_bundled_roots: tuple[str, ...] = ()
    instruction_global_roots: tuple[str, ...] = ()
    instruction_configured_roots: tuple[str, ...] = ()
    skill_bundled_roots: tuple[str, ...] = ()
    skill_global_roots: tuple[str, ...] = ()
    skill_configured_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class InferenceConfig:
    """Typed Sonder-Inference ([inference]) server configuration."""

    url: str = "http://127.0.0.1:11437"
    ready_file: str = ""
    allow_remote: bool = False
    api_key_file: str = ""
    private_workers: str = ""
    model: str = "default"
    embed_model: str = ""
    rerank_model: str = ""
    tier_models: str = ""
    max_inflight: int = 1
    startup_timeout_seconds: int = 60
    request_timeout_seconds: int = 300
    health_ttl_seconds: float = 5.0
    health_timeout_seconds: float = 5.0
    health_stale_seconds: float = 120.0
    ca_bundle: str = ""


@dataclass(frozen=True)
class OllamaConfig:
    url: str = "http://127.0.0.1:11437"
    allow_remote: bool = False
    workers: tuple[str, ...] = ()
    trusted_origins: tuple[str, ...] = ()
    worker_max_inflight: int = 1
    worker_queue_depth: int = 32
    worker_admission_timeout_ms: int = 1_000
    worker_failure_threshold: int = 3
    worker_cooldown_seconds: int = 30
    worker_capability_ttl_seconds: int = 300
    worker_probe_timeout_ms: int = 2_000
    startup_timeout_seconds: int = 60
    request_timeout_seconds: int = 300
    # Keep new static-pool settings after the legacy positional contract.
    worker_pool_max_workers: int = 16
    worker_capability_probe_parallelism: int = 4
    worker_capability_probe_batch_size: int = 32
    worker_status_page_size: int = 32
    ca_bundle: str = ""


def ignored_ollama_url(ollama_url: object, inference_url: object) -> str:
    """The ``[ollama].url`` an operator set that ``[inference].url`` overrides, or ``""``.

    ``[ollama].url`` (and ``OLLAMA_HOST``, which feeds it) is a retired alias:
    the runtime always dials ``[inference].url``.  Only a value someone set
    is worth the "ignored" warning.  The untouched default is no choice, and
    warning about it gave every user who pointed only
    ``SONDER_INFERENCE_BASE_URL`` elsewhere a startup notice for a setting
    they never made.
    """
    ollama = str(ollama_url or "")
    inference = str(inference_url or "")
    if not ollama or not inference or ollama == inference:
        return ""
    if ollama == OllamaConfig.url:
        return ""
    return ollama


@dataclass(frozen=True)
class MembershipEndpointPolicy:
    member_id: str = ""
    origin: str = ""
    tls_server_name: str = ""
    allowed_cidrs: tuple[str, ...] = ()

    def __repr__(self):
        return "MembershipEndpointPolicy(<private>)"


@dataclass(frozen=True)
class MembershipConfig:
    mode: str = "static"
    cluster_id: str = ""
    issuer_id: str = ""
    protocol_version: int = 0
    source_origin: str = ""
    source_tls_server_name: str = ""
    source_allowed_cidrs: tuple[str, ...] = ()
    trust_anchor_file: str = ""
    signature_public_key_file: str = ""
    refresh_interval_seconds: int = 0
    snapshot_max_advertisements: int = 0
    snapshot_max_bytes: int = 0
    local_fallback: bool | None = None
    member_policies: tuple[MembershipEndpointPolicy, ...] = ()

    def __repr__(self):
        return "MembershipConfig(<private>)"


def validate_membership_endpoint(policy: MembershipEndpointPolicy, *, source=False) -> None:
    if type(policy) is not MembershipEndpointPolicy:
        raise ValueError("exact membership endpoint policy required")
    _membership_identity(policy.member_id)
    if (type(policy.origin) is not str or len(policy.origin) > 2048 or not re.fullmatch(
            r"https://(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+):[0-9]{1,5}", policy.origin)):
        raise ValueError("membership endpoint must be an exact HTTPS origin")
    origin = _canonical_ollama_origin(policy.origin)
    if origin != policy.origin or not 1 <= urlsplit(origin).port <= 65535:
        raise ValueError("membership endpoint origin must be canonical")
    host = urlsplit(origin).hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(host) > 253 or all(label.isdigit() for label in labels)
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
            raise ValueError("membership endpoint hostname is invalid")
    if type(policy.tls_server_name) is not str or policy.tls_server_name != host:
        raise ValueError("membership TLS SAN must exactly match the configured host")
    if not source and _is_loopback_host(host):
        raise ValueError("loopback endpoints belong to the static-local lane")
    if type(policy.allowed_cidrs) is not tuple or not 1 <= len(policy.allowed_cidrs) <= 32:
        raise ValueError("membership connection CIDRs must be explicitly bounded")
    for value in policy.allowed_cidrs:
        if type(value) is not str or ipaddress.ip_network(value, strict=True).prefixlen == 0:
            raise ValueError("invalid membership connection CIDR")


def _membership_identity(value):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise ValueError("membership identity must be an exact bounded ASCII identifier")


def validate_membership_config(config, secrets, *, allow_remote=True) -> None:
    """Pure external-policy validation; error text never contains private input."""
    if type(config) is not MembershipConfig or type(secrets) is not Secrets or type(config.mode) is not str:
        raise ValueError("exact membership configuration required")
    if config.mode == "static":
        return
    try:
        if config.mode != "external" or allow_remote is not True:
            raise ValueError
        _membership_identity(config.cluster_id)
        _membership_identity(config.issuer_id)
        if type(config.protocol_version) is not int or config.protocol_version != 1:
            raise ValueError
        for value, maximum in ((config.refresh_interval_seconds, 86400),
                               (config.snapshot_max_advertisements, 4096),
                               (config.snapshot_max_bytes, 1048576)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError
        if type(config.local_fallback) is not bool:
            raise ValueError
        for path in (config.trust_anchor_file, config.signature_public_key_file,
                     secrets.membership_client_cert_file, secrets.membership_client_key_file):
            if (type(path) is not str or not path.strip() or len(path) > 4096 or "\x00" in path
                    or not Path(path).is_absolute() or path.startswith(("\\\\", "//"))
                    or ".." in Path(path).parts
                    or (os.name == "nt" and ":" in str(Path(path).relative_to(Path(path).anchor)))):
                raise ValueError
        validate_membership_endpoint(MembershipEndpointPolicy("source", config.source_origin,
            config.source_tls_server_name, config.source_allowed_cidrs), source=True)
        if type(config.member_policies) is not tuple or not 1 <= len(config.member_policies) <= config.snapshot_max_advertisements:
            raise ValueError
        identities, origins = set(), set()
        for policy in config.member_policies:
            validate_membership_endpoint(policy)
            if policy.member_id in identities or policy.origin in origins:
                raise ValueError
            identities.add(policy.member_id)
            origins.add(policy.origin)
    except (ValueError, TypeError):
        raise ValueError("external membership requires exact bounded identity, HTTPS, credential and endpoint policy") from None


@dataclass(frozen=True)
class ComputeNodeConfig:
    node_id: str = ""
    origin: str = ""
    workloads: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    workspace_mappings: tuple[str, ...] = ()
    preference_weight: float = 0.0

@dataclass(frozen=True)
class ComputeJobConfig:
    job_id: str = ""
    workload: str = ""
    program: str = ""
    fixed_args: tuple[str, ...] = ()
    argument_policy: str = "none"
    environment_allowlist: tuple[str, ...] = ()
    workspace_mappings: tuple[str, ...] = ()
    allowed_flags: tuple[str, ...] = ()
    allowed_bounded_options: tuple[str, ...] = ()
    allowed_relative_path_options: tuple[str, ...] = ()
    memory_limit_bytes: int | None = None
    artifact_paths: tuple[str, ...] = ()
    memory_reservation_bytes: int | None = None


@dataclass(frozen=True)
class ComputeConfig:
    worker_host_id: str = "local"
    worker_memory_budget_bytes: int | None = None
    worker_max_jobs: int = 1
    worker_reservation_seconds: int = 30
    max_input_staging_bytes: int = 8 * 1024 * 1024 * 1024
    max_input_spool_bytes: int = 32 * 1024 * 1024 * 1024
    max_artifact_spool_bytes: int = 32 * 1024 * 1024 * 1024
    max_artifact_spool_jobs: int = 1024
    artifact_retention_seconds: int = 14 * 86400
    min_disk_headroom_bytes: int = 512 * 1024 * 1024
    allow_remote: bool = False
    node_id: str = "local"
    snapshot_ttl_seconds: int = 30
    probe_timeout_ms: int = 2_000
    nodes: tuple[ComputeNodeConfig, ...] = ()
    jobs: tuple[ComputeJobConfig, ...] = ()


@dataclass(frozen=True)
class DeploymentConfig:
    profile: str = "single-host"
    preferred_primary: str = ""
    automatic_takeover: bool = False
    automatic_failback: bool = False


@dataclass(frozen=True)
class FeaturesConfig:
    cloud: bool = False
    web: bool = False
    live_reload: bool = False
    source_modification: bool = True
    host_control: bool = False
    training: bool = True
    npu: bool = True
    expose_reasoning: bool = False
    allow_private_cot: bool = False
    location_consent: bool = False
    semantic_tier_routing: bool = False
    # Lane-native context_compact/context_recall tools (model-directed
    # compaction). Off: neither tool is granted to or advertised in a lane.
    model_directed_compaction: bool = False


@dataclass(frozen=True)
class CapacityConfig:
    model_generations: int = 1
    http_requests: int = 4
    tool_processes: int = 2
    fleet_workers: int = 2
    autopilot_runs: int = 1
    training_jobs: int = 1
    queue_depth: int = 32
    # One operation's durable delegation reservation, configured by the
    # host. Each child must fit both its role preset and these root ceilings.
    delegation_max_children: int = 8
    delegation_max_depth: int = 2
    delegation_max_concurrency: int = 2
    delegation_max_steps: int = 96
    delegation_max_output_tokens: int = 24_000
    delegation_max_wall_seconds: int = 2_400


@dataclass(frozen=True)
class ObservabilityConfig:
    log_format: str = "json"
    log_level: str = "INFO"
    metrics_enabled: bool = True
    metrics_path: str = "/metrics"
    audit_retention_days: int = 90
    # Observatory live producer (docs/architecture/observatory-telemetry.md).
    # Export is content-free and admin-gated; ``live_export_origins`` is the
    # route-scoped browser allowlist for the three telemetry GET routes only,
    # so granting Observatory never widens the global admin CORS list.
    live_export: bool = True
    live_export_buffer: int = 4096
    live_export_max_subscribers: int = 8
    live_export_origins: tuple[str, ...] = ()


@dataclass(frozen=True)
class BackupConfig:
    enabled: bool = True
    target: str = ""
    retention_daily: int = 7
    retention_weekly: int = 4
    retention_monthly: int = 6


@dataclass(frozen=True)
class Secrets:
    """Secret material, loaded separately so it can never be dumped."""

    api_key: str = field(default="", repr=False)
    auth_secret: str = field(default="", repr=False)
    # Reserved positional slot only: no loader populates it and no backup code
    # reads it (SONDER_BACKUP_KEY_FILE is refused by the loader). It stays so
    # positional ``Secrets(api_key, auth_secret, ...)`` callers keep binding
    # later fields correctly.
    backup_key_file: str = field(default="", repr=False)
    artifact_transfer_key: str = field(default="", repr=False)
    memory_replication_key: str = field(default="", repr=False)
    memory_replication_state_integrity_key: str = field(default="", repr=False)
    artifact_mobility_peer_key: str = field(default="", repr=False)
    membership_client_cert_file: str = field(default="", repr=False)
    membership_client_key_file: str = field(default="", repr=False)
    control_state_rehearsal_key: str = field(default="", repr=False)
    health_alert_ntfy_url: str = field(default="", repr=False)

    def as_redacted_dict(self) -> dict:
        return {
            "membership_client_cert_file": redact_presence(self.membership_client_cert_file),
            "membership_client_key_file": redact_presence(self.membership_client_key_file),
            "api_key": redact_presence(self.api_key),
            "artifact_transfer_key": redact_presence(self.artifact_transfer_key),
            "memory_replication_key": redact_presence(self.memory_replication_key),
            "memory_replication_state_integrity_key": redact_presence(
                self.memory_replication_state_integrity_key
            ),
            "artifact_mobility_peer_key": redact_presence(
                self.artifact_mobility_peer_key
            ),
            "control_state_rehearsal_key": redact_presence(
                self.control_state_rehearsal_key
            ),
            "health_alert_ntfy_url": redact_presence(self.health_alert_ntfy_url),
            "auth_secret": redact_presence(self.auth_secret),
            "backup_key_file": redact_presence(self.backup_key_file),
        }


# --- C++ build tools (bootstrap/build_tools.py) ---------------------------------
#
# The SONDER_BUILD_* keys. Everything here is operator configuration: a model
# never reaches any of it. Unset keys keep the conservative defaults; a
# malformed value is a configuration error, never a silent widening.
BUILD_NETWORK_MODES = ("enforce", "default", "advisory")
# The only world a build fix runs in. ``container`` is refused, never mapped
# to the host: no container build path exists for the fix loop's CMake jobs.
BUILD_FIX_WORLDS = ("host",)
BUILD_MAX_TIMEOUT_CAP_SECONDS = 86_400
BUILD_DEFAULT_MAX_TIMEOUT_SECONDS = 7_200
BUILD_DEFAULT_FIX_MODEL_ROUTE = "codegen"
_BUILD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_().]{0,127}$")
_BUILD_TARGET_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,128}$")
_BUILD_ROUTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_BUILD_MAX_NAMES = 64


@dataclass(frozen=True)
class BuildToolsConfig:
    """Operator settings for build_model/build_job/build_fix (SONDER_BUILD_*)."""

    # SONDER_BUILD_PROFILES: path of the operator profile file (0600 on POSIX).
    profiles_file: str = ""
    # SONDER_BUILD_ENV_PASSTHROUGH: extra variable names a job may inherit;
    # the adapter's denylist (proxies, symbol servers, secrets) still applies.
    env_passthrough: tuple[str, ...] = ()
    # SONDER_BUILD_NETWORK: enforce | default | advisory.
    network: str = "default"
    # SONDER_BUILD_MAX_TIMEOUT_SECONDS: operator cap on a job's deadline.
    max_timeout_seconds: int = BUILD_DEFAULT_MAX_TIMEOUT_SECONDS
    # SONDER_BUILD_UTILITY_TARGETS: utility/custom targets the operator allows.
    utility_targets: tuple[str, ...] = ()
    # SONDER_BUILD_USER_PRESETS: read CMakeUserPresets.json (default on).
    user_presets: bool = True
    # SONDER_BUILD_CLANGD_CONFIG: let clangd read a project .clangd (default off).
    clangd_config: bool = False
    # SONDER_BUILD_FIX_MODEL_ROUTE: the model route build_fix proposes with.
    fix_model_route: str = BUILD_DEFAULT_FIX_MODEL_ROUTE
    # SONDER_BUILD_FIX_PROPOSE_ONLY_OK: allow build_fix apply=false.
    fix_propose_only_ok: bool = False


def _build_names(raw: str, key: str, pattern: re.Pattern, errors: list[str]) -> tuple[str, ...]:
    names: list[str] = []
    for part in raw.replace(";", ",").split(","):
        name = part.strip()
        if not name:
            continue
        if not pattern.fullmatch(name):
            errors.append(f"{key} entry {name[:40]!r} is not a valid name")
            continue
        if name not in names:
            names.append(name)
    if len(names) > _BUILD_MAX_NAMES:
        errors.append(f"{key} lists more than {_BUILD_MAX_NAMES} names")
        names = names[:_BUILD_MAX_NAMES]
    return tuple(names)


def build_tools_config_from_env(env, errors: list[str] | None = None) -> BuildToolsConfig:
    """Parse the SONDER_BUILD_* keys of ``env``; problems go to ``errors``.

    A bad value keeps the default for that key (which is always the narrower
    choice) and is reported, so a typo never widens what a build may do.
    """
    problems = errors if errors is not None else []
    config = BuildToolsConfig()
    text = {key: str(value) for key, value in dict(env or {}).items()
            if isinstance(key, str) and key.startswith("SONDER_BUILD_")}
    profiles = text.get("SONDER_BUILD_PROFILES", "").strip()
    if profiles:
        if "\x00" in profiles or len(profiles) > 4096:
            problems.append("SONDER_BUILD_PROFILES is not a usable path")
        else:
            config = replace(config, profiles_file=profiles)
    passthrough = text.get("SONDER_BUILD_ENV_PASSTHROUGH", "")
    if passthrough.strip():
        config = replace(config, env_passthrough=_build_names(
            passthrough, "SONDER_BUILD_ENV_PASSTHROUGH", _BUILD_NAME_RE, problems))
    network = text.get("SONDER_BUILD_NETWORK", "").strip().lower()
    if network:
        if network in BUILD_NETWORK_MODES:
            config = replace(config, network=network)
        else:
            problems.append("SONDER_BUILD_NETWORK must be one of %s" % ", ".join(BUILD_NETWORK_MODES))
    timeout = text.get("SONDER_BUILD_MAX_TIMEOUT_SECONDS", "").strip()
    if timeout:
        try:
            value = int(timeout)
        except ValueError:
            problems.append("SONDER_BUILD_MAX_TIMEOUT_SECONDS is not an integer")
        else:
            if 30 <= value <= BUILD_MAX_TIMEOUT_CAP_SECONDS:
                config = replace(config, max_timeout_seconds=value)
            else:
                problems.append("SONDER_BUILD_MAX_TIMEOUT_SECONDS must be within 30..%d"
                                % BUILD_MAX_TIMEOUT_CAP_SECONDS)
    world = text.get("SONDER_BUILD_FIX_WORLD", "").strip().lower()
    if world == "container":
        # Refused, not narrowed: a fix asked to run in a container must never
        # run on the host instead.
        problems.append("SONDER_BUILD_FIX_WORLD=container is not supported; build jobs and "
                        "fixes run only in the host world (unset it or set host)")
    elif world and world not in BUILD_FIX_WORLDS:
        problems.append("SONDER_BUILD_FIX_WORLD must be host")
    utility = text.get("SONDER_BUILD_UTILITY_TARGETS", "")
    if utility.strip():
        config = replace(config, utility_targets=_build_names(
            utility, "SONDER_BUILD_UTILITY_TARGETS", _BUILD_TARGET_RE, problems))
    if "SONDER_BUILD_USER_PRESETS" in text and text["SONDER_BUILD_USER_PRESETS"].strip():
        config = replace(config, user_presets=env_bool(text["SONDER_BUILD_USER_PRESETS"]))
    if "SONDER_BUILD_CLANGD_CONFIG" in text and text["SONDER_BUILD_CLANGD_CONFIG"].strip():
        config = replace(config, clangd_config=env_bool(text["SONDER_BUILD_CLANGD_CONFIG"]))
    route = text.get("SONDER_BUILD_FIX_MODEL_ROUTE", "").strip()
    if route:
        if _BUILD_ROUTE_RE.fullmatch(route):
            config = replace(config, fix_model_route=route)
        else:
            problems.append("SONDER_BUILD_FIX_MODEL_ROUTE is not a valid route name")
    if text.get("SONDER_BUILD_FIX_PROPOSE_ONLY_OK", "").strip():
        config = replace(config, fix_propose_only_ok=env_bool(
            text["SONDER_BUILD_FIX_PROPOSE_ONLY_OK"]))
    return config


@dataclass(frozen=True)
class SonderConfig:
    schema_version: int = 1
    profile: str = "workstation-local"
    server: ServerConfig = field(default_factory=ServerConfig)
    state: StateConfig = field(default_factory=StateConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    inference: InferenceConfig = field(default_factory=InferenceConfig)
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    compute: ComputeConfig = field(default_factory=ComputeConfig)
    deployment: DeploymentConfig = field(default_factory=DeploymentConfig)
    features: FeaturesConfig = field(default_factory=FeaturesConfig)
    capacity: CapacityConfig = field(default_factory=CapacityConfig)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    secrets: Secrets = field(default_factory=Secrets)
    # Provenance for diagnostics: which layers actually contributed.
    sources: tuple[str, ...] = ()
    private_source_paths: tuple[str, ...] = field(default=(), repr=False)
    artifact_transfer: ArtifactTransferConfig = field(default_factory=ArtifactTransferConfig)
    memory_replication: MemoryReplicationConfig = field(
        default_factory=MemoryReplicationConfig
    )
    artifact_mobility_source: ArtifactMobilitySourceConfig = field(
        default_factory=ArtifactMobilitySourceConfig
    )
    artifact_mobility: ArtifactMobilityConfig = field(
        default_factory=ArtifactMobilityConfig
    )
    child_storage: ChildStorageConfig = field(default_factory=ChildStorageConfig)
    app_control: AppControlConfig = field(default_factory=AppControlConfig)
    computer_use: ComputerUseConfig = field(default_factory=ComputerUseConfig)
    health_alerts: HealthAlertsConfig = field(default_factory=HealthAlertsConfig)
    membership: MembershipConfig = field(default_factory=MembershipConfig)
    control_state_rehearsal: ControlStateRehearsalConfig = field(
        default_factory=ControlStateRehearsalConfig
    )
    spanda: SpandaConfig = field(default_factory=SpandaConfig)
    playbooks: PlaybooksConfig = field(default_factory=PlaybooksConfig)
    batch_jobs: BatchJobsConfig = field(default_factory=BatchJobsConfig)
    claim_check: ClaimCheckConfig = field(default_factory=ClaimCheckConfig)
    build_tools: BuildToolsConfig = field(default_factory=BuildToolsConfig)
    security_eval: SecurityEvalConfig = field(default_factory=SecurityEvalConfig)
    gpu_admission: GpuAdmissionConfig = field(default_factory=GpuAdmissionConfig)

    def as_redacted_dict(self) -> dict:
        out: dict = {
            "membership": {"mode": self.membership.mode,
                           "configured_member_count": len(self.membership.member_policies)},
            "schema_version": self.schema_version,
            "profile": self.profile,
            "sources": list(self.sources),
        }
        for section in (
            "server",
            "deployment",
            "artifact_transfer",
            "artifact_mobility_source",
            "artifact_mobility",
            "control_state_rehearsal",
            "state",
            "inference",
            "ollama",
            "features",
            "capacity",
            "observability",
            "backup",
            "spanda",
            "playbooks",
            "batch_jobs",
            "gpu_admission",
            "claim_check",
        ):
            value = getattr(self, section)
            out[section] = {
                f.name: (
                    list(v) if isinstance(v := getattr(value, f.name), tuple) else v
                )
                for f in fields(value)
            }
        # These values identify private disk boundaries and a fixed remote peer.
        # Public diagnostics need only show whether an operator configured them;
        # retaining their text would disclose local layout or peer information.
        out["inference"]["api_key_file"] = redact_presence(
            self.inference.api_key_file
        )
        out["inference"]["private_workers"] = redact_presence(
            self.inference.private_workers
        )
        out["artifact_mobility_source"]["store_dir"] = redact_presence(
            self.artifact_mobility_source.store_dir
        )
        for name in (
            "destination_origin",
            "destination_tls_certificate_sha256",
            "expected_recipient_attestation_sha256",
            "destination_credential_id",
        ):
            out["artifact_mobility"][name] = redact_presence(
                getattr(self.artifact_mobility, name)
            )
        out["control_state_rehearsal"]["origin"] = redact_presence(
            self.control_state_rehearsal.origin
        )
        out["compute"] = {
            "worker_host_id": self.compute.worker_host_id,
            "worker_memory_budget_bytes": self.compute.worker_memory_budget_bytes,
            "worker_max_jobs": self.compute.worker_max_jobs,
            "worker_reservation_seconds": self.compute.worker_reservation_seconds,
            "max_input_staging_bytes": self.compute.max_input_staging_bytes,
            "max_input_spool_bytes": self.compute.max_input_spool_bytes,
            "max_artifact_spool_bytes": self.compute.max_artifact_spool_bytes,
            "max_artifact_spool_jobs": self.compute.max_artifact_spool_jobs,
            "artifact_retention_seconds": self.compute.artifact_retention_seconds,
            "min_disk_headroom_bytes": self.compute.min_disk_headroom_bytes,
            "allow_remote": self.compute.allow_remote,
            "node_id": self.compute.node_id,
            "snapshot_ttl_seconds": self.compute.snapshot_ttl_seconds,
            "probe_timeout_ms": self.compute.probe_timeout_ms,
            "nodes": [
                {
                    "id": node.node_id,
                    "origin": node.origin,
                    "workloads": list(node.workloads),
                    "capabilities": list(node.capabilities),
                    "workspace_mappings": list(node.workspace_mappings),
                    "preference_weight": node.preference_weight,
                }
                for node in self.compute.nodes
            ],
            "jobs": [
                {
                    "id": job.job_id,
                    "workload": job.workload,
                    "program": job.program,
                    "fixed_args": list(job.fixed_args),
                    "argument_policy": job.argument_policy,
                    "environment_allowlist": list(job.environment_allowlist),
                    "workspace_mappings": list(job.workspace_mappings),
                    "allowed_flags": list(job.allowed_flags),
                    "allowed_bounded_options": list(job.allowed_bounded_options),
                    "allowed_relative_path_options": list(
                        job.allowed_relative_path_options
                    ),
                    "memory_limit_bytes": job.memory_limit_bytes,
                    "memory_reservation_bytes": job.memory_reservation_bytes,
                    "artifact_paths": list(job.artifact_paths),
                }
                for job in self.compute.jobs
            ],
        }
        out['app_control'] = {
            item.name: ('<configured>' if self.app_control.catalog_file else '<unset>')
            if item.name == 'catalog_file' else getattr(self.app_control, item.name)
            for item in fields(self.app_control)
        }
        out["secrets"] = self.secrets.as_redacted_dict()
        out["context"] = {
            item.name: list(getattr(self.context, item.name))
            for item in fields(self.context)
        }
        out["memory_replication"] = {
            "enabled": self.memory_replication.enabled,
            "local_node_id": self.memory_replication.local_node_id,
            "project_scope": self.memory_replication.project_scope,
            "receiver_enabled": self.memory_replication.receiver_enabled,
            "accepted_source_ids": list(self.memory_replication.accepted_source_ids),
            "peers": [
                {
                    "node_id": peer.node_id,
                    "project_scope": peer.project_scope,
                    "origin": "[configured]" if peer.origin else "[unset]",
                }
                for peer in self.memory_replication.peers
            ],
            "request_timeout_seconds": self.memory_replication.request_timeout_seconds,
            "max_request_bytes": self.memory_replication.max_request_bytes,
            "max_response_bytes": self.memory_replication.max_response_bytes,
            "max_batch_records": self.memory_replication.max_batch_records,
        }
        out['computer_use'] = {
            item.name: getattr(self.computer_use, item.name)
            for item in fields(self.computer_use)
        }
        out['health_alerts'] = {
            item.name: getattr(self.health_alerts, item.name)
            for item in fields(self.health_alerts)
        }
        out['child_storage'] = {
            item.name: ('<configured>' if self.child_storage.binding_file else '<unset>')
            if item.name == 'binding_file' else getattr(self.child_storage, item.name)
            for item in fields(self.child_storage)
        }
        return out


class ConfigError(ValueError):
    """All validation problems for one load attempt, reported together."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__(
            "invalid configuration:\n" + "\n".join(f"  - {e}" for e in errors)
        )
        self.errors = tuple(errors)


def _is_exact_string(value: object) -> bool:
    return type(value) is str


def _has_minimum_api_key(value: object) -> bool:
    return _is_exact_string(value) and len(value) >= MIN_API_KEY_LENGTH


_ALLOWED_HOST_NAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


def _valid_allowed_host(entry: object) -> bool:
    """``name``, ``name:port``, ``ip:port`` or ``[v6]:port`` (case-insensitive).

    Mirrors ``interfaces.http.host_policy.normalize_allowed_host``, the source
    of truth (platform may not import interfaces, so the rules are repeated):
    ASCII-only, no IPv6 zone id, ASCII-digit ports in 1..65535. Never raises.
    """
    if not _is_exact_string(entry):
        return False
    entry = entry.strip(" 	")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entry):
        return False
    if not entry or len(entry) > 1024:
        return False
    port = ""
    if entry.startswith("["):
        end = entry.find("]")
        if end < 0:
            return False
        name = entry[1:end]
        rest = entry[end + 1:]
        if rest:
            if not rest.startswith(":"):
                return False
            port = rest[1:]
        if "%" in name:
            return False
        try:
            if ipaddress.ip_address(name).version != 6:
                return False
        except ValueError:
            return False
    else:
        if entry.count(":") > 1 or not entry.isascii():
            return False
        name, sep, port = entry.partition(":")
        if sep and not port:
            return False
        name = name.strip().lower()
        if name.endswith(".") and not name.endswith(".."):
            name = name[:-1]
        try:
            ipaddress.ip_address(name)
        except ValueError:
            if not name or len(name) > 253 or not _ALLOWED_HOST_NAME.fullmatch(name):
                return False
    if port and (not (port.isascii() and port.isdigit()) or len(port) > 5 or not 1 <= int(port) <= 65535):
        return False
    return True


def _is_loopback_host(host: object) -> bool:
    if not _is_exact_string(host):
        return False
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _canonical_client_host(host: object) -> str:
    """The host an Ollama client actually dials for ``host``.

    Bind-style spellings are dialled on loopback: ``localhost``/``0.0.0.0``
    become ``127.0.0.1`` and ``::`` becomes ``::1``. Only for client URLs --
    a listener bound to ``0.0.0.0`` is not loopback.
    """
    text = str(host or "").casefold().rstrip(".")
    if text in ("localhost", "0.0.0.0"):
        return "127.0.0.1"
    if text == "::":
        return "::1"
    return text


def _redact_url_userinfo(value: object) -> str:
    """Return ``value`` as text with everything up to its last ``@`` replaced by ``***``.

    These values are meant to be bare origins, so an ``@`` anywhere after the
    scheme is treated as the end of userinfo. That over-redacts a path holding
    ``@``, but it also covers a password with an unencoded ``/``, ``?`` or ``#``,
    which a parse that stops the authority at those characters would echo.
    """
    text = str(value)
    start = text.find("//") + 2 if "//" in text else 0
    at = text.rfind("@", start)
    if at == -1:
        return text
    return text[:start] + "***" + text[at:]


def _canonical_ollama_origin(value: object) -> str | None:
    """Return a comparison identity for one syntactically valid Ollama origin."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.casefold()
    host = _canonical_client_host(parts.hostname)
    if (
        scheme not in ("http", "https")
        or not host
        or port is None
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        return None
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    rendered_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{rendered_host}:{port}"


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a secrets environment file with the historical error contract."""
    try:
        return _parse_env_file(path)
    except EnvironmentFileError as exc:
        if exc.field_code == "artifact_mobility_peer_key":
            raise ConfigError(
                ["[artifact_mobility].peer_key malformed secrets input"]
            ) from None
        raise ConfigError([str(exc)]) from None


def _canonical_private_path(value: str) -> Path | None:
    """Resolve an already validated private path without surfacing its text."""
    parsed = sonder_paths.try_parse_local_root(value, expand_user=True)
    if parsed is None:
        return None
    try:
        resolved = parsed.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return sonder_paths.try_parse_local_root(str(resolved), expand_user=False)


def _paths_overlap(first: Path, second: Path) -> bool:
    """Return whether two canonical paths are equal or ancestor/descendant."""
    first_text = os.path.normcase(str(first))
    second_text = os.path.normcase(str(second))
    try:
        common = os.path.commonpath((first_text, second_text))
    except ValueError:
        return False
    return common == first_text or common == second_text


def _artifact_mobility_storage_errors(config: SonderConfig) -> list[str]:
    """Keep the source-only spool outside every configured writable boundary."""
    source = config.artifact_mobility_source
    if not source.enabled or not isinstance(source.store_dir, str):
        return []
    source_path = _canonical_private_path(source.store_dir)
    if source_path is None:
        return ["[artifact_mobility_source].store_dir invalid"]

    errors: list[str] = []
    writable_roots = (config.state.home, *config.state.workspace_roots)
    for index, root in enumerate(writable_roots):
        if not isinstance(root, str):
            continue
        # A refused workspace root is reported by _validate; never resolve it.
        if index > 0 and try_parse_policy_root(root, expand_user=False) is None:
            continue
        root_path = _canonical_private_path(root)
        if root_path is not None and _paths_overlap(source_path, root_path):
            errors.append(
                "[artifact_mobility_source].store_dir overlaps configured writable root"
            )
            break

    receiver_source = (
        config.artifact_transfer.store_dir
        if isinstance(config.artifact_transfer.store_dir, str)
        and config.artifact_transfer.store_dir.strip()
        else config.state.home
    )
    if (
        isinstance(receiver_source, str)
        and receiver_source.strip()
        and sonder_paths.try_parse_local_root(receiver_source, expand_user=True) is None
    ):
        receiver_path = None
    else:
        try:
            receiver_raw = str(private_store_path(config))
        except (OSError, RuntimeError, ValueError):
            receiver_path = None
        else:
            receiver_path = _canonical_private_path(receiver_raw)
    if receiver_path is not None and _paths_overlap(source_path, receiver_path):
        errors.append(
            "[artifact_mobility_source].store_dir overlaps artifact transfer store"
        )
    return errors


def _walk_toml_for_secrets(data, path: str, errors: list[str]) -> None:
    if isinstance(data, dict):
        for key, value in data.items():
            where = f"{path}.{key}" if path else key
            if key.lower() in _SECRET_TOML_KEYS:
                errors.append(
                    f"secret value {where!r} may not appear in TOML; "
                    "use the secrets environment file"
                )
            _walk_toml_for_secrets(value, where, errors)


_SECTION_TYPES = {
    "membership": MembershipConfig,
    "server": ServerConfig,
    "deployment": DeploymentConfig,
    "artifact_transfer": ArtifactTransferConfig,
    "artifact_mobility_source": ArtifactMobilitySourceConfig,
    "artifact_mobility": ArtifactMobilityConfig,
    "child_storage": ChildStorageConfig,
    "app_control": AppControlConfig,
    "computer_use": ComputerUseConfig,
    "health_alerts": HealthAlertsConfig,
    "control_state_rehearsal": ControlStateRehearsalConfig,
    "state": StateConfig,
    "context": ContextConfig,
    "inference": InferenceConfig,
    "ollama": OllamaConfig,
    "features": FeaturesConfig,
    "capacity": CapacityConfig,
    "observability": ObservabilityConfig,
    "backup": BackupConfig,
    "spanda": SpandaConfig,
    "playbooks": PlaybooksConfig,
    "batch_jobs": BatchJobsConfig,
    "gpu_admission": GpuAdmissionConfig,
    "claim_check": ClaimCheckConfig,
}


def _suggest_name(name: str, candidates) -> str:
    if len(name) > 128:
        return ""
    pool = sorted(set(candidates))
    if not pool or len(pool) > 256:
        return ""
    matches = difflib.get_close_matches(name, pool, n=3, cutoff=0.6)
    if not matches:
        return ""
    return f" (did you mean: {', '.join(matches)}?)"


def _apply_section(current, section_name: str, raw: dict, errors: list[str]):
    cls = _SECTION_TYPES[section_name]
    known = {f.name: f for f in fields(cls)}
    updates = {}
    for key, value in raw.items():
        if key in _SECRET_TOML_KEYS:
            continue  # already reported by the secrets walk
        if key not in known:
            errors.append(
                f"unknown key [{section_name}].{key}{_suggest_name(key, known)}"
            )
            continue
        expected = type(getattr(current, key))
        if section_name == "membership" and key == "member_policies":
            try:
                if type(value) is not list or len(value) > 4096:
                    raise ValueError
                policies = []
                for row in value:
                    if type(row) is not dict or set(row) != {"member_id", "origin", "tls_server_name", "allowed_cidrs"}:
                        raise ValueError
                    if type(row["allowed_cidrs"]) is not list or len(row["allowed_cidrs"]) > 32:
                        raise ValueError
                    policies.append(MembershipEndpointPolicy(**(row | {"allowed_cidrs": tuple(row["allowed_cidrs"])})))
                updates[key] = tuple(policies)
            except (ValueError, TypeError):
                errors.append("[membership].member_policies must be bounded exact endpoint tables")
        elif section_name == "membership" and key == "local_fallback":
            if type(value) is not bool:
                errors.append("[membership].local_fallback must be an explicit boolean")
            else:
                updates[key] = value
        elif expected is tuple:
            if not isinstance(value, list) or not all(
                isinstance(v, str) for v in value
            ):
                errors.append(f"[{section_name}].{key} must be a list of strings")
                continue
            updates[key] = tuple(value)
        elif expected is bool:
            if not isinstance(value, bool):
                errors.append(f"[{section_name}].{key} must be a boolean")
                continue
            updates[key] = value
        elif expected is int:
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"[{section_name}].{key} must be an integer")
                continue
            updates[key] = value
        elif expected is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"[{section_name}].{key} must be a number")
                continue
            updates[key] = float(value)
        else:
            if not isinstance(value, str):
                errors.append(f"[{section_name}].{key} must be a string")
                continue
            updates[key] = value
    return replace(current, **updates) if updates else current


def _apply_memory_replication_section(
    current: MemoryReplicationConfig,
    raw: dict,
    errors: list[str],
) -> MemoryReplicationConfig:
    """Parse the static trusted-peer section; never import topology from env."""
    known = {
        "enabled", "local_node_id", "project_scope", "receiver_enabled",
        "accepted_source_ids", "peers", "request_timeout_seconds",
        "max_request_bytes", "max_response_bytes", "max_batch_records",
    }
    for key in raw:
        if key in _SECRET_TOML_KEYS:
            continue  # The recursive secret walk already recorded the refusal.
        if key not in known:
            errors.append(
                f"unknown key [memory_replication].{key}{_suggest_name(key, known)}"
            )

    updates: dict[str, object] = {}
    for key in ("enabled", "receiver_enabled"):
        if key not in raw:
            continue
        if type(raw[key]) is not bool:
            errors.append(f"[memory_replication].{key} must be a boolean")
            continue
        updates[key] = raw[key]
    for key in ("local_node_id", "project_scope"):
        if key not in raw:
            continue
        if not isinstance(raw[key], str):
            errors.append(f"[memory_replication].{key} must be a string")
            continue
        updates[key] = raw[key]
    for key in (
        "request_timeout_seconds", "max_request_bytes", "max_response_bytes",
        "max_batch_records",
    ):
        if key not in raw:
            continue
        if type(raw[key]) is not int:
            errors.append(f"[memory_replication].{key} must be an integer")
            continue
        updates[key] = raw[key]

    if "accepted_source_ids" in raw:
        value = raw["accepted_source_ids"]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            errors.append(
                "[memory_replication].accepted_source_ids must be a list of strings"
            )
        else:
            updates["accepted_source_ids"] = tuple(value)

    if "peers" in raw:
        value = raw["peers"]
        peers: list[MemoryReplicationPeerConfig] = []
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            errors.append("[memory_replication].peers must be an array of tables")
        else:
            peer_keys = ("node_id", "project_scope", "origin")
            for index, item in enumerate(value):
                where = f"[memory_replication].peers[{index}]"
                for key in item:
                    if key not in peer_keys:
                        errors.append(
                            f"unknown key {where}.{key}{_suggest_name(key, peer_keys)}"
                        )
                fields: dict[str, str] = {}
                for key in peer_keys:
                    field_value = item.get(key, "")
                    if not isinstance(field_value, str):
                        errors.append(f"{where}.{key} must be a string")
                        field_value = ""
                    fields[key] = field_value
                peers.append(MemoryReplicationPeerConfig(**fields))
            updates["peers"] = tuple(peers)
    return replace(current, **updates) if updates else current


def _string_list(
    raw: dict,
    key: str,
    where: str,
    errors: list[str],
) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        errors.append(f"{where}.{key} must be a list of strings")
        return ()
    return tuple(value)


def _apply_compute_section(
    current: ComputeConfig,
    raw: dict,
    errors: list[str],
) -> ComputeConfig:
    known = {
        "allow_remote", "node_id", "snapshot_ttl_seconds", "probe_timeout_ms",
        "nodes", "jobs", "worker_host_id", "worker_memory_budget_bytes",
        "worker_max_jobs", "worker_reservation_seconds",
        "max_input_staging_bytes", "max_input_spool_bytes",
        "max_artifact_spool_bytes", "max_artifact_spool_jobs",
        "artifact_retention_seconds", "min_disk_headroom_bytes",
    }
    for key in raw:
        if key not in known:
            errors.append(f"unknown key [compute].{key}{_suggest_name(key, known)}")

    capacity_values = {}
    for key in ("worker_host_id", "worker_memory_budget_bytes", "worker_max_jobs",
                "worker_reservation_seconds", "max_input_staging_bytes",
                "max_input_spool_bytes", "max_artifact_spool_bytes",
                "max_artifact_spool_jobs", "artifact_retention_seconds",
                "min_disk_headroom_bytes"):
        value = raw.get(key, getattr(current, key))
        expected = str if key == "worker_host_id" else int
        if key == "worker_memory_budget_bytes" and value is None and key not in raw:
            capacity_values[key] = None
            continue
        if not isinstance(value, expected) or isinstance(value, bool):
            errors.append(f"[compute].{key} has an invalid type")
            value = getattr(current, key)
        capacity_values[key] = value
    allow_remote = raw.get("allow_remote", current.allow_remote)
    if not isinstance(allow_remote, bool):
        errors.append("[compute].allow_remote must be a boolean")
        allow_remote = current.allow_remote
    local_node_id = raw.get("node_id", current.node_id)
    if not isinstance(local_node_id, str):
        errors.append("[compute].node_id must be a string")
        local_node_id = current.node_id
    snapshot_ttl = raw.get("snapshot_ttl_seconds", current.snapshot_ttl_seconds)
    if not isinstance(snapshot_ttl, int) or isinstance(snapshot_ttl, bool):
        errors.append("[compute].snapshot_ttl_seconds must be an integer")
        snapshot_ttl = current.snapshot_ttl_seconds
    probe_timeout = raw.get("probe_timeout_ms", current.probe_timeout_ms)
    if not isinstance(probe_timeout, int) or isinstance(probe_timeout, bool):
        errors.append("[compute].probe_timeout_ms must be an integer")
        probe_timeout = current.probe_timeout_ms

    nodes_raw = raw.get("nodes", [])
    nodes: list[ComputeNodeConfig] = []
    if not isinstance(nodes_raw, list) or not all(isinstance(item, dict) for item in nodes_raw):
        errors.append("[compute].nodes must be an array of tables")
    else:
        node_keys = {
            "id", "origin", "workloads", "capabilities",
            "workspace_mappings", "preference_weight",
        }
        for index, item in enumerate(nodes_raw):
            where = f"[compute].nodes[{index}]"
            for key in item:
                if key not in node_keys:
                    errors.append(
                        f"unknown key {where}.{key}{_suggest_name(key, node_keys)}"
                    )
            remote_node_id = item.get("id", "")
            origin = item.get("origin", "")
            if not isinstance(remote_node_id, str):
                errors.append(f"{where}.id must be a string")
                remote_node_id = ""
            if not isinstance(origin, str):
                errors.append(f"{where}.origin must be a string")
                origin = ""
            weight = item.get("preference_weight", 0.0)
            if not isinstance(weight, (int, float)) or isinstance(weight, bool):
                errors.append(f"{where}.preference_weight must be a number")
                weight = 0.0
            nodes.append(ComputeNodeConfig(
                node_id=remote_node_id,
                origin=origin,
                workloads=_string_list(item, "workloads", where, errors),
                capabilities=_string_list(item, "capabilities", where, errors),
                workspace_mappings=_string_list(item, "workspace_mappings", where, errors),
                preference_weight=float(weight),
            ))

    jobs_raw = raw.get("jobs", [])
    jobs: list[ComputeJobConfig] = []
    if not isinstance(jobs_raw, list) or not all(isinstance(item, dict) for item in jobs_raw):
        errors.append("[compute].jobs must be an array of tables")
    else:
        job_keys = {
            "id", "workload", "program", "fixed_args", "argument_policy",
            "environment_allowlist", "workspace_mappings",
            "allowed_flags", "allowed_bounded_options",
            "allowed_relative_path_options",
            "memory_limit_bytes", "memory_reservation_bytes",
            "artifact_paths",
        }
        for index, item in enumerate(jobs_raw):
            where = f"[compute].jobs[{index}]"
            for key in item:
                if key not in job_keys:
                    errors.append(
                        f"unknown key {where}.{key}{_suggest_name(key, job_keys)}"
                    )
            scalar: dict[str, str] = {}
            for key, default in (
                ("id", ""),
                ("workload", ""),
                ("program", ""),
                ("argument_policy", "none"),
            ):
                value = item.get(key, default)
                if not isinstance(value, str):
                    errors.append(f"{where}.{key} must be a string")
                    value = default
                scalar[key] = value
            jobs.append(ComputeJobConfig(
                job_id=scalar["id"],
                workload=scalar["workload"],
                program=scalar["program"],
                fixed_args=_string_list(item, "fixed_args", where, errors),
                argument_policy=scalar["argument_policy"],
                environment_allowlist=_string_list(
                    item, "environment_allowlist", where, errors
                ),
                workspace_mappings=_string_list(
                    item, "workspace_mappings", where, errors
                ),
                allowed_flags=_string_list(item, "allowed_flags", where, errors),
                allowed_bounded_options=_string_list(
                    item, "allowed_bounded_options", where, errors
                ),
                allowed_relative_path_options=_string_list(
                    item, "allowed_relative_path_options", where, errors
                ),
                memory_limit_bytes=(
                    item.get("memory_limit_bytes")
                    if isinstance(item.get("memory_limit_bytes"), int)
                    and not isinstance(item.get("memory_limit_bytes"), bool)
                    else None
                ),
                memory_reservation_bytes=item.get("memory_reservation_bytes"),
                artifact_paths=_string_list(item, "artifact_paths", where, errors),
            ))
            if (
                "memory_limit_bytes" in item
                and (
                    not isinstance(item["memory_limit_bytes"], int)
                    or isinstance(item["memory_limit_bytes"], bool)
                )
            ):
                errors.append(f"{where}.memory_limit_bytes must be an integer")
    return ComputeConfig(
        **capacity_values,
        allow_remote=allow_remote,
        node_id=local_node_id,
        snapshot_ttl_seconds=snapshot_ttl,
        probe_timeout_ms=probe_timeout,
        nodes=tuple(nodes),
        jobs=tuple(jobs),
    )


# Private aliases preserve the existing monkeypatch/import surface while the
# implementation lives in the dedicated configuration-environment boundary.
_env_bool = env_bool
_env_int = env_int


_config_logger = logging.getLogger("sonder.config")
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def normalize_origin(value: str) -> str:
    """Return the browser's spelling of an origin, or ``value`` unchanged.

    Browsers send ``Origin`` with a lower-case scheme and host, no trailing
    slash and no default port.  An allowlist entry written as
    ``HTTP://127.0.0.1:4173/`` means the same origin; this spells it the way
    the exact-match comparison sees it.  Anything that is not an origin (a
    path, a query, ``*``) is returned unchanged so validation still rejects it.
    """
    text = str(value or "").strip()
    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9+.-]*)://([^/\s?#]+)/?", text)
    if not match:
        return text
    scheme = match.group(1).lower()
    authority = match.group(2)
    if "@" in authority:
        return text
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            return text
        host, rest = authority[: end + 1], authority[end + 1:]
        if rest and not rest.startswith(":"):
            return text
        port = rest[1:]
    else:
        host, _sep, port = authority.partition(":")
        if ":" in port:
            return text
    if not host or (port and not port.isdigit()):
        return text
    if port and _DEFAULT_PORTS.get(scheme) == port:
        port = ""
    host = host.lower()
    return "%s://%s%s" % (scheme, host, ":" + port if port else "")


def normalize_origins(values, *, setting: str) -> tuple[str, ...]:
    """Normalize allowlist entries, warning once per rewritten entry."""
    normalized: list[str] = []
    for value in values:
        spelled = normalize_origin(value)
        if spelled != value:
            _config_logger.warning(
                "%s entry %r normalized to %r (the exact-match origin a browser "
                "sends)", setting, value, spelled,
            )
        if spelled not in normalized:
            normalized.append(spelled)
    return tuple(normalized)


LIVE_EXPORT_BUFFER_MIN = 256
LIVE_EXPORT_BUFFER_MAX = 65536
LIVE_EXPORT_MAX_SUBSCRIBERS_LIMIT = 64


def apply_observability_environment(
    observability: ObservabilityConfig, env: dict[str, str], errors: list[str],
) -> ObservabilityConfig:
    """Fold the Observatory live-export variables into ``[observability]``.

    The ring size is clamped to 256..65536 rather than rejected, matching the
    documented contract; a malformed integer is still a configuration error.
    """
    obs = observability
    if env.get("SONDER_OBSERVATORY_EXPORT", "").strip():
        obs = replace(obs, live_export=_env_bool(env["SONDER_OBSERVATORY_EXPORT"]))
    obs = replace(
        obs,
        live_export_buffer=_env_int(
            "SONDER_OBSERVATORY_BUFFER", env, obs.live_export_buffer, errors,
        ),
        live_export_max_subscribers=_env_int(
            "SONDER_OBSERVATORY_MAX_SUBSCRIBERS", env,
            obs.live_export_max_subscribers, errors,
        ),
    )
    if "SONDER_OBSERVATORY_ORIGINS" in env:
        obs = replace(
            obs,
            live_export_origins=tuple(
                part.strip() for part in env["SONDER_OBSERVATORY_ORIGINS"].split(",")
                if part.strip()
            ),
        )
    return replace(
        obs,
        live_export_buffer=max(
            LIVE_EXPORT_BUFFER_MIN,
            min(LIVE_EXPORT_BUFFER_MAX, obs.live_export_buffer),
        ),
    )


# Process-wide CA bundle conventions that OpenSSL and requests already honour.
# Remote Ollama HTTPS adopts the first usable one when no Ollama-specific bundle
# is configured. It is used *instead of* the merged OS store: on Windows a stale
# same-subject certificate in the user's CA store otherwise makes verification
# of a private-CA or self-signed worker fail even though this bundle trusts it.
PROCESS_CA_BUNDLE_VARIABLES = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")


def process_ca_bundle(env) -> str:
    """Return the first absolute, existing process CA bundle, else ``""``.

    An unusable value is ignored, as OpenSSL ignores it, so verification keeps
    the system trust store instead of failing configuration validation.
    """
    for name in PROCESS_CA_BUNDLE_VARIABLES:
        raw = str(env.get(name, "") or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if path.is_absolute() and path.is_file():
            return str(path)
    return ""


def _apply_environment(
    config: SonderConfig, env: dict[str, str], errors: list[str]
) -> SonderConfig:
    """Fold the existing compatibility environment variables in."""
    server = config.server
    state = config.state
    inference = config.inference
    ollama = config.ollama
    compute = config.compute
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", compute.node_id):
        errors.append("[compute].node_id must be a bounded stable identity")
    features = config.features
    secrets = config.secrets

    if env.get("SONDER_HOST", "").strip():
        server = replace(server, host=env["SONDER_HOST"].strip())
    if env.get("SONDER_PORT", "").strip():
        try:
            server = replace(server, port=int(env["SONDER_PORT"].strip()))
        except ValueError:
            errors.append(f"SONDER_PORT is not an integer: {env['SONDER_PORT']!r}")
    if env.get("SONDER_AUTH_MODE", "").strip():
        server = replace(server, auth_mode=env["SONDER_AUTH_MODE"].strip())
    if env.get("SONDER_MAX_REQUEST_BYTES", "").strip():
        try:
            server = replace(
                server, max_request_bytes=int(env["SONDER_MAX_REQUEST_BYTES"])
            )
        except ValueError:
            errors.append("SONDER_MAX_REQUEST_BYTES is not an integer")
    server = replace(
        server,
        max_concurrent_requests=_env_int(
            "SONDER_MAX_CONCURRENT_REQUESTS", env,
            server.max_concurrent_requests, errors,
        ),
        request_timeout_seconds=_env_int(
            "SONDER_REQUEST_TIMEOUT_SECONDS", env,
            server.request_timeout_seconds, errors,
        ),
        stream_idle_timeout_seconds=_env_int(
            "SONDER_STREAM_IDLE_TIMEOUT_SECONDS", env,
            server.stream_idle_timeout_seconds, errors,
        ),
        session_state_limit=_env_int(
            "SONDER_HTTP_SESSION_STATE_LIMIT", env,
            server.session_state_limit, errors,
        ),
        session_state_owner_limit=_env_int(
            "SONDER_HTTP_SESSION_STATE_OWNER_LIMIT", env,
            server.session_state_owner_limit, errors,
        ),
        train_max_n=_env_int("SONDER_TRAIN_MAX_N", env, server.train_max_n, errors),
        work_wait_seconds=_env_int(
            "SONDER_HTTP_WORK_WAIT_SECONDS", env, server.work_wait_seconds, errors,
        ),
        work_budget_seconds=_env_int(
            "SONDER_HTTP_WORK_BUDGET_SECONDS", env, server.work_budget_seconds, errors,
        ),
        work_max_running=_env_int(
            "SONDER_HTTP_WORK_MAX_RUNNING", env, server.work_max_running, errors,
        ),
        work_max_live=_env_int(
            "SONDER_HTTP_WORK_MAX_LIVE", env, server.work_max_live, errors,
        ),
        stream_heartbeat_seconds=_env_int(
            "SONDER_STREAM_HEARTBEAT_SECONDS", env, server.stream_heartbeat_seconds, errors,
        ),
    )
    if "SONDER_CORS_ORIGINS" in env:
        server = replace(
            server,
            cors_origins=tuple(
                part.strip() for part in env["SONDER_CORS_ORIGINS"].split(",")
                if part.strip()
            ),
        )
    if "SONDER_ALLOWED_HOSTS" in env:
        server = replace(
            server,
            allowed_hosts=tuple(
                part.strip() for part in env["SONDER_ALLOWED_HOSTS"].split(",")
                if part.strip()
            ),
        )
    if "SONDER_PREWARM_ON_START" in env:
        server = replace(
            server,
            prewarm_on_start=env_bool_checked(
                "SONDER_PREWARM_ON_START", env, server.prewarm_on_start, errors,
            ),
        )
    if "SONDER_WEB_APP" in env:
        server = replace(
            server,
            web_app_enabled=env_bool_checked(
                "SONDER_WEB_APP", env, server.web_app_enabled, errors,
            ),
        )
    if "SONDER_WEB_APP_DIR" in env:
        server = replace(server, web_app_dir=env["SONDER_WEB_APP_DIR"].strip())
    if "SONDER_REQUIRE_ACCOUNT" in env:
        server = replace(
            server,
            require_account=env_bool_checked(
                "SONDER_REQUIRE_ACCOUNT", env, server.require_account, errors,
            ),
        )
    if "SONDER_ALLOW_REGISTRATION" in env:
        server = replace(
            server,
            allow_registration=env_bool_checked(
                "SONDER_ALLOW_REGISTRATION", env, server.allow_registration, errors,
            ),
        )
    if "SONDER_PUBLIC_HOSTING" in env:
        server = replace(
            server,
            public_hosting=env_bool_checked(
                "SONDER_PUBLIC_HOSTING", env, server.public_hosting, errors,
            ),
        )
    if "SONDER_A2A_PREBUILD_HANDLER" in env:
        server = replace(
            server,
            a2a_prebuild_handler=env_bool_checked(
                "SONDER_A2A_PREBUILD_HANDLER", env, server.a2a_prebuild_handler, errors,
            ),
        )
    if env.get("SONDER_REASONING_AUDIENCE", "").strip():
        server = replace(
            server, reasoning_audience=env["SONDER_REASONING_AUDIENCE"].strip().lower()
        )
    # SONDER_STATE_HOME is the historical name used by the migrated control
    # plane tests and older local configurations.  Precedence is shared with
    # paths.default_home: SONDER_STATE_HOME, then SONDER_HOME.
    state_home = sonder_paths.env_home_override(env)
    if state_home:
        state = replace(state, home=state_home)
    if env.get("SONDER_FILE_ROOTS", "").strip():
        # Kept as written: load_config parses every workspace root once, after
        # all sources are merged, and a refused entry is an error there. Never
        # filter here, or an all-refused value would fall back to the TOML roots.
        roots = tuple(
            part.strip()
            for part in env["SONDER_FILE_ROOTS"].split(os.pathsep)
            if part.strip()
        )
        # Separator-only values (e.g. ";" / " ; ; ") must fail closed instead of
        # falling back to TOML workspace_roots.
        state = replace(state, workspace_roots=roots if roots else ("",))
    # Empty keeps the configured value, as env_bool_from_env reads it later.
    if env.get("SONDER_AUTO_WORKSPACE", "").strip():
        state = replace(state, auto_workspace=_env_bool(env["SONDER_AUTO_WORKSPACE"]))
    if env.get("SONDER_DEFAULT_WORKSPACE_ROOT", "").strip():
        state = replace(
            state, default_workspace_root=env["SONDER_DEFAULT_WORKSPACE_ROOT"].strip()
        )
    if env.get("SONDER_INFERENCE_BASE_URL", "").strip():
        raw_si = env["SONDER_INFERENCE_BASE_URL"].strip()
        inference = replace(
            inference, url=raw_si if "://" in raw_si else f"http://{raw_si}",
        )
    if env.get("SONDER_INFERENCE_READY_FILE", "").strip():
        inference = replace(
            inference, ready_file=env["SONDER_INFERENCE_READY_FILE"].strip(),
        )
    if "SONDER_ALLOW_REMOTE_INFERENCE" in env:
        inference = replace(
            inference, allow_remote=_env_bool(env["SONDER_ALLOW_REMOTE_INFERENCE"]),
        )
    if env.get("SONDER_INFERENCE_PRIVATE_WORKERS", "").strip():
        inference = replace(
            inference, private_workers=env["SONDER_INFERENCE_PRIVATE_WORKERS"].strip(),
        )
    if env.get("SONDER_INFERENCE_MODEL", "").strip():
        inference = replace(inference, model=env["SONDER_INFERENCE_MODEL"].strip())
    if env.get("SONDER_INFERENCE_EMBED_MODEL", "").strip():
        inference = replace(
            inference, embed_model=env["SONDER_INFERENCE_EMBED_MODEL"].strip(),
        )
    if env.get("SONDER_INFERENCE_RERANK_MODEL", "").strip():
        inference = replace(
            inference, rerank_model=env["SONDER_INFERENCE_RERANK_MODEL"].strip(),
        )
    if env.get("SONDER_INFERENCE_TIER_MODELS", "").strip():
        inference = replace(
            inference, tier_models=env["SONDER_INFERENCE_TIER_MODELS"].strip(),
        )
    inference = replace(
        inference,
        max_inflight=_env_int(
            "SONDER_INFERENCE_MAX_INFLIGHT", env, inference.max_inflight, errors,
        ),
        request_timeout_seconds=_env_int(
            "SONDER_INFERENCE_TIMEOUT_SECONDS", env,
            inference.request_timeout_seconds, errors,
        ),
    )
    if env.get("OLLAMA_HOST", "").strip():
        raw = env["OLLAMA_HOST"].strip()
        url = raw if "://" in raw else f"http://{raw}"
        ollama = replace(ollama, url=url)
    if env.get("SONDER_OLLAMA_WORKERS", "").strip():
        ollama = replace(
            ollama,
            workers=tuple(
                value.strip() if "://" in value else "http://" + value.strip()
                for value in env["SONDER_OLLAMA_WORKERS"].replace(";", ",").split(",")
                if value.strip()
            ),
        )
    if "SONDER_ALLOW_REMOTE_INFERENCE" in env:
        allow_remote_val = _env_bool(env["SONDER_ALLOW_REMOTE_INFERENCE"])
        inference = replace(inference, allow_remote=allow_remote_val)
        ollama = replace(ollama, allow_remote=allow_remote_val)
    elif "SONDER_ALLOW_REMOTE_OLLAMA" in env:
        import logging
        logging.getLogger(__name__).warning(
            "SONDER_ALLOW_REMOTE_OLLAMA is deprecated; use SONDER_ALLOW_REMOTE_INFERENCE instead"
        )
        allow_remote_val = _env_bool(env["SONDER_ALLOW_REMOTE_OLLAMA"])
        inference = replace(inference, allow_remote=allow_remote_val)
        ollama = replace(ollama, allow_remote=allow_remote_val)
    if env.get("SONDER_INFERENCE_API_KEY_FILE", "").strip():
        inference = replace(
            inference, api_key_file=env["SONDER_INFERENCE_API_KEY_FILE"].strip()
        )
    if env.get("SONDER_INFERENCE_CA_BUNDLE", "").strip():
        inference = replace(
            inference, ca_bundle=env["SONDER_INFERENCE_CA_BUNDLE"].strip()
        )
    if env.get("SONDER_TRUSTED_ORIGINS", "").strip():
        ollama = replace(
            ollama,
            trusted_origins=tuple(
                value.strip()
                for value in env["SONDER_TRUSTED_ORIGINS"].replace(";", ",").split(",")
                if value.strip()
            ),
        )
    if env.get("SONDER_OLLAMA_CA_BUNDLE", "").strip():
        ollama = replace(ollama, ca_bundle=env["SONDER_OLLAMA_CA_BUNDLE"].strip())
    elif not ollama.ca_bundle:
        ollama = replace(ollama, ca_bundle=process_ca_bundle(env))
    ollama = replace(
        ollama,
        worker_pool_max_workers=_env_int(
            "SONDER_OLLAMA_POOL_MAX_WORKERS", env,
            ollama.worker_pool_max_workers, errors,
        ),
        worker_max_inflight=_env_int(
            "SONDER_OLLAMA_WORKER_MAX_INFLIGHT", env,
            ollama.worker_max_inflight, errors,
        ),
        worker_queue_depth=_env_int(
            "SONDER_OLLAMA_WORKER_QUEUE_DEPTH", env,
            ollama.worker_queue_depth, errors,
        ),
        worker_capability_probe_parallelism=_env_int(
            "SONDER_OLLAMA_WORKER_PROBE_PARALLELISM", env,
            ollama.worker_capability_probe_parallelism, errors,
        ),
        worker_capability_probe_batch_size=_env_int(
            "SONDER_OLLAMA_WORKER_PROBE_BATCH_SIZE", env,
            ollama.worker_capability_probe_batch_size, errors,
        ),
        worker_status_page_size=_env_int(
            "SONDER_OLLAMA_WORKER_STATUS_PAGE_SIZE", env,
            ollama.worker_status_page_size, errors,
        ),
        worker_admission_timeout_ms=_env_int(
            "SONDER_OLLAMA_WORKER_ADMISSION_TIMEOUT_MS", env,
            ollama.worker_admission_timeout_ms, errors,
        ),
        worker_failure_threshold=_env_int(
            "SONDER_OLLAMA_WORKER_FAILURE_THRESHOLD", env,
            ollama.worker_failure_threshold, errors,
        ),
        worker_cooldown_seconds=_env_int(
            "SONDER_OLLAMA_WORKER_COOLDOWN_SECONDS", env,
            ollama.worker_cooldown_seconds, errors,
        ),
        worker_capability_ttl_seconds=_env_int(
            "SONDER_OLLAMA_WORKER_CAPABILITY_TTL_SECONDS", env,
            ollama.worker_capability_ttl_seconds, errors,
        ),
        worker_probe_timeout_ms=_env_int(
            "SONDER_OLLAMA_WORKER_PROBE_TIMEOUT_MS", env,
            ollama.worker_probe_timeout_ms, errors,
        ),
    )
    if "SONDER_ALLOW_REMOTE_COMPUTE" in env:
        compute = replace(
            compute,
            allow_remote=_env_bool(env["SONDER_ALLOW_REMOTE_COMPUTE"]),
        )
    compute = replace(
        compute,
        snapshot_ttl_seconds=_env_int(
            "SONDER_COMPUTE_SNAPSHOT_TTL_SECONDS", env,
            compute.snapshot_ttl_seconds, errors,
        ),
        probe_timeout_ms=_env_int(
            "SONDER_COMPUTE_PROBE_TIMEOUT_MS", env,
            compute.probe_timeout_ms, errors,
        ),
    )
    if "SONDER_ALLOW_CLOUD" in env:
        features = replace(features, cloud=_env_bool(env["SONDER_ALLOW_CLOUD"]))
    if "SONDER_WEB_TOOLS" in env:
        features = replace(features, web=_env_bool(env["SONDER_WEB_TOOLS"]))
    if "SONDER_LIVE_RELOAD" in env:
        features = replace(
            features, live_reload=_env_bool(env["SONDER_LIVE_RELOAD"])
        )
    if "SONDER_EXPOSE_REASONING" in env:
        features = replace(
            features, expose_reasoning=_env_bool(env["SONDER_EXPOSE_REASONING"])
        )
    if "SONDER_ALLOW_PRIVATE_COT" in env:
        features = replace(
            features, allow_private_cot=_env_bool(env["SONDER_ALLOW_PRIVATE_COT"])
        )
    if "SONDER_LOCATION_CONSENT" in env:
        features = replace(
            features, location_consent=_env_bool(env["SONDER_LOCATION_CONSENT"])
        )
    if "SONDER_SEMANTIC_TIER_ROUTING" in env:
        features = replace(
            features, semantic_tier_routing=_env_bool(env["SONDER_SEMANTIC_TIER_ROUTING"])
        )
    if "SONDER_MODEL_DIRECTED_COMPACTION" in env:
        features = replace(
            features,
            model_directed_compaction=_env_bool(env["SONDER_MODEL_DIRECTED_COMPACTION"]),
        )
    if env.get("SONDER_API_KEY", "").strip():
        secrets = replace(secrets, api_key=env["SONDER_API_KEY"].strip())
    if "SONDER_MEMBERSHIP_CLIENT_CERT_FILE" in env:
        secrets = replace(secrets, membership_client_cert_file=env["SONDER_MEMBERSHIP_CLIENT_CERT_FILE"].strip())
    if "SONDER_MEMBERSHIP_CLIENT_KEY_FILE" in env:
        secrets = replace(secrets, membership_client_key_file=env["SONDER_MEMBERSHIP_CLIENT_KEY_FILE"].strip())
    if env.get("SONDER_ARTIFACT_TRANSFER_KEY", "").strip():
        secrets = replace(secrets, artifact_transfer_key=env["SONDER_ARTIFACT_TRANSFER_KEY"].strip())
    if "SONDER_MEMORY_REPLICATION_KEY" in env:
        replication_key = env["SONDER_MEMORY_REPLICATION_KEY"]
        if type(replication_key) is not str:
            errors.append("SONDER_MEMORY_REPLICATION_KEY must be a string")
        elif replication_key.strip():
            secrets = replace(
                secrets,
                memory_replication_key=replication_key.strip(),
            )
    if "SONDER_MEMORY_REPLICATION_STATE_INTEGRITY_KEY" in env:
        state_integrity_key = env["SONDER_MEMORY_REPLICATION_STATE_INTEGRITY_KEY"]
        if type(state_integrity_key) is not str:
            errors.append(
                "SONDER_MEMORY_REPLICATION_STATE_INTEGRITY_KEY must be a string"
            )
        elif state_integrity_key.strip():
            secrets = replace(
                secrets,
                memory_replication_state_integrity_key=state_integrity_key.strip(),
            )
    if "SONDER_ARTIFACT_MOBILITY_PEER_KEY" in env:
        mobility_peer_key = env["SONDER_ARTIFACT_MOBILITY_PEER_KEY"]
        if type(mobility_peer_key) is not str:
            errors.append("SONDER_ARTIFACT_MOBILITY_PEER_KEY must be a string")
        elif mobility_peer_key != "":
            secrets = replace(
                secrets,
                artifact_mobility_peer_key=mobility_peer_key,
            )
    if env.get("SONDER_CONTROL_STATE_REHEARSAL_API_KEY", "").strip():
        secrets = replace(
            secrets,
            control_state_rehearsal_key=env[
                "SONDER_CONTROL_STATE_REHEARSAL_API_KEY"
            ].strip(),
        )
    if env.get("SONDER_HEALTH_ALERT_NTFY_URL", "").strip():
        secrets = replace(
            secrets, health_alert_ntfy_url=env["SONDER_HEALTH_ALERT_NTFY_URL"].strip(),
        )
    if env.get("SONDER_AUTH_SECRET", "").strip():
        secrets = replace(secrets, auth_secret=env["SONDER_AUTH_SECRET"].strip())
    backup_key_file = env.get("SONDER_BACKUP_KEY_FILE", "")
    if not isinstance(backup_key_file, str) or backup_key_file.strip():
        # Backups are neither encrypted nor authenticated with a key. Loading
        # the path into Secrets made config report a key as present while
        # every backup was still written in plaintext, so refuse it instead.
        errors.append(BACKUP_KEY_FILE_UNSUPPORTED)
    observability = apply_observability_environment(
        config.observability, env, errors,
    )

    return replace(
        config,
        observability=observability,
        server=server,
        state=state,
        inference=inference,
        ollama=ollama,
        compute=compute,
        features=features,
        secrets=secrets,
        child_storage=apply_child_storage_environment(config.child_storage, env, errors),
        build_tools=build_tools_config_from_env(env, errors),
        security_eval=security_eval_config_from_env(env, errors),
        gpu_admission=apply_gpu_admission_environment(config.gpu_admission, env, errors),
    )


def deployment_errors(config: SonderConfig) -> list[str]:
    """Validate only implemented topology promises, including typed startup."""
    deployment = config.deployment
    errors: list[str] = []
    if deployment.profile not in ("single-host", "pooled-pair"):
        errors.append(
            "[deployment].profile must be single-host or pooled-pair; "
            "HA/quorum provider integration is not available"
        )
    members = (config.compute.node_id, *(node.node_id for node in config.compute.nodes))
    if deployment.profile == "pooled-pair" and (len(members) != 2 or len(set(members)) != 2):
        errors.append("[deployment].pooled-pair requires one local node and exactly one distinct configured compute peer")
    if not isinstance(deployment.preferred_primary, str) or (
        deployment.preferred_primary and deployment.preferred_primary not in members
    ):
        errors.append("[deployment].preferred_primary must name a configured member")
    for setting in ("automatic_takeover", "automatic_failback"):
        value = getattr(deployment, setting)
        if not isinstance(value, bool):
            errors.append(f"[deployment].{setting} must be a boolean")
        elif value:
            errors.append(
                f"[deployment].{setting} is unavailable: independent old-owner fencing, "
                "acknowledged durable-state replication, and worker ownership-epoch enforcement "
                "are not integrated"
            )
    return errors


def validate_deployment(config: SonderConfig) -> None:
    errors = deployment_errors(config)
    if errors:
        raise ConfigError(errors)


def _context_root_errors(config: SonderConfig) -> list[str]:
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    is_junction = getattr(os.path, "isjunction", None)
    for field_name in (
        "instruction_bundled_roots", "instruction_global_roots",
        "instruction_configured_roots", "skill_bundled_roots",
        "skill_global_roots", "skill_configured_roots",
    ):
        values = getattr(config.context, field_name)
        if len(values) > 16:
            errors.append(f"[context].{field_name} exceeds 16 roots")
        for raw in values:
            if not isinstance(raw, str) or not raw.strip():
                errors.append(f"[context].{field_name} contains an empty root")
                continue
            try:
                path = sonder_paths.parse_local_root(raw, expand_user=True)
                for ancestor in (*reversed(path.parents), path):
                    if ancestor.parent == ancestor:
                        continue
                    if ancestor.is_symlink() or (
                        is_junction is not None and is_junction(ancestor)
                    ):
                        raise ValueError
                resolved = path.resolve(strict=False)
                if sonder_paths.try_parse_local_root(str(resolved), expand_user=False) is None:
                    raise ValueError
            except (OSError, RuntimeError, ValueError):
                errors.append(f"[context].{field_name} root must be an absolute non-link path")
                continue
            key = (field_name, os.path.normcase(str(resolved)))
            if key in seen:
                errors.append(f"[context].{field_name} contains a duplicate root")
            seen.add(key)
    return errors


def _rpc_sharding_errors(env: dict[str, str]) -> list[str]:
    """Fail closed on the opt-in llama.cpp RPC sharding settings.

    Unset or blank ``SONDER_RPC_PEERS`` means sharding is inactive and only
    ``SONDER_RPC_PORT`` is checked. Once peers are configured every entry must
    pass the allowlist policy in ``rpc_sharding_config`` and the
    OpenAI-compatible base URL must name the loopback sharded llama-server.
    """
    try:
        allowlist = rpc_peer_allowlist(env)
    except RpcShardingConfigError as exc:
        return [str(exc)]
    if not allowlist.active:
        return []
    base_url = str(env.get("SONDER_OPENAI_BASE_URL", "") or "").strip()
    if not base_url:
        return [
            f"{RPC_PEERS_ENV} is set, so SONDER_OPENAI_BASE_URL must name the "
            "loopback sharded llama-server (for example http://127.0.0.1:11438)"
        ]
    try:
        parsed = urlsplit(base_url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return [f"{RPC_PEERS_ENV} is set, but SONDER_OPENAI_BASE_URL is not a valid URL"]
    if port is not None and not 1 <= port <= 65535:
        return [f"{RPC_PEERS_ENV} is set, but SONDER_OPENAI_BASE_URL has an invalid port"]
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ch in base_url for ch in "@?#")
    ):
        return [
            "SONDER_OPENAI_BASE_URL must not contain credentials, a query or a fragment "
            f"when {RPC_PEERS_ENV} is set"
        ]
    if parsed.scheme not in ("http", "https") or not _is_loopback_host(hostname):
        return [
            f"{RPC_PEERS_ENV} is set, so SONDER_OPENAI_BASE_URL must be an http(s) "
            "loopback URL; the sharded llama-server never listens off-host"
        ]
    return []


def _validate(config: SonderConfig, errors: list[str]) -> None:
    errors.extend(_context_root_errors(config))
    try:
        validate_membership_config(
            config.membership,
            config.secrets,
            allow_remote=bool(config.inference.allow_remote or config.ollama.allow_remote),
        )
    except ValueError as error:
        errors.append(str(error))
    errors.extend(child_storage_errors(config))
    errors.extend(app_control_errors(config))
    errors.extend(computer_use_errors(config))
    errors.extend(health_alerts_errors(config))
    errors.extend(artifact_transfer_errors(config))
    errors.extend(memory_replication_errors(config))
    errors.extend(artifact_mobility_source_errors(config))
    errors.extend(artifact_mobility_errors(config))
    errors.extend(_artifact_mobility_storage_errors(config))
    errors.extend(control_state_rehearsal_errors(config))
    errors.extend(spanda_errors(config))
    errors.extend(playbooks_errors(config))
    errors.extend(batch_jobs_errors(config))
    errors.extend(gpu_admission_errors(config))
    errors.extend(claim_check_errors(config))
    errors.extend(deployment_errors(config))
    if config.schema_version != 1:
        errors.append(
            f"unsupported configuration schema_version {config.schema_version}"
        )
    profile = config.profile
    profile_is_exact_string = _is_exact_string(profile)
    if not profile_is_exact_string:
        errors.append("profile must be an exact builtin string")
    elif profile not in PROFILES:
        errors.append(
            f"unknown profile {profile!r}; expected one of {PROFILES}"
        )

    server = config.server
    server_host = server.host
    host_is_exact_string = _is_exact_string(server_host)
    auth_mode = server.auth_mode
    auth_mode_is_exact_string = _is_exact_string(auth_mode)
    require_account = server.require_account
    tls_terminated_by_proxy = server.tls_terminated_by_proxy
    if not 1 <= server.port <= 65_535:
        errors.append(f"[server].port out of range: {server.port}")
    if not auth_mode_is_exact_string:
        errors.append("[server].auth_mode must be an exact builtin string")
    elif auth_mode not in ("api-key", "account", "both", "either"):
        errors.append(f"[server].auth_mode invalid: {auth_mode!r}")
    if not host_is_exact_string:
        errors.append("[server].host must be an exact builtin string")
    if type(require_account) is not bool:
        errors.append("[server].require_account must be a boolean")
    if type(tls_terminated_by_proxy) is not bool:
        errors.append("[server].tls_terminated_by_proxy must be a boolean")
    if server.max_request_bytes <= 0 or server.max_request_bytes > 16 * 1024 * 1024:
        errors.append("[server].max_request_bytes must be within 1..16MiB")
    if server.max_concurrent_requests < 1:
        errors.append("[server].max_concurrent_requests must be >= 1")
    if server.request_timeout_seconds < 1:
        errors.append("[server].request_timeout_seconds must be >= 1")
    if server.stream_idle_timeout_seconds < 1:
        errors.append("[server].stream_idle_timeout_seconds must be >= 1")
    if not 2 <= server.session_state_limit <= 1024:
        errors.append("[server].session_state_limit must be within 2..1024")
    if not 1 <= server.session_state_owner_limit < server.session_state_limit:
        errors.append(
            "[server].session_state_owner_limit must be within "
            "1..session_state_limit-1"
        )
    if server.train_max_n < 1:
        errors.append("[server].train_max_n must be >= 1")
    if server.reasoning_audience not in ("developer", "all"):
        errors.append("[server].reasoning_audience must be developer or all")
    for cidr in server.trusted_proxy_cidrs:
        try:
            ipaddress.ip_network(cidr)
        except ValueError:
            errors.append(f"[server].trusted_proxy_cidrs entry invalid: {cidr!r}")
    if not 30 <= server.work_budget_seconds <= 86_400:
        errors.append("[server].work_budget_seconds must be within 30..86400")
    if not 1 <= server.work_wait_seconds <= server.work_budget_seconds:
        errors.append("[server].work_wait_seconds must be within 1..work_budget_seconds")
    if not 1 <= server.work_max_running <= 64:
        errors.append("[server].work_max_running must be within 1..64")
    if isinstance(server.work_max_live, bool) or not isinstance(server.work_max_live, int) or (
        server.work_max_live != 0
        and not server.work_max_running <= server.work_max_live <= 256
    ):
        errors.append(
            "[server].work_max_live must be 0 (automatic) or within work_max_running..256 "
            f"(got {server.work_max_live}, work_max_running {server.work_max_running})"
        )
    if not 1 <= server.stream_heartbeat_seconds <= 300:
        errors.append("[server].stream_heartbeat_seconds must be within 1..300")
    if len(server.allowed_hosts) > 64:
        errors.append("[server].allowed_hosts accepts at most 64 entries")
    for entry in server.allowed_hosts:
        if not _valid_allowed_host(entry):
            errors.append(f"[server].allowed_hosts entry invalid: {entry!r}")
    if type(server.prewarm_on_start) is not bool:
        errors.append("[server].prewarm_on_start must be a boolean")
    if type(server.web_app_enabled) is not bool:
        errors.append("[server].web_app_enabled must be a boolean")
    if type(server.public_hosting) is not bool:
        errors.append("[server].public_hosting must be a boolean")
    if type(server.a2a_prebuild_handler) is not bool:
        errors.append("[server].a2a_prebuild_handler must be a boolean")
    if type(server.web_app_dir) is not str or (
            server.web_app_dir and not Path(server.web_app_dir).is_absolute()):
        errors.append("[server].web_app_dir must be an absolute path")

    api_key = getattr(config.secrets, "api_key", None)
    loopback = _is_loopback_host(server_host) if host_is_exact_string else False
    if host_is_exact_string and not loopback:
        # SPEC-2 remote exposure rules: non-loopback binding requires an
        # explicit TLS-proxy declaration AND strong authentication.  There
        # is no override; the reference topology keeps Sonder on loopback.
        if tls_terminated_by_proxy is not True:
            errors.append(
                f"[server].host {server_host!r} is not loopback: non-loopback "
                "binding without tls_terminated_by_proxy=true is prohibited"
            )
        if not _has_minimum_api_key(api_key):
            errors.append(
                "non-loopback binding requires SONDER_API_KEY of at least "
                f"{MIN_API_KEY_LENGTH} characters in the secrets file"
            )
    if (
        host_is_exact_string
        and loopback
        and tls_terminated_by_proxy is True
        and auth_mode_is_exact_string
        and auth_mode in ("api-key", "both", "either")
        and not (require_account is True and auth_mode == "api-key")
        and not _has_minimum_api_key(api_key)
    ):
        # A TLS-terminating proxy makes remote callers arrive from loopback,
        # so loopback gives no relief from the strong-credential rule.  The
        # account-secret minimum is enforced at bind time (serve.py).
        errors.append(
            "tls_terminated_by_proxy requires SONDER_API_KEY of at least "
            f"{MIN_API_KEY_LENGTH} characters for auth_mode {auth_mode!r}"
        )
    if profile_is_exact_string and profile == "server-private":
        if not _has_minimum_api_key(api_key):
            errors.append(
                "profile server-private requires SONDER_API_KEY of at least "
                f"{MIN_API_KEY_LENGTH} characters"
            )

    effective_auth_mode = (
        "account"
        if require_account is True and auth_mode_is_exact_string and auth_mode == "api-key"
        else auth_mode if auth_mode_is_exact_string else ""
    )
    if server.public_hosting is True and effective_auth_mode not in ACCOUNT_BEARING_AUTH_MODES:
        errors.append(
            "[server].public_hosting requires an account-bearing auth_mode "
            "('account', 'both', or 'either') or require_account=true"
        )
    if effective_auth_mode in ACCOUNT_BEARING_AUTH_MODES:
        auth_secret = getattr(config.secrets, "auth_secret", None)
        if not _is_exact_string(auth_secret):
            errors.append(
                "[server].auth_secret must be an exact builtin string for "
                "account-bearing authentication"
            )
        elif auth_secret == BUILTIN_DEV_AUTH_SECRET:
            errors.append(
                f"[server].auth_mode {auth_mode!r} may not use the built-in "
                "development auth secret; set SONDER_AUTH_SECRET to a private value"
            )

    if config.state.home:
        if sonder_paths.try_parse_local_root(config.state.home, expand_user=True) is None:
            errors.append(
                "[state].home must be a local absolute non-root path "
                "(UNC, device/NT, relative, and drive-root spellings are not allowed)"
            )
    if config.state.minimum_free_disk_bytes < 0:
        errors.append("[state].minimum_free_disk_bytes must be >= 0")
    if config.state.sqlite_busy_timeout_ms < 0:
        errors.append("[state].sqlite_busy_timeout_ms must be >= 0")
    if not isinstance(config.state.default_workspace_root, str):
        errors.append("[state].default_workspace_root must be a string")
    elif config.state.default_workspace_root.strip():
        try:
            parse_policy_root(config.state.default_workspace_root, expand_user=True)
        except PolicyRootError as exc:
            errors.append(
                f"[state].default_workspace_root must be an absolute path ({exc}): "
                f"{config.state.default_workspace_root!r}"
            )
    local_workspace_mappings = {"default"}
    effective_workspace_roots: dict[str, Path] = {}
    for index, root in enumerate(config.state.workspace_roots):
        # load_config has already parsed these; this guard keeps a direct
        # _validate caller from resolving (and so connecting to) a UNC root.
        parsed_root = (
            try_parse_policy_root(root, expand_user=False)
            if isinstance(root, str)
            else None
        )
        if parsed_root is None:
            errors.append(f"[state].workspace_roots entry refused: {root!r}")
            continue
        raw_path = parsed_root
        if not raw_path.is_absolute():
            errors.append(f"[state].workspace_roots entry not absolute: {root!r}")
            continue
        try:
            resolved = parsed_root.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            errors.append(f"[state].workspace_roots entry cannot be resolved: {root!r}")
            continue
        if try_parse_policy_root(str(resolved), expand_user=False) is None:
            errors.append(f"[state].workspace_roots entry refused after resolution: {root!r}")
            continue
        mapping = resolved.name
        if not mapping:
            errors.append(f"[state].workspace_roots entry has no mapping name: {root!r}")
            continue
        if mapping in effective_workspace_roots or (mapping == "default" and index > 0):
            errors.append(
                f"[state].workspace_roots has duplicate effective workspace mapping: {mapping!r}"
            )
        effective_workspace_roots[mapping] = resolved
        local_workspace_mappings.add(mapping)

    try:
        si_parts = urlsplit(config.inference.url)
        si_port = si_parts.port
    except ValueError:
        si_parts = None
        si_port = None
    if si_parts is None or si_parts.scheme not in ("http", "https") or not si_parts.hostname:
        errors.append(
            f"[inference].url invalid: {_redact_url_userinfo(config.inference.url)!r}"
        )
    elif si_parts.username is not None or si_parts.password is not None:
        errors.append("[inference].url must not contain inline credentials")
    elif si_port is None:
        errors.append("[inference].url must include an explicit port")
    elif si_parts.query or si_parts.fragment:
        errors.append("[inference].url must not contain a query or fragment")
    elif not config.inference.allow_remote and not _is_loopback_host(si_parts.hostname):
        errors.append(
            f"[inference].url host {si_parts.hostname!r} is not loopback and "
            "allow_remote is false (remote-inference consent gate)"
        )
    elif not _is_loopback_host(si_parts.hostname) and si_parts.scheme != "https":
        errors.append(
            "[inference].url remote Sonder Inference must use https so prompts "
            "and embeddings are protected in transit"
        )
    if not 1 <= config.inference.max_inflight <= 16:
        errors.append("[inference].max_inflight must be within 1..16")
    if config.inference.startup_timeout_seconds < 1:
        errors.append("[inference].startup_timeout_seconds must be >= 1")
    if config.ollama.startup_timeout_seconds < 1:
        errors.append("[ollama].startup_timeout_seconds must be >= 1")
    if config.inference.request_timeout_seconds < 1:
        errors.append("[inference].request_timeout_seconds must be >= 1")
    import math as _math
    if (not _math.isfinite(config.inference.health_ttl_seconds)
            or config.inference.health_ttl_seconds <= 0):
        errors.append("[inference].health_ttl_seconds must be a positive finite number")
    if (not _math.isfinite(config.inference.health_timeout_seconds)
            or not (0 < config.inference.health_timeout_seconds <= 6.0)):
        errors.append("[inference].health_timeout_seconds must be within (0, 6]")
    if (not _math.isfinite(config.inference.health_stale_seconds)
            or not (0 <= config.inference.health_stale_seconds <= 3600.0)):
        errors.append("[inference].health_stale_seconds must be within 0..3600")
    if config.inference.api_key_file:
        if any(ord(c) < 32 or ord(c) == 127 for c in config.inference.api_key_file):
            errors.append("[inference].api_key_file must not contain control characters")
        else:
            parsed_key = sonder_paths.try_parse_local_root(
                config.inference.api_key_file, expand_user=True
            )
            if parsed_key is None or parsed_key.is_symlink() or not parsed_key.is_file():
                errors.append("[inference].api_key_file must name an existing non-symlink absolute file")

    for cidr in config.ollama.trusted_origins:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            errors.append(
                f"[ollama].trusted_origins entry invalid CIDR: {cidr!r}"
            )

    effective_remote_allowed = config.inference.allow_remote or config.ollama.allow_remote

    try:
        parts = urlsplit(config.ollama.url)
        ollama_port = parts.port
    except ValueError:
        parts = None
        ollama_port = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        errors.append(f"[ollama].url invalid: {_redact_url_userinfo(config.ollama.url)!r}")
    elif parts.username is not None or parts.password is not None:
        errors.append("[ollama].url must not contain inline credentials")
    elif ollama_port is None:
        errors.append("[ollama].url must include an explicit port")
    elif parts.path not in ("", "/") or parts.query or parts.fragment:
        errors.append("[ollama].url must be an origin without a path, query, or fragment")
    elif not effective_remote_allowed and not _is_loopback_host(_canonical_client_host(parts.hostname)):
        errors.append(
            f"[ollama].url host {parts.hostname!r} is not loopback and "
            "allow_remote is false (remote-Ollama consent gate)"
        )
    elif (
        not _is_loopback_host(_canonical_client_host(parts.hostname))
        and parts.scheme != "https"
    ):
        errors.append(
            "[ollama].url remote Ollama must use https so prompts and "
            "embeddings are protected in transit"
        )

    if config.ollama.ca_bundle:
        parsed_ca = sonder_paths.try_parse_local_root(
            config.ollama.ca_bundle, expand_user=True
        )
        if parsed_ca is None:
            errors.append("[ollama].ca_bundle must be an absolute path")
        else:
            is_junction = getattr(os.path, "isjunction", None)
            ca_unsafe = False
            for ancestor in (*reversed(parsed_ca.parents), parsed_ca):
                if ancestor.parent == ancestor:
                    continue
                try:
                    is_link = ancestor.is_symlink() or (
                        is_junction is not None and is_junction(ancestor)
                    )
                except OSError:
                    ca_unsafe = True
                    break
                if is_link:
                    try:
                        sonder_paths._strip_extended_or_refuse_prefixed(os.readlink(ancestor))
                    except (OSError, ValueError):
                        ca_unsafe = True
                        break
            if ca_unsafe:
                errors.append("[ollama].ca_bundle must be an absolute local path")
            else:
                try:
                    resolved_ca = parsed_ca.resolve(strict=False)
                except (OSError, RuntimeError):
                    errors.append("[ollama].ca_bundle must be an absolute local path")
                else:
                    if sonder_paths.try_parse_local_root(str(resolved_ca), expand_user=False) is None:
                        errors.append("[ollama].ca_bundle must be an absolute local path")
                    elif not resolved_ca.is_file():
                        errors.append("[ollama].ca_bundle must name an existing regular file")

    canonical_primary = _canonical_ollama_origin(config.ollama.url)
    canonical_inference = _canonical_ollama_origin(config.inference.url)
    primary_origins = {
        origin for origin in (canonical_primary, canonical_inference) if origin is not None
    }
    canonical_workers: list[str] = []
    for worker in config.ollama.workers:
        try:
            worker_parts = urlsplit(worker)
            worker_port = worker_parts.port
        except ValueError:
            errors.append(f"[ollama].workers entry {_redact_url_userinfo(worker)!r} is malformed")
            continue
        if worker_parts.scheme not in ("http", "https"):
            errors.append("[ollama].workers entries must use http or https")
            continue
        if (
            worker_parts.username is not None
            or worker_parts.password is not None
        ):
            errors.append("[ollama].workers entries must not contain inline credentials")
            continue
        if not worker_parts.hostname or worker_port is None:
            errors.append(
                f"[ollama].workers entry {_redact_url_userinfo(worker)!r} must include a host and explicit port"
            )
            continue
        if worker_parts.path not in ("", "/") or worker_parts.query or worker_parts.fragment:
            errors.append(
                "[ollama].workers entries must be origins without paths, queries, or fragments"
            )
            continue
        if not _is_loopback_host(worker_parts.hostname):
            if not effective_remote_allowed:
                errors.append(
                    "[ollama].workers remote entries require the remote-Ollama consent gate"
                )
            elif worker_parts.scheme != "https":
                errors.append("[ollama].workers remote entries must use https")
        canonical_worker = _canonical_ollama_origin(worker)
        if canonical_worker is not None:
            canonical_workers.append(canonical_worker)

    roster_primary = canonical_inference or canonical_primary
    canonical_origins = (
        {roster_primary} if roster_primary is not None else set()
    )
    for canonical_worker in canonical_workers:
        if canonical_worker in primary_origins:
            errors.append(
                "[ollama].workers contains a worker that duplicates primary "
                "after canonical normalization"
            )
        elif canonical_worker in canonical_origins:
            errors.append(
                "[ollama].workers contains a duplicate canonical worker origin"
            )
        else:
            canonical_origins.add(canonical_worker)
    if (
        config.ollama.worker_pool_max_workers >= 1
        and len(canonical_origins) > config.ollama.worker_pool_max_workers
    ):
        errors.append(
            "[ollama].worker_pool_max_workers limits the primary-plus-worker "
            "roster to %d unique origins"
            % config.ollama.worker_pool_max_workers
        )
    for name in (
        "worker_pool_max_workers",
        "worker_max_inflight",
        "worker_queue_depth",
        "worker_capability_probe_parallelism",
        "worker_capability_probe_batch_size",
        "worker_status_page_size",
        "worker_admission_timeout_ms",
        "worker_failure_threshold",
        "worker_cooldown_seconds",
        "worker_capability_ttl_seconds",
        "worker_probe_timeout_ms",
    ):
        if getattr(config.ollama, name) < 1:
            errors.append(f"[ollama].{name} must be >= 1")
    worker_upper_bounds = {
        "worker_pool_max_workers": 256,
        "worker_max_inflight": 64,
        "worker_queue_depth": 4096,
        "worker_capability_probe_parallelism": 8,
        "worker_capability_probe_batch_size": 128,
        "worker_status_page_size": 128,
        "worker_admission_timeout_ms": 60_000,
        "worker_failure_threshold": 100,
        "worker_cooldown_seconds": 3600,
        "worker_capability_ttl_seconds": 86_400,
        "worker_probe_timeout_ms": 30_000,
    }
    for name, maximum in worker_upper_bounds.items():
        if getattr(config.ollama, name) > maximum:
            errors.append(f"[ollama].{name} must be <= {maximum}")

    compute = config.compute
    if not 1 <= compute.snapshot_ttl_seconds <= 3_600:
        errors.append("[compute].snapshot_ttl_seconds must be within 1..3600")
    if not 1 <= compute.probe_timeout_ms <= 30_000:
        errors.append("[compute].probe_timeout_ms must be within 1..30000")
    if len(compute.nodes) > 15:
        errors.append("[compute].nodes supports at most 15 remote nodes")
    node_ids = [node.node_id for node in compute.nodes]
    if compute.node_id in node_ids:
        errors.append("[compute].node_id must differ from remote node identities")
    if len(node_ids) != len(set(node_ids)):
        errors.append("[compute].nodes contains duplicate node identities")
    if compute.nodes and not _has_minimum_api_key(api_key):
        errors.append(
            "[compute].nodes requires SONDER_API_KEY of at least "
            f"{MIN_API_KEY_LENGTH} characters for authenticated remote compute"
        )
    for index, node in enumerate(compute.nodes):
        where = f"[compute].nodes[{index}]"
        if not compute.allow_remote:
            errors.append(f"{where} requires [compute].allow_remote=true")
        unknown_workloads = sorted(set(node.workloads) - _COMPUTE_WORKLOADS)
        if unknown_workloads:
            errors.append(f"{where}.workloads contains unknown workload values: {unknown_workloads}")
        unknown_capabilities = sorted(
            set(node.capabilities) - _COMPUTE_CAPABILITIES
        )
        if unknown_capabilities:
            errors.append(
                f"{where}.capabilities contains unknown capability values: {unknown_capabilities}"
            )
        if not node.workloads:
            errors.append(f"{where}.workloads must not be empty")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", node.node_id):
            errors.append(f"{where}.id must be a bounded stable identity")
        try:
            origin = urlsplit(node.origin)
            port = origin.port
        except ValueError:
            origin = None
            port = None
        if (
            origin is None
            or origin.scheme.lower() != "https"
            or not origin.hostname
            or port is None
        ):
            errors.append(f"{where}.origin must be an HTTPS origin with an explicit port")
        elif origin.username is not None or origin.password is not None:
            errors.append(f"{where}.origin must not contain inline credentials")
        elif origin.path not in ("", "/") or origin.query or origin.fragment:
            errors.append(f"{where}.origin must not include a path, query, or fragment")
        if (
            isinstance(node.preference_weight, bool)
            or not isinstance(node.preference_weight, (int, float))
            or not math.isfinite(float(node.preference_weight))
            or not -100 <= float(node.preference_weight) <= 100
        ):
            errors.append(f"{where}.preference_weight must be between -100 and 100")
        if any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", item)
            for item in node.workspace_mappings
        ):
            errors.append(f"{where}.workspace_mappings contains an invalid identity")
    if not isinstance(compute.worker_host_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", compute.worker_host_id
    ):
        errors.append("[compute].worker_host_id must be a bounded stable identity")
    for key, minimum, maximum in (
        ("worker_memory_budget_bytes", 0, 1 << 50),
        ("worker_max_jobs", 1, 1024),
        ("worker_reservation_seconds", 1, 300),
        ("max_input_staging_bytes", 1, 1 << 40),
        ("max_input_spool_bytes", 1, 1 << 40),
        ("max_artifact_spool_bytes", 1, 1 << 40),
        ("max_artifact_spool_jobs", 1, 4096),
        ("artifact_retention_seconds", 1, 30 * 86400),
        ("min_disk_headroom_bytes", 1, 1 << 40),
    ):
        value = getattr(compute, key)
        if key == "worker_memory_budget_bytes" and value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            errors.append(f"[compute].{key} must be within {minimum}..{maximum}")
    if (type(compute.max_input_staging_bytes) is int
            and type(compute.max_input_spool_bytes) is int
            and compute.max_input_staging_bytes > compute.max_input_spool_bytes):
        errors.append("[compute].max_input_staging_bytes exceeds max_input_spool_bytes")
    job_ids = [job.job_id for job in compute.jobs]
    if len(job_ids) != len(set(job_ids)):
        errors.append("[compute].jobs contains duplicate job identities")
    for index, job in enumerate(compute.jobs):
        where = f"[compute].jobs[{index}]"
        if job.memory_reservation_bytes is not None and (
            isinstance(job.memory_reservation_bytes, bool)
            or not isinstance(job.memory_reservation_bytes, int)
            or not 1 <= job.memory_reservation_bytes <= 1 << 50
        ):
            errors.append(f"{where}.memory_reservation_bytes must be within 1..2^50")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", job.job_id):
            errors.append(f"{where}.id must be a bounded stable identity")
        try:
            if job.workload not in _COMPUTE_WORKLOADS:
                raise ValueError
            if job.workload == "inference":
                errors.append(f"{where}.workload inference remains owned by the model gateway")
        except ValueError:
            errors.append(f"{where}.workload contains an unknown workload")
        if (
            not job.program
            or len(job.program) > 4096
            or "\x00" in job.program
            or not (
                PurePosixPath(job.program).is_absolute()
                or PureWindowsPath(job.program).is_absolute()
            )
        ):
            errors.append(f"{where}.program must be an absolute bounded path")
        if len(job.fixed_args) > 64 or any(
            len(value) > 4096 or "\x00" in value for value in job.fixed_args
        ):
            errors.append(f"{where}.fixed_args exceeds its bound")
        if len(job.environment_allowlist) > 32 or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value)
            for value in job.environment_allowlist
        ):
            errors.append(f"{where}.environment_allowlist is invalid")
        if any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
            for value in job.workspace_mappings
        ):
            errors.append(f"{where}.workspace_mappings contains an invalid workspace identity")
        # compute.jobs is the local worker's catalog even when the controller
        # is also allowed to place work on remote nodes.
        unknown_local_mappings = sorted(
            set(job.workspace_mappings) - local_workspace_mappings
        )
        if unknown_local_mappings:
            errors.append(
                f"{where}.workspace_mappings is not available locally: "
                f"{unknown_local_mappings}; configure matching [state].workspace_roots"
            )
        if job.argument_policy not in {
            "none",
            "bounded",
            "relative-paths-and-test-selectors",
        }:
            errors.append(f"{where}.argument_policy is invalid")
        if job.memory_limit_bytes is not None and not 1 <= job.memory_limit_bytes <= 1 << 50:
            errors.append(f"{where}.memory_limit_bytes must be within 1..2^50")
        if len(job.artifact_paths) > 256:
            errors.append(f"{where}.artifact_paths exceeds its bound")
        for value in job.artifact_paths:
            normalized = value.replace("\\", "/")
            path = PurePosixPath(normalized)
            if (
                not value
                or len(value) > 4096
                or "\x00" in value
                or normalized.startswith("/")
                or not path.parts
                or ".." in path.parts
                or ":" in path.parts[0]
            ):
                errors.append(f"{where}.artifact_paths contains an invalid relative artifact")
                break
        option_groups = (
            job.allowed_flags,
            job.allowed_bounded_options,
            job.allowed_relative_path_options,
        )
        if any(
            not re.fullmatch(r"--?[A-Za-z0-9][A-Za-z0-9_-]{0,63}", option)
            for group in option_groups
            for option in group
        ):
            errors.append(f"{where} contains an invalid allowed option name")
        if any(
            set(left) & set(right)
            for group_index, left in enumerate(option_groups)
            for right in option_groups[group_index + 1:]
        ):
            errors.append(f"{where} assigns more than one policy to an option")

    for name in ("model_generations", "http_requests", "tool_processes",
                 "fleet_workers", "autopilot_runs", "training_jobs",
                 "queue_depth"):
        if getattr(config.capacity, name) < 1:
            errors.append(f"[capacity].{name} must be >= 1")
    for name, limit in (
        ("delegation_max_children", 8), ("delegation_max_depth", 2),
        ("delegation_max_concurrency", 8), ("delegation_max_steps", 256),
        ("delegation_max_output_tokens", 64_000), ("delegation_max_wall_seconds", 14_400),
    ):
        value = getattr(config.capacity, name)
        if type(value) is not int or not 1 <= value <= limit:
            errors.append(f"[capacity].{name} must be an integer within 1..{limit}")
    if config.server.owner_max_inflight < 0:
        errors.append("[server].owner_max_inflight must be >= 0")

    obs = config.observability
    if obs.log_format not in ("json", "text"):
        errors.append(f"[observability].log_format invalid: {obs.log_format!r}")
    if obs.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        errors.append(f"[observability].log_level invalid: {obs.log_level!r}")
    if obs.audit_retention_days < 1:
        errors.append("[observability].audit_retention_days must be >= 1")
    if not obs.metrics_path.startswith("/"):
        errors.append("[observability].metrics_path must start with '/'")
    if not 1 <= obs.live_export_max_subscribers <= LIVE_EXPORT_MAX_SUBSCRIBERS_LIMIT:
        errors.append(
            "[observability].live_export_max_subscribers must be within 1..%d"
            % LIVE_EXPORT_MAX_SUBSCRIBERS_LIMIT
        )
    for origin in obs.live_export_origins:
        if origin == "*" or not re.fullmatch(r"[a-z][a-z0-9+.-]*://(?!:)[^/\s]+", origin):
            errors.append(
                "[observability].live_export_origins entries must be exact "
                "origins (scheme://host[:port]), not %r" % origin
            )

    if config.backup.enabled and config.backup.target:
        if not Path(config.backup.target).expanduser().is_absolute():
            errors.append(
                f"[backup].target must be an absolute path: {config.backup.target!r}"
            )
    for name in ("retention_daily", "retention_weekly", "retention_monthly"):
        if getattr(config.backup, name) < 1:
            errors.append(f"[backup].{name} must be >= 1")


def web_app_root(config: "SonderConfig") -> Path:
    """Where the Flutter web bundle lives: ``[server].web_app_dir`` or
    ``<state home>/web_app`` (published by ``scripts/build_web_app.py``)."""
    configured = (config.server.web_app_dir or "").strip()
    if configured:
        return Path(configured)
    home = (config.state.home or "").strip()
    return (Path(home) if home else sonder_paths.default_home()) / "web_app"


def _parse_workspace_roots(config: SonderConfig, errors: list[str]) -> SonderConfig:
    """Parse every ``[state].workspace_roots`` entry once, after all sources merged.

    Each entry (from the TOML file, ``SONDER_FILE_ROOTS`` or a command-line
    override) goes through the shared policy-root parser: an extended-length
    local prefix is stripped, and a UNC / device / NT-namespace spelling, a
    relative path (``~`` is not expanded here), or a drive or filesystem root
    is refused. A refused entry is
    an error, so the load fails closed; it is never dropped silently and never
    replaced by another source's roots. The parser is lexical, so a refused
    spelling reaches no ``resolve()`` or ``stat()`` (no SMB connection is opened).
    Consumers of ``config.state.workspace_roots`` therefore see only absolute,
    local, normalised paths.
    """
    parsed: list[str] = []
    for root in config.state.workspace_roots:
        if not isinstance(root, str):
            errors.append("[state].workspace_roots entries must be strings")
            continue
        try:
            parsed.append(str(parse_policy_root(root, expand_user=False)))
        except PolicyRootError as exc:
            errors.append(f"[state].workspace_roots entry refused ({exc}): {root!r}")
    return replace(config, state=replace(config.state, workspace_roots=tuple(parsed)))


def load_config(
    toml_path: str | os.PathLike | None = None,
    *,
    secrets_path: str | os.PathLike | None = None,
    env: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> SonderConfig:
    """Load, merge, and validate configuration; raise ConfigError on any fault.

    ``overrides`` carries explicit command-line values (highest precedence)
    as flat dotted keys, e.g. ``{"server.port": "12000"}``.
    """
    errors: list[str] = []
    sources: list[str] = ["defaults"]
    private_source_paths: list[str] = []
    config = SonderConfig()
    inf_startup_explicit = False
    ollama_startup_explicit = False

    if toml_path is not None:
        path = Path(toml_path)
        private_source_paths.append(str(path.resolve()))
        try:
            with path.open("rb") as fh:
                raw = tomllib.load(fh)
        except FileNotFoundError:
            raise ConfigError([f"configuration file not found: {path}"]) from None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError([f"{path}: TOML parse error: {exc}"]) from None
        except UnicodeDecodeError:
            raise ConfigError([f"{path}: TOML parse error: not valid UTF-8"]) from None
        except IsADirectoryError:
            raise ConfigError([f"configuration path is a directory: {path}"]) from None
        except OSError as exc:
            raise ConfigError([
                f"configuration file unreadable: {path} ({exc.strerror or type(exc).__name__})"
            ]) from None
        _walk_toml_for_secrets(raw, "", errors)
        sources.append(str(path))
        for key, value in raw.items():
            if key == "schema_version":
                if isinstance(value, int) and not isinstance(value, bool):
                    config = replace(config, schema_version=value)
                else:
                    errors.append("schema_version must be an integer")
            elif key == "profile":
                if isinstance(value, str):
                    config = replace(config, profile=value)
                else:
                    errors.append("profile must be a string")
            elif key == "memory_replication":
                if isinstance(value, dict):
                    config = replace(
                        config,
                        memory_replication=_apply_memory_replication_section(
                            config.memory_replication, value, errors,
                        ),
                    )
                else:
                    errors.append("[memory_replication] must be a table")
            elif key in _SECTION_TYPES:
                if isinstance(value, dict):
                    if key == "inference" and "startup_timeout_seconds" in value:
                        inf_startup_explicit = True
                    elif key == "ollama" and "startup_timeout_seconds" in value:
                        ollama_startup_explicit = True
                    config = replace(
                        config,
                        **{
                            key: _apply_section(
                                getattr(config, key), key, value, errors
                            )
                        },
                    )
                else:
                    errors.append(f"[{key}] must be a table")
            elif key == "compute":
                if isinstance(value, dict):
                    config = replace(
                        config,
                        compute=_apply_compute_section(config.compute, value, errors),
                    )
                else:
                    errors.append("[compute] must be a table")
            else:
                top_keys = (
                    "schema_version", "profile", "memory_replication", "compute",
                    *_SECTION_TYPES.keys(),
                )
                errors.append(
                    f"unknown top-level key {key!r}{_suggest_name(key, top_keys)}"
                )

    merged_env: dict[str, str] = {}
    if secrets_path is not None:
        spath = Path(secrets_path)
        private_source_paths.append(str(spath.resolve()))
        if not spath.exists():
            errors.append(f"secrets file not found: {spath}")
        elif not spath.is_file():
            errors.append(f"secrets path is not a regular file: {spath}")
        else:
            if os.name == "posix":
                mode = spath.stat().st_mode & 0o777
                if mode & 0o077:
                    errors.append(
                        f"secrets file {spath} must not be group/world "
                        f"accessible (mode is {oct(mode)})"
                    )
            try:
                merged_env.update(parse_env_file(spath))
                sources.append(str(spath))
            except ConfigError as exc:
                errors.extend(exc.errors)
            except OSError as exc:
                errors.append(
                    f"secrets file unreadable: {spath} "
                    f"({exc.strerror or type(exc).__name__})"
                )

    process_env = dict(os.environ) if env is None else dict(env)
    merged_env.update(process_env)
    if any(k.startswith(("SONDER_", "OLLAMA_")) for k in process_env):
        sources.append("environment")
    config = _apply_environment(config, merged_env, errors)

    if overrides:
        sources.append("command-line")
        if "inference.startup_timeout_seconds" in overrides:
            inf_startup_explicit = True
        if "ollama.startup_timeout_seconds" in overrides:
            ollama_startup_explicit = True
        config = _apply_overrides(config, overrides, errors)

    if ollama_startup_explicit and not inf_startup_explicit:
        logging.getLogger(__name__).warning(
            "Using deprecated [ollama].startup_timeout_seconds=%d; "
            "set [inference].startup_timeout_seconds instead",
            config.ollama.startup_timeout_seconds,
        )
        config = replace(
            config,
            inference=replace(
                config.inference,
                startup_timeout_seconds=config.ollama.startup_timeout_seconds,
            ),
        )
    elif (
        ollama_startup_explicit
        and inf_startup_explicit
        and config.ollama.startup_timeout_seconds != config.inference.startup_timeout_seconds
    ):
        logging.getLogger(__name__).warning(
            "Ignoring deprecated [ollama].startup_timeout_seconds=%d; "
            "using [inference].startup_timeout_seconds=%d",
            config.ollama.startup_timeout_seconds,
            config.inference.startup_timeout_seconds,
        )

    # Check the final effective listener host, including the highest-precedence
    # CLI overrides. Otherwise an exact unsafe acknowledgement plus
    # --host=0.0.0.0 could evade the lab's stricter loopback-only rule.
    lab_error = unsafe_lab_policy.validation_error(merged_env, host=config.server.host)
    if not lab_error:
        # The raw environment is not the whole story: a config file or a
        # command-line override can enable cloud models or point [ollama].url
        # at a remote host, and the runtime exports those *effective* values
        # as SONDER_ALLOW_CLOUD/OLLAMA_HOST only after validation.  Judge the
        # resolved settings too, so this check can only add refusals.
        effective_env = dict(merged_env)
        if config.features.cloud:
            effective_env["SONDER_ALLOW_CLOUD"] = "1"
        effective_env["SONDER_INFERENCE_BASE_URL"] = config.inference.url
        effective_env["OLLAMA_HOST"] = config.ollama.url
        if config.inference.private_workers:
            effective_env["SONDER_INFERENCE_PRIVATE_WORKERS"] = config.inference.private_workers
        lab_error = unsafe_lab_policy.validation_error(
            effective_env, host=config.server.host
        )
    if lab_error:
        errors.append(lab_error)

    if not config.state.home:
        config = replace(
            config, state=replace(config.state, home=str(sonder_paths.default_home()))
        )
    parsed_home = sonder_paths.try_parse_local_root(config.state.home, expand_user=True)
    if parsed_home is not None:
        config = replace(config, state=replace(config.state, home=str(parsed_home)))

    # A trailing '/' or an upper-case scheme/host is the same origin; spell
    # it the browser's way (with a WARNING) instead of refusing to start.
    config = replace(config, observability=replace(
        config.observability,
        live_export_origins=normalize_origins(
            config.observability.live_export_origins,
            setting="[observability].live_export_origins",
        ),
    ))
    errors.extend(_rpc_sharding_errors(merged_env))
    # After TOML, environment and overrides are merged and before _validate
    # resolves any root.
    config = _parse_workspace_roots(config, errors)
    _validate(config, errors)
    if errors:
        raise ConfigError(errors)
    if config.inference.api_key_file:
        private_source_paths.append(str(Path(config.inference.api_key_file).resolve()))
    if config.ollama.ca_bundle:
        private_source_paths.append(str(Path(config.ollama.ca_bundle).resolve()))
    if config.app_control.catalog_file:
        private_source_paths.append(str(Path(config.app_control.catalog_file).resolve()))
    if config.child_storage.binding_file:
        private_source_paths.append(str(Path(config.child_storage.binding_file).resolve()))
    return replace(config, sources=tuple(sources), private_source_paths=tuple(dict.fromkeys(private_source_paths)))


_OVERRIDE_PATTERN = re.compile(r"^[a-z_]+\.[a-z_]+$")
_OVERRIDE_TRUE = frozenset({"1", "true", "yes", "on"})
_OVERRIDE_FALSE = frozenset({"0", "false", "no", "off"})


def _override_bool(raw_value: str) -> bool:
    normalized = raw_value.strip().lower()
    if normalized in _OVERRIDE_TRUE:
        return True
    if normalized in _OVERRIDE_FALSE:
        return False
    raise ValueError("not a boolean")


def _apply_overrides(
    config: SonderConfig, overrides: dict[str, str], errors: list[str]
) -> SonderConfig:
    for dotted, raw_value in overrides.items():
        if not _OVERRIDE_PATTERN.match(dotted):
            errors.append(f"invalid override key {dotted!r} (expected section.key)")
            continue
        section_name, key = dotted.split(".", 1)
        if section_name not in _SECTION_TYPES:
            errors.append(
                f"invalid override section {section_name!r}"
                f"{_suggest_name(section_name, _SECTION_TYPES)}"
            )
            continue
        section = getattr(config, section_name)
        if not hasattr(section, key):
            valid_keys = [f.name for f in fields(_SECTION_TYPES[section_name])]
            matches = (
                difflib.get_close_matches(key, sorted(valid_keys), n=3, cutoff=0.6)
                if len(key) <= 128 and len(valid_keys) <= 256
                else []
            )
            hint = (
                f" (did you mean: {', '.join(f'{section_name}.{m}' for m in matches)}?)"
                if matches else ""
            )
            errors.append(f"invalid override key {dotted!r}{hint}")
            continue
        current = getattr(section, key)
        expected_hint = "expected string"
        try:
            if isinstance(current, bool):
                expected_hint = "expected bool (true/false/1/0/yes/no/on/off)"
                # Explicit operator input is exact: the lenient environment
                # reading turned any typo (``maybe``) into ``false``.
                value: object = _override_bool(raw_value)
            elif isinstance(current, int):
                expected_hint = "expected int"
                value = int(raw_value)
            elif isinstance(current, float):
                expected_hint = "expected finite float"
                value = float(raw_value)
                if not math.isfinite(value):
                    raise ValueError("non-finite float")
            elif isinstance(current, tuple):
                expected_hint = "expected comma-separated list"
                value = tuple(
                    part.strip() for part in raw_value.split(",") if part.strip()
                )
            else:
                value = raw_value
        except ValueError:
            errors.append(
                f"override {dotted!r} has invalid value {raw_value!r} ({expected_hint})"
            )
            continue
        config = replace(
            config, **{section_name: replace(section, **{key: value})}
        )
    return config
