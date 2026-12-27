"""``python -m sonder_runtime`` — production command surface (SPEC-2 WP1).

Commands:

    serve         run the HTTP adapter (preflight first, fail closed)
    mcp           run the MCP adapter
    repl          run the interactive REPL
    preflight     run startup checks and report without binding
    doctor        consolidated read-only runtime health report
    status        local runtime/build/schema status
    next-prompt   predict ranked read-only follow-up prompts
    diagnostics   privacy-safe diagnostic bundle (redacted)
    config        show the effective redacted configuration
    migrate       apply pending schema migrations
    backup        create / verify / list / prune backups
    restore       verify / apply a backup into an empty directory, or
                  rehearse restore + failed-upgrade rollback in a disposable tree
    drain         request graceful drain of a running server
    smoke         minimal end-to-end check without a real model
    control-state-rehearsal  collect disposable provider evidence without promotion
    eval-history  inspect or explicitly record precomputed evaluation evidence
    openrouter    list OpenRouter models / account credits, map a tier to a model
    anthropic     Anthropic provider status: key slots, SDK, today's spend vs cap
    models        cloud-refresh: retire / record / ladder-rebind Ollama cloud models
    editor-stdio  run the bounded newline-delimited editor interchange stdio transport
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import stat
import sys
from pathlib import Path

from sonder_runtime.adapters.persistence.migrations import STORE_NAMES
from sonder_runtime.domain.artifact_mobility_label import is_public_mobility_label
from sonder_runtime.platform import config as sonder_config
from sonder_runtime.platform import feature_gates
from sonder_runtime.platform.config_files import record_config_paths, resolve_config_file
from sonder_runtime.platform import paths as runtime_paths
from sonder_runtime.platform import version as sonder_version
from sonder_runtime.application.command_surface import McpCommand
from sonder_runtime.bootstrap.legacy_mcp import build_legacy_server_mcp_runtime
from sonder_runtime.interfaces.cli.playbooks import (
    add_parser as add_playbooks_parser,
    configure_store_factory as configure_playbook_surface,
)


def _cli_overrides(args) -> dict:
    overrides = {}
    for item in getattr(args, "set", None) or []:
        if "=" not in item:
            raise sonder_config.ConfigError(
                [f"--set expects section.key=value, got {item!r}"]
            )
        key, _, value = item.partition("=")
        overrides[key.strip()] = value.strip()
    return overrides


def _load_config(args) -> "sonder_config.SonderConfig":
    overrides = _cli_overrides(args)
    # Preserve the legacy ``python sonder_serve.py [port]`` launcher contract
    # for the packaged ``python -m sonder_runtime serve [port]`` entrypoint.
    if getattr(args, "port", None) is not None:
        overrides["server.port"] = str(args.port)
    toml_path = _configured_path(getattr(args, "config", None), "SONDER_CONFIG", "sonder.toml")
    secrets_path = _configured_path(getattr(args, "secrets", None), "SONDER_SECRETS", "sonder.env")
    config = sonder_config.load_config(
        toml_path, secrets_path=secrets_path, overrides=overrides or None
    )
    # Let in-process readers (bootstrap tools, doctor) read the same files.
    record_config_paths(toml_path, secrets_path)
    return config


def _configured_path(explicit, env_name: str, filename: str):
    """Resolve the one user-global config location without requiring flags.

    An explicit CLI/environment path is authoritative and therefore reported if
    it is missing.  The conventional per-user file is optional: first-run
    installations continue to use the typed safe defaults until it exists.
    """
    return resolve_config_file(
        explicit, env_name, filename, sonder_config.sonder_paths.default_home()
    )


def _redactor_for_config(config):
    """Create the common redactor before compatibility env export occurs."""
    from sonder_runtime.platform.logging import redactor_for_config

    return redactor_for_config(config, env=os.environ)


def _emit(payload: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
        return
    def walk(value, indent=0):
        pad = "  " * indent
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, (dict, list)):
                    print(f"{pad}{key}:")
                    walk(item, indent + 1)
                else:
                    print(f"{pad}{key}: {item}")
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (dict, list)):
                    walk(item, indent)
                    print()
                else:
                    print(f"{pad}- {item}")
    walk(payload)


_REHEARSAL_PREFIX = "rehearsal-"
_REHEARSAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_REHEARSAL_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_REHEARSAL_SEQUENCE = (1 << 63) - 1


def _contains_rehearsal_literal(argv: list[str]) -> bool:
    """Identify raw invocations that could expose rehearsal-only input."""
    return any(value == "control-state-rehearsal" for value in argv)


def _rehearsal_report(status: str, *, reason: str | None = None) -> dict[str, object]:
    """Return the stable, content-free report shared by every outcome.

    The explicit command can collect provider transport evidence, but it never
    owns a runtime transition.  Keep these properties present for success and
    every refusal so callers cannot mistake a capability declaration or fence
    receipt for automatic availability.
    """
    report: dict[str, object] = {
        "schema": "sonder.control-state-rehearsal.v1",
        "status": status,
        "evidence_scope": "process-boundary-transport-rehearsal",
        "promotion_attempted": False,
        "automatic_takeover_available": False,
        "automatic_failback_available": False,
    }
    if reason is not None:
        report["reason"] = reason
    return report


def _emit_rehearsal_report(args, report: dict[str, object]) -> None:
    """Emit a report without config paths, transport bodies, or exceptions."""
    _emit(report, as_json=bool(getattr(args, "json", False)))


def _rehearsal_identity(value: object) -> bool:
    return isinstance(value, str) and _REHEARSAL_ID.fullmatch(value) is not None


def _rehearsal_request_error(args) -> str | None:
    """Reject all caller-controlled scope before config/factory/provider work."""
    config_path = getattr(args, "config", None)
    if not isinstance(config_path, str) or not config_path.strip():
        return "configuration_invalid"
    secrets_path = getattr(args, "secrets", None)
    if secrets_path is not None and (
        not isinstance(secrets_path, str) or not secrets_path.strip()
    ):
        return "configuration_invalid"

    confirmation = getattr(args, "confirm_fence", None)
    new_owner_id = getattr(args, "new_owner_id", None)
    if confirmation is not None and confirmation != "external-fence":
        return "invalid_confirmation"
    if confirmation == "external-fence" and not new_owner_id:
        return "new_owner_required"
    if confirmation is None and new_owner_id is not None:
        return "new_owner_without_confirmation"

    event_id = getattr(args, "event_id", None)
    if (
        not _rehearsal_identity(event_id)
        or not event_id.startswith(_REHEARSAL_PREFIX)
        or len(event_id) == len(_REHEARSAL_PREFIX)
    ):
        return "rehearsal_event_required"
    resource_id = getattr(args, "resource_id", None)
    if (
        not _rehearsal_identity(resource_id)
        or not resource_id.startswith(_REHEARSAL_PREFIX)
        or len(resource_id) == len(_REHEARSAL_PREFIX)
    ):
        return "rehearsal_resource_required"
    if getattr(args, "resource_kind", None) != "job":
        return "rehearsal_job_required"
    if not _rehearsal_identity(new_owner_id) and new_owner_id is not None:
        return "new_owner_invalid"
    for field, reason in (("owner_epoch", "owner_epoch_invalid"), ("sequence", "sequence_invalid")):
        value = getattr(args, field, None)
        if type(value) is not int or not 1 <= value <= _MAX_REHEARSAL_SEQUENCE:
            return reason
    if not isinstance(getattr(args, "payload_digest", None), str) or (
        _REHEARSAL_DIGEST.fullmatch(args.payload_digest) is None
    ):
        return "payload_digest_invalid"
    return None


def _rehearsal_config_boundary(config) -> tuple[str, str, str] | None:
    """Return configured rehearsal identities without constructing a provider.

    The factory remains the canonical topology validator.  This narrow preflight
    only prevents a command-line request from reaching it with a non-disposable
    cluster or an uninspectable peer identity.
    """
    section = getattr(config, "control_state_rehearsal", None)
    cluster_id = getattr(section, "cluster_id", None)
    local_id = getattr(section, "node_id", None)
    compute = getattr(config, "compute", None)
    nodes = getattr(compute, "nodes", None)
    if (
        not _rehearsal_identity(cluster_id)
        or not cluster_id.startswith(_REHEARSAL_PREFIX)
        or len(cluster_id) == len(_REHEARSAL_PREFIX)
        or not _rehearsal_identity(local_id)
        or type(nodes) is not tuple
        or len(nodes) != 1
    ):
        return None
    peer_id = getattr(nodes[0], "node_id", None)
    if not _rehearsal_identity(peer_id) or peer_id == local_id:
        return None
    return cluster_id, local_id, peer_id


def _rehearsal_event_report(event, acknowledgement) -> dict[str, object]:
    """Select only bounded, non-payload evidence from exact receipts."""
    return {
        "cluster_id": event.cluster_id,
        "event": {
            "event_id": event.event_id,
            "resource_kind": event.resource_kind,
            "resource_id": event.resource_id,
            "owner_id": event.owner_id,
            "owner_epoch": event.owner_epoch,
            "sequence": event.sequence,
        },
        "acknowledgement": {
            "provider_id": acknowledgement.provider_id,
            "durable": acknowledgement.durable,
            "data_replica_ids": list(acknowledgement.data_replica_ids),
            "witness_ids": list(acknowledgement.witness_ids),
            "data_replica_count": acknowledgement.data_replica_count,
        },
    }


def cmd_control_state_rehearsal(args) -> int:
    """Collect one disposable provider evidence page; never promote an owner."""
    request_error = _rehearsal_request_error(args)
    if request_error is not None:
        _emit_rehearsal_report(args, _rehearsal_report("rejected", reason=request_error))
        return 2

    try:
        config = _load_config(args)
    except (OSError, UnicodeError, sonder_config.ConfigError):
        _emit_rehearsal_report(
            args, _rehearsal_report("rejected", reason="configuration_invalid")
        )
        return 2

    boundary = _rehearsal_config_boundary(config)
    if boundary is None:
        _emit_rehearsal_report(
            args, _rehearsal_report("rejected", reason="rehearsal_cluster_required")
        )
        return 2
    cluster_id, local_id, peer_id = boundary
    if args.confirm_fence == "external-fence" and args.new_owner_id != peer_id:
        _emit_rehearsal_report(
            args,
            _rehearsal_report("rejected", reason="new_owner_not_configured_peer"),
        )
        return 2

    # These imports are intentionally local.  Ordinary serve, MCP, and REPL
    # command composition must not obtain a rehearsal provider by importing the
    # production entrypoint.
    from .bootstrap.control_state_rehearsal import build_control_state_rehearsal
    from .domain.cluster_availability import ControlStateEvent
    from .domain.common.errors import DependencyUnavailable

    try:
        coordinator = build_control_state_rehearsal(config)
    except (TypeError, ValueError):
        _emit_rehearsal_report(
            args, _rehearsal_report("rejected", reason="configuration_invalid")
        )
        return 2

    try:
        event = ControlStateEvent(
            event_id=args.event_id,
            cluster_id=cluster_id,
            resource_kind=args.resource_kind,
            resource_id=args.resource_id,
            owner_id=local_id,
            owner_epoch=args.owner_epoch,
            sequence=args.sequence,
            payload_digest=args.payload_digest,
        )
    except (TypeError, ValueError):
        _emit_rehearsal_report(
            args, _rehearsal_report("rejected", reason="invalid_request")
        )
        return 2

    try:
        acknowledgement = coordinator.append(event)
        page = coordinator.read(
            event.cluster_id,
            after_sequence=event.sequence - 1,
            limit=1,
        )
        if page != (event,):
            raise DependencyUnavailable("control-state rehearsal event page mismatch")
        payload = _rehearsal_report("collected")
        payload.update(_rehearsal_event_report(event, acknowledgement))
        if args.confirm_fence != "external-fence":
            _emit_rehearsal_report(args, payload)
            return 0

        attempt = coordinator.prepare_takeover(
            event.scope,
            event,
            new_owner_id=peer_id,
            acknowledgement=acknowledgement,
        )
    except DependencyUnavailable:
        _emit_rehearsal_report(
            args, _rehearsal_report("blocked", reason="dependency_unavailable")
        )
        return 1
    except Exception:
        _emit_rehearsal_report(
            args, _rehearsal_report("blocked", reason="internal_error")
        )
        return 1

    receipt = attempt.fence_receipt
    payload["fence"] = {
        "requested": True,
        "new_owner_id": peer_id,
        "receipt_id": receipt.receipt_id,
        "accepted": receipt.accepted,
        "external": receipt.external,
        "partition_state": receipt.partition_state.value,
        "decision": {
            "allowed": attempt.decision.allowed,
            "reason": attempt.decision.reason,
            "next_epoch": attempt.decision.next_epoch,
            "data_replica_count": attempt.decision.data_replica_count,
        },
    }
    if attempt.decision.allowed is not True:
        payload["status"] = "blocked"
        payload["reason"] = "takeover_evidence_denied"
        _emit_rehearsal_report(args, payload)
        return 1

    payload["status"] = "fence_evidence_collected"
    _emit_rehearsal_report(args, payload)
    return 0


def _run_preflight(config, *, check_ollama=True, ollama_timeout=5.0):
    """Resolve the host adapter only when an entry-point command needs it."""
    from .adapters.preflight_executor import PreflightExecutor
    from .application.preflight import PreflightService

    return PreflightService(PreflightExecutor()).run(
        config,
        check_ollama=check_ollama,
        ollama_timeout=ollama_timeout,
    )


def _configure_typed_inference_endpoint(config, *, bind_ca_bundle: bool = True) -> None:
    """Bind the typed Sonder Inference origin and optional CA bundle defensively."""
    from sonder_runtime.adapters.inference import ollama_endpoint

    inf = getattr(config, "inference", None)
    oll = getattr(config, "ollama", None)
    inf_url = getattr(inf, "url", "")
    ignored_url = sonder_config.ignored_ollama_url(getattr(oll, "url", ""), inf_url)
    if ignored_url:
        import logging
        logging.getLogger("sonder.cli").warning(
            "Ignoring deprecated [ollama].url (%s); using [inference].url (%s)",
            ignored_url,
            inf_url,
        )
    if inf_url:
        ollama_endpoint.configure_typed_endpoint(inf_url)
    if bind_ca_bundle:
        ca_bundle = getattr(inf, "ca_bundle", "") or getattr(oll, "ca_bundle", "")
        ollama_endpoint.configure_typed_ca_bundle(ca_bundle)


def cmd_preflight(args) -> int:
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    _configure_typed_inference_endpoint(config, bind_ca_bundle=False)
    report = _run_preflight(
        config, check_ollama=not args.skip_ollama
    )
    _emit(report.as_dict(), as_json=args.json)
    return 0 if report.ok else 1


def _config_redactor(config):
    """Build a redactor covering ``Redactor`` plus all non-blank ``config.secrets`` fields."""
    import dataclasses

    base_redactor = _redactor_for_config(config)
    extra_secrets: set[str] = set()
    secrets_obj = getattr(config, "secrets", None)
    if secrets_obj is not None:
        if dataclasses.is_dataclass(secrets_obj) and not isinstance(secrets_obj, type):
            for item in dataclasses.fields(secrets_obj):
                val = getattr(secrets_obj, item.name, "")
                if isinstance(val, str) and val.strip():
                    extra_secrets.add(val)
        elif isinstance(getattr(secrets_obj, "__dict__", None), dict):
            for val in vars(secrets_obj).values():
                if isinstance(val, str) and val.strip():
                    extra_secrets.add(val)
    ordered_extra = tuple(sorted(extra_secrets, key=len, reverse=True))

    class _CompositeRedactor:
        def redact(self, text: str) -> str:
            out = text
            for val in ordered_extra:
                if val in out:
                    out = out.replace(val, "[REDACTED]")
            return base_redactor.redact(out)

    return _CompositeRedactor()


def cmd_next_prompt(args) -> int:
    """Predict ranked, redacted next-prompt candidates (strictly read-only)."""
    from sonder_runtime.adapters.persistence.next_prompt_store import JsonNextPromptStore
    from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
    from sonder_runtime.domain.next_prompt import MAX_TOP_K, TurnContext
    from sonder_runtime.interfaces.repl.facades.next_prompt import render_predictions

    raw_top_k = getattr(args, "top_k", None)
    top_k = 3 if raw_top_k is None else int(raw_top_k)
    if top_k < 1 or top_k > MAX_TOP_K:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_arguments",
                            "message": f"--top-k must be between 1 and {MAX_TOP_K}",
                            "hint": f"pass --top-k with an integer from 1 to {MAX_TOP_K}",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(f"error: --top-k must be between 1 and {MAX_TOP_K}", file=sys.stderr)
        return 2
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    _configure_typed_home(config)
    redactor = _config_redactor(config)
    store = JsonNextPromptStore(redactor=redactor)
    service = NextPromptService(store=store, redactor=redactor.redact)
    ctx = TurnContext(
        last_prompt=str(getattr(args, "prompt", "") or ""),
        last_tool=str(getattr(args, "last_tool", "") or ""),
        outcome=str(getattr(args, "outcome", "ok") or "ok"),
    )
    preds = service.predict(ctx, top_k=top_k)
    if getattr(args, "json", False):
        _emit({"predictions": [item.as_dict() for item in preds]}, as_json=True)
    else:
        print(render_predictions(preds))
    return 0


def _operator_home(config) -> Path:
    state_cfg = getattr(config, "state", None)
    raw_home = getattr(state_cfg, "home", None)
    if raw_home:
        return Path(raw_home)
    return runtime_paths.default_home()


_LOOPBACK_SERVER_HOSTS = {
    "127.0.0.1": "127.0.0.1",
    "0.0.0.0": "127.0.0.1",
    "::1": "::1",
    "::": "::1",
    "[::1]": "::1",
    "localhost": "localhost",
}
_LOOPBACK_URL_HOSTS = {
    "127.0.0.1": "127.0.0.1",
    "::1": "::1",
    "localhost": "localhost",
}


def _resolve_loopback_target(config=None) -> tuple[str, str, int] | None:
    """Resolve strictly literal loopback ``(scheme, host, port)`` or ``None``."""
    from urllib.parse import urlsplit

    srv_cfg = getattr(config, "server", None)
    raw_host = getattr(srv_cfg, "host", None)
    raw_port = getattr(srv_cfg, "port", None)
    if (
        isinstance(raw_host, str)
        and raw_host.strip()
        and type(raw_port) is int
        and 1 <= raw_port <= 65535
    ):
        literal_host = _LOOPBACK_SERVER_HOSTS.get(raw_host.strip().lower())
        if literal_host is not None:
            return "http", literal_host, raw_port
        return None
    env_url = os.environ.get("SONDER_RUNTIME_URL", "").strip()
    if not env_url:
        return None
    try:
        parts = urlsplit(env_url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
        or parts.hostname is None
        or port is None
        or not 1 <= port <= 65535
    ):
        return None
    literal_host = _LOOPBACK_URL_HOSTS.get(parts.hostname.lower())
    if literal_host is None:
        return None
    return parts.scheme, literal_host, port


def _resolve_gateway_coalescing_snapshot(
    config=None,
) -> tuple[str, dict[str, object] | None]:
    """Return ``(state, snapshot)`` from in-process gateway or literal loopback diagnostics."""
    import http.client

    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        get_process_gateway_coalescing,
    )

    has_gateway, snap = get_process_gateway_coalescing()
    if has_gateway:
        if snap is None:
            return "not_observed", None
        return "ready", snap

    target = _resolve_loopback_target(config)
    if target is None:
        return "unavailable", None
    scheme, literal_host, port = target
    conn: http.client.HTTPConnection | None = None
    try:
        conn = (
            http.client.HTTPSConnection(literal_host, port, timeout=0.35)
            if scheme == "https"
            else http.client.HTTPConnection(literal_host, port, timeout=0.35)
        )
        conn.request(
            "GET",
            "/v1/sonder/ecosystem",
            headers={"Accept": "application/json"},
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return "unavailable", None
        raw = resp.read(262_144)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return "unavailable", None
    finally:
        if conn is not None:
            conn.close()
    if not isinstance(payload, dict):
        return "unavailable", None
    providers = payload.get("providers")
    status_map = providers.get("status") if isinstance(providers, dict) else None
    si_entry = status_map.get("sonder_inference") if isinstance(status_map, dict) else None
    if not isinstance(si_entry, dict):
        return "unavailable", None
    diag = si_entry.get("batch_coalescing")
    if diag is None:
        return "not_observed", None
    if isinstance(diag, dict):
        return "ready", diag
    return "unavailable", None


def _resolve_ollama_pool_operator_status(
    config, *, refresh_inventory: bool = False, timeout: float = 3.0,
) -> dict | None:
    """Return ``OllamaWorkerPool.operator_status_lines()`` without blocking offline."""
    if config is None:
        return None
    try:
        from sonder_runtime.adapters.inference import ollama_pool
        import sonder_doctor

        pool = ollama_pool.configured_pool()
        if pool is None and refresh_inventory:
            primary = getattr(getattr(config, "inference", None), "url", "")
            if primary:
                pool = ollama_pool.from_environment(primary)
        if pool is None:
            return None
        return sonder_doctor.ollama_pool_operator_summary(
            pool, config=config, refresh_inventory=refresh_inventory, timeout=timeout,
        )
    except Exception as exc:
        return {
            "lines": (),
            "refresh_results": None,
            "refresh_error": type(exc).__name__,
        }


def cmd_providers(args) -> int:
    """Emit sanitized provider batch coalescing status and optional Ollama pool summary."""
    from sonder_runtime.bootstrap.operator_surfaces import scrub_refresh_results
    from sonder_runtime.bootstrap.operator_ux import (
        config_scrubber,
        format_operator_view,
        gateway_coalescing_view,
        operator_view_envelope,
    )

    try:
        config = _load_config(args)
    except sonder_config.ConfigError:
        config = None
    scrub = config_scrubber(config)
    state, snap = _resolve_gateway_coalescing_snapshot(config)
    view = gateway_coalescing_view(snap, unavailable=(state == "unavailable"))
    refresh_inventory = bool(getattr(args, "refresh_inventory", False))
    pool_summary = _resolve_ollama_pool_operator_status(
        config, refresh_inventory=refresh_inventory,
    )
    if bool(getattr(args, "json", False)):
        envelope = operator_view_envelope(view, scrub)
        if pool_summary is not None:
            envelope["ollama_pool"] = {
                "lines": [scrub(line) for line in pool_summary.get("lines", ())],
                "refresh_results": scrub_refresh_results(
                    pool_summary.get("refresh_results"), config=config, redact=scrub,
                ),
                "refresh_error": scrub(str(pool_summary.get("refresh_error") or "")),
            }
        print(json.dumps(envelope, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    else:
        print(format_operator_view(view, scrub, as_json=False))
        if pool_summary is not None:
            refreshed = scrub_refresh_results(
                pool_summary.get("refresh_results"), config=config, redact=scrub,
            )
            if refreshed is not None:
                print(
                    "Ollama pool inventory refresh: "
                    + ", ".join(f"{k}={v}" for k, v in sorted(refreshed.items()))
                )
            for line in pool_summary.get("lines", ()):
                print(scrub(line))
            if pool_summary.get("refresh_error"):
                print("Ollama pool inventory refresh error: %s" % scrub(str(pool_summary["refresh_error"])))
    return 0


def cmd_gateway(args) -> int:
    """Emit sanitized gateway batch coalescing diagnostics (exit 1 if unavailable)."""
    from sonder_runtime.bootstrap.operator_ux import (
        config_scrubber,
        format_operator_view,
        gateway_coalescing_view,
    )

    try:
        config = _load_config(args)
    except sonder_config.ConfigError:
        config = None
    scrub = config_scrubber(config)
    state, snap = _resolve_gateway_coalescing_snapshot(config)
    view = gateway_coalescing_view(snap, unavailable=(state == "unavailable"))
    print(format_operator_view(view, scrub, as_json=bool(getattr(args, "json", False))))
    return 1 if view.state == "unavailable" else 0


def cmd_doctor(args) -> int:
    """Run the consolidated read-only health report."""
    import sonder_doctor
    from sonder_runtime.bootstrap.doctor_formatting import (
        STATUS_FAIL,
        collect_fix_hints,
        redact_report,
        render_fix_hints,
        render_report,
    )
    from sonder_runtime.bootstrap.operator_ux import (
        OperatorError,
        apply_local_job_repair,
        config_scrubber,
        format_operator_error,
        format_operator_view,
        read_quiescent_recovery_observations,
        recovery_view,
        repair_execution_view,
    )

    as_json = bool(getattr(args, "json", False))
    want_recovery = bool(getattr(args, "recovery", False))
    apply_repair_id = getattr(args, "apply_repair", None)
    if want_recovery and apply_repair_id is not None:
        print(
            format_operator_error(
                "invalid_arguments",
                "--recovery and --apply-repair are mutually exclusive",
                config_scrubber(None),
                as_json=as_json,
            ),
            file=sys.stderr if not as_json else sys.stdout,
        )
        return 2

    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and re-run `python -m sonder_runtime doctor`",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
            print(
                "hint: fix the configuration error(s) above in sonder.toml or "
                "--set overrides, then re-run `python -m sonder_runtime doctor`.",
                file=sys.stderr,
            )
        return 2
    if want_recovery or apply_repair_id is not None:
        home = _operator_home(config)
        scrub = config_scrubber(config, extra_paths=(str(home),))
        try:
            if want_recovery:
                decisions, truncated = read_quiescent_recovery_observations(home)
                view = recovery_view(decisions, truncated=truncated)
            else:
                receipt = apply_local_job_repair(home, str(apply_repair_id))
                view = repair_execution_view(receipt)
        except OperatorError as exc:
            fixed_msg = {
                "invalid_arguments": "invalid repair arguments",
                "repair_conflict": "repair decision conflict",
                "recovery_required": "repair requires manual reconciliation",
                "operation_failed": "repair operation failed",
            }.get(exc.code, "repair operation failed")
            print(
                format_operator_error(exc.code, fixed_msg, scrub, as_json=as_json),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 2 if exc.code == "invalid_arguments" else 1
        print(format_operator_view(view, scrub, as_json=as_json))
        return 0
    _configure_typed_inference_endpoint(config, bind_ca_bundle=False)
    checks = sonder_doctor.default_checks()
    replacements = dict(sonder_doctor.storage_checks(
        config, throughput=args.storage_probe,
        discover_models=not args.skip_ollama,
    ))
    replacements.update(sonder_doctor.ollama_checks(config))
    replacements.update(sonder_doctor.sonder_inference_checks())
    replacements["schemas"] = sonder_doctor.schema_check(config)
    replacements["schema_epoch"] = sonder_doctor.schema_epoch_check(config)
    replacements.update(sonder_doctor.memory_checks(config))
    replacements["backup"] = sonder_doctor.backup_check(config)
    replacements["durable_repair"] = sonder_doctor.durable_repair_check(config)
    show_fix_hints = bool(getattr(args, "fix_hints", False))
    doctor_redactor = _config_redactor(config).redact
    replacements["cplm_sidecar"] = sonder_doctor.cplm_sidecar_check(
        config=config, redactor=doctor_redactor,
    )
    replacements["external_mcp"] = sonder_doctor.external_mcp_check(
        config=config, opt_in=bool(getattr(args, "inspect_external_mcp", False)),
    )
    checks = [
        (
            name,
            sonder_doctor.validated_config_check(config)
            if name == "config" and check is sonder_doctor._check_config
            else replacements.get(name, check),
        )
        for name, check in checks
    ]
    if args.skip_ollama:
        skipped_names = {
            "ollama", "ollama_workers", "ollama_residency", "embeddings",
            "sonder_inference",
        }
        checks = [
            (name, check) for name, check in checks if name not in skipped_names
        ]
    if args.skip_inference:
        skipped_names = {"sonder_inference", "sonder_inference_scope", "sonder_inference_gpu"}
        checks = [
            (name, check) for name, check in checks if name not in skipped_names
        ]
    report = sonder_doctor.run_doctor(checks)
    checks_map = report.get("checks")
    if isinstance(checks_map, dict) and "durable_repair" in checks_map:
        report = {**report, "durable_repair": checks_map["durable_repair"]}
    redact_fn = None
    if show_fix_hints:
        redact_fn = doctor_redactor
        report = redact_report(report, redact=redact_fn)
    refresh_inventory = bool(getattr(args, "refresh_inventory", False))
    pool_summary = (
        _resolve_ollama_pool_operator_status(config, refresh_inventory=refresh_inventory)
        if not args.skip_ollama
        else None
    )
    show_acceleration = bool(getattr(args, "acceleration", False))
    accel_report: dict[str, object] | None = None
    if show_acceleration:
        from sonder_runtime.adapters.inference import ollama_pool as _ollama_pool

        accel_report = sonder_doctor.acceleration_status_summary(
            pool=_ollama_pool.configured_pool(),
        )
    show_prediction = bool(getattr(args, "prediction", False))
    pred_report: dict[str, object] | None = None
    pred_doctor: dict[str, object] | None = None
    if show_prediction:
        pred_doctor = sonder_doctor.reprompt_prediction_doctor_summary(
            owner=sys.modules.get("runtime.server"),
        )
        raw_pred_report = pred_doctor.get("prediction_reprompt_status")
        pred_report = raw_pred_report if isinstance(raw_pred_report, dict) else None
    cpu_playground_url = getattr(args, "cpu_playground_url", None)
    cpu_playground_report: dict[str, object] | None = None
    if cpu_playground_url is not None:
        from sonder_runtime.bootstrap.doctor_checks import probe_cpu_playground_readiness

        cpu_playground_report = probe_cpu_playground_readiness(base_url=cpu_playground_url)
    si_cap_probe_report: dict[str, object] | None = None
    if bool(getattr(args, "probe_si_capabilities", False)):
        from sonder_runtime.bootstrap.doctor_checks import probe_si_capabilities_doctor_summary

        si_cap_probe_report = probe_si_capabilities_doctor_summary()
    if args.json:
        from sonder_runtime.bootstrap.operator_surfaces import scrub_refresh_results
        if not (args.skip_inference or args.skip_ollama):
            node_report = sonder_doctor.inference_node_payload()
            if node_report is not None:
                report = {**report, "inference_node": node_report}
        if pool_summary is not None:
            report = {
                **report,
                "ollama_pool": {
                    "lines": [doctor_redactor(line) for line in pool_summary.get("lines", ())],
                    "refresh_results": scrub_refresh_results(
                        pool_summary.get("refresh_results"), config=config, redact=doctor_redactor,
                    ),
                    "refresh_error": doctor_redactor(str(pool_summary.get("refresh_error") or "")),
                },
            }
        if accel_report is not None:
            report = {**report, "acceleration": accel_report}
        if pred_report is not None:
            from sonder_runtime.bootstrap.doctor_formatting import scrub_doctor_payload

            report = {
                **report,
                "prediction_reprompt": scrub_doctor_payload(pred_report),
                "reprompt_prediction_diagnostics": scrub_doctor_payload(pred_doctor),
                "build_grant_coverage": sonder_doctor.build_grant_coverage_summary(None, "", "", None),
            }
        if cpu_playground_report is not None:
            from sonder_runtime.bootstrap.doctor_formatting import scrub_doctor_payload

            report = {**report, "cpu_playground": scrub_doctor_payload(cpu_playground_report)}
        if si_cap_probe_report is not None:
            from sonder_runtime.bootstrap.doctor_formatting import scrub_doctor_payload

            report = {**report, "si_capability_probes": scrub_doctor_payload(si_cap_probe_report)}
        if show_fix_hints:
            report = {
                **report,
                "fix_hints": collect_fix_hints(report, redact=redact_fn),
            }
        _emit(report, as_json=True)
    else:
        from sonder_runtime.bootstrap.operator_surfaces import scrub_refresh_results
        print(
            render_report(report, redact=redact_fn)
            if show_fix_hints
            else render_report(report)
        )
        if pool_summary is not None:
            refreshed = scrub_refresh_results(
                pool_summary.get("refresh_results"), config=config, redact=doctor_redactor,
            )
            if refreshed is not None:
                print(
                    "Ollama pool inventory refresh: "
                    + ", ".join(f"{k}={v}" for k, v in sorted(refreshed.items()))
                )
            for line in pool_summary.get("lines", ()):
                print(doctor_redactor(line))
            if pool_summary.get("refresh_error"):
                print("Ollama pool inventory refresh error: %s" % doctor_redactor(str(pool_summary["refresh_error"])))
        if accel_report is not None:
            from sonder_runtime.application.observability.acceleration_status import (
                format_acceleration_status,
            )

            print()
            print(format_acceleration_status(accel_report, as_json=False))
        if pred_doctor is not None:
            from sonder_runtime.bootstrap.doctor_formatting import (
                format_reprompt_prediction_doctor_summary,
            )

            print()
            print(format_reprompt_prediction_doctor_summary(pred_doctor, as_json=False))
        if cpu_playground_report is not None:
            from sonder_runtime.bootstrap.doctor_formatting import (
                format_cpu_playground_readiness,
            )

            print()
            print(format_cpu_playground_readiness(cpu_playground_report, as_json=False))
        if si_cap_probe_report is not None:
            from sonder_runtime.application.observability.prediction_reprompt_status import (
                scrub_doctor_text,
            )

            print()
            print(
                scrub_doctor_text(
                    "SI Capability Probes: status=%s reason=%s count=%s"
                    % (
                        si_cap_probe_report.get("status", "unknown"),
                        si_cap_probe_report.get("reason", ""),
                        len(si_cap_probe_report.get("results", {}))
                        if isinstance(si_cap_probe_report.get("results"), dict)
                        else 0,
                    )
                )
            )
        if show_fix_hints:
            print()
            print(render_fix_hints(report, redact=redact_fn))
    if args.alert:
        from sonder_runtime.bootstrap.health_alerts import run_health_alerts

        run_health_alerts(config, report)
    return 1 if report.get("overall") == STATUS_FAIL else 0


def _warn_config_errors_reported(args) -> None:
    """Flag an invalid configuration on stderr for always-available reports.

    ``status`` and ``diagnostics`` deliberately still exit 0 and emit their
    payload when the configuration is invalid -- they are what an operator
    collects from a broken install -- but the failure must not be visible
    only inside the payload. stdout stays a parseable report.
    """
    print(
        "WARNING: configuration is invalid (see config_errors); this %s "
        "report still exits 0 -- use `config`, `doctor` or `preflight` "
        "(exit 2) to gate on configuration validity"
        % getattr(args, "command", "status"),
        file=sys.stderr,
    )


def cmd_status(args) -> int:
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
    from sonder_runtime.bootstrap.operator_ux import (
        DEFAULT_HISTORY_LIMIT,
        OperatorError,
        config_scrubber,
        history_view,
        operator_view_envelope,
        read_quiescent_backup_history,
    )

    build = sonder_version.build_info()
    payload: dict = {"build": build.as_dict()}
    config = None
    try:
        config = _load_config(args)
        payload["profile"] = config.profile
        payload["config_sources"] = list(config.sources)
        _export_runtime_environment(config)
        try:
            from sonder_runtime.adapters import storage
            payload["storage"] = storage.inspect_config(config)
        except Exception as exc:  # status remains available on probe defects
            payload["storage_error"] = (
                "%s while inspecting storage (detail suppressed)"
                % exc.__class__.__name__
            )
    except sonder_config.ConfigError as exc:
        payload["config_errors"] = list(exc.errors)
        _warn_config_errors_reported(args)
    try:
        payload["schemas"] = {
            store: {
                "applied": len(status.applied),
                "pending": list(status.pending),
                "healthy": status.healthy,
            }
            for store, status in sonder_migrations.status_all().items()
        }
    except Exception as exc:
        payload["schemas_error"] = str(exc)
    status_home = _operator_home(config)
    scrub = config_scrubber(config, extra_paths=(str(status_home),))
    try:
        history_runs = read_quiescent_backup_history(
            status_home / "operations.db",
            DEFAULT_HISTORY_LIMIT,
        )
        payload["backup_history"] = operator_view_envelope(history_view(history_runs), scrub)
    except OperatorError:
        payload["backup_history"] = operator_view_envelope(
            history_view((), unavailable=True),
            scrub,
        )
    if getattr(args, "next", False):
        from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
            RePromptWakeupService,
        )
        from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
            ActionableNextView,
            format_actionable_next_panel,
        )

        # Strictly read-only: never opens a second journal writer, peeks, acks, or advances epochs.
        published = RePromptWakeupService.read_published_actionable_next(
            status_home / "reprompt_journal.json"
        )
        if published is not None:
            payload["actionable_next"] = {
                "available": True,
                "reason": str(published.get("reason") or "published_journal"),
                "view": published["view"],
                "panel": scrub(str(published["panel"])),
            }
        else:
            empty_view = ActionableNextView(
                active_ids=(),
                ready_ids=(),
                blocked_summary=(),
                blocked_count=0,
                dispatch_wave=(),
                p6_commands=(),
                watch_ids=(),
                watch_count=0,
                epochs=(0, 0, 0),
            )
            payload["actionable_next"] = {
                "available": False,
                "reason": "no_published_snapshot",
                "view": empty_view.to_redacted_dict(),
                "panel": scrub(format_actionable_next_panel(empty_view)),
            }
    if getattr(args, "acceleration", False):
        from sonder_runtime.adapters.inference import ollama_pool as _ollama_pool
        from sonder_runtime.application.observability.acceleration_status import (
            format_acceleration_status,
        )
        from sonder_runtime.bootstrap.acceleration_status import collect_acceleration_status

        accel_report = collect_acceleration_status(pool=_ollama_pool.configured_pool())
        if args.json:
            payload["acceleration"] = accel_report
        else:
            print(format_acceleration_status(accel_report, as_json=False))
            return 0
    if getattr(args, "prediction", False):
        from sonder_runtime.application.observability.prediction_reprompt_status import (
            format_prediction_reprompt_status,
        )
        from sonder_runtime.bootstrap.prediction_reprompt_status import (
            collect_prediction_reprompt_status,
        )

        pred_report = collect_prediction_reprompt_status()
        if args.json:
            payload["prediction_reprompt"] = pred_report
        else:
            print(format_prediction_reprompt_status(pred_report, as_json=False))
            return 0
    _emit(payload, as_json=args.json)
    return 0


def cmd_diagnostics(args) -> int:
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    payload: dict = {"build": sonder_version.build_info().as_dict()}
    try:
        config = _load_config(args)
        payload["config"] = config.as_redacted_dict()
        payload["preflight"] = _run_preflight(
            config, check_ollama=not args.skip_ollama
        ).as_dict()
        _export_runtime_environment(config)
    except sonder_config.ConfigError as exc:
        payload["config_errors"] = list(exc.errors)
        _warn_config_errors_reported(args)
    try:
        payload["schemas"] = {
            store: {
                "applied": list(status.applied),
                "pending": list(status.pending),
                "unknown": list(status.unknown),
                "checksum_mismatches": list(status.checksum_mismatches),
                "healthy": status.healthy,
            }
            for store, status in sonder_migrations.status_all().items()
        }
    except Exception as exc:
        payload["schemas_error"] = str(exc)
    _emit(payload, as_json=True)
    return 0


def cmd_config(args) -> int:
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    _emit(config.as_redacted_dict(), as_json=args.json)
    return 0


def _read_epoch2_receipt(home) -> dict:
    """Return the adoption receipt's fields, or ``{}`` when unreadable."""
    try:
        data = json.loads(
            (home / "epoch2_adoption_receipt.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cmd_migrate(args) -> int:
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
    from sonder_runtime.bootstrap.operator_ux import (
        OperatorError,
        config_scrubber,
        format_operator_error,
        format_operator_view,
        rehearsal_view,
        validate_rehearsal_source,
    )

    as_json = bool(getattr(args, "json", False))
    want_rehearse = bool(getattr(args, "rehearse", False))
    want_adopt = bool(getattr(args, "adopt_epoch2", False))
    if want_rehearse and want_adopt:
        print(
            format_operator_error(
                "invalid_arguments",
                "--rehearse cannot be combined with --adopt-epoch2",
                config_scrubber(None),
                as_json=as_json,
            ),
            file=sys.stdout if as_json else sys.stderr,
        )
        return 2
    if want_rehearse and args.store:
        print(
            format_operator_error(
                "invalid_arguments",
                "--store cannot be combined with --rehearse",
                config_scrubber(None),
                as_json=as_json,
            ),
            file=sys.stdout if as_json else sys.stderr,
        )
        return 2
    if want_rehearse:
        config = None
        explicit_home = getattr(args, "home", None)
        if getattr(args, "config", None) or explicit_home is None:
            try:
                config = _load_config(args)
            except sonder_config.ConfigError:
                if explicit_home is None:
                    raise
                config = None
        source_home = _operator_home(config) if explicit_home is None else Path(explicit_home)
        scrub = config_scrubber(config, extra_paths=(str(source_home),))
        from sonder_runtime.adapters.persistence.migration_rehearsal import (
            RehearsalError,
            rehearse_bridge_migration,
        )
        import sqlite3

        try:
            validated_source = validate_rehearsal_source(source_home)
            report = rehearse_bridge_migration(validated_source)
        except OperatorError as exc:
            print(
                format_operator_error(
                    exc.code,
                    "rehearsal snapshot unavailable",
                    scrub,
                    as_json=as_json,
                ),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 2 if exc.code == "invalid_arguments" else 1
        except (RehearsalError, OSError, sqlite3.Error):
            print(
                format_operator_error(
                    "rehearsal_unavailable",
                    "migration rehearsal failed",
                    scrub,
                    as_json=as_json,
                ),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 1
        view = rehearsal_view(report)
        print(format_operator_view(view, scrub, as_json=as_json))
        return 0 if view.state == "verified" else 1

    if want_adopt and args.store:
        # --store used to be accepted and silently ignored here, so an
        # operator scoping the command to one store still adopted every one.
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_arguments",
                            "message": "--store cannot be combined with --adopt-epoch2",
                            "hint": "omit --store when running with --adopt-epoch2",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(
                "--store cannot be combined with --adopt-epoch2: epoch adoption "
                "always covers every domain database",
                file=sys.stderr,
            )
        return 2
    try:
        config = _load_config(args)
        _configure_typed_home(config)
        # Migration paths are environment-backed compatibility adapters; without
        # this process-local override --config/--set selected one home but
        # migrated another. Keep the compatibility export for the remaining
        # legacy settings, but path resolution is owned by the typed config.
        _export_runtime_environment(config)
        if getattr(args, "adopt_epoch2", False):
            from sonder_runtime.adapters.persistence.epoch_adoption import (
                check_epoch2_cleanup,
            )
            from sonder_runtime.adapters.persistence.sqlite.bridge_migration import (
                preflight_bridge_migration,
                run_bridge_migration,
            )

            home = runtime_paths.default_home()
            if not home.is_dir():
                print(
                    f"--adopt-epoch2: state home does not exist: {home}; "
                    "nothing to adopt (a fresh home is stamped by serve)",
                    file=sys.stderr,
                )
                return 2
            # Re-running an already verified adoption used to take another
            # full pre-epoch2 copy every time. A home that already passes the
            # read-only adoption check is a verified no-op: nothing is copied
            # or rewritten. Partial/unverified state still re-runs the
            # crash-safe bridge, which backs up first.
            import sqlite3
            from sonder_runtime.application.persistence.migration_safety import (
                MigrationSafetyError,
            )

            try:
                preflight_bridge_migration(home)
                with sonder_migrations.migration_lock(sonder_home=home):
                    try:
                        existing = (
                            check_epoch2_cleanup(home) if home.is_dir() else None
                        )
                    except (OSError, sqlite3.Error):
                        existing = None  # not provably adopted: take the safe path
                    if existing is not None and existing.allowed:
                        prior = _read_epoch2_receipt(home)
                        _emit(
                            {
                                "adopted": True,
                                "already_adopted": True,
                                "epoch": 2,
                                "source_version": prior.get("source_version"),
                                "backup_path": prior.get("backup_path"),
                                "tasks_migrated": 0,
                                "verified": True,
                            },
                            as_json=args.json,
                        )
                        return 0

                    receipt = run_bridge_migration(home, version="spec5-bridge-cli")
                    cleanup = check_epoch2_cleanup(home)
            except MigrationSafetyError as exc:
                if args.json:
                    _emit(
                        {"error": type(exc).__name__, "message": str(exc)},
                        as_json=True,
                    )
                print(f"migration refused: {exc}", file=sys.stderr)
                return 1
            except sonder_migrations.MigrationError as exc:
                # A migration-lock timeout: a --json caller parses stdout, so
                # it gets the same error object as a refusal.
                if args.json:
                    _emit(
                        {"error": type(exc).__name__, "message": str(exc)},
                        as_json=True,
                    )
                print(f"migration failed: {exc}", file=sys.stderr)
                return 1
            if not cleanup.allowed:
                print(
                    "epoch-2 adoption completed but verification failed: "
                    + "; ".join(cleanup.reasons),
                    file=sys.stderr,
                )
                return 1
            _emit(
                {
                    "adopted": True,
                    "already_adopted": False,
                    "epoch": receipt.epoch,
                    "source_version": receipt.source_version,
                    "backup_path": receipt.backup_path,
                    "tasks_migrated": receipt.tasks_migrated,
                    "verified": cleanup.allowed,
                },
                as_json=args.json,
            )
            return 0
        _stamp_home_before_stores(gate=False)
        if args.store:
            results = {
                args.store: sonder_migrations.migrate_store(args.store)
            }
        else:
            results = sonder_migrations.migrate_all()
    except sonder_migrations.MigrationError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    # `applied`/`pending` alone cannot distinguish "there was nothing to do"
    # from "this build has nothing to do it with". `discovered` and the two
    # health tuples are what let a caller tell those apart; the update engine
    # refuses an activation whose migrate step cannot show them.
    payload = {
        store: {
            "db_path": status.db_path,
            "applied": list(status.applied),
            "pending": list(status.pending),
            "unknown": list(status.unknown),
            "checksum_mismatches": list(status.checksum_mismatches),
            "discovered": len(sonder_migrations.discover_migrations(store)),
        }
        for store, status in results.items()
    }
    _emit(payload, as_json=args.json)
    return 0


def _backup_target(args, config=None) -> str:
    if args.target:
        return args.target
    config = config or _load_config(args)
    if config and config.backup.target:
        return config.backup.target
    return str(runtime_paths.default_home() / "backups")


def _report_problems(
    ok_message: str, problems: list, *, path: str, as_json: bool
) -> int:
    """Emit a verification verdict, honouring ``--json``.

    The verify/smoke branches used to print a bare sentence on every path.
    ``--json`` was declared on their parsers but never read, so the runbook's
    own verification gate (``backup verify <dir> --json``) was accepted and
    then answered with prose a caller's ``json.loads`` could not parse.
    """
    if as_json:
        _emit(
            {"path": path, "ok": not problems, "problems": list(problems)},
            as_json=True,
        )
        return 1 if problems else 0
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    print(ok_message)
    return 0


def _backup_failure(verb: str, exc: BaseException) -> int:
    """Report an expected backup/restore fault without a traceback."""
    detail = str(exc) or type(exc).__name__
    if isinstance(exc, OSError) and exc.strerror:
        detail = "%s: %s" % (exc.strerror, exc.filename or "")
        detail = detail.rstrip(": ")
    print("%s failed: %s" % (verb, detail), file=sys.stderr)
    return 1


def cmd_backup(args) -> int:
    from .adapters.backup import BackupError
    from .adapters.persistence.operations_store import MaintenanceLockHeld

    try:
        return _cmd_backup(args)
    except (BackupError, MaintenanceLockHeld, OSError) as exc:
        return _backup_failure("backup", exc)


def _cmd_backup(args) -> int:
    from .bootstrap.app import default_app
    from .bootstrap.operator_ux import (
        DEFAULT_HISTORY_LIMIT,
        MAX_HISTORY,
        OperatorError,
        config_scrubber,
        format_operator_error,
        format_operator_view,
        history_view,
        read_quiescent_backup_history,
    )

    if args.backup_command == "list" and getattr(args, "history", False):
        as_json = bool(getattr(args, "json", False))
        scrub = config_scrubber(None)
        if getattr(args, "target", None):
            print(
                format_operator_error(
                    "invalid_arguments",
                    "--target cannot be combined with --history",
                    scrub,
                    as_json=as_json,
                ),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 2
        raw_limit = getattr(args, "limit", None)
        limit = DEFAULT_HISTORY_LIMIT if raw_limit is None else raw_limit
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY:
            print(
                format_operator_error(
                    "invalid_arguments",
                    f"--limit must be an integer between 1 and {MAX_HISTORY}",
                    scrub,
                    as_json=as_json,
                ),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 2
        config = _load_config(args)
        ops_home = _operator_home(config)
        scrub = config_scrubber(config, extra_paths=(str(ops_home),))
        try:
            runs = read_quiescent_backup_history(
                ops_home / "operations.db",
                limit,
            )
        except OperatorError as exc:
            print(
                format_operator_error(
                    exc.code,
                    "backup history unavailable",
                    scrub,
                    as_json=as_json,
                ),
                file=sys.stdout if as_json else sys.stderr,
            )
            return 2 if exc.code == "invalid_arguments" else 1
        print(format_operator_view(history_view(runs), scrub, as_json=as_json))
        return 0

    config = None
    if args.backup_command != "verify":
        config = _load_config(args)
        if not config.backup.enabled:
            print("backups are disabled in configuration "
                  "([backup].enabled = false)", file=sys.stderr)
            return 1
        # Backup source discovery reads SONDER_HOME; exporting only the validated
        # target backed up unrelated state while reporting success.
        _export_runtime_environment(config)
        backups = default_app(config=config).backup
    else:
        backups = default_app().backup
    if args.backup_command == "create":
        result = backups.create(_backup_target(args, config))
        _emit(
            {
                "backup_id": result.backup_id,
                "path": str(result.path),
                "files": result.file_count,
                "total_bytes": result.total_bytes,
            },
            as_json=args.json,
        )
        return 0
    if args.backup_command == "verify":
        return _report_problems(
            "backup verified", backups.verify(args.path),
            path=args.path, as_json=args.json,
        )
    if args.backup_command == "list":
        _emit({"backups": backups.list(_backup_target(args, config))},
              as_json=args.json)
        return 0
    if args.backup_command == "latest":
        latest = backups.latest_dated(_backup_target(args, config))
        if latest is None:
            print("no backup with a valid created_at_utc in the target",
                  file=sys.stderr)
            return 1
        if args.json:
            _emit({"backup": latest}, as_json=True)
        else:
            # A bare path, so shell callers can use it without parsing JSON.
            print(latest["path"])
        return 0
    if args.backup_command == "prune":
        if args.keep is not None:
            removed = backups.prune(
                _backup_target(args, config), keep=args.keep
            )
        else:
            daily = config.backup.retention_daily
            weekly = config.backup.retention_weekly
            monthly = config.backup.retention_monthly
            removed = backups.prune_tiered(
                _backup_target(args, config), daily=daily, weekly=weekly,
                monthly=monthly,
            )
        _emit({"removed": removed}, as_json=args.json)
        return 0
    raise AssertionError(args.backup_command)


def cmd_restore(args) -> int:
    from .adapters.backup import BackupError
    from .adapters.persistence.operations_store import MaintenanceLockHeld

    try:
        return _cmd_restore(args)
    except (BackupError, MaintenanceLockHeld, OSError) as exc:
        return _backup_failure("restore", exc)


def _cmd_restore(args) -> int:
    if args.restore_command == "rehearse":
        # Filesystem-only: the drill needs no application graph, services
        # or state home, and must not open the live stores.
        return _restore_rehearse(args)

    from .bootstrap.app import default_app

    backups = default_app().backup

    if args.restore_command == "verify":
        return _report_problems(
            "backup verified", backups.verify(args.path),
            path=args.path, as_json=args.json,
        )
    if args.restore_command == "smoke":
        return _report_problems(
            "restore smoke passed", backups.smoke_restore(args.path),
            path=args.path, as_json=args.json,
        )
    if args.restore_command == "apply":
        if not args.confirm or args.confirm != "restore":
            print(
                "restore apply overwrites nothing but writes state files; "
                "pass --confirm restore to proceed",
                file=sys.stderr,
            )
            return 2
        restored = backups.restore_to_empty(args.path, args.destination)
        _emit({"restored": restored}, as_json=args.json)
        # --json promises one parseable document on stdout; keep the
        # operator hint visible without corrupting it.
        print(
            "State restored. Point SONDER_HOME at the destination (or move "
            "it into place with the service stopped) per "
            "docs/runbooks/backup-restore.md.",
            file=sys.stderr if args.json else sys.stdout,
        )
        return 0
    raise AssertionError(args.restore_command)


_REHEARSAL_TARGET_SUFFIX = "+rehearsal"


def _rehearsal_target_revision(source_revision: str, requested: str | None) -> str:
    """The candidate revision the scripted upgrade pretends to install.

    It only labels the disposable release marker, so a caller that has no real
    candidate gets a value that is visibly synthetic and always differs from
    the source revision the backup records.
    """
    if requested is not None:
        return requested
    from sonder_runtime.application.updates.recovery_rehearsal import MAX_REVISION_CHARS

    candidate = source_revision + _REHEARSAL_TARGET_SUFFIX
    if len(candidate) <= MAX_REVISION_CHARS:
        return candidate
    import hashlib

    return "rehearsal-of:" + hashlib.sha256(source_revision.encode("utf-8")).hexdigest()


def _restore_rehearse(args) -> int:
    """Run the P6 offline recovery rehearsal against one backup directory.

    Restores the backup into a fresh directory under a fenced workspace,
    applies a scripted candidate upgrade that fails on purpose, rolls it back,
    restores the authoritative state from the same backup, verifies every
    digest, and removes the disposable tree.  It never reads or switches the
    live release pointer or the running state home.
    """
    import tempfile
    import uuid

    from sonder_runtime.adapters.updates.offline_rehearsal import (
        FilesystemOfflineRecoveryPort,
    )
    from sonder_runtime.application.updates.recovery_rehearsal import (
        OfflineRecoveryRehearsal, OfflineRehearsalRequest, RehearsalError,
    )

    as_json = bool(args.json)
    owned_workspace = args.workspace is None
    if owned_workspace:
        workspace = tempfile.mkdtemp(prefix="sonder-recovery-rehearsal-")
    else:
        workspace = os.path.abspath(os.path.expanduser(args.workspace))

    def refuse(payload: dict, code: int) -> int:
        payload = {"ok": False, "path": args.path, "workspace": workspace, **payload}
        if as_json:
            _emit(payload, as_json=True)
        else:
            print("FAIL: %s: %s" % (payload["error"], payload["message"]), file=sys.stderr)
            if payload.get("steps_completed"):
                print("steps completed: " + ", ".join(payload["steps_completed"]),
                      file=sys.stderr)
        return code

    try:
        try:
            port = FilesystemOfflineRecoveryPort(workspace)
        except (OSError, ValueError) as exc:
            return refuse({
                "error": "workspace_invalid",
                "message": "--workspace must be an existing regular directory ("
                           + type(exc).__name__ + ")",
                "steps_completed": [],
            }, 2)
        if args.source_revision is not None:
            source_revision = args.source_revision
        else:
            try:
                source_revision = port.inspect_backup(args.path).source_revision
            except RehearsalError as exc:
                return refuse({
                    "error": type(exc).__name__, "message": str(exc),
                    "steps_completed": [],
                }, 1)
            except OSError as exc:
                return refuse({
                    "error": "backup_unreadable",
                    "message": "backup directory is unreadable (" + type(exc).__name__ + ")",
                    "steps_completed": [],
                }, 1)
        destination = os.path.join(workspace, "rehearsal-" + uuid.uuid4().hex[:12])
        try:
            request = OfflineRehearsalRequest(
                backup_ref=args.path,
                destination_ref=destination,
                source_revision=source_revision,
                target_revision=_rehearsal_target_revision(
                    source_revision, args.target_revision,
                ),
            )
        except ValueError as exc:
            return refuse({
                "error": "request_invalid", "message": str(exc), "steps_completed": [],
            }, 2)
        try:
            report = OfflineRecoveryRehearsal(port).run(request)
        except RehearsalError as exc:
            return refuse({
                "error": type(exc).__name__,
                "message": str(exc),
                "steps_completed": [step.value for step in exc.steps],
                "destination_left": os.path.lexists(destination),
            }, 1)
        payload = {"ok": True, "path": args.path, "workspace": workspace,
                   **report.as_dict(), "evidence_digest": report.evidence_digest}
        _emit(payload, as_json=as_json)
        if not as_json:
            print("Offline recovery rehearsal passed; the disposable tree was "
                  "removed and the live state was not touched.")
        return 0
    finally:
        if owned_workspace:
            # Only an empty directory this command created is removed: a
            # tree the rehearsal left behind (cleanup refused past its bound)
            # stays for the operator to inspect, as the contract requires.
            with contextlib.suppress(OSError):
                os.rmdir(workspace)


def cmd_smoke(args) -> int:
    """Minimal end-to-end: config, migrations, operations write/read."""
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
    from sonder_runtime.adapters.persistence.operations_store import OperationsStore

    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    failures = []
    report = _run_preflight(config, check_ollama=not args.skip_ollama)
    if not report.ok:
        failures.extend(
            f"preflight: {c.name}: {c.detail}"
            for c in report.checks
            if c.required and not c.ok
        )
    # Smoke must exercise the state directory it just preflighted, not whatever
    # SONDER_HOME happened to be inherited by the process.
    _export_runtime_environment(config)
    try:
        sonder_migrations.migrate_store("operations")
        store = OperationsStore()
        event = store.record_event(
            component="smoke",
            event_code="SMOKE_EVENT",
            summary="smoke test event",
            detail={"pid": os.getpid()},
        )
        found = any(
            e.event_id == event.event_id for e in store.recent_events(limit=10)
        )
        if not found:
            failures.append("operations store roundtrip failed")
    except Exception as exc:
        failures.append(f"operations store: {exc}")
    if getattr(args, "json", False):
        _emit({"ok": not failures, "failures": failures}, as_json=True)
        return 1 if failures else 0
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print("smoke passed")
    return 0


def _export_runtime_environment(config, *, include_typed_runtime: bool = True) -> None:
    """Publish the validated configuration through the compatibility vars.

    The stdlib HTTP adapter and the shared helper modules still read their
    environment, so anything not exported here is a validated setting the
    runtime never sees.  Four keys used to be preflighted and then dropped:
    ``state.home`` was created, write-probed and disk-checked while the
    runtime wrote to ``sonder_paths.default_home()`` instead;
    ``state.workspace_roots`` was a required startup check that granted the
    file tools no access; ``ollama.url`` was probed for reachability while
    the gateway dialled ``OLLAMA_HOST``; and the ``[features]`` consent
    gates read ``false`` in ``config`` output while web egress and live
    reload defaulted to on in the code that decides.
    """
    # sonder_paths resolves every state file through SONDER_HOME at call
    # time, so the home must be exported before anything opens a database.
    if config.state.home:
        os.environ["SONDER_HOME"] = config.state.home
        # SONDER_STATE_HOME outranks SONDER_HOME in the path resolver, so an
        # inherited value would otherwise override the configured home.
        os.environ["SONDER_STATE_HOME"] = config.state.home
    if config.state.workspace_roots:
        os.environ["SONDER_FILE_ROOTS"] = os.pathsep.join(
            config.state.workspace_roots
        )
    # The console reads these when work arrives with no folder selected; the
    # root is also what managed work and project-less writing runs use.
    os.environ["SONDER_AUTO_WORKSPACE"] = "1" if config.state.auto_workspace else "0"
    if config.state.default_workspace_root:
        os.environ["SONDER_DEFAULT_WORKSPACE_ROOT"] = config.state.default_workspace_root
    if include_typed_runtime:
        os.environ["SONDER_HOST"] = config.server.host
        os.environ["SONDER_PORT"] = str(config.server.port)
    # ``require_account`` predates the explicit mode field.  Preserve its
    # documented meaning when a configuration relies on the default api-key
    # mode rather than quietly letting the explicit default take precedence.
    auth_mode = config.server.auth_mode
    if config.server.require_account and auth_mode == "api-key":
        auth_mode = "account"
    effective_local_open = (
        auth_mode == "api-key"
        and not config.secrets.api_key
        and not config.server.require_account
    )
    if effective_local_open:
        os.environ.pop("SONDER_AUTH_MODE", None)
    else:
        os.environ["SONDER_AUTH_MODE"] = auth_mode
    os.environ["SONDER_REQUIRE_ACCOUNT"] = "1" if config.server.require_account else "0"
    os.environ["SONDER_ALLOW_REGISTRATION"] = (
        "1" if config.server.allow_registration else "0"
    )
    os.environ["SONDER_PUBLIC_HOSTING"] = (
        "1" if config.server.public_hosting else "0"
    )
    if include_typed_runtime:
        os.environ["SONDER_MAX_REQUEST_BYTES"] = str(config.server.max_request_bytes)
        os.environ["SONDER_MAX_CONCURRENT_REQUESTS"] = str(
            config.server.max_concurrent_requests
        )
        os.environ["SONDER_REQUEST_TIMEOUT_SECONDS"] = str(
            config.server.request_timeout_seconds
        )
        os.environ["SONDER_STREAM_IDLE_TIMEOUT_SECONDS"] = str(
            config.server.stream_idle_timeout_seconds
        )
        os.environ["SONDER_CORS_ORIGINS"] = ",".join(config.server.cors_origins)
        os.environ["SONDER_REASONING_AUDIENCE"] = config.server.reasoning_audience
        os.environ["SONDER_HTTP_SESSION_STATE_LIMIT"] = str(config.server.session_state_limit)
        os.environ["SONDER_HTTP_SESSION_STATE_OWNER_LIMIT"] = str(
            config.server.session_state_owner_limit
        )
        os.environ["SONDER_TRAIN_MAX_N"] = str(config.server.train_max_n)
    # The stdlib HTTP adapter has a final bind-time gate as well as config
    # validation.  Export the validated proxy declaration so a direct adapter
    # import cannot weaken a non-loopback deployment between those boundaries.
    # The preflight and legacy deployment probes still consume this explicit
    # proxy declaration before the HTTP adapter is fully active.
    os.environ["SONDER_TLS_TERMINATED_BY_PROXY"] = (
        "1" if config.server.tls_terminated_by_proxy else "0"
    )
    # Canonical ``serve`` binds the validated URL into the typed endpoint
    # adapter before lazy legacy providers are composed.  Keep exporting the
    # variable for compatibility subcommands, but do not recreate the mutable
    # environment bridge on the canonical path.
    # The worker list and consent flag must cross the canonical serve path so
    # TOML workers are not silently discarded before the lazy pool is built.
    # OLLAMA_HOST remains a legacy compatibility override and is exported only
    # for compatibility subcommands; canonical typed serve uses its bound
    # endpoint directly.
    if config.ollama.workers:
        os.environ["SONDER_OLLAMA_WORKERS"] = ",".join(config.ollama.workers)
    if config.ollama.trusted_origins:
        os.environ["SONDER_TRUSTED_ORIGINS"] = ",".join(config.ollama.trusted_origins)
    else:
        os.environ.setdefault("SONDER_TRUSTED_ORIGINS", "")
    if include_typed_runtime:
        os.environ["SONDER_OLLAMA_POOL_MAX_WORKERS"] = str(
            config.ollama.worker_pool_max_workers
        )
        os.environ["SONDER_OLLAMA_WORKER_MAX_INFLIGHT"] = str(
            config.ollama.worker_max_inflight
        )
        os.environ["SONDER_OLLAMA_WORKER_QUEUE_DEPTH"] = str(
            config.ollama.worker_queue_depth
        )
        os.environ["SONDER_OLLAMA_WORKER_PROBE_PARALLELISM"] = str(
            config.ollama.worker_capability_probe_parallelism
        )
        os.environ["SONDER_OLLAMA_WORKER_PROBE_BATCH_SIZE"] = str(
            config.ollama.worker_capability_probe_batch_size
        )
        os.environ["SONDER_OLLAMA_WORKER_STATUS_PAGE_SIZE"] = str(
            config.ollama.worker_status_page_size
        )
        os.environ["SONDER_OLLAMA_WORKER_ADMISSION_TIMEOUT_MS"] = str(
            config.ollama.worker_admission_timeout_ms
        )
        os.environ["SONDER_OLLAMA_WORKER_FAILURE_THRESHOLD"] = str(
            config.ollama.worker_failure_threshold
        )
        os.environ["SONDER_OLLAMA_WORKER_COOLDOWN_SECONDS"] = str(
            config.ollama.worker_cooldown_seconds
        )
        os.environ["SONDER_OLLAMA_WORKER_CAPABILITY_TTL_SECONDS"] = str(
            config.ollama.worker_capability_ttl_seconds
        )
        os.environ["SONDER_OLLAMA_WORKER_PROBE_TIMEOUT_MS"] = str(
            config.ollama.worker_probe_timeout_ms
        )
    os.environ["SONDER_INFERENCE_BASE_URL"] = config.inference.url
    if config.inference.ready_file:
        os.environ["SONDER_INFERENCE_READY_FILE"] = config.inference.ready_file
    if config.inference.api_key_file:
        os.environ["SONDER_INFERENCE_API_KEY_FILE"] = config.inference.api_key_file
    os.environ["SONDER_ALLOW_REMOTE_INFERENCE"] = (
        "1" if (config.inference.allow_remote or config.ollama.allow_remote) else "0"
    )
    if config.inference.private_workers:
        os.environ["SONDER_INFERENCE_PRIVATE_WORKERS"] = config.inference.private_workers
    if config.inference.model:
        os.environ["SONDER_INFERENCE_MODEL"] = config.inference.model
    if config.inference.embed_model:
        os.environ["SONDER_INFERENCE_EMBED_MODEL"] = config.inference.embed_model
    if config.inference.rerank_model:
        os.environ["SONDER_INFERENCE_RERANK_MODEL"] = config.inference.rerank_model
    if config.inference.tier_models:
        os.environ["SONDER_INFERENCE_TIER_MODELS"] = config.inference.tier_models
    os.environ["SONDER_INFERENCE_MAX_INFLIGHT"] = str(config.inference.max_inflight)
    os.environ["SONDER_INFERENCE_TIMEOUT_SECONDS"] = str(
        config.inference.request_timeout_seconds
    )
    os.environ["SONDER_INFERENCE_HEALTH_TTL_SECONDS"] = str(
        config.inference.health_ttl_seconds
    )
    os.environ["SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS"] = str(
        config.inference.health_timeout_seconds
    )
    os.environ["SONDER_INFERENCE_HEALTH_STALE_SECONDS"] = str(
        config.inference.health_stale_seconds
    )
    os.environ["SONDER_INFERENCE_STARTUP_TIMEOUT_SECONDS"] = str(
        config.inference.startup_timeout_seconds
    )
    os.environ["SONDER_ALLOW_CLOUD"] = "1" if config.features.cloud else "0"
    os.environ["SONDER_WEB_TOOLS"] = "1" if config.features.web else "0"
    os.environ["SONDER_LIVE_RELOAD"] = "1" if config.features.live_reload else "0"
    os.environ["SONDER_SEMANTIC_TIER_ROUTING"] = (
        "1" if config.features.semantic_tier_routing else "0"
    )
    os.environ["SONDER_SOURCE_MODIFICATION"] = (
        "1" if config.features.source_modification else "0"
    )
    os.environ["SONDER_HOST_CONTROL"] = (
        "1" if config.features.host_control else "0"
    )
    os.environ["SONDER_TRAINING"] = "1" if config.features.training else "0"
    os.environ["SONDER_NPU"] = "1" if config.features.npu else "0"
    feature_gates.warn_disabled(config.features)
    os.environ["SONDER_EXPOSE_REASONING"] = (
        "1" if config.features.expose_reasoning else "0"
    )
    os.environ["SONDER_ALLOW_PRIVATE_COT"] = (
        "1" if config.features.allow_private_cot else "0"
    )
    os.environ["SONDER_LOCATION_CONSENT"] = (
        "1" if config.features.location_consent else "0"
    )
    if include_typed_runtime:
        os.environ["SONDER_QUEUE_DEPTH"] = str(config.capacity.queue_depth)
        os.environ["SONDER_SPECULATION_SLOTS"] = str(
            config.capacity.model_generations
        )
        os.environ["SONDER_METRICS"] = "1" if config.observability.metrics_enabled else "0"
    if config.secrets.api_key:
        os.environ["SONDER_API_KEY"] = config.secrets.api_key
    if config.secrets.auth_secret:
        os.environ["SONDER_AUTH_SECRET"] = config.secrets.auth_secret


def _configure_typed_home(config) -> None:
    """Bind a non-empty typed state home without mutating ``os.environ``."""
    if config.state.home:
        runtime_paths.configure_home(config.state.home)


def _stamp_home_before_stores(*, gate: bool) -> bool:
    """Stamp a fresh state home at epoch 2 before any store is created.

    Every entry point that creates stores (``migrate``, ``repl``, ``mcp``)
    must do this exactly as ``serve`` does, otherwise it leaves an unstamped
    home that the next ``serve`` refuses.  A home holding legacy state is left
    untouched.  With ``gate`` the home must also already be at epoch 2 (the
    ``serve`` contract); a refusal is printed and ``False`` returned.
    """
    from sonder_runtime.adapters.persistence.sqlite.bridge_migration import (
        require_epoch_2, stamp_fresh_home,
    )
    from sonder_runtime.domain.common.errors import MigrationRequired

    home = runtime_paths.ensure_home()
    try:
        stamp_fresh_home(home)
        if gate:
            require_epoch_2(home)
    except MigrationRequired as exc:
        print(
            f"migration required before startup: {exc}; "
            "run `migrate --adopt-epoch2`",
            file=sys.stderr,
        )
        return False
    return True


def cmd_serve(args) -> int:
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    # Export worker config to env early so the pool sees it even if
    # server.py is imported before configure_typed_workers runs.
    os.environ["SONDER_OLLAMA_WORKERS"] = ",".join(config.ollama.workers)
    os.environ["SONDER_ALLOW_REMOTE_INFERENCE"] = (
        "1" if (config.inference.allow_remote or config.ollama.allow_remote) else "0"
    )
    os.environ["SONDER_TRUSTED_ORIGINS"] = ",".join(config.ollama.trusted_origins)
    from sonder_runtime.platform.logging import configure_logging
    configure_logging(
        level=config.observability.log_level,
        log_format=config.observability.log_format,
        redactor=_redactor_for_config(config),
    )
    _configure_typed_inference_endpoint(config)
    if not args.skip_preflight:
        report = _run_preflight(
            config, check_ollama=not args.skip_ollama
        )
        if not report.ok:
            for check in report.checks:
                if check.required and not check.ok:
                    print(f"PREFLIGHT FAIL: {check.name}: {check.detail}",
                          file=sys.stderr)
            print("refusing to bind with failed preflight "
                  "(use --skip-preflight only for recovery work)",
                  file=sys.stderr)
            return 1
    # Bind non-HTTP typed state before migration/binding. The canonical HTTP
    # adapter publishes its artifact/control bindings inside serve.main's
    # ownership guard, after migrations have succeeded, so a refused migration
    # cannot leave a live route behind.
    _configure_typed_home(config)
    from sonder_runtime.adapters import embeddings as sonder_embeddings
    sonder_embeddings.configure_typed_endpoint(config.inference.url)
    from sonder_runtime.adapters.inference import ollama_pool
    ollama_pool.configure_typed_workers(
        config.ollama.workers,
        allow_remote=bool(config.inference.allow_remote or config.ollama.allow_remote),
        trusted_origins=config.ollama.trusted_origins,
        failure_threshold=config.ollama.worker_failure_threshold,
        cooldown_seconds=config.ollama.worker_cooldown_seconds,
        admission_timeout_ms=config.ollama.worker_admission_timeout_ms,
        capability_ttl_seconds=config.ollama.worker_capability_ttl_seconds,
        probe_timeout_ms=config.ollama.worker_probe_timeout_ms,
        max_inflight_per_worker=config.ollama.worker_max_inflight,
        queue_depth=config.ollama.worker_queue_depth,
        max_workers=config.ollama.worker_pool_max_workers,
        capability_probe_parallelism=(
            config.ollama.worker_capability_probe_parallelism
        ),
        capability_probe_batch_size=config.ollama.worker_capability_probe_batch_size,
        status_page_size=config.ollama.worker_status_page_size,
    )
    from sonder_runtime.adapters.inference import gpu_admission
    gpu_admission.configure_typed_gpu_admission(config.gpu_admission)
    from sonder_runtime.adapters.inference import ollama_vision
    ollama_vision.configure_typed_request_timeout(
        config.ollama.request_timeout_seconds,
    )
    from sonder_runtime.adapters.persistence.sqlite.bridge_migration import (
        require_epoch_2, stamp_fresh_home,
    )
    from sonder_runtime.domain.common.errors import MigrationRequired

    try:
        # Stamp a truly fresh home before migrations create its stores, then
        # gate both new and existing homes before opening the listener.
        stamp_fresh_home(runtime_paths.default_home())
        require_epoch_2(runtime_paths.default_home())
    except MigrationRequired as exc:
        print(
            f"migration required before serve: {exc}; "
            "run `migrate --adopt-epoch2`",
            file=sys.stderr,
        )
        return 1
    import sonder_runtime.interfaces.http.serve as sonder_serve
    _export_runtime_environment(config, include_typed_runtime=False)

    # MIGRATING phase: no listener opens until migrations complete.
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    try:
        sonder_migrations.migrate_all(
            busy_timeout_ms=config.state.sqlite_busy_timeout_ms
        )
    except sonder_migrations.MigrationError as exc:
        print(f"migration failed, refusing to bind: {exc}", file=sys.stderr)
        return 1

    try:
        from sonder_runtime.adapters.persistence.operations_store import OperationsStore
        pruned = OperationsStore().prune_events(
            config.observability.audit_retention_days
        )
        if pruned:
            print(f"pruned {pruned} audit events older than "
                  f"{config.observability.audit_retention_days} days")
    except Exception:
        pass

    from sonder_runtime.bootstrap.legacy_interfaces import (
        configure_legacy_application,
        configure_legacy_interfaces,
        configure_legacy_capacity,
    )
    from sonder_runtime.bootstrap.app import (
        close_default_runtime_resources, default_app, start_inference_membership,
    )
    from sonder_runtime.interfaces.http.handlers import RecallHandler, OutcomeHandler
    # Compose typed admission before any boundary resolves the legacy root.
    app = default_app(config=config)
    try:
        configure_legacy_application(app)
        start_inference_membership(app)
        configure_legacy_interfaces()
        configure_legacy_capacity(
            autopilot_runs=config.capacity.autopilot_runs,
            fleet_workers=config.capacity.fleet_workers,
            training_jobs=config.capacity.training_jobs,
        )
        sonder_serve.configure_thin_handlers({
            "/v1/recall": RecallHandler(app.memory),
            "/v1/outcome": OutcomeHandler(app.memory),
        })
        sys.argv = ["python -m sonder_runtime serve", str(config.server.port)]
        sonder_serve.main(config=config, _close_default_resources=False)
    finally:
        close_default_runtime_resources(timeout=5)
    return 0


def _repl_is_interactive(*, machine_output: bool, stdin=None, stdout=None) -> bool:
    if machine_output:
        return False
    for stream in (stdin or sys.stdin, stdout or sys.stdout):
        try:
            if not stream.isatty():
                return False
        except (AttributeError, OSError, ValueError):
            return False
    return True


def _configure_repl_logging(config, *, machine_output: bool, stdin=None, stdout=None):
    """Keep JSON log lines off the interactive REPL (serve/MCP unchanged).

    Records go to ``SONDER_HOME/logs/repl.log``; on a terminal, WARNING+ is
    queued in ``application.ports.repl_notices`` for the REPL to drain between
    turns. ``SONDER_REPL_LOG_STDERR=1`` restores JSON on stderr.
    """
    from sonder_runtime.application.ports import repl_notices
    from sonder_runtime.platform.logging import configure_repl_logging

    interactive = _repl_is_interactive(
        machine_output=machine_output, stdin=stdin, stdout=stdout,
    )
    queue = repl_notices.ReplNoticeQueue() if interactive else None
    plan = configure_repl_logging(
        home=runtime_paths.default_home(),
        interactive=interactive,
        notice_sink=None if queue is None else queue.push,
        redactor=_redactor_for_config(config),
        log_format=config.observability.log_format,
    )
    repl_notices.install_repl_notices(
        queue if plan.console == "notices" else None,
        log_path=plan.file_path,
    )
    return plan


_STARTUP_NOTICE = "Starting Sonder..."
_ERASE_LINE = "\r\x1b[K"


def _erase_startup_notice(shown: bool) -> None:
    if shown:
        sys.stderr.write(_ERASE_LINE)
        sys.stderr.flush()


def cmd_repl(args) -> int:
    # Startup takes seconds; say so at once instead of sitting silent. No
    # newline: the line is erased in place (CR + erase-line) before the banner
    # or an error, so the finished screen is unchanged. That needs escapes and
    # a redraw, so the REPL's own capability detection decides: never under
    # NO_COLOR, SONDER_PLAIN, TERM=dumb, a pipe, or a console without VT.
    from sonder_runtime.interfaces.repl.style import detect_caps

    caps = detect_caps(stream=sys.stderr)
    notice = not args.json and caps.color != "none" and not caps.plain
    if notice:
        sys.stderr.write(_STARTUP_NOTICE)
        sys.stderr.flush()
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        _erase_startup_notice(notice)
        print(str(exc), file=sys.stderr)
        return 2
    from sonder_runtime.bootstrap.playbooks import get_store, note_context
    from sonder_runtime.adapters.playbook_review import approve_pending, reconcile
    runtime_config = config
    def repl_playbook_store(*, config=None, home=None):
        return get_store(config=config or runtime_config, home=home)
    from sonder_runtime.bootstrap import playbook_context as bootstrap_playbook_context
    configure_playbook_surface(
        repl_playbook_store,
        note_context, approve_pending, bootstrap_playbook_context.reload_index, reconcile,
    )
    _configure_typed_home(config)
    _configure_repl_logging(config, machine_output=bool(args.json))
    _export_runtime_environment(config)
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
    if not _stamp_home_before_stores(gate=True):
        _erase_startup_notice(notice)
        return 1
    try:
        sonder_migrations.migrate_all(
            busy_timeout_ms=config.state.sqlite_busy_timeout_ms
        )
    except sonder_migrations.MigrationError as exc:
        _erase_startup_notice(notice)
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    import sonder_runtime.interfaces.repl.repl as sonder_repl

    sonder_repl.startup_notice_pending = notice
    from sonder_runtime.bootstrap.legacy_interfaces import configure_legacy_interfaces

    configure_legacy_interfaces()
    if not args.json:
        sonder_repl.prefetch_banner_source()
    from sonder_runtime.bootstrap.app import (
        close_default_runtime_resources, default_app,
    )
    from sonder_runtime.bootstrap.legacy_interfaces import configure_legacy_application

    owned_application = None
    try:
        owned_application = default_app(config=config)
        configure_legacy_application(owned_application)
        from sonder_runtime.bootstrap.app import start_inference_membership
        start_inference_membership(owned_application)
        if args.json:
            sonder_repl.run_jsonl()
        else:
            sonder_repl.main()
    finally:
        sonder_repl.discard_banner_prefetch()
        if owned_application is not None:
            close_default_runtime_resources(timeout=5)
    return 0


def cmd_mcp(args) -> int:
    if getattr(args, "inspect_external", False):
        try:
            config = _load_config(args)
        except sonder_config.ConfigError:
            config = None
        from sonder_runtime.adapters.external_mcp import inspect_external_mcp_manifests

        mcp_cfg = getattr(config, "external_mcp", None) if config is not None else None
        raw_servers = getattr(mcp_cfg, "servers", None) if mcp_cfg is not None else None
        report = inspect_external_mcp_manifests(raw_servers, opt_in=True)
        print(json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2, sort_keys=True))
        return 0
    if getattr(args, "progressive_tools", False) and not getattr(args, "native", False):
        print("--progressive-tools requires --native", file=sys.stderr)
        return 2
    if getattr(args, "native", False):
        from sonder_runtime.adapters.security import unsafe_lab

        try:
            unsafe_lab.require_startup()
        except unsafe_lab.UnsafeLabError as exc:
            print(f"native MCP startup refused: {exc}", file=sys.stderr)
            return 2
        try:
            config = _load_config(args)
        except sonder_config.ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        from sonder_runtime.bootstrap.app import build_application
        from sonder_runtime.bootstrap.native_mcp import run_native_mcp

        _configure_typed_home(config)
        from sonder_runtime.platform.logging import configure_logging
        configure_logging(
            level=config.observability.log_level,
            log_format=config.observability.log_format,
            redactor=_redactor_for_config(config),
        )
        _export_runtime_environment(config, include_typed_runtime=False)
        import sonder_runtime.adapters.persistence.migrations as sonder_migrations
        if not _stamp_home_before_stores(gate=True):
            return 1
        try:
            sonder_migrations.migrate_all(
                busy_timeout_ms=config.state.sqlite_busy_timeout_ms
            )
        except sonder_migrations.MigrationError as exc:
            print(f"migration failed: {exc}", file=sys.stderr)
            return 1
        application = build_application(config=config)
        try:
            from sonder_runtime.bootstrap.app import start_inference_membership
            start_inference_membership(application)
            from sonder_runtime.adapters.cloud_model_refresh_schedule import start_scheduled_refresh
            start_scheduled_refresh(origin=config.inference.url)
            # run_native_mcp returns the number of frames served, not a
            # status: a session that reached EOF cleanly exits 0.
            if getattr(args, "progressive_tools", False):
                run_native_mcp(application, close_compute_on_exit=False, progressive_tools=True)
            else:
                run_native_mcp(application, close_compute_on_exit=False)
            return 0
        finally:
            application.close_providers(timeout=5)
    from sonder_runtime.bootstrap.app import close_default_runtime_resources

    owned_application = None
    def _configure_mcp_legacy() -> None:
        nonlocal owned_application
        config = _load_config(args)
        _configure_typed_home(config)
        from sonder_runtime.platform.logging import configure_logging
        configure_logging(
            level=config.observability.log_level,
            log_format=config.observability.log_format,
            redactor=_redactor_for_config(config),
        )
        _export_runtime_environment(config)
        _stamp_home_before_stores(gate=False)
        from sonder_runtime.bootstrap.app import default_app
        from sonder_runtime.bootstrap.legacy_mcp import configure_legacy_application
        _configure_typed_inference_endpoint(config)
        from sonder_runtime.adapters.inference import ollama_pool
        ollama_pool.configure_typed_workers(
            config.ollama.workers,
            allow_remote=bool(config.inference.allow_remote or config.ollama.allow_remote),
            trusted_origins=config.ollama.trusted_origins,
            failure_threshold=config.ollama.worker_failure_threshold,
            cooldown_seconds=config.ollama.worker_cooldown_seconds,
            admission_timeout_ms=config.ollama.worker_admission_timeout_ms,
            capability_ttl_seconds=config.ollama.worker_capability_ttl_seconds,
            probe_timeout_ms=config.ollama.worker_probe_timeout_ms,
            max_inflight_per_worker=config.ollama.worker_max_inflight,
            queue_depth=config.ollama.worker_queue_depth,
            max_workers=config.ollama.worker_pool_max_workers,
            capability_probe_parallelism=(
                config.ollama.worker_capability_probe_parallelism
            ),
            capability_probe_batch_size=config.ollama.worker_capability_probe_batch_size,
            status_page_size=config.ollama.worker_status_page_size,
        )
        from sonder_runtime.adapters.inference import gpu_admission
        gpu_admission.configure_typed_gpu_admission(config.gpu_admission)
        # Do not reset typed worker configuration after the application binds
        # its pool: that would erase the shared compatibility pool reference.
        owned_application = default_app(config=config)
        configure_legacy_application(owned_application)
        from sonder_runtime.bootstrap.app import start_inference_membership
        start_inference_membership(owned_application)
        from sonder_runtime.adapters.cloud_model_refresh_schedule import start_scheduled_refresh
        start_scheduled_refresh(origin=config.inference.url)

    from sonder_runtime.adapters.security import unsafe_lab

    try:
        McpCommand(build_legacy_server_mcp_runtime()).execute(_configure_mcp_legacy)
    except sonder_config.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except unsafe_lab.UnsafeLabError as exc:
        # Same refusal contract as --native: a clean message and exit 2, not
        # a traceback and exit 1. The gate still runs before any adapter.
        print(f"MCP startup refused: {exc}", file=sys.stderr)
        return 2
    finally:
        if owned_application is not None:
            close_default_runtime_resources(timeout=5)
    return 0


def cmd_drain(args) -> int:
    """Request graceful drain via POST /v1/admin/drain."""
    import urllib.error
    import urllib.request
    import uuid

    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{config.server.port}/v1/admin/drain"
    request = urllib.request.Request(url, method="POST", data=b"")
    if config.secrets.api_key:
        request.add_header("Authorization", f"Bearer {config.secrets.api_key}")
    request.add_header("Idempotency-Key", f"drain-{uuid.uuid4().hex}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        hint = " (check SONDER_API_KEY / --secrets)" if exc.code in (401, 403) else ""
        print(f"drain request rejected: HTTP {exc.code}{hint}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(
            f"cannot reach the runtime on port {config.server.port}: {exc}"
            " (check: python -m sonder_runtime status)",
            file=sys.stderr,
        )
        return 1
    _emit(payload, as_json=args.json)
    return 0


def cmd_update(args) -> int:
    import sonder_runtime.adapters.updates.engine as sonder_update_engine
    import sonder_runtime.adapters.updates.service as sonder_updates

    manager = sonder_update_engine.UpdateManager()
    try:
        if args.update_command == "status":
            _emit(manager.status(), as_json=args.json)
            return 0
        if args.update_command == "build":
            result = sonder_updates.build_bundle(
                args.source, args.output,
                version=args.bundle_version,
                channel=args.channel,
            )
            _emit(result, as_json=args.json)
            return 0
        if args.update_command == "import":
            plan = manager.import_offline(
                args.path,
                channel=args.channel,
                allow_unverified=args.allow_unverified,
                idempotency_key=args.idempotency_key,
            )
            payload = dict(plan)
            if plan["status"] == "available":
                payload["confirm_nonce"] = (
                    sonder_update_engine.confirm_nonce_for(plan)
                )
            _emit(payload, as_json=args.json)
            return 0 if plan["status"] == "available" else 1
        if args.update_command == "install":
            plan = manager.install(
                args.update_id,
                confirm=args.confirm or "",
                allow_unverified=args.allow_unverified,
                skip_backup=args.skip_backup,
            )
            _emit(dict(plan), as_json=args.json)
            return 0 if plan["status"] == "committed" else 1
        if args.update_command == "rollback":
            active = manager.rollback(confirm=args.confirm or "")
            _emit(dict(active), as_json=args.json)
            print(
                "Rollback complete. Restart the service to run the restored "
                "release.",
                file=sys.stderr if args.json else sys.stdout,
            )
            return 0
        if args.update_command == "cancel":
            plan = manager.cancel(args.update_id)
            _emit(dict(plan), as_json=args.json)
            return 0
        raise AssertionError(args.update_command)
    except sonder_updates.UpdateError as exc:
        print(f"update failed: {exc}", file=sys.stderr)
        return 1


def cmd_rotate_key(args) -> int:
    import sonder_runtime.adapters.secrets as sonder_secrets

    # Resolve the secrets file exactly like every other command does:
    # --secrets, then SONDER_SECRETS, then <state home>/sonder.env. Only
    # --secrets used to count, so an operator whose runtime reads its key via
    # SONDER_SECRETS was refused.
    secrets_path = _configured_path(args.secrets, "SONDER_SECRETS", "sonder.env")
    if not secrets_path:
        print(
            "rotate-key requires --secrets <path> (or SONDER_SECRETS, or a "
            "sonder.env in the state home)",
            file=sys.stderr,
        )
        return 2
    # --config/--set select the state home that receives the rotation state
    # and the audit event; both used to land in the environment's home. The
    # configuration is validated exactly as serve validates it (including the
    # secrets file), so a key is never rotated under a configuration the
    # restarted server would reject.
    try:
        config = _load_config(args)
    except sonder_config.ConfigError as exc:
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_config",
                            "message": "configuration error",
                            "hint": "fix sonder.toml or --set overrides and retry",
                        },
                    },
                    sort_keys=True,
                    ensure_ascii=True,
                    allow_nan=False,
                ),
                file=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return 2
    _configure_typed_home(config)
    try:
        report = sonder_secrets.rotate_api_key(
            secrets_path, overlap_seconds=args.overlap_seconds
        )
    except sonder_secrets.RotationError as exc:
        print(f"rotation failed: {exc}", file=sys.stderr)
        return 1
    from sonder_runtime.adapters.persistence.operations_store import OperationsStore

    try:
        OperationsStore().record_event(
            component="secrets",
            event_code="API_KEY_ROTATED",
            summary="API key rotated",
            detail={
                "previous_accepted_until": report["previous_accepted_until"]
            },
        )
    except Exception:
        print("WARNING: key rotation succeeded but audit record "
              "could not be written", file=sys.stderr)
    _emit(report, as_json=args.json)
    return 0


def cmd_eval_history(args) -> int:
    """Inspect history or explicitly append already-computed evidence.

    This command never runs an evaluation and never calls a model.
    """
    from .adapters import evaluation_history_store as eval_history

    try:
        if args.eval_history_command == "status":
            payload = eval_history.history_status(
                args.history,
                model=args.model,
                model_digest=args.model_digest,
                suite=args.suite,
                suite_version=args.suite_version,
                suite_digest=args.suite_digest,
                tolerance=args.tolerance,
            )
        elif args.eval_history_command == "replay-retained":
            from sonder_runtime.bootstrap.app import default_app

            injected_factory = getattr(args, "_evaluator_factory", None)
            if callable(injected_factory):
                evaluator_factory = injected_factory
            else:
                cand_arg = getattr(args, "candidate_outputs", None)
                if not isinstance(cand_arg, str) or not cand_arg.strip():
                    raise eval_history.HistoryError(
                        "replay-retained requires --candidate-outputs <json_path> (never executes a model)"
                    )
                allowed_root_arg = getattr(args, "allowed_root", None)
                if isinstance(allowed_root_arg, str) and allowed_root_arg.strip():
                    root_real = os.path.realpath(allowed_root_arg.strip())
                else:
                    root_real = os.path.realpath(os.getcwd())
                root_pfx = root_real.rstrip(os.sep) + os.sep
                cand_real = os.path.normpath(os.path.realpath(os.path.join(root_real, cand_arg.strip())))
                if not cand_real.startswith(root_pfx) or not os.path.normcase(cand_real).startswith(
                    os.path.normcase(root_pfx)
                ):
                    raise eval_history.HistoryError("candidate_outputs path escapes allowed_root")
                st = os.lstat(cand_real)
                if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
                    raise eval_history.HistoryError(
                        "candidate_outputs must be a regular JSON file <= 1 MiB"
                    )
                fd = os.open(
                    cand_real,
                    os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    fst = os.fstat(fd)
                    if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino) or fst.st_size > 1024 * 1024:
                        raise eval_history.HistoryError("candidate_outputs changed during open")
                    chunks: list[bytes] = []
                    rem = int(fst.st_size) + 1
                    while rem > 0:
                        blk = os.read(fd, min(65536, rem))
                        if not blk:
                            break
                        chunks.append(blk)
                        rem -= len(blk)
                    raw_cand = b"".join(chunks)
                finally:
                    os.close(fd)
                if len(raw_cand) > 1024 * 1024:
                    raise eval_history.HistoryError("candidate_outputs exceeds 1 MiB limit")
                parsed_outputs = json.loads(raw_cand.decode("utf-8"))
                if not isinstance(parsed_outputs, list):
                    raise eval_history.HistoryError("candidate_outputs JSON must be a list of step outputs")
                frozen_outputs = tuple(parsed_outputs)

                def _make_static_evaluator():
                    it = iter(frozen_outputs)

                    def _step(_inp):
                        try:
                            return next(it)
                        except StopIteration as stop_exc:
                            raise eval_history.HistoryError(
                                "candidate_outputs has fewer entries than retained trajectory steps"
                            ) from stop_exc

                    return _step

                evaluator_factory = _make_static_evaluator

            eval_svc_getter = default_app().evaluation_service
            eval_svc = eval_svc_getter() if callable(eval_svc_getter) else None
            if eval_svc is None:
                raise eval_history.HistoryError("evaluation service unavailable")
            payload = eval_svc.replay_retained_failure(
                args.digest,
                evaluator_factory,
                evaluator_version=args.evaluator_version,
            )
        else:
            payload = eval_history.record_result(
                args.history,
                model=args.model,
                model_digest=args.model_digest,
                suite=args.suite,
                suite_version=args.suite_version,
                suite_digest=args.suite_digest,
                passed=args.passed,
                total=args.total,
                recorded_at=args.recorded_at,
                source=args.source,
            )
    except (eval_history.HistoryError, ValueError, KeyError, OSError, TimeoutError) as exc:
        print("evaluation history error: %s" % exc, file=sys.stderr)
        return 2
    _emit(payload, as_json=args.json)
    return 0


def cmd_artifact_mobility(args) -> int:
    """Local operator-only adapter; never registered as a model-facing tool."""
    from sonder_runtime.bootstrap.app import _artifact_mobility_operator_application
    from sonder_runtime.bootstrap.artifact_mobility import mobility_error_projection
    try:
        application = _artifact_mobility_operator_application()
        if args.mobility_command == "status":
            payload = application.artifact_mobility_status(args.operation_id)
        elif args.mobility_command == "list":
            payload = application.artifact_mobility_list()
        elif args.mobility_command == "send":
            payload = application._artifact_mobility_binding().send(
                args.source_artifact, confirm_destination=args.confirm_destination)
        elif args.mobility_command == "resume":
            payload = application._artifact_mobility_binding().resume(args.operation_id)
        else:
            payload = {"outcome_code": "INVALID_REQUEST"}
        _emit(payload, as_json=args.json)
        return 2 if set(payload) == {"outcome_code"} else 0
    except Exception as error:
        _emit(mobility_error_projection(error), as_json=args.json)
        return 2


_MAX_RETRIEVAL_EVAL_BYTES = 8 * 1024 * 1024


def _retrieval_eval_unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key in retrieval evaluation input")
    return out


def _retrieval_eval_reject_nonfinite(constant: str) -> None:
    raise ValueError(f"non-finite JSON constant not allowed: {constant}")


def _retrieval_eval_str_set(raw: object, field_name: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise ValueError(f"{field_name} must be a list of non-empty strings")
    return frozenset(raw)


def _load_retrieval_eval_cases(json_path: str) -> dict[str, object]:
    import math
    import stat
    from pathlib import Path

    from sonder_runtime.application.memory.retrieval_evaluation import (
        MAX_EVALUATION_CASES,
        MAX_RESULTS_PER_CASE,
        RetrievalLabel,
        RetrievedMemory,
    )

    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    raw_path = Path(json_path)
    for candidate in (raw_path, *raw_path.parents):
        try:
            cst = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"cannot inspect retrieval evaluation path ({type(exc).__name__})") from exc
        if stat.S_ISLNK(cst.st_mode) or bool(getattr(cst, "st_file_attributes", 0) & reparse_attr):
            raise ValueError("retrieval evaluation path must not contain symlinks or reparse points")
    try:
        lst = os.lstat(raw_path)
    except OSError as exc:
        raise ValueError(f"cannot open retrieval evaluation file ({type(exc).__name__})") from exc
    if not stat.S_ISREG(lst.st_mode):
        raise ValueError("retrieval evaluation path must be a regular file")
    if not (0 <= lst.st_size <= _MAX_RETRIEVAL_EVAL_BYTES):
        raise ValueError("retrieval evaluation file exceeds 8 MiB limit")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(raw_path), flags)
    except OSError as exc:
        raise ValueError(f"cannot open retrieval evaluation file ({type(exc).__name__})") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("retrieval evaluation path must be a regular file")
        if not (0 <= fst.st_size <= _MAX_RETRIEVAL_EVAL_BYTES):
            raise ValueError("retrieval evaluation file exceeds 8 MiB limit")
        if lst.st_ino != 0 and (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
            raise ValueError("retrieval evaluation file changed while opening")
        chunks: list[bytes] = []
        remaining = _MAX_RETRIEVAL_EVAL_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
        if len(raw_bytes) > _MAX_RETRIEVAL_EVAL_BYTES:
            raise ValueError("retrieval evaluation file exceeds 8 MiB limit")
    finally:
        os.close(fd)
    data = json.loads(
        raw_bytes.decode("utf-8"),
        object_pairs_hook=_retrieval_eval_unique_pairs,
        parse_constant=_retrieval_eval_reject_nonfinite,
    )
    raw_items: list[tuple[str, object]]
    if isinstance(data, dict) and "cases" in data:
        inner = data["cases"]
        if isinstance(inner, dict):
            raw_items = [(str(k), v) for k, v in inner.items()]
        elif isinstance(inner, list):
            raw_items = [("", v) for v in inner]
        else:
            raise ValueError("cases must be an object or array")
    elif isinstance(data, dict):
        raw_items = [(str(k), v) for k, v in data.items()]
    elif isinstance(data, list):
        raw_items = [("", v) for v in data]
    else:
        raise ValueError("retrieval evaluation JSON must be an object or array")
    if len(raw_items) > MAX_EVALUATION_CASES:
        raise ValueError("too many retrieval evaluation cases")

    cases: dict[str, object] = {}
    for key_hint, entry in raw_items:
        if not isinstance(entry, dict):
            raise ValueError("each retrieval evaluation case must be an object")
        qid_raw = entry.get("query_id", key_hint)
        if not isinstance(qid_raw, str) or not qid_raw.strip():
            raise ValueError("query_id must be a non-empty string")
        qid = qid_raw.strip()
        if qid in cases:
            raise ValueError(f"duplicate query_id: {qid}")
        raw_ret = entry.get("retrieved", [])
        if not isinstance(raw_ret, list) or len(raw_ret) > MAX_RESULTS_PER_CASE:
            raise ValueError("retrieved must be a bounded list")
        retrieved_items: list[RetrievedMemory] = []
        for item in raw_ret:
            if isinstance(item, str):
                if not item:
                    raise ValueError("retrieved memory_id must be non-empty")
                retrieved_items.append(RetrievedMemory(memory_id=item))
                continue
            if not isinstance(item, dict):
                raise ValueError("each retrieved entry must be an object or string")
            mem_id = item.get("memory_id")
            if not isinstance(mem_id, str) or not mem_id:
                raise ValueError("retrieved memory_id must be a non-empty string")
            is_contra = item.get("is_contradictory", False)
            is_stale = item.get("is_stale", False)
            ctx_tok = item.get("context_tokens", 0)
            if type(is_contra) is not bool or type(is_stale) is not bool:
                raise ValueError("is_contradictory and is_stale must be booleans")
            if type(ctx_tok) is not int or ctx_tok < 0:
                raise ValueError("context_tokens must be a non-negative integer")
            retrieved_items.append(
                RetrievedMemory(
                    memory_id=mem_id,
                    is_contradictory=is_contra,
                    is_stale=is_stale,
                    context_tokens=ctx_tok,
                )
            )
        lat_raw = entry.get("latency_ms", 0.0)
        if isinstance(lat_raw, bool) or not isinstance(lat_raw, (int, float)):
            raise ValueError("latency_ms must be a finite non-negative number")
        lat_val = float(lat_raw)
        if not math.isfinite(lat_val) or lat_val < 0.0:
            raise ValueError("latency_ms must be a finite non-negative number")
        cases[qid] = RetrievalLabel(
            query_id=qid,
            relevant_ids=_retrieval_eval_str_set(entry.get("relevant_ids"), "relevant_ids"),
            contradictory_ids=_retrieval_eval_str_set(entry.get("contradictory_ids"), "contradictory_ids"),
            stale_ids=_retrieval_eval_str_set(entry.get("stale_ids"), "stale_ids"),
            retrieved=tuple(retrieved_items),
            latency_ms=lat_val,
        )
    return cases


def cmd_retrieval_eval(args) -> int:
    """Offline read-only labeled retrieval evaluation (never writes eval-history)."""
    from sonder_runtime.application.memory.retrieval_evaluation import (
        MAX_RESULTS_PER_CASE,
        evaluate_labeled_mapping,
    )

    k = getattr(args, "k", None)
    if k is not None and (isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_RESULTS_PER_CASE):
        print(f"error: --k must be between 1 and {MAX_RESULTS_PER_CASE}", file=sys.stderr)
        return 2
    try:
        cases = _load_retrieval_eval_cases(args.json_path)
        metrics = evaluate_labeled_mapping(cases, k=k)  # type: ignore[arg-type]
    except (OSError, ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = metrics.as_dict()
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"retrieval-eval: cases={payload['cases']} evaluated={payload['evaluated_results']} "
            f"precision={payload['relevant_precision']:.4f} recall={payload['relevant_recall']:.4f} "
            f"contradiction={payload['contradiction_rate']:.4f} stale_recall={payload['stale_recall']:.4f} "
            f"p95_ms={payload['latency_p95_ms']:.2f}"
        )
    return 0


class _MobilityArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's normal error echoes rejected arguments, including URLs.
        self.exit(2, "artifact-mobility: INVALID_REQUEST\n")


def _check_mobility_arguments(values, parser):
    """Admit the complete local grammar before help or host composition."""
    action_options = {
        "send": {"--source-artifact", "--confirm-destination"},
        "resume": {"--operation-id"},
        "status": {"--operation-id"},
        "list": set(),
    }
    action = None
    index = 0
    while index < len(values):
        token = values[index]
        index += 1
        if token in ("--help", "-h"):
            continue
        if action is None and token in action_options:
            action = token
            continue
        if action is not None and token == "--json":
            continue
        option, separator, value = token.partition("=")
        if action is None or option not in action_options[action]:
            parser.error(None)
        if not separator:
            if index == len(values) or values[index].startswith("-"):
                parser.error(None)
            value = values[index]
            index += 1
        if option in ("--source-artifact", "--operation-id"):
            # IDs have exactly the store's bounded ASCII opaque-ID grammar.
            # Check length first; never normalize or echo a rejected value.
            if len(value) != 32 or any(char not in "0123456789abcdef" for char in value):
                parser.error(None)
        elif option == "--confirm-destination" and not is_public_mobility_label(value):
            parser.error(None)


class _ProductionArgumentParser(argparse.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        values = list(sys.argv[1:] if args is None else args)
        if any(value.casefold() == "artifact-mobility" for value in values):
            # Detect case variants before ordinary parsing can echo an earlier
            # misplaced value. Only exact lowercase syntax is admitted below.
            parser = _MobilityArgumentParser(prog="artifact-mobility", allow_abbrev=False)
            if not values or values[0] != "artifact-mobility":
                parser.error(None)
            _check_mobility_arguments(values[1:], parser)
            _add_mobility_arguments(parser)
            result = parser.parse_args(values[1:], namespace)
            result.command = "artifact-mobility"
            return result
        return super().parse_args(values, namespace)


def _add_mobility_arguments(parser):
    mobility_sub = parser.add_subparsers(dest="mobility_command", required=True,
        parser_class=_MobilityArgumentParser)
    for action in ("send", "resume", "status", "list"):
        mp = mobility_sub.add_parser(action, allow_abbrev=False)
        mp.add_argument("--json", action="store_true")
        if action == "send":
            mp.add_argument("--source-artifact", required=True)
            mp.add_argument("--confirm-destination", required=True)
        elif action in ("resume", "status"):
            mp.add_argument("--operation-id", required=True)
        mp.set_defaults(func=cmd_artifact_mobility)


def cmd_capabilities(args) -> int:
    from sonder_runtime.adapters.inference.capability_refresh import refresh_capabilities

    config = _load_config(args)
    _configure_typed_inference_endpoint(config)
    try:
        result = refresh_capabilities(
            origin=config.inference.url, home=config.state.home or None,
            models=args.model, timeout_seconds=args.timeout,
            context_tokens=args.context_tokens,
        )
    except (OSError, ValueError, TypeError):
        _emit({"status": "failed", "reason": "capability_refresh_configuration_or_storage_error"},
              as_json=args.json)
        return 1
    _emit(result, as_json=args.json)
    return 0 if all(item["status"] == "measured" for item in result["models"]) else 1


def cmd_models(args) -> int:
    from sonder_runtime.bootstrap.cloud_models_cli import run_cloud_refresh

    config = _load_config(args)
    _configure_typed_home(config)
    _configure_typed_inference_endpoint(config)
    return run_cloud_refresh(args, origin=config.inference.url, home=config.state.home or None)


def build_parser() -> argparse.ArgumentParser:
    parser = _ProductionArgumentParser(
        prog="python -m sonder_runtime",
        description="Sonder runtime production entry point",
    )
    parser.add_argument(
        "--version", action="version",
        version=f"sonder-runtime {sonder_version.build_info().version}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, *, ollama_flag: bool = False, json_help: str = "JSON output"):
        p.add_argument("--config", help="path to sonder.toml")
        p.add_argument("--secrets", help="path to the secrets env file")
        p.add_argument(
            "--set", action="append", metavar="SECTION.KEY=VALUE",
            help="explicit configuration override (highest precedence)",
        )
        p.add_argument("--json", action="store_true", help=json_help)
        if ollama_flag:
            p.add_argument(
                "--skip-ollama", action="store_true",
                help="do not probe the Ollama endpoint",
            )

    p = sub.add_parser("capabilities", help="refresh measured local model capability evidence")
    capabilities_sub = p.add_subparsers(dest="capability_command", required=True)
    cp = capabilities_sub.add_parser("refresh", help="probe configured local Ollama models")
    common(cp)
    cp.add_argument("--model", action="append", default=[], help="configured model subset (repeatable)")
    cp.add_argument("--timeout", type=float, default=120.0, help="wall seconds per model, maximum 300")
    cp.add_argument("--context-tokens", type=int, default=None, help="num_ctx used by probes and identity")
    cp.set_defaults(func=cmd_capabilities)
    from sonder_runtime.bootstrap.cloud_models_cli import add_parser as add_models_parser

    add_models_parser(sub, common=common, func=cmd_models)

    p = sub.add_parser("preflight", help="run startup checks, do not bind")
    common(p, ollama_flag=True)
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("doctor", help="consolidated read-only health report")
    common(p)
    p.add_argument(
        "--skip-ollama", action="store_true",
        help="do not probe the Ollama endpoint",
    )
    p.add_argument(
        "--skip-inference", action="store_true",
        help="do not probe the Sonder Inference endpoint",
    )
    p.add_argument(
        "--refresh-inventory", action="store_true",
        help="opt in to refreshing Ollama worker pool model inventory over admitted HTTP",
    )
    p.add_argument(
        "--inspect-external-mcp", action="store_true",
        help="opt in to inspecting approved external MCP servers via safe_manifest() only",
    )
    p.add_argument(
        "--storage-probe", action="store_true",
        help="explicitly run an 8 MiB/5 second state-storage throughput probe",
    )
    p.add_argument(
        "--fix-hints", action="store_true",
        help="print a prioritized read-only summary table of actionable fix "
             "hints grouped by severity (adds fix_hints under --json); never mutates state",
    )
    p.add_argument(
        "--acceleration", action="store_true",
        help="include read-only, content-free prewarm/CCD/iGPU/prepacker/SI/NPU acceleration status",
    )
    p.add_argument(
        "--prediction", action="store_true",
        help="include read-only, content-free prediction/KV-hook/RePrompt/W2 bundle status",
    )
    p.add_argument(
        "--cpu-playground-url", metavar="URL", default=None,
        help="opt in to probing an explicit loopback-only http:// URL for zero-GPU CPU playground readiness",
    )
    p.add_argument(
        "--probe-si-capabilities", action="store_true",
        help="opt in to active Sonder Inference capability probing (never runs by default)",
    )
    p.add_argument(
        "--alert", action="store_true",
        help="notify on failed checks and watched scheduled jobs that missed "
             "their window ([health_alerts]); writes the rate-limit state file",
    )
    repair_group = p.add_mutually_exclusive_group()
    repair_group.add_argument(
        "--recovery", action="store_true",
        help="show a read-only preview of durable records awaiting recovery",
    )
    repair_group.add_argument(
        "--apply-repair", metavar="REPAIR_ID", default=None,
        help="apply one allowlisted owner-bound local durable repair",
    )
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("status", help="local build/config/schema status")
    common(p)
    p.add_argument(
        "--next",
        action="store_true",
        help="include read-only redacted actionable-next summary (never mutates epochs or mailbox)",
    )
    p.add_argument(
        "--acceleration",
        action="store_true",
        help="include read-only, content-free prewarm/CCD/iGPU/prepacker/SI/NPU acceleration status",
    )
    p.add_argument(
        "--prediction",
        action="store_true",
        help="include read-only, content-free prediction/KV-hook/RePrompt/W2 bundle status",
    )
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "next-prompt",
        help="predict ranked read-only follow-up prompts (never executes or mutates)",
    )
    common(p)
    p.add_argument("--prompt", default="", help="last user prompt text (redacted before scoring)")
    p.add_argument("--last-tool", default="", help="last tool or command name")
    p.add_argument(
        "--outcome", choices=("ok", "error"), default="ok",
        help="outcome of the previous turn (default: ok)",
    )
    p.add_argument(
        "--top-k", type=int, default=3,
        help="number of predictions to return (1..5, default: 3)",
    )
    p.set_defaults(func=cmd_next_prompt)

    p = sub.add_parser("diagnostics", help="redacted diagnostic bundle")
    common(p, ollama_flag=True)
    p.set_defaults(func=cmd_diagnostics)

    p = sub.add_parser("config", help="show effective redacted configuration")
    common(p)
    p.set_defaults(func=cmd_config)

    add_playbooks_parser(sub)

    p = sub.add_parser("migrate", help="apply pending schema migrations")
    common(p)
    p.add_argument("--store", choices=STORE_NAMES)
    migrate_mode = p.add_mutually_exclusive_group()
    migrate_mode.add_argument(
        "--adopt-epoch2", action="store_true",
        help="run the explicit crash-safe SPEC-5 epoch-2 bridge adoption",
    )
    migrate_mode.add_argument(
        "--rehearse", action="store_true",
        help="rehearse epoch-2 bridge migration on disposable copies without modifying source",
    )
    p.add_argument(
        "--home", default=None,
        help="quiescent snapshot directory for --rehearse (defaults to configured state home)",
    )
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("backup", help="backup management")
    backup_sub = p.add_subparsers(dest="backup_command", required=True)
    for name in ("create", "list", "latest", "prune"):
        bp = backup_sub.add_parser(
            name,
            help=(
                "print the path of the newest backup with a valid "
                "created_at_utc (exit 1 when there is none)"
                if name == "latest" else None
            ),
        )
        common(bp)
        bp.add_argument("--target", help="backup repository directory")
        if name == "list":
            bp.add_argument(
                "--history", action="store_true",
                help="show read-only backup run history from operations.db",
            )
            bp.add_argument(
                "--limit", type=int, default=5,
                help="maximum history rows to return (1..50, default: 5)",
            )
        if name == "prune":
            bp.add_argument(
                "--keep", type=int, default=None,
                help="simple keep-N; omit for tiered daily/weekly/monthly",
            )
    bp = backup_sub.add_parser("verify")
    bp.add_argument("path")
    bp.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="restore management")
    restore_sub = p.add_subparsers(dest="restore_command", required=True)
    rp = restore_sub.add_parser("verify")
    rp.add_argument("path")
    rp.add_argument("--json", action="store_true")
    rp = restore_sub.add_parser("smoke")
    rp.add_argument("path")
    rp.add_argument("--json", action="store_true")
    rp = restore_sub.add_parser("apply")
    rp.add_argument("path")
    rp.add_argument("destination")
    rp.add_argument("--confirm", help="pass 'restore' to confirm")
    rp.add_argument("--json", action="store_true")
    rp = restore_sub.add_parser(
        "rehearse",
        help="offline restore + failed-upgrade rollback drill in a disposable tree",
    )
    rp.add_argument("path", help="verified backup directory")
    rp.add_argument(
        "--workspace",
        help="existing directory that fences the disposable tree "
             "(default: a fresh temporary directory, removed afterwards)",
    )
    rp.add_argument(
        "--source-revision",
        help="revision the backup must record (default: the backup's own)",
    )
    rp.add_argument(
        "--target-revision",
        help="label for the scripted candidate upgrade "
             "(default: '<source>+rehearsal')",
    )
    rp.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("smoke", help="minimal end-to-end check")
    common(p, ollama_flag=True)
    p.set_defaults(func=cmd_smoke)

    p = sub.add_parser(
        "control-state-rehearsal",
        help="collect disposable external control-state evidence without promotion",
    )
    p.add_argument("--config", required=True, help="path to rehearsal-only sonder.toml")
    p.add_argument("--secrets", help="path to the rehearsal secrets env file")
    p.add_argument("--json", action="store_true", help="emit a redacted JSON report")
    p.add_argument("--event-id", required=True)
    p.add_argument("--resource-kind", required=True, choices=("job",))
    p.add_argument("--resource-id", required=True)
    p.add_argument("--owner-epoch", required=True, type=int)
    p.add_argument("--sequence", required=True, type=int)
    p.add_argument("--payload-digest", required=True)
    p.add_argument(
        "--confirm-fence",
        help="pass exactly external-fence before requesting one external receipt",
    )
    p.add_argument("--new-owner-id", help="must be the configured rehearsal peer")
    p.set_defaults(func=cmd_control_state_rehearsal)

    p = sub.add_parser("serve", help="run the HTTP adapter")
    common(p, ollama_flag=True)
    p.add_argument("port", nargs="?", type=int)
    p.add_argument("--skip-preflight", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("repl", help="run the interactive REPL")
    common(
        p,
        json_help=(
            "emit stdout as sonder.repl-output.v1 JSON Lines without terminal chrome"
        ),
    )
    p.set_defaults(func=cmd_repl)

    p = sub.add_parser("mcp", help="run the MCP adapter")
    common(p)
    p.add_argument(
        "--native", action="store_true",
        help="use the application-owned bounded MCP transport",
    )
    p.add_argument(
        "--progressive-tools", action="store_true",
        help="with --native, expose tool search and load selected schemas on demand",
    )
    p.add_argument(
        "--inspect-external", action="store_true",
        help="opt-in read-only inspection of approved external MCP safe_manifest() entries",
    )
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("drain", help="request graceful drain")
    common(p)
    p.set_defaults(func=cmd_drain)

    p = sub.add_parser("update", help="signed engine updates (SPEC-4)")
    update_sub = p.add_subparsers(dest="update_command", required=True)
    up = update_sub.add_parser("status")
    up.add_argument("--json", action="store_true")
    up = update_sub.add_parser("build", help="build a release bundle")
    up.add_argument("source")
    up.add_argument("output")
    up.add_argument("--bundle-version", default=None)
    up.add_argument("--channel", default="stable")
    up.add_argument("--json", action="store_true")
    up = update_sub.add_parser("import", help="import an offline bundle")
    up.add_argument("path")
    up.add_argument("--channel", default="stable")
    up.add_argument("--allow-unverified", action="store_true",
                    help="accept a bundle without TUF metadata (requires "
                         "SONDER_UPDATE_ALLOW_UNSIGNED=1; never production)")
    up.add_argument("--idempotency-key", default=None)
    up.add_argument("--json", action="store_true")
    up = update_sub.add_parser("install", help="install an imported update")
    up.add_argument("update_id")
    up.add_argument("--confirm", help="confirmation nonce from update status")
    up.add_argument("--allow-unverified", action="store_true")
    up.add_argument("--skip-backup", action="store_true",
                    help="skip the pre-install backup (testing only)")
    up.add_argument("--json", action="store_true")
    up = update_sub.add_parser("rollback", help="roll back to the previous release")
    up.add_argument("--confirm", help="last 8 chars of the previous release id")
    up.add_argument("--json", action="store_true")
    up = update_sub.add_parser("cancel")
    up.add_argument("update_id")
    up.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser(
        "rotate-key", help="rotate SONDER_API_KEY with an overlap window"
    )
    common(p)
    p.add_argument(
        "--overlap-seconds", type=int, default=24 * 3600,
        help="how long the previous key stays valid (default 24h)",
    )
    p.set_defaults(func=cmd_rotate_key)

    p = sub.add_parser(
        "eval-history",
        help="inspect or explicitly record precomputed evaluation evidence",
    )
    history_sub = p.add_subparsers(
        dest="eval_history_command", required=True,
    )
    hp = history_sub.add_parser("status", help="read identity-separated trends")
    hp.add_argument("--history", help="history JSONL path")
    hp.add_argument("--model", default="")
    hp.add_argument("--model-digest", default="")
    hp.add_argument("--suite", default="")
    hp.add_argument("--suite-version", default="")
    hp.add_argument("--suite-digest", default="")
    hp.add_argument("--tolerance", type=float, default=0.0)
    hp.add_argument("--json", action="store_true")
    hp.set_defaults(func=cmd_eval_history)
    rp = history_sub.add_parser("replay-retained", help="replay a retained minimized failure by digest")
    rp.add_argument("--digest", required=True, help="retained minimized failure SHA-256 digest")
    rp.add_argument(
        "--candidate-outputs",
        default=None,
        help="path to JSON list of precomputed candidate step outputs (<= 1 MiB; never runs a model)",
    )
    rp.add_argument(
        "--allowed-root",
        default=None,
        help="directory confining --candidate-outputs (defaults to current working directory)",
    )
    rp.add_argument("--evaluator-version", default="1", help="evaluator version identifier")
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(func=cmd_eval_history)
    hp = history_sub.add_parser(
        "record", help="append one precomputed aggregate result (never runs a model)"
    )
    hp.add_argument("--history", help="history JSONL path")
    hp.add_argument("--model", required=True)
    hp.add_argument("--model-digest", required=True)
    hp.add_argument("--suite", required=True)
    hp.add_argument("--suite-version", required=True)
    hp.add_argument("--suite-digest", required=True)
    hp.add_argument("--passed", type=int, required=True)
    hp.add_argument("--total", type=int, required=True)
    hp.add_argument("--recorded-at", type=float, default=None)
    hp.add_argument("--source", default="manual")
    hp.add_argument("--json", action="store_true")
    hp.set_defaults(func=cmd_eval_history)

    p = sub.add_parser(
        "retrieval-eval",
        help="score a local labeled memory retrieval JSON dataset offline (read-only)",
    )
    p.add_argument("json_path", help="path to labeled retrieval evaluation JSON (<= 8 MiB)")
    p.add_argument("--k", type=int, default=None, help="optional top-k cutoff (1..1000)")
    p.add_argument("--json", action="store_true", help="emit JSON metrics")
    p.set_defaults(func=cmd_retrieval_eval)

    p = sub.add_parser("artifact-mobility", help="explicit local fixed-peer artifact copy")
    p.error = lambda message: parser.exit(2, "artifact-mobility: INVALID_REQUEST\n")
    _add_mobility_arguments(p)

    providers_p = sub.add_parser("providers", help="provider diagnostics")
    providers_sub = providers_p.add_subparsers(dest="providers_command", required=True)
    ps = providers_sub.add_parser("status", help="show sanitized batch coalescing status")
    ps.add_argument(
        "--refresh-inventory", action="store_true",
        help="opt in to refreshing Ollama worker pool model inventory over admitted HTTP",
    )
    common(ps)
    ps.set_defaults(func=cmd_providers)

    gateway_p = sub.add_parser("gateway", help="gateway diagnostics")
    gateway_sub = gateway_p.add_subparsers(dest="gateway_command", required=True)
    gd = gateway_sub.add_parser("diagnostics", help="show sanitized batch coalescing diagnostics")
    common(gd)
    gd.set_defaults(func=cmd_gateway)

    from sonder_runtime.bootstrap.openrouter_cli import add_parser as add_openrouter_parser

    add_openrouter_parser(sub)
    from sonder_runtime.bootstrap.anthropic_cli import add_parser as add_anthropic_parser

    add_anthropic_parser(sub)
    from sonder_runtime.bootstrap.editor_stdio_cli import add_parser as add_editor_stdio_parser

    add_editor_stdio_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if _contains_rehearsal_literal(raw_argv):
        # argparse includes caller-provided values in its errors.  This one
        # command admits provider credentials and an explicitly bounded
        # disposable scope, so keep any parse failure containing its literal
        # content-free. A malformed leading option cannot safely distinguish
        # its value from a command token. Normal argv without this literal
        # retains ordinary argparse behavior. Nonzero parser exits are handled;
        # --help and --version retain their normal successful SystemExit behavior.
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                args = build_parser().parse_args(raw_argv)
            except SystemExit as exc:
                if exc.code == 2:
                    _emit(
                        _rehearsal_report("rejected", reason="invalid_arguments"),
                        as_json="--json" in raw_argv,
                    )
                    return 2
                raise
    else:
        args = build_parser().parse_args(raw_argv)
    try:
        if getattr(args, "command", "") == "playbooks":
            config = _load_config(args)
            _configure_typed_home(config)
            from sonder_runtime.bootstrap.playbooks import get_store, note_context
            from sonder_runtime.adapters.playbook_review import approve_pending, reconcile
            from sonder_runtime.bootstrap import playbook_context as bootstrap_playbook_context
            runtime_config = config
            def cli_playbook_store(*, config=None, home=None):
                return get_store(config=config or runtime_config, home=home)
            configure_playbook_surface(
                cli_playbook_store, note_context, approve_pending,
                bootstrap_playbook_context.reload_index, reconcile,
            )
        return args.func(args)
    except sonder_config.ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
