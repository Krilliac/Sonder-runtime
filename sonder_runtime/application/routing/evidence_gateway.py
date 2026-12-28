"""Production request admission without making missing evidence a chat outage."""
from __future__ import annotations

import logging
import time
from dataclasses import replace

from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.routing.model_names import tagged_ollama_model

from .identity_cache import IdentityObservationCache
from .identity_cache import IDENTITY_CACHE_TTL_SECONDS as IDENTITY_CACHE_TTL_SECONDS
from .request_capabilities import (
    CAPABILITY_ROUTING_MODES,
    check_request_evidence,
    request_requirements,
)

logger = logging.getLogger(__name__)


class CapabilityEvidenceGateway:
    """Keep legacy text/embedding transport and gate explicit protocol features.

    Host identity comes from an adapter, never from a model claim or saved file.
    The resolved route is pinned for dispatch. Strict mode rechecks the cached
    identity after dispatch; changes are observable at TTL expiry or an evidence
    refresh, not necessarily during every generation. The physical Ollama pool
    separately checks the selected worker.
    """

    def __init__(self, gateway, evidence, identity_for, *, mode="advisory",
                 identity_key_for=None, clock=time.monotonic, outcome_observer=None):
        if mode not in CAPABILITY_ROUTING_MODES:
            raise ValueError("capability routing must be advisory, strict or off")
        self._gateway = gateway
        self._evidence = evidence
        self._identity_for = identity_for
        self._mode = mode
        self._identity_key_for = identity_key_for
        self._clock = clock
        self._outcome_observer = outcome_observer
        self._identity_cache = IdentityObservationCache(clock=clock)

    def set_route_telemetry_emitter(self, emitter) -> None:
        """Install or clear the bounded content-free ``route.outcome`` observer (Wave-10 #11)."""
        self._outcome_observer = emitter

    def _emit_outcome(self, route, reason: str, *, verified: bool, tokens_used: int, wall_s: float) -> None:
        observer = self._outcome_observer
        if observer is None:
            return
        try:
            from sonder_runtime.domain.agents.roles import AgentRole, BudgetLimit
            from sonder_runtime.domain.routing.capability_profiles import CapabilityProfile

            from .capability_router import RouteDecision

            decision = RouteDecision(
                role=AgentRole.EDITOR,
                model=str(route.model),
                profile=CapabilityProfile(
                    model=str(route.model),
                    capabilities=frozenset(),
                    backend=str(getattr(route, "provider_id", "local")),
                ),
                budget=BudgetLimit(),
                escalated=False,
                reason=str(reason or "")[:64],
                escalation_count=0,
                can_escalate=False,
            )
            outcome = decision.attribute_outcome(
                verifier_passed=verified,
                tokens_used=max(0, int(tokens_used)),
                wall_seconds=max(0.0, float(wall_s)),
            )
            observer(
                {
                    "event": "route.outcome",
                    "model": outcome.model,
                    "prior_model": outcome.prior_model,
                    "trigger": outcome.trigger,
                    "verifier_passed": outcome.verifier_passed,
                    "helped": outcome.helped,
                    "total_tokens": outcome.total_tokens,
                    "total_wall_seconds": outcome.total_wall_seconds,
                    "within_budget": outcome.within_budget,
                }
            )
        except Exception:  # noqa: BLE001
            pass

    @property
    def capabilities(self):
        return getattr(self._gateway, "capabilities", frozenset())

    def resolve_route(self, request, context):
        return self._gateway.resolve_route(request, context)

    def generate(self, request, context):
        if self._mode == "off":
            return self._gateway.generate(request, context)
        payload = dict(request.options)
        payload["messages"] = [*request.history, {"role": "user", "content": request.prompt}]
        payload["system"] = request.system
        required = request_requirements(payload)
        if not required:
            return self._gateway.generate(request, context)
        resolver = getattr(self._gateway, "resolve_route", None)
        if not callable(resolver):
            if self._mode == "strict":
                raise DependencyUnavailable("capability route refused: backend_identity_missing")
            logger.info("capability route unverified: backend_identity_missing")
            return self._gateway.generate(request, context)
        route = resolver(request, context)
        identity = None
        if self._mode == "strict" or (
            self._evidence is not None
            and self._evidence.has_fresh_failure(route.provider_id, route.model, required)
        ):
            identity = self._observe_identity(route, payload)
        allowed, reason = check_request_evidence(
            self._evidence, route.model, required,
            backend=route.provider_id, identity=identity, mode=self._mode,
        )
        if not allowed:
            if self._mode == "strict":
                raise DependencyUnavailable(f"capability route refused: {reason}")
            # This gateway has one resolved model route. The physical pool can
            # still select an alternative worker without changing that route.
            logger.warning("capability fallback_used: retaining configured route; %s", reason)
        else:
            logger.info("capability route: %s", reason)
        t0 = self._clock()
        response = self._gateway.generate(replace(request, _resolved_route=route), context)
        wall_s = max(0.0, self._clock() - t0)
        if self._mode == "strict":
            current_identity = self._observe_identity(route, payload)
            if current_identity != identity:
                raise DependencyUnavailable("backend identity changed during model dispatch")
        actual_model, expected_model = response.model, route.model
        if route.provider_id == "ollama":
            actual_model = tagged_ollama_model(actual_model)
            expected_model = tagged_ollama_model(expected_model)
        models_match = actual_model == expected_model
        tok_total = max(0, int(getattr(response, "tokens_in", 0) or 0)) + max(
            0, int(getattr(response, "tokens_out", 0) or 0)
        )
        self._emit_outcome(
            route,
            reason,
            verified=bool(allowed and models_match),
            tokens_used=tok_total,
            wall_s=wall_s,
        )
        if not models_match:
            if self._mode == "strict":
                raise DependencyUnavailable("backend answered with a different model")
            logger.warning("backend answered with a different model; retaining advisory response")
        return response

    def _observe_identity(self, route, payload):
        try:
            if self._identity_key_for is not None:
                key = self._identity_key_for(route, payload)
            else:
                # Injected gateways without adapter configuration still isolate
                # providers/models and explicitly requested context windows.
                options = payload.get("options") or {}
                key = (route.provider_id, route.model, getattr(route, "origin", None),
                       getattr(route, "cloud", False), options.get("num_ctx", payload.get("num_ctx")))
            return self._identity_cache.observe(
                key, lambda: self._identity_for(route, payload), evidence=self._evidence,
            )
        except (AttributeError, TypeError, ValueError, OSError, RuntimeError):
            return None

    def embed(self, texts, context):
        # Embeddings are not certified by this chat protocol battery. Preserve
        # the established embedding path; explicit strict role routing retains
        # its separate EMBEDDING requirement.
        return self._gateway.embed(texts, context)
