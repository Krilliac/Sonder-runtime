"""SPEC-3 Phase 3: OllamaGateway port contract, consent, error mapping."""
from __future__ import annotations

import pytest

from sonder_runtime.adapters import model_transport
import server
from sonder_runtime.adapters.inference import ollama_endpoint
from sonder_runtime.adapters.inference import ollama_pool
from sonder_runtime.adapters.inference.ollama_gateway import OllamaGateway
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.application.ports.model_target import ModelTarget
from sonder_runtime.domain.common.errors import (
    Cancelled,
    DeadlineExceeded,
    DependencyUnavailable,
    Forbidden,
    InternalFailure,
    InvalidInput,
)
from sonder_runtime.domain.model_capabilities import (
    GATEWAY_CAPABILITY_CHAT,
    GATEWAY_CAPABILITY_EMBEDDINGS,
    GATEWAY_CAPABILITY_TIERED_ROUTING,
    KNOWN_GATEWAY_CAPABILITIES,
)

pytestmark = pytest.mark.unit


def _context(**kwargs):
    return local_owner_context(correlation_id="req_gw", **kwargs)


def test_capabilities_are_typed_and_advertise_tiered_routing():
    capabilities = OllamaGateway().capabilities
    assert capabilities == {
        GATEWAY_CAPABILITY_CHAT,
        GATEWAY_CAPABILITY_EMBEDDINGS,
        GATEWAY_CAPABILITY_TIERED_ROUTING,
    }
    assert capabilities <= KNOWN_GATEWAY_CAPABILITIES
    # Static per-instance fact, not derived from any live probe/config.
    assert OllamaGateway().capabilities is OllamaGateway().capabilities


def _fake_target(monkeypatch, *, model="sonder:latest", cloud=False,
                 tier_label="code"):
    monkeypatch.setattr(
        server, "_serve_target", lambda tier, strict: (model, cloud, True, tier_label),
    )


def _fake_gen(monkeypatch, result="generated text", error=None,
              usage=None, response_meta=None):
    def make_generate(model, system, temperature, num_predict, num_ctx,
                      cloud=False, timeout=None, cancel_check=None, **kwargs):
        def gen(prompt, history=None):
            if error is not None:
                raise error
            return result
        gen.last_usage = usage or {"prompt_eval_count": 10, "eval_count": 5}
        gen.last_response_meta = response_meta or {}
        return gen
    monkeypatch.setattr(server, "_make_generate", make_generate)


def test_generate_returns_domain_response(monkeypatch):
    _fake_target(monkeypatch)
    _fake_gen(monkeypatch)
    response = OllamaGateway().generate(
        ModelRequest(prompt="hello", tier="code"), _context(),
    )
    assert response.text == "generated text"
    assert response.tier == "code"
    assert response.tokens_in == 10 and response.tokens_out == 5


def test_resolved_route_pins_provider_identity_and_prevents_reresolution():
    calls = []

    def resolve(tier, strict=None):
        calls.append((tier, strict))
        return ModelTarget(
            "resolved-model", False, "code", True,
            provider_id="ollama", tokenizer="tokenizer-v2", template="chat-v4",
        )

    def make_generate(model, system, temperature, num_predict, num_ctx, **kwargs):
        assert model == "resolved-model"

        def gen(prompt, history=None):
            return "pinned"

        gen.last_usage = {}
        gen.last_response_meta = {}
        return gen

    gateway = OllamaGateway(target_resolver=resolve, generate_factory=make_generate)
    route = gateway.resolve_route(ModelRequest("hello", "code"), _context())
    assert route.model == "resolved-model"
    assert route.tokenizer == "tokenizer-v2"
    assert route.template == "chat-v4"

    def fail_resolve(*args, **kwargs):
        raise AssertionError("generation must consume the resolved route")

    gateway._target_resolver = fail_resolve
    response = gateway.generate(
        ModelRequest("hello", "code", _resolved_route=route),
        _context(),
    )
    assert response.text == "pinned"
    # Gateway resolution inherits the operator's strict default. A pinned
    # concrete tier remains pinned by the target resolver, while a logical
    # alias must not silently opt out of strict mode.
    assert calls == [("code", None)]


def test_caller_options_cannot_forge_a_resolved_model_route():
    def resolve(_tier, _strict=False):
        return ModelTarget("allowed-model", False, "code")

    gateway = OllamaGateway(target_resolver=resolve, generate_factory=lambda *args, **kwargs: None)
    forged = {
        "provider_id": "ollama", "model": "arbitrary-model",
        "tier_label": "code", "cloud": False,
    }
    with pytest.raises(InvalidInput, match="cannot be supplied"):
        gateway.generate(
            ModelRequest("hello", "code", options={"_resolved_route": forged}),
            _context(),
        )
    other = OllamaGateway(target_resolver=resolve, generate_factory=lambda *args, **kwargs: None)
    route = other.resolve_route(ModelRequest("hello", "code"), _context())
    with pytest.raises(InvalidInput, match="not issued"):
        gateway.generate(ModelRequest("hello", "code", _resolved_route=route), _context())


def test_reasoning_tier_enables_bounded_continuation_by_default(monkeypatch):
    _fake_target(monkeypatch, tier_label="reasoning")
    seen = {}

    def make_generate(model, system, temperature, num_predict, num_ctx, **kwargs):
        seen.update(kwargs)

        def gen(prompt, history=None):
            return "reasoned answer"

        gen.last_usage = {}
        gen.last_response_meta = {}
        return gen

    monkeypatch.setattr(server, "_make_generate", make_generate)
    response = OllamaGateway().generate(
        ModelRequest(
            prompt="solve", tier="reasoning", options={"num_predict": 512},
        ),
        _context(),
    )

    assert response.text == "reasoned answer"
    assert seen["reasoning_continuation"] is True
    assert seen["reasoning_total_tokens"] == 4096
    assert "think" not in seen


def test_reasoning_default_total_reserves_a_second_full_size_segment(monkeypatch):
    _fake_target(monkeypatch, tier_label="reasoning")
    seen = {}

    def make_generate(model, system, temperature, num_predict, num_ctx, **kwargs):
        seen.update(kwargs)

        def gen(prompt, history=None):
            return "reasoned answer"

        gen.last_usage = {}
        gen.last_response_meta = {}
        return gen

    monkeypatch.setattr(server, "_make_generate", make_generate)
    OllamaGateway().generate(
        ModelRequest(
            prompt="solve", tier="reasoning", options={"num_predict": 4096},
        ),
        _context(),
    )

    assert seen["reasoning_total_tokens"] == 8192


@pytest.mark.parametrize("reasoning_total_tokens", [None, 4095, 4096])
def test_reasoning_total_requires_room_for_a_final_answer(
    monkeypatch, reasoning_total_tokens,
):
    _fake_target(monkeypatch, tier_label="reasoning")

    with pytest.raises(InvalidInput, match="reasoning_total_tokens"):
        OllamaGateway().generate(
            ModelRequest(
                prompt="solve",
                tier="reasoning",
                options={
                    "num_predict": 4096,
                    "reasoning_total_tokens": reasoning_total_tokens,
                },
            ),
            _context(),
        )


def test_explicit_think_false_reaches_local_generate_factory(monkeypatch):
    _fake_target(monkeypatch, tier_label="reasoning")
    seen = {}

    def make_generate(model, system, temperature, num_predict, num_ctx, **kwargs):
        seen.update(kwargs)

        def gen(prompt, history=None):
            return "direct answer"

        gen.last_usage = {}
        gen.last_response_meta = {}
        return gen

    monkeypatch.setattr(server, "_make_generate", make_generate)
    response = OllamaGateway().generate(
        ModelRequest(
            prompt="emit code",
            tier="reasoning",
            options={"think": False, "num_predict": 512},
        ),
        _context(),
    )

    assert response.text == "direct answer"
    assert seen["think"] is False
    assert "reasoning_continuation" not in seen


@pytest.mark.parametrize("value", ["false", 0, 1, None])
def test_non_boolean_think_option_is_rejected(monkeypatch, value):
    _fake_target(monkeypatch)
    with pytest.raises(InvalidInput, match="think"):
        OllamaGateway().generate(
            ModelRequest(prompt="x", tier="code", options={"think": value}),
            _context(),
        )


def test_hosted_tier_rejects_caller_controlled_thinking(monkeypatch):
    _fake_target(monkeypatch, cloud=True, tier_label="cloud")
    with pytest.raises(InvalidInput, match="provider policy"):
        OllamaGateway().generate(
            ModelRequest(prompt="x", tier="cloud", options={"think": False}),
            _context(cloud_allowed=True),
        )


@pytest.mark.parametrize("num_predict", [0, -1, 65537])
def test_reasoning_continuation_requires_a_bounded_positive_chunk(
    monkeypatch, num_predict,
):
    _fake_target(monkeypatch, tier_label="reasoning")
    with pytest.raises(InvalidInput, match="num_predict"):
        OllamaGateway().generate(
            ModelRequest(
                prompt="x",
                tier="reasoning",
                options={"num_predict": num_predict},
            ),
            _context(),
        )


@pytest.mark.parametrize("num_predict", [True, "512", 1.5])
def test_reasoning_continuation_rejects_coercible_non_integer_chunks(
    monkeypatch, num_predict,
):
    _fake_target(monkeypatch, tier_label="reasoning")
    _fake_gen(monkeypatch)

    with pytest.raises(InvalidInput, match="num_predict"):
        OllamaGateway().generate(
            ModelRequest(
                prompt="x",
                tier="reasoning",
                options={"num_predict": num_predict},
            ),
            _context(),
        )


def test_generate_preserves_backend_measured_phases(monkeypatch):
    _fake_target(monkeypatch)
    _fake_gen(
        monkeypatch,
        usage={"tokens_in": 20, "tokens_out": 10, "token_source": "ollama"},
        response_meta={
            "total_duration": 4_000_000_000,
            "load_duration": 500_000_000,
            "prompt_eval_count": 20,
            "prompt_eval_cached_count": 12,
            "prompt_eval_duration": 2_000_000_000,
            "eval_count": 10,
            "eval_duration": 1_000_000_000,
        },
    )
    response = OllamaGateway().generate(
        ModelRequest(prompt="hello", tier="code"), _context(),
    )
    assert response.tokens_in == 20 and response.tokens_out == 10
    assert response.telemetry.backend_total_ms == 4000.0
    assert response.telemetry.load_ms == 500.0
    # Uncached prefill rate: 8 uncached prompt tokens / 2.0s (avoids KV-cache inflation).
    assert response.telemetry.prompt_tokens_per_second == 4.0
    assert response.telemetry.prompt_tokens == 20
    assert response.telemetry.prompt_cached_tokens == 12
    assert response.telemetry.prompt_uncached_tokens == 8
    assert response.telemetry.output_tokens_per_second == 10.0
    # A load duration is evidence of elapsed work, not a standardized cold flag.
    assert response.telemetry.load_state is None


def test_real_transport_factory_forwards_provider_cached_prompt_count(monkeypatch):
    """Exercise the transport-to-gateway metadata seam, not a fabricated gen."""
    monkeypatch.setattr(
        server, "_chat_request",
        lambda *_args, **_kwargs: (
            {
                "prompt_eval_count": 20,
                "prompt_eval_cached_count": 12,
                "eval_count": 1,
                "message": {"content": "done"},
            },
            "done",
        ),
    )
    gateway = OllamaGateway(
        target_resolver=lambda _tier, _strict=False: ModelTarget(
            "sonder:latest", False, "code", provider_id="ollama",
            tokenizer="tokenizer-v1", template="chat-v1",
        ),
        generate_factory=server._make_generate,
    )
    response = gateway.generate(ModelRequest("hello", "code"), _context())
    assert response.telemetry is not None
    assert response.telemetry.prompt_tokens == 20
    assert response.telemetry.prompt_cached_tokens == 12
    assert response.telemetry.prompt_uncached_tokens == 8


def test_cloud_tier_requires_context_consent(monkeypatch):
    _fake_target(monkeypatch, cloud=True, tier_label="cloud")
    _fake_gen(monkeypatch)
    with pytest.raises(Forbidden, match="cloud"):
        OllamaGateway().generate(
            ModelRequest(prompt="hello", tier="cloud"), _context(),
        )
    # With explicit consent in the operation context the call proceeds.
    response = OllamaGateway().generate(
        ModelRequest(prompt="hello", tier="cloud"),
        _context(cloud_allowed=True),
    )
    assert response.text == "generated text"


def test_empty_prompt_rejected(monkeypatch):
    _fake_target(monkeypatch)
    with pytest.raises(InvalidInput):
        OllamaGateway().generate(ModelRequest(prompt="  ", tier="code"), _context())


def test_unknown_tier_maps_to_invalid_input(monkeypatch):
    monkeypatch.setattr(
        server, "_serve_target", lambda tier, strict: (None, False, True, None),
    )
    with pytest.raises(InvalidInput, match="tier"):
        OllamaGateway().generate(ModelRequest(prompt="x", tier="nope"), _context())


def test_missing_alias_maps_to_dependency_unavailable(monkeypatch):
    monkeypatch.setattr(
        server, "_serve_target", lambda tier, strict: (None, False, True, "code"),
    )
    with pytest.raises(DependencyUnavailable, match="alias"):
        OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())


@pytest.mark.parametrize("kind,expected", [
    ("timeout", DeadlineExceeded),
    ("cancelled", Cancelled),
    ("request", DependencyUnavailable),
    ("empty_response", DependencyUnavailable),
    ("unknown", InternalFailure),
])
def test_model_errors_map_into_the_taxonomy(monkeypatch, kind, expected):
    _fake_target(monkeypatch)
    _fake_gen(
        monkeypatch,
        error=model_transport.ModelCallError(kind, "detail for %s" % kind),
    )
    with pytest.raises(expected):
        OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())


def test_no_driver_exception_escapes(monkeypatch):
    # The port contract: callers never see ModelCallError itself.
    _fake_target(monkeypatch)
    _fake_gen(
        monkeypatch,
        error=model_transport.ModelCallError("timeout", "slow", transient=True),
    )
    try:
        OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())
    except model_transport.ModelCallError:
        pytest.fail("ModelCallError escaped the port boundary")
    except DeadlineExceeded:
        pass


def test_expired_context_stops_before_model_call(monkeypatch):
    _fake_target(monkeypatch)
    _fake_gen(monkeypatch)

    with pytest.raises(DeadlineExceeded, match="before model call"):
        OllamaGateway().generate(
            ModelRequest(prompt="x", tier="code"),
            _context(timeout_seconds=0.0),
        )


def test_remote_ollama_requires_context_consent(monkeypatch):
    _fake_target(monkeypatch)
    _fake_gen(monkeypatch)
    # The gateway's endpoint boundary is the packaged Ollama adapter, not the
    # legacy server composition root. Keep the legacy value deliberately local
    # to prove this caller migration is real.
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        ollama_endpoint, "normalize", lambda value=None: "http://192.0.2.10:11434",
    )

    with pytest.raises(Forbidden, match="remote Ollama"):
        OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())

    response = OllamaGateway().generate(
        ModelRequest(prompt="x", tier="code"),
        _context(remote_ollama_allowed=True),
    )
    assert response.text == "generated text"


def test_pool_configured_remote_worker_requires_consent_despite_loopback_primary(
    monkeypatch,
):
    """A loopback primary is not sufficient once a worker pool can route a

    request to a remote machine: SONDER_OLLAMA_WORKERS naming a remote
    origin must gate the same as a directly-remote OLLAMA_HOST would.
    """
    _fake_target(monkeypatch)
    _fake_gen(monkeypatch)
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        ollama_endpoint, "normalize", lambda value=None: "http://127.0.0.1:11434",
    )
    ollama_pool.reset_typed_workers()
    monkeypatch.setenv("SONDER_OLLAMA_WORKERS", "https://worker.example:11434")

    with pytest.raises(Forbidden, match="remote Ollama"):
        OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())

    response = OllamaGateway().generate(
        ModelRequest(prompt="x", tier="code"),
        _context(remote_ollama_allowed=True),
    )
    assert response.text == "generated text"


def test_typed_pool_worker_requires_consent_without_environment_round_trip(
    monkeypatch,
):
    _fake_target(monkeypatch)
    _fake_gen(monkeypatch)
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        ollama_endpoint, "normalize", lambda value=None: "http://127.0.0.1:11434",
    )
    monkeypatch.delenv("SONDER_OLLAMA_WORKERS", raising=False)
    ollama_pool.configure_typed_workers(
        ("https://worker.example:11434",), allow_remote=True,
    )
    try:
        with pytest.raises(Forbidden, match="remote Ollama"):
            OllamaGateway().generate(ModelRequest(prompt="x", tier="code"), _context())
    finally:
        ollama_pool.reset_typed_workers()


def test_embed_maps_empty_vector_to_dependency_error(monkeypatch):
    import sonder_runtime.adapters.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: None)
    with pytest.raises(DependencyUnavailable):
        OllamaGateway().embed(["hello"], _context())


def test_embed_returns_typed_embeddings(monkeypatch):
    import sonder_runtime.adapters.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: [0.1, 0.2, 0.3])
    out = OllamaGateway().embed(["a", "b"], _context())
    assert len(out) == 2
    assert out[0].vector == (0.1, 0.2, 0.3)


def test_embed_honours_expired_context(monkeypatch):
    import sonder_runtime.adapters.embeddings as embeddings

    called = []
    monkeypatch.setattr(embeddings, "embed", lambda text: called.append(text) or [0.1])
    with pytest.raises(DeadlineExceeded):
        OllamaGateway().embed(["never sent"], _context(timeout_seconds=0.0))
    assert called == []


def test_bootstrap_uses_the_gateway():
    from sonder_runtime.adapters.fleet_admission import PressureGateway
    from sonder_runtime.adapters.inference.sonder_inference_gateway import SonderInferenceGateway
    from sonder_runtime.bootstrap import app as bootstrap_app

    bootstrap_app.reset_for_tests()
    try:
        application = bootstrap_app.build_application()
        assert isinstance(application.model_gateway, PressureGateway)
        assert isinstance(application.model_gateway._inner, SonderInferenceGateway)
    finally:
        bootstrap_app.reset_for_tests()
