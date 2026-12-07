import socket
from http.server import BaseHTTPRequestHandler
from threading import Event
from urllib.request import urlopen

import pytest

from sonder_runtime.bootstrap.managed_http import ManagedHTTPServer
from sonder_runtime.platform.runtime_threads import OwnedRuntimeThreads


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def test_real_owned_http_request_workers_and_sockets_close():
    workers = OwnedRuntimeThreads(cleanup=lambda: True)
    server = ManagedHTTPServer(("127.0.0.1", 0), Handler, workers=workers)
    serving = workers.thread(target=lambda: server.serve_forever(poll_interval=0.01))
    serving.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=2) as response:
            assert response.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()
    # Join request workers before asserting sockets_closed: the handler's
    # makefile() readers unwind in StreamRequestHandler.finish() after the
    # response bytes are written (matching CLOSE_ORDER: workers -> http-sockets).
    assert workers.close(timeout=2).clean
    assert server.sockets_closed
    assert not serving.is_alive()


def test_partial_request_socket_remains_owned_until_configured_read_timeout():
    accepted = Event()
    class PartialHandler(Handler):
        def handle(self):
            accepted.set()
            super().handle()
    workers = OwnedRuntimeThreads(cleanup=lambda: True)
    server = ManagedHTTPServer(("127.0.0.1", 0), PartialHandler, workers=workers, request_timeout_seconds=0.1)
    serving = workers.thread(target=lambda: server.serve_forever(poll_interval=0.01))
    serving.start()
    peer = socket.create_connection(server.server_address, timeout=2)
    try:
        assert accepted.wait(2)
        server.shutdown()
        server.server_close()
        assert workers.close(timeout=2).clean
        assert server.sockets_closed
    finally:
        peer.close()
        server.server_close()


def test_handler_file_references_remain_pending_until_real_worker_exit():
    accepted, release = Event(), Event()
    class HeldHandler(Handler):
        def handle(self):
            accepted.set()
            release.wait(3)
    workers = OwnedRuntimeThreads(cleanup=lambda: True)
    server = ManagedHTTPServer(("127.0.0.1", 0), HeldHandler, workers=workers)
    serving = workers.thread(target=lambda: server.serve_forever(poll_interval=0.01))
    serving.start()
    peer = socket.create_connection(server.server_address, timeout=2)
    try:
        assert accepted.wait(2)
        server.shutdown()
        server.server_close()
        assert not server.sockets_closed
        assert not workers.close(timeout=0.01).clean
    finally:
        release.set()
        peer.close()
    assert workers.close(timeout=2).clean
    assert server.sockets_closed


def test_managed_listener_binds_an_ipv6_loopback_host():
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        pytest.skip("this machine has no IPv6 loopback")
    workers = OwnedRuntimeThreads(cleanup=lambda: True)
    server = ManagedHTTPServer(("[::1]", 0), Handler, workers=workers)
    serving = workers.thread(target=lambda: server.serve_forever(poll_interval=0.01))
    serving.start()
    try:
        assert server.address_family == socket.AF_INET6
        with urlopen(f"http://[::1]:{server.server_port}/", timeout=2) as response:
            assert response.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
