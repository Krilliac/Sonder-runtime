"""Wave-15Q Runtime tests:
- sonder.runtime.prediction_reprompt_status/1 closed schema, scrubbing & RecipeScope masking
- CLI (status/doctor --prediction), REPL (/prediction, /status prediction, /hooks status),
  permission gate coverage, read-only MCP tool prediction_reprompt_status, ObservatoryProducer
- Cross-repo orrery_w2_repack_bundle_link_v1 + .w2.bin companion verifier (zero mmap)
- All 4 Wave-13 Runtime AST orphans wired through real production callers
- runtime/server.py line count <= 23,739
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime import __main__ as cli_main
from sonder_runtime.adapters import command_catalog, mcp_tool_manifest
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.observability.observatory_producer import ObservatoryProducer
from sonder_runtime.application.lifecycle_hooks.reprompt_recipes import RecipeScope
from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
from sonder_runtime.application.observability.prediction_reprompt_status import (
    PREDICTION_REPROMPT_STATUS_SCHEMA,
    build_prediction_reprompt_status,
    format_prediction_reprompt_status,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    NextPromptKvPrefixHook,
    PackScope,
    scope_sha256 as pack_scope_sha256,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.application.prediction.p4_conformal_gate import (
    CalibrationBinding,
    P4ConformalCalibrationGate,
    P4Signal,
)
from sonder_runtime.application.security import race_resistant_paths
from sonder_runtime.bootstrap import (
    acceleration_status,
    build_tools,
    prediction_reprompt_agent_tools,
)
from sonder_runtime.bootstrap.prediction_reprompt_status import (
    collect_prediction_reprompt_status,
)
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.domain.tools.builtin_traits import TriState, builtin_traits


@pytest.fixture(autouse=True)
def _forbid_mmap() -> Any:
    """Assert zero mmap.__new__ calls throughout every Wave-15Q test."""
    events: list[str] = []

    def _hook(event: str, _args: tuple[object, ...]) -> None:
        if event == "mmap.__new__":
            events.append(event)

    sys.addaudithook(_hook)
    yield
    assert events == [], f"unexpected mmap audit events: {events}"


def _canon_w2_meta(
    *,
    fmt: str,
    blocks: int,
    wire_bytes_data: bytes,
    basename: str,
    wire_sha_override: str | None = None,
) -> dict[str, str]:
    groups = blocks * 4 if fmt == "pq2_0" else blocks
    wire_bytes = blocks * (cplm_sidecar.W2_PQ2_BYTES if fmt == "pq2_0" else cplm_sidecar.W2_Q4_BYTES)
    wire_sha = wire_sha_override or hashlib.sha256(wire_bytes_data).hexdigest()
    doc = {
        "schema": cplm_sidecar.W2_REPACK_BUNDLE_LINK_SCHEMA,
        "format": fmt,
        "blocks": blocks,
        "had32_groups": groups,
        "wire_bytes": wire_bytes,
        "wire_sha256": wire_sha,
        "sidecar_basename": basename,
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return {
        cplm_sidecar.W2_REPACK_META_KEY: raw,
        cplm_sidecar.W2_REPACK_SHA_META_KEY: sha,
    }


def _write_cplm_safetensors(path: Path, extra_meta: dict[str, str] | None = None) -> None:
    meta = {
        "orrery_cplm_dim": "8",
        "orrery_cplm_use_induction": "1",
        "orrery_cplm_use_novel_lexical_mem": "0",
    }
    if extra_meta:
        meta.update(extra_meta)
    header = {
        "__metadata__": meta,
        "cplm_head.dummy": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]},
    }
    raw_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(raw_header)) + raw_header + (b"\x00" * 8))


def _assert_closed_schema(payload: dict[str, object]) -> None:
    assert set(payload.keys()) == {
        "schema",
        "headline",
        "authorized_scope_ok",
        "prediction",
        "kv_prefix_hook",
        "reprompt_hooks",
        "w2_bundle",
    }
    assert payload["schema"] == PREDICTION_REPROMPT_STATUS_SCHEMA
    assert type(payload["authorized_scope_ok"]) is bool
    headline = payload["headline"]
    assert isinstance(headline, str) and len(headline) <= 400

    pred = payload["prediction"]
    assert isinstance(pred, dict)
    assert set(pred.keys()) == {
        "status",
        "authorized",
        "p6_passive_enabled",
        "total_observations",
        "top1_hits",
        "top1_misses",
        "stale_revokes",
        "hit_rate",
        "p4_armed",
        "p4_wilson_lcb",
    }
    assert pred["authorized"] is payload["authorized_scope_ok"]
    assert pred["top1_hits"] <= pred["total_observations"]  # type: ignore[operator]
    assert pred["top1_hits"] + pred["top1_misses"] <= pred["total_observations"]  # type: ignore[operator]

    kv = payload["kv_prefix_hook"]
    assert isinstance(kv, dict)
    assert set(kv.keys()) == {
        "status",
        "lease_state",
        "active_generation",
        "revocations_emitted",
        "revocations_http_200",
        "revocations_failed",
        "last_revoke_generation",
        "fdr_upper_bound",
        "scope_sha256_prefix",
    }
    assert kv["revocations_http_200"] <= kv["revocations_emitted"]  # type: ignore[operator]
    assert kv["revocations_http_200"] + kv["revocations_failed"] <= kv["revocations_emitted"]  # type: ignore[operator]
    if kv["revocations_emitted"] == 0:
        assert kv["last_revoke_generation"] == 0
    else:
        assert kv["last_revoke_generation"] >= 1  # type: ignore[operator]
    if not payload["authorized_scope_ok"]:
        assert kv["lease_state"] == "masked"
        assert kv["scope_sha256_prefix"] is None
        assert kv["fdr_upper_bound"] is None
        assert pred["hit_rate"] is None
        assert pred["p4_wilson_lcb"] is None
        assert pred["p4_armed"] is False

    rp = payload["reprompt_hooks"]
    assert isinstance(rp, dict)
    assert set(rp.keys()) == {
        "status",
        "active_watches",
        "pending_wakeups",
        "delivered_wakeups",
        "expired_watches",
        "task_dag_nodes",
        "recipe_count",
        "dispatched_hooks",
    }
    assert 0 <= rp["active_watches"] <= 64  # type: ignore[operator]
    assert 0 <= rp["pending_wakeups"] <= 64  # type: ignore[operator]

    w2 = payload["w2_bundle"]
    if w2 is not None:
        assert isinstance(w2, dict)
        assert set(w2.keys()) == {
            "status",
            "schema",
            "format",
            "blocks",
            "had32_groups",
            "wire_bytes",
            "execution_tier",
        }
        if w2["had32_groups"] < 2048 and w2["execution_tier"] is not None:  # type: ignore[operator]
            assert w2["execution_tier"] == "CPU_CCD1_AVX2"


def _make_fake_gateway(*, emit_count: int = 1, gen: int = 3) -> SonderInferenceGateway:
    calls: list[bytes] = []

    def _transport(_url: str, body: bytes, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes, None]:
        calls.append(body)
        return 200, b"{}", None

    cfg = SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default", allow_remote=True)
    gw = SonderInferenceGateway(config=cfg, raw_post_transport=_transport)
    p_sha = hashlib.sha256(b"principal").hexdigest()
    s_sha = hashlib.sha256(b"scope").hexdigest()
    for idx in range(emit_count):
        assert gw.revoke_kv_prefix_hint(
            principal_sha256=p_sha,
            scope_sha256=s_sha,
            minimum_generation=gen + idx,
        ) is True
    return gw


def _make_store_stub() -> Any:
    from sonder_runtime.domain.next_prompt import MarkovTransitionModel

    state = {"model": MarkovTransitionModel()}

    class _MemStore:
        def load(self) -> MarkovTransitionModel:
            return state["model"]

        def save(self, model: MarkovTransitionModel) -> None:
            state["model"] = model

    return _MemStore()


def test_prediction_reprompt_status_schema_scrubbing_and_conservation() -> None:
    noisy = build_prediction_reprompt_status(
        prediction={
            "status": "ok",
            "p6_passive_enabled": True,
            "total_observations": 10,
            "top1_hits": 8,
            "top1_misses": 2,
            "stale_revokes": 1,
            "p4_armed": True,
            "p4_wilson_lcb": 0.981,
        },
        kv_prefix_hook={
            "status": "ok",
            "lease_state": "pinned",
            "active_generation": 4,
            "revocations_emitted": 2,
            "revocations_http_200": 2,
            "revocations_failed": 0,
            "last_revoke_generation": 4,
            "scope_sha256_prefix": "a1b2c3d4e5f6",
        },
        reprompt_hooks={
            "status": "ok",
            "active_watches": 99,
            "pending_wakeups": 80,
            "delivered_wakeups": 5,
            "expired_watches": 2,
            "task_dag_nodes": 3,
            "recipe_count": 1,
            "dispatched_hooks": 7,
        },
        w2_bundle={
            "status": "verified",
            "schema": "orrery_w2_repack_bundle_link_v1",
            "format": "pq2_0",
            "blocks": 10,
            "had32_groups": 40,
            "wire_bytes": 340,
            "execution_tier": "IGPU_RDNA2_AUX",
        },
        headline=(
            "Leak https://example.invalid/x C:\\secret\\file.txt "
            "/var/private/secret Bearer abcdef123456 sk-abcdefghijklmno "
            "ghp_12345678901234567890\x00\x07"
        ),
    )
    _assert_closed_schema(noisy)
    assert noisy["prediction"]["hit_rate"] == pytest.approx(0.8)  # type: ignore[index]
    lcb = noisy["prediction"]["p4_wilson_lcb"]  # type: ignore[index]
    fdr = noisy["kv_prefix_hook"]["fdr_upper_bound"]  # type: ignore[index]
    assert abs((lcb + fdr) - 1.0) <= 1e-6  # type: ignore[operator]
    assert noisy["reprompt_hooks"]["active_watches"] == 64  # type: ignore[index]
    assert noisy["reprompt_hooks"]["pending_wakeups"] == 64  # type: ignore[index]
    # Verified W2 bundle with <2048 groups claiming IGPU_RDNA2_AUX is downgraded to invalid & clamped to CPU_CCD1_AVX2.
    assert noisy["w2_bundle"]["status"] == "invalid"  # type: ignore[index]
    assert noisy["w2_bundle"]["execution_tier"] == "CPU_CCD1_AVX2"  # type: ignore[index]
    hl = str(noisy["headline"])
    for forbidden in ("example.invalid", "C:\\secret", "/var/private", "abcdef123456", "sk-abc", "ghp_123", "\x00"):
        assert forbidden not in hl

    # All 7 R1 adversarial _scrub_line patterns (matched to Observatory isScrubbedSafeText).
    adv = build_prediction_reprompt_status(
        headline=(
            "Basic dXNlcjpwYXNzMTIzNDU2 "
            "-----BEGIN RSA PRIVATE KEY----- "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456 "
            "xoxb-1234567890 "
            "path:/var/private/secret "
            "https:// "
            "xC:\\ "
            "d:/"
        ),
    )
    adv_hl = str(adv["headline"])
    for forbidden in (
        "dXNlcjpwYXNzMTIzNDU2",
        "PRIVATE KEY",
        "eyJhbGciOiJIUzI1NiJ9",
        "xoxb-1234567890",
        "/var/private/secret",
        "https://",
        "C:\\",
        "d:/",
    ):
        assert forbidden not in adv_hl, f"leaked pattern {forbidden!r} in {adv_hl!r}"

    # Mismatched FDR upper bound is recomputed to conserve |lcb + fdr - 1| <= 1e-6.
    fdr_fix = build_prediction_reprompt_status(
        prediction={"status": "ok", "p4_wilson_lcb": 0.98},
        kv_prefix_hook={"status": "ok", "fdr_upper_bound": 0.5},
    )
    assert abs(
        (fdr_fix["prediction"]["p4_wilson_lcb"] + fdr_fix["kv_prefix_hook"]["fdr_upper_bound"]) - 1.0  # type: ignore[index,operator]
    ) <= 1e-6

    # Inconsistent revoke count without generation >= 1 fails safe to zero.
    bad_rev = build_prediction_reprompt_status(
        kv_prefix_hook={
            "status": "ok",
            "revocations_emitted": 3,
            "revocations_http_200": 3,
            "last_revoke_generation": 0,
        }
    )
    _assert_closed_schema(bad_rev)
    assert bad_rev["kv_prefix_hook"]["revocations_emitted"] == 0  # type: ignore[index]

    rendered = format_prediction_reprompt_status(noisy, as_json=False)
    assert "Prediction: status=ok" in rendered
    assert "KV Prefix Hook:" in rendered
    assert "RePrompt Hooks:" in rendered
    assert "W2 Bundle:" in rendered
    as_json = format_prediction_reprompt_status(noisy, as_json=True)
    assert json.loads(as_json) == noisy


def test_recipescope_fail_closed_masking_and_service_summaries(tmp_path: Path) -> None:
    now_t = [100.0]
    svc = RePromptWakeupService(
        workspace_root=tmp_path,
        clock=lambda: now_t[0],
        monotonic_clock=lambda: now_t[0],
    )
    scope_owner = RecipeScope("owner", "projhash0000000000000001", "goal-a")
    scope_foreign = RecipeScope("attacker", "projhash0000000000000002", "goal-b")
    pack_scope = PackScope("owner", "proj-a", "s1", "tmpl-v1")
    binding = CalibrationBinding(
        scope_sha256=pack_scope_sha256(pack_scope),
        model_id="m1",
        tokenizer_id="t1",
        template_id="tpl1",
        selection_epoch=1,
        policy_epoch=1,
    )
    gate = P4ConformalCalibrationGate(binding, window_size=8, min_support=2, threshold=0.975)
    sig = P4Signal(
        action="test",
        confidence=0.99,
        native_hint="test_impact",
        cold=False,
        proactive_allowed=True,
    )
    for turn in range(1, 3):
        prefix_sha = hashlib.sha256(f"pfx-{turn}".encode("ascii")).hexdigest()
        assert gate.record_prediction(
            turn=turn, revision=turn, prefix_sha256=prefix_sha, prefix_bytes=16, signal=sig, now_ms=turn * 10
        ) is True
        gate.observe_foreground(
            turn=turn, prefix_sha256=prefix_sha, prefix_bytes=16, now_ms=turn * 10 + 5
        )
    class _FakePrepacker:
        def current_prefix(self, _scope: object, _selection: object, _policy: object) -> object | None:
            return None

    class _FakePressure:
        def sample(self) -> object:
            return None

    class _FakeSink:
        def try_pin(self, _hint: object) -> bool:
            return True

        def revoke_generation(self, _principal_sha256: str, _scope_sha256: str, _min_gen: int) -> None:
            pass

    hook = NextPromptKvPrefixHook(
        pack_scope,
        _FakePrepacker(),  # type: ignore[arg-type]
        _FakePressure(),  # type: ignore[arg-type]
        _FakeSink(),  # type: ignore[arg-type]
        gate=gate,
    )
    svc.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=scope_owner)

    # Arm, fire, and ack a timer watch + expire another watch to exercise counters.
    svc.add_timer_watch(5.0, timeout_seconds=30.0, resume_prompt="resume ok", now=100.0)
    now_t[0] = 106.0
    svc.tick(now=106.0)
    head = svc.peek_idle_wakeup()
    assert head is not None
    assert svc.ack_wakeup(head.wakeup_id) is True

    svc.add_timer_watch(50.0, timeout_seconds=60.0, resume_prompt="resume exp", now=106.0)
    now_t[0] = 170.0
    svc.tick(now=170.0)

    rp_sum = svc.reprompt_hooks_status_summary(authorized_scope=scope_owner)
    assert rp_sum["authorized"] is True
    assert rp_sum["delivered_wakeups"] == 1
    assert rp_sum["expired_watches"] == 1
    assert rp_sum["dispatched_hooks"] >= 2

    rp_denied = svc.reprompt_hooks_status_summary(authorized_scope=scope_foreign)
    assert rp_denied["status"] == "unauthorized_scope"
    assert rp_denied["authorized"] is False
    assert rp_denied["delivered_wakeups"] == 0
    assert rp_denied["expired_watches"] == 0
    assert rp_denied["dispatched_hooks"] == 0

    np_svc = NextPromptService(store=_make_store_stub())
    # Before any prediction is issued, hit_rate must be None (never fabricated 0.0).
    assert np_svc.observe_turn(TurnContext(last_prompt="run tests"), "fix failing test") is True
    pre_sum = np_svc.prediction_status_summary(calibration_gate=gate)
    assert pre_sum["total_observations"] == 0
    assert pre_sum["hit_rate"] is None

    # Issue prediction then observe a matching intent (top1_hit) and a mismatching intent (top1_miss).
    preds1 = np_svc.predict(TurnContext(last_prompt="run pytest suite", outcome="error"), top_k=3)
    assert preds1
    matched_prompt = preds1[0].prompt
    assert np_svc.observe_turn(TurnContext(last_prompt="run pytest suite", outcome="error"), matched_prompt) is True
    preds2 = np_svc.predict(TurnContext(last_prompt="run pytest suite", outcome="error"), top_k=3)
    assert preds2
    assert np_svc.observe_turn(TurnContext(last_prompt="run pytest suite", outcome="error"), "unrelated random question about weather") is True
    # Issue one more prediction and explicitly invalidate it (stale_revoke).
    assert np_svc.predict(TurnContext(last_prompt="run pytest suite", outcome="error"), top_k=3)
    assert np_svc.invalidate_pending_prediction(TurnContext(last_prompt="run pytest suite").resolved_scope_id()) is True

    np_sum = np_svc.prediction_status_summary(calibration_gate=gate)
    assert np_sum["top1_hits"] == 1
    assert np_sum["top1_misses"] == 1
    assert np_sum["total_observations"] == 2
    assert np_sum["stale_revokes"] == 1
    assert np_sum["hit_rate"] == pytest.approx(0.5)

    # R2: kind=="action" (EXTENDED_ACTIONS) MUST NOT cross-score against classify_intent when observed_action is None.
    act_ctx = TurnContext(last_prompt="edit file", outcome="ok", scope_id="act-scope")
    p4_sig, _p4_sum = np_svc.capture_p4_signal(act_ctx)
    action_label = p4_sig.action
    wrong_action = "review" if action_label != "review" else "test"
    # Match in EXTENDED_ACTIONS -> top1_hits += 1
    assert np_svc.observe_turn(act_ctx, "apply edit now", observed_action=action_label) is True
    after_hit = np_svc.prediction_status_summary(calibration_gate=gate)
    assert after_hit["top1_hits"] == 2
    assert after_hit["top1_misses"] == 1
    # Mismatch in EXTENDED_ACTIONS -> top1_misses += 1
    np_svc.capture_p4_signal(act_ctx)
    assert np_svc.observe_turn(act_ctx, "apply edit now", observed_action=wrong_action) is True
    after_miss = np_svc.prediction_status_summary(calibration_gate=gate)
    assert after_miss["top1_hits"] == 2
    assert after_miss["top1_misses"] == 2
    # Missing observed_action on pending "implement" action -> stale_revokes += 1, NOT a false miss!
    np_svc._record_pending_top1(act_ctx.resolved_scope_id(), "action", "implement")
    assert np_svc.observe_turn(act_ctx, "edit foo.py please", observed_action=None) is True
    after_unscored = np_svc.prediction_status_summary(calibration_gate=gate)
    assert after_unscored["top1_hits"] == 2
    assert after_unscored["top1_misses"] == 2
    assert after_unscored["stale_revokes"] == 2
    assert after_unscored["total_observations"] == 4
    assert after_unscored["hit_rate"] == pytest.approx(0.5)

    gw = _make_fake_gateway(emit_count=2, gen=5)
    # Also simulate 1 failed revoke on a separate gateway verifying detailed stats vs 2-key stats.
    mixed_calls = [200, 500]

    def _mixed_transport(_url: str, _body: bytes, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes, None]:
        return mixed_calls.pop(0), b"{}", None

    mixed_gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default", allow_remote=True),
        raw_post_transport=_mixed_transport,
    )
    p_sha = hashlib.sha256(b"p").hexdigest()
    s_sha = hashlib.sha256(b"s").hexdigest()
    assert mixed_gw.revoke_kv_prefix_hint(principal_sha256=p_sha, scope_sha256=s_sha, minimum_generation=3) is True
    assert mixed_gw.revoke_kv_prefix_hint(principal_sha256=p_sha, scope_sha256=s_sha, minimum_generation=4) is False
    assert mixed_gw.kv_prefix_revoke_stats() == {"kv_prefix_revocations_emitted": 1, "last_revoke_generation": 3}
    assert mixed_gw.kv_prefix_revoke_detailed_stats() == {
        "revocations_emitted": 2,
        "revocations_http_200": 1,
        "revocations_failed": 1,
        "last_revoke_generation": 4,
    }
    producer = ObservatoryProducer(version="test-15q", instance_hex="0123456789ab")
    sub = producer.subscribe(since_now=False)

    # Authorized collection + live ObservatoryProducer emission.
    report_ok = collect_prediction_reprompt_status(
        reprompt_service=svc,
        authorized_scope=scope_owner,
        next_prompt_service=np_svc,
        calibration_gate=gate,
        gateway=gw,
        observatory_producer=producer,
        session_id="sess-1",
    )
    _assert_closed_schema(report_ok)
    assert report_ok["authorized_scope_ok"] is True
    assert report_ok["prediction"]["total_observations"] == 4  # type: ignore[index]
    assert report_ok["prediction"]["top1_hits"] == 2  # type: ignore[index]
    assert report_ok["prediction"]["top1_misses"] == 2  # type: ignore[index]
    assert report_ok["prediction"]["stale_revokes"] == 2  # type: ignore[index]
    assert report_ok["prediction"]["hit_rate"] == pytest.approx(0.5)  # type: ignore[index]
    assert report_ok["kv_prefix_hook"]["revocations_emitted"] == 2  # type: ignore[index]
    assert report_ok["kv_prefix_hook"]["revocations_http_200"] == 2  # type: ignore[index]
    assert report_ok["kv_prefix_hook"]["last_revoke_generation"] == 6  # type: ignore[index]
    assert isinstance(report_ok["kv_prefix_hook"]["scope_sha256_prefix"], str)  # type: ignore[index]

    # None scope fails closed and masks everything.
    report_none = collect_prediction_reprompt_status(
        reprompt_service=svc,
        authorized_scope=None,
        next_prompt_service=np_svc,
        calibration_gate=gate,
        gateway=gw,
    )
    _assert_closed_schema(report_none)
    assert report_none["authorized_scope_ok"] is False
    assert report_none["prediction"]["status"] == "unauthorized_scope"  # type: ignore[index]
    assert report_none["prediction"]["total_observations"] == 0  # type: ignore[index]
    assert report_none["kv_prefix_hook"]["status"] == "unauthorized_scope"  # type: ignore[index]
    assert report_none["kv_prefix_hook"]["revocations_emitted"] == 0  # type: ignore[index]
    assert report_none["reprompt_hooks"]["status"] == "unauthorized_scope"  # type: ignore[index]
    assert report_none["reprompt_hooks"]["delivered_wakeups"] == 0  # type: ignore[index]

    # Foreign scope fails closed and masks everything.
    report_foreign = collect_prediction_reprompt_status(
        reprompt_service=svc,
        authorized_scope=scope_foreign,
        next_prompt_service=np_svc,
        calibration_gate=gate,
        gateway=gw,
    )
    _assert_closed_schema(report_foreign)
    assert report_foreign["authorized_scope_ok"] is False
    assert report_foreign["kv_prefix_hook"]["lease_state"] == "masked"  # type: ignore[index]

    # ObservatoryProducer rejects malformed payloads.
    assert producer.emit_prediction_reprompt_status({"schema": "wrong/1"}) is False
    assert producer.emit_prediction_reprompt_status({**report_ok, "extra": 1}) is False
    assert producer.emit_prediction_reprompt_status({**report_ok, "authorized_scope_ok": False}) is False
    assert producer.emit_prediction_reprompt_status({**report_ok, "authorized_scope_ok": "yes"}) is False
    assert producer.emit_prediction_reprompt_status({**report_ok, "w2_bundle": {"bad": 1}}) is False

    # Verify emitted event envelope shape.
    try:
        batch = sub.next_batch(0.1)
        assert len(batch.events) == 1
        env = json.loads(batch.events[0].line)
        assert env["event_type"] == "runtime.prediction_reprompt.status"
        assert env["attributes"]["prediction_reprompt_status"] == report_ok
    finally:
        sub.close()


def test_cli_repl_mcp_and_permission_gates(capsys: pytest.CaptureFixture[str]) -> None:
    # CLI status --prediction --json
    ns_status = argparse.Namespace(
        config=None,
        json=True,
        next=False,
        acceleration=False,
        prediction=True,
    )
    assert cli_main.cmd_status(ns_status) == 0
    out_status = json.loads(capsys.readouterr().out)
    assert "prediction_reprompt" in out_status
    _assert_closed_schema(out_status["prediction_reprompt"])

    # CLI status --prediction (plain text)
    ns_status_txt = argparse.Namespace(
        config=None,
        json=False,
        next=False,
        acceleration=False,
        prediction=True,
    )
    assert cli_main.cmd_status(ns_status_txt) == 0
    assert "Prediction:" in capsys.readouterr().out

    # Parser accepts --prediction on both doctor and status.
    parser = cli_main.build_parser()
    assert parser.parse_args(["status", "--prediction"]).prediction is True
    assert parser.parse_args(["doctor", "--prediction"]).prediction is True

    # Permission gate & REPL narrowing.
    from runtime import permission_modes as pm

    assert command_catalog.narrow_branch_tools("/prediction", "", ("x",)) == ("prediction_status",)
    assert command_catalog.narrow_branch_tools("/hooks", "status", ("x",)) == ("hooks_read",)
    assert pm.risk_of("prediction_status") == "safe"
    assert (
        pm.decide("prediction_status", mode="plan", interactive=False, rule_lookup=lambda _t: None).action
        == "allow"
    )
    assert (
        pm.decide("hooks_read", mode="plan", interactive=False, rule_lookup=lambda _t: None).action
        == "allow"
    )

    # MCP tool registration, ToolTraits, catalog, and manifest.
    registered: dict[str, Any] = {}
    recorded: list[tuple[str, bool]] = []

    class _FakeMcp:
        def tool(self) -> Any:
            def _dec(fn: Any) -> Any:
                registered[fn.__name__] = fn
                return fn

            return _dec

    prediction_reprompt_agent_tools.register(
        _FakeMcp(),
        lambda name, _args, *, ok, **_kw: recorded.append((name, ok)),
        gateway=_make_fake_gateway(emit_count=1, gen=2),
    )
    assert "prediction_reprompt_status" in registered
    payload = json.loads(registered["prediction_reprompt_status"]())
    _assert_closed_schema(payload)
    assert payload["kv_prefix_hook"]["revocations_emitted"] == 1
    assert recorded == [("prediction_reprompt_status", True)]

    traits = builtin_traits("prediction_reprompt_status")
    assert traits.read_only is TriState.TRUE
    assert traits.open_world is TriState.FALSE
    assert "prediction_reprompt_status" in command_catalog._READ_ONLY
    assert command_catalog._CATEGORY_BY_TOOL["prediction_reprompt_status"] == "system"
    assert "prediction_reprompt_status" in mcp_tool_manifest.MCP_TOOL_MANIFEST


def test_w2_repack_bundle_link_verifier_and_orphan3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Backward compatible unlinked metadata.
    sidecar = tmp_path / "model.cplm.safetensors"
    _write_cplm_safetensors(sidecar)
    header, err = cplm_sidecar.read_safetensors_header_only(sidecar)
    assert header is not None and err == ""
    errs, summary = cplm_sidecar.validate_cplm_header(header, sidecar_path=sidecar)
    assert errs == []
    assert summary["w2_bundle_status"] == "unlinked"

    # Spy on Wave-13 Orphan #3: build_open_intent must be invoked!
    intent_calls: list[Path] = []
    real_build_open_intent = race_resistant_paths.build_open_intent

    def _spy_build_open_intent(path: Any, roots: Any, operation: Any = "read") -> Any:
        intent_calls.append(Path(path))
        return real_build_open_intent(path, roots, operation=operation)

    monkeypatch.setattr(race_resistant_paths, "build_open_intent", _spy_build_open_intent)

    # Valid pq2_0 (34 B/block, 4 groups/block, < 2048 -> CPU_CCD1_AVX2 even if iGPU available).
    pq2_data = b"\x11" * (10 * cplm_sidecar.W2_PQ2_BYTES)
    pq2_bin = tmp_path / "weights_pq2.w2.bin"
    pq2_bin.write_bytes(pq2_data)
    pq2_meta = _canon_w2_meta(fmt="pq2_0", blocks=10, wire_bytes_data=pq2_data, basename=pq2_bin.name)
    pq2_res = cplm_sidecar.verify_w2_repack_bundle_link(
        pq2_meta,
        sidecar_path=sidecar,
        igpu_available=True,
        training_active=False,
    )
    assert pq2_res["status"] == "verified"
    assert pq2_res["execution_tier"] == "CPU_CCD1_AVX2"
    assert pq2_res["had32_groups"] == 40
    assert pq2_bin in intent_calls

    # Valid q4_0 (18 B/block, 1 group/block, >= 2048 -> IGPU_RDNA2_AUX iff igpu_available and not training_active).
    q4_blocks = 2048
    q4_data = b"\x22" * (q4_blocks * cplm_sidecar.W2_Q4_BYTES)
    q4_bin = tmp_path / "weights_q4.w2.bin"
    q4_bin.write_bytes(q4_data)
    q4_meta = _canon_w2_meta(fmt="q4_0", blocks=q4_blocks, wire_bytes_data=q4_data, basename=q4_bin.name)
    q4_igpu = cplm_sidecar.verify_w2_repack_bundle_link(
        q4_meta, sidecar_path=sidecar, igpu_available=True, training_active=False
    )
    assert q4_igpu["status"] == "verified"
    assert q4_igpu["execution_tier"] == "IGPU_RDNA2_AUX"
    q4_guarded = cplm_sidecar.verify_w2_repack_bundle_link(
        q4_meta, sidecar_path=sidecar, igpu_available=True, training_active=True
    )
    assert q4_guarded["status"] == "verified"
    assert q4_guarded["execution_tier"] == "CPU_CCD1_AVX2"

    # End-to-end validate_cplm_header with valid W2 metadata.
    _write_cplm_safetensors(sidecar, extra_meta=pq2_meta)
    hdr2, err2 = cplm_sidecar.read_safetensors_header_only(sidecar)
    assert hdr2 is not None and err2 == ""
    errs2, sum2 = cplm_sidecar.validate_cplm_header(hdr2, sidecar_path=sidecar)
    assert errs2 == []
    assert sum2["w2_bundle_status"] == "verified"
    assert sum2["w2_bundle_format"] == "pq2_0"

    # Fail-closed: orphan digest.
    assert cplm_sidecar.verify_w2_repack_bundle_link(
        {cplm_sidecar.W2_REPACK_SHA_META_KEY: pq2_meta[cplm_sidecar.W2_REPACK_SHA_META_KEY]}
    )["status"] == "invalid"

    # Fail-closed: duplicate JSON key.
    dup_raw = (
        '{"blocks":10,"blocks":10,"format":"pq2_0","had32_groups":40,'
        '"schema":"orrery_w2_repack_bundle_link_v1","sidecar_basename":"weights_pq2.w2.bin",'
        '"wire_bytes":340,"wire_sha256":"' + ("0" * 64) + '"}'
    )
    assert cplm_sidecar.verify_w2_repack_bundle_link({
        cplm_sidecar.W2_REPACK_META_KEY: dup_raw,
        cplm_sidecar.W2_REPACK_SHA_META_KEY: hashlib.sha256(dup_raw.encode("utf-8")).hexdigest(),
    })["status"] == "invalid"

    # Fail-closed: non-canonical whitespace.
    spaced_raw = pq2_meta[cplm_sidecar.W2_REPACK_META_KEY].replace(",", ", ")
    assert cplm_sidecar.verify_w2_repack_bundle_link({
        cplm_sidecar.W2_REPACK_META_KEY: spaced_raw,
        cplm_sidecar.W2_REPACK_SHA_META_KEY: hashlib.sha256(spaced_raw.encode("utf-8")).hexdigest(),
    })["status"] == "invalid"

    # Fail-closed: tampered .w2.bin byte.
    tampered = tmp_path / "tampered.w2.bin"
    tampered.write_bytes(b"\x99" + pq2_data[1:])
    tamp_meta = _canon_w2_meta(
        fmt="pq2_0",
        blocks=10,
        wire_bytes_data=pq2_data,
        basename=tampered.name,
    )
    assert cplm_sidecar.verify_w2_repack_bundle_link(tamp_meta, sidecar_path=sidecar)["status"] == "invalid"

    # Fail-closed: path traversal in sidecar_basename.
    trav_meta = _canon_w2_meta(fmt="pq2_0", blocks=10, wire_bytes_data=pq2_data, basename="../evil.w2.bin")
    assert cplm_sidecar.verify_w2_repack_bundle_link(trav_meta, sidecar_path=sidecar)["status"] == "invalid"

    # Fail-closed: symlink escape (when OS allows creating symlinks).
    outside = tmp_path.parent / "w2_outside_target.bin"
    outside.write_bytes(pq2_data)
    link_path = tmp_path / "escape.w2.bin"
    try:
        os.symlink(outside, link_path)
    except (OSError, NotImplementedError):
        pass
    else:
        try:
            sym_meta = _canon_w2_meta(fmt="pq2_0", blocks=10, wire_bytes_data=pq2_data, basename=link_path.name)
            assert cplm_sidecar.verify_w2_repack_bundle_link(sym_meta, sidecar_path=sidecar)["status"] == "invalid"
        finally:
            link_path.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)


def test_wave13_orphans_1_2_and_4_production_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Orphan #1: ObservatoryProducer.emit_acceleration_status via collect_acceleration_status.
    producer = ObservatoryProducer(version="test-15q", instance_hex="0123456789ac")
    sub = producer.subscribe(since_now=False)
    try:
        accel_report = acceleration_status.collect_acceleration_status(observatory_producer=producer, session_id="acc-1")
        batch = sub.next_batch(0.1)
        assert len(batch.events) == 1
        env = json.loads(batch.events[0].line)
        assert env["event_type"] == "runtime.acceleration.status"
        assert env["attributes"]["acceleration_status"]["schema"] == accel_report["schema"]
    finally:
        sub.close()

    # Orphan #2: SonderInferenceGateway.kv_prefix_revoke_stats via get_kv_prefix_revoke_stats.
    gw = _make_fake_gateway(emit_count=2, gen=4)
    stats = acceleration_status.get_kv_prefix_revoke_stats(gateway=gw)
    assert stats == {"kv_prefix_revocations_emitted": 2, "last_revoke_generation": 5}

    # Orphan #4: BuildFixGrantRegistry.covers_child_build via check_child_build_plan_coverage & diagnostic.
    calls: list[tuple[str, str, Any]] = []
    registry = build_tools.BuildFixGrantRegistry()

    def _spy_covers(token: str, principal_id: str, build_plan: Any) -> bool:
        calls.append((token, principal_id, build_plan))
        return False

    monkeypatch.setattr(registry, "covers_child_build", _spy_covers)
    plan = SimpleNamespace(
        template_id="cmake",
        build_dir="build",
        target="all",
        config="Release",
        platform="win",
        world="local",
        network="off",
    )
    assert build_tools.check_child_build_plan_coverage(registry, "tok-1", "owner", plan) is False
    diag = registry.child_build_coverage_diagnostic("tok-1", "owner", plan)
    assert diag["covered"] is False
    assert diag["has_token"] is True
    assert diag["template_id"] == "cmake"
    assert len(calls) == 2


def test_runtime_server_py_line_ceiling() -> None:
    server_py = Path(__file__).resolve().parent.parent / "runtime" / "server.py"
    lines = len(server_py.read_bytes().splitlines())
    assert lines <= 23_739, f"runtime/server.py exceeded line ceiling: {lines} > 23739"


def test_r1_doctor_hardlink_ast_orphans_and_cross_repo_ts_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import ast
    import shutil
    import subprocess
    from runtime import sonder_doctor

    # 1. cmd_doctor --prediction --json emits prediction_reprompt payload.
    ns_doc = argparse.Namespace(
        config=None,
        json=True,
        skip_ollama=True,
        skip_inference=True,
        skip_storage_probe=True,
        storage_probe=False,
        fix_hints=False,
        acceleration=False,
        prediction=True,
        alert=False,
        recovery=False,
        apply_repair=None,
        no_redact=False,
    )
    rc = cli_main.cmd_doctor(ns_doc)
    assert rc in (0, 1)
    doc_out = json.loads(capsys.readouterr().out)
    assert "prediction_reprompt" in doc_out
    assert doc_out["build_grant_coverage"] == {"covered": False, "has_grant_registry": False}
    _assert_closed_schema(doc_out["prediction_reprompt"])

    # 2. sonder_doctor.build_grant_coverage_summary exercises check_child_build_plan_coverage.
    grant_sum = sonder_doctor.build_grant_coverage_summary(None, "tok", "owner", None)
    assert grant_sum == {"covered": False, "has_grant_registry": False}

    # 3. Hardlink refusal (st_nlink > 1) on .w2.bin companion.
    sidecar = tmp_path / "hl.cplm.safetensors"
    _write_cplm_safetensors(sidecar)
    pq2_data = b"\x33" * (2 * cplm_sidecar.W2_PQ2_BYTES)
    w2_orig = tmp_path / "orig.w2.bin"
    w2_orig.write_bytes(pq2_data)
    w2_hard = tmp_path / "hard.w2.bin"
    try:
        os.link(w2_orig, w2_hard)
    except OSError:
        pass
    else:
        meta_hl = _canon_w2_meta(fmt="pq2_0", blocks=2, wire_bytes_data=pq2_data, basename=w2_orig.name)
        res_hl = cplm_sidecar.verify_w2_repack_bundle_link(meta_hl, sidecar_path=sidecar)
        assert res_hl["status"] == "invalid"

    # 4. Direct AST ast.Attribute call-site check for Wave-13 orphans #1, #2, #3, #4.
    root = Path(__file__).resolve().parent.parent
    files_to_scan = [
        root / "sonder_runtime" / "bootstrap" / "acceleration_status.py",
        root / "sonder_runtime" / "bootstrap" / "prediction_reprompt_status.py",
        root / "sonder_runtime" / "bootstrap" / "build_tools.py",
        root / "sonder_runtime" / "adapters" / "inference" / "cplm_sidecar.py",
    ]
    attr_counts = {
        "emit_acceleration_status": 0,
        "kv_prefix_revoke_stats": 0,
        "covers_child_build": 0,
    }
    name_counts = {"build_open_intent": 0}
    for fp in files_to_scan:
        tree = ast.parse(fp.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr in attr_counts:
                    attr_counts[node.func.attr] += 1
                if isinstance(node.func, ast.Name) and node.func.id in name_counts:
                    name_counts[node.func.id] += 1
    assert attr_counts["emit_acceleration_status"] >= 1
    assert attr_counts["kv_prefix_revoke_stats"] >= 1
    assert attr_counts["covers_child_build"] >= 2
    assert name_counts["build_open_intent"] >= 1

    # 5. Cross-repo TypeScript parser parity against Observatory diagnosticsSchemas.ts.
    obs_schema = root.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts"
    node_exe = shutil.which("node")
    if obs_schema.is_file() and node_exe:
        adv_report = build_prediction_reprompt_status(
            prediction={
                "status": "ok",
                "p6_passive_enabled": True,
                "total_observations": 2,
                "top1_hits": 1,
                "top1_misses": 1,
                "stale_revokes": 1,
                "hit_rate": 0.5,
                "p4_armed": True,
                "p4_wilson_lcb": 0.98,
            },
            kv_prefix_hook={
                "status": "ok",
                "lease_state": "pinned",
                "active_generation": 2,
                "revocations_emitted": 2,
                "revocations_http_200": 1,
                "revocations_failed": 1,
                "last_revoke_generation": 2,
                "scope_sha256_prefix": "a1b2c3d4e5f6",
            },
            reprompt_hooks={"status": "ok", "active_watches": 1, "pending_wakeups": 0},
            w2_bundle={
                "status": "verified",
                "schema": "orrery_w2_repack_bundle_link_v1",
                "format": "pq2_0",
                "blocks": 4,
                "had32_groups": 16,
                "wire_bytes": 136,
                "execution_tier": "CPU_CCD1_AVX2",
            },
            headline=(
                "Basic dXNlcjpwYXNzMTIzNDU2 "
                "-----BEGIN RSA PRIVATE KEY----- "
                "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456 "
                "xoxb-1234567890 path:/var/private/secret https:// xC:\\ d:/"
            ),
        )
        masked_report = build_prediction_reprompt_status(authorized_scope_ok=False)
        producer = ObservatoryProducer(version="test-15q-ts", instance_hex="abcdef012345")
        sub = producer.subscribe(since_now=False)
        try:
            assert producer.emit_prediction_reprompt_status(adv_report, session_id="ts-1") is True
            batch = sub.next_batch(0.1)
            env_json = batch.events[0].line
        finally:
            sub.close()
        ts_url = obs_schema.as_uri()
        js = (
            f"import {{ parsePredictionRepromptStatus, parsePredictionRepromptEnvelope }} from {json.dumps(ts_url)};\n"
            f"const r1 = parsePredictionRepromptStatus({json.dumps(adv_report)});\n"
            f"const r2 = parsePredictionRepromptStatus({json.dumps(masked_report)});\n"
            f"const r3 = parsePredictionRepromptEnvelope(({env_json}).attributes);\n"
            "if (!r1 || !r2 || !r3) { console.error({ r1: !!r1, r2: !!r2, r3: !!r3 }); process.exit(1); }\n"
            "console.log('TS_PARITY_OK');\n"
        )
        proc = subprocess.run(
            [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
        assert "TS_PARITY_OK" in proc.stdout
