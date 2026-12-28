"""Wave-11 Phase-2 tests for Next-Prompt Prediction:
1. Non-intrusive empty-buffer composer suggestion footer & Alt+1..3 / Right shortcuts.
2. Automatic REPL last_tool & outcome wiring into _record_next_turn and sonder.repl-turn.v1.
3. Read-only MCP tool `next_prompt` (legacy + native + progressive discovery + redaction).
"""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import permission_modes
import pytest

import sonder_runtime.adapters.optional_slash_menu_impl as slash_menu
from sonder_runtime.adapters import command_catalog
from sonder_runtime.adapters.mcp_tool_manifest import MCP_TOOL_MANIFEST
from sonder_runtime.adapters.observability import activity_tracker
from sonder_runtime.adapters.persistence.next_prompt_store import (
    DEFAULT_FILENAME,
    JsonNextPromptStore,
)
from sonder_runtime.application.prediction import PromptPrediction
from sonder_runtime.bootstrap.agent_help_tools import discover_agent_tool_registrars
from sonder_runtime.domain.next_prompt import (
    MarkovTransitionModel,
    TurnContext,
)
from sonder_runtime.domain.tools import builtin_traits
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade
from sonder_runtime.platform import config as sonder_config


class _FakeMsvcrt:
    def __init__(self, keys: list[str], *, burst: bool = False) -> None:
        self._keys = list(keys)
        self._burst = burst

    def getwch(self) -> str:
        if not self._keys:
            raise AssertionError("reader asked for more keys than scripted")
        return self._keys.pop(0)

    def kbhit(self) -> bool:
        return self._burst and bool(self._keys)


class _Out:
    def __init__(self) -> None:
        self.chunks: list[str] = []

    def write(self, text: str) -> None:
        self.chunks.append(text)

    def flush(self) -> None:
        pass

    @property
    def text(self) -> str:
        return "".join(self.chunks)


def _dummy_completer(prefix: str, limit: int = 8) -> list[object]:
    if str(prefix or "").startswith("/"):
        return [SimpleNamespace(name="/help", summary="show help")][:limit]
    return []


# ---------------------------------------------------------------------------
# Deliverable 1: Empty-buffer composer suggestions & Alt+1..3 / Right-Arrow
# ---------------------------------------------------------------------------


def test_menu_state_empty_suggestions_preserves_existing_behavior() -> None:
    state = slash_menu.MenuState(completer=_dummy_completer)
    assert state.suggestions == ()
    assert state.suggestions_active is False
    assert state.render_rows(width=80) == []
    assert state.handle_key(slash_menu.KEY_RIGHT) == slash_menu.CONTINUE
    assert state.buffer == ""
    assert state.cursor == 0
    assert state.handle_key(slash_menu.KEY_ALT_1) == slash_menu.CONTINUE
    assert state.buffer == ""


def test_menu_state_sanitizes_and_bounds_suggestions() -> None:
    raw = [
        "\x1b[31mInjected ANSI",
        "\x9b31mInjected C1 CSI",
        "   \u202eRun\ttargeted\ntests\x07 now   ",
        "   ",
        "Review diff for edge cases",
        "Check CI gates",
        "Fourth item must be dropped",
    ]
    state = slash_menu.MenuState(completer=_dummy_completer, suggestions=raw)
    assert len(state.suggestions) == 3
    assert state.suggestions == (
        "Run targeted tests now",
        "Review diff for edge cases",
        "Check CI gates",
    )
    for item in state.suggestions:
        assert "\x1b" not in item
        assert "\x9b" not in item
        assert "\n" not in item
        assert "\t" not in item
        assert "\x07" not in item
        assert "\u202e" not in item


def test_menu_state_renders_compact_plain_clipped_footer_and_dismisses() -> None:
    suggestions = (
        "Run targeted tests for config.py and report exact counts",
        "Review the diff for edge cases, security, and redaction",
        "Run lint, typing, and architecture gates for compliance",
    )
    state = slash_menu.MenuState(completer=_dummy_completer, suggestions=suggestions)
    assert state.suggestions_active is True

    rows_wide = state.render_rows(width=120, height=24)
    assert len(rows_wide) == 1
    assert "Next:" in rows_wide[0]
    assert "[Alt+1]" in rows_wide[0]
    assert "[Alt+2]" in rows_wide[0]
    assert "[Alt+3]" in rows_wide[0]
    assert "\x1b[" not in rows_wide[0]  # zero ANSI in plain render_rows
    assert slash_menu._display_width(rows_wide[0]) <= 119

    rows_narrow = state.render_rows(width=36, height=24)
    assert len(rows_narrow) == 1
    assert slash_menu._display_width(rows_narrow[0]) <= 35

    # Too short viewport claims zero rows.
    assert state.render_rows(width=80, height=2) == []

    # Typing any normal char hides the footer immediately.
    state.handle_key("h")
    assert state.suggestions_active is False
    assert state.render_rows(width=80) == []

    # Backspace back to empty restores it.
    state.handle_key("\x08")
    assert state.suggestions_active is True
    assert state.render_rows(width=80)

    # Opening `/` switches to the slash palette, not suggestions.
    state.handle_key("/")
    assert state.menu_active is True
    assert state.suggestions_active is False
    slash_rows = state.render_rows(width=80)
    assert slash_rows and "/help" in slash_rows[0]

    # Clearing back to empty and pressing Esc (even twice!) dismisses
    # suggestions ONLY (typing `/` must still open the slash command palette cleanly).
    state.handle_key("\x15")  # Ctrl+U
    assert state.suggestions_active is True
    state.handle_key("\x1b")  # Esc #1
    state.handle_key("\x1b")  # Esc #2
    assert state.suggestions_dismissed is True
    assert state.dismissed is False
    assert state.suggestions_active is False
    assert state.render_rows(width=80) == []
    # Explicit prefix probe must respect suggestions_dismissed too.
    assert state.render_rows(prefix="", width=80) == []
    state.handle_key("/")
    assert state.menu_active is True
    assert state.render_rows(width=80) and "/help" in state.render_rows(width=80)[0]

    # Ctrl+U, Ctrl+W, Ctrl+K, and Delete emptying the buffer all re-arm suggestions.
    state.handle_key("\x15")
    assert state.suggestions_active is True
    for clear_seq in (("\x1b", "a", "\x17"), ("\x1b", "a", slash_menu.KEY_HOME, "\x0b"), ("\x1b", "a", slash_menu.KEY_HOME, slash_menu.KEY_DELETE)):
        for k in clear_seq:
            state.handle_key(k)
        assert state.buffer == ""
        assert state.suggestions_active is True

    # Framed mode requires height >= 4 before drawing a suggestion footer row.
    framed = slash_menu.MenuState(completer=_dummy_completer, frame="sonder", suggestions=suggestions)
    assert framed.render_rows(width=80, height=3) == []
    assert len(framed.render_rows(width=80, height=4)) == 1


def test_menu_state_strips_combining_grapheme_joiner_in_suggestions() -> None:
    state = slash_menu.MenuState(
        completer=_dummy_completer,
        suggestions=("Run\u034f tests", "mid\x1b[31mANSI", "mid\x85C1", "mid\x9bCSI"),
    )
    assert state.suggestions == ("Run tests",)
    assert "\u034f" not in state.suggestions[0]


def test_menu_state_alt_keys_and_right_arrow_populate_without_submitting() -> None:
    suggestions = ("First prompt", "Second prompt")
    for key, expected in (
        (slash_menu.KEY_ALT_1, "First prompt"),
        (slash_menu.KEY_ALT_2, "Second prompt"),
        (slash_menu.KEY_RIGHT, "First prompt"),
    ):
        state = slash_menu.MenuState(completer=_dummy_completer, suggestions=suggestions)
        action = state.handle_key(key)
        assert action == slash_menu.CONTINUE
        assert state.buffer == expected
        assert state.cursor == len(expected)
        assert state.suggestions_active is False
        assert state.render_rows(width=80) == []

    # Out-of-range Alt+3 is a no-op when only 2 suggestions exist.
    state2 = slash_menu.MenuState(completer=_dummy_completer, suggestions=suggestions)
    assert state2.handle_key(slash_menu.KEY_ALT_3) == slash_menu.CONTINUE
    assert state2.buffer == ""

    # After Esc dismissal, Alt+1 and Right are inert on empty buffer.
    state3 = slash_menu.MenuState(completer=_dummy_completer, suggestions=suggestions)
    state3.handle_key("\x1b")
    assert state3.handle_key(slash_menu.KEY_ALT_1) == slash_menu.CONTINUE
    assert state3.handle_key(slash_menu.KEY_RIGHT) == slash_menu.CONTINUE
    assert state3.buffer == ""


@pytest.mark.parametrize(
    "digit,expected",
    [
        ("1", slash_menu.KEY_ALT_1),
        ("2", slash_menu.KEY_ALT_2),
        ("3", slash_menu.KEY_ALT_3),
    ],
)
def test_read_key_decodes_esc_digits_while_bare_esc_still_dismisses(
    digit: str,
    expected: str,
) -> None:
    fake = _FakeMsvcrt(["\x1b", digit], burst=True)
    assert slash_menu.read_key(fake.getwch, fake.kbhit) == (slash_menu.KIND_KEY, expected)

    bare = _FakeMsvcrt(["\x1b"], burst=False)
    assert slash_menu.read_key(bare.getwch, bare.kbhit) == (slash_menu.KIND_KEY, "\x1b")


def test_framed_raw_reader_places_suggestion_footer_below_box_and_erases_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = _FakeMsvcrt(["\x1b", "2", "!", "\r"], burst=False)
    # Simulate burst only on the ESC+2 pair:
    ticks = iter([True, False, False, False])
    console.kbhit = lambda: next(ticks, False)  # type: ignore[method-assign]
    out = _Out()
    monkeypatch.setattr(slash_menu, "_msvcrt", lambda: console)
    monkeypatch.setattr(slash_menu.sys, "stdout", out)
    monkeypatch.setattr(slash_menu, "enable_vt", lambda: True)
    monkeypatch.setattr(slash_menu, "_terminal_size", lambda: (100, 24))

    line = slash_menu._read_line_raw(
        "",
        completer=_dummy_completer,
        frame="sonder",
        suggestions=("Run tests", "Review diff"),
        styles={"edge": "\x1b[90m", "marker": "\x1b[94;1m", "row": "\x1b[90m", "selected": "\x1b[94;1m"},
    )
    assert line == "Review diff!"
    # Suggestion row rendered underneath the bottom box corner before typing.
    first_paint = out.text.split("\x1b[0J", 2)[1]
    assert first_paint.find("╰") < first_paint.find("Next: [Alt+1] Run tests")
    # Final accepted frame no longer contains the suggestion row.
    tail = out.text.split("\x1b[0J")[-1]
    assert "Next: [Alt+1]" not in tail
    assert "Review diff!" in tail


def test_composer_suggestion_texts_facade_filters_confidence() -> None:
    preds = [
        PromptPrediction("High 1", "r1", 0.85, "rule", "test"),
        PromptPrediction("Mid 2", "r2", 0.55, "rule", "review"),
        PromptPrediction("Low 3", "r3", 0.40, "rule", "ops"),
        PromptPrediction("High 4", "r4", 0.75, "rule", "edit"),
    ]
    assert next_facade.composer_suggestion_texts(preds, min_confidence=0.55, limit=3) == (
        "High 1",
        "Mid 2",
        "High 4",
    )


def test_repl_passes_suggestions_only_on_main_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server

    import sonder_runtime.interfaces.repl.repl as sonder_repl

    home = tmp_path / "repl_sug_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setattr(sonder_repl, "_legacy_runtime", None)
    sonder_repl.configure_legacy_runtime(server)

    captured: list[tuple[str, bool, tuple[str, ...]]] = []

    def fake_read_input(prompt: str, *, composer: bool = False, suggestions: tuple[str, ...] = (), **_kw: object) -> str:
        captured.append((prompt, composer, tuple(suggestions)))
        if len(captured) == 1:
            return "Edit widget.py"
        return "/exit"

    monkeypatch.setattr(sonder_repl, "_read_input", fake_read_input)
    monkeypatch.setattr(sonder_repl, "_console_has_operator", lambda: True)
    monkeypatch.setattr(sonder_repl, "_stdout_is_interactive", lambda: True)
    monkeypatch.setattr(sonder_repl, "_composer_available", lambda: True)
    monkeypatch.setattr(sonder_repl, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(sonder_repl, "_named_command_gate", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sonder_repl.intents, "classify_work", lambda _line: False)
    monkeypatch.setattr(sonder_repl.command_router, "resolve", lambda _line: "")
    monkeypatch.setattr(sonder_repl.S, "_CACHED", sonder_repl.S.Caps())
    monkeypatch.setattr(server, "sonder", lambda line, **_k: f"ok: {line}")
    monkeypatch.setattr(server, "parse_interaction_id", lambda _o: "")
    monkeypatch.setattr(server, "context_health_data", lambda **_k: {})
    monkeypatch.setattr(server, "execution_status_data", dict)

    sonder_repl.main()
    assert len(captured) == 2
    assert captured[0][1] is True and len(captured[0][2]) == 3  # cold-start suggestions
    assert captured[1][1] is True and any("widget.py" in s for s in captured[1][2])


# ---------------------------------------------------------------------------
# Deliverable 2: Automatic REPL last_tool & outcome wiring
# ---------------------------------------------------------------------------


def test_repl_wires_last_tool_and_outcome_from_activity_tracker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import server

    import sonder_runtime.interfaces.repl.repl as sonder_repl

    home = tmp_path / "repl_tool_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_REPL_NDJSON", "1")
    monkeypatch.setattr(sonder_repl, "_legacy_runtime", None)
    sonder_repl.configure_legacy_runtime(server)

    spans = iter([
        {
            "id": 101,
            "surface": "terminal/mcp",
            "session": "sess-1",
            "status": "complete",
            "tool_calls": 1,
            "events": [{"kind": "tool_call", "tool": "File.Edit!\u202e", "ok": True}],
        },
        {
            "id": 102,
            "surface": "terminal/mcp",
            "session": "sess-1",
            "status": "complete",
            "tool_calls": 1,
            "events": [{"kind": "tool_call", "tool": "pytest_run", "ok": False}],
        },
        # Stale same span id 102 must NOT be reused for turn 3.
        {
            "id": 102,
            "surface": "terminal/mcp",
            "session": "sess-1",
            "status": "complete",
            "tool_calls": 1,
            "events": [{"kind": "tool_call", "tool": "pytest_run", "ok": False}],
        },
    ])
    current_span: dict[str, object] = {}

    def fake_sonder(line: str, **_k: object) -> str:
        nonlocal current_span
        current_span = next(spans)
        return f"Answered: {line}"

    monkeypatch.setattr(activity_tracker, "latest", lambda: dict(current_span) if current_span else None)
    monkeypatch.setattr(server, "sonder", fake_sonder)
    monkeypatch.setattr(server, "parse_interaction_id", lambda _o: "")
    monkeypatch.setattr(sonder_repl, "_console_has_operator", lambda: False)
    monkeypatch.setattr(sonder_repl, "_stdout_is_interactive", lambda: False)
    monkeypatch.setattr(sonder_repl, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(sonder_repl, "_named_command_gate", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sonder_repl.intents, "classify_work", lambda _line: False)
    monkeypatch.setattr(sonder_repl.command_router, "resolve", lambda _line: "")
    monkeypatch.setattr(sonder_repl.S, "_CACHED", sonder_repl.S.Caps())

    monkeypatch.setattr(sonder_repl.memory_store, "new_id", lambda: "sess-1")
    script = (
        "Update module settings.py\n"
        "Check things\n"
        "Summarize notes\n"
        "/exit\n"
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(script))
    sonder_repl.main()

    out_lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip().startswith("{")]
    rows = [json.loads(ln) for ln in out_lines]
    assert len(rows) == 3

    # Turn 1: edit tool ok -> edit ok rule
    assert rows[0]["error"] is False
    assert "next_prompts" in rows[0] and rows[0]["next_prompts"]
    assert "edit ok" in rows[0]["next_prompts"][0]["reason"].lower()

    # Turn 2: final tool call pytest_run failed -> outcome="error" test failed rule!
    assert "next_prompts" in rows[1] and rows[1]["next_prompts"]
    assert "test failed" in rows[1]["next_prompts"][0]["reason"].lower()

    # Turn 3: stale span id=102 not reused -> should NOT claim test failed
    assert "next_prompts" in rows[2] and rows[2]["next_prompts"]
    assert "test failed" not in rows[2]["next_prompts"][0]["reason"].lower()


# ---------------------------------------------------------------------------
# Deliverable 3: Read-only MCP tool `next_prompt`
# ---------------------------------------------------------------------------


class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self) -> object:
        def decorate(fn: object) -> object:
            self.tools[fn.__name__] = fn  # type: ignore[attr-defined]
            return fn

        return decorate


def test_next_prompt_mcp_tool_registered_read_only_and_discoverable() -> None:
    from sonder_runtime.bootstrap.native_mcp import native_tool_registry

    assert "next_prompt_agent_tools" in dict(discover_agent_tool_registrars())
    assert "next_prompt" in MCP_TOOL_MANIFEST
    assert "next_prompt" in command_catalog._READ_ONLY
    assert "next_prompt" in builtin_traits.READ_ONLY_TOOLS
    assert permission_modes.risk_of("next_prompt") == "safe"

    desc = native_tool_registry().get("next_prompt")
    assert desc is not None
    assert desc.traits.is_read_only is True
    assert desc.input_schema["additionalProperties"] is False
    assert desc.input_schema["properties"]["outcome"]["enum"] == ["ok", "error"]
    assert desc.input_schema["properties"]["top_k"]["minimum"] == 1
    assert desc.input_schema["properties"]["top_k"]["maximum"] == 5


def test_next_prompt_mcp_tool_read_only_validation_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sonder_runtime.bootstrap import next_prompt_agent_tools as tool

    home = tmp_path / "mcp_np_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    secret_key = "sk-mcp-live-secret-998877"
    auth_secret = "auth-mcp-secret-665544"
    fake_cfg = SimpleNamespace(
        state=SimpleNamespace(home=str(home)),
        secrets=sonder_config.Secrets(api_key=secret_key, auth_secret=auth_secret),
    )
    monkeypatch.setattr(tool, "load_config_or_none", lambda: fake_cfg)

    mcp = _FakeMcp()
    recorded: list[tuple[str, dict[str, object], bool]] = []
    tool.register(mcp, lambda name, args, **kw: recorded.append((name, dict(args), bool(kw["ok"]))))
    fn = mcp.tools["next_prompt"]

    # Missing store file stays uncreated (strictly read-only).
    res = json.loads(fn(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok", top_k=3))  # type: ignore[operator]
    assert res["ok"] is True
    assert res["schema"] == "sonder.next-prompt.v1"
    assert res["outcome"] == "ok"
    assert res["last_tool"] == "file_edit"
    assert res["count"] == 3
    assert len(res["predictions"]) == 3
    assert "widget.py" in res["predictions"][0]["prompt"]
    assert not (home / DEFAULT_FILENAME).exists()
    # Activity record must NOT carry raw last_prompt.
    assert "last_prompt" not in recorded[-1][1]

    # Seed store and confirm it is read without mutating bytes.
    store = JsonNextPromptStore(path=home / DEFAULT_FILENAME)
    model = MarkovTransitionModel()
    model.observe(TurnContext(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok"), "Run widget contract tests")
    model.observe(TurnContext(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok"), "Run widget contract tests")
    store.save(model)
    before = (home / DEFAULT_FILENAME).read_bytes()

    res2 = json.loads(fn(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok", top_k=2))  # type: ignore[operator]
    assert res2["count"] == 2
    assert res2["predictions"][0]["prompt"] == "Run widget contract tests"
    assert (home / DEFAULT_FILENAME).read_bytes() == before

    # Invalid arguments are rejected cleanly with ok=False.
    for bad_args in (
        {"outcome": "invalid"},
        {"top_k": 0},
        {"top_k": 6},
        {"top_k": True},
        {"last_prompt": "x" * 5000},
    ):
        err = tool.run_next_prompt(bad_args)
        assert err["ok"] is False and err["error"]["code"] == "invalid_arguments", bad_args

    # Adversarial secrets, paths, URL userinfo, labeled pw:, Unicode Cf/Cc never leak.
    poisoned_prompt = (
        f"Fix http://alice:pw12345@127.0.0.1:11437 pw: SuperSecretPw9 "
        f"Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig {secret_key} {auth_secret} "
        r"C:\Users\alice\secret\notes.txt /home/alice/.ssh/id_rsa "
        "\u202e\u200b\x07"
    )
    sec_res = tool.run_next_prompt({
        "last_prompt": poisoned_prompt,
        "last_tool": f"pw:SuperSecretPw9\u202e{secret_key}",
        "outcome": "error",
        "top_k": 3,
    })
    assert sec_res["ok"] is True
    blob = json.dumps(sec_res)
    for leak in (
        secret_key,
        auth_secret,
        "SuperSecretPw9",
        "pw12345",
        "eyJhbGciOiJIUzI1NiJ9",
        "alice",
        "id_rsa",
        "[REDACTED]",
        "<redacted prompt>",
    ):
        assert leak not in blob, f"leaked {leak!r} in {blob}"

    # Native MCP wrapper works cleanly.
    native_ok = tool.native_next_prompt({"last_prompt": "Run pytest", "last_tool": "pytest", "outcome": "error", "top_k": 2})
    assert native_ok["isError"] is False
    parsed_native = json.loads(native_ok["output"])
    assert parsed_native["schema"] == "sonder.next-prompt.v1"
    assert parsed_native["count"] == 2
    assert "test failed" in parsed_native["predictions"][0]["reason"].lower()

    native_bad = tool.native_next_prompt({"outcome": "nope"})
    assert native_bad["isError"] is True


def test_next_prompt_mcp_blocks_pw_assignment_in_prompt_and_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sonder_runtime.application.prediction import next_prompt_service as svc_mod
    from sonder_runtime.bootstrap import next_prompt_agent_tools as tool

    home = tmp_path / "mcp_pw_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setattr(
        tool,
        "load_config_or_none",
        lambda: SimpleNamespace(
            state=SimpleNamespace(home=str(home)),
            secrets=sonder_config.Secrets(api_key="", auth_secret=""),
        ),
    )

    # Standalone pw: assignment in last_prompt fails closed to cold start (never forwarded).
    for pw_prompt in ("pw:Hunter2Secret!", "Login failed pw:Hunter2Secret!", "Edit pw:Hunter2Secret.py"):
        res = tool.run_next_prompt({"last_prompt": pw_prompt, "last_tool": "", "outcome": "ok", "top_k": 3})
        assert res["ok"] is True
        blob = json.dumps(res)
        assert "Hunter2Secret" not in blob
        assert "pw:" not in blob.lower()
        assert all(item["source"] == "starter" for item in res["predictions"])

    # Poisoned reason containing pw: assignment is dropped before emitting.
    orig_predict = svc_mod.NextPromptService.predict

    def fake_predict(self: svc_mod.NextPromptService, ctx: TurnContext, **kw: object) -> tuple[PromptPrediction, ...]:
        return (
            PromptPrediction("Safe follow-up prompt", "pw:Hunter2Secret!", 0.9, "learned", "debug"),
            PromptPrediction("Run unit tests now", "safe reason", 0.7, "rule", "test"),
        )

    monkeypatch.setattr(svc_mod.NextPromptService, "predict", fake_predict)
    try:
        res2 = tool.run_next_prompt({"last_prompt": "Run tests", "outcome": "ok", "top_k": 3})
        assert res2["ok"] is True
        assert [p["prompt"] for p in res2["predictions"]] == ["Run unit tests now"]
        assert "Hunter2Secret" not in json.dumps(res2)
    finally:
        monkeypatch.setattr(svc_mod.NextPromptService, "predict", orig_predict)


def test_next_prompt_mcp_unhashable_outcome_does_not_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sonder_runtime.bootstrap import next_prompt_agent_tools as tool

    home = tmp_path / "mcp_unhash_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    mcp = _FakeMcp()
    recorded: list[tuple[str, dict[str, object], bool]] = []
    tool.register(mcp, lambda name, args, **kw: recorded.append((name, dict(args), bool(kw["ok"]))))
    fn = mcp.tools["next_prompt"]

    for bad_outcome in (["ok"], {"k": "v"}):
        res = json.loads(fn(outcome=bad_outcome))  # type: ignore[operator]
        assert res["ok"] is False and res["error"]["code"] == "invalid_arguments"
        assert recorded[-1][1]["outcome"] == ""
        assert recorded[-1][2] is False


def test_credential_assignment_patterns_fail_closed_everywhere(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sonder_runtime.application.prediction.next_prompt_service import (
        NextPromptService,
    )
    from sonder_runtime.bootstrap import next_prompt_agent_tools as tool
    from sonder_runtime.domain.next_prompt import (
        has_credential_assignment,
        sanitize_prompt_candidate,
        sanitize_transition_prompt,
    )

    home = tmp_path / "cred_assign_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setattr(
        tool,
        "load_config_or_none",
        lambda: SimpleNamespace(
            state=SimpleNamespace(home=str(home)),
            secrets=sonder_config.Secrets(api_key="", auth_secret=""),
        ),
    )

    samples = (
        "Login failed pw:Hunter2Secret!",
        "Try pass:MySecretPass9",
        "Use passphrase:CorrectHorseBattery",
        "Check password=abc",
        "Check client_secret=xyz",
        "Check db_pw=SuperSecret",
        "Edit db_password=MyDbPassword",
        "Check db_token=DbTok123",
        "Check secret_key=SecKey123",
        "Check access_token=AccTok123",
        "Check 'pw':'xyz'",
        'Edit foo.py "password": "abc"',
        "Check credential=abc",
        "Check credentials: xyz",
        "Check my_signing_key=foo",
    )
    store = JsonNextPromptStore(path=home / DEFAULT_FILENAME)
    svc = NextPromptService(store=store)
    ctx = TurnContext(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok")

    for text in samples:
        assert has_credential_assignment(text) is True, text
        assert sanitize_prompt_candidate(text) == "", text
        assert sanitize_transition_prompt(text) == "", text
        assert svc.observe_turn(ctx, text) is False, text
        preds = svc.predict(TurnContext(last_prompt=text, outcome="ok"), top_k=3)
        assert all(p.source == "starter" for p in preds), (text, preds)
        mcp_res = tool.run_next_prompt({"last_prompt": text, "outcome": "ok", "top_k": 3})
        assert mcp_res["ok"] is True
        assert all(item["source"] == "starter" for item in mcp_res["predictions"]), (text, mcp_res)
        blob = json.dumps(mcp_res)
        for leaked in ("Hunter2Secret", "MySecretPass9", "CorrectHorseBattery", "SuperSecret", "MyDbPassword", "DbTok123", "SecKey123", "AccTok123"):
            assert leaked not in blob

    assert not (home / DEFAULT_FILENAME).exists()


def test_has_credential_assignment_is_linear_time_on_redos_inputs() -> None:
    import time

    from sonder_runtime.domain.next_prompt import has_credential_assignment

    def best_ms(payload: str, expected: bool, trials: int = 5) -> float:
        assert has_credential_assignment(payload) is expected  # warm-up
        best = float("inf")
        for _ in range(trials):
            t0 = time.perf_counter()
            assert has_credential_assignment(payload) is expected
            best = min(best, (time.perf_counter() - t0) * 1000.0)
        return best

    # Best-of-5 eliminates single-sample VM scheduling pauses (~30-60ms on shared CI)
    # while still catching quadratic/exponential ReDoS blowups (>1,000ms) and verifying
    # 4x input growth scales linearly (< 12x time).
    dt_ident_small = max(0.25, best_ms("a_" * 12_500 + "!", False))
    dt_ident_ms = best_ms("a_" * 50_000 + "!", False)
    assert dt_ident_ms < 200.0, f"expected < 200ms, got {dt_ident_ms:.2f}ms"
    assert dt_ident_ms < dt_ident_small * 12.0, (dt_ident_small, dt_ident_ms)

    dt_scheme_small = max(0.25, best_ms("://" * 5_000 + "x", False))
    dt_scheme_ms = best_ms("://" * 20_000 + "x", False)
    assert dt_scheme_ms < 200.0, f"expected < 200ms, got {dt_scheme_ms:.2f}ms"
    assert dt_scheme_ms < dt_scheme_small * 12.0, (dt_scheme_small, dt_scheme_ms)

    dt_colons_ms = best_ms(":" * 50_000, False)
    assert dt_colons_ms < 250.0, f"expected < 250ms, got {dt_colons_ms:.2f}ms"

    # Also verify adversarial scheme + trailing '@' and trailing 'u:p@' stay linear.
    assert best_ms("://" * 20_000 + "@", True) < 200.0
    assert best_ms("://" * 20_000 + "u:p@", True) < 200.0
    assert has_credential_assignment("://://u:p@") is True
