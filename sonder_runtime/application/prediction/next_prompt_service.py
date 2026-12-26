"""Port-backed hybrid next-prompt prediction service.

Depends strictly on ``sonder_runtime.domain`` and stdlib so it preserves the
repository layer boundary (zero filesystem, env, or sqlite imports).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol

from sonder_runtime.domain.next_prompt import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    MarkovTransitionModel,
    PromptPrediction,
    TurnContext,
    has_credential_assignment,
    merge_and_dedupe,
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
    ) -> None:
        self._store = store
        self._redactor = redactor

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
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
        )
        deterministic = predict_deterministic(safe_ctx, secret_values=secrets)
        learned: tuple[PromptPrediction, ...] = ()
        if self._store is not None:
            model = self._store.load()
            learned = model.score_candidates(safe_ctx, limit=cap, secret_values=secrets)
        merged = merge_and_dedupe(deterministic, learned, top_k=MAX_TOP_K, secret_values=secrets)
        filtered = tuple(
            pred
            for pred in merged
            if sanitize_prompt_candidate(pred.prompt, secret_values=secrets)
            and self._passes_redactor(pred.prompt)
        )
        return filtered[:cap]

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
        safe_prev = TurnContext(
            last_prompt=prev_ctx.last_prompt if self._passes_redactor(prev_ctx.last_prompt) else "",
            last_tool=prev_ctx.last_tool,
            outcome=prev_ctx.normalized_outcome(),
        )
        model = self._store.load()
        recorded = model.observe(safe_prev, safe_prompt, secret_values=secrets)
        if recorded:
            self._store.save(model)
        return recorded


__all__ = ["NextPromptService", "NextPromptStore"]
