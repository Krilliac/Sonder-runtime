"""Single-line rendering for untrusted text written into lane history.

Lane history entries are plain text rendered into role/content messages.
Providers receive structured messages, so the risk is what the model
perceives: tool output, durable facts, summary values and host observations
are model- or tool-controlled, and a raw line break inside them could make
a forged line such as ``[operator] ...`` or a fake ``Tool result (data):``
header look like a genuine history line.

``single_line`` escapes every character that ``str.splitlines`` treats as a
line boundary. ``history_json`` is the JSON form used for structured
payloads: ``json.dumps`` already escapes the ASCII control characters, so
only U+0085, U+2028 and U+2029 survive it, and their ``\\uXXXX`` escapes keep
the text valid JSON that decodes to the same value.

Both functions are pure and thread-safe; they allocate one new string.
"""

from __future__ import annotations

import json

_LINE_BREAK_ESCAPES: dict[int, str] = {
    0x0A: "\\n",
    0x0D: "\\r",
    0x0B: "\\u000b",
    0x0C: "\\u000c",
    0x1C: "\\u001c",
    0x1D: "\\u001d",
    0x1E: "\\u001e",
    0x85: "\\u0085",
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}


def single_line(text: str) -> str:
    """Return ``text`` with every line-boundary character escaped.

    Text without line breaks is returned unchanged (equal, not necessarily
    the same object).
    """
    return text.translate(_LINE_BREAK_ESCAPES)


def history_json(value: object) -> str:
    """Return ``value`` as sorted, non-ASCII-preserving JSON on one line.

    Equal to ``json.dumps(value, ensure_ascii=False, sort_keys=True)`` unless
    the encoded text contains U+0085, U+2028 or U+2029; those become JSON
    ``\\uXXXX`` escapes, so ``json.loads`` still returns the original value.
    Raises ``TypeError`` / ``ValueError`` exactly as ``json.dumps`` does.
    """
    return single_line(json.dumps(value, ensure_ascii=False, sort_keys=True))


__all__ = ["history_json", "single_line"]
