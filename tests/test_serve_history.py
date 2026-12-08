import permission_modes
import sonder_runtime.interfaces.http.serve as ts
from concurrent.futures import ThreadPoolExecutor
import threading



def test_history_from_messages_excludes_last_user_turn():
    messages = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "follow up"},  # current prompt -> excluded
    ]
    hist = ts._history_from_messages(messages)
    assert hist == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
    ]


def test_history_from_messages_drops_system_and_empty():
    messages = [
        {"role": "system", "content": "you are a local model inside Sonder Runtime"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": ""},   # empty -> dropped
        {"role": "user", "content": "current"},
    ]
    hist = ts._history_from_messages(messages)
    assert hist == [{"role": "user", "content": "q1"}]


def test_history_from_messages_strips_generated_assistant_decoration():
    messages = [
        {"role": "user", "content": "inspect the hardware"},
        {"role": "assistant", "content": (
            "The GPU is ready.\n\n"
            "=== ACTIVITY (observable work) ===\n"
            "model calls: 1\n"
            "=== END ACTIVITY ===\n\n"
            "[interaction_id: r000001]"
        )},
        {"role": "user", "content": "go ahead and do that"},
    ]

    assert ts._history_from_messages(messages) == [
        {"role": "user", "content": "inspect the hardware"},
        {"role": "assistant", "content": "The GPU is ready."},
    ]


def test_history_from_messages_single_turn_is_empty():
    hist = ts._history_from_messages([{"role": "user", "content": "only turn"}])
    assert hist == []


def test_history_from_messages_handles_empty():
    assert ts._history_from_messages([]) == []
    assert ts._history_from_messages(None) == []


def test_model_to_tier_defaults_to_local_learning_route():
    for m in ("", None, "sonder", "gpt-4o-mini"):
        assert ts._model_to_tier(m) is None


def test_model_to_tier_selects_known_tier():
    assert ts._model_to_tier("cloud-code") == "cloud-code"
    assert ts._model_to_tier("general") == "general"


def test_model_to_tier_unknown_falls_back_to_default():
    assert ts._model_to_tier("some-random-model") is None


def test_do_run_returns_structured_error_for_input_program():
    ts.LAST_RESPONSE = "```python\ninput('move: ')\n```"
    out = ts._do_run()

    assert "status: failed" in out
    assert "stderr:" in out
    assert "EOFError" in out
    assert "[exited with error]" in out


def test_run_accepts_optional_timeout(unattended_effects_allowed):
    ts.LAST_RESPONSE = "```python\nprint('slow smoke')\n```"
    ts.LAST_RUN_SOURCE = None
    out = ts._handle_slash("/run 12")

    assert "timeout: 12s" in out
    assert "slow smoke" in out


def test_run_uses_answer_source_not_trace(monkeypatch, unattended_effects_allowed):
    seen = {}
    ts.LAST_RESPONSE = (
        "```python\nprint('answer')\n```\n"
        "=== TRACE (how Sonder Runtime decided) ===\n"
        "```python\nprint('trace')\n```"
    )
    ts.LAST_RUN_SOURCE = "```python\nprint('answer')\n```"

    def fake_run(code, language="python", timeout=8):
        seen["code"] = code
        return {"ok": True, "stdout": "answer", "stderr": "", "timeout": timeout, "returncode": 0}

    monkeypatch.setattr(ts.code_runner, "run_code", fake_run)
    monkeypatch.setattr(ts.code_runner, "format_result", lambda result: result["stdout"])

    out = ts._handle_slash("/run")

    assert out.endswith("[ran OK]")
    assert seen["code"] == "print('answer')"


def test_run_falls_back_to_prior_assistant_message(monkeypatch, unattended_effects_allowed):
    seen = {}
    ts.LAST_RESPONSE = "dumped chat/debug log to dump.txt"
    ts.LAST_RUN_SOURCE = "dumped chat/debug log to dump.txt"
    messages = [
        {"role": "user", "content": "make cpp"},
        {"role": "assistant", "content": "```cpp\nint main(){return 0;}\n```"},
        {"role": "user", "content": "/dump"},
        {"role": "assistant", "content": "dumped chat/debug log to dump.txt"},
        {"role": "user", "content": "/run"},
    ]

    def fake_run(code, language="python", timeout=8):
        seen["code"] = code
        seen["language"] = language
        return {"ok": True, "stdout": "compiled", "stderr": "", "timeout": timeout, "returncode": 0}

    monkeypatch.setattr(ts.code_runner, "run_code", fake_run)
    monkeypatch.setattr(ts.code_runner, "format_result", lambda result: result["stdout"])

    out = ts._handle_slash("/run", messages=messages)

    assert out.endswith("[ran OK]")
    assert seen == {"code": "int main(){return 0;}", "language": "cpp"}


def test_runwindow_uses_prior_runnable_block(monkeypatch, unattended_effects_allowed):
    seen = {}
    ts.LAST_RESPONSE = "```cpp\nint main(){return 0;}\n```"
    ts.LAST_RUN_SOURCE = None

    def fake_run_window(code, language="python", timeout=8):
        seen["code"] = code
        seen["language"] = language
        seen["timeout"] = timeout
        return {
            "ok": True,
            "stdout": "launched",
            "stderr": "",
            "timeout": timeout,
            "returncode": None,
            "language": language,
            "cwd": "C:/repo",
            "error": "",
            "detached": True,
            "run_dir": "C:/tmp/sonder-window",
        }

    monkeypatch.setattr(ts.code_runner, "run_code_window", fake_run_window)

    out = ts._handle_slash("/runwindow 7")

    assert out.endswith("[launched]")
    assert "run dir: C:/tmp/sonder-window" in out
    assert seen == {"code": "int main(){return 0;}", "language": "cpp", "timeout": 7}


def test_run_rejects_invalid_timeout(unattended_effects_allowed):
    out = ts._handle_slash("/run python pong.py")

    assert out.startswith("usage: /run [seconds]")
    assert "previous fenced code block" in out


def test_passive_slash_records_copied(monkeypatch):
    seen = []
    monkeypatch.setattr(ts._legacy_runtime(), "record_outcome", lambda iid, signal: seen.append((iid, signal)) or "ok")
    ts.LAST_IID = "abc123"

    out = ts._handle_slash("/copied")

    assert out == "ok"
    assert seen == [("abc123", "copied")]
    assert ts.LAST_IID is None


def test_improve_slash_returns_report(monkeypatch):
    monkeypatch.setattr(ts._legacy_runtime(), "system_improvement_report", lambda: "improve me")

    assert ts._handle_slash("/improve") == "improve me"
    assert ts._handle_slash("/improvements") == "improve me"


def test_mcp_slash_routes_to_control_command(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "control_command",
        lambda command, project="": calls.append((command, project)) or "mcp current",
    )

    assert ts._handle_slash("/mcp status", project="demo") == "mcp current"
    assert calls == [("/mcp status", "demo")]


def test_learning_slash_routes_to_control_command(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "control_command",
        lambda command, project="": calls.append((command, project)) or "healthy",
    )

    assert ts._handle_slash("/learning", project="demo") == "healthy"
    assert calls == [("/learning", "demo")]


def test_artifactcheck_slash_routes_to_control_command(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "control_command",
        lambda command, project="": calls.append((command, project)) or "grounded",
    )

    command = "/artifactcheck artifacts/my pack | bundle"
    assert ts._handle_slash(command, project="demo") == "grounded"
    assert calls == [(command, "demo")]


def test_master_slash_routes_modes(monkeypatch):
    """Positional modes now carry an explicit capacity-sized count and project."""
    calls = []
    monkeypatch.setattr(
        ts.server.master_orchestrator, "capacity", lambda: {"worker_slots": 2},
    )
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "master_orchestrate",
        lambda **kwargs: calls.append(kwargs) or "mastered",
    )

    assert ts._handle_slash("/master delegate build it") == "mastered"
    assert ts._handle_slash("/master delagte build it") == "mastered"
    assert ts._handle_slash("/master fleet build it") == "mastered"
    assert calls == [
        {"task": "build it", "mode": "delegate", "agents": 2, "project": ""},
        {"task": "build it", "mode": "delegate", "agents": 2, "project": ""},
        {"task": "build it", "mode": "fleet", "agents": 4, "project": ""},
    ]


def test_capacity_and_cancel_slashes_route_to_control_command(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "control_command",
        lambda command, **kwargs: calls.append((command, kwargs)) or "controlled",
    )

    assert ts._handle_slash("/capacity 12", project="demo") == "controlled"
    assert ts._handle_slash("/agentcancel all", project="demo") == "controlled"
    assert ts._handle_slash("/agentretry master-old", project="demo") == "controlled"
    assert calls == [
        ("/capacity 12", {"project": "demo"}),
        ("/agentcancel all", {"project": "demo"}),
        ("/agentretry master-old", {"project": "demo"}),
    ]


def test_agents_slash_returns_master_status(monkeypatch):
    monkeypatch.setattr(ts._legacy_runtime(), "master_status", lambda: "agents live")

    assert ts._handle_slash("/agents") == "agents live"


def test_weather_slash_routes_to_live_tool(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "weather_lookup",
        lambda location: calls.append(location) or "weather live",
    )

    assert ts._handle_slash("/weather Chicago, IL") == "weather live"
    assert ts._handle_slash("/weather") == "usage: /weather <city/state or ZIP>"
    assert calls == ["Chicago, IL"]


def test_workbench_slash_routes_project_and_task(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "workbench_agent",
        lambda **kwargs: calls.append(kwargs) or "work complete",
    )

    assert ts._handle_slash("/work inspect and test", project="demo") == "work complete"
    assert calls == [{
        "prompt": "inspect and test",
        "tier": "auto",
        "max_steps": 12,
        "project": "demo",
    }]
    assert ts._handle_slash("/work") == "usage: /work <task>"


def test_natural_execution_intent_requires_developer_authorization(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "route_work_request",
        lambda prompt, project="", **_kwargs: calls.append((prompt, project)) or "grounded work",
    )

    assert ts._handle_work_intent("edit the app files", authorized=False) is None
    assert ts._handle_work_intent(
        "edit the app files", project="demo", authorized=True
    ) == "grounded work"
    assert calls == [("edit the app files", "demo")]


def test_contextsize_slash_shows_or_sets(monkeypatch, unattended_effects_allowed):
    monkeypatch.setattr(ts._legacy_runtime(), "context_policy_status", lambda: "policy")
    monkeypatch.setattr(ts._legacy_runtime(), "set_context_size", lambda size: "set " + size)

    assert ts._handle_slash("/contextsize") == "policy"
    assert ts._handle_slash("/ctxsize 1m") == "set 1m"


def test_claude_like_slash_controls_route(monkeypatch):
    monkeypatch.setattr(ts._legacy_runtime(), "context_compaction_plan", lambda: "compact")
    monkeypatch.setattr(ts._legacy_runtime(), "command_registry_list", lambda f: "commands " + f)
    monkeypatch.setattr(ts._legacy_runtime(), "permission_policy", lambda tool: "perms " + tool)
    monkeypatch.setattr(ts._legacy_runtime(), "task_list", lambda: "tasks")
    monkeypatch.setattr(ts._legacy_runtime(), "task_create", lambda title: "create " + title)
    monkeypatch.setattr(ts._legacy_runtime(), "task_update", lambda task_id, status: "update %s %s" % (task_id, status))
    monkeypatch.setattr(ts._legacy_runtime(), "task_show", lambda task_id: "show " + task_id)

    assert ts._handle_slash("/compact") == "compact"
    assert ts._handle_slash("/commands risk") == "commands risk"
    # /permissions routes to the policy, then appends the deployment gating
    # section so an operator can see which auth mode is actually in force.
    perms = ts._handle_slash("/permissions file_delete")
    assert perms.startswith("perms file_delete")
    assert "Deployment gating (HTTP surface)" in perms
    assert "effective auth mode :" in perms
    assert ts._handle_slash("/todo") == "tasks"
    assert ts._handle_slash("/todo add ship it") == "create ship it"
    assert ts._handle_slash("/todo start abc") == "update abc in_progress"
    assert ts._handle_slash("/todo done abc") == "update abc done"
    assert ts._handle_slash("/todo block abc") == "update abc blocked"
    assert ts._handle_slash("/todo show abc") == "show abc"


def test_dump_slash_writes_debug_file(monkeypatch, tmp_path):
    monkeypatch.setattr(ts.server.sonder_paths, "default_home", lambda: tmp_path)
    monkeypatch.setattr(ts._legacy_runtime(), "context_health", lambda: "context")
    monkeypatch.setattr(ts._legacy_runtime(), "memory_quality_report", lambda sample_limit=5: "quality")
    monkeypatch.setattr(ts._legacy_runtime(), "master_status", lambda limit=20: "agents")
    monkeypatch.setattr(ts._legacy_runtime(), "diagnostics", lambda: "diagnostics")
    ts.CHAT_EVENTS[:] = [{"role": "user/message", "content": "hello"}]
    ts.LAST_RUN_SOURCE = "last answer"

    out = ts._handle_slash(
        "/dump bug",
        messages=[{"role": "user", "content": "/quality"}],
    )

    assert out.startswith("dumped chat/debug log to ")
    path = out.split(" to ", 1)[1]
    text = open(path, encoding="utf-8").read()
    assert "== messages ==" in text
    assert "/quality" in text
    assert "last answer" in text


def test_run_prompt_passes_context_size(monkeypatch):
    seen = {}
    monkeypatch.setattr(ts._legacy_runtime(), "parse_interaction_id", lambda out: None)
    monkeypatch.setattr(ts, "_strip_footer", lambda out: out)

    def fake_answer(
        prompt,
        history,
        trace=False,
        strict=None,
        tier=None,
        context_size="",
        session="",
        project="",
        **kwargs,
    ):
        seen["context_size"] = context_size
        return "ok"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)

    assert ts._run_prompt("hi", context_size="1m") == "ok"
    assert seen["context_size"] == "1m"


def test_run_prompt_passes_session_and_project(monkeypatch):
    seen = {}
    monkeypatch.setattr(ts._legacy_runtime(), "parse_interaction_id", lambda out: None)
    monkeypatch.setattr(ts, "_strip_footer", lambda out: out)

    def fake_answer(
        prompt,
        history,
        trace=False,
        strict=None,
        tier=None,
        context_size="",
        session="",
        project="",
        **kwargs,
    ):
        seen["session"] = session
        seen["project"] = project
        return "ok"

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)

    assert ts._run_prompt("hi", session="chat-1", project="app") == "ok"
    assert seen == {"session": "chat-1", "project": "app"}


def test_run_prompt_emits_bounded_primary_model_outcome(monkeypatch):
    class Metrics:
        def __init__(self):
            self.calls = []

        def observe_model_call(self, **kwargs):
            self.calls.append(kwargs)

    def fake_answer(prompt, history, *, target_observer=None, model_call_observer=None, **kwargs):
        target_observer("private-model-name:latest", "model:private-model-name:latest", False)
        model_call_observer(False, "ok", 0.25)
        return "ok"

    metrics = Metrics()
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    monkeypatch.setattr(ts._legacy_runtime(), "parse_interaction_id", lambda out: None)
    monkeypatch.setattr(ts, "_strip_footer", lambda out: out)

    assert ts._run_prompt("hi", metrics=metrics) == "ok"
    assert len(metrics.calls) == 1
    assert metrics.calls[0]["cloud"] is False
    assert metrics.calls[0]["result"] == "ok"
    assert metrics.calls[0]["elapsed_seconds"] == 0.25


def test_run_prompt_emits_no_model_call_without_a_generate_attempt(monkeypatch):
    class Metrics:
        def __init__(self):
            self.calls = []

        def observe_model_call(self, **kwargs):
            self.calls.append(kwargs)

    def fake_answer(prompt, history, *, target_observer=None, **kwargs):
        # Target resolved, then a failure before any backend generate call.
        target_observer("cloud-model:latest", "model:cloud-model:latest", True)
        raise RuntimeError("db failure before generation")

    metrics = Metrics()
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    try:
        ts._run_prompt("hi", metrics=metrics)
    except RuntimeError:
        pass
    assert metrics.calls == []


def test_timed_model_call_reports_each_attempt_with_generate_time_only():
    from sonder_runtime.adapters import chat_observers

    seen = []
    obs = lambda cloud, result, secs: seen.append((cloud, result, secs))
    assert chat_observers.timed_model_call(obs, True, lambda: "answer") == "answer"
    assert chat_observers.timed_model_call(obs, False, lambda: "ERROR: x") == "ERROR: x"
    try:
        chat_observers.timed_model_call(obs, False, lambda: 1 / 0)
    except ZeroDivisionError:
        pass
    assert [(c, r) for c, r, _ in seen] == [(True, "ok"), (False, "error"), (False, "error")]
    assert all(secs >= 0 for _, _, secs in seen)


def test_run_prompt_records_error_outcome_after_target_selected(monkeypatch):
    class Metrics:
        def __init__(self):
            self.calls = []

        def observe_model_call(self, **kwargs):
            self.calls.append(kwargs)

    def fake_answer(prompt, history, *, target_observer=None, model_call_observer=None, **kwargs):
        target_observer("cloud-private-model:latest", "model:cloud-private-model:latest", True)
        model_call_observer(True, "error", 0.1)
        raise RuntimeError("simulated backend failure")

    metrics = Metrics()
    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)

    try:
        ts._run_prompt("hi", metrics=metrics)
    except RuntimeError as error:
        assert str(error) == "simulated backend failure"
    else:
        raise AssertionError("expected backend failure")
    assert len(metrics.calls) == 1
    assert metrics.calls[0]["cloud"] is True
    assert metrics.calls[0]["result"] == "error"


def test_cot_slash_is_denied(monkeypatch):
    """Two refusals now, and the outer one is the point.

    `admin_private_chain_of_thought` carries a shipped `deny` rule, and the
    app's slash chain is gated, so the refusal that reaches the caller is the
    permission gate's -- the tool is never entered. The tool's own denial is
    still what answers when no rule is in the way, which is the second half
    below; without it this test would stop covering the routing it was
    written for.
    """
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "admin_private_chain_of_thought",
        lambda token="": "DENIED: no",
    )

    refused = ts._handle_slash("/cot")
    assert refused.startswith("refused /cot:")
    assert "rule denies this tool" in refused

    monkeypatch.setattr(permission_modes, "_rule_lookup", lambda _tool: None)
    assert ts._handle_slash("/cot") == "DENIED: no"


def test_login_slash_requires_an_operator_approval(monkeypatch):
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "admin_login",
        lambda username, password: "login ok\ntoken: abc123",
    )
    monkeypatch.setattr(ts._legacy_runtime(), "_admin_account_from_token", lambda token: {"username": "u"})
    ts.CURRENT_TOKEN = ""

    out = ts._handle_slash("/login user password123")

    assert out.startswith("refused /login:"), out
    assert ts.CURRENT_TOKEN == ""


def test_file_slash_commands_route_to_server(monkeypatch):
    """The routing, with the gate out of the way.

    An explicit allow rule for every tool keeps this test about routing, which
    is what it is named for: a written allow satisfies the ask in every mode.
    `/delete` reaches `file_delete`, and a delete always asks in every mode but
    bypass (an allow rule does not waive it; see the next test), so its leg
    runs under bypass.
    """
    monkeypatch.setattr(
        permission_modes, "_rule_lookup",
        lambda tool: {"pattern": tool, "action": permission_modes.ALLOW, "note": "test"},
    )
    monkeypatch.setattr(ts._legacy_runtime(), "file_find", lambda **kwargs: "found")
    monkeypatch.setattr(ts._legacy_runtime(), "file_read", lambda **kwargs: "read")
    monkeypatch.setattr(ts._legacy_runtime(), "file_delete", lambda **kwargs: "dry delete")

    assert ts._handle_slash("/files *.py") == "found"
    assert ts._handle_slash("/read README.md") == "read"
    monkeypatch.setattr(permission_modes, "always_asks", lambda *_a, **_k: False)
    assert ts._handle_slash("/delete README.md") == "dry delete"


def test_the_shipped_delete_ask_binds_on_this_surface(monkeypatch):
    """And with the real lookup, the delete's ask binds and the tool is never entered.

    This is the sentence the permission-gate plan opened with, at the last
    surface it was still true of: before the chain was gated, the only thing
    stopping this call was `file_delete`'s own `dry_run` default. The shipped
    row asks (deletes always ask), and this caller has nobody to answer it.
    The shipped deny rule's binding here is `/cot`'s test above.
    """
    def _never_runs(**_kwargs):
        raise AssertionError("a refused tool was dispatched anyway")

    monkeypatch.setattr(ts._legacy_runtime(), "file_delete", _never_runs)

    reply = ts._handle_slash("/delete README.md")

    assert reply.startswith("refused /delete:")
    assert "always asks" in reply and "nobody is here" in reply


def test_artifact_and_game_slash_commands_route_to_server(monkeypatch, unattended_effects_allowed):
    calls = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "artifact_generate",
        lambda **kwargs: calls.append(("asset", kwargs)) or "asset ok",
    )
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "game_reference_suite",
        lambda **kwargs: calls.append(("forge", kwargs)) or "forge ok",
    )
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "game_generate_and_test",
        lambda **kwargs: calls.append(("game", kwargs)) or "game ok",
    )
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "game_generation_campaign",
        lambda **kwargs: calls.append(("fleet", kwargs)) or "fleet ok",
    )

    assert ts._handle_slash("/asset brand-kit cobalt logo and notification sound") == "asset ok"
    assert ts._handle_slash("/forge smoke-suite") == "forge ok"
    assert ts._handle_slash("/game cpp 3d cavern | explore a crystal cavern") == "game ok"
    assert ts._handle_slash("/gamefleet demos | create compact arcade games") == "fleet ok"
    assert ts._handle_slash(
        "/gamefleet iso | create dungeon games | cpp | 2.5d"
    ) == "fleet ok"
    assert calls == [
        ("asset", {"name": "brand-kit", "brief": "cobalt logo and notification sound"}),
        ("forge", {"name": "smoke-suite"}),
        (
            "game",
            {
                "name": "cavern",
                "concept": "explore a crystal cavern",
                "language": "cpp",
                "dimension": "3d",
            },
        ),
        ("fleet", {"name": "demos", "concept": "create compact arcade games"}),
        (
            "fleet",
            {
                "name": "iso", "concept": "create dungeon games",
                "language": "cpp", "dimension": "2.5d",
            },
        ),
    ]


def test_write_slash_requires_path_and_text(unattended_effects_allowed):
    assert ts._handle_slash("/write onlypath").startswith("usage:")


def test_http_session_state_is_scoped_and_blank_is_ephemeral():
    ts._HTTP_SESSION_STATES.clear()
    alice = {"account": {"username": "alice"}, "api_key": False}
    bob = {"account": {"username": "bob"}, "api_key": False}

    alice_first = ts._http_conversation_state(alice, "chat")
    alice_again = ts._http_conversation_state(alice, "chat")
    bob_state = ts._http_conversation_state(bob, "chat")
    blank_first = ts._http_conversation_state(alice, "")
    blank_again = ts._http_conversation_state(alice, "")

    assert alice_first is alice_again
    assert alice_first is not bob_state
    assert blank_first is not blank_again


def _clean_session_states():
    with ts._HTTP_SESSION_STATES_LOCK:
        ts._HTTP_SESSION_STATES.clear()


def _account_ctx(username):
    return {"account": {"username": username}, "api_key": False}


def test_hosted_session_churn_cannot_evict_other_accounts_state():
    """One account cycling session names must not flush another's live state."""
    _clean_session_states()
    try:
        bob = _account_ctx("bob")
        bob_state = ts._http_conversation_state(bob, "chat")
        bob_state.trace = True

        alice = _account_ctx("alice")
        for n in range(ts.HTTP_SESSION_STATE_LIMIT + 8):
            ts._http_conversation_state(alice, "session-%d" % n)

        assert ts._http_conversation_state(bob, "chat") is bob_state
        assert bob_state.trace is True
    finally:
        _clean_session_states()


def test_hosted_session_states_admit_at_most_owner_limit_per_account():
    _clean_session_states()
    try:
        alice = _account_ctx("alice")
        for n in range(ts.HTTP_SESSION_STATE_OWNER_LIMIT + 8):
            ts._http_conversation_state(alice, "session-%d" % n)
        with ts._HTTP_SESSION_STATES_LOCK:
            owned = sum(
                1 for key in ts._HTTP_SESSION_STATES
                if key[0] == "account:alice"
            )
        assert owned == ts.HTTP_SESSION_STATE_OWNER_LIMIT
    finally:
        _clean_session_states()


def test_hosted_session_owner_cap_evicts_that_accounts_oldest_idle_state():
    _clean_session_states()
    try:
        alice = _account_ctx("alice")
        for n in range(ts.HTTP_SESSION_STATE_OWNER_LIMIT):
            ts._http_conversation_state(alice, "session-%d" % n)

        newest = ts._http_conversation_state(alice, "session-overflow")

        with ts._HTTP_SESSION_STATES_LOCK:
            keys = set(ts._HTTP_SESSION_STATES)
        assert ("account:alice", "session-0") not in keys
        assert ("account:alice", "session-overflow") in keys
        assert ts._http_conversation_state(alice, "session-overflow") is newest
    finally:
        _clean_session_states()


def test_hosted_session_owner_cap_fails_closed_when_all_own_states_are_busy():
    """With every retained conversation mid-request, admission must go
    request-local instead of exceeding the cap or evicting another account."""
    _clean_session_states()
    try:
        bob = _account_ctx("bob")
        bob_state = ts._http_conversation_state(bob, "chat")

        alice = _account_ctx("alice")
        held = [
            ts._http_conversation_state(alice, "session-%d" % n)
            for n in range(ts.HTTP_SESSION_STATE_OWNER_LIMIT)
        ]
        # In-flight requests hold each state's RLock from their own worker
        # thread, so the busy holder must be a different thread than the one
        # attempting admission.
        locked = threading.Event()
        release = threading.Event()

        def hold_locks():
            for state in held:
                state.lock.acquire()
            locked.set()
            release.wait(timeout=10)
            for state in held:
                state.lock.release()

        holder = threading.Thread(target=hold_locks)
        holder.start()
        try:
            assert locked.wait(timeout=5)
            overflow_first = ts._http_conversation_state(alice, "session-overflow")
            overflow_again = ts._http_conversation_state(alice, "session-overflow")
        finally:
            release.set()
            holder.join(timeout=5)

        # Request-local fallback: not retained, so a second call is fresh.
        assert overflow_first is not overflow_again
        with ts._HTTP_SESSION_STATES_LOCK:
            keys = set(ts._HTTP_SESSION_STATES)
        assert ("account:alice", "session-overflow") not in keys
        assert all(("account:alice", "session-%d" % n) in keys
                   for n in range(ts.HTTP_SESSION_STATE_OWNER_LIMIT))
        assert ts._http_conversation_state(bob, "chat") is bob_state
    finally:
        _clean_session_states()


def test_local_open_session_states_keep_the_global_bound():
    """The single-principal operator surface is not shrunk by the owner cap."""
    _clean_session_states()
    try:
        local_open = {}
        wanted = min(
            ts.HTTP_SESSION_STATE_LIMIT,
            ts.HTTP_SESSION_STATE_OWNER_LIMIT + 8,
        )
        for n in range(wanted):
            ts._http_conversation_state(local_open, "session-%d" % n)
        with ts._HTTP_SESSION_STATES_LOCK:
            owned = sum(
                1 for key in ts._HTTP_SESSION_STATES
                if key[0] == "local-open"
            )
        assert owned == wanted
    finally:
        _clean_session_states()


def test_selected_session_state_is_pinned_before_lifecycle_admission(monkeypatch):
    """A queued request must not lose its selected state during global churn."""
    _clean_session_states()
    monkeypatch.setattr(ts, "HTTP_SESSION_STATE_LIMIT", 3)
    monkeypatch.setattr(ts, "HTTP_SESSION_STATE_OWNER_LIMIT", 2)
    try:
        bob = _account_ctx("bob")
        queued, pinned = ts._acquire_http_conversation_state(bob, "queued", pin=True)
        assert pinned is True

        # Local-open traffic can fill and prune the global LRU while Bob's
        # request is waiting for a lifecycle slot.  The selected state is not
        # locked yet, so only the explicit pin protects it.
        local_open = {}
        ts._http_conversation_state(local_open, "one")
        ts._http_conversation_state(local_open, "two")
        ts._http_conversation_state(local_open, "three")

        assert ts._http_conversation_state(bob, "queued") is queued
        assert queued.session_pins == 1
    finally:
        ts._release_http_conversation_state(queued, pinned)
        _clean_session_states()


def test_hosted_owner_limit_reserves_one_global_state_for_another_principal():
    assert ts.HTTP_SESSION_STATE_LIMIT >= 2
    assert ts.HTTP_SESSION_STATE_OWNER_LIMIT < ts.HTTP_SESSION_STATE_LIMIT


def test_concurrent_turn_results_keep_iids_request_local(monkeypatch):
    barrier = threading.Barrier(2)
    ids = {"alpha": "aaa111", "beta": "bbb222"}

    def fake_answer(prompt, history, **kwargs):
        barrier.wait(timeout=3)
        return "answer-%s\n\n[interaction_id: %s]" % (prompt, ids[prompt])

    monkeypatch.setattr(ts._legacy_runtime(), "answer_with_history", fake_answer)
    alpha_state = ts.ConversationState()
    beta_state = ts.ConversationState()

    def run(prompt, state):
        return ts._run_prompt(
            prompt, history=[], state=state, return_result=True
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        alpha_future = pool.submit(run, "alpha", alpha_state)
        beta_future = pool.submit(run, "beta", beta_state)
        alpha = alpha_future.result(timeout=5)
        beta = beta_future.result(timeout=5)

    assert alpha.iid == "aaa111"
    assert beta.iid == "bbb222"
    assert alpha_state.last_iid == "aaa111"
    assert beta_state.last_iid == "bbb222"
    assert ts._chat_completion_object(
        alpha.content, iid=alpha.iid
    )["id"] == "chatcmpl-aaa111"
    assert ts._chat_completion_object(
        beta.content, iid=beta.iid
    )["id"] == "chatcmpl-bbb222"


def test_state_run_never_uses_legacy_global_response(monkeypatch, unattended_effects_allowed):
    monkeypatch.setattr(
        ts, "LAST_RUN_SOURCE", "```python\nprint('wrong-global')\n```"
    )
    monkeypatch.setattr(
        ts, "LAST_RESPONSE", "```python\nprint('wrong-global')\n```"
    )
    state = ts.ConversationState()
    seen = {}

    def fake_run(code, language="python", timeout=8):
        seen["code"] = code
        return {
            "ok": True, "stdout": "ok", "stderr": "",
            "timeout": timeout, "returncode": 0,
        }

    monkeypatch.setattr(ts.code_runner, "run_code", fake_run)
    monkeypatch.setattr(ts.code_runner, "format_result", lambda result: "ok")
    messages = [{
        "role": "assistant",
        "content": "```python\nprint('right-request')\n```",
    }]

    out = ts._handle_slash("/run", messages=messages, state=state)

    assert out.endswith("[ran OK]")
    assert "right-request" in seen["code"]
    assert "wrong-global" not in seen["code"]


def test_feedback_consumes_only_its_conversation_iid(monkeypatch):
    alpha = ts.ConversationState(last_iid="aaa111")
    beta = ts.ConversationState(last_iid="bbb222")
    recorded = []
    monkeypatch.setattr(
        ts._legacy_runtime(),
        "record_outcome",
        lambda iid, signal: recorded.append((iid, signal)) or "recorded",
    )

    assert ts._handle_slash("/pass", state=alpha) == "recorded"
    assert recorded == [("aaa111", "tests_passed")]
    assert alpha.last_iid is None
    assert beta.last_iid == "bbb222"


def test_chat_events_are_isolated_per_conversation():
    alpha = ts.ConversationState()
    beta = ts.ConversationState()

    ts._record_chat("user", "alpha", state=alpha)
    ts._record_chat("user", "beta", state=beta)

    assert alpha.events == [{"role": "user/message", "content": "alpha"}]
    assert beta.events == [{"role": "user/message", "content": "beta"}]


def test_history_keeps_quoted_markers_that_are_not_trailing_decoration():
    quoted_footer = "Look for \n\n[interaction_id: abc] at the end, then run X."
    quoted_trace = "The \n=== TRACE (how Sonder Runtime decided) === header precedes details."
    quoted_activity = (
        "Intro\n\n=== ACTIVITY (observable work) ===\nx\n=== END ACTIVITY ===\n\nmore text"
    )
    for content in (quoted_footer, quoted_trace, quoted_activity):
        hist = ts._history_from_messages([
            {"role": "assistant", "content": content},
            {"role": "user", "content": "next"},
        ])
        assert hist == [{"role": "assistant", "content": content}]


def test_history_still_strips_real_trailing_decoration():
    content = (
        "answer\n\n=== ACTIVITY (observable work) ===\nx\n=== END ACTIVITY ===\n\n"
        "[interaction_id: abc123]"
    )
    hist = ts._history_from_messages([
        {"role": "assistant", "content": content},
        {"role": "user", "content": "next"},
    ])
    assert hist == [{"role": "assistant", "content": "answer"}]
    traced = (
        "answer\n=== TRACE (how Sonder Runtime decided) ===\nm\n=== END TRACE ===\n\n"
        "[interaction_id: abc123]"
    )
    assert ts._answer_only(traced) == "answer"


_TRACE_BLOCK = "=== TRACE (how Sonder Runtime decided) ===\nmodel: x\n=== END TRACE ==="


def test_history_strips_trace_followed_by_host_suffixes():
    for suffix in (
        "\n\nSources:\n[1] doc.md",
        "\n\nSources: none (no match)",
        "\n\n(Not saved \u2014 ask me to create it and I will write it to C:/x.)",
        "\n\n(Not saved \u2014 ask me.)\n\nSources:\n[1] a\n\n[2] b",
        "\n\n=== ACTIVITY (observable work) ===\nx\n\ny\n=== END ACTIVITY ===",
    ):
        content = "answer\n" + _TRACE_BLOCK + suffix
        assert ts._answer_only(content) == "answer", suffix
        hist = ts._history_from_messages([
            {"role": "assistant", "content": content},
            {"role": "user", "content": "next"},
        ])
        assert hist == [{"role": "assistant", "content": "answer"}]


def test_history_strips_trace_whose_prompt_section_quotes_both_markers():
    trace = (
        "=== TRACE (how Sonder Runtime decided) ===\nexact prompt:\n"
        "the user wrote:\n=== TRACE (how Sonder Runtime decided) ===\nq\n=== END TRACE ===\nmore\n"
        "=== END TRACE ==="
    )
    content = "answer\n" + trace + "\n\nSources:\n[1] doc.md"
    assert ts._answer_only(content) == "answer"
    assert ts._answer_only("answer\n" + trace) == "answer"


def test_history_keeps_text_after_trace_that_is_not_host_decoration():
    content = "answer\n" + _TRACE_BLOCK + "\n\nand then the user kept talking"
    assert ts._answer_only(content) == content
