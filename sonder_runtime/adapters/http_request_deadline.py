"""Total deadline for reading one HTTP request, independent of the idle timeout.

Settings (read once at import; see ``REQUEST_TIMEOUT_SECONDS`` in serve.py for
the per-recv idle timeout these sit on top of).  Both reset for every request
on a keep-alive connection and stop applying once the response begins:

* ``SONDER_REQUEST_HEADER_DEADLINE_SECONDS`` (default 10, min 2): request line
  plus headers (the served Handler is HTTP/1.0, so no keep-alive wait).
* ``SONDER_REQUEST_BODY_DEADLINE_SECONDS`` (default 60, min 5): the declared
  body, raised to ``content_length / 16 KiB/s`` (capped at 16 MiB) so large
  artifact uploads still finish.

These bound how long ONE connection can be held; they do not by themselves stop
a peer that reconnects fast enough to occupy every connection slot.  Per-peer
limits belong at the proxy or tunnel.

``socket`` timeouts bound each ``recv``; a peer that sends one byte just
inside the idle window keeps a connection (and a ``BoundedConnectionsMixin``
slot) open indefinitely without ever finishing a request.  ``DeadlineReader``
is the raw layer under ``Handler.rfile``: while a deadline is armed, every
``recv`` runs with ``min(socket idle timeout, time left)`` and raises
``TimeoutError`` once the deadline passes.  Because it sits below the buffered
reader, every ``rfile.read``/``readline`` caller is covered, however many
``recv`` calls one read needs.  The socket's own timeout is restored after each
``recv`` so code that adjusts it (discard path, streaming) keeps working.

Thread affinity: one instance per connection, used only by its handler thread.
"""
from __future__ import annotations

import io
import logging
import os
import socket
import time
from typing import Any

_log = logging.getLogger("sonder_runtime.http.deadline")


def _env_seconds(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, "") or default))
    except ValueError:
        return max(minimum, default)


REQUEST_HEADER_DEADLINE_SECONDS = _env_seconds("SONDER_REQUEST_HEADER_DEADLINE_SECONDS", 10, 2)
REQUEST_BODY_DEADLINE_SECONDS = _env_seconds("SONDER_REQUEST_BODY_DEADLINE_SECONDS", 60, 5)
# Windows' monotonic clock ticks about every 15.6 ms; a recv timeout that fires
# within one tick of the deadline is the deadline.
_CLOCK_SLACK_SECONDS = 0.02
# Slowest sustained upload rate the body deadline tolerates, in bytes/second.
MIN_BODY_RATE_BYTES_PER_SECOND = 16 * 1024
MAX_SCALED_BODY_BYTES = 16 * 1024 * 1024


def body_deadline_seconds(content_length: int, base: float) -> float:
    """Seconds allowed for a body of ``content_length`` bytes."""
    size = max(0, min(int(content_length), MAX_SCALED_BODY_BYTES))
    return max(float(base), size / MIN_BODY_RATE_BYTES_PER_SECOND)


class DeadlineReader(socket.SocketIO):
    """``SocketIO`` reader whose reads honour an optional absolute deadline."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(sock, "rb")
        self._socket = sock
        self._deadline: float | None = None
        self._phase = ""
        self.expired = False

    def arm(self, seconds: float, phase: str) -> None:
        self._deadline = time.monotonic() + float(seconds)
        self._phase = phase

    def disarm(self) -> None:
        self._deadline = None

    def _expire(self) -> None:
        # Sticky: once expired every later read on this connection fails, even
        # if route code catches the first error and tries to read again.
        if not self.expired:
            self.expired = True
            _log.warning("request %s read deadline exceeded; closing connection", self._phase)
        self._deadline = None
        raise TimeoutError("request read deadline exceeded")

    def _final_nonblocking_read(self, b: Any) -> int | None:
        """Take bytes already in the kernel buffer; expire only if none are ready."""
        sock = self._socket
        prior = sock.gettimeout()
        sock.settimeout(0)
        try:
            got = super().readinto(b)
        except (BlockingIOError, TimeoutError):
            got = None
        finally:
            try:
                sock.settimeout(prior)
            except OSError:
                pass
        if got is None:
            self._expire()
        return got

    def readinto(self, b: Any) -> int | None:
        if self.expired:
            raise TimeoutError("request read deadline exceeded")
        deadline = self._deadline
        if deadline is None:
            return super().readinto(b)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return self._final_nonblocking_read(b)
        sock = self._socket
        prior = sock.gettimeout()
        sock.settimeout(remaining if prior is None else min(prior, remaining))
        try:
            return super().readinto(b)
        except TimeoutError:
            if time.monotonic() >= deadline - _CLOCK_SLACK_SECONDS:
                self._expire()
            raise
        finally:
            try:
                sock.settimeout(prior)
            except OSError:
                pass


class DeadlineRequestMixin:
    """Mix in before ``BaseHTTPRequestHandler`` to enforce the read deadlines.

    Per connection state is one ``DeadlineReader`` installed under ``rfile``;
    the handler thread is its only user.
    """

    request_header_deadline_seconds: float = REQUEST_HEADER_DEADLINE_SECONDS
    request_body_deadline_seconds: float = REQUEST_BODY_DEADLINE_SECONDS
    _deadline_reader: DeadlineReader | None = None

    def setup(self) -> None:
        super().setup()  # type: ignore[misc]
        stock = self.rfile  # type: ignore[attr-defined,has-type,unused-ignore]
        reader = DeadlineReader(self.connection)  # type: ignore[attr-defined]
        self._deadline_reader = reader
        self.rfile = io.BufferedReader(reader)
        stock.close()

    def handle_one_request(self) -> None:
        reader = self._deadline_reader
        if reader is None:
            super().handle_one_request()  # type: ignore[misc]
            return
        reader.arm(self.request_header_deadline_seconds, "header")
        try:
            super().handle_one_request()  # type: ignore[misc]
        finally:
            reader.disarm()
            if reader.expired:
                self.close_connection = True

    def parse_request(self) -> bool:
        ok: bool = super().parse_request()  # type: ignore[misc]
        reader = self._deadline_reader
        if ok and reader is not None:
            try:
                length = int(self.headers.get("Content-Length") or 0)  # type: ignore[attr-defined]
            except ValueError:
                length = 0
            if length > 0:
                reader.arm(body_deadline_seconds(length, self.request_body_deadline_seconds), "body")
            else:
                reader.disarm()
        return ok

    def send_response_only(self, code: int, message: str | None = None) -> None:
        # The deadline covers reading the request, never generating or
        # streaming the response.
        # Defensive: a 1xx sent by route code outside parse_request would invite
        # the body, so it must not disarm.  (stdlib's 100-continue is sent inside
        # parse_request, which re-arms the body deadline afterwards.)
        if self._deadline_reader is not None and code >= 200:
            self._deadline_reader.disarm()
        super().send_response_only(code, message)  # type: ignore[misc]


__all__ = [
    "MIN_BODY_RATE_BYTES_PER_SECOND",
    "DeadlineReader",
    "DeadlineRequestMixin",
    "body_deadline_seconds",
]
