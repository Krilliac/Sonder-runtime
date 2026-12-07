"""Application helpers for exact token-boundary truncation previews.

This module stays pure to the application layer (no adapter or transport
imports, no ``os.environ`` reads).  Callers that hold a gateway implementing
:class:`SupportsDetokenize` / :class:`SupportsTokenPreview` (such as
``SonderInferenceGateway``) can render token-accurate truncation previews via
``POST /v1/tokenize`` and ``POST /v1/detokenize``.  When no gateway is supplied
or when the gateway times out or fails for any reason, previews degrade
deterministically to a character-budget slice without raising.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from .context import OperationContext, bind_operation_context

logger = logging.getLogger(__name__)

DEFAULT_CHARS_PER_TOKEN = 4
DEFAULT_DETOKENIZE_TIMEOUT_SECONDS = 2.0
DEFAULT_TRUNCATION_SUFFIX = "..."


class SupportsDetokenize(Protocol):
    """Port for decoding a token-id prefix into text."""

    def detokenize(
        self,
        tokens: Sequence[int],
        *,
        model: str | None = None,
        timeout: float = DEFAULT_DETOKENIZE_TIMEOUT_SECONDS,
        context: OperationContext | None = None,
    ) -> str: ...


class SupportsTokenPreview(SupportsDetokenize, Protocol):
    """Port for tokenizing text and detokenizing a truncated token prefix."""

    def post_tokenize(self, model: str, text: str, *, timeout: float) -> Mapping[str, object]: ...


@dataclass(frozen=True)
class TruncationPreview:
    """Bounded preview produced when text or tokens exceed a token budget."""

    text: str
    truncated: bool
    kept_tokens: int
    original_tokens: int
    source: str  # "unchanged" | "tokenize" | "detokenize" | "char_fallback"


def _char_preview(
    text: str,
    max_tokens: int,
    *,
    chars_per_token: int = DEFAULT_CHARS_PER_TOKEN,
    suffix: str = DEFAULT_TRUNCATION_SUFFIX,
) -> TruncationPreview:
    """Deterministic character-budget truncation fallback (no I/O)."""
    estimated = (len(text) + chars_per_token - 1) // chars_per_token if text else 0
    char_budget = max_tokens * chars_per_token
    if len(text) <= char_budget:
        return TruncationPreview(
            text=text,
            truncated=False,
            kept_tokens=estimated,
            original_tokens=estimated,
            source="unchanged",
        )
    clipped = text[:char_budget]
    return TruncationPreview(
        text=clipped + suffix if clipped else suffix if suffix else "",
        truncated=True,
        kept_tokens=max_tokens,
        original_tokens=max(estimated, max_tokens + 1),
        source="char_fallback",
    )


def _validate_max_tokens(max_tokens: int) -> int:
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 0:
        raise ValueError("max_tokens must be a non-negative integer")
    return max_tokens


def preview_truncated_tokens(
    tokens: Sequence[int],
    max_tokens: int,
    *,
    gateway: SupportsDetokenize | None = None,
    model: str | None = None,
    fallback_text: str | None = None,
    timeout: float = DEFAULT_DETOKENIZE_TIMEOUT_SECONDS,
    suffix: str = DEFAULT_TRUNCATION_SUFFIX,
    context: OperationContext | None = None,
) -> TruncationPreview:
    """Render a preview of ``tokens`` bounded to ``max_tokens`` via ``detokenize``.

    Never raises on gateway failures (timeout, HTTP errors, unreachable): falls
    back cleanly to character-based truncation of ``fallback_text`` (or empty
    preview when no fallback text was supplied).
    """
    budget = _validate_max_tokens(max_tokens)
    token_list = list(tokens)
    total = len(token_list)
    if total == 0:
        return TruncationPreview(
            text="",
            truncated=False,
            kept_tokens=0,
            original_tokens=0,
            source="unchanged",
        )
    truncated = total > budget
    kept = token_list[:budget]
    if budget == 0:
        return TruncationPreview(
            text=suffix if truncated else "",
            truncated=truncated,
            kept_tokens=0,
            original_tokens=total,
            source="unchanged" if not truncated else "char_fallback",
        )
    if gateway is not None:
        try:
            decoded = gateway.detokenize(
                kept,
                model=model,
                timeout=timeout,
                context=context,
            )
            if isinstance(decoded, str):
                rendered = decoded + suffix if truncated else decoded
                return TruncationPreview(
                    text=rendered,
                    truncated=truncated,
                    kept_tokens=len(kept),
                    original_tokens=total,
                    source="detokenize",
                )
        except Exception as exc:  # noqa: BLE001 - previews degrade cleanly on any transport failure
            logger.warning(
                "detokenize truncation preview unavailable (%s); using fallback",
                type(exc).__name__,
            )
    if isinstance(fallback_text, str):
        fb = _char_preview(fallback_text, budget, suffix=suffix)
        return TruncationPreview(
            text=fb.text,
            truncated=truncated or fb.truncated,
            kept_tokens=len(kept),
            original_tokens=total,
            source="char_fallback",
        )
    return TruncationPreview(
        text=suffix if truncated else "",
        truncated=truncated,
        kept_tokens=len(kept),
        original_tokens=total,
        source="char_fallback",
    )


def preview_truncated_text(
    text: str,
    max_tokens: int,
    *,
    gateway: SupportsTokenPreview | None = None,
    model: str | None = None,
    timeout: float = DEFAULT_DETOKENIZE_TIMEOUT_SECONDS,
    suffix: str = DEFAULT_TRUNCATION_SUFFIX,
    context: OperationContext | None = None,
) -> TruncationPreview:
    """Render a token-bounded truncation preview for ``text``.

    When ``gateway`` is ``None`` (the default), uses deterministic
    character-budget truncation with zero I/O.  When ``gateway`` is supplied,
    tokenizes ``text`` via ``post_tokenize`` and decodes the ``max_tokens``
    prefix via ``detokenize``; any timeout or error falls back cleanly to
    character-budget truncation without raising.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    budget = _validate_max_tokens(max_tokens)
    if not text:
        return TruncationPreview(
            text="",
            truncated=False,
            kept_tokens=0,
            original_tokens=0,
            source="unchanged",
        )
    if budget == 0:
        return TruncationPreview(
            text=suffix,
            truncated=True,
            kept_tokens=0,
            original_tokens=max(1, (len(text) + DEFAULT_CHARS_PER_TOKEN - 1) // DEFAULT_CHARS_PER_TOKEN),
            source="char_fallback",
        )
    if gateway is None:
        return _char_preview(text, budget, suffix=suffix)

    resolved_model = model
    if not resolved_model:
        settings_fn = getattr(gateway, "settings", None)
        settings = settings_fn() if callable(settings_fn) else None
        resolved_model = str(getattr(settings, "model", "") or "").strip() or "default"

    try:
        if context is not None:
            with bind_operation_context(context):
                tok_doc = gateway.post_tokenize(resolved_model, text, timeout=timeout)
        else:
            tok_doc = gateway.post_tokenize(resolved_model, text, timeout=timeout)
        raw_tokens = tok_doc.get("tokens") if isinstance(tok_doc, Mapping) else None
        if not isinstance(raw_tokens, list) or any(type(t) is not int for t in raw_tokens):
            return _char_preview(text, budget, suffix=suffix)
    except Exception as exc:  # noqa: BLE001 - previews degrade cleanly on any transport failure
        logger.warning(
            "tokenize for truncation preview unavailable (%s); using fallback",
            type(exc).__name__,
        )
        return _char_preview(text, budget, suffix=suffix)

    if len(raw_tokens) <= budget:
        return TruncationPreview(
            text=text,
            truncated=False,
            kept_tokens=len(raw_tokens),
            original_tokens=len(raw_tokens),
            source="tokenize",
        )
    return preview_truncated_tokens(
        raw_tokens,
        budget,
        gateway=gateway,
        model=resolved_model,
        fallback_text=text,
        timeout=timeout,
        suffix=suffix,
        context=context,
    )


__all__ = [
    "DEFAULT_CHARS_PER_TOKEN",
    "DEFAULT_DETOKENIZE_TIMEOUT_SECONDS",
    "DEFAULT_TRUNCATION_SUFFIX",
    "SupportsDetokenize",
    "SupportsTokenPreview",
    "TruncationPreview",
    "preview_truncated_text",
    "preview_truncated_tokens",
]
