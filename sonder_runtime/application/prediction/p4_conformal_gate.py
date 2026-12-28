"""Bounded, session-owned empirical prefix calibration for the native P4 gate.

Adapted from Wave-26 ``lane05`` (``p4_conformal_gate.py``). Pure application
module: zero filesystem reads, zero model calls, zero persistence, zero device
APIs, zero ``mmap``. Uses the lower endpoint of the two-sided 95% Wilson score
interval (``z = 1.959963984540054``).

A miss stays in the rolling precision sample and resets ``fresh_support`` while
disarming and invoking ``on_disarm`` synchronously on the very first mismatch.
Native P4 cold/support/conformal vetoes remain mandatory.
"""
from __future__ import annotations

import hashlib
import math
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

HintMode = Literal["shadow", "live"]
_HINTS = {"implement": "ctx_pack", "test": "test_impact", "review": "ctx_pack"}
WILSON_Z_95 = 1.959963984540054


class CalibrationRefused(ValueError):
    """A sanitized fail-closed calibration error."""


def _integer(value: int, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value < 2**63


def _hex(value: str) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def wilson_lower_bound(successes: int, support: int) -> float:
    """Two-sided 95% Wilson score lower bound (``z = 1.959963984540054``)."""
    if not _integer(successes) or not _integer(support) or successes > support:
        raise ValueError("invalid binomial counts")
    if support == 0:
        return 0.0
    p = successes / support
    z2 = WILSON_Z_95 * WILSON_Z_95
    num = (
        p
        + z2 / (2.0 * support)
        - WILSON_Z_95 * math.sqrt((p * (1.0 - p) + z2 / (4.0 * support)) / support)
    )
    return max(0.0, num / (1.0 + z2 / support))


@dataclass(frozen=True, slots=True)
class CalibrationBinding:
    """Immutable authenticated session binding; rotation clears pending evidence."""

    scope_sha256: str
    model_id: str
    tokenizer_id: str
    template_id: str
    selection_epoch: int
    policy_epoch: int

    def __post_init__(self) -> None:
        if (
            not _hex(self.scope_sha256)
            or any(
                type(v) is not str or not v or len(v) > 256
                for v in (self.model_id, self.tokenizer_id, self.template_id)
            )
            or not _integer(self.selection_epoch)
            or not _integer(self.policy_epoch)
        ):
            raise ValueError("invalid calibration binding")

    @property
    def fingerprint(self) -> str:
        values = (
            self.scope_sha256,
            self.model_id,
            self.tokenizer_id,
            self.template_id,
            str(self.selection_epoch),
            str(self.policy_epoch),
        )
        raw = b"p4-calibration-binding/1\0" + b"".join(
            str(len(v.encode("utf-8"))).encode("ascii") + b":" + v.encode("utf-8")
            for v in values
        )
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class P4Signal:
    """Unrounded native P4 evidence captured before the next foreground turn."""

    action: str
    confidence: float
    native_hint: str | None
    cold: bool
    proactive_allowed: bool
    source: str = "P4"

    @property
    def eligible(self) -> bool:
        return (
            type(self.action) is str
            and self.action in _HINTS
            and type(self.native_hint) is str
            and self.native_hint == _HINTS[self.action]
            and type(self.confidence) in (int, float)
            and math.isfinite(self.confidence)
            and 0.975 <= self.confidence <= 1.0
            and self.cold is False
            and self.proactive_allowed is True
            and type(self.source) is str
            and self.source == "P4"
        )


@dataclass(frozen=True, slots=True)
class CalibrationSnapshot:
    """Immutable digest-only evidence snapshot from the rolling Wilson ledger."""

    armed: bool
    support: int
    successes: int
    fresh_support: int
    lower_bound: float
    empirical_precision: float
    calibration_id: str
    generation: int
    reason: str
    pending_turn: int | None

    @property
    def fdr_upper_bound(self) -> float:
        return 1.0 - self.lower_bound


@dataclass(frozen=True, slots=True)
class _Prediction:
    turn: int
    revision: int
    prefix_sha256: str
    prefix_bytes: int
    signal: P4Signal
    observed_at_ms: int
    mode: HintMode


class P4ConformalCalibrationGate:
    """Single-owner rolling Wilson 95% LCB ledger with synchronous 1-miss disarm."""

    def __init__(
        self,
        binding: CalibrationBinding,
        *,
        window_size: int = 1024,
        min_support: int = 256,
        threshold: float = 0.975,
        max_age_ms: int | None = None,
        max_pending_ms: int | None = None,
        max_label_age_s: float = 300.0,
        pending_ttl_s: float = 60.0,
        on_disarm: Callable[[int, str], None] | None = None,
    ) -> None:
        if max_age_ms is None:
            if (
                isinstance(max_label_age_s, bool)
                or not isinstance(max_label_age_s, (int, float))
                or not math.isfinite(max_label_age_s)
                or max_label_age_s <= 0
            ):
                raise ValueError("invalid max_label_age_s")
            max_age_ms = max(1, int(round(max_label_age_s * 1000.0)))
        if max_pending_ms is None:
            if (
                isinstance(pending_ttl_s, bool)
                or not isinstance(pending_ttl_s, (int, float))
                or not math.isfinite(pending_ttl_s)
                or pending_ttl_s <= 0
            ):
                raise ValueError("invalid pending_ttl_s")
            max_pending_ms = max(1, int(round(pending_ttl_s * 1000.0)))
        if (
            type(binding) is not CalibrationBinding
            or not _integer(window_size, 1)
            or window_size > 65_536
            or not _integer(min_support, 1)
            or min_support > window_size
            or type(threshold) not in (int, float)
            or not math.isfinite(threshold)
            or not 0.975 <= threshold <= 1.0
            or not _integer(max_age_ms, 1)
            or not _integer(max_pending_ms, 1)
            or max_pending_ms > max_age_ms
            or (on_disarm is not None and not callable(on_disarm))
        ):
            raise ValueError("invalid calibration configuration")
        self._binding = binding
        self._fingerprint = binding.fingerprint
        self._owner = threading.get_ident()
        self._lock = threading.RLock()
        self._window = window_size
        self._minimum = min_support
        self._threshold = float(threshold)
        self._max_age = max_age_ms
        self._max_pending = max_pending_ms
        self._callback = on_disarm
        self._callback_failed = False
        self._calling = False
        self._rows: deque[tuple[int, bool]] = deque()
        self._successes = 0
        self._fresh = 0
        self._pending: _Prediction | None = None
        self._last_time = -1
        self._last_prediction_turn = -1
        self._last_revision = -1
        self._last_prefix_sha256 = ""
        self._last_prefix_bytes = 0
        self._last_foreground_turn = -1
        self._serial = 0
        self._generation = 1
        self._armed = False
        self._reason = "insufficient_support"

    @property
    def binding(self) -> CalibrationBinding:
        return self._binding

    def _check_owner(self) -> None:
        if threading.get_ident() != self._owner or self._calling:
            raise CalibrationRefused("calibration owner unavailable")

    def rotate_binding(self, new_binding: CalibrationBinding) -> None:
        """Rotate to a new authenticated binding, clearing ledger and revoking synchronously."""
        self._check_owner()
        if type(new_binding) is not CalibrationBinding:
            raise ValueError("invalid calibration binding")
        if new_binding.fingerprint == self._fingerprint:
            return
        self._binding = new_binding
        self._fingerprint = new_binding.fingerprint
        self._rows.clear()
        self._successes = 0
        self._pending = None
        self._last_prediction_turn = -1
        self._last_revision = -1
        self._last_prefix_sha256 = ""
        self._last_prefix_bytes = 0
        self._last_foreground_turn = -1
        self._trip("binding_rotated")

    def set_disarm_callback(self, callback: Callable[[int, str], None]) -> None:
        """Attach the owner-thread revoke callback once, before admitting a live hint."""
        self._check_owner()
        if not callable(callback) or self._callback is not None:
            raise CalibrationRefused("disarm callback already bound or invalid")
        self._callback = callback

    def _trip(self, reason: str) -> None:
        with self._lock:
            self._armed = False
            self._fresh = 0
            self._generation += 1
            self._serial += 1
            self._reason = reason
            generation = self._generation
        if self._callback is not None:
            self._calling = True
            try:
                self._callback(generation, reason)
            except Exception:
                with self._lock:
                    self._callback_failed = True
                    self._reason = "revocation_failed"
                raise CalibrationRefused("calibration revocation failed") from None
            finally:
                self._calling = False

    def _score(self, matched: bool, now_ms: int) -> None:
        with self._lock:
            self._rows.append((now_ms, matched))
            self._successes += int(matched)
            self._serial += 1
            if len(self._rows) > self._window:
                self._successes -= int(self._rows.popleft()[1])
            if matched:
                self._fresh = min(self._fresh + 1, len(self._rows))
        if not matched:
            self._trip("prefix_miss")

    def _recompute(self) -> None:
        was_armed = self._armed
        lower = wilson_lower_bound(self._successes, len(self._rows))
        self._armed = (
            not self._callback_failed
            and len(self._rows) >= self._minimum
            and self._fresh >= self._minimum
            and lower >= self._threshold
        )
        if self._armed:
            self._reason = "armed"
        elif was_armed:
            self._trip("evidence_expired")

    def _advance(self, now_ms: int) -> None:
        self._check_owner()
        if not _integer(now_ms) or now_ms < self._last_time:
            self._pending = None
            self._trip("clock_invalid")
            raise CalibrationRefused("invalid calibration clock")
        self._last_time = now_ms
        while self._rows and now_ms - self._rows[0][0] > self._max_age:
            self._successes -= int(self._rows.popleft()[1])
            self._serial += 1
        self._fresh = min(self._fresh, len(self._rows))
        if (
            self._pending is not None
            and now_ms - self._pending.observed_at_ms > self._max_pending
        ):
            self._pending = None
            self._score(False, now_ms)
        self._recompute()

    def _snapshot(self) -> CalibrationSnapshot:
        n = len(self._rows)
        lower = wilson_lower_bound(self._successes, n)
        evidence = (
            f"p4-prefix-wilson/1|{self._fingerprint}|{self._generation}|"
            f"{self._serial}|{n}|{self._successes}|{self._fresh}|"
            f"{self._window}|{self._minimum}|{self._threshold!r}|"
            f"{self._max_age}|{self._max_pending}"
        )
        return CalibrationSnapshot(
            self._armed,
            n,
            self._successes,
            self._fresh,
            lower,
            self._successes / n if n else 0.0,
            hashlib.sha256(evidence.encode("ascii")).hexdigest(),
            self._generation,
            self._reason,
            self._pending.turn if self._pending is not None else None,
        )

    def snapshot(self, now_ms: int) -> CalibrationSnapshot:
        self._advance(now_ms)
        return self._snapshot()

    def peek_status(self) -> dict[str, object]:
        """Return read-only, non-mutating, content-free calibration state."""
        with self._lock:
            n = len(self._rows)
            successes = self._successes
            fresh = self._fresh
            armed = self._armed
            reason = self._reason
            minimum = self._minimum
            window = self._window
            threshold = self._threshold
            generation = self._generation
            pending_turn = self._pending.turn if self._pending is not None else None
            scope_prefix = self._binding.scope_sha256[:12]
        lower = wilson_lower_bound(successes, n)
        return {
            "armed": armed,
            "reason": reason,
            "support": n,
            "successes": successes,
            "fresh_support": fresh,
            "min_support": minimum,
            "window_size": window,
            "threshold": threshold,
            "lower_bound": lower,
            "fdr_upper_bound": 1.0 - lower,
            "empirical_precision": (successes / n) if n else 0.0,
            "generation": generation,
            "pending_turn": pending_turn,
            "scope_sha256_prefix": scope_prefix,
        }

    def invalidate(self, reason: str = "host_invalidation") -> None:
        """Drop pending evidence and require fresh support; existing misses stay recorded."""
        self._check_owner()
        del reason
        self._pending = None
        self._trip("host_invalidation")

    def record_prediction(
        self,
        *,
        turn: int,
        revision: int,
        prefix_sha256: str,
        prefix_bytes: int,
        signal: P4Signal,
        now_ms: int,
        mode: HintMode = "shadow",
    ) -> bool:
        """Record one next-turn prediction before its actual foreground prefix is known."""
        self._advance(now_ms)
        if (
            not _integer(turn)
            or not _integer(revision, 1)
            or not _hex(prefix_sha256)
            or not _integer(prefix_bytes, 1)
            or prefix_bytes > 1_000_000
            or mode not in ("shadow", "live")
            or type(signal) is not P4Signal
            or not signal.eligible
        ):
            self._pending = None
            self._trip("invalid_prediction")
            return False
        pending = self._pending
        if pending is not None and turn == pending.turn:
            if (
                revision == pending.revision
                and prefix_sha256 == pending.prefix_sha256
                and prefix_bytes == pending.prefix_bytes
                and signal == pending.signal
                and (mode == pending.mode or (mode == "shadow" and pending.mode == "live"))
            ):
                return not self._callback_failed
            self._pending = None
            self._trip("prediction_replay")
            return False
        if (
            turn <= max(self._last_prediction_turn, self._last_foreground_turn)
            or revision < self._last_revision
            or (
                revision == self._last_revision
                and (
                    prefix_sha256 != self._last_prefix_sha256
                    or prefix_bytes != self._last_prefix_bytes
                )
            )
        ):
            self._pending = None
            self._trip("prediction_replay")
            return False
        if pending is not None:
            self._pending = None
            self._score(False, now_ms)
        self._recompute()
        if self._callback_failed or (mode == "live" and not self._armed):
            return False
        self._pending = _Prediction(
            turn, revision, prefix_sha256, prefix_bytes, signal, now_ms, mode
        )
        self._last_prediction_turn, self._last_revision = turn, revision
        self._last_prefix_sha256, self._last_prefix_bytes = prefix_sha256, prefix_bytes
        return True

    def observe_foreground(
        self,
        *,
        turn: int,
        prefix_sha256: str,
        prefix_bytes: int,
        now_ms: int,
    ) -> CalibrationSnapshot:
        """Pair the independently hashed actual prefix with exactly one prior forecast."""
        self._advance(now_ms)
        if (
            not _integer(turn)
            or turn <= self._last_foreground_turn
            or not _hex(prefix_sha256)
            or not _integer(prefix_bytes, 1)
            or prefix_bytes > 1_000_000
        ):
            self._pending = None
            self._trip("invalid_foreground")
            return self._snapshot()
        self._last_foreground_turn = turn
        pending = self._pending
        if pending is not None:
            self._pending = None
            matched = (
                turn == pending.turn
                and prefix_sha256 == pending.prefix_sha256
                and prefix_bytes == pending.prefix_bytes
            )
            self._score(matched, now_ms)
        self._recompute()
        return self._snapshot()

    def promote_pending_live(self, *, turn: int, revision: int) -> bool:
        """Mark an accepted transport hint without changing its original label or age."""
        self._check_owner()
        pending = self._pending
        if (
            not _integer(turn)
            or not _integer(revision, 1)
            or pending is None
            or pending.turn != turn
            or pending.revision != revision
            or not self._armed
            or self._callback_failed
        ):
            self._trip("live_promotion_refused")
            return False
        if pending.mode == "live":
            return True
        self._pending = _Prediction(
            pending.turn,
            pending.revision,
            pending.prefix_sha256,
            pending.prefix_bytes,
            pending.signal,
            pending.observed_at_ms,
            "live",
        )
        return True


__all__ = [
    "WILSON_Z_95",
    "CalibrationBinding",
    "CalibrationRefused",
    "CalibrationSnapshot",
    "HintMode",
    "P4ConformalCalibrationGate",
    "P4Signal",
    "wilson_lower_bound",
]
