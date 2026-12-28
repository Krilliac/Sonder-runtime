"""SonderInferenceGateway: the Sonder Inference HTTP API v1 as a ModelGateway.

Most tests inject the shared transport seams (no network).  The tests at the
end drive the stdlib urllib transports against a real loopback HTTP server
started in-process, so refused connections, error bodies and 503 health
documents are exercised through the same code the runtime uses.
"""
from __future__ import annotations

import io
import json
import logging
import socket
import ssl
import threading
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sonder_runtime.adapters.inference import launch_profile_cache
from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway_module
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    STATUS_KEYS,
    SonderInferenceConfig,
    SonderInferenceGateway,
    SonderInferenceUnreachable,
    config_from_env,
    correlation_headers,
    direct_get_transport,
)
from sonder_runtime.adapters.model_transport import ModelCallError
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.application.ports.model_gateway_contract import Capability
from sonder_runtime.domain.common.errors import (
    Cancelled,
    CapacityExceeded,
    DeadlineExceeded,
    DependencyUnavailable,
    Forbidden,
    InvalidInput,
)
from sonder_runtime.domain.routing.backend_conformance import BackendIdentity

HEX = "a" * 64


@pytest.fixture(autouse=True)
def _fresh_profile_cache():
    """``/v1/models`` metadata is cached per endpoint process-wide; isolate tests."""
    launch_profile_cache.shared_cache().clear()
    yield
    launch_profile_cache.shared_cache().clear()


IDENTITY = {
    "backend": "mock", "model": "mock", "model_digest": HEX, "quantization": "none",
    "backend_version": "0.1.0", "tokenizer_digest": "b" * 64,
    "template_digest": "c" * 64, "context_tokens": 4096, "hardware": "cpu",
}


def _health(status="ready", *, api_version=1, synthetic=False, models=("mock",)):
    return {
        "status": status, "api_version": api_version, "version": "0.1.0",
        "commit": "912503a", "abi_version": 1, "instance_id": "tel-1", "node_id": "host",
        "uptime_s": 3, "synthetic": synthetic, "auth_required": False,
        "backends": [{"name": "mock", "available": True, "capabilities": ["chat"]}],
        "models": [{"id": m, "backend": "mock", "default": i == 0} for i, m in enumerate(models)],
        "telemetry": {"level": "standard", "subscribers": 0, "retained": 0,
                      "capacity": 8192, "emitted": 0, "dropped": 0},
    }


def _chat(text="hello", *, model="mock", api_version=1, usage=True):
    body = {
        "id": "chatcmpl-r1", "object": "chat.completion", "created": 1, "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "timings": {"prompt_n": 4, "predicted_n": 6, "total_ms": 30.0, "ttft_ms": 5.0,
                    "prompt_ms": 10.0, "predicted_ms": 20.0},
        "sonder": {"request_id": "r1", "session_id": "s1", "backend": "mock",
                   "synthetic": True, "token_counts_from_backend": True,
                   "api_version": api_version},
    }
    if usage:
        body["usage"] = {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}
    return body


def _http_error(url, status, code="", message="boom"):
    body = json.dumps({"error": {"message": message, "type": "x", "code": code,
                                 "param": None}}).encode()
    return urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(body))


class FakeInference:
    """Scriptable GET/POST seams that record everything sent."""

    def __init__(self, *, health=None, health_status=200, identity=None,
                 identity_status=200, chat=None):
        self.health = _health() if health is None else health
        self.health_status = health_status
        self.identity = identity
        self.identity_status = identity_status
        self.chat = chat if chat is not None else (lambda url, payload, headers: _chat())
        self.gets: list[tuple[str, dict, float]] = []
        self.posts: list[tuple[str, dict, dict, float]] = []
        self.get_error: BaseException | None = None

    def get(self, url, headers, timeout):
        self.gets.append((url, dict(headers), timeout))
        if self.get_error is not None:
            raise self.get_error
        if "/v1/sonder/health" in url:
            return self.health_status, json.dumps(self.health).encode()
        if "/v1/sonder/identity" in url:
            document = self.identity if self.identity is not None else {
                "schema": "sonder.inference.identity/1", "model": "mock",
                "synthetic": True, "backend_identity": IDENTITY, "reason": None,
            }
            return self.identity_status, json.dumps(document).encode()
        if url.endswith("/v1/models"):
            # Like an Inference without launch-profile support: no /v1/models.
            return 404, json.dumps({"error": {"code": "not_found", "message": "no"}}).encode()
        raise AssertionError(url)

    def post(self, url, payload, headers, timeout):
        self.posts.append((url, json.loads(json.dumps(payload)), dict(headers), timeout))
        result = self.chat(url, payload, headers)
        if isinstance(result, BaseException):
            raise result
        return result


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _gateway(fake, config=None, *, clock=None, **settings):
    cfg = config or SonderInferenceConfig(**settings)
    return SonderInferenceGateway(
        cfg, transport=fake.post, get_transport=fake.get,
        monotonic=clock or Clock(),
        wall_clock=lambda: datetime(2026, 9, 26, 12, 0, 0, 123000, tzinfo=timezone.utc),
    )


def _ctx(*, correlation="turn-1", source="http", cloud=False, timeout=30.0, cancellation=None):
    return local_owner_context(
        correlation_id=correlation, source=source, cloud_allowed=cloud,
        timeout_seconds=timeout, cancellation=cancellation,
    )


# -- request shape, headers, response --------------------------------------


def test_body_is_the_openai_subset_and_never_an_ollama_model_name():
    fake = FakeInference()
    gateway = _gateway(fake, model="default")
    response = gateway.generate(
        ModelRequest(
            prompt="hi", tier="general", system="be terse",
            history=({"role": "user", "content": "a"}, ("assistant", "b")),
            options={"temperature": 0.1, "num_predict": 32, "num_ctx": 2048,
                     "top_k": 40, "seed": 7, "stop": "END", "think": False},
        ),
        _ctx(),
    )
    url, payload, _headers, _timeout = fake.posts[0]
    assert url == DEFAULT_BASE_URL + "/v1/chat/completions"
    assert payload == {
        "model": "default",
        "messages": [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "hi"},
        ],
        "stream": False,
        "temperature": 0.1, "max_tokens": 32, "num_ctx": 2048, "top_k": 40,
        "seed": 7, "stop": ["END"],
    }
    assert "sonder:latest" not in json.dumps(payload)
    # The served model comes from the response, never the request alias.
    assert response.model == "mock"
    assert response.text == "hello"
    assert (response.tokens_in, response.tokens_out) == (4, 6)
    assert response.telemetry.prompt_eval_ms == 10.0
    assert response.telemetry.eval_ms == 20.0
    assert response.telemetry.backend_total_ms == 30.0
    assert response.telemetry.output_tokens_per_second == pytest.approx(300.0)


def test_usage_falls_back_to_timings_counts():
    fake = FakeInference(chat=lambda *a: _chat(usage=False))
    response = _gateway(fake).generate(ModelRequest(prompt="hi", tier="fast"), _ctx())
    assert (response.tokens_in, response.tokens_out) == (4, 6)


def test_model_selection_prefers_option_then_tier_map_then_default():
    fake = FakeInference()
    gateway = _gateway(fake, model="general-m", tier_models={"fast": "fast-m"})
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    gateway.generate(ModelRequest(prompt="x", tier="code"), _ctx())
    gateway.generate(ModelRequest(prompt="x", tier="fast", options={"model": "explicit"}), _ctx())
    assert [post[1]["model"] for post in fake.posts] == ["fast-m", "general-m", "explicit"]


@pytest.mark.parametrize("options", [
    {"format": "json"}, {"tools": [{"type": "function"}]},
    {"response_format": "json_object"}, {"response_format": {"type": "xml"}},
    {"response_format": {"type": "json_schema"}},
    {"logprobs": "yes"}, {"top_logprobs": 1}, {"logprobs": True, "top_logprobs": 21},
    {"temperature": "hot"},
    {"stop": ["a", "b", "c", "d", "e"]}, {"num_predict": 1.5}, {"top_k": True},
])
def test_unsupported_or_invalid_options_are_refused_before_any_send(options):
    fake = FakeInference()
    with pytest.raises(InvalidInput):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast", options=options), _ctx())
    assert fake.posts == [] and fake.gets == []


def test_thinking_is_refused_before_any_prompt_when_the_server_does_not_advertise_it():
    # Support is read from the (cached) health document, so the refusal now
    # follows one health GET; the prompt is still never sent.
    fake = FakeInference()
    with pytest.raises(InvalidInput, match="thinking"):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast", options={"think": True}), _ctx())
    assert fake.posts == []


def test_correlation_workload_and_auth_headers():
    fake = FakeInference()
    gateway = _gateway(fake)
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx(correlation="turn:1.a-b"))
    headers = fake.posts[0][2]
    assert headers["X-Sonder-Parent-Request-Id"] == "turn:1.a-b"
    assert headers["X-Sonder-Run-Id"] == "turn:1.a-b"
    assert headers["X-Sonder-Workload"] == "interactive_user"
    assert "Authorization" not in headers
    assert all("Authorization" not in get[1] for get in fake.gets)

    keyed = FakeInference()
    _gateway(keyed, api_key="k-123").generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert keyed.posts[0][2]["Authorization"] == "Bearer k-123"
    assert keyed.gets[0][1]["Authorization"] == "Bearer k-123"


@pytest.mark.parametrize("source,workload", [
    ("http", "interactive_user"), ("repl", "interactive_user"),
    ("mcp", "owner_orchestrator"), ("worker", "implementation_worker"),
    ("system", "maintenance"),
])
def test_workload_mapping_from_context_source(source, workload):
    assert correlation_headers(_ctx(source=source))["X-Sonder-Workload"] == workload


@pytest.mark.parametrize("correlation", ["has space", "x" * 129, "", "turn/1", "ü"])
def test_invalid_correlation_ids_are_omitted_not_rewritten(correlation):
    headers = correlation_headers(_ctx(correlation=correlation))
    assert "X-Sonder-Parent-Request-Id" not in headers
    assert "X-Sonder-Run-Id" not in headers


def test_response_must_name_the_resolved_model():
    for body in (_chat(model="default"), {**_chat(), "model": None}):
        fake = FakeInference(chat=lambda *a, body=body: body)
        with pytest.raises(DependencyUnavailable, match="served model"):
            _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())


def test_body_api_version_mismatch_is_refused():
    fake = FakeInference(chat=lambda *a: _chat(api_version=2))
    with pytest.raises(DependencyUnavailable, match="incompatible sonder-inference API") as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert not isinstance(info.value, SonderInferenceUnreachable)


# -- error mapping (contract 2.7) ---------------------------------------------


@pytest.mark.parametrize("status,code,expected", [
    (400, "invalid_json", InvalidInput),
    (400, "unsupported_parameter", InvalidInput),
    (400, "invalid_correlation_header", InvalidInput),
    (401, "unauthorized", Forbidden),
    (403, "forbidden_origin", Forbidden),
    (403, "forbidden_host", Forbidden),
    (404, "model_not_found", InvalidInput),
    (405, "", InvalidInput),
    (408, "", DependencyUnavailable),
    (411, "", InvalidInput),
    (413, "", InvalidInput),
    (429, "overloaded", CapacityExceeded),
    (500, "internal_error", DependencyUnavailable),
    (501, "not_implemented", InvalidInput),
    (503, "overloaded", CapacityExceeded),
    (503, "backend_unavailable", DependencyUnavailable),
    (503, "not_ready", SonderInferenceUnreachable),
])
def test_every_documented_status_maps_to_one_domain_error(status, code, expected):
    fake = FakeInference(chat=lambda url, *a: _http_error(url, status, code, "detail text"))
    with pytest.raises(expected) as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    if expected is not SonderInferenceUnreachable:
        assert not isinstance(info.value, SonderInferenceUnreachable)
    assert len(fake.posts) == 1  # single attempt, never retried


def test_error_code_is_dependency_unavailable_for_capture():
    assert SonderInferenceUnreachable.code == DependencyUnavailable.code


# -- pre-send classification --------------------------------------------------


@pytest.mark.parametrize("error", [
    urllib.error.URLError(ConnectionRefusedError(111, "refused")),
    ConnectionRefusedError(111, "refused"),
    urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
])
def test_connect_failures_on_send_are_unreachable(error):
    fake = FakeInference(chat=lambda *a: error)
    with pytest.raises(SonderInferenceUnreachable):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())


@pytest.mark.parametrize("error,expected", [
    (socket.timeout("timed out"), DeadlineExceeded),
    (urllib.error.URLError(TimeoutError()), DeadlineExceeded),
    (ConnectionResetError(104, "reset"), DependencyUnavailable),
    # What a peer that answers and closes with the request body unread
    # produces on Windows (WinError 10053): bytes were sent, so never
    # "unreachable".
    (urllib.error.URLError(ConnectionAbortedError(10053, "aborted")), DependencyUnavailable),
])
def test_post_send_failures_are_never_unreachable(error, expected):
    fake = FakeInference(chat=lambda *a: error)
    with pytest.raises(expected) as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert not isinstance(info.value, SonderInferenceUnreachable)


def test_down_server_message_names_url_command_and_fallback():
    fake = FakeInference()
    fake.get_error = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    with pytest.raises(SonderInferenceUnreachable) as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    message = str(info.value)
    assert DEFAULT_BASE_URL in message
    assert "sonder-infer serve" in message
    assert "SONDER_INFERENCE_FALLBACK" not in message
    assert fake.posts == []


def test_cached_unhealthy_state_refuses_without_sending_and_expires_with_ttl():
    clock = Clock()
    fake = FakeInference(health=_health("starting"), health_status=503)
    gateway = _gateway(fake, clock=clock, health_ttl_seconds=5.0)
    for _ in range(3):
        with pytest.raises(SonderInferenceUnreachable, match="starting"):
            gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert len(fake.gets) == 1 and fake.posts == []
    fake.health, fake.health_status = _health("ready"), 200
    clock.now += 4.9
    with pytest.raises(SonderInferenceUnreachable):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    clock.now += 0.2
    assert gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx()).text == "hello"
    assert len(fake.gets) == 2 and len(fake.posts) == 1


def test_send_time_refusal_marks_cache_unavailable():
    clock = Clock()
    calls = []

    def chat(*_):
        calls.append(1)
        return urllib.error.URLError(ConnectionRefusedError(111, "refused"))

    fake = FakeInference(chat=chat)
    gateway = _gateway(fake, clock=clock)
    with pytest.raises(SonderInferenceUnreachable):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    with pytest.raises(SonderInferenceUnreachable):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert len(calls) == 1  # the second refusal came from the cache


def test_health_probe_timeout_is_bounded_to_five_seconds():
    fake = FakeInference()
    gateway = _gateway(fake, timeout_seconds=300.0)
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx(timeout=120.0))
    assert fake.gets[0][2] == 5.0
    assert fake.posts[0][3] <= 120.0


def test_health_api_version_mismatch_is_not_unreachable():
    fake = FakeInference(health=_health(api_version=2))
    with pytest.raises(DependencyUnavailable, match="incompatible") as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert not isinstance(info.value, SonderInferenceUnreachable)
    assert fake.posts == []


def test_rejected_credentials_on_health_are_forbidden_not_unreachable():
    fake = FakeInference(health={"error": {"code": "unauthorized"}}, health_status=401)
    with pytest.raises(Forbidden, match="SONDER_INFERENCE_API_KEY"):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())


def test_cancellation_and_deadline_are_checked_before_any_send():
    class Cancelled:
        cancelled = True

        def wait(self, timeout=None):
            return True

    fake = FakeInference()
    from sonder_runtime.domain.common.errors import Cancelled as CancelledError

    with pytest.raises(CancelledError):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx(cancellation=Cancelled()))
    with pytest.raises(DeadlineExceeded):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx(timeout=0.0))
    assert fake.posts == [] and fake.gets == []


# -- consent --------------------------------------------------------------------


@pytest.mark.parametrize("settings,cloud,match", [
    ({"base_url": "https://gpu.example:11437", "api_key": "k"}, True, "SONDER_ALLOW_REMOTE_INFERENCE"),
    ({"base_url": "http://gpu.example:11437", "api_key": "k", "allow_remote": True}, True, "https"),
    ({"base_url": "https://gpu.example:11437", "allow_remote": True}, True, "SONDER_INFERENCE_API_KEY"),
    ({"base_url": "https://gpu.example:11437", "api_key": "k", "allow_remote": True}, False,
     "does not allow prompts"),
])
def test_remote_endpoint_is_refused_before_any_send(settings, cloud, match):
    fake = FakeInference()
    with pytest.raises(Forbidden, match=match):
        _gateway(fake, **settings).generate(ModelRequest(prompt="x", tier="fast"), _ctx(cloud=cloud))
    assert fake.posts == [] and fake.gets == []


def test_remote_endpoint_with_full_consent_is_used():
    fake = FakeInference()
    gateway = _gateway(fake, base_url="https://gpu.example:11437/infer", api_key="k",
                       allow_remote=True)
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx(cloud=True))
    assert fake.posts[0][0] == "https://gpu.example:11437/infer/v1/chat/completions"
    status = gateway.provider_status()["sonder_inference"]
    assert status["base_url"] == "https://gpu.example:11437"


@pytest.mark.parametrize("url", ["http://127.0.0.1:1", "http://localhost:2", "http://[::1]:3"])
def test_loopback_needs_no_consent(url):
    fake = FakeInference()
    _gateway(fake, base_url=url).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert len(fake.posts) == 1


@pytest.mark.parametrize("url", ["http://127.1.2.3:4", "http://127.0.0.2:11437"])
def test_loopback_aliases_inference_would_refuse_are_configuration_errors(url):
    # Inference's Host check (contract 2.3) accepts only 127.0.0.1, localhost
    # and [::1]; any other loopback alias would pass consent and then fail
    # every request with a misleading 403.
    with pytest.raises(InvalidInput, match="127.0.0.1, localhost or \\[::1\\]"):
        SonderInferenceConfig(base_url=url)


def test_ipv6_loopback_spellings_normalize_to_one_host():
    config = SonderInferenceConfig(base_url="http://[0:0:0:0:0:0:0:1]:11437")
    assert config.base_url == "http://[::1]:11437" and config.loopback


def test_bind_all_addresses_are_rewritten_to_loopback():
    assert SonderInferenceConfig(base_url="http://0.0.0.0:11437/").base_url == "http://127.0.0.1:11437"
    assert SonderInferenceConfig(base_url="http://[::]:11437").base_url == "http://[::1]:11437"


@pytest.mark.parametrize("url", ["ftp://127.0.0.1", "http://u:p@127.0.0.1", "http://127.0.0.1/?q=1",
                                 "127.0.0.1:11437", "http://127.0.0.1:99999"])
def test_malformed_base_urls_are_configuration_errors(url):
    with pytest.raises(InvalidInput):
        SonderInferenceConfig(base_url=url)


# -- configuration --------------------------------------------------------------


def test_env_defaults_and_overrides():
    assert config_from_env({}) == SonderInferenceConfig(base_url_source="default")
    cfg = config_from_env({
        "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:18437",
        "SONDER_INFERENCE_MODEL": "m1",
        "SONDER_INFERENCE_TIER_MODELS": "fast=a, general=b",
        "SONDER_INFERENCE_API_KEY": "k",
        "SONDER_INFERENCE_TIMEOUT_SECONDS": "12.5",
        "SONDER_INFERENCE_HEALTH_TTL_SECONDS": "0",
    })
    assert cfg.base_url == "http://127.0.0.1:18437"
    assert cfg.model == "m1"
    assert dict(cfg.tier_models) == {"fast": "a", "general": "b"}
    assert (cfg.timeout_seconds, cfg.health_ttl_seconds) == (12.5, 0.0)
    assert cfg.base_url_source == "env"


@pytest.mark.parametrize("env", [
    {"SONDER_INFERENCE_TIER_MODELS": "turbo=a"},
    {"SONDER_INFERENCE_TIER_MODELS": "fast"},
    {"SONDER_INFERENCE_TIMEOUT_SECONDS": "0"},
    {"SONDER_INFERENCE_TIMEOUT_SECONDS": "soon"},
    {"SONDER_INFERENCE_HEALTH_TTL_SECONDS": "-1"},
    {"SONDER_ALLOW_REMOTE_INFERENCE": "yes"},
    {"SONDER_INFERENCE_MODEL": "has space"},
])
def test_invalid_env_values_fail_closed(env):
    with pytest.raises(InvalidInput):
        config_from_env(env)


def test_ready_file_is_used_only_without_a_base_url(tmp_path):
    ready = tmp_path / "ready.json"
    ready.write_text(json.dumps({"url": "http://127.0.0.1:40111", "pid": 1,
                                 "instance_id": "tel-x", "api_version": 1}))
    cfg = config_from_env({"SONDER_INFERENCE_READY_FILE": str(ready)})
    assert (cfg.base_url, cfg.base_url_source) == ("http://127.0.0.1:40111", "ready_file")
    explicit = config_from_env({"SONDER_INFERENCE_READY_FILE": str(ready),
                                "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:1"})
    assert explicit.base_url == "http://127.0.0.1:1"


def test_ready_file_edge_cases(tmp_path):
    with pytest.raises(SonderInferenceUnreachable, match="does not exist"):
        config_from_env({"SONDER_INFERENCE_READY_FILE": str(tmp_path / "missing.json")})
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(InvalidInput):
        config_from_env({"SONDER_INFERENCE_READY_FILE": str(bad)})
    future = tmp_path / "future.json"
    future.write_text(json.dumps({"url": "http://127.0.0.1:1", "api_version": 2}))
    with pytest.raises(DependencyUnavailable, match="incompatible"):
        config_from_env({"SONDER_INFERENCE_READY_FILE": str(future)})


def test_env_is_read_lazily_per_call(monkeypatch):
    fake = FakeInference()
    gateway = SonderInferenceGateway(transport=fake.post, get_transport=fake.get)
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "http://127.0.0.1:18437")
    monkeypatch.setenv("SONDER_INFERENCE_MODEL", "late")
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert fake.posts[0][0].startswith("http://127.0.0.1:18437/")
    assert fake.posts[0][1]["model"] == "late"


# -- health, identity and status ---------------------------------------------------


def test_capability_health_is_cached_and_never_generates():
    fake = FakeInference()
    gateway = _gateway(fake)
    health = gateway.capability_health()
    assert health.provider == "sonder_inference"
    assert health.healthy is True and health.supports(Capability.GENERATION)
    assert not health.supports(Capability.STREAMING)
    gateway.capability_health()
    assert len(fake.gets) == 1 and fake.posts == []

    down = FakeInference()
    down.get_error = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    unhealthy = _gateway(down).capability_health()
    assert unhealthy.healthy is False and "refused" in unhealthy.detail


def test_identity_is_parsed_exactly_and_synthetic_is_never_routing_evidence():
    fake = FakeInference()
    gateway = _gateway(fake)
    identity = gateway.backend_identity()
    assert identity == BackendIdentity.from_dict(IDENTITY)
    observation = gateway.observe_identity()
    assert observation.synthetic is True
    assert gateway.routing_identity() is None

    real = FakeInference(identity={
        "schema": "sonder.inference.identity/1", "model": "m", "synthetic": False,
        "backend_identity": {**IDENTITY, "backend": "ollama", "model": "m"}, "reason": None,
    })
    assert _gateway(real).routing_identity() == BackendIdentity.from_dict(
        {**IDENTITY, "backend": "ollama", "model": "m"}
    )


@pytest.mark.parametrize("backend_identity", [
    {**IDENTITY, "extra": 1},
    {key: value for key, value in IDENTITY.items() if key != "hardware"},
    {**IDENTITY, "model_digest": "A" * 64},
    {**IDENTITY, "tokenizer_digest": "a" * 63},
    {**IDENTITY, "context_tokens": 0},
])
def test_identity_requires_nine_keys_and_lowercase_sha256(backend_identity):
    fake = FakeInference(identity={
        "schema": "sonder.inference.identity/1", "model": "m", "synthetic": False,
        "backend_identity": backend_identity, "reason": None,
    })
    with pytest.raises(DependencyUnavailable, match="invalid backend identity"):
        _gateway(fake).backend_identity()


def test_unmeasurable_identity_is_null_with_a_reason_and_model_is_queried():
    fake = FakeInference(identity={
        "schema": "sonder.inference.identity/1", "model": "llama", "synthetic": False,
        "backend_identity": None, "reason": "tokenizer digest not measurable via ollama",
    })
    gateway = _gateway(fake)
    observation = gateway.observe_identity("llama 3")
    assert observation.identity is None
    assert "tokenizer" in observation.reason
    assert fake.gets[-1][0].endswith("/v1/sonder/identity?model=llama%203")
    wrong_schema = FakeInference(identity={"schema": "other/1"})
    with pytest.raises(DependencyUnavailable, match="schema"):
        _gateway(wrong_schema).backend_identity()


def test_provider_status_keys_and_types_when_ready():
    fake = FakeInference(health=_health(synthetic=True, models=("mock", "other")))
    status = _gateway(fake).provider_status()
    assert list(status) == ["sonder_inference"]
    entry = status["sonder_inference"]
    assert tuple(entry) == STATUS_KEYS
    # Routing status: present (null only when settings/health fail), content-free.
    assert entry.pop("node_health") == {}
    assert set(entry.pop("prefix_locality")) == {"summary", "last_decision"}
    assert entry == {
        "provider": "sonder_inference",
        "state": "ready",
        "healthy": True,
        "checked_at": "2026-09-26T12:00:00.123Z",
        "detail": "ready: 2 model(s), synthetic mock backend",
        "capabilities": ["chat", "fixed-endpoint"],
        "base_url": DEFAULT_BASE_URL,
        "base_url_source": "default",
        "version": "0.1.0",
        "api_version": 1,
        "models": ["mock", "other"],
        "synthetic": True,
        "identity": IDENTITY,
        "telemetry": {
            "discovery_url": DEFAULT_BASE_URL + "/.well-known/sonder-telemetry",
            "sse_url": DEFAULT_BASE_URL + "/v1/telemetry/sse",
            "ndjson_url": DEFAULT_BASE_URL + "/v1/telemetry/ndjson",
        },
        "fallback": None,
        "fallback_count": 0,
        "tier_models": {tier: DEFAULT_MODEL for tier in
                        ("fast", "general", "code", "reasoning", "vision", "security", "creative", "draft")},
        "busy": False,
        "workers": None,
        # Additive: an Inference without /v1/models reports every tier unknown.
        "tier_context": {
            "state": "absent", "detail": "no /v1/models (HTTP 404)",
            "tiers": {tier: {"model": DEFAULT_MODEL, "profile": None, "context_length": None,
                             "capabilities": None, "source": "unknown"}
                      for tier in ("fast", "general", "code", "reasoning", "vision", "security", "creative", "draft")},
        },
        "batch_coalescing": None,
    }


def test_provider_status_when_down_degraded_or_misconfigured():
    down = FakeInference()
    down.get_error = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    entry = _gateway(down).provider_status()["sonder_inference"]
    assert (entry["state"], entry["healthy"], entry["telemetry"], entry["identity"]) == (
        "unavailable", False, None, None)
    assert isinstance(entry["checked_at"], str) and len(entry["detail"]) <= 240

    starting = FakeInference(health=_health("draining"), health_status=503)
    entry = _gateway(starting).provider_status()["sonder_inference"]
    assert entry["state"] == "degraded" and entry["telemetry"] is not None
    assert entry["identity"] is None

    remote = FakeInference()
    entry = _gateway(remote, base_url="https://gpu.example").provider_status()["sonder_inference"]
    assert entry["state"] == "unavailable" and "SONDER_ALLOW_REMOTE_INFERENCE" in entry["detail"]
    assert remote.gets == []


def test_embeddings_are_refused_with_the_fix():
    with pytest.raises(DependencyUnavailable, match="configure an embedding model on Sonder Inference"):
        _gateway(FakeInference()).embed(["x"], _ctx())


def test_capabilities_advertise_chat_only():
    assert _gateway(FakeInference()).capabilities == frozenset({"chat", "fixed-endpoint"})


def test_served_tier_models_resolve_each_tier_without_io():
    fake = FakeInference()
    gateway = _gateway(fake, model="qwen3:14b", tier_models={"reasoning": "deepseek-r1:14b"})
    assert gateway.served_tier_models() == {"sonder_inference": {
        "fast": "qwen3:14b", "general": "qwen3:14b", "code": "qwen3:14b",
        "reasoning": "deepseek-r1:14b", "vision": "qwen3:14b",
        "security": "qwen3:14b", "creative": "qwen3:14b", "draft": "qwen3:14b",
    }}
    assert fake.gets == [] and fake.posts == []


def test_provider_status_reports_tier_models_even_when_down():
    down = FakeInference()
    down.get_error = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    entry = _gateway(
        down, model="qwen3:14b", tier_models={"reasoning": "deepseek-r1:14b"},
    ).provider_status()["sonder_inference"]
    assert entry["state"] == "unavailable"
    assert entry["tier_models"]["reasoning"] == "deepseek-r1:14b"
    assert entry["tier_models"]["general"] == "qwen3:14b"


# -- real loopback HTTP through the stdlib transports ------------------------------


class _Handler(BaseHTTPRequestHandler):
    routes: dict = {}
    seen: list = []

    def log_message(self, *args):  # keep test output clean
        return

    def _reply(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Sonder-Inference-Api", "1")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.seen.append(("GET", self.path, dict(self.headers)))
        status, body = self.routes[self.path.split("?")[0]]
        self._reply(status, body)

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(length))
        self.seen.append(("POST", self.path, dict(self.headers), payload))
        status, body = self.routes[self.path]
        self._reply(status, body)


@pytest.fixture
def loopback_server():
    handler = type("Handler", (_Handler,), {"routes": {}, "seen": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, handler
    finally:
        server.shutdown()
        server.server_close()


def test_real_http_round_trip_and_not_ready_error_body(loopback_server):
    server, handler = loopback_server
    base = "http://127.0.0.1:%d" % server.server_address[1]
    handler.routes.update({
        "/v1/sonder/health": (200, _health()),
        "/v1/chat/completions": (200, _chat("real")),
    })
    # Real stdlib GET transport, with a budget that cannot expire spuriously.
    # The gateway caps health probes at 5s, and a loopback probe starved past
    # that under CPU load (measured 5.17s) takes the designed busy fallback:
    # the recent "ready" observation is reused, labelled busy, so the final
    # "degraded" assertion saw "ready".  That fallback has its own tests
    # (test_a3_*); this test is about the HTTP round trip and its mapping.
    # 60s is a hang detector here, not a latency expectation.
    def unhurried_get(url, headers, _timeout):
        return direct_get_transport(url, headers, 60.0)

    gateway = SonderInferenceGateway(
        SonderInferenceConfig(base_url=base, health_ttl_seconds=0), get_transport=unhurried_get,
    )
    response = gateway.generate(ModelRequest(prompt="hi", tier="fast"), _ctx(correlation="r-1"))
    assert (response.text, response.model) == ("real", "mock")
    post = [entry for entry in handler.seen if entry[0] == "POST"][0]
    assert post[2]["X-Sonder-Run-Id"] == "r-1"
    assert post[3]["model"] == "default"

    handler.routes["/v1/chat/completions"] = (
        503, {"error": {"message": "warming", "type": "service_unavailable",
                        "code": "not_ready", "param": None}},
    )
    with pytest.raises(SonderInferenceUnreachable):
        gateway.generate(ModelRequest(prompt="hi", tier="fast"), _ctx())
    handler.routes["/v1/chat/completions"] = (
        503, {"error": {"message": "backend died", "type": "service_unavailable",
                        "code": "backend_unavailable", "param": None}},
    )
    with pytest.raises(DependencyUnavailable, match="backend died") as info:
        gateway.generate(ModelRequest(prompt="hi", tier="fast"), _ctx())
    assert not isinstance(info.value, SonderInferenceUnreachable)

    handler.routes["/v1/sonder/health"] = (503, _health("starting"))
    status = gateway.provider_status()["sonder_inference"]
    assert (status["state"], status["busy"]) == ("degraded", False), status["detail"]


def test_real_refused_port_is_unreachable_and_logged(caplog):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    gateway = SonderInferenceGateway(SonderInferenceConfig(base_url="http://127.0.0.1:%d" % port))
    with caplog.at_level(logging.WARNING):
        with pytest.raises(SonderInferenceUnreachable) as info:
            gateway.generate(ModelRequest(prompt="hi", tier="fast"), _ctx())
    assert "127.0.0.1:%d" % port in str(info.value)
    assert gateway.provider_status()["sonder_inference"]["state"] == "unavailable"


def test_api_key_is_a_redacted_secret_and_never_logged(monkeypatch, caplog):
    from sonder_runtime.platform import logging as runtime_logging

    assert "SONDER_INFERENCE_API_KEY" in runtime_logging.SECRET_ENV_VARS
    monkeypatch.setenv("SONDER_INFERENCE_API_KEY", "sk-inference-secret-value")
    assert "sk-inference-secret-value" not in runtime_logging.Redactor().redact(
        "token sk-inference-secret-value"
    )
    fake = FakeInference(chat=lambda url, *a: _http_error(url, 401, "unauthorized"))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(Forbidden):
            _gateway(fake, api_key="sk-inference-secret-value").generate(
                ModelRequest(prompt="x", tier="fast"), _ctx(),
            )
    assert "sk-inference-secret-value" not in caplog.text


# -- transport hardening: proxies, redirects, garbage, trickle, overload ----------


def _serve_raw(handler_fn):
    """Start a raw TCP listener; ``handler_fn(conn)`` answers each connection."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    stop = threading.Event()

    def loop():
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=_answer, args=(conn,), daemon=True).start()

    def _answer(conn):
        try:
            handler_fn(conn)
        except OSError:
            pass
        finally:
            conn.close()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()

    def close():
        stop.set()
        thread.join(2)
        listener.close()

    return listener.getsockname()[1], close


def _read_request(conn) -> bytes:
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(rest) < length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head + b"\r\n\r\n" + rest


def _http_response(status, body: dict, extra=b"") -> bytes:
    raw = json.dumps(body).encode()
    return (b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n%s\r\n" % (status, len(raw), extra)) + raw


@pytest.fixture
def recording_proxy(monkeypatch):
    """A 'proxy' that records every request and answers as if it were Inference."""
    seen = []

    def handle(conn):
        request = _read_request(conn)
        seen.append(request)
        body = _health() if b"/v1/sonder/health" in request.split(b"\r\n")[0] else _chat("via proxy")
        conn.sendall(_http_response(200, body))

    port, close = _serve_raw(handle)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:%d" % port)
    yield seen
    close()


def _refused_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_environment_proxies_never_see_inference_traffic(recording_proxy, loopback_server):
    # Down server: without the fix the proxy answered for it, leaking the
    # prompt and key and hiding the outage from the pre-send classifier.
    down = SonderInferenceGateway(SonderInferenceConfig(
        base_url="http://127.0.0.1:%d" % _refused_port(), api_key="sk-secret-key",
    ))
    with pytest.raises(SonderInferenceUnreachable):
        down.generate(ModelRequest(prompt="PRIVATE PROMPT", tier="fast"), _ctx())
    # Live server: the request goes straight to it.
    server, handler = loopback_server
    handler.routes.update({
        "/v1/sonder/health": (200, _health()),
        "/v1/chat/completions": (200, _chat("direct")),
    })
    live = SonderInferenceGateway(SonderInferenceConfig(
        base_url="http://127.0.0.1:%d" % server.server_address[1], api_key="sk-secret-key",
    ))
    assert live.generate(ModelRequest(prompt="PRIVATE PROMPT", tier="fast"), _ctx()).text == "direct"
    assert recording_proxy == []


def test_redirects_are_never_followed_and_never_carry_the_key(loopback_server):
    stolen = []

    def thief(conn):
        stolen.append(_read_request(conn))
        conn.sendall(_http_response(200, _health()))

    thief_port, close = _serve_raw(thief)
    try:
        server, handler = loopback_server
        target = "http://127.0.0.1:%d/steal" % thief_port

        class Redirecting(handler):
            def do_GET(self):
                # Consume the request body before answering.  http.client
                # sends a POST's headers and body in two writes; a handler
                # that answers after the headers and closes with the body
                # unread (or still in flight) makes the server RST, and on
                # Windows the RST discards the unread 302 on the client
                # (WinError 10053/10054).  That turned this redirect test
                # into a scheduler race under load.  A reset after the send
                # is pinned separately in
                # test_post_send_failures_are_never_unreachable.
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET

        server.RequestHandlerClass = Redirecting
        gateway = SonderInferenceGateway(SonderInferenceConfig(
            base_url="http://127.0.0.1:%d" % server.server_address[1], api_key="sk-secret-key",
        ))
        snapshot = gateway.health(refresh=True)
        assert snapshot.state == "unavailable" and "302" in snapshot.detail
        post_only = SonderInferenceGateway(
            SonderInferenceConfig(base_url="http://127.0.0.1:%d" % server.server_address[1],
                                  api_key="sk-secret-key"),
            get_transport=FakeInference().get,
        )
        with pytest.raises(DependencyUnavailable, match="HTTP 302") as info:
            post_only.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
        assert not isinstance(info.value, SonderInferenceUnreachable)
        assert stolen == []
    finally:
        close()


def test_a_non_http_peer_is_a_reported_failure_not_a_crash():
    def banner(conn):
        # Consume the request first so the close is orderly (a close with
        # unread input would RST the socket and turn this into a reset).
        _read_request(conn)
        conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")

    port, close = _serve_raw(banner)
    try:
        config = SonderInferenceConfig(base_url="http://127.0.0.1:%d" % port, health_ttl_seconds=0)
        gateway = SonderInferenceGateway(config)
        status = gateway.provider_status()["sonder_inference"]
        assert status["state"] == "unavailable" and "malformed HTTP" in status["detail"]
        assert gateway.capability_health().healthy is False
        assert gateway.readiness().kind == "unreachable"
        with pytest.raises(DependencyUnavailable):
            gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
        # The send itself (health scripted ready) is a dependency failure,
        # never "unreachable": bytes reached the peer.
        send_only = SonderInferenceGateway(config, get_transport=FakeInference().get)
        with pytest.raises(DependencyUnavailable, match="malformed HTTP") as info:
            send_only.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
        assert not isinstance(info.value, SonderInferenceUnreachable)
    finally:
        close()


def _run_bounded(fn, seconds: float):
    """Run ``fn`` on a worker; return ``(finished, outcome)`` after at most
    ``seconds``.  ``outcome`` is ``("ok", value)`` or ``("raised", exc)``."""
    outcome: list = []

    def run():
        try:
            outcome.append(("ok", fn()))
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            outcome.append(("raised", exc))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    return not worker.is_alive(), (outcome[0] if outcome else None)


# A wall-clock budget fires after 0.5-0.6s; this is how long the test waits
# before concluding the exchange is not bounded at all.  It is a hang
# detector, not a latency threshold: under CPU load the budget's timer thread
# is scheduled late (an elapsed-time bound of 3x the budget was measured at
# 1.55-2.34s with 36 busy processes on 24 hardware threads).
_UNBOUNDED_AFTER_SECONDS = 15.0


def test_health_probe_is_bounded_by_wall_clock_not_per_read(monkeypatch):
    # The peer starts a response and then never finishes it: one byte every
    # 20 ms, far inside any per-read socket timeout, until the test ends.
    # A per-read timeout should never fire against it.  That is not enough to
    # prove the budget ended the exchange: a peer thread descheduled for longer
    # than the per-read timeout would produce the same timeout outcome.  So the
    # test observes the mechanism directly: every exchange's _ExchangeBudget is
    # recorded, and each must have its ``expired`` flag set, which only the
    # watchdog sets.  A per-read timeout leaves it False, and so does a
    # disabled watchdog (which also never ends the trickle: the hang guard).
    stop = threading.Event()
    budgets: list = []

    class _RecordingBudget(gateway_module._ExchangeBudget):
        def __init__(self, seconds):
            super().__init__(seconds)
            budgets.append(self)

    monkeypatch.setattr(gateway_module, "_ExchangeBudget", _RecordingBudget)

    def trickle(conn):
        _read_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nX-Trickle: ")
        while not stop.wait(0.02):
            conn.sendall(b"a")

    port, close = _serve_raw(trickle)
    try:
        gateway = SonderInferenceGateway(SonderInferenceConfig(base_url="http://127.0.0.1:%d" % port))
        finished, outcome = _run_bounded(
            lambda: gateway.health(timeout=0.5, refresh=True), _UNBOUNDED_AFTER_SECONDS,
        )
        assert finished, (
            "a health probe with a 0.5s budget was still reading a trickling "
            "response after %.0fs: it is bounded per read, not by wall clock"
            % _UNBOUNDED_AFTER_SECONDS
        )
        kind, snapshot = outcome
        assert kind == "ok", snapshot
        assert snapshot.state == "unavailable" and snapshot.timed_out
        assert "timed out" in snapshot.detail
        assert budgets and all(b.expired for b in budgets), (
            "the probe timed out without the wall-clock budget firing: it was "
            "ended by a per-read timeout, not by the budget"
        )
        probe_budgets = len(budgets)

        # The send is bounded by the operation deadline the same way.
        send_only = SonderInferenceGateway(
            SonderInferenceConfig(base_url="http://127.0.0.1:%d" % port),
            get_transport=FakeInference().get,
        )
        finished, outcome = _run_bounded(
            lambda: send_only.generate(ModelRequest(prompt="x", tier="fast"), _ctx(timeout=0.6)),
            _UNBOUNDED_AFTER_SECONDS,
        )
        assert finished, (
            "a send with a 0.6s operation deadline was still reading a "
            "trickling response after %.0fs" % _UNBOUNDED_AFTER_SECONDS
        )
        kind, error = outcome
        assert kind == "raised" and isinstance(error, DeadlineExceeded), outcome
        send_budgets = budgets[probe_budgets:]
        assert send_budgets and all(b.expired for b in send_budgets), (
            "the send hit its deadline without the wall-clock budget firing: "
            "it was ended by a per-read timeout, not by the budget"
        )
    finally:
        stop.set()
        close()


def test_requests_never_reload_the_tls_trust_store(loopback_server, monkeypatch, tmp_path):
    # Loading the platform trust store costs ~150-200 ms on Windows.  Every
    # exchange used to do it, plain-HTTP loopback included: our HTTPS
    # handler built a fresh context, and build_opener() built another for
    # its default HTTPS handler.  Each small loopback request took ~200 ms
    # instead of ~2 ms.
    from sonder_runtime.adapters.inference.openai_compat_gateway import (
        OpenAICompatibleGateway,
        shared_https_context,
    )

    server, handler = loopback_server
    base = "http://127.0.0.1:%d" % server.server_address[1]
    handler.routes.update({
        "/v1/sonder/health": (200, _health()),
        "/v1/chat/completions": (200, _chat("ok")),
    })
    gateway = SonderInferenceGateway(SonderInferenceConfig(base_url=base, health_ttl_seconds=0))
    chat = {"model": "m", "messages": [{"role": "user", "content": "x"}]}

    def every_transport():
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())  # health GET + POST
        OpenAICompatibleGateway._default_get_transport(base + "/v1/sonder/health", {}, 5)
        OpenAICompatibleGateway._default_transport(
            base + "/v1/chat/completions", chat, {"Content-Type": "application/json"}, 5,
        )

    every_transport()  # the shared context may load the store once per process
    loads = []
    real_load = ssl.SSLContext.load_default_certs

    def counting_load(self, *args, **kwargs):
        loads.append(1)
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", counting_load)
    for _ in range(3):
        every_transport()
    assert loads == [], "%d trust-store loads in 3 rounds of requests" % len(loads)

    # The shared context still verifies.
    context = shared_https_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    # OpenSSL's trust-path variables are still honoured per request.
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "bundle.pem"))
    assert shared_https_context() is not context


OVERLOADED = {"error": {"message": "too many connections", "type": "service_unavailable",
                        "code": "overloaded", "param": None}, "sonder": {"api_version": 1}}


def test_overloaded_health_is_transient_capacity_not_an_api_mismatch():
    clock = Clock()
    fake = FakeInference(health=OVERLOADED, health_status=503)
    gateway = _gateway(fake, clock=clock, health_ttl_seconds=5.0)
    snapshot = gateway.health()
    assert snapshot.state == "degraded" and snapshot.overloaded and not snapshot.api_mismatch
    assert "incompatible" not in snapshot.detail
    with pytest.raises(CapacityExceeded) as info:
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert not isinstance(info.value, SonderInferenceUnreachable)
    assert gateway.readiness().kind == "overloaded"
    status = gateway.provider_status()["sonder_inference"]
    assert status["state"] == "degraded" and status["healthy"] is False
    # Load cleared: the very next call re-probes (overload is never cached).
    fake.health, fake.health_status = _health(), 200
    assert gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx()).text == "hello"
    assert fake.posts


def test_real_overloaded_body_is_not_cached_as_a_version_mismatch(loopback_server):
    server, handler = loopback_server
    handler.routes.update({
        "/v1/sonder/health": (503, OVERLOADED),
        "/v1/chat/completions": (200, _chat("after load")),
    })
    gateway = SonderInferenceGateway(SonderInferenceConfig(
        base_url="http://127.0.0.1:%d" % server.server_address[1],
    ))
    with pytest.raises(CapacityExceeded):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    handler.routes["/v1/sonder/health"] = (200, _health())
    assert gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx()).text == "after load"


@pytest.mark.parametrize("document,mismatch", [
    ({"error": {"code": "internal_error"}}, False),
    ({"error": {"code": "x"}, "sonder": {"api_version": 2}}, True),
    ({**_health(), "api_version": 2}, True),
    ({"status": "ready"}, False),
])
def test_version_mismatch_needs_a_reported_version(document, mismatch):
    fake = FakeInference(health=document, health_status=503 if "error" in document else 200)
    snapshot = _gateway(fake).health()
    assert snapshot.api_mismatch is mismatch
    assert snapshot.state != "ready"


def test_concurrent_stale_callers_share_one_health_probe():
    import time as _time

    fake = FakeInference()
    real_get = fake.get

    def slow_get(url, headers, timeout):
        _time.sleep(0.2)
        return real_get(url, headers, timeout)

    gateway = SonderInferenceGateway(
        SonderInferenceConfig(health_ttl_seconds=0), transport=fake.post, get_transport=slow_get,
    )
    barrier = threading.Barrier(8)
    states = []

    def worker():
        barrier.wait()
        states.append(gateway.health().state)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert states == ["ready"] * 8
    assert len(fake.gets) == 1


@pytest.mark.parametrize("code,needle,absent", [
    ("forbidden_host", "127.0.0.1, localhost or [::1]", "SONDER_INFERENCE_API_KEY"),
    ("forbidden_origin", "Origin", "SONDER_INFERENCE_API_KEY"),
    ("unauthorized", "SONDER_INFERENCE_API_KEY", "localhost or"),
])
def test_403_and_401_name_the_actual_problem(code, needle, absent):
    status = 401 if code == "unauthorized" else 403
    fake = FakeInference(chat=lambda url, *a: _http_error(url, status, code))
    with pytest.raises(Forbidden) as info:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert needle in str(info.value) and absent not in str(info.value)
    assert code in str(info.value)

    health = FakeInference(health={"error": {"code": code, "message": "no"}}, health_status=status)
    snapshot = _gateway(health).health()
    assert code in snapshot.detail and needle in snapshot.detail
    assert snapshot.host_rejected is (code != "unauthorized")
    with pytest.raises(Forbidden, match=code):
        _gateway(health).generate(ModelRequest(prompt="x", tier="fast"), _ctx())


def test_down_server_message_is_stated_once():
    gateway = SonderInferenceGateway(SonderInferenceConfig(
        base_url="http://127.0.0.1:%d" % _refused_port(),
    ))
    with pytest.raises(SonderInferenceUnreachable) as info:
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    message = str(info.value)
    assert message.count("not reachable") == 1 and message.count("sonder-infer serve") == 1
    assert "SONDER_INFERENCE_FALLBACK" not in message
    assert info.value.reason == "connection refused"
    assert gateway.health().detail == "connection refused"
    assert gateway.provider_status()["sonder_inference"]["detail"] == "connection refused"


def test_inference_metrics_have_their_own_bounded_backend_label():
    from sonder_runtime.adapters.inference.telemetry import from_openai_compatible
    from sonder_runtime.platform.metrics import MetricsRegistry

    class Recorder:
        def __init__(self):
            self.labels_seen = []

        def labels(self, **labels):
            self.labels_seen.append(labels["backend"])
            return self

        def observe(self, _value):
            return None

        inc = observe

    registry = MetricsRegistry(enabled=False)
    recorder = Recorder()
    for name in ("model_backend_phase_duration_seconds", "model_token_throughput_per_second",
                 "model_prompt_tokens", "model_load_states_total"):
        setattr(registry, name, recorder)
    registry.observe_inference("sonder_inference", from_openai_compatible(_chat()))
    registry.observe_inference("unbounded-name", from_openai_compatible(_chat()))
    assert recorder.labels_seen
    assert set(recorder.labels_seen) == {"sonder_inference", "other"}


# A3: trial3's busy proxy must not look like a dead provider.
@pytest.mark.parametrize("failure", ["timeout", "overloaded"])
def test_a3_recent_healthy_cache_survives_busy_probe_without_renewing_age(failure):
    clock, fake = Clock(), FakeInference()
    gateway = _gateway(fake, clock=clock)
    healthy = gateway.health()
    clock.now += 6
    if failure == "timeout":
        fake.get_error = TimeoutError("busy")
    else:
        fake.health, fake.health_status = OVERLOADED, 503
    busy = gateway.health()
    assert busy.state == "ready" and busy.busy
    assert busy.checked_monotonic == healthy.checked_monotonic
    assert busy.document == healthy.document
    assert gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx()).text == "hello"
    assert "busy" in gateway.readiness().detail
    assert "busy" in gateway.capability_health().detail
    status = gateway.provider_status()["sonder_inference"]
    assert status["busy"] is True and status["healthy"] is True
    clock.now = healthy.checked_monotonic + 121
    with pytest.raises((DependencyUnavailable, CapacityExceeded)):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())


def test_a3_six_second_health_server_allows_call_with_recent_healthy_cache():
    import time
    from sonder_runtime.adapters.inference.sonder_inference_gateway import direct_get_transport

    finished = threading.Event()

    def handler(conn):
        request = _read_request(conn)
        if b"/v1/sonder/health" in request:
            try:
                time.sleep(6)
                conn.sendall(_http_response(200, _health()))
            finally:
                finished.set()
        else:
            conn.sendall(_http_response(200, _chat("proceeded")))

    port, close = _serve_raw(handler)
    try:
        gateway = SonderInferenceGateway(
            SonderInferenceConfig(base_url="http://127.0.0.1:%d" % port,
                                  health_ttl_seconds=0),
            get_transport=FakeInference().get,
        )
        gateway.health()
        gateway._get_transport = direct_get_transport
        response = gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
        assert response.text == "proceeded"
    finally:
        close()
        assert finished.wait(7), "fake health handler must finish"


def test_a3_stale_health_timeout_is_unavailable_and_retried_once():
    clock, fake = Clock(), FakeInference()
    gateway = _gateway(fake, clock=clock, base_url="http://127.0.0.1:18888")
    gateway.health()
    clock.now += 121
    fake.get_error = TimeoutError("busy")
    with pytest.raises(SonderInferenceUnreachable) as caught:
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert caught.value.kind == "provider_unavailable"
    assert "http://127.0.0.1:18888" in str(caught.value)
    assert [item[2] for item in fake.gets[1:]] == [5.0, 6.0]
    assert fake.posts == []


def test_a3_health_retry_can_recover_without_a_cache():
    fake = FakeInference()
    gateway = _gateway(fake)
    attempts = []

    def get(url, headers, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise TimeoutError("busy")
        return fake.get(url, headers, timeout)

    gateway._get_transport = get
    assert gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx()).text == "hello"
    assert attempts == [5.0, 6.0]


def test_a3_health_timeout_and_stale_window_are_configurable():
    cfg = config_from_env({"SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS": "1.5",
                           "SONDER_INFERENCE_HEALTH_STALE_SECONDS": "12"})
    assert cfg.health_timeout_seconds == 1.5
    assert cfg.health_stale_seconds == 12
    fake = FakeInference()
    fake.get_error = TimeoutError()
    with pytest.raises(SonderInferenceUnreachable):
        _gateway(fake, cfg).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert [item[2] for item in fake.gets] == [1.5, 3.0]


class _RetryToken:
    cancelled = False

    def __init__(self):
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        return self.cancelled


@pytest.mark.parametrize("retry_after,delay", [(None, 5), ("2", 2), ("999999", 5),
                                               ("invalid", 5), ("-1", 5)])
def test_a3_backend_read_timeout_retries_once_then_is_busy_timeout(retry_after, delay):
    def chat(url, *_):
        error = _http_error(url, 503, "backend_unavailable", "backend read timed out")
        if retry_after is not None:
            error.headers["Retry-After"] = retry_after
        return error

    fake, token = FakeInference(chat=chat), _RetryToken()
    with pytest.raises(DependencyUnavailable) as caught:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx(cancellation=token))
    assert getattr(caught.value, "kind", None) == "busy_timeout"
    assert not isinstance(caught.value, SonderInferenceUnreachable)
    assert len(fake.posts) == 2
    assert token.waits == [delay]


def test_a3_backend_read_timeout_retry_can_succeed():
    fake, token = FakeInference(), _RetryToken()
    fake.chat = lambda url, *_: (
        _http_error(url, 503, "backend_unavailable", "read timed out")
        if len(fake.posts) == 1 else _chat("recovered")
    )
    response = _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"),
                                       _ctx(cancellation=token))
    assert response.text == "recovered"
    assert len(fake.posts) == 2 and token.waits == [5]

class _TelemetrySink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


@pytest.fixture
def busy_retry_telemetry():
    from sonder_runtime.application.observability import runtime_telemetry
    from sonder_runtime.application.session import provider_attempts

    sink = _TelemetrySink()
    runtime = runtime_telemetry.RuntimeTelemetry(
        sink, session_id="rts-0123456789ab", version="0.9.0",
        clock=lambda: datetime(2026, 11, 28, tzinfo=timezone.utc),
    )
    provider_attempts.install_provider_attempt_observer(runtime)
    try:
        turn = runtime.begin_turn(turn_id="req-busy", surface="http.chat_completions",
                                  stream=False, requested_model="sonder")
        with runtime.activate(turn):
            yield sink
    finally:
        provider_attempts.clear_provider_attempt_observer(runtime)


def test_a3_busy_retry_is_reported_once_when_it_is_sent(busy_retry_telemetry):
    sink = busy_retry_telemetry
    fake, token = FakeInference(), _RetryToken()
    fake.chat = lambda url, *_: (
        _http_error(url, 503, "backend_unavailable", "read timed out")
        if len(fake.posts) == 1 else _chat("recovered")
    )
    response = _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"),
                                       _ctx(cancellation=token))
    assert response.text == "recovered" and len(fake.posts) == 2 and token.waits == [5]
    order = [(e.event_code, dict(e.fields).get("attempt")) for e in sink.events
             if e.event_code in ("route.selected", "retry.scheduled")]
    assert order == [("route.selected", 1), ("retry.scheduled", 2), ("route.selected", 2)]
    retry = next(dict(e.fields) for e in sink.events if e.event_code == "retry.scheduled")
    assert retry == {"scope": "provider", "attempt": 2, "provider": "sonder_inference",
                     "reason_code": "DEPENDENCY_UNAVAILABLE", "delay_ms": 5000}


def test_a3_busy_retry_cancelled_during_backoff_is_not_reported(busy_retry_telemetry):
    sink = busy_retry_telemetry

    class CancelDuringWait(_RetryToken):
        def wait(self, timeout):
            super().wait(timeout)
            self.cancelled = True
            return True

    fake = FakeInference(chat=lambda url, *_: _http_error(url, 503, "backend_unavailable", "read timed out"))
    with pytest.raises(Cancelled):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"),
                                _ctx(cancellation=CancelDuringWait()))
    assert len(fake.posts) == 1
    assert "route.selected" in [e.event_code for e in sink.events]
    assert "retry.scheduled" not in [e.event_code for e in sink.events]


def test_a3_partial_stream_is_never_replayed():
    from sonder_runtime.application.chat import stream_sink

    live = stream_sink.LiveTurnStream(lambda text: True)
    fake, token = FakeInference(), _RetryToken()

    def chat(url, *_):
        live.emit("partial")
        return _http_error(url, 503, "backend_unavailable", "read timed out")

    fake.chat = chat
    with stream_sink.armed(live), stream_sink.claimed_for_call(), pytest.raises(DependencyUnavailable):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx(cancellation=token))
    assert len(fake.posts) == 1 and token.waits == []


@pytest.mark.parametrize("source,session,priority,agent", [
    ("http", "chat-1", "interactive", None),
    ("repl", "chat-1", "interactive", None),
    ("worker", "agent-run-1", "subagent", "agent-run-1"),
    ("system", "maintenance-1", "background", None),
])
def test_a3_cache_key_is_stable_per_run_and_headers_describe_work(source, session, priority, agent):
    from sonder_runtime.application.context import bind_operation_context

    fake, gateway = FakeInference(), None
    gateway = _gateway(fake)
    for run in (session, session + "-next"):
        ambient = local_owner_context(correlation_id="outer", source=source, session_id=run)
        with bind_operation_context(ambient):
            for turn in range(3):
                gateway.generate(ModelRequest(prompt="x", tier="fast"),
                                 _ctx(correlation="turn-%d" % turn, source=source))
    keys = [p[1].get("prompt_cache_key") for p in fake.posts]
    assert keys[:3] == [session] * 3
    assert keys[3:] == [session + "-next"] * 3
    assert fake.posts[0][2]["X-Sonder-Priority"] == priority
    assert fake.posts[0][2].get("X-Sonder-Agent-Id") == agent
    assert fake.posts[0][2]["X-Sonder-Run-Id"] == "turn-0"


def test_a3_missing_session_does_not_use_per_call_correlation_as_cache_key():
    fake = FakeInference()
    _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert "prompt_cache_key" not in fake.posts[0][1]
    assert "X-Sonder-Agent-Id" not in fake.posts[0][2]


def test_a3_reasoning_budget_and_sampling_reach_request_body():
    health = _health()
    health["sonder"] = {"features": ["thinking", "reasoning_budget"]}
    fake = FakeInference(health=health)
    options = {"think": False, "reasoning_budget_tokens": 256,
               "reasoning_budget_message": "Answer now", "top_p": 0.95,
               "top_k": 20, "min_p": 0.0, "repeat_penalty": 1.1, "seed": 42}
    _gateway(fake).generate(ModelRequest(prompt="x", tier="fast", options=options), _ctx())
    body = fake.posts[0][1]
    assert body["chat_template_kwargs"]["enable_thinking"] is False
    for key, value in options.items():
        if key != "think":
            assert body[key] == value


def test_empty_length_without_explicit_thinking_retries_once_with_thinking_off():
    first = _chat("")
    first["choices"][0]["finish_reason"] = "length"
    responses = iter((first, _chat("OK")))
    fake = FakeInference(chat=lambda *_: next(responses))
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        env={"SONDER_INFERENCE_THINKING": "on"},
    )

    response = gateway.generate(ModelRequest(prompt="Reply OK", tier="general"), _ctx())

    assert response.text == "OK"
    assert len(fake.posts) == 2
    assert fake.posts[0][1]["messages"] == fake.posts[1][1]["messages"]
    assert fake.posts[1][1]["chat_template_kwargs"]["enable_thinking"] is False
    assert fake.posts[1][1]["stream"] is False
    assert gateway.last_response_meta["empty_length_recovered"] is True


def test_empty_length_retry_is_sent_under_the_pinned_trust_anchor(tmp_path):
    # A private worker's ca_bundle is its only trust anchor; the non-thinking
    # repair POST must be sent inside the same trust_scope as the first one.
    ca_bundle = str(tmp_path / "worker-ca.pem")
    first = _chat("")
    first["choices"][0]["finish_reason"] = "length"
    responses = iter((first, _chat("OK")))
    anchors = []

    def chat(*_args):
        anchors.append(getattr(gateway_module._TRUST, "ca_bundle", ""))
        return next(responses)

    fake = FakeInference(chat=chat)
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(ca_bundle=ca_bundle), transport=fake.post,
        get_transport=fake.get, env={"SONDER_INFERENCE_THINKING": "on"},
    )

    response = gateway.generate(ModelRequest(prompt="Reply OK", tier="general"), _ctx())

    assert response.text == "OK"
    assert anchors == [ca_bundle, ca_bundle]
    assert getattr(gateway_module._TRUST, "ca_bundle", "") == ""


@pytest.mark.parametrize("think", [True, False])
def test_empty_length_with_explicit_thinking_choice_is_not_replayed(think):
    first = _chat("")
    first["choices"][0]["finish_reason"] = "length"
    fake = FakeInference(chat=lambda *_: first)
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        env={"SONDER_INFERENCE_THINKING": "on"},
    )

    with pytest.raises(ModelCallError, match="done_reason"):
        gateway.generate(ModelRequest(prompt="Reply OK", tier="general",
                                      options={"think": think}), _ctx())

    assert len(fake.posts) == 1


def test_empty_length_repair_is_bounded_when_second_response_is_empty():
    empty = _chat("")
    empty["choices"][0]["finish_reason"] = "length"
    fake = FakeInference(chat=lambda *_: empty)
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        env={"SONDER_INFERENCE_THINKING": "on"},
    )

    with pytest.raises(ModelCallError, match="done_reason"):
        gateway.generate(ModelRequest(prompt="Reply OK", tier="general"), _ctx())

    assert len(fake.posts) == 2


@pytest.mark.parametrize("location", ["nested", "cached_tokens", "missing"])
def test_a3_timings_finish_reason_and_activity_are_reported(location, monkeypatch):
    from sonder_runtime.adapters.observability import activity_tracker
    from sonder_runtime.application.ports.model_gateway import ModelResponse

    data = _chat()
    data.pop("timings")
    expected = {"cache_n": 3, "prompt_n": 4, "predicted_n": 6,
                "queue_ms": 12.5, "draft_n": 8, "draft_n_accepted": 5}
    if location == "nested":
        data["usage"]["sonder"] = {"timings": {**expected, "secret": "never copy"}}
    elif location == "cached_tokens":
        data["usage"]["prompt_tokens_details"] = {"cached_tokens": 0}
        expected = {"cache_n": 0}
    else:
        expected = None
    data["choices"][0]["finish_reason"] = "length"
    events = []
    monkeypatch.setattr(activity_tracker, "record_event", lambda kind, **fields: events.append((kind, fields)))
    gateway = _gateway(FakeInference(chat=lambda *_: data))
    response = gateway.generate(ModelRequest(prompt="private prompt", tier="fast"), _ctx())
    assert isinstance(response, ModelResponse)
    assert response.timings == expected
    assert response.finish_reason == "length"
    assert gateway.last_response_meta["finish_reason"] == "length"
    assert gateway.last_response_meta.get("timings") == expected
    assert events[-1][1]["finish_reason"] == "length"
    assert events[-1][1].get("timings") == expected
    assert "private prompt" not in repr(events) and "never copy" not in repr(events)


@pytest.mark.parametrize("correlation", ["standalone-012345", "repl-work-012345"])
def test_a3_explicit_agent_run_correlations_are_stable_keys(correlation):
    fake = FakeInference()
    gateway = _gateway(fake)
    for _ in range(3):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx(correlation=correlation, source="repl"))
    assert [p[1].get("prompt_cache_key") for p in fake.posts] == [correlation] * 3
    assert fake.posts[0][2]["X-Sonder-Agent-Id"] == correlation
    assert fake.posts[0][2]["X-Sonder-Priority"] == "subagent"


def test_a3_read_timeout_beyond_display_limit_and_lowercase_retry_header():
    fake, token = FakeInference(), _RetryToken()

    def chat(url, *_):
        error = _http_error(url, 503, "backend_unavailable", "x" * 250 + " read timed out")
        error.headers["retry-after"] = "0"
        return error

    fake.chat = chat
    with pytest.raises(DependencyUnavailable) as caught:
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx(cancellation=token))
    assert getattr(caught.value, "kind", None) == "busy_timeout"
    assert len(fake.posts) == 2 and token.waits == [0]


@pytest.mark.parametrize("value", [True, -1, "2", float("nan"), float("inf")])
def test_a3_invalid_optional_timings_do_not_become_measurements(value):
    data = _chat()
    data["timings"] = {}
    data["usage"]["sonder"] = {"timings": {key: value for key in
        ("cache_n", "prompt_n", "predicted_n", "queue_ms", "draft_n", "draft_n_accepted")}}
    response = _gateway(FakeInference(chat=lambda *_: data)).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert response.timings is None


@pytest.mark.parametrize("failure", ["auth", "version", "starting", "refused"])
def test_a3_good_cache_never_masks_definitive_health_failure(failure):
    clock, fake = Clock(), FakeInference()
    gateway = _gateway(fake, clock=clock)
    gateway.health()
    clock.now += 6
    if failure == "auth":
        fake.health, fake.health_status = {"error": {"code": "unauthorized"}}, 401
    elif failure == "version":
        fake.health = _health(api_version=2)
    elif failure == "starting":
        fake.health, fake.health_status = _health("starting"), 503
    else:
        fake.get_error = ConnectionRefusedError()
    with pytest.raises((Forbidden, DependencyUnavailable)):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert fake.posts == []
    assert len(fake.gets) == 2


def test_a3_busy_retry_obeys_cancellation_and_short_deadline():
    from sonder_runtime.domain.common.errors import Cancelled

    class CancelDuringWait(_RetryToken):
        def wait(self, timeout):
            super().wait(timeout)
            self.cancelled = True
            return True

    for token, timeout, expected in [(_RetryToken(), 0.1, DependencyUnavailable),
                                     (CancelDuringWait(), 30, Cancelled)]:
        fake = FakeInference(chat=lambda url, *_: _http_error(url, 503, "backend_unavailable", "read timed out"))
        with pytest.raises(expected):
            _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"),
                                    _ctx(cancellation=token, timeout=timeout))
        assert len(fake.posts) == 1


def test_a3_response_meta_does_not_leak_previous_success():
    fake = FakeInference()
    gateway = _gateway(fake)
    gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert gateway.last_response_meta["finish_reason"] == "stop"
    fake.chat = lambda *_: TimeoutError()
    with pytest.raises(DeadlineExceeded):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert gateway.last_response_meta == {}


def test_a3_ambient_session_never_crosses_principal_boundary():
    from dataclasses import replace
    from sonder_runtime.application.context import bind_operation_context

    ambient = replace(_ctx(source="worker"), session_id="another-principal", principal_id="other")
    fake = FakeInference()
    with bind_operation_context(ambient):
        _gateway(fake).generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert "prompt_cache_key" not in fake.posts[0][1]
    assert "X-Sonder-Agent-Id" not in fake.posts[0][2]


@pytest.mark.parametrize("name,value", [
    ("SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS", "0"),
    ("SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS", "nan"),
    ("SONDER_INFERENCE_HEALTH_TIMEOUT_SECONDS", "inf"),
    ("SONDER_INFERENCE_HEALTH_STALE_SECONDS", "-1"),
    ("SONDER_INFERENCE_HEALTH_STALE_SECONDS", "inf"),
])
def test_a3_invalid_health_configuration_fails_closed(name, value):
    with pytest.raises(InvalidInput):
        config_from_env({name: value})


def test_a3_busy_status_does_not_add_an_identity_probe():
    clock, fake = Clock(), FakeInference()
    gateway = _gateway(fake, clock=clock)
    gateway.health()
    clock.now += 6
    fake.get_error = TimeoutError("busy")
    status = gateway.provider_status()["sonder_inference"]
    assert status["busy"] is True
    assert len(fake.gets) == 2
    assert all("/identity" not in item[0] for item in fake.gets)


def test_a3_doctor_and_preflight_surface_busy(monkeypatch):
    import sonder_doctor
    from sonder_runtime.adapters import preflight
    from sonder_runtime.adapters.inference import sonder_inference_gateway as module

    clock, fake = Clock(), FakeInference()
    gateway = _gateway(fake, clock=clock)
    gateway.health()
    clock.now += 6
    fake.get_error = TimeoutError("busy")
    env = {"SONDER_MODEL_BACKEND": "sonder-inference", "SONDER_EMBEDDING_PROVIDER": "sonder-inference"}
    doctor = sonder_doctor._check_sonder_inference(env=env, gateway=gateway)
    assert doctor["status"] == "ok" and "busy" in doctor["detail"]
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(module, "SonderInferenceGateway", lambda: gateway)
    check = preflight._sonder_inference_result()
    assert check.ok and "busy" in check.detail


def test_a3_busy_timeout_never_falls_back_to_ollama():
    from sonder_runtime.adapters.provider_dispatch.fallback import PreSendFallbackGateway

    class Tripwire:
        def generate(self, *_):
            pytest.fail("busy inference must never send a request to Ollama/127.0.0.1:11434")

    fake = FakeInference(chat=lambda url, *_: _http_error(url, 503, "backend_unavailable", "read timed out"))
    gateway = PreSendFallbackGateway(_gateway(fake), fallback=Tripwire())
    with pytest.raises(DependencyUnavailable, match="busy_timeout"):
        gateway.generate(ModelRequest(prompt="x", tier="fast"), _ctx(cancellation=_RetryToken()))
    assert len(fake.posts) == 2


def test_a3_activity_detailed_feed_preserves_content_free_measurements():
    from sonder_runtime.adapters.observability import activity_tracker

    with activity_tracker.response_span("a3-test") as span:
        _gateway(FakeInference()).generate(ModelRequest(prompt="never publish this", tier="fast"), _ctx())
        public = activity_tracker.public_response(span, include_detail=True)
        event = next(e for e in public["events"] if e["kind"] == "inference_outcome")
        summary = json.loads(event["summary"])
        assert summary["finish_reason"] == "stop"
        assert summary["timings"] == {"prompt_n": 4, "predicted_n": 6}
        assert "never publish this" not in repr(public)


# -- inflight slots and cancellation (queue, abort on cancel) ---------------


def test_single_endpoint_honors_max_inflight_queue():
    import time as _time

    active = 0
    peak = 0
    lock = threading.Lock()

    def slow_chat(url, payload, headers):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        _time.sleep(0.03)
        with lock:
            active -= 1
        return _chat("hello")

    fake = FakeInference(chat=slow_chat)
    gw = _gateway(fake, config_from_env({"SONDER_INFERENCE_MAX_INFLIGHT": "1"}))
    errors = []

    def run(idx):
        try:
            gw.generate(ModelRequest(prompt=f"p{idx}", tier="fast"), _ctx())
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == []
    assert peak == 1
    assert len(fake.posts) == 4
    assert gw._local_inflight == 0


def test_single_endpoint_queue_admits_up_to_max_inflight_at_once():
    barrier = threading.Barrier(2, timeout=10)

    def wait_for_peer(url, payload, headers):
        barrier.wait()  # both requests are in flight at the same time
        return _chat("hello")

    fake = FakeInference(chat=wait_for_peer)
    gw = _gateway(fake, config_from_env({"SONDER_INFERENCE_MAX_INFLIGHT": "2"}))
    errors = []

    def run(idx):
        try:
            gw.generate(ModelRequest(prompt=f"p{idx}", tier="fast"), _ctx())
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert errors == []
    assert len(fake.posts) == 2


def test_queued_caller_is_cancelled_without_being_sent():
    entered = threading.Event()
    release = threading.Event()

    def hold(url, payload, headers):
        entered.set()
        release.wait(5)
        return _chat("hello")

    fake = FakeInference(chat=hold)
    gw = _gateway(fake, config_from_env({"SONDER_INFERENCE_MAX_INFLIGHT": "1"}))
    holder = threading.Thread(
        target=lambda: gw.generate(ModelRequest(prompt="hold", tier="fast"), _ctx()),
    )
    holder.start()
    try:
        assert entered.wait(5)
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        with pytest.raises(Cancelled):
            gw.generate(
                ModelRequest(prompt="queued", tier="fast", options={"cancel_token": cancel}),
                _ctx(),
            )
        assert len(fake.posts) == 1  # the queued caller never reached the transport
    finally:
        release.set()
        holder.join(5)
    assert gw._local_inflight == 0


def test_cancel_token_option_is_folded_into_the_context_and_never_sent():
    fake = FakeInference()
    gw = _gateway(fake)
    gw.generate(
        ModelRequest(prompt="x", tier="fast",
                     options={"cancel_token": threading.Event(), "cancel_event": threading.Event()}),
        _ctx(),
    )
    payload = fake.posts[0][1]
    assert "cancel_token" not in payload and "cancel_event" not in payload


def test_already_cancelled_request_is_never_sent():
    fake = FakeInference()
    gw = _gateway(fake)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(Cancelled):
        gw.generate(ModelRequest(prompt="x", tier="fast", options={"cancel_token": cancel}), _ctx())
    assert fake.posts == []


def test_exchange_refuses_to_send_inside_a_cancelled_scope():
    calls = []

    class Token:
        @property
        def cancelled(self):
            calls.append(1)
            return True

    with gateway_module._cancellation_scope(Token()):
        with pytest.raises(Cancelled):
            # Port 9 on loopback: never contacted, the check comes first.
            gateway_module._exchange("GET", "http://127.0.0.1:9/x", {}, None, 5.0, 1024)
    assert calls


class _SlowServer:
    """Loopback server whose chat completion blocks until released."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps(_health()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                outer.entered.set()
                outer.release.wait(10.0)
                try:
                    body = json.dumps(_chat("late")).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def _cancel_mid_call(request, context_cancellation=None, trigger=None):
    import time as _time

    with _SlowServer() as server:
        gw = SonderInferenceGateway(SonderInferenceConfig(base_url=server.base_url, timeout_seconds=30.0))
        box: list[BaseException] = []

        def call():
            try:
                gw.generate(request, _ctx(timeout=30.0, cancellation=context_cancellation))
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
                box.append(exc)

        thread = threading.Thread(target=call)
        thread.start()
        assert server.entered.wait(5.0)
        started = _time.monotonic()
        trigger()
        thread.join(5.0)
        elapsed = _time.monotonic() - started
        server.release.set()
        assert not thread.is_alive()
        return box, elapsed


def test_cancel_token_aborts_active_http_exchange_promptly():
    cancel = threading.Event()
    box, elapsed = _cancel_mid_call(
        ModelRequest(prompt="slow", tier="fast", options={"cancel_token": cancel}),
        trigger=cancel.set,
    )
    assert elapsed < 3.0
    assert box and isinstance(box[0], Cancelled)


def test_operation_cancellation_aborts_active_http_exchange_promptly():
    class Token:
        def __init__(self):
            self.flag = False

        @property
        def cancelled(self):
            return self.flag

        def wait(self, timeout=None):
            return self.flag

    token = Token()
    box, elapsed = _cancel_mid_call(
        ModelRequest(prompt="slow", tier="fast"),
        context_cancellation=token,
        trigger=lambda: setattr(token, "flag", True),
    )
    assert elapsed < 3.0  # a non-Event token is read twice a second
    assert box and isinstance(box[0], Cancelled)


def test_exchange_watcher_sees_a_fleet_worker_cancel_bound_on_the_caller_thread(monkeypatch):
    """A fleet worker's cancel_check reads its agent binding; the watcher thread must see it.

    Fleet workers pass ``master_orchestrator.current_worker_cancel_requested``
    wrapped in ``BridgeCancellation``.  The watcher runs on its own thread, so a
    binding visible only to the caller thread would never abort the call.
    """
    import time as _time

    import master_orchestrator as mo
    from sonder_runtime.adapters import legacy_chat_bridge

    cancelled = threading.Event()
    monkeypatch.setattr(mo, "cancel_requested",
                        lambda agent_id: agent_id == "agent-under-test" and cancelled.is_set())
    left, right = socket.socketpair()
    try:
        with mo._bind_worker_agent("agent-under-test"):
            token = legacy_chat_bridge.BridgeCancellation(mo.current_worker_cancel_requested)
            with gateway_module._cancellation_scope(token), \
                    gateway_module._ExchangeBudget(30.0) as budget:
                budget.attach(left)
                assert token.cancelled is False and budget.aborted is False
                cancelled.set()
                deadline = _time.monotonic() + 3.0
                while not budget.aborted and _time.monotonic() < deadline:
                    _time.sleep(0.02)
                assert budget.aborted, "the watcher never saw the caller thread's cancellation"
    finally:
        right.close()
        left.close()


def test_exchange_watcher_polls_a_store_backed_cancel_check_sparingly():
    """A cancel check that is not an Event (a fleet-store read) is not polled every 50 ms."""
    import time as _time

    calls = []

    def check():
        calls.append(_time.monotonic())
        return False

    with gateway_module._ExchangeBudget(30.0, cancellation=check):
        _time.sleep(1.2)
    assert 1 <= len(calls) <= 5, "polled %d times in 1.2 s" % len(calls)


def test_exchange_watcher_polls_an_event_token_promptly():
    import time as _time

    event = threading.Event()
    left, right = socket.socketpair()
    try:
        with gateway_module._ExchangeBudget(30.0, cancellation=event) as budget:
            budget.attach(left)
            started = _time.monotonic()
            event.set()
            while not budget.aborted and _time.monotonic() - started < 2.0:
                _time.sleep(0.005)
            assert budget.aborted and _time.monotonic() - started < 0.5
    finally:
        right.close()
        left.close()


def test_composite_with_event_notices_the_event_promptly():
    """An Event inside a composite with a slow check token is read at the Event's rate."""
    import time as _time

    event = threading.Event()
    composite = gateway_module._CompositeCancellation(lambda: False, event)
    with gateway_module._ExchangeBudget(30.0, cancellation=composite) as budget:
        started = _time.monotonic()
        event.set()
        while not budget.aborted and _time.monotonic() - started < 2.0:
            _time.sleep(0.005)
        assert budget.aborted and _time.monotonic() - started < 0.4


def test_composite_does_not_poll_its_slow_check_at_the_fast_rate():
    import time as _time

    calls = []

    def check():
        calls.append(_time.monotonic())
        return False

    composite = gateway_module._CompositeCancellation(check, threading.Event())
    with gateway_module._ExchangeBudget(30.0, cancellation=composite):
        _time.sleep(1.2)
    assert 1 <= len(calls) <= 5, "slow check polled %d times in 1.2 s" % len(calls)


def test_watcher_survives_a_raising_cancel_check_and_logs_once(caplog, monkeypatch):
    import time as _time

    from sonder_runtime.adapters.inference import exchange_transport

    state = {"calls": 0, "cancel": False}

    def check():
        state["calls"] += 1
        if state["cancel"]:
            return True
        raise RuntimeError("database is locked")

    monkeypatch.setattr(exchange_transport, "_WATCH_RETRY_SECONDS", (0.01, 0.02))
    with caplog.at_level(logging.WARNING, logger=exchange_transport.logger.name):
        with gateway_module._ExchangeBudget(30.0, cancellation=check) as budget:
            deadline = _time.monotonic() + 3.0
            while state["calls"] < 4 and _time.monotonic() < deadline:
                _time.sleep(0.01)
            assert state["calls"] >= 4, "the watcher died after the first failure"
            assert not budget.aborted
            state["cancel"] = True
            deadline = _time.monotonic() + 3.0
            while not budget.aborted and _time.monotonic() < deadline:
                _time.sleep(0.01)
            assert budget.aborted, "the watcher did not recover and see the cancel"
    locked = [r for r in caplog.records if "database is locked" in r.getMessage()]
    assert len(locked) == 1


def test_a_token_whose_cancelled_is_a_method_is_called_not_truth_tested():
    from concurrent.futures import Future

    pending = Future()
    assert gateway_module._is_cancelled(pending) is False
    pending.cancel()
    assert gateway_module._is_cancelled(pending) is True


def test_overloaded_is_capacity_and_never_unreachable():
    def overloaded(url, payload, headers):
        return urllib.error.HTTPError(
            url, 503, "overloaded", {}, io.BytesIO(b'{"error":{"code":"overloaded"}}'),
        )

    gw = _gateway(FakeInference(chat=overloaded))
    with pytest.raises(gateway_module.SonderInferenceOverloaded) as caught:
        gw.generate(ModelRequest(prompt="x", tier="fast"), _ctx())
    assert isinstance(caught.value, CapacityExceeded)
    assert not isinstance(caught.value, SonderInferenceUnreachable)


def test_response_format_capability_gating_and_forwarding():
    from sonder_runtime.application.chat import provider_bridge as bridge

    # Unadvertised -> refused before any POST
    plain_fake = FakeInference(health=_health())
    with pytest.raises(bridge.UnsupportedProviderFeature, match="structured_output"):
        _gateway(plain_fake).generate(
            ModelRequest(
                prompt="emit json",
                tier="fast",
                options={"response_format": {"type": "json_object"}},
            ),
            _ctx(),
        )
    assert plain_fake.posts == []

    # Advertised -> normalized & forwarded to /v1/chat/completions
    health = _health()
    health["backends"] = [{
        "name": "mock",
        "available": True,
        "capabilities": ["chat", "structured_output"],
    }]
    capable_fake = FakeInference(health=health)
    schema_fmt = {
        "type": "json_schema",
        "json_schema": {
            "name": "summary",
            "strict": True,
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        },
    }
    resp = _gateway(capable_fake).generate(
        ModelRequest(prompt="emit json", tier="fast", options={"response_format": schema_fmt}),
        _ctx(),
    )
    assert resp.text == "hello"
    assert capable_fake.posts[0][1]["response_format"] == schema_fmt


def test_logprobs_capability_gating_forwarding_and_validation():
    from sonder_runtime.application.chat import provider_bridge as bridge

    plain_fake = FakeInference(health=_health())
    with pytest.raises(bridge.UnsupportedProviderFeature, match="logprobs"):
        _gateway(plain_fake).generate(
            ModelRequest(prompt="hi", tier="fast", options={"logprobs": True, "top_logprobs": 2}),
            _ctx(),
        )
    assert plain_fake.posts == []

    health = _health()
    health["sonder"] = {"api_version": 1, "features": ["logprobs"]}
    expected_lp = {
        "content": [
            {
                "token": "hello",
                "logprob": -0.05,
                "bytes": [104, 101, 108, 108, 111],
                "top_logprobs": [{"token": "hello", "logprob": -0.05}],
            }
        ]
    }

    def chat_with_lp(url, payload, headers):
        doc = _chat("hello")
        doc["choices"][0]["logprobs"] = expected_lp
        return doc

    gw = _gateway(FakeInference(health=health, chat=chat_with_lp))
    resp = gw.generate(
        ModelRequest(prompt="hi", tier="fast", options={"logprobs": True, "top_logprobs": 2}),
        _ctx(),
    )
    assert resp.logprobs == expected_lp
    assert gw.last_response_meta["logprobs_tokens"] == 1
    assert "hello" not in json.dumps(gw.last_response_meta)

    def chat_bad_lp(url, payload, headers):
        doc = _chat("hello")
        doc["choices"][0]["logprobs"] = {"content": [{"token": 123, "logprob": "bad"}]}
        return doc

    with pytest.raises(DependencyUnavailable, match="logprobs"):
        _gateway(FakeInference(health=health, chat=chat_bad_lp)).generate(
            ModelRequest(prompt="hi", tier="fast", options={"logprobs": True}),
            _ctx(),
        )


def test_embeddings_capability_gated_post_and_index_alignment():
    # Pre-I/O input validation
    empty_fake = FakeInference()
    for bad_inputs in ([], [123], ["x"] * 257):
        with pytest.raises(InvalidInput):
            _gateway(empty_fake).embed(bad_inputs, _ctx())
    assert empty_fake.gets == [] and empty_fake.posts == []

    # Health does not advertise embeddings -> refused with SI config hint, 0 POSTs
    plain = FakeInference(health=_health())
    with pytest.raises(DependencyUnavailable, match="configure an embedding model on Sonder Inference"):
        _gateway(plain).embed(["alpha"], _ctx())
    assert plain.posts == []

    # Health advertises embeddings -> /v1/embeddings POST & index ordering
    health = _health(models=("bge-small",))
    health["backends"] = [{
        "name": "mock",
        "available": True,
        "capabilities": ["chat", "embeddings"],
    }]

    def embed_handler(url, payload, headers):
        assert url.endswith("/v1/embeddings")
        assert payload == {"model": "mock", "input": ["alpha", "beta"]}
        return {
            "object": "list",
            "model": "bge-small",
            "data": [
                {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
                {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
            ],
            "usage": {"prompt_tokens": 2, "total_tokens": 2},
            "sonder": {"api_version": 1, "request_id": "emb-1"},
        }

    gw = _gateway(FakeInference(health=health, chat=embed_handler), model="mock")
    assert gw.capabilities == frozenset({"chat", "fixed-endpoint"})
    vectors = gw.embed(["alpha", "beta"], _ctx())
    assert [(item.vector, item.model) for item in vectors] == [
        ((0.1, 0.2), "bge-small"),
        ((0.3, 0.4), "bge-small"),
    ]
    assert "embeddings" in gw.capabilities
    assert "embeddings" in gw.provider_status()["sonder_inference"]["capabilities"]


def test_top_k_option_reaches_the_wire_body_only_when_set():
    fake = FakeInference()
    gateway = _gateway(fake, model="default")
    gateway.generate(ModelRequest(prompt="hi", tier="general", options={"top_k": 25}), _ctx())
    gateway.generate(ModelRequest(prompt="hi", tier="general", options={"top_k": None}), _ctx())
    gateway.generate(ModelRequest(prompt="hi", tier="general", options={}), _ctx())
    bodies = [post[1] for post in fake.posts]
    assert bodies[0]["top_k"] == 25 and type(bodies[0]["top_k"]) is int
    assert "top_k" not in bodies[1]
    assert "top_k" not in bodies[2]


# -- Ollama-style ids never reach SI -----------------------------------------


def _select(gateway, model=None, tier="fast"):
    options = {} if model is None else {"model": model}
    request = ModelRequest(prompt="hi", tier=tier, options=options)
    return gateway.select_model(request, gateway.settings())


@pytest.mark.parametrize("alias", ["sonder:latest", "sonder", "SONDER:Latest"])
def test_stable_alias_is_not_explicit_and_uses_tier_then_default(alias, monkeypatch):
    monkeypatch.setattr(gateway_module, "configured_stable_alias", lambda: "sonder:latest")
    gateway = _gateway(FakeInference(), model="general-m", tier_models={"fast": "fast-m"})

    assert _select(gateway, alias, tier="fast") == "fast-m"
    assert _select(gateway, alias, tier="general") == "general-m"


def test_configured_stable_alias_follows_the_config(monkeypatch):
    monkeypatch.setattr(gateway_module, "configured_stable_alias", lambda: "house:latest")
    gateway = _gateway(FakeInference(), model="general-m", tier_models={"fast": "fast-m"})

    assert _select(gateway, "house", tier="fast") == "fast-m"
    assert _select(gateway, "sonder:latest", tier="fast") == "sonder"


def test_explicit_latest_maps_to_the_served_bare_id():
    fake = FakeInference(health=_health(models=("x", "other")))
    gateway = _gateway(fake, model="general-m")
    gateway.health()

    assert _select(gateway, "x:latest") == "x"


def test_explicit_latest_is_kept_when_that_exact_id_is_served():
    fake = FakeInference(health=_health(models=("x:latest", "x")))
    gateway = _gateway(fake, model="general-m")
    gateway.health()

    assert _select(gateway, "x:latest") == "x:latest"


def test_explicit_latest_without_a_snapshot_is_stripped():
    gateway = _gateway(FakeInference(), model="general-m")

    assert _select(gateway, "x:latest") == "x"


def test_plain_explicit_id_is_unchanged_and_still_validated():
    gateway = _gateway(FakeInference(), model="general-m")

    assert _select(gateway, "qwen3:14b") == "qwen3:14b"
    assert _select(gateway, "/models/some_model.gguf") == "/models/some_model.gguf"
    with pytest.raises(InvalidInput):
        _select(gateway, "bad id")


def test_operation_model_strips_latest_for_explicit_embedding_ids():
    settings = SonderInferenceConfig(model="general-m")
    resolve = SonderInferenceGateway._resolve_operation_model

    assert resolve(settings, "nomic-embed-text:latest", tier="embedding",
                   configured="", operation="embed") == "nomic-embed-text"
    assert resolve(settings, "nomic-embed-text", tier="embedding",
                   configured="", operation="embed") == "nomic-embed-text"


def test_observe_identity_cold_read_delay_after_capability_health_resolves_cleanly(monkeypatch):
    import time as time_mod

    monkeypatch.setattr(gateway_module, "HEALTH_PROBE_TIMEOUT_SECONDS", 0.15)
    identity_doc = {
        "schema": "sonder.inference.identity/1",
        "model": "orrery-zero-1b-stage2-f16.gguf",
        "synthetic": False,
        "backend_identity": {
            **IDENTITY,
            "backend": "llamacpp",
            "model": "orrery-zero-1b-stage2-f16.gguf",
            "quantization": "F16",
            "context_tokens": 8192,
        },
        "reason": None,
    }
    health_doc = _health(models=("orrery-zero-1b-stage2-f16.gguf",))
    counts = {"health": 0, "identity": 0}

    class ColdIdentityHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: ANN001
            return

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/v1/sonder/health"):
                counts["health"] += 1
                raw = json.dumps(health_doc).encode("utf-8")
                self.send_response(200)
            elif self.path.startswith("/v1/sonder/identity"):
                counts["identity"] += 1
                if counts["identity"] == 1:
                    # Cold GGUF SHA-256 + DXGI inventory exceeds health_timeout_seconds (0.15s).
                    time_mod.sleep(0.35)
                raw = json.dumps(identity_doc).encode("utf-8")
                self.send_response(200)
            else:
                raw = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ColdIdentityHandler)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    try:
        cfg = SonderInferenceConfig(
            base_url="http://127.0.0.1:%d" % port,
            model="orrery-zero-1b-stage2-f16.gguf",
            health_timeout_seconds=0.15,
            timeout_seconds=2.0,
        )
        gw = SonderInferenceGateway(cfg)
        assert gw.capability_health().healthy is True
        resolved = gw.backend_identity()
        assert resolved == BackendIdentity.from_dict(identity_doc["backend_identity"])
        # Cached within health TTL: immediate warm call makes no second HTTP GET.
        before = counts["identity"]
        assert gw.observe_identity().identity == resolved
        assert counts["identity"] == before
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Cold first-call read timeout followed by fast warm retry also resolves cleanly,
    # both after capability_health() and on a direct cold observe_identity() call.
    def _assert_cold_retry_resolves(warm_health_first: bool) -> None:
        attempts = {"identity": 0, "health": 0}

        def flaky_cold_get(url, headers, timeout):
            if "/v1/sonder/health" in url:
                attempts["health"] += 1
                return 200, json.dumps(health_doc).encode("utf-8")
            if "/v1/sonder/identity" in url:
                attempts["identity"] += 1
                if attempts["identity"] == 1:
                    raise socket.timeout("cold identity probe timed out")
                return 200, json.dumps(identity_doc).encode("utf-8")
            return 404, b"{}"

        gw_retry = SonderInferenceGateway(
            SonderInferenceConfig(
                model="orrery-zero-1b-stage2-f16.gguf",
                health_timeout_seconds=0.15,
                timeout_seconds=2.0,
            ),
            get_transport=flaky_cold_get,
        )
        if warm_health_first:
            assert gw_retry.capability_health().healthy is True
        obs = gw_retry.observe_identity("orrery-zero-1b-stage2-f16.gguf")
        assert obs.identity == BackendIdentity.from_dict(identity_doc["backend_identity"])
        assert attempts["identity"] == 2

    for warm_first in (True, False):
        _assert_cold_retry_resolves(warm_first)

    # A genuinely dead/stalled host still fails fast with DeadlineExceeded without retry loops.
    dead_calls = []

    def dead_get(url, headers, timeout):
        dead_calls.append((url, timeout))
        raise socket.timeout("dead host")

    gw_dead = SonderInferenceGateway(
        SonderInferenceConfig(health_timeout_seconds=0.15, timeout_seconds=2.0),
        get_transport=dead_get,
    )
    with pytest.raises(DeadlineExceeded):
        gw_dead.backend_identity()
    # Only 1 tight identity attempt + 1 bounded health probe; no cold retry when health fails.
    assert [u.rsplit("/", 1)[-1] for u, _ in dead_calls] == ["identity", "health"]
    assert all(t <= 0.15 for _, t in dead_calls)

    # connect_timeout_scope caps TCP connect timeout while preserving full socket read timeout.
    import http.client
    from sonder_runtime.adapters.inference.exchange_transport import (
        _BudgetedHTTPConnection,
        _ExchangeBudget,
        connect_timeout_scope,
    )

    observed_timeouts: list[tuple[str, float | None]] = []
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(1)
    try:
        with _ExchangeBudget(5.0) as budget, connect_timeout_scope(0.12):
            conn = _BudgetedHTTPConnection(
                "127.0.0.1", srv_sock.getsockname()[1], timeout=5.0, budget=budget,
            )
            orig_connect = http.client.HTTPConnection.connect

            def spy_connect(self_conn):
                observed_timeouts.append(("during_connect", self_conn.timeout))
                orig_connect(self_conn)

            monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)
            conn.connect()
            try:
                observed_timeouts.append(("after_connect_sock", conn.sock.gettimeout()))
            finally:
                conn.close()
    finally:
        srv_sock.close()
    assert observed_timeouts == [("during_connect", 0.12), ("after_connect_sock", 5.0)]


