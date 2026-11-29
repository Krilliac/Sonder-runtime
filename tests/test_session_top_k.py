"""Per-session top-k sampling: the range rule, the store, /topk, the GUI
slider's chat-body field, and that the value reaches the model call's options."""
from __future__ import annotations

import pytest

import server
import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.adapters import chat_run_backend, chat_top_k
from sonder_runtime.application.session import top_k_settings
from sonder_runtime.application.session.top_k_settings import SessionTopKStore, top_k_command
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.domain.sampling_top_k import check_top_k, parse_top_k_setting


@pytest.fixture(autouse=True)
def _clean_store():
    top_k_settings.STORE.clear()
    yield
    top_k_settings.STORE.clear()


# --- the range rule: whole numbers 1..200, nothing clamped --------------------


@pytest.mark.parametrize("value", [1, 20, 40, 200])
def test_in_range_values_pass(value):
    assert check_top_k(value) == value


def test_none_is_unset():
    assert check_top_k(None) is None


@pytest.mark.parametrize(
    "value",
    [0, -1, 201, 10 ** 400, True, False, 40.0, 40.5, float("nan"), "40", [40]],
)
def test_out_of_range_or_wrong_type_is_refused(value):
    with pytest.raises(InvalidInput, match="from 1 to 200"):
        check_top_k(value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("40", 40), (" 1 ", 1), ("200", 200), ("auto", None), ("AUTO", None),
     ("default", None), ("off", None)],
)
def test_parse_setting(text, expected):
    assert parse_top_k_setting(text) == expected


@pytest.mark.parametrize("text", ["", "many", "0", "201", "-3", "40.5", "nan", "1e2"])
def test_parse_setting_refuses(text):
    with pytest.raises(InvalidInput):
        parse_top_k_setting(text)


# --- the per-session store ----------------------------------------------------


def test_sessions_are_independent_and_auto_clears():
    store = SessionTopKStore()
    store.set("a", 20)
    store.set("b", 50)
    assert (store.get("a"), store.get("b"), store.get("c")) == (20, 50, None)
    store.set("a", None)
    assert store.get("a") is None
    assert store.get("b") == 50


@pytest.mark.parametrize("session", ["", "  ", "none", None])
def test_no_session_cannot_hold_a_value(session):
    store = SessionTopKStore()
    with pytest.raises(InvalidInput, match="top-k needs a conversation session"):
        store.set(session, 20)
    assert store.get(session) is None


def test_store_refuses_out_of_range_and_floats():
    store = SessionTopKStore()
    for bad in (0, 201, 20.0, True):
        with pytest.raises(InvalidInput):
            store.set("a", bad)
    assert store.get("a") is None


def test_store_is_bounded_least_recently_used_first():
    store = SessionTopKStore(max_sessions=2)
    store.set("a", 1)
    store.set("b", 2)
    store.get("a")
    store.set("c", 3)
    assert store.get("b") is None
    assert (store.get("a"), store.get("c")) == (1, 3)


def test_top_k_store_is_separate_from_the_temperature_store():
    from sonder_runtime.application.session import temperature_settings

    temperature_settings.STORE.clear()
    top_k_settings.STORE.set("s", 40)
    assert temperature_settings.STORE.get("s") is None


# --- /topk --------------------------------------------------------------------


def test_topk_command_show_set_show_clear():
    store = SessionTopKStore()
    assert top_k_command("", "s1", store=store).startswith("top-k: auto (source: preset")
    assert top_k_command("40", "s1", store=store) == "top-k: 40 for this session"
    assert top_k_command("", "s1", store=store) == "top-k: 40 (source: session)"
    assert top_k_command("", "s2", store=store).startswith("top-k: auto")
    assert top_k_command("auto", "s1", store=store) == (
        "top-k: auto for this session (the model default applies)"
    )
    assert store.get("s1") is None


@pytest.mark.parametrize("arg", ["0", "201", "-1", "4.5", "nan", "many"])
def test_topk_command_refuses_and_keeps_the_old_value(arg):
    store = SessionTopKStore()
    store.set("s1", 30)
    reply = top_k_command(arg, "s1", store=store)
    assert reply.startswith("refused /topk:")
    assert "usage: /topk" in reply
    assert store.get("s1") == 30


def test_topk_command_without_a_session_refuses_to_set():
    reply = top_k_command("5", "none", store=SessionTopKStore())
    assert reply.startswith("refused /topk")


def test_control_command_handles_topk_per_session(monkeypatch):
    monkeypatch.setattr(server.command_catalog, "console_tools", lambda: {})
    assert server.control_command("/topk 25", session="thread-a") == "top-k: 25 for this session"
    assert top_k_settings.STORE.get("thread-a") == 25
    assert top_k_settings.STORE.get("thread-b") is None
    assert server.control_command("/topk", session="thread-a") == "top-k: 25 (source: session)"


def test_http_slash_topk_uses_the_storage_session():
    reply = ts._handle_slash(
        "/topk 15", context={"mode": "local-open", "authorized": True},
        storage_session="acct:thread-x",
    )
    assert reply == "top-k: 15 for this session"
    assert top_k_settings.STORE.get("acct:thread-x") == 15


# --- the chat-body field helpers ----------------------------------------------


def test_session_field_absent_number_and_auto():
    assert chat_top_k.session_field(None, "s") == (False, None)
    assert chat_top_k.session_field(40, "s") == (True, 40)
    assert chat_top_k.session_field("auto", "s") == (True, None)
    assert chat_top_k.session_field("25", "s") == (True, 25)


@pytest.mark.parametrize("value", [0, 201, -5, 4.5, 40.0, True, False, "hot", [5], {}])
def test_session_field_refuses_garbage(value):
    with pytest.raises(InvalidInput):
        chat_top_k.session_field(value, "s")


def test_session_field_needs_a_session():
    with pytest.raises(InvalidInput, match="session"):
        chat_top_k.session_field(20, "none")


def test_resolve_turn_top_k_reads_the_session():
    assert chat_top_k.resolve_turn_top_k(session="s-r") is None
    top_k_settings.STORE.set("s-r", 33)
    assert chat_top_k.resolve_turn_top_k(session="s-r") == 33


# --- the value reaches the model call -------------------------------------------


def _capture_chat_request(monkeypatch):
    payloads = []

    def fake_chat_request(payload, **_kwargs):
        payloads.append(payload)
        return {"message": {"content": "ok"}, "model": payload["model"]}, "ok"

    monkeypatch.setattr(server, "_chat_request", fake_chat_request)
    return payloads


def test_make_generate_sends_top_k_in_the_options(monkeypatch):
    payloads = _capture_chat_request(monkeypatch)
    gen = server._make_generate("local:latest", "sys", None, 64, 4096, top_k=40)
    assert gen("hello") == "ok"
    assert payloads[0]["options"]["top_k"] == 40


def test_make_generate_sends_top_k_to_hosted_models_too(monkeypatch):
    payloads = _capture_chat_request(monkeypatch)
    monkeypatch.setattr(server, "_chat_request_with_cloud_fallback",
                        lambda payload, **_kw: (
                            payloads.append(payload) or {"message": {"content": "ok"}, "model": "m"},
                            "ok", "m"))
    gen = server._make_generate("m-cloud", "sys", None, 64, 4096, cloud=True, top_k=7)
    gen("hello")
    assert payloads[0]["options"]["top_k"] == 7


def test_make_generate_omits_top_k_on_auto(monkeypatch):
    payloads = _capture_chat_request(monkeypatch)
    server._make_generate("local:latest", "sys", None, 64, 4096)("hello")
    assert "top_k" not in payloads[0]["options"]


@pytest.mark.parametrize("bad", [0, 201, True, 4.0])
def test_make_generate_refuses_a_bad_top_k(bad):
    with pytest.raises(InvalidInput):
        server._make_generate("local:latest", "sys", None, 64, 4096, top_k=bad)


def test_chat_tool_turn_options_carry_top_k(monkeypatch):
    seen = []

    class _Manifest:
        tools = ("t",)

    class _Active:
        manifest = _Manifest()

    from sonder_runtime.application.chat import tool_loop

    monkeypatch.setattr(tool_loop, "current_turn", lambda: _Active())

    def fake_run(active, **kwargs):
        seen.append(kwargs["options"])

        class _Outcome:
            content = "done"

        return _Outcome()

    monkeypatch.setattr(chat_run_backend, "run_chat_tool_turn", fake_run)
    common = dict(
        chat_request=None, model="m", num_predict=8, num_ctx=None, keep_alive=None,
        local_options_fn=lambda t, np, nc: {"num_predict": np, "num_ctx": nc},
        system="", prompt="p", history=None,
    )
    for cloud in (False, True):
        assert chat_run_backend.maybe_answer_chat_tools(
            cloud=cloud, temperature=None, top_k=12, **common) == (True, "done")
        assert chat_run_backend.maybe_answer_chat_tools(
            cloud=cloud, temperature=None, **common) == (True, "done")
    assert [o.get("top_k") for o in seen] == [12, None, 12, None]


# --- serve path: the session's top-k reaches the generator ----------------------


def _install_serve_fakes(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "control_command", lambda *a, **k: None)
    monkeypatch.setattr(server, "_web_denial_guard", lambda *a, **k: None)
    monkeypatch.setattr(server.web_tools, "enabled", lambda: False)
    monkeypatch.setattr(
        server, "_serve_target", lambda *_a: ("local:latest", False, False, "general"),
    )
    monkeypatch.setattr(server, "_build_system", lambda *a, **k: "sys")
    monkeypatch.setattr(server, "_should_learn", lambda *_a: False)
    monkeypatch.setattr(server, "_cache_model_revision", lambda _model: "")
    monkeypatch.setattr(server, "_resolve_project", lambda *_a: None)
    monkeypatch.setattr(server, "_capture_turn", lambda *a, **k: None)
    monkeypatch.setattr(
        server, "_apply_code_gate",
        lambda response, interaction_id=None, regenerate=None: (response, None, False),
    )

    def make_generate(model, system, temperature, num_predict, num_ctx, **kwargs):
        def generate(prompt, history=None):
            calls.append(kwargs.get("top_k"))
            return "answer"

        generate.last_usage = {}
        return generate

    monkeypatch.setattr(server, "_make_generate", make_generate)
    return calls


def test_serve_turn_sends_no_top_k_by_default_and_the_session_value_when_set(monkeypatch):
    calls = _install_serve_fakes(monkeypatch)
    server._answer_with_history_impl("hello", [], tier="general", session="k1")
    top_k_settings.STORE.set("k1", 64)
    server._answer_with_history_impl("hello", [], tier="general", session="k1")
    assert calls == [None, 64]


# --- the GUI slider's chat-body field -------------------------------------------

from tests.test_serve_contract_consistency import _chat, _http_server  # noqa: E402


def _stored_values():
    return dict(top_k_settings.STORE._values)


def test_session_top_k_field_sets_and_clears_the_session(monkeypatch):
    with _http_server(monkeypatch, []) as port:
        status, _ = _chat(port, model="sonder", session="gui-1", session_top_k=40)
        assert status == 200
        stored = _stored_values()
        assert list(stored.values()) == [40]
        assert any("gui-1" in key for key in stored)
        status, _ = _chat(port, model="sonder", session="gui-1")  # absent: kept
        assert status == 200
        assert list(_stored_values().values()) == [40]
        status, _ = _chat(port, model="sonder", session="gui-1", session_top_k="auto")
        assert status == 200
        assert _stored_values() == {}


@pytest.mark.parametrize("value", [0, 201, -1, 4.5, 40.0, "hot", True, [5], "nan"])
def test_bad_session_top_k_is_a_400_and_no_model_call(monkeypatch, value):
    answers = []
    with _http_server(monkeypatch, answers) as port:
        status, payload = _chat(port, model="sonder", session="gui-2", session_top_k=value)
    assert status == 400
    assert "session_top_k" in payload["error"]["message"]
    assert answers == []
    assert _stored_values() == {}


def test_session_top_k_without_a_session_is_a_400(monkeypatch):
    answers = []
    with _http_server(monkeypatch, answers) as port:
        status, payload = _chat(port, model="sonder", session_top_k=20)
    assert status == 400
    assert answers == []


# --- ASCII digits only, and the plain-language rules --------------------------


@pytest.mark.parametrize("text", ["4_0", "+40", "٤٠", "４０", "4 0"])
def test_parse_setting_accepts_only_ascii_digits(text):
    with pytest.raises(InvalidInput, match="whole number from 1 to 200"):
        parse_top_k_setting(text)


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("set top k to 40", "/topk 40"),
        ("set top-k to 40", "/topk 40"),
        ("please set my sampling top-k to 5", "/topk 5"),
        ("set top-k to auto", "/topk auto"),
        ("set top k to default", "/topk auto"),
        ("reset top-k", "/topk auto"),
        ("clear the top k to auto", "/topk auto"),
        ("show my top-k", "/topk"),
        ("what is the current top k?", "/topk"),
    ],
)
def test_repl_router_maps_plain_language_top_k(prompt, expected):
    from sonder_runtime.interfaces.repl import command_router

    assert command_router.resolve(prompt) == expected


@pytest.mark.parametrize(
    "prompt", ["set top k to 0", "set top-k to 201", "set top-k to 4.5", "set top k to ٤٠",
               "set top-k to many", "how do I pick the top k results in SQL?"],
)
def test_repl_router_leaves_bad_top_k_to_the_model(prompt):
    from sonder_runtime.interfaces.repl import command_router

    assert command_router.resolve(prompt) is None
