"""Tests for R39: ``compute_*`` extracted to ``compute_tools.py`` and registered in ``typed_tools.py``."""
from __future__ import annotations

import ast
import base64
import importlib
import io
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import permission_modes as pm
import pytest

from sonder_runtime.adapters.developer_tools_executor import DeveloperToolExecutor
from sonder_runtime.adapters.persistence.tool_audit import DurableToolAuditRepository
from sonder_runtime.adapters.typed_tool_executor import PackagedToolExecutor
from sonder_runtime.application.compute_fabric.jobs import RemoteJobReceipt
from sonder_runtime.application.compute_fabric.service import ComputeSubmission
from sonder_runtime.application.tools.facade import ReceiptStore, ToolApplicationFacade
from sonder_runtime.application.tools.gateway_contract import (
    ToolGatewayRequest,
    ToolPermission,
    ToolScope,
)
from sonder_runtime.bootstrap import native_mcp, typed_tools
from sonder_runtime.bootstrap.developer_tools import DeveloperToolPermissionEvaluator
from sonder_runtime.domain.common.errors import Forbidden
from sonder_runtime.domain.compute_fabric import PlacementDecision

EXPECTED_COMPUTE_TOOLS = (
    "compute_submit",
    "compute_status",
    "compute_cancel",
    "compute_artifact_fetch",
)


class _FakeComputeService:
    def __init__(self) -> None:
        self.submissions = []
        self.cancellations = []
        self.fetches = []

    @staticmethod
    def _submission(controller_id: str, state: str = "running") -> ComputeSubmission:
        return ComputeSubmission(
            "node-alpha",
            PlacementDecision(controller_id, "node-alpha", (), ("node-alpha",), ()),
            RemoteJobReceipt(
                worker_id="node-alpha",
                remote_job_id="remote-42",
                controller_job_id=controller_id,
                idempotency_key="idem-42",
                request_sha256="f" * 64,
                state=state,
            ),
        )

    def submit(self, request, envelope):
        self.submissions.append((request, envelope))
        return self._submission(request.request_id, state="running")

    def status(self, controller_job_id: str):
        return self._submission(controller_job_id, state="succeeded")

    def cancel(self, controller_job_id: str, *, reason: str):
        self.cancellations.append((controller_job_id, reason))
        return self._submission(controller_job_id, state="cancelled")

    def fetch_artifact(self, controller_job_id: str, name: str, *, max_bytes: int = 80_000):
        self.fetches.append((controller_job_id, name, max_bytes))
        raw = b"compute-artifact-payload"
        return SimpleNamespace(
            receipt=SimpleNamespace(
                name=name,
                size_bytes=len(raw),
                mime_type="text/plain",
                sha256="e" * 64,
            ),
            content=raw,
        )


def _request(tool_name: str, arguments: dict[str, object], *, source: str = "mcp") -> ToolGatewayRequest:
    descriptor = typed_tools.typed_tool_registry().require(tool_name)
    effects = frozenset(effect.name.lower() for effect in descriptor.effects)
    return ToolGatewayRequest(
        request_id=f"req-{uuid.uuid4().hex}",
        tool_name=tool_name,
        arguments=arguments,
        scope=ToolScope(
            principal_id="local-owner",
            workspace_roots=(),
            allowed_effects=effects,
            source=source,
        ),
        permission=ToolPermission(effects),
        execution_world="local",
    )


def _compose_compute_facade(tmp_path: Path, service: _FakeComputeService | None):
    compute_tools = importlib.import_module("sonder_runtime.bootstrap.compute_tools")
    audit = DurableToolAuditRepository(tmp_path / "tool-audit.jsonl")
    executor = compute_tools.compute_tool_executor(
        (lambda: service) if service is not None else None,
        DeveloperToolExecutor(None, PackagedToolExecutor()),
    )
    facade = ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        executor,
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
        audit=audit,
        permissions=(
            DeveloperToolPermissionEvaluator(None, policy_names=typed_tools.POLICY_NAMES),
        ),
    )
    return facade, audit


def _native_call(app, name: str, arguments: dict[str, object]) -> dict[str, object]:
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2.0", "capabilities": {"tools": {}}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    ]
    out = io.StringIO()
    native_mcp.run_native_mcp(
        app,
        input_stream=io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n"),
        output_stream=out,
    )
    return [json.loads(line) for line in out.getvalue().splitlines()][1]["result"]


def test_compute_tools_module_owns_bindings_and_typed_tools_registers_them():
    compute_tools = importlib.import_module("sonder_runtime.bootstrap.compute_tools")

    assert tuple(compute_tools.COMPUTE_TYPED_TOOLS) == EXPECTED_COMPUTE_TOOLS
    assert tuple(typed_tools.COMPUTE_TOOLS) == EXPECTED_COMPUTE_TOOLS
    assert set(EXPECTED_COMPUTE_TOOLS) <= set(typed_tools.TYPED_TOOLS)
    assert set(EXPECTED_COMPUTE_TOOLS) <= set(native_mcp._TYPED_TOOL_NAMES)

    typed_reg = typed_tools.typed_tool_registry()
    native_reg = native_mcp.native_tool_registry()
    for name in EXPECTED_COMPUTE_TOOLS:
        typed_desc = typed_reg.get(name)
        native_desc = native_reg.get(name)
        assert typed_desc is not None and native_desc is not None, name
        assert typed_desc.input_schema == native_desc.input_schema
        assert typed_desc.effects == native_desc.effects
        assert typed_desc.execution_class == native_desc.execution_class
        assert typed_desc.traits == native_desc.traits

    policy = typed_tools.typed_tool_policy()
    compute_rules = {
        rule.tool for rule in policy.rules if rule.rule_id.startswith("compute:")
    }
    assert compute_rules == set(EXPECTED_COMPUTE_TOOLS)

    # Confirm compute_result and descriptor definitions moved out of native_mcp.py.
    native_source = Path(native_mcp.__file__).read_text(encoding="utf-8")
    tree = ast.parse(native_source)
    func_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "compute_result" not in func_names
    top_assigns = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "_COMPUTE_TOOLS" not in top_assigns
    assert "_COMPUTE_WORKLOADS" not in top_assigns


def test_typed_gateway_and_native_mcp_compute_calls_produce_identical_outputs_and_receipts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(pm, "_rule_lookup", lambda _tool: None)
    monkeypatch.setitem(pm._STATE, "mode", pm.AUTO)

    typed_service = _FakeComputeService()
    typed_facade, typed_audit = _compose_compute_facade(tmp_path / "typed", typed_service)

    native_service = _FakeComputeService()
    native_facade, native_audit = _compose_compute_facade(tmp_path / "native", native_service)
    app = SimpleNamespace(
        config=SimpleNamespace(state=SimpleNamespace(workspace_roots=())),
        tools=native_facade,
        compute_service=lambda: native_service,
        tool_executor=None,
    )

    calls = [
        (
            "compute_submit",
            {
                "request_id": "job-1",
                "idempotency_key": "idem-42",
                "workload": "build",
                "catalog_entry_id": "cmake-build",
                "workspace_mapping": "sonder",
                "relative_cwd": ".",
                "arguments": ["--config", "Release"],
                "deadline_seconds": 120,
                "idempotent": True,
                "allow_remote": False,
            },
        ),
        ("compute_status", {"controller_job_id": "job-1"}),
        ("compute_artifact_fetch", {"controller_job_id": "job-1", "name": "build.log", "max_bytes": 4096}),
        ("compute_cancel", {"controller_job_id": "job-1", "reason": "done"}),
    ]

    for name, arguments in calls:
        receipt = typed_facade.execute(_request(name, arguments))
        native_res = _native_call(app, name, arguments)

        assert receipt.success is True, (name, receipt.error_code, receipt.output)
        assert native_res["isError"] is False, (name, native_res)
        assert json.loads(receipt.output) == json.loads(str(native_res["output"]))

    artifact_body = json.loads(typed_facade.receipts[2].output)
    assert base64.b64decode(artifact_body["content_base64"]) == b"compute-artifact-payload"

    assert len(typed_audit.read()) == 4
    assert len(native_audit.read()) == 4
    typed_audit.verify()
    native_audit.verify()


def test_unconfigured_compute_fabric_reports_dependency_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "_rule_lookup", lambda _tool: None)
    monkeypatch.setitem(pm._STATE, "mode", pm.AUTO)

    facade, _audit = _compose_compute_facade(tmp_path, None)
    receipt = facade.execute(_request("compute_status", {"controller_job_id": "job-missing"}))
    assert receipt.success is False
    assert receipt.error_code == "DependencyUnavailable"
    assert "compute fabric is not configured" in receipt.output


def test_compute_typed_tools_enforce_permission_modes_and_deny_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "_rule_lookup", lambda _tool: None)
    monkeypatch.setitem(pm._STATE, "mode", pm.MANUAL)

    service = _FakeComputeService()
    facade, _audit = _compose_compute_facade(tmp_path, service)

    # Safe reads succeed unattended in manual mode.
    status_receipt = facade.execute(_request("compute_status", {"controller_job_id": "job-1"}))
    assert status_receipt.success is True

    # Execution and mutation tools are refused unattended in manual mode.
    with pytest.raises(Forbidden):
        facade.execute(
            _request(
                "compute_submit",
                {
                    "request_id": "job-denied",
                    "workload": "test",
                    "catalog_entry_id": "pytest",
                    "workspace_mapping": "sonder",
                    "allow_remote": False,
                },
            )
        )
    with pytest.raises(Forbidden):
        facade.execute(
            _request("compute_cancel", {"controller_job_id": "job-denied", "reason": "stop"})
        )
    assert service.submissions == []
    assert service.cancellations == []

    # An operator deny rule also blocks compute_artifact_fetch through the typed gateway.
    monkeypatch.setattr(
        pm,
        "_rule_lookup",
        lambda tool: {"action": "deny", "reason": "operator blocked"} if tool == "compute_artifact_fetch" else None,
    )
    with pytest.raises(Forbidden):
        facade.execute(
            _request("compute_artifact_fetch", {"controller_job_id": "job-1", "name": "out.txt"})
        )
    assert service.fetches == []


def test_real_executor_chain_serves_compute_tools_through_the_typed_gateway(tmp_path, monkeypatch):
    """The app's own chain (``_debug_executor_chain``) puts compute at its head."""
    from sonder_runtime.bootstrap import app as bootstrap_app

    monkeypatch.setattr(pm, "_rule_lookup", lambda _tool: None)
    monkeypatch.setitem(pm._STATE, "mode", pm.AUTO)
    service = _FakeComputeService()
    facade = ToolApplicationFacade.compose(
        typed_tools.typed_tool_registry(),
        bootstrap_app._debug_executor_chain(None, None, compute_service=lambda: service),
        policy=typed_tools.typed_tool_policy(),
        receipts=ReceiptStore(),
        audit=DurableToolAuditRepository(tmp_path / "tool-audit.jsonl"),
        permissions=(
            DeveloperToolPermissionEvaluator(None, policy_names=typed_tools.POLICY_NAMES),
        ),
    )
    receipt = facade.execute(_request("compute_status", {"controller_job_id": "job-9"}))
    assert receipt.success is True, (receipt.error_code, receipt.output)
    assert json.loads(receipt.output)["controller_job_id"] == "job-9"
