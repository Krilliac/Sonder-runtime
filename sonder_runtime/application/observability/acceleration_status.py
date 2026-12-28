"""Content-free, scope-aware runtime acceleration & prewarm status builder.

Pure application module: zero adapter imports, zero filesystem reads, zero
network probes, zero device APIs, zero ``mmap``.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence

ACCELERATION_STATUS_SCHEMA = "sonder.runtime.acceleration_status/1"

_ALLOWED_PREWARM_STATUS = frozenset({
    "ok",
    "unauthorized_scope",
    "unbound",
    "owner_thread_unavailable",
})
_ALLOWED_LEASE_STATES = frozenset({"pinned", "idle", "revoked", "masked"})
_ALLOWED_PREPACKER_STATUS = frozenset({
    "cold",
    "warm",
    "reused",
    "invalidated",
    "disabled",
    "error",
})
_ALLOWED_ROUTING_TARGETS = frozenset({
    "IGPU_RDNA2_AUX",
    "CPU_CCD1_BACKGROUND",
    "CPU_CCD0_VCACHE",
})
_ALLOWED_GUARD_STATES = frozenset({"active_zero_vram", "inactive", "unknown"})
_HEX_LOWER = frozenset("0123456789abcdef")

# Scrub Windows drive paths, POSIX absolute paths, URLs with userinfo/scheme, and F09 controls.
_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|file|ssh|ws|wss)://[^\s\"'<>]+")
_WIN_PATH_RE = re.compile(r"(?i)\b[a-z]:[\\/][^\s\"'<>]+")
_POSIX_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\['\"=]))/(?:[A-Za-z0-9._-]+/){2,}[A-Za-z0-9._-]*")
_REASON_TOKEN_RE = re.compile(r"^[a-z0-9_./:-]{1,64}\Z")


def _scrub_line(value: object, *, limit: int = 240) -> str:
    """Strip F09 control/format chars, URLs, and raw filesystem paths."""
    raw = str(value if value is not None else "")
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Zl", "Zp") else ch
        for ch in raw
        if ch != "\u034f" and unicodedata.category(ch) not in ("Cc", "Cf")
    )
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _WIN_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _POSIX_PATH_RE.sub("[redacted-path]", cleaned)
    return " ".join(cleaned.split())[:limit]


def _nonneg_int(value: object, default: int = 0) -> int:
    if type(value) is int and 0 <= value < (1 << 63):
        return value
    return default


def _opt_unit_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return max(0.0, min(1.0, fval))


def _opt_nonneg_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        return None
    return fval


def _safe_hex_prefix(value: object, length: int = 12) -> str | None:
    if not isinstance(value, str) or not value.isascii():
        return None
    lower = value.lower()
    if len(lower) < length or not _HEX_LOWER.issuperset(lower):
        return None
    return lower[:length]


def _safe_reason(value: object, default: str = "unknown") -> str:
    if not isinstance(value, str):
        return default
    text = value.strip().lower()
    if _REASON_TOKEN_RE.fullmatch(text):
        return text
    return default


def _normalize_prewarm(raw: Mapping[str, object] | None) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "status": "unbound",
            "authorized": True,
            "enabled": False,
            "armed": False,
            "reason": "unbound",
            "lower_bound": None,
            "fdr_upper_bound": None,
            "support": 0,
            "successes": 0,
            "fresh_support": 0,
            "lease_state": "idle",
            "scope_sha256_prefix": None,
        }
    status_raw = str(raw.get("status") or "unbound").strip()
    status = status_raw if status_raw in _ALLOWED_PREWARM_STATUS else "unbound"
    authorized = raw.get("authorized") is not False and status != "unauthorized_scope"
    if not authorized:
        return {
            "status": "unauthorized_scope",
            "authorized": False,
            "enabled": False,
            "armed": False,
            "reason": "unauthorized_scope",
            "lower_bound": None,
            "fdr_upper_bound": None,
            "support": 0,
            "successes": 0,
            "fresh_support": 0,
            "lease_state": "masked",
            "scope_sha256_prefix": None,
        }
    lease_raw = str(raw.get("lease_state") or "idle").strip()
    lease_state = lease_raw if lease_raw in _ALLOWED_LEASE_STATES and lease_raw != "masked" else "idle"
    enabled = raw.get("enabled") is True
    cal = raw.get("calibration")
    cal_map = cal if isinstance(cal, Mapping) else {}
    armed = cal_map.get("armed") is True
    reason_default = "armed" if armed else ("no_calibration_gate" if not cal_map else "disarmed")
    reason = _safe_reason(cal_map.get("reason"), default=reason_default)
    lower = _opt_unit_float(cal_map.get("lower_bound"))
    fdr = _opt_unit_float(cal_map.get("fdr_upper_bound"))
    if fdr is None and lower is not None:
        fdr = max(0.0, min(1.0, 1.0 - lower))
    scope_prefix = _safe_hex_prefix(
        cal_map.get("scope_sha256_prefix") or raw.get("scope_sha256_prefix"),
        12,
    )
    return {
        "status": status,
        "authorized": True,
        "enabled": enabled,
        "armed": armed,
        "reason": reason,
        "lower_bound": lower,
        "fdr_upper_bound": fdr,
        "support": _nonneg_int(cal_map.get("support")),
        "successes": _nonneg_int(cal_map.get("successes")),
        "fresh_support": _nonneg_int(cal_map.get("fresh_support")),
        "lease_state": lease_state,
        "scope_sha256_prefix": scope_prefix,
    }


def _normalize_w2_entry(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {"cpu_us": None, "crossover_blocks": None, "meets_2048_floor": False}
    cpu_us = _nonneg_int(raw.get("cpu_us")) if type(raw.get("cpu_us")) is int else None
    crossover = (
        _nonneg_int(raw.get("crossover_blocks"))
        if type(raw.get("crossover_blocks")) is int
        else None
    )
    return {
        "cpu_us": cpu_us,
        "crossover_blocks": crossover,
        "meets_2048_floor": raw.get("meets_2048_floor") is True,
    }


def _normalize_scheduler(raw: Mapping[str, object] | None) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "routing_target": "CPU_CCD1_BACKGROUND",
            "foreground_tree2_target": "CPU_CCD0_VCACHE",
            "training_active_guard": "unknown",
            "breaker_open": False,
            "w2_crossover_2048_pq2": _normalize_w2_entry(None),
            "w2_crossover_2048_q4": _normalize_w2_entry(None),
        }
    target_raw = str(raw.get("routing_target") or "CPU_CCD1_BACKGROUND").strip()
    routing_target = target_raw if target_raw in _ALLOWED_ROUTING_TARGETS else "CPU_CCD1_BACKGROUND"
    fg_raw = str(raw.get("foreground_tree2_target") or "CPU_CCD0_VCACHE").strip()
    fg_target = fg_raw if fg_raw in _ALLOWED_ROUTING_TARGETS else "CPU_CCD0_VCACHE"
    guard_raw = str(raw.get("training_active_guard") or "unknown").strip()
    guard = guard_raw if guard_raw in _ALLOWED_GUARD_STATES else "unknown"
    return {
        "routing_target": routing_target,
        "foreground_tree2_target": fg_target,
        "training_active_guard": guard,
        "breaker_open": raw.get("breaker_open") is True,
        "w2_crossover_2048_pq2": _normalize_w2_entry(raw.get("w2_crossover_2048_pq2")),
        "w2_crossover_2048_q4": _normalize_w2_entry(raw.get("w2_crossover_2048_q4")),
    }


def _normalize_prepacker(raw: Mapping[str, object] | None) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "status": "disabled",
            "dirty_blocks": 0,
            "block_count": 0,
            "clean_reuse_ratio": 0.0,
            "cold_reads": 0,
            "hot_reads": 0,
            "link_domain_closed": False,
        }
    status_raw = str(raw.get("status") or "disabled").strip()
    status = status_raw if status_raw in _ALLOWED_PREPACKER_STATUS else "disabled"
    block_count = _nonneg_int(raw.get("block_count"))
    if block_count > 16:
        return {
            "status": "disabled",
            "dirty_blocks": 0,
            "block_count": 0,
            "clean_reuse_ratio": 0.0,
            "cold_reads": 0,
            "hot_reads": 0,
            "link_domain_closed": False,
        }
    dirty_raw = _nonneg_int(raw.get("dirty_blocks"))
    if block_count > 0:
        dirty_blocks = min(dirty_raw, block_count)
        clean_blocks = max(0, block_count - dirty_blocks)
        ratio = clean_blocks / block_count
    else:
        dirty_blocks = 0
        ratio = 0.0
    return {
        "status": status,
        "dirty_blocks": dirty_blocks,
        "block_count": block_count,
        "clean_reuse_ratio": round(ratio, 4),
        "cold_reads": _nonneg_int(raw.get("cold_reads")),
        "hot_reads": _nonneg_int(raw.get("hot_reads")),
        "link_domain_closed": raw.get("link_domain_closed") is True,
    }


_TREE2_LAZY_SCHEMA = "cplm_tree2_lazy_pregate_v1"
_LAZY_TREE2_REQUIRED_KEYS = frozenset({
    "calls",
    "ordinary_b1",
    "root_b2",
    "preview_evals",
    "fallback_uncalibrated",
})
_LAZY_TREE2_ALLOWED_KEYS = _LAZY_TREE2_REQUIRED_KEYS | frozenset({"greedy_fixed_b3_plus"})


def _opt_exact_hex64(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 64 and value.isascii() and _HEX_LOWER.issuperset(value):
        return value
    return None


def _normalize_lazy_tree2(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    keys = set(raw.keys())
    if not keys.issubset(_LAZY_TREE2_ALLOWED_KEYS) or not _LAZY_TREE2_REQUIRED_KEYS.issubset(keys):
        return None
    out: dict[str, int] = {}
    for key in _LAZY_TREE2_REQUIRED_KEYS:
        val = raw.get(key)
        if type(val) is not int or not (0 <= val < (1 << 63)):
            return None
        out[key] = val
    if "greedy_fixed_b3_plus" in raw:
        val_b3 = raw.get("greedy_fixed_b3_plus")
        if type(val_b3) is not int or not (0 <= val_b3 < (1 << 63)):
            return None
        out["greedy_fixed_b3_plus"] = val_b3
    else:
        out["greedy_fixed_b3_plus"] = 0
    total = (
        out["ordinary_b1"]
        + out["root_b2"]
        + out["preview_evals"]
        + out["greedy_fixed_b3_plus"]
        + out["fallback_uncalibrated"]
    )
    if total >= (1 << 63) or out["calls"] != total:
        return None
    return {
        "calls": out["calls"],
        "ordinary_b1": out["ordinary_b1"],
        "root_b2": out["root_b2"],
        "preview_evals": out["preview_evals"],
        "greedy_fixed_b3_plus": out["greedy_fixed_b3_plus"],
        "fallback_uncalibrated": out["fallback_uncalibrated"],
    }


def _normalize_sonder_inference(
    raw: Mapping[str, object] | None,
    *,
    prewarm_authorized: bool = True,
) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "available": False,
            "w2_repack": None,
            "cplm": None,
            "speculative_distribution": None,
        }
    from .prediction_reprompt_status import (
        normalize_kv_hint_inspect,
        normalize_w2_tier_plan,
    )
    w2_out: dict[str, object] | None = None
    w2_raw = raw.get("w2_repack")
    if isinstance(w2_raw, Mapping):
        w2_out = {
            "calls": _nonneg_int(w2_raw.get("calls")),
            "pq2_groups": _nonneg_int(w2_raw.get("pq2_groups")),
            "q4_groups": _nonneg_int(w2_raw.get("q4_groups")),
            "groups": _nonneg_int(w2_raw.get("groups")),
            "ccd1_pinned": w2_raw.get("ccd1_pinned") is True,
            "last_elapsed_us": _nonneg_int(w2_raw.get("last_elapsed_us")),
        }
    cplm_out: dict[str, object] | None = None
    cplm_raw = raw.get("cplm")
    if isinstance(cplm_raw, Mapping):
        tb_schema = cplm_raw.get("tree2_budget_schema")
        rg_schema = cplm_raw.get("richgate_schema")
        tl_schema = cplm_raw.get("tree2_lazy_schema")
        lazy_schema_clean = (
            tl_schema
            if isinstance(tl_schema, str)
            and 1 <= len(tl_schema) <= 96
            and tl_schema.isascii()
            and tl_schema == _TREE2_LAZY_SCHEMA
            else None
        )
        cplm_out = {
            "tree2_budget_active": (
                cplm_raw.get("tree2_budget_active")
                if type(cplm_raw.get("tree2_budget_active")) is bool
                else None
            ),
            "tree2_budget_schema": (
                _safe_reason(tb_schema, default="unknown") if isinstance(tb_schema, str) else None
            ),
            "tree2_draft_active": (
                cplm_raw.get("tree2_draft_active")
                if type(cplm_raw.get("tree2_draft_active")) is bool
                else None
            ),
            "richgate_schema": (
                _safe_reason(rg_schema, default="unknown") if isinstance(rg_schema, str) else None
            ),
            "tree2_lazy_active": (
                cplm_raw.get("tree2_lazy_active")
                if type(cplm_raw.get("tree2_lazy_active")) is bool
                else None
            ),
            "tree2_lazy_schema": lazy_schema_clean,
            "tree2_lazy_sha256": _opt_exact_hex64(cplm_raw.get("tree2_lazy_sha256")),
            "lazy_tree2": _normalize_lazy_tree2(cplm_raw.get("lazy_tree2")),
        }
    spec_out: dict[str, object] | None = None
    spec_raw = raw.get("speculative_distribution")
    if isinstance(spec_raw, Mapping):
        mode_raw = spec_raw.get("verifier_mode")
        spec_out = {
            "verifier_mode": _safe_reason(mode_raw, default="unknown"),
            "sample_count": _nonneg_int(spec_raw.get("sample_count")),
            "mean_expected_acceptance": _opt_nonneg_float(spec_raw.get("mean_expected_acceptance")),
            "observed_accept_rate": _opt_nonneg_float(spec_raw.get("observed_accept_rate")),
            "mean_tv_distance": _opt_nonneg_float(spec_raw.get("mean_tv_distance")),
            "finite": spec_raw.get("finite") is True,
        }
    kv_inspect_out: dict[str, object] | None = None
    if prewarm_authorized:
        raw_inspect = raw.get("kv_hint_inspect")
        if isinstance(raw_inspect, Mapping):
            kv_inspect_out = normalize_kv_hint_inspect(raw_inspect)
    w2_plan_out: dict[str, object] | None = None
    raw_plan = raw.get("w2_tier_plan")
    if isinstance(raw_plan, Mapping):
        w2_plan_out = normalize_w2_tier_plan(raw_plan)
    available = bool(
        raw.get("available") is True
        or w2_out is not None
        or cplm_out is not None
        or spec_out is not None
        or kv_inspect_out is not None
        or w2_plan_out is not None
    )
    out: dict[str, object] = {
        "available": available,
        "w2_repack": w2_out,
        "cplm": cplm_out,
        "speculative_distribution": spec_out,
    }
    if kv_inspect_out is not None:
        out["kv_hint_inspect"] = kv_inspect_out
    if w2_plan_out is not None:
        out["w2_tier_plan"] = w2_plan_out
    return out


def _build_headline(
    prewarm: Mapping[str, object],
    scheduler: Mapping[str, object],
    prepacker: Mapping[str, object],
    si: Mapping[str, object],
) -> str:
    if prewarm["authorized"] is False:
        prewarm_phrase = "Prewarm state is masked for this scope."
    elif prewarm["armed"] is True and prewarm["enabled"] is True:
        lcb = prewarm["lower_bound"]
        pct = f"{float(lcb) * 100.0:.1f}%" if isinstance(lcb, (int, float)) else "n/a"
        prewarm_phrase = f"Prewarm is enabled and armed (Wilson 95% LCB {pct}, lease {prewarm['lease_state']})."
    elif prewarm["enabled"] is True:
        prewarm_phrase = f"Prewarm is enabled but disarmed ({prewarm['reason']})."
    else:
        prewarm_phrase = f"Prewarm is off ({prewarm['reason']})."
    si_phrase = (
        "Cached Sonder-Inference metrics available."
        if si["available"] is True
        else "No cached Sonder-Inference health snapshot yet."
    )
    return _scrub_line(
        f"{prewarm_phrase} Background work routes to {scheduler['routing_target']} "
        f"while foreground TREE2 stays on {scheduler['foreground_tree2_target']}; "
        f"prepacker is {prepacker['status']}. {si_phrase}",
        limit=400,
    )


def build_acceleration_status(
    *,
    prewarm: Mapping[str, object] | None = None,
    scheduler: Mapping[str, object] | None = None,
    prepacker: Mapping[str, object] | None = None,
    sonder_inference: Mapping[str, object] | None = None,
    npu_diagnostics_line: str = "",
    pool_capability_lines: Sequence[str] = (),
) -> dict[str, object]:
    """Assemble a closed, content-free ``sonder.runtime.acceleration_status/1`` payload."""
    norm_prewarm = _normalize_prewarm(prewarm)
    norm_scheduler = _normalize_scheduler(scheduler)
    norm_prepacker = _normalize_prepacker(prepacker)
    norm_si = _normalize_sonder_inference(
        sonder_inference,
        prewarm_authorized=(norm_prewarm["authorized"] is True),
    )
    npu_clean = _scrub_line(npu_diagnostics_line, limit=240) if npu_diagnostics_line else "off (policy; not probed)"
    pool_clean = [_scrub_line(line, limit=200) for line in pool_capability_lines[:16] if str(line).strip()]
    return {
        "schema": ACCELERATION_STATUS_SCHEMA,
        "headline": _build_headline(norm_prewarm, norm_scheduler, norm_prepacker, norm_si),
        "authorized_scope_ok": norm_prewarm["authorized"] is True,
        "prewarm": norm_prewarm,
        "scheduler": norm_scheduler,
        "prepacker": norm_prepacker,
        "sonder_inference": norm_si,
        "npu_diagnostics": npu_clean,
        "pool_capabilities": pool_clean,
    }


def _fmt_pct(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
        return f"{float(value) * 100.0:.2f}%"
    return "n/a"


def format_acceleration_status(
    report: Mapping[str, object],
    *,
    as_json: bool = False,
) -> str:
    """Render acceleration status as canonical JSON or plain-English summary lines."""
    if as_json:
        return json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False)
    prewarm = report.get("prewarm")
    pw = prewarm if isinstance(prewarm, Mapping) else {}
    scheduler = report.get("scheduler")
    sc = scheduler if isinstance(scheduler, Mapping) else {}
    prepacker = report.get("prepacker")
    pp = prepacker if isinstance(prepacker, Mapping) else {}
    si = report.get("sonder_inference")
    si_map = si if isinstance(si, Mapping) else {}

    lines = [str(report.get("headline") or "Acceleration status unavailable.")]
    if pw.get("authorized") is False:
        lines.append("  Prewarm (P4 gate): unauthorized_scope (masked; zero cross-scope leakage)")
    else:
        lines.append(
            "  Prewarm (P4 gate): enabled=%s armed=%s reason=%s lcb95=%s fdr_ub=%s "
            "support=%s successes=%s fresh=%s lease=%s"
            % (
                pw.get("enabled"),
                pw.get("armed"),
                pw.get("reason"),
                _fmt_pct(pw.get("lower_bound")),
                _fmt_pct(pw.get("fdr_upper_bound")),
                pw.get("support"),
                pw.get("successes"),
                pw.get("fresh_support"),
                pw.get("lease_state"),
            )
        )
    pq2 = sc.get("w2_crossover_2048_pq2")
    pq2_map = pq2 if isinstance(pq2, Mapping) else {}
    q4 = sc.get("w2_crossover_2048_q4")
    q4_map = q4 if isinstance(q4, Mapping) else {}
    lines.append(
        "  Scheduler (CCD/iGPU): route=%s fg_tree2=%s guard=%s breaker_open=%s "
        "w2_2048_pq2_us=%s w2_2048_q4_us=%s"
        % (
            sc.get("routing_target"),
            sc.get("foreground_tree2_target"),
            sc.get("training_active_guard"),
            sc.get("breaker_open"),
            pq2_map.get("cpu_us"),
            q4_map.get("cpu_us"),
        )
    )
    ratio = pp.get("clean_reuse_ratio")
    lines.append(
        "  Prepacker: status=%s dirty=%s/%s clean_ratio=%s cold_reads=%s hot_reads=%s link_domain_closed=%s"
        % (
            pp.get("status"),
            pp.get("dirty_blocks"),
            pp.get("block_count"),
            _fmt_pct(ratio),
            pp.get("cold_reads"),
            pp.get("hot_reads"),
            pp.get("link_domain_closed"),
        )
    )
    w2 = si_map.get("w2_repack")
    if isinstance(w2, Mapping):
        lines.append(
            "  SI w2_repack: calls=%s pq2_groups=%s q4_groups=%s groups=%s ccd1_pinned=%s last_elapsed_us=%s"
            % (
                w2.get("calls"),
                w2.get("pq2_groups"),
                w2.get("q4_groups"),
                w2.get("groups"),
                w2.get("ccd1_pinned"),
                w2.get("last_elapsed_us"),
            )
        )
    else:
        lines.append("  SI w2_repack: unavailable")
    cplm = si_map.get("cplm")
    if isinstance(cplm, Mapping):
        lines.append(
            "  SI cplm: tree2_budget_active=%s schema=%s tree2_draft_active=%s richgate_schema=%s "
            "tree2_lazy_active=%s tree2_lazy_schema=%s tree2_lazy_sha256=%s"
            % (
                cplm.get("tree2_budget_active"),
                cplm.get("tree2_budget_schema"),
                cplm.get("tree2_draft_active"),
                cplm.get("richgate_schema"),
                cplm.get("tree2_lazy_active"),
                cplm.get("tree2_lazy_schema"),
                cplm.get("tree2_lazy_sha256"),
            )
        )
        lt = cplm.get("lazy_tree2")
        if isinstance(lt, Mapping):
            lines.append(
                "  SI lazy_tree2: calls=%s ordinary_b1=%s root_b2=%s preview_evals=%s "
                "greedy_fixed_b3_plus=%s fallback_uncalibrated=%s"
                % (
                    lt.get("calls"),
                    lt.get("ordinary_b1"),
                    lt.get("root_b2"),
                    lt.get("preview_evals"),
                    lt.get("greedy_fixed_b3_plus"),
                    lt.get("fallback_uncalibrated"),
                )
            )
    else:
        lines.append("  SI cplm: unavailable")
    spec = si_map.get("speculative_distribution")
    if isinstance(spec, Mapping):
        lines.append(
            "  SI spec_dist: mode=%s samples=%s exp_acc=%s obs_acc=%s mean_tv=%s finite=%s"
            % (
                spec.get("verifier_mode"),
                spec.get("sample_count"),
                spec.get("mean_expected_acceptance"),
                spec.get("observed_accept_rate"),
                spec.get("mean_tv_distance"),
                spec.get("finite"),
            )
        )
    else:
        lines.append("  SI spec_dist: unavailable")
    kv_inspect = si_map.get("kv_hint_inspect")
    if pw.get("authorized") is not False and isinstance(kv_inspect, Mapping):
        lines.append(
            "  SI kv_hint_inspect: found=%s tokens=%s reuse=%s payload_bytes=%s soft_lease=%s pins=%s/%s"
            % (
                kv_inspect.get("found"),
                kv_inspect.get("token_count"),
                kv_inspect.get("reuse_count"),
                kv_inspect.get("payload_bytes"),
                kv_inspect.get("soft_lease_active"),
                kv_inspect.get("pin_count"),
                kv_inspect.get("pinned_entries"),
            )
        )
    w2_plan = si_map.get("w2_tier_plan")
    if isinstance(w2_plan, Mapping):
        lines.append(
            "  SI w2_tier_plan: format=%s blocks=%s groups=%s tier=%s floor2048=%s training=%s reason=%s"
            % (
                w2_plan.get("format"),
                w2_plan.get("blocks"),
                w2_plan.get("had32_groups"),
                w2_plan.get("execution_tier"),
                w2_plan.get("meets_2048_floor"),
                w2_plan.get("training_active"),
                w2_plan.get("reason"),
            )
        )
    lines.append("  NPU: %s" % _scrub_line(report.get("npu_diagnostics") or "off (policy; not probed)"))
    pool_lines = report.get("pool_capabilities")
    if isinstance(pool_lines, list):
        for pl in pool_lines:
            lines.append("  %s" % _scrub_line(pl))
    return "\n".join(lines)


__all__ = [
    "ACCELERATION_STATUS_SCHEMA",
    "build_acceleration_status",
    "format_acceleration_status",
]
