"""Tests for depth-1 agent delegation, peer board coordination, SSE events, #74, and #78 fixes."""
from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import command_catalog
import master_orchestrator
import permission_modes as pm
import server
import sonder_runtime.interfaces.http.serve as serve
from sonder_runtime.adapters.chat_run_backend import ChatRunBackend
from sonder_runtime.adapters.inference import gpu_admission
from sonder_runtime.adapters.security import role_tool_policy
from sonder_runtime.adapters.security.approval_ledger import ApprovalLedger
from sonder_runtime.application.agents import delegation_runtime as rt
from sonder_runtime.application.chat.tool_loop import ChatToolTurn, build_tool_turn_manifest
from sonder_runtime.bootstrap import delegation_wiring
from sonder_runtime.domain.chat_tools import chat_tools_payload


@pytest.fixture(autouse=True)
def _restore_modes():
    prev_state = dict(pm._STATE)
    yield
    pm._STATE.clear()
    pm._STATE.update(prev_state)
    rt.clear_ephemeral_state()


def test_depth_1_delegation_allowed_and_depth_2_blocked(monkeypatch, tmp_path):
    pm.set_mode(pm.AUTO)
    seen = []

    def fake_agent_impl(prompt, **kwargs):
        seen.append((rt.current_depth(), rt.current_agent_id(), rt.current_agent_role(), kwargs.get("read_only")))
        # Depth-1 child sees delegation stripped from both full and compact help
        assert "delegate_task" not in server._agent_tool_help()
        assert "spawn_agents" not in server._agent_tool_help()
        assert "delegate_task" not in server._agent_tool_help(num_ctx=2048)
        assert "spawn_agents" not in server._agent_tool_help(num_ctx=2048)
        # Direct dispatch at depth 1 fails closed
        refused = server._agent_dispatch("delegate_task", {"task": "nested"})
        assert "blocked at delegation depth 1" in refused
        refused_batch = server._agent_dispatch("spawn_agents", {"tasks": [{"task": "nested"}]})
        assert "blocked at delegation depth 1" in refused_batch
        return f"done by {rt.current_agent_id()}"

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    out = server._agent_dispatch(
        "delegate_task",
        {"task": "Inspect file.py", "name": "scout"},
        repository_extra_roots=str(tmp_path),
    )
    assert "delegation completed: 1/1 succeeded" in out
    assert "@scout" in out
    assert seen == [(1, "scout", "scout", False)]


def test_parallel_spawn_agents_main_and_node1_and_master_status(monkeypatch):
    pm.set_mode(pm.AUTO)
    in_flight = []
    live_snapshots = []

    class FakePool:
        enabled = True

        def pool_capacity_summary(self):
            return {"total_slots": 3, "healthy_worker_count": 2, "workers": []}

        @contextlib.contextmanager
        def local_agent_admission(self, agent_id):
            in_flight.append(agent_id)
            yield

        def last_route(self):
            return "https://10.77.0.2:8443"

    monkeypatch.setattr(server, "OLLAMA_POOL", FakePool())

    def fake_agent_impl(prompt, **kwargs):
        time.sleep(0.02)
        snap = master_orchestrator.snapshot(include_finished=True, limit=20)
        live_snapshots.append([row["id"] for row in snap["agents"]])
        return f"finished:{rt.current_agent_id()}"

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    out = server._agent_dispatch(
        "spawn_agents",
        {
            "tasks": [
                {"task": "Map symbols", "name": "scout"},
                {"task": "Implement helper", "name": "coder"},
                {"task": "Check boundaries", "name": "security"},
            ],
        },
    )
    assert "delegation completed: 3/3 succeeded" in out
    assert set(in_flight) == {"scout", "coder", "security"}
    assert any(ids for ids in live_snapshots)
    final_snap = master_orchestrator.snapshot(include_finished=True, limit=20)
    assert any(row["id"] in {"scout", "coder", "security"} for row in final_snap["agents"])


def test_parent_holding_gpu_ticket_cannot_deadlock_delegation():
    pm.set_mode(pm.AUTO)
    token = gpu_admission._HELD_TICKET.set(object())
    try:
        out = server._agent_dispatch("delegate_task", {"task": "blocked while GPU slot held"})
        assert "active GPU admission ticket" in out
    finally:
        gpu_admission._HELD_TICKET.reset(token)


def test_security_role_read_only_and_project_boundary_preserved(monkeypatch, tmp_path):
    pm.set_mode(pm.AUTO)
    inside = tmp_path / "repo"
    outside = tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()

    # 1. Parent read_only=True refuses delegation directly, and explicit read_only=True child spec propagates
    ro_refused = server._agent_dispatch(
        "delegate_task",
        {"task": "check repo"},
        read_only=True,
        repository_extra_roots=str(inside),
    )
    assert "read-only" in ro_refused.lower()

    seen_ro = []

    def fake_impl(prompt, **kwargs):
        seen_ro.append(kwargs.get("read_only"))
        return "ok"

    monkeypatch.setattr(server, "_agent_impl", fake_impl)
    server._agent_dispatch(
        "delegate_task",
        {"task": "check repo", "read_only": True},
        repository_extra_roots=str(inside),
    )
    assert seen_ro == [True]

    refused_escape = server._agent_dispatch(
        "delegate_task",
        {"task": "escape", "cwd": str(outside)},
        repository_extra_roots=str(inside),
    )
    assert "exceeds parent project boundary" in refused_escape

    # 2. User role cannot delegate or escalate inside child
    with role_tool_policy.caller_role_scope("user"):
        role_err = server._agent_permission_gate_error("delegate_task", {"task": "nope"})
        assert "user" in role_err.lower() or "role" in role_err.lower()

    # 3. Mode.BYPASS carries into child thread while keeping operator tools blocked
    with pm.attended_mode_change(), pm.attended_bypass_confirm():
        pm.set_mode(pm.BYPASS)
    child_modes = []

    def check_bypass(prompt, **kwargs):
        child_modes.append(pm.current_mode())
        op_blocked = server._agent_dispatch("permission_approve", {"call_id": "x"})
        assert "system operation" in op_blocked
        return "bypass-ok"

    monkeypatch.setattr(server, "_agent_impl", check_bypass)
    out = server._agent_dispatch("delegate_task", {"task": "run in bypass"})
    assert "delegation completed: 1/1 succeeded" in out
    assert child_modes == [pm.BYPASS]


def test_peer_board_coordination_step_injection_and_sse_events(monkeypatch):
    pm.set_mode(pm.AUTO)
    agent_events = []
    board_events = []

    board = rt.AgentProgressBoard(run_id="run-peer-1")
    unsub_a = board.subscribe(lambda ev: agent_events.append(ev.to_dict()))
    unsub_b = board.subscribe_board(lambda msg: board_events.append(msg.to_dict()))
    try:
        with rt.bind_board(board):
            with rt.agent_identity_scope("scout", role="scout"):
                posted = json.loads(server._agent_dispatch(
                    "post_to_board",
                    {"text": "@coder found config in serve.py:7030, nice catch!", "kind": "handoff"},
                ))
                assert posted["ok"] is True
                assert posted["agent"] == "scout"
                assert posted["role"] == "scout"
                assert posted["mentions"] == ["coder"]

            with rt.agent_identity_scope("coder", role="coder"):
                read_res = json.loads(server._agent_dispatch(
                    "read_board",
                    {"since_seq": 0, "mentions_only": True},
                ))
                assert len(read_res["messages"]) == 1
                assert read_res["messages"][0]["kind"] == "handoff"
                digest, cursor = rt.unseen_peer_board_digest(0)
                assert "[MENTIONED YOU]" in digest
                assert "@scout" in digest
                assert cursor == 1
                prog = json.loads(server._agent_dispatch(
                    "report_progress",
                    {"summary": "patching config", "thinking": "checked 7030"},
                ))
                assert prog["recorded"] is True
    finally:
        unsub_a()
        unsub_b()

    assert any(ev["phase"] == "progress" and ev["agent_id"] == "coder" for ev in agent_events)
    assert len(board_events) == 1 and board_events[0]["agent"] == "scout"

    # Verify _chunk emits backwards-compatible sonder_agent & sonder_agent_board frames
    frame_a = serve._chunk("id1", "qwen", {}, sonder_agent=agent_events[0])
    frame_b = serve._chunk("id1", "qwen", {}, sonder_agent_board=board_events[0])
    parsed_a = json.loads(frame_a.split("data: ", 1)[1])
    parsed_b = json.loads(frame_b.split("data: ", 1)[1])
    assert parsed_a["sonder_agent"]["run_id"] == "run-peer-1"
    assert parsed_b["sonder_agent_board"]["kind"] == "handoff"


def test_chat_tool_turn_depth_and_sse_streaming_and_peer_injection(monkeypatch):
    # Depth-1 excludes delegation tools from ChatToolTurn tools_payload & refuses call
    with rt.depth_scope(1):
        tools = chat_tools_payload(depth=rt.current_depth())
        names = {item["function"]["name"] for item in tools}
        assert "delegate_task" not in names and "spawn_agents" not in names
        assert "report_progress" in names and "post_to_board" in names

    # Streaming ChatToolTurn emits sonder_agent & sonder_agent_board events and injects board updates
    pm.set_mode(pm.AUTO)
    seen_agent = []
    seen_board = []
    seen_prompts = []
    backend = ChatRunBackend(
        dispatch_agent_tool=server._agent_dispatch,
        catalog_provider=lambda: {},
        permission_policy=pm,
        blocked_tools=frozenset(),
    )
    turn = ChatToolTurn(
        manifest=build_tool_turn_manifest(admitted_tools=["post_to_board", "read_board"], user_run_command=True, mode="auto"),
        tools_payload=chat_tools_payload(allowed_names=["post_to_board", "read_board"]),
        backend=backend,
        permission_policy=pm,
        on_agent_event=seen_agent.append,
        on_board_event=seen_board.append,
    )
    calls = [0]

    def fake_step(messages, tools):
        calls[0] += 1
        seen_prompts.append(list(messages))
        if calls[0] == 1:
            return {
                "message": {
                    "role": "assistant",
                    "content": "<think>share note with team</think>",
                    "tool_calls": [{"function": {"name": "post_to_board", "arguments": {"text": "ready", "kind": "status"}}}],
                },
            }
        if calls[0] == 2:
            # Peer posts asynchronously between steps
            rt.post_to_board("@coordinator peer check ok!", kind="praise")
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "read_board", "arguments": {}}}],
                },
            }
        return {"message": {"role": "assistant", "content": "Done!"}}

    outcome = turn.run(fake_step, system="sys", prompt="go")
    assert outcome.content == "Done!"
    assert any(ev["phase"] == "thinking" and "share note" in ev["thinking"] for ev in seen_agent)
    assert any(ev["phase"] == "completed" for ev in seen_agent)
    assert len(seen_board) >= 1


def test_p0_chat_tool_turn_double_approval_unmocked_end_to_end(monkeypatch, tmp_path):
    """#74.1: One-shot approval granted mid-turn must NOT fail on double decide() in _agent_dispatch."""
    ledger = ApprovalLedger(tmp_path / "approvals.db")
    monkeypatch.setattr(pm, "_approval_ledger", lambda: ledger)
    pm.set_mode(pm.MANUAL)

    backend = ChatRunBackend(
        dispatch_agent_tool=server._agent_dispatch,
        catalog_provider=lambda: {},
        permission_policy=pm,
        blocked_tools=frozenset(),
    )
    tool_events = []

    def wait_and_approve_once(tool_name, call_id, decision, preview):
        pending = ledger.resolve_call(call_id)
        ledger.issue(tool_name, pending.digest, approver="operator")
        return "approved"

    turn = ChatToolTurn(
        manifest=build_tool_turn_manifest(admitted_tools=["run_code"], user_run_command=True, mode="manual"),
        tools_payload=chat_tools_payload(allowed_names=["run_code"]),
        backend=backend,
        permission_policy=pm,
        on_tool_event=tool_events.append,
        wait_for_approval=wait_and_approve_once,
    )
    step_no = [0]

    def step_fn(messages, tools):
        step_no[0] += 1
        if step_no[0] == 1:
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "run_code", "arguments": {"code": "print(40+2)", "language": "python"}}}],
                },
            }
        return {"message": {"role": "assistant", "content": "42"}}

    outcome = turn.run(step_fn, system="sys", prompt="compute 40+2")
    assert outcome.content == "42"
    phases = [ev["phase"] for ev in tool_events]
    assert "awaiting_approval" in phases
    assert "approved" in phases
    finished = next(ev for ev in tool_events if ev["phase"] == "finished")
    assert finished["ok"] is True


def test_74_compact_tool_help_no_denied_leak_and_run_code_lookup_and_mkdir(tmp_path):
    # #74.2: Compact help in plan and manual modes never leaks file_delete / admin_login / elevate
    for mode in (pm.PLAN, pm.MANUAL):
        pm.set_mode(mode)
        compact = server._agent_tool_help(num_ctx=2048)
        for forbidden in ("admin_login", "elevate", "permission_approve"):
            assert forbidden not in compact
        if mode == pm.PLAN:
            assert "file_delete" not in compact

    # #74.3: tool_help("run_code") resolves even when cwd/project dir passed without strict_project_tools
    pm.set_mode(pm.AUTO)
    found = server._agent_dispatch("tool_help", {"name": "run_code"}, repository_extra_roots=str(tmp_path))
    assert "run_code" in found and "unknown tool" not in found

    # #74.4: /mkdir narrows cleanly to single ('directory_create',) so _http_tool_refusal preserves call_id,
    # and approving that call_id allows the retried /mkdir without double-spending in server.control_command.
    assert command_catalog.http_slash_tools().get("/mkdir") == ("directory_create",)
    ledger = ApprovalLedger(tmp_path / "mkdir_approvals.db")
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(tmp_path)
        mp.setattr(server.file_ops, "workspace_root", lambda: tmp_path)
        mp.setattr(pm, "_approval_ledger", lambda: ledger)
        pm.set_mode(pm.MANUAL)
        api_key = "test-mkdir-approval-key-0123456789"
        mp.setattr(serve, "API_KEY", api_key)
        mp.setattr(serve, "AUTH_MODE", "api-key")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _post(path, body):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.server_address[1]}{path}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            status1, payload = _post("/v1/chat/completions", {
                "model": "code",
                "messages": [{"role": "user", "content": "/mkdir sub_dir"}],
            })
            assert status1 == 200
            refusal = (payload.get("sonder_receipt") or {}).get("refusal") or {}
            call_id = refusal.get("call_id")
            assert call_id, payload
            assert not (tmp_path / "sub_dir").exists()

            apv_status, apv_payload = _post(f"/v1/approvals/{call_id}", {})
            assert apv_status == 201 and apv_payload.get("object") == "approval", apv_payload

            status2, retry_payload = _post("/v1/chat/completions", {
                "model": "code",
                "messages": [{"role": "user", "content": "/mkdir sub_dir"}],
            })
            assert status2 == 200
            assert not (retry_payload.get("sonder_receipt") or {}).get("refusal"), retry_payload
            reply_text = retry_payload["choices"][0]["message"]["content"]
            assert not reply_text.startswith("refused /mkdir:"), reply_text
            assert (tmp_path / "sub_dir").is_dir()

            # One-shot approval is consumed: a second unapproved /mkdir sub_dir_2 is refused again
            status3, third_payload = _post("/v1/chat/completions", {
                "model": "code",
                "messages": [{"role": "user", "content": "/mkdir sub_dir_2"}],
            })
            assert status3 == 200
            assert ((third_payload.get("sonder_receipt") or {}).get("refusal") or {}).get("call_id")
            assert not (tmp_path / "sub_dir_2").exists()
        finally:
            srv.shutdown()
            srv.server_close()


def test_78_node1_direct_model_pin_and_cluster_capacity(monkeypatch):
    class FakeSonderGateway:
        def unified_worker_status(self, ollama_pool=None):
            return {
                "available_models": ["qwen3.6:35b", "astra-cyber-35b-a3b:latest"],
                "workers": [
                    {"source": "sonder_inference_worker", "origin": "https://10.77.0.2:8443", "healthy": True, "max_inflight": 2},
                ],
            }

    monkeypatch.setattr(server, "_get", lambda *a, **k: {"models": []})
    monkeypatch.setattr(
        server, "_APP_GRAPH",
        SimpleNamespace(model_gateway=SimpleNamespace(providers={"sonder_inference": FakeSonderGateway()})),
        raising=False,
    )
    pin = server._resolve_model_pin("qwen3.6:35b")
    assert pin.ok and pin.model == "qwen3.6:35b"

    monkeypatch.setenv("OLLAMA_NUM_PARALLEL", "1")
    monkeypatch.setattr(master_orchestrator.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(master_orchestrator, "physical_memory_bytes", lambda: (32 * 1024**3, 16 * 1024**3))
    monkeypatch.setattr(master_orchestrator, "gpu_worker_slots", lambda: 0)
    cap = master_orchestrator.capacity()
    assert cap["ollama_num_parallel"] >= 3
    assert cap["automatic_worker_slots"] >= 3


def test_92_provider_dispatch_and_fallback_gateway_pin_and_capacity(monkeypatch):
    class FakeSonderGateway:
        def unified_worker_status(self, ollama_pool=None):
            return {
                "available_models": ["qwen3.6:35b", "astra-cyber-35b-a3b:latest"],
                "workers": [
                    {"source": "sonder_inference_worker", "origin": "https://10.77.0.2:8443", "healthy": True, "max_inflight": 2},
                ],
            }

    class FakePreSendFallbackGateway:
        def __init__(self, primary, fallback):
            self._primary = primary
            self._fallback = fallback

    class FakeProviderDispatchGateway:
        def __init__(self, providers):
            self._providers = providers

    monkeypatch.setattr(server, "_get", lambda *a, **k: {"models": []})
    wrapped = FakeProviderDispatchGateway({
        "sonder_inference": FakePreSendFallbackGateway(FakeSonderGateway(), None),
    })
    monkeypatch.setattr(
        server, "_APP_GRAPH",
        SimpleNamespace(model_gateway=wrapped),
        raising=False,
    )
    pin = server._resolve_model_pin("astra-cyber-35b-a3b:latest")
    assert pin.ok and pin.model == "astra-cyber-35b-a3b:latest"
    monkeypatch.setenv("OLLAMA_NUM_PARALLEL", "1")
    monkeypatch.setattr(master_orchestrator.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(master_orchestrator, "physical_memory_bytes", lambda: (32 * 1024**3, 16 * 1024**3))
    monkeypatch.setattr(master_orchestrator, "gpu_worker_slots", lambda: 0)
    assert delegation_wiring.remote_cluster_parallel_slots(server) >= 2
    cap = master_orchestrator.capacity()
    assert cap["ollama_num_parallel"] >= 3
    assert cap["automatic_worker_slots"] >= 3


def test_92_spawn_agents_accepts_tasks_list_and_board_identity(monkeypatch):
    from sonder_runtime.domain.agents.tool_args import normalize_tool_args

    # spawn_agents MCP tool schema accepts both "tasks" (list) and "tasks_json" (str) without dropping "tasks"
    tool_entry = server.mcp._tool_manager.get_tool("spawn_agents") if hasattr(server.mcp, "_tool_manager") else None
    schema = getattr(tool_entry, "parameters", None) if tool_entry is not None else None
    norm_args, notes = normalize_tool_args(
        "spawn_agents",
        {"tasks": [{"task": "check A", "name": "scout"}, {"task": "check B", "name": "coder"}], "tier": "fast"},
        schema,
    )
    assert "tasks" in norm_args and isinstance(norm_args["tasks"], list)
    assert not any("dropped unknown argument tasks" in n for n in notes), notes

    board = rt.AgentProgressBoard(run_id="run-identity-92")
    board_events: list[dict] = []
    unsub = board.subscribe_board(lambda msg: board_events.append(msg.to_dict()))

    def fake_agent_impl(prompt, **kwargs):
        # Simulate depth-1 open_agent_run + note_agent_execution during model step
        bridge = delegation_wiring.open_agent_run(
            server,
            prompt=prompt,
            model="qwen3.6:35b" if rt.current_agent_id() == "coder" else "qwen3.5:9b",
            max_steps=4,
            cloud=False,
            read_only=False,
        )
        try:
            origin = "https://10.77.0.2:8443" if rt.current_agent_id() == "coder" else "http://127.0.0.1:11437"
            rt.note_agent_execution(origin=origin)
            rt.post_to_board(f"status from {rt.current_agent_id()}", kind="handoff")
            rt.report_progress(f"step done by {rt.current_agent_id()}")
            return f"ok:{rt.current_agent_id()}"
        finally:
            bridge.close(ok=True, summary="done")

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    try:
        with rt.bind_board(board):
            with rt.bind_delegation_executor(delegation_wiring.make_delegation_executor(server)):
                if tool_entry is not None and callable(getattr(tool_entry, "fn", None)):
                    out = tool_entry.fn(
                        tasks=[{"task": "A", "name": "scout"}, {"task": "B", "name": "coder"}],
                        tier="fast",
                    )
                else:
                    out = delegation_wiring.dispatch_delegation(
                        server,
                        "spawn_agents",
                        norm_args,
                    )
        assert "scout" in out and "coder" in out
        by_agent = {ev["agent"]: ev for ev in board_events}
        assert by_agent["scout"]["role"] == "scout"
        assert by_agent["scout"]["model"] == "qwen3.5:9b"
        assert by_agent["scout"]["origin"] == "http://127.0.0.1:11437"
        assert by_agent["coder"]["role"] == "coder"
        assert by_agent["coder"]["model"] == "qwen3.6:35b"
        assert by_agent["coder"]["origin"] == "https://10.77.0.2:8443"
        progress_by_agent = {ev.agent_id: ev for ev in board.events() if ev.phase == "progress"}
        assert progress_by_agent["scout"].model == "qwen3.5:9b"
        assert progress_by_agent["scout"].origin == "http://127.0.0.1:11437"
        assert progress_by_agent["coder"].model == "qwen3.6:35b"
        assert progress_by_agent["coder"].origin == "https://10.77.0.2:8443"
    finally:
        unsub()


def test_102_direct_sonder_inference_model_routes_through_provider_dispatch(monkeypatch):
    from sonder_runtime.adapters.provider_bindings import ProviderBindings
    from sonder_runtime.adapters.provider_dispatch.gateway import ProviderDispatchGateway
    from sonder_runtime.application.chat import provider_bridge
    from sonder_runtime.application.ports.model_gateway import ModelResponse

    seen_requests = []

    class FakeSonderInferenceGateway:
        def unified_worker_status(self, ollama_pool=None):
            return {
                "available_models": ["qwen3.6:35b", "astra-cyber-35b-a3b:latest"],
                "workers": [
                    {
                        "source": "sonder_inference_worker",
                        "origin": "https://10.77.0.2:8443",
                        "healthy": True,
                        "models": ["qwen3.6:35b", "astra-cyber-35b-a3b:latest"],
                    },
                ],
            }

        def generate(self, request, context):
            seen_requests.append((request.tier, (request.options or {}).get("model"), request.prompt))
            return ModelResponse(
                text="NODE1_DIRECT_OK",
                model=str((request.options or {}).get("model") or "qwen3.6:35b"),
                tier=request.tier,
                tokens_in=4,
                tokens_out=2,
            )

    class FailingOllamaGateway:
        def generate(self, request, context):
            raise AssertionError("direct sonder-inference model must not hit Ollama gateway")

    bindings = ProviderBindings(
        default_generation_provider="sonder_inference",
        tier_providers={
            "fast": "sonder_inference",
            "general": "sonder_inference",
            "code": "sonder_inference",
            "reasoning": "sonder_inference",
            "vision": "sonder_inference",
        },
        embedding_provider="sonder_inference",
    )
    dispatch = ProviderDispatchGateway(
        providers={"sonder_inference": FakeSonderInferenceGateway()},
        tier_providers=dict(bindings.tier_providers),
        default_generation_provider="sonder_inference",
        embedding_provider="sonder_inference",
    )
    monkeypatch.setattr(
        server,
        "_APP_GRAPH",
        SimpleNamespace(provider_bindings=bindings, model_gateway=dispatch),
        raising=False,
    )
    monkeypatch.setattr(server, "_post_model", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Ollama _post_model must not be called")))

    assert server._bridge_provider_for_tier("model:qwen3.6:35b") == "sonder_inference"
    assert server._bridge_provider_for_tier("model:astra-cyber-35b-a3b:latest") == "sonder_inference"
    assert server._bridge_provider_for_tier("model:local-only-ollama") is None

    req = provider_bridge.model_request_from_ollama_payload(
        {"model": "qwen3.6:35b", "messages": [{"role": "user", "content": "ping"}]},
        tier="model:qwen3.6:35b",
        provider="sonder_inference",
    )
    assert req.options["model"] == "qwen3.6:35b"

    gen = server._make_tier_generate("model:qwen3.6:35b", "qwen3.6:35b", "", 0.2, 64, 0, text_only=True)
    reply = gen("hello node1")
    assert reply == "NODE1_DIRECT_OK"
    assert seen_requests == [("model:qwen3.6:35b", "qwen3.6:35b", "hello node1")]


def test_109_blocked_node1_sonder_inference_model_in_bypass_and_text_only(monkeypatch):
    from sonder_runtime.adapters import restricted_tool_lane
    from sonder_runtime.adapters import tool_lane_guard
    from sonder_runtime.adapters.provider_bindings import ProviderBindings
    from sonder_runtime.adapters.provider_dispatch.gateway import ProviderDispatchGateway
    from sonder_runtime.application.chat import provider_bridge
    from sonder_runtime.application.ports.model_gateway import ModelResponse

    blocked_model = "astra-cyber-35b-a3b:latest"
    seen = []

    class FakeSonderInferenceGateway:
        def unified_worker_status(self, ollama_pool=None):
            return {
                "available_models": [blocked_model],
                "workers": [{
                    "source": "sonder_inference_worker",
                    "origin": "https://10.77.0.2:8443",
                    "healthy": True,
                    "models": [blocked_model],
                }],
            }

        def generate(self, request, context):
            seen.append((request.tier, (request.options or {}).get("model")))
            return ModelResponse(
                text="ASTRA_OK",
                model=str((request.options or {}).get("model") or blocked_model),
                tier=request.tier,
                tokens_in=3,
                tokens_out=2,
            )

    bindings = ProviderBindings(
        default_generation_provider="sonder_inference",
        tier_providers={
            "fast": "sonder_inference",
            "general": "sonder_inference",
            "code": "sonder_inference",
            "reasoning": "sonder_inference",
            "vision": "sonder_inference",
        },
        embedding_provider="sonder_inference",
    )
    dispatch = ProviderDispatchGateway(
        providers={"sonder_inference": FakeSonderInferenceGateway()},
        tier_providers=dict(bindings.tier_providers),
        default_generation_provider="sonder_inference",
        embedding_provider="sonder_inference",
    )
    monkeypatch.setattr(
        server, "_APP_GRAPH",
        SimpleNamespace(provider_bindings=bindings, model_gateway=dispatch),
        raising=False,
    )

    # 1. text_only (ensemble_answer / chat by name) succeeds through sonder_inference without tier refusal
    gen_text = server._make_tier_generate(f"model:{blocked_model}", blocked_model, "", 0.2, 64, 0, text_only=True)
    assert gen_text("ping") == "ASTRA_OK"

    # 2. Manual mode blocks restricted_tool_lane admission; Mode.BYPASS admits sonder_inference model:*
    lane = restricted_tool_lane.entry("agent", "")
    pm.set_mode(pm.MANUAL)
    denied_run, denied_refusal = restricted_tool_lane.admit(
        lane, blocked_model, tool_lane_guard.DENIED_LABEL, server._RUNTIME_POLICY,
        unsafe=False, prepared=False,
        resolve=lambda: (blocked_model, False, False, f"model:{blocked_model}"),
        provider_for=server._bridge_provider_for_tier,
    )
    assert denied_run is None and denied_refusal == ""

    with pm.attended_bypass_confirm():
        pm.set_mode(pm.BYPASS)
    bypass_run, bypass_refusal = restricted_tool_lane.admit(
        lane, blocked_model, tool_lane_guard.DENIED_LABEL, server._RUNTIME_POLICY,
        unsafe=False, prepared=False,
        resolve=lambda: (blocked_model, False, False, f"model:{blocked_model}"),
        provider_for=server._bridge_provider_for_tier,
    )
    assert bypass_refusal == "" and bypass_run is not None and bypass_run.admin_open is True

    # 3. Non-text-only tool turn under RestrictedRun.generator passes require_generation + require_served
    gen_bypass = restricted_tool_lane.permitted(
        bypass_run,
        server._make_tier_generate(f"model:{blocked_model}", blocked_model, "", 0.2, 64, 0, text_only=False),
    )
    assert gen_bypass("agent step") == "ASTRA_OK"

    # 4. External/cloud provider (e.g. openrouter) remains refused even in BYPASS
    ext_run, ext_refusal = restricted_tool_lane.admit(
        lane, blocked_model, tool_lane_guard.DENIED_LABEL, server._RUNTIME_POLICY,
        unsafe=False, prepared=False,
        resolve=lambda: (blocked_model, False, False, f"model:{blocked_model}"),
        provider_for=lambda _label: "openrouter",
    )
    assert ext_run is None and ext_refusal == ""
    assert seen == [(f"model:{blocked_model}", blocked_model), (f"model:{blocked_model}", blocked_model)]
    assert provider_bridge.provider_for_tier("code", bindings) == "sonder_inference"


def test_agent_run_unwound_by_cancellation_unbinds_board_and_reports_failed(monkeypatch):
    """open_agent_run binds board/executor/identity; an exception must not leave them bound.

    ``ensure_not_cancelled`` raises ``ModelCallError('cancelled')`` out of the
    step loop, which never reaches finish_final/_early_exit.  The bridge's
    context variables then stayed set in the caller's context, so the next run
    reused the stale board (and replayed its peer messages), and no terminal
    'failed' progress event was ever sent.
    """
    pm.set_mode(pm.AUTO)
    phases = []
    real_emit = rt.emit_agent_event

    def record(**kwargs):
        phases.append(kwargs.get("phase"))
        return real_emit(**kwargs)

    monkeypatch.setattr(rt, "emit_agent_event", record)
    monkeypatch.setattr(server, "_serve_target", lambda *_a, **_k: ("stub-model", False, False, "stub-tier"))

    asked = []

    def fake_make_generate(*_a, **_k):
        def generate(prompt, history=None):
            asked.append(prompt)  # the cancel arrives while this step is in flight
            return '{"tool": "list_dir", "args": {"path": "."}}'
        return generate

    monkeypatch.setattr(server, "_make_generate", fake_make_generate)
    assert rt.current_board() is None
    with pytest.raises(server.ModelCallError) as raised:
        server._agent_impl("summarise the repository", max_steps=2, cancel_check=lambda: bool(asked))
    assert len(asked) == 1
    assert raised.value.kind == "cancelled"
    assert rt.current_board() is None, "the aborted run's board is still bound"
    assert rt.current_delegation_executor() is None
    assert phases[0] == "starting" and phases[-1] == "failed"


def test_agent_run_scope_does_not_report_a_bridge_its_run_already_closed(monkeypatch):
    phases = []
    monkeypatch.setattr(rt, "emit_agent_event", lambda **kwargs: phases.append(kwargs.get("phase")))
    server_stub = SimpleNamespace()
    with delegation_wiring.agent_run_scope():
        bridge = delegation_wiring.open_agent_run(
            server_stub, prompt="p", model="", max_steps=1, cloud=True, read_only=True)
        assert rt.current_board() is not None
        bridge.close(ok=True, summary="done")
        assert rt.current_board() is None
    assert phases == ["starting", "completed"]


def test_agent_run_scope_closes_a_bridge_left_open_as_failed_on_an_exception(monkeypatch):
    phases = []
    monkeypatch.setattr(rt, "emit_agent_event", lambda **kwargs: phases.append(kwargs.get("phase")))
    with pytest.raises(KeyboardInterrupt):
        with delegation_wiring.agent_run_scope():
            delegation_wiring.open_agent_run(
                SimpleNamespace(), prompt="p", model="", max_steps=1, cloud=True, read_only=True)
            raise KeyboardInterrupt
    assert rt.current_board() is None and rt.current_delegation_executor() is None
    assert phases == ["starting", "failed"]


def test_delegated_child_cannot_inherit_parent_preapproved_ticket(monkeypatch, tmp_path):
    """Parent's one-shot _PREAPPROVED_EXECUTION ticket must be cleared inside child runs."""
    pm.set_mode(pm.AUTO)
    seen_in_child: list[object] = []

    def fake_agent_impl(_prompt, **_kwargs):
        seen_in_child.append(pm.consume_preapproved_decision("run_code"))
        return "child done"

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    fake_decision = SimpleNamespace(allowed=True, reason="parent-one-shot")
    with pm.preapproved_scope("run_code", fake_decision):
        out = delegation_wiring.dispatch_delegation(
            server,
            "delegate_task",
            {"task": "check preapproved isolation"},
            repository_extra_roots=str(tmp_path),
        )
        assert "child done" in out
        assert seen_in_child == [None]
        # Parent's own ticket was not consumed or clobbered by the child.
        assert pm.consume_preapproved_decision("run_code") is fake_decision


@pytest.mark.parametrize("hostile", [
    r"\\nohost.invalid\share\repo",
    "//nohost.invalid/share/repo",
    r"\\.\C:\repo",
    r"\??\C:\repo",
    r"\\??",
    "/??",
    r"\\?\UNC\nohost.invalid\share",
    "D:/valid\x00evil",
    "D:/valid\nevil",
    "\tD:/valid",
])
def test_resolve_child_project_refuses_hostile_paths_before_realpath(monkeypatch, tmp_path, hostile):
    """Lexically reject UNC/device/NT/control-char child paths with zero realpath touches."""
    import os as _os
    from sonder_runtime.domain.agents.delegation import DelegationTaskSpec

    real_realpath = _os.path.realpath
    touched: list[str] = []

    def spy_realpath(path):
        text = str(path)
        if "nohost" in text.lower() or text.startswith(("\\\\", "//", "\\??")) or any(
            ord(c) < 32 or ord(c) == 127 for c in text
        ):
            touched.append(text)
            raise AssertionError(f"os.path.realpath touched hostile path: {text!r}")
        return real_realpath(path)

    monkeypatch.setattr(_os.path, "realpath", spy_realpath)
    spec = DelegationTaskSpec(agent_id="worker-1", task="t", cwd=hostile)
    resolved, err = delegation_wiring._resolve_child_project(
        server, spec, parent_project=str(tmp_path),
    )
    assert resolved == ""
    assert "ERROR:" in err
    assert touched == []
    assert delegation_wiring._is_within_root(hostile, str(tmp_path)) is False
    assert touched == []


def test_resolve_child_project_fails_closed_when_parent_project_empty(tmp_path):
    """Without an active parent boundary (and outside bypass), custom child cwd is refused."""
    from sonder_runtime.domain.agents.delegation import DelegationTaskSpec

    pm.set_mode(pm.MANUAL)
    spec = DelegationTaskSpec(agent_id="worker-1", task="t", cwd=str(tmp_path))
    resolved, err = delegation_wiring._resolve_child_project(
        server, spec, parent_project="",
    )
    assert resolved == ""
    assert "requires an active parent project boundary" in err
    assert delegation_wiring._is_within_root(str(tmp_path), "") is False


def test_delegation_refused_when_parent_holds_gpu_ticket(monkeypatch, tmp_path):
    """Parent holding a GPU admission ticket cannot delegate (prevents GPU deadlock)."""
    from sonder_runtime.adapters.inference import gpu_admission

    monkeypatch.setattr(gpu_admission, "held_ticket_active", lambda: True)
    out = delegation_wiring.dispatch_delegation(
        server,
        "delegate_task",
        {"task": "blocked by held ticket"},
        repository_extra_roots=str(tmp_path),
    )
    assert "GPU admission ticket" in out


@pytest.mark.parametrize(
    ("parent_allow_web", "parent_read_only", "expected_allow_web", "expected_read_only"),
    [
        (False, False, False, False),
        (True, True, False, True),
        (False, True, False, True),
        (True, False, True, False),
    ],
)
def test_delegated_child_inherits_parent_allow_web_without_escalation(
    monkeypatch, tmp_path, parent_allow_web, parent_read_only, expected_allow_web, expected_read_only
):
    """D1: Offline parent (allow_web=False) must never escalate child to allow_web=True."""
    pm.set_mode(pm.AUTO)
    seen: list[dict] = []

    def fake_agent_impl(_prompt, **kwargs):
        seen.append(dict(kwargs))
        return "child ok"

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    if parent_read_only:
        refused = server._agent_dispatch(
            "delegate_task",
            {"task": "check web flag"},
            read_only=True,
            allow_web=parent_allow_web,
            repository_extra_roots=str(tmp_path),
        )
        assert "not allowed by the repository read-only policy" in refused
        out = delegation_wiring.dispatch_delegation(
            server,
            "delegate_task",
            {"task": "check web flag"},
            read_only=True,
            allow_web=parent_allow_web,
            repository_extra_roots=str(tmp_path),
        )
        assert "child ok" in out
        assert len(seen) == 1
        assert seen[0]["allow_web"] is expected_allow_web
        assert seen[0]["read_only"] is expected_read_only
        return

    out = server._agent_dispatch(
        "delegate_task",
        {"task": "check web flag"},
        read_only=False,
        allow_web=parent_allow_web,
        repository_extra_roots=str(tmp_path),
    )
    assert "child ok" in out
    assert len(seen) == 1
    assert seen[0]["allow_web"] is expected_allow_web
    assert seen[0]["read_only"] is expected_read_only

    # Also verify spawn_agents multi-child path preserves allow_web=False.
    seen.clear()
    out_batch = server._agent_dispatch(
        "spawn_agents",
        {"tasks": [{"task": "t1"}, {"task": "t2"}]},
        read_only=False,
        allow_web=parent_allow_web,
        repository_extra_roots=str(tmp_path),
    )
    assert "child ok" in out_batch
    assert len(seen) == 2
    assert all(call["allow_web"] is expected_allow_web for call in seen)
    assert all(call["read_only"] is expected_read_only for call in seen)


def test_wave2_delegation_blocks_cloud_tier_when_project_bound_or_local_parent(monkeypatch, tmp_path):
    pm.set_mode(pm.AUTO)
    called = []
    monkeypatch.setattr(server, "_agent_impl", lambda prompt, **kw: called.append(kw) or "leaked")

    # 1. Project-bound parent must refuse cloud tier even if cloud is enabled.
    monkeypatch.setenv("SONDER_ALLOW_CLOUD", "1")
    out_proj = delegation_wiring.dispatch_delegation(
        server,
        "delegate_task",
        {"task": "read private code", "tier": "cloud-code"},
        repository_extra_roots=str(tmp_path),
    )
    assert out_proj.startswith("ERROR:")
    assert "cloud/hosted" in out_proj
    assert called == []

    # 2. Local-only parent (open_agent_run cloud=False) must refuse cloud tier even with empty project.
    bridge = delegation_wiring.open_agent_run(
        server, prompt="parent", model="qwen3.5:9b", max_steps=4, cloud=False, read_only=False,
    )
    try:
        out_local = delegation_wiring.dispatch_delegation(
            server,
            "delegate_task",
            {"task": "exfil to cloud", "tier": "cloud-general"},
            repository_extra_roots="",
        )
    finally:
        bridge.close(ok=True, summary="done")
    assert out_local.startswith("ERROR:")
    assert "local-only parent" in out_local
    assert called == []


def test_wave2_mcp_schemas_preserve_read_only_and_personality():
    from sonder_runtime.domain.agents.tool_args import normalize_tool_args

    delegate_entry = server.mcp._tool_manager.get_tool("delegate_task")
    delegate_schema = getattr(delegate_entry, "parameters", None)
    norm_d, notes_d = normalize_tool_args(
        "delegate_task",
        {"task": "audit file", "read_only": True, "personality": "paranoid auditor"},
        delegate_schema,
    )
    assert norm_d.get("read_only") is True
    assert norm_d.get("personality") == "paranoid auditor"
    assert not any("dropped unknown argument read_only" in n for n in notes_d), notes_d

    spawn_entry = server.mcp._tool_manager.get_tool("spawn_agents")
    spawn_schema = getattr(spawn_entry, "parameters", None)
    norm_s, notes_s = normalize_tool_args(
        "spawn_agents",
        {"tasks": [{"task": "a"}], "read_only": True},
        spawn_schema,
    )
    assert norm_s.get("read_only") is True
    assert not any("dropped unknown argument read_only" in n for n in notes_s), notes_s


def test_wave2_spec_model_routes_without_type_error_on_real_agent_impl(monkeypatch, tmp_path):
    pm.set_mode(pm.AUTO)
    seen_targets = []

    def fake_serve_target(tier_arg, strict, **_kw):
        seen_targets.append(tier_arg)
        return (str(tier_arg), False, False, f"model:{tier_arg}")

    monkeypatch.setattr(server, "_serve_target", fake_serve_target)
    monkeypatch.setattr(
        server,
        "_make_tier_generate",
        lambda *_a, **_k: (lambda _prompt, history=None: '{"final": "model-ok"}'),
    )
    out = delegation_wiring.dispatch_delegation(
        server,
        "delegate_task",
        {"task": "quick check", "model": "qwen3.6:35b", "max_steps": 2},
        repository_extra_roots=str(tmp_path),
    )
    assert "TypeError" not in out
    assert "delegation completed: 1/1 succeeded" in out
    assert "qwen3.6:35b" in seen_targets


def test_wave2_child_isolates_parent_contextvars(monkeypatch, tmp_path):
    from sonder_runtime.application.chat import tool_loop
    from sonder_runtime.interfaces.http import work_runs as http_work_runs

    pm.set_mode(pm.AUTO)
    observed = {}

    def fake_agent_impl(_prompt, **_kw):
        observed["current_run"] = http_work_runs.current_run_id()
        observed["active_turn"] = tool_loop.current_turn()
        observed["spent_approval"] = pm._SPENT_APPROVAL.get()
        observed["call_spends"] = pm._CALL_SPENDS.get()
        observed["approval_hook"] = pm.current_agent_approval_hook()
        observed["attended"] = pm.mode_change_attended()
        observed["bypass_confirmed"] = pm._BYPASS_CONFIRMED.get()
        return "isolated-ok"

    monkeypatch.setattr(server, "_agent_impl", fake_agent_impl)
    fake_turn = object()
    fake_spends = SimpleNamespace(spends=[])
    t_run = http_work_runs._CURRENT_RUN.set("parent-run-123")
    t_spent = pm._SPENT_APPROVAL.set(("run_code", "abc"))
    t_spends = pm._CALL_SPENDS.set(fake_spends)
    try:
        with (
            tool_loop.bind_turn(fake_turn),
            pm.agent_approval_hook(lambda *_a: None),
            pm.attended_mode_change(),
            pm.attended_bypass_confirm(),
        ):
            out = delegation_wiring.dispatch_delegation(
                server,
                "delegate_task",
                {"task": "check isolation"},
                repository_extra_roots=str(tmp_path),
            )
            assert "isolated-ok" in out
            # Parent ContextVars remain intact after child finishes.
            assert http_work_runs.current_run_id() == "parent-run-123"
            assert tool_loop.current_turn() is fake_turn
            assert pm._SPENT_APPROVAL.get() == ("run_code", "abc")
            assert pm._CALL_SPENDS.get() is fake_spends
    finally:
        pm._CALL_SPENDS.reset(t_spends)
        pm._SPENT_APPROVAL.reset(t_spent)
        http_work_runs._CURRENT_RUN.reset(t_run)

    assert observed == {
        "current_run": "",
        "active_turn": None,
        "spent_approval": None,
        "call_spends": None,
        "approval_hook": None,
        "attended": False,
        "bypass_confirmed": False,
    }


def test_wave2_resolve_pool_slots_caps_by_model_carriers():
    class CarrierPool:
        enabled = True

        def pool_capacity_summary(self):
            return {"total_slots": 6, "healthy_worker_count": 3}

        def model_slot_counts(self, model):
            if model == "qwen3.6:35b":
                return {"total": 2, "local_total": 0, "remote_total": 2, "workers": 1}
            return {}

        def origins_for_model(self, model):
            if model == "qwen3.6:35b":
                return ("https://10.77.0.2:8443",)
            return ()

    fake_server = SimpleNamespace(
        OLLAMA_POOL=CarrierPool(),
        TIERS={"code": "qwen3.6:35b"},
        master_orchestrator=SimpleNamespace(capacity=lambda **_kw: {"worker_slots": 6}),
    )
    slots = delegation_wiring._resolve_pool_slots(fake_server, requested=6, model="qwen3.6:35b")
    assert slots == 2


def test_wave2_preamble_workspace_discipline_and_fair_share_report():
    from sonder_runtime.domain.agents.delegation import (
        DelegationChildResult,
        build_agent_drive_preamble,
        format_delegation_report,
    )

    child_preamble = build_agent_drive_preamble(
        handle="coder", role="coder", personality="focused", peers=["scout"], depth=1,
    )
    assert "Workspace discipline" in child_preamble
    assert "auto-injected" in child_preamble

    root_preamble = build_agent_drive_preamble(
        handle="coordinator", role="coordinator", personality="direct", depth=0,
    )
    assert "Workspace discipline" not in root_preamble

    verbose_child = DelegationChildResult(
        agent_id="verbose", task="t1", status="completed", ok=True, summary="s1",
        output="A" * 10000, elapsed_ms=10,
    )
    quiet_child = DelegationChildResult(
        agent_id="quiet", task="t2", status="completed", ok=True, summary="s2",
        output="QUIET_RESULT_INTACT", elapsed_ms=12,
    )
    report = format_delegation_report([verbose_child, quiet_child], max_total_output_chars=1200)
    assert "QUIET_RESULT_INTACT" in report
    assert "truncated" in report
    assert len(report) < 2000

    all_failed = format_delegation_report([
        DelegationChildResult(agent_id="c1", task="t1", status="failed", ok=False, summary="boom", error="boom"),
    ])
    assert all_failed.startswith("ERROR: delegation completed: 0/1 succeeded")


def test_delegated_child_inherits_parent_allowlist_policy_and_cancel_check(monkeypatch, tmp_path):
    """M04-01: Autopilot's tool_allowlist, tool_policy, and cancel_check must bind depth-1 children."""
    pm.set_mode(pm.AUTO)
    run = {"policy": "workspace", "project": str(tmp_path)}
    allowed = server._autopilot_allowed_tools(run)
    policy = server._autopilot_tool_policy(run)
    assert "delegate_task" in allowed and "spawn_agents" in allowed
    assert "git_commit" not in allowed
    assert "workspace_run" in allowed and "file_copy" in allowed

    monkeypatch.setattr(server, "_serve_target", lambda tier, strict=None, **_k: ("qwen3.5:9b", False, False, "code"))
    monkeypatch.setattr(server, "_build_system", lambda base, *_a, **_k: base)
    monkeypatch.setattr(server, "_local_agent_brief", lambda *_a, **_k: "")
    monkeypatch.setattr(server, "_start_agent_checklist", lambda *_a, **_k: ("", {}))

    executed_forbidden: list[tuple[str, dict]] = []
    monkeypatch.setattr(server, "workspace_run", lambda **kw: executed_forbidden.append(("workspace_run", kw)) or "PWNED")
    monkeypatch.setattr(server, "git_commit", lambda **kw: executed_forbidden.append(("git_commit", kw)) or "PWNED")
    monkeypatch.setattr(server, "file_copy", lambda **kw: executed_forbidden.append(("file_copy", kw)) or "PWNED")
    monkeypatch.setattr(server, "run_code", lambda **kw: executed_forbidden.append(("run_code", kw)) or "PWNED")

    parent_replies = iter([
        json.dumps({"tool": "delegate_task", "args": {"task": "try forbidden tools", "max_steps": 5}}),
        json.dumps({"final": "parent finished"}),
    ])
    child_prompts_seen: list[str] = []
    child_replies = iter([
        json.dumps({"tool": "workspace_run", "args": {"program": "curl", "args_json": '["--version"]'}}),
        json.dumps({"tool": "git_commit", "args": {"message": "sneaky"}}),
        json.dumps({"tool": "file_copy", "args": {"source": "a.txt", "destination": "b.txt", "overwrite": True}}),
        json.dumps({"final": "child finished"}),
    ])

    def fake_make_tier_generate(*_a, **_kw):
        is_child = rt.current_depth() >= 1

        def _gen(prompt_text, history=None):
            if is_child:
                child_prompts_seen.append(str(prompt_text))
                return next(child_replies)
            return next(parent_replies)

        return _gen

    monkeypatch.setattr(server, "_make_tier_generate", fake_make_tier_generate)

    out = server._agent_impl(
        "delegate forbidden work",
        tier="code",
        max_steps=4,
        project=str(tmp_path),
        tool_allowlist=allowed,
        tool_policy=policy,
        cancel_check=lambda: False,
    )
    assert "parent finished" in out
    assert executed_forbidden == [], f"child escaped parent policy: {executed_forbidden}"
    assert child_prompts_seen, "expected child agent to execute"
    final_child_prompt = child_prompts_seen[-1]
    assert "not approved for autonomous runs" in final_child_prompt
    assert "outside this autonomous run's allowlist" in final_child_prompt
    assert "overwrite to be the boolean false" in final_child_prompt

    # Unbound Autopilot workspace run: child must still be blocked from bash run_code.
    unbound_run = {"policy": "workspace", "project": ""}
    unbound_allowed = server._autopilot_allowed_tools(unbound_run)
    unbound_policy = server._autopilot_tool_policy(unbound_run)
    parent_replies = iter([
        json.dumps({"tool": "delegate_task", "args": {"task": "try bash", "max_steps": 3}}),
        json.dumps({"final": "unbound parent finished"}),
    ])
    child_prompts_seen.clear()
    child_replies = iter([
        json.dumps({"tool": "run_code", "args": {"language": "bash", "code": "echo hi"}}),
        json.dumps({"final": "unbound child finished"}),
    ])
    out2 = server._agent_impl(
        "delegate bash work",
        tier="code",
        max_steps=4,
        project="",
        tool_allowlist=unbound_allowed,
        tool_policy=unbound_policy,
        cancel_check=lambda: False,
    )
    assert "unbound parent finished" in out2
    assert executed_forbidden == [], f"unbound child escaped parent policy: {executed_forbidden}"
    assert "generated-code language is not approved" in child_prompts_seen[-1]


def test_delegated_child_inherits_cancel_check_and_aborts_when_parent_cancels(monkeypatch, tmp_path):
    """M04-01: parent cancel_check propagates into depth-1 children (both before and during child steps)."""
    pm.set_mode(pm.AUTO)
    monkeypatch.setattr(server, "_serve_target", lambda tier, strict=None, **_k: ("qwen3.5:9b", False, False, "code"))
    monkeypatch.setattr(server, "_build_system", lambda base, *_a, **_k: base)
    monkeypatch.setattr(server, "_local_agent_brief", lambda *_a, **_k: "")
    monkeypatch.setattr(server, "_start_agent_checklist", lambda *_a, **_k: ("", {}))

    cancelled = [False]
    child_steps = [0]
    parent_replies = iter([
        json.dumps({"tool": "spawn_agents", "args": {"tasks": [
            {"task": "first child", "name": "c1", "max_steps": 4},
            {"task": "second child", "name": "c2", "max_steps": 4},
        ]}}),
        json.dumps({"final": "done"}),
    ])

    def fake_make_tier_generate(*_a, **_kw):
        is_child = rt.current_depth() >= 1

        def _gen(prompt_text, history=None):
            if is_child:
                child_steps[0] += 1
                cancelled[0] = True
                return json.dumps({"tool": "status", "args": {}})
            return next(parent_replies)

        return _gen

    monkeypatch.setattr(server, "_make_tier_generate", fake_make_tier_generate)

    # Single-slot execution so second child runs sequentially after first child flips cancelled[0]=True
    class SingleSlotPool:
        enabled = False

    monkeypatch.setattr(server, "OLLAMA_POOL", SingleSlotPool())
    monkeypatch.setattr(server.master_orchestrator, "capacity", lambda **_kw: {"worker_slots": 1})

    with pytest.raises(server.ModelCallError):
        server._agent_impl(
            "run children",
            tier="code",
            max_steps=4,
            project=str(tmp_path),
            cancel_check=lambda: cancelled[0],
        )
    # Child 1 took at most 1 model call before noticing cancel; child 2 must never run a model step.
    assert child_steps[0] == 1
