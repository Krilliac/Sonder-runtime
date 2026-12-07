"""Host wiring for context-length routing on the legacy HTTP chat loop.

``server.py`` passes itself as ``host`` (live tier map, provider bindings,
runtime-policy cache, Ollama metadata cache), exactly as for the long-context
overflow (``overflow_route``), which calls into this module.  The decision
itself is ``application.routing.context_fit``.

Cost on the normal path: a turn whose estimated prompt is at or below
``context_fit.PROBE_FLOOR_TOKENS`` does no lookup at all.  Above it, a Sonder
Inference tier reads the TTL-cached ``/v1/models`` catalog (at most one bounded
GET per TTL per endpoint), and an Ollama tier reads the same ``/api/show``
metadata the turn's automatic window reads next (cached by ``server``).  A
Sonder Inference tier whose window the estimate is within 0.25x-2x of also makes
one bounded ``POST /v1/tokenize`` (2 s each for a health probe and the POST,
so about 4 s worst case, once per 30 s on failure; result cached by text hash) to replace
characters / 4 with the model's own count; any failure keeps the estimate.
``SONDER_SI_TOKENIZE=0`` turns that off.  Nothing here may fail a turn except the one deliberate refusal: a request
known not to fit any configured tier.

Thread affinity: none.  Every function reads the host's live state on the
calling thread; the only shared state is the gateway's profile cache
(``launch_profile_cache``), which is lock-protected.
"""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, cast

from ...application import context_budget as _context_budget
from ...application.routing import context_fit as _fit
from ...application.routing import long_context_overflow as _overflow
from ...application.routing import tier_escalation
from ...application.session.provider_attempts import report_route_overflow
from ...domain.inference_profiles import LaunchProfileCatalog
from ...domain.runtime_policy import rules as _rules
from ...platform import context_policy
from ...platform import tier_model_options
from ..model_transport import ModelCallError
from ..observability import activity_tracker
from ..provider_bindings import provider_bindings_from_env
import sonder_runtime.adapters.inference.launch_profile_cache as launch_profile_cache

# Tiers a too-long turn may be moved off.  ``sonder`` is the default local
# alias route; an exact model pin (any other label) is never rerouted.
logger = logging.getLogger(__name__)

_ELIGIBLE_REROUTE = frozenset(_rules.LOCAL_TIERS) | {"sonder"}
PROVIDER_OLLAMA = "ollama"
PROVIDER_INFERENCE = "sonder_inference"

# ``/v1/tokenize`` counts the raw text only.  The chat template adds role
# markers around every message (about 4 tokens each in ChatML-style
# templates) and primes the reply (about 3 tokens).  These are deliberately
# round figures: they keep the exact count from under-reading, not a model of
# any one template.
MESSAGE_OVERHEAD_TOKENS = 4
REPLY_PRIMING_TOKENS = 3
# The exact count is requested only when the estimate is between 0.25x and 2x
# of the start tier's window (the low edge also covers CJK text, which
# characters / 4 undercounts by up to about 3x).
REFINE_BAND = (0.25, 2.0)
# Opt-in switch for rendering a bounded token-accurate truncation preview via
# ``context_budget.preview_truncated_text`` (``/v1/detokenize``) when a Sonder
# Inference turn is rejected for exceeding all configured context windows.
# Off by default so existing routing behavior and wire traffic are unchanged.
ENV_TRUNCATION_PREVIEW = "SONDER_SI_TRUNCATION_PREVIEW"
_PREVIEW_ON_VALUES = frozenset({"1", "true", "yes", "on"})
MAX_TRUNCATION_PREVIEW_TOKENS = 64
# The preview tokenizes only this many leading characters (the head) of the prompt, never
# the whole (by definition oversized) turn: twice the preview's character budget.
_PREVIEW_INPUT_CHARS = MAX_TRUNCATION_PREVIEW_TOKENS * _context_budget.DEFAULT_CHARS_PER_TOKEN * 2


def truncation_preview_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True only when ``SONDER_SI_TRUNCATION_PREVIEW`` is explicitly enabled."""
    source = os.environ if env is None else env
    return str(source.get(ENV_TRUNCATION_PREVIEW, "") or "").strip().lower() in _PREVIEW_ON_VALUES


def _record_activity(kind: str, **fields: object) -> None:
    # ``record_event`` is an untyped legacy helper; it is looked up per call
    # (so a test patch is seen) and called through a declared signature.
    cast(Callable[..., object], activity_tracker.record_event)(kind, **fields)


def _native_max() -> int:
    return int(cast(Callable[[], int], context_policy.native_max)())


def _inference_catalog(env: Mapping[str, str] | None, *, allow_fetch: bool) -> tuple[str, LaunchProfileCatalog | None, Any]:
    """``(default model, catalog or None, settings)`` for the configured Inference."""
    from .sonder_inference_gateway import SonderInferenceGateway, config_from_env

    settings = config_from_env(env)
    if allow_fetch:
        catalog: LaunchProfileCatalog | None = SonderInferenceGateway(env=env).model_profiles()
    else:
        catalog = launch_profile_cache.cached_catalog(settings.base_url)
    return settings.model, catalog, settings


def _inference_window(
    tier: str, *, allow_fetch: bool, env: Mapping[str, str] | None = None,
) -> _fit.TierWindow:
    """The window of a Sonder Inference tier from its launch-profile metadata."""
    default_model, catalog, settings = _inference_catalog(env, allow_fetch=allow_fetch)
    model = str(settings.tier_models.get(tier, default_model))
    found = catalog.lookup(model) if catalog is not None else None
    if found is None or found.context_length is None:
        return _fit.TierWindow(tier, model, PROVIDER_INFERENCE, None)
    return _fit.TierWindow(
        tier, model, PROVIDER_INFERENCE, found.context_length, _fit.SOURCE_PROFILE,
    )


def _cached_model_context(host: Any, model: str) -> object:
    """``server``'s cached Ollama context length for ``model``; never probes."""
    key = str(model or "").strip().casefold()
    try:
        lock = getattr(host, "_MODEL_CONTEXT_CACHE_LOCK", None)
        if lock is not None:
            with lock:
                entry = host._MODEL_CONTEXT_CACHE.get(key)
        else:
            entry = host._MODEL_CONTEXT_CACHE.get(key)
    except Exception:
        return None
    return entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else None


def _ollama_window(host: Any, tier: str, model: str, *, pinned: bool = False) -> _fit.TierWindow:
    """An Ollama tier's window: its configured ``num_ctx``, else the model's context.

    Unpinned turns read the model's metadata through ``_model_context_metadata``,
    the same cached ``/api/show`` read the turn's automatic window makes next,
    so no new request is added.  A turn with a pinned window never sizes
    itself from metadata, so it reads only what is already cached.
    """
    configured = None if pinned else tier_model_options.tier_num_ctx(tier)
    if configured is not None:
        return _fit.TierWindow(tier, model, PROVIDER_OLLAMA, configured, _fit.SOURCE_TIER_OPTION)
    context_length: object = None
    if model and pinned:
        context_length = _cached_model_context(host, model)
    elif model:
        try:
            context_length, _parameters = host._model_context_metadata(model)
        except Exception:
            context_length = None
    if (
        not isinstance(context_length, int)
        or isinstance(context_length, bool)
        or context_length <= 0
    ):
        return _fit.TierWindow(tier, model, PROVIDER_OLLAMA, None)
    return _fit.TierWindow(tier, model, PROVIDER_OLLAMA, context_length, _fit.SOURCE_MODEL)


def tier_window(
    host: Any, tier: str, model: str, provider: str | None, *, pinned: bool = False,
) -> _fit.TierWindow:
    """The effective window of ``tier`` served by ``provider`` (None = local)."""
    if provider == PROVIDER_INFERENCE:
        configured = None if pinned else tier_model_options.tier_num_ctx(tier)
        if configured is not None:
            return _fit.TierWindow(
                tier, model, PROVIDER_INFERENCE, configured, _fit.SOURCE_TIER_OPTION,
            )
        inferred = _inference_window(tier, allow_fetch=True)
        if inferred.context_tokens is not None:
            return inferred
        fallback = _ollama_window(host, tier, model, pinned=pinned)
        if fallback.context_tokens is not None:
            return _fit.TierWindow(
                tier, model, PROVIDER_INFERENCE, fallback.context_tokens, fallback.source,
            )
        return inferred
    if provider is None or provider == PROVIDER_OLLAMA:
        return _ollama_window(host, tier, model, pinned=pinned)
    # Other providers (OpenAI-compatible peers) publish no window here.
    return _fit.TierWindow(tier, model, str(provider), None)


def _evidence_failure(target: _fit.TierWindow) -> str:
    """A reason when capability evidence says ``target`` fails long context.

    Mirrors ``production_tier_router``: only local Ollama models have
    evidence; routing mode ``off`` ignores it.  A store read error is no
    evidence.
    """
    if target.provider != PROVIDER_OLLAMA or not target.model:
        return ""
    try:
        import sonder_runtime.adapters.inference.capability_evidence as capability_evidence
        from ...domain.routing.backend_conformance import BackendCapability

        if capability_evidence.capability_routing_mode() == "off":
            return ""
        evidence = capability_evidence.load_production_evidence()
        if evidence.has_fresh_failure(
            PROVIDER_OLLAMA, target.model, frozenset({BackendCapability.LONG_CONTEXT}),
        ):
            return "recent long-context failure recorded for %s" % target.model
    except Exception:
        return ""
    return ""


_tokenize_gateway_lock = threading.Lock()
_tokenize_gateway_instance: Any = None


def _tokenize_gateway() -> Any:
    """The gateway the tokenize call goes through (the configured Inference).

    One shared instance, so its health cache is reused between turns.  It has
    its own no-op request admission: an advisory count must never spend a
    token of the host's model-request rate limit that the turn itself needs.
    """
    global _tokenize_gateway_instance
    with _tokenize_gateway_lock:
        if _tokenize_gateway_instance is None:
            from ..model_request_admission import HostModelRequestAdmission
            from .sonder_inference_gateway import SonderInferenceGateway

            _tokenize_gateway_instance = SonderInferenceGateway(
                request_admission=HostModelRequestAdmission(),
            )
        return _tokenize_gateway_instance


def _prompt_text(prompt: str, history: Any) -> tuple[str, int]:
    """``(text, message count)`` of the fields ``estimate_prompt_tokens`` reads."""
    parts: list[str] = []
    for message in history or ():
        if isinstance(message, Mapping):
            parts.append(_overflow._message_text(message.get("content")))
    parts.append(prompt)
    return "\n".join(parts), len(parts)


def _refined_estimate(
    estimated: int, window: _fit.TierWindow, tier: str, prompt: str, history: Any,
) -> tuple[int, bool]:
    """``(tokens, counted)``: the Sonder Inference tokenizer's count, else ``estimated``.

    Only a turn whose estimate is within ``REFINE_BAND`` of the window is
    refined: further away, characters / 4 cannot change the verdict.  The
    model is the one the tier's request names.  Any failure keeps the
    estimate (``si_tokenize.count_tokens`` never raises).
    """
    from .si_tokenize import count_tokens, enabled

    context_tokens = window.context_tokens
    if not context_tokens or not enabled():
        return estimated, False
    low, high = REFINE_BAND
    if not context_tokens * low <= estimated <= context_tokens * high:
        return estimated, False
    try:
        from .sonder_inference_gateway import config_from_env

        settings = config_from_env(None)
        model = str(settings.tier_models.get(tier, settings.model))
        text, messages = _prompt_text(prompt, history)
        exact = count_tokens(_tokenize_gateway(), model, text)
    except Exception:
        return estimated, False
    if exact is None:
        return estimated, False
    return exact + MESSAGE_OVERHEAD_TOKENS * messages + REPLY_PRIMING_TOKENS, True


def _build_truncation_preview(
    window: _fit.TierWindow,
    tier: str,
    prompt: str,
    history: Any,
    *,
    env: Mapping[str, str] | None = None,
) -> _context_budget.TruncationPreview | None:
    """Render an opt-in bounded truncation preview via ``context_budget`` + SI ``/v1/detokenize``.

    The preview shows the head of the prompt text (``preview_truncated_text``
    keeps the first tokens) and only the first ``_PREVIEW_INPUT_CHARS`` characters
    are sent to ``/v1/tokenize``.
    It follows ``SONDER_SI_TOKENIZE``: switched off, no SI call is made.
    """
    from .si_tokenize import enabled as tokenize_enabled

    context_tokens = window.context_tokens
    if not context_tokens or not truncation_preview_enabled(env) or not tokenize_enabled():
        return None
    try:
        from .sonder_inference_gateway import config_from_env

        settings = config_from_env(env)
        model = str(settings.tier_models.get(tier, settings.model))
        text, _messages = _prompt_text(prompt, history)
        text = text[:_PREVIEW_INPUT_CHARS]
        preview_budget = min(int(context_tokens), MAX_TRUNCATION_PREVIEW_TOKENS)
        return _context_budget.preview_truncated_text(
            text,
            preview_budget,
            gateway=_tokenize_gateway(),
            model=model,
        )
    except Exception as exc:  # noqa: BLE001 - optional preview must never fail routing
        logger.debug(
            "truncation preview unavailable (%s: %s)", type(exc).__name__, exc,
        )
        return None


def plan(
    host: Any, prompt: str, history: Any, escalation_plan: tier_escalation.Plan,
    *, pinned: bool = False,
) -> tuple[tier_escalation.Plan, _fit.FitDecision | None]:
    """``(plan, decision)`` for a turn; ``decision`` is ``None`` when it fits or is unknown."""
    try:
        estimated = _overflow.estimate_prompt_tokens(prompt, history)
        if estimated <= _fit.PROBE_FLOOR_TOKENS:
            return escalation_plan, None
        start = escalation_plan.start
        if start.cloud:
            return escalation_plan, None
        provider = host._bridge_provider_for_tier(start.tier, start.cloud)
        window = tier_window(
            host, str(start.tier or ""), str(start.model or ""), provider, pinned=pinned,
        )
        counted = False
        if provider == PROVIDER_INFERENCE:
            estimated, counted = _refined_estimate(
                estimated, window, str(start.tier or ""), prompt, history,
            )
        policy = host._RUNTIME_POLICY or host._refresh_runtime_policy(create=True)
        long_tier = str(_rules.effective_long_context_tier(policy, os.environ)["tier"])
        if str(start.tier or "").strip().lower() not in _ELIGIBLE_REROUTE:
            long_tier = ""

        def window_for(tier: str) -> _fit.TierWindow:
            model = str(host.TIERS.get(tier) or "")
            return tier_window(
                host, tier, model, host._bridge_provider_for_tier(tier, False), pinned=pinned,
            )

        decision = _fit.decide(
            estimated, window, long_context_tier=long_tier, window_for=window_for,
            evidence_failure=_evidence_failure,
        )
        if decision is not None and counted:
            decision = replace(decision, counted=True)
        if (
            decision is not None
            and decision.status == _fit.STATUS_REJECTED
            and provider == PROVIDER_INFERENCE
        ):
            preview = _build_truncation_preview(
                window, str(start.tier or ""), prompt, history,
            )
            if preview is not None and preview.text:
                decision = replace(
                    decision,
                    truncation_preview=preview.text,
                    truncation_preview_tokens=preview.kept_tokens,
                    truncation_preview_source=preview.source,
                )
    except Exception:
        return escalation_plan, None
    if decision is None or not decision.switched or decision.target is None:
        return escalation_plan, decision
    target = decision.target
    rung = tier_escalation.Rung(
        tier=target.tier, model=str(host.TIERS.get(target.tier) or target.model),
        cloud=False, augment=start.augment, route=_fit.ROUTE,
    )
    # One rung: stepping back to a tier that cannot hold the prompt would
    # truncate it silently, which is what this router exists to prevent.
    return replace(escalation_plan, rungs=(rung,)), decision


def is_context_fit(decision: object) -> bool:
    return isinstance(decision, _fit.FitDecision)


def tier_num_ctx(rung: Any, req_ctx: int | None, pinned_ctx: int | None) -> int | None:
    """An Ollama rung's configured per-tier window, unless the request pinned one.

    ``req_ctx`` is ``None`` for a non-Ollama rung and ``0`` for a cloud rung;
    both are returned unchanged.
    """
    if pinned_ctx is not None or not req_ctx or getattr(rung, "cloud", False):
        return req_ctx
    configured = tier_model_options.tier_num_ctx(getattr(rung, "tier", ""))
    return configured if configured is not None else req_ctx


def rung_started(
    rung: Any, decision: _fit.FitDecision, req_ctx: int | None, pinned_ctx: int | None,
) -> int | None:
    """Refuse a turn that fits nowhere; size a rerouted Ollama rung's window."""
    if decision.status == _fit.STATUS_REJECTED:
        if getattr(rung, "route", "") != _fit.ROUTE:
            raise ModelCallError("configuration", decision.error_text(), status=400)
        return req_ctx
    if getattr(rung, "route", "") != _fit.ROUTE:
        return req_ctx
    report_route_overflow(decision.telemetry())
    try:
        _record_activity("model_route", summary=decision.notice(), model=rung.model)
    except Exception:
        pass
    if pinned_ctx is not None or not req_ctx:
        # A pinned window is the caller's; a non-Ollama rung has none to size.
        return req_ctx
    target = decision.target
    ceiling = (target.context_tokens if target is not None else None) or _native_max()
    return _overflow.context_window(decision.estimated_tokens, req_ctx, ceiling=ceiling)


def finished(decision: _fit.FitDecision) -> _fit.FitDecision:
    """Record the decision for the receipt (``sonder_receipt.overflow``)."""
    _overflow.record(decision)
    return decision


def tier_context_lines(policy: object, env: Mapping[str, str] | None = None) -> list[str]:
    """Status lines: the long-context tier and each tier's effective context.

    Reads only configuration and caches (never a socket), because
    ``runtime_policy_status`` is graded read-only.
    """
    source = os.environ if env is None else env
    setting = _rules.effective_long_context_tier(policy, source)
    lines = ["context fit: long-context tier %s%s%s" % (
        setting["tier"] or "(unset: a request that does not fit its tier fails with an error)",
        " [from %s]" % setting["source"] if setting["source"] else "",
        " [ignored invalid %s]" % setting["error"] if setting["error"] else "",
    )]
    options, option_error = tier_model_options.configured(source)
    try:
        bindings = provider_bindings_from_env(source)
        providers = dict(bindings.tier_providers)
        default_provider = bindings.default_generation_provider
    except Exception:
        providers, default_provider = {}, PROVIDER_OLLAMA
    models = policy.get("local_models") if isinstance(policy, dict) else None
    models = models if isinstance(models, dict) else {}
    lines.append("tier context (effective, from cached metadata):")
    for tier in _rules.LOCAL_TIERS:
        provider = providers.get(tier, default_provider)
        if provider == PROVIDER_INFERENCE:
            try:
                default_model, catalog, settings = _inference_catalog(source, allow_fetch=False)
            except Exception as exc:
                lines.append("  %s: sonder_inference, unknown (%s)" % (tier, type(exc).__name__))
                continue
            model = str(settings.tier_models.get(tier, default_model))
            found = catalog.lookup(model) if catalog is not None else None
            caps = (
                "not reported" if found is None or found.capabilities is None
                else ", ".join(found.capabilities) or "none"
            )
            context = (
                "%d tokens (profile %s)" % (found.context_length, found.profile or model)
                if found is not None and found.context_length is not None
                else "unknown (no profile metadata cached; `sonder doctor` or provider status reads it)"
            )
            lines.append("  %s: sonder_inference %s, context %s, capabilities %s" % (
                tier, model, context, caps,
            ))
            continue
        model = str(models.get(tier) or "")
        if not model:
            lines.append("  %s: (unbound)" % tier)
            continue
        tier_opts = options.get(tier, {})
        context = (
            "%d tokens (tier num_ctx)" % tier_opts["num_ctx"] if "num_ctx" in tier_opts
            else "auto (sized per request from the model's metadata)"
        )
        lines.append("  %s: %s %s, context %s" % (tier, provider, model, context))
    if option_error:
        lines.append("  [ignored invalid %s]" % option_error)
    return lines


__all__ = [
    "ENV_TRUNCATION_PREVIEW",
    "MAX_TRUNCATION_PREVIEW_TOKENS",
    "PROVIDER_INFERENCE",
    "PROVIDER_OLLAMA",
    "finished",
    "is_context_fit",
    "plan",
    "rung_started",
    "tier_context_lines",
    "tier_num_ctx",
    "tier_window",
    "truncation_preview_enabled",
]
