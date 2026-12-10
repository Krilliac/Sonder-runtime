"""Redact-then-clamp helper shared by the durable stores.

Redacting a multi-megabyte value in full is expensive, so the stores redact a
bounded prefix window instead. Doing that naively is unsafe: a window cut can
land inside a secret, and the cut-off part is then too short for any pattern
to match. Redaction can also shrink the window (for example a long
``Set-Cookie`` line collapses to a marker), moving that unmatched tail from
beyond the storage limit to inside it. ``clamp_redacted`` therefore only
trusts a redacted window when the last ``REDACT_MARGIN_CHARS`` characters of
its output still lie beyond ``limit``; otherwise it doubles the window.

Known limit: a secret longer than ``REDACT_MARGIN_CHARS`` (16K) characters that
straddles the cut can still have its prefix stored, because a prefix of that
length is not recognisable as a secret to any pattern. The margin covers
secrets up to that length; it is not a guarantee beyond it.
"""

from __future__ import annotations

from collections.abc import Callable

REDACT_MARGIN_CHARS = 16_384


def clamp_redacted(value: object, limit: int, redact: Callable[[str], str]) -> str:
    """Return ``redact(value)`` truncated to ``limit`` characters.

    Pure function; thread safety is that of ``redact``. Cost is O(limit) when
    redaction does not shrink the window by ``REDACT_MARGIN_CHARS`` or more,
    and grows geometrically (bounded by the input length) otherwise.
    """
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= limit + REDACT_MARGIN_CHARS:
        return redact(text)[:limit]
    window = limit + REDACT_MARGIN_CHARS
    while window < len(text):
        redacted = redact(text[:window])
        # Any unmatched prefix of a secret cut by the window sits in the last
        # characters of the output; keeping them beyond ``limit`` keeps them
        # out of the stored text.
        if len(redacted) >= limit + REDACT_MARGIN_CHARS:
            return redacted[:limit]
        window *= 2
    return redact(text)[:limit]
