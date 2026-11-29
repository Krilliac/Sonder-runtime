"""Sonder Inference request headers the runtime must send.

Inference honours X-Sonder-No-Capture, X-Sonder-Task-Id and
X-Sonder-Deadline-Ms (openai.cpp parse_correlation).  No-capture is the
privacy header: it must be sent unless the operator opted in to capture.
"""
from __future__ import annotations

import dataclasses

import pytest

from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    ENV_ALLOW_TEXT_CAPTURE,
    correlation_headers,
)
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from tests.test_sonder_inference_gateway import FakeInference, _ctx, _gateway

_ON = {ENV_ALLOW_TEXT_CAPTURE: "1"}


def _context(**kwargs):
    kwargs.setdefault("correlation_id", "turn-1")
    return local_owner_context(**kwargs)


@pytest.mark.parametrize("env", [{}, {ENV_ALLOW_TEXT_CAPTURE: ""}, {ENV_ALLOW_TEXT_CAPTURE: "0"},
                                 {ENV_ALLOW_TEXT_CAPTURE: "maybe"}, {ENV_ALLOW_TEXT_CAPTURE: "off"}])
def test_no_capture_is_sent_by_default_and_for_any_non_opt_in_value(env):
    assert correlation_headers(_context(), env)["X-Sonder-No-Capture"] == "1"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "on", "yes", " 1 "])
def test_explicit_opt_in_omits_no_capture(value):
    assert "X-Sonder-No-Capture" not in correlation_headers(
        _context(), {ENV_ALLOW_TEXT_CAPTURE: value})


def test_process_environment_is_the_default_source(monkeypatch):
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    assert correlation_headers(_context())["X-Sonder-No-Capture"] == "1"
    monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    assert "X-Sonder-No-Capture" not in correlation_headers(_context())


def test_no_capture_reaches_the_wire_on_a_real_generate_call():
    fake = FakeInference()
    gateway = _gateway(fake)
    gateway._env = {}
    gateway.generate(ModelRequest(prompt="secret", tier="fast"), _ctx())
    assert fake.posts[0][2]["X-Sonder-No-Capture"] == "1"

    opted = FakeInference()
    gateway = _gateway(opted)
    gateway._env = _ON
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert "X-Sonder-No-Capture" not in opted.posts[0][2]


def test_task_id_only_when_known_and_valid():
    assert "X-Sonder-Task-Id" not in correlation_headers(_context(), {})
    context = dataclasses.replace(_context(), task_id="task-42.a:b")
    assert correlation_headers(context, {})["X-Sonder-Task-Id"] == "task-42.a:b"


def test_deadline_only_when_known_and_is_relative_milliseconds():
    assert "X-Sonder-Deadline-Ms" not in correlation_headers(_context(), {})
    value = correlation_headers(_context(timeout_seconds=30.0), {})["X-Sonder-Deadline-Ms"]
    assert value.isascii() and value.isdigit()
    assert 29_000 <= int(value) <= 30_000


def test_expired_deadline_is_omitted_and_huge_deadline_is_clamped():
    assert "X-Sonder-Deadline-Ms" not in correlation_headers(_context(timeout_seconds=0.0), {})
    huge = correlation_headers(_context(timeout_seconds=1e12), {})["X-Sonder-Deadline-Ms"]
    assert int(huge) == 2**31 - 1


@pytest.mark.parametrize("bad", [
    "task\r\nX-Evil: 1", "task\n", "task\r", "tâsk", "ü", "has space", "x" * 129, "", "a\x00b",
])
def test_task_id_cannot_inject_headers(bad):
    context = dataclasses.replace(_context(), task_id=bad)
    headers = correlation_headers(context, {})
    assert "X-Sonder-Task-Id" not in headers
    for name, value in headers.items():
        assert "\r" not in name + value and "\n" not in name + value
        assert (name + value).isascii()
    assert "X-Evil" not in headers


def test_non_string_task_id_is_ignored():
    context = dataclasses.replace(_context(), task_id=123)  # type: ignore[arg-type]
    assert "X-Sonder-Task-Id" not in correlation_headers(context, {})


def test_gateway_constructor_wires_env(monkeypatch):
    monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    fake = FakeInference()
    _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert "X-Sonder-No-Capture" not in fake.posts[0][2]
