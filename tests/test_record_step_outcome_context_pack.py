"""record_step_outcome: a context_pack reread must never undo a covering validator."""
from __future__ import annotations

from unittest.mock import MagicMock

from sonder_runtime.application.server_core.agent_turn_helpers import (
    AgentTurnState,
    record_step_outcome,
)

_MARKER = "HOST VALIDATION"


def _step(state, tool_name, *, covers, step, args=None, observation="ok"):
    args = args or {}
    batch_guard = MagicMock()
    batch_guard.after_dispatch.return_value = None
    return record_step_outcome(
        state,
        step=step,
        tool_name=tool_name,
        tool_args=args,
        policy_tool_args=args,
        call_signature="%s:%d" % (tool_name, step),
        reason="r",
        observation=observation,
        normalization_notes=[],
        tool_ok=True,
        tool_dispatched=True,
        cached_inspection=False,
        auto_promoted_overwrite=False,
        prior_identical_failures=0,
        batch_refusal=None,
        read_only=False,
        require_file_evidence=False,
        auto_checklist=False,
        project_scope="",
        required_tools=frozenset(),
        abort_on_tool_failure=frozenset(),
        verification_tools=frozenset(),
        created_path_key=lambda p: p,
        batch_operations=lambda a: None,
        tool_mutates_fn=lambda n, a: n == "file_write",
        mutation_records_fn=lambda n, a: ["m:%s" % a.get("path", "x")] if n == "file_write" else [],
        verification_covers_fn=lambda *a, **k: False,
        validation_covers_fn=lambda n, a, m, o: covers,
        model_observation_view_fn=lambda n, t: t,
        mark_checklist_fn=lambda *a: None,
        fail_checklist_fn=lambda *a: None,
        spec_prefetcher=MagicMock(),
        artifact_gate=MagicMock(),
        batch_guard=batch_guard,
        batch_telemetry_fn=lambda t: None,
        host_controller=None,
        ledger_safe_args_fn=lambda a: a,
        peer_updates="",
        error_prefix="E",
    )


def test_context_pack_reread_after_covering_validator_keeps_validation_ok():
    state = AgentTurnState()
    _step(state, "file_write", covers=False, step=1, args={"path": "a.py"})
    assert state.mutated and not state.validation_ok
    _step(state, "workspace_run", covers=True, step=2)
    assert state.validation_ok is True
    result = _step(state, "context_pack", covers=False, step=3)
    assert state.validation_ok is True
    assert _MARKER not in result.observation_text


def test_non_context_pack_non_covering_validator_still_downgrades():
    state = AgentTurnState()
    _step(state, "file_write", covers=False, step=1, args={"path": "a.py"})
    _step(state, "workspace_run", covers=True, step=2)
    result = _step(state, "workspace_run", covers=False, step=3)
    assert state.validation_ok is False
    assert _MARKER in result.observation_text
