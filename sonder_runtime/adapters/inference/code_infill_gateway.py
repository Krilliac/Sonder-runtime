"""Locate the Sonder Inference gateway inside a composed model gateway; run FIM through the checked one."""
from __future__ import annotations

from collections.abc import Mapping

from ...application.chat.provider_bridge import UnsupportedProviderFeature
from ...application.context import OperationContext
from ...application.ports.code_infill import CodeInfillRequest, CodeInfillResponse
from .sonder_inference_gateway import SonderInferenceGateway

_MAP_ATTRS = ("providers", "_providers")
# ``_gateway`` / ``gateway`` are deliberately absent: they are how the checked
# ``ToolLaneGateway`` / ``ServedTierGateway`` wrappers hold the shared gateway,
# and walking through them would bypass their refusals.
_NESTED_ATTRS = (
    "_inner", "inner", "_primary", "primary", "_fallback", "fallback",
)
_MAX_NODES = 64


def find_sonder_inference_gateway(root: object) -> SonderInferenceGateway | None:
    """Breadth-first walk of the unchecked dispatch gateways for the first Sonder Inference one."""
    queue: list[object] = [root]
    seen: set[int] = set()
    while queue and len(seen) < _MAX_NODES:
        candidate = queue.pop(0)
        if candidate is None or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        if isinstance(candidate, SonderInferenceGateway):
            return candidate
        for name in _MAP_ATTRS:
            providers = getattr(candidate, name, None)
            if isinstance(providers, Mapping):
                queue.extend(providers.values())
        for name in _NESTED_ATTRS:
            nested = getattr(candidate, name, None)
            if nested is not None:
                queue.append(nested)
    return None


class SonderInferenceCodeInfillGateway:
    """The application ``CodeInfillGateway`` over the checked tool-lane gateway.

    Infill is a Sonder Inference capability (``/v1/completions`` with
    ``suffix``).  The handle given here must be the ``ToolLaneGateway`` (its
    ``infill`` applies the provider binding and the tool-lane deny list); a
    handle without ``infill`` is refused with a clear error instead of
    reaching a provider unchecked.
    """

    def __init__(self, model_gateway: object) -> None:
        self._model_gateway = model_gateway

    def infill(
        self, request: CodeInfillRequest, context: OperationContext
    ) -> CodeInfillResponse:
        infill = getattr(self._model_gateway, "infill", None)
        if not callable(infill):
            raise UnsupportedProviderFeature(
                "code infill needs the sonder-inference provider; none is configured "
                "(set SONDER_MODEL_BACKEND=sonder-inference or SONDER_CODE_PROVIDER=sonder-inference)"
            )
        result = infill(request, context)
        if not isinstance(result, CodeInfillResponse):
            raise UnsupportedProviderFeature(
                "code infill handle returned "
                f"{type(result).__name__}, expected CodeInfillResponse"
            )
        return result


__all__ = ["SonderInferenceCodeInfillGateway", "find_sonder_inference_gateway"]
