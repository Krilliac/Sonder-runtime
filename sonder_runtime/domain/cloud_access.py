"""Pure policy text for explaining the hosted-tier opt-in boundary."""

from __future__ import annotations

from collections.abc import Mapping

LEGACY_ERROR_PREFIX = "ERROR:"
LEGACY_CONTACTING_PREFIX = "ERROR contacting "
# A legacy error caused by the local store (sqlite/OS failure), not by the
# request. Still starts with LEGACY_ERROR_PREFIX so string callers see an error;
# HTTP boundaries map it to a 5xx instead of a 400.
LEGACY_STORE_ERROR_PREFIX = "ERROR: storage unavailable:"
_TRUE = frozenset({"1", "true", "yes", "on"})


def cloud_allowed(environment: Mapping[str, object]) -> bool:
    """Return whether an explicit hosted/cloud opt-in is present."""
    return str(environment.get("SONDER_ALLOW_CLOUD", "")).strip().lower() in _TRUE


def has_legacy_error_prefix(value: object) -> bool:
    """Return whether a compatibility-boundary value is a legacy error."""
    text = str(value or "")
    return text.startswith(LEGACY_ERROR_PREFIX) or text.startswith(LEGACY_CONTACTING_PREFIX)


def has_legacy_store_error_prefix(value: object) -> bool:
    """Return whether a legacy error came from the local store, not the request."""
    return str(value or "").startswith(LEGACY_STORE_ERROR_PREFIX)


def cloud_disabled_message() -> str:
    """Explain how to opt into hosted tiers and where prompts are sent."""
    return (
        f"{LEGACY_ERROR_PREFIX} hosted/cloud tiers are disabled. Set SONDER_ALLOW_CLOUD=1 "
        "to opt in; prompts sent to cloud tiers leave this machine."
    )
