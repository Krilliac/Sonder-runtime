"""Phase 0 (D8 host backend): opt-in run limits for run_code.

limits=None keeps today's behaviour exactly. With RunLimits the child runs
in a Job Object with a process cap and a job memory cap (fail closed if they
cannot be set); on Linux with a usable systemd manager in a transient scope
with MemoryMax / MemorySwapMax=0 / TasksMax for the whole tree, torn down
with SIGKILL; elsewhere on POSIX under RLIMIT_NPROC/AS/FSIZE exactly as
before; Python with -I; and with bounded output that kills the child past a
total byte threshold.
"""
import dataclasses
import errno
import os
import shutil
import subprocess
import sys
import time

import pytest

import code_runner

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows Job Object limits")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX resource limits")
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux-only limits",
)


def _scope_support():
    if not sys.platform.startswith("linux"):
        return code_runner._ScopeSupport(False, "not Linux")
    return code_runner._linux_scope_support()


scope_only = pytest.mark.skipif(
    not _scope_support().available,
    reason="no usable systemd scope on this host: %s" % _scope_support().detail,
)
_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")


@pytest.fixture(autouse=True)
def _without_the_runner_unit(monkeypatch):
    """These tests pin the scope and rlimit paths: a host with sonder-run.socket
    enabled must not divert them (tests/test_code_runner_runner_unit.py covers it)."""
    monkeypatch.setattr(code_runner, "_open_runner", lambda limits: None)


def test_run_limits_defaults_match_the_design():
    limits = code_runner.RunLimits()
    assert limits.process_limit == 16
    assert limits.job_memory_bytes == 512 * 1024 * 1024
    assert limits.isolated_python is True
    assert limits.capture_bytes_per_stream == 64 * 1024
    assert limits.kill_after_total_bytes == 8 * 1024 * 1024
    assert limits.task_limit is None
    assert limits.effective_task_limit == 128
    assert limits.cpu_quota_percent == 200
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.process_limit = 99
    with pytest.raises(ValueError):
        code_runner.RunLimits(process_limit=0)


def test_task_limit_is_derived_from_process_limit_or_set_explicitly():
    assert code_runner.RunLimits(process_limit=4).effective_task_limit == 128
    assert code_runner.RunLimits(process_limit=32).effective_task_limit == 256
    assert code_runner.RunLimits(task_limit=8).effective_task_limit == 8
    with pytest.raises(ValueError, match="cpu_quota_percent"):
        code_runner.RunLimits(cpu_quota_percent=0)
    for bad in (0, -1, True, 2.0, "8"):
        with pytest.raises(ValueError, match="task_limit"):
            code_runner.RunLimits(task_limit=bad)


def _capture_cmd(monkeypatch):
    seen = {}

    def fake_run_process(cmd, cwd, stdin, timeout, language, limits=None):
        seen["cmd"] = cmd
        seen["limits"] = limits
        return code_runner._error_result(language, cwd, timeout, "")

    monkeypatch.setattr(code_runner, "_run_process", fake_run_process)
    return seen


def test_python_runs_isolated_only_with_limits(monkeypatch):
    seen = _capture_cmd(monkeypatch)

    code_runner.run_code("print(1)", limits=code_runner.RunLimits())
    assert seen["cmd"][:4] == [sys.executable, "-I", "-X", "utf8"]
    assert isinstance(seen["limits"], code_runner.RunLimits)

    code_runner.run_code("print(1)")
    assert "-I" not in seen["cmd"]
    assert seen["limits"] is None


def test_limited_run_preserves_utf8_output():
    out = code_runner.run_code(
        'import sys\nprint("🎲 café", sys.flags.isolated)\n',
        limits=code_runner.RunLimits(),
    )
    assert out["ok"] is True, out
    assert "🎲 café 1" in out["stdout"]


def test_isolation_can_be_turned_off_explicitly(monkeypatch):
    seen = _capture_cmd(monkeypatch)
    code_runner.run_code("print(1)", limits=code_runner.RunLimits(isolated_python=False))
    assert "-I" not in seen["cmd"]


def test_output_flood_past_the_kill_threshold_kills_the_child(tmp_path):
    limits = code_runner.RunLimits(kill_after_total_bytes=1024 * 1024)
    source = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n"

    out = code_runner.run_code(source, timeout=30, limits=limits)

    assert out["ok"] is False
    assert "output exceeded" in out["error"]
    assert "killed" in out["error"]
    assert len(out["stdout"]) <= code_runner.MAX_OUTPUT_CHARS


def test_limited_run_still_returns_normal_output():
    out = code_runner.run_code(
        "import sys\nprint('hello', sys.flags.isolated)\n", limits=code_runner.RunLimits(),
    )
    assert out["ok"] is True, out
    assert out["stdout"].strip() == "hello 1"


@windows_only
def test_process_limit_stops_a_fork_flood():
    source = (
        "import subprocess, sys\n"
        "started = 0\n"
        "for _ in range(40):\n"
        "    try:\n"
        "        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'],\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
        "                         stderr=subprocess.DEVNULL)\n"
        "    except OSError:\n"
        "        break\n"
        "    started += 1\n"
        "print('started', started)\n"
    )
    out = code_runner.run_code(source, timeout=60, limits=code_runner.RunLimits())

    assert out["ok"] is True, out
    started = int(out["stdout"].split()[-1])
    assert started < 16


@windows_only
def test_job_memory_limit_stops_a_one_gib_allocation():
    out = code_runner.run_code(
        "data = bytearray(1024 ** 3)\nprint('allocated', len(data))\n",
        timeout=60, limits=code_runner.RunLimits(),
    )
    assert out["ok"] is False
    assert "allocated" not in out["stdout"]
    assert "MemoryError" in out["stderr"]


@windows_only
def test_without_limits_the_same_allocation_is_not_capped():
    # Control for the test above: the cap comes from RunLimits, not the host.
    out = code_runner.run_code(
        "data = bytearray(1024 ** 3)\nprint('allocated', len(data))\n", timeout=60,
    )
    assert out["ok"] is True, out


def test_limits_fail_closed_when_the_job_cannot_be_configured(monkeypatch, tmp_path):
    events = []

    class Proc:
        pid = 99
        returncode = None
        stdin = stdout = stderr = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            events.append("wait")
            self.returncode = 1
            return 1

        def kill(self):
            events.append("kill")

    def fake_popen(cmd, **kwargs):
        events.append(("spawn", kwargs.get("creationflags", 0)))
        return Proc()

    monkeypatch.setattr(code_runner.os, "name", "nt", raising=False)
    monkeypatch.setattr(code_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(code_runner, "_attach_windows_job", lambda proc, **kwargs: None)
    monkeypatch.setattr(code_runner, "_terminate_process_tree", lambda proc: events.append("terminate"))
    monkeypatch.setattr(
        code_runner, "_resume_windows_process", lambda proc: events.append("resume"),
    )

    out = code_runner._run_process(
        [sys.executable, "-c", "pass"], str(tmp_path), "", 10, "python",
        limits=code_runner.RunLimits(),
    )

    assert out["ok"] is False
    assert "limits" in out["error"]
    assert out["limits_mechanism"] == "windows_job"
    spawn = events[0]
    assert spawn[0] == "spawn" and spawn[1] & 0x00000004  # CREATE_SUSPENDED
    assert "resume" not in events
    assert "terminate" in events


def test_windows_job_requests_process_and_memory_limits(monkeypatch):
    seen = {}

    def fake_attach(proc, **kwargs):
        seen.update(kwargs)
        return None

    monkeypatch.setattr(code_runner, "_attach_windows_job", fake_attach)
    code_runner._limited_windows_job(object(), code_runner.RunLimits())
    assert seen == {"active_process_limit": 16, "job_memory_bytes": 512 * 1024 * 1024}


class _FakeResource:
    RLIMIT_NPROC = 6
    RLIMIT_AS = 9
    RLIMIT_FSIZE = 1
    RLIMIT_STACK = 3
    RLIM_INFINITY = -1

    def __init__(self, hard, soft=None):
        self.hard = hard
        self.soft = soft or {}
        self.calls = []

    def getrlimit(self, which):
        hard = self.hard.get(which, -1)
        return (self.soft.get(which, hard), hard)

    def setrlimit(self, which, pair):
        self.calls.append((which, pair))


# --- fallback: exactly the origin/main rlimit plan -------------------------


def test_posix_preexec_sets_nproc_as_and_fsize():
    fake = _FakeResource({})
    limits = code_runner.RunLimits()
    apply = code_runner._posix_limit_preexec(limits, resource_module=fake)

    assert fake.calls == []  # nothing happens until the child runs it
    apply()

    assert fake.calls == [
        (fake.RLIMIT_NPROC, (16, 16)),
        (fake.RLIMIT_AS, (limits.job_memory_bytes,) * 2),
        (fake.RLIMIT_FSIZE, (limits.file_size_bytes,) * 2),
    ]


def test_posix_preexec_never_raises_a_lower_hard_limit():
    fake = _FakeResource({_FakeResource.RLIMIT_NPROC: 8})
    code_runner._posix_limit_preexec(code_runner.RunLimits(), resource_module=fake)()
    assert fake.calls[0] == (fake.RLIMIT_NPROC, (8, 8))


def test_posix_preexec_fails_closed_without_the_resource():
    class Missing(_FakeResource):
        RLIMIT_NPROC = None

    with pytest.raises(OSError, match="RLIMIT_NPROC"):
        code_runner._posix_limit_preexec(code_runner.RunLimits(), resource_module=Missing({}))


def _play_shim(kwargs):
    """Do what the scope shim does: write its byte to the passed pipe."""
    if kwargs.get("pass_fds"):
        os.write(kwargs["pass_fds"][0], b"x")


def _spawn_spy(monkeypatch, mechanism, *, scope_starts=True, returncode=0, stderr=b""):
    """Run _run_process against a fake Popen; return what it was given.

    For a scope run the fake plays the shim: it writes the start byte
    unless ``scope_starts`` is False (systemd-run failed).
    """
    seen = {}

    class Proc:
        pid = 4242

    Proc.returncode = returncode

    def fake_popen(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        if scope_starts:
            _play_shim(kwargs)
        return Proc()

    monkeypatch.setattr(code_runner.os, "name", "posix", raising=False)
    monkeypatch.setattr(code_runner, "_limits_mechanism", lambda: mechanism)
    monkeypatch.setattr(code_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(code_runner, "_attach_windows_job", lambda proc, **kwargs: None)
    monkeypatch.setattr(
        code_runner, "_collect_output", lambda proc, data, timeout, **kw: (b"", stderr, None),
    )
    return seen


def test_without_a_scope_the_run_uses_exactly_the_old_rlimit_plan(monkeypatch, tmp_path):
    seen = _spawn_spy(monkeypatch, "rlimit")
    plans = []
    monkeypatch.setattr(
        code_runner, "_posix_limit_preexec", lambda limits: plans.append(limits) or "old-plan",
    )
    monkeypatch.setattr(
        code_runner, "_posix_scope_preexec",
        lambda limits: pytest.fail("the scope plan must not be used without a scope"),
    )
    cmd = [sys.executable, "-c", "pass"]

    out = code_runner._run_process(
        cmd, str(tmp_path), "", 10, "python", limits=code_runner.RunLimits(),
    )

    assert out["limits_mechanism"] == "rlimit"
    assert seen["cmd"] == cmd  # no systemd-run wrapper
    assert seen["kwargs"]["preexec_fn"] == "old-plan"
    assert plans == [code_runner.RunLimits()]


def test_mechanism_follows_the_scope_probe(monkeypatch):
    monkeypatch.setattr(code_runner.os, "name", "posix", raising=False)
    monkeypatch.setattr(
        code_runner, "_linux_scope_support",
        lambda: code_runner._ScopeSupport(False, "forced off"),
    )
    assert code_runner._limits_mechanism() == "rlimit"
    monkeypatch.setattr(
        code_runner, "_linux_scope_support",
        lambda: code_runner._ScopeSupport(True, "forced on"),
    )
    assert code_runner._limits_mechanism() == "systemd_scope"
    monkeypatch.setattr(code_runner.os, "name", "nt", raising=False)
    assert code_runner._limits_mechanism() == "windows_job"


def test_runs_without_limits_report_no_mechanism(monkeypatch, tmp_path):
    seen = _spawn_spy(monkeypatch, "systemd_scope")
    out = code_runner._run_process([sys.executable, "-c", "pass"], str(tmp_path), "", 10, "python")
    assert "limits_mechanism" not in out
    assert "preexec_fn" not in seen["kwargs"]


# --- scope path: wiring ----------------------------------------------------

_SUPPORT = code_runner._ScopeSupport(
    True, "test", systemd_run="/usr/bin/systemd-run", systemctl="/usr/bin/systemctl",
    shim_python="/usr/bin/python3", user_scope=True,
    bus_address="unix:path=/run/user/1000/bus", cpu_quota=True,
)


def _argv(support, argv, *, cpu=200, marker=17, stem="sonder-run-x"):
    return code_runner._scope_argv(
        support, stem, argv, memory_bytes=1234, task_limit=56,
        runtime_max_seconds=40, marker_fd=marker, cpu_quota_percent=cpu,
    )


def test_scope_argv_bounds_the_tree_and_strips_the_bus():
    assert _argv(_SUPPORT, ["/bin/node", "a.js"]) == [
        "/usr/bin/systemd-run", "--user", "--no-ask-password", "--scope", "--quiet",
        "--collect", "--unit=sonder-run-x", "--property=MemoryMax=1234",
        "--property=MemorySwapMax=0", "--property=TasksMax=56",
        "--property=RuntimeMaxSec=40", "--property=CPUQuota=200%", "--",
        "/usr/bin/python3", "-I", "-S", "-c", code_runner._SCOPE_SHIM_SOURCE, "17",
        "/bin/node", "a.js",
    ]
    system = dataclasses.replace(_SUPPORT, user_scope=False)
    assert "--user" not in _argv(system, ["/x"])
    assert not any("CPUQuota" in arg for arg in _argv(_SUPPORT, ["/x"], cpu=None))


def test_scope_marker_tells_a_started_scope_from_a_wrapper_failure():
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"x")
    os.close(write_fd)
    assert code_runner._scope_marker_seen(read_fd) is True
    read_fd, write_fd = os.pipe()
    os.close(write_fd)  # systemd-run exited without exec'ing the shim
    assert code_runner._scope_marker_seen(read_fd) is False
    read_fd, write_fd = os.pipe()
    try:
        assert code_runner._scope_marker_seen(read_fd) is False  # never blocks
    finally:
        os.close(write_fd)


@posix_only
def test_scope_shim_signals_closes_its_fd_and_strips_the_bus(tmp_path):
    # Run the real shim (no systemd): it writes the byte, closes the fd
    # before exec, and the target sees neither the fd nor the bus address.
    read_fd, write_fd = os.pipe()
    target = [sys.executable, "-c", (
        "import os; fds = ','.join(sorted(os.listdir('/proc/self/fd'), key=int)) "
        "if os.path.isdir('/proc/self/fd') else 'nofd'; "
        "print(fds, 'DBUS_SESSION_BUS_ADDRESS' in os.environ, "
        "'INVOCATION_ID' in os.environ, os.environ.get('KEEP'))"
    )]
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-S", "-c", code_runner._SCOPE_SHIM_SOURCE,
             str(write_fd), *target],
            pass_fds=(write_fd,), capture_output=True, text=True, timeout=30,
            env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": "x", "INVOCATION_ID": "y",
                 "KEEP": "kept"},
        )
    finally:
        os.close(write_fd)
    assert code_runner._scope_marker_seen(read_fd) is True
    assert done.returncode == 0, done
    fds, has_bus, has_invocation, kept = done.stdout.split()
    assert (has_bus, has_invocation, kept) == ("False", "False", "kept")
    if fds != "nofd":  # macOS has no /proc
        # stdio plus the descriptor listdir itself opened: the marker's
        # write end did not reach the target.
        assert fds == "0,1,2,3", fds


def test_scope_run_wraps_the_command_and_always_stops_the_scope(monkeypatch, tmp_path):
    seen = _spawn_spy(monkeypatch, "systemd_scope")
    stopped = []
    monkeypatch.setattr(code_runner, "_linux_scope_support", lambda: _SUPPORT)
    monkeypatch.setattr(code_runner, "_scope_unit_stem", lambda: "sonder-run-test")
    monkeypatch.setattr(code_runner, "_posix_scope_preexec", lambda limits: "scope-plan")
    monkeypatch.setattr(
        code_runner, "_posix_limit_preexec",
        lambda limits: pytest.fail("the old rlimit plan must not be used in a scope"),
    )
    monkeypatch.setattr(code_runner, "_scope_token", lambda support, stem: ("token", stem))
    monkeypatch.setattr(code_runner, "_stop_scope", stopped.append)
    monkeypatch.setattr(
        code_runner.shutil, "which",
        lambda name, path=None: "/opt/node/bin/node" if name == "node" else None,
    )
    limits = code_runner.RunLimits(task_limit=99)

    out = code_runner._run_process(
        ["node", "snippet.js"], str(tmp_path), "", 10, "javascript", limits=limits,
    )

    assert out["limits_mechanism"] == "systemd_scope"
    assert out["ok"] is True, out
    marker = seen["kwargs"]["pass_fds"][0]
    assert seen["cmd"] == code_runner._scope_argv(
        _SUPPORT, "sonder-run-test", ["/opt/node/bin/node", "snippet.js"],
        memory_bytes=limits.job_memory_bytes, task_limit=99,
        runtime_max_seconds=10 + 30, marker_fd=marker, cpu_quota_percent=200,
    )
    assert seen["kwargs"]["preexec_fn"] == "scope-plan"
    assert seen["kwargs"]["start_new_session"] is True
    assert seen["kwargs"]["env"]["DBUS_SESSION_BUS_ADDRESS"] == _SUPPORT.bus_address
    assert stopped == [("token", "sonder-run-test")]


def _scope_spy(monkeypatch, **spy):
    seen = _spawn_spy(monkeypatch, "systemd_scope", **spy)
    monkeypatch.setattr(code_runner, "_linux_scope_support", lambda: _SUPPORT)
    monkeypatch.setattr(code_runner, "_posix_scope_preexec", lambda limits: None)
    monkeypatch.setattr(code_runner, "_scope_token", lambda support, stem: stem)
    monkeypatch.setattr(code_runner, "_stop_scope", lambda token: None)
    monkeypatch.setattr(code_runner.shutil, "which", lambda name, path=None: "/usr/bin/" + name)
    return seen


def test_scope_without_cpu_controller_omits_the_quota(monkeypatch, tmp_path):
    seen = _scope_spy(monkeypatch)
    monkeypatch.setattr(
        code_runner, "_linux_scope_support",
        lambda: dataclasses.replace(_SUPPORT, cpu_quota=False),
    )
    code_runner._run_process(
        ["node", "a.js"], str(tmp_path), "", 10, "javascript", limits=code_runner.RunLimits(),
    )
    assert not any("CPUQuota" in arg for arg in seen["cmd"])


def test_wrapper_failure_refuses_the_run_and_resets_the_probe(monkeypatch, tmp_path):
    # systemd-run exits 1 before exec'ing the shim: no start byte. The
    # result must not look like the target's own exit status 1. Teardown
    # still runs: the signal only labels the run.
    _scope_spy(
        monkeypatch, scope_starts=False, returncode=1,
        stderr=b"Failed to connect to bus: No such file or directory\n",
    )
    resets = []
    stopped = []
    monkeypatch.setattr(code_runner, "_reset_scope_support", lambda: resets.append(1))
    monkeypatch.setattr(code_runner, "_stop_scope", stopped.append)

    out = code_runner._run_process(
        ["node", "a.js"], str(tmp_path), "", 10, "javascript", limits=code_runner.RunLimits(),
    )

    assert out["ok"] is False
    assert out["returncode"] is None
    assert out["limits_mechanism"] == "systemd_scope"
    assert out["error"].startswith("could not apply run limits (systemd scope did not start)")
    assert "Failed to connect to bus" in out["error"]
    assert resets == [1]
    assert len(stopped) == 1


def test_target_exit_one_after_the_scope_started_is_an_ordinary_result(monkeypatch, tmp_path):
    # Even a target that prints systemd-run's failure text is labelled by
    # the shim's byte, which it cannot reach, not by its output.
    _scope_spy(
        monkeypatch, scope_starts=True, returncode=1,
        stderr=b"Failed to start transient scope unit: forged\n",
    )
    stopped = []
    monkeypatch.setattr(code_runner, "_stop_scope", stopped.append)
    monkeypatch.setattr(
        code_runner, "_reset_scope_support", lambda: pytest.fail("the probe must stay cached"),
    )
    out = code_runner._run_process(
        ["node", "a.js"], str(tmp_path), "", 10, "javascript", limits=code_runner.RunLimits(),
    )
    assert out["ok"] is False
    assert out["returncode"] == 1
    assert "could not apply" not in (out.get("error") or "")
    assert len(stopped) == 1


def test_wrapper_failure_makes_the_next_run_probe_again(monkeypatch, tmp_path):
    seen = _spawn_spy(monkeypatch, "systemd_scope", scope_starts=False, returncode=1)
    monkeypatch.setattr(code_runner, "_SCOPE_SUPPORT", None)
    probes = []

    def probe():
        probes.append(1)
        return _SUPPORT

    monkeypatch.setattr(code_runner, "_probe_scope_support", probe)
    monkeypatch.setattr(code_runner, "_posix_scope_preexec", lambda limits: None)
    monkeypatch.setattr(code_runner, "_scope_token", lambda support, stem: stem)
    monkeypatch.setattr(code_runner, "_stop_scope", lambda token: None)
    monkeypatch.setattr(code_runner.shutil, "which", lambda name, path=None: "/usr/bin/" + name)
    limits = code_runner.RunLimits()

    code_runner._run_process(["node", "a.js"], str(tmp_path), "", 10, "javascript", limits=limits)
    assert probes == [1]
    assert code_runner._SCOPE_SUPPORT is None  # forgotten after the failure
    code_runner._run_process(["node", "a.js"], str(tmp_path), "", 10, "javascript", limits=limits)
    assert probes == [1, 1]
    assert "cmd" in seen


def test_scope_run_reports_a_missing_interpreter_cleanly(monkeypatch, tmp_path):
    seen = _spawn_spy(monkeypatch, "systemd_scope")
    monkeypatch.setattr(code_runner, "_linux_scope_support", lambda: _SUPPORT)
    monkeypatch.setattr(code_runner.shutil, "which", lambda name, path=None: None)

    out = code_runner._run_process(
        ["node", "snippet.js"], str(tmp_path), "", 10, "javascript",
        limits=code_runner.RunLimits(),
    )

    assert out["ok"] is False
    assert out["error"] == code_runner.SUPPORTED_LANGUAGES["javascript"]["missing"]
    assert "cmd" not in seen


def test_scope_preexec_pins_the_stack_and_keeps_fsize():
    limits = code_runner.RunLimits()
    stack = _FakeResource.RLIMIT_STACK
    fake = _FakeResource({}, soft={stack: 8 * 1024 * 1024})
    code_runner._posix_scope_preexec(limits, resource_module=fake)()
    assert fake.calls == [
        (fake.RLIMIT_FSIZE, (limits.file_size_bytes,) * 2),
        (stack, (8 * 1024 * 1024,) * 2),
    ]
    # An unlimited soft stack stays as it is (the cgroup still bounds it).
    fake = _FakeResource({})
    code_runner._posix_scope_preexec(limits, resource_module=fake)()
    assert fake.calls == [(fake.RLIMIT_FSIZE, (limits.file_size_bytes,) * 2)]


# --- scope path: the once-per-process probe --------------------------------


@pytest.fixture
def probe_host(monkeypatch):
    """A fake Linux host whose probe scope prints ``host['stdout']``."""
    host = {"stdout": "", "returncode": 0, "runs": []}
    monkeypatch.setattr(code_runner, "_SCOPE_SUPPORT", None)
    monkeypatch.setattr(code_runner.sys, "platform", "linux")
    monkeypatch.setattr(code_runner.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(code_runner.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(code_runner, "_scope_unit_stem", lambda: "sonder-run-probe")
    monkeypatch.setattr(
        code_runner.shutil, "which",
        lambda name, path=None: {"systemd-run": "/usr/bin/systemd-run",
                                 "systemctl": "/usr/bin/systemctl"}.get(name, "/usr/bin/" + name),
    )
    monkeypatch.setattr(code_runner.os.path, "isabs", lambda path: path.startswith("/"))
    real_exists = os.path.exists
    monkeypatch.setattr(
        code_runner.os.path, "exists",
        lambda path: path == "/run/user/1000/bus" or real_exists(path),
    )

    host["marker"] = True

    def fake_run(argv, **kwargs):
        host["runs"].append((argv, kwargs))
        if host["marker"]:
            _play_shim(kwargs)
        return subprocess.CompletedProcess(argv, host["returncode"], host["stdout"], "")

    monkeypatch.setattr(code_runner.subprocess, "run", fake_run)
    return host


_MEM = 64 * 1024 * 1024
_GOOD = "/user.slice/app.slice/sonder-run-probe.scope %d 7 0 1 150000:100000\n" % _MEM


def test_probe_accepts_a_scope_that_really_has_the_limits(probe_host):
    probe_host["stdout"] = _GOOD
    support = code_runner._linux_scope_support()
    assert support.available, support.detail
    assert support.user_scope and support.bus_address == "unix:path=/run/user/1000/bus"
    assert support.cpu_quota is True and "CPUQuota enforced" in support.detail
    argv, kwargs = probe_host["runs"][0]
    assert "--property=MemoryMax=%d" % (64 * 1024 * 1024) in argv
    assert "--property=TasksMax=7" in argv
    assert "--property=CPUQuota=150%" in argv
    assert "--property=RuntimeMaxSec=45" in argv
    assert kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    # Cached: a second lookup does not probe again; a reset does.
    code_runner._linux_scope_support()
    assert len(probe_host["runs"]) == 1
    code_runner._reset_scope_support()
    code_runner._linux_scope_support()
    assert len(probe_host["runs"]) == 2


@pytest.mark.parametrize("stdout, returncode, reason", [
    ("", 1, "probe failed"),
    ("/init.scope %d 7 0 1 max:100000\n" % _MEM, 0, "did not run in its scope"),
    ("/x/sonder-run-probe.scope max 7 0 1 max:100000\n", 0, "not enforced"),
    ("/x/sonder-run-probe.scope %d max 0 1 max:100000\n" % _MEM, 0, "not enforced"),
    ("/x/sonder-run-probe.scope %d 7 max 1 max:100000\n" % _MEM, 0, "swap"),
    ("/x/sonder-run-probe.scope %d 7 absent 1 max:100000\n" % _MEM, 0, "swap"),
])
def test_probe_rejects_a_scope_that_does_not_bound(probe_host, stdout, returncode, reason):
    probe_host["stdout"], probe_host["returncode"] = stdout, returncode
    support = code_runner._linux_scope_support()
    assert support.available is False
    assert reason in support.detail


def test_probe_accepts_no_swap_accounting_only_without_swap(probe_host):
    probe_host["stdout"] = "/x/sonder-run-probe.scope %d 7 absent 0 150000:100000\n" % _MEM
    assert code_runner._linux_scope_support().available


def test_probe_rejects_a_scope_whose_shim_never_ran(probe_host):
    probe_host["stdout"], probe_host["marker"] = _GOOD, False
    assert code_runner._linux_scope_support().available is False


@pytest.mark.parametrize("cpu_max", ["absent", "max:100000", "200000:100000"])
def test_probe_without_the_cpu_controller_keeps_the_scope_without_a_quota(probe_host, cpu_max):
    probe_host["stdout"] = _GOOD.replace("150000:100000", cpu_max)
    support = code_runner._linux_scope_support()
    assert support.available is True
    assert support.cpu_quota is False
    assert "CPU bounded only by the timeout" in support.detail


def test_probe_needs_linux_tools_and_a_user_bus(probe_host, monkeypatch):
    monkeypatch.setattr(code_runner.os.path, "exists", lambda path: False)
    assert "bus" in code_runner._probe_scope_support().detail
    monkeypatch.setattr(code_runner.shutil, "which", lambda name, path=None: None)
    assert "systemd-run" in code_runner._probe_scope_support().detail
    monkeypatch.setattr(code_runner.sys, "platform", "darwin")
    assert code_runner._probe_scope_support().available is False
    assert probe_host["runs"] == []


# --- real execution --------------------------------------------------------


@posix_only
def test_posix_child_runs_under_the_limits():
    source = (
        "import resource\n"
        "print(*(resource.getrlimit(getattr(resource, n))[0]\n"
        "        for n in ('RLIMIT_NPROC', 'RLIMIT_AS', 'RLIMIT_FSIZE', 'RLIMIT_STACK')),\n"
        "      resource.getrlimit(resource.RLIMIT_STACK)[1])\n"
    )
    limits = code_runner.RunLimits()
    out = code_runner.run_code(source, limits=limits)

    assert out["ok"] is True, out
    nproc, address_space, file_size, stack_soft, stack_hard = (
        int(v) for v in out["stdout"].split()
    )
    assert file_size <= limits.file_size_bytes
    if out["limits_mechanism"] == "systemd_scope":
        # The cgroup bounds tasks and memory; the stack cannot be raised.
        assert stack_hard == stack_soft or stack_soft == -1
    else:
        assert out["limits_mechanism"] == "rlimit"
        assert nproc <= limits.process_limit
        assert address_space <= limits.job_memory_bytes


@posix_only
def test_forced_fallback_child_gets_the_old_rlimits(monkeypatch):
    monkeypatch.setattr(
        code_runner, "_linux_scope_support",
        lambda: code_runner._ScopeSupport(False, "forced off"),
    )
    source = (
        "import resource\n"
        "print(*(resource.getrlimit(getattr(resource, n))[0]\n"
        "        for n in ('RLIMIT_NPROC', 'RLIMIT_AS', 'RLIMIT_FSIZE')))\n"
    )
    limits = code_runner.RunLimits()
    out = code_runner.run_code(source, limits=limits)

    assert out["ok"] is True, out
    assert out["limits_mechanism"] == "rlimit"
    nproc, address_space, file_size = (int(v) for v in out["stdout"].split())
    assert nproc <= limits.process_limit
    assert address_space <= limits.job_memory_bytes
    assert file_size <= limits.file_size_bytes


def _scope_run(source, timeout=30, limits=None, language="python"):
    out = code_runner.run_code(
        source, language=language, timeout=timeout, limits=limits or code_runner.RunLimits(),
    )
    assert out["limits_mechanism"] == "systemd_scope", out
    return out


@scope_only
def test_scope_runs_in_its_own_cgroup_with_the_limits():
    source = (
        "import os\n"
        "cg = open('/proc/self/cgroup').read().strip().split('::', 1)[-1]\n"
        "base = '/sys/fs/cgroup' + cg\n"
        "def read(n):\n"
        "    try:\n"
        "        return open(os.path.join(base, n)).read().strip().replace(' ', ':')\n"
        "    except OSError:\n"
        "        return 'absent'\n"
        "print(cg.rsplit('/', 1)[-1], *(read(n)\n"
        "      for n in ('memory.max', 'memory.swap.max', 'pids.max', 'cpu.max')),\n"
        "      'DBUS_SESSION_BUS_ADDRESS' in os.environ, sorted(os.listdir('/proc/self/fd')))\n"
    )
    out = _scope_run(source, limits=code_runner.RunLimits(task_limit=40, cpu_quota_percent=125))
    assert out["ok"] is True, out
    unit, memory_max, swap_max, pids_max, cpu_max, has_bus, fds = out["stdout"].split(None, 6)
    assert unit.startswith("sonder-run-") and unit.endswith(".scope")
    assert (memory_max, swap_max, pids_max) == (str(512 * 1024 * 1024), "0", "40")
    if code_runner._linux_scope_support().cpu_quota:
        assert cpu_max == "125000:100000"
    else:
        assert not cpu_max.startswith("125000")
    assert has_bus == "False"
    # No extra descriptor reaches the target: stdio plus the one listdir
    # itself opened.
    assert fds.strip() == "['0', '1', '2', '3']", fds


@scope_only
def test_a_scope_that_cannot_start_refuses_the_run_and_reprobes(monkeypatch):
    # A real systemd-run failure: the unit name is taken by a live scope, so
    # systemd-run exits 1 ("Unit ... was already loaded") without running the
    # target. It must not read as the target's own exit status 1. Teardown
    # is by unit name and unconditional, so the failed run also stops the
    # colliding scope: accepted, since real names carry 80 random bits and
    # only this forced collision can share one.
    import threading

    stem = "sonder-run-collide-%d" % os.getpid()
    monkeypatch.setattr(code_runner, "_scope_unit_stem", lambda: stem)
    holder = {}
    first = threading.Thread(target=lambda: holder.setdefault("out", code_runner.run_code(
        "import time\nprint('first', flush=True)\ntime.sleep(4)\n",
        timeout=30, limits=code_runner.RunLimits(),
    )))
    first.start()
    try:
        time.sleep(1.5)  # the first scope is up
        out = code_runner.run_code(
            "print('second ran')", timeout=30, limits=code_runner.RunLimits(),
        )
    finally:
        first.join(30)

    # The holder of the name started and was then stopped by the failed
    # run's teardown (or finished first on a slow host).
    assert holder["out"]["stdout"].strip() == "first", holder["out"]
    assert holder["out"]["returncode"] in (0, -9), holder["out"]
    assert out["ok"] is False
    assert out["returncode"] is None
    assert "second ran" not in out["stdout"]
    assert out["error"].startswith("could not apply run limits (systemd scope did not start)"), out
    assert "Failed to start transient scope unit" in out["error"], out
    assert code_runner._SCOPE_SUPPORT is None  # the next run probes again
    monkeypatch.undo()
    again = code_runner.run_code("print('ran')", timeout=30, limits=code_runner.RunLimits())
    assert again["ok"] is True and again["limits_mechanism"] == "systemd_scope", again


@scope_only
@_node
def test_node_starts_in_the_scope():
    # Under the old RLIMIT_AS = 512 MiB V8 aborted reserving its CodeRange,
    # and RLIMIT_NPROC = 16 (per uid) made uv_thread_create fail at startup.
    out = _scope_run("console.log(6*7)", language="javascript", timeout=60)
    assert out["ok"] is True, out
    assert out["stdout"].strip() == "42"


@scope_only
def test_threaded_python_starts_in_the_scope():
    source = (
        "import threading\n"
        "ts = [threading.Thread(target=lambda: None) for _ in range(16)]\n"
        "[t.start() for t in ts]; [t.join() for t in ts]\n"
        "print('threads', len(ts))\n"
    )
    out = _scope_run(source, timeout=60)
    assert out["ok"] is True, out
    assert out["stdout"].strip() == "threads 16"


@scope_only
def test_scope_stops_a_one_gib_shared_mapping():
    # mmap(-1, n) is MAP_SHARED|MAP_ANONYMOUS: shmem, which RLIMIT_DATA did
    # not count. The cgroup charges it, so the touch loop is OOM-killed.
    source = (
        "import mmap\n"
        "m = mmap.mmap(-1, 1 << 30)\n"
        "for i in range(0, 1 << 30, 4096):\n"
        "    m[i] = 1\n"
        "print('touched', len(m))\n"
    )
    out = _scope_run(source, timeout=60)
    assert out["ok"] is False, out
    assert "touched" not in out["stdout"]
    assert out["returncode"] == -9, out


@scope_only
def test_scope_stops_a_one_gib_heap_allocation():
    out = _scope_run("data = bytearray(1024 ** 3)\nprint('allocated', len(data))\n", timeout=60)
    assert out["ok"] is False
    assert "allocated" not in out["stdout"]


@scope_only
@_node
def test_scope_stops_a_one_gib_node_allocation():
    # Buffer.alloc gets lazily zeroed pages from calloc; the cgroup charges
    # pages when they are touched, so fill them.
    out = _scope_run(
        "const b = Buffer.alloc(1024 ** 3);\nb.fill(1);\nconsole.log('allocated', b.length);\n",
        language="javascript", timeout=60,
    )
    assert out["ok"] is False, out
    assert "allocated" not in out["stdout"]


@scope_only
def test_scope_stack_cannot_be_raised_and_deep_recursion_is_bounded():
    source = (
        "import resource, sys\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_STACK)\n"
        "try:\n"
        "    resource.setrlimit(resource.RLIMIT_STACK, (resource.RLIM_INFINITY,) * 2)\n"
        "    print('raised')\n"
        "except (ValueError, OSError):\n"
        "    print('refused', soft == hard)\n"
        "sys.stdout.flush()\n"
        "sys.setrecursionlimit(10 ** 9)\n"
        "def deep(n):\n"
        "    return deep(n + 1) + 1\n"
        "deep(0)\n"
        "print('recursed without bound')\n"
    )
    out = _scope_run(source, timeout=60)
    assert out["stdout"].splitlines()[0] == "refused True", out
    assert "recursed without bound" not in out["stdout"]
    assert out["ok"] is False


_FORK_FLOOD = (
    # Bounded on its own: at most 64 forks, each blocked on a pipe that
    # closes when the parent exits, so an unenforced cap cannot run away.
    "import os\n"
    "r, w = os.pipe()\n"
    "started, error = 0, None\n"
    "for _ in range(64):\n"
    "    try:\n"
    "        pid = os.fork()\n"
    "    except OSError as exc:\n"
    "        error = exc.errno\n"
    "        break\n"
    "    if pid == 0:\n"
    "        os.close(w)\n"
    "        os.read(r, 1)\n"
    "        os._exit(0)\n"
    "    started += 1\n"
    "os.close(w)\n"
    "print('started', started, 'errno', error)\n"
)


def _fork_flood(task_limit):
    out = _scope_run(_FORK_FLOOD, limits=code_runner.RunLimits(task_limit=task_limit))
    assert out["ok"] is True, out
    _label, started, _errno_label, error = out["stdout"].split()
    return int(started), error


@scope_only
def test_tasks_max_caps_a_fork_flood():
    # The child is one task of the scope, so 8 tasks leave room for 7 forks.
    assert _fork_flood(8) == (7, str(errno.EAGAIN))
    # The default budget is the tree's, not the uid's: all 64 forks fit.
    assert _fork_flood(None) == (64, "None")


def _gone(pid, within=5.0):
    deadline = time.monotonic() + within
    while True:
        try:
            with open("/proc/%d/stat" % pid) as handle:
                state = handle.read().rsplit(")", 1)[-1].split()[0]
        except OSError:
            return True
        if state == "Z":  # killed, waiting for its new parent to reap it
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@scope_only
def test_a_setsid_descendant_does_not_outlive_the_run_or_shrink_the_next():
    before = _fork_flood(8)
    source = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "                     start_new_session=True, stdin=subprocess.DEVNULL,\n"
        "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(p.pid)\n"
    )
    out = _scope_run(source)
    assert out["ok"] is True, out
    sleeper = int(out["stdout"].strip())
    try:
        assert _gone(sleeper), "setsid sleeper %d survived the scope teardown" % sleeper
    finally:
        if not _gone(sleeper, within=0):
            try:
                os.kill(sleeper, 9)
            except ProcessLookupError:
                pass
    assert _fork_flood(8) == before


_CPU_BURN = (
    # Four busy children for 1.5 s of wall time; prints their CPU seconds
    # per wall second (about 4 unbounded on a 4+ core host).
    "import os, time\n"
    "start = time.monotonic()\n"
    "pids = []\n"
    "for _ in range(4):\n"
    "    pid = os.fork()\n"
    "    if pid == 0:\n"
    "        end = time.monotonic() + 1.5\n"
    "        while time.monotonic() < end:\n"
    "            pass\n"
    "        os._exit(0)\n"
    "    pids.append(pid)\n"
    "cpu = 0.0\n"
    "for pid in pids:\n"
    "    _pid, _status, usage = os.wait4(pid, 0)\n"
    "    cpu += usage.ru_utime + usage.ru_stime\n"
    "print('%.2f' % (cpu / (time.monotonic() - start)))\n"
)


@scope_only
@pytest.mark.skipif(
    (os.cpu_count() or 1) < 4, reason="needs 4 cores to show a 200% quota",
)
def test_cpu_quota_holds_the_tree_to_two_cores():
    if not code_runner._linux_scope_support().cpu_quota:
        pytest.skip("cpu controller not applied: %s" % code_runner._linux_scope_support().detail)
    out = _scope_run(_CPU_BURN, timeout=30)
    assert out["ok"] is True, out
    # 200% = two cores' worth of CPU per wall second, plus scheduling slack.
    assert float(out["stdout"]) <= 2.4, out


@scope_only
def test_a_target_that_tampers_with_the_start_signal_is_still_torn_down():
    # The target leaves a setsid sleeper, then tries everything that could
    # have steered teardown: closes every inherited descriptor, deletes any
    # sonder-scope-* marker directory it can find (the earlier file marker),
    # prints systemd-run's failure text and exits 1. None of it may keep the
    # sleeper alive or turn the run into a "did not start" refusal.
    source = (
        "import glob, os, shutil, subprocess, sys, tempfile\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "                     start_new_session=True, stdin=subprocess.DEVNULL,\n"
        "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
        "os.closerange(3, 4096)\n"
        "for d in glob.glob(os.path.join(tempfile.gettempdir(), 'sonder-scope-*')):\n"
        "    shutil.rmtree(d, ignore_errors=True)\n"
        "sys.stderr.write('Failed to start transient scope unit: forged' + chr(10))\n"
        "sys.exit(1)\n"
    )
    out = _scope_run(source)
    assert out["returncode"] == 1, out
    assert "could not apply" not in (out.get("error") or ""), out
    sleeper = int(out["stdout"].strip())
    try:
        assert _gone(sleeper), "setsid sleeper %d survived a tampering target" % sleeper
    finally:
        if not _gone(sleeper, within=0):
            try:
                os.kill(sleeper, 9)
            except ProcessLookupError:
                pass
