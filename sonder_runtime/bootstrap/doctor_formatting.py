"""Pure presentation and rollup policy for the packaged doctor boundary."""
from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sonder_runtime.application.observability.prediction_reprompt_status import (
    SPEC_SUSPEND_REASONS,
    scrub_doctor_payload,
    scrub_doctor_text as _scrub_doctor_text,
)
from sonder_runtime.domain.doctor_status import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_WARN,
)
from sonder_runtime.domain.security.redaction import redact_text


_SEVERITY = {STATUS_OK: 0, STATUS_SKIPPED: 0, STATUS_WARN: 1, STATUS_FAIL: 2}
_SEVERITY_TO_STATUS = {0: STATUS_OK, 1: STATUS_WARN, 2: STATUS_FAIL}
_MARKS = {
    STATUS_OK: "ok",
    STATUS_WARN: "warn",
    STATUS_FAIL: "FAIL",
    STATUS_SKIPPED: "skip",
}


_DOCTOR_SAFE_INT_MAX = (1 << 53) - 1
_DOCTOR_ESTIMATOR_MS_CEILING = 1e305


def _clean_doctor_estimator_ms(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int) and val.bit_length() > 1024:
        return None
    try:
        cand = float(val)
    except OverflowError:
        return None
    if not math.isfinite(cand) or cand < 0.0 or cand >= _DOCTOR_ESTIMATOR_MS_CEILING:
        return None
    return 0.0 if cand == 0.0 else cand


def _read_doctor_safe_int_alias(
    mapping: Mapping[str, Any],
    primary: str,
    alias: str,
) -> tuple[bool, int]:
    if primary in mapping and mapping[primary] is not None:
        raw_val = mapping[primary]
        if type(raw_val) is not int or not (0 <= raw_val <= _DOCTOR_SAFE_INT_MAX):
            return False, 0
        if alias in mapping and mapping[alias] is not None:
            alias_val = mapping[alias]
            if type(alias_val) is not int or alias_val != raw_val:
                return False, 0
        return True, raw_val
    if alias in mapping and mapping[alias] is not None:
        alias_val = mapping[alias]
        if type(alias_val) is not int or not (0 <= alias_val <= _DOCTOR_SAFE_INT_MAX):
            return False, 0
        return True, alias_val
    return True, 0


def _stringify_optional(value: Any, *, strip: bool = False) -> str:
    if value is None:
        return ""
    text = str(value)
    return text.strip() if strip else text


def _apply_redaction(
    text: str,
    *,
    secret_values: Iterable[str] = (),
    redact: Callable[[str], str] | None = None,
) -> str:
    if not text:
        return text
    if redact is not None:
        return redact(text)
    secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
    return redact_text(text, secret_values=secrets)


def rollup_status(entries: Iterable[Mapping[str, Any]]) -> str:
    """Return the worst status in normalized doctor result entries."""
    worst = 0
    for entry in entries:
        worst = max(worst, _SEVERITY[entry["status"]])
    return _SEVERITY_TO_STATUS[worst]


def render_report(
    report: Mapping[str, Any],
    *,
    secret_values: Iterable[str] = (),
    redact: Callable[[str], str] | None = None,
) -> str:
    """Render a doctor's structured report as a stable terminal summary."""
    overall = str(report.get("overall", "unknown")).lower()
    checks = list(report.get("checks") or [])
    should_redact = redact is not None or bool(secret_values)
    secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())

    lines = ["sonder doctor: %s" % overall.upper()]
    if not checks:
        lines.append("  (no checks run)")
        return "\n".join(lines)

    name_width = max(len(str(c.get("name", ""))) for c in checks)
    for check in checks:
        name = str(check.get("name", ""))
        status = str(check.get("status", "")).lower()
        mark = _MARKS.get(status, status or "?")
        detail = _stringify_optional(check.get("detail"))
        if should_redact and detail:
            detail = _apply_redaction(detail, secret_values=secrets, redact=redact)
        line = "  [%-4s] %-*s" % (mark, name_width, name)
        if detail:
            line = "%s  %s" % (line, detail)
        lines.append(line.rstrip())
        hint = _stringify_optional(check.get("hint"), strip=True)
        if hint:
            if should_redact:
                hint = _apply_redaction(hint, secret_values=secrets, redact=redact)
            lines.append("    hint: %s" % hint)
    return "\n".join(lines)


def redact_report(
    report: Mapping[str, Any],
    *,
    secret_values: Iterable[str] = (),
    redact: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Return a copy of ``report`` with every check ``detail`` and ``hint`` redacted.

    Always runs pattern-based redaction even when ``secret_values`` is empty,
    and drops whitespace-only ``hint`` entries.
    """
    secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
    out = dict(report)
    checks = []
    for check in report.get("checks") or ():
        if not isinstance(check, Mapping):
            checks.append(check)
            continue
        copied = dict(check)
        if copied.get("detail") is not None:
            raw_detail = _stringify_optional(copied.get("detail"))
            if raw_detail:
                copied["detail"] = _apply_redaction(
                    raw_detail, secret_values=secrets, redact=redact
                )
        if copied.get("hint") is not None:
            raw_hint = _stringify_optional(copied.get("hint"), strip=True)
            if raw_hint:
                copied["hint"] = _apply_redaction(
                    raw_hint, secret_values=secrets, redact=redact
                )
            else:
                copied.pop("hint", None)
        checks.append(copied)
    out["checks"] = checks
    return out


def collect_fix_hints(
    report: Mapping[str, Any],
    *,
    secret_values: Iterable[str] = (),
    redact: Callable[[str], str] | None = None,
) -> list[dict[str, str]]:
    """Return prioritized, redacted read-only fix hints grouped by severity.

    Only ``fail`` and ``warn`` checks carrying a non-empty ``hint`` are
    included, ordered ``fail`` before ``warn`` while preserving report order
    within each severity.  This function never executes or mutates anything.
    """
    secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
    fail_rows: list[dict[str, str]] = []
    warn_rows: list[dict[str, str]] = []
    for check in report.get("checks") or ():
        if not isinstance(check, Mapping):
            continue
        status = str(check.get("status", "")).lower()
        if status not in (STATUS_FAIL, STATUS_WARN):
            continue
        hint = _stringify_optional(check.get("hint"), strip=True)
        if not hint:
            continue
        safe_hint = _apply_redaction(hint, secret_values=secrets, redact=redact)
        entry = {
            "severity": status,
            "name": _stringify_optional(check.get("name")),
            "hint": safe_hint,
        }
        if status == STATUS_FAIL:
            fail_rows.append(entry)
        else:
            warn_rows.append(entry)
    return [*fail_rows, *warn_rows]


def render_fix_hints(
    report: Mapping[str, Any],
    *,
    secret_values: Iterable[str] = (),
    redact: Callable[[str], str] | None = None,
) -> str:
    """Render a compact prioritized table of read-only actionable fix hints."""
    items = collect_fix_hints(report, secret_values=secret_values, redact=redact)
    if not items:
        return "Actionable fix hints (read-only): none"
    fail_count = sum(1 for item in items if item["severity"] == STATUS_FAIL)
    warn_count = sum(1 for item in items if item["severity"] == STATUS_WARN)
    name_width = max(len(item["name"]) for item in items)
    lines = [
        "Actionable fix hints (read-only; %d fail, %d warn):"
        % (fail_count, warn_count)
    ]
    for item in items:
        mark = _MARKS.get(item["severity"], item["severity"])
        lines.append(
            "  [%-4s] %-*s  %s" % (mark, name_width, item["name"], item["hint"])
        )
    return "\n".join(lines)


def format_reprompt_prediction_doctor_summary(
    summary: Mapping[str, Any],
    *,
    as_json: bool = False,
) -> str:
    """Render a scrubbed, content-free RePrompt/Prediction doctor readout."""
    if as_json:
        safe_payload = scrub_doctor_payload(dict(summary))
        return json.dumps(safe_payload, sort_keys=True, ensure_ascii=True, allow_nan=False)
    auth_ok = summary.get("authorized_scope_ok") is True
    rp_raw = summary.get("reprompt")
    rp_map: Mapping[str, Any] = rp_raw if isinstance(rp_raw, Mapping) else {}
    np_raw = summary.get("next_prompt")
    np_map: Mapping[str, Any] = np_raw if isinstance(np_raw, Mapping) else {}
    w2_raw = summary.get("w2")
    w2_map: Mapping[str, Any] = w2_raw if isinstance(w2_raw, Mapping) else {}
    caps_raw = summary.get("gateway_capabilities")
    caps_map: Mapping[str, Any] = caps_raw if isinstance(caps_raw, Mapping) else {}

    lines = [
        "RePrompt/Prediction diagnostics (scope=ok)"
        if auth_ok
        else "RePrompt/Prediction diagnostics (scope=unauthorized_scope; masked)"
    ]
    if not auth_ok:
        lines.append("  RePrompt: status=unauthorized_scope (masked; zero cross-scope leakage)")
        lines.append("  Next-Prompt: status=unauthorized_scope (masked)")
    else:
        lines.append(
            "  RePrompt: enabled=%s status=%s journal_enabled=%s outbox_seq=%s "
            "watches=%s pending=%s recipes=%s dispatched=%s"
            % (
                rp_map.get("enabled"),
                rp_map.get("status"),
                rp_map.get("journal_enabled"),
                rp_map.get("outbox_sequence"),
                rp_map.get("active_watches"),
                rp_map.get("pending_wakeups"),
                rp_map.get("recipe_count"),
                rp_map.get("dispatched_hooks"),
            )
        )
        lines.append(
            "  Next-Prompt: status=%s hits=%s misses=%s stale_revokes=%s p4_armed=%s"
            % (
                np_map.get("status"),
                np_map.get("hit_count"),
                np_map.get("miss_count"),
                np_map.get("stale_revoke_count"),
                np_map.get("p4_armed"),
            )
        )
        kv_raw = summary.get("kv_hint_inspect")
        if isinstance(kv_raw, Mapping):
            lines.append(
                "  KV Hint Inspect: found=%s dft_state_blob_bytes=%s "
                "mtp_pending_h_len=%s pinned_entries=%s"
                % (
                    kv_raw.get("found"),
                    kv_raw.get("dft_state_blob_bytes"),
                    kv_raw.get("mtp_pending_h_len"),
                    kv_raw.get("pinned_entries"),
                )
            )
        kv_prewarm_raw = summary.get("kv_prefix_prewarm")
        if isinstance(kv_prewarm_raw, Mapping):
            if kv_prewarm_raw.get("status") == "unauthorized_scope" or kv_prewarm_raw.get("authorized") is False:
                lines.append("  KV Prewarm: status=unauthorized_scope (masked)")
            else:
                lines.append(
                    "  KV Prewarm: status=%s enabled=%s lease=%s has_gate=%s"
                    % (
                        kv_prewarm_raw.get("status"),
                        kv_prewarm_raw.get("enabled"),
                        kv_prewarm_raw.get("lease_state"),
                        kv_prewarm_raw.get("has_gate"),
                    )
                )
    if not auth_ok:
        kv_prewarm_raw = summary.get("kv_prefix_prewarm")
        if isinstance(kv_prewarm_raw, Mapping):
            lines.append("  KV Prewarm: status=unauthorized_scope (masked)")
    lines.append(
        "  W2: bundle=%s tier=%s had32_groups=%s meets_2048_floor=%s training_active=%s reason=%s"
        % (
            w2_map.get("bundle_status"),
            w2_map.get("execution_tier"),
            w2_map.get("had32_groups"),
            w2_map.get("meets_2048_floor"),
            w2_map.get("training_active"),
            w2_map.get("reason"),
        )
    )
    lines.append(
        "  SI Capabilities: rerank=%s fim=%s structured_output=%s logprobs=%s "
        "embeddings=%s cached=%s stale=%s"
        % (
            caps_map.get("rerank"),
            caps_map.get("fim"),
            caps_map.get("structured_output"),
            caps_map.get("logprobs"),
            caps_map.get("embeddings"),
            caps_map.get("cached"),
            caps_map.get("stale"),
        )
    )
    si_decode_raw = summary.get("si_decode_telemetry")
    if isinstance(si_decode_raw, Mapping) and si_decode_raw.get("available") is True:
        decode_parts: list[str] = []
        q8_raw = si_decode_raw.get("fused_q8_lm_head")
        if isinstance(q8_raw, Mapping):
            q8_part = "q8=%s/%s/%s" % (
                q8_raw.get("calls", 0),
                q8_raw.get("hits", 0),
                q8_raw.get("fallbacks", 0),
            )
            if q8_raw.get("has_per_path_breakdown") is True:
                q8_part += " topk=%s/%s/%s wave15i=%s/%s/%s" % (
                    q8_raw.get("topk_gumbel_calls", 0),
                    q8_raw.get("topk_gumbel_hits", 0),
                    q8_raw.get("topk_gumbel_fallbacks", 0),
                    q8_raw.get("wave15i_calls", 0),
                    q8_raw.get("wave15i_hits", 0),
                    q8_raw.get("wave15i_fallbacks", 0),
                )
            decode_parts.append(q8_part)
        tree_raw = si_decode_raw.get("tree_draft_verify")
        if isinstance(tree_raw, Mapping):
            decode_parts.append(
                "tree=%s/%s/%s/%s/%s"
                % (
                    tree_raw.get("calls", 0),
                    tree_raw.get("invalid_fallbacks", 0),
                    tree_raw.get("accepted_draws", 0),
                    tree_raw.get("resampled_draws", 0),
                    tree_raw.get("total_attempts", 0),
                )
            )
        coalescer_raw = si_decode_raw.get("prefix_coalescer")
        if isinstance(coalescer_raw, Mapping):
            if coalescer_raw.get("has_role_breakdown") is True:
                decode_parts.append(
                    "coalescer=%s/%s/%s(groups=%s)"
                    % (
                        coalescer_raw.get("active_slots", 0),
                        coalescer_raw.get("producer_slots", 0),
                        coalescer_raw.get("held_follower_slots", 0),
                        coalescer_raw.get("coalescer_active_groups", 0),
                    )
                )
            else:
                decode_parts.append(
                    "coalescer_groups=%s"
                    % (coalescer_raw.get("coalescer_active_groups", 0),)
                )
        cplm_q8_bytes = si_decode_raw.get("cplm_q8_projection_bytes")
        if type(cplm_q8_bytes) is int and cplm_q8_bytes >= 0:
            decode_parts.append("cplm_q8_bytes=%s" % (cplm_q8_bytes,))
        cplm_ptr_bytes = si_decode_raw.get("cplm_max_pointer_key_bytes")
        if type(cplm_ptr_bytes) is int and 0 <= cplm_ptr_bytes <= ((1 << 53) - 1):
            decode_parts.append("cplm_ptr_bytes=%s" % (cplm_ptr_bytes,))
        cplm_res_bytes = si_decode_raw.get("cplm_resident_payload_bytes")
        if type(cplm_res_bytes) is int and 0 <= cplm_res_bytes <= ((1 << 53) - 1):
            decode_parts.append("cplm_lex_bytes=%s" % (cplm_res_bytes,))
        q4_moe_raw = si_decode_raw.get("fused_q4_cpu_moe_swiglu")
        if isinstance(q4_moe_raw, Mapping):
            q4_state = "on" if q4_moe_raw.get("effective") is True else "off"
            q4_exec = q4_moe_raw.get("executed")
            q4_res = q4_moe_raw.get("resident_bytes")
            if (
                type(q4_exec) is int and 0 <= q4_exec <= ((1 << 53) - 1)
                and type(q4_res) is int and 0 <= q4_res <= ((1 << 53) - 1)
            ):
                decode_parts.append(
                    "q4_moe=%s(exec=%s,res_bytes=%s)" % (q4_state, q4_exec, q4_res)
                )
        est_raw = si_decode_raw.get("batch_planner_estimator")
        if isinstance(est_raw, Mapping):
            est_total = est_raw.get("estimator_total_samples")
            est_dec = est_raw.get("estimator_decode_samples")
            est_mix = est_raw.get("estimator_mixed_samples")
            est_last_f = _clean_doctor_estimator_ms(
                est_raw.get("estimator_last_observed_ms")
            )
            if (
                type(est_total) is int and 0 <= est_total <= _DOCTOR_SAFE_INT_MAX
                and type(est_dec) is int and 0 <= est_dec <= _DOCTOR_SAFE_INT_MAX
                and type(est_mix) is int and 0 <= est_mix <= _DOCTOR_SAFE_INT_MAX
                and est_last_f is not None
            ):
                est_fields = [
                    "dec=%s" % est_dec,
                    "mix=%s" % est_mix,
                    "last_ms=%.2f" % est_last_f,
                ]
                cost_fields_ok = True
                for raw_key, short_key in (
                    ("estimator_base_ms", "base_ms"),
                    ("estimator_ms_per_decode_token", "dec_tok_ms"),
                    ("estimator_ms_per_kv_ktoken", "kv_ktok_ms"),
                ):
                    if raw_key in est_raw and est_raw[raw_key] is not None:
                        coeff = _clean_doctor_estimator_ms(est_raw[raw_key])
                        if coeff is None:
                            cost_fields_ok = False
                            break
                        est_fields.append("%s=%.2f" % (short_key, coeff))
                if cost_fields_ok:
                    decode_parts.append(
                        "estimator=%s(%s)" % (est_total, ",".join(est_fields))
                    )
            if "spec_batch_suspends" in est_raw and est_raw["spec_batch_suspends"] is not None:
                suspends = est_raw["spec_batch_suspends"]
                ok_react, reactivations = _read_doctor_safe_int_alias(
                    est_raw, "spec_reactivations", "spec_reactivation_count"
                )
                ok_perm, perm_disabled = _read_doctor_safe_int_alias(
                    est_raw,
                    "spec_permanently_disabled_slots",
                    "spec_permanently_disabled",
                )
                ok_low, max_low_steps = _read_doctor_safe_int_alias(
                    est_raw,
                    "spec_max_low_concurrency_steps",
                    "spec_low_concurrency_steps",
                )
                raw_reason = est_raw.get("spec_last_suspend_reason")
                reason_ok = raw_reason is None or (
                    type(raw_reason) is str and raw_reason in SPEC_SUSPEND_REASONS
                )
                if (
                    type(suspends) is int
                    and 0 <= suspends <= _DOCTOR_SAFE_INT_MAX
                    and ok_react
                    and ok_perm
                    and ok_low
                    and reason_ok
                ):
                    reason_str = raw_reason if type(raw_reason) is str else "none"
                    decode_parts.append(
                        "spec_transitions=suspends=%s,reactivations=%s,"
                        "perm_disabled=%s,max_low_steps=%s,reason=%s"
                        % (
                            suspends,
                            reactivations,
                            perm_disabled,
                            max_low_steps,
                            reason_str,
                        )
                    )
        spec_gate_raw = si_decode_raw.get("concurrent_spec_cost_gate")
        if isinstance(spec_gate_raw, Mapping):
            plain_ms_raw = spec_gate_raw.get("plain_ms_per_tok_ema")
            spec_ms_raw = spec_gate_raw.get("spec_ms_per_tok_ema")
            plain_n = spec_gate_raw.get("plain_samples")
            spec_n = spec_gate_raw.get("spec_samples")
            trips = spec_gate_raw.get("regression_trips")
            cooldown = spec_gate_raw.get("cooldown_remaining")
            regressed = spec_gate_raw.get("regressed")
            plain_ms: float | None = None
            spec_ms: float | None = None
            for idx, val in enumerate((plain_ms_raw, spec_ms_raw)):
                if not isinstance(val, bool) and isinstance(val, (int, float)):
                    try:
                        cand = float(val)
                    except OverflowError:
                        cand = math.inf
                    if math.isfinite(cand) and cand >= 0.0:
                        norm = 0.0 if cand == 0.0 else cand
                        if idx == 0:
                            plain_ms = norm
                        else:
                            spec_ms = norm
            if (
                plain_ms is not None
                and spec_ms is not None
                and type(plain_n) is int and 0 <= plain_n <= 4_294_967_295
                and type(spec_n) is int and 0 <= spec_n <= 4_294_967_295
                and type(trips) is int and 0 <= trips <= 4_294_967_295
                and type(cooldown) is int and 0 <= cooldown <= 4_294_967_295
                and type(regressed) is bool
            ):
                decode_parts.append(
                    "spec_gate=%s(plain=%.2fms/%s,spec=%.2fms/%s,trips=%s,cd=%s)"
                    % (
                        "regressed" if regressed else "ok",
                        plain_ms,
                        plain_n,
                        spec_ms,
                        spec_n,
                        trips,
                        cooldown,
                    )
                )
        if decode_parts:
            lines.append("  SI Decode: " + " ".join(decode_parts))
    posture_raw = summary.get("si_tool_calling_posture")
    if isinstance(posture_raw, Mapping):
        posture_parts: list[str] = []
        mode_val = posture_raw.get("mode")
        if isinstance(mode_val, str) and mode_val:
            posture_parts.append("mode=%s" % mode_val)
        grammar_val = posture_raw.get("structured_grammar")
        if type(grammar_val) is bool:
            posture_parts.append("structured_grammar=%s" % grammar_val)
        if posture_parts:
            lines.append("  SI Tool Posture: " + " ".join(posture_parts))
    pressure_raw = summary.get("fleet_pressure")
    if isinstance(pressure_raw, Mapping):
        pressure_parts = [
            "%s=%s" % (key, val)
            for key, val in sorted(pressure_raw.items())
            if isinstance(key, str) and type(val) is int and val >= 0
        ]
        if pressure_parts:
            lines.append("  Fleet Pressure: " + " ".join(pressure_parts))
    return "\n".join(_scrub_doctor_text(line) for line in lines)


def format_cpu_playground_readiness(
    report: Mapping[str, object],
    *,
    as_json: bool = False,
) -> str:
    """Render a scrubbed, content-free CPU playground zero-GPU readiness report."""
    if as_json:
        safe_payload = scrub_doctor_payload(dict(report))
        return json.dumps(safe_payload, sort_keys=True, ensure_ascii=True, allow_nan=False)
    lines = [
        "CPU playground readiness: verdict=%s status=%s source=%s"
        % (
            report.get("coexistence_verdict", "unknown"),
            report.get("status", "unknown"),
            report.get("source", "none"),
        ),
        "  ready=%s cpu_only_policy=%s gpu_spilled=%s zero_gpu_safe=%s resident_models=%s"
        % (
            report.get("ready"),
            report.get("cpu_only_policy"),
            report.get("gpu_spilled"),
            report.get("zero_gpu_safe"),
            report.get("resident_models"),
        ),
    ]
    extras: list[str] = []
    cplm_ptr = report.get("cplm_max_pointer_key_bytes")
    if type(cplm_ptr) is int and 0 <= cplm_ptr <= ((1 << 53) - 1):
        extras.append("cplm_ptr_bytes=%s" % (cplm_ptr,))
    cplm_res = report.get("cplm_resident_payload_bytes")
    if type(cplm_res) is int and 0 <= cplm_res <= ((1 << 53) - 1):
        extras.append("cplm_lex_bytes=%s" % (cplm_res,))
    q4_raw = report.get("fused_q4_cpu_moe_swiglu")
    if isinstance(q4_raw, Mapping):
        q4_state = "on" if q4_raw.get("effective") is True else "off"
        q4_exec = q4_raw.get("executed")
        q4_res = q4_raw.get("resident_bytes")
        if (
            type(q4_exec) is int and 0 <= q4_exec <= ((1 << 53) - 1)
            and type(q4_res) is int and 0 <= q4_res <= ((1 << 53) - 1)
        ):
            extras.append("q4_moe=%s(exec=%s,res_bytes=%s)" % (q4_state, q4_exec, q4_res))
    if extras:
        lines.append("  " + " ".join(extras))
    return "\n".join(_scrub_doctor_text(line) for line in lines)


__all__ = [
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_SKIPPED",
    "STATUS_WARN",
    "collect_fix_hints",
    "format_cpu_playground_readiness",
    "format_reprompt_prediction_doctor_summary",
    "redact_report",
    "render_fix_hints",
    "render_report",
    "rollup_status",
    "scrub_doctor_payload",
]
