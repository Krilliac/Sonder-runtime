"""Non-probing bootstrap collector for ``sonder.runtime.acceleration_status/1``.

Assembles read-only cached snapshots from:
- ``RePromptWakeupService.kv_prefix_status_summary`` (``RecipeScope``-authorized)
- ``DEFAULT_W2_CPU_PROFILE`` / optional ``IgpuAuxWorkloadScheduler.status_summary``
- ``SpeculativeTurnPrepacker.status_snapshot``
- cached ``SonderInferenceGateway.cached_health()`` (``w2_repack``, ``cplm``, ``speculative_distribution``)
- ``npu_service.diagnostics_line(state=...)`` (cached, zero hardware probes)
- ``pool_model_catalog.cached_model_capability_lines(pool)`` (cached, zero network I/O)

Zero GPU/CUDA/ROCm/Vulkan queries, zero network probes, zero ``mmap``.
"""
from __future__ import annotations

from collections.abc import Mapping
import sys
import threading
from typing import Any

from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)

_KV_PREFIX_GATEWAY: Any | None = None
_KV_PREFIX_GATEWAY_LOCK = threading.Lock()


def resolve_active_sonder_inference_gateway(runtime_obj: object | None = None) -> object | None:
    """Resolve the active composed ``SonderInferenceGateway`` from ``runtime.server`` or a runtime object."""
    try:
        from sonder_runtime.adapters.inference.code_infill_gateway import (
            find_sonder_inference_gateway,
        )

        target: object | None = runtime_obj
        if callable(target):
            target = target()
        if target is None:
            target = sys.modules.get("runtime.server")
        if target is None:
            return None
        graph = getattr(target, "_APP_GRAPH", None)
        if graph is None:
            graph = target
        gw_root = getattr(graph, "model_gateway", graph)
        found = find_sonder_inference_gateway(gw_root)
        return found if found is not None else None
    except Exception:  # noqa: BLE001 - non-probing lookup must stay resilient
        return None


def get_kv_prefix_gateway() -> Any:
    """Return a lazily initialized ``SonderInferenceGateway`` for KV hint revocation."""
    global _KV_PREFIX_GATEWAY
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        SonderInferenceGateway,
    )

    with _KV_PREFIX_GATEWAY_LOCK:
        if _KV_PREFIX_GATEWAY is None:
            _KV_PREFIX_GATEWAY = SonderInferenceGateway()
        return _KV_PREFIX_GATEWAY


def revoke_kv_prefix_hint(
    *,
    principal_sha256: str,
    scope_sha256: str,
    minimum_generation: int,
    model_id: str = "",
    gateway: object | None = None,
    owner: object | None = None,
) -> bool:
    """Forward canonical ``sonder.runtime.kv_prefix_revoke/1`` JSON to active loopback SI gateway."""
    try:
        active_gw: Any = gateway
        if active_gw is None:
            active_gw = resolve_active_sonder_inference_gateway(owner)
        if active_gw is None:
            active_gw = get_kv_prefix_gateway()
        return bool(
            active_gw.revoke_kv_prefix_hint(
                principal_sha256=principal_sha256,
                scope_sha256=scope_sha256,
                minimum_generation=minimum_generation,
                model_id=model_id,
            )
        )
    except Exception:  # noqa: BLE001 - fail closed without blocking shutdown
        return False


def get_kv_prefix_revoke_stats(
    *,
    gateway: object | None = None,
    owner: object | None = None,
) -> dict[str, int]:
    """Read content-free KV prefix revoke stats from active ``SonderInferenceGateway``."""
    try:
        active_gw: Any = gateway
        if active_gw is None:
            active_gw = resolve_active_sonder_inference_gateway(owner)
        if active_gw is None:
            active_gw = get_kv_prefix_gateway()
        if hasattr(active_gw, "kv_prefix_revoke_stats"):
            raw = active_gw.kv_prefix_revoke_stats()
            if isinstance(raw, Mapping):
                emitted = raw.get("kv_prefix_revocations_emitted")
                last_gen = raw.get("last_revoke_generation")
                return {
                    "kv_prefix_revocations_emitted": emitted if type(emitted) is int and emitted >= 0 else 0,
                    "last_revoke_generation": last_gen if type(last_gen) is int and last_gen >= 0 else 0,
                }
    except Exception:  # noqa: BLE001 - non-probing status must stay resilient
        pass
    return {
        "kv_prefix_revocations_emitted": 0,
        "last_revoke_generation": 0,
    }


def cached_npu_status_snapshot() -> dict[str, object]:
    """Build a strictly non-probing cached NPU state dict without hardware detection."""
    try:
        from sonder_runtime.adapters import runtime_policy
        from sonder_runtime.adapters.accelerators.npu import (
            npu_broker,
            service as npu_service,
        )

        npu_mod: Any = npu_service
        broker_mod: Any = npu_broker
        policy: object = npu_mod._policy()
        modes: dict[str, object] = {
            capability: npu_mod._mode(capability, policy)
            for capability in runtime_policy.NPU_CAPABILITIES
        }
        enabled = any(mode != "off" for mode in modes.values())
        broker_state: dict[str, object] = {}
        with broker_mod._BROKER_GUARD:
            existing: Any = broker_mod._BROKER
        if existing is not None:
            broker_state = dict(existing.status())
        else:
            broker_state = {
                "worker": {"state": "cold"},
                "circuit": {"state": "closed"},
                "latency_ms": {"p95": 0},
            }
        fallback_proj: object = npu_mod._fallback_status(modes, broker_state)
        circuit_obj = broker_state.get("circuit")
        healthy_flag: bool | None = (
            circuit_obj.get("state") == "closed"
            if isinstance(circuit_obj, Mapping)
            else None
        )
        return {
            "modes": modes,
            "enabled": enabled,
            "detected": None,
            "utility_ready": None,
            "runtime_ready": None,
            "healthy": healthy_flag,
            "broker": broker_state,
            "fallback_projection": fallback_proj,
        }
    except Exception:  # noqa: BLE001 - status must remain resilient
        return {
            "modes": {"routing": "off", "embeddings": "off"},
            "enabled": False,
            "detected": None,
            "utility_ready": None,
            "runtime_ready": None,
            "healthy": None,
            "broker": {"worker": {"state": "cold"}, "circuit": {"state": "closed"}, "latency_ms": {"p95": 0}},
            "fallback_projection": {"known": False},
        }


def build_npu_diagnostics_line(state: Mapping[str, object] | None = None) -> str:
    """Format a bounded non-probing NPU status line via ``npu.service.diagnostics_line``."""
    try:
        from sonder_runtime.adapters.accelerators.npu import service as npu_service

        snapshot = dict(state) if isinstance(state, Mapping) else cached_npu_status_snapshot()
        return str(npu_service.diagnostics_line(state=snapshot))
    except Exception:  # noqa: BLE001 - status must remain resilient
        return "off (policy; not probed)"


def default_w2_scheduler_snapshot(
    scheduler: object | None = None,
    *,
    training_active: bool | None = None,
) -> dict[str, object]:
    """Read-only W2 2,048-group crossover and CCD0/CCD1 routing posture (zero device APIs)."""
    from sonder_runtime.adapters.accelerators.igpu_aux_scheduler import (
        DEFAULT_W2_CPU_PROFILE,
        LAUNCH_AMORTIZATION_FLOOR_BYTES,
        W2_INPUT_BYTES_PER_GROUP,
        W2Format,
    )

    floor_groups = LAUNCH_AMORTIZATION_FLOOR_BYTES // W2_INPUT_BYTES_PER_GROUP
    pq2_us = DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.PQ2_0, 2048)
    q4_us = DEFAULT_W2_CPU_PROFILE.estimate_us(W2Format.Q4_0, 2048)
    pq2_cross = DEFAULT_W2_CPU_PROFILE.crossover_blocks(W2Format.PQ2_0, 0.08, 40.0)
    q4_cross = DEFAULT_W2_CPU_PROFILE.crossover_blocks(W2Format.Q4_0, 0.12, 40.0)
    summary_fn = getattr(scheduler, "status_summary", None) if scheduler is not None else None
    sched_info = summary_fn() if callable(summary_fn) else {}
    sched_map = sched_info if isinstance(sched_info, Mapping) else {}
    guard = (
        "active_zero_vram"
        if training_active is True
        else ("inactive" if training_active is False else "unknown")
    )
    routing_target = str(sched_map.get("routing_target") or "CPU_CCD1_BACKGROUND")
    fg_target = str(sched_map.get("foreground_tree2_target") or "CPU_CCD0_VCACHE")
    return {
        "routing_target": routing_target,
        "foreground_tree2_target": fg_target,
        "training_active_guard": guard,
        "breaker_open": sched_map.get("breaker_open") is True,
        "w2_crossover_2048_pq2": {
            "cpu_us": pq2_us,
            "crossover_blocks": pq2_cross,
            "meets_2048_floor": pq2_cross is not None and pq2_cross >= floor_groups,
        },
        "w2_crossover_2048_q4": {
            "cpu_us": q4_us,
            "crossover_blocks": q4_cross,
            "meets_2048_floor": q4_cross is not None and q4_cross >= floor_groups,
        },
    }


def _to_mapping_or_none(obj: object) -> dict[str, object] | None:
    if obj is None:
        return None
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        if isinstance(res, Mapping):
            return dict(res)
    if isinstance(obj, Mapping):
        return dict(obj)
    return None


def _extract_si_projection(health_snapshot: object | None) -> dict[str, object] | None:
    if health_snapshot is None:
        return None
    w2 = getattr(health_snapshot, "w2_repack", None)
    cplm = getattr(health_snapshot, "cplm_diagnostics", None)
    spec = getattr(health_snapshot, "speculative_distribution", None)
    w2_dict = _to_mapping_or_none(w2)
    cplm_dict = dict(cplm) if isinstance(cplm, Mapping) else None
    spec_dict = _to_mapping_or_none(spec)
    return {
        "available": True,
        "w2_repack": w2_dict,
        "cplm": cplm_dict,
        "speculative_distribution": spec_dict,
    }


def collect_acceleration_status(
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
    session_id: str | None = None,
    run_id: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, object]:
    """Collect a complete read-only, content-free acceleration status report."""
    prewarm_raw: Mapping[str, object] | None = None
    if reprompt_service is not None:
        if authorized_scope is None:
            prewarm_raw = {
                "status": "unauthorized_scope",
                "authorized": False,
                "lease_state": "masked",
            }
        else:
            status_fn = getattr(reprompt_service, "kv_prefix_status_summary", None)
            if callable(status_fn):
                res = status_fn(authorized_scope=authorized_scope)
                if isinstance(res, Mapping):
                    prewarm_raw = res

    prepacker_raw: Mapping[str, object] | None = None
    prewarm_authorized = not (
        isinstance(prewarm_raw, Mapping) and prewarm_raw.get("authorized") is False
    )
    if prepacker is not None and prewarm_authorized:
        snap_fn = getattr(prepacker, "status_snapshot", None)
        if callable(snap_fn):
            res = snap_fn()
            if isinstance(res, Mapping):
                prepacker_raw = res

    snap = health_snapshot
    if snap is None and gateway is not None:
        cached_fn = getattr(gateway, "cached_health", None)
        if callable(cached_fn):
            snap = cached_fn()

    npu_line = build_npu_diagnostics_line(npu_state)

    pool_lines: list[str] = []
    if pool is not None:
        try:
            from sonder_runtime.adapters.inference.pool_model_catalog import (
                cached_model_capability_lines,
            )

            pool_lines = list(cached_model_capability_lines(pool))
        except Exception:  # noqa: BLE001 - diagnostics must stay resilient
            pool_lines = []

    report = build_acceleration_status(
        prewarm=prewarm_raw,
        scheduler=default_w2_scheduler_snapshot(scheduler, training_active=training_active),
        prepacker=prepacker_raw,
        sonder_inference=_extract_si_projection(snap),
        npu_diagnostics_line=npu_line,
        pool_capability_lines=pool_lines,
    )
    if observatory_producer is not None and hasattr(observatory_producer, "emit_acceleration_status"):
        try:
            producer_any: Any = observatory_producer
            producer_any.emit_acceleration_status(
                report,
                session_id=session_id,
                run_id=run_id,
                correlation_id=correlation_id,
            )
        except Exception:  # noqa: BLE001 - observability must never break read-only status
            pass
    return report


__all__ = [
    "build_npu_diagnostics_line",
    "cached_npu_status_snapshot",
    "collect_acceleration_status",
    "default_w2_scheduler_snapshot",
    "get_kv_prefix_gateway",
    "get_kv_prefix_revoke_stats",
    "resolve_active_sonder_inference_gateway",
    "revoke_kv_prefix_hint",
]
