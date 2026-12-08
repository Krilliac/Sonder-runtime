"""Ollama gateway adapter implementing the ModelGateway port (SPEC-3 Phase 3).

Centralizes model transport behind the port contract: tier resolution,
endpoint consent classification, bounded local retries, and timeout
handling all flow through the legacy transport (which already owns those
rules), while the port boundary enforces the operation-context consent
gates and maps driver exceptions into the domain error taxonomy — callers
never see ModelCallError, urllib, or HTTP details.

Acceptance properties (SPEC-3 Phase 3):
- Local retries remain bounded (delegated to the legacy transport).
- Remote-Ollama and hosted calls remain single-attempt (ditto).
- Consent gates cannot be bypassed through this lane: a cloud-classified
  tier is refused unless the caller's OperationContext explicitly allows
  cloud, before any request leaves the machine.
"""
from __future__ import annotations

import ipaddress
import importlib
from contextlib import nullcontext
import logging
import math
import os
import time
import urllib.parse
from typing import Sequence

logger = logging.getLogger(__name__)

from ...application.context import OperationContext
from ...application.ports.model_gateway import (
    Embedding,
    ModelRequest,
    ModelResponse,
    optional_token_count,
    require_embedding_vector,
    require_model_text,
)
from ...application.ports.specialized_lifecycle import EmbeddingRequest
from ...application.ports.model_target import (
    ModelGenerateFactory,
    ModelSystemBuilder,
    ModelTarget,
    ModelTargetResolver,
    ResolvedModelRoute,
    target_resolver_without_identity,
)
from ...platform import context_policy
from ...platform.tier_model_options import tier_num_ctx as _configured_tier_num_ctx
from ...platform.metrics import default_registry
from .telemetry import from_ollama
from ..model_transport import ModelCallError
ollama_endpoint = importlib.import_module(
    "sonder_runtime.adapters.inference.ollama_endpoint"
)
ollama_pool = importlib.import_module(
    "sonder_runtime.adapters.inference.ollama_pool"
)
from ...domain.common.errors import (
    Cancelled,
    Conflict,
    DeadlineExceeded,
    DependencyUnavailable,
    Forbidden,
    InternalFailure,
    InvalidInput,
)
from ...domain.model_capabilities import (
    GATEWAY_CAPABILITY_CHAT,
    GATEWAY_CAPABILITY_EMBEDDINGS,
    GATEWAY_CAPABILITY_TIERED_ROUTING,
)
from ...domain import reasoning_continuation as reasoning_continuation_policy
from ...domain.sampling_temperature import check_temperature


# Static, provider-shape facts — never a live probe result.  Ollama resolves
# its model identity per request (a tier may select a different local or
# hosted model each call), so it advertises tiered routing rather than one
# fixed endpoint/model.
CAPABILITIES = frozenset({
    GATEWAY_CAPABILITY_CHAT,
    GATEWAY_CAPABILITY_EMBEDDINGS,
    GATEWAY_CAPABILITY_TIERED_ROUTING,
})


def _check_liveness(
    context: OperationContext, *, phase: str = "before model call"
) -> float | None:
    if context.expired:
        # Zero remaining time previously became timeout=None, turning an expired
        # request into an unbounded model call.
        raise DeadlineExceeded(f"operation deadline exceeded {phase}")
    if context.cancellation is not None and context.cancellation.cancelled:
        raise Cancelled(f"operation cancelled {phase}")
    return context.remaining_seconds


def _is_loopback(value: str) -> bool:
    """Whether an endpoint points at this machine.

    Deliberately duplicated from ``ollama_endpoint.is_loopback`` rather than
    imported. The architecture check forbids the adapters layer importing root
    modules, and it separately confines ``urllib`` to adapters -- so this cannot
    be shared via domain or platform either, and two copies are the only shape
    the layering permits. Kept behaviourally identical on purpose: if one
    changes, change both.
    """
    try:
        host = urllib.parse.urlparse(value or "").hostname
        if not host:
            return False
        if "%" in host:
            return False
        if host.casefold().rstrip(".") == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _configured_remote_worker() -> bool:
    """Whether typed or legacy worker configuration names a remote worker.

    Re-derived from the environment rather than a shared pool instance: the
    architecture forbids this adapters-layer module depending on the
    server-owned pool singleton, and a fresh read keeps this consent check
    correct regardless of which composition root built the actual pool.
    """
    return ollama_pool.has_configured_remote_workers()


def _enforce_local_endpoint(base: str, context: OperationContext) -> None:
    # A loopback primary is not sufficient: a configured worker pool can route
    # this same request to a remote machine (SONDER_OLLAMA_WORKERS) even while
    # the primary endpoint stays local, so both must be local for consent to
    # be unnecessary.
    remote_capable = not _is_loopback(base) or _configured_remote_worker()
    if remote_capable and not context.remote_ollama_allowed:
        # The adapter used to enforce hosted-tier consent but silently sent local-
        # tier prompts to a remotely configured endpoint or worker without consent.
        raise Forbidden(
            "Ollama route may leave this machine but this operation context does "
            "not allow remote Ollama"
        )


def _map_model_error(exc) -> Exception:
    kind = getattr(exc, "kind", "unknown")
    detail = getattr(exc, "detail", str(exc))
    if getattr(exc, "tool_lane_refused", False):
        # The deny-list refusal text, verbatim, as the packaged permission error.
        return Forbidden(detail)
    if kind == "timeout":
        return DeadlineExceeded(detail)
    if kind == "cancelled":
        return Cancelled(detail)
    if kind == "admission":
        # A typed refusal (host memory floor, full queue, pinned window): the
        # caller should ask again later, not treat the model as down.
        refusal = Conflict(detail)
        refusal.retry_after_seconds = getattr(exc, "retry_after_seconds", None)
        return refusal
    if getattr(exc, "transient", False) or kind in (
        "request", "protocol", "empty_response",
    ):
        return DependencyUnavailable(detail)
    return InternalFailure(detail)


class OllamaGateway:
    """ModelGateway over provider-owned Ollama dependencies.

    ``target_resolver``, ``system_builder``, and ``generate_factory`` are
    injected because tier policy and system context belong to the application
    composition boundary, not this transport adapter.
    """

    _default_target_resolver = None
    _default_generate_factory = None

    @classmethod
    def configure_default_providers(cls, *, target_resolver, generate_factory) -> None:
        """Install providers from an explicit composition boundary."""
        if target_resolver is None or generate_factory is None:
            raise ValueError("default Ollama providers must be callable")
        cls._default_target_resolver = target_resolver
        cls._default_generate_factory = generate_factory
        logger.info("OllamaGateway default providers configured")

    def __init__(
        self,
        *,
        target_resolver: ModelTargetResolver | None = None,
        system_builder: ModelSystemBuilder | None = None,
        generate_factory: ModelGenerateFactory | None = None,
        embedding_provider=None,
        session_num_ctx: int | None = None,
    ):
        self._target_resolver = target_resolver or type(self)._default_target_resolver
        self._route_issuer = object()
        self._system_builder = system_builder
        self._generate_factory = generate_factory or type(self)._default_generate_factory
        self._embedding_provider = embedding_provider
        self._session_num_ctx = (
            context_policy.default_requested()
            if session_num_ctx is None else int(session_num_ctx)
        )
        logger.info(
            f"OllamaGateway initialized, session_num_ctx={self._session_num_ctx}"
        )

    @property
    def capabilities(self) -> frozenset[str]:
        """Typed capability metadata; shape matches ``ProviderHealth.capabilities``."""
        return CAPABILITIES

    def resolve_route(self, request: ModelRequest, context: OperationContext):
        """Resolve the route whose identity may be used by a live prefix."""
        _check_liveness(context)
        if self._target_resolver is None:
            raise DependencyUnavailable(
                "Ollama gateway requires an injected target provider"
            )
        # An unpinned alias inherits the operator's strict default. Concrete
        # tier/model requests remain pinned by the policy owner itself.
        target = self._target_resolver(request.tier or "sonder", None)
        if not isinstance(target, ModelTarget):
            raise DependencyUnavailable("model target provider returned invalid target")
        if target.tier_label == "cloud-disabled":
            raise Forbidden("cloud tiers are disabled on this runtime")
        if not isinstance(target.model, str) or not target.model.strip():
            raise DependencyUnavailable("model route identity is unavailable")
        if not isinstance(target.tier_label, str) or not target.tier_label.strip():
            raise InvalidInput("unknown model tier %r" % (request.tier,))
        if type(target.cloud) is not bool:
            raise DependencyUnavailable("model cloud classification is invalid")
        if target.tokenizer is not None and not isinstance(target.tokenizer, str):
            raise DependencyUnavailable("model tokenizer identity is invalid")
        if target.template is not None and not isinstance(target.template, str):
            raise DependencyUnavailable("model template identity is invalid")
        _enforce_local_endpoint(ollama_endpoint.normalize(), context)
        if target.cloud and not context.cloud_allowed:
            raise Forbidden("cloud tier requires caller consent")
        return ResolvedModelRoute(
            "ollama", target.model, request.tier, target.tier_label,
            target.cloud, target.tokenizer or "", target.template or "",
            self._route_issuer,
        )

    def _tier_num_ctx(self, tier_label, cloud) -> int:
        """The tier's configured Ollama ``num_ctx`` (``SONDER_OLLAMA_TIER_OPTIONS``), else the session window."""
        if not cloud:
            configured = _configured_tier_num_ctx(tier_label)
            if configured is not None:
                return configured
        return self._session_num_ctx

    def generate(
        self, request: ModelRequest, context: OperationContext
    ) -> ModelResponse:
        if not (request.prompt or "").strip():
            raise InvalidInput("model request prompt is empty")
        if self._target_resolver is None or self._generate_factory is None:
            raise DependencyUnavailable(
                "Ollama gateway requires injected target and generate providers"
            )
        logger.debug(f"OllamaGateway.generate: tier={request.tier!r}")
        options = dict(request.options or {})
        if "_resolved_route" in options:
            raise InvalidInput("resolved routes cannot be supplied as model options")
        resolved_route = request._resolved_route
        if resolved_route is None:
            target = target_resolver_without_identity(self._target_resolver)(
                request.tier or "sonder", None,
            )
            if not isinstance(target, ModelTarget):
                raise DependencyUnavailable("model target provider returned invalid target")
            model, cloud, tier_label = target.model, target.cloud, target.tier_label
        else:
            if (
                not isinstance(resolved_route, ResolvedModelRoute)
                or resolved_route._issuer is not self._route_issuer
                or resolved_route.provider_id != "ollama"
                or resolved_route.tier != request.tier
            ):
                raise InvalidInput("resolved model route was not issued for this request")
            model = resolved_route.model
            cloud = resolved_route.cloud
            tier_label = resolved_route.tier_label
            if (not isinstance(model, str) or not model.strip()
                    or not isinstance(tier_label, str) or not tier_label.strip()
                    or not isinstance(cloud, bool)):
                raise InvalidInput("resolved model route has invalid fields")
        logger.debug(f"OllamaGateway.generate: resolved model={model!r}, cloud={cloud}, tier_label={tier_label!r}")
        if tier_label == "cloud-disabled":
            raise Forbidden("cloud tiers are disabled on this runtime")
        if tier_label is None:
            raise InvalidInput("unknown model tier %r" % (request.tier,))
        if model is None:
            raise DependencyUnavailable(
                "the sonder:latest alias is not available; run setup_alias.py"
            )
        _enforce_local_endpoint(ollama_endpoint.normalize(), context)
        # The port-level consent gate: an explicitly cloud-classified tier
        # needs the caller's context to allow it — regardless of how the
        # request reached this lane (R: consent cannot be bypassed).
        if cloud and not context.cloud_allowed:
            raise Forbidden(
                "tier %r routes to a hosted model but this operation context "
                "does not allow cloud" % (request.tier,)
            )

        num_predict = options.get("num_predict", 1024)
        raw_effort = options.get("reasoning_effort")
        from ...domain.reasoning_effort import check_effort as _check_effort
        reasoning_effort = _check_effort(raw_effort) if raw_effort is not None else None
        think_supplied = "think" in options
        think = options.get("think")
        if think_supplied and not isinstance(think, bool):
            raise InvalidInput("model option think must be a boolean")
        if cloud and think_supplied:
            raise InvalidInput(
                "hosted-model thinking is controlled by provider policy"
            )
        if not think_supplied and not cloud and reasoning_effort is not None:
            think = reasoning_effort != "off"
        continuation_default = tier_label == "reasoning" and not cloud and think is not False
        reasoning_continuation = options.get(
            "reasoning_continuation", continuation_default,
        )
        if not isinstance(reasoning_continuation, bool):
            raise InvalidInput(
                "model option reasoning_continuation must be a boolean"
            )
        if cloud and reasoning_continuation:
            raise InvalidInput(
                "reasoning continuation is available only for local models"
            )
        if think is False and reasoning_continuation:
            raise InvalidInput(
                "reasoning continuation requires model thinking"
            )
        if reasoning_continuation:
            try:
                num_predict = reasoning_continuation_policy.strict_token_budget(
                    num_predict, field="num_predict",
                )
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
        else:
            num_predict = int(num_predict)
        total_supplied = "reasoning_total_tokens" in options
        reasoning_total_tokens = options.get("reasoning_total_tokens")
        if total_supplied and not reasoning_continuation:
            raise InvalidInput(
                "reasoning_total_tokens requires reasoning_continuation"
            )
        if total_supplied:
            try:
                reasoning_total_tokens = reasoning_continuation_policy.strict_token_budget(
                    reasoning_total_tokens, field="reasoning_total_tokens",
                )
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
        if reasoning_continuation:
            try:
                reasoning_total_tokens = reasoning_continuation_policy.total_token_budget(
                    chunk_tokens=num_predict,
                    total_tokens=reasoning_total_tokens,
                )
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
        temperature = check_temperature(options.get("temperature"))
        timeout = _check_liveness(context)
        effective_system = request.system
        if not effective_system and self._system_builder is not None:
            effective_system = self._system_builder(
                "", False, "", model=model, cloud=cloud
            )
        if not effective_system:
            logger.warning(
                f"no system prompt available for model={model!r}, "
                f"tier={tier_label!r}; inference will run without system context"
            )
        effective_timeout = max(1, math.ceil(timeout)) if timeout is not None else None
        # An explicit request option wins over the tier's configured window.
        num_ctx = int(options.get("num_ctx", self._tier_num_ctx(tier_label, cloud)))
        logger.debug(
            f"OllamaGateway.generate: building generate fn, model={model!r}, "
            f"temperature={options.get('temperature', 'auto')}, num_ctx={num_ctx}, "
            f"timeout={effective_timeout}"
        )
        generate_options = {}
        if think_supplied:
            generate_options["think"] = think
        schema = options.get("schema")
        if schema is not None:
            # Structured output: handed to Ollama as the decoder-side ``format``
            # constraint.  The caller still validates the reply it gets back.
            if not isinstance(schema, dict):
                raise InvalidInput("model option schema must be a JSON object")
            generate_options["schema"] = schema
        if reasoning_continuation:
            generate_options.update({
                "reasoning_continuation": True,
                "reasoning_total_tokens": reasoning_total_tokens,
            })
        gen = self._generate_factory(
            model,
            effective_system,
            # No temperature set: send none, so the model preset applies.
            temperature,
            num_predict,
            num_ctx,
            cloud=cloud,
            # Keep a positive sub-second deadline bounded.  ``int(0.5)`` used
            # to become zero and the legacy transport interpreted zero as no
            # timeout at all.
            timeout=effective_timeout,
            cancel_check=(
                (lambda: context.cancellation.cancelled)
                if context.cancellation is not None else None
            ),
            # Packaged callers that run or apply output hold the ToolLaneGateway,
            # which judged this request before it got here.
            text_only=True,
            **generate_options,
        )
        started = time.monotonic()
        try:
            admission = (
                ollama_pool.local_agent_admission(timeout_seconds=context.remaining_seconds)
                if context.source == "worker" and not cloud else nullcontext()
            )
            with admission:
                text = gen(request.prompt, list(request.history) or None)
        except ModelCallError as exc:
            logger.debug(f"OllamaGateway.generate: ModelCallError kind={getattr(exc, 'kind', 'unknown')!r}")
            if getattr(exc, "transient", False):
                logger.warning(
                    f"transient model call failure for model={model!r}, "
                    f"kind={getattr(exc, 'kind', 'unknown')!r}: "
                    f"{getattr(exc, 'detail', str(exc))}"
                )
            logger.error(
                f"Ollama inference request failed, model={model!r}, "
                f"tier={tier_label!r}, kind={getattr(exc, 'kind', 'unknown')!r}, "
                f"transient={getattr(exc, 'transient', False)}",
                exc_info=True,
            )
            raise _map_model_error(exc) from exc
        # The transport cooperates with cancellation where possible, but the
        # token may flip between its final check and returning the response.
        # Never publish that raced response or account it as completed work.
        _check_liveness(context, phase="during model call")
        usage = getattr(gen, "last_usage", None)
        if usage is None:
            usage = {}
        if not isinstance(usage, dict):
            raise DependencyUnavailable("model provider returned an invalid usage object")
        response_meta = getattr(gen, "last_response_meta", None) or {}
        telemetry = from_ollama(response_meta)
        prompt_count = usage.get("tokens_in")
        if prompt_count is None:
            prompt_count = usage.get("prompt_eval_count")
        output_count = usage.get("tokens_out")
        if output_count is None:
            output_count = usage.get("eval_count")
        duration_ms = int((time.monotonic() - started) * 1000)
        response = ModelResponse(
            text=require_model_text(text),
            model=model,
            tier=tier_label,
            duration_ms=duration_ms,
            tokens_in=optional_token_count(prompt_count, "prompt token count"),
            tokens_out=optional_token_count(output_count, "completion token count"),
            telemetry=telemetry,
        )
        if duration_ms > 60_000:
            logger.warning(
                f"slow inference: model={model!r} took {duration_ms}ms "
                f"(>{60_000}ms threshold), tokens_out={response.tokens_out}"
            )
        logger.debug(
            f"OllamaGateway.generate: completed in {duration_ms}ms, "
            f"tokens_in={response.tokens_in}, tokens_out={response.tokens_out}"
        )
        default_registry().observe_inference("ollama", telemetry)
        return response

    def embed(
        self, texts: Sequence[str], context: OperationContext
    ) -> Sequence[Embedding]:
        logger.debug(f"OllamaGateway.embed: text_count={len(texts)}")
        provider = self._embedding_provider
        if provider is None:
            logger.warning(
                "no embedding provider injected into OllamaGateway, "
                "falling back to default sonder_runtime.adapters.embeddings module"
            )
            provider = importlib.import_module(
                "sonder_runtime.adapters.embeddings"
            )

        _enforce_local_endpoint(getattr(provider, "BASE", ollama_endpoint.normalize()), context)
        # The composition root may publish a typed lifecycle provider.  Keep
        # the legacy module-shaped provider path intact for compatibility, but
        # make the live model path consume the typed contract when present.
        if getattr(provider, "provider_id", None) and callable(getattr(provider, "health", None)):
            typed = provider.embed(
                EmbeddingRequest(tuple(texts), getattr(provider, "EMBED_MODEL", "")),
                context,
            )
            _check_liveness(context, phase="during embedding call")
            return tuple(item for result in (typed,) for item in result.embeddings)
        results = []
        for text in texts:
            _check_liveness(context)
            embed = getattr(provider, "embed", provider)
            vector = embed(text)
            _check_liveness(context, phase="during embedding call")
            results.append(
                Embedding(
                    vector=require_embedding_vector(vector),
                    model=getattr(provider, "EMBED_MODEL", "nomic-embed-text"),
                )
            )
        return results
