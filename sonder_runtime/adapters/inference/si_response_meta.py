"""Read the ``sonder`` meta object Sonder-Inference puts on a chat response.

Contract (Sonder-Inference ``docs/SERVER.md``, "Non-streaming response"): both
the non-streaming body and the final streaming chunk carry
``sonder: {api_version, request_id, session_id, backend, synthetic,
token_counts_from_backend, warnings?}``.  The streaming reader
(``sse_stream``) merges that chunk's ``sonder`` object into the assembled
document, so one parser serves both shapes.

Everything here fails soft: an absent or malformed object yields ``None`` /
unchanged values and never raises.  Only a bounded, safe request id and
warning codes matching ``[A-Za-z0-9._:-]{1,64}`` are ever returned; free-form
strings are dropped so prompt or response text cannot pass through.
"""
from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass

# Same grammar the runtime accepts for cross-producer correlation ids.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_WARNING_CODE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_MAX_WARNINGS = 8
_MAX_WARNING_CHARS = 64
_MAX_SEEN = 512


@dataclass(frozen=True, slots=True)
class SiResponseMeta:
    """Validated subset of SI's ``sonder`` response object."""

    request_id: str | None = None
    counts_from_backend: bool | None = None
    warnings: tuple[str, ...] = ()


def parse_si_meta(document: object) -> SiResponseMeta | None:
    """Return the validated meta of a response document, or ``None``."""
    try:
        if not isinstance(document, Mapping):
            return None
        raw = document.get("sonder")
        if not isinstance(raw, Mapping):
            return None
        rid = raw.get("request_id")
        request_id = rid if isinstance(rid, str) and _REQUEST_ID.fullmatch(rid) else None
        flag = raw.get("token_counts_from_backend")
        counts = flag if isinstance(flag, bool) else None
        warnings: list[str] = []
        raw_warnings = raw.get("warnings")
        if isinstance(raw_warnings, (list, tuple)):
            for item in raw_warnings:
                if not isinstance(item, str) or not _WARNING_CODE.fullmatch(item):
                    continue
                warnings.append(item)
                if len(warnings) >= _MAX_WARNINGS:
                    break
        if request_id is None and counts is None and not warnings:
            return None
        return SiResponseMeta(request_id, counts, tuple(warnings))
    except Exception:
        return None


def _valid_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def complete_counts_from_total(
    prompt: object, completion: object, usage: object,
) -> tuple[object, object]:
    """Fill one missing side of the usage pair from SI's ``total_tokens``.

    Only called when SI states its counts come from the backend.  A side that
    is already present is returned untouched; a missing side is derived only
    when the other side and ``total_tokens`` are valid and consistent, so a
    backend-counted turn is never left to a local character estimate.
    """
    if not isinstance(usage, Mapping):
        return prompt, completion
    total = _valid_count(usage.get("total_tokens"))
    have_prompt = _valid_count(prompt)
    have_completion = _valid_count(completion)
    if total is None:
        return prompt, completion
    if prompt is None and have_completion is not None and total >= have_completion:
        return total - have_completion, completion
    if completion is None and have_prompt is not None and total >= have_prompt:
        return prompt, total - have_prompt
    return prompt, completion


class WarningDeduper:
    """Logs each (request id) warning set once; bounded and thread-safe."""

    def __init__(self, logger: logging.Logger, label: str) -> None:
        self._logger = logger
        self._label = label
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def report(self, meta: SiResponseMeta | None) -> bool:
        """Log ``meta.warnings`` once per request id; return whether it logged."""
        try:
            if meta is None or not meta.warnings:
                return False
            key = meta.request_id or "\0" + "|".join(meta.warnings)
            with self._lock:
                if key in self._seen:
                    self._seen.move_to_end(key)
                    return False
                self._seen[key] = None
                while len(self._seen) > _MAX_SEEN:
                    self._seen.popitem(last=False)
            self._logger.warning(
                "%s reported warnings request_id=%s: %s",
                self._label, meta.request_id or "-", "; ".join(meta.warnings),
            )
            return True
        except Exception:
            return False


EMPTY_CONTENT_AT_LENGTH_NOTE = (
    "[Sonder note: generation reached max_tokens during reasoning before final content "
    "was emitted; increase max_tokens or set think=false.]"
)


def has_empty_content_at_length_signal(
    si_meta: SiResponseMeta | None,
    message: object,
) -> bool:
    """Return True when SI flagged ``empty_content_at_length`` or emitted reasoning text."""
    if si_meta is not None and "empty_content_at_length" in si_meta.warnings:
        return True
    if isinstance(message, Mapping):
        reasoning = message.get("reasoning_content")
        if isinstance(reasoning, str) and bool(reasoning.strip()):
            return True
    return False


def resolve_empty_content_at_length_text(
    extracted: str,
    *,
    finish_reason: object,
    si_meta: SiResponseMeta | None,
    message: object,
    env: Mapping[str, str] | None = None,
) -> tuple[str, bool]:
    """Return ``(text, used_fallback)`` for reasoning-only ``finish_reason='length'`` replies."""
    if extracted.strip():
        return extracted, False
    if finish_reason == "length" and has_empty_content_at_length_signal(si_meta, message):
        eff_env = env if env is not None else {}
        strict = str(eff_env.get("SONDER_STRICT_EMPTY_LENGTH", "")).strip().lower()
        if strict in ("1", "true", "yes"):
            return extracted, False
        mode = str(eff_env.get("SONDER_EMPTY_LENGTH_FALLBACK", "")).strip().lower()
        if mode == "reasoning" and isinstance(message, Mapping):
            reasoning = message.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                return f"{EMPTY_CONTENT_AT_LENGTH_NOTE}\n\n{reasoning.strip()}", True
        return EMPTY_CONTENT_AT_LENGTH_NOTE, True
    return extracted, False


__all__ = [
    "EMPTY_CONTENT_AT_LENGTH_NOTE",
    "SiResponseMeta",
    "WarningDeduper",
    "complete_counts_from_total",
    "has_empty_content_at_length_signal",
    "parse_si_meta",
    "resolve_empty_content_at_length_text",
]
