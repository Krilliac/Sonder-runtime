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
from typing import Any

logger = logging.getLogger(__name__)

REPROMPT_PREDICTION_DOCTOR_SCHEMA = "sonder.runtime.reprompt_prediction_doctor/1"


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
    elif health_payload is not None:
        si_decode_telemetry = summarize_decode_telemetry(health_payload, source="supplied")
    else:
        si_decode_telemetry = summarize_decode_telemetry(None, source="unavailable")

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


__all__ = [
    "REPROMPT_PREDICTION_DOCTOR_SCHEMA",
    "bounded_join",
    "reprompt_prediction_doctor_summary",
    "summarize_inference_node_diagnostics",
    "summarize_memory_quality",
    "summarize_self_heal",
    "summarize_worker_probe",
]
