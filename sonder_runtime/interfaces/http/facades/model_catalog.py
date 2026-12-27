"""Routing metadata for GET /v1/models rows (the additive ``sonder`` field).

GET /v1/sonder/ecosystem is administrator-only, so a non-administrator
client could not tell which provider serves a route.  Each OpenAI-shaped row
therefore carries::

    "sonder": {"kind": "route", "provider": "sonder_inference", "served_model": "qwen3:14b"}
    "sonder": {"kind": "model", "provider": "ollama"}

Only a provider id and a model id are exposed -- never an endpoint URL,
credential or health detail, which stay behind the admin route.

A route is resolved exactly as a chat turn resolves it: ``serve_target`` maps
the id to its rung label (``sonder`` follows the chat policy tier), and
``bridge_provider`` names the non-Ollama provider bound to that rung (None
for Ollama and hosted/cloud rungs).  A bridged rung's model comes from the
gateway's configuration-only ``served_tier_models()``; an Ollama rung's model
is the target itself.  Exact catalog models always run on Ollama.  Anything
that cannot be resolved reads as null rather than a guess, and nothing here
raises: this is display metadata on a listing route.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

ROUTE_FIELD = "sonder"
OLLAMA = "ollama"
SONDER_INFERENCE = "sonder_inference"
_MAX_CONTEXT_LENGTH = 16_777_216
_UNRESOLVED_LABELS = (None, "cloud-disabled")
_KNOWN_TOOL_POSTURE_MODES = frozenset({
    "backend_native",
    "server_prompt_injected",
    "native",
    "prompt_injected",
    "disabled",
    "none",
    "unsupported",
})


_POSTURE_BOOL_FIELDS = (
    "structured_grammar",
    "native_tools",
    "backend_native_tools",
    "server_prompt_injected_tools",
)


def _normalize_tool_calling_posture(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, object] = {}
    raw_mode = raw.get("mode")
    if type(raw_mode) is str:
        cleaned = raw_mode.strip().lower().replace(" ", "_")
        if cleaned in _KNOWN_TOOL_POSTURE_MODES:
            out["mode"] = cleaned
    for field in _POSTURE_BOOL_FIELDS:
        raw_flag = raw.get(field)
        if type(raw_flag) is bool:
            out[field] = raw_flag
    return out or None


def _positive_context_length(sonder_ext: Mapping[str, Any]) -> int | None:
    """Return a bounded positive integer context length, rejecting booleans."""
    candidates: list[object] = [
        sonder_ext.get("context_length"),
        sonder_ext.get("fitted_ctx"),
        sonder_ext.get("configured_ctx"),
    ]
    runtime_obj = sonder_ext.get("runtime")
    if isinstance(runtime_obj, Mapping):
        context_obj = runtime_obj.get("context")
        if isinstance(context_obj, Mapping):
            candidates.append(context_obj.get("fitted_ctx"))
            candidates.append(context_obj.get("configured_ctx"))
    for value in candidates:
        if type(value) is int and 0 < value <= _MAX_CONTEXT_LENGTH:
            return value
    return None


def _bounded_ctx_int(value: object) -> int | None:
    if type(value) is int and 0 < value <= _MAX_CONTEXT_LENGTH:
        return value
    return None


def _advertises_tool_calling(sonder_ext: Mapping[str, Any]) -> bool:
    if (
        sonder_ext.get("tool_calling") is True
        or sonder_ext.get("prompt_injected_tools_ready") is True
        or sonder_ext.get("server_prompt_injected_tools") is True
    ):
        return True
    posture = sonder_ext.get("tool_calling_posture")
    return isinstance(posture, Mapping) and (
        posture.get("native_tools") is True
        or posture.get("server_prompt_injected_tools") is True
    )


def _model_origin(
    identifier: str,
    catalog_records: Mapping[str, Mapping[str, Any]] | None,
    default_model_provider: str | None,
) -> dict[str, Any]:
    """Classify a non-route model row without ever raising or leaking URLs/paths."""
    try:
        rec = (
            catalog_records.get(identifier.casefold())
            if isinstance(catalog_records, Mapping)
            else None
        )
        owned_by = (
            str(rec.get("owned_by") or "").strip().lower()
            if isinstance(rec, Mapping)
            else ""
        )
        raw_sonder = rec.get("sonder") if isinstance(rec, Mapping) else None
        sonder_ext = raw_sonder if isinstance(raw_sonder, Mapping) else None
        is_si = (
            owned_by in ("sonder-inference", "sonder_inference")
            or (
                sonder_ext is not None
                and (
                    isinstance(sonder_ext.get("backend"), str)
                    or isinstance(sonder_ext.get("resident"), bool)
                )
            )
            or (
                (rec is None or owned_by in ("", "local"))
                and default_model_provider == SONDER_INFERENCE
                and not identifier.lower().endswith("-cloud")
            )
        )
        if not is_si:
            return {"kind": "model", "provider": OLLAMA}
        entry: dict[str, Any] = {"kind": "model", "provider": SONDER_INFERENCE}
        if sonder_ext is not None:
            resident = sonder_ext.get("resident")
            if isinstance(resident, bool):
                entry["resident"] = resident
            ctx_val = _positive_context_length(sonder_ext)
            if ctx_val is not None:
                entry["context_length"] = ctx_val
            configured_ctx = _bounded_ctx_int(sonder_ext.get("configured_ctx"))
            if configured_ctx is not None:
                entry["configured_ctx"] = configured_ctx
            fitted_ctx = _bounded_ctx_int(sonder_ext.get("fitted_ctx"))
            if fitted_ctx is not None:
                entry["fitted_ctx"] = fitted_ctx
            if _advertises_tool_calling(sonder_ext):
                entry["tool_calling"] = True
            for flag_name in ("prompt_injected_tools_ready", "server_prompt_injected_tools"):
                raw_flag = sonder_ext.get(flag_name)
                if type(raw_flag) is bool:
                    entry[flag_name] = raw_flag
            posture_summary = _normalize_tool_calling_posture(
                sonder_ext.get("tool_calling_posture")
            )
            if posture_summary is not None:
                entry["tool_calling_posture"] = posture_summary
        return entry
    except Exception:  # noqa: BLE001 - display metadata never fails the listing
        return {"kind": "model", "provider": OLLAMA}


def _served_tier_models(gateway: object) -> Mapping[str, Mapping[str, str]]:
    reporter = getattr(gateway, "served_tier_models", None)
    if not callable(reporter):
        return {}
    try:
        reported = reporter()
    except Exception:  # noqa: BLE001 - display metadata never fails the listing
        return {}
    return reported if isinstance(reported, Mapping) else {}


def _unknown_route() -> dict[str, Any]:
    return {"kind": "route", "provider": None, "served_model": None}


def _route_origin(route_id: str, serve_target: Callable, bridge_provider: Callable,
                  served: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    try:
        model, cloud, _augment, label = serve_target(route_id, None)
        if label in _UNRESOLVED_LABELS:
            return _unknown_route()
        provider = bridge_provider(label, cloud)
    except Exception:  # noqa: BLE001 - an unreadable policy or binding is unknown
        return _unknown_route()
    if provider is None:
        return {"kind": "route", "provider": OLLAMA,
                "served_model": model if isinstance(model, str) and model else None}
    tiers = served.get(str(provider))
    tier_model = tiers.get(str(label)) if isinstance(tiers, Mapping) else None
    return {"kind": "route", "provider": str(provider),
            "served_model": tier_model if isinstance(tier_model, str) and tier_model else None}


def annotate_model_rows(rows: list[dict[str, Any]], route_ids: Iterable[str], *,
                        serve_target: Callable[..., Any], bridge_provider: Callable[..., Any],
                        gateway: object,
                        catalog_records: Mapping[str, Mapping[str, Any]] | None = None,
                        default_model_provider: str | None = None) -> list[dict[str, Any]]:
    """Add ``ROUTE_FIELD`` to every row in place and return ``rows``."""
    routes = {str(route).casefold() for route in route_ids}
    served = _served_tier_models(gateway) if routes else {}
    for row in rows:
        identifier = str(row.get("id") or "")
        if identifier.casefold() in routes:
            row[ROUTE_FIELD] = _route_origin(identifier, serve_target, bridge_provider, served)
        else:
            row[ROUTE_FIELD] = _model_origin(
                identifier, catalog_records, default_model_provider
            )
    return rows


__all__ = ["ROUTE_FIELD", "SONDER_INFERENCE", "annotate_model_rows"]
