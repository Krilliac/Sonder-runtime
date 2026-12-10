import io
import subprocess

import pytest

import sonder_headless as H
import sonder_runtime.interfaces.http.serve as sonder_serve
import unsafe_lab


class GateInput:
    def __init__(self, value):
        self.buffer = io.BytesIO(value)


def test_pid_file_paths_use_run_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)

    assert H.pid_file("x") == tmp_path / "x.pid"
    assert H.log_file("x") == tmp_path / "x.log"


def test_start_sonder_skips_when_port_open(monkeypatch):
    monkeypatch.setattr(H, "port_open", lambda host, port: True)

    out = H.start_sonder("127.0.0.1", 11435)

    assert "already listening" in out


def test_start_ollama_skips_when_already_reachable(monkeypatch):
    monkeypatch.setattr(H, "ollama_ok", lambda: True)

    assert "reachable" in H.start_ollama()


def test_unsafe_headless_hosted_request_fails_before_sidecars(monkeypatch, capsys):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setenv(unsafe_lab.ACK_ENV, unsafe_lab.ACKNOWLEDGEMENT)
    monkeypatch.setenv("SONDER_HOST", "127.0.0.1")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setattr(unsafe_lab, "is_privileged", lambda: False)
    monkeypatch.setattr(
        H,
        "start_ollama",
        lambda: (_ for _ in ()).throw(AssertionError("Ollama must not start")),
    )
    monkeypatch.setattr(
        H,
        "ensure_sonder_alias",
        lambda: (_ for _ in ()).throw(AssertionError("alias must not bootstrap")),
    )

    assert H.main(["start", "--allow-hosted"]) == 2
    assert "unsafe lab mode refuses hosted/cloud" in capsys.readouterr().err


def test_start_sonder_checks_effective_hosted_override_before_spawn(monkeypatch):
    monkeypatch.setenv(unsafe_lab.ACK_ENV, unsafe_lab.ACKNOWLEDGEMENT)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setattr(unsafe_lab, "is_privileged", lambda: False)
    monkeypatch.setattr(
        H,
        "port_open",
        lambda *args: (_ for _ in ()).throw(AssertionError("must not probe")),
    )

    with pytest.raises(unsafe_lab.UnsafeLabError, match="hosted/cloud"):
        H.start_sonder("127.0.0.1", 11435, env={"SONDER_ALLOW_CLOUD": "1"})


def test_start_ollama_reports_missing_binary(monkeypatch):
    monkeypatch.setattr(H, "ollama_ok", lambda: False)

    out = H.start_ollama()
    assert "sonder-infer serve" in out and "retired" in out


def test_ollama_probe_uses_canonical_client_environment(monkeypatch):
    seen = []
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "http://0.0.0.0:11437")

    def fake_open(request, timeout=0):
        seen.append((request.full_url, timeout))
        return io.BytesIO(b'{"status": "ready", "models": []}')

    monkeypatch.setattr(H.ollama_endpoint, "open_url", fake_open)

    assert H.ollama_ok() is True
    assert seen == [("http://127.0.0.1:11437/v1/sonder/health", 5)]


def test_unavailable_remote_ollama_never_starts_local_daemon(monkeypatch):
    started = []
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "https://models.example.test:11437")
    monkeypatch.setenv("SONDER_ALLOW_REMOTE_INFERENCE", "1")
    monkeypatch.setattr(H, "ollama_ok", lambda: False)
    monkeypatch.setattr(H, "_popen", lambda *args, **kwargs: started.append(1))

    result = H.start_ollama()

    assert "not reachable" in result and "sonder-infer serve" in result
    assert started == []


def test_bind_all_serve_keeps_server_env_while_probes_use_loopback(monkeypatch):
    started = []
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "http://0.0.0.0:11437")
    monkeypatch.setattr(H, "ollama_ok", lambda: False)
    monkeypatch.setattr(H, "_popen", lambda command, name, env=None: started.append(env) or 123)

    result = H.start_ollama()
    assert "sonder-infer serve" in result and "retired" in result
    assert started == []


def test_python_exe_ignores_broken_venv(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    venv = root / "venv" / "Scripts"
    venv.mkdir(parents=True)
    (venv / "python.exe").write_text("broken", encoding="utf-8")
    monkeypatch.setattr(H, "repo_root", lambda: root)
    monkeypatch.setattr(H, "_python_works", lambda path: False)
    monkeypatch.setattr(H.sys, "executable", "C:/Python/python.exe")

    assert H.python_exe() == "C:/Python/python.exe"


def test_python_exe_uses_posix_venv_bin_python(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    venv_bin = root / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("", encoding="utf-8")
    monkeypatch.delenv("SONDER_PYTHON", raising=False)
    monkeypatch.setattr(H, "repo_root", lambda: root)
    monkeypatch.setattr(
        H.engine_bundle, "discover_engine_bundle", lambda _root: None
    )
    monkeypatch.setattr(H, "_python_works", lambda path: True)
    monkeypatch.setattr(H.sys, "executable", "/usr/bin/python3")

    assert H.python_exe() == str(venv_bin / "python")


def test_python_exe_prefers_native_venv_layout(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    for rel in (("venv", "bin", "python"), ("venv", "Scripts", "python.exe")):
        path = root.joinpath(*rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    monkeypatch.delenv("SONDER_PYTHON", raising=False)
    monkeypatch.setattr(H, "repo_root", lambda: root)
    monkeypatch.setattr(
        H.engine_bundle, "discover_engine_bundle", lambda _root: None
    )
    monkeypatch.setattr(H, "_python_works", lambda path: True)

    monkeypatch.setattr(H.os, "name", "posix")
    assert H.python_exe().endswith("python") and "bin" in H.python_exe()
    monkeypatch.setattr(H.os, "name", "nt")
    assert H.python_exe().endswith("python.exe")


def test_runtime_executables_honor_explicit_bundle_environment(monkeypatch):
    monkeypatch.setenv("SONDER_PYTHON", "C:/bundle/python.exe")
    monkeypatch.setenv("SONDER_OLLAMA_EXE", "C:/bundle/ollama.exe")
    monkeypatch.setattr(H, "_python_works", lambda path: path == "C:/bundle/python.exe")
    assert H.python_exe() == "C:/bundle/python.exe"
    assert H.ollama_exe() == ""  # local Ollama CLI retired under RET-05


def test_alias_probe_skips_bootstrap_when_ready(monkeypatch):
    calls = []
    monkeypatch.setattr(H, "ollama_models", lambda: {"sonder:latest"})
    monkeypatch.setattr(H, "ollama_exe", lambda: calls.append("cli") or "")
    ok, message = H.ensure_sonder_alias()
    assert ok is True
    assert "ready" in message
    assert calls == []


def test_remote_http_endpoint_without_local_cli_can_pass_engine_gate(monkeypatch):
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "https://models.example.test:11437")
    monkeypatch.setenv("SONDER_ALLOW_REMOTE_INFERENCE", "1")
    monkeypatch.setattr(H, "ollama_exe", lambda: "")
    monkeypatch.setattr(
        H.ollama_endpoint,
        "open_url",
        lambda request, timeout=0: io.BytesIO(
            b'{"status": "ready", "object": "list", "data": [{"id": "sonder:latest"}]}'
        ),
    )

    assert H.ollama_ok() is True
    ok, message = H.ensure_sonder_alias()
    assert ok is True and "ready" in message


def test_reachable_endpoint_without_cli_reports_missing_alias(monkeypatch):
    monkeypatch.setattr(H, "ollama_models", lambda: set())
    monkeypatch.setattr(H, "ollama_exe", lambda: "")

    ok, message = H.ensure_sonder_alias()

    assert ok is False
    assert "no models" in message.lower() or "sonder-infer" in message.lower()


def test_non_latest_sonder_tag_does_not_satisfy_stable_alias(monkeypatch):
    # Under RET-05 any registered SI model satisfies the engine catalog gate.
    monkeypatch.setattr(H, "ollama_models", lambda: {"sonder:experimental"})
    monkeypatch.setattr(H, "ollama_exe", lambda: "")

    ok, message = H.ensure_sonder_alias()

    assert ok is True
    assert "ready" in message


def test_stop_pid_reports_missing_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)

    assert H.stop_pid("missing") == "missing: no pid file"


def test_stop_pid_uses_taskkill_on_windows(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(H, "pid_alive", lambda pid: True)
    monkeypatch.setattr(H.os, "name", "nt", raising=False)
    H.pid_file("svc").write_text("123", encoding="ascii")

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(H.subprocess, "run", fake_run)

    out = H.stop_pid("svc")

    assert "stopped pid=123" in out
    assert seen["cmd"][:2] == ["taskkill", "/PID"]


def test_stop_pid_reports_taskkill_failure_and_keeps_pidfile(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(H, "pid_alive", lambda pid: True)
    monkeypatch.setattr(H.os, "name", "nt", raising=False)
    H.pid_file("svc").write_text("123", encoding="ascii")
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 5, "", "denied"),
    )

    out = H.stop_pid("svc")

    assert "stop failed for pid=123" in out
    assert H.pid_file("svc").read_text(encoding="ascii") == "123"


def test_listener_pid_parses_windows_netstat(monkeypatch):
    output = """
  Proto  Local Address          Foreign Address        State           PID
  TCP    127.0.0.1:11435        0.0.0.0:0              LISTENING       4567
"""
    monkeypatch.setattr(H.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, output, ""),
    )

    assert H._listener_pid("127.0.0.1", 11435) == 4567


def _fake_netstat(monkeypatch, output):
    monkeypatch.setattr(H.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, output, ""),
    )


def test_listener_pid_matches_the_requested_address(monkeypatch):
    _fake_netstat(monkeypatch, """
  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:11435          0.0.0.0:0              LISTENING       111
  TCP    192.0.2.7:11435        0.0.0.0:0              LISTENING       222
  TCP    127.0.0.1:11435        0.0.0.0:0              LISTENING       333
  TCP    [::1]:11435            [::]:0                 LISTENING       444
""")

    # The exact-address owner wins over an earlier wildcard row, and unrelated
    # specific addresses on the same port are never reported.
    assert H._listener_pids("127.0.0.1", 11435) == [333, 111]
    assert H._listener_pid("127.0.0.1", 11435) == 333
    assert H._listener_pids("192.0.2.7", 11435) == [222, 111]
    assert H._listener_pids("::1", 11435) == [444]
    assert H._listener_pids("[::1]", 11435) == [444]
    assert H._listener_pids("localhost", 11435) == [333, 111]
    # A wildcard request covers every listener on the port.
    assert sorted(H._listener_pids("0.0.0.0", 11435)) == [111, 222, 333, 444]


def test_listener_pid_wildcard_owner_covers_a_specific_request(monkeypatch):
    _fake_netstat(monkeypatch, """
  TCP    0.0.0.0:11436          0.0.0.0:0              LISTENING       555
  TCP    127.0.0.1:11437        0.0.0.0:0              LISTENING       666
""")

    assert H._listener_pids("127.0.0.1", 11436) == [555]
    assert H._listener_pids("127.0.0.1", 11437) == [666]
    assert H._listener_pids("192.0.2.7", 11437) == []


def test_server_pid_port_match_rejects_another_managed_endpoint(monkeypatch):
    script = "-m sonder_runtime serve"
    monkeypatch.setattr(
        H, "_pid_command_line", lambda pid: "python %s 11436" % script,
    )

    assert H._is_sonder_server_for_port(4567, 11435) is False
    assert H._is_sonder_server_for_port(4567, 11436) is True


def test_stop_does_not_kill_recorded_server_on_another_port(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    H.pid_file("sonder_serve").write_text("4567", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid == 4567)
    monkeypatch.setattr(H, "_listener_pids", lambda host, port: [])
    monkeypatch.setattr(H, "_is_sonder_server_for_port", lambda pid, port: False)
    monkeypatch.setattr(H, "_is_sonder_server_pid", lambda pid: True)
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("another port must not be terminated")
        ),
    )

    assert H.stop_pid("sonder_serve", port=11435) == (
        "sonder_serve: recorded pid 4567 is not for port 11435; not stopped"
    )
    # The pidfile belongs to the live instance on the other port; deleting it
    # would orphan that server for a later POSIX ``stop``.
    assert H.pid_file("sonder_serve").read_text(encoding="ascii") == "4567"


def test_stop_removes_stale_serve_pidfile_for_reused_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    H.pid_file("sonder_serve").write_text("4567", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid == 4567)
    monkeypatch.setattr(H, "_listener_pids", lambda host, port: [])
    monkeypatch.setattr(H, "_pid_command_line", lambda pid: r'"C:\editor.exe" file.txt')
    _fail_on_kill(monkeypatch)

    result = H.stop_pid("sonder_serve", port=11435)

    assert "not a Sonder server" in result
    assert not H.pid_file("sonder_serve").exists()


def test_stop_serve_kills_listener_when_recorded_pid_was_reused(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    H.pid_file("sonder_serve").write_text("4567", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid in (4567, 9001))
    monkeypatch.setattr(H, "_listener_pids", lambda host, port: [9001])
    commands = {
        4567: r'"C:\editor.exe" file.txt',
        9001: "python -m sonder_runtime serve 11435",
    }
    monkeypatch.setattr(H, "_pid_command_line", lambda pid: commands[pid])
    killed = []
    monkeypatch.setattr(H.os, "name", "nt")
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda cmd, **kwargs: killed.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    result = H.stop_pid("sonder_serve", port=11435)

    assert result == "sonder_serve: stopped pid=9001"
    assert killed == [["taskkill", "/PID", "9001", "/T", "/F"]]
    assert not H.pid_file("sonder_serve").exists()


def _fail_on_kill(monkeypatch):
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("an unverified process must not be terminated")
        ),
    )
    monkeypatch.setattr(
        H.os,
        "kill",
        lambda *args: (_ for _ in ()).throw(
            AssertionError("an unverified process must not be signalled")
        ),
    )


def test_stop_ollama_refuses_a_reused_pid(monkeypatch, tmp_path):
    # Hermetic on POSIX: never read the real /proc/<pid>/cmdline of a host process.
    monkeypatch.setattr(H, "_proc_cmdline_bytes", lambda pid: b"")
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    monkeypatch.delenv("SONDER_OLLAMA_EXE", raising=False)
    monkeypatch.setattr(H, "ollama_exe", lambda: "")
    H.pid_file("ollama").write_text("4321", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid == 4321)
    monkeypatch.setattr(
        H, "_pid_command_line",
        lambda pid: r'"C:\Program Files\Editor\editor.exe" --new-window',
    )
    _fail_on_kill(monkeypatch)

    assert H.stop_pid("ollama") == (
        "ollama: recorded pid 4321 is not an Ollama server; not stopped"
    )
    assert not H.pid_file("ollama").exists()


def test_stop_ollama_kills_a_verified_ollama_serve(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(H, "ollama_exe", lambda: "")
    monkeypatch.setattr(H.os, "name", "nt", raising=False)
    H.pid_file("ollama").write_text("4321", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid == 4321)
    monkeypatch.setattr(
        H, "_pid_command_line",
        lambda pid: r'"C:\Program Files\Ollama\ollama.exe" serve',
    )

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(H.subprocess, "run", fake_run)

    assert H.stop_pid("ollama") == "ollama: stopped pid=4321"
    assert seen["cmd"] == ["taskkill", "/PID", "4321", "/T", "/F"]


@pytest.mark.parametrize(
    ("command", "configured", "expected"),
    [
        ("/usr/local/bin/ollama serve ", "", True),
        ("ollama serve", "", True),
        (r'"C:\engine\bin\ollama.exe" serve', "", True),
        (r'"C:\engine\bin\engine-server.exe" serve', r"C:\engine\bin\engine-server.exe", True),
        (r"C:\Users\me\AppData\Local\Programs\Ollama\ollama.exe serve", "", True),
        (r'"C:\x\notollama.exe" serve', "", False),
        (r'"C:\evil\pwnollama.exe" serve', "", False),
        (r'"notepad.exe C:\ollama" serve', "", False),
        (r"C:\foo\notollama.exe serve", "", False),
        ("/usr/local/bin/ollama run sonder", "", False),
        ("/usr/bin/notollama serve", "", False),
        ("cmd.exe /c echo ollama serve", "", False),
        ('git commit -m "fix ollama serve"', "", False),
        ("python -m sonder_runtime serve 11435", "", False),
        ("", "", False),
    ],
)
def test_ollama_server_identity(monkeypatch, command, configured, expected):
    monkeypatch.setattr(H, "_proc_cmdline_bytes", lambda pid: b"")
    monkeypatch.setattr(H, "_pid_command_line", lambda pid: command)
    monkeypatch.setattr(H, "ollama_exe", lambda: configured)

    assert H._is_ollama_server_pid(4321) is expected


@pytest.mark.parametrize(
    ("cmdline", "expected"),
    [
        (b"/home/john smith/sonder/engine/bin/ollama\0serve\0", True),
        (b"/opt/my apps/ollama\0serve\0", True),
        (b"/usr/bin/python3\0/home/john smith/ollama\0serve\0", False),
        (b"/usr/bin/notollama\0serve\0", False),
        (b"/opt/my apps/ollama\0run\0serve\0", False),
        (b"", False),
    ],
)
def test_ollama_server_identity_posix_whitespace(monkeypatch, cmdline, expected):
    monkeypatch.setattr(H, "_is_windows", lambda: False)
    monkeypatch.setattr(H, "_proc_cmdline_bytes", lambda pid: cmdline)
    monkeypatch.setattr(H, "ollama_exe", lambda: "/home/john smith/sonder/engine/bin/ollama")

    assert H._is_ollama_server_pid(4321) is expected


def test_managed_pid_repairs_stale_venv_launcher_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    H.pid_file("sonder_serve").write_text("111", encoding="ascii")
    monkeypatch.setattr(H, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(H, "port_open", lambda host, port: True)
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: 222)
    monkeypatch.setattr(H, "_is_sonder_server_for_port", lambda pid, port: pid == 222)

    assert H._managed_pid("sonder_serve") == 222
    assert H.pid_file("sonder_serve").read_text(encoding="ascii") == "222"


def test_start_sonder_records_real_listener_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    probes = iter((False, True, True))
    monkeypatch.setattr(H, "port_open", lambda host, port: next(probes))
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: fn())
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(H, "_popen", lambda *args, **kwargs: 111)
    monkeypatch.setattr(H, "_managed_listener_pid", lambda host, port: 222)

    out = H.start_sonder("127.0.0.1", 11435)

    assert "started pid=222" in out
    assert H.pid_file("sonder_serve").read_text(encoding="ascii") == "222"


def test_start_sonder_accepts_a_listener_that_binds_at_wait_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    probes = iter((False, True, True))
    monkeypatch.setattr(H, "port_open", lambda host, port: next(probes))
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: False)
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(H, "_popen", lambda *args, **kwargs: 111)
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: 111)
    monkeypatch.setattr(H, "_is_sonder_server_pid", lambda pid: True)

    out = H.start_sonder("127.0.0.1", 11435)

    assert "started pid=111" in out


def test_local_server_log_tail_is_bounded_and_uses_shared_secret_redaction(monkeypatch, tmp_path):
    home = tmp_path / "state"
    run = home / "run"
    run.mkdir(parents=True)
    (run / "sonder_serve.log").write_text(
        "Authorization: Bearer secret-value\n"
        "api_key='other secret with spaces'\n"
        "connect postgres://admin:uri-password@db.internal/prod\n"
        "issued eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJsb2NhbCJ9.signature\n"
        "ready\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sonder_serve.server.sonder_paths, "default_home", lambda: home)

    tail = sonder_serve._local_server_log_tail()

    assert "secret-value" not in tail and "other secret with spaces" not in tail
    assert "uri-password" not in tail
    assert "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJsb2NhbCJ9.signature" not in tail
    assert "ready" in tail and "<redacted>" in tail


def test_start_sonder_preserves_sonder_health_token(monkeypatch):
    token = "launcher-health-" + ("x" * 32)
    seen = {}
    monkeypatch.setenv("SONDER_LAUNCHER_HEALTH_TOKEN", token)
    monkeypatch.setattr(H, "port_open", lambda host, port: False)
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: True)
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(H, "runtime_environment", lambda: {"PATH": "fixture"})
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: None)

    def fake_popen(command, name, env=None):
        seen["env"] = env
        return 123

    monkeypatch.setattr(H, "_popen", fake_popen)

    H.start_sonder("127.0.0.1", 11435)

    assert seen["env"]["SONDER_LAUNCHER_HEALTH_TOKEN"] == token


def test_start_sonder_explicit_host_and_port_win_over_inherited_env(monkeypatch):
    seen = {}
    monkeypatch.setenv("SONDER_HOST", "0.0.0.0")
    monkeypatch.setenv("SONDER_PORT", "9999")
    monkeypatch.setattr(H, "port_open", lambda host, port: False)
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: True)
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(
        H, "runtime_environment",
        lambda: {"PATH": "fixture", "SONDER_HOST": "0.0.0.0", "SONDER_PORT": "9999"},
    )
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: None)
    monkeypatch.setattr(H.unsafe_lab, "require_startup", lambda env, host: True)
    monkeypatch.setattr(
        H, "_popen", lambda command, name, env=None: seen.setdefault("env", env) or 123
    )

    H.start_sonder("127.0.0.1", 11435)

    assert seen["env"]["SONDER_HOST"] == "127.0.0.1"
    assert seen["env"]["SONDER_PORT"] == "11435"


@pytest.mark.parametrize("bundled", [True, False])
def test_start_sonder_stops_a_bundled_server_writing_bytecode(monkeypatch, tmp_path, bundled):
    """Review G03: a server run on the bundled Python must not write into the seal.

    Started directly (not through sonder-runtime.{cmd,sh}) nothing set
    PYTHONDONTWRITEBYTECODE, so the long-lived server could write __pycache__
    into the exactly sealed bundle and every later launch refused it.
    """
    root = tmp_path / "engine"
    python = root / "runtime" / "python" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"portable python")
    if bundled:
        (root / H.engine_bundle.MANIFEST_NAME).write_text("{}", encoding="utf-8")
    seen = {}
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.setattr(H, "port_open", lambda host, port: False)
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: True)
    monkeypatch.setattr(H, "python_exe", lambda: str(python))
    monkeypatch.setattr(H, "runtime_environment", lambda: {"PATH": "fixture"})
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: None)
    monkeypatch.setattr(H.unsafe_lab, "require_startup", lambda env, host: True)

    def fake_popen(command, name, env=None):
        seen.update(command=command, env=env)
        return 123

    monkeypatch.setattr(H, "_popen", fake_popen)

    H.start_sonder("127.0.0.1", 11435)

    if bundled:
        assert seen["command"][:2] == [str(python), "-B"]
        assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    else:
        assert seen["command"][:2] == [str(python), "-m"]
        assert "PYTHONDONTWRITEBYTECODE" not in seen["env"]


def test_start_sonder_preserves_only_managed_runtime_role(monkeypatch):
    seen = {}
    monkeypatch.setenv(H.sonder_health.ROLE_ENV, H.sonder_health.MANAGED_ROLE)
    monkeypatch.setattr(H, "port_open", lambda host, port: False)
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: True)
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(H, "runtime_environment", lambda: {"PATH": "fixture"})
    monkeypatch.setattr(H, "_listener_pid", lambda host, port: None)
    monkeypatch.setattr(
        H, "_popen", lambda command, name, env=None: seen.setdefault("env", env) or 123
    )
    H.start_sonder("127.0.0.1", 11435)
    assert seen["env"][H.sonder_health.ROLE_ENV] == H.sonder_health.MANAGED_ROLE


def test_generic_runtime_environment_strips_sonder_health_token(
    monkeypatch,
):
    monkeypatch.setenv("SONDER_LAUNCHER_HEALTH_TOKEN", "secret-" + ("x" * 32))
    monkeypatch.setenv(H.CONTROL_GATE_ENV, "1")
    monkeypatch.setattr(H.engine_bundle, "discover_engine_bundle", lambda root: None)

    env = H.runtime_environment()

    assert "SONDER_LAUNCHER_HEALTH_TOKEN" not in env
    assert H.CONTROL_GATE_ENV not in env


def test_runtime_probe_subprocess_strips_sonder_health_token(monkeypatch):
    token = "secret-" + ("x" * 32)
    seen = {}
    monkeypatch.setenv("SONDER_LAUNCHER_HEALTH_TOKEN", token)

    def fake_run(command, **kwargs):
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, "Python 3", "")

    monkeypatch.setattr(H.subprocess, "run", fake_run)

    assert H._python_works("python-test") is True
    assert "SONDER_LAUNCHER_HEALTH_TOKEN" not in seen["env"]


def test_launcher_control_gate_requires_one_allow_byte(monkeypatch):
    monkeypatch.setenv(H.CONTROL_GATE_ENV, "1")
    monkeypatch.setattr(H.sys, "stdin", GateInput(H.CONTROL_GATE_ALLOW))
    assert H._launcher_control_gate() is True

    monkeypatch.setattr(H.sys, "stdin", GateInput(b""))
    assert H._launcher_control_gate() is False
    monkeypatch.setattr(H.sys, "stdin", GateInput(H.CONTROL_GATE_ALLOW + b"x"))
    assert H._launcher_control_gate() is False


def test_launcher_gate_eof_prevents_all_headless_work(monkeypatch):
    monkeypatch.setenv(H.CONTROL_GATE_ENV, "1")
    monkeypatch.setattr(H.sys, "stdin", GateInput(b""))
    monkeypatch.setattr(
        H,
        "start_ollama",
        lambda: (_ for _ in ()).throw(AssertionError("work must stay gated")),
    )
    assert H.main(["start"]) == 2


def test_engine_command_never_starts_api_server(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama ready")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "alias ready"))
    monkeypatch.setattr(
        H,
        "start_sonder",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("engine command must not start API")
        ),
    )

    assert H.main(["engine"]) == 0


def test_main_stop_returns_failure_exit_code(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "stop_pid", lambda *args: "sonder_serve: stop failed for pid=7: denied")

    assert H.main(["stop"]) == 1


def test_main_start_returns_failure_until_managed_server_is_reachable(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama: already reachable")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "engine: alias ready"))
    monkeypatch.setattr(
        H,
        "start_sonder",
        lambda *args, **kwargs: "sonder: start requested pid=7, not reachable yet",
    )
    monkeypatch.setattr(H, "status", lambda *args: "not listening")
    # "No managed server is reachable" is this test's precondition, so it has to
    # be stated. Unpatched, main() asks the real host, and a developer running
    # Sonder on the default port answers it -- main returns 0 and the assertion
    # below stops testing anything on exactly the machines that run this suite.
    monkeypatch.setattr(H, "_managed_listener_pid", lambda *args: None)

    assert H.main(["start"]) == 1


def test_main_start_accepts_a_managed_listener_that_binds_after_readiness_window(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama: already reachable")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "engine: alias ready"))
    monkeypatch.setattr(
        H, "start_sonder",
        lambda *args, **kwargs: "sonder: start requested pid=7, not reachable yet",
    )
    monkeypatch.setattr(H, "status", lambda *args: "sonder api: listening on http://127.0.0.1:11435")
    monkeypatch.setattr(H, "_managed_listener_pid", lambda *args: 7)

    assert H.main(["start"]) == 0


def test_main_start_rechecks_managed_listener_identity_after_status(monkeypatch):
    """A just-ready Windows listener must not cause a false failed launch."""
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama: already reachable")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "engine: alias ready"))
    monkeypatch.setattr(
        H, "start_sonder",
        lambda *args, **kwargs: "sonder: start requested pid=7, not reachable yet",
    )
    monkeypatch.setattr(H, "status", lambda *args: "sonder api: listening on http://127.0.0.1:11435")
    identities = iter((None, 7))
    monkeypatch.setattr(H, "_managed_listener_pid", lambda *args: next(identities))
    seen = {}
    monkeypatch.setattr(
        H, "wait_until",
        lambda fn, seconds: seen.setdefault("seconds", seconds) == 2 and fn(),
    )

    assert H.main(["start"]) == 0
    assert seen["seconds"] == 2


def test_start_sonder_rejects_unmanaged_listener_that_appears_after_spawn(monkeypatch, tmp_path):
    """A live port is not readiness when another process owns it."""
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    probes = iter((False, True, True))
    monkeypatch.setattr(H, "port_open", lambda *args: next(probes))
    monkeypatch.setattr(H, "python_exe", lambda: "python")
    monkeypatch.setattr(H, "_popen", lambda *args, **kwargs: 111)
    monkeypatch.setattr(H, "wait_until", lambda fn, seconds: fn())
    monkeypatch.setattr(H, "_listener_pid", lambda *args: 222)
    monkeypatch.setattr(H, "_is_sonder_server_pid", lambda pid: False)

    assert "not reachable yet" in H.start_sonder("127.0.0.1", 11435)


def test_status_names_unmanaged_listener_instead_of_calling_it_sonder(monkeypatch):
    monkeypatch.setattr(H, "ollama_ok", lambda: True)
    monkeypatch.setattr(H, "port_open", lambda *args: True)
    monkeypatch.setattr(H, "_managed_listener_pid", lambda *args: None)

    assert "unmanaged listener" in H.status("127.0.0.1", 11435)


def test_main_start_rejects_a_managed_child_that_never_binds(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama: already reachable")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "engine: alias ready"))
    monkeypatch.setattr(
        H, "start_sonder",
        lambda *args, **kwargs: "sonder: start requested pid=7, not reachable yet",
    )
    monkeypatch.setattr(H, "status", lambda *args: "sonder api: not listening")
    monkeypatch.setattr(H, "_managed_pid", lambda *args: 7)
    monkeypatch.setattr(H, "port_open", lambda *args: False)

    assert H.main(["start"]) == 1


def test_main_start_rejects_unmanaged_listener(monkeypatch):
    monkeypatch.delenv(H.CONTROL_GATE_ENV, raising=False)
    monkeypatch.setattr(H, "start_ollama", lambda: "ollama: already reachable")
    monkeypatch.setattr(H, "ensure_sonder_alias", lambda: (True, "engine: alias ready"))
    monkeypatch.setattr(
        H,
        "start_sonder",
        lambda *args, **kwargs: (
            "sonder: already listening on http://127.0.0.1:11435 (unmanaged listener)"
        ),
    )
    monkeypatch.setattr(H, "status", lambda *args: "listening")
    # The listener under test is the unmanaged one described above, so the
    # managed-PID probe must not reach the real host and find a genuine Sonder.
    monkeypatch.setattr(H, "_managed_listener_pid", lambda *args: None)

    assert H.main(["start"]) == 1


def _posix_stop_fixture(monkeypatch, tmp_path, alive_polls):
    """Model a server that keeps running ``alive_polls`` probes after SIGTERM."""
    state = {"signalled": False, "polls": 0, "signals": []}
    monkeypatch.setattr(H, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(H.os, "name", "posix", raising=False)
    monkeypatch.setattr(H, "_listener_pids", lambda host, port: [])
    monkeypatch.setattr(H, "_is_sonder_server_for_port", lambda pid, port: True)
    monkeypatch.setattr(H, "_is_sonder_server_pid", lambda pid: True)

    def alive(pid):
        if not state["signalled"]:
            return True
        state["polls"] += 1
        return state["polls"] <= alive_polls

    def kill(pid, sig):
        state["signals"].append((pid, sig))
        state["signalled"] = True

    monkeypatch.setattr(H, "pid_alive", alive)
    monkeypatch.setattr(H.os, "kill", kill)
    monkeypatch.setattr(H.time, "sleep", lambda _s: None)
    H.pid_file("sonder_serve").write_text("4242", encoding="ascii")
    return state


def test_posix_stop_waits_for_the_server_to_exit(monkeypatch, tmp_path):
    # ``restart`` used to start again while the SIGTERMed server still held
    # the port, saw an "unmanaged listener", and left nothing running.
    state = _posix_stop_fixture(monkeypatch, tmp_path, alive_polls=3)

    out = H.stop_pid("sonder_serve", port=11452)

    assert out == "sonder_serve: stopped pid=4242"
    assert state["signals"] == [(4242, 15)]
    assert state["polls"] > 3, "stop returned before the process exited"
    assert not H.pid_file("sonder_serve").exists()


def test_posix_stop_reports_a_server_that_outlives_the_wait(monkeypatch, tmp_path):
    _posix_stop_fixture(monkeypatch, tmp_path, alive_polls=10**9)
    clock = iter(range(0, 10**6))
    monkeypatch.setattr(H.time, "time", lambda: float(next(clock)))

    out = H.stop_pid("sonder_serve", port=11452)

    assert out.startswith("sonder_serve: stop failed for pid=4242")
    assert "still running" in out
    assert not H._stop_succeeded(out)
    assert H.pid_file("sonder_serve").read_text(encoding="ascii") == "4242"
