"""Provider-neutral memory/learning facade for live entrypoints.

The facade owns transaction scoping and composes the existing application
services. It deliberately does not create embeddings or expose the SQLite
adapter to transport handlers.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Callable

from ...domain.memory.wp6_typed import (
    Contradiction,
    Evidence,
    EvidenceKind,
    MemoryLabel,
    TypedMemory,
)
from .memory_policy import (
    MemoryClass,
    MemoryPolicy,
    RetrievalDecision,
    WriteDecision,
)
from .outcome_service import OutcomeService
from .procedural_learning import ProceduralLearningService, PromotionCandidate


class MemoryLearningFacade:
    """Single application boundary for recall, outcomes, and typed policy.

    ``unit_of_work`` is a factory because every call gets an isolated
    connection and therefore an atomic outcome/outbox transaction.
    """

    def __init__(
        self,
        unit_of_work: Callable,
        *,
        recall_service=None,
        policy: MemoryPolicy | None = None,
        procedural_learning: ProceduralLearningService | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._recall = recall_service
        self.policy = policy or MemoryPolicy()
        self._procedural_learning = procedural_learning or ProceduralLearningService()
        self.last_promotion_preview_overflow: bool = False

    def recall(self, task: str, **options) -> list[str]:
        """Recall through the injected application service and bounded store."""
        if self._recall is None:
            raise RuntimeError("memory recall service is not configured")
        with self._unit_of_work() as scope:
            return self._recall.retrieve(scope.connection, task, **options)

    def recall_explained(self, task: str, **options):
        """Return recall results together with provenance and degradation data."""
        if self._recall is None:
            raise RuntimeError("memory recall service is not configured")
        with self._unit_of_work() as scope:
            method = getattr(self._recall, "retrieve_page", None)
            if method is None:
                raise RuntimeError("explained recall is not configured")
            return method(scope.connection, task, **options)

    def recall_explained_redacted(self, task: str, **options) -> dict[str, object]:
        """Return JSON-serializable, redacted explained recall projection (R1 BLOCKING 1)."""
        from ...domain.security.redaction import redact_text

        raw = self.recall_explained(task, **options)

        def _clean(val: object) -> str:
            return redact_text(str(val))[:1024]

        def _finite_number(val: object) -> int | float | None:
            if isinstance(val, bool) or val is None:
                return None
            if type(val) is int:
                if val.bit_length() > 1024:
                    return None
                return val
            if isinstance(val, float):
                return val if math.isfinite(val) else None
            try:
                fval = float(str(val)) if isinstance(val, str) else float(val)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return None
            return fval if math.isfinite(fval) else None

        def _clean_nested(val: object, depth: int = 0) -> object:
            if depth > 4:
                return _clean(val)
            if isinstance(val, str):
                return _clean(val)
            if val is None or isinstance(val, bool):
                return val
            if type(val) is int:
                return val if val.bit_length() <= 1024 else None
            if isinstance(val, float):
                return val if math.isfinite(val) else None
            if isinstance(val, (list, tuple)):
                return [_clean_nested(item, depth + 1) for item in val[:64]]
            if isinstance(val, dict):
                return {
                    _clean(k): _clean_nested(v, depth + 1)
                    for k, v in list(val.items())[:64]
                }
            return _clean(val)

        if isinstance(raw, dict):
            out: dict[str, object] = {}
            for key in ("items", "results", "provenance", "degradation_reasons"):
                if key in raw and isinstance(raw[key], (list, tuple)):
                    out[key] = [_clean_nested(it, 1) for it in raw[key][:64]]
            for num_key in ("score", "confidence", "freshness"):
                if num_key in raw:
                    out[num_key] = _finite_number(raw[num_key])
            if "degraded" in raw:
                out["degraded"] = bool(raw["degraded"])
            return out
        items_seq = getattr(raw, "items", ())
        results_seq = getattr(raw, "results", ())
        degradation = getattr(raw, "degradation_reasons", ())
        next_cursor = getattr(raw, "next_cursor", None)
        projected_items: list[dict[str, object]] = []
        for it in tuple(items_seq)[:64]:
            raw_comps = getattr(it, "score_components", {})
            comps: dict[str, int | float | None] = (
                {str(ck): _finite_number(cv) for ck, cv in raw_comps.items()}
                if isinstance(raw_comps, dict)
                else {}
            )
            projected_items.append({
                "interaction_id": _clean(getattr(it, "interaction_id", "")),
                "text": _clean(getattr(it, "text", "")),
                "score": _finite_number(getattr(it, "score", 0.0)),
                "score_components": comps,
                "provenance": [_clean(p) for p in tuple(getattr(it, "provenance", ()))[:16]],
                "freshness": _finite_number(getattr(it, "freshness", None)),
                "confidence": _finite_number(getattr(it, "confidence", None)),
                "evidence": [_clean(ev) for ev in tuple(getattr(it, "evidence", ()))[:16]],
                "degradation_reasons": [
                    _clean(d) for d in tuple(getattr(it, "degradation_reasons", ()))[:16]
                ],
            })
        return {
            "results": [_clean(r) for r in tuple(results_seq)[:64]],
            "incomplete": bool(getattr(raw, "incomplete", False)),
            "next_cursor": _clean(next_cursor) if next_cursor is not None else None,
            "termination": _clean(getattr(raw, "termination", "")),
            "candidates_examined": int(getattr(raw, "candidates_examined", 0)),
            "candidates_scored": int(getattr(raw, "candidates_scored", 0)),
            "items": projected_items,
            "degradation_reasons": [_clean(d) for d in tuple(degradation)[:16]],
            "degraded": bool(degradation),
        }

    def record(self, interaction_id: str, signal: str, *, source: str = "caller") -> float:
        """Record an outcome and its outbox event in one unit of work."""
        with self._unit_of_work() as scope:
            return OutcomeService(scope.memory).record(
                interaction_id, signal, source=source,
            )

    def authoritative_entities(self, project: str, *, entity_id: str | None = None, now: str | None = None, offset: int = 0):
        """Read only committed, scoped entity materializations."""
        with self._unit_of_work() as scope:
            return scope.memory.entities_for_project(project, entity_id=entity_id, now=now, offset=offset)

    def authoritative_decisions(self, project: str, *, decision_id: str | None = None, now: str | None = None, offset: int = 0):
        """Read only committed, scoped decision materializations."""
        with self._unit_of_work() as scope:
            return scope.memory.decisions_for_project(project, decision_id=decision_id, now=now, offset=offset)

    # Explicit alias used by HTTP/MCP/CLI outcome handlers.
    record_outcome = record

    def evaluate_write(self, memory_class: MemoryClass | str, **kwargs) -> WriteDecision:
        return self.policy.write(memory_class, **kwargs)

    def evaluate_retrieval(
        self, memory_id: str, memory_class: MemoryClass | str, **kwargs
    ) -> RetrievalDecision:
        return self.policy.retrieve(memory_id, memory_class, **kwargs)

    def promotion_candidates(
        self, memories: list[TypedMemory] | tuple[TypedMemory, ...], *, now: datetime | None = None,
    ) -> list[PromotionCandidate]:
        return self._procedural_learning.candidates(memories, now=now)

    def preview_promotion_candidates(
        self,
        memories: list[TypedMemory] | tuple[TypedMemory, ...],
        *,
        now: datetime | None = None,
    ) -> list[PromotionCandidate]:
        """Read-only preview of procedural promotion candidates."""
        return self.promotion_candidates(memories, now=now)

    def preview_stored_promotion_candidates(
        self,
        *,
        project: str,
        owner_id: str | None = None,
        allow_all_owners: bool = False,
        now: datetime | None = None,
    ) -> list[PromotionCandidate]:
        """Read-only query of real ``verifier_observations`` receipts evaluated for promotion.

        Ordinary previews require a non-empty authenticated ``owner_id`` principal.
        Cross-owner administrative previews must pass ``allow_all_owners=True`` and
        still partition evidence by ``(principal_id, subject, content)`` so one
        principal's failures can never suppress another principal's candidate.
        """
        if not project:
            return []
        eff_owner = owner_id.strip() if isinstance(owner_id, str) else ""
        if not eff_owner and not allow_all_owners:
            return []
        query_owner: str | None = eff_owner if eff_owner else None
        self.last_promotion_preview_overflow = False
        with self._unit_of_work() as scope:
            repo = getattr(scope, "verifier_observations", None)
            if repo is None:
                return []
            paged_list = getattr(repo, "list_for_project_with_overflow", None)
            if callable(paged_list):
                pairs, overflow = paged_list(project, principal_id=query_owner)
                self.last_promotion_preview_overflow = bool(overflow)
                if overflow:
                    import logging

                    logging.getLogger(__name__).warning(
                        "promotion preview truncated for project=%s (row limit hit)", project
                    )
            else:
                scoped_list = getattr(repo, "list_for_project", None)
                if callable(scoped_list):
                    pairs = scoped_list(project, principal_id=query_owner)
                    self.last_promotion_preview_overflow = bool(getattr(repo, "last_overflow", False))
                else:
                    list_pairs = getattr(repo, "list_pairs", None)
                    if not callable(list_pairs):
                        return []
                    pairs = list_pairs()
        groups: dict[tuple[str, str, str], tuple[str, list[Evidence], list[Contradiction], datetime, datetime]] = {}
        for receipt, observation in pairs:
            if getattr(receipt, "project_scope", None) != project:
                continue
            principal = str(getattr(receipt, "principal_id", "") or "")
            if query_owner is not None and principal != query_owner:
                continue
            if not principal and not allow_all_owners:
                continue
            outcome = getattr(receipt, "verifier_outcome", "")
            subject = getattr(receipt, "subject_digest", "")
            content = getattr(observation, "content", "")
            obs_id = getattr(observation, "observation_id", "")
            obs_ts = getattr(observation, "observed_at", None)
            receipt_id = getattr(receipt, "receipt_id", "")
            if not subject or not content or not obs_id or not isinstance(obs_ts, datetime) or not receipt_id:
                continue
            key = (principal, subject, content)
            entry = groups.get(key)
            if entry is None:
                evs: list[Evidence] = []
                contras: list[Contradiction] = []
                first_id = obs_id
                min_ts = obs_ts
                max_ts = obs_ts
            else:
                first_id, evs, contras, min_ts, max_ts = entry
                if obs_ts < min_ts:
                    min_ts = obs_ts
                if obs_ts > max_ts:
                    max_ts = obs_ts
            if outcome == "passed":
                evs.append(
                    Evidence(
                        kind=EvidenceKind.TEST_PASS,
                        source=f"receipt:{receipt_id}",
                        observed_at=obs_ts,
                        weight=float(getattr(observation, "confidence", 0.0)),
                    )
                )
            elif outcome == "failed":
                contras.append(
                    Contradiction(
                        source=f"receipt:{receipt_id}",
                        reason="verifier_failed",
                        observed_at=obs_ts,
                        severity=1.0,
                    )
                )
            groups[key] = (first_id, evs, contras, min_ts, max_ts)
        typed = tuple(
            TypedMemory(
                memory_id=first_id,
                content=content,
                label=MemoryLabel.PROCEDURAL,
                evidence=tuple(evs),
                contradictions=tuple(contras),
                created_at=min_ts,
                last_validated_at=max_ts,
            )
            for (_principal, _subject, content), (first_id, evs, contras, min_ts, max_ts) in groups.items()
            if evs or contras
        )
        return self.promotion_candidates(typed, now=now)

    def promote_verified_subject(
        self, project: str, fact_id: str, observation_ids: tuple[str, ...],
    ):
        """Apply the receipt-bound verifier ladder through the live UoW.

        Callers provide durable observation identities only.  The canonical
        subject token and fact source come from the composed persistence graph.
        """
        from .receipt_observation import VerifiedSubjectFactPromotion

        with self._unit_of_work() as scope:
            source = scope.authoritative_fact_source
            if source is None:
                raise RuntimeError("authoritative fact source is not configured")
            # Freeze the observation snapshot together with the eventual fact
            # mutation so a newly persisted contradiction cannot be omitted.
            scope.connection.execute("BEGIN IMMEDIATE")
            result = VerifiedSubjectFactPromotion().apply(
                project=project,
                fact_id=fact_id,
                observation_ids=observation_ids,
                repository=scope.verifier_observations,
                fact_source=source,
                connection=scope.connection,
            )
            return result

    def promote_verified_claim(self, request):
        """Apply the receipt-bound claim ladder through the live UoW.

        ``request`` is a ``FactPromotionRequest`` naming durable observation
        identities and the expected host claim; the claim must match the
        persisted receipts' claim digest.  The fact source comes from the
        composed persistence graph.  Returns a ``FactPromotionResult``.
        """
        from .receipt_bound_fact_promotion import ReceiptBoundFactPromotion

        with self._unit_of_work() as scope:
            source = scope.authoritative_fact_source
            if source is None:
                raise RuntimeError("authoritative fact source is not configured")
            # Same snapshot rule as subject promotion: the observation read
            # and the fact mutation share one write transaction.
            scope.connection.execute("BEGIN IMMEDIATE")
            return ReceiptBoundFactPromotion().apply(
                request,
                repository=scope.verifier_observations,
                fact_source=source,
                connection=scope.connection,
            )


__all__ = ["MemoryLearningFacade"]
