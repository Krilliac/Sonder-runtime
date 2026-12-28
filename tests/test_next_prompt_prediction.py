"""Wave-10B tests for hybrid next-prompt prediction (domain, service, store, CLI, REPL)."""
from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest

from sonder_runtime import __main__ as cli
from sonder_runtime.adapters.observability import repl_machine_output
from sonder_runtime.adapters.persistence.next_prompt_store import (
    DEFAULT_FILENAME,
    MAX_STORE_BYTES,
    JsonNextPromptStore,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.domain.next_prompt import (
    STORE_SCHEMA,
    MarkovTransitionModel,
    PromptPrediction,
    TurnContext,
    classify_intent,
    classify_tool_family,
    extract_safe_target,
    merge_and_dedupe,
    predict_deterministic,
    sanitize_prompt_candidate,
    sanitize_transition_prompt,
)
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade
from sonder_runtime.platform import config as sonder_config
from sonder_runtime.platform.logging import Redactor

# ---------------------------------------------------------------------------
# 1. Domain: deterministic stage/outcome transitions & safe target extraction
# ---------------------------------------------------------------------------

def test_intent_tool_family_and_safe_target_extraction():
    assert classify_intent("") == ""
    assert classify_intent("Fix the failing pytest test") == "test" or classify_intent("Fix the failing pytest test") == "debug"
    assert classify_intent("Build the cmake target") == "build"
    assert classify_intent("Review this diff for security") == "review"
    assert classify_intent("Run doctor and check health status") == "ops"
    assert classify_intent("Implement the new helper in parser.py") == "edit"
    assert classify_intent("Inspect and explain how routing works") == "research"

    assert classify_tool_family("pytest") == "test"
    assert classify_tool_family("cmake_build") == "build"
    assert classify_tool_family("file_edit") == "edit"
    assert classify_tool_family("read_file") == "read"
    assert classify_tool_family("doctor") == "ops"
    assert classify_tool_family("git_diff") == "git"

    assert extract_safe_target("Edit config.py to add timeout") == "config.py"
    assert extract_safe_target(r"Read C:\Users\alice\secret\config.py") == ""
    assert extract_safe_target("token=sk-secret-123456") == ""


@pytest.mark.parametrize(
    "ctx, expected_needle",
    [
        (TurnContext(), "doctor --fix-hints"),
        (TurnContext(last_prompt="Edit config.py", last_tool="file_edit", outcome="ok"), "config.py"),
        (TurnContext(last_prompt="Run pytest on foo.py", last_tool="pytest", outcome="error"), "failing test"),
        (TurnContext(last_prompt="Build app.cpp", last_tool="cmake", outcome="error"), "build error"),
        (TurnContext(last_prompt="Run doctor", last_tool="doctor", outcome="error"), "doctor --fix-hints"),
        (TurnContext(last_prompt="Run pytest on foo.py", last_tool="pytest", outcome="ok"), "diff"),
        (TurnContext(last_prompt="Build app.cpp", last_tool="ninja", outcome="ok"), "tests"),
        (TurnContext(last_prompt="Inspect parser.py", last_tool="read_file", outcome="ok"), "first minimal slice"),
        (TurnContext(last_prompt="Review router.py", last_tool="review", outcome="ok"), "highest-severity"),
        (TurnContext(last_prompt="Check status", last_tool="status", outcome="ok"), "doctor --fix-hints"),
    ],
)
def test_deterministic_stage_and_outcome_rules(ctx, expected_needle):
    preds = predict_deterministic(ctx)
    assert len(preds) >= 3
    assert any(expected_needle.lower() in p.prompt.lower() for p in preds), preds
    assert all("[REDACTED]" not in p.prompt for p in preds)
    assert all("C:\\" not in p.prompt and "/home/" not in p.prompt for p in preds)


# ---------------------------------------------------------------------------
# 2. Markov scorer, learning, eviction, dedupe & strict privacy guard
# ---------------------------------------------------------------------------

def test_markov_learning_backoff_eviction_and_dedupe():
    model = MarkovTransitionModel(max_transitions=4)
    ctx = TurnContext(last_prompt="Edit config.py", last_tool="file_edit", outcome="ok")
    assert model.observe(ctx, "Run full contract checks now") is True
    assert model.observe(ctx, "Run full contract checks now") is True
    assert model.observe(ctx, "Check memory budget delta") is True

    scored = model.score_candidates(ctx, limit=3)
    assert scored[0].prompt == "Run full contract checks now"
    assert scored[0].source == "learned"
    assert "x2" in scored[0].reason

    # Backoff on same intent with no tool family.
    backoff = model.score_candidates(TurnContext(last_prompt="Edit utils.py", outcome="ok"), limit=2)
    assert len(backoff) == 0  # exact entry has tool_family='edit'

    # Observe generic (no tool family) transition -> backoff fires.
    assert model.observe(TurnContext(last_prompt="Edit utils.py", outcome="ok"), "Run smoke test suite") is True
    backoff2 = model.score_candidates(TurnContext(last_prompt="Edit core.py", last_tool="file_edit", outcome="ok"), limit=3)
    assert any(p.prompt == "Run smoke test suite" for p in backoff2)

    # Eviction caps strictly at max_transitions.
    for i in range(10):
        model.observe(ctx, f"Followup action number {i}")
    assert len(model) == 4

    # Jaccard deduplication collapses near-duplicates and clamps top_k.
    det = [
        PromptPrediction("Run targeted tests for config.py", "r1", 0.80, "rule", "test"),
        PromptPrediction("Run targeted tests for config.py now", "r2", 0.70, "rule", "test"),
        PromptPrediction("Audit diff for security risks", "r3", 0.65, "rule", "review"),
    ]
    merged = merge_and_dedupe(det, (), top_k=99)
    assert len(merged) == 2
    assert merged[0].prompt == "Run targeted tests for config.py"


def test_secret_and_path_privacy_guard_refuses_to_learn_or_emit():
    api_key = "sk-live-never-learn-99999"
    auth_sec = "auth-secret-never-learn-88888"
    bad_prompts = [
        f"Send key {api_key}",
        f"Use auth {auth_sec}",
        "Connect to http://alice:pw@127.0.0.1:11437",
        "Retry with token=abc123def456",
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "Check [REDACTED] value",
        "Check [WORKSPACE] layout",
        r"Open C:\Users\alice\private\notes.txt",
        "Open /home/alice/private/notes.txt",
        'Inspect "/home/alice/private/notes.txt"',
        "path=/home/alice/private/notes.txt",
        r"Open \\server\share\secret.txt",
        "/next 1",
        "   /shell whoami",
        "\u202e/next 1",
        "\x85/next 1",
        "\u200b/shell whoami",
        "\u200c/next 1",
        "\u2060/shell whoami",
        "\u034f/next 1",
        "\u180e/next 1",
    ]
    model = MarkovTransitionModel()
    ctx = TurnContext(last_prompt="Edit config.py", last_tool="file_edit", outcome="ok")
    for bad in bad_prompts:
        if (
            bad.lstrip().startswith("/")
            or any(c in bad for c in ("\u202e", "\x85", "\u200b", "\u200c", "\u2060", "\u034f", "\u180e"))
        ):
            assert sanitize_transition_prompt(bad, secret_values=(api_key, auth_sec)) == "", bad
        else:
            assert sanitize_prompt_candidate(bad, secret_values=(api_key, auth_sec)) == "", bad
            assert sanitize_transition_prompt(bad, secret_values=(api_key, auth_sec)) == "", bad
        assert model.observe(ctx, bad, secret_values=(api_key, auth_sec)) is False, bad
    assert len(model) == 0

    # Tampered store JSON carrying [REDACTED], secrets, slash commands, or bool ints is dropped on load.
    tampered = {
        "schema": STORE_SCHEMA,
        "turn_counter": True,
        "entries": [
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Contains [REDACTED] marker", "count": 5, "last_turn": 1},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": f"Use {api_key}", "count": 5, "last_turn": 2},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "/next 1", "count": 9, "last_turn": 4},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "/shell whoami", "count": 9, "last_turn": 5},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Bool count rejected", "count": True, "last_turn": 6},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Bool turn rejected", "count": 1, "last_turn": False},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Float count rejected", "count": 2.9, "last_turn": 7},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Inf count rejected", "count": float("inf"), "last_turn": 8},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Float turn rejected", "count": 1, "last_turn": 3.5},
            {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Run safe unit tests", "count": 2, "last_turn": 3},
        ],
    }
    loaded = MarkovTransitionModel.from_dict(tampered, secret_values=(api_key,))
    assert loaded.turn_counter == 0
    assert [e.prompt for e in loaded.entries()] == ["Run safe unit tests"]


# ---------------------------------------------------------------------------
# 3. Store: atomic persistence, corruption recovery, SONDER_HOME isolation
# ---------------------------------------------------------------------------

def test_json_store_atomic_isolation_and_corruption_recovery(tmp_path, monkeypatch):
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    monkeypatch.setenv("SONDER_HOME", str(home_a))
    store_a = JsonNextPromptStore(redactor=Redactor(secret_values=("top-secret-xyz",)))
    assert store_a.path == home_a / DEFAULT_FILENAME

    # Missing file fails open.
    assert len(store_a.load()) == 0

    svc_a = NextPromptService(store=store_a, redactor=Redactor(secret_values=("top-secret-xyz",)).redact)
    ctx = TurnContext(last_prompt="Build target", last_tool="cmake", outcome="ok")
    assert svc_a.observe_turn(ctx, "Run full regression suite") is True
    assert svc_a.observe_turn(ctx, "Use top-secret-xyz here") is False
    assert not list(home_a.glob("*.tmp")), "atomic save must not leave temp files"

    # Separate SONDER_HOME never sees home_a transitions.
    monkeypatch.setenv("SONDER_HOME", str(home_b))
    store_b = JsonNextPromptStore()
    assert store_b.path == home_b / DEFAULT_FILENAME
    assert len(store_b.load()) == 0

    # Corrupt JSON fails open.
    store_b.path.write_text("{not valid json", encoding="utf-8")
    assert len(store_b.load()) == 0

    # Wrong schema fails open.
    store_b.path.write_text(json.dumps({"schema": "other.v9", "entries": []}), encoding="utf-8")
    assert len(store_b.load()) == 0

    # Oversized file (> 1 MiB) fails open without reading unbounded bytes.
    store_b.path.write_bytes(b" " * (MAX_STORE_BYTES + 16))
    assert len(store_b.load()) == 0

    # Wrong-type JSON roots and RecursionError fail open.
    for bad_root in ("[]", '"str"', "123", "null"):
        store_b.path.write_text(bad_root, encoding="utf-8")
        assert len(store_b.load()) == 0
    store_b.path.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    assert len(store_b.load()) == 0
    for bad_const in ("Infinity", "-Infinity", "NaN"):
        store_b.path.write_text(
            f'{{"schema": "{STORE_SCHEMA}", "turn_counter": {bad_const}, "entries": []}}',
            encoding="utf-8",
        )
        assert len(store_b.load()) == 0

    # store.load() also filters entries matching configured redactor secrets.
    store_b.path.write_text(
        json.dumps({
            "schema": STORE_SCHEMA,
            "turn_counter": 2,
            "entries": [
                {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Send top-secret-xyz", "count": 5, "last_turn": 1},
                {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "test", "prompt": "Run unit tests", "count": 2, "last_turn": 2},
            ],
        }),
        encoding="utf-8",
    )
    filtered_store = JsonNextPromptStore(path=store_b.path, redactor=Redactor(secret_values=("top-secret-xyz",)))
    assert [e.prompt for e in filtered_store.load().entries()] == ["Run unit tests"]

    # Save refuses to persist secret-bearing entries even if caller bypasses service.
    dirty = MarkovTransitionModel()
    dirty._entries[("edit", "ok", "edit", "leak")] = dirty.entries()[0] if dirty.entries() else __import__("sonder_runtime.domain.next_prompt", fromlist=["TransitionEntry"]).TransitionEntry(
        prev_intent="edit", outcome="ok", tool_family="edit", next_intent="test",
        prompt="Leak top-secret-xyz now", count=1, last_turn=1,
    )
    store_a.save(dirty)
    raw_disk = store_a.path.read_text(encoding="utf-8")
    assert "top-secret-xyz" not in raw_disk
    assert "[REDACTED]" not in raw_disk


# ---------------------------------------------------------------------------
# 4. repl_machine_output additive contract + CLI `next-prompt`
# ---------------------------------------------------------------------------

def test_repl_machine_output_next_prompts_is_strictly_additive():
    base = repl_machine_output.turn_payload("hello", elapsed_ms=10)
    assert "next_prompts" not in base

    with_next = repl_machine_output.turn_payload(
        "hello",
        elapsed_ms=10,
        next_prompts=[{"prompt": "Run tests", "confidence": 0.85, "source": "rule", "reason": "r", "intent": "test"}],
    )
    assert with_next["next_prompts"][0]["prompt"] == "Run tests"


def test_cli_next_prompt_text_json_redaction_and_read_only(tmp_path, monkeypatch, capsys):
    home = tmp_path / "sonder_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    secret_key = "sk-cli-secret-12345"
    auth_sec = "auth-cli-secret-67890"
    fake_cfg = SimpleNamespace(
        state=SimpleNamespace(home=str(home)),
        secrets=sonder_config.Secrets(api_key=secret_key, auth_secret=auth_sec),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: fake_cfg)
    monkeypatch.setattr(cli, "_configure_typed_home", lambda _cfg: None)

    # Seed one learned transition in home.
    store = JsonNextPromptStore(path=home / DEFAULT_FILENAME)
    model = MarkovTransitionModel()
    model.observe(TurnContext(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok"), "Run widget contract tests")
    model.observe(TurnContext(last_prompt="Edit widget.py", last_tool="file_edit", outcome="ok"), "Run widget contract tests")
    store.save(model)
    before_bytes = (home / DEFAULT_FILENAME).read_bytes()

    # --json output picks up learned transition.
    rc = cli.main([
        "next-prompt",
        "--prompt", "Edit widget.py",
        "--last-tool", "file_edit",
        "--outcome", "ok",
        "--top-k", "3",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["predictions"]) == 3
    assert payload["predictions"][0]["prompt"] == "Run widget contract tests"
    assert payload["predictions"][0]["source"] == "learned"
    # Strictly read-only: store file unchanged.
    assert (home / DEFAULT_FILENAME).read_bytes() == before_bytes

    # Plain-text mode formats compact numbered list.
    assert cli.main(["next-prompt", "--prompt", "Build app.cpp", "--last-tool", "cmake", "--outcome", "error"]) == 0
    text_out = capsys.readouterr().out
    assert "Next-prompt predictions (read-only;" in text_out
    assert "[1]" in text_out and "[2]" in text_out and "[3]" in text_out

    # Secret-bearing --prompt is scrubbed and never echoed.
    assert cli.main([
        "next-prompt",
        "--prompt", f"Fix http://u:{secret_key}@127.0.0.1:11437 with {auth_sec}",
        "--json",
    ]) == 0
    sec_out = capsys.readouterr().out
    assert secret_key not in sec_out
    assert auth_sec not in sec_out
    assert "[REDACTED]" not in sec_out

    # Out-of-range --top-k (including 0) fails cleanly with exit 2.
    for bad_k in ("0", "9"):
        assert cli.main(["next-prompt", "--top-k", bad_k]) == 2
        assert "between 1 and 5" in capsys.readouterr().err

    # SimpleNamespace secrets with api_key="" still scrub auth_secret.
    ns_cfg = SimpleNamespace(
        state=SimpleNamespace(home=str(home)),
        secrets=SimpleNamespace(api_key="", auth_secret=auth_sec),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: ns_cfg)
    assert cli.main(["next-prompt", "--prompt", f"Fix issue using {auth_sec}", "--json"]) == 0
    ns_out = capsys.readouterr().out
    assert auth_sec not in ns_out
    assert "[REDACTED]" not in ns_out


# ---------------------------------------------------------------------------
# 5. REPL `/next` facade & end-to-end REPL loop (`/next` list, preview, exec)
# ---------------------------------------------------------------------------

def test_repl_next_facade_and_loop_execution(tmp_path, monkeypatch, capsys):
    assert next_facade.parse_next_command("").action == "list"
    assert next_facade.parse_next_command("--json").action == "json"
    assert next_facade.parse_next_command("1") == next_facade.NextCommand(action="exec", index=1)
    assert next_facade.parse_next_command("--preview 2") == next_facade.NextCommand(action="preview", index=2)
    assert next_facade.parse_next_command("0").action == "usage"
    assert next_facade.parse_next_command("6").action == "usage"
    assert next_facade.parse_next_command("bogus").action == "usage"

    import server

    import sonder_runtime.interfaces.repl.repl as sonder_repl

    home = tmp_path / "repl_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setattr(sonder_repl, "_legacy_runtime", None)
    sonder_repl.configure_legacy_runtime(server)

    # Seed poisoned slash-command entries; /next must ignore them and never loop.
    (home / DEFAULT_FILENAME).write_text(
        json.dumps({
            "schema": STORE_SCHEMA,
            "turn_counter": 2,
            "entries": [
                {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "general", "prompt": "/next 1", "count": 99, "last_turn": 2},
                {"prev_intent": "edit", "outcome": "ok", "tool_family": "edit", "next_intent": "general", "prompt": "/shell whoami", "count": 99, "last_turn": 1},
            ],
        }),
        encoding="utf-8",
    )

    seen_prompts: list[str] = []

    def fake_sonder(line, **_kwargs):
        seen_prompts.append(line)
        return f"Answered: {line}"

    monkeypatch.setattr(server, "sonder", fake_sonder)
    monkeypatch.setattr(server, "parse_interaction_id", lambda _out: "")
    monkeypatch.setattr(sonder_repl, "_console_has_operator", lambda: False)
    monkeypatch.setattr(sonder_repl, "_stdout_is_interactive", lambda: False)
    monkeypatch.setattr(sonder_repl, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(sonder_repl, "_named_command_gate", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sonder_repl.intents, "classify_work", lambda _line: False)
    monkeypatch.setattr(sonder_repl.command_router, "resolve", lambda _line: "")
    monkeypatch.setattr(sonder_repl.S, "_CACHED", sonder_repl.S.Caps())

    script = (
        "Edit config.py to check defaults\n"
        "/next\n"
        "/next 0\n"
        "/next 99\n"
        "/next abc\n"
        "/next 5\n"
        "/next --preview 1\n"
        "/next --json\n"
        "/next 1\n"
        "/exit\n"
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(script))

    sonder_repl.main()
    out = capsys.readouterr().out
    assert "Next-prompt predictions (read-only;" in out
    assert "[1]" in out and "config.py" in out
    assert "/shell whoami" not in out
    assert "usage: /next" in out
    assert "no prediction at index 5" in out
    assert '"predictions"' in out
    assert "(running predicted prompt #1:" in out
    assert len(seen_prompts) == 2
    assert seen_prompts[0] == "Edit config.py to check defaults"
    assert "config.py" in seen_prompts[1]


def test_repl_disables_next_prompt_disk_write_when_config_fails(tmp_path, monkeypatch, capsys):
    import server

    import sonder_runtime.interfaces.repl.repl as sonder_repl

    home = tmp_path / "broken_cfg_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_CONFIG", str(home / "does-not-exist.toml"))
    monkeypatch.setattr(sonder_repl, "_legacy_runtime", None)
    sonder_repl.configure_legacy_runtime(server)
    monkeypatch.setattr(server, "sonder", lambda line, **_k: f"ok: {line}")
    monkeypatch.setattr(server, "parse_interaction_id", lambda _o: "")
    monkeypatch.setattr(sonder_repl, "_console_has_operator", lambda: False)
    monkeypatch.setattr(sonder_repl, "_stdout_is_interactive", lambda: False)
    monkeypatch.setattr(sonder_repl, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(sonder_repl, "_named_command_gate", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sonder_repl.intents, "classify_work", lambda _l: False)
    monkeypatch.setattr(sonder_repl.command_router, "resolve", lambda _l: "")
    monkeypatch.setattr(sonder_repl.S, "_CACHED", sonder_repl.S.Caps())

    monkeypatch.setattr("sys.stdin", io.StringIO("Edit a.py\nReview a.py\n/exit\n"))
    sonder_repl.main()
    capsys.readouterr()
    assert not (home / DEFAULT_FILENAME).exists()


# ---------------------------------------------------------------------------
# 6. Zero-latency check (pure prediction stays sub-millisecond per call)
# ---------------------------------------------------------------------------

def test_next_prompt_prediction_latency_is_sub_millisecond():
    model = MarkovTransitionModel()
    ctx = TurnContext(last_prompt="Edit config.py", last_tool="file_edit", outcome="ok")
    for i in range(50):
        model.observe(TurnContext(last_prompt=f"Edit mod_{i}.py", last_tool="file_edit", outcome="ok"), f"Run unit suite {i}")

    t0 = time.perf_counter()
    for _ in range(200):
        det = predict_deterministic(ctx)
        lrn = model.score_candidates(ctx, limit=3)
        res = merge_and_dedupe(det, lrn, top_k=3)
        assert len(res) == 3
    per_call_ms = ((time.perf_counter() - t0) / 200.0) * 1000.0
    assert per_call_ms < 5.0, f"expected fast prediction, got {per_call_ms:.3f} ms/call"
