"""Code infill application service: validated arguments to a bound FIM model."""
from __future__ import annotations

import re
from collections.abc import Sequence

from ..context import OperationContext
from ..ports.code_infill import (
    DEFAULT_INFILL_MAX_TOKENS,
    DEFAULT_INFILL_TIER,
    CodeInfillGateway,
    CodeInfillRequest,
    CodeInfillResponse,
)

_LANGUAGE = re.compile(r"[A-Za-z0-9_+#.\-]{1,32}\Z")
_TIER = re.compile(r"[a-z][a-z0-9_\-]{0,31}\Z")


class CodeInfillService:
    """Read-only: asks the bound tier model for the code between two fragments.

    The service never touches the filesystem; the caller supplies the text
    around the cursor.  ``language`` is an advisory label for the caller's
    evidence only and is never injected into the prompt, so the model sees
    exactly the prefix and suffix it was given.
    """

    def __init__(self, gateway: CodeInfillGateway) -> None:
        self._gateway = gateway

    def infill(
        self,
        prefix: str,
        suffix: str,
        context: OperationContext,
        *,
        language: str | None = None,
        max_tokens: int = DEFAULT_INFILL_MAX_TOKENS,
        tier: str = DEFAULT_INFILL_TIER,
        temperature: float | None = None,
        stop: Sequence[str] = (),
    ) -> CodeInfillResponse:
        if language is not None and (
            not isinstance(language, str) or _LANGUAGE.match(language) is None
        ):
            raise ValueError("infill language must be a short identifier such as 'python' or 'c++'")
        if not isinstance(tier, str) or _TIER.match(tier) is None:
            raise ValueError("infill tier must be a lowercase tier name such as 'code'")
        request = CodeInfillRequest(
            prefix=prefix, suffix=suffix, max_tokens=max_tokens,
            temperature=temperature, stop=tuple(stop), tier=tier,
        )
        return self._gateway.infill(request, context)


__all__ = ["CodeInfillService"]
