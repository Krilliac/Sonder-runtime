"""Tests for the live algorithmic pattern modules.

1. Circuit breaker
2. Token bucket rate limiting
3. Backpressure propagation
"""
from __future__ import annotations

import pytest

from sonder_runtime.domain.circuit_breaker import (
    BreakerConfig,
    BreakerState,
    CircuitBreaker,
)
from sonder_runtime.domain.token_bucket import (
    RateLimited,
    TokenBucket,
)
from sonder_runtime.domain.backpressure import (
    BackpressureChain,
)
from sonder_runtime.domain.fleet_pressure import (
    BAND_CRITICAL,
    BAND_HIGH,
    BAND_LOW,
    BAND_MEDIUM,
)


# ---------------------------------------------------------------------------
# 1. Circuit Breaker
# ---------------------------------------------------------------------------

class TestCircuitBreaker:

    def test_starts_closed(self):
        cb = CircuitBreaker()
        assert cb.state == BreakerState.CLOSED
        assert cb.trip_count == 0

    def test_allows_calls_when_closed(self):
        cb = CircuitBreaker()
        assert cb.before_call(now=0.0) is True

    def test_trips_after_threshold_failures(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=3, window_seconds=60.0))
        for i in range(3):
            cb.record_failure(now=float(i))
        assert cb.state == BreakerState.OPEN
        assert cb.trip_count == 1

    def test_open_rejects_calls(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=2))
        cb.record_failure(now=1.0)
        cb.record_failure(now=2.0)
        assert cb.before_call(now=3.0) is False

    def test_transitions_to_half_open_after_recovery(self):
        cb = CircuitBreaker(BreakerConfig(
            failure_threshold=2, recovery_seconds=10.0
        ))
        cb.record_failure(now=1.0)
        cb.record_failure(now=2.0)
        assert cb.state == BreakerState.OPEN
        assert cb.before_call(now=5.0) is False
        assert cb.before_call(now=13.0) is True
        assert cb.state == BreakerState.HALF_OPEN

    def test_half_open_success_closes(self):
        cb = CircuitBreaker(BreakerConfig(
            failure_threshold=2, recovery_seconds=5.0
        ))
        cb.record_failure(now=1.0)
        cb.record_failure(now=2.0)
        cb.before_call(now=10.0)
        cb.record_success(now=10.0)
        assert cb.state == BreakerState.CLOSED

    def test_half_open_failure_reopens(self):
        cb = CircuitBreaker(BreakerConfig(
            failure_threshold=2, recovery_seconds=5.0
        ))
        cb.record_failure(now=1.0)
        cb.record_failure(now=2.0)
        cb.before_call(now=10.0)
        cb.record_failure(now=10.0)
        assert cb.state == BreakerState.OPEN
        assert cb.trip_count == 2

    def test_recovery_timeout_increases_exponentially(self):
        cb = CircuitBreaker(BreakerConfig(
            failure_threshold=1,
            recovery_seconds=10.0,
            recovery_multiplier=2.0,
            max_recovery_seconds=100.0,
        ))
        cb.record_failure(now=1.0)
        snap1 = cb.snapshot()
        assert snap1.recovery_deadline == 11.0

        cb.before_call(now=12.0)
        cb.record_failure(now=12.0)
        snap2 = cb.snapshot()
        assert snap2.recovery_deadline == 32.0

    def test_failures_outside_window_expire(self):
        cb = CircuitBreaker(BreakerConfig(
            failure_threshold=3, window_seconds=10.0
        ))
        cb.record_failure(now=1.0)
        cb.record_failure(now=2.0)
        cb.record_failure(now=15.0)
        assert cb.state == BreakerState.CLOSED

    def test_reset_clears_state(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=1))
        cb.record_failure(now=1.0)
        assert cb.state == BreakerState.OPEN
        cb.reset()
        assert cb.state == BreakerState.CLOSED
        assert cb.before_call(now=2.0) is True

    def test_snapshot_captures_state(self):
        cb = CircuitBreaker()
        cb.record_success(now=1.0)
        cb.record_failure(now=2.0)
        snap = cb.snapshot()
        assert snap.success_count == 1
        assert snap.consecutive_failures == 1
        assert snap.state == BreakerState.CLOSED


# ---------------------------------------------------------------------------
# 2. Token Bucket Rate Limiting
# ---------------------------------------------------------------------------

class TestTokenBucket:

    def test_initial_tokens_equal_capacity(self):
        tb = TokenBucket(capacity=10, refill_rate=1.0)
        assert tb.tokens == 10.0
        assert tb.capacity == 10.0

    def test_acquire_consumes_token(self):
        tb = TokenBucket(capacity=5, refill_rate=1.0)
        result = tb.try_acquire(now=0.0)
        assert result.allowed is True
        assert result.tokens_remaining == 4.0

    def test_exhausted_bucket_rejects(self):
        tb = TokenBucket(capacity=2, refill_rate=1.0, initial=0.0)
        result = tb.try_acquire(now=0.0)
        assert result.allowed is False
        assert result.retry_after > 0

    def test_refill_over_time(self):
        tb = TokenBucket(capacity=10, refill_rate=2.0, initial=0.0)
        result = tb.try_acquire(now=0.0)
        assert result.allowed is False
        result = tb.try_acquire(now=1.0)
        assert result.allowed is True
        assert result.tokens_remaining == pytest.approx(1.0, abs=0.01)

    def test_refill_caps_at_capacity(self):
        tb = TokenBucket(capacity=5, refill_rate=100.0, initial=3.0)
        result = tb.try_acquire(now=0.0)
        assert result.allowed is True
        result = tb.try_acquire(now=10.0)
        assert result.tokens_remaining == pytest.approx(4.0, abs=0.01)

    def test_acquire_raises_rate_limited(self):
        tb = TokenBucket(capacity=1, refill_rate=1.0, initial=0.0)
        with pytest.raises(RateLimited) as exc_info:
            tb.acquire(now=0.0)
        assert exc_info.value.retry_after > 0

    def test_custom_cost(self):
        tb = TokenBucket(capacity=10, refill_rate=1.0)
        result = tb.try_acquire(cost=5.0, now=0.0)
        assert result.allowed is True
        assert result.tokens_remaining == 5.0

    def test_invalid_capacity_raises(self):
        with pytest.raises(ValueError):
            TokenBucket(capacity=0, refill_rate=1.0)

    def test_invalid_rate_raises(self):
        with pytest.raises(ValueError):
            TokenBucket(capacity=10, refill_rate=0)


# ---------------------------------------------------------------------------
# 8. Backpressure Propagation
# ---------------------------------------------------------------------------

class TestBackpressureChain:

    def test_no_source_admits_all(self):
        chain = BackpressureChain()
        decision = chain.check("any-key")
        assert decision.admitted is True
        assert decision.reason == "no_pressure_source"

    def test_low_pressure_admits(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_LOW)
        decision = chain.check("key-1")
        assert decision.admitted is True
        assert decision.band == BAND_LOW

    def test_critical_pressure_sheds(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_CRITICAL)
        decision = chain.check("key-1")
        assert decision.admitted is False
        assert decision.reason == "critical_shed"

    def test_medium_pressure_probabilistic(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_MEDIUM)
        admitted = sum(1 for i in range(1000) if chain.check(f"key-{i}").admitted)
        assert 500 < admitted < 900, f"expected ~70% admission, got {admitted / 10}%"

    def test_high_pressure_sheds_more(self):
        chain_med = BackpressureChain(pressure_source=lambda: BAND_MEDIUM)
        chain_high = BackpressureChain(pressure_source=lambda: BAND_HIGH)
        med_admitted = sum(1 for i in range(1000) if chain_med.check(f"key-{i}").admitted)
        high_admitted = sum(1 for i in range(1000) if chain_high.check(f"key-{i}").admitted)
        assert med_admitted > high_admitted

    def test_deterministic_for_same_key(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_MEDIUM)
        first = chain.check("stable-key")
        chain2 = BackpressureChain(pressure_source=lambda: BAND_MEDIUM)
        second = chain2.check("stable-key")
        assert first.admitted == second.admitted

    def test_snapshot_tracks_counts(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_LOW)
        chain.check("a")
        chain.check("b")
        snap = chain.snapshot()
        assert snap["admitted"] == 2
        assert snap["shed"] == 0
        assert snap["total"] == 2

    def test_shed_counter_increments(self):
        chain = BackpressureChain(pressure_source=lambda: BAND_CRITICAL)
        chain.check("x")
        assert chain.shed_count == 1
        assert chain.admitted_count == 0
