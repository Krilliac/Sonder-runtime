"""Optional startup prebuild and teardown for the local A2A request handler.

Setting ``ServerConfig.a2a_prebuild_handler`` (or
``SONDER_A2A_PREBUILD_HANDLER``) only controls whether ``serve.main()``
pre-builds and registers ``_A2A_REQUEST_HANDLER`` at startup instead of
constructing one lazily per request.  It does not switch ``POST /a2a`` or
``GET /.well-known/agent-card.json`` off; both routes remain admin-gated
exactly as on ``origin/main``.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def a2a_prebuild_enabled(serve_mod: Any, config: Any = None) -> bool:
    """True only when startup A2A handler prebuilding is explicitly requested."""
    if config is not None:
        return bool(getattr(getattr(config, "server", None), "a2a_prebuild_handler", False))
    return bool(getattr(serve_mod, "A2A_PREBUILD_HANDLER", False))


def wire_a2a_startup_handler(
    serve_mod: Any,
    application: Any,
    config: Any,
    *,
    default_app_fn: Callable[[], Any],
) -> tuple[Any, Any]:
    """Pre-build and register ``_A2A_REQUEST_HANDLER`` when requested at startup."""
    if serve_mod._A2A_REQUEST_HANDLER is not None or not a2a_prebuild_enabled(serve_mod, config):
        return application, None
    if application is None:
        application = default_app_fn()
    built = serve_mod.build_application_a2a_handler(
        application,
        base_url=serve_mod._a2a_discovery_base_url(),
        card_facade=serve_mod._A2A_AGENT_CARD_FACADE,
    )
    if built is None:
        return application, None
    serve_mod.configure_a2a_request_handler(built)
    return application, serve_mod._A2A_REQUEST_HANDLER


def detach_a2a_startup_handler(serve_mod: Any, handler: Any) -> None:
    """Clear ``_A2A_REQUEST_HANDLER`` only if it is still this host's instance."""
    if handler is not None and serve_mod._A2A_REQUEST_HANDLER is handler:
        serve_mod.configure_a2a_request_handler(None)


__all__ = [
    "a2a_prebuild_enabled",
    "detach_a2a_startup_handler",
    "wire_a2a_startup_handler",
]
