"""Killable child-process executor for caller-supplied regular expressions.

Python's ``re`` engine backtracks in C while holding the GIL and cannot be
interrupted from another thread, so a catastrophic pattern run in-process pins
the calling thread (and every other Python thread) for as long as the match
takes. ``RegexExecWorker`` runs each match in a child interpreter instead and
waits for the answer no longer than the caller's deadline, killing the child
when it passes. The same approach backs ``text_search``'s regex mode
(``workbench._RegexSearchWorker``); this variant answers single-text requests
(``execute``, used by ``regex_lab`` and by ``schema_validate`` for lone values)
and batched ``test`` requests (``execute_batch``: one pattern, many texts, one
round trip, used by ``schema_validate`` for arrays) with a per-text time limit.

Protocol: the child writes one ``{"ready": true}`` line once it is up, then
answers each JSON request line with one JSON reply line. Requests and replies
are ASCII JSON (``ensure_ascii``), so lone surrogates in caller text survive
the round trip.
"""
from __future__ import annotations

import json
import mmap
import queue
import secrets
import struct
import subprocess
import sys
import tempfile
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
#
# Mode "test_batch" (pattern, flags, texts, limit) runs one ``search`` per text
# and answers {"results": "0101..."} (one "1"/"0" per text) or, when a text took
# longer than ``limit`` seconds, {"timed_out_index": i, "results": ...} for the
# first such text. ``re`` cannot be interrupted from inside the child, so a
# text that never finishes is caught by the parent: when the child was started
# with an 8-byte shared memory word (argv[1]: "fd:N", an inherited descriptor
# of an already unlinked file, on POSIX; "tag:NAME", an unguessable named
# mapping, on Windows -- no path either way, so nothing is left behind if the
# parent dies) it stores "index + 1" of the text it is about to run there, and
# 0 when idle, so the parent can see which text a stuck batch is on.
_WORKER_SOURCE = r"""
import json, re, struct, sys, time
source = sys.stdin.buffer
sink = sys.stdout.buffer
cache = {}
progress = None
if len(sys.argv) > 1:
    import mmap
    kind, _, ref = sys.argv[1].partition(":")
    if kind == "fd":
        progress = mmap.mmap(int(ref), 8)
    else:
        progress = mmap.mmap(-1, 8, tagname=ref)

def compile_cached(request):
    key = (request["pattern"], int(request["flags"]))
    compiled = cache.get(key)
    if compiled is None:
        if len(cache) >= 8:
            cache.clear()
        compiled = cache[key] = re.compile(key[0], key[1])
    return compiled

def answer_batch(request):
    compiled = compile_cached(request)
    search = compiled.search
    limit = float(request["limit"])
    clock = time.perf_counter
    flags = []
    reply = {}
    try:
        for index, text in enumerate(request["texts"]):
            if progress is not None:
                struct.pack_into("<I", progress, 0, index + 1)
            began = clock()
            found = search(text) is not None
            if clock() - began > limit:
                reply["timed_out_index"] = index
                break
            flags.append("1" if found else "0")
    finally:
        if progress is not None:
            struct.pack_into("<I", progress, 0, 0)
    reply["results"] = "".join(flags)
    return reply

def describe(m):
    return {"match": m.group(0), "span": [m.start(), m.end()],
            "groups": list(m.groups()), "named_groups": m.groupdict()}

def answer(request):
    mode = request["mode"]
    if mode == "test_batch":
        return answer_batch(request)
    compiled = compile_cached(request)
    text = request["text"]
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

# How often a waiting batch looks at the child's progress word.
_PROGRESS_POLL_SECONDS = 0.02
# Ceilings on one batch request, so a request line stays small and a failed
# batch wastes bounded work.
MAX_BATCH_TEXTS = 4096
MAX_BATCH_CHARS = 1_000_000


class RegexWorkerError(RuntimeError):
    """The regex child could not be started, died, or was stopped earlier."""


class RegexTimeout(Exception):
    """A request outlived its deadline; the child has been killed.

    For batch requests ``index`` is the position of the text the child was on
    (``None`` when unknown) and ``per_match`` is true when that single text,
    rather than the batch deadline, ran past the per-match limit.
    """

    def __init__(self, message: str = "", *, index: int | None = None, per_match: bool = False) -> None:
        super().__init__(message)
        self.index = index
        self.per_match = per_match


class RegexExecWorker:
    """Run caller-supplied regex requests in a child process under a deadline.

    Ownership: one instance per tool call, used from the creating thread only.
    ``close()`` must run (use it as a context manager); it kills and reaps the
    child and joins the reply reader. Holds one Python child process and one
    daemon reader thread. A timed-out or failed request kills the child, after
    which every further ``execute`` raises ``RegexWorkerError``.
    """

    def __init__(
        self,
        *,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        track_progress: bool = False,
    ) -> None:
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._replies: queue.Queue[bytes | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._stopped = False
        self._progress: mmap.mmap | None = None
        argv = [sys.executable, "-I", "-S", "-c", _WORKER_SOURCE]
        inherited: list[int] = []
        backing: Any = None
        if track_progress:
            handoff, inherited, backing = self._open_progress()
            argv.append(handoff)
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=creationflags,
                pass_fds=inherited,
            )
        except (OSError, ValueError) as exc:
            self._release_progress()
            raise RegexWorkerError(f"could not start regex worker: {exc}") from exc
        finally:
            if backing is not None:
                backing.close()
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

    def _open_progress(self) -> tuple[str, list[int], Any]:
        """Create the shared progress word; return the child's argv entry, the fds to inherit and the file to close.

        POSIX: an unlinked temporary file whose descriptor the child inherits.
        Windows: a named mapping with an unguessable name. Neither has a path
        that could outlive the processes.
        """
        try:
            if sys.platform == "win32":
                # CPython's mmap does not expose ERROR_ALREADY_EXISTS, so a name
                # collision cannot be detected; safety rests on the 128-bit random
                # name being unguessable. A same-user process that did find the
                # mapping could only freeze or advance the word, which disables
                # the per-match watch; the batch deadline and the child's own
                # per-text check still bound the run.
                tag = "sonder-regex-" + secrets.token_hex(16)
                self._progress = mmap.mmap(-1, 8, tagname=tag)
                return "tag:" + tag, [], None
            backing = tempfile.TemporaryFile()
            try:
                backing.write(bytes(8))
                backing.flush()
                self._progress = mmap.mmap(backing.fileno(), 8)
            except BaseException:
                backing.close()
                raise
            return f"fd:{backing.fileno()}", [backing.fileno()], backing
        except (OSError, ValueError) as exc:
            raise RegexWorkerError(f"could not create regex progress word: {exc}") from exc

    def _release_progress(self) -> None:
        mapped, self._progress = self._progress, None
        try:
            if mapped is not None:
                mapped.close()
        except (OSError, ValueError, BufferError):
            pass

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
        return self._decode(reply)

    def _decode(self, reply: bytes) -> dict[str, Any]:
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

    def _progress_word(self) -> int:
        """The child's progress word: 0 when idle, else 1 + the index being matched."""
        mapped = self._progress
        if mapped is None:
            return 0
        try:
            return int(struct.unpack_from("<I", mapped, 0)[0])
        except (ValueError, struct.error):
            return 0

    def execute_batch(
        self,
        pattern: str,
        flags: int,
        texts: list[str],
        *,
        per_match_limit: float,
        timeout: float,
    ) -> dict[str, Any]:
        """Run ``pattern.search`` over ``texts`` in one round trip.

        Needs ``track_progress=True``. Returns ``{"results": [bool, ...],
        "regex_seconds": float}`` with one entry per text, in order. Waits at
        most ``timeout`` seconds in total and kills the child when a single text
        stays running for ``per_match_limit`` seconds (watched through the
        child's progress word, so it fires even if the text never ends) or when
        the child itself reports a text that took longer than that. Raises
        ``RegexTimeout`` for either, with ``index`` naming the text and
        ``per_match`` true for the per-text limit, and ``RegexWorkerError`` when
        the child is gone, replies badly, or the request exceeds
        ``MAX_BATCH_TEXTS`` / ``MAX_BATCH_CHARS``.
        """
        if self._stopped:
            raise RegexWorkerError("regex worker already stopped")
        if self._progress is None:
            raise RegexWorkerError("regex worker was started without progress tracking")
        if not texts:
            return {"results": [], "regex_seconds": 0.0}
        if len(texts) > MAX_BATCH_TEXTS or sum(len(t) for t in texts) > MAX_BATCH_CHARS:
            raise RegexWorkerError("regex batch exceeds its size ceiling")
        deadline = time.monotonic() + float(timeout)
        if timeout <= 0:
            self._stop()
            raise RegexTimeout("regex time budget exhausted")
        payload = json.dumps({
            "mode": "test_batch", "pattern": pattern, "flags": flags,
            "texts": texts, "limit": float(per_match_limit),
        }).encode("ascii") + b"\n"
        stdin = self._proc.stdin
        try:
            if stdin is None:
                raise ValueError("worker stdin unavailable")
            stdin.write(payload)
            stdin.flush()
        except (OSError, ValueError) as exc:
            self._stop()
            raise RegexWorkerError("regex worker stopped unexpectedly") from exc
        watched = 0
        since = time.monotonic()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                word = self._progress_word()
                self._stop()
                raise RegexTimeout(
                    f"regex execution exceeded {float(timeout):.1f}s",
                    index=word - 1 if word > 0 else None,
                )
            try:
                reply = self._replies.get(timeout=min(_PROGRESS_POLL_SECONDS, remaining))
                break
            except queue.Empty:
                pass
            now = time.monotonic()
            word = self._progress_word()
            if word != watched:
                watched, since = word, now
            elif word > 0 and now - since >= per_match_limit:
                self._stop()
                raise RegexTimeout(
                    f"regex match exceeded {float(per_match_limit):.1f}s",
                    index=word - 1,
                    per_match=True,
                )
        if reply is None:
            self._stop()
            raise RegexWorkerError("regex worker stopped unexpectedly")
        decoded = self._decode(reply)
        flags_text = decoded.get("results")
        if not isinstance(flags_text, str) or any(c not in "01" for c in flags_text):
            self._stop()
            raise RegexWorkerError("regex worker sent an unreadable reply")
        timed_out = decoded.get("timed_out_index")
        if timed_out is not None:
            self._stop()
            raise RegexTimeout(
                f"regex match exceeded {float(per_match_limit):.1f}s",
                index=timed_out if isinstance(timed_out, int) and not isinstance(timed_out, bool) else None,
                per_match=True,
            )
        if len(flags_text) != len(texts):
            self._stop()
            raise RegexWorkerError("regex worker sent an unreadable reply")
        return {
            "results": [c == "1" for c in flags_text],
            "regex_seconds": decoded.get("regex_seconds"),
        }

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
        self._release_progress()


__all__ = ["MAX_BATCH_CHARS", "MAX_BATCH_TEXTS", "RegexExecWorker", "RegexTimeout", "RegexWorkerError"]
