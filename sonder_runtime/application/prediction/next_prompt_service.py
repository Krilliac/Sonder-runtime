"""Port-backed hybrid next-prompt prediction service.

Depends strictly on ``sonder_runtime.domain`` and stdlib so it preserves the
repository layer boundary (zero filesystem, env, or sqlite imports).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol

from sonder_runtime.domain.next_prompt import (
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_PROJECT_BOOST,
    DEFAULT_TOP_K,
    MAX_TOP_K,
    MarkovTransitionModel,
    PromptPrediction,
    TurnContext,
    has_credential_assignment,
    merge_and_dedupe,
    normalize_half_life_days,
    normalize_project_boost,
    predict_chain_next,
    predict_deterministic,
    sanitize_prompt_candidate,
    sanitize_transition_prompt,
)
from sonder_runtime.domain.security.redaction import REDACTED


class NextPromptStore(Protocol):
    """Persistence port for the bounded transition model."""

    def load(self) -> MarkovTransitionModel: ...

    def save(self, model: MarkovTransitionModel) -> None: ...


class NextPromptService:
    """Combines deterministic stage rules with a bounded learned Markov scorer."""

    def __init__(
        self,
        store: NextPromptStore | None = None,
        *,
        redactor: Callable[[str], str] | None = None,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        project_boost: float = DEFAULT_PROJECT_BOOST,
        ctw_project_boost: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._store = store
        self._redactor = redactor
        self._half_life_days = normalize_half_life_days(half_life_days)
        self._project_boost = normalize_project_boost(project_boost)
        self._ctw_project_boost: float | None = (
            normalize_project_boost(ctw_project_boost)
            if ctw_project_boost is not None
            else None
        )
        self._clock = clock

    def _now(self) -> float | None:
        return self._clock() if self._clock is not None else None

    def _passes_redactor(self, text: str) -> bool:
        if not text or REDACTED in text or has_credential_assignment(text):
            return False
        if self._redactor is None:
            return True
        scrubbed = self._redactor(text)
        return scrubbed == text and REDACTED not in scrubbed

    def predict(
        self,
        ctx: TurnContext,
        *,
        top_k: int = DEFAULT_TOP_K,
        secret_values: Iterable[str] = (),
    ) -> tuple[PromptPrediction, ...]:
        """Return up to ``top_k`` ranked, redacted next-prompt predictions (read-only)."""
        cap = max(1, min(MAX_TOP_K, int(top_k)))
        secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
        scope_id = ctx.resolved_scope_id()
        now_ts = self._now()
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        deterministic = predict_deterministic(safe_ctx, secret_values=secrets)
        model: MarkovTransitionModel | None = None
        learned: list[PromptPrediction] = []
        if self._store is not None:
            model = self._store.load()
            learned.extend(
                model.score_candidates(
                    safe_ctx,
                    limit=cap,
                    secret_values=secrets,
                    now_ts=now_ts,
                    half_life_days=self._half_life_days,
                    scope_id=scope_id,
                    project_boost=self._project_boost,
                )
            )
            learned.extend(
                model.score_ctw_candidates(
                    safe_ctx,
                    limit=cap,
                    secret_values=secrets,
                    now_ts=now_ts,
                    half_life_days=self._half_life_days,
                    scope_id=scope_id,
                    project_boost=(
                        self._ctw_project_boost
                        if self._ctw_project_boost is not None
                        else model.ctw.boost
                    ),
                    redactor=self._redactor,
                )
            )
        merged = merge_and_dedupe(deterministic, learned, top_k=MAX_TOP_K, secret_values=secrets)
        filtered = [
            pred
            for pred in merged
            if sanitize_prompt_candidate(pred.prompt, secret_values=secrets)
            and self._passes_redactor(pred.prompt)
        ][:cap]
        if filtered:
            top = filtered[0]
            preview = predict_chain_next(
                top,
                model,
                secret_values=secrets,
                now_ts=now_ts,
                half_life_days=self._half_life_days,
                scope_id=scope_id,
                project_boost=self._project_boost,
            )
            if preview and (
                not sanitize_prompt_candidate(preview, secret_values=secrets)
                or not self._passes_redactor(preview)
            ):
                preview = None
            if preview is not None:
                filtered[0] = PromptPrediction(
                    prompt=top.prompt,
                    reason=top.reason,
                    confidence=top.confidence,
                    source=top.source,
                    intent=top.intent,
                    slots=top.slots,
                    first_slot_span=top.first_slot_span,
                    next_step_preview=preview,
                )
        return tuple(filtered)

    def composer_suggestions(
        self,
        ctx: TurnContext,
        *,
        secret_values: Iterable[str] = (),
    ) -> tuple[str, ...]:
        """Return optional calibrated CTW footer suggestions (bypasses rule merge)."""
        if self._store is None:
            return ()
        secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
        scope_id = ctx.resolved_scope_id()
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        model = self._store.load()
        raw = model.ctw.composer_suggestions(
            safe_ctx,
            secret_values=secrets,
            now_ts=self._now(),
        )
        return tuple(
            text
            for text in raw
            if sanitize_prompt_candidate(text, secret_values=secrets)
            and self._passes_redactor(text)
        )

    def observe_turn(
        self,
        prev_ctx: TurnContext,
        next_prompt: str,
        *,
        secret_values: Iterable[str] = (),
    ) -> bool:
        """Record a sanitized follow-up transition; refuses secret-bearing prompts."""
        if self._store is None:
            return False
        secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
        safe_prompt = sanitize_transition_prompt(next_prompt, secret_values=secrets)
        if not safe_prompt or not self._passes_redactor(safe_prompt):
            return False
        scope_id = prev_ctx.resolved_scope_id()
        safe_prev = TurnContext(
            last_prompt=prev_ctx.last_prompt if self._passes_redactor(prev_ctx.last_prompt) else "",
            last_tool=prev_ctx.last_tool,
            outcome=prev_ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        model = self._store.load()
        recorded = model.observe(
            safe_prev,
            safe_prompt,
            secret_values=secrets,
            now_ts=self._now(),
            scope_id=scope_id,
        )
        if recorded:
            self._store.save(model)
        return recorded


__all__ = ["NextPromptService", "NextPromptStore"]
