"""Non-probing bootstrap collector for ``sonder.runtime.prediction_reprompt_status/1``.

Assembles strictly read-only cached snapshots from:
- ``RePromptWakeupService.kv_prefix_status_summary`` & ``reprompt_hooks_status_summary``
  (fail-closed ``RecipeScope`` authorization)
- ``NextPromptService.prediction_status_summary`` / ``P4ConformalCalibrationGate.peek_status``
- ``SonderInferenceGateway.kv_prefix_revoke_stats`` (Wave-13 Orphan #2)
- ``cplm_sidecar.verify_w2_repack_bundle_link`` (optional sidecar metadata/path)
- ``ObservatoryProducer.emit_prediction_reprompt_status`` (when provided)

Zero GPU/CUDA/ROCm/Vulkan queries, zero network probes, zero ``mmap``.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sonder_runtime.application.observability.prediction_reprompt_status import (
    build_prediction_reprompt_status,
)
from sonder_runtime.bootstrap.acceleration_status import (
    get_kv_prefix_gateway,
    get_kv_prefix_revoke_stats,
    resolve_active_sonder_inference_gateway,
)


def _extract_calibration_fields(cal_raw: object) -> dict[str, object]:
    if not isinstance(cal_raw, Mapping):
        return {}
    out: dict[str, object] = {}
    if "armed" in cal_raw:
        out["p4_armed"] = cal_raw.get("armed") is True
    if "lower_bound" in cal_raw:
        out["p4_wilson_lcb"] = cal_raw.get("lower_bound")
    if "fdr_upper_bound" in cal_raw:
        out["fdr_upper_bound"] = cal_raw.get("fdr_upper_bound")
    if "scope_sha256_prefix" in cal_raw:
        out["scope_sha256_prefix"] = cal_raw.get("scope_sha256_prefix")
    return out


def _collect_w2_bundle(
    *,
    sidecar_meta: Mapping[str, object] | None,
    sidecar_path: Path | str | None,
    allowed_root: Path | str | None = None,
    igpu_available: bool,
    training_active: bool,
) -> dict[str, object] | None:
    if sidecar_meta is None and sidecar_path is None:
        return None
    from sonder_runtime.adapters.inference.cplm_sidecar import (
        _pin_sidecar_parent_under_root,
        read_safetensors_header_only,
        verify_w2_repack_bundle_link,
    )

    path_obj = Path(sidecar_path) if sidecar_path is not None else None
    meta: Mapping[str, object] | None = sidecar_meta
    if meta is None and path_obj is not None:
        read_target = path_obj
        if allowed_root is not None:
            pinned_parent, pinned_root, pin_errors = _pin_sidecar_parent_under_root(
                path_obj,
                allowed_root,
            )
            if pin_errors or pinned_parent is None or pinned_root is None:
                return {
                    "status": "invalid",
                    "schema": None,
                    "format": None,
                    "blocks": 0,
                    "had32_groups": 0,
                    "wire_bytes": 0,
                    "execution_tier": None,
                }
            read_target = pinned_parent / path_obj.name
        header, err = read_safetensors_header_only(read_target)
        if header is None:
            return {
                "status": "invalid" if err != "missing" else "unconfigured",
                "schema": None,
                "format": None,
                "blocks": 0,
                "had32_groups": 0,
                "wire_bytes": 0,
                "execution_tier": None,
            }
        raw_meta = header.get("__metadata__")
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
    assert meta is not None
    meta_obj: dict[object, object] = {k: v for k, v in meta.items()}
    result = verify_w2_repack_bundle_link(
        meta_obj,
        sidecar_path=path_obj,
        allowed_root=allowed_root,
        verify_sidecar_file=(path_obj is not None),
        igpu_available=igpu_available,
        training_active=training_active,
    )
    return {
        "status": result["status"],
        "schema": result["schema"],
        "format": result["format"],
        "blocks": result["blocks"],
        "had32_groups": result["had32_groups"],
        "wire_bytes": result["wire_bytes"],
        "execution_tier": result["execution_tier"],
    }


def collect_prediction_reprompt_status(
    *,
    reprompt_service: object | None = None,
    authorized_scope: object | None = None,
    next_prompt_service: object | None = None,
    calibration_gate: object | None = None,
    gateway: object | None = None,
    owner: object | None = None,
    sidecar_meta: Mapping[str, object] | None = None,
    sidecar_path: Path | str | None = None,
    allowed_root: Path | str | None = None,
    igpu_available: bool = False,
    training_active: bool = True,
    observatory_producer: object | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    correlation_id: str | None = None,
    kv_hint_inspect: Mapping[str, object] | None = None,
    w2_tier_plan: Mapping[str, object] | None = None,
    probe_si_live: bool = False,
    principal_sha256: str | None = None,
    scope_sha256: str | None = None,
    w2_format: str = "pq2_0",
    w2_blocks: int = 2048,
) -> dict[str, object]:
    """Collect a complete read-only, content-free prediction/RePrompt status report."""
    authorized_scope_ok = True
    kv_raw: dict[str, object] | None = None
    rp_raw: dict[str, object] | None = None

    if reprompt_service is not None:
        if authorized_scope is None:
            authorized_scope_ok = False
        else:
            kv_fn = getattr(reprompt_service, "kv_prefix_status_summary", None)
            if callable(kv_fn):
                try:
                    res = kv_fn(authorized_scope=authorized_scope)
                except (PermissionError, ValueError):
                    authorized_scope_ok = False
                    res = None
                if isinstance(res, Mapping):
                    kv_raw = dict(res)
                    if res.get("authorized") is False or res.get("status") == "unauthorized_scope":
                        authorized_scope_ok = False
            rp_fn = getattr(reprompt_service, "reprompt_hooks_status_summary", None)
            if callable(rp_fn):
                try:
                    res_rp = rp_fn(authorized_scope=authorized_scope)
                except (PermissionError, ValueError):
                    authorized_scope_ok = False
                    res_rp = None
                if isinstance(res_rp, Mapping):
                    rp_raw = dict(res_rp)
                    if res_rp.get("authorized") is False or res_rp.get("status") == "unauthorized_scope":
                        authorized_scope_ok = False

    active_gw: Any = gateway
    if active_gw is None:
        active_gw = resolve_active_sonder_inference_gateway(owner)
    if active_gw is None:
        try:
            active_gw = get_kv_prefix_gateway()
        except Exception:  # noqa: BLE001 - non-probing status must stay resilient
            active_gw = None

    pred_raw: dict[str, object] | None = None
    eff_kv_inspect: Mapping[str, object] | None = kv_hint_inspect if authorized_scope_ok else None
    if authorized_scope_ok:
        if next_prompt_service is not None:
            sum_fn = getattr(next_prompt_service, "prediction_status_summary", None)
            if callable(sum_fn):
                res_p = sum_fn(calibration_gate=calibration_gate)
                if isinstance(res_p, Mapping):
                    pred_raw = dict(res_p)

        cal_fields: dict[str, object] = {}
        if calibration_gate is not None:
            peek_fn = getattr(calibration_gate, "peek_status", None)
            if callable(peek_fn):
                cal_fields = _extract_calibration_fields(peek_fn())
        if not cal_fields and isinstance(kv_raw, Mapping):
            cal_fields = _extract_calibration_fields(kv_raw.get("calibration"))

        if cal_fields:
            if pred_raw is None:
                pred_raw = {
                    "status": "ok",
                    "p6_passive_enabled": False,
                    "total_observations": 0,
                    "top1_hits": 0,
                    "top1_misses": 0,
                    "stale_revokes": 0,
                    "hit_rate": None,
                    "p4_armed": cal_fields.get("p4_armed", False),
                    "p4_wilson_lcb": cal_fields.get("p4_wilson_lcb"),
                }
            else:
                if pred_raw.get("p4_wilson_lcb") is None and "p4_wilson_lcb" in cal_fields:
                    pred_raw["p4_wilson_lcb"] = cal_fields["p4_wilson_lcb"]
                if pred_raw.get("p4_armed") is not True and cal_fields.get("p4_armed") is True:
                    pred_raw["p4_armed"] = True

        revoke_stats = get_kv_prefix_revoke_stats(gateway=gateway, owner=owner)
        emitted = int(revoke_stats.get("kv_prefix_revocations_emitted", 0))
        http_200 = emitted
        failed = 0
        last_gen = int(revoke_stats.get("last_revoke_generation", 0))
        if active_gw is not None and hasattr(active_gw, "kv_prefix_revoke_detailed_stats"):
            try:
                detailed = active_gw.kv_prefix_revoke_detailed_stats()
                if isinstance(detailed, Mapping):
                    det_em = detailed.get("revocations_emitted")
                    det_ok = detailed.get("revocations_http_200")
                    det_fail = detailed.get("revocations_failed")
                    det_gen = detailed.get("last_revoke_generation")
                    if (
                        type(det_em) is int
                        and det_em >= 0
                        and type(det_ok) is int
                        and det_ok >= 0
                        and type(det_fail) is int
                        and det_fail >= 0
                        and type(det_gen) is int
                        and det_gen >= 0
                    ):
                        emitted = det_em
                        http_200 = det_ok
                        failed = det_fail
                        last_gen = det_gen
            except Exception:  # noqa: BLE001 - non-probing status must stay resilient
                pass
        if kv_raw is None:
            kv_raw = {
                "status": "unbound",
                "lease_state": "idle",
                "active_generation": 0,
            }
        else:
            kv_raw["active_generation"] = kv_raw.get("generation", kv_raw.get("active_generation", 0))
        kv_raw["revocations_emitted"] = emitted
        kv_raw["revocations_http_200"] = http_200
        kv_raw["revocations_failed"] = failed
        kv_raw["last_revoke_generation"] = last_gen
        if kv_raw.get("fdr_upper_bound") is None and "fdr_upper_bound" in cal_fields:
            kv_raw["fdr_upper_bound"] = cal_fields["fdr_upper_bound"]
        if kv_raw.get("scope_sha256_prefix") is None and "scope_sha256_prefix" in cal_fields:
            kv_raw["scope_sha256_prefix"] = cal_fields["scope_sha256_prefix"]

        if eff_kv_inspect is None and active_gw is not None:
            if probe_si_live and isinstance(principal_sha256, str) and isinstance(scope_sha256, str):
                try:
                    eff_kv_inspect = active_gw.inspect_kv_prefix_hint(
                        principal_sha256=principal_sha256,
                        scope_sha256=scope_sha256,
                    )
                except Exception:  # noqa: BLE001 - offline fallback
                    eff_kv_inspect = None
            else:
                last_inspect_fn = getattr(active_gw, "last_kv_prefix_inspect_receipt", None)
                if callable(last_inspect_fn):
                    try:
                        res_insp = last_inspect_fn()
                        if isinstance(res_insp, Mapping):
                            eff_kv_inspect = res_insp
                    except Exception:  # noqa: BLE001 - non-probing status must stay resilient
                        eff_kv_inspect = None

    eff_w2_plan: Mapping[str, object] | None = w2_tier_plan
    if eff_w2_plan is None and active_gw is not None:
        if probe_si_live:
            try:
                eff_w2_plan = active_gw.plan_w2_repack_tier(
                    format=w2_format,
                    blocks=w2_blocks,
                    training_active=training_active,
                    igpu_available=igpu_available,
                )
            except Exception:  # noqa: BLE001 - offline fallback
                eff_w2_plan = None
        else:
            last_plan_fn = getattr(active_gw, "last_w2_repack_plan_receipt", None)
            if callable(last_plan_fn):
                try:
                    res_plan = last_plan_fn()
                    if isinstance(res_plan, Mapping):
                        eff_w2_plan = res_plan
                except Exception:  # noqa: BLE001 - non-probing status must stay resilient
                    eff_w2_plan = None

    w2_summary = _collect_w2_bundle(
        sidecar_meta=sidecar_meta,
        sidecar_path=sidecar_path,
        allowed_root=allowed_root,
        igpu_available=igpu_available,
        training_active=training_active,
    )

    report = build_prediction_reprompt_status(
        authorized_scope_ok=authorized_scope_ok,
        prediction=pred_raw,
        kv_prefix_hook=kv_raw,
        reprompt_hooks=rp_raw,
        w2_bundle=w2_summary,
        kv_hint_inspect=eff_kv_inspect if authorized_scope_ok else None,
        w2_tier_plan=eff_w2_plan,
    )

    if observatory_producer is not None and hasattr(observatory_producer, "emit_prediction_reprompt_status"):
        try:
            producer_any: Any = observatory_producer
            producer_any.emit_prediction_reprompt_status(
                report,
                session_id=session_id,
                run_id=run_id,
                correlation_id=correlation_id,
            )
        except Exception:  # noqa: BLE001 - observability must never break read-only status
            pass

    return report


__all__ = [
    "collect_prediction_reprompt_status",
    "get_kv_prefix_revoke_stats",
]
