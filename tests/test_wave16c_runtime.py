"""Wave-16C Runtime verification tests.

Covers:
- Deliverable 1:
  - Additive ``BatchPlannerEstimatorProjection`` & ``parse_batch_planner_estimator``
    preserving byte-identical 4-key ``to_dict()`` on legacy SI payloads while
    projecting all 8 Wave-16C cost-model and speculation-transition fields
    (``estimator_base_ms``, ``estimator_ms_per_decode_token``,
    ``estimator_ms_per_kv_ktoken``, ``spec_batch_suspends``,
    ``spec_permanently_disabled_slots`` / ``spec_permanently_disabled``,
    ``spec_max_low_concurrency_steps`` / ``spec_low_concurrency_steps``,
    ``spec_reactivations`` / ``spec_reactivation_count``, and closed 13-token
    ``spec_last_suspend_reason``).
  - Fail-closed rejection of ``bool``, ``NaN``, ``Inf``, ``-Inf``, negative
    numbers, ``10**400``, ``>= 1e305``, ``> (1 << 53) - 1``, and untrusted
    ``spec_last_suspend_reason`` strings (zero regexes, zero path/secret leaks).
  - ``format_reprompt_prediction_doctor_summary`` enrichment of ``estimator=...``
    and ``spec_transitions=...`` plus JSON redaction preservation for numeric
    ``estimator_ms_per_decode_token``.
- Deliverable 2:
  - Behavioral + AST ``occ >= 2`` verification for all 4 Wave-25 zero-caller
    production orphans:
    1. ``inspect_powershell_argv`` -> ``powershell_gate._argv``
    2. ``PrefixCoalescingPlan.restore_input_order`` -> ``model_batching.generate_batch``
    3. ``OperationsStore.list_backup_runs`` -> ``backup.recent_backup_runs`` /
       ``LegacyBackupGateway.recent_runs`` / ``runtime_resilience_check``
    4. ``NodeHealthGate.is_degraded`` -> ``SonderInferenceGateway._display_node_health``
- Deliverable 3:
  - Live Node TypeScript schema parity against sibling Observatory
    ``src/ingest/live/diagnosticsSchemas.ts`` (with ``pytest.skip`` when absent).
  - Zero ``mmap`` audit events and ``runtime/server.py <= 23,739`` lines.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters import backup as sonder_backup
from sonder_runtime.adapters.backup_gateway import LegacyBackupGateway
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    BatchPlannerEstimatorProjection,
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_batch_planner_estimator,
    summarize_decode_telemetry,
)
from sonder_runtime.adapters.inspection.runtime_resilience import (
    runtime_resilience_check,
)
from sonder_runtime.adapters.persistence.operations_store import OperationsStore
from sonder_runtime.adapters.security import powershell_ast, powershell_gate
from sonder_runtime.adapters.security.powershell_ast import (
    PowerShellInspection,
    inspect_powershell_argv,
)
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.model_batching import generate_batch
from sonder_runtime.application.observability.prediction_reprompt_status import (
    SPEC_SUSPEND_REASONS,
    build_prediction_reprompt_status,
    scrub_doctor_payload,
)
from sonder_runtime.application.ports.model_gateway import ModelRequest, ModelResponse
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.domain.common.errors import Cancelled, InvalidInput
from sonder_runtime.domain.routing.node_health_gate import (
    NODE_STATE_DEGRADED,
    NODE_STATE_HEALTHY,
    NODE_STATE_PROBATION,
    NodeHealthBaseline,
    NodeHealthGate,
    NodeHealthGatePolicy,
)
from sonder_runtime.domain.routing.prefix_locality import (
    PrefixCoalescingItem,
    PrefixCoalescingPlan,
    plan_prefix_coalesced_batch,
)

_ROOT = Path(__file__).resolve().parent.parent
_HEX64 = hashlib.sha256(b"wave16c-canonical-digest").hexdigest()
_EXPECTED_13_REASONS = frozenset({
    "none",
    "multi_request_batch",
    "pending_request",
    "exclusive_pending",
    "cancelled",
    "architecture_unsupported",
    "mtp_state_drifted",
    "budget_too_small",
    "cooldown_active",
    "verify_cost_regression",
    "slot_invalidated",
    "history_out_of_sync",
    "unknown",
})


def _find_node_exe() -> str | None:
    node_exe = shutil.which("node")
    if node_exe is not None:
        return node_exe
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkg_root.is_dir():
            matches = sorted(pkg_root.glob("OpenJS.NodeJS*/node-*/node.exe"))
            if matches:
                return str(matches[-1])
    pf = os.environ.get("ProgramFiles", "")
    if pf:
        cand = Path(pf) / "nodejs" / "node.exe"
        if cand.is_file():
            return str(cand)
    return None


def _wrap_bp(bp: dict[str, object]) -> dict[str, object]:
    return {
        "backends": [
            {
                "name": "primary",
                "default": True,
                "runtime": {"diagnostics": {"batch_planner": bp}},
            }
        ]
    }


def _count_ast_occurrences_and_calls(
    rel_paths: Sequence[str],
    symbol: str,
) -> tuple[int, int]:
    """Return ``(total_symbol_occurrences, call_site_occurrences)`` across ``rel_paths``."""
    occ = 0
    calls = 0
    for rel in rel_paths:
        source = (_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == symbol:
                occ += 1
            elif isinstance(node, ast.Name) and node.id == symbol:
                occ += 1
            elif isinstance(node, ast.Attribute) and node.attr == symbol:
                occ += 1
            elif isinstance(node, ast.alias) and (node.name == symbol or node.asname == symbol):
                occ += 1
            if isinstance(node, ast.Call):
                fn = node.func
                if (isinstance(fn, ast.Name) and fn.id == symbol) or (
                    isinstance(fn, ast.Attribute) and fn.attr == symbol
                ):
                    calls += 1
    return occ, calls


# --- Deliverable 1: Additive BatchPlannerEstimatorProjection & Doctor ---------


def test_parse_batch_planner_estimator_legacy_4key_and_full_12key() -> None:
    assert SPEC_SUSPEND_REASONS == _EXPECTED_13_REASONS
    assert len(SPEC_SUSPEND_REASONS) == 13

    # 1. Legacy 4-key SI payload remains 100% valid and byte-identical in to_dict().
    legacy_bp: dict[str, object] = {
        "estimator_total_samples": 42,
        "estimator_decode_samples": 30,
        "estimator_mixed_samples": 12,
        "estimator_last_observed_ms": 14.375,
    }
    legacy_proj = parse_batch_planner_estimator(_wrap_bp(legacy_bp))
    assert isinstance(legacy_proj, BatchPlannerEstimatorProjection)
    assert legacy_proj.base_ms is None
    assert legacy_proj.ms_per_decode_token is None
    assert legacy_proj.ms_per_kv_ktoken is None
    assert legacy_proj.spec_batch_suspends is None
    assert legacy_proj.spec_permanently_disabled_slots is None
    assert legacy_proj.spec_max_low_concurrency_steps is None
    assert legacy_proj.spec_reactivations is None
    assert legacy_proj.spec_last_suspend_reason is None
    assert json.dumps(legacy_proj.to_dict(), sort_keys=True) == json.dumps(
        legacy_bp, sort_keys=True
    )

    # 2. Full 12-key Wave-16C canonical SI payload parses & serializes all 12 keys.
    full_bp: dict[str, object] = {
        "estimator_total_samples": 5,
        "estimator_decode_samples": 3,
        "estimator_mixed_samples": 1,
        "estimator_last_observed_ms": 7.5,
        "estimator_base_ms": 1.25,
        "estimator_ms_per_decode_token": 0.75,
        "estimator_ms_per_kv_ktoken": 0.5,
        "spec_batch_suspends": 2,
        "spec_permanently_disabled_slots": 0,
        "spec_max_low_concurrency_steps": 4,
        "spec_reactivations": 1,
        "spec_last_suspend_reason": "multi_request_batch",
    }
    full_proj = parse_batch_planner_estimator(_wrap_bp(full_bp))
    assert full_proj is not None
    assert full_proj.to_dict() == full_bp

    # 3. Fallback aliases map cleanly into canonical fields; mismatched aliases fail closed.
    alias_bp: dict[str, object] = {
        "estimator_total_samples": 9,
        "estimator_decode_samples": 6,
        "estimator_mixed_samples": 3,
        "estimator_last_observed_ms": -0.0,
        "estimator_base_ms": -0.0,
        "estimator_ms_per_decode_token": -0.0,
        "estimator_ms_per_kv_ktoken": -0.0,
        "spec_batch_suspends": 4,
        "spec_permanently_disabled": 2,
        "spec_low_concurrency_steps": 8,
        "spec_reactivation_count": 3,
        "spec_last_suspend_reason": "verify_cost_regression",
    }
    alias_proj = parse_batch_planner_estimator(_wrap_bp(alias_bp))
    assert alias_proj is not None
    assert alias_proj.spec_permanently_disabled_slots == 2
    assert alias_proj.spec_max_low_concurrency_steps == 8
    assert alias_proj.spec_reactivations == 3
    for zero_val in (
        alias_proj.last_observed_ms,
        alias_proj.base_ms,
        alias_proj.ms_per_decode_token,
        alias_proj.ms_per_kv_ktoken,
    ):
        assert zero_val is not None
        assert math.copysign(1.0, zero_val) == 1.0
        assert str(zero_val) == "0.0"

    mismatch_bp = dict(
        full_bp,
        spec_permanently_disabled_slots=1,
        spec_permanently_disabled=2,
    )
    assert parse_batch_planner_estimator(_wrap_bp(mismatch_bp)) is None

    # 4. Every closed 13-token SpecSuspendReason value parses cleanly.
    for reason in sorted(_EXPECTED_13_REASONS):
        proj = parse_batch_planner_estimator(
            _wrap_bp(dict(legacy_bp, spec_batch_suspends=1, spec_last_suspend_reason=reason))
        )
        assert proj is not None
        assert proj.spec_last_suspend_reason == reason


def test_parse_batch_planner_estimator_rejects_invalid_types_bounds_and_reasons() -> None:
    base_4: dict[str, object] = {
        "estimator_total_samples": 4,
        "estimator_decode_samples": 2,
        "estimator_mixed_samples": 2,
        "estimator_last_observed_ms": 3.5,
    }

    bad_floats: tuple[object, ...] = (
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.0001,
        -1,
        1e305,
        1e308,
        10**400,
        "1.25",
        None,
    )
    for ms_key in (
        "estimator_last_observed_ms",
        "estimator_base_ms",
        "estimator_ms_per_decode_token",
        "estimator_ms_per_kv_ktoken",
    ):
        for bad_val in bad_floats:
            candidate = dict(base_4)
            candidate[ms_key] = bad_val
            assert parse_batch_planner_estimator(_wrap_bp(candidate)) is None, (ms_key, bad_val)

    bad_ints: tuple[object, ...] = (
        True,
        False,
        -1,
        1 << 53,
        10**400,
        1.5,
        float("nan"),
        float("inf"),
        "0",
        None,
    )
    for int_key in (
        "estimator_total_samples",
        "estimator_decode_samples",
        "estimator_mixed_samples",
        "spec_batch_suspends",
        "spec_permanently_disabled_slots",
        "spec_permanently_disabled",
        "spec_max_low_concurrency_steps",
        "spec_low_concurrency_steps",
        "spec_reactivations",
        "spec_reactivation_count",
    ):
        for bad_int in bad_ints:
            candidate = dict(base_4)
            candidate[int_key] = bad_int
            assert parse_batch_planner_estimator(_wrap_bp(candidate)) is None, (int_key, bad_int)

    bad_reasons: tuple[object, ...] = (
        "",
        "NONE",
        " none",
        "none ",
        "multi_request_batch\n",
        "other_reason",
        "file:///etc/passwd",
        "/var/private/model.gguf",
        "sk-live-secret1234567890abcdef",
        0,
        True,
        None,
    )
    for bad_reason in bad_reasons:
        candidate = dict(base_4, spec_last_suspend_reason=bad_reason)
        assert parse_batch_planner_estimator(_wrap_bp(candidate)) is None, bad_reason


def test_doctor_formatting_renders_wave16c_cost_model_and_spec_transitions() -> None:
    full_doc = _wrap_bp({
        "estimator_total_samples": 5,
        "estimator_decode_samples": 3,
        "estimator_mixed_samples": 1,
        "estimator_last_observed_ms": 7.5,
        "estimator_base_ms": 1.25,
        "estimator_ms_per_decode_token": 0.75,
        "estimator_ms_per_kv_ktoken": 0.5,
        "spec_batch_suspends": 2,
        "spec_permanently_disabled_slots": 0,
        "spec_max_low_concurrency_steps": 4,
        "spec_reactivations": 1,
        "spec_last_suspend_reason": "multi_request_batch",
    })
    snap = HealthSnapshot(
        base_url="http://127.0.0.1:18499",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document=full_doc,
    )
    tel = summarize_decode_telemetry(None, source="cached", snapshot=snap)
    assert tel["available"] is True
    assert tel["batch_planner_estimator"] == {
        "estimator_total_samples": 5,
        "estimator_decode_samples": 3,
        "estimator_mixed_samples": 1,
        "estimator_last_observed_ms": 7.5,
        "estimator_base_ms": 1.25,
        "estimator_ms_per_decode_token": 0.75,
        "estimator_ms_per_kv_ktoken": 0.5,
        "spec_batch_suspends": 2,
        "spec_permanently_disabled_slots": 0,
        "spec_max_low_concurrency_steps": 4,
        "spec_reactivations": 1,
        "spec_last_suspend_reason": "multi_request_batch",
    }

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18499", model="default"),
        get_transport=lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("unexpected cold probe")
        ),
    )
    gw._health_cache = snap
    summary = doctor_checks.reprompt_prediction_doctor_summary(gateway=gw)

    rendered_text = doctor_formatting.format_reprompt_prediction_doctor_summary(
        summary, as_json=False
    )
    assert (
        "estimator=5(dec=3,mix=1,last_ms=7.50,base_ms=1.25,dec_tok_ms=0.75,kv_ktok_ms=0.50)"
        in rendered_text
    )
    assert (
        "spec_transitions=suspends=2,reactivations=1,perm_disabled=0,max_low_steps=4,"
        "reason=multi_request_batch"
        in rendered_text
    )

    # JSON doctor mode keeps numeric estimator_ms_per_decode_token intact (not redacted),
    # while a hostile string value under estimator_ms_per_decode_token still redacts.
    rendered_json = json.loads(
        doctor_formatting.format_reprompt_prediction_doctor_summary(summary, as_json=True)
    )
    est_json = rendered_json["si_decode_telemetry"]["batch_planner_estimator"]
    assert est_json["estimator_ms_per_decode_token"] == 0.75
    assert est_json["spec_last_suspend_reason"] == "multi_request_batch"

    hostile_scrubbed = scrub_doctor_payload(
        {"estimator_ms_per_decode_token": "sk-proj-secret1234567890abcdefgh"}
    )
    assert hostile_scrubbed["estimator_ms_per_decode_token"] == "[redacted-secret]"

    # Direct synthetic malformed inputs to doctor_formatting fail closed without raising.
    malformed_rendered = doctor_formatting.format_reprompt_prediction_doctor_summary(
        {
            "authorized_scope_ok": True,
            "si_decode_telemetry": {
                "available": True,
                "batch_planner_estimator": {
                    "estimator_total_samples": 5,
                    "estimator_decode_samples": 3,
                    "estimator_mixed_samples": 1,
                    "estimator_last_observed_ms": 7.5,
                    "estimator_base_ms": 10**400,
                    "spec_batch_suspends": 2,
                    "spec_last_suspend_reason": "untrusted_raw_path_or_token",
                },
            },
        },
        as_json=False,
    )
    assert "estimator=" not in malformed_rendered
    assert "spec_transitions=" not in malformed_rendered
    assert "untrusted_raw_path_or_token" not in malformed_rendered


# --- Deliverable 2: All 4 Wave-25 Zero-Caller AST Orphans ---------------------


def test_wave25_orphans_have_production_ast_occurrences_and_calls() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)

    checks = (
        (
            (
                "sonder_runtime/adapters/security/powershell_ast.py",
                "sonder_runtime/adapters/security/powershell_gate.py",
            ),
            "inspect_powershell_argv",
        ),
        (
            (
                "sonder_runtime/domain/routing/prefix_locality.py",
                "sonder_runtime/application/model_batching.py",
            ),
            "restore_input_order",
        ),
        (
            (
                "sonder_runtime/adapters/persistence/operations_store.py",
                "sonder_runtime/adapters/backup.py",
            ),
            "list_backup_runs",
        ),
        (
            (
                "sonder_runtime/domain/routing/node_health_gate.py",
                "sonder_runtime/adapters/inference/sonder_inference_gateway.py",
            ),
            "is_degraded",
        ),
    )
    for files, symbol in checks:
        occ, calls = _count_ast_occurrences_and_calls(files, symbol)
        assert occ >= 2, f"{symbol} expected occ >= 2 across {files}, got {occ}"
        assert calls >= 1, f"{symbol} expected >= 1 production call across {files}, got {calls}"

    assert mmap_events == []
    server_lines = len(
        (_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines()
    )
    assert server_lines <= 23_739


def test_orphan_1_inspect_powershell_argv_wired_into_powershell_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # String non-sequence argv fails closed instead of iterating characters.
    assert inspect_powershell_argv("pwsh") == PowerShellInspection(  # type: ignore[arg-type]
        False, "invalid PowerShell argv"
    )
    assert inspect_powershell_argv([]) == PowerShellInspection(
        False, "invalid PowerShell argv"
    )

    argv_calls: list[Sequence[str]] = []
    seen_sources: list[str] = []
    real_inspect_argv = powershell_ast.inspect_powershell_argv

    def spy_argv(
        argv: Sequence[str],
        *,
        inspector: object = None,
    ) -> PowerShellInspection:
        argv_calls.append(tuple(argv))
        return real_inspect_argv(argv, inspector=inspector)  # type: ignore[arg-type]

    def fake_inspector(source: str) -> PowerShellInspection:
        seen_sources.append(source)
        return PowerShellInspection(False, "encoded PowerShell command")

    monkeypatch.setattr(powershell_gate, "inspect_powershell_argv", spy_argv)
    monkeypatch.setattr(powershell_gate, "inspect_powershell", fake_inspector)

    for tricky_flag in ("-enc", "--EncodedCommand", "/enc", "\u2013enc", "\u2014enc", "\u2015enc"):
        seen_sources.clear()
        verdict = powershell_gate.inspect_tool_call(
            "workspace_run",
            {"program": "pwsh", "args_json": json.dumps([tricky_flag, "QQ=="])},
        )
        assert verdict is not None and not verdict.inspectable
        assert seen_sources == [f"& 'pwsh' '{tricky_flag}' 'QQ=='"]
    assert len(argv_calls) == 6

    # If native PowerShell parser is available, verify real parser rejects /enc, --EncodedCommand,
    # and Unicode dash flags via inspect_powershell_argv while permitting benign -Command.
    if powershell_ast._powershell_executable() is not None:
        monkeypatch.setattr(
            powershell_gate, "inspect_powershell", powershell_ast.inspect_powershell
        )
        for blocked_flag in ("-enc", "--EncodedCommand", "/enc", "\u2013enc"):
            live_verdict = inspect_powershell_argv(["pwsh", blocked_flag, "QQ=="])
            assert not live_verdict.inspectable, blocked_flag
        benign = inspect_powershell_argv(["pwsh", "-Command", "Write-Output 'ok'"])
        assert benign.inspectable, benign.reason


def test_orphan_2_restore_input_order_wired_into_model_batching() -> None:
    dispatched: list[str] = []

    class _RecordingGateway:
        def generate(self, request: ModelRequest, _context: object) -> ModelResponse:
            tag = request.prompt.splitlines()[-1]
            dispatched.append(tag)
            return ModelResponse(
                text=f"out:{tag}",
                model="qwen-coder",
                tier=request.tier,
            )

    prefix_a = "SHARED CONTEXT A:\n" + ("def a(x): return x + 1\n" * 16)
    prefix_b = "SHARED CONTEXT B:\n" + ("def b(x): return x * 2\n" * 16)
    reqs = [
        ModelRequest(prompt=f"{prefix_a}\nr0", tier="code", system="Sys"),
        ModelRequest(prompt=f"{prefix_b}\nr1", tier="code", system="Sys"),
        ModelRequest(prompt=f"{prefix_a}\nr2", tier="code", system="Sys"),
        ModelRequest(prompt=f"{prefix_b}\nr3", tier="code", system="Sys"),
    ]
    plan = plan_prefix_coalesced_batch(
        [
            PrefixCoalescingItem(index=i, model="qwen-coder", system="Sys", prompt=r.prompt)
            for i, r in enumerate(reqs)
        ],
        scope="wave16c",
    )
    assert plan.scheduled_indices == (0, 2, 1, 3)

    ctx = local_owner_context(correlation_id="wave16c-batch")
    outcomes = generate_batch(_RecordingGateway(), reqs, ctx, max_workers=1, plan=plan)  # type: ignore[arg-type]
    assert dispatched == ["r0", "r2", "r1", "r3"]
    assert [o.response.text for o in outcomes if o.response is not None] == [
        "out:r0",
        "out:r1",
        "out:r2",
        "out:r3",
    ]

    # Pre-cancelled context exercises restore_input_order without dispatching calls.
    dispatched.clear()
    cancelled_ctx = local_owner_context(
        correlation_id="wave16c-cancel",
        cancellation=SimpleNamespace(cancelled=True, wait=lambda _t=None: True),  # type: ignore[arg-type]
    )
    cancelled_outcomes = generate_batch(
        _RecordingGateway(), reqs, cancelled_ctx, max_workers=2, plan=plan  # type: ignore[arg-type]
    )
    assert dispatched == []
    assert len(cancelled_outcomes) == 4
    assert all(isinstance(o.error, Cancelled) for o in cancelled_outcomes)

    # Non-permutation or negative-index plans are rejected up front via restore_input_order.
    for bad_indices in ((0, 0, 1, 2), (-1, 0, 1, 2), (0, 1, 2, 9)):
        bad_plan = PrefixCoalescingPlan(
            scheduled_indices=bad_indices,
            groups=(),
            prefix_group_count=0,
            coalesced_group_count=0,
            shared_prefix_chars=0,
            item_cache_keys=(None, None, None, None),
        )
        with pytest.raises(ValueError, match="permutation"):
            bad_plan.restore_input_order(["a", "b", "c", "d"])
        with pytest.raises(InvalidInput, match="permutation"):
            generate_batch(_RecordingGateway(), reqs, ctx, max_workers=1, plan=bad_plan)  # type: ignore[arg-type]
    assert dispatched == []


def test_orphan_3_operations_store_list_backup_runs_wired_into_backup_and_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "private_home" / "state"
    state.mkdir(parents=True)
    ops_db = state / "operations.db"
    monkeypatch.setenv("SONDER_DB", str(state / "memory.db"))
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(state / "autopilot.db"))
    monkeypatch.setenv("SONDER_FLEET_DB", str(state / "fleet.db"))
    monkeypatch.setenv("SONDER_OPERATIONS_DB", str(ops_db))
    monkeypatch.setenv("SONDER_QUEUED_ACTION_DB", str(state / "queued_actions.db"))
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(state / "runtime_policy.json"))

    # Before operations.db exists, recent_backup_runs returns [] with zero file creation.
    assert not ops_db.exists()
    assert sonder_backup.recent_backup_runs(limit=5) == []
    assert not ops_db.exists()

    with pytest.raises(sonder_backup.BackupError, match="positive integer"):
        sonder_backup.recent_backup_runs(limit=0)
    with pytest.raises(sonder_backup.BackupError, match="positive integer"):
        sonder_backup.recent_backup_runs(limit=True)  # type: ignore[arg-type]

    conn = sqlite3.connect(str(state / "memory.db"))
    try:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO notes (body) VALUES ('wave16c')")
        conn.commit()
    finally:
        conn.close()

    ops = OperationsStore(str(ops_db))
    backup_res = sonder_backup.create_backup(tmp_path / "backups", operations=ops)

    raw_runs = LegacyBackupGateway().recent_runs(limit=5, operations=ops)
    assert len(raw_runs) == 1
    assert raw_runs[0]["backup_id"] == backup_res.backup_id
    assert raw_runs[0]["status"] == "verified"
    assert raw_runs[0]["manifest_path"] == str(backup_res.path / "manifest.json")

    # Default runtime_resilience_check() omits backup_runs; opt-in includes redacted runs.
    default_report = runtime_resilience_check()
    assert "backup_runs" not in default_report

    with_runs = runtime_resilience_check(
        include_backup_runs=True,
        backup_runs_limit=5,
        operations=ops,
    )
    runs_summary = with_runs["backup_runs"]
    assert len(runs_summary) == 1
    assert runs_summary[0]["backup_id"] == backup_res.backup_id
    assert runs_summary[0]["status"] == "verified"
    assert runs_summary[0]["has_manifest"] is True
    assert "manifest_path" not in runs_summary[0]
    serialized = json.dumps(runs_summary)
    assert "private_home" not in serialized
    assert "\\" not in serialized


def test_orphan_4_node_health_gate_is_degraded_wired_into_display_node_health() -> None:
    clock_reads: list[float] = []
    now_value = [100.0]

    def fake_monotonic() -> float:
        clock_reads.append(now_value[0])
        return now_value[0]

    primary = "http://127.0.0.1:18501"
    worker = "https://192.0.2.10:8443/sonder-inference"
    gate = NodeHealthGate(
        policy=NodeHealthGatePolicy(
            min_samples=2,
            min_tg_ratio=0.70,
            degraded_cooldown_seconds=30.0,
        ),
        baselines={
            primary: NodeHealthBaseline(baseline_tg_tps=100.0),
            worker: NodeHealthBaseline(baseline_tg_tps=100.0),
        },
    )
    # Primary stays healthy (~100 tok/s); worker drops to 32 tok/s (<70% baseline) -> degraded until t=123.0.
    for step in (1, 2, 3):
        gate.observe_inference(
            primary, now=90.0 + step, decode_tps=100.0, output_tokens=64
        )
        gate.observe_inference(
            worker, now=90.0 + step, decode_tps=32.0, output_tokens=64
        )

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url=primary, model="default"),
        node_health_gate=gate,
        monotonic=fake_monotonic,
    )
    clock_reads.clear()
    shown = gw._display_node_health()
    # Single monotonic() read shared across status(now=now) and is_degraded(..., now=now).
    assert len(clock_reads) == 1
    assert shown[primary]["state"] == NODE_STATE_HEALTHY
    assert shown[primary]["degraded"] is False
    assert shown["https://192.0.2.10:8443"]["state"] == NODE_STATE_DEGRADED
    assert shown["https://192.0.2.10:8443"]["degraded"] is True

    # After cooldown expires (t=135.0), worker transitions to probation -> degraded is False.
    now_value[0] = 135.0
    clock_reads.clear()
    shown_after = gw._display_node_health()
    assert len(clock_reads) == 1
    assert shown_after["https://192.0.2.10:8443"]["state"] == NODE_STATE_PROBATION
    assert shown_after["https://192.0.2.10:8443"]["degraded"] is False


# --- Deliverable 3: Live Observatory TypeScript Schema Parity -----------------


def test_wave16c_live_observatory_ts_schema_parity() -> None:
    obs_schema = (
        _ROOT.parent
        / "obs-ag-wave7"
        / "src"
        / "ingest"
        / "live"
        / "diagnosticsSchemas.ts"
    )
    node_exe = _find_node_exe()
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(
            f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})"
        )

    pred_report = scrub_doctor_payload(
        build_prediction_reprompt_status(
            authorized_scope_ok=True,
            prediction={
                "status": "ok",
                "total_observations": 12,
                "top1_hits": 9,
                "top1_misses": 3,
            },
            kv_prefix_hook={
                "status": "ok",
                "lease_state": "idle",
                "scope_sha256_prefix": _HEX64[:12],
            },
            reprompt_hooks={
                "status": "ok",
                "active_watches": 1,
                "pending_wakeups": 0,
            },
        )
    )
    rt_reasons = sorted(SPEC_SUSPEND_REASONS)
    bad_reasons = [
        "",
        "NONE",
        "none ",
        "/etc/passwd",
        "sk-live-secret1234567890abcdef",
        12,
        -1,
    ]
    js = (
        "import { SPEC_SUSPEND_REASONS, readSpecSuspendReason, parsePredictionRepromptStatus } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const rtReasons = {json.dumps(rt_reasons)};\n"
        "const tsReasons = [...SPEC_SUSPEND_REASONS, 'unknown'].sort();\n"
        "if (JSON.stringify(rtReasons) !== JSON.stringify(tsReasons)) {\n"
        "  console.error({ rtReasons, tsReasons });\n"
        "  process.exit(1);\n"
        "}\n"
        "for (const r of rtReasons) {\n"
        "  if (readSpecSuspendReason(r) !== r) {\n"
        "    console.error('rejected valid reason', r);\n"
        "    process.exit(1);\n"
        "  }\n"
        "}\n"
        f"for (const bad of {json.dumps(bad_reasons)}) {{\n"
        "  if (readSpecSuspendReason(bad) !== null) {\n"
        "    console.error('accepted invalid reason', bad);\n"
        "    process.exit(1);\n"
        "  }\n"
        "}\n"
        f"const parsedPred = parsePredictionRepromptStatus({json.dumps(pred_report)});\n"
        "if (!parsedPred) {\n"
        "  console.error('parsePredictionRepromptStatus returned null');\n"
        "  process.exit(1);\n"
        "}\n"
        "console.log('TS_PARITY_16C_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    assert "TS_PARITY_16C_OK" in proc.stdout
