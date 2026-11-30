"""Exact token counts from Sonder Inference ``/v1/tokenize`` in context-fit routing.

``context_fit_route.plan`` sizes a turn with characters / 4.  For a Sonder
Inference start tier whose window the estimate is near, it now asks the
endpoint for the model's own count.  These tests drive ``plan`` and
``si_tokenize.count_tokens`` through a real ``SonderInferenceGateway`` whose
POST seam is a fake, so consent, headers and error mapping are the production
code.
"""
from __future__ import annotations

import json
import socket
import urllib.error

import pytest

from sonder_runtime.adapters import runtime_policy
from sonder_runtime.adapters.inference import context_fit_route, si_tokenize
from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway_module
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.model_request_admission import (
    HostModelRequestAdmission,
    ModelRequestRateConfig,
)
from sonder_runtime.application import context as op_context
from sonder_runtime.application.routing import context_fit, tier_escalation
from sonder_runtime.application.routing import long_context_overflow as overflow

pytestmark = pytest.mark.live_token_count

ENV_NAMES = (
    "SONDER_LONG_CONTEXT_TIER", "SONDER_INFERENCE_TIER_MODELS", "SONDER_INFERENCE_MODEL",
    "SONDER_INFERENCE_BASE_URL", si_tokenize.ENV_SWITCH,
)
WINDOWS = {"code": 32768, "reasoning": 131072}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    si_tokenize.clear()
    yield
    si_tokenize.clear()


def _health(models=("m",), backend="mock"):
    return {
        "status": "ready", "api_version": 1, "version": "0.1.0", "commit": "x",
        "abi_version": 1, "instance_id": "t", "node_id": "h", "uptime_s": 1,
        "synthetic": False, "auth_required": False,
        "backends": [{"name": backend, "available": True, "capabilities": ["chat"]}],
        "models": [{"id": m, "backend": backend, "default": i == 0} for i, m in enumerate(models)],
        "telemetry": {"level": "standard", "subscribers": 0, "retained": 0,
                      "capacity": 8192, "emitted": 0, "dropped": 0},
    }


class FakeTokenize:
    """POST seam: answers ``/v1/tokenize`` with ``count`` ids, or raises ``failure``."""

    def __init__(self, count=0, *, failure=None, document=None, health=None):
        self.health = health
        self.gets: list[str] = []
        self.count = count
        self.failure = failure
        self.document = document
        self.posts: list[tuple[str, dict, dict]] = []

    def get(self, url, headers, timeout):
        self.gets.append(url)
        if "/v1/sonder/health" in url:
            document = self.health if self.health is not None else _health(
                models=("m", "dense-32k", "default"))
            return 200, json.dumps(document).encode()
        raise AssertionError(url)

    def post(self, url, payload, headers, timeout):
        self.posts.append((url, dict(payload), dict(headers)))
        assert timeout <= si_tokenize.TIMEOUT_SECONDS
        if self.failure is not None:
            raise self.failure
        if self.document is not None:
            return self.document
        return {"model": payload["model"], "tokens": list(range(self.count)), "count": self.count}


def _install(monkeypatch, fake):
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(), transport=fake.post, get_transport=fake.get,
        request_admission=HostModelRequestAdmission(),
    )
    monkeypatch.setattr(context_fit_route, "_tokenize_gateway", lambda: gateway)
    return gateway


class Host:
    def __init__(self, providers):
        self.TIERS = {"code": "dense-32k", "reasoning": "moe-128k"}
        self.providers = providers
        self._RUNTIME_POLICY = runtime_policy.default_policy(env={})
        self.metadata_calls: list[str] = []

    def _refresh_runtime_policy(self, create=True):
        return self._RUNTIME_POLICY

    def _bridge_provider_for_tier(self, tier, cloud=False):
        return None if cloud else self.providers.get(tier)

    def _model_context_metadata(self, model):
        self.metadata_calls.append(model)
        return None, None


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setenv("SONDER_LONG_CONTEXT_TIER", "reasoning")

    def fixed_window(host, tier, model, provider, *, pinned=False):
        return context_fit.TierWindow(
            tier, model, provider or "ollama", WINDOWS.get(tier), context_fit.SOURCE_PROFILE,
        )

    monkeypatch.setattr(context_fit_route, "tier_window", fixed_window)
    return Host({"code": "sonder_inference", "reasoning": "sonder_inference"})


def _plan():
    return tier_escalation.single(tier_escalation.Rung(tier="code", model="dense-32k"))


def _turn(chars):
    return [{"role": "user", "content": "x" * chars}]


def _estimate(chars):
    return overflow.estimate_prompt_tokens("hello", _turn(chars))


def _run(host, chars):
    plan = _plan()
    return plan, context_fit_route.plan(host, "hello", _turn(chars), plan)


def test_exact_count_avoids_a_reroute_the_estimate_would_make(host, monkeypatch):
    # 140_000 chars / 4 = 35k > 32768: the estimate alone reroutes to reasoning.
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "0")
    _plan_off, (_new, off_decision) = _run(host, 140_000)
    assert off_decision is not None and off_decision.switched
    monkeypatch.delenv(si_tokenize.ENV_SWITCH)

    fake = FakeTokenize(20_000)
    _install(monkeypatch, fake)
    plan, (result, decision) = _run(host, 140_000)
    assert decision is None and result is plan
    assert len(fake.posts) == 1
    url, payload, headers = fake.posts[0]
    assert url.endswith("/v1/tokenize")
    assert payload["content"].startswith("x" * 100) and payload["model"]
    assert headers["X-Sonder-Local-Only"] == "1"


def test_exact_count_catches_an_overflow_the_estimate_misses(host, monkeypatch):
    # 120_000 chars / 4 = 30k fits 32768 by estimate.
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "0")
    _p, (same, off_decision) = _run(host, 120_000)
    assert off_decision is None
    monkeypatch.delenv(si_tokenize.ENV_SWITCH)

    _install(monkeypatch, FakeTokenize(40_000))
    _plan_obj, (new_plan, decision) = _run(host, 120_000)
    assert decision is not None and decision.switched
    assert new_plan.start.tier == "reasoning"
    # exact count + per-message overhead (history message + prompt) + reply priming
    expected = 40_000 + 2 * context_fit_route.MESSAGE_OVERHEAD_TOKENS + context_fit_route.REPLY_PRIMING_TOKENS
    assert decision.estimated_tokens == expected


def test_overhead_can_tip_a_count_that_is_just_under_the_window(host, monkeypatch):
    _install(monkeypatch, FakeTokenize(32_768 - 5))
    _p, (_r, decision) = _run(host, 120_000)
    assert decision is not None and decision.switched


@pytest.mark.parametrize("failure", [
    urllib.error.HTTPError("http://x/v1/tokenize", 501, "no", {}, None),
    socket.timeout("timed out"),
    urllib.error.URLError(ConnectionRefusedError()),
    ValueError("boom"),
])
def test_failures_fall_back_to_the_estimate_and_never_raise(host, monkeypatch, failure):
    fake = FakeTokenize(failure=failure)
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "m", "hello world") is None
    si_tokenize.clear()
    plan, (result, decision) = _run(host, 140_000)
    # Same verdict as the estimate: a reroute to the long-context tier.
    assert decision is not None and decision.switched
    assert decision.estimated_tokens == _estimate(140_000) and len(fake.posts) >= 1


@pytest.mark.parametrize("document", [
    {"tokens": "not-a-list"}, {"count": 3}, {"tokens": None}, ["a"], "text",
])
def test_malformed_responses_give_none(monkeypatch, document):
    gateway = _install(monkeypatch, FakeTokenize(document=document))
    assert si_tokenize.count_tokens(gateway, "m", "hello") is None


def test_a_501_is_remembered_and_not_asked_again(monkeypatch):
    fake = FakeTokenize(failure=urllib.error.HTTPError("http://x", 501, "no", {}, None))
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "m", "one") is None
    assert si_tokenize.count_tokens(gateway, "m", "two") is None
    assert len(fake.posts) == 1


def test_cache_hit_makes_no_second_post(host, monkeypatch):
    fake = FakeTokenize(20_000)
    _install(monkeypatch, fake)
    _run(host, 140_000)
    _run(host, 140_000)
    assert len(fake.posts) == 1


def test_cache_is_bounded(monkeypatch):
    fake = FakeTokenize(3)
    gateway = _install(monkeypatch, fake)
    for index in range(si_tokenize.CACHE_ENTRIES + 10):
        assert si_tokenize.count_tokens(gateway, "m", "text %d" % index) == 3
    assert len(si_tokenize._cache) == si_tokenize.CACHE_ENTRIES


def test_oversized_text_is_never_sent(monkeypatch):
    fake = FakeTokenize(3)
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "m", "x" * (si_tokenize.MAX_TEXT_BYTES + 1)) is None
    assert fake.posts == []


def test_a_remote_endpoint_without_consent_is_never_called(monkeypatch):
    fake = FakeTokenize(3)
    config = SonderInferenceConfig(base_url="https://inference.example:8443")
    gateway = SonderInferenceGateway(
        config, transport=fake.post, get_transport=fake.get,
        request_admission=HostModelRequestAdmission(),
    )
    assert si_tokenize.count_tokens(gateway, "m", "hello") is None
    assert fake.posts == []


def test_remote_endpoint_is_refused_even_when_the_context_allows_cloud():
    fake = FakeTokenize(3)
    config = SonderInferenceConfig(base_url="https://inference.example:8443", api_key="k" * 24)
    gateway = SonderInferenceGateway(
        config, transport=fake.post, get_transport=fake.get,
        request_admission=HostModelRequestAdmission(),
        env={"SONDER_INFERENCE_ALLOW_REMOTE": "1"},
    )
    cloud = op_context.local_owner_context(
        correlation_id="turn-1", source="http", cloud_allowed=True,
    )
    with op_context.bind_operation_context(cloud):
        assert si_tokenize.count_tokens(gateway, "m", "hello") is None
    assert fake.posts == []


def test_cloud_named_model_gets_no_post(monkeypatch):
    fake = FakeTokenize(3, health=_health(models=("gpt-oss:120b-cloud",)))
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "gpt-oss:120b-cloud", "hello") is None
    assert fake.posts == []


def test_cloud_backend_on_a_loopback_endpoint_gets_no_post(monkeypatch):
    fake = FakeTokenize(3, health=_health(models=("big",), backend="ollama_cloud"))
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "big", "hello") is None
    assert fake.posts == []


def test_local_model_is_sent_local_only_even_if_the_context_allows_cloud(monkeypatch):
    fake = FakeTokenize(3)
    gateway = _install(monkeypatch, fake)
    cloud = op_context.local_owner_context(
        correlation_id="turn-1", source="http", cloud_allowed=True,
    )
    with op_context.bind_operation_context(cloud):
        assert si_tokenize.count_tokens(gateway, "m", "hello") == 3
    assert fake.posts[0][2]["X-Sonder-Local-Only"] == "1"


def test_a_down_endpoint_is_not_retried_for_a_while(monkeypatch):
    fake = FakeTokenize(failure=socket.timeout("timed out"))
    gateway = _install(monkeypatch, fake)
    assert si_tokenize.count_tokens(gateway, "m", "one") is None
    assert si_tokenize.count_tokens(gateway, "m", "two") is None
    assert len(fake.posts) == 1
    later = si_tokenize._clock() + si_tokenize.FAILURE_TTL_SECONDS + 1
    monkeypatch.setattr(si_tokenize, "_clock", lambda: later)
    assert si_tokenize.count_tokens(gateway, "m", "three") is None
    assert len(fake.posts) == 2


def test_tokenize_leaves_the_host_request_token_for_the_chat_call(monkeypatch, tmp_path):
    host = HostModelRequestAdmission(ModelRequestRateConfig(1, 60), db_path=tmp_path / "adm.db")
    monkeypatch.setattr(
        "sonder_runtime.adapters.inference.openai_compat_gateway.host_model_request_admission",
        lambda: host,
    )
    fake = FakeTokenize(3)
    monkeypatch.setattr(gateway_module, "direct_post_transport", fake.post)
    monkeypatch.setattr(gateway_module, "direct_get_transport", fake.get)
    monkeypatch.setattr(context_fit_route, "_tokenize_gateway_instance", None)
    gateway = context_fit_route._tokenize_gateway()
    assert gateway._request_admission.enabled is False
    assert si_tokenize.count_tokens(gateway, "m", "hello") == 3
    chat_call = host.try_acquire()
    assert chat_call is not None and chat_call.allowed


def test_counted_decision_says_counted(host, monkeypatch):
    _install(monkeypatch, FakeTokenize(40_000))
    _p, (_r, decision) = _run(host, 120_000)
    assert decision.counted is True
    rejected = context_fit.FitDecision(
        context_fit.STATUS_REJECTED, decision.start, 40_000, counted=True,
    )
    assert "(counted)" in rejected.error_text()
    assert "(estimated)" in context_fit.FitDecision(
        context_fit.STATUS_REJECTED, decision.start, 40_000,
    ).error_text()


def test_the_band_reaches_down_to_a_quarter_of_the_window(host, monkeypatch):
    # 40_000 chars is ~10k estimated tokens: above the 0.25x edge (8192) of a
    # 32768 window, so the count is requested (CJK text can be 3x the estimate).
    fake = FakeTokenize(31_000)
    _install(monkeypatch, fake)
    _p, (_r, decision) = _run(host, 40_000)
    assert len(fake.posts) == 1 and decision is None
    _p, (_r, none) = _run(host, 20_000)
    assert len(fake.posts) == 1 and none is None


def test_ollama_tier_never_calls_tokenize(host, monkeypatch):
    monkeypatch.setattr(
        context_fit_route, "_tokenize_gateway",
        lambda: pytest.fail("an Ollama tier keeps the estimate"),
    )
    host.providers = {}
    plan, (result, decision) = _run(host, 140_000)
    assert decision is not None and decision.switched and decision.estimated_tokens == _estimate(140_000)


def test_below_the_probe_floor_makes_no_call(host, monkeypatch):
    monkeypatch.setattr(
        context_fit_route, "_tokenize_gateway",
        lambda: pytest.fail("no lookup below PROBE_FLOOR_TOKENS"),
    )
    plan = _plan()
    assert context_fit_route.plan(host, "hello", _turn(4000), plan) == (plan, None)


def test_estimate_far_from_the_window_is_not_refined(host, monkeypatch):
    monkeypatch.setattr(
        context_fit_route, "_tokenize_gateway",
        lambda: pytest.fail("5k tokens against a 32k window cannot change the verdict"),
    )
    plan = _plan()
    assert context_fit_route.plan(host, "hello", _turn(20_000), plan) == (plan, None)


def test_switch_off_keeps_the_estimate(host, monkeypatch):
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "off")
    monkeypatch.setattr(
        context_fit_route, "_tokenize_gateway", lambda: pytest.fail("switched off"),
    )
    _p, (_r, decision) = _run(host, 140_000)
    assert decision is not None and decision.switched
