"""Wave-15J verification tests: Daybreak S1/S2, Seams 6/7/8, packer, critical path, R3, iGPU preflight, Orphans #3/#6/#7/#9."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sonder_runtime.adapters.accelerators.igpu_canary_preflight import (
    GATE_NAMES,
    evaluate_preflight,
    sample_fixture,
    self_test as igpu_self_test,
)
from sonder_runtime.adapters.filesystem.incremental_context_packer import (
    IncrementalContextPacker,
    PackRefused,
    PackScope,
    RedactionPolicy,
    default_redaction_policy,
)
from sonder_runtime.adapters.fleet_admission import compare_shadow_partition_route
from sonder_runtime.adapters.inference.cplm_sidecar import (
    _validate_richgate_receipt_json,
)
from sonder_runtime.adapters.inference.sse_stream import _extract_normalized_usage
from sonder_runtime.adapters.memory_search import rerank_authorized_rows
from sonder_runtime.adapters.observability.observatory_producer import (
    MAX_ATTR_ARRAY_LEN,
    MAX_SAFE_MONO_NS,
    ObservatoryProducer,
    clamp_attributes,
)
from sonder_runtime.adapters.symbol_index import format_index, rerank_symbols
from sonder_runtime.adapters.updates.service import (
    UpdateError,
    _redact_url,
    stage_remote_archive,
)
from sonder_runtime.application.observability.runtime_telemetry import (
    ALLOWED_PROVIDER_TIERS,
    RuntimeTelemetry,
)
from sonder_runtime.application.ports.telemetry_sink import TelemetryEvent
from sonder_runtime.application.execution.effect_journal import EffectState
from sonder_runtime.application.prediction.next_prompt_service import (
    NextPromptService,
)
from sonder_runtime.application.projects.play_service import (
    PlayRunOutcome,
    ProjectPlayService,
    compute_project_content_sha256,
)
from sonder_runtime.application.subagents.checkpoint_provenance import (
    CheckpointResumeDecision,
    SettledReceipt,
    resume_receipts,
    resumed_from,
)
from sonder_runtime.domain.mode_tool_policy import (
    AgentMode,
    project_capabilities_for_mode,
)
from sonder_runtime.domain.projects.manifest import parse_manifest
from sonder_runtime.domain.projects.play_plan import LaunchPlan
from sonder_runtime.domain.scheduler_partition import PartitionDescriptor
from sonder_runtime.domain.symbol_reranker import SymbolReranker
from sonder_runtime.domain.task_critical_path import (
    TaskCriticalPathAnalyzer,
    TaskScope,
)
from sonder_runtime.domain.task_ledger import TaskLedger, TaskLedgerItem


# ---------------------------------------------------------------------------
# A. Daybreak S1 & S2
# ---------------------------------------------------------------------------


def test_s1_hardlink_partial_and_sidecar_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    outside_partial = tmp_path / "outside_partial"
    outside_sidecar = tmp_path / "outside_sidecar"
    outside_partial.write_bytes(b"KEEP_PARTIAL")
    outside_sidecar.write_text('{"etag":"keep"}', encoding="utf-8")
    name = "update.zip"
    os.link(outside_partial, stage / (name + ".partial"))
    os.link(outside_sidecar, stage / (name + ".partial.validators.json"))
    payload = b"NEW!"

    class _Resp:
        status = 200
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self._sent = False

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def read(self, size: int) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return payload

    with pytest.raises(UpdateError) as excinfo:
        stage_remote_archive(
            "https://example.invalid/update.zip",
            stage,
            archive_name=name,
            expected_length=len(payload),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            validators={"etag": "new"},
            max_bytes=64,
            opener=lambda url, headers: _Resp(),
        )
    assert "hard-linked" in str(excinfo.value)

    assert outside_partial.read_bytes() == b"KEEP_PARTIAL"
    assert json.loads(outside_sidecar.read_text(encoding="utf-8")) == {"etag": "keep"}

    # Clean happy-path download works and publishes verified archive
    clean_stage = tmp_path / "clean_stage"
    clean_stage.mkdir()
    receipt = stage_remote_archive(
        "https://example.invalid/update.zip",
        clean_stage,
        archive_name=name,
        expected_length=len(payload),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        validators={"etag": "new"},
        max_bytes=64,
        opener=lambda url, headers: _Resp(),
    )
    assert receipt["bytes"] == len(payload)
    assert (clean_stage / name).read_bytes() == payload


def test_s1_symlink_partial_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"UNTOUCHED")
    link = stage / "update.zip.partial"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    with pytest.raises(UpdateError):
        stage_remote_archive(
            "https://example.invalid/update.zip",
            stage,
            archive_name="update.zip",
            expected_length=4,
            expected_sha256=hashlib.sha256(b"ABCD").hexdigest(),
            max_bytes=64,
            opener=lambda url, headers: None,
        )
    assert outside.read_bytes() == b"UNTOUCHED"


def test_s2_redact_url_strips_path_query_fragment_userinfo(tmp_path: Path) -> None:
    url = "https://user:pw@example.invalid/cap-token-xyz/update.zip?sig=secret#frag-secret"
    redacted = _redact_url(url)
    assert redacted == "https://example.invalid/<redacted-path>"
    for secret in ("user", "pw", "cap-token-xyz", "update.zip", "sig=secret", "frag-secret"):
        assert secret not in redacted
    assert _redact_url("not a valid :: [url") == "<invalid-url>"

    def fail_open(u: str, h: dict[str, str]) -> None:
        raise OSError("boom")

    with pytest.raises(UpdateError) as excinfo:
        stage_remote_archive(
            url,
            tmp_path,
            archive_name="update.zip",
            expected_length=1,
            expected_sha256=hashlib.sha256(b"X").hexdigest(),
            max_bytes=8,
            opener=fail_open,
        )
    msg = str(excinfo.value)
    assert "<redacted-path>" in msg
    for secret in ("user", "pw", "cap-token-xyz", "sig=secret", "frag-secret"):
        assert secret not in msg


# ---------------------------------------------------------------------------
# A. Seams 6, 7, 8
# ---------------------------------------------------------------------------


def test_seam6_sse_usage_authoritative_and_cache_n_total() -> None:
    # Timing-only: prompt_n=5, cache_n=3 => total prompt_tokens=8
    res = _extract_normalized_usage({"timings": {"prompt_n": 5, "cache_n": 3, "predicted_n": 4}})
    assert res is not None
    assert res["prompt_tokens"] == 8
    assert res["completion_tokens"] == 4
    assert res["total_tokens"] == 12
    assert res["prompt_tokens_details"] == {"cached_tokens": 3}

    # Explicit prompt_total_n must NOT double-add cache_n
    res_total = _extract_normalized_usage(
        {"timings": {"prompt_total_n": 8, "prompt_n": 5, "cache_n": 3, "predicted_n": 2}}
    )
    assert res_total is not None
    assert res_total["prompt_tokens"] == 8

    # usage.prompt_tokens == 0 is authoritative
    res_zero = _extract_normalized_usage(
        {
            "usage": {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 2},
            "timings": {"prompt_n": 5, "cache_n": 3, "predicted_n": 2},
        }
    )
    assert res_zero is not None
    assert res_zero["prompt_tokens"] == 0


def test_seam7_observatory_producer_bounds_and_mono_rebase() -> None:
    oversized = {
        "arr": list(range(129)),
        "long": "x" * 2048,
        "deep": {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}},
    }
    clamped = clamp_attributes(oversized)
    assert clamped["_truncated"] is True
    assert isinstance(clamped["arr"], list) and len(clamped["arr"]) <= MAX_ATTR_ARRAY_LEN
    assert isinstance(clamped["long"], str) and len(clamped["long"]) <= 1024

    ticks = iter([MAX_SAFE_MONO_NS + 101, MAX_SAFE_MONO_NS + 250])
    producer = ObservatoryProducer(
        version="test",
        instance_hex="0123456789ab",
        monotonic_ns=lambda: next(ticks),
        clock=lambda: datetime(2026, 12, 26, tzinfo=timezone.utc),
    )
    producer.emit(
        TelemetryEvent(
            event_code="metric.sample",
            occurred_at=datetime(2026, 12, 26, tzinfo=timezone.utc),
            fields={"arr": list(range(129))},
            redaction_applied=True,
        )
    )
    producer.emit(
        TelemetryEvent(
            event_code="metric.sample",
            occurred_at=datetime(2026, 12, 26, tzinfo=timezone.utc),
            fields={"ok": 1},
            redaction_applied=True,
        )
    )
    batch = producer.subscribe().next_batch(0.1)
    assert len(batch.events) == 2
    ev0 = json.loads(batch.events[0].line)
    ev1 = json.loads(batch.events[1].line)
    assert 0 <= ev0["mono_ns"] <= MAX_SAFE_MONO_NS
    assert 0 <= ev1["mono_ns"] <= MAX_SAFE_MONO_NS
    assert ev1["mono_ns"] - ev0["mono_ns"] == 149
    assert len(ev0["attributes"]["arr"]) <= MAX_ATTR_ARRAY_LEN
    assert ev0["attributes"]["_truncated"] is True


def test_seam8_provider_bindings_closed_tiers_and_tree2_draft_gate() -> None:
    captured: list[TelemetryEvent] = []

    class _Sink:
        def emit(self, event: TelemetryEvent) -> None:
            captured.append(event)

    tel = RuntimeTelemetry(_Sink(), version="1.0", session_id="s1")
    tel.session_started(
        {
            "default_generation_provider": "sonder_inference",
            "tier_providers": {
                "code": "sonder_inference",
                "fast": "sonder_inference",
                "general": "sonder_inference",
                "vision": "sonder_inference",
                "security": "sonder_inference",
                "creative": "sonder_inference",
                "draft": "sonder_inference",
                "reasoning": "sonder_inference",
                "secret_prompt_tier": "sonder_inference",
                "default": "bad provider!!",
            },
            "embedding_provider": "sonder_inference",
            "fallbacks": {
                "code": ["ollama", "INVALID!"],
                "sonder_inference": ["ollama"],
                "BAD KEY!": "ollama",
            },
        }
    )
    assert len(captured) == 1
    bindings = captured[0].fields["provider_bindings"]
    assert isinstance(bindings, dict)
    tiers = bindings["tier_providers"]
    assert set(tiers.keys()) == {
        "code", "fast", "general", "vision", "security", "creative", "draft", "reasoning",
    }
    assert all(k in ALLOWED_PROVIDER_TIERS for k in tiers)
    assert bindings["fallbacks"] == {"code": ["ollama"], "sonder_inference": ["ollama"]}

    # Valid tree2_draft_gate in orrery_cplm_lex_receipt_json (strict Wave-15L digest + feature_names)
    from sonder_runtime.adapters.inference.cplm_sidecar import _TREE2_FEATURE_NAMES

    t2_gate: dict[str, object] = {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "weights": [0.1] * 32,
    }
    t2_sha = hashlib.sha256(
        json.dumps(t2_gate, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    valid_receipt = json.dumps(
        {
            "tree2_draft_gate": t2_gate,
            "tree2_draft_sha256": t2_sha,
        }
    )
    status, errs = _validate_richgate_receipt_json(valid_receipt)
    assert status == "valid" and errs == []

    # Invalid param_bytes / schema / non-finite / bad sha256
    bad_receipt = json.dumps(
        {
            "tree2_draft_gate": {
                "schema_version": "wrong_schema",
                "param_bytes": 64,
                "weights": [True],
                "tree2_draft_sha256": "not-hex",
            }
        }
    )
    bstatus, berrs = _validate_richgate_receipt_json(bad_receipt)
    assert bstatus == "invalid" and len(berrs) >= 3


# ---------------------------------------------------------------------------
# B. IncrementalContextPacker & TaskCriticalPathAnalyzer
# ---------------------------------------------------------------------------


def test_incremental_context_packer_warm_edit_policy_and_links(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
    scope = PackScope(account="acct1", project="proj1", session="sess1", prefix_identity="pfx-v1")
    policy1 = default_redaction_policy(1)
    packer = IncrementalContextPacker(root, scope)

    p0 = packer.pack(scope, ["a.py", "b.py"], policy1)
    assert p0.reason == "baseline" and p0.reads == 2
    p1 = packer.pack(scope, ["a.py", "b.py"], policy1)
    assert p1.reason == "hit" and p1.reads == 0 and p1.wire == p0.wire

    # Edit and prepare_edits
    orig_stat = (root / "a.py").stat()
    (root / "a.py").write_text("def alpha():\n    return 9\n", encoding="utf-8")
    os.utime(root / "a.py", ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    prepared_count = packer.prepare_edits(scope, policy1)
    assert prepared_count >= 1
    p2 = packer.pack(scope, ["a.py", "b.py"], policy1)
    assert p2.reads == 0 and p2.wire.startswith(p0.wire)
    assert "return 9" in p2.files["a.py"].text

    # Same-tick mutation with restored mtime (no prepare_edits) must still detect change
    (root / "b.py").write_text("def beta():\n    return 8\n", encoding="utf-8")
    p3 = packer.pack(scope, ["a.py", "b.py"], policy1)
    assert "return 8" in p3.files["b.py"].text
    assert p3.wire.startswith(p2.wire)

    # Policy epoch rollback refused; higher epoch with live secret purges prior wire
    with pytest.raises(PackRefused):
        packer.pack(scope, ["a.py", "b.py"], default_redaction_policy(1))
    secret = "CANARY_SECRET_TOKEN_99"
    (root / "b.py").write_text(f"val = '{secret}'\n", encoding="utf-8")
    policy2 = RedactionPolicy(
        epoch=2,
        redact=lambda s: s.replace(secret, "[REDACTED]"),
        forbidden=(secret,),
    )
    p4 = packer.pack(scope, ["a.py", "b.py"], policy2)
    assert secret not in p4.wire and "[REDACTED]" in p4.files["b.py"].text

    # Hard-link refusal
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    os.link(outside, root / "linked.py")
    with pytest.raises(PackRefused):
        packer.pack(scope, ["a.py", "linked.py"], policy2)


def test_task_critical_path_blocker_first_cycle_and_incremental_parity() -> None:
    # 12 leaves a00..a11 + critical blocker z_root -> z_1 -> z_2 -> z_3 -> z_4
    items = [TaskLedgerItem(f"a{i:02d}", f"leaf {i}", "pending") for i in range(12)]
    items.append(TaskLedgerItem("z_00", "critical root", "pending"))
    for i in range(1, 5):
        items.append(
            TaskLedgerItem(f"z_{i:02d}", f"chain {i}", "pending", dependencies=(f"z_{i - 1:02d}",))
        )
    ledger = TaskLedger("goal-1", tuple(items))
    # Legacy ready_items omits z_00 (sorts IDs first)
    assert "z_00" not in [item.task_id for item in ledger.ready_items(max_fanout=8)]

    scope = TaskScope(account="acct-a", project="proj-1", goal="goal-1")
    analyzer = TaskCriticalPathAnalyzer(scope)
    proj = analyzer.analyze(scope, ledger, revision=1)
    assert proj.ready_items(max_fanout=8)[0] == "z_00"
    assert proj.metrics("z_00").total_slack == 0
    assert proj.metrics("z_00").unblocks_count == 4

    # Additive projection on TaskLedger preserves legacy digest/ready_items
    cp_dict = ledger.critical_path_projection(account="acct-a", project="proj-1", revision=1)
    assert cp_dict["ready_items"][0] == "z_00"
    assert cp_dict["critical_depth"] == 5

    # Incremental complete matches full rebuild
    proj2 = analyzer.complete(scope, "z_00", revision=2)
    items_after = tuple(
        TaskLedgerItem(
            it.task_id, it.title, "completed" if it.task_id == "z_00" else it.status,
            it.owner, it.parent_id, it.dependencies,
        )
        for it in ledger.items
    )
    rebuilt = TaskCriticalPathAnalyzer(scope).analyze(
        scope, TaskLedger("goal-1", items_after), revision=2
    )
    assert proj2.ready_items(8) == rebuilt.ready_items(8)
    assert proj2.critical_depth == rebuilt.critical_depth == 4

    # Cross-account scope isolation
    other_scope = TaskScope(account="acct-b", project="proj-1", goal="goal-1")
    with pytest.raises(PermissionError):
        analyzer.current(other_scope, revision=2)

    # Passive P6 tie-break puts z_00 ahead of leaves
    p6_svc = NextPromptService.__new__(NextPromptService)
    ordered = p6_svc.rank_ready_nodes_by_critical_path(
        ["a00", "a01", "z_00"], proj, max_fanout=3
    )
    assert ordered[0] == "z_00"


# ---------------------------------------------------------------------------
# C. R3 Symbol Reranker, Offline iGPU Preflight, Orphans #3/#6/#7/#9
# ---------------------------------------------------------------------------


def test_r3_symbol_reranker_and_no_query_parity() -> None:
    symbols = [
        {"id": "1", "name": "parseConfigFile", "signature": "def parseConfigFile(path: str)", "path": "cfg/loader.py", "context": "loads json config"},
        {"id": "2", "name": "handleAuthToken", "signature": "def handleAuthToken(tok: str)", "path": "auth/tokens.py", "context": "validates bearer token"},
        {"id": "3", "name": "renderDashboardView", "signature": "def renderDashboardView()", "path": "ui/dash.py", "context": "draws charts"},
        {"id": "4", "name": "computeCriticalPath", "signature": "def computeCriticalPath(dag)", "path": "sched/dag.py", "context": "longest path zero slack"},
    ]
    rr = SymbolReranker(symbols)
    pool = rr.pool("critical path zero slack", 4)
    r0 = rr.rank_indices("critical path zero slack", arm=0, candidate_indices=pool, top_k=4)
    r3 = rr.rank_indices("critical path zero slack", arm=3, candidate_indices=pool, top_k=4)
    assert r0 == []  # literal substring fails on multi-word natural query
    assert r3[0] == 3  # R3 finds computeCriticalPath #1

    idx_data = {
        "root": "/repo",
        "glob": "*.py",
        "language": "python",
        "limits": {"max_files": 10, "max_total_bytes": 1000, "max_file_bytes": 500, "max_symbols": 10},
        "files": 1,
        "bytes": 100,
        "truncated": False,
        "truncation_reasons": [],
        "errors": [],
        "symbols": [
            {"path": "a.py", "line": 1, "column": 0, "kind": "function", "name": "fooBar", "language": "python"},
            {"path": "b.py", "line": 2, "column": 0, "kind": "function", "name": "parseConfig", "language": "python"},
        ],
    }
    base_text = format_index(idx_data)
    same_data = rerank_symbols(idx_data, "")
    assert format_index(same_data) == base_text
    reranked = rerank_symbols(idx_data, "parse config", top_k=1)
    assert len(reranked["symbols"]) == 1
    assert reranked["symbols"][0]["name"] == "parseConfig"
    assert "rerank: R3_hybrid_rrf_bm25f_plus_q8" in format_index(reranked)

    # Opt-in memory row reranker
    mem_rows = [
        {"id": "m1", "text": "unrelated note about weather"},
        {"id": "m2", "text": "retry policy exponential backoff timeout"},
    ]
    out_mem = rerank_authorized_rows(mem_rows, "backoff timeout", top_k=2)
    assert out_mem[0]["id"] == "m2"


def test_igpu_canary_preflight_six_gates_never_authorizes_live() -> None:
    st = igpu_self_test()
    assert st["passed"] is True
    assert st["live_start_authorized"] is False
    assert st["gpu_calls"] == 0

    for gate, mutator in (
        ("training_lease_free", lambda s: s["lease"].update(training_active=True)),
        ("zero_kfd_holders", lambda s: s["process_scan"]["processes"][0]["character_fds"].append({"major": 240, "minor": 0})),
        ("vulkan_icd_sha256_pinned", lambda s: s["artifact_sha256"].update(driver="0" * 64)),
        ("luid_pci_bdf_singleton_match", lambda s: s["devices"][0].update(pci_bdf="0000:0e:00.0")),
        ("uma_budget_headroom", lambda s: s["uma"].update(available_bytes=1)),
        ("cpu_parity_cosine", lambda s: s["parity"].update(candidate_vector=[-1.0, -2.0, -3.0])),
    ):
        policy, snap, now = sample_fixture()
        mutator(snap)
        receipt = evaluate_preflight(policy, snap, now_ns=now)
        assert receipt["state"] == "BLOCKED"
        assert receipt["live_start_authorized"] is False
        assert receipt["failed_gates"] == [gate]
    assert len(GATE_NAMES) == 6


def test_orphan3_play_service_approval_and_stale_refusal(tmp_path: Path) -> None:
    proj = tmp_path / "demo"
    proj.mkdir()
    exe_name = "app.exe"
    (proj / exe_name).write_bytes(b"EXE1")
    manifest_json = json.dumps(
        {
            "schema": "sonder-project/1",
            "name": "demo-app",
            "title": "Demo App",
            "kind": "console",
            "language": "python",
            "entry": exe_name,
            "run": {"cmd": [exe_name]},
        }
    )
    (proj / "sonder-project.json").write_text(manifest_json, encoding="utf-8")
    parsed = parse_manifest(manifest_json, platform="windows")
    assert parsed.manifest is not None

    launched: list[LaunchPlan] = []

    class _FakeHost:
        def launch(
            self,
            plan: LaunchPlan,
            *,
            resolved_executable: str,
            resolved_cwd: str,
            approval_sha256: str,
        ) -> PlayRunOutcome:
            launched.append(plan)
            return PlayRunOutcome(True, "launched", exit_code=0, approval_sha256=approval_sha256)

    svc = ProjectPlayService(tmp_path, _FakeHost())
    plan, content_hash, approval = svc.prepare_approval_digest(
        project_id="p1", project_rel="demo", manifest=parsed.manifest, platform="windows"
    )
    assert plan.new_console is True
    ok = svc.launch_approved(
        project_id="p1",
        project_rel="demo",
        expected_approval_digest=approval,
        expected_content_sha256=content_hash,
        manifest=parsed.manifest,
        platform="windows",
    )
    assert ok.ok is True and len(launched) == 1

    # Stale content refused
    (proj / exe_name).write_bytes(b"EXE2")
    stale = svc.launch_approved(
        project_id="p1",
        project_rel="demo",
        expected_approval_digest=approval,
        expected_content_sha256=content_hash,
        manifest=parsed.manifest,
        platform="windows",
    )
    assert stale.ok is False and stale.status == "stale_content"
    assert len(launched) == 1
    assert compute_project_content_sha256(proj) != content_hash


def test_orphan6_partition_router_shadow_comparison() -> None:
    descs = [
        PartitionDescriptor("p-active", "owner-a", capacity=2, revision=1, status="active"),
        PartitionDescriptor("p-paused", "owner-b", capacity=10, revision=1, status="paused"),
        PartitionDescriptor("p-drain", "owner-c", capacity=10, revision=1, status="draining"),
    ]
    v1 = compare_shadow_partition_route(descs, "session-42", current_owner="owner-a")
    v2 = compare_shadow_partition_route(list(reversed(descs)), "session-42", current_owner="owner-a")
    assert v1 == v2
    assert v1["eligible"] is True
    assert v1["shadow_partition_id"] == "p-active"
    assert v1["matches_current_owner"] is True

    none_active = compare_shadow_partition_route(descs[1:], "session-42", current_owner="owner-a")
    assert none_active["eligible"] is False
    assert none_active["shadow_partition_id"] is None


def test_orphan7_project_capabilities_for_mode() -> None:
    cls = {"read_file": "read_only", "write_file": "mutating"}
    chat_view = project_capabilities_for_mode(AgentMode.CHAT, cls)
    assert chat_view["available_tools"] == []
    plan_view = project_capabilities_for_mode(AgentMode.PLAN, cls)
    assert plan_view["available_tools"] == ["read_file"]
    agent_view = project_capabilities_for_mode(AgentMode.AGENT, cls)
    assert agent_view["tools"] == {"read_file": "automatic", "write_file": "approval_required"}

    with pytest.raises(ValueError):
        project_capabilities_for_mode("agent", {"mystery": "unknown"})


def test_orphan9_resume_receipts_single_view() -> None:
    r1 = SettledReceipt(
        idempotency_key="k1",
        sequence=1,
        intent_id="i1",
        operation_id="op1",
        worker_id="w1",
        owner_epoch=1,
        state=EffectState.COMPLETED,
        receipt_key="rk1",
        outcome_digest="d1",
    )
    r2 = SettledReceipt(
        idempotency_key="k2",
        sequence=2,
        intent_id="i2",
        operation_id="op2",
        worker_id="w1",
        owner_epoch=1,
        state=EffectState.COMPLETED,
        receipt_key="rk2",
        outcome_digest="d2",
    )
    decision = CheckpointResumeDecision(
        allowed=True,
        reason=None,
        detail="ok",
        receipts={"k1": r1},
        later_receipts={"k2": r2},
        gateway_call_ordinal=2,
    )
    assert dict(resume_receipts()) == {}
    with resumed_from(decision):
        merged = resume_receipts()
        assert set(merged.keys()) == {"k1", "k2"}
        assert merged["k1"].receipt_key == "rk1"
        assert merged["k2"].receipt_key == "rk2"
    assert dict(resume_receipts()) == {}


# ---------------------------------------------------------------------------
# Round-2 Remediation Regression Tests
# ---------------------------------------------------------------------------


def _count_json_nodes(obj: object) -> int:
    if isinstance(obj, dict):
        return 1 + sum(_count_json_nodes(v) for v in obj.values())
    if isinstance(obj, list):
        return 1 + sum(_count_json_nodes(v) for v in obj)
    return 1


def test_r2_s1_hardlink_partial_alone_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    outside_partial = tmp_path / "outside_partial"
    outside_partial.write_bytes(b"KEEP_ALONE")
    name = "update.zip"
    os.link(outside_partial, stage / (name + ".partial"))
    payload = b"NEW!"

    class _Resp:
        status = 200
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self._sent = False

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def read(self, size: int) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return payload

    with pytest.raises(UpdateError, match="hard-linked"):
        stage_remote_archive(
            "https://example.invalid/update.zip",
            stage,
            archive_name=name,
            expected_length=len(payload),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            validators={"etag": "new"},
            max_bytes=64,
            opener=lambda url, headers: _Resp(),
        )
    assert outside_partial.read_bytes() == b"KEEP_ALONE"


def test_r2_seam7_306_nodes_clamped_and_mono_monotonic_across_2pow53() -> None:
    # Build > 306 total nodes (306 dict/scalar nodes)
    big = {f"k{i}": [j for j in range(10)] for i in range(30)}
    assert _count_json_nodes(big) > 306
    clamped = clamp_attributes(big)
    assert clamped.get("_truncated") is True
    assert _count_json_nodes(clamped) <= 256

    # Monotonic across [MAX_SAFE_MONO_NS - 10, MAX_SAFE_MONO_NS + 10]
    ticks = iter([MAX_SAFE_MONO_NS - 10, MAX_SAFE_MONO_NS, MAX_SAFE_MONO_NS + 10])
    producer = ObservatoryProducer(
        version="test",
        instance_hex="fedcba987654",
        monotonic_ns=lambda: next(ticks),
        clock=lambda: datetime(2026, 12, 26, tzinfo=timezone.utc),
    )
    for idx in range(3):
        producer.emit(
            TelemetryEvent(
                event_code="metric.sample",
                occurred_at=datetime(2026, 12, 26, tzinfo=timezone.utc),
                fields={"i": idx},
                redaction_applied=True,
            )
        )
    batch = producer.subscribe().next_batch(0.1)
    assert len(batch.events) == 3
    monos = [json.loads(ev.line)["mono_ns"] for ev in batch.events]
    assert all(0 <= m <= MAX_SAFE_MONO_NS for m in monos)
    assert monos[0] <= monos[1] <= monos[2]
    assert monos[2] - monos[0] == 20


def test_r2_seam8_tree2_orphan_sha_and_exact_32_weights() -> None:
    # Orphan top-level tree2_draft_sha256 without tree2_draft_gate
    orphan_status, orphan_errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_sha256": "a" * 64})
    )
    assert orphan_status == "invalid" and any("orphan" in e for e in orphan_errs)

    # len(weights) != 32 rejected
    wrong_len_status, wrong_len_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_gate": {
                    "schema_version": "cplm_tree2_draft_gate_2x16_v1",
                    "param_bytes": 128,
                    "weights": [0.1] * 16,
                }
            }
        )
    )
    assert wrong_len_status == "invalid" and any("32" in e for e in wrong_len_errs)

    # Top-level vs nested sha256 mismatch rejected
    mismatch_status, mismatch_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_sha256": "a" * 64,
                "tree2_draft_gate": {
                    "schema_version": "cplm_tree2_draft_gate_2x16_v1",
                    "param_bytes": 128,
                    "weights": [0.1] * 32,
                    "tree2_draft_sha256": "b" * 64,
                },
            }
        )
    )
    assert mismatch_status == "invalid" and any("mismatch" in e for e in mismatch_errs)

    # Orphan top-level richgate_10f_noc3_sha256 rejected
    orphan10_status, orphan10_errs = _validate_richgate_receipt_json(
        json.dumps({"richgate_10f_noc3_sha256": "c" * 64})
    )
    assert orphan10_status == "invalid" and any("orphan" in e for e in orphan10_errs)

    # Canonical Orrery weights_f32 (2x16) + expert_order + payload_b64 + payload_sha256 accepted
    import base64
    import struct

    row0 = [0.25] * 16
    row1 = [-0.5] * 16
    raw_bytes = struct.pack("<32f", *(row0 + row1))
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    psha = hashlib.sha256(raw_bytes).hexdigest()
    from sonder_runtime.adapters.inference.cplm_sidecar import _TREE2_FEATURE_NAMES

    canon_gate: dict[str, object] = {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "weights_f32": [row0, row1],
        "payload_b64": b64,
        "payload_sha256": psha,
    }
    canon_top_sha = hashlib.sha256(
        json.dumps(canon_gate, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    canon_status, canon_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_gate": canon_gate,
                "tree2_draft_sha256": canon_top_sha,
            }
        )
    )
    assert canon_status == "valid" and canon_errs == []

    # Wrong expert_order or mismatched payload_sha256 rejected
    bad_eo_status, bad_eo_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_gate": {
                    "schema_version": "cplm_tree2_draft_gate_2x16_v1",
                    "param_bytes": 128,
                    "expert_order": ["lexical", "pointer"],
                    "weights_f32": [row0, row1],
                    "payload_b64": b64,
                    "payload_sha256": "0" * 64,
                }
            }
        )
    )
    assert bad_eo_status == "invalid" and len(bad_eo_errs) >= 2

    # Missing expert_order rejected
    no_eo_status, no_eo_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_gate": {
                    "schema_version": "cplm_tree2_draft_gate_2x16_v1",
                    "param_bytes": 128,
                    "weights_f32": [row0, row1],
                }
            }
        )
    )
    assert no_eo_status == "invalid" and any("expert_order" in e for e in no_eo_errs)

    # 2x16 nested weights under "weights" accepted when feature_names + canonical outer digest present
    nested_gate: dict[str, object] = {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "weights": [row0, row1],
    }
    nested_top_sha = hashlib.sha256(
        json.dumps(nested_gate, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    nested_w_status, nested_w_errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": nested_gate, "tree2_draft_sha256": nested_top_sha})
    )
    assert nested_w_status == "valid" and nested_w_errs == []
    # Wave-15L strict contract: payload_b64-only without weights mirror is rejected
    b64_only_gate: dict[str, object] = {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "payload_b64": b64,
        "payload_sha256": psha,
    }
    b64_only_sha = hashlib.sha256(
        json.dumps(b64_only_gate, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    b64_only_status, b64_only_errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": b64_only_gate, "tree2_draft_sha256": b64_only_sha})
    )
    assert b64_only_status == "invalid" and any("mirror" in e for e in b64_only_errs)

    # Symmetric orphan digest rejection when the OTHER richgate variant is active
    sym_6f_status, sym_6f_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "richgate_10f_noc3_sha256": "c" * 64,
                "contextual_richgate_6f": {
                    "schema_version": "contextual_richgate_6f_v1",
                    "weights": [0.0] * 6,
                    "feature_mean": [0.0] * 5,
                    "feature_std": [1.0] * 5,
                },
            }
        )
    )
    assert sym_6f_status == "invalid" and any("orphan" in e for e in sym_6f_errs)
    sym_10f_status, sym_10f_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "richgate_sha256": "d" * 64,
                "contextual_richgate_10f_noc3": {
                    "schema_version": "contextual_richgate_10f_noc3_v1",
                    "weights": [0.0] * 10,
                    "feature_mean": [0.0] * 9,
                    "feature_std": [1.0] * 9,
                },
            }
        )
    )
    assert sym_10f_status == "invalid" and any("orphan" in e for e in sym_10f_errs)

    # Canonical 16 feature_names accepted; 1-element swap rejected
    from sonder_runtime.adapters.inference.cplm_sidecar import _TREE2_FEATURE_NAMES

    good_fn_gate: dict[str, object] = {
        "schema_version": "cplm_tree2_draft_gate_2x16_v1",
        "param_bytes": 128,
        "expert_order": ["pointer", "lexical"],
        "feature_names": list(_TREE2_FEATURE_NAMES),
        "weights_f32": [row0, row1],
    }
    good_fn_sha = hashlib.sha256(
        json.dumps(good_fn_gate, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    good_fn_status, good_fn_errs = _validate_richgate_receipt_json(
        json.dumps({"tree2_draft_gate": good_fn_gate, "tree2_draft_sha256": good_fn_sha})
    )
    assert good_fn_status == "valid" and good_fn_errs == []

    swapped_names = list(_TREE2_FEATURE_NAMES)
    swapped_names[0], swapped_names[1] = swapped_names[1], swapped_names[0]
    bad_fn_status, bad_fn_errs = _validate_richgate_receipt_json(
        json.dumps(
            {
                "tree2_draft_gate": {
                    "schema_version": "cplm_tree2_draft_gate_2x16_v1",
                    "param_bytes": 128,
                    "expert_order": ["pointer", "lexical"],
                    "feature_names": swapped_names,
                    "weights_f32": [row0, row1],
                }
            }
        )
    )
    assert bad_fn_status == "invalid" and any("canonical 16-feature" in e for e in bad_fn_errs)


def test_r4_legacy_proxy_active_task_ledger_and_bump_dag_reset() -> None:
    import sonder_runtime.interfaces.repl.repl as repl_mod
    from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
        TaskRePromptHookBridge,
    )

    class _BareRuntime:
        pass

    class _LedgerRuntime:
        def active_task_ledger(self, *, project: str = "") -> TaskLedger:
            return TaskLedger("g-live", (TaskLedgerItem("t1", "live task", "pending"),))

    proxy = repl_mod._LegacyRuntimeProxy()
    prev = repl_mod._legacy_runtime
    try:
        # Unconfigured proxy raises DependencyUnavailable on attribute access; helper returns None.
        repl_mod._legacy_runtime = None
        assert repl_mod._try_active_task_ledger(proxy, project="p") is None
        # Bare runtime without active_task_ledger raises AttributeError -> None.
        repl_mod._legacy_runtime = _BareRuntime()
        assert repl_mod._try_active_task_ledger(proxy, project="p") is None
        # Runtime with active_task_ledger returns the live ledger.
        repl_mod._legacy_runtime = _LedgerRuntime()
        got = repl_mod._try_active_task_ledger(proxy, project="p")
        assert isinstance(got, TaskLedger) and got.goal_id == "g-live"
    finally:
        repl_mod._legacy_runtime = prev

    # bump_dag() resets critical-path summary and from_payload() rejects non-hex task IDs
    bridge = TaskRePromptHookBridge("proj-r4")
    ledger = TaskLedger("g-r4", (TaskLedgerItem("t1", "one", "pending"),))
    bridge.observe("proj-r4", 1, ledger, source_epochs=bridge.epochs)
    assert bridge.critical_depth == 1
    bad_payload = bridge.to_payload()
    bad_payload[15][1][0][0] = "NOT-HEX!"
    with pytest.raises(ValueError, match="critical path entry"):
        TaskRePromptHookBridge.from_payload(bad_payload)
    bridge.bump_dag()
    assert bridge.critical_depth is None and bridge.critical_ready == ()


def test_r2_orphan3_cwd_escape_symlink_and_cwd_planted_toolchain_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (proj / "app.exe").write_bytes(b"EXE1")

    class _FakeHost:
        def launch(
            self,
            plan: LaunchPlan,
            *,
            resolved_executable: str,
            resolved_cwd: str,
            approval_sha256: str,
        ) -> PlayRunOutcome:
            return PlayRunOutcome(True, "launched", exit_code=0, approval_sha256=approval_sha256)

    svc = ProjectPlayService(tmp_path, _FakeHost(), path_entries=())
    # Bypass manifest parsing to test defense-in-depth inside _resolve_cwd for "../../outside"
    bad_plan = LaunchPlan(
        project_name="proj",
        kind="console",
        purpose="play",
        argv=("app.exe",),
        argv0_kind="project",
        built_from_project=True,
        cwd="../../outside",
        new_console=True,
    )
    with pytest.raises(PermissionError):
        svc._resolve_cwd(os.path.realpath(str(proj)), bad_plan.cwd)

    # Plant a fake python.exe in CWD and verify toolchain resolution refuses it (no PATH entries)
    planted_cwd = tmp_path / "cwd_trap"
    planted_cwd.mkdir()
    (planted_cwd / "python.exe").write_bytes(b"TRAP")
    monkeypatch.chdir(planted_cwd)
    tc_plan = LaunchPlan(
        project_name="proj",
        kind="console",
        purpose="play",
        argv=("python",),
        argv0_kind="toolchain",
        built_from_project=False,
        cwd="",
        new_console=True,
    )
    with pytest.raises(FileNotFoundError):
        svc._resolve_executable(os.path.realpath(str(proj)), tc_plan, platform="windows")

    # Symlink file inside project refused during content hashing
    secret_file = outside / "secret.txt"
    secret_file.write_text("NOPE", encoding="utf-8")
    link_path = proj / "escape.txt"
    try:
        os.symlink(secret_file, link_path)
    except OSError:
        pass
    else:
        with pytest.raises(PermissionError):
            compute_project_content_sha256(proj)


def test_r2_tasks_next_and_status_next_include_critical_path(tmp_path: Path) -> None:
    from sonder_runtime.application.lifecycle_hooks.reprompt_journal import RePromptJournal
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
    from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
        TaskRePromptHookBridge,
        format_actionable_next_panel,
    )

    items = [TaskLedgerItem(f"a{i:02d}", f"leaf {i}", "pending") for i in range(12)]
    items.append(TaskLedgerItem("z_00", "critical root", "pending"))
    for i in range(1, 5):
        items.append(
            TaskLedgerItem(f"z_{i:02d}", f"chain {i}", "pending", dependencies=(f"z_{i - 1:02d}",))
        )
    ledger = TaskLedger("goal-cp", tuple(items))
    bridge = TaskRePromptHookBridge("proj-cp")
    view = bridge.snapshot_view(ledger, max_fanout=8)
    assert view.critical_depth == 5
    assert view.critical_ready[0][1] == 0  # total_slack == 0
    assert view.critical_ready[0][2] == 4  # unblocks_count == 4
    panel = format_actionable_next_panel(view)
    assert "Critical depth=5" in panel

    bridge.observe("proj-cp", 1, ledger, source_epochs=bridge.epochs)
    journal_path = tmp_path / "reprompt_journal.json"
    RePromptJournal(journal_path).save(
        {
            "epochs": {"root_epoch": 0, "dag_epoch": 0, "cancel_epoch": 0},
            "task_hooks": bridge.to_payload(),
        }
    )
    # status --next path calls read_published_actionable_next with NO ledger argument
    snap_persisted = RePromptWakeupService.read_published_actionable_next(journal_path)
    assert snap_persisted is not None
    assert "Critical depth=5" in str(snap_persisted["panel"])
    assert snap_persisted["view"]["critical_depth"] == 5

    snap = RePromptWakeupService.read_published_actionable_next(journal_path, ledger=ledger)
    assert snap is not None
    assert "Critical depth=5" in str(snap["panel"])
    assert snap["view"]["critical_depth"] == 5


def test_r2_orphan9_local_subagent_provider_uses_resume_receipts() -> None:
    import sonder_runtime.adapters.subagents as subagents_mod
    from sonder_runtime.application.execution.effect_journal import (
        settled_receipt,
        settled_receipts,
    )

    assert subagents_mod.resume_receipts is resume_receipts
    r1 = SettledReceipt(
        idempotency_key="k1",
        sequence=1,
        intent_id="i1",
        operation_id="op1",
        worker_id="w1",
        owner_epoch=1,
        state=EffectState.COMPLETED,
        receipt_key="rk1",
        outcome_digest="d1",
    )
    r2 = SettledReceipt(
        idempotency_key="k2",
        sequence=2,
        intent_id="i2",
        operation_id="op2",
        worker_id="w1",
        owner_epoch=1,
        state=EffectState.COMPLETED,
        receipt_key="rk2",
        outcome_digest="d2",
    )
    decision = CheckpointResumeDecision(
        allowed=True,
        reason=None,
        detail="ok",
        receipts={"k1": r1},
        later_receipts={"k2": r2},
        gateway_call_ordinal=2,
    )
    with resumed_from(decision):
        scoped = subagents_mod.resume_receipts()
        with settled_receipts({k: v.receipt_key for k, v in scoped.items()}):
            assert settled_receipt("k1") == "rk1"
            assert settled_receipt("k2") == "rk2"
            assert settled_receipt("k3") is None

