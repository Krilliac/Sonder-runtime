"""Regression tests for WARNING-level per-client deduplication of auth-throttle logs."""

from __future__ import annotations

from email.message import Message
import logging

import sonder_runtime.interfaces.http.serve as ts


class _AlwaysRefusedLifecycle:
    def auth_attempt_allowed(self, _peer: str) -> bool:
        return False

    def reserve_auth_attempt(self, _peer: str) -> bool:
        return False


def _make_handler(client_ip: str, *, path: str = "/v1/models", method: str = "GET"):
    handler = object.__new__(ts.Handler)
    handler.command = method
    handler.path = path
    handler.client_address = (client_ip, 54321)
    handler.headers = Message()
    handler._correlation_id = "corr-test"
    handler._request_started = 100.0
    sent = []
    handler._send_json_payload = lambda payload, status=200, headers=None, elapsed_ms=None: (
        sent.append((status, payload, headers)) or True
    )
    return handler, sent


def test_n_auth_throttle_rejections_emit_single_warning_no_errors_and_preserve_debug(
    monkeypatch, caplog
):
    if hasattr(ts, "_reset_auth_throttle_log"):
        ts._reset_auth_throttle_log()
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: _AlwaysRefusedLifecycle())
    now = [1000.0]
    monkeypatch.setattr(ts.time, "monotonic", lambda: now[0])

    caplog.set_level(logging.DEBUG, logger=ts._serve_logger.name)
    for _ in range(20):
        handler, sent = _make_handler("198.51.100.25")
        assert handler._auth_rate_limited() is True
        assert sent and sent[0][0] == 429

    records = [r for r in caplog.records if r.name == ts._serve_logger.name]
    errors = [r for r in records if r.levelno >= logging.ERROR]
    warnings = [
        r for r in records
        if r.levelno == logging.WARNING and "auth rate limit exceeded" in r.getMessage()
    ]
    debugs = [
        r for r in records
        if r.levelno == logging.DEBUG and "_auth_rate_limited" in r.getMessage()
    ]

    assert errors == []
    assert len(warnings) == 1
    assert "198.51.100.25" in warnings[0].getMessage()
    assert len(debugs) == 20


def test_auth_throttle_dedupe_is_per_client_and_reports_suppressed_count_after_window(
    monkeypatch, caplog
):
    if hasattr(ts, "_reset_auth_throttle_log"):
        ts._reset_auth_throttle_log()
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: _AlwaysRefusedLifecycle())
    now = [2000.0]
    monkeypatch.setattr(ts.time, "monotonic", lambda: now[0])

    caplog.set_level(logging.WARNING, logger=ts._serve_logger.name)

    for _ in range(5):
        handler, _ = _make_handler("198.51.100.1")
        assert handler._auth_rate_limited() is True
    handler_b, _ = _make_handler("198.51.100.2")
    assert handler_b._auth_rate_limited() is True

    initial_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == ts._serve_logger.name and r.levelno == logging.WARNING
    ]
    assert len(initial_warnings) == 2
    assert any("198.51.100.1" in msg for msg in initial_warnings)
    assert any("198.51.100.2" in msg for msg in initial_warnings)

    caplog.clear()
    now[0] += 61.0
    handler_after, _ = _make_handler("198.51.100.1")
    assert handler_after._auth_rate_limited() is True

    later_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == ts._serve_logger.name and r.levelno == logging.WARNING
    ]
    assert len(later_warnings) == 1
    assert "198.51.100.1" in later_warnings[0]
    assert "4" in later_warnings[0]


def test_auth_throttle_dedupe_map_is_bounded(monkeypatch):
    ts._reset_auth_throttle_log()
    monkeypatch.setattr(ts, "TLS_TERMINATED_BY_PROXY", False)
    monkeypatch.setattr(ts, "_AUTH_THROTTLE_LOG_MAX_CLIENTS", 4)
    monkeypatch.setattr(ts.sonder_lifecycle, "get", lambda: _AlwaysRefusedLifecycle())
    monkeypatch.setattr(ts.time, "monotonic", lambda: 3000.0)

    for idx in range(10):
        handler, _ = _make_handler(f"203.0.113.{idx}")
        assert handler._auth_rate_limited() is True

    assert len(ts._read_routes._AUTH_THROTTLE_LOG) <= 4
    ts._reset_auth_throttle_log()
