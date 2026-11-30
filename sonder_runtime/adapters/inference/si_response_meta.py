"""Read the ``sonder`` meta object Sonder-Inference puts on a chat response.

Contract (Sonder-Inference ``docs/SERVER.md``, "Non-streaming response"): both
the non-streaming body and the final streaming chunk carry
``sonder: {api_version, request_id, session_id, backend, synthetic,
token_counts_from_backend, warnings?}``.  The streaming reader
(``sse_stream``) merges that chunk's ``sonder`` object into the assembled
document, so one parser serves both shapes.

Everything here fails soft: an absent or malformed object yields ``None`` /
unchanged values and never raises.  Only a bounded, safe request id and
short, length-capped warning codes are ever returned; no prompt or response
text can pass through.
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
_MAX_WARNINGS = 8
_MAX_WARNING_CHARS = 120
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
                if not isinstance(item, str):
                    continue
                clean = "".join(ch if ch.isprintable() else " " for ch in item).strip()
                if clean:
                    warnings.append(clean[:_MAX_WARNING_CHARS])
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


__all__ = [
    "SiResponseMeta",
    "WarningDeduper",
    "complete_counts_from_total",
    "parse_si_meta",
]
