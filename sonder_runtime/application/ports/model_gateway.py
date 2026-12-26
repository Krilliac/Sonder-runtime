"""Model transport port (SPEC-3 section 4)."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import numbers
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol

from ..context import OperationContext
from ...domain.common.errors import DependencyUnavailable, ModelOutputEmpty, SonderError
from ..security.prompt_provenance import (
    ContextPacket,
    ModelRequestProvenance,
    PromptProvenanceBoundary,
    ProvenanceError,
)


SPEC_METHODS: frozenset[str] = frozenset({
    "none",
    "ngram",
    "draft",
    "mtp",
    "cplm-tree2",
    "cplm",
    "lookup",
    "eagle",
    "medusa",
})
_MAX_SPEC_METHOD_LEN = 32
_SHA256_HEX_CHARS = frozenset("0123456789abcdef")


def sanitize_spec_method(value: object) -> str | None:
    """Return a canonical speculative decoding method name from the closed allowlist."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized or len(normalized) > _MAX_SPEC_METHOD_LEN or normalized not in SPEC_METHODS:
        return None
    return normalized


def sanitize_lex_receipt_sha256(value: object) -> str | None:
    """Return a canonical lowercase 64-hex SHA-256 digest (accepting optional ``sha256:`` prefix)."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized.startswith("sha256:"):
        normalized = normalized[7:]
    if len(normalized) != 64 or any(ch not in _SHA256_HEX_CHARS for ch in normalized):
        return None
    return normalized


def sanitize_draft_token_pair(
    proposed_raw: object,
    accepted_raw: object,
    *,
    fallback_proposed_raw: object = None,
    fallback_accepted_raw: object = None,
    maximum: int = 1_000_000_000,
) -> tuple[int | None, int | None]:
    """Return ``(proposed, accepted)`` only when both are non-bool ints with ``0 <= accepted <= proposed``.

    Falls back to the legacy pair only when both native inputs are ``None`` (absent/null).
    """

    def _valid_int(val: object) -> int | None:
        return val if type(val) is int and 0 <= val <= maximum else None

    if proposed_raw is not None or accepted_raw is not None:
        proposed = _valid_int(proposed_raw)
        accepted = _valid_int(accepted_raw)
    else:
        proposed = _valid_int(fallback_proposed_raw)
        accepted = _valid_int(fallback_accepted_raw)
    if proposed is None or accepted is None or accepted > proposed:
        return None, None
    return proposed, accepted


def _evidence_field(value: object, name: str) -> object:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


@dataclass(frozen=True)
class ModelRequest:
    prompt: str
    tier: str
    system: str = ""
    history: tuple[Any, ...] = ()
    options: dict[str, Any] = field(default_factory=dict)
    # Durable route telemetry belongs beside the request, never in provider options.
    routing_metadata: Mapping[str, object] = field(default_factory=dict)
    stream: bool = False
    provenance: ModelRequestProvenance | None = None
    context_packet: ContextPacket | None = None
    # Immutable context evidence produced by the live request builder.  These
    # fields are provider-boundary metadata, not model-visible prompt text.
    prefix_manifest: object | None = None
    replay_manifest: object | None = None
    prefix_cache_observation: object | None = None
    # In-process capability only. It is intentionally excluded from the
    # JSON-serializable durable request options captured for replay.
    _resolved_route: object | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.routing_metadata, Mapping):
            raise ValueError("routing_metadata must be a mapping")  # noqa: TRY004 - preserve the DTO validation ValueError contract
        # Provider-bound cache evidence must describe this request's own
        # prefix. Replay reconstructs these fields as dictionaries, while live
        # requests carry immutable manifest values.
        if self.prefix_cache_observation is not None:
            if self.prefix_manifest is None or any(
                not isinstance(_evidence_field(self.prefix_manifest, field), str)
                or not _evidence_field(self.prefix_manifest, field)
                or _evidence_field(self.prefix_manifest, field)
                != _evidence_field(self.prefix_cache_observation, field)
                for field in ("cache_key", "identity_key", "version")
            ):
                raise ValueError("cache observation does not match the request prefix")
        if self.prefix_manifest is not None and self.replay_manifest is not None:
            if _evidence_field(self.replay_manifest, "prefix_key") != _evidence_field(
                self.prefix_manifest, "cache_key"
            ):
                raise ValueError("replay manifest does not match the request prefix")
        # Ordinary user-authored prompts may remain unlabelled.  Any request
        # carrying prompt-visible external material must carry both halves of
        # the binding; partial metadata is never treated as trustworthy.
        if (self.provenance is None) != (self.context_packet is None):
            raise ProvenanceError(
                "model requests require both provenance and context_packet"
            )
        if self.provenance is not None and self.context_packet is not None:
            PromptProvenanceBoundary().validate_model_request(
                self.prompt,
                system=self.system,
                history=self.history,
                context=self.context_packet,
                binding=self.provenance,
            )


@dataclass(frozen=True)
class InferenceTelemetry:
    """Optional backend-measured inference phases.

    Every value is absent unless the serving backend reported enough evidence
    to measure it.  In particular, rates are never estimated from text length
    and ``load_state`` is not inferred from an arbitrary duration threshold.
    """

    backend_total_ms: float | None = None
    load_ms: float | None = None
    prompt_eval_ms: float | None = None
    eval_ms: float | None = None
    prompt_tokens: int | None = None
    prompt_cached_tokens: int | None = None
    prompt_uncached_tokens: int | None = None
    output_tokens: int | None = None
    prompt_tokens_per_second: float | None = None
    output_tokens_per_second: float | None = None
    load_state: str | None = None
    # Backend-measured time to the first generated token, and speculative
    # decoding counts (drafted / accepted), when the backend reported them.
    ttft_ms: float | None = None
    draft_tokens: int | None = None
    draft_accepted_tokens: int | None = None
    # Native speculative / TREE2 and CPLM diagnostic fields (bounded, sanitized).
    effective_spec_method: str | None = None
    proposed_draft_tokens: int | None = None
    accepted_draft_tokens: int | None = None
    touched_vocab: int | None = None
    lex_receipt_sha256: str | None = None


@dataclass(frozen=True)
class ModelResponse:
    text: str
    model: str
    tier: str
    duration_ms: int = 0
    tokens_in: int | None = None
    tokens_out: int | None = None
    telemetry: InferenceTelemetry | None = None


@dataclass(frozen=True)
class ModelBatchOutcome:
    """One input-ordered completion or domain error; no implicit replay."""

    response: ModelResponse | None = None
    error: SonderError | None = None

    def __post_init__(self) -> None:
        if (self.response is None) == (self.error is None):
            raise ValueError("batch outcome requires exactly one response or error")
        if self.response is not None and not isinstance(self.response, ModelResponse):
            raise TypeError("batch response must be a ModelResponse")
        if self.error is not None and not isinstance(self.error, SonderError):
            raise TypeError("batch error must be a SonderError")


@dataclass(frozen=True)
class Embedding:
    vector: tuple[float, ...]
    model: str


@dataclass(frozen=True)
class RerankScore:
    """One ranked document result preserving its original input index."""

    index: int
    relevance_score: float
    model: str
    document: str | None = None

    def __post_init__(self) -> None:
        if type(self.index) is not int or self.index < 0:
            raise ValueError("rerank result index must be a non-negative integer")
        if (
            isinstance(self.relevance_score, bool)
            or not isinstance(self.relevance_score, numbers.Real)
            or not math.isfinite(float(self.relevance_score))
        ):
            raise ValueError("rerank relevance_score must be a finite real number")
        object.__setattr__(self, "relevance_score", float(self.relevance_score))
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("rerank result model must be a non-empty string")
        if self.document is not None and not isinstance(self.document, str):
            raise ValueError("rerank result document must be a string or None")


def require_model_text(value: object, *, reasoning: object = None) -> str:
    """Validate provider output before it crosses the gateway boundary.

    Output of the wrong type is a broken provider (``DependencyUnavailable``).
    A missing or blank answer from a provider that did reply is
    ``ModelOutputEmpty``: it is not an outage, and ``reasoning`` (never
    returned or echoed) only selects the more specific message.
    """
    if value is None or isinstance(value, str):
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(reasoning, str) and reasoning.strip():
            raise ModelOutputEmpty(
                "model produced reasoning but no answer; raise max_tokens "
                "or disable thinking"
            )
        raise ModelOutputEmpty("model provider returned no usable text")
    raise DependencyUnavailable("model provider returned no usable text")


def optional_token_count(value: object, field_name: str) -> int | None:
    """Return a trustworthy optional usage count, rejecting coercion.

    Provider usage is accounting data.  Accepting strings, booleans, or
    negative values would make a malformed response look authoritative.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DependencyUnavailable(
            "model provider returned invalid %s" % field_name
        )
    return value


def require_embedding_vector(value: object) -> tuple[float, ...]:
    """Normalize a non-empty, finite numeric embedding vector."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise DependencyUnavailable("model provider returned an invalid embedding")
    try:
        items: tuple[object, ...] = tuple(value)
    except TypeError as exc:
        raise DependencyUnavailable(
            "model provider returned an invalid embedding"
        ) from exc
    if not items:
        raise DependencyUnavailable("model provider returned an empty embedding")
    floats: list[float] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, numbers.Real):
            raise DependencyUnavailable("model provider returned an invalid embedding")
        numeric = float(item)
        if not math.isfinite(numeric):
            raise DependencyUnavailable("model provider returned an invalid embedding")
        floats.append(numeric)
    return tuple(floats)


class ModelGateway(Protocol):
    """Every model call goes through here — retry, timeout, cancellation,
    and endpoint-consent classification live behind this port. Local
    retries stay bounded; remote-Ollama and hosted calls stay
    single-attempt; consent gates cannot be bypassed by another lane."""

    def generate(
        self, request: ModelRequest, context: OperationContext
    ) -> ModelResponse: ...

    def embed(
        self, texts: Sequence[str], context: OperationContext
    ) -> Sequence[Embedding]: ...


class BatchModelGateway(ModelGateway, Protocol):
    """Optional additive capability for bounded independent completions."""

    def generate_batch(
        self, requests: Sequence[ModelRequest], context: OperationContext,
        *, max_workers: int = 2,
    ) -> tuple[ModelBatchOutcome, ...]: ...


class RerankGateway(Protocol):
    """Optional additive capability for cross-encoder document reranking."""

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        context: OperationContext | None = None,
        *,
        model: str | None = None,
        top_n: int | None = None,
    ) -> Sequence[RerankScore]: ...
