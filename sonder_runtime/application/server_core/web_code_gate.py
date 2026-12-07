"""Chat code gate for JavaScript, HTML and SVG blocks (bounded repair loop).

Application orchestrator: every dependency (block selection, the per-block
checker, redaction, failure recording) is injected, so this module does no I/O
and reads no environment.  It mirrors the Python gate in
``workspace_tools.run_code_gate``: check, up to ``max_repairs`` regenerate
round-trips with a digest-loop stop, then a NOT VERIFIED banner.

Result contract (same as the Python gate): ``(reply, verified, repaired)``.
``verified`` is ``True`` only when every checked block was actually run and
exited cleanly, ``False`` after a failed repair loop (the reply carries the
banner), ``None`` for a static-only pass or an inconclusive check.
"""
from __future__ import annotations

import contextlib
import hashlib
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import Any

from sonder_runtime.domain.web_code_gate_policy import language_label

_Targets = Sequence[tuple[str, str]]

# One budget for every check an answer triggers (gate, repairs, review re-gate).
# It counts checker time only: model generation between checks is not charged.
CHECK_BUDGET_SECONDS = 30.0


class CheckBudget:
    """Checker time spent so far, plus what the checks concluded (one answer, one thread)."""

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self.seconds = float(seconds)
        self.clock = clock
        self.spent = 0.0
        self.conclusive = 0
        self.inconclusive = 0
        self.skipped = False
        # (block index, language) -> True when that block was really checked
        self.outcomes: dict[tuple[int, str], bool] = {}

    def remaining(self) -> float:
        return self.seconds - self.spent

    def reset_stats(self) -> None:
        self.conclusive = self.inconclusive = 0
        self.skipped = False
        self.outcomes = {}


_BUDGET: ContextVar[CheckBudget | None] = ContextVar("sonder_code_gate_budget", default=None)


@contextlib.contextmanager
def deadline_scope(
    seconds: float = CHECK_BUDGET_SECONDS, clock: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """Bound the total checker time of the enclosed work (an active scope wins)."""
    if _BUDGET.get() is not None:
        yield
        return
    token = _BUDGET.set(CheckBudget(seconds, clock))
    try:
        yield
    finally:
        _BUDGET.reset(token)


def current_budget() -> CheckBudget | None:
    """The active budget (for the review's re-check comparison), if any."""
    return _BUDGET.get()


def _remaining() -> float | None:
    budget = _BUDGET.get()
    return None if budget is None else budget.remaining()


def _digest(targets: _Targets) -> str:
    joined = "\n\x00\n".join("%s:%s" % (lang, code.strip()) for lang, code in targets)
    return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()


def _check_all(
    targets: _Targets,
    *,
    allow_execution: bool,
    timeout: int,
    check_fn: Callable[..., Mapping[str, Any]],
    redact_fn: Callable[[str], str],
    record_unavailable_fn: Callable[[str], None],
) -> tuple[tuple[str, str] | None, bool, bool, bool]:
    """Return ``(failure, all_executed, inconclusive, skipped)`` for ``targets``.

    ``skipped`` is True when the check budget ran out before every block was checked.

    ``failure`` is ``(language, redacted error text)`` of the first failing
    block.  A checker that raises (``node`` missing, a crash) makes that block
    inconclusive and is reported through ``record_unavailable_fn``.
    """
    all_executed = True
    inconclusive = False
    expired = False
    budget = _BUDGET.get()
    for index, (language, code) in enumerate(targets):
        key = (index, language)
        left = _remaining()
        if left is not None and left <= 0:
            if not expired:
                record_unavailable_fn("CheckBudgetExceeded")
            expired = inconclusive = True
            all_executed = False
            if budget is not None:
                budget.skipped = True
                budget.inconclusive += 1
                budget.outcomes[key] = False
            continue
        started = budget.clock() if budget is not None else 0.0
        try:
            result = check_fn(
                language, code, allow_execution=allow_execution,
                timeout=timeout if left is None else max(1.0, min(float(timeout), left)),
            )
        except Exception as exc:
            if budget is not None:
                budget.spent += max(0.0, budget.clock() - started)
                budget.inconclusive += 1
                budget.outcomes[key] = False
            record_unavailable_fn(type(exc).__name__)
            inconclusive = True
            all_executed = False
            continue
        if budget is not None:
            budget.spent += max(0.0, budget.clock() - started)
        error = str(result.get("error") or "").strip()
        if error:
            if budget is not None:
                budget.conclusive += 1
                budget.outcomes[key] = True
            return (language, redact_fn(error) or "failed its check"), False, inconclusive, expired
        if result.get("inconclusive"):
            inconclusive = True
            all_executed = False
            if budget is not None:
                budget.inconclusive += 1
                budget.outcomes[key] = False
        else:
            if budget is not None:
                budget.conclusive += 1
                budget.outcomes[key] = True
            if not result.get("executed"):
                all_executed = False
    return None, all_executed, inconclusive, expired


def _summary(text: str, redact_fn: Callable[[str], str]) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped and not stripped.startswith("Node.js v"):
            return redact_fn(stripped) or "failed its check"
    return "failed its check"


def run_web_code_gate(
    reply: str,
    *,
    interaction_id: Any,
    regenerate: Callable[[str], Any] | None,
    allow_execution: bool,
    timeout: int,
    max_repairs: int,
    targets_fn: Callable[[str], _Targets],
    check_fn: Callable[..., Mapping[str, Any]],
    redact_fn: Callable[[str], str],
    record_unavailable_fn: Callable[[str], None],
    record_failure_fn: Callable[[Any], None],
) -> tuple[str, bool | None, bool]:
    """Check a reply's non-Python blocks with bounded repair.

    When a repair's re-check cannot run because the check budget is spent, the
    repaired answer is returned as ``(repaired, None, False)``: unverified, no
    banner.  ``repaired`` is False on purpose (there is no unverified-repair
    persistence path), so the user sees the repaired text while the stored
    interaction keeps the original answer.
    """
    with deadline_scope():
        return _run_web_code_gate(
            reply, interaction_id=interaction_id, regenerate=regenerate,
            allow_execution=allow_execution, timeout=timeout, max_repairs=max_repairs,
            targets_fn=targets_fn, check_fn=check_fn, redact_fn=redact_fn,
            record_unavailable_fn=record_unavailable_fn, record_failure_fn=record_failure_fn,
        )


def _run_web_code_gate(
    reply: str,
    *,
    interaction_id: Any,
    regenerate: Callable[[str], Any] | None,
    allow_execution: bool,
    timeout: int,
    max_repairs: int,
    targets_fn: Callable[[str], _Targets],
    check_fn: Callable[..., Mapping[str, Any]],
    redact_fn: Callable[[str], str],
    record_unavailable_fn: Callable[[str], None],
    record_failure_fn: Callable[[Any], None],
) -> tuple[str, bool | None, bool]:
    targets = targets_fn(reply)
    if not targets:
        return reply, None, False
    failure_at, all_executed, inconclusive, _skipped = _check_all(
        targets, allow_execution=allow_execution, timeout=timeout, check_fn=check_fn,
        redact_fn=redact_fn, record_unavailable_fn=record_unavailable_fn,
    )
    if failure_at is None:
        return reply, (True if all_executed and not inconclusive else None), False

    language, failure = failure_at
    if regenerate is not None:
        seen = {_digest(targets)}
        for _attempt in range(1, max_repairs + 1):
            left = _remaining()
            if left is not None and left <= 0:
                break  # out of check budget: keep the failure, stop regenerating
            label = language_label(language)
            prompt = (
                "The %s in your previous answer has an error:\n%s\n\n"
                "Return the corrected complete answer with a fixed, working %s."
                % (label, (redact_fn(failure) or "failed its check")[:1200], label)
            )
            try:
                repaired = str(regenerate(prompt) or "")
            except Exception:
                repaired = ""
            repaired_targets = targets_fn(repaired) if repaired else []
            if not repaired_targets:
                break
            digest = _digest(repaired_targets)
            if digest in seen:
                break
            seen.add(digest)
            retry_failure, retry_executed, retry_inconclusive, retry_skipped = _check_all(
                repaired_targets, allow_execution=allow_execution, timeout=timeout,
                check_fn=check_fn, redact_fn=redact_fn,
                record_unavailable_fn=record_unavailable_fn,
            )
            if retry_failure is None:
                if retry_skipped:
                    # Out of check budget before the repair could be re-checked: hand the
                    # repaired answer back unverified (no banner, not a verified repair).
                    return repaired, None, False
                if retry_inconclusive:
                    failure = "%s (repair verification was inconclusive)" % failure
                    break
                return repaired, (True if retry_executed else None), True
            language, failure = retry_failure

    safe_failure = redact_fn(failure) or "failed its check"
    summary = _summary(safe_failure, redact_fn)
    record_failure_fn(interaction_id)
    return (
        "%s\n\nNOT VERIFIED: the %s in this answer has an error (%s)."
        % (reply, language_label(language), summary[:300]),
        False,
        False,
    )


__all__ = ["CHECK_BUDGET_SECONDS", "CheckBudget", "current_budget", "deadline_scope", "run_web_code_gate"]
