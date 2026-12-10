"""Pure receipt safety for durable model-fanout rows.

Fanout answers are returned to the caller and also persisted, so a receipt
row must never retain recognizable credentials, and a claimed receipt must
match the run's immutable target snapshot and scope. Both checks are
explicit-input and side-effect free. Moved from ``server.py`` in the WP1
Three-Hundred-Thirteenth Slice with its behaviour byte-for-byte intact.
"""
from __future__ import annotations

import json
import re

from sonder_runtime.domain.fanout_redaction import redact_prompt_echo
from sonder_runtime.domain.security.redaction import redact_text


def safe_answer(value, prompt):
    """Return receipt-safe model output without retaining obvious credentials.

    Fanout answers are deliberately returned to the caller, but they are also
    durable receipt fields.  A model can repeat a credential from context or
    emit one while demonstrating a configuration snippet, so prompt-echo
    removal alone is not sufficient for that persistence boundary.  Canonical
    credential-format redaction (PEM, JWT, AWS/GitHub/HF keys, Cookie headers,
    URL userinfo, escaped quotes) runs first, followed by the narrow
    receipt-marker pass so existing ``<redacted>`` formatting stays intact.
    """
    rendered = redact_prompt_echo(value, prompt)
    rendered = redact_text(rendered)
    rendered = re.sub(
        r"(?i)\b(?:authorization|proxy-authorization)\s*:\s*"
        r"(?:\[REDACTED\]|(?:(?:bearer|basic)\s+)?[^\s\"',;}\]]+)",
        "Authorization: <redacted>",
        rendered,
    )
    rendered = re.sub(
        r"(?i)\bbearer\s+(?:\[REDACTED\]|[A-Za-z0-9._~+/-]{8,})",
        "Bearer <redacted>",
        rendered,
    )
    # The name may carry an identifier prefix (``OPENAI_API_KEY``,
    # ``aws_secret_access_key``, ``X-Api-Key``) but must end in the credential
    # word, so ``max_tokens`` or ``secretary`` stay readable.
    rendered = re.sub(
        r"(?i)(^|[\s,{])([\"']?[\w-]*(?:password|passwd|secret|token|api[-_]?key|"
        r"access[-_]?key|secret[-_]?key|private[-_]?key|credentials?)[\"']?)"
        r"\s*[:=]\s*(?!<(?:redacted|nested)>)(?:\[REDACTED\]|\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)",
        r"\1\2=<redacted>",
        rendered,
    )
    # Free-standing provider keys (``sk-...``, ``ghp_...``) with no label.
    rendered = re.sub(
        r"\b(?:sk|gh[pousr])[-_][A-Za-z0-9_-]{12,}",
        "<redacted-key>",
        rendered,
    )
    return rendered


def snapshot_allows(run, model, *, is_cloud_model_name):
    """Check a claimed receipt against the run's immutable target contract.

    ``is_cloud_model_name(model)`` classifies the target; it is injected so
    the root delegate keeps the routing classifier's monkeypatch seam.
    """
    try:
        snapshot = json.loads(run.get("models_json") or "[]")
    except (TypeError, ValueError):
        snapshot = []
    selected = {str(name).casefold() for name in snapshot if str(name).strip()}
    if str(model).casefold() not in selected:
        return False
    scope = str(run.get("scope") or "local").casefold()
    cloud = is_cloud_model_name(model)
    return scope in ("all", "available") or (scope == "cloud" and cloud) or (scope == "local" and not cloud)
