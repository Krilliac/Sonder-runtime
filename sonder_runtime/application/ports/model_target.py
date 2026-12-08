"""Root-free model target and system-composition ports.

The legacy composition root historically supplied tier resolution, system
prompt composition, and generator construction through ``server`` helpers.
These contracts keep those decisions at the application boundary so model
adapters can be tested and assembled with provider-owned dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping, Protocol


@dataclass(frozen=True)
class ModelTarget:
    """One resolved model target returned by an application policy owner."""

    model: str | None
    cloud: bool
    tier_label: str | None
    augment_system: bool = True
    # Provider-resolved prompt identity.  These remain optional because older
    # bootstrap providers cannot prove their tokenizer or chat template.
    provider_id: str | None = None
    tokenizer: str | None = None
    template: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedModelRoute:
    """In-process route capability issued by the selected model gateway."""

    provider_id: str
    model: str
    tier: str
    tier_label: str
    cloud: bool
    tokenizer: str
    template: str
    _issuer: object = field(repr=False, compare=False)
    dispatch_provider: str = ""
    _dispatch_issuer: object | None = field(default=None, repr=False, compare=False)


class ModelTargetResolver(Protocol):
    """Resolve a user-facing tier without importing a composition root."""

    def __call__(self, tier: str, strict: bool | None = None) -> ModelTarget: ...


def target_resolver_without_identity(resolver):
    """Return the resolver variant that skips prompt-identity probing.

    Only the identity-aware route path (``resolve_route``) reads a target's
    tokenizer/template. Plain generation and tool-lane checks read only the
    model and tier label, so they use the variant a resolver publishes as
    ``without_identity`` and fall back to the resolver itself.
    """
    return getattr(resolver, "without_identity", resolver)


class ModelSystemBuilder(Protocol):
    """Compose request-scoped system text for an already resolved target."""

    def __call__(
        self,
        system: str,
        trace: bool,
        persona: str,
        *,
        model: str = "",
        cloud: bool = False,
    ) -> str: ...


class ModelGenerateFactory(Protocol):
    """Build a provider-owned prompt/history callable for one target."""

    def __call__(
        self,
        model: str,
        system: str,
        temperature: float,
        num_predict: int,
        num_ctx: int,
        *,
        cloud: bool = False,
        timeout: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
        think: bool | None = None,
        reasoning_continuation: bool = False,
        reasoning_total_tokens: int | None = None,
        schema: dict | None = None,
    ): ...


__all__ = [
    "ModelGenerateFactory",
    "ModelSystemBuilder",
    "ModelTarget",
    "ResolvedModelRoute",
    "ModelTargetResolver",
]
