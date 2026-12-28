"""Orrery as a tier model: FIM client, ``code_infill`` MCP tool, sampling row, tool loop.

Orrery checkpoints speak the Qwen2.5/Qwen3 conventions (ChatML, Hermes
``<tool_call>``, PSM fill-in-the-middle), so nothing here is Orrery-specific
except the sampling-defaults row.  Everything runs against an in-memory fake
Sonder Inference server.
"""
from __future__ import annotations

import json
import urllib.error
from datetime import datetime, timezone

import pytest

from sonder_runtime.adapters.inference.code_infill_gateway import (
    SonderInferenceCodeInfillGateway,
    find_sonder_inference_gateway,
)
from sonder_runtime.adapters.inference.request_tuning import (
    apply_sampling_defaults,
    sampling_families,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
    fim_supported,
)
from sonder_runtime.application.chat.provider_bridge import UnsupportedProviderFeature
from sonder_runtime.application.code_infill import CodeInfillService
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.ports.code_infill import CodeInfillRequest
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.bootstrap import code_infill_agent_tools
from sonder_runtime.domain.common.errors import DependencyUnavailable, InvalidInput

MODEL = "orrery-150m-code"


def _health(*, capabilities=("streaming", "fim", "tool_calling"), models=(MODEL,)):
    return {
        "status": "ready",
        "api_version": 1,
        "synthetic": False,
        "backends": [{"name": "llamaserver", "available": True, "capabilities": list(capabilities)}],
        "models": [{"id": m, "backend": "llamaserver", "default": i == 0} for i, m in enumerate(models)],
        "sonder": {"api_version": 1, "features": []},
    }


def _completion(text="    return a + b\n", *, model=MODEL):
    return {
        "id": "cmpl-1",
        "object": "text_completion",
        "model": model,
        "choices": [{"index": 0, "text": text, "finish_reason": "stop"}],
        "sonder": {"api_version": 1},
    }


class FakeServer:
    def __init__(self, *, health=None, handlers=None):
        self.health = _health() if health is None else health
        self.handlers = handlers or {}
        self.posts: list[tuple[str, dict]] = []

    def get(self, url, headers, timeout):
        if "/v1/sonder/health" in url:
            return 200, json.dumps(self.health).encode("utf-8")
        return 404, b"{}"

    def post(self, url, payload, headers, timeout):
        path = "/" + url.split("/", 3)[3]
        self.posts.append((path, json.loads(json.dumps(payload))))
        result = self.handlers[path](payload)
        if isinstance(result, BaseException):
            raise result
        return result


def _gateway(server, *, tiers="code=%s" % MODEL, env=None):
    config = SonderInferenceConfig(
        base_url="http://127.0.0.1:11437", model="default",
        tier_models={"code": MODEL} if tiers else {},
    )
    return SonderInferenceGateway(
        config, transport=server.post, get_transport=server.get, env=env or {},
        wall_clock=lambda: datetime(2026, 12, 3, tzinfo=timezone.utc),
    )


def _ctx():
    return local_owner_context(correlation_id="orrery-test", source="mcp", timeout_seconds=30.0)


def _http_400(message):
    body = json.dumps({"error": {"code": "invalid_request", "message": message}}).encode("utf-8")
    import io
    return urllib.error.HTTPError(
        "http://127.0.0.1:11437/v1/completions", 400, "Bad Request", {}, io.BytesIO(body),
    )


# -- A. FIM client -------------------------------------------------------------


def test_fim_capability_is_read_like_the_other_markers():
    assert fim_supported(_health(), model=MODEL) is True
    assert fim_supported(_health(capabilities=("streaming",)), model=MODEL) is False
    assert fim_supported(None) is False
    per_model = _health(capabilities=("streaming",))
    per_model["models"][0]["capabilities"] = ["fim"]
    assert fim_supported(per_model, model=MODEL) is True
    assert _gateway(FakeServer()).supports_fim(tier="code") is True
    assert _gateway(FakeServer(health=_health(capabilities=("streaming",)))).supports_fim(tier="code") is False


def test_infill_posts_suffix_to_v1_completions_on_the_bound_tier_model():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    gateway = _gateway(server)
    result = gateway.infill(
        CodeInfillRequest(prefix="def add(a, b):\n", suffix="\n\nprint(add(1, 2))\n",
                          max_tokens=32, temperature=0.2, stop=("\n\n",)),
        _ctx(),
    )
    assert result.text == "    return a + b\n"
    assert result.model == MODEL and result.endpoint == "/v1/completions"
    assert result.finish_reason == "stop"
    (path, body), = server.posts
    assert path == "/v1/completions"
    assert body["model"] == MODEL
    assert body["prompt"] == "def add(a, b):\n"
    assert body["suffix"] == "\n\nprint(add(1, 2))\n"
    assert body["max_tokens"] == 32 and body["temperature"] == 0.2
    assert body["stop"] == ["\n\n"] and body["stream"] is False


def test_infill_sampling_defaults_apply_only_when_enabled():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    env = {"SONDER_INFERENCE_SAMPLING_DEFAULTS": "on"}
    _gateway(server, env=env).infill(CodeInfillRequest(prefix="x = "), _ctx())
    body = server.posts[0][1]
    assert (body["temperature"], body["top_p"], body["top_k"], body["repeat_penalty"]) == (0.2, 0.95, 40, 1.05)


def test_infill_refuses_clearly_when_fim_is_not_advertised_and_posts_nothing():
    server = FakeServer(health=_health(capabilities=("streaming",)),
                        handlers={"/v1/completions": lambda payload: _completion()})
    with pytest.raises(UnsupportedProviderFeature) as caught:
        _gateway(server).infill(CodeInfillRequest(prefix="def f():\n"), _ctx())
    assert "fim" in str(caught.value) and MODEL in str(caught.value)
    assert server.posts == []


def test_infill_falls_back_to_infill_endpoint_only_when_suffix_is_rejected():
    server = FakeServer(handlers={
        "/v1/completions": lambda payload: _http_400("suffix is not supported by this backend"),
        "/infill": lambda payload: {"content": "42", "model": MODEL, "stop_type": "eos"},
    })
    result = _gateway(server).infill(
        CodeInfillRequest(prefix="x = ", suffix="\nprint(x)\n", max_tokens=8), _ctx(),
    )
    assert result.text == "42" and result.endpoint == "/infill" and result.model == MODEL
    assert [path for path, _ in server.posts] == ["/v1/completions", "/infill"]
    fallback = server.posts[1][1]
    assert fallback["input_prefix"] == "x = " and fallback["input_suffix"] == "\nprint(x)\n"
    assert fallback["n_predict"] == 8


def _fallback_server(reply):
    return FakeServer(handlers={
        "/v1/completions": lambda payload: _http_400("suffix is not supported by this backend"),
        "/infill": lambda payload: reply,
    })


def test_infill_fallback_rejects_a_substituted_model():
    server = _fallback_server({"content": "42", "model": "other-model", "stop_type": "eos"})
    with pytest.raises(DependencyUnavailable) as caught:
        _gateway(server).infill(CodeInfillRequest(prefix="x = ", model=MODEL), _ctx())
    assert "other-model" in str(caught.value)


def test_infill_fallback_rejects_a_reply_that_names_no_model():
    server = _fallback_server({"content": "42", "stop_type": "eos"})
    with pytest.raises(DependencyUnavailable):
        _gateway(server).infill(CodeInfillRequest(prefix="x = "), _ctx())
    server = _fallback_server({"content": "42", "stop_type": "eos"})
    with pytest.raises(DependencyUnavailable):
        _gateway(server).infill(CodeInfillRequest(prefix="x = ", model=MODEL), _ctx())


def test_infill_fallback_rejects_an_incompatible_api_version():
    server = _fallback_server({"content": "42", "model": MODEL, "sonder": {"api_version": 99}})
    with pytest.raises(DependencyUnavailable):
        _gateway(server).infill(CodeInfillRequest(prefix="x = "), _ctx())


def test_infill_does_not_fall_back_on_unrelated_bad_requests():
    server = FakeServer(handlers={
        "/v1/completions": lambda payload: _http_400("max_tokens exceeds the context window"),
        "/infill": lambda payload: {"content": "never"},
    })
    with pytest.raises(InvalidInput):
        _gateway(server).infill(CodeInfillRequest(prefix="x = "), _ctx())
    assert [path for path, _ in server.posts] == ["/v1/completions"]


def test_infill_rejects_a_response_without_choices_text():
    server = FakeServer(handlers={"/v1/completions": lambda payload: {"model": MODEL, "choices": [{}]}})
    with pytest.raises(DependencyUnavailable):
        _gateway(server).infill(CodeInfillRequest(prefix="x = "), _ctx())


@pytest.mark.parametrize("kwargs", [
    {"prefix": "", "suffix": "  "},
    {"prefix": 5},
    {"prefix": "x", "max_tokens": 0},
    {"prefix": "x", "max_tokens": 10**6},
    {"prefix": "x", "temperature": 9.0},
    {"prefix": "x", "stop": ("",)},
    {"prefix": "x", "stop": ("a",) * 9},
    {"prefix": "x", "tier": " "},
])
def test_infill_request_validation_happens_before_any_io(kwargs):
    with pytest.raises(ValueError):
        CodeInfillRequest(**kwargs)


# -- B. code_infill MCP tool ---------------------------------------------------


class FakeMcp:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorate


class FakeRuntime:
    def __init__(self, service):
        self._APP_GRAPH = type("Graph", (), {"code_infill": service})()


_BLOCKED = "astra-cyber-35b-a3b:latest"


def _bindings(code="sonder_inference", default="sonder_inference"):
    from sonder_runtime.adapters.provider_bindings import ProviderBindings
    return ProviderBindings(
        default_generation_provider=default,
        tier_providers={"fast": "sonder_inference", "general": "sonder_inference", "code": code,
                        "reasoning": "sonder_inference", "vision": "sonder_inference"},
        embedding_provider="sonder_inference",
    )


def _checked(server, *, bindings=None):
    """The ToolLaneGateway the composition root hands the application, over a dispatch map."""
    from types import SimpleNamespace
    from sonder_runtime.adapters.tool_lane_gateway import ToolLaneGateway
    raw = type("Dispatch", (), {"_providers": {"sonder_inference": _gateway(server)}})()
    return ToolLaneGateway(
        raw, resolve_target=lambda selector, _hint=None: SimpleNamespace(tier_label=None, model=None),
        bindings=bindings or _bindings(),
    )


def _tool(server):
    gateway = _checked(server)
    service = CodeInfillService(SonderInferenceCodeInfillGateway(gateway))
    mcp = FakeMcp()
    records = []
    code_infill_agent_tools.register(
        mcp, lambda name, args, **kw: records.append((name, args, kw)),
        runtime=lambda: FakeRuntime(service),
    )
    return mcp, records


def test_code_infill_tool_schema_is_registered_with_a_read_only_description():
    mcp, _ = _tool(FakeServer())
    import inspect
    fn = mcp.tools["code_infill"]
    params = inspect.signature(fn).parameters
    assert list(params) == ["prefix", "suffix", "language", "max_tokens", "tier"]
    assert params["tier"].default == "code" and params["max_tokens"].default == 128
    assert params["prefix"].default is inspect.Parameter.empty
    assert "Read-only" in fn.__doc__ and "never writes" in fn.__doc__


def test_code_infill_tool_returns_json_and_records_without_the_code():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    mcp, records = _tool(server)
    out = json.loads(mcp.tools["code_infill"]("def add(a, b):\n", "\n", language="python"))
    assert out["ok"] is True and out["text"] == "    return a + b\n"
    assert out["model"] == MODEL and out["tier"] == "code" and out["language"] == "python"
    (name, args, kw), = records
    assert name == "code_infill" and kw["ok"] is True
    assert "def add" not in json.dumps(args) and args["prefix_chars"] == len("def add(a, b):\n")


_SPEC_STOP = ["<bos>", "<eos>", "<|fim_pad|>", "<|file_sep|>"]


def test_code_infill_tool_sends_the_spec_stop_sequences_on_v1_completions():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    mcp, _ = _tool(server)
    out = json.loads(mcp.tools["code_infill"]("def add(a, b):\n", "\n"))
    assert out["ok"] is True
    (path, body), = server.posts
    assert path == "/v1/completions" and body["stop"] == _SPEC_STOP


def test_code_infill_tool_sends_the_spec_stop_sequences_on_infill_fallback():
    server = FakeServer(handlers={
        "/v1/completions": lambda payload: _http_400("suffix is not supported by this backend"),
        "/infill": lambda payload: {"content": "42", "model": MODEL, "stop_type": "eos"},
    })
    mcp, _ = _tool(server)
    out = json.loads(mcp.tools["code_infill"]("x = ", "\nprint(x)\n"))
    assert out["ok"] is True and out["endpoint"] == "/infill"
    assert [path for path, _ in server.posts] == ["/v1/completions", "/infill"]
    assert all(body["stop"] == _SPEC_STOP for _, body in server.posts)


def test_code_infill_tool_reports_unsupported_server_as_an_error_string():
    server = FakeServer(health=_health(capabilities=("streaming",)), handlers={})
    mcp, records = _tool(server)
    out = mcp.tools["code_infill"]("def f():\n")
    assert out.startswith("ERROR: code_infill:") and "fim" in out
    assert records[0][2]["ok"] is False and server.posts == []


def test_code_infill_tool_reports_invalid_arguments_and_missing_composition():
    mcp, _ = _tool(FakeServer())
    assert mcp.tools["code_infill"]("x", max_tokens=0).startswith("ERROR: code_infill:")
    assert mcp.tools["code_infill"]("x", language="bad lang!").startswith("ERROR: code_infill:")
    bare = FakeMcp()
    code_infill_agent_tools.register(bare, None, runtime=lambda: object())
    assert "not composed" in bare.tools["code_infill"]("x")


def test_adapter_refuses_when_no_sonder_inference_provider_is_composed():
    adapter = SonderInferenceCodeInfillGateway(object())
    assert find_sonder_inference_gateway(object()) is None
    with pytest.raises(UnsupportedProviderFeature):
        adapter.infill(CodeInfillRequest(prefix="x"), _ctx())
    gateway = _gateway(FakeServer())
    wrapper = type("Wrapper", (), {"providers": {"sonder_inference": gateway}})()
    assert find_sonder_inference_gateway(wrapper) is gateway
    # Checked wrappers hold the shared gateway in ``_gateway``; the walk never goes through it.
    assert find_sonder_inference_gateway(type("Checked", (), {"_gateway": gateway})()) is None


def test_adapter_never_reaches_an_unchecked_gateway_behind_a_wrapper_without_infill():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    wrapper = type("Checked", (), {"_gateway": _gateway(server)})()
    with pytest.raises(UnsupportedProviderFeature):
        SonderInferenceCodeInfillGateway(wrapper).infill(CodeInfillRequest(prefix="x"), _ctx())
    assert server.posts == []


def test_checked_infill_refuses_a_denied_model_before_any_post():
    from sonder_runtime.domain.common.errors import Forbidden
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion(model=_BLOCKED)})
    adapter = SonderInferenceCodeInfillGateway(_checked(server))
    with pytest.raises(Forbidden):
        adapter.infill(CodeInfillRequest(prefix="x = ", model=_BLOCKED), _ctx())
    assert server.posts == []


def test_checked_infill_refuses_a_reply_served_by_a_denied_model():
    from sonder_runtime.domain.common.errors import Forbidden
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion(model=_BLOCKED)})
    adapter = SonderInferenceCodeInfillGateway(_checked(server))
    with pytest.raises(Forbidden):
        adapter.infill(CodeInfillRequest(prefix="x = "), _ctx())
    assert [path for path, _ in server.posts] == ["/v1/completions"]


def test_checked_infill_serves_an_allowed_model_through_the_wrapper():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    result = SonderInferenceCodeInfillGateway(_checked(server)).infill(
        CodeInfillRequest(prefix="x = "), _ctx(),
    )
    assert result.model == MODEL and [path for path, _ in server.posts] == ["/v1/completions"]


@pytest.mark.parametrize("bindings", [
    _bindings(code="openrouter"),
    _bindings(code="openai_compatible"),
])
def test_checked_infill_refuses_when_the_tier_is_not_bound_to_sonder_inference(bindings):
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    adapter = SonderInferenceCodeInfillGateway(_checked(server, bindings=bindings))
    with pytest.raises(UnsupportedProviderFeature) as caught:
        adapter.infill(CodeInfillRequest(prefix="secret = 1"), _ctx())
    assert "SONDER_CODE_PROVIDER" in str(caught.value)
    assert server.posts == []


def test_checked_infill_normalizes_the_tier_before_judging_its_binding():
    server = FakeServer(handlers={"/v1/completions": lambda payload: _completion()})
    adapter = SonderInferenceCodeInfillGateway(
        _checked(server, bindings=_bindings(code="sonder_inference", default="openrouter")),
    )
    result = adapter.infill(CodeInfillRequest(prefix="x = ", tier="Code "), _ctx())
    assert result.model == MODEL


def test_code_infill_is_graded_ask_because_it_calls_a_model():
    import permission_modes
    from sonder_runtime.domain.tools.builtin_traits import builtin_traits
    from sonder_runtime.domain.tools.traits import TriState

    assert permission_modes.risk_of("code_infill") == "ask"
    assert builtin_traits("code_infill").read_only is not TriState.TRUE


# -- C. sampling row and native tool loop --------------------------------------


@pytest.mark.parametrize("model,expected", [
    ("orrery-150m-code", {"temperature": 0.2, "top_p": 0.95, "top_k": 40, "repeat_penalty": 1.05}),
    ("Orrery-1b-coder", {"temperature": 0.2, "top_p": 0.95, "top_k": 40, "repeat_penalty": 1.05}),
    ("orrery:latest", {"temperature": 0.7, "top_p": 0.8}),
    ("orrery-150m-chat", {"temperature": 0.7, "top_p": 0.8}),
    ("hf.co/org/orrery-150m-code", {"temperature": 0.2, "top_p": 0.95, "top_k": 40, "repeat_penalty": 1.05}),
])
def test_orrery_sampling_rows(model, expected):
    payload = {"model": model}
    family = apply_sampling_defaults(payload, model, thinking=None, env={"SONDER_INFERENCE_SAMPLING_DEFAULTS": "on"})
    assert family is not None and family.startswith("orrery")
    assert {k: v for k, v in payload.items() if k != "model"} == expected


def test_orrery_rows_do_not_capture_other_families_and_respect_caller_values():
    env = {"SONDER_INFERENCE_SAMPLING_DEFAULTS": "on"}
    for other in ("qwen3:8b", "llama3.1:8b", "myorrery-x", "orreryx"):
        payload = {"model": other}
        family = apply_sampling_defaults(payload, other, thinking=None, env=env)
        assert family is None or not family.startswith("orrery"), other
    payload = {"model": "orrery-150m-code", "temperature": 0.9}
    apply_sampling_defaults(payload, "orrery-150m-code", thinking=None, env=env)
    assert payload["temperature"] == 0.9 and payload["top_k"] == 40
    assert [f.family for f in sampling_families({})][-2:] == ["orrery-code", "orrery"]


def _hermes_reply():
    """What Sonder Inference returns after parsing Orrery's Hermes ``<tool_call>`` block."""
    return {
        "id": "chatcmpl-o1",
        "object": "chat.completion",
        "model": MODEL,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{
                    "id": "call_o1_0", "type": "function",
                    "function": {"name": "file_read", "arguments": '{"path":"src/main.py"}'},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
        "sonder": {"api_version": 1, "request_id": "o1", "backend": "llamaserver"},
    }


def _text_reply(text):
    reply = _hermes_reply()
    reply["choices"][0]["message"] = {"role": "assistant", "content": text}
    reply["choices"][0]["finish_reason"] = "stop"
    return reply


FILE_READ = {
    "type": "function",
    "function": {
        "name": "file_read", "description": "Read a file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
}


def test_native_tool_loop_round_trips_a_hermes_tool_call_for_an_orrery_model():
    replies = [_hermes_reply(), _text_reply("main.py defines add().")]
    server = FakeServer(handlers={"/v1/chat/completions": lambda payload: replies.pop(0)})
    gateway = _gateway(server)
    assert gateway.supports_native_tools(tier="code") is True
    assert gateway.supports_native_tools(model=MODEL) is True

    first = gateway.generate(
        ModelRequest(prompt="What does src/main.py define?", tier="code", options={"tools": [FILE_READ]}),
        _ctx(),
    )
    assert first.finish_reason == "tool_calls"
    assert first.tool_calls == (
        {"id": "call_o1_0", "type": "function",
         "function": {"name": "file_read", "arguments": '{"path":"src/main.py"}'}},
    )
    sent = server.posts[0][1]
    assert sent["model"] == MODEL and sent["tools"] == [FILE_READ]

    second = gateway.generate(
        ModelRequest(
            prompt="", tier="code", options={"tools": [FILE_READ]},
            history=(
                {"role": "user", "content": "What does src/main.py define?"},
                {"role": "assistant", "content": "", "tool_calls": list(first.tool_calls)},
                {"role": "tool", "tool_call_id": "call_o1_0", "content": "def add(a, b): ..."},
            ),
        ),
        _ctx(),
    )
    assert second.text == "main.py defines add()."
    assert server.posts[1][1]["model"] == MODEL
    roles = [m["role"] for m in server.posts[1][1]["messages"]]
    assert roles[-2:] == ["assistant", "tool"]


def test_native_tool_loop_refuses_an_orrery_model_whose_server_does_not_advertise_tools():
    server = FakeServer(health=_health(capabilities=("streaming", "fim")), handlers={})
    gateway = _gateway(server)
    assert gateway.supports_native_tools(tier="code") is False


def test_infill_first_class_v1_infill_route_extra_chunks_and_remote_consent():
    from sonder_runtime.domain.common.errors import Forbidden

    infill_reply = {
        "index": 0,
        "content": " if key in self.d:\n            return self.d[key]\n        return -1",
        "stop": True,
        "stop_type": "eos",
        "model": MODEL,
        "tokens_predicted": 16,
        "tokens_evaluated": 98,
        "timings": {"prompt_n": 98, "predicted_n": 16, "total_ms": 222.4},
        "sonder": {"api_version": 1, "request_id": "fim-1"},
    }
    server = FakeServer(handlers={"/v1/infill": lambda payload: infill_reply})
    gateway = _gateway(server)
    result = gateway.infill(
        input_prefix="    def get(self, key: int) -> int:\n       ",
        input_suffix="\n\n    def put(self, key: int, val: int) -> None:\n",
        input_extra=({"filename": "cache.py", "text": "class LRUCache:\n    pass\n"},),
        max_tokens=16,
        temperature=0.0,
        stop=_SPEC_STOP,
        context=_ctx(),
    )
    assert result.endpoint == "/v1/infill"
    assert result.model == MODEL
    assert result.finish_reason == "eos"
    assert "return self.d[key]" in result.text
    (path, body), = server.posts
    assert path == "/v1/infill"
    assert body["model"] == MODEL
    assert body["input_prefix"].startswith("    def get")
    assert body["input_suffix"].strip().startswith("def put")
    assert body["input_extra"] == [{"filename": "cache.py", "text": "class LRUCache:\n    pass\n"}]
    assert body["n_predict"] == 16 and body["temperature"] == 0.0
    assert body["stop"] == _SPEC_STOP and body["stream"] is False

    # Older SI servers that only expose /infill (404 on /v1/infill) fall back cleanly.
    legacy_404 = urllib.error.HTTPError(
        "http://127.0.0.1:11437/v1/infill", 404, "Not Found", {},
        __import__("io").BytesIO(b'{"error":{"code":"not_found","message":"no /v1/infill"}}'),
    )
    legacy_server = FakeServer(handlers={
        "/v1/infill": lambda payload: legacy_404,
        "/infill": lambda payload: infill_reply,
    })
    legacy_res = _gateway(legacy_server).infill(
        CodeInfillRequest(
            prefix="x = ",
            suffix="\n",
            extra=({"filename": "a.py", "text": "# header\n"},),
            max_tokens=8,
        ),
        _ctx(),
    )
    assert legacy_res.endpoint == "/infill"
    assert [p for p, _ in legacy_server.posts] == ["/v1/infill", "/infill"]

    # RET-02 remote cloud model consent applies before any infill POST.
    cloud_health = _health(models=("orrery-cloud:cloud",))
    cloud_server = FakeServer(health=cloud_health, handlers={"/v1/infill": lambda payload: infill_reply})
    cloud_gw = _gateway(cloud_server)
    with pytest.raises(Forbidden, match="remote cloud provider"):
        cloud_gw.infill(
            CodeInfillRequest(prefix="x = ", model="orrery-cloud:cloud", prefer_infill_endpoint=True),
            _ctx(),
        )
    assert cloud_server.posts == []


def test_generate_routes_input_prefix_and_input_suffix_options_to_v1_infill():
    infill_reply = {
        "index": 0,
        "content": "return a + b",
        "stop": True,
        "stop_type": "eos",
        "model": MODEL,
        "tokens_predicted": 4,
        "tokens_evaluated": 18,
        "timings": {"prompt_n": 18, "predicted_n": 4, "total_ms": 20.0, "prompt_ms": 5.0, "predicted_ms": 15.0},
        "sonder": {"api_version": 1, "request_id": "fim-gen-1", "token_counts_from_backend": True},
    }
    server = FakeServer(handlers={"/v1/infill": lambda payload: infill_reply})
    gateway = _gateway(server)
    response = gateway.generate(
        ModelRequest(
            prompt="",
            tier="code",
            options={
                "input_prefix": "def add(a, b):\n    ",
                "input_suffix": "\n",
                "input_extra": [{"filename": "math_utils.py", "text": "# helpers\n"}],
                "temperature": 0.0,
                "num_predict": 16,
                "stop": _SPEC_STOP,
            },
        ),
        _ctx(),
    )
    assert response.text == "return a + b"
    assert response.model == MODEL
    assert response.tokens_in == 18 and response.tokens_out == 4
    assert response.finish_reason == "stop"
    assert gateway.last_response_meta["endpoint"] == "/v1/infill"
    (path, body), = server.posts
    assert path == "/v1/infill"
    assert body["input_prefix"] == "def add(a, b):\n    "
    assert body["input_suffix"] == "\n"
    assert body["input_extra"] == [{"filename": "math_utils.py", "text": "# helpers\n"}]
    assert body["max_tokens"] == 16 and body["temperature"] == 0.0
    assert body["stop"] == _SPEC_STOP

    # Mixing chat-only fields with FIM options fails closed before any I/O.
    bad_server = FakeServer(handlers={"/v1/infill": lambda payload: infill_reply})
    with pytest.raises(InvalidInput):
        _gateway(bad_server).generate(
            ModelRequest(
                prompt="",
                tier="code",
                system="chat system prompt",
                options={"input_prefix": "def f():\n    ", "input_suffix": "\n"},
            ),
            _ctx(),
        )
    assert bad_server.posts == []

    # Unadvertised FIM capability refuses generate() FIM options before any POST.
    no_fim_server = FakeServer(
        health=_health(capabilities=("streaming",)),
        handlers={"/v1/infill": lambda payload: infill_reply},
    )
    with pytest.raises(UnsupportedProviderFeature, match="fim"):
        _gateway(no_fim_server).generate(
            ModelRequest(prompt="", tier="code", options={"input_prefix": "x = ", "input_suffix": "\n"}),
            _ctx(),
        )
    assert no_fim_server.posts == []

    # Malformed input_extra chunks fail closed before any I/O.
    for bad_extra in (
        "not-a-list",
        [{"filename": "a.py"}],
        [{"filename": "bad\nname.py", "text": "x"}],
        [{"filename": "a.py", "text": "nul\x00byte"}],
        [{"filename": "a.py", "text": "x", "unexpected": "1"}],
        [{"filename": "a.py", "text": "x"}] * 65,
    ):
        with pytest.raises(ValueError):
            CodeInfillRequest(prefix="x = ", extra=bad_extra)  # type: ignore[arg-type]


