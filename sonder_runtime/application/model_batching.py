"""Bounded independent completions through the existing model gateway port.

Only a worker-sized window is admitted. Requests sharing a common
``(system, history, prompt)`` prefix on the same target model are scheduled
prefix-contiguously so local KV prefix coalescing maximizes ``seq_cp`` reuse,
while returned outcomes always match the caller's exact input order and
``no_cache_retain`` requests remain strictly isolated.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from contextvars import copy_context
from itertools import islice

from .context import OperationContext
from .ports.model_gateway import ModelBatchOutcome, ModelGateway, ModelRequest
from .ports.runtime_threads import ThreadPoolExecutor as owned_runtime_pool
from ..domain.common.errors import (
    Cancelled,
    DeadlineExceeded,
    InternalFailure,
    InvalidInput,
    SonderError,
)
from ..domain.routing.prefix_locality import (
    PrefixCoalescingItem,
    PrefixCoalescingPlan,
    plan_prefix_coalesced_batch,
)

MAX_BATCH_REQUESTS = 64
MAX_BATCH_WORKERS = 8


def _control_error(context: OperationContext) -> SonderError | None:
    if context.cancellation.cancelled:
        return Cancelled("model batch cancelled before request admission")
    if context.expired:
        return DeadlineExceeded("model batch deadline elapsed before request admission")
    return None


def request_disables_cache_retention(request: ModelRequest) -> bool:
    """True when request options or routing metadata forbid KV prefix cache retention/sharing."""
    options = request.options if isinstance(request.options, Mapping) else {}
    routing = request.routing_metadata if isinstance(request.routing_metadata, Mapping) else {}
    return bool(
        options.get("no_cache_retain") is True
        or options.get("cache_prompt") is False
        or routing.get("no_cache_retain") is True
    )


def _history_prefix_signature(history: Sequence[object]) -> str:
    if not history:
        return ""
    try:
        return json.dumps(list(history), sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(tuple(history))


def _request_has_fim_options(request: ModelRequest) -> bool:
    opts = request.options
    return isinstance(opts, Mapping) and any(
        key in opts for key in ("input_prefix", "input_suffix", "input_extra")
    )


def plan_model_request_batch(
    requests: Sequence[ModelRequest],
    *,
    select_model: Callable[[ModelRequest], str] | None = None,
    scope: str = "",
) -> PrefixCoalescingPlan:
    """Build a deterministic shared-prefix coalescing plan over ``ModelRequest`` items."""
    items: list[PrefixCoalescingItem] = []
    for idx, req in enumerate(requests):
        opts = req.options if isinstance(req.options, Mapping) else {}
        model_key = (
            select_model(req)
            if select_model is not None
            else str(opts.get("model") or req.tier or "")
        )
        no_retain = request_disables_cache_retention(req)
        raw_explicit = opts.get("prompt_cache_key")
        explicit_key = (
            raw_explicit.strip()
            if (not no_retain and isinstance(raw_explicit, str) and raw_explicit.strip())
            else ""
        )
        prompt_for_prefix = req.prompt or ""
        if _request_has_fim_options(req):
            raw_pfx = opts.get("input_prefix")
            if isinstance(raw_pfx, str) and raw_pfx:
                prompt_for_prefix = raw_pfx + prompt_for_prefix
        items.append(
            PrefixCoalescingItem(
                index=idx,
                model=model_key,
                system=req.system or "",
                prompt=prompt_for_prefix,
                history_prefix=_history_prefix_signature(req.history or ()),
                no_cache_retain=no_retain,
                explicit_cache_key=explicit_key,
            )
        )
    return plan_prefix_coalesced_batch(items, scope=scope)


def generate_batch(
    gateway: ModelGateway,
    requests: Sequence[ModelRequest],
    context: OperationContext,
    *,
    max_workers: int = 2,
    validate_request: Callable[[ModelRequest], object] | None = None,
    plan: PrefixCoalescingPlan | None = None,
    _out_plan: list[PrefixCoalescingPlan] | None = None,
) -> tuple[ModelBatchOutcome, ...]:
    """Validate the entire batch, dispatch prefix-contiguously, and preserve exact input order."""
    if type(max_workers) is not int or not 1 <= max_workers <= MAX_BATCH_WORKERS:
        raise InvalidInput("model batch max_workers must be an integer from 1 to 8")
    if (
        not isinstance(requests, Sequence)
        or isinstance(requests, (str, bytes))
        or len(requests) > MAX_BATCH_REQUESTS
    ):
        raise InvalidInput("model batch requires a finite sequence of at most 64 requests")
    items = tuple(islice(iter(requests), MAX_BATCH_REQUESTS + 1))
    if len(items) > MAX_BATCH_REQUESTS:
        raise InvalidInput("model batch exceeds 64 requests")
    for request in items:
        if (
            not isinstance(request, ModelRequest)
            or not isinstance(request.prompt, str)
            or (not request.prompt.strip() and not _request_has_fim_options(request))
            or request.stream
        ):
            raise InvalidInput("model batch requires nonempty non-streaming ModelRequests")
        if validate_request is not None:
            validate_request(request)
    effective_plan = (
        plan
        if (plan is not None and len(plan.scheduled_indices) == len(items))
        else plan_model_request_batch(items, scope=context.principal_id)
    )
    if _out_plan is not None:
        _out_plan.append(effective_plan)
    try:
        effective_plan.restore_input_order(items)
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc
    if not items:
        return ()
    stopped = _control_error(context)
    if stopped is not None:
        return tuple(
            effective_plan.restore_input_order(
                [ModelBatchOutcome(error=stopped) for _ in items]
            )
        )

    def invoke(request: ModelRequest) -> ModelBatchOutcome:
        try:
            inner_stopped = _control_error(context)
            if inner_stopped is not None:
                return ModelBatchOutcome(error=inner_stopped)
            return ModelBatchOutcome(response=gateway.generate(request, context))
        except SonderError as error:
            return ModelBatchOutcome(error=error)
        except Exception:  # provider bugs must not erase already billed siblings
            return ModelBatchOutcome(error=InternalFailure("model batch request failed unexpectedly"))

    schedule = effective_plan.scheduled_indices
    scheduled_outcomes: list[ModelBatchOutcome | None] = [None] * len(schedule)
    pending = {}
    schedule_pos = 0
    try:
        with owned_runtime_pool(
            max_workers=min(max_workers, len(items)),
            thread_name_prefix="model-batch",
        ) as pool:
            while schedule_pos < len(schedule) or pending:
                while schedule_pos < len(schedule) and len(pending) < max_workers:
                    stopped = _control_error(context)
                    if stopped is not None:
                        for pos in range(schedule_pos, len(schedule)):
                            scheduled_outcomes[pos] = ModelBatchOutcome(error=stopped)
                        schedule_pos = len(schedule)
                        break
                    orig_index = schedule[schedule_pos]
                    try:
                        future = pool.submit(copy_context().run, invoke, items[orig_index])
                    except Exception:
                        for pos in range(schedule_pos, len(schedule)):
                            scheduled_outcomes[pos] = ModelBatchOutcome(
                                error=InternalFailure("model batch worker admission failed"),
                            )
                        schedule_pos = len(schedule)
                        break
                    pending[future] = schedule_pos
                    schedule_pos += 1
                if pending:
                    completed, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
                    for future in completed:
                        done_pos = pending.pop(future)
                        try:
                            scheduled_outcomes[done_pos] = future.result()
                        except Exception:
                            scheduled_outcomes[done_pos] = ModelBatchOutcome(
                                error=InternalFailure(
                                    "model batch worker failed before publishing its result",
                                ),
                            )
    except Exception:
        for pos, outcome in enumerate(scheduled_outcomes):
            if outcome is None:
                scheduled_outcomes[pos] = ModelBatchOutcome(
                    error=InternalFailure("model batch worker ownership unavailable"),
                )
    resolved_scheduled = [
        outcome
        if outcome is not None
        else ModelBatchOutcome(error=InternalFailure("model batch result unavailable"))
        for outcome in scheduled_outcomes
    ]
    return tuple(effective_plan.restore_input_order(resolved_scheduled))


def generate_batch_with_plan(
    gateway: ModelGateway,
    requests: Sequence[ModelRequest],
    context: OperationContext,
    *,
    max_workers: int = 2,
    validate_request: Callable[[ModelRequest], object] | None = None,
    plan: PrefixCoalescingPlan | None = None,
) -> tuple[tuple[ModelBatchOutcome, ...], PrefixCoalescingPlan]:
    """Validate and dispatch ``requests`` in prefix-contiguous order, returning ``(outcomes, plan)``."""
    captured: list[PrefixCoalescingPlan] = []
    outcomes = generate_batch(
        gateway,
        requests,
        context,
        max_workers=max_workers,
        validate_request=validate_request,
        plan=plan,
        _out_plan=captured,
    )
    return outcomes, captured[0]
