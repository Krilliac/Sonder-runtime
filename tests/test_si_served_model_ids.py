"""Sonder Inference serves the exact id it started with: no Ollama ``:latest`` on its wire."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
import server

from sonder_runtime.adapters.inference import (
    ollama_endpoint,
    sonder_inference_gateway as gateway_module,
)
from sonder_runtime.adapters.inference.ollama_conformance import OllamaConformanceProbe
from sonder_runtime.adapters.inference.ollama_vision import OllamaVisionGateway
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_target import ModelTarget
from sonder_runtime.application.ports.vision_gateway import VisionRequest


@pytest.fixture(autouse=True)
def _si_defaults(monkeypatch):
    monkeypatch.setattr(gateway_module, "configured_stable_alias", lambda: "sonder:latest")
    monkeypatch.setattr(
        gateway_module, "config_from_env", lambda env=None: SimpleNamespace(model="si-default"),
    )


@pytest.fixture
def wire(monkeypatch):
    """server._post with the pool transport replaced by a body-capturing fake."""
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(server, "_require_ollama_endpoint", lambda **_kwargs: None)
    monkeypatch.setattr(server, "_is_cloud_model_name", lambda model: False)
    monkeypatch.setattr(server, "_residency_feedback", lambda: SimpleNamespace(
        note_selection=lambda model, context: None,
    ))
    monkeypatch.setattr(server, "dispatch_provider", lambda _provider, _path, _payload, send: send())

    def open_url(request, **_kwargs):
        sent.append((request.full_url, json.loads(request.data.decode("utf-8"))))
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

    monkeypatch.setattr(server, "OLLAMA_POOL", SimpleNamespace(
        enabled=False, open_url=open_url,
        request_primary=lambda send, *, origin=None, **_kwargs: send(origin),
    ))
    return sent


@pytest.mark.parametrize("requested, expected", [
    ("sonder:latest", "si-default"),
    ("SONDER", "si-default"),
    ("x:latest", "x"),
    ("Foo/Bar:LATEST", "Foo/Bar"),
    ("qwen3:14b", "qwen3:14b"),
])
def test_post_sends_the_served_id_for_inference_paths(wire, requested, expected):
    server._post("/v1/chat/completions", {"model": requested, "messages": []})
    server._post("/v1/completions", {"model": requested, "prompt": "p"})
    assert [body["model"] for _url, body in wire] == [expected, expected]


def test_post_leaves_other_paths_alone(wire):
    server._post("/v1/embeddings", {"model": "x:latest", "input": "p"})
    assert wire[0][1]["model"] == "x:latest"


def test_alias_falls_back_to_default_when_config_raises(wire, monkeypatch):
    def boom(env=None):
        raise ValueError("bad config")

    monkeypatch.setattr(gateway_module, "config_from_env", boom)
    server._post("/v1/chat/completions", {"model": "sonder:latest", "messages": []})
    server._post("/v1/chat/completions", {"model": "x:latest", "messages": []})
    assert [body["model"] for _url, body in wire] == [gateway_module.DEFAULT_MODEL, "x"]


def test_unreadable_alias_lookup_does_not_raise(monkeypatch):
    import sonder_runtime.adapters.model_lists as model_lists

    monkeypatch.undo()  # drop the autouse stubs: exercise the real lookup
    monkeypatch.setattr(model_lists, "load", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert gateway_module.configured_stable_alias() == "sonder:latest"


def test_identity_queries_use_the_served_id(monkeypatch):
    urls: list[str] = []
    monkeypatch.setattr(server, "_get", lambda path, **_kw: urls.append(path) or {})
    server._ollama_model_tag_metadata("x:latest")
    server._ollama_model_tag_metadata("sonder:latest")
    assert urls == ["/v1/sonder/identity?model=x", "/v1/sonder/identity?model=si-default"]


def test_context_metadata_matches_the_si_row_but_caches_under_the_runtime_name(monkeypatch):
    name = "zz-served-x:latest"
    models = {"data": [{"id": "zz-served-x", "sonder": {"profile": {"context_length": 4096}}}]}
    monkeypatch.setattr(server, "_is_cloud_model_name", lambda model: False)
    monkeypatch.setattr(server, "_get", lambda path, **_kw: models)
    server._MODEL_CONTEXT_CACHE.pop(name, None)
    try:
        context_length, _size = server._model_context_metadata(name)
        assert context_length == 4096
        assert name in server._MODEL_CONTEXT_CACHE
        assert "zz-served-x" not in server._MODEL_CONTEXT_CACHE
    finally:
        server._MODEL_CONTEXT_CACHE.pop(name, None)


def test_vision_payload_uses_the_served_id(monkeypatch):
    monkeypatch.setattr(ollama_endpoint, "normalize", lambda: "http://127.0.0.1:11434")
    monkeypatch.setattr(ollama_endpoint, "is_loopback", lambda value: True)
    seen = {}

    def transport(url, payload, timeout):
        seen.update(payload)
        return {"message": {"content": "ok"}}

    gateway = OllamaVisionGateway(
        target_resolver=lambda tier, strict: ModelTarget("llava:latest", False, "vision"),
        transport=transport,
    )
    gateway.analyze(
        VisionRequest("describe", b"pixels", "image/png"),
        local_owner_context(correlation_id="served-id"),
    )
    assert seen["model"] == "llava"


def test_conformance_identity_probe_uses_the_served_id(monkeypatch):
    queries: list[str] = []

    def request(self, path, payload, timeout=None):
        queries.append(path)
        return {}

    monkeypatch.setattr(OllamaConformanceProbe, "_request", request)
    with pytest.raises(ValueError):
        OllamaConformanceProbe("http://127.0.0.1:11437", "qwen:latest").read_identity()
    assert queries == ["/v1/sonder/identity?model=qwen"]


@pytest.mark.parametrize(
    ("runtime_model", "configured", "echoed"),
    [
        # The stable alias is sent as the configured SI model; SI echoes that id.
        ("sonder:latest", "D:/models/Big-27B.gguf", "D:/models/Big-27B.gguf"),
        # No SI model configured: the alias goes out as "default" and SI echoes
        # whichever model that resolved to.
        ("sonder:latest", "", "D:/models/Big-27B.gguf"),
        ("qwen:latest", "", "qwen"),
    ],
)
def test_conformance_chat_accepts_the_served_id_echo(monkeypatch, runtime_model, configured, echoed):
    sent: list[str] = []

    def request(self, path, payload, timeout=None):
        sent.append(payload["model"])
        return {"model": echoed, "choices": []}

    # SI's own config default is "default" when SONDER_INFERENCE_MODEL is unset.
    monkeypatch.setattr(
        gateway_module, "config_from_env",
        lambda env=None: SimpleNamespace(model=configured or gateway_module.DEFAULT_MODEL),
    )
    monkeypatch.setattr(OllamaConformanceProbe, "_request", request)
    monkeypatch.setattr(OllamaConformanceProbe, "_check_identity", lambda self: None)
    probe = OllamaConformanceProbe("http://127.0.0.1:11437", runtime_model)
    probe._deadline = float("inf")
    assert probe._chat(messages=[{"role": "user", "content": "hi"}])["model"] == echoed
    expected_sent = (configured or "default") if runtime_model == "sonder:latest" else "qwen"
    assert sent == [expected_sent]


def test_conformance_chat_rejects_a_different_model_echo(monkeypatch):
    monkeypatch.setattr(
        OllamaConformanceProbe, "_request",
        lambda self, path, payload, timeout=None: {"model": "other-model", "choices": []},
    )
    monkeypatch.setattr(OllamaConformanceProbe, "_check_identity", lambda self: None)
    probe = OllamaConformanceProbe("http://127.0.0.1:11437", "qwen:latest")
    probe._deadline = float("inf")
    with pytest.raises(ValueError, match="model mismatch"):
        probe._chat(messages=[{"role": "user", "content": "hi"}])
