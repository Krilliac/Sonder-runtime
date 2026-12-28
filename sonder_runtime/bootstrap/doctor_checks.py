"""Policy helpers for read-only bootstrap health checks.

The bootstrap doctor boundary owns how self-heal findings become a doctor
result.  The legacy self-heal module and environment selection remain injected
by the compatibility entrypoint so this packaged boundary does not acquire a
root-module dependency.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sonder_runtime.adapters.fleet_admission import PressureGateway

logger = logging.getLogger(__name__)

REPROMPT_PREDICTION_DOCTOR_SCHEMA = "sonder.runtime.reprompt_prediction_doctor/1"
CPU_PLAYGROUND_READINESS_SCHEMA = "sonder.runtime.cpu_playground_readiness/1"
_MAX_CPU_PLAYGROUND_HEALTH_BYTES = 262_144


def bounded_join(items: Sequence[str], *, limit: int = 8) -> str:
    """Join ``items`` with a bound on how many are rendered.

    A doctor detail line must stay legible even when a deployment configures
    many worker endpoints or has many resident models. Beyond ``limit`` this
    appends a ``+N more`` marker instead of growing the line unboundedly.
    """
    values = list(items)
    if len(values) <= limit:
        return ", ".join(values)
    shown = ", ".join(values[:limit])
    return "%s, +%d more" % (shown, len(values) - limit)


def summarize_self_heal(
    check: Callable[[str], Iterable[Any]],
    db_path: str,
) -> dict[str, str]:
    """Run an injected self-heal inspection and summarize its findings.

    This function is deliberately read-only: ``check`` is the inspection
    collaborator, and no repair operation is exposed or invoked here.
    """
    logger.debug(f"summarize_self_heal: running check against db_path={db_path!r}")
    try:
        issues = check(db_path)
    except Exception as exc:  # noqa: BLE001 - a doctor check must not abort
        logger.error(f"self-heal check failed, degrading to skipped", exc_info=True)
        logger.warning(f"self-heal check raised an exception, degrading to skipped: {type(exc).__name__}")
        logger.debug(f"summarize_self_heal: check raised: {exc}")
        return {
            "status": "skipped",
            "detail": "self-heal check failed (%s)" % exc,
        }
    issues = tuple(issues)
    repairable = sum(1 for issue in issues if getattr(issue, "repairable", False))
    logger.info(f"self-heal check completed, issues={len(issues)}, repairable={repairable}")
    logger.debug(f"summarize_self_heal: found {len(issues)} issue(s), {repairable} repairable")
    if not issues:
        return {"status": "ok", "detail": "no issues"}
    status = "warn" if repairable == len(issues) else "fail"
    if repairable > 0:
        logger.warning(f"self-heal found {len(issues)} issue(s), {repairable} repairable -- consider running repair")
        return {
            "status": status,
            "detail": "%d issue(s), %d repairable" % (len(issues), repairable),
            "hint": "self_heal_repair",
        }
    return {
        "status": status,
        "detail": "%d issue(s), %d repairable" % (len(issues), repairable),
    }


def summarize_worker_probe(
    up: Sequence[str],
    down: Sequence[str],
    total: int,
) -> dict[str, str]:
    """Roll up per-worker Ollama probe results into one doctor status.

    ``up`` and ``down`` hold ``"host: detail"`` strings for the workers that
    answered and the ones that did not; ``total`` is the configured worker
    count (``len(up) + len(down)`` may be less than ``total`` only if a caller
    mis-tallies, so callers must account for every worker in one bucket).
    """
    logger.info(f"worker probe completed, up={len(up)}/{total}, down={len(down)}/{total}")
    logger.debug(f"summarize_worker_probe: up={len(up)}, down={len(down)}, total={total}")
    if not up:
        logger.critical(f"all {total} configured worker(s) are unreachable -- no inference capacity available, pool is fully degraded")
        logger.error(f"all {total} configured worker(s) are unreachable, inference pool is fully degraded")
        logger.warning(f"all {total} configured worker(s) are unreachable, pool is fully degraded")
        return {
            "status": "fail",
            "detail": "%d/%d worker(s) unreachable: %s" % (
                len(down), total, bounded_join(down)
            ),
        }
    if down:
        logger.warning(f"pool running with fewer workers than configured: {len(up)}/{total} reachable, {len(down)} unreachable")
        return {
            "status": "warn",
            "detail": "%d/%d worker(s) unreachable: %s | reachable: %s" % (
                len(down), total, bounded_join(down), bounded_join(up)
            ),
        }
    return {
        "status": "ok",
        "detail": "%d worker(s) reachable: %s" % (total, bounded_join(up)),
    }


def summarize_memory_quality(
    connect: Callable[[str], Any],
    audit: Callable[[Any], Mapping[str, Any]],
    db_path: str,
) -> dict[str, str]:
    """Run and summarize a read-only memory-quality audit.

    ``connect`` and ``audit`` are injected so this bootstrap policy owns the
    diagnostic decision without importing legacy root modules.  The opened
    connection is always closed, including when the audit raises.
    """
    logger.debug(f"summarize_memory_quality: auditing db_path={db_path!r}")
    try:
        conn = connect(db_path)
    except Exception as exc:  # noqa: BLE001 - doctor checks must degrade safely
        logger.error(f"memory quality check cannot open database at db_path={db_path!r}, degrading to skipped", exc_info=True)
        logger.warning(f"memory quality check cannot open database, degrading to skipped: {type(exc).__name__}")
        return {"status": "skipped", "detail": "cannot open memory db (%s)" % exc}
    try:
        findings = audit(conn)
    except Exception as exc:  # noqa: BLE001 - doctor checks must degrade safely
        logger.error(f"memory quality audit failed, degrading to skipped", exc_info=True)
        logger.warning(f"memory quality audit failed, degrading to skipped: {type(exc).__name__}")
        return {"status": "skipped", "detail": "audit failed (%s)" % exc}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    logger.info(f"memory quality audit completed, findings={len(findings)}")
    logger.debug(f"summarize_memory_quality: audit returned {len(findings)} finding keys")
    severe = sum(
        int(findings.get(name, 0))
        for name in ("path_or_secret_like", "missing_fts", "orphan_fts")
    )
    hygiene = sum(
        int(findings.get(name, 0))
        for name in (
            "exact_duplicate_prunable",
            "no_embedding",
            "vague_without_anchor",
        )
    )
    total = int(findings.get("total_lessons", 0))
    if severe:
        logger.warning(f"memory quality audit found {severe} severe issue(s) in {total} lessons -- investigate path/secret leaks or FTS corruption")
        return {
            "status": "fail",
            "detail": "%d lessons, %d severe issue(s)" % (total, severe),
            "hint": "memory_privacy_review",
        }
    if hygiene:
        logger.warning(f"memory quality audit found {hygiene} hygiene issue(s) in {total} lessons -- consider running quality repair")
        return {
            "status": "warn",
            "detail": "%d lessons, %d hygiene issue(s)" % (total, hygiene),
            "hint": "memory_quality_repair",
        }
    return {"status": "ok", "detail": "%d lessons clean" % total}


def summarize_inference_node_diagnostics(report: Mapping[str, Any]) -> dict[str, str]:
    """Roll up a structured ``inspect_inference_nodes`` report into a doctor verdict."""
    primary = report.get("primary")
    primary_map = primary if isinstance(primary, Mapping) else {}
    primary_state = str(primary_map.get("state") or "error")
    workers_raw = report.get("workers")
    worker_rows = [row for row in workers_raw if isinstance(row, Mapping)] if isinstance(workers_raw, list) else []
    summary = str(report.get("summary") or "").strip()

    if primary_state == "absent" and not worker_rows:
        return {
            "status": "skipped",
            "detail": str(primary_map.get("detail") or "node GPU pool endpoint unavailable"),
        }
    if primary_state == "error" and not any(row.get("state") == "ok" for row in worker_rows):
        return {
            "status": "warn",
            "detail": str(primary_map.get("detail") or "node GPU pool inspection failed"),
        }
    failed_workers = [
        "%s (%s)" % (str(row.get("base_url") or "worker"), str(row.get("detail") or "error"))
        for row in worker_rows
        if row.get("state") == "error"
    ]
    if failed_workers:
        detail = "; ".join(
            part for part in (summary, "worker node errors: %s" % bounded_join(failed_workers)) if part
        )
        return {"status": "warn", "detail": detail or "worker node inspection errors"}
    return {
        "status": "ok",
        "detail": summary or "node reported no GPU pool metadata",
    }


def _int_or_zero(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _extract_tool_calling_posture(
    document: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Extract scrubbed ``mode``/``structured_grammar`` tool posture from SI payloads."""
    if not isinstance(document, Mapping):
        return None
    from sonder_runtime.domain.model_catalog import normalize_tool_calling_posture

    candidates: list[object] = [document.get("tool_calling_posture")]
    for parent_key in ("sonder", "runtime"):
        parent = document.get(parent_key)
        if isinstance(parent, Mapping):
            candidates.append(parent.get("tool_calling_posture"))
    models_raw = document.get("models")
    if isinstance(models_raw, list):
        for item in models_raw:
            if not isinstance(item, Mapping):
                continue
            candidates.append(item.get("tool_calling_posture"))
            sonder_ext = item.get("sonder")
            if isinstance(sonder_ext, Mapping):
                candidates.append(sonder_ext.get("tool_calling_posture"))
    for raw in candidates:
        normalized = normalize_tool_calling_posture(raw)
        if normalized is not None:
            return _scrub_doctor_dict(normalized)
    return None


def _safe_gateway_attr(obj: object, name: str) -> object | None:
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 - non-probing lookup must stay resilient
        return None


def _resolve_active_pressure_gateway(
    gateway: object | None,
    owner: object | None,
    *,
    resolved_gateway: object | None = None,
) -> PressureGateway | None:
    """Resolve an active ``PressureGateway`` from ``gateway``, ``owner``, or loaded ``runtime.server``."""
    from collections import deque
    import sys

    from sonder_runtime.adapters.fleet_admission import PressureGateway

    max_nodes = 16
    max_depth = 6
    candidates: list[tuple[object, int]] = []
    if gateway is not None:
        candidates.append((gateway, 0))
    if resolved_gateway is not None and resolved_gateway is not gateway:
        candidates.append((resolved_gateway, 0))
    target: object | None = owner
    if callable(target):
        try:
            target = target()
        except Exception:  # noqa: BLE001 - non-probing lookup must stay resilient
            target = None
    if target is None and gateway is None:
        target = sys.modules.get("runtime.server")
    if target is not None:
        graph = _safe_gateway_attr(target, "_APP_GRAPH")
        if graph is None:
            graph = target
        gw_root = _safe_gateway_attr(graph, "model_gateway")
        if gw_root is None:
            gw_root = graph
        if gw_root is not None:
            candidates.append((gw_root, 0))

    seen: set[int] = set()
    queue: deque[tuple[object, int]] = deque(candidates)
    while queue and len(seen) < max_nodes:
        cand, depth = queue.popleft()
        if cand is None or id(cand) in seen:
            continue
        seen.add(id(cand))
        if isinstance(cand, PressureGateway):
            return cand
        if depth >= max_depth:
            continue
        for attr in ("inner", "_inner", "_gateway", "gateway"):
            nested = _safe_gateway_attr(cand, attr)
            if nested is not None and id(nested) not in seen:
                queue.append((nested, depth + 1))
    return None


def reprompt_prediction_doctor_summary(
    *,
    reprompt_service: object | None = None,
    authorized_scope: object | None = None,
    next_prompt_service: object | None = None,
    calibration_gate: object | None = None,
    gateway: object | None = None,
    owner: object | None = None,
    sidecar_meta: Mapping[str, object] | None = None,
    sidecar_path: Path | str | None = None,
    allowed_root: Path | str | None = None,
    igpu_available: bool = False,
    training_active: bool = True,
    kv_hint_inspect: Mapping[str, object] | None = None,
    w2_tier_plan: Mapping[str, object] | None = None,
    health_payload: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build a unified read-only, content-free RePrompt/Prediction doctor summary.

    Wraps the closed-key ``sonder.runtime.prediction_reprompt_status/1`` payload
    under ``prediction_reprompt_status`` without adding extra keys to it, so
    Observatory's closed-key parsers stay strictly compatible.
    """
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        SonderInferenceGateway,
        summarize_decode_telemetry,
    )
    from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
        RePromptWakeupService,
    )
    from sonder_runtime.application.observability.prediction_reprompt_status import (
        build_prediction_reprompt_status,
    )
    from sonder_runtime.bootstrap.acceleration_status import (
        get_gateway_capability_support,
        resolve_active_sonder_inference_gateway,
    )
    from sonder_runtime.bootstrap.prediction_reprompt_status import (
        collect_prediction_reprompt_status,
    )

    report = collect_prediction_reprompt_status(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        next_prompt_service=next_prompt_service,
        calibration_gate=calibration_gate,
        gateway=gateway,
        owner=owner,
        sidecar_meta=sidecar_meta,
        sidecar_path=sidecar_path,
        allowed_root=allowed_root,
        igpu_available=igpu_available,
        training_active=training_active,
        kv_hint_inspect=kv_hint_inspect,
        w2_tier_plan=w2_tier_plan,
    )
    authorized_scope_ok = report.get("authorized_scope_ok") is True
    rp_raw = report.get("reprompt_hooks")
    rp_map: Mapping[str, object] = rp_raw if isinstance(rp_raw, Mapping) else {}
    pred_raw = report.get("prediction")
    pred_map: Mapping[str, object] = pred_raw if isinstance(pred_raw, Mapping) else {}

    reprompt_enabled = False
    journal_enabled: bool | None = None
    outbox_sequence: int | None = None
    kv_prefix_prewarm: dict[str, object] | None = None
    if isinstance(reprompt_service, RePromptWakeupService):
        reprompt_enabled = True
        if authorized_scope_ok and authorized_scope is not None:
            journal_enabled = bool(reprompt_service.journal_enabled)
            outbox_sequence = int(reprompt_service.outbox_sequence)
            try:
                raw_kv_prewarm = reprompt_service.kv_prefix_status_summary(
                    authorized_scope=authorized_scope,
                )
            except (PermissionError, ValueError):
                authorized_scope_ok = False
                journal_enabled = None
                outbox_sequence = None
                kv_prefix_prewarm = {
                    "status": "unauthorized_scope",
                    "authorized": False,
                    "enabled": False,
                    "lease_state": "masked",
                    "has_gate": False,
                    "calibration": None,
                }
            else:
                if (
                    raw_kv_prewarm.get("authorized") is False
                    or raw_kv_prewarm.get("status") == "unauthorized_scope"
                ):
                    authorized_scope_ok = False
                    journal_enabled = None
                    outbox_sequence = None
                    kv_prefix_prewarm = {
                        "status": "unauthorized_scope",
                        "authorized": False,
                        "enabled": False,
                        "lease_state": "masked",
                        "has_gate": False,
                        "calibration": None,
                    }
                else:
                    kv_prefix_prewarm = dict(raw_kv_prewarm)
        else:
            kv_prefix_prewarm = {
                "status": "unauthorized_scope",
                "authorized": False,
                "enabled": False,
                "lease_state": "masked",
                "has_gate": False,
                "calibration": None,
            }

    if not authorized_scope_ok:
        if report.get("authorized_scope_ok") is not False:
            report = build_prediction_reprompt_status(authorized_scope_ok=False)
        rp_map = {"status": "unauthorized_scope"}
        pred_map = {"status": "unauthorized_scope"}

    ci_triage_observations: dict[str, int] | None = None
    if authorized_scope_ok and isinstance(reprompt_service, RePromptWakeupService):
        try:
            hist_data = json.loads(reprompt_service.ci_triage_history.dump())
        except (ValueError, TypeError):
            hist_data = None
        if (
            isinstance(hist_data, list)
            and len(hist_data) == 3
            and isinstance(hist_data[1], Mapping)
            and isinstance(hist_data[2], list)
        ):
            resolved_count = sum(
                int(cell[1])
                for cell in hist_data[2]
                if isinstance(cell, list) and len(cell) == 2 and type(cell[1]) is int and cell[1] >= 0
            )
            ci_triage_observations = {
                "tracked_checks": len(hist_data[1]),
                "resolved_incidents": resolved_count,
            }

    raw_w2_plan = report.get("w2_tier_plan")
    raw_w2_bundle = report.get("w2_bundle")
    plan_map: Mapping[str, object] = raw_w2_plan if isinstance(raw_w2_plan, Mapping) else {}
    bundle_map: Mapping[str, object] = raw_w2_bundle if isinstance(raw_w2_bundle, Mapping) else {}
    bundle_groups = _int_or_zero(bundle_map.get("had32_groups"))
    meets_floor = (
        plan_map.get("meets_2048_floor") is True
        if "meets_2048_floor" in plan_map
        else (bundle_groups >= 2048)
    )
    w2_summary: dict[str, object] = {
        "bundle_status": bundle_map.get("status", "unconfigured"),
        "execution_tier": plan_map.get("execution_tier") or bundle_map.get("execution_tier"),
        "had32_groups": plan_map.get("had32_groups", bundle_groups),
        "meets_2048_floor": meets_floor,
        "training_active": plan_map.get("training_active", training_active),
        "reason": plan_map.get("reason"),
    }

    cap_raw = get_gateway_capability_support(gateway=gateway, owner=owner)
    gateway_capabilities: dict[str, object] = {
        "rerank": cap_raw.get("rerank"),
        "fim": cap_raw.get("fim"),
        "structured_output": cap_raw.get("structured_output"),
        "logprobs": cap_raw.get("logprobs"),
        "embeddings": cap_raw.get("embeddings"),
        "cached": cap_raw.get("cached") is True,
        "stale": cap_raw.get("stale") is True,
    }
    active_gw = gateway if gateway is not None else resolve_active_sonder_inference_gateway(owner)
    if isinstance(active_gw, SonderInferenceGateway):
        si_decode_telemetry: dict[str, object] = active_gw.decode_telemetry_summary(health_payload)
        cached_snap = active_gw.cached_health() if health_payload is None else None
        posture_doc: Mapping[str, object] | None = (
            health_payload
            if health_payload is not None
            else (
                cached_snap.document
                if cached_snap is not None and isinstance(cached_snap.document, Mapping)
                else None
            )
        )
    elif health_payload is not None:
        si_decode_telemetry = summarize_decode_telemetry(health_payload, source="supplied")
        posture_doc = health_payload
    else:
        si_decode_telemetry = summarize_decode_telemetry(None, source="unavailable")
        posture_doc = None
    si_tool_calling_posture = _extract_tool_calling_posture(posture_doc)

    summary: dict[str, object] = {
        "schema": REPROMPT_PREDICTION_DOCTOR_SCHEMA,
        "authorized_scope_ok": authorized_scope_ok,
        "reprompt": {
            "enabled": reprompt_enabled if authorized_scope_ok else False,
            "status": (
                "unauthorized_scope"
                if not authorized_scope_ok
                else rp_map.get("status", "unbound")
            ),
            "journal_enabled": journal_enabled,
            "outbox_sequence": outbox_sequence,
            "active_watches": _int_or_zero(rp_map.get("active_watches")) if authorized_scope_ok else 0,
            "pending_wakeups": _int_or_zero(rp_map.get("pending_wakeups")) if authorized_scope_ok else 0,
            "recipe_count": _int_or_zero(rp_map.get("recipe_count")) if authorized_scope_ok else 0,
            "dispatched_hooks": _int_or_zero(rp_map.get("dispatched_hooks")) if authorized_scope_ok else 0,
        },
        "next_prompt": {
            "status": (
                "unauthorized_scope"
                if not authorized_scope_ok
                else pred_map.get("status", "unbound")
            ),
            "hit_count": _int_or_zero(pred_map.get("top1_hits")) if authorized_scope_ok else 0,
            "miss_count": _int_or_zero(pred_map.get("top1_misses")) if authorized_scope_ok else 0,
            "stale_revoke_count": _int_or_zero(pred_map.get("stale_revokes")) if authorized_scope_ok else 0,
            "p4_armed": (pred_map.get("p4_armed") is True) if authorized_scope_ok else False,
        },
        "w2": w2_summary,
        "gateway_capabilities": gateway_capabilities,
        "si_decode_telemetry": si_decode_telemetry,
        "ci_triage_observations": ci_triage_observations,
        "prediction_reprompt_status": report,
    }
    if si_tool_calling_posture is not None:
        summary["si_tool_calling_posture"] = si_tool_calling_posture
    pressure_gw = _resolve_active_pressure_gateway(
        gateway,
        owner,
        resolved_gateway=active_gw,
    )
    if pressure_gw is not None:
        summary["fleet_pressure"] = pressure_gw.pressure_counts()
    if kv_prefix_prewarm is not None:
        summary["kv_prefix_prewarm"] = kv_prefix_prewarm
    raw_kv_insp = report.get("kv_hint_inspect")
    if authorized_scope_ok and isinstance(raw_kv_insp, Mapping):
        summary["kv_hint_inspect"] = {
            "found": raw_kv_insp.get("found") is True,
            "dft_state_blob_bytes": _int_or_zero(raw_kv_insp.get("dft_state_blob_bytes")),
            "mtp_pending_h_len": _int_or_zero(raw_kv_insp.get("mtp_pending_h_len")),
            "pinned_entries": _int_or_zero(raw_kv_insp.get("pinned_entries")),
        }
    return summary


def _scrub_doctor_dict(payload: dict[str, object]) -> dict[str, object]:
    from sonder_runtime.application.observability.prediction_reprompt_status import (
        scrub_doctor_payload,
    )

    scrubbed: object = scrub_doctor_payload(payload)
    if isinstance(scrubbed, Mapping):
        return {str(k): v for k, v in scrubbed.items()}
    return {}


def _extract_gpu_spilled(document: Mapping[str, object]) -> bool:
    """Return ``True`` if any SI ``gpu_memory.spilled`` flag is strictly ``True``."""
    top_gpu = document.get("gpu_memory")
    if isinstance(top_gpu, Mapping) and top_gpu.get("spilled") is True:
        return True
    runtime_obj = document.get("runtime")
    if isinstance(runtime_obj, Mapping):
        rt_gpu = runtime_obj.get("gpu_memory")
        if isinstance(rt_gpu, Mapping) and rt_gpu.get("spilled") is True:
            return True
    backends = document.get("backends")
    if isinstance(backends, list):
        for entry in backends:
            if not isinstance(entry, Mapping):
                continue
            rt = entry.get("runtime")
            if not isinstance(rt, Mapping):
                continue
            gpu_mem = rt.get("gpu_memory")
            if isinstance(gpu_mem, Mapping) and gpu_mem.get("spilled") is True:
                return True
    return False


def _empty_cpu_playground_report(
    *,
    status: str,
    verdict: str,
    source: str,
) -> dict[str, object]:
    return _scrub_doctor_dict(
        {
            "schema": CPU_PLAYGROUND_READINESS_SCHEMA,
            "status": status,
            "coexistence_verdict": verdict,
            "ready": False,
            "cpu_only_policy": False,
            "gpu_spilled": False,
            "zero_gpu_safe": False,
            "resident_models": 0,
            "fused_q4_cpu_moe_swiglu": None,
            "cplm_max_pointer_key_bytes": None,
            "cplm_resident_payload_bytes": None,
            "source": source,
        }
    )


def probe_cpu_playground_readiness(
    *,
    base_url: str | None = None,
    health_payload: Mapping[str, object] | None = None,
    timeout_seconds: float = 2.0,
) -> dict[str, object]:
    """Strictly opt-in zero-GPU readiness probe for a local CPU playground.

    Never defaults to any port and never performs network I/O unless an explicit
    loopback-only ``http://`` ``base_url`` is supplied (with ``health_payload``
    omitted). Ambient HTTP proxies and redirects are disabled.
    """
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        fetch_loopback_json_health,
        parse_cplm_max_pointer_key_bytes,
        parse_cplm_resident_payload_bytes,
        parse_fused_q4_cpu_moe_swiglu,
    )

    doc: Mapping[str, object]
    source: str
    if health_payload is not None:
        if not isinstance(health_payload, Mapping):
            return _empty_cpu_playground_report(
                status="malformed_health",
                verdict="malformed_health",
                source="supplied",
            )
        doc = health_payload
        source = "supplied"
    elif base_url is not None:
        if not isinstance(base_url, str) or not base_url.strip():
            return _empty_cpu_playground_report(
                status="unconfigured",
                verdict="unconfigured",
                source="none",
            )
        fetch_status, fetched = fetch_loopback_json_health(
            base_url,
            timeout_seconds=timeout_seconds,
            max_bytes=_MAX_CPU_PLAYGROUND_HEALTH_BYTES,
        )
        if fetch_status != "ok" or fetched is None:
            return _empty_cpu_playground_report(
                status=fetch_status,
                verdict=fetch_status,
                source="none" if fetch_status == "refused_non_loopback" else "loopback_http",
            )
        doc = fetched
        source = "loopback_http"
    else:
        return _empty_cpu_playground_report(
            status="unconfigured",
            verdict="unconfigured",
            source="none",
        )

    ready = doc.get("status") == "ready"
    cpu_only_policy = doc.get("device_policy") == "cpu-only"
    gpu_spilled = _extract_gpu_spilled(doc)
    zero_gpu_safe = bool(cpu_only_policy and not gpu_spilled)
    q4_moe_proj = parse_fused_q4_cpu_moe_swiglu(doc)
    cplm_ptr_bytes = parse_cplm_max_pointer_key_bytes(doc)
    cplm_res_bytes = parse_cplm_resident_payload_bytes(doc)
    models_raw = doc.get("models")
    resident_models = (
        sum(
            1
            for item in models_raw
            if isinstance(item, Mapping) and item.get("resident") is True
        )
        if isinstance(models_raw, list)
        else 0
    )
    if gpu_spilled:
        coexistence_verdict = "gpu_spill_detected"
    elif not cpu_only_policy:
        coexistence_verdict = "not_cpu_only"
    elif ready and zero_gpu_safe and resident_models >= 1:
        coexistence_verdict = "ready_zero_gpu"
    else:
        coexistence_verdict = "starting_or_no_resident_model"

    status = "ok" if coexistence_verdict == "ready_zero_gpu" else "degraded"
    return _scrub_doctor_dict(
        {
            "schema": CPU_PLAYGROUND_READINESS_SCHEMA,
            "status": status,
            "coexistence_verdict": coexistence_verdict,
            "ready": ready,
            "cpu_only_policy": cpu_only_policy,
            "gpu_spilled": gpu_spilled,
            "zero_gpu_safe": zero_gpu_safe,
            "resident_models": resident_models,
            "fused_q4_cpu_moe_swiglu": q4_moe_proj.to_dict() if q4_moe_proj is not None else None,
            "cplm_max_pointer_key_bytes": cplm_ptr_bytes,
            "cplm_resident_payload_bytes": cplm_res_bytes,
            "source": source,
        }
    )


def probe_si_capabilities_doctor_summary(
    *,
    gateway: object | None = None,
    owner: object | None = None,
    model: str | None = None,
    capabilities: Sequence[str] | None = None,
    timeout_seconds: float = 10.0,
    force: bool = False,
) -> dict[str, object]:
    """Explicitly opt-in active Sonder Inference capability probe summary for doctor.

    Never invoked automatically unless the caller passes ``--probe-si-capabilities``.
    """
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        SonderInferenceGateway,
    )
    from sonder_runtime.adapters.inference.sonder_inference_probe import (
        CapabilityProbeResult,
    )
    from sonder_runtime.bootstrap.acceleration_status import (
        resolve_active_sonder_inference_gateway,
    )

    active_gw = (
        gateway
        if gateway is not None
        else resolve_active_sonder_inference_gateway(owner)
    )
    if not isinstance(active_gw, SonderInferenceGateway):
        return _scrub_doctor_dict(
            {
                "status": "unavailable",
                "results": {},
                "reason": "gateway_unavailable",
            }
        )
    try:
        raw_results = active_gw.probe_active_capabilities(
            model=model,
            timeout_seconds=timeout_seconds,
            force=force,
            capabilities=capabilities,
        )
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return _scrub_doctor_dict(
            {
                "status": "error",
                "results": {},
                "reason": type(exc).__name__,
            }
        )
    serialized: dict[str, object] = {}
    for name, item in raw_results.items():
        if isinstance(item, CapabilityProbeResult):
            serialized[str(name)] = {
                "capability": item.capability,
                "advertised": item.advertised,
                "supported": item.supported,
                "reason_code": item.reason_code,
                "dimensions": item.dimensions,
            }
    return _scrub_doctor_dict(
        {
            "status": "ok",
            "results": serialized,
            "reason": "",
        }
    )


__all__ = [
    "CPU_PLAYGROUND_READINESS_SCHEMA",
    "REPROMPT_PREDICTION_DOCTOR_SCHEMA",
    "bounded_join",
    "probe_cpu_playground_readiness",
    "probe_si_capabilities_doctor_summary",
    "reprompt_prediction_doctor_summary",
    "summarize_inference_node_diagnostics",
    "summarize_memory_quality",
    "summarize_self_heal",
    "summarize_worker_probe",
]
