"""Web-chat fleet lane: hosted accounts, honest outcomes, sizing, retries, replay.

Regression for chat ``chat-1796036805819000``: a signed-in web user with a
project asked to "spawn agents"; the host acknowledged a fleet of 48 agents on
1 worker slot, then refused ``/master_orchestrate`` for the account scope,
recorded the refusal as ``returned`` and narrated "Agent complete".  "try
again" then went to tool-less chat, which copied the acknowledgement and
invented a work-run id.
"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

import server
from sonder_runtime.adapters.execution import effect_fence
from sonder_runtime.adapters.persistence import http_work_runs, session_repository
from sonder_runtime.adapters.web import lifecycle as sonder_lifecycle
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.interfaces.http import serve, work_runs
from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread

LOCAL = {"mode": "local-open", "authorized": True}
ALICE = {"mode": "account", "authorized": True, "api_key": False,
         "account": {"username": "alice", "role": "developer"}}
FLEET_PROMPT = "spawn agents to make a html 3d game"
REFUSAL = (
    "refused /master_orchestrate: account-scoped task state is not available for "
    "this autonomous tool; use the scoped task/checklist commands."
)
# The visible assistant text the web client kept for the reported lane turn.
LIVE_LANE_TURN = (
    "I will work on: spawn agents to make a html 3d game. Mode: a fleet of 48 agents "
    "on 1 worker slots. Where: project http-project-01ad8da7c82b72920a9f6b2522eaba61 "
    "(folder resolved by the lane); tier code; host sonder_inference 127.0.0.1:11437. "
    "Why: explicit fleet or parallel-agent request. watch GET /v1/work-runs/"
    "wr-fbf1b10652354ee4bb42f56a91db2f4d; cancel with POST /v1/work-runs/"
    "wr-fbf1b10652354ee4bb42f56a91db2f4d/cancel.\n\n"
    "Agent complete. Result: see the recorded result. No changed file path recorded. "
    "Validation: no validation receipt recorded.\n\n"
    "sonder execution decision\n  mode: hardware-bounded fleet\n  source: explicit host cue\n"
    "  reason: explicit fleet or parallel-agent request\n"
    "  boundary: local tiers and existing host permissions, roots, and budgets\n\n" + REFUSAL
)
FABRICATED_ID = "wr-a20965f5e7a74405bd2379b45e075b1c"


@pytest.fixture
def work_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_HTTP_WORK_RUNS_DB", str(tmp_path / "runs.db"))
    http_work_runs.reset_for_tests()
    repository = session_repository.SQLiteSessionRepository(tmp_path / "sessions.sqlite")
    monkeypatch.setattr(
        bootstrap_app, "default_app",
        lambda: SimpleNamespace(session_repository=lambda: repository),
    )
    sonder_lifecycle.reset_for_tests()
    runner = work_runs.WorkRunner(
        store=http_work_runs, effects=effect_fence, wait_seconds=1, budget_seconds=60,
        max_running=1, thread_factory=owned_runtime_thread,
    )
    monkeypatch.setattr(serve, "_WORK_RUNNER", runner)
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    runner.repository = repository
    yield runner
    sonder_lifecycle.reset_for_tests()
    http_work_runs.reset_for_tests()


def _work(prompt, context, session="s-1", project="demo"):
    return serve._handle_work_intent(
        prompt, project=project, authorized=True, context=context,
        session_id=session, session_ref=session, correlation_id="c-1",
        with_receipt=True, record_transcript=True,
    )


def _wait_finished(run_id, context):
    principal = serve._state_principal(context)
    end = time.monotonic() + 15
    while time.monotonic() < end:
        record = serve._WORK_RUNNER.get(run_id, principal)
        if record and record["status"] != "running":
            return record
        time.sleep(0.02)
    raise AssertionError("work run did not finish")


def _events(repository, session):
    return [(event.event_type, dict(event.payload)) for event in repository.read_range(session)]


def _get_run(run_id, context):
    sent = []
    handler = SimpleNamespace(
        _send_auth_error=lambda: sent.append(({}, 401)),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((payload, status)),
        _request_auth_context=lambda: context,
    )
    assert serve.Handler._handle_work_run_request(handler, "GET", "/v1/work-runs/" + run_id)
    payload, status = sent[-1]
    assert status == 200, payload
    return payload


# 1. A hosted account's fleet request ------------------------------------------

def test_hosted_account_fleet_request_runs_as_scoped_autopilot_instead_of_a_refused_fleet(
    work_env, monkeypatch,
):
    fleet_calls, autopilot_calls = [], []
    monkeypatch.setattr(server, "master_orchestrate", lambda **kw: fleet_calls.append(kw) or "fleet")
    monkeypatch.setattr(
        server.autopilot_store, "snapshot",
        lambda *, include_finished=False, limit=20, request_owner=None: {"runs": []},
    )
    monkeypatch.setattr(
        server, "_autopilot_start",
        lambda **kw: autopilot_calls.append(kw) or "Autopilot run ap-1 started; planning tasks.",
    )

    result = _work(FLEET_PROMPT, ALICE)

    # The acknowledgement is honest before admission: no fleet is promised.
    assert result.status == "running"
    assert "a fleet of" not in result.acknowledgement
    assert "Mode: autopilot" in result.acknowledgement
    assert "operator-only" in result.acknowledgement
    record = _wait_finished(result.work_run_id, ALICE)
    assert record["status"] == "returned"
    assert "refused" not in record["output"].lower()
    assert "Autopilot run ap-1 started" in record["output"]
    assert "persistent Autopilot" in record["output"]
    # The fleet never ran; Autopilot ran under Alice's own task scope.
    assert fleet_calls == []
    assert len(autopilot_calls) == 1
    assert autopilot_calls[0]["request_owner"] == serve._task_account_scope(ALICE)
    assert autopilot_calls[0]["objective"] == FLEET_PROMPT
    admitted = [p for kind, p in _events(work_env.repository, "s-1") if kind == "chat.work.admitted"]
    assert [p["requested_mode"] for p in admitted] == ["autopilot"]


def test_hosted_explicit_worker_count_also_falls_back_before_admission(work_env, monkeypatch):
    monkeypatch.setattr(server, "master_orchestrate", lambda **kw: pytest.fail("fleet ran"))
    monkeypatch.setattr(
        server.autopilot_store, "snapshot",
        lambda *, include_finished=False, limit=20, request_owner=None: {"runs": []},
    )
    started = []
    monkeypatch.setattr(server, "_autopilot_start", lambda **kw: started.append(kw) or "started")

    result = _work("Use 4 workers to build the Flutter app.", ALICE)

    assert "a fleet of" not in result.acknowledgement
    assert "Mode: autopilot" in result.acknowledgement
    _wait_finished(result.work_run_id, ALICE)
    assert started and started[0]["request_owner"] == serve._task_account_scope(ALICE)


def test_hosted_autopilot_fallback_keeps_project_roots_enforced(work_env, monkeypatch, tmp_path):
    outside = tmp_path / "outside-root"
    outside.mkdir()
    monkeypatch.setattr(server.file_ops, "inside_allowed_roots", lambda _path: False)
    monkeypatch.setattr(
        server.autopilot_store, "snapshot",
        lambda *, include_finished=False, limit=20, request_owner=None: {"runs": []},
    )
    monkeypatch.setattr(server, "_autopilot_start", lambda **kw: pytest.fail("escaped the roots"))

    result = _work(FLEET_PROMPT, ALICE, project=str(outside))

    record = _wait_finished(result.work_run_id, ALICE)
    assert record["status"] == "refused"


# 2. A refused lane is recorded and narrated as refused ------------------------

def test_lane_refusal_behind_the_route_header_is_recorded_refused_not_agent_complete(
    work_env, monkeypatch,
):
    monkeypatch.setattr(server, "master_orchestrate", lambda **kw: REFUSAL)

    result = _work(FLEET_PROMPT, LOCAL)
    record = _wait_finished(result.work_run_id, LOCAL)

    assert record["output"].startswith("sonder execution decision")
    assert record["status"] == "refused"
    assert record["result_receipt"]["status"] == "refused"
    events = _events(work_env.repository, "s-1")
    kinds = [kind for kind, _ in events]
    assert "chat.work.refused" in kinds and "chat.work.returned" not in kinds
    [response] = [p for kind, p in events if kind == "model.response"]
    assert response["status"] == "refused"
    shown = _get_run(result.work_run_id, LOCAL)
    assert shown["status"] == "refused"
    assert "Agent complete" not in shown["final_summary"]
    assert shown["final_summary"].startswith("Work refused; the lane did not complete.")
    assert "refused /master_orchestrate" in shown["final_summary"]
    assert not any("Agent complete" in row["text"] for row in shown["progress"])


def test_lane_error_behind_the_route_header_is_recorded_failed(work_env, monkeypatch):
    monkeypatch.setattr(
        server, "master_orchestrate",
        lambda **kw: "ERROR: invalid fleet objective contract: missing field",
    )
    result = _work(FLEET_PROMPT, LOCAL)
    assert _wait_finished(result.work_run_id, LOCAL)["status"] == "failed"


# 3. Fleet sizing in the acknowledgement ----------------------------------------

def test_fleet_acknowledgement_counts_the_queued_default_breadth_not_the_ceiling(
    work_env, monkeypatch,
):
    orchestrator = server.master_orchestrator
    monkeypatch.setattr(orchestrator, "max_agents", lambda: 48)

    def capacity(requested_agents=None, worker_cap=None):
        requested = orchestrator.clamp_agent_count(
            requested_agents, default=48 if requested_agents is None else 3,
        )
        return {"worker_slots": 1, "requested_agents": requested}

    monkeypatch.setattr(orchestrator, "capacity", capacity)
    monkeypatch.setattr(server, "master_orchestrate", lambda **kw: "Fleet queued.")

    result = _work(FLEET_PROMPT, LOCAL)

    queued = orchestrator.fleet_agent_count(0)
    assert queued == 3  # min(max_agents, max(3, 2 * worker_slots)) on one slot
    assert "a fleet of %d agents on 1 worker slots" % queued in result.acknowledgement
    assert "48 agents" not in result.acknowledgement
    _wait_finished(result.work_run_id, LOCAL)


# 4/5. Pure follow-up helpers ------------------------------------------------------

def test_lane_turn_replays_as_a_marked_host_record_without_the_acknowledgement():
    from sonder_runtime.application.chat import lane_followups

    record = lane_followups.host_lane_record(LIVE_LANE_TURN)
    assert record.startswith(lane_followups.HOST_RECORD_MARKER)
    assert "I will work on" not in record
    assert "wr-" not in record and "/v1/work-runs" not in record
    assert "Agent complete" not in record
    assert REFUSAL in record
    assert lane_followups.host_lane_record("An ordinary answer.") is None
    history = [{"role": "user", "content": FLEET_PROMPT},
               {"role": "assistant", "content": LIVE_LANE_TURN}]
    assert lane_followups.mark_lane_records(history)[1]["content"] == record
    assert lane_followups.mark_lane_records(history)[0] == history[0]


@pytest.mark.parametrize("prompt", ["try again", "Try again.", "please retry", "again!", "do it again"])
def test_bare_retry_after_a_lane_turn_resolves_to_the_lane_request(prompt):
    from sonder_runtime.application.chat import lane_followups

    history = [{"role": "user", "content": FLEET_PROMPT},
               {"role": "assistant", "content": LIVE_LANE_TURN}]
    assert lane_followups.lane_retry_objective(prompt, history) == FLEET_PROMPT
    marked = lane_followups.mark_lane_records(history)
    assert lane_followups.lane_retry_objective(prompt, marked) == FLEET_PROMPT
    # Retrying a retry still finds the original request.
    chained = history + [{"role": "user", "content": "try again"},
                         {"role": "assistant", "content": LIVE_LANE_TURN}]
    assert lane_followups.lane_retry_objective(prompt, chained) == FLEET_PROMPT


def test_retry_after_ordinary_chat_or_a_non_retry_prompt_is_not_redispatched():
    from sonder_runtime.application.chat import lane_followups

    chat = [{"role": "user", "content": "write a poem"},
            {"role": "assistant", "content": "Roses are red."}]
    assert lane_followups.lane_retry_objective("try again", chat) == ""
    lane = [{"role": "user", "content": FLEET_PROMPT},
            {"role": "assistant", "content": LIVE_LANE_TURN}]
    assert lane_followups.lane_retry_objective("try harder this time", lane) == ""
    assert lane_followups.lane_retry_objective("try again", []) == ""


def test_plain_chat_reply_claiming_an_unknown_work_run_is_withheld():
    from sonder_runtime.application.chat.honesty import guard_unbacked_work_run_claim

    fabricated = (
        "I will work on: spawn agents to make a html 3d game. Mode: a fleet of 48 agents "
        "on 1 worker slots. watch GET /v1/work-runs/%s; cancel with POST /v1/work-runs/"
        "%s/cancel." % (FABRICATED_ID, FABRICATED_ID)
    )
    guarded = guard_unbacked_work_run_claim(fabricated, lambda _rid: False)
    assert guarded.startswith("No work was started.")
    assert FABRICATED_ID in guarded and "does not exist" in guarded
    # The acknowledgement shape alone is never plain-chat output.
    assert guard_unbacked_work_run_claim(
        "I will work on: x. Mode: a single agent.", lambda _rid: True,
    ).startswith("No work was started.")
    real = "wr-" + "0" * 32
    cited = "Your earlier run %s finished; see its result." % real
    assert guard_unbacked_work_run_claim(cited, lambda rid: rid == real) == cited
    assert guard_unbacked_work_run_claim("Plain answer.", lambda _rid: False) == "Plain answer."


# 4/5. Through the real HTTP chat route as a hosted account ------------------------

@pytest.fixture
def http_chat(tmp_path, monkeypatch):
    from sonder_runtime.application.session.capture import SessionCaptureService
    from tests.test_serve_auth import _http_server

    repository = session_repository.SQLiteSessionRepository(tmp_path / "http-chat.sqlite")
    capture = SessionCaptureService(repository)
    monkeypatch.setenv("SONDER_HTTP_WORK_RUNS_DB", str(tmp_path / "work-runs.sqlite"))
    http_work_runs.reset_for_tests()
    monkeypatch.setattr(
        bootstrap_app, "default_app",
        lambda: SimpleNamespace(
            session_capture_service=lambda: capture,
            session_repository=lambda: repository,
        ),
    )
    runner = work_runs.WorkRunner(
        store=http_work_runs, effects=effect_fence, wait_seconds=1, budget_seconds=60,
        max_running=2, thread_factory=owned_runtime_thread,
    )
    monkeypatch.setattr(serve, "_WORK_RUNNER", runner)
    monkeypatch.setattr(serve, "API_KEY", "")
    monkeypatch.setattr(serve, "AUTH_MODE", "local-open")
    monkeypatch.setattr(serve, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(serve.Handler, "_request_auth_context", lambda _self: dict(ALICE))
    monkeypatch.setattr(serve._legacy_runtime(), "prewarm_model", lambda _model: None)
    monkeypatch.setattr(serve._legacy_runtime(), "resolve_discovered_model", lambda _model: None)
    monkeypatch.setattr(serve._legacy_runtime(), "chat_web_response", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_handle_intent", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_handle_feedback", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_server_side_history", lambda _session: [])
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "_refresh_live_cloud_tiers", lambda: None)
    monkeypatch.setattr(server, "master_orchestrate", lambda **kw: pytest.fail("fleet ran for an account"))
    monkeypatch.setattr(
        server.autopilot_store, "snapshot",
        lambda *, include_finished=False, limit=20, request_owner=None: {"runs": []},
    )
    state = SimpleNamespace(autopilot=[], model=[], answer=None)
    monkeypatch.setattr(
        server, "_autopilot_start",
        lambda **kw: state.autopilot.append(kw) or "Autopilot run ap-1 started.",
    )

    def model_answer(prompt, history, *, tier=None, **_kwargs):
        from sonder_runtime.application.session.provider_attempts import dispatch_provider
        state.model.append((prompt, [dict(item) for item in history]))
        return dispatch_provider(
            "ollama", "/api/chat", {"model": tier or "policy-chat"},
            lambda: state.answer,
        )

    monkeypatch.setattr(serve._legacy_runtime(), "answer_with_history", model_answer)
    with _http_server(monkeypatch) as port:
        state.port = port
        yield state
    http_work_runs.reset_for_tests()


def _post_chat(port, messages, session="web-chat"):
    from tests.test_serve_auth import _request

    body = json.dumps({
        "model": "sonder", "session": session, "project": "demo", "messages": messages,
    }).encode("utf-8")
    status, _, payload = _request(
        port, "POST", "/v1/chat/completions", body=body,
        headers={"Content-Type": "application/json"}, timeout=30,
    )
    assert status == 200, payload
    return json.loads(payload)


def test_http_try_again_after_a_lane_turn_redispatches_the_lane_request(http_chat):
    state = http_chat
    state.answer = "plain chat must not answer a lane retry"
    reply = _post_chat(state.port, [
        {"role": "user", "content": FLEET_PROMPT},
        {"role": "assistant", "content": LIVE_LANE_TURN},
        {"role": "user", "content": "try again"},
    ])

    receipt = reply["sonder_receipt"].get("chat_work")
    assert receipt is not None, reply["choices"][0]["message"]["content"]
    assert receipt["status"] == "running"
    assert state.model == []
    content = reply["choices"][0]["message"]["content"]
    assert content.startswith("I will work on: " + FLEET_PROMPT)
    assert "Mode: autopilot" in content
    assert receipt["work_run_id"] in content
    end = time.monotonic() + 15
    while not state.autopilot and time.monotonic() < end:
        threading.Event().wait(0.05)
    assert [call["objective"] for call in state.autopilot] == [FLEET_PROMPT]


def test_http_plain_chat_sees_a_host_record_and_cannot_fabricate_a_work_run(http_chat):
    state = http_chat
    state.answer = (
        "I will work on: spawn agents to make a html 3d game. Mode: a fleet of 48 agents "
        "on 1 worker slots. watch GET /v1/work-runs/%s; cancel with POST /v1/work-runs/"
        "%s/cancel." % (FABRICATED_ID, FABRICATED_ID)
    )
    reply = _post_chat(state.port, [
        {"role": "user", "content": FLEET_PROMPT},
        {"role": "assistant", "content": LIVE_LANE_TURN},
        {"role": "user", "content": "why did that not work?"},
    ])

    [(prompt, history)] = state.model
    marker = "[Sonder host record, not an assistant reply]"
    assert prompt == "why did that not work?"
    replayed = history[-1]
    assert replayed["role"] == "assistant"
    assert replayed["content"].startswith(marker)
    assert "I will work on" not in replayed["content"]
    assert "wr-" not in replayed["content"]
    assert REFUSAL in replayed["content"]
    content = reply["choices"][0]["message"]["content"]
    assert content.startswith("No work was started.")
    assert "I will work on" not in content
    assert state.autopilot == []
