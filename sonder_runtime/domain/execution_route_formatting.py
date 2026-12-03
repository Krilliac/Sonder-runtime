"""Format a human-readable execution-decision summary header."""

from __future__ import annotations


# First line of every routed work reply; the lane's own output follows the
# header block after one blank line.
ROUTE_HEADER_TITLE = "sonder execution decision"

_MODE_LABELS = {
    "inspection": "read-only workspace inspection",
    "workbench": "foreground workbench",
    "autopilot": "persistent Autopilot",
    "fleet": "hardware-bounded fleet",
    "deferred": "Autopilot deferred",
}


def execution_route_header(
    mode: str,
    source: str,
    reason: str,
    confidence=None,
    tier: str = "",
    *,
    tiers_map: dict | None = None,
    local_tiers=(),
) -> str:
    lines = [
        ROUTE_HEADER_TITLE,
        "  mode: %s" % _MODE_LABELS.get(mode, mode),
        "  source: %s" % source,
        "  reason: %s" % reason,
    ]
    if tier in local_tiers:
        mapped = (tiers_map or {}).get(tier, "(unmapped)")
        lines.append("  tier: %s -> %s" % (tier, mapped))
    if confidence is not None:
        lines.append("  confidence: %.0f%%" % (float(confidence) * 100.0))
    lines.append(
        "  boundary: local tiers and existing host permissions, roots, and budgets"
    )
    return "\n".join(lines)


def split_route_header(text: str) -> tuple[str, str]:
    """Split a routed work reply into ``(header, lane_output)``.

    A reply that does not start with the header is all lane output. The header
    block (and its optional ``note:`` line) ends at the first blank line.
    """
    if not isinstance(text, str):
        return "", ""
    stripped = text.lstrip()
    if not stripped.startswith(ROUTE_HEADER_TITLE + "\n") and stripped != ROUTE_HEADER_TITLE:
        return "", text
    header, _blank, body = stripped.partition("\n\n")
    return header, body


def route_header_mode(header: str) -> str:
    """The ``mode:`` label of a route header block, or ``""``."""
    for line in str(header or "").splitlines()[1:]:
        label, sep, value = line.strip().partition(":")
        if sep and label == "mode":
            return value.strip()
    return ""
