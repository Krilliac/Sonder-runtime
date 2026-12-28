"""Opt-in, P4-authorized KV prefix hints for an already staged session prefix.

Adapted from Wave-24 ``lane05`` (``kv_prefix_prewarm_hook.py``). Pure application
module: zero filesystem reads, zero model execution, zero adapter imports.
Strictly ``P4``-gated (``confidence >= 0.975``, ``calibrated_precision >= 0.975``,
``fdr_upper_bound < 0.025``); disarms fail-closed whenever calibration evidence
is ``None``, stale, passive ``P6``, or foreign scope. Emits ONLY the redacted
metadata envelope ``sonder.runtime.kv_prefix_hint/1``.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from sonder_runtime.application.ports.speculative_turn_prepacker import (
    PackScope,
    PreparedPrefix,
    RedactionPolicy,
    Selection,
    SpeculativeTurnPrepackerPort,
)
from sonder_runtime.application.prediction.p4_conformal_gate import (
    CalibrationBinding,
    CalibrationSnapshot,
    P4ConformalCalibrationGate,
    P4Signal,
)

KV_PREFIX_HINT_SCHEMA = "sonder.runtime.kv_prefix_hint/1"
KV_PREFIX_REVOKE_SCHEMA = "sonder.runtime.kv_prefix_revoke/1"
KV_PREFIX_REVOKE_MAX_BYTES = 512
KV_PREFIX_HOOK_EVENT = "when_idle_prewarm_prefix"
_HINTS = {"implement": "ctx_pack", "test": "test_impact", "review": "ctx_pack"}
_P4_MIN_CONFIDENCE = 0.975
_P4_MIN_PRECISION = 0.975
_P4_MAX_FDR_EXCLUSIVE = 0.025


def _digest(value: object) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def scope_sha256(scope: PackScope) -> str:
    """Collision-separated identity, never a permission grant by itself."""
    return _digest(["scope/1", scope.account, scope.project, scope.session, scope.prefix_identity])


def principal_sha256_for(account: str) -> str:
    """Collision-separated principal digest matching ``NextPromptKvPrefixHook``."""
    return _digest(["principal/1", account])


def build_canonical_kv_prefix_revoke_json(
    *,
    principal_sha256: str,
    scope_sha256: str,
    minimum_generation: int,
) -> str:
    """Serialize exact sorted-key canonical ``sonder.runtime.kv_prefix_revoke/1`` JSON.

    Matches Sonder-Inference's allocation-free ``kv_hint::ParseCanonicalRevoke``
    byte-for-byte: compact ASCII JSON, zero whitespace, ``<= 512`` bytes,
    lowercase 64-hex digests, and exact ``int`` generation in ``[1, 2**63 - 1]``.
    """
    if type(principal_sha256) is not str or not _hex(principal_sha256):
        raise ValueError("principal_sha256 must be a 64-character lowercase hex digest")
    if type(scope_sha256) is not str or not _hex(scope_sha256):
        raise ValueError("scope_sha256 must be a 64-character lowercase hex digest")
    if not _integer(minimum_generation, 1):
        raise ValueError("minimum_generation must be an int in [1, 2**63 - 1]")
    raw = json.dumps(
        {
            "minimum_generation": minimum_generation,
            "principal_sha256": principal_sha256,
            "schema": KV_PREFIX_REVOKE_SCHEMA,
            "scope_sha256": scope_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    if len(raw.encode("ascii")) > KV_PREFIX_REVOKE_MAX_BYTES:
        raise ValueError("canonical kv prefix revoke JSON exceeds 512 bytes")
    return raw


def _hex(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _integer(value: int, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value < 2**63


def _probability(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and 0.0 <= fval <= 1.0


@dataclass(frozen=True, slots=True)
class P4Decision:
    """Trusted host evidence from the calibrated P4 proactive gate only."""

    action: str
    confidence: float | None
    calibrated_precision: float | None
    fdr_upper_bound: float | None
    calibration_id: str | None
    scope_sha256: str
    selection_epoch: int
    policy_epoch: int
    revision: int
    observed_at_ms: int
    proactive_allowed: bool
    calibration_valid: bool
    prefetch_hint: str | None
    source: str = "P4"


@dataclass(frozen=True, slots=True)
class FleetPressure:
    """One trusted, atomic admission sample, with no cached 'low' inference."""

    band: str
    gateway_idle: bool
    foreground_streams: int
    active_model_calls: int
    sampled_at_ms: int
    epoch: int = 0


class FleetPressureSource(Protocol):
    """Host-owned adapter for pressure plus actual foreground admission state."""

    def __call__(self) -> FleetPressure: ...


@dataclass(frozen=True, slots=True)
class KvPrefixHint:
    """Immutable, principal-scoped metadata. Contains no prefix body or path."""

    principal_sha256: str
    scope_sha256: str
    prefix_sha256: str
    shared_byte_len: int
    estimated_shared_tokens: int
    slot_hint: int
    ttl_ms: int
    selection_epoch: int
    policy_epoch: int
    revision: int
    calibration_sha256: str
    generation: int
    hint_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": KV_PREFIX_HINT_SCHEMA,
            "principal_sha256": self.principal_sha256,
            "scope_sha256": self.scope_sha256,
            "prefix_sha256": self.prefix_sha256,
            "shared_byte_len": self.shared_byte_len,
            "estimated_shared_tokens": self.estimated_shared_tokens,
            "slot_hint": self.slot_hint,
            "ttl_ms": self.ttl_ms,
            "selection_epoch": self.selection_epoch,
            "policy_epoch": self.policy_epoch,
            "revision": self.revision,
            "calibration_sha256": self.calibration_sha256,
            "generation": self.generation,
            "hint_id": self.hint_id,
            "mode": "pin_existing_only",
        }

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )


class KvPrefixSink(Protocol):
    """SI checkpoint boundary, with bounded expiry and foreground preemption."""

    def try_pin(self, hint: KvPrefixHint) -> bool: ...

    def revoke(self, scope_sha256: str, generation: int) -> None: ...


def _clock_ms() -> int:
    return time.monotonic_ns() // 1_000_000


class NextPromptKvPrefixHook:
    """One session's bounded, opt-in hook, confined to its creation thread."""

    def __init__(
        self,
        scope: PackScope,
        prepacker: SpeculativeTurnPrepackerPort,
        pressure: FleetPressureSource,
        sink: KvPrefixSink,
        *,
        clock_ms: Callable[[], int] = _clock_ms,
        ttl_ms: int = 15_000,
        min_interval_ms: int = 1_000,
        max_sample_age_ms: int = 250,
        max_decision_age_ms: int = 1_000,
        slot_count: int = 8,
        generation: int = 1,
        gate: P4ConformalCalibrationGate | None = None,
    ) -> None:
        if (
            not _integer(ttl_ms, 1)
            or ttl_ms > 15_000
            or not _integer(min_interval_ms, 1)
            or not _integer(max_sample_age_ms, 1)
            or max_sample_age_ms > 1_000
            or not _integer(max_decision_age_ms, 1)
            or max_decision_age_ms > 15_000
            or not _integer(slot_count, 1)
            or slot_count > 64
            or not _integer(generation, 1)
        ):
            raise ValueError("invalid hook limits")
        self._scope = scope
        self._scope_hash = scope_sha256(scope)
        self._principal_hash = _digest(["principal/1", scope.account])
        self._prepacker = prepacker
        self._pressure = pressure
        self._sink = sink
        self._clock = clock_ms
        self._ttl = ttl_ms
        self._interval = min_interval_ms
        self._sample_age = max_sample_age_ms
        self._decision_age = max_decision_age_ms
        self._slots = slot_count
        self._generation = generation
        self._owner = threading.get_ident()
        self._enabled = False
        self._sending = False
        self._evaluating = False
        self._revoked = False
        self._active: KvPrefixHint | None = None
        self._next = 0
        self._last_clock = 0
        self._epochs: tuple[int, int] | None = None
        self._gate: P4ConformalCalibrationGate | None = None
        self._candidate: tuple[int, int, str, int, P4Signal] | None = None
        self._candidate_time = 0
        if gate is not None:
            if gate.binding.scope_sha256 != self._scope_hash:
                raise PermissionError("calibration scope mismatch")
            self._gate = gate
            gate.set_disarm_callback(self._calibration_disarmed)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def principal_sha256(self) -> str:
        return self._principal_hash

    @property
    def scope_sha256(self) -> str:
        return self._scope_hash

    def status_summary(self) -> dict[str, object]:
        """Return read-only, non-probing, content-free hook and calibration state."""
        self._check_owner()
        active = self._active
        revoked = self._revoked
        if active is not None:
            lease_state = "pinned"
        elif revoked:
            lease_state = "revoked"
        else:
            lease_state = "idle"
        gate = self._gate
        calibration: dict[str, object] | None = None
        if gate is not None:
            peek = getattr(gate, "peek_status", None)
            if callable(peek):
                raw_cal = peek()
                if isinstance(raw_cal, dict):
                    calibration = dict(raw_cal)
        return {
            "enabled": self._enabled,
            "lease_state": lease_state,
            "generation": self._generation,
            "scope_sha256_prefix": self._scope_hash[:12],
            "has_gate": gate is not None,
            "calibration": calibration,
        }

    def _check_owner(self, scope: PackScope | None = None) -> None:
        if threading.get_ident() != self._owner or (scope is not None and scope != self._scope):
            raise PermissionError("hook owner mismatch")
        if self._sending:
            raise RuntimeError("hook dispatch in progress")

    def revoke_now(self, scope: PackScope) -> None:
        """Explicitly disarm and revoke generation (logout, foreground takeover, policy rotation)."""
        self._check_owner(scope)
        self._enabled = False
        self._candidate = None
        if self._gate is not None:
            before = self._generation
            self._gate.invalidate()
            if before == self._generation:
                self._revoke(force=True)
            return
        self._revoke(force=True)

    def _calibration_disarmed(self, generation: int, reason: str) -> None:
        """Gate disarm callback runs synchronously on the shared owner thread."""
        del generation, reason
        self._check_owner()
        self._revoke(force=True)

    def observe_foreground(
        self,
        *,
        turn: int,
        prefix_sha256: str,
        prefix_bytes: int,
        now_ms: int | None = None,
    ) -> CalibrationSnapshot | None:
        """Independently settle the actual next-turn prefix hash before foreground consumption."""
        self._check_owner()
        self._candidate = None
        sample: CalibrationSnapshot | None = None
        if self._gate is not None:
            sample = self._gate.observe_foreground(
                turn=turn,
                prefix_sha256=prefix_sha256,
                prefix_bytes=prefix_bytes,
                now_ms=self._clock() if now_ms is None else now_ms,
            )
        # Foreground admission always ends the speculative lease even on a hit.
        if self._active is not None or not self._revoked:
            self._revoke()
        return sample

    def invalidate(self, reason: str = "host_invalidation") -> None:
        """Revoke after host policy, scope, formatting or model changes."""
        self._check_owner()
        if self._gate is not None:
            self._gate.invalidate(reason)
        self._candidate = None
        self._revoke()

    def rotate_calibration_binding(self, new_binding: CalibrationBinding) -> None:
        """Rotate the opt-in gate binding, clearing pending evidence and revoking."""
        self._check_owner()
        if new_binding.scope_sha256 != self._scope_hash:
            raise PermissionError("calibration scope mismatch")
        self._candidate = None
        if self._gate is not None:
            self._gate.rotate_binding(new_binding)
        self._revoke()

    def _revoke(self, *, force: bool = False) -> None:
        if self._revoked and not force:
            return
        self._active = None
        self._generation += 1
        sending, self._sending = self._sending, True
        self._revoked = False
        try:
            revoke_hint = getattr(self._sink, "revoke_hint", None)
            if callable(revoke_hint):
                revoke_hint(
                    principal_sha256=self._principal_hash,
                    scope_sha256=self._scope_hash,
                    minimum_generation=max(1, self._generation),
                )
            else:
                self._sink.revoke(self._scope_hash, self._generation)
            self._revoked = True
        except Exception:
            self._enabled = False
            raise
        finally:
            self._sending = sending

    def command(self, command: str, scope: PackScope) -> str:
        """Parse the exact opt-in recipe after host operator authentication."""
        self._check_owner(scope)
        parts = command.split()
        if len(parts) == 4 and parts[0] == "/hooks" and parts[1] == "add" and parts[3] == KV_PREFIX_HOOK_EVENT:
            self._enabled = True
            return f"{parts[2]} enabled for {KV_PREFIX_HOOK_EVENT}"
        if len(parts) == 3 and parts[0] == "/hooks" and parts[1] == "remove":
            self._enabled = False
            self._revoke(force=True)
            return f"{parts[2]} removed"
        if parts == ["/hooks", "list"]:
            return f"kvpin {KV_PREFIX_HOOK_EVENT}" if self._enabled else "no hooks"
        if len(parts) == 3 and parts[0] == "/hooks" and parts[1] == "explain":
            return (
                "P4 calibrated confidence and precision >= 0.975 with FDR < 0.025. "
                "Fresh NORMAL idle admission and current staged prefix required. "
                "Pin existing checkpoint only. TTL <= 15000 ms."
            )
        raise ValueError("unsupported hook command")

    def _idle(self, sample: FleetPressure, now: int) -> bool:
        return (
            type(sample) is FleetPressure
            and sample.band in ("NORMAL", "low")
            and sample.gateway_idle is True
            and type(sample.foreground_streams) is int
            and sample.foreground_streams == 0
            and type(sample.active_model_calls) is int
            and sample.active_model_calls == 0
            and _integer(sample.sampled_at_ms)
            and _integer(sample.epoch)
            and 0 <= now - sample.sampled_at_ms <= self._sample_age
        )

    def _p4(
        self,
        decision: object,
        prefix: PreparedPrefix,
        selection: Selection,
        policy: RedactionPolicy,
        now: int,
    ) -> bool:
        if not isinstance(decision, P4Decision):
            return False
        if self._gate is not None:
            calibration = self._gate.snapshot(now)
            if (
                not calibration.armed
                or decision.calibration_id != calibration.calibration_id
                or decision.calibrated_precision != calibration.lower_bound
            ):
                return False
        if (
            decision.source != "P4"
            or decision.proactive_allowed is not True
            or decision.calibration_valid is not True
            or type(decision.action) is not str
            or decision.action not in _HINTS
            or _HINTS[decision.action] != decision.prefetch_hint
        ):
            return False
        if (
            decision.confidence is None
            or decision.calibrated_precision is None
            or decision.fdr_upper_bound is None
            or decision.calibration_id is None
        ):
            return False
        return (
            _probability(decision.confidence)
            and float(decision.confidence) >= _P4_MIN_CONFIDENCE
            and _probability(decision.calibrated_precision)
            and float(decision.calibrated_precision) >= _P4_MIN_PRECISION
            and _probability(decision.fdr_upper_bound)
            and float(decision.fdr_upper_bound) < _P4_MAX_FDR_EXCLUSIVE
            and type(decision.calibration_id) is str
            and 1 <= len(decision.calibration_id) <= 128
            and decision.scope_sha256 == self._scope_hash
            and _integer(decision.selection_epoch)
            and decision.selection_epoch == selection.epoch
            and _integer(decision.policy_epoch)
            and decision.policy_epoch == policy.epoch
            and _integer(decision.revision)
            and decision.revision == prefix.revision
            and _integer(decision.observed_at_ms)
            and 0 <= now - decision.observed_at_ms <= self._decision_age
        )

    def when_idle(
        self,
        selection: Selection,
        policy: RedactionPolicy,
        decision: object,
        *,
        turn: int | None = None,
    ) -> KvPrefixHint | None:
        """Perform no file reads and no model execution, including all declines."""
        self._check_owner()
        if self._evaluating or not self._enabled:
            return None
        self._evaluating = True
        try:
            if self._gate is not None and isinstance(decision, P4Signal):
                if turn is None:
                    self._revoke_if_active()
                    return None
                return self._calibrated_evaluate(selection, policy, decision, turn)
            if self._gate is not None and not isinstance(decision, P4Signal):
                self._revoke_if_active()
                return None
            return self._evaluate(selection, policy, decision)
        finally:
            self._evaluating = False

    def _revoke_if_active(self) -> None:
        """Actively revoke any pinned live hint so it cannot linger until TTL (S-KV-STALE-HINT)."""
        if self._active is not None:
            self._revoke(force=True)

    def _calibrated_evaluate(
        self,
        selection: Selection,
        policy: RedactionPolicy,
        signal: P4Signal,
        turn: int,
    ) -> KvPrefixHint | None:
        assert self._gate is not None
        now = self._clock()
        binding = self._gate.binding
        if (
            binding.scope_sha256 != self._scope_hash
            or binding.selection_epoch != selection.epoch
            or binding.policy_epoch != policy.epoch
        ):
            self.invalidate("authorization_changed")
            return None
        prefix = self._prepacker.current_prefix(self._scope, selection, policy)
        if prefix is None:
            self.invalidate("prefix_invalidated")
            return None
        self._gate.snapshot(now)
        if type(signal) is not P4Signal or not signal.eligible or not _integer(turn):
            self.invalidate("invalid_signal")
            return None
        candidate = (
            turn,
            prefix.revision,
            prefix.prefix_sha256,
            prefix.wire_length,
            signal,
        )
        if candidate != self._candidate:
            if not self._gate.record_prediction(
                turn=turn,
                revision=prefix.revision,
                prefix_sha256=prefix.prefix_sha256,
                prefix_bytes=prefix.wire_length,
                signal=signal,
                now_ms=now,
                mode="shadow",
            ):
                self._candidate = None
                self._revoke()
                return None
            self._candidate = candidate
            self._candidate_time = now
        snapshot = self._gate.snapshot(now)
        if (
            not snapshot.armed
            or snapshot.pending_turn != turn
            or now - self._candidate_time > self._decision_age
        ):
            self._revoke()
            return None
        decision = P4Decision(
            action=signal.action,
            confidence=signal.confidence,
            calibrated_precision=snapshot.lower_bound,
            fdr_upper_bound=1.0 - snapshot.lower_bound,
            calibration_id=snapshot.calibration_id,
            scope_sha256=self._scope_hash,
            selection_epoch=selection.epoch,
            policy_epoch=policy.epoch,
            revision=prefix.revision,
            observed_at_ms=self._candidate_time,
            proactive_allowed=signal.proactive_allowed,
            calibration_valid=snapshot.armed,
            prefetch_hint=signal.native_hint,
        )
        hint = self._evaluate(selection, policy, decision)
        if hint is not None and not self._gate.promote_pending_live(
            turn=turn,
            revision=prefix.revision,
        ):
            self._revoke()
            return None
        return hint

    def _evaluate(
        self, selection: Selection, policy: RedactionPolicy, decision: object
    ) -> KvPrefixHint | None:
        initial = self._generation
        now = self._clock()
        if not _integer(now) or now < self._last_clock:
            self._enabled = False
            self._revoke()
            return None
        self._last_clock = now
        if not self._enabled or self._generation != initial:
            self._revoke_if_active()
            return None
        epochs = (selection.epoch, policy.epoch)
        if self._epochs is not None and epochs != self._epochs:
            self._revoke()
        self._epochs = epochs
        generation = self._generation
        prefix = self._prepacker.current_prefix(self._scope, selection, policy)
        if prefix is None:
            self._revoke()
            return None
        if (
            not self._p4(decision, prefix, selection, policy, now)
            or not prefix.wire_length
            or not _hex(prefix.prefix_sha256)
            or not _integer(prefix.estimated_shared_tokens, 1)
            or not _integer(prefix.revision)
        ):
            self._revoke_if_active()
            return None
        assert isinstance(decision, P4Decision) and decision.calibration_id is not None
        try:
            sample = self._pressure()
        except Exception:
            self._revoke_if_active()
            return None
        sampled_now = self._clock()
        if (
            not self._enabled
            or self._generation != generation
            or not _integer(sampled_now)
            or sampled_now < now
            or not self._idle(sample, sampled_now)
        ):
            self._revoke_if_active()
            return None
        if sampled_now < self._next:
            return None
        slot = int(_digest([self._scope_hash, prefix.prefix_sha256])[:8], 16) % self._slots
        cal_hash = _digest([decision.calibration_id])
        metadata: list[object] = [
            KV_PREFIX_HINT_SCHEMA,
            self._principal_hash,
            self._scope_hash,
            prefix.prefix_sha256,
            prefix.wire_length,
            prefix.estimated_shared_tokens,
            selection.epoch,
            policy.epoch,
            prefix.revision,
            cal_hash,
            self._ttl,
            slot,
            self._generation,
        ]
        hint_id = _digest(metadata)
        if self._active is not None and self._active.hint_id == hint_id:
            return None
        hint = KvPrefixHint(
            self._principal_hash,
            self._scope_hash,
            prefix.prefix_sha256,
            prefix.wire_length,
            prefix.estimated_shared_tokens,
            slot,
            self._ttl,
            selection.epoch,
            policy.epoch,
            prefix.revision,
            cal_hash,
            self._generation,
            hint_id,
        )
        try:
            latest_sample = self._pressure()
        except Exception:
            self._revoke_if_active()
            return None
        dispatch_now = self._clock()
        if (
            not self._enabled
            or self._generation != generation
            or not _integer(dispatch_now)
            or dispatch_now < sampled_now
            or not self._idle(latest_sample, dispatch_now)
            or latest_sample.epoch != sample.epoch
            or not self._p4(decision, prefix, selection, policy, dispatch_now)
        ):
            self._revoke_if_active()
            return None
        latest = self._prepacker.current_prefix(self._scope, selection, policy)
        if latest is not prefix:
            self._revoke()
            return None
        self._next = dispatch_now + self._interval
        self._sending = True
        self._revoked = False
        try:
            accepted = self._sink.try_pin(hint)
        except Exception:
            self._revoke()
            return None
        finally:
            self._sending = False
        if accepted is not True:
            self._revoke_if_active()
            return None
        self._active = hint
        self._last_clock = dispatch_now
        return hint


__all__ = [
    "KV_PREFIX_HINT_SCHEMA",
    "KV_PREFIX_HOOK_EVENT",
    "KV_PREFIX_REVOKE_MAX_BYTES",
    "KV_PREFIX_REVOKE_SCHEMA",
    "FleetPressure",
    "FleetPressureSource",
    "KvPrefixHint",
    "KvPrefixSink",
    "NextPromptKvPrefixHook",
    "P4Decision",
    "build_canonical_kv_prefix_revoke_json",
    "principal_sha256_for",
    "scope_sha256",
]
