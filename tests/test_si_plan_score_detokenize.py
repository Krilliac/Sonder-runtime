"""Tests for Sonder Inference /v1/sonder/plan, /v1/score and /v1/detokenize wiring.

Uses a real ``SonderInferenceGateway`` backed by a mock HTTP transport returning
the exact JSON schemas produced by Sonder-Inference ``origin/main``:
- ``POST /v1/sonder/plan`` (``server.cpp:handle_plan`` / ``placement_planner.cpp``)
- ``POST /v1/score`` (``server.cpp:handle_score`` / ``chat_handler.cpp:execute_score``)
- ``POST /v1/detokenize`` (``server.cpp:handle_detokenize``)

Covers request/response payloads, ``X-Sonder-No-Capture`` and
``X-Sonder-Task-Id`` headers, timeout fallbacks, doctor node report output,
memory rerank ``/v1/score`` fallback, and context-budget truncation previews.
"""
from __future__ import annotations

import json
import urllib.error
from typing import Any

import pytest
import sonder_doctor

from sonder_runtime.adapters import memory_rerank, runtime_policy
from sonder_runtime.adapters.inference import context_fit_route, si_tokenize
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    DETOKENIZE_PATH,
    MAX_SCORE_PAIRS,
    PLAN_PATH,
    PLAN_SCHEMA,
    SCORE_PATH,
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.model_request_admission import HostModelRequestAdmission
from sonder_runtime.application import context as op_context
from sonder_runtime.application import context_budget
from sonder_runtime.application.chat.provider_bridge import UnsupportedProviderFeature
from sonder_runtime.application.routing import context_fit, tier_escalation
from sonder_runtime.domain.common.errors import (
    DeadlineExceeded,
    DependencyUnavailable,
    Forbidden,
    InvalidInput,
)
from sonder_runtime.domain.inference_profiles import NODE_SCHEMA

@pytest.fixture(autouse=True)
def _clear_doctor_plan_cache():
    """The doctor's plan cache is module-level; keep tests independent of each other."""
    sonder_doctor.clear_inference_plan_cache()
    yield
    sonder_doctor.clear_inference_plan_cache()


PRIMARY = "http://127.0.0.1:18437"
BOUND_ENV = {"SONDER_MODEL_BACKEND": "sonder-inference"}
GIB = 1024 * 1024 * 1024


def _health_doc(
    *,
    models: tuple[str, ...] = ("qwen3-80b", "bge-reranker"),
    capabilities: tuple[str, ...] = ("chat",),
    backend: str = "llamacpp",
) -> dict[str, Any]:
    return {
        "status": "ready",
        "api_version": 1,
        "version": "0.2.0",
        "commit": "abc1234",
        "abi_version": 1,
        "instance_id": "inst-test",
        "node_id": "node-test",
        "uptime_s": 12,
        "synthetic": False,
        "auth_required": False,
        "backends": [{"name": backend, "available": True, "capabilities": list(capabilities)}],
        "models": [
            {"id": m, "backend": backend, "default": idx == 0}
            for idx, m in enumerate(models)
        ],
    }


def _node_doc(*, placement_planner: bool = True) -> dict[str, Any]:
    return {
        "schema": NODE_SCHEMA,
        "node_id": "main-pc",
        "instance_id": "inst-main",
        "platform": "windows-x86_64",
        "version": "0.2.0",
        "api_version": 1,
        "synthetic": False,
        "host_memory": {
            "total_physical_bytes": 32 * GIB,
            "available_physical_bytes": 20 * GIB,
            "available_commit_bytes": 24 * GIB,
            "source": "GlobalMemoryStatusEx",
        },
        "gpus": [
            {
                "id": "gpu:0",
                "name": "NVIDIA GeForce RTX 5070 Ti",
                "vendor": "nvidia",
                "vendor_id": 4318,
                "device_id": 11269,
                "dedicated_total_mib": 16303,
                "dedicated_free_mib": 14800,
                "shared_total_mib": 0,
                "effective_vram_mib": 16303,
                "effective_free_vram_mib": 14800,
                "is_integrated_uma": False,
                "backend_hint": "cuda",
                "source": "dxgi",
            },
        ],
        "combined_gpu_vram_mib": 16303,
        "gpu_pool": {
            "discrete_vram_mib": 16303,
            "integrated_uma_vram_mib": 0,
            "combined_gpu_vram_mib": 16303,
            "discrete_free_vram_mib": 14800,
            "integrated_uma_free_vram_mib": 0,
            "combined_free_gpu_vram_mib": 14800,
            "discrete_gpu_count": 1,
            "integrated_uma_gpu_count": 0,
            "hybrid_vulkan_pool_available": False,
            "recommended_devices": ["CUDA0"],
            "llama_arg_device": "CUDA0",
        },
        "capabilities": {
            "ternary_gguf": True,
            "placement_planner": placement_planner,
            "coresidency_planner": True,
            "multi_gpu": False,
            "hybrid_gpu_spread": False,
            "uma_telemetry": False,
            "adaptive_speculation": True,
        },
    }


def _si_plan_response(
    *,
    profile_name: str = "qwen3-80b",
    model_basename: str = "qwen3-80b-q4_k_m.gguf",
    fits_in_vram: bool = True,
) -> dict[str, Any]:
    """Exact JSON shape returned by SI ``execute_plan_request``."""
    return {
        "schema": PLAN_SCHEMA,
        "budget_mib": 14800,
        "combined_gpu_vram_mib": 16303,
        "fits_in_vram": fits_in_vram,
        "fits_in_host_ram": True,
        "uma_mode": False,
        "zero_cpu_spill": fits_in_vram,
        "requires_prism_runtime": False,
        "selected_vendor": "nvidia",
        "recommended_backend_hint": "cuda",
        "recommended_devices": ["CUDA0"],
        "multi_gpu_spread": {
            "active": False,
            "hybrid_discrete_igpu": False,
            "zero_cpu_spill": fits_in_vram,
            "backend": None,
            "llama_arg_device": None,
            "combined_gpu_vram_mib": 16303,
            "total_estimated_mib": 11200,
            "recommended_devices": [],
            "per_device_split": [],
        },
        "profile": {
            "name": profile_name,
            "backend": "llamacpp",
            "model": model_basename,
            "ctx_size": 32768,
            "n_gpu_layers": 64,
            "parallel": 2,
        },
        "estimate": {
            "total_bytes": 11200 * 1024 * 1024,
            "total_mib": 11200,
            "weights_bytes": 9600 * 1024 * 1024,
            "kv_bytes": 1200 * 1024 * 1024,
            "recurrent_bytes": 0,
            "compute_bytes": 400 * 1024 * 1024,
            "moe_cache_bytes": 0,
            "max_gpu_bytes": 11200 * 1024 * 1024,
            "max_gpu_mib": 11200,
            "gpu_layers": 64,
            "gpu_in_use": True,
            "attention_layers": 64,
            "swa_attention_layers": 0,
            "context": 32768,
            "context_per_sequence": 16384,
            "sequences": 2,
            "recurrent_sequences": 0,
            "recurrent_snapshots": 0,
            "host_resident_bytes": 0,
            "host_resident_mib": 0,
            "host_private_bytes": 0,
            "host_page_cache_bytes": 0,
            "host_dense_weight_bytes": 0,
            "host_expert_bytes": 0,
            "host_repacked_bytes": 0,
            "host_weights_mmapped": True,
            "prism_hadamard": False,
            "requires_prism_runtime": False,
            "notes": [],
        },
        "recommended_env": {},
        "reasons": ["all layers fit in discrete VRAM"],
        "warnings": [],
        "sonder": {"api_version": 1, "synthetic": False},
    }


def _si_score_response(
    scores: list[float],
    *,
    model: str = "bge-reranker",
    prompt_tokens: int = 38,
) -> dict[str, Any]:
    """Exact JSON shape returned by SI ``execute_score``."""
    return {
        "object": "list",
        "model": model,
        "data": [
            {"object": "score", "index": idx, "score": value}
            for idx, value in enumerate(scores)
        ],
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
        "sonder": {
            "api_version": 1,
            "request_id": "req-score-1",
            "backend": "llamacpp",
            "model": model,
            "synthetic": False,
        },
    }


def _si_detokenize_response(content: str, *, model: str = "qwen3-80b") -> dict[str, Any]:
    """Exact JSON shape returned by SI ``handle_detokenize``."""
    return {
        "content": content,
        "model": model,
        "sonder": {
            "api_version": 1,
            "request_id": "req-detok-1",
            "backend": "llamacpp",
            "synthetic": False,
        },
    }


class MockSITransport:
    """In-process mock HTTP transport recording requests and headers."""

    def __init__(
        self,
        *,
        health: dict[str, Any] | None = None,
        node: dict[str, Any] | None = None,
        models: dict[str, Any] | None = None,
        post_handlers: dict[str, Any] | None = None,
    ) -> None:
        self.health = health if health is not None else _health_doc()
        self.node = node if node is not None else _node_doc()
        self.models = models
        self.post_handlers = dict(post_handlers or {})
        self.gets: list[tuple[str, dict[str, str], float]] = []
        self.posts: list[tuple[str, dict[str, Any], dict[str, str], float]] = []

    def get(self, url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        self.gets.append((url, dict(headers), timeout))
        if url.endswith("/v1/sonder/health"):
            return 200, json.dumps(self.health).encode("utf-8")
        if url.endswith("/v1/sonder/node"):
            return 200, json.dumps(self.node).encode("utf-8")
        if url.endswith("/v1/models") and self.models is not None:
            return 200, json.dumps(self.models).encode("utf-8")
        return 404, b'{"error":{"code":"not_found","message":"unknown route"}}'

    def post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        self.posts.append((url, dict(payload), dict(headers), timeout))
        for path, handler in self.post_handlers.items():
            if url.endswith(path):
                if isinstance(handler, BaseException):
                    raise handler
                if callable(handler):
                    return handler(payload, headers, timeout)
                return handler
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)


def _make_gateway(
    mock: MockSITransport,
    *,
    env: dict[str, str] | None = None,
    model: str = "qwen3-80b",
    rerank_model: str = "bge-reranker",
) -> SonderInferenceGateway:
    cfg = SonderInferenceConfig(
        base_url=PRIMARY,
        model=model,
        rerank_model=rerank_model,
    )
    return SonderInferenceGateway(
        cfg,
        env=env if env is not None else {},
        transport=mock.post,
        get_transport=mock.get,
        request_admission=HostModelRequestAdmission(),
    )


# ---------------------------------------------------------------------------
# 1. POST /v1/sonder/plan
# ---------------------------------------------------------------------------


def test_plan_model_profile_payload_headers_and_response():
    mock = MockSITransport(
        post_handlers={PLAN_PATH: _si_plan_response(profile_name="qwen3-80b")},
    )
    gw = _make_gateway(mock)
    ctx = op_context.local_owner_context(correlation_id="corr-plan-1", source="http")
    ctx = op_context.OperationContext(**{**ctx.__dict__, "task_id": "task-plan-42"})

    result = gw.plan_model(
        profile="qwen3-80b",
        ctx_size=32768,
        min_ctx_size=8192,
        parallel=2,
        vram_headroom_mib=1024,
        device_hint="CUDA0",
        prefer_free_vram=True,
        allow_quantized_kv=True,
        allow_speculative=False,
        allow_moe_cpu_offload=True,
        allow_hybrid_gpu_spread=False,
        context=ctx,
    )

    assert result["schema"] == PLAN_SCHEMA
    assert result["fits_in_vram"] is True
    assert result["profile"]["name"] == "qwen3-80b"
    assert len(mock.posts) == 1
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + PLAN_PATH
    assert payload == {
        "profile": "qwen3-80b",
        "ctx_size": 32768,
        "min_ctx_size": 8192,
        "parallel": 2,
        "vram_headroom_mib": 1024,
        "device_hint": "CUDA0",
        "prefer_free_vram": True,
        "allow_quantized_kv": True,
        "allow_speculative": False,
        "allow_moe_cpu_offload": True,
        "allow_hybrid_gpu_spread": False,
    }
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "task-plan-42"
    assert headers["X-Sonder-Local-Only"] == "1"


def test_plan_model_model_basename_omits_unset_fields_and_uses_bound_task_id():
    mock = MockSITransport(
        post_handlers={
            PLAN_PATH: _si_plan_response(
                profile_name="qwen3-32b-q4_k_m",
                model_basename="qwen3-32b-q4_k_m.gguf",
            ),
        },
    )
    gw = _make_gateway(mock)
    with op_context.bind_task_id("lane-B02"):
        result = gw.plan_model(model="qwen3-32b-q4_k_m.gguf")

    assert result["profile"]["model"] == "qwen3-32b-q4_k_m.gguf"
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + PLAN_PATH
    assert payload == {"model": "qwen3-32b-q4_k_m.gguf"}
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "lane-B02"


def test_plan_model_validation_and_timeout():
    mock = MockSITransport(post_handlers={PLAN_PATH: TimeoutError("plan timed out")})
    gw = _make_gateway(mock)

    with pytest.raises(InvalidInput):
        gw.plan_model()
    with pytest.raises(InvalidInput):
        gw.plan_model(profile="p", model="m.gguf")
    with pytest.raises(InvalidInput):
        gw.plan_model(model="../escape.gguf")
    with pytest.raises(InvalidInput):
        gw.plan_model(profile="p", ctx_size=64)
    assert mock.posts == []

    with pytest.raises(DeadlineExceeded):
        gw.plan_model(profile="qwen3-80b", timeout=0.5)


def test_plan_model_rejects_bad_schema():
    mock = MockSITransport(post_handlers={PLAN_PATH: {"schema": "wrong/1"}})
    gw = _make_gateway(mock)
    with pytest.raises(DependencyUnavailable):
        gw.plan_model(profile="qwen3-80b")


# ---------------------------------------------------------------------------
# 2. POST /v1/score
# ---------------------------------------------------------------------------


def test_score_pairs_payload_headers_and_response():
    mock = MockSITransport(
        post_handlers={SCORE_PATH: _si_score_response([0.15, 0.92], model="bge-reranker")},
    )
    gw = _make_gateway(mock)
    with op_context.bind_task_id("task-score-7"):
        scores = gw.score([("query", "doc zero"), ("query", "doc one")])

    assert [(s.index, s.relevance_score, s.model) for s in scores] == [
        (0, 0.15, "bge-reranker"),
        (1, 0.92, "bge-reranker"),
    ]
    assert len(mock.posts) == 1
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + SCORE_PATH
    assert payload == {
        "model": "bge-reranker",
        "pairs": [
            {"text_1": "query", "text_2": "doc zero"},
            {"text_1": "query", "text_2": "doc one"},
        ],
    }
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "task-score-7"


def test_score_text_broadcast_and_capture_opt_in():
    mock = MockSITransport(
        post_handlers={SCORE_PATH: _si_score_response([0.4, 0.8, 0.2], model="bge-reranker")},
    )
    gw = _make_gateway(mock, env={"SONDER_INFERENCE_ALLOW_TEXT_CAPTURE": "1"})
    scores = gw.score(text_1="lock safety", text_2=["a", "b", "c"], model="bge-reranker")

    assert [s.relevance_score for s in scores] == [0.4, 0.8, 0.2]
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + SCORE_PATH
    assert payload == {
        "model": "bge-reranker",
        "text_1": "lock safety",
        "text_2": ["a", "b", "c"],
    }
    assert "X-Sonder-No-Capture" not in headers


def test_score_validation_501_and_timeout():
    mock = MockSITransport(
        post_handlers={
            SCORE_PATH: urllib.error.HTTPError(
                PRIMARY + SCORE_PATH, 501, "not implemented", {}, None,
            ),
        },
    )
    gw = _make_gateway(mock)

    with pytest.raises(InvalidInput):
        gw.score()
    with pytest.raises(InvalidInput):
        gw.score([("a", "b")], text_1="a", text_2="b")
    with pytest.raises(InvalidInput):
        gw.score([("a", "b")] * (MAX_SCORE_PAIRS + 1))
    with pytest.raises(InvalidInput):
        gw.score([("bad\x00text", "b")])
    assert mock.posts == []

    with pytest.raises(UnsupportedProviderFeature):
        gw.score([("q", "d")])

    timeout_mock = MockSITransport(post_handlers={SCORE_PATH: TimeoutError("slow")})
    timeout_gw = _make_gateway(timeout_mock)
    with pytest.raises(DeadlineExceeded):
        timeout_gw.score([("q", "d")], timeout=0.5)


# ---------------------------------------------------------------------------
# 3. POST /v1/detokenize
# ---------------------------------------------------------------------------


def test_detokenize_payload_headers_and_response():
    mock = MockSITransport(
        post_handlers={DETOKENIZE_PATH: _si_detokenize_response("def hello():", model="qwen3-80b")},
    )
    gw = _make_gateway(mock)
    with op_context.bind_task_id("task-detok-9"):
        decoded = gw.detokenize([10, 20, 30], model="qwen3-80b")

    assert decoded == "def hello():"
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + DETOKENIZE_PATH
    assert payload == {"model": "qwen3-80b", "tokens": [10, 20, 30]}
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "task-detok-9"
    assert headers["X-Sonder-Local-Only"] == "1"


def test_detokenize_validation_cloud_refusal_and_timeout():
    mock = MockSITransport(
        health=_health_doc(models=("gpt-oss:120b-cloud",)),
        post_handlers={DETOKENIZE_PATH: _si_detokenize_response("never")},
    )
    gw = _make_gateway(mock, model="gpt-oss:120b-cloud")

    with pytest.raises(InvalidInput):
        gw.detokenize(["not-an-int"])  # type: ignore[list-item]
    with pytest.raises(InvalidInput):
        gw.detokenize([True])
    with pytest.raises(Forbidden):
        gw.detokenize([1, 2, 3], model="gpt-oss:120b-cloud")
    assert mock.posts == []

    timeout_mock = MockSITransport(post_handlers={DETOKENIZE_PATH: TimeoutError("slow")})
    timeout_gw = _make_gateway(timeout_mock)
    with pytest.raises(DeadlineExceeded):
        timeout_gw.detokenize([1, 2, 3], timeout=0.5)


# ---------------------------------------------------------------------------
# 4. Doctor node report integration (runtime/sonder_doctor.py:808)
# ---------------------------------------------------------------------------


def test_doctor_node_report_includes_placement_plan_and_headers():
    mock = MockSITransport(
        post_handlers={PLAN_PATH: _si_plan_response(profile_name="qwen3-80b")},
    )
    gw = _make_gateway(mock, env=BOUND_ENV)
    with op_context.bind_task_id("doctor-check-1"):
        report = sonder_doctor.sonder_inference_node_report(env=BOUND_ENV, gateway=gw)

    assert report["verdict"]["status"] == "ok"
    plan = report["placement_plan"]
    assert plan is not None
    assert plan["schema"] == PLAN_SCHEMA
    assert plan["profile"] == "qwen3-80b"
    assert plan["fits_in_vram"] is True
    assert plan["budget_mib"] == 14800
    assert plan["recommended_devices"] == ["CUDA0"]
    assert plan["estimate"]["gpu_layers"] == 64

    assert len(mock.posts) == 1
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + PLAN_PATH
    assert payload == {"profile": "qwen3-80b"}
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "doctor-check-1"


def test_doctor_node_report_plan_timeout_falls_back_cleanly():
    mock = MockSITransport(
        post_handlers={PLAN_PATH: TimeoutError("plan timed out")},
    )
    gw = _make_gateway(mock, env=BOUND_ENV)
    report = sonder_doctor.sonder_inference_node_report(env=BOUND_ENV, gateway=gw)

    assert report["verdict"]["status"] == "ok"
    assert report["placement_plan"] is None
    assert len(mock.posts) == 1


def test_doctor_node_report_resolves_profile_name_from_models_catalog():
    models_doc = {
        "object": "list",
        "data": [
            {
                "id": "served-alias-id",
                "sonder": {
                    "default": True,
                    "profile": {"name": "coder-32k-profile", "context_length": 32768},
                },
            },
        ],
    }
    mock = MockSITransport(
        health=_health_doc(models=("served-alias-id",)),
        models=models_doc,
        post_handlers={
            PLAN_PATH: _si_plan_response(profile_name="coder-32k-profile"),
        },
    )
    gw = _make_gateway(mock, env=BOUND_ENV, model="served-alias-id")
    report = sonder_doctor.sonder_inference_node_report(
        env=BOUND_ENV, gateway=gw, refresh=True,
    )

    assert report["verdict"]["status"] == "ok"
    assert report["placement_plan"] is not None
    assert report["placement_plan"]["profile"] == "coder-32k-profile"
    assert len(mock.posts) == 1
    assert mock.posts[0][1] == {"profile": "coder-32k-profile"}


def test_doctor_node_report_caches_plan_across_polls_and_refreshes():
    sonder_doctor.clear_inference_plan_cache()
    mock = MockSITransport(
        post_handlers={PLAN_PATH: _si_plan_response(profile_name="qwen3-80b")},
    )
    gw = _make_gateway(mock, env=BOUND_ENV)

    first = sonder_doctor.sonder_inference_node_report(env=BOUND_ENV, gateway=gw)
    second = sonder_doctor.sonder_inference_node_report(env=BOUND_ENV, gateway=gw)
    assert first["placement_plan"] == second["placement_plan"]
    assert first["placement_plan"] is not None
    assert len(mock.posts) == 1

    refreshed = sonder_doctor.sonder_inference_node_report(
        env=BOUND_ENV, gateway=gw, refresh=True,
    )
    assert refreshed["placement_plan"] is not None
    assert len(mock.posts) == 2


def test_doctor_node_report_plan_opt_out_skips_http_call():
    mock = MockSITransport(
        post_handlers={PLAN_PATH: _si_plan_response(profile_name="qwen3-80b")},
    )
    opt_out_env = {**BOUND_ENV, sonder_doctor.ENV_DOCTOR_PLAN: "0"}
    gw = _make_gateway(mock, env=opt_out_env)

    report = sonder_doctor.sonder_inference_node_report(env=opt_out_env, gateway=gw)
    assert report["verdict"]["status"] == "ok"
    assert report["placement_plan"] is None
    assert mock.posts == []


# ---------------------------------------------------------------------------
# 5. Memory rerank /v1/score fallback (adapters/memory_rerank.py:132)
# ---------------------------------------------------------------------------


def test_memory_rerank_falls_back_to_score_when_rerank_unsupported():
    # Health advertises only "chat" (no "rerank"), so gateway.rerank raises
    # UnsupportedProviderFeature and memory_rerank falls back to /v1/score.
    mock = MockSITransport(
        health=_health_doc(capabilities=("chat",)),
        post_handlers={
            SCORE_PATH: _si_score_response([0.1, 0.95, 0.45], model="bge-reranker"),
        },
    )
    gw = _make_gateway(mock)
    ctx = op_context.local_owner_context(correlation_id="corr-rr-1", source="http")
    candidates = [
        ("alpha", [1.0, 0.0]),
        ("beta", [0.8, 0.6]),
        ("gamma", [0.6, 0.8]),
    ]
    texts = ["alpha text", "beta text", "gamma text"]

    with op_context.bind_task_id("task-rerank-3"):
        ordered = memory_rerank.rerank_candidates(
            [1.0, 0.0],
            candidates,
            k=3,
            query_text="release lock",
            candidate_texts=texts,
            reranker=gw,
            context=ctx,
        )

    assert ordered == ["beta", "gamma", "alpha"]
    assert len(mock.posts) == 1
    url, payload, headers, _timeout = mock.posts[0]
    assert url == PRIMARY + SCORE_PATH
    assert payload == {
        "model": "bge-reranker",
        "text_1": "release lock",
        "text_2": texts,
    }
    assert headers["X-Sonder-No-Capture"] == "1"
    assert headers["X-Sonder-Task-Id"] == "task-rerank-3"


def test_memory_rerank_score_timeout_falls_back_to_mmr():
    mock = MockSITransport(
        health=_health_doc(capabilities=("chat",)),
        post_handlers={SCORE_PATH: TimeoutError("score timed out")},
    )
    gw = _make_gateway(mock)
    ctx = op_context.local_owner_context(correlation_id="corr-rr-2", source="http")
    candidates = [
        ("alpha", [1.0, 0.0]),
        ("beta", [0.0, 1.0]),
    ]
    ordered = memory_rerank.rerank_candidates(
        [1.0, 0.0],
        candidates,
        k=2,
        lambda_mult=1.0,
        query_text="release lock",
        candidate_texts=["alpha text", "beta text"],
        reranker=gw,
        context=ctx,
    )

    assert ordered == ["alpha", "beta"]
    assert len(mock.posts) == 1
    assert mock.posts[0][0] == PRIMARY + SCORE_PATH


# ---------------------------------------------------------------------------
# 6. Context budget truncation previews (application/context_budget.py)
# ---------------------------------------------------------------------------


def test_context_budget_truncation_preview_uses_detokenize_and_headers():
    mock = MockSITransport(
        post_handlers={
            "/v1/tokenize": {"model": "qwen3-80b", "tokens": [11, 22, 33, 44, 55]},
            DETOKENIZE_PATH: _si_detokenize_response("exact token prefix", model="qwen3-80b"),
        },
    )
    gw = _make_gateway(mock)
    with op_context.bind_task_id("task-preview-5"):
        preview = context_budget.preview_truncated_text(
            "exact token prefix followed by extra tail words",
            max_tokens=3,
            gateway=gw,
            model="qwen3-80b",
        )

    assert preview.truncated is True
    assert preview.text == "exact token prefix..."
    assert preview.kept_tokens == 3
    assert preview.original_tokens == 5
    assert preview.source == "detokenize"

    assert [p[0] for p in mock.posts] == [
        PRIMARY + "/v1/tokenize",
        PRIMARY + DETOKENIZE_PATH,
    ]
    detok_url, detok_payload, detok_headers, _timeout = mock.posts[1]
    assert detok_url == PRIMARY + DETOKENIZE_PATH
    assert detok_payload == {"model": "qwen3-80b", "tokens": [11, 22, 33]}
    assert detok_headers["X-Sonder-No-Capture"] == "1"
    assert detok_headers["X-Sonder-Task-Id"] == "task-preview-5"
    assert detok_headers["X-Sonder-Local-Only"] == "1"


def test_context_budget_detokenize_timeout_falls_back_to_char_slice():
    mock = MockSITransport(
        post_handlers={
            "/v1/tokenize": {"model": "qwen3-80b", "tokens": [1, 2, 3, 4, 5, 6]},
            DETOKENIZE_PATH: TimeoutError("detokenize timed out"),
        },
    )
    gw = _make_gateway(mock)
    text = "abcdefghijklmno_extra_tail"
    preview = context_budget.preview_truncated_text(
        text, max_tokens=2, gateway=gw, model="qwen3-80b",
    )

    assert preview.truncated is True
    assert preview.source == "char_fallback"
    assert preview.text == "abcdefgh..."
    assert preview.kept_tokens == 2
    assert preview.original_tokens == 6


def test_context_budget_default_without_gateway_does_zero_io():
    preview = context_budget.preview_truncated_text("0123456789abcdef", max_tokens=2)
    assert preview.truncated is True
    assert preview.source == "char_fallback"
    assert preview.text == "01234567..."


class _ContextFitHost:
    def __init__(self) -> None:
        self.TIERS = {"code": "qwen3-80b"}
        self._RUNTIME_POLICY = runtime_policy.default_policy(env={})

    def _refresh_runtime_policy(self, create: bool = True) -> dict[str, Any]:
        return self._RUNTIME_POLICY

    def _bridge_provider_for_tier(self, tier: str | None, cloud: bool = False) -> str | None:
        return None if cloud else "sonder_inference"


def test_context_fit_route_wires_detokenize_truncation_preview_behind_opt_in(monkeypatch):
    monkeypatch.delenv("SONDER_LONG_CONTEXT_TIER", raising=False)
    monkeypatch.delenv(context_fit_route.ENV_TRUNCATION_PREVIEW, raising=False)
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "1")
    si_tokenize.clear()

    def fixed_window(_host, tier, model, provider, *, pinned=False):
        return context_fit.TierWindow(
            tier, model, provider or "sonder_inference", 8192, context_fit.SOURCE_PROFILE,
        )

    monkeypatch.setattr(context_fit_route, "tier_window", fixed_window)

    mock = MockSITransport(
        post_handlers={
            "/v1/tokenize": {"model": "qwen3-80b", "tokens": list(range(120))},
            DETOKENIZE_PATH: _si_detokenize_response("bounded preview head", model="qwen3-80b"),
        },
    )
    gw = _make_gateway(mock)
    monkeypatch.setattr(context_fit_route, "_tokenize_gateway", lambda: gw)
    monkeypatch.setenv("SONDER_INFERENCE_MODEL", "qwen3-80b")

    host = _ContextFitHost()
    escalation = tier_escalation.single(tier_escalation.Rung(tier="code", model="qwen3-80b"))
    # ~25k tokens against an 8k window: beyond REFINE_BAND, so only the preview calls SI.
    history = [{"role": "user", "content": "x" * 100_000}]

    # Default off: rejected turn makes no /v1/detokenize call and sets no preview.
    _plan_off, decision_off = context_fit_route.plan(host, "tail", history, escalation)
    assert decision_off is not None
    assert decision_off.status == context_fit.STATUS_REJECTED
    assert decision_off.truncation_preview is None
    assert mock.posts == []

    # Opt-in enabled: rejected turn routes through context_budget -> /v1/detokenize.
    monkeypatch.setenv(context_fit_route.ENV_TRUNCATION_PREVIEW, "1")
    with op_context.bind_task_id("task-ctxfit-1"):
        _plan_on, decision_on = context_fit_route.plan(host, "tail", history, escalation)

    assert decision_on is not None
    assert decision_on.status == context_fit.STATUS_REJECTED
    assert decision_on.truncation_preview == "bounded preview head..."
    assert decision_on.truncation_preview_source == "detokenize"
    assert decision_on.truncation_preview_tokens == context_fit_route.MAX_TRUNCATION_PREVIEW_TOKENS
    # Raw conversation content is never echoed into the error text.
    assert "bounded preview head" not in decision_on.error_text()
    # Receipt stays strictly content-free (never carries raw preview text).
    receipt = decision_on.receipt()
    assert receipt["truncation_preview_source"] == "detokenize"
    assert "bounded preview head" not in json.dumps(receipt)

    tokenize_content = mock.posts[0][1]["content"]
    assert 0 < len(tokenize_content) <= context_fit_route._PREVIEW_INPUT_CHARS
    assert tokenize_content == ("x" * 100_000 + "tail")[: context_fit_route._PREVIEW_INPUT_CHARS]

    assert [p[0] for p in mock.posts] == [
        PRIMARY + "/v1/tokenize",
        PRIMARY + DETOKENIZE_PATH,
    ]
    detok_url, detok_payload, detok_headers, _timeout = mock.posts[1]
    assert detok_url == PRIMARY + DETOKENIZE_PATH
    assert detok_payload == {
        "model": "qwen3-80b",
        "tokens": list(range(context_fit_route.MAX_TRUNCATION_PREVIEW_TOKENS)),
    }
    assert detok_headers["X-Sonder-No-Capture"] == "1"
    assert detok_headers["X-Sonder-Task-Id"] == "task-ctxfit-1"


def test_context_fit_route_truncation_preview_timeout_falls_back_cleanly(monkeypatch):
    monkeypatch.delenv("SONDER_LONG_CONTEXT_TIER", raising=False)
    monkeypatch.setenv(context_fit_route.ENV_TRUNCATION_PREVIEW, "1")
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "1")
    monkeypatch.setenv("SONDER_INFERENCE_MODEL", "qwen3-80b")
    si_tokenize.clear()

    def fixed_window(_host, tier, model, provider, *, pinned=False):
        return context_fit.TierWindow(
            tier, model, provider or "sonder_inference", 8192, context_fit.SOURCE_PROFILE,
        )

    monkeypatch.setattr(context_fit_route, "tier_window", fixed_window)

    mock = MockSITransport(
        post_handlers={
            "/v1/tokenize": {"model": "qwen3-80b", "tokens": list(range(120))},
            DETOKENIZE_PATH: TimeoutError("detokenize timed out"),
        },
    )
    gw = _make_gateway(mock)
    monkeypatch.setattr(context_fit_route, "_tokenize_gateway", lambda: gw)

    host = _ContextFitHost()
    escalation = tier_escalation.single(tier_escalation.Rung(tier="code", model="qwen3-80b"))
    history = [{"role": "user", "content": "a" * 100_000}]

    _plan, decision = context_fit_route.plan(host, "tail", history, escalation)
    assert decision is not None
    assert decision.status == context_fit.STATUS_REJECTED
    assert decision.truncation_preview_source == "char_fallback"
    assert decision.truncation_preview is not None and decision.truncation_preview.endswith("...")
    tokenize_posts = [p for p in mock.posts if p[0].endswith("/v1/tokenize")]
    assert len(tokenize_posts) == 1
    assert 0 < len(tokenize_posts[0][1]["content"]) <= context_fit_route._PREVIEW_INPUT_CHARS


def test_context_fit_route_preview_failure_is_logged_not_silent(monkeypatch, caplog):
    monkeypatch.setenv(context_fit_route.ENV_TRUNCATION_PREVIEW, "1")
    monkeypatch.setenv(si_tokenize.ENV_SWITCH, "1")
    si_tokenize.clear()

    def boom(_env=None):
        raise RuntimeError("synthetic config failure")

    import sonder_runtime.adapters.inference.sonder_inference_gateway as gw_mod

    monkeypatch.setattr(gw_mod, "config_from_env", boom)
    window = context_fit.TierWindow(
        "code", "qwen3-80b", "sonder_inference", 8192, context_fit.SOURCE_PROFILE,
    )
    with caplog.at_level("DEBUG", logger=context_fit_route.__name__):
        result = context_fit_route._build_truncation_preview(window, "code", "tail", [])
    assert result is None
    assert any(
        "RuntimeError" in r.getMessage() and "synthetic config failure" in r.getMessage()
        for r in caplog.records
    )


def test_placement_plan_summary_reduces_model_path_to_basename_and_bounds_text():
    summary = sonder_doctor._summarize_placement_plan(
        {
            "profile": {"name": "qwen3-80b", "model": r"C:\models\qwen\q4.gguf"},
            "selected_vendor": "x" * 1000,
            "warnings": ["w" * 1000],
        }
    )
    assert summary["model"] == "q4.gguf"
    assert len(summary["selected_vendor"]) <= 200
    assert len(summary["warnings"][0]) <= 200
    unix = sonder_doctor._summarize_placement_plan({"profile": {"model": "/srv/m/a.gguf"}})
    assert unix["model"] == "a.gguf"


def test_doctor_plan_target_does_not_borrow_another_models_profile():
    class _Entry:
        profile = "other-profile"

    class _Catalog:
        state = "ok"

        @staticmethod
        def lookup(name):
            return None

        models = {"other": _Entry()}

    class _Settings:
        model = "configured-model"

    class _Gw:
        @staticmethod
        def settings():
            return _Settings()

        @staticmethod
        def model_profiles(*, refresh=False):
            return _Catalog()

    assert sonder_doctor._resolve_doctor_plan_target(_Gw()) == ("configured-model", None)


# ---------------------------------------------------------------------------
# 7. neural_rerank /v1/score fallback gating and batching
# ---------------------------------------------------------------------------


class _HttpCause(Exception):
    def __init__(self, code: int) -> None:
        super().__init__("http %d" % code)
        self.code = code


class _StubReranker:
    def __init__(self, rerank_exc: BaseException | None, score_fn=None) -> None:
        self._rerank_exc = rerank_exc
        self._score_fn = score_fn
        self.rerank_calls = 0
        self.score_calls: list[list[str]] = []

    def rerank(self, query, documents, *, context=None, model=None, top_n=None):
        self.rerank_calls += 1
        if self._rerank_exc is not None:
            raise self._rerank_exc
        return []

    def score(self, *, text_1=None, text_2=None, context=None, model=None):
        self.score_calls.append(list(text_2))
        return self._score_fn(list(text_2))


def _with_cause(exc: BaseException, code: int) -> BaseException:
    exc.__cause__ = _HttpCause(code)
    return exc


def _ranked_scores(docs: list[str]):
    from sonder_runtime.application.ports.model_gateway import RerankScore

    return [
        RerankScore(index=i, relevance_score=float(int(d.split("-")[1])), model="m", document=None)
        for i, d in enumerate(docs)
    ]


def test_neural_rerank_dependency_unavailable_without_unsupported_cause_does_not_fall_back():
    rr = _StubReranker(DependencyUnavailable("rerank timed out"), _ranked_scores)
    with pytest.raises(DependencyUnavailable, match="rerank timed out"):
        memory_rerank.neural_rerank(
            "q", [("a", "doc-1"), ("b", "doc-2")], reranker=rr, k=2,
        )
    assert rr.score_calls == []


def test_neural_rerank_unsupported_cause_falls_back_and_logs_reason(caplog):
    rr = _StubReranker(
        _with_cause(DependencyUnavailable("rerank endpoint missing"), 501), _ranked_scores,
    )
    with caplog.at_level("WARNING", logger=memory_rerank.__name__):
        out = memory_rerank.neural_rerank(
            "q", [("a", "doc-1"), ("b", "doc-2")], reranker=rr, k=2,
        )
    assert out == ["b", "a"]
    assert len(rr.score_calls) == 1
    assert any("rerank endpoint missing" in r.getMessage() for r in caplog.records)


def test_neural_rerank_score_fallback_batches_and_remaps_offsets():
    n = 300
    docs = ["doc-%d" % i for i in range(n)]
    rr = _StubReranker(UnsupportedProviderFeature("no rerank"), _ranked_scores)
    out = memory_rerank.neural_rerank(
        "q", [("item%d" % i, d) for i, d in enumerate(docs)], reranker=rr, k=n,
    )
    assert [len(c) for c in rr.score_calls] == [256, 44]
    assert out == ["item%d" % i for i in range(n - 1, -1, -1)]


def test_neural_rerank_rerank_bad_request_400_propagates_without_score():
    rr = _StubReranker(_with_cause(InvalidInput("bad request"), 400), _ranked_scores)
    with pytest.raises(InvalidInput, match="bad request"):
        memory_rerank.neural_rerank(
            "q", [("a", "doc-1"), ("b", "doc-2")], reranker=rr, k=2,
        )
    assert rr.score_calls == []


def test_neural_rerank_expired_context_does_not_call_score():
    class _Expired:
        expired = True

    rr = _StubReranker(UnsupportedProviderFeature("no rerank"), _ranked_scores)
    with pytest.raises(UnsupportedProviderFeature):
        memory_rerank.neural_rerank(
            "q", [("a", "doc-1")], reranker=rr, k=1, context=_Expired(),  # type: ignore[arg-type]
        )
    assert rr.score_calls == []
