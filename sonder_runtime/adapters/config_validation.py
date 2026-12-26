"""Adapters for read-only configuration validation checks."""
from __future__ import annotations
from typing import Callable

from sonder_runtime.platform.config import _redact_url_userinfo


def validated_config_check(config: object) -> Callable[[], dict[str, str]]:
    """Return a doctor check bound to an already validated config object."""

    def check() -> dict[str, str]:
        ollama_url = _redact_url_userinfo(
            getattr(getattr(config, "ollama", None), "url", "?")
        )
        detail = "ollama=%s" % ollama_url
        inference_url = str(
            getattr(getattr(config, "inference", None), "url", "") or ""
        ).strip()
        if inference_url:
            detail = "%s inference=%s" % (
                detail,
                _redact_url_userinfo(inference_url),
            )
        return {"status": "ok", "detail": detail}

    return check


__all__ = ["validated_config_check"]
