"""RET-05 Subsystem 4 & 5 tests: Ollama Cloud via SI RET-02, consent fence, and SI residency/fanout."""
from __future__ import annotations

import inspect
import io
import json
import urllib.error

import pytest

from sonder_runtime.adapters.inference import gpu_residency
from sonder_runtime.adapters.inference.ollama_cloud_metadata import (
    OllamaCloudMetadata,
    OllamaPullFailed,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceGateway,
    correlation_headers,
)
from sonder_runtime.adapters.ollama_lifecycle import (
    cleanup_orphaned_discovery_probes,
    resident_models,
)
from sonder_runtime.adapters.provider_bindings import ProviderBindings
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.bootstrap import pool_wiring
from sonder_runtime.domain.cloud_model_refresh import ProbeStatus, is_pulled_cloud_row
from sonder_runtime.domain.common.errors import Forbidden
from sonder_runtime.domain.fanout_residency import dispatch_residency_reason


def test_correlation_headers_send_local_only_fence_when_cloud_disallowed():
    local_ctx = local_owner_context(correlation_id="c-local", cloud_allowed=False)
    headers = correlation_headers(local_ctx)
    assert headers.get("X-Sonder-Local-Only") == "1"

    cloud_ctx = local_owner_context(correlation_id="c-cloud", cloud_allowed=True)
    cloud_headers = correlation_headers(cloud_ctx)
    assert "X-Sonder-Local-Only" not in cloud_headers


def test_loopback_si_ollama_cloud_refuses_without_cloud_consent_before_send():
    posts = []

    def fake_get(url, headers, timeout):
        if url.endswith("/v1/sonder/health"):
            return 200, json.dumps({
                "api_version": 1,
                "status": "ready",
                "backend": "ollama_cloud",
                "models": [{"id": "gpt-oss:120b", "state": "unloaded", "remote": True}],
            }).encode("utf-8")
        return 404, b"{}"

    def fake_post(url, body, headers, timeout):
        posts.append((url, body, headers))
        return {
            "id": "chatcmpl-1",
            "model": "gpt-oss:120b",
            "choices": [{"message": {"role": "assistant", "content": "cloud ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }

    gw = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437", "SONDER_INFERENCE_MODEL": "gpt-oss:120b"},
        get_transport=fake_get,
        transport=fake_post,
    )
    local_ctx = local_owner_context(correlation_id="no-cloud", cloud_allowed=False)
    with pytest.raises(Forbidden, match="cloud"):
        gw.generate(ModelRequest(prompt="secret", tier="code"), local_ctx)
    assert posts == []

    # Even with cloud_allowed=True in context, missing SONDER_ALLOW_CLOUD=1 must refuse.
    ctx_cloud = local_owner_context(correlation_id="yes-ctx-no-env", cloud_allowed=True)
    with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
        gw.generate(ModelRequest(prompt="hello", tier="code"), ctx_cloud)
    assert posts == []

    # With both SONDER_ALLOW_CLOUD=1 and cloud_allowed=True, request reaches SI ollama_cloud.
    gw_allowed = SonderInferenceGateway(
        env={
            "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437",
            "SONDER_INFERENCE_MODEL": "gpt-oss:120b",
            "SONDER_ALLOW_CLOUD": "1",
        },
        get_transport=fake_get,
        transport=fake_post,
    )
    resp = gw_allowed.generate(ModelRequest(prompt="hello", tier="code"), ctx_cloud)
    assert resp.text == "cloud ok"
    assert len(posts) == 1
    assert "X-Sonder-Local-Only" not in posts[0][2]


def test_ollama_cloud_metadata_uses_si_models_and_retires_stub_pulls():
    seen_urls = []

    class _FakeResp:
        def __init__(self, body: dict, status: int = 200):
            self._raw = json.dumps(body).encode("utf-8")
            self.status = status

        def read(self, n=-1):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=5.0, allow_remote=None):
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/v1/models"):
            return _FakeResp({
                "object": "list",
                "data": [
                    {
                        "id": "gpt-oss:120b",
                        "object": "model",
                        "owned_by": "sonder-inference",
                        "sonder": {"backend": "ollama_cloud", "default": False, "synthetic": False},
                    },
                    {
                        "id": "qwen3.6:35b",
                        "object": "model",
                        "owned_by": "sonder-inference",
                        "sonder": {
                            "backend": "llamacpp",
                            "default": True,
                            "synthetic": False,
                            "runtime": {"context_tokens": 32768},
                        },
                    },
                ],
                "sonder": {"api_version": 1},
            })
        if req.full_url.endswith("/v1/sonder/health"):
            return _FakeResp(_real_si_health(backend="ollama_cloud"))
        raise AssertionError(f"unexpected URL: {req.full_url}")

    client = OllamaCloudMetadata("http://127.0.0.1:11437", opener=fake_open)
    rows = client.tags()
    assert len(rows) == 1
    assert rows[0]["name"] == "gpt-oss:120b"
    assert rows[0]["remote_host"] is True
    assert all("/v1/models" in u for u in seen_urls)
    assert not any("/api/" in u for u in seen_urls)

    live = client.show("gpt-oss:120b")
    assert live.status is ProbeStatus.LIVE
    assert live.capabilities == ("streaming", "remote_process", "tool_calling")
    missing = client.show("retired-model:cloud")
    assert missing.status is ProbeStatus.NOT_FOUND

    with pytest.raises((OllamaPullFailed, ValueError)):
        client.pull_stub("qwen3-coder:480b-cloud")
    assert not any("/api/pull" in u for u in seen_urls)

    assert is_pulled_cloud_row({
        "id": "gpt-oss:120b",
        "object": "model",
        "owned_by": "sonder-inference",
        "sonder": {"backend": "ollama_cloud", "default": False, "synthetic": False},
    }) is True
    assert is_pulled_cloud_row({
        "id": "qwen3.6:35b",
        "object": "model",
        "owned_by": "sonder-inference",
        "sonder": {"backend": "llamacpp", "default": True, "synthetic": False},
    }) is False


def test_fanout_and_lifecycle_residency_use_si_health_shape():
    si_health = {
        "api_version": 1,
        "state": "ready",
        "models": [
            {"id": "qwen3.6:35b", "state": "resident"},
            {"id": "gemma3:27b", "state": "unloaded"},
        ],
    }
    assert dispatch_residency_reason(
        {"selection_profile": "loaded-local-chat"}, "qwen3.6:35b", fetch_resident=lambda: si_health,
    ) == ""
    assert "no longer resident" in dispatch_residency_reason(
        {"selection_profile": "loaded-local-chat"}, "gemma3:27b", fetch_resident=lambda: si_health,
    )
    assert "could not verify" in dispatch_residency_reason(
        {"selection_profile": "loaded-local-chat"}, "qwen3.6:35b", fetch_resident=lambda: {"bad": 1},
    )
    assert resident_models(si_health) == {"qwen3.6:35b"}
    assert cleanup_orphaned_discovery_probes()["terminated"] == []


def test_gpu_residency_and_pool_wiring_have_no_local_ollama_contention_or_api_calls():
    bindings = ProviderBindings.uniform("sonder_inference")
    assert gpu_residency.gpu_sharing_findings({}, bindings, inference_local=True) == []
    assert gpu_residency.keep_alive_for("qwen3.6:35b", "2m", primary=lambda: "qwen3.6:35b") == "2m"
    src = inspect.getsource(pool_wiring)
    assert "/api/ps" not in src
    assert "/api/generate" not in src


def test_si_v1_models_envelope_parsed_by_catalog_inventory_and_pool():
    """BLOCKING (2) + Round 3: real SI /v1/models and /v1/sonder/health envelopes work everywhere."""
    from sonder_runtime.domain.model_catalog import catalog_names, catalog_records, installed_records
    from sonder_runtime.adapters.model_inventory import inventory_rows
    from sonder_runtime.adapters.inference import ollama_pool
    from sonder_runtime.adapters.inference.model_context_probe import (
        extract_chat_fitness_payload,
        parse_model_metadata,
    )
    from sonder_runtime.domain.chat_model_fitness import unfit_reason

    si_models = {
        "object": "list",
        "data": [
            {
                "id": "qwen3.6:35b",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": True,
                    "synthetic": False,
                    "runtime": {
                        "gpu_memory": {"status": "ok", "spilled": False},
                        "context": {
                            "policy": "fit",
                            "configured_ctx": 65536,
                            "fitted_ctx": 32768,
                            "fit_attempts": 1,
                            "outcome": "fitted",
                        },
                        "warnings": [],
                    },
                    "profile": {
                        "name": "qwen3.6:35b",
                        "backend": "llamacpp",
                        "context_length": 32768,
                        "configured_context_length": 65536,
                        "parallel": 1,
                        "cache_type_k": "q8_0",
                        "cache_type_v": "q8_0",
                        "flash_attn": "on",
                        "capabilities": ["speculative"],
                        "upstream_capabilities": ["tools", "speculative"],
                        "speculative_types": ["ngram-mod"],
                    },
                },
            },
            {
                "id": "nomic-embed-text:latest",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": False,
                    "synthetic": False,
                    "profile": {
                        "name": "nomic-embed-text:latest",
                        "backend": "llamacpp",
                        "context_length": 2048,
                        "capabilities": [],
                        "upstream_capabilities": [],
                    },
                },
            },
            {
                "id": "tiny-chat:latest",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": False,
                    "synthetic": False,
                    "runtime": {
                        "context": {
                            "policy": "fit",
                            "configured_ctx": 512,
                            "fitted_ctx": 512,
                            "fit_attempts": 1,
                            "outcome": "fitted",
                        },
                    },
                    "profile": {
                        "name": "tiny-chat:latest",
                        "backend": "llamacpp",
                        "context_length": 512,
                        "capabilities": [],
                        "upstream_capabilities": [],
                    },
                },
            },
        ],
        "sonder": {"api_version": 1},
    }
    assert catalog_names(si_models) == ["nomic-embed-text:latest", "qwen3.6:35b", "tiny-chat:latest"]
    recs = catalog_records(si_models)
    assert [name for name, _ in recs] == ["nomic-embed-text:latest", "qwen3.6:35b", "tiny-chat:latest"]
    assert recs[1][1]["name"] == "qwen3.6:35b"
    inst = installed_records(si_models)
    assert [name for name, _ in inst] == ["qwen3.6:35b", "nomic-embed-text:latest", "tiny-chat:latest"]

    inv = inventory_rows(si_models, "/v1/models")
    assert len(inv) == 3
    assert inv[0]["name"] == "qwen3.6:35b"

    assert ollama_pool._model_names(si_models) == (
        "nomic-embed-text:latest", "qwen3.6:35b", "tiny-chat:latest",
    )

    # parse_model_metadata reads real SI runtime.context.fitted_ctx and profile.context_length.
    ctx, _param, _geom, declared = parse_model_metadata(si_models, "qwen3.6:35b")
    assert ctx == 32768
    assert declared == 32768

    # Chat-fitness gate unwraps the matching data[] row:
    # - real SI ['speculative'] profile stays fit ("");
    # - tiny-context SI model (512 < 2048) is rejected;
    # - real SI /v1/models emits only id/object/owned_by/sonder (server_endpoints.cpp:511-512,
    #   launch_profile.cpp:902-921) with no embedding-only capability field, so an embedding
    #   row carries no negative fitness evidence and returns "" (only positive evidence excludes).
    assert unfit_reason(extract_chat_fitness_payload(si_models, "qwen3.6:35b")) == ""
    assert unfit_reason(extract_chat_fitness_payload(si_models, "nomic-embed-text:latest")) == ""
    assert "minimum" in unfit_reason(extract_chat_fitness_payload(si_models, "tiny-chat:latest")).lower()

    # Prober reads /v1/sonder/health residency state/resident flags (never counting lazy/evicted rows as loaded)
    # and extracts per-model context from real /v1/models runtime.context.fitted_ctx / profile.context_length.
    si_health = {
        "status": "ready",
        "api_version": 1,
        "version": "1.0.0",
        "models": [
            {"id": "qwen3.6:35b", "backend": "llamacpp", "default": True, "state": "resident", "resident": True},
            {"id": "nomic-embed-text:latest", "backend": "llamacpp", "default": False, "state": "lazy", "resident": False},
            {"id": "tiny-chat:latest", "backend": "llamacpp", "default": False, "state": "evicted", "resident": False},
        ],
    }

    class _Resp:
        def __init__(self, body):
            self._body = json.dumps(body).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return self._body

    def fake_open(req, timeout=2.0, allow_remote=False):
        if req.full_url.endswith("/v1/sonder/health"):
            return _Resp(si_health)
        if req.full_url.endswith("/v1/models"):
            return _Resp(si_models)
        raise AssertionError(f"unexpected URL: {req.full_url}")

    prober = ollama_pool._default_capability_prober(allow_remote=False, open_url=fake_open)
    result = prober("http://127.0.0.1:11437")
    assert "qwen3.6:35b" in result["models"]
    assert result["loaded_models"] == ("qwen3.6:35b",)
    assert "nomic-embed-text:latest" not in result["loaded_models"]
    assert "tiny-chat:latest" not in result["loaded_models"]
    assert result["model_contexts"]["qwen3.6:35b"] == 32768
    assert result["model_contexts"]["nomic-embed-text:latest"] == 2048
    assert result["model_contexts"]["tiny-chat:latest"] == 512


def test_server_chat_model_unfit_reason_handles_real_si_models(monkeypatch):
    """Round 5: _CHAT_FITNESS uses real SI /v1/models rows (id/object/owned_by/sonder only): keeps ['speculative'] fit, rejects tiny-context (<2048), and admits rows without negative evidence."""
    import server as srv

    si_models = {
        "object": "list",
        "data": [
            {
                "id": "nomic-embed-text:latest",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": False,
                    "synthetic": False,
                    "profile": {
                        "name": "nomic-embed-text:latest",
                        "backend": "llamacpp",
                        "context_length": 2048,
                        "capabilities": [],
                        "upstream_capabilities": [],
                    },
                },
            },
            {
                "id": "qwen3.8:27b",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": True,
                    "synthetic": False,
                    "runtime": {"context": {"fitted_ctx": 32768}},
                    "profile": {
                        "name": "qwen3.8:27b",
                        "backend": "llamacpp",
                        "context_length": 32768,
                        "capabilities": ["speculative"],
                        "upstream_capabilities": ["tools", "speculative"],
                        "speculative_types": ["ngram-mod"],
                    },
                },
            },
            {
                "id": "tiny-model:latest",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "default": False,
                    "synthetic": False,
                    "runtime": {"context": {"fitted_ctx": 512}},
                    "profile": {
                        "name": "tiny-model:latest",
                        "backend": "llamacpp",
                        "context_length": 512,
                        "capabilities": [],
                        "upstream_capabilities": [],
                    },
                },
            },
        ],
    }
    monkeypatch.setattr(srv, "_get", lambda path, **_kw: si_models if path == "/v1/models" else {})
    srv._CHAT_FITNESS._cache.clear()
    try:
        assert srv.chat_model_unfit_reason("qwen3.8:27b") == ""
        # Real SI /v1/models emits no embedding-only capability marker (server_endpoints.cpp:511-512),
        # so chat_model_fitness admits the row when no negative evidence is present.
        assert srv.chat_model_unfit_reason("nomic-embed-text:latest") == ""
        tiny_reason = srv.chat_model_unfit_reason("tiny-model:latest")
        assert tiny_reason and "minimum" in tiny_reason.lower()
    finally:
        srv._CHAT_FITNESS._cache.clear()


def test_cloud_metadata_show_reads_real_si_fitted_ctx_and_honors_api_key_file(tmp_path, monkeypatch):
    """Round 3: OllamaCloudMetadata reads sonder.runtime.context.fitted_ctx and api_key_file."""
    key_file = tmp_path / "si.key"
    key_file.write_text("file-bearer-token-99\n", encoding="utf-8")
    monkeypatch.delenv("SONDER_INFERENCE_API_KEY", raising=False)
    monkeypatch.setenv("SONDER_INFERENCE_API_KEY_FILE", str(key_file))

    seen_headers = []
    si_models = {
        "object": "list",
        "data": [
            {
                "id": "kimi-k2.5:cloud",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "ollama_cloud",
                    "default": False,
                    "synthetic": False,
                    "runtime": {
                        "context": {
                            "policy": "fit",
                            "configured_ctx": 262144,
                            "fitted_ctx": 131072,
                            "fit_attempts": 1,
                            "outcome": "fitted",
                        },
                    },
                    "profile": {"context_length": 131072},
                },
            },
        ],
        "sonder": {
            "api_version": 1,
            "backends": [{"name": "ollama_cloud", "capabilities": ["chat", "tools"]}],
        },
    }

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return json.dumps(si_models).encode("utf-8")

    def fake_open(req, timeout=5.0, allow_remote=None):
        seen_headers.append(dict(req.header_items()))
        return _Resp()

    client = OllamaCloudMetadata("http://127.0.0.1:11437", opener=fake_open)
    result = client.show("kimi-k2.5:cloud")
    assert result.status == ProbeStatus.LIVE
    assert result.context_length == 131072
    assert seen_headers[0].get("Authorization") == "Bearer file-bearer-token-99"


def _real_si_health(
    *,
    backend: str = "ollama_cloud",
    capabilities: list[str] | None = None,
    models: list[dict] | None = None,
) -> dict:
    """Real Sonder Inference ``/v1/sonder/health`` shape (``server_endpoints.cpp``)."""
    caps = capabilities if capabilities is not None else ["streaming", "remote_process", "tool_calling"]
    model_rows = (
        models
        if models is not None
        else [{"id": "gpt-oss:120b", "backend": backend, "default": True, "state": "unloaded", "resident": False}]
    )
    return {
        "status": "ready",
        "api_version": 1,
        "version": "0.2.0",
        "commit": "abc1234",
        "abi_version": 1,
        "instance_id": "inst-cloud",
        "node_id": "node-local",
        "uptime_s": 5,
        "synthetic": False,
        "auth_required": False,
        "backends": [{"name": backend, "available": True, "capabilities": caps}],
        "models": model_rows,
    }


def test_real_si_health_default_model_enforces_cloud_consent_across_operations():
    """M12-02: real SI /v1/sonder/health (backends[], models[].default) gates model='default'."""
    posts = []
    health = _real_si_health(backend="ollama_cloud")

    def fake_get(url, headers, timeout):
        if url.endswith("/v1/sonder/health"):
            return 200, json.dumps(health).encode("utf-8")
        return 404, b"{}"

    def fake_post(url, body, headers, timeout):
        posts.append((url, body, headers))
        return {
            "id": "chatcmpl-default",
            "model": "gpt-oss:120b",
            "choices": [{"message": {"role": "assistant", "content": "cloud default ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }

    # SONDER_INFERENCE_MODEL intentionally unset -> resolves to DEFAULT_MODEL ("default").
    gw = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=fake_get,
        transport=fake_post,
    )
    local_ctx = local_owner_context(correlation_id="m12-02-local", cloud_allowed=False)
    cloud_ctx = local_owner_context(correlation_id="m12-02-cloud", cloud_allowed=True)

    with pytest.raises(Forbidden, match="cloud"):
        gw.generate(ModelRequest(prompt="secret", tier="code"), local_ctx)
    with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
        gw.generate(ModelRequest(prompt="hello", tier="code"), cloud_ctx)
    with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
        gw.score([("q", "d")], context=cloud_ctx)
    with pytest.raises(Forbidden, match="remote cloud provider"):
        gw.post_tokenize("default", "secret", timeout=2.0, context=cloud_ctx)
    with pytest.raises(Forbidden, match="remote cloud provider"):
        gw.detokenize([1, 2, 3], context=cloud_ctx)
    assert posts == []

    # Empty models list with backends[].name == "ollama_cloud" must also fail closed.
    empty_models_health = _real_si_health(backend="ollama_cloud", models=[])
    gw_empty = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda url, h, t: (200, json.dumps(empty_models_health).encode("utf-8")),
        transport=fake_post,
    )
    with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
        gw_empty.generate(ModelRequest(prompt="hello", tier="code"), cloud_ctx)
    assert posts == []

    # With both cloud_allowed=True and SONDER_ALLOW_CLOUD=1, default model call succeeds.
    gw_allowed = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437", "SONDER_ALLOW_CLOUD": "1"},
        get_transport=fake_get,
        transport=fake_post,
    )
    resp = gw_allowed.generate(ModelRequest(prompt="hello", tier="code"), cloud_ctx)
    assert resp.text == "cloud default ok"
    assert len(posts) == 1
    assert posts[0][1]["model"] == "default"
    assert "X-Sonder-Local-Only" not in posts[0][2]


def test_real_si_health_ollama_cloud_named_default_model_refused_even_local_only():
    """M12-02: --backend ollama serving a :cloud default model must refuse model='default'."""
    posts = []
    cloud_default_health = _real_si_health(
        backend="ollama",
        capabilities=["streaming", "remote_process"],
        models=[
            {"id": "gpt-oss:120b:cloud", "backend": "ollama", "default": True, "state": "resident"},
            {"id": "qwen3:8b", "backend": "ollama", "default": False, "state": "resident"},
        ],
    )
    local_default_health = _real_si_health(
        backend="ollama",
        capabilities=["streaming", "remote_process"],
        models=[
            {"id": "qwen3:8b", "backend": "ollama", "default": True, "state": "resident"},
            {"id": "gpt-oss:120b:cloud", "backend": "ollama", "default": False, "state": "resident"},
        ],
    )

    def fake_post(url, body, headers, timeout):
        posts.append((url, body, headers))
        return {
            "id": "chatcmpl-local",
            "model": "qwen3:8b",
            "choices": [{"message": {"role": "assistant", "content": "local ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }

    local_ctx = local_owner_context(correlation_id="m12-02-ollama-local", cloud_allowed=False)
    cloud_ctx = local_owner_context(correlation_id="m12-02-ollama-cloud", cloud_allowed=True)

    gw_cloud_default = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda u, h, t: (200, json.dumps(cloud_default_health).encode("utf-8")),
        transport=fake_post,
    )
    with pytest.raises(Forbidden, match="cloud"):
        gw_cloud_default.generate(ModelRequest(prompt="secret", tier="code"), local_ctx)
    with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
        gw_cloud_default.generate(ModelRequest(prompt="hello", tier="code"), cloud_ctx)
    assert posts == []

    # When the default model is local and only a non-default model has :cloud, default succeeds.
    gw_local_default = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda u, h, t: (200, json.dumps(local_default_health).encode("utf-8")),
        transport=fake_post,
    )
    resp = gw_local_default.generate(ModelRequest(prompt="hello", tier="code"), local_ctx)
    assert resp.text == "local ok"
    assert len(posts) == 1


def test_real_si_health_embed_and_rerank_enforce_remote_cloud_consent():
    """M12-02: _embed_here and _rerank_here enforce remote cloud consent before POST."""
    posts = []
    embed_health = _real_si_health(
        backend="ollama_cloud",
        capabilities=["streaming", "remote_process", "embeddings", "reranking"],
        models=[{"id": "cloud-vec", "backend": "ollama_cloud", "default": True, "state": "unloaded"}],
    )
    ollama_cloud_embed_health = _real_si_health(
        backend="ollama",
        capabilities=["streaming", "remote_process", "embeddings", "reranking"],
        models=[{"id": "nomic-embed:cloud", "backend": "ollama", "default": True, "state": "resident"}],
    )
    local_llamaserver_health = _real_si_health(
        backend="llamaserver",
        capabilities=["streaming", "remote_process", "embeddings", "reranking"],
        models=[{"id": "bge-m3", "backend": "llamaserver", "default": True, "state": "resident"}],
    )

    def fake_post(url, body, headers, timeout):
        posts.append((url, body, headers))
        if url.endswith("/v1/embeddings"):
            return {
                "object": "list",
                "model": body["model"] if body["model"] != "default" else "bge-m3",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.5, 0.25]}],
                "sonder": {"api_version": 1},
            }
        if url.endswith("/v1/rerank"):
            return {
                "model": body["model"] if body["model"] != "default" else "bge-m3",
                "results": [{"index": 0, "relevance_score": 0.9}],
                "sonder": {"api_version": 1},
            }
        raise AssertionError(f"unexpected URL: {url}")

    local_ctx = local_owner_context(correlation_id="m12-02-er-local", cloud_allowed=False)
    cloud_ctx = local_owner_context(correlation_id="m12-02-er-cloud", cloud_allowed=True)

    gw_cloud = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda u, h, t: (200, json.dumps(embed_health).encode("utf-8")),
        transport=fake_post,
    )
    for model_arg in (None, "cloud-vec"):
        with pytest.raises(Forbidden, match="cloud"):
            gw_cloud.embed(["secret doc"], local_ctx, model=model_arg)
        with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
            gw_cloud.embed(["doc"], cloud_ctx, model=model_arg)
        with pytest.raises(Forbidden, match="cloud"):
            gw_cloud.rerank("secret query", ["secret doc"], local_ctx, model=model_arg)
        with pytest.raises(Forbidden, match="SONDER_ALLOW_CLOUD"):
            gw_cloud.rerank("query", ["doc"], cloud_ctx, model=model_arg)
    assert posts == []

    # Loopback --backend ollama serving a :cloud default model must also refuse embed/rerank.
    gw_ollama_cloud_name = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda u, h, t: (200, json.dumps(ollama_cloud_embed_health).encode("utf-8")),
        transport=fake_post,
    )
    with pytest.raises(Forbidden, match="cloud"):
        gw_ollama_cloud_name.embed(["secret doc"], local_ctx)
    with pytest.raises(Forbidden, match="cloud"):
        gw_ollama_cloud_name.rerank("secret query", ["secret doc"], local_ctx)
    assert posts == []

    # Opt-in allows embed and rerank through to ollama_cloud.
    gw_cloud_allowed = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437", "SONDER_ALLOW_CLOUD": "1"},
        get_transport=lambda u, h, t: (200, json.dumps(embed_health).encode("utf-8")),
        transport=fake_post,
    )
    embs = gw_cloud_allowed.embed(["doc"], cloud_ctx, model="cloud-vec")
    assert len(embs) == 1
    ranked = gw_cloud_allowed.rerank("query", ["doc"], cloud_ctx, model="cloud-vec")
    assert len(ranked) == 1
    assert len(posts) == 2

    # Local llamaserver advertising remote_process must NOT be misclassified as cloud.
    gw_local_ls = SonderInferenceGateway(
        env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"},
        get_transport=lambda u, h, t: (200, json.dumps(local_llamaserver_health).encode("utf-8")),
        transport=fake_post,
    )
    assert len(gw_local_ls.embed(["local doc"], local_ctx)) == 1
    assert len(gw_local_ls.rerank("local query", ["local doc"], local_ctx)) == 1
    assert len(posts) == 4


def test_is_remote_cloud_model_mixed_backends_and_latest_alias():
    """M12-02: mixed-backend health distinguishes local vs cloud models and fails closed on unknown."""
    gw = SonderInferenceGateway(env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:11437"})
    mixed_doc = {
        "status": "ready",
        "api_version": 1,
        "backends": [
            {"name": "llamacpp", "available": True, "capabilities": ["streaming"]},
            {"name": "ollama_cloud", "available": True, "capabilities": ["streaming", "remote_process"]},
        ],
        "models": [
            {"id": "qwen3-8b", "backend": "llamacpp", "default": True},
            {"id": "gpt-oss", "backend": "ollama_cloud", "default": False},
        ],
    }
    assert gw._is_remote_cloud_model(mixed_doc, "default") is False
    assert gw._is_remote_cloud_model(mixed_doc, "qwen3-8b") is False
    assert gw._is_remote_cloud_model(mixed_doc, "gpt-oss") is True
    assert gw._is_remote_cloud_model(mixed_doc, "gpt-oss:latest") is True
    # Model unlisted on a server advertising ollama_cloud fails closed.
    assert gw._is_remote_cloud_model(mixed_doc, "unlisted-model") is True
    # Model row omitting backend still falls back to backends[].
    omitted_row_backend = {
        "status": "ready",
        "api_version": 1,
        "backends": [{"name": "ollama_cloud", "available": True, "capabilities": ["streaming"]}],
        "models": [{"id": "gpt-oss:120b", "default": True}],
    }
    assert gw._is_remote_cloud_model(omitted_row_backend, "default") is True
    assert gw._is_remote_cloud_model(omitted_row_backend, "gpt-oss:120b") is True


def test_ollama_cloud_metadata_reads_real_si_health_and_row_capabilities():
    """M12-08: real SI /v1/models omits outer sonder.backends; capabilities come from /v1/sonder/health and row sonder."""
    seen_paths: list[str] = []
    real_si_models = {
        "object": "list",
        "data": [
            {
                "id": "gpt-oss:120b",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "ollama_cloud",
                    "default": True,
                    "synthetic": False,
                    "capabilities": ["fim"],
                    "runtime": {"context": {"fitted_ctx": 131072}},
                    "profile": {"family": "gpt-oss", "parameter_size": "120B", "context_length": 131072},
                },
            },
        ],
        # Real SI build_models_body emits health_features here, never "backends".
        "sonder": {"api_version": 1, "features": ["responses"], "pins": {}},
    }
    real_si_health = _real_si_health(
        backend="ollama_cloud",
        capabilities=["streaming", "remote_process", "tool_calling"],
    )

    class _Resp:
        status = 200

        def __init__(self, payload: dict) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return self._raw

    def fake_open(req, timeout=5.0, allow_remote=None):
        seen_paths.append(req.full_url)
        if req.full_url.endswith("/v1/models"):
            return _Resp(real_si_models)
        if req.full_url.endswith("/v1/sonder/health"):
            return _Resp(real_si_health)
        raise AssertionError(f"unexpected URL: {req.full_url}")

    client = OllamaCloudMetadata("http://127.0.0.1:11437", opener=fake_open)
    probe = client.show("gpt-oss:120b")
    assert probe.status is ProbeStatus.LIVE
    assert probe.context_length == 131072
    assert probe.capabilities == ("streaming", "remote_process", "tool_calling", "fim")
    assert probe.family == "gpt-oss"
    assert probe.parameters == "120B"

    # Second show reuses cached /v1/sonder/health instead of refetching it.
    probe2 = client.show("gpt-oss:120b")
    assert probe2.capabilities == ("streaming", "remote_process", "tool_calling", "fim")
    assert sum(1 for u in seen_paths if u.endswith("/v1/sonder/health")) == 1

    # Graceful degradation when /v1/sonder/health returns 404: row sonder.capabilities still preserved.
    def fake_open_no_health(req, timeout=5.0, allow_remote=None):
        if req.full_url.endswith("/v1/models"):
            return _Resp(real_si_models)
        raise urllib.error.HTTPError(
            req.full_url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"{}")  # type: ignore[arg-type]
        )

    fallback_probe = OllamaCloudMetadata(
        "http://127.0.0.1:11437", opener=fake_open_no_health
    ).show("gpt-oss:120b")
    assert fallback_probe.status is ProbeStatus.LIVE
    assert fallback_probe.capabilities == ("fim",)


def test_ollama_cloud_metadata_parses_health_model_retirement_error():
    """M12-08: retirement notices emitted on /v1/sonder/health models[] are parsed into ProbeStatus.RETIRED."""
    retirement_notice = (
        "deepseek-v4-flash:0731 was retired on September 25, 2026. "
        "Try glm-5.3-flash:cloud. (ref: 59bcf5d7-6731-4254-858b-f8c8705b9dbe)"
    )
    models_body = {
        "object": "list",
        "data": [
            {
                "id": "deepseek-v4-flash:cloud",
                "object": "model",
                "owned_by": "sonder-inference",
                "sonder": {"backend": "ollama_cloud", "default": False, "synthetic": False},
            },
        ],
        "sonder": {"api_version": 1, "features": []},
    }
    health_body = _real_si_health(
        backend="ollama_cloud",
        models=[
            {
                "id": "deepseek-v4-flash:cloud",
                "backend": "ollama_cloud",
                "default": False,
                "error": retirement_notice,
            },
            {
                "id": "unlisted-retired:cloud",
                "backend": "ollama_cloud",
                "default": False,
                "error": retirement_notice,
            },
        ],
    )

    class _Resp:
        status = 200

        def __init__(self, payload: dict) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return self._raw

    def fake_open(req, timeout=5.0, allow_remote=None):
        if req.full_url.endswith("/v1/models"):
            return _Resp(models_body)
        if req.full_url.endswith("/v1/sonder/health"):
            return _Resp(health_body)
        raise AssertionError(f"unexpected URL: {req.full_url}")

    client = OllamaCloudMetadata("http://127.0.0.1:11437", opener=fake_open)
    listed = client.show("deepseek-v4-flash:cloud")
    assert listed.status is ProbeStatus.RETIRED
    assert listed.retirement is not None
    assert listed.retirement.provider_name == "deepseek-v4-flash:0731"
    assert listed.retirement.suggestion == "glm-5.3-flash:cloud"

    unlisted = client.show("unlisted-retired:cloud")
    assert unlisted.status is ProbeStatus.RETIRED
    assert unlisted.retirement is not None
    assert unlisted.retirement.suggestion == "glm-5.3-flash:cloud"

