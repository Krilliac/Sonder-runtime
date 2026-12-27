"""The model gateway handed to lanes that call tools or apply model output.

The packaged ``ModelGateway`` serves text callers (chat, A2A, offloads,
replay) and tool or apply callers (interactive agent lanes, conversational
subagents, ``build_fix`` candidates) alike, and cannot tell them apart.  The
composition root therefore gives the tool and apply callers this wrapper:
before every request reaches the shared gateway it asks
``tool_lane_guard.gateway_refusal`` and raises ``Forbidden`` with the plain
refusal text when the request would be answered by a model on the tool-lane
deny list, or by a non-Ollama provider whose served model cannot be
determined, and after a non-Ollama reply it judges the model the reply
reports (``tool_lane_guard.reply_refusal``).  Text callers keep a gateway
whose target resolver answers a named blocked model as chat; ChatService
holds it through ``ServedTierGateway``, so a tier its provider serves with a
blocked model does not answer there either (a blocked model never serves a
tier).

Ownership: each wrapper holds references to the shared gateway (and the
target resolver) and the provider bindings; it owns none of them and keeps
no other state, so it is safe to share across threads exactly as the gateway
is.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from sonder_runtime.adapters.tool_lane_guard import (
    gateway_refusal,
    reply_refusal,
    tier_serving_refusal,
)
from sonder_runtime.application.context import OperationContext
from sonder_runtime.application.ports.model_target import target_resolver_without_identity
from sonder_runtime.application.ports.code_infill import CodeInfillRequest, CodeInfillResponse
from sonder_runtime.application.ports.model_gateway import (
    Embedding,
    ModelGateway,
    ModelRequest,
    ModelResponse,
)
from sonder_runtime.domain.common.errors import Forbidden


class ToolLaneGateway:
    """A ``ModelGateway`` that refuses tool-lane-denied models before any call.

    Only ``generate``, ``resolve_route``, ``embed`` and ``infill`` are offered: any other
    generating entry point of the wrapped gateway is deliberately not
    reachable through this object.
    """

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        resolve_target: Callable[..., Any],
        bindings: Any,
    ) -> None:
        self._gateway = gateway
        without_identity: Callable[[Callable[..., Any]], Callable[..., Any]] = target_resolver_without_identity
        self._resolve_target = without_identity(resolve_target)
        self._bindings = bindings

    def _check(self, request: ModelRequest) -> None:
        explicit = (request.options or {}).get("model")
        refusal = gateway_refusal(
            request.tier, explicit, self._resolve_target, self._bindings,
        )
        if refusal:
            raise Forbidden(refusal)

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        self._check(request)
        response = self._gateway.generate(request, context)
        refusal = reply_refusal(
            request.tier, (request.options or {}).get("model"), self._bindings,
            getattr(response, "model", None), text_only=False,
        )
        if refusal:
            raise Forbidden(refusal)
        return response

    def resolve_route(self, request: ModelRequest, context: OperationContext) -> Any:
        """Refuse a blocked route at classification time; ``None`` when unresolvable."""
        self._check(request)
        resolve = getattr(self._gateway, "resolve_route", None)
        return resolve(request, context) if callable(resolve) else None

    def set_route_telemetry_emitter(self, emitter: Any) -> None:
        """Forward content-free ``route.outcome`` telemetry wiring to the wrapped gateway."""
        setter = getattr(self._gateway, "set_route_telemetry_emitter", None)
        if callable(setter):
            setter(emitter)

    def embed(self, texts: Sequence[str], context: OperationContext) -> Sequence[Embedding]:
        return self._gateway.embed(texts, context)

    def infill(self, request: CodeInfillRequest, context: OperationContext) -> CodeInfillResponse:
        """Fill-in-the-middle through the same checks as ``generate``.

        Infill returns code the caller inserts, so it is an apply lane.  The
        request's tier must be bound to Sonder Inference (never another
        provider, never a silent re-route); a deny-listed model refuses before
        the POST; the served model the reply reports is judged afterwards.
        """
        # Imported here: the inference package imports this module's siblings.
        from sonder_runtime.adapters.inference.code_infill_gateway import (
            find_sonder_inference_gateway,
        )
        from sonder_runtime.adapters.inference.sonder_inference_gateway import PROVIDER_ID
        from sonder_runtime.application.chat.provider_bridge import UnsupportedProviderFeature

        tier = str(request.tier or "").strip().lower()
        if tier != request.tier:
            request = replace(request, tier=tier)
        provider = str(
            self._bindings.tier_providers.get(tier)
            or self._bindings.default_generation_provider
            or ""
        )
        if provider != PROVIDER_ID:
            raise UnsupportedProviderFeature(
                "code infill needs the %r tier bound to sonder-inference, but it is bound to %r "
                "(set SONDER_%s_PROVIDER=sonder-inference); the code was not sent anywhere"
                % (tier, provider or "no provider", tier.upper())
            )
        refusal = gateway_refusal(tier, request.model, self._resolve_target, self._bindings)
        if refusal:
            raise Forbidden(refusal)
        gateway = find_sonder_inference_gateway(self._gateway)
        if gateway is None:
            raise UnsupportedProviderFeature(
                "code infill needs the sonder-inference provider; none is configured "
                "(set SONDER_MODEL_BACKEND=sonder-inference or SONDER_CODE_PROVIDER=sonder-inference)"
            )
        # Discovery returns the nested SI transport directly.
        from .fleet_admission import PressureGateway
        if isinstance(self._gateway, PressureGateway):
            self._gateway.admit(context)
        response = gateway.infill(request, context)
        refusal = reply_refusal(
            tier, request.model, self._bindings, getattr(response, "model", None),
            text_only=False,
        )
        if refusal:
            raise Forbidden(refusal)
        return response


class ServedTierGateway:
    """The text consumers' handle: a non-Ollama provider never serves a blocked model.

    Every request sent to a non-Ollama provider is judged by its configured
    model before sending and by its reported model after the reply, including
    a by-name request on a uniform provider. Ollama by-name requests and
    an undetermined served model answer as text. Every other
    attribute (``generate_strict_alias``, status reads) is the wrapped
    gateway's own.
    """

    def __init__(self, gateway: ModelGateway, *, bindings: Any) -> None:
        self._gateway = gateway
        self._bindings = bindings

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        explicit = (request.options or {}).get("model")
        refusal = tier_serving_refusal(request.tier, explicit, self._bindings)
        if refusal:
            raise Forbidden(refusal)
        response = self._gateway.generate(request, context)
        refusal = reply_refusal(
            request.tier, explicit, self._bindings, getattr(response, "model", None), text_only=True,
        )
        if refusal:
            raise Forbidden(refusal)
        return response

    def __getattr__(self, name: str) -> Any:
        # Only reached for attributes this wrapper does not define; its own
        # fields are never delegated (no recursion before ``__init__`` ran).
        if name in ("_gateway", "_bindings") or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._gateway, name)


__all__ = ["ServedTierGateway", "ToolLaneGateway"]
