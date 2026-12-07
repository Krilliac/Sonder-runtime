"""Final one-shot bug review after the code gate passes.

The pure orchestration (``application.chat.code_review``) is driven with fakes;
the wired path (``server._gate_answer_code``) and the served streaming path are
driven through the real gate with a fake model.
"""
import pytest

import memory_store
import server
from sonder_runtime.application.chat import admission_wait_status as wait_status
from sonder_runtime.application.chat import code_review as review
from sonder_runtime.application.chat import stream_sink
from tests.test_sonder_inference_streaming import FakeInference, _content, _served_turn

ORIGINAL = (
    "Here is a helper:\n\n```python\n"
    "def total(items):\n    result = 0\n    for item in items:\n        result += item\n"
    "    return result\n\nprint(total([1, 2]))\n```\n"
)
IMPROVED = (
    "Here is a helper:\n\n```python\n"
    "def total(items):\n    result = 0\n    for item in items:\n        result += item\n"
    "    return result  # sums the items\n\nassert total([]) == 0\nprint(total([1, 2]))\n```\n"
)
HTML_ORIGINAL = "Page:\n\n```html\n<div><p>hi</p></div>\n```\n"
HTML_IMPROVED = "Page:\n\n```html\n<div><p>hello there</p><span>ok</span></div>\n```\n"


def setup_function():
    server.activity_tracker.reset_for_tests()


def make_gate(results=None, *, calls=None):
    """A fake gate: first call is the packaged gate, later ones are re-checks."""
    seq = list(results or [])

    def gate(text, *, repair=True):
        if calls is not None:
            calls.append((text, repair))
        if seq:
            outcome = seq.pop(0)
            return (text, outcome, False) if not isinstance(outcome, tuple) else outcome
        return text, None, False

    return gate


def run(answer_after_gate, ask_text, *, gate=None, enabled=True, verified=None):
    asked = []

    def ask(prompt, base):
        asked.append((prompt, base))
        if isinstance(ask_text, Exception):
            raise ask_text
        return ask_text

    accepted = []
    out = review.gate_and_review(
        answer_after_gate, gate=gate or make_gate([verified]), ask=ask,
        review_enabled=enabled, on_accept=lambda: accepted.append(True),
    )
    return out, asked, accepted


# --- verdict parsing ----------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "NO BUGS FOUND", "no bugs found.", "  No bugs found!  ", "**NO BUGS FOUND**",
    "`NO BUGS FOUND`\n",
])
def test_no_bugs_verdict_keeps_the_answer(text):
    out, asked, accepted = run(ORIGINAL, text)
    assert out == (ORIGINAL, None, False) and accepted == [] and len(asked) == 1
    assert review.is_no_bugs(text)


def test_review_prompt_and_base_are_the_gated_answer():
    _out, asked, _ = run(ORIGINAL, "NO BUGS FOUND")
    assert asked == [(review.REVIEW_PROMPT, ORIGINAL)]
    assert "NO BUGS FOUND" in review.REVIEW_PROMPT and "stub" in review.REVIEW_PROMPT


# --- acceptance ---------------------------------------------------------------------


def test_fixed_answer_that_passes_the_gate_is_accepted_and_counts_as_repair():
    calls = []
    out, _asked, accepted = run(
        ORIGINAL, IMPROVED, gate=make_gate([None, True], calls=calls),
    )
    assert out == (IMPROVED.strip(), True, True)
    assert accepted == [True]
    assert calls == [(ORIGINAL, True), (IMPROVED.strip(), False)]  # re-check: no repair loop


def test_execution_verified_answer_needs_the_recheck_to_execute_too():
    # The gated answer ran (True); a re-check that is only static (None) must not replace it.
    out, _a, accepted = run(ORIGINAL, IMPROVED, gate=make_gate([True, None]))
    assert out == (ORIGINAL, True, False) and accepted == []


# --- rejection ------------------------------------------------------------------------


def test_review_that_breaks_the_gate_is_rejected():
    def failing(text, *, repair=True):
        if repair:
            return text, None, False
        return text + "\n\nNOT VERIFIED: ...", False, False

    out, _a, accepted = run(ORIGINAL, IMPROVED, gate=failing)
    assert out == (ORIGINAL, None, False) and accepted == []


@pytest.mark.parametrize("label,reviewed", [
    ("drops the code", "The code looks fine, but here is prose only."),
    ("identical code", ORIGINAL.replace("Here is a helper", "A helper")),
    ("whitespace-only change", ORIGINAL.replace("    ", "  ")),
    ("under half the length", "Helper:\n\n```python\ndef total(i):\n    return 0\n```\n"),
    ("other language only", "```js\nconst total = (items) => items.length;\n```"),
])
def test_unacceptable_reviews_are_rejected(label, reviewed):
    long_original = ORIGINAL.replace(
        "print(total([1, 2]))", "print(total([1, 2]))\n# " + "padding " * 30,
    )
    out, _a, accepted = run(long_original, reviewed)
    assert out == (long_original, None, False), label
    assert accepted == []


def test_review_error_or_empty_reply_keeps_the_answer():
    assert run(ORIGINAL, RuntimeError("model down"))[0] == (ORIGINAL, None, False)
    assert run(ORIGINAL, "")[0] == (ORIGINAL, None, False)


# --- when the review does not run -------------------------------------------------------


def test_review_not_run_when_the_gate_failed():
    gate = lambda text, *, repair=True: (text + "\nNOT VERIFIED", False, False)  # noqa: E731
    out, asked, _ = run(ORIGINAL, IMPROVED, gate=gate)
    assert out[1] is False and asked == []


def test_review_not_run_when_disabled_or_answer_has_no_code():
    assert run(ORIGINAL, IMPROVED, enabled=False)[1] == []
    out, asked, _ = run("Just prose, no code at all.", IMPROVED)
    assert out == ("Just prose, no code at all.", None, False) and asked == []
    # output blocks and data/config blocks are not code to review
    assert run("```text\nhello\n```", IMPROVED)[1] == []
    assert run('```json\n{"a": 1}\n```', IMPROVED)[1] == []


@pytest.mark.parametrize("raw,expected", [
    (None, True), ("1", True), ("on", True), ("", True),
    ("0", False), ("false", False), ("OFF", False), (" no ", False),
])
def test_flag_parsing(raw, expected):
    assert review.review_flag_enabled(raw) is expected


# --- status lines -------------------------------------------------------------------------


def test_status_lines_bracket_the_gate_and_the_review():
    seen = []
    reporter = wait_status.AdmissionWaitReporter(seen.append, interval_seconds=0)
    with wait_status.armed(reporter):
        run(ORIGINAL, "NO BUGS FOUND")
        run("prose only", "NO BUGS FOUND")
    assert seen == [
        review.CHECKING_STATUS, wait_status.CLEAR,
        review.REVIEWING_STATUS, wait_status.CLEAR,
    ]


def test_phase_is_a_noop_when_no_reporter_is_armed():
    with wait_status.phase("anything"):
        pass


# --- wired through server._gate_answer_code ---------------------------------------------------


def _wire(monkeypatch, replies, *, usage=None):
    """Patch the model: each call returns the next reply; record the histories."""
    calls = []

    def make_generate(*args, **kwargs):
        def generate(prompt, history=None):
            calls.append((prompt, list(history or [])))
            return replies[min(len(calls), len(replies)) - 1]

        generate.last_usage = dict(usage or {"tokens_in": 3, "tokens_out": 4, "token_source": "ollama"})
        return generate

    monkeypatch.setattr(server, "_make_generate", make_generate)
    return calls


def _wire_review_only(monkeypatch, reply):
    """Answer only the review prompt; every other generation is the real one."""
    calls = []
    original = server._make_generate

    class Gen:
        def __init__(self, real):
            self.real = real
            self.last_usage = {}

        def __call__(self, prompt, history=None):
            if prompt == review.REVIEW_PROMPT:
                calls.append((prompt, list(history or [])))
                return reply
            return self.real(prompt, history)

    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: Gen(original(*a, **k)))
    return calls


def _gate_answer(response, tier_label="code"):
    return server._gate_answer_code(
        response, iid="iid-review", prompt="write a helper", history=[],
        model="sonder:latest", system="", temperature=0.2, num_predict=128,
        num_ctx=0, cloud=False, tier_label=tier_label,
    )


def _static_only(monkeypatch):
    monkeypatch.setattr(server, "_code_gate_allow_runtime_execution", lambda: False)


def test_accepted_review_replaces_the_answer_and_adds_its_usage(monkeypatch):
    _static_only(monkeypatch)
    calls = _wire(monkeypatch, [IMPROVED])
    reply, verified, repaired, usage = _gate_answer(ORIGINAL)
    assert (reply, repaired) == (IMPROVED.strip(), True)
    assert len(calls) == 1 and calls[0][0] == review.REVIEW_PROMPT
    assert calls[0][1][-1] == {"role": "assistant", "content": ORIGINAL}
    assert (usage["tokens_in"], usage["tokens_out"]) == (3, 4)


def test_rejected_review_does_not_clobber_the_captured_answer(monkeypatch):
    # The gate repairs BAD to FIXED (captured = FIXED); the review then answers
    # with junk. The review closure must not overwrite what the gate captured,
    # the review reads FIXED as the assistant turn, and its tokens are not billed.
    _static_only(monkeypatch)
    bad = "```python\ndef f():\n    return nothing_defined()\n\nf()\n```"
    fixed = "```python\ndef f():\n    return 1\n\nprint(f())\n```"
    calls = _wire(monkeypatch, [fixed, "NO BUGS FOUND"])
    reply, verified, repaired, usage = _gate_answer(bad)
    assert (reply, repaired) == (fixed, True)
    assert len(calls) == 2
    assert calls[1][0] == review.REVIEW_PROMPT
    assert calls[1][1][-1] == {"role": "assistant", "content": fixed}
    assert (usage["tokens_in"], usage["tokens_out"]) == (3, 4)  # the repair only


def test_review_is_skipped_by_the_flag_the_gate_flag_and_denied_models(monkeypatch):
    _static_only(monkeypatch)
    calls = _wire(monkeypatch, [IMPROVED])
    monkeypatch.setenv("SONDER_CODE_REVIEW", "0")
    assert _gate_answer(ORIGINAL)[0] == ORIGINAL and calls == []
    monkeypatch.setenv("SONDER_CODE_REVIEW", "1")
    monkeypatch.setenv("SONDER_CODE_GATE", "0")
    assert _gate_answer(ORIGINAL)[0] == ORIGINAL and calls == []
    monkeypatch.setenv("SONDER_CODE_GATE", "1")
    monkeypatch.setattr(server._tool_lane_guard, "denied", lambda *a, **k: True)
    assert _gate_answer(ORIGINAL)[0] == ORIGINAL and calls == []


def test_review_is_skipped_when_the_gate_ended_in_failure(monkeypatch):
    _static_only(monkeypatch)
    monkeypatch.setattr(server, "_record_code_gate_failure", lambda iid: None)
    bad = "```python\ndef f():\n    return nothing_defined()\n\nf()\n```"
    calls = _wire(monkeypatch, [bad])  # the repair keeps failing; the review must not follow
    reply, verified, repaired, _usage = _gate_answer(bad)
    assert verified is False and "NOT VERIFIED" in reply
    assert all(prompt != review.REVIEW_PROMPT for prompt, _h in calls)


def test_accepted_review_is_persisted_like_a_verified_repair(monkeypatch, tmp_path):
    db_path = tmp_path / "review.db"
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server.web_tools, "enabled", lambda: False)
    monkeypatch.setattr(server, "_serve_target", lambda tier, strict: ("fake-model", False, True, "sonder"))
    monkeypatch.setattr(server, "_open_db", lambda: memory_store.connect(str(db_path)))
    monkeypatch.setattr(server, "_code_gate_allow_runtime_execution", lambda: False)

    def fake_answer(conn, prompt, *args, **kwargs):
        memory_store.log_interaction(
            conn, "iid-review-persist", prompt, "lesson context", ORIGINAL, "sonder",
            tokens_in=10, tokens_out=20, token_source="ollama",
            project=kwargs.get("project"), project_explicit=True,
        )
        return ORIGINAL, "iid-review-persist", None

    monkeypatch.setattr(server, "_answer", fake_answer)
    _wire(monkeypatch, [IMPROVED])

    out = server._sonder_impl("write a helper", session="none", project="none")

    assert "[interaction_id: iid-review-persist]" in out
    conn = memory_store.connect(str(db_path))
    try:
        row = memory_store.get_interaction(conn, "iid-review-persist")
    finally:
        conn.close()
    assert row["response"] == IMPROVED.strip()
    assert (row["tokens_in"], row["tokens_out"]) == (13, 24)
    assert row["token_source"] == "ollama+code-repair"


# --- the served, streamed path ------------------------------------------------------------------


def _review_turn(monkeypatch, reviewed):
    tokens = ["Page:\n\n", "```html\n", "<div><p>hi</p></div>\n", "```\n"]
    fake = FakeInference(token_delay=0.0, tokens=tokens)
    monkeypatch.setenv("SONDER_CODE_GATE", "1")
    monkeypatch.delenv("SONDER_CODE_REVIEW", raising=False)
    calls = _wire_review_only(monkeypatch, reviewed)
    _first, _total, events, text = _served_turn(monkeypatch, fake)
    final = [e for e in events if e.get("choices") and e["choices"][0].get("finish_reason")]
    return calls, _content(events), final[0]["sonder_receipt"]["live_stream"], text


def test_served_turn_streams_only_the_reviewed_code(monkeypatch):
    # The stream holds everything from the first fence until the gate and the
    # review are done, so the unreviewed code is never shown and no revision
    # notice is needed when the reviewed answer keeps the same prose.
    calls, content, live, text = _review_turn(monkeypatch, HTML_IMPROVED)
    assert calls and calls[0][0] == review.REVIEW_PROMPT
    assert content == HTML_IMPROVED.strip()
    assert "<p>hi</p>" not in content
    assert live["revised"] is False
    assert ": sonder-status Reviewing the code for bugs" in text


def test_served_turn_announces_a_bug_reviewed_answer_whose_prose_changed(monkeypatch):
    reviewed = HTML_IMPROVED.replace("Page:", "Fixed page:")
    calls, content, live, _text = _review_turn(monkeypatch, reviewed)
    assert calls
    assert stream_sink.REVISION_NOTICE in content
    assert content.endswith(reviewed.strip())
    assert live["revised"] is True


def test_served_turn_without_a_bug_leaves_the_stream_unrevised(monkeypatch):
    tokens = ["Page:\n\n", "```html\n", "<div><p>hi</p></div>\n", "```\n"]
    fake = FakeInference(token_delay=0.0, tokens=tokens)
    monkeypatch.setenv("SONDER_CODE_GATE", "1")
    calls = _wire_review_only(monkeypatch, "NO BUGS FOUND")
    _first, _total, events, _text = _served_turn(monkeypatch, fake)

    assert len(calls) == 1  # the review did run
    assert stream_sink.REVISION_NOTICE not in _content(events)
    final = [e for e in events if e.get("choices") and e["choices"][0].get("finish_reason")]
    assert final[0]["sonder_receipt"]["live_stream"]["revised"] is False
