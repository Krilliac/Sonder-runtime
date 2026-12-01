"""The model-directed compaction eval refuses without a reachable endpoint."""
from __future__ import annotations

import socket

import eval_model_directed_compaction as evaluation

from sonder_runtime.adapters.persistence.session_repository import (
    SQLiteSessionRepository,
)


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_refuses_with_clear_message_when_inference_is_unreachable(capsys):
    env = {"SONDER_INFERENCE_BASE_URL": f"http://127.0.0.1:{_closed_port()}"}
    assert evaluation.main(["--model", "any-model", "--tasks", "1"], env=env) == 2
    error = capsys.readouterr().err
    assert "refusing to run" in error
    assert "Sonder Inference" in error


def test_refuses_a_remote_endpoint_without_opt_in(capsys):
    env = {"SONDER_INFERENCE_BASE_URL": "http://inference.example.invalid:8080"}
    assert evaluation.main(["--model", "any-model"], env=env) == 2
    assert "refusing to run" in capsys.readouterr().err


def test_task_set_is_deterministic_and_seeds_planted_facts(tmp_path):
    first, second = evaluation.make_tasks(3), evaluation.make_tasks(3)
    assert first == second and len({task.name for task in first}) == 3
    repo = SQLiteSessionRepository(tmp_path / "s.db")
    evaluation.seed_session(repo, first[0], history_tokens=8_000)
    text = "\n".join(
        str(event.payload) for event in repo.read_complete(evaluation.SESSION)
    )
    for token in first[0].expected:
        assert token in text
    assert repo.close() is True
