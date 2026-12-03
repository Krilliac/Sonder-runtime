"""Worker for one bounded code run inside a ``sonder-run@.service`` instance.

systemd starts this file once per connection to ``sonder-run.socket``
(``Accept=yes``) as ``python -I -S run_worker.py``, with the accepted AF_UNIX
connection as fd 0 and fd 1. The instance's cgroup carries the run's limits
(``MemoryMax``, ``MemorySwapMax=0``, ``TasksMax``, ``CPUQuota``); its files
are root-owned, so the program started here cannot raise them. Stdlib only:
nothing from ``sonder_runtime`` is imported, and under ``-I`` the script's own
directory is not on ``sys.path``. Single-threaded, which is what makes the
``preexec_fn`` below safe.

Protocol (one connection = one run = one instance). Worker to server: JSON
objects, one per line, each at most ``MAX_MESSAGE_BYTES``. Server to worker:
one header, then control lines.

1. Hello, sent before anything is read: ``{"v": 1, "limits": {...}}`` with the
   cgroup this process is in and the limits that cgroup really has. The server
   closes the connection when they are looser than the run asked for; this
   worker then exits without starting anything.
2. Header: a 4-byte big-endian length N (at most ``MAX_HEADER_BYTES``), then N
   bytes of JSON ``{"argv", "cwd", "env", "timeout", "file_size_bytes"}``. The
   first chunk carries exactly three fds via SCM_RIGHTS: the target's stdin,
   stdout and stderr. Anything wrong: ``{"error": ...}`` and exit, no target.
3. ``{"started": pid}`` once the target runs; ``{"exit": returncode}`` when it
   exits (Popen convention, negative = signal); and, after the server sends
   ``kill`` or closes the connection, or the hard deadline (header timeout +
   ``DEADLINE_GRACE_SECONDS``) passes, everything left in this cgroup is
   SIGKILLed and ``{"gone": bool}`` reports whether the cgroup emptied.
   ``KillMode=control-group`` in the unit is the backstop for anything missed,
   including a target that kills this worker.
"""
from __future__ import annotations

import json
import math
import os
import posixpath
import re
import selectors
import signal
import socket
import struct
import subprocess
import sys
import time
import types
from collections.abc import Callable
from dataclasses import dataclass

_resource: types.ModuleType | None
try:  # POSIX only; the header framing below is importable everywhere for tests
    import resource as _resource_module
except ImportError:
    _resource = None
else:
    _resource = _resource_module

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 64 * 1024
MAX_HEADER_BYTES = 1024 * 1024
HEADER_PREFIX = struct.Struct(">I")
HEADER_KEYS = frozenset({"argv", "cwd", "env", "timeout", "file_size_bytes"})
HEADER_FDS = 3
# The server sends the header as soon as it has checked the hello.
HEADER_TIMEOUT_SECONDS = 30.0
# Sends are tiny; a server that does not read them for this long is gone.
SEND_TIMEOUT_SECONDS = 5.0
DEADLINE_GRACE_SECONDS = 30.0
KILL_WAIT_SECONDS = 5.0
# Exit polling when os.pidfd_open is missing (Linux < 5.3 or Python < 3.9).
POLL_SECONDS = 0.05
_KILL_RETRY_SECONDS = 0.02
_ERROR_DETAIL_CHARS = 1000
_CGROUP_ROOT = "/sys/fs/cgroup"
# A system unit instance of the runner template, at any depth of slices.
RUNNER_CGROUP_RE = re.compile(r"/(?:[^/]+/)*sonder-run@[^/]+\.service")
_DECIMAL_RE = re.compile(r"[0-9]{1,20}")
_PR_SET_DUMPABLE = 4
# prctl(PR_SET_DUMPABLE, value) once _make_undumpable succeeded, else None.
_set_dumpable: Callable[[int], object] | None = None


class HeaderError(ValueError):
    """The server's header is unusable; no target is started."""


class StartError(Exception):
    """The target could not be started; the message is sent as ``error``."""


@dataclass(frozen=True)
class RunHeader:
    """A validated run header. Immutable once parsed."""

    argv: tuple[str, ...]
    cwd: str
    env: tuple[tuple[str, str], ...]
    timeout: float
    file_size_bytes: int


def is_runner_cgroup(path: str) -> bool:
    """Whether ``path`` (a cgroup v2 path) is a runner unit instance.

    Refuses anything under a user manager (``user@<uid>.service``): that
    subtree is delegated to the user, so its limit files are the user's to
    rewrite. Also refuses ``.`` and ``..`` components, so the path can be
    joined under /sys/fs/cgroup without leaving it.
    """
    if RUNNER_CGROUP_RE.fullmatch(path) is None:
        return False
    parts = path.split("/")[1:]
    return not any(part in (".", "..") or part.startswith("user@") for part in parts)


def encode_message(message: dict[str, object]) -> bytes:
    """One protocol line; raises ValueError past ``MAX_MESSAGE_BYTES``."""
    data = (json.dumps(message, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("protocol message of %d bytes is too large" % len(data))
    return data


def encode_header(header: dict[str, object]) -> bytes:
    """The length-prefixed header frame; raises ValueError past the limit."""
    body = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_HEADER_BYTES:
        raise ValueError("run header of %d bytes exceeds %d" % (len(body), MAX_HEADER_BYTES))
    return HEADER_PREFIX.pack(len(body)) + body


class HeaderDecoder:
    """Incremental decoder of one length-prefixed header.

    Owned by one reader; not thread-safe. Memory is bounded by
    ``MAX_HEADER_BYTES`` plus one fed chunk: the declared length is checked
    as soon as the prefix is complete, before the body is buffered.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._length: int | None = None

    def feed(self, data: bytes) -> tuple[bytes, bytes] | None:
        """Add ``data``; return (body, bytes after it) once complete.

        Raises HeaderError when the declared length exceeds the limit.
        """
        self._buffer += data
        if self._length is None:
            if len(self._buffer) < HEADER_PREFIX.size:
                return None
            (length,) = HEADER_PREFIX.unpack_from(self._buffer)
            if length > MAX_HEADER_BYTES:
                raise HeaderError("header of %d bytes exceeds %d" % (length, MAX_HEADER_BYTES))
            self._length = length
        end = HEADER_PREFIX.size + self._length
        if len(self._buffer) < end:
            return None
        return bytes(self._buffer[HEADER_PREFIX.size:end]), bytes(self._buffer[end:])


def _plain_text(value: object) -> bool:
    return isinstance(value, str) and "\0" not in value


def parse_header(body: bytes) -> RunHeader:
    """Validate a header body; raises HeaderError on anything unexpected.

    Unknown keys are refused rather than ignored, so a server newer than
    this worker cannot send a limit this worker would silently skip.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise HeaderError("header is not JSON: %s" % type(exc).__name__) from None
    if not isinstance(data, dict) or set(data) != HEADER_KEYS:
        raise HeaderError("header must have exactly the keys %s" % ", ".join(sorted(HEADER_KEYS)))
    argv = data["argv"]
    if not isinstance(argv, list) or not argv or not all(_plain_text(arg) for arg in argv):
        raise HeaderError("argv must be a non-empty list of strings without NUL")
    if not posixpath.isabs(argv[0]):
        raise HeaderError("argv[0] must be an absolute path")
    cwd = data["cwd"]
    if not _plain_text(cwd) or not posixpath.isabs(cwd):
        raise HeaderError("cwd must be an absolute path")
    env = data["env"]
    if not isinstance(env, dict):
        raise HeaderError("env must be an object of strings")
    for key, value in env.items():
        if not _plain_text(key) or not key or "=" in key or not _plain_text(value):
            raise HeaderError("env must map names without '=' or NUL to strings without NUL")
    timeout = data["timeout"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise HeaderError("timeout must be a positive finite number")
    file_size = data["file_size_bytes"]
    if type(file_size) is not int or file_size < 1:
        raise HeaderError("file_size_bytes must be a positive int")
    return RunHeader(
        argv=tuple(argv), cwd=cwd, env=tuple(sorted(env.items())),
        timeout=float(timeout), file_size_bytes=file_size,
    )


def _own_cgroup(proc_path: str = "/proc/self/cgroup") -> str:
    """This process's cgroup v2 path ("" without a v2 hierarchy)."""
    try:
        with open(proc_path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("0::"):
            return line[3:].strip()
    return ""


def _read_cgroup_file(base: str, name: str) -> str:
    try:
        with open(os.path.join(base, name), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return "absent"


def read_limits() -> dict[str, object]:
    """The hello's limits: the same fields #1023's scope probe reads."""
    cgroup = _own_cgroup()
    base = _CGROUP_ROOT + cgroup if cgroup.startswith("/") else ""
    try:
        with open("/proc/swaps", encoding="utf-8") as handle:
            active_swaps = max(0, len(handle.read().strip().splitlines()) - 1)
    except OSError:
        active_swaps = 0

    def read(name: str) -> str:
        return _read_cgroup_file(base, name) if base else "absent"

    return {
        "cgroup": cgroup,
        "memory_max": read("memory.max"),
        "swap_max": read("memory.swap.max"),
        "active_swaps": active_swaps,
        "pids_max": read("pids.max"),
        "cpu_max": read("cpu.max").replace(" ", ":"),
    }


def _close_fds(fds: list[int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def read_header(sock: socket.socket, timeout: float) -> tuple[RunHeader, list[int], bytes]:
    """Receive the header and its three fds: (header, fds, bytes after it).

    The fds arrive with the first bytes (the server sends them on its first
    sendmsg, and a unix stream receive stops after a message carrying fds).
    The caller owns the returned fds. Raises EOFError when the server closed
    the connection first (it refused this worker's limits), HeaderError for
    a bad header, OSError for a socket failure; on every raise the received
    fds are already closed.
    """
    if sys.platform == "win32":
        raise OSError("the run worker is Linux-only")
    deadline = time.monotonic() + timeout
    sock.settimeout(timeout)
    data, fds, flags, _address = socket.recv_fds(sock, 65536, HEADER_FDS)
    try:
        if not data:
            raise EOFError("server closed the connection before the header")
        if flags & socket.MSG_CTRUNC or len(fds) != HEADER_FDS:
            raise HeaderError("expected exactly %d fds with the header" % HEADER_FDS)
        decoder = HeaderDecoder()
        result = decoder.feed(data)
        while result is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HeaderError("header incomplete after %.0f s" % timeout)
            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                raise EOFError("server closed the connection inside the header")
            result = decoder.feed(chunk)
        body, leftover = result
        return parse_header(body), fds, leftover
    except BaseException:
        _close_fds(fds)
        raise


def _limit_plan(file_size_bytes: int) -> Callable[[], None]:
    """The target's preexec_fn, resolved here so the child only makes C calls.

    RLIMIT_FSIZE = file_size_bytes (soft = hard, clamped to an existing finite
    hard limit), RLIMIT_STACK pinned (hard = the current soft limit) when
    finite, and oom_score_adj 1000 so an OOM kill inside the cgroup picks
    the target rather than this worker (raising it needs no privilege; a
    failure there is ignored, since memory stays bounded either way). Safe
    between fork and exec because this worker is single-threaded.
    """
    module = _resource
    if module is None:
        raise StartError("resource limits are not available on this platform")
    which_fsize = module.RLIMIT_FSIZE
    which_stack = module.RLIMIT_STACK
    infinity = module.RLIM_INFINITY
    getrlimit, setrlimit = module.getrlimit, module.setrlimit
    stack_soft = getrlimit(which_stack)[0]
    pin_stack = stack_soft != infinity
    set_dumpable = _set_dumpable

    def apply_limits() -> None:
        hard = getrlimit(which_fsize)[1]
        value = file_size_bytes if hard == infinity else min(file_size_bytes, hard)
        setrlimit(which_fsize, (value, value))
        if pin_stack:
            setrlimit(which_stack, (stack_soft, stack_soft))
        # The fork inherited the worker's non-dumpable state, which makes
        # /proc/self root-owned; lift it only for this write (exec makes the
        # target dumpable again anyway).
        if set_dumpable is not None:
            set_dumpable(1)
        try:
            fd = os.open("/proc/self/oom_score_adj", os.O_WRONLY)
            try:
                os.write(fd, b"1000")
            finally:
                os.close(fd)
        except OSError:
            pass
        finally:
            if set_dumpable is not None:
                set_dumpable(0)

    return apply_limits


def _target_environment(header: RunHeader) -> dict[str, str]:
    env = dict(header.env)
    # /var/lib/sonder (the service user's home) is inaccessible in the
    # runner; the unit's per-instance RuntimeDirectory= (removed when the
    # instance stops) is the writable home instead.
    home = os.environ.get("RUNTIME_DIRECTORY", "").split(":", 1)[0]
    if home and posixpath.isabs(home):
        env["HOME"] = home
        env["XDG_CACHE_HOME"] = home
    return env


def start_target(header: RunHeader, fds: list[int]) -> subprocess.Popen[bytes]:
    """Start the target on the three fds; always closes this worker's copies."""
    try:
        preexec = _limit_plan(header.file_size_bytes)
        argv0 = header.argv[0][:_ERROR_DETAIL_CHARS]
        try:
            return subprocess.Popen(
                list(header.argv), stdin=fds[0], stdout=fds[1], stderr=fds[2],
                cwd=header.cwd, env=_target_environment(header), close_fds=True,
                start_new_session=True, preexec_fn=preexec,
            )
        except OSError as exc:
            raise StartError("could not start %s: %s" % (argv0, exc.strerror or exc)) from None
        except (subprocess.SubprocessError, ValueError) as exc:
            raise StartError("could not start %s: %s" % (argv0, exc)) from None
    finally:
        _close_fds(fds)


class Channel:
    """This worker's end of the connection. Single-threaded."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.open = True

    def send(self, message: dict[str, object]) -> bool:
        """Send one line; False (and the channel marked closed) on failure."""
        if not self.open:
            return False
        try:
            self.sock.settimeout(SEND_TIMEOUT_SECONDS)
            self.sock.sendall(encode_message(message))
            return True
        except (OSError, ValueError):
            self.open = False
            return False


def _error_text(text: str) -> str:
    return text[:_ERROR_DETAIL_CHARS]


def _kill_requested(buffer: bytearray) -> bool:
    """Consume complete control lines; True on ``kill`` or a runaway line."""
    while True:
        newline = buffer.find(b"\n")
        if newline < 0:
            return len(buffer) > MAX_MESSAGE_BYTES
        line = bytes(buffer[:newline]).strip()
        del buffer[:newline + 1]
        if line == b"kill":
            return True


def _pid_cgroup(pid: int) -> str:
    return _own_cgroup("/proc/%d/cgroup" % pid)


def _kill_member(pid: int, cgroup: str, pid_cgroup: Callable[[int], str]) -> None:
    """SIGKILL ``pid`` if ``pid_cgroup`` still places it in ``cgroup``.

    The process is pinned with a pidfd first and its membership checked
    after, so a pid that exited and was reused outside the cgroup is never
    signalled. A pid that cannot be pinned is not signalled at all: ESRCH
    means it is already gone, and any other failure (EMFILE, or ENOSYS on a
    kernel before 5.3) skips it for this round; the caller's next round
    tries again. On a kernel without pidfd_open nothing is ever killed
    here, and only the unit's KillMode=control-group (when the worker
    exits) or RuntimeMaxSec ends the run.
    """
    if sys.platform == "win32":
        return
    try:
        pidfd = os.pidfd_open(pid)
    except (AttributeError, OSError):
        return
    try:
        if pid_cgroup(pid) == cgroup:
            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    except OSError:
        pass
    finally:
        os.close(pidfd)


def _cgroup_pids(procs_path: str) -> set[int] | None:
    """The pids listed in ``procs_path``; None when it cannot be read.

    A missing file means the cgroup is gone (systemd removes it when the
    unit ends), so it is empty; any other error is a failure.
    """
    try:
        with open(procs_path, encoding="ascii") as handle:
            return {int(line) for line in handle.read().split()}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None


def kill_cgroup_members(
    cgroup: str,
    *,
    exclude: frozenset[int] = frozenset(),
    seconds: float = KILL_WAIT_SECONDS,
    cgroup_root: str = _CGROUP_ROOT,
    pid_cgroup: Callable[[int], str] = _pid_cgroup,
    between_rounds: Callable[[], object] | None = None,
) -> bool:
    """SIGKILL every process in a runner unit's cgroup; True once it is empty.

    Reads ``<cgroup_root><cgroup>/cgroup.procs`` each round and kills every
    listed pid not in ``exclude`` that ``pid_cgroup`` still places in
    ``cgroup``, until no such pid is listed or ``seconds`` pass. A missing
    cgroup.procs (the unit already ended) counts as empty; any other read
    error returns False at once. Used by the
    worker (excluding itself) and by the server when a worker did not
    confirm teardown (excluding nothing). Raises ValueError for a cgroup that
    is not a runner unit, so it never acts on anything else. ``cgroup_root``
    and ``pid_cgroup`` exist for tests.
    """
    if not is_runner_cgroup(cgroup):
        raise ValueError("refusing to kill outside a runner unit cgroup: %r" % (cgroup[:200],))
    procs_path = cgroup_root + cgroup + "/cgroup.procs"
    end = time.monotonic() + seconds
    while True:
        pids = _cgroup_pids(procs_path)
        if pids is None:
            return False
        targets = pids - exclude
        if not targets:
            return True
        for pid in sorted(targets):
            _kill_member(pid, cgroup, pid_cgroup)
        if between_rounds is not None:
            between_rounds()
        if time.monotonic() >= end:
            return False
        time.sleep(_KILL_RETRY_SECONDS)


def kill_run(proc: subprocess.Popen[bytes], cgroup: str) -> bool:
    """SIGKILL everything this run left; True once nothing is left.

    In a runner unit: every process in this worker's cgroup except the
    worker, repeated until only the worker is left or ``KILL_WAIT_SECONDS``
    pass (a setsid() descendant is still in the cgroup). Outside one (only
    when this file runs without systemd, as the tests do): the target's
    process group, since killing a foreign cgroup's processes would hit
    unrelated ones. The server never sends a header to a worker outside a
    runner unit, so a real run always takes the cgroup path.
    """
    if sys.platform == "win32":
        return False
    gone = False
    if is_runner_cgroup(cgroup):
        if proc.returncode is None:
            # Not reaped yet, so the target's pid (its process group: it is
            # a session leader and cannot leave it) is still ours to signal.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        gone = kill_cgroup_members(
            cgroup, exclude=frozenset({os.getpid()}), between_rounds=proc.poll,
        )
    else:
        end = time.monotonic() + KILL_WAIT_SECONDS
        while True:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                gone = True
                break
            except OSError:
                break
            proc.poll()
            if time.monotonic() >= end:
                break
            time.sleep(_KILL_RETRY_SECONDS)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        gone = False
    return gone


def supervise(
    channel: Channel, proc: subprocess.Popen[bytes], header: RunHeader,
    cgroup: str, pending: bytes,
) -> None:
    """Report the target's exit; end the run on ``kill``, EOF or the deadline."""
    if sys.platform == "win32":
        return
    deadline = time.monotonic() + header.timeout + DEADLINE_GRACE_SECONDS
    buffer = bytearray(pending)
    exit_sent = False
    selector = selectors.DefaultSelector()
    pidfd = None
    try:
        try:
            pidfd = os.pidfd_open(proc.pid)
        except (AttributeError, OSError):
            pidfd = None
        selector.register(channel.sock, selectors.EVENT_READ, "socket")
        if pidfd is not None:
            selector.register(pidfd, selectors.EVENT_READ, "exit")
        while channel.open and not _kill_requested(buffer):
            if not exit_sent and proc.poll() is not None:
                exit_sent = True
                if pidfd is not None:
                    selector.unregister(pidfd)
                if not channel.send({"exit": proc.returncode}):
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if pidfd is None and not exit_sent:
                remaining = min(remaining, POLL_SECONDS)
            for key, _events in selector.select(remaining):
                if key.data != "socket":
                    continue  # the target exited: proc.poll() above reports it
                try:
                    channel.sock.settimeout(0)
                    chunk = channel.sock.recv(4096)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    channel.open = False
                    break
                buffer += chunk
    finally:
        selector.close()
        if pidfd is not None:
            os.close(pidfd)
    gone = kill_run(proc, cgroup)
    if not exit_sent and proc.returncode is not None:
        channel.send({"exit": proc.returncode})
    channel.send({"gone": gone})


def _make_undumpable() -> bool:
    """PR_SET_DUMPABLE 0: the target (same uid) cannot ptrace this worker.

    Without it a target could attach to its parent and write protocol lines
    (a fake exit status or teardown report). Dumpable resets to 1 on exec,
    so the target itself is unaffected. False (and logged) on failure:
    ``main`` then exits before the hello, and the server falls back.
    """
    global _set_dumpable
    try:
        import ctypes

        prctl = ctypes.CDLL(None, use_errno=True).prctl
        if prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")
    except (ImportError, OSError, AttributeError) as exc:
        print("run_worker: could not make the worker undumpable: %s" % exc, file=sys.stderr)
        return False

    def set_dumpable(value: int) -> object:
        return prctl(_PR_SET_DUMPABLE, value, 0, 0, 0)

    _set_dumpable = set_dumpable
    return True


def adopt_connection() -> socket.socket:
    """Take the connection off fds 0 and 1 and point them at /dev/null.

    Nothing printed by accident can then reach the protocol stream, and
    closing the returned socket really ends the connection.
    """
    fd = os.dup(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
    finally:
        os.close(devnull)
    sock = socket.socket(fileno=fd)
    if sys.platform != "win32" and (sock.family != socket.AF_UNIX or sock.type != socket.SOCK_STREAM):
        sock.close()
        raise OSError("fd 0 is not an AF_UNIX stream connection")
    return sock


def serve(sock: socket.socket) -> int:
    """Run the protocol on an adopted connection; the process exit status."""
    channel = Channel(sock)
    limits = read_limits()
    if not channel.send({"v": PROTOCOL_VERSION, "limits": limits}):
        return 1
    try:
        header, fds, leftover = read_header(sock, HEADER_TIMEOUT_SECONDS)
    except EOFError:
        return 0  # the server refused these limits: nothing was started
    except HeaderError as exc:
        channel.send({"error": _error_text("bad run header: %s" % exc)})
        return 2
    except OSError as exc:
        print("run_worker: header receive failed: %s" % exc, file=sys.stderr)
        return 1
    try:
        proc = start_target(header, fds)
    except StartError as exc:
        channel.send({"error": _error_text(str(exc))})
        return 2
    channel.send({"started": proc.pid})
    cgroup = limits["cgroup"]
    supervise(channel, proc, header, cgroup if isinstance(cgroup, str) else "", leftover)
    return 0


def main() -> int:
    if sys.platform != "linux":
        print("run_worker: Linux only", file=sys.stderr)
        return 2
    if not _make_undumpable():
        return 2  # fail closed: no hello, so the server uses another mechanism
    try:
        sock = adopt_connection()
    except OSError as exc:
        print("run_worker: %s" % exc, file=sys.stderr)
        return 2
    try:
        return serve(sock)
    finally:
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
