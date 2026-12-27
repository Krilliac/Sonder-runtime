"""Integration tests for sonder's conversation memory, with Ollama stubbed out."""
import sonder_runtime.adapters.embeddings as embeddings
import pytest
import server
from tests.support.si_server_stub import bind_fake_si_post


@pytest.fixture
def stub(monkeypatch, tmp_path):
    """Point the DB at a temp file, stub Ollama /api/chat, and disable embeddings."""
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    # No sonder alias -> resolve to the base coder model (no network needed).
    monkeypatch.setattr(server, "_get", lambda path: {"models": [{"name": "qwen2.5:3b"}]})
    monkeypatch.setattr(embeddings, "embed", lambda text: None)  # no recall, no vectors

    calls = []

    def fake_post(path, payload):
        calls.append(payload)
        return {"message": {"content": "ECHO"}}

    bind_fake_si_post(
        monkeypatch,
        server,
        fake_post,
        models=("qwen2.5:3b",),
        default_model="qwen2.5:3b",
    )
    return calls


def _answer_payload(calls, prompt):
    """The /api/chat payload for `prompt`'s answer.

    The final user message is the *augmented* prompt (facts/lessons/recalls prepended,
    task last), so it ends with the raw prompt rather than equalling it.
    """
    for p in calls:
        if p["messages"][-1]["content"].rstrip().endswith(prompt):
            return p
    raise AssertionError("no chat call for prompt %r" % prompt)


def _contents(payload):
    return [m["content"] for m in payload["messages"]]


def test_followup_sees_prior_turn(stub):
    server.sonder("first question", session="S1")
    server.sonder("second question", session="S1")
    p2 = _answer_payload(stub, "second question")
    contents = _contents(p2)
    assert "first question" in contents   # prior user turn threaded
    assert "ECHO" in contents             # prior assistant turn threaded


def test_memory_on_by_default_shared_session(stub):
    server.sonder("q1")   # no session -> DEFAULT_SESSION
    server.sonder("q2")
    p2 = _answer_payload(stub, "q2")
    assert "q1" in _contents(p2)


def test_session_none_is_single_turn(stub):
    server.sonder("first", session="none")
    server.sonder("solo", session="none")
    p = _answer_payload(stub, "solo")
    # Only the current user turn — no system (empty) and no prior history.
    contents = _contents(p)
    assert contents[-1] == "solo"
    assert "first" not in contents


def test_isolated_sessions_do_not_bleed(stub):
    server.sonder("alpha", session="A")
    server.sonder("beta", session="B")
    p = _answer_payload(stub, "beta")
    assert "alpha" not in _contents(p)


def test_first_turn_gets_a_title(stub):
    server.sonder("build a fibonacci function", session="T")
    out = server.sonder_sessions()
    assert "T" in out
    # title came from the stubbed model ("ECHO")
    conn = server._open_db()
    try:
        import memory_store
        sess = memory_store.get_session(conn, "T")
    finally:
        conn.close()
    assert sess["title"]  # non-empty


def test_remember_fact_is_injected_for_project(stub):
    server.sonder_remember_fact("this project uses MSVC", project="proj")
    server.sonder("compile it", session="X", project="proj")
    p = _answer_payload(stub, "compile it")
    joined = "\n".join(_contents(p))
    assert "this project uses MSVC" in joined


def test_learned_preference_is_injected_next_turn(stub):
    server.sonder("I prefer concise status updates.", session="P")
    server.sonder("what changed?", session="P")

    p = _answer_payload(stub, "what changed?")
    joined = "\n".join(_contents(p))
    assert "User preference: User prefers concise status updates." in joined


def test_fact_not_injected_when_project_none(stub):
    server.sonder_remember_fact("secret fact", project="proj")
    server.sonder("do it", session="Y", project="none")
    p = _answer_payload(stub, "do it")
    assert "secret fact" not in "\n".join(_contents(p))


def test_sessions_list_reflects_turns(stub):
    server.sonder("one", session="Z")
    server.sonder("two", session="Z")
    out = server.sonder_sessions()
    assert "Z" in out
    assert "2 turns" in out


def test_sonder_remember_fact_rejects_empty(stub):
    assert server.sonder_remember_fact("   ").startswith("ERROR")


def test_forget_fact_requires_exact_confirmation_and_project_scope(stub):
    remembered = server.sonder_remember_fact("stale probe", project="proj")
    fact_id = remembered.rsplit("id=", 1)[1]

    assert "confirmation required" in server.sonder_forget_fact(fact_id, project="proj")
    assert "Forgot fact" in server.sonder_forget_fact(
        fact_id, project="proj", confirm=fact_id,
    )
    server.sonder("answer this", session="forget", project="proj")
    assert "stale probe" not in "\n".join(_contents(_answer_payload(stub, "answer this")))


def test_long_thread_summarizes_overflow(stub, monkeypatch):
    import memory_store
    monkeypatch.setattr(server, "MAX_TURNS", 2)  # small cap so overflow triggers fast
    for i in range(4):
        server.sonder("turn %d" % i, session="L")
    p = _answer_payload(stub, "turn 3")
    contents = _contents(p)
    # Oldest turns are folded into a summary system message instead of being sent raw.
    assert any("Earlier in this conversation:" in c for c in contents)
    # Only the last MAX_TURNS turns remain verbatim (turn 1 and turn 2), not turn 0.
    assert not any(c == "turn 0" for c in contents)
    conn = server._open_db()
    try:
        sess = memory_store.get_session_project_summary(
            conn, "L", server.DEFAULT_PROJECT,
        )
    finally:
        conn.close()
    assert sess["summary"]
    assert sess["summarized_through"]


def test_remember_fact_routes_through_unit_of_work(stub, monkeypatch):
    """SPEC-3: fact persistence goes through the UnitOfWork port, bound to
    the server's database path (which tests repoint)."""
    from sonder_runtime.adapters.unit_of_work import UnitOfWorkAdapter as LegacyUnitOfWork

    seen = {}

    class _RecordingUow(LegacyUnitOfWork):
        def __init__(self, db_path=None):
            seen["db_path"] = db_path
            super().__init__(db_path)

    class _App:
        unit_of_work = _RecordingUow

    monkeypatch.setattr(server, "_application", lambda: _App())
    out = server.sonder_remember_fact("uses ninja", project="proj")
    assert out.startswith("Remembered fact")
    assert seen["db_path"] == server._DB_PATH


def test_wrap_chat_tools_generate_clears_stale_token_attrs_on_tool_handled_turn(monkeypatch):
    from sonder_runtime.adapters import chat_run_backend

    def _fallback(prompt, _hist=None):
        _fallback.last_response_meta = {"model": "local"}
        _fallback.last_tokens_in = 11
        _fallback.last_tokens_out = 22
        _fallback.last_token_source = "usage"
        return "fallback:" + prompt

    handled_state = {"handled": False}
    monkeypatch.setattr(
        chat_run_backend,
        "maybe_answer_chat_tools",
        lambda **_kw: (handled_state["handled"], "tool-reply" if handled_state["handled"] else None),
    )
    gen = chat_run_backend.wrap_chat_tools_generate(
        _fallback,
        chat_request=lambda *_a, **_kw: ({}, None),
        model="local",
        cloud=False,
        temperature=0.0,
        num_predict=64,
        num_ctx=None,
        keep_alive="5m",
        local_options_fn=lambda *_a: {},
        system="sys",
    )
    assert gen("first") == "fallback:first"
    assert gen.last_tokens_in == 11
    assert gen.last_tokens_out == 22
    assert gen.last_token_source == "usage"
    assert gen.last_response_meta == {"model": "local"}

    handled_state["handled"] = True
    assert gen("second") == "tool-reply"
    assert gen.last_tokens_in is None
    assert gen.last_tokens_out is None
    assert gen.last_token_source is None
    assert gen.last_response_meta is None

