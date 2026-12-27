"""Wave-15O runtime usability inspector, w2_repack/CPLM deployable validation & Wave-11 orphans.

Covers:
Group A — One-command acceleration & prewarm status inspector (CLI + REPL):
  - ``sonder status --acceleration`` / ``sonder doctor --acceleration`` (JSON + plain-English)
  - REPL ``/prewarm`` & ``/status acceleration`` + ``plan``-mode permission gate coverage
  - ``RecipeScope`` authorization & foreign-scope masking (``S-KV-CROSS-SCOPE``)
  - Content-free & F09 scrubbing (raw paths, URLs with credentials, bidi/control chars)
  - ``P4ConformalCalibrationGate.peek_status`` armed/disarmed Wilson 95% LCB readout
  - ``W2CpuProfile`` 2,048-group CCD1/iGPU crossover readout
  - ``SpeculativeTurnPrepacker`` dirty/clean block ratio
  - Cached SI ``w2_repack``, ``cplm``, and ``speculative_distribution`` projections

Group B — Cross-repo ``HealthSnapshot.w2_repack`` & golden ``deployable`` CPLM sidecar:
  - Top-level ``diagnostics`` & ``backends[].runtime.diagnostics`` selection
  - ``10**400`` overflow, ``bool``, negative, ``groups`` mismatch, ``elapsed_us`` alias/conflict
  - ``calls == 0`` distinguished from absent (``None``)
  - Golden ``deployable`` ``.cplm.safetensors`` companion: ``vocab_size``, ``mkn_u16_v1``,
    exact ``(1, 14)`` gate under ``use_rich_lex_gate + use_subword_morphology``, 160 B
    ``12f_decl``, 96 B (``2x12`` & flat-24) ``cplm_tree2_budget_controller_v1``, 1,056 B
    (``2x66x2``) ``cplm_tree2_lazy_pregate_v1``, inner/outer/nested SHA-256 tamper rejection,
    and ``summary`` fields (``companion_kind``, ``tree2_budget_status``, ``tree2_lazy_pregate_status``).

Group C — All 4 net-new Wave-11 runtime AST orphans via real production callers:
  1. ``npu.service.diagnostics_line`` via ``sonder_doctor.npu_diagnostics_summary`` / collector
  2. ``cached_model_capability_lines`` via ``OllamaWorkerPool.operator_status_lines``
  3. ``policies_from_mapping`` via ``ExternalMcpBridge.from_mapping`` & ``build_runtime``
  4. ``prewarm_gate.await_prewarm`` via ``OllamaWorkerPool.request`` under concurrent contention

Strict 0 ``mmap.__new__`` calls enforced via fixture-scoped ``sys.addaudithook``.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest


_AUDIT_HOOK_INSTALLED = False
_AUDIT_STATE = {"active": False, "attempts": 0}


def _audit_no_mmap(event: str, _args: tuple[object, ...]) -> None:
    if _AUDIT_STATE["active"] and event == "mmap.__new__":
        _AUDIT_STATE["attempts"] += 1
        raise RuntimeError("mmap is forbidden in Wave-15O tests")


@pytest.fixture(autouse=True)
def _forbid_mmap() -> Any:
    """Enforce zero mmap.__new__ attempts via a single module-level audit hook."""
    global _AUDIT_HOOK_INSTALLED
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_audit_no_mmap)
        _AUDIT_HOOK_INSTALLED = True
    _AUDIT_STATE["active"] = True
    _AUDIT_STATE["attempts"] = 0
    try:
        yield
    finally:
        _AUDIT_STATE["active"] = False
        assert _AUDIT_STATE["attempts"] == 0, (
            f"unexpected mmap.__new__ attempts: {_AUDIT_STATE['attempts']}"
        )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_sha256(obj: object) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
    return _sha256_hex(raw)


class _FakePrepacker:
    def __init__(self, prefix: object | None = None, snap: dict[str, object] | None = None) -> None:
        self._prefix = prefix
        self._snap = snap or {
            "status": "warm",
            "file_count": 4,
            "wire_bytes": 512,
            "block_count": 4,
            "dirty_blocks": 1,
            "cold_reads": 4,
            "hot_reads": 12,
            "prefix_sha256": "a" * 64,
            "link_domain_closed": True,
        }

    def current_prefix(self, _scope: object, _selection: object, _policy: object) -> object | None:
        return self._prefix

    def status_snapshot(self) -> dict[str, object]:
        return dict(self._snap)


class _RecordingSink:
    def __init__(self) -> None:
        self.pins: list[object] = []
        self.revokes: list[tuple[str, int]] = []

    def try_pin(self, hint: object) -> bool:
        self.pins.append(hint)
        return True

    def revoke(self, scope_sha256: str, generation: int) -> None:
        self.revokes.append((scope_sha256, generation))


def _make_armed_gate(scope_hash: str) -> Any:
    from sonder_runtime.application.prediction.p4_conformal_gate import (
        CalibrationBinding,
        P4ConformalCalibrationGate,
        P4Signal,
    )

    binding = CalibrationBinding(
        scope_sha256=scope_hash,
        model_id="test-model",
        tokenizer_id="tok-v1",
        template_id="tpl-v1",
        selection_epoch=1,
        policy_epoch=1,
    )
    gate = P4ConformalCalibrationGate(
        binding,
        window_size=512,
        min_support=256,
        threshold=0.975,
        max_label_age_s=600.0,
        pending_ttl_s=60.0,
    )
    sig = P4Signal(
        action="implement",
        confidence=0.99,
        native_hint="ctx_pack",
        cold=False,
        proactive_allowed=True,
    )
    prefix_hex = _sha256_hex(b"prefix")
    for turn in range(1, 261):
        now_ms = turn * 100
        assert gate.record_prediction(
            turn=turn,
            revision=1,
            prefix_sha256=prefix_hex,
            prefix_bytes=64,
            signal=sig,
            now_ms=now_ms,
            mode="shadow",
        )
        gate.observe_foreground(
            turn=turn,
            prefix_sha256=prefix_hex,
            prefix_bytes=64,
            now_ms=now_ms + 10,
        )
    return gate


# ---------------------------------------------------------------------------
# Group A — Acceleration & Prewarm Status Inspector (CLI + REPL + Permissions)
# ---------------------------------------------------------------------------


def test_group_a_scope_authorization_p4_lcb_prepacker_and_si_projection(tmp_path: Path) -> None:
    from sonder_runtime.adapters.inference.sonder_inference_gateway import HealthSnapshot
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
    from sonder_runtime.application.observability.acceleration_status import (
        ACCELERATION_STATUS_SCHEMA,
        format_acceleration_status,
    )
    from sonder_runtime.application.ports.speculative_turn_prepacker import PackScope
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
        FleetPressure,
        NextPromptKvPrefixHook,
        scope_sha256,
    )
    from sonder_runtime.bootstrap.acceleration_status import collect_acceleration_status

    pack_scope = PackScope("local", "proj-a", "sess-1", "p-1")
    prepacker = _FakePrepacker()
    gate = _make_armed_gate(scope_sha256(pack_scope))
    hook = NextPromptKvPrefixHook(
        pack_scope,
        prepacker,  # type: ignore[arg-type]
        lambda: FleetPressure("NORMAL", True, 0, 0, 1000, epoch=1),
        _RecordingSink(),
        gate=gate,
    )
    hook.command("/hooks add kvpin when_idle_prewarm_prefix", pack_scope)

    svc = RePromptWakeupService(auto_start_watcher=False, journal_path=tmp_path / "j.json")
    try:
        svc.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=("local", "proj-a", "default"))
        snap = HealthSnapshot(
            base_url="http://127.0.0.1:8080",
            state="ready",
            detail="ok",
            checked_at=datetime.now(timezone.utc),
            checked_monotonic=1.0,
            document={
                "backends": [
                    {
                        "default": True,
                        "runtime": {
                            "diagnostics": {
                                "w2_repack": {
                                    "calls": 7,
                                    "pq2_groups": 1024,
                                    "q4_groups": 1024,
                                    "groups": 2048,
                                    "ccd1_pinned": True,
                                    "last_elapsed_us": 412,
                                },
                                "cplm": {
                                    "tree2_budget_active": True,
                                    "tree2_budget_schema": "cplm_tree2_budget_controller_v1",
                                    "tree2_draft_active": True,
                                    "richgate_schema": "contextual_richgate_12f_decl_v1",
                                },
                                "speculative_distribution": {
                                    "verifier_mode": "exact_match",
                                    "sample_count": 32,
                                    "window_capacity": 64,
                                    "mean_expected_acceptance": 0.78,
                                    "mean_tv_distance": 0.04,
                                    "observed_accept_rate": 0.75,
                                    "finite": True,
                                },
                            }
                        },
                    }
                ]
            },
        )

        # Authorized caller sees full P4 Wilson 95% LCB + prepacker + W2 + SI state.
        ok_report = collect_acceleration_status(
            reprompt_service=svc,
            authorized_scope=("local", "proj-a", "default"),
            prepacker=prepacker,
            health_snapshot=snap,
            training_active=True,
        )
        assert ok_report["schema"] == ACCELERATION_STATUS_SCHEMA
        assert ok_report["authorized_scope_ok"] is True
        pw = ok_report["prewarm"]
        assert isinstance(pw, dict)
        assert pw["enabled"] is True
        assert pw["armed"] is True
        assert pw["reason"] == "armed"
        assert pw["support"] == 260
        assert pw["successes"] == 260
        assert pw["fresh_support"] == 260
        assert isinstance(pw["lower_bound"], float) and pw["lower_bound"] >= 0.975
        assert isinstance(pw["fdr_upper_bound"], float) and pw["fdr_upper_bound"] < 0.025
        assert pw["lease_state"] == "idle"
        assert isinstance(pw["scope_sha256_prefix"], str) and len(pw["scope_sha256_prefix"]) == 12

        # Scheduler W2 2,048-group crossover.
        sched = ok_report["scheduler"]
        assert isinstance(sched, dict)
        assert sched["routing_target"] == "CPU_CCD1_BACKGROUND"
        assert sched["foreground_tree2_target"] == "CPU_CCD0_VCACHE"
        assert sched["training_active_guard"] == "active_zero_vram"
        assert isinstance(sched["w2_crossover_2048_pq2"]["cpu_us"], int)
        assert isinstance(sched["w2_crossover_2048_q4"]["cpu_us"], int)

        # Prepacker dirty/clean ratio: (4 - 1) / 4 = 0.75.
        pp = ok_report["prepacker"]
        assert isinstance(pp, dict)
        assert pp["status"] == "warm"
        assert pp["dirty_blocks"] == 1
        assert pp["block_count"] == 4
        assert pp["clean_reuse_ratio"] == pytest.approx(0.75)
        assert pp["cold_reads"] == 4
        assert pp["hot_reads"] == 12
        assert pp["link_domain_closed"] is True

        # SI projections.
        si = ok_report["sonder_inference"]
        assert isinstance(si, dict) and si["available"] is True
        assert si["w2_repack"]["groups"] == 2048
        assert si["w2_repack"]["ccd1_pinned"] is True
        assert si["cplm"]["tree2_budget_active"] is True
        assert si["speculative_distribution"]["verifier_mode"] == "exact_match"

        # Plain-English text renders headline & sections.
        rendered = format_acceleration_status(ok_report, as_json=False)
        assert "Prewarm is enabled and armed" in rendered
        assert "CPU_CCD1_BACKGROUND" in rendered
        assert "CPU_CCD0_VCACHE" in rendered
        assert "75.00%" in rendered
        assert "w2_repack: calls=7" in rendered
        assert "cplm: tree2_budget_active=True" in rendered
        assert "spec_dist: mode=exact_match" in rendered

        # Foreign scope MUST be masked with zero cross-scope leakage (S-KV-CROSS-SCOPE).
        foreign = collect_acceleration_status(
            reprompt_service=svc,
            authorized_scope=("local", "other-project", "default"),
            prepacker=prepacker,
            health_snapshot=snap,
        )
        assert foreign["authorized_scope_ok"] is False
        fpw = foreign["prewarm"]
        assert fpw["status"] == "unauthorized_scope"
        assert fpw["authorized"] is False
        assert fpw["enabled"] is False
        assert fpw["armed"] is False
        assert fpw["support"] == 0
        assert fpw["lower_bound"] is None
        assert fpw["lease_state"] == "masked"
        assert fpw["scope_sha256_prefix"] is None
        # Prepacker counts must also be masked for foreign scope!
        fpp = foreign["prepacker"]
        assert fpp["status"] == "disabled"
        assert fpp["block_count"] == 0
        assert fpp["dirty_blocks"] == 0
        assert fpp["cold_reads"] == 0
        assert fpp["hot_reads"] == 0
        # Unobserved training_active must report "unknown" (never fabricated).
        assert foreign["scheduler"]["training_active_guard"] == "unknown"
        assert "unauthorized_scope" in format_acceleration_status(foreign, as_json=False)

        # Unowned hook binding (authorized_scope=None) must also fail closed.
        svc_unowned = RePromptWakeupService(auto_start_watcher=False, journal_path=tmp_path / "j2.json")
        try:
            svc_unowned.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=None)
            unowned_res = svc_unowned.kv_prefix_status_summary(
                authorized_scope=("local", "proj-a", "default")
            )
            assert unowned_res["authorized"] is False
            assert unowned_res["status"] == "unauthorized_scope"
        finally:
            svc_unowned.close()
    finally:
        svc.close()


def test_group_a_content_free_f09_redaction() -> None:
    from sonder_runtime.application.observability.acceleration_status import (
        build_acceleration_status,
        format_acceleration_status,
    )

    win_backslash = chr(90) + ":" + "\\Users\\alice\\private\\repo"
    win_fwdslash = chr(90) + ":" + "/Users/alice/private/fwdrepo"
    report = build_acceleration_status(
        npu_diagnostics_line=(
            f"routing=off\u202e secret=https://user:pass@127.0.0.1:9999/api "
            f"{win_backslash} {win_fwdslash} /home/alice/secret/project"
        ),
        pool_capability_lines=(
            "worker https://admin:tok@example.invalid/v1 path=/var/private/models/x",
        ),
    )
    serialized = format_acceleration_status(report, as_json=True)
    text = format_acceleration_status(report, as_json=False)
    for blob in (serialized, text):
        assert "user:pass" not in blob
        assert "admin:tok" not in blob
        assert "alice\\private" not in blob
        assert "alice/private" not in blob
        assert "/home/alice/secret" not in blob
        assert "/var/private/models" not in blob
        assert "\u202e" not in blob
        assert "[redacted-url]" in blob or "[redacted-path]" in blob


def test_group_a_cli_acceleration_flags_and_repl_plan_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import runtime.permission_modes as pm
    from sonder_runtime import __main__ as cli_main
    from sonder_runtime.adapters import command_catalog

    # Verify REPL /prewarm permission gate coverage & plan-mode allowance.
    assert command_catalog.narrow_branch_tools("/prewarm", "", ("x",)) == ("prewarm_status",)
    assert pm.risk_of("prewarm_status") == "safe"
    assert (
        pm.decide("prewarm_status", mode="plan", interactive=False, rule_lookup=lambda _t: None).action
        == pm.ALLOW
    )

    # CLI parser accepts --acceleration on both status and doctor.
    parser = cli_main.build_parser()
    status_args = parser.parse_args(["status", "--acceleration", "--json"])
    assert status_args.acceleration is True
    doctor_args = parser.parse_args(["doctor", "--acceleration", "--skip-ollama", "--skip-inference", "--json"])
    assert doctor_args.acceleration is True

    # Point state home at tmp_path so CLI status touches no real user dirs.
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    rc = cli_main.cmd_status(status_args)
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["acceleration"]["schema"] == "sonder.runtime.acceleration_status/1"

    status_text_args = parser.parse_args(["status", "--acceleration"])
    rc_text = cli_main.cmd_status(status_text_args)
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "Prewarm" in out_text
    assert "CPU_CCD1_BACKGROUND" in out_text


def test_group_a_repl_contains_prewarm_and_status_acceleration() -> None:
    repl_src = (
        Path(__file__).resolve().parents[1]
        / "sonder_runtime"
        / "interfaces"
        / "repl"
        / "repl.py"
    ).read_text(encoding="utf-8")
    assert 'elif cmd == "/prewarm":' in repl_src
    assert 'elif status_arg == "acceleration":' in repl_src
    assert "collect_acceleration_status(" in repl_src


# ---------------------------------------------------------------------------
# Group B — HealthSnapshot.w2_repack & Golden Deployable CPLM Sidecar
# ---------------------------------------------------------------------------


def test_group_b_w2_repack_projection_variants_and_rejection() -> None:
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        HealthSnapshot,
        parse_w2_repack_diagnostics,
    )

    now = datetime.now(timezone.utc)

    # Top-level diagnostics with calls=0 must be distinguished from None.
    snap_zero = HealthSnapshot(
        base_url="http://127.0.0.1:8080",
        state="ready",
        detail="ok",
        checked_at=now,
        checked_monotonic=1.0,
        document={
            "diagnostics": {
                "w2_repack": {
                    "calls": 0,
                    "pq2_groups": 0,
                    "q4_groups": 0,
                    "ccd1_pinned": False,
                    "elapsed_us": 0,
                }
            }
        },
    )
    assert snap_zero.w2_repack is not None
    assert snap_zero.w2_repack.calls == 0
    assert snap_zero.w2_repack.groups == 0
    assert snap_zero.w2_repack.ccd1_pinned is False
    assert snap_zero.w2_repack.last_elapsed_us == 0

    # Absent returns None.
    assert parse_w2_repack_diagnostics({"diagnostics": {}}) is None

    # Full backends[].runtime.diagnostics with explicit default=True winning.
    full_doc: dict[str, object] = {
        "backends": [
            {
                "default": False,
                "runtime": {"diagnostics": {"w2_repack": {"calls": 1, "groups": 100, "ccd1_pinned": False}}},
            },
            {
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "w2_repack": {
                            "calls": 9,
                            "pq2_groups": 1536,
                            "q4_groups": 512,
                            "groups": 2048,
                            "ccd1_pinned": True,
                            "last_elapsed_us": 777,
                        }
                    }
                },
            },
        ]
    }
    proj = parse_w2_repack_diagnostics(full_doc)
    assert proj is not None
    assert proj.calls == 9
    assert proj.pq2_groups == 1536
    assert proj.q4_groups == 512
    assert proj.groups == 2048
    assert proj.ccd1_pinned is True
    assert proj.last_elapsed_us == 777

    # Groups alone accepted (explicit bool ccd1_pinned required).
    groups_only = parse_w2_repack_diagnostics(
        {"diagnostics": {"w2_repack": {"calls": 3, "groups": 4096, "ccd1_pinned": False}}}
    )
    assert groups_only is not None
    assert groups_only.groups == 4096
    assert groups_only.pq2_groups == 0
    assert groups_only.q4_groups == 0

    # Closed rejections: unknown keys, missing/non-bool ccd1_pinned, overflow 10**400, bool, negative, mismatch, partial pair, elapsed conflict.
    bad_cases: list[dict[str, object]] = [
        {"calls": 10**400, "groups": 1, "ccd1_pinned": False},
        {"calls": True, "groups": 1, "ccd1_pinned": False},
        {"calls": 1, "groups": 10**400, "ccd1_pinned": False},
        {"calls": 1, "groups": -1, "ccd1_pinned": False},
        {"calls": 1, "pq2_groups": 100, "q4_groups": 200, "groups": 999, "ccd1_pinned": False},
        {"calls": 1, "pq2_groups": 100, "ccd1_pinned": False},
        {"calls": 1, "groups": 10},
        {"calls": 1, "groups": 10, "ccd1_pinned": "yes"},
        {"calls": 1, "groups": 10, "ccd1_pinned": False, "unknown_key": 1},
        {"calls": 1, "groups": 10, "ccd1_pinned": False, "last_elapsed_us": 5, "elapsed_us": 6},
        {"calls": 1, "groups": 10, "ccd1_pinned": False, "last_elapsed_us": True},
    ]
    for bad in bad_cases:
        assert parse_w2_repack_diagnostics({"diagnostics": {"w2_repack": bad}}) is None, bad


def _build_golden_receipt(
    *,
    budget_2d: bool = True,
    tamper_budget_inner: bool = False,
    tamper_pregate_outer: bool = False,
    tamper_12f_inner: bool = False,
) -> str:
    # 160 B contextual_richgate_12f_decl_v1
    l6 = [0.1] * 10
    mean9 = [0.0] * 9
    std9 = [1.0] * 9
    res12 = [0.0] * 12
    packed_12f = struct.pack("<40f", *(l6 + mean9 + std9 + res12))
    assert len(packed_12f) == 160
    unpacked_12f = list(struct.unpack("<40f", packed_12f))
    psha_12f = _sha256_hex(b"\x00" * 160 if tamper_12f_inner else packed_12f)
    gate_12f = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "param_bytes": 160,
        "feature_names": [
            "intercept",
            "base_novel_entropy",
            "log1p_lex_max_prob",
            "has_bigram_hit",
            "has_skip_hit",
            "pointer_seen_mass",
            "log1p_bigram_mass",
            "log1p_skip_mass",
            "bigram_skip_agreement",
            "base_top1_prob",
            "decl_cue_hit",
            "decl_top_prob",
        ],
        "l6_weights": unpacked_12f[:10],
        "feature_mean": unpacked_12f[10:19],
        "feature_std": unpacked_12f[19:28],
        "residual_weights": unpacked_12f[28:40],
        "payload_b64": base64.b64encode(packed_12f).decode("ascii"),
        "payload_sha256": psha_12f,
        "ring_config": {
            "max_entries": 64,
            "max_chain": 12,
            "file_sep_id": 15,
            "clear_ids": [0],
            "keywords": ["class"],
        },
    }

    # 96 B cplm_tree2_budget_controller_v1 (2x12 or flat-24)
    raw_24 = [float(i) * 0.01 for i in range(24)]
    packed_budget = struct.pack("<24f", *raw_24)
    assert len(packed_budget) == 96
    unpacked_budget = list(struct.unpack("<24f", packed_budget))
    budget_weights: object = (
        [unpacked_budget[:12], unpacked_budget[12:]] if budget_2d else unpacked_budget
    )
    budget_obj = {
        "schema_version": "cplm_tree2_budget_controller_v1",
        "param_bytes": 96,
        "weights_f32": budget_weights,
        "payload_b64": base64.b64encode(packed_budget).decode("ascii"),
        "payload_sha256": _sha256_hex(b"\x01" * 96 if tamper_budget_inner else packed_budget),
        "price_profile": {"B1": 1.0, "B2": 2.0, "B3": 3.0, "B4": 4.0},
    }

    # 1,056 B cplm_tree2_lazy_pregate_v1 (2x66x2 = 264 float32)
    pregate_vals: list[float] = []
    for _ in range(132):
        pregate_vals.extend((0.8, 0.4))  # 0 <= joint <= primary <= 1
    packed_pregate = struct.pack("<264f", *pregate_vals)
    assert len(packed_pregate) == 1056
    pregate_obj = {
        "schema_version": "cplm_tree2_lazy_pregate_v1",
        "param_bytes": 1056,
        "slots": 66,
        "modes": ["greedy", "T0.8"],
        "payload_b64": base64.b64encode(packed_pregate).decode("ascii"),
        "payload_sha256": _sha256_hex(packed_pregate),
    }

    outer_pregate_sha = "f" * 64 if tamper_pregate_outer else _canonical_sha256(pregate_obj)
    receipt = {
        "schema_version": "contextual_richgate_12f_decl_v1",
        "contextual_richgate_12f_decl": gate_12f,
        "richgate_12f_decl_sha256": _canonical_sha256(gate_12f),
        "cplm_tree2_budget_controller": budget_obj,
        "tree2_budget_sha256": _canonical_sha256(budget_obj),
        "tree2_lazy_pregate": pregate_obj,
        "tree2_lazy_pregate_sha256": outer_pregate_sha,
    }
    return json.dumps(receipt, sort_keys=True, separators=(",", ":"))


def _make_deployable_header(
    *,
    companion_kind: str = "deployable",
    vocab_size: str | None = "32768",
    use_mkn: str = "1",
    use_skip_bigram: str = "1",
    score_enc: str = "mkn_u16_v1",
    gate_width: int = 21,
    morph_gate_width: int | None = 14,
    receipt_json: str | None = None,
) -> dict[str, object]:
    meta: dict[str, str] = {
        "orrery_cplm_dim": "32",
        "orrery_cplm_use_induction": "1",
        "orrery_cplm_use_novel_lexical_mem": "1",
        "orrery_cplm_lex_format": "csr_v1",
        "orrery_cplm_use_mkn_backoff": use_mkn,
        "orrery_cplm_use_skip_bigram": use_skip_bigram,
        "orrery_cplm_lex_score_encoding": score_enc,
        "orrery_cplm_use_rich_lex_gate": "1",
        "orrery_cplm_use_subword_morphology": "1",
        "cplm_companion_kind": companion_kind,
    }
    if vocab_size is not None:
        meta["vocab_size"] = vocab_size
    if receipt_json is not None:
        meta["orrery_cplm_lex_receipt_json"] = receipt_json
    hdr: dict[str, object] = {
        "__metadata__": meta,
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": [1, gate_width],
            "data_offsets": [0, 4 * gate_width],
        },
    }
    if morph_gate_width is not None:
        hdr["cplm_head.morph_gate_proj.weight"] = {
            "dtype": "F32",
            "shape": [1, morph_gate_width],
            "data_offsets": [4 * gate_width, 4 * gate_width + 4 * morph_gate_width],
        }
    return hdr


def test_group_b_cplm_golden_deployable_validation(tmp_path: Path) -> None:
    from sonder_runtime.adapters.inference import cplm_sidecar

    # Valid golden deployable with 2x12 budget mirror.
    hdr_2d = _make_deployable_header(receipt_json=_build_golden_receipt(budget_2d=True))
    errors, summary = cplm_sidecar.validate_cplm_header(hdr_2d)
    assert errors == [], errors
    assert summary["companion_kind"] == "deployable"
    assert summary["vocab_size"] == 32768
    assert summary["richgate_status"] == "valid"
    assert summary["tree2_budget_status"] == "active"
    assert summary["tree2_lazy_pregate_status"] == "active"

    # Valid golden deployable with flat-24 budget mirror.
    hdr_flat = _make_deployable_header(receipt_json=_build_golden_receipt(budget_2d=False))
    errors_flat, summary_flat = cplm_sidecar.validate_cplm_header(hdr_flat)
    assert errors_flat == [], errors_flat
    assert summary_flat["tree2_budget_status"] == "active"

    # Reject missing vocab_size, missing mkn flag, wrong novel_lex/morph gate shapes, and digest tampers.
    e_no_vocab, _ = cplm_sidecar.validate_cplm_header(_make_deployable_header(vocab_size=None))
    assert any("vocab_size" in e for e in e_no_vocab)

    e_no_mkn, _ = cplm_sidecar.validate_cplm_header(_make_deployable_header(use_mkn="0"))
    assert any("mkn_backoff" in e for e in e_no_mkn)

    e_shape, _ = cplm_sidecar.validate_cplm_header(_make_deployable_header(gate_width=14))
    assert any("novel_lex_gate_proj.weight" in e and "(1, 21)" in e for e in e_shape)

    e_morph, _ = cplm_sidecar.validate_cplm_header(_make_deployable_header(morph_gate_width=12))
    assert any("morph_gate_proj.weight" in e and "(1, 14)" in e for e in e_morph)

    e_morph_missing, _ = cplm_sidecar.validate_cplm_header(
        _make_deployable_header(morph_gate_width=None)
    )
    assert any("missing cplm_head.morph_gate_proj.weight" in e for e in e_morph_missing)

    e_tb, s_tb = cplm_sidecar.validate_cplm_header(
        _make_deployable_header(receipt_json=_build_golden_receipt(tamper_budget_inner=True))
    )
    assert any("payload_sha256" in e for e in e_tb)
    assert s_tb["tree2_budget_status"] == "invalid"

    e_tp, s_tp = cplm_sidecar.validate_cplm_header(
        _make_deployable_header(receipt_json=_build_golden_receipt(tamper_pregate_outer=True))
    )
    assert any("tree2_lazy_pregate_sha256" in e for e in e_tp)
    assert s_tp["tree2_lazy_pregate_status"] == "invalid"

    e_12f, _ = cplm_sidecar.validate_cplm_header(
        _make_deployable_header(receipt_json=_build_golden_receipt(tamper_12f_inner=True))
    )
    assert any("richgate_12f_decl" in e and "payload_sha256" in e for e in e_12f)

    # archive_only recognized and surfaced.
    _, arch_sum = cplm_sidecar.validate_cplm_header(
        _make_deployable_header(
            companion_kind="archive_only",
            vocab_size=None,
            use_mkn="0",
            use_skip_bigram="0",
            gate_width=18,
            morph_gate_width=None,
        )
    )
    assert arch_sum["companion_kind"] == "archive_only"

    # End-to-end check_cplm_sidecar on real .cplm.safetensors file (zero mmap).
    raw_hdr = json.dumps(hdr_2d, separators=(",", ":")).encode("utf-8")
    sidecar = tmp_path / "golden.cplm.safetensors"
    sidecar.write_bytes(struct.pack("<Q", len(raw_hdr)) + raw_hdr + (b"\x00" * (4 * (21 + 14))))
    res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert res["status"] == "ok", res
    assert "companion_kind=deployable" in res["detail"]
    assert "tree2_budget=active" in res["detail"]
    assert "tree2_lazy_pregate=active" in res["detail"]

    # Optional cross-repo ingestion check when SONDER_TEST_GOLDEN_DEPLOYABLE_CPLM is set.
    golden_env = os.environ.get("SONDER_TEST_GOLDEN_DEPLOYABLE_CPLM", "").strip()
    if golden_env:
        orrery_golden = Path(golden_env)
        assert orrery_golden.is_file(), "configured golden deployable sidecar missing"
        g_hdr, g_err = cplm_sidecar.read_safetensors_header_only(orrery_golden)
        assert g_err == "" and g_hdr is not None
        g_errors, g_summary = cplm_sidecar.validate_cplm_header(g_hdr)
        assert g_errors == [], g_errors
        assert g_summary["companion_kind"] == "deployable"
        assert g_summary["richgate_status"] == "valid"
        assert g_summary["tree2_budget_status"] == "active"
        assert g_summary["tree2_lazy_pregate_status"] == "active"
        g_res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(orrery_golden)})
        assert g_res["status"] == "ok", g_res


# ---------------------------------------------------------------------------
# Group C — All 4 Wave-11 AST Orphans via Real Production Callers
# ---------------------------------------------------------------------------


def test_group_c_orphan1_npu_diagnostics_line_non_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    import runtime.sonder_doctor as sonder_doctor
    from sonder_runtime.adapters.accelerators.npu import service as npu_service
    from sonder_runtime.platform import system_profile

    called: list[str] = []
    real_diag = npu_service.diagnostics_line

    def _spy_diag(state: Any = None) -> str:
        called.append("diagnostics_line")
        return real_diag(state=state)

    def _forbid_probe() -> Any:
        raise AssertionError("detect_npu_hardware MUST NOT be called on cached status reads")

    monkeypatch.setattr(npu_service, "diagnostics_line", _spy_diag)
    monkeypatch.setattr(system_profile, "detect_npu_hardware", _forbid_probe)

    line = sonder_doctor.npu_diagnostics_summary()
    assert called == ["diagnostics_line"]
    assert isinstance(line, str) and len(line) > 0


def test_group_c_orphan2_cached_model_capability_lines_via_pool() -> None:
    from sonder_runtime.adapters.inference.ollama_pool import (
        _PROTOCOL,
        OllamaWorkerPool,
        WorkerCapabilities,
    )

    pool = OllamaWorkerPool(
        "http://127.0.0.1:11434",
        ("http://127.0.0.1:11435",),
        capability_probe_timeout_seconds=0.1,
        capability_prober=lambda _origin: WorkerCapabilities(
            protocol=_PROTOCOL,
            version="0.6.0",
            models=("qwen3:8b",),
            observed_at=time.monotonic(),
            effective_max_inflight=1,
            model_contexts={"qwen3:8b": 32768},
            loaded_models=("qwen3:8b",),
            supports_tools={"qwen3:8b": True},
            model_active_billions={"qwen3:8b": 8.0},
        ),
    )
    assert pool.enabled is True
    pool.refresh_capabilities()

    lines = pool.operator_status_lines()
    joined = "\n".join(lines)
    assert "cached model capabilities (healthy snapshots only):" in joined
    assert "qwen3:8b: origins=2 resident=2 max_context=32768 tools=yes active=8.0B (cached)" in joined
    assert "http://127.0.0.1:11434" not in joined
    assert "http://127.0.0.1:11435" not in joined


def test_group_c_orphan3_policies_from_mapping_via_bridge_and_container() -> None:
    from sonder_runtime.adapters.external_mcp import ExternalMcpBridge
    from sonder_runtime.adapters.runtime_capabilities import RuntimeCapabilities
    from sonder_runtime.adapters.runtime_configuration import RuntimeConfig
    from sonder_runtime.adapters.runtime_container import build_runtime

    good_cfg: dict[str, object] = {
        "servers": [
            {
                "name": "local-docs",
                "endpoint": "http://127.0.0.1:9001/mcp",
                "tools": [
                    {"name": "read_doc", "read_only": True, "capabilities": ["read"]},
                ],
            }
        ]
    }
    bridge = ExternalMcpBridge.from_mapping(good_cfg)
    manifest = bridge.safe_manifest()
    assert manifest["servers"][0]["name"] == "local-docs"
    assert manifest["servers"][0]["tools"][0]["name"] == "read_doc"

    rt = build_runtime(
        RuntimeConfig(),
        RuntimeCapabilities(),
        external_mcp_config=good_cfg,
    )
    assert isinstance(rt.external_mcp, ExternalMcpBridge)

    # Inline secrets MUST be rejected.
    with pytest.raises(ValueError, match="credentials"):
        ExternalMcpBridge.from_mapping({"api_key": "sk-secret", "servers": []})

    # Unknown server keys MUST be rejected.
    with pytest.raises(ValueError, match="unknown fields"):
        ExternalMcpBridge.from_mapping(
            {"servers": [{"name": "x", "endpoint": "http://127.0.0.1:9001/mcp", "tools": [], "bogus": 1}]}
        )


def test_group_c_orphan4_await_prewarm_via_pool_request() -> None:
    from sonder_runtime.adapters.inference import prewarm_gate
    from sonder_runtime.adapters.inference.ollama_pool import (
        _PROTOCOL,
        OllamaWorkerPool,
        WorkerCapabilities,
    )

    model = "wave15o-prewarm-test"
    pool = OllamaWorkerPool(
        "http://127.0.0.1:11434",
        max_inflight_per_worker=1,
        admission_timeout_seconds=1.5,
        capability_prober=lambda _origin: WorkerCapabilities(
            protocol=_PROTOCOL,
            version="0.6.0",
            models=(model,),
            observed_at=time.monotonic(),
            effective_max_inflight=1,
        ),
    )
    pool.refresh_capabilities()

    assert prewarm_gate.begin(model) is True
    order: list[str] = []
    errors: list[BaseException] = []
    fg_started = threading.Event()

    def _finish_prewarm() -> None:
        fg_started.wait(timeout=1.0)
        time.sleep(0.15)
        order.append("prewarm_done")
        prewarm_gate.finish(model)

    def _run_fg() -> None:
        try:
            fg_started.set()
            res = pool.request(
                lambda _origin: (order.append("fg_sent"), "ok")[1],
                model=model,
                admission_timeout_seconds=1.5,
            )
            assert res == "ok"
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t_pw = threading.Thread(target=_finish_prewarm)
    t_fg = threading.Thread(target=_run_fg)
    t_pw.start()
    t_fg.start()
    t_pw.join(timeout=3.0)
    t_fg.join(timeout=3.0)

    assert not errors, errors
    assert order == ["prewarm_done", "fg_sent"]

    # A prewarm thread calling pool.request MUST NOT deadlock on itself.
    assert prewarm_gate.begin(model) is True
    try:
        res_self = prewarm_gate.run_as_prewarm(
            lambda: pool.request(
                lambda _origin: "self-ok",
                model=model,
                admission_timeout_seconds=0.5,
            )
        )
        assert res_self == "self-ok"
    finally:
        prewarm_gate.finish(model)
