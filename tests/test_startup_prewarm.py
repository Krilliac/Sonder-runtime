"""Unit tests for ``startup_prewarm`` HTTP status logging and SI readiness retry/backoff."""
from __future__ import annotations

import email.message
import io
import json
import logging
import urllib.error
import urllib.request

import pytest

from sonder_runtime.adapters.inference import startup_prewarm

pytestmark = pytest.mark.unit


def _http_error(code: int, reason: str = "Service Unavailable") -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    return urllib.error.HTTPError(
        "http://127.0.0.1:11437/v1/chat/completions",
        code,
        reason,
        hdrs,
        io.BytesIO(b""),
    )


def test_load_failed_logs_http_status_reason_and_urlerror_cause(caplog: pytest.LogCaptureFixture) -> None:
    err_503 = _http_error(503, "SI starting\r\nup")
    err_conn = urllib.error.URLError(ConnectionRefusedError("connection refused"))
    with caplog.at_level(logging.WARNING, logger="sonder.prewarm"):
        startup_prewarm.load_failed("qwen3:8b", err_503)
        startup_prewarm.load_failed("qwen3:8b", err_conn)
        startup_prewarm.load_failed("qwen3:8b", ValueError("bad"))
    err_503.close()

    messages = [r.getMessage() for r in caplog.records]
    assert any("HTTP 503" in m and "SI starting up" in m and "\r" not in m and "\n" not in m for m in messages)
    assert any("URLError: ConnectionRefusedError" in m for m in messages)
    assert any("not loaded (ValueError)" in m for m in messages)


def test_probe_and_wait_for_inference_ready_polls_through_503_and_conn_refused() -> None:
    states = iter([
        ConnectionRefusedError("not bound yet"),
        _http_error(503, "starting"),
        (200, json.dumps({"status": "starting"}).encode("utf-8")),
        (200, json.dumps({"status": "ready"}).encode("utf-8")),
    ])

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._buf = io.BytesIO(body)

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

        def close(self) -> None:
            self._buf.close()

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    class _FakeOpener(urllib.request.OpenerDirector):
        def open(self, fullurl: object, data: object = None, timeout: object = None) -> object:  # type: ignore[override]
            nxt = next(states)
            if isinstance(nxt, BaseException):
                raise nxt
            status, raw = nxt
            return _FakeResp(status, raw)

    sleeps: list[float] = []
    probe = lambda: startup_prewarm.probe_inference_ready(
        "http://127.0.0.1:11437", opener=_FakeOpener(),
    )
    assert startup_prewarm.wait_for_inference_ready(
        probe, max_attempts=6, initial_backoff=0.1, max_backoff=0.5, sleep_fn=sleeps.append,
    ) is True
    assert len(sleeps) == 3

    # Non-loopback URLs are never probed by startup_prewarm.
    opened: list[object] = []

    class _SpyOpener(urllib.request.OpenerDirector):
        def open(self, fullurl: object, data: object = None, timeout: object = None) -> object:  # type: ignore[override]
            opened.append(fullurl)
            raise AssertionError("must not open non-loopback URL")

    assert startup_prewarm.probe_inference_ready("https://example.com:8443", opener=_SpyOpener()) == "other"
    assert opened == []


def test_run_with_prewarm_retry_and_starter_backoff_on_503_and_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky_load() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        if calls["n"] == 2:
            err = _http_error(503, "starting")
            try:
                raise err
            finally:
                err.close()
        return "warmed"

    probe_states = iter(["starting", "ready", "ready"])
    result = startup_prewarm.run_with_prewarm_retry(
        flaky_load,
        readiness_probe=lambda: next(probe_states, "ready"),
        max_attempts=4,
        initial_backoff=0.05,
        max_backoff=0.2,
        sleep_fn=sleeps.append,
    )
    assert result == "warmed"
    assert calls["n"] == 3
    assert len(sleeps) >= 2

    # Non-retryable 404 fails immediately without sleeping or retrying.
    calls_404 = {"n": 0}
    sleeps_404: list[float] = []

    def missing_model() -> None:
        calls_404["n"] += 1
        err = _http_error(404, "Model Not Found")
        try:
            raise err
        finally:
            err.close()

    with pytest.raises(urllib.error.HTTPError):
        startup_prewarm.run_with_prewarm_retry(
            missing_model, max_attempts=4, sleep_fn=sleeps_404.append,
        )
    assert calls_404["n"] == 1
    assert sleeps_404 == []

    # run_default_model_prewarm hands off once (the worker retries); a raise is logged, never propagated.
    def boom(_tier: str) -> bool:
        raise _http_error(503, "Service Starting")

    with caplog.at_level(logging.WARNING, logger="sonder.prewarm"):
        assert startup_prewarm.run_default_model_prewarm(boom) == "failed"
    assert any("HTTP 503" in r.getMessage() for r in caplog.records)
    assert startup_prewarm.run_default_model_prewarm(lambda _t: True) == "started"
    assert startup_prewarm.run_default_model_prewarm(lambda _t: False) == "skipped"


def test_probe_treats_loading_status_and_503_as_starting() -> None:
    class _Resp:
        def __init__(self, body: bytes) -> None:
            self._b = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, _n: int = -1) -> bytes:
            return self._b

    class _Opener:
        def __init__(self, result) -> None:
            self._r = result

        def open(self, req, timeout=None):
            if isinstance(self._r, BaseException):
                raise self._r
            return _Resp(self._r)

    url = "http://127.0.0.1:11437"
    assert startup_prewarm.probe_inference_ready(url, opener=_Opener(b'{"status":"loading"}')) == "starting"
    assert startup_prewarm.probe_inference_ready(url, opener=_Opener(b'{"status":"ready"}')) == "ready"
    assert startup_prewarm.probe_inference_ready(url, opener=_Opener(_http_error(503))) == "starting"
