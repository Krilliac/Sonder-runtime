"""Tests for live reasoning, tool-call, and REPL streaming across Sonder's harness."""
from __future__ import annotations

import io
import json
import threading
import types

import pytest

from sonder_runtime.adapters.inference import sse_stream
from sonder_runtime.application.chat import stream_sink
from sonder_runtime.interfaces.http import live_stream
from sonder_runtime.interfaces.http.facades import chat_helpers
from sonder_runtime.interfaces.repl import repl


def _sse_bytes(frames: list[str]) -> io.BytesIO:
    return io.BytesIO("".join(f"data: {f}\n\n" for f in frames).encode("utf-8"))


def test_sse_stream_forwards_reasoning_tool_calls_and_content_live():
    content_seen: list[str] = []
    reasoning_seen: list[str] = []
    tools_seen: list[dict] = []

    live = stream_sink.LiveTurnStream(
        lambda text: (content_seen.append(text), True)[1],
        write_reasoning=lambda text: (reasoning_seen.append(text), True)[1],
        write_tool_call=lambda delta: (tools_seen.append(delta), True)[1],
    )
    stream = _sse_bytes([
        json.dumps({
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "bonsai-9b",
            "choices": [{"index": 0, "delta": {"reasoning_content": "step 1. "}, "finish_reason": None}],
        }),
        json.dumps({
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "bonsai-9b",
            "choices": [{"index": 0, "delta": {"reasoning": "step 2."}, "finish_reason": None}],
        }),
        json.dumps({
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "bonsai-9b",
            "choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":'},
            }]}, "finish_reason": None}],
        }),
        json.dumps({
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "bonsai-9b",
            "choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0,
                "function": {"arguments": '"Tokyo"}'},
            }]}, "finish_reason": None}],
        }),
        json.dumps({
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "bonsai-9b",
            "choices": [{"index": 0, "delta": {"content": "Sunny"}, "finish_reason": "stop"}],
        }),
        "[DONE]",
    ])

    doc = sse_stream.consume_event_stream(
        stream, live, limit=1 << 20, error_fields=lambda d: ("", ""),
    )
    assert reasoning_seen == ["step 1. ", "step 2."]
    assert len(tools_seen) == 2
    assert content_seen == ["Sunny"]
    assert live.reasoning_forwarded == "step 1. step 2."
    assert live.tool_call_deltas_forwarded == 2
    assert live.any_forwarded is True

    msg = doc["choices"][0]["message"]
    assert msg["content"] == "Sunny"
    assert msg["reasoning_content"] == "step 1. step 2."
    assert msg["tool_calls"] == [{
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city":"Tokyo"}'},
    }]


def test_http_live_stream_respects_expose_reasoning_gate():
    class _FakeHandler:
        def __init__(self) -> None:
            self.wfile = io.BytesIO()
            self._stream_model = "sonder"
            self._early_stream = types.SimpleNamespace(
                lock=threading.Lock(), client_gone=False, completion_id=None,
            )

    # 1. expose_reasoning=False MUST NOT emit reasoning_content deltas over SSE.
    h_hidden = _FakeHandler()
    s_hidden = live_stream.arm(
        h_hidden, chat_helpers.format_sse_chunk, hold_code=False, expose_reasoning=False,
    )
    assert s_hidden is not None
    assert s_hidden.emit_reasoning("secret chain of thought") is True
    assert s_hidden.reasoning_forwarded == ""
    assert s_hidden.reasoning_generated == "secret chain of thought"
    assert h_hidden.wfile.getvalue() == b""

    # 2. expose_reasoning=True streams reasoning_content + tool_calls + content under one id.
    h_vis = _FakeHandler()
    s_vis = live_stream.arm(
        h_vis, chat_helpers.format_sse_chunk, hold_code=False, expose_reasoning=True,
    )
    assert s_vis is not None
    assert s_vis.emit_reasoning("plan A") is True
    assert s_vis.emit_tool_call_delta({
        "index": 0, "id": "call_x", "type": "function",
        "function": {"name": "search", "arguments": "{}"},
    }) is True
    assert s_vis.emit("Answer") is True
    assert live_stream.response_id(h_vis, "fallback-id") == h_vis._early_stream.completion_id

    raw_frames = [
        json.loads(line[6:])
        for line in h_vis.wfile.getvalue().decode("utf-8").splitlines()
        if line.startswith("data: ")
    ]
    assert len(raw_frames) == 3
    assert raw_frames[0]["choices"][0]["delta"] == {"role": "assistant", "reasoning_content": "plan A"}
    assert raw_frames[1]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "search"
    assert raw_frames[2]["choices"][0]["delta"] == {"content": "Answer"}
    assert len({f["id"] for f in raw_frames}) == 1


def test_http_live_stream_reasoning_only_reuses_id_and_omits_duplicate_role():
    class _FakeHandler:
        def __init__(self) -> None:
            self.wfile = io.BytesIO()
            self._stream_model = "sonder"
            self._early_stream = types.SimpleNamespace(
                lock=threading.Lock(), client_gone=False, completion_id=None,
            )

    handler = _FakeHandler()
    live = live_stream.arm(
        handler, chat_helpers.format_sse_chunk, hold_code=False, expose_reasoning=True,
    )
    assert live is not None
    assert live.emit_reasoning("thinking...") is True
    # Content was held/not streamed live; write_stream_body sends final content cleanly.
    live_stream.write_stream_body(
        handler, chat_helpers.format_sse_chunk, "iid-final", "sonder",
        "Final answer", 12, {}, None, None, lock=handler._early_stream.lock,
    )
    frames = [
        json.loads(line[6:])
        for line in handler.wfile.getvalue().decode("utf-8").splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert frames[0]["choices"][0]["delta"] == {"role": "assistant", "reasoning_content": "thinking..."}
    assert frames[1]["choices"][0]["delta"] == {"content": "Final answer"}
    assert frames[0]["id"] == frames[1]["id"] == frames[2]["id"]
    assert frames[2]["sonder_receipt"]["live_stream"]["reasoning_streamed"] is True


def test_repl_live_stream_streams_and_reconciles_without_duplication(monkeypatch, capsys):
    monkeypatch.setattr(repl, "_console_has_operator", lambda: True)
    monkeypatch.setattr(repl, "_stdout_is_interactive", lambda: True)
    monkeypatch.setattr(repl, "_cols", lambda: 80)
    monkeypatch.delenv("SONDER_REPL_NDJSON", raising=False)

    stopped = []

    class _FakeIndicator:
        def stop(self) -> None:
            stopped.append(True)

    live = repl._make_repl_live_stream(_FakeIndicator(), expose_reasoning=True)
    assert live is not None
    assert live.emit_reasoning("checking ") is True
    assert live.emit("Hello ") is True
    assert stopped == [True]

    repl._print_chat_result(
        "Hello world", 0.0, indicator=_FakeIndicator(), live_stream=live,
    )
    out = capsys.readouterr().out
    assert "thinking:" in out
    assert "checking " in out
    assert "Hello world" in out
    assert out.count("Hello ") == 1


_RAII = (
    "RAII stands for Resource Acquisition Is Initialization, a C++ technique "
    "where a resource is acquired in a constructor and released in the "
    "destructor, so cleanup happens automatically"
)


def _narrow_terminal(monkeypatch, cols):
    monkeypatch.setattr(repl, "_console_has_operator", lambda: True)
    monkeypatch.setattr(repl, "_stdout_is_interactive", lambda: True)
    monkeypatch.setattr(repl, "_cols", lambda: cols)
    monkeypatch.delenv("SONDER_REPL_NDJSON", raising=False)


class _StoppedIndicator:
    def stop(self) -> None:
        return None


def test_repl_live_stream_wraps_streamed_answer_to_the_terminal(monkeypatch, capsys):
    """Live deltas are soft-wrapped like a finished answer, held word included.

    Off Linux the pty screen tests skip, so this is the guard that fails when
    the REPL writes streamed deltas raw (no ``_live_emit``) or forgets the
    word the wrapper still holds at the end of the turn (no ``_live_flush``).
    """
    _narrow_terminal(monkeypatch, 30)
    live = repl._make_repl_live_stream(_StoppedIndicator())
    assert live is not None
    for pos in range(0, len(_RAII), 7):
        assert live.emit(_RAII[pos:pos + 7]) is True

    repl._print_chat_result(_RAII, 0.0, indicator=_StoppedIndicator(), live_stream=live)
    lines = [repl.S.strip_ansi(line) for line in capsys.readouterr().out.split("\n")]
    assert all(repl.S.cell_width(line) <= 29 for line in lines), lines
    expected = repl.S.wrap(_RAII, 29)
    assert len(expected) > 3
    start = lines.index(expected[0])
    assert lines[start:start + len(expected)] == expected


def test_repl_live_stream_releases_the_held_word_when_a_turn_is_cancelled(monkeypatch, capsys):
    """Ctrl-C or an exception skips _print_chat_result; the held word must still show."""
    _narrow_terminal(monkeypatch, 30)
    live = repl._make_repl_live_stream(_StoppedIndicator())
    assert live.emit("partial answ") is True
    assert not capsys.readouterr().out.endswith("answ")  # still held
    repl._live_release(live)
    assert capsys.readouterr().out == " answ"
    repl._live_release(None)  # a turn without a live stream is a no-op


def _drive_main_with_failing_turn(monkeypatch, exc, cols=30):
    """Run ``repl.main`` for one chat line whose turn streams a partial word, then raises."""
    import server

    _narrow_terminal(monkeypatch, cols)
    monkeypatch.setattr(repl, "_legacy_runtime", None)
    repl.configure_legacy_runtime(server)
    lines = iter(("tell me about RAII", "/exit"))
    monkeypatch.setattr(repl, "_read_input", lambda *a, **k: next(lines, "/exit"))
    monkeypatch.setattr(repl, "_startup_banner", lambda *a: "")
    monkeypatch.setattr(repl, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(repl, "_named_command_gate", lambda *a: (True, ""))
    monkeypatch.setattr(repl, "_begin_chat_turn", lambda: None)
    monkeypatch.setattr(repl.command_router, "resolve", lambda _line: None)
    monkeypatch.setattr(repl.intents, "classify_work", lambda _line: False)
    monkeypatch.setattr(
        repl, "_print_chat_result",
        lambda *a, **k: pytest.fail("a failed turn must not reach the result screen"),
    )

    def failing_turn(*_a, **_k):
        live = stream_sink.turn_stream()
        assert live is not None
        assert live.emit("partial answ") is True
        raise exc

    monkeypatch.setattr(server, "sonder", failing_turn)
    repl.main()


def test_repl_main_releases_the_held_word_when_the_turn_raises(monkeypatch, capsys):
    """The ``_live_release`` call in main's except block shows the word the wrapper held.

    Delete that call and the held ``answ`` never reaches the terminal.
    """
    with pytest.raises(RuntimeError, match="provider exploded"):
        _drive_main_with_failing_turn(monkeypatch, RuntimeError("provider exploded"))
    out = repl.S.strip_ansi(capsys.readouterr().out)
    assert "partial answ" in out


def test_repl_main_releases_the_held_word_when_the_turn_is_interrupted(monkeypatch, capsys):
    _drive_main_with_failing_turn(monkeypatch, KeyboardInterrupt())
    out = repl.S.strip_ansi(capsys.readouterr().out)
    assert "partial answ" in out


def test_approval_prompt_never_overtakes_the_held_word(monkeypatch, capsys):
    """_confirm releases the word a live turn holds and starts its question on a fresh line.

    A tool that runs without a streamed tool-call delta leaves the last word
    of the text in the wrapper; the approval lines used to print first.
    """
    import builtins

    _narrow_terminal(monkeypatch, 60)
    monkeypatch.setattr(repl, "_legacy_runtime", None)
    import server

    repl.configure_legacy_runtime(server)
    monkeypatch.setattr(repl, "_flush_typeahead", lambda: None)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "n")
    live = repl._make_repl_live_stream(_StoppedIndicator())
    with stream_sink.armed(live):
        assert live.emit("I will list the files in the folder") is True
        question = repl._Approval("/ls", "ask", "lists a folder", "manual mode asks")
        assert repl._confirm(question) is False
    out = repl.S.strip_ansi(capsys.readouterr().out)
    assert "the folder\n" in out, out
    assert out.index("the folder") < out.index("approve")
    # The wrapper starts its next line clean: no stale column, no stray break.
    repl._live_release(live)
    assert capsys.readouterr().out == ""


def test_live_release_waits_for_a_worker_that_is_still_writing(monkeypatch):
    """A delegated child (copy_context thread) may feed the wrapper while the main thread releases it.

    The worker's write blocks inside the wrapper's lock; the release must wait
    for it rather than flush a half-updated wrapper.
    """
    _narrow_terminal(monkeypatch, 40)
    inside, go = threading.Event(), threading.Event()
    written: list[str] = []

    class _BlockingStdout:
        def write(self, text):
            written.append(text)
            if threading.current_thread().name == "child":
                inside.set()
                assert go.wait(5)
            return len(text)

        def flush(self):
            return None

        def isatty(self):
            return True

    monkeypatch.setattr(repl.sys, "stdout", _BlockingStdout())
    live = repl._make_repl_live_stream(_StoppedIndicator())
    child = threading.Thread(target=lambda: live.emit("alpha beta gamma "), name="child")
    child.start()
    assert inside.wait(5)
    releaser = threading.Thread(target=repl._live_release, args=(live,), name="main-release")
    releaser.start()
    releaser.join(0.3)
    assert releaser.is_alive(), "release ran while the worker was mid-write"
    go.set()
    child.join(5)
    releaser.join(5)
    assert not child.is_alive() and not releaser.is_alive()


def test_approval_prompt_mid_fence_start_keeps_the_fence(monkeypatch, capsys):
    """A pause while the line start "``" is held must not turn the fence into prose."""
    import builtins
    import server

    _narrow_terminal(monkeypatch, 40)
    monkeypatch.setattr(repl, "_legacy_runtime", None)
    repl.configure_legacy_runtime(server)
    monkeypatch.setattr(repl, "_flush_typeahead", lambda: None)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "n")
    live = repl._make_repl_live_stream(_StoppedIndicator())
    with stream_sink.armed(live):
        assert live.emit("intro\n``") is True
        assert repl._confirm(repl._Approval("/ls", "ask", "lists", "asks")) is False
        assert live.emit("`py\nx  =  1  # " + "long " * 12 + "\n```\nafter  it\n") is True
    repl._live_release(live)
    out = repl.S.strip_ansi(capsys.readouterr().out)
    assert out.index("approve") < out.index("```py")
    lines = out.split("\n")
    # Fenced code passes through unwrapped; the closing fence still closes it.
    assert ("x  =  1  # " + "long " * 12).rstrip() in [line.rstrip() for line in lines]
    assert "after  it" in lines
