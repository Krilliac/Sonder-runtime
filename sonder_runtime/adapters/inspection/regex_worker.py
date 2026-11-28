"""Killable child-process executor for caller-supplied regular expressions.

Python's ``re`` engine backtracks in C while holding the GIL and cannot be
interrupted from another thread, so a catastrophic pattern run in-process pins
the calling thread (and every other Python thread) for as long as the match
takes. ``RegexExecWorker`` runs each match in a child interpreter instead and
waits for the answer no longer than the caller's deadline, killing the child
when it passes. The same approach backs ``text_search``'s regex mode
(``workbench._RegexSearchWorker``); this variant answers single-text requests
in the shapes ``regex_lab`` and ``schema_validate`` need.

Protocol: the child writes one ``{"ready": true}`` line once it is up, then
answers each JSON request line with one JSON reply line. Requests and replies
are ASCII JSON (``ensure_ascii``), so lone surrogates in caller text survive
the round trip.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Self, cast

from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread

DEFAULT_STARTUP_TIMEOUT_SECONDS = 10.0

# Child-side loop. Request keys: pattern, flags, mode ("test", "search",
# "match", "fullmatch" or "findall"), text, and for the non-"test" modes
# limit plus an optional replacement. "test" answers {"matched": bool}; the
# other modes answer {"matches": [...]} plus substitution keys when a
# replacement is given. Every successful reply also carries "regex_seconds":
# the child's own wall-clock time for compiling (when not cached) and running
# the request, excluding the pipe round trip. Any failure answers
# {"error": "..."}.
_WORKER_SOURCE = r"""
import json, re, sys, time
source = sys.stdin.buffer
sink = sys.stdout.buffer
cache = {}

def describe(m):
    return {"match": m.group(0), "span": [m.start(), m.end()],
            "groups": list(m.groups()), "named_groups": m.groupdict()}

def answer(request):
    key = (request["pattern"], int(request["flags"]))
    compiled = cache.get(key)
    if compiled is None:
        if len(cache) >= 8:
            cache.clear()
        compiled = cache[key] = re.compile(key[0], key[1])
    text = request["text"]
    mode = request["mode"]
    if mode == "test":
        return {"matched": compiled.search(text) is not None}
    limit = int(request["limit"])
    matches = []
    if mode == "findall":
        for index, m in enumerate(compiled.finditer(text)):
            if index >= limit:
                break
            matches.append(describe(m))
    else:
        m = getattr(compiled, mode)(text)
        if m:
            matches.append(describe(m))
    reply = {"matches": matches}
    replacement = request.get("replacement")
    if replacement is not None:
        try:
            replaced, count = compiled.subn(replacement, text, count=limit)
            reply["substituted"] = replaced
            reply["substitutions"] = count
        except re.error as exc:
            reply["substitution_error"] = str(exc)
    return reply

sink.write(b'{"ready": true}\n')
sink.flush()
while True:
    line = source.readline()
    if not line:
        break
    try:
        request = json.loads(line)
        started = time.perf_counter()
        reply = answer(request)
        reply["regex_seconds"] = time.perf_counter() - started
    except Exception as exc:
        reply = {"error": "%s: %s" % (type(exc).__name__, exc)}
    sink.write(json.dumps(reply).encode("ascii") + b"\n")
    sink.flush()
"""

_ALLOWED_MODES = frozenset({"test", "search", "match", "fullmatch", "findall"})


class RegexWorkerError(RuntimeError):
    """The regex child could not be started, died, or was stopped earlier."""


class RegexTimeout(Exception):
    """A request outlived its deadline; the child has been killed."""


class RegexExecWorker:
    """Run caller-supplied regex requests in a child process under a deadline.

    Ownership: one instance per tool call, used from the creating thread only.
    ``close()`` must run (use it as a context manager); it kills and reaps the
    child and joins the reply reader. Holds one Python child process and one
    daemon reader thread. A timed-out or failed request kills the child, after
    which every further ``execute`` raises ``RegexWorkerError``.
    """

    def __init__(self, *, startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS) -> None:
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._replies: queue.Queue[bytes | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._stopped = False
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _WORKER_SOURCE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            raise RegexWorkerError(f"could not start regex worker: {exc}") from exc
        try:
            # ``owned_runtime_thread`` is unannotated in its module; both of its
            # paths return a ``threading.Thread``.
            self._reader = cast("Callable[..., threading.Thread]", owned_runtime_thread)(
                target=self._read_replies, daemon=True,
            )
            self._reader.start()
            ready = self._replies.get(timeout=max(0.1, float(startup_timeout)))
        except queue.Empty:
            self.close()
            raise RegexWorkerError(
                f"regex worker did not start within {float(startup_timeout):.1f}s"
            ) from None
        except BaseException:
            self.close()
            raise
        if ready is None:
            self.close()
            raise RegexWorkerError("regex worker exited during startup")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _read_replies(self) -> None:
        stdout = self._proc.stdout
        try:
            if stdout is not None:
                for line in stdout:
                    self._replies.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._replies.put(None)

    def execute(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Answer one request within ``timeout`` seconds.

        Raises ``RegexTimeout`` when the deadline passes (the child is killed)
        and ``RegexWorkerError`` when the child is gone or reports an error.
        """
        if self._stopped:
            raise RegexWorkerError("regex worker already stopped")
        if str(request.get("mode")) not in _ALLOWED_MODES:
            raise ValueError(f"unknown regex worker mode {request.get('mode')!r}")
        deadline = time.monotonic() + float(timeout)
        if timeout <= 0:
            self._stop()
            raise RegexTimeout("regex time budget exhausted")
        payload = json.dumps(request).encode("ascii") + b"\n"
        stdin = self._proc.stdin
        try:
            if stdin is None:
                raise ValueError("worker stdin unavailable")
            stdin.write(payload)
            stdin.flush()
        except (OSError, ValueError) as exc:
            self._stop()
            raise RegexWorkerError("regex worker stopped unexpectedly") from exc
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise queue.Empty
            reply = self._replies.get(timeout=remaining)
        except queue.Empty:
            self._stop()
            raise RegexTimeout(f"regex execution exceeded {float(timeout):.1f}s") from None
        if reply is None:
            self._stop()
            raise RegexWorkerError("regex worker stopped unexpectedly")
        try:
            decoded = json.loads(reply)
        except ValueError as exc:
            self._stop()
            raise RegexWorkerError("regex worker sent an unreadable reply") from exc
        if not isinstance(decoded, dict):
            self._stop()
            raise RegexWorkerError("regex worker sent an unreadable reply")
        if "error" in decoded:
            raise RegexWorkerError(f"regex worker failed: {decoded['error']}")
        return decoded

    def _stop(self) -> None:
        self._stopped = True
        proc = self._proc
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self) -> None:
        self._stop()
        proc = self._proc
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        # The dead child's stdout reaches EOF, which ends the reader; close the
        # pipe only after that so close() never waits on a blocked read.
        if self._reader is not None:
            self._reader.join(timeout=2)
        if self._reader is None or not self._reader.is_alive():
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except (OSError, ValueError):
                pass


__all__ = ["RegexExecWorker", "RegexTimeout", "RegexWorkerError"]
