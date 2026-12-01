"""HTTP long-running control retries must not duplicate work."""

import server
import served_action_receipts
import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle
import sonder_runtime.interfaces.http.serve as serve
from types import SimpleNamespace


def _account(name):
    return {"account": {"username": name, "role": "developer"}}


def _authorized_account(name):
    return {
        "mode": "account",
        "authorized": True,
        "api_key": False,
        "account": {"username": name, "role": "developer"},
    }


def _receipt_store(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "SONDER_SERVED_ACTION_RECEIPTS_DB", str(tmp_path / "receipts.db")
    )
    served_action_receipts.reset_for_tests()


def test_restart_never_replays_a_completed_action(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    sonder_lifecycle.reset_for_tests()
    calls = []
    context = _account("alice")
    action = "workbench\0demo\0/work repair"
    assert serve._idempotent_http_action(
        context, "lost-response", action, lambda: calls.append("run") or "done"
    ) == "done"
    sonder_lifecycle.reset_for_tests()
    replay = serve._idempotent_http_action(
        context, "lost-response", action, lambda: calls.append("replayed") or "bad"
    )
    assert replay.startswith("idempotent action refused: it already completed")
    assert calls == ["run"]
    sonder_lifecycle.reset_for_tests()


def test_interrupted_action_is_uncertain_and_never_replayed(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    sonder_lifecycle.reset_for_tests()
    calls = []
    context = _account("alice")
    action = "natural-work\0demo\0/build"
    key = serve._http_action_idempotency_key(context, "interrupted", action)
    assert served_action_receipts.claim(key) == "claimed"
    sonder_lifecycle.reset_for_tests()
    replay = serve._idempotent_http_action(
        context, "interrupted", action, lambda: calls.append("replayed") or "bad"
    )
    assert replay.startswith("idempotent action refused: it has an uncertain")
    assert calls == []
    sonder_lifecycle.reset_for_tests()


# The owner API key carries developer authority; a full context, as the server builds it.
OWNER_KEY = {"mode": "api-key", "authorized": True, "api_key": True, "account": None}


def test_work_retry_is_idempotent_per_principal_and_exact_action(monkeypatch):
    sonder_lifecycle.reset_for_tests()
    calls = []
    monkeypatch.setattr(
        server, "workbench_agent",
        lambda **kwargs: calls.append(kwargs) or "work complete",
    )

    first = serve._handle_slash(
        "/work inspect and repair", project="demo", context=OWNER_KEY,
        idempotency_key="lost-connection-1",
    )
    retry = serve._handle_slash(
        "/work inspect and repair", project="demo", context=OWNER_KEY,
        idempotency_key="lost-connection-1",
    )
    changed_action = serve._handle_slash(
        "/work inspect and validate", project="demo", context=OWNER_KEY,
        idempotency_key="lost-connection-1",
    )

    assert (first, retry) == ("work complete", "work complete")
    # Reusing the key for a different request is refused, never run as new.
    assert changed_action.startswith("idempotency key reused")
    assert changed_action.code == "IDEMPOTENCY_KEY_REUSED"
    assert len(calls) == 1
    sonder_lifecycle.reset_for_tests()


def test_action_replay_keys_do_not_cross_account_principals():
    sonder_lifecycle.reset_for_tests()
    calls = []
    action = "autopilot\0demo\0/autopilot start inspect"

    assert serve._idempotent_http_action(
        _account("alice"), "same-client-key", action,
        lambda: calls.append("alice") or "alice result",
    ) == "alice result"
    assert serve._idempotent_http_action(
        _account("bob"), "same-client-key", action,
        lambda: calls.append("bob") or "bob result",
    ) == "bob result"
    assert calls == ["alice", "bob"]
    sonder_lifecycle.reset_for_tests()


def test_natural_execution_retry_reuses_only_the_same_caller_action(monkeypatch):
    sonder_lifecycle.reset_for_tests()
    calls = []
    monkeypatch.setattr(
        server, "route_work_request",
        lambda prompt, project="", **_kwargs: calls.append((prompt, project)) or "started",
    )

    assert serve._handle_work_intent(
        "build and test the app", project="demo", authorized=True,
        context=_account("alice"), idempotency_key="natural-retry",
    ) == "started"
    assert serve._handle_work_intent(
        "build and test the app", project="demo", authorized=True,
        context=_account("alice"), idempotency_key="natural-retry",
    ) == "started"
    assert calls == [("build and test the app", "demo")]
    sonder_lifecycle.reset_for_tests()


def test_non_work_chat_does_not_consume_action_replay_cache(monkeypatch):
    calls = []

    class Lifecycle:
        def idempotent(self, *_args):
            calls.append(_args)
            raise AssertionError("ordinary chat must not enter action cache")

    monkeypatch.setattr(sonder_lifecycle, "get", lambda: Lifecycle())

    assert serve._handle_work_intent(
        "tell me a joke", authorized=True, context=_account("alice"),
        idempotency_key="ordinary-chat-key",
    ) is None
    assert calls == []


def _fanout_handler(monkeypatch, run):
    """Small handler double for direct fanout mutation dispatch."""
    sent = []
    handler = SimpleNamespace(
        headers={"Idempotency-Key": "direct-retry"},
        _send_auth_error=lambda: sent.append(("auth", None, None)),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append(
            (payload, status, headers)
        ),
        _fanout_run_for_context=lambda _context, _run_id: (run, None),
    )
    return handler, sent


def test_direct_fanout_synthesis_retry_runs_once_and_binds_model(monkeypatch):
    sonder_lifecycle.reset_for_tests()
    calls = []
    handler, sent = _fanout_handler(monkeypatch, {"id": "fan-1"})
    charges = []
    monkeypatch.setattr(serve.admin_auth, "rate_limit", lambda *_args: (True, ""))
    monkeypatch.setattr(
        serve.admin_auth, "meter_usage",
        lambda _conn, account, tokens: charges.append(account["username"]) or (True, ""),
    )
    monkeypatch.setattr(serve._legacy_runtime(), "_open_db", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        serve._legacy_runtime(), "_fanout_synthesize_run",
        lambda run, model, admit=None: (
            (admit() if admit is not None else None)
            or calls.append((run["id"], model))
            or {"answer": model}
        ),
    )

    for _ in range(2):
        assert serve.Handler._handle_fanout_post(
            handler,
            "/v1/fanout/fan-1/synthesize",
            {"synth_model": "local-a"},
            _authorized_account("alice"),
        )
    assert calls == [("fan-1", "local-a")]
    assert [payload for payload, _status, _headers in sent] == [
        {"answer": "local-a"}, {"answer": "local-a"},
    ]

    assert serve.Handler._handle_fanout_post(
        handler,
        "/v1/fanout/fan-1/synthesize",
        {"synth_model": "local-b"},
        _authorized_account("alice"),
    )
    # Same Idempotency-Key, different model: a key-reuse conflict, not a run.
    assert calls == [("fan-1", "local-a")]
    # The monthly charge is taken inside the guarded action: once, for the run.
    assert charges == ["alice"]
    payload, status, _headers = sent[-1]
    assert status == 422
    assert payload["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    sonder_lifecycle.reset_for_tests()


def test_direct_fanout_resume_and_cancel_retries_do_not_repeat_actions(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    sonder_lifecycle.reset_for_tests()
    calls = []
    handler, _sent = _fanout_handler(monkeypatch, {"id": "fan-2"})
    monkeypatch.setattr(
        serve._legacy_runtime(), "fanout_store",
        SimpleNamespace(
            request_cancel=lambda run_id: calls.append(("cancel", run_id)) or {},
            can_resume=lambda run_id, **kwargs: True,
            resume_run=lambda run_id, **kwargs: calls.append(("resume", run_id, kwargs)) or {},
        ),
    )
    monkeypatch.setattr(serve._legacy_runtime(), "_execute_fanout_run", lambda run_id: calls.append(("execute", run_id)))
    monkeypatch.setattr(serve._legacy_runtime(), "_fanout_receipt", lambda _run_id: {"ok": True})

    for _ in range(2):
        # One Idempotency-Key names one request; each action has its own.
        handler.headers = {"Idempotency-Key": "cancel-retry"}
        assert serve.Handler._handle_fanout_post(
            handler, "/v1/fanout/fan-2/cancel", {}, _authorized_account("alice"),
        )
        handler.headers = {"Idempotency-Key": "resume-retry"}
        assert serve.Handler._handle_fanout_post(
            handler,
            "/v1/fanout/fan-2/resume",
            {"include_failed": True, "retry_unknown": False},
            _authorized_account("alice"),
        )
    assert calls == [
        ("cancel", "fan-2"),
        ("resume", "fan-2", {"include_failed": True, "retry_unknown": False}),
        ("execute", "fan-2"),
    ]
    sonder_lifecycle.reset_for_tests()


def test_expired_completed_receipts_are_evicted_at_claim(monkeypatch, tmp_path):
    """The durable replay window is the TTL; crash evidence never expires."""
    _receipt_store(monkeypatch, tmp_path)
    base = 1_000_000.0
    ttl = served_action_receipts.completed_ttl_seconds()
    assert served_action_receipts.claim("act-k1", now=base) == "claimed"
    served_action_receipts.finish("act-k1", now=base)
    # act-k2 is deliberately left 'started': an interrupted action.
    assert served_action_receipts.claim("act-k2", now=base) == "claimed"
    later = base + ttl + 1
    # A claim past the window prunes the expired completed receipt ...
    assert served_action_receipts.claim("act-k3", now=later) == "claimed"
    # ... so its key is re-admitted rather than refused as a stale replay.
    assert served_action_receipts.claim("act-k1", now=later) == "claimed"
    # Interrupted actions stay fail-closed regardless of age.
    assert served_action_receipts.claim("act-k2", now=later) == "started"


def test_receipt_admission_is_capacity_bounded(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    monkeypatch.setenv("SONDER_SERVED_RECEIPT_LIMIT", "2")
    assert served_action_receipts.claim("cap-k1", owner_scope="ow-a") == "claimed"
    assert served_action_receipts.claim("cap-k2", owner_scope="ow-a") == "claimed"
    rejected = served_action_receipts.claim("cap-k3", owner_scope="ow-a")
    assert rejected == served_action_receipts.REJECTED
    # A rejected key was never inserted, so it stays rejected while full.
    assert served_action_receipts.claim("cap-k3", owner_scope="ow-a") == (
        served_action_receipts.REJECTED
    )
    # Replays of retained receipts are never capacity-rejected.
    assert served_action_receipts.claim("cap-k1", owner_scope="ow-a") == "started"
    served_action_receipts.finish("cap-k1")
    assert served_action_receipts.claim("cap-k1", owner_scope="ow-a") == "completed"


def test_owner_scoped_admission_protects_other_principals(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    monkeypatch.setenv("SONDER_SERVED_RECEIPT_OWNER_LIMIT", "1")
    assert served_action_receipts.claim("own-a1", owner_scope="ow-a") == "claimed"
    assert served_action_receipts.claim("own-a2", owner_scope="ow-a") == (
        served_action_receipts.REJECTED
    )
    # One principal exhausting its budget must not starve another.
    assert served_action_receipts.claim("own-b1", owner_scope="ow-b") == "claimed"


def test_account_receipt_budget_is_per_principal(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    monkeypatch.setenv("SONDER_SERVED_RECEIPT_OWNER_LIMIT", "1")
    sonder_lifecycle.reset_for_tests()
    calls = []
    action = "workbench\0demo\0/work repair"

    assert serve._idempotent_http_action(
        _account("alice"), "a-key-1", action, lambda: calls.append("a1") or "done-a1"
    ) == "done-a1"
    refused = serve._idempotent_http_action(
        _account("alice"), "a-key-2", action, lambda: calls.append("a2") or "done-a2"
    )
    assert refused.startswith("idempotency receipt capacity exhausted")
    # Rejection is backpressure, not degraded execution: nothing ran.
    assert serve._idempotent_http_action(
        _account("bob"), "b-key-1", action, lambda: calls.append("b1") or "done-b1"
    ) == "done-b1"
    assert calls == ["a1", "b1"]
    # The retained receipt still refuses replay after a restart.
    sonder_lifecycle.reset_for_tests()
    replay = serve._idempotent_http_action(
        _account("alice"), "a-key-1", action, lambda: calls.append("bad") or "bad"
    )
    assert replay.startswith("idempotent action refused: it already completed")
    assert calls == ["a1", "b1"]
    sonder_lifecycle.reset_for_tests()


def test_capacity_refusal_is_not_cached_and_can_retry_after_admission(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    monkeypatch.setenv("SONDER_SERVED_RECEIPT_LIMIT", "1")
    sonder_lifecycle.reset_for_tests()
    calls = []
    context = _account("alice")
    action = "workbench\0demo\0/work repair"

    assert serve._idempotent_http_action(
        context, "first", action, lambda: calls.append("first") or "first"
    ) == "first"
    refused = serve._idempotent_http_action(
        context, "retry", action, lambda: calls.append("bad") or "bad"
    )
    assert refused.startswith("idempotency receipt capacity exhausted")
    monkeypatch.setenv("SONDER_SERVED_RECEIPT_LIMIT", "2")
    assert serve._idempotent_http_action(
        context, "retry", action, lambda: calls.append("retry") or "retry"
    ) == "retry"
    assert calls == ["first", "retry"]
    sonder_lifecycle.reset_for_tests()


def test_permission_mode_retry_runs_once_and_binds_requested_mode(monkeypatch):
    # A real auth context (mode "account"): one with no auth mode is held to
    # lowering only (local_open_authority.credential_less fails closed).
    sonder_lifecycle.reset_for_tests()
    calls = []
    sent = []
    handler = SimpleNamespace(
        headers={"Idempotency-Key": "mode-retry"},
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((payload, status)),
    )
    monkeypatch.setattr(
        serve.permission_modes,
        "set_mode_without_escalation",
        lambda wanted: calls.append(wanted),
    )
    monkeypatch.setattr(server, "permission_mode_data", lambda: {"mode": "plan"})

    # A context as ``_auth_context`` builds it: the handler reads its ``mode``
    # (local-open, or a context naming none, may not raise the mode at all).
    auth_ctx = {**_account("alice"), "mode": "account"}
    for _ in range(2):
        serve.Handler._handle_permission_mode_post(
            handler, {"mode": "plan"}, context=auth_ctx,
        )
    serve.Handler._handle_permission_mode_post(
        handler, {"mode": "manual"}, context=auth_ctx,
    )
    assert calls == ["plan"]
    assert sent[:2] == [({"mode": "plan", "can_bypass": False}, 200)] * 2
    payload, status = sent[2]
    assert status == 422
    assert payload["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    sonder_lifecycle.reset_for_tests()


def test_permission_mode_refusal_is_not_reported_as_success(monkeypatch, tmp_path):
    """A completed-before-restart receipt must answer 409, not 200 + old mode."""
    _receipt_store(monkeypatch, tmp_path)
    sonder_lifecycle.reset_for_tests()
    calls, sent = [], []
    handler = SimpleNamespace(
        headers={"Idempotency-Key": "mode-restart"},
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((payload, status)),
    )
    monkeypatch.setattr(serve.permission_modes, "set_mode_without_escalation", lambda wanted: calls.append(wanted))
    monkeypatch.setattr(server, "permission_mode_data", lambda: {"mode": "plan"})
    context = {**_account("alice"), "mode": "account"}
    serve.Handler._handle_permission_mode_post(handler, {"mode": "plan"}, context=context)
    sonder_lifecycle.reset_for_tests()  # a new server process
    serve.Handler._handle_permission_mode_post(handler, {"mode": "plan"}, context=context)
    assert calls == ["plan"]
    assert sent[0] == ({"mode": "plan", "can_bypass": False}, 200)
    payload, status = sent[1]
    assert status == 409
    assert payload["error"]["code"] == "IDEMPOTENT_ACTION_COMPLETED"
    sonder_lifecycle.reset_for_tests()


def test_fanout_resume_and_cancel_refusals_are_not_success(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    sonder_lifecycle.reset_for_tests()
    calls = []
    handler, sent = _fanout_handler(monkeypatch, {"id": "fan-3"})
    monkeypatch.setattr(
        serve._legacy_runtime(), "fanout_store",
        SimpleNamespace(
            request_cancel=lambda run_id: calls.append(("cancel", run_id)) or {},
            resume_run=lambda run_id, **kwargs: calls.append(("resume", run_id)) or {},
        ),
    )
    monkeypatch.setattr(serve._legacy_runtime(), "_execute_fanout_run", lambda run_id: None)
    monkeypatch.setattr(serve._legacy_runtime(), "_fanout_receipt", lambda _run_id: {"ok": True})
    context = _authorized_account("alice")
    # An interrupted earlier process left both receipts uncertain.
    for action in ("cancel", "resume\0include_failed=0\0retry_unknown=0"):
        key = serve._http_action_idempotency_key(
            context, "direct-retry", "fanout\0fan-3\0%s" % action,
        )
        assert served_action_receipts.claim(key) == "claimed"
    serve.Handler._handle_fanout_post(handler, "/v1/fanout/fan-3/cancel", {}, context)
    serve.Handler._handle_fanout_post(handler, "/v1/fanout/fan-3/resume", {}, context)
    assert calls == []
    assert [(p["error"]["code"], status) for p, status, _h in sent] == [
        ("IDEMPOTENT_ACTION_UNCERTAIN", 409), ("IDEMPOTENT_ACTION_UNCERTAIN", 409),
    ]
    sonder_lifecycle.reset_for_tests()


def test_receipt_store_refuses_key_reuse_for_a_different_request(monkeypatch, tmp_path):
    _receipt_store(monkeypatch, tmp_path)
    assert served_action_receipts.claim(
        "act-a", binding_key="bind-1", action_digest="d-a") == "claimed"
    assert served_action_receipts.claim(
        "act-b", binding_key="bind-1", action_digest="d-b") == served_action_receipts.CONFLICT
    # The original request still replays by its own receipt.
    assert served_action_receipts.claim(
        "act-a", binding_key="bind-1", action_digest="d-a") == "started"
    # Another principal's binding is independent.
    assert served_action_receipts.claim(
        "act-c", binding_key="bind-2", action_digest="d-b") == "claimed"
