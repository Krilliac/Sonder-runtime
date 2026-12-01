"""Per-turn image generation availability fact in the turn tool-manifest block.

Verifies that served chat turns (plain, structured, and tool-enabled) include a
fast, non-blocking, secret-free per-turn fact reporting whether image
generation is configured or not configured based on the image-generation
adapter's backend discovery.
"""
from __future__ import annotations

import urllib.request

import pytest

import permission_modes
import server
from sonder_runtime.adapters import chat_tool_manifest, image_generation
from sonder_runtime.application.chat import tool_loop
from sonder_runtime.application.chat import tool_manifest as tm
from sonder_runtime.application.image_generation import ImageBackend
from sonder_runtime.application.routing import tier_escalation as te


@pytest.fixture(autouse=True)
def _clean_image_env(monkeypatch):
    monkeypatch.delenv("SONDER_IMAGE_API_URL", raising=False)
    monkeypatch.delenv("SONDER_IMAGE_MODEL", raising=False)
    monkeypatch.delenv("SONDER_IMAGE_API_KEY", raising=False)


# --- pure TurnToolManifest rendering ------------------------------------------


def test_manifest_renders_image_generation_configured_line():
    manifest = tm.TurnToolManifest(image_generation_configured=True)
    rendered = manifest.render()

    assert tm.IMAGE_GENERATION_CONFIGURED_LINE in rendered
    assert "image generation: configured" in rendered.lower()
    assert "not configured" not in rendered.lower()
    assert "\n\n" not in rendered


def test_manifest_renders_image_generation_not_configured_line():
    manifest = tm.TurnToolManifest(image_generation_configured=False)
    rendered = manifest.render()

    assert tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE in rendered
    assert "image generation: not configured" in rendered.lower()
    assert "\n\n" not in rendered


def test_manifest_rejects_non_bool_image_generation_configured():
    with pytest.raises(TypeError, match="image_generation_configured must be a bool or None"):
        tm.TurnToolManifest(image_generation_configured="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="image_generation_configured must be a bool or None"):
        tm.TurnToolManifest(image_generation_configured=1)  # type: ignore[arg-type]


# --- adapter discovery & non-blocking/fail-closed guarantees ------------------


def test_adapter_reports_not_configured_when_env_unset_without_network(monkeypatch):
    def _fail_network(*_args, **_kwargs):
        raise AssertionError("live network call must not occur during per-turn image discovery")

    monkeypatch.setattr(urllib.request, "urlopen", _fail_network)
    monkeypatch.setattr(urllib.request, "build_opener", _fail_network)
    monkeypatch.setattr(image_generation.ollama_endpoint, "open_url", _fail_network)

    assert image_generation.is_image_generation_configured() is False
    manifest = chat_tool_manifest.for_chat_turn()
    assert manifest.image_generation_configured is False
    assert tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE in manifest.render()


def test_adapter_reports_configured_for_valid_openai_api_and_leaks_nothing(monkeypatch):
    fake_url = "https://private-images.internal.example:8443/v1"
    fake_model = "internal-flux-private-weights"
    fake_auth = "synthetic-img-auth-marker-4242"

    monkeypatch.setenv("SONDER_IMAGE_API_URL", fake_url)
    monkeypatch.setenv("SONDER_IMAGE_MODEL", fake_model)
    monkeypatch.setenv("SONDER_IMAGE_API_KEY", fake_auth)

    def _fail_network(*_args, **_kwargs):
        raise AssertionError("live network call must not occur during per-turn image discovery")

    monkeypatch.setattr(urllib.request, "urlopen", _fail_network)
    monkeypatch.setattr(urllib.request, "build_opener", _fail_network)
    monkeypatch.setattr(image_generation.ollama_endpoint, "open_url", _fail_network)

    assert image_generation.is_image_generation_configured() is True
    rendered = chat_tool_manifest.chat_system("BASE SYSTEM", "hello", file_guidance=False)

    assert tm.IMAGE_GENERATION_CONFIGURED_LINE in rendered
    assert "image generation: configured" in rendered.lower()
    assert "not configured" not in rendered.lower()
    # Must never leak URL, hostname, port, model name, or credentials/tokens.
    assert fake_url not in rendered
    assert "private-images.internal.example" not in rendered
    assert "8443" not in rendered
    assert fake_model not in rendered
    assert fake_auth not in rendered


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://remote-host.example/v1",
        "https://user:pass@images.example/v1",
        "ftp://images.example/v1",
        "not-a-url",
    ],
)
def test_invalid_image_api_url_fails_closed_to_not_configured(monkeypatch, bad_url):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", bad_url)

    assert image_generation.is_image_generation_configured() is False
    rendered = chat_tool_manifest.chat_system("BASE", "hello", file_guidance=False)
    assert tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE in rendered
    assert bad_url not in rendered


def test_retired_ollama_only_model_env_reports_not_configured(monkeypatch):
    # Setting SONDER_IMAGE_MODEL alone resolves to the retired ollama backend,
    # which raises at call time; per-turn facts must not claim it is configured.
    monkeypatch.setenv("SONDER_IMAGE_MODEL", "x/z-image-turbo")

    assert image_generation.is_image_generation_configured() is False
    rendered = chat_tool_manifest.chat_system("BASE", "hello", file_guidance=False)
    assert tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE in rendered
    assert "z-image-turbo" not in rendered


def test_adapter_discovery_uses_discover_image_backend_and_fails_closed_on_error(monkeypatch):
    monkeypatch.setattr(
        image_generation,
        "discover_image_backend",
        lambda: ImageBackend(
            kind="openai_api",
            model="custom-img-model",
            endpoint="https://custom-endpoint.example/v1/images/generations",
            api_key="synthetic-key-marker-9999",
        ),
    )
    rendered = chat_tool_manifest.chat_system("BASE", "hello", file_guidance=False)
    assert tm.IMAGE_GENERATION_CONFIGURED_LINE in rendered
    assert "custom-endpoint.example" not in rendered
    assert "custom-img-model" not in rendered
    assert "synthetic-key-marker-9999" not in rendered

    def _boom():
        raise RuntimeError("discovery failed")

    monkeypatch.setattr(image_generation, "discover_image_backend", _boom)
    assert image_generation.is_image_generation_configured() is False
    rendered_err = chat_tool_manifest.chat_system("BASE", "hello", file_guidance=False)
    assert tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE in rendered_err


# --- active tool-enabled chat turns & served chat routes ----------------------


def test_active_tool_turn_manifest_includes_image_availability(monkeypatch):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:8188")

    manifest_explicit = tool_loop.build_tool_turn_manifest(
        admitted_tools=["run_code", "tool_search"],
        user_run_command=True,
        mode="manual",
        image_generation_configured=True,
    )
    assert tm.IMAGE_GENERATION_CONFIGURED_LINE in manifest_explicit.render()

    # Even when a ChatToolTurn was built without passing image_generation_configured,
    # for_chat_turn() fills it from the adapter on that turn.
    manifest_unspecified = tool_loop.build_tool_turn_manifest(
        admitted_tools=["run_code"],
        user_run_command=False,
        mode="manual",
    )

    class _FakeTurn:
        manifest = manifest_unspecified

    with tool_loop.bind_turn(_FakeTurn()):  # type: ignore[arg-type]
        resolved = chat_tool_manifest.for_chat_turn()
        assert resolved.image_generation_configured is True
        assert tm.IMAGE_GENERATION_CONFIGURED_LINE in resolved.render()
        assert "127.0.0.1" not in resolved.render()
        assert "8188" not in resolved.render()


@pytest.mark.parametrize("configured", [False, True])
def test_served_chat_turn_includes_per_turn_image_availability_fact(monkeypatch, configured):
    if configured:
        monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:8188/v1")
        monkeypatch.setenv("SONDER_IMAGE_API_KEY", "synthetic-served-marker-7777")
    monkeypatch.delenv(te.KNOB, raising=False)
    monkeypatch.setattr(permission_modes, "current_mode", lambda: permission_modes.MANUAL)
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "control_command", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_web_denial_guard", lambda *args, **kwargs: None)
    monkeypatch.setattr(server.web_tools, "enabled", lambda: False)
    monkeypatch.setattr(server, "_serve_target", lambda requested, strict: ("m-code", False, False, "code"))
    monkeypatch.setattr(server, "TIERS", {"code": "m-code"})
    monkeypatch.setattr(server, "_configured_local_tiers", lambda: ("code",))
    monkeypatch.setattr(
        server,
        "_build_system",
        lambda system, trace, persona, model="", cloud=False, provider=None: f"IDENTITY for {model}",
    )
    monkeypatch.setattr(server, "_auto_model_context", lambda model: 4096)
    monkeypatch.setattr(server, "_cache_model_revision", lambda model: "")
    monkeypatch.setattr(server, "_should_learn", lambda *args: False)
    monkeypatch.setattr(server, "_apply_code_gate", lambda response, **kwargs: (response, None, False))
    monkeypatch.setattr(server, "_capture_durable_session_turn", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_capture_turn", lambda *args, **kwargs: None)

    seen_systems: list[str] = []

    def _make_generate(model, system, *args, **kwargs):
        seen_systems.append(system)
        return lambda prompt, history=None: "plain answer"

    monkeypatch.setattr(server, "_make_generate", _make_generate)

    out = server._answer_with_history_impl("can you draw a cat?", [], tier="code", raise_model_errors=True)
    assert out == "plain answer"
    assert len(seen_systems) == 1
    system = seen_systems[0]
    expected_line = (
        tm.IMAGE_GENERATION_CONFIGURED_LINE
        if configured
        else tm.IMAGE_GENERATION_NOT_CONFIGURED_LINE
    )
    assert expected_line in system
    assert system.count(tm.HEADER) == 1
    assert "127.0.0.1" not in system
    assert "8188" not in system
    assert "synthetic-served-marker-7777" not in system
