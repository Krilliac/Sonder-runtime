"""Local Ollama embeddings + vector helpers. Stdlib only. Soft-fails to None."""
import array
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import stat
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import sonder_runtime.adapters.embedding_cache as embed_cache
from sonder_runtime.adapters.inference import gpu_admission, ollama_endpoint
from sonder_runtime.adapters.inference.si_text_capture import no_capture_headers

# A dedicated embedding endpoint lets the embedder live on another inference host
# (for example a LAN node) while chat stays on the local primary. Without it,
# every embedding goes to the primary. The origin passes the same policy as
# [inference].url (remote needs https and SONDER_ALLOW_REMOTE_INFERENCE=1).
# The SI bearer key is attached ONLY when targeting the configured SI origin,
# never when targeting a separate SONDER_EMBED_BASE_URL host.
EMBED_BASE_ENV = "SONDER_EMBED_BASE_URL"
# "none" (default): while the dedicated endpoint is down, embed() returns None
# and callers take their existing lexical fallback. "local": retry once on the
# loopback primary with num_gpu=0 (the model must be installed there too).
EMBED_FALLBACK_ENV = "SONDER_EMBED_FALLBACK"
EMBED_COOLDOWN_ENV = "SONDER_EMBED_COOLDOWN_SECONDS"
_DEFAULT_COOLDOWN_SECONDS = 30.0
_FALLBACK_MODES = {"none", "local"}
# Caddy/nginx answer 502-504 when the Ollama behind them is down: that is an
# unreachable embedder, unlike a 4xx (for example a model that is not installed).
_UNAVAILABLE_HTTP_CODES = frozenset({502, 503, 504})
_circuit_lock = threading.Lock()
_circuit = {"open_until": 0.0, "failures": 0}
_IDENTITY_NEG_CACHE_TTL_SECONDS = 30.0
_IDENTITY_NEG_CACHE_MAX_ENTRIES = 64
_identity_neg_cache_lock = threading.Lock()
_identity_neg_cache: OrderedDict[tuple[str, str], float] = OrderedDict()
_identity_neg_cache_transport: object = None


def dedicated_origin() -> str | None:
    """The normalized SONDER_EMBED_BASE_URL origin, or None when unset."""
    raw = os.environ.get(EMBED_BASE_ENV, "").strip()
    return ollama_endpoint.normalize(raw) if raw else None


def _primary_origin(url: str | None = None) -> str:
    if url is not None:
        return ollama_endpoint.normalize(url)
    si_url = os.environ.get("SONDER_INFERENCE_BASE_URL", "").strip()
    if si_url:
        return ollama_endpoint.normalize(si_url)
    return ollama_endpoint.normalize()


def fallback_mode() -> str:
    """Validated SONDER_EMBED_FALLBACK value; unknown values fail closed to none."""
    value = os.environ.get(EMBED_FALLBACK_ENV, "").strip().lower() or "none"
    return value if value in _FALLBACK_MODES else "none"


def embedding_route(primary: str | None = None) -> dict:
    """Where default embeddings go: ``origin``, ``dedicated``, ``fallback``.

    ``fallback`` is the loopback primary only when a dedicated endpoint is set,
    SONDER_EMBED_FALLBACK=local, and the primary really is loopback (a fallback
    never sends embeddings to a second remote host).
    """
    dedicated = dedicated_origin()
    primary_origin = _primary_origin(primary)
    fallback = None
    if (
        dedicated
        and fallback_mode() == "local"
        and primary_origin != dedicated
        and ollama_endpoint.is_loopback(primary_origin)
    ):
        fallback = primary_origin
    return {
        "origin": dedicated or primary_origin,
        "dedicated": bool(dedicated),
        "fallback": fallback,
        "model": canonical_model_name(EMBED_MODEL),
    }


def _cooldown_seconds() -> float:
    try:
        value = float(os.environ.get(EMBED_COOLDOWN_ENV, "") or _DEFAULT_COOLDOWN_SECONDS)
    except ValueError:
        return _DEFAULT_COOLDOWN_SECONDS
    return min(max(value, 0.0), 3600.0)


def _circuit_open() -> bool:
    with _circuit_lock:
        return time.monotonic() < _circuit["open_until"]


def _trip_circuit() -> None:
    with _circuit_lock:
        _circuit["failures"] += 1
        _circuit["open_until"] = time.monotonic() + _cooldown_seconds()


def _close_circuit() -> None:
    with _circuit_lock:
        _circuit["failures"] = 0
        _circuit["open_until"] = 0.0


def circuit_status() -> dict:
    """Read-only view of the dedicated-endpoint circuit for status surfaces."""
    with _circuit_lock:
        remaining = max(0.0, _circuit["open_until"] - time.monotonic())
        return {"open": remaining > 0, "retry_in_seconds": round(remaining, 1),
                "consecutive_failures": _circuit["failures"]}


BASE = dedicated_origin() or _primary_origin()
OLLAMA_HOST = urllib.parse.urlparse(BASE).netloc


def configure_typed_endpoint(url: str | None) -> None:
    """Update the frozen BASE to match the typed Ollama endpoint.

    A SONDER_EMBED_BASE_URL override is embedding-specific and wins over the
    general Ollama endpoint.
    """
    global BASE, OLLAMA_HOST
    BASE = dedicated_origin() or _primary_origin(url)
    OLLAMA_HOST = urllib.parse.urlparse(BASE).netloc
# 0.0.0.0 is a bind-all address (used so `ollama serve` is reachable from a phone
# on the LAN), not connectable on Windows — dial loopback instead.
import sonder_runtime.adapters.model_lists as _model_lists
from sonder_runtime.adapters.model_list_consumers import startup_embedding_model

EMBED_MODEL = startup_embedding_model()

# nomic-embed-text (and the other local embedders) have a bounded context —
# 2048 tokens for nomic. Ollama does NOT truncate for us: an over-length prompt
# comes back as HTTP 500 "the input length exceeds the context length", which
# embed() then soft-fails to None. For memory recall that meant any long task
# (dense hex-dump / reverse-engineering prompts tokenize far past this at only
# ~5k chars) could never be embedded and was re-selected as "stale" on every
# backfill forever. Truncating the prompt to a conservative char budget keeps
# it under the token limit even for worst-case dense text (~2.7 chars/token
# here vs the ~4-5 of prose) and yields a usable vector from the task's opening
# — which carries its semantic gist — instead of nothing. Overridable for a
# larger-context embedder.
EMBED_MAX_CHARS = int(os.environ.get("SONDER_EMBED_MAX_CHARS", "4000"))


def canonical_model_name(model):
    value = str(model or "").strip().casefold()
    for prefix in ("registry.ollama.ai/library/", "library/"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    if value and ":" not in value:
        value += ":latest"
    return value


def wire_model_name(model):
    """Model id to put on the wire to Sonder Inference.

    SI serves a model under the exact id it was started with and does not strip
    Ollama's ``:latest`` tag, so the canonical identity (used for cache keys and
    comparisons) must not be sent as-is. The caller's spelling is kept (the
    configured embedder is stored casefolded, so substituting it would rewrite
    case) and one trailing ``:latest`` is dropped. Ollama treats ``name`` and
    ``name:latest`` alike, so this is safe there too.
    """
    value = str(model or "").strip()
    if value.casefold().endswith(":latest"):
        return value[: -len(":latest")]
    return value


EMBED_IDENTITY = canonical_model_name(EMBED_MODEL)
_REVISION_PREFIX = "si-model-sha256:"
_TAGS_RESPONSE_LIMIT = 1024 * 1024
_EMBED_RESPONSE_LIMIT = 16 * 1024 * 1024


def _read_bounded_response(response, limit: int) -> bytes:
    """Read up to ``limit`` bytes from an HTTP response; raise ValueError on overflow."""
    try:
        raw = response.read(limit + 1)
    except TypeError:
        # Test doubles such as FakeResponse.read(self) take no size arg.
        raw = response.read()
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("embedding response body is not bytes")
    data = bytes(raw)
    if len(data) > limit:
        raise ValueError("embedding response exceeds byte limit")
    return data


def _bounded_manifest_digest(path, limit=8 * 1024 * 1024):
    digest = hashlib.sha256()
    total = 0
    with Path(path).open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            return ""
        while total <= limit:
            chunk = stream.read(min(1024 * 1024, limit + 1 - total))
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return "" if total > limit else digest.hexdigest()


def local_manifest_revision(model=None, models_root=None):
    """Local Ollama manifest hashing is retired; SI /v1/sonder/identity owns digests."""
    return ""


def _extract_si_model_digest(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    identity = payload.get("backend_identity")
    candidates = []
    if isinstance(identity, dict):
        candidates.append(identity.get("model_digest"))
    candidates.append(payload.get("model_digest"))
    candidates.append(payload.get("digest"))
    for raw in candidates:
        digest = str(raw or "").strip().lower()
        if digest.startswith("sha256:"):
            digest = digest[7:]
        if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
            return digest
    return ""


def _si_auth_headers(target_origin: str) -> dict[str, str]:
    """Attach the SI bearer token only when ``target_origin`` equals the configured SI origin."""
    from sonder_runtime.adapters.inference.sonder_inference_gateway import si_auth_headers

    return si_auth_headers(target_origin)


def serving_model_revision(model=None, base=None, timeout=0.5, *, monotonic=None):
    """Read the digest advertised by Sonder Inference ``/v1/sonder/identity``."""
    with ollama_endpoint._default_embedding_operation() as allowed:
        if not allowed:
            return ""
        raw_model = str(model or EMBED_MODEL or "").strip()
        identity = canonical_model_name(raw_model)
        try:
            selected_base = ollama_endpoint.configured_origin(base or BASE)
        except ValueError:
            return ""
        global _identity_neg_cache_transport
        clock = monotonic if monotonic is not None else time.monotonic
        cache_key = (selected_base.rstrip("/"), identity or raw_model)
        now = clock()
        current_open_url = ollama_endpoint.open_url
        with _identity_neg_cache_lock:
            if _identity_neg_cache_transport is not current_open_url:
                _identity_neg_cache.clear()
                _identity_neg_cache_transport = current_open_url
            expires_at = _identity_neg_cache.get(cache_key)
            if expires_at is not None:
                if now < expires_at:
                    _identity_neg_cache.move_to_end(cache_key)
                    return ""
                _identity_neg_cache.pop(cache_key, None)
        queries = []
        for candidate in (wire_model_name(raw_model), raw_model, identity):
            if candidate and candidate not in queries:
                queries.append(candidate)
        saw_negative = False
        for query_model in queries:
            encoded = urllib.parse.quote(query_model, safe="")
            url = "%s/v1/sonder/identity?model=%s" % (selected_base.rstrip("/"), encoded)
            try:
                headers = {"Accept": "application/json", "X-Sonder-Local-Only": "1"}
                headers.update(_si_auth_headers(selected_base))
                req = urllib.request.Request(
                    url,
                    headers=headers,
                    method="GET",
                )
                with ollama_endpoint.open_url(req, timeout=timeout) as response:
                    raw = _read_bounded_response(response, _TAGS_RESPONSE_LIMIT)
                    payload = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                if "exceeds byte limit" in str(exc):
                    return ""
                continue
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code == 404:
                        saw_negative = True
                finally:
                    exc.close()
                continue
            except (OSError, TimeoutError, urllib.error.URLError):
                saw_negative = True
                continue
            except RecursionError:
                continue
            digest = _extract_si_model_digest(payload)
            if digest:
                with _identity_neg_cache_lock:
                    _identity_neg_cache.pop(cache_key, None)
                return _REVISION_PREFIX + digest
        if saw_negative:
            expires = clock() + _IDENTITY_NEG_CACHE_TTL_SECONDS
            with _identity_neg_cache_lock:
                if (
                    cache_key not in _identity_neg_cache
                    and len(_identity_neg_cache) >= _IDENTITY_NEG_CACHE_MAX_ENTRIES
                ):
                    expired_keys = [
                        key for key, exp in _identity_neg_cache.items() if now >= exp
                    ]
                    for key in expired_keys:
                        _identity_neg_cache.pop(key, None)
                while (
                    cache_key not in _identity_neg_cache
                    and len(_identity_neg_cache) >= _IDENTITY_NEG_CACHE_MAX_ENTRIES
                ):
                    _identity_neg_cache.popitem(last=False)
                _identity_neg_cache[cache_key] = expires
                _identity_neg_cache.move_to_end(cache_key)
        return ""


def current_revision(model=None, base=None, models_root=None):
    with ollama_endpoint._default_embedding_operation() as allowed:
        if not allowed:
            return ""
        configured = os.environ.get("SONDER_EMBED_REVISION", "").strip()
        if configured and not configured.startswith(_REVISION_PREFIX):
            return configured
        if models_root is not None:
            return local_manifest_revision(model=model, models_root=models_root) or configured
        selected_base = base or BASE
        served = serving_model_revision(model=model, base=selected_base)
        if served:
            return served
        if endpoint_is_loopback(selected_base):
            local = local_manifest_revision(model=model)
            if local:
                return local
        return configured


EMBED_REVISION = (
    os.environ.get("SONDER_EMBED_REVISION", "").strip()
    or local_manifest_revision()
)


def refresh_runtime_revision(models_root=None):
    """Refresh mutable Ollama tag provenance at request/embed boundaries."""
    with ollama_endpoint._default_embedding_operation() as allowed:
        if not allowed:
            return ""
        global EMBED_REVISION
        EMBED_REVISION = current_revision(models_root=models_root)
        return EMBED_REVISION


_KNOWN_DIMENSIONS = {
    "nomic-embed-text:latest": 768,
}


def expected_dimension(model=None):
    """Configured/known vector size for safe dry-run compatibility checks."""
    configured = os.environ.get("SONDER_EMBED_DIM", "").strip()
    if configured:
        try:
            dimension = int(configured)
        except ValueError:
            return None
        return dimension if dimension > 0 else None
    return _KNOWN_DIMENSIONS.get(canonical_model_name(model or EMBED_MODEL))


EXPECTED_DIMENSION = expected_dimension()
_EMBED_STATE = threading.local()


def configure_model(model):
    """Apply a validated local embedding model selected by runtime policy.

    The caller owns catalog/capability validation.  This deliberately changes
    only future vector production: stored vectors retain their model/revision
    metadata and are refreshed only through the existing explicit backfill.
    """
    value = canonical_model_name(model)
    if not value:
        raise ValueError("embedding model must be non-empty")
    global EMBED_MODEL, EMBED_IDENTITY, EMBED_REVISION, EXPECTED_DIMENSION
    EMBED_MODEL = value
    EMBED_IDENTITY = value
    EXPECTED_DIMENSION = expected_dimension(value)
    # Policy reloads must remain a cheap local configuration operation. The
    # normal embedding request refreshes serving provenance before use; here
    # use only a local manifest/env hint and never probe an endpoint.
    EMBED_REVISION = (
        os.environ.get("SONDER_EMBED_REVISION", "").strip()
        or local_manifest_revision(model=value)
    )
    return {
        "model": EMBED_IDENTITY,
        "revision": EMBED_REVISION,
        "expected_dimension": EXPECTED_DIMENSION,
    }


def provenance(vector=None):
    """Metadata stored beside vectors so model migrations are detectable.

    ``provider``/``accelerated``/``simulated`` describe how the bound vector
    was produced (``ollama``, ``npu:<provider>``, ``cpu-reference``, or
    ``cpu-sim``). CPU reference/simulator results are never labeled as NPU
    acceleration. A vector that is not the one bound to this thread keeps the
    legacy identity fields and an unknown provider — never a fabricated one.
    """
    bound_revision = getattr(_EMBED_STATE, "revision", None)
    bound_model = getattr(_EMBED_STATE, "model", None)
    bound_provider = getattr(_EMBED_STATE, "provider", "")
    bound_accelerated = bool(getattr(_EMBED_STATE, "accelerated", False))
    bound_simulated = bool(getattr(_EMBED_STATE, "simulated", False))
    if getattr(_EMBED_STATE, "vector", None) is not vector:
        bound_revision = EMBED_REVISION
        bound_model = EMBED_IDENTITY
        bound_provider = ""
        bound_accelerated = False
        bound_simulated = False
    return {
        "model": bound_model,
        "revision": bound_revision,
        "dimension": len(vector) if vector else None,
        "provider": bound_provider,
        "accelerated": bound_accelerated,
        "simulated": bound_simulated,
    }


def trusted_provenance(vector, embed_fn=None, runtime_default=False):
    """Provenance for *vector*, but only when its embedder can be trusted.

    Callers that accept an injected ``embed_fn`` must not attach this runtime's
    model identity to a vector some other embedder produced: a stale or foreign
    vector labelled current would be compared against stored ones as if it were
    compatible.

    The obvious test, ``embed_fn is embed``, is too narrow, and that was a real
    defect rather than a hypothetical one. A caller that wraps the embedder in a
    closure -- to impose a deadline, to count calls -- fails the identity check
    while still delegating here. In production that dropped provenance from
    EVERY lesson candidate, and because dedup is fail-closed on unknown
    provenance, the semantic duplicate gate silently never ran at all.

    So the trust signal is ``provider``, which provenance() populates only for
    the vector currently bound to this thread and blanks for any other. A
    delegating wrapper inherits it; an injected double that fabricates a vector
    cannot, and still gets nothing.
    """
    prov = provenance(vector)
    if runtime_default or embed_fn is None or embed_fn is embed:
        return prov
    return prov if prov.get("provider") else {}


def valid_vector(vector):
    if not isinstance(vector, (list, tuple)) or not vector:
        return False
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        for value in vector
    ):
        return False
    try:
        values = array.array("f", vector)
    except (OverflowError, TypeError, ValueError):
        return False
    return bool(
        values
        and all(math.isfinite(value) for value in values)
        and any(value != 0.0 for value in values)
    )


def endpoint_is_loopback(base=None):
    return ollama_endpoint.is_loopback(base or BASE)


def to_blob(vec):
    return array.array("f", vec).tobytes()


def from_blob(b):
    a = array.array("f")
    a.frombytes(b)
    return list(a)


def cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _npu_service():
    # Function-local so this module stays importable and hot-reload safe even
    # if the accelerator stack is absent; returns the live module object.
    import sonder_runtime.adapters.accelerators.npu.service as npu_service

    return npu_service


def _accelerated_embed(prompt, identity, revision, dimension):
    """Try the NPU utility accelerator for the exact current vector space.

    npu_service only answers when policy prefers embeddings AND the active
    manifest pins this identity+revision (same weights/tokenizer/pooling/
    normalization declaration). Anything else is None and the legacy path
    runs unchanged — a different embedder is never silently substituted.
    """
    try:
        return _npu_service().embed_for_space(
            prompt, identity, revision, expected_dimension=dimension,
        )
    except Exception:
        return None


def _npu_prefer_active():
    try:
        return _npu_service().embeddings_active() == "prefer"
    except Exception:
        return False


def _npu_shadow_embed(prompt, identity, revision):
    try:
        _npu_service().embed_shadow(prompt, identity, revision)
    except Exception:
        pass


def _record_npu_fallback_handler(handled):
    try:
        _npu_service().record_fallback_handler(
            "embeddings", "sonder_inference", handled is True,
        )
    except Exception:
        pass


@contextmanager
def _admitted_embeddings_response(body, base, timeout):
    """Open one SI ``/v1/embeddings`` response inside its GPU admission."""
    deadline = time.monotonic() + float(timeout)
    with gpu_admission.process_service().admit(
        "/v1/embeddings", body, origin=base, deadline=deadline,
    ) as ticket:
        headers = {
            "Content-Type": "application/json",
            "X-Sonder-Local-Only": "1",
        }
        headers.update(no_capture_headers())
        headers.update(_si_auth_headers(base))
        req = urllib.request.Request(
            "%s/v1/embeddings" % base.rstrip("/"),
            data=ticket.body(json.dumps(body).encode("utf-8")),
            headers=headers,
            method="POST",
        )
        with ollama_endpoint.open_url(req, timeout=timeout) as resp:
            yield resp


def embed(text, timeout=30, base=None, model=None):
    """Embed *text*; soft-fails to None.

    An explicit ``base`` is honoured as-is. The default route uses
    SONDER_EMBED_BASE_URL when set: a transport failure there (connection
    error, timeout, or 502-504 from a fronting proxy) opens a short circuit so
    later calls do not each wait out the timeout, and SONDER_EMBED_FALLBACK=local
    retries on the loopback primary with the model forced onto CPU. The
    fallback is reported through ``fallback_reason``, never silently.
    """
    route = embedding_route() if base is None else None
    if route is None or not route["dedicated"]:
        return _embed_at(text, timeout, base, model)
    if not _circuit_open():
        vector = _embed_at(text, timeout, None, model)
        if vector is not None:
            _close_circuit()
            return vector
        if not getattr(_EMBED_STATE, "transport_failed", False):
            return None
        _trip_circuit()
    if route["fallback"] is None:
        _EMBED_STATE.fallback_reason = "embed_endpoint_unavailable"
        return None
    vector = _embed_at(text, timeout, route["fallback"], model, force_cpu=True)
    if vector is not None:
        _EMBED_STATE.fallback_reason = "embed_endpoint_unavailable_local_cpu"
    return vector


def _embed_at(text, timeout=30, base=None, model=None, force_cpu=False):
    _EMBED_STATE.transport_failed = False
    _EMBED_STATE.vector = None
    _EMBED_STATE.revision = None
    _EMBED_STATE.model = None
    _EMBED_STATE.provider = ""
    _EMBED_STATE.accelerated = False
    _EMBED_STATE.simulated = False
    _EMBED_STATE.fallback_reason = ""
    with ollama_endpoint._default_embedding_operation() as allowed:
        if not allowed:
            _EMBED_STATE.fallback_reason = "external_membership"
            return None
        npu_fallback_pending = False
        try:
            selected_base = ollama_endpoint.configured_origin(base or BASE)
        except ValueError:
            return None
        _model_lists.load()  # unavailable defaults fail this operation, never module import
        selected_model = model or EMBED_MODEL
        explicit_runtime = base is not None or model is not None
        revision_before = (
            current_revision(model=selected_model, base=selected_base)
            if explicit_runtime else refresh_runtime_revision()
        )
        # Cap the prompt to the embedder's context budget. Without this an
        # over-length input is an HTTP 500 that soft-fails to None (see
        # EMBED_MAX_CHARS) rather than a usable vector.
        prompt = text if text is None else str(text)[:EMBED_MAX_CHARS]
        identity = canonical_model_name(selected_model)
        dimension = expected_dimension(selected_model)
        if isinstance(prompt, str) and prompt and revision_before:
            # Same (identity, revision, text) means the same deterministic vector
            # regardless of which backend produced it, so a cache hit is exact —
            # and the revision key invalidates on any model update.
            cached = embed_cache.get(prompt, identity, revision_before)
            if (
                valid_vector(cached)
                and (dimension is None or len(cached) == dimension)
            ):
                _EMBED_STATE.vector = cached
                _EMBED_STATE.revision = revision_before
                _EMBED_STATE.model = identity
                _EMBED_STATE.provider = "cache"
                return cached
        if isinstance(prompt, str) and prompt:
            accelerated = _accelerated_embed(
                prompt, identity, revision_before, dimension,
            )
            provider = (
                str(accelerated.get("provider") or "").strip().lower()
                if isinstance(accelerated, dict) else ""
            )
            acceleration_flag = (
                accelerated.get("accelerated")
                if isinstance(accelerated, dict) else None
            )
            simulated_flag = (
                accelerated.get("simulated")
                if isinstance(accelerated, dict) else None
            )
            vector = accelerated.get("vector") if isinstance(accelerated, dict) else None
            valid_accelerated = (
                isinstance(dimension, int)
                and not isinstance(dimension, bool)
                and isinstance(acceleration_flag, bool)
                and isinstance(simulated_flag, bool)
                and not simulated_flag
                and provider in {"openvino", "qnn", "cpu"}
                and accelerated.get("model") == identity
                and accelerated.get("revision") == revision_before
                and accelerated.get("dimension") == dimension
                and isinstance(vector, (list, tuple))
                and len(vector) == dimension
                and valid_vector(vector)
                and acceleration_flag == (provider in {"openvino", "qnn"})
            )
            if valid_accelerated:
                revision_after = (
                    current_revision(model=selected_model, base=selected_base)
                    if explicit_runtime else refresh_runtime_revision()
                )
                if revision_after != revision_before:
                    _EMBED_STATE.fallback_reason = "revision_changed"
                    return None
                vector = list(accelerated["vector"])
                npu_accelerated = acceleration_flag
                _EMBED_STATE.vector = vector
                _EMBED_STATE.revision = revision_before
                _EMBED_STATE.model = identity
                if npu_accelerated:
                    _EMBED_STATE.provider = "npu:%s" % provider
                else:
                    _EMBED_STATE.provider = "cpu-reference"
                _EMBED_STATE.accelerated = npu_accelerated
                _EMBED_STATE.simulated = simulated_flag
                embed_cache.put(
                    prompt, identity, revision_before, vector,
                    provider=_EMBED_STATE.provider,
                )
                return vector
            if _npu_prefer_active():
                _EMBED_STATE.fallback_reason = "npu_unavailable"
                npu_fallback_pending = True
        body = {"model": wire_model_name(selected_model), "input": prompt, "encoding_format": "float"}
        try:
            with _admitted_embeddings_response(body, selected_base, timeout) as resp:
                raw = _read_bounded_response(resp, _EMBED_RESPONSE_LIMIT)
                data = json.loads(raw.decode("utf-8"))
                vector = None
                if isinstance(data, dict):
                    rows = data.get("data")
                    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                        vector = rows[0].get("embedding")
                    elif "embedding" in data:
                        vector = data.get("embedding")
                revision_after = (
                    current_revision(model=selected_model, base=selected_base)
                    if explicit_runtime else refresh_runtime_revision()
                )
                if revision_after != revision_before:
                    if npu_fallback_pending:
                        _record_npu_fallback_handler(False)
                    return None
                if not valid_vector(vector):
                    if npu_fallback_pending:
                        _record_npu_fallback_handler(False)
                    return None
                _EMBED_STATE.vector = vector
                _EMBED_STATE.revision = revision_before
                _EMBED_STATE.model = identity
                _EMBED_STATE.provider = "sonder_inference"
                if isinstance(prompt, str) and prompt:
                    embed_cache.put(
                        prompt, identity, revision_before, vector,
                        provider="sonder_inference",
                    )
                    _npu_shadow_embed(prompt, identity, revision_before)
                if npu_fallback_pending:
                    _record_npu_fallback_handler(True)
                return vector
        except (urllib.error.URLError, TimeoutError, ValueError, RecursionError, OSError) as exc:
            code = getattr(exc, "code", None)
            # An admission refusal (queue, memory floor, store) says nothing
            # about the embed endpoint's transport, so it never trips its circuit.
            _EMBED_STATE.transport_failed = (
                code in _UNAVAILABLE_HTTP_CODES
                if isinstance(exc, urllib.error.HTTPError)
                else not isinstance(
                    exc, (ValueError, RecursionError, gpu_admission.GpuAdmissionRefused)
                )
            )
            if npu_fallback_pending:
                _record_npu_fallback_handler(False)
            return None


_DEFAULT_EMBED = embed


_KW_PARAM_KINDS = (
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    inspect.Parameter.KEYWORD_ONLY,
)


def _call_embed_compat(fn, text, *, timeout=30, base=None, model=None):
    if fn is _DEFAULT_EMBED:
        return fn(text, timeout=timeout, base=base, model=model)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(text, timeout=timeout, base=base, model=model)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {}
    if has_var_kw or ("timeout" in params and params["timeout"].kind in _KW_PARAM_KINDS):
        kwargs["timeout"] = timeout
    if has_var_kw or ("base" in params and params["base"].kind in _KW_PARAM_KINDS):
        kwargs["base"] = base
    if has_var_kw or ("model" in params and params["model"].kind in _KW_PARAM_KINDS):
        kwargs["model"] = model
    return fn(text, **kwargs)


def embed_result(text, timeout=30, base=None, model=None):
    """Typed embedding outcome: vector plus full provenance.

    Returns None exactly when embed() would (preserving every fail-soft
    consumer, including lexical fallback). ``fallback_reason`` is
    "npu_unavailable" when acceleration was preferred but the legacy embedder
    served the request — the fallback is explicit, never silent.
    """
    vector = _call_embed_compat(embed, text, timeout=timeout, base=base, model=model)
    if vector is None:
        return None
    return {
        "vector": vector,
        **provenance(vector),
        "fallback_reason": str(getattr(_EMBED_STATE, "fallback_reason", "") or ""),
    }
