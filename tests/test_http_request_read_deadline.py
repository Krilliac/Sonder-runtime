"""Reading one request has a total deadline, not just a per-recv idle timeout."""
import socket
import threading
import time

import pytest

from sonder_runtime.adapters import http_request_deadline as request_deadline
from sonder_runtime.interfaces.http import serve as ts


class _Echo(ts.Handler):
    protocol_version = "HTTP/1.1"

    def _reply(self, payload):
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._reply(b"ok")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._reply(str(len(self.rfile.read(length))).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def port(monkeypatch):
    monkeypatch.setattr(_Echo, "request_header_deadline_seconds", 1.5, raising=False)
    monkeypatch.setattr(_Echo, "request_body_deadline_seconds", 1.5, raising=False)
    monkeypatch.setattr(_Echo, "timeout", 5)
    httpd = ts.ServeHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def _connect(port):
    sock = socket.create_connection(("127.0.0.1", port))
    sock.settimeout(10)
    return sock


def _trickle_until_closed(sock, chunks, interval=0.3, limit=8.0):
    """Send chunks slowly; return seconds until the server closes, or None."""
    start = time.monotonic()
    for chunk in chunks:
        if time.monotonic() - start > limit:
            return None
        try:
            sock.sendall(chunk)
            sock.settimeout(interval)
            if sock.recv(1) == b"":
                return time.monotonic() - start
        except TimeoutError:
            continue
        except OSError:
            return time.monotonic() - start
    return None


def _read_response(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(4096)
    head, _, rest = data.partition(b"\r\n\r\n")
    length = int(next(h for h in head.split(b"\r\n") if h.lower().startswith(b"content-length")).split(b":")[1])
    while len(rest) < length:
        rest += sock.recv(4096)
    return head, rest


def test_body_trickle_is_cut_at_body_deadline(port):
    sock = _connect(port)
    sock.sendall(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: 1000\r\n\r\n")
    elapsed = _trickle_until_closed(sock, [b"a"] * 60)
    sock.close()
    assert elapsed is not None and elapsed < 4.0


def test_header_trickle_is_cut_at_header_deadline(port):
    sock = _connect(port)
    lines = [b"GET / HTTP/1.1\r\n"] + [b"X-%d: y\r\n" % i for i in range(60)]
    elapsed = _trickle_until_closed(sock, lines)
    sock.close()
    assert elapsed is not None and elapsed < 4.0


def test_normal_request_succeeds(port):
    sock = _connect(port)
    sock.sendall(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\n\r\nhello")
    assert _read_response(sock)[1] == b"5"
    sock.close()


def test_keep_alive_second_request_gets_fresh_deadline(port, monkeypatch):
    monkeypatch.setattr(_Echo, "request_header_deadline_seconds", 2.5)
    monkeypatch.setattr(_Echo, "request_body_deadline_seconds", 2.5)
    sock = _connect(port)
    sock.sendall(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n")
    assert _read_response(sock)[1] == b"ok"
    # Each leg is about half a deadline (2x headroom); together they exceed one
    # deadline measured from the first request, so only a reset passes.
    time.sleep(1.3)
    sock.sendall(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: 4\r\n\r\n")
    time.sleep(1.3)
    sock.sendall(b"abcd")
    assert _read_response(sock)[1] == b"4"
    sock.close()


def test_expect_100_continue_body_trickle_is_cut_at_body_deadline(port):
    sock = _connect(port)
    sock.sendall(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: 1000\r\nExpect: 100-continue\r\n\r\n")
    assert sock.recv(64).startswith(b"HTTP/1.1 100")
    elapsed = _trickle_until_closed(sock, [b"a"] * 60)
    sock.close()
    assert elapsed is not None and elapsed < 4.0


def test_http10_body_trickle_is_cut_at_body_deadline(port, monkeypatch):
    # The production Handler declares no protocol_version, so it speaks HTTP/1.0.
    monkeypatch.setattr(_Echo, "protocol_version", "HTTP/1.0")
    sock = _connect(port)
    sock.sendall(b"POST /x HTTP/1.0\r\nContent-Length: 1000\r\n\r\n")
    elapsed = _trickle_until_closed(sock, [b"a"] * 60)
    sock.close()
    assert elapsed is not None and elapsed < 4.0


def test_deadline_passed_with_empty_buffer_expires_and_restores_timeout():
    left, right = socket.socketpair()
    try:
        left.settimeout(7.0)
        reader = request_deadline.DeadlineReader(left)
        reader.arm(0.05, "body")
        time.sleep(0.2)
        with pytest.raises(TimeoutError):
            reader.readinto(bytearray(8))
        assert reader.expired
        assert left.gettimeout() == 7.0
    finally:
        left.close()
        right.close()


def test_read_after_expiry_raises_at_once():
    left, right = socket.socketpair()
    try:
        reader = request_deadline.DeadlineReader(left)
        reader.arm(0.2, "body")
        buf = bytearray(8)
        with pytest.raises(TimeoutError):
            reader.readinto(buf)
        assert reader.expired
        right.sendall(b"x" * 200)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            reader.readinto(buf)
        assert time.monotonic() - start < 0.1
    finally:
        left.close()
        right.close()


def test_bytes_already_buffered_are_taken_after_deadline_passes():
    left, right = socket.socketpair()
    try:
        reader = request_deadline.DeadlineReader(left)
        reader.arm(0.05, "body")
        right.sendall(b"abcd")
        time.sleep(0.2)
        buf = bytearray(8)
        assert reader.readinto(buf) == 4
        with pytest.raises(TimeoutError):
            reader.readinto(buf)
    finally:
        left.close()
        right.close()


def test_large_body_at_reasonable_rate_is_not_cut_off(port, monkeypatch):
    monkeypatch.setattr(request_deadline, "MIN_BODY_RATE_BYTES_PER_SECOND", 20_000)
    body = b"z" * 100_000  # scaled deadline 5 s; sending takes 2 s, past the 1.5 s base
    sock = _connect(port)
    sock.sendall(b"POST /x HTTP/1.1\r\nHost: h\r\nContent-Length: %d\r\n\r\n" % len(body))
    for i in range(0, len(body), 20_000):
        sock.sendall(body[i:i + 20_000])
        time.sleep(0.4)
    assert _read_response(sock)[1] == b"100000"
    sock.close()


def test_body_deadline_scales_with_size():
    assert request_deadline.body_deadline_seconds(0, 60) == 60
    assert request_deadline.body_deadline_seconds(16 * 1024 * 1024, 60) == 1024
