"""Tests for rate limiting and SaaS usage metering on fanout HTTP POST routes."""
from __future__ import annotations

from types import SimpleNamespace

from sonder_runtime.interfaces.http.facades import fanout


class _FakeModelCallError(Exception):
    status = 502
    kind = "backend"
    detail = "backend error"
    retry_after_seconds = None


def _make_fanout_env(*, rate_result=(True, ""), meter_result=(True, "")):
    sent: list[tuple[int, dict, object]] = []
    calls: list[tuple] = []
    closed: list[bool] = []

    handler = SimpleNamespace(
        headers={},
        _send_auth_error=lambda: sent.append((401, {"error": "unauth"}, None)),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append(
            (status, payload, headers)
        ),
        _fanout_run_for_context=lambda _ctx, run_id: ({"id": run_id}, None),
    )
    runtime = SimpleNamespace(
        ModelCallError=_FakeModelCallError,
        _open_db=lambda: SimpleNamespace(close=lambda: closed.append(True)),
        _fanout_synthesize_run=lambda run, synth_model: (
            calls.append(("synthesize", run["id"], synth_model))
            or {"run_id": run["id"], "answer": "synthesized"}
        ),
        fanout_store=SimpleNamespace(
            request_cancel=lambda run_id: calls.append(("cancel", run_id)) or {},
            resume_run=lambda run_id, **kw: calls.append(("resume_run", run_id, kw)) or {"id": run_id},
        ),
        _execute_fanout_run=lambda run_id: calls.append(("execute", run_id)),
        _fanout_receipt=lambda run_id: {"run_id": run_id, "status": "completed"},
    )
    account_auth = SimpleNamespace(
        CHAT_REQUEST_TOKEN_ESTIMATE=500,
        rate_limit=lambda _conn, account: (
            calls.append(("rate_limit", account["username"])) or rate_result
        ),
        meter_usage=lambda _conn, account, tokens: (
            calls.append(("meter_usage", account["username"], tokens)) or meter_result
        ),
    )
    context = {
        "authorized": True,
        "mode": "account",
        "api_key": False,
        "account": {"username": "dev1", "role": "developer", "tier": "free"},
    }
    return handler, runtime, account_auth, context, sent, calls, closed


def _dispatch(handler, path, req, context, runtime, account_auth):
    return fanout.serve_post(
        handler,
        path,
        req,
        context,
        runtime=runtime,
        account_auth=account_auth,
        idempotent_http_action=lambda _ctx, _key, _act, factory: factory(),
        send_idempotency_refusal=lambda _h, _res: False,
    )


def test_fanout_synthesize_charges_meter_usage_and_refuses_when_cap_exceeded():
    handler, runtime, account_auth, context, sent, calls, closed = _make_fanout_env()
    assert _dispatch(
        handler,
        "/v1/fanout/run-1/synthesize",
        {"synth_model": "code"},
        context,
        runtime,
        account_auth,
    ) is True
    assert sent[-1][0] == 200
    assert calls == [
        ("rate_limit", "dev1"),
        ("meter_usage", "dev1", 500),
        ("synthesize", "run-1", "code"),
    ]
    assert closed == [True]

    # Refused when monthly SaaS meter_usage returns False.
    handler2, runtime2, account_auth2, context2, sent2, calls2, _ = _make_fanout_env(
        meter_result=(False, "monthly token limit exceeded for tier free")
    )
    assert _dispatch(
        handler2,
        "/v1/fanout/run-1/synthesize",
        {"synth_model": "code"},
        context2,
        runtime2,
        account_auth2,
    ) is True
    assert sent2[-1][0] == 429
    assert sent2[-1][1] == {
        "error": {
            "message": "monthly token limit exceeded for tier free",
            "type": "rate_limit",
        }
    }
    assert calls2 == [
        ("rate_limit", "dev1"),
        ("meter_usage", "dev1", 500),
    ]


def test_fanout_resume_refused_when_rate_limit_returns_false():
    handler, runtime, account_auth, context, sent, calls, _ = _make_fanout_env(
        rate_result=(False, "rate limit exceeded for tier free (120/min)")
    )
    assert _dispatch(
        handler,
        "/v1/fanout/run-2/resume",
        {"include_failed": True},
        context,
        runtime,
        account_auth,
    ) is True
    assert sent[-1][0] == 429
    assert sent[-1][1] == {
        "error": {
            "message": "rate limit exceeded for tier free (120/min)",
            "type": "rate_limit",
        }
    }
    assert calls == [("rate_limit", "dev1")]


def test_fanout_resume_refused_when_meter_usage_returns_false():
    handler, runtime, account_auth, context, sent, calls, _ = _make_fanout_env(
        meter_result=(False, "monthly token limit exceeded for tier free")
    )
    assert _dispatch(
        handler,
        "/v1/fanout/run-2/resume",
        {"include_failed": True},
        context,
        runtime,
        account_auth,
    ) is True
    assert sent[-1][0] == 429
    assert sent[-1][1] == {
        "error": {
            "message": "monthly token limit exceeded for tier free",
            "type": "rate_limit",
        }
    }
    assert calls == [
        ("rate_limit", "dev1"),
        ("meter_usage", "dev1", 500),
    ]


def test_fanout_resume_charges_meter_usage_only_after_boolean_validation():
    handler, runtime, account_auth, context, sent, calls, _ = _make_fanout_env()
    # Invalid boolean rejected with 400 before rate_limit or meter_usage.
    assert _dispatch(
        handler,
        "/v1/fanout/run-3/resume",
        {"include_failed": "yes"},
        context,
        runtime,
        account_auth,
    ) is True
    assert sent[-1][0] == 400
    assert calls == []

    # Valid resume enforces rate_limit + meter_usage before _execute_fanout_run.
    assert _dispatch(
        handler,
        "/v1/fanout/run-3/resume",
        {"include_failed": True, "retry_unknown": False},
        context,
        runtime,
        account_auth,
    ) is True
    assert sent[-1][0] == 200
    assert calls == [
        ("rate_limit", "dev1"),
        ("meter_usage", "dev1", 500),
        ("resume_run", "run-3", {"include_failed": True, "retry_unknown": False}),
        ("execute", "run-3"),
    ]
