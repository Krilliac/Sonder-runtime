"""Wiring of Sonder Inference headers beyond chat: embeddings, responses, tasks."""
from __future__ import annotations

import io

import pytest

from sonder_runtime.adapters import embeddings
from sonder_runtime.adapters import legacy_chat_bridge
from sonder_runtime.adapters.inference.si_text_capture import (
    ENV_ALLOW_TEXT_CAPTURE,
    no_capture_headers,
    text_capture_opted_in,
)
from sonder_runtime.adapters.inference.sonder_responses_client import (
    ResponsesCorrelationHeaders,
    SonderResponsesConfig,
    ResponsesRequest,
    build_request_headers,
)
from sonder_runtime.application.context import (
    bind_task_id,
    current_task_id,
    local_owner_context,
    safe_task_id,
)
from sonder_runtime.application.ports.model_gateway import ModelRequest
from tests.test_sonder_inference_gateway import FakeInference, _gateway


def test_shared_helper_decision():
    assert no_capture_headers({}) == {"X-Sonder-No-Capture": "1"}
    assert no_capture_headers({ENV_ALLOW_TEXT_CAPTURE: "yes"}) == {}
    assert not text_capture_opted_in({ENV_ALLOW_TEXT_CAPTURE: "2"})


@pytest.mark.parametrize("opt_in", [False, True])
def test_responses_client_sends_no_capture_on_same_terms(monkeypatch, opt_in):
    if opt_in:
        monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    else:
        monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    config = SonderResponsesConfig(base_url="http://127.0.0.1:11437")
    request = ResponsesRequest(model="m", input="hi")
    headers = build_request_headers(request, config=config)
    assert ("X-Sonder-No-Capture" in headers) is (not opt_in)


def test_responses_correlation_carries_task_id():
    context = local_owner_context(correlation_id="c-1")
    import dataclasses
    context = dataclasses.replace(context, task_id="task-7")
    assert ResponsesCorrelationHeaders.from_operation_context(context).to_headers()["X-Sonder-Task-Id"] == "task-7"
    bad = dataclasses.replace(context, task_id="bad id\r\n")
    assert "X-Sonder-Task-Id" not in ResponsesCorrelationHeaders.from_operation_context(bad).to_headers()


def test_embeddings_post_sends_no_capture(monkeypatch):
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    seen = {}

    class _Ticket:
        def body(self, data):
            return data

    class _Admit:
        def __enter__(self):
            return _Ticket()

        def __exit__(self, *a):
            return False

    class _Service:
        def admit(self, *a, **k):
            return _Admit()

    monkeypatch.setattr(embeddings.gpu_admission, "process_service", lambda: _Service())

    def fake_open(req, timeout=None):
        seen.update(dict(req.header_items()))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(embeddings.ollama_endpoint, "open_url", fake_open)
    with embeddings._admitted_embeddings_response({"input": ["x"]}, "http://127.0.0.1:11437", 1):
        pass
    assert seen.get("X-sonder-no-capture") == "1"
    assert seen.get("X-sonder-local-only") == "1"


def test_si_gateway_embed_post_carries_no_capture():
    from tests.test_sonder_inference_gateway import _ctx, _health

    health = _health(models=("bge-small",))
    health["backends"] = [{"name": "mock", "available": True, "capabilities": ["chat", "embeddings"]}]

    def handler(url, payload, headers):
        return {
            "object": "list", "model": "bge-small",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
            "sonder": {"api_version": 1, "request_id": "e-1"},
        }

    fake = FakeInference(health=health, chat=handler)
    gateway = _gateway(fake, model="mock")
    gateway._env = {}
    gateway.embed(["hello"], _ctx())
    posts = [p for p in fake.posts if p[0].endswith("/v1/embeddings")]
    assert posts and posts[0][2]["X-Sonder-No-Capture"] == "1"


def test_non_si_gateway_never_gets_si_headers():
    from sonder_runtime.adapters.inference.openai_compat_gateway import OpenAICompatibleGateway
    gateway = OpenAICompatibleGateway(None)
    headers = gateway._headers(  # no SI extra_headers hook is installed
        __import__("sonder_runtime.adapters.inference.openai_compat_gateway", fromlist=["x"]).OpenAICompatibleConfig(
            base_url="https://ollama.com"),
        local_owner_context(correlation_id="c"),
    )
    assert not any(name.lower().startswith("x-sonder-") for name in headers)


def test_safe_task_id():
    assert safe_task_id("task-1.a:b") == "task-1.a:b"
    hashed = safe_task_id("bad id\r\nX: 1 \u00fc")
    assert hashed is not None and hashed.startswith("task-") and len(hashed) == 21
    assert hashed == safe_task_id("bad id\r\nX: 1 \u00fc")
    assert safe_task_id("x" * 129).startswith("task-")
    assert safe_task_id("") is None and safe_task_id(None) is None


def test_task_binding_reaches_the_bridge_context_and_the_wire():
    assert current_task_id() is None
    plain = legacy_chat_bridge.operation_context(5, None, cloud_allowed=False, remote_ollama_allowed=False)
    assert plain.task_id is None
    with bind_task_id("autopilot task 9"):
        ctx = legacy_chat_bridge.operation_context(5, None, cloud_allowed=False, remote_ollama_allowed=False)
        assert ctx.task_id == safe_task_id("autopilot task 9")
        fake = FakeInference()
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), ctx)
        assert fake.posts[0][2]["X-Sonder-Task-Id"] == ctx.task_id
    assert current_task_id() is None


def test_autopilot_task_model_call_runs_under_its_task_id(monkeypatch):
    import server

    seen = {}

    def fake_agent(prompt, **kwargs):
        ctx = legacy_chat_bridge.operation_context(5, None, cloud_allowed=False, remote_ollama_allowed=False)
        fake = FakeInference()
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), ctx)
        seen["headers"] = fake.posts[0][2]
        return "done"

    monkeypatch.setattr(server, "_agent_impl", fake_agent)
    monkeypatch.setattr(server, "_autopilot_allowed_tools", lambda _run: frozenset({"file_read"}))
    monkeypatch.setattr(server, "_autopilot_tool_policy", lambda _run: None)
    run = {"id": "run-1", "owner_id": "owner-a", "tier": "code"}
    task = {"id": "task-abc.1", "kind": "inspect", "title": "t", "instruction": "i"}
    assert server._autopilot_work_model(run, task, "") == "done"
    assert seen["headers"]["X-Sonder-Task-Id"] == "task-abc.1"
    assert current_task_id() is None
