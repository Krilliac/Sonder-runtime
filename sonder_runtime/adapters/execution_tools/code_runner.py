"""Small bounded code runner exposed through the MCP server.

This is intentionally lightweight: it is not a security sandbox. It gives an
agent a Claude-like way to execute short local snippets while keeping the
interface predictable: known languages, workspace-confined cwd, timeout, and
trimmed output.
"""
import os
import ctypes
import ctypes.wintypes
import glob
import json
import locale
import logging
import math
import ntpath
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from sonder_runtime.platform import logging as sonder_logging
from sonder_runtime.platform import paths as sonder_paths
from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread
from sonder_runtime.application.workflows import loop as workflow_loop
import sonder_runtime.adapters.execution_tools.run_worker as _run_worker

try:  # POSIX only: RunLimits sets the child's rlimits through it
    import resource as _resource
except ImportError:
    _resource = None

_REAL_POPEN = subprocess.Popen


SUPPORTED_LANGUAGES = {
    "python": {
        "aliases": {"python", "py", "python3"},
        "suffix": ".py",
        "cmd": lambda path: [sys.executable, path],
        "missing": "python executable not available",
    },
    "javascript": {
        "aliases": {"javascript", "js", "node"},
        "suffix": ".js",
        "cmd": lambda path: ["node", path],
        "missing": "node executable not found on PATH",
    },
    "powershell": {
        "aliases": {"powershell", "pwsh", "ps1"},
        "suffix": ".ps1",
        "cmd": lambda path: [_powershell_exe(), "-NoProfile", "-NonInteractive", "-File", path],
        "missing": "PowerShell executable not found on PATH",
    },
    "cpp": {
        "aliases": {"cpp", "c++", "cc", "cxx"},
        "suffix": ".cpp",
        "missing": "C++ compiler not found (tried g++, clang++, cl, and Visual Studio vcvars64.bat)",
    },
    "c": {
        "aliases": {"c", "c11", "c99"},
        "suffix": ".c",
        "missing": "C compiler not found (tried gcc, clang, cl, and Visual Studio vcvars64.bat)",
    },
    "csharp": {
        "aliases": {"csharp", "cs", "c#"},
        "suffix": ".cs",
        "missing": ".NET SDK or C# compiler not found on PATH (tried dotnet, csc)",
    },
    "bash": {
        "aliases": {"bash", "sh", "shell", "zsh"},
        "suffix": ".sh",
        "cmd": lambda path: [sonder_paths.bash_executable() or "bash", path],
        "missing": "bash/sh executable not found on PATH",
    },
    "ruby": {
        "aliases": {"ruby", "rb"},
        "suffix": ".rb",
        "cmd": lambda path: ["ruby", path],
        "missing": "ruby executable not found on PATH",
    },
    "perl": {
        "aliases": {"perl", "pl"},
        "suffix": ".pl",
        "cmd": lambda path: ["perl", path],
        "missing": "perl executable not found on PATH",
    },
    "php": {
        "aliases": {"php"},
        "suffix": ".php",
        "cmd": lambda path: ["php", path],
        "missing": "php executable not found on PATH",
    },
    "lua": {
        "aliases": {"lua"},
        "suffix": ".lua",
        "cmd": lambda path: [shutil.which("lua") or shutil.which("lua5.4") or shutil.which("lua5.3") or "lua", path],
        "missing": "lua executable not found on PATH",
    },
    "r": {
        "aliases": {"r", "rscript"},
        "suffix": ".R",
        "cmd": lambda path: ["Rscript", path],
        "missing": "Rscript executable not found on PATH",
    },
    "go": {
        "aliases": {"go", "golang"},
        "suffix": ".go",
        # `go run` compiles and executes in one bounded step.
        "cmd": lambda path: ["go", "run", path],
        "missing": "go toolchain not found on PATH",
    },
    "java": {
        "aliases": {"java"},
        "suffix": ".java",
        # JDK 11+ single-file source launcher; no separate compile step.
        "cmd": lambda path: ["java", path],
        "missing": "java (JDK 11+) not found on PATH",
    },
    "typescript": {
        "aliases": {"typescript", "ts"},
        "suffix": ".ts",
        # Node 22.6+ strips type annotations natively; older nodes report
        # their own actionable error through stderr.
        "cmd": lambda path: ["node", "--experimental-strip-types", path],
        "missing": "node executable not found on PATH (TypeScript runs via node --experimental-strip-types)",
    },
    "rust": {
        "aliases": {"rust", "rs"},
        "suffix": ".rs",
        "missing": "rustc not found on PATH",
    },
    "dart": {
        "aliases": {"dart"},
        "suffix": ".dart",
        "cmd": lambda path: ["dart", "run", path],
        "missing": "dart SDK not found on PATH",
    },
    "zig": {
        "aliases": {"zig"},
        "suffix": ".zig",
        "cmd": lambda path: ["zig", "run", path],
        "missing": "zig compiler not found on PATH",
    },
    "kotlin": {
        "aliases": {"kotlin", "kt"},
        "suffix": ".kt",
        "missing": "kotlinc/kotlin toolchain not found on PATH",
    },
    "swift": {
        "aliases": {"swift"},
        "suffix": ".swift",
        "cmd": lambda path: ["swift", path],
        "missing": "swift toolchain not found on PATH",
    },
    "elixir": {
        "aliases": {"elixir", "ex", "exs"},
        "suffix": ".exs",
        "cmd": lambda path: ["elixir", path],
        "missing": "elixir executable not found on PATH",
    },
    "scala": {
        "aliases": {"scala"},
        "suffix": ".scala",
        "cmd": lambda path: ["scala", path],
        "missing": "scala executable not found on PATH",
    },
    "haskell": {
        "aliases": {"haskell", "hs"},
        "suffix": ".hs",
        "cmd": lambda path: ["runghc", path],
        "missing": "runghc (GHC Haskell) not found on PATH",
    },
    "julia": {
        "aliases": {"julia", "jl"},
        "suffix": ".jl",
        "cmd": lambda path: ["julia", path],
        "missing": "julia executable not found on PATH",
    },
    "nim": {
        "aliases": {"nim"},
        "suffix": ".nim",
        "cmd": lambda path: ["nim", "c", "-r", "--hints:off", "--verbosity:0", path],
        "missing": "nim compiler not found on PATH",
    },
    "sql": {
        "aliases": {"sql", "sqlite", "sqlite3"},
        "suffix": ".sql",
        "cmd": lambda path: [
            sys.executable, "-c",
            (
                "import sqlite3, sys\n"
                "sql = open(sys.argv[1], encoding='utf-8').read()\n"
                "con = sqlite3.connect(':memory:')\n"
                "cur = con.cursor()\n"
                "stmts, buf, in_s, in_d, i, n = [], [], False, False, 0, len(sql)\n"
                "while i < n:\n"
                "    ch = sql[i]\n"
                "    if ch == \"'\" and not in_d:\n"
                "        if in_s and i + 1 < n and sql[i + 1] == \"'\":\n"
                "            buf.append(\"''\"); i += 2; continue\n"
                "        in_s = not in_s\n"
                "    elif ch == '\"' and not in_s:\n"
                "        in_d = not in_d\n"
                "    elif ch == ';' and not in_s and not in_d:\n"
                "        s = ''.join(buf).strip()\n"
                "        if s: stmts.append(s)\n"
                "        buf = []; i += 1; continue\n"
                "    buf.append(ch); i += 1\n"
                "tail = ''.join(buf).strip()\n"
                "if tail: stmts.append(tail)\n"
                "for s in stmts:\n"
                "    cur.execute(s)\n"
                "    if cur.description:\n"
                "        cols = [d[0] for d in cur.description]\n"
                "        rows = cur.fetchall()\n"
                "        print(' | '.join(cols))\n"
                "        print('-+-'.join('-' * max(3, len(c)) for c in cols))\n"
                "        for r in rows:\n"
                "            print(' | '.join('NULL' if v is None else str(v) for v in r))\n"
                "con.commit()\n"
                "con.close()\n"
            ),
            path,
        ],
        "missing": "python sqlite3 runtime not available",
    },
    "batch": {
        "aliases": {"batch", "bat", "cmd"},
        "suffix": ".bat",
        "cmd": lambda path: ["cmd", "/d", "/c", path],
        "missing": "cmd.exe not available",
    },
}

DEFAULT_TIMEOUT = 10
MAX_TIMEOUT = 60
MAX_OUTPUT_CHARS = 12000
# Bytes of each child pipe _collect_output keeps: output up to this size is
# returned exactly as communicate() did (whole, then _trim_output's tail
# cut); past it a head and tail are kept and the middle is drained and
# discarded. 5 x MAX_OUTPUT_CHARS leaves room for utf-8's 4 bytes per char.
DEFAULT_CAPTURE_BYTES = 5 * MAX_OUTPUT_CHARS
_READ_CHUNK_BYTES = 65536
_CREATE_SUSPENDED = 0x00000004
# How often a run with an output kill threshold checks it while waiting.
_OUTPUT_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class RunLimits:
    """Opt-in hardening for one run_code call.

    No production caller passes limits yet: the /run handlers in serve.py,
    server.py and the REPL call ``run_code`` without them, so those runs
    have no process, memory or output kill cap. Wiring a caller in is
    follow-up work.

    Immutable, so one instance may be shared across threads. Callers that
    pass nothing keep today's behaviour exactly. Python runs with -I when
    ``isolated_python``. Each output stream keeps at most
    ``capture_bytes_per_stream`` bytes, and the tree is killed once the two
    streams together pass ``kill_after_total_bytes``. This is not a sandbox:
    there is no network or filesystem confinement beyond the temp cwd. The
    mechanism a run used is reported as its ``limits_mechanism``:

    * ``windows_job``: the child starts suspended in a Job Object capped at
      ``process_limit`` active processes and ``job_memory_bytes`` of
      committed memory for the whole tree; the run is refused if the job
      cannot be configured.
    * ``systemd_runner`` (Linux with the packaged ``sonder-run.socket``
      listening at ``SONDER_RUNNER_SOCKET``, default /run/sonder/run.sock;
      tried first): the child runs in its own instance of the system unit
      ``sonder-run@.service``, started by socket activation, whose cgroup
      files are root-owned, so the child cannot loosen ``MemoryMax``,
      ``MemorySwapMax=0`` or ``TasksMax``. The limits are fixed by the unit,
      not per call: the instance reports what its cgroup really has before
      anything is sent, and it is used only when that is no looser than
      ``job_memory_bytes`` / ``effective_task_limit`` with swap off
      (``CPUQuota`` counts when it is within ``cpu_quota_percent``,
      otherwise CPU is bounded only by the timeout). Anything else falls
      back to the next mechanism. Per process it sets ``RLIMIT_FSIZE`` and
      pins ``RLIMIT_STACK``. Teardown SIGKILLs everything left in the
      instance's cgroup, and systemd kills the cgroup when the instance
      ends. It runs as the service user (C1) in its own sandbox, the one
      unit without MemoryDenyWriteExecute, so node and the JVM start. If
      the worker answers with an error before starting anything (the
      target never ran), the run falls back to the next mechanism; if the
      connection fails or the start is not confirmed within 5 s, the run
      is refused with a "could not apply run limits (runner)" error. If the
      worker does not confirm teardown, the server SIGKILLs the instance's
      cgroup itself.
    * ``systemd_scope`` (Linux with a systemd manager that delegates the
      memory and pids controllers, probed once per process): the child
      runs in its own transient scope with ``MemoryMax`` =
      ``job_memory_bytes`` and ``MemorySwapMax`` = 0 for the whole tree
      (heap, shared memory, stacks and tmpfs pages all count; the kernel
      OOM-kills inside the scope past it) and ``TasksMax`` =
      ``effective_task_limit`` threads and processes for the whole tree;
      ``CPUQuota`` = ``cpu_quota_percent`` (200 = two cores) when the probe
      saw the cpu controller apply it, otherwise CPU is bounded only by the
      timeout, as on Windows; and ``RuntimeMaxSec`` = timeout + 30 s, so a
      scope outlives a crashed server by at most that. Per process it keeps
      ``RLIMIT_FSIZE`` and pins ``RLIMIT_STACK`` (hard = soft). Teardown
      SIGKILLs everything still in the scope, so a descendant that called
      setsid() does not outlive the run; it always runs, by the run's own
      random unit name, whatever the target did. If systemd-run cannot
      start the scope, the target never runs: the result is a "could not
      apply run limits" error and the probe is repeated on the next run.
      That label comes from a byte a shim writes on a pipe it closes before
      exec'ing the target, so the target cannot reach it; it decides only
      the label, never teardown. Address
      space is not limited, so node, the JVM and Go can start; memory is
      charged when pages are touched, so an untouched calloc does not
      count. A child can raise its own scope's ``memory.max`` and
      ``pids.max`` (a user scope's files belong to its user), so this path
      bounds runaway code, not code that loosens the limits on purpose; and
      a child that reaches the user's systemd bus itself (its socket path
      is well known) can still start units outside the scope, as it could
      escape the rlimits before.
    * ``rlimit`` (any other POSIX host): ``RLIMIT_NPROC`` =
      ``process_limit``, ``RLIMIT_AS`` = ``job_memory_bytes`` and
      ``RLIMIT_FSIZE`` per process. RLIMIT_NPROC is charged against every
      task of the uid, not this tree, and RLIMIT_AS counts reserved address
      space, so threaded runtimes usually cannot start here.
    """

    process_limit: int = 16
    job_memory_bytes: int = 512 * 1024 * 1024
    file_size_bytes: int = 64 * 1024 * 1024
    isolated_python: bool = True
    capture_bytes_per_stream: int = 64 * 1024
    kill_after_total_bytes: int = 8 * 1024 * 1024
    task_limit: int | None = None
    cpu_quota_percent: int = 200

    def __post_init__(self):
        for name in (
            "process_limit", "job_memory_bytes", "file_size_bytes",
            "capture_bytes_per_stream", "kill_after_total_bytes",
            "cpu_quota_percent",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError("RunLimits.%s must be a positive int" % name)
        if type(self.isolated_python) is not bool:
            raise ValueError("RunLimits.isolated_python must be a bool")
        task_limit = self.task_limit
        if task_limit is not None and (type(task_limit) is not int or task_limit < 1):
            raise ValueError("RunLimits.task_limit must be None or a positive int")

    @property
    def effective_task_limit(self):
        """The scope's TasksMax: threads plus processes of the whole tree.

        ``task_limit`` when set; otherwise 8 tasks for each of the
        ``process_limit`` processes, with a floor of 128: node starts about
        15 threads (the libuv pool, V8 platform workers, signal and
        inspector threads) and a JVM on a many-core host about 60. Memory
        is capped for the tree as a whole, so more tasks do not mean more
        memory.
        """
        if self.task_limit is not None:
            return self.task_limit
        return max(self.process_limit * 8, 128)
DEFAULT_LOOP_ITERATIONS = 5
MAX_LOOP_ITERATIONS = 50
MAX_LOOP_DELAY_SECONDS = 10.0
MAX_PROJECT_FILES = 80
MAX_PROJECT_BYTES = 750000
# Each run_project step gets the full timeout, so the step count bounds the
# whole call: 16 x MAX_TIMEOUT.
MAX_PROJECT_COMMANDS = 16
RUN_WINDOW_DIR_ENV = "SONDER_RUN_WINDOW_DIR"
# Lifecycle quota for detached /runwindow consoles.  ``timeout`` bounds only
# the compile/launch step; these bound what keeps running afterwards: how
# many consoles may be open at once, how long each (with every process it
# started) may live, how many processes its Job Object admits, and how many
# generated run directories are retained on disk.
RUN_WINDOW_MAX_LIVE = 4
RUN_WINDOW_LIFETIME_SECONDS = 3600
RUN_WINDOW_MAX_PROCESSES = 32
RUN_WINDOW_MAX_RETAINED_DIRS = 16
_RUN_WINDOW_PREFIX = "sonder-window-"


def _child_environment():
    # Model-authored children used to inherit bypass/API credentials and could
    # print them into tool output, granting themselves control-plane authority.
    # The stripping rule now lives in sonder_logging so this lane and
    # workbench's run_program cannot diverge -- they did, and workbench leaked
    # the whole environment to the same class of model-authored child.
    environment = sonder_logging.child_environment()
    # Windows defaults a redirected Python child to the active ANSI code page
    # (commonly cp1252).  Generated programs routinely print Unicode, so that
    # turns a valid snippet such as ``print("🎲")`` into a false execution
    # failure.  Make the model-code lane consistently UTF-8 while retaining
    # the shared secret-stripping policy above.
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _powershell_exe():
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell"


def workspace_root():
    """Sonder's checkout, the base for relative ``cwd`` values.

    ``dirname(__file__)`` stopped naming the checkout when this module moved
    into ``sonder_runtime/adapters/execution_tools``: ``resolve_cwd("tests")``
    failed and ``cwd="."`` ran the child inside the runtime package. file_ops
    owns the checkout-root rule (it fixed the same regression for itself), so
    defer to it. Imported here, not at module level, to keep this module's
    import light and free of cycles.
    """
    from sonder_runtime.adapters.filesystem import file_ops

    return str(file_ops.workspace_root())


def normalize_language(language):
    wanted = (language or "python").strip().lower()
    for canonical, cfg in SUPPORTED_LANGUAGES.items():
        if wanted in cfg["aliases"]:
            return canonical
    raise ValueError(
        "unsupported language %r. Supported: %s"
        % (language, ", ".join(sorted(SUPPORTED_LANGUAGES)))
    )


def resolve_cwd(cwd=None, *, allowed_root=None):
    # Resolve symlinks on both the workspace root and the candidate cwd before
    # the containment check (via os.path.realpath), mirroring file_ops.resolve_path
    # which uses Path.resolve(). Without this, a symlink living inside the
    # workspace but pointing outside it would pass an abspath+commonpath check and
    # place the child process's cwd outside the tree. This is a tidiness boundary,
    # not a sandbox (see module docstring); for non-symlinked paths the result is
    # identical to the previous os.path.abspath behavior.
    # ``allowed_root`` is an explicit per-call containment root (game_forge
    # runs inside the asset workspace, not the checkout); None keeps the
    # workspace_root() default for every other caller.
    root = os.path.realpath(allowed_root if allowed_root else workspace_root())
    if not cwd:
        return root
    path = cwd
    if not os.path.isabs(path):
        path = os.path.join(root, path)
    path = os.path.realpath(path)
    try:
        inside = os.path.commonpath([root, path]) == root
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("cwd must stay inside workspace: %r" % cwd)
    if not os.path.isdir(path):
        raise ValueError("cwd does not exist: %r" % cwd)
    return path


def _clamp_timeout(timeout):
    try:
        value = int(timeout)
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT
    return max(1, min(value, MAX_TIMEOUT))


def _trim_output(text, limit=MAX_OUTPUT_CHARS):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[-limit:]


def _completed_result(proc, language, cwd, timeout, error=""):
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": _trim_output(proc.stdout),
        "stderr": _trim_output(proc.stderr),
        "language": language,
        "cwd": cwd,
        "timeout": timeout,
        "error": error,
    }


def _error_result(language, cwd, timeout, error):
    return {
        "ok": False,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "language": language,
        "cwd": cwd,
        "timeout": timeout,
        "error": error,
    }


def _timeout_result(language, cwd, timeout, exc):
    return {
        "ok": False,
        "returncode": None,
        "stdout": _trim_output(exc.stdout if isinstance(exc.stdout, str) else ""),
        "stderr": _trim_output(exc.stderr if isinstance(exc.stderr, str) else ""),
        "language": language,
        "cwd": cwd,
        "timeout": timeout,
        "error": "timed out after %ss" % timeout,
    }


_WIN_KERNEL32 = None


def _win_kernel32():
    """Isolated Win32 kernel32 handle with explicit argtypes/restype (never mutates shared windll)."""
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.wintypes.LPVOID, ctypes.wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD,
            ctypes.wintypes.LPVOID, ctypes.wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = ctypes.wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [
            ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE,
        ]
        k32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
        k32.TerminateJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
        k32.TerminateJobObject.restype = ctypes.wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        k32.CloseHandle.restype = ctypes.wintypes.BOOL
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
        k32.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.LPVOID]
        k32.Process32FirstW.restype = ctypes.wintypes.BOOL
        k32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.LPVOID]
        k32.Process32NextW.restype = ctypes.wintypes.BOOL
        k32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        k32.OpenProcess.restype = ctypes.wintypes.HANDLE
        k32.TerminateProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
        k32.TerminateProcess.restype = ctypes.wintypes.BOOL
        k32.Thread32First.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.LPVOID]
        k32.Thread32First.restype = ctypes.wintypes.BOOL
        k32.Thread32Next.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.LPVOID]
        k32.Thread32Next.restype = ctypes.wintypes.BOOL
        k32.OpenThread.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        k32.OpenThread.restype = ctypes.wintypes.HANDLE
        k32.ResumeThread.argtypes = [ctypes.wintypes.HANDLE]
        k32.ResumeThread.restype = ctypes.wintypes.DWORD
        _WIN_KERNEL32 = k32
    return _WIN_KERNEL32


def _terminate_process_tree(proc):
    """Best-effort teardown for a timed-out model-authored process tree.

    ``subprocess.run(..., timeout=...)`` terminates only the direct child.  A
    snippet can therefore spawn a background process and let it continue after
    the runner has reported the timeout.  Start every normal runner command in
    its own process group and tear down that whole group here.  This is still
    not an OS sandbox, but it makes the advertised execution deadline honest
    for ordinary descendants on both supported host families.

    A target started by the runner unit is not this process's child: the
    worker that started it kills its whole cgroup when asked.
    """
    if isinstance(proc, _RunnerProcess):
        proc.kill()
        return
    if os.name == "nt":
        job = getattr(proc, "_sonder_job_handle", None)
        if job:
            try:
                _win_kernel32().TerminateJobObject(job, 1)
                _close_windows_job(job)
                proc._sonder_job_handle = None
                return
            except (AttributeError, OSError, TypeError, ctypes.ArgumentError):
                pass
        try:
            _terminate_windows_descendants(proc.pid)
        except (AttributeError, OSError):
            pass
        # ``taskkill /T`` uses the process parent tree rather than a shell, and
        # the PID came from our own Popen call.  It is intentionally a bounded
        # best effort: an already-exited parent simply makes the cleanup a no-op.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                env=_child_environment(),
                check=False,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _terminate_windows_descendants(root_pid):
    """Terminate descendants by parent PID when Job Objects are unavailable."""
    kernel32 = _win_kernel32()

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.wintypes.DWORD),
            ("cntUsage", ctypes.wintypes.DWORD),
            ("th32ProcessID", ctypes.wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.wintypes.DWORD),
            ("cntThreads", ctypes.wintypes.DWORD),
            ("th32ParentProcessID", ctypes.wintypes.DWORD),
            ("pcPriClassBase", ctypes.wintypes.LONG),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("szExeFile", ctypes.wintypes.WCHAR * 260),
        ]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == ctypes.wintypes.HANDLE(-1).value:
        return
    try:
        rows = []
        row = Entry(); row.dwSize = ctypes.sizeof(Entry)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(row)):
            while True:
                rows.append((int(row.th32ProcessID), int(row.th32ParentProcessID)))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(row)):
                    break
        children = {}
        for pid, parent in rows:
            children.setdefault(parent, []).append(pid)
        pending = list(children.get(int(root_pid), ()))
        descendants = []
        while pending:
            pid = pending.pop()
            descendants.append(pid)
            pending.extend(children.get(pid, ()))
        for pid in reversed(descendants):
            handle = kernel32.OpenProcess(1, False, pid)
            if handle:
                kernel32.TerminateProcess(handle, 1)
                kernel32.CloseHandle(handle)
    finally:
        kernel32.CloseHandle(snapshot)


def _attach_windows_job(proc, *, active_process_limit=None, job_memory_bytes=None):
    """Put a runner process in a kill-on-close Windows Job Object.

    ``active_process_limit`` additionally caps how many processes the job
    may hold at once (JOB_OBJECT_LIMIT_ACTIVE_PROCESS) and
    ``job_memory_bytes`` the memory all of them may commit together
    (JOB_OBJECT_LIMIT_JOB_MEMORY). Returns None when any of it cannot be
    set (SetInformationJobObject's result is checked), so a caller that
    needs the limits can refuse to run.
    """
    if os.name != "nt":
        return None
    process_handle = getattr(proc, "_handle", None)
    if process_handle is None:
        return None
    try:
        kernel32 = _win_kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.wintypes.DWORD),
                ("SchedulingClass", ctypes.wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount",
                "OtherOperationCount", "ReadTransferCount",
                "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimit),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if active_process_limit is not None:
            info.BasicLimitInformation.LimitFlags |= 0x0008  # ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = max(1, int(active_process_limit))
        if job_memory_bytes is not None:
            info.BasicLimitInformation.LimitFlags |= 0x0200  # JOB_MEMORY
            info.JobMemoryLimit = max(1, int(job_memory_bytes))
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            kernel32.CloseHandle(job)
            return None
        if not kernel32.AssignProcessToJobObject(job, process_handle):
            kernel32.CloseHandle(job)
            return None
        return job
    except (AttributeError, OSError, TypeError):
        return None


def _close_windows_job(job):
    if job and os.name == "nt":
        try:
            _win_kernel32().CloseHandle(job)
        except (AttributeError, OSError, TypeError, ctypes.ArgumentError):
            # ArgumentError: a handle ctypes cannot marshal (it is not an
            # OSError). Closing is best effort; never raise out of teardown,
            # which runs on the lifetime timer thread.
            pass


def _resume_windows_process(proc):
    """Resume the initial thread of a process started with CREATE_SUSPENDED."""
    kernel32 = _win_kernel32()

    class ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.wintypes.DWORD),
            ("cntUsage", ctypes.wintypes.DWORD),
            ("th32ThreadID", ctypes.wintypes.DWORD),
            ("th32OwnerProcessID", ctypes.wintypes.DWORD),
            ("tpBasePri", ctypes.wintypes.LONG),
            ("tpDeltaPri", ctypes.wintypes.LONG),
            ("dwFlags", ctypes.wintypes.DWORD),
        ]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise OSError("could not enumerate suspended console threads")
    try:
        entry = ThreadEntry()
        entry.dwSize = ctypes.sizeof(ThreadEntry)
        found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == proc.pid:
                thread = kernel32.OpenThread(0x0002, False, entry.th32ThreadID)
                if not thread:
                    break
                try:
                    if kernel32.ResumeThread(thread) != 1:
                        raise OSError("could not resume suspended console thread")
                    return
                finally:
                    kernel32.CloseHandle(thread)
            found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        raise OSError("could not find suspended console thread")
    finally:
        kernel32.CloseHandle(snapshot)


def _decode_child_output(raw):
    """Decode a child's stdout/stderr without losing output to either encoding.

    Two populations share this lane. Python children are forced to utf-8 by
    _child_environment(), and node and git-bash emit utf-8 regardless -- decoding
    those with the host locale produces mojibake that still looks like output, so
    nothing errors and only a reader notices. But PHP, Perl, native executables
    and localized compilers follow the host's ANSI/OEM code page, and decoding
    *those* as utf-8 with errors="replace" would turn a valid cp1252 byte such as
    0xE9 into U+FFFD -- destroying output the old locale-based decoding kept.

    Neither encoding is right for every child, so try the strict one first: valid
    utf-8 is decoded as utf-8, and anything that is not valid utf-8 could not have
    come from a utf-8 child, so it falls back to the host encoding. Only bytes
    that are invalid in *both* are replaced.
    """
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(locale.getpreferredencoding(False), errors="replace")


def _utf8_cut_end(data):
    """Drop a utf-8 sequence the head capture cut in half (so it decodes)."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue
        if byte >= 0xC0:
            need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            if need > back:
                return data[:-back]
        break
    return data


def _utf8_cut_start(data):
    """Drop continuation bytes left at the start of a rolled tail capture."""
    skip = 0
    while skip < min(3, len(data)) and data[skip] & 0xC0 == 0x80:
        skip += 1
    return data[skip:]


class _StreamCapture:
    """Bounded capture of one child pipe: the first and last bytes it wrote.

    Fed by exactly one reader thread and read by the runner thread; the lock
    covers both, because after a timeout the reader may still be draining a
    pipe a surviving descendant holds while the runner builds its result.
    Memory is bounded by ``capture_bytes`` plus one read chunk.
    """

    def __init__(self, capture_bytes):
        self._lock = threading.Lock()
        self._head_limit = capture_bytes // 5
        self._tail_limit = capture_bytes - self._head_limit
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def feed(self, chunk):
        with self._lock:
            self._total += len(chunk)
            room = self._head_limit - len(self._head)
            if room > 0:
                self._head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self._tail += chunk
                excess = len(self._tail) - self._tail_limit
                if excess > 0:
                    del self._tail[:excess]

    def text(self):
        """Decoded output; past the capture, head + marker + tail in MAX_OUTPUT_CHARS."""
        with self._lock:
            head, tail, total = bytes(self._head), bytes(self._tail), self._total
        if total == len(head) + len(tail):
            return _decode_child_output(head + tail)
        marker = (
            "\n[... output truncated: %d bytes written, showing the start and end ...]\n"
            % total
        )
        head_text = _decode_child_output(_utf8_cut_end(head))[:MAX_OUTPUT_CHARS // 4]
        room = max(0, MAX_OUTPUT_CHARS - len(head_text) - len(marker))
        tail_text = _decode_child_output(_utf8_cut_start(tail))
        return head_text + marker + (tail_text[-room:] if room else "")


class _OutputBudget:
    """Total bytes both pipes of one run wrote, against a kill threshold.

    Shared by the two reader threads (hence the lock); ``exceeded`` tells
    the runner thread to kill the tree.
    """

    def __init__(self, limit):
        self._lock = threading.Lock()
        self._limit = limit
        self._total = 0
        self.exceeded = threading.Event()

    def add(self, count):
        with self._lock:
            self._total += count
            if self._total > self._limit:
                self.exceeded.set()


def _drain_into(stream, capture, budget=None):
    read = getattr(stream, "read1", stream.read)
    try:
        while True:
            chunk = read(_READ_CHUNK_BYTES)
            if not chunk:
                return
            capture.feed(chunk)
            if budget is not None:
                budget.add(len(chunk))
    except (OSError, ValueError):
        return


def _feed_stdin(stream, data):
    try:
        if data:
            stream.write(data)
    except (OSError, ValueError):
        pass  # the child exited or closed stdin without reading it all
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _wait_watching_output(proc, deadline, budget):
    """Wait for exit until ``deadline``; "output" once ``budget`` is exceeded."""
    while True:
        remaining = deadline - time.monotonic()
        if budget.exceeded.wait(max(0.0, min(_OUTPUT_POLL_SECONDS, remaining))):
            return "output"
        if proc.poll() is not None:
            return None
        if time.monotonic() >= deadline:
            return "timeout"


def _collect_output(
    proc, input_bytes, timeout, *, capture_bytes=DEFAULT_CAPTURE_BYTES,
    kill_after_bytes=None,
):
    """Feed stdin, wait for exit and collect output: (stdout, stderr, status).

    ``status`` is None for a run that finished, "timeout", or "output" when
    the streams together passed ``kill_after_bytes`` and the tree was killed
    (only when a threshold is given; by default the excess is discarded).

    Replaces ``communicate()``, which held every byte a child printed until it
    exited: a snippet printing gigabytes exhausted host memory before
    _trim_output ever ran. Each pipe is drained into a bounded
    _StreamCapture, and the child keeps running to completion (the excess is
    discarded rather than the child killed), so a chatty but correct program
    still reports its real exit status; the timeout bounds how long it runs.

    The deadline covers what communicate() covered: the child exiting *and*
    both pipes closing, so a descendant still holding a pipe keeps the run
    open until the deadline. On timeout the tree is torn down and the output
    is what was printed in time.
    """
    deadline = time.monotonic() + timeout
    captures = (_StreamCapture(capture_bytes), _StreamCapture(capture_bytes))
    budget = None if kill_after_bytes is None else _OutputBudget(kill_after_bytes)
    readers = []
    for stream, capture in zip((proc.stdout, proc.stderr), captures, strict=True):
        if stream is not None:
            reader = owned_runtime_thread(
                target=_drain_into, args=(stream, capture, budget),
                name="sonder-code-runner-reader", daemon=True,
            )
            reader.start()
            readers.append((reader, stream))
    if proc.stdin is not None:
        owned_runtime_thread(
            target=_feed_stdin, args=(proc.stdin, input_bytes),
            name="sonder-code-runner-stdin", daemon=True,
        ).start()
    status = None
    if budget is not None:
        status = _wait_watching_output(proc, deadline, budget)
    else:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            status = "timeout"
    if status is None:
        for reader, _stream in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        if any(reader.is_alive() for reader, _stream in readers):
            status = "timeout"
    if status is not None:
        _terminate_process_tree(proc)
        # ``taskkill /T`` can report success before the process handle is
        # signalled.  Waiting on the direct handle first prevents the
        # TemporaryDirectory owner from racing a still-live interpreter that
        # has inherited the snippet directory or pipe handles.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        # Collect what is still in the pipes, as communicate(timeout=1) did.
        late = time.monotonic() + 1
        for reader, _stream in readers:
            reader.join(max(0.0, late - time.monotonic()))
    for reader, stream in readers:
        if not reader.is_alive():  # a live reader still owns its pipe
            try:
                stream.close()
            except (OSError, ValueError):
                pass
    return captures[0].text(), captures[1].text(), status


def _abort_process(proc):
    """Tear down and reap ``proc``'s tree after a failure past the spawn.

    The pipes are left to the reader threads and garbage collection: closing
    a buffered pipe blocks on the lock a reader holds while it waits in read.
    """
    try:
        _terminate_process_tree(proc)
    except Exception:  # noqa: BLE001 - keep going: the job close below still kills the tree
        logging.getLogger(__name__).warning("runner teardown failed", exc_info=True)
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _release_job(proc):
    """Close ``proc``'s Job Object exactly once (kill-on-close ends the tree)."""
    _close_windows_job(getattr(proc, "_sonder_job_handle", None))
    try:
        proc._sonder_job_handle = None
    except AttributeError:
        pass


def _limited_windows_job(proc, limits):
    """The Job Object for a RunLimits run, or None if it cannot be configured."""
    return _attach_windows_job(
        proc, active_process_limit=limits.process_limit,
        job_memory_bytes=limits.job_memory_bytes,
    )


def _posix_limit_preexec(limits, resource_module=None):
    """Build the preexec_fn for a POSIX RunLimits run without a scope.

    This is the fallback (Linux without a usable systemd scope, macOS, BSD):
    RLIMIT_NPROC = process_limit, RLIMIT_AS = job_memory_bytes and
    RLIMIT_FSIZE = file_size_bytes, unchanged from before the scope path.
    RLIMIT_NPROC is charged against every task (thread or process) of the
    real uid on Linux, and every process on BSD and macOS, not only this
    tree, and RLIMIT_AS counts reserved address space; so threaded runtimes
    (node, the JVM, Go) usually cannot start here. That is deliberate: the
    fallback keeps the old ceilings rather than loosening them.

    Everything that can fail is resolved here, in the parent: a missing
    RLIMIT_* raises OSError and the run is refused. The returned function
    only calls getrlimit/setrlimit (C calls, no Python locks), which keeps
    it safe to run between fork and exec in this multi-threaded server. A
    hard limit already below the requested one is kept, since an
    unprivileged process cannot raise it.
    """
    return _rlimit_preexec(
        (
            ("RLIMIT_NPROC", limits.process_limit),
            ("RLIMIT_AS", limits.job_memory_bytes),
            ("RLIMIT_FSIZE", limits.file_size_bytes),
        ),
        resource_module,
    )


def _rlimit_preexec(requested, resource_module=None):
    """A fork-safe preexec_fn setting each (RLIMIT name, value) soft = hard.

    Values are clamped to an existing finite hard limit in the child. A
    name this platform lacks raises OSError here, in the parent.
    """
    module = _resource if resource_module is None else resource_module
    if module is None:
        raise OSError("resource limits are not available on this platform")
    plan = []
    for name, value in requested:
        which = getattr(module, name, None)
        if which is None:
            raise OSError("%s is not available on this platform" % name)
        plan.append((which, value))
    infinity = module.RLIM_INFINITY
    getrlimit, setrlimit = module.getrlimit, module.setrlimit

    def apply_limits():
        for which, value in plan:
            _soft, hard = getrlimit(which)
            if hard != infinity:
                value = min(value, hard)
            setrlimit(which, (value, value))

    return apply_limits


def _posix_scope_preexec(limits, resource_module=None):
    """The preexec_fn for a run inside a systemd scope.

    The scope's cgroup bounds tasks and memory for the whole tree, so only
    per-process limits the cgroup does not cover remain: RLIMIT_FSIZE =
    file_size_bytes, and RLIMIT_STACK pinned (hard = the current soft
    limit) so a child cannot raise it and exec into a huge main stack;
    stack pages are charged to the cgroup either way. RLIMIT_NPROC and
    RLIMIT_AS are not set: TasksMax replaces the first, and MemoryMax the
    second (node reserves about 750 MB of address space at start and the
    JVM a quarter of RAM for its heap, so an RLIMIT_AS low enough to bound
    anything would stop them starting).
    """
    module = _resource if resource_module is None else resource_module
    if module is None:
        raise OSError("resource limits are not available on this platform")
    requested = [("RLIMIT_FSIZE", limits.file_size_bytes)]
    which_stack = getattr(module, "RLIMIT_STACK", None)
    if which_stack is None:
        raise OSError("RLIMIT_STACK is not available on this platform")
    stack_soft, _stack_hard = module.getrlimit(which_stack)
    if stack_soft != module.RLIM_INFINITY:
        requested.append(("RLIMIT_STACK", stack_soft))
    return _rlimit_preexec(requested, module)


@dataclass(frozen=True)
class _ScopeSupport:
    """Whether this host can run RunLimits children in a systemd scope.

    Immutable; computed once per process by ``_linux_scope_support``.
    ``bus_address`` is the user manager's D-Bus address (user scopes only).
    ``cpu_quota`` is whether the probe scope's cpu.max showed CPUQuota.
    ``shim_python`` runs the start shim (``_SCOPE_SHIM_SOURCE``).
    """

    available: bool
    detail: str
    systemd_run: str = ""
    systemctl: str = ""
    shim_python: str = ""
    user_scope: bool = False
    bus_address: str = ""
    cpu_quota: bool = False


_SCOPE_SUPPORT = None
_SCOPE_SUPPORT_LOCK = threading.Lock()
_SCOPE_PROBE_MEMORY_BYTES = 64 * 1024 * 1024
_SCOPE_PROBE_TASKS = 7
_SCOPE_PROBE_CPU_PERCENT = 150
# RuntimeMaxSec slack over the run timeout: the scope ends on its own even if
# this server dies mid-run and never tears it down.
_SCOPE_RUNTIME_GRACE_SECONDS = 30
# Run inside the probe scope: print the cgroup and the limits it really has,
# so a manager that accepts the properties without delegating the memory or
# pids controller is caught. memory.swap.max is absent only without swap
# accounting, which is acceptable only when no swap is active.
_SCOPE_PROBE_SOURCE = r"""
import os
cg = open('/proc/self/cgroup').read().strip().split('::', 1)[-1]
base = '/sys/fs/cgroup' + cg
def read(name):
    try:
        return open(os.path.join(base, name)).read().strip()
    except OSError:
        return 'absent'
try:
    swaps = len(open('/proc/swaps').read().strip().splitlines()) - 1
except OSError:
    swaps = 0
print(cg, read('memory.max'), read('pids.max'), read('memory.swap.max'), swaps,
      read('cpu.max').replace(' ', ':'))
"""


def _reset_scope_support():
    """Forget the cached scope probe (tests, or after the host changed)."""
    global _SCOPE_SUPPORT
    with _SCOPE_SUPPORT_LOCK:
        _SCOPE_SUPPORT = None


def _linux_scope_support():
    """The cached ``_ScopeSupport`` for this process; probes on first use.

    Thread-safe: the first caller probes under a lock (one short-lived
    probe scope, bounded by a 15 s timeout) and later callers reuse it.
    """
    global _SCOPE_SUPPORT
    with _SCOPE_SUPPORT_LOCK:
        if _SCOPE_SUPPORT is None:
            _SCOPE_SUPPORT = _probe_scope_support()
        return _SCOPE_SUPPORT


def _scope_unit_stem():
    return "sonder-run-" + os.urandom(10).hex()


def _scope_argv(
    support, unit_stem, argv, *, memory_bytes, task_limit, runtime_max_seconds,
    marker_fd, cpu_quota_percent=None,
):
    """systemd-run argv that starts ``argv`` in a new bounded transient scope.

    systemd-run creates the scope, moves itself into it and then execs the
    command, so the Popen child keeps its pid and every descendant lands in
    the scope's cgroup. ``argv[0]`` must be an absolute path.

    The command systemd-run execs is a Python shim (``_SCOPE_SHIM_SOURCE``)
    that writes one byte to the inherited pipe ``marker_fd``, closes it,
    and execs the target without the bus address the wrapper needed or the
    scope's INVOCATION_ID. The byte only says the scope started; it labels
    a run whose wrapper failed and resets the probe cache, and never decides
    teardown. The target cannot reach it: the only write end it could have
    inherited is closed before exec. (Python rather than sh because dash
    cannot redirect to a descriptor above 9, and pass_fds keeps the
    parent's number.) ``cpu_quota_percent`` None omits CPUQuota.
    """
    wrapped = [support.systemd_run]
    if support.user_scope:
        wrapped.append("--user")
    wrapped.extend((
        "--no-ask-password", "--scope", "--quiet", "--collect",
        "--unit=" + unit_stem,
        "--property=MemoryMax=%d" % memory_bytes,
        "--property=MemorySwapMax=0",
        "--property=TasksMax=%d" % task_limit,
        "--property=RuntimeMaxSec=%d" % runtime_max_seconds,
    ))
    if cpu_quota_percent is not None:
        wrapped.append("--property=CPUQuota=%d%%" % cpu_quota_percent)
    wrapped.extend((
        "--", support.shim_python, "-I", "-S", "-c", _SCOPE_SHIM_SOURCE,
        str(marker_fd), *argv,
    ))
    return wrapped


# argv: [marker fd, absolute target, target args...]. One line, no imports
# beyond os and sys, so it starts in a few milliseconds under -I -S.
_SCOPE_SHIM_SOURCE = (
    "import os, sys; fd = int(sys.argv[1]); os.write(fd, b'x'); os.close(fd); "
    "env = {k: v for k, v in os.environ.items() "
    "if k not in ('DBUS_SESSION_BUS_ADDRESS', 'INVOCATION_ID')}; "
    "os.execve(sys.argv[2], sys.argv[2:], env)"
)


def _scope_marker_seen(read_fd):
    """Whether the scope shim wrote its byte; always closes ``read_fd``.

    Called once the child has exited: the parent closed its write end
    after spawning, the shim closes its copy before exec'ing the target,
    and a systemd-run that failed has exited. The read is non-blocking in
    case a write end were somehow still open, which counts as not started.
    """
    try:
        os.set_blocking(read_fd, False)
        return os.read(read_fd, 1) == b"x"
    except BlockingIOError:
        return False
    finally:
        os.close(read_fd)


def _scope_wrapper_environment(support, environment):
    """The child environment plus what systemd-run needs to reach its manager."""
    environment = dict(environment)
    if support.user_scope:
        environment["DBUS_SESSION_BUS_ADDRESS"] = support.bus_address
    return environment


def _probe_scope_support():
    """Probe once whether a transient scope really bounds memory and tasks."""
    if not sys.platform.startswith("linux"):
        return _ScopeSupport(False, "systemd scopes are Linux-only")
    systemd_run = shutil.which("systemd-run")
    systemctl = shutil.which("systemctl")
    shim_python = sys.executable
    if not systemd_run or not systemctl:
        return _ScopeSupport(False, "systemd-run or systemctl is not on PATH")
    if not shim_python or not os.path.isabs(shim_python):
        return _ScopeSupport(False, "no absolute Python executable for the scope shim")
    user_scope = os.geteuid() != 0
    bus_address = ""
    if user_scope:
        bus_path = "/run/user/%d/bus" % os.geteuid()
        if not os.path.exists(bus_path):
            return _ScopeSupport(False, "no systemd user manager bus at %s" % bus_path)
        bus_address = "unix:path=" + bus_path
    candidate = _ScopeSupport(
        True, "", systemd_run=systemd_run, systemctl=systemctl,
        shim_python=shim_python, user_scope=user_scope, bus_address=bus_address,
    )
    unit_stem = _scope_unit_stem()
    marker_read, marker_write = os.pipe()
    try:
        argv = _scope_argv(
            candidate, unit_stem, [sys.executable, "-I", "-c", _SCOPE_PROBE_SOURCE],
            memory_bytes=_SCOPE_PROBE_MEMORY_BYTES, task_limit=_SCOPE_PROBE_TASKS,
            runtime_max_seconds=15 + _SCOPE_RUNTIME_GRACE_SECONDS,
            marker_fd=marker_write, cpu_quota_percent=_SCOPE_PROBE_CPU_PERCENT,
        )
        try:
            probe = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=15, check=False, close_fds=True, pass_fds=(marker_write,),
                env=_scope_wrapper_environment(candidate, _child_environment()),
            )
        finally:
            os.close(marker_write)
    except (OSError, subprocess.SubprocessError) as exc:
        os.close(marker_read)
        return _ScopeSupport(False, "scope probe failed: %s" % type(exc).__name__)
    started = _scope_marker_seen(marker_read)
    fields = (probe.stdout or "").split()
    if probe.returncode != 0 or len(fields) != 6 or not started:
        detail = " ".join((probe.stderr or probe.stdout or "").split())[:240]
        return _ScopeSupport(False, "scope probe failed: %s" % (detail or probe.returncode))
    cgroup, memory_max, pids_max, swap_max, active_swaps, cpu_max = fields
    if not cgroup.endswith("/%s.scope" % unit_stem):
        return _ScopeSupport(False, "probe did not run in its scope (%s)" % cgroup)
    if memory_max != str(_SCOPE_PROBE_MEMORY_BYTES) or pids_max != str(_SCOPE_PROBE_TASKS):
        return _ScopeSupport(
            False, "scope limits not enforced (memory.max=%s pids.max=%s)" % (memory_max, pids_max),
        )
    if swap_max != "0" and not (swap_max == "absent" and active_swaps == "0"):
        return _ScopeSupport(False, "scope swap is not capped (memory.swap.max=%s)" % swap_max)
    # cpu.max is "<quota> <period>"; 150% of a 100 ms period is 150000.
    cpu_quota = cpu_max == "%d:100000" % (_SCOPE_PROBE_CPU_PERCENT * 1000)
    return replace(
        candidate, cpu_quota=cpu_quota,
        detail="systemd %s scope; %s" % (
            "user" if user_scope else "system",
            "CPUQuota enforced" if cpu_quota
            else "cpu controller not applied, CPU bounded only by the timeout",
        ),
    )


def _scope_token(support, unit_stem):
    """A teardown handle for one run's scope (memory_limits' scope token)."""
    from sonder_runtime.adapters.extensions.memory_limits import _SystemdScopeToken

    environment = None
    if support.user_scope:
        environment = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": support.bus_address}

    def runner(command, **kwargs):
        return subprocess.run(command, env=environment, **kwargs)

    return _SystemdScopeToken(
        unit_name=unit_stem + ".scope", systemctl=support.systemctl,
        user_scope=support.user_scope, runner=runner,
        monotonic=time.monotonic, sleeper=time.sleep,
    )


def _stop_scope(token):
    """SIGKILL whatever is left in the run's scope and wait until it is gone.

    This is what ends descendants that left the process group with setsid():
    the scope's cgroup still holds them. Logged, not raised, if systemd does
    not confirm within the token's timeout.
    """
    result = token.quiesce(force=True)
    if not result.complete:
        logging.getLogger(__name__).warning(
            "run scope %s was not torn down: %s", token.unit_name, result.detail,
        )


# --- systemd_runner: socket-activated sonder-run@.service (run_worker.py) ---

_RUNNER_DEFAULT_SOCKET = "/run/sonder/run.sock"
_RUNNER_CONNECT_SECONDS = 5.0
_RUNNER_HELLO_SECONDS = 5.0
_RUNNER_START_SECONDS = 5.0
_RUNNER_CLOSE_SECONDS = 10.0
# Timeout for every later send and for each idle receive of the reader thread.
_RUNNER_IO_SECONDS = 5.0
_RUNNER_READ_BYTES = 65536
_RUNNER_DETAIL_CHARS = 240
# Reason -> monotonic time it was last logged; at most _RUNNER_REFUSALS_MAX
# reasons are remembered (the oldest is dropped first).
_RUNNER_REFUSALS_LOGGED = {}
_RUNNER_REFUSALS_LOCK = threading.Lock()
_RUNNER_REFUSALS_MAX = 64
_RUNNER_REFUSAL_LOG_SECONDS = 600.0
_DECIMAL_LIMIT_RE = re.compile(r"[0-9]{1,20}")
_CPU_MAX_RE = re.compile(r"([0-9]{1,20}):([0-9]{1,20})")


class _RunnerRefused(Exception):
    """The runner did not start the target; the run is refused, not retried."""


class _RunnerFallback(Exception):
    """The worker answered ``error`` before starting anything: the target
    never ran, so the run takes the next mechanism instead."""


def _runner_socket_path():
    """Where sonder-run.socket listens; read per call so tests can point it."""
    return os.environ.get("SONDER_RUNNER_SOCKET", _RUNNER_DEFAULT_SOCKET)


def _runner_supported():
    """The runner needs Linux and SCM_RIGHTS (socket.send_fds, Python 3.9+)."""
    return (
        sys.platform.startswith("linux")
        and hasattr(socket, "AF_UNIX") and hasattr(socket, "send_fds")
    )


def _connect_runner(path):
    """A connected AF_UNIX stream socket to ``path`` (5 s connect timeout)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(_RUNNER_CONNECT_SECONDS)
        sock.connect(path)
    except BaseException:
        sock.close()
        raise
    return sock


def _runner_peer_uid(sock):
    """The uid of the process that listens on the runner socket (SO_PEERCRED).

    With ``Accept=yes`` that is systemd (PID 1, uid 0); anything else is
    not the packaged socket unit.
    """
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    try:
        _pid, uid, _gid = struct.unpack("3i", creds)
    except struct.error as exc:
        raise OSError("unreadable SO_PEERCRED: %s" % exc) from None
    return uid


def _note_runner_refusal(detail, now=None):
    """Log why the runner was not used: each reason at most every 10 minutes.

    Thread-safe; remembers at most ``_RUNNER_REFUSALS_MAX`` reasons.
    """
    now = time.monotonic() if now is None else now
    with _RUNNER_REFUSALS_LOCK:
        last = _RUNNER_REFUSALS_LOGGED.get(detail)
        if last is not None and now - last < _RUNNER_REFUSAL_LOG_SECONDS:
            return
        if last is None and len(_RUNNER_REFUSALS_LOGGED) >= _RUNNER_REFUSALS_MAX:
            oldest = min(_RUNNER_REFUSALS_LOGGED, key=_RUNNER_REFUSALS_LOGGED.__getitem__)
            del _RUNNER_REFUSALS_LOGGED[oldest]
        _RUNNER_REFUSALS_LOGGED[detail] = now
    logging.getLogger(__name__).warning(
        "systemd runner not used, falling back: %s", detail,
    )


def _runner_limits_acceptable(report, limits):
    """Whether a worker's reported limits bound ``limits``: (ok, cpu_quota_enforced, detail).

    Pure. ``report`` is the hello's ``limits`` object. The cgroup must be a
    ``sonder-run@<instance>.service`` system unit (not under a user manager,
    whose files the user may rewrite); ``memory.max`` and ``pids.max`` must
    be numbers no larger than ``job_memory_bytes`` and
    ``effective_task_limit``; swap must be capped at 0, or unaccounted with
    no swap active. CPU never refuses: a quota within ``cpu_quota_percent``
    counts as enforced, anything else (``max``, absent, looser) leaves CPU
    bounded only by the timeout.
    """
    if not isinstance(report, dict):
        return False, False, "malformed limits report"
    cgroup = report.get("cgroup")
    if not isinstance(cgroup, str) or not _run_worker.is_runner_cgroup(cgroup):
        return False, False, "not a runner unit cgroup: %r" % (str(cgroup)[:_RUNNER_DETAIL_CHARS],)
    memory_max = report.get("memory_max")
    if not isinstance(memory_max, str) or not _DECIMAL_LIMIT_RE.fullmatch(memory_max):
        return False, False, "memory.max is not capped (%r)" % (str(memory_max)[:40],)
    if int(memory_max) > limits.job_memory_bytes:
        return False, False, "memory.max %s is looser than the run's %d" % (
            memory_max, limits.job_memory_bytes,
        )
    swap_max = report.get("swap_max")
    active_swaps = report.get("active_swaps")
    if swap_max != "0" and not (
        swap_max == "absent" and type(active_swaps) is int and active_swaps == 0
    ):
        return False, False, "swap is not capped (memory.swap.max=%r, active swaps %r)" % (
            str(swap_max)[:40], str(active_swaps)[:40],
        )
    pids_max = report.get("pids_max")
    if not isinstance(pids_max, str) or not _DECIMAL_LIMIT_RE.fullmatch(pids_max):
        return False, False, "pids.max is not capped (%r)" % (str(pids_max)[:40],)
    if int(pids_max) > limits.effective_task_limit:
        return False, False, "pids.max %s is looser than the run's %d" % (
            pids_max, limits.effective_task_limit,
        )
    cpu_max = report.get("cpu_max")
    match = _CPU_MAX_RE.fullmatch(cpu_max) if isinstance(cpu_max, str) else None
    cpu_enforced = bool(
        match is not None and int(match.group(2)) > 0
        and int(match.group(1)) * 100 <= limits.cpu_quota_percent * int(match.group(2))
    )
    return True, cpu_enforced, "systemd runner unit %s; %s" % (
        cgroup, "CPUQuota enforced" if cpu_enforced else "CPU bounded only by the timeout",
    )


def _encode_runner_header(header):
    """The worker's length-prefixed header frame (ValueError past 1 MiB)."""
    return _run_worker.encode_header(header)


def _send_runner_header(sock, frame, fds):
    """Send ``frame`` with ``fds`` riding only its first chunk."""
    sent = socket.send_fds(sock, [frame], list(fds))
    if sent < len(frame):
        sock.sendall(frame[sent:])


def _read_runner_hello(sock, seconds):
    """The worker's hello limits and any bytes after it; ValueError if malformed."""
    deadline = time.monotonic() + seconds
    buffer = bytearray()
    while b"\n" not in buffer:
        if len(buffer) > _run_worker.MAX_MESSAGE_BYTES:
            raise ValueError("runner hello is too long")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("no runner hello within %.0f s" % seconds)
        sock.settimeout(remaining)
        chunk = sock.recv(_RUNNER_READ_BYTES)
        if not chunk:
            raise ValueError("runner closed the connection before its hello")
        buffer += chunk
    line, _newline, rest = bytes(buffer).partition(b"\n")
    if len(line) > _run_worker.MAX_MESSAGE_BYTES:
        raise ValueError("runner hello is too long")
    hello = json.loads(line.decode("utf-8"))
    if not isinstance(hello, dict) or hello.get("v") != _run_worker.PROTOCOL_VERSION \
            or type(hello.get("v")) is not int or not isinstance(hello.get("limits"), dict):
        raise ValueError("runner hello is not protocol version %d" % _run_worker.PROTOCOL_VERSION)
    return hello["limits"], rest


def _open_runner(limits):
    """A verified ``_RunnerSession``, or None to use the next mechanism.

    Linux only; the socket must exist (no connect attempt otherwise), and
    its listener must be root (SO_PEERCRED: systemd owns an ``Accept=yes``
    socket), so a socket some other user put at that path is never used.
    The worker's hello must arrive within 5 s and its limits must pass
    ``_runner_limits_acceptable``; any failure closes the connection (the
    worker then exits without starting anything) and returns None.
    """
    if not _runner_supported():
        return None
    path = _runner_socket_path()
    if not path or not os.path.exists(path):
        return None
    try:
        sock = _connect_runner(path)
    except OSError as exc:
        _note_runner_refusal("cannot connect to %s: %s" % (path, type(exc).__name__))
        return None
    try:
        peer_uid = _runner_peer_uid(sock)
        if peer_uid != 0:
            sock.close()
            _note_runner_refusal("runner socket %s is served by uid %s, not root" % (path, peer_uid))
            return None
        report, rest = _read_runner_hello(sock, _RUNNER_HELLO_SECONDS)
        ok, cpu_enforced, detail = _runner_limits_acceptable(report, limits)
        if not ok:
            sock.close()
            _note_runner_refusal(detail)
            return None
        sock.settimeout(_RUNNER_IO_SECONDS)
        return _RunnerSession(
            sock, rest, cpu_quota_enforced=cpu_enforced, detail=detail,
            cgroup=report["cgroup"],
        )
    except (OSError, ValueError) as exc:
        sock.close()
        _note_runner_refusal("runner handshake failed: %s" % (
            " ".join(str(exc).split())[:_RUNNER_DETAIL_CHARS] or type(exc).__name__,
        ))
        return None
    except BaseException:
        sock.close()
        raise


class _RunnerSession:
    """One connection to sonder-run.socket: one worker, at most one target.

    Owned by the ``_run_process`` call that opened it, which must call
    ``close()`` (idempotent) on every path. Thread affinity: ``start``,
    ``send_kill`` and ``close`` are called from the run's thread; one daemon
    reader thread receives the worker's lines. Only the reader closes the
    socket, and it does so under ``_send_lock``, so a send never reaches a
    reused fd; worker state lives under ``_cond``. ``cgroup`` is the
    instance's cgroup from the hello, which ``_runner_limits_acceptable``
    validated before any untrusted code ran; ``close`` kills it from here if
    the worker does not confirm teardown.
    """

    def __init__(self, sock, pending=b"", *, cpu_quota_enforced=False, detail="", cgroup=""):
        self.cpu_quota_enforced = cpu_quota_enforced
        self.detail = detail
        self.cgroup = cgroup
        self._sock = sock
        self._send_lock = threading.Lock()
        self._sock_closed = False
        self._cond = threading.Condition()
        self._started_pid = None
        self._error = None
        self._returncode = None
        self._lost = False
        self._gone = None
        self._ended = False
        self._header_sent = False
        self._closed = False
        self._reader = owned_runtime_thread(
            target=self._read_loop, args=(bytes(pending),),
            name="sonder-code-runner-worker", daemon=True,
        )
        self._reader.start()

    # -- reader thread --------------------------------------------------

    def _read_loop(self, pending):
        buffer = bytearray(pending)
        try:
            while True:
                newline = buffer.find(b"\n")
                while newline >= 0:
                    line = bytes(buffer[:newline])
                    del buffer[:newline + 1]
                    if not self._handle_line(line):
                        return  # protocol violation: treat as a lost worker
                    newline = buffer.find(b"\n")
                if len(buffer) > _run_worker.MAX_MESSAGE_BYTES:
                    return
                try:
                    chunk = self._sock.recv(_RUNNER_READ_BYTES)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
        finally:
            with self._send_lock:
                self._sock_closed = True
                try:
                    self._sock.close()
                except OSError:
                    pass
            with self._cond:
                self._ended = True
                if self._returncode is None:
                    # The worker went away before reporting an exit status
                    # (the target killed it, or the unit hit RuntimeMaxSec).
                    self._returncode = -9
                    self._lost = True
                self._cond.notify_all()

    def _handle_line(self, line):
        try:
            message = json.loads(line.decode("utf-8"))
        except ValueError:
            return False
        if not isinstance(message, dict) or len(message) != 1:
            return False
        (key, value), = message.items()
        with self._cond:
            try:
                if key == "started":
                    if type(value) is not int or value <= 0 or self._started_pid is not None \
                            or self._error is not None:
                        return False
                    self._started_pid = value
                elif key == "error":
                    if not isinstance(value, str) or self._started_pid is not None:
                        return False
                    self._error = " ".join(value.split())[:_RUNNER_DETAIL_CHARS] or "unspecified"
                elif key == "exit":
                    if type(value) is not int or self._started_pid is None:
                        return False
                    if self._returncode is None:
                        self._returncode = value
                elif key == "gone":
                    if type(value) is not bool:
                        return False
                    self._gone = value
                else:
                    return False
                return True
            finally:
                self._cond.notify_all()

    # -- run thread ------------------------------------------------------

    def _send(self, data):
        with self._send_lock:
            if self._sock_closed:
                return False
            try:
                self._sock.sendall(data)
                return True
            except OSError:
                return False

    def start(self, argv, *, cwd, env, timeout, file_size_bytes):
        """Send the header and the target's pipes; a ``_RunnerProcess`` once started.

        Raises ``_RunnerFallback`` when the worker answers ``error`` before
        starting anything (bad header, spawn failure): the target never ran.
        Raises ``_RunnerRefused`` when the connection fails or no start is
        confirmed within 5 s: the target may be running anyway (it can stop
        its worker between exec and the ``started`` report), so that run is
        refused rather than retried elsewhere, and ``close`` kills the
        instance's cgroup from this process whether or not ``started`` came.
        """
        try:
            frame = _encode_runner_header({
                "argv": list(argv), "cwd": cwd, "env": dict(env),
                "timeout": float(timeout), "file_size_bytes": int(file_size_bytes),
            })
        except (TypeError, ValueError) as exc:
            raise _RunnerRefused("run header: %s" % exc) from None
        ours = []  # parent ends: stdin write, stdout read, stderr read
        theirs = []  # the target's ends: stdin read, stdout write, stderr write
        streams = []
        try:
            for index in range(3):
                read_fd, write_fd = os.pipe()
                ours.append(write_fd if index == 0 else read_fd)
                theirs.append(read_fd if index == 0 else write_fd)
            with self._send_lock:
                if self._sock_closed:
                    raise _RunnerRefused("the runner closed the connection")
                self._header_sent = True
                try:
                    _send_runner_header(self._sock, frame, theirs)
                except OSError as exc:
                    raise _RunnerRefused("could not send the run header: %s" % exc) from None
            # The worker holds its own copies now; ours would keep the
            # target's stdin open and its output pipes from ever closing.
            _close_fd_list(theirs)
            pid = self._wait_started(_RUNNER_START_SECONDS)
            while ours:
                streams.append(open(ours[0], "wb" if not streams else "rb"))
                del ours[0]  # the file object owns it now
        except BaseException:
            _close_fd_list(theirs)
            _close_fd_list(ours)
            for stream in streams:
                try:
                    stream.close()
                except OSError:
                    pass
            raise
        return _RunnerProcess(self, list(argv), pid, *streams)

    def _wait_started(self, seconds):
        end = time.monotonic() + seconds
        with self._cond:
            while self._started_pid is None and self._error is None and not self._ended:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise _RunnerRefused("no start confirmation within %.0f s" % seconds)
                self._cond.wait(remaining)
            if self._started_pid is not None:
                return self._started_pid
            if self._error is not None:
                # The worker sends error only before it spawns (and closes
                # the connection); an error after a start is a protocol
                # violation and ends as a lost worker instead.
                raise _RunnerFallback(self._error)
        raise _RunnerRefused("the runner closed the connection before starting the program")

    @property
    def returncode(self):
        with self._cond:
            return self._returncode

    @property
    def lost(self):
        """True when the worker went away before reporting the exit status."""
        with self._cond:
            return self._lost

    @property
    def gone(self):
        with self._cond:
            return self._gone

    def wait_exit(self, timeout, args):
        end = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._returncode is None:
                if end is None:
                    self._cond.wait()
                    continue
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                self._cond.wait(remaining)
            return self._returncode

    def send_kill(self):
        """Ask the worker to SIGKILL everything in its cgroup (idempotent)."""
        if self._header_sent:
            self._send(b"kill\n")

    def close(self):
        """End the run: kill, half-close, wait up to 10 s for ``gone`` or EOF.

        Idempotent. Once the header (and the target's pipes) went out, a
        target may be running even if ``started`` never arrived: it can stop
        or kill its worker right after exec. So unless the worker answered
        ``error`` (nothing was started) or confirmed an empty cgroup
        (``gone`` true), this process SIGKILLs every pid still in the
        instance's cgroup, worker included, so the instance ends and its
        MaxConnections slot frees instead of lasting until RuntimeMaxSec.
        The cgroup is the hello's, validated before the header was sent.
        Logs a warning when it had to do that, and whether it emptied.
        """
        with self._cond:
            if self._closed:
                return
            self._closed = True
        self.send_kill()
        with self._send_lock:
            if not self._sock_closed:
                try:
                    self._sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        end = time.monotonic() + _RUNNER_CLOSE_SECONDS
        with self._cond:
            while self._gone is None and not self._ended:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            started, gone, error = self._started_pid, self._gone, self._error
        with self._send_lock:
            if not self._sock_closed:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)  # wakes the reader
                except OSError:
                    pass
        self._reader.join(2.0)
        if self._header_sent and error is None and gone is not True:
            emptied = _kill_runner_cgroup(self.cgroup)
            logging.getLogger(__name__).warning(
                "runner did not confirm teardown (target pid %s, gone=%r); the server %s %s",
                started if started is not None else "unreported", gone,
                "emptied its cgroup" if emptied else "could not empty its cgroup",
                self.cgroup,
            )


def _kill_runner_cgroup(cgroup):
    """SIGKILL every pid in a runner instance's cgroup from the server.

    ``cgroup`` comes from the worker's hello, recorded before any untrusted
    code ran; ``kill_cgroup_members`` refuses anything that is not a runner
    unit cgroup and checks each pid's membership through a pidfd before the
    kill. Nothing is excluded: the worker goes too. True once empty.
    """
    try:
        return _run_worker.kill_cgroup_members(cgroup or "")
    except ValueError:
        logging.getLogger(__name__).warning(
            "not killing %r: not a runner unit cgroup", str(cgroup)[:_RUNNER_DETAIL_CHARS],
        )
        return False


def _close_fd_list(fds):
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass
    del fds[:]


class _RunnerProcess:
    """Popen-shaped view of a target started by the runner worker.

    Lets ``_collect_output`` and ``_abort_process`` run unchanged. ``pid``
    is the target's pid as the worker saw it; it is not this process's
    child, so only the worker signals it (``kill`` asks the worker to kill
    the whole cgroup). ``returncode`` is the worker's ``exit`` report, or
    -9 once the connection ended without one. The streams are owned here
    and closed by ``_collect_output`` as for a real Popen.
    """

    def __init__(self, session, args, pid, stdin, stdout, stderr):
        self.args = args
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self._session = session
        self._sonder_job_handle = None

    @property
    def returncode(self):
        return self._session.returncode

    @property
    def lost(self):
        return self._session.lost

    def poll(self):
        return self._session.returncode

    def wait(self, timeout=None):
        return self._session.wait_exit(timeout, self.args)

    def kill(self):
        self._session.send_kill()

    terminate = kill


def _limits_mechanism():
    """How RunLimits are enforced here: windows_job, systemd_scope or rlimit."""
    if os.name == "nt":
        return "windows_job"
    if _linux_scope_support().available:
        return "systemd_scope"
    return "rlimit"


def _run_process(cmd, cwd, stdin, timeout, language, limits=None):
    """Run ``cmd``; with ``limits`` the result also names ``limits_mechanism``.

    On Linux a usable runner unit comes first (``systemd_runner``), then
    ``_limits_mechanism()``'s choice. A worker that answers ``error``
    before starting anything (the target never ran) also hands the run to
    the next mechanism.
    """
    if limits is None:
        return _run_child(cmd, cwd, stdin, timeout, language)
    runner = _open_runner(limits) if os.name != "nt" else None
    try:
        result = None
        if runner is not None:
            mechanism = "systemd_runner"
            try:
                result = _run_child(
                    cmd, cwd, stdin, timeout, language, limits=limits, mechanism=mechanism,
                    runner=runner,
                )
            except _RunnerFallback as exc:
                runner.close()
                runner = None
                _note_runner_refusal("runner could not start the program: %s" % exc)
        if result is None:
            mechanism = _limits_mechanism()
            result = _run_child(
                cmd, cwd, stdin, timeout, language, limits=limits, mechanism=mechanism,
            )
    finally:
        if runner is not None:
            # _run_child already closed it past the spawn; this covers its
            # early returns (idempotent).
            runner.close()
    return {**result, "limits_mechanism": mechanism}


def _run_child(cmd, cwd, stdin, timeout, language, limits=None, mechanism=None, runner=None):
    if language == "bash" and not sonder_paths.bash_executable():
        return _error_result(language, cwd, timeout, SUPPORTED_LANGUAGES[language]["missing"])
    # Encode before anything is spawned: a failure here (an unpaired surrogate
    # cannot be utf-8) used to escape after the child and its job existed,
    # leaving both live.
    try:
        input_bytes = (stdin or "").encode("utf-8")
    except UnicodeEncodeError as exc:
        return _error_result(
            language, cwd, timeout, "stdin is not encodable as UTF-8: %s" % exc,
        )
    launch = cmd
    scope = None
    marker_read = marker_write = None
    scope_started = None
    try:
        popen_kwargs = {
            "cwd": cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            # Binary pipes: this lane runs several languages with different
            # output encodings, so the decode is done per-payload by
            # _decode_child_output rather than pinned to one codec here.
            "text": False,
            "env": _child_environment(),
            # Model-authored code must not inherit ambient server handles.
            "close_fds": True,
        }
        if os.name == "nt":
            # Start suspended so the child cannot spawn descendants before the
            # Job Object (and any RunLimits) is attached.
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | _CREATE_SUSPENDED
            )
        else:
            popen_kwargs["start_new_session"] = True
            if runner is not None:
                # The worker execs an absolute path: resolve here, as the
                # scope branch does, so a missing interpreter gets the
                # runner's clean message.
                program = shutil.which(cmd[0], path=popen_kwargs["env"].get("PATH")) if cmd else None
                if program is None:
                    raise FileNotFoundError(cmd[0] if cmd else "(empty)")
                launch = [program, *cmd[1:]]
            elif limits is not None and mechanism == "systemd_scope":
                support = _linux_scope_support()
                # Resolve here: the shim execs an absolute path, and a missing
                # interpreter should get the runner's clean message.
                program = shutil.which(cmd[0], path=popen_kwargs["env"].get("PATH")) if cmd else None
                if program is None:
                    raise FileNotFoundError(cmd[0] if cmd else "(empty)")
                scope_stem = _scope_unit_stem()
                marker_read, marker_write = os.pipe()
                launch = _scope_argv(
                    support, scope_stem, [program, *cmd[1:]],
                    memory_bytes=limits.job_memory_bytes,
                    task_limit=limits.effective_task_limit,
                    runtime_max_seconds=int(math.ceil(timeout)) + _SCOPE_RUNTIME_GRACE_SECONDS,
                    marker_fd=marker_write,
                    cpu_quota_percent=limits.cpu_quota_percent if support.cpu_quota else None,
                )
                popen_kwargs["pass_fds"] = (marker_write,)
                popen_kwargs["env"] = _scope_wrapper_environment(support, popen_kwargs["env"])
                popen_kwargs["preexec_fn"] = _posix_scope_preexec(limits)
                scope = _scope_token(support, scope_stem)
            elif limits is not None:
                popen_kwargs["preexec_fn"] = _posix_limit_preexec(limits)
        try:
            if runner is not None:
                proc = runner.start(
                    launch, cwd=cwd, env=popen_kwargs["env"], timeout=timeout,
                    file_size_bytes=limits.file_size_bytes,
                )
            else:
                proc = subprocess.Popen(
                    launch,
                    **popen_kwargs,
                )
        finally:
            if marker_write is not None:
                os.close(marker_write)
    except _RunnerRefused as exc:
        # The connection failed or the start was not confirmed in time: the
        # target may be running with its worker frozen. Refuse (do not run
        # it a second time elsewhere); _run_process's close() kills the
        # instance's cgroup from here, started report or not.
        return _error_result(
            language, cwd, timeout,
            "could not apply run limits (runner): %s; refusing to run" % exc,
        )
    except FileNotFoundError:
        if marker_read is not None:
            os.close(marker_read)
        missing = SUPPORTED_LANGUAGES.get(language, {}).get(
            "missing", "executable not found: %s" % (cmd[0] if cmd else "(empty)")
        )
        return _error_result(language, cwd, timeout, missing)
    except (OSError, subprocess.SubprocessError) as exc:
        if marker_read is not None:
            os.close(marker_read)
        if limits is None:
            raise
        # Missing rlimit support, or the child's preexec_fn failed to set
        # them: refuse rather than run without the limits.
        return _error_result(
            language, cwd, timeout, "could not apply run limits; refusing to run: %s" % exc,
        )
    collect = {}
    if limits is not None:
        collect = {
            "capture_bytes": limits.capture_bytes_per_stream,
            "kill_after_bytes": limits.kill_after_total_bytes,
        }
    # Everything past the spawn owns a live child: any exception (including
    # KeyboardInterrupt) tears the tree down and reaps it before propagating,
    # and the job is closed exactly once on every path.
    try:
        proc._sonder_job_handle = None
        if limits is not None and os.name == "nt":
            proc._sonder_job_handle = _limited_windows_job(proc, limits)
            if not proc._sonder_job_handle:
                _abort_process(proc)
                return _error_result(
                    language, cwd, timeout,
                    "could not apply run limits (Windows job object); refusing to run",
                )
            _resume_windows_process(proc)
        else:
            proc._sonder_job_handle = _attach_windows_job(proc)
            if os.name == "nt" and isinstance(proc, _REAL_POPEN):
                _resume_windows_process(proc)
        stdout, stderr, status = _collect_output(proc, input_bytes, timeout, **collect)
    except BaseException:
        _abort_process(proc)
        raise
    finally:
        if os.name != "nt" and isinstance(proc, _REAL_POPEN):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        if scope is not None:
            # Always, by our own random unit name: the cgroup also holds
            # descendants that left the process group. Nothing the target
            # can write, delete or print decides whether this runs.
            _stop_scope(scope)
        if runner is not None:
            # Always: the worker SIGKILLs everything left in its cgroup
            # (setsid() descendants included) before the result is built.
            runner.close()
        if marker_read is not None:
            scope_started = _scope_marker_seen(marker_read)
        _release_job(proc)
    if scope_started is False:
        # No byte from the shim: systemd-run exited before exec'ing it, so the
        # target never ran (the target cannot reach the pipe, so it cannot
        # fake this either way). Label the run as refused and re-probe next
        # time, since the manager may have gone.
        _reset_scope_support()
        detail = " ".join(_decode_child_output(stderr).split())[:240]
        return _error_result(
            language, cwd, timeout,
            "could not apply run limits (systemd scope did not start); refusing to run: %s"
            % (detail or "systemd-run exited %s" % proc.returncode),
        )
    if status == "output":
        return {
            **_error_result(
                language, cwd, timeout,
                "output exceeded %d bytes; process killed" % limits.kill_after_total_bytes,
            ),
            "stdout": _trim_output(stdout),
            "stderr": _trim_output(stderr),
        }
    if status == "timeout":
        timeout_exc = subprocess.TimeoutExpired(
            cmd, timeout,
            output=_decode_child_output(stdout),
            stderr=_decode_child_output(stderr),
        )
        return _timeout_result(language, cwd, timeout, timeout_exc)
    if runner is not None and proc.lost:
        # The connection ended without an exit report: the target killed
        # its worker, or the unit hit RuntimeMaxSec. Never a success.
        return {
            **_error_result(
                language, cwd, timeout,
                "runner ended before the program reported its exit status",
            ),
            "returncode": -9,
            "stdout": _trim_output(stdout),
            "stderr": _trim_output(stderr),
        }
    completed = subprocess.CompletedProcess(
        cmd, proc.returncode,
        _decode_child_output(stdout), _decode_child_output(stderr),
    )
    return _completed_result(completed, language, cwd, timeout)


class _WindowRegistry:
    """Detached /runwindow consoles this runtime launched and still owns.

    Each console's process tree sits in a Job Object (kill-on-close, bounded
    process count) and has a lifetime timer; when the timer fires the tree
    is torn down.  A console the user closed is reaped on the next launch,
    which closes its job and so ends anything it left running.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._windows = {}

    def reap(self):
        with self._lock:
            self._reap_locked()

    def _reap_locked(self):
        for key, window in list(self._windows.items()):
            poll = getattr(window["proc"], "poll", None)
            if poll is not None and poll() is not None:
                self._release_locked(key)

    def _release_locked(self, key):
        window = self._windows.pop(key, None)
        if window is None:
            return
        window["timer"].cancel()
        _close_windows_job(window["job"])
        try:
            window["proc"]._sonder_job_handle = None
        except AttributeError:
            pass

    def live_count(self):
        with self._lock:
            self._reap_locked()
            return len(self._windows)

    def live_dirs(self):
        with self._lock:
            return {os.path.realpath(w["run_dir"]) for w in self._windows.values()}

    def launch(self, start, run_dir):
        """Start one console via ``start()`` if the live quota allows it."""
        with self._lock:
            self._reap_locked()
            if len(self._windows) >= RUN_WINDOW_MAX_LIVE:
                return None
            proc = start()
            job = _attach_windows_job(proc, active_process_limit=RUN_WINDOW_MAX_PROCESSES)
            if not job:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    logging.getLogger(__name__).warning(
                        "could not terminate uncontained runwindow console", exc_info=True)
                raise OSError("could not attach runwindow console to a bounded Windows job")
            try:
                _resume_windows_process(proc)
            except Exception as exc:  # noqa: BLE001 - never leave a failed resume registered
                _close_windows_job(job)
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass
                raise OSError("could not resume contained runwindow console") from exc
            try:
                proc._sonder_job_handle = job
            except AttributeError:
                pass
            key = id(proc)
            timer = threading.Timer(
                RUN_WINDOW_LIFETIME_SECONDS, self._expire, args=(key,))
            timer.daemon = True
            self._windows[key] = {
                "proc": proc, "job": job, "timer": timer, "run_dir": run_dir,
            }
            timer.start()
            return proc

    def _expire(self, key):
        with self._lock:
            window = self._windows.get(key)
            if window is None:
                return
            try:
                _terminate_process_tree(window["proc"])
            except Exception:  # noqa: BLE001 - teardown is best effort; the job still closes
                logging.getLogger(__name__).warning(
                    "runwindow lifetime teardown failed", exc_info=True)
            # The teardown closes the job it terminated and clears the proc's
            # handle. Closing window["job"] again in the release would hit a
            # handle value Windows may already have reused (another console's
            # job, or any handle in this process), so drop it here.
            if getattr(window["proc"], "_sonder_job_handle", window["job"]) is None:
                window["job"] = None
            try:
                self._release_locked(key)
            except Exception:  # noqa: BLE001 - never kill the timer thread
                logging.getLogger(__name__).warning(
                    "runwindow lifetime release failed", exc_info=True)

    def shutdown(self):
        """Cancel every lifetime timer and release every owned console."""
        with self._lock:
            for key in list(self._windows):
                self._release_locked(key)


_WINDOWS = _WindowRegistry()


def _run_window_base():
    base = os.environ.get(RUN_WINDOW_DIR_ENV, "").strip()
    if not base:
        home = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        base = os.path.join(home, "sonder", "runs")
    return base


def _prune_run_dirs(base, keep):
    """Delete the oldest generated run dirs so at most ``keep`` remain.

    Only ``sonder-window-*`` directories are considered, never symlinks,
    and never the run directory of a console this runtime still owns.
    Returns how many generated run directories remain afterwards.
    """
    live = _WINDOWS.live_dirs()
    entries = []
    try:
        with os.scandir(base) as listing:
            for entry in listing:
                if not entry.name.startswith(_RUN_WINDOW_PREFIX):
                    continue
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    entries.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.path))
                except OSError:
                    continue
    except OSError:
        return 0
    entries.sort()
    remaining = len(entries)
    for _mtime, path in entries:
        if remaining <= keep:
            break
        if os.path.realpath(path) in live:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            remaining -= 1
    return remaining


def _persistent_run_dir():
    base = _run_window_base()
    os.makedirs(base, exist_ok=True)
    # Leave room for the directory about to be created.
    if _prune_run_dirs(base, RUN_WINDOW_MAX_RETAINED_DIRS - 1) >= RUN_WINDOW_MAX_RETAINED_DIRS:
        raise _RunWindowQuota(
            "%d /runwindow run directories under %s are still in use; close "
            "open consoles or remove old run directories"
            % (RUN_WINDOW_MAX_RETAINED_DIRS, base)
        )
    return tempfile.mkdtemp(prefix=_RUN_WINDOW_PREFIX, dir=base)


class _RunWindowQuota(RuntimeError):
    """A /runwindow lifecycle quota refused a new console."""


def _live_quota_message():
    return (
        "%d /runwindow consoles are already open (limit %d); close one before "
        "launching another" % (RUN_WINDOW_MAX_LIVE, RUN_WINDOW_MAX_LIVE)
    )


_UNSAFE_BATCH_PATH_RE = re.compile(r'[&|<>^%!()"\r\n]')


def _bat_quote(value):
    return '"%s"' % str(value).replace('"', "").replace("%", "%%")


def _write_launcher(run_dir, lines):
    path = os.path.join(run_dir, "launch.bat")
    with open(path, "w", encoding="utf-8") as f:
        f.write("@echo off\r\n")
        f.write("cd /d %s\r\n" % _bat_quote(run_dir))
        for line in lines:
            f.write(line.rstrip() + "\r\n")
    return path


def _launch_console(launcher, cwd, language, timeout):
    if os.name != "nt":
        return _error_result(
            language,
            cwd,
            timeout,
            "/runwindow is only available on Windows consoles",
        )
    def start():
        return subprocess.Popen(
            ["cmd", "/k", launcher],
            cwd=cwd,
            creationflags=(getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                           | getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)),
            env=_child_environment(),
            # A detached window is still executing model-authored code.  It
            # has no legitimate reason to inherit the host's other handles.
            close_fds=True,
        )

    try:
        proc = _WINDOWS.launch(start, os.path.dirname(launcher) or cwd)
    except FileNotFoundError:
        return _error_result(language, cwd, timeout, "cmd.exe not found")
    except OSError as exc:
        return _error_result(language, cwd, timeout, str(exc))
    if proc is None:
        return _error_result(language, cwd, timeout, _live_quota_message())
    return {
        "ok": True,
        "returncode": None,
        "stdout": "launched in a separate console window (pid %s)" % proc.pid,
        "stderr": "",
        "language": language,
        "cwd": cwd,
        "timeout": timeout,
        "error": "",
        "detached": True,
        "pid": proc.pid,
        "run_dir": os.path.dirname(launcher),
        # ``timeout`` bounded compile/launch only; this bounds the console.
        "window_lifetime": RUN_WINDOW_LIFETIME_SECONDS,
    }


def _cpp_compiler():
    for exe in ("g++", "clang++", "cl"):
        path = shutil.which(exe)
        if path:
            return exe, path
    vcvars = _find_visual_studio_vcvars()
    if vcvars:
        return "msvc-vcvars", vcvars
    return None, None


def _find_visual_studio_vcvars():
    override = os.environ.get("SONDER_VCVARS64", "").strip()
    if override and os.path.isfile(override):
        return override

    vswhere = shutil.which("vswhere")
    if not vswhere:
        candidate = os.path.join(
            sonder_paths.windows_program_files(x86=True),
            "Microsoft Visual Studio",
            "Installer",
            "vswhere.exe",
        )
        if os.path.isfile(candidate):
            vswhere = candidate
    if vswhere:
        try:
            proc = subprocess.run(
                [
                    vswhere,
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                # Same forced-utf-8 child as the model-code lane above; an
                # install path outside cp1252 must not be silently mangled.
                encoding="utf-8",
                errors="replace",
                timeout=5,
                env=_child_environment(),
            )
            install = (proc.stdout or "").strip().splitlines()
            if install:
                joiner = ntpath.join if "\\" in install[0] or ":" in install[0] else os.path.join
                vcvars = joiner(install[0], "VC", "Auxiliary", "Build", "vcvars64.bat")
                if os.path.isfile(vcvars):
                    return vcvars
        except (OSError, subprocess.SubprocessError):
            pass

    roots = [
        os.path.join(sonder_paths.windows_program_files(), "Microsoft Visual Studio", "*", "*"),
        os.path.join(sonder_paths.windows_program_files(x86=True), "Microsoft Visual Studio", "*", "*"),
    ]
    for root in roots:
        matches = sorted(
            glob.glob(os.path.join(root, "VC", "Auxiliary", "Build", "vcvars64.bat")),
            reverse=True,
        )
        for path in matches:
            if os.path.isfile(path):
                return path
    return None


def _msvc_compile_result(vcvars, sources, exe, cwd, timeout, language):
    bat = os.path.join(cwd, "sonder_build_msvc.bat")
    quoted_sources = " ".join(_bat_quote(src) for src in sources)
    flags = "/nologo /std:c11" if language == "c" else "/nologo /EHsc /std:c++17"
    with open(bat, "w", encoding="utf-8") as f:
        f.write(
            "@echo off\r\n"
            "call %s >nul\r\n"
            "cl %s /Fe:%s %s\r\n"
            % (_bat_quote(vcvars), flags, _bat_quote(exe), quoted_sources)
        )
    return _run_process(["cmd", "/c", bat], cwd, "", timeout, language)


def _c_compiler():
    for candidate in ("gcc", "clang", "cl"):
        found = shutil.which(candidate)
        if found:
            return candidate, found
    if os.name == "nt":
        vcvars = _find_visual_studio_vcvars()
        if vcvars:
            return "msvc-vcvars", vcvars
    return None, None


def _run_c(path, tmp, stdin, timeout, cwd):
    name, compiler = _c_compiler()
    if not compiler:
        return _error_result("c", cwd, timeout, SUPPORTED_LANGUAGES["c"]["missing"])
    exe_name = "snippet.exe" if os.name == "nt" or name in ("msvc-vcvars", "cl") else "snippet"
    exe = os.path.join(tmp, exe_name)
    if name == "msvc-vcvars":
        compile_result = _msvc_compile_result(compiler, [path], exe, tmp, timeout, "c")
    elif name == "cl":
        compile_cmd = [compiler, "/nologo", "/std:c11", "/Fe:" + exe, path]
        compile_result = _run_process(compile_cmd, tmp, "", timeout, "c")
    else:
        compile_cmd = [compiler, "-std=c11", path, "-o", exe]
        compile_result = _run_process(compile_cmd, tmp, "", timeout, "c")
    if not compile_result.get("ok"):
        return compile_result
    return _run_process([exe], cwd, stdin, timeout, "c")


def _run_kotlin(path, tmp, stdin, timeout, cwd):
    kotlinc = shutil.which("kotlinc")
    java_exe = shutil.which("java")
    if kotlinc and java_exe:
        jar = os.path.join(tmp, "snippet.jar")
        compile_result = _run_process(
            [kotlinc, path, "-include-runtime", "-d", jar],
            tmp, "", timeout, "kotlin",
        )
        if not compile_result.get("ok"):
            return compile_result
        return _run_process([java_exe, "-jar", jar], cwd, stdin, timeout, "kotlin")
    kotlin_exe = shutil.which("kotlin")
    if kotlin_exe:
        return _run_process([kotlin_exe, path], cwd, stdin, timeout, "kotlin")
    return _error_result("kotlin", cwd, timeout, SUPPORTED_LANGUAGES["kotlin"]["missing"])


def _run_cpp(path, tmp, stdin, timeout, cwd):
    name, compiler = _cpp_compiler()
    if not compiler:
        return _error_result("cpp", cwd, timeout, SUPPORTED_LANGUAGES["cpp"]["missing"])
    exe_name = "snippet.exe" if os.name == "nt" or name in ("msvc-vcvars", "cl") else "snippet"
    exe = os.path.join(tmp, exe_name)
    if name == "msvc-vcvars":
        compile_result = _msvc_compile_result(compiler, [path], exe, tmp, timeout, "cpp")
    elif name == "cl":
        compile_cmd = [compiler, "/nologo", "/EHsc", "/std:c++17", "/Fe:" + exe, path]
        compile_result = _run_process(compile_cmd, tmp, "", timeout, "cpp")
    else:
        compile_cmd = [compiler, "-std=c++17", path, "-o", exe]
        compile_result = _run_process(compile_cmd, tmp, "", timeout, "cpp")
    if not compile_result.get("ok"):
        return compile_result
    run_result = _run_process([exe], cwd, stdin, timeout, "cpp")
    run_result["stdout"] = _trim_output(
        (compile_result.get("stdout") or "") + (("\n" + run_result["stdout"]) if run_result.get("stdout") else "")
    )
    run_result["stderr"] = _trim_output(
        (compile_result.get("stderr") or "") + (("\n" + run_result["stderr"]) if run_result.get("stderr") else "")
    )
    return run_result


def _compile_cpp_for_window(path, run_dir, timeout):
    name, compiler = _cpp_compiler()
    if not compiler:
        return _error_result("cpp", run_dir, timeout, SUPPORTED_LANGUAGES["cpp"]["missing"]), ""
    exe = os.path.join(run_dir, "snippet.exe")
    if name == "msvc-vcvars":
        result = _msvc_compile_result(compiler, [path], exe, run_dir, timeout, "cpp")
    elif name == "cl":
        result = _run_process(
            [compiler, "/nologo", "/EHsc", "/std:c++17", "/Fe:" + exe, path],
            run_dir,
            "",
            timeout,
            "cpp",
        )
    else:
        result = _run_process(
            [compiler, "-std=c++17", path, "-o", exe],
            run_dir,
            "",
            timeout,
            "cpp",
        )
    return result, exe


def _run_rust(path, tmp, stdin, timeout, cwd):
    rustc = shutil.which("rustc")
    if not rustc:
        return _error_result(
            "rust", cwd, timeout, SUPPORTED_LANGUAGES["rust"]["missing"]
        )
    exe = os.path.join(tmp, "snippet.exe" if os.name == "nt" else "snippet.bin")
    compile_result = _run_process(
        [rustc, "-O", "--edition", "2021", path, "-o", exe],
        tmp, "", timeout, "rust",
    )
    if not compile_result["ok"]:
        compile_result["error"] = compile_result.get("error") or "rust compilation failed"
        return compile_result
    return _run_process([exe], cwd, stdin, timeout, "rust")


def _run_csharp(path, tmp, stdin, timeout, cwd):
    csc = shutil.which("csc")
    if csc:
        exe = os.path.join(tmp, "snippet.exe")
        compile_result = _run_process([csc, "/nologo", "/out:" + exe, path], tmp, "", timeout, "csharp")
        if not compile_result.get("ok"):
            return compile_result
        return _run_process([exe], cwd, stdin, timeout, "csharp")
    dotnet = shutil.which("dotnet")
    if not dotnet:
        return _error_result("csharp", cwd, timeout, SUPPORTED_LANGUAGES["csharp"]["missing"])
    project = os.path.join(tmp, "Snippet.csproj")
    with open(project, "w", encoding="utf-8") as f:
        f.write(
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            '  <PropertyGroup>\n'
            '    <OutputType>Exe</OutputType>\n'
            '    <TargetFramework>net8.0</TargetFramework>\n'
            '    <ImplicitUsings>enable</ImplicitUsings>\n'
            '    <Nullable>enable</Nullable>\n'
            '  </PropertyGroup>\n'
            '</Project>\n'
        )
    os.replace(path, os.path.join(tmp, "Program.cs"))
    return _run_process([dotnet, "run", "--project", project], cwd, stdin, timeout, "csharp")


def _compile_csharp_for_window(path, run_dir, timeout):
    csc = shutil.which("csc")
    if csc:
        exe = os.path.join(run_dir, "snippet.exe")
        result = _run_process([csc, "/nologo", "/out:" + exe, path], run_dir, "", timeout, "csharp")
        return result, [_bat_quote(exe)]
    dotnet = shutil.which("dotnet")
    if not dotnet:
        return _error_result("csharp", run_dir, timeout, SUPPORTED_LANGUAGES["csharp"]["missing"]), []
    program = os.path.join(run_dir, "Program.cs")
    os.replace(path, program)
    project = os.path.join(run_dir, "Snippet.csproj")
    with open(project, "w", encoding="utf-8") as f:
        f.write(
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            '  <PropertyGroup>\n'
            '    <OutputType>Exe</OutputType>\n'
            '    <TargetFramework>net8.0</TargetFramework>\n'
            '    <ImplicitUsings>enable</ImplicitUsings>\n'
            '    <Nullable>enable</Nullable>\n'
            '  </PropertyGroup>\n'
            '</Project>\n'
        )
    result = _run_process([dotnet, "build", project, "--nologo", "-v:q"], run_dir, "", timeout, "csharp")
    return result, [_bat_quote(dotnet), "run", "--project", _bat_quote(project), "--no-build"]


def _clamp_iterations(max_iterations):
    return workflow_loop.clamp_iterations(max_iterations)


def _clamp_delay(delay_seconds):
    return workflow_loop.clamp_delay(delay_seconds)


def run_code(
    code, language="python", stdin="", timeout=DEFAULT_TIMEOUT, cwd=None, *,
    limits=None, allowed_root=None,
):
    """Run a snippet and return a result dict.

    ``limits`` (a RunLimits) opts into the hardened host run; None keeps
    the existing behaviour. No production caller passes limits yet (see
    RunLimits).

    The caller receives:
      ok: process exited 0
      returncode: int or None on timeout/unavailable
      stdout/stderr: trimmed process streams
      language/cwd/timeout: resolved execution metadata
    ``allowed_root`` (keyword-only) replaces workspace_root() as the cwd
    containment root for this call only.
      error: runner-level error text, when applicable
    """
    if not (code or "").strip():
        raise ValueError("code is empty")
    language = normalize_language(language)
    timeout = _clamp_timeout(timeout)
    cfg = SUPPORTED_LANGUAGES[language]
    if limits is not None and not isinstance(limits, RunLimits):
        raise TypeError("limits must be a RunLimits")
    if limits is not None and language in ("c", "cpp", "csharp", "rust", "kotlin"):
        # Their compile steps and launchers are not wired for limits; refuse
        # rather than run a "limited" snippet without them.
        raise ValueError("run limits are not supported for %s" % language)

    # Windows can retain a directory handle briefly after taskkill tears down
    # a timed-out descendant tree.  Cleanup must not turn a correctly reported
    # timeout into a second exception; the bounded process teardown remains
    # authoritative and orphaned temp paths are disposable.
    with tempfile.TemporaryDirectory(
        prefix="sonder-run-", ignore_cleanup_errors=(os.name == "nt")
    ) as tmp:
        # The ungated default previously executed beside the runtime's own
        # control-plane modules, making a relative write a live self-modification.
        cwd = resolve_cwd(cwd, allowed_root=allowed_root) if cwd else os.path.realpath(tmp)
        path = os.path.join(tmp, "snippet" + cfg["suffix"])
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        if language == "c":
            return _run_c(path, tmp, stdin, timeout, cwd)
        if language == "cpp":
            return _run_cpp(path, tmp, stdin, timeout, cwd)
        if language == "csharp":
            return _run_csharp(path, tmp, stdin, timeout, cwd)
        if language == "rust":
            return _run_rust(path, tmp, stdin, timeout, cwd)
        if language == "kotlin":
            return _run_kotlin(path, tmp, stdin, timeout, cwd)
        cmd = cfg["cmd"](path)
        if limits is None:
            return _run_process(cmd, cwd, stdin, timeout, language)
        if limits.isolated_python and language == "python":
            # -I implies -E (ignore PYTHONIOENCODING), which drops Windows
            # children back to cp1252; -X utf8 keeps UTF-8 I/O enabled.
            cmd = [cmd[0], "-I", "-X", "utf8", *cmd[1:]]
        return _run_process(cmd, cwd, stdin, timeout, language, limits=limits)


def run_code_window(code, language="python", timeout=DEFAULT_TIMEOUT, cwd=None):
    """Compile/write a snippet and launch it in a separate Windows console.

    Unlike run_code(), this deliberately keeps the generated run directory so an
    interactive console app or compiled executable stays available after launch.
    ``timeout`` bounds compilation and launch only.  The console itself is
    bounded by the /runwindow lifecycle quota: at most ``RUN_WINDOW_MAX_LIVE``
    open at once, each torn down (with every process it started) after
    ``RUN_WINDOW_LIFETIME_SECONDS``, its process tree capped by a Job Object,
    and only the newest ``RUN_WINDOW_MAX_RETAINED_DIRS`` run dirs retained.
    """
    if not (code or "").strip():
        raise ValueError("code is empty")
    language = normalize_language(language)
    timeout = _clamp_timeout(timeout)
    if os.name != "nt":
        cwd = resolve_cwd(cwd) if cwd else os.path.realpath(tempfile.gettempdir())
        return _error_result(language, cwd, timeout, "/runwindow is only available on Windows consoles")

    cfg = SUPPORTED_LANGUAGES[language]
    if _WINDOWS.live_count() >= RUN_WINDOW_MAX_LIVE:
        fallback_cwd = resolve_cwd(cwd) if cwd else os.path.realpath(_run_window_base())
        return _error_result(language, fallback_cwd, timeout, _live_quota_message())
    try:
        run_dir = _persistent_run_dir()
    except _RunWindowQuota as exc:
        return _error_result(language, _run_window_base(), timeout, str(exc))
    cwd = resolve_cwd(cwd) if cwd else os.path.realpath(run_dir)
    path = os.path.join(run_dir, "snippet" + cfg["suffix"])
    with open(path, "w", encoding="utf-8") as f:
        f.write(code)

    if language == "cpp":
        compile_result, exe = _compile_cpp_for_window(path, run_dir, timeout)
        if not compile_result.get("ok"):
            compile_result["run_dir"] = run_dir
            return compile_result
        launcher = _write_launcher(run_dir, [_bat_quote(exe)])
        return _launch_console(launcher, run_dir, language, timeout)

    if language == "csharp":
        compile_result, command = _compile_csharp_for_window(path, run_dir, timeout)
        if not compile_result.get("ok"):
            compile_result["run_dir"] = run_dir
            return compile_result
        launcher = _write_launcher(run_dir, [" ".join(command)])
        return _launch_console(launcher, run_dir, language, timeout)

    if language == "javascript" and not shutil.which("node"):
        return _error_result(language, cwd, timeout, SUPPORTED_LANGUAGES["javascript"]["missing"])
    if language == "powershell" and not (shutil.which("pwsh") or shutil.which("powershell")):
        return _error_result(language, cwd, timeout, SUPPORTED_LANGUAGES["powershell"]["missing"])

    cmd = cfg["cmd"](path)
    launcher = _write_launcher(run_dir, [" ".join(_bat_quote(part) for part in cmd)])
    return _launch_console(launcher, run_dir, language, timeout)


def format_result(result):
    status = "ok" if result.get("ok") else "failed"
    rc = result.get("returncode")
    lines = [
        "status: %s" % status,
        "language: %s" % result.get("language"),
        "cwd: %s" % result.get("cwd"),
        "timeout: %ss" % result.get("timeout"),
        "returncode: %s" % ("(none)" if rc is None else rc),
    ]
    if result.get("error"):
        lines.append("error: %s" % result["error"])
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    lang = result.get("language")
    timed_out = result.get("error", "").startswith("timed out")
    stdout_lower = stdout.lower()
    stderr_lower = stderr.lower()
    prompt_like = bool(
        stdout and any(word in stdout_lower for word in ("enter", "guess", "input", "prompt"))
    )
    noninteractive_hint_added = False
    if "EOFError" in stderr:
        lines.append(
            "note: this program tried to read keyboard input, but /run is non-interactive."
        )
        noninteractive_hint_added = True
    elif lang == "powershell" and not result.get("ok") and (
        "noninteractive" in stderr_lower
        or "cannot prompt" in stderr_lower
        or "read-host" in stderr_lower
    ):
        lines.append(
            "note: this PowerShell script tried to prompt for input, but /run is non-interactive. Pass values via arguments or stdin."
        )
        noninteractive_hint_added = True
    elif not result.get("ok") and not timed_out and lang in ("csharp", "cpp", "c", "javascript", "project"):
        if (
            (prompt_like and any(tok in stderr_lower for tok in ("eof", "formatexception", "nullreferenceexception", "invalid_argument", "readline", "err_use_after_close")))
            or (lang == "javascript" and "readline" in stderr_lower and ("closed" in stderr_lower or "eof" in stderr_lower))
        ):
            lines.append(
                "note: this program appears to have failed reading console input (EOF) because /run is non-interactive. Add a scripted demo path or provide stdin."
            )
            noninteractive_hint_added = True
    if (
        not noninteractive_hint_added
        and timed_out
        and lang in ("csharp", "cpp", "c", "powershell", "javascript", "project")
        and prompt_like
    ):
        lines.append(
            "note: the program appears to be waiting for console input. For /run, add a scripted demo path or provide stdin."
        )
    if timed_out:
        lines.append("note: use a bounded smoke test or auto-exit path for /run.")
    if stdout:
        lines.extend(["", "stdout:", stdout])
    if stderr:
        lines.extend(["", "stderr:", stderr])
    if not stdout and not stderr and not result.get("error"):
        lines.append("")
        lines.append("(no output)")
    return "\n".join(lines)


def format_window_result(result):
    lines = [format_result(result)]
    if result.get("detached"):
        lines.append("run dir: %s" % result.get("run_dir"))
        lines.append("note: close the launched console window when you are done.")
        if result.get("window_lifetime"):
            lines.append(
                "note: the timeout covered compile/launch only; the console and "
                "every process it started are closed after %ss."
                % result["window_lifetime"]
            )
    elif result.get("run_dir"):
        lines.append("run dir: %s" % result.get("run_dir"))
    return "\n".join(line for line in lines if line)


def _project_files_from_json(files_json):
    try:
        parsed = json.loads(files_json) if isinstance(files_json, str) else files_json
    except json.JSONDecodeError as exc:
        raise ValueError("files_json is not valid JSON: %s" % exc)
    if isinstance(parsed, dict) and "files" in parsed:
        parsed = parsed["files"]
    if isinstance(parsed, dict):
        files = [{"path": path, "content": content} for path, content in parsed.items()]
    elif isinstance(parsed, list):
        files = parsed
    else:
        raise ValueError("files_json must be a dict of path->content or a list of file objects")
    if not files:
        raise ValueError("project has no files")
    if len(files) > MAX_PROJECT_FILES:
        raise ValueError("too many project files (max %d)" % MAX_PROJECT_FILES)
    total = 0
    clean = []
    seen_paths = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("each project file must be an object")
        path = str(item.get("path") or "").replace("\\", "/").strip()
        content = item.get("content")
        if not path or content is None:
            raise ValueError("each project file needs path and content")
        if os.path.isabs(path) or path.startswith("../") or "/../" in path or path == "..":
            raise ValueError("unsafe project path: %r" % path)
        norm_key = ntpath.normpath(path).replace("\\", "/").casefold()
        if norm_key in ("", ".", "..") or norm_key.startswith("../"):
            raise ValueError("unsafe project path: %r" % path)
        if norm_key in seen_paths:
            raise ValueError(
                "duplicate or case-colliding project path: %r conflicts with %r"
                % (path, seen_paths[norm_key])
            )
        seen_paths[norm_key] = path
        total += len(str(content).encode("utf-8"))
        if total > MAX_PROJECT_BYTES:
            raise ValueError("project content too large (max %d bytes)" % MAX_PROJECT_BYTES)
        clean.append({"path": path, "content": str(content)})
    return clean


def _write_project_files(root, files):
    for item in files:
        dest = os.path.abspath(os.path.join(root, item["path"]))
        try:
            inside = os.path.commonpath([root, dest]) == root
        except ValueError:
            inside = False
        if not inside:
            raise ValueError("unsafe project path: %r" % item["path"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(item["content"])


def _commands_from_json(commands_json):
    if not commands_json:
        return None
    try:
        parsed = json.loads(commands_json) if isinstance(commands_json, str) else commands_json
    except json.JSONDecodeError as exc:
        raise ValueError("commands_json is not valid JSON: %s" % exc)
    if isinstance(parsed, dict) and "commands" in parsed:
        parsed = parsed["commands"]
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("commands_json must be a non-empty list")
    if len(parsed) > MAX_PROJECT_COMMANDS:
        raise ValueError(
            "commands_json may list at most %d commands (got %d)"
            % (MAX_PROJECT_COMMANDS, len(parsed))
        )
    commands = []
    for item in parsed:
        if isinstance(item, list):
            cmd, cwd = item, ""
        elif isinstance(item, dict):
            cmd, cwd = item.get("cmd"), item.get("cwd", "")
        else:
            raise ValueError("each command must be an argv list or object")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd):
            raise ValueError("command cmd must be a non-empty argv string list")
        commands.append({"cmd": cmd, "cwd": str(cwd or "")})
    return commands


def _project_cwd(root, rel):
    path = os.path.abspath(os.path.join(root, rel or ""))
    try:
        inside = os.path.commonpath([root, path]) == root
    except ValueError:
        inside = False
    if not inside or not os.path.isdir(path):
        raise ValueError("command cwd must stay inside project: %r" % rel)
    return path


def _auto_project_commands(root, files):
    paths = [f["path"] for f in files]
    lower = [p.lower() for p in paths]
    py_main = next((p for p in paths if p.lower() in ("main.py", "app.py")), None)
    if py_main:
        return [{"cmd": [sys.executable, py_main], "cwd": ""}]
    csproj = next((p for p in paths if p.lower().endswith(".csproj")), None)
    if csproj:
        return [{"cmd": ["dotnet", "run", "--project", csproj], "cwd": ""}]
    cs_files = [p for p in paths if p.lower().endswith(".cs")]
    if cs_files:
        project = os.path.join(root, "SonderGenerated.csproj")
        with open(project, "w", encoding="utf-8") as f:
            f.write(
                '<Project Sdk="Microsoft.NET.Sdk">\n'
                '  <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n'
                '</Project>\n'
            )
        return [{"cmd": ["dotnet", "run", "--project", "SonderGenerated.csproj"], "cwd": ""}]
    cpp_files = [p for p in paths if p.lower().endswith((".cpp", ".cc", ".cxx"))]
    if cpp_files:
        name, compiler = _cpp_compiler()
        if not compiler:
            return [{"cmd": ["__missing_cpp_compiler__"], "cwd": ""}]
        exe = os.path.abspath(os.path.join(root, "app.exe" if os.name == "nt" else "app"))
        if name == "msvc-vcvars":
            for rel_src in cpp_files:
                if _UNSAFE_BATCH_PATH_RE.search(rel_src):
                    raise ValueError("unsafe batch character in project filename: %r" % rel_src)
            sources = [os.path.abspath(os.path.join(root, p)) for p in cpp_files]
            bat = os.path.join(root, "sonder_build_msvc.bat")
            quoted_sources = " ".join(_bat_quote(src) for src in sources)
            with open(bat, "w", encoding="utf-8") as f:
                f.write(
                    "@echo off\r\n"
                    "call %s >nul\r\n"
                    "cl /nologo /EHsc /std:c++17 /Fe:%s %s\r\n"
                    % (_bat_quote(compiler), _bat_quote(exe), quoted_sources)
                )
            compile_cmd = ["cmd", "/c", bat]
        elif name == "cl":
            compile_cmd = [compiler, "/nologo", "/EHsc", "/std:c++17", "/Fe:" + exe] + cpp_files
        else:
            compile_cmd = [compiler, "-std=c++17"] + cpp_files + ["-o", exe]
        return [{"cmd": compile_cmd, "cwd": ""}, {"cmd": [exe], "cwd": ""}]
    if "package.json" in lower:
        return [{"cmd": ["npm", "test"], "cwd": ""}]
    raise ValueError("could not auto-detect how to run project; provide commands_json")


def run_project(files_json, commands_json="", stdin="", timeout=MAX_TIMEOUT):
    files = _project_files_from_json(files_json)
    commands = _commands_from_json(commands_json)
    timeout = _clamp_timeout(timeout)
    with tempfile.TemporaryDirectory(
        prefix="sonder-project-", ignore_cleanup_errors=(os.name == "nt")
    ) as root:
        root = os.path.abspath(root)
        _write_project_files(root, files)
        if commands is None:
            commands = _auto_project_commands(root, files)
        steps = []
        ok = True
        for index, command in enumerate(commands, start=1):
            cwd = _project_cwd(root, command.get("cwd", ""))
            cmd = command["cmd"]
            language = "project"
            if cmd and cmd[0] == "__missing_cpp_compiler__":
                result = _error_result(language, cwd, timeout, SUPPORTED_LANGUAGES["cpp"]["missing"])
            else:
                try:
                    result = _run_process(cmd, cwd, stdin if index == len(commands) else "", timeout, language)
                except ValueError as exc:
                    result = _error_result(language, cwd, timeout, str(exc))
            steps.append({"index": index, "cmd": cmd, "cwd": cwd, "result": result})
            if not result.get("ok"):
                ok = False
                break
    return {"ok": ok, "files": [f["path"] for f in files], "steps": steps, "timeout": timeout}


def format_project_result(result):
    lines = [
        "project status: %s" % ("ok" if result.get("ok") else "failed"),
        "files: %s" % ", ".join(result.get("files") or []),
        "timeout: %ss" % result.get("timeout"),
    ]
    for step in result.get("steps") or []:
        lines.append("")
        lines.append("step %d: %s" % (step["index"], " ".join(step.get("cmd") or [])))
        formatted = format_result(step["result"])
        for line in formatted.splitlines():
            lines.append("  " + line)
    return "\n".join(lines)


def run_loop(
    actions,
    dispatch_action,
    max_iterations=DEFAULT_LOOP_ITERATIONS,
    stop_on_failure=True,
    stop_on_success=False,
    delay_seconds=0,
    cancel_check=None,
):
    """Compatibility delegate to the package application use case."""
    return workflow_loop.run_loop(
        actions,
        dispatch_action,
        max_iterations=max_iterations,
        stop_on_failure=stop_on_failure,
        stop_on_success=stop_on_success,
        delay_seconds=delay_seconds,
        cancel_check=cancel_check,
    )


def format_loop_result(loop_result):
    return workflow_loop.format_loop_result(loop_result)
