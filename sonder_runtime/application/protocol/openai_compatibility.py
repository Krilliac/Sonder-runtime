"""Small, transport-independent OpenAI-compatible envelope boundary.

The HTTP interface owns authentication, host policy, streaming, and network
errors.  This module only translates the supported text-only subset of the
Chat Completions and Responses envelopes into one canonical shape.  Hooks are
deliberately injected so callers can retain their existing policy and event
recording without making this boundary depend on HTTP or an event store.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


class CompatibilityError(ValueError):
    """A request or provider response is outside the supported contract."""


@dataclass(frozen=True)
class CanonicalRequest:
    operation: str
    model: str
    messages: tuple[dict[str, str], ...]
    stream: bool = False
    options: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CanonicalResponse:
    operation: str
    response_id: str
    model: str
    text: str
    finish_reason: str = "stop"
    usage: Mapping[str, int] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)


PolicyHook = Callable[[str, Mapping[str, Any]], Any]
EventHook = Callable[[Mapping[str, Any]], Any]
ModelHook = Callable[[CanonicalRequest], CanonicalResponse]


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CompatibilityError("%s must be a non-empty string" % label)
    return value


def _object(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CompatibilityError("%s must be an object" % label)
    return value


def _messages(value: Any) -> tuple[dict[str, str], ...]:
    if not isinstance(value, list) or not value:
        raise CompatibilityError("messages must be a non-empty array")
    supported = {"system", "user", "assistant"}
    result = []
    for index, raw in enumerate(value):
        item = _object(raw, "messages[%d]" % index)
        role = item.get("role")
        if role not in supported:
            raise CompatibilityError(
                "messages[%d].role must be system, user, or assistant" % index
            )
        content = item.get("content")
        if not isinstance(content, str):
            raise CompatibilityError("messages[%d].content must be a string" % index)
        result.append({"role": role, "content": content})
    # Clients commonly send an empty system prompt or an empty prior assistant
    # turn; the chat adapter drops empty history turns.  Only the message being
    # answered -- the last user message -- must carry text.
    users = [item for item in result if item["role"] == "user"]
    if not users:
        raise CompatibilityError("messages must contain a user message")
    _text(users[-1]["content"], "the last user message content")
    return tuple(result)


_RESPONSES_CONTINUATION_FIELDS = (
    "previous_response_id",
    "conversation",
    "conversation_id",
)


def _responses_messages(value: Any) -> tuple[dict[str, str], ...]:
    if isinstance(value, str):
        return ({"role": "user", "content": _text(value, "input")},)
    if not isinstance(value, list) or not value:
        raise CompatibilityError("input must be a string or non-empty array")
    messages = []
    for index, raw in enumerate(value):
        item = _object(raw, "input[%d]" % index)
        if item.get("type") == "item_reference":
            raise CompatibilityError(
                "input[%d] item_reference continuation is not supported" % index
            )
        role = item.get("role", "user")
        content = item.get("content")
        # Support the common Responses input_text part, but not multimodal or
        # tool parts.  This keeps the boundary honest about its text-only scope.
        if isinstance(content, list):
            texts = []
            for part in content:
                part_obj = _object(part, "input[%d].content" % index)
                if part_obj.get("type") != "input_text":
                    raise CompatibilityError("only input_text content is supported")
                texts.append(_text(part_obj.get("text"), "input_text.text"))
            content = "".join(texts)
        if role not in {"system", "user", "assistant"}:
            raise CompatibilityError("input[%d].role is unsupported" % index)
        messages.append({"role": role, "content": _text(content, "input[%d].content" % index)})
    return _messages(messages)


def _optional_usage_detail(
    usage: Mapping[str, Any], names: tuple[str, str], field: str,
) -> int | None:
    """One optional detail count from Responses- or chat-shaped usage, or None."""
    for name in names:
        details = usage.get(name)
        if isinstance(details, Mapping) and details.get(field) is not None:
            return int(details[field])
    return None


def _usage_detail(usage: Mapping[str, Any], names: tuple[str, str], field: str) -> int:
    """One detail count from Responses- or chat-shaped usage; 0 when unreported."""
    value = _optional_usage_detail(usage, names, field)
    return 0 if value is None else value


def _responses_usage(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Map usage to the Responses ``ResponseUsage`` shape.

    ``ResponseUsage`` (openai/openai-openapi) requires ``input_tokens``,
    ``input_tokens_details.cached_tokens``, ``output_tokens``,
    ``output_tokens_details.reasoning_tokens`` and ``total_tokens``.  The
    details come from the Responses names or the chat ``prompt_tokens_details``
    / ``completion_tokens_details``; an unreported count is 0.  Optional
    ``cache_write_tokens`` is forwarded under ``input_tokens_details`` when
    reported.  Chat-shaped keys are never forwarded under their chat names.
    """
    if not usage:
        return {}
    mapped: dict[str, Any] = {}
    input_tokens = (
        usage["input_tokens"]
        if "input_tokens" in usage
        else usage.get("prompt_tokens")
    )
    output_tokens = (
        usage["output_tokens"]
        if "output_tokens" in usage
        else usage.get("completion_tokens")
    )
    folded_cache_write = False
    if input_tokens is not None:
        mapped["input_tokens"] = int(input_tokens)
        input_details = {
            "cached_tokens": _usage_detail(
                usage, ("input_tokens_details", "prompt_tokens_details"), "cached_tokens",
            ),
        }
        cache_write = _optional_usage_detail(
            usage, ("input_tokens_details", "prompt_tokens_details"), "cache_write_tokens",
        )
        if cache_write is None and usage.get("cache_write_tokens") is not None:
            cache_write = int(usage["cache_write_tokens"])
            folded_cache_write = True
        if cache_write is not None:
            input_details["cache_write_tokens"] = cache_write
        mapped["input_tokens_details"] = input_details
    if output_tokens is not None:
        mapped["output_tokens"] = int(output_tokens)
        mapped["output_tokens_details"] = {
            "reasoning_tokens": _usage_detail(
                usage, ("output_tokens_details", "completion_tokens_details"), "reasoning_tokens",
            ),
        }
    if "total_tokens" in usage and usage["total_tokens"] is not None:
        mapped["total_tokens"] = int(usage["total_tokens"])
    elif "input_tokens" in mapped or "output_tokens" in mapped:
        mapped["total_tokens"] = int(mapped.get("input_tokens", 0)) + int(
            mapped.get("output_tokens", 0)
        )
    skip_keys = {
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "input_tokens_details",
        "output_tokens_details",
        "prompt_tokens_details",
        "completion_tokens_details",
    }
    if folded_cache_write:
        skip_keys.add("cache_write_tokens")
    for key, value in usage.items():
        if key not in skip_keys:
            mapped[key] = value
    return mapped


class OpenAICompatibility:
    """Normalize supported envelopes while retaining host-owned hooks."""

    def __init__(self, *, policy_hook: PolicyHook | None = None,
                 event_hook: EventHook | None = None) -> None:
        self._policy_hook = policy_hook
        self._event_hook = event_hook

    def _authorize(self, operation: str, payload: Mapping[str, Any]) -> None:
        if self._policy_hook is not None and self._policy_hook(operation, payload) is False:
            raise CompatibilityError("request rejected by policy")

    def _event(self, event: Mapping[str, Any]) -> None:
        if self._event_hook is not None:
            self._event_hook(dict(event))

    def request(self, payload: Mapping[str, Any], *, operation: str) -> CanonicalRequest:
        if operation not in {"chat.completions", "responses"}:
            raise CompatibilityError("unsupported operation")
        payload = _object(payload, "request")
        self._authorize(operation, payload)
        model = _text(payload.get("model"), "model")
        if operation == "chat.completions":
            messages = _messages(payload.get("messages"))
            reserved = {"model", "messages", "input", "stream"}
        else:
            for field_name in _RESPONSES_CONTINUATION_FIELDS:
                if payload.get(field_name) is not None:
                    raise CompatibilityError(
                        "%s is not supported on the stateless Responses route"
                        % field_name
                    )
            messages = _responses_messages(payload.get("input"))
            reserved = {
                "model",
                "messages",
                "input",
                "stream",
                *_RESPONSES_CONTINUATION_FIELDS,
            }
        stream = payload.get("stream", False)
        if not isinstance(stream, bool):
            raise CompatibilityError("stream must be a boolean")
        options = {key: value for key, value in payload.items() if key not in reserved}
        result = CanonicalRequest(operation, model, messages, stream, options,
                                  payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {})
        self._event({"kind": "openai.request.normalized", "operation": operation,
                     "model": model, "stream": stream})
        return result

    def complete(
        self,
        payload: Mapping[str, Any],
        *,
        operation: str,
        model_hook: ModelHook,
    ) -> CanonicalResponse:
        """Run one canonical request through an injected model boundary.

        This is deliberately not a transport or HTTP operation.  The policy
        hook and request normalization happen before ``model_hook`` is called;
        the response is checked at the same canonical boundary and recorded
        through the existing event hook.  Providers can therefore be swapped
        without allowing a model path to bypass policy or event recording.
        """
        if not callable(model_hook):
            raise TypeError("model_hook must be callable")
        request = self.request(payload, operation=operation)
        return self.complete_request(request, model_hook=model_hook)

    def complete_request(
        self,
        request: CanonicalRequest,
        *,
        model_hook: ModelHook,
    ) -> CanonicalResponse:
        """Complete an already-normalized request without rerunning hooks."""
        if not callable(model_hook):
            raise TypeError("model_hook must be callable")
        response = model_hook(request)
        if not isinstance(response, CanonicalResponse):
            raise CompatibilityError("model hook returned an invalid response")
        operation = request.operation
        if response.operation != operation:
            raise CompatibilityError("model response operation does not match request")
        _text(response.response_id, "response_id")
        _text(response.model, "response model")
        _text(response.text, "response text")
        self._event({"kind": "openai.response.normalized", "operation": operation,
                     "model": response.model, "response_id": response.response_id})
        return response

    def response(self, payload: Mapping[str, Any], *, operation: str) -> CanonicalResponse:
        if operation not in {"chat.completions", "responses"}:
            raise CompatibilityError("unsupported operation")
        payload = _object(payload, "response")
        if operation == "chat.completions":
            choices = payload.get("choices")
            if not isinstance(choices, list) or not choices:
                raise CompatibilityError("choices must be a non-empty array")
            choice = _object(choices[0], "choices[0]")
            message = _object(choice.get("message"), "choices[0].message")
            text = _text(message.get("content"), "choices[0].message.content")
            finish = choice.get("finish_reason") or "stop"
            response_id = _text(payload.get("id"), "id")
        else:
            text = payload.get("output_text")
            if not isinstance(text, str):
                output = payload.get("output")
                if isinstance(output, list):
                    parts = []
                    for item in output:
                        obj = _object(item, "output item")
                        for content in obj.get("content", []):
                            content_obj = _object(content, "output content")
                            if content_obj.get("type") == "output_text":
                                parts.append(_text(content_obj.get("text"), "output_text.text"))
                    text = "".join(parts)
            text = _text(text, "output_text")
            finish = payload.get("status") or "completed"
            if finish == "incomplete":
                details = payload.get("incomplete_details")
                if isinstance(details, Mapping) and details.get("reason") == "max_output_tokens":
                    finish = "length"
            response_id = _text(payload.get("id"), "id")
        usage = payload.get("usage") or {}
        if not isinstance(usage, Mapping):
            raise CompatibilityError("usage must be an object")
        result = CanonicalResponse(operation, response_id,
                                   _text(payload.get("model"), "model"), text,
                                   str(finish), dict(usage))
        self._event({"kind": "openai.response.normalized", "operation": operation,
                     "model": result.model, "response_id": response_id})
        return result

    @staticmethod
    def render(response: CanonicalResponse, *, operation: str | None = None) -> dict[str, Any]:
        operation = operation or response.operation
        if operation == "chat.completions":
            return {"id": response.response_id, "object": "chat.completion",
                    "model": response.model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": response.text},
                                  "finish_reason": response.finish_reason}],
                    "usage": dict(response.usage)}
        if operation == "responses":
            is_length = response.finish_reason == "length"
            is_incomplete = is_length or response.finish_reason == "incomplete"
            rendered: dict[str, Any] = {
                "id": response.response_id,
                "object": "response",
                "model": response.model,
                "status": "incomplete" if is_incomplete else "completed",
                "output_text": response.text,
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": response.text}],
                    }
                ],
                "usage": _responses_usage(response.usage),
            }
            if is_length:
                rendered["incomplete_details"] = {"reason": "max_output_tokens"}
            return rendered
        raise CompatibilityError("unsupported operation")
