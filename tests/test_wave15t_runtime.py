"""Wave-15T Runtime verification tests:
- End-to-end secret/URL/Win-path/POSIX-path scrubbing across
  ``render_reprompt_status``, ``render_watch_status``, REPL ``/reprompt json``,
  and ``cmd_doctor --prediction --json`` while preserving 64-hex SHA-256 digests
  and Observatory closed-schema Node TS parity
- SI ``/v1/sonder/health`` 3-key legacy vs 9-key Wave-15S ``fused_q8_lm_head``
  and 5-key ``tree_draft_verify`` projection + doctor formatting (zero cold probes)
- All 4 Wave-16 AST orphans wired directly (NO ``getattr`` indirection):
  1. ``RePromptWakeupService.kv_prefix_status_summary``
  2. ``NextPromptKvPrefixHook.revoke_now``
  3. ``WorkflowPredictor.reset_session``
  4. ``SonderInferenceProtocolProbe.probe_capabilities``
- Scoped ``sys.addaudithook`` asserting 0 ``mmap`` events and ``runtime/server.py <= 23,739`` lines
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from sonder_runtime import __main__ as runtime_main
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_fused_q8_lm_head,
    parse_tree_draft_verify,
)
from sonder_runtime.adapters.inference.sonder_inference_probe import (
    CapabilityProbeResult,
    SonderInferenceProtocolProbe,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
    RePromptWakeupService,
)
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    PREDICTION_REPROMPT_STATUS_SCHEMA,
    W2_BUNDLE_LINK_SCHEMA,
    build_prediction_reprompt_status,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    NextPromptKvPrefixHook,
    PackScope,
)
from sonder_runtime.application.prediction.next_prompt_service import (
    NextPromptService,
)
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.domain.ctw_next_prompt import WorkflowPredictor
from sonder_runtime.domain.next_prompt import MarkovTransitionModel
from sonder_runtime.domain.routing.backend_conformance import BackendIdentity
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rp_facade

_LEAK_SAMPLES = (
    "https://user:pass@secret.example.com/api/v1",
    "http://10.0.0.99:9000/internal",
    r"C:\Users\alice\private\token.env",
    "/home/alice/secrets/keys.json",
    "Bearer eyJhbGciOiJIUzI1NiJ9.secretvalue123",
    "sk-proj-1234567890abcdef123456",
    "ghp_1234567890abcdef1234567890abcdef",
    "glpat-1234567890abcdef1234",
    "api_key=supersecretvalue999",
)
_HEX64 = hashlib.sha256(b"wave15t-canonical-digest").hexdigest()


class _FakePrepacker:
    def prepack_async(self, *_a: object, **_kw: object) -> None:
        pass

    def invalidate(self, *_a: object, **_kw: object) -> None:
        pass

    def status_snapshot(self) -> dict[str, object]:
        return {"status": "cold", "dirty_blocks": 0, "block_count": 0}


class _FakePressure:
    def sample(self) -> object:
        return None


class _FakeSink:
    def __init__(self) -> None:
        self.revoked: list[tuple[object, ...]] = []

    def try_pin(self, _h: object) -> bool:
        return True

    def revoke(self, *args: object) -> None:
        self.revoked.append(args)


class _MemStore:
    def __init__(self, model: MarkovTransitionModel) -> None:
        self.model = model
        self.save_calls = 0

    def load(self) -> MarkovTransitionModel:
        return self.model

    def save(self, model: MarkovTransitionModel) -> None:
        self.model = model
        self.save_calls += 1


def _assert_no_leaks(text: str) -> None:
    for secret in _LEAK_SAMPLES:
        assert secret not in text, f"leaked {secret!r} in output: {text!r}"
    assert "user:pass@secret.example.com" not in text
    assert "secret.example.com" not in text
    assert "10.0.0.99" not in text
    assert r"C:\Users\alice" not in text
    assert "/home/alice/secrets" not in text
    assert "supersecretvalue999" not in text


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


def test_deliverable_a_scrubbing_and_observatory_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    poison = " | ".join(_LEAK_SAMPLES)
    status_payload: dict[str, object] = {
        "armed": False,
        "paused": True,
        "mode": f"auto {poison}",
        "reprompt_count": 1,
        "max_reprompts": 4,
        "elapsed_seconds": 5,
        "max_wall_seconds": 60,
        "objective": f"Fix failing tests {poison} sha={_HEX64}",
        "halt_reason": f"paused {poison}",
        "planner": {
            "planner_backend": "p4_conformal_ctw",
            "action": "run_tests",
            "frontier": "test",
            "regime": "green",
            "prefetch_hint": poison,
        },
        "details": {
            "wait_reason": f"waiting {poison}",
            "active_watches": 1,
            "auto_watches": 0,
            "pending_wakeups": 0,
            "dag_ready": ["build", poison],
            "dag_ready_count": 2,
            "dag_blocked_count": 0,
        },
        "diagnostics": {
            "schema": doctor_checks.REPROMPT_PREDICTION_DOCTOR_SCHEMA,
            "note": poison,
            "digest": _HEX64,
            "w2_schema": W2_BUNDLE_LINK_SCHEMA,
            "pred_schema": PREDICTION_REPROMPT_STATUS_SCHEMA,
        },
    }

    # JSON branch scrubs every leaf recursively and preserves SHA-256 + schema identifiers.
    rendered_json = rp_facade.render_reprompt_status(status_payload, as_json=True)
    _assert_no_leaks(rendered_json)
    parsed = json.loads(rendered_json)
    assert _HEX64 in parsed["objective"]
    assert parsed["diagnostics"]["digest"] == _HEX64
    assert parsed["diagnostics"]["w2_schema"] == W2_BUNDLE_LINK_SCHEMA
    assert parsed["diagnostics"]["pred_schema"] == PREDICTION_REPROMPT_STATUS_SCHEMA

    # Text branch scrubs raw fields while keeping benign formatting intact.
    rendered_text = rp_facade.render_reprompt_status(status_payload, as_json=False)
    _assert_no_leaks(rendered_text)
    assert "reprompt: paused" in rendered_text
    assert "Fix failing tests" in rendered_text
    assert "halt_reason: paused" in rendered_text
    assert "planner: p4_conformal_ctw" in rendered_text

    # Benign status strings stay exact.
    benign = rp_facade.render_reprompt_status(
        {
            "armed": False,
            "paused": True,
            "mode": "auto",
            "reprompt_count": 0,
            "max_reprompts": 3,
            "elapsed_seconds": 0,
            "max_wall_seconds": 60,
            "objective": "Fix failing tests",
            "halt_reason": "paused",
        },
        as_json=False,
    )
    assert "  objective: Fix failing tests" in benign
    assert "  halt_reason: paused" in benign

    # NaN rejected in JSON mode (allow_nan=False).
    with pytest.raises(ValueError):
        rp_facade.render_reprompt_status({"elapsed_seconds": float("nan")}, as_json=True)

    # render_watch_status JSON branch scrubs secrets/URLs/paths and keeps owner/repo intact.
    watch_json = rp_facade.render_watch_status(
        [
            {
                "watch_id": "w1",
                "kind": "ci",
                "repo": "Krilliac/Sonder-runtime",
                "branch": "main",
                "resume_prompt": poison,
            }
        ],
        as_json=True,
    )
    _assert_no_leaks(watch_json)
    parsed_w = json.loads(watch_json)
    assert parsed_w["watches"][0]["repo"] == "Krilliac/Sonder-runtime"

    # cmd_doctor --prediction --json scrubs BOTH prediction_reprompt and reprompt_prediction_diagnostics.
    clean_pred_report = build_prediction_reprompt_status(authorized_scope_ok=True)
    poisoned_pred_report = {
        **clean_pred_report,
        "headline": f"ok {poison} {_HEX64}",
    }
    poisoned_doc = {
        "schema": doctor_checks.REPROMPT_PREDICTION_DOCTOR_SCHEMA,
        "authorized_scope_ok": True,
        "prediction_reprompt_status": poisoned_pred_report,
        "w2": {"reason": poison},
        "digest": _HEX64,
    }
    fake_cfg = SimpleNamespace(
        as_redacted_dict=lambda: {},
        ollama_base_url="http://127.0.0.1:11434",
        state_dir=str(tmp_path),
    )
    monkeypatch.setattr(runtime_main, "_load_config", lambda _args: fake_cfg)
    monkeypatch.setattr(runtime_main, "_export_runtime_environment", lambda _cfg: None)
    import sonder_doctor as _top_sonder_doctor

    monkeypatch.setattr(
        _top_sonder_doctor,
        "run_doctor",
        lambda *_a, **_kw: {"overall": "ok", "checks": [{"name": "base", "status": "ok", "detail": "ok"}]},
    )
    monkeypatch.setattr(
        _top_sonder_doctor,
        "reprompt_prediction_doctor_summary",
        lambda *_a, **_kw: poisoned_doc,
    )
    monkeypatch.setattr(
        _top_sonder_doctor,
        "build_grant_coverage_summary",
        lambda *_a, **_kw: {"covered": False, "has_grant_registry": False},
    )
    args_json = SimpleNamespace(
        json=True,
        skip_ollama=True,
        skip_inference=True,
        storage_probe=False,
        fix_hints=False,
        acceleration=False,
        prediction=True,
        alert=False,
        recovery=False,
        apply_repair=None,
        refresh_inventory=False,
    )
    rc = runtime_main.cmd_doctor(args_json)
    assert rc == 0
    raw_out = capsys.readouterr().out
    _assert_no_leaks(raw_out)
    payload = json.loads(raw_out)
    assert payload["prediction_reprompt"]["schema"] == PREDICTION_REPROMPT_STATUS_SCHEMA
    assert _HEX64 in payload["prediction_reprompt"]["headline"]
    assert payload["reprompt_prediction_diagnostics"]["digest"] == _HEX64

    # Defense-in-depth AST check in repl.py (/reprompt json wraps diagnostics in scrub_doctor_payload).
    root = Path(__file__).resolve().parent.parent
    repl_src = (root / "sonder_runtime" / "interfaces" / "repl" / "repl.py").read_text(encoding="utf-8")
    assert "scrub_doctor_payload(" in repl_src
    assert "_next_prompt_service(for_write=True).reset_session()" in repl_src

    # Cross-repo Observatory closed-schema parity after scrub_doctor_payload.
    scrubbed_clean_pred = doctor_formatting.scrub_doctor_payload(clean_pred_report)
    scrubbed_clean_acc = doctor_formatting.scrub_doctor_payload(
        build_acceleration_status(sonder_inference={"available": True})
    )
    obs_schema = (
        root.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts"
    )
    node_exe = _find_node_exe()
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})")
    js = (
        "import { parsePredictionRepromptStatus, parseAccelerationStatus } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const p = parsePredictionRepromptStatus({json.dumps(scrubbed_clean_pred)});\n"
        f"const a = parseAccelerationStatus({json.dumps(scrubbed_clean_acc)});\n"
        "if (!p || !a) { console.error({ p: !!p, a: !!a }); process.exit(1); }\n"
        "console.log('TS_PARITY_15T_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15T_OK" in proc.stdout


def test_deliverable_b_si_decode_telemetry_and_closed_schemas() -> None:
    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected cold health probe: {url}")

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18190", model="default"),
        get_transport=_forbid_get,
    )
    # Cold cache: zero network probes and unavailable telemetry.
    cold = gw.decode_telemetry_summary()
    assert cold == {
        "available": False,
        "source": "unavailable",
        "fused_q8_lm_head": None,
        "tree_draft_verify": None,
        "prefix_coalescer": None,
        "cplm_q8_projection_bytes": None,
        "cplm_max_pointer_key_bytes": None,
        "cplm_resident_payload_bytes": None,
        "fused_q4_cpu_moe_swiglu": None,
        "concurrent_spec_cost_gate": None,
        "batch_planner_preemption": None,
        "batch_planner_estimator": None,
        "prefix_checkpoint_malformed": False,
        "moe_routing_truncation": None,
        "model_footprints": [],
    }
    assert probe_hits == []

    # Legacy 3-key fused_q8_lm_head.
    legacy_doc: dict[str, object] = {
        "effective_execution_diagnostics": {
            "fused_q8_lm_head": {"calls": 9, "hits": 7, "fallbacks": 2},
        }
    }
    legacy = gw.decode_telemetry_summary(legacy_doc)
    assert legacy["available"] is True
    assert legacy["source"] == "supplied"
    assert legacy["fused_q8_lm_head"] == {
        "calls": 9,
        "hits": 7,
        "fallbacks": 2,
        "topk_gumbel_calls": 0,
        "topk_gumbel_hits": 0,
        "topk_gumbel_fallbacks": 0,
        "wave15i_calls": 0,
        "wave15i_hits": 0,
        "wave15i_fallbacks": 0,
        "has_per_path_breakdown": False,
    }
    assert legacy["tree_draft_verify"] is None

    # Full Wave-15S 9-key fused_q8_lm_head + enabled + 5-key tree_draft_verify under default backend.
    full_doc: dict[str, object] = {
        "backends": [
            {
                "name": "secondary",
                "default": False,
                "runtime": {
                    "diagnostics": {
                        "fused_q8_lm_head": {"calls": 999, "hits": 1, "fallbacks": 998},
                        "tree_draft_verify": {
                            "calls": 999,
                            "invalid_fallbacks": 999,
                            "accepted_draws": 0,
                            "resampled_draws": 0,
                            "total_attempts": 999,
                        },
                    }
                },
            },
            {
                "name": "primary",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "fused_q8_lm_head": {
                            "enabled": True,
                            "calls": 20,
                            "hits": 17,
                            "fallbacks": 3,
                            "topk_gumbel_calls": 12,
                            "topk_gumbel_hits": 11,
                            "topk_gumbel_fallbacks": 1,
                            "wave15i_calls": 8,
                            "wave15i_hits": 6,
                            "wave15i_fallbacks": 2,
                        },
                        "tree_draft_verify": {
                            "calls": 15,
                            "invalid_fallbacks": 1,
                            "accepted_draws": 30,
                            "resampled_draws": 4,
                            "total_attempts": 34,
                        },
                    }
                },
            },
        ]
    }
    gw._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18190",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document=full_doc,
    )
    cached = gw.decode_telemetry_summary()
    assert cached["available"] is True
    assert cached["source"] == "cached"
    assert cached["fused_q8_lm_head"] == {
        "enabled": True,
        "calls": 20,
        "hits": 17,
        "fallbacks": 3,
        "topk_gumbel_calls": 12,
        "topk_gumbel_hits": 11,
        "topk_gumbel_fallbacks": 1,
        "wave15i_calls": 8,
        "wave15i_hits": 6,
        "wave15i_fallbacks": 2,
        "has_per_path_breakdown": True,
    }
    assert cached["tree_draft_verify"] == {
        "calls": 15,
        "invalid_fallbacks": 1,
        "accepted_draws": 30,
        "resampled_draws": 4,
        "total_attempts": 34,
    }
    assert gw.cached_health() is not None
    assert gw.cached_health().tree_draft_verify is not None  # type: ignore[union-attr]
    assert probe_hits == []

    # Fail-closed on negative/bool/float/NaN/missing counters.
    assert parse_fused_q8_lm_head({"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": 3, "topk_gumbel_calls": -1}}}) is None
    assert parse_fused_q8_lm_head({"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": 3, "hits": True}}}) is None
    assert parse_fused_q8_lm_head({"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": 3.5}}}) is None
    assert parse_fused_q8_lm_head({"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": float("nan")}}}) is None
    assert parse_fused_q8_lm_head({"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": 3, "enabled": "yes"}}}) is None
    partial_q8 = parse_fused_q8_lm_head(
        {"effective_execution_diagnostics": {"fused_q8_lm_head": {"calls": 5, "hits": 4, "fallbacks": 1, "topk_gumbel_calls": 2}}}
    )
    assert partial_q8 is not None and partial_q8.has_per_path_breakdown is False
    assert partial_q8.topk_gumbel_calls == 0

    assert parse_tree_draft_verify({"effective_execution_diagnostics": {"tree_draft_verify": {}}}) is None
    assert parse_tree_draft_verify({"effective_execution_diagnostics": {"tree_draft_verify": {"calls": 1}}}) is None
    assert parse_tree_draft_verify({"effective_execution_diagnostics": {"tree_draft_verify": {"calls": True, "invalid_fallbacks": 0, "accepted_draws": 0, "resampled_draws": 0, "total_attempts": 0}}}) is None
    assert parse_tree_draft_verify({"effective_execution_diagnostics": {"tree_draft_verify": {"calls": 1.0, "invalid_fallbacks": 0, "accepted_draws": 0, "resampled_draws": 0, "total_attempts": 0}}}) is None
    assert parse_tree_draft_verify({"effective_execution_diagnostics": {"tree_draft_verify": {"calls": float("nan"), "invalid_fallbacks": 0, "accepted_draws": 0, "resampled_draws": 0, "total_attempts": 0}}}) is None

    # Precedence: default backend > top-level effective_execution_diagnostics > non-default secondary backend.
    precedence_doc: dict[str, object] = {
        "backends": [
            {
                "name": "secondary",
                "default": False,
                "runtime": {
                    "diagnostics": {
                        "fused_q8_lm_head": {"calls": 999, "hits": 1, "fallbacks": 998},
                        "tree_draft_verify": {
                            "calls": 999,
                            "invalid_fallbacks": 999,
                            "accepted_draws": 0,
                            "resampled_draws": 0,
                            "total_attempts": 999,
                        },
                    }
                },
            }
        ],
        "effective_execution_diagnostics": {
            "fused_q8_lm_head": {"calls": 7, "hits": 6, "fallbacks": 1},
            "tree_draft_verify": {
                "calls": 4,
                "invalid_fallbacks": 0,
                "accepted_draws": 8,
                "resampled_draws": 1,
                "total_attempts": 9,
            },
        },
    }
    prec_q8 = parse_fused_q8_lm_head(precedence_doc)
    prec_tree = parse_tree_draft_verify(precedence_doc)
    assert prec_q8 is not None and prec_q8.attempts == 7
    assert prec_tree is not None and prec_tree.calls == 4

    # Surfaced on outer reprompt_prediction_doctor_summary, NOT inside closed Observatory schemas.
    summary = doctor_checks.reprompt_prediction_doctor_summary(gateway=gw)
    assert summary["si_decode_telemetry"] == cached
    pr_inner = summary["prediction_reprompt_status"]
    assert isinstance(pr_inner, dict)
    assert "si_decode_telemetry" not in pr_inner
    assert "kv_prefix_prewarm" not in pr_inner
    assert set(pr_inner.keys()) <= {
        "schema",
        "headline",
        "authorized_scope_ok",
        "prediction",
        "kv_prefix_hook",
        "reprompt_hooks",
        "w2_bundle",
        "kv_hint_inspect",
        "w2_tier_plan",
    }
    text = doctor_formatting.format_reprompt_prediction_doctor_summary(summary, as_json=False)
    assert "SI Decode: q8=20/17/3 topk=12/11/1 wave15i=8/6/2 tree=15/1/30/4/34" in text
    assert probe_hits == []


def test_deliverable_c_wave16_ast_orphans_and_zero_mmap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)

    # Orphan 1: RePromptWakeupService.kv_prefix_status_summary (authorized vs foreign masking).
    scope_owner = ("local", "proj-15t", "default")
    scope_foreign = ("local", "foreign-15t", "default")
    pack_scope = PackScope("owner", "proj-15t", "s1", "tmpl-v1")
    sink = _FakeSink()
    hook = NextPromptKvPrefixHook(
        pack_scope,
        _FakePrepacker(),  # type: ignore[arg-type]
        _FakePressure(),  # type: ignore[arg-type]
        sink,  # type: ignore[arg-type]
    )
    rp_svc = RePromptWakeupService(journal=None)
    try:
        rp_svc.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=scope_owner)
        doc_ok = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_svc,
            authorized_scope=scope_owner,
        )
        assert doc_ok["authorized_scope_ok"] is True
        kv_ok = doc_ok["kv_prefix_prewarm"]
        assert isinstance(kv_ok, dict) and kv_ok["status"] == "ok"
        assert "KV Prewarm: status=ok" in doctor_formatting.format_reprompt_prediction_doctor_summary(doc_ok)

        doc_bad = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_svc,
            authorized_scope=scope_foreign,
        )
        assert doc_bad["authorized_scope_ok"] is False
        kv_bad = doc_bad["kv_prefix_prewarm"]
        assert kv_bad == {
            "status": "unauthorized_scope",
            "authorized": False,
            "enabled": False,
            "lease_state": "masked",
            "has_gate": False,
            "calibration": None,
        }
        txt_bad = doctor_formatting.format_reprompt_prediction_doctor_summary(doc_bad)
        assert "KV Prewarm: status=unauthorized_scope (masked)" in txt_bad
    finally:
        rp_svc.close()

    # Orphans 2 & 3: NextPromptKvPrefixHook.revoke_now + WorkflowPredictor.reset_session.
    wf = WorkflowPredictor()
    wf._history = (1, 2, 3)
    wf._active_scope = "proj-15t"
    model = MarkovTransitionModel(ctw=wf)
    store = _MemStore(model)
    np_svc = NextPromptService(
        store=store,
        kv_hook=hook,
        kv_scope=pack_scope,
        workflow_predictor=wf,
    )
    np_svc._pending_top1_by_scope["abc"] = ("intent", "test")
    np_svc._planner_context = ()
    reset_res = np_svc.reset_session()
    assert reset_res == {
        "dropped_pending": 1,
        "ctw_reset": True,
        "kv_revoked": True,
    }
    assert wf._history == ()
    assert wf._active_scope == ""
    assert hook.status_summary()["lease_state"] == "revoked"
    assert sink.revoked
    assert store.save_calls == 1

    # Foreign scope fails closed BEFORE mutating CTW history, pending predictions, or store.
    wf._history = (4, 5)
    wf._active_scope = "proj-15t"
    np_svc._pending_top1_by_scope["keep"] = ("intent", "build")
    stale_before = np_svc._stale_revokes
    saves_before = store.save_calls
    wrong_scope = PackScope("other", "proj-other", "s2", "tmpl-v1")
    with pytest.raises(PermissionError):
        np_svc.reset_session(scope=wrong_scope)
    assert wf._history == (4, 5)
    assert wf._active_scope == "proj-15t"
    assert np_svc._pending_top1_by_scope == {"keep": ("intent", "build")}
    assert np_svc._stale_revokes == stale_before
    assert store.save_calls == saves_before

    # TOCTOU regression: collect_prediction_reprompt_status returns ok, then
    # kv_prefix_status_summary flips to unauthorized_scope / PermissionError.
    from sonder_runtime.bootstrap import prediction_reprompt_status as pr_boot

    def _toctou_ok_report(**_kw: object) -> dict[str, object]:
        return build_prediction_reprompt_status(
            authorized_scope_ok=True,
            reprompt_hooks={"status": "ok", "active_watches": 9, "pending_wakeups": 4},
            prediction={"status": "ok", "top1_hits": 7, "top1_misses": 2, "stale_revokes": 1, "p4_armed": True},
        )

    rp_toctou = RePromptWakeupService(journal=None)
    try:
        monkeypatch.setattr(pr_boot, "collect_prediction_reprompt_status", _toctou_ok_report)
        monkeypatch.setattr(
            rp_toctou,
            "kv_prefix_status_summary",
            lambda **_kw: {"status": "unauthorized_scope", "authorized": False},
        )
        doc_flip = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_toctou,
            authorized_scope=scope_owner,
        )
        assert doc_flip["authorized_scope_ok"] is False
        assert doc_flip["reprompt"]["status"] == "unauthorized_scope"  # type: ignore[index]
        assert doc_flip["reprompt"]["active_watches"] == 0  # type: ignore[index]
        assert doc_flip["next_prompt"]["status"] == "unauthorized_scope"  # type: ignore[index]
        assert doc_flip["next_prompt"]["hit_count"] == 0  # type: ignore[index]
        inner_flip = doc_flip["prediction_reprompt_status"]
        assert isinstance(inner_flip, dict) and inner_flip["authorized_scope_ok"] is False
        assert inner_flip["reprompt_hooks"]["status"] == "unauthorized_scope"
        assert inner_flip["reprompt_hooks"]["active_watches"] == 0
        assert inner_flip["prediction"]["status"] == "unauthorized_scope"
        assert inner_flip["prediction"]["top1_hits"] == 0

        def _raise_perm(**_kw: object) -> dict[str, object]:
            raise PermissionError("scope revoked mid-check")

        monkeypatch.setattr(rp_toctou, "kv_prefix_status_summary", _raise_perm)
        doc_perm = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_toctou,
            authorized_scope=scope_owner,
        )
        assert doc_perm["authorized_scope_ok"] is False
        assert doc_perm["reprompt"]["status"] == "unauthorized_scope"  # type: ignore[index]
        assert doc_perm["next_prompt"]["status"] == "unauthorized_scope"  # type: ignore[index]
        inner_perm = doc_perm["prediction_reprompt_status"]
        assert isinstance(inner_perm, dict) and inner_perm["authorized_scope_ok"] is False
    finally:
        rp_toctou.close()
        monkeypatch.undo()

    # Orphan 4: SonderInferenceGateway.probe_active_capabilities -> SonderInferenceProtocolProbe.probe_capabilities.
    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected cold health probe: {url}")

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18290", model="default"),
        get_transport=_forbid_get,
    )
    assert gw.capability_support_summary(allow_probe=False)["cached"] is False
    assert probe_hits == []

    called: dict[str, object] = {}

    def _fake_probe_capabilities(
        _self: SonderInferenceProtocolProbe,
        *,
        timeout_seconds: float = 30.0,
        force: bool = False,
    ) -> dict[str, CapabilityProbeResult]:
        called["timeout_seconds"] = timeout_seconds
        called["force"] = force
        return {
            "embeddings": CapabilityProbeResult("embeddings", True, True, "embeddings_passed", dimensions=384),
        }

    orig_probe = SonderInferenceProtocolProbe.probe_capabilities
    SonderInferenceProtocolProbe.probe_capabilities = _fake_probe_capabilities  # type: ignore[method-assign]
    try:
        fake_id = BackendIdentity(
            backend="sonder_inference",
            model="default",
            model_digest=_HEX64,
            quantization="Q4_K_M",
            backend_version="1.0",
            tokenizer_digest=_HEX64,
            template_digest=_HEX64,
            context_tokens=4096,
            hardware="cpu",
        )
        res = gw.probe_active_capabilities(
            identity_reader=lambda: fake_id,
            timeout_seconds=7.5,
            force=True,
        )
        assert res["embeddings"].supported is True
        assert called == {"timeout_seconds": 7.5, "force": True}
        assert probe_hits == []
    finally:
        SonderInferenceProtocolProbe.probe_capabilities = orig_probe  # type: ignore[method-assign]

    # Direct AST call proof (no getattr indirection) for all 4 Wave-16 orphans.
    root = Path(__file__).resolve().parent.parent

    def _count_direct_calls(rel_path: str, method_name: str) -> int:
        tree = ast.parse((root / rel_path).read_text(encoding="utf-8"))
        return sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method_name
        )

    assert _count_direct_calls("sonder_runtime/bootstrap/doctor_checks.py", "kv_prefix_status_summary") >= 1
    assert _count_direct_calls("sonder_runtime/application/prediction/next_prompt_service.py", "revoke_now") >= 1
    assert _count_direct_calls("sonder_runtime/application/prediction/next_prompt_service.py", "reset_session") >= 1
    assert _count_direct_calls("sonder_runtime/adapters/inference/sonder_inference_gateway.py", "probe_capabilities") >= 1

    # Zero mmap events and runtime/server.py ceiling.
    assert mmap_events == [], f"unexpected mmap audit events: {mmap_events}"
    server_lines = len((root / "runtime" / "server.py").read_bytes().splitlines())
    assert server_lines <= 23_739, f"runtime/server.py exceeded ceiling: {server_lines} > 23739"
