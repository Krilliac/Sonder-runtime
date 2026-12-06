"""Wall-exhaustion re-raise and last-budgeted-call tools-off in ``ChatToolTurn``."""
from __future__ import annotations

from typing import Any

import pytest

from sonder_runtime.adapters import chat_run_backend
from sonder_runtime.application.chat import tool_loop
from sonder_runtime.application.chat.tool_loop import ChatToolTurn, build_tool_turn_manifest
from sonder_runtime.domain.chat_tools import ChatToolBudget

pytestmark = pytest.mark.unit


class _Policy:
    def decide(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("no tool should run")


class _Backend:
    def backend_for(self, _name: str) -> str:
        return "workspace"

    def execute(self, name: str, args: dict[str, Any]) -> Any:
        raise AssertionError("no tool should run")


def _turn(budget: ChatToolBudget, tools: list[dict[str, Any]] | None = None) -> ChatToolTurn:
    return ChatToolTurn(
        manifest=build_tool_turn_manifest(admitted_tools=("file_read",), user_run_command=False, mode="auto"),
        tools_payload=tools or [],
        backend=_Backend(),
        permission_policy=_Policy(),
        budget=budget,
    )


def test_model_error_at_wall_deadline_without_tool_records_is_reraised(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(tool_loop.time, "monotonic", lambda: clock[0])

    def step(_msgs, _tools, **_kw):
        clock[0] += 10.0
        raise TimeoutError("deadline")

    turn = _turn(ChatToolBudget(wall_seconds=2.0, max_model_calls=3))
    with pytest.raises(TimeoutError):
        turn.run(step, system="s", prompt="p")


def test_retry_on_last_budgeted_call_is_sent_without_tools():
    seen: list[Any] = []

    def step(_msgs, tools, **_kw):
        seen.append(tools)
        if len(seen) == 1:
            raise TimeoutError("transient")
        return {"message": {"role": "assistant", "content": "done"}}

    payload = [{"type": "function", "function": {"name": "file_read"}}]
    outcome = _turn(ChatToolBudget(max_model_calls=2), payload).run(step, system="s", prompt="p")
    assert outcome.content == "done"
    assert seen[0] == payload
    assert seen[1] is None


def test_accepts_kwarg_has_a_single_definition():
    assert chat_run_backend._accepts_kwarg is tool_loop._accepts_kwarg
