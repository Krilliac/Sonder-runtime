"""SaaS per-minute rate limiting and monthly metering for direct-MCP fanout tools."""
from __future__ import annotations

from typing import Any, Callable

from sonder_runtime.adapters.model_transport import ModelCallError
from sonder_runtime.interfaces.http.facades.saas_auth import (
    meter_account_usage,
    rate_limit_account,
)


def rate_limit_direct_fanout(
    token: str,
    *,
    runtime: Any,
    account_auth: Any,
) -> tuple[dict[str, Any] | None, ModelCallError | None]:
    """Spend one per-minute rate-limit unit for an authenticated MCP fanout attempt."""
    _owner, account = runtime._direct_fanout_identity(token)
    if not account:
        return None, None
    conn = runtime._open_db()
    try:
        ok, message = rate_limit_account(conn, account, account_auth)
    finally:
        conn.close()
    if not ok:
        return account, ModelCallError(
            "rate",
            message or "rate limit exceeded",
            status=429,
        )
    return account, None


def charge_direct_fanout_usage(
    account: dict[str, Any] | None,
    *,
    runtime: Any,
    account_auth: Any,
) -> ModelCallError | None:
    """Charge monthly SaaS usage after preconditions succeed, before model work."""
    if not account:
        return None
    conn = runtime._open_db()
    try:
        ok, message = meter_account_usage(conn, account, account_auth)
    finally:
        conn.close()
    if not ok:
        return ModelCallError(
            "rate",
            message or "monthly token limit exceeded",
            status=429,
        )
    return None


def prepare_direct_fanout_resume(
    run_id: str,
    token: str,
    *,
    include_failed: bool,
    retry_unknown: bool,
    runtime: Any,
    account_auth: Any,
) -> tuple[dict[str, Any] | None, ModelCallError | None]:
    """Rate-limit, check resumability read-only, meter monthly usage, then resume."""
    account, rate_err = rate_limit_direct_fanout(
        token, runtime=runtime, account_auth=account_auth,
    )
    if rate_err is not None:
        return None, rate_err
    if not runtime.fanout_store.can_resume(
        run_id, include_failed=include_failed, retry_unknown=retry_unknown,
    ):
        return None, ModelCallError(
            "configuration",
            "fanout run is not resumable with the selected retry options",
        )
    meter_err = charge_direct_fanout_usage(
        account, runtime=runtime, account_auth=account_auth,
    )
    if meter_err is not None:
        return None, meter_err
    run = runtime.fanout_store.resume_run(
        run_id, include_failed=include_failed, retry_unknown=retry_unknown,
    )
    if run is None:
        return None, ModelCallError(
            "configuration",
            "fanout run is not resumable with the selected retry options",
        )
    return run, None


def synthesis_admit_hook(
    account: dict[str, Any] | None,
    *,
    runtime: Any,
    account_auth: Any,
) -> Callable[[], None] | None:
    """Return an admit callback that charges monthly usage right before generation."""
    if not account:
        return None

    def admit() -> None:
        meter_err = charge_direct_fanout_usage(
            account, runtime=runtime, account_auth=account_auth,
        )
        if meter_err is not None:
            raise meter_err

    return admit


__all__ = [
    "charge_direct_fanout_usage",
    "prepare_direct_fanout_resume",
    "rate_limit_direct_fanout",
    "synthesis_admit_hook",
]
