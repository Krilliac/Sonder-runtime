"""Regression tests for error redaction in catalogued HTTP slash-tool replies."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from sonder_runtime.interfaces.http.facades import slash_helpers


def _stub_serve_mod(logged: list[tuple[str, bool]]):
    return SimpleNamespace(
        _http_tool_refusal=lambda *a, **k: "",
        _loop_global_operation_refusal=lambda *a, **k: "",
        _task_account_scope=lambda _ctx: None,
        _account_task_boundary_refusal=lambda *a, **k: "",
        _served_control_guard_for=lambda _ctx: None,
        _SCOPED_TASK_TOOLS=frozenset(),
        _narrate_http_command=lambda _tool, _kwargs, fn, _ctx: fn(),
        _serve_logger=SimpleNamespace(
            error=lambda msg, exc_info=False: logged.append((msg, bool(exc_info))),
        ),
        command_catalog=SimpleNamespace(by_name=lambda _name: None),
        server=SimpleNamespace(
            served_project_refusal=lambda _v: "",
        ),
        sonder_lifecycle=SimpleNamespace(
            current_context=lambda: None,
            new_correlation_id=lambda: "corr-test-123",
        ),
    )


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("sqlite3 error on C:\\secret\\host\\memory.db"),
        TypeError("internal_helper() got unexpected kwarg '/etc/private/key'"),
    ],
)
def test_hosted_context_redacts_exception_class_and_message(exc):
    logged: list[tuple[str, bool]] = []
    serve_mod = _stub_serve_mod(logged)
    hosted_ctx = {"mode": "hosted-bearer", "account_id": "acct-1", "correlation_id": "req-abc-99"}

    def broken_handler(**_kwargs):
        raise exc

    reply = slash_helpers.run_catalogued_tool_gated(
        serve_mod,
        "/status",
        "status",
        {},
        broken_handler,
        state=SimpleNamespace(token=""),
        context=hosted_ctx,
    )

    assert reply == "status failed (correlation id req-abc-99)"
    assert type(exc).__name__ not in reply
    assert str(exc) not in reply
    assert len(logged) == 1
    assert "req-abc-99" in logged[0][0]
    assert logged[0][1] is True


def test_local_open_context_preserves_detailed_error_messages():
    logged: list[tuple[str, bool]] = []
    serve_mod = _stub_serve_mod(logged)
    local_ctx = {"mode": "local-open"}

    def raise_runtime(**_kwargs):
        raise ValueError("bad local config")

    def raise_type(**_kwargs):
        raise TypeError("missing required arg 'x'")

    runtime_reply = slash_helpers.run_catalogued_tool_gated(
        serve_mod, "/status", "status", {}, raise_runtime,
        state=SimpleNamespace(token=""), context=local_ctx,
    )
    assert runtime_reply == "status failed: ValueError: bad local config"

    type_reply = slash_helpers.run_catalogued_tool_gated(
        serve_mod, "/status", "status", {}, raise_type,
        state=SimpleNamespace(token=""), context=local_ctx,
    )
    assert type_reply == "status: missing required arg 'x'"
