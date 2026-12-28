"""Wave-15R Runtime tests:
- SonderInferenceGateway.inspect_kv_prefix_hint & plan_w2_repack_tier loopback wire transport
  (auth headers, 4,096 B cap, duplicate-key/NaN/non-loopback rejection, offline fallback, caching)
- Backwards-compatible enrichment of prediction_reprompt_status & acceleration_status + scope masking
- Read-only MCP tools inspect_kv_prefix_hint & plan_w2_repack_tier
- Optional .w2.bin.receipt.json canonical cross-verification (tamper/symlink/hardlink/oversized)
- All 4 Wave-14 Runtime AST orphans wired with direct AST calls (no getattr)
- Zero mmap.__new__ audit events & runtime/server.py line count <= 23,739
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sonder_runtime.adapters import command_catalog, mcp_tool_manifest
from sonder_runtime.adapters.accelerators.igpu_aux_scheduler import (
    DEFAULT_W2_CPU_PROFILE,
    W2Format,
)
from sonder_runtime.adapters.external_mcp import ExternalMcpBridge
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    KV_PREFIX_INSPECT_PATH,
    W2_REPACK_PLAN_PATH,
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_recipes import RecipeScope
from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
    format_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
    PREDICTION_REPROMPT_STATUS_SCHEMA,
    W2_REPACK_PLAN_RECEIPT_SCHEMA,
    build_prediction_reprompt_status,
    format_prediction_reprompt_status,
)
from sonder_runtime.bootstrap import (
    acceleration_status,
    prediction_reprompt_agent_tools,
)
from sonder_runtime.bootstrap.prediction_reprompt_status import (
    collect_prediction_reprompt_status,
)
from sonder_runtime.domain.tools.builtin_traits import TriState, builtin_traits

_P_SHA = hashlib.sha256(b"principal-15r").hexdigest()
_S_SHA = hashlib.sha256(b"scope-15r").hexdigest()


@pytest.fixture(autouse=True)
def _forbid_mmap() -> Any:
    """Assert zero mmap.__new__ calls throughout every Wave-15R test."""
    events: list[str] = []

    def _hook(event: str, _args: tuple[object, ...]) -> None:
        if event == "mmap.__new__":
            events.append(event)

    sys.addaudithook(_hook)
    yield
    assert events == [], f"unexpected mmap audit events: {events}"


def _valid_inspect_receipt(*, found: bool = True, **overrides: object) -> dict[str, object]:
    if found:
        doc: dict[str, object] = {
            "ok": True,
            "schema": KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
            "found": True,
            "payload_bytes": 2048,
            "dft_state_blob_bytes": 512,
            "mtp_pending_h_len": 16,
            "token_count": 128,
            "reuse_count": 3,
            "soft_lease_active": True,
            "pin_count": 1,
            "pinned_entries": 2,
        }
    else:
        doc = {
            "ok": True,
            "schema": KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
            "found": False,
            "payload_bytes": 0,
            "dft_state_blob_bytes": 0,
            "mtp_pending_h_len": 0,
            "token_count": 0,
            "reuse_count": 0,
            "soft_lease_active": False,
            "pin_count": 0,
            "pinned_entries": 0,
        }
    doc.update(overrides)
    return doc


def _valid_plan_receipt(**overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "ok": True,
        "schema": W2_REPACK_PLAN_RECEIPT_SCHEMA,
        "format": "pq2_0",
        "blocks": 1024,
        "had32_groups": 4096,
        "execution_tier": "CPU_CCD1_AVX2",
        "meets_2048_floor": True,
        "igpu_isolated_verified": False,
        "training_active": True,
        "estimated_ccd1_us": 620.5,
        "estimated_igpu_us": 0.0,
        "reason": "training_active_guard",
    }
    doc.update(overrides)
    return doc


def _canon_w2_meta(
    *,
    fmt: str,
    blocks: int,
    wire_bytes_data: bytes,
    basename: str,
) -> dict[str, str]:
    groups = blocks * 4 if fmt == "pq2_0" else blocks
    wire_bytes = blocks * (cplm_sidecar.W2_PQ2_BYTES if fmt == "pq2_0" else cplm_sidecar.W2_Q4_BYTES)
    wire_sha = hashlib.sha256(wire_bytes_data).hexdigest()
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


def _make_fixture_receipt(
    *,
    fmt: str,
    blocks: int,
    wire_bytes_data: bytes,
    basename: str,
    input_sha: str | None = None,
    **overrides: object,
) -> dict[str, object]:
    bpb = cplm_sidecar.W2_PQ2_BYTES if fmt == "pq2_0" else cplm_sidecar.W2_Q4_BYTES
    elem_per_block = 128 if fmt == "pq2_0" else 32
    body: dict[str, object] = {
        "schema": "orrery_w2_repack_fixture_v1",
        "mode": "pq2" if fmt == "pq2_0" else "q4",
        "blocks": blocks,
        "elements": blocks * elem_per_block,
        "bytes_per_block": bpb,
        "packed_bytes": len(wire_bytes_data),
        "input_f32_sha256": input_sha or hashlib.sha256(b"input-f32").hexdigest(),
        "packed_sha256": hashlib.sha256(wire_bytes_data).hexdigest(),
        "output_bin_name": basename,
    }
    body.update(overrides)
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    rec_sha = hashlib.sha256(canonical).hexdigest()
    return {**body, "receipt_sha256": rec_sha}


def test_inspect_kv_prefix_hint_transport_validation_and_caching() -> None:
    calls: list[tuple[str, bytes, dict[str, str], float]] = []
    next_resp: list[tuple[int, bytes, dict[str, str] | None]] = []

    def _transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes, dict[str, str] | None]:
        calls.append((url, body, dict(headers), timeout))
        return next_resp.pop(0)

    cfg = SonderInferenceConfig(
        base_url="http://127.0.0.1:18080",
        model="default",
        api_key="tok-explicit-15r",
    )
    gw = SonderInferenceGateway(config=cfg, raw_post_transport=_transport)
    assert gw.last_kv_prefix_inspect_receipt() is None

    # Valid round-trip with optional metadata strings + explicit bearer token.
    good = _valid_inspect_receipt(found=True)
    next_resp.append((200, json.dumps(good).encode("utf-8"), None))
    res = gw.inspect_kv_prefix_hint(
        principal_sha256=_P_SHA,
        scope_sha256=_S_SHA,
        model_id="qwen-test",
        tokenizer="tok-v1",
        chat_template="chatml",
        timeout=99.0,
    )
    assert res is not None
    assert len(res) == 10
    assert "ok" not in res
    assert res["found"] is True
    assert res["token_count"] == 128
    assert calls[-1][0] == f"http://127.0.0.1:18080{KV_PREFIX_INSPECT_PATH}"
    assert calls[-1][2]["Authorization"] == "Bearer tok-explicit-15r"
    assert calls[-1][3] == pytest.approx(2.0)  # clamped to [0.05, 2.0]
    sent = json.loads(calls[-1][1].decode("ascii"))
    assert sent == {
        "schema": "sonder.runtime.kv_prefix_inspect/1",
        "principal_sha256": _P_SHA,
        "scope_sha256": _S_SHA,
        "model_id": "qwen-test",
        "tokenizer": "tok-v1",
        "chat_template": "chatml",
    }
    # Cached copy is defensive (mutating returned dict does not mutate internal state).
    res["token_count"] = 999
    cached = gw.last_kv_prefix_inspect_receipt()
    assert cached is not None and cached["token_count"] == 128

    # Invalid inputs fail closed before any I/O.
    before = len(calls)
    assert gw.inspect_kv_prefix_hint(principal_sha256="BAD", scope_sha256=_S_SHA) is None
    assert gw.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA.upper()) is None
    assert gw.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA, model_id="x" * 129) is None
    assert gw.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA, tokenizer="bad\nval") is None
    assert len(calls) == before

    # si_auth_headers path when api_key is empty (must match configured origin, NOT pass configured_origin).
    cfg_env = SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default", api_key="")
    gw_env = SonderInferenceGateway(
        config=cfg_env,
        env={
            "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:18080",
            "SONDER_INFERENCE_API_KEY": "env-tok-15r",
        },
        raw_post_transport=_transport,
    )
    next_resp.append((200, json.dumps(_valid_inspect_receipt(found=False)).encode("utf-8"), None))
    res_env = gw_env.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA)
    assert res_env is not None and res_env["found"] is False
    assert calls[-1][2].get("Authorization") == "Bearer env-tok-15r"

    # Mismatched origin in env must NOT attach bearer token.
    gw_mismatch = SonderInferenceGateway(
        config=cfg_env,
        env={
            "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:19999",
            "SONDER_INFERENCE_API_KEY": "env-tok-other",
        },
        raw_post_transport=_transport,
    )
    next_resp.append((200, json.dumps(_valid_inspect_receipt(found=False)).encode("utf-8"), None))
    assert gw_mismatch.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA) is not None
    assert "Authorization" not in calls[-1][2]

    # Reject > 4,096 B body, duplicate keys, NaN, cross-field violations, found=False non-zero, HTTP 500.
    bad_bodies = [
        (200, b" " * 4097, None),
        (200, b'{"ok":true,"ok":true}', None),
        (200, json.dumps(_valid_inspect_receipt()).replace("128", "NaN").encode("utf-8"), None),
        (200, json.dumps(_valid_inspect_receipt(dft_state_blob_bytes=8 * 1024 * 1024 + 1, payload_bytes=10 * 1024 * 1024)).encode("utf-8"), None),
        (200, json.dumps(_valid_inspect_receipt(mtp_pending_h_len=65537, payload_bytes=1024 * 1024)).encode("utf-8"), None),
        (200, json.dumps(_valid_inspect_receipt(payload_bytes=512, dft_state_blob_bytes=512, mtp_pending_h_len=1)).encode("utf-8"), None),
        (200, json.dumps(_valid_inspect_receipt(found=False, token_count=1)).encode("utf-8"), None),
        (200, json.dumps(_valid_inspect_receipt(found=False, soft_lease_active=True)).encode("utf-8"), None),
        (200, json.dumps({**_valid_inspect_receipt(), "extra": 1}).encode("utf-8"), None),
        (500, b"{}", None),
    ]
    for resp in bad_bodies:
        next_resp.append(resp)
        assert gw.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA) is None

    # found=False permits global pinned_entries >= 0 while per-entry fields stay 0.
    miss_global_pins = _valid_inspect_receipt(found=False, pinned_entries=3)
    next_resp.append((200, json.dumps(miss_global_pins).encode("utf-8"), None))
    res_miss = gw.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA)
    assert res_miss is not None and res_miss["found"] is False and res_miss["pinned_entries"] == 3

    # Non-loopback endpoint rejected before transport.
    remote_cfg = SonderInferenceConfig(
        base_url="https://remote.example.invalid:18080",
        model="default",
        allow_remote=True,
        api_key="tok",
    )
    gw_remote = SonderInferenceGateway(config=remote_cfg, raw_post_transport=_transport)
    before_remote = len(calls)
    assert gw_remote.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA) is None
    assert len(calls) == before_remote

    # Offline transport exception returns None cleanly.
    def _boom(_u: str, _b: bytes, _h: dict[str, str], _t: float) -> tuple[int, bytes, None]:
        raise ConnectionRefusedError("offline")

    gw_off = SonderInferenceGateway(config=cfg, raw_post_transport=_boom)
    assert gw_off.inspect_kv_prefix_hint(principal_sha256=_P_SHA, scope_sha256=_S_SHA) is None


def test_plan_w2_repack_tier_transport_validation_and_caching() -> None:
    calls: list[tuple[str, bytes]] = []
    next_resp: list[tuple[int, bytes, None]] = []

    def _transport(
        url: str,
        body: bytes,
        _headers: dict[str, str],
        _timeout: float,
    ) -> tuple[int, bytes, None]:
        calls.append((url, body))
        return next_resp.pop(0)

    cfg = SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default")
    gw = SonderInferenceGateway(config=cfg, raw_post_transport=_transport)
    assert gw.last_w2_repack_plan_receipt() is None

    next_resp.append((200, json.dumps(_valid_plan_receipt()).encode("utf-8"), None))
    plan = gw.plan_w2_repack_tier(
        format="pq2_0",
        blocks=1024,
        training_active=True,
        igpu_available=False,
        ccd1_us_per_group=0.155,
    )
    assert plan is not None
    assert len(plan) == 11
    assert "ok" not in plan
    assert plan["execution_tier"] == "CPU_CCD1_AVX2"
    assert calls[-1][0] == f"http://127.0.0.1:18080{W2_REPACK_PLAN_PATH}"
    assert json.loads(calls[-1][1].decode("ascii")) == {
        "schema": "sonder.runtime.w2_repack_plan_request/1",
        "format": "pq2_0",
        "blocks": 1024,
        "training_active": True,
        "igpu_available": False,
        "ccd1_us_per_group": 0.155,
    }
    plan["blocks"] = 0
    cached = gw.last_w2_repack_plan_receipt()
    assert cached is not None and cached["blocks"] == 1024

    # Invalid request arguments fail closed before I/O.
    before = len(calls)
    assert gw.plan_w2_repack_tier(format="q8_0", blocks=1024) is None
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=-1) is None
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=True) is None  # type: ignore[arg-type]
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=16_777_217) is None
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=1024, ccd1_us_per_group=0.0) is None
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=1024, ccd1_us_per_group=float("nan")) is None
    assert gw.plan_w2_repack_tier(format="pq2_0", blocks=1024, ccd1_us_per_group=1001.0) is None
    assert len(calls) == before

    # Fail-closed receipt guards: IGPU tier forbidden when training_active / below floor / unverified.
    bad_receipts = [
        _valid_plan_receipt(training_active=True, meets_2048_floor=True, igpu_isolated_verified=True, execution_tier="IGPU_RDNA2_AUX"),
        _valid_plan_receipt(training_active=False, meets_2048_floor=False, igpu_isolated_verified=True, execution_tier="IGPU_RDNA2_AUX"),
        _valid_plan_receipt(training_active=False, meets_2048_floor=True, igpu_isolated_verified=False, execution_tier="IGPU_RDNA2_AUX"),
        _valid_plan_receipt(reason="BAD-REASON!"),
        _valid_plan_receipt(reason="ghp_1234567890abcdef123456"),
        _valid_plan_receipt(reason="tok_ghp_aaaaaaaaaaaaaaaaaaaa"),
        _valid_plan_receipt(reason="ghp_aaaaaaaaaaaaaaaaaaaa_ok"),
        _valid_plan_receipt(reason="err_github_pat_aaaaaaaaaaaaaaaaaaaa"),
        _valid_plan_receipt(had32_groups=1024),
        _valid_plan_receipt(meets_2048_floor=False),
        _valid_plan_receipt(estimated_ccd1_us=-1.0),
        _valid_plan_receipt(estimated_ccd1_us=None),
        _valid_plan_receipt(estimated_igpu_us=None),
    ]
    for rec in bad_receipts:
        next_resp.append((200, json.dumps(rec).encode("utf-8"), None))
        assert gw.plan_w2_repack_tier(format="pq2_0", blocks=1024) is None

    # Valid IGPU_RDNA2_AUX when not training, meets floor, and isolated verified.
    igpu_rec = _valid_plan_receipt(
        training_active=False,
        meets_2048_floor=True,
        igpu_isolated_verified=True,
        execution_tier="IGPU_RDNA2_AUX",
        estimated_igpu_us=220.0,
        reason="igpu_verified_above_floor",
    )
    next_resp.append((200, json.dumps(igpu_rec).encode("utf-8"), None))
    igpu_plan = gw.plan_w2_repack_tier(format="pq2_0", blocks=1024, training_active=False, igpu_available=True)
    assert igpu_plan is not None and igpu_plan["execution_tier"] == "IGPU_RDNA2_AUX"


def test_status_enrichment_scope_masking_and_mcp_tools(tmp_path: Path) -> None:
    insp = {k: v for k, v in _valid_inspect_receipt().items() if k != "ok"}
    plan = {k: v for k, v in _valid_plan_receipt().items() if k != "ok"}

    # Backwards-compatible 7-key output when optional enrichments are absent.
    base = build_prediction_reprompt_status()
    assert base["schema"] == PREDICTION_REPROMPT_STATUS_SCHEMA
    assert len(base) == 7

    # Enriched authorized output includes 10-key kv_hint_inspect & 11-key w2_tier_plan.
    enriched = build_prediction_reprompt_status(
        authorized_scope_ok=True,
        kv_hint_inspect=insp,
        w2_tier_plan=plan,
    )
    assert enriched["kv_hint_inspect"] == insp
    assert enriched["w2_tier_plan"] == plan
    rendered = format_prediction_reprompt_status(enriched)
    assert "KV Hint Inspect: found=True" in rendered
    assert "W2 Tier Plan: format=pq2_0" in rendered

    # Scope masking: unauthorized_scope NEVER attaches kv_hint_inspect.
    masked = build_prediction_reprompt_status(
        authorized_scope_ok=False,
        kv_hint_inspect=insp,
        w2_tier_plan=plan,
    )
    assert "kv_hint_inspect" not in masked
    assert masked["w2_tier_plan"] == plan
    assert "KV Hint Inspect:" not in format_prediction_reprompt_status(masked)

    # acceleration_status enrichment + scope masking.
    acc_ok = build_acceleration_status(
        prewarm={"status": "ok", "authorized": True, "enabled": False},
        sonder_inference={"available": True, "kv_hint_inspect": insp, "w2_tier_plan": plan},
    )
    si_ok = acc_ok["sonder_inference"]
    assert isinstance(si_ok, dict)
    assert si_ok["kv_hint_inspect"] == insp
    assert si_ok["w2_tier_plan"] == plan
    acc_txt = format_acceleration_status(acc_ok)
    assert "SI kv_hint_inspect: found=True" in acc_txt
    assert "SI w2_tier_plan: format=pq2_0" in acc_txt

    acc_masked = build_acceleration_status(
        prewarm={"status": "unauthorized_scope", "authorized": False},
        sonder_inference={"available": True, "kv_hint_inspect": insp, "w2_tier_plan": plan},
    )
    si_masked = acc_masked["sonder_inference"]
    assert isinstance(si_masked, dict)
    assert "kv_hint_inspect" not in si_masked
    assert si_masked["w2_tier_plan"] == plan

    # collect_prediction_reprompt_status: probe_si_live=True vs non-probing cached read + scope masking.
    call_log: list[str] = []

    def _transport(url: str, _body: bytes, _h: dict[str, str], _t: float) -> tuple[int, bytes, None]:
        call_log.append(url)
        if url.endswith(KV_PREFIX_INSPECT_PATH):
            return 200, json.dumps(_valid_inspect_receipt()).encode("utf-8"), None
        if url.endswith(W2_REPACK_PLAN_PATH):
            return 200, json.dumps(_valid_plan_receipt()).encode("utf-8"), None
        return 404, b"{}", None

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"),
        raw_post_transport=_transport,
    )
    live = collect_prediction_reprompt_status(
        gateway=gw,
        probe_si_live=True,
        principal_sha256=_P_SHA,
        scope_sha256=_S_SHA,
        w2_format="pq2_0",
        w2_blocks=1024,
    )
    assert len(call_log) == 2
    assert live["kv_hint_inspect"] == insp
    assert live["w2_tier_plan"] == plan

    # Non-probing call reuses cached receipts without hitting transport.
    cached_col = collect_prediction_reprompt_status(gateway=gw, probe_si_live=False)
    assert len(call_log) == 2
    assert cached_col["kv_hint_inspect"] == insp
    assert cached_col["w2_tier_plan"] == plan

    # Unauthorized reprompt scope masks kv_hint_inspect even with cached receipt present.
    svc = RePromptWakeupService(workspace_root=tmp_path)
    _ = RecipeScope("owner", "projhash0000000000000001", "goal-a")
    denied_col = collect_prediction_reprompt_status(reprompt_service=svc, authorized_scope=None, gateway=gw)
    assert denied_col["authorized_scope_ok"] is False
    assert "kv_hint_inspect" not in denied_col

    # Read-only MCP tool registration + traits + manifest + catalog.
    registered: dict[str, Any] = {}

    class _FakeMcp:
        def tool(self) -> Any:
            def _dec(fn: Any) -> Any:
                registered[fn.__name__] = fn
                return fn

            return _dec

    prediction_reprompt_agent_tools.register(_FakeMcp(), None, gateway=gw)
    for name in ("inspect_kv_prefix_hint", "plan_w2_repack_tier"):
        assert name in registered
        traits = builtin_traits(name)
        assert traits.read_only is TriState.TRUE
        assert traits.open_world is TriState.FALSE
        assert name in command_catalog._READ_ONLY
        assert command_catalog._CATEGORY_BY_TOOL[name] == "system"
        assert name in mcp_tool_manifest.MCP_TOOL_MANIFEST

    out_insp = json.loads(registered["inspect_kv_prefix_hint"](_P_SHA, _S_SHA))
    assert out_insp == {"ok": True, "receipt": insp}
    out_plan = json.loads(registered["plan_w2_repack_tier"]("pq2_0", 1024))
    assert out_plan == {"ok": True, "receipt": plan}


def test_w2_fixture_receipt_cross_verification(tmp_path: Path) -> None:
    sidecar = tmp_path / "model.cplm.safetensors"
    pq2_data = b"\x55" * (16 * cplm_sidecar.W2_PQ2_BYTES)
    w2_bin = tmp_path / "weights.w2.bin"
    w2_bin.write_bytes(pq2_data)
    meta = _canon_w2_meta(fmt="pq2_0", blocks=16, wire_bytes_data=pq2_data, basename=w2_bin.name)

    # Optional: absent .receipt.json succeeds cleanly.
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "verified"

    rec_path = tmp_path / "weights.w2.bin.receipt.json"
    good_rec = _make_fixture_receipt(fmt="pq2_0", blocks=16, wire_bytes_data=pq2_data, basename=w2_bin.name)
    rec_path.write_text(json.dumps(good_rec), encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "verified"

    # Tampered receipt_sha256 -> invalid.
    bad_sha = {**good_rec, "receipt_sha256": "0" * 64}
    rec_path.write_text(json.dumps(bad_sha), encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"

    # Tampered elements (re-signed canonically so mismatch check itself fires).
    bad_elem = _make_fixture_receipt(
        fmt="pq2_0", blocks=16, wire_bytes_data=pq2_data, basename=w2_bin.name, elements=1
    )
    rec_path.write_text(json.dumps(bad_elem), encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"

    # Extra key / duplicate key / NaN / oversized -> invalid.
    rec_path.write_text(json.dumps({**good_rec, "extra": 1}), encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"
    rec_path.write_text('{"schema":"orrery_w2_repack_fixture_v1","schema":"orrery_w2_repack_fixture_v1"}', encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"
    rec_path.write_text(json.dumps(good_rec).replace("16", "NaN", 1), encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"
    rec_path.write_text(" " * 65537, encoding="utf-8")
    assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"

    # Hardlink refusal (st_nlink != 1).
    rec_path.write_text(json.dumps(good_rec), encoding="utf-8")
    rec_hard = tmp_path / "hardlink.receipt.json"
    try:
        os.link(rec_path, rec_hard)
    except OSError:
        pass
    else:
        try:
            assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"
        finally:
            rec_hard.unlink(missing_ok=True)

    # Symlink escape refusal (when OS permits symlinks).
    outside = tmp_path.parent / "outside_w2_15r.receipt.json"
    outside.write_text(json.dumps(good_rec), encoding="utf-8")
    rec_path.unlink()
    try:
        os.symlink(outside, rec_path)
    except (OSError, NotImplementedError):
        outside.unlink(missing_ok=True)
    else:
        try:
            assert cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sidecar)["status"] == "invalid"
        finally:
            rec_path.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)


def test_wave14_ast_orphans_wired_directly() -> None:
    # 1. W2CpuProfile.from_measurement via default_w2_scheduler_snapshot
    custom_measurement: dict[str, object] = {
        "domain": "DOMAIN_CCD1_BACKGROUND",
        "workers": 2,
        "timing": "sum_native_active_interval_union_us",
        "samples": [
            {"format": "PQ2_0", "measured_blocks": 512, "median_us": 200.0, "us_per_had32_group": 200.0 / 512},
            {"format": "PQ2_0", "measured_blocks": 32768, "median_us": 12800.0, "us_per_had32_group": 12800.0 / 32768},
            {"format": "Q4_0", "measured_blocks": 512, "median_us": 300.0, "us_per_had32_group": 300.0 / 512},
            {"format": "Q4_0", "measured_blocks": 32768, "median_us": 19200.0, "us_per_had32_group": 19200.0 / 32768},
        ],
    }
    snap_custom = acceleration_status.default_w2_scheduler_snapshot(cpu_measurement=custom_measurement)
    pq2_entry = snap_custom["w2_crossover_2048_pq2"]
    assert isinstance(pq2_entry, dict)
    assert pq2_entry["cpu_us"] == 800
    snap_fallback = acceleration_status.default_w2_scheduler_snapshot(cpu_measurement={"domain": "WRONG"})
    default_pq2 = DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.PQ2_0, 2048)
    assert isinstance(snap_fallback["w2_crossover_2048_pq2"], dict)
    assert snap_fallback["w2_crossover_2048_pq2"]["cpu_us"] == default_pq2

    # 2 & 3. SonderInferenceGateway.supports_rerank & supports_fim via capability_support_summary
    gw = SonderInferenceGateway(config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"))
    assert gw.capability_support_summary(allow_probe=False) == {
        "rerank": None,
        "fim": None,
        "structured_output": None,
        "logprobs": None,
        "embeddings": None,
        "cached": False,
        "stale": False,
    }
    gw._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18080",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["rerank", "fim"]},
    )
    cap_sum = acceleration_status.get_gateway_capability_support(gateway=gw)
    assert cap_sum == {
        "rerank": True,
        "fim": True,
        "structured_output": False,
        "logprobs": False,
        "embeddings": False,
        "cached": True,
        "stale": False,
    }
    acc = acceleration_status.collect_acceleration_status(gateway=gw)
    si_acc = acc["sonder_inference"]
    assert isinstance(si_acc, dict)
    assert "capability_support" not in si_acc
    pool_caps = acc["pool_capabilities"]
    assert isinstance(pool_caps, list)
    assert any("si_capabilities: rerank=True fim=True stale=False" in str(line) for line in pool_caps)

    # Non-None pool alongside gateway must preserve si_capabilities line (no clobber).
    from sonder_runtime.adapters.inference import pool_model_catalog

    fake_pool = object()
    real_cached_lines = pool_model_catalog.cached_model_capability_lines
    try:
        pool_model_catalog.cached_model_capability_lines = lambda _p: ["pool_model: ok"]  # type: ignore[assignment]
        acc_with_pool = acceleration_status.collect_acceleration_status(gateway=gw, pool=fake_pool)
    finally:
        pool_model_catalog.cached_model_capability_lines = real_cached_lines  # type: ignore[assignment]
    combined_lines = acc_with_pool["pool_capabilities"]
    assert isinstance(combined_lines, list)
    assert any("si_capabilities: rerank=True fim=True stale=False" in str(line) for line in combined_lines)
    assert any("pool_model: ok" in str(line) for line in combined_lines)

    # Mismatched base_url fails closed (allow_probe=False and allow_probe=True).
    gw._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:19999",
        detail="wrong-origin",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic() - 999.0,
        document={"status": "ready", "capabilities": ["rerank", "fim"]},
    )
    assert gw.capability_support_summary(allow_probe=False) == {
        "rerank": None,
        "fim": None,
        "structured_output": None,
        "logprobs": None,
        "embeddings": None,
        "cached": False,
        "stale": True,
    }
    gw_off_probe = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"),
        raw_post_transport=lambda _u, _b, _h, _t: (_ for _ in ()).throw(ConnectionRefusedError("offline")),
    )
    assert gw_off_probe.capability_support_summary(allow_probe=True) == {
        "rerank": None,
        "fim": None,
        "structured_output": None,
        "logprobs": None,
        "embeddings": None,
        "cached": False,
        "stale": True,
    }

    # R3 IMPORTANT: allow_probe=False with configured workers and fresh primary lacking
    # rerank/fim MUST NOT trigger any primary or worker HTTP health probe.
    from sonder_runtime.adapters.inference.sonder_inference_gateway import PrivateWorkerSpec

    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected health probe: {url}")

    worker_spec = PrivateWorkerSpec(
        url="http://127.0.0.1:18081",
        ca_bundle="",
        token_env="SONDER_W1_TOK_15R",
    )
    gw_multi = SonderInferenceGateway(
        config=SonderInferenceConfig(
            base_url="http://127.0.0.1:18080",
            model="default",
            workers=(worker_spec,),
        ),
        env={"SONDER_W1_TOK_15R": "t" * 40},
        get_transport=_forbid_get,
    )
    gw_multi._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18080",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["chat"]},
    )
    assert gw_multi.capability_support_summary(allow_probe=False) == {
        "rerank": False,
        "fim": False,
        "structured_output": False,
        "logprobs": False,
        "embeddings": False,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # Populate _workers so the multi-worker loop executes >0 iterations:
    # (a) fresh ready worker advertising rerank/fim succeeds with zero HTTP probes.
    worker_gw_ok = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url=worker_spec.url, model="default"),
        get_transport=_forbid_get,
    )
    worker_gw_ok._health_cache = HealthSnapshot(
        state="ready",
        base_url=worker_spec.url,
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["rerank", "fim"]},
    )
    gw_multi._workers[worker_spec.url] = ((), worker_gw_ok)
    assert gw_multi.capability_support_summary(allow_probe=False) == {
        "rerank": True,
        "fim": True,
        "structured_output": False,
        "logprobs": False,
        "embeddings": False,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # (b) worker with unset/short token_env is skipped without raising Forbidden.
    bad_tok_spec = PrivateWorkerSpec(
        url="http://127.0.0.1:18082",
        ca_bundle="",
        token_env="SONDER_MISSING_WORKER_TOK_15R",
    )
    gw_bad_tok = SonderInferenceGateway(
        config=SonderInferenceConfig(
            base_url="http://127.0.0.1:18080",
            model="default",
            workers=(bad_tok_spec,),
        ),
        env={},
        get_transport=_forbid_get,
    )
    gw_bad_tok._health_cache = gw_multi._health_cache
    gw_bad_tok._workers[bad_tok_spec.url] = ((), worker_gw_ok)
    assert gw_bad_tok.capability_support_summary(allow_probe=False) == {
        "rerank": False,
        "fim": False,
        "structured_output": False,
        "logprobs": False,
        "embeddings": False,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # (c) worker omitting "models" does NOT match non-default model="custom-m".
    assert gw_multi.capability_support_summary(model="custom-m", allow_probe=False) == {
        "rerank": False,
        "fim": False,
        "structured_output": False,
        "logprobs": False,
        "embeddings": False,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # 4. ExternalMcpBridge.tool_annotation_traits via on_tools_list_discovered & inspect_external_mcp_manifests
    from sonder_runtime.adapters.external_mcp import inspect_external_mcp_manifests

    bridge = ExternalMcpBridge.from_mapping({
        "servers": [
            {
                "name": "local-docs",
                "endpoint": "http://127.0.0.1:9001/mcp",
                "tools": [{"name": "read_doc", "read_only": True, "capabilities": ["read"]}],
            }
        ]
    })
    assert bridge.on_tools_list_discovered("local-docs", {"tools": [{"name": "read_doc", "annotations": {"readOnlyHint": True}}]}) == 1
    summary = bridge.tool_annotation_summary("local-docs")
    assert "read_doc" in summary
    assert summary["read_doc"].read_only is TriState.TRUE
    insp_report = inspect_external_mcp_manifests(
        [{
            "name": "local-docs",
            "endpoint": "http://127.0.0.1:9001/mcp",
            "enabled": True,
            "approved": True,
            "tools": [{"name": "read_doc", "read_only": True, "capabilities": ["read"]}],
        }],
        opt_in=True,
        discovery_responses={"local-docs": {"tools": [{"name": "read_doc", "annotations": {"readOnlyHint": True}}]}},
    )
    assert insp_report["annotated_count"] == 1

    # Direct AST call-site proof (NO getattr).
    root = Path(__file__).resolve().parent.parent
    checks = [
        (root / "sonder_runtime" / "bootstrap" / "acceleration_status.py", "from_measurement"),
        (root / "sonder_runtime" / "adapters" / "inference" / "sonder_inference_gateway.py", "supports_rerank"),
        (root / "sonder_runtime" / "adapters" / "inference" / "sonder_inference_gateway.py", "supports_fim"),
        (root / "sonder_runtime" / "adapters" / "external_mcp.py", "tool_annotation_traits"),
    ]
    for path, attr in checks:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits = sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == attr
        )
        assert hits >= 1, f"expected direct AST call to .{attr}() in {path}"


def test_runtime_server_py_line_count_preserved() -> None:
    server_py = Path(__file__).resolve().parent.parent / "runtime" / "server.py"
    lines = len(server_py.read_bytes().splitlines())
    assert lines <= 23_739, f"runtime/server.py exceeded line ceiling: {lines} > 23739"


def test_r1_observatory_producer_scope_guards_and_cross_repo_ts_parity() -> None:
    import shutil
    import subprocess
    from sonder_runtime.adapters.observability.observatory_producer import ObservatoryProducer
    from sonder_runtime.bootstrap import agent_help_tools

    # 1. Auto-discovery registers inspect_kv_prefix_hint & plan_w2_repack_tier in composed tool graph.
    registrars = dict(agent_help_tools.discover_agent_tool_registrars())
    assert "prediction_reprompt_agent_tools" in registrars
    registered: dict[str, Any] = {}

    class _FakeMcp:
        def tool(self) -> Any:
            def _dec(fn: Any) -> Any:
                registered[fn.__name__] = fn
                return fn

            return _dec

    agent_help_tools.register_agent_tools(
        _FakeMcp(),
        None,
        lambda: None,
        registrars=[("prediction_reprompt_agent_tools", registrars["prediction_reprompt_agent_tools"])],
    )
    assert "inspect_kv_prefix_hint" in registered
    assert "plan_w2_repack_tier" in registered

    # 2. bootstrap/acceleration_status handles PermissionError/ValueError & unauthorized_scope before live probing.
    probed: list[str] = []

    def _spy_transport(url: str, _b: bytes, _h: dict[str, str], _t: float) -> tuple[int, bytes, None]:
        probed.append(url)
        return 200, json.dumps(_valid_inspect_receipt() if url.endswith(KV_PREFIX_INSPECT_PATH) else _valid_plan_receipt()).encode("utf-8"), None

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"),
        raw_post_transport=_spy_transport,
    )

    class _RaisingReprompt:
        def kv_prefix_status_summary(self, *, authorized_scope: object) -> dict[str, object]:
            raise PermissionError("foreign scope")

    class _StatusDeniedReprompt:
        def kv_prefix_status_summary(self, *, authorized_scope: object) -> dict[str, object]:
            return {"status": "unauthorized_scope"}

    acc_exc = acceleration_status.collect_acceleration_status(
        reprompt_service=_RaisingReprompt(),
        authorized_scope=object(),
        gateway=gw,
        probe_si_live=True,
        principal_sha256=_P_SHA,
        scope_sha256=_S_SHA,
    )
    assert acc_exc["authorized_scope_ok"] is False
    assert not any(u.endswith(KV_PREFIX_INSPECT_PATH) for u in probed)
    assert isinstance(acc_exc["sonder_inference"], dict)
    assert "kv_hint_inspect" not in acc_exc["sonder_inference"]

    probed.clear()
    acc_stat = acceleration_status.collect_acceleration_status(
        reprompt_service=_StatusDeniedReprompt(),
        authorized_scope=object(),
        gateway=gw,
        probe_si_live=True,
        principal_sha256=_P_SHA,
        scope_sha256=_S_SHA,
    )
    assert acc_stat["authorized_scope_ok"] is False
    assert not any(u.endswith(KV_PREFIX_INSPECT_PATH) for u in probed)
    assert isinstance(acc_stat["sonder_inference"], dict)
    assert "kv_hint_inspect" not in acc_stat["sonder_inference"]

    # 3. ObservatoryProducer accepts enriched Wave-15R payloads and rejects unauthorized/invalid ones.
    insp = {k: v for k, v in _valid_inspect_receipt().items() if k != "ok"}
    plan = {k: v for k, v in _valid_plan_receipt().items() if k != "ok"}
    pr_7 = build_prediction_reprompt_status(authorized_scope_ok=True)
    pr_9 = build_prediction_reprompt_status(authorized_scope_ok=True, kv_hint_inspect=insp, w2_tier_plan=plan)
    pr_masked = build_prediction_reprompt_status(authorized_scope_ok=False, kv_hint_inspect=insp, w2_tier_plan=plan)
    acc_enr = build_acceleration_status(
        prewarm={"status": "ok", "authorized": True, "enabled": False},
        sonder_inference={"available": True, "kv_hint_inspect": insp, "w2_tier_plan": plan},
        pool_capability_lines=("si_capabilities: rerank=True fim=True stale=False",),
    )
    acc_masked = build_acceleration_status(
        prewarm={"status": "unauthorized_scope", "authorized": False},
        sonder_inference={"available": True, "kv_hint_inspect": insp, "w2_tier_plan": plan},
    )

    producer = ObservatoryProducer(version="test-15r-ts", instance_hex="0123456789ef")
    sub = producer.subscribe(since_now=False)
    try:
        assert producer.emit_prediction_reprompt_status(pr_7, session_id="s7") is True
        assert producer.emit_prediction_reprompt_status(pr_9, session_id="s9") is True
        assert producer.emit_prediction_reprompt_status(pr_masked, session_id="sm") is True
        assert producer.emit_prediction_reprompt_status({**pr_masked, "kv_hint_inspect": insp}) is False
        assert producer.emit_prediction_reprompt_status({**pr_9, "w2_tier_plan": {**plan, "estimated_igpu_us": None}}) is False
        assert producer.emit_prediction_reprompt_status({**pr_9, "w2_tier_plan": {**plan, "meets_2048_floor": False}}) is False
        for bad_reason in (
            "tok_ghp_aaaaaaaaaaaaaaaaaaaa",
            "ghp_aaaaaaaaaaaaaaaaaaaa_ok",
            "err_github_pat_aaaaaaaaaaaaaaaaaaaa",
        ):
            assert producer.emit_prediction_reprompt_status({**pr_9, "w2_tier_plan": {**plan, "reason": bad_reason}}) is False
            assert producer.emit_acceleration_status({**acc_enr, "sonder_inference": {**acc_enr["sonder_inference"], "w2_tier_plan": {**plan, "reason": bad_reason}}}) is False  # type: ignore[dict-item]

        assert producer.emit_acceleration_status(acc_enr, session_id="a1") is True
        assert producer.emit_acceleration_status(acc_masked, session_id="a2") is True
        assert producer.emit_acceleration_status({**acc_masked, "sonder_inference": {**acc_masked["sonder_inference"], "kv_hint_inspect": insp}}) is False  # type: ignore[dict-item]
        assert producer.emit_acceleration_status({**acc_enr, "sonder_inference": {**acc_enr["sonder_inference"], "capability_support": {"cached": True}}}) is False  # type: ignore[dict-item]
        assert producer.emit_acceleration_status({**acc_enr, "sonder_inference": {**acc_enr["sonder_inference"], "w2_tier_plan": {**plan, "estimated_ccd1_us": None}}}) is False  # type: ignore[dict-item]
        assert producer.emit_acceleration_status({**acc_enr, "prewarm": {**acc_enr["prewarm"], "status": "unauthorized_scope", "authorized": True}}) is False  # type: ignore[dict-item]
        assert producer.emit_acceleration_status({**acc_enr, "prewarm": {**acc_enr["prewarm"], "status": "unauthorized_scope", "authorized": None}}) is False  # type: ignore[dict-item]

        batch = sub.next_batch(0.1)
        assert len(batch.events) == 5
        pr9_env = json.loads(batch.events[1].line)
        acc_env = json.loads(batch.events[3].line)
    finally:
        sub.close()

    # 4. Live cross-repo Node TypeScript parity against Observatory diagnosticsSchemas.ts.
    obs_schema = Path(__file__).resolve().parent.parent.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts"
    node_exe = shutil.which("node")
    if node_exe is None:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if pkg_root.is_dir():
                matches = sorted(pkg_root.glob("OpenJS.NodeJS*/node-*/node.exe"))
                if matches:
                    node_exe = str(matches[-1])
    if node_exe is None:
        pf = os.environ.get("ProgramFiles", "")
        if pf:
            cand = Path(pf) / "nodejs" / "node.exe"
            if cand.is_file():
                node_exe = str(cand)
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})")
    ts_url = obs_schema.as_uri()
    js = (
        "import { "
        "parseKvHintInspectReceipt, parseW2RepackPlanReceipt, "
        "parsePredictionRepromptStatus, parsePredictionRepromptEnvelope, "
        "parseAccelerationStatus, parseAccelerationStatusEnvelope "
        f"}} from {json.dumps(ts_url)};\n"
        f"const c1 = parseKvHintInspectReceipt({json.dumps(insp)});\n"
        f"const c2 = parseW2RepackPlanReceipt({json.dumps(plan)});\n"
        f"const c3 = parsePredictionRepromptStatus({json.dumps(pr_7)});\n"
        f"const c4 = parsePredictionRepromptStatus({json.dumps(pr_9)});\n"
        f"const c5 = parsePredictionRepromptStatus({json.dumps(pr_masked)});\n"
        f"const c6 = parsePredictionRepromptEnvelope(({json.dumps(pr9_env)}).attributes);\n"
        f"const c7 = parseAccelerationStatus({json.dumps(acc_enr)});\n"
        f"const c8 = parseAccelerationStatus({json.dumps(acc_masked)});\n"
        f"const c9 = parseAccelerationStatusEnvelope(({json.dumps(acc_env)}).attributes);\n"
        "const all = { c1: !!c1, c2: !!c2, c3: !!c3, c4: !!c4, c5: !!c5, c6: !!c6, c7: !!c7, c8: !!c8, c9: !!c9 };\n"
        "if (Object.values(all).some(v => !v)) { console.error(all); process.exit(1); }\n"
        "if (!c4.kvHintInspect || !c4.w2TierPlan || c5.kvHintInspect !== null) { console.error('pr enrichment mismatch'); process.exit(1); }\n"
        "if (!c7.sonderInference.kvHintInspect || !c7.sonderInference.w2TierPlan || c8.sonderInference.kvHintInspect !== null) { console.error('acc enrichment mismatch'); process.exit(1); }\n"
        "console.log('TS_PARITY_15R_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15R_OK" in proc.stdout
