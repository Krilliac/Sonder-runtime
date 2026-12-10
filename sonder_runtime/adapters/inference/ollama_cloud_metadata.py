"""Metadata-only Sonder Inference client for Ollama Cloud models via ``/v1/models``.

Local Ollama ``/api/tags``, ``/api/show`` and ``/api/pull`` stub pulls are
retired; Ollama Cloud models are served directly by Sonder Inference's
``ollama_cloud`` backend (RET-02). Nothing this client sends is a prompt.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import sonder_runtime.adapters.inference.ollama_endpoint as ollama_endpoint
from sonder_runtime.domain.cloud_model_refresh import (
    MAX_CAPABILITIES,
    MAX_TEXT_CHARS,
    ProbeResult,
    ProbeStatus,
    is_cloud_stub_name,
    is_pulled_cloud_row,
    parse_retirement,
    valid_model_name,
)

MAX_BODY = 1024 * 1024
MAX_ERROR_BODY = 64 * 1024
MAX_TAG_ROWS = 4096

Opener = Callable[..., Any]


class OllamaTransportError(RuntimeError):
    """Sonder Inference could not be reached or answered unusably; ``reason`` is a bounded code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OllamaPullFailed(RuntimeError):
    """Cloud stub pull failed or is retired; ``reason`` is a bounded code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _decode_json(raw: bytes) -> object:
    return json.loads(raw.decode("utf-8"))


def _short_meta_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:MAX_TEXT_CHARS] if text else None


def _normalize_capabilities(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        text = _short_meta_text(item)
        if text is not None and text not in out:
            out.append(text)
        if len(out) >= MAX_CAPABILITIES:
            break
    return tuple(out)


def _merge_capabilities(*groups: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for group in groups:
        for cap in group:
            if cap not in out:
                out.append(cap)
            if len(out) >= MAX_CAPABILITIES:
                return tuple(out)
    return tuple(out)


def _extract_backend_caps(backends_raw: object) -> dict[str, tuple[str, ...]]:
    backend_caps: dict[str, tuple[str, ...]] = {}
    if not isinstance(backends_raw, list):
        return backend_caps
    for entry in backends_raw:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            name = entry["name"].strip().lower()
            if name:
                caps = _normalize_capabilities(entry.get("capabilities"))
                if caps:
                    backend_caps[name] = caps
    return backend_caps


def _find_health_model_row(
    health_doc: dict[str, Any] | None, model: str,
) -> dict[str, Any] | None:
    if not isinstance(health_doc, dict):
        return None
    rows = health_doc.get("models")
    if not isinstance(rows, list):
        return None
    for row in rows[:MAX_TAG_ROWS]:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or row.get("name") or row.get("model") or "")
        if row_id == model:
            return row
    return None


def _error_probe(model: str, raw_error: object) -> ProbeResult | None:
    if not isinstance(raw_error, str) or not raw_error.strip():
        return None
    retired = parse_retirement(raw_error)
    if retired is not None:
        return ProbeResult(model, ProbeStatus.RETIRED, retired, detail="retired")
    return ProbeResult(model, ProbeStatus.ERROR, detail="upstream_error")


_HEALTH_CACHE_TTL_SECONDS = 5.0


class OllamaCloudMetadata:
    """Bounded metadata requests to Sonder Inference ``/v1/models`` and ``/v1/sonder/health``."""

    def __init__(
        self,
        origin: str,
        *,
        opener: Opener = ollama_endpoint.open_url,
        show_timeout: float = 10.0,
        tags_timeout: float = 5.0,
        pull_timeout: float = 300.0,
    ) -> None:
        self._origin = str(origin or "").rstrip("/")
        self._opener = opener
        self._show_timeout = show_timeout
        self._tags_timeout = tags_timeout
        self._pull_timeout = pull_timeout
        self._health_cache: tuple[float, dict[str, Any] | None] | None = None

    def _request(self, path: str, body: dict[str, Any] | None) -> urllib.request.Request:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import si_auth_headers

        data = None if body is None else json.dumps(body).encode("utf-8")
        headers: dict[str, str] = {} if body is None else {"Content-Type": "application/json"}
        headers.update(si_auth_headers(self._origin))
        return urllib.request.Request(
            self._origin + path, data=data, headers=headers,
            method="GET" if body is None else "POST",
        )

    def _open(self, request: urllib.request.Request, timeout: float) -> tuple[int, object]:
        """``(status, json)`` for a 2xx answer; HTTPError propagates to the caller."""
        try:
            with self._opener(request, timeout=timeout, allow_remote=None) as response:
                raw = response.read(MAX_BODY + 1)
                status = int(getattr(response, "status", None) or response.getcode() or 200)
        except urllib.error.HTTPError:
            raise
        except ValueError as exc:
            raise OllamaTransportError("inference_policy_refused") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise OllamaTransportError("inference_unreachable") from exc
        if len(raw) > MAX_BODY:
            raise OllamaTransportError("inference_body_too_large")
        try:
            return status, _decode_json(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise OllamaTransportError("inference_malformed_body") from exc

    def _models_envelope(self, timeout: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        try:
            _status, payload = self._open(self._request("/v1/models", None), timeout)
        except urllib.error.HTTPError as exc:
            raise OllamaTransportError("inference_models_http_%d" % exc.code) from exc
        rows = (payload.get("data") if isinstance(payload, dict) else None)
        if not isinstance(rows, list):
            raise OllamaTransportError("inference_malformed_body")
        outer_sonder = payload.get("sonder") if isinstance(payload, dict) else None
        meta = outer_sonder if isinstance(outer_sonder, dict) else {}
        return [row for row in rows[:MAX_TAG_ROWS] if isinstance(row, dict)], meta

    def tags(self) -> tuple[dict[str, Any], ...]:
        """Cloud models advertised by Sonder Inference ``/v1/models``."""
        stubs: list[dict[str, Any]] = []
        rows, _outer = self._models_envelope(self._tags_timeout)
        for row in rows:
            raw_sonder = row.get("sonder")
            sonder_meta: dict[str, Any] = raw_sonder if isinstance(raw_sonder, dict) else {}
            if row.get("error") or sonder_meta.get("error"):
                continue
            if is_pulled_cloud_row(row):
                name = str(row.get("id") or row.get("name") or row.get("model") or "")
                backend = str(sonder_meta.get("backend") or "").strip().lower()
                remote = bool(backend == "ollama_cloud" or row.get("remote_host"))
                stubs.append({"name": name, "remote_host": remote})
        return tuple(stubs)

    def _health_envelope(self, timeout: float) -> dict[str, Any] | None:
        """Best-effort cached read of ``/v1/sonder/health`` for real SI backend capabilities."""
        now = time.monotonic()
        cached = self._health_cache
        if cached is not None and (now - cached[0]) < _HEALTH_CACHE_TTL_SECONDS:
            return cached[1]
        doc: dict[str, Any] | None = None
        try:
            _status, payload = self._open(self._request("/v1/sonder/health", None), timeout)
            if isinstance(payload, dict):
                doc = payload
        except (urllib.error.HTTPError, OllamaTransportError):
            doc = None
        self._health_cache = (now, doc)
        return doc

    def show(self, model: str) -> ProbeResult:
        """Check whether ``model`` is currently served by Sonder Inference ``/v1/models``."""
        if not valid_model_name(model):
            return ProbeResult(str(model)[:120], ProbeStatus.ERROR, detail="invalid_name")
        rows, outer_sonder = self._models_envelope(self._show_timeout)
        has_outer_backends = isinstance(outer_sonder.get("backends"), list)
        backend_caps = _extract_backend_caps(outer_sonder.get("backends"))
        health_doc: dict[str, Any] | None = None
        health_fetched = False

        def load_health() -> dict[str, Any] | None:
            nonlocal health_doc, health_fetched
            if not health_fetched:
                health_fetched = True
                health_doc = self._health_envelope(self._show_timeout)
            return health_doc

        for row in rows:
            row_id = str(row.get("id") or row.get("name") or row.get("model") or "")
            if row_id == model:
                raw_sonder = row.get("sonder")
                sonder_meta: dict[str, Any] = raw_sonder if isinstance(raw_sonder, dict) else {}
                err_probe = _error_probe(model, row.get("error") or sonder_meta.get("error"))
                if err_probe is not None:
                    return err_probe
                from sonder_runtime.adapters.inference.model_context_probe import (
                    extract_si_context_length,
                )
                ctx_int = extract_si_context_length(sonder_meta)
                backend = str(sonder_meta.get("backend") or "").strip().lower()
                row_caps = _normalize_capabilities(sonder_meta.get("capabilities"))
                health_row_caps: tuple[str, ...] = ()
                if not has_outer_backends:
                    hdoc = load_health()
                    health_row = _find_health_model_row(hdoc, model)
                    if health_row is not None:
                        health_err = _error_probe(model, health_row.get("error"))
                        if health_err is not None:
                            return health_err
                        health_row_caps = _normalize_capabilities(health_row.get("capabilities"))
                    if backend and backend not in backend_caps and hdoc is not None:
                        backend_caps.update(_extract_backend_caps(hdoc.get("backends")))
                caps = _merge_capabilities(backend_caps.get(backend, ()), row_caps, health_row_caps)
                raw_profile = sonder_meta.get("profile")
                profile_meta = raw_profile if isinstance(raw_profile, dict) else {}
                parameters = _short_meta_text(profile_meta.get("parameter_size"))
                family = _short_meta_text(profile_meta.get("family"))
                return ProbeResult(
                    model, ProbeStatus.LIVE, None,
                    parameters, ctx_int, caps,
                    family,
                    "ok",
                )
        if not has_outer_backends:
            health_row = _find_health_model_row(load_health(), model)
            if health_row is not None:
                health_err = _error_probe(model, health_row.get("error"))
                if health_err is not None:
                    return health_err
        return ProbeResult(model, ProbeStatus.NOT_FOUND, detail="not_found")

    def pull_stub(self, model: str) -> None:
        """Local Ollama ``:cloud`` stub pulls are retired; configure models in SI ``ollama_cloud``."""
        if not isinstance(model, str) or not is_cloud_stub_name(model):
            raise ValueError("not a cloud stub model name: %r" % (model,))
        raise OllamaPullFailed("cloud_stub_pull_retired_configure_in_si_ollama_cloud")


__all__ = [
    "MAX_BODY",
    "OllamaCloudMetadata",
    "OllamaPullFailed",
    "OllamaTransportError",
]
