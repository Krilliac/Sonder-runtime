"""Read-only, non-probing, content-free ``acceleration_status`` MCP tool.

Auto-discovered ``*_agent_tools`` registrar exposing
``sonder.runtime.acceleration_status/1`` via :func:`collect_acceleration_status`.
Enforces caller ``RecipeScope`` whenever ``reprompt_service`` is bound: missing
scope fails closed, masking both ``prewarm`` and ``prepacker``.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol, TypeVar

from .acceleration_status import (
    collect_acceleration_status,
    get_kv_prefix_gateway,
    resolve_active_sonder_inference_gateway,
)

_F = TypeVar("_F", bound=Callable[..., object])


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _safe_configured_pool() -> object | None:
    try:
        from sonder_runtime.adapters.inference import ollama_pool

        return ollama_pool.configured_pool()
    except Exception:  # noqa: BLE001 - non-probing status must stay resilient
        return None


def _safe_configured_gateway(runtime: Callable[[], Any] | Any | None = None) -> object | None:
    try:
        active = resolve_active_sonder_inference_gateway(runtime)
        if active is not None:
            return active
        gw: object = get_kv_prefix_gateway()
        return gw
    except Exception:  # noqa: BLE001 - non-probing status must stay resilient
        return None


def run_acceleration_status(
    *,
    reprompt_service: object | None = None,
    authorized_scope: object | None = None,
    prepacker: object | None = None,
    scheduler: object | None = None,
    health_snapshot: object | None = None,
    gateway: object | None = None,
    pool: object | None = None,
    npu_state: Mapping[str, object] | None = None,
    training_active: bool | None = None,
    observatory_producer: object | None = None,
) -> dict[str, object]:
    """Collect a closed, content-free ``sonder.runtime.acceleration_status/1`` report."""
    return collect_acceleration_status(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        prepacker=prepacker,
        scheduler=scheduler,
        health_snapshot=health_snapshot,
        gateway=gateway,
        pool=pool,
        npu_state=npu_state,
        training_active=training_active,
        observatory_producer=observatory_producer,
    )


def register(
    mcp: _McpServer,
    record: Callable[..., Any] | None,
    runtime: Callable[[], Any] | Any | None = None,
    *,
    reprompt_service: object | None = None,
    authorized_scope: object | None = None,
    prepacker: object | None = None,
    scheduler: object | None = None,
    gateway: object | None = None,
    pool: object | None = None,
    observatory_producer: object | None = None,
) -> None:
    """Register read-only ``acceleration_status`` without probing devices or network."""

    @mcp.tool()
    def acceleration_status() -> str:
        """Return read-only, non-probing, content-free runtime acceleration status (sonder.runtime.acceleration_status/1): P4 prewarm posture, CCD/iGPU W2 crossover, prepacker counts, cached Sonder-Inference w2_repack/CPLM/lazy_tree2/spec_dist metrics, and cached NPU status. Zero GPU/network probes, zero raw paths or prompts."""
        started = time.time()
        eff_pool = pool if pool is not None else _safe_configured_pool()
        eff_gateway = gateway if gateway is not None else _safe_configured_gateway(runtime)
        payload = run_acceleration_status(
            reprompt_service=reprompt_service,
            authorized_scope=authorized_scope,
            prepacker=prepacker,
            scheduler=scheduler,
            gateway=eff_gateway,
            pool=eff_pool,
            observatory_producer=observatory_producer,
        )
        output = json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False)
        if record is not None:
            record(
                "acceleration_status",
                {},
                ok=True,
                started=started,
                summary=str(payload.get("headline") or "ok")[:200],
                output=output,
            )
        return output


__all__ = ["register", "run_acceleration_status"]
