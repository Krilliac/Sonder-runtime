"""Content-free, RecipeScope-aware prediction & RePrompt status builder.

Pure application module: zero adapter imports, zero filesystem reads, zero
network probes, zero device APIs, zero ``mmap``.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from sonder_runtime.domain.security.redaction import (
    MAX_WALK_DEPTH,
    MAX_WALK_ITEMS,
    SENSITIVE_KEY,
    redact_text,
)

PREDICTION_REPROMPT_STATUS_SCHEMA = "sonder.runtime.prediction_reprompt_status/1"
W2_BUNDLE_LINK_SCHEMA = "orrery_w2_repack_bundle_link_v1"
KV_PREFIX_INSPECT_RECEIPT_SCHEMA = "sonder.inference.kv_prefix_inspect_receipt/1"
W2_REPACK_PLAN_RECEIPT_SCHEMA = "sonder.inference.w2_repack_plan_receipt/1"

_JS_MAX_SAFE_INT = (1 << 53) - 1
_HEX_LOWER = frozenset("0123456789abcdef")
_KV_INSPECT_MAX_DFT_BYTES = 8 * 1024 * 1024
_KV_INSPECT_MAX_MTP_LEN = 65536
_W2_PLAN_MAX_BLOCKS = 16_777_216
_W2_PLAN_REASON_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
_KV_INSPECT_KEYS = frozenset({
    "schema",
    "found",
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "soft_lease_active",
    "pin_count",
    "pinned_entries",
})
_KV_INSPECT_INT_KEYS = (
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "pin_count",
    "pinned_entries",
)
_KV_INSPECT_ZERO_ON_MISS_KEYS = (
    "payload_bytes",
    "dft_state_blob_bytes",
    "mtp_pending_h_len",
    "token_count",
    "reuse_count",
    "pin_count",
)
_W2_PLAN_KEYS = frozenset({
    "schema",
    "format",
    "blocks",
    "had32_groups",
    "execution_tier",
    "meets_2048_floor",
    "igpu_isolated_verified",
    "training_active",
    "estimated_ccd1_us",
    "estimated_igpu_us",
    "reason",
})

_ALLOWED_PREDICTION_STATUS = frozenset({"ok", "unauthorized_scope", "unbound", "disabled"})
_ALLOWED_KV_STATUS = frozenset({"ok", "unauthorized_scope", "unbound", "owner_thread_unavailable"})
_ALLOWED_LEASE_STATES = frozenset({"pinned", "idle", "revoked", "masked"})
_ALLOWED_REPROMPT_STATUS = frozenset({"ok", "unauthorized_scope", "unbound"})
_ALLOWED_W2_STATUS = frozenset({"verified", "unlinked", "invalid", "unconfigured"})
_ALLOWED_W2_FORMATS = frozenset({"pq2_0", "q4_0"})
_ALLOWED_W2_TIERS = frozenset({"CPU_CCD1_AVX2", "IGPU_RDNA2_AUX"})

SPEC_SUSPEND_REASONS: frozenset[str] = frozenset({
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
_NON_SECRET_NUMERIC_METRIC_KEYS: frozenset[str] = frozenset({
    "estimator_ms_per_decode_token",
})

_URL_RE = re.compile(r"(?i)\b(?:https?|ftp|file|ssh|ws|wss)://[^\s\"'<>]*")
_WIN_PATH_RE = re.compile(r"(?i)[A-Za-z]:[\\/][^\s\"'<>]*")
_POSIX_PATH_RE = re.compile(r"(?:^|(?<=[^A-Za-z0-9_]))/(?:[A-Za-z0-9._-]+/){2,}[A-Za-z0-9._-]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+(?!\[redacted\])[A-Za-z0-9._~+/=-]{8,}")
_BASIC_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/]{12,}={0,2}\b")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_SECRET_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r")"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)\s*[:=]\s*[^\s,;\"']+"
)


def _scrub_line(value: object, *, limit: int = 400) -> str:
    """Strip control/format chars, URLs, raw filesystem paths, and secret tokens."""
    raw = str(value if value is not None else "")
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Zl", "Zp") else ch
        for ch in raw
        if ch != "\u034f" and unicodedata.category(ch) not in ("Cc", "Cf")
    )
    cleaned = _PEM_RE.sub("[redacted-key]", cleaned)
    cleaned = _JWT_RE.sub("[redacted-token]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _BASIC_RE.sub("Basic [redacted]", cleaned)
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _WIN_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _POSIX_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("[redacted-token]", cleaned)
    cleaned = _KV_SECRET_RE.sub("[redacted-secret]", cleaned)
    return " ".join(cleaned.split())[:limit]


_GLUED_HIGH_SPECIFICITY_SECRET_RE = re.compile(
    r"(?:sk-(?:proj|ant|live|test)-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35})"
)
_CSI_PROTECTED_PREFIXES = (
    "sk-", "ghp_", "glpat-", "github_pat_", "akia", "aiza",
    "bearer ", "basic ", "http://", "https://",
)


def _redact_secrets_urls_paths(s: str) -> str:
    out = redact_text(s, secret_values=())
    out = _GLUED_HIGH_SPECIFICITY_SECRET_RE.sub("[REDACTED]", out)
    out = _URL_RE.sub("[redacted-url]", out)
    out = _WIN_PATH_RE.sub("[redacted-path]", out)
    out = _POSIX_PATH_RE.sub("[redacted-path]", out)
    return out


def _strip_ansi_and_controls(raw: str, *, escape_sentinel: str = "") -> str:
    """Strip arbitrary-length ANSI escapes and control/format chars in a single O(n) pass."""
    n = len(raw)
    out: list[str] = []
    i = 0
    while i < n:
        ch = raw[i]
        if ch == "\x1b":
            if i + 1 < n and raw[i + 1] == "[":
                j = i + 2
                while j < n and 0x30 <= ord(raw[j]) <= 0x3F:
                    j += 1
                while j < n and 0x20 <= ord(raw[j]) <= 0x2F:
                    j += 1
                if j < n and 0x40 <= ord(raw[j]) <= 0x7E:
                    if raw[j : j + 12].lower().startswith(_CSI_PROTECTED_PREFIXES):
                        if escape_sentinel:
                            out.append(escape_sentinel)
                        i = j
                    else:
                        if escape_sentinel:
                            out.append(escape_sentinel)
                        i = j + 1
                else:
                    if escape_sentinel:
                        out.append(escape_sentinel)
                    i = j
                continue
            if i + 1 < n and raw[i + 1] == "]":
                j = i + 2
                while j < n and raw[j] != "\x07" and raw[j] != "\x1b":
                    j += 1
                if escape_sentinel:
                    out.append(escape_sentinel)
                if j < n and raw[j] == "\x07":
                    i = j + 1
                elif j + 1 < n and raw[j] == "\x1b" and raw[j + 1] == "\\":
                    i = j + 2
                else:
                    i = j
                continue
            if i + 1 < n and 0x40 <= ord(raw[i + 1]) <= 0x5F:
                if escape_sentinel:
                    out.append(escape_sentinel)
                i += 2
                continue
            if escape_sentinel:
                out.append(escape_sentinel)
            i += 1
            continue
        if ch == "\r":
            out.append(" ")
            i += 2 if (i + 1 < n and raw[i + 1] == "\n") else 1
            continue
        if ch in ("\n", "\t"):
            out.append(" ")
            i += 1
            continue
        cat = unicodedata.category(ch)
        if cat in ("Zl", "Zp"):
            out.append(" ")
        elif ch == "\u034f" or cat == "Cf":
            pass
        elif cat == "Cc":
            if escape_sentinel:
                out.append(escape_sentinel)
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def scrub_doctor_text(text: str) -> str:
    """Redact credentials, URLs, raw paths, and ANSI/control chars from diagnostic text."""
    # Stage 1: Strip ANSI/Cc to NUL boundary sentinels (\W) and Cf to "" (before any [REDACTED] markers exist).
    staged = _strip_ansi_and_controls(text, escape_sentinel="\x00")
    # Stage 2: Redact secrets/URLs/paths with NUL acting as a non-word boundary.
    redacted_spaced = _redact_secrets_urls_paths(staged)
    # Stage 3: Collapse NUL sentinels to "" (reassembling tokens split internally by ANSI escapes).
    collapsed = redacted_spaced.replace("\x00", "")
    # Stage 4: Second redaction pass over reassembled text (zero CSI stripping ever runs on '[REDACTED]'!).
    return _redact_secrets_urls_paths(collapsed)


MAX_SCRUB_DEPTH = MAX_WALK_DEPTH
MAX_SCRUB_ITEMS = MAX_WALK_ITEMS
_REDACTED_PLACEHOLDERS = frozenset({
    "[redacted-secret]",
    "[redacted]",
    "[redacted-token]",
    "[redacted-key]",
})


_EXTRA_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:.*[_-]|.*(?-i:[a-z0-9](?=[A-Z])|[A-Z](?=[A-Z][a-z])))?"
    r"(?:secret[_-]?access[_-]?key|passphrase|signing[_-]?key|"
    r"encryption[_-]?key|master[_-]?key|access[_-]?key|auth[_-]?key)$"
)


def _is_sensitive_secret_key(key: str) -> bool:
    """Return True when a mapping key names a secret-bearing field (canonical SENSITIVE_KEY + extras)."""
    norm = key.strip()
    if not norm:
        return False
    return (
        SENSITIVE_KEY.match(norm) is not None
        or _EXTRA_SENSITIVE_KEY_RE.match(norm) is not None
    )


def _redact_doctor_secret_leaf(value: Any) -> Any:
    """Redact a non-container value under a sensitive key (matches ``redaction._redact_secret_leaf``)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() in _REDACTED_PLACEHOLDERS:
            return value
        return "[redacted-secret]"
    if isinstance(value, (bytes, bytearray)) and not value:
        return value
    return "[redacted-secret]"


def _scrub_doctor_payload_inner(
    value: Any,
    *,
    redact_strings: bool,
    depth: int,
    budget: list[int],
) -> Any:
    budget[0] -= 1
    if depth > MAX_SCRUB_DEPTH or budget[0] < 0:
        return "[redacted-secret]"
    if redact_strings and not isinstance(value, (Mapping, list, tuple)):
        return _redact_doctor_secret_leaf(value)
    if isinstance(value, str):
        return scrub_doctor_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if budget[0] < 0:
                return "[redacted-secret]"
            raw_key = str(k)
            safe_key = scrub_doctor_text(raw_key)
            is_non_secret_metric = (
                not redact_strings
                and raw_key.strip().lower() in _NON_SECRET_NUMERIC_METRIC_KEYS
                and not isinstance(v, bool)
                and isinstance(v, (int, float))
                and math.isfinite(v)
            )
            child_redact = redact_strings or (
                not is_non_secret_metric and _is_sensitive_secret_key(raw_key)
            )
            if is_non_secret_metric:
                out[safe_key] = int(v) if type(v) is int else float(v)
            elif child_redact and not isinstance(v, (Mapping, list, tuple)):
                budget[0] -= 1
                if budget[0] < 0:
                    return "[redacted-secret]"
                out[safe_key] = _redact_doctor_secret_leaf(v)
            else:
                out[safe_key] = _scrub_doctor_payload_inner(
                    v,
                    redact_strings=child_redact,
                    depth=depth + 1,
                    budget=budget,
                )
        return out
    if isinstance(value, list):
        items: list[Any] = []
        for item in value:
            if budget[0] < 0:
                return "[redacted-secret]"
            items.append(
                _scrub_doctor_payload_inner(
                    item,
                    redact_strings=redact_strings,
                    depth=depth + 1,
                    budget=budget,
                )
            )
        return items
    if isinstance(value, tuple):
        t_items: list[Any] = []
        for item in value:
            if budget[0] < 0:
                return "[redacted-secret]"
            t_items.append(
                _scrub_doctor_payload_inner(
                    item,
                    redact_strings=redact_strings,
                    depth=depth + 1,
                    budget=budget,
                )
            )
        return t_items
    return value


def scrub_doctor_payload(value: Any) -> Any:
    """Recursively scrub mapping keys, secret-keyed values, and string leaves in a diagnostic payload."""
    return _scrub_doctor_payload_inner(
        value,
        redact_strings=False,
        depth=0,
        budget=[MAX_SCRUB_ITEMS],
    )


def _safe_nonneg_int(
    value: object,
    *,
    ceiling: int = _JS_MAX_SAFE_INT,
    clamp: bool = False,
) -> int:
    if type(value) is int and value >= 0:
        if value <= ceiling:
            return value
        return ceiling if clamp else 0
    return 0


def _opt_unit_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return max(0.0, min(1.0, fval))


def _exact_hex12(value: object) -> str | None:
    if isinstance(value, str) and value.isascii() and len(value) >= 12:
        lower = value[:12].lower()
        if _HEX_LOWER.issuperset(lower) and _HEX_LOWER.issuperset(value.lower()):
            return lower
    return None


def _masked_prediction() -> dict[str, object]:
    return {
        "status": "unauthorized_scope",
        "authorized": False,
        "p6_passive_enabled": False,
        "total_observations": 0,
        "top1_hits": 0,
        "top1_misses": 0,
        "stale_revokes": 0,
        "hit_rate": None,
        "p4_armed": False,
        "p4_wilson_lcb": None,
    }


def _masked_kv_prefix_hook() -> dict[str, object]:
    return {
        "status": "unauthorized_scope",
        "lease_state": "masked",
        "active_generation": 0,
        "revocations_emitted": 0,
        "revocations_http_200": 0,
        "revocations_failed": 0,
        "last_revoke_generation": 0,
        "fdr_upper_bound": None,
        "scope_sha256_prefix": None,
    }


def _masked_reprompt_hooks() -> dict[str, object]:
    return {
        "status": "unauthorized_scope",
        "active_watches": 0,
        "pending_wakeups": 0,
        "delivered_wakeups": 0,
        "expired_watches": 0,
        "task_dag_nodes": 0,
        "recipe_count": 0,
        "dispatched_hooks": 0,
    }


def _normalize_prediction(
    raw: Mapping[str, object] | None,
    *,
    authorized_scope_ok: bool,
) -> dict[str, object]:
    if not authorized_scope_ok:
        return _masked_prediction()
    if not isinstance(raw, Mapping):
        return {
            "status": "unbound",
            "authorized": True,
            "p6_passive_enabled": False,
            "total_observations": 0,
            "top1_hits": 0,
            "top1_misses": 0,
            "stale_revokes": 0,
            "hit_rate": None,
            "p4_armed": False,
            "p4_wilson_lcb": None,
        }
    status_raw = str(raw.get("status") or "unbound").strip()
    status = status_raw if status_raw in _ALLOWED_PREDICTION_STATUS else "unbound"
    if status == "unauthorized_scope":
        status = "unbound"
    total = _safe_nonneg_int(raw.get("total_observations"))
    hits = min(_safe_nonneg_int(raw.get("top1_hits")), total)
    misses = min(_safe_nonneg_int(raw.get("top1_misses")), total - hits)
    stale = _safe_nonneg_int(raw.get("stale_revokes"))
    if total == 0:
        hit_rate: float | None = None
    else:
        provided_rate = _opt_unit_float(raw.get("hit_rate"))
        hit_rate = provided_rate if provided_rate is not None else (hits / total)
    lcb = _opt_unit_float(raw.get("p4_wilson_lcb"))
    if lcb is None:
        lcb = _opt_unit_float(raw.get("lower_bound"))
    return {
        "status": status,
        "authorized": True,
        "p6_passive_enabled": raw.get("p6_passive_enabled") is True,
        "total_observations": total,
        "top1_hits": hits,
        "top1_misses": misses,
        "stale_revokes": stale,
        "hit_rate": hit_rate,
        "p4_armed": raw.get("p4_armed") is True,
        "p4_wilson_lcb": lcb,
    }


def _normalize_kv_prefix_hook(
    raw: Mapping[str, object] | None,
    *,
    authorized_scope_ok: bool,
    p4_wilson_lcb: float | None,
) -> dict[str, object]:
    if not authorized_scope_ok:
        return _masked_kv_prefix_hook()
    if not isinstance(raw, Mapping):
        fdr_default = max(0.0, min(1.0, 1.0 - p4_wilson_lcb)) if p4_wilson_lcb is not None else None
        return {
            "status": "unbound",
            "lease_state": "idle",
            "active_generation": 0,
            "revocations_emitted": 0,
            "revocations_http_200": 0,
            "revocations_failed": 0,
            "last_revoke_generation": 0,
            "fdr_upper_bound": fdr_default,
            "scope_sha256_prefix": None,
        }
    status_raw = str(raw.get("status") or "unbound").strip()
    status = status_raw if status_raw in _ALLOWED_KV_STATUS else "unbound"
    if status == "unauthorized_scope":
        status = "unbound"
    lease_raw = str(raw.get("lease_state") or "idle").strip()
    lease_state = lease_raw if (lease_raw in _ALLOWED_LEASE_STATES and lease_raw != "masked") else "idle"
    active_gen = _safe_nonneg_int(raw.get("active_generation"))
    emitted = _safe_nonneg_int(raw.get("revocations_emitted"))
    http_200 = min(_safe_nonneg_int(raw.get("revocations_http_200")), emitted)
    failed = min(_safe_nonneg_int(raw.get("revocations_failed")), emitted - http_200)
    last_gen = _safe_nonneg_int(raw.get("last_revoke_generation"))
    if emitted == 0:
        last_gen = 0
    elif last_gen == 0:
        # Inconsistent emit counter without a generation >= 1: fail safe to zero.
        emitted = 0
        http_200 = 0
        failed = 0
        last_gen = 0
    fdr = _opt_unit_float(raw.get("fdr_upper_bound"))
    if p4_wilson_lcb is not None and (fdr is None or abs((p4_wilson_lcb + fdr) - 1.0) > 1e-6):
        fdr = round(max(0.0, min(1.0, 1.0 - p4_wilson_lcb)), 6)
    scope_prefix = _exact_hex12(raw.get("scope_sha256_prefix"))
    return {
        "status": status,
        "lease_state": lease_state,
        "active_generation": active_gen,
        "revocations_emitted": emitted,
        "revocations_http_200": http_200,
        "revocations_failed": failed,
        "last_revoke_generation": last_gen,
        "fdr_upper_bound": fdr,
        "scope_sha256_prefix": scope_prefix,
    }


def _normalize_reprompt_hooks(
    raw: Mapping[str, object] | None,
    *,
    authorized_scope_ok: bool,
) -> dict[str, object]:
    if not authorized_scope_ok:
        return _masked_reprompt_hooks()
    if not isinstance(raw, Mapping):
        return {
            "status": "unbound",
            "active_watches": 0,
            "pending_wakeups": 0,
            "delivered_wakeups": 0,
            "expired_watches": 0,
            "task_dag_nodes": 0,
            "recipe_count": 0,
            "dispatched_hooks": 0,
        }
    status_raw = str(raw.get("status") or "unbound").strip()
    status = status_raw if status_raw in _ALLOWED_REPROMPT_STATUS else "unbound"
    if status == "unauthorized_scope":
        status = "unbound"
    return {
        "status": status,
        "active_watches": _safe_nonneg_int(raw.get("active_watches"), ceiling=64, clamp=True),
        "pending_wakeups": _safe_nonneg_int(raw.get("pending_wakeups"), ceiling=64, clamp=True),
        "delivered_wakeups": _safe_nonneg_int(raw.get("delivered_wakeups")),
        "expired_watches": _safe_nonneg_int(raw.get("expired_watches")),
        "task_dag_nodes": _safe_nonneg_int(raw.get("task_dag_nodes")),
        "recipe_count": _safe_nonneg_int(raw.get("recipe_count")),
        "dispatched_hooks": _safe_nonneg_int(raw.get("dispatched_hooks")),
    }


def _normalize_w2_bundle(raw: Mapping[str, object] | None) -> dict[str, object] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        return {
            "status": "invalid",
            "schema": None,
            "format": None,
            "blocks": 0,
            "had32_groups": 0,
            "wire_bytes": 0,
            "execution_tier": None,
        }
    status_raw = str(raw.get("status") or "unconfigured").strip()
    status = status_raw if status_raw in _ALLOWED_W2_STATUS else "invalid"
    schema_raw = raw.get("schema")
    schema = schema_raw if schema_raw == W2_BUNDLE_LINK_SCHEMA else None
    fmt_raw = raw.get("format")
    fmt = fmt_raw if isinstance(fmt_raw, str) and fmt_raw in _ALLOWED_W2_FORMATS else None
    blocks = _safe_nonneg_int(raw.get("blocks"))
    had32_groups = _safe_nonneg_int(raw.get("had32_groups"))
    wire_bytes = _safe_nonneg_int(raw.get("wire_bytes"))
    tier_raw = raw.get("execution_tier")
    raw_tier_valid = isinstance(tier_raw, str) and tier_raw in _ALLOWED_W2_TIERS
    if status == "verified":
        expected_groups = blocks * 4 if fmt == "pq2_0" else (blocks if fmt == "q4_0" else -1)
        expected_wire = blocks * 34 if fmt == "pq2_0" else (blocks * 18 if fmt == "q4_0" else -1)
        if (
            schema != W2_BUNDLE_LINK_SCHEMA
            or fmt not in ("pq2_0", "q4_0")
            or had32_groups != expected_groups
            or wire_bytes != expected_wire
            or not raw_tier_valid
            or (had32_groups < 2048 and tier_raw != "CPU_CCD1_AVX2")
        ):
            status = "invalid"
    if raw_tier_valid:
        assert isinstance(tier_raw, str)
        execution_tier: str | None = "CPU_CCD1_AVX2" if had32_groups < 2048 else tier_raw
    else:
        execution_tier = None
    return {
        "status": status,
        "schema": schema,
        "format": fmt,
        "blocks": blocks,
        "had32_groups": had32_groups,
        "wire_bytes": wire_bytes,
        "execution_tier": execution_tier,
    }


def _build_headline(
    *,
    authorized_scope_ok: bool,
    prediction: Mapping[str, object],
    kv_prefix_hook: Mapping[str, object],
    reprompt_hooks: Mapping[str, object],
    w2_bundle: Mapping[str, object] | None,
) -> str:
    if not authorized_scope_ok:
        return _scrub_line(
            "Prediction, KV prefix hook, and RePrompt status are masked for this scope.",
            limit=400,
        )
    pred_part = (
        f"Prediction {prediction['status']} "
        f"(obs={prediction['total_observations']}, p4_armed={prediction['p4_armed']})"
    )
    kv_part = (
        f"KV hook {kv_prefix_hook['status']} "
        f"(lease={kv_prefix_hook['lease_state']}, revokes={kv_prefix_hook['revocations_emitted']})"
    )
    rp_part = (
        f"RePrompt {reprompt_hooks['status']} "
        f"(watches={reprompt_hooks['active_watches']}, pending={reprompt_hooks['pending_wakeups']})"
    )
    if w2_bundle is None:
        w2_part = "W2 bundle unconfigured."
    else:
        tier = w2_bundle.get("execution_tier") or "none"
        w2_part = f"W2 bundle {w2_bundle['status']} (tier={tier})."
    return _scrub_line(f"{pred_part}; {kv_part}; {rp_part}; {w2_part}", limit=400)


def _derive_authorized_scope_ok(
    *,
    authorized_scope_ok: bool | None,
    prediction: Mapping[str, object] | None,
    kv_prefix_hook: Mapping[str, object] | None,
    reprompt_hooks: Mapping[str, object] | None,
) -> bool:
    if authorized_scope_ok is False:
        return False
    for section in (prediction, kv_prefix_hook, reprompt_hooks):
        if isinstance(section, Mapping):
            if section.get("authorized") is False:
                return False
            if section.get("status") == "unauthorized_scope":
                return False
    return True


def _is_valid_nonneg_us(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    return math.isfinite(fval) and fval >= 0.0


def normalize_kv_hint_inspect(raw: Mapping[str, object] | None) -> dict[str, object] | None:
    """Validate and copy a closed 10-key ``sonder.inference.kv_prefix_inspect_receipt/1`` payload."""
    if not isinstance(raw, Mapping) or set(raw.keys()) != _KV_INSPECT_KEYS:
        return None
    if raw.get("schema") != KV_PREFIX_INSPECT_RECEIPT_SCHEMA:
        return None
    found = raw.get("found")
    soft_lease = raw.get("soft_lease_active")
    if type(found) is not bool or type(soft_lease) is not bool:
        return None
    ints: dict[str, int] = {}
    for key in _KV_INSPECT_INT_KEYS:
        val = raw.get(key)
        if type(val) is not int or not (0 <= val <= _JS_MAX_SAFE_INT):
            return None
        ints[key] = val
    if ints["dft_state_blob_bytes"] > _KV_INSPECT_MAX_DFT_BYTES:
        return None
    if ints["mtp_pending_h_len"] > _KV_INSPECT_MAX_MTP_LEN:
        return None
    if ints["dft_state_blob_bytes"] + ints["mtp_pending_h_len"] * 4 > ints["payload_bytes"]:
        return None
    if not found and (soft_lease or any(ints[k] != 0 for k in _KV_INSPECT_ZERO_ON_MISS_KEYS)):
        return None
    return {
        "schema": KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
        "found": found,
        "payload_bytes": ints["payload_bytes"],
        "dft_state_blob_bytes": ints["dft_state_blob_bytes"],
        "mtp_pending_h_len": ints["mtp_pending_h_len"],
        "token_count": ints["token_count"],
        "reuse_count": ints["reuse_count"],
        "soft_lease_active": soft_lease,
        "pin_count": ints["pin_count"],
        "pinned_entries": ints["pinned_entries"],
    }


def normalize_w2_tier_plan(raw: Mapping[str, object] | None) -> dict[str, object] | None:
    """Validate and copy a closed 11-key ``sonder.inference.w2_repack_plan_receipt/1`` payload."""
    if not isinstance(raw, Mapping) or set(raw.keys()) != _W2_PLAN_KEYS:
        return None
    if raw.get("schema") != W2_REPACK_PLAN_RECEIPT_SCHEMA:
        return None
    fmt = raw.get("format")
    if fmt not in _ALLOWED_W2_FORMATS:
        return None
    blocks = raw.get("blocks")
    had32_groups = raw.get("had32_groups")
    if type(blocks) is not int or not (0 <= blocks <= _W2_PLAN_MAX_BLOCKS):
        return None
    expected_groups = blocks * 4 if fmt == "pq2_0" else blocks
    if type(had32_groups) is not int or had32_groups != expected_groups:
        return None
    tier = raw.get("execution_tier")
    if tier not in _ALLOWED_W2_TIERS:
        return None
    meets_floor = raw.get("meets_2048_floor")
    igpu_verified = raw.get("igpu_isolated_verified")
    training_active = raw.get("training_active")
    if (
        type(meets_floor) is not bool
        or type(igpu_verified) is not bool
        or type(training_active) is not bool
    ):
        return None
    if meets_floor != (had32_groups >= 2048):
        return None
    if (training_active or not meets_floor or not igpu_verified) and tier != "CPU_CCD1_AVX2":
        return None
    est_ccd1 = raw.get("estimated_ccd1_us")
    est_igpu = raw.get("estimated_igpu_us")
    if not _is_valid_nonneg_us(est_ccd1) or not _is_valid_nonneg_us(est_igpu):
        return None
    assert isinstance(est_ccd1, (int, float)) and isinstance(est_igpu, (int, float))
    reason = raw.get("reason")
    if (
        not isinstance(reason, str)
        or not _W2_PLAN_REASON_RE.fullmatch(reason)
        or _SECRET_TOKEN_RE.search(reason) is not None
    ):
        return None
    return {
        "schema": W2_REPACK_PLAN_RECEIPT_SCHEMA,
        "format": fmt,
        "blocks": blocks,
        "had32_groups": had32_groups,
        "execution_tier": tier,
        "meets_2048_floor": meets_floor,
        "igpu_isolated_verified": igpu_verified,
        "training_active": training_active,
        "estimated_ccd1_us": float(est_ccd1),
        "estimated_igpu_us": float(est_igpu),
        "reason": reason,
    }


def build_prediction_reprompt_status(
    *,
    authorized_scope_ok: bool | None = None,
    prediction: Mapping[str, object] | None = None,
    kv_prefix_hook: Mapping[str, object] | None = None,
    reprompt_hooks: Mapping[str, object] | None = None,
    w2_bundle: Mapping[str, object] | None = None,
    headline: str | None = None,
    kv_hint_inspect: Mapping[str, object] | None = None,
    w2_tier_plan: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Assemble a closed, content-free ``sonder.runtime.prediction_reprompt_status/1`` payload."""
    auth_ok = _derive_authorized_scope_ok(
        authorized_scope_ok=authorized_scope_ok,
        prediction=prediction,
        kv_prefix_hook=kv_prefix_hook,
        reprompt_hooks=reprompt_hooks,
    )
    norm_pred = _normalize_prediction(prediction, authorized_scope_ok=auth_ok)
    raw_lcb = norm_pred.get("p4_wilson_lcb")
    lcb_float = float(raw_lcb) if isinstance(raw_lcb, float) else None
    norm_kv = _normalize_kv_prefix_hook(
        kv_prefix_hook,
        authorized_scope_ok=auth_ok,
        p4_wilson_lcb=lcb_float,
    )
    norm_rp = _normalize_reprompt_hooks(reprompt_hooks, authorized_scope_ok=auth_ok)
    norm_w2 = _normalize_w2_bundle(w2_bundle)
    safe_headline = (
        _scrub_line(headline, limit=400)
        if headline is not None and str(headline).strip()
        else _build_headline(
            authorized_scope_ok=auth_ok,
            prediction=norm_pred,
            kv_prefix_hook=norm_kv,
            reprompt_hooks=norm_rp,
            w2_bundle=norm_w2,
        )
    )
    payload: dict[str, object] = {
        "schema": PREDICTION_REPROMPT_STATUS_SCHEMA,
        "headline": safe_headline,
        "authorized_scope_ok": auth_ok,
        "prediction": norm_pred,
        "kv_prefix_hook": norm_kv,
        "reprompt_hooks": norm_rp,
        "w2_bundle": norm_w2,
    }
    if auth_ok:
        norm_inspect = normalize_kv_hint_inspect(kv_hint_inspect)
        if norm_inspect is not None:
            payload["kv_hint_inspect"] = norm_inspect
    norm_plan = normalize_w2_tier_plan(w2_tier_plan)
    if norm_plan is not None:
        payload["w2_tier_plan"] = norm_plan
    return payload


def _fmt_pct(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
        return f"{float(value) * 100.0:.2f}%"
    return "n/a"


def format_prediction_reprompt_status(
    report: Mapping[str, object],
    *,
    as_json: bool = False,
) -> str:
    """Render prediction/RePrompt status as canonical JSON or plain-English lines."""
    if as_json:
        return json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False)
    auth_ok = report.get("authorized_scope_ok") is True
    pred = report.get("prediction")
    pred_map = pred if isinstance(pred, Mapping) else {}
    kv = report.get("kv_prefix_hook")
    kv_map = kv if isinstance(kv, Mapping) else {}
    rp = report.get("reprompt_hooks")
    rp_map = rp if isinstance(rp, Mapping) else {}
    w2 = report.get("w2_bundle")

    lines = [_scrub_line(report.get("headline") or "Prediction/RePrompt status unavailable.", limit=400)]
    if not auth_ok:
        lines.append("  Scope: unauthorized_scope (masked; zero cross-scope leakage)")
    else:
        lines.append(
            "  Prediction: status=%s p6_passive=%s obs=%s hits=%s misses=%s stale_revokes=%s "
            "hit_rate=%s p4_armed=%s p4_wilson_lcb=%s"
            % (
                pred_map.get("status"),
                pred_map.get("p6_passive_enabled"),
                pred_map.get("total_observations"),
                pred_map.get("top1_hits"),
                pred_map.get("top1_misses"),
                pred_map.get("stale_revokes"),
                _fmt_pct(pred_map.get("hit_rate")),
                pred_map.get("p4_armed"),
                _fmt_pct(pred_map.get("p4_wilson_lcb")),
            )
        )
        lines.append(
            "  KV Prefix Hook: status=%s lease=%s gen=%s revokes=%s http200=%s failed=%s "
            "last_revoke_gen=%s fdr_ub=%s scope=%s"
            % (
                kv_map.get("status"),
                kv_map.get("lease_state"),
                kv_map.get("active_generation"),
                kv_map.get("revocations_emitted"),
                kv_map.get("revocations_http_200"),
                kv_map.get("revocations_failed"),
                kv_map.get("last_revoke_generation"),
                _fmt_pct(kv_map.get("fdr_upper_bound")),
                kv_map.get("scope_sha256_prefix"),
            )
        )
        lines.append(
            "  RePrompt Hooks: status=%s watches=%s pending=%s delivered=%s expired=%s "
            "dag_nodes=%s recipes=%s dispatched=%s"
            % (
                rp_map.get("status"),
                rp_map.get("active_watches"),
                rp_map.get("pending_wakeups"),
                rp_map.get("delivered_wakeups"),
                rp_map.get("expired_watches"),
                rp_map.get("task_dag_nodes"),
                rp_map.get("recipe_count"),
                rp_map.get("dispatched_hooks"),
            )
        )
    if isinstance(w2, Mapping):
        lines.append(
            "  W2 Bundle: status=%s schema=%s format=%s blocks=%s had32_groups=%s wire_bytes=%s tier=%s"
            % (
                w2.get("status"),
                w2.get("schema"),
                w2.get("format"),
                w2.get("blocks"),
                w2.get("had32_groups"),
                w2.get("wire_bytes"),
                w2.get("execution_tier"),
            )
        )
    else:
        lines.append("  W2 Bundle: unconfigured")
    kv_inspect = report.get("kv_hint_inspect")
    if auth_ok and isinstance(kv_inspect, Mapping):
        lines.append(
            "  KV Hint Inspect: found=%s tokens=%s reuse=%s payload_bytes=%s soft_lease=%s pins=%s/%s"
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
    w2_plan = report.get("w2_tier_plan")
    if isinstance(w2_plan, Mapping):
        lines.append(
            "  W2 Tier Plan: format=%s blocks=%s groups=%s tier=%s floor2048=%s training=%s reason=%s"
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
    return "\n".join(lines)


__all__ = [
    "KV_PREFIX_INSPECT_RECEIPT_SCHEMA",
    "PREDICTION_REPROMPT_STATUS_SCHEMA",
    "W2_BUNDLE_LINK_SCHEMA",
    "W2_REPACK_PLAN_RECEIPT_SCHEMA",
    "build_prediction_reprompt_status",
    "format_prediction_reprompt_status",
    "normalize_kv_hint_inspect",
    "normalize_w2_tier_plan",
    "scrub_doctor_payload",
    "scrub_doctor_text",
]
