"""Sonder Inference (``sonder-infer serve``) as a ModelGateway provider.

Sonder Inference serves an OpenAI-compatible subset plus Sonder extensions
over local HTTP (Inference ADR-020, API version 1).  This adapter reuses the
:class:`OpenAICompatibleGateway` transport -- one HTTP client, one error
taxonomy -- and adds what that generic peer cannot know:

* **Discovery.** ``SONDER_INFERENCE_BASE_URL``, else the ``url`` field of a
  ``serve --ready-file`` named by ``SONDER_INFERENCE_READY_FILE``, else
  ``http://127.0.0.1:11437``.  All configuration is read lazily per call.
* **Consent.** Loopback needs nothing.  A non-loopback endpoint needs
  ``SONDER_ALLOW_REMOTE_INFERENCE=1``, ``https://`` and an API key, *and* an
  OperationContext that allows prompts to leave the machine; anything else is
  refused before a byte is sent.  ``0.0.0.0``/``::`` are bind addresses, so
  they are rewritten to the matching loopback address (Inference's Host check
  rejects them otherwise).
* **Pre-send classification.** :class:`SonderInferenceUnreachable` is raised
  only when the request provably did not execute: connection refused, an
  unresolvable host, cached health that is not ready, or HTTP 503 with code
  ``not_ready``.  It keeps the ``DEPENDENCY_UNAVAILABLE`` code so session
  capture records it like every other provider outage.  Timeouts, 4xx, 500
  and 503 ``backend_unavailable`` are never "unreachable": the request may
  have run and must not be replayed elsewhere.
* **Transport.** Requests go straight to the configured endpoint: HTTP(S)
  proxy settings from the environment or the OS are ignored, redirects are
  never followed (a 3xx is an error), and every exchange -- connect, headers
  and body -- is bounded by one wall-clock budget rather than a per-socket
  timeout, so a peer that trickles bytes cannot hold a probe or a turn open.
* **Version.** The API major version must be 1, read from the health
  document and from the ``sonder.api_version`` body field when present (the
  shared transport cannot read response headers).
* **Health, identity and status** for doctor, the ecosystem route and the
  Flutter card: :meth:`capability_health`, :meth:`backend_identity` and
  :meth:`provider_status`.  None of them generates.
* **Embeddings & reranking.** Capability-gated ``/v1/embeddings`` and
  ``/v1/rerank`` execution with explicit model selection, index preservation,
  bounded batching, and host-admission integration.
"""
from __future__ import annotations

import http.client
import io
import ipaddress
import json
import logging
import math
import numbers
import os
import random as random_module
import re
import secrets
import socket
import ssl  # noqa: F401  (tests patch ssl through this module)
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Any, Sequence, TypeVar
from urllib.parse import quote, urlsplit, urlunsplit

from ...application.chat import stream_sink
from ...application.chat.provider_bridge import UnsupportedProviderFeature
from ...application.context import (
    OperationContext,
    current_operation_context,
    current_task_id,
    local_owner_context,
)
from ...application.observability.prediction_reprompt_status import scrub_doctor_text
from ...application.observability.trace_context import child_context, format_traceparent
from ...application.ports.code_infill import (
    DEFAULT_INFILL_MAX_TOKENS,
    DEFAULT_INFILL_TIER,
    MAX_INFILL_AFFIX_CHARS,
    CodeInfillRequest,
    CodeInfillResponse,
    normalize_infill_extra,
)
from ...application.model_batching import (
    MAX_BATCH_REQUESTS,
    MAX_BATCH_WORKERS,
    generate_batch_with_plan,
    plan_model_request_batch,
    request_disables_cache_retention,
)
from ...application.ports.model_gateway import (
    Embedding,
    ModelBatchOutcome,
    ModelRequest,
    ModelResponse,
    RerankScore,
    optional_token_count,
    require_model_text,
)
from ...application.ports.model_gateway_contract import Capability, CapabilityHealth
from ...application.session.provider_attempts import report_provider_retry
from .log_safe import redact_url, urlsplit_or_none
from .si_text_capture import ENV_ALLOW_TEXT_CAPTURE, NO_CAPTURE_HEADER, no_capture_headers
from ...domain.common.errors import (
    Cancelled,
    CapacityExceeded,
    DeadlineExceeded,
    DependencyUnavailable,
    Forbidden,
    InvalidInput,
    SonderError,
)
from ...domain.inference_profiles import (
    CATALOG_ABSENT,
    CATALOG_ERROR,
    CATALOG_OK,
    LaunchProfileCatalog,
    parse_health_gpus,
    parse_launch_profile_models,
)
from ...domain.model_capabilities import (
    GATEWAY_CAPABILITY_CHAT,
    GATEWAY_CAPABILITY_EMBEDDINGS,
    GATEWAY_CAPABILITY_FIXED_ENDPOINT,
)
from ...domain.routing.backend_conformance import BackendIdentity
from ...domain.routing.node_health_gate import (
    NodeHealthBaseline,
    NodeHealthGate,
)
from ...domain.routing.prefix_locality import (
    DEFAULT_GROUP_MIN_PREFIX_CHARS,
    DEFAULT_MAX_LOCALITY_ENTRIES,
    LocalityMatch,
    PrefixLocalityTable,
    digest_key_parts,
    score_endpoint_completion,
)
from ...platform.child_environment_policy import unsafe_child_secret_name
from ...platform.metrics import default_registry
from ..model_request_admission import HostModelRequestAdmission
from ..observability import activity_tracker
from ..provider_bindings import PROVIDER_TIERS
import sonder_runtime.adapters.inference.launch_profile_cache as launch_profile_cache
from .exchange_transport import (
    DEFAULT_TIMEOUT_SECONDS,
    DETAIL_LIMIT,  # noqa: F401  (re-exported)
    ERROR_BODY_LIMIT,
    RESPONSE_BODY_LIMIT,
    _ACTIVE_CANCELLATION,
    _TRUST,  # noqa: F401  (re-exported)
    _BudgetedHTTPHandler,
    _BudgetedHTTPSHandler,
    _CompositeCancellation,
    _ExchangeBudget,
    _NoRedirect,
    _bounded,
    _cancellation_scope,
    _cancelled_quietly,
    _error_document_fields,
    _is_cancelled,  # noqa: F401  (re-exported)
    _read_bounded,
    _tls_context,  # noqa: F401  (re-exported)
    connect_timeout_scope,
    trust_scope,
)
from .openai_compat_gateway import (
    GET_BODY_LIMIT,
    OpenAICompatibleConfig,
    OpenAICompatibleGateway,
    ResidencyProbe,
    shared_https_context,  # noqa: F401  (re-exported)
)
from .request_tuning import thinking_supported, tune_request
from .si_infill import (
    COMPLETIONS_PATH,
    FIM_MARKERS,
    INFILL_PATH,
    V1_INFILL_PATH,
    build_completions_payload,
    build_infill_payload,
    parse_completions_response,
    parse_infill_response,
    suffix_unsupported,
)
from .si_response_meta import (
    WarningDeduper,
    complete_counts_from_total,
    has_empty_content_at_length_signal,
    parse_si_meta,
    resolve_empty_content_at_length_text,
)
from .sse_stream import StreamErrorEvent, post_streaming, stall_limits
from .telemetry import from_openai_compatible

logger = logging.getLogger(__name__)

PROVIDER_ID = "sonder_inference"
PROVIDER_LABEL = "sonder-inference"
API_VERSION = 1
IDENTITY_SCHEMA = "sonder.inference.identity/1"
PLAN_SCHEMA = "sonder.inference.plan/1"
PLAN_PATH = "/v1/sonder/plan"
SCORE_PATH = "/v1/score"
DETOKENIZE_PATH = "/v1/detokenize"
KV_PREFIX_REVOKE_PATH = "/v1/sonder/kv-prefix/revoke"
KV_PREFIX_INSPECT_PATH = "/v1/sonder/kv-prefix/inspect"
W2_REPACK_PLAN_PATH = "/v1/sonder/w2-repack/plan"
KV_PREFIX_INSPECT_SCHEMA = "sonder.runtime.kv_prefix_inspect/1"
KV_PREFIX_INSPECT_RECEIPT_SCHEMA = "sonder.inference.kv_prefix_inspect_receipt/1"
W2_REPACK_PLAN_REQUEST_SCHEMA = "sonder.runtime.w2_repack_plan_request/1"
W2_REPACK_PLAN_RECEIPT_SCHEMA = "sonder.inference.w2_repack_plan_receipt/1"
_LOOPBACK_RECEIPT_BODY_LIMIT = 4096
_KV_INSPECT_MAX_DFT_BYTES = 8 * 1024 * 1024
_KV_INSPECT_MAX_MTP_LEN = 65536
_W2_PLAN_MAX_BLOCKS = 16_777_216
_JS_MAX_SAFE_INT = (1 << 53) - 1
_HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}\Z")
_W2_PLAN_REASON_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
_W2_REASON_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r")"
)
_KV_INSPECT_ZERO_ON_MISS_KEYS = (
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "pin_count",
)
_KV_INSPECT_RECEIPT_KEYS = frozenset({
    "ok",
    "schema",
    "found",
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "soft_lease_active",
    "pin_count",
    "pinned_entries",
})
_W2_PLAN_RECEIPT_KEYS = frozenset({
    "ok",
    "schema",
    "format",
    "blocks",
    "had32_groups",
    "execution_tier",
    "meets_2048_floor",
    "igpu_isolated_verified",
    "training_active",
    "estimated_ccd1_us",
    "estimated_igpu_us",
    "reason",
})
_KV_INSPECT_INT_KEYS = (
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "pin_count",
    "pinned_entries",
)
PLAN_TIMEOUT_SECONDS = 5.0
DETOKENIZE_TIMEOUT_SECONDS = 2.0
KV_PREFIX_REVOKE_TIMEOUT_SECONDS = 0.5
MAX_SCORE_PAIRS = 256
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_PLAN_PROFILE_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
DEFAULT_BASE_URL = "http://127.0.0.1:11437"
DEFAULT_MODEL = "default"
# Streaming stall limits sit inside the total budget above.  0 disables a
# limit, and both default to disabled: Sonder Inference may legitimately send
# no bytes while it prefills a very long prompt on a slow model (nothing
# documents a keep-alive cadence), so no idle value is safe to impose.
DEFAULT_STREAM_IDLE_SECONDS = 0.0
DEFAULT_STREAM_FIRST_CONTENT_SECONDS = 0.0
# Zero inherits the ordinary call ceiling. A longer stream opts into a
# rolling model-progress limit while retaining a finite outer deadline.
DEFAULT_STREAM_TOTAL_SECONDS = 0.0
MAX_STREAM_STALL_SECONDS = 86_400.0
DEFAULT_HEALTH_TTL_SECONDS = 5.0
HEALTH_PROBE_TIMEOUT_SECONDS = 5.0
# Cold ``/v1/sonder/identity`` streams a SHA-256 over the GGUF file and primes
# platform GPU inventory on the first call after startup, which can exceed the
# health probe budget while TCP connection establishment remains tightly bounded.
IDENTITY_COLD_TIMEOUT_SECONDS = 30.0
# Status/display reads should not stall on a cold SHA-256 identity probe.
IDENTITY_DISPLAY_TIMEOUT_SECONDS = 2.0
# ``/v1/models`` launch-profile metadata is optional display and routing
# data; a slow endpoint must not hold a status read or a chat turn long.
MODELS_PROBE_TIMEOUT_SECONDS = 2.0
DEFAULT_HEALTH_STALE_SECONDS = 120.0
BUSY_RETRY_SECONDS = 5.0
# A ``preempted`` answer (HTTP 503, or a mid-stream error event) means a
# higher-priority request took the slot; the same request is simply re-sent.
PREEMPT_MAX_RETRIES = 3
PREEMPT_RETRY_MIN_SECONDS = 0.25
PREEMPT_RETRY_MAX_SECONDS = 5.0
PREEMPT_RETRY_DEFAULT_SECONDS = 1.0
# Fraction of the clamped delay added at most as jitter, so victims preempted
# together do not all re-send at the same instant.
PREEMPT_RETRY_JITTER_FRACTION = 0.25
# A re-send needs at least this much deadline left after the wait.
RETRY_MIN_BUDGET_SECONDS = 1.0
READY_FILE_LIMIT = 65_536
# The only host names Inference's Host check accepts on a loopback bind
# (contract 2.3); any other loopback alias would be refused with 403.
ACCEPTED_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

ENV_BASE_URL = "SONDER_INFERENCE_BASE_URL"
ENV_MODEL = "SONDER_INFERENCE_MODEL"
ENV_EMBED_MODEL = "SONDER_INFERENCE_EMBED_MODEL"
ENV_RERANK_MODEL = "SONDER_INFERENCE_RERANK_MODEL"
ENV_TIER_MODELS = "SONDER_INFERENCE_TIER_MODELS"
ENV_API_KEY = "SONDER_INFERENCE_API_KEY"
ENV_API_KEY_FILE = "SONDER_INFERENCE_API_KEY_FILE"
ENV_ALLOW_REMOTE = "SONDER_ALLOW_REMOTE_INFERENCE"
ENV_READY_FILE = "SONDER_INFERENCE_READY_FILE"
ENV_TIMEOUT = "SONDER_INFERENCE_TIMEOUT_SECONDS"
ENV_STREAM_TOTAL = "SONDER_INFERENCE_STREAM_TOTAL_TIMEOUT_SECONDS"
ENV_STREAM_IDLE = "SONDER_INFERENCE_STREAM_IDLE_TIMEOUT_SECONDS"
ENV_STREAM_FIRST_CONTENT = "SONDER_INFERENCE_STREAM_FIRST_CONTENT_TIMEOUT_SECONDS"
ENV_HEALTH_TTL = "SONDER_INFERENCE_HEALTH_TTL_SECONDS"
ENV_HEALTH_TIMEOUT = "SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS"
ENV_HEALTH_STALE = "SONDER_INFERENCE_HEALTH_STALE_SECONDS"
ENV_FALLBACK = "SONDER_INFERENCE_FALLBACK"
ENV_PRIVATE_WORKERS = "SONDER_INFERENCE_PRIVATE_WORKERS"
ENV_MAX_INFLIGHT = "SONDER_INFERENCE_MAX_INFLIGHT"
ENV_NATIVE_TOOLS = "SONDER_INFERENCE_NATIVE_TOOLS"
ENV_NODE_HEALTH_BASELINES = "SONDER_NODE_HEALTH_BASELINES"
_NODE_BASELINE_KEYS = frozenset({
    "spec_bandwidth_gbps",
    "active_bytes_per_token",
    "baseline_tg_tps",
    "baseline_pp_tps",
    "expected_pcie_gen",
    "expected_pcie_width",
    "expect_rebar",
    "max_baseline_context_tokens",
})
_MAX_NODE_BASELINES_BYTES = 32_768
_MAX_NODE_BASELINES_ENTRIES = 64
LATENCY_EWMA_ALPHA = 0.3
MAX_PRIVATE_WORKERS = 8
MAX_WORKER_INFLIGHT = 16
MAX_TOOLS_PER_REQUEST = 128
MAX_RESPONSE_TOOL_CALLS = 64
MIN_WORKER_TOKEN_LENGTH = 16
PRIVATE_WORKERS_LIMIT = 16_384
NATIVE_TOOL_MARKERS = frozenset({"tool_calling", "tools", "native_tools"})
STRUCTURED_OUTPUT_MARKERS = frozenset({"structured_output", "response_format", "json_schema"})
LOGPROBS_MARKERS = frozenset({"logprobs", "token_logprobs"})
EMBEDDING_MARKERS = frozenset({"embeddings", "embedding"})
RERANK_MARKERS = frozenset({"rerank", "reranking", "cross_encoder"})
MAX_TOP_LOGPROBS = 20
MAX_EMBED_INPUTS = 256
DEFAULT_RERANK_BATCH_SIZE = 32
MAX_RERANK_BATCH_SIZE = 128
MAX_RERANK_DOCUMENTS = 1024
_CHAR_PER_TOKEN_ESTIMATE = 4
_DEFAULT_EXPECTED_DECODE_TOKENS = 128
_MAX_EXPECTED_DECODE_TOKENS = 2048
_EMPTY_LOCALITY_MATCH = LocalityMatch(0.0, 0.0, 0.0, 0.0, False, 0.0, 0.0)
NATIVE_TOOLS_REFUSAL = (
    "native tool calls are not supported by this sonder-inference endpoint: "
    "the worker does not advertise 'tool_calling' or 'tools' "
    "(upgrade sonder-inference or set %s=on if it honours OpenAI tools)"
    % ENV_NATIVE_TOOLS
)
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_TOOL_FLAG_ON = frozenset({"1", "on", "true", "yes"})
_MAX_DEADLINE_MS = 2**31 - 1  # Inference rejects larger X-Sonder-Deadline-Ms values
_TOOL_FLAG_OFF = frozenset({"0", "off", "false", "no"})
_TOKEN_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}\Z")
_WORKER_KEYS = frozenset({"url", "ca_bundle", "token_env", "max_inflight"})

# Pinned by the ecosystem contract (section 3.4): correlation ids outside this
# alphabet are omitted rather than rewritten, because Inference rejects them.
CORRELATION_VALUE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
WORKLOAD_BY_SOURCE = MappingProxyType({
    "http": "interactive_user",
    "repl": "interactive_user",
    "mcp": "owner_orchestrator",
    "worker": "implementation_worker",
    "system": "maintenance",
})
TELEMETRY_PATHS = MappingProxyType({
    "discovery_url": "/.well-known/sonder-telemetry",
    "sse_url": "/v1/telemetry/sse",
    "ndjson_url": "/v1/telemetry/ndjson",
})
CAPABILITIES = frozenset({GATEWAY_CAPABILITY_CHAT, GATEWAY_CAPABILITY_FIXED_ENDPOINT})
STATUS_KEYS = (
    "provider", "state", "healthy", "checked_at", "detail", "capabilities",
    "base_url", "base_url_source", "version", "api_version", "models", "synthetic", "identity",
    "telemetry", "fallback", "fallback_count", "tier_models",
    "busy", "workers", "tier_context", "node_health", "prefix_locality",
    "batch_coalescing",
)
_ALLOWED_BASE_URL_SOURCES = frozenset({"env", "ready_file", "default", "private_worker"})
_PROCESS_COALESCING_LOCK = threading.Lock()
_PROCESS_GATEWAY_OBSERVED = False
_PROCESS_LAST_BATCH_COALESCING: dict[str, object] | None = None


def get_process_gateway_coalescing() -> tuple[bool, dict[str, object] | None]:
    """Return ``(has_gateway, last_batch_coalescing)`` for this process."""
    with _PROCESS_COALESCING_LOCK:
        snap = (
            dict(_PROCESS_LAST_BATCH_COALESCING)
            if isinstance(_PROCESS_LAST_BATCH_COALESCING, dict)
            else None
        )
        return _PROCESS_GATEWAY_OBSERVED, snap


def reset_process_gateway_coalescing_for_tests() -> None:
    """Reset process-level gateway coalescing tracking (tests only)."""
    global _PROCESS_GATEWAY_OBSERVED, _PROCESS_LAST_BATCH_COALESCING
    with _PROCESS_COALESCING_LOCK:
        _PROCESS_GATEWAY_OBSERVED = False
        _PROCESS_LAST_BATCH_COALESCING = None

_BIND_ADDRESS_REWRITES = {"0.0.0.0": "127.0.0.1", "::": "::1"}
_MODEL_ID = re.compile(r"[^\s]{1,128}\Z")
_LATEST_SUFFIX = ":latest"
_FALLBACK_STABLE_ALIAS = "sonder:latest"


def _strip_latest(name: str) -> str:
    """``name`` without one trailing ``:latest`` (any case), original case kept."""
    if name.casefold().endswith(_LATEST_SUFFIX):
        return name[: -len(_LATEST_SUFFIX)]
    return name


def configured_stable_alias() -> str:
    """The runtime's Ollama-only stable alias (model lists ``stable_alias``)."""
    try:
        from ..model_lists import load as load_model_lists

        alias = str(load_model_lists().values["stable_alias"] or "").strip()
    except Exception:
        alias = ""
    return alias or _FALLBACK_STABLE_ALIAS


def is_stable_alias(model: object, alias: str | None = None) -> bool:
    """True when ``model`` is the stable alias, with or without ``:latest``."""
    if not isinstance(model, str):
        return False
    wanted = _strip_latest((alias or configured_stable_alias()).strip()).casefold()
    return bool(wanted) and _strip_latest(model.strip()).casefold() == wanted


def si_wire_model_id(model: str, served_ids: Collection[str] | None = None) -> str:
    """Id to send Sonder Inference for ``model``.

    SI serves a model under the exact id it was started with and does not strip
    Ollama's ``:latest``. An id that SI lists verbatim is kept; otherwise one
    trailing ``:latest`` is dropped (SI ids never carry Ollama tags).
    """
    name = model.strip()
    if not name.casefold().endswith(_LATEST_SUFFIX):
        return name
    if served_ids and name in served_ids:
        return name
    return _strip_latest(name)


def si_served_model(model: object) -> str:
    """Id Sonder Inference serves for the runtime's Ollama-style ``model``.

    The stable alias is Ollama-only, so it maps to the configured SI model.
    Never raises: an unreadable config sends ``default`` for the alias.
    """
    name = str(model or "").strip()
    if not name:
        return name
    if is_stable_alias(name):
        try:
            return config_from_env(os.environ).model
        except Exception:
            return DEFAULT_MODEL
    return si_wire_model_id(name)


def body_with_served_model(body: object) -> object:
    """``body`` with a string ``model`` mapped through :func:`si_served_model`."""
    if isinstance(body, dict) and isinstance(body.get("model"), str):
        body["model"] = si_served_model(body["model"])
    return body


# Ollama option name -> OpenAI/Sonder request field.  Only options that the
# caller actually set are forwarded; Inference applies its own defaults.
_FORWARDED_OPTIONS = {
    "temperature": "temperature",
    "top_p": "top_p",
    "top_k": "top_k",
    "min_p": "min_p",
    "typical_p": "typical_p",
    "seed": "seed",
    "presence_penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty",
    "repeat_penalty": "repeat_penalty",
    "repeat_last_n": "repeat_last_n",
    "num_ctx": "num_ctx",
    "num_predict": "max_tokens",
    "max_tokens": "max_tokens",
}
_INTEGER_OPTIONS = frozenset({"top_k", "seed", "repeat_last_n", "num_ctx", "num_predict", "max_tokens"})
# Requests this gateway always refuses locally (legacy functions and Ollama schema
# format).  OpenAI ``tools``, ``tool_choice``, ``response_format``, ``logprobs``
# and ``embeddings`` are validated locally and gated on advertised server capability.
_UNSUPPORTED_OPTIONS = ("format", "functions")
from .si_chat_codec import _encode_image_content_parts


class _IdentityFlight:
    """Single-flight coordination state for one ``(base_url, model)`` identity probe."""

    __slots__ = ("event", "display_only", "observation", "error")

    def __init__(self, *, display_only: bool) -> None:
        self.event = threading.Event()
        self.display_only = display_only
        self.observation: IdentityObservation | None = None
        self.error: BaseException | None = None


class SonderInferenceUnreachable(DependencyUnavailable):
    """Sonder Inference provably did not execute the request.

    Raised only for: connection refused, an unresolvable host, cached health
    that is not ready, HTTP 503 ``not_ready``, or a proxy 503
    ``upstream_unreachable`` carrying ``X-Sonder-Proxy-Upstream: unreachable``
    (the proxy could not dial the upstream).  It is the sole trigger for the
    fail-closed Ollama fallback (a proxy dial failure on the primary included),
    and keeps ``DEPENDENCY_UNAVAILABLE`` as
    its code so evidence capture treats it as an ordinary provider outage.

    ``reason`` is the short cause ("connection refused") and ``summary`` the
    one-line operator statement without remediation; ``str()`` is the full
    message with the fix.
    """

    kind = "provider_unavailable"

    def __init__(self, message: str, *, reason: str | None = None,
                 summary: str | None = None, timed_out: bool = False) -> None:
        super().__init__(message)
        self.reason = reason or message
        self.summary = summary or message
        # The readiness probe timed out: the endpoint may just be saturated,
        # so placement never cascades this onto an endpoint with no free slot.
        self.timed_out = bool(timed_out)


class SonderInferenceBusyTimeout(DependencyUnavailable):
    """A backend read timeout; retry here once, never on another provider."""

    kind = "busy_timeout"


class SonderInferencePreempted(DependencyUnavailable):
    """The request was preempted by higher-priority work on a healthy endpoint.

    Never ``SonderInferenceUnreachable`` (no provider fallback: the endpoint is
    up) and never ``SonderInferenceOverloaded`` (placement would move the
    request away from its prefix cache).  ``retry_after`` is the endpoint's
    ``Retry-After`` in seconds when it sent a usable one; ``mid_stream`` is
    true when the error arrived on an already-accepted stream (chat path: only
    after a delta was delivered; Responses client: every in-stream error frame),
    so replaying could duplicate output; ``retries`` is how many re-sends were made before this
    error was raised.
    """

    kind = "preempted"

    def __init__(self, message: str, *, retry_after: float | None = None,
                 mid_stream: bool = False, retries: int = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.mid_stream = bool(mid_stream)
        self.retries = int(retries)


class SonderInferenceOverloaded(CapacityExceeded):
    """The endpoint reported ``overloaded`` (HTTP 503, or HTTP 429).

    A 429 ``overloaded`` is either the queue-full rejection (nothing executed)
    or the engine-scheduler rejection, which may follow prefill but delivered
    no output; both are retried elsewhere on purpose.

    Still a ``CapacityExceeded`` (never the Ollama fallback); with private
    workers, placement may move it to an endpoint that has a free slot.
    """

    kind = "provider_unavailable"


@dataclass(frozen=True)
class SonderInferenceResponse(ModelResponse):
    """Additive provider measurements without changing other gateways' DTOs."""

    timings: Mapping[str, int | float] | None = None
    finish_reason: str | None = None
    # Scheme and host of the endpoint that served it, when private workers
    # are configured (never a path, query or credential).
    endpoint: str | None = None
    # Normalized OpenAI tool calls returned by a tool-capable worker, or None.
    tool_calls: tuple[Mapping[str, object], ...] | None = None
    # OpenAI-format token logprobs returned when requested, or None.
    logprobs: Mapping[str, object] | None = None
    # Sonder-Inference's own ``sonder.request_id`` for this exchange (bounded,
    # safe id string) so a runtime turn can be joined to SI's logs.
    upstream_request_id: str | None = None


def _native_tools_flag(env: Mapping[str, str] | None) -> str:
    source = os.environ if env is None else env
    raw = str(source.get(ENV_NATIVE_TOOLS, "") or "").strip().lower() or "auto"
    if raw in _TOOL_FLAG_ON:
        return "on"
    if raw in _TOOL_FLAG_OFF:
        return "off"
    if raw == "auto":
        return "auto"
    raise InvalidInput("%s must be auto, on or off, got %r" % (ENV_NATIVE_TOOLS, raw))


def _capability_names(value: object) -> set[str]:
    if isinstance(value, Mapping):
        return {str(item).strip().lower() for item, enabled in value.items() if enabled}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {item.strip().lower() for item in value if isinstance(item, str)}
    return set()


def _reject_nonfinite_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def _is_printable_ascii_bounded(value: object, *, max_len: int = 128) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= max_len
        and all(0x20 <= ord(ch) <= 0x7E for ch in value)
    )


def _is_valid_nonneg_us(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and fval >= 0.0


def _validate_kv_prefix_inspect_receipt(doc: object) -> dict[str, object] | None:
    if not isinstance(doc, dict) or set(doc.keys()) != _KV_INSPECT_RECEIPT_KEYS:
        return None
    if doc.get("ok") is not True or doc.get("schema") != KV_PREFIX_INSPECT_RECEIPT_SCHEMA:
        return None
    found = doc.get("found")
    soft_lease = doc.get("soft_lease_active")
    if type(found) is not bool or type(soft_lease) is not bool:
        return None
    ints: dict[str, int] = {}
    for key in _KV_INSPECT_INT_KEYS:
        val = doc.get(key)
        if type(val) is not int or not (0 <= val <= _JS_MAX_SAFE_INT):
            return None
        ints[key] = val
    if ints["dft_state_blob_bytes"] > _KV_INSPECT_MAX_DFT_BYTES:
        return None
    if ints["mtp_pending_h_len"] > _KV_INSPECT_MAX_MTP_LEN:
        return None
    if ints["dft_state_blob_bytes"] + ints["mtp_pending_h_len"] * 4 > ints["payload_bytes"]:
        return None
    if not found and (soft_lease or any(ints[k] != 0 for k in _KV_INSPECT_ZERO_ON_MISS_KEYS)):
        return None
    return {
        "schema": KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
        "found": found,
        "payload_bytes": ints["payload_bytes"],
        "dft_state_blob_bytes": ints["dft_state_blob_bytes"],
        "mtp_pending_h_len": ints["mtp_pending_h_len"],
        "token_count": ints["token_count"],
        "reuse_count": ints["reuse_count"],
        "soft_lease_active": soft_lease,
        "pin_count": ints["pin_count"],
        "pinned_entries": ints["pinned_entries"],
    }


def _validate_w2_repack_plan_receipt(doc: object) -> dict[str, object] | None:
    if not isinstance(doc, dict) or set(doc.keys()) != _W2_PLAN_RECEIPT_KEYS:
        return None
    if doc.get("ok") is not True or doc.get("schema") != W2_REPACK_PLAN_RECEIPT_SCHEMA:
        return None
    fmt = doc.get("format")
    if fmt not in ("pq2_0", "q4_0"):
        return None
    blocks = doc.get("blocks")
    had32_groups = doc.get("had32_groups")
    if type(blocks) is not int or not (0 <= blocks <= _W2_PLAN_MAX_BLOCKS):
        return None
    expected_groups = blocks * 4 if fmt == "pq2_0" else blocks
    if type(had32_groups) is not int or had32_groups != expected_groups:
        return None
    tier = doc.get("execution_tier")
    if tier not in ("CPU_CCD1_AVX2", "IGPU_RDNA2_AUX"):
        return None
    meets_floor = doc.get("meets_2048_floor")
    igpu_verified = doc.get("igpu_isolated_verified")
    training_active = doc.get("training_active")
    if (
        type(meets_floor) is not bool
        or type(igpu_verified) is not bool
        or type(training_active) is not bool
    ):
        return None
    if meets_floor != (had32_groups >= 2048):
        return None
    if (training_active or not meets_floor or not igpu_verified) and tier != "CPU_CCD1_AVX2":
        return None
    est_ccd1 = doc.get("estimated_ccd1_us")
    est_igpu = doc.get("estimated_igpu_us")
    if not _is_valid_nonneg_us(est_ccd1) or not _is_valid_nonneg_us(est_igpu):
        return None
    assert isinstance(est_ccd1, (int, float)) and isinstance(est_igpu, (int, float))
    reason = doc.get("reason")
    if (
        not isinstance(reason, str)
        or not _W2_PLAN_REASON_RE.fullmatch(reason)
        or _W2_REASON_SECRET_RE.search(reason) is not None
    ):
        return None
    return {
        "schema": W2_REPACK_PLAN_RECEIPT_SCHEMA,
        "format": fmt,
        "blocks": blocks,
        "had32_groups": had32_groups,
        "execution_tier": tier,
        "meets_2048_floor": meets_floor,
        "igpu_isolated_verified": igpu_verified,
        "training_active": training_active,
        "estimated_ccd1_us": float(est_ccd1),
        "estimated_igpu_us": float(est_igpu),
        "reason": reason,
    }


def _document_advertises_markers(
    document: Mapping[str, object] | None,
    markers: frozenset[str],
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises any marker in *markers*."""
    if not isinstance(document, Mapping):
        return False
    containers: list[Mapping[str, object]] = [document]
    extension = document.get("sonder")
    if isinstance(extension, Mapping):
        containers.append(extension)
    for container in containers:
        if (_capability_names(container.get("features")) & markers
                or _capability_names(container.get("capabilities")) & markers):
            return True
    backends_raw = document.get("backends")
    backends = [entry for entry in backends_raw if isinstance(entry, Mapping)] if isinstance(backends_raw, list) else []
    models_raw = document.get("models")
    models = [entry for entry in models_raw if isinstance(entry, Mapping)] if isinstance(models_raw, list) else []
    if model is not None:
        matched_model: Mapping[str, object] | None = None
        if model == DEFAULT_MODEL:
            matched_model = next((entry for entry in models if entry.get("default") is True), None)
        else:
            matched_model = next((entry for entry in models if entry.get("id") == model), None)
        if matched_model is not None:
            model_caps = _capability_names(matched_model.get("capabilities"))
            if model_caps:
                return bool(model_caps & markers)
            backend_name = matched_model.get("backend")
            if isinstance(backend_name, str) and backend_name:
                matching_backends = [b for b in backends if b.get("name") == backend_name]
                if matching_backends:
                    return any(
                        b.get("available") is not False
                        and bool(_capability_names(b.get("capabilities")) & markers)
                        for b in matching_backends
                    )
    for backend in backends:
        if (backend.get("available") is not False
                and _capability_names(backend.get("capabilities")) & markers):
            return True
    if model is None:
        for entry in models:
            if _capability_names(entry.get("capabilities")) & markers:
                return True
    return False


def native_tools_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises native tool calling.

    Honours ``SONDER_INFERENCE_NATIVE_TOOLS`` (``auto`` | ``on`` | ``off``).
    Under ``auto`` (the default), fails closed unless the server advertises one
    of :data:`NATIVE_TOOL_MARKERS` (e.g. ``tool_calling`` in
    ``backends[].capabilities`` from Sonder-Inference PR #96, or in top-level /
    ``sonder`` ``features``/``capabilities`` or ``models[].capabilities``).
    """
    mode = _native_tools_flag(env)
    if mode != "auto":
        return mode == "on"
    return _document_advertises_markers(document, NATIVE_TOOL_MARKERS, model=model)


def structured_output_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises ``response_format`` support."""
    return _document_advertises_markers(document, STRUCTURED_OUTPUT_MARKERS, model=model)


def logprobs_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises token ``logprobs``."""
    return _document_advertises_markers(document, LOGPROBS_MARKERS, model=model)


def embeddings_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises ``/v1/embeddings``."""
    return _document_advertises_markers(document, EMBEDDING_MARKERS, model=model)


def rerank_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises ``/v1/rerank``."""
    return _document_advertises_markers(document, RERANK_MARKERS, model=model)


def fim_supported(
    document: Mapping[str, object] | None,
    *,
    model: str | None = None,
) -> bool:
    """Whether a ``sonder-inference`` health document advertises ``fim`` (code infill)."""
    return _document_advertises_markers(document, FIM_MARKERS, model=model)


def _normalize_tools(raw: object) -> list[dict[str, object]] | None:
    """Validate and clone OpenAI ``tools`` definitions before any network I/O."""
    if raw in (None, False, "", [], {}):
        return None
    if not isinstance(raw, (list, tuple)):
        raise InvalidInput("option 'tools' must be a list of OpenAI function tool definitions")
    if len(raw) > MAX_TOOLS_PER_REQUEST:
        raise InvalidInput(
            "option 'tools' exceeds maximum of %d definitions" % MAX_TOOLS_PER_REQUEST
        )
    normalized: list[dict[str, object]] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw):
        where = "option 'tools[%d]'" % idx
        if not isinstance(entry, Mapping):
            raise InvalidInput("%s must be an object" % where)
        if entry.get("type") != "function":
            raise InvalidInput("%s.type must be 'function'" % where)
        fn = entry.get("function")
        if not isinstance(fn, Mapping):
            raise InvalidInput("%s.function must be an object" % where)
        name = fn.get("name")
        if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
            raise InvalidInput(
                "%s.function.name must be 1-128 characters of [A-Za-z0-9_.-]" % where
            )
        if name in seen_names:
            raise InvalidInput("%s duplicates tool name %r" % (where, name))
        seen_names.add(name)
        clean_fn: dict[str, object] = {"name": name}
        desc = fn.get("description")
        if desc is not None:
            if not isinstance(desc, str):
                raise InvalidInput("%s.function.description must be a string" % where)
            clean_fn["description"] = desc
        params = fn.get("parameters")
        if params is not None:
            if not isinstance(params, Mapping):
                raise InvalidInput("%s.function.parameters must be a JSON Schema object" % where)
            try:
                clean_fn["parameters"] = json.loads(json.dumps(dict(params), allow_nan=False))
            except (TypeError, ValueError, RecursionError) as exc:
                raise InvalidInput("%s.function.parameters must be JSON-serializable" % where) from exc
        strict = fn.get("strict")
        if strict is not None:
            if not isinstance(strict, bool):
                raise InvalidInput("%s.function.strict must be a boolean" % where)
            clean_fn["strict"] = strict
        normalized.append({"type": "function", "function": clean_fn})
    return normalized


def _normalize_tool_choice(
    raw: object, tools: list[dict[str, object]] | None,
) -> str | dict[str, object] | None:
    """Validate and clone OpenAI ``tool_choice`` against ``tools``."""
    if raw in (None, False, "", {}):
        return None
    tool_names = {
        str(fn["name"])
        for item in (tools or ())
        if isinstance(fn := item.get("function"), Mapping) and isinstance(fn.get("name"), str)
    }
    if isinstance(raw, str):
        if raw not in ("auto", "none", "required"):
            raise InvalidInput(
                "option 'tool_choice' must be 'auto', 'none', 'required', or a function object"
            )
        if raw == "required" and not tool_names:
            raise InvalidInput("option 'tool_choice' value 'required' requires at least one tool")
        return raw
    if isinstance(raw, Mapping):
        if raw.get("type") != "function":
            raise InvalidInput("option 'tool_choice'.type must be 'function'")
        fn = raw.get("function")
        if not isinstance(fn, Mapping):
            raise InvalidInput("option 'tool_choice'.function must be an object")
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            raise InvalidInput("option 'tool_choice'.function.name must be a non-empty string")
        if name not in tool_names:
            raise InvalidInput(
                "option 'tool_choice' function %r is not defined in tools" % name
            )
        return {"type": "function", "function": {"name": name}}
    raise InvalidInput(
        "option 'tool_choice' must be 'auto', 'none', 'required', or a function object"
    )


def _normalize_message_tool_calls(raw: object, *, msg_index: int) -> list[dict[str, object]]:
    """Normalize assistant history ``tool_calls`` to strict OpenAI wire shape."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise InvalidInput("history message %d tool_calls must be a non-empty list" % msg_index)
    normalized: list[dict[str, object]] = []
    for tc_idx, item in enumerate(raw):
        where = "history message %d tool_calls[%d]" % (msg_index, tc_idx)
        if not isinstance(item, Mapping):
            raise InvalidInput("%s must be an object" % where)
        tc_type = item.get("type", "function")
        if tc_type is not None and tc_type != "function":
            raise InvalidInput("%s.type must be 'function'" % where)
        raw_id = item.get("id")
        if raw_id is not None and not isinstance(raw_id, str):
            raise InvalidInput("%s.id must be a string" % where)
        tc_id = (
            raw_id.strip()
            if isinstance(raw_id, str) and raw_id.strip()
            else "call_hist_%d_%d" % (msg_index, tc_idx)
        )
        fn = item.get("function")
        if not isinstance(fn, Mapping):
            raise InvalidInput("%s.function must be an object" % where)
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            raise InvalidInput("%s.function.name must be a non-empty string" % where)
        raw_args = fn.get("arguments")
        if raw_args is None:
            args_str = "{}"
        elif isinstance(raw_args, str):
            args_str = raw_args
        elif isinstance(raw_args, Mapping):
            try:
                args_str = json.dumps(
                    dict(raw_args), ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                )
            except (TypeError, ValueError, RecursionError) as exc:
                raise InvalidInput("%s.function.arguments must be JSON-serializable" % where) from exc
        else:
            raise InvalidInput("%s.function.arguments must be a JSON string or object" % where)
        normalized.append({
            "id": tc_id,
            "type": "function",
            "function": {"name": name.strip(), "arguments": args_str},
        })
    return normalized


def _extract_response_tool_calls(
    data: dict,
    *,
    tools: list[dict[str, object]] | None = None,
    tool_choice: str | dict[str, object] | None = None,
) -> tuple[dict[str, object], ...] | None:
    """Validate and extract OpenAI ``choices[0].message.tool_calls``.

    Fails closed with :class:`DependencyUnavailable` if the server returns
    unsolicited tool calls (``tools`` absent or ``tool_choice == "none"``),
    exceeds :data:`MAX_RESPONSE_TOOL_CALLS`, names an undeclared tool,
    violates a forced function ``tool_choice``, or emits malformed/NaN
    arguments.
    """
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict) or "tool_calls" not in message or message["tool_calls"] is None:
        return None
    raw = message["tool_calls"]
    if not isinstance(raw, list):
        raise DependencyUnavailable("sonder-inference returned invalid tool_calls")
    if not raw:
        return None
    if not tools or tool_choice == "none":
        raise DependencyUnavailable(
            "sonder-inference returned unsolicited tool_calls when tools were not permitted"
        )
    if len(raw) > MAX_RESPONSE_TOOL_CALLS:
        raise DependencyUnavailable(
            "sonder-inference returned more than %d tool_calls" % MAX_RESPONSE_TOOL_CALLS
        )
    allowed_names = {
        str(fn["name"])
        for item in tools
        if isinstance(fn := item.get("function"), Mapping) and isinstance(fn.get("name"), str)
    }
    forced_name: str | None = None
    if isinstance(tool_choice, Mapping):
        tc_fn = tool_choice.get("function")
        if isinstance(tc_fn, Mapping) and isinstance(tc_fn.get("name"), str):
            forced_name = tc_fn["name"]
    calls: list[dict[str, object]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise DependencyUnavailable("sonder-inference returned an invalid tool call entry")
        tc_type = item.get("type", "function")
        if tc_type is not None and tc_type != "function":
            raise DependencyUnavailable("sonder-inference returned an unsupported tool call type")
        raw_id = item.get("id")
        if raw_id is not None and not isinstance(raw_id, str):
            raise DependencyUnavailable("sonder-inference returned an invalid tool call id")
        tc_id = (
            raw_id.strip()
            if isinstance(raw_id, str) and raw_id.strip()
            else "call_%d" % idx
        )
        fn = item.get("function")
        if not isinstance(fn, dict):
            raise DependencyUnavailable("sonder-inference returned a tool call without a function")
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            raise DependencyUnavailable("sonder-inference returned a tool call without a name")
        clean_name = name.strip()
        if clean_name not in allowed_names:
            raise DependencyUnavailable(
                "sonder-inference returned tool call for undeclared tool %r" % clean_name
            )
        if forced_name is not None and clean_name != forced_name:
            raise DependencyUnavailable(
                "sonder-inference returned tool call %r instead of forced tool %r"
                % (clean_name, forced_name)
            )
        raw_args = fn.get("arguments")
        if raw_args is None:
            args_str = "{}"
        elif isinstance(raw_args, str):
            args_str = raw_args
        elif isinstance(raw_args, Mapping):
            try:
                args_str = json.dumps(
                    dict(raw_args), ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                )
            except (TypeError, ValueError, RecursionError) as exc:
                raise DependencyUnavailable(
                    "sonder-inference returned non-serializable tool call arguments"
                ) from exc
        else:
            raise DependencyUnavailable("sonder-inference returned invalid tool call arguments")
        calls.append({
            "id": tc_id,
            "type": "function",
            "function": {"name": clean_name, "arguments": args_str},
        })
    return tuple(calls)


def _normalize_response_format(raw: object) -> dict[str, object] | None:
    """Validate and normalize OpenAI ``response_format`` before any network I/O."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise InvalidInput("option 'response_format' must be an object")
    fmt_type = raw.get("type")
    if fmt_type not in ("text", "json_object", "json_schema"):
        raise InvalidInput(
            "option 'response_format.type' must be 'text', 'json_object', or 'json_schema'"
        )
    if fmt_type in ("text", "json_object"):
        return {"type": str(fmt_type)}
    js = raw.get("json_schema")
    if not isinstance(js, Mapping):
        raise InvalidInput("option 'response_format.json_schema' must be an object")
    clean_js: dict[str, object] = {}
    if "name" in js and js["name"] is not None:
        if not isinstance(js["name"], str) or not js["name"].strip():
            raise InvalidInput("option 'response_format.json_schema.name' must be a non-empty string")
        clean_js["name"] = js["name"].strip()
    if "strict" in js and js["strict"] is not None:
        if type(js["strict"]) is not bool:
            raise InvalidInput("option 'response_format.json_schema.strict' must be a boolean")
        clean_js["strict"] = js["strict"]
    schema = js.get("schema")
    if not isinstance(schema, Mapping):
        raise InvalidInput("option 'response_format.json_schema.schema' must be a JSON Schema object")
    try:
        clean_js["schema"] = json.loads(json.dumps(dict(schema), allow_nan=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidInput("option 'response_format.json_schema.schema' must be valid JSON") from exc
    return {"type": "json_schema", "json_schema": clean_js}


def _normalize_logprobs_options(
    raw_logprobs: object,
    raw_top_logprobs: object,
) -> tuple[bool | None, int | None]:
    """Validate OpenAI ``logprobs`` and ``top_logprobs`` options before network I/O."""
    if raw_logprobs is None:
        logprobs: bool | None = None
    elif type(raw_logprobs) is not bool:
        raise InvalidInput("option 'logprobs' must be a boolean")
    else:
        logprobs = raw_logprobs

    if raw_top_logprobs is None:
        top_logprobs: int | None = None
    else:
        if type(raw_top_logprobs) is not int or not (0 <= raw_top_logprobs <= MAX_TOP_LOGPROBS):
            raise InvalidInput(
                "option 'top_logprobs' must be an integer in [0, %d]" % MAX_TOP_LOGPROBS
            )
        if logprobs is not True:
            raise InvalidInput("option 'top_logprobs' requires option 'logprobs=True'")
        top_logprobs = raw_top_logprobs
    return logprobs, top_logprobs


def _valid_logprob_entry(entry: object) -> bool:
    if not isinstance(entry, Mapping):
        return False
    token = entry.get("token")
    logprob = entry.get("logprob")
    if not isinstance(token, str):
        return False
    if (
        isinstance(logprob, bool)
        or not isinstance(logprob, (int, float))
        or not math.isfinite(float(logprob))
    ):
        return False
    top_entries = entry.get("top_logprobs")
    if top_entries is not None:
        if not isinstance(top_entries, list):
            return False
        for candidate in top_entries:
            if not isinstance(candidate, Mapping) or not isinstance(candidate.get("token"), str):
                return False
            cand_lp = candidate.get("logprob")
            if (
                isinstance(cand_lp, bool)
                or not isinstance(cand_lp, (int, float))
                or not math.isfinite(float(cand_lp))
            ):
                return False
    return True


def _extract_response_logprobs(data: Mapping[str, object]) -> dict[str, object] | None:
    """Validate and extract OpenAI ``choices[0].logprobs`` when present."""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    raw_lp = choices[0].get("logprobs")
    if raw_lp is None:
        return None
    if not isinstance(raw_lp, Mapping):
        raise DependencyUnavailable("sonder-inference returned an invalid logprobs object")
    content = raw_lp.get("content")
    if content is not None:
        if not isinstance(content, list) or not all(_valid_logprob_entry(item) for item in content):
            raise DependencyUnavailable("sonder-inference returned invalid logprobs entries")
    return dict(raw_lp)


# -- transport ---------------------------------------------------------------
#
# One exchange = one request and its bounded response.  The stdlib urllib
# stack is kept (so HTTP errors keep the shape the shared gateway maps), but
# built per exchange without ProxyHandler input from the environment, without
# redirect following, and with a watchdog that shuts the socket down when the
# exchange's wall-clock budget is spent.


def _exchange(
    method: str, url: str, headers: Mapping[str, str], data: bytes | None,
    timeout: float, limit: int,
) -> tuple[int, bytes, Mapping[str, str] | None]:
    """Run one direct, non-redirected, wall-clock-bounded HTTP exchange.

    Returns ``(status, body, None)`` for a 2xx response and
    ``(status, error body, headers)`` otherwise.  Raises ``Cancelled`` when the
    enclosing cancellation scope's token is cancelled (before the send, or
    mid-exchange: the watcher closes the socket), ``TimeoutError`` when the
    budget is spent, ``DependencyUnavailable`` for a malformed or oversized
    HTTP response, and the usual ``URLError``/``OSError`` for transport
    failures before a response (refused, unresolvable, ...).
    """
    budget_seconds = float(timeout) if timeout else DEFAULT_TIMEOUT_SECONDS
    if _cancelled_quietly(_ACTIVE_CANCELLATION.get()):
        raise Cancelled("sonder-inference exchange cancelled before send")
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    with _ExchangeBudget(budget_seconds) as budget:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            _BudgetedHTTPHandler(budget), _BudgetedHTTPSHandler(budget),
        )
        # http.client's InvalidURL quotes the URL text it rejected, so an
        # HTTPException is never chained: the class name is kept in this
        # variable and the error is raised after the except block.
        malformed: str | None = None
        expired_cause: Exception | None = None
        aborted_cause: Exception | None = None
        try:
            try:
                with opener.open(request, timeout=budget_seconds) as response:
                    status = int(response.status)
                    body = _read_bounded(response, limit)
                    error_headers = None
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                try:
                    body = _read_bounded(exc, ERROR_BODY_LIMIT)
                finally:
                    exc.close()
                error_headers = dict(exc.headers or {})
        except Exception as exc:
            if budget.aborted:
                aborted_cause = exc
            elif isinstance(exc, http.client.HTTPException):
                malformed = type(exc).__name__
            elif budget.expired:
                expired_cause = exc
            else:
                raise
        if budget.aborted:
            # A response that raced the abort is discarded: the caller cancelled.
            # An HTTPException is not chained, for the reason given above.
            if isinstance(aborted_cause, http.client.HTTPException):
                aborted_cause = None
            raise Cancelled("sonder-inference exchange cancelled") from aborted_cause
        if malformed is not None:
            if budget.expired:
                raise TimeoutError(
                    "sonder-inference exchange exceeded its %.1fs budget" % budget_seconds
                )
            raise DependencyUnavailable(
                "sonder-inference sent a malformed HTTP response (%s)" % malformed
            )
        if expired_cause is not None:
            raise TimeoutError(
                "sonder-inference exchange exceeded its %.1fs budget" % budget_seconds
            ) from expired_cause
        if budget.expired:
            raise TimeoutError(
                "sonder-inference exchange exceeded its %.1fs budget" % budget_seconds
            )
    if error_headers is None and len(body) > limit:
        raise DependencyUnavailable("sonder-inference response exceeds %d bytes" % limit)
    return status, body, error_headers


def direct_get_transport(url: str, headers: dict, timeout: float) -> tuple[int, bytes]:
    """GET seam: direct, non-redirected, bounded; non-2xx is returned."""
    status, body, _headers = _exchange("GET", url, headers, None, timeout, GET_BODY_LIMIT)
    return status, body


def direct_post_transport(url: str, payload: dict, headers: dict, timeout) -> dict:
    """POST seam: like :func:`direct_get_transport`, but non-2xx raises
    ``HTTPError`` (carrying only the bounded error body) for the shared
    gateway's error mapping.  ``"stream": true`` reads the event stream
    (:mod:`.sse_stream`) and returns the same aggregated document."""
    if payload.get("stream") is True:
        return post_streaming(
            url, payload, headers, timeout, stream_sink.call_stream(),
            exchange=sys.modules[__name__],
        )
    data = json.dumps(payload).encode("utf-8")
    status, body, error_headers = _exchange(
        "POST", url, headers, data, timeout, RESPONSE_BODY_LIMIT,
    )
    if error_headers is not None:
        raise urllib.error.HTTPError(url, status, "HTTP %d" % status, error_headers, io.BytesIO(body))
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise DependencyUnavailable("sonder-inference returned a non-JSON response") from exc


@dataclass(frozen=True)
class SonderInferenceConfig:
    """Resolved provider settings; build with :func:`config_from_env`."""

    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    tier_models: Mapping[str, str] = field(default_factory=dict)
    api_key: str = ""
    allow_remote: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    stream_idle_seconds: float = DEFAULT_STREAM_IDLE_SECONDS
    stream_first_content_seconds: float = DEFAULT_STREAM_FIRST_CONTENT_SECONDS
    health_ttl_seconds: float = DEFAULT_HEALTH_TTL_SECONDS
    base_url_source: str = "default"
    health_timeout_seconds: float = HEALTH_PROBE_TIMEOUT_SECONDS
    health_stale_seconds: float = DEFAULT_HEALTH_STALE_SECONDS
    # Private-worker lane (see ``parse_private_workers``).  ``workers`` is set
    # only on the primary; ``private_worker``/``ca_bundle`` only on a worker.
    workers: tuple["PrivateWorkerSpec", ...] = ()
    private_worker: bool = False
    ca_bundle: str = ""
    max_inflight: int = 1
    embed_model: str = ""
    rerank_model: str = ""
    stream_total_seconds: float = DEFAULT_STREAM_TOTAL_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", normalize_base_url(self.base_url))
        object.__setattr__(self, "workers", tuple(self.workers or ()))
        if type(self.max_inflight) is not int or not 1 <= self.max_inflight <= MAX_WORKER_INFLIGHT:
            raise InvalidInput("sonder-inference max_inflight must be an integer in [1, %d]"
                               % MAX_WORKER_INFLIGHT)
        if not isinstance(self.model, str) or not _MODEL_ID.fullmatch(self.model):
            raise InvalidInput("sonder-inference model id must be 1-128 non-space characters")
        if self.embed_model:
            if not isinstance(self.embed_model, str) or not _MODEL_ID.fullmatch(self.embed_model.strip()):
                raise InvalidInput("sonder-inference embed_model id must be 1-128 non-space characters")
            object.__setattr__(self, "embed_model", self.embed_model.strip())
        if self.rerank_model:
            if not isinstance(self.rerank_model, str) or not _MODEL_ID.fullmatch(self.rerank_model.strip()):
                raise InvalidInput("sonder-inference rerank_model id must be 1-128 non-space characters")
            object.__setattr__(self, "rerank_model", self.rerank_model.strip())
        tiers = dict(self.tier_models or {})
        for tier, model in tiers.items():
            if tier not in PROVIDER_TIERS:
                raise InvalidInput(
                    "%s names unknown tier %r (tiers: %s)"
                    % (ENV_TIER_MODELS, tier, ", ".join(PROVIDER_TIERS))
                )
            if not isinstance(model, str) or not _MODEL_ID.fullmatch(model):
                raise InvalidInput("%s has an invalid model id for tier %r" % (ENV_TIER_MODELS, tier))
        object.__setattr__(self, "tier_models", MappingProxyType(tiers))
        if not 0.0 < float(self.timeout_seconds) <= 86_400.0:
            raise InvalidInput("%s must be in (0, 86400]" % ENV_TIMEOUT)
        for value, name in ((self.stream_total_seconds, ENV_STREAM_TOTAL),
                            (self.stream_idle_seconds, ENV_STREAM_IDLE),
                            (self.stream_first_content_seconds, ENV_STREAM_FIRST_CONTENT)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
                0.0 <= float(value) <= MAX_STREAM_STALL_SECONDS
            ):
                zero = "inherits the call timeout" if name == ENV_STREAM_TOTAL else "disables it"
                raise InvalidInput("%s must be in [0, 86400] (0 %s)" % (name, zero))
        if not 0.0 <= float(self.health_ttl_seconds) <= 3_600.0:
            raise InvalidInput("%s must be in [0, 3600]" % ENV_HEALTH_TTL)
        if not 0.0 < float(self.health_timeout_seconds) <= 6.0:
            raise InvalidInput("%s must be in (0, 6]" % ENV_HEALTH_TIMEOUT)
        if not 0.0 <= float(self.health_stale_seconds) <= 3_600.0:
            raise InvalidInput("%s must be in [0, 3600]" % ENV_HEALTH_STALE)

    @property
    def loopback(self) -> bool:
        return is_loopback_url(self.base_url)

    @property
    def display_base_url(self) -> str:
        """The loopback URL, or only scheme and host for a remote endpoint."""
        if self.loopback:
            return self.base_url
        parts = urlsplit(self.base_url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def normalize_base_url(value: str) -> str:
    """Validate an Inference base URL; map bind-all addresses to loopback."""
    raw = str(value or "")
    # Both strip() and urlsplit() can silently discard raw controls.
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in raw):
        raise InvalidInput("sonder-inference base URL contains a control character")
    parts = urlsplit_or_none(raw.strip())
    if parts is None:
        raise InvalidInput(
            "sonder-inference base URL %r is not a valid URL" % redact_url(raw)
        )
    if "%" in parts.netloc:
        # urllib unquotes the host, so an encoded ":" or "@" becomes a port or
        # userinfo that http.client later quotes in its own error; an IPv6 zone
        # id is refused with them. A "%" in the path is fine.
        raise InvalidInput("sonder-inference base URL host must not contain percent-encoding")
    host = parts.hostname
    port = parts.port
    if (parts.scheme not in ("http", "https") or not host
            or parts.username or parts.password or parts.query or parts.fragment):
        raise InvalidInput(
            "sonder-inference base URL must be http(s)://host[:port][/path] "
            "without credentials, query or fragment"
        )
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in parts.netloc):
        raise InvalidInput(
            "sonder-inference base URL host must not contain whitespace or control characters"
        )
    host = _BIND_ADDRESS_REWRITES.get(host.lower(), host.lower())
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and address.is_loopback:
        host = str(address)  # one spelling of ::1
        if host not in ACCEPTED_LOOPBACK_HOSTS:
            raise InvalidInput(
                "sonder-inference base URL host %s is a loopback alias that "
                "Sonder Inference's Host check refuses; use 127.0.0.1, "
                "localhost or [::1]" % host
            )
    netloc = "[%s]" % host if ":" in host else host
    if port is not None:
        netloc = "%s:%d" % (netloc, port)
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def is_loopback_url(base_url: str) -> bool:
    host = (urlsplit(base_url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _display_endpoint_key(raw: object) -> str:
    """Status-safe label for a raw endpoint URL (never userinfo, path or query).

    Loopback endpoints keep ``host:port``; a remote endpoint keeps scheme and
    host only, matching ``SonderInferenceSettings.display_base_url``.
    """
    try:
        parts = urlsplit(str(raw))
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "(unparsable endpoint)"
    if not parts.scheme or not host or "%" in host:
        # No host, or a percent-encoded host (a unix-socket path), is never shown.
        return "(unparsable endpoint)"
    shown = "[%s]" % host if ":" in host else host
    if port is not None:
        shown = "%s:%d" % (shown, port)
    if is_loopback_url(str(raw)):
        return urlunsplit((parts.scheme, shown, parts.path.rstrip("/"), "", ""))
    return urlunsplit((parts.scheme, shown, "", "", ""))


def _parse_tier_models(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        tier, sep, model = item.partition("=")
        if not sep or not tier.strip() or not model.strip():
            raise InvalidInput("%s entries must look like tier=model" % ENV_TIER_MODELS)
        tier = tier.strip().lower()
        if tier in result:
            raise InvalidInput("%s names tier %r twice" % (ENV_TIER_MODELS, tier))
        result[tier] = model.strip()
    return result


def _parse_float(source: Mapping[str, str], name: str, default: float) -> float:
    raw = str(source.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise InvalidInput("%s must be a number, got %r" % (name, raw)) from exc
    if value != value:  # NaN
        raise InvalidInput("%s must be a number, got %r" % (name, raw))
    return value


def read_ready_file(path: str) -> str:
    """Return the ``url`` recorded by ``sonder-infer serve --ready-file``.

    A missing file means the server has not started listening, so nothing
    can have executed: that is :class:`SonderInferenceUnreachable`.  A file
    that exists but is malformed is a configuration error.
    """
    target = Path(path).expanduser()
    try:
        with target.open("rb") as stream:
            data = stream.read(READY_FILE_LIMIT + 1)
    except FileNotFoundError as exc:
        summary = "Sonder Inference ready file %s does not exist" % target
        raise SonderInferenceUnreachable(
            "%s; start `sonder-infer serve --ready-file %s`" % (summary, target),
            reason="ready file does not exist", summary=summary,
        ) from exc
    except OSError as exc:
        raise InvalidInput("cannot read %s %s: %s" % (ENV_READY_FILE, target, exc)) from exc
    if len(data) > READY_FILE_LIMIT:
        raise InvalidInput("%s %s exceeds %d bytes" % (ENV_READY_FILE, target, READY_FILE_LIMIT))
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInput("%s %s is not JSON" % (ENV_READY_FILE, target)) from exc
    url = document.get("url") if isinstance(document, dict) else None
    if not isinstance(url, str) or not url.strip():
        raise InvalidInput("%s %s has no url field" % (ENV_READY_FILE, target))
    api = document.get("api_version")
    if api is not None and api != API_VERSION:
        raise DependencyUnavailable(
            "incompatible sonder-inference API: ready file reports api_version "
            "%r, this runtime speaks %d" % (api, API_VERSION)
        )
    return url.strip()


@dataclass(frozen=True)
class PrivateWorkerSpec:
    """One operator-approved private Sonder Inference endpoint.

    The token itself is never part of the spec: ``token_env`` names the
    environment variable that holds it, read when the worker is used.
    """

    url: str
    ca_bundle: str
    token_env: str
    max_inflight: int = 1

    @property
    def display_url(self) -> str:
        parts = urlsplit(self.url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def _private_worker_url(raw: object, where: str) -> str:
    if not isinstance(raw, str):
        raise InvalidInput("%s.url must be a string" % where)
    url = normalize_base_url(raw)
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise InvalidInput("%s.url must use https://" % where)
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        raise InvalidInput(
            "%s.url host must be an IP literal on a private network (a DNS "
            "name could resolve to a public host)" % where
        ) from None
    if (address.is_loopback or address.is_unspecified or address.is_multicast
            or not (address.is_private or address.is_link_local)):
        raise InvalidInput(
            "%s.url host %s is not a private-network address; private workers "
            "never reach public or loopback hosts" % (where, address)
        )
    if parts.port is None:
        raise InvalidInput("%s.url must name an explicit port" % where)
    return url


def parse_private_workers(raw: str, *, allow_remote: bool,
                          primary_url: str = "") -> tuple[PrivateWorkerSpec, ...]:
    """Parse ``SONDER_INFERENCE_PRIVATE_WORKERS`` (a JSON array of objects).

    Each object has ``url`` (https, private IP literal, explicit port),
    ``ca_bundle`` (absolute path to an existing PEM file, the worker's only
    trust anchor), ``token_env`` (the variable holding its bearer token) and
    optionally ``max_inflight`` (1-16, default 1).  The list is the explicit
    private-node consent for inference; it is honoured only together with the
    provider's remote opt-in (``SONDER_ALLOW_REMOTE_INFERENCE=1``) and never
    implies cloud consent.  Any fault refuses the whole configuration.
    """
    text = str(raw or "").strip()
    if not text:
        return ()
    if not allow_remote:
        raise InvalidInput(
            "%s lists private workers but %s is not 1; private inference "
            "workers require the remote-inference opt-in" % (ENV_PRIVATE_WORKERS, ENV_ALLOW_REMOTE)
        )
    if len(text) > PRIVATE_WORKERS_LIMIT:
        raise InvalidInput("%s exceeds %d characters" % (ENV_PRIVATE_WORKERS, PRIVATE_WORKERS_LIMIT))
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        raise InvalidInput("%s must be a JSON array of worker objects" % ENV_PRIVATE_WORKERS) from None
    if not isinstance(document, list) or not 1 <= len(document) <= MAX_PRIVATE_WORKERS:
        raise InvalidInput(
            "%s must be a JSON array of 1-%d worker objects" % (ENV_PRIVATE_WORKERS, MAX_PRIVATE_WORKERS)
        )
    workers: list[PrivateWorkerSpec] = []
    seen = {primary_url} if primary_url else set()
    token_envs: set[str] = set()
    for index, item in enumerate(document):
        where = "%s[%d]" % (ENV_PRIVATE_WORKERS, index)
        if not isinstance(item, dict) or not {"url", "ca_bundle", "token_env"} <= set(item) \
                or not set(item) <= _WORKER_KEYS:
            raise InvalidInput(
                "%s must be an object with url, ca_bundle, token_env and optional max_inflight" % where
            )
        url = _private_worker_url(item["url"], where)
        if url in seen:
            raise InvalidInput("%s.url duplicates another endpoint" % where)
        seen.add(url)
        ca_bundle = item["ca_bundle"]
        if not isinstance(ca_bundle, str) or not ca_bundle.strip():
            raise InvalidInput("%s.ca_bundle must be a path" % where)
        ca_path = Path(ca_bundle.strip()).expanduser()
        if not ca_path.is_absolute() or not ca_path.is_file():
            raise InvalidInput("%s.ca_bundle must be an absolute path to an existing file" % where)
        token_env = item["token_env"]
        if not isinstance(token_env, str) or not _TOKEN_ENV_NAME.fullmatch(token_env):
            raise InvalidInput("%s.token_env must be an upper-case environment variable name" % where)
        if not unsafe_child_secret_name(token_env):
            raise InvalidInput(
                "%s.token_env must be a secret-classified variable name (e.g. SONDER_* or *_TOKEN/_KEY/_SECRET)"
                % where
            )
        if token_env == ENV_API_KEY:
            raise InvalidInput(
                "%s.token_env must not reuse %s; each endpoint has its own token" % (where, ENV_API_KEY)
            )
        if token_env in token_envs:
            raise InvalidInput(
                "%s.token_env duplicates another worker's; each endpoint has its own token" % where
            )
        token_envs.add(token_env)
        inflight = item.get("max_inflight", 1)
        if type(inflight) is not int or not 1 <= inflight <= MAX_WORKER_INFLIGHT:
            raise InvalidInput("%s.max_inflight must be an integer in [1, %d]" % (where, MAX_WORKER_INFLIGHT))
        workers.append(PrivateWorkerSpec(url, str(ca_path), token_env, inflight))
    return tuple(workers)


def _parse_max_inflight(source: Mapping[str, str]) -> int:
    raw = str(source.get(ENV_MAX_INFLIGHT, "") or "").strip()
    if not raw:
        return 1
    try:
        value = int(raw)
    except ValueError:
        raise InvalidInput("%s must be an integer, got %r" % (ENV_MAX_INFLIGHT, raw)) from None
    if not 1 <= value <= MAX_WORKER_INFLIGHT:
        raise InvalidInput("%s must be in [1, %d]" % (ENV_MAX_INFLIGHT, MAX_WORKER_INFLIGHT))
    return value


_API_KEY_FILE_LIMIT = 4096


def _read_api_key_file(raw_path: str) -> str:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise InvalidInput("%s must not contain control characters" % ENV_API_KEY_FILE)
    path = Path(cleaned).expanduser()
    if path.is_symlink():
        raise InvalidInput("%s must not be a symlink" % ENV_API_KEY_FILE)
    if not path.is_file():
        raise InvalidInput("%s does not point to a readable file" % ENV_API_KEY_FILE)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidInput("%s could not be read: %s" % (ENV_API_KEY_FILE, exc)) from None
    if len(raw) > _API_KEY_FILE_LIMIT:
        raise InvalidInput("%s exceeds %d bytes" % (ENV_API_KEY_FILE, _API_KEY_FILE_LIMIT))
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise InvalidInput("%s is not valid UTF-8" % ENV_API_KEY_FILE) from exc
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvalidInput("%s contains control characters" % ENV_API_KEY_FILE)
    return text


def resolve_api_key(env: Mapping[str, str] | None = None) -> str:
    """Resolve the Sonder Inference bearer key from ``ENV_API_KEY`` or ``ENV_API_KEY_FILE``."""
    source = os.environ if env is None else env
    direct = str(source.get(ENV_API_KEY, "") or "").strip()
    if direct:
        return direct
    key_file = str(source.get(ENV_API_KEY_FILE, "") or "").strip()
    if key_file:
        return _read_api_key_file(key_file)
    return ""


def si_auth_headers(
    target_origin: str,
    env: Mapping[str, str] | None = None,
    *,
    configured_origin: str | None = None,
) -> dict[str, str]:
    """Return ``Authorization: Bearer ...`` ONLY when ``target_origin`` equals the configured SI origin.

    Never attaches the primary Sonder Inference bearer token to pool workers,
    dedicated embedding hosts, or any URL carrying userinfo, a path, a query,
    or a fragment.

    ``configured_origin`` skips the typed-endpoint, environment, and ready-file
    lookup and compares ``target_origin`` directly against that normalized
    origin. Callers MUST pass only a trusted, config-derived SI origin (such as
    ``config.inference.url``), never a worker URL or untrusted request target.
    """
    if not isinstance(target_origin, str):
        return {}
    raw_target = target_origin.strip()
    if not raw_target:
        return {}
    try:
        parsed = urlsplit(raw_target)
        _ = parsed.port
    except ValueError:
        return {}
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return {}
    import sonder_runtime.adapters.inference.ollama_endpoint as _ollama_endpoint
    import sonder_runtime.domain.ollama_policy as _ollama_policy

    try:
        target = _ollama_policy.normalize(raw_target).rstrip("/")
        if configured_origin is not None:
            configured = _ollama_policy.normalize(configured_origin).rstrip("/")
        else:
            typed = _ollama_endpoint.configured_typed_endpoint() if env is None else None
            if typed is not None:
                configured = _ollama_policy.normalize(typed).rstrip("/")
            else:
                source = os.environ if env is None else env
                base_url = str(source.get(ENV_BASE_URL, "") or "").strip()
                if not base_url:
                    ready_file = str(source.get(ENV_READY_FILE, "") or "").strip()
                    base_url = read_ready_file(ready_file) if ready_file else DEFAULT_BASE_URL
                configured = _ollama_policy.normalize(base_url).rstrip("/")
    except (ValueError, SonderError):
        return {}
    if target != configured:
        return {}
    api_key = resolve_api_key(env)
    return {"Authorization": "Bearer " + api_key} if api_key else {}


def parse_node_health_baselines(raw: str) -> dict[str, NodeHealthBaseline]:
    """Parse ``SONDER_NODE_HEALTH_BASELINES`` JSON mapping endpoint -> baseline spec."""
    text = str(raw or "").strip()
    if not text:
        return {}
    if len(text.encode("utf-8")) > _MAX_NODE_BASELINES_BYTES:
        raise InvalidInput("%s exceeds %d bytes" % (ENV_NODE_HEALTH_BASELINES, _MAX_NODE_BASELINES_BYTES))
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InvalidInput("%s must be a JSON object: %s" % (ENV_NODE_HEALTH_BASELINES, exc)) from None
    if not isinstance(parsed, dict):
        raise InvalidInput(
            "%s must be a JSON object mapping endpoint URLs to baseline objects" % ENV_NODE_HEALTH_BASELINES
        )
    if len(parsed) > _MAX_NODE_BASELINES_ENTRIES:
        raise InvalidInput("%s accepts at most %d endpoints" % (ENV_NODE_HEALTH_BASELINES, _MAX_NODE_BASELINES_ENTRIES))
    baselines: dict[str, NodeHealthBaseline] = {}
    for raw_ep, entry in parsed.items():
        endpoint = str(raw_ep or "").strip().rstrip("/")
        if not endpoint or not isinstance(entry, dict):
            raise InvalidInput("%s entries must map non-empty endpoint keys to objects" % ENV_NODE_HEALTH_BASELINES)
        unknown = sorted(set(entry) - _NODE_BASELINE_KEYS)
        if unknown:
            raise InvalidInput(
                "%s[%r] has unknown field(s): %s" % (ENV_NODE_HEALTH_BASELINES, endpoint, ", ".join(unknown))
            )
        try:
            baselines[endpoint] = NodeHealthBaseline(**entry)
        except (TypeError, ValueError) as exc:
            raise InvalidInput("%s[%r] invalid: %s" % (ENV_NODE_HEALTH_BASELINES, endpoint, exc)) from None
    return baselines


def _extract_runtime_gpu_memory_signals(
    document: Mapping[str, object] | None,
) -> tuple[bool, bool]:
    """Read SI's authoritative ``backends[].runtime.gpu_memory`` spill and eviction flags.

    Matches Sonder-Inference ``src/backends/backend.cpp`` ``to_json(GpuMemoryStatus)``:
    trusts SI's ``spilled`` boolean and ``residency.vram_evicted`` boolean directly
    without re-deriving spill from raw ``shared_bytes`` (SI deliberately reports
    ``spilled: false`` in UMA mode, hybrid dGPU+iGPU pools, and CPU-only runs even
    when raw ``shared_bytes`` is large).
    """
    if not isinstance(document, Mapping):
        return False, False
    backends = document.get("backends")
    if not isinstance(backends, list):
        return False, False
    spilled = False
    vram_evicted = False
    for backend in backends:
        if not isinstance(backend, Mapping):
            continue
        runtime = backend.get("runtime")
        if not isinstance(runtime, Mapping):
            continue
        gpu_mem = runtime.get("gpu_memory")
        if not isinstance(gpu_mem, Mapping):
            continue
        if gpu_mem.get("spilled") is True:
            spilled = True
        residency = gpu_mem.get("residency")
        if isinstance(residency, Mapping) and residency.get("vram_evicted") is True:
            vram_evicted = True
    return spilled, vram_evicted


def config_from_env(env: Mapping[str, str] | None = None) -> SonderInferenceConfig:
    """Resolve settings lazily from the environment (never at import)."""
    source = os.environ if env is None else env
    base_url = str(source.get(ENV_BASE_URL, "") or "").strip()
    origin = "env"
    if not base_url:
        ready_file = str(source.get(ENV_READY_FILE, "") or "").strip()
        if ready_file:
            base_url, origin = read_ready_file(ready_file), "ready_file"
        else:
            base_url, origin = DEFAULT_BASE_URL, "default"
    allow_remote_raw = str(source.get(ENV_ALLOW_REMOTE, "") or "").strip()
    if allow_remote_raw not in ("", "0", "1"):
        raise InvalidInput("%s must be 0 or 1, got %r" % (ENV_ALLOW_REMOTE, allow_remote_raw))
    workers = parse_private_workers(
        str(source.get(ENV_PRIVATE_WORKERS, "") or ""),
        allow_remote=allow_remote_raw == "1", primary_url=normalize_base_url(base_url),
    )
    return SonderInferenceConfig(
        workers=workers,
        base_url=base_url,
        model=str(source.get(ENV_MODEL, "") or "").strip() or DEFAULT_MODEL,
        embed_model=str(source.get(ENV_EMBED_MODEL, "") or "").strip(),
        rerank_model=str(source.get(ENV_RERANK_MODEL, "") or "").strip(),
        tier_models=_parse_tier_models(str(source.get(ENV_TIER_MODELS, "") or "")),
        api_key=resolve_api_key(source),
        allow_remote=allow_remote_raw == "1",
        timeout_seconds=_parse_float(source, ENV_TIMEOUT, DEFAULT_TIMEOUT_SECONDS),
        stream_total_seconds=_parse_float(source, ENV_STREAM_TOTAL, DEFAULT_STREAM_TOTAL_SECONDS),
        stream_idle_seconds=_parse_float(source, ENV_STREAM_IDLE, DEFAULT_STREAM_IDLE_SECONDS),
        stream_first_content_seconds=_parse_float(
            source, ENV_STREAM_FIRST_CONTENT, DEFAULT_STREAM_FIRST_CONTENT_SECONDS),
        health_ttl_seconds=_parse_float(source, ENV_HEALTH_TTL, DEFAULT_HEALTH_TTL_SECONDS),
        health_timeout_seconds=_parse_float(source, ENV_HEALTH_TIMEOUT, HEALTH_PROBE_TIMEOUT_SECONDS),
        health_stale_seconds=_parse_float(source, ENV_HEALTH_STALE, DEFAULT_HEALTH_STALE_SECONDS),
        base_url_source=origin,
        max_inflight=_parse_max_inflight(source),
    )


def check_endpoint_policy(settings: SonderInferenceConfig) -> None:
    """Refuse a remote endpoint without explicit opt-in, TLS and a key.

    This is the part of consent that applies to every request, probes
    included, because every request carries the API key.  Prompt-bearing
    calls additionally require ``OperationContext.cloud_allowed`` -- except
    on an approved private worker, whose consent is the private-worker list
    itself (and which must then also carry its own CA bundle).
    """
    if settings.loopback and not settings.private_worker:
        return
    missing = []
    if not settings.allow_remote:
        missing.append("%s=1" % ENV_ALLOW_REMOTE)
    if urlsplit(settings.base_url).scheme != "https":
        missing.append("an https:// base URL")
    if not settings.api_key:
        missing.append("a worker token" if settings.private_worker else ENV_API_KEY)
    if settings.private_worker and not settings.ca_bundle:
        missing.append("a worker CA bundle")
    if missing:
        raise Forbidden(
            "sonder-inference endpoint %s is not loopback; remote inference "
            "requires %s" % (settings.display_base_url, ", ".join(missing))
        )


def _conversation_context(context: OperationContext) -> OperationContext:
    # The bridge may build a new per-call context. The enclosing operation
    # owns the stable session; never substitute a fresh correlation id for it.
    ambient = current_operation_context()
    if context.session_id or ambient is None or ambient.principal_id != context.principal_id:
        return context
    return ambient


def _conversation_key(context: OperationContext) -> str | None:
    operation = _conversation_context(context)
    session = operation.session_id
    if isinstance(session, str) and CORRELATION_VALUE.fullmatch(session):
        return session
    # These entrypoints bind a run-long correlation, unlike tier-helper and
    # offload, which mint an id per call. Do not make those look cache-stable.
    correlation = operation.correlation_id
    if (isinstance(correlation, str) and correlation.startswith(("standalone-", "repl-work-"))
            and CORRELATION_VALUE.fullmatch(correlation)):
        return correlation
    return None


def _deadline_header_ms(context: OperationContext) -> int | None:
    """Relative milliseconds left on the operation, in Inference's 1..2**31-1 range."""
    remaining = context.remaining_seconds
    if remaining is None or not math.isfinite(remaining) or remaining <= 0.0:
        return None
    return min(max(1, math.ceil(remaining * 1000.0)), _MAX_DEADLINE_MS)


_FORCE_NO_CAPTURE: ContextVar[bool] = ContextVar("si_force_no_capture", default=False)


@contextmanager
def _force_no_capture_scope(active: bool) -> Iterator[None]:
    if not active:
        yield
        return
    token = _FORCE_NO_CAPTURE.set(True)
    try:
        yield
    finally:
        _FORCE_NO_CAPTURE.reset(token)


def correlation_headers(
    context: OperationContext, env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Correlation headers for one call (contract section 3.4).

    ``X-Sonder-No-Capture: 1`` is sent on every call unless the operator set
    ``SONDER_INFERENCE_ALLOW_TEXT_CAPTURE`` to an on value: Inference's
    telemetry text capture is an opt-in the runtime never granted by default.
    Per-request ``no_cache_retain`` forces ``X-Sonder-No-Capture: 1`` regardless
    of ambient environment settings and suppresses session agent linkage.
    """
    forced_private = _FORCE_NO_CAPTURE.get()
    headers: dict[str, str] = dict(no_capture_headers(env))
    if forced_private:
        headers[NO_CAPTURE_HEADER] = "1"
    task = context.task_id
    if isinstance(task, str) and CORRELATION_VALUE.fullmatch(task):
        headers["X-Sonder-Task-Id"] = task
    deadline_ms = _deadline_header_ms(context)
    if deadline_ms is not None:
        headers["X-Sonder-Deadline-Ms"] = str(deadline_ms)
    correlation = context.correlation_id
    if isinstance(correlation, str) and CORRELATION_VALUE.fullmatch(correlation):
        headers["X-Sonder-Parent-Request-Id"] = correlation
        headers["X-Sonder-Run-Id"] = correlation
    workload = WORKLOAD_BY_SOURCE.get(context.source)
    if workload is not None:
        headers["X-Sonder-Workload"] = workload
    operation = _conversation_context(context)
    priority = {"http": "interactive", "repl": "interactive", "mcp": "interactive",
                "worker": "subagent", "system": "background"}.get(operation.source)
    session = None if forced_private else _conversation_key(context)
    if session and (operation.source == "worker" or session.startswith(("standalone-", "repl-work-"))):
        headers["X-Sonder-Agent-Id"] = session
        priority = "subagent"
    if priority is not None:
        headers["X-Sonder-Priority"] = priority
    if not context.cloud_allowed:
        headers["X-Sonder-Local-Only"] = "1"
    traceparent = _traceparent_header(context)
    if traceparent is not None:
        headers["traceparent"] = traceparent
    return headers


def _traceparent_header(context: OperationContext) -> str | None:
    """A valid W3C ``traceparent`` for this turn, or ``None``.

    Sent only on Sonder-Inference calls (this module's ``correlation_headers``
    is wired to no third-party provider): a trace id is correlation metadata
    that must not reach an outside service.  A missing or malformed context
    yields no header; nothing is ever repaired or invented.
    """
    parent = getattr(context, "trace_parent", None)
    if parent is None:
        return None
    try:
        # Validate the caller's context first (child_context ignores its parent
        # id), then send a fresh span under the same trace id per request.
        format_traceparent(parent)
        child = child_context(parent, secrets.token_hex(8))
        # W3C Trace Context: unknown trace-flags are zeroed on outgoing
        # requests; only the sampled bit (0x01) is defined at level 1.
        return format_traceparent(replace(child, flags=child.flags & 0x01))
    except (TypeError, ValueError, AttributeError):
        return None


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        "%03dZ" % (moment.microsecond // 1000)
    )


def _proxy_upstream_unreachable(headers: Any) -> bool:
    """True only for ``X-Sonder-Proxy-Upstream: unreachable`` (Caddy dial failure)."""
    if headers is None:
        return False
    try:
        value = headers.get("X-Sonder-Proxy-Upstream")
    except Exception:
        return False
    return isinstance(value, str) and value.strip().lower() == "unreachable"


def _error_fields(body: bytes) -> tuple[str, str]:
    """Return ``(code, message)`` from an Inference error document."""
    try:
        document = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "", ""
    return _error_document_fields(document, bound_message=False)


def _response_timings(timings: dict, usage: dict) -> dict[str, int | float | str] | None:
    """Only bounded backend measurements belong in the response/activity feed."""
    from ...application.ports.model_gateway import (
        sanitize_draft_token_pair,
        sanitize_lex_receipt_sha256,
        sanitize_spec_method,
    )

    result: dict[str, int | float | str] = {}
    for key in (
        "cache_n",
        "prompt_n",
        "predicted_n",
        "queue_ms",
        "draft_n",
        "draft_n_accepted",
        "touched_vocab",
    ):
        value = timings.get(key)
        if key == "queue_ms":
            valid = type(value) in (int, float) and 0 <= value <= 86_400_000
        else:
            valid = type(value) is int and 0 <= value <= 1_000_000_000
        if valid:
            result[key] = value
    proposed, accepted = sanitize_draft_token_pair(
        timings.get("proposed_draft_tokens"),
        timings.get("accepted_draft_tokens"),
    )
    if proposed is not None and accepted is not None:
        result["proposed_draft_tokens"] = proposed
        result["accepted_draft_tokens"] = accepted
    spec_method = sanitize_spec_method(timings.get("effective_spec_method"))
    if spec_method is not None:
        result["effective_spec_method"] = spec_method
    receipt = sanitize_lex_receipt_sha256(timings.get("lex_receipt_sha256"))
    if receipt is not None:
        result["lex_receipt_sha256"] = receipt
    if "cache_n" not in result:
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if type(cached) is int and 0 <= cached <= 1_000_000_000:
            result["cache_n"] = cached
    return result or None


@dataclass(frozen=True, slots=True)
class DynamicKvCapacityProjection:
    """Closed typed projection of SI ``residency.dynamic_kv_capacity`` (Seam 3)."""

    used_blocks: int
    total_blocks: int
    deficit_blocks: int
    block_size_tokens: int | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "used_blocks": self.used_blocks,
            "total_blocks": self.total_blocks,
            "deficit_blocks": self.deficit_blocks,
        }
        if self.block_size_tokens is not None:
            out["block_size_tokens"] = self.block_size_tokens
        return out


@dataclass(frozen=True, slots=True)
class BatchPlannerPreemptionProjection:
    """Closed typed projection of SI ``runtime.diagnostics.batch_planner`` (Seam 3/5)."""

    active_preemptions: int
    spill_count: int
    recompute_count: int
    last_recompute_us: float | None = None
    last_spill_us: float | None = None
    last_used_spill: bool | None = None
    last_victim_action: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "active_preemptions": self.active_preemptions,
            "spill_count": self.spill_count,
            "recompute_count": self.recompute_count,
            "last_recompute_us": self.last_recompute_us,
            "last_spill_us": self.last_spill_us,
            "last_used_spill": self.last_used_spill,
            "last_victim_action": self.last_victim_action,
        }
        return out


@dataclass(frozen=True, slots=True)
class BatchPlannerEstimatorProjection:
    """Closed typed projection of SI Wave-15U / Wave-16C ``batch_planner`` cost-model & spec-transition telemetry."""

    total_samples: int
    decode_samples: int
    mixed_samples: int
    last_observed_ms: float
    base_ms: float | None = None
    ms_per_decode_token: float | None = None
    ms_per_kv_ktoken: float | None = None
    spec_batch_suspends: int | None = None
    spec_permanently_disabled_slots: int | None = None
    spec_max_low_concurrency_steps: int | None = None
    spec_reactivations: int | None = None
    spec_last_suspend_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "estimator_total_samples": self.total_samples,
            "estimator_decode_samples": self.decode_samples,
            "estimator_mixed_samples": self.mixed_samples,
            "estimator_last_observed_ms": self.last_observed_ms,
        }
        if self.base_ms is not None:
            out["estimator_base_ms"] = float(self.base_ms)
        if self.ms_per_decode_token is not None:
            out["estimator_ms_per_decode_token"] = float(self.ms_per_decode_token)
        if self.ms_per_kv_ktoken is not None:
            out["estimator_ms_per_kv_ktoken"] = float(self.ms_per_kv_ktoken)
        if self.spec_batch_suspends is not None:
            out["spec_batch_suspends"] = self.spec_batch_suspends
        if self.spec_permanently_disabled_slots is not None:
            out["spec_permanently_disabled_slots"] = self.spec_permanently_disabled_slots
        if self.spec_max_low_concurrency_steps is not None:
            out["spec_max_low_concurrency_steps"] = self.spec_max_low_concurrency_steps
        if self.spec_reactivations is not None:
            out["spec_reactivations"] = self.spec_reactivations
        if self.spec_last_suspend_reason is not None:
            out["spec_last_suspend_reason"] = self.spec_last_suspend_reason
        return out


_MAX_MOE_ROUTING_EVENT_NODES = 240
_MAX_MODEL_FOOTPRINTS = 64


@dataclass(frozen=True, slots=True)
class MoeRoutingTruncationProjection:
    """Closed typed projection of SI ``moe_routing`` truncation metadata (Seam 4)."""

    schema: str
    truncated: bool
    omitted_layers: int
    omitted_experts: int
    reported_layers: int | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "schema": self.schema,
            "truncated": self.truncated,
            "omitted_layers": self.omitted_layers,
            "omitted_experts": self.omitted_experts,
        }
        if self.reported_layers is not None:
            out["reported_layers"] = self.reported_layers
        return out


@dataclass(frozen=True, slots=True)
class ModelFootprintProjection:
    """Closed typed projection of SI ``models[].footprint`` RAM/VRAM byte counts (Seam 5)."""

    model_id: str
    ram_bytes: int | None
    vram_bytes: int | None

    def to_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "ram": self.ram_bytes,
            "vram": self.vram_bytes,
        }


@dataclass(frozen=True, slots=True)
class FusedQ8LmHeadProjection:
    """Closed typed projection of SI ``fused_q8_lm_head`` diagnostics counters (Seam 5 / Wave-15S)."""

    attempts: int
    hits: int
    fallbacks: int
    topk_gumbel_calls: int = 0
    topk_gumbel_hits: int = 0
    topk_gumbel_fallbacks: int = 0
    wave15i_calls: int = 0
    wave15i_hits: int = 0
    wave15i_fallbacks: int = 0
    has_per_path_breakdown: bool = False
    enabled: bool | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "attempts": self.attempts,
            "hits": self.hits,
            "fallbacks": self.fallbacks,
            "topk_gumbel_calls": self.topk_gumbel_calls,
            "topk_gumbel_hits": self.topk_gumbel_hits,
            "topk_gumbel_fallbacks": self.topk_gumbel_fallbacks,
            "wave15i_calls": self.wave15i_calls,
            "wave15i_hits": self.wave15i_hits,
            "wave15i_fallbacks": self.wave15i_fallbacks,
            "has_per_path_breakdown": self.has_per_path_breakdown,
        }
        if self.enabled is not None:
            out["enabled"] = self.enabled
        return out


@dataclass(frozen=True, slots=True)
class TreeDraftVerifyProjection:
    """Closed typed projection of SI ``tree_draft_verify`` diagnostics counters (Wave-15S)."""

    calls: int
    invalid_fallbacks: int
    accepted_draws: int
    resampled_draws: int
    total_attempts: int

    def to_dict(self) -> dict[str, object]:
        return {
            "calls": self.calls,
            "invalid_fallbacks": self.invalid_fallbacks,
            "accepted_draws": self.accepted_draws,
            "resampled_draws": self.resampled_draws,
            "total_attempts": self.total_attempts,
        }


@dataclass(frozen=True, slots=True)
class PrefixCoalescerProjection:
    """Closed typed projection of SI ``prefix_coalescer`` diagnostics (Wave-15T)."""

    coalesced_groups: int
    coalesced_followers: int
    coalesced_tokens_saved: int
    coalesce_fallbacks_timeout: int
    coalesce_fallbacks_producer_failed: int
    coalescer_active_groups: int
    active_slots: int = 0
    producer_slots: int = 0
    held_follower_slots: int = 0
    has_role_breakdown: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "coalesced_groups": self.coalesced_groups,
            "coalesced_followers": self.coalesced_followers,
            "coalesced_tokens_saved": self.coalesced_tokens_saved,
            "coalesce_fallbacks_timeout": self.coalesce_fallbacks_timeout,
            "coalesce_fallbacks_producer_failed": self.coalesce_fallbacks_producer_failed,
            "coalescer_active_groups": self.coalescer_active_groups,
            "active_slots": self.active_slots,
            "producer_slots": self.producer_slots,
            "held_follower_slots": self.held_follower_slots,
            "has_role_breakdown": self.has_role_breakdown,
        }


@dataclass(frozen=True, slots=True)
class FusedQ4CpuMoeProjection:
    """Closed typed projection of SI ``fused_q4_cpu_moe_swiglu`` diagnostics (Wave-15W)."""

    requested: bool
    effective: bool
    executed: int
    resident_bytes: int
    down_had32: bool | None = None
    down_encoding: str | None = None
    fallback_reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "requested": self.requested,
            "effective": self.effective,
            "executed": self.executed,
            "resident_bytes": self.resident_bytes,
            "down_had32": self.down_had32,
            "down_encoding": self.down_encoding,
            "fallback_reason": self.fallback_reason,
        }


_U32_MAX = 4_294_967_295
_CONCURRENT_SPEC_COST_GATE_FLOAT_KEYS: tuple[str, ...] = (
    "plain_ms_per_tok_ema",
    "spec_ms_per_tok_ema",
)
_CONCURRENT_SPEC_COST_GATE_U32_KEYS: tuple[str, ...] = (
    "plain_samples",
    "spec_samples",
    "regression_trips",
    "cooldown_remaining",
)
_CONCURRENT_SPEC_COST_GATE_KEYS: tuple[str, ...] = (
    *_CONCURRENT_SPEC_COST_GATE_FLOAT_KEYS,
    *_CONCURRENT_SPEC_COST_GATE_U32_KEYS,
    "regressed",
)


@dataclass(frozen=True, slots=True)
class ConcurrentSpecCostGateProjection:
    """Closed typed projection of SI ``concurrent_spec_cost_gate`` diagnostics (Wave-16A)."""

    plain_ms_per_tok_ema: float
    spec_ms_per_tok_ema: float
    plain_samples: int
    spec_samples: int
    regression_trips: int
    cooldown_remaining: int
    regressed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "plain_ms_per_tok_ema": self.plain_ms_per_tok_ema,
            "spec_ms_per_tok_ema": self.spec_ms_per_tok_ema,
            "plain_samples": self.plain_samples,
            "spec_samples": self.spec_samples,
            "regression_trips": self.regression_trips,
            "cooldown_remaining": self.cooldown_remaining,
            "regressed": self.regressed,
        }


def _as_nonneg_int(val: object) -> int | None:
    if type(val) is int and val >= 0:
        return val
    return None


def _as_finite_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int) and val.bit_length() > 1024:
        return None
    try:
        fval = float(val)
    except (OverflowError, ValueError, TypeError):
        return None
    return fval if math.isfinite(fval) else None


def _as_nonneg_float(val: object) -> float | None:
    fval = _as_finite_float(val)
    return fval if fval is not None and fval >= 0.0 else None


def _select_backend_diagnostics(
    document: Mapping[str, object] | None,
) -> Mapping[str, object] | None:
    """Prefer default ``backends[].runtime.diagnostics`` over top-level ``runtime.diagnostics`` (Seam 5)."""
    if not isinstance(document, Mapping):
        return None
    backends = document.get("backends")
    if isinstance(backends, list):
        diags: list[Mapping[str, object]] = []
        # Pass 1: an explicit default backend with diagnostics always wins.
        for entry in backends:
            if not isinstance(entry, Mapping):
                continue
            rt = entry.get("runtime")
            if not isinstance(rt, Mapping):
                continue
            diag = rt.get("diagnostics")
            if isinstance(diag, Mapping):
                if entry.get("default") is True:
                    return diag
                diags.append(diag)
        # Pass 2: fall back to first backend carrying planner/Q8/w2 diagnostics, else first valid dict.
        for diag in diags:
            if "batch_planner" in diag or "fused_q8_lm_head" in diag or "w2_repack" in diag:
                return diag
        if diags:
            return diags[0]
    runtime_obj = document.get("runtime")
    if isinstance(runtime_obj, Mapping):
        diag = runtime_obj.get("diagnostics")
        if isinstance(diag, Mapping):
            return diag
    direct = document.get("diagnostics")
    if isinstance(direct, Mapping):
        return direct
    return None


def parse_dynamic_kv_capacity(
    document: Mapping[str, object] | None,
) -> DynamicKvCapacityProjection | None:
    """Parse closed typed ``residency.dynamic_kv_capacity`` from an SI health document."""
    if not isinstance(document, Mapping):
        return None
    residency = document.get("residency")
    if not isinstance(residency, Mapping):
        return None
    raw = residency.get("dynamic_kv_capacity")
    if not isinstance(raw, Mapping):
        return None
    used = _as_nonneg_int(raw.get("used_blocks", raw.get("used")))
    total = _as_nonneg_int(raw.get("total_blocks", raw.get("total")))
    if used is None or total is None:
        return None
    deficit_raw = raw.get("deficit_blocks", raw.get("deficit"))
    deficit = _as_nonneg_int(deficit_raw)
    if deficit is None:
        deficit = max(0, used - total)
    block_size = _as_nonneg_int(raw.get("block_size_tokens"))
    return DynamicKvCapacityProjection(
        used_blocks=used,
        total_blocks=total,
        deficit_blocks=deficit,
        block_size_tokens=block_size,
    )


def parse_batch_planner_preemption(
    document: Mapping[str, object] | None,
) -> BatchPlannerPreemptionProjection | None:
    """Parse closed typed ``batch_planner`` preemption metrics (Seam 3 & Seam 5)."""
    diag = _select_backend_diagnostics(document)
    if diag is None:
        return None
    raw = diag.get("batch_planner")
    if not isinstance(raw, Mapping):
        return None
    recompute_keys = (
        "last_preemption_recompute_cost_us", "last_preemption_recompute_us", "last_recompute_us",
    )
    spill_keys = (
        "last_preemption_spill_cost_us", "last_preemption_spill_us", "last_spill_us",
    )
    known_keys = (
        "active_preemptions",
        "active",
        "preemption_spills",
        "spill_count",
        "spills",
        "preemption_recomputes",
        "recompute_count",
        "recomputes",
        *recompute_keys,
        *spill_keys,
        "last_preemption_used_spill",
        "last_used_spill",
        "last_preemption_victim_action",
        "last_victim_action",
    )
    if not any(k in raw for k in known_keys):
        return None
    active = _as_nonneg_int(raw.get("active_preemptions", raw.get("active", 0)))
    spills = _as_nonneg_int(
        raw.get("preemption_spills", raw.get("spill_count", raw.get("spills", 0)))
    )
    recomputes = _as_nonneg_int(
        raw.get("preemption_recomputes", raw.get("recompute_count", raw.get("recomputes", 0)))
    )
    if active is None or spills is None or recomputes is None:
        return None

    def cost_us(keys: tuple[str, ...]) -> float | None:
        # An explicit null is not permission to use a stale alias. Compare
        # before rounding to float so distinct large integer costs disagree.
        values = [raw[k] for k in keys if k in raw]
        if not values or any(_as_nonneg_float(v) is None or v != values[0] for v in values):
            return None
        return float(values[0])

    last_recompute_us = cost_us(recompute_keys)
    last_spill_us = cost_us(spill_keys)
    last_used_spill_raw = raw.get("last_preemption_used_spill", raw.get("last_used_spill"))
    last_used_spill = last_used_spill_raw if type(last_used_spill_raw) is bool else None
    last_action_raw = raw.get("last_preemption_victim_action", raw.get("last_victim_action"))
    last_victim_action = (
        scrub_doctor_text(last_action_raw)[:64]
        if isinstance(last_action_raw, str) and last_action_raw
        else None
    )
    return BatchPlannerPreemptionProjection(
        active_preemptions=active,
        spill_count=spills,
        recompute_count=recomputes,
        last_recompute_us=last_recompute_us,
        last_spill_us=last_spill_us,
        last_used_spill=last_used_spill,
        last_victim_action=last_victim_action,
    )


_BATCH_PLANNER_ESTIMATOR_KEYS: tuple[str, ...] = (
    "estimator_total_samples",
    "estimator_decode_samples",
    "estimator_mixed_samples",
    "estimator_last_observed_ms",
)
_ESTIMATOR_MS_CEILING: float = 1e305
_SPEC_SUSPEND_REASONS: frozenset[str] = frozenset({
    "none",
    "multi_request_batch",
    "pending_request",
    "exclusive_pending",
    "cancelled",
    "architecture_unsupported",
    "mtp_state_drifted",
    "budget_too_small",
    "cooldown_active",
    "verify_cost_regression",
    "slot_invalidated",
    "history_out_of_sync",
    "unknown",
})


def _as_estimator_ms(val: object) -> float | None:
    fval = _as_nonneg_float(val)
    if fval is None or fval >= _ESTIMATOR_MS_CEILING:
        return None
    return 0.0 if fval == 0.0 else fval


def _read_optional_estimator_ms(
    raw: Mapping[str, object],
    key: str,
) -> tuple[bool, float | None]:
    if key not in raw:
        return True, None
    parsed = _as_estimator_ms(raw[key])
    if parsed is None:
        return False, None
    return True, parsed


def _read_optional_safe_int_alias(
    raw: Mapping[str, object],
    primary: str,
    alias: str,
) -> tuple[bool, int | None]:
    if primary in raw:
        val = _as_nonneg_safe_int(raw[primary])
        if val is None:
            return False, None
        if alias in raw:
            alias_val = _as_nonneg_safe_int(raw[alias])
            if alias_val is None or alias_val != val:
                return False, None
        return True, val
    if alias in raw:
        alias_val = _as_nonneg_safe_int(raw[alias])
        if alias_val is None:
            return False, None
        return True, alias_val
    return True, None


def parse_batch_planner_estimator(
    document: Mapping[str, object] | None,
) -> BatchPlannerEstimatorProjection | None:
    """Parse closed typed SI Wave-15U / Wave-16C ``batch_planner`` cost-estimator & spec-transition metrics."""
    diag = _select_backend_diagnostics(document)
    if diag is None:
        return None
    raw = diag.get("batch_planner")
    if not isinstance(raw, Mapping):
        return None
    if not all(key in raw for key in _BATCH_PLANNER_ESTIMATOR_KEYS):
        return None
    total_samples = _as_nonneg_safe_int(raw["estimator_total_samples"])
    decode_samples = _as_nonneg_safe_int(raw["estimator_decode_samples"])
    mixed_samples = _as_nonneg_safe_int(raw["estimator_mixed_samples"])
    if total_samples is None or decode_samples is None or mixed_samples is None:
        return None
    last_observed_ms = _as_estimator_ms(raw["estimator_last_observed_ms"])
    if last_observed_ms is None:
        return None

    ok_base, base_ms = _read_optional_estimator_ms(raw, "estimator_base_ms")
    ok_dec_tok, dec_tok_ms = _read_optional_estimator_ms(
        raw, "estimator_ms_per_decode_token"
    )
    ok_kv_ktok, kv_ktok_ms = _read_optional_estimator_ms(
        raw, "estimator_ms_per_kv_ktoken"
    )
    if not (ok_base and ok_dec_tok and ok_kv_ktok):
        return None

    spec_batch_suspends: int | None = None
    if "spec_batch_suspends" in raw:
        spec_batch_suspends = _as_nonneg_safe_int(raw["spec_batch_suspends"])
        if spec_batch_suspends is None:
            return None

    ok_perm, spec_permanently_disabled_slots = _read_optional_safe_int_alias(
        raw, "spec_permanently_disabled_slots", "spec_permanently_disabled"
    )
    ok_low, spec_max_low_concurrency_steps = _read_optional_safe_int_alias(
        raw, "spec_max_low_concurrency_steps", "spec_low_concurrency_steps"
    )
    ok_react, spec_reactivations = _read_optional_safe_int_alias(
        raw, "spec_reactivations", "spec_reactivation_count"
    )
    if not (ok_perm and ok_low and ok_react):
        return None

    spec_last_suspend_reason: str | None = None
    if "spec_last_suspend_reason" in raw:
        raw_reason = raw["spec_last_suspend_reason"]
        if type(raw_reason) is not str or raw_reason not in _SPEC_SUSPEND_REASONS:
            return None
        spec_last_suspend_reason = raw_reason

    return BatchPlannerEstimatorProjection(
        total_samples=total_samples,
        decode_samples=decode_samples,
        mixed_samples=mixed_samples,
        last_observed_ms=last_observed_ms,
        base_ms=base_ms,
        ms_per_decode_token=None if dec_tok_ms is None else float(dec_tok_ms),
        ms_per_kv_ktoken=None if kv_ktok_ms is None else float(kv_ktok_ms),
        spec_batch_suspends=spec_batch_suspends,
        spec_permanently_disabled_slots=spec_permanently_disabled_slots,
        spec_max_low_concurrency_steps=spec_max_low_concurrency_steps,
        spec_reactivations=spec_reactivations,
        spec_last_suspend_reason=spec_last_suspend_reason,
    )


def parse_moe_routing_truncation(
    document: Mapping[str, object] | None,
) -> MoeRoutingTruncationProjection | None:
    """Parse closed typed ``moe_routing`` truncation metadata (Seam 4)."""
    if not isinstance(document, Mapping):
        return None
    candidates: list[object] = [document.get("moe_routing")]
    diag = _select_backend_diagnostics(document)
    if diag is not None:
        candidates.append(diag.get("moe_routing"))
    backends = document.get("backends")
    if isinstance(backends, list):
        for entry in backends:
            if isinstance(entry, Mapping):
                candidates.append(entry.get("moe_routing"))
    raw = next((item for item in candidates if isinstance(item, Mapping)), None)
    if raw is None:
        return None
    schema_raw = raw.get("schema", raw.get("schema_version", ""))
    schema = scrub_doctor_text(schema_raw)[:128] if isinstance(schema_raw, str) else ""
    truncated_raw = raw.get("truncated", False)
    if type(truncated_raw) is not bool:
        return None
    omitted_layers = _as_nonneg_int(raw.get("omitted_layers", 0))
    omitted_experts = _as_nonneg_int(raw.get("omitted_experts", 0))
    if omitted_layers is None or omitted_experts is None:
        return None
    layers_val = raw.get("layers")
    reported_layers: int | None = None
    if isinstance(layers_val, list):
        reported_layers = len(layers_val)
    else:
        reported_layers = _as_nonneg_int(raw.get("reported_layers"))
    return MoeRoutingTruncationProjection(
        schema=schema,
        truncated=truncated_raw,
        omitted_layers=omitted_layers,
        omitted_experts=omitted_experts,
        reported_layers=reported_layers,
    )


def _count_json_nodes(obj: object) -> int:
    if isinstance(obj, Mapping):
        return 1 + sum(_count_json_nodes(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return 1 + sum(_count_json_nodes(v) for v in obj)
    return 1


def project_moe_routing_event(
    document_or_projection: Mapping[str, object] | MoeRoutingTruncationProjection | None,
    *,
    max_nodes: int = _MAX_MOE_ROUTING_EVENT_NODES,
) -> dict[str, object] | None:
    """Emit a bounded aggregate ``moe_routing`` event guaranteed <= ``max_nodes`` (Seam 4)."""
    proj = (
        document_or_projection
        if isinstance(document_or_projection, MoeRoutingTruncationProjection)
        else parse_moe_routing_truncation(document_or_projection)
    )
    if proj is None:
        return None
    cap = max(8, min(max_nodes, _MAX_MOE_ROUTING_EVENT_NODES))
    payload: dict[str, object] = {
        "schema": proj.schema,
        "truncated": proj.truncated,
        "omitted_layers": proj.omitted_layers,
        "omitted_experts": proj.omitted_experts,
    }
    if proj.reported_layers is not None:
        payload["reported_layers"] = proj.reported_layers
    if _count_json_nodes(payload) > cap:
        payload = {
            "schema": proj.schema,
            "truncated": proj.truncated,
            "omitted_layers": proj.omitted_layers,
            "omitted_experts": proj.omitted_experts,
        }
    return payload


def parse_model_footprints(
    document: Mapping[str, object] | None,
) -> tuple[ModelFootprintProjection, ...]:
    """Parse bounded ``models[].footprint.{ram,vram}`` nonnegative byte counts (Seam 5)."""
    if not isinstance(document, Mapping):
        return ()
    models = document.get("models")
    if not isinstance(models, list):
        return ()
    out: list[ModelFootprintProjection] = []
    for item in models[:_MAX_MODEL_FOOTPRINTS]:
        if not isinstance(item, Mapping):
            continue
        fp = item.get("footprint")
        if not isinstance(fp, Mapping):
            continue
        raw_id = item.get("id", item.get("model", item.get("name", "")))
        model_id = scrub_doctor_text(raw_id)[:256] if isinstance(raw_id, str) else ""
        ram = _as_nonneg_int(fp.get("ram")) if fp.get("ram") is not None else None
        vram = _as_nonneg_int(fp.get("vram")) if fp.get("vram") is not None else None
        out.append(ModelFootprintProjection(model_id=model_id, ram_bytes=ram, vram_bytes=vram))
    return tuple(out)


_FUSED_Q8_PER_PATH_KEYS: tuple[str, ...] = (
    "topk_gumbel_calls",
    "topk_gumbel_hits",
    "topk_gumbel_fallbacks",
    "wave15i_calls",
    "wave15i_hits",
    "wave15i_fallbacks",
)


def _select_decode_diagnostics_field(
    document: Mapping[str, object] | None,
    field_name: str,
) -> Mapping[str, object] | None:
    """Select a diagnostics sub-object across backend, effective-execution, runtime, and direct maps."""
    if not isinstance(document, Mapping):
        return None
    candidates: list[Mapping[str, object]] = []
    backends = document.get("backends")
    if isinstance(backends, list):
        default_diags: list[Mapping[str, object]] = []
        other_diags: list[Mapping[str, object]] = []
        for entry in backends:
            if not isinstance(entry, Mapping):
                continue
            rt = entry.get("runtime")
            if not isinstance(rt, Mapping):
                continue
            diag = rt.get("diagnostics")
            if isinstance(diag, Mapping):
                if entry.get("default") is True:
                    default_diags.append(diag)
                else:
                    other_diags.append(diag)
        candidates.extend(default_diags)
    eff_diag = document.get("effective_execution_diagnostics")
    if isinstance(eff_diag, Mapping):
        candidates.append(eff_diag)
    runtime_obj = document.get("runtime")
    if isinstance(runtime_obj, Mapping):
        rt_diag = runtime_obj.get("diagnostics")
        if isinstance(rt_diag, Mapping):
            candidates.append(rt_diag)
    direct = document.get("diagnostics")
    if isinstance(direct, Mapping):
        candidates.append(direct)
    if isinstance(backends, list):
        candidates.extend(other_diags)
    for diag in candidates:
        if field_name in diag:
            raw = diag.get(field_name)
            return raw if isinstance(raw, Mapping) else None
    return None


def parse_fused_q8_lm_head(
    document: Mapping[str, object] | None,
) -> FusedQ8LmHeadProjection | None:
    """Parse optional ``fused_q8_lm_head`` diagnostics counters when present (Seam 5 / Wave-15S).

    Accepts SI's native ``"calls"`` key and legacy/alias ``"attempts"``. If both
    are present and non-null, they must agree as equal non-negative integers.
    Backwards-compatible with 3-key payloads while also extracting optional
    ``topk_gumbel_*``, ``wave15i_*``, and ``enabled`` fields when present.
    """
    raw = _select_decode_diagnostics_field(document, "fused_q8_lm_head")
    if raw is None:
        return None
    has_calls = "calls" in raw and raw["calls"] is not None
    has_attempts = "attempts" in raw and raw["attempts"] is not None
    if has_calls and has_attempts:
        calls_val = _as_nonneg_int(raw["calls"])
        attempts_val = _as_nonneg_int(raw["attempts"])
        if calls_val is None or attempts_val is None or calls_val != attempts_val:
            return None
        attempts: int | None = calls_val
    elif has_calls:
        attempts = _as_nonneg_int(raw["calls"])
    elif has_attempts:
        attempts = _as_nonneg_int(raw["attempts"])
    else:
        attempts = 0
    hits = _as_nonneg_int(raw.get("hits", 0))
    fallbacks = _as_nonneg_int(raw.get("fallbacks", 0))
    if attempts is None or hits is None or fallbacks is None:
        return None
    per_path_values: dict[str, int | None] = {}
    for key in _FUSED_Q8_PER_PATH_KEYS:
        val_raw = raw.get(key)
        if val_raw is None:
            per_path_values[key] = None
        else:
            parsed = _as_nonneg_int(val_raw)
            if parsed is None:
                return None
            per_path_values[key] = parsed
    has_per_path = all(per_path_values[key] is not None for key in _FUSED_Q8_PER_PATH_KEYS)
    per_path: dict[str, int] = {
        key: (per_path_values[key] if has_per_path and per_path_values[key] is not None else 0)
        for key in _FUSED_Q8_PER_PATH_KEYS
    }
    enabled_raw = raw.get("enabled")
    enabled: bool | None
    if enabled_raw is None:
        enabled = None
    elif type(enabled_raw) is bool:
        enabled = enabled_raw
    else:
        return None
    return FusedQ8LmHeadProjection(
        attempts=attempts,
        hits=hits,
        fallbacks=fallbacks,
        topk_gumbel_calls=per_path["topk_gumbel_calls"],
        topk_gumbel_hits=per_path["topk_gumbel_hits"],
        topk_gumbel_fallbacks=per_path["topk_gumbel_fallbacks"],
        wave15i_calls=per_path["wave15i_calls"],
        wave15i_hits=per_path["wave15i_hits"],
        wave15i_fallbacks=per_path["wave15i_fallbacks"],
        has_per_path_breakdown=has_per_path,
        enabled=enabled,
    )


def parse_tree_draft_verify(
    document: Mapping[str, object] | None,
) -> TreeDraftVerifyProjection | None:
    """Parse optional SI ``tree_draft_verify`` diagnostics counters (Wave-15S).

    Requires all 5 keys to be explicitly present as non-negative ``int`` values.
    """
    raw = _select_decode_diagnostics_field(document, "tree_draft_verify")
    if raw is None:
        return None
    required_keys = (
        "calls",
        "invalid_fallbacks",
        "accepted_draws",
        "resampled_draws",
        "total_attempts",
    )
    if not all(key in raw for key in required_keys):
        return None
    calls = _as_nonneg_int(raw["calls"])
    invalid_fallbacks = _as_nonneg_int(raw["invalid_fallbacks"])
    accepted_draws = _as_nonneg_int(raw["accepted_draws"])
    resampled_draws = _as_nonneg_int(raw["resampled_draws"])
    total_attempts = _as_nonneg_int(raw["total_attempts"])
    if (
        calls is None
        or invalid_fallbacks is None
        or accepted_draws is None
        or resampled_draws is None
        or total_attempts is None
    ):
        return None
    return TreeDraftVerifyProjection(
        calls=calls,
        invalid_fallbacks=invalid_fallbacks,
        accepted_draws=accepted_draws,
        resampled_draws=resampled_draws,
        total_attempts=total_attempts,
    )


_PREFIX_COALESCER_BASE_KEYS: tuple[str, ...] = (
    "coalesced_groups",
    "coalesced_followers",
    "coalesced_tokens_saved",
    "coalesce_fallbacks_timeout",
    "coalesce_fallbacks_producer_failed",
    "coalescer_active_groups",
)
_PREFIX_COALESCER_ROLE_KEYS: tuple[str, ...] = (
    "active_slots",
    "producer_slots",
    "held_follower_slots",
)


def _as_nonneg_safe_int(val: object) -> int | None:
    if type(val) is int and 0 <= val <= _JS_SAFE_INT_MAX:
        return val
    return None


def _scrub_bounded_model_id(raw_id: str, *, limit: int = 128) -> str:
    cleaned = scrub_doctor_text(raw_id)
    ascii_only = "".join(ch for ch in cleaned if 32 <= ord(ch) <= 126)
    return ascii_only.strip()[:limit]


def parse_prefix_coalescer(
    document: Mapping[str, object] | None,
) -> PrefixCoalescerProjection | None:
    """Parse optional SI ``prefix_coalescer`` diagnostics counters (Wave-15T).

    Supports both Wave-15T 9-key payloads (with ``active_slots``,
    ``producer_slots``, ``held_follower_slots``) and legacy 6-key/7-key
    payloads without role breakdown. Tolerates relaxed-atomic in-flight reads
    (no cross-counter equality enforced).
    """
    raw = _select_decode_diagnostics_field(document, "prefix_coalescer")
    if raw is None:
        return None
    if not all(key in raw for key in _PREFIX_COALESCER_BASE_KEYS):
        return None
    base_vals: dict[str, int] = {}
    for key in _PREFIX_COALESCER_BASE_KEYS:
        parsed = _as_nonneg_safe_int(raw[key])
        if parsed is None:
            return None
        base_vals[key] = parsed
    has_active = "active_slots" in raw
    has_producer = "producer_slots" in raw
    has_follower = "held_follower_slots" in raw
    has_role = has_producer or has_follower
    if has_role and not (has_active and has_producer and has_follower):
        return None
    role_parsed: dict[str, int | None] = {}
    for key in _PREFIX_COALESCER_ROLE_KEYS:
        if key not in raw:
            role_parsed[key] = None
        else:
            parsed = _as_nonneg_safe_int(raw[key])
            if parsed is None:
                return None
            role_parsed[key] = parsed
    return PrefixCoalescerProjection(
        coalesced_groups=base_vals["coalesced_groups"],
        coalesced_followers=base_vals["coalesced_followers"],
        coalesced_tokens_saved=base_vals["coalesced_tokens_saved"],
        coalesce_fallbacks_timeout=base_vals["coalesce_fallbacks_timeout"],
        coalesce_fallbacks_producer_failed=base_vals["coalesce_fallbacks_producer_failed"],
        coalescer_active_groups=base_vals["coalescer_active_groups"],
        active_slots=(role_parsed["active_slots"] or 0) if has_role else 0,
        producer_slots=(role_parsed["producer_slots"] or 0) if has_role else 0,
        held_follower_slots=(role_parsed["held_follower_slots"] or 0) if has_role else 0,
        has_role_breakdown=has_role,
    )


def parse_cplm_q8_projection_bytes(
    document: Mapping[str, object] | None,
) -> int | None:
    """Parse validated non-negative safe int ``cplm.q8_projection_bytes`` when present."""
    raw = _select_decode_diagnostics_field(document, "cplm")
    if raw is None or "q8_projection_bytes" not in raw:
        return None
    return _as_nonneg_safe_int(raw.get("q8_projection_bytes"))


def parse_cplm_max_pointer_key_bytes(
    document: Mapping[str, object] | None,
) -> int | None:
    """Parse validated non-negative safe int ``cplm.max_pointer_key_bytes`` when present."""
    raw = _select_decode_diagnostics_field(document, "cplm")
    if raw is None or "max_pointer_key_bytes" not in raw:
        return None
    return _as_nonneg_safe_int(raw.get("max_pointer_key_bytes"))


def parse_cplm_resident_payload_bytes(
    document: Mapping[str, object] | None,
) -> int | None:
    """Parse validated non-negative safe int ``cplm.resident_payload_bytes`` when present."""
    raw = _select_decode_diagnostics_field(document, "cplm")
    if raw is None or "resident_payload_bytes" not in raw:
        return None
    return _as_nonneg_safe_int(raw.get("resident_payload_bytes"))


def parse_fused_q4_cpu_moe_swiglu(
    document: Mapping[str, object] | None,
) -> FusedQ4CpuMoeProjection | None:
    """Parse optional SI ``fused_q4_cpu_moe_swiglu`` diagnostics safely (Wave-15W)."""
    raw = _select_decode_diagnostics_field(document, "fused_q4_cpu_moe_swiglu")
    if raw is None:
        return None
    requested_raw = raw.get("requested")
    effective_raw = raw.get("effective")
    if not isinstance(requested_raw, bool) or not isinstance(effective_raw, bool):
        return None
    executed = _as_nonneg_safe_int(raw.get("executed"))
    if executed is None:
        return None
    if "resident_bytes" in raw:
        resident_bytes = _as_nonneg_safe_int(raw.get("resident_bytes"))
        if resident_bytes is None:
            return None
    else:
        resident_bytes = 0
    down_had32: bool | None = None
    if "down_had32" in raw:
        down_had32_raw = raw.get("down_had32")
        if down_had32_raw is None:
            down_had32 = None
        elif isinstance(down_had32_raw, bool):
            down_had32 = down_had32_raw
        else:
            return None
    down_enc_raw = raw.get("down_encoding")
    down_encoding = scrub_doctor_text(down_enc_raw)[:32] if isinstance(down_enc_raw, str) else None
    reason_raw = raw.get("fallback_reason")
    fallback_reason = scrub_doctor_text(reason_raw)[:128] if isinstance(reason_raw, str) else ""
    return FusedQ4CpuMoeProjection(
        requested=requested_raw,
        effective=effective_raw,
        executed=executed,
        resident_bytes=resident_bytes,
        down_had32=down_had32,
        down_encoding=down_encoding,
        fallback_reason=fallback_reason,
    )


def _as_u32_int(val: object) -> int | None:
    if type(val) is int and 0 <= val <= _U32_MAX:
        return val
    return None


def parse_concurrent_spec_cost_gate(
    document: Mapping[str, object] | None,
) -> ConcurrentSpecCostGateProjection | None:
    """Parse closed typed SI ``concurrent_spec_cost_gate`` diagnostics (Wave-16A)."""
    raw = _select_decode_diagnostics_field(document, "concurrent_spec_cost_gate")
    if raw is None or not all(key in raw for key in _CONCURRENT_SPEC_COST_GATE_KEYS):
        return None
    plain_ema = _as_nonneg_float(raw["plain_ms_per_tok_ema"])
    spec_ema = _as_nonneg_float(raw["spec_ms_per_tok_ema"])
    if plain_ema is None or spec_ema is None:
        return None
    if plain_ema == 0.0:
        plain_ema = 0.0
    if spec_ema == 0.0:
        spec_ema = 0.0
    plain_samples = _as_u32_int(raw["plain_samples"])
    spec_samples = _as_u32_int(raw["spec_samples"])
    regression_trips = _as_u32_int(raw["regression_trips"])
    cooldown_remaining = _as_u32_int(raw["cooldown_remaining"])
    if (
        plain_samples is None
        or spec_samples is None
        or regression_trips is None
        or cooldown_remaining is None
    ):
        return None
    regressed_raw = raw["regressed"]
    if type(regressed_raw) is not bool:
        return None
    return ConcurrentSpecCostGateProjection(
        plain_ms_per_tok_ema=plain_ema,
        spec_ms_per_tok_ema=spec_ema,
        plain_samples=plain_samples,
        spec_samples=spec_samples,
        regression_trips=regression_trips,
        cooldown_remaining=cooldown_remaining,
        regressed=regressed_raw,
    )


class _NoRedirectHealthHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def fetch_loopback_json_health(
    base_url: str,
    *,
    timeout_seconds: float = 2.0,
    max_bytes: int = 262_144,
) -> tuple[str, Mapping[str, object] | None]:
    """Fetch ``GET <origin>/v1/sonder/health`` strictly from literal loopback HTTP.

    Disables ambient HTTP proxies and redirects. Returns
    ``(status, document_or_none)`` where ``status`` is one of ``"ok"``,
    ``"refused_non_loopback"``, ``"unreachable"``, or ``"malformed_health"``.
    """
    stripped = base_url.strip()
    if not stripped:
        return "refused_non_loopback", None
    try:
        parts = urlsplit(stripped)
        port = parts.port
    except ValueError:
        return "refused_non_loopback", None
    if (
        parts.scheme != "http"
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
        or parts.hostname is None
        or port is None
    ):
        return "refused_non_loopback", None
    raw_host = parts.hostname.lower()
    if raw_host == "127.0.0.1":
        safe_host = "127.0.0.1"
    elif raw_host == "::1":
        safe_host = "[::1]"
    elif raw_host == "localhost":
        safe_host = "localhost"
    else:
        return "refused_non_loopback", None
    safe_port = int(port)
    if not 1 <= safe_port <= 65535:
        return "refused_non_loopback", None
    raw_timeout = 2.0
    if not isinstance(timeout_seconds, bool) and isinstance(timeout_seconds, (int, float)):
        cand_timeout = float(timeout_seconds)
        if math.isfinite(cand_timeout):
            raw_timeout = cand_timeout
    bounded_timeout = max(0.1, min(raw_timeout, 10.0))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHealthHandler(),
    )
    req = urllib.request.Request(
        f"http://{safe_host}:{safe_port}/v1/sonder/health",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=bounded_timeout) as resp:
            raw_bytes = resp.read(max_bytes + 1)
    except (OSError, urllib.error.URLError, http.client.HTTPException, TimeoutError):
        return "unreachable", None
    if len(raw_bytes) > max_bytes:
        return "malformed_health", None
    try:
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=lambda _c: (_ for _ in ()).throw(
                ValueError("non-standard JSON constant")
            ),
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "malformed_health", None
    if not isinstance(parsed, Mapping):
        return "malformed_health", None
    return "ok", parsed


def summarize_decode_telemetry(
    document: Mapping[str, object] | None,
    *,
    source: str = "unavailable",
    snapshot: HealthSnapshot | None = None,
) -> dict[str, Any]:
    """Normalize SI decode, coalescer, CPLM, and HealthSnapshot telemetry without probing."""
    eff_snap: HealthSnapshot | None = snapshot
    eff_doc: Mapping[str, object] | None = document
    if eff_snap is None and eff_doc is not None:
        eff_snap = HealthSnapshot(
            base_url="",
            state="ready",
            detail="",
            checked_at=datetime.now(timezone.utc),
            checked_monotonic=0.0,
            document=eff_doc,
        )
    elif eff_snap is not None and eff_doc is None:
        eff_doc = eff_snap.document

    q8 = parse_fused_q8_lm_head(eff_doc)
    tree = parse_tree_draft_verify(eff_doc)
    coalescer = parse_prefix_coalescer(eff_doc)
    cplm_q8_bytes = parse_cplm_q8_projection_bytes(eff_doc)
    cplm_ptr_bytes = parse_cplm_max_pointer_key_bytes(eff_doc)
    cplm_res_bytes = parse_cplm_resident_payload_bytes(eff_doc)

    bp_proj = eff_snap.batch_planner_preemption if eff_snap is not None else None
    est_proj = eff_snap.batch_planner_estimator if eff_snap is not None else None
    q4_moe_proj = eff_snap.fused_q4_cpu_moe_swiglu if eff_snap is not None else None
    spec_gate_proj = eff_snap.concurrent_spec_cost_gate if eff_snap is not None else None
    prefix_checkpoint_malformed = (
        bool(eff_snap.prefix_checkpoint_malformed) if eff_snap is not None else False
    )
    moe_proj = eff_snap.moe_routing_truncation if eff_snap is not None else None
    raw_footprints = eff_snap.model_footprints if eff_snap is not None else ()

    q8_payload: dict[str, Any] | None = None
    if q8 is not None:
        q8_payload = {
            "calls": q8.attempts,
            "hits": q8.hits,
            "fallbacks": q8.fallbacks,
            "topk_gumbel_calls": q8.topk_gumbel_calls,
            "topk_gumbel_hits": q8.topk_gumbel_hits,
            "topk_gumbel_fallbacks": q8.topk_gumbel_fallbacks,
            "wave15i_calls": q8.wave15i_calls,
            "wave15i_hits": q8.wave15i_hits,
            "wave15i_fallbacks": q8.wave15i_fallbacks,
            "has_per_path_breakdown": q8.has_per_path_breakdown,
        }
        if q8.enabled is not None:
            q8_payload["enabled"] = q8.enabled

    bp_payload: dict[str, object] | None = None
    if bp_proj is not None:
        bp_payload = bp_proj.to_dict()
        victim = bp_payload.get("last_victim_action")
        if isinstance(victim, str):
            bp_payload["last_victim_action"] = scrub_doctor_text(victim)[:64]

    moe_payload: dict[str, object] | None = None
    if moe_proj is not None:
        moe_payload = moe_proj.to_dict()
        schema_val = moe_payload.get("schema")
        if isinstance(schema_val, str):
            moe_payload["schema"] = scrub_doctor_text(schema_val)[:128]

    footprints_payload: list[dict[str, object]] = [
        {
            "model_id": _scrub_bounded_model_id(fp.model_id),
            "ram_bytes": fp.ram_bytes,
            "vram_bytes": fp.vram_bytes,
        }
        for fp in raw_footprints[:_MAX_MODEL_FOOTPRINTS]
    ]

    available = bool(
        q8_payload is not None
        or tree is not None
        or coalescer is not None
        or cplm_q8_bytes is not None
        or cplm_ptr_bytes is not None
        or cplm_res_bytes is not None
        or q4_moe_proj is not None
        or spec_gate_proj is not None
        or bp_payload is not None
        or est_proj is not None
        or prefix_checkpoint_malformed
        or moe_payload is not None
        or footprints_payload
    )
    return {
        "available": available,
        "source": source,
        "fused_q8_lm_head": q8_payload,
        "tree_draft_verify": tree.to_dict() if tree is not None else None,
        "prefix_coalescer": coalescer.to_dict() if coalescer is not None else None,
        "cplm_q8_projection_bytes": cplm_q8_bytes,
        "cplm_max_pointer_key_bytes": cplm_ptr_bytes,
        "cplm_resident_payload_bytes": cplm_res_bytes,
        "fused_q4_cpu_moe_swiglu": q4_moe_proj.to_dict() if q4_moe_proj is not None else None,
        "concurrent_spec_cost_gate": spec_gate_proj.to_dict() if spec_gate_proj is not None else None,
        "batch_planner_preemption": bp_payload,
        "batch_planner_estimator": est_proj.to_dict() if est_proj is not None else None,
        "prefix_checkpoint_malformed": prefix_checkpoint_malformed,
        "moe_routing_truncation": moe_payload,
        "model_footprints": footprints_payload,
    }


_U64_MAX = (1 << 64) - 1
_JS_SAFE_INT_MAX = (1 << 53) - 1
_PREFIX_CHECKPOINT_COUNTERS: tuple[str, ...] = (
    "prefix_checkpoint.checkpoints_planned",
    "prefix_checkpoint.checkpoints_captured",
    "prefix_checkpoint.captured_bytes",
    "prefix_checkpoint.slot_hits",
    "prefix_checkpoint.host_hits",
    "prefix_checkpoint.misses",
    "prefix_checkpoint.restored_tokens",
    "prefix_checkpoint.host_puts",
    "prefix_checkpoint.host_evictions",
    "prefix_checkpoint.host_rejected",
    "prefix_checkpoint.host_bytes",
    "prefix_checkpoint.host_entries",
)
_PREFIX_CHECKPOINT_KEY_SET = frozenset(_PREFIX_CHECKPOINT_COUNTERS)
_CANONICAL_DECIMAL_RE = re.compile(r"^(?:0|[1-9][0-9]{0,19})\Z")
_KV_ROTATION_VERDICTS = frozenset({"supported", "unsupported", "unknown"})
_KV_ROTATION_REASONS = frozenset({
    "supported",
    "model_attn_rot_unknown",
    "disabled_by_env:LLAMA_ATTN_ROT_DISABLE",
    "model_attn_rot_disabled",
    "missing_architecture",
    "non_attention_kv_architecture",
    "zero_head_count",
    "head_metadata_inconclusive",
    "heterogeneous_head_count",
    "invalid_embedding_head_ratio",
    "head_dim_not_multiple_of_64",
    "swa_head_dim_not_multiple_of_64",
    "metadata_unavailable",
})


def _parse_u64_safe(val: object) -> int | str | None:
    """Accept uint64 int or canonical decimal string; emit str above 2**53-1."""
    if isinstance(val, bool):
        return None
    if type(val) is int:
        if 0 <= val <= _U64_MAX:
            return str(val) if val > _JS_SAFE_INT_MAX else val
        return None
    if isinstance(val, str) and _CANONICAL_DECIMAL_RE.fullmatch(val):
        parsed = int(val)
        if 0 <= parsed <= _U64_MAX:
            return str(parsed) if parsed > _JS_SAFE_INT_MAX else parsed
    return None


@dataclass(frozen=True)
class PrefixCheckpointEventProjection:
    """Versioned, schema-validated projection of SI ``last_prefix_checkpoint_event`` (Seam 4)."""

    schema_version: str
    tokens: int
    elapsed_ms: float
    fields: Mapping[str, int | str]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "tokens": self.tokens,
            "elapsed_ms": self.elapsed_ms,
            "fields": dict(self.fields),
        }


@dataclass(frozen=True)
class KvRotationProjection:
    """Closed projection of SI ``kv_rotation`` verdict and bounded reason (Seam 4)."""

    supported: bool
    verdict: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "supported": self.supported,
            "verdict": self.verdict,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class W2RepackProjection:
    """Closed projection of SI ``w2_repack`` CCD1/W2 repack counters."""

    calls: int
    pq2_groups: int
    q4_groups: int
    groups: int
    ccd1_pinned: bool
    last_elapsed_us: int

    def to_dict(self) -> dict[str, object]:
        return {
            "calls": self.calls,
            "pq2_groups": self.pq2_groups,
            "q4_groups": self.q4_groups,
            "groups": self.groups,
            "ccd1_pinned": self.ccd1_pinned,
            "last_elapsed_us": self.last_elapsed_us,
        }


_I63_MAX = (1 << 63) - 1
_W2_REPACK_KEYS = frozenset({
    "calls",
    "pq2_groups",
    "q4_groups",
    "groups",
    "ccd1_pinned",
    "last_elapsed_us",
    "elapsed_us",
})


def _parse_w2_int(val: object) -> int | None:
    if type(val) is int and 0 <= val <= _I63_MAX:
        return val
    return None


def parse_w2_repack_diagnostics(
    document: Mapping[str, object] | None,
) -> W2RepackProjection | None:
    """Parse SI ``w2_repack`` from ``backends[].runtime.diagnostics`` or top-level.

    Distinguishes ``calls == 0`` from absent/malformed (``None``). Rejects
    unknown keys, non-bool ``ccd1_pinned``, booleans/negatives/oversized
    integers (>= 2**63), and inconsistent ``groups`` vs ``pq2_groups + q4_groups``.
    """
    diag = _select_backend_diagnostics(document)
    if diag is None:
        diag = _extract_diagnostics_map(document)
    if diag is None or "w2_repack" not in diag:
        return None
    raw = diag.get("w2_repack")
    if not isinstance(raw, Mapping):
        return None
    if not set(raw.keys()).issubset(_W2_REPACK_KEYS):
        return None
    calls = _parse_w2_int(raw.get("calls"))
    if calls is None:
        return None
    has_pq2 = "pq2_groups" in raw and raw["pq2_groups"] is not None
    has_q4 = "q4_groups" in raw and raw["q4_groups"] is not None
    has_groups = "groups" in raw and raw["groups"] is not None
    if has_pq2 != has_q4:
        return None
    if has_pq2 and has_q4:
        pq2_groups = _parse_w2_int(raw.get("pq2_groups"))
        q4_groups = _parse_w2_int(raw.get("q4_groups"))
        if pq2_groups is None or q4_groups is None:
            return None
        total_sum = pq2_groups + q4_groups
        if total_sum > _I63_MAX:
            return None
        if has_groups:
            groups_val = _parse_w2_int(raw.get("groups"))
            if groups_val is None or groups_val != total_sum:
                return None
            groups = groups_val
        else:
            groups = total_sum
    elif has_groups:
        groups_val = _parse_w2_int(raw.get("groups"))
        if groups_val is None:
            return None
        pq2_groups = 0
        q4_groups = 0
        groups = groups_val
    else:
        return None
    ccd1_raw = raw.get("ccd1_pinned")
    if type(ccd1_raw) is not bool:
        return None
    ccd1_pinned = ccd1_raw
    has_last = "last_elapsed_us" in raw and raw["last_elapsed_us"] is not None
    has_alias = "elapsed_us" in raw and raw["elapsed_us"] is not None
    if has_last and has_alias:
        last_val = _parse_w2_int(raw.get("last_elapsed_us"))
        alias_val = _parse_w2_int(raw.get("elapsed_us"))
        if last_val is None or alias_val is None or last_val != alias_val:
            return None
        last_elapsed_us = last_val
    elif has_last:
        last_val = _parse_w2_int(raw.get("last_elapsed_us"))
        if last_val is None:
            return None
        last_elapsed_us = last_val
    elif has_alias:
        alias_val = _parse_w2_int(raw.get("elapsed_us"))
        if alias_val is None:
            return None
        last_elapsed_us = alias_val
    else:
        last_elapsed_us = 0
    return W2RepackProjection(
        calls=calls,
        pq2_groups=pq2_groups,
        q4_groups=q4_groups,
        groups=groups,
        ccd1_pinned=ccd1_pinned,
        last_elapsed_us=last_elapsed_us,
    )


_LAZY_TREE2_REQUIRED_KEYS = frozenset({
    "calls",
    "ordinary_b1",
    "root_b2",
    "preview_evals",
    "fallback_uncalibrated",
})
_LAZY_TREE2_ALLOWED_KEYS = _LAZY_TREE2_REQUIRED_KEYS | frozenset({"greedy_fixed_b3_plus"})
_TREE2_LAZY_SCHEMA = "cplm_tree2_lazy_pregate_v1"
_HEX64_LOWER = frozenset("0123456789abcdef")


def _parse_lazy_tree2_counters(raw_obj: object) -> dict[str, int] | None:
    if not isinstance(raw_obj, Mapping):
        return None
    keys = set(raw_obj.keys())
    if not keys.issubset(_LAZY_TREE2_ALLOWED_KEYS) or not _LAZY_TREE2_REQUIRED_KEYS.issubset(keys):
        return None
    out: dict[str, int] = {}
    for key in _LAZY_TREE2_REQUIRED_KEYS:
        val = _parse_w2_int(raw_obj.get(key))
        if val is None:
            return None
        out[key] = val
    if "greedy_fixed_b3_plus" in raw_obj:
        val_b3 = _parse_w2_int(raw_obj.get("greedy_fixed_b3_plus"))
        if val_b3 is None:
            return None
        out["greedy_fixed_b3_plus"] = val_b3
    else:
        out["greedy_fixed_b3_plus"] = 0
    total = (
        out["ordinary_b1"]
        + out["root_b2"]
        + out["preview_evals"]
        + out["greedy_fixed_b3_plus"]
        + out["fallback_uncalibrated"]
    )
    if total > _I63_MAX or out["calls"] != total:
        return None
    return {
        "calls": out["calls"],
        "ordinary_b1": out["ordinary_b1"],
        "root_b2": out["root_b2"],
        "preview_evals": out["preview_evals"],
        "greedy_fixed_b3_plus": out["greedy_fixed_b3_plus"],
        "fallback_uncalibrated": out["fallback_uncalibrated"],
    }


def parse_cplm_diagnostics(
    document: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Parse closed non-generating SI ``cplm`` status fields when present."""
    diag = _select_backend_diagnostics(document)
    if diag is None:
        diag = _extract_diagnostics_map(document)
    if diag is None or "cplm" not in diag:
        return None
    raw = diag.get("cplm")
    if not isinstance(raw, Mapping):
        return None

    def _opt_str(key: str) -> str | None:
        val = raw.get(key)
        if isinstance(val, str) and 1 <= len(val) <= 96 and val.isascii():
            return val
        return None

    def _opt_bool(key: str) -> bool | None:
        val = raw.get(key)
        return val if type(val) is bool else None

    lazy_schema_raw = raw.get("tree2_lazy_schema")
    lazy_schema = (
        lazy_schema_raw
        if isinstance(lazy_schema_raw, str)
        and 1 <= len(lazy_schema_raw) <= 96
        and lazy_schema_raw.isascii()
        and lazy_schema_raw == _TREE2_LAZY_SCHEMA
        else None
    )
    lazy_sha_raw = raw.get("tree2_lazy_sha256")
    lazy_sha = (
        lazy_sha_raw
        if isinstance(lazy_sha_raw, str)
        and len(lazy_sha_raw) == 64
        and _HEX64_LOWER.issuperset(lazy_sha_raw)
        else None
    )
    lazy_src = raw.get("lazy_tree2") if "lazy_tree2" in raw else diag.get("lazy_tree2")
    lazy_counters = _parse_lazy_tree2_counters(lazy_src) if lazy_src is not None else None

    return {
        "tree2_budget_active": _opt_bool("tree2_budget_active"),
        "tree2_budget_schema": _opt_str("tree2_budget_schema"),
        "tree2_draft_active": _opt_bool("tree2_draft_active"),
        "richgate_schema": _opt_str("richgate_schema"),
        "tree2_lazy_active": _opt_bool("tree2_lazy_active"),
        "tree2_lazy_schema": lazy_schema,
        "tree2_lazy_sha256": lazy_sha,
        "lazy_tree2": lazy_counters,
    }


@dataclass(frozen=True)
class SpeculativeDistributionProjection:
    """Closed projection of SI ``speculative_distribution`` verifier metrics (Seam 6)."""

    verifier_mode: str
    sample_count: int
    window_capacity: int
    mean_expected_acceptance: float
    mean_tv_distance: float
    observed_accept_rate: float
    finite: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "verifier_mode": self.verifier_mode,
            "sample_count": self.sample_count,
            "window_capacity": self.window_capacity,
            "mean_expected_acceptance": self.mean_expected_acceptance,
            "mean_tv_distance": self.mean_tv_distance,
            "observed_accept_rate": self.observed_accept_rate,
            "finite": self.finite,
        }


def _extract_diagnostics_map(document: Mapping[str, object] | None) -> Mapping[str, object] | None:
    if not isinstance(document, Mapping):
        return None
    direct = document.get("diagnostics")
    if isinstance(direct, Mapping):
        return direct
    runtime_obj = document.get("runtime")
    if isinstance(runtime_obj, Mapping):
        nested = runtime_obj.get("diagnostics")
        if isinstance(nested, Mapping):
            return nested
    # Fall back to the selected backend's diagnostics map (full SI /health shape).
    return _select_backend_diagnostics(document)


def parse_speculative_distribution(
    document: Mapping[str, object] | None,
) -> SpeculativeDistributionProjection | None:
    """Parse SI ``speculative_distribution`` from ``backends[].runtime.diagnostics`` or top-level.

    Returns ``None`` when absent or malformed; preserves measured ``0.0`` values.
    """
    diag = _select_backend_diagnostics(document)
    if diag is None or "speculative_distribution" not in diag:
        return None
    raw = diag.get("speculative_distribution")
    if not isinstance(raw, Mapping):
        return None
    mode_raw = raw.get("verifier_mode")
    if not isinstance(mode_raw, str) or not mode_raw or len(mode_raw) > 64:
        return None
    sample_count = _as_nonneg_int(raw.get("sample_count"))
    window_capacity = _as_nonneg_int(raw.get("window_capacity"))
    mean_exp = _as_nonneg_float(raw.get("mean_expected_acceptance"))
    mean_tv = _as_nonneg_float(raw.get("mean_tv_distance"))
    obs_acc = _as_nonneg_float(raw.get("observed_accept_rate"))
    if (
        sample_count is None
        or window_capacity is None
        or mean_exp is None
        or mean_tv is None
        or obs_acc is None
    ):
        return None
    finite_raw = raw.get("finite")
    if finite_raw is None:
        finite = True
    elif type(finite_raw) is bool:
        finite = finite_raw
    else:
        return None
    return SpeculativeDistributionProjection(
        verifier_mode=mode_raw,
        sample_count=sample_count,
        window_capacity=window_capacity,
        mean_expected_acceptance=mean_exp,
        mean_tv_distance=mean_tv,
        observed_accept_rate=obs_acc,
        finite=finite,
    )


def parse_last_prefix_checkpoint_event(
    document: Mapping[str, object] | None,
) -> tuple[PrefixCheckpointEventProjection | None, bool]:
    """Parse ``last_prefix_checkpoint_event`` returning ``(projection, malformed_flag)``."""
    diag = _extract_diagnostics_map(document)
    if diag is None or "last_prefix_checkpoint_event" not in diag:
        return None, False
    raw = diag.get("last_prefix_checkpoint_event")
    if raw is None:
        return None, False
    if not isinstance(raw, Mapping):
        return None, True
    tokens = _as_nonneg_int(raw.get("tokens"))
    elapsed_ms = _as_nonneg_float(raw.get("elapsed_ms"))
    raw_fields = raw.get("fields")
    if tokens is None or elapsed_ms is None or not isinstance(raw_fields, Mapping):
        return None, True
    if set(raw_fields.keys()) != _PREFIX_CHECKPOINT_KEY_SET:
        return None, True
    clean_fields: dict[str, int | str] = {}
    for key in _PREFIX_CHECKPOINT_COUNTERS:
        safe_val = _parse_u64_safe(raw_fields.get(key))
        if safe_val is None:
            return None, True
        clean_fields[key] = safe_val
    return (
        PrefixCheckpointEventProjection(
            schema_version="sonder.si.prefix_checkpoint_event/1",
            tokens=tokens,
            elapsed_ms=elapsed_ms,
            fields=clean_fields,
        ),
        False,
    )


def parse_kv_rotation(
    document: Mapping[str, object] | None,
) -> KvRotationProjection | None:
    """Parse closed ``kv_rotation`` verdict and bounded reason from an SI health document."""
    diag = _extract_diagnostics_map(document)
    if diag is None:
        return None
    raw = diag.get("kv_rotation")
    if not isinstance(raw, Mapping):
        return None
    verdict_raw = raw.get("verdict", raw.get("support"))
    if isinstance(verdict_raw, str):
        verdict = verdict_raw.strip().lower()
    else:
        return None
    if verdict not in _KV_ROTATION_VERDICTS:
        return None
    supported_raw = raw.get("supported")
    if supported_raw is not None:
        if type(supported_raw) is not bool:
            return None
        supported = supported_raw
        if supported != (verdict == "supported"):
            return None
    else:
        supported = verdict == "supported"
    reason_raw = raw.get("reason")
    if not isinstance(reason_raw, str) or reason_raw not in _KV_ROTATION_REASONS:
        return None
    return KvRotationProjection(
        supported=supported,
        verdict=verdict,
        reason=reason_raw,
    )


@dataclass(frozen=True)
class HealthSnapshot:
    """One bounded health observation, cached for the configured TTL."""

    base_url: str
    state: str  # ready | degraded | unavailable
    detail: str
    checked_at: datetime
    checked_monotonic: float
    document: Mapping[str, object] | None = None
    api_mismatch: bool = False
    auth_rejected: bool = False
    host_rejected: bool = False
    overloaded: bool = False
    timed_out: bool = False
    busy: bool = False

    @property
    def api_version(self) -> object:
        return None if self.document is None else self.document.get("api_version")

    @property
    def dynamic_kv_capacity(self) -> DynamicKvCapacityProjection | None:
        return parse_dynamic_kv_capacity(self.document)

    @property
    def batch_planner_preemption(self) -> BatchPlannerPreemptionProjection | None:
        return parse_batch_planner_preemption(self.document)

    @property
    def batch_planner_estimator(self) -> BatchPlannerEstimatorProjection | None:
        return parse_batch_planner_estimator(self.document)

    @property
    def last_prefix_checkpoint_event(self) -> PrefixCheckpointEventProjection | None:
        proj, _malformed = parse_last_prefix_checkpoint_event(self.document)
        return proj

    @property
    def prefix_checkpoint_malformed(self) -> bool:
        _proj, malformed = parse_last_prefix_checkpoint_event(self.document)
        return malformed

    @property
    def kv_rotation(self) -> KvRotationProjection | None:
        return parse_kv_rotation(self.document)

    @property
    def speculative_distribution(self) -> SpeculativeDistributionProjection | None:
        return parse_speculative_distribution(self.document)

    @property
    def moe_routing_truncation(self) -> MoeRoutingTruncationProjection | None:
        return parse_moe_routing_truncation(self.document)

    @property
    def model_footprints(self) -> tuple[ModelFootprintProjection, ...]:
        return parse_model_footprints(self.document)

    @property
    def fused_q8_lm_head(self) -> FusedQ8LmHeadProjection | None:
        return parse_fused_q8_lm_head(self.document)

    @property
    def fused_q4_cpu_moe_swiglu(self) -> FusedQ4CpuMoeProjection | None:
        return parse_fused_q4_cpu_moe_swiglu(self.document)

    @property
    def concurrent_spec_cost_gate(self) -> ConcurrentSpecCostGateProjection | None:
        return parse_concurrent_spec_cost_gate(self.document)

    @property
    def tree_draft_verify(self) -> TreeDraftVerifyProjection | None:
        return parse_tree_draft_verify(self.document)

    @property
    def w2_repack(self) -> W2RepackProjection | None:
        return parse_w2_repack_diagnostics(self.document)

    @property
    def cplm_diagnostics(self) -> dict[str, object] | None:
        return parse_cplm_diagnostics(self.document)


@dataclass(frozen=True)
class Readiness:
    """How a request would fare right now; see ``readiness()``."""

    kind: str  # ready | unreachable | overloaded | misconfigured
    detail: str
    synthetic: bool = False


def _reported_api_version(document: Mapping[str, object]) -> object:
    """Top-level ``api_version``, else the error envelope's ``sonder`` field."""
    api = document.get("api_version")
    if api is None:
        extension = document.get("sonder")
        if isinstance(extension, dict):
            api = extension.get("api_version")
    return api


@dataclass(frozen=True)
class IdentityObservation:
    """What ``/v1/sonder/identity`` reported for one model.

    ``identity`` is ``None`` whenever Inference could not measure every field
    (``reason`` says why).  ``synthetic`` identities (the mock backend) are
    reported for display but are never usable as routing evidence.
    """

    model: str
    identity: BackendIdentity | None
    synthetic: bool
    reason: str | None


@dataclass(frozen=True)
class _RoutingHints:
    """Compact, prompt-free routing signals for cache-aware endpoint placement."""

    model: str
    prefix_key: str
    adapter_key: str
    estimated_prompt_tokens: int
    expected_decode_tokens: int


class SonderInferenceGateway(OpenAICompatibleGateway):
    """ModelGateway over ``sonder-infer serve`` (Inference HTTP API v1)."""

    def __init__(
        self, config: SonderInferenceConfig | None = None, *,
        transport=None, get_transport=None,
        raw_post_transport=None,
        request_admission: HostModelRequestAdmission | None = None,
        env: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        random: Callable[[], float] = random_module.random,
        ollama_pool=None,
        profile_cache: launch_profile_cache.ProfileCache | None = None,
        residency_probe: ResidencyProbe | None = None,
        is_model_resident: ResidencyProbe | None = None,
        locality_max_entries: int = DEFAULT_MAX_LOCALITY_ENTRIES,
        node_health_gate: NodeHealthGate | None = None,
    ) -> None:
        super().__init__(
            None,
            transport=transport or direct_post_transport,
            request_admission=request_admission,
            provider_label=PROVIDER_LABEL,
            extra_headers=lambda context: correlation_headers(context, self._env),
            http_error_classifier=self._classify_http_error,
            connect_error_classifier=self._classify_connect_error,
            get_transport=get_transport or direct_get_transport,
            residency_probe=residency_probe,
            is_model_resident=is_model_resident,
            spend_ledger=None,  # the owner's own LAN host: not metered
        )
        self._settings_override = config
        self._env = env
        self._monotonic = monotonic
        self._sleep = sleep
        self._random = random
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._ollama_pool = ollama_pool
        self._lock = threading.Lock()
        # Signalled whenever an inflight slot is released (shares ``_lock``).
        self._cond = threading.Condition(self._lock)
        self._refresh_lock = threading.Lock()
        self._health_cache: HealthSnapshot | None = None
        self._health_probe_monotonic = float("-inf")
        self._identity_cache: dict[tuple[str, str], tuple[float, IdentityObservation]] = {}
        self._identity_flights: dict[tuple[str, str], _IdentityFlight] = {}
        # ``/v1/models`` launch-profile metadata, shared process-wide by
        # default so every gateway instance (status, doctor, the chat loop's
        # context-fit check) costs one GET per endpoint per TTL.
        self._profile_cache = (
            profile_cache if profile_cache is not None else launch_profile_cache.shared_cache()
        )
        # Settings of the call in flight on this thread, so the transport's
        # error classifiers can name the endpoint and update its health.
        self._call = threading.local()
        self._si_warnings = WarningDeduper(logger, "sonder-inference")
        # Private-worker placement (primary only): one child gateway per
        # approved worker, rebuilt when its resolved settings change, plus the
        # in-flight count per endpoint and a rotation cursor for ties.
        self._transport_seams = (transport, get_transport)
        self._raw_post_transport = raw_post_transport
        self._kv_prefix_revocations_emitted = 0
        self._kv_prefix_revocations_http_200 = 0
        self._kv_prefix_revocations_failed = 0
        self._kv_prefix_last_revoke_generation = 0
        self._kv_prefix_last_attempted_generation = 0
        self._last_kv_prefix_inspect_receipt: dict[str, object] | None = None
        self._last_w2_repack_plan_receipt: dict[str, object] | None = None
        self._workers: dict[str, tuple[tuple, SonderInferenceGateway]] = {}
        self._inflight: dict[str, int] = {}
        # Calls in flight on this endpoint when it serves alone (no placement).
        self._local_inflight = 0
        self._cursor = 0
        # Observed milliseconds per output token per endpoint (EWMA of
        # successful calls), so a much slower endpoint only gets overflow.
        self._ms_per_token: dict[str, float] = {}
        # Observed prompt prefill ms/token, overall request latency EWMA, and
        # bounded prefix-locality cache keyed by (endpoint, model, adapter, prefix).
        self._prompt_ms_per_token: dict[str, float] = {}
        self._request_ewma_ms: dict[str, float] = {}
        self._locality_table = PrefixLocalityTable(max_entries=locality_max_entries)
        self._last_routing_decision: dict[str, object] | None = None
        self._last_batch_coalescing: dict[str, object] | None = None
        global _PROCESS_GATEWAY_OBSERVED
        with _PROCESS_COALESCING_LOCK:
            _PROCESS_GATEWAY_OBSERVED = True
        self._observed_health_snaps: dict[str, HealthSnapshot] = {}
        if node_health_gate is not None:
            self._node_health_gate = node_health_gate
        else:
            env_source = os.environ if env is None else env
            raw_baselines = str(env_source.get(ENV_NODE_HEALTH_BASELINES, "") or "").strip()
            parsed_baselines = None
            if raw_baselines:
                try:
                    parsed_baselines = parse_node_health_baselines(raw_baselines)
                except InvalidInput as exc:
                    logger.warning(
                        "ignoring malformed %s: %s",
                        ENV_NODE_HEALTH_BASELINES,
                        _bounded(exc),
                    )
            self._node_health_gate = NodeHealthGate(baselines=parsed_baselines)

    @property
    def node_health_gate(self) -> NodeHealthGate:
        return self._node_health_gate

    @property
    def last_batch_coalescing(self) -> dict[str, object] | None:
        local_diag = getattr(self._call, "batch_coalescing", None)
        if isinstance(local_diag, dict):
            return dict(local_diag)
        return self.last_process_batch_coalescing()

    def last_process_batch_coalescing(self) -> dict[str, object] | None:
        """Return the process-most-recent completed batch coalescing snapshot."""
        with self._lock:
            return (
                dict(self._last_batch_coalescing)
                if isinstance(self._last_batch_coalescing, dict)
                else None
            )

    def node_health_status(self) -> dict[str, dict[str, object]]:
        """Content-free per-endpoint health gate status (NAT-08 + pp/tg baselines)."""
        return self._node_health_gate.status(now=self._monotonic())

    def _display_node_health(self) -> dict[str, dict[str, object]]:
        """``node_health_status`` re-keyed by display URL (no remote paths)."""
        now = self._monotonic()
        shown: dict[str, dict[str, object]] = {}
        for raw_key, verdict in self._node_health_gate.status(now=now).items():
            label = _display_endpoint_key(raw_key)
            if label in shown:
                n = 2
                while "%s#%d" % (label, n) in shown:
                    n += 1
                label = "%s#%d" % (label, n)
            row = dict(verdict)
            row["endpoint"] = label
            row["degraded"] = self._node_health_gate.is_degraded(raw_key, now=now)
            shown[label] = row
        return shown

    def _observe_health_device_telemetry(
        self,
        endpoint_key: str,
        snapshot: HealthSnapshot | None,
        *,
        now: float,
    ) -> None:
        if snapshot is None or snapshot.document is None:
            return
        with self._lock:
            if self._observed_health_snaps.get(endpoint_key) is snapshot:
                return
            self._observed_health_snaps[endpoint_key] = snapshot
        gpus = parse_health_gpus(snapshot.document)
        host_spilled, vram_evicted = _extract_runtime_gpu_memory_signals(snapshot.document)
        if (
            gpus
            or host_spilled
            or vram_evicted
            or self._node_health_gate.has_device_observation(endpoint_key)
        ):
            self._node_health_gate.observe_device_telemetry(
                endpoint_key,
                gpus,
                now=now,
                host_spilled=host_spilled,
                vram_evicted=vram_evicted,
            )

    def _probe_model_residency(
        self, model: str, cfg: OpenAICompatibleConfig,
    ) -> bool | None:
        if self._residency_probe is not None:
            return super()._probe_model_residency(model, cfg)
        with self._lock:
            cached = self._health_cache
        if cached is None or cached.base_url != cfg.base_url or cached.document is None:
            return None
        models_raw = cached.document.get("models")
        if not isinstance(models_raw, list):
            return None
        matched: Mapping[str, object] | None = None
        for entry in models_raw:
            if not isinstance(entry, Mapping):
                continue
            if model == DEFAULT_MODEL:
                if entry.get("default") is True:
                    matched = entry
                    break
            elif entry.get("id") == model:
                matched = entry
                break
        if matched is None:
            return None
        resident = matched.get("resident")
        if type(resident) is bool:
            return resident
        state = matched.get("state")
        if isinstance(state, str):
            norm = state.strip().lower()
            if norm == "resident":
                return True
            if norm in ("unloaded", "unloading", "loading"):
                return False
        return None

    @property
    def last_response_meta(self) -> dict[str, object]:
        """Measurements for this thread's last call; failures clear old data."""
        return dict(getattr(self._call, "response_meta", {}))

    # -- configuration & consent ------------------------------------------

    def _advertised_capabilities(
        self,
        *,
        snap: HealthSnapshot | None = None,
    ) -> frozenset[str]:
        if snap is None:
            with self._lock:
                snap = self._health_cache
        if snap is not None and snap.state == "ready" and embeddings_supported(snap.document):
            return CAPABILITIES | frozenset({GATEWAY_CAPABILITY_EMBEDDINGS})
        return CAPABILITIES

    @property
    def capabilities(self) -> frozenset[str]:
        return self._advertised_capabilities()

    def settings(self) -> SonderInferenceConfig:
        """Resolve the current settings (env is read on every call)."""
        return self._settings_override or config_from_env(self._env)

    def _resolved_config(self) -> OpenAICompatibleConfig:
        settings = self.settings()
        return OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=settings.model,
        )

    @staticmethod
    def _is_loopback(base_url: str) -> bool:
        return is_loopback_url(base_url)

    def _enforce_consent(self, cfg: OpenAICompatibleConfig, context: OperationContext) -> None:
        settings = self.settings()
        check_endpoint_policy(settings)
        if settings.private_worker and context.private_node_allowed is False:
            raise Forbidden(
                "sonder-inference private worker %s skipped: consent (this "
                "operation context does not allow private nodes)"
                % settings.display_base_url
            )
        # An approved private worker is its own consent lane: it neither needs
        # nor grants cloud consent.  Every other non-loopback endpoint does.
        if not settings.loopback and not settings.private_worker and not context.cloud_allowed:
            raise Forbidden(
                "sonder-inference endpoint %s is not loopback and this "
                "operation context does not allow prompts to leave the machine"
                % settings.display_base_url
            )

    @staticmethod
    def _is_remote_cloud_backend(entry: Mapping[str, Any]) -> bool:
        """Whether a ``/v1/sonder/health`` ``backends[]`` entry names a remote cloud provider."""
        if entry.get("remote") is True:
            return True
        for key in ("name", "backend", "provider"):
            raw = entry.get(key)
            if isinstance(raw, str) and raw.strip().lower() == "ollama_cloud":
                return True
        return False

    @staticmethod
    def _health_model_matches(row: Mapping[str, Any], model: str) -> bool:
        """Whether a ``/v1/sonder/health`` ``models[]`` row resolves ``model``."""
        row_id = str(row.get("id") or row.get("model") or "").strip()
        if not row_id:
            return True
        if row_id == model:
            return True
        if model == DEFAULT_MODEL:
            if row.get("default") is True:
                return True
            sonder_meta = row.get("sonder")
            return isinstance(sonder_meta, Mapping) and sonder_meta.get("default") is True
        if model.casefold().endswith(_LATEST_SUFFIX) and row_id == model[: -len(_LATEST_SUFFIX)]:
            return True
        if ":" not in model and row_id == model + _LATEST_SUFFIX:
            return True
        return False

    def _is_remote_cloud_model(self, document: Mapping[str, Any] | None, model: str) -> bool:
        """Return True if SI health/model metadata marks ``model`` or backend as remote/cloud."""
        from ...domain.model_routing import is_cloud_model_name

        normalized_model = str(model or "").strip()
        if is_cloud_model_name(normalized_model):
            return True
        if not isinstance(document, Mapping):
            return False
        backend = str(document.get("backend") or "").strip().lower()
        if backend == "ollama_cloud":
            return True

        backends_raw = document.get("backends")
        backends = [
            entry for entry in backends_raw if isinstance(entry, Mapping)
        ] if isinstance(backends_raw, (list, tuple)) else []
        remote_backend_names = {"ollama_cloud"}
        any_remote_backend = False
        for entry in backends:
            if self._is_remote_cloud_backend(entry):
                any_remote_backend = True
                for key in ("name", "backend", "provider"):
                    raw = entry.get(key)
                    if isinstance(raw, str) and raw.strip():
                        remote_backend_names.add(raw.strip().lower())

        models_raw = document.get("models")
        models = [
            row for row in models_raw if isinstance(row, Mapping)
        ] if isinstance(models_raw, (list, tuple)) else []
        matched_rows = [row for row in models if self._health_model_matches(row, normalized_model)]

        all_matched_explicitly_local = bool(matched_rows)
        for row in matched_rows:
            row_id = str(row.get("id") or row.get("model") or "").strip()
            if is_cloud_model_name(row_id):
                return True
            if row.get("remote") is True:
                return True
            sonder_meta = row.get("sonder")
            if isinstance(sonder_meta, Mapping) and sonder_meta.get("remote") is True:
                return True
            row_backends: list[str] = []
            for candidate in (row.get("backend"), row.get("provider")):
                if isinstance(candidate, str) and candidate.strip():
                    row_backends.append(candidate.strip().lower())
            if isinstance(sonder_meta, Mapping):
                for candidate in (sonder_meta.get("backend"), sonder_meta.get("provider")):
                    if isinstance(candidate, str) and candidate.strip():
                        row_backends.append(candidate.strip().lower())
            if any(name in remote_backend_names for name in row_backends):
                return True
            if not row_backends:
                all_matched_explicitly_local = False

        if all_matched_explicitly_local:
            return False
        return any_remote_backend

    def _enforce_remote_model_consent(
        self, document: Mapping[str, Any] | None, model: str, context: OperationContext,
    ) -> None:
        """Fail closed before send when a loopback SI forwards to a remote cloud provider (RET-02)."""
        if not self._is_remote_cloud_model(document, model):
            return
        if not context.cloud_allowed:
            raise Forbidden(
                "model %r is served by a remote cloud provider on Sonder Inference and "
                "this operation context does not allow cloud prompts" % model
            )
        env = os.environ if self._env is None else self._env
        allow_cloud = str(env.get("SONDER_ALLOW_CLOUD", "") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if not allow_cloud:
            raise Forbidden(
                "model %r is served by a remote cloud provider on Sonder Inference; "
                "set SONDER_ALLOW_CLOUD=1 to opt in" % model
            )

    def select_model(self, request: ModelRequest, settings: SonderInferenceConfig) -> str:
        """Explicit option, else the tier map, else the configured default."""
        explicit = (request.options or {}).get("model")
        # The stable alias is Ollama-only: SI does not serve it, so it falls
        # through to the tier map exactly like an absent model.
        if explicit is not None and not is_stable_alias(explicit):
            if not isinstance(explicit, str) or not _MODEL_ID.fullmatch(explicit.strip()):
                raise InvalidInput("model option must be a 1-128 character model id")
            return si_wire_model_id(explicit, self._served_ids(self._peek_health(settings)))
        return settings.tier_models.get(request.tier or "", settings.model)

    @staticmethod
    def unreachable_error(
        settings: SonderInferenceConfig, reason: str, *, timed_out: bool = False,
    ) -> SonderInferenceUnreachable:
        """Build the one operator message for "Inference did not get it"."""
        summary = "Sonder Inference at %s is not reachable or not ready (%s)" % (
            settings.display_base_url, _bounded(reason),
        )
        return SonderInferenceUnreachable(
            "%s; start it with `sonder-infer serve`" % summary,
            reason=_bounded(reason), summary=summary, timed_out=timed_out,
        )

    # -- error classification (hooks of the shared transport) --------------

    def _classify_connect_error(self, reason: BaseException) -> SonderError | None:
        if isinstance(reason, ConnectionRefusedError):
            detail = "connection refused"
        elif isinstance(reason, socket.gaierror):
            detail = "host name does not resolve"
        else:
            return None
        self._mark_unavailable(detail)
        settings = getattr(self._call, "settings", None)
        if settings is None:
            return SonderInferenceUnreachable(
                "Sonder Inference is not reachable (%s); start it with "
                "`sonder-infer serve`" % detail, reason=detail,
            )
        return self.unreachable_error(settings, detail)

    @staticmethod
    def _forbidden(status: int, code: str, message: str) -> Forbidden:
        """403 forbidden_host/forbidden_origin is not a credentials problem."""
        label = "HTTP %d%s" % (status, " %s" % code if code else "")
        suffix = ": %s" % message if message else ""
        if code in ("forbidden_host", "forbidden_origin"):
            return Forbidden(
                "sonder-inference refused the request's %s (%s); the base URL "
                "host must be 127.0.0.1, localhost or [::1]%s"
                % ("Host" if code == "forbidden_host" else "Origin", label, suffix)
            )
        return Forbidden(
            "sonder-inference rejected the credentials (%s); check %s%s"
            % (label, ENV_API_KEY, suffix)
        )

    def _classify_http_error(
        self, status: int, body: bytes, headers: Any = None,
    ) -> SonderError | None:
        code, message = _error_fields(body)
        if status == 503 and code == "upstream_unreachable" and _proxy_upstream_unreachable(headers):
            # The fronting proxy (Caddy handle_errors) failed to dial the
            # upstream: nothing reached Sonder Inference, so it is retryable.
            detail = "HTTP 503 upstream_unreachable"
            return SonderInferenceUnreachable(
                "the proxy in front of sonder-inference could not reach it (%s)" % detail,
                reason=detail,
            )
        busy_timeout = status == 503 and code == "backend_unavailable" and "read timed out" in message.lower()
        message = _bounded(message)
        label = "HTTP %d%s" % (status, " %s" % code if code else "")
        suffix = ": %s" % message if message else ""
        if status == 503 and code == "not_ready":
            detail = "HTTP 503 not_ready"
            self._mark_unavailable(detail, state="degraded")
            settings = getattr(self._call, "settings", None)
            if settings is None:
                return SonderInferenceUnreachable(
                    "Sonder Inference is not ready (%s)" % detail, reason=detail,
                )
            return self.unreachable_error(settings, detail)
        if status == 503 and code == "overloaded":
            return SonderInferenceOverloaded("sonder-inference is at its connection limit (%s)" % label)
        if status == 503 and code == "preempted":
            # The endpoint is healthy: no health-cache mark, no circuit.
            raw = next((value for key, value in (headers or {}).items()
                        if str(key).lower() == "retry-after"), None)
            return SonderInferencePreempted(
                "sonder-inference preempted the request (%s)%s" % (label, suffix),
                retry_after=self._retry_after_seconds(raw),
            )
        if busy_timeout:
            return SonderInferenceBusyTimeout(
                "sonder-inference busy_timeout (%s)%s" % (label, suffix)
            )
        if status in (401, 403):
            return self._forbidden(status, code, message)
        if status == 429 and code == "overloaded":
            # SI uses 429 overloaded for both the queue-full rejection (nothing
            # executed) and the engine-scheduler rejection (openai.cpp:1322,
            # session.cpp:2464), which can follow prefill.  The two cannot be
            # told apart on the wire.  Retrying both is accepted on purpose:
            # in either case no output was delivered to the caller, and
            # generation is not a side effect.  Any other 429 stays final.
            return SonderInferenceOverloaded(
                "sonder-inference rejected the request before executing it (%s)" % label)
        if status == 429:
            return CapacityExceeded("sonder-inference scheduler rejected the request (%s)%s" % (label, suffix))
        if status in (400, 404, 405, 411, 413, 501):
            return InvalidInput("sonder-inference rejected the request (%s)%s" % (label, suffix))
        # 3xx (never followed), 408, 500, 503 backend_unavailable and anything
        # unexpected: the request may have reached the backend, so it is
        # never "unreachable".
        return DependencyUnavailable("sonder-inference failed the request (%s)%s" % (label, suffix))

    _classify_http_error.accepts_headers = True

    # -- health ------------------------------------------------------------

    def _mark_unavailable(self, detail: str, *, state: str = "unavailable") -> None:
        settings = getattr(self._call, "settings", None)
        if settings is None:
            return
        with self._lock:
            self._health_cache = HealthSnapshot(
                base_url=settings.base_url, state=state, detail=_bounded(detail),
                checked_at=self._wall_clock(), checked_monotonic=self._monotonic(),
            )

    def _fresh_cache(self, settings: SonderInferenceConfig, requested_at: float) -> HealthSnapshot | None:
        with self._lock:
            cached = self._health_cache
            probed_at = self._health_probe_monotonic
        if cached is None or cached.base_url != settings.base_url:
            return None
        if cached.busy:
            if requested_at - cached.checked_monotonic >= settings.health_stale_seconds:
                return None
            if probed_at > requested_at or requested_at - probed_at < settings.health_ttl_seconds:
                return cached
            return None
        # A snapshot taken after this caller asked is fresh whatever the TTL:
        # it is the single-flight probe another caller just finished.
        if (cached.checked_monotonic > requested_at
                or requested_at - cached.checked_monotonic < settings.health_ttl_seconds):
            return cached
        return None

    def cached_health(self) -> HealthSnapshot | None:
        """Return the last cached health observation without network probing."""
        with self._lock:
            return self._health_cache

    def decode_telemetry_summary(
        self,
        health_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract normalized SI decode & tree-draft counters without network probing."""
        if health_payload is not None:
            return summarize_decode_telemetry(health_payload, source="supplied")
        snap = self.cached_health()
        if snap is not None and isinstance(snap.document, Mapping):
            return summarize_decode_telemetry(snap.document, source="cached", snapshot=snap)
        return summarize_decode_telemetry(None, source="unavailable")

    def probe_active_capabilities(
        self,
        *,
        model: str | None = None,
        identity_reader: Callable[[], BackendIdentity] | None = None,
        cloud_allowed: bool = False,
        timeout_seconds: float = 10.0,
        force: bool = False,
        capabilities: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Explicitly opt-in to active protocol capability probing.

        When ``capabilities`` is provided, probes each named capability via
        :meth:`SonderInferenceProtocolProbe.probe_single_capability`. Otherwise
        runs the full 4-probe single-session :meth:`probe_capabilities` pass.
        Never invoked automatically by ``supports_*`` or read-only doctor/status paths.
        """
        import importlib

        requested_caps: list[str] | None = None
        if capabilities is not None:
            if isinstance(capabilities, (str, bytes)):
                raise ValueError(f"unsupported capability probe: {capabilities!r}")
            allowed_caps = ("embeddings", "structured_output", "logprobs", "tool_calling")
            requested_caps = []
            for cap in capabilities:
                if not isinstance(cap, str) or cap not in allowed_caps:
                    raise ValueError(f"unsupported capability probe: {cap!r}")
                requested_caps.append(cap)

        probe_mod: Any = importlib.import_module(
            "sonder_runtime.adapters.inference.sonder_inference_probe"
        )
        reader: Callable[[], BackendIdentity] = (
            identity_reader
            if identity_reader is not None
            else probe_mod.SonderInferenceIdentityReader(self, model=model)
        )
        probe = probe_mod.SonderInferenceProtocolProbe(
            self,
            identity_reader=reader,
            cloud_allowed=cloud_allowed,
        )
        if requested_caps is not None:
            results: dict[str, Any] = {}
            for cap in requested_caps:
                results[cap] = probe.probe_single_capability(
                    cap, timeout_seconds=timeout_seconds, force=force,
                )
            last_map = probe.last_capability_probes
            return {**dict(last_map), **results} if last_map else results
        result: dict[str, Any] = probe.probe_capabilities(
            timeout_seconds=timeout_seconds, force=force,
        )
        last_map = probe.last_capability_probes
        return {**dict(last_map), **result} if last_map else result

    def kv_prefix_revoke_stats(self) -> dict[str, int]:
        """Return content-free counters for emitted ``kv_prefix_revoke/1`` requests."""
        with self._lock:
            return {
                "kv_prefix_revocations_emitted": self._kv_prefix_revocations_emitted,
                "last_revoke_generation": self._kv_prefix_last_revoke_generation,
            }

    def kv_prefix_revoke_detailed_stats(self) -> dict[str, int]:
        """Return content-free success/failure counters for ``kv_prefix_revoke/1`` attempts."""
        with self._lock:
            total = self._kv_prefix_revocations_http_200 + self._kv_prefix_revocations_failed
            return {
                "revocations_emitted": total,
                "revocations_http_200": self._kv_prefix_revocations_http_200,
                "revocations_failed": self._kv_prefix_revocations_failed,
                "last_revoke_generation": self._kv_prefix_last_attempted_generation if total > 0 else 0,
            }

    def revoke_kv_prefix_hint(
        self,
        *,
        principal_sha256: str,
        scope_sha256: str,
        minimum_generation: int,
        model_id: str = "",
        timeout: float = KV_PREFIX_REVOKE_TIMEOUT_SECONDS,
    ) -> bool:
        """POST exact canonical ``sonder.runtime.kv_prefix_revoke/1`` JSON to loopback SI.

        Fails closed (returns ``False``) on malformed digests/generations,
        non-loopback endpoints, HTTP errors, timeouts, or refused connections so
        shutdown is never blocked and zero raw prompt/path data is emitted.
        """
        from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
            build_canonical_kv_prefix_revoke_json,
        )

        try:
            raw_json = build_canonical_kv_prefix_revoke_json(
                principal_sha256=principal_sha256,
                scope_sha256=scope_sha256,
                minimum_generation=minimum_generation,
            )
            settings = self.settings()
        except Exception:  # noqa: BLE001 - fail closed without raising
            return False
        if not settings.loopback:
            return False
        try:
            parts = urlsplit(settings.base_url)
            _ = parts.port
        except ValueError:
            return False
        hostname = (parts.hostname or "").lower()
        if (
            parts.scheme not in ("http", "https")
            or hostname not in ACCEPTED_LOOPBACK_HOSTS
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            return False
        host_lit = f"[{hostname}]" if ":" in hostname else hostname
        safe_netloc = f"{host_lit}:{parts.port}" if parts.port is not None else host_lit
        origin = f"{parts.scheme}://{safe_netloc}"
        if model_id and (
            not isinstance(model_id, str)
            or len(model_id) > 128
            or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in model_id)
        ):
            return False
        try:
            raw_timeout = float(timeout)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(raw_timeout):
            return False
        bounded_timeout = max(0.05, min(2.0, raw_timeout))
        url = urlunsplit((parts.scheme, safe_netloc, KV_PREFIX_REVOKE_PATH, "", ""))
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        else:
            headers.update(si_auth_headers(origin, self._env))
        body = raw_json.encode("ascii")
        sender = self._raw_post_transport
        try:
            with trust_scope(settings.ca_bundle):
                if callable(sender):
                    status, _resp_body, error_headers = sender(url, body, headers, bounded_timeout)
                else:
                    status, _resp_body, error_headers = _exchange(
                        "POST", url, headers, body, bounded_timeout, RESPONSE_BODY_LIMIT,
                    )
        except Exception:  # noqa: BLE001 - never block foreground shutdown on refused loopback
            with self._lock:
                self._kv_prefix_revocations_failed += 1
                if minimum_generation > self._kv_prefix_last_attempted_generation:
                    self._kv_prefix_last_attempted_generation = minimum_generation
            return False
        if error_headers is None and type(status) is int and 200 <= status < 300:
            with self._lock:
                self._kv_prefix_revocations_emitted += 1
                self._kv_prefix_revocations_http_200 += 1
                if minimum_generation > self._kv_prefix_last_revoke_generation:
                    self._kv_prefix_last_revoke_generation = minimum_generation
                if minimum_generation > self._kv_prefix_last_attempted_generation:
                    self._kv_prefix_last_attempted_generation = minimum_generation
            return True
        with self._lock:
            self._kv_prefix_revocations_failed += 1
            if minimum_generation > self._kv_prefix_last_attempted_generation:
                self._kv_prefix_last_attempted_generation = minimum_generation
        return False

    def last_kv_prefix_inspect_receipt(self) -> dict[str, object] | None:
        """Return a copy of the last verified ``kv_prefix_inspect_receipt/1`` without probing."""
        with self._lock:
            return dict(self._last_kv_prefix_inspect_receipt) if self._last_kv_prefix_inspect_receipt is not None else None

    def last_w2_repack_plan_receipt(self) -> dict[str, object] | None:
        """Return a copy of the last verified ``w2_repack_plan_receipt/1`` without probing."""
        with self._lock:
            return dict(self._last_w2_repack_plan_receipt) if self._last_w2_repack_plan_receipt is not None else None

    def _post_loopback_json_receipt(
        self,
        path: str,
        payload: Mapping[str, object],
        timeout: float,
    ) -> dict[str, object] | None:
        try:
            settings = self.settings()
        except Exception:  # noqa: BLE001 - fail closed without raising
            return None
        if not settings.loopback:
            return None
        try:
            parts = urlsplit(settings.base_url)
            _ = parts.port
        except ValueError:
            return None
        hostname = (parts.hostname or "").lower()
        if (
            parts.scheme not in ("http", "https")
            or hostname not in ACCEPTED_LOOPBACK_HOSTS
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            return None
        host_lit = f"[{hostname}]" if ":" in hostname else hostname
        safe_netloc = f"{host_lit}:{parts.port}" if parts.port is not None else host_lit
        origin = f"{parts.scheme}://{safe_netloc}"
        try:
            raw_timeout = float(timeout)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(raw_timeout):
            return None
        bounded_timeout = max(0.05, min(2.0, raw_timeout))
        url = urlunsplit((parts.scheme, safe_netloc, path, "", ""))
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        else:
            headers.update(si_auth_headers(origin, self._env))
        try:
            body = json.dumps(
                dict(payload),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("ascii")
        except (TypeError, ValueError, UnicodeEncodeError):
            return None
        sender = self._raw_post_transport
        try:
            with trust_scope(settings.ca_bundle):
                if callable(sender):
                    status, resp_body, error_headers = sender(url, body, headers, bounded_timeout)
                else:
                    status, resp_body, error_headers = _exchange(
                        "POST",
                        url,
                        headers,
                        body,
                        bounded_timeout,
                        _LOOPBACK_RECEIPT_BODY_LIMIT,
                    )
        except Exception:  # noqa: BLE001 - fail closed on refused/timed-out loopback
            return None
        if error_headers is not None or type(status) is not int or not (200 <= status < 300):
            return None
        if not isinstance(resp_body, (bytes, bytearray)) or len(resp_body) > _LOOPBACK_RECEIPT_BODY_LIMIT:
            return None
        dup_found = False

        def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            nonlocal dup_found
            out = dict(pairs)
            if len(out) != len(pairs):
                dup_found = True
            return out

        try:
            doc = json.loads(
                bytes(resp_body).decode("utf-8"),
                object_pairs_hook=_unique_pairs,
                parse_constant=_reject_nonfinite_constant,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if dup_found or not isinstance(doc, dict):
            return None
        return doc

    def inspect_kv_prefix_hint(
        self,
        *,
        principal_sha256: str,
        scope_sha256: str,
        model_id: str = "",
        tokenizer: str = "",
        chat_template: str = "",
        timeout: float = KV_PREFIX_REVOKE_TIMEOUT_SECONDS,
    ) -> dict[str, object] | None:
        """POST canonical ``sonder.runtime.kv_prefix_inspect/1`` to loopback SI and cache receipt."""
        if (
            not isinstance(principal_sha256, str)
            or not _HEX64_LOWER_RE.fullmatch(principal_sha256)
            or not isinstance(scope_sha256, str)
            or not _HEX64_LOWER_RE.fullmatch(scope_sha256)
        ):
            return None
        if (
            not _is_printable_ascii_bounded(model_id, max_len=128)
            or not _is_printable_ascii_bounded(tokenizer, max_len=128)
            or not _is_printable_ascii_bounded(chat_template, max_len=128)
        ):
            return None
        payload: dict[str, object] = {
            "schema": KV_PREFIX_INSPECT_SCHEMA,
            "principal_sha256": principal_sha256,
            "scope_sha256": scope_sha256,
        }
        if model_id:
            payload["model_id"] = model_id
        if tokenizer:
            payload["tokenizer"] = tokenizer
        if chat_template:
            payload["chat_template"] = chat_template
        doc = self._post_loopback_json_receipt(KV_PREFIX_INSPECT_PATH, payload, timeout)
        normalized = _validate_kv_prefix_inspect_receipt(doc)
        if normalized is None:
            return None
        with self._lock:
            self._last_kv_prefix_inspect_receipt = dict(normalized)
        return dict(normalized)

    def plan_w2_repack_tier(
        self,
        *,
        format: str,
        blocks: int,
        training_active: bool = True,
        igpu_available: bool = False,
        ccd1_us_per_group: float | None = None,
        timeout: float = KV_PREFIX_REVOKE_TIMEOUT_SECONDS,
    ) -> dict[str, object] | None:
        """POST canonical ``sonder.runtime.w2_repack_plan_request/1`` to loopback SI and cache receipt."""
        if format not in ("pq2_0", "q4_0"):
            return None
        if type(blocks) is not int or not (0 <= blocks <= _W2_PLAN_MAX_BLOCKS):
            return None
        if type(training_active) is not bool or type(igpu_available) is not bool:
            return None
        if ccd1_us_per_group is not None:
            if isinstance(ccd1_us_per_group, bool) or not isinstance(ccd1_us_per_group, (int, float)):
                return None
            rate = float(ccd1_us_per_group)
            if not math.isfinite(rate) or rate <= 0.0 or rate > 1000.0:
                return None
        else:
            rate = None
        payload: dict[str, object] = {
            "schema": W2_REPACK_PLAN_REQUEST_SCHEMA,
            "format": format,
            "blocks": blocks,
            "training_active": training_active,
            "igpu_available": igpu_available,
        }
        if rate is not None:
            payload["ccd1_us_per_group"] = rate
        doc = self._post_loopback_json_receipt(W2_REPACK_PLAN_PATH, payload, timeout)
        normalized = _validate_w2_repack_plan_receipt(doc)
        if normalized is None:
            return None
        with self._lock:
            self._last_w2_repack_plan_receipt = dict(normalized)
        return dict(normalized)

    def health(
        self, *, settings: SonderInferenceConfig | None = None,
        timeout: float | None = None, refresh: bool = False,
    ) -> HealthSnapshot:
        """Return cached health, probing ``/v1/sonder/health`` when stale.

        Probes are single-flight: concurrent callers that find the cache
        stale wait for one probe instead of each opening a connection (which
        would itself push a busy server over its connection limit).  An
        Timeout/overload may reuse recent healthy evidence, labelled busy.
        Its age is never renewed without a successful probe.
        """
        settings = settings or self.settings()
        check_endpoint_policy(settings)
        requested_at = self._monotonic()
        if not refresh:
            cached = self._fresh_cache(settings, requested_at)
            if cached is not None:
                return cached
        with self._refresh_lock:
            if not refresh:
                cached = self._fresh_cache(settings, requested_at)
                if cached is not None:
                    return cached
            snapshot = self._probe_health(
                settings, settings.health_timeout_seconds if timeout is None else max(0.001, min(6.0, timeout)),
            )
            with self._lock:
                cached = self._health_cache
                now = self._monotonic()
                if (snapshot.timed_out or snapshot.overloaded) and (
                    cached is not None and cached.base_url == settings.base_url
                    and cached.state == "ready"
                    and 0 <= now - cached.checked_monotonic < settings.health_stale_seconds
                ):
                    snapshot = replace(cached, busy=True, detail="busy: using recent healthy observation")
                if not snapshot.overloaded:
                    self._health_cache = snapshot
                    self._health_probe_monotonic = now
            if snapshot.document is not None:
                self._observe_health_device_telemetry(settings.base_url, snapshot, now=now)
        return snapshot

    def _probe_health(self, settings: SonderInferenceConfig, timeout: float) -> HealthSnapshot:
        def snapshot(state: str, detail: str, document=None, **flags) -> HealthSnapshot:
            return HealthSnapshot(
                base_url=settings.base_url, state=state, detail=_bounded(detail),
                checked_at=self._wall_clock(), checked_monotonic=self._monotonic(),
                document=document, **flags,
            )

        self._call.settings = settings
        cfg = OpenAICompatibleConfig(base_url=settings.base_url, api_key=settings.api_key)
        try:
            with trust_scope(settings.ca_bundle):
                status, document = self.get_json("/v1/sonder/health", timeout=timeout, cfg=cfg)
        except Cancelled:
            raise  # the caller went away; not evidence about the endpoint
        except SonderInferenceUnreachable as exc:
            return snapshot("unavailable", exc.reason)
        except DeadlineExceeded:
            return snapshot("unavailable", "health probe timed out after %.1fs" % timeout, timed_out=True)
        except SonderError as exc:
            return snapshot("unavailable", "health probe failed: %s" % exc)
        except Exception as exc:  # noqa: BLE001 - a probe reports, it never crashes its caller
            return snapshot("unavailable", "health probe failed: %s" % type(exc).__name__)
        code, message = _error_document_fields(document)
        if status in (401, 403):
            refused = self._forbidden(status, code, message)
            host_problem = code in ("forbidden_host", "forbidden_origin")
            return snapshot(
                "unavailable", str(refused).replace("sonder-inference ", "", 1),
                host_rejected=host_problem, auth_rejected=not host_problem,
            )
        if document is None:
            return snapshot("unavailable", "health returned HTTP %d without a JSON document" % status)
        api = _reported_api_version(document)
        if api is not None and api != API_VERSION:
            return snapshot(
                "unavailable",
                "incompatible sonder-inference API version %r (this runtime speaks %d)"
                % (api, API_VERSION),
                document=document, api_mismatch=True,
            )
        if code == "overloaded":
            return snapshot(
                "degraded",
                "server is at its connection limit (HTTP %d overloaded)" % status,
                document=document, overloaded=True,
            )
        if code:
            return snapshot(
                "unavailable", "health returned HTTP %d %s%s"
                % (status, code, ": %s" % message if message else ""),
                document=document,
            )
        if api is None:
            return snapshot(
                "unavailable",
                "health returned HTTP %d without an api_version; is this Sonder Inference?"
                % status,
                document=document,
            )
        reported = document.get("status")
        if status == 200 and reported == "ready":
            models = document.get("models") if isinstance(document.get("models"), list) else []
            detail = "ready: %d model(s)%s" % (
                len(models), ", synthetic mock backend" if document.get("synthetic") is True else "",
            )
            return snapshot("ready", detail, document=document)
        if status == 503 and reported in ("starting", "draining"):
            return snapshot("degraded", "server is %s" % reported, document=document)
        return snapshot(
            "unavailable", "health returned HTTP %d status %r" % (status, reported),
            document=document,
        )

    def _require_ready(self, settings: SonderInferenceConfig, timeout: float) -> HealthSnapshot:
        started = time.monotonic()
        budget = min(settings.health_timeout_seconds, timeout)
        snap = self.health(settings=settings, timeout=budget)
        remaining = timeout - (time.monotonic() - started)
        if (snap.timed_out or snap.overloaded) and remaining > 0:
            snap = self.health(settings=settings, timeout=min(2 * budget, 6.0, remaining), refresh=True)
        if snap.api_mismatch:
            raise DependencyUnavailable(snap.detail)
        if snap.auth_rejected or snap.host_rejected:
            raise Forbidden("sonder-inference %s" % snap.detail)
        if snap.overloaded:
            # Preserve capacity classification for an overloaded endpoint with
            # no healthy evidence; this must not activate the Ollama fallback.
            raise SonderInferenceOverloaded("sonder-inference at %s %s; retry shortly"
                                            % (settings.display_base_url, snap.detail))
        if snap.state != "ready":
            raise self.unreachable_error(settings, snap.detail, timed_out=snap.timed_out)
        return snap

    def readiness(self) -> Readiness:
        """Classify the endpoint the way :meth:`generate` would treat it.

        Never raises and never generates.  ``kind`` is ``ready``,
        ``unreachable`` (a request would be refused before sending, so a
        configured fallback would carry it), ``overloaded`` (transient; the
        request fails with CapacityExceeded, no fallback) or ``misconfigured``
        (configuration, consent, credentials, Host or API version: every
        request fails and no fallback can help).
        """
        try:
            settings = self.settings()
        except SonderInferenceUnreachable as exc:
            return Readiness("unreachable", exc.summary)
        except Exception as exc:  # noqa: BLE001 - classification is total
            return Readiness("misconfigured", "configuration error: %s" % _bounded(exc))
        where = settings.display_base_url
        try:
            check_endpoint_policy(settings)
            snap = self.health(settings=settings)
        except Exception as exc:  # noqa: BLE001 - classification is total
            # Consent refusals already name the endpoint.
            return Readiness("misconfigured", _bounded(exc))
        detail = "%s: %s" % (where, snap.detail)
        if snap.api_mismatch or snap.auth_rejected or snap.host_rejected:
            return Readiness("misconfigured", detail)
        if snap.overloaded:
            return Readiness("overloaded", detail)
        if snap.state == "ready":
            synthetic = (snap.document or {}).get("synthetic") is True
            return Readiness("ready", detail, synthetic=synthetic)
        return Readiness("unreachable", detail)

    def capability_health(self) -> CapabilityHealth:
        """Provider-reported health from the cached, bounded probe."""
        try:
            snap = self.health()
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return CapabilityHealth(
                provider=PROVIDER_ID, capabilities=frozenset({Capability.GENERATION}),
                healthy=False, checked_at=self._wall_clock(),
                detail=_bounded(exc if isinstance(exc, SonderError) else type(exc).__name__),
            )
        return CapabilityHealth(
            provider=PROVIDER_ID,
            capabilities=frozenset({Capability.GENERATION}),
            healthy=snap.state == "ready",
            checked_at=snap.checked_at,
            detail=snap.detail,
        )

    def _supports_capability(
        self,
        matcher: Callable[..., bool],
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        try:
            settings = self.settings()
        except Exception:  # noqa: BLE001 - capability probe fails closed
            return False
        resolved_model: str | None = model
        if resolved_model is None and tier:
            resolved_model = settings.tier_models.get(tier, settings.model)
        try:
            check_endpoint_policy(settings)
            snap = self.health(settings=settings, refresh=refresh)
            if (snap.state == "ready"
                    and (resolved_model is None or self._serves(snap, resolved_model))
                    and matcher(snap.document, model=resolved_model)):
                return True
        except Exception:  # noqa: BLE001 - primary unavailable; private workers may still serve
            pass
        if not settings.private_worker and settings.workers:
            for spec in settings.workers:
                try:
                    worker_gw = self._worker_gateway(settings, spec)
                    worker_settings = worker_gw.settings()
                    worker_snap = worker_gw.health(settings=worker_settings, refresh=refresh)
                    if worker_snap.document is None or (
                        worker_snap.state != "ready" and not worker_snap.busy
                    ):
                        continue
                    if resolved_model is not None:
                        if resolved_model == DEFAULT_MODEL:
                            continue
                        if not self._worker_serves(worker_gw, worker_settings, worker_snap, resolved_model):
                            continue
                    if matcher(worker_snap.document, model=resolved_model):
                        return True
                except Exception:  # noqa: BLE001 - unusable worker fails closed
                    continue
        return False

    def supports_native_tools(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises native tool calling.

        Uses the bounded, cached health probe (no generation, never raises) and
        fails closed whenever the endpoint is unreachable, misconfigured, or
        does not advertise tool capability.
        """
        mode = _native_tools_flag(self._env)
        if mode != "auto":
            return mode == "on"
        return self._supports_capability(
            lambda doc, *, model=None: native_tools_supported(doc, model=model, env=self._env),
            tier=tier,
            model=model,
            refresh=refresh,
        )

    def supports_structured_output(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises ``response_format`` support."""
        return self._supports_capability(
            structured_output_supported, tier=tier, model=model, refresh=refresh,
        )

    def supports_logprobs(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises token ``logprobs``."""
        return self._supports_capability(
            logprobs_supported, tier=tier, model=model, refresh=refresh,
        )

    def supports_embeddings(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises ``/v1/embeddings``."""
        return self._supports_capability(
            embeddings_supported, tier=tier, model=model, refresh=refresh,
        )

    def supports_rerank(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises ``/v1/rerank``."""
        return self._supports_capability(
            rerank_supported, tier=tier, model=model, refresh=refresh,
        )

    def supports_fim(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        refresh: bool = False,
    ) -> bool:
        """Return True only when a ready endpoint advertises ``fim`` (code infill)."""
        return self._supports_capability(
            fim_supported, tier=tier, model=model, refresh=refresh,
        )

    def capability_support_summary(
        self,
        *,
        tier: str | None = None,
        model: str | None = None,
        allow_probe: bool = False,
    ) -> dict[str, object]:
        """Return cached/non-probing capability flags (rerank, fim, structured_output, logprobs, embeddings)."""
        try:
            settings = self.settings()
        except Exception:  # noqa: BLE001 - capability summary fails closed
            return {
                "rerank": None,
                "fim": None,
                "structured_output": None,
                "logprobs": None,
                "embeddings": None,
                "cached": False,
                "stale": False,
            }
        if allow_probe:
            rerank_ok = self.supports_rerank(tier=tier, model=model, refresh=False)
            fim_ok = self.supports_fim(tier=tier, model=model, refresh=False)
            structured_ok = self.supports_structured_output(tier=tier, model=model, refresh=False)
            logprobs_ok = self.supports_logprobs(tier=tier, model=model, refresh=False)
            embeddings_ok = self.supports_embeddings(tier=tier, model=model, refresh=False)
            after_snap = self.cached_health()
            after_fresh = self._peek_health(settings)
            if (
                after_snap is None
                or after_snap.state != "ready"
                or after_snap.base_url != settings.base_url
            ):
                return {
                    "rerank": None,
                    "fim": None,
                    "structured_output": None,
                    "logprobs": None,
                    "embeddings": None,
                    "cached": False,
                    "stale": True,
                }
            return {
                "rerank": rerank_ok,
                "fim": fim_ok,
                "structured_output": structured_ok,
                "logprobs": logprobs_ok,
                "embeddings": embeddings_ok,
                "cached": True,
                "stale": after_fresh is None,
            }
        # Non-probing path: strictly inspect cached snapshots without calling health()
        # or supports_*() (which may probe stale workers).
        fresh = self._peek_health(settings)
        cached = fresh if fresh is not None else self.cached_health()
        resolved_model = (
            model
            if model is not None
            else (settings.tier_models.get(tier, settings.model) if tier else None)
        )
        has_valid_primary = (
            cached is not None
            and cached.state == "ready"
            and cached.base_url == settings.base_url
        )
        rerank_val = False
        fim_val = False
        structured_val = False
        logprobs_val = False
        embeddings_val = False
        has_any_cached = has_valid_primary
        is_stale = cached is not None and fresh is None
        if has_valid_primary and cached is not None:
            if resolved_model is None or self._serves(cached, resolved_model):
                rerank_val = rerank_supported(cached.document, model=resolved_model)
                fim_val = fim_supported(cached.document, model=resolved_model)
                structured_val = structured_output_supported(cached.document, model=resolved_model)
                logprobs_val = logprobs_supported(cached.document, model=resolved_model)
                embeddings_val = embeddings_supported(cached.document, model=resolved_model)
        if not settings.private_worker and settings.workers and (
            not rerank_val
            or not fim_val
            or not structured_val
            or not logprobs_val
            or not embeddings_val
        ):
            with self._lock:
                existing_workers = [
                    (spec, self._workers[spec.url][1])
                    for spec in settings.workers
                    if spec.url in self._workers
                ]
            for spec, worker_gw in existing_workers:
                try:
                    worker_settings = self._worker_settings(settings, spec)
                    worker_snap = worker_gw._peek_health(worker_settings)
                    if worker_snap is None or worker_snap.document is None:
                        continue
                    if worker_snap.state != "ready" and not worker_snap.busy:
                        continue
                    if resolved_model is not None:
                        if resolved_model == DEFAULT_MODEL:
                            continue
                        if self._worker_snapshot(
                            worker_gw, worker_settings, worker_snap, resolved_model,
                        ) is None:
                            continue
                    has_any_cached = True
                    if not rerank_val:
                        rerank_val = rerank_supported(worker_snap.document, model=resolved_model)
                    if not fim_val:
                        fim_val = fim_supported(worker_snap.document, model=resolved_model)
                    if not structured_val:
                        structured_val = structured_output_supported(worker_snap.document, model=resolved_model)
                    if not logprobs_val:
                        logprobs_val = logprobs_supported(worker_snap.document, model=resolved_model)
                    if not embeddings_val:
                        embeddings_val = embeddings_supported(worker_snap.document, model=resolved_model)
                except Exception:  # noqa: BLE001 - skip unusable worker without probing
                    continue
        if not has_any_cached:
            return {
                "rerank": None,
                "fim": None,
                "structured_output": None,
                "logprobs": None,
                "embeddings": None,
                "cached": False,
                "stale": cached is not None,
            }
        return {
            "rerank": rerank_val,
            "fim": fim_val,
            "structured_output": structured_val,
            "logprobs": logprobs_val,
            "embeddings": embeddings_val,
            "cached": True,
            "stale": is_stale,
        }

    def prefix_locality_status(self) -> dict[str, object]:
        """Bounded cache-locality counters and last routing decision (content-free)."""
        with self._lock:
            last = dict(self._last_routing_decision) if self._last_routing_decision else None
        return {
            "summary": self._locality_table.summary(),
            "last_decision": last,
        }

    # -- identity ----------------------------------------------------------

    def _fetch_identity_observation(
        self,
        settings: SonderInferenceConfig,
        model: str | None,
        *,
        probe_timeout: float,
        deadline: float,
        display_only: bool,
    ) -> IdentityObservation:
        key = (settings.base_url, model or "")
        path = "/v1/sonder/identity"
        if model:
            path += "?model=" + quote(model, safe="")
        self._call.settings = settings
        cfg = OpenAICompatibleConfig(base_url=settings.base_url, api_key=settings.api_key)
        snap = self._peek_health(settings)
        had_ready_health = snap is not None and snap.state == "ready"
        now = self._monotonic()
        remaining = deadline - now
        if remaining <= 0.0:
            raise DeadlineExceeded("sonder-inference identity probe deadline expired")
        first_timeout = (
            max(0.001, remaining)
            if (had_ready_health or display_only)
            else max(0.001, min(probe_timeout, remaining))
        )
        try:
            with trust_scope(settings.ca_bundle), connect_timeout_scope(min(probe_timeout, first_timeout)):
                status, document = self.get_json(path, timeout=first_timeout, cfg=cfg)
        except DeadlineExceeded:
            if display_only:
                raise
            remaining = deadline - self._monotonic()
            if remaining <= 0.001:
                raise
            if not had_ready_health:
                health_snap = self.health(
                    settings=settings, timeout=max(0.001, min(1.0, probe_timeout, remaining)),
                )
                if health_snap.state != "ready":
                    raise
                remaining = deadline - self._monotonic()
                if remaining <= 0.001:
                    raise
            retry_timeout = max(0.001, remaining)
            self._call.settings = settings
            with trust_scope(settings.ca_bundle), connect_timeout_scope(min(probe_timeout, retry_timeout)):
                status, document = self.get_json(path, timeout=retry_timeout, cfg=cfg)
        if status == 404:
            raise InvalidInput("sonder-inference does not serve model %r" % (model or ""))
        if status in (401, 403):
            raise Forbidden("sonder-inference rejected credentials (HTTP %d); check %s" % (status, ENV_API_KEY))
        if status != 200 or document is None:
            raise DependencyUnavailable("sonder-inference identity returned HTTP %d" % status)
        if document.get("schema") != IDENTITY_SCHEMA:
            raise DependencyUnavailable(
                "incompatible sonder-inference identity schema %r" % document.get("schema")
            )
        synthetic = document.get("synthetic")
        served = document.get("model")
        if type(synthetic) is not bool or not isinstance(served, str) or not served:
            raise DependencyUnavailable("sonder-inference identity document is malformed")
        raw = document.get("backend_identity")
        reason = document.get("reason")
        if raw is None:
            observation = IdentityObservation(
                served, None, synthetic,
                _bounded(reason) if isinstance(reason, str) and reason else "not reported",
            )
        else:
            try:
                identity = BackendIdentity.from_dict(raw)
            except (TypeError, ValueError) as exc:
                raise DependencyUnavailable(
                    "sonder-inference reported an invalid backend identity: %s" % exc
                ) from exc
            observation = IdentityObservation(served, identity, synthetic, None)
        with self._lock:
            self._identity_cache[key] = (self._monotonic(), observation)
        return observation

    def observe_identity(
        self,
        model: str | None = None,
        *,
        refresh: bool = False,
        display_only: bool = False,
    ) -> IdentityObservation:
        """Read ``/v1/sonder/identity`` with keyed single-flight coalescing.

        ``display_only=True`` caps the wait to ``IDENTITY_DISPLAY_TIMEOUT_SECONDS``
        so status endpoints never stall on cold identity hashing, while
        ``refresh=True`` bypasses both the cache and any pre-existing flight so
        explicit attestation probes always perform a fresh fetch.
        """
        settings = self.settings()
        check_endpoint_policy(settings)
        key = (settings.base_url, model or "")
        probe_timeout = max(
            0.001,
            min(float(settings.health_timeout_seconds), float(HEALTH_PROBE_TIMEOUT_SECONDS)),
        )
        request_cap = max(
            0.001,
            min(float(settings.timeout_seconds), float(IDENTITY_COLD_TIMEOUT_SECONDS)),
        )
        budget = (
            min(request_cap, probe_timeout, float(IDENTITY_DISPLAY_TIMEOUT_SECONDS))
            if display_only
            else request_cap
        )
        caller_deadline = self._monotonic() + budget

        if refresh:
            return self._fetch_identity_observation(
                settings,
                model,
                probe_timeout=probe_timeout,
                deadline=caller_deadline,
                display_only=display_only,
            )

        for _attempt in range(2):
            now = self._monotonic()
            flight: _IdentityFlight | None = None
            is_leader = False
            with self._lock:
                cached = self._identity_cache.get(key)
                if cached is not None and now - cached[0] < settings.health_ttl_seconds:
                    return cached[1]
                existing = self._identity_flights.get(key)
                if existing is None:
                    flight = _IdentityFlight(display_only=display_only)
                    self._identity_flights[key] = flight
                    is_leader = True
                else:
                    flight = existing

            if not is_leader:
                wait_timeout = caller_deadline - self._monotonic()
                if wait_timeout <= 0.0 or not flight.event.wait(timeout=wait_timeout):
                    raise DeadlineExceeded(
                        "sonder-inference identity probe timed out after %.2fs" % budget
                    )
                if flight.observation is not None:
                    return flight.observation
                err = flight.error
                if (
                    flight.display_only
                    and not display_only
                    and isinstance(err, DeadlineExceeded)
                    and self._monotonic() < caller_deadline
                ):
                    continue
                if err is not None:
                    raise err
                raise DependencyUnavailable("sonder-inference identity probe failed")

            try:
                observation = self._fetch_identity_observation(
                    settings,
                    model,
                    probe_timeout=probe_timeout,
                    deadline=caller_deadline,
                    display_only=display_only,
                )
            except BaseException as exc:
                with self._lock:
                    flight.error = exc
                    if self._identity_flights.get(key) is flight:
                        self._identity_flights.pop(key, None)
                    flight.event.set()
                raise
            with self._lock:
                flight.observation = observation
                if self._identity_flights.get(key) is flight:
                    self._identity_flights.pop(key, None)
                flight.event.set()
            return observation

        raise DeadlineExceeded("sonder-inference identity probe deadline expired")

    def backend_identity(
        self,
        model: str | None = None,
        *,
        refresh: bool = False,
        display_only: bool = False,
    ) -> BackendIdentity | None:
        """The measured identity for display; synthetic ones included."""
        return self.observe_identity(model, refresh=refresh, display_only=display_only).identity

    def routing_identity(
        self,
        model: str | None = None,
        *,
        refresh: bool = False,
    ) -> BackendIdentity | None:
        """The identity usable as routing evidence: never a synthetic one."""
        observation = self.observe_identity(model, refresh=refresh, display_only=False)
        return None if observation.synthetic else observation.identity

    # -- status ------------------------------------------------------------

    @staticmethod
    def _tier_models(settings: SonderInferenceConfig) -> dict[str, str]:
        """The model each tier's request names (``select_model`` without options)."""
        return {tier: settings.tier_models.get(tier, settings.model) for tier in PROVIDER_TIERS}

    def served_tier_models(self) -> Mapping[str, Mapping[str, str]]:
        """``{provider: {tier: model}}`` from configuration alone (no I/O)."""
        return {PROVIDER_ID: self._tier_models(self.settings())}

    # -- exact token count (/v1/tokenize), plan, score, detokenize -----------

    @staticmethod
    def _resolve_utility_context(
        context: OperationContext | None,
        *,
        correlation_id: str,
        force_local: bool = False,
    ) -> OperationContext:
        """Resolve an OperationContext and attach any bound task id."""
        resolved = (
            context
            if context is not None
            else (
                current_operation_context()
                or local_owner_context(correlation_id=correlation_id, source="http")
            )
        )
        updates: dict[str, object] = {}
        if force_local and resolved.cloud_allowed:
            updates["cloud_allowed"] = False
        if resolved.task_id is None:
            active_task = current_task_id()
            if active_task:
                updates["task_id"] = active_task
        return replace(resolved, **updates) if updates else resolved

    def _utility_timeout(
        self,
        settings: SonderInferenceConfig,
        context: OperationContext,
        timeout: float | None,
        *,
        default: float | None = None,
    ) -> float:
        """Resolve a bounded positive timeout, respecting ``context`` deadlines."""
        if timeout is not None:
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, numbers.Real)
                or not math.isfinite(float(timeout))
                or float(timeout) <= 0.0
            ):
                raise InvalidInput("timeout must be a positive finite number")
            chosen = float(timeout)
        elif default is not None:
            chosen = default
        else:
            chosen = self._call_timeout(settings, context)
        remaining = context.remaining_seconds
        if remaining is not None:
            if remaining <= 0.0:
                raise DeadlineExceeded("operation deadline expired before model call")
            chosen = min(chosen, remaining)
        return chosen

    def post_tokenize(
        self,
        model: str,
        text: str,
        *,
        timeout: float,
        context: OperationContext | None = None,
    ) -> dict:
        """POST ``/v1/tokenize`` for ``text`` and return the response object.

        The count is advisory, so this call is stricter than a generation:
        it is always sent local-only (``cloud_allowed`` is forced off on the
        operation context, so ``X-Sonder-Local-Only: 1`` is set and an endpoint
        that is not loopback or an approved private worker is refused by
        ``_enforce_consent``), and it is never sent for a model that
        ``_is_remote_cloud_model`` identifies as cloud-served, judged from the
        model name and the endpoint's health document.  It checks readiness
        first (cached health), so an unready endpoint fails fast.  It sends
        the same credentials and correlation headers as other calls.  Raises
        on any failure; the HTTP status stays as ``__cause__.code``.  Callers
        (``si_tokenize``) treat every failure as "no exact count".
        """
        settings = self.settings()
        resolved_context = self._resolve_utility_context(
            context, correlation_id="context-fit-tokenize", force_local=True,
        )
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=model,
        )
        self._enforce_consent(cfg, resolved_context)
        self._call.settings = settings
        call_timeout = self._utility_timeout(settings, resolved_context, timeout)
        snap = self._require_ready(settings, call_timeout)
        if self._is_remote_cloud_model(snap.document, model):
            raise Forbidden(
                f"model {model!r} is served by a remote cloud provider; its prompt is not "
                "sent to /v1/tokenize"
            )
        with trust_scope(settings.ca_bundle):
            return self._post(
                "/v1/tokenize", {"model": model, "content": text}, cfg, call_timeout,
                context=resolved_context,
            )

    def plan_model(
        self,
        *,
        profile: str | None = None,
        model: str | None = None,
        ctx_size: int | None = None,
        min_ctx_size: int | None = None,
        parallel: int | None = None,
        vram_headroom_mib: int | None = None,
        device_hint: str | None = None,
        prefer_free_vram: bool | None = None,
        allow_quantized_kv: bool | None = None,
        allow_speculative: bool | None = None,
        allow_moe_cpu_offload: bool | None = None,
        allow_hybrid_gpu_spread: bool | None = None,
        timeout: float | None = None,
        context: OperationContext | None = None,
    ) -> dict[str, object]:
        """POST ``/v1/sonder/plan`` to compute a server-side placement plan.

        Matches Sonder Inference ``parse_plan_request`` / ``execute_plan_request``:
        accepts either ``profile`` or ``model`` (mutually exclusive) plus optional
        sizing hints, omits unset fields (the server rejects unknown keys), and
        validates the ``sonder.inference.plan/1`` response schema.
        """
        has_profile = profile is not None
        has_model = model is not None
        if has_profile == has_model:
            raise InvalidInput(
                "sonder-inference plan_model requires exactly one of 'profile' or 'model'"
            )
        payload: dict[str, object] = {}
        if has_profile:
            if (
                not isinstance(profile, str)
                or not _PLAN_PROFILE_RE.fullmatch(profile)
                or ".." in profile
            ):
                raise InvalidInput(
                    "sonder-inference plan_model profile must match [A-Za-z0-9._:-]{1,128} without '..'"
                )
            payload["profile"] = profile
        if has_model:
            if (
                not isinstance(model, str)
                or not model
                or "/" in model
                or "\\" in model
                or ".." in model
                or ":" in model
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in model)
            ):
                raise InvalidInput(
                    "sonder-inference plan_model model must be a clean basename without path separators or control chars"
                )
            payload["model"] = model
        for field_name, value, lo, hi in (
            ("ctx_size", ctx_size, 128, 1_048_576),
            ("min_ctx_size", min_ctx_size, 128, 1_048_576),
            ("parallel", parallel, 1, 256),
            ("vram_headroom_mib", vram_headroom_mib, 0, 65_536),
        ):
            if value is not None:
                if type(value) is not int or not (lo <= value <= hi):
                    raise InvalidInput(
                        f"sonder-inference plan_model {field_name} must be an integer in {lo}..{hi}"
                    )
                payload[field_name] = value
        if device_hint is not None:
            if (
                not isinstance(device_hint, str)
                or len(device_hint.encode("utf-8")) > 128
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in device_hint)
            ):
                raise InvalidInput(
                    "sonder-inference plan_model device_hint must be <= 128 bytes without control chars"
                )
            payload["device_hint"] = device_hint
        for field_name, flag in (
            ("prefer_free_vram", prefer_free_vram),
            ("allow_quantized_kv", allow_quantized_kv),
            ("allow_speculative", allow_speculative),
            ("allow_moe_cpu_offload", allow_moe_cpu_offload),
            ("allow_hybrid_gpu_spread", allow_hybrid_gpu_spread),
        ):
            if flag is not None:
                if not isinstance(flag, bool):
                    raise InvalidInput(
                        f"sonder-inference plan_model {field_name} must be a boolean"
                    )
                payload[field_name] = flag

        settings = self.settings()
        resolved_context = self._resolve_utility_context(
            context, correlation_id="sonder-plan", force_local=True,
        )
        call_timeout = self._utility_timeout(
            settings, resolved_context, timeout, default=PLAN_TIMEOUT_SECONDS,
        )
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=model or profile or settings.model,
        )
        self._enforce_consent(cfg, resolved_context)
        self._call.settings = settings
        self._require_ready(settings, call_timeout)
        with trust_scope(settings.ca_bundle):
            data = self._post(
                PLAN_PATH, payload, cfg, call_timeout, context=resolved_context,
            )
        if not isinstance(data, Mapping):
            raise DependencyUnavailable("sonder-inference /v1/sonder/plan returned non-object payload")
        if data.get("schema") != PLAN_SCHEMA:
            raise DependencyUnavailable(
                f"incompatible sonder-inference plan schema {data.get('schema')!r}"
            )
        if (
            not isinstance(data.get("profile"), Mapping)
            or not isinstance(data.get("estimate"), Mapping)
            or type(data.get("fits_in_vram")) is not bool
        ):
            raise DependencyUnavailable("sonder-inference /v1/sonder/plan response is malformed")
        return dict(data)

    @staticmethod
    def _validate_score_text(value: object, where: str) -> str:
        if not isinstance(value, str):
            raise InvalidInput(f"sonder-inference score {where} must be a string")
        if "\x00" in value:
            raise InvalidInput(f"sonder-inference score {where} must not contain NUL bytes")
        return value

    @classmethod
    def _validate_score_side(cls, value: object, name: str) -> tuple[str | list[str], int]:
        if isinstance(value, str):
            return cls._validate_score_text(value, name), 1
        if isinstance(value, (bytes, bytearray)) or not isinstance(value, Sequence):
            raise InvalidInput(
                f"sonder-inference score {name} must be a string or a non-empty sequence of strings"
            )
        items = list(value)
        if not items:
            raise InvalidInput(f"sonder-inference score {name} must not be empty")
        if len(items) > MAX_SCORE_PAIRS:
            raise InvalidInput(
                f"sonder-inference score {name} exceeds maximum of {MAX_SCORE_PAIRS} items"
            )
        validated = [cls._validate_score_text(item, f"{name}[{idx}]") for idx, item in enumerate(items)]
        return validated, len(validated)

    def score(
        self,
        pairs: Sequence[tuple[str, str] | Sequence[str] | Mapping[str, str]] | None = None,
        context: OperationContext | None = None,
        *,
        text_1: str | Sequence[str] | None = None,
        text_2: str | Sequence[str] | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> tuple[RerankScore, ...]:
        """POST ``/v1/score`` for pairwise relevance scoring.

        Matches Sonder Inference ``parse_score_request`` / ``execute_score``:
        accepts either ``pairs`` (each ``(text_1, text_2)`` or ``{"text_1", "text_2"}``)
        or ``text_1`` + ``text_2`` (string or list of strings, broadcasting a single
        element across the other side), up to ``MAX_SCORE_PAIRS`` (256) pairs.
        Returns :class:`RerankScore` items ordered by input index.
        """
        has_pairs = pairs is not None
        has_texts = text_1 is not None or text_2 is not None
        if has_pairs and has_texts:
            raise InvalidInput("sonder-inference score expects either pairs or text_1/text_2, not both")
        if not has_pairs and not has_texts:
            raise InvalidInput("sonder-inference score requires either pairs or text_1 and text_2")

        payload: dict[str, object] = {}
        expected_count = 0
        if has_pairs:
            if isinstance(pairs, (str, bytes, bytearray)) or not isinstance(pairs, Sequence):
                raise InvalidInput("sonder-inference score pairs must be a non-empty sequence")
            raw_pairs = list(pairs)
            if not raw_pairs:
                raise InvalidInput("sonder-inference score pairs must not be empty")
            if len(raw_pairs) > MAX_SCORE_PAIRS:
                raise InvalidInput(
                    f"sonder-inference score accepts at most {MAX_SCORE_PAIRS} pairs per request"
                )
            wire_pairs: list[dict[str, str]] = []
            for idx, entry in enumerate(raw_pairs):
                where = f"pairs[{idx}]"
                if isinstance(entry, Mapping):
                    a = self._validate_score_text(entry.get("text_1"), where + ".text_1")
                    b = self._validate_score_text(entry.get("text_2"), where + ".text_2")
                elif not isinstance(entry, (str, bytes, bytearray)) and isinstance(entry, Sequence) and len(entry) == 2:
                    a = self._validate_score_text(entry[0], where + "[0]")
                    b = self._validate_score_text(entry[1], where + "[1]")
                else:
                    raise InvalidInput(
                        f"sonder-inference score {where} must be a 2-tuple or {{'text_1', 'text_2'}} mapping"
                    )
                wire_pairs.append({"text_1": a, "text_2": b})
            payload["pairs"] = wire_pairs
            expected_count = len(wire_pairs)
        else:
            if text_1 is None or text_2 is None:
                raise InvalidInput("sonder-inference score requires both text_1 and text_2")
            wire_t1, left_count = self._validate_score_side(text_1, "text_1")
            wire_t2, right_count = self._validate_score_side(text_2, "text_2")
            if left_count != right_count and left_count != 1 and right_count != 1:
                raise InvalidInput(
                    "sonder-inference score text_1 and text_2 must have equal length or one single element"
                )
            expected_count = max(left_count, right_count)
            if expected_count > MAX_SCORE_PAIRS:
                raise InvalidInput(
                    f"sonder-inference score pair count exceeds maximum of {MAX_SCORE_PAIRS} items"
                )
            payload["text_1"] = wire_t1
            payload["text_2"] = wire_t2

        settings = self.settings()
        target_model = self._resolve_operation_model(
            settings, model, tier="rerank", configured=settings.rerank_model, operation="score",
        )
        explicit_model = None if model is None else target_model
        payload["model"] = target_model
        resolved_context = self._resolve_utility_context(
            context, correlation_id="sonder-score", force_local=False,
        )
        call_timeout = self._utility_timeout(settings, resolved_context, timeout)
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=target_model,
        )
        self._enforce_consent(cfg, resolved_context)
        self._call.settings = settings
        snap = self._require_ready(settings, call_timeout)
        self._enforce_remote_model_consent(snap.document, target_model, resolved_context)
        self._check_liveness(resolved_context, phase="before score call")
        with trust_scope(settings.ca_bundle):
            try:
                with self._local_slot(settings, resolved_context):
                    data = self._post(
                        SCORE_PATH, payload, cfg, call_timeout, context=resolved_context,
                    )
            except InvalidInput as exc:
                http_code = getattr(exc.__cause__, "code", None)
                if http_code in (404, 405, 501):
                    raise UnsupportedProviderFeature(
                        f"sonder-inference at {settings.display_base_url} does not support "
                        f"{SCORE_PATH} (HTTP {http_code})"
                    ) from exc
                raise
        self._check_liveness(resolved_context, phase="during score call")
        if not isinstance(data, Mapping):
            raise DependencyUnavailable("sonder-inference /v1/score returned non-object payload")
        served = self._check_served_model(
            data, explicit_model=explicit_model, operation="score",
        )
        raw_rows = data.get("data")
        if not isinstance(raw_rows, list) or any(not isinstance(row, Mapping) for row in raw_rows):
            raise DependencyUnavailable("sonder-inference returned invalid score results")
        if len(raw_rows) != expected_count:
            raise DependencyUnavailable(
                f"sonder-inference returned {len(raw_rows)} score results for {expected_count} pairs"
            )
        seen: set[int] = set()
        results: list[RerankScore] = []
        for row in raw_rows:
            idx = row.get("index")
            if type(idx) is not int or not (0 <= idx < expected_count) or idx in seen:
                raise DependencyUnavailable("sonder-inference returned invalid score indexes")
            seen.add(idx)
            raw_score = row.get("score")
            if (
                isinstance(raw_score, bool)
                or not isinstance(raw_score, numbers.Real)
                or not math.isfinite(float(raw_score))
            ):
                raise DependencyUnavailable("sonder-inference returned invalid score value")
            results.append(
                RerankScore(
                    index=idx,
                    relevance_score=float(raw_score),
                    model=served,
                )
            )
        if seen != set(range(expected_count)):
            raise DependencyUnavailable("sonder-inference returned incomplete score indexes")
        results.sort(key=lambda item: item.index)
        return tuple(results)

    def detokenize(
        self,
        tokens: Sequence[int],
        *,
        model: str | None = None,
        timeout: float = DETOKENIZE_TIMEOUT_SECONDS,
        context: OperationContext | None = None,
    ) -> str:
        """POST ``/v1/detokenize`` for ``tokens`` and return the decoded ``content`` string.

        Always runs local-only (``cloud_allowed=False``) and refuses remote
        cloud-backed models, matching :meth:`post_tokenize`.
        """
        if isinstance(tokens, (str, bytes, bytearray)) or not isinstance(tokens, Sequence):
            raise InvalidInput("sonder-inference detokenize tokens must be a sequence of integers")
        token_ids: list[int] = []
        for idx, tok in enumerate(tokens):
            if type(tok) is not int or not (_INT32_MIN <= tok <= _INT32_MAX):
                raise InvalidInput(
                    f"sonder-inference detokenize tokens[{idx}] must be a 32-bit integer"
                )
            token_ids.append(tok)

        settings = self.settings()
        if model is None:
            target_model = settings.model
        elif isinstance(model, str) and model.strip():
            target_model = model.strip()
        else:
            raise InvalidInput("sonder-inference detokenize model must be a non-empty string")

        resolved_context = self._resolve_utility_context(
            context, correlation_id="sonder-detokenize", force_local=True,
        )
        call_timeout = self._utility_timeout(
            settings, resolved_context, timeout, default=DETOKENIZE_TIMEOUT_SECONDS,
        )
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=target_model,
        )
        self._enforce_consent(cfg, resolved_context)
        self._call.settings = settings
        snap = self._require_ready(settings, call_timeout)
        if self._is_remote_cloud_model(snap.document, target_model):
            raise Forbidden(
                f"model {target_model!r} is served by a remote cloud provider; its tokens are not "
                "sent to /v1/detokenize"
            )
        with trust_scope(settings.ca_bundle):
            data = self._post(
                DETOKENIZE_PATH,
                {"model": target_model, "tokens": token_ids},
                cfg,
                call_timeout,
                context=resolved_context,
            )
        if not isinstance(data, Mapping) or not isinstance(data.get("content"), str):
            raise DependencyUnavailable("sonder-inference /v1/detokenize returned malformed payload")
        return data["content"]

    # -- launch-profile metadata (/v1/models) --------------------------------

    def _fetch_profile_catalog(self, settings: SonderInferenceConfig) -> LaunchProfileCatalog:
        """GET ``/v1/models`` on the bounded, direct transport.  Never raises."""
        base = settings.base_url
        self._call.settings = settings
        cfg = OpenAICompatibleConfig(base_url=base, api_key=settings.api_key)
        try:
            with trust_scope(settings.ca_bundle):
                status, document = self.get_json(
                    "/v1/models", timeout=MODELS_PROBE_TIMEOUT_SECONDS, cfg=cfg,
                )
        except SonderInferenceUnreachable as exc:
            return LaunchProfileCatalog(
                base, CATALOG_ERROR, _bounded("models probe failed: %s" % exc.reason),
            )
        except SonderError as exc:
            return LaunchProfileCatalog(base, CATALOG_ERROR, _bounded("models probe failed: %s" % exc))
        except Exception as exc:  # noqa: BLE001 - metadata is optional, never fatal
            return LaunchProfileCatalog(
                base, CATALOG_ERROR, "models probe failed: %s" % type(exc).__name__,
            )
        if status in (404, 405, 501):
            return LaunchProfileCatalog(base, CATALOG_ABSENT, "no /v1/models (HTTP %d)" % status)
        if status != 200:
            return LaunchProfileCatalog(base, CATALOG_ERROR, "/v1/models returned HTTP %d" % status)
        models = parse_launch_profile_models(document)
        if models is None:
            return LaunchProfileCatalog(base, CATALOG_ABSENT, "/v1/models has no model list")
        return LaunchProfileCatalog(
            base, CATALOG_OK, "%d model(s)" % len(models), MappingProxyType(models),
        )

    def model_profiles(self, *, refresh: bool = False) -> LaunchProfileCatalog:
        """``/v1/models`` launch-profile metadata, TTL-cached per endpoint; never raises.

        An Inference without ``/v1/models`` or without profile fields gives a
        catalog whose entries report ``None`` (unknown), which never changes a
        route.  A remote endpoint is contacted only under the same consent
        rules as every other request.  Only provider status, doctor and the
        chat loop's context-fit check call this; ``generate`` never does.
        """
        try:
            settings = self.settings()
            check_endpoint_policy(settings)
        except Exception as exc:  # noqa: BLE001 - metadata is optional
            return LaunchProfileCatalog("", CATALOG_ERROR, _bounded(
                exc.summary if isinstance(exc, SonderInferenceUnreachable)
                else exc if isinstance(exc, SonderError) else type(exc).__name__
            ))
        return self._profile_cache.get(
            settings.base_url,
            lambda: self._fetch_profile_catalog(settings),
            ttl=launch_profile_cache.profile_ttl_seconds(self._env),
            refresh=refresh,
        )

    def tier_context(self, catalog: LaunchProfileCatalog | None = None) -> dict[str, object]:
        """Per-tier context length and capabilities (the additive status field).

        ``catalog`` defaults to :meth:`model_profiles`.  A tier whose model has
        no reported ``context_length`` says ``None``: unknown, not unlimited.
        """
        settings = self.settings()
        catalog = catalog if catalog is not None else self.model_profiles()
        tiers: dict[str, object] = {}
        for tier, model in self._tier_models(settings).items():
            found = catalog.lookup(model)
            tiers[tier] = {
                "model": model,
                "profile": found.profile if found is not None else None,
                "context_length": found.context_length if found is not None else None,
                "capabilities": (
                    list(found.capabilities)
                    if found is not None and found.capabilities is not None else None
                ),
                "source": (
                    "inference_profile"
                    if found is not None and found.context_length is not None else "unknown"
                ),
            }
        return {"state": catalog.state, "detail": catalog.detail, "tiers": tiers}

    def _workers_status(self, settings: SonderInferenceConfig) -> list[dict[str, object]]:
        """One content-free row per approved private worker (never the token)."""
        rows: list[dict[str, object]] = []
        for spec in settings.workers:
            row: dict[str, object] = {
                "base_url": spec.display_url, "state": "unavailable", "healthy": False,
                "detail": None, "models": [], "max_inflight": spec.max_inflight,
            }
            with self._lock:
                row["inflight"] = self._inflight.get(spec.url, 0)
                observed = self._ms_per_token.get(spec.url)
            row["ms_per_token"] = round(observed, 1) if observed is not None else None
            try:
                gateway = self._worker_gateway(settings, spec)
                snap = gateway.health()
            except Exception as exc:  # noqa: BLE001 - status reports, never raises
                row["detail"] = _bounded(exc if isinstance(exc, SonderError) else type(exc).__name__)
                rows.append(row)
                continue
            models = (snap.document or {}).get("models")
            row.update(
                state=snap.state, healthy=snap.state == "ready", detail=snap.detail,
                models=[item["id"] for item in models
                        if isinstance(item, dict) and isinstance(item.get("id"), str)]
                if isinstance(models, list) else [],
            )
            rows.append(row)
        return rows

    def provider_status(self) -> Mapping[str, Mapping[str, object]]:
        """Content-free status for doctor, the ecosystem route and the app."""
        entry: dict[str, object] = {key: None for key in STATUS_KEYS}
        entry.update(
            provider=PROVIDER_ID, state="unavailable", healthy=False,
            capabilities=sorted(CAPABILITIES), models=[], fallback=None,
            fallback_count=0, busy=False,
            batch_coalescing=self.last_process_batch_coalescing(),
        )
        try:
            settings = self.settings()
            entry["base_url"] = settings.display_base_url
            raw_source = getattr(settings, "base_url_source", None)
            entry["base_url_source"] = (
                raw_source
                if isinstance(raw_source, str) and raw_source in _ALLOWED_BASE_URL_SOURCES
                else "unknown"
            )
            entry["tier_models"] = self._tier_models(settings)
            if settings.workers:
                entry["workers"] = self._workers_status(settings)
            snap = self.health(settings=settings)
        except SonderInferenceUnreachable as exc:
            entry["detail"] = _bounded(exc.summary)
            return {PROVIDER_ID: entry}
        except Exception as exc:  # noqa: BLE001 - status reports, never raises
            entry["detail"] = _bounded(exc if isinstance(exc, SonderError) else type(exc).__name__)
            return {PROVIDER_ID: entry}
        document = snap.document or {}
        models = document.get("models") if isinstance(document.get("models"), list) else []
        synthetic = document.get("synthetic")
        entry.update(
            state=snap.state,
            healthy=snap.state == "ready",
            busy=snap.busy,
            checked_at=_rfc3339(snap.checked_at),
            detail=snap.detail,
            capabilities=sorted(self._advertised_capabilities(snap=snap)),
            version=document.get("version") if isinstance(document.get("version"), str) else None,
            api_version=snap.api_version if isinstance(snap.api_version, int) else None,
            models=[
                item["id"] for item in models
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            ],
            synthetic=synthetic if type(synthetic) is bool else None,
        )
        if snap.state in ("ready", "degraded") and not snap.api_mismatch:
            base = settings.base_url
            entry["telemetry"] = {key: base + path for key, path in TELEMETRY_PATHS.items()}
        if snap.state == "ready" and not snap.busy:
            try:
                identity = self.backend_identity(display_only=True)
            except Exception as exc:  # noqa: BLE001 - identity is optional display data
                logger.info("sonder-inference identity unavailable: %s", _bounded(
                    exc if isinstance(exc, SonderError) else type(exc).__name__,
                ))
                identity = None
            entry["identity"] = identity.to_dict() if identity is not None else None
            try:
                entry["tier_context"] = self.tier_context()
            except Exception as exc:  # noqa: BLE001 - profile metadata is optional display data
                logger.info("sonder-inference profile metadata unavailable: %s", _bounded(
                    exc if isinstance(exc, SonderError) else type(exc).__name__,
                ))
        try:
            entry["node_health"] = self._display_node_health()
            entry["prefix_locality"] = self.prefix_locality_status()
        except Exception as exc:  # noqa: BLE001 - status reports, never raises
            logger.info("routing status unavailable: %s", _bounded(
                exc if isinstance(exc, SonderError) else type(exc).__name__,
            ))
        pool = self._ollama_pool
        if pool is not None:
            # Reuse the worker rows read above: one health call per worker.
            rows = entry.get("workers")
            try:
                unified = self.unified_worker_status(
                    ollama_pool=pool,
                    gateway_rows=rows if isinstance(rows, list) else [],
                )
            except Exception as exc:  # noqa: BLE001 - status reports, never raises
                logger.info("ollama pool status unavailable: %s", _bounded(
                    exc if isinstance(exc, SonderError) else type(exc).__name__,
                ))
            else:
                entry["ollama_pool"] = unified["pool"]
                entry["pool_workers"] = unified["workers"]
        return {PROVIDER_ID: entry}

    def attach_ollama_pool(self, ollama_pool) -> None:
        """Bind or replace the cached OllamaWorkerPool used for unified discovery."""
        with self._lock:
            self._ollama_pool = ollama_pool

    def register_ollama_worker(
        self,
        origin: str,
        *,
        allow_remote: bool | None = None,
        ollama_pool=None,
        refresh: bool = True,
    ):
        """Register/refresh a peer worker on the bound OllamaWorkerPool."""
        pool = ollama_pool if ollama_pool is not None else self._ollama_pool
        if pool is None:
            raise InvalidInput("no OllamaWorkerPool is attached to SonderInferenceGateway")
        return pool.register_worker(origin, allow_remote=allow_remote, refresh=refresh)

    def tool_capable_models(self) -> tuple[str, ...]:
        """Return model ids known to support native tool calling without blocking I/O."""
        flag = _native_tools_flag(self._env)
        if flag == "off":
            return ()
        with self._lock:
            snap = self._health_cache
        candidates: set[str] = set()
        tier_models: set[str] = set()
        try:
            for tier_model in self.served_tier_models().get(PROVIDER_ID, {}).values():
                if isinstance(tier_model, str) and tier_model.strip():
                    cleaned = tier_model.strip()
                    candidates.add(cleaned)
                    tier_models.add(cleaned)
        except Exception:  # noqa: BLE001 - discovery metadata never fails
            pass
        env_map = self._env if self._env is not None else os.environ
        env_model = str(env_map.get("SONDER_INFERENCE_MODEL", "") or "").strip()
        if env_model:
            candidates.add(env_model)
        try:
            cfg_model = str(self.settings().model or "").strip()
            if cfg_model:
                candidates.add(cfg_model)
        except Exception:  # noqa: BLE001 - discovery metadata never fails
            pass
        if snap is not None and isinstance(snap.document, Mapping):
            raw_default = snap.document.get("default_model")
            if isinstance(raw_default, str) and raw_default.strip():
                candidates.add(raw_default.strip())
            raw_models = snap.document.get("models")
            if isinstance(raw_models, list):
                for item in raw_models:
                    if isinstance(item, Mapping):
                        for key in ("id", "name"):
                            val = item.get(key)
                            if isinstance(val, str) and val.strip():
                                candidates.add(val.strip())
                                break
        if snap is None or snap.document is None:
            if flag != "on":
                return ()
            if tier_models:
                candidates.add("sonder")
            return tuple(sorted(candidates))
        supported: set[str] = set()
        for model_name in candidates:
            if native_tools_supported(snap.document, model=model_name, env=self._env):
                supported.add(model_name)
        if supported & tier_models:
            supported.add("sonder")
        return tuple(sorted(supported))

    def unified_worker_status(
        self,
        *,
        ollama_pool=None,
        gateway_rows: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        """Unify private gateway worker status with cached ``OLLAMA_POOL`` snapshots.

        Pool rows come from the pool's cached snapshots (no probe).  Gateway
        worker rows are read with one health call per worker unless the
        caller already holds them (``gateway_rows``).
        """
        pool = ollama_pool if ollama_pool is not None else self._ollama_pool
        if gateway_rows is None:
            settings = self.settings()
            gateway_rows = self._workers_status(settings) if settings.workers else []
        pool_summary = (
            pool.pool_capacity_summary()
            if pool is not None and callable(getattr(pool, "pool_capacity_summary", None))
            else None
        )
        unified_workers: list[dict[str, object]] = []
        available_models: set[str] = set()
        resident_models: set[str] = set()
        model_contexts: dict[str, int] = {}
        tool_capable_models: set[str] = set()
        healthy_count = 0

        if pool is not None and callable(getattr(pool, "snapshots", None)):
            for snap in pool.snapshots():
                snap_dict = snap.to_dict() if callable(getattr(snap, "to_dict", None)) else {}
                row = {
                    "source": "ollama_pool",
                    "worker_id": getattr(snap, "worker_id", snap_dict.get("worker_id")),
                    "base_url": getattr(snap, "origin", snap_dict.get("origin")),
                    "origin": getattr(snap, "origin", snap_dict.get("origin")),
                    "state": getattr(snap, "state", snap_dict.get("state")),
                    "healthy": bool(getattr(snap, "healthy", False)),
                    "inflight": getattr(snap, "inflight", 0),
                    "capacity": getattr(snap, "capacity", 0),
                    "latency_ewma_ms": getattr(snap, "latency_ewma_ms", None),
                    "models": list(getattr(snap, "models", ()) or ()),
                    "loaded_models": list(getattr(snap, "loaded_models", ()) or ()),
                    "model_contexts": dict(getattr(snap, "model_contexts", {}) or {}),
                    "vram_bytes": getattr(snap, "vram_bytes", None),
                    "ram_bytes": getattr(snap, "ram_bytes", None),
                    "kv_cache_type": getattr(snap, "kv_cache_type", None),
                    "supports_tools": dict(getattr(snap, "supports_tools", {}) or {}),
                    "model_active_billions": dict(getattr(snap, "model_active_billions", {}) or {}),
                }
                unified_workers.append(row)
                if row["healthy"]:
                    healthy_count += 1
                    available_models.update(row["models"])
                    resident_models.update(row["loaded_models"])
                    for m_name, ctx in row["model_contexts"].items():
                        prev = model_contexts.get(m_name)
                        if prev is None or ctx > prev:
                            model_contexts[m_name] = ctx
                    for m_name, supported in row["supports_tools"].items():
                        if supported:
                            tool_capable_models.add(m_name)

        for gw_row in gateway_rows:
            tagged = {"source": "sonder_inference_worker", **gw_row}
            unified_workers.append(tagged)
            if gw_row.get("healthy"):
                healthy_count += 1
                raw_models = gw_row.get("models")
                if isinstance(raw_models, list):
                    available_models.update(str(m) for m in raw_models if m)
                raw_supports = gw_row.get("supports_tools")
                if isinstance(raw_supports, Mapping):
                    for m_name, is_supported in raw_supports.items():
                        if is_supported and isinstance(m_name, str) and m_name.strip():
                            tool_capable_models.add(m_name.strip())
                if gw_row.get("tool_calling") is True and isinstance(raw_models, list):
                    tool_capable_models.update(
                        str(m).strip() for m in raw_models if isinstance(m, str) and m.strip()
                    )
        tool_capable_models.update(self.tool_capable_models())

        return {
            "worker_count": len(unified_workers),
            "healthy_worker_count": healthy_count,
            "workers": unified_workers,
            "pool": pool_summary,
            "gateway_workers": gateway_rows,
            "available_models": sorted(available_models),
            "resident_models": sorted(resident_models),
            "model_contexts": dict(sorted(model_contexts.items())),
            "tool_capable_models": sorted(tool_capable_models),
            "total_vram_bytes": pool_summary.get("total_vram_bytes") if pool_summary else None,
        }

    # -- generate ----------------------------------------------------------

    @staticmethod
    def _normalize_output_budget(options: Mapping[str, object]) -> int | None:
        """Normalize ``num_predict`` and ``max_tokens`` once; reject contradictions."""
        parsed: dict[str, int] = {}
        for name in ("num_predict", "max_tokens"):
            if name not in options or options[name] is None:
                continue
            raw = options[name]
            if type(raw) is bool or not isinstance(raw, (int, float)):
                raise InvalidInput("option %r must be a number" % name)
            if not math.isfinite(float(raw)) or float(raw) != int(raw):
                raise InvalidInput("option %r must be an integer" % name)
            parsed[name] = int(raw)
        if "num_predict" in parsed and "max_tokens" in parsed:
            if parsed["num_predict"] != parsed["max_tokens"]:
                raise InvalidInput(
                    "options 'num_predict' (%d) and 'max_tokens' (%d) conflict"
                    % (parsed["num_predict"], parsed["max_tokens"])
                )
        return parsed.get("max_tokens", parsed.get("num_predict"))

    @staticmethod
    def _payload_options(options: Mapping[str, object]) -> dict[str, object]:
        for name in _UNSUPPORTED_OPTIONS:
            if options.get(name) not in (None, False, "", [], {}):
                raise InvalidInput("sonder-inference v1 does not support the %r option" % name)
        output_budget = SonderInferenceGateway._normalize_output_budget(options)
        payload: dict[str, object] = {}
        for option, wire in _FORWARDED_OPTIONS.items():
            if option in ("num_predict", "max_tokens"):
                continue
            if option not in options or options[option] is None:
                continue
            value = options[option]
            if type(value) is bool or not isinstance(value, (int, float)):
                raise InvalidInput("option %r must be a number" % option)
            if option in _INTEGER_OPTIONS:
                if not math.isfinite(float(value)) or float(value) != int(value):
                    raise InvalidInput("option %r must be an integer" % option)
                value = int(value)
            payload[wire] = value
        if output_budget is not None:
            payload["max_tokens"] = output_budget
        stop = options.get("stop")
        if stop is not None:
            if isinstance(stop, str):
                stop = [stop]
            if (not isinstance(stop, (list, tuple)) or not 1 <= len(stop) <= 4
                    or any(not isinstance(item, str) or not item for item in stop)):
                raise InvalidInput("option 'stop' must be a string or at most 4 strings")
            payload["stop"] = list(stop)
        budget = options.get("reasoning_budget_tokens")
        if budget is not None:
            if type(budget) is not int or not 0 <= budget <= 1_000_000:
                raise InvalidInput("option 'reasoning_budget_tokens' must be an integer in [0, 1000000]")
            payload["reasoning_budget_tokens"] = budget
        message = options.get("reasoning_budget_message")
        if message is not None:
            if not isinstance(message, str) or len(message) > 16_384:
                raise InvalidInput("option 'reasoning_budget_message' must be text of at most 16384 characters")
            payload["reasoning_budget_message"] = message
        return payload

    def _retry_delay(self, error: SonderInferenceBusyTimeout) -> float:
        cause = error.__cause__
        headers = cause.headers if isinstance(cause, urllib.error.HTTPError) else None
        raw = next((value for key, value in (headers or {}).items()
                    if str(key).lower() == "retry-after"), None)
        delay = BUSY_RETRY_SECONDS
        if raw is not None:
            try:
                delay = float(raw)
            except (ValueError, TypeError):
                try:
                    delay = max(0.0, (parsedate_to_datetime(raw) - self._wall_clock()).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    pass
        if not math.isfinite(delay) or delay < 0:
            delay = BUSY_RETRY_SECONDS
        return min(delay, BUSY_RETRY_SECONDS)

    def _retry_after_seconds(self, raw: object) -> float | None:
        """Seconds from a ``Retry-After`` value (delta or HTTP date); ``None`` if unusable."""
        if raw is None:
            return None
        try:
            value = float(raw)
        except (ValueError, TypeError):
            try:
                value = (parsedate_to_datetime(str(raw)) - self._wall_clock()).total_seconds()
            except (ValueError, TypeError, OverflowError):
                return None
        if not math.isfinite(value) or value < 0:
            return None
        return value

    def _preempt_delay(self, error: SonderInferencePreempted, attempt: int) -> float:
        """Wait before re-send ``attempt`` (0-based): the clamped ``Retry-After``
        doubled per attempt, re-clamped, plus 0-25% jitter."""
        delay = error.retry_after
        if delay is None:
            delay = PREEMPT_RETRY_DEFAULT_SECONDS
        delay = min(PREEMPT_RETRY_MAX_SECONDS, max(PREEMPT_RETRY_MIN_SECONDS, delay))
        delay = min(PREEMPT_RETRY_MAX_SECONDS, delay * (2 ** attempt))
        jitter = min(1.0, max(0.0, float(self._random())))
        return delay * (1.0 + PREEMPT_RETRY_JITTER_FRACTION * jitter)

    @staticmethod
    def _nothing_delivered(live) -> bool:
        """True when no delta has reached (or been held for) the caller yet."""
        if live is None:
            return True
        if live.cancelled:
            return False
        return not (
            getattr(live, "generated", "")
            or getattr(live, "reasoning_generated", "")
            or getattr(live, "any_forwarded", False)
        )

    def _post_with_transient_retry(self, payload, cfg, settings, context, live, *, deadline) -> dict:
        # All attempts and the backoffs share one transport budget. ``busy_timeout``
        # gets one retry; ``preempted`` up to PREEMPT_MAX_RETRIES with a doubling,
        # jittered wait (same priority class). Only an HTTP error before SSE content, or an
        # error event before any delta, is ever replayed.
        streaming = live is not None and payload.get("stream") is True
        extended = streaming and settings.stream_total_seconds > settings.timeout_seconds
        progress = settings.timeout_seconds if extended else 0.0
        first = settings.stream_first_content_seconds
        busy_retried = False
        preempt_retries = 0
        # 1-based number of the send being made; the due retry's reason code and
        # back-off are reported where it is sent (after the wait, the liveness
        # check and the budget check), so a retry cancelled mid-backoff is never
        # reported.
        attempt = 0
        retry: tuple[str, float] | None = None
        while True:
            timeout = min(self._call_timeout(settings, context, streaming=streaming),
                          deadline - self._monotonic())
            if timeout <= 0:
                raise DeadlineExceeded("sonder-inference retry budget exhausted")
            attempt += 1
            if retry is not None:
                report_provider_retry(self._provider_label, attempt=attempt,
                                      reason_code=retry[0], delay_ms=int(retry[1] * 1000))
                retry = None
            failure: SonderInferenceBusyTimeout | SonderInferencePreempted
            try:
                with (
                    trust_scope(settings.ca_bundle),
                    connect_timeout_scope(progress) if extended else nullcontext(),
                    stall_limits(
                        settings.stream_idle_seconds, first or progress,
                        idle_setting=ENV_STREAM_IDLE,
                        first_content_setting=ENV_TIMEOUT if extended and not first else ENV_STREAM_FIRST_CONTENT,
                        progress=progress, progress_setting=ENV_TIMEOUT,
                    ),
                ):
                    return self._post("/v1/chat/completions", payload, cfg, timeout, context=context)
            except SonderInferenceBusyTimeout as exc:
                failure = exc
            except SonderInferencePreempted as exc:
                failure = exc
            except StreamErrorEvent as exc:
                if exc.code != "preempted":
                    raise
                failure = SonderInferencePreempted(str(exc), mid_stream=exc.mid_stream)
                failure.__cause__ = exc
            if isinstance(failure, SonderInferenceBusyTimeout):
                if busy_retried or not self._nothing_delivered(live):
                    raise failure
                busy_retried = True
                delay = self._retry_delay(failure)
            else:
                failure.retries = preempt_retries
                if (failure.mid_stream or preempt_retries >= PREEMPT_MAX_RETRIES
                        or not self._nothing_delivered(live)):
                    raise failure
                delay = self._preempt_delay(failure, preempt_retries)
            if deadline - self._monotonic() - delay < RETRY_MIN_BUDGET_SECONDS:
                raise failure
            retry = (failure.code, delay)
            if context.cancellation is not None:
                context.cancellation.wait(delay)
            else:
                self._sleep(delay)
            self._check_liveness(
                context,
                phase=("during busy retry" if isinstance(failure, SonderInferenceBusyTimeout)
                       else "during preempted retry"),
            )
            if isinstance(failure, SonderInferencePreempted):
                preempt_retries += 1

    def _call_timeout(
        self, settings: SonderInferenceConfig, context: OperationContext, *, streaming: bool = False,
    ) -> float:
        remaining = self._check_liveness(context)
        timeout = (settings.stream_total_seconds if streaming else 0.0) or settings.timeout_seconds
        return timeout if remaining is None else min(timeout, remaining)

    # -- private-worker placement -------------------------------------------
    #
    # With approved private workers configured, each request is placed whole
    # on the primary or one worker: the endpoint with the lowest expected
    # cost ((in-flight + 1) / max_inflight x observed ms per output token)
    # among those not known to be down that serve the model and have a free
    # slot (in-flight < max_inflight), ties rotated; when every such endpoint
    # is full the caller queues for a slot (cancel and deadline still apply).
    # A request moves to another endpoint only after SonderInferenceUnreachable
    # or SonderInferenceOverloaded, i.e. when it provably never executed, and
    # a saturated one (probe timeout, 503 overloaded) only to an endpoint with
    # a free slot; any other failure is final, exactly as on a single endpoint.
    # Without workers, the endpoint's own max_inflight queues callers the same
    # way (``_local_slot``).

    def _worker_settings(self, settings: SonderInferenceConfig,
                         spec: PrivateWorkerSpec) -> SonderInferenceConfig:
        source = os.environ if self._env is None else self._env
        token = str(source.get(spec.token_env, "") or "").strip()
        if len(token) < MIN_WORKER_TOKEN_LENGTH:
            raise Forbidden(
                "private sonder-inference worker %s: %s is unset or shorter than %d characters"
                % (spec.display_url, spec.token_env, MIN_WORKER_TOKEN_LENGTH)
            )
        return SonderInferenceConfig(
            base_url=spec.url, model=settings.model, tier_models=dict(settings.tier_models),
            embed_model=settings.embed_model, rerank_model=settings.rerank_model,
            api_key=token, allow_remote=True, timeout_seconds=settings.timeout_seconds,
            stream_total_seconds=settings.stream_total_seconds,
            stream_idle_seconds=settings.stream_idle_seconds,
            stream_first_content_seconds=settings.stream_first_content_seconds,
            health_ttl_seconds=settings.health_ttl_seconds, base_url_source="private_worker",
            health_timeout_seconds=settings.health_timeout_seconds,
            health_stale_seconds=settings.health_stale_seconds,
            private_worker=True, ca_bundle=spec.ca_bundle, max_inflight=spec.max_inflight,
        )

    def _worker_gateway(self, settings: SonderInferenceConfig,
                        spec: PrivateWorkerSpec) -> "SonderInferenceGateway":
        worker = self._worker_settings(settings, spec)
        key = (worker.base_url, worker.api_key, worker.ca_bundle, worker.max_inflight, worker.model,
               worker.embed_model, worker.rerank_model,
               tuple(sorted(worker.tier_models.items())), worker.timeout_seconds,
               worker.stream_total_seconds, worker.stream_idle_seconds, worker.stream_first_content_seconds,
               worker.health_ttl_seconds, worker.health_timeout_seconds, worker.health_stale_seconds)
        with self._lock:
            cached = self._workers.get(spec.url)
            if cached is not None and cached[0] == key:
                return cached[1]
        transport, get_transport = self._transport_seams
        gateway = SonderInferenceGateway(
            worker, transport=transport, get_transport=get_transport,
            request_admission=self._request_admission, env=self._env,
            monotonic=self._monotonic, wall_clock=self._wall_clock,
            sleep=self._sleep, random=self._random,
            residency_probe=self._residency_probe,
        )
        with self._lock:
            self._workers[spec.url] = (key, gateway)
        return gateway

    def _peek_health(self, settings: SonderInferenceConfig) -> HealthSnapshot | None:
        """The cached snapshot within its TTL, without probing."""
        with self._lock:
            cached = self._health_cache
        if cached is None or cached.base_url != settings.base_url:
            return None
        if self._monotonic() - cached.checked_monotonic >= settings.health_ttl_seconds and not cached.busy:
            return None
        return cached

    @staticmethod
    def _served_ids(snapshot: HealthSnapshot | None) -> frozenset[str] | None:
        """Ids in the health snapshot's model list, or None when it has none."""
        if snapshot is None or snapshot.document is None:
            return None
        models = snapshot.document.get("models")
        if not isinstance(models, list):
            return None
        return frozenset(
            item["id"] for item in models
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        )

    @staticmethod
    def _serves(snapshot: HealthSnapshot | None, model: str) -> bool:
        """False only when fresh health lists models and ``model`` is absent."""
        if snapshot is None or snapshot.document is None or model == DEFAULT_MODEL:
            return True
        models = snapshot.document.get("models")
        if not isinstance(models, list):
            return True
        ids = {item.get("id") for item in models if isinstance(item, dict)}
        return model in ids

    @staticmethod
    def _history_ends_with_tool(request: ModelRequest) -> bool:
        history = request.history or ()
        if not history:
            return False
        last = history[-1]
        return isinstance(last, Mapping) and last.get("role") == "tool"

    @staticmethod
    def _request_uses_native_tools(request: ModelRequest) -> bool:
        options = request.options or {}
        if options.get("tools") not in (None, False, "", [], {}):
            return True
        if options.get("tool_choice") not in (None, False, "", {}):
            return True
        for entry in request.history or ():
            if isinstance(entry, Mapping) and (
                entry.get("tool_calls") or entry.get("role") == "tool"
            ):
                return True
        return False

    @staticmethod
    def _build_messages(request: ModelRequest) -> list[dict[str, object]]:
        messages: list[dict[str, object]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for idx, entry in enumerate(request.history or ()):
            if isinstance(entry, Mapping) and entry.get("role"):
                role = str(entry["role"])
                raw_tool_calls = entry.get("tool_calls") if role == "assistant" else None
                if raw_tool_calls:
                    raw_content = entry.get("content", "")
                    content = "" if raw_content is None else raw_content
                    if not isinstance(content, str):
                        raise InvalidInput("history message %d content must be text" % idx)
                    messages.append({
                        "role": "assistant",
                        "content": content,
                        "tool_calls": _normalize_message_tool_calls(raw_tool_calls, msg_index=idx),
                    })
                elif role == "tool":
                    if "content" not in entry or not isinstance(entry["content"], str):
                        raise InvalidInput("history tool message %d content must be text" % idx)
                    tool_msg: dict[str, object] = {
                        "role": "tool",
                        "content": entry["content"],
                    }
                    raw_tc_id = entry.get("tool_call_id")
                    if raw_tc_id is not None:
                        if not isinstance(raw_tc_id, str):
                            raise InvalidInput("history tool message %d tool_call_id must be a string" % idx)
                        if raw_tc_id.strip():
                            tool_msg["tool_call_id"] = raw_tc_id.strip()
                    raw_name = entry.get("name")
                    if raw_name is None:
                        raw_name = entry.get("tool_name")
                    if raw_name is not None:
                        if not isinstance(raw_name, str):
                            raise InvalidInput("history tool message %d name must be a string" % idx)
                        if raw_name.strip():
                            tool_msg["name"] = raw_name.strip()
                    messages.append(tool_msg)
                elif "content" in entry:
                    raw_imgs = entry.get("images")
                    if raw_imgs:
                        messages.append({
                            "role": role,
                            "content": _encode_image_content_parts(
                                str(entry["content"]), raw_imgs,
                            ),
                        })
                    else:
                        messages.append({"role": role, "content": entry["content"]})
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                messages.append({"role": entry[0], "content": entry[1]})
        prompt_images = (request.options or {}).get("images")
        if (request.prompt or "") or prompt_images or not (messages and messages[-1].get("role") == "tool"):
            if prompt_images:
                messages.append({
                    "role": "user",
                    "content": _encode_image_content_parts(request.prompt or "", prompt_images),
                })
            else:
                messages.append({"role": "user", "content": request.prompt})
        return messages

    def _operation_placement_candidates(
        self,
        settings: SonderInferenceConfig,
        context: OperationContext,
        *,
        model: str,
        predicate: Callable[[Mapping[str, object] | None], bool],
    ):
        """``[(key, gateway, settings)]`` for the primary and each usable worker."""
        candidates = []
        try:
            # The primary is a candidate only when this call may use it at all:
            # a consent refusal there is final and would never reach a worker.
            check_endpoint_policy(settings)
            if settings.loopback or context.cloud_allowed:
                candidates.append((settings.base_url, self, settings))
        except SonderError:
            pass
        for spec in settings.workers:
            if context.private_node_allowed is False:
                # Explicit per-operation refusal (None is legacy: allowed).
                logger.info(
                    "private sonder-inference worker %s skipped: consent",
                    spec.url,
                )
                continue
            try:
                gateway = self._worker_gateway(settings, spec)
            except SonderError as exc:
                logger.warning("private sonder-inference worker skipped: %s", _bounded(exc))
                continue
            candidates.append((spec.url, gateway, gateway.settings()))

        usable = []
        for key, gateway, endpoint in candidates:
            snapshot = gateway._peek_health(endpoint)
            if endpoint.private_worker:
                # A worker is chosen only on positive evidence that it serves
                # this exact model: a missing model would be a 404, which is
                # final and never moves to another endpoint.
                worker_snap = self._worker_snapshot(gateway, endpoint, snapshot, model)
                if worker_snap is None:
                    continue
                self._observe_health_device_telemetry(key, worker_snap, now=self._monotonic())
                if not predicate(worker_snap.document):
                    continue
                usable.append((key, gateway, endpoint))
                continue
            if snapshot is None:
                # Learn the primary's model list too, so a model only a worker
                # serves is not sent here first (a 404 would be final).
                try:
                    snapshot = self.health(settings=endpoint)
                except Cancelled:
                    raise
                except Exception:  # noqa: BLE001 - the primary path reports it
                    snapshot = None
            if snapshot is not None and snapshot.document is not None:
                self._observe_health_device_telemetry(key, snapshot, now=self._monotonic())
            if snapshot is not None and snapshot.state != "ready" and not snapshot.busy:
                continue
            if not self._serves(snapshot, model):
                continue
            if not predicate(snapshot.document if snapshot is not None else None):
                continue
            usable.append((key, gateway, endpoint))
        return usable

    @staticmethod
    def _request_uses_fim_options(request: ModelRequest) -> bool:
        opts = request.options
        return isinstance(opts, Mapping) and any(
            key in opts for key in ("input_prefix", "input_suffix", "input_extra")
        )

    def _placement_candidates(self, request: ModelRequest, settings: SonderInferenceConfig,
                              context: OperationContext):
        """``[(key, gateway, settings)]`` for the primary and each usable worker."""
        model = self.select_model(request, settings)
        needs_fim = self._request_uses_fim_options(request)
        needs_tools = self._request_uses_native_tools(request)
        opts = request.options or {}
        needs_structured_output = _normalize_response_format(opts.get("response_format")) is not None
        parsed_logprobs, _ = _normalize_logprobs_options(opts.get("logprobs"), opts.get("top_logprobs"))
        needs_logprobs = parsed_logprobs is True

        def _supports_all(doc: Mapping[str, object] | None) -> bool:
            if needs_fim and not fim_supported(doc, model=model):
                return False
            if needs_tools and not native_tools_supported(doc, model=model, env=self._env):
                return False
            if needs_structured_output and not structured_output_supported(doc, model=model):
                return False
            if needs_logprobs and not logprobs_supported(doc, model=model):
                return False
            return True

        return self._operation_placement_candidates(
            settings, context, model=model, predicate=_supports_all,
        )

    @staticmethod
    def _worker_snapshot(
        gateway: "SonderInferenceGateway",
        endpoint: SonderInferenceConfig,
        snapshot: HealthSnapshot | None,
        model: str,
    ) -> HealthSnapshot | None:
        """The worker's ready health snapshot when it serves ``model``, else None."""
        if model == DEFAULT_MODEL:
            return None
        if snapshot is None:
            try:
                snapshot = gateway.health(settings=endpoint)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - an unusable worker is skipped
                logger.info("private sonder-inference worker %s skipped: %s",
                            endpoint.display_base_url,
                            _bounded(exc if isinstance(exc, SonderError) else type(exc).__name__))
                return None
        if snapshot.document is None or (snapshot.state != "ready" and not snapshot.busy):
            return None
        models = snapshot.document.get("models")
        if not isinstance(models, list):
            return None
        if model not in {item.get("id") for item in models if isinstance(item, dict)}:
            return None
        return snapshot

    @staticmethod
    def _worker_serves(gateway: "SonderInferenceGateway", endpoint: SonderInferenceConfig,
                       snapshot: HealthSnapshot | None, model: str) -> bool:
        """True only when the worker's health (probed if stale) lists ``model``.

        The ``default`` alias names whatever each server was started with, so
        it never selects a worker.  The probe is the cached, single-flight,
        bounded health check (at most one per worker per health TTL).
        """
        return SonderInferenceGateway._worker_snapshot(gateway, endpoint, snapshot, model) is not None

    @staticmethod
    def _with_request_cancel_token(
        request: ModelRequest, context: OperationContext,
    ) -> OperationContext:
        """Fold a per-request ``cancel_token``/``cancel_event`` option into the context.

        The option is any token :func:`_is_cancelled` reads (an Event, a
        ``cancelled`` property or method, or a callable); it is stripped from
        the wire payload in :meth:`_generate_here`.
        """
        options = request.options or {}
        token = options.get("cancel_token")
        if token is None:
            token = options.get("cancel_event")
        if token is None:
            return context
        current = context.cancellation
        if isinstance(current, _CompositeCancellation) and token in current.parts:
            return context  # already folded (generate -> _generate_here)
        return replace(context, cancellation=_CompositeCancellation(current, token))

    def _post(
        self, path: str, payload: dict, cfg: OpenAICompatibleConfig, timeout,
        *, context: OperationContext | None = None,
    ) -> dict:
        """The shared POST, with this call's token watched by every exchange it makes.

        A cancel that lands mid-call closes the socket; whatever the transport
        then reports (a reset, a mapped "unreachable") is reported as
        ``Cancelled``, so it is never mistaken for an endpoint failure and
        never fails over to another endpoint or provider.
        """
        token = context.cancellation if context is not None else _ACTIVE_CANCELLATION.get()
        with _cancellation_scope(token):
            try:
                return super()._post(path, payload, cfg, timeout, context=context)
            except Cancelled:
                raise
            except Exception:
                if _cancelled_quietly(token):
                    raise Cancelled("operation cancelled during model call") from None
                raise

    def _wait_for_slot(self, context: OperationContext | None) -> None:
        """One bounded wait on ``_cond`` (held by the caller); raises on cancel or deadline."""
        wait_for = 0.05
        if context is not None:
            remaining = self._check_liveness(context, phase="while waiting for an inference slot")
            if remaining is not None:
                wait_for = min(0.05, max(0.001, remaining))
        self._cond.wait(timeout=wait_for)

    @contextmanager
    def _local_slot(self, settings: SonderInferenceConfig, context: OperationContext):
        """Queue for one of ``settings.max_inflight`` slots on this endpoint alone.

        A caller past the limit waits here (cancel and deadline still apply)
        instead of opening one more connection the server would refuse with
        503 overloaded.
        """
        with self._cond:
            while self._local_inflight >= settings.max_inflight:
                self._wait_for_slot(context)
            self._local_inflight += 1
        try:
            yield
        finally:
            with self._cond:
                self._local_inflight = max(0, self._local_inflight - 1)
                self._cond.notify_all()

    def _has_free_endpoint(self, usable, excluded: set[str]) -> bool:
        with self._lock:
            return any(
                item[0] not in excluded and self._inflight.get(item[0], 0) < item[2].max_inflight
                for item in usable
            )

    @staticmethod
    def _validate_cache_retention_options(
        options: Mapping[str, object],
        routing_metadata: Mapping[str, object] | None = None,
    ) -> tuple[bool, bool | None, str | None]:
        raw_no_retain = options.get("no_cache_retain")
        if raw_no_retain is not None and not isinstance(raw_no_retain, bool):
            raise InvalidInput("option 'no_cache_retain' must be a boolean")
        raw_cache_prompt = options.get("cache_prompt")
        if raw_cache_prompt is not None and not isinstance(raw_cache_prompt, bool):
            raise InvalidInput("option 'cache_prompt' must be a boolean")
        raw_cache_key = options.get("prompt_cache_key")
        clean_cache_key: str | None = None
        if raw_cache_key is not None:
            if not isinstance(raw_cache_key, str):
                raise InvalidInput("option 'prompt_cache_key' must be a string of 1 to 256 UTF-8 bytes")
            trimmed = raw_cache_key.strip()
            encoded_len = len(trimmed.encode("utf-8"))
            if not 1 <= encoded_len <= 256:
                raise InvalidInput("option 'prompt_cache_key' must be a string of 1 to 256 UTF-8 bytes")
            clean_cache_key = trimmed
        meta_no_retain = (
            isinstance(routing_metadata, Mapping) and routing_metadata.get("no_cache_retain") is True
        )
        no_retain = bool(raw_no_retain is True or raw_cache_prompt is False or meta_no_retain)
        return (
            no_retain,
            raw_cache_prompt if isinstance(raw_cache_prompt, bool) else None,
            None if no_retain else clean_cache_key,
        )

    @staticmethod
    def _extract_routing_hints(
        request: ModelRequest,
        context: OperationContext,
        model: str,
    ) -> _RoutingHints:
        options = request.options or {}
        if request_disables_cache_retention(request):
            prefix_key = ""
        else:
            manifest = getattr(request, "prefix_manifest", None)
            manifest_key = (
                manifest.get("cache_key")
                if isinstance(manifest, Mapping)
                else getattr(manifest, "cache_key", None)
            )
            raw_cache_key = options.get("prompt_cache_key")
            conv_key = _conversation_key(context)
            if isinstance(manifest_key, str) and manifest_key.strip():
                prefix_key = "pfx:" + manifest_key.strip()
            elif isinstance(raw_cache_key, str) and raw_cache_key.strip():
                prefix_key = "key:" + raw_cache_key.strip()
            elif conv_key:
                prefix_key = "conv:" + conv_key
            elif (request.system or "").strip() or request.history:
                prefix_key = digest_key_parts(
                    "hist",
                    {
                        "system": request.system or "",
                        "history": list(request.history or ()),
                    },
                )
            else:
                # Deterministic shared-prefix affinity key for prompt-only sibling
                # fanout/FIM requests that share at least DEFAULT_GROUP_MIN_PREFIX_CHARS
                # leading characters (isolated per principal).
                raw_fim_prefix = options.get("input_prefix")
                prompt_prefix_source = (
                    (raw_fim_prefix if isinstance(raw_fim_prefix, str) else "")
                    + (request.prompt or "")
                )
                if len(prompt_prefix_source) >= DEFAULT_GROUP_MIN_PREFIX_CHARS:
                    prefix_key = digest_key_parts(
                        "prompt-pfx",
                        {
                            "principal": context.principal_id,
                            "prefix": prompt_prefix_source[:DEFAULT_GROUP_MIN_PREFIX_CHARS],
                        },
                    )
                else:
                    prefix_key = ""

        raw_rf = options.get("response_format")
        rf_type = str(raw_rf.get("type") or "") if isinstance(raw_rf, Mapping) else ""
        raw_tools = options.get("tools")
        tool_names = tuple(
            sorted(
                str(fn.get("name") or "")
                for item in raw_tools
                if isinstance(item, Mapping)
                and isinstance(fn := item.get("function"), Mapping)
                and fn.get("name")
            )
        ) if isinstance(raw_tools, (list, tuple)) else ()
        adapter_key = digest_key_parts(
            "adapt",
            {
                "adapter": str(options.get("adapter") or options.get("lora") or ""),
                "num_ctx": options.get("num_ctx"),
                "think": options.get("think"),
                "reasoning_effort": options.get("reasoning_effort"),
                "response_format": rf_type,
                "tools": tool_names,
            },
        )

        approx = options.get("approx_tokens")
        if type(approx) is int and approx > 0:
            est_prompt = approx
        else:
            total_chars = len(request.system or "") + len(request.prompt or "")
            raw_fim_prefix = options.get("input_prefix")
            if isinstance(raw_fim_prefix, str):
                total_chars += len(raw_fim_prefix)
            raw_fim_suffix = options.get("input_suffix")
            if isinstance(raw_fim_suffix, str):
                total_chars += len(raw_fim_suffix)
            raw_fim_extra = options.get("input_extra")
            if isinstance(raw_fim_extra, (list, tuple)):
                for extra_item in raw_fim_extra:
                    if isinstance(extra_item, Mapping):
                        fn = extra_item.get("filename")
                        tx = extra_item.get("text")
                        if isinstance(fn, str):
                            total_chars += len(fn)
                        if isinstance(tx, str):
                            total_chars += len(tx)
            for entry in request.history or ():
                if isinstance(entry, Mapping):
                    content = entry.get("content")
                    if isinstance(content, str):
                        total_chars += len(content)
                    if entry.get("tool_calls"):
                        total_chars += len(str(entry.get("tool_calls")))
                elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                    total_chars += len(str(entry[1] or ""))
            est_prompt = max(1, total_chars // _CHAR_PER_TOKEN_ESTIMATE) if total_chars > 0 else 0

        raw_predict = SonderInferenceGateway._normalize_output_budget(options)
        if type(raw_predict) is int and raw_predict > 0:
            expected_decode = min(raw_predict, _MAX_EXPECTED_DECODE_TOKENS)
        else:
            expected_decode = _DEFAULT_EXPECTED_DECODE_TOKENS

        return _RoutingHints(
            model=model,
            prefix_key=prefix_key,
            adapter_key=adapter_key,
            estimated_prompt_tokens=est_prompt,
            expected_decode_tokens=expected_decode,
        )

    def _acquire_endpoint(
        self,
        usable,
        excluded: set[str],
        context: OperationContext | None = None,
        *,
        hints: _RoutingHints | None = None,
    ):
        """Pick the lowest estimated completion-cost endpoint with a free slot.

        Only endpoints below their ``max_inflight`` are eligible, so no
        endpoint is ever sent more concurrent requests than it allows; when
        every open endpoint is full the caller queues (cancel and deadline
        still apply) until a slot is released.

        When no warm prefix locality exists across ready endpoints, an idle
        unmeasured endpoint still gets an initial probe cost of ``0.0`` so each
        worker's service rate is measured rather than starved.  Once warm
        prefix locality or latency measurements apply, candidates are ranked by
        predicted completion cost (projected queue delay + uncached prompt
        work + expected decode work + restore cost minus locality saving).
        """
        with self._cond:
            while True:
                open_ = [item for item in usable if item[0] not in excluded]
                if not open_:
                    return None
                now = self._monotonic()
                routable_keys, degraded_skipped, degraded_fallback = (
                    self._node_health_gate.filter_routable_endpoints(
                        [item[0] for item in open_], now=now,
                    )
                )
                routable_set = set(routable_keys)
                shown_urls = {item[0]: item[2].display_base_url for item in open_}
                filtered_open = [item for item in open_ if item[0] in routable_set]
                ready = [item for item in filtered_open
                         if self._inflight.get(item[0], 0) < item[2].max_inflight]
                if not ready:
                    self._wait_for_slot(context)
                    continue
                known = [self._ms_per_token[item[0]] for item in ready if item[0] in self._ms_per_token]
                fallback = min(known) if known else 1.0
                start = self._cursor % len(ready)
                self._cursor += 1
                rotated = ready[start:] + ready[:start]
                matches: dict[str, LocalityMatch] = {}
                if hints is not None and hints.prefix_key:
                    for ep_key, _gw, _ep in rotated:
                        matches[ep_key] = self._locality_table.lookup(
                            endpoint=ep_key,
                            model_identity=hints.model,
                            adapter_key=hints.adapter_key,
                            prefix_key=hints.prefix_key,
                            now=now,
                            estimated_prompt_tokens=hints.estimated_prompt_tokens,
                        )
                any_warm = any(m.effective_cached_tokens > 0.0 for m in matches.values())
                estimates: dict[str, tuple[float, float, object]] = {}

                for item in rotated:
                    ep_key, _gw, ep_cfg = item
                    inflight = self._inflight.get(ep_key, 0)
                    load = (inflight + 1) / ep_cfg.max_inflight
                    decode_rate = self._ms_per_token.get(ep_key, fallback)
                    prompt_rate = self._prompt_ms_per_token.get(
                        ep_key, max(0.05, decode_rate * 0.25),
                    )
                    est = score_endpoint_completion(
                        endpoint=ep_key,
                        inflight=inflight,
                        max_inflight=ep_cfg.max_inflight,
                        decode_ms_per_token=decode_rate,
                        prompt_ms_per_token=prompt_rate,
                        estimated_prompt_tokens=(
                            hints.estimated_prompt_tokens if hints is not None else 0
                        ),
                        expected_decode_tokens=(
                            hints.expected_decode_tokens
                            if hints is not None
                            else _DEFAULT_EXPECTED_DECODE_TOKENS
                        ),
                        match=matches.get(ep_key, _EMPTY_LOCALITY_MATCH),
                        observed_request_ms=self._request_ewma_ms.get(ep_key),
                    )
                    unmeasured_idle = (
                        not any_warm
                        and ep_key not in self._ms_per_token
                        and inflight == 0
                    )
                    rank = 0.0 if unmeasured_idle else est.total_cost_ms
                    estimates[ep_key] = (rank, load, est)

                chosen = min(rotated, key=lambda item: (estimates[item[0]][0], estimates[item[0]][1]))
                chosen_key, _chosen_gw, chosen_ep = chosen
                _rank, load, chosen_est = estimates[chosen_key]
                self._inflight[chosen_key] = self._inflight.get(chosen_key, 0) + 1
                decision = {
                    "selected_endpoint": chosen_ep.display_base_url,
                    "candidate_count": len(ready),
                    "warm_hit": chosen_est.warm_hit,
                    "effective_cached_tokens": chosen_est.effective_cached_tokens,
                    "projected_queue_delay_ms": chosen_est.projected_queue_delay_ms,
                    "uncached_prompt_work_ms": chosen_est.uncached_prompt_work_ms,
                    "expected_decode_work_ms": chosen_est.expected_decode_work_ms,
                    "locality_bonus_ms": chosen_est.locality_bonus_ms,
                    "total_cost_ms": chosen_est.total_cost_ms,
                    # Display labels only: the raw keys are full URLs (remote
                    # paths included) and this decision reaches status,
                    # response_meta and receipts.
                    "degraded_skipped": tuple(
                        shown_urls.get(raw_key) or _display_endpoint_key(raw_key)
                        for raw_key in degraded_skipped
                    ),
                    "degraded_fallback": degraded_fallback,
                }
                self._last_routing_decision = decision
                self._call.routing_decision = decision
                return chosen, load

    def _observe_latency(self, key: str, response: ModelResponse, load: float) -> None:
        """Fold one success into the endpoint's decode, request, and prompt rates."""
        duration = getattr(response, "duration_ms", None)
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0:
            req_ms = max(1.0, float(duration))
            with self._lock:
                prev_req = self._request_ewma_ms.get(key)
                self._request_ewma_ms[key] = req_ms if prev_req is None else (
                    LATENCY_EWMA_ALPHA * req_ms + (1 - LATENCY_EWMA_ALPHA) * prev_req
                )
        tokens = getattr(response, "tokens_out", None)
        if isinstance(tokens, int) and tokens > 0 and isinstance(duration, (int, float)) and duration >= 0:
            sample = max(float(duration), 1.0) / tokens / max(1.0, load)
            with self._lock:
                previous = self._ms_per_token.get(key)
                self._ms_per_token[key] = sample if previous is None else (
                    LATENCY_EWMA_ALPHA * sample + (1 - LATENCY_EWMA_ALPHA) * previous
                )
        telemetry = getattr(response, "telemetry", None)
        prompt_ms = getattr(telemetry, "prompt_eval_ms", None) if telemetry is not None else None
        uncached = getattr(telemetry, "prompt_uncached_tokens", None) if telemetry is not None else None
        if uncached is None and telemetry is not None:
            uncached = getattr(telemetry, "prompt_tokens", None)
        if (
            isinstance(prompt_ms, (int, float))
            and not isinstance(prompt_ms, bool)
            and prompt_ms > 0
            and isinstance(uncached, int)
            and not isinstance(uncached, bool)
            and uncached > 0
        ):
            prompt_sample = max(0.01, float(prompt_ms) / float(uncached))
            with self._lock:
                prev_prompt = self._prompt_ms_per_token.get(key)
                self._prompt_ms_per_token[key] = (
                    prompt_sample if prev_prompt is None else (
                        LATENCY_EWMA_ALPHA * prompt_sample + (1 - LATENCY_EWMA_ALPHA) * prev_prompt
                    )
                )
        self._observe_node_health_inference(key, response)

    def _observe_node_health_inference(self, key: str, response: ModelResponse) -> None:
        telemetry = getattr(response, "telemetry", None)
        if telemetry is None:
            return
        self._node_health_gate.observe_inference(
            key,
            now=self._monotonic(),
            decode_tps=getattr(telemetry, "output_tokens_per_second", None),
            prompt_tps=getattr(telemetry, "prompt_tokens_per_second", None),
            output_tokens=getattr(telemetry, "output_tokens", None),
            prompt_tokens=getattr(telemetry, "prompt_tokens", None),
            prompt_uncached_tokens=getattr(telemetry, "prompt_uncached_tokens", None),
            load_state=getattr(telemetry, "load_state", None),
        )

    def _observe_prefix_locality(
        self,
        key: str,
        hints: _RoutingHints,
        response: ModelResponse,
    ) -> None:
        if not hints.prefix_key:
            return
        telemetry = getattr(response, "telemetry", None)
        prompt_tokens = getattr(telemetry, "prompt_tokens", None) if telemetry is not None else None
        if prompt_tokens is None:
            prompt_tokens = getattr(response, "tokens_in", None)
        cached_tokens = getattr(telemetry, "prompt_cached_tokens", None) if telemetry is not None else None
        if cached_tokens is None:
            timings = getattr(response, "timings", None)
            if isinstance(timings, Mapping):
                raw_cache_n = timings.get("cache_n")
                if type(raw_cache_n) is int and raw_cache_n >= 0:
                    cached_tokens = raw_cache_n
        served_model = getattr(response, "model", None) or hints.model
        model_id = hints.model if hints.model != DEFAULT_MODEL else str(served_model)
        self._locality_table.observe(
            endpoint=key,
            model_identity=model_id,
            adapter_key=hints.adapter_key,
            prefix_key=hints.prefix_key,
            now=self._monotonic(),
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            estimated_prompt_tokens=hints.estimated_prompt_tokens,
        )

    def _release_endpoint(self, key: str) -> None:
        with self._cond:
            remaining = self._inflight.get(key, 0) - 1
            if remaining > 0:
                self._inflight[key] = remaining
            else:
                self._inflight.pop(key, None)
            self._cond.notify_all()

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        context = self._with_request_cancel_token(request, context)
        settings = self.settings()
        target_model = self.select_model(request, settings)
        hints = self._extract_routing_hints(request, context, target_model)
        if settings.private_worker or not settings.workers:
            with self._local_slot(settings, context):
                response = self._generate_here(request, context)
            self._observe_node_health_inference(settings.base_url, response)
            self._observe_prefix_locality(settings.base_url, hints, response)
            return response
        self._call.response_meta = {}
        self._call.routing_decision = None
        with _cancellation_scope(context.cancellation):
            usable = self._placement_candidates(request, settings, context)
        if not usable:
            # Nothing is known to be able to take it: let the primary produce
            # the precise refusal (not ready, unknown model, consent, ...).
            with self._local_slot(settings, context):
                response = self._generate_here(request, context)
            self._observe_prefix_locality(settings.base_url, hints, response)
            return response
        excluded: set[str] = set()
        last_error: SonderError | None = None
        while True:
            acquired = self._acquire_endpoint(usable, excluded, context, hints=hints)
            if acquired is None:
                assert last_error is not None
                raise last_error
            chosen, load = acquired
            key, gateway, endpoint = chosen
            decision = getattr(self._call, "routing_decision", None)
            try:
                logger.info(
                    "sonder-inference placed request on %s (%s)",
                    endpoint.display_base_url, "private worker" if endpoint.private_worker else "primary",
                )
                if last_error is not None:
                    # The same request, never executed on the excluded
                    # endpoints, re-sent here: one provider retry per re-send.
                    report_provider_retry(self._provider_label, attempt=len(excluded) + 1,
                                          reason_code=last_error.code)
                response = gateway._generate_here(request, context)
            except (SonderInferenceUnreachable, SonderInferenceOverloaded) as exc:
                # Provably never executed there: another endpoint may take it.
                # A timed-out readiness probe or a 503 overloaded says the
                # endpoint is saturated, so the request moves only to an
                # endpoint with a free slot now, never into a queue behind a
                # full one.
                excluded.add(key)
                last_error = exc
                saturated = isinstance(exc, SonderInferenceOverloaded) or exc.timed_out
                if saturated and not self._has_free_endpoint(usable, excluded):
                    raise
                continue
            finally:
                self._release_endpoint(key)
                if gateway is not self:
                    self._call.response_meta = gateway.last_response_meta
            if isinstance(decision, dict):
                meta = dict(self._call.response_meta)
                meta["routing_locality"] = dict(decision)
                self._call.response_meta = meta
            self._observe_latency(key, response, load)
            self._observe_prefix_locality(key, hints, response)
            if isinstance(response, SonderInferenceResponse):
                response = replace(response, endpoint=endpoint.display_base_url)
            return response

    def _generate_here(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        context = self._with_request_cancel_token(request, context)
        self._call.response_meta = {}
        if self._request_uses_fim_options(request):
            return self._generate_fim_here(request, context)
        if (
            not (request.prompt or "").strip()
            and not self._history_ends_with_tool(request)
            and not (request.options or {}).get("images")
        ):
            raise InvalidInput("model request prompt is empty")
        settings = self.settings()
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=settings.model,
        )
        self._enforce_consent(cfg, context)
        timeout = self._call_timeout(settings, context)
        options = dict(request.options or {})
        options.pop("images", None)  # encoded into OpenAI image_url content parts in _build_messages
        think = options.pop("think", None)  # decided after readiness (request_tuning)
        raw_tools = options.pop("tools", None)
        raw_tool_choice = options.pop("tool_choice", None)
        raw_response_format = options.pop("response_format", None)
        raw_logprobs = options.pop("logprobs", None)
        raw_top_logprobs = options.pop("top_logprobs", None)
        raw_effort = options.pop("reasoning_effort", None)
        from ...domain.reasoning_effort import check_effort as _check_effort
        reasoning_effort = _check_effort(raw_effort) if raw_effort is not None else None
        options.pop("cancel_token", None)  # folded into ``context`` above, never sent
        options.pop("cancel_event", None)
        no_retain, _raw_cache_prompt, explicit_cache_key = self._validate_cache_retention_options(
            options, request.routing_metadata,
        )
        options.pop("no_cache_retain", None)
        options.pop("cache_prompt", None)
        options.pop("prompt_cache_key", None)
        tools = _normalize_tools(raw_tools)
        tool_choice = _normalize_tool_choice(raw_tool_choice, tools)
        response_format = _normalize_response_format(raw_response_format)
        logprobs, top_logprobs = _normalize_logprobs_options(raw_logprobs, raw_top_logprobs)
        model = self.select_model(request, settings)
        messages = self._build_messages(request)
        uses_native_tools = bool(
            tools is not None
            or tool_choice is not None
            or any(
                isinstance(msg, Mapping)
                and (msg.get("tool_calls") or msg.get("role") == "tool")
                for msg in messages
            )
        )
        live = stream_sink.call_stream()
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": live is not None,
            **self._payload_options(options),
        }
        if tools is not None:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if response_format is not None:
            payload["response_format"] = response_format
        if logprobs is not None:
            payload["logprobs"] = logprobs
        if top_logprobs is not None:
            payload["top_logprobs"] = top_logprobs
        if live is not None:
            payload["stream_options"] = {"include_usage": True}
        cache_key: str | None = None
        if not no_retain:
            if explicit_cache_key is not None:
                cache_key = explicit_cache_key
            else:
                cache_key = _conversation_key(context)
                if cache_key is None:
                    manifest = getattr(request, "prefix_manifest", None)
                    manifest_key = (
                        manifest.get("cache_key")
                        if isinstance(manifest, Mapping)
                        else getattr(manifest, "cache_key", None)
                    )
                    if isinstance(manifest_key, str) and manifest_key.strip():
                        cache_key = digest_key_parts(
                            "pfx",
                            {
                                "principal": context.principal_id,
                                "model": model,
                                "manifest": manifest_key.strip(),
                            },
                        )
        if cache_key is not None:
            payload["prompt_cache_key"] = cache_key
        self._call.settings = settings
        with _cancellation_scope(context.cancellation):
            snap = self._require_ready(settings, timeout)
        self._check_liveness(context, phase="before model call")
        self._enforce_remote_model_consent(snap.document, model, context)
        if uses_native_tools and not native_tools_supported(
            snap.document, model=model, env=self._env,
        ):
            raise UnsupportedProviderFeature(NATIVE_TOOLS_REFUSAL)
        if response_format is not None and not structured_output_supported(
            snap.document, model=model,
        ):
            raise UnsupportedProviderFeature(
                "response_format is not supported by sonder-inference at %s "
                "(endpoint does not advertise structured_output capability for %r)"
                % (settings.display_base_url, model)
            )
        if logprobs is True and not logprobs_supported(
            snap.document, model=model,
        ):
            raise UnsupportedProviderFeature(
                "logprobs is not supported by sonder-inference at %s "
                "(endpoint does not advertise logprobs capability for %r)"
                % (settings.display_base_url, model)
            )
        if reasoning_effort is not None and think is None:
            from .request_tuning import thinking_supported as _thinking_supported
            if reasoning_effort == "off":
                think = False
            elif _thinking_supported(snap.document, self._env):
                think = True
        tune_request(payload, think, snap.document, self._env)
        if reasoning_effort is not None:
            from .request_tuning import thinking_supported as _thinking_supported
            if _thinking_supported(snap.document, self._env):
                kwargs = payload.get("chat_template_kwargs")
                merged = dict(kwargs) if isinstance(kwargs, Mapping) else {}
                merged["reasoning_effort"] = reasoning_effort
                payload["chat_template_kwargs"] = merged
        started = time.monotonic()
        # One deadline across all attempts, including empty-at-length recovery.
        deadline = self._monotonic() + self._call_timeout(settings, context, streaming=live is not None)
        with _force_no_capture_scope(no_retain):
            data = self._post_with_transient_retry(payload, cfg, settings, context, live, deadline=deadline)
        self._check_liveness(context, phase="during model call")

        def served_model(result: dict) -> str:
            extension = result.get("sonder")
            if isinstance(extension, dict) and "api_version" in extension:
                if extension["api_version"] != API_VERSION:
                    raise DependencyUnavailable(
                        "incompatible sonder-inference API version %r (this runtime speaks %d)"
                        % (extension["api_version"], API_VERSION)
                    )
            served = result.get("model")
            if not isinstance(served, str) or not served.strip() or served == DEFAULT_MODEL:
                raise DependencyUnavailable(
                    "incompatible sonder-inference API: the response did not name the served model"
                )
            return served

        served = served_model(data)
        si_meta = parse_si_meta(data)
        self._si_warnings.report(si_meta)
        tool_calls = _extract_response_tool_calls(
            data, tools=tools, tool_choice=tool_choice,
        )
        response_logprobs = _extract_response_logprobs(data)
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        empty_length = (
            not tool_calls
            and isinstance(choice, dict) and choice.get("finish_reason") == "length"
            and isinstance(message, dict)
            and (message.get("content") is None
                 or isinstance(message.get("content"), str)
                 and not message["content"].strip())
        )
        repaired = False
        if (empty_length and think is None
                and (thinking_supported(snap.document, self._env)
                     or has_empty_content_at_length_signal(si_meta, message))
                and (live is None or not live.generated and not live.cancelled)):
            # The model used its entire cap on private reasoning. No answer
            # reached the caller, so one non-thinking retry can recover it.
            # A non-streaming repair gets at most one ordinary call window
            # within the remaining generation and operation deadlines.
            remaining = min(self._call_timeout(settings, context), deadline - self._monotonic())
            if remaining > 0:
                retry = dict(payload)
                retry["stream"] = False
                retry.pop("stream_options", None)
                template = dict(retry.get("chat_template_kwargs") or {})
                template["enable_thinking"] = False
                retry["chat_template_kwargs"] = template
                # The pinned CA and capture policy must govern the repair too.
                try:
                    with trust_scope(settings.ca_bundle), _force_no_capture_scope(no_retain):
                        data = self._post("/v1/chat/completions", retry, cfg, remaining,
                                          context=context)
                    self._check_liveness(context, phase="during model call")
                except DeadlineExceeded as exc:
                    failure = DeadlineExceeded(
                        "sonder-inference non-streaming retry after empty_content_at_length "
                        "timed out (retry budget %.1fs, elapsed %.1fs)"
                        % (remaining, time.monotonic() - started)
                    )
                    failure.timeout_kind = "empty_length_retry"
                    raise failure from exc
                served = served_model(data)
                # The answer now comes from the retry; never label it with the
                # first reply's request id or counts flag.
                si_meta = parse_si_meta(data)
                self._si_warnings.report(si_meta)
                tool_calls = _extract_response_tool_calls(
                    data, tools=tools, tool_choice=tool_choice,
                )
                response_logprobs = _extract_response_logprobs(data)
                repaired = True
        used_empty_length_fallback = False
        if tool_calls:
            choices = data.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = choice.get("message") if isinstance(choice, dict) else None
            raw_content = message.get("content") if isinstance(message, dict) else None
            if raw_content is None:
                text = ""
            elif isinstance(raw_content, str):
                text = raw_content
            else:
                raise DependencyUnavailable("sonder-inference returned invalid message content")
        else:
            choices = data.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = choice.get("message") if isinstance(choice, dict) else None
            finish_now = choice.get("finish_reason") if isinstance(choice, dict) else None
            raw_content = message.get("content") if isinstance(message, dict) else None
            if raw_content is None or isinstance(raw_content, str):
                candidate_text, used_empty_length_fallback = resolve_empty_content_at_length_text(
                    raw_content if isinstance(raw_content, str) else "",
                    finish_reason=finish_now,
                    si_meta=si_meta,
                    message=message,
                    env=self._env,
                )
            else:
                candidate_text = ""
            if used_empty_length_fallback:
                text = require_model_text(candidate_text)
            else:
                text = require_model_text(self._extract_text(data))
        usage = data.get("usage")
        if usage is None:
            usage = {}
        if not isinstance(usage, dict):
            raise DependencyUnavailable("sonder-inference returned an invalid usage object")
        timings = data.get("timings") if isinstance(data.get("timings"), dict) else {}
        extension = usage.get("sonder")
        nested = extension.get("timings") if isinstance(extension, dict) else None
        if isinstance(nested, dict):
            timings = {**timings, **nested}
        measured = _response_timings(timings, usage)
        telemetry = from_openai_compatible({**data, "timings": timings}, with_usage=True)
        prompt_count = usage.get("prompt_tokens")
        if prompt_count is None:
            raw_total = timings.get("prompt_total_n")
            raw_prompt_n = timings.get("prompt_n")
            raw_cache_n = timings.get("cache_n")
            if type(raw_total) is int and raw_total >= 0:
                prompt_count = raw_total
            elif (
                type(raw_prompt_n) is int
                and raw_prompt_n >= 0
                and type(raw_cache_n) is int
                and raw_cache_n >= 0
            ):
                prompt_count = raw_prompt_n + raw_cache_n
            else:
                prompt_count = raw_prompt_n
        output_count = usage.get("completion_tokens")
        if output_count is None:
            output_count = timings.get("predicted_n")
        if si_meta is not None and si_meta.counts_from_backend is True:
            # SI counted these tokens on the backend: complete a missing side
            # from its own total rather than leaving it to a local estimate.
            prompt_count, output_count = complete_counts_from_total(
                prompt_count, output_count, usage)
        choices = data.get("choices")
        finish = choices[0].get("finish_reason") if (
            isinstance(choices, list) and choices and isinstance(choices[0], dict)
        ) else None
        finish = finish if finish in ("stop", "length", "content_filter", "tool_calls", "function_call") else None
        lp_content = response_logprobs.get("content") if isinstance(response_logprobs, Mapping) else None
        self._call.response_meta = {key: value for key, value in (
            ("finish_reason", finish), ("done_reason", finish), ("timings", measured),
            ("tool_call_count", len(tool_calls) if tool_calls else None),
            ("logprobs_tokens", len(lp_content) if isinstance(lp_content, list) else None),
            ("empty_length_recovered", True if repaired else None),
            ("empty_length_fallback_note", True if used_empty_length_fallback else None),
        ) if value is not None}
        # The public activity projection retains summary, while the owning
        # span also gets structured measurements. Never attach response text.
        activity_tracker.record_event(
            "inference_outcome", provider=PROVIDER_ID,
            summary=json.dumps(self._call.response_meta, sort_keys=True),
            **self._call.response_meta,
        )
        # Correlation and provenance for last_response_meta consumers; kept out of
        # the activity event above, whose summary text is length-bounded.
        if si_meta is not None:
            if si_meta.request_id is not None:
                self._call.response_meta["upstream_request_id"] = si_meta.request_id
            if si_meta.counts_from_backend is not None:
                self._call.response_meta["token_counts_from_backend"] = si_meta.counts_from_backend
        response = SonderInferenceResponse(
            text=text,
            model=served,
            tier=request.tier or PROVIDER_ID,
            duration_ms=int((time.monotonic() - started) * 1000),
            tokens_in=optional_token_count(prompt_count, "prompt token count"),
            tokens_out=optional_token_count(output_count, "completion token count"),
            telemetry=telemetry,
            timings=measured,
            finish_reason=finish,
            tool_calls=tool_calls,
            logprobs=response_logprobs,
            upstream_request_id=si_meta.request_id if si_meta is not None else None,
        )
        default_registry().observe_inference(PROVIDER_ID, telemetry)
        return response

    def _validate_batch_request(
        self,
        request: ModelRequest,
        settings: SonderInferenceConfig,
    ) -> None:
        """Non-dispatching pre-admission validation for one batch item."""
        if (
            not isinstance(request, ModelRequest)
            or not isinstance(request.prompt, str)
            or request.stream
        ):
            raise InvalidInput("model batch requires nonempty non-streaming ModelRequests")
        if request.options is not None and not isinstance(request.options, Mapping):
            raise InvalidInput("model batch request options must be a mapping")
        if request.history is not None and (
            not isinstance(request.history, Sequence)
            or isinstance(request.history, (str, bytes))
        ):
            raise InvalidInput("model batch request history must be a sequence")
        options = dict(request.options or {})
        self._validate_cache_retention_options(options, request.routing_metadata)
        model = self.select_model(request, settings)
        from ...domain.reasoning_effort import check_effort as _check_effort

        raw_think = options.get("think")
        if raw_think is not None and not isinstance(raw_think, bool):
            raise InvalidInput("option 'think' must be a boolean")
        raw_effort = options.get("reasoning_effort")
        if raw_effort is not None:
            _check_effort(raw_effort)

        if self._request_uses_fim_options(request):
            if (
                (request.system or "").strip()
                or request.history
                or any(
                    options.get(key) not in (None, False, "", [], {})
                    for key in (
                        "images",
                        "tools",
                        "tool_choice",
                        "response_format",
                        "logprobs",
                        "top_logprobs",
                    )
                )
            ):
                raise InvalidInput(
                    "FIM options ('input_prefix'/'input_suffix'/'input_extra') cannot be combined "
                    "with system prompts, chat history, tools, images, response_format, or logprobs"
                )
            raw_prefix = options.pop("input_prefix", "")
            raw_suffix = options.pop("input_suffix", "")
            raw_extra = options.pop("input_extra", ())
            prompt_tail = request.prompt
            if (
                not isinstance(raw_prefix, str)
                or not isinstance(raw_suffix, str)
                or not isinstance(prompt_tail, str)
            ):
                raise InvalidInput("FIM input_prefix, input_suffix, and prompt must be strings")
            if "\x00" in raw_prefix or "\x00" in raw_suffix or "\x00" in prompt_tail:
                raise InvalidInput("FIM text must not contain NUL bytes")
            if (
                len(raw_prefix) > MAX_INFILL_AFFIX_CHARS
                or len(raw_suffix) > MAX_INFILL_AFFIX_CHARS
                or len(prompt_tail) > MAX_INFILL_AFFIX_CHARS
            ):
                raise InvalidInput(
                    "FIM prefix and suffix are each limited to %d characters"
                    % MAX_INFILL_AFFIX_CHARS
                )
            if not (raw_prefix + prompt_tail).strip() and not raw_suffix.strip():
                raise InvalidInput(
                    "FIM request needs a non-empty input_prefix, prompt, or input_suffix"
                )
            try:
                extra = normalize_infill_extra(raw_extra)
            except ValueError as exc:
                raise InvalidInput(str(exc)) from None
            for transient_key in (
                "cancel_token",
                "cancel_event",
                "think",
                "reasoning_effort",
                "model",
                "prompt_cache_key",
                "no_cache_retain",
                "cache_prompt",
                "approx_tokens",
                "adapter",
                "lora",
                "images",
                "tools",
                "tool_choice",
                "response_format",
                "logprobs",
                "top_logprobs",
            ):
                options.pop(transient_key, None)
            forwarded = self._payload_options(options)
            preview: dict[str, object] = {
                "model": model,
                "input_prefix": raw_prefix,
                "input_suffix": raw_suffix,
                "extra": [dict(item) for item in extra],
                **forwarded,
            }
        else:
            if (
                not request.prompt.strip()
                and not self._history_ends_with_tool(request)
                and not options.get("images")
            ):
                raise InvalidInput("model batch requires nonempty non-streaming ModelRequests")
            try:
                messages = self._build_messages(request)
            except TypeError as exc:
                raise InvalidInput("model batch request history is invalid") from exc
            options.pop("images", None)
            options.pop("think", None)
            options.pop("reasoning_effort", None)
            raw_tools = options.pop("tools", None)
            raw_tool_choice = options.pop("tool_choice", None)
            raw_response_format = options.pop("response_format", None)
            raw_logprobs = options.pop("logprobs", None)
            raw_top_logprobs = options.pop("top_logprobs", None)
            options.pop("cancel_token", None)
            options.pop("cancel_event", None)
            options.pop("no_cache_retain", None)
            options.pop("cache_prompt", None)
            options.pop("prompt_cache_key", None)
            tools = _normalize_tools(raw_tools)
            tool_choice = _normalize_tool_choice(raw_tool_choice, tools)
            response_format = _normalize_response_format(raw_response_format)
            logprobs, top_logprobs = _normalize_logprobs_options(raw_logprobs, raw_top_logprobs)
            forwarded = self._payload_options(options)
            preview = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": tool_choice,
                "response_format": response_format,
                "logprobs": logprobs,
                "top_logprobs": top_logprobs,
                **forwarded,
            }

        try:
            json.dumps(preview, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise InvalidInput("invalid sonder-inference batch request configuration") from exc

    def generate_batch(
        self,
        requests: Sequence[ModelRequest],
        context: OperationContext,
        *,
        max_workers: int = 2,
    ) -> tuple[ModelBatchOutcome, ...]:
        """Coalesce same-model shared-prefix requests contiguously while preserving caller index order."""
        if type(max_workers) is not int or not 1 <= max_workers <= MAX_BATCH_WORKERS:
            raise InvalidInput("model batch max_workers must be an integer from 1 to 8")
        if (
            not isinstance(requests, Sequence)
            or isinstance(requests, (str, bytes))
            or len(requests) > MAX_BATCH_REQUESTS
        ):
            raise InvalidInput("model batch requires a finite sequence of at most 64 requests")
        items = tuple(islice(iter(requests), MAX_BATCH_REQUESTS + 1))
        if len(items) > MAX_BATCH_REQUESTS:
            raise InvalidInput("model batch exceeds 64 requests")
        if not items:
            empty_plan = plan_model_request_batch((), scope=context.principal_id)
            diag = empty_plan.diagnostics()
            with self._lock:
                self._last_batch_coalescing = dict(diag)
            global _PROCESS_GATEWAY_OBSERVED, _PROCESS_LAST_BATCH_COALESCING
            with _PROCESS_COALESCING_LOCK:
                _PROCESS_GATEWAY_OBSERVED = True
                _PROCESS_LAST_BATCH_COALESCING = dict(diag)
            self._call.batch_coalescing = dict(diag)
            return ()

        settings = self.settings()
        for item in items:
            self._validate_batch_request(item, settings)

        plan = plan_model_request_batch(
            items,
            select_model=lambda req: self.select_model(req, settings),
            scope=context.principal_id,
        )
        conv_key = _conversation_key(context)
        prepared: list[ModelRequest] = []
        for idx, req in enumerate(items):
            derived_key = plan.item_cache_keys[idx]
            raw_opts = req.options if isinstance(req.options, Mapping) else {}
            if (
                derived_key is not None
                and not request_disables_cache_retention(req)
                and raw_opts.get("prompt_cache_key") is None
                and conv_key is None
            ):
                merged_opts = dict(raw_opts)
                merged_opts["prompt_cache_key"] = derived_key
                prepared.append(replace(req, options=merged_opts))
            else:
                prepared.append(req)

        outcomes, effective_plan = generate_batch_with_plan(
            self,
            tuple(prepared),
            context,
            max_workers=max_workers,
            plan=plan,
        )
        diag = effective_plan.diagnostics()
        with self._lock:
            self._last_batch_coalescing = dict(diag)
        with _PROCESS_COALESCING_LOCK:
            _PROCESS_GATEWAY_OBSERVED = True
            _PROCESS_LAST_BATCH_COALESCING = dict(diag)
        self._call.batch_coalescing = dict(diag)
        return outcomes

    # -- embed & rerank ----------------------------------------------------

    @staticmethod
    def _resolve_operation_model(
        settings: SonderInferenceConfig,
        explicit_model: str | None,
        *,
        tier: str,
        configured: str,
        operation: str,
    ) -> str:
        if explicit_model is not None:
            if not isinstance(explicit_model, str) or not explicit_model.strip():
                raise InvalidInput(
                    "sonder-inference %s model must be a non-empty string" % operation
                )
            return si_wire_model_id(explicit_model)
        tier_candidate = str(settings.tier_models.get(tier, "") or "").strip()
        if tier_candidate:
            return tier_candidate
        configured_candidate = str(configured or "").strip()
        if configured_candidate:
            return configured_candidate
        return settings.model

    def _require_operation_snapshot(
        self,
        settings: SonderInferenceConfig,
        timeout: float,
        context: OperationContext,
        *,
        model: str,
        explicit_model: str | None,
    ) -> HealthSnapshot:
        had_cached = self._peek_health(settings) is not None
        with _cancellation_scope(context.cancellation):
            snap = self._require_ready(settings, timeout)
        # If cached health came from before a server model switch and does not
        # list the explicitly requested model yet, refresh once before failing.
        if (
            had_cached
            and explicit_model is not None
            and model != DEFAULT_MODEL
            and not self._serves(snap, model)
        ):
            with _cancellation_scope(context.cancellation):
                refreshed = self.health(settings=settings, refresh=True)
                if refreshed.state != "ready":
                    snap = self._require_ready(settings, timeout)
                else:
                    snap = refreshed
        return snap

    @staticmethod
    def _check_served_model(
        data: Mapping[str, object],
        *,
        explicit_model: str | None,
        operation: str,
    ) -> str:
        extension = data.get("sonder")
        if isinstance(extension, dict) and "api_version" in extension:
            if extension["api_version"] != API_VERSION:
                raise DependencyUnavailable(
                    "incompatible sonder-inference API version %r (this runtime speaks %d)"
                    % (extension["api_version"], API_VERSION)
                )
        raw_served = data.get("model")
        if not isinstance(raw_served, str) or not raw_served.strip() or raw_served.strip() == DEFAULT_MODEL:
            raise DependencyUnavailable(
                "incompatible sonder-inference API: the %s response did not name the served model"
                % operation
            )
        served = raw_served.strip()
        if (
            explicit_model is not None
            and explicit_model.strip() != DEFAULT_MODEL
            and served != explicit_model.strip()
        ):
            raise DependencyUnavailable(
                "sonder-inference served %s model %r instead of requested %r"
                % (operation, served, explicit_model.strip())
            )
        return served

    _OpResult = TypeVar("_OpResult")

    def _dispatch_capability_operation(
        self,
        settings: SonderInferenceConfig,
        context: OperationContext,
        *,
        model: str,
        predicate: Callable[[Mapping[str, object] | None], bool],
        runner: Callable[["SonderInferenceGateway"], _OpResult],
    ) -> _OpResult:
        if settings.private_worker or not settings.workers:
            with self._local_slot(settings, context):
                return runner(self)
        with _cancellation_scope(context.cancellation):
            usable = self._operation_placement_candidates(
                settings, context, model=model, predicate=predicate,
            )
        if not usable:
            with self._local_slot(settings, context):
                return runner(self)
        excluded: set[str] = set()
        last_error: SonderError | None = None
        while True:
            acquired = self._acquire_endpoint(usable, excluded, context)
            if acquired is None:
                assert last_error is not None
                raise last_error
            chosen, _load = acquired
            key, gateway, _endpoint = chosen
            try:
                return runner(gateway)
            except (SonderInferenceUnreachable, SonderInferenceOverloaded) as exc:
                excluded.add(key)
                last_error = exc
                saturated = isinstance(exc, SonderInferenceOverloaded) or exc.timed_out
                if saturated and not self._has_free_endpoint(usable, excluded):
                    raise
                continue
            finally:
                self._release_endpoint(key)

    def _embed_here(
        self,
        items: list[str],
        context: OperationContext,
        *,
        settings: SonderInferenceConfig,
        model: str,
        explicit_model: str | None,
    ) -> Sequence[Embedding]:
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=model,
        )
        self._enforce_consent(cfg, context)
        timeout = self._call_timeout(settings, context)
        self._call.settings = settings
        snap = self._require_operation_snapshot(
            settings, timeout, context, model=model, explicit_model=explicit_model,
        )
        self._check_liveness(context, phase="before embedding call")
        self._enforce_remote_model_consent(snap.document, model, context)
        if not embeddings_supported(snap.document, model=model):
            raise DependencyUnavailable(
                "sonder-inference at %s does not advertise embeddings capability for %r; "
                "configure an embedding model on Sonder Inference" % (settings.display_base_url, model)
            )
        if explicit_model is not None and model != DEFAULT_MODEL and not self._serves(snap, model):
            raise DependencyUnavailable(
                "sonder-inference at %s does not serve requested embedding model %r"
                % (settings.display_base_url, model)
            )
        with trust_scope(settings.ca_bundle):
            data = self._post(
                "/v1/embeddings",
                {"model": model, "input": items},
                cfg,
                timeout,
                context=context,
            )
        self._check_liveness(context, phase="during embedding call")
        served = self._check_served_model(
            data, explicit_model=explicit_model, operation="embeddings",
        )
        embeddings = self._embedding_results(data, items, served)
        activity_tracker.record_event(
            "embedding_outcome",
            provider=PROVIDER_ID,
            summary=json.dumps({"model": served, "count": len(embeddings)}, sort_keys=True),
            model=served,
            count=len(embeddings),
        )
        return embeddings

    def embed(
        self,
        texts: Sequence[str],
        context: OperationContext,
        *,
        model: str | None = None,
    ) -> Sequence[Embedding]:
        if isinstance(texts, (str, bytes)):
            raise InvalidInput("sonder-inference embed expects a sequence of strings")
        items = list(texts)
        if not items:
            raise InvalidInput("sonder-inference embed requires at least one input text")
        if len(items) > MAX_EMBED_INPUTS:
            raise InvalidInput(
                "sonder-inference embed accepts at most %d inputs per request" % MAX_EMBED_INPUTS
            )
        if any(not isinstance(item, str) for item in items):
            raise InvalidInput("sonder-inference embed inputs must all be strings")
        settings = self.settings()
        target_model = self._resolve_operation_model(
            settings, model, tier="embedding", configured=settings.embed_model, operation="embed",
        )
        return self._dispatch_capability_operation(
            settings,
            context,
            model=target_model,
            predicate=lambda doc: embeddings_supported(doc, model=target_model),
            runner=lambda gateway: gateway._embed_here(
                items, context, settings=gateway.settings(), model=target_model,
                explicit_model=None if model is None else target_model,
            ),
        )

    @staticmethod
    def _parse_rerank_chunk(
        data: Mapping[str, object],
        chunk: list[str],
        *,
        offset: int,
        explicit_model: str | None,
        return_documents: bool,
    ) -> tuple[str, list[RerankScore]]:
        served = SonderInferenceGateway._check_served_model(
            data, explicit_model=explicit_model, operation="rerank",
        )
        raw_rows = data.get("results") if "results" in data else data.get("data")
        if not isinstance(raw_rows, list) or any(not isinstance(row, Mapping) for row in raw_rows):
            raise DependencyUnavailable("sonder-inference returned invalid rerank results")
        if len(raw_rows) != len(chunk):
            raise DependencyUnavailable(
                "sonder-inference returned %d rerank results for %d documents"
                % (len(raw_rows), len(chunk))
            )
        seen_indices: set[int] = set()
        chunk_scores: list[RerankScore] = []
        for row in raw_rows:
            idx = row.get("index")
            if type(idx) is not int or not (0 <= idx < len(chunk)) or idx in seen_indices:
                raise DependencyUnavailable("sonder-inference returned invalid rerank indexes")
            seen_indices.add(idx)
            raw_score = row.get("relevance_score")
            if (
                isinstance(raw_score, bool)
                or not isinstance(raw_score, numbers.Real)
                or not math.isfinite(float(raw_score))
            ):
                raise DependencyUnavailable("sonder-inference returned invalid rerank relevance_score")
            if "document" in row and row["document"] is not None:
                raw_doc = row["document"]
                valid_doc = isinstance(raw_doc, str) or (
                    isinstance(raw_doc, Mapping) and isinstance(raw_doc.get("text"), str)
                )
                if not valid_doc:
                    raise DependencyUnavailable("sonder-inference returned invalid rerank document payload")
            doc_text = chunk[idx] if return_documents else None
            chunk_scores.append(
                RerankScore(
                    index=offset + idx,
                    relevance_score=float(raw_score),
                    model=served,
                    document=doc_text,
                )
            )
        if seen_indices != set(range(len(chunk))):
            raise DependencyUnavailable("sonder-inference returned incomplete rerank indexes")
        return served, chunk_scores

    def _rerank_here(
        self,
        query: str,
        items: list[str],
        context: OperationContext,
        *,
        settings: SonderInferenceConfig,
        model: str,
        explicit_model: str | None,
        top_n: int | None,
        chunk_size: int,
        return_documents: bool,
    ) -> tuple[RerankScore, ...]:
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=model,
        )
        self._enforce_consent(cfg, context)
        timeout = self._call_timeout(settings, context)
        self._call.settings = settings
        snap = self._require_operation_snapshot(
            settings, timeout, context, model=model, explicit_model=explicit_model,
        )
        self._check_liveness(context, phase="before rerank call")
        self._enforce_remote_model_consent(snap.document, model, context)
        if not rerank_supported(snap.document, model=model):
            raise UnsupportedProviderFeature(
                "rerank is not supported by sonder-inference at %s "
                "(endpoint does not advertise rerank capability for %r)"
                % (settings.display_base_url, model)
            )
        if explicit_model is not None and model != DEFAULT_MODEL and not self._serves(snap, model):
            raise DependencyUnavailable(
                "sonder-inference at %s does not serve requested rerank model %r"
                % (settings.display_base_url, model)
            )
        all_scores: list[RerankScore] = []
        batch_served: str | None = None
        batch_count = 0
        with trust_scope(settings.ca_bundle):
            for offset in range(0, len(items), chunk_size):
                self._check_liveness(context, phase="before rerank batch")
                chunk = items[offset:offset + chunk_size]
                payload = {
                    "model": model,
                    "query": query,
                    "documents": chunk,
                    "top_n": len(chunk),
                    "return_documents": return_documents,
                }
                data = self._post(
                    "/v1/rerank", payload, cfg, timeout, context=context,
                )
                self._check_liveness(context, phase="during rerank call")
                served, chunk_scores = self._parse_rerank_chunk(
                    data,
                    chunk,
                    offset=offset,
                    explicit_model=explicit_model,
                    return_documents=return_documents,
                )
                if batch_served is None:
                    batch_served = served
                elif served != batch_served:
                    raise DependencyUnavailable(
                        "sonder-inference switched rerank served model mid-request (%r -> %r)"
                        % (batch_served, served)
                    )
                all_scores.extend(chunk_scores)
                batch_count += 1
        all_scores.sort(key=lambda item: (-item.relevance_score, item.index))
        selected = all_scores[:top_n] if top_n is not None else all_scores
        assert batch_served is not None
        activity_tracker.record_event(
            "rerank_outcome",
            provider=PROVIDER_ID,
            summary=json.dumps(
                {"model": batch_served, "documents": len(items), "batches": batch_count, "returned": len(selected)},
                sort_keys=True,
            ),
            model=batch_served,
            documents=len(items),
            batches=batch_count,
            returned=len(selected),
        )
        return tuple(selected)

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        context: OperationContext | None = None,
        *,
        model: str | None = None,
        top_n: int | None = None,
        batch_size: int | None = None,
        return_documents: bool = False,
    ) -> tuple[RerankScore, ...]:
        """Score ``documents`` against ``query`` via capability-gated ``/v1/rerank``."""
        if not isinstance(query, str) or not query.strip():
            raise InvalidInput("sonder-inference rerank query must be a non-empty string")
        if isinstance(documents, (str, bytes)):
            raise InvalidInput("sonder-inference rerank expects a sequence of document strings")
        items = list(documents)
        if not items:
            raise InvalidInput("sonder-inference rerank requires at least one document")
        if len(items) > MAX_RERANK_DOCUMENTS:
            raise InvalidInput(
                "sonder-inference rerank accepts at most %d documents per request" % MAX_RERANK_DOCUMENTS
            )
        if any(not isinstance(doc, str) for doc in items):
            raise InvalidInput("sonder-inference rerank documents must all be strings")
        if top_n is not None and (type(top_n) is not int or top_n <= 0):
            raise InvalidInput("sonder-inference rerank top_n must be a positive integer")
        if batch_size is not None and (
            type(batch_size) is not int or not (1 <= batch_size <= MAX_RERANK_BATCH_SIZE)
        ):
            raise InvalidInput(
                "sonder-inference rerank batch_size must be in 1..%d" % MAX_RERANK_BATCH_SIZE
            )
        if not isinstance(return_documents, bool):
            raise InvalidInput("sonder-inference rerank return_documents must be a boolean")
        chunk_size = batch_size if batch_size is not None else DEFAULT_RERANK_BATCH_SIZE
        resolved_context = (
            context
            if context is not None
            else (current_operation_context() or local_owner_context(correlation_id="sonder-rerank"))
        )
        settings = self.settings()
        target_model = self._resolve_operation_model(
            settings, model, tier="rerank", configured=settings.rerank_model, operation="rerank",
        )
        return self._dispatch_capability_operation(
            settings,
            resolved_context,
            model=target_model,
            predicate=lambda doc: rerank_supported(doc, model=target_model),
            runner=lambda gateway: gateway._rerank_here(
                query,
                items,
                resolved_context,
                settings=gateway.settings(),
                model=target_model,
                explicit_model=None if model is None else target_model,
                top_n=top_n,
                chunk_size=chunk_size,
                return_documents=return_documents,
            ),
        )

    def _post_infill_v1_with_legacy_fallback(
        self,
        body: dict[str, object],
        cfg: OpenAICompatibleConfig,
        timeout: float,
        *,
        context: OperationContext,
    ) -> tuple[dict[str, object], str]:
        """POST ``/v1/infill``, falling back to ``/infill`` only on 404/405/501."""
        try:
            data = self._post(V1_INFILL_PATH, body, cfg, timeout, context=context)
            return data, V1_INFILL_PATH
        except InvalidInput as exc:
            http_code = getattr(exc.__cause__, "code", None)
            if http_code not in (404, 405, 501):
                raise
        self._check_liveness(context, phase="before /infill fallback")
        data = self._post(INFILL_PATH, body, cfg, timeout, context=context)
        return data, INFILL_PATH

    def _generate_fim_here(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        """Route ``ModelRequest`` carrying ``input_prefix``/``input_suffix`` to ``/v1/infill``."""
        options = dict(request.options or {})
        if (
            (request.system or "").strip()
            or request.history
            or any(
                options.get(key) not in (None, False, "", [], {})
                for key in (
                    "images",
                    "tools",
                    "tool_choice",
                    "response_format",
                    "logprobs",
                    "top_logprobs",
                )
            )
        ):
            raise InvalidInput(
                "FIM options ('input_prefix'/'input_suffix'/'input_extra') cannot be combined "
                "with system prompts, chat history, tools, images, response_format, or logprobs"
            )
        raw_prefix = options.pop("input_prefix", "")
        raw_suffix = options.pop("input_suffix", "")
        raw_extra = options.pop("input_extra", ())
        prompt_tail = "" if request.prompt is None else request.prompt
        if (
            not isinstance(raw_prefix, str)
            or not isinstance(raw_suffix, str)
            or not isinstance(prompt_tail, str)
        ):
            raise InvalidInput("FIM input_prefix, input_suffix, and prompt must be strings")
        if "\x00" in raw_prefix or "\x00" in raw_suffix or "\x00" in prompt_tail:
            raise InvalidInput("FIM text must not contain NUL bytes")
        if (
            len(raw_prefix) > MAX_INFILL_AFFIX_CHARS
            or len(raw_suffix) > MAX_INFILL_AFFIX_CHARS
            or len(prompt_tail) > MAX_INFILL_AFFIX_CHARS
        ):
            raise InvalidInput(
                "FIM prefix and suffix are each limited to %d characters" % MAX_INFILL_AFFIX_CHARS
            )
        if not (raw_prefix + prompt_tail).strip() and not raw_suffix.strip():
            raise InvalidInput("FIM request needs a non-empty input_prefix, prompt, or input_suffix")
        try:
            extra = normalize_infill_extra(raw_extra)
        except ValueError as exc:
            raise InvalidInput(str(exc)) from None

        no_retain, raw_cache_prompt, _explicit_cache_key = self._validate_cache_retention_options(
            options, request.routing_metadata,
        )
        for transient_key in (
            "cancel_token",
            "cancel_event",
            "think",
            "reasoning_effort",
            "model",
            "prompt_cache_key",
            "no_cache_retain",
            "cache_prompt",
            "approx_tokens",
            "adapter",
            "lora",
            "images",
            "tools",
            "tool_choice",
            "response_format",
            "logprobs",
            "top_logprobs",
        ):
            options.pop(transient_key, None)

        settings = self.settings()
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=settings.model,
        )
        self._enforce_consent(cfg, context)
        timeout = self._call_timeout(settings, context)
        model = self.select_model(request, settings)
        explicit_raw = (request.options or {}).get("model")
        explicit_model = (
            None if explicit_raw is None or is_stable_alias(explicit_raw) else model
        )
        forwarded = self._payload_options(options)
        payload: dict[str, object] = {
            "model": model,
            "input_prefix": raw_prefix,
            "input_suffix": raw_suffix,
            "stream": False,
            **forwarded,
        }
        if prompt_tail:
            payload["prompt"] = prompt_tail
        if extra:
            payload["input_extra"] = [
                {"filename": str(item["filename"]), "text": str(item["text"])}
                for item in extra
            ]
        if "max_tokens" in payload and "n_predict" not in payload:
            payload["n_predict"] = payload["max_tokens"]
        if no_retain:
            payload["cache_prompt"] = False
        elif raw_cache_prompt is not None:
            payload["cache_prompt"] = raw_cache_prompt

        self._call.settings = settings
        snap = self._require_operation_snapshot(
            settings, timeout, context, model=model, explicit_model=explicit_model,
        )
        self._check_liveness(context, phase="before infill call")
        self._enforce_remote_model_consent(snap.document, model, context)
        if not fim_supported(snap.document, model=model):
            raise UnsupportedProviderFeature(
                "code infill is not supported by sonder-inference at %s "
                "(endpoint does not advertise the 'fim' capability for %r); bind a "
                "FIM-capable model to the %r tier"
                % (settings.display_base_url, model, request.tier or "code")
            )
        if explicit_model is not None and model != DEFAULT_MODEL and not self._serves(snap, model):
            raise DependencyUnavailable(
                "sonder-inference at %s does not serve requested infill model %r"
                % (settings.display_base_url, model)
            )
        tune_request(payload, None, snap.document, self._env)
        payload.pop("chat_template_kwargs", None)
        started = time.monotonic()
        with trust_scope(settings.ca_bundle), _force_no_capture_scope(no_retain):
            data, used_path = self._post_infill_v1_with_legacy_fallback(
                payload, cfg, timeout, context=context,
            )
        self._check_liveness(context, phase="during infill call")
        served = self._check_served_model(
            data, explicit_model=explicit_model, operation="infill",
        )
        parsed = parse_infill_response(data, served=served, endpoint=used_path)
        si_meta = parse_si_meta(data)
        self._si_warnings.report(si_meta)
        timings = data.get("timings") if isinstance(data.get("timings"), dict) else {}
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        measured = _response_timings(timings, usage)
        prompt_count = data.get("tokens_evaluated")
        if prompt_count is None:
            prompt_count = usage.get("prompt_tokens", timings.get("prompt_n"))
        output_count = data.get("tokens_predicted")
        if output_count is None:
            output_count = usage.get("completion_tokens", timings.get("predicted_n"))
        synthetic_usage = dict(usage)
        if isinstance(prompt_count, int) and "prompt_tokens" not in synthetic_usage:
            synthetic_usage["prompt_tokens"] = prompt_count
        if isinstance(output_count, int) and "completion_tokens" not in synthetic_usage:
            synthetic_usage["completion_tokens"] = output_count
        telemetry = from_openai_compatible(
            {**data, "timings": timings, "usage": synthetic_usage},
            with_usage=bool(synthetic_usage),
        )
        finish: str | None = None
        if parsed.finish_reason == "limit":
            finish = "length"
        elif parsed.finish_reason in ("eos", "stop"):
            finish = "stop"
        elif parsed.finish_reason in ("length", "content_filter"):
            finish = parsed.finish_reason
        self._call.response_meta = {
            key: value
            for key, value in (
                ("endpoint", used_path),
                ("finish_reason", finish),
                ("done_reason", finish),
                ("timings", measured),
            )
            if value is not None
        }
        activity_tracker.record_event(
            "infill_outcome",
            provider=PROVIDER_ID,
            summary=json.dumps(
                {
                    "model": served,
                    "endpoint": used_path,
                    "chars": len(parsed.text),
                    "finish_reason": parsed.finish_reason,
                },
                sort_keys=True,
            ),
            model=served,
            endpoint=used_path,
            chars=len(parsed.text),
        )
        if si_meta is not None:
            if si_meta.request_id is not None:
                self._call.response_meta["upstream_request_id"] = si_meta.request_id
            if si_meta.counts_from_backend is not None:
                self._call.response_meta["token_counts_from_backend"] = si_meta.counts_from_backend
        response = SonderInferenceResponse(
            text=parsed.text,
            model=served,
            tier=request.tier or PROVIDER_ID,
            duration_ms=int((time.monotonic() - started) * 1000),
            tokens_in=optional_token_count(prompt_count, "prompt token count"),
            tokens_out=optional_token_count(output_count, "completion token count"),
            telemetry=telemetry,
            timings=measured,
            finish_reason=finish,
            upstream_request_id=si_meta.request_id if si_meta is not None else None,
        )
        default_registry().observe_inference(PROVIDER_ID, telemetry)
        return response

    def _infill_here(
        self,
        request: CodeInfillRequest,
        context: OperationContext,
        *,
        settings: SonderInferenceConfig,
        model: str,
        explicit_model: str | None,
    ) -> CodeInfillResponse:
        cfg = OpenAICompatibleConfig(
            base_url=settings.base_url, api_key=settings.api_key, model=model,
        )
        self._enforce_consent(cfg, context)
        timeout = self._call_timeout(settings, context)
        self._call.settings = settings
        snap = self._require_operation_snapshot(
            settings, timeout, context, model=model, explicit_model=explicit_model,
        )
        self._check_liveness(context, phase="before infill call")
        self._enforce_remote_model_consent(snap.document, model, context)
        if not fim_supported(snap.document, model=model):
            raise UnsupportedProviderFeature(
                "code infill is not supported by sonder-inference at %s "
                "(endpoint does not advertise the 'fim' capability for %r); bind a "
                "FIM-capable model to the %r tier"
                % (settings.display_base_url, model, request.tier)
            )
        if explicit_model is not None and model != DEFAULT_MODEL and not self._serves(snap, model):
            raise DependencyUnavailable(
                "sonder-inference at %s does not serve requested infill model %r"
                % (settings.display_base_url, model)
            )
        if request.prefer_infill_endpoint or bool(request.extra):
            infill_body = build_infill_payload(
                model,
                request.prefix,
                request.suffix,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                stop=request.stop,
                extra=request.extra,
            )
            tune_request(infill_body, None, snap.document, self._env)
            infill_body.pop("chat_template_kwargs", None)
            with trust_scope(settings.ca_bundle):
                infill_data, used_path = self._post_infill_v1_with_legacy_fallback(
                    infill_body, cfg, timeout, context=context,
                )
            self._check_liveness(context, phase="during infill call")
            infill_served = self._check_served_model(
                infill_data, explicit_model=explicit_model, operation="infill",
            )
            result = parse_infill_response(
                infill_data, served=infill_served, endpoint=used_path,
            )
        else:
            body = build_completions_payload(
                model, request.prefix, request.suffix, max_tokens=request.max_tokens,
                temperature=request.temperature, stop=request.stop,
            )
            tune_request(body, None, snap.document, self._env)
            with trust_scope(settings.ca_bundle):
                try:
                    data = self._post(COMPLETIONS_PATH, body, cfg, timeout, context=context)
                except InvalidInput as exc:
                    # Only a refusal that names the suffix field means "no FIM on
                    # /v1/completions"; any other 400 is the caller's own error.
                    if isinstance(exc, UnsupportedProviderFeature) or not suffix_unsupported(str(exc)):
                        raise
                    self._check_liveness(context, phase="before infill fallback")
                    fallback = build_infill_payload(
                        model, request.prefix, request.suffix, max_tokens=request.max_tokens,
                        temperature=request.temperature, stop=request.stop,
                    )
                    tune_request(fallback, None, snap.document, self._env)
                    fallback_data = self._post(INFILL_PATH, fallback, cfg, timeout, context=context)
                    self._check_liveness(context, phase="during infill call")
                    fallback_served = self._check_served_model(
                        fallback_data, explicit_model=explicit_model, operation="infill",
                    )
                    result = parse_infill_response(fallback_data, served=fallback_served)
                else:
                    self._check_liveness(context, phase="during infill call")
                    served = self._check_served_model(
                        data, explicit_model=explicit_model, operation="infill",
                    )
                    result = parse_completions_response(data, served=served)
        activity_tracker.record_event(
            "infill_outcome",
            provider=PROVIDER_ID,
            summary=json.dumps(
                {"model": result.model, "endpoint": result.endpoint,
                 "chars": len(result.text), "finish_reason": result.finish_reason},
                sort_keys=True,
            ),
            model=result.model,
            endpoint=result.endpoint,
            chars=len(result.text),
        )
        return result

    def infill(
        self,
        request: CodeInfillRequest | None = None,
        context: OperationContext | None = None,
        *,
        input_prefix: str | None = None,
        input_suffix: str | None = None,
        input_extra: Sequence[Mapping[str, str]] = (),
        max_tokens: int = DEFAULT_INFILL_MAX_TOKENS,
        temperature: float | None = None,
        stop: Sequence[str] = (),
        model: str | None = None,
        tier: str = DEFAULT_INFILL_TIER,
        prefer_infill_endpoint: bool = False,
    ) -> CodeInfillResponse:
        """Fill the middle between ``prefix`` and ``suffix``.

        Accepts either a :class:`CodeInfillRequest` or direct keyword arguments
        (``input_prefix`` / ``input_suffix`` / ``input_extra``), which route
        first-class to ``POST /v1/infill`` (falling back to ``/infill`` on
        404/405/501) so multi-file ``input_extra`` and FIM boundary tokens are
        assembled natively by ``sonder-infer`` rather than BPE-split under
        ``/v1/completions`` ``parse_special=false``.
        """
        if request is None and (input_prefix is not None or input_suffix is not None):
            if isinstance(stop, (str, bytes)) or not isinstance(stop, Sequence):
                raise InvalidInput("sonder-inference infill stop must be a sequence of strings")
            try:
                request = CodeInfillRequest(
                    prefix="" if input_prefix is None else input_prefix,
                    suffix="" if input_suffix is None else input_suffix,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    stop=tuple(stop),
                    model=model,
                    tier=tier,
                    extra=tuple(input_extra) if isinstance(input_extra, Sequence) and not isinstance(input_extra, (str, bytes, bytearray)) else input_extra,  # type: ignore[arg-type]
                    prefer_infill_endpoint=True,
                )
            except ValueError as exc:
                raise InvalidInput(str(exc)) from None
        elif not isinstance(request, CodeInfillRequest):
            raise InvalidInput("sonder-inference infill requires a CodeInfillRequest")
        elif prefer_infill_endpoint and not request.prefer_infill_endpoint:
            request = replace(request, prefer_infill_endpoint=True)
        resolved_context = (
            context
            if context is not None
            else (current_operation_context() or local_owner_context(correlation_id="sonder-infill"))
        )
        settings = self.settings()
        target_model = self._resolve_operation_model(
            settings, request.model, tier=request.tier, configured="", operation="infill",
        )
        return self._dispatch_capability_operation(
            settings,
            resolved_context,
            model=target_model,
            predicate=lambda doc: fim_supported(doc, model=target_model),
            runner=lambda gateway: gateway._infill_here(
                request,
                resolved_context,
                settings=gateway.settings(),
                model=target_model,
                explicit_model=None if request.model is None else target_model,
            ),
        )


__all__ = [
    "API_VERSION",
    "_error_document_fields",
    "CORRELATION_VALUE",
    "DEFAULT_BASE_URL",
    "DEFAULT_RERANK_BATCH_SIZE",
    "DETOKENIZE_PATH",
    "KV_PREFIX_INSPECT_PATH",
    "KV_PREFIX_REVOKE_PATH",
    "KV_PREFIX_REVOKE_TIMEOUT_SECONDS",
    "W2_REPACK_PLAN_PATH",
    "DETOKENIZE_TIMEOUT_SECONDS",
    "EMBEDDING_MARKERS",
    "FIM_MARKERS",
    "ENV_ALLOW_TEXT_CAPTURE",
    "ENV_EMBED_MODEL",
    "ENV_NATIVE_TOOLS",
    "ENV_NODE_HEALTH_BASELINES",
    "ENV_PRIVATE_WORKERS",
    "ENV_RERANK_MODEL",
    "HealthSnapshot",
    "IdentityObservation",
    "LOGPROBS_MARKERS",
    "MAX_RERANK_BATCH_SIZE",
    "MAX_RERANK_DOCUMENTS",
    "MAX_RESPONSE_TOOL_CALLS",
    "MAX_SCORE_PAIRS",
    "MAX_TOP_LOGPROBS",
    "NATIVE_TOOLS_REFUSAL",
    "NATIVE_TOOL_MARKERS",
    "PLAN_PATH",
    "PLAN_SCHEMA",
    "PLAN_TIMEOUT_SECONDS",
    "PROVIDER_ID",
    "PROVIDER_LABEL",
    "PrivateWorkerSpec",
    "Readiness",
    "RERANK_MARKERS",
    "RerankScore",
    "SCORE_PATH",
    "STATUS_KEYS",
    "STRUCTURED_OUTPUT_MARKERS",
    "SonderInferenceConfig",
    "SonderInferenceGateway",
    "SonderInferenceOverloaded",
    "SonderInferencePreempted",
    "SonderInferenceResponse",
    "SonderInferenceUnreachable",
    "WORKLOAD_BY_SOURCE",
    "check_endpoint_policy",
    "config_from_env",
    "correlation_headers",
    "direct_get_transport",
    "direct_post_transport",
    "embeddings_supported",
    "fetch_loopback_json_health",
    "fim_supported",
    "get_process_gateway_coalescing",
    "is_loopback_url",
    "reset_process_gateway_coalescing_for_tests",
    "logprobs_supported",
    "native_tools_supported",
    "normalize_base_url",
    "BatchPlannerEstimatorProjection",
    "ConcurrentSpecCostGateProjection",
    "FusedQ4CpuMoeProjection",
    "parse_batch_planner_estimator",
    "parse_batch_planner_preemption",
    "parse_concurrent_spec_cost_gate",
    "parse_cplm_max_pointer_key_bytes",
    "parse_cplm_q8_projection_bytes",
    "parse_cplm_resident_payload_bytes",
    "parse_fused_q4_cpu_moe_swiglu",
    "parse_fused_q8_lm_head",
    "parse_model_footprints",
    "parse_moe_routing_truncation",
    "parse_node_health_baselines",
    "parse_prefix_coalescer",
    "parse_private_workers",
    "parse_tree_draft_verify",
    "PrefixCoalescerProjection",
    "project_moe_routing_event",
    "read_ready_file",
    "rerank_supported",
    "resolve_api_key",
    "si_auth_headers",
    "structured_output_supported",
    "summarize_decode_telemetry",
    "TreeDraftVerifyProjection",
    "trust_scope",
]
