"""Port-backed hybrid next-prompt prediction service.

Depends strictly on ``sonder_runtime.domain`` and stdlib so it preserves the
repository layer boundary (zero filesystem, env, or sqlite imports).
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, ContextManager, Protocol, TypeVar, cast, overload

_T = TypeVar("_T")

from sonder_runtime.application.ports.speculative_turn_prepacker import PackScope
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    NextPromptKvPrefixHook,
)
from sonder_runtime.domain.ctw_next_prompt import WorkflowPredictor, state_id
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
from sonder_runtime.domain.p5_2_workspace_predictor import (
    CAPACITY,
    EMPTY,
    TARGET_RANKER_BACKEND,
    P5TargetPredictor,
    WorkspaceSignal,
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
    classify_intent,
    has_credential_assignment,
    merge_and_dedupe,
    normalize_half_life_days,
    normalize_project_boost,
    predict_chain_next,
    predict_deterministic,
    sanitize_prompt_candidate,
    sanitize_transition_prompt,
)
from sonder_runtime.domain.p6_predictor import (
    Inventory as P6Inventory,
    Outcome as P6Outcome,
    P6Predictor,
    P6_MAGIC,
    Stamp as P6Stamp,
    TaskHint as P6TaskHint,
)
from sonder_runtime.domain.security.redaction import REDACTED
from sonder_runtime.application.prediction.p4_conformal_gate import P4Signal


@dataclass
class _ScopeState:
    """Unified per-scope P5 predictor and revision state (RT-15I-03).

    Keeping ``current_rev``, ``saved_rev``, and ``in_flight_saves`` together
    prevents independent LRU eviction from leaving a saved-only entry behind.
    """

    predictor: P5TargetPredictor
    context: tuple[Signal, ...] = ()
    current_rev: int = 0
    saved_rev: int = 0
    in_flight_saves: int = 0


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
        enable_p6: bool = False,
        kv_hook: NextPromptKvPrefixHook | None = None,
        kv_scope: PackScope | None = None,
        workflow_predictor: WorkflowPredictor | None = None,
    ) -> None:
        self._store = store
        self._redactor = redactor
        self._kv_prefix_hook: NextPromptKvPrefixHook | None = kv_hook
        self._kv_prefix_scope: PackScope | None = kv_scope
        self._workflow_predictor: WorkflowPredictor | None = workflow_predictor
        self._half_life_days = normalize_half_life_days(half_life_days)
        self._project_boost = normalize_project_boost(project_boost)
        self._ctw_project_boost: float | None = (
            normalize_project_boost(ctw_project_boost)
            if ctw_project_boost is not None
            else None
        )
        self._clock = clock
        self._allow_cross_project_prompts = bool(allow_cross_project_prompts)
        self._enable_p6 = bool(enable_p6)
        self._factored_planner = (
            factored_planner if factored_planner is not None else P4ConformalCtwPlanner()
        )
        self._planner_context: tuple[Signal, ...] = ()
        self._p5_frozen = p5_frozen
        self._p5_cutoffs = tuple(p5_cutoffs)
        self._max_p5_scopes = max(1, min(64, int(max_p5_scopes)))
        # Strictly isolate P5 target rings and unified revision state per scope (F06, RT-15I-03).
        self._p5_states: OrderedDict[str, _ScopeState] = OrderedDict()
        self._p5_save_lock = threading.Lock()
        self._planner_lock = threading.RLock()
        self._top1_hits = 0
        self._top1_misses = 0
        self._stale_revokes = 0
        self._pending_top1_by_scope: dict[str, tuple[str, str]] = {}

    @property
    def _p5_by_scope(self) -> dict[str, P5TargetPredictor]:
        """Compatibility view exposing predictors inside the unified state table."""
        return {k: st.predictor for k, st in self._p5_states.items()}

    @property
    def _p5_context_by_scope(self) -> dict[str, tuple[Signal, ...]]:
        """Compatibility mapping backed directly by ``_p5_states`` (no split state)."""
        states = self._p5_states

        class _ContextView(dict[str, tuple[Signal, ...]]):
            def __getitem__(self, key: str) -> tuple[Signal, ...]:
                return states[key].context

            def __setitem__(self, key: str, value: tuple[Signal, ...]) -> None:
                if key in states:
                    states[key].context = value
                else:
                    states[key] = _ScopeState(
                        predictor=P5TargetPredictor(allow_proactive_suggestion=False),
                        context=value,
                    )

            @overload
            def get(self, key: str, default: None = None, /) -> tuple[Signal, ...] | None: ...

            @overload
            def get(self, key: str, default: tuple[Signal, ...], /) -> tuple[Signal, ...]: ...

            @overload
            def get(self, key: str, default: _T, /) -> tuple[Signal, ...] | _T: ...

            def get(self, key: str, default: Any = None, /) -> Any:
                st = states.get(key)
                return st.context if st is not None else default

            @overload
            def pop(self, key: str, /) -> tuple[Signal, ...]: ...

            @overload
            def pop(self, key: str, default: tuple[Signal, ...], /) -> tuple[Signal, ...]: ...

            @overload
            def pop(self, key: str, default: _T, /) -> tuple[Signal, ...] | _T: ...

            def pop(self, key: str, *args: Any) -> Any:
                st = states.get(key)
                if st is not None:
                    old = st.context
                    st.context = ()
                    return old
                if args:
                    return args[0]
                raise KeyError(key)

        return _ContextView({k: st.context for k, st in states.items() if st.context})

    def _scope_lock_cm(self, scope_id: str) -> ContextManager[object]:
        if self._store is None or not scope_id:
            return nullcontext()
        locker = getattr(self._store, "scope_lock", None)
        if callable(locker):
            return cast(ContextManager[object], locker(scope_id))
        return nullcontext()

    def invalidate_pending_prediction(self, scope_id: str) -> bool:
        """Drop an unobserved pending top-1 prediction for ``scope_id`` and record stale revoke."""
        with self._planner_lock:
            if scope_id in self._pending_top1_by_scope:
                self._pending_top1_by_scope.pop(scope_id, None)
                self._stale_revokes += 1
                return True
        return False

    def reset_session(
        self,
        scope: PackScope | None = None,
        *,
        kv_hook: NextPromptKvPrefixHook | None = None,
        workflow_predictor: WorkflowPredictor | None = None,
    ) -> dict[str, object]:
        """Reset transient prediction session state, clear CTW history, and revoke KV prewarm.

        When a KV prefix hook and scope are active, revoke/authorize FIRST before
        mutating pending predictions, planner context, CTW history, or persisted
        store state so a foreign-scope ``PermissionError`` leaves all state intact.
        """
        kv_revoked = False
        active_hook = kv_hook if kv_hook is not None else self._kv_prefix_hook
        active_scope = scope if scope is not None else self._kv_prefix_scope
        if active_hook is not None and active_scope is None:
            raise PermissionError(
                "PackScope is required to reset session when a KV prefix hook is active"
            )
        if active_hook is not None and active_scope is not None:
            active_hook.revoke_now(active_scope)
            kv_revoked = True
        with self._planner_lock:
            dropped_pending = 0
            for pending_scope in tuple(self._pending_top1_by_scope):
                if self.invalidate_pending_prediction(pending_scope):
                    dropped_pending += 1
            self._planner_context = ()
        ctw_reset = False
        active_ctw = workflow_predictor if workflow_predictor is not None else self._workflow_predictor
        if isinstance(active_ctw, WorkflowPredictor):
            active_ctw.reset_session()
            ctw_reset = True
        if self._store is not None:
            model = self._store.load()
            if isinstance(model.ctw, WorkflowPredictor):
                model.ctw.reset_session()
                self._store.save(model)
                ctw_reset = True
        return {
            "dropped_pending": dropped_pending,
            "ctw_reset": ctw_reset,
            "kv_revoked": kv_revoked,
        }

    def _record_pending_top1(self, scope_id: str, kind: str, label: str) -> None:
        if not label:
            return
        with self._planner_lock:
            if scope_id not in self._pending_top1_by_scope and len(self._pending_top1_by_scope) >= self._max_p5_scopes:
                oldest = next(iter(self._pending_top1_by_scope))
                self._pending_top1_by_scope.pop(oldest, None)
                self._stale_revokes += 1
            self._pending_top1_by_scope[scope_id] = (kind, label)

    def _evict_if_needed_locked(self, *, protect: str = "") -> None:
        """Evict the oldest idle scope; never evict one with an in-flight save."""
        if len(self._p5_states) < self._max_p5_scopes:
            return
        for candidate in list(self._p5_states):
            if len(self._p5_states) < self._max_p5_scopes:
                break
            if candidate == protect:
                continue
            state = self._p5_states[candidate]
            if state.in_flight_saves > 0:
                continue
            del self._p5_states[candidate]
            self.invalidate_pending_prediction(candidate)

    def _trim_p5_states_locked(self) -> None:
        """Post-unpin LRU trim so tracked scopes return to ``<= _max_p5_scopes`` (S-03)."""
        if len(self._p5_states) <= self._max_p5_scopes:
            return
        for candidate in list(self._p5_states):
            if len(self._p5_states) <= self._max_p5_scopes:
                break
            if self._p5_states[candidate].in_flight_saves > 0:
                continue
            del self._p5_states[candidate]

    def _load_p5_snapshot_checked(self, scope_id: str) -> tuple[str, bytes | None, str]:
        if self._store is None or not scope_id:
            return ("missing", None, "")
        checked = getattr(self._store, "load_p5_snapshot_checked", None)
        if callable(checked):
            try:
                outcome = checked(scope_id)
            except Exception:  # noqa: BLE001 - fail closed on persistence read errors
                return ("invalid", None, "snapshot_read_error")
            status = getattr(outcome, "status", None)
            data = getattr(outcome, "data", None)
            reason = str(getattr(outcome, "reason", "") or "")
            if status == "missing":
                return ("missing", None, "")
            if status == "valid" and isinstance(data, bytes) and data:
                return ("valid", data, "")
            return ("invalid", None, reason or "invalid_snapshot")
        loader = getattr(self._store, "load_p5_snapshot", None)
        if not callable(loader):
            return ("missing", None, "")
        try:
            raw = loader(scope_id)
        except Exception:  # noqa: BLE001 - fail closed on persistence read errors
            return ("invalid", None, "snapshot_read_error")
        if raw is None:
            return ("missing", None, "")
        if isinstance(raw, bytes) and raw:
            return ("valid", raw, "")
        return ("invalid", None, "invalid_snapshot")

    def _load_p6_snapshot_checked(self, scope_id: str) -> tuple[str, bytes | None, str]:
        if self._store is None or not scope_id:
            return ("missing", None, "")
        checked = getattr(self._store, "load_p6_snapshot_checked", None)
        if callable(checked):
            try:
                outcome = checked(scope_id)
            except Exception:  # noqa: BLE001 - fail closed on persistence read errors
                return ("invalid", None, "snapshot_read_error")
            status = getattr(outcome, "status", None)
            data = getattr(outcome, "data", None)
            reason = str(getattr(outcome, "reason", "") or "")
            if status == "missing":
                return ("missing", None, "")
            if status == "valid" and isinstance(data, bytes) and data:
                return ("valid", data, "")
            return ("invalid", None, reason or "invalid_snapshot")
        loader = getattr(self._store, "load_p6_snapshot", None)
        if not callable(loader):
            return ("missing", None, "")
        try:
            raw = loader(scope_id)
        except Exception:  # noqa: BLE001 - fail closed on persistence read errors
            return ("invalid", None, "snapshot_read_error")
        if raw is None:
            return ("missing", None, "")
        if isinstance(raw, bytes) and raw:
            return ("valid", raw, "")
        return ("invalid", None, "invalid_snapshot")

    def _load_p5_snapshot_bytes(self, scope_id: str) -> bytes | None:
        status, data, _reason = self._load_p5_snapshot_checked(scope_id)
        return data if status == "valid" else None

    def _load_p6_snapshot_bytes(self, scope_id: str) -> bytes | None:
        status, data, _reason = self._load_p6_snapshot_checked(scope_id)
        return data if status == "valid" else None

    def _save_p6_snapshot_bytes(self, scope_id: str, raw: bytes) -> bool:
        if self._store is None or not scope_id or not raw:
            return False
        saver = getattr(self._store, "save_p6_snapshot", None)
        if not callable(saver):
            return False
        try:
            return bool(saver(scope_id, raw))
        except (OSError, ValueError):
            return False

    def _save_p5_snapshot_bytes(self, scope_id: str, rev: int, raw: bytes) -> bool:
        if self._store is None or not scope_id or not raw:
            return False
        saver = getattr(self._store, "save_p5_snapshot", None)
        if not callable(saver):
            return False
        with self._p5_save_lock:
            with self._planner_lock:
                state = self._p5_states.get(scope_id)
                if state is not None and rev <= state.saved_rev:
                    return True
            try:
                saved = bool(saver(scope_id, raw))
            except (OSError, ValueError):
                return False
            if saved:
                with self._planner_lock:
                    # Only update unified state if the scope is still tracked; never
                    # recreate a saved-only entry after eviction (RT-15I-03).
                    current_state = self._p5_states.get(scope_id)
                    if current_state is not None and rev > current_state.saved_rev:
                        current_state.saved_rev = rev
            return saved

    def _ensure_p5_restored_locked(self, scope_id: str) -> bool:
        if not scope_id or scope_id in self._p5_states:
            return True
        status, raw, _reason = self._load_p5_snapshot_checked(scope_id)
        if status == "invalid":
            return False
        if status == "missing" or raw is None:
            return True
        return self.restore_p5_snapshot(scope_id, raw)

    def _get_p5_locked(self, scope_id: str) -> P5TargetPredictor:
        state = self._p5_states.get(scope_id)
        if state is not None:
            self._p5_states.move_to_end(scope_id)
            return state.predictor
        self._evict_if_needed_locked(protect=scope_id)
        # POLICY BOUNDARY: allow_proactive_suggestion stays False permanently.
        # P4ConformalCtwPlanner remains the strict proactive prefetch gate.
        predictor = P5TargetPredictor(
            self._p5_frozen,
            self._p5_cutoffs,
            allow_proactive_suggestion=False,
        )
        self._p5_states[scope_id] = _ScopeState(predictor=predictor)
        return predictor

    def load_p6_predictor(self, scope_id: str, inventory: P6Inventory) -> P6Predictor:
        """Load scoped ``P6S1`` predictor or migrate verified same-scope ``P5S3`` without mutating it."""
        if inventory.scope != scope_id:
            raise ValueError("inventory scope mismatch")
        status_p6, raw_p6, reason_p6 = self._load_p6_snapshot_checked(scope_id)
        if status_p6 == "invalid":
            # S-07: invalid/oversized/unsafe existing P6 MUST fail closed, never fall back to P5.
            raise ValueError(f"invalid P6 snapshot: {reason_p6}")
        if status_p6 == "valid" and raw_p6 is not None:
            # Corrupt P6S1 MUST fail closed instead of silently falling back to older P5S3.
            if raw_p6[:4] != P6_MAGIC:
                raise ValueError("corrupt P6 snapshot header")
            return P6Predictor.loads(raw_p6, inventory)
        raw_p5 = self._load_p5_snapshot_bytes(scope_id)
        if raw_p5 is not None and raw_p5[:4] == b"P5S3":
            return P6Predictor.loads(raw_p5, inventory, legacy_scope=scope_id)
        return P6Predictor(inventory, fit=self._p5_frozen)

    def save_p6_predictor(self, predictor: P6Predictor) -> bool:
        """Persist scoped ``P6S1`` snapshot under the separate ``p6_snapshots`` namespace."""
        if not self._enable_p6:
            return False
        raw = predictor.dumps()
        return self._save_p6_snapshot_bytes(predictor.inventory.scope, raw)

    def forecast_p6_passive(
        self,
        predictor: P6Predictor,
        ctx: TurnContext,
        *,
        stamp: P6Stamp,
        workspace: WorkspaceSignal = EMPTY,
        outcome: P6Outcome | None = None,
        task_hint: P6TaskHint | None = None,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
        history: Sequence[Signal] = (),
    ) -> dict[str, object]:
        """Passive P6 overlay ranking — ``prefetch`` and ``suggestion`` are always ``None``."""
        if not self._enable_p6:
            return {"enabled": False, "top": [], "basis": "disabled", "prefetch": None, "suggestion": None}
        sig = self._build_signal(
            ctx,
            frontier_kind=frontier_kind,
            ready_nodes=ready_nodes,
            ci_action=ci_action,
            retry_used=retry_used,
        )
        full_ctx = self._compose_context(sig, history, ())
        try:
            predictor.refresh(stamp.scope, workspace)
            result = predictor.predict(full_ctx, stamp, outcome=outcome, task=task_hint)
            commands = predictor.commands(result)
        finally:
            predictor.refresh(stamp.scope)
        return {
            "enabled": True,
            "basis": result.basis,
            "commands": [{"action": a, "slot": s} for a, s in commands],
            "top": [
                {"score": round(w, 6), "action": P4_ACTIONS[a], "target": name}
                for w, a, name in result.top
            ],
            "shadow": result.shadow,
            "prefetch": None,
            "suggestion": None,
        }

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

    def _rank_scoped_locked(
        self,
        scope_id: str,
        sig: Signal,
        history: Sequence[Signal],
        workspace: WorkspaceSignal,
        action: str | None,
        limit: int,
        *,
        passive: bool = False,
    ) -> tuple[tuple[dict[str, object], ...], tuple[str, str] | None]:
        if not passive:
            self._ensure_p5_restored_locked(scope_id)
        inputs = (*workspace.dirty, workspace.failure, workspace.branch)
        if not scope_id or any(x and not self._validate_target_slot(x) for x in inputs):
            workspace = EMPTY
        state = self._p5_states.get(scope_id)
        if passive and scope_id and state is None:
            # Installing a saved scope can evict another scope and revoke
            # its pending top-1. Rank this snapshot without admitting it.
            status, raw, _ = self._load_p5_snapshot_checked(scope_id)
            if status == "valid" and raw is not None:
                try:
                    state = _ScopeState(predictor=P5TargetPredictor.loads(raw))
                except ValueError:
                    state = None
        if state is None:
            if not (workspace.dirty or workspace.failure):
                return (), None
            predictor = P5TargetPredictor(self._p5_frozen, self._p5_cutoffs)
            stored_ctx: tuple[Signal, ...] = ()
        else:
            if not passive:
                self._p5_states.move_to_end(scope_id)
            predictor = state.predictor
            stored_ctx = state.context
        ctx = self._compose_context(sig, history, stored_ctx)
        try:
            predictor.refresh(workspace)
            if action is None and sig.incident == 3:
                decision = predictor.predict(ctx)
                cap = max(1, min(CAPACITY, int(limit)))
                rows = tuple(
                    {"rank": i, "action": P4_ACTIONS[a], "target": name, "probability": round(w, 6)}
                    for i, (w, a, name) in enumerate(decision.top[:cap], 1)
                )
                notice = decision.notice
            else:
                rows = predictor.rank_targets(ctx, action=action, limit=limit)
                notice = None
            if any(not self._validate_target_slot(str(row["target"])) for row in rows):
                return (), None
            if notice and not self._validate_target_slot(notice[1]):
                return (), None
            return rows, notice
        finally:
            predictor.refresh()

    def rank_ready_nodes_by_critical_path(
        self,
        ready_nodes: Sequence[str],
        projection: object | None,
        *,
        max_fanout: int = 8,
    ) -> tuple[str, ...]:
        """Passively tie-break ready frontier IDs by critical-path rank (0 prewarms)."""
        if not ready_nodes:
            return ()
        limit = max(1, int(max_fanout))
        if projection is None:
            return tuple(ready_nodes[:limit])
        ranked_fn = getattr(projection, "ready_items", None)
        if not callable(ranked_fn):
            return tuple(ready_nodes[:limit])
        candidate_set = frozenset(ready_nodes)
        try:
            ranked_all = tuple(str(item) for item in ranked_fn(max_fanout=256))
        except Exception:
            return tuple(ready_nodes[:limit])
        ordered: list[str] = [item for item in ranked_all if item in candidate_set]
        seen = frozenset(ordered)
        ordered.extend(item for item in ready_nodes if item not in seen)
        return tuple(ordered[:limit])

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
        workspace: WorkspaceSignal = EMPTY,
        critical_path_projection: object | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Return passive P5 ranked target-slot candidates strictly for ``ctx``'s scope."""
        ordered_ready = (
            self.rank_ready_nodes_by_critical_path(
                ready_nodes, critical_path_projection, max_fanout=len(ready_nodes)
            )
            if critical_path_projection is not None and ready_nodes
            else ready_nodes
        )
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
            ready_nodes=ordered_ready,
            ci_action=ci_action,
            retry_used=retry_used,
        )
        with self._planner_lock:
            return self._rank_scoped_locked(scope_id, sig, history, workspace, action, limit)[0]

    def observe_target(
        self,
        ctx: TurnContext,
        action: str,
        target: str,
        *,
        require_persistence: bool = False,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
    ) -> bool:
        """Record a validated ``(action, target_slot)`` observation isolated per scope."""
        if require_persistence and (
            self._store is None or not callable(getattr(self._store, "save_p5_snapshot", None))
        ):
            return False
        if type(action) is not str or action not in P4_ACTIONS:
            return False
        if not self._validate_target_slot(target):
            return False
        scope_id = ctx.resolved_scope_id()
        if require_persistence and not scope_id:
            return False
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
        snapshot_to_save: bytes | None = None
        snapshot_rev = 0
        pinned_state: _ScopeState | None = None
        has_cross_lock = self._store is not None and bool(scope_id) and callable(getattr(self._store, "scope_lock", None))
        with self._scope_lock_cm(scope_id) if has_cross_lock else nullcontext():
            with self._planner_lock:
                if has_cross_lock:
                    # Reload latest durable snapshot under the cross-instance lock (RT-15I-02, S-02),
                    # aborting BEFORE mutating state or overwriting a corrupt persisted file.
                    p5_status, latest_raw, _p5_reason = self._load_p5_snapshot_checked(scope_id)
                    if p5_status == "invalid":
                        return False
                    if p5_status == "valid" and latest_raw is not None:
                        if not self.restore_p5_snapshot(scope_id, latest_raw, preserve_context=True):
                            return False
                else:
                    if not self._ensure_p5_restored_locked(scope_id):
                        return False
                predictor = self._get_p5_locked(scope_id)
                state = self._p5_states[scope_id]
                context = self._compose_context(sig, (), state.context)
                try:
                    predictor.observe(context, action, target)
                except ValueError:
                    return False
                state.context = context
                if self._store is not None and scope_id:
                    state.current_rev += 1
                    snapshot_rev = state.current_rev
                    state.in_flight_saves += 1
                    pinned_state = state
                    snapshot_to_save = predictor.dumps()
            if has_cross_lock and snapshot_to_save is not None:
                try:
                    saved = self._save_p5_snapshot_bytes(scope_id, snapshot_rev, snapshot_to_save)
                finally:
                    with self._planner_lock:
                        if pinned_state is not None and pinned_state.in_flight_saves > 0:
                            pinned_state.in_flight_saves -= 1
                        self._trim_p5_states_locked()
                if require_persistence and not saved:
                    return False
                return True
        if snapshot_to_save is not None:
            try:
                saved = self._save_p5_snapshot_bytes(scope_id, snapshot_rev, snapshot_to_save)
            finally:
                with self._planner_lock:
                    if pinned_state is not None and pinned_state.in_flight_saves > 0:
                        pinned_state.in_flight_saves -= 1
                    self._trim_p5_states_locked()
            if require_persistence and not saved:
                return False
        elif require_persistence:
            return False
        return True

    def p5_snapshot(self, scope_id: str) -> bytes | None:
        """Export bounded SHA-256-checked P5 binary snapshot (P5S3 <= 38,884 B; legacy P5S2 <= 46,959 B)."""
        with self._planner_lock:
            state = self._p5_states.get(scope_id)
            if state is None:
                return None
            return state.predictor.dumps()

    def restore_p5_snapshot(
        self, scope_id: str, raw: bytes, *, preserve_context: bool = False
    ) -> bool:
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
        with self._planner_lock:
            existing = self._p5_states.get(eff_scope)
            if existing is not None:
                existing.predictor = predictor
                if not preserve_context:
                    existing.context = ()
                    if self._pending_top1_by_scope.pop(eff_scope, None) is not None:
                        self._stale_revokes += 1
                self._p5_states.move_to_end(eff_scope)
            else:
                self._evict_if_needed_locked(protect=eff_scope)
                self._p5_states[eff_scope] = _ScopeState(predictor=predictor)
                self._p5_states.move_to_end(eff_scope)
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
        workspace: WorkspaceSignal = EMPTY,
    ) -> dict[str, object]:
        """Return read-only P4 Conformal CTW forecast plus passive P5 target-slot candidates."""
        with self._planner_lock:
            _, summary = self.capture_p4_signal(
                ctx,
                frontier_kind=frontier_kind,
                ready_nodes=ready_nodes,
                ci_action=ci_action,
                retry_used=retry_used,
                history=history,
                passive=True,
                workspace=workspace,
            )
        return summary

    def capture_p4_signal(
        self,
        ctx: TurnContext,
        *,
        frontier_kind: str | None = None,
        ready_nodes: Sequence[str] = (),
        ci_action: str | None = None,
        retry_used: bool = False,
        history: Sequence[Signal] = (),
        passive: bool = False,
        workspace: WorkspaceSignal = EMPTY,
    ) -> tuple[P4Signal, dict[str, object]]:
        """Capture unrounded native P4 signal under ``_planner_lock`` without copying summary confidence.

        Requires top-ranked and selected action agreement for ``proactive_allowed``;
        leaves empirical precision strictly in the owner's ``P4ConformalCalibrationGate``.
        Passive capture preserves pending predictions and adds workspace-aware P5 rows.
        """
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
            if passive:
                p5_candidates, notice = self._rank_scoped_locked(
                    scope_id, sig, history, workspace, None, 5, passive=True
                )
        catalogue = EXTENDED_ACTIONS if len(plan.probabilities) == len(EXTENDED_ACTIONS) else P4_ACTIONS
        top_idx = plan.top[0] if plan.top else 0
        raw_prob = float(plan.probabilities[top_idx]) if 0 <= top_idx < len(plan.probabilities) else 0.0
        top_action = catalogue[top_idx] if 0 <= top_idx < len(catalogue) else ""
        agrees = bool(top_action and top_action == plan.action)
        p4_signal = P4Signal(
            action=plan.action,
            confidence=raw_prob,
            native_hint=plan.prefetch,
            cold=cold,
            proactive_allowed=bool(agrees and not cold and plan.prefetch is not None),
            source="P4",
        )
        if not passive:
            self._record_pending_top1(scope_id, "action", str(plan.action or ""))
        summary = forecast_summary(plan, signal=sig, cold=cold)
        if passive:
            # POLICY BOUNDARY: prefetch_hint stays strictly from P4ConformalCtwPlanner.
            summary["target_ranker_backend"] = TARGET_RANKER_BACKEND
            summary["target_slot_candidates"] = list(p5_candidates)
            summary["display_notice"] = notice
        return p4_signal, summary

    def _now(self) -> float | None:
        return self._clock() if self._clock is not None else None

    def _passes_redactor(self, text: str) -> bool:
        if not text or REDACTED in text or has_credential_assignment(text):
            return False
        if self._redactor is None:
            return True
        scrubbed = self._redactor(text)
        return scrubbed == text and REDACTED not in scrubbed

    def prediction_status_summary(
        self,
        *,
        calibration_gate: object | None = None,
    ) -> dict[str, object]:
        """Return strictly read-only, non-mutating, content-free prediction stats."""
        with self._planner_lock:
            hits = self._top1_hits
            misses = self._top1_misses
            stale = self._stale_revokes
            p6_enabled = self._enable_p6
        scored = hits + misses
        total = scored
        hit_rate: float | None = round(hits / scored, 6) if scored > 0 else None
        p4_armed = False
        p4_lcb: float | None = None
        fdr_ub: float | None = None
        scope_prefix: str | None = None
        if calibration_gate is not None:
            peek_fn = getattr(calibration_gate, "peek_status", None)
            if callable(peek_fn):
                raw_cal = peek_fn()
                if isinstance(raw_cal, dict):
                    p4_armed = raw_cal.get("armed") is True
                    raw_lcb = raw_cal.get("lower_bound")
                    if isinstance(raw_lcb, (int, float)) and not isinstance(raw_lcb, bool):
                        p4_lcb = float(raw_lcb)
                    raw_fdr = raw_cal.get("fdr_upper_bound")
                    if isinstance(raw_fdr, (int, float)) and not isinstance(raw_fdr, bool):
                        fdr_ub = float(raw_fdr)
                    raw_pfx = raw_cal.get("scope_sha256_prefix")
                    if isinstance(raw_pfx, str):
                        scope_prefix = raw_pfx
        return {
            "status": "ok" if self._store is not None else "disabled",
            "p6_passive_enabled": p6_enabled,
            "total_observations": total,
            "top1_hits": hits,
            "top1_misses": misses,
            "stale_revokes": stale,
            "hit_rate": hit_rate,
            "p4_armed": p4_armed,
            "p4_wilson_lcb": p4_lcb,
            "fdr_upper_bound": fdr_ub,
            "scope_sha256_prefix": scope_prefix,
        }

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
            if top.intent:
                self._record_pending_top1(scope_id, "intent", top.intent)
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
            with self._planner_lock:
                pending = self._pending_top1_by_scope.pop(scope_id, None)
                if pending is not None:
                    kind, expected_label = pending
                    if kind == "action":
                        if isinstance(observed_action, str) and observed_action in EXTENDED_ACTIONS:
                            if observed_action == expected_label:
                                self._top1_hits += 1
                            else:
                                self._top1_misses += 1
                        else:
                            self._stale_revokes += 1
                    else:
                        actual_intent = classify_intent(safe_prompt)
                        if actual_intent == expected_label:
                            self._top1_hits += 1
                        else:
                            self._top1_misses += 1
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
