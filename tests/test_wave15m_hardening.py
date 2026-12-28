"""Wave-15M hardening, wire-seam, prepacker, iGPU scheduler & Wave-9 orphan tests.

Covers:
1. Wave-25 lane01 Daybreak Blue Ultra fixes (all 6):
   - S-REAL-12F-RECEIPT & S-SIDECAR-OUTER-INNER-SCHEMA (+ tree2_lazy_pregate)
   - S-STAGER-INVALID-POSTIMAGE & S-STAGER-LATE-HARDLINK
   - S-TASK-REVISION-REORDER (2-thread barrier -> [1, 2] strictly in order)
   - S-HEALTH-METRIC-OVERFLOW (_as_nonneg_float(10**1000) -> None)
2. Wave-25 lane05 block-segmented SpeculativeTurnPrepacker + zero-flatten KV hook
3. Wave-25 lane08 IgpuAuxWorkloadScheduler (sonder.igpu.schedule_plan/1)
4. Wave-25 lane07 cross-repo Seams 4, 5, and 10
5. All 4 Wave-25 lane07 Wave-9 Runtime AST orphans (Ranks #3, #7, #11, #15)

Enforces strict 0 mmap calls via sys.addaudithook (MMAP_EVENTS == 0).
"""
from __future__ import annotations

import os

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["HIP_VISIBLE_DEVICES"] = ""
os.environ["ROCR_VISIBLE_DEVICES"] = ""
os.environ["OMP_NUM_THREADS"] = "2"

import base64
import hashlib
import json
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime.adapters.accelerators.igpu_aux_scheduler import (
    LAUNCH_AMORTIZATION_FLOOR_BYTES,
    IgpuAuxWorkloadScheduler,
    LeaseEvidence,
    Placement,
    SchedulerTick,
    Workload,
    WorkRequest,
    emit_schedule_plan_event,
    verify_schedule_plan,
)
from sonder_runtime.adapters.filesystem.speculative_turn_prepacker import (
    SpeculativeTurnPrepacker,
)
from sonder_runtime.adapters.filesystem.write_through_stager import (
    PackRefused as StagerPackRefused,
)
from sonder_runtime.adapters.filesystem.write_through_stager import (
    PackScope as StagerScope,
)
from sonder_runtime.adapters.filesystem.write_through_stager import (
    RedactionPolicy as StagerPolicy,
)
from sonder_runtime.adapters.filesystem.write_through_stager import (
    WriteThroughTurnStager,
)
from sonder_runtime.adapters.inference.cplm_sidecar import (
    _CANONICAL_RICHGATE_12F_DECL_FEATURES,
    _validate_richgate_receipt_json,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    _as_nonneg_float,
    parse_batch_planner_preemption,
    project_moe_routing_event,
)
from sonder_runtime.adapters.persistence.checkpoint_store import (
    CheckpointStore,
    retire_session_checkpoints,
)
from sonder_runtime.adapters.repository_intelligence import (
    update_repository_file_index,
)
from sonder_runtime.adapters.web.lifecycle import RuntimeLifecycle
from sonder_runtime.application.agents.lane_context_tools import (
    project_archived_context_json_safe,
)
from sonder_runtime.application.memory.facade import MemoryLearningFacade
from sonder_runtime.application.ports.speculative_turn_prepacker import (
    PackRefused,
    PackScope,
    PreparedPrefix,
    RedactionPolicy,
    Selection,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    FleetPressure,
    NextPromptKvPrefixHook,
    P4Decision,
    scope_sha256,
)
from sonder_runtime.application.protocol.facade import ProtocolApplicationFacade
from sonder_runtime.application.repository_intelligence import (
    FileEvidence,
    RepositoryIntelligenceFacade,
    SymbolRecord,
)
from sonder_runtime.application.tasks.use_cases import TaskService
from sonder_runtime.domain.automation.checkpoint import Checkpoint
from sonder_runtime.interfaces.http.facades.client_protocol import (
    ClientProtocolHost,
    ClientProtocolHostSlot,
)

MMAP_EVENTS = 0
_MMAP_AUDIT_ACTIVE = False


def _mmap_audit_hook(event: str, _args: tuple[object, ...]) -> None:
    global MMAP_EVENTS
    if _MMAP_AUDIT_ACTIVE and event == "mmap.__new__":
        MMAP_EVENTS += 1
        raise RuntimeError("mmap is strictly forbidden in Wave-15M tests")


sys.addaudithook(_mmap_audit_hook)


@pytest.fixture(autouse=True)
def _verify_zero_mmap() -> Any:
    global _MMAP_AUDIT_ACTIVE
    before = MMAP_EVENTS
    _MMAP_AUDIT_ACTIVE = True
    try:
        yield
    finally:
        _MMAP_AUDIT_ACTIVE = False
    assert MMAP_EVENTS == before, f"Unexpected mmap events: {MMAP_EVENTS}"


def _canonical_sha256(obj: object) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _build_real_12f_fixture() -> tuple[dict[str, object], dict[str, object]]:
    l6 = [0.125, -0.0625, 0.25, 0.03125, -0.125, 0.1875, 0.0625, -0.03125, 0.09375, -0.1875]
    mean = [0.125, 0.25, 0.375, 0.15625, 0.28125, 0.34375, 0.0625, 0.40625, 0.5]
    std = [0.5, 0.375, 0.625, 0.4375, 0.5625, 0.6875, 0.3125, 0.75, 0.8125]
    res = [0.03125, -0.03125, 0.0625, 0.015625, -0.015625, 0.03125, 0.015625, -0.015625, 0.03125, 0.4375, 0.3125, -0.125]
    raw = struct.pack("<40f", *l6, *mean, *std, *res)
    receipt: dict[str, object] = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "feature_names": list(_CANONICAL_RICHGATE_12F_DECL_FEATURES),
        "l6_weights": l6,
        "feature_mean": mean,
        "feature_std": std,
        "residual_weights": res,
        "param_bytes": 160,
        "payload_b64": base64.b64encode(raw).decode("ascii"),
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "l2": 0.01,
        "prior_backoff": 0.002,
        "prior_cue": 0.25,
        "stem_mode": "uniform",
        "ring_config": {
            "max_entries": 64,
            "max_chain": 12,
            "file_sep_id": 15,
            "clear_ids": [1, 2, 14],
            "keywords": ["def", "class", "fn", "function", "interface", "type", "struct", "import", "from", "#include"],
        },
        "train_samples": 512,
        "converged": True,
        "iterations": 7,
        "train_nll": 0.421875,
    }
    envelope: dict[str, object] = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "lex_receipt_sha256": "0123456789abcdef" * 4,
        "contextual_richgate_6f": None,
        "contextual_richgate_12f_decl": receipt,
        "richgate_12f_decl_sha256": _canonical_sha256(receipt),
    }
    return receipt, envelope


# ---------------------------------------------------------------------------
# 1. Wave-25 lane01 Daybreak Runtime fixes
# ---------------------------------------------------------------------------


def test_lane01_real_12f_receipt_and_outer_inner_schema() -> None:
    receipt, envelope = _build_real_12f_fixture()
    assert _CANONICAL_RICHGATE_12F_DECL_FEATURES[-2:] == ("decl_cue_hit", "decl_top_prob")
    assert _validate_richgate_receipt_json(json.dumps(receipt)) == ("valid", [])
    assert _validate_richgate_receipt_json(json.dumps(envelope)) == ("valid", [])

    # Optional tree2_lazy_pregate (1,056 B 2x66x2 <264f) validated with full schema + digest.
    lazy_pairs = [0.75, 0.5] * (2 * 66)
    lazy_raw = struct.pack("<264f", *lazy_pairs)
    lazy = {
        "schema_version": "cplm_tree2_lazy_pregate_v1",
        "param_bytes": 1056,
        "slots": 66,
        "modes": ["greedy", "T0.8"],
        "payload_b64": base64.b64encode(lazy_raw).decode("ascii"),
        "payload_sha256": hashlib.sha256(lazy_raw).hexdigest(),
    }
    with_lazy = dict(envelope)
    with_lazy["tree2_lazy_pregate"] = lazy
    with_lazy["tree2_lazy_pregate_sha256"] = _canonical_sha256(lazy)
    assert _validate_richgate_receipt_json(json.dumps(with_lazy)) == ("valid", [])

    # Negative: wrong param_bytes (528), invalid base64, non-monotone joint > primary, mismatched digest.
    bad_pb = dict(lazy, param_bytes=528)
    env_bad_pb = dict(envelope, tree2_lazy_pregate=bad_pb, tree2_lazy_pregate_sha256=_canonical_sha256(bad_pb))
    assert _validate_richgate_receipt_json(json.dumps(env_bad_pb))[0] == "invalid"

    bad_b64 = dict(lazy, payload_b64="NOT_VALID_B64!!!")
    env_bad_b64 = dict(envelope, tree2_lazy_pregate=bad_b64, tree2_lazy_pregate_sha256=_canonical_sha256(bad_b64))
    assert _validate_richgate_receipt_json(json.dumps(env_bad_b64))[0] == "invalid"

    non_mono_pairs = [0.4, 0.8] * (2 * 66)
    non_mono_raw = struct.pack("<264f", *non_mono_pairs)
    bad_mono = dict(
        lazy,
        payload_b64=base64.b64encode(non_mono_raw).decode("ascii"),
        payload_sha256=hashlib.sha256(non_mono_raw).hexdigest(),
    )
    env_bad_mono = dict(envelope, tree2_lazy_pregate=bad_mono, tree2_lazy_pregate_sha256=_canonical_sha256(bad_mono))
    st_mono, errs_mono = _validate_richgate_receipt_json(json.dumps(env_bad_mono))
    assert st_mono == "invalid" and any("monotone survival" in e for e in errs_mono)

    bad_lazy = dict(with_lazy)
    bad_lazy["tree2_lazy_pregate_sha256"] = "0" * 64
    st_lazy, errs_lazy = _validate_richgate_receipt_json(json.dumps(bad_lazy))
    assert st_lazy == "invalid" and any("tree2_lazy_pregate_sha256" in e for e in errs_lazy)

    orphan_lazy = dict(envelope)
    orphan_lazy["tree2_lazy_pregate_sha256"] = _canonical_sha256(lazy)
    st_orph, errs_orph = _validate_richgate_receipt_json(json.dumps(orphan_lazy))
    assert st_orph == "invalid" and any("orphan tree2_lazy_pregate_sha256" in e for e in errs_orph)

    # Reject old synthetic 11-mean/12-weight fake 12f receipt.
    fake_inner = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "weights": [0.0] * 12,
        "feature_mean": [0.0] * 11,
        "feature_std": [1.0] * 11,
    }
    st_fake, errs_fake = _validate_richgate_receipt_json(json.dumps(fake_inner))
    assert st_fake == "invalid" and len(errs_fake) >= 4

    # Reject conflicting direct-gate outer schema paired with non-null 12f wrapper.
    conflicting_6f = dict(envelope)
    conflicting_6f["schema_version"] = "contextual_richgate_6f_v1"
    st_c6, errs_c6 = _validate_richgate_receipt_json(json.dumps(conflicting_6f))
    assert st_c6 == "invalid" and any("conflicting outer schema_version" in e for e in errs_c6)

    conflicting_10f = dict(envelope)
    conflicting_10f["schema_version"] = "contextual_richgate_10f_noc3_v1"
    st_c10, errs_c10 = _validate_richgate_receipt_json(json.dumps(conflicting_10f))
    assert st_c10 == "invalid" and any("conflicting outer schema_version" in e for e in errs_c10)

    # Reject tampered payload_sha256 and bad ring_config.
    bad_digest = dict(receipt)
    bad_digest["payload_sha256"] = "a" * 64
    assert _validate_richgate_receipt_json(json.dumps(bad_digest))[0] == "invalid"

    bad_ring = dict(receipt)
    bad_ring["ring_config"] = {"max_entries": 32, "max_chain": 12, "file_sep_id": 15, "clear_ids": [1], "keywords": ["def"]}
    assert _validate_richgate_receipt_json(json.dumps(bad_ring))[0] == "invalid"

    # Keep 6f and 10f_noc3 validation separate and intact.
    r6 = {
        "schema_version": "contextual_richgate_6f_v1",
        "weights": [0.1] * 6,
        "feature_mean": [0.0] * 5,
        "feature_std": [1.0] * 5,
    }
    r10 = {
        "schema_version": "contextual_richgate_10f_noc3_v1",
        "weights": [0.1] * 10,
        "feature_mean": [0.0] * 9,
        "feature_std": [1.0] * 9,
    }
    assert _validate_richgate_receipt_json(json.dumps(r6)) == ("valid", [])
    assert _validate_richgate_receipt_json(json.dumps(r10)) == ("valid", [])


def test_lane01_stager_invalid_postimage_and_late_hardlink(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside_alias.txt"
    target = root / "file.txt"
    target.write_bytes(b"before")

    scope = StagerScope("acct", "proj", "sess", "pref")
    policy = StagerPolicy(1, lambda text: text.replace("SECRET", "[REDACTED]"))
    stager = WriteThroughTurnStager(root, scope)
    try:
        stager.refresh(scope, ["file.txt"], policy)

        # S-STAGER-INVALID-POSTIMAGE: NUL and invalid UTF-8 leave target untouched.
        with pytest.raises(StagerPackRefused):
            stager.write_file_staged(scope, policy, "file_write", "file.txt", b"\x00")
        assert target.read_bytes() == b"before"

        with pytest.raises(StagerPackRefused):
            stager.write_file_staged(scope, policy, "file_write", "file.txt", b"\xff\xfe")
        assert target.read_bytes() == b"before"

        # Clean staged write updates target and packs with zero rereads.
        stager.write_file_staged(scope, policy, "file_write", "file.txt", b"after_v1")
        assert target.read_bytes() == b"after_v1"
        packed = stager.pack(scope, ["file.txt"], policy)
        assert packed.files["file.txt"].text == "after_v1"
        assert packed.reads == 0

        # S-STAGER-LATE-HARDLINK: outside hardlink created after refresh stays untouched!
        os.link(target, outside)
        try:
            stager.write_file_staged(scope, policy, "file_write", "file.txt", b"after_v2")
        except StagerPackRefused:
            pass
        assert outside.read_bytes() == b"after_v1"

        # Intra-root leaf symlink created after refresh MUST be refused without overwriting target.
        victim = root / "victim.txt"
        victim.write_bytes(b"victim_original")
        link_file = root / "alias.txt"
        link_file.write_bytes(b"alias_init")
        stager.refresh(scope, ["alias.txt"], policy)
        link_file.unlink()
        try:
            os.symlink(victim, link_file)
        except OSError:
            pass
        else:
            with pytest.raises(StagerPackRefused):
                stager.write_file_staged(scope, policy, "file_write", "alias.txt", b"overwritten")
            assert victim.read_bytes() == b"victim_original"
    finally:
        fence = getattr(stager, "_fence", None)
        if fence is not None:
            fence.close()


def test_lane01_task_service_revision_ordering_and_obs_error() -> None:
    observed: list[int] = []
    first_ready = threading.Event()
    release_first = threading.Event()

    class _Port:
        def on_ledger_revision(self, **kwargs: object) -> None:
            observed.append(int(kwargs["revision"]))  # type: ignore[arg-type]

    svc = TaskService(SimpleNamespace(), SimpleNamespace(), revision_port=_Port())  # type: ignore[arg-type]

    def _ledger(goal_id: str, *, account_scope: str | None) -> Any:
        del goal_id, account_scope
        if threading.current_thread().name == "first":
            first_ready.set()
            assert release_first.wait(3.0)
        return SimpleNamespace(schedule_summary_v1=lambda: {"ready": 1})

    svc.task_ledger = _ledger  # type: ignore[method-assign]
    t1 = threading.Thread(target=lambda: svc._emit_revision(account_scope="a", goal_id="g"), name="first")
    t2 = threading.Thread(target=lambda: svc._emit_revision(account_scope="a", goal_id="g"), name="second")
    t1.start()
    assert first_ready.wait(3.0)
    t2.start()
    time.sleep(0.05)
    release_first.set()
    t1.join(3.0)
    t2.join(3.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert observed == [1, 2]

    # Observability emitter error must not suppress revision_port delivery.
    port_revs: list[int] = []

    class _Port2:
        def on_ledger_revision(self, **kwargs: object) -> None:
            port_revs.append(int(kwargs["revision"]))  # type: ignore[arg-type]

    def _boom(_summary: Any) -> None:
        raise RuntimeError("observatory down")

    svc2 = TaskService(SimpleNamespace(), SimpleNamespace(), revision_port=_Port2(), observatory_emit=_boom)  # type: ignore[arg-type]
    svc2.task_ledger = lambda goal_id, *, account_scope: SimpleNamespace(schedule_summary_v1=dict)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="observatory down"):
        svc2._emit_revision(account_scope="a", goal_id="g2")
    assert port_revs == [1]


def test_lane01_health_metric_overflow() -> None:
    assert _as_nonneg_float(12.5) == 12.5
    assert _as_nonneg_float(0) == 0.0
    assert _as_nonneg_float(-1) is None
    assert _as_nonneg_float(True) is None
    assert _as_nonneg_float(float("nan")) is None
    assert _as_nonneg_float(float("inf")) is None
    assert _as_nonneg_float(10**1000) is None
    doc: dict[str, object] = {
        "runtime": {
            "diagnostics": {
                "batch_planner": {
                    "active_preemptions": 0,
                    "preemption_spills": 1,
                    "preemption_recomputes": 0,
                    "last_preemption_recompute_us": 10**1000,
                }
            }
        }
    }
    bp = parse_batch_planner_preemption(doc)
    assert bp is not None and bp.last_recompute_us is None and bp.spill_count == 1


# ---------------------------------------------------------------------------
# 2. Wave-25 lane05 block-segmented SpeculativeTurnPrepacker + zero-flatten hook
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.name != "nt",
    reason="Win64 NTFS SpeculativeTurnPrepacker requires Windows",
)
def test_lane05_block_segmented_ntfs_prepacker(tmp_path: Path) -> None:
    # 20 files -> 2 immutable blocks (16 + 4) to exercise cross-block hashing & replay.
    names = tuple(f"f{i:02d}.txt" for i in range(20))
    for name in names:
        (tmp_path / name).write_bytes(f"hello {name}\n".encode())

    scope = PackScope("acct", "proj", "sess", "pref")
    sel = Selection(names, epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)

    with SpeculativeTurnPrepacker(tmp_path, scope, link_domain_closed=False) as pre:
        view = pre.refresh(scope, sel, pol)
        assert isinstance(view, PreparedPrefix)
        assert len(view.chunks) == 3  # header + 2 blocks
        assert view.wire_length == len(view.wire)
        assert view.prefix_sha256 == hashlib.sha256(view.wire).hexdigest()
        assert view.content_tokens == sum(view.token_table[n] for n in names)
        assert pre.current_prefix(scope, sel, pol) is None  # link_domain_closed=False default

        # External overwrite invalidates snapshot fail-closed.
        (tmp_path / "f00.txt").write_bytes(b"tampered!\n")
        with pytest.raises(PackRefused):
            pre.pack(scope, sel, pol)


def test_lane05_block_segmented_prepacker_and_zero_flatten_hook(tmp_path: Path) -> None:
    names = tuple(f"f{i:02d}.txt" for i in range(20))
    scope = PackScope("acct", "proj", "sess", "pref")
    sel = Selection(names, epoch=1)
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)

    # Zero-flatten hook check using a sentinel PreparedPrefix whose .wire must not be called.
    class _NoFlattenPrefix(PreparedPrefix):
        @property
        def wire(self) -> bytes:
            raise AssertionError("hook must use wire_length without flattening chunks")

    nof = _NoFlattenPrefix(
        chunks=(b"abc", b"def"),
        wire_length=6,
        prefix_sha256=hashlib.sha256(b"abcdef").hexdigest(),
        estimated_shared_tokens=2,
        token_table={"f00.txt": 2},
        revision=1,
        content_tokens=2,
    )

    class _StubPrepacker:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def close(self) -> None:
            return None

        def refresh(self, scope: PackScope, selection: Selection, policy: RedactionPolicy) -> PreparedPrefix:
            return nof

        def current_prefix(self, scope: PackScope, selection: Selection, policy: RedactionPolicy) -> PreparedPrefix | None:
            return nof

        def pack(self, scope: PackScope, selection: Selection, policy: RedactionPolicy) -> PreparedPrefix:
            return nof

        def begin(self, *args: object) -> None:
            return None

        def capture(self, *args: object) -> None:
            return None

        def commit(self, *args: object) -> PreparedPrefix:
            return nof

        def abort(self, scope: PackScope) -> None:
            return None

    hints: list[Any] = []

    class _Sink:
        def try_pin(self, hint: Any) -> bool:
            hints.append(hint)
            return True

        def revoke(self, scope_hash: str, generation: int) -> None:
            return None

    now_ms = 1_000
    hook = NextPromptKvPrefixHook(
        scope,
        _StubPrepacker(),
        lambda: FleetPressure("NORMAL", True, 0, 0, now_ms, epoch=1),
        _Sink(),
        clock_ms=lambda: now_ms,
    )
    hook.command("/hooks add kvpin when_idle_prewarm_prefix", scope)
    decision = P4Decision(
        action="implement",
        confidence=0.99,
        calibrated_precision=0.99,
        fdr_upper_bound=0.01,
        calibration_id="cal-1",
        scope_sha256=scope_sha256(scope),
        selection_epoch=1,
        policy_epoch=1,
        revision=1,
        observed_at_ms=now_ms,
        proactive_allowed=True,
        calibration_valid=True,
        prefetch_hint="ctx_pack",
    )
    emitted = hook.when_idle(sel, pol, decision)
    assert emitted is not None and emitted.shared_byte_len == 6 and len(hints) == 1


# ---------------------------------------------------------------------------
# 3. Wave-25 lane08 IgpuAuxWorkloadScheduler
# ---------------------------------------------------------------------------


def test_lane08_igpu_aux_scheduler_and_breaker() -> None:
    plan_key = b"\x11" * 32
    lease_key = b"\x22" * 32
    w2 = WorkRequest(Workload.W2, LAUNCH_AMORTIZATION_FLOOR_BYTES, 64 * 1024 * 1024, 800, 4800)
    w5 = WorkRequest(Workload.W5, 128, 128, 80, 5)
    ctx_bytes = json.dumps({"uma_budget_mib": 512, "now_wall_ms": 1000, "now_mono_ms": 1000}).encode("ascii")
    ev = LeaseEvidence(token=b"{}", context=ctx_bytes, key=lease_key, receipt={"state": "READY_LIVE"})

    sched = IgpuAuxWorkloadScheduler(plan_key, verify_live_admission=lambda t, c, k, r: r.get("state") == "READY_LIVE")

    # W5 TREE2 always routes to CCD0 V-Cache.
    t1 = SchedulerTick(1, 1000, 1000, 990, False, "GRANTED_LIVE", 2000, False, True, 60_000, 100)
    p1 = verify_schedule_plan(sched.plan(w5, t1, ev), plan_key, expected_tick_id=1)
    assert p1 is not None and p1["placement"] == Placement.CPU_CCD0_VCACHE and p1["dry_run"] is True and p1["dispatch_authorized"] is False

    # W2 Had32 routes to iGPU when all gates pass.
    t2 = SchedulerTick(2, 1000, 1000, 995, False, "GRANTED_LIVE", 2000, False, True, 60_000, 100)
    p2 = verify_schedule_plan(sched.plan(w2, t2, ev), plan_key, expected_tick_id=2)
    assert p2 is not None and p2["placement"] == Placement.IGPU_RDNA2_AUX

    # Active training falls back to CCD1.
    t3 = SchedulerTick(3, 1000, 1000, 996, True, "GRANTED_LIVE", 2000, False, True, 60_000, 100)
    p3 = verify_schedule_plan(sched.plan(w2, t3, ev), plan_key, expected_tick_id=3)
    assert p3 is not None and p3["placement"] == Placement.CPU_CCD1_BACKGROUND

    # Thermal trip (>= 85 C) opens circuit breaker; requires 3 fresh healthy samples to close.
    t4 = SchedulerTick(4, 1000, 1000, 997, False, "GRANTED_LIVE", 2000, False, True, 85_000, 100)
    p4 = verify_schedule_plan(sched.plan(w2, t4, ev), plan_key, expected_tick_id=4)
    assert p4 is not None and p4["placement"] == Placement.CPU_CCD1_BACKGROUND and p4["breaker_open"] is True

    for i in range(2):
        ti = SchedulerTick(5 + i, 1000, 1000, 998 + i, False, "GRANTED_LIVE", 2000, False, True, 60_000, 100)
        pi = verify_schedule_plan(sched.plan(w2, ti, ev), plan_key, expected_tick_id=5 + i)
        assert pi is not None and pi["breaker_open"] is True and pi["placement"] == Placement.CPU_CCD1_BACKGROUND

    # 3rd fresh healthy sample closes breaker and restores iGPU candidate.
    t7 = SchedulerTick(7, 1000, 1000, 1000, False, "GRANTED_LIVE", 2000, False, True, 60_000, 100)
    raw7 = sched.plan(w2, t7, ev)
    p7 = verify_schedule_plan(raw7, plan_key, expected_tick_id=7)
    assert p7 is not None and p7["breaker_open"] is False and p7["placement"] == Placement.IGPU_RDNA2_AUX

    # Observatory emission helper verifies MAC and emits redacted event.
    from datetime import datetime, timezone

    emitted: list[object] = []
    prod = SimpleNamespace(emit=emitted.append)
    now_dt = datetime.now(timezone.utc)
    assert emit_schedule_plan_event(prod, raw7, plan_key, expected_tick_id=7, occurred_at=now_dt) is True
    assert emit_schedule_plan_event(prod, raw7, b"\x99" * 32, expected_tick_id=7, occurred_at=now_dt) is False
    assert len(emitted) == 1


# ---------------------------------------------------------------------------
# 4. Wave-25 lane07 cross-repo Seams 4, 5, and 10
# ---------------------------------------------------------------------------


def _count_nodes(obj: object) -> int:
    if isinstance(obj, dict):
        return 1 + sum(_count_nodes(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return 1 + sum(_count_nodes(v) for v in obj)
    return 1


def test_lane07_seam4_and_seam5_gateway_projections() -> None:
    dt_mod = __import__("datetime")
    now = dt_mod.datetime.now(dt_mod.timezone.utc)
    doc: dict[str, object] = {
        "api_version": 1,
        "moe_routing": {
            "schema": "sonder.si.moe_routing/1",
            "truncated": True,
            "omitted_layers": 43,
            "omitted_experts": 1068,
            "layers": [{"layer": i, "experts": list(range(32))} for i in range(27)],
        },
        "backends": [
            {
                "name": "llamacpp",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "batch_planner": {
                            "active_preemptions": 1,
                            "preemption_spills": 3,
                            "preemption_recomputes": 2,
                            "last_preemption_recompute_us": 456.0,
                            "last_preemption_spill_us": 123.5,
                            "last_preemption_used_spill": True,
                            "last_preemption_victim_action": "spill",
                        },
                        "fused_q8_lm_head": {"attempts": 10, "hits": 8, "fallbacks": 2},
                    }
                },
            }
        ],
        "models": [{"id": "m1", "footprint": {"ram": 500, "vram": 500}}],
    }
    snap = HealthSnapshot("http://127.0.0.1:1", "ready", "ok", now, 1.0, document=doc)
    moe = snap.moe_routing_truncation
    assert moe is not None and moe.truncated is True and moe.omitted_layers == 43 and moe.omitted_experts == 1068
    ev = project_moe_routing_event(doc)
    assert ev is not None and _count_nodes(ev) <= 240

    bp = snap.batch_planner_preemption
    assert bp is not None
    assert bp.spill_count == 3 and bp.recompute_count == 2
    assert bp.last_recompute_us == 456.0 and bp.last_spill_us == 123.5
    assert bp.last_used_spill is True and bp.last_victim_action == "spill"

    fps = snap.model_footprints
    assert len(fps) == 1 and fps[0].model_id == "m1" and fps[0].ram_bytes == 500 and fps[0].vram_bytes == 500
    q8 = snap.fused_q8_lm_head
    assert q8 is not None and q8.attempts == 10 and q8.hits == 8 and q8.fallbacks == 2

    # Unrecorded last_preemption_* fields stay None.
    null_doc: dict[str, object] = {
        "backends": [{
            "default": True,
            "runtime": {"diagnostics": {"batch_planner": {"preemption_spills": 0, "preemption_recomputes": 0}}},
        }]
    }
    bp_null = parse_batch_planner_preemption(null_doc)
    assert bp_null is not None and bp_null.last_recompute_us is None and bp_null.last_spill_us is None
    assert bp_null.last_used_spill is None and bp_null.last_victim_action is None

    # Two-pass precedence: backends[1] (default=True) beats backends[0] (non-default with batch_planner).
    two_backend_doc: dict[str, object] = {
        "backends": [
            {
                "name": "secondary",
                "default": False,
                "runtime": {"diagnostics": {"batch_planner": {"preemption_spills": 99, "preemption_recomputes": 0}}},
            },
            {
                "name": "primary",
                "default": True,
                "runtime": {"diagnostics": {"batch_planner": {"preemption_spills": 7, "preemption_recomputes": 1}}},
            },
        ]
    }
    bp_two = parse_batch_planner_preemption(two_backend_doc)
    assert bp_two is not None and bp_two.spill_count == 7 and bp_two.recompute_count == 1

    # SI native fused_q8_lm_head {"calls": 7, "hits": 5, "fallbacks": 2} and mismatch refusal.
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        parse_fused_q8_lm_head,
    )

    si_q8 = parse_fused_q8_lm_head(
        {"runtime": {"diagnostics": {"fused_q8_lm_head": {"calls": 7, "hits": 5, "fallbacks": 2}}}}
    )
    assert si_q8 is not None and si_q8.attempts == 7 and si_q8.hits == 5 and si_q8.fallbacks == 2
    assert (
        parse_fused_q8_lm_head(
            {"runtime": {"diagnostics": {"fused_q8_lm_head": {"calls": 7, "attempts": 6, "hits": 5, "fallbacks": 2}}}}
        )
        is None
    )


def test_lane07_seam10_recall_finite_and_archived_context_json_safe() -> None:
    class _Ctx:
        def __init__(self) -> None:
            self.connection = object()

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _Recall:
        def __init__(self, page: Any) -> None:
            self._page = page

        def retrieve_page(self, _conn: object, _task: str, **_opts: object) -> Any:
            return self._page

    typed_page = SimpleNamespace(
        results=("ok",),
        incomplete=False,
        next_cursor=None,
        termination="done",
        candidates_examined=1,
        candidates_scored=1,
        degradation_reasons=(),
        items=(SimpleNamespace(
            interaction_id="i1",
            text="hello",
            score=float("nan"),
            score_components={"lex": float("inf"), "vec": 0.5},
            provenance=("p1",),
            freshness=float("-inf"),
            confidence=float("nan"),
            evidence=("e1",),
            degradation_reasons=(),
        ),),
    )
    facade = MemoryLearningFacade(_Ctx, recall_service=_Recall(typed_page))
    projected = facade.recall_explained_redacted("q")
    encoded = json.dumps(projected, allow_nan=False)
    decoded = json.loads(encoded)
    item = decoded["items"][0]
    assert item["score"] is None
    assert item["score_components"] == {"lex": None, "vec": 0.5}
    assert item["freshness"] is None and item["confidence"] is None

    dict_page = {"items": [{"score": float("nan"), "nested": float("inf")}], "confidence": float("nan"), "degraded": False}
    facade2 = MemoryLearningFacade(_Ctx, recall_service=_Recall(dict_page))
    encoded2 = json.dumps(facade2.recall_explained_redacted("q"), allow_nan=False)
    assert json.loads(encoded2)["confidence"] is None

    # ArchivedContext strict-JSON projection helper.
    raw_archived: dict[str, object] = {
        "session_id": "s1",
        "start_sequence": 1,
        "end_sequence": 4,
        "budget_bytes": 2000,
        "used_bytes": 775,
        "overflow": False,
        "retained_events": (SimpleNamespace(event_id="ev1", sequence=1, event_type="turn", payload_sha256="a" * 64),),
        "references": (SimpleNamespace(archive_id="arch1", start_sequence=2, end_sequence=3, sha256="b" * 64, byte_length=120),),
        "placeholders": (SimpleNamespace(kind="archived_context_placeholder", archive_id="arch1", start_sequence=2, end_sequence=3, event_count=2),),
    }
    safe_arch = project_archived_context_json_safe(raw_archived)
    assert json.loads(json.dumps(safe_arch, allow_nan=False))["retained_count"] == 1


# ---------------------------------------------------------------------------
# 5. Wave-9 Runtime AST Orphans (Ranks #3, #7, #11, #15)
# ---------------------------------------------------------------------------


def test_wave9_rank3_repository_index_replace_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sonder_runtime.bootstrap.repo_ranked_map_agent_tools import run_repo_ranked_map

    ev1 = FileEvidence("a.py", "1" * 64)
    rec1 = SymbolRecord("a.py:1:function:foo", "foo", "function", "python", ev1, 1)
    facade = RepositoryIntelligenceFacade([rec1])
    g0 = facade.generation

    ev2 = FileEvidence("a.py", "2" * 64)
    rec2 = SymbolRecord("a.py:1:function:bar", "bar", "function", "python", ev2, 1)
    res = update_repository_file_index(facade, ev2, [rec2], expected_generation=g0)
    assert res["applied"] is True and res["generation"] == g0 + 1
    assert [e.record.name for e in facade.ranked_map().entries] == ["bar"]

    # Stale completion discarded.
    stale = update_repository_file_index(facade, ev1, [rec1], expected_generation=g0)
    assert stale["applied"] is False and facade.generation == g0 + 1

    # Delete represented as empty replacement.
    deleted = update_repository_file_index(facade, ev2, ())
    assert deleted["applied"] is True and facade.ranked_map().entries == ()

    # End-to-end live MCP tool path: run_repo_ranked_map incremental changed_file update & delete.
    target = tmp_path / "mod.py"
    target.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    p1 = run_repo_ranked_map({"path": str(tmp_path)}, root_guard=lambda p: p, file_guard=lambda p: p)
    assert p1["ok"] is True and [e["name"] for e in p1["entries"]] == ["alpha"]
    gen1 = p1["generation"]

    target.write_text("def beta():\n    return 2\n", encoding="utf-8")
    p2 = run_repo_ranked_map(
        {"path": str(tmp_path), "changed_file": "mod.py"},
        root_guard=lambda p: p,
        file_guard=lambda p: p,
    )
    assert p2["ok"] is True and p2["generation"] == gen1 + 1
    assert [e["name"] for e in p2["entries"]] == ["beta"]

    target.unlink()
    p3 = run_repo_ranked_map(
        {"path": str(tmp_path), "changed_file": "mod.py"},
        root_guard=lambda p: p,
        file_guard=lambda p: p,
    )
    assert p3["ok"] is True and p3["generation"] == gen1 + 2
    assert p3["entries"] == []

    # Outside-workspace raw_root refused when root_guard=None.
    from sonder_runtime.adapters.repository_intelligence import ranked_repository_map

    with pytest.raises(PermissionError):
        ranked_repository_map(str(tmp_path))

    # Symlinked repository root refused both with root_guard=None and realpath-ing root_guard.
    real_dir = tmp_path / "real_repo"
    real_dir.mkdir()
    (real_dir / "x.py").write_text("def x():\n    return 0\n", encoding="utf-8")
    link_dir = tmp_path / "link_repo"
    try:
        os.symlink(real_dir, link_dir, target_is_directory=True)
    except OSError:
        pass
    else:
        monkeypatch.setenv("SONDER_FILE_ROOTS", str(tmp_path))
        with pytest.raises(PermissionError, match="symlink|junction"):
            ranked_repository_map(str(link_dir), root_guard=None)
        with pytest.raises(PermissionError, match="symlink|junction"):
            ranked_repository_map(str(link_dir), root_guard=lambda p: os.path.realpath(p))

    # Concurrent 2-thread incremental updates on the same cached root preserve both files.
    conc_root = tmp_path / "conc_repo"
    conc_root.mkdir()
    fa = conc_root / "a.py"
    fb = conc_root / "b.py"
    fa.write_text("def a0():\n    return 0\n", encoding="utf-8")
    fb.write_text("def b0():\n    return 0\n", encoding="utf-8")
    init = ranked_repository_map(str(conc_root), root_guard=lambda p: p, file_guard=lambda p: p)
    assert {e["name"] for e in init["entries"]} == {"a0", "b0"}
    fa.write_text("def a1():\n    return 1\n", encoding="utf-8")
    fb.write_text("def b1():\n    return 1\n", encoding="utf-8")
    errors: list[Exception] = []

    def _upd(fname: str) -> None:
        try:
            ranked_repository_map(
                str(conc_root),
                changed_file=fname,
                root_guard=lambda p: p,
                file_guard=lambda p: p,
            )
        except (PermissionError, ValueError, RuntimeError, OSError) as exc:
            errors.append(exc)

    ta = threading.Thread(target=_upd, args=("a.py",))
    tb = threading.Thread(target=_upd, args=("b.py",))
    ta.start()
    tb.start()
    ta.join(3.0)
    tb.join(3.0)
    assert not errors
    after = ranked_repository_map(
        str(conc_root),
        changed_file="a.py",
        root_guard=lambda p: p,
        file_guard=lambda p: p,
    )
    assert {e["name"] for e in after["entries"]} == {"a1", "b1"}


def test_wave9_rank7_shutdown_interrupted_hook() -> None:
    lc = RuntimeLifecycle(drain_deadline_seconds=0.05)
    events: list[dict[str, object]] = []
    lc.record_event = lambda **kw: events.append(dict(kw))  # type: ignore[method-assign]
    assert lc.coordinator.begin_mutation() is True
    clean = lc.coordinator.drain(reason="deadline test")
    assert clean is False
    assert any(e.get("event_code") == "DRAIN_INTERRUPTED" for e in events)
    # Idempotent: calling callback again adds no duplicate receipt.
    lc._record_interrupted_drain()
    assert sum(1 for e in events if e.get("event_code") == "DRAIN_INTERRUPTED") == 1


def test_wave9_rank11_checkpoint_store_clear_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sonder_runtime.adapters.web import lifecycle as lifecycle_mod
    from sonder_runtime.interfaces.repl import repl as repl_mod

    store = CheckpointStore(":memory:")
    store.save(Checkpoint(session_id="s-retire", step_index=0, status="running", context={}, created_at=1.0, checkpoint_id="cp1"))
    store.save(Checkpoint(session_id="s-retire", step_index=1, status="running", context={}, created_at=2.0, checkpoint_id="cp2"))
    store.save(Checkpoint(session_id="s-keep", step_index=0, status="running", context={}, created_at=3.0, checkpoint_id="cp3"))

    lc = RuntimeLifecycle(drain_deadline_seconds=0.05)
    deferred = lc.retire_session_checkpoints(store, "s-retire", terminal_durable=False)
    assert deferred == {"deleted_checkpoints": 0, "status": "deferred_non_terminal"}

    cleared = lc.retire_session_checkpoints(store, "s-retire", terminal_durable=True)
    assert cleared == {"deleted_checkpoints": 2, "status": "cleared"}
    assert store.latest("s-retire") is None
    assert store.latest("s-keep") is not None

    repeat = retire_session_checkpoints(store, "s-retire", terminal_durable=True)
    assert repeat == {"deleted_checkpoints": 0, "status": "empty"}

    # Live REPL /new terminal session-reset helper clears durable checkpoints via lifecycle.
    db_path = tmp_path / "checkpoints.db"
    monkeypatch.setenv("SONDER_CHECKPOINT_DB", str(db_path))
    lifecycle_mod.reset_for_tests()
    try:
        disk_store = CheckpointStore(db_path)
        disk_store.save(Checkpoint(session_id="s-repl-old", step_index=0, status="running", context={}, created_at=4.0, checkpoint_id="cp4"))
        disk_store.save(Checkpoint(session_id="s-repl-other", step_index=0, status="running", context={}, created_at=5.0, checkpoint_id="cp5"))
        res = repl_mod._retire_replaced_repl_session("s-repl-old")
        assert res == {"deleted_checkpoints": 1, "status": "cleared"}
        assert disk_store.latest("s-repl-old") is None
        assert disk_store.latest("s-repl-other") is not None
    finally:
        lifecycle_mod.reset_for_tests()


def test_wave9_rank15_protocol_close_stream() -> None:
    proto = ProtocolApplicationFacade.compose({})
    slot = ClientProtocolHostSlot(lambda: {"mode": "normal"})
    host = slot.bound_to(proto)
    assert isinstance(host, ClientProtocolHost)
    sid = host.stream_id
    assert sid in proto.graph.streams

    closed = host.close(reason="disconnect")
    assert closed == {"closed": True, "status": "closed", "stream_id": sid}
    assert sid not in proto.graph.streams

    # Idempotent second close.
    again = host.close(reason="disconnect")
    assert again == {"closed": False, "status": "already_closed", "stream_id": sid}

    # ClientProtocolHostSlot.close_current closes newly bound host stream.
    proto2 = ProtocolApplicationFacade.compose({})
    host2 = slot.bound_to(proto2)
    assert isinstance(host2, ClientProtocolHost)
    sid2 = host2.stream_id
    slot_res = slot.close_current(reason="shutdown")
    assert slot_res == {"closed": True, "status": "closed", "stream_id": sid2}
    assert sid2 not in proto2.graph.streams
    assert slot.close_current(reason="shutdown") is None
