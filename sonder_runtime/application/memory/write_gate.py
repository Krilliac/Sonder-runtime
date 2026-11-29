"""Admission gate every live memory-content write passes before it is stored.

``MemoryPolicy.write`` decides admission but nothing consulted it for lessons
or facts.  ``admit_memory_write`` is the one call the write paths make: it
asks the policy and raises ``MemoryWriteRefused`` (a ``ValueError``) with the
policy's reasons, so a refusal reaches the caller instead of being dropped.

The gate is side-effect free.  Callers declare the facts they genuinely have
(provenance, evidence, confirmation).  A write path with no confidence
estimate declares the class floor explicitly rather than inventing a score.
"""
from __future__ import annotations

from typing import Any, Sequence

from .memory_policy import (
    MemoryClass,
    MemoryPolicy,
    PrivacyClass,
    WriteDecision,
)

_DEFAULT_POLICY = MemoryPolicy()


class MemoryWriteRefused(ValueError):
    """The memory policy refused a write; ``reasons`` explains why."""

    def __init__(self, decision: WriteDecision) -> None:
        self.decision = decision
        self.reasons = decision.reasons
        super().__init__(
            "memory write refused for class %r: %s"
            % (decision.memory_class.value, "; ".join(decision.reasons))
        )


def evaluate_default_write(memory_class: MemoryClass | str, **kwargs: Any) -> WriteDecision:
    """Evaluate a write against the default matrix (no injected facade)."""
    return _DEFAULT_POLICY.write(memory_class, **kwargs)


def admit_memory_write(
    memory_class: MemoryClass | str,
    *,
    content: str,
    provenance: Sequence[str],
    evidence_count: int = 0,
    explicit_confirmation: bool = False,
    confidence: float | None = None,
    privacy: PrivacyClass | str = PrivacyClass.PUBLIC,
    policy: MemoryPolicy | None = None,
) -> WriteDecision:
    """Return the allow decision, or raise ``MemoryWriteRefused``.

    ``confidence=None`` means the caller has no estimate and declares the
    class's own write floor.  ``policy`` defaults to the default matrix.
    """
    active = policy or _DEFAULT_POLICY
    if confidence is None:
        confidence = active.for_class(memory_class).write_min_confidence
    decision = active.write(
        memory_class,
        confidence=confidence,
        provenance=provenance,
        evidence_count=evidence_count,
        explicit_confirmation=explicit_confirmation,
        privacy=privacy,
        content=content,
    )
    if not decision.allowed:
        raise MemoryWriteRefused(decision)
    return decision


__all__ = ["MemoryWriteRefused", "admit_memory_write", "evaluate_default_write"]
