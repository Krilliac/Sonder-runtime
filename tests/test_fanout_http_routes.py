"""Tests for rate limiting and SaaS usage metering on fanout HTTP POST routes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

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
        _fanout_synthesize_run=lambda run, synth_model, admit=None: (
            (admit() if admit is not None else None)
            or calls.append(("synthesize", run["id"], synth_model))
            or {"run_id": run["id"], "answer": "synthesized"}
        ),
        fanout_store=SimpleNamespace(
            request_cancel=lambda run_id: calls.append(("cancel", run_id)) or {},
            can_resume=lambda run_id, **kw: calls.append(("can_resume", run_id, kw)) or True,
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
    # One connection for the rate-limit unit, one for the in-guard charge.
    assert closed == [True, True]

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
        ("can_resume", "run-2", {"include_failed": True, "retry_unknown": False}),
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
        ("can_resume", "run-3", {"include_failed": True, "retry_unknown": False}),
        ("meter_usage", "dev1", 500),
        ("resume_run", "run-3", {"include_failed": True, "retry_unknown": False}),
        ("execute", "run-3"),
    ]


# --- the monthly charge is taken once, inside the replay guard -------------


class _ConfigurationError(_FakeModelCallError):
    status = None
    kind = "configuration"
    detail = "fanout synthesis requires at least two complete answers"


def _charge_env(*, resumable=True, synth_error=None, meter_result=(True, "")):
    """A fanout env whose doubles record every charge and precondition check."""
    handler, runtime, account_auth, context, sent, calls, closed = _make_fanout_env(
        meter_result=meter_result,
    )

    def synthesize(run, synth_model, admit=None):
        calls.append(("synthesis_preconditions", run["id"], synth_model))
        if synth_error is not None:
            raise synth_error
        if admit is not None:
            admit()
        calls.append(("synthesize", run["id"], synth_model))
        return {"run_id": run["id"], "answer": "synthesized"}

    runtime._fanout_synthesize_run = synthesize
    runtime.fanout_store = SimpleNamespace(
        request_cancel=lambda run_id: calls.append(("cancel", run_id)) or {},
        can_resume=lambda run_id, **kw: calls.append(("can_resume", run_id, kw)) or resumable,
        resume_run=lambda run_id, **kw: (
            calls.append(("resume_run", run_id, kw)) or ({"id": run_id} if resumable else None)
        ),
    )
    return handler, runtime, account_auth, context, sent, calls, closed


def _caching_replay_guard():
    """The replay guard's contract: a repeated (key, action) never reruns its factory."""
    results: dict = {}

    def idempotent(_ctx, key, action, factory):
        if not key:
            return factory()
        if (key, action) not in results:
            results[(key, action)] = factory()
        return results[(key, action)]

    return idempotent


def _dispatch_keyed(handler, path, req, context, runtime, account_auth, guard, key):
    handler.headers = {"Idempotency-Key": key}
    return fanout.serve_post(
        handler, path, req, context, runtime=runtime, account_auth=account_auth,
        idempotent_http_action=guard,
        send_idempotency_refusal=lambda _h, _res: False,
    )


def _meter_calls(calls):
    return [call for call in calls if call[0] == "meter_usage"]


def test_replayed_synthesize_key_charges_monthly_usage_once():
    handler, runtime, account_auth, context, sent, calls, _ = _charge_env()
    guard = _caching_replay_guard()
    for _ in range(2):
        assert _dispatch_keyed(
            handler, "/v1/fanout/run-1/synthesize", {"synth_model": "code"},
            context, runtime, account_auth, guard, "synth-retry",
        ) is True
    assert [status for status, _payload, _headers in sent] == [200, 200]
    assert sent[0][1] == sent[1][1] == {"run_id": "run-1", "answer": "synthesized"}
    assert _meter_calls(calls) == [("meter_usage", "dev1", 500)]
    assert [call for call in calls if call[0] == "synthesize"] == [("synthesize", "run-1", "code")]


def test_replayed_resume_key_charges_monthly_usage_once():
    handler, runtime, account_auth, context, sent, calls, _ = _charge_env()
    guard = _caching_replay_guard()
    for _ in range(2):
        assert _dispatch_keyed(
            handler, "/v1/fanout/run-2/resume", {"include_failed": True},
            context, runtime, account_auth, guard, "resume-retry",
        ) is True
    assert [status for status, _payload, _headers in sent] == [200, 200]
    assert _meter_calls(calls) == [("meter_usage", "dev1", 500)]
    assert [call for call in calls if call[0] == "execute"] == [("execute", "run-2")]


def test_non_resumable_resume_is_not_charged():
    handler, runtime, account_auth, context, sent, calls, _ = _charge_env(resumable=False)
    assert _dispatch(
        handler, "/v1/fanout/run-3/resume", {"include_failed": True},
        context, runtime, account_auth,
    ) is True
    assert sent[-1][0] == 400
    assert sent[-1][1]["error"]["type"] == "invalid_request"
    assert _meter_calls(calls) == []
    assert [call for call in calls if call[0] in ("resume_run", "execute")] == []


def test_configuration_rejected_synthesize_is_not_charged():
    handler, runtime, account_auth, context, sent, calls, _ = _charge_env(
        synth_error=_ConfigurationError(),
    )
    assert _dispatch(
        handler, "/v1/fanout/run-4/synthesize", {"synth_model": "code"},
        context, runtime, account_auth,
    ) is True
    assert sent[-1][0] == 400
    assert sent[-1][1] == {
        "error": {
            "message": "fanout synthesis requires at least two complete answers",
            "type": "invalid_request_error",
        }
    }
    assert _meter_calls(calls) == []


def test_resume_meter_refusal_leaves_the_run_untouched():
    handler, runtime, account_auth, context, sent, calls, _ = _charge_env(
        meter_result=(False, "monthly token limit exceeded for tier free"),
    )
    assert _dispatch(
        handler, "/v1/fanout/run-5/resume", {"include_failed": True},
        context, runtime, account_auth,
    ) is True
    assert sent[-1][0] == 429
    assert sent[-1][1] == {
        "error": {
            "message": "monthly token limit exceeded for tier free",
            "type": "rate_limit",
        }
    }
    assert [call for call in calls if call[0] in ("resume_run", "execute")] == []


def test_replayed_synthesize_through_the_served_replay_guard_charges_once(monkeypatch, tmp_path):
    """The real Handler route, idempotency stack and durable receipts: one charge per key."""
    import served_action_receipts
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle
    import sonder_runtime.interfaces.http.serve as serve

    monkeypatch.setenv("SONDER_SERVED_ACTION_RECEIPTS_DB", str(tmp_path / "receipts.db"))
    served_action_receipts.reset_for_tests()
    sonder_lifecycle.reset_for_tests()
    charges: list[str] = []
    generations: list[str] = []
    sent: list[tuple[int, dict]] = []
    monkeypatch.setattr(serve.admin_auth, "rate_limit", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(
        serve.admin_auth, "meter_usage",
        lambda _conn, account, tokens: charges.append(account["username"]) or (True, ""),
    )
    runtime = serve._legacy_runtime()
    monkeypatch.setattr(runtime, "_open_db", lambda: SimpleNamespace(close=lambda: None))

    def synthesize(run, synth_model, admit=None):
        if admit is not None:
            admit()
        generations.append(synth_model)
        return {"run_id": run["id"], "answer": synth_model}

    monkeypatch.setattr(runtime, "_fanout_synthesize_run", synthesize)
    handler = SimpleNamespace(
        headers={"Idempotency-Key": "lost-response"},
        _send_auth_error=lambda: sent.append((401, {})),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((status, payload)),
        _fanout_run_for_context=lambda _context, run_id: ({"id": run_id}, None),
    )
    context = {
        "mode": "account", "authorized": True, "api_key": False,
        "account": {"username": "alice", "role": "developer", "tier": "free"},
    }
    try:
        for _ in range(2):
            assert serve.Handler._handle_fanout_post(
                handler, "/v1/fanout/fan-9/synthesize", {"synth_model": "local-a"}, context,
            )
    finally:
        sonder_lifecycle.reset_for_tests()
    assert [status for status, _payload in sent] == [200, 200]
    assert generations == ["local-a"]
    assert charges == ["alice"]


def test_store_can_resume_agrees_with_resume_run_without_mutating(monkeypatch, tmp_path):
    import os

    from sonder_runtime.adapters.persistence import fanout_store

    monkeypatch.setattr(fanout_store, "database_path", lambda: str(tmp_path / "fanout.db"))
    fanout_store.reset_schema_cache_for_tests()
    run = fanout_store.create_run("private prompt", ["local:a"], scope="local")
    # A queued (non-terminal) run is never resumable.
    assert fanout_store.can_resume(run["id"]) is False
    assert fanout_store.can_resume("fan-missing") is False
    owner = "worker"
    assert fanout_store.claim_run(run["id"], owner, owner_pid=os.getpid())
    assert fanout_store.claim_next_result(run["id"], owner, owner_pid=os.getpid())
    assert fanout_store.mark_result_dispatched(run["id"], "local:a", owner)
    assert fanout_store.request_cancel(run["id"])["status"] == "cancelled"
    before = fanout_store.list_results(run["id"], include_answers=False)

    # Only an explicit retry_unknown opt-in may replay a possibly dispatched call.
    assert fanout_store.can_resume(run["id"]) is False
    assert fanout_store.can_resume(run["id"], include_failed=True) is False
    assert fanout_store.can_resume(run["id"], retry_unknown=True) is True
    assert fanout_store.list_results(run["id"], include_answers=False) == before
    assert fanout_store.get_run(run["id"])["status"] == "cancelled"

    assert fanout_store.resume_run(run["id"]) is None
    assert fanout_store.resume_run(run["id"], retry_unknown=True) is not None
    # Requeued: no longer terminal, so not resumable again.
    assert fanout_store.can_resume(run["id"], retry_unknown=True) is False
    fanout_store.reset_schema_cache_for_tests()


def test_runtime_synthesis_admits_only_after_every_configuration_precondition(monkeypatch):
    import server

    order: list[str] = []
    monkeypatch.setattr(server, "_fanout_synthesis_model", lambda sel: order.append("model") or "local-a")
    monkeypatch.setattr(
        server, "_fanout_synthesis_sources",
        lambda run: order.append("sources") or ("bundle", ["h1", "h2"]),
    )
    monkeypatch.setattr(
        server, "_fanout_synthesis_prompt",
        lambda bundle, model: order.append("context_fit") or ("prompt", 4096),
    )
    monkeypatch.setattr(
        server, "_fanout_synthesis_generate",
        lambda model, bundle: order.append("generate") or "answer",
    )
    result = server._fanout_synthesize_run(
        {"id": "fan-1"}, "local-a", admit=lambda: order.append("admit"),
    )
    assert result["answer"] == "answer"
    assert order == ["model", "sources", "context_fit", "admit", "generate"]

    # A source that does not fit the local context is a configuration error
    # raised before the admit hook: never charged.
    order.clear()

    def too_large(_bundle, _model):
        order.append("context_fit")
        raise server.ModelCallError("configuration", "fanout synthesis source exceeds configured local context")

    monkeypatch.setattr(server, "_fanout_synthesis_prompt", too_large)
    with pytest.raises(server.ModelCallError):
        server._fanout_synthesize_run(
            {"id": "fan-1"}, "local-a", admit=lambda: order.append("admit"),
        )
    assert order == ["model", "sources", "context_fit"]

    # An admit refusal stops generation.
    order.clear()
    monkeypatch.setattr(
        server, "_fanout_synthesis_prompt",
        lambda bundle, model: order.append("context_fit") or ("prompt", 4096),
    )

    def refuse():
        order.append("admit")
        raise RuntimeError("refused")

    with pytest.raises(RuntimeError, match="refused"):
        server._fanout_synthesize_run({"id": "fan-1"}, "local-a", admit=refuse)
    assert order == ["model", "sources", "context_fit", "admit"]


@pytest.mark.parametrize("action", ["synthesize", "resume"])
def test_fanout_meter_refusal_is_not_stored_under_idempotency_key_across_restart(
    monkeypatch, tmp_path, action,
):
    """A meter refusal must release the Idempotency-Key so a post-restart retry runs (not 409)."""
    import served_action_receipts
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle
    import sonder_runtime.interfaces.http.serve as serve

    monkeypatch.setenv("SONDER_SERVED_ACTION_RECEIPTS_DB", str(tmp_path / "receipts.db"))
    served_action_receipts.reset_for_tests()
    sonder_lifecycle.reset_for_tests()

    meter_allow = [False]
    meter_calls: list[str] = []
    work_calls: list[str] = []
    sent: list[tuple[int, dict]] = []

    monkeypatch.setattr(serve.admin_auth, "rate_limit", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(
        serve.admin_auth,
        "meter_usage",
        lambda _conn, account, _tokens: (
            meter_calls.append(account["username"])
            or ((True, "") if meter_allow[0] else (False, "monthly token limit exceeded"))
        ),
    )
    runtime = serve._legacy_runtime()
    monkeypatch.setattr(runtime, "_open_db", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        runtime,
        "_fanout_synthesize_run",
        lambda run, synth_model, admit=None: (
            (admit() if admit is not None else None)
            or work_calls.append("synthesize")
            or {"run_id": run["id"], "answer": synth_model}
        ),
    )
    monkeypatch.setattr(
        runtime,
        "fanout_store",
        SimpleNamespace(
            can_resume=lambda _run_id, **_kw: True,
            resume_run=lambda run_id, **_kw: work_calls.append("resume") or {"id": run_id},
        ),
    )
    monkeypatch.setattr(runtime, "_execute_fanout_run", lambda _run_id: work_calls.append("execute"))
    monkeypatch.setattr(runtime, "_fanout_receipt", lambda run_id: {"run_id": run_id, "status": "ok"})

    handler = SimpleNamespace(
        headers={"Idempotency-Key": f"meter-refusal-{action}"},
        _send_auth_error=lambda: sent.append((401, {})),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((status, payload)),
        _fanout_run_for_context=lambda _context, run_id: ({"id": run_id}, None),
    )
    context = {
        "mode": "account",
        "authorized": True,
        "api_key": False,
        "account": {"username": "alice", "role": "developer", "tier": "free"},
    }
    path = f"/v1/fanout/fan-10/{action}"
    body = {"synth_model": "local-a"} if action == "synthesize" else {"include_failed": True}

    try:
        # 1. Refused by monthly meter -> 429, no work performed.
        assert serve.Handler._handle_fanout_post(handler, path, body, context)
        assert sent[-1][0] == 429
        assert work_calls == []

        # 2. Simulate server restart (in-memory lifecycle cache cleared).
        sonder_lifecycle.reset_for_tests()
        meter_allow[0] = True

        # 3. Retry with the SAME Idempotency-Key -> must succeed (200), NOT 409.
        assert serve.Handler._handle_fanout_post(handler, path, body, context)
        assert sent[-1][0] == 200
        assert len(work_calls) >= 1

        # 4. After completion + restart, same Idempotency-Key still fails closed with 409.
        sonder_lifecycle.reset_for_tests()
        assert serve.Handler._handle_fanout_post(handler, path, body, context)
        assert sent[-1][0] == 409
        assert sent[-1][1]["error"]["code"] == "IDEMPOTENT_ACTION_COMPLETED"
    finally:
        sonder_lifecycle.reset_for_tests()
        served_action_receipts.reset_for_tests()
