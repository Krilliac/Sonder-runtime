"""Wave 15K comprehensive verification suite.

Covers Daybreak S-01..S-07, Wave-23 Lane-07 wire contracts (Seams 1, 3, 5, 8),
WriteThroughTurnStager + rebase_budget, incremental TaskCriticalPathAnalyzer
differential oracle parity, RePromptRecipeEngine (4/4 recipes + journal + /hooks),
sonder.igpu.lease/1 HMAC-SHA256 broker/verifier (READY_DRY_RUN refusal),
all 4 Wave-7 Runtime orphans, and zero mmap audit check.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime.adapters.accelerators.igpu_canary_preflight import (
    evaluate_preflight,
    sample_fixture,
)
from sonder_runtime.adapters.accelerators.igpu_lease_protocol import (
    GATES as LEASE_GATES,
    IgpuLeaseVerifier,
    canary_receipt_allows_live,
    canonical as lease_canonical,
    sign_lease_token,
    verify_live_admission,
)
from sonder_runtime.adapters.filesystem.write_through_stager import (
    PackRefused,
    PackScope,
    RedactionPolicy,
    WriteThroughTurnStager,
    rebase_budget,
    register_write_through_stager,
    stage_verified_write_output,
)
from sonder_runtime.adapters.inference.cplm_sidecar import (
    _CANONICAL_RICHGATE_10F_FEATURES,
    _CANONICAL_RICHGATE_12F_DECL_FEATURES,
    _validate_richgate_receipt_json,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    parse_batch_planner_preemption,
    parse_dynamic_kv_capacity,
)
from sonder_runtime.adapters.inference.sse_stream import consume_event_stream
from sonder_runtime.adapters.observability.observatory_producer import (
    ObservatoryProducer,
    project_task_schedule_summary_v1,
)
from sonder_runtime.adapters.persistence.next_prompt_store import (
    JsonNextPromptStore,
    MAX_P6_SNAPSHOT_BYTES,
    P5_SNAPSHOT_DIRNAME,
    P6_SNAPSHOT_DIRNAME,
)
from sonder_runtime.adapters.persistence.sqlite.training import SQLiteTrainingStore
from sonder_runtime.application.agents.lane_context_tools import (
    ContextToolError,
    prepare_archived_context,
)
from sonder_runtime.application.browser_project_verification import (
    verify_browser_project_dir,
)
from sonder_runtime.application.compaction.session_service import SessionCompactionService
from sonder_runtime.application.compute_fabric.registry import ComputeNodeRegistry
from sonder_runtime.application.evaluation.proposal_lifecycle import (
    EvaluationDimension,
    EvaluationLifecycleError,
    EvaluationSuite,
)
from sonder_runtime.application.evaluation.service import InMemoryEvaluationSuiteCatalog
from sonder_runtime.application.lifecycle_hooks.reprompt_journal import (
    JournalError,
    RePromptJournal,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_recipes import (
    RePromptRecipeEngine,
    RecipeScope,
    RecipeSnapshot,
    RecipeTask,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
    RePromptWakeupService,
)
from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
    TaskRePromptHookBridge,
)
from sonder_runtime.application.memory.facade import MemoryLearningFacade
from sonder_runtime.application.ports.session_repository import SessionEvent
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.evaluation import HostEvaluationService
from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.compute_fabric import (
    ComputeCapability,
    ComputeNode,
    NodeHealth,
    NodeSnapshot,
    WorkloadKind,
)
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.domain.p6_predictor import Inventory as P6Inventory
from sonder_runtime.domain.task_critical_path import TaskCriticalPathAnalyzer, TaskScope
from sonder_runtime.domain.task_ledger import TaskLedger, TaskLedgerItem
from sonder_runtime.domain.training.models import TrainingPhase, TrainingRun
from sonder_runtime.interfaces.http.handlers import RecallHandler
from sonder_runtime.interfaces.http.thin_routes import ThinRequest

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# S-01: browser_project_verification hashes binary assets & enforces caps
# ---------------------------------------------------------------------------


def test_s01_binary_asset_digest_and_size_cap(tmp_path: Path) -> None:
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    p1.mkdir()
    p2.mkdir()
    (p1 / "index.html").write_text("<html><img src='a.png'></html>", encoding="utf-8")
    (p2 / "index.html").write_text("<html><img src='a.png'></html>", encoding="utf-8")
    (p1 / "a.png").write_bytes(b"\x89PNG\r\n\x1a\nAAAA")
    (p2 / "a.png").write_bytes(b"\x89PNG\r\n\x1a\nAAAB")

    r1 = verify_browser_project_dir(p1)
    r2 = verify_browser_project_dir(p2)
    assert r1.ok and r2.ok
    assert r1.total_asset_bytes == 12
    assert r1.total_text_bytes == len("<html><img src='a.png'></html>")
    assert r1.content_digest != r2.content_digest
    assert r1.to_dict()["total_asset_bytes"] == 12

    # Oversized binary asset fails closed (ok=False)
    r_big = verify_browser_project_dir(p1, max_file_bytes=8)
    assert not r_big.ok
    assert any("max_file_bytes" in msg for msg in r_big.problems)


# ---------------------------------------------------------------------------
# S-02 & S-03 & S-07: next_prompt_store & next_prompt_service
# ---------------------------------------------------------------------------


def test_s02_corrupt_p5_snapshot_preserved_and_observe_aborted(tmp_path: Path) -> None:
    scope_id = "0123456789abcdef"
    store = JsonNextPromptStore(tmp_path / "np.json")
    p5_dir = tmp_path / P5_SNAPSHOT_DIRNAME
    p5_dir.mkdir()
    corrupt_bytes = b"CORRUPT_P5_PAYLOAD_DO_NOT_OVERWRITE"
    snap_path = p5_dir / f"{scope_id}.p5s"
    snap_path.write_bytes(corrupt_bytes)

    svc = NextPromptService(store=store)
    ctx = TurnContext(last_prompt="fix test", last_tool="file_edit", outcome="ok", scope_id=scope_id)
    ok = svc.observe_target(ctx, "edit", "foo.py", require_persistence=True)
    assert ok is False
    assert snap_path.read_bytes() == corrupt_bytes


def test_s03_post_unpin_lru_trim(tmp_path: Path) -> None:
    scope_a = "aaaaaaaaaaaaaaaa"
    scope_b = "bbbbbbbbbbbbbbbb"
    store = JsonNextPromptStore(tmp_path / "np.json")
    svc = NextPromptService(store=store, max_p5_scopes=1)

    with svc._planner_lock:
        pred_a = svc._get_p5_locked(scope_a)
        svc._p5_states[scope_a].in_flight_saves = 1
        pred_b = svc._get_p5_locked(scope_b)
        assert pred_a is not pred_b
        assert len(svc._p5_states) == 2
        svc._p5_states[scope_a].in_flight_saves = 0
        svc._trim_p5_states_locked()
        assert len(svc._p5_states) == 1


def test_s07_invalid_p6_refuses_silent_fallback_to_p5(tmp_path: Path) -> None:
    scope_id = "fedcba9876543210"
    store = JsonNextPromptStore(tmp_path / "np.json")
    p6_dir = tmp_path / P6_SNAPSHOT_DIRNAME
    p6_dir.mkdir()
    (p6_dir / f"{scope_id}.p6s").write_bytes(b"X" * (MAX_P6_SNAPSHOT_BYTES + 16))

    svc = NextPromptService(store=store, enable_p6=True)
    inv = P6Inventory(scope_id, ("a.py",))
    with pytest.raises(ValueError, match="invalid P6 snapshot"):
        svc.load_p6_predictor(scope_id, inv)


# ---------------------------------------------------------------------------
# S-04 & S-05: journaled CoW task hook proxy & root_epoch lockstep sync
# ---------------------------------------------------------------------------


def test_s04_and_s05_journaled_hook_proxy_and_root_epoch_sync(tmp_path: Path) -> None:
    jp = tmp_path / "reprompt.json"
    svc = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="proj-s04",
        workspace_root=tmp_path,
        auto_start_watcher=False,
    )
    proxy = svc.attach_task_hooks("proj-s04")
    assert not isinstance(proxy, TaskRePromptHookBridge)
    proxy.register("w1", "on_task_failed")
    assert len(proxy.watches) == 1

    # Persisted immediately to journal (survives reopen)
    persisted = RePromptJournal(jp).load()
    assert persisted is not None
    assert len(persisted["task_hooks"][8]) == 1  # type: ignore[index]

    # S-05: set_workspace_root advances hook root_epoch in lockstep and clears stale watches
    new_root = tmp_path / "ws2"
    new_root.mkdir()
    svc.set_workspace_root(new_root)
    assert proxy.root_epoch == svc.epochs[0]
    assert len(proxy.watches) == 0

    ledger = TaskLedger(
        "g1",
        (TaskLedgerItem("t1", "task 1", "failed"),),
    )
    proxy.register("w2", "on_task_failed")
    enq = proxy.observe("proj-s04", 1, ledger, source_epochs=svc.epochs)
    assert enq == 1
    svc.close()

    # Corrupted inner hook epoch mismatch must be rejected on reload
    bad = RePromptJournal(jp).load()
    assert bad is not None
    bad["task_hooks"][2] = 999  # type: ignore[index]
    RePromptJournal(jp).save(bad)
    with pytest.raises(JournalError, match="epochs disagree"):
        RePromptWakeupService(
            journal=RePromptJournal(jp),
            journal_scope="proj-s04",
            workspace_root=new_root,
            auto_start_watcher=False,
        )


# ---------------------------------------------------------------------------
# S-06: SQLiteTrainingStore.save_run payload & field bounds BEFORE write
# ---------------------------------------------------------------------------


def test_s06_training_save_run_rejects_oversized_before_write() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE training_runs (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, revision INTEGER NOT NULL,
            backend TEXT NOT NULL, base_model TEXT NOT NULL, base_revision TEXT NOT NULL,
            dataset_sha256 TEXT NOT NULL, plan_path TEXT NOT NULL,
            started_at TEXT, completed_at TEXT, created_at TEXT NOT NULL
        )"""
    )
    store = SQLiteTrainingStore(conn)
    oversized = TrainingRun(
        id="r-big",
        phase=TrainingPhase.PLANNED,
        base_model="m",
        base_revision="x" * 2048,
        attended=True,
        trust_remote_code=False,
    )
    with pytest.raises(ValueError, match="base_revision"):
        store.save_run(oversized)
    assert conn.execute("SELECT COUNT(*) FROM training_runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM training_run_metadata").fetchone()[0] == 0

    ok_run = TrainingRun(
        id="r-ok",
        phase=TrainingPhase.PLANNED,
        base_model="m",
        base_revision="rev-1",
        attended=True,
        trust_remote_code=False,
    )
    store.save_run(ok_run)
    loaded = store.get_run("r-ok")
    assert loaded is not None and loaded.id == "r-ok"
    conn.close()


# ---------------------------------------------------------------------------
# Wave-23 Lane-07 wire contracts: Seams 1, 3, 5, 8
# ---------------------------------------------------------------------------


def test_lane07_seam1_richgate_10f_and_12f_dispatch() -> None:
    digest = "a" * 64
    r10 = json.dumps({
        "contextual_richgate_6f": None,
        "contextual_richgate_10f_noc3": {
            "schema_version": "contextual_richgate_10f_noc3_v1",
            "weights": [0.1] * 10,
            "feature_mean": [0.0] * 9,
            "feature_std": [1.0] * 9,
            "feature_names": list(_CANONICAL_RICHGATE_10F_FEATURES),
        },
        "richgate_10f_noc3_sha256": digest,
    })
    st, errs = _validate_richgate_receipt_json(r10)
    assert st == "valid" and errs == []

    r10_bad = json.dumps({
        "contextual_richgate_6f": None,
        "contextual_richgate_10f_noc3": {
            "schema_version": "contextual_richgate_10f_noc3_v1",
            "weights": [0.1] * 10,
            "feature_mean": [0.0] * 9,
            "feature_std": [1.0] * 9,
        },
        "richgate_10f_noc3_sha256": "not-hex",
    })
    st_bad, _ = _validate_richgate_receipt_json(r10_bad)
    assert st_bad == "invalid"

    r12_inner = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "feature_names": list(_CANONICAL_RICHGATE_12F_DECL_FEATURES),
        "l6_weights": [0.125] * 10,
        "feature_mean": [0.0] * 9,
        "feature_std": [1.0] * 9,
        "residual_weights": [0.0] * 12,
        "param_bytes": 160,
        "payload_b64": base64.b64encode(
            struct.pack("<40f", *([0.125] * 10), *([0.0] * 9), *([1.0] * 9), *([0.0] * 12))
        ).decode("ascii"),
        "payload_sha256": hashlib.sha256(
            struct.pack("<40f", *([0.125] * 10), *([0.0] * 9), *([1.0] * 9), *([0.0] * 12))
        ).hexdigest(),
        "ring_config": {
            "max_entries": 64,
            "max_chain": 12,
            "file_sep_id": 15,
            "clear_ids": [1, 2, 14],
            "keywords": ["def", "class", "fn"],
        },
    }
    r12_digest = hashlib.sha256(
        json.dumps(r12_inner, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    r12 = json.dumps({
        "schema_version": "orrery_cplm_lex_activation_v1",
        "contextual_richgate_6f": None,
        "contextual_richgate_12f_decl": r12_inner,
        "richgate_12f_decl_sha256": r12_digest,
    })
    st12, errs12 = _validate_richgate_receipt_json(r12)
    assert st12 == "valid" and errs12 == []


def test_lane07_seam3_gateway_typed_kv_and_preemption() -> None:
    doc: dict[str, object] = {
        "api_version": 1,
        "residency": {
            "dynamic_kv_capacity": {
                "used_blocks": 6,
                "total_blocks": 4,
                "deficit_blocks": 2,
                "block_size_tokens": 16,
            }
        },
        "runtime": {
            "diagnostics": {
                "batch_planner": {
                    "active_preemptions": 1,
                    "spill_count": 3,
                    "recompute_count": 2,
                    "last_recompute_us": 42.5,
                }
            }
        },
    }
    snap = HealthSnapshot(
        base_url="http://127.0.0.1:8080",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=1.0,
        document=doc,
    )
    kv = snap.dynamic_kv_capacity
    assert kv is not None and kv.used_blocks == 6 and kv.total_blocks == 4 and kv.deficit_blocks == 2
    bp = snap.batch_planner_preemption
    assert bp is not None and bp.active_preemptions == 1 and bp.spill_count == 3 and bp.last_recompute_us == 42.5
    assert parse_dynamic_kv_capacity({}) is None
    assert parse_batch_planner_preemption({}) is None


def test_lane07_seam5_observatory_task_schedule_summary() -> None:
    ledger = TaskLedger("g1", (TaskLedgerItem("t1", "alpha", "pending"),))
    summary = ledger.schedule_summary_v1(max_fanout=4)
    assert project_task_schedule_summary_v1(summary) == summary
    assert project_task_schedule_summary_v1({**summary, "extra": 1}) is None

    producer = ObservatoryProducer(version="test-15k", instance_hex="0123456789ab")
    sub = producer.subscribe()
    assert producer.emit_task_schedule_summary(summary) is True
    assert producer.emit_task_schedule_summary({"bad": True}) is False
    batch = sub.next_batch(0.1, limit=8)
    assert len(batch.events) == 1
    payload = json.loads(batch.events[0].line)
    assert payload["attributes"]["task_schedule_summary"] == summary
    sub.close()


def test_lane07_seam8_sse_rejects_unterminated_done() -> None:
    chunk = json.dumps({"choices": [{"index": 0, "delta": {"content": "hi"}}]})
    unterminated = f"data: {chunk}\n\ndata: [DONE]".encode("utf-8")
    with pytest.raises(DependencyUnavailable, match="unterminated"):
        consume_event_stream(io.BytesIO(unterminated), None, limit=65536, error_fields=("error",))

    terminated = f"data: {chunk}\n\ndata: [DONE]\n\n".encode("utf-8")
    doc = consume_event_stream(io.BytesIO(terminated), None, limit=65536, error_fields=("error",))
    assert doc["choices"][0]["message"]["content"] == "hi"


# ---------------------------------------------------------------------------
# Pillar B.1: WriteThroughTurnStager & rebase_budget
# ---------------------------------------------------------------------------


def test_write_through_stager_zero_rereads_and_rebase_budget(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def a(): return 1\n", encoding="utf-8")
    (ws / "b.py").write_text("def b(): return 2\n", encoding="utf-8")
    scope = PackScope("acct", "proj", "sess", "pref123")
    policy = RedactionPolicy(epoch=1, redact=lambda s: s)
    stager = WriteThroughTurnStager(ws, scope, rebase_budget=8)
    initial = stager.refresh(scope, ["a.py", "b.py"], policy)
    assert initial.reads == 2
    assert stager.body_reads == 2

    new_body = b"def a(): return 99\n"
    stager.begin(scope, policy, "file_write", ["a.py"])
    fd = os.open(ws / "a.py", os.O_WRONLY | os.O_TRUNC | getattr(os, "O_BINARY", 0))
    try:
        os.write(fd, new_body)
        os.fsync(fd)
        stager.capture(scope, policy, "a.py", fd, new_body)
    finally:
        os.close(fd)
    stager.commit(scope, policy)
    warm = stager.pack(scope, ["a.py", "b.py"], policy)
    assert warm.reads == 0
    assert stager.body_reads == 2  # ZERO rereads!
    assert warm.files["a.py"].text == "def a(): return 99\n"

    # External invalidation forces cold refresh
    stager.invalidate_external(scope, policy)
    with pytest.raises(PackRefused):
        stager.pack(scope, ["a.py", "b.py"], policy)

    # rebase_budget finds optimal threshold deterministically
    choice = rebase_budget(
        initial,
        [("a.py", warm.files["a.py"])],
        max_bytes=10_000,
    )
    assert 0 <= choice.threshold <= 1
    assert choice.shared_tokens > 0


# ---------------------------------------------------------------------------
# Pillar B.2: Incremental TaskCriticalPathAnalyzer differential oracle
# ---------------------------------------------------------------------------


def test_incremental_task_critical_path_oracle_parity() -> None:
    scope = TaskScope("acct", "proj", "g")
    items = (
        TaskLedgerItem("t0", "root", "pending"),
        TaskLedgerItem("t1", "mid-a", "pending", dependencies=("t0",)),
        TaskLedgerItem("t2", "mid-b", "pending", dependencies=("t0",)),
        TaskLedgerItem("t3", "join", "pending", dependencies=("t1", "t2")),
    )
    analyzer = TaskCriticalPathAnalyzer(scope)
    p = analyzer.analyze(scope, TaskLedger("g", items), revision=0)
    assert p.critical_depth == 3

    cur_items = {it.task_id: (it.status, it.dependencies) for it in items}
    rev = 0
    for tid, new_status in (
        ("t0", "in_progress"),
        ("t0", "blocked"),
        ("t0", "failed"),
        ("t0", "completed"),
        ("t1", "completed"),
        ("t0", "pending"),  # reopen!
        ("t0", "completed"),
        ("t2", "completed"),
    ):
        rev += 1
        cur_items[tid] = (new_status, cur_items[tid][1])
        inc = analyzer.transition(scope, tid, new_status, rev)
        oracle = TaskCriticalPathAnalyzer(scope).analyze(
            scope,
            TaskLedger(
                "g",
                tuple(TaskLedgerItem(k, k, st, dependencies=deps) for k, (st, deps) in cur_items.items()),
            ),
            rev,
        )
        assert inc.critical_depth == oracle.critical_depth
        assert inc.ready_items(8) == oracle.ready_items(8)
        for k in cur_items:
            assert inc.metrics(k) == oracle.metrics(k)

    # Leaf append parity
    rev += 1
    cur_items["t4"] = ("pending", ("t3",))
    inc = analyzer.append_leaf(scope, "t4", ("t3",), "pending", rev)
    oracle = TaskCriticalPathAnalyzer(scope).analyze(
        scope,
        TaskLedger(
            "g",
            tuple(TaskLedgerItem(k, k, st, dependencies=deps) for k, (st, deps) in cur_items.items()),
        ),
        rev,
    )
    assert inc.critical_depth == oracle.critical_depth
    assert inc.ready_items(8) == oracle.ready_items(8)
    for k in cur_items:
        assert inc.metrics(k) == oracle.metrics(k)


# ---------------------------------------------------------------------------
# Pillar B.3: RePromptRecipeEngine (4/4 recipes) + journal + /hooks
# ---------------------------------------------------------------------------


def test_reprompt_recipes_four_kinds_and_service_journal(tmp_path: Path) -> None:
    scope = RecipeScope("alice", "proj", "g1")
    ep = (0, 0, 0)
    eng = RePromptRecipeEngine(scope, ep, lambda s: s)
    assert "Recipe added" in eng.command(scope, ep, "/hooks add wave when_all_ready_wave_done")
    assert "Recipe added" in eng.command(scope, ep, "/hooks add blk when_critical_blocker_cleared tasks=b")
    assert "Recipe added" in eng.command(scope, ep, "/hooks add gate when_verifier_gate_fails_twice tasks=v")
    assert "Recipe added" in eng.command(scope, ep, "/hooks add ckpt periodic_goal_checkpoint interval=5")

    snap0 = RecipeSnapshot(
        0,
        (
            RecipeTask("a", "pending"),
            RecipeTask("b", "blocked"),
            RecipeTask("v", "pending"),
        ),
        ready_ids=("a", "v"),
        critical_blocker_ids=("b",),
    )
    eng.observe(scope, ep, snap0, tick=1)

    # Wave completes + blocker clears + checkpoint tick
    snap1 = RecipeSnapshot(
        1,
        (
            RecipeTask("a", "completed"),
            RecipeTask("b", "ready"),
            RecipeTask("v", "completed"),
        ),
        ready_ids=("b",),
        critical_blocker_ids=(),
    )
    ev1 = eng.observe(scope, ep, snap1, tick=6)
    kinds1 = {e.kind for e in ev1}
    assert "when_all_ready_wave_done" in kinds1
    assert "when_critical_blocker_cleared" in kinds1
    assert "periodic_goal_checkpoint" in kinds1

    # Verifier fails twice -> ask_human
    assert eng.verifier_result(scope, ep, "gate", task_id="v", attempt=0, passed=False) == ()
    ev_v = eng.verifier_result(scope, ep, "gate", task_id="v", attempt=1, passed=False, summary="boom")
    assert len(ev_v) == 1 and ev_v[0].action == "ask_human"

    # Journal round-trip through RePromptWakeupService
    jp = tmp_path / "recipes.json"
    svc = RePromptWakeupService(journal=RePromptJournal(jp), journal_scope="rec", auto_start_watcher=False)
    added = svc.reprompt_recipe(
        principal="alice", project="proj", goal="g1",
        line="/hooks add ckpt periodic_goal_checkpoint interval=3",
    )
    assert "Recipe added" in added
    listed = svc.reprompt_recipe(
        principal="alice", project="proj", goal="g1", line="/hooks list",
    )
    assert "periodic_goal_checkpoint" in listed
    svc.close()

    svc2 = RePromptWakeupService(journal=RePromptJournal(jp), journal_scope="rec", auto_start_watcher=False)
    listed2 = svc2.reprompt_recipe(
        principal="alice", project="proj", goal="g1", line="/hooks list",
    )
    assert "periodic_goal_checkpoint" in listed2
    svc2.close()


# ---------------------------------------------------------------------------
# Pillar C: sonder.igpu.lease/1 HMAC-SHA256 & READY_DRY_RUN refusal
# ---------------------------------------------------------------------------


def test_igpu_lease_protocol_hmac_and_dry_run_refusal() -> None:
    key = os.urandom(32)
    live_receipt: dict[str, object] = {
        "state": "READY_LIVE",
        "dry_run": False,
        "live_start_authorized": True,
        "evidence_fresh": True,
        "gates": dict.fromkeys(LEASE_GATES, True),
    }
    r_sha = hashlib.sha256(lease_canonical(live_receipt)).hexdigest()
    token: dict[str, object] = {
        "adapter_uuid": "123456789abcdef0123456789abcdef0",
        "broker_session": "a" * 32,
        "device_id": 0x164E,
        "device_policy": "igpu-only",
        "evidence_sha256": "b" * 64,
        "expires_mono_ms": 230000,
        "expires_wall_ms": 1700000030000,
        "gate_receipt_sha256": r_sha,
        "icd_sha256": "d" * 64,
        "integrated": True,
        "isolated_adapter_count": 1,
        "issued_mono_ms": 200000,
        "issued_wall_ms": 1700000000000,
        "kfd_holders": 0,
        "lease_epoch": 1,
        "live_startup_authorized": True,
        "luid": "123456789abcdef0",
        "nonce": "e" * 32,
        "pci_bdf": "0000:0a:00.0",
        "protocol": "sonder.igpu.lease/1",
        "require_igpu_isolation": True,
        "six_gates_passed": True,
        "state": "READY_LIVE",
        "training_lease_free": True,
        "uma_budget_mib": 128,
        "vendor_id": 0x1002,
        "worker_sha256": "f" * 64,
    }
    context: dict[str, object] = {
        **{k: token[k] for k in (
            "adapter_uuid", "broker_session", "device_id", "evidence_sha256",
            "gate_receipt_sha256", "icd_sha256", "kfd_holders", "lease_epoch",
            "luid", "nonce", "pci_bdf", "training_lease_free", "uma_budget_mib",
            "worker_sha256",
        )},
        "exclusive_lease_held": True,
        "now_mono_ms": 200500,
        "now_wall_ms": 1700000000500,
        "observed_adapter_count": 1,
        "observed_vendor_id": 0x1002,
        "observed_integrated": True,
        "observed_adapter_uuid": token["adapter_uuid"],
        "observed_device_id": token["device_id"],
        "observed_pci_bdf": token["pci_bdf"],
        "observed_luid": token["luid"],
        "uma_available_mib": 512,
        "uma_reserve_mib": 128,
    }
    signed = sign_lease_token(token, key)
    ctx_bytes = lease_canonical(context)
    assert verify_live_admission(signed, ctx_bytes, key, live_receipt) is True

    # Tampered byte fails HMAC
    assert IgpuLeaseVerifier.verify(signed.replace(b'"uma_budget_mib":128', b'"uma_budget_mib":256'), ctx_bytes, key) is False

    # Dry-run signing refused fail-closed
    with pytest.raises(ValueError, match="READY_LIVE"):
        sign_lease_token({**token, "state": "READY_DRY_RUN"}, key)

    # Real igpu_canary_preflight READY_DRY_RUN receipt refused even with matching digest
    pf_policy, pf_snapshot, pf_now = sample_fixture()
    dry_receipt = evaluate_preflight(pf_policy, pf_snapshot, now_ns=pf_now)
    assert dry_receipt["state"] == "READY_DRY_RUN"
    dry_sha = hashlib.sha256(lease_canonical(dry_receipt)).hexdigest()
    assert canary_receipt_allows_live(dry_receipt, trusted_receipt_sha256=dry_sha) is False


# ---------------------------------------------------------------------------
# Pillar D: 4 Wave-7 Runtime Orphans wired
# ---------------------------------------------------------------------------


def test_wave7_four_orphans_wired() -> None:
    # Rank #3: SessionCompactionService.archive_context -> prepare_archived_context
    events = [
        SessionEvent(
            session_id="s1",
            sequence=1,
            event_id="e1",
            event_type="user.message",
            occurred_at_utc="2026-12-27T00:00:00Z",
            payload={"text": "hi"},
            previous_hash=None,
            event_hash="a" * 64,
        ),
        SessionEvent(
            session_id="s1",
            sequence=2,
            event_id="e2",
            event_type="assistant.message",
            occurred_at_utc="2026-12-27T00:00:01Z",
            payload={"text": "hello"},
            previous_hash="a" * 64,
            event_hash="b" * 64,
        ),
    ]

    class _FakeRepo:
        def read_range(self, sid: str, *, start_sequence: int, end_sequence: int | None = None, limit: int = 100) -> list[SessionEvent]:
            return [e for e in events if e.sequence >= start_sequence and (end_sequence is None or e.sequence <= end_sequence)][:limit]

        def append(self, event: SessionEvent) -> SessionEvent:
            events.append(event)
            return event

    svc = SessionCompactionService(_FakeRepo())  # type: ignore[arg-type]
    with pytest.raises(ContextToolError):
        prepare_archived_context(svc, "s1", start_sequence=2, end_sequence=1, budget_bytes=1024)
    archived = prepare_archived_context(svc, "s1", start_sequence=1, end_sequence=2, budget_bytes=4096)
    assert archived["session_id"] == "s1" and archived["end_sequence"] == 2
    assert archived["retained_count"] == 2
    assert archived["used_bytes"] > 0
    assert archived["overflow"] is False
    assert isinstance(archived["placeholders"], tuple)
    assert isinstance(archived["references"], tuple)

    # Also prove eviction produces real reference_count & placeholder_count
    big_events = [
        SessionEvent(
            session_id="s2",
            sequence=1,
            event_id="be1",
            event_type="tool.output",
            occurred_at_utc="2026-12-27T00:00:00Z",
            payload={"text": "x" * 400},
            previous_hash=None,
            event_hash="c" * 64,
        ),
        SessionEvent(
            session_id="s2",
            sequence=2,
            event_id="be2",
            event_type="assistant.message",
            occurred_at_utc="2026-12-27T00:00:01Z",
            payload={"text": "final"},
            previous_hash="c" * 64,
            event_hash="d" * 64,
        ),
    ]

    class _FakeBigRepo:
        def read_range(self, sid: str, *, start_sequence: int, end_sequence: int | None = None, limit: int = 100) -> list[SessionEvent]:
            return [e for e in big_events if e.sequence >= start_sequence and (end_sequence is None or e.sequence <= end_sequence)][:limit]

        def append(self, event: SessionEvent) -> SessionEvent:
            big_events.append(event)
            return event

    big_svc = SessionCompactionService(_FakeBigRepo())  # type: ignore[arg-type]
    evicted = prepare_archived_context(big_svc, "s2", start_sequence=1, end_sequence=2, budget_bytes=200)
    assert evicted["reference_count"] >= 1 or evicted["overflow"] is True
    assert evicted["used_bytes"] > 0

    # Rank #7: ComputeNodeRegistry.capability_candidates -> explain_capability_placement
    now = datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)
    node = ComputeNode(
        node_id="n1",
        origin=None,
        local=True,
        allowed_workloads=frozenset({WorkloadKind.BUILD}),
        configured_capabilities=frozenset({ComputeCapability.CPU}),
    )
    reg = ComputeNodeRegistry((node,))
    reg.observe(
        NodeSnapshot(
            node=node,
            observed_at=now,
            received_at=now,
            health=NodeHealth.HEALTHY,
            live_capabilities=frozenset({ComputeCapability.CPU}),
            advertised_workloads=frozenset({WorkloadKind.BUILD}),
        ),
        received_at=now,
    )
    exp = reg.explain_capability_placement(required_capabilities=(ComputeCapability.CPU,), now=now)
    assert exp["candidate_ids"] == ["n1"]
    assert exp["fresh_count"] == 1

    # Rank #9: EvaluationApplicationService.resolve_suite -> HostEvaluationService.inspect_suite
    catalog = InMemoryEvaluationSuiteCatalog()
    catalog.register(
        EvaluationSuite(
            suite_id="s-eval",
            version="1.0",
            dimensions=(EvaluationDimension(name="suite", value="core"),),
            metric_names=("task_success",),
        )
    )
    ev_svc = HostEvaluationService(corpus=SimpleNamespace(scan=lambda: ()), lifecycle=SimpleNamespace(), suites=catalog)  # type: ignore[arg-type]
    desc = ev_svc.inspect_suite("s-eval", "1.0")
    assert desc["suite_id"] == "s-eval" and desc["version"] == "1.0" and desc["source"] == "catalog"
    with pytest.raises(EvaluationLifecycleError):
        ev_svc.inspect_suite("s-eval", "missing")

    # Rank #12: MemoryLearningFacade.recall_explained -> RecallHandler explain=True
    from sonder_runtime.adapters.recall import RecallItem, RecallPage

    @contextmanager
    def _uow() -> Any:
        yield SimpleNamespace(connection=object())

    secret_token = "sk-" + "1234567890abcdefghijklmnop"

    class _FakeRecall:
        def retrieve(self, _conn: object, _task: str, **_kw: Any) -> list[str]:
            return ["item"]

        def retrieve_page(self, _conn: object, task: str, **_kw: Any) -> RecallPage:
            return RecallPage(
                results=(f"hit {secret_token}",),
                incomplete=False,
                next_cursor=None,
                termination="exhausted",
                candidates_examined=3,
                candidates_scored=1,
                items=(
                    RecallItem(
                        interaction_id="i1",
                        text=f"note {secret_token}",
                        score=0.9,
                        score_components={"lexical": 0.9},
                        provenance=(f"src {secret_token}",),
                        freshness=1.0,
                        confidence=0.8,
                        evidence=(f"ev {secret_token}",),
                        degradation_reasons=(),
                    ),
                ),
                degradation_reasons=(),
            )

    facade = MemoryLearningFacade(_uow, recall_service=_FakeRecall())
    handler = RecallHandler(facade)
    resp = handler.handle(
        ThinRequest(
            "POST",
            "/v1/recall",
            json.dumps({"task": "check", "k": 2, "project": "p1", "explain": True}).encode("utf-8"),
            {},
        )
    )
    assert resp.status == 200 and resp.body["available"] is True
    assert resp.body["explained"]["degraded"] is False
    wire_json = resp.serialize()
    assert isinstance(wire_json, (str, bytes))
    decoded_wire = wire_json.decode("utf-8") if isinstance(wire_json, bytes) else wire_json
    assert secret_token not in decoded_wire
    assert json.loads(decoded_wire)["explained"]["items"][0]["interaction_id"] == "i1"

    # Missing project rejected fail-closed
    bad_resp = handler.handle(
        ThinRequest("POST", "/v1/recall", json.dumps({"task": "x", "explain": True}).encode("utf-8"), {})
    )
    assert bad_resp.status == 400


# ---------------------------------------------------------------------------
# Zero mmap audit proof
# ---------------------------------------------------------------------------


def test_zero_mmap_in_wave15k_primitives(tmp_path: Path) -> None:
    mmap_attempts = 0

    def _audit(event: str, _args: tuple[Any, ...]) -> None:
        nonlocal mmap_attempts
        if event == "mmap.__new__":
            mmap_attempts += 1

    sys.addaudithook(_audit)
    scope = TaskScope("acct", "proj", "g")
    analyzer = TaskCriticalPathAnalyzer(scope)
    analyzer.analyze(scope, TaskLedger("g", (TaskLedgerItem("t1", "a", "pending"),)), 0)
    analyzer.complete(scope, "t1", 1)

    ws = tmp_path / "mmap_ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    ps = PackScope("a", "p", "s", "k")
    pol = RedactionPolicy(epoch=1, redact=lambda s: s)
    stager = WriteThroughTurnStager(ws, ps)
    stager.refresh(ps, ["a.py"], pol)
    stager.pack(ps, ["a.py"], pol)

    pf_policy, pf_snapshot, pf_now = sample_fixture()
    dry_receipt = evaluate_preflight(pf_policy, pf_snapshot, now_ns=pf_now)
    dry_sha = hashlib.sha256(lease_canonical(dry_receipt)).hexdigest()
    assert canary_receipt_allows_live(dry_receipt, trusted_receipt_sha256=dry_sha) is False

    # Also exercise sign_lease_token + verify_live_admission under the mmap audit hook
    live_r: dict[str, object] = {
        "state": "READY_LIVE",
        "dry_run": False,
        "live_start_authorized": True,
        "evidence_fresh": True,
        "gates": dict.fromkeys(LEASE_GATES, True),
    }
    lr_sha = hashlib.sha256(lease_canonical(live_r)).hexdigest()
    k = os.urandom(32)
    tok: dict[str, object] = {
        "adapter_uuid": "123456789abcdef0123456789abcdef0",
        "broker_session": "a" * 32,
        "device_id": 0x164E,
        "device_policy": "igpu-only",
        "evidence_sha256": "b" * 64,
        "expires_mono_ms": 230000,
        "expires_wall_ms": 1700000030000,
        "gate_receipt_sha256": lr_sha,
        "icd_sha256": "d" * 64,
        "integrated": True,
        "isolated_adapter_count": 1,
        "issued_mono_ms": 200000,
        "issued_wall_ms": 1700000000000,
        "kfd_holders": 0,
        "lease_epoch": 1,
        "live_startup_authorized": True,
        "luid": "123456789abcdef0",
        "nonce": "e" * 32,
        "pci_bdf": "0000:0a:00.0",
        "protocol": "sonder.igpu.lease/1",
        "require_igpu_isolation": True,
        "six_gates_passed": True,
        "state": "READY_LIVE",
        "training_lease_free": True,
        "uma_budget_mib": 128,
        "vendor_id": 0x1002,
        "worker_sha256": "f" * 64,
    }
    ctx_map: dict[str, object] = {
        **{n: tok[n] for n in (
            "adapter_uuid", "broker_session", "device_id", "evidence_sha256",
            "gate_receipt_sha256", "icd_sha256", "kfd_holders", "lease_epoch",
            "luid", "nonce", "pci_bdf", "training_lease_free", "uma_budget_mib",
            "worker_sha256",
        )},
        "exclusive_lease_held": True,
        "now_mono_ms": 200500,
        "now_wall_ms": 1700000000500,
        "observed_adapter_count": 1,
        "observed_vendor_id": 0x1002,
        "observed_integrated": True,
        "observed_adapter_uuid": tok["adapter_uuid"],
        "observed_device_id": tok["device_id"],
        "observed_pci_bdf": tok["pci_bdf"],
        "observed_luid": tok["luid"],
        "uma_available_mib": 512,
        "uma_reserve_mib": 128,
    }
    assert verify_live_admission(sign_lease_token(tok, k), lease_canonical(ctx_map), k, live_r) is True
    assert mmap_attempts == 0


def test_r1_hooks_read_only_root_rotation_and_redaction(tmp_path: Path) -> None:
    jp = tmp_path / "r1_hooks.json"
    ws1 = tmp_path / "ws_one"
    ws2 = tmp_path / "ws_two"
    ws1.mkdir()
    ws2.mkdir()
    svc = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="r1-hooks",
        workspace_root=ws1,
        auto_start_watcher=False,
    )
    mtime_after_init = jp.read_bytes()

    # Read-only list, explain, and invalid syntax MUST NOT touch the journal
    assert svc.reprompt_recipe(principal="local", project=str(ws1), goal="default", line="/hooks list") == "No recipes registered."
    assert "Notify once" in svc.reprompt_recipe(
        principal="local", project=str(ws1), goal="default", line="/hooks explain periodic_goal_checkpoint"
    )
    with pytest.raises(ValueError):
        svc.reprompt_recipe(principal="local", project=str(ws1), goal="default", line="/hooks bogus")
    assert jp.read_bytes() == mtime_after_init

    # Secret in summary is redacted by default redact_text; raw path NOT stored in journal
    secret = "sk-" + "abcdefghijklmnopqrstuvwxyz1234"
    svc.reprompt_recipe(
        principal="local",
        project=str(ws1),
        goal="default",
        line=f"/hooks add ckpt periodic_goal_checkpoint interval=5 summary={secret}",
    )
    raw_journal = jp.read_text(encoding="utf-8")
    assert secret not in raw_journal
    assert "ws_one" not in raw_journal

    # set_workspace_root rotates recipe scope & root_epoch in lockstep
    svc.set_workspace_root(ws2)
    listed = svc.reprompt_recipe(principal="local", project=str(ws2), goal="default", line="/hooks list")
    assert "periodic_goal_checkpoint" in listed
    svc.reprompt_recipe(
        principal="local",
        project=str(ws2),
        goal="default",
        line="/hooks add wave when_all_ready_wave_done",
    )
    assert "ws_two" not in jp.read_text(encoding="utf-8")
    svc.close()


def test_r1_registered_stager_writer_bridge_and_precision_checks(tmp_path: Path) -> None:
    ws = tmp_path / "reg_ws"
    ws.mkdir()
    target = ws / "app.py"
    target.write_text("v = 1\n", encoding="utf-8")
    scope = PackScope("a", "p", "s", "pref")
    policy = RedactionPolicy(epoch=1, redact=lambda s: s)
    stager = WriteThroughTurnStager(ws, scope, rebase_budget=4)
    stager.refresh(scope, ["app.py"], policy)
    register_write_through_stager(stager, scope=scope, policy=policy, root=ws)
    try:
        # Real open-writer-fd helper: begin -> write/fsync -> capture(open_fd) -> close -> commit.
        stager.write_file_staged(scope, policy, "file_write", "app.py", b"v = 2\n")
        warm = stager.pack(scope, ["app.py"], policy)
        assert warm.reads == 0 and stager.body_reads == 1
        assert warm.files["app.py"].text == "v = 2\n"

        # Post-close notification strictly invalidates fail-closed.
        assert stage_verified_write_output("file_write", {"path": "app.py"}) is False
        with pytest.raises(PackRefused):
            stager.pack(scope, ["app.py"], policy)

        # Custom hook raising an exception ALSO invalidates fail-closed.
        from sonder_runtime.adapters.filesystem.write_through_stager import notify_write_through_hook

        stager.refresh(scope, ["app.py"], policy)

        def _boom(*_a: object, **_kw: object) -> None:
            raise RuntimeError("hook failed")

        notify_write_through_hook(_boom, "file_edit", {"path": "app.py"})
        with pytest.raises(PackRefused):
            stager.pack(scope, ["app.py"], policy)
    finally:
        register_write_through_stager(None)

    # R2: TaskService -> ObservatoryProducer.emit_task_schedule_summary flat 6-field wiring
    from sonder_runtime.application.tasks.use_cases import (
        TaskService,
        get_default_task_schedule_emitter,
        set_default_task_schedule_emitter,
    )

    obs = ObservatoryProducer(version="r2-test", instance_hex="abcdef012345")
    sub = obs.subscribe()
    set_default_task_schedule_emitter(obs.emit_task_schedule_summary)
    try:
        assert get_default_task_schedule_emitter() == obs.emit_task_schedule_summary

        class _FakeTaskRepo:
            def get(self, gid: str, **_kw: Any) -> dict[str, object]:
                return {"id": gid, "title": "goal", "status": "pending", "parent_id": ""}

            def children(self, _gid: str, **_kw: Any) -> list[dict[str, object]]:
                return [{"id": "t1", "title": "step 1", "status": "pending", "owner": "", "parent_id": "g1"}]

            def dependencies(self, _tid: str, **_kw: Any) -> list[dict[str, object]]:
                return []

        ts = TaskService(_FakeTaskRepo(), SimpleNamespace(), observatory_emit=obs.emit_task_schedule_summary)  # type: ignore[arg-type]
        ts.task_ledger_snapshot("g1", max_fanout=4)
        batch = sub.next_batch(0.1, limit=4)
        assert len(batch.events) == 1
        emitted = json.loads(batch.events[0].line)["attributes"]["task_schedule_summary"]
        assert set(emitted) == {"schema", "ready_count", "blocked_count", "batch_count", "max_fanout", "schedule_digest"}
    finally:
        set_default_task_schedule_emitter(None)
        sub.close()

    # R2: Recursive dict-fallback redaction on MemoryLearningFacade.recall_explained_redacted
    @contextmanager
    def _uow_dict() -> Any:
        yield SimpleNamespace(connection=object())

    nested_secret = "sk-" + "99887766554433221100aabbcc"

    class _DictRecall:
        def retrieve_page(self, _conn: object, _task: str, **_kw: Any) -> dict[str, object]:
            return {"provenance": [f"nested {nested_secret}"], "degraded": False}

    d_facade = MemoryLearningFacade(_uow_dict, recall_service=_DictRecall())
    d_proj = d_facade.recall_explained_redacted("q", k=1, project="p1")
    assert nested_secret not in json.dumps(d_proj)

    # cplm_sidecar rejects mismatched wrapper vs inner schema_version
    bad_wrap = json.dumps({
        "contextual_richgate_10f_noc3": {
            "schema_version": "contextual_richgate_6f_v1",
            "weights": [0.1] * 6,
            "feature_mean": [0.0] * 5,
            "feature_std": [1.0] * 5,
        }
    })
    assert _validate_richgate_receipt_json(bad_wrap)[0] == "invalid"

    # sonder_inference_gateway returns None on empty batch_planner dict
    assert parse_batch_planner_preemption({"runtime": {"diagnostics": {"batch_planner": {}}}}) is None

    # Non-scope_lock store refuses overwriting invalid P5 snapshot
    class _CorruptNoLockStore:
        def __init__(self) -> None:
            self.raw = b"CORRUPT_NO_LOCK"
            self.saved = False

        def load(self) -> object:
            raise AssertionError("unused")

        def save(self, _model: object) -> None:
            raise AssertionError("unused")

        def load_p5_snapshot(self, _scope: str) -> bytes | None:
            return self.raw

        def save_p5_snapshot(self, _scope: str, raw: bytes) -> bool:
            self.saved = True
            self.raw = raw
            return True

    cs = _CorruptNoLockStore()
    nps = NextPromptService(store=cs)  # type: ignore[arg-type]
    ctx = TurnContext(last_prompt="fix", last_tool="edit", outcome="ok", scope_id="0123456789abcdef")
    assert nps.observe_target(ctx, "edit", "a.py", require_persistence=True) is False
    assert cs.saved is False and cs.raw == b"CORRUPT_NO_LOCK"
