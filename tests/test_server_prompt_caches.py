"""Tests for prompt/system-context caching and bounded model metadata caches."""
from __future__ import annotations

import builtins
import os
from types import SimpleNamespace

import pytest

import server
from sonder_runtime.platform import system_profile


def test_answer_with_history_pins_stable_system_context_across_rungs(tmp_path, monkeypatch):
    tier_escalation = server.tier_escalation
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "control_command", lambda *a, **k: None)
    monkeypatch.setattr(
        server._tool_lane_guard,
        "chat_target",
        lambda *_a, **_k: ("model-a", False, False, "general"),
    )
    rung1 = tier_escalation.Rung(tier="general", model="model-a", cloud=False, augment=False)
    rung2 = tier_escalation.Rung(tier="code", model="model-b", cloud=False, augment=False)
    monkeypatch.setattr(
        server,
        "_default_route_plan",
        lambda _p, _start: tier_escalation.Plan(rungs=(rung1, rung2), task="chat", confidence=1.0),
    )
    monkeypatch.setattr(
        server._overflow_route,
        "plan",
        lambda _srv, _p, _h, plan, context_size="": (plan, None),
    )
    monkeypatch.setattr(server, "_should_learn", lambda *_a, **_k: False)
    monkeypatch.setattr(server, "_bridge_provider_for_tier", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_auto_model_context", lambda _m: 4096)
    monkeypatch.setattr(server, "_cache_model_revision", lambda _m: "")
    monkeypatch.setattr(server, "_ollama_endpoint_is_local", lambda: True)
    monkeypatch.setattr(server, "_web_denial_guard", lambda *a, **k: None)
    monkeypatch.setattr(server, "_capture_durable_session_turn", lambda *a, **k: None)
    monkeypatch.setattr(server, "_note_escalation", lambda *a, **k: None)
    monkeypatch.setattr(
        server,
        "_gate_answer_code",
        lambda resp, **_k: (resp, True, False, {}),
    )

    read_calls = []

    def spy_read_ctx():
        read_calls.append(1)
        return ("profile", "emotions", "", "", "")

    monkeypatch.setattr(server, "_read_system_context", spy_read_ctx)

    attempts = []

    def fake_make_generate(model, *_a, **_k):
        def _gen(_p, _h=None):
            attempts.append(model)
            # First rung returns empty to force escalation to second rung.
            return "" if len(attempts) == 1 else "final reply"
        return _gen

    monkeypatch.setattr(server, "_make_generate", fake_make_generate)

    reply = server._answer_with_history_impl("hello", [], capture_session=False)
    assert "final reply" in reply
    assert attempts == ["model-a", "model-b"]
    # Both rungs must share the single turn-pinned _read_system_context() read.
    assert len(read_calls) == 1
    assert getattr(server._SYSTEM_CONTEXT, "parts", None) is None


def test_system_profile_caches_by_mtime_and_invalidates_on_write(tmp_path, monkeypatch):
    monkeypatch.setattr(system_profile, "workspace_root", lambda: str(tmp_path))
    monkeypatch.delenv("SONDER_SYSTEM_PROFILE", raising=False)
    profile_path = tmp_path / "system_profile.md"
    system_profile.write_profile("v1 instructions")

    open_reads = []
    real_open = builtins.open

    def spy_open(file, mode="r", *args, **kwargs):
        if "r" in mode and os.path.normcase(os.path.abspath(os.fspath(file))) == os.path.normcase(
            os.path.abspath(str(profile_path))
        ):
            open_reads.append(1)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_open)

    first = system_profile.system_prompt()
    second = system_profile.system_prompt()
    assert first == second
    assert "v1 instructions" in first
    # Second read with unchanged file stat must hit the mtime cache.
    assert len(open_reads) == 1

    # Same-length write via write_profile must immediately invalidate cache.
    system_profile.write_profile("v2 instructions")
    third = system_profile.system_prompt()
    assert "v2 instructions" in third
    assert len(open_reads) == 2

    # External disk edit with updated mtime must invalidate cache too.
    profile_path.write_text("v3 external edit\n", encoding="utf-8")
    st = os.stat(profile_path)
    os.utime(profile_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    fourth = system_profile.system_prompt()
    assert "v3 external edit" in fourth
    assert len(open_reads) == 3


def test_think_option_unsupported_cache_is_bounded_oldest_first():
    saved = set(server._THINK_OPTION_UNSUPPORTED_CACHE)
    server._THINK_OPTION_UNSUPPORTED_CACHE.clear()
    try:
        for i in range(300):
            server._remember_unsupported_think_option(f"think-model-{i}")
        assert len(server._THINK_OPTION_UNSUPPORTED_CACHE) <= 256
        assert server._think_option_supported("think-model-0") is True
        assert server._think_option_supported("think-model-299") is False
    finally:
        server._THINK_OPTION_UNSUPPORTED_CACHE.clear()
        server._THINK_OPTION_UNSUPPORTED_CACHE.update(saved)


def test_model_prompt_identity_cache_is_bounded_oldest_first(monkeypatch):
    monkeypatch.setattr(server, "BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        server,
        "OLLAMA_POOL",
        SimpleNamespace(configured_origins=("http://127.0.0.1:11434",)),
    )
    monkeypatch.setattr(server, "_get", lambda *_a, **_k: {})
    server._MODEL_PROMPT_IDENTITY_CACHE.clear()
    try:
        for i in range(300):
            assert server._model_prompt_identity(f"missing-id-{i}") == (None, None)
        assert len(server._MODEL_PROMPT_IDENTITY_CACHE) <= 256
        assert "missing-id-0" not in server._MODEL_PROMPT_IDENTITY_CACHE
        assert "missing-id-299" in server._MODEL_PROMPT_IDENTITY_CACHE
    finally:
        server._MODEL_PROMPT_IDENTITY_CACHE.clear()


def test_model_context_and_geometry_caches_are_bounded_oldest_first(monkeypatch):
    monkeypatch.setattr(
        server,
        "_get",
        lambda _path, model=None: {
            "object": "list",
            "data": [{"id": model or "", "context_length": 8192}],
        },
    )
    server._MODEL_CONTEXT_CACHE.clear()
    server._MODEL_GEOMETRY_CACHE.clear()
    try:
        for i in range(300):
            server._model_context_metadata(f"ctx-model-{i}")
        assert len(server._MODEL_CONTEXT_CACHE) <= 256
        assert len(server._MODEL_GEOMETRY_CACHE) <= 256
        assert "ctx-model-0" not in server._MODEL_CONTEXT_CACHE
        assert "ctx-model-299" in server._MODEL_CONTEXT_CACHE
        assert "ctx-model-0" not in server._MODEL_GEOMETRY_CACHE
        assert "ctx-model-299" in server._MODEL_GEOMETRY_CACHE
    finally:
        server._MODEL_CONTEXT_CACHE.clear()
        server._MODEL_GEOMETRY_CACHE.clear()


def test_thinking_capability_cache_is_bounded_oldest_first():
    saved = dict(server._THINKING_CAPABILITY_CACHE)
    server._THINKING_CAPABILITY_CACHE.clear()
    try:
        for i in range(300):
            server._remember_thinking_model(f"reasoner-{i}")
        assert len(server._THINKING_CAPABILITY_CACHE) <= 256
        assert "reasoner-0" not in server._THINKING_CAPABILITY_CACHE
        assert server._THINKING_CAPABILITY_CACHE.get("reasoner-299") is True
    finally:
        server._THINKING_CAPABILITY_CACHE.clear()
        server._THINKING_CAPABILITY_CACHE.update(saved)


def test_model_context_memory_tables_are_bounded_oldest_first():
    memory = server._MODEL_CONTEXT_MEMORY
    memory.clear()
    try:
        for i in range(300):
            name = f"ctxmem-{i}"
            memory.settle(name, 4096, 8192, "1B")
            memory.metadata_unavailable(f"never-probed-{i}", None, None, cloud=False, pinned=False)
        assert len(memory._last_success) <= 256
        assert len(memory._declared) <= 256
        assert len(memory._unprobed_logged) <= 256
        assert memory.recall("ctxmem-0") == (None, None)
        assert memory.recall("ctxmem-299") == (8192, "1B")
        assert memory.declared_for("ctxmem-299") == 4096
    finally:
        memory.clear()
