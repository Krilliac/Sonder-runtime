"""Pure presentation and rollup policy for the packaged doctor boundary."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sonder_runtime.domain.doctor_status import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_WARN,
)
from sonder_runtime.domain.security.redaction import redact_text

_DOCTOR_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|file|ssh|ws|wss)://[^\s\"'<>]*")
_DOCTOR_WIN_PATH_RE = re.compile(r"(?i)[A-Za-z]:[\\/][^\s\"'<>]*")
_DOCTOR_POSIX_PATH_RE = re.compile(r"(?:^|(?<=[^A-Za-z0-9_]))/(?:[A-Za-z0-9._-]+/){2,}[A-Za-z0-9._-]+")


_SEVERITY = {STATUS_OK: 0, STATUS_SKIPPED: 0, STATUS_WARN: 1, STATUS_FAIL: 2}
_SEVERITY_TO_STATUS = {0: STATUS_OK, 1: STATUS_WARN, 2: STATUS_FAIL}
_MARKS = {
    STATUS_OK: "ok",
    STATUS_WARN: "warn",
    STATUS_FAIL: "FAIL",
    STATUS_SKIPPED: "skip",
}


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


def _scrub_doctor_text(text: str) -> str:
    cleaned = redact_text(text, secret_values=())
    cleaned = _DOCTOR_URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _DOCTOR_WIN_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _DOCTOR_POSIX_PATH_RE.sub("[redacted-path]", cleaned)
    return cleaned


def scrub_doctor_payload(value: Any) -> Any:
    """Recursively scrub all string leaves in a JSON-like doctor payload."""
    if isinstance(value, str):
        return _scrub_doctor_text(value)
    if isinstance(value, Mapping):
        return {str(k): scrub_doctor_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_doctor_payload(item) for item in value]
    if isinstance(value, tuple):
        return [scrub_doctor_payload(item) for item in value]
    return value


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
    return "\n".join(_scrub_doctor_text(line) for line in lines)


__all__ = [
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_SKIPPED",
    "STATUS_WARN",
    "collect_fix_hints",
    "format_reprompt_prediction_doctor_summary",
    "redact_report",
    "render_fix_hints",
    "render_report",
    "rollup_status",
    "scrub_doctor_payload",
]
