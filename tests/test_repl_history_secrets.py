"""REPL Ctrl+R history must not retain typed credentials (Codex review)."""
import pytest

import sonder_runtime.interfaces.repl.repl as sonder_repl


@pytest.mark.parametrize(
    "line",
    [
        "/admin_login nate hunter2",
        "/admin_register nate hunter2",
        "/ADMIN_LOGIN nate hunter2",
        "/admin_set_account synthetic-token-abc nate role=admin",
        "/login nate hunter2",
        "/register nate hunter2",
    ],
)
def test_catalogued_account_commands_are_not_recalled(line):
    """Codex r3781138491: positional credentials on catalogued account tools."""
    assert sonder_repl._history_safe(line) is False


def test_ordinary_commands_stay_recallable():
    assert sonder_repl._history_safe("/status") is True
    assert sonder_repl._history_safe("/stats") is True


@pytest.mark.parametrize(
    "line",
    [
        "CLIENT_SECRET=hunter2",
        "/x set GITHUB_TOKEN=abc",
        "AWS_SECRET_ACCESS_KEY=x",
        "export OPENAI_API_KEY=sk",
        "--api-key=abc",
        "token=abc",
        "my password: hunter2",
    ],
)
def test_prefixed_secret_assignments_are_not_recalled(line):
    """Codex r3781138498: a name prefix must not hide a secret assignment."""
    assert sonder_repl._history_safe(line) is False


@pytest.mark.parametrize(
    "line",
    ["/stats", "what is max_tokens: 5 for", "tokenizer = fast", "explain passwords: briefly"],
)
def test_lookalike_words_stay_recallable(line):
    assert sonder_repl._history_safe(line) is True
