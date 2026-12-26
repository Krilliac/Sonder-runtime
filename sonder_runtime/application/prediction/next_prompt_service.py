"""Port-backed hybrid next-prompt prediction service.

Depends strictly on ``sonder_runtime.domain`` and stdlib so it preserves the
repository layer boundary (zero filesystem, env, or sqlite imports).
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from typing import Protocol

from sonder_runtime.domain.ctw_next_prompt import state_id
from sonder_runtime.domain.factored_ctw_planner import (
    ACTIONS as P4_ACTIONS,
    EXTENDED_ACTIONS,
    FRONTIERS,
    Frozen as P4Frozen,
    P4ConformalCtwPlanner,
    Signal,
    forecast_summary,
    infer_frontier_kind,
    signal_for,
)
from sonder_runtime.domain.p5_target_predictor import (
    TARGET_RANKER_BACKEND,
    P5TargetPredictor,
    is_safe_slot_target,
)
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
        factored_planner: P4ConformalCtwPlanner | None = None,
        p5_frozen: P4Frozen | None = None,
        p5_cutoffs: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0),
        max_p5_scopes: int = 32,
        allow_cross_project_prompts: bool = False,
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
        self._allow_cross_project_prompts = bool(allow_cross_project_prompts)
        self._factored_planner = (
            factored_planner if factored_planner is not None else P4ConformalCtwPlanner()
        )
        self._planner_context: tuple[Signal, ...] = ()
        self._p5_frozen = p5_frozen
        self._p5_cutoffs = tuple(p5_cutoffs)
        self._max_p5_scopes = max(1, min(64, int(max_p5_scopes)))
        # Strictly isolate P5 target rings per project scope (F06).
        self._p5_by_scope: OrderedDict[str, P5TargetPredictor] = OrderedDict()
        self._p5_context_by_scope: dict[str, tuple[Signal, ...]] = {}
        self._planner_lock = threading.RLock()

    def _get_p5_locked(self, scope_id: str) -> P5TargetPredictor:
        predictor = self._p5_by_scope.get(scope_id)
        if predictor is not None:
            self._p5_by_scope.move_to_end(scope_id)
            return predictor
        while len(self._p5_by_scope) >= self._max_p5_scopes:
            evicted_scope, _ = self._p5_by_scope.popitem(last=False)
            self._p5_context_by_scope.pop(evicted_scope, None)
        # POLICY BOUNDARY: allow_proactive_suggestion stays False permanently.
        # P4ConformalCtwPlanner remains the strict proactive prefetch gate.
        predictor = P5TargetPredictor(
            self._p5_frozen,
            self._p5_cutoffs,
            allow_proactive_suggestion=False,
        )
        self._p5_by_scope[scope_id] = predictor
        return predictor

    def _build_signal(
        self,
        safe_ctx: TurnContext,
        *,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
    ) -> Signal:
        frontier = (
            frontier_kind
            if isinstance(frontier_kind, str) and frontier_kind in FRONTIERS
            else infer_frontier_kind(ready_nodes, safe_ctx.last_prompt, safe_ctx.last_tool)
        )
        last_state: int | None = (
            state_id(safe_ctx)
            if (safe_ctx.last_prompt or safe_ctx.last_tool)
            else None
        )
        sig = signal_for(frontier, ci_action, last_state, retry_used=retry_used)
        if sig is None:
            sig = signal_for(frontier, None, last_state, retry_used=retry_used)
        assert sig is not None  # frontier is guaranteed in FRONTIERS and ci_action=None maps to green
        return sig

    @staticmethod
    def _compose_context(
        sig: Signal,
        history: Sequence[Signal],
        stored: tuple[Signal, ...],
    ) -> tuple[Signal, ...]:
        if history:
            bounded_hist = tuple(history[-4:])
            if sig.last_state is None or any(item.last_state is None for item in bounded_hist[1:]):
                return (sig,)
            return (*bounded_hist, sig)
        if stored and sig.last_state is not None:
            return (*stored[-4:], sig)
        return (sig,)

    def _validate_target_slot(self, target: str) -> bool:
        return is_safe_slot_target(target) and self._passes_redactor(target)

    @property
    def factored_planner(self) -> P4ConformalCtwPlanner:
        return self._factored_planner

    def rank_target_slots(
        self,
        ctx: TurnContext,
        *,
        action: str | None = None,
        limit: int = 5,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
        history: Sequence[Signal] = (),
    ) -> tuple[dict[str, object], ...]:
        """Return passive P5 ranked target-slot candidates strictly for ``ctx``'s scope."""
        scope_id = ctx.resolved_scope_id()
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        sig = self._build_signal(
            safe_ctx,
            frontier_kind=frontier_kind,
            ready_nodes=ready_nodes,
            ci_action=ci_action,
            retry_used=retry_used,
        )
        with self._planner_lock:
            predictor = self._p5_by_scope.get(scope_id)
            if predictor is None or predictor.turns == 0:
                return ()
            self._p5_by_scope.move_to_end(scope_id)
            context = self._compose_context(
                sig,
                history,
                self._p5_context_by_scope.get(scope_id, ()),
            )
            return predictor.rank_targets(context, action=action, limit=limit)

    def observe_target(
        self,
        ctx: TurnContext,
        action: str,
        target: str,
        *,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
    ) -> bool:
        """Record a validated ``(action, target_slot)`` observation isolated per scope."""
        if type(action) is not str or action not in P4_ACTIONS:
            return False
        if not self._validate_target_slot(target):
            return False
        scope_id = ctx.resolved_scope_id()
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        sig = self._build_signal(
            safe_ctx,
            frontier_kind=frontier_kind,
            ready_nodes=ready_nodes,
            ci_action=ci_action,
            retry_used=retry_used,
        )
        with self._planner_lock:
            predictor = self._get_p5_locked(scope_id)
            stored = self._p5_context_by_scope.get(scope_id, ())
            context = self._compose_context(sig, (), stored)
            try:
                predictor.observe(context, action, target)
            except ValueError:
                return False
            self._p5_context_by_scope[scope_id] = context
        return True

    def p5_snapshot(self, scope_id: str) -> bytes | None:
        """Export bounded SHA-256-checked P5 binary snapshot (<= 46,959 B) for one scope."""
        with self._planner_lock:
            predictor = self._p5_by_scope.get(scope_id)
            if predictor is None:
                return None
            return predictor.dumps()

    def restore_p5_snapshot(self, scope_id: str, raw: bytes) -> bool:
        """Restore a validated P5 binary snapshot into one isolated project scope."""
        if not isinstance(scope_id, str):
            return False
        eff_scope = scope_id.strip()
        if eff_scope and (len(eff_scope) != 16 or any(ch not in "0123456789abcdef" for ch in eff_scope)):
            return False
        try:
            predictor = P5TargetPredictor.loads(raw)
        except ValueError:
            return False
        # Always enforce passive policy boundary after deserialization.
        predictor._allow_proactive_suggestion = False
        with self._planner_lock:
            while len(self._p5_by_scope) >= self._max_p5_scopes and eff_scope not in self._p5_by_scope:
                evicted_scope, _ = self._p5_by_scope.popitem(last=False)
                self._p5_context_by_scope.pop(evicted_scope, None)
            self._p5_by_scope[eff_scope] = predictor
            self._p5_by_scope.move_to_end(eff_scope)
            self._p5_context_by_scope.pop(eff_scope, None)
        return True

    def forecast_action(
        self,
        ctx: TurnContext,
        *,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
        history: Sequence[Signal] = (),
    ) -> dict[str, object]:
        """Return read-only P4 Conformal CTW forecast plus passive P5 target-slot candidates."""
        scope_id = ctx.resolved_scope_id()
        safe_ctx = TurnContext(
            last_prompt=ctx.last_prompt if self._passes_redactor(ctx.last_prompt) else "",
            last_tool=ctx.last_tool,
            outcome=ctx.normalized_outcome(),
            workspace_hint="",
            scope_id=scope_id,
        )
        sig = self._build_signal(
            safe_ctx,
            frontier_kind=frontier_kind,
            ready_nodes=ready_nodes,
            ci_action=ci_action,
            retry_used=retry_used,
        )
        with self._planner_lock:
            context = self._compose_context(sig, history, self._planner_context)
            plan = self._factored_planner.predict(context)
            cold = self._factored_planner.is_cold
            p5_candidates: tuple[dict[str, object], ...] = ()
            predictor = self._p5_by_scope.get(scope_id)
            if predictor is not None and predictor.turns > 0:
                self._p5_by_scope.move_to_end(scope_id)
                p5_context = self._compose_context(
                    sig,
                    history,
                    self._p5_context_by_scope.get(scope_id, ()),
                )
                p5_candidates = predictor.rank_targets(p5_context, limit=5)
        summary = forecast_summary(plan, signal=sig, cold=cold)
        # POLICY BOUNDARY: prefetch_hint stays strictly from P4ConformalCtwPlanner.
        summary["target_ranker_backend"] = TARGET_RANKER_BACKEND
        summary["target_slot_candidates"] = list(p5_candidates)
        return summary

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
                    allow_cross_project_prompts=self._allow_cross_project_prompts,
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
                    allow_cross_project_prompts=self._allow_cross_project_prompts,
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
                allow_cross_project_prompts=self._allow_cross_project_prompts,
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
            allow_cross_project_prompts=self._allow_cross_project_prompts,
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
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
        observed_action: str | None = None,
        observed_target: str | None = None,
    ) -> bool:
        """Record a sanitized follow-up transition; refuses secret-bearing prompts."""
        if self._store is None:
            return False
        secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
        if not self._passes_redactor(next_prompt):
            return False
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
            if isinstance(observed_action, str) and observed_action in EXTENDED_ACTIONS:
                frontier = (
                    frontier_kind
                    if isinstance(frontier_kind, str) and frontier_kind in FRONTIERS
                    else infer_frontier_kind(ready_nodes, safe_prev.last_prompt, safe_prev.last_tool)
                )
                prev_state: int | None = (
                    state_id(safe_prev)
                    if (safe_prev.last_prompt or safe_prev.last_tool)
                    else None
                )
                sig = signal_for(frontier, ci_action, prev_state, retry_used=retry_used)
                if sig is not None:
                    with self._planner_lock:
                        if not self._planner_context or sig.last_state is None:
                            ctx_seq: tuple[Signal, ...] = (sig,)
                        else:
                            ctx_seq = (*self._planner_context[-4:], sig)
                        self._factored_planner.observe(ctx_seq, observed_action)
                        self._planner_context = ctx_seq
                if isinstance(observed_target, str) and observed_action in P4_ACTIONS:
                    self.observe_target(
                        safe_prev,
                        observed_action,
                        observed_target,
                        frontier_kind=frontier_kind,
                        ready_nodes=ready_nodes,
                        ci_action=ci_action,
                        retry_used=retry_used,
                    )
        return recorded


__all__ = ["NextPromptService", "NextPromptStore"]
