"""Request headers for the legacy worker-pool POST to a Sonder Inference origin."""
from __future__ import annotations

from collections.abc import Mapping

from .si_text_capture import si_correlation_headers
from .sonder_inference_gateway import si_auth_headers


def si_pool_headers(origin: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Content-Type, SI auth for ``origin``, no-capture and the bound task id."""
    return {
        "Content-Type": "application/json",
        **si_auth_headers(origin),
        **si_correlation_headers(env),
    }
