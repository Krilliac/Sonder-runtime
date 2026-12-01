"""Settled gateway outputs survive reopen; missing retained output blocks continuation."""
from dataclasses import replace
import json

import pytest

from sonder_runtime.adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal
from sonder_runtime.adapters.persistence.tool_audit import (
    DurableToolAuditRepository, ToolAuditLimits, _digest as _audit_digest,
)
from sonder_runtime.application.execution import gateway_calls
from sonder_runtime.application.execution.effect_journal import (
    EffectIntent, EffectJournalError, EffectState, JournalBinding, SettledEffectReplay,
    bound, settled_receipts,
)
from sonder_runtime.application.execution.gateway_calls import (
    GatewayCallSequence, GatewayCallSequenceHalted, gateway_request_digest,
)
from sonder_runtime.application.ports.tool_registry import ToolSchemaSelection
from sonder_runtime.application.tools.gateway_contract import (
    ToolGateway, ToolGatewayRequest, ToolInvocationOutput, ToolPermission, ToolScope,
)
from sonder_runtime.application.tools.receipt_digest import receipt_digest
from sonder_runtime.application.tools.settled_replay import consume_settled_receipt


class _Ports:
    def validate(self, *_args): pass
    def authorize(self, *_args): pass
    def approve(self, *_args): return True
    def redact(self, _name, value): return value
    def record(self, receipt): self.receipts.append(receipt)

    def __init__(self, target, *, success=True):
        self.target = target
        self.success = success
        self.calls = 0
        self.receipts = []

    def invoke(self, request):
        self.calls += 1
        with self.target.open("a") as stream:
            stream.write(request.arguments["content"])
        return ToolInvocationOutput(
            self.success, {"files": ["append.txt"], "bytes": len(request.arguments["content"])},
            "CHECK_FAILED" if not self.success else "",
            "check did not pass" if not self.success else "",
        )


def _sequence():
    return GatewayCallSequence(run_id="child-run", worker_id="worker", child_id="child", dispatch_attempt=1)


def _request(request_id, content="x"):
    return ToolGatewayRequest(
        request_id, "write_file", {"path": "append.txt", "content": content},
        ToolScope("owner", allowed_effects=frozenset({"write_files"}), source="worker"),
        ToolPermission(frozenset({"write_files"})),
    )


def _gateway(ports, audit):
    return ToolGateway(ports, ports, ports, ports, ports, ports, audit=audit)


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("rotate", [False, True])
def test_settled_output_is_consumed_after_store_reopen(tmp_path, success, rotate):
    journal_path = tmp_path / "effects.db"
    audit_path = tmp_path / "audit.jsonl"
    limits = ToolAuditLimits(max_records=1 if rotate else 20)
    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path, limits=limits)
    ports = _Ports(tmp_path / "append.txt", success=success)
    binding = JournalBinding(journal, "child-run", "worker", 1, "/workspace")
    with bound(binding), gateway_calls.bound(_sequence()):
        first = _gateway(ports, audit).execute(_request("first"))
    if rotate:
        # An unrelated call naturally rotates the settled output's chain.
        _gateway(ports, audit).execute(_request("unrelated", "y"))
    before = journal.effects_since("child-run", 0).records
    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path, limits=limits)
    journal.claim_owner("child-run", "worker", 2)
    receipts = {record.idempotency_key: record.receipt_key for record in before}
    with bound(replace(binding, journal=journal, owner_epoch=2)), \
            settled_receipts(receipts), gateway_calls.bound(_sequence()) as calls:
        replay = _gateway(ports, audit).execute(_request("resumed"))
        assert calls.issued == 1 and calls.halted is None
    assert replay.output == first.output
    assert (replay.success, replay.error_code, replay.error, replay.terminal) == (
        first.success, first.error_code, first.error, first.terminal,
    )
    assert replay.request_id == "resumed" and replay.evidence["replayed_from"] == "first"
    assert journal.effects_since("child-run", 0).records == before
    assert ports.calls == (2 if rotate else 1)
    assert ports.target.read_text() == ("xy" if rotate else "x")
    assert audit.read_receipt("resumed")["evidence"]["replayed_from"] == "first"


def test_pruned_settled_output_halts_the_runner_without_repeating_the_effect(tmp_path):
    journal = SQLiteEffectJournal(tmp_path / "effects.db")
    audit = DurableToolAuditRepository(
        tmp_path / "audit.jsonl", limits=ToolAuditLimits(max_records=1, max_rotated_files=1),
    )
    ports = _Ports(tmp_path / "append.txt")
    binding = JournalBinding(journal, "child-run", "worker", 1, "/workspace")
    with bound(binding), gateway_calls.bound(_sequence()):
        _gateway(ports, audit).execute(_request("first"))
    before = journal.effects_since("child-run", 0).records
    _gateway(ports, audit).execute(_request("unrelated-1", "y"))
    _gateway(ports, audit).execute(_request("unrelated-2", "z"))
    assert audit.read_receipt("first") is None
    journal.claim_owner("child-run", "worker", 2)
    with bound(replace(binding, owner_epoch=2)), \
            settled_receipts({r.idempotency_key: r.receipt_key for r in before}), \
            gateway_calls.bound(_sequence()) as calls:
        with pytest.raises(EffectJournalError, match="no longer retained"):
            _gateway(ports, audit).execute(_request("resumed"))
        assert calls.halted == "EffectJournalError"
        with pytest.raises(GatewayCallSequenceHalted):
            _gateway(ports, audit).execute(_request("later", "next"))
    assert ports.target.read_text() == "xyz"
    assert ports.calls == 3
    assert journal.effects_since("child-run", 0).records == before


class _StubJournal:
    def __init__(self, record):
        self.record = record

    def get(self, intent_id):
        if self.record is not None and self.record.intent_id == intent_id:
            return self.record
        return None


class _StubAudit:
    def __init__(self, entry):
        self.entry = entry

    def read_receipt(self, receipt_key):
        return self.entry


def _settled_fixture(
    *,
    state: EffectState = EffectState.COMPLETED,
    error_code: str = "",
    error: str = "",
    terminal: str = "completed",
    schema_selection: ToolSchemaSelection | None = None,
):
    request = ToolGatewayRequest(
        "resumed",
        "write_file",
        {"path": "append.txt", "content": "x"},
        ToolScope(
            "owner",
            workspace_roots=("/workspace",),
            allowed_effects=frozenset({"write_files"}),
            source="worker",
            auth_level="local",
        ),
        ToolPermission(frozenset({"write_files"})),
        session_id="sess-1",
        project_id="proj-1",
        execution_world="host",
        schema_selection=schema_selection,
    )
    output = {"files": ["append.txt"], "bytes": 1}
    outcome_digest = receipt_digest(output)
    request_digest = gateway_request_digest(
        request.tool_name,
        request.arguments,
        request.permission.effects,
    )
    record = EffectIntent(
        intent_id="intent-1",
        run_id="child-run",
        worker_id="worker",
        operation_id="write_file",
        scope="/workspace",
        owner_epoch=1,
        idempotency_key="idem-1",
        request_digest=request_digest,
        state=state,
        outcome_digest=outcome_digest if state in {EffectState.COMPLETED, EffectState.FAILED} else "",
        receipt_key="first" if state in {EffectState.COMPLETED, EffectState.FAILED} else "",
    )
    binding = JournalBinding(_StubJournal(record), "child-run", "worker", 2, "/workspace")
    replay = SettledEffectReplay("idem-1", "first", intent_id="intent-1")
    entry = {
        "schema": "tool-audit-record-v2",
        "request_id": "first",
        "tool_name": "write_file",
        "principal_id": "owner",
        "workspace_roots": ["/workspace"],
        "source": "worker",
        "auth_level": "local",
        "session_id": "sess-1",
        "project_id": "proj-1",
        "execution_world": "host",
        "argument_digest": receipt_digest(dict(request.arguments)),
        "effects": ["write_files"],
        "success": state is EffectState.COMPLETED,
        "result_digest": outcome_digest,
        "output": output,
        "error_code": error_code,
        "error": error,
        "duration_ms": 1,
        "redaction_applied": False,
        "approval_required": False,
        "policy_match": "allow",
        "model": "",
        "terminal": terminal,
        "evidence": {"origin": "test"},
    }
    if schema_selection is not None:
        entry["tool_schema_selection"] = schema_selection.marker()
    return binding, replay, request, record, entry


def test_consume_settled_receipt_accepts_matching_completed_and_cancelled_receipts():
    selection = ToolSchemaSelection(visible_names=frozenset({"write_file"}), selection_id="sel-1")
    binding, replay, request, _record, entry = _settled_fixture(schema_selection=selection)
    consumed = consume_settled_receipt(binding, replay, request, _StubAudit(entry))
    assert consumed["request_id"] == "resumed"
    assert consumed["output"] == entry["output"]
    assert consumed["evidence"]["replayed_from"] == "first"

    c_binding, c_replay, c_request, _c_record, c_entry = _settled_fixture(
        state=EffectState.FAILED,
        error_code="CANCELLED",
        error="cancelled",
        terminal="cancelled",
    )
    cancelled = consume_settled_receipt(c_binding, c_replay, c_request, _StubAudit(c_entry))
    assert cancelled["success"] is False
    assert cancelled["terminal"] == "cancelled"


@pytest.mark.parametrize(
    "case",
    [
        "missing_record",
        "binding_run_id",
        "binding_worker_id",
        "binding_scope",
        "replay_idempotency_key",
        "replay_receipt_key",
        "record_state_intent",
        "record_state_uncertain",
        "request_arguments",
        "request_tool_name",
        "request_effects",
    ],
)
def test_consume_settled_receipt_rejects_journal_proof_mismatch(case):
    binding, replay, request, record, entry = _settled_fixture()
    if case == "missing_record":
        binding = replace(binding, journal=_StubJournal(None))
    elif case == "binding_run_id":
        binding = replace(binding, run_id="other-run")
    elif case == "binding_worker_id":
        binding = replace(binding, worker_id="other-worker")
    elif case == "binding_scope":
        binding = replace(binding, scope="/other-workspace")
    elif case == "replay_idempotency_key":
        replay = SettledEffectReplay("other-idem", replay.receipt_key, intent_id=replay.intent_id)
    elif case == "replay_receipt_key":
        replay = SettledEffectReplay(replay.idempotency_key, "other-receipt", intent_id=replay.intent_id)
    elif case == "record_state_intent":
        binding = replace(
            binding,
            journal=_StubJournal(replace(record, state=EffectState.INTENT, outcome_digest="", receipt_key="")),
        )
    elif case == "record_state_uncertain":
        binding = replace(
            binding,
            journal=_StubJournal(replace(record, state=EffectState.UNCERTAIN)),
        )
    elif case == "request_arguments":
        request = replace(request, arguments={"path": "append.txt", "content": "mutated"})
    elif case == "request_tool_name":
        request = replace(request, tool_name="delete_file")
    elif case == "request_effects":
        request = replace(request, permission=ToolPermission(frozenset({"read_files"})))

    with pytest.raises(EffectJournalError, match="no matching journal proof"):
        consume_settled_receipt(binding, replay, request, _StubAudit(entry))


@pytest.mark.parametrize(
    "case",
    [
        "schema",
        "request_id",
        "tool_name",
        "principal_id",
        "workspace_roots",
        "source",
        "auth_level",
        "session_id",
        "project_id",
        "execution_world",
        "argument_digest",
        "effects",
        "success_flipped",
        "success_non_bool",
        "result_digest",
        "output_missing",
        "output_tampered",
        "terminal_wrong_for_completed",
        "terminal_wrong_for_failed",
        "terminal_wrong_for_cancelled",
        "evidence_not_mapping",
        "schema_selection_missing_in_receipt",
        "schema_selection_different",
        "schema_selection_unexpected_in_receipt",
    ],
)
def test_consume_settled_receipt_rejects_durable_receipt_mismatch(case):
    if case == "terminal_wrong_for_failed":
        binding, replay, request, _record, entry = _settled_fixture(
            state=EffectState.FAILED, error_code="CHECK_FAILED", error="boom", terminal="completed",
        )
    elif case == "terminal_wrong_for_cancelled":
        binding, replay, request, _record, entry = _settled_fixture(
            state=EffectState.FAILED, error_code="CANCELLED", error="cancelled", terminal="failed",
        )
    elif case in {"schema_selection_missing_in_receipt", "schema_selection_different"}:
        selection = ToolSchemaSelection(visible_names=frozenset({"write_file"}), selection_id="sel-1")
        binding, replay, request, _record, entry = _settled_fixture(schema_selection=selection)
        if case == "schema_selection_missing_in_receipt":
            entry.pop("tool_schema_selection")
        else:
            other = ToolSchemaSelection(visible_names=frozenset({"write_file"}), selection_id="sel-other")
            entry["tool_schema_selection"] = other.marker()
    else:
        binding, replay, request, _record, entry = _settled_fixture()
        if case == "schema":
            entry["schema"] = "tool-audit-record-v1"
        elif case == "request_id":
            entry["request_id"] = "other-receipt"
        elif case == "tool_name":
            entry["tool_name"] = "other_tool"
        elif case == "principal_id":
            request = replace(request, scope=replace(request.scope, principal_id="other-user"))
        elif case == "workspace_roots":
            request = replace(request, scope=replace(request.scope, workspace_roots=("/other-ws",)))
        elif case == "source":
            request = replace(request, scope=replace(request.scope, source="mcp"))
        elif case == "auth_level":
            request = replace(request, scope=replace(request.scope, auth_level="user"))
        elif case == "session_id":
            request = replace(request, session_id="sess-other")
        elif case == "project_id":
            request = replace(request, project_id="proj-other")
        elif case == "execution_world":
            request = replace(request, execution_world="sandbox")
        elif case == "argument_digest":
            entry["argument_digest"] = "0" * 64
        elif case == "effects":
            entry["effects"] = ["read_files"]
        elif case == "success_flipped":
            entry["success"] = False
        elif case == "success_non_bool":
            entry["success"] = 1
        elif case == "result_digest":
            entry["result_digest"] = "0" * 64
        elif case == "output_missing":
            entry.pop("output")
        elif case == "output_tampered":
            entry["output"] = {"files": ["append.txt"], "bytes": 999}
        elif case == "terminal_wrong_for_completed":
            entry["terminal"] = "failed"
        elif case == "evidence_not_mapping":
            entry["evidence"] = ["not-a-mapping"]
        elif case == "schema_selection_unexpected_in_receipt":
            entry["tool_schema_selection"] = ToolSchemaSelection(
                visible_names=frozenset({"write_file"}), selection_id="sel-unexpected",
            ).marker()

    with pytest.raises(EffectJournalError, match="does not match its durable receipt"):
        consume_settled_receipt(binding, replay, request, _StubAudit(entry))


_RECEIPT_MISMATCH = "settled tool output does not match its durable receipt"
_REFUSAL_REASONS = {
    "binding_run_id": "does not belong to the bound journal run",
    "binding_worker_id": "does not belong to the bound journal run",
    "binding_scope": "no matching journal proof",
    "request_arguments": "a different request was already admitted",
    "principal_id": _RECEIPT_MISMATCH,
    "workspace_roots": _RECEIPT_MISMATCH,
    "tampered_output": _RECEIPT_MISMATCH,
    "tampered_terminal": _RECEIPT_MISMATCH,
    "schema_selection": _RECEIPT_MISMATCH,
}


@pytest.mark.parametrize(
    "mutation",
    [
        "binding_run_id",
        "binding_worker_id",
        "binding_scope",
        "request_arguments",
        "principal_id",
        "workspace_roots",
        "tampered_output",
        "tampered_terminal",
        "schema_selection",
    ],
)
def test_gateway_refuses_mismatched_settled_replay_without_invoking_tool(tmp_path, mutation):
    journal_path = tmp_path / "effects.db"
    audit_path = tmp_path / "audit.jsonl"
    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path)
    ports = _Ports(tmp_path / "append.txt")
    binding = JournalBinding(journal, "child-run", "worker", 1, "/workspace")
    initial_request = ToolGatewayRequest(
        "first",
        "write_file",
        {"path": "append.txt", "content": "x"},
        ToolScope(
            "owner",
            workspace_roots=("/workspace",),
            allowed_effects=frozenset({"write_files"}),
            source="worker",
        ),
        ToolPermission(frozenset({"write_files"})),
    )
    with bound(binding), gateway_calls.bound(_sequence()):
        _gateway(ports, audit).execute(initial_request)
    assert ports.calls == 1

    before = journal.effects_since("child-run", 0).records
    receipts = {record.idempotency_key: record.receipt_key for record in before}

    if mutation in {"tampered_output", "tampered_terminal"}:
        lines = audit_path.read_text(encoding="utf-8").splitlines()
        row = json.loads(lines[0])
        row.pop("audit_digest", None)
        if mutation == "tampered_output":
            row["output"] = {"files": ["append.txt"], "bytes": 999}
        else:
            row["terminal"] = "failed"
        row["audit_digest"] = _audit_digest(row)
        audit_path.write_text(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path)
    resumed_binding = replace(binding, journal=journal, owner_epoch=2)
    resumed_request = replace(initial_request, request_id="resumed")

    if mutation == "binding_run_id":
        journal.claim_owner("other-run", "worker", 2)
        resumed_binding = replace(resumed_binding, run_id="other-run")
    elif mutation == "binding_worker_id":
        journal.claim_owner("child-run", "other-worker", 2)
        resumed_binding = replace(resumed_binding, worker_id="other-worker")
    elif mutation == "binding_scope":
        journal.claim_owner("child-run", "worker", 2)
        resumed_binding = replace(resumed_binding, scope="/other-workspace")
    else:
        journal.claim_owner("child-run", "worker", 2)

    if mutation == "request_arguments":
        resumed_request = replace(resumed_request, arguments={"path": "append.txt", "content": "mutated"})
    elif mutation == "principal_id":
        resumed_request = replace(
            resumed_request, scope=replace(resumed_request.scope, principal_id="other-user"),
        )
    elif mutation == "workspace_roots":
        resumed_request = replace(
            resumed_request, scope=replace(resumed_request.scope, workspace_roots=("/other-ws",)),
        )
    elif mutation == "schema_selection":
        resumed_request = replace(
            resumed_request,
            schema_selection=ToolSchemaSelection(
                visible_names=frozenset({"write_file"}), selection_id="sel-new",
            ),
        )

    with bound(resumed_binding), settled_receipts(receipts), gateway_calls.bound(_sequence()):
        with pytest.raises(EffectJournalError, match=_REFUSAL_REASONS[mutation]):
            _gateway(ports, audit).execute(resumed_request)

    # The invoker must never be called when settled receipt verification rejects.
    assert ports.calls == 1
    assert ports.target.read_text() == "x"


def _selected(request_id, names, content="x"):
    return replace(
        _request(request_id, content),
        schema_selection=ToolSchemaSelection(frozenset(names), selection_id="turn-1"),
    )


def _record_selected_then_reopen(tmp_path, names):
    journal_path = tmp_path / "effects.db"
    audit_path = tmp_path / "audit.jsonl"
    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path)
    ports = _Ports(tmp_path / "append.txt")
    binding = JournalBinding(journal, "child-run", "worker", 1, "/workspace")
    with bound(binding), gateway_calls.bound(_sequence()):
        first = _gateway(ports, audit).execute(_selected("first", names))
    before = journal.effects_since("child-run", 0).records
    journal = SQLiteEffectJournal(journal_path)
    audit = DurableToolAuditRepository(audit_path)
    journal.claim_owner("child-run", "worker", 2)
    receipts = {record.idempotency_key: record.receipt_key for record in before}
    return first, ports, audit, replace(binding, journal=journal, owner_epoch=2), receipts


def test_settled_output_with_schema_selection_replays_after_json_round_trip(tmp_path):
    names = ["write_file", "read_file"]
    first, ports, audit, binding, receipts = _record_selected_then_reopen(tmp_path, names)
    with bound(binding), settled_receipts(receipts), gateway_calls.bound(_sequence()):
        replay = _gateway(ports, audit).execute(_selected("resumed", names))
    assert replay.output == first.output
    assert replay.evidence["replayed_from"] == "first"
    assert ports.calls == 1


def test_settled_output_with_different_schema_selection_is_refused(tmp_path):
    _first, ports, audit, binding, receipts = _record_selected_then_reopen(
        tmp_path, ["write_file", "read_file"],
    )
    with bound(binding), settled_receipts(receipts), gateway_calls.bound(_sequence()):
        with pytest.raises(EffectJournalError, match="does not match its durable receipt"):
            _gateway(ports, audit).execute(_selected("resumed", ["write_file", "list_dir"]))
    assert ports.calls == 1
