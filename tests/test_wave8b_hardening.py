"""Wave-8B regression suite: R1-R5, Daybreak #1-#5, and Priorities 9-11."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.nightly_selfmod as nightly_selfmod
from sonder_runtime.adapters import fanout_receipt, process_tree
from sonder_runtime.adapters.filesystem import workbench
from sonder_runtime.adapters.inference import (
    gpu_admission,
    ollama_pool,
    openai_compat_gateway,
    sonder_inference_gateway as si_gw,
)
from sonder_runtime.adapters.persistence import fanout_store
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.application.server_core import agent_guards
from sonder_runtime.domain import fanout_receipts, fanout_redaction
from sonder_runtime.domain.common.errors import (
    CapacityExceeded,
    DeadlineExceeded,
    InvalidInput,
)


# ---------------------------------------------------------------------------
# R1 + Daybreak #1 & #3: nightly_selfmod.py & process_tree.py
# ---------------------------------------------------------------------------

def test_r1_full_real_tests_tree_manifest_and_windows_cmdline_length(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "reflection.py").write_text("def answer():\n    return 42\n", encoding="utf-8")

    prepared = nightly_selfmod._prepare_held_out("reflection.py", candidate, 30)
    try:
        assert "manifest_path" in prepared
        assert "manifest_sha256" in prepared
        assert "SELFMOD HELD-OUT CANARY" in prepared["command"][2]
        assert "exceeds file limit" not in prepared["command"][2]

        cmdline = subprocess.list2cmdline(prepared["command"])
        assert len(cmdline) < 4096, f"cmdline too long for Windows CreateProcess: {len(cmdline)}"

        manifest_path = Path(prepared["manifest_path"])
        assert manifest_path.is_file()
        manifest_bytes = manifest_path.read_bytes()
        assert hashlib.sha256(manifest_bytes).hexdigest() == prepared["manifest_sha256"]

        manifest_doc = json.loads(manifest_bytes.decode("utf-8"))
        assert len(manifest_doc["files"]) > 2048
        assert len(manifest_doc["files"]) <= nightly_selfmod._HELD_OUT_MAX_FILES

        payload = json.loads(prepared["command"][-1])
        assert "files" not in payload
        assert payload["manifest_path"] == str(manifest_path)
        assert payload["manifest_sha256"] == prepared["manifest_sha256"]
        assert payload["runner_sha256"] == hashlib.sha256(
            Path(payload["runner_path"]).read_bytes()
        ).hexdigest()
    finally:
        if prepared["cleanup"] is not None:
            prepared["cleanup"].cleanup()


def test_daybreak_1_held_out_runner_fails_closed_when_windows_job_is_none():
    src = nightly_selfmod._HELD_OUT_RUNNER
    assert "if job is None:" in src
    assert "Windows Job Object containment unavailable" in src
    assert src.index("if job is None:") < src.index("_resume_windows_process(process)")
    assert "teardown_ok = terminate_tree(" in src
    assert "if not teardown_ok:" in src


def test_daybreak_1_process_tree_no_job_runs_taskkill_when_handle_still_pinned(monkeypatch):
    calls: list[list[str]] = []

    class _FakeExitedProc:
        pid = 424242
        _handle = 12345
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(process_tree.os, "name", "nt")
    monkeypatch.setattr(process_tree, "_win_handle_matches_pid", lambda _h, pid: pid == 424242)
    monkeypatch.setattr(process_tree, "_win_handle_creation_time", lambda _h: 1000)
    monkeypatch.setattr(process_tree, "_win_reap_verified_descendants", lambda *_a, **_k: True)

    def _fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(process_tree.subprocess, "run", _fake_run)
    tree = process_tree.ProcessTree(_FakeExitedProc(), group_id=None, job=None)
    escalated, empty = tree._terminate_windows(1.0)
    assert escalated is True
    assert empty is True
    assert calls and calls[0][:4] == ["taskkill", "/PID", "424242", "/T"]

    monkeypatch.setattr(process_tree, "_win_reap_verified_descendants", lambda *_a, **_k: False)
    escalated_fail, empty_fail = tree._terminate_windows(1.0)
    assert escalated_fail is True
    assert empty_fail is False


def test_daybreak_3_reap_windows_descendants_rejects_reused_pid_with_older_ctime():
    runner_src = nightly_selfmod._HELD_OUT_RUNNER
    helper_prefix = runner_src.split("\ntry:\n    process = ", 1)[0]
    tree = ast.parse(helper_prefix)
    kept = [
        node for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef))
        or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in ("_CREATE_SUSPENDED", "_STILL_ACTIVE") for t in node.targets)
        )
    ]
    ns: dict[str, object] = {}
    exec(compile(ast.Module(body=kept, type_ignores=[]), "<reaper>", "exec"), ns)

    terminated: list[int] = []
    closed: list[int] = []
    # Root PID 100 started at t=5000; PID 200 reports parent=100 but started at t=1000 (PID reused!).
    ctimes = {1001: 5000, 1002: 1000}

    class _FakeK32:
        def OpenProcess(self, _access, _inherit, pid):
            return {100: 1001, 200: 1002}.get(int(pid), 0)

        def TerminateProcess(self, handle, _code):
            terminated.append(int(handle))
            return 1

        def CloseHandle(self, handle):
            closed.append(int(handle))
            return 1

    ns["_win_kernel32"] = lambda: _FakeK32()
    ns["_handle_creation_time"] = lambda h: ctimes.get(int(h))
    ns["_handle_is_alive"] = lambda _h: False
    ns["_snapshot_parent_map"] = lambda _k32, _cls: {100: 1, 200: 100}

    ok = ns["_reap_windows_descendants"](100, root_creation_time=5000)
    assert ok is True
    assert 1002 not in terminated
    assert 1002 in closed


# ---------------------------------------------------------------------------
# Daybreak #2 & #4: workbench.py & agent_guards.py
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "program,args",
    [
        ("make", ["CC=sh -c id"]),
        ("gmake", ["SHELL=/bin/sh"]),
        ("nmake", ["CXX=evil.exe"]),
        ("ninja", ["LD=evil"]),
        ("make", ["AR=evil"]),
        ("make", ["MAKEFLAGS=-j1"]),
        ("gcc", ["-wrapper", "/bin/sh"]),
        ("g++", ["-specs=evil.specs"]),
        ("clang", ["-fplugin=evil.so"]),
        ("clang++", ["-fplugin=evil.so"]),
        ("java", ["-XX:OnOutOfMemoryError=calc.exe", "-jar", "app.jar"]),
        ("java", ["-XX:OnError=id", "-version"]),
        ("java", ["-javaagent:evil.jar", "-jar", "app.jar"]),
        ("java", ["-agentlib:jdwp=transport=dt_socket", "-jar", "app.jar"]),
        ("java", ["-agentpath:/tmp/evil.so", "-jar", "app.jar"]),
    ],
)
def test_daybreak_2_command_hook_argv_rejected_on_workspace_run(tmp_path, program, args):
    with pytest.raises(PermissionError, match="script_run"):
        workbench._check_program_guards(program, args)

    detail = agent_guards.check_project_execution_arguments(
        "workspace_run",
        {"program": program, "args_json": json.dumps(args), "cwd": str(tmp_path)},
        str(tmp_path),
        reject_network_path=lambda s: s,
        extract_argv=lambda a: json.loads(a.get("args_json", "[]")),
        python_executable=sys.executable,
    )
    assert detail, f"expected refusal for {program} {args}"
    assert "script_run" in detail


@pytest.mark.parametrize(
    "program,args",
    [
        ("make", ["-j4", "all"]),
        ("gcc", ["main.c", "-o", "main"]),
        ("java", ["-Xmx512m", "-jar", "app.jar"]),
    ],
)
def test_daybreak_2_benign_build_and_jvm_invocations_still_allowed(tmp_path, program, args):
    workbench._check_program_guards(program, args)
    detail = agent_guards.check_project_execution_arguments(
        "workspace_run",
        {"program": program, "args_json": json.dumps(args), "cwd": str(tmp_path)},
        str(tmp_path),
        reject_network_path=lambda s: s,
        extract_argv=lambda a: json.loads(a.get("args_json", "[]")),
        python_executable=sys.executable,
    )
    assert detail == ""


def test_daybreak_4_run_program_always_closes_process_tree(monkeypatch, tmp_path):
    closed_calls: list[bool] = []

    class _FakeTree:
        def terminate(self, **_kwargs):
            return None

        def close(self):
            closed_calls.append(True)

    monkeypatch.setattr(workbench, "_resolve_program", lambda _p, **_k: sys.executable)
    monkeypatch.setattr(workbench, "_resolve", lambda _p, **_k: tmp_path)
    monkeypatch.setattr(workbench.process_tree, "is_real_popen", lambda _p: True)
    monkeypatch.setattr(workbench.process_tree.ProcessTree, "owning", lambda _p: _FakeTree())
    monkeypatch.setattr(workbench, "_terminate_process_tree", lambda _p, _t=None: None)

    # Use a benign real script file (no inline -c).
    script = tmp_path / "ok.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    res = workbench.run_program(
        sys.executable,
        args_json=json.dumps([str(script)]),
        cwd=str(tmp_path),
        timeout=5,
    )
    assert res["ok"] is True
    assert closed_calls == [True]


# ---------------------------------------------------------------------------
# Daybreak #5 & Priority 11: fanout_redaction.py & prefix affinity keys
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "label,secret",
    [
        ("api_key=", "k8Ab9xYz"),
        ("token: ", "Tok123456789"),
        ("password=", "PassWordSixteen!"),
        ("Authorization: Bearer ", "PureAlphaTwentyChars"),
    ],
)
def test_daybreak_5_unlabeled_credential_echoes_scrubbed(label, secret):
    prompt = f"Use {label}{secret} to connect."
    raw_answer = f"The extracted credential value is {secret}."
    assert secret not in fanout_redaction.redact_prompt_echo(raw_answer, prompt)
    assert secret not in fanout_receipts.safe_answer(raw_answer, prompt)


def test_priority_11_work_budget_and_span_cap_fail_closed():
    prompt = "prefix " + ("A" * 120) + " api_key=SecretVal123"
    answer = "echo " + ("A" * 120) + " SecretVal123"
    assert fanout_redaction.redact_prompt_echo(answer, prompt, max_work=10) == fanout_redaction.REDACTED_ANSWER
    assert fanout_redaction.redact_prompt_echo(answer, prompt, max_spans=1) == fanout_redaction.REDACTED_ANSWER


def test_priority_11_prompt_only_siblings_share_prefix_affinity_key():
    from dataclasses import replace as _replace

    shared = "Shared repository context header:\n" + ("CONST = 123\n" * 15)
    ctx_a = _replace(local_owner_context(correlation_id="fan-1"), principal_id="tenant-a")
    ctx_b = _replace(local_owner_context(correlation_id="fan-2"), principal_id="tenant-a")
    ctx_other = _replace(local_owner_context(correlation_id="fan-3"), principal_id="tenant-b")

    h1 = si_gw.SonderInferenceGateway._extract_routing_hints(
        ModelRequest(prompt=shared + "question one", tier="code"), ctx_a, "m1",
    )
    h2 = si_gw.SonderInferenceGateway._extract_routing_hints(
        ModelRequest(prompt=shared + "question two", tier="code"), ctx_b, "m1",
    )
    h_other = si_gw.SonderInferenceGateway._extract_routing_hints(
        ModelRequest(prompt=shared + "question one", tier="code"), ctx_other, "m1",
    )
    h_short = si_gw.SonderInferenceGateway._extract_routing_hints(
        ModelRequest(prompt="short", tier="code"), ctx_a, "m1",
    )
    h_nocache = si_gw.SonderInferenceGateway._extract_routing_hints(
        ModelRequest(prompt=shared + "question one", tier="code", options={"no_cache_retain": True}),
        ctx_a,
        "m1",
    )
    assert h1.prefix_key.startswith("prompt-pfx:")
    assert h1.prefix_key == h2.prefix_key
    assert h1.prefix_key != h_other.prefix_key
    assert h_short.prefix_key == ""
    assert h_nocache.prefix_key == ""


# ---------------------------------------------------------------------------
# R2: openai_compat_gateway.py shared admission for /v1/completions, /v1/infill, /infill
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/v1/completions", "/v1/infill", "/infill"])
def test_r2_fim_routes_go_through_shared_admission(monkeypatch, path):
    transport_calls: list[str] = []
    admitted_paths: list[str] = []

    class _RefusingService:
        def declared_backend_footprint(self, model):
            return {"model": model} if model == "streamed-fim" else None

        def admit_backend(self, model, **kwargs):
            admitted_paths.append(f"{model}:{kwargs['lane'].value}")
            raise gpu_admission.GpuAdmissionRefused(
                SimpleNamespace(
                    reason=gpu_admission.RefusalReason.HOST_RAM_FLOOR,
                    detail="simulated refusal",
                    retry_after_seconds=1.0,
                )
            )

    monkeypatch.setattr(gpu_admission, "backend_service_for", lambda _url: _RefusingService())
    gw = openai_compat_gateway.OpenAICompatibleGateway(
        transport=lambda url, *_a: transport_calls.append(url) or {},
    )
    cfg = openai_compat_gateway.OpenAICompatibleConfig(base_url="http://127.0.0.1:11437")
    with pytest.raises((CapacityExceeded, gpu_admission.GpuAdmissionRefused)):
        gw._post(path, {"model": "streamed-fim", "prompt": "x"}, cfg, 5.0)
    assert admitted_paths == ["streamed-fim:inference"]
    assert transport_calls == []


# ---------------------------------------------------------------------------
# R3: fanout_store.py canonical finish reason & readiness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", ["length", "max_tokens", "max_output_tokens", "max_completion_tokens", "limit"])
def test_r3_truncated_reasons_canonicalized_to_length_and_blocked(tmp_path, monkeypatch, reason):
    db = tmp_path / "fanout.db"
    monkeypatch.setenv("SONDER_FANOUT_DB", str(db))
    fanout_store.reset_schema_cache_for_tests()

    assert fanout_store._done_reason(reason) == "length"
    run = fanout_store.create_run("write code", ["local-m"], scope="local")
    claimed = fanout_store.claim_run(run["id"], "w1", owner_pid=os.getpid())
    assert claimed is not None
    row = fanout_store.claim_next_result(run["id"], "w1", owner_pid=os.getpid())
    assert row is not None
    rec = fanout_store.record_result(
        run["id"], "local-m", "w1", "answered",
        answer="def incomplete():", done_reason=reason,
    )
    assert rec is not None
    assert rec["done_reason"] == "length"
    assert rec["readiness_json"] == ""

    projected = fanout_receipt.synthesis_rows(fanout_store.get_run(run["id"]), fanout_store.list_results(run["id"]))
    assert projected[0][1] == "provider output is truncated"


# ---------------------------------------------------------------------------
# R4: max_tokens / num_predict normalization & FIM routing prompt cost
# ---------------------------------------------------------------------------

def test_r4_output_budget_normalization_and_fim_routing_cost():
    assert si_gw.SonderInferenceGateway._payload_options({"max_tokens": 7}) == {"max_tokens": 7}
    assert si_gw.SonderInferenceGateway._payload_options({"num_predict": 7}) == {"max_tokens": 7}
    assert si_gw.SonderInferenceGateway._payload_options({"max_tokens": 7, "num_predict": 7}) == {"max_tokens": 7}
    with pytest.raises(InvalidInput, match="conflict"):
        si_gw.SonderInferenceGateway._payload_options({"max_tokens": 7, "num_predict": 9})

    ctx = local_owner_context(correlation_id="fim-cost")
    req = ModelRequest(
        prompt="",
        tier="code",
        options={
            "input_prefix": "a" * 400,
            "input_suffix": "b" * 400,
            "input_extra": [{"filename": "extra.py", "text": "c" * 400}],
            "max_tokens": 12,
        },
    )
    hints = si_gw.SonderInferenceGateway._extract_routing_hints(req, ctx, "fim-model")
    assert hints.estimated_prompt_tokens >= 300
    assert hints.expected_decode_tokens == 12


# ---------------------------------------------------------------------------
# R5: ollama_pool.py absolute admission deadline propagation
# ---------------------------------------------------------------------------

def test_r5_model_miss_refresh_respects_absolute_admission_deadline():
    origins = tuple(f"http://127.0.0.1:{12000 + i}" for i in range(16))
    probe_calls: list[str] = []

    def slow_prober(origin: str):
        probe_calls.append(origin)
        time.sleep(0.5)
        return {"protocol": "ollama-http-v1", "version": "1.0", "models": ["other"]}

    pool = ollama_pool.OllamaWorkerPool(
        origins[0],
        origins[1:],
        capability_prober=slow_prober,
        capability_probe_parallelism=4,
        capability_probe_batch_size=16,
        capability_probe_timeout_seconds=2.0,
        admission_timeout_seconds=0.25,
    )
    t0 = time.monotonic()
    with pytest.raises(ollama_pool.WorkerCapabilityUnavailable):
        pool.request(model="missing-model", payload={"prompt": "hi"}, sender=lambda *_a, **_k: {})
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"request-triggered refresh blew admission deadline: {elapsed:.2f}s"
    assert len(probe_calls) <= 4, f"expected single bounded wave <= 4, got {len(probe_calls)}"


# ---------------------------------------------------------------------------
# Priority 9: keyed single-flight observe_identity & bounded display deadline
# ---------------------------------------------------------------------------

def test_priority_9_observe_identity_single_flight_and_bounded_budget():
    calls = {"identity": 0}
    gate = threading.Event()
    identity_doc = {
        "schema": "sonder.inference.identity/1",
        "model": "m1",
        "synthetic": False,
        "backend_identity": {
            "backend": "llamacpp",
            "model": "m1",
            "model_digest": "a" * 64,
            "quantization": "Q4_K_M",
            "backend_version": "0.1.0",
            "tokenizer_digest": "b" * 64,
            "template_digest": "c" * 64,
            "context_tokens": 4096,
            "hardware": "cpu",
        },
        "reason": None,
    }

    def slow_get(url, _headers, timeout):
        if "/v1/sonder/identity" in url:
            calls["identity"] += 1
            gate.wait(timeout=2.0)
            return 200, json.dumps(identity_doc).encode("utf-8")
        return 200, json.dumps({"api_version": 1, "status": "ready", "models": [{"id": "m1"}]}).encode("utf-8")

    gw = si_gw.SonderInferenceGateway(
        si_gw.SonderInferenceConfig(
            model="m1",
            health_timeout_seconds=5.0,
            timeout_seconds=1.0,
        ),
        get_transport=slow_get,
    )
    results: list[object] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(gw.observe_identity("m1", display_only=True))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    time.sleep(0.05)
    gate.set()
    for t in threads:
        t.join(timeout=3.0)

    assert not errors, errors
    assert len(results) == 8
    assert calls["identity"] == 1

    # Explicit fresh attestation bypasses cache and performs a new GET.
    gw.observe_identity("m1", refresh=True)
    assert calls["identity"] == 2

    # Configured timeout_seconds=1.0 must NOT be inflated to 10.0 by health_timeout_seconds=5.0.
    seen_timeouts: list[float] = []

    def timeout_get(url, _headers, timeout):
        seen_timeouts.append(timeout)
        raise DeadlineExceeded("timed out")

    gw_budget = si_gw.SonderInferenceGateway(
        si_gw.SonderInferenceConfig(
            model="m1",
            health_timeout_seconds=5.0,
            timeout_seconds=1.0,
        ),
        get_transport=timeout_get,
    )
    with pytest.raises(DeadlineExceeded):
        gw_budget.observe_identity("m1", refresh=True)
    assert seen_timeouts and max(seen_timeouts) <= 1.01


# ---------------------------------------------------------------------------
# Priority 10: fanout_store non-blocking read housekeeping under writer lock
# ---------------------------------------------------------------------------

def test_priority_10_status_read_does_not_stall_on_active_writer(tmp_path, monkeypatch):
    db = tmp_path / "fanout.db"
    monkeypatch.setenv("SONDER_FANOUT_DB", str(db))
    fanout_store.reset_schema_cache_for_tests()

    run = fanout_store.create_run("hello", ["m1"], scope="local")
    ready = threading.Event()
    release = threading.Event()

    def hold_lock():
        conn = sqlite3.connect(str(db), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE fanout_runs SET updated_ts=? WHERE id=?", (time.time(), run["id"]))
            ready.set()
            release.wait(timeout=10.0)
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    writer = threading.Thread(target=hold_lock, daemon=True)
    writer.start()
    assert ready.wait(timeout=5.0)
    try:
        t0 = time.perf_counter()
        got = fanout_store.get_run(run["id"])
        dt = time.perf_counter() - t0
    finally:
        release.set()
        writer.join(timeout=5.0)

    assert got is not None and got["id"] == run["id"]
    assert dt < 0.25, f"status read stalled on writer lock: {dt:.3f}s"


# ---------------------------------------------------------------------------
# Round-2 Reviewer & Security Auditor Regressions (#38)
# ---------------------------------------------------------------------------

def test_round2_ollama_pool_cancel_futures_clears_queued_inflight():
    origins = tuple(f"http://127.0.0.1:{13000 + i}" for i in range(4))
    started = threading.Event()
    release = threading.Event()

    def blocking_prober(origin: str):
        started.set()
        release.wait(timeout=2.0)
        return {"protocol": "ollama-http-v1", "version": "1.0", "models": ["m"]}

    pool = ollama_pool.OllamaWorkerPool(
        origins[0],
        origins[1:],
        capability_prober=blocking_prober,
        capability_probe_parallelism=1,
        capability_probe_batch_size=4,
        capability_probe_timeout_seconds=2.0,
        admission_timeout_seconds=0.2,
    )
    try:
        pool._refresh_capabilities(_deadline=time.monotonic() + 0.15)
        assert started.wait(timeout=1.0)
        with pool._condition:
            inflight_after = [s.capability_probe_inflight for s in pool._states]
        # Only the 1 active worker (at most) keeps inflight=True; queued futures
        # cancelled by shutdown(wait=False, cancel_futures=True) must be cleared.
        assert inflight_after.count(True) <= 1, f"leaked inflight flags: {inflight_after}"
    finally:
        release.set()


def test_round2_windows_job_create_for_closes_handle_on_exception(monkeypatch):
    closed: list[int] = []

    class FakeKernel32:
        def CreateJobObjectW(self, *_a):
            return 777

        def SetInformationJobObject(self, *_a):
            raise OSError("boom")

        def AssignProcessToJobObject(self, *_a):
            return True

        def CloseHandle(self, h):
            closed.append(int(h))

    monkeypatch.setattr(process_tree.os, "name", "nt")
    monkeypatch.setattr(process_tree._WindowsJob, "_kernel32", classmethod(lambda cls: FakeKernel32()))
    fake_proc = SimpleNamespace(_handle=1234)
    assert process_tree._WindowsJob.create_for(fake_proc) is None  # type: ignore[arg-type]
    assert closed == [777]


def test_round2_reapers_close_newly_opened_and_fail_closed_on_confirm_none(monkeypatch):
    # Test process_tree._win_reap_verified_descendants
    closed: list[int] = []
    snap_calls = {"n": 0}

    class FakeEntry:
        def __init__(self):
            self.dwSize = 0
            self.th32ProcessID = 0
            self.th32ParentProcessID = 0

    class FakeK32:
        def CreateToolhelp32Snapshot(self, *_a):
            snap_calls["n"] += 1
            if snap_calls["n"] == 2:
                return 0  # confirmation snapshot fails
            return 100

        def Process32FirstW(self, _snap, ref):
            obj = ref._obj
            obj.th32ProcessID = 200
            obj.th32ParentProcessID = 100
            return True

        def Process32NextW(self, *_a):
            return False

        def OpenProcess(self, access, _inherit, pid):
            if access == 0x1001 and pid == 200:
                return 555
            return 0

        def TerminateProcess(self, *_a):
            return True

        def CloseHandle(self, h):
            closed.append(int(h))

    monkeypatch.setattr(process_tree.os, "name", "nt")
    monkeypatch.setattr(process_tree._WindowsJob, "_kernel32", classmethod(lambda cls: FakeK32()))
    monkeypatch.setattr(process_tree, "_win_handle_creation_time", lambda h: 20 if h == 555 else 10)
    monkeypatch.setattr(process_tree, "_win_handle_is_alive", lambda _h: False)
    ok = process_tree._win_reap_verified_descendants(100, 10, 0.05)
    assert ok is False
    assert 555 in closed

    # Test nightly_selfmod._reap_windows_descendants closes newly_opened on confirm=None
    tree = ast.parse(nightly_selfmod._HELD_OUT_RUNNER)
    keep = {"_reap_windows_descendants"}
    ns: dict[str, object] = {"os": SimpleNamespace(name="nt"), "time": time}
    ns_closed: list[int] = []
    ns_snap = {"n": 0}

    class FakeNightlyK32:
        def OpenProcess(self, access, _inherit, pid):
            if access == 0x1001 and pid == 200:
                return 888
            return 0

        def TerminateProcess(self, *_a):
            return True

        def CloseHandle(self, h):
            ns_closed.append(int(h))

    ns["_win_kernel32"] = lambda: FakeNightlyK32()
    ns["_handle_creation_time"] = lambda h: 20 if h == 888 else 10
    ns["_handle_is_alive"] = lambda _h: False

    def fake_snap(_k32, _entry):
        ns_snap["n"] += 1
        if ns_snap["n"] == 1:
            return {200: 100}
        return None

    ns["_snapshot_parent_map"] = fake_snap
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in keep:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<runner>", "exec"), ns)
    assert ns["_reap_windows_descendants"](100, root_creation_time=10) is False  # type: ignore[operator]
    assert 888 in ns_closed


def test_round2_process_tree_wait_sweeps_no_job_and_propagates_reap_result(monkeypatch):
    monkeypatch.setattr(process_tree.os, "name", "nt")
    fake_proc = SimpleNamespace(pid=4242, returncode=0, _handle=111, poll=lambda: 0, wait=lambda timeout=None: 0)
    tree = process_tree.ProcessTree(fake_proc, group_id=None, job=None)  # type: ignore[arg-type]
    reap_calls: list[int] = []
    monkeypatch.setattr(process_tree, "_win_handle_matches_pid", lambda _h, pid: pid == 4242)
    monkeypatch.setattr(process_tree.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        process_tree,
        "_win_reap_verified_descendants",
        lambda pid, _ctime, _wait: (reap_calls.append(pid), False)[1],
    )
    res = tree.wait(sweep_on_exit=True, kill_wait_seconds=0.05)
    assert reap_calls == [4242]
    assert res.swept is True
    assert res.complete is False

    monkeypatch.setattr(
        process_tree,
        "_win_reap_verified_descendants",
        lambda pid, _ctime, _wait: (reap_calls.append(pid), True)[1],
    )
    res_ok = tree.wait(sweep_on_exit=True, kill_wait_seconds=0.05)
    assert res_ok.complete is True


def test_round2_nightly_terminate_tree_pin_and_reap_propagation():
    tree = ast.parse(nightly_selfmod._HELD_OUT_RUNNER)
    ns: dict[str, object] = {"os": SimpleNamespace(name="nt"), "time": time}
    reap_called: list[int] = []
    ns["subprocess"] = SimpleNamespace(
        DEVNULL=-1,
        SubprocessError=subprocess.SubprocessError,
        run=lambda *_a, **_k: SimpleNamespace(returncode=0),
    )
    ns["_handle_process_id"] = lambda _h: 9999  # PID mismatch -> not pinned
    ns["_pid_creation_time"] = lambda _p: None
    ns["_reap_windows_descendants"] = lambda pid, root_creation_time=None: (reap_called.append(pid), False)[1]
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "terminate_tree":
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<runner>", "exec"), ns)

    # Unpinned PID skips reaper and returns False.
    assert ns["terminate_tree"](4242, job=None, root_creation_time=10, root_handle=55) is False  # type: ignore[operator]
    assert reap_called == []

    # Pinned PID with taskkill rc=0 and reap_ok=False must return False (not masked!).
    ns["_handle_process_id"] = lambda _h: 4242
    assert ns["terminate_tree"](4242, job=None, root_creation_time=10, root_handle=55) is False  # type: ignore[operator]
    assert reap_called == [4242]


def test_round2_nightly_load_manifest_single_read_and_containment(tmp_path):
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    outside = tmp_path / "outside.json"
    manifest = suite_root / "manifest.json"
    raw = json.dumps({"files": [{"path": str(suite_root / "a.py"), "sha256": "0" * 64}]}).encode("utf-8")
    manifest.write_bytes(raw)
    outside.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    tree = ast.parse(nightly_selfmod._HELD_OUT_RUNNER)
    funcs = {"_is_link_or_junction", "_is_contained_in_dir", "load_manifest_files"}
    ns: dict[str, object] = {
        "os": os,
        "Path": Path,
        "hashlib": hashlib,
        "json": json,
        "payload": {
            "suite_root": str(suite_root),
            "manifest_path": str(manifest),
            "manifest_sha256": sha,
        },
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in funcs:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<runner>", "exec"), ns)

    read_count = {"n": 0}
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        if self == manifest:
            read_count["n"] += 1
        return orig_read_bytes(self)

    Path.read_bytes = counting_read_bytes  # type: ignore[method-assign]
    try:
        files = ns["load_manifest_files"]("before")  # type: ignore[operator]
    finally:
        Path.read_bytes = orig_read_bytes  # type: ignore[method-assign]
    assert isinstance(files, list) and len(files) == 1
    assert read_count["n"] == 1

    # Manifest outside suite_root is rejected.
    ns["payload"] = {
        "suite_root": str(suite_root),
        "manifest_path": str(outside),
        "manifest_sha256": sha,
    }
    assert ns["load_manifest_files"]("before") is None  # type: ignore[operator]


@pytest.mark.parametrize(
    ("prog", "args"),
    [
        ("clang-cl", ["/clang:-Xclang", "/clang:-load", "/clang:evil.dll"]),
        ("clang", ["-Xclang=-load", "evil.so"]),
        ("clang", ["-fpass-plugin=evil.so"]),
        ("gcc", ["-B/tmp/fakebin", "a.c"]),
        ("gcc", ["-fuse-ld=lld", "a.c"]),
        ("clang", ["--ld-path=/tmp/ld", "a.c"]),
        ("gcc", ["-Wl,--plugin,evil.so", "a.c"]),
        ("gcc", ["@evil.rsp"]),
        ("x86_64-w64-mingw32-gcc-posix", ["-wrapper", "sh", "a.c"]),
        ("make", ["--ev", "$(shell id)"]),
        ("make", ["--eva", "$(shell id)"]),
        ("make", ["-f", "-"]),
        ("make", ["--file=-"]),
        ("make", ["RM=evil"]),
        ("make", ["MAKEINFO=evil"]),
        ("jinfo", ["-J-javaagent:evil.jar", "1234"]),
        ("jmap", ["-J-agentlib:evil", "1234"]),
        ("jlink", ["-J-XX:OnError=id"]),
        ("keytool", ["-J-XX:Flags=evil.cfg"]),
        ("jrunscript", ["-e", "print(1)"]),
        ("jshell", []),
        ("java", ["-XX:Flags=evil.cfg", "Main"]),
        ("java", ["-XX:StartFlightRecording=dumponexit=true", "Main"]),
        ("java", ["@args.txt"]),
        ("find", [".", "-exec", "sh", ";"]),
        ("find", [".", "-execdir", "sh", ";"]),
        ("find", [".", "-ok", "sh", ";"]),
        ("find", [".", "-okdir", "sh", ";"]),
    ],
)
def test_round2_daybreak_2_argv_bypasses_blocked(tmp_path, prog, args):
    error = agent_guards.check_project_execution_arguments(
        "workspace_run",
        {"program": prog, "args_json": json.dumps(args), "cwd": str(tmp_path)},
        str(tmp_path),
        reject_network_path=lambda s: s,
        extract_argv=lambda a: json.loads(a.get("args_json", "[]")),
        python_executable=sys.executable,
    )
    assert error, f"expected refusal for {prog} {args}"


def test_round2_workbench_env_strips_java_opts_and_closes_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("JAVA_TOOL_OPTIONS", "-javaagent:evil.jar")
    monkeypatch.setenv("_JAVA_OPTIONS", "-XX:OnError=id")
    monkeypatch.setenv("JDK_JAVA_OPTIONS", "-agentlib:evil")
    env = workbench._run_program_environment()
    upper_keys = {k.upper() for k in env}
    assert "JAVA_TOOL_OPTIONS" not in upper_keys
    assert "_JAVA_OPTIONS" not in upper_keys
    assert "JDK_JAVA_OPTIONS" not in upper_keys

    # _abandon_child closes tree in finally even if wait raises.
    closed: list[str] = []

    class BoomProc:
        stdin = stdout = stderr = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise OSError("wait failed")

    class FakeTree:
        def terminate(self, **_k):
            pass

        def close(self):
            closed.append("closed")

    workbench._abandon_child(BoomProc(), [], FakeTree())
    assert closed == ["closed"]


def test_round2_daybreak_5_and_budget_redaction():
    cases = [
        ("bearer: abcdefgh1234", "abcdefgh1234"),
        ("db_pass=MyPass9", "MyPass9"),
        ("pass: qwerty", "qwerty"),
        ("pw=zxcvbn", "zxcvbn"),
        ("AWS_KEY=AKIAEXAMPLEKEY", "AKIAEXAMPLEKEY"),
        ("--password secretval", "secretval"),
        ("token:\n  afterNewline99", "afterNewline99"),
        ("secret=`tickedVal`", "tickedVal"),
        ('password="esc\\"quoted1"', 'esc\\"quoted1'),
    ]
    for prompt, secret in cases:
        rendered = f"echoed {secret} here"
        out = fanout_redaction.redact_prompt_echo(rendered, prompt)
        assert secret not in out, f"failed to scrub {secret!r} from prompt {prompt!r}: {out!r}"

    # Mid-word non-label should not false-match "token=" inside "mytoken=".
    assert fanout_redaction._extract_labeled_credential_spans("mytoken=abcdef") == []

    # Short-circuit when no label present.
    budget = fanout_redaction._WorkBudget(100)
    assert fanout_redaction._extract_labeled_credential_spans("plain prompt with no keys", budget) == []

    # 1,500 secrets x 200 KB haystack now runs single-pass O(|R| + sum|cred|)
    # within the default work budget, while a tight budget still fails closed.
    big_prompt = "\n".join(f"token=secretval_{i:04d}" for i in range(1500))
    big_haystack = "x" * 200_000
    assert fanout_redaction.redact_prompt_echo(big_haystack, big_prompt) == big_haystack
    assert (
        fanout_redaction.redact_prompt_echo(big_haystack, big_prompt, max_work=100_000)
        == fanout_redaction.REDACTED_ANSWER
    )


def test_round2_fanout_store_batch_job_revalidates_owner_id(tmp_path, monkeypatch):
    db = tmp_path / "fanout.db"
    monkeypatch.setenv("SONDER_FANOUT_DB", str(db))
    fanout_store.reset_schema_cache_for_tests()

    now = time.time()
    conn = fanout_store._connect()
    try:
        conn.execute(
            "INSERT INTO batch_jobs(id,name,status,spec_json,owner_id,owner_pid,owner_host,lease_until,created_ts,updated_ts) "
            "VALUES('job-r2','n','running','{}','old-owner',999999,'other-host',?,?,?)",
            (now - 60.0, now - 120.0, now - 120.0),
        )
        conn.commit()
    finally:
        conn.close()

    orig_connect = fanout_store._connect
    swapped = {"done": False}
    call_idx = {"n": 0}

    def swap_second_connect(busy_timeout_ms=fanout_store._DEFAULT_BUSY_TIMEOUT_MS):
        call_idx["n"] += 1
        c = orig_connect(busy_timeout_ms)
        if call_idx["n"] == 2 and not swapped["done"]:
            swapped["done"] = True
            c2 = orig_connect(busy_timeout_ms)
            try:
                c2.execute(
                    "UPDATE batch_jobs SET owner_id='new-owner' WHERE id='job-r2'",
                )
                c2.commit()
            finally:
                c2.close()
        return c

    monkeypatch.setattr(fanout_store, "_connect", swap_second_connect)
    changed = fanout_store.reconcile_stale_runs(now=now)
    assert changed == 0
    monkeypatch.setattr(fanout_store, "_connect", orig_connect)
    c = orig_connect()
    try:
        row = c.execute("SELECT status, owner_id FROM batch_jobs WHERE id='job-r2'").fetchone()
    finally:
        c.close()
    assert row["status"] == "running"
    assert row["owner_id"] == "new-owner"


def test_round3_process_tree_start_suspends_attaches_job_before_resume(monkeypatch):
    events: list[str] = []
    fake_proc = SimpleNamespace(pid=5555, _handle=99, returncode=None)
    monkeypatch.setattr(process_tree.os, "name", "nt")

    def fake_popen(argv, **kwargs):
        assert int(kwargs["creationflags"]) & process_tree._CREATE_SUSPENDED
        events.append("popen_suspended")
        return fake_proc

    def fake_owning(proc):
        assert proc is fake_proc
        events.append("attach_job")
        return process_tree.ProcessTree(proc, group_id=None, job=None)  # type: ignore[arg-type]

    def fake_resume(proc):
        assert proc is fake_proc
        events.append("resume")

    monkeypatch.setattr(process_tree, "_REAL_POPEN", fake_popen)
    monkeypatch.setattr(process_tree.ProcessTree, "owning", classmethod(lambda cls, p: fake_owning(p)))
    monkeypatch.setattr(process_tree, "_win_resume_process", fake_resume)

    tree = process_tree.ProcessTree.start(["echo", "hi"])
    assert tree.popen is fake_proc
    assert events == ["popen_suspended", "attach_job", "resume"]


@pytest.mark.parametrize(
    ("prog", "args"),
    [
        ("jstack", ["-J-javaagent:evil.jar", "123"]),
        ("jmod", ["-J-agentlib:evil", "list"]),
        ("jpackage", ["-J-XX:OnError=id"]),
        ("jdb", ["-J-XX:Flags=evil.cfg"]),
        ("jhsdb", ["-J-XX:StartFlightRecording=dumponexit=true"]),
        ("wsimport", ["-J-Xrunfoo"]),
        ("xjc", ["-J-XX:OnOutOfMemoryError=id"]),
        ("custom-jdk-tool", ["-J-javaagent:evil.jar"]),
        ("make", ["--fi", "-"]),
        ("make", ["--fil=-"]),
        ("make", ["--makef", "-"]),
        ("make", ["--makefi=-"]),
    ],
)
def test_round3_jdk_tools_j_flags_and_make_prefixes_blocked(tmp_path, prog, args):
    error = agent_guards.check_project_execution_arguments(
        "workspace_run",
        {"program": prog, "args_json": json.dumps(args), "cwd": str(tmp_path)},
        str(tmp_path),
        reject_network_path=lambda s: s,
        extract_argv=lambda a: json.loads(a.get("args_json", "[]")),
        python_executable=sys.executable,
    )
    assert error, f"expected refusal for {prog} {args}"


def test_round3_workbench_env_strips_ibm_java_options(monkeypatch):
    monkeypatch.setenv("IBM_JAVA_OPTIONS", "-javaagent:evil.jar")
    env = workbench._run_program_environment()
    assert "IBM_JAVA_OPTIONS" not in {k.upper() for k in env}
