"""A failed turn DB open must not leak the turn's system-prompt pin (ag-perf-005).

``_answer_with_history_impl`` pins the disk-backed system-prompt parts for the
turn. If opening the turn's SQLite handle fails (locked DB, permission, disk),
that pin must be released before the exception leaves the function; otherwise
a later turn on the same (reused) thread keeps the stale profile/goal/playbook.
"""
from __future__ import annotations

import sqlite3

import pytest

import server
from sonder_runtime.adapters import memory_store


def _stub_turn(monkeypatch, tmp_path, read_calls, systems_seen):
    tier_escalation = server.tier_escalation
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "control_command", lambda *a, **k: None)
    monkeypatch.setattr(
        server._tool_lane_guard,
        "chat_target",
        lambda *_a, **_k: ("model-a", False, False, "general"),
    )
    rung = tier_escalation.Rung(tier="general", model="model-a", cloud=False, augment=False)
    monkeypatch.setattr(
        server,
        "_default_route_plan",
        lambda _p, _start: tier_escalation.Plan(rungs=(rung,), task="chat", confidence=1.0),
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
    monkeypatch.setattr(server, "_gate_answer_code", lambda resp, **_k: (resp, True, False, {}))

    def read_ctx():
        read_calls.append(1)
        return ("profile-v%d" % len(read_calls), "emotions", "", "", "")

    monkeypatch.setattr(server, "_read_system_context", read_ctx)

    def fake_make_generate(model, system, *_a, **_k):
        systems_seen.append(system)

        def _gen(_p, _h=None):
            return "reply"
        return _gen

    monkeypatch.setattr(server, "_make_generate", fake_make_generate)


def test_failed_turn_db_open_releases_system_context_and_prompt_pins(tmp_path, monkeypatch):
    read_calls, systems_seen = [], []
    _stub_turn(monkeypatch, tmp_path, read_calls, systems_seen)

    real_connect = memory_store.connect

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(memory_store, "connect", locked)
    with pytest.raises(sqlite3.OperationalError) as failure:
        server._answer_with_history_impl("hello", [], capture_session=False)
    assert read_calls == [1]

    # ``failure`` still holds the traceback (and so the failed turn's frame),
    # as any caller that logs or stores the exception does: the pins must be
    # clear now, not whenever that frame is garbage-collected.
    assert failure.value is not None
    assert getattr(server._SYSTEM_CONTEXT, "parts", None) is None
    assert getattr(server._prompts._TURN, "pins", None) is None

    # The next turn on this thread reads the system context afresh.
    monkeypatch.setattr(memory_store, "connect", real_connect)
    reply = server._answer_with_history_impl("hello again", [], capture_session=False)
    assert "reply" in reply
    assert len(read_calls) == 2
    assert systems_seen and all("profile-v2" in s for s in systems_seen)
    assert getattr(server._SYSTEM_CONTEXT, "parts", None) is None
