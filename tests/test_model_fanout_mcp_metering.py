"""Tests for SaaS rate limiting and metering on MCP model_fanout_resume / synthesize."""
from __future__ import annotations

import json
from types import SimpleNamespace

import server


def _setup_mcp_account(monkeypatch, *, rate_result=(True, ""), meter_result=(True, "")):
    calls: list[tuple] = []
    account = {"username": "dev1", "role": "developer", "tier": "free"}
    monkeypatch.setattr(server, "_deployment_authenticates_callers", lambda: True)
    monkeypatch.setattr(server, "_developer_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "_direct_fanout_identity", lambda _tok: ("fo-dev1", account))
    monkeypatch.setattr(server, "_open_db", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        server.admin_auth,
        "rate_limit",
        lambda _conn, acc: calls.append(("rate_limit", acc["username"])) or rate_result,
    )
    monkeypatch.setattr(
        server.admin_auth,
        "meter_usage",
        lambda _conn, acc, tokens: calls.append(("meter_usage", acc["username"], tokens)) or meter_result,
    )
    return calls


def test_mcp_fanout_resume_enforces_rate_limit_and_metering(monkeypatch):
    calls = _setup_mcp_account(monkeypatch, rate_result=(False, "per-minute limit reached"))
    store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"},
        can_resume=lambda *_a, **_kw: calls.append(("can_resume",)) or True,
        resume_run=lambda *_a, **_kw: calls.append(("resume_run",)) or {"id": "fan-1"},
    )
    monkeypatch.setattr(server, "fanout_store", store)
    monkeypatch.setattr(server, "_execute_fanout_run", lambda _id: calls.append(("execute",)) or {"id": _id})

    reply = server.model_fanout_resume("fan-1", include_failed=True, token="tok")
    assert "per-minute limit reached" in reply
    assert calls == [("rate_limit", "dev1")]


def test_mcp_fanout_resume_non_resumable_is_not_metered(monkeypatch):
    calls = _setup_mcp_account(monkeypatch)
    store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"},
        can_resume=lambda *_a, **_kw: calls.append(("can_resume",)) or False,
        resume_run=lambda *_a, **_kw: calls.append(("resume_run",)) or None,
    )
    monkeypatch.setattr(server, "fanout_store", store)
    monkeypatch.setattr(server, "_execute_fanout_run", lambda _id: calls.append(("execute",)) or {"id": _id})

    reply = server.model_fanout_resume("fan-1", include_failed=True, token="tok")
    assert "not resumable" in reply
    assert calls == [("rate_limit", "dev1"), ("can_resume",)]


def test_mcp_fanout_resume_meter_refusal_stops_before_mutation(monkeypatch):
    calls = _setup_mcp_account(monkeypatch, meter_result=(False, "monthly token limit exceeded"))
    store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"},
        can_resume=lambda *_a, **_kw: calls.append(("can_resume",)) or True,
        resume_run=lambda *_a, **_kw: calls.append(("resume_run",)) or {"id": "fan-1"},
    )
    monkeypatch.setattr(server, "fanout_store", store)
    monkeypatch.setattr(server, "_execute_fanout_run", lambda _id: calls.append(("execute",)) or {"id": _id})

    reply = server.model_fanout_resume("fan-1", include_failed=True, token="tok")
    assert "monthly token limit exceeded" in reply
    assert [c[0] for c in calls] == ["rate_limit", "can_resume", "meter_usage"]


def test_mcp_fanout_resume_charges_once_on_success(monkeypatch):
    calls = _setup_mcp_account(monkeypatch)
    store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"},
        can_resume=lambda *_a, **_kw: calls.append(("can_resume",)) or True,
        resume_run=lambda run_id, **_kw: calls.append(("resume_run",)) or {"id": run_id},
    )
    monkeypatch.setattr(server, "fanout_store", store)
    monkeypatch.setattr(server, "_execute_fanout_run", lambda run_id: calls.append(("execute",)) or {"id": run_id, "status": "completed"})

    reply = json.loads(server.model_fanout_resume("fan-1", include_failed=True, token="tok"))
    assert reply == {"id": "fan-1", "status": "completed"}
    assert [c[0] for c in calls] == ["rate_limit", "can_resume", "meter_usage", "resume_run", "execute"]


def test_mcp_fanout_synthesize_rate_limit_and_metering(monkeypatch):
    calls = _setup_mcp_account(monkeypatch, meter_result=(False, "monthly token limit exceeded"))
    store = SimpleNamespace(get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"})
    monkeypatch.setattr(server, "fanout_store", store)
    monkeypatch.setattr(server, "_fanout_synthesis_model", lambda _m: calls.append(("model",)) or "local-a")
    monkeypatch.setattr(server, "_fanout_synthesis_sources", lambda _r: calls.append(("sources",)) or ("bundle", ["h1", "h2"]))
    monkeypatch.setattr(server, "_fanout_synthesis_prompt", lambda _b, _m: calls.append(("context_fit",)) or ("prompt", 4096))
    monkeypatch.setattr(server, "_fanout_synthesis_generate", lambda _m, _b: calls.append(("generate",)) or "answer")

    reply = server.model_fanout_synthesize("fan-1", "local-a", token="tok")
    assert "monthly token limit exceeded" in reply
    assert [c[0] for c in calls] == ["rate_limit", "model", "sources", "context_fit", "meter_usage"]


def test_mcp_fanout_synthesize_config_error_is_not_metered(monkeypatch):
    calls = _setup_mcp_account(monkeypatch)
    store = SimpleNamespace(get_run=lambda run_id: {"id": run_id, "request_owner": "fo-dev1"})
    monkeypatch.setattr(server, "fanout_store", store)

    def fail_sources(_run):
        calls.append(("sources",))
        raise server.ModelCallError("configuration", "requires at least two complete answers")

    monkeypatch.setattr(server, "_fanout_synthesis_model", lambda _m: calls.append(("model",)) or "local-a")
    monkeypatch.setattr(server, "_fanout_synthesis_sources", fail_sources)

    reply = server.model_fanout_synthesize("fan-1", "local-a", token="tok")
    assert "requires at least two complete answers" in reply
    assert [c[0] for c in calls] == ["rate_limit", "model", "sources"]
