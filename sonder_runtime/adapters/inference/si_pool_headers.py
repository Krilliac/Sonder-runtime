"""Request headers for the legacy worker-pool POST to a Sonder Inference origin."""
from __future__ import annotations

import math
from collections.abc import Mapping

from .si_text_capture import si_correlation_headers
from .sonder_inference_gateway import si_auth_headers

_MAX_DEADLINE_MS = 2**31 - 1


def si_pool_headers(
    origin: str, env: Mapping[str, str] | None = None, *, remaining: float | None = None,
) -> dict[str, str]:
    """Content-Type, SI auth for ``origin``, no-capture, bound task id and deadline.

    ``remaining`` is the seconds left on the call; it becomes
    ``X-Sonder-Deadline-Ms`` in Inference's 1..2**31-1 range when positive and finite.
    """
    headers = {
        "Content-Type": "application/json",
        **si_auth_headers(origin),
        **si_correlation_headers(env),
    }
    if remaining is not None and math.isfinite(remaining) and remaining > 0.0:
        headers["X-Sonder-Deadline-Ms"] = str(min(max(1, math.ceil(remaining * 1000.0)), _MAX_DEADLINE_MS))
    return headers
