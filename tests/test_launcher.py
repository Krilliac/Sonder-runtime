import io
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import sonder_launcher

# Synchronization points wait for a real event, so a generous bound costs
# nothing when the host is fast and only matters when a loaded CI runner
# (sqlite fsync, thread start) is slow. Never a sleep: every wait returns
# as soon as its condition holds.
SYNC_TIMEOUT = 30.0

# Client-side socket/urlopen timeouts in the HTTP helpers. This only bounds a hung
# test; it is not a latency assertion. A loaded runner can take well over a few
# seconds to answer (journalled replies), and a client that gives up early makes
# the server hit WinError 10053.
HTTP_HANG_GUARD_SECONDS = 30


def test_linux_group_liveness_ignores_zombie_only_groups(monkeypatch, tmp_path):
    monkeypatch.setattr(sonder_launcher.sys, "platform", "linux")
    zombie = tmp_path / "101"
    zombie.mkdir()
    (zombie / "stat").write_text(
        "101 (worker with spaces) Z 1 4242 4242\n", encoding="ascii",
    )
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is False

    live = tmp_path / "102"
    live.mkdir()
    (live / "stat").write_text(
        "102 (live worker) S 1 4242 4242\n", encoding="ascii",
    )
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is True


@pytest.mark.parametrize("state", ["Z", "X", "x"])
def test_linux_group_liveness_treats_dead_states_as_stopped(
    monkeypatch, tmp_path, state,
):
    monkeypatch.setattr(sonder_launcher.sys, "platform", "linux")
    process = tmp_path / "101"
    process.mkdir()
    (process / "stat").write_text(
        "101 (worker) %s 1 4242 4242\n" % state, encoding="ascii",
    )
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is False


def test_linux_group_liveness_is_unknown_on_unreadable_or_malformed_entries(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(sonder_launcher.sys, "platform", "linux")
    unrelated = tmp_path / "100"
    unrelated.mkdir()
    (unrelated / "stat").write_text(
        "100 (other) S 1 9999 9999\n", encoding="ascii",
    )
    unreadable = tmp_path / "101"
    unreadable.mkdir()
    (unreadable / "stat").mkdir()
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is None

    (unreadable / "stat").rmdir()
    (unreadable / "stat").write_text("malformed\n", encoding="ascii")
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is None


def test_linux_group_liveness_ignores_entries_that_vanish_during_scan(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(sonder_launcher.sys, "platform", "linux")
    unrelated = tmp_path / "100"
    unrelated.mkdir()
    (unrelated / "stat").write_text(
        "100 (other) S 1 9999 9999\n", encoding="ascii",
    )
    vanished = tmp_path / "101"
    vanished.mkdir()
    assert sonder_launcher._linux_group_has_non_zombie_member(4242, tmp_path) is False


@pytest.mark.parametrize("proc_result,expected", [(False, False), (True, True), (None, True)])
def test_posix_group_liveness_uses_procfs_when_available(
    monkeypatch, proc_result, expected,
):
    monkeypatch.setattr(
        sonder_launcher.os, "killpg", lambda *_args: None, raising=False,
    )
    monkeypatch.setattr(
        sonder_launcher, "_linux_group_has_non_zombie_member",
        lambda _group_id: proc_result,
    )
    assert sonder_launcher._posix_group_alive(4242) is expected


class FakeProcess:
    def __init__(self, *, output=b"started", returncode=0, wait_error=None):
        self.pid = 424242
        self.stdin = FakeStdin()
        self.stdout = io.BytesIO(output)
        self.returncode = None
        self._final_returncode = returncode
        self._wait_error = wait_error

    def wait(self, timeout=None):
        if self._wait_error is not None:
            error, self._wait_error = self._wait_error, None
            raise error
        self.returncode = self._final_returncode
        return self.returncode

    def send_signal(self, value):
        return None


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, value):
        assert not self.closed
        self.data.extend(value)

    def flush(self):
        return None

    def close(self):
        self.closed = True


class FakeController:
    def __init__(self):
        self.actions = []
        self.idempotency_keys = []
        self.operations = {}

    def status(self):
        return {
            "ok": True, "launcher": "ready", "server_running": False,
            "server_host": "0.0.0.0", "server_port": 11435,
            "last_action": "", "last_action_ts": 0, "last_error": "",
            "server_state": "stopped", "active_operation": None,
        }

    def submit(self, action, context_size="8192", idempotency_key=""):
        self.actions.append((action, context_size))
        self.idempotency_keys.append(idempotency_key)
        operation = {
            "id": "%032x" % (len(self.operations) + 1),
            "action": action,
            "context_size": context_size,
            "phase": "queued",
            "created_ts": time.time(),
            "started_ts": None,
            "updated_ts": time.time(),
            "finished_ts": None,
            "message": "",
            "last_error": "",
            "command": [],
            "commands": [],
        }
        self.operations[operation["id"]] = operation
        return operation, True

    def operation(self, operation_id):
        return self.operations.get(operation_id)

    def operation_payload(self, operation):
        return {
            **self.status(),
            "operation_id": operation["id"],
            "operation_phase": operation["phase"],
            "operation": operation,
            "message": operation["message"],
            "command": operation["command"],
            "commands": operation["commands"],
        }


@pytest.fixture
def launcher_server(tmp_path):
    token = "a" * 32
    controller = FakeController()
    server = sonder_launcher.LauncherServer(
        ("127.0.0.1", 0), sonder_launcher.LauncherHandler,
        controller=controller, token=token,
        command_journal=sonder_launcher.command_recovery.CommandJournal(
            tmp_path / "launcher-commands.jsonl"
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % server.server_address[1], token, controller
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(url, token="", method="GET", body=None, extra_headers=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    headers.update(extra_headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=HTTP_HANG_GUARD_SECONDS) as response:
        return response.status, json.loads(response.read())


def test_launcher_requires_authentication(launcher_server):
    base, token, _ = launcher_server
    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/status")
    assert error.value.code == 401
    status, payload = request(base + "/v1/launcher/status", token)
    assert status == 200 and payload["launcher"] == "ready"


def test_launcher_reports_journal_holder_as_503_before_dispatch(launcher_server, monkeypatch):
    base, token, controller = launcher_server

    def busy(*_args, **_kwargs):
        raise sonder_launcher.command_recovery.CommandJournalLockTimeout("holder pid=12345 purpose=test")

    monkeypatch.setattr(sonder_launcher.command_recovery.CommandJournal, "receive", busy)
    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/start", token, "POST", {}, {
            "X-Sonder-Client-Id": "test-client", "X-Sonder-Command-Id": "test-command",
        })
    assert error.value.code == 503
    assert "pid=12345" in error.value.read().decode()
    assert not controller.operations


def test_launcher_exposes_only_bounded_actions(launcher_server):
    base, token, controller = launcher_server
    status, payload = request(
        base + "/v1/launcher/start", token, "POST", {"context_size": "32k"},
    )
    assert status == 202 and payload["operation_phase"] == "queued"
    assert payload["accepted"] is True
    assert controller.actions == [("start", "32k")]
    status, polled = request(
        base + "/v1/launcher/operations/" + payload["operation_id"], token,
    )
    assert status == 200 and polled["operation"]["action"] == "start"
    with pytest.raises(urllib.error.HTTPError) as error:
        request(
            base + "/v1/launcher/operations/extra/" + payload["operation_id"],
            token,
        )
    assert error.value.code == 404
    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/run", token, "POST", {"command": "whoami"})
    assert error.value.code == 404
    assert controller.actions == [("start", "32k")]


def test_launcher_returns_structured_queue_failure(launcher_server, monkeypatch):
    base, token, controller = launcher_server
    monkeypatch.setattr(
        controller,
        "submit",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("ledger unavailable")),
    )

    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/start", token, "POST", {})

    assert error.value.code == 503
    payload = json.loads(error.value.read())
    assert payload["ok"] is False
    assert "ledger unavailable" in payload["error"]


def test_launcher_rejects_invalid_or_oversized_inputs(launcher_server):
    base, token, controller = launcher_server
    for value in ("$(bad)", "1mk", "0", "1.1", "1000001", "1.1m"):
        with pytest.raises(urllib.error.HTTPError) as error:
            request(
                base + "/v1/launcher/start",
                token,
                "POST",
                {"context_size": value},
            )
        assert error.value.code == 400
    assert controller.actions == []


def test_launcher_rejects_unbounded_body_fields_and_bad_idempotency_key(
    launcher_server,
):
    base, token, controller = launcher_server
    with pytest.raises(urllib.error.HTTPError) as error:
        request(
            base + "/v1/launcher/start",
            token,
            "POST",
            {"context_size": "8k", "command": "whoami"},
        )
    assert error.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as error:
        request(
            base + "/v1/launcher/start",
            token,
            "POST",
            {"context_size": "8k"},
            {"Idempotency-Key": "bad key"},
        )
    assert error.value.code == 400
    assert controller.actions == []


def test_launcher_accepts_and_forwards_idempotency_key(launcher_server):
    base, token, controller = launcher_server
    status, _ = request(
        base + "/v1/launcher/start",
        token,
        "POST",
        {"context_size": "8k"},
        {"Idempotency-Key": "mobile-request-1234"},
    )
    assert status == 202
    assert controller.idempotency_keys == ["mobile-request-1234"]


def test_tracked_command_rejects_a_second_idempotency_identity(launcher_server):
    base, token, controller = launcher_server
    with pytest.raises(urllib.error.HTTPError) as error:
        request(
            base + "/v1/launcher/start",
            token,
            "POST",
            {},
            {
                "X-Sonder-Client-Id": "phone-1",
                "X-Sonder-Command-Id": "start-1",
                "Idempotency-Key": "legacy-key-1234",
            },
        )
    assert error.value.code == 400
    assert controller.actions == []


def test_launcher_command_journal_replays_then_acknowledges(launcher_server):
    base, token, controller = launcher_server
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "restart-1",
    }
    first_status, first = request(
        base + "/v1/launcher/restart", token, "POST", {}, headers,
    )
    replay_status, replay = request(
        base + "/v1/launcher/restart", token, "POST", {}, headers,
    )

    assert first_status == replay_status == 202
    assert first == replay
    assert controller.actions == [("restart", "8192")]
    assert controller.idempotency_keys[0].startswith("command:")

    ack_status, ack = request(
        base + "/v1/launcher/commands/ack", token, "POST", {}, headers,
    )
    assert ack_status == 200
    assert ack["state"] == "acknowledged"


def test_tracked_conflict_is_a_replayable_known_negative(launcher_server, monkeypatch):
    base, token, controller = launcher_server
    attempts = []

    def conflict(*_args):
        attempts.append(True)
        raise sonder_launcher.LauncherConflictError("already active")

    monkeypatch.setattr(controller, "submit", conflict)
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "conflict-1",
    }
    payloads = []
    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError) as error:
            request(base + "/v1/launcher/start", token, "POST", {}, headers)
        assert error.value.code == 409
        payloads.append(json.loads(error.value.read()))

    assert payloads[0] == payloads[1]
    assert attempts == [True]


def test_conflict_replay_persistence_failure_is_reported_uncertain(
    launcher_server, monkeypatch,
):
    base, token, controller = launcher_server
    monkeypatch.setattr(
        controller,
        "submit",
        lambda *_args: (_ for _ in ()).throw(
            sonder_launcher.LauncherConflictError("already active")
        ),
    )
    monkeypatch.setattr(
        sonder_launcher.command_recovery.CommandJournal,
        "complete",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("fsync failed")),
    )
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "conflict-fsync-1",
    }

    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)

    assert error.value.code == 503
    payload = json.loads(error.value.read())
    assert payload["command_state"] == "uncertain"
    assert payload["dispatch_allowed"] is False


def test_response_construction_failure_after_submit_is_durably_uncertain(
    launcher_server, monkeypatch,
):
    base, token, controller = launcher_server
    monkeypatch.setattr(
        controller,
        "operation_payload",
        lambda _operation: (_ for _ in ()).throw(OSError("status unavailable")),
    )
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "payload-failure-1",
    }
    with pytest.raises(urllib.error.HTTPError) as first_error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)
    assert first_error.value.code == 503
    assert json.loads(first_error.value.read())["command_state"] == "uncertain"

    with pytest.raises(urllib.error.HTTPError) as retry_error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)
    assert retry_error.value.code == 409
    assert json.loads(retry_error.value.read())["command_state"] == "uncertain"
    assert controller.actions == [("start", "8192")]


def test_result_persistence_failure_becomes_durably_uncertain(
    launcher_server, monkeypatch,
):
    base, token, controller = launcher_server
    original = sonder_launcher.command_recovery.CommandJournal.complete

    def fail_complete(self, *args, **kwargs):
        raise OSError("result fsync failed")

    monkeypatch.setattr(
        sonder_launcher.command_recovery.CommandJournal, "complete", fail_complete,
    )
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "uncertain-1",
    }
    with pytest.raises(urllib.error.HTTPError) as first_error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)
    assert first_error.value.code == 503
    assert json.loads(first_error.value.read())["command_state"] == "uncertain"

    monkeypatch.setattr(
        sonder_launcher.command_recovery.CommandJournal, "complete", original,
    )
    with pytest.raises(urllib.error.HTTPError) as retry_error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)
    assert retry_error.value.code == 409
    assert json.loads(retry_error.value.read())["command_state"] == "uncertain"
    assert controller.actions == [("start", "8192")]


def test_invalid_stored_replay_fails_closed(launcher_server, monkeypatch):
    base, token, controller = launcher_server
    monkeypatch.setattr(
        sonder_launcher.command_recovery.CommandJournal,
        "receive",
        lambda *_args, **_kwargs: {
            "state": "completed",
            "dispatch": False,
            "result": {"status": "202", "payload": [], "headers": {"X": "bad\r\nY: z"}},
        },
    )
    headers = {
        "X-Sonder-Client-Id": "phone-1",
        "X-Sonder-Command-Id": "bad-replay-1",
    }
    with pytest.raises(urllib.error.HTTPError) as error:
        request(base + "/v1/launcher/start", token, "POST", {}, headers)
    assert error.value.code == 503
    assert json.loads(error.value.read())["error"] == "stored command result is invalid"
    assert controller.actions == []


def test_launcher_rejects_unsafe_http_body_framing(launcher_server):
    base, token, controller = launcher_server

    def raw(data, headers):
        request_object = urllib.request.Request(
            base + "/v1/launcher/start",
            data=data,
            headers={"Authorization": "Bearer " + token, **headers},
            method="POST",
        )
        return urllib.request.urlopen(request_object, timeout=HTTP_HANG_GUARD_SECONDS)

    with pytest.raises(urllib.error.HTTPError) as error:
        raw(b"{}", {})
    assert error.value.code == 415
    parsed = urllib.parse.urlsplit(base)
    with socket.create_connection((parsed.hostname, parsed.port), timeout=HTTP_HANG_GUARD_SECONDS) as client:
        client.sendall(
            (
                "POST /v1/launcher/start HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Authorization: Bearer %s\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
                "2\r\n{}\r\n0\r\n\r\n"
            ).encode("ascii")
            % token.encode("ascii")
        )
        response = b""
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            response += chunk
    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert b"transfer encoding is not supported" in response
    with pytest.raises(urllib.error.HTTPError) as error:
        raw(
            b"x" * (sonder_launcher.MAX_BODY + 1),
            {"Content-Type": "application/json"},
        )
    assert error.value.code == 413
    assert controller.actions == []


def test_launcher_rejects_incomplete_request_body(launcher_server):
    base, token, controller = launcher_server
    parsed = urllib.parse.urlsplit(base)
    with socket.create_connection((parsed.hostname, parsed.port), timeout=HTTP_HANG_GUARD_SECONDS) as client:
        client.sendall(
            (
                "POST /v1/launcher/start HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Authorization: Bearer %s\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 10\r\n"
                "Connection: close\r\n\r\n{}"
            ).encode("ascii")
            % token.encode("ascii")
        )
        client.shutdown(socket.SHUT_WR)
        response = b""
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            response += chunk
    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert b"request body is incomplete" in response
    assert controller.actions == []


@pytest.mark.parametrize("value", ["1", "8192", "32k", "256.5k", "1m"])
def test_launcher_accepts_bounded_context_sizes(value):
    assert sonder_launcher.normalize_context_size(value) == value


def test_nonloopback_binding_requires_strong_token_and_tls():
    with pytest.raises(ValueError, match="at least 24"):
        sonder_launcher.validate_configuration("0.0.0.0", "short")
    with pytest.raises(ValueError, match="requires TLS"):
        sonder_launcher.validate_configuration("0.0.0.0", "x" * 24)
    sonder_launcher.validate_configuration(
        "0.0.0.0", "x" * 24, cert="cert.pem", key="key.pem"
    )
    sonder_launcher.validate_configuration(
        "0.0.0.0",
        "x" * 24,
        allow_insecure_http_for_development=True,
    )
    with pytest.raises(ValueError, match="both TLS certificate and key"):
        sonder_launcher.validate_configuration(
            "0.0.0.0", "x" * 24, cert="cert.pem"
        )
    sonder_launcher.validate_configuration("127.0.0.1", "")
    sonder_launcher.validate_configuration("::1", "")


def test_loopback_validation_does_not_trust_dns_resolution(monkeypatch):
    resolutions = []

    def resolve(host):
        resolutions.append(host)
        return "127.0.0.1"

    monkeypatch.setattr(sonder_launcher.socket, "gethostbyname", resolve)

    with pytest.raises(ValueError, match="requires TLS"):
        sonder_launcher.validate_configuration(
            "attacker-controlled.example", "x" * 24
        )
    assert resolutions == []
    sonder_launcher.validate_configuration("127.0.0.2", "")
    sonder_launcher.validate_configuration("[::1]", "")


def test_invalid_remote_transport_is_rejected_before_socket_construction(monkeypatch):
    constructed = []
    monkeypatch.setattr(
        sonder_launcher,
        "LauncherServer",
        lambda *args, **kwargs: constructed.append((args, kwargs)),
    )

    with pytest.raises(ValueError, match="requires TLS"):
        sonder_launcher.serve("0.0.0.0", 11436, "x" * 24)
    with pytest.raises(ValueError, match="both TLS certificate and key"):
        sonder_launcher.serve(
            "0.0.0.0", 11436, "x" * 24, cert="cert.pem"
        )
    with pytest.raises(OSError):
        sonder_launcher.serve(
            "0.0.0.0",
            11436,
            "x" * 24,
            cert="missing-cert.pem",
            key="missing-key.pem",
        )
    assert constructed == []


def test_launcher_sets_tls12_minimum_before_wrapping_server_socket(monkeypatch):
    wrapped = []

    class FakeContext:
        minimum_version = None

        def __init__(self, protocol):
            assert protocol == ssl.PROTOCOL_TLS_SERVER

        def load_cert_chain(self, cert, key):
            assert (cert, key) == ("cert.pem", "key.pem")

        def wrap_socket(self, sock, *, server_side, do_handshake_on_connect=True):
            assert self.minimum_version == ssl.TLSVersion.TLSv1_2
            assert server_side is True
            # The handshake must not run inside accept() on the serve thread.
            assert do_handshake_on_connect is False
            wrapped.append(sock)
            raise RuntimeError("stop before serving")

    server_socket = object()
    monkeypatch.setattr(sonder_launcher.ssl, "SSLContext", FakeContext)
    monkeypatch.setattr(
        sonder_launcher, "LauncherServer",
        lambda *args, **kwargs: type("FakeServer", (), {"socket": server_socket})(),
    )

    with pytest.raises(RuntimeError, match="stop before serving"):
        sonder_launcher.serve(
            "127.0.0.1", 11436, "", controller=object(),
            cert="cert.pem", key="key.pem",
        )

    assert wrapped == [server_socket]


def _self_signed_loopback_pair(tmp_path):
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "launcher-cert.pem"
    key_path = tmp_path / "launcher-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return str(cert_path), str(key_path)


def test_silent_tls_client_does_not_block_other_launcher_requests(monkeypatch, tmp_path):
    cert, key = _self_signed_loopback_pair(tmp_path)
    created = []
    ready = threading.Event()

    class CapturingServer(sonder_launcher.LauncherServer):
        tls_handshake_timeout = 1.0

        def __init__(self, *args, **kwargs):
            kwargs["command_journal"] = sonder_launcher.command_recovery.CommandJournal(
                tmp_path / "launcher-commands.jsonl"
            )
            super().__init__(*args, **kwargs)
            created.append(self)
            ready.set()

    monkeypatch.setattr(sonder_launcher, "LauncherServer", CapturingServer)
    monkeypatch.setenv("SONDER_LAUNCHER_QUIET", "1")
    thread = threading.Thread(
        target=sonder_launcher.serve,
        args=("127.0.0.1", 0, "a" * 32),
        kwargs={"controller": FakeController(), "cert": cert, "key": key},
        daemon=True,
    )
    thread.start()
    assert ready.wait(SYNC_TIMEOUT)
    server = created[0]
    port = server.server_address[1]
    silent = socket.create_connection(("127.0.0.1", port), timeout=SYNC_TIMEOUT)
    try:
        # Once the silent peer is accepted (TCP backlog), a blocking
        # handshake inside accept() would starve this request until timeout.
        client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_context.check_hostname = False
        client_context.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(
            "https://127.0.0.1:%d/v1/launcher/status" % port,
            headers={"Authorization": "Bearer " + "a" * 32},
        )
        with urllib.request.urlopen(req, timeout=5, context=client_context) as response:
            assert response.status == 200
            assert json.loads(response.read())["ok"] is True

        # The silent peer is dropped after the bounded handshake timeout
        # instead of pinning a worker thread forever.
        silent.settimeout(SYNC_TIMEOUT)
        started = time.monotonic()
        try:
            assert silent.recv(1) == b""
        except ConnectionResetError:
            pass
        assert time.monotonic() - started < SYNC_TIMEOUT
    finally:
        silent.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_main_forwards_explicit_insecure_development_override(monkeypatch):
    seen = {}
    monkeypatch.setattr(sonder_launcher, "LauncherController", lambda **kwargs: object())
    monkeypatch.setattr(
        sonder_launcher,
        "serve",
        lambda *args: seen.setdefault("args", args),
    )

    assert sonder_launcher.main([
        "--host",
        "0.0.0.0",
        "--token",
        "x" * 24,
        "--allow-insecure-http-for-development",
    ]) == 0
    assert seen["args"][-1] is True


def test_main_rejects_remote_plaintext_before_controller_side_effects(monkeypatch):
    constructed = []
    monkeypatch.setattr(
        sonder_launcher,
        "LauncherController",
        lambda **kwargs: constructed.append(kwargs),
    )

    assert sonder_launcher.main([
        "--host", "0.0.0.0", "--token", "x" * 24,
    ]) == 2
    assert constructed == []


def test_main_reports_controller_initialization_failure(monkeypatch):
    monkeypatch.setattr(
        sonder_launcher,
        "LauncherController",
        lambda **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("bad db")),
    )
    assert sonder_launcher.main(["--host", "127.0.0.1"]) == 2


def make_controller(tmp_path, **kwargs):
    return sonder_launcher.LauncherController(
        tmp_path,
        db_path=tmp_path / "sonder-launcher.sqlite3",
        health_token_path=tmp_path / "sonder-launcher-health.token",
        start_timeout=kwargs.pop("start_timeout", 2),
        stop_timeout=kwargs.pop("stop_timeout", 2),
        **kwargs,
    )


def test_controller_rejects_nonloopback_managed_runtime_host(tmp_path):
    with pytest.raises(ValueError, match="managed Sonder API host must be loopback"):
        make_controller(tmp_path, server_host="0.0.0.0")


def test_controller_constructs_fixed_headless_command(monkeypatch, tmp_path):
    (tmp_path / "sonder_headless.py").write_text("# fixture", encoding="utf-8")
    seen = {}
    states = iter(["stopped", "healthy", "healthy"])
    def fake_popen(command, **kwargs):
        process = FakeProcess()
        seen.update(command=command, kwargs=kwargs, process=process)
        return process
    monkeypatch.setattr(sonder_launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        sonder_launcher, "_process_start_identity", lambda pid: "test-process"
    )
    controller = make_controller(
        tmp_path, python="python-test", server_host="127.0.0.1", server_port=11435,
    )
    def persist_before_release(*args):
        assert bytes(seen["process"].stdin.data) == b""
        seen["persisted"] = True
    monkeypatch.setattr(controller, "_persist_control_started", persist_before_release)
    monkeypatch.setattr(controller, "_server_state", lambda: next(states))
    payload = controller.action("start", "8192")
    assert seen["command"] == [
        "python-test", str(tmp_path / "sonder_headless.py"), "start",
        "--host", "127.0.0.1", "--port", "11435", "--context-size", "8192",
    ]
    assert "shell" not in seen["kwargs"]
    if os.name == "nt":
        expected_flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        assert seen["kwargs"]["creationflags"] == expected_flags
        assert "start_new_session" not in seen["kwargs"]
    else:
        assert seen["kwargs"]["start_new_session"] is True
        assert "creationflags" not in seen["kwargs"]
    assert seen["kwargs"]["stdin"] is subprocess.PIPE
    assert seen["kwargs"]["stdout"] is subprocess.PIPE
    assert seen["kwargs"]["stderr"] is subprocess.STDOUT
    assert seen["kwargs"]["env"]["SONDER_HOST"] == "127.0.0.1"
    assert seen["kwargs"]["env"]["SONDER_PORT"] == "11435"
    assert seen["kwargs"]["env"][sonder_launcher.CONTROL_GATE_ENV] == "1"
    assert (
        seen["kwargs"]["env"][sonder_launcher.sonder_health.ROLE_ENV]
        == sonder_launcher.sonder_health.MANAGED_ROLE
    )
    assert bytes(seen["process"].stdin.data) == b"\x01"
    assert seen["process"].stdin.closed is True
    assert seen["persisted"] is True
    assert (
        seen["kwargs"]["env"][sonder_launcher.sonder_health.TOKEN_ENV]
        == controller.health_token
    )
    assert payload["command"][:3] == ["python-test", "sonder_headless.py", "start"]
    assert payload["ok"] is True


def test_stop_fails_when_server_remains_reachable(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(
        controller,
        "_run",
        lambda *args, **kwargs: (0, "stop requested", ["python", "headless", "stop"]),
    )
    monkeypatch.setattr(controller, "_wait_for_state", lambda *args: False)
    monkeypatch.setattr(controller, "_server_state", lambda: "healthy")

    payload = controller.action("stop")

    assert payload["ok"] is False
    assert payload["server_running"] is True
    assert "remained healthy" in payload["last_error"]


def test_restart_waits_for_down_transition_before_start(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    calls = []
    transitions = []

    def fake_run(action, context_size, timeout):
        calls.append(action)
        return 0, "%s complete" % action, ["python", "headless", action]

    def fake_wait(running, deadline):
        transitions.append(running)
        return True

    monkeypatch.setattr(controller, "_run", fake_run)
    monkeypatch.setattr(controller, "_wait_for_state", fake_wait)
    monkeypatch.setattr(controller, "_server_state", lambda: "healthy")

    payload = controller.action("restart", "32k")

    assert payload["ok"] is True
    assert calls == ["stop", "start"]
    assert transitions == [False, True]
    assert [command[-1] for command in payload["commands"]] == ["stop", "start"]


def test_launcher_command_start_failure_is_structured(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(
        sonder_launcher.subprocess, "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("runtime missing")),
    )
    monkeypatch.setattr(controller, "_server_state", lambda: "stopped")

    payload = controller.action("start")

    assert payload["ok"] is False
    assert "could not start" in payload["message"]
    assert "could not start" in payload["last_error"]


def test_launcher_command_timeout_is_structured(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    process = FakeProcess(
        returncode=-9,
        wait_error=subprocess.TimeoutExpired(["python", "headless"], 2),
    )
    monkeypatch.setattr(sonder_launcher.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(
        sonder_launcher, "_process_start_identity", lambda pid: "test-process"
    )
    monkeypatch.setattr(controller, "_terminate_control_tree", lambda *a, **k: True)
    monkeypatch.setattr(controller, "_server_state", lambda: "stopped")

    payload = controller.action("start")

    assert payload["ok"] is False
    assert "timed out" in payload["message"]
    assert "timed out" in payload["last_error"]


def _successful_result(action):
    return {
        "ok": True,
        "message": "%s complete" % action,
        "last_error": "",
        "commands": [["python", "sonder_headless.py", action]],
    }


def test_async_operation_is_persisted_and_pollable(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(
        controller,
        "action",
        lambda action, context_size, timeout=None: _successful_result(action),
    )

    queued, created = controller.submit(
        "start", "32k", "mobile-request-0001"
    )
    finished = controller.wait_operation(queued["id"], timeout=2)

    assert created is True
    assert queued["phase"] == "queued"
    assert finished["phase"] == "succeeded"
    assert finished["commands"][-1][-1] == "start"
    reopened = make_controller(tmp_path)
    assert reopened.operation(queued["id"])["phase"] == "succeeded"


def test_idempotent_replay_and_single_active_operation(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def blocked(action, context_size, timeout=None):
        entered.set()
        assert release.wait(SYNC_TIMEOUT)
        return _successful_result(action)

    monkeypatch.setattr(controller, "action", blocked)
    first, created = controller.submit("start", "8k", "mobile-request-0002")
    assert created is True and entered.wait(SYNC_TIMEOUT)

    replay, created = controller.submit("start", "8k", "mobile-request-0002")
    assert created is False and replay["id"] == first["id"]
    with pytest.raises(sonder_launcher.LauncherConflictError, match="different"):
        controller.submit("start", "16k", "mobile-request-0002")
    with pytest.raises(sonder_launcher.LauncherConflictError, match="already active"):
        controller.submit("stop", "8k")

    release.set()
    assert controller.wait_operation(first["id"], SYNC_TIMEOUT)["phase"] == "succeeded"


def test_cross_controller_lock_does_not_steal_from_live_local_owner(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def blocked(action, context_size, timeout=None):
        entered.set()
        assert release.wait(SYNC_TIMEOUT)
        return _successful_result(action)

    monkeypatch.setattr(controller, "action", blocked)
    operation, _ = controller.submit("start")
    assert entered.wait(SYNC_TIMEOUT)
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            "UPDATE sonder_launcher_operation_lock SET lease_until=0 WHERE id=1"
        )
    second = make_controller(tmp_path)

    assert second.status()["active_operation"]["id"] == operation["id"]
    with pytest.raises(sonder_launcher.LauncherConflictError):
        second.submit("stop")

    release.set()
    assert controller.wait_operation(operation["id"], SYNC_TIMEOUT)["phase"] == "succeeded"


def test_dead_owner_is_interrupted_and_stale_worker_cannot_overwrite(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def blocked(action, context_size, timeout=None):
        entered.set()
        assert release.wait(SYNC_TIMEOUT)
        return _successful_result(action)

    monkeypatch.setattr(controller, "action", blocked)
    operation, _ = controller.submit("start")
    assert entered.wait(SYNC_TIMEOUT)
    with controller._threads_lock:
        worker = controller._threads[operation["id"]]
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            """
            UPDATE sonder_launcher_operation_lock
            SET owner_pid=99999999, lease_until=0 WHERE id=1
            """
        )

    recovered = make_controller(tmp_path)
    assert recovered.operation(operation["id"])["phase"] == "interrupted"
    assert recovered.status()["active_operation"] is None
    release.set()
    worker.join(timeout=SYNC_TIMEOUT)
    # The stale worker must have finished its overwrite attempt; otherwise the
    # assertion below would pass only because the worker had not tried yet.
    assert not worker.is_alive()
    assert recovered.operation(operation["id"])["phase"] == "interrupted"


def test_operation_output_and_history_are_bounded(monkeypatch, tmp_path):
    controller = make_controller(tmp_path, retention=2)
    monkeypatch.setattr(
        controller,
        "action",
        lambda action, context_size, timeout=None: {
            **_successful_result(action),
            "message": "x" * (sonder_launcher.MAX_OPERATION_OUTPUT + 500),
        },
    )
    ids = []
    for index in range(3):
        operation, _ = controller.submit(
            "start", idempotency_key="retention-key-%04d" % index
        )
        ids.append(operation["id"])
        finished = controller.wait_operation(operation["id"], SYNC_TIMEOUT)
        assert len(finished["message"]) == sonder_launcher.MAX_OPERATION_OUTPUT
        assert finished["message"].startswith("[output truncated]\n")

    with sqlite3.connect(controller.db_path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM sonder_launcher_operations"
        ).fetchone()[0]
    assert count == 2
    assert controller.operation(ids[0]) is None
    assert controller.operation(ids[-1])["phase"] == "succeeded"


def test_health_token_is_persistent_private_and_passed_without_proxy(
    monkeypatch,
    tmp_path,
):
    monkeypatch.delenv(sonder_launcher.sonder_health.TOKEN_ENV, raising=False)
    controller = make_controller(tmp_path, server_port=25435)
    assert len(controller.health_token) >= 32
    if os.name == "nt":
        # Windows privacy is inherited from the per-user NTFS state directory;
        # POSIX group/other mode bits are synthetic and cannot validate its DACL.
        assert controller.health_token_path.is_file()
        assert not controller.health_token_path.is_symlink()
        assert controller.health_token_path.parent == tmp_path
    else:
        assert os.stat(controller.health_token_path).st_mode & 0o077 == 0
    assert make_controller(tmp_path, server_port=25435).health_token == controller.health_token

    seen = {}

    class Response:
        status = 200

        def read(self, size):
            return json.dumps(
                sonder_launcher.sonder_health.response_payload(
                    controller.health_token,
                    seen["nonce"],
                    controller.server_port,
                    pid=123,
                )
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, request, timeout):
            seen["request"] = request
            seen["timeout"] = timeout
            headers = {key.lower(): value for key, value in request.headers.items()}
            seen["nonce"] = headers[
                sonder_launcher.sonder_health.NONCE_HEADER.lower()
            ]
            return Response()

    def build_opener(handler):
        seen["proxies"] = handler.proxies
        return Opener()

    monkeypatch.setattr(sonder_launcher, "_reachable", lambda *args: True)
    monkeypatch.setattr(sonder_launcher.urllib.request, "build_opener", build_opener)

    assert controller._server_state() == "healthy"
    assert seen["proxies"] == {}
    header_values = {key.lower(): value for key, value in seen["request"].headers.items()}
    assert sonder_launcher.sonder_health.NONCE_HEADER.lower() in header_values
    assert "x-sonder-launcher-health-token" not in header_values
    assert controller.health_token not in header_values.values()
    # The probe proves it holds the token without sending it.
    assert sonder_launcher.sonder_health.request_proof_matches(
        controller.health_token,
        seen["nonce"],
        header_values[sonder_launcher.sonder_health.REQUEST_PROOF_HEADER.lower()],
    )


def test_health_probe_uses_configured_ipv6_loopback(monkeypatch, tmp_path):
    controller = make_controller(tmp_path, server_host="::1", server_port=25435)
    seen = {}

    class Response:
        status = 200

        def read(self, size):
            return json.dumps(
                sonder_launcher.sonder_health.response_payload(
                    controller.health_token,
                    seen["nonce"],
                    controller.server_port,
                    pid=123,
                )
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            headers = {key.lower(): value for key, value in request.headers.items()}
            seen["nonce"] = headers[
                sonder_launcher.sonder_health.NONCE_HEADER.lower()
            ]
            return Response()

    def reachable(host, port, timeout=0.4):
        seen["reachable"] = (host, port, timeout)
        return True

    monkeypatch.setattr(sonder_launcher, "_reachable", reachable)
    monkeypatch.setattr(
        sonder_launcher.urllib.request,
        "build_opener",
        lambda handler: Opener(),
    )

    assert controller._server_state() == "healthy"
    assert seen["reachable"][:2] == ("::1", 25435)
    assert seen["url"].startswith("http://[::1]:25435")


def _scripted_health_probe(monkeypatch, controller, outcomes):
    """Drive the real ``_server_state`` through scripted probe outcomes.

    Each outcome is ``"closed"`` (port not reachable), ``"valid"`` (a
    verified managed payload) or an exception the opener raises.
    """
    script = iter(outcomes)
    current = {}

    class Response:
        status = 200

        def read(self, size):
            return json.dumps(
                sonder_launcher.sonder_health.response_payload(
                    controller.health_token,
                    current["nonce"],
                    controller.server_port,
                    pid=123,
                )
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, request, timeout):
            headers = {key.lower(): value for key, value in request.headers.items()}
            current["nonce"] = headers[
                sonder_launcher.sonder_health.NONCE_HEADER.lower()
            ]
            outcome = current["outcome"]
            if isinstance(outcome, BaseException):
                raise outcome
            return Response()

    def reachable(*args, **kwargs):
        current["outcome"] = next(script)
        return current["outcome"] != "closed"

    monkeypatch.setattr(sonder_launcher, "_reachable", reachable)
    monkeypatch.setattr(
        sonder_launcher.urllib.request, "build_opener", lambda handler: Opener(),
    )


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
    urllib.error.URLError(TimeoutError("timed out")),
])
def test_health_probe_without_an_answer_is_indeterminate(monkeypatch, tmp_path, error):
    controller = make_controller(tmp_path)
    _scripted_health_probe(monkeypatch, controller, [error])
    assert controller._server_state() == "indeterminate"


def test_health_probe_http_error_is_a_foreign_listener(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    error = urllib.error.HTTPError("http://127.0.0.1/", 404, "Not Found", {}, io.BytesIO())
    _scripted_health_probe(monkeypatch, controller, [error])
    assert controller._server_state() == "foreign_listener"


def test_start_keeps_polling_while_the_bound_runtime_is_not_yet_serving(
    monkeypatch, tmp_path,
):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(sonder_launcher, "POLL_INTERVAL_SECONDS", 0.01)
    # initial check: port closed; after start: bound but slow, then verified;
    # status(): verified.
    _scripted_health_probe(
        monkeypatch, controller,
        ["closed", TimeoutError("timed out"), TimeoutError("timed out"), "valid", "valid"],
    )
    monkeypatch.setattr(
        controller, "_run",
        lambda *args, **kwargs: (0, "", ["python", "headless", "start"]),
    )

    payload = controller.action("start")

    assert payload["ok"] is True, payload["last_error"]
    assert payload["server_state"] == "healthy"


def test_initial_check_retries_an_unanswered_probe_before_deciding(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(sonder_launcher, "POLL_INTERVAL_SECONDS", 0.01)
    _scripted_health_probe(
        monkeypatch, controller, [TimeoutError("timed out"), "valid", "valid"],
    )
    monkeypatch.setattr(
        controller, "_run",
        lambda *args, **kwargs: pytest.fail("a healthy runtime needs no start"),
    )

    payload = controller.action("start")

    assert payload.get("ok", True) is True
    assert "already running" in payload["message"]


def test_a_port_that_never_answers_is_refused_before_any_command(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(sonder_launcher, "POLL_INTERVAL_SECONDS", 0.01)
    from sonder_runtime.adapters import launcher_probe

    monkeypatch.setattr(launcher_probe, "INITIAL_PROBE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(controller, "_server_state", lambda: "indeterminate")
    monkeypatch.setattr(
        controller, "_run",
        lambda *args, **kwargs: pytest.fail("an unverified listener must block commands"),
    )

    payload = controller.action("restart")

    assert payload["ok"] is False
    assert "unverified listener" in payload["last_error"]
    assert payload["server_running"] is False


def test_launcher_status_reports_only_verified_managed_role(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(controller, "_server_state", lambda: "healthy")
    payload = controller.status()
    assert payload["server_running"] is True
    assert payload["server_role"] == sonder_launcher.sonder_health.MANAGED_ROLE


def test_foreign_listener_blocks_all_mutating_commands(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(controller, "_server_state", lambda: "foreign_listener")
    monkeypatch.setattr(
        controller,
        "_run",
        lambda *args, **kwargs: pytest.fail("foreign listener must block commands"),
    )

    for action in ("start", "stop", "restart"):
        payload = controller.action(action)
        assert payload["ok"] is False
        assert payload["server_state"] == "foreign_listener"
        assert "unverified listener" in payload["last_error"]


def test_windows_pid_probe_never_uses_os_kill(monkeypatch):
    monkeypatch.setattr(sonder_launcher.os, "name", "nt")
    monkeypatch.setattr(
        sonder_launcher.os,
        "kill",
        lambda *args: pytest.fail("os.kill must not be called on Windows"),
    )
    assert sonder_launcher._pid_alive(99999999) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group regression")
def test_timeout_terminates_control_grandchild_and_bounds_output(
    monkeypatch,
    tmp_path,
):
    hang_guard = 60.0
    grandchild_ready = tmp_path / "grandchild.ready"
    control_ready = tmp_path / "control.ready"
    monkeypatch.setenv("TEST_GRANDCHILD_READY", str(grandchild_ready))
    monkeypatch.setenv("TEST_CONTROL_READY", str(control_ready))
    # The control command signals readiness through marker files: the grandchild
    # writes its marker only after SIGTERM is ignored, and the control command
    # writes its own only after the grandchild marker exists and both output
    # lines are flushed.
    (tmp_path / "sonder_headless.py").write_text(
        """
import os
import subprocess
import sys
import time

if sys.stdin.buffer.read(2) != b"\\x01":
    raise SystemExit(2)
child = subprocess.Popen(
    [
        sys.executable,
        "-c",
        "import os,signal,time;"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        "open(os.environ['TEST_GRANDCHILD_READY'], 'w').close();"
        "time.sleep(120)",
    ],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
guard = time.monotonic() + 60
while not os.path.exists(os.environ["TEST_GRANDCHILD_READY"]):
    if time.monotonic() > guard:
        raise SystemExit(3)
    time.sleep(0.01)
print("x" * 100000, flush=True)
print("child=%s" % child.pid, flush=True)
open(os.environ["TEST_CONTROL_READY"], "w").close()
time.sleep(30)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(sonder_launcher, "CONTROL_TERMINATE_GRACE_SECONDS", 0.1)
    # Only reached on a hang: SIGKILL reaping normally takes milliseconds.
    monkeypatch.setattr(sonder_launcher, "CONTROL_KILL_GRACE_SECONDS", 15.0)

    class ReadyGatedPopen(subprocess.Popen):
        """Never let the launcher's deadline run before the child is ready."""

        def wait(self, timeout=None):
            deadline = time.monotonic() + hang_guard
            while not control_ready.exists():
                if time.monotonic() > deadline:
                    pytest.fail("control command never reported ready")
                time.sleep(0.01)
            return super().wait(timeout=timeout)

    monkeypatch.setattr(sonder_launcher.subprocess, "Popen", ReadyGatedPopen)
    controller = make_controller(tmp_path, python=sys.executable)

    code, output, _ = controller._run("start", timeout=0.2)

    assert code == 124
    assert len(output) <= sonder_launcher.MAX_OPERATION_OUTPUT
    assert output.startswith("[output truncated]\n")
    assert "timed out" in output
    child_pid = int(
        next(line for line in output.splitlines() if line.startswith("child=")).split(
            "=", 1
        )[1]
    )
    # The launcher only returns after confirming the group is gone, but poll
    # (bounded) so a slow reaper cannot make the final observation flaky.
    deadline = time.monotonic() + hang_guard
    while True:
        fields = sonder_launcher._linux_process_fields(child_pid)
        if not fields or fields["state"] == "Z":
            break
        assert time.monotonic() < deadline, "grandchild survived the timeout"
        time.sleep(0.05)


@pytest.mark.skipif(os.name == "nt", reason="POSIX detached-process regression")
def test_successful_control_command_does_not_kill_detached_child(tmp_path):
    (tmp_path / "sonder_headless.py").write_text(
        """
import subprocess
import sys

if sys.stdin.buffer.read(2) != b"\\x01":
    raise SystemExit(2)
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
""",
        encoding="utf-8",
    )
    controller = make_controller(tmp_path, python=sys.executable)

    code, output, _ = controller._run("start", timeout=2)
    child_pid = int(output.strip())
    fields = sonder_launcher._linux_process_fields(child_pid)
    try:
        assert code == 0
        assert fields and fields["state"] != "Z"
    finally:
        if fields:
            try:
                os.killpg(fields["group"], sonder_launcher.signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX failed-tree regression")
def test_nonzero_control_exit_terminates_delayed_grandchild(monkeypatch, tmp_path):
    (tmp_path / "sonder_headless.py").write_text(
        """
import subprocess
import sys

if sys.stdin.buffer.read(2) != b"\\x01":
    raise SystemExit(2)
child = subprocess.Popen(
    [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
raise SystemExit(7)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(sonder_launcher, "CONTROL_TERMINATE_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(sonder_launcher, "CONTROL_KILL_GRACE_SECONDS", 1.0)
    controller = make_controller(tmp_path, python=sys.executable)

    code, output, _ = controller._run("start", timeout=2)
    child_pid = int(output.strip())
    fields = sonder_launcher._linux_process_fields(child_pid)

    assert code == 7
    assert not fields or fields["state"] == "Z"


@pytest.mark.skipif(os.name == "nt", reason="POSIX persisted-tree regression")
def test_stale_recovery_terminates_persisted_control_tree(tmp_path):
    script = tmp_path / "owned_tree.py"
    script.write_text(
        """
import signal
import subprocess
import sys
import time

child = subprocess.Popen(
    [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
time.sleep(30)
""",
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid = int(parent.stdout.readline().strip())
    identity = sonder_launcher._process_start_identity(parent.pid)
    controller = make_controller(tmp_path)
    operation_id = "d" * 32
    owner_id = "dead-owner"
    now = time.time()
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            """
            INSERT INTO sonder_launcher_operations(
                id,action,context_size,phase,created_ts,updated_ts,owner_id,
                owner_pid,owner_host,lease_until,hard_deadline,control_pid,
                control_identity,control_group_id,control_platform,
                control_started_ts
            ) VALUES(?,?,?,'running',?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                operation_id, "start", "8192", now, now, owner_id,
                99999999, socket.gethostname(), 0, 0, parent.pid, identity,
                parent.pid, "posix-session", now,
            ),
        )
        connection.execute(
            """
            UPDATE sonder_launcher_operation_lock SET operation_id=?, owner_id=?,
                owner_pid=99999999, owner_host=?, lease_until=0 WHERE id=1
            """,
            (operation_id, owner_id, socket.gethostname()),
        )
    try:
        recovered = make_controller(tmp_path)
        parent.wait(timeout=3)
        assert recovered.operation(operation_id)["phase"] == "interrupted"
        assert not (
            sonder_launcher._linux_process_fields(child_pid)
            and sonder_launcher._linux_process_fields(child_pid)["state"] != "Z"
        )
        assert recovered.status()["active_operation"] is None
    finally:
        try:
            os.killpg(parent.pid, sonder_launcher.signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_stale_recovery_retains_lock_when_tree_cannot_be_proven_gone(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    operation_id = "c" * 32
    owner_id = "unreconciled-owner"
    now = time.time()
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            """
            INSERT INTO sonder_launcher_operations(
                id,action,context_size,phase,created_ts,updated_ts,owner_id,
                owner_pid,owner_host,lease_until,hard_deadline,control_pid,
                control_identity,control_group_id,control_platform
            ) VALUES(?,?,?,'running',?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                operation_id, "start", "8192", now, now, owner_id,
                99999999, socket.gethostname(), 0, 0, 43210,
                "unknown-process", 43210, "posix-session",
            ),
        )
        connection.execute(
            """
            UPDATE sonder_launcher_operation_lock SET operation_id=?, owner_id=?,
                owner_pid=99999999, owner_host=?, lease_until=0 WHERE id=1
            """,
            (operation_id, owner_id, socket.gethostname()),
        )
    monkeypatch.setattr(controller, "_terminate_control_tree", lambda *args: False)

    controller.recover_interrupted()

    with sqlite3.connect(controller.db_path) as connection:
        phase, last_error = connection.execute(
            "SELECT phase,last_error FROM sonder_launcher_operations WHERE id=?",
            (operation_id,),
        ).fetchone()
        lock_id = connection.execute(
            "SELECT operation_id FROM sonder_launcher_operation_lock WHERE id=1"
        ).fetchone()[0]
    assert phase == "running"
    assert "could not be proven stopped" in last_error
    assert lock_id == operation_id


def test_remote_owner_never_signals_coincident_local_process_group(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(sonder_launcher, "_process_matches", lambda *args: True)
    monkeypatch.setattr(
        sonder_launcher.os,
        "killpg",
        lambda *args: pytest.fail("remote process metadata must never be signalled"),
        raising=False,
    )
    monkeypatch.setattr(
        sonder_launcher,
        "_windows_descendants",
        lambda *args: pytest.fail("remote process metadata must never be inspected"),
    )
    monkeypatch.setattr(
        sonder_launcher,
        "_windows_terminate_pid",
        lambda *args: pytest.fail("remote process metadata must never be signalled"),
    )
    operation = {
        "control_pid": 43210,
        "control_identity": "remote-boot:identity",
        "control_group_id": 43210,
        "control_platform": "posix-session",
        "control_exit_code": None,
        "owner_host": "different-host.example",
    }

    assert controller._terminate_control_tree(operation) is False


def test_control_identity_is_persisted_before_worker_waits(monkeypatch, tmp_path):
    release = tmp_path / "release-control"
    (tmp_path / "sonder_headless.py").write_text(
        "from pathlib import Path\n"
        "import time\n"
        "release = Path(__file__).with_name('release-control')\n"
        "deadline = time.monotonic() + 15\n"
        "while not release.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "if not release.exists():\n"
        "    raise SystemExit(9)\n"
        "print('working', flush=True)\n",
        encoding="utf-8",
    )
    controller = make_controller(
        tmp_path, python=sys.executable, start_timeout=15,
    )
    states = iter(["stopped", "healthy"])
    monkeypatch.setattr(controller, "_server_state", lambda: next(states))
    monkeypatch.setattr(controller, "_wait_for_state", lambda *args: True)

    operation, _ = controller.submit("start")
    row = None
    # The suite can be CPU-starved on small Windows hosts; wait for the atomic
    # metadata publication itself instead of treating a transient running row
    # with no child metadata as a partially persisted record.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with sqlite3.connect(controller.db_path) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM sonder_launcher_operations WHERE id=?",
                (operation["id"],),
            ).fetchone()
        if row and row["control_identity"]:
            break
        time.sleep(0.01)

    release.write_text("release\n", encoding="ascii")
    assert row["phase"] == "running"
    assert row["control_pid"]
    assert row["control_pid"] == row["control_group_id"]
    assert row["control_identity"]
    assert row["control_platform"] in {"posix-session", "windows-process-group"}
    assert row["hard_deadline"] > row["created_ts"]
    finished = controller.wait_operation(operation["id"], 15)
    assert finished["phase"] == "succeeded", finished


@pytest.mark.skipif(os.name == "nt", reason="POSIX detached recovery regression")
def test_stale_recovery_preserves_proven_successful_detached_child(tmp_path):
    script = tmp_path / "successful_detach.py"
    script.write_text(
        """
import subprocess
import sys

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
""",
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    identity = sonder_launcher._process_start_identity(parent.pid)
    child_pid = int(parent.stdout.readline().strip())
    parent.wait(timeout=2)
    controller = make_controller(tmp_path)
    operation_id = "e" * 32
    owner_id = "dead-after-success"
    now = time.time()
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            """
            INSERT INTO sonder_launcher_operations(
                id,action,context_size,phase,created_ts,updated_ts,owner_id,
                owner_pid,owner_host,lease_until,hard_deadline,control_pid,
                control_identity,control_group_id,control_platform,
                control_started_ts,control_finished_ts,control_exit_code
            ) VALUES(?,?,?,'running',?,?,?,?,?,?,?,?,?,?,?,?,?,0)
            """,
            (
                operation_id, "start", "8192", now, now, owner_id,
                99999999, socket.gethostname(), 0, 0, parent.pid, identity,
                parent.pid, "posix-session", now, now,
            ),
        )
        connection.execute(
            """
            UPDATE sonder_launcher_operation_lock SET operation_id=?, owner_id=?,
                owner_pid=99999999, owner_host=?, lease_until=0 WHERE id=1
            """,
            (operation_id, owner_id, socket.gethostname()),
        )
    child_fields = sonder_launcher._linux_process_fields(child_pid)
    try:
        recovered = make_controller(tmp_path)
        current_fields = sonder_launcher._linux_process_fields(child_pid)
        assert recovered.operation(operation_id)["phase"] == "interrupted"
        assert current_fields and current_fields["state"] != "Z"
        assert recovered.status()["active_operation"] is None
    finally:
        if child_fields:
            try:
                os.killpg(child_fields["group"], sonder_launcher.signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_expired_hard_deadline_recovers_even_with_live_worker(monkeypatch, tmp_path):
    controller = make_controller(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def blocked(action, context_size, timeout=None):
        entered.set()
        assert release.wait(SYNC_TIMEOUT)
        return _successful_result(action)

    monkeypatch.setattr(controller, "action", blocked)
    operation, _ = controller.submit("start")
    assert entered.wait(SYNC_TIMEOUT)
    with sqlite3.connect(controller.db_path) as connection:
        connection.execute(
            "UPDATE sonder_launcher_operations SET hard_deadline=0.5 WHERE id=?",
            (operation["id"],),
        )

    controller.recover_interrupted()
    assert controller.operation(operation["id"])["phase"] == "interrupted"
    release.set()
    assert controller.wait_operation(operation["id"], SYNC_TIMEOUT)["phase"] == "interrupted"


def test_forced_normal_finalization_failure_uses_emergency_transaction(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(
        controller,
        "action",
        lambda action, context_size, timeout=None: _successful_result(action),
    )
    calls = []

    def fail_finalize(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("forced finalization failure")

    monkeypatch.setattr(controller, "_finish_operation", fail_finalize)
    operation, _ = controller.submit("start")
    finished = controller.wait_operation(operation["id"], SYNC_TIMEOUT)

    assert len(calls) == len(sonder_launcher.FINALIZE_RETRY_DELAYS)
    assert finished["phase"] == "succeeded"
    assert controller.status()["active_operation"] is None


def test_total_finalization_failure_is_recovered_after_worker_exits(
    monkeypatch,
    tmp_path,
):
    controller = make_controller(tmp_path)
    monkeypatch.setattr(
        controller,
        "action",
        lambda action, context_size, timeout=None: _successful_result(action),
    )
    monkeypatch.setattr(
        controller,
        "_finish_operation",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("normal finalizer unavailable")
        ),
    )
    monkeypatch.setattr(
        controller,
        "_emergency_finish_operation",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("emergency finalizer unavailable")
        ),
    )

    operation, _ = controller.submit("start")
    finished = controller.wait_operation(operation["id"], SYNC_TIMEOUT)

    assert finished["phase"] == "interrupted"
    assert controller.status()["active_operation"] is None


def test_post_handshake_idle_tls_client_is_closed_within_handler_timeout(monkeypatch, tmp_path):
    cert, key = _self_signed_loopback_pair(tmp_path)
    created = []
    ready = threading.Event()

    class FastTimeoutHandler(sonder_launcher.LauncherHandler):
        timeout = 0.4

    class CapturingServer(sonder_launcher.LauncherServer):
        tls_handshake_timeout = 1.0

        def __init__(self, *args, **kwargs):
            kwargs["command_journal"] = sonder_launcher.command_recovery.CommandJournal(
                tmp_path / "launcher-commands.jsonl"
            )
            super().__init__(*args, **kwargs)
            created.append(self)
            ready.set()

    assert sonder_launcher.LauncherHandler.timeout == 10.0
    monkeypatch.setattr(sonder_launcher, "LauncherHandler", FastTimeoutHandler)
    monkeypatch.setattr(sonder_launcher, "LauncherServer", CapturingServer)
    monkeypatch.setenv("SONDER_LAUNCHER_QUIET", "1")
    thread = threading.Thread(
        target=sonder_launcher.serve,
        args=("127.0.0.1", 0, "a" * 32),
        kwargs={"controller": FakeController(), "cert": cert, "key": key},
        daemon=True,
    )
    thread.start()
    assert ready.wait(SYNC_TIMEOUT)
    server = created[0]
    port = server.server_address[1]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(("127.0.0.1", port), timeout=SYNC_TIMEOUT)
    tls_sock = ctx.wrap_socket(raw, server_hostname="127.0.0.1")
    try:
        # Handshake succeeded; send zero HTTP bytes and verify server closes promptly.
        tls_sock.settimeout(SYNC_TIMEOUT)
        started = time.monotonic()
        try:
            assert tls_sock.recv(1) == b""
        except (ConnectionResetError, ssl.SSLError):
            pass
        assert time.monotonic() - started < 3.0
    finally:
        tls_sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_launcher_server_bounds_concurrent_connections(tmp_path):
    class CappedHandler(sonder_launcher.LauncherHandler):
        timeout = 2.0

    class CappedServer(sonder_launcher.LauncherServer):
        max_connections = 1

    server = CappedServer(
        ("127.0.0.1", 0),
        CappedHandler,
        controller=FakeController(),
        token="a" * 32,
        command_journal=sonder_launcher.command_recovery.CommandJournal(
            tmp_path / "launcher-commands.jsonl"
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    first = socket.create_connection(("127.0.0.1", port), timeout=SYNC_TIMEOUT)
    try:
        deadline = time.monotonic() + 2.0
        while server.active_connections < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.active_connections == 1
        second = socket.create_connection(("127.0.0.1", port), timeout=SYNC_TIMEOUT)
        try:
            second.settimeout(2.0)
            data = second.recv(4096)
            assert b"503 Service Unavailable" in data
            assert b"too many open connections" in data
        finally:
            second.close()
    finally:
        first.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_m01_08_launcher_strips_launcher_token_from_managed_child_and_config_secrets(
    monkeypatch, tmp_path,
):
    import sonder_headless
    from sonder_runtime.platform import config as runtime_config
    from sonder_runtime.platform import logging as runtime_logging

    synthetic_tok = "syn-m01-08-launcher-token-0123456789abcdef"
    synthetic_key = "syn-m01-08-launcher-key-fedcba9876543210"
    monkeypatch.setenv("SONDER_LAUNCHER_TOKEN", synthetic_tok)
    monkeypatch.setenv("SONDER_LAUNCHER_KEY", synthetic_key)

    assert "SONDER_LAUNCHER_TOKEN" in runtime_config.SECRET_ENV_KEYS
    assert "SONDER_LAUNCHER_TOKEN" in runtime_logging.SECRET_ENV_VARS
    assert synthetic_tok not in runtime_logging.Redactor().redact(f"leaked {synthetic_tok}")

    headless_env = sonder_headless._child_environment()
    assert "SONDER_LAUNCHER_TOKEN" not in headless_env
    assert "SONDER_LAUNCHER_KEY" not in headless_env

    (tmp_path / "sonder_headless.py").write_text("# fixture", encoding="utf-8")
    captured = {}

    def fake_popen(command, **kwargs):
        captured["env"] = dict(kwargs.get("env") or {})
        return FakeProcess()

    monkeypatch.setattr(sonder_launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        sonder_launcher, "_process_start_identity", lambda pid: "test-process",
    )
    controller = make_controller(tmp_path, python="python-test")
    rc, _, _ = controller._run("start")
    assert rc == 0
    assert "SONDER_LAUNCHER_TOKEN" not in captured["env"]
    assert "SONDER_LAUNCHER_KEY" not in captured["env"]


def test_m01_08_launcher_throttles_repeated_auth_failures_without_locking_valid_token(
    launcher_server,
):
    import http.client

    base, token, _controller = launcher_server
    parsed = urllib.parse.urlsplit(base)

    def _get(auth_value: str):
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        try:
            conn.request("GET", "/v1/launcher/status", headers={"Authorization": auth_value})
            resp = conn.getresponse()
            resp.read()
            return resp.status, resp.getheader("Retry-After")
        finally:
            conn.close()

    statuses = []
    retry_after = None
    for _ in range(15):
        code, ra = _get("Bearer wrong-token-0000000000000000")
        statuses.append(code)
        if code == 429:
            retry_after = ra
            break
    assert 401 in statuses, f"expected initial 401 before throttle, got {statuses}"
    assert 429 in statuses, f"expected 429 throttle, got {statuses}"
    assert retry_after and int(retry_after) >= 1

    # Valid token still works during lockout and does not clear attacker lockout.
    good_status, _ = _get(f"Bearer {token}")
    assert good_status == 200
    bad_status, _ = _get("Bearer still-wrong-0000000000000000")
    assert bad_status == 429


def test_m01_08_launcher_rejects_duplicate_framing_headers_and_deep_json(
    launcher_server,
):
    base, token, controller = launcher_server
    parsed = urllib.parse.urlsplit(base)

    def _raw_exchange(raw_bytes: bytes) -> bytes:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=HTTP_HANG_GUARD_SECONDS) as client:
            client.sendall(raw_bytes)
            out = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                out += chunk
            return out

    # 1. Empty first Transfer-Encoding header followed by Transfer-Encoding: chunked.
    resp_te = _raw_exchange(
        (
            "POST /v1/launcher/start HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            "Transfer-Encoding:\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Content-Length: 2\r\n"
            "Connection: close\r\n\r\n{}"
        ).encode("ascii")
    )
    assert b" 400 " in resp_te.split(b"\r\n", 1)[0]
    assert b"transfer encoding is not supported" in resp_te

    # 2. Duplicate Content-Length headers.
    resp_cl = _raw_exchange(
        (
            "POST /v1/launcher/start HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n"
            "Content-Length: 5\r\n"
            "Connection: close\r\n\r\n{}"
        ).encode("ascii")
    )
    assert b" 400 " in resp_cl.split(b"\r\n", 1)[0]
    assert b"Content-Length" in resp_cl

    # 3. Deeply nested JSON triggering RecursionError must return 400 invalid JSON.
    deep_body = b"[" * 6000 + b"]" * 6000
    resp_deep = _raw_exchange(
        (
            "POST /v1/launcher/start HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(deep_body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + deep_body
    )
    assert resp_deep, "server dropped connection instead of returning 400"
    assert b" 400 " in resp_deep.split(b"\r\n", 1)[0]
    assert b"invalid JSON" in resp_deep
    assert controller.actions == []

    # 4. Nesting just past the launcher's explicit bound is refused on every
    # interpreter, including ones whose json parser would not raise
    # RecursionError at this depth (or at all, as on Python 3.14).
    from sonder_runtime.adapters.launcher.http_handler import DEFAULT_MAX_JSON_DEPTH

    over = DEFAULT_MAX_JSON_DEPTH + 1
    shallow_over_body = b'{"a":' * over + b"1" + b"}" * over
    resp_over = _raw_exchange(
        (
            "POST /v1/launcher/start HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(shallow_over_body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + shallow_over_body
    )
    assert b" 400 " in resp_over.split(b"\r\n", 1)[0]
    assert b"invalid JSON: nesting too deep" in resp_over
    assert controller.actions == []


def test_m01_08_json_nesting_exceeds_counts_only_structural_brackets():
    from sonder_runtime.adapters.launcher.http_handler import json_nesting_exceeds

    assert not json_nesting_exceeds(b"{}", 1)
    assert not json_nesting_exceeds(b'{"a":[1,2]}', 2)
    assert json_nesting_exceeds(b'{"a":[1,2]}', 1)
    # Brackets inside strings, including after an escaped quote, do not count.
    assert not json_nesting_exceeds(b'{"k":"[[[[{{{{\\"[[[["}', 1)
    # A deep body is caught without parsing it.
    assert json_nesting_exceeds(b"[" * 6000 + b"]" * 6000, 64)
    # Many sibling containers are wide, not deep.
    assert not json_nesting_exceeds(b"[" + b"[]," * 500 + b"[]]", 2)


def test_m01_09_launcher_auth_handles_non_ascii_token_headers_without_crashing(
    launcher_server,
):
    base, _token, _controller = launcher_server
    parsed = urllib.parse.urlsplit(base)

    for header_line in (
        b"Authorization: Bearer " + b"\xe9" * 32 + b"\r\n",
        b"X-Sonder-Launcher-Token: " + b"\xe9" * 32 + b"\r\n",
    ):
        with socket.create_connection((parsed.hostname, parsed.port), timeout=HTTP_HANG_GUARD_SECONDS) as client:
            client.sendall(
                b"GET /v1/launcher/status HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                + header_line
                + b"Connection: close\r\n\r\n"
            )
            response = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response += chunk
        assert response, "server dropped connection on non-ASCII auth header"
        assert b" 401 " in response.split(b"\r\n", 1)[0]


def test_m01_08_auth_throttle_delays_failed_attempts_and_longer_during_lockout():
    from sonder_runtime.adapters.launcher.http_handler import AuthFailureThrottle

    now = [100.0]
    slept: list[float] = []
    throttle = AuthFailureThrottle(
        threshold=3, window_seconds=60.0, lockout_seconds=30.0,
        clock=lambda: now[0], failure_delay_seconds=0.25,
        lockout_delay_seconds=2.0, sleep=slept.append,
    )
    results = []
    for _ in range(5):
        retry_after = throttle.record_failure("10.0.0.9")
        throttle.delay_failure(retry_after)
        results.append(retry_after)
    # Two plain failures, the third trips the lockout, the rest land inside it.
    assert results[:2] == [0, 0] and all(r >= 1 for r in results[2:])
    assert slept == [0.25, 0.25, 2.0, 2.0, 2.0]


def test_m01_08_launcher_delays_failed_auth_but_not_valid_token(tmp_path):
    import http.client

    from sonder_runtime.adapters.launcher.http_handler import AuthFailureThrottle

    token = "b" * 32
    server = sonder_launcher.LauncherServer(
        ("127.0.0.1", 0), sonder_launcher.LauncherHandler,
        controller=FakeController(), token=token,
        command_journal=sonder_launcher.command_recovery.CommandJournal(
            tmp_path / "launcher-commands.jsonl"
        ),
    )
    slept: list[float] = []
    sleep_lock = threading.Lock()

    def _record_sleep(seconds: float) -> None:
        with sleep_lock:
            slept.append(seconds)

    server._auth_throttle = AuthFailureThrottle(
        threshold=2, failure_delay_seconds=0.5, lockout_delay_seconds=3.0,
        sleep=_record_sleep,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def _get(auth_value: str) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/v1/launcher/status", headers={"Authorization": auth_value})
            resp = conn.getresponse()
            resp.read()
            return resp.status
        finally:
            conn.close()

    try:
        assert _get("Bearer wrong-token-0000000000000000") == 401
        assert _get("Bearer wrong-token-0000000000000000") == 429
        assert _get("Bearer wrong-token-0000000000000000") == 429
        with sleep_lock:
            assert slept == [0.5, 3.0, 3.0]
        # The valid token is still served during the lockout and is never delayed.
        assert _get(f"Bearer {token}") == 200
        with sleep_lock:
            assert slept == [0.5, 3.0, 3.0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
