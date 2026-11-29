"""Wire-level proof that the legacy pool POST and vision POST send X-Sonder-No-Capture."""
from __future__ import annotations

import contextlib
import io
import itertools
import json
from types import SimpleNamespace

import pytest
import server

from sonder_runtime.adapters.inference import (
    gpu_admission,
    ollama_endpoint,
    ollama_vision,
)
from sonder_runtime.adapters.inference.openai_compat_gateway import (
    OpenAICompatibleConfig,
    OpenAICompatibleGateway,
)
from sonder_runtime.adapters.inference.si_text_capture import ENV_ALLOW_TEXT_CAPTURE
from sonder_runtime.application.context import (
    bind_task_id,
    local_owner_context,
    safe_task_id,
)


@pytest.fixture
def pool_wire(monkeypatch):
    """server._post with the pool's open_url replaced by a header-capturing fake."""
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(server, "_require_ollama_endpoint", lambda **_kwargs: None)
    monkeypatch.setattr(server, "_is_cloud_model_name", lambda model: False)
    monkeypatch.setattr(server, "_residency_feedback", lambda: SimpleNamespace(
        note_selection=lambda model, context: None,
    ))
    monkeypatch.setattr(server, "dispatch_provider", lambda _provider, _path, _payload, send: send())

    def open_url(request, **_kwargs):
        seen.append({name.lower(): value for name, value in request.header_items()})
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr(server, "OLLAMA_POOL", SimpleNamespace(
        enabled=False, open_url=open_url,
        request_primary=lambda send, *, origin=None, **_kwargs: send(origin),
    ))
    return seen


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions"])
def test_pool_post_sends_no_capture(pool_wire, monkeypatch, path):
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    payload = {"model": "m", "messages": [{"role": "user", "content": "private"}], "prompt": "private"}
    server._post(path, payload)
    assert pool_wire[0]["x-sonder-no-capture"] == "1"
    assert pool_wire[0]["content-type"] == "application/json"


def test_pool_post_honours_operator_opt_in(pool_wire, monkeypatch):
    monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    server._post("/v1/chat/completions", {"model": "m", "messages": []})
    assert "x-sonder-no-capture" not in pool_wire[0]


def test_pool_post_carries_the_bound_task_id(pool_wire, monkeypatch):
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    server._post("/v1/chat/completions", {"model": "m", "messages": []})
    assert "x-sonder-task-id" not in pool_wire[0]
    with bind_task_id("task-42"):
        server._post("/v1/chat/completions", {"model": "m", "messages": []})
    assert pool_wire[1]["x-sonder-task-id"] == safe_task_id("task-42")


class _Admission:
    @contextlib.contextmanager
    def admit(self, path, payload, *, origin, **_kwargs):
        yield gpu_admission.passthrough_ticket(payload)


def test_vision_post_sends_no_capture(monkeypatch):
    monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    seen: dict[str, str] = {}

    def open_url(request, timeout=None, **_kwargs):
        seen.update({name.lower(): value for name, value in request.header_items()})
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"))

    monkeypatch.setattr(ollama_vision.gpu_admission, "process_service", lambda: _Admission())
    monkeypatch.setattr(ollama_endpoint, "open_url", open_url)
    ollama_vision.OllamaVisionGateway._post("http://127.0.0.1:11437/v1/chat/completions", {"model": "m"}, 5.0)
    assert seen["x-sonder-no-capture"] == "1"
    assert seen["x-sonder-local-only"] == "1"


def test_non_si_gateway_without_hook_sends_no_sonder_headers_and_deadline_follows_admission():
    """No hook means no X-Sonder-* header; a hook is re-run after admission."""
    sent: list[dict[str, str]] = []

    def transport(url, payload, headers, timeout):
        sent.append(dict(headers))
        return {"choices": [{"message": {"content": "ok"}}]}

    config = OpenAICompatibleConfig(base_url="http://127.0.0.1:9")
    context = local_owner_context(correlation_id="c")
    plain = OpenAICompatibleGateway(config, transport=transport, spend_ledger=None)
    plain._post("/v1/chat/completions", {"model": "m", "messages": []}, config, 5.0, context=context)
    assert not any(name.lower().startswith("x-sonder-") for name in sent[0])

    counter = itertools.count(1)
    hooked = OpenAICompatibleGateway(
        config, transport=transport, spend_ledger=None,
        extra_headers=lambda _context: {"X-Sonder-Deadline-Ms": str(next(counter))},
    )
    hooked._post("/v1/chat/completions", {"model": "m", "messages": []}, config, 5.0, context=context)
    assert sent[1]["X-Sonder-Deadline-Ms"] == "2"


def test_pool_post_sends_deadline_header(pool_wire):
    server._post("/v1/chat/completions", {"model": "m", "messages": []}, 30)
    assert 1 <= int(pool_wire[0]["x-sonder-deadline-ms"]) <= 30000


@pytest.mark.parametrize("opt_in", [False, True])
def test_vision_openai_compatible_no_capture(monkeypatch, opt_in):
    if opt_in:
        monkeypatch.setenv(ENV_ALLOW_TEXT_CAPTURE, "1")
    else:
        monkeypatch.delenv(ENV_ALLOW_TEXT_CAPTURE, raising=False)
    monkeypatch.setenv("SONDER_VISION_BASE_URL", "http://127.0.0.1:11437")
    seen: dict[str, str] = {}

    class _Opener:
        def open(self, request, timeout=None):
            seen.update({name.lower(): value for name, value in request.header_items()})
            return io.BytesIO(b'{"choices":[{"message":{"content":"seen"}}]}')

    monkeypatch.setattr(server.urllib.request, "build_opener", lambda *_a, **_k: _Opener())
    out = server._vision_openai_compatible(model="m", question="q", encoded="AAAA", mime="image/png", timeout=10)
    assert out == "seen"
    assert ("x-sonder-no-capture" in seen) is (not opt_in)
