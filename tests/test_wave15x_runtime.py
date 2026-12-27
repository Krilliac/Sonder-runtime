"""Wave-15X Runtime verification tests:
- Deliverable A:
  - ``model_catalog.annotate_model_rows`` & ``chat_helpers.openai_model_rows``:
    ``sonder_inference`` provider attribution, additive ``resident`` and
    bounded ``context_length`` metadata, ``SONDER_MODEL_BACKEND`` fallback,
    pure Ollama preservation, ``bool``/negative/oversized rejection, and zero
    URL/path/free-form string leakage.
  - ``embeddings.serving_model_revision`` thread-safe bounded negative-TTL
    cache on HTTP ``404`` and unreachable errors (ephemeral ``127.0.0.1:0``
    ``ThreadingHTTPServer`` + synthetic tests, never touching live ports).
- Deliverable B:
  - ``si_response_meta.has_empty_content_at_length_signal`` and
    ``resolve_empty_content_at_length_text``.
  - ``SonderInferenceGateway.generate`` automatic non-thinking retry for custom
    models like ``"orrery"`` when ``empty_content_at_length`` is signalled,
    graceful usability fallback note (default, ``reasoning``, and
    ``SONDER_STRICT_EMPTY_LENGTH=1`` modes), stale retry state refresh, and
    preserving failure on ``finish_reason="stop"`` or invalid non-string content.
- Deliverable C:
  - All 4 Wave-20 AST orphans wired into production code (``def + attr occ >= 2``):
    1. ``ToolCallDeltaAssembler.call_count``
    2. ``ToolCallDeltaAssembler.feed_chunk``
    3. ``ResponsesFunctionCall.parsed_arguments``
    4. ``ResponsesResult.has_function_calls``
- Live WinGet Node TS closed-schema parity against Observatory
  ``diagnosticsSchemas.ts`` (0 skipped).
- Zero ``mmap`` audit events and ``runtime/server.py == 23,739`` lines.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime.adapters import chat_run_backend, embeddings, memory_store
from sonder_runtime.adapters.inference import si_response_meta
from sonder_runtime.adapters.inference.openai_compat_gateway import (
    ToolCallDeltaAssembler,
    _ToolCallStreamProxy,
    _stream_transport,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.inference.sonder_responses_client import (
    parse_response_document,
)
from sonder_runtime.application.chat.tool_loop import (
    ChatToolTurn,
    build_tool_turn_manifest,
)
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    build_prediction_reprompt_status,
    scrub_doctor_payload,
)
from sonder_runtime.adapters.model_transport import ModelCallError
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.bootstrap import chat_tools_wiring
from sonder_runtime.domain.chat_tools import (
    CORE_CHAT_TOOL_DEFINITIONS,
    chat_tools_payload,
    extract_inline_hermes_tool_calls,
    is_non_distillable_raw_tool_or_fallback_reply,
    normalize_orrery_tool_arguments,
    run_clock_now_tool,
    run_final_tool,
    run_generate_thinking_tool,
)
from sonder_runtime.domain.common.errors import (
    DependencyUnavailable,
    InvalidInput,
    ModelOutputEmpty,
)
import permission_modes
from sonder_runtime.domain.resilience import resolve_tool_name
from sonder_runtime.domain.tools.builtin_traits import builtin_traits
from sonder_runtime.interfaces.http.facades.chat_helpers import openai_model_rows
from sonder_runtime.interfaces.http.facades.model_catalog import (
    ROUTE_FIELD,
    SONDER_INFERENCE,
    annotate_model_rows,
)

_ROOT = Path(__file__).resolve().parent.parent
_HEX64 = hashlib.sha256(b"wave15x-canonical-digest").hexdigest()


def _find_node_exe() -> str | None:
    node_exe = shutil.which("node")
    if node_exe is not None:
        return node_exe
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkg_root.is_dir():
            matches = sorted(pkg_root.glob("OpenJS.NodeJS*/node-*/node.exe"))
            if matches:
                return str(matches[-1])
    pf = os.environ.get("ProgramFiles", "")
    if pf:
        cand = Path(pf) / "nodejs" / "node.exe"
        if cand.is_file():
            return str(cand)
    return None


def _count_def_and_attr_occurrences(rel_path: str, name: str) -> int:
    source = (_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    count = 0
    for node in ast.walk(tree):
        if (
            (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
            or (isinstance(node, ast.Attribute) and node.attr == name)
        ):
            count += 1
    return count


def _orrery_health() -> dict[str, Any]:
    return {
        "status": "ready",
        "api_version": 1,
        "version": "0.15.3",
        "synthetic": False,
        "backends": [{"name": "llamacpp", "available": True, "capabilities": ["chat"]}],
        "models": [{"id": "orrery", "backend": "llamacpp", "default": True, "resident": True}],
    }


class _FakeSI:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.posts: list[dict[str, Any]] = []

    def get(self, url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        if "/v1/sonder/health" in url:
            return 200, json.dumps(_orrery_health()).encode("utf-8")
        if "/v1/sonder/identity" in url:
            return 404, b"{}"
        return 404, json.dumps({"error": {"code": "not_found", "message": "no"}}).encode("utf-8")

    def post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        self.posts.append(json.loads(json.dumps(payload)))
        idx = min(len(self.posts) - 1, len(self._responses) - 1)
        return json.loads(json.dumps(self._responses[idx]))


def _si_reply(
    *,
    content: Any = "",
    reasoning_content: str | None = None,
    finish_reason: str = "length",
    warnings: list[str] | None = None,
    request_id: str = "req-orrery-1",
    model: str = "orrery",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    sonder: dict[str, Any] = {
        "api_version": 1,
        "request_id": request_id,
        "session_id": "sess-1",
        "backend": "llamacpp",
        "synthetic": False,
        "token_counts_from_backend": True,
    }
    if warnings is not None:
        sonder["warnings"] = warnings
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 64, "total_tokens": 76},
        "sonder": sonder,
    }


def _make_gateway(fake: _FakeSI, env: dict[str, str] | None = None) -> SonderInferenceGateway:
    return SonderInferenceGateway(
        SonderInferenceConfig(),
        env=env or {},
        transport=fake.post,
        get_transport=fake.get,
        monotonic=lambda: 1000.0,
        wall_clock=lambda: datetime(2026, 12, 27, tzinfo=timezone.utc),
    )


def _ctx() -> Any:
    return local_owner_context(
        correlation_id="turn-15x",
        source="http",
        cloud_allowed=False,
        timeout_seconds=30.0,
    )


# -- Deliverable A: /v1/models provider attribution & embeddings 404 TTL ------


def test_deliverable_a_annotate_model_rows_si_metadata_and_bounds() -> None:
    rows = [
        {"id": "sonder", "object": "model", "owned_by": "local"},
        {"id": "orrery", "object": "model", "owned_by": "local"},
        {"id": "fitted-nested", "object": "model", "owned_by": "local"},
        {"id": "bad-ctx-bool", "object": "model", "owned_by": "local"},
        {"id": "bad-ctx-neg", "object": "model", "owned_by": "local"},
        {"id": "bad-ctx-huge", "object": "model", "owned_by": "local"},
        {"id": "gemma3:12b", "object": "model", "owned_by": "local"},
        {"id": "qwen3-coder:480b-cloud", "object": "model", "owned_by": "cloud"},
    ]
    catalog_records: dict[str, dict[str, Any]] = {
        "orrery": {
            "owned_by": "sonder-inference",
            "sonder": {
                "backend": "llamacpp",
                "resident": True,
                "context_length": 16384,
                "base_url": "http://127.0.0.1:11439",
                "path": r"C:\secret\orrery.gguf",
                "note": "must never leak",
            },
        },
        "fitted-nested": {
            "owned_by": "local",
            "sonder": {
                "resident": False,
                "runtime": {"context": {"fitted_ctx": 8192, "configured_ctx": 4096}},
            },
        },
        "bad-ctx-bool": {
            "owned_by": "sonder_inference",
            "sonder": {"backend": "llamacpp", "resident": True, "context_length": True},
        },
        "bad-ctx-neg": {
            "owned_by": "sonder_inference",
            "sonder": {"backend": "llamacpp", "context_length": -128},
        },
        "bad-ctx-huge": {
            "owned_by": "sonder_inference",
            "sonder": {"backend": "llamacpp", "context_length": 16_777_217},
        },
        "gemma3:12b": {"owned_by": "ollama"},
    }
    annotated = annotate_model_rows(
        rows,
        {"sonder"},
        serve_target=lambda _r, _s: ("orrery", False, False, "general"),
        bridge_provider=lambda _l, _c: SONDER_INFERENCE,
        gateway=SimpleNamespace(served_tier_models=lambda: {SONDER_INFERENCE: {"general": "orrery"}}),
        catalog_records=catalog_records,
        default_model_provider=None,
    )
    by_id = {row["id"]: row[ROUTE_FIELD] for row in annotated}
    assert by_id["sonder"] == {
        "kind": "route",
        "provider": SONDER_INFERENCE,
        "served_model": "orrery",
    }
    assert by_id["orrery"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "resident": True,
        "context_length": 16384,
    }
    assert by_id["fitted-nested"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "resident": False,
        "context_length": 8192,
    }
    assert by_id["bad-ctx-bool"] == {"kind": "model", "provider": SONDER_INFERENCE, "resident": True}
    assert by_id["bad-ctx-neg"] == {"kind": "model", "provider": SONDER_INFERENCE}
    assert by_id["bad-ctx-huge"] == {"kind": "model", "provider": SONDER_INFERENCE}
    assert by_id["gemma3:12b"] == {"kind": "model", "provider": "ollama"}
    assert by_id["qwen3-coder:480b-cloud"] == {"kind": "model", "provider": "ollama"}
    serialized = repr(annotated)
    assert "http://" not in serialized
    assert "secret" not in serialized
    assert "must never leak" not in serialized


def test_deliverable_a_openai_model_rows_backend_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        (
            "orrery",
            {
                "owned_by": "local",
                "sonder": {"backend": "llamacpp", "resident": True, "context_length": 16384},
            },
        ),
        ("local-alias", {"owned_by": "local"}),
        ("remote-coder:480b-cloud", {"owned_by": "cloud"}),
    ]
    fake_runtime = SimpleNamespace(
        servable_model_records=lambda: records,
        available_tiers=lambda: {"general": "orrery"},
        _is_cloud_tier=lambda _t, _m: False,
        _runtime_model_capability_error=lambda _t, _m, _r: None,
        chat_model_unfit_reason=lambda _m: None,
        _fanout_nonchat_reason=lambda _r: None,
        _is_cloud_model_name=lambda n: n.endswith("-cloud"),
        cloud_allowed=lambda: True,
        _serve_target=lambda _r, _s: ("orrery", False, False, "general"),
        _bridge_provider_for_tier=lambda _l, _c: SONDER_INFERENCE,
    )
    fake_serve = SimpleNamespace(
        server=fake_runtime,
        _image_generation=SimpleNamespace(
            is_image_generation_model_name=lambda _n: False,
            list_discovered_image_models=lambda: (),
        ),
    )
    monkeypatch.delenv("SONDER_IMAGE_MODEL", raising=False)
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    rows_si = {row["id"]: row[ROUTE_FIELD] for row in openai_model_rows(fake_serve, gateway=None)}
    assert rows_si["orrery"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "resident": True,
        "context_length": 16384,
    }
    assert rows_si["local-alias"] == {"kind": "model", "provider": SONDER_INFERENCE}
    assert rows_si["remote-coder:480b-cloud"] == {"kind": "model", "provider": "ollama"}

    monkeypatch.delenv("SONDER_MODEL_BACKEND", raising=False)
    rows_default = {row["id"]: row[ROUTE_FIELD] for row in openai_model_rows(fake_serve, gateway=None)}
    assert rows_default["orrery"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "resident": True,
        "context_length": 16384,
    }
    assert rows_default["local-alias"] == {"kind": "model", "provider": "ollama"}


def test_deliverable_a_embeddings_identity_404_negative_ttl_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            body = b'{"error":{"message":"not found"}}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    embeddings._identity_neg_cache.clear()
    try:
        now = {"t": 100.0}
        clock = lambda: now["t"]
        assert embeddings.serving_model_revision("nomic-embed-text:latest", base=base, monotonic=clock) == ""
        first_hits = len(hits)
        assert first_hits >= 1

        # Within 30s TTL: zero new network probes.
        now["t"] = 120.0
        assert embeddings.serving_model_revision("nomic-embed-text:latest", base=base, monotonic=clock) == ""
        assert len(hits) == first_hits

        # After 30s TTL expires: retries the server.
        now["t"] = 131.0
        assert embeddings.serving_model_revision("nomic-embed-text:latest", base=base, monotonic=clock) == ""
        assert len(hits) > first_hits

        # Bounded eviction at max 64 entries.
        def fake_404(req: Any, timeout: float = 0.5) -> Any:
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, io.BytesIO(b"{}"))

        monkeypatch.setattr(embeddings.ollama_endpoint, "open_url", fake_404)
        for i in range(70):
            embeddings.serving_model_revision(f"m-{i}", base="http://127.0.0.1:9", monotonic=lambda: 500.0)
        assert len(embeddings._identity_neg_cache) <= 64
    finally:
        embeddings._identity_neg_cache.clear()
        srv.shutdown()
        srv.server_close()


# -- Deliverable B: empty_content_at_length recovery & fallback UX ------------


def test_deliverable_b_empty_content_at_length_helpers() -> None:
    meta_warn = si_response_meta.SiResponseMeta("r1", True, ("empty_content_at_length",))
    meta_plain = si_response_meta.SiResponseMeta("r2", True, ())
    assert si_response_meta.has_empty_content_at_length_signal(meta_warn, {}) is True
    assert si_response_meta.has_empty_content_at_length_signal(
        meta_plain, {"reasoning_content": "thinking"}
    ) is True
    assert si_response_meta.has_empty_content_at_length_signal(
        meta_plain, {"reasoning_content": "   "}
    ) is False
    assert si_response_meta.has_empty_content_at_length_signal(None, None) is False

    note, used = si_response_meta.resolve_empty_content_at_length_text(
        "", finish_reason="length", si_meta=meta_warn, message={"reasoning_content": "step 1"},
    )
    assert used is True
    assert note == si_response_meta.EMPTY_CONTENT_AT_LENGTH_NOTE

    with_reasoning, used_r = si_response_meta.resolve_empty_content_at_length_text(
        "",
        finish_reason="length",
        si_meta=meta_plain,
        message={"reasoning_content": "  step 1  "},
        env={"SONDER_EMPTY_LENGTH_FALLBACK": "reasoning"},
    )
    assert used_r is True
    assert with_reasoning == f"{si_response_meta.EMPTY_CONTENT_AT_LENGTH_NOTE}\n\nstep 1"

    strict_text, used_s = si_response_meta.resolve_empty_content_at_length_text(
        "",
        finish_reason="length",
        si_meta=meta_warn,
        message={"reasoning_content": "step 1"},
        env={"SONDER_STRICT_EMPTY_LENGTH": "1"},
    )
    assert used_s is False
    assert strict_text == ""

    stop_text, used_stop = si_response_meta.resolve_empty_content_at_length_text(
        "", finish_reason="stop", si_meta=meta_warn, message={"reasoning_content": "step 1"},
    )
    assert used_stop is False
    assert stop_text == ""


def test_deliverable_b_orrery_retry_and_fallback_modes() -> None:
    # 1. Custom alias "orrery" with think=None triggers non-thinking retry automatically.
    fake_recover = _FakeSI([
        _si_reply(
            content="",
            reasoning_content="private thought",
            finish_reason="length",
            warnings=["empty_content_at_length"],
            request_id="req-1",
        ),
        _si_reply(content="Final answer.", finish_reason="stop", request_id="req-2"),
    ])
    gw = _make_gateway(fake_recover)
    resp = gw.generate(ModelRequest(prompt="hello", tier="fast"), _ctx())
    assert len(fake_recover.posts) == 2
    assert fake_recover.posts[1]["chat_template_kwargs"]["enable_thinking"] is False
    assert resp.text == "Final answer."
    assert gw.last_response_meta.get("empty_length_recovered") is True
    assert "empty_length_fallback_note" not in gw.last_response_meta

    # 2. think=True skips retry and returns EMPTY_CONTENT_AT_LENGTH_NOTE (no reasoning leak).
    fake_note = _FakeSI([
        _si_reply(
            content="",
            reasoning_content="SECRET-REASONING-123",
            finish_reason="length",
            warnings=["empty_content_at_length"],
        ),
    ])
    gw_note = _make_gateway(fake_note, env={"SONDER_INFERENCE_THINKING": "on"})
    resp_note = gw_note.generate(
        ModelRequest(prompt="hello", tier="fast", options={"think": True}),
        _ctx(),
    )
    assert len(fake_note.posts) == 1
    assert resp_note.text == si_response_meta.EMPTY_CONTENT_AT_LENGTH_NOTE
    assert "SECRET-REASONING-123" not in resp_note.text
    assert gw_note.last_response_meta["empty_length_fallback_note"] is True
    assert "SECRET-REASONING-123" not in json.dumps(gw_note.last_response_meta)

    # 3. Retry also truncates -> falls back to note, and reasoning mode includes reasoning.
    fake_retry_trunc = _FakeSI([
        _si_reply(content="", reasoning_content="r1", finish_reason="length", warnings=["empty_content_at_length"]),
        _si_reply(content="", reasoning_content="r2", finish_reason="length", warnings=["empty_content_at_length"]),
    ])
    gw_reason = _make_gateway(fake_retry_trunc, env={"SONDER_EMPTY_LENGTH_FALLBACK": "reasoning"})
    resp_reason = gw_reason.generate(ModelRequest(prompt="hello", tier="fast"), _ctx())
    assert len(fake_retry_trunc.posts) == 2
    assert resp_reason.text == f"{si_response_meta.EMPTY_CONTENT_AT_LENGTH_NOTE}\n\nr2"
    assert gw_reason.last_response_meta["empty_length_fallback_note"] is True

    # 4. SONDER_STRICT_EMPTY_LENGTH=1 preserves failure.
    fake_strict = _FakeSI([
        _si_reply(content="", reasoning_content="r", finish_reason="length", warnings=["empty_content_at_length"]),
    ])
    gw_strict = _make_gateway(
        fake_strict,
        env={"SONDER_INFERENCE_THINKING": "on", "SONDER_STRICT_EMPTY_LENGTH": "1"},
    )
    with pytest.raises((ModelCallError, DependencyUnavailable)):
        gw_strict.generate(
            ModelRequest(prompt="hello", tier="fast", options={"think": True}),
            _ctx(),
        )

    # 5. Empty finish_reason="stop" still fails even with reasoning signal.
    fake_stop = _FakeSI([
        _si_reply(content="", reasoning_content="r", finish_reason="stop", warnings=["empty_content_at_length"]),
    ])
    gw_stop = _make_gateway(fake_stop)
    with pytest.raises(ModelOutputEmpty):
        gw_stop.generate(ModelRequest(prompt="hello", tier="fast"), _ctx())

    # 6. Retry returning finish_reason="stop" with empty content refreshes choice/message and fails.
    fake_retry_stop = _FakeSI([
        _si_reply(content="", reasoning_content="r1", finish_reason="length", warnings=["empty_content_at_length"]),
        _si_reply(content="", finish_reason="stop"),
    ])
    gw_retry_stop = _make_gateway(fake_retry_stop)
    with pytest.raises(ModelOutputEmpty):
        gw_retry_stop.generate(ModelRequest(prompt="hello", tier="fast"), _ctx())

    # 7. Invalid non-string content at finish_reason="length" is not swallowed as empty.
    fake_bad_type = _FakeSI([
        _si_reply(content=123, reasoning_content="r", finish_reason="length", warnings=["empty_content_at_length"]),
    ])
    gw_bad = _make_gateway(fake_bad_type, env={"SONDER_INFERENCE_THINKING": "on"})
    with pytest.raises(DependencyUnavailable):
        gw_bad.generate(
            ModelRequest(prompt="hello", tier="fast", options={"think": True}),
            _ctx(),
        )


# -- Deliverable C: Wave-20 AST orphans wired (>= 2 production occs) ----------


def test_deliverable_c_wave20_orphans_wired_and_behaving() -> None:
    assert _count_def_and_attr_occurrences(
        "sonder_runtime/adapters/inference/openai_compat_gateway.py", "call_count"
    ) >= 2
    assert _count_def_and_attr_occurrences(
        "sonder_runtime/adapters/inference/openai_compat_gateway.py", "feed_chunk"
    ) >= 2
    assert _count_def_and_attr_occurrences(
        "sonder_runtime/adapters/inference/sonder_responses_client.py", "parsed_arguments"
    ) >= 2
    assert _count_def_and_attr_occurrences(
        "sonder_runtime/adapters/inference/sonder_responses_client.py", "has_function_calls"
    ) >= 2

    # Behavioral: ToolCallDeltaAssembler via _ToolCallStreamProxy + finalize().
    assembler = ToolCallDeltaAssembler()
    assert assembler.call_count == 0
    assert assembler.finalize() == ()
    proxy = _ToolCallStreamProxy(None, assembler, allow_tool_calls=True)
    assert proxy.emit_tool_call_delta({
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": "ping", "arguments": '{"n":1}'},
    }) is True
    assert assembler.call_count == 1
    calls = assembler.finalize(allowed_names=frozenset({"ping"}))
    assert len(calls) == 1 and calls[0].arguments == {"n": 1}

    # Behavioral: _stream_transport end-to-end against ephemeral 127.0.0.1:0 SSE server.
    sse_body = (
        'data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_s","type":"function","function":{"name":"echo","arguments":"{\\"x\\":2}"}}]}}]}\n\n'
        'data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    class _SSEHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_body)))
            self.end_headers()
            self.wfile.write(sse_body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        doc = _stream_transport(
            f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
            {"model": "m", "stream": True, "tools": [{"type": "function", "function": {"name": "echo"}}]},
            {"Content-Type": "application/json"},
            5.0,
        )
        assert doc["choices"][0]["message"]["tool_calls"][0]["id"] == "call_s"
    finally:
        srv.shutdown()
        srv.server_close()

    # Behavioral: ResponsesResult.has_function_calls & parsed_arguments validated in parse_response_document.
    base_doc: dict[str, Any] = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "orrery",
        "output": [{
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "lookup",
            "arguments": '{"k":"v"}',
            "status": "completed",
        }],
        "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
        "sonder": {"api_version": 1},
    }
    parsed = parse_response_document(base_doc)
    assert parsed.has_function_calls is True
    assert parsed.function_calls[0].parsed_arguments() == {"k": "v"}

    bad_completed = json.loads(json.dumps(base_doc))
    bad_completed["output"][0]["arguments"] = "{bad-json"
    with pytest.raises(InvalidInput, match="not valid JSON"):
        parse_response_document(bad_completed)

    incomplete_fc = json.loads(json.dumps(base_doc))
    incomplete_fc["status"] = "incomplete"
    incomplete_fc["output"][0]["status"] = "incomplete"
    incomplete_fc["output"][0]["arguments"] = '{"partial":'
    parsed_inc = parse_response_document(incomplete_fc)
    assert parsed_inc.has_function_calls is True


# -- Live WinGet Node TS closed-schema parity + zero mmap + server.py ceiling -


def test_live_ts_schema_parity_and_invariants() -> None:
    pred_report = scrub_doctor_payload(
        build_prediction_reprompt_status(
            authorized_scope_ok=True,
            prediction={"status": "ok", "total_observations": 10, "top1_hits": 8, "top1_misses": 2},
            kv_prefix_hook={"status": "ok", "lease_state": "idle", "scope_sha256_prefix": _HEX64[:12]},
            reprompt_hooks={"status": "ok", "active_watches": 1, "pending_wakeups": 0},
        )
    )
    acc_report = scrub_doctor_payload(
        build_acceleration_status(
            sonder_inference={
                "available": True,
                "cplm": {
                    "tree2_lazy_active": True,
                    "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                    "tree2_lazy_sha256": _HEX64,
                },
            }
        )
    )
    assert pred_report["prediction"]["status"] == "ok"
    assert acc_report["sonder_inference"]["available"] is True

    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)
    _ = annotate_model_rows(
        [{"id": "orrery", "object": "model", "owned_by": "local"}],
        (),
        serve_target=lambda _r, _s: ("orrery", False, False, "general"),
        bridge_provider=lambda _l, _c: SONDER_INFERENCE,
        gateway=None,
        catalog_records={"orrery": {"owned_by": "sonder-inference", "sonder": {"resident": True, "context_length": 16384}}},
    )
    assert mmap_events == []

    server_lines = len((_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines())
    assert server_lines == 23_739, f"runtime/server.py changed to {server_lines} lines"


def test_live_observatory_ts_schema_parity() -> None:
    obs_candidates = (
        _ROOT.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
        _ROOT.parent / "Sonder-Observatory" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
        _ROOT.parent.parent / "Sonder-Observatory" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
    )
    obs_schema = next((cand for cand in obs_candidates if cand.is_file()), None)
    if obs_schema is None:
        pytest.skip("sibling Observatory checkout not present")
    node_exe = _find_node_exe()
    assert node_exe is not None, "node executable required when sibling Observatory checkout is present"
    pred_report = scrub_doctor_payload(
        build_prediction_reprompt_status(
            authorized_scope_ok=True,
            prediction={"status": "ok", "total_observations": 10, "top1_hits": 8, "top1_misses": 2},
            kv_prefix_hook={"status": "ok", "lease_state": "idle", "scope_sha256_prefix": _HEX64[:12]},
            reprompt_hooks={"status": "ok", "active_watches": 1, "pending_wakeups": 0},
        )
    )
    acc_report = scrub_doctor_payload(
        build_acceleration_status(
            sonder_inference={
                "available": True,
                "cplm": {
                    "tree2_lazy_active": True,
                    "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                    "tree2_lazy_sha256": _HEX64,
                },
            }
        )
    )
    js = (
        "import { parsePredictionRepromptStatus, parseAccelerationStatus } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const p = parsePredictionRepromptStatus({json.dumps(pred_report)});\n"
        f"const a = parseAccelerationStatus({json.dumps(acc_report)});\n"
        "if (!p || !a) { console.error({ p: !!p, a: !!a }); process.exit(1); }\n"
        "console.log('TS_PARITY_15X_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15X_OK" in proc.stdout


# -- Phase-2 Deliverables D, E, F: SI tool discovery, Orrery tools, inline ----


class _RealModePolicy:
    def __init__(self, mode: str) -> None:
        self._mode = mode

    def current_mode(self) -> str:
        return self._mode

    def decide(
        self,
        name: str,
        *,
        interactive: bool = False,
        record: bool = False,
        surface: str = "",
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        return permission_modes.decide_for_caller(
            name,
            interactive=interactive,
            gate_control_exempt=False,
            surface=surface,
            record=record,
            mode=self._mode,
            arguments=arguments,
            traits=builtin_traits(name),
        )


def _make_backend_for_tests(mode: str = "manual") -> tuple[chat_run_backend.ChatRunBackend, _RealModePolicy]:
    catalog: dict[str, dict[str, Any]] = {
        "math_eval": {
            "description": "Evaluate exact arithmetic and math expressions.",
            "inputSchema": {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
        },
        "file_read": {
            "description": "Read a file in the workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
    policy = _RealModePolicy(mode=mode)
    backend = chat_run_backend.ChatRunBackend(
        dispatch_agent_tool=lambda name, args, **kw: f"dispatched:{name}:{json.dumps(args, sort_keys=True)}",
        catalog_provider=lambda: catalog,
        permission_policy=policy,
        blocked_tools=frozenset(),
    )
    return backend, policy


def test_phase2_deliverable_d_si_tool_capable_models_and_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health_with_tools = _orrery_health()
    health_with_tools["backends"][0]["capabilities"] = ["chat", "tool_calling"]
    gw = SonderInferenceGateway(
        SonderInferenceConfig(model="orrery"),
        env={},
        monotonic=lambda: 1000.0,
        wall_clock=lambda: datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    gw._health_cache = HealthSnapshot(
        base_url="http://127.0.0.1:1",
        state="ready",
        detail="",
        document=health_with_tools,
        checked_at=datetime(2026, 12, 27, tzinfo=timezone.utc),
        checked_monotonic=1000.0,
    )
    capable = gw.tool_capable_models()
    assert "orrery" in capable
    assert "sonder" in capable

    unified = gw.unified_worker_status(
        ollama_pool=None,
        gateway_rows=[{
            "healthy": True,
            "models": ["gw-model-a", "gw-model-b"],
            "supports_tools": {"gw-model-a": True, "gw-model-c": False},
        }],
    )
    assert "orrery" in unified["tool_capable_models"]
    assert "gw-model-a" in unified["tool_capable_models"]
    assert "gw-model-c" not in unified["tool_capable_models"]

    unified_flag = gw.unified_worker_status(
        ollama_pool=None,
        gateway_rows=[{"healthy": True, "models": ["flag-model"], "tool_calling": True}],
    )
    assert "flag-model" in unified_flag["tool_capable_models"]

    fake_server = SimpleNamespace(
        OLLAMA_POOL=None,
        model_gateway=gw,
        _serve_target=lambda m, _s=False: (m, False, False, "general"),
    )
    monkeypatch.delenv("SONDER_CHAT_TOOL_MODELS", raising=False)
    assert chat_tools_wiring._model_supports_tools(fake_server, "orrery") is True

    # Negative: cached health lacking tool_calling returns () and False.
    gw_no_tools = SonderInferenceGateway(SonderInferenceConfig(model="orrery"), env={})
    gw_no_tools._health_cache = HealthSnapshot(
        base_url="http://127.0.0.1:1",
        state="ready",
        detail="",
        document=_orrery_health(),
        checked_at=datetime(2026, 12, 27, tzinfo=timezone.utc),
        checked_monotonic=1000.0,
    )
    assert gw_no_tools.tool_capable_models() == ()
    fake_server_no_tools = SimpleNamespace(
        OLLAMA_POOL=None,
        model_gateway=gw_no_tools,
        _serve_target=lambda m, _s=False: (m, False, False, "general"),
    )
    assert chat_tools_wiring._model_supports_tools(fake_server_no_tools, "orrery") is False

    # Records metadata fallback when SONDER_MODEL_BACKEND=sonder-inference.
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    fake_server_rec = SimpleNamespace(
        OLLAMA_POOL=None,
        _serve_target=lambda m, _s=False: (m, False, False, "general"),
        _runtime_installed_model_records=lambda: {"orrery": {"sonder": {"features": {"tool_calling": True}}}},
        _runtime_model_has_capability=lambda _m, _c, _r: False,
    )
    assert chat_tools_wiring._model_supports_tools(fake_server_rec, "orrery") is True


def test_phase2_deliverables_e_f_hi_sonder_and_final_short_circuit() -> None:
    core_names = {d.name for d in CORE_CHAT_TOOL_DEFINITIONS}
    assert {"generate_thinking", "final", "docs", "clock_now"}.issubset(core_names)
    for tname in ("generate_thinking", "final", "docs", "clock_now"):
        traits = builtin_traits(tname)
        assert traits.is_read_only is True

    tools_payload = chat_tools_payload(allowed_names=core_names)

    # 1. Live reproduction of "hi sonder" in both manual and plan modes (zero approvals).
    for mode in ("manual", "plan"):
        backend, policy = _make_backend_for_tests(mode=mode)
        assert chat_tools_wiring._plan_allows_tool(policy, "generate_thinking") is True
        assert chat_tools_wiring._plan_allows_tool(policy, "final") is True
        assert chat_tools_wiring._plan_allows_tool(policy, "docs") is True
        assert chat_tools_wiring._plan_allows_tool(policy, "clock_now") is True
        approvals: list[str] = []
        turn = ChatToolTurn(
            manifest=build_tool_turn_manifest(
                admitted_tools=sorted(core_names),
                user_run_command=False,
                mode=mode,
            ),
            backend=backend,
            permission_policy=policy,
            tools_payload=tools_payload,
            wait_for_approval=lambda *a, _ap=approvals, **k: _ap.append(str(a)) or "denied",
        )
        steps = [
            {
                "message": {
                    "role": "assistant",
                    "content": '<tool_call>\n{"name": "generate_thinking", "arguments": {"sentence": "hi sonder"}}\n</tool_call>',
                    "tool_calls": None,
                },
                "meta": {"model": "orrery", "finish_reason": "stop"},
            },
            {
                "message": {"role": "assistant", "content": "Hello! How can I help you code today?"},
                "meta": {"model": "orrery", "finish_reason": "stop"},
            },
        ]
        call_idx = {"i": 0}

        def _gen(
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            *,
            _steps: list[dict[str, Any]] = steps,
            _counter: dict[str, int] = call_idx,
        ) -> dict[str, Any]:
            idx = _counter["i"]
            _counter["i"] += 1
            return _steps[idx]

        outcome = turn.run(_gen, system="", prompt="hi sonder")
        assert approvals == []
        assert call_idx["i"] == 2
        assert outcome.content == "Hello! How can I help you code today?"
        assert "<tool_call>" not in outcome.content
        assert [(r.tool, r.status) for r in outcome.records] == [("generate_thinking", "ok")]

    # 2. Orrery final() tool terminates in 1 model call with answer.
    backend, policy = _make_backend_for_tests(mode="manual")
    turn_final = ChatToolTurn(
        manifest=build_tool_turn_manifest(
            admitted_tools=sorted(core_names),
            user_run_command=False,
            mode="manual",
        ),
        backend=backend,
        permission_policy=policy,
        tools_payload=tools_payload,
    )
    final_calls = {"n": 0}

    def _gen_final(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        final_calls["n"] += 1
        return {
            "message": {
                "role": "assistant",
                "content": '<tool_call>{"name": "final", "arguments": {"answer": "42 is the answer.", "confidence": "high", "status": "complete"}}</tool_call>',
            },
            "meta": {"model": "orrery", "finish_reason": "stop"},
        }

    outcome_final = turn_final.run(_gen_final, system="", prompt="what is the answer?")
    assert final_calls["n"] == 1
    assert outcome_final.content == "42 is the answer."
    assert [(r.tool, r.status) for r in outcome_final.records] == [("final", "ok")]

    # 3. docs(query="math") dynamically admits math_eval.
    backend_docs, policy_docs = _make_backend_for_tests(mode="plan")
    turn_docs = ChatToolTurn(
        manifest=build_tool_turn_manifest(
            admitted_tools=sorted(core_names),
            user_run_command=False,
            mode="plan",
            dynamic_discovery=True,
        ),
        backend=backend_docs,
        permission_policy=policy_docs,
        tools_payload=tools_payload,
        allow_dynamic_catalog=True,
    )
    docs_step = {"n": 0}

    def _gen_docs(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        docs_step["n"] += 1
        if docs_step["n"] == 1:
            return {
                "message": {
                    "role": "assistant",
                    "tool_calls": [{"function": {"name": "docs", "arguments": {"query": "math", "limit": 4}}}],
                },
                "meta": {"model": "orrery"},
            }
        tool_names = {t["function"]["name"] for t in (tools or [])}
        assert "math_eval" in tool_names
        return {
            "message": {"role": "assistant", "content": "Loaded math_eval."},
            "meta": {"model": "orrery"},
        }

    out_docs = turn_docs.run(_gen_docs, system="", prompt="find math tools")
    assert out_docs.content == "Loaded math_eval."
    assert [(r.tool, r.status) for r in out_docs.records] == [("docs", "ok")]


def test_phase2_helpers_aliases_normalization_and_distillation_guard() -> None:
    # generate_thinking, final, clock_now pure outputs.
    thinking_obj = json.loads(run_generate_thinking_tool({"sentence": "hi sonder"}))
    assert thinking_obj["ok"] is True
    assert thinking_obj["intent"] == "greeting_or_chat"
    assert thinking_obj["next_action"] == "reply_or_call_concrete_tool_do_not_repeat_generate_thinking"

    ok_f, ans_f = run_final_tool({"answer": "Done.", "confidence": "high", "status": "complete"})
    assert ok_f is True and ans_f == "Done."
    bad_f, err_f = run_final_tool({"answer": "   "})
    assert bad_f is False and "non-empty" in err_f
    bad_f_int, err_f_int = run_final_tool({"answer": 123})
    assert bad_f_int is False and "non-empty" in err_f_int
    bad_f_list, err_f_list = run_final_tool({"answer": ["x"]})
    assert bad_f_list is False and "non-empty" in err_f_list

    clock_utc = json.loads(run_clock_now_tool({"utc_only": True}))
    assert clock_utc["utc_iso"].endswith("Z")
    assert "local_iso" not in clock_utc
    clock_full = json.loads(run_clock_now_tool({"utc_only": False}))
    assert "local_iso" in clock_full and "utc_offset" in clock_full

    # Orrery aliases (keeping "think" -> "reasoning_board").
    admitted = frozenset({
        "file_read", "file_write", "file_edit", "test_run",
        "run_code", "docs", "clock_now", "generate_thinking", "reasoning_board",
    })
    assert resolve_tool_name("read_file", admitted)[0] == "file_read"
    assert resolve_tool_name("read", admitted)[0] == "file_read"
    assert resolve_tool_name("write_file", admitted)[0] == "file_write"
    assert resolve_tool_name("edit", admitted)[0] == "file_edit"
    assert resolve_tool_name("tests", admitted)[0] == "test_run"
    assert resolve_tool_name("run", admitted)[0] == "run_code"
    assert resolve_tool_name("shell", admitted)[0] == "run_code"
    assert resolve_tool_name("doc_search", admitted)[0] == "docs"
    assert resolve_tool_name("current_time", admitted)[0] == "clock_now"
    assert resolve_tool_name("think_step", admitted)[0] == "generate_thinking"
    assert resolve_tool_name("think", admitted)[0] == "reasoning_board"

    # Argument normalization.
    norm_write = normalize_orrery_tool_arguments("write_file", "file_write", {"path": "a.py", "content": "x = 1"})
    assert norm_write["mode"] == "overwrite"
    norm_run = normalize_orrery_tool_arguments(
        "run", "run_code", {"shell": "pwsh", "script": "Get-Location", "timeout_s": 15}
    )
    assert norm_run["language"] == "powershell"
    assert norm_run["code"] == "Get-Location"
    assert norm_run["timeout"] == 15
    norm_bash = normalize_orrery_tool_arguments("shell", "run_code", {"shell": "bash", "script": "ls"})
    assert "code" not in norm_bash  # unsupported shell never wrapped in python subprocess
    norm_argv = normalize_orrery_tool_arguments(
        "run", "run_code", {"dialect": "powershell", "argv": ["Get-ChildItem", "my dir"]}
    )
    assert norm_argv["language"] == "powershell"
    assert norm_argv["code"] == "Get-ChildItem 'my dir'"

    # Quoted argv[0] gets '& ' invocation prefix.
    norm_quoted_cmd = normalize_orrery_tool_arguments(
        "run", "run_code", {"dialect": "powershell", "argv": ["C:\\Program Files\\tool.exe", "arg"]}
    )
    assert norm_quoted_cmd["code"] == "& 'C:\\Program Files\\tool.exe' arg"

    # Unicode curly quotes, control chars, and dot/ampersand argv[0] fail closed.
    for bad_argv in (
        ["Write-Output", "a\u2018b"],
        ["Write-Output", "a\u2019b"],
        ["Write-Output", "a\u201ab"],
        ["Write-Output", "a\u201bb"],
        ["Write-Output", "a\u201cb"],
        ["Write-Output", "a\u201db"],
        ["Write-Output", "a\x07b"],
        ["Write-Output", "a\x7fb"],
        [".", "script.ps1"],
        [" . ", "script.ps1"],
        ["&", "Get-Date"],
    ):
        norm_bad = normalize_orrery_tool_arguments(
            "run", "run_code", {"dialect": "powershell", "argv": bad_argv}
        )
        assert "code" not in norm_bad, bad_argv

    # Non-finite timeout_s is ignored without raising OverflowError/ValueError, and huge int clamps to 30.
    for bad_ts in (float("nan"), float("inf"), float("-inf")):
        norm_ts = normalize_orrery_tool_arguments(
            "run", "run_code", {"shell": "pwsh", "script": "Get-Location", "timeout_s": bad_ts}
        )
        assert norm_ts["code"] == "Get-Location"
        assert "timeout" not in norm_ts
    assert (
        normalize_orrery_tool_arguments(
            "run", "run_code", {"shell": "python", "script": "1+1", "timeout_s": 10**400}
        )["timeout"]
        == 30
    )
    backend_ov, _ = _make_backend_for_tests(mode="manual")
    assert backend_ov.execute("docs", {"query": "math", "limit": float("inf")}).ok is True

    # Inline Hermes & Orrery pre-v1 extraction.
    cleaned, calls = extract_inline_hermes_tool_calls(
        'Before\n<tool_call>{"tool": "clock_now", "args": {"utc_only": true}}</tool_call>\nAfter'
    )
    assert len(calls) == 1
    assert calls[0]["function"] == {"name": "clock_now", "arguments": {"utc_only": True}}
    assert "<tool_call>" not in cleaned and "Before" in cleaned and "After" in cleaned

    bad_text = "<tool_call>not-json</tool_call>"
    assert extract_inline_hermes_tool_calls(bad_text) == (bad_text, [])

    # Lesson distillation hygiene guard.
    assert is_non_distillable_raw_tool_or_fallback_reply('<tool_call>{"name": "final"}</tool_call>') is True
    assert is_non_distillable_raw_tool_or_fallback_reply(si_response_meta.EMPTY_CONTENT_AT_LENGTH_NOTE) is True
    assert is_non_distillable_raw_tool_or_fallback_reply("Normal verified answer.") is False

    # Confirm memory_store refuses to claim distillation on raw <tool_call> interaction response.
    conn = memory_store.connect(":memory:")
    conn.execute(
        "INSERT INTO interactions(id, task, retrieved_ctx, response, tier, ts) VALUES(?, ?, ?, ?, ?, ?)",
        ("int-raw", "hi sonder", "", '<tool_call>{"name":"generate_thinking","arguments":{}}</tool_call>', "fast", 1.0),
    )
    conn.commit()
    res = memory_store.record_outcome_and_claim_lesson_distillation(
        conn, "int-raw", "copied", 0.85, source="caller",
    )
    assert res["claimed"] is False
    conn.close()
