"""Typed fill-in-the-middle (FIM) code infill port.

The application owns argument validation and the tier choice; an implementation
sends one bounded prefix/suffix pair to a model that advertises the ``fim``
capability and returns the generated middle.  Implementations must enforce the
operation context, never write files and never fall back to another model or
provider when the bound model cannot do infill.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from ..context import OperationContext

DEFAULT_INFILL_TIER = "code"
DEFAULT_INFILL_MAX_TOKENS = 128
MAX_INFILL_TOKENS = 4096
MAX_INFILL_AFFIX_CHARS = 200_000
MAX_INFILL_EXTRA_CHUNKS = 64
MAX_INFILL_FILENAME_CHARS = 512
MAX_INFILL_STOP_SEQUENCES = 4
MAX_INFILL_STOP_CHARS = 64
# Stop strings per the Orrery spec (RUNTIME-FORMAT.md sections 4 and 7). Orrery
# pretraining teaches no end-of-middle token; the middle normally ends at a <bos>
# control token. On Sonder Inference "<bos>" will not match as text (output is
# detokenized with special=false), so it is not an effective bound there: <eos>,
# <|fim_pad|> and <|file_sep|> are already end-of-generation tokens, and max_tokens
# is the real bound. Callers may need to trim the result client-side.
DEFAULT_INFILL_STOP: tuple[str, ...] = ("<bos>", "<eos>", "<|fim_pad|>", "<|file_sep|>")


def normalize_infill_extra(extra: object) -> tuple[Mapping[str, str], ...]:
    """Validate and normalize ``input_extra`` multi-file FIM context chunks."""
    if extra is None:
        return ()
    if isinstance(extra, (str, bytes, bytearray, Mapping)) or not isinstance(extra, Sequence):
        raise ValueError("infill extra must be a sequence of {'filename', 'text'} mappings")
    if len(extra) > MAX_INFILL_EXTRA_CHUNKS:
        raise ValueError("infill accepts at most %d extra chunks" % MAX_INFILL_EXTRA_CHUNKS)
    normalized: list[Mapping[str, str]] = []
    for idx, item in enumerate(extra):
        if not isinstance(item, Mapping):
            raise ValueError("infill extra[%d] must be a mapping" % idx)
        unknown = set(item) - {"filename", "text"}
        if unknown:
            raise ValueError("infill extra[%d] has unsupported keys" % idx)
        text = item.get("text")
        if not isinstance(text, str):
            raise ValueError("infill extra[%d].text must be a string" % idx)
        if "\x00" in text:
            raise ValueError("infill extra[%d].text must not contain NUL bytes" % idx)
        if len(text) > MAX_INFILL_AFFIX_CHARS:
            raise ValueError(
                "infill extra[%d].text exceeds %d characters" % (idx, MAX_INFILL_AFFIX_CHARS)
            )
        raw_fn = item.get("filename", "tmp")
        filename = "tmp" if raw_fn is None else raw_fn
        if not isinstance(filename, str) or not filename or len(filename) > MAX_INFILL_FILENAME_CHARS:
            raise ValueError(
                "infill extra[%d].filename must be a 1..%d character string"
                % (idx, MAX_INFILL_FILENAME_CHARS)
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
            raise ValueError("infill extra[%d].filename must not contain control characters" % idx)
        normalized.append(MappingProxyType({"filename": filename, "text": text}))
    return tuple(normalized)


@dataclass(frozen=True)
class CodeInfillRequest:
    """One validated prefix/suffix pair; ``suffix`` may be empty (end of file)."""

    prefix: str
    suffix: str = ""
    max_tokens: int = DEFAULT_INFILL_MAX_TOKENS
    temperature: float | None = None
    stop: tuple[str, ...] = ()
    model: str | None = None
    tier: str = DEFAULT_INFILL_TIER
    extra: tuple[Mapping[str, str], ...] = ()
    prefer_infill_endpoint: bool = False

    def __post_init__(self) -> None:
        validate_infill_arguments(
            self.prefix, self.suffix, max_tokens=self.max_tokens,
            temperature=self.temperature, stop=self.stop, model=self.model,
            tier=self.tier, extra=self.extra,
            prefer_infill_endpoint=self.prefer_infill_endpoint,
        )
        object.__setattr__(self, "extra", normalize_infill_extra(self.extra))


@dataclass(frozen=True)
class CodeInfillResponse:
    """The generated middle with the identity of the model that wrote it."""

    text: str
    model: str
    finish_reason: str | None = None
    endpoint: str = "/v1/completions"


class CodeInfillGateway(Protocol):
    """Capability-gated FIM provider boundary."""

    def infill(
        self, request: CodeInfillRequest, context: OperationContext
    ) -> CodeInfillResponse: ...


def validate_infill_arguments(
    prefix: object,
    suffix: object,
    *,
    max_tokens: object,
    temperature: object,
    stop: object,
    model: object,
    tier: object,
    extra: object = (),
    prefer_infill_endpoint: object = False,
) -> None:
    """Raise ``ValueError`` before any I/O when an infill argument is unusable."""
    if not isinstance(prefix, str):
        raise ValueError("infill prefix must be a string")
    if not isinstance(suffix, str):
        raise ValueError("infill suffix must be a string")
    if "\x00" in prefix or "\x00" in suffix:
        raise ValueError("infill prefix and suffix must not contain NUL bytes")
    if not prefix.strip() and not suffix.strip():
        raise ValueError("infill needs a non-empty prefix or suffix")
    if len(prefix) > MAX_INFILL_AFFIX_CHARS or len(suffix) > MAX_INFILL_AFFIX_CHARS:
        raise ValueError(
            "infill prefix and suffix are each limited to %d characters" % MAX_INFILL_AFFIX_CHARS
        )
    if type(max_tokens) is not int or not (1 <= max_tokens <= MAX_INFILL_TOKENS):
        raise ValueError("infill max_tokens must be an integer in 1..%d" % MAX_INFILL_TOKENS)
    if temperature is not None:
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or temperature != temperature
            or not (0.0 <= float(temperature) <= 2.0)
        ):
            raise ValueError("infill temperature must be a number in 0..2")
    if not isinstance(stop, Sequence) or isinstance(stop, (str, bytes)):
        raise ValueError("infill stop must be a sequence of strings")
    if len(stop) > MAX_INFILL_STOP_SEQUENCES:
        raise ValueError("infill accepts at most %d stop sequences" % MAX_INFILL_STOP_SEQUENCES)
    for item in stop:
        if not isinstance(item, str) or not item or len(item) > MAX_INFILL_STOP_CHARS:
            raise ValueError(
                "infill stop sequences must be non-empty strings of at most %d characters"
                % MAX_INFILL_STOP_CHARS
            )
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("infill model must be a non-empty string")
    if not isinstance(tier, str) or not tier.strip():
        raise ValueError("infill tier must be a non-empty string")
    if not isinstance(prefer_infill_endpoint, bool):
        raise ValueError("infill prefer_infill_endpoint must be a boolean")
    normalize_infill_extra(extra)


__all__ = [
    "DEFAULT_INFILL_MAX_TOKENS", "DEFAULT_INFILL_STOP", "DEFAULT_INFILL_TIER",
    "MAX_INFILL_AFFIX_CHARS", "MAX_INFILL_EXTRA_CHUNKS", "MAX_INFILL_FILENAME_CHARS",
    "MAX_INFILL_STOP_CHARS", "MAX_INFILL_STOP_SEQUENCES", "MAX_INFILL_TOKENS",
    "CodeInfillGateway", "CodeInfillRequest", "CodeInfillResponse",
    "normalize_infill_extra", "validate_infill_arguments",
]
