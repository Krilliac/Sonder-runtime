"""Pure presentation and rollup policy for the packaged doctor boundary."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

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


__all__ = [
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_SKIPPED",
    "STATUS_WARN",
    "collect_fix_hints",
    "redact_report",
    "render_fix_hints",
    "render_report",
    "rollup_status",
]
