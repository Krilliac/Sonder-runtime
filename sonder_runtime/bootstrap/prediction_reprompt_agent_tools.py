"""Read-only, non-probing, content-free ``prediction_reprompt_status`` MCP tool.

Auto-discovered ``*_agent_tools`` registrar exposing
``sonder.runtime.prediction_reprompt_status/1`` via
:func:`collect_prediction_reprompt_status`. Enforces caller ``RecipeScope``
whenever ``reprompt_service`` is bound: missing/foreign scope fails closed.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, TypeVar

from .acceleration_status import (
    get_kv_prefix_gateway,
    resolve_active_sonder_inference_gateway,
)
from .prediction_reprompt_status import collect_prediction_reprompt_status

_F = TypeVar("_F", bound=Callable[..., object])


class _McpServer(Protocol):
    """The one method of the MCP server object that ``register`` uses."""

    def tool(self) -> Callable[[_F], _F]: ...


def _safe_configured_gateway(runtime: Callable[[], Any] | Any | None = None) -> object | None:
    try:
        active = resolve_active_sonder_inference_gateway(runtime)
        if active is not None:
            return active
        gw: object = get_kv_prefix_gateway()
        return gw
    except Exception:  # noqa: BLE001 - non-probing status must stay resilient
        return None


def run_prediction_reprompt_status(
    *,
    reprompt_service: object | None = None,
    authorized_scope: object | None = None,
    next_prompt_service: object | None = None,
    calibration_gate: object | None = None,
    gateway: object | None = None,
    sidecar_meta: Mapping[str, object] | None = None,
    sidecar_path: Path | str | None = None,
    igpu_available: bool = False,
    training_active: bool = True,
    observatory_producer: object | None = None,
) -> dict[str, object]:
    """Collect a closed, content-free ``sonder.runtime.prediction_reprompt_status/1`` report."""
    return collect_prediction_reprompt_status(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        next_prompt_service=next_prompt_service,
        calibration_gate=calibration_gate,
        gateway=gateway,
        sidecar_meta=sidecar_meta,
        sidecar_path=sidecar_path,
        igpu_available=igpu_available,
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
    next_prompt_service: object | None = None,
    calibration_gate: object | None = None,
    gateway: object | None = None,
    observatory_producer: object | None = None,
) -> None:
    """Register read-only ``prediction_reprompt_status`` without probing devices or network."""

    @mcp.tool()
    def prediction_reprompt_status() -> str:
        """Return read-only, non-probing, content-free prediction, KV-prefix hook, RePrompt hook, and W2 bundle status (sonder.runtime.prediction_reprompt_status/1). Zero GPU/network probes, zero raw paths or prompts."""
        started = time.time()
        eff_gateway = gateway if gateway is not None else _safe_configured_gateway(runtime)
        payload = run_prediction_reprompt_status(
            reprompt_service=reprompt_service,
            authorized_scope=authorized_scope,
            next_prompt_service=next_prompt_service,
            calibration_gate=calibration_gate,
            gateway=eff_gateway,
            observatory_producer=observatory_producer,
        )
        output = json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False)
        if record is not None:
            record(
                "prediction_reprompt_status",
                {},
                ok=True,
                started=started,
                summary=str(payload.get("headline") or "ok")[:200],
                output=output,
            )
        return output

    @mcp.tool()
    def inspect_kv_prefix_hint(
        principal_sha256: str,
        scope_sha256: str,
        model_id: str = "",
        tokenizer: str = "",
        chat_template: str = "",
    ) -> str:
        """Query loopback Sonder-Inference POST /v1/sonder/kv-prefix/inspect with content-free 64-hex digests and return a closed 10-key receipt (or unavailable). Zero raw prompts or paths."""
        started = time.time()
        eff_gateway: Any = gateway if gateway is not None else _safe_configured_gateway(runtime)
        receipt: dict[str, object] | None = None
        if eff_gateway is not None and hasattr(eff_gateway, "inspect_kv_prefix_hint"):
            try:
                raw = eff_gateway.inspect_kv_prefix_hint(
                    principal_sha256=principal_sha256,
                    scope_sha256=scope_sha256,
                    model_id=model_id,
                    tokenizer=tokenizer,
                    chat_template=chat_template,
                )
                if isinstance(raw, Mapping):
                    receipt = dict(raw)
            except Exception:  # noqa: BLE001 - fail closed offline
                receipt = None
        body: dict[str, object] = (
            {"ok": True, "receipt": receipt}
            if receipt is not None
            else {"ok": False, "receipt": None}
        )
        output = json.dumps(body, sort_keys=True, ensure_ascii=True, allow_nan=False)
        if record is not None:
            record(
                "inspect_kv_prefix_hint",
                {},
                ok=receipt is not None,
                started=started,
                summary="kv_prefix_inspect ok" if receipt is not None else "kv_prefix_inspect unavailable",
                output=output,
            )
        return output

    @mcp.tool()
    def plan_w2_repack_tier(
        format: str,
        blocks: int,
        training_active: bool = True,
        igpu_available: bool = False,
        ccd1_us_per_group: float | None = None,
    ) -> str:
        """Query loopback Sonder-Inference POST /v1/sonder/w2-repack/plan and return a closed 11-key tier-planning receipt (or unavailable). Fails closed to CPU_CCD1_AVX2 during training."""
        started = time.time()
        eff_gateway: Any = gateway if gateway is not None else _safe_configured_gateway(runtime)
        receipt: dict[str, object] | None = None
        if eff_gateway is not None and hasattr(eff_gateway, "plan_w2_repack_tier"):
            try:
                raw = eff_gateway.plan_w2_repack_tier(
                    format=format,
                    blocks=blocks,
                    training_active=training_active,
                    igpu_available=igpu_available,
                    ccd1_us_per_group=ccd1_us_per_group,
                )
                if isinstance(raw, Mapping):
                    receipt = dict(raw)
            except Exception:  # noqa: BLE001 - fail closed offline
                receipt = None
        body: dict[str, object] = (
            {"ok": True, "receipt": receipt}
            if receipt is not None
            else {"ok": False, "receipt": None}
        )
        output = json.dumps(body, sort_keys=True, ensure_ascii=True, allow_nan=False)
        if record is not None:
            record(
                "plan_w2_repack_tier",
                {},
                ok=receipt is not None,
                started=started,
                summary="w2_repack_plan ok" if receipt is not None else "w2_repack_plan unavailable",
                output=output,
            )
        return output


__all__ = ["register", "run_prediction_reprompt_status"]
