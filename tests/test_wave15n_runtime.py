"""Wave-15N runtime hardening, calibration, W2 profile, wire-seam & Wave-10 orphan tests.

Covers:
Group A — All 6 Wave-26 lane01 Daybreak fixes:
  1. S-KV-CROSS-SCOPE (foreign explain/list/remove/add cannot leak or revoke)
  2. S-EFFECT-VERIFY-RACE (single lock + single BEGIN IMMEDIATE transaction)
  3. S-KV-STALE-HINT (active pin revoked on P6/stale/pressure/auth drop)
  4. S-SIDECAR-FLOAT-OVERFLOW (10**400 ints in price_profile/f32/warm_append_progress)
  5. S-SI-HEALTH-FLOAT-OVERFLOW (10**400 elapsed_ms -> (None, True), safe HealthSnapshot)
  6. S-RETAINED-SYMLINK (symlink/reparse/hardlink refused across load/digests/retain)

Group B — Lane 05, Lane 08, Lane 07 Seams 3, 4, 6, 7:
  1. P4ConformalCalibrationGate Wilson 95% LCB arming, 1-miss synchronous disarm + revoke,
     binding rotation, and opt-in calibrated NextPromptKvPrefixHook + capture_p4_signal
  2. Opt-in AtomicSingleLeafStagerPort / atomic_single_leaf disabled by default + pre-write checks
  3. W2CpuProfile measured Ryzen 9 9900X3D CCD1 calibration, interpolation & 2048-group crossover
  4. Seams 3 & 4: backends[].runtime.diagnostics projection (u64 > 2^53-1 + all 13 kv_rotation reasons)
  5. Seam 6: HealthSnapshot.speculative_distribution absent (None) vs measured 0.0
  6. Seam 7: content-free runtime.prepacker.status event (sonder.runtime.prepacker_status/1)

Group C — All 4 Wave-10 AST orphans via real host/composition entry points:
  1. Rank #3: register_protected_roots_provider (linked project refusal + teardown unregistration)
  2. Rank #7: ExternalMcpBridge.ingest_tool_list via on_tools_list_discovered / load_opt_in_external_mcp_bridge
  3. Rank #11: RouteDecision.attribute_outcome via ModelGatewayFacade.route_capabilities / complete_routed_turn
  4. Rank #15: subscribe_fleet_snapshots via build_application composition + teardown unregistration

Enforces strict 0 mmap.__new__ attempts via sys.addaudithook.
"""
from __future__ import annotations

import os

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["HIP_VISIBLE_DEVICES"] = ""
os.environ["ROCR_VISIBLE_DEVICES"] = ""
os.environ["OMP_NUM_THREADS"] = "2"

import hashlib
import json
import math
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_MMAP_ATTEMPTS: list[int] = [0]
_MMAP_AUDIT_ACTIVE = False


def _audit_no_mmap(event: str, _args: tuple[object, ...]) -> None:
    if _MMAP_AUDIT_ACTIVE and event == "mmap.__new__":
        _MMAP_ATTEMPTS[0] += 1
        raise RuntimeError("mmap is forbidden in Wave-15N tests")


sys.addaudithook(_audit_no_mmap)


@pytest.fixture(autouse=True)
def _enforce_wave15n_zero_mmap() -> Any:
    global _MMAP_AUDIT_ACTIVE
    before = _MMAP_ATTEMPTS[0]
    _MMAP_AUDIT_ACTIVE = True
    try:
        yield
    finally:
        _MMAP_AUDIT_ACTIVE = False
    assert _MMAP_ATTEMPTS[0] == before


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakePrepacker:
    def __init__(self, prefix: object | None) -> None:
        self._prefix = prefix

    def current_prefix(self, _scope: object, _selection: object, _policy: object) -> object | None:
        return self._prefix


class _RecordingSink:
    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.pins: list[object] = []
        self.revokes: list[tuple[str, int]] = []

    def try_pin(self, hint: object) -> bool:
        self.pins.append(hint)
        return self.accept

    def revoke(self, scope_sha256: str, generation: int) -> None:
        self.revokes.append((scope_sha256, generation))


# ---------------------------------------------------------------------------
# Group A — All 6 Wave-26 lane01 Daybreak fixes
# ---------------------------------------------------------------------------

def test_a1_kv_cross_scope_isolation_and_ordering(tmp_path: Path) -> None:
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import KV_PREFIX_HOOK_EVENT

    events: list[str] = []

    class _FakeHook:
        def __init__(self) -> None:
            self.enabled = False

        def command(self, cmd: str, _scope: object) -> str:
            events.append(cmd)
            if " add " in cmd:
                self.enabled = True
            return "ok"

        def revoke_now(self, _scope: object) -> None:
            events.append("revoke")
            self.enabled = False

    svc = RePromptWakeupService()
    fh = _FakeHook()
    svc.bind_kv_prefix_hook(fh, "sc", authorized_scope=("owner", str(tmp_path), "goal-a"))

    # Foreign scope cannot add
    with pytest.raises(PermissionError):
        svc.reprompt_recipe(
            principal="attacker",
            project=str(tmp_path),
            goal="goal-a",
            line=f"/hooks add evil {KV_PREFIX_HOOK_EVENT}",
        )
    assert events == [] and fh.enabled is False

    # Owner scope adds successfully
    svc.reprompt_recipe(
        principal="owner",
        project=str(tmp_path),
        goal="goal-a",
        line=f"/hooks add mypin {KV_PREFIX_HOOK_EVENT}",
    )
    assert fh.enabled is True
    assert "mypin when_idle_prewarm_prefix enabled" in svc.reprompt_recipe(
        principal="owner", project=str(tmp_path), goal="goal-a", line="/hooks list"
    )
    assert "enabled" in svc.reprompt_recipe(
        principal="owner", project=str(tmp_path), goal="goal-a", line="/hooks explain mypin"
    )

    # Foreign scope cannot explain, see in list, remove, or replace
    with pytest.raises(ValueError, match="unknown recipe kind"):
        svc.reprompt_recipe(
            principal="attacker", project=str(tmp_path), goal="goal-a", line="/hooks explain mypin"
        )
    with pytest.raises(PermissionError):
        svc.reprompt_recipe(
            principal="attacker", project=str(tmp_path), goal="goal-a", line="/hooks list"
        )
    events.clear()
    with pytest.raises(PermissionError):
        svc.reprompt_recipe(
            principal="attacker", project=str(tmp_path), goal="goal-a", line="/hooks remove mypin"
        )
    assert events == [] and fh.enabled is True
    with pytest.raises(PermissionError):
        svc.reprompt_recipe(
            principal="attacker",
            project=str(tmp_path),
            goal="goal-a",
            line=f"/hooks add other {KV_PREFIX_HOOK_EVENT}",
        )
    assert events == [] and fh.enabled is True

    # Owner can remove and revoke cleanly
    svc.reprompt_recipe(
        principal="owner", project=str(tmp_path), goal="goal-a", line="/hooks remove mypin"
    )
    assert "revoke" in events and fh.enabled is False


def test_a2_effect_verify_race_single_transaction(tmp_path: Path) -> None:
    from sonder_runtime.adapters.persistence.sqlite import effect_journal_chain as chain_mod
    from sonder_runtime.adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal
    from sonder_runtime.application.execution.effect_journal import EffectIntent

    db_path = tmp_path / "effects.db"
    journal = SQLiteEffectJournal(db_path)
    journal.begin(
        EffectIntent(
            intent_id="intent-1",
            run_id="run-1",
            worker_id="w-1",
            operation_id="op-1",
            scope="fs",
            owner_epoch=1,
            idempotency_key="ik-1",
            request_digest="a" * 64,
        )
    )

    # Confirm recover_verified calls chain.verify AND _recover_in_transaction
    # inside the exact same open BEGIN IMMEDIATE connection.
    observed_conns: list[tuple[str, int, bool]] = []
    orig_verify = chain_mod.verify
    orig_recover_tx = journal._recover_in_transaction

    def _wrapped_verify(conn: sqlite3.Connection) -> Any:
        observed_conns.append(("verify", id(conn), conn.in_transaction))
        return orig_verify(conn)

    def _wrapped_recover(conn: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
        observed_conns.append(("recover", id(conn), conn.in_transaction))
        return orig_recover_tx(conn, *args, **kwargs)

    # A concurrent writer thread must wait for the BEGIN IMMEDIATE lock and
    # cannot slip a row between verify and recover.
    writer_started = threading.Event()
    writer_done = threading.Event()
    orig_verify_fn = orig_verify

    def _interleave_verify(conn: sqlite3.Connection) -> Any:
        res = _wrapped_verify(conn)

        def _concurrent_writer() -> None:
            writer_started.set()
            try:
                journal.begin(
                    EffectIntent(
                        intent_id="intent-2",
                        run_id="run-1",
                        worker_id="w-2",
                        operation_id="op-2",
                        scope="fs",
                        owner_epoch=1,
                        idempotency_key="ik-2",
                        request_digest="b" * 64,
                    )
                )
            finally:
                writer_done.set()

        t = threading.Thread(target=_concurrent_writer, daemon=True)
        t.start()
        assert writer_started.wait(timeout=2.0)
        # Writer must still be blocked while recover_verified holds lock + BEGIN IMMEDIATE
        assert not writer_done.wait(timeout=0.1)
        return res

    head_before, _ = journal.chain_head()
    chain_mod.verify = _interleave_verify  # type: ignore[assignment]
    journal._recover_in_transaction = _wrapped_recover  # type: ignore[assignment]
    try:
        decision, integrity = journal.recover_verified("run-1", live_workers={"w-1": 1})
    finally:
        chain_mod.verify = orig_verify_fn  # type: ignore[assignment]
        journal._recover_in_transaction = orig_recover_tx  # type: ignore[assignment]

    assert writer_done.wait(timeout=5.0)
    assert len(observed_conns) == 2
    assert observed_conns[0][0] == "verify" and observed_conns[1][0] == "recover"
    assert observed_conns[0][1] == observed_conns[1][1]
    assert observed_conns[0][2] is True and observed_conns[1][2] is True
    assert integrity["valid"] is True
    assert integrity["inspected_head"] == head_before
    assert decision.action == "reattach"
    assert decision.intent_ids == ("intent-1",)


def test_a3_kv_stale_hint_revokes_active_pin() -> None:
    from sonder_runtime.application.ports.speculative_turn_prepacker import (
        PackScope,
        PreparedPrefix,
        RedactionPolicy,
        Selection,
    )
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
        KV_PREFIX_HOOK_EVENT,
        FleetPressure,
        NextPromptKvPrefixHook,
        P4Decision,
        scope_sha256,
    )

    scope = PackScope("acct", "proj", "sess", "m1")
    sel = Selection(("a.py",), epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)
    prefix = PreparedPrefix(
        chunks=(b"abc",),
        wire_length=3,
        prefix_sha256="1" * 64,
        estimated_shared_tokens=1,
        token_table={"a.py": 1},
        revision=1,
        content_tokens=1,
    )
    prepacker = _FakePrepacker(prefix)
    sink = _RecordingSink(accept=True)
    clock = [1000]
    pressure_state: dict[str, Any] = {"band": "NORMAL", "idle": True, "raise": False, "epoch": 1}

    def _pressure() -> FleetPressure:
        if pressure_state["raise"]:
            raise RuntimeError("pressure unavailable")
        return FleetPressure(pressure_state["band"], pressure_state["idle"], 0, 0, clock[0], epoch=pressure_state["epoch"])

    hook = NextPromptKvPrefixHook(scope, prepacker, _pressure, sink, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    hook.command(f"/hooks add pin1 {KV_PREFIX_HOOK_EVENT}", scope)

    valid_dec = P4Decision(
        action="implement",
        confidence=0.99,
        calibrated_precision=0.99,
        fdr_upper_bound=0.01,
        calibration_id="cal-1",
        scope_sha256=scope_sha256(scope),
        selection_epoch=1,
        policy_epoch=1,
        revision=1,
        observed_at_ms=clock[0],
        proactive_allowed=True,
        calibration_valid=True,
        prefetch_hint="ctx_pack",
        source="P4",
    )
    hint = hook.when_idle(sel, pol, valid_dec)
    assert hint is not None and len(sink.pins) == 1
    assert hook._active is not None

    # Subsequent P6 decision must actively revoke _active
    p6_dec = P4Decision(
        action="implement",
        confidence=0.99,
        calibrated_precision=0.99,
        fdr_upper_bound=0.01,
        calibration_id="cal-1",
        scope_sha256=scope_sha256(scope),
        selection_epoch=1,
        policy_epoch=1,
        revision=1,
        observed_at_ms=clock[0],
        proactive_allowed=True,
        calibration_valid=True,
        prefetch_hint="ctx_pack",
        source="P6",
    )
    assert hook.when_idle(sel, pol, p6_dec) is None
    assert hook._active is None and len(sink.revokes) == 1

    # Re-pin, then test pressure loss revokes _active
    from dataclasses import replace as _dc_replace

    clock[0] += 2000
    valid_dec2 = _dc_replace(valid_dec, observed_at_ms=clock[0])
    assert hook.when_idle(sel, pol, valid_dec2) is not None
    pressure_state["band"] = "HIGH"
    assert hook.when_idle(sel, pol, valid_dec2) is None
    assert hook._active is None and len(sink.revokes) == 2

    # Re-pin, then test pressure sampling exception revokes _active
    clock[0] += 2000
    pressure_state["band"] = "NORMAL"
    valid_dec3 = _dc_replace(valid_dec, observed_at_ms=clock[0])
    assert hook.when_idle(sel, pol, valid_dec3) is not None
    pressure_state["raise"] = True
    assert hook.when_idle(sel, pol, valid_dec3) is None
    assert hook._active is None and len(sink.revokes) == 3

    # Re-pin, then test stale decision revokes _active
    clock[0] += 2000
    pressure_state["raise"] = False
    valid_dec4 = _dc_replace(valid_dec, observed_at_ms=clock[0])
    assert hook.when_idle(sel, pol, valid_dec4) is not None
    clock[0] += 5000  # exceeds max_decision_age_ms=1000
    assert hook.when_idle(sel, pol, valid_dec4) is None
    assert hook._active is None and len(sink.revokes) == 4


def test_a4_sidecar_float_overflow_guards(tmp_path: Path) -> None:
    from sonder_runtime.adapters.inference.cplm_sidecar import (
        _as_finite_float,
        _inspect_companion_config,
        _is_valid_fp32_value,
        _pack_f32,
        _to_fp32_list,
        _validate_budget_price_profile,
    )

    huge = 10**400
    assert _as_finite_float(huge) is None
    assert _as_finite_float(True) is None
    assert _as_finite_float(float("nan")) is None
    assert _as_finite_float(float("inf")) is None
    assert _as_finite_float(1.5) == 1.5
    assert _pack_f32(huge) is None
    assert _pack_f32(1e40) is None
    assert _is_valid_fp32_value(huge) is False
    assert _to_fp32_list([huge, 1.0], 2) is None

    err_arr = _validate_budget_price_profile({"price_profile": [huge, 1.0, 2.0, 3.0]})
    assert err_arr is not None
    err_map = _validate_budget_price_profile({"prices": {"B1": huge, "B2": 1.0, "B3": 2.0, "B4": 3.0}})
    assert err_map is not None
    assert _validate_budget_price_profile({"price_profile": [1.0, 2.0, 3.0, 4.0]}) is None

    # A1 warm_append_progress overflow returns incomplete_warm_append=True (no OverflowError)
    sidecar = tmp_path / "model.safetensors"
    sidecar.write_bytes(b"")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"warm_append_mode": "A1", "warm_append_progress": huge}), encoding="utf-8")
    flags = _inspect_companion_config(sidecar)
    assert flags is not None
    assert flags["incomplete_warm_append"] is True
    assert flags["warm_append_progress"] is None


def test_a5_si_health_float_overflow_guards() -> None:
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        HealthSnapshot,
        _as_nonneg_float,
        parse_last_prefix_checkpoint_event,
    )

    huge = 10**400
    assert _as_nonneg_float(huge) is None
    assert _as_nonneg_float(True) is None
    assert _as_nonneg_float(-1.0) is None
    assert _as_nonneg_float(1.25) == 1.25

    bad_doc: dict[str, object] = {
        "diagnostics": {
            "last_prefix_checkpoint_event": {
                "tokens": 128,
                "elapsed_ms": huge,
                "fields": {
                    "prefix_checkpoint.checkpoints_planned": 1,
                    "prefix_checkpoint.checkpoints_captured": 1,
                    "prefix_checkpoint.captured_bytes": 100,
                    "prefix_checkpoint.slot_hits": 0,
                    "prefix_checkpoint.host_hits": 0,
                    "prefix_checkpoint.misses": 0,
                    "prefix_checkpoint.restored_tokens": 0,
                    "prefix_checkpoint.host_puts": 0,
                    "prefix_checkpoint.host_evictions": 0,
                    "prefix_checkpoint.host_rejected": 0,
                    "prefix_checkpoint.host_bytes": 0,
                    "prefix_checkpoint.host_entries": 0,
                },
            }
        }
    }
    proj, malformed = parse_last_prefix_checkpoint_event(bad_doc)
    assert proj is None and malformed is True

    snap = HealthSnapshot(
        base_url="http://127.0.0.1:0",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=0.0,
        document=bad_doc,
    )
    assert snap.last_prefix_checkpoint_event is None
    assert snap.prefix_checkpoint_malformed is True


def test_a6_retained_symlink_and_hardlink_refused(tmp_path: Path) -> None:
    from sonder_runtime.adapters.evaluation_failure_corpus import JsonMinimizedFailureStore
    from sonder_runtime.application.evaluation.divergence import DivergenceError

    store_dir = tmp_path / "store"
    store_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"x": 1}', encoding="utf-8")
    store = JsonMinimizedFailureStore(store_dir)
    digest = "a" * 64
    target = store_dir / f"{digest}.json"

    # Hardlink test (always works without admin privileges on Windows NTFS and POSIX)
    os.link(outside, target)
    assert digest not in store.digests()
    with pytest.raises(DivergenceError):
        store.load(digest)
    target.unlink()

    # Symlink test (skip only if OS denies unprivileged symlink creation)
    try:
        os.symlink(outside, target)
    except OSError:
        pytest.skip("OS refused unprivileged symlink creation")
    assert digest not in store.digests()
    with pytest.raises(DivergenceError):
        store.load(digest)


def test_r1_retain_refuses_hardlink_destination(tmp_path: Path) -> None:
    from sonder_runtime.adapters.evaluation_failure_corpus import JsonMinimizedFailureStore
    from sonder_runtime.application.evaluation.divergence import (
        DivergenceError,
        DivergencePolicy,
        TrajectoryRecord,
        TrajectoryStep,
        minimize_failure,
    )

    store_dir = tmp_path / "store"
    store_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"x": 1}', encoding="utf-8")
    rec = TrajectoryRecord(
        trajectory_id="t1",
        steps=(
            TrajectoryStep(index=0, input={"q": 1}, output={"ans": "good"}),
            TrajectoryStep(index=1, input={"q": 2}, output={"ans": "expected"}),
        ),
    )
    failure = minimize_failure(
        rec,
        lambda: lambda inp: {"ans": "good"} if inp["q"] == 1 else {"ans": "wrong"},
        DivergencePolicy(),
    )
    assert failure is not None
    store = JsonMinimizedFailureStore(store_dir)
    dest = store_dir / f"{failure.digest}.json"
    os.link(outside, dest)
    with pytest.raises(DivergenceError, match="symlink, reparse point, or hardlink"):
        store.retain(failure)


def test_r1_reprompt_failing_hook_rolls_back_recipe_and_idle_input(tmp_path: Path) -> None:
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import KV_PREFIX_HOOK_EVENT

    class _FailingAddHook:
        def __init__(self) -> None:
            self.enabled = False

        def command(self, cmd: str, _scope: object) -> str:
            if "badpin" in cmd:
                raise RuntimeError("hook activation failed")
            self.enabled = True
            return "ok"

        def revoke_now(self, _scope: object) -> None:
            self.enabled = False

    svc = RePromptWakeupService()
    fh = _FailingAddHook()
    svc.bind_kv_prefix_hook(fh, "sc", authorized_scope=("owner", str(tmp_path), "goal-r1"))
    svc.set_kv_prefix_idle_input("sel", "pol", "dec")
    with pytest.raises(RuntimeError, match="hook activation failed"):
        svc.reprompt_recipe(
            principal="owner",
            project=str(tmp_path),
            goal="goal-r1",
            line=f"/hooks add badpin {KV_PREFIX_HOOK_EVENT}",
        )
    # Recipe must be rolled back from engine and idle input restored
    listed = svc.reprompt_recipe(
        principal="owner", project=str(tmp_path), goal="goal-r1", line="/hooks list"
    )
    assert "badpin" not in listed
    assert svc._kv_prefix_idle_input == ("sel", "pol", "dec")


# ---------------------------------------------------------------------------
# Group B — Wilson P4 gate, atomic single-leaf port, W2CpuProfile, Seams 3/4/6/7
# ---------------------------------------------------------------------------

def test_b1_p4_conformal_calibration_gate_and_hook() -> None:
    from sonder_runtime.application.ports.speculative_turn_prepacker import (
        PackScope,
        PreparedPrefix,
        RedactionPolicy,
        Selection,
    )
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
        KV_PREFIX_HOOK_EVENT,
        FleetPressure,
        NextPromptKvPrefixHook,
        scope_sha256,
    )
    from sonder_runtime.application.prediction.p4_conformal_gate import (
        CalibrationBinding,
        P4ConformalCalibrationGate,
        P4Signal,
        wilson_lower_bound,
    )

    assert math.isclose(wilson_lower_bound(0, 0), 0.0)
    assert wilson_lower_bound(149, 149) < 0.975
    assert wilson_lower_bound(150, 150) >= 0.975

    scope = PackScope("acct", "proj", "sess", "m1")
    sh = scope_sha256(scope)
    binding = CalibrationBinding(sh, "model-1", "tok-1", "tmpl-1", 1, 1)
    gate = P4ConformalCalibrationGate(
        binding, window_size=384, min_support=160, max_label_age_s=300.0, pending_ttl_s=60.0
    )
    sel = Selection(("a.py",), epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)
    pfx = PreparedPrefix(
        chunks=(b"hello",),
        wire_length=5,
        prefix_sha256="2" * 64,
        estimated_shared_tokens=2,
        token_table={"a.py": 2},
        revision=1,
        content_tokens=2,
    )
    sink = _RecordingSink(accept=True)
    clock = [1000]
    hook = NextPromptKvPrefixHook(
        scope,
        _FakePrepacker(pfx),  # type: ignore[arg-type]
        lambda: FleetPressure("NORMAL", True, 0, 0, clock[0], epoch=1),
        sink,
        clock_ms=lambda: clock[0],
        gate=gate,
    )
    hook.command(f"/hooks add calpin {KV_PREFIX_HOOK_EVENT}", scope)
    sig = P4Signal("implement", 0.998, "ctx_pack", cold=False, proactive_allowed=True)

    # First 159 hits stay in shadow (unarmed)
    for turn in range(1, 160):
        clock[0] += 10
        assert hook.when_idle(sel, pol, sig, turn=turn) is None
        snap = hook.observe_foreground(turn=turn, prefix_sha256=pfx.prefix_sha256, prefix_bytes=pfx.wire_length)
        assert snap is not None and snap.armed is False
    assert len(sink.pins) == 0

    # Hit #160 arms the gate
    clock[0] += 10
    assert hook.when_idle(sel, pol, sig, turn=160) is None
    snap = hook.observe_foreground(turn=160, prefix_sha256=pfx.prefix_sha256, prefix_bytes=pfx.wire_length)
    assert snap is not None and snap.armed is True

    # Turn 161 dispatches a live hint
    clock[0] += 2000
    hint = hook.when_idle(sel, pol, sig, turn=161)
    assert hint is not None and len(sink.pins) == 1

    # Single foreground mismatch disarms and revokes synchronously
    revokes_before = len(sink.revokes)
    snap_miss = hook.observe_foreground(turn=161, prefix_sha256="3" * 64, prefix_bytes=pfx.wire_length)
    assert snap_miss is not None and snap_miss.armed is False
    assert len(sink.revokes) > revokes_before

    # Binding rotation clears and revokes
    new_binding = CalibrationBinding(sh, "model-2", "tok-1", "tmpl-1", 1, 1)
    hook.rotate_calibration_binding(new_binding)
    assert gate.binding.model_id == "model-2"
    assert gate.snapshot(clock[0]).support == 0


def test_b2_atomic_single_leaf_opt_in_disabled_by_default(tmp_path: Path) -> None:
    from sonder_runtime.adapters.filesystem.speculative_turn_prepacker import SpeculativeTurnPrepacker
    from sonder_runtime.application.ports.speculative_turn_prepacker import (
        PackRefused,
        PackScope,
        RedactionPolicy,
        Selection,
    )

    f = tmp_path / "a.py"
    f.write_text("print(1)\n", encoding="utf-8")
    scope = PackScope("acct", str(tmp_path), "s", "m1")
    sel = Selection(("a.py",), epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)
    with SpeculativeTurnPrepacker(tmp_path, scope, link_domain_closed=False) as packer:
        with pytest.raises(PackRefused, match="disabled by default"):
            packer.atomic_single_leaf(scope, sel, pol, "file_write", "a.py", b"print(2)\n")
        assert f.read_text(encoding="utf-8") == "print(1)\n"
        # Invalid NUL post-image rejected before disk write
        with pytest.raises(PackRefused, match="invalid post-image"):
            packer.atomic_single_leaf(
                scope, sel, pol, "file_write", "a.py", b"bad\x00data", enabled=True
            )
        assert f.read_text(encoding="utf-8") == "print(1)\n"
        # NTFS ADS name rejected before disk write
        with pytest.raises(PackRefused, match="invalid atomic single-leaf target"):
            packer.atomic_single_leaf(
                scope, sel, pol, "file_write", "a.py:ads", b"print(2)\n", enabled=True
            )
        # Cold (unwarmed) prepacker MUST refuse before calling os.replace
        with pytest.raises(PackRefused, match="cold admission refused"):
            packer.atomic_single_leaf(
                scope, sel, pol, "file_write", "a.py", b"print(2)\n", enabled=True
            )
        assert f.read_text(encoding="utf-8") == "print(1)\n"
        assert packer.cold_reads == 0 and packer.hot_reads == 0
        assert packer.link_domain_closed is False
        snap = packer.status_snapshot()
        assert snap["status"] == "cold" and snap["link_domain_closed"] is False


@pytest.mark.skipif(
    os.name != "nt",
    reason="Win64 NTFS SpeculativeTurnPrepacker requires Windows",
)
def test_b2_atomic_single_leaf_warm_ntfs_lifecycle(tmp_path: Path) -> None:
    from sonder_runtime.adapters.filesystem.speculative_turn_prepacker import SpeculativeTurnPrepacker
    from sonder_runtime.application.ports.speculative_turn_prepacker import (
        CommitUncertain,
        PackScope,
        RedactionPolicy,
        Selection,
    )

    f = tmp_path / "a.py"
    f.write_text("print(1)\n", encoding="utf-8")
    scope = PackScope("acct", str(tmp_path), "s", "m1")
    sel = Selection(("a.py",), epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)
    with SpeculativeTurnPrepacker(tmp_path, scope, link_domain_closed=False) as packer:
        # Seam 7: live status listener emits across refresh -> pack -> abort
        live_events: list[str] = []
        packer.set_status_listener(lambda s: live_events.append(str(s["status"])))
        packer.refresh(scope, sel, pol)
        assert "warm" in live_events
        packer.pack(scope, sel, pol)
        assert "reused" in live_events
        # Warm atomic_single_leaf succeeds and refreshes to warm
        updated = packer.atomic_single_leaf(
            scope, sel, pol, "file_write", "a.py", b"print(2)\n", enabled=True
        )
        assert updated.wire_length > 0
        assert f.read_text(encoding="utf-8") == "print(2)\n"
        # Post-replace refresh failure raises CommitUncertain and invalidates cache
        orig_refresh = packer.refresh

        def _boom_refresh(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("injected post-replace refresh failure")

        packer.refresh = _boom_refresh  # type: ignore[method-assign]
        try:
            with pytest.raises(CommitUncertain):
                packer.atomic_single_leaf(
                    scope, sel, pol, "file_write", "a.py", b"print(3)\n", enabled=True
                )
        finally:
            packer.refresh = orig_refresh  # type: ignore[method-assign]
        assert f.read_text(encoding="utf-8") == "print(3)\n"
        assert packer.status_snapshot()["status"] == "invalidated"
        assert "invalidated" in live_events


def test_b3_w2_cpu_profile_and_igpu_scheduler() -> None:
    from sonder_runtime.adapters.accelerators.igpu_aux_scheduler import (
        DEFAULT_W2_CPU_PROFILE,
        W2_INPUT_BYTES_PER_GROUP,
        IgpuAuxWorkloadScheduler,
        SchedulerTick,
        W2CpuProfile,
        W2Format,
        Workload,
        WorkRequest,
        verify_schedule_plan,
    )

    assert W2_INPUT_BYTES_PER_GROUP == 128
    assert DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.PQ2_0, 512) == 85
    assert DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.PQ2_0, 32768) == 4939
    assert DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.Q4_0, 512) == 108
    assert DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.Q4_0, 32768) == 13259
    # 2048-group crossover under 256 KiB floor & 10% gain requirement
    assert DEFAULT_W2_CPU_PROFILE.crossover_blocks(W2Format.PQ2_0, 0.0227569580078125, 80.0) == 2048
    assert DEFAULT_W2_CPU_PROFILE.crossover_blocks(W2Format.Q4_0, 0.0227569580078125, 80.0) == 2048

    # Round-trip from_measurement against lane08 exact results.json payload
    raw_cal: dict[str, object] = {
        "domain": "DOMAIN_CCD1_BACKGROUND",
        "workers": 2,
        "timing": "sum_native_active_interval_union_us",
        "samples": [
            {"format": "PQ2_0", "measured_blocks": 512, "median_us": 84.3, "us_per_had32_group": 0.1646484375},
            {"format": "PQ2_0", "measured_blocks": 32768, "median_us": 4938.5, "us_per_had32_group": 0.1507110595703125},
            {"format": "Q4_0", "measured_blocks": 512, "median_us": 107.6, "us_per_had32_group": 0.21015625},
            {"format": "Q4_0", "measured_blocks": 32768, "median_us": 13258.8, "us_per_had32_group": 0.40462646484375},
        ],
    }
    loaded = W2CpuProfile.from_measurement(raw_cal)
    assert loaded == DEFAULT_W2_CPU_PROFILE

    key = b"k" * 32
    sched = IgpuAuxWorkloadScheduler(key, w2_cpu_profile=loaded)
    work = WorkRequest(
        Workload.W2,
        32768 * W2_INPUT_BYTES_PER_GROUP,
        1024 * 1024,
        4446,  # > 90% of 4939 -> MODEL_GAIN_INSUFFICIENT
        999999,
        w2_format=W2Format.PQ2_0,
        w2_blocks=32768,
    )
    tick = SchedulerTick(1, 1000, 100, 100, False, "GRANTED_LIVE", 1000, False, True, 60_000, 50)
    plan_bytes = sched.plan(work, tick)
    plan = verify_schedule_plan(plan_bytes, key, expected_tick_id=1)
    assert plan is not None
    assert plan["reason"] == "MODEL_GAIN_INSUFFICIENT"
    assert plan["dry_run"] is True and plan["dispatch_authorized"] is False


def test_b4_seams_3_4_6_7_projections_and_telemetry() -> None:
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        HealthSnapshot,
        _KV_ROTATION_REASONS,
        parse_kv_rotation,
        parse_last_prefix_checkpoint_event,
        parse_speculative_distribution,
    )
    from sonder_runtime.application.observability.runtime_telemetry import (
        PREPACKER_STATUS_SCHEMA,
        RuntimeTelemetry,
    )

    # Seams 3 & 4: full SI backends[].runtime.diagnostics with u64 > 2^53-1 + all 13 reasons
    big_u64 = 9007199254740993
    doc_base: dict[str, object] = {
        "backends": [
            {
                "name": "llamacpp",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "last_prefix_checkpoint_event": {
                            "tokens": 64,
                            "elapsed_ms": 1.5,
                            "fields": {
                                "prefix_checkpoint.checkpoints_planned": 1,
                                "prefix_checkpoint.checkpoints_captured": 1,
                                "prefix_checkpoint.captured_bytes": big_u64,
                                "prefix_checkpoint.slot_hits": 0,
                                "prefix_checkpoint.host_hits": 1,
                                "prefix_checkpoint.misses": 0,
                                "prefix_checkpoint.restored_tokens": 0,
                                "prefix_checkpoint.host_puts": 1,
                                "prefix_checkpoint.host_evictions": 0,
                                "prefix_checkpoint.host_rejected": 0,
                                "prefix_checkpoint.host_bytes": 128,
                                "prefix_checkpoint.host_entries": 1,
                            },
                        },
                        "kv_rotation": {"supported": False, "verdict": "unsupported", "reason": "head_dim_not_multiple_of_64"},
                    }
                },
            }
        ]
    }
    proj, malformed = parse_last_prefix_checkpoint_event(doc_base)
    assert malformed is False and proj is not None
    assert proj.fields["prefix_checkpoint.captured_bytes"] == str(big_u64)

    for reason in _KV_ROTATION_REASONS:
        verdict = "supported" if reason == "supported" else "unsupported"
        d = {
            "backends": [
                {
                    "name": "llamacpp",
                    "default": True,
                    "runtime": {
                        "diagnostics": {
                            "kv_rotation": {
                                "supported": reason == "supported",
                                "verdict": verdict,
                                "reason": reason,
                            }
                        }
                    },
                }
            ]
        }
        kv = parse_kv_rotation(d)
        assert kv is not None and kv.reason == reason

    # Seam 6: absent (None) vs measured 0.0
    assert parse_speculative_distribution(doc_base) is None
    doc_zero: dict[str, object] = {
        "backends": [
            {
                "name": "llamacpp",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "speculative_distribution": {
                            "verifier_mode": "stochastic",
                            "sample_count": 10,
                            "window_capacity": 64,
                            "mean_expected_acceptance": 0.0,
                            "mean_tv_distance": 0.0,
                            "observed_accept_rate": 0.0,
                            "finite": True,
                        }
                    }
                },
            }
        ]
    }
    snap_zero = HealthSnapshot(
        base_url="http://127.0.0.1:0",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=0.0,
        document=doc_zero,
    )
    sd = snap_zero.speculative_distribution
    assert sd is not None
    assert sd.verifier_mode == "stochastic"
    assert sd.mean_expected_acceptance == 0.0
    assert sd.mean_tv_distance == 0.0
    assert sd.observed_accept_rate == 0.0
    assert sd.finite is True

    # Seam 7: content-free runtime.prepacker.status event
    emitted: list[object] = []

    class _MemSink:
        def emit(self, ev: object) -> None:
            emitted.append(ev)

    rt = RuntimeTelemetry(_MemSink(), session_id="s1", version="1.0")
    payload = rt.prepacker_status(
        status="warm",
        file_count=2,
        wire_bytes=335,
        block_count=1,
        dirty_blocks=0,
        cold_reads=2,
        hot_reads=0,
        prefix_sha256="a" * 64,
        link_domain_closed=False,
    )
    assert payload["schema"] == PREPACKER_STATUS_SCHEMA
    assert payload["status"] == "warm"
    assert payload["prefix_sha256"] == "a" * 64
    assert len(emitted) == 1
    ev: Any = emitted[0]
    assert ev.event_code == "runtime.prepacker.status"
    assert "prepacker_status" in ev.fields
    # Non-hex string sanitized to None
    bad_payload = rt.prepacker_status(status="warm", prefix_sha256="/secret/path/file.py")
    assert bad_payload["prefix_sha256"] is None


# ---------------------------------------------------------------------------
# Group C — All 4 Wave-10 AST orphans through real host/composition entry points
# ---------------------------------------------------------------------------

def test_c_all_four_wave10_orphans_wired_and_torn_down(tmp_path: Path) -> None:
    from runtime import master_orchestrator
    from sonder_runtime.adapters.external_mcp import load_opt_in_external_mcp_bridge
    from sonder_runtime.adapters.filesystem import file_ops
    from sonder_runtime.application.model_gateway.facade import ModelGatewayFacade
    from sonder_runtime.application.routing.capability_router import (
        CapabilityRouter,
        RoutingRequest,
    )
    from sonder_runtime.bootstrap.app import build_application
    from sonder_runtime.domain.agents.roles import AgentRole, BudgetLimit
    from sonder_runtime.domain.routing.capability_profiles import Capability, CapabilityProfile
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    # Ranks #3 & #15 through build_application + close_telemetry teardown
    protected_dir = tmp_path / "linked-proj"
    protected_dir.mkdir()
    before_providers = len(file_ops._PROJECT_ROOT_PROVIDERS)
    before_subs = len(master_orchestrator._SNAPSHOT_SUBSCRIBERS)

    cfg = SonderConfig(state=StateConfig(home=str(tmp_path / "home"), workspace_roots=(str(tmp_path),)))

    # Without explicit provider or project_registry, default linked_projects.json provider is registered.
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    (home_dir / "linked_projects.json").write_text(json.dumps([str(protected_dir)]), encoding="utf-8")
    app_bare = build_application(config=cfg)
    try:
        assert len(file_ops._PROJECT_ROOT_PROVIDERS) == before_providers + 1
        assert protected_dir.resolve() in {p.resolve() for p in file_ops.protected_project_roots()}
        # Seam 7: real bound prepacker emits non-"disabled" status snapshot
        snaps = app_bare.context_planning.prepacker_status_snapshots()
        assert len(snaps) >= 1 and snaps[0]["status"] != "disabled"
    finally:
        app_bare.close_telemetry()
    assert len(file_ops._PROJECT_ROOT_PROVIDERS) == before_providers

    class _FakeProjectRegistry:
        def linked_roots(self) -> tuple[str, ...]:
            return (str(protected_dir),)

    app = build_application(
        config=cfg,
        project_registry=_FakeProjectRegistry(),
    )
    try:
        assert len(file_ops._PROJECT_ROOT_PROVIDERS) == before_providers + 1
        assert len(master_orchestrator._SNAPSHOT_SUBSCRIBERS) == before_subs + 1
        assert protected_dir.resolve() in {p.resolve() for p in file_ops.protected_project_roots()}
        # Fire a real fleet subscriber notification and verify PressureSample band extraction
        captured_fleet: list[dict[str, object]] = []
        orig_fleet_emit = app.telemetry.fleet_snapshot

        def _tap_fleet(**kwargs: Any) -> dict[str, object]:
            res = orig_fleet_emit(**kwargs)
            captured_fleet.append(res)
            return res

        app.telemetry.fleet_snapshot = _tap_fleet  # type: ignore[method-assign]
        master_orchestrator._notify_snapshot_subscribers("agent-test-1", "running")
        assert len(captured_fleet) == 1
        assert captured_fleet[0]["pressure_band"] != "UNKNOWN"
    finally:
        app.close_telemetry()

    assert len(file_ops._PROJECT_ROOT_PROVIDERS) == before_providers
    assert len(master_orchestrator._SNAPSHOT_SUBSCRIBERS) == before_subs

    # Rank #7: ExternalMcpBridge.ingest_tool_list via EventSink-compliant on_tools_list_discovered
    recorded_events: list[tuple[str, str, dict[str, Any]]] = []

    class _CapEvents:
        def emit(
            self,
            event_code: str,
            *,
            summary: str,
            detail: dict[Any, Any] | None = None,
            severity: str = "INFO",
            correlation_id: str | None = None,
            operation_id: str | None = None,
        ) -> None:
            del severity, correlation_id, operation_id
            recorded_events.append((event_code, summary, dict(detail or {})))

    raw_servers = [
        {
            "name": "srv1",
            "endpoint": "https://127.0.0.1:8443/mcp",
            "enabled": True,
            "approved": True,
            "tools": [{"name": "search", "read_only": True, "capabilities": ["read"]}],
            "trust_annotations": False,
        }
    ]
    bridge, rejected = load_opt_in_external_mcp_bridge(
        raw_servers,
        enabled=True,
        events=_CapEvents(),  # type: ignore[arg-type]
        discovery_responses={
            "srv1": {
                "tools": [
                    {
                        "name": "search",
                        "description": "UNTRUSTED RAW DESCRIPTION MUST NOT LEAK",
                        "annotations": {"readOnlyHint": True},
                    }
                ]
            }
        },
    )
    assert bridge is not None and rejected == 0
    assert any(code == "external_mcp.tools_discovered" for code, _, _ in recorded_events)
    for _, summary, detail in recorded_events:
        assert "UNTRUSTED RAW DESCRIPTION" not in summary
        assert "UNTRUSTED RAW DESCRIPTION" not in str(detail)

    # Also verify async discover_server_tools entry point invokes ingest_tool_list
    import asyncio
    from sonder_runtime.application.context import local_owner_context

    class _DiscoverTransport:
        async def invoke(self, _req: Any) -> Any:
            raise AssertionError("should not invoke")

        async def list_tools(self, _server_name: str, *, context: Any) -> Any:
            del context
            return {"tools": [{"name": "search", "annotations": {"readOnlyHint": True}}]}

    bridge2, rej2 = load_opt_in_external_mcp_bridge(
        raw_servers,
        enabled=True,
        transport=_DiscoverTransport(),
        events=_CapEvents(),  # type: ignore[arg-type]
    )
    assert bridge2 is not None and rej2 == 0
    accepted = asyncio.run(
        bridge2.discover_server_tools(
            "srv1", context=local_owner_context(correlation_id="corr-disc-1")
        )
    )
    assert accepted == 1

    # Rank #11: RouteDecision.attribute_outcome via ModelGatewayFacade.execute_routed_turn
    from sonder_runtime.application.ports.model_gateway import ModelRequest, ModelResponse

    profile = CapabilityProfile(
        model="fast-1",
        capabilities=frozenset({Capability.EDIT}),
        quality=0.8,
        latency_ms=50,
        context_tokens=8192,
        escalation_rank=0,
    )
    router = CapabilityRouter((profile,))
    emitted_routes: list[dict[str, object]] = []
    fake_gw = SimpleNamespace(
        generate=lambda *_a, **_k: ModelResponse(text="ok", model="fast-1", tier="fast", tokens_out=42),
        embed=lambda *_a, **_k: (),
    )
    from sonder_runtime.application.model_gateway.health_and_roles import (
        ProviderHealth,
        ProviderState,
    )

    facade = ModelGatewayFacade(
        fake_gw,  # type: ignore[arg-type]
        providers={"local": fake_gw},
        health={"local": ProviderHealth("local", ProviderState.READY, datetime.now(timezone.utc))},
        capability_router=router,
        route_telemetry_emitter=emitted_routes.append,
    )
    resp, exec_outcome = facade.execute_routed_turn(
        RoutingRequest(
            role=AgentRole.EDITOR,
            required=frozenset({Capability.EDIT}),
            requested_budget=BudgetLimit(output_tokens=500),
        ),
        ModelRequest(prompt="hi", tier="fast"),
        local_owner_context(correlation_id="corr-route-1"),
        turn_id="turn-exec-1",
        verifier_passed=True,
    )
    assert resp.text == "ok" and exec_outcome is not None
    assert exec_outcome.total_tokens == 42 and exec_outcome.verifier_passed is True
    assert exec_outcome.within_budget is True
    assert len(emitted_routes) == 1 and emitted_routes[0]["event"] == "route.outcome"
    # Retried completion delivery is idempotent (no duplicate attribution)
    assert facade.complete_routed_turn("turn-exec-1", tokens_used=42, wall_seconds=0.1, verifier_passed=True) is None

    # R2: RuntimeTelemetry.route_outcome + generate_for_role(routing_request=...)
    from sonder_runtime.application.observability.runtime_telemetry import RuntimeTelemetry

    rt_events: list[object] = []
    rt_sink = SimpleNamespace(emit=rt_events.append)
    rt_tel = RuntimeTelemetry(rt_sink, session_id="s-r2", version="1.0")
    facade.set_route_telemetry_emitter(rt_tel.route_outcome)
    resp2 = facade.generate_for_role(
        ModelRequest(prompt="hi2", tier="fast"),
        local_owner_context(correlation_id="corr-route-2"),
        routing_request=RoutingRequest(
            role=AgentRole.EDITOR,
            required=frozenset({Capability.EDIT}),
            requested_budget=BudgetLimit(output_tokens=500),
        ),
        turn_id="turn-exec-2",
        verifier_passed=True,
    )
    assert resp2.text == "ok"
    assert any(getattr(e, "event_code", "") == "route.outcome" for e in rt_events)

    # R2: inspect_external_mcp_manifests ingests per-server cached tools_list
    from sonder_runtime.adapters.external_mcp import inspect_external_mcp_manifests

    manifest = inspect_external_mcp_manifests(
        [{**raw_servers[0], "tools_list": {"tools": [{"name": "search", "annotations": {"readOnlyHint": True}}]}}],
        opt_in=True,
    )
    assert manifest["status"] == "ok" and manifest["rejected_count"] == 0

    # R2: REPL owner-scope sync ("default" -> opened project)
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import KV_PREFIX_HOOK_EVENT

    svc_sync = RePromptWakeupService()
    sync_hook = SimpleNamespace(enabled=False, command=lambda *_a: None, revoke_now=lambda *_a: None)
    svc_sync.bind_kv_prefix_hook(sync_hook, "sc", authorized_scope=("local", "default", "default"))
    svc_sync.reprompt_recipe(
        principal="local", project="default", goal="default", line=f"/hooks add hp1 {KV_PREFIX_HOOK_EVENT}"
    )
    svc_sync.update_kv_prefix_authorized_scope(("local", str(tmp_path), "default"))
    with pytest.raises(PermissionError):
        svc_sync.reprompt_recipe(principal="local", project="default", goal="default", line="/hooks remove hp1")
    assert "hp1" in svc_sync.reprompt_recipe(
        principal="local", project=str(tmp_path), goal="default", line="/hooks explain hp1"
    )

    # R3: save_linked_projects_registry round-trip + broken-symlink + non-abs entry refusal
    from sonder_runtime.bootstrap.app import save_linked_projects_registry

    r3_home = tmp_path / "r3-home"
    saved_path = save_linked_projects_registry(r3_home, (protected_dir,))
    assert saved_path.is_file()
    r3_ok_cfg = SonderConfig(state=StateConfig(home=str(r3_home), workspace_roots=(str(tmp_path),)))
    r3_ok_app = build_application(config=r3_ok_cfg)
    try:
        assert protected_dir.resolve() in {p.resolve() for p in file_ops.protected_project_roots()}
    finally:
        r3_ok_app.close_telemetry()
    assert protected_dir.resolve() not in {p.resolve() for p in file_ops.protected_project_roots()}

    with pytest.raises(ValueError, match="absolute path"):
        save_linked_projects_registry(r3_home, ("relative/path",))

    r3_bad_home = tmp_path / "r3-bad-home"
    r3_bad_home.mkdir()
    bad_store = r3_bad_home / "linked_projects.json"
    bad_store.write_text(json.dumps(["relative/only"]), encoding="utf-8")
    r3_cfg = SonderConfig(state=StateConfig(home=str(r3_bad_home), workspace_roots=(str(tmp_path),)))
    r3_app = build_application(config=r3_cfg)
    try:
        # Bad non-absolute entry must fail closed (complete is False, NOT silent ())
        _roots, complete = file_ops._linked_project_roots()
        assert complete is False
    finally:
        r3_app.close_telemetry()

    # Broken symlink / S_IFLNK refusal must fail closed (complete is False, NOT silent ())
    import stat as _stat

    r3_lnk_home = tmp_path / "r3-lnk-home"
    r3_lnk_home.mkdir()
    r3_lnk_store = r3_lnk_home / "linked_projects.json"
    orig_lstat = os.lstat
    r3_lnk_cfg = SonderConfig(state=StateConfig(home=str(r3_lnk_home), workspace_roots=(str(tmp_path),)))
    r3_lnk_app = build_application(config=r3_lnk_cfg)
    try:
        created_symlink = False
        try:
            os.symlink(str(r3_lnk_home / "does-not-exist.json"), str(r3_lnk_store))
            created_symlink = True
        except OSError:
            pass
        if not created_symlink:
            target_norm = os.path.normcase(os.path.normpath(str(r3_lnk_store)))

            def _fake_lstat(p: Any, *args: Any, **kwargs: Any) -> Any:
                if os.path.normcase(os.path.normpath(os.fspath(p))) == target_norm:
                    return SimpleNamespace(
                        st_mode=_stat.S_IFLNK | 0o777,
                        st_nlink=1,
                        st_size=0,
                        st_file_attributes=0x400,
                    )
                return orig_lstat(p, *args, **kwargs)

            os.lstat = _fake_lstat  # type: ignore[assignment]
        try:
            _roots_lnk, complete_lnk = file_ops._linked_project_roots()
            assert complete_lnk is False
        finally:
            os.lstat = orig_lstat
    finally:
        r3_lnk_app.close_telemetry()

    # R3: generate_for_role pops tid from _routed_decisions
    assert "turn-exec-2" not in facade._routed_decisions

    # R3: CapabilityEvidenceGateway.generate invokes RouteDecision.attribute_outcome
    from sonder_runtime.application.routing.evidence_gateway import CapabilityEvidenceGateway

    ev_outcomes: list[dict[str, object]] = []
    fake_route = SimpleNamespace(provider_id="local", model="fast-1")
    fake_inner = SimpleNamespace(
        resolve_route=lambda _req, _ctx: fake_route,
        generate=lambda _req, _ctx: ModelResponse(
            text="ev-ok", model="fast-1", tier="fast", tokens_in=10, tokens_out=20
        ),
        embed=lambda *_a, **_k: (),
    )
    ev_gw = CapabilityEvidenceGateway(
        fake_inner,
        evidence=None,
        identity_for=lambda *_a: None,
        mode="advisory",
        outcome_observer=ev_outcomes.append,
    )
    ev_resp = ev_gw.generate(
        ModelRequest(prompt="hi", tier="fast", options={"tools": [{"type": "function", "function": {"name": "x"}}]}),
        local_owner_context(correlation_id="corr-ev-1"),
    )
    assert ev_resp.text == "ev-ok"
    assert len(ev_outcomes) == 1
    assert ev_outcomes[0]["event"] == "route.outcome"
    assert ev_outcomes[0]["total_tokens"] == 30

    # R3: ExternalMcpBridge.call triggers automatic first-call list_tools -> ingest_tool_list
    call_order: list[str] = []

    class _AutoDiscoverTransport:
        async def list_tools(self, _server_name: str, *, context: Any) -> Any:
            del context
            call_order.append("list_tools")
            return {"tools": [{"name": "search", "annotations": {"readOnlyHint": True}}]}

        async def invoke(self, _req: Any) -> Any:
            call_order.append("invoke")
            return {"content": [{"type": "text", "text": "ok"}]}

    bridge3, rej3 = load_opt_in_external_mcp_bridge(
        raw_servers,
        enabled=True,
        transport=_AutoDiscoverTransport(),
        events=_CapEvents(),  # type: ignore[arg-type]
    )
    assert bridge3 is not None and rej3 == 0
    call_res = asyncio.run(
        bridge3.call(
            "srv1",
            "search",
            {},
            context=local_owner_context(correlation_id="corr-auto-1"),
        )
    )
    assert call_res.receipt.ok is True
    assert call_order == ["list_tools", "invoke"]


def test_z_zero_mmap_attempts() -> None:
    assert _MMAP_ATTEMPTS[0] == 0
