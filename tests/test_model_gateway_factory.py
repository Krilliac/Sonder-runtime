"""Ownership and behavior tests for packaged model-gateway selection."""

from __future__ import annotations

import pytest

from sonder_runtime.adapters.fleet_admission import PressureGateway
from sonder_runtime.adapters.model_gateway_factory import build_model_gateway
from sonder_runtime.adapters.inference.openai_compat_gateway import OpenAICompatibleGateway
from sonder_runtime.adapters.provider_dispatch.gateway import ProviderDispatchGateway
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.bootstrap.provider_bindings import ProviderBindings
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest, ModelResponse
from sonder_runtime.domain.common.errors import InvalidInput


def test_factory_defaults_to_ollama(monkeypatch):
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        SonderInferenceGateway,
    )

    monkeypatch.delenv("SONDER_MODEL_BACKEND", raising=False)
    assert isinstance(build_model_gateway(), SonderInferenceGateway)


def test_factory_normalizes_openai_compatible_aliases(monkeypatch):
    for backend in ("openai", " OPENAI-Compatible ", "llamacpp", "vllm"):
        monkeypatch.setenv("SONDER_MODEL_BACKEND", backend)
        assert isinstance(build_model_gateway(), OpenAICompatibleGateway)


def test_factory_accepts_explicit_ollama_backend():
    with pytest.raises(InvalidInput, match="retired"):
        build_model_gateway(backend="  Ollama ")


def test_factory_rejects_unknown_backend_instead_of_defaulting_to_ollama():
    # A typo in SONDER_MODEL_BACKEND must not silently route requests to a
    # different transport than the operator configured.
    with pytest.raises(InvalidInput):
        build_model_gateway(backend="openia")


def test_factory_rejects_unknown_backend_from_env(monkeypatch):
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "vllmm")
    with pytest.raises(InvalidInput):
        build_model_gateway()


def test_bootstrap_private_selector_preserves_identity_compatibility():
    assert bootstrap_app._build_model_gateway is build_model_gateway


def test_application_graph_uses_packaged_selector(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(tmp_path / "policy.json"))
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "openai")
    bootstrap_app.reset_for_tests()
    try:
        gateway = bootstrap_app.build_application().model_gateway
        assert isinstance(gateway, PressureGateway)
        assert isinstance(gateway._inner, OpenAICompatibleGateway)
        assert gateway.pressure_counts() == {"total": 0, "admitted": 0, "shed": 0}
    finally:
        bootstrap_app.reset_for_tests()

class MarkerGateway:
    def __init__(self, name="marker"):
        self.name = name
        self.generated = []

    def generate(self, request, context):
        self.generated.append((request, context))
        return ModelResponse(text=self.name, model=self.name, tier=request.tier)


def test_uniform_binding_returns_direct_gateway_and_builds_only_one_provider():
    calls = []
    si = MarkerGateway()
    gateway = build_model_gateway(
        ProviderBindings.uniform("sonder_inference"),
        {
            "sonder_inference": lambda: calls.append("sonder_inference") or si,
            "openai_compatible": lambda: calls.append("openai_compatible")
            or MarkerGateway(),
        },
    )
    assert gateway is si
    assert calls == ["sonder_inference"]


def test_mixed_binding_builds_dispatcher_and_only_referenced_providers():
    bindings = ProviderBindings(
        default_generation_provider="sonder_inference",
        tier_providers={
            "fast": "openai_compatible",
            "general": "openai_compatible",
            "code": "sonder_inference",
            "reasoning": "sonder_inference",
            "vision": "sonder_inference",
        },
        embedding_provider="sonder_inference",
    )
    calls = []
    gateway = build_model_gateway(
        bindings,
        {
            "sonder_inference": lambda: calls.append("sonder_inference") or MarkerGateway(),
            "openai_compatible": lambda: calls.append("openai_compatible")
            or MarkerGateway(),
            "unused": lambda: calls.append("unused") or MarkerGateway(),
        },
    )
    assert isinstance(gateway, ProviderDispatchGateway)
    assert set(calls) == {"sonder_inference", "openai_compatible"}


def test_mixed_binding_constructs_and_routes_an_unreferenced_default_provider():
    bindings = ProviderBindings(
        default_generation_provider="sonder_inference",
        tier_providers={
            "fast": "openai_compatible",
            "general": "openai_compatible",
            "code": "openai_compatible",
            "reasoning": "openai_compatible",
            "vision": "openai_compatible",
        },
        embedding_provider="openai_compatible",
    )
    si = MarkerGateway("sonder_inference")
    prism = MarkerGateway("prism")
    gateway = build_model_gateway(
        bindings,
        {
            "sonder_inference": lambda: si,
            "openai_compatible": lambda: prism,
        },
    )
    request = ModelRequest(prompt="hello", tier="sonder")
    context = local_owner_context(correlation_id="default-provider-test")

    response = gateway.generate(request, context)

    assert response.model == "sonder_inference"
    assert si.generated == [(request, context)]
    assert prism.generated == []


def test_application_graph_composes_mixed_provider_bindings(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(tmp_path / "policy.json"))
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    monkeypatch.setenv("SONDER_FAST_PROVIDER", "llamacpp")
    bootstrap_app.reset_for_tests()
    try:
        application = bootstrap_app.build_application()
        assert isinstance(application.model_gateway, PressureGateway)
        assert isinstance(application.model_gateway._inner, ProviderDispatchGateway)
        assert application.provider_bindings.tier_providers["fast"] == "openai_compatible"
        assert application.provider_bindings.tier_providers["code"] == "sonder_inference"
    finally:
        bootstrap_app.reset_for_tests()


def test_factory_selects_sonder_inference_for_every_alias(monkeypatch):
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        SonderInferenceGateway,
    )

    for backend in ("sonder-inference", "sonder_inference", "sonder-infer", " Inference "):
        monkeypatch.setenv("SONDER_MODEL_BACKEND", backend)
        assert isinstance(build_model_gateway(), SonderInferenceGateway)
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder")
    with pytest.raises(InvalidInput, match="sonder-inference"):
        build_model_gateway()


def test_inference_chat_tiers_with_ollama_embeddings_compose_a_dispatcher(monkeypatch):
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    monkeypatch.setenv("SONDER_EMBEDDING_PROVIDER", "ollama")
    with pytest.raises(InvalidInput, match="retired"):
        build_model_gateway()


def test_factory_rejects_an_invalid_fallback(monkeypatch):
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    monkeypatch.setenv("SONDER_INFERENCE_FALLBACK", "openai")
    with pytest.raises(InvalidInput, match="SONDER_INFERENCE_FALLBACK"):
        build_model_gateway()
