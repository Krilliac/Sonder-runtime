"""Phase 0 (D8 host backend): opt-in run limits for run_code.

limits=None keeps today's behaviour exactly. With RunLimits the child runs
in a Job Object with a process cap and a job memory cap (fail closed if they
cannot be set); on Linux under RLIMIT_DATA, a uid-relative RLIMIT_NPROC and
RLIMIT_FSIZE (RLIMIT_AS and an absolute RLIMIT_NPROC on other POSIX hosts);
Python with -I; and with bounded output that kills the child past a total
byte threshold.
"""
import dataclasses
import os
import errno
import shutil
import sys
import threading

import pytest

import code_runner

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows Job Object limits")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX resource limits")
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux RLIMIT_DATA / per-uid task count",
)
not_root = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0, reason="root is exempt from RLIMIT_NPROC",
)


def test_run_limits_defaults_match_the_design():
    limits = code_runner.RunLimits()
    assert limits.process_limit == 16
    assert limits.job_memory_bytes == 512 * 1024 * 1024
    assert limits.isolated_python is True
    assert limits.capture_bytes_per_stream == 64 * 1024
    assert limits.kill_after_total_bytes == 8 * 1024 * 1024
    assert limits.task_headroom is None
    assert limits.effective_task_headroom == 256
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.process_limit = 99
    with pytest.raises(ValueError):
        code_runner.RunLimits(process_limit=0)


def test_task_headroom_is_derived_from_process_limit_or_set_explicitly():
    assert code_runner.RunLimits(process_limit=4).effective_task_headroom == 256
    assert code_runner.RunLimits(process_limit=32).effective_task_headroom == 512
    assert code_runner.RunLimits(task_headroom=8).effective_task_headroom == 8
    for bad in (0, -1, True, 2.0, "8"):
        with pytest.raises(ValueError, match="task_headroom"):
            code_runner.RunLimits(task_headroom=bad)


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
    RLIMIT_DATA = 2
    RLIMIT_FSIZE = 1
    RLIM_INFINITY = -1

    def __init__(self, hard):
        self.hard = hard
        self.calls = []

    def getrlimit(self, which):
        return (self.hard.get(which, -1), self.hard.get(which, -1))

    def setrlimit(self, which, pair):
        self.calls.append((which, pair))


def _linux_preexec(fake, limits=None, *, release="6.6.0", tasks=40):
    return code_runner._posix_limit_preexec(
        limits or code_runner.RunLimits(), resource_module=fake,
        platform_name="linux", kernel_release=release, task_counter=lambda: tasks,
    )


def test_linux_preexec_sets_relative_nproc_data_and_fsize():
    fake = _FakeResource({})
    limits = code_runner.RunLimits()
    apply = _linux_preexec(fake, limits, tasks=40)

    assert fake.calls == []  # nothing happens until the child runs it
    apply()

    assert fake.calls == [
        (fake.RLIMIT_NPROC, (40 + 256,) * 2),
        (fake.RLIMIT_DATA, (limits.job_memory_bytes,) * 2),
        (fake.RLIMIT_FSIZE, (limits.file_size_bytes,) * 2),
    ]
    assert all(which != fake.RLIMIT_AS for which, _pair in fake.calls)


def test_linux_preexec_uses_the_explicit_task_headroom():
    fake = _FakeResource({})
    _linux_preexec(fake, code_runner.RunLimits(task_headroom=8), tasks=123)()
    assert fake.calls[0] == (fake.RLIMIT_NPROC, (131, 131))


def test_linux_preexec_counts_tasks_in_the_parent_once():
    fake = _FakeResource({})
    counted = []

    def counter():
        counted.append(1)
        return 10

    apply = code_runner._posix_limit_preexec(
        code_runner.RunLimits(), resource_module=fake, platform_name="linux",
        kernel_release="5.15.0", task_counter=counter,
    )
    assert counted == [1]
    apply()
    assert counted == [1]  # the child-side function never counts


def test_linux_kernels_before_4_7_keep_rlimit_as():
    # Before 4.7 RLIMIT_DATA ignored mmap, so it would not bound the heap.
    for release in ("4.6.7", "3.10.0-1160.el7.x86_64", "garbage"):
        fake = _FakeResource({})
        _linux_preexec(fake, release=release)()
        assert fake.calls[1][0] == fake.RLIMIT_AS, release
    fake = _FakeResource({})
    _linux_preexec(fake, release="4.7.0")()
    assert fake.calls[1][0] == fake.RLIMIT_DATA


@pytest.mark.parametrize("count", [None, 0, -3, "12"])
def test_linux_preexec_refuses_when_the_task_count_is_unknown(count):
    with pytest.raises(OSError, match="RLIMIT_NPROC"):
        _linux_preexec(_FakeResource({}), tasks=count)


def test_non_linux_posix_keeps_absolute_nproc_and_rlimit_as():
    fake = _FakeResource({})
    limits = code_runner.RunLimits()

    def counter():
        raise AssertionError("only Linux counts the uid's tasks")

    code_runner._posix_limit_preexec(
        limits, resource_module=fake, platform_name="darwin", task_counter=counter,
    )()

    assert fake.calls == [
        (fake.RLIMIT_NPROC, (16, 16)),
        (fake.RLIMIT_AS, (limits.job_memory_bytes,) * 2),
        (fake.RLIMIT_FSIZE, (limits.file_size_bytes,) * 2),
    ]


def test_posix_preexec_never_raises_a_lower_hard_limit():
    fake = _FakeResource({_FakeResource.RLIMIT_NPROC: 8, _FakeResource.RLIMIT_DATA: 4096})
    _linux_preexec(fake)()
    assert fake.calls[0] == (fake.RLIMIT_NPROC, (8, 8))
    assert fake.calls[1] == (fake.RLIMIT_DATA, (4096, 4096))


def test_posix_preexec_fails_closed_without_the_resource():
    class Missing(_FakeResource):
        RLIMIT_NPROC = None

    with pytest.raises(OSError, match="RLIMIT_NPROC"):
        _linux_preexec(Missing({}))

    class NoData(_FakeResource):
        RLIMIT_DATA = None

    with pytest.raises(OSError, match="RLIMIT_DATA"):
        _linux_preexec(NoData({}))


def _status(uid, threads):
    lines = ["Name:\tx", "Uid:\t%d\t%d\t%d\t%d" % (uid, uid + 1, uid, uid)]
    if threads is not None:
        lines.append("Threads:\t%d" % threads)
    return "\n".join(lines) + "\n"


def test_uid_task_count_sums_threads_of_the_real_uid(tmp_path):
    for pid, uid, threads in (("1", 0, 3), ("20", 1000, 12), ("21", 1000, 1),
                              ("22", 1001, 50), ("23", 1000, None)):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "status").write_text(_status(uid, threads))
    (tmp_path / "30").mkdir()  # exited between listdir and open: no status
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "status").write_text(_status(1000, 99))  # not a pid

    # 12 + 1 + 1 (no Threads line counts as one task); uid 1001 and 0 excluded.
    assert code_runner._linux_uid_task_count(1000, proc_root=str(tmp_path)) == 14
    assert code_runner._linux_uid_task_count(1001, proc_root=str(tmp_path)) == 50


def test_uid_task_count_is_none_when_proc_is_unreadable_or_empty(tmp_path):
    missing = tmp_path / "no-proc"
    assert code_runner._linux_uid_task_count(1000, proc_root=str(missing)) is None
    assert code_runner._linux_uid_task_count(1000, proc_root=str(tmp_path)) is None


def test_unreadable_proc_refuses_the_run(monkeypatch, tmp_path):
    fake = _FakeResource({})
    monkeypatch.setattr(code_runner, "_PROC_ROOT", str(tmp_path / "no-proc"))
    with pytest.raises(OSError, match="RLIMIT_NPROC"):
        code_runner._posix_limit_preexec(
            code_runner.RunLimits(), resource_module=fake, platform_name="linux",
            kernel_release="6.6.0",
        )


@linux_only
def test_uid_task_count_sees_this_process_threads():
    count = code_runner._linux_uid_task_count()
    assert count is not None and count >= threading.active_count()


@posix_only
def test_posix_child_runs_under_the_limits():
    linux = sys.platform.startswith("linux")
    memory = "RLIMIT_DATA" if linux else "RLIMIT_AS"
    source = (
        "import resource\n"
        "print(*(resource.getrlimit(getattr(resource, n))[0]\n"
        "        for n in ('RLIMIT_NPROC', %r, 'RLIMIT_FSIZE')))\n" % memory
    )
    limits = code_runner.RunLimits()
    out = code_runner.run_code(source, limits=limits)

    assert out["ok"] is True, out
    nproc, memory_limit, file_size = (int(v) for v in out["stdout"].split())
    if linux:
        # Relative to the uid's task count at launch, so above the headroom.
        assert limits.effective_task_headroom < nproc
    else:
        assert nproc <= limits.process_limit
    assert memory_limit <= limits.job_memory_bytes
    assert file_size <= limits.file_size_bytes


_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")


@linux_only
@not_root
@_node
def test_node_starts_under_the_default_limits():
    # RLIMIT_AS = 512 MiB made V8 abort reserving its CodeRange, and an
    # absolute RLIMIT_NPROC = 16 made uv_thread_create fail at startup.
    out = code_runner.run_code(
        "console.log(6*7)", language="javascript", timeout=60,
        limits=code_runner.RunLimits(),
    )
    assert out["ok"] is True, out
    assert out["stdout"].strip() == "42"


@linux_only
@not_root
def test_threaded_python_starts_under_the_default_limits():
    source = (
        "import threading\n"
        "ts = [threading.Thread(target=lambda: None) for _ in range(16)]\n"
        "[t.start() for t in ts]; [t.join() for t in ts]\n"
        "print('threads', len(ts))\n"
    )
    out = code_runner.run_code(source, timeout=60, limits=code_runner.RunLimits())
    assert out["ok"] is True, out
    assert out["stdout"].strip() == "threads 16"


@linux_only
def test_data_limit_stops_a_one_gib_python_allocation():
    out = code_runner.run_code(
        "data = bytearray(1024 ** 3)\nprint('allocated', len(data))\n",
        timeout=60, limits=code_runner.RunLimits(),
    )
    assert out["ok"] is False
    assert "allocated" not in out["stdout"]
    assert "MemoryError" in out["stderr"]


@linux_only
@not_root
@_node
def test_data_limit_stops_a_one_gib_node_allocation():
    out = code_runner.run_code(
        "const b = Buffer.alloc(1024 ** 3);\nconsole.log('allocated', b.length);\n",
        language="javascript", timeout=60, limits=code_runner.RunLimits(),
    )
    assert out["ok"] is False, out
    assert "allocated" not in out["stdout"]


@linux_only
@not_root
def test_task_cap_stops_a_fork_flood_within_the_headroom():
    # Bounded on its own: at most 64 forks, each blocked on a pipe that
    # closes when the parent exits, so an unenforced cap cannot run away.
    source = (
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
    capped = code_runner.run_code(
        source, timeout=30, limits=code_runner.RunLimits(task_headroom=8),
    )
    assert capped["ok"] is True, capped
    _label, started, _errno_label, error = capped["stdout"].split()
    assert error == str(errno.EAGAIN), capped
    # 8 tasks of headroom, one of them the child itself (fewer when the uid
    # has tasks in other pid namespaces, which the kernel charges but /proc
    # does not show); other work of the uid exiting meanwhile can free a
    # little more, never the whole loop.
    assert int(started) < 64

    # Control: the default headroom is relative to the uid's tasks, so the
    # same 64 forks fit (an absolute RLIMIT_NPROC of 16 refused them all on
    # any account already running 16 tasks).
    roomy = code_runner.run_code(source, timeout=30, limits=code_runner.RunLimits())
    assert roomy["ok"] is True, roomy
    assert roomy["stdout"].split() == ["started", "64", "errno", "None"], roomy
