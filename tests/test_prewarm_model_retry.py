"""``server.prewarm_model`` retries SI's start-up window itself; ``load_failed`` fires only when spent."""
from __future__ import annotations

import email.message
import errno
import io
import socket
import threading
import time
import urllib.error

import pytest

import server
from sonder_runtime.adapters.inference import startup_prewarm

pytestmark = pytest.mark.unit


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://127.0.0.1:11437/v1/chat/completions", code, "starting",
                                  email.message.Message(), io.BytesIO(b""))


class _Immediate:
    def __init__(self, target, **kwargs):
        self._target = target

    def start(self):
        self._target()


def _arrange(monkeypatch, outcomes):
    monkeypatch.setattr(server.sonder_speculation, "speculation_enabled", lambda: True)
    monkeypatch.setattr(server, "_serve_target", lambda tier, strict: ("prewarm-probe-model", False, False, "general"))
    monkeypatch.setattr(server, "_bridge_provider_for_tier", lambda tier: None)
    monkeypatch.setattr(server, "_auto_model_context", lambda model: 8192)
    monkeypatch.setattr(server, "owned_runtime_thread", _Immediate)
    sleeps: list[float] = []
    monkeypatch.setattr(startup_prewarm, "_retry_sleep", sleeps.append)
    monkeypatch.setattr(startup_prewarm, "probe_inference_ready", lambda base, **kw: "ready")
    posts: list[str] = []
    script = iter(outcomes)

    def fake_post(path, body, timeout=None, **kw):
        posts.append(path)
        outcome = next(script)
        if isinstance(outcome, BaseException):
            raise outcome
        return {}

    monkeypatch.setattr(server, "_post", fake_post)
    failed: list[BaseException] = []
    finished: list[str] = []
    monkeypatch.setattr(startup_prewarm, "load_failed", lambda model, exc, **kw: failed.append(exc))
    monkeypatch.setattr(startup_prewarm, "load_finished", lambda model, **kw: finished.append(model))
    return posts, sleeps, failed, finished


@pytest.mark.real_prewarm
@pytest.mark.parametrize("first", [
    pytest.param(lambda: _http_error(503), id="503"),
    pytest.param(lambda: urllib.error.URLError(ConnectionRefusedError("refused")), id="refused"),
])
def test_prewarm_model_retries_start_up_window_then_succeeds(monkeypatch, first):
    posts, sleeps, failed, finished = _arrange(monkeypatch, [first(), {}])
    assert server.prewarm_model("general") is True
    assert len(posts) == 2
    assert sleeps
    assert failed == []
    assert finished == ["prewarm-probe-model"]


@pytest.mark.real_prewarm
def test_prewarm_model_reports_failure_only_when_retries_are_exhausted(monkeypatch):
    posts, sleeps, failed, finished = _arrange(monkeypatch, [_http_error(503) for _ in range(10)])
    assert server.prewarm_model("general") is True
    assert len(posts) == 4  # run_with_prewarm_retry default max_attempts
    assert len(failed) == 1 and getattr(failed[0], "code", None) == 503
    assert finished == []


@pytest.mark.real_prewarm
def test_prewarm_model_does_not_retry_non_transient_error(monkeypatch):
    posts, _sleeps, failed, _finished = _arrange(monkeypatch, [_http_error(404), {}])
    assert server.prewarm_model("general") is True
    assert len(posts) == 1
    assert len(failed) == 1


@pytest.mark.real_prewarm
def test_prewarm_model_caller_is_not_blocked_by_retries(monkeypatch):
    _arrange(monkeypatch, [_http_error(503), {}])
    started: list[threading.Thread] = []

    class _Threaded:
        def __init__(self, target, **kwargs):
            self._t = threading.Thread(target=target, daemon=True)

        def start(self):
            started.append(self._t)
            self._t.start()

    monkeypatch.setattr(server, "owned_runtime_thread", _Threaded)
    monkeypatch.setattr(startup_prewarm, "_retry_sleep", lambda s: time.sleep(0.2))
    t0 = time.monotonic()
    assert server.prewarm_model("general") is True
    assert time.monotonic() - t0 < 0.15
    started[0].join(5)


@pytest.mark.real_prewarm
def test_prewarm_model_timeout_makes_exactly_one_post(monkeypatch):
    posts, sleeps, failed, finished = _arrange(monkeypatch, [TimeoutError("timed out"), {}, {}, {}])
    assert server.prewarm_model("general") is True
    assert len(posts) == 1
    assert sleeps == []
    assert len(failed) == 1 and isinstance(failed[0], TimeoutError)
    assert finished == []


@pytest.mark.parametrize("error", [
    pytest.param(TimeoutError("t"), id="timeout"),
    pytest.param(socket.timeout("t"), id="socket-timeout"),
    pytest.param(urllib.error.URLError(socket.timeout("t")), id="urlerror-socket-timeout"),
    pytest.param(urllib.error.URLError(TimeoutError("t")), id="urlerror-timeout"),
    pytest.param(urllib.error.URLError(OSError("dns")), id="urlerror-oserror"),
    pytest.param(OSError("dns"), id="oserror"),
])
def test_timeouts_and_generic_oserrors_are_not_retryable(error):
    assert startup_prewarm.is_retryable_prewarm_error(error) is False


@pytest.mark.parametrize("error", [
    pytest.param(_http_error(503), id="503"),
    pytest.param(ConnectionRefusedError("r"), id="refused"),
    pytest.param(urllib.error.URLError(ConnectionRefusedError("r")), id="urlerror-refused"),
    pytest.param(urllib.error.URLError(OSError(errno.ECONNREFUSED, "r")), id="urlerror-econnrefused"),
    pytest.param(urllib.error.URLError(OSError(10061, "r")), id="urlerror-wsaeconnrefused"),
])
def test_start_up_window_errors_are_retryable(error):
    assert startup_prewarm.is_retryable_prewarm_error(error) is True


def test_retry_window_is_capped_by_max_total_seconds():
    now = [0.0]
    calls: list[int] = []

    def load():
        calls.append(1)
        raise _http_error(503)

    def sleep(seconds):
        now[0] += seconds

    with pytest.raises(urllib.error.HTTPError):
        startup_prewarm.run_with_prewarm_retry(
            load, max_attempts=10, initial_backoff=1.0, max_backoff=4.0,
            sleep_fn=sleep, max_total_seconds=3.0, clock=lambda: now[0])
    assert len(calls) == 2  # t=0 fail, sleep 1 -> t=1 fail, next sleep 2 would pass 3.0
