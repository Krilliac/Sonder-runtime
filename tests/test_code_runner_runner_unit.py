"""The socket-activated runner unit (limits_mechanism "systemd_runner").

A RunLimits run on Linux first tries sonder-run.socket: one connection is one
sonder-run@<n>.service instance whose root-owned cgroup carries the limits.
The worker (run_worker.py) reports those limits before anything is sent; the
client uses it only when they are no looser than the run asked for, and
otherwise falls back to the scope or rlimit path. The end-to-end tests run the
real worker without systemd, over a socketpair, with the limits check
accepted by hand; the real-host test with installed units is separate.
"""
import errno
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import code_runner
from sonder_runtime.adapters.execution_tools import run_worker

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(socket, "send_fds"),
    reason="the runner unit is Linux-only (AF_UNIX + SCM_RIGHTS)",
)

_UNIT_CGROUP = "/sonder.slice/sonder-runs.slice/sonder-run@3-1234-998.service"
# What sonder-run@.service's defaults look like from inside the instance.
_UNIT_REPORT = {
    "cgroup": _UNIT_CGROUP,
    "memory_max": str(512 * 1024 * 1024),
    "swap_max": "0",
    "active_swaps": 1,
    "pids_max": "128",
    "cpu_max": "200000:100000",
}


def _report(**changes):
    return {**_UNIT_REPORT, **changes}


# --- limits check (pure) ---------------------------------------------------


def test_unit_defaults_bound_the_default_limits_with_cpu_enforced():
    ok, cpu, detail = code_runner._runner_limits_acceptable(_report(), code_runner.RunLimits())
    assert (ok, cpu) == (True, True), detail
    assert _UNIT_CGROUP in detail


def test_tighter_unit_limits_are_accepted():
    ok, _cpu, detail = code_runner._runner_limits_acceptable(
        _report(memory_max="1048576", pids_max="8"), code_runner.RunLimits(),
    )
    assert ok, detail


@pytest.mark.parametrize("changes", [
    {"memory_max": str(512 * 1024 * 1024 + 1)},
    {"memory_max": "max"},
    {"memory_max": "absent"},
    {"pids_max": "129"},
    {"pids_max": "max"},
    {"pids_max": "absent"},
    {"swap_max": "max"},
    {"swap_max": "1048576"},
    {"swap_max": "absent", "active_swaps": 1},
    {"swap_max": "absent", "active_swaps": True},
    {"swap_max": "absent", "active_swaps": "0"},
])
def test_looser_or_uncapped_limits_are_refused(changes):
    ok, cpu, detail = code_runner._runner_limits_acceptable(
        _report(**changes), code_runner.RunLimits(),
    )
    assert (ok, cpu) == (False, False)
    assert detail


def test_no_swap_accounting_is_fine_only_without_active_swap():
    ok, _cpu, detail = code_runner._runner_limits_acceptable(
        _report(swap_max="absent", active_swaps=0), code_runner.RunLimits(),
    )
    assert ok, detail


def test_limits_are_checked_against_the_run_not_the_defaults():
    tight = code_runner.RunLimits(job_memory_bytes=256 * 1024 * 1024, task_limit=64)
    ok, _cpu, detail = code_runner._runner_limits_acceptable(_report(), tight)
    assert not ok
    assert "memory.max" in detail
    ok, _cpu, detail = code_runner._runner_limits_acceptable(
        _report(memory_max=str(256 * 1024 * 1024)), tight,
    )
    assert not ok
    assert "pids.max" in detail


@pytest.mark.parametrize("cgroup", [
    "/user.slice/user-1000.slice/user@1000.service/app.slice/run-u12.scope",
    "/user.slice/user-1000.slice/user@1000.service/app.slice/sonder-run@x.service",
    "/system.slice/sonder-run@x.scope",
    "/evil/sonder-run@x.service/sub",
    "sonder-run@x.service",
    "/sonder-run@.service",
    "/../sonder-run@x.service",
    "/system.slice/./sonder-run@x.service",
    _UNIT_CGROUP + "\n",
    "/system.slice/sonder.service",
    "",
    None,
    7,
])
def test_only_a_runner_system_unit_cgroup_is_accepted(cgroup):
    ok, _cpu, _detail = code_runner._runner_limits_acceptable(
        _report(cgroup=cgroup), code_runner.RunLimits(),
    )
    assert ok is False


@pytest.mark.parametrize("cgroup", [
    "/system.slice/sonder-run@0-12-998.service",
    "/sonder-run@x.service",
    _UNIT_CGROUP,
])
def test_runner_cgroups_at_any_slice_depth_are_accepted(cgroup):
    ok, _cpu, detail = code_runner._runner_limits_acceptable(
        _report(cgroup=cgroup), code_runner.RunLimits(),
    )
    assert ok, detail


@pytest.mark.parametrize("value", [
    "", "-1", "1e9", " 536870912", "536870912 ", "5368_70912", 536870912, None,
    "５３６",  # fullwidth digits: str.isdigit() would accept them
    "9" * 21,
])
def test_malformed_values_are_refused(value):
    limits = code_runner.RunLimits()
    assert code_runner._runner_limits_acceptable(_report(memory_max=value), limits)[0] is False
    assert code_runner._runner_limits_acceptable(_report(pids_max=value), limits)[0] is False


@pytest.mark.parametrize("report", [None, [], "limits", 5])
def test_a_report_that_is_not_an_object_is_refused(report):
    assert code_runner._runner_limits_acceptable(report, code_runner.RunLimits())[0] is False


@pytest.mark.parametrize("cpu_max, enforced", [
    ("200000:100000", True),
    ("100000:100000", True),
    ("150000:50000", False),  # 300%
    ("200001:100000", False),
    ("max:100000", False),
    ("absent", False),
    ("200000:0", False),
    ("garbage", False),
    (None, False),
])
def test_cpu_never_refuses_and_counts_only_within_the_quota(cpu_max, enforced):
    ok, cpu, detail = code_runner._runner_limits_acceptable(
        _report(cpu_max=cpu_max), code_runner.RunLimits(),
    )
    assert ok, detail
    assert cpu is enforced
    assert ("CPUQuota enforced" in detail) is enforced


# --- choosing the mechanism -------------------------------------------------


def test_open_runner_needs_the_socket_and_never_connects_without_it(monkeypatch, tmp_path):
    monkeypatch.setattr(code_runner, "_runner_supported", lambda: True)
    monkeypatch.setattr(code_runner, "_runner_socket_path", lambda: str(tmp_path / "absent.sock"))
    monkeypatch.setattr(
        code_runner, "_connect_runner", lambda path: pytest.fail("must not connect"),
    )
    assert code_runner._open_runner(code_runner.RunLimits()) is None


def test_open_runner_is_linux_only(monkeypatch, tmp_path):
    present = tmp_path / "run.sock"
    present.write_text("")
    monkeypatch.setattr(code_runner, "_runner_supported", lambda: False)
    monkeypatch.setattr(code_runner, "_runner_socket_path", lambda: str(present))
    monkeypatch.setattr(
        code_runner, "_connect_runner", lambda path: pytest.fail("must not connect"),
    )
    assert code_runner._open_runner(code_runner.RunLimits()) is None


def test_socket_path_comes_from_the_environment_at_call_time(monkeypatch):
    monkeypatch.delenv("SONDER_RUNNER_SOCKET", raising=False)
    assert code_runner._runner_socket_path() == "/run/sonder/run.sock"
    monkeypatch.setenv("SONDER_RUNNER_SOCKET", "/tmp/elsewhere.sock")
    assert code_runner._runner_socket_path() == "/tmp/elsewhere.sock"


def test_without_the_socket_the_run_keeps_the_old_mechanism(monkeypatch, tmp_path):
    monkeypatch.setattr(code_runner, "_runner_supported", lambda: True)
    monkeypatch.setattr(code_runner, "_runner_socket_path", lambda: str(tmp_path / "absent.sock"))
    monkeypatch.setattr(code_runner.os, "name", "posix", raising=False)
    monkeypatch.setattr(code_runner, "_limits_mechanism", lambda: "rlimit")

    class Proc:
        pid = 4242
        returncode = 0

    seen = {}

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(code_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(code_runner, "_posix_limit_preexec", lambda limits: "old-plan")
    monkeypatch.setattr(code_runner, "_attach_windows_job", lambda proc, **kwargs: None)
    monkeypatch.setattr(
        code_runner, "_collect_output", lambda proc, data, timeout, **kw: (b"", b"", None),
    )
    cmd = [sys.executable, "-c", "pass"]
    out = code_runner._run_process(cmd, str(tmp_path), "", 10, "python", limits=code_runner.RunLimits())
    assert out["limits_mechanism"] == "rlimit"
    assert seen["cmd"] == cmd


def _refusal_messages(caplog):
    return [r.getMessage() for r in caplog.records if "systemd runner" in r.getMessage()]


def test_a_refusal_reason_is_logged_again_at_most_every_ten_minutes(monkeypatch, caplog):
    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_LOGGED", {})
    note = code_runner._note_runner_refusal
    with caplog.at_level("WARNING", logger=code_runner.__name__):
        note("memory.max 1 is looser", now=1000.0)
        note("memory.max 1 is looser", now=1000.0 + 599)
        note("pids.max 2 is looser", now=1000.0 + 599)
        note("memory.max 1 is looser", now=1000.0 + 601)
    assert _refusal_messages(caplog) == [
        "systemd runner not used, falling back: memory.max 1 is looser",
        "systemd runner not used, falling back: pids.max 2 is looser",
        "systemd runner not used, falling back: memory.max 1 is looser",
    ]


def test_the_refusal_log_remembers_a_bounded_number_of_reasons(monkeypatch, caplog):
    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_LOGGED", {})
    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_MAX", 3)
    with caplog.at_level("WARNING", logger=code_runner.__name__):
        for index in range(10):
            code_runner._note_runner_refusal("reason %d" % index, now=float(index))
    assert len(_refusal_messages(caplog)) == 10
    assert sorted(code_runner._RUNNER_REFUSALS_LOGGED) == ["reason 7", "reason 8", "reason 9"]


class _FakeSock:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_a_runner_socket_not_served_by_root_is_never_used(monkeypatch, tmp_path):
    present = tmp_path / "run.sock"
    present.write_text("")
    sock = _FakeSock()
    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_LOGGED", {})
    monkeypatch.setattr(code_runner, "_runner_supported", lambda: True)
    monkeypatch.setattr(code_runner, "_runner_socket_path", lambda: str(present))
    monkeypatch.setattr(code_runner, "_connect_runner", lambda path: sock)
    monkeypatch.setattr(code_runner, "_runner_peer_uid", lambda s: 1000)
    monkeypatch.setattr(
        code_runner, "_read_runner_hello",
        lambda s, seconds: pytest.fail("the hello of an untrusted listener must not be read"),
    )
    assert code_runner._open_runner(code_runner.RunLimits()) is None
    assert sock.closed is True
    assert any("uid 1000" in reason for reason in code_runner._RUNNER_REFUSALS_LOGGED)


@linux_only
def test_peer_uid_reads_the_listener_credentials():
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert code_runner._runner_peer_uid(ours) == os.getuid()
    finally:
        ours.close()
        theirs.close()


def test_a_worker_error_before_the_start_falls_back(monkeypatch, tmp_path):
    """The worker could not start the target, so it never ran: next mechanism."""
    events = []

    class Session:
        def start(self, argv, **kwargs):
            events.append("start")
            raise code_runner._RunnerFallback("could not start /opt/x/python: Permission denied")

        def close(self):
            events.append("close")

    class Proc:
        pid = 4242
        returncode = 0

    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_LOGGED", {})
    monkeypatch.setattr(code_runner.os, "name", "posix", raising=False)
    monkeypatch.setattr(code_runner, "_open_runner", lambda limits: Session())
    monkeypatch.setattr(code_runner, "_limits_mechanism", lambda: "rlimit")
    monkeypatch.setattr(code_runner.subprocess, "Popen", lambda cmd, **kw: events.append("popen") or Proc())
    monkeypatch.setattr(code_runner, "_posix_limit_preexec", lambda limits: "old-plan")
    monkeypatch.setattr(code_runner, "_attach_windows_job", lambda proc, **kwargs: None)
    monkeypatch.setattr(
        code_runner, "_collect_output", lambda proc, data, timeout, **kw: (b"ran", b"", None),
    )
    out = code_runner._run_process(
        [sys.executable, "-c", "pass"], str(tmp_path), "", 10, "python",
        limits=code_runner.RunLimits(),
    )
    assert out["limits_mechanism"] == "rlimit"
    assert out["ok"] is True
    assert events == ["start", "close", "popen"]
    assert any("Permission denied" in reason for reason in code_runner._RUNNER_REFUSALS_LOGGED)


def test_a_worker_error_reply_raises_fallback_not_refusal():
    session, worker = _session_pair()
    try:
        worker.sendall(b'{"error": "could not start /x: No such file or directory"}\n')
        with pytest.raises(code_runner._RunnerFallback, match="could not start"):
            session._wait_started(5)
    finally:
        worker.close()
        session.close()


def test_an_error_after_the_start_is_a_lost_worker_not_a_fallback():
    session, worker = _session_pair()
    try:
        worker.sendall(b'{"started": 77}\n{"error": "late"}\n')
        assert session._wait_started(5) == 77
        assert session.wait_exit(5, ["x"]) == -9
        assert session.lost is True
    finally:
        worker.close()
        session.close()


def test_target_home_is_the_per_instance_runtime_directory(monkeypatch):
    header = run_worker.parse_header(json.dumps(_header(env={"HOME": "/var/lib/sonder"})).encode())
    monkeypatch.setenv("RUNTIME_DIRECTORY", "/run/sonder-run/3-1234-998")
    env = run_worker._target_environment(header)
    assert env["HOME"] == env["XDG_CACHE_HOME"] == "/run/sonder-run/3-1234-998"
    monkeypatch.setenv("RUNTIME_DIRECTORY", "relative")
    assert run_worker._target_environment(header)["HOME"] == "/var/lib/sonder"
    monkeypatch.delenv("RUNTIME_DIRECTORY")
    monkeypatch.setenv("CACHE_DIRECTORY", "/var/cache/sonder-run")
    assert run_worker._target_environment(header) == {"HOME": "/var/lib/sonder"}


# --- server-side teardown of a runner cgroup -----------------------------------


def test_cgroup_kill_refuses_anything_but_a_runner_unit(tmp_path):
    for cgroup in ("/init.scope", "/system.slice/sonder.service", "", "/sonder-run@x.service/../x"):
        with pytest.raises(ValueError):
            run_worker.kill_cgroup_members(cgroup, cgroup_root=str(tmp_path))


def _fake_cgroup(tmp_path, pids, cgroup="/sonder.slice/sonder-runs.slice/sonder-run@7-1-998.service"):
    directory = tmp_path / cgroup.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cgroup.procs").write_text("".join("%d\n" % pid for pid in pids))
    return cgroup


def test_cgroup_kill_is_done_once_the_cgroup_is_empty(tmp_path):
    cgroup = _fake_cgroup(tmp_path, [])
    assert run_worker.kill_cgroup_members(cgroup, cgroup_root=str(tmp_path)) is True


def test_a_cgroup_that_is_already_gone_counts_as_emptied(tmp_path):
    # systemd removes the cgroup when the unit ends: cgroup.procs is ENOENT.
    assert run_worker.kill_cgroup_members(
        "/system.slice/sonder-run@9.service", cgroup_root=str(tmp_path), seconds=0.1,
    ) is True


def test_an_unreadable_procs_file_is_a_failure(tmp_path):
    cgroup = "/system.slice/sonder-run@9.service"
    (tmp_path / "system.slice" / "sonder-run@9.service" / "cgroup.procs").mkdir(parents=True)
    assert run_worker.kill_cgroup_members(cgroup, cgroup_root=str(tmp_path), seconds=0.1) is False
    garbage = _fake_cgroup(tmp_path, [], cgroup="/system.slice/sonder-run@10.service")
    (tmp_path / garbage.lstrip("/") / "cgroup.procs").write_text("not a pid\n")
    assert run_worker.kill_cgroup_members(garbage, cgroup_root=str(tmp_path), seconds=0.1) is False


@linux_only
def test_a_pid_that_cannot_be_pinned_is_never_signalled(tmp_path, monkeypatch):
    member = subprocess.Popen(["sleep", "60"])
    try:
        cgroup = _fake_cgroup(tmp_path, [member.pid])

        def no_pidfd(pid):
            raise OSError(errno.EMFILE, "Too many open files")

        monkeypatch.setattr(run_worker.os, "pidfd_open", no_pidfd)
        assert run_worker.kill_cgroup_members(
            cgroup, cgroup_root=str(tmp_path), pid_cgroup=lambda pid: cgroup, seconds=0.2,
        ) is False
        assert member.poll() is None  # skipped, not killed unpinned
    finally:
        member.kill()
        member.wait(5)


def _session_with_frozen_worker(monkeypatch, gone_line=b"", *, started=True):
    kills = []
    monkeypatch.setattr(code_runner, "_RUNNER_CLOSE_SECONDS", 0.2)
    monkeypatch.setattr(code_runner, "_kill_runner_cgroup", lambda cgroup: kills.append(cgroup) or True)
    ours, worker = socket.socketpair()
    ours.settimeout(5)
    session = code_runner._RunnerSession(ours, cgroup=_UNIT_CGROUP)
    session._header_sent = True  # the header and the target's pipes went out
    if started:
        worker.sendall(b'{"started": 77}\n' + gone_line)
        session._wait_started(5)
    return session, worker, kills


def test_a_worker_frozen_before_it_reports_the_start_is_killed_too(monkeypatch):
    # The target can SIGSTOP its worker between exec and {"started": pid}:
    # the run is refused for want of a start, and close() must still kill.
    session, worker, kills = _session_with_frozen_worker(monkeypatch, started=False)
    try:
        with pytest.raises(code_runner._RunnerRefused):
            session._wait_started(0.2)
        session.close()
    finally:
        worker.close()
    assert kills == [_UNIT_CGROUP]


def test_a_worker_error_means_nothing_ran_and_nothing_is_killed(monkeypatch):
    session, worker, kills = _session_with_frozen_worker(monkeypatch, started=False)
    worker.sendall(b'{"error": "could not start /x: No such file or directory"}\n')
    worker.close()  # the worker exits after an error
    with pytest.raises(code_runner._RunnerFallback):
        session._wait_started(5)
    session.close()
    assert kills == []


def test_no_header_means_nothing_is_killed(monkeypatch):
    session, worker, kills = _session_with_frozen_worker(monkeypatch, started=False)
    session._header_sent = False
    try:
        session.close()
    finally:
        worker.close()
    assert kills == []


def test_a_frozen_worker_makes_the_server_kill_the_hello_cgroup(monkeypatch):
    session, worker, kills = _session_with_frozen_worker(monkeypatch)
    try:
        session.close()  # the worker never answers: no exit, no gone
    finally:
        worker.close()
    assert kills == [_UNIT_CGROUP]


def test_a_confirmed_teardown_needs_no_server_kill(monkeypatch):
    session, worker, kills = _session_with_frozen_worker(
        monkeypatch, b'{"exit": 0}\n{"gone": true}\n',
    )
    session.wait_exit(5, ["x"])
    try:
        session.close()
    finally:
        worker.close()
    assert kills == []


def test_the_server_kill_refuses_an_unvalidated_cgroup(caplog):
    with caplog.at_level("WARNING", logger=code_runner.__name__):
        assert code_runner._kill_runner_cgroup("/init.scope") is False
        assert code_runner._kill_runner_cgroup("") is False
    assert sum("not a runner unit cgroup" in r.getMessage() for r in caplog.records) == 2


@linux_only
def test_frozen_worker_teardown_kills_every_listed_member_and_nothing_else(tmp_path):
    worker = subprocess.Popen(["sleep", "60"])
    target = subprocess.Popen(["sleep", "60"])
    outsider = subprocess.Popen(["sleep", "60"])
    try:
        worker.send_signal(signal.SIGSTOP)  # what the target did to its worker
        cgroup = _fake_cgroup(tmp_path, [worker.pid, target.pid, outsider.pid])
        members = {worker.pid, target.pid}

        def membership(pid):
            # The outsider is listed (a stale or forged entry) but is not in
            # the cgroup: it must not be signalled.
            return cgroup if pid in members else "/user.slice/elsewhere.scope"

        # The fake cgroup.procs never empties, so the call reports failure
        # after its deadline; what matters is who was killed.
        assert run_worker.kill_cgroup_members(
            cgroup, cgroup_root=str(tmp_path), pid_cgroup=membership, seconds=0.3,
        ) is False
        assert worker.wait(5) == -signal.SIGKILL
        assert target.wait(5) == -signal.SIGKILL
        assert outsider.poll() is None
    finally:
        for proc in (worker, target, outsider):
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)


# --- header framing ---------------------------------------------------------


def _header(**changes):
    header = {
        "argv": ["/usr/bin/python3", "-c", "print(1)"], "cwd": "/tmp",
        "env": {"PATH": "/usr/bin", "LANG": "C.UTF-8"}, "timeout": 10.0,
        "file_size_bytes": 1024,
    }
    header.update(changes)
    return header


def _decode_in_chunks(frame, size):
    decoder = run_worker.HeaderDecoder()
    result = None
    for start in range(0, len(frame), size):
        assert result is None, "decoder finished before the frame ended"
        result = decoder.feed(frame[start:start + size])
    return result


@pytest.mark.parametrize("payload_bytes", [0, 100, 70_000, 900_000])
@pytest.mark.parametrize("chunk", [1, 3, 4096, 65536, 10 ** 7])
def test_header_round_trips_across_chunk_boundaries(payload_bytes, chunk):
    if chunk == 1 and payload_bytes > 100:
        pytest.skip("byte-at-a-time over a large header only costs time")
    header = _header(env={"PATH": "/usr/bin", "BIG": "é" * (payload_bytes // 2)})
    frame = code_runner._encode_runner_header(header)
    body, leftover = _decode_in_chunks(frame, chunk)
    assert leftover == b""
    parsed = run_worker.parse_header(body)
    assert parsed.argv == tuple(header["argv"])
    assert parsed.cwd == header["cwd"]
    assert dict(parsed.env) == header["env"]
    assert parsed.timeout == 10.0
    assert parsed.file_size_bytes == 1024


def test_bytes_after_the_header_are_kept_for_the_control_stream():
    frame = code_runner._encode_runner_header(_header())
    decoder = run_worker.HeaderDecoder()
    body, leftover = decoder.feed(frame + b"kill\n")
    assert leftover == b"kill\n"
    assert run_worker.parse_header(body).argv[0] == "/usr/bin/python3"


def test_headers_over_one_mib_are_refused_on_both_sides():
    with pytest.raises(ValueError):
        code_runner._encode_runner_header(_header(env={"BIG": "x" * (1024 * 1024)}))
    decoder = run_worker.HeaderDecoder()
    with pytest.raises(run_worker.HeaderError):
        decoder.feed(run_worker.HEADER_PREFIX.pack(1024 * 1024 + 1))
    # Exactly the limit is still accepted by the prefix check.
    assert run_worker.HeaderDecoder().feed(run_worker.HEADER_PREFIX.pack(1024 * 1024)) is None


@pytest.mark.parametrize("changes, reason", [
    ({"argv": ["python3", "-c", "1"]}, "absolute"),
    ({"argv": []}, "argv"),
    ({"argv": "/bin/true"}, "argv"),
    ({"argv": ["/bin/true", 5]}, "argv"),
    ({"argv": ["/bin/tr\0ue"]}, "argv"),
    ({"cwd": "relative"}, "cwd"),
    ({"cwd": 5}, "cwd"),
    ({"env": ["PATH=/bin"]}, "env"),
    ({"env": {"A=B": "x"}}, "env"),
    ({"env": {"": "x"}}, "env"),
    ({"env": {"A": 1}}, "env"),
    ({"timeout": 0}, "timeout"),
    ({"timeout": True}, "timeout"),
    ({"timeout": float("inf")}, "timeout"),
    ({"timeout": "10"}, "timeout"),
    ({"file_size_bytes": 0}, "file_size_bytes"),
    ({"file_size_bytes": 1.5}, "file_size_bytes"),
    ({"file_size_bytes": True}, "file_size_bytes"),
    ({"extra": 1}, "keys"),
])
def test_bad_headers_are_refused_before_anything_starts(changes, reason):
    header = _header(**changes)
    body = json.dumps(header, allow_nan=True).encode("utf-8")
    with pytest.raises(run_worker.HeaderError, match=reason):
        run_worker.parse_header(body)


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b"\xff\xfe", b"[" * 100_000])
def test_garbage_header_bodies_are_refused(body):
    with pytest.raises(run_worker.HeaderError):
        run_worker.parse_header(body)


# --- client session (protocol lines) -----------------------------------------


def _session_pair():
    ours, theirs = socket.socketpair()
    ours.settimeout(5)
    return code_runner._RunnerSession(ours), theirs


def test_a_worker_that_vanishes_before_the_exit_report_reads_as_minus_nine():
    session, worker = _session_pair()
    worker.sendall(b'{"started": 77}\n')
    worker.close()
    assert session.wait_exit(5, ["x"]) == -9
    assert session.lost is True
    session.close()


def test_exit_and_gone_reports_are_recorded():
    session, worker = _session_pair()
    worker.sendall(b'{"started": 77}\n{"exit": 3}\n{"gone": true}\n')
    assert session.wait_exit(5, ["x"]) == 3
    worker.close()
    session.close()
    assert session.lost is False
    assert session.gone is True


@pytest.mark.parametrize("first", [
    b'{"exit": 0}\n',  # an exit before any start
    b'{"started": true}\n',
    b'{"started": -1}\n',
    b'{"gone": 1}\n',
    b'{"started": 5, "exit": 0}\n',
    b"not json\n",
    b"x" * (70 * 1024),  # a line past the message limit
])
def test_protocol_violations_end_the_session_as_a_lost_worker(first):
    session, worker = _session_pair()
    try:
        worker.sendall(first)
        assert session.wait_exit(5, ["x"]) == -9
        assert session.lost is True
    finally:
        worker.close()
        session.close()


def test_wait_times_out_like_popen():
    session, worker = _session_pair()
    try:
        worker.sendall(b'{"started": 77}\n')
        with pytest.raises(subprocess.TimeoutExpired):
            session.wait_exit(0.1, ["x"])
    finally:
        worker.close()
        session.close()


def _drain_peer(sock, into):
    def run():
        chunks = []
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            into.append(b"".join(chunks))
            sock.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize("header_sent, expected", [(False, b""), (True, b"kill\n")])
def test_close_kills_only_after_a_header_and_is_idempotent(header_sent, expected):
    session, worker = _session_pair()
    worker.settimeout(10)
    session._header_sent = header_sent
    received = []
    thread = _drain_peer(worker, received)
    session.close()
    session.close()
    thread.join(10)
    assert received == [expected]


def test_terminating_a_runner_process_asks_the_worker():
    kills = []
    session = types.SimpleNamespace(send_kill=lambda: kills.append(1), returncode=None)
    proc = code_runner._RunnerProcess(session, ["x"], 77, None, None, None)
    code_runner._terminate_process_tree(proc)
    assert kills == [1]


def test_hello_is_read_with_anything_after_it():
    ours, theirs = socket.socketpair()
    try:
        theirs.sendall(b'{"v": 1, "limits": {"cgroup": "/a"}}\n{"x"')
        report, rest = code_runner._read_runner_hello(ours, 5)
        assert report == {"cgroup": "/a"}
        assert rest == b'{"x"'
    finally:
        ours.close()
        theirs.close()


@pytest.mark.parametrize("hello", [
    b'{"v": 2, "limits": {}}\n',
    b'{"v": true, "limits": {}}\n',
    b'{"v": 1, "limits": []}\n',
    b"[1]\n",
    b"x" * (70 * 1024),
])
def test_bad_hellos_are_refused(hello):
    ours, theirs = socket.socketpair()
    try:
        theirs.sendall(hello)
        theirs.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError):
            code_runner._read_runner_hello(ours, 5)
    finally:
        ours.close()
        theirs.close()


# --- end to end with the real worker, without systemd (Linux) ----------------

_WORKER = Path(run_worker.__file__)


@pytest.fixture
def runner_worker(monkeypatch, tmp_path):
    """Point the client at real run_worker.py processes over a socketpair.

    The worker's cgroup is the test's, not a runner unit, so the client's
    check is accepted by hand (``accept``) and the worker's teardown uses
    the target's process group instead of the cgroup.
    """
    socket_path = tmp_path / "run.sock"
    socket_path.write_text("")
    workers = []
    monkeypatch.setattr(code_runner, "_runner_socket_path", lambda: str(socket_path))

    def connect(path):
        assert path == str(socket_path)
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        log = open(tmp_path / ("worker-%d.log" % len(workers)), "wb")
        try:
            worker = subprocess.Popen(
                [sys.executable, "-I", "-S", str(_WORKER)],
                stdin=theirs.fileno(), stdout=theirs.fileno(), stderr=log, close_fds=True,
            )
        finally:
            theirs.close()
            log.close()
        workers.append(worker)
        return ours

    monkeypatch.setattr(code_runner, "_connect_runner", connect)
    # A socketpair's peer is this test, not root: stand in for systemd.
    monkeypatch.setattr(code_runner, "_runner_peer_uid", lambda sock: 0)
    state = types.SimpleNamespace(workers=workers, tmp_path=tmp_path)

    def accept():
        monkeypatch.setattr(
            code_runner, "_runner_limits_acceptable",
            lambda report, limits: (True, False, "accepted by the test"),
        )

    state.accept = accept
    yield state
    for worker in workers:
        if worker.poll() is None:
            worker.kill()
        worker.wait(10)


def _gone(pid, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            with open("/proc/%d/stat" % pid, encoding="ascii") as handle:
                if handle.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except (OSError, IndexError):
            return True
        time.sleep(0.05)
    return False


def _run(source, *, stdin="", timeout=20, limits=None):
    return code_runner.run_code(
        source, stdin=stdin, timeout=timeout, limits=limits or code_runner.RunLimits(),
    )


@linux_only
def test_runner_runs_a_snippet(runner_worker):
    runner_worker.accept()
    out = _run("print(42)")
    assert out["limits_mechanism"] == "systemd_runner", out
    assert out["ok"] is True, out
    assert out["stdout"] == "42\n"
    assert out["returncode"] == 0
    assert runner_worker.workers[0].wait(10) == 0


@linux_only
def test_runner_round_trips_stdin(runner_worker):
    runner_worker.accept()
    out = _run("print(input()[::-1])", stdin="abc\n")
    assert out["ok"] is True, out
    assert out["stdout"] == "cba\n"


@linux_only
def test_runner_reports_a_nonzero_exit(runner_worker):
    runner_worker.accept()
    out = _run("import sys\nprint('bye', file=sys.stderr)\nsys.exit(3)")
    assert out["limits_mechanism"] == "systemd_runner"
    assert out["ok"] is False
    assert out["returncode"] == 3
    assert out["stderr"] == "bye\n"
    assert out["error"] == ""


@linux_only
def test_runner_target_gets_the_file_size_limit_and_a_pinned_stack(runner_worker):
    runner_worker.accept()
    source = (
        "import resource\n"
        "print(*resource.getrlimit(resource.RLIMIT_FSIZE), *resource.getrlimit(resource.RLIMIT_STACK))\n"
        "print(open('/proc/self/oom_score_adj').read().strip())\n"
    )
    limits = code_runner.RunLimits(file_size_bytes=4096)
    out = _run(source, limits=limits)
    assert out["ok"] is True, out
    first, oom = out["stdout"].splitlines()
    fsize_soft, fsize_hard, stack_soft, stack_hard = (int(v) for v in first.split())
    assert fsize_soft == fsize_hard <= 4096
    assert stack_soft == stack_hard or stack_soft == -1
    assert oom == "1000"


@linux_only
def test_the_target_cannot_ptrace_its_worker(runner_worker):
    # A non-dumpable process's /proc/<pid> files belong to root, and a
    # same-uid process may not ptrace it; the target itself is dumpable again.
    runner_worker.accept()
    source = (
        "import os\n"
        "print(os.stat('/proc/%d/status' % os.getppid()).st_uid,"
        " os.stat('/proc/self/status').st_uid)"
    )
    out = _run(source)
    assert out["ok"] is True, out
    worker_owner, own_owner = (int(v) for v in out["stdout"].split())
    assert worker_owner == 0
    assert own_owner == os.getuid()


@linux_only
def test_runner_timeout_tears_the_target_down(runner_worker):
    runner_worker.accept()
    pid_file = runner_worker.tmp_path / "pid"
    source = (
        "import os, time\n"
        "open(%r, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n" % str(pid_file)
    )
    started = time.monotonic()
    out = _run(source, timeout=2)
    assert out["limits_mechanism"] == "systemd_runner"
    assert out["error"] == "timed out after 2s", out
    assert time.monotonic() - started < 20
    assert _gone(int(pid_file.read_text()))
    assert runner_worker.workers[0].wait(10) == 0


@linux_only
def test_runner_kills_what_the_target_left_in_its_group(runner_worker):
    runner_worker.accept()
    source = (
        "import subprocess\n"
        "child = subprocess.Popen(['sleep', '60'], stdin=subprocess.DEVNULL,\n"
        "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(child.pid)\n"
    )
    out = _run(source)
    assert out["ok"] is True, out
    assert _gone(int(out["stdout"]))


@linux_only
def test_runner_kills_an_output_flood(runner_worker):
    runner_worker.accept()
    limits = code_runner.RunLimits(kill_after_total_bytes=256 * 1024)
    out = _run("import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n", limits=limits)
    assert out["limits_mechanism"] == "systemd_runner"
    assert out["error"] == "output exceeded %d bytes; process killed" % (256 * 1024), out


@linux_only
def test_a_worker_error_falls_back_without_running_the_target_twice(runner_worker, monkeypatch):
    runner_worker.accept()
    monkeypatch.setattr(code_runner, "_RUNNER_REFUSALS_LOGGED", {})
    monkeypatch.setattr(code_runner, "_limits_mechanism", lambda: "rlimit")
    # A relative argv[0] reaches the worker, which refuses it before spawning.
    monkeypatch.setattr(
        code_runner, "shutil", types.SimpleNamespace(which=lambda name, path=None: "python3"),
    )
    marker = runner_worker.tmp_path / "runs"
    out = _run("open(%r, 'a').write('x')\nprint('ran')" % str(marker))
    assert out["limits_mechanism"] == "rlimit", out
    assert out["ok"] is True, out
    assert out["stdout"] == "ran\n"
    assert marker.read_text() == "x"  # once, on the fallback path
    assert runner_worker.workers[0].wait(10) == 2
    assert any("absolute" in reason for reason in code_runner._RUNNER_REFUSALS_LOGGED)


@linux_only
def test_runner_target_home_is_the_runtime_directory(runner_worker, monkeypatch, tmp_path):
    runner_worker.accept()
    home = tmp_path / "instance-home"
    home.mkdir()
    monkeypatch.setenv("RUNTIME_DIRECTORY", str(home))  # the worker inherits it
    out = _run("import os\nprint(os.environ['HOME'], os.environ['XDG_CACHE_HOME'])")
    assert out["ok"] is True, out
    assert out["stdout"].split() == [str(home), str(home)]


@linux_only
def test_a_target_that_kills_its_worker_is_an_error_not_a_result(runner_worker):
    runner_worker.accept()
    source = "import os, signal\nprint('partial', flush=True)\nos.kill(os.getppid(), signal.SIGKILL)\n"
    out = _run(source)
    assert out["limits_mechanism"] == "systemd_runner"
    assert out["ok"] is False
    assert out["returncode"] == -9
    assert out["error"] == "runner ended before the program reported its exit status", out


@linux_only
def test_failed_verification_closes_the_worker_and_falls_back(runner_worker):
    # No accept(): the worker's real cgroup is not a runner unit.
    assert code_runner._open_runner(code_runner.RunLimits()) is None
    assert runner_worker.workers[0].wait(10) == 0  # left before any header
    out = _run("import os\nprint(os.getppid())")
    assert out["limits_mechanism"] in ("systemd_scope", "rlimit"), out
    assert out["ok"] is True, out
    assert int(out["stdout"]) not in {w.pid for w in runner_worker.workers}
    assert runner_worker.workers[1].wait(10) == 0


# --- the packaged units ---------------------------------------------------------

_UNITS = Path(__file__).resolve().parents[1] / "packaging" / "systemd"


def _directives(name):
    """``{key: [values]}`` of a unit file, every occurrence kept."""
    found = {}
    for raw in (_UNITS / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, _sep, value = line.partition("=")
        found.setdefault(key.strip(), []).append(value.strip())
    return found


def test_the_run_unit_keeps_its_security_directives():
    unit = _directives("sonder-run@.service")
    for key, value in (
        ("PrivateUsers", "true"), ("NoNewPrivileges", "true"),
        ("ProtectControlGroups", "true"), ("RestrictNamespaces", "true"),
        ("ProtectSystem", "strict"), ("ProtectHome", "true"),
        ("MemorySwapMax", "0"), ("KillMode", "control-group"), ("User", "sonder"),
    ):
        assert unit.get(key) == [value], key
    hidden = {path.lstrip("-") for value in unit["InaccessiblePaths"] for path in value.split()}
    assert {"/run/sonder", "/var/lib/sonder", "/etc/sonder"} <= hidden
    # Only the run unit drops it (node/JVM JITs); the runtime keeps it.
    assert "MemoryDenyWriteExecute" not in unit
    assert _directives("sonder.service").get("MemoryDenyWriteExecute") == ["true"]


def test_the_worker_refuses_to_serve_when_it_cannot_be_made_undumpable(monkeypatch):
    monkeypatch.setattr(run_worker, "_make_undumpable", lambda: False)
    monkeypatch.setattr(
        run_worker, "adopt_connection", lambda: pytest.fail("no hello may be sent"),
    )
    monkeypatch.setattr(run_worker.sys, "platform", "linux")
    assert run_worker.main() == 2
