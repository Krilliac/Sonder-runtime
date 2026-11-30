"""Code gate plus a final one-shot bug review of the gated answer.

Orchestration only: the gate, the model call and the flag are injected, so this
module does no I/O and reads no environment.  After the gate has run (and did
not end in failure) a chat answer that contains code gets one more generation
asking the model to review its own code.  The reviewed answer replaces the
gated one only when it is a real, complete, still-passing change; every other
outcome keeps the gated answer untouched.

Thread affinity: runs on the calling request thread; holds no state.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import sonder_runtime.application.chat.admission_wait_status as wait_status
from sonder_runtime.application.server_core.web_code_gate import current_budget, deadline_scope
from sonder_runtime.domain.web_code_gate_policy import review_code_blocks

CHECKING_STATUS = "Checking the code…"
REVIEWING_STATUS = "Reviewing the code for bugs…"
NO_BUGS = "no bugs found"
MIN_LENGTH_RATIO = 0.5

REVIEW_PROMPT = (
    "Review the code in your previous answer for bugs before it is shown to the "
    "user: logic errors, wrong results, unhandled edge cases, empty or stub "
    "function bodies (`pass`, `...`, TODO), variables used before assignment or "
    "shadowed (e.g. `for p in p`), unused or missing imports, truncated or "
    "unfinished code, and code that does not do what the answer says it does. "
    "If you find no real bug, reply with exactly NO BUGS FOUND. Otherwise reply "
    "with the corrected complete answer (same format, full code, no commentary "
    "about this review)."
)

_FALSY = frozenset({"0", "false", "no", "off"})

GateResult = tuple[str, "bool | None", bool]


def review_flag_enabled(raw: str | None) -> bool:
    """``SONDER_CODE_REVIEW`` semantics: on unless ``0``/``false``/``no``/``off``."""
    return str("1" if raw is None else raw).strip().lower() not in _FALSY


def merge_usage(total: dict[str, Any], step: dict[str, Any] | None) -> None:
    """Add one generation's token usage into ``total`` (in place)."""
    # A generation that reports no usage still counts as a (zero-token) step,
    # so a repair or review it produced can be persisted.
    step = step or {"tokens_in": 0, "tokens_out": 0, "token_source": "unknown"}
    if not total:
        total.update(step)
        return
    total["tokens_in"] = int(total.get("tokens_in") or 0) + int(step.get("tokens_in") or 0)
    total["tokens_out"] = int(total.get("tokens_out") or 0) + int(step.get("tokens_out") or 0)
    prev, nxt = str(total.get("token_source") or ""), str(step.get("token_source") or "")
    if prev and nxt and prev != nxt:
        total["token_source"] = "mixed"
    elif nxt and not prev:
        total["token_source"] = nxt


def is_no_bugs(text: str) -> bool:
    """True when ``text`` is just the NO BUGS FOUND verdict (any case/punctuation)."""
    cleaned = re.sub(r"[\W_]+", " ", str(text or "")).strip().lower()
    return cleaned == NO_BUGS


def _normalised(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(lang, "".join(code.split())) for lang, code in blocks]


def _acceptable(original: str, reviewed: str) -> bool:
    """The reviewed answer is a plausible complete replacement (before re-gating)."""
    before = review_code_blocks(original)
    after = review_code_blocks(reviewed)
    if not after or not {lang for lang, _ in before} <= {lang for lang, _ in after}:
        return False
    old_norm, new_norm = _normalised(before), _normalised(after)
    if old_norm == new_norm:
        return False
    old_len = sum(len(code) for _, code in old_norm)
    new_len = sum(len(code) for _, code in new_norm)
    return new_len >= MIN_LENGTH_RATIO * old_len


def review_answer(
    answer: str,
    verified: bool | None,
    repaired: bool,
    *,
    ask: Callable[[str, str], Any],
    gate: Callable[..., GateResult],
    on_accept: Callable[[], None] | None = None,
) -> GateResult:
    """One bug-review generation over ``answer``; returns the gate triple.

    ``ask(prompt, base)`` generates with ``base`` as the assistant turn it
    reviews and must not overwrite any captured answer.  ``gate(text,
    repair=False)`` re-runs the same checks at the same execution level with no
    repair loop.  Any exception, empty reply, NO BUGS FOUND, incomplete,
    identical, or re-gate-failing reply keeps ``answer`` unchanged.
    ``on_accept`` runs once, only when the reviewed answer replaces ``answer``.
    """
    if not review_code_blocks(answer):
        return answer, verified, repaired
    with wait_status.phase(REVIEWING_STATUS):
        try:
            reviewed = str(ask(REVIEW_PROMPT, answer) or "").strip()
        except Exception:
            return answer, verified, repaired
        if not reviewed or is_no_bugs(reviewed) or not _acceptable(answer, reviewed):
            return answer, verified, repaired
        budget = current_budget()
        before = dict(budget.outcomes) if budget is not None else {}
        if budget is not None:
            budget.reset_stats()
        try:
            rechecked, new_verified, _ = gate(reviewed, repair=False)
        except Exception:
            return answer, verified, repaired
        if budget is not None and (
            budget.skipped
            or any(not ok and before.get(key) for key, ok in budget.outcomes.items())
        ):
            # The re-check did not really happen (budget) or lost a check the original
            # answer had passed: an unchecked "fix" is never accepted.
            return answer, verified, repaired
    if new_verified is False or rechecked != reviewed:
        return answer, verified, repaired
    if verified is True and new_verified is not True:
        return answer, verified, repaired
    if on_accept is not None:
        on_accept()
    return reviewed, new_verified, True


def gate_and_review(
    response: str,
    *,
    gate: Callable[..., GateResult],
    ask: Callable[[str, str], Any],
    review_enabled: bool,
    on_accept: Callable[[], None] | None = None,
) -> GateResult:
    """Run the code gate on ``response``, then the one-shot bug review.

    ``gate(text, repair=True)`` is the packaged gate; with ``repair=False`` it
    must neither regenerate nor record a failure outcome.  The review runs only
    when ``review_enabled`` and the gate did not end in failure.
    """
    with deadline_scope():  # one check budget for the gate, its repairs and the review re-gate
        if review_code_blocks(response):
            with wait_status.phase(CHECKING_STATUS):
                gated, verified, repaired = gate(response)
        else:
            gated, verified, repaired = gate(response)
        if verified is False or not review_enabled:
            return gated, verified, repaired
        return review_answer(gated, verified, repaired, ask=ask, gate=gate, on_accept=on_accept)


__all__ = [
    "CHECKING_STATUS", "NO_BUGS", "REVIEWING_STATUS", "REVIEW_PROMPT",
    "gate_and_review", "is_no_bugs", "merge_usage", "review_answer", "review_flag_enabled",
]
