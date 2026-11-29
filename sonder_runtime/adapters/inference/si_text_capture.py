"""One decision for Sonder Inference request-text capture (X-Sonder-No-Capture).

Inference captures request text into telemetry only under its own opt-in
policy, and a request can force capture off with ``X-Sonder-No-Capture: 1``
(Inference openai.cpp parse_correlation).  The runtime never granted capture,
so every call to Inference sends the header unless the operator explicitly
sets ``SONDER_INFERENCE_ALLOW_TEXT_CAPTURE`` to an on value.  Any other value,
including a typo, keeps capture off.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

ENV_ALLOW_TEXT_CAPTURE = "SONDER_INFERENCE_ALLOW_TEXT_CAPTURE"
NO_CAPTURE_HEADER = "X-Sonder-No-Capture"
_ON_VALUES = frozenset({"1", "on", "true", "yes"})


def text_capture_opted_in(env: Mapping[str, str] | None = None) -> bool:
    """True only when the operator explicitly allowed Inference text capture."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_ALLOW_TEXT_CAPTURE, "") or "").strip().lower()
    return raw in _ON_VALUES


def no_capture_headers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``{"X-Sonder-No-Capture": "1"}`` unless capture was opted in, else empty."""
    return {} if text_capture_opted_in(env) else {NO_CAPTURE_HEADER: "1"}


def si_correlation_headers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """No-capture plus the bound task id, for callers with no ``OperationContext``.

    The task id comes from the enclosing task executor's binding
    (``bind_task_id``); it is omitted when nothing is bound.
    """
    from sonder_runtime.application.context import current_task_id

    headers = no_capture_headers(env)
    task = current_task_id()
    if task:
        headers["X-Sonder-Task-Id"] = task
    return headers
