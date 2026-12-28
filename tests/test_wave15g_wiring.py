"""Wave-15G integration tests covering all four runtime wiring seams and R1 fixes.

Seams:
1. W19-N05 clangd ``prefetch_diagnostics`` wired into ``BuildFixService``.
2. ``OllamaWorkerPool.operator_status_lines`` + opt-in ``refresh_inventory`` in
   ``sonder_doctor``, ``providers status``, and ``/providers``.
3. ``ExternalMcpBridge`` strictly opt-in discovery exposing ``safe_manifest()`` only.
4. W13.Sonder-Runtime.09 ``discover_retained_agents`` / ``send_retained_agent_message`` /
   ``receive_retained_agent_messages`` wired through ``server`` and ``/agents``.
5. Non-probing ``GET /health`` ``npu.warmup`` projection for Observatory.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(_ROOT / "runtime"))

import master_orchestrator  # noqa: E402
import permission_modes as pm  # noqa: E402
import server  # noqa: E402
import sonder_doctor  # noqa: E402
from sonder_runtime import __main__ as cli_main  # noqa: E402
from sonder_runtime.adapters import command_catalog, external_mcp  # noqa: E402
from sonder_runtime.adapters.accelerators.npu import service as npu_service  # noqa: E402
from sonder_runtime.adapters.inference import ollama_pool  # noqa: E402
from sonder_runtime.adapters.web.lifecycle import RuntimeLifecycle  # noqa: E402
from sonder_runtime.bootstrap import operator_surfaces  # noqa: E402
from sonder_runtime.domain.build.repair import FixStopReason  # noqa: E402
from tests.test_build_fix_service import (  # noqa: E402
    Harness,
    patch,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Seam 1: W19-N05 prefetch_diagnostics in BuildFixService
# ---------------------------------------------------------------------------


def test_build_fix_prefetches_confined_post_build_diagnostics(tmp_path: Path):
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "src/a.cpp": "int a() { ERR return 0; }\n",
        "src/b.cpp": "int b() { ERR return 0; }\n",
        "src/pch_user.cpp": "int p() { ERR return 0; }\n",
        "src/unity_part.cpp": "int u() { ERR return 0; }\n",
        "tools/gen.cpp": "int g() { ERR return 0; }\n",
    }
    prefetched: list[str] = []
    context_calls: list[tuple[str, int]] = []

    class FakeNavigator:
        def prefetch_diagnostics(self, file_rel: str, op_ctx):
            assert op_ctx is not None
            prefetched.append(file_rel)
            return ({"file": file_rel, "line": 1, "severity": "error", "message": "boom"},)

        def context_for(self, file_rel: str, diags: tuple, op_ctx, *, max_items: int = 8):
            context_calls.append((file_rel, len(diags)))
            return ({"file": file_rel, "line": 1, "column": 1, "hover": "int"},)

        def close(self):
            pass

    h = Harness(tmp_path, files=files, script=[
        patch("src/a.cpp", "ERR", "/*ok*/"),
    ])
    h.service._navigator_factory = lambda _model, _ctx: FakeNavigator()
    _job_id, report = h.run(attempts=1, apply=True, focus_file="src\\a.cpp")

    assert prefetched
    assert len(prefetched) == 4
    assert prefetched.count("src/a.cpp") == 1
    assert all(not p.startswith("..") for p in prefetched)
    assert sum("clangd prefetched" in note for note in report.notes) == 1
    assert context_calls
    # Non-empty compiler diagnostics skip synchronous prefetch in _evidence
    assert prefetched.count("src/a.cpp") == 1


def test_build_fix_prefetch_refuses_escape_and_degrades_gracefully(tmp_path: Path):
    files = {"src/a.cpp": "int a() { ERR return 0; }\n"}
    prefetched: list[str] = []

    class MinimalNavigator:
        """No prefetch_diagnostics method at all."""

        def context_for(self, file_rel: str, diags: tuple, op_ctx, *, max_items: int = 8):
            return ()

        def close(self):
            pass

    (tmp_path / "min" / "proj").mkdir(parents=True, exist_ok=True)
    h1 = Harness(tmp_path / "min", files=files, script=[
        patch("src/a.cpp", "ERR", "/*ok*/"),
    ])
    h1.service._navigator_factory = lambda _model, _ctx: MinimalNavigator()
    _job_id, report = h1.run(attempts=1, apply=True)
    assert report.stop_reason is FixStopReason.FIXED
    assert not any("clangd prefetch" in note for note in report.notes)

    class FailingNavigator:
        def prefetch_diagnostics(self, file_rel: str, op_ctx):
            prefetched.append(file_rel)
            raise RuntimeError("secret-token-should-not-leak")

        def context_for(self, file_rel: str, diags: tuple, op_ctx, *, max_items: int = 8):
            return ()

        def close(self):
            pass

    (tmp_path / "fail" / "proj").mkdir(parents=True, exist_ok=True)
    h2 = Harness(tmp_path / "fail", files=files, script=[
        patch("src/a.cpp", "ERR", "/*ok*/"),
    ])
    h2.service._navigator_factory = lambda _model, _ctx: FailingNavigator()
    _job_id2, report2 = h2.run(attempts=1, apply=True)
    assert any("clangd prefetch unavailable: RuntimeError" in note for note in report2.notes)
    assert not any("secret-token-should-not-leak" in note for note in report2.notes)

    # Path confinement unit checks including missing/invalid workspace root failing closed
    valid_run = SimpleNamespace(plan=SimpleNamespace(project_root=str(tmp_path / "fail" / "proj")))
    assert h2.service._confined_prefetch_rel(valid_run, "../outside.cpp") is None
    assert h2.service._confined_prefetch_rel(valid_run, "/etc/passwd") is None
    assert h2.service._confined_prefetch_rel(valid_run, "src/a.cpp") == "src/a.cpp"
    missing_run = SimpleNamespace(plan=SimpleNamespace(project_root=str(tmp_path / "does-not-exist")))
    assert h2.service._confined_prefetch_rel(missing_run, "src/a.cpp") is None
    empty_run = SimpleNamespace(plan=SimpleNamespace(project_root=""))
    assert h2.service._confined_prefetch_rel(empty_run, "src/a.cpp") is None


# ---------------------------------------------------------------------------
# Seam 2: OllamaWorkerPool.operator_status_lines + opt-in refresh_inventory
# ---------------------------------------------------------------------------


def _fake_pool():
    return ollama_pool.OllamaWorkerPool(
        "http://127.0.0.1:11434",
        ("http://127.0.0.1:11435",),
        allow_remote=False,
    )


def test_doctor_pool_summary_is_offline_by_default_and_refreshes_on_opt_in(monkeypatch):
    pool = _fake_pool()
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n: int = -1) -> bytes:
            return self._body

    def _fake_admitted_get(_pool, origin: str, path: str, *, timeout: float):
        calls.append(origin + path)
        return _FakeResp(json.dumps({"models": [{"name": "qwen2.5:7b"}]}).encode("utf-8"))

    monkeypatch.setattr(ollama_pool, "admitted_get", _fake_admitted_get)

    offline = sonder_doctor.ollama_pool_operator_summary(pool, refresh_inventory=False)
    assert calls == []
    assert offline["refresh_results"] is None
    assert any("Ollama pool:" in line for line in offline["lines"])

    refreshed = sonder_doctor.ollama_pool_operator_summary(pool, refresh_inventory=True, timeout=2.0)
    assert len(calls) >= 1
    assert all(c.endswith("/v1/models") for c in calls)
    assert isinstance(refreshed["refresh_results"], dict)
    assert any("Ollama pool:" in line for line in refreshed["lines"])


def test_cmd_providers_and_slash_providers_wire_pool_and_scrub_refresh(monkeypatch, capsys):
    pool = _fake_pool()
    refresh_calls: list[str] = []
    secret = "sk-LIVE-POOL-SECRET-1234567890"
    monkeypatch.setattr(
        cli_main, "_resolve_gateway_coalescing_snapshot", lambda _cfg: ("unavailable", None),
    )
    monkeypatch.setattr(cli_main, "_load_config", lambda _args: SimpleNamespace(
        inference=SimpleNamespace(url="http://127.0.0.1:11434"),
    ))
    monkeypatch.setattr(ollama_pool, "configured_pool", lambda: pool)
    monkeypatch.setattr(
        pool, "refresh_inventory",
        lambda _fn: (refresh_calls.append("refresh") or {f"worker-{secret}": f"error: Bearer {secret}"}),
    )

    # Offline JSON
    assert cli_main.cmd_providers(SimpleNamespace(json=True, refresh_inventory=False)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "ollama_pool" in payload
    assert any("Ollama pool:" in line for line in payload["ollama_pool"]["lines"])
    assert refresh_calls == []

    # Opt-in refresh JSON scrubs both key & value
    assert cli_main.cmd_providers(SimpleNamespace(json=True, refresh_inventory=True)) == 0
    out_json = capsys.readouterr().out
    assert secret not in out_json
    ref_payload = json.loads(out_json)
    assert ref_payload["ollama_pool"]["refresh_results"] is not None

    # Opt-in refresh text surfaces scrubbed refresh_results
    assert cli_main.cmd_providers(SimpleNamespace(json=False, refresh_inventory=True)) == 0
    out_text = capsys.readouterr().out
    assert "Ollama pool inventory refresh:" in out_text
    assert secret not in out_text

    # REPL /providers surface scrubs both key & value
    monkeypatch.setattr(server, "OLLAMA_POOL", pool)
    refresh_calls.clear()
    status_out = server.providers_command("status")
    assert "Ollama pool:" in status_out
    assert refresh_calls == []
    refresh_out = server.providers_command("refresh")
    assert "Inventory refresh:" in refresh_out
    assert secret not in refresh_out
    assert len(refresh_calls) == 1


# ---------------------------------------------------------------------------
# Seam 3: ExternalMcpBridge strictly opt-in discovery & safe_manifest()
# ---------------------------------------------------------------------------


def test_external_mcp_opt_in_discovery_exposes_safe_manifest_and_strict_types():
    raw = [
        {
            "name": "docs",
            "enabled": True,
            "approved": True,
            "endpoint": "http://127.0.0.1:8765/mcp",
            "credential_env": "SONDER_SECRET_MCP_TOKEN",
            "allow_remote": False,
            "trust_annotations": False,
            "tools": [{"name": "search", "read_only": True, "capabilities": ["read"]}],
        },
        {"name": "unapproved", "enabled": True, "approved": False, "endpoint": "http://127.0.0.1:8766/mcp", "tools": ["peek"]},
        {"name": "disabled", "enabled": False, "approved": True, "endpoint": "http://127.0.0.1:8767/mcp", "tools": ["peek"]},
        {"name": "subprocess-nope", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8768/mcp", "command": "evil.exe", "tools": ["run"]},
        {"name": "secret-nope", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8769/mcp", "token": "sk-SUPER-SECRET-1234567890", "tools": ["read"]},
        {"name": "str-bool-remote", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8770/mcp", "allow_remote": "false", "tools": ["read"]},
        {"name": "str-bool-trust", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8771/mcp", "trust_annotations": "false", "tools": ["read"]},
        {"name": "str-bool-readonly", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8772/mcp", "tools": [{"name": "read", "read_only": "false"}]},
        {"name": "bool-timeout", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8773/mcp", "timeout_seconds": True, "tools": ["read"]},
        {"name": "nested-secret", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8774/mcp", "meta": {"api_key": "inline"}, "tools": ["read"]},
    ]

    off = external_mcp.inspect_external_mcp_manifests(raw, opt_in=False)
    assert off == {"enabled": False, "status": "disabled", "enabled_capabilities": [], "servers": [], "rejected_count": 0}
    assert external_mcp.load_opt_in_external_mcp_bridge(raw, enabled=False) == (None, 0)

    on = external_mcp.inspect_external_mcp_manifests(raw, opt_in=True)
    rendered = json.dumps(on)
    assert on["enabled"] is True
    assert on["status"] == "warn"
    assert on["rejected_count"] == 9
    assert [s["name"] for s in on["servers"]] == ["docs"]
    assert on["servers"][0]["credential_configured"] is True
    assert "SONDER_SECRET_MCP_TOKEN" not in rendered
    assert "127.0.0.1:8765" not in rendered
    assert "sk-SUPER-SECRET" not in rendered
    assert "evil.exe" not in rendered

    # >64 servers counts overflow entries in rejected_count
    many = [
        {"name": f"srv{i}", "enabled": True, "approved": True, "endpoint": "http://127.0.0.1:8800/mcp", "tools": ["t"]}
        for i in range(67)
    ]
    many_report = external_mcp.inspect_external_mcp_manifests(many, opt_in=True)
    assert len(many_report["servers"]) == 64
    assert many_report["rejected_count"] == 3

    noop = external_mcp._NoopDiscoveryTransport()
    with pytest.raises(external_mcp.ExternalMcpError) as exc_info:
        asyncio.run(noop.invoke(SimpleNamespace()))  # type: ignore[arg-type]
    assert exc_info.value.code == "DISCOVERY_ONLY"


def test_doctor_and_cli_and_slash_mcp_wire_external_manifest(monkeypatch, capsys):
    assert sonder_doctor._check_external_mcp(opt_in=False)["status"] == "skipped"

    raw = [{
        "name": "safe-docs",
        "enabled": True,
        "approved": True,
        "endpoint": "http://127.0.0.1:8799/mcp",
        "tools": ["lookup"],
    }]
    enabled_check = sonder_doctor._check_external_mcp(opt_in=True, raw_servers=raw)
    assert enabled_check["status"] == "ok"
    assert "safe_manifest only" in enabled_check["detail"]

    monkeypatch.setattr(cli_main, "_load_config", lambda _args: SimpleNamespace(
        external_mcp=SimpleNamespace(enabled=False, servers=raw),
    ))
    assert cli_main.cmd_mcp(SimpleNamespace(inspect_external=True)) == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["enabled"] is True
    assert cli_payload["servers"][0]["name"] == "safe-docs"
    assert "127.0.0.1:8799" not in json.dumps(cli_payload)

    monkeypatch.setattr(server, "_APP_GRAPH", SimpleNamespace(
        config=SimpleNamespace(external_mcp=SimpleNamespace(enabled=False, servers=raw)),
    ))
    slash_off = json.loads(server._mcp_command("external"))
    assert slash_off["status"] == "disabled"
    assert slash_off["servers"] == []


# ---------------------------------------------------------------------------
# Seam 4: W13.Sonder-Runtime.09 retained-agent discovery & mailbox + permissions
# ---------------------------------------------------------------------------


def test_retained_agent_server_real_refusal_and_slash_permissions(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(server, "active_task_account_scope", lambda: None)
    master_orchestrator.reset_for_tests()
    project = str(tmp_path.resolve())
    master_id = master_orchestrator._new_agent("master", "coordinate", metadata={"project": project})
    child_id = master_orchestrator._new_agent("agent", "inspect", parent_id=master_id, metadata={"project": project})

    discovered = server.retained_agents_discover(project=project, parent_id=master_id, limit=500)
    assert {row["id"] for row in discovered} == {master_id, child_id}

    secret_msg = "check config with Bearer sk-abcdefghijklmnop1234567890"
    queued = server.retained_agent_send(master_id, child_id, secret_msg, mode="steer", project=project)
    assert queued["status"] == "queued"
    assert "sk-abcdefghijklmnop1234567890" not in queued.get("preview", "")

    with pytest.raises(ValueError, match="message body"):
        server.retained_agent_send(master_id, child_id, "", mode="steer", project=project)
    with pytest.raises(ValueError, match="exceeds"):
        server.retained_agent_send(master_id, child_id, "x" * 9000, mode="steer", project=project)

    delivered = server.retained_agent_receive(child_id, project=project, limit=99)
    assert len(delivered) == 1
    assert delivered[0]["message_id"] == queued["message_id"]
    assert "sk-abcdefghijklmnop1234567890" not in delivered[0].get("preview", "")

    # Fail-closed redaction when redactor raises
    def _boom(_text: str) -> str:
        raise RuntimeError("broken redactor")

    assert operator_surfaces.redact_retained_message_preview(
        "top-secret-value", redact=_boom,
    ) == "[redaction unavailable]"

    # /agents slash surface
    assert child_id in server.agents_command(f"discover {master_id}", project=project)
    assert "Queued follow_up" in server.agents_command(
        f"send {master_id} {child_id} follow_up hello-wave15g", project=project,
    )
    assert "hello-wave15g" in server.agents_command(f"receive {child_id} 4", project=project)

    # Real account_global_state_refusal path (no monkeypatch on loop_helpers!)
    monkeypatch.setattr(server, "active_task_account_scope", lambda: SimpleNamespace(account_id="acct-1"))
    with pytest.raises(PermissionError, match="retained_agents_discover"):
        server.retained_agents_discover(project=project)
    with pytest.raises(PermissionError, match="retained_agent_send"):
        server.retained_agent_send(master_id, child_id, "hi", mode="steer", project=project)
    with pytest.raises(PermissionError, match="retained_agent_receive"):
        server.retained_agent_receive(child_id, project=project)

    # Permission-gate narrowing: /agents send & receive denied in plan mode; discover allowed
    union = ("agent_lane", "master_status")
    assert command_catalog.narrow_branch_tools("/agents", "discover", union) == ("master_status",)
    assert command_catalog.narrow_branch_tools("/agents", "send a b steer hi", union) == union
    assert command_catalog.narrow_branch_tools("/agents", "receive b", union) == union
    assert pm.risk_of("agent_lane") == "execution"
    assert pm.risk_of("master_status") == "safe"

    # /masterstatus stays strictly read-only and never dispatches mutating agents_command
    calls: list[str] = []
    monkeypatch.setattr(server, "agents_command", lambda *_a, **_kw: calls.append("agents_command") or "mutated")
    monkeypatch.setattr(server, "master_status", lambda *_a, **_kw: "READ_ONLY_STATUS")
    monkeypatch.setattr(server, "_control_tool_refusal", lambda *_a, **_kw: "")
    assert server.control_command(f"/masterstatus send {master_id} {child_id} steer bypass", project=project) == "READ_ONLY_STATUS"
    assert calls == []


# ---------------------------------------------------------------------------
# Seam 5: Non-probing GET /health npu.warmup projection
# ---------------------------------------------------------------------------


def test_health_payload_projects_cached_npu_warmup_without_probing(monkeypatch):
    def _must_not_probe(*_a, **_kw):
        raise AssertionError("health_payload must not probe NPU hardware")

    monkeypatch.setattr(npu_service, "status", _must_not_probe)
    monkeypatch.setattr(npu_service, "cached_warmup_status", lambda: {
        "attempted": True, "state": "ready", "error_category": "", "targets": 2,
    })
    lifecycle = RuntimeLifecycle()
    monkeypatch.setattr(lifecycle, "adopt_legacy_start", lambda: None)
    monkeypatch.setattr(lifecycle, "_ensure_ollama_dependency_probed", lambda: None)
    payload = lifecycle.health_payload()
    assert payload["npu"]["warmup"] == {
        "attempted": True, "state": "ready", "error_category": "", "targets": 2,
    }
