"""Contract tests for client-delegated /run and /run_code slash execution."""
from __future__ import annotations

import types

import grounding
import pytest

from sonder_runtime.bootstrap import chat_tools_wiring
from sonder_runtime.domain.client_tools import (
    complete_client_run_plan,
    resolve_client_slash_command,
)
from sonder_runtime.interfaces.http.facades import chat_routes, slash_helpers
from tests.test_execution_mode_router import _make_chat_harness


class RecordingBroker:
    def __init__(self):
        self.calls = []

    def create_call(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(
            call_id="contract-call",
            handoff_metadata=lambda: {"call_id": "contract-call"},
        )


def _run(prompt: str, sources=()):
    broker = RecordingBroker()
    plan = resolve_client_slash_command(prompt)
    assert plan is not None and plan.tool == "run_code"
    handoffs: list[dict[str, str]] = []
    reply, iid = chat_tools_wiring.run_client_slash_turn(
        None,
        plan,
        broker=broker,
        principal="contract-principal",
        session="contract-session",
        model="contract-model",
        stream=False,
        chunk_fn=lambda *_args, **_kwargs: "",
        write_tool_chunk_fn=lambda *_args, **_kwargs: True,
        slash_records=[],
        slash_handoffs=handoffs,
        prompt=prompt,
        run_sources=lambda: iter(sources),
        extract_runnable=grounding.extract_runnable_code_block,
    )
    assert iid is None
    return broker, reply, handoffs


@pytest.mark.parametrize("command", ["/run", "/run_code", "/RUN_CODE@desktop"])
@pytest.mark.parametrize("source", ["print('previous')", "  ~~~python3\n  print('previous')\n  ~~~"])
def test_empty_run_commands_bind_prior_code_before_broker(command, source):
    broker, _, handoffs = _run(command, [source])
    assert len(broker.calls) == 1
    assert broker.calls[0]["args"] == {"code": "print('previous')", "language": "python"}
    assert broker.calls[0]["risk"] == "execute"
    assert broker.calls[0]["session"] == "contract-session"
    assert handoffs == [{"call_id": "contract-call"}]


@pytest.mark.parametrize("command", ["/run", "/run_code"])
def test_missing_prior_code_never_creates_client_call(command):
    broker, reply, handoffs = _run(command, ["No code is available."])
    assert broker.calls == []
    assert handoffs == []
    assert "No runnable code" in reply


@pytest.mark.parametrize("seconds,expected", [(15, 15), (0, 1), (-5, 1), (500, 60)])
def test_run_timeout_binds_the_prior_program(seconds, expected):
    broker, _, _ = _run(f"/run {seconds}", ["print(42)"])
    assert broker.calls[0]["args"] == {
        "code": "print(42)", "language": "python", "timeout": expected,
    }


def test_oversized_timeout_is_refused_before_broker():
    broker, reply, _ = _run("/run " + "9" * 5000, ["print(1)"])
    assert broker.calls == []
    assert "Invalid timeout" in reply


@pytest.mark.parametrize("fence", ["~~~python3", "```` python file=demo.py", "``` PYTHON"])
@pytest.mark.parametrize("command", ["/run", "/run_code"])
def test_explicit_variant_fences_use_shared_extractor(command, fence):
    marker = "~" * 3 if fence.startswith("~") else "`" * (4 if fence.startswith("````") else 3)
    broker, _, _ = _run(f"{command} {fence}\nprint('explicit')\n{marker}")
    assert broker.calls[0]["args"] == {"code": "print('explicit')", "language": "python"}


def test_explicit_json_is_authoritative_and_does_not_read_history():
    prompt = '/run_code {"code":"print(9)","language":"python","timeout":7}'
    plan = resolve_client_slash_command(prompt)
    assert plan is not None

    def forbidden_sources():
        raise AssertionError("Explicit code must not resolve previous history")
        yield ""

    completed, error = complete_client_run_plan(
        plan, prompt, sources=forbidden_sources(), extract=grounding.extract_runnable_code_block,
    )
    assert error is None
    assert completed.args == {"code": "print(9)", "language": "python", "timeout": 7}
    assert plan.args == completed.args and plan.args is not completed.args


def test_explicit_unfenced_code_keeps_its_source():
    broker, _, _ = _run("/run_code print(1)\nprint(2)", ["print('old')"])
    assert broker.calls[0]["args"]["code"] == "print(1)\nprint(2)"


def test_explicit_python3_language_prefix_canonicalizes_to_python():
    broker, _, _ = _run("/run_code python3 print(3)")
    assert broker.calls[0]["args"] == {"code": "print(3)", "language": "python"}


def test_explicit_indented_fence_preserves_nested_program():
    prompt = "/run_code\n  ```python\n  def f():\n      return 4\n  print(f())\n  ```"
    broker, _, _ = _run(prompt)
    assert broker.calls[0]["args"]["code"] == "def f():\n    return 4\nprint(f())"


@pytest.mark.parametrize("newline,blank", [("\n", ""), ("\n", " \t"), ("\r\n", ""), ("\r\n", " \t")])
def test_blank_lines_before_explicit_fence_preserve_opener_indentation(newline, blank):
    prompt = newline.join([
        "/run_code", blank, "  ~~~python", "  def f():", "      return 4",
        "  print(f())", "  ~~~",
    ])
    broker, _, _ = _run(prompt)
    assert broker.calls[0]["args"]["code"] == "def f():\n    return 4\nprint(f())"


def test_leading_prose_is_not_skipped_to_find_explicit_fence():
    prompt = "/run_code\n\nExplanation:\n~~~python\nprint(1)\n~~~"
    plan = resolve_client_slash_command(prompt)
    assert plan is not None

    def unexpected_extract(_source):
        raise AssertionError("Only blank lines may be skipped before fence detection")

    completed, error = complete_client_run_plan(
        plan, prompt, sources=(), extract=unexpected_extract,
    )
    assert error is None
    assert completed.args["code"] == "Explanation:\n~~~python\nprint(1)\n~~~"


@pytest.mark.parametrize("language", ["cpp", "lean", "unknown"])
def test_unsupported_explicit_fence_is_refused_before_broker(language):
    broker, reply, handoffs = _run(f"/run_code ~~~{language}\nprint(1)\n~~~")
    assert broker.calls == [] and handoffs == []
    assert "Unsupported language" in reply or "No complete runnable code" in reply


def test_incomplete_fence_is_refused_before_broker():
    broker, reply, _ = _run("/run_code ````python\nprint(1)\n```")
    assert broker.calls == []
    assert "No complete runnable code" in reply


def test_empty_json_code_does_not_fall_back_to_history():
    broker, reply, _ = _run('/run_code {"code":""}', ["print('old')"])
    assert broker.calls == []
    assert "Code is required" in reply


def test_newest_supported_source_is_selected_once():
    broker, _, _ = _run("/run", ["No code here.", "print('new')", "print('old')"])
    assert broker.calls[0]["args"]["code"] == "print('new')"


def test_javascript_history_is_canonicalized_for_client():
    broker, _, _ = _run("/run_code", ["~~~javascript\nconsole.log(4)\n~~~"])
    assert broker.calls[0]["args"] == {"code": "console.log(4)", "language": "js"}


def test_http_chat_route_binds_scoped_messages_and_state(monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    monkeypatch.setattr(chat_routes, "rate_limit_account", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(chat_routes, "meter_account_usage", lambda *_a, **_kw: (True, ""))
    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness()
    broker = RecordingBroker()
    serve_mod._CLIENT_TOOL_BROKER = broker
    serve_mod.grounding = grounding
    serve_mod._state_or_legacy = lambda value: value
    serve_mod._answer_only = lambda value: value
    serve_mod._history_from_messages = lambda msgs: list(msgs[:-1])
    serve_mod._run_sources_from_messages = (
        lambda msgs, state=None: slash_helpers.run_sources_from_messages(
            serve_mod, msgs, state=state,
        )
    )
    serve_mod.server._http_chat_tools = lambda: types.SimpleNamespace(
        negotiate_client_exec=lambda *_a, **_kw: (True, None),
        resolve_client_slash_for_request=lambda prompt_text, **_kw: resolve_client_slash_command(
            prompt_text,
        ),
        run_client_slash_turn=chat_tools_wiring.run_client_slash_turn,
        account_default_project=lambda *_a: "default",
        build_http_chat_tool_turn=lambda **_kw: None,
    )
    state, _ = serve_mod._acquire_http_conversation_state()
    state.last_run_source = "print('state')"

    # 1. Prior assistant message in the request history takes precedence over state.
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "sonder",
            "messages": [
                {"role": "assistant", "content": "~~~python3\nprint('history')\n~~~"},
                {"role": "user", "content": "/run 20"},
            ],
        },
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert len(broker.calls) == 1
    assert broker.calls[0]["args"] == {
        "code": "print('history')",
        "language": "python",
        "timeout": 20,
    }
    assert payloads[-1][0] == 200

    # 2. Without inline assistant history, fallback reads conversation state.
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "sonder",
            "messages": [{"role": "user", "content": "/run"}],
        },
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert len(broker.calls) == 2
    assert broker.calls[1]["args"] == {
        "code": "print('state')",
        "language": "python",
    }

    # 3. history="client" strictly consults only sent messages (never state or legacy fallback).
    legacy_state = types.SimpleNamespace(
        last_run_source="print('legacy')",
        last_response="print('legacy')",
    )
    serve_mod._state_or_legacy = lambda value: legacy_state if value is None else value
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "sonder",
            "history": "client",
            "messages": [{"role": "user", "content": "/run"}],
        },
        {"role": "admin", "authorized": True, "account": None},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert len(broker.calls) == 2
    assert "No runnable code" in payloads[-1][1]["choices"][0]["message"]["content"]
