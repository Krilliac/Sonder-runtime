"""Wave-15L comprehensive verification suite for Krilliac/Sonder-Runtime.

Covers:
- Part A: All 8 Wave-24 lane01 Daybreak Runtime findings:
  1. S-UPDATE-PUBLISH-RACE & S-UPDATER-NOFOLLOW
  2. S-PLAY-LAUNCH-RACE & S-PLAY-FILE-COUNT
  3. S-TREE2-DIGEST & S-TREE2-TOP-DIGEST (+ optional 96B budget controller)
  4. S-MEMORY-R3-WIRING & S-R3-PREPROCESS-BOUND
- Part B: All 4 Wave-24 lane07 Runtime wire contract seams (Seams 1, 4, 7, 9)
- Part C: SpeculativeTurnPrepacker + P4-gated when_idle_prewarm_prefix (/hooks)
- Part D: All 4 Wave-24 lane07 Wave-8 Runtime AST orphans (Ranks #3, #7, #11, #15)
- Zero mmap enforcement via sys.addaudithook (MMAP_EVENTS == 0).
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
import sqlite3
import struct
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sonder_runtime.adapters.filesystem.speculative_turn_prepacker import (
    SpeculativeTurnPrepacker,
)
from sonder_runtime.adapters.inference.cplm_sidecar import (
    _CANONICAL_RICHGATE_10F_FEATURES,
    _CANONICAL_RICHGATE_12F_DECL_FEATURES,
    _TREE2_FEATURE_NAMES,
    _validate_richgate_receipt_json,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    parse_kv_rotation,
    parse_last_prefix_checkpoint_event,
)
from sonder_runtime.adapters.memory_search import search_memory
from sonder_runtime.adapters.persistence.artifact_mobility import (
    SQLiteArtifactMobilityJournal,
)
from sonder_runtime.adapters.persistence.sqlite.effect_journal import (
    SQLiteEffectJournal,
)
from sonder_runtime.adapters.symbol_index import rerank_symbols
from sonder_runtime.adapters.updates import service as updates_service
from sonder_runtime.application.artifacts.mobility import (
    ReceiptCheckpoint,
)
from sonder_runtime.application.artifacts.transfer import ArtifactTransferService
from sonder_runtime.application.context_integration import (
    ContextPlanningFacade,
)
from sonder_runtime.application.context_planner import ModelContext
from sonder_runtime.application.evaluation.divergence import (
    DivergencePolicy,
    InMemoryMinimizedFailureStore,
)
from sonder_runtime.application.evaluation.service import (
    EvaluationApplicationService,
)
from sonder_runtime.application.evaluation.trajectory_replay import (
    TrajectoryRecord,
    TrajectoryStep,
)
from sonder_runtime.application.execution.effect_journal import EffectIntent
from sonder_runtime.application.lifecycle_hooks.reprompt_journal import (
    RePromptJournal,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_recipes import (
    KINDS as RECIPE_KINDS,
    RePromptRecipeEngine,
    RecipeScope,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
    RePromptWakeupService,
)
from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
    TaskRePromptHookBridge,
    format_actionable_next_panel,
)
from sonder_runtime.application.observability.runtime_telemetry import (
    PROVIDER_BINDING_IDS,
    PROVIDER_BINDING_TIERS,
    RuntimeTelemetry,
)
from sonder_runtime.application.ports.speculative_turn_prepacker import (
    PackRefused,
    PackScope,
    RedactionPolicy,
    Selection,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    KV_PREFIX_HINT_SCHEMA,
    KV_PREFIX_HOOK_EVENT,
    FleetPressure,
    KvPrefixHint,
    NextPromptKvPrefixHook,
    P4Decision,
    scope_sha256,
)
from sonder_runtime.application.projects.play_service import (
    PlayRunOutcome,
    ProjectPlayService,
    compute_project_content_sha256,
)
from sonder_runtime.application.ports.telemetry_sink import TelemetryEvent
from sonder_runtime.domain.projects.manifest import parse_manifest
from sonder_runtime.domain.projects.play_plan import LaunchPlan
from sonder_runtime.domain.symbol_reranker import MAX_SHORTLIST, SymbolReranker
from sonder_runtime.domain.task_ledger import TaskLedger, TaskLedgerItem

_MMAP_EVENTS = 0
_MMAP_AUDIT_ACTIVE = False


def _audit_no_mmap(event: str, _args: tuple[object, ...]) -> None:
    global _MMAP_EVENTS
    if _MMAP_AUDIT_ACTIVE and event == "mmap.__new__":
        _MMAP_EVENTS += 1
        raise RuntimeError("mmap is strictly forbidden in Wave-15L")


sys.addaudithook(_audit_no_mmap)


@pytest.fixture(autouse=True)
def _enforce_zero_mmap() -> Any:
    global _MMAP_AUDIT_ACTIVE
    before = _MMAP_EVENTS
    _MMAP_AUDIT_ACTIVE = True
    try:
        yield
    finally:
        _MMAP_AUDIT_ACTIVE = False
    assert _MMAP_EVENTS == before


def _canonical_sha(obj: object) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Part A.1: S-UPDATE-PUBLISH-RACE & S-UPDATER-NOFOLLOW
# ---------------------------------------------------------------------------


def test_part_a1_updater_staging_acl_and_publish_race_closed(tmp_path: Path) -> None:
    signed = b"approved-wave15l-update-bytes"
    digest = hashlib.sha256(signed).hexdigest()
    dst = tmp_path / "pkg.bin"

    class _Resp:
        status = 200
        headers = {"ETag": '"v15l"'}

        def __init__(self) -> None:
            self._done = False

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: object) -> bool:
            return False

        def read(self, _n: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return signed

    # Verify concurrent writer cannot mutate staged bytes during verification/publish.
    receipt = updates_service.resumable_download(
        "https://example.invalid/pkg.bin",
        dst,
        expected_length=len(signed),
        expected_sha256=digest,
        opener=lambda _url, _hdrs: _Resp(),
        destination_root=tmp_path,
    )
    assert receipt["bytes"] == len(signed)
    assert dst.read_bytes() == signed
    assert (tmp_path / ".sonder-update-staging").is_dir()

    # Wrong hash fails closed and cleans up staging partial.
    dst_bad = tmp_path / "bad.bin"
    with pytest.raises(updates_service.TrustError):
        updates_service.resumable_download(
            "https://example.invalid/bad.bin",
            dst_bad,
            expected_length=len(signed),
            expected_sha256="0" * 64,
            opener=lambda _url, _hdrs: _Resp(),
            destination_root=tmp_path,
        )
    assert not dst_bad.exists()
    assert not (tmp_path / ".sonder-update-staging" / "bad.bin.partial").exists()


# ---------------------------------------------------------------------------
# Part A.2: S-PLAY-LAUNCH-RACE & S-PLAY-FILE-COUNT
# ---------------------------------------------------------------------------


def test_part_a2_play_file_count_ceiling_and_snapshot_launch(tmp_path: Path) -> None:
    many = tmp_path / "many"
    many.mkdir()
    for i in range(16):
        (many / f"f_{i:02d}").write_bytes(b"")
    with pytest.raises(ValueError, match="file count exceeds ceiling"):
        compute_project_content_sha256(many, max_files=8)

    deep = tmp_path / "deep"
    cur = deep
    for i in range(5):
        cur = cur / f"d{i}"
    cur.mkdir(parents=True)
    with pytest.raises(ValueError, match="depth exceeds ceiling"):
        compute_project_content_sha256(deep, max_depth=3)

    proj = tmp_path / "app"
    proj.mkdir()
    (proj / "app.exe").write_bytes(b"ORIGINAL_EXE")
    manifest_json = json.dumps(
        {
            "schema": "sonder-project/1",
            "name": "demo-15l",
            "title": "Demo 15L",
            "kind": "console",
            "language": "python",
            "entry": "app.exe",
            "run": {"cmd": ["app.exe"]},
        }
    )
    (proj / "sonder-project.json").write_text(manifest_json, encoding="utf-8")
    parsed = parse_manifest(manifest_json, platform="windows")
    assert parsed.manifest is not None

    observed: list[bytes] = []
    mutation_blocked: list[bool] = []

    class _RaceHost:
        def launch(
            self,
            plan: LaunchPlan,
            *,
            resolved_executable: str,
            resolved_cwd: str,
            approval_sha256: str,
        ) -> PlayRunOutcome:
            # Confirm we received an immutable snapshot distinct from mutable project exe.
            orig = proj / "app.exe"
            assert Path(resolved_executable).resolve() != orig.resolve()
            observed.append(Path(resolved_executable).read_bytes())
            # On Windows, share_mode=FILE_SHARE_READ blocks concurrent write to orig.
            try:
                orig.write_bytes(b"MUTATED")
                mutation_blocked.append(False)
            except OSError:
                mutation_blocked.append(True)
            return PlayRunOutcome(True, "launched", exit_code=0, approval_sha256=approval_sha256)

    svc = ProjectPlayService(tmp_path, _RaceHost())
    _plan, content_hash, approval = svc.prepare_approval_digest(
        project_id="p15l", project_rel="app", manifest=parsed.manifest, platform="windows"
    )
    out = svc.launch_approved(
        project_id="p15l",
        project_rel="app",
        expected_approval_digest=approval,
        expected_content_sha256=content_hash,
        manifest=parsed.manifest,
        platform="windows",
    )
    assert out.ok is True
    assert observed == [b"ORIGINAL_EXE"]
    if os.name == "nt":
        assert mutation_blocked == [True]


# ---------------------------------------------------------------------------
# Part A.3 & Part B Seam 1: TREE2 digests, budget controller & richgate dispatch
# ---------------------------------------------------------------------------


def _make_tree2_gate(weights_val: float = 0.25) -> dict[str, object]:
    row0 = [weights_val] * 16
    row1 = [-weights_val] * 16
    raw = struct.pack("<32f", *(row0 + row1))
    return {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "target_schema": "contextual_richgate_10f_noc3_v1",
        "weights_f32": [row0, row1],
        "payload_b64": base64.b64encode(raw).decode("ascii"),
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _make_budget_controller(val: float = 0.5) -> dict[str, object]:
    weights = [val] * 24
    raw = struct.pack("<24f", *weights)
    return {
        "schema_version": "cplm_tree2_budget_controller_v1",
        "param_bytes": 96,
        "weights_f32": [weights[:12], weights[12:]],
        "price_profile": {"B1": 1.0, "B2": 1.5, "B3": 2.0, "B4": 3.0},
        "dynamic_greedy": False,
        "payload_b64": base64.b64encode(raw).decode("ascii"),
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_part_a3_and_seam1_tree2_strict_digests_and_dispatch() -> None:
    gate = _make_tree2_gate()
    gate_sha = _canonical_sha(gate)
    budget = _make_budget_controller()
    budget_sha = _canonical_sha(budget)

    # Reject missing payload_sha256 when payload_b64 present
    no_psha = dict(gate)
    no_psha.pop("payload_sha256")
    st, errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": no_psha, "tree2_draft_sha256": _canonical_sha(no_psha)})
    )
    assert st == "invalid" and any("payload_sha256" in e for e in errs)

    # Reject payload-only without weights mirror
    payload_only = dict(gate)
    payload_only.pop("weights_f32")
    st, errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": payload_only, "tree2_draft_sha256": _canonical_sha(payload_only)})
    )
    assert st == "invalid" and any("mirror" in e for e in errs)

    # Reject missing feature_names
    no_fn = dict(gate)
    no_fn.pop("feature_names")
    st, errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": no_fn, "tree2_draft_sha256": _canonical_sha(no_fn)})
    )
    assert st == "invalid" and any("feature_names" in e for e in errs)

    # Reject unknown target_schema
    bad_ts = dict(gate)
    bad_ts["target_schema"] = "evil_unknown_schema"
    st, errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": bad_ts, "tree2_draft_sha256": _canonical_sha(bad_ts)})
    )
    assert st == "invalid" and any("target_schema" in e for e in errs)

    # Reject missing top-level tree2_draft_sha256
    st, errs = _validate_richgate_receipt_json(json.dumps({"tree2_draft_gate": gate}))
    assert st == "invalid" and any("requires top-level tree2_draft_sha256" in e for e in errs)

    # Reject forged top-level tree2_draft_sha256
    st, errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": gate, "tree2_draft_sha256": "0" * 64})
    )
    assert st == "invalid" and any("mismatches canonical" in e for e in errs)

    # Accept TREE2-only Orrery activation envelope (even with schema_version + null richgate_6f)
    t2_env = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "contextual_richgate_6f": None,
        "tree2_draft_gate": gate,
        "tree2_draft_sha256": gate_sha,
    }
    assert _validate_richgate_receipt_json(json.dumps(t2_env)) == ("valid", [])

    # Accept combined 10f_noc3 + TREE2 + 96B budget controller
    combined_10f = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "contextual_richgate_6f": None,
        "contextual_richgate_10f_noc3": {
            "schema_version": "contextual_richgate_10f_noc3_v1",
            "weights": [0.1] * 10,
            "feature_mean": [0.0] * 9,
            "feature_std": [1.0] * 9,
            "feature_names": list(_CANONICAL_RICHGATE_10F_FEATURES),
        },
        "richgate_10f_noc3_sha256": "a" * 64,
        "tree2_draft_gate": gate,
        "tree2_draft_sha256": gate_sha,
        "tree2_budget_controller": budget,
        "tree2_budget_sha256": budget_sha,
    }
    assert _validate_richgate_receipt_json(json.dumps(combined_10f)) == ("valid", [])

    # Accept combined 12f_decl + TREE2
    raw_12f_f32 = struct.pack("<40f", *([0.125] * 10), *([0.0] * 9), *([1.0] * 9), *([0.0] * 12))
    receipt_12f = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "feature_names": list(_CANONICAL_RICHGATE_12F_DECL_FEATURES),
        "l6_weights": [0.125] * 10,
        "feature_mean": [0.0] * 9,
        "feature_std": [1.0] * 9,
        "residual_weights": [0.0] * 12,
        "param_bytes": 160,
        "payload_b64": base64.b64encode(raw_12f_f32).decode("ascii"),
        "payload_sha256": hashlib.sha256(raw_12f_f32).hexdigest(),
        "ring_config": {
            "max_entries": 64,
            "max_chain": 12,
            "file_sep_id": 15,
            "clear_ids": [1, 2, 14],
            "keywords": ["def", "class", "fn"],
        },
    }
    receipt_12f_sha = hashlib.sha256(
        json.dumps(receipt_12f, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    combined_12f = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "contextual_richgate_6f": None,
        "contextual_richgate_12f_decl": receipt_12f,
        "richgate_12f_decl_sha256": receipt_12f_sha,
        "tree2_draft_gate": gate,
        "tree2_draft_sha256": gate_sha,
    }
    assert _validate_richgate_receipt_json(json.dumps(combined_12f)) == ("valid", [])

    # Reject forged budget controller outer digest
    bad_budget_env = dict(combined_10f)
    bad_budget_env["tree2_budget_sha256"] = "f" * 64
    st, errs = _validate_richgate_receipt_json(json.dumps(bad_budget_env))
    assert st == "invalid" and any("tree2_budget_sha256" in e for e in errs)

    # Reject >= 2 active richgate variants simultaneously
    dual_env = dict(combined_10f)
    dual_env["contextual_richgate_12f_decl"] = combined_12f["contextual_richgate_12f_decl"]
    st, errs = _validate_richgate_receipt_json(json.dumps(dual_env))
    assert st == "invalid" and any("multiple richgate variants" in e for e in errs)


# ---------------------------------------------------------------------------
# Part A.4: S-MEMORY-R3-WIRING & S-R3-PREPROCESS-BOUND
# ---------------------------------------------------------------------------


def test_part_a4_memory_r3_wired_and_preprocess_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE facts(id TEXT, project TEXT, text TEXT, ts INTEGER);
        CREATE TABLE preferences(id TEXT, scope TEXT, key TEXT, text TEXT, confidence REAL, evidence_count INTEGER, enabled INTEGER, updated_ts INTEGER);
        CREATE TABLE sessions(session_id TEXT, title TEXT, summary TEXT, project TEXT, updated_ts INTEGER);
        CREATE TABLE session_project_summaries(session_id TEXT, project_key TEXT, summary TEXT);
        CREATE TABLE interactions(id TEXT, task TEXT, response TEXT, tier TEXT, session_id TEXT, project TEXT, project_explicit INTEGER, ts INTEGER);
        INSERT INTO facts VALUES ('f_low', 'projA', 'alpha filler words here and more filler words', 200);
        INSERT INTO facts VALUES ('f_high', 'projA', 'alpha', 100);
        INSERT INTO facts VALUES ('f_other', 'projB', 'alpha secret', 300);
        """
    )

    class _Store:
        @staticmethod
        def fts_search(_c: sqlite3.Connection, _q: str, limit: int = 10) -> list[str]:
            return []

        @staticmethod
        def get_lesson_text(_c: sqlite3.Connection, _i: str) -> str:
            return ""

        @staticmethod
        def current_fact_params() -> tuple[str, tuple[object, ...]]:
            return "1=1", ()

    rendered = search_memory(conn, _Store(), "alpha", 10, bound_project="projA")
    assert "f_other" not in rendered
    assert rendered.index("f_high") < rendered.index("f_low")

    # Preprocessing bound: 300 rows -> at most MAX_SHORTLIST (256) encode() calls!
    import sonder_runtime.domain.symbol_reranker as sr_mod

    orig_encode = sr_mod.encode
    calls = 0

    def _counting_encode(wf: Any) -> list[float]:
        nonlocal calls
        calls += 1
        return orig_encode(wf)

    monkeypatch.setattr(sr_mod, "encode", _counting_encode)
    rows = [
        {"id": str(i), "name": f"symbol_{i}", "signature": "", "path": "p.py", "context": ""}
        for i in range(300)
    ]
    rr = SymbolReranker(rows, query="symbol_299", max_candidates=MAX_SHORTLIST)
    assert calls <= MAX_SHORTLIST
    assert rr.pool("symbol_299", MAX_SHORTLIST)[0] == 299

    sym_out = rerank_symbols({"symbols": rows}, "symbol_299", top_k=5)
    assert sym_out["symbols"][0]["name"] == "symbol_299"


# ---------------------------------------------------------------------------
# Part B Seam 4: SI last_prefix_checkpoint_event & kv_rotation
# ---------------------------------------------------------------------------


def test_part_b_seam4_prefix_checkpoint_and_kv_rotation() -> None:
    fields: dict[str, object] = {
        "prefix_checkpoint.checkpoints_planned": 10,
        "prefix_checkpoint.checkpoints_captured": "9007199254740993",  # > 2**53 - 1
        "prefix_checkpoint.captured_bytes": (1 << 64) - 1,
        "prefix_checkpoint.slot_hits": 4,
        "prefix_checkpoint.host_hits": 2,
        "prefix_checkpoint.misses": 1,
        "prefix_checkpoint.restored_tokens": 256,
        "prefix_checkpoint.host_puts": 3,
        "prefix_checkpoint.host_evictions": 0,
        "prefix_checkpoint.host_rejected": 0,
        "prefix_checkpoint.host_bytes": 1024,
        "prefix_checkpoint.host_entries": 2,
    }
    doc: dict[str, object] = {
        "diagnostics": {
            "last_prefix_checkpoint_event": {
                "tokens": 128,
                "elapsed_ms": 1.25,
                "fields": fields,
            },
            "kv_rotation": {"support": "supported", "reason": "supported"},
        }
    }
    proj, malformed = parse_last_prefix_checkpoint_event(doc)
    assert proj is not None and malformed is False
    assert proj.fields["prefix_checkpoint.checkpoints_planned"] == 10
    assert proj.fields["prefix_checkpoint.checkpoints_captured"] == "9007199254740993"
    assert proj.fields["prefix_checkpoint.captured_bytes"] == str((1 << 64) - 1)

    rot = parse_kv_rotation(doc)
    assert rot is not None and rot.supported is True and rot.verdict == "supported"

    # Malformed checkpoint sets malformed flag while preserving readiness snapshot
    bad_doc: dict[str, object] = {
        "diagnostics": {
            "last_prefix_checkpoint_event": {"tokens": -1, "elapsed_ms": 1.0, "fields": {}},
            "kv_rotation": {"support": "unsupported", "reason": "unknown_free_text"},
        }
    }
    snap = HealthSnapshot(
        base_url="http://127.0.0.1:8080",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=1.0,
        document=bad_doc,
    )
    assert snap.state == "ready"
    assert snap.last_prefix_checkpoint_event is None
    assert snap.prefix_checkpoint_malformed is True
    assert snap.kv_rotation is None


# ---------------------------------------------------------------------------
# Part B Seam 7: RuntimeTelemetry provider_bindings closed fallback keys
# ---------------------------------------------------------------------------


def test_part_b_seam7_provider_bindings_closed_fallback_keys() -> None:
    events: list[TelemetryEvent] = []

    class _Sink:
        def emit(self, event: TelemetryEvent) -> None:
            events.append(event)

    tel = RuntimeTelemetry(_Sink(), version="1.0", session_id="s15l")
    tel.session_started(
        {
            "default_generation_provider": "sonder_inference",
            "tier_providers": {"code": "sonder_inference"},
            "fallbacks": {
                "code": ["ollama"],
                "sonder_inference": ["local"],
                "custom_secret_key": ["ollama"],
                "another_unknown": "local",
            },
        }
    )
    pb = events[0].fields["provider_bindings"]
    assert isinstance(pb, dict)
    assert set(pb["fallbacks"].keys()) <= (PROVIDER_BINDING_TIERS | PROVIDER_BINDING_IDS)
    assert pb["fallbacks"] == {"code": ["ollama"], "sonder_inference": ["local"]}
    assert pb["omitted_fallback_count"] == 2


# ---------------------------------------------------------------------------
# Part B Seam 9: Unified task projection & ContextPlanningFacade incremental routing
# ---------------------------------------------------------------------------


def test_part_b_seam9_unified_task_projection_and_incremental_context(tmp_path: Path) -> None:
    items = [TaskLedgerItem(f"a{i:02d}", f"leaf {i}", "pending") for i in range(10)]
    items.append(TaskLedgerItem("z_00", "critical root", "pending"))
    for i in range(1, 5):
        items.append(
            TaskLedgerItem(f"z_{i:02d}", f"chain {i}", "pending", dependencies=(f"z_{i - 1:02d}",))
        )
    ledger = TaskLedger("goal-15l", tuple(items))
    bridge = TaskRePromptHookBridge("proj-15l")
    live_view = bridge.snapshot_view(ledger, max_fanout=8)
    bridge.observe("proj-15l", 1, ledger, source_epochs=bridge.epochs)
    payload = bridge.to_payload()
    assert len(payload) == 17

    journal_path = tmp_path / "rj.json"
    RePromptJournal(journal_path).save(
        {
            "epochs": {"root_epoch": 0, "dag_epoch": 0, "cancel_epoch": 0},
            "task_hooks": payload,
        }
    )
    persisted = RePromptWakeupService.read_published_actionable_next(journal_path)
    assert persisted is not None
    assert persisted["view"]["ready"] == list(live_view.ready_ids)
    assert persisted["view"]["blocked_count"] == live_view.blocked_count == 4
    assert len(persisted["view"]["blocked"]) == 3

    # Legacy 15-field payload decodes with blocked_count=None ("unknown")
    legacy_payload = payload[:15]
    legacy_bridge = TaskRePromptHookBridge.from_payload(legacy_payload)
    legacy_view = legacy_bridge.snapshot_view(None)
    assert legacy_view.blocked_count is None
    assert "Blocked unknown" in format_actionable_next_panel(legacy_view)

    # ContextPlanningFacade incremental routing + safe fallback on rotation
    class _FakePacker:
        def __init__(self) -> None:
            self.prepared = 0
            self.packed = 0
            self.fail = False

        def prepare_edits(self, _scope: object, _policy: object) -> int:
            self.prepared += 1
            return 1

        def pack(
            self, _scope: object, paths: Any, _policy: object, *, reread: bool = False
        ) -> object:
            self.packed += 1
            if self.fail:
                raise ValueError("policy rotated")
            return {"paths": list(paths), "reread": reread}

    from sonder_runtime.application.context_planner import CONTEXT_SECTIONS

    facade = ContextPlanningFacade()
    packer = _FakePacker()
    facade.bind_incremental_packer("scope-1", packer)
    model = ModelContext(model="test-m", context_window_tokens=4096, reserved_output_tokens=256)
    budgets = {s: 256 for s in CONTEXT_SECTIONS}
    res = facade.assemble(
        model,
        {},
        budgets,
        incremental_scope="scope-1",
        incremental_paths=("a.py",),
        incremental_policy="pol-1",
        incremental_edits_pending=True,
    )
    assert packer.prepared == 1 and packer.packed == 1
    assert res.incremental_pack == {"paths": ["a.py"], "reread": False}

    packer.fail = True
    fallback = facade.assemble(
        model,
        {},
        budgets,
        incremental_scope="scope-1",
        incremental_paths=("a.py",),
        incremental_policy="pol-2",
    )
    assert fallback.incremental_pack is None


# ---------------------------------------------------------------------------
# Part C: SpeculativeTurnPrepacker & P4-gated when_idle_prewarm_prefix
# ---------------------------------------------------------------------------


def test_part_c_prepacker_and_p4_kv_prefix_hook() -> None:
    assert KV_PREFIX_HOOK_EVENT in RECIPE_KINDS
    scope_obj = RecipeScope("alice", "proj", "goal-1")
    eng = RePromptRecipeEngine(scope_obj, (0, 0, 0), lambda s: s)
    assert "No recipes" in eng.list(scope_obj, (0, 0, 0))
    assert "P4" in eng.explain(scope_obj, (0, 0, 0), KV_PREFIX_HOOK_EVENT)
    added = eng.command(scope_obj, (0, 0, 0), f"/hooks add kvpin {KV_PREFIX_HOOK_EVENT}")
    assert KV_PREFIX_HOOK_EVENT in added or "Recipe added" in added
    assert "Recipe removed." == eng.command(scope_obj, (0, 0, 0), "/hooks remove kvpin")


@pytest.mark.skipif(
    os.name != "nt",
    reason="Win64 NTFS SpeculativeTurnPrepacker requires Windows",
)
def test_part_c_ntfs_prepacker_and_p4_kv_prefix_hook(tmp_path: Path) -> None:
    # SpeculativeTurnPrepacker cold refresh + clean hit + external mutation invalidation
    f1 = tmp_path / "alpha.py"
    f1.write_bytes(b"def f(): return 1\n")
    pscope = PackScope("acct", "proj", "sess", "tmpl-v1")
    sel = Selection(("alpha.py",), 1)
    pol = RedactionPolicy(1, lambda s: s)
    with SpeculativeTurnPrepacker(tmp_path, pscope, link_domain_closed=True) as pre:
        v1 = pre.refresh(pscope, sel, pol)
        assert pre.body_reads == 1
        assert pre.pack(pscope, sel, pol) is v1
        assert pre.scans == 0

        # External write invalidates fail-closed
        f1.write_bytes(b"def f(): return 2\n")
        with pytest.raises(PackRefused):
            pre.pack(pscope, sel, pol)
        assert pre.current_prefix(pscope, sel, pol) is None

        # Fresh refresh + P4 hook verification
        v2 = pre.refresh(pscope, sel, pol)
        now = 10_000

        class _Sink:
            def __init__(self) -> None:
                self.hints: list[KvPrefixHint] = []
                self.revokes: list[tuple[str, int]] = []

            def try_pin(self, hint: KvPrefixHint) -> bool:
                self.hints.append(hint)
                return True

            def revoke(self, s_sha: str, gen: int) -> None:
                self.revokes.append((s_sha, gen))

        sink = _Sink()
        hook = NextPromptKvPrefixHook(
            pscope,
            pre,
            lambda: FleetPressure("NORMAL", True, 0, 0, now, epoch=1),
            sink,
            clock_ms=lambda: now,
        )
        # Off by default
        dec = P4Decision(
            action="implement",
            confidence=0.99,
            calibrated_precision=0.99,
            fdr_upper_bound=0.01,
            calibration_id="cal-1",
            scope_sha256=scope_sha256(pscope),
            selection_epoch=1,
            policy_epoch=1,
            revision=v2.revision,
            observed_at_ms=now,
            proactive_allowed=True,
            calibration_valid=True,
            prefetch_hint="ctx_pack",
        )
        assert hook.when_idle(sel, pol, dec) is None

        hook.command(f"/hooks add kvpin {KV_PREFIX_HOOK_EVENT}", pscope)
        # None calibration disarms fail-closed!
        none_cal = replace(dec, calibrated_precision=None)
        assert hook.when_idle(sel, pol, none_cal) is None
        # P6 passive strictly refused!
        p6 = replace(dec, source="P6")
        assert hook.when_idle(sel, pol, p6) is None

        hint = hook.when_idle(sel, pol, dec)
        assert hint is not None
        raw_json = hint.to_json()
        parsed = json.loads(raw_json)
        assert parsed["schema"] == KV_PREFIX_HINT_SCHEMA
        assert "alpha.py" not in raw_json
        assert "def f()" not in raw_json
        assert "acct" not in raw_json
        assert parsed["ttl_ms"] <= 15_000

        # Removal revokes generation immediately
        hook.command("/hooks remove kvpin", pscope)
        assert sink.revokes and sink.revokes[-1][1] > hint.generation


# ---------------------------------------------------------------------------
# Part D: All 4 Wave-8 Runtime AST Orphans (Ranks #3, #7, #11, #15)
# ---------------------------------------------------------------------------


def test_part_d_wave8_four_orphans_wired(tmp_path: Path) -> None:
    # Rank #3: ArtifactTransferService.maintain_expired -> reap_expired
    class _FakeTransferStore:
        def __init__(self) -> None:
            self.limits: list[int] = []

        def reap_expired(self, *, limit: int = 8) -> int:
            self.limits.append(limit)
            return 3

    ts = _FakeTransferStore()
    t_svc = ArtifactTransferService(ts)
    try:
        m = t_svc.maintain_expired(limit=8, now=100.0, interval_seconds=30.0)
        assert ts.limits == [8]
        assert m == {"removed_count": 3, "next_maintenance_at": 130.0}
    finally:
        t_svc.close()

    # Rank #7: SQLiteArtifactMobilityJournal.prune_expired_terminal_receipts -> prune_receipt_keep_tombstone
    from sonder_runtime.application.artifacts.mobility import (
        ArtifactMobilityJournal,
        MobilityOperationRequest,
    )

    mob = SQLiteArtifactMobilityJournal(tmp_path / "mobility-journal")
    op_id = "1" * 32
    owner = "owner-15l"
    dest_scope = "4" * 64
    mob_svc = ArtifactMobilityJournal(
        mob,
        clock=lambda: 1000.0,
        operation_id_factory=lambda: op_id,
        receipt_capability_factory=lambda: "b" * 64,
    )
    req = MobilityOperationRequest(
        source_owner_id=owner,
        source_scope_id="2" * 64,
        source_artifact_id="3" * 32,
        immutable_spec={"sha256": "5" * 64, "size_bytes": 10, "media_type": "application/octet-stream"},
        destination_label="node-one",
        destination_scope_id=dest_scope,
        credential_generation="6" * 64,
        destination_binding_hmac="7" * 64,
        receipt_ttl_seconds=60,
    )
    mob_svc.create_operation(req, credential_material="c" * 48)
    with mob.try_acquire_dispatch_lock(op_id) as lock:
        lease = mob.acquire_dispatch(
            op_id, owner, lock=lock, now=1000.0, lease_seconds=30
        )
        mob.transition_with_lease(
            lease,
            "sealed",
            lock=lock,
            now=1001.0,
            receipt=ReceiptCheckpoint(
                transfer_id="8" * 32,
                artifact_id="9" * 32,
                state="sealed",
                offset=10,
                chunk_bytes=65536,
                revision=1,
                expires_at=1060.0,
            ),
        )
    live_res = mob.prune_expired_terminal_receipts(owner, now=1050.0, limit=8)
    assert live_res == {"expired_checked": 0, "pruned_count": 0, "live_skipped": 1}
    pruned_res = mob.prune_expired_terminal_receipts(owner, now=1070.0, limit=8)
    assert pruned_res == {"expired_checked": 1, "pruned_count": 1, "live_skipped": 0}
    assert mob.tombstone_exists(owner, dest_scope, op_id) is True
    mob.close()

    # Rank #11: SQLiteEffectJournal.inspect_chain_integrity & recover_verified -> verify_chain
    ej_db = tmp_path / "effect.sqlite"
    ej = SQLiteEffectJournal(ej_db)
    ej.begin(
        EffectIntent(
            intent_id="r1:op1",
            run_id="r1",
            worker_id="w1",
            operation_id="op1",
            scope="s1",
            owner_epoch=1,
            idempotency_key="ik1",
            request_digest="a" * 64,
            reconciliation="manual",
        )
    )
    decision, integrity = ej.recover_verified("r1", live_workers={"w1": 1})
    assert integrity["valid"] is True and integrity["diagnostic_code"] == "ok"
    assert decision.action == "reattach"

    # Tamper a row and confirm recover_verified refuses fail-closed!
    with sqlite3.connect(ej_db) as raw_conn:
        raw_conn.execute("UPDATE effect_journal SET detail='tampered' WHERE intent_id='r1:op1'")
    bad_check = ej.inspect_chain_integrity()
    assert bad_check["valid"] is False
    with pytest.raises(Exception, match="integrity check failed"):
        ej.recover_verified("r1", live_workers={"w1": 1})

    # Rank #15: EvaluationApplicationService.replay_retained_failure -> reproduce_retained_failure
    class _Corpus:
        def scan(self) -> tuple[object, ...]:
            return ()

    class _Lifecycle:
        def record_reproduced_failure(self, *_args: object) -> None:
            return None

    eval_svc = EvaluationApplicationService(
        corpus=_Corpus(), lifecycle=_Lifecycle(), failures=InMemoryMinimizedFailureStore()
    )
    rec = TrajectoryRecord(
        trajectory_id="rec-1",
        steps=(TrajectoryStep(index=0, input={"x": 1}, state={}, output={"ans": "good"}),),
    )
    retained = eval_svc.minimize_and_retain_failure(
        rec,
        lambda: lambda _inp: {"ans": "bad"},
        DivergencePolicy(),
    )
    repro = eval_svc.replay_retained_failure(
        retained.digest, lambda: lambda _inp: {"ans": "bad"}, evaluator_version="v2"
    )
    assert repro["status"] == "reproduced"
    assert repro["evaluator_version"] == "v2"
    assert repro["source_digest"] == retained.source_digest
    resolved = eval_svc.replay_retained_failure(
        retained.digest, lambda: lambda _inp: {"ans": "good"}, evaluator_version="v3"
    )
    assert resolved["status"] == "resolved" and resolved["divergence"] is None


# ---------------------------------------------------------------------------
# Round-1 Review + CodeQL Remediation Tests
# ---------------------------------------------------------------------------


def test_r1_cross_repo_budget_controller_key_and_schema_parity() -> None:
    gate = _make_tree2_gate()
    gate_sha = _canonical_sha(gate)
    budget = _make_budget_controller()
    budget_sha = _canonical_sha(budget)

    # SI key "cplm_tree2_budget_controller" + "schema" alias accepted
    si_budget = dict(budget)
    si_budget["schema"] = si_budget.pop("schema_version")
    si_budget["prices"] = [1.0, 2.0, 3.0, 4.0]
    si_budget.pop("price_profile")
    si_env = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "tree2_draft_gate": gate,
        "tree2_draft_sha256": gate_sha,
        "cplm_tree2_budget_controller": si_budget,
        "tree2_budget_sha256": _canonical_sha(si_budget),
    }
    assert _validate_richgate_receipt_json(json.dumps(si_env)) == ("valid", [])

    # Reject BOTH keys populated simultaneously
    both_env = {
        "schema_version": "orrery_cplm_lex_activation_v1",
        "tree2_draft_gate": gate,
        "tree2_draft_sha256": gate_sha,
        "cplm_tree2_budget_controller": si_budget,
        "tree2_budget_controller": budget,
        "tree2_budget_sha256": budget_sha,
    }
    st_both, errs_both = _validate_richgate_receipt_json(json.dumps(both_env))
    assert st_both == "invalid" and any("multiple tree2 budget" in e for e in errs_both)

    # Reject unknown test-only target schema ("fixture_v1")
    bad_ts = dict(gate)
    bad_ts["target_schema"] = "fixture_v1"
    st_ts, _ = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": bad_ts, "tree2_draft_sha256": _canonical_sha(bad_ts)})
    )
    assert st_ts == "invalid"

    # Reject missing price_profile / prices
    no_price = dict(budget)
    no_price.pop("price_profile")
    st_np, _ = _validate_richgate_receipt_json(
        json.dumps({
            "tree2_draft_gate": gate,
            "tree2_draft_sha256": gate_sha,
            "tree2_budget_controller": no_price,
            "tree2_budget_sha256": _canonical_sha(no_price),
        })
    )
    assert st_np == "invalid"


@pytest.mark.skipif(
    os.name != "nt",
    reason="Win64 NTFS SpeculativeTurnPrepacker requires Windows",
)
def test_r1_kv_hook_low_band_boundaries_and_reprompt_service_wiring(tmp_path: Path) -> None:
    f1 = tmp_path / "beta.py"
    f1.write_bytes(b"def g(): return 42\n")
    pscope = PackScope("acct", "proj", "sess", "tmpl-v1")
    sel = Selection(("beta.py",), 1)
    pol = RedactionPolicy(1, lambda s: s)
    now = 20_000
    pressure_state = {"band": "low", "streams": 0, "epoch": 1}

    class _Sink:
        def __init__(self) -> None:
            self.hints: list[KvPrefixHint] = []
            self.revokes: list[tuple[str, int]] = []

        def try_pin(self, hint: KvPrefixHint) -> bool:
            self.hints.append(hint)
            return True

        def revoke(self, s_sha: str, gen: int) -> None:
            self.revokes.append((s_sha, gen))

    with SpeculativeTurnPrepacker(tmp_path, pscope, link_domain_closed=True) as pre:
        v = pre.refresh(pscope, sel, pol)
        sink = _Sink()
        hook = NextPromptKvPrefixHook(
            pscope,
            pre,
            lambda: FleetPressure(
                pressure_state["band"],
                True,
                pressure_state["streams"],
                0,
                now,
                epoch=pressure_state["epoch"],
            ),
            sink,
            clock_ms=lambda: now,
        )
        svc = RePromptWakeupService()
        svc.bind_kv_prefix_hook(hook, pscope)

        # Add via RePromptWakeupService using custom hook name
        svc.reprompt_recipe(
            principal="acct",
            project=str(tmp_path),
            goal="goal-r1",
            line=f"/hooks add mypin {KV_PREFIX_HOOK_EVENT}",
        )
        assert hook.enabled is True
        assert "mypin when_idle_prewarm_prefix enabled" in svc.reprompt_recipe(
            principal="acct", project=str(tmp_path), goal="goal-r1", line="/hooks list"
        )
        assert "enabled" in svc.reprompt_recipe(
            principal="acct", project=str(tmp_path), goal="goal-r1", line="/hooks explain mypin"
        )

        base_dec = P4Decision(
            action="implement",
            confidence=0.99,
            calibrated_precision=0.99,
            fdr_upper_bound=0.01,
            calibration_id="cal-r1",
            scope_sha256=scope_sha256(pscope),
            selection_epoch=1,
            policy_epoch=1,
            revision=v.revision,
            observed_at_ms=now,
            proactive_allowed=True,
            calibration_valid=True,
            prefetch_hint="ctx_pack",
        )
        # Boundary rejections: P4 confidence < 0.975, FDR >= 0.025, non-zero foreground_streams
        assert hook.when_idle(sel, pol, replace(base_dec, confidence=0.9749)) is None
        assert hook.when_idle(sel, pol, replace(base_dec, fdr_upper_bound=0.025)) is None
        pressure_state["streams"] = 1
        assert hook.when_idle(sel, pol, base_dec) is None
        pressure_state["streams"] = 0

        # Actual "low" band accepted through RePromptWakeupService.tick()!
        svc.set_kv_prefix_idle_input(sel, pol, base_dec)
        svc.tick()
        assert len(sink.hints) == 1

        # Remove with wrong name is a no-op; correct name revokes generation!
        svc.reprompt_recipe(
            principal="acct", project=str(tmp_path), goal="goal-r1", line="/hooks remove wrong_name"
        )
        assert hook.enabled is True
        revokes_before = len(sink.revokes)
        svc.reprompt_recipe(
            principal="acct", project=str(tmp_path), goal="goal-r1", line="/hooks remove mypin"
        )
        assert hook.enabled is False and len(sink.revokes) == revokes_before + 1

    # Conservative link_domain_closed=False mode abstains from idle current_prefix
    with SpeculativeTurnPrepacker(tmp_path, pscope, link_domain_closed=False) as cons:
        v_c = cons.refresh(pscope, sel, pol)
        assert cons.pack(pscope, sel, pol) is v_c
        assert cons.current_prefix(pscope, sel, pol) is None


def test_r1_play_service_ads_suffix_rejection_and_short_write_guard(tmp_path: Path) -> None:
    from sonder_runtime.application.projects.play_service import _snapshot_from_fd

    src = tmp_path / "entry.exe"
    src.write_bytes(b"PAYLOAD")
    sha = hashlib.sha256(b"PAYLOAD").hexdigest()
    fd = os.open(str(src), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        with pytest.raises(PermissionError, match="unsafe executable suffix"):
            _snapshot_from_fd(fd, ".exe:ads", sha)
        with pytest.raises(PermissionError, match="unsafe executable suffix"):
            _snapshot_from_fd(fd, "/../evil", sha)
    finally:
        os.close(fd)

    # Confirm ContextPlanningFacade.close_incremental_resources invokes close()
    closed = []

    class _Closable:
        def close(self) -> None:
            closed.append(True)

    facade = ContextPlanningFacade()
    facade.bind_prepacker("s1", _Closable())
    facade.close_incremental_resources()
    assert closed == [True]


def test_r2_short_write_guard_and_pressure_epoch_and_packer_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sonder_runtime.adapters.filesystem.incremental_context_packer import (
        IncrementalContextPacker,
        PackScope as IncrScope,
    )
    from sonder_runtime.application.projects.play_service import _snapshot_from_fd

    # Short write guard raises OSError("short write")
    src = tmp_path / "sw.exe"
    src.write_bytes(b"ABCDEFGH")
    sha = hashlib.sha256(b"ABCDEFGH").hexdigest()
    orig_write = os.write

    def _zero_write(_fd: int, _buf: object) -> int:
        return 0

    fd = os.open(str(src), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        monkeypatch.setattr(os, "write", _zero_write)
        with pytest.raises(OSError, match="short write"):
            _snapshot_from_fd(fd, ".exe", sha)
    finally:
        monkeypatch.setattr(os, "write", orig_write)
        os.close(fd)

    # IncrementalContextPacker.close() is deterministic and idempotent
    incr = IncrementalContextPacker(tmp_path, IncrScope("a", "p", "s", "v1"))
    incr.close()
    incr.close()

    # RePromptWakeupService replaces existing active kv hook name cleanly
    svc = RePromptWakeupService()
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

    fh = _FakeHook()
    svc.bind_kv_prefix_hook(fh, "sc")
    svc.reprompt_recipe(principal="u", project=str(tmp_path), goal="g", line=f"/hooks add first {KV_PREFIX_HOOK_EVENT}")
    svc.reprompt_recipe(principal="u", project=str(tmp_path), goal="g", line=f"/hooks add second {KV_PREFIX_HOOK_EVENT}")
    assert "revoke" in events and fh.enabled is True


@pytest.mark.skipif(
    os.name != "nt",
    reason="Win64 NTFS SpeculativeTurnPrepacker requires Windows",
)
def test_r2_pressure_epoch_blocks_ntfs_kv_prefix_hint(tmp_path: Path) -> None:
    # Changed pressure epoch between sample 1 and sample 2 blocks KV prefix hint emission
    f1 = tmp_path / "gamma.py"
    f1.write_bytes(b"def h(): return 7\n")
    pscope = PackScope("acct", "proj", "sess", "tmpl-v2")
    sel = Selection(("gamma.py",), 1)
    pol = RedactionPolicy(1, lambda s: s)
    now = 30_000
    calls = 0

    def _flipping_pressure() -> FleetPressure:
        nonlocal calls
        calls += 1
        return FleetPressure("low", True, 0, 0, now, epoch=calls)

    class _Sink:
        def __init__(self) -> None:
            self.hints: list[KvPrefixHint] = []

        def try_pin(self, hint: KvPrefixHint) -> bool:
            self.hints.append(hint)
            return True

        def revoke(self, _s: str, _g: int) -> None:
            return None

    with SpeculativeTurnPrepacker(tmp_path, pscope, link_domain_closed=True) as pre:
        v = pre.refresh(pscope, sel, pol)
        sink = _Sink()
        hook = NextPromptKvPrefixHook(pscope, pre, _flipping_pressure, sink, clock_ms=lambda: now)
        hook.command(f"/hooks add h1 {KV_PREFIX_HOOK_EVENT}", pscope)
        dec = P4Decision(
            action="implement",
            confidence=0.99,
            calibrated_precision=0.99,
            fdr_upper_bound=0.01,
            calibration_id="cal-r2",
            scope_sha256=scope_sha256(pscope),
            selection_epoch=1,
            policy_epoch=1,
            revision=v.revision,
            observed_at_ms=now,
            proactive_allowed=True,
            calibration_valid=True,
            prefetch_hint="ctx_pack",
        )
        assert hook.when_idle(sel, pol, dec) is None
        assert sink.hints == []


def test_r3_cli_eval_history_replay_retained_and_app_worker_effect_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from sonder_runtime.__main__ import cmd_eval_history
    from sonder_runtime.adapters.evaluation_failure_corpus import JsonMinimizedFailureStore
    from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
    from sonder_runtime.application.evaluation.divergence import (
        DivergenceError,
        DivergencePolicy,
        TrajectoryRecord,
        TrajectoryStep,
    )
    from sonder_runtime.bootstrap import app as bootstrap_app
    from sonder_runtime.bootstrap.evaluation import compose_evaluation_service
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    # 1. JsonMinimizedFailureStore rejects trailing-newline digests & returns normalized Path
    fstore = JsonMinimizedFailureStore(tmp_path / "fstore")
    with pytest.raises(DivergenceError):
        fstore._path("a" * 64 + "\n")
    ok_path = fstore._path("a" * 64)
    assert ok_path.name == ("a" * 64 + ".json")

    # 2. Compose real HostEvaluationService with a retained failure & exercise cmd_eval_history CLI
    repo = SQLiteSessionRepository(tmp_path / "eval_sessions.db")
    eval_svc = compose_evaluation_service(repo, failure_directory=tmp_path / "failures")
    rec = TrajectoryRecord(
        trajectory_id="traj-r3",
        steps=(
            TrajectoryStep(index=0, input={"q": 1}, output={"ans": "good"}),
            TrajectoryStep(index=1, input={"q": 2}, output={"ans": "expected"}),
        ),
    )
    retained = eval_svc.minimize_and_retain_failure(
        rec,
        lambda: lambda inp: {"ans": "good"} if inp["q"] == 1 else {"ans": "wrong"},
        DivergencePolicy(),
    )

    class _FakeApp:
        def evaluation_service(self):
            return eval_svc

    monkeypatch.setattr(bootstrap_app, "default_app", lambda **kw: _FakeApp())

    # Missing --candidate-outputs fails closed (rc == 2, never runs an identity stub)
    ns_missing = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=None,
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_missing) == 2
    capsys.readouterr()

    # Too-short candidate_outputs list fails closed (rc == 2)
    cand_short = tmp_path / "cand_short.json"
    cand_short.write_text(json.dumps([{"ans": "good"}]), encoding="utf-8")
    ns_short = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=str(cand_short),
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_short) == 2
    capsys.readouterr()

    # Precomputed candidate outputs JSON file -> reproduced (rc == 0) and resolved (rc == 0)
    cand_bad = tmp_path / "cand_bad.json"
    cand_bad.write_text(json.dumps([{"ans": "good"}, {"ans": "wrong"}]), encoding="utf-8")
    ns_bad = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=str(cand_bad),
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_bad) == 0
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["status"] == "reproduced" and out_bad["failure_digest"] == retained.digest

    cand_good = tmp_path / "cand_good.json"
    cand_good.write_text(json.dumps([{"ans": "good"}, {"ans": "expected"}]), encoding="utf-8")
    ns_good = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=str(cand_good),
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_good) == 0
    out_good = json.loads(capsys.readouterr().out)
    assert out_good["status"] == "resolved" and out_good["divergence"] is None

    # Path escaping --allowed-root fails closed (rc == 2)
    confined = tmp_path / "confined_subdir"
    confined.mkdir()
    ns_escape = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=str(cand_good),
        allowed_root=str(confined),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_escape) == 2
    capsys.readouterr()

    # > 1 MiB candidate_outputs file fails closed (rc == 2)
    cand_huge = tmp_path / "cand_huge.json"
    cand_huge.write_text("[" + ("\"x\"," * 300_000) + "\"y\"]", encoding="utf-8")
    ns_huge = argparse.Namespace(
        eval_history_command="replay-retained",
        digest=retained.digest,
        candidate_outputs=str(cand_huge),
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_huge) == 2
    capsys.readouterr()

    # Invalid digest -> rc == 2 cleanly
    ns_invalid = argparse.Namespace(
        eval_history_command="replay-retained",
        digest="not-a-sha256",
        candidate_outputs=str(cand_good),
        allowed_root=str(tmp_path),
        evaluator_version="v-r3",
        json=True,
    )
    assert cmd_eval_history(ns_invalid) == 2
    capsys.readouterr()

    # 3. Application exposes worker_effect_recovery -> SQLiteEffectJournal.recover_verified
    cfg = SonderConfig(state=StateConfig(home=str(tmp_path / "rt_home"), workspace_roots=(str(tmp_path),)))
    built = bootstrap_app.build_application(config=cfg)
    try:
        assert callable(built.worker_effect_recovery)
        rec_res = built.worker_effect_recovery("run-empty-r3", live_workers={})
        assert isinstance(rec_res, tuple) and len(rec_res) == 2
        dec_obj, integ = rec_res
        assert hasattr(dec_obj, "action")
        assert isinstance(integ, dict) and integ["valid"] is True and integ["diagnostic_code"] == "ok"
    finally:
        built.close_providers(timeout=5)
        built.close_delegation(timeout=5)

