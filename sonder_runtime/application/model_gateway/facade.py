"""Provider-neutral model route and health facade.

The transport gateway remains an implementation detail of the adapter layer.
This facade owns the application-facing health publication and role route
contract, while capability routing and escalation remain injectable policy
services.  A newly composed provider is deliberately UNKNOWN until an
adapter or bootstrap health check publishes evidence.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import threading
import time
import uuid

from ...domain.common.errors import DependencyUnavailable
from ...domain.routing.backend_conformance import (
    BackendCapability,
    BackendIdentity,
    EvidenceState,
)
from ..context import OperationContext
from ..ports.model_gateway import Embedding, ModelGateway, ModelRequest, ModelResponse
from ..routing.capability_router import (
    CapabilityRouter,
    RouteDecision,
    RouteOutcome,
    RoutingRequest,
)
from ..routing.request_capabilities import request_requirements
from .health_and_roles import (
    GatewayRoute,
    LogicalRole,
    ModelGatewayContract,
    ProviderHealth,
    RoleBinding,
)


class ModelGatewayFacade:
    """Application facade for provider health, role routes, and delegation.

    ``gateway`` is retained for compatibility with existing callers.  Calls
    through ``generate_for_role`` are health-gated; plain ``generate`` and
    ``embed`` preserve the existing typed transport port for services that
    already have their own route admission.
    """

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        providers: Mapping[str, object] | None = None,
        bindings: Mapping[LogicalRole, object] | None = None,
        health: Mapping[str, ProviderHealth] | None = None,
        capability_router: CapabilityRouter | None = None,
        recent_evidence=None,
        identity_for: Callable[[GatewayRoute], BackendIdentity | None] | None = None,
        evidence_clock: Callable[[], float] | None = None,
        route_telemetry_emitter: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        if (recent_evidence is None) != (identity_for is None):
            raise ValueError("host identity and recent evidence must be configured together")
        self._gateway = gateway
        provider_map = dict(providers or {"local": gateway})
        if recent_evidence is not None and (
            len(provider_map) != 1 or next(iter(provider_map.values())) is not gateway
        ):
            raise ValueError("identity-bound routing requires the same concrete provider")
        route_bindings = dict(bindings or {
            LogicalRole.DEFAULT: RoleBinding(LogicalRole.DEFAULT, "local", "runtime")
        })
        self._contract = ModelGatewayContract(
            provider_map,
            route_bindings,
            health=health,
        )
        self._capability_router = capability_router
        self._recent_evidence = recent_evidence
        self._identity_for = identity_for
        self._evidence_clock = evidence_clock
        self._route_telemetry_emitter = route_telemetry_emitter
        self._routed_decisions: dict[str, RouteDecision] = {}
        self._routed_decisions_lock = threading.Lock()

    @property
    def gateway(self) -> ModelGateway:
        # Once opted in, exposing the raw transport would bypass admission.
        return self if self._recent_evidence is not None else self._gateway

    def publish_health(self, snapshot: ProviderHealth) -> None:
        self._contract.publish_health(snapshot)

    def health(self, provider_id: str) -> ProviderHealth:
        return self._contract.health(provider_id)

    def health_snapshot(self) -> tuple[ProviderHealth, ...]:
        """Return all published snapshots in stable provider order."""
        return tuple(self._contract.health(provider_id) for provider_id in sorted(self._contract.providers))

    @property
    def route_health(self) -> tuple[ProviderHealth, ...]:
        """Compatibility spelling for health consumers at the route boundary."""
        return self.health_snapshot()

    def route(self, role: LogicalRole = LogicalRole.DEFAULT) -> GatewayRoute:
        return self._admit_route(role)[0]

    def _admit_route(self, role: LogicalRole) -> tuple[GatewayRoute, BackendIdentity | None]:
        route = self._contract.route(role)
        identity = None
        if self._recent_evidence is not None:
            requirements = {
                LogicalRole.DEFAULT: frozenset(),
                LogicalRole.EXPLORER: frozenset({BackendCapability.SUMMARIZATION}),
                LogicalRole.ARCHITECT: frozenset({BackendCapability.REASONING}),
                LogicalRole.EDITOR: frozenset({BackendCapability.CODING}),
                LogicalRole.VERIFIER: frozenset({BackendCapability.STRUCTURED}),
                LogicalRole.REVIEWER: frozenset({BackendCapability.CRITIC}),
                LogicalRole.INTEGRATOR: frozenset({
                    BackendCapability.TOOL_SEQUENTIAL, BackendCapability.TOOL_CONTINUATION,
                }),
            }[route.role]
            identity = self._identity_for(route)
            options = {} if self._evidence_clock is None else {"now": self._evidence_clock()}
            verdict = self._recent_evidence.assess(
                route.model, requirements, backend=route.provider_id,
                identity=identity,
                any_of=((frozenset({
                    BackendCapability.TOOL_NATIVE, BackendCapability.TOOL_FALLBACK,
                }),) if route.role is LogicalRole.INTEGRATOR else ()),
                **options,
            )
            if verdict.state is not EvidenceState.PASSED:
                raise DependencyUnavailable(
                    f"model route {route.role.value} refused: {verdict.reason_code}"
                )
        return route, identity

    def _require_current_identity(
        self, role: LogicalRole, route: GatewayRoute, identity: BackendIdentity | None,
    ) -> None:
        current, observed = self._admit_route(role)
        if (current.provider_id != route.provider_id or current.model != route.model
                or observed != identity):
            raise DependencyUnavailable("backend identity changed during model dispatch")

    def route_capabilities(
        self,
        request: RoutingRequest,
        *,
        turn_id: str | None = None,
    ) -> RouteDecision:
        if self._capability_router is None:
            raise DependencyUnavailable("capability routing is not configured")
        decision = self._capability_router.route(request)
        if turn_id is not None:
            with self._routed_decisions_lock:
                if turn_id not in self._routed_decisions and len(self._routed_decisions) >= 1024:
                    self._routed_decisions.pop(next(iter(self._routed_decisions)))
                self._routed_decisions[turn_id] = decision
        return decision

    def complete_routed_turn(
        self,
        turn_id: str,
        *,
        tokens_used: int,
        wall_seconds: float,
        verifier_passed: bool | None = None,
    ) -> RouteOutcome | None:
        """Attribute a retained routed turn's terminal outcome once (Wave-10 #11)."""
        with self._routed_decisions_lock:
            decision = self._routed_decisions.pop(turn_id, None)
        if decision is None:
            return None
        outcome = decision.attribute_outcome(
            verifier_passed=verifier_passed,
            tokens_used=tokens_used,
            wall_seconds=wall_seconds,
        )
        if self._route_telemetry_emitter is not None:
            try:
                self._route_telemetry_emitter(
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
        return outcome

    def execute_routed_turn(
        self,
        routing_request: RoutingRequest,
        model_request: ModelRequest,
        context: OperationContext,
        *,
        role: LogicalRole = LogicalRole.DEFAULT,
        turn_id: str | None = None,
        verifier_passed: bool | None = None,
    ) -> tuple[ModelResponse, RouteOutcome | None]:
        """Route via ``CapabilityRouter``, run the model call, and attribute terminal outcome."""
        tid = turn_id if turn_id is not None else f"rt-{uuid.uuid4().hex[:16]}"
        self.route_capabilities(routing_request, turn_id=tid)
        started = time.monotonic()
        try:
            response = self.generate_for_role(model_request, context, role=role)
        except Exception:
            self.complete_routed_turn(
                tid,
                tokens_used=0,
                wall_seconds=max(0.0, time.monotonic() - started),
                verifier_passed=False if verifier_passed is None else verifier_passed,
            )
            raise
        tokens = max(0, int(response.tokens_out or 0))
        outcome = self.complete_routed_turn(
            tid,
            tokens_used=tokens,
            wall_seconds=max(0.0, time.monotonic() - started),
            verifier_passed=verifier_passed,
        )
        return response, outcome

    def _require_request_route(
        self, request: ModelRequest, role: LogicalRole,
    ) -> tuple[GatewayRoute, BackendIdentity | None]:
        route, identity = self._admit_route(role)
        if (request.tier != route.model
                or request.options.get("model", route.model) != route.model):
            raise DependencyUnavailable("requested model differs from evidenced role route")
        required = request_requirements({
            **request.options, "system": request.system,
            "messages": [*request.history, {"role": "user", "content": request.prompt}],
        })
        if required:
            options = {} if self._evidence_clock is None else {"now": self._evidence_clock()}
            verdict = self._recent_evidence.assess(
                route.model, required, backend=route.provider_id, identity=identity, **options,
            )
            if verdict.state is not EvidenceState.PASSED:
                raise DependencyUnavailable(f"request capability route refused: {verdict.reason_code}")
        return route, identity

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        if self._recent_evidence is None:
            return self._gateway.generate(request, context)
        route, identity = self._require_request_route(request, LogicalRole.DEFAULT)
        self._require_current_identity(LogicalRole.DEFAULT, route, identity)
        response = self._gateway.generate(request, context)
        self._require_current_identity(LogicalRole.DEFAULT, route, identity)
        if response.model != route.model:
            raise DependencyUnavailable("backend answered with a different model")
        return response

    def set_route_telemetry_emitter(
        self, emitter: Callable[[dict[str, object]], object] | None
    ) -> None:
        """Install or clear the bounded content-free ``route.outcome`` emitter (Wave-10 #11)."""
        self._route_telemetry_emitter = emitter  # type: ignore[assignment]

    def generate_for_role(
        self,
        request: ModelRequest,
        context: OperationContext,
        *,
        role: LogicalRole = LogicalRole.DEFAULT,
        routing_request: RoutingRequest | None = None,
        route_decision: RouteDecision | None = None,
        turn_id: str | None = None,
        verifier_passed: bool | None = None,
    ) -> ModelResponse:
        active_decision = route_decision
        tid: str | None = None
        if active_decision is None and routing_request is not None and self._capability_router is not None:
            tid = turn_id if turn_id is not None else f"rt-{uuid.uuid4().hex[:16]}"
            active_decision = self.route_capabilities(routing_request, turn_id=tid)
        started = time.monotonic() if active_decision is not None else 0.0
        try:
            if self._recent_evidence is not None:
                route, identity = self._require_request_route(request, role)
                self._require_current_identity(role, route, identity)
                response = self._contract.generate(request, context, role=role)
                self._require_current_identity(role, route, identity)
                if response.model != route.model:
                    raise DependencyUnavailable("backend answered with a different model")
            else:
                response = self._contract.generate(request, context, role=role)
        except Exception:
            if active_decision is not None:
                eff_vp = False if verifier_passed is None else verifier_passed
                elapsed = max(0.0, time.monotonic() - started)
                if tid is not None:
                    self.complete_routed_turn(
                        tid, tokens_used=0, wall_seconds=elapsed, verifier_passed=eff_vp
                    )
                else:
                    self._emit_route_outcome_obj(
                        active_decision.attribute_outcome(
                            verifier_passed=eff_vp, tokens_used=0, wall_seconds=elapsed
                        )
                    )
            raise
        if active_decision is not None:
            tokens = max(0, int(response.tokens_out or 0))
            elapsed = max(0.0, time.monotonic() - started)
            if tid is not None:
                self.complete_routed_turn(
                    tid, tokens_used=tokens, wall_seconds=elapsed, verifier_passed=verifier_passed
                )
            else:
                self._emit_route_outcome_obj(
                    active_decision.attribute_outcome(
                        verifier_passed=verifier_passed, tokens_used=tokens, wall_seconds=elapsed
                    )
                )
        return response

    def _emit_route_outcome_obj(self, outcome: RouteOutcome) -> None:
        if self._route_telemetry_emitter is None:
            return
        try:
            self._route_telemetry_emitter(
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

    def embed(self, texts: Sequence[str], context: OperationContext) -> Sequence[Embedding]:
        if self._recent_evidence is None:
            return self._gateway.embed(texts, context)
        route, identity = self._admit_route(LogicalRole.DEFAULT)
        options = {} if self._evidence_clock is None else {"now": self._evidence_clock()}
        verdict = self._recent_evidence.assess(
            route.model, frozenset({BackendCapability.EMBEDDING}),
            backend=route.provider_id, identity=identity, **options,
        )
        if verdict.state is not EvidenceState.PASSED:
            raise DependencyUnavailable(f"embedding route refused: {verdict.reason_code}")
        self._require_current_identity(LogicalRole.DEFAULT, route, identity)
        result = self._gateway.embed(texts, context)
        self._require_current_identity(LogicalRole.DEFAULT, route, identity)
        if any(item.model != route.model for item in result):
            raise DependencyUnavailable("backend embedded with a different model")
        return result


__all__ = ["ModelGatewayFacade"]
