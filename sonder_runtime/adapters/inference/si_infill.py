"""Wire shapes for Sonder Inference fill-in-the-middle (FIM) requests.

Pure helpers, no I/O: the capability test, the request bodies for
``POST /v1/completions`` (``suffix`` field) and the llama.cpp-style
``POST /infill`` fallback, the response parsers, and the test that decides
whether a ``/v1/completions`` refusal means "this server has no ``suffix``
support" (and so ``/infill`` may be tried).  The gateway owns transport,
consent, placement and error mapping.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from ...application.ports.code_infill import CodeInfillResponse
from ...domain.common.errors import DependencyUnavailable

FIM_MARKERS = frozenset({"fim", "infill"})
COMPLETIONS_PATH = "/v1/completions"
V1_INFILL_PATH = "/v1/infill"
INFILL_PATH = "/infill"

_SUFFIX_REFUSAL_WORDS = ("not supported", "unsupported", "unknown", "not allowed", "unrecognized")


def build_completions_payload(
    model: str,
    prefix: str,
    suffix: str,
    *,
    max_tokens: int,
    temperature: float | None,
    stop: Sequence[str],
) -> dict[str, object]:
    """Body for ``/v1/completions`` with the OpenAI-style ``suffix`` field."""
    payload: dict[str, object] = {
        "model": model,
        "prompt": prefix,
        "suffix": suffix,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if stop:
        payload["stop"] = list(stop)
    return payload


def build_infill_payload(
    model: str,
    prefix: str,
    suffix: str,
    *,
    max_tokens: int,
    temperature: float | None,
    stop: Sequence[str],
    extra: Sequence[Mapping[str, str]] = (),
    prompt: str = "",
) -> dict[str, object]:
    """Body for the Sonder Inference ``/v1/infill`` (and llama.cpp ``/infill``) endpoint."""
    payload: dict[str, object] = {
        "model": model,
        "input_prefix": prefix,
        "input_suffix": suffix,
        "n_predict": max_tokens,
        "stream": False,
    }
    if prompt:
        payload["prompt"] = prompt
    if extra:
        payload["input_extra"] = [
            {"filename": str(item.get("filename", "tmp")), "text": str(item["text"])}
            for item in extra
        ]
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if stop:
        payload["stop"] = list(stop)
    return payload


def suffix_unsupported(message: str) -> bool:
    """Whether a ``/v1/completions`` refusal says the ``suffix`` field is not supported."""
    lowered = message.lower()
    return "suffix" in lowered and any(word in lowered for word in _SUFFIX_REFUSAL_WORDS)


def parse_completions_response(
    data: Mapping[str, object], *, served: str,
) -> CodeInfillResponse:
    """Read ``choices[0].text`` from an OpenAI-style completions document."""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise DependencyUnavailable("sonder-inference returned an invalid infill response")
    first = choices[0]
    text = first.get("text")
    if not isinstance(text, str):
        raise DependencyUnavailable("sonder-inference returned an infill choice without text")
    reason = first.get("finish_reason")
    return CodeInfillResponse(
        text=text, model=served,
        finish_reason=reason if isinstance(reason, str) and reason else None,
        endpoint=COMPLETIONS_PATH,
    )


def parse_infill_response(
    data: Mapping[str, object], *, served: str, endpoint: str = INFILL_PATH,
) -> CodeInfillResponse:
    """Read ``content`` from a ``/v1/infill`` or ``/infill`` document.

    ``served`` is the model the reply itself named, already verified by the
    caller; it is never filled in from the request.
    """
    content = data.get("content")
    if not isinstance(content, str):
        raise DependencyUnavailable("sonder-inference returned an invalid %s response" % endpoint)
    stop_type = data.get("stop_type")
    return CodeInfillResponse(
        text=content,
        model=served,
        finish_reason=stop_type if isinstance(stop_type, str) and stop_type else None,
        endpoint=endpoint,
    )


__all__ = [
    "COMPLETIONS_PATH", "FIM_MARKERS", "INFILL_PATH", "V1_INFILL_PATH",
    "build_completions_payload", "build_infill_payload",
    "parse_completions_response", "parse_infill_response",
    "suffix_unsupported",
]
