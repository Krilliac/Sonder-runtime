"""Offline Wave 16D production tests. Run via verify_lane05.py for isolated RED and GREEN."""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import shutil
import sqlite3
import tempfile
import urllib.error
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ.update(CUDA_VISIBLE_DEVICES="-1", HIP_VISIBLE_DEVICES="", ROCR_VISIBLE_DEVICES="")

import pytest
from runtime import sonder_doctor as doctor
from sonder_runtime.adapters import memory_store as store
from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway
from sonder_runtime.adapters.updates import service as updates
from sonder_runtime.application.memory.hybrid_retrieval import (
    HybridMemoryRetriever,
    MemoryCandidate,
    RetrievalQuery,
)
from sonder_runtime.application.memory.memory_policy import (
    TemporalTruth,
    evaluate_retrieval,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.domain.factored_ctw_planner import (
    ACTIONS as _r4_ACTIONS,
)
from sonder_runtime.domain.factored_ctw_planner import (
    Plan as _r4_Plan,
)
from sonder_runtime.domain.factored_ctw_planner import (
    Signal as _r4_Signal,
)
from sonder_runtime.domain.factored_ctw_planner import (
    forecast_summary as _r4_forecast_summary,
)
from sonder_runtime.domain.gpu_admission import expert_model_shape
from sonder_runtime.domain.next_prompt import TurnContext as _r4_TurnContext
from sonder_runtime.domain.p5_2_workspace_predictor import (
    TARGET_RANKER_BACKEND as _r4_TARGET_RANKER_BACKEND,
)
from sonder_runtime.domain.p5_2_workspace_predictor import (
    WorkspaceSignal as _r4_WorkspaceSignal,
)


def _regression(test):
    """Declare an expected baseline failure without suppressing any pytest failure."""
    test.wave16d_regression = True
    return test


def _r1_setup(
    monkeypatch,
    *,
    payload=None,
    error=None,
    bound=True,
    fallback=None,
    mode="static",
    url="https://typed.example:11437",
    binding_error=None,
):
    from sonder_runtime.adapters import preflight, provider_bindings
    from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway

    seen = {"transport": [], "bindings": 0, "ca": [], "auth": []}
    config = SimpleNamespace(
        membership=SimpleNamespace(mode=mode),
        inference=SimpleNamespace(url=url, allow_remote=True, ca_bundle="fixture-ca.pem"),
        ollama=SimpleNamespace(allow_remote=False, ca_bundle=""),
    )
    monkeypatch.setenv("SONDER_INFERENCE_BASE_URL", "http://127.0.0.1:29999")
    monkeypatch.setattr(preflight, "_check_state_directories", lambda _: [])
    monkeypatch.setattr(
        preflight, "_check_disk_space", lambda _: preflight.CheckResult("disk", True, True, "ok")
    )
    monkeypatch.setattr(preflight, "_check_schema_versions", lambda _: [])
    monkeypatch.setattr(
        preflight, "_check_runtime_policy", lambda: preflight.CheckResult("policy", True, True, "ok")
    )
    monkeypatch.setattr(preflight, "_check_openrouter", lambda: None)
    monkeypatch.setattr(preflight, "_check_anthropic", lambda: None)
    monkeypatch.setattr(preflight.ollama_endpoint, "configure_typed_ca_bundle", seen["ca"].append)

    def bindings():
        seen["bindings"] += 1
        if binding_error is not None:
            raise ValueError(binding_error)
        return SimpleNamespace(
            bound_providers={"sonder_inference"} if bound else {"openai_compatible"},
            fallbacks={"sonder_inference": fallback} if fallback else {},
        )

    monkeypatch.setattr(provider_bindings, "provider_bindings_from_env", bindings)

    def auth(origin, *, configured_origin=None):
        seen["auth"].append((origin, configured_origin))
        return {}

    monkeypatch.setattr(gateway, "si_auth_headers", auth)

    def forbidden_gateway(*args, **kwargs):
        pytest.fail("preflight repeated the existing health request through a gateway")

    monkeypatch.setattr(gateway, "SonderInferenceGateway", forbidden_gateway)

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, limit):
            assert limit == 1_048_577
            return json.dumps(payload or {"status": "ready", "api_version": 1, "models": []}).encode()

    def open_url(request, *, timeout, allow_remote):
        seen["transport"].append((request.full_url, timeout, allow_remote))
        if error is not None:
            raise error
        return Response()

    monkeypatch.setattr(preflight.ollama_endpoint, "open_url", open_url)
    return preflight, config, seen


def _r1_provider(report):
    rows = [row for row in report.checks if row.name == "sonder_inference"]
    assert len(rows) == 1
    return rows[0]


@_regression
@pytest.mark.parametrize("synthetic", [False, True])
def test_r1_bound_provider_row_reuses_typed_probe(monkeypatch, synthetic):
    preflight, config, seen = _r1_setup(
        monkeypatch,
        payload={
            "status": "ready",
            "api_version": 1,
            "models": [{"id": "tiny"}],
            "synthetic": synthetic,
        },
    )
    report = preflight.run_preflight(config, ollama_timeout=0.375)
    row = _r1_provider(report)
    assert row.ok and not row.required and report.ok
    assert ("MOCK backend: synthetic output" in row.detail) is synthetic
    assert seen["transport"] == [("https://typed.example:11437/v1/sonder/health", 0.375, True)]
    assert seen["auth"] == [(config.inference.url, config.inference.url)]
    assert seen["ca"] == ["fixture-ca.pem"]
    assert seen["bindings"] == 1
    required = next(row for row in report.checks if row.name == "inference")
    assert required.ok and required.required


def test_r1_unbound_provider_adds_no_row(monkeypatch):
    preflight, config, seen = _r1_setup(monkeypatch, bound=False)
    report = preflight.run_preflight(config)
    assert not any(row.name == "sonder_inference" for row in report.checks)
    assert len(seen["transport"]) == 1


@_regression
def test_r1_real_default_bindings_preserve_retired_fallback(monkeypatch):
    from sonder_runtime.adapters import provider_bindings

    parse = provider_bindings.provider_bindings_from_env
    preflight, config, seen = _r1_setup(monkeypatch, error=OSError("offline"))
    monkeypatch.setattr(provider_bindings, "provider_bindings_from_env", lambda: parse({}))
    report = preflight.run_preflight(config)
    assert "fall back" not in _r1_provider(report).detail
    assert len(seen["transport"]) == 1
    assert all(set(row) == {"name", "ok", "required", "detail"} for row in report.as_dict()["checks"])
    with pytest.raises(ValueError):
        parse({"SONDER_INFERENCE_FALLBACK": "ollama"})


@pytest.mark.parametrize("check_ollama,mode", [(False, "local"), (False, "external"), (True, "external")])
def test_r1_offline_and_external_do_not_discover_or_probe(monkeypatch, check_ollama, mode):
    preflight, config, seen = _r1_setup(monkeypatch, mode=mode)
    report = preflight.run_preflight(config, check_ollama=check_ollama)
    assert not any(row.name == "sonder_inference" for row in report.checks)
    assert seen["transport"] == [] and seen["bindings"] == 0


@_regression
def test_r1_unreachable_row_preserves_required_failure_and_fallback(monkeypatch):
    preflight, config, seen = _r1_setup(
        monkeypatch,
        error=urllib.error.URLError("connection refused"),
        fallback="openai_compatible",
    )
    report = preflight.run_preflight(config)
    row = _r1_provider(report)
    assert not row.ok and not row.required and not report.ok
    assert "fall back to openai_compatible" in row.detail
    assert len(row.detail) <= 240
    assert len(seen["transport"]) == 1


@_regression
@pytest.mark.parametrize("code", [401, 403])
def test_r1_auth_failure_never_advertises_fallback(monkeypatch, code):
    error = urllib.error.HTTPError("https://typed.example/", code, "secret response", {}, None)
    preflight, config, _ = _r1_setup(monkeypatch, error=error, fallback="openai_compatible")
    report = preflight.run_preflight(config)
    row = _r1_provider(report)
    assert not row.ok and "fall back" not in row.detail
    assert "every request fails" in row.detail
    assert "secret response" not in row.detail
    assert not report.ok


@_regression
@pytest.mark.parametrize("api", [None, 2])
def test_r1_api_mismatch_is_optional_misconfiguration(monkeypatch, api):
    preflight, config, _ = _r1_setup(monkeypatch, payload={"status": "ready", "api_version": api})
    report = preflight.run_preflight(config)
    row = _r1_provider(report)
    assert not row.ok and not row.required and "every request fails" in row.detail
    assert report.ok


@_regression
def test_r1_invalid_bindings_report_bounded_scrubbed_optional_failure(monkeypatch):
    preflight, config, _ = _r1_setup(
        monkeypatch,
        binding_error="bad binding https://example.invalid/?token=fixture-secret\n" + "x" * 400,
    )
    row = _r1_provider(preflight.run_preflight(config))
    assert not row.ok and not row.required
    assert "invalid provider bindings" in row.detail
    assert "fixture-secret" not in row.detail and "\n" not in row.detail
    assert len(row.detail) <= 240


def test_r1_standalone_helper_keeps_no_argument_readiness_contract(monkeypatch):
    from sonder_runtime.adapters import preflight, provider_bindings
    from sonder_runtime.adapters.inference import sonder_inference_gateway as gateway

    seen = []
    monkeypatch.setattr(
        provider_bindings,
        "provider_bindings_from_env",
        lambda: SimpleNamespace(
            bound_providers={"sonder_inference"},
            fallbacks={},
        ),
    )

    class Gateway:
        def readiness(self):
            seen.append("readiness")
            return SimpleNamespace(kind="ready", detail="busy cached ready", synthetic=True)

    monkeypatch.setattr(gateway, "SonderInferenceGateway", Gateway)
    row = preflight._sonder_inference_result()
    assert row.ok and not row.required and "busy cached ready" in row.detail
    assert "MOCK backend: synthetic output" in row.detail
    assert seen == ["readiness"]


@_regression
@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("https://example.invalid", 429, "busy", {}, None),
        urllib.error.HTTPError("https://example.invalid", 503, "busy", {}, None),
        None,
    ],
)
def test_r1_capacity_is_not_a_connection_failure(monkeypatch, error):
    payload = {"status": "degraded", "api_version": 1, "error": {"code": "overloaded"}}
    preflight, config, _ = _r1_setup(monkeypatch, payload=payload, error=error, fallback="secondary")
    report = preflight.run_preflight(config)
    row = _r1_provider(report)
    assert not report.ok and not row.ok and "fall back" not in row.detail


@_regression
def test_r1_transport_diagnostics_are_safe_for_both_rows(monkeypatch):
    preflight, config, _ = _r1_setup(
        monkeypatch,
        error=OSError("private diagnostic\n" + "z" * 500),
        fallback="secondary",
    )
    report = preflight.run_preflight(config)
    assert "private diagnostic" not in str(report.as_dict())
    assert "fall back to secondary" in _r1_provider(report).detail


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@_regression
@pytest.mark.parametrize("include_stale", [False, True])
def test_r2_rank_excludes_only_invalid_candidates(include_stale):
    # A record restored without constructor validation may have conflicting links.
    overlap = TemporalTruth(NOW, supersedes=("prior",))
    object.__setattr__(overlap, "contradicts", ("prior",))
    rows = [
        MemoryCandidate(key, "release checklist", "semantic", NOW, temporal=truth)
        for key, truth in [
            ("self", TemporalTruth(NOW, supersedes=("self",))),
            ("conflict", overlap),
            ("valid", TemporalTruth(NOW, supersedes=("old",), contradicts=("other",))),
            ("none", None),
            ("self2", TemporalTruth(NOW, contradicts=("self2",))),
        ]
    ]
    query = RetrievalQuery("checklist", at=NOW, scope="local", include_stale=include_stale)
    result = HybridMemoryRetriever().retrieve(rows, query)
    assert {row.candidate.memory_id for row in result} == {"valid", "none"}


@_regression
def test_r2_preserves_independent_exclusion_reasons():
    temporal = TemporalTruth(NOW, valid_until=NOW, contradicts=("record",))
    decision = evaluate_retrieval(
        " record ",
        "semantic",
        temporal=temporal,
        now=NOW,
        freshness=0.0,
        privacy="secret",
    )
    assert decision.exclusion_reasons == (
        "retrieval scope required",
        "secret content is never retrievable",
        "invalid temporal relationships",
        "outside temporal validity interval",
        "stale memory excluded",
    )


@_regression
def test_r2_relationships_checked_first_and_error_not_disclosed():
    calls = []

    class BrokenTruth:
        def validate_relationships(self, memory_id):
            calls.append(memory_id)
            raise ValueError("private identifier")

        def is_valid_at(self, when):
            calls.append(when)
            return True

    decision = evaluate_retrieval("row", "working", temporal=BrokenTruth(), now=NOW)
    assert calls == ["row", NOW]
    assert decision.exclusion_reasons == ("invalid temporal relationships",)


def test_r2_constructor_still_rejects_contradiction():
    with pytest.raises(ValueError, match="both superseded and contradicted"):
        TemporalTruth(NOW, supersedes=("old",), contradicts=("old",))


@pytest.mark.parametrize("truth", [None, TemporalTruth(NOW, supersedes=("old",), contradicts=("other",))])
def test_r2_ordinary_retrieval_unchanged(truth):
    assert evaluate_retrieval("row", "working", temporal=truth, now=NOW).included


@pytest.fixture
def ledger():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        store.init_db(db)
        yield db
    finally:
        db.close()


def _usage(db, key="a"):
    return tuple(
        db.execute(
            "SELECT tokens_in, tokens_out, token_source FROM interactions WHERE id=?", (key,)
        ).fetchone()
    )


@_regression
@pytest.mark.parametrize("size", [16, 131072])
def test_r3_image_stripping_and_redaction_before_estimate(ledger, monkeypatch, size):
    uri = "data:image/png;base64," + "QUJD" * (size // 4)
    args = ("hidden " + uri, "see ![map](" + uri + ")", uri + " done")
    original = store.estimate_interaction_tokens
    calls = []

    def observe(*texts):
        calls.append(texts)
        return original(*texts)

    monkeypatch.setattr(store, "_redact_text_for_storage", lambda text: text.replace("hidden", "X"))
    monkeypatch.setattr(store, "estimate_interaction_tokens", observe)
    store.log_interaction(ledger, "a", *args, "code")
    saved = ledger.execute("SELECT task, retrieved_ctx, response FROM interactions").fetchone()
    assert calls == [tuple(saved)] and saved[0] == "X " + uri
    expected_in = (len("X [inline image]see [Generated image: map]") + 3) // 4
    expected_out = (len("[inline image] done") + 3) // 4
    assert _usage(ledger) == (expected_in, expected_out, "estimated")
    assert store.interaction_token_totals(ledger)["tokens_total"] == expected_in + expected_out


@_regression
@pytest.mark.parametrize("text", [None, ""])
def test_r3_empty_text_is_a_zero_estimate(ledger, text):
    store.log_interaction(ledger, "a", text, None, "", "code")
    assert _usage(ledger) == (0, 0, "estimated")


@pytest.mark.parametrize(
    "given,expected",
    [
        ((0, 0, "ollama"), (0, 0, "ollama")),
        ((0, None, None), (0, None, "provided")),
        ((None, 7, None), (None, 7, "provided")),
        ((None, 5, "mixed"), (None, 5, "mixed")),
        ((None, None, "upstream"), (None, None, "upstream")),
        ((None, None, ""), (None, None, "")),
        (("invalid", -1, None), (None, None, None)),
        (("8", 4, None), (8, 4, "provided")),
    ],
)
def test_r3_no_fallback_when_any_provider_data_exists(ledger, monkeypatch, given, expected):
    monkeypatch.setattr(store, "estimate_interaction_tokens", lambda *_: pytest.fail("unexpected estimate"))
    store.log_interaction(
        ledger,
        "a",
        "task",
        "context",
        "response",
        "code",
        tokens_in=given[0],
        tokens_out=given[1],
        token_source=given[2],
    )
    assert _usage(ledger) == expected


@_regression
@pytest.mark.parametrize("bad", [True, 2.5, float("inf"), 2**63])
def test_r3_invalid_counts_are_not_usage_or_estimates(ledger, bad):
    store.log_interaction(ledger, "a", "task", "", "reply", "code", tokens_in=bad)
    assert _usage(ledger) == (None, None, None)


@_regression
def test_r3_rollups_count_once_with_mixed_and_historical_rows(ledger):
    store.log_interaction(ledger, "a", "abc", "d", "12345", "code")
    store.log_interaction(ledger, "b", "x", "", "y", "code", tokens_in=0, tokens_out=4, token_source="ollama")
    store.log_interaction(ledger, "c", "x", "", "y", "code", tokens_in=2, tokens_out=3, token_source="mixed")
    ledger.execute("INSERT INTO interactions(id,tier,tokens_in,tokens_out) VALUES('old','code',7,8)")
    ledger.execute("INSERT INTO interactions(id,tier,task,response) VALUES('nulls','code','12345','r')")
    assert _usage(ledger) == (1, 2, "estimated")
    expected = {
        "interactions": 5,
        "exact_rows": 1,
        "estimated_rows": 2,
        "mixed_rows": 1,
        "unknown_rows": 1,
        "tokens_in": 12,
        "tokens_out": 18,
        "tokens_total": 30,
    }
    assert store.interaction_token_totals(ledger) == expected
    assert store.interaction_token_totals_by_tier(ledger) == [dict(expected, tier="code")]


class _r4_Planner:
    def __init__(self, *, cold=False, disagree=False):
        probabilities = [0.005] * len(_r4_ACTIONS)
        probabilities[1] = 0.9549998123
        self.plan = _r4_Plan(
            probabilities=tuple(probabilities),
            top=(1, 0, 2),
            action="test" if disagree else "implement",
            prompt="Implement the next change.",
            prefetch="ctx_pack",
            trials=70,
            calibrated_precision=0.987654321,
            lower_bound=0.951234567,
        )
        self.is_cold = cold
        self.contexts = []

    def predict(self, context):
        self.contexts.append(tuple(context))
        return self.plan


@_regression
def test_r4_forecast_consumes_native_capture_once_under_lock(monkeypatch):
    planner = _r4_Planner()
    service = NextPromptService(factored_planner=planner)
    ctx = _r4_TurnContext(last_prompt="implement change", scope_id="1" * 16)
    service._pending_top1_by_scope[ctx.resolved_scope_id()] = ("intent", "implement")
    pending_before = dict(service._pending_top1_by_scope)
    calls = []
    capture = service.capture_p4_signal

    def _r4_capture(*args, **kwargs):
        calls.append(kwargs)
        assert service._planner_lock._is_owned()
        return capture(*args, **kwargs)

    monkeypatch.setattr(service, "capture_p4_signal", _r4_capture)
    result = service.forecast_action(ctx, frontier_kind="implement")
    assert len(calls) == 1
    assert calls[0]["passive"] is True
    assert len(planner.contexts) == 1
    assert service._pending_top1_by_scope == pending_before
    assert result["prefetch_hint"] == "ctx_pack"


@_regression
def test_r4_passive_parameter_is_keyword_only():
    parameter = inspect.signature(NextPromptService.capture_p4_signal).parameters["passive"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False


@_regression
@pytest.mark.parametrize(
    "cold,disagree,allowed", [(False, False, True), (False, True, False), (True, False, False)]
)
def test_r4_passive_native_confidence_and_decision(cold, disagree, allowed):
    planner = _r4_Planner(cold=cold, disagree=disagree)
    service = NextPromptService(factored_planner=planner)
    ctx = _r4_TurnContext(scope_id="2" * 16)
    service._pending_top1_by_scope[ctx.resolved_scope_id()] = ("intent", "review")
    before = service.prediction_status_summary()
    native, summary = service.capture_p4_signal(ctx, passive=True)
    assert native.confidence == 0.9549998123
    assert summary["top_actions"][0]["probability"] == 0.955
    assert native.proactive_allowed is allowed
    assert native.cold is cold
    assert summary["prefetch_hint"] == (None if cold else "ctx_pack")
    assert service._pending_top1_by_scope[ctx.resolved_scope_id()] == ("intent", "review")
    assert service.prediction_status_summary() == before
    assert len(planner.contexts) == 1


@_regression
def test_r4_passive_p5_uses_identical_signal_and_workspace(monkeypatch):
    planner = _r4_Planner()
    redactions = []

    def _r4_redactor(text):
        redactions.append(text)
        return text

    service = NextPromptService(factored_planner=planner, redactor=_r4_redactor)
    ctx = _r4_TurnContext(last_prompt="review change", scope_id="3" * 16)
    workspace = _r4_WorkspaceSignal(dirty=("src/alpha.py",))
    history = (_r4_Signal("implement", "green", last_state=0),)
    captures = []
    builds = []
    build = service._build_signal

    def _r4_build(*args, **kwargs):
        sig = build(*args, **kwargs)
        builds.append(sig)
        return sig

    def _r4_rank(scope, sig, hist, ws, action, limit, *, passive=False):
        assert passive
        assert service._planner_lock._is_owned()
        captures.append((scope, sig, hist, ws, action, limit))
        return ({"rank": 1, "action": "review", "target": "src/alpha.py", "probability": 0.9},), None

    monkeypatch.setattr(service, "_build_signal", _r4_build)
    monkeypatch.setattr(service, "_rank_scoped_locked", _r4_rank)
    native, summary = service.capture_p4_signal(
        ctx, passive=True, workspace=workspace, history=history, frontier_kind="review"
    )
    assert len(builds) == 1
    assert len(captures) == 1
    assert captures[0] == (ctx.resolved_scope_id(), builds[0], history, workspace, None, 5)
    assert planner.contexts[0][-1] is captures[0][1]
    assert redactions == [ctx.last_prompt]
    assert summary["target_slot_candidates"][0]["target"] == "src/alpha.py"
    assert summary["target_ranker_backend"] == _r4_TARGET_RANKER_BACKEND
    assert native.source == "P4"


@_regression
def test_r4_passive_forecast_retains_foreign_scope_pending():
    service = NextPromptService()
    service._pending_top1_by_scope["4" * 16] = ("intent", "implement")
    service._pending_top1_by_scope["5" * 16] = ("intent", "test")
    before = dict(service._pending_top1_by_scope)
    native, summary = service.capture_p4_signal(_r4_TurnContext(scope_id="6" * 16), passive=True)
    assert service._pending_top1_by_scope == before
    assert summary["cold"] is True
    assert summary["target_slot_candidates"] == []
    assert native.proactive_allowed is False


def test_r4_active_capture_keeps_pending_and_legacy_summary():
    planner = _r4_Planner()
    service = NextPromptService(factored_planner=planner)
    ctx = _r4_TurnContext(last_prompt="implement change", scope_id="7" * 16)
    service._pending_top1_by_scope[ctx.resolved_scope_id()] = ("intent", "review")
    native, summary = service.capture_p4_signal(ctx, frontier_kind="implement")
    assert service._pending_top1_by_scope[ctx.resolved_scope_id()] == ("action", native.action)
    assert summary == _r4_forecast_summary(planner.plan, signal=planner.contexts[0][-1], cold=False)
    assert "target_slot_candidates" not in summary


@_regression
def test_r4_passive_restore_at_capacity_never_revokes_another_intent():
    first = _r4_TurnContext(last_prompt="implement", scope_id="a" * 16)
    second = _r4_TurnContext(last_prompt="implement", scope_id="b" * 16)
    source = NextPromptService()
    assert source.observe_target(second, "implement", "src/new.py")
    snapshot = source.p5_snapshot(second.scope_id)
    assert snapshot
    model = SimpleNamespace(observe=lambda *args, **kwargs: True)
    storage = SimpleNamespace(
        load_p5_snapshot=lambda scope: snapshot if scope == second.scope_id else None,
        load=lambda: model,
        save=lambda _: None,
    )
    service = NextPromptService(store=storage, max_p5_scopes=1)
    assert service.observe_target(first, "implement", "src/current.py")
    service._record_pending_top1(first.scope_id, "intent", "test")
    before = service.prediction_status_summary()
    result = service.forecast_action(second, frontier_kind="implement")
    assert any(row["target"] == "src/new.py" for row in result["target_slot_candidates"])
    assert service.prediction_status_summary() == before
    assert service._pending_top1_by_scope == {first.scope_id: ("intent", "test")}
    assert service.p5_snapshot(first.scope_id) and service.p5_snapshot(second.scope_id) is None
    assert service.observe_turn(first, "run tests")
    assert service.prediction_status_summary()["top1_hits"] == 1


@pytest.mark.parametrize("frontier,target", [("implement", "src/net.ts"), ("test", "tests/net.test.ts")])
def test_r4_forecast_retains_real_workspace_target_ranking(frontier, target):
    service = NextPromptService()
    ctx = _r4_TurnContext(scope_id="8" * 16)
    workspace = _r4_WorkspaceSignal(dirty=("src/net.ts",))
    summary = service.forecast_action(ctx, frontier_kind=frontier, workspace=workspace)
    assert summary["target_slot_candidates"][0]["target"] == target
    assert summary["prefetch_hint"] is None
    assert summary["display_notice"] is None
    assert service.p5_snapshot(ctx.resolved_scope_id()) is None
    assert service._pending_top1_by_scope == {}


@pytest.mark.parametrize("prompt", ["token = SYNTHETIC_VALUE", "secret content", ""])
def test_r4_forecast_redacts_context_and_preserves_summary(prompt, monkeypatch):
    planner = _r4_Planner()
    service = NextPromptService(
        factored_planner=planner,
        redactor=lambda text: "[REDACTED]" if text == "secret content" else text,
    )
    contexts = []
    build = service._build_signal

    def _r4_build(ctx, **kwargs):
        contexts.append(ctx)
        return build(ctx, **kwargs)

    monkeypatch.setattr(service, "_build_signal", _r4_build)
    result = service.forecast_action(_r4_TurnContext(last_prompt=prompt), frontier_kind="implement")
    assert len(contexts) == 1
    assert contexts[0].last_prompt == ""
    expected = _r4_forecast_summary(planner.plan, signal=planner.contexts[0][-1], cold=False)
    assert {key: result[key] for key in expected} == expected


def test_r4_idle_service_performs_no_planner_or_prefetch_work():
    class _r4_NoWorkHook:
        def __getattr__(self, name):
            raise AssertionError("forecast must not call a prewarm hook")

    planner = _r4_Planner()
    service = NextPromptService(factored_planner=planner, kv_hook=_r4_NoWorkHook())
    assert planner.contexts == []
    service.forecast_action(_r4_TurnContext(), frontier_kind="implement")
    assert len(planner.contexts) == 1


def _diag(fields):
    return {"runtime": {"diagnostics": {"batch_planner": fields}}}


def _costs(fields):
    projection = gateway.parse_batch_planner_preemption(_diag(fields))
    assert projection is not None
    return projection.last_recompute_us, projection.last_spill_us


RC = "last_preemption_recompute_cost_us"
SC = "last_preemption_spill_cost_us"
RA = "last_preemption_recompute_us"
SA = "last_preemption_spill_us"


@_regression
@pytest.mark.parametrize(
    "fields,expected",
    [
        ({RC: 37, SC: 19}, (37, 19)),
        ({RC: 0}, (0, None)),
        ({SC: 0.25}, (None, 0.25)),
        ({RC: None, SC: None}, (None, None)),
        ({RC: None, RA: 3, SA: 5}, (None, 5)),
        ({SC: None, "last_spill_us": 7, RA: 2}, (2, None)),
        ({RC: 37, RA: 38, SA: 7}, (None, 7)),
        ({RA: 1, "last_recompute_us": 2, SA: 5}, (None, 5)),
        ({SC: 1, SA: 1, "last_spill_us": False, RA: 5}, (5, None)),
        ({RC: 2**53 + 1, RA: 2**53}, (None, None)),
    ],
)
def test_a1_canonical_keys_and_alias_conflicts(fields, expected):
    assert _costs(fields) == expected


@_regression
@pytest.mark.parametrize("value", [True, False, -1, "37", {}, [], float("nan"), float("inf"), 1 << 1050])
def test_a1_invalid_duplicate_rejects_only_one_field(value):
    assert _costs({RC: value, RA: 37, SA: 19}) == (None, 19)


@pytest.mark.parametrize(
    "fields",
    [
        {RA: 37, SA: 19},
        {"last_recompute_us": 37, "last_spill_us": 19},
        {RC: 37, RA: 37.0, SC: 19, "last_spill_us": 19},
    ],
)
def test_a1_old_and_agreeing_aliases(fields):
    assert _costs(fields) == (37, 19)


@_regression
@pytest.mark.parametrize("location", ["default_second", "top", "direct"])
def test_a1_public_telemetry_selects_costs_without_changing_schema(location):
    chosen = _diag({RC: 37, SC: 19, "active_preemptions": 3, "preemption_spills": 2})
    doc = chosen
    if location == "default_second":
        doc = {**_diag({SA: 99}), "backends": [_diag({RA: 1}), dict(chosen, default=True)]}
    elif location == "direct":
        doc = chosen["runtime"]
    summary = gateway.summarize_decode_telemetry(doc)
    assert summary["available"]
    assert summary["batch_planner_preemption"] == {
        "active_preemptions": 3,
        "spill_count": 2,
        "recompute_count": 0,
        "last_recompute_us": 37,
        "last_spill_us": 19,
        "last_used_spill": None,
        "last_victim_action": None,
    }


@pytest.mark.parametrize("fields", [{"estimator_total_samples": 9}, {"active": -1, RC: 37}, {}])
def test_a1_unrecognized_or_invalid_counters_remain_absent(fields):
    assert gateway.parse_batch_planner_preemption(_diag(fields)) is None


@_regression
@pytest.mark.parametrize("total,active", [(8, 2), (1, 1), (2**32 - 1, 2**32 - 1)])
def test_b1_forward_only_validated_fields_through_doctor(total, active):
    wire = {"total": total, "active": active, "extra": "do not forward"}
    plan = {"profile": {"model": "models/tiny.gguf"}, "routed_experts": wire}
    provider = SimpleNamespace(plan_model=lambda **_: plan)
    try:
        summary = doctor._inference_node_placement_plan(
            {}, gateway=provider, plan_profile="demo", refresh=True
        )
        assert summary["model"] == "tiny.gguf"
        wire["active"] = 0
        assert summary.get("routed_experts") == {"total": total, "active": active}
    finally:
        doctor.clear_inference_plan_cache()


@pytest.mark.parametrize(
    "pair",
    [
        None,
        {},
        [],
        "8/2",
        {"active": 2},
        {"total": 8},
        *(
            {"total": total, "active": active}
            for total, active in (
                (8, 9),
                (8, 0),
                (8, -1),
                (0, 0),
                (False, 1),
                (8, True),
                (8.0, 2),
                (8, 2.0),
                ("8", 2),
                (8, "2"),
                (2**32, 1),
            )
        ),
    ],
)
def test_b1_doctor_omits_unavailable_or_invalid_data(pair):
    plan = {"profile": {"model": "8x2.gguf"}, "routed_experts": pair}
    assert "routed_experts" not in doctor._summarize_placement_plan(plan)
    assert "routed_experts" not in doctor._summarize_placement_plan({"profile": plan["profile"]})


def _model_info(total=8, active=2):
    return {
        "general.architecture": "glm4moe",
        "glm4moe.block_count": 2,
        "glm4moe.embedding_length": 32,
        "glm4moe.attention.head_count": 4,
        "glm4moe.expert_count": total,
        "glm4moe.expert_used_count": active,
        "glm4moe.expert_feed_forward_length": 64,
    }


@_regression
@pytest.mark.parametrize("total,active", [(8, 9), (8, [2, 9]), (2**32, 2)])
def test_b1_impossible_shape_is_unknown(total, active):
    assert expert_model_shape(_model_info(total, active)) is None


def test_b1_valid_shape_missing_active_and_mismatched_architecture():
    info = _model_info()
    shape = expert_model_shape(info)
    assert (shape.expert_count, shape.expert_used_count) == (8, 2)
    del info["glm4moe.expert_used_count"]
    info["other.expert_used_count"] = 9
    assert expert_model_shape(info).expert_used_count == 0
    info["general.architecture"] = "other"
    assert expert_model_shape(info) is None


@_regression
@pytest.mark.parametrize("code", [*range(32), 127])
def test_url_rejects_every_raw_control_before_parsing(monkeypatch, code):
    calls = []
    parse = gateway.urlsplit_or_none

    def spy(value):
        calls.append(True)
        return parse(value)

    monkeypatch.setattr(gateway, "urlsplit_or_none", spy)
    for text in ("http://local{}host:8000/", "{}https://example.invalid", "https://example.invalid/a{}"):
        with pytest.raises(gateway.InvalidInput) as caught:
            gateway.normalize_base_url(text.format(chr(code)))
        assert not calls
        assert str(caught.value) == "sonder-inference base URL contains a control character"


@pytest.mark.parametrize(
    "url,expected",
    [
        (" http://localhost:8000/ ", "http://localhost:8000"),
        ("https://example.invalid/a%20b/", "https://example.invalid/a%20b"),
        ("http://[::1]:8000", "http://[::1]:8000"),
        ("http://0.0.0.0:8000", "http://127.0.0.1:8000"),
    ],
)
def test_url_valid_endpoints(url, expected):
    assert gateway.normalize_base_url(url) == expected


@pytest.fixture
def tmp_path(monkeypatch):
    # The worker already isolates TEMP. Inherit the lane's sandbox ACL and
    # leave Windows ACL management outside these validator parsing tests.
    root = Path(tempfile.gettempdir()).resolve() / ("fixture-" + uuid.uuid4().hex[:8])
    root.mkdir()
    try:
        (root / updates._STAGING_SUBDIR).mkdir()
        if os.name == "nt":
            monkeypatch.setattr(updates, "_apply_restrictive_staging_acl", lambda _: None)
        yield root
    finally:
        assert root.resolve().parent == Path(tempfile.gettempdir()).resolve()
        shutil.rmtree(root)


def _staged(tmp_path, legacy, raw):
    base = tmp_path if legacy else tmp_path / updates._STAGING_SUBDIR
    base.mkdir(exist_ok=True)
    (base / "tiny.partial").write_bytes(b"a")
    path = base / "tiny.partial.validators.json"
    path.write_bytes(raw)
    return path


def _download(tmp_path, seen):
    def open_fixture(url, headers):
        seen.append(headers)
        response = io.BytesIO(b"b" if headers else b"ab")
        response.status = 206 if headers else 200
        response.headers = {}
        return response

    return updates.resumable_download(
        "https://example.invalid/tiny",
        tmp_path / "tiny",
        expected_length=2,
        expected_sha256=hashlib.sha256(b"ab").hexdigest(),
        validators={"etag": "same"},
        opener=open_fixture,
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("size", [65535, 65536])
def test_sidecar_boundary_preserves_resume(tmp_path, legacy, size):
    _staged(tmp_path, legacy, b'{"etag":"same"}'.ljust(size))
    seen = []
    assert _download(tmp_path, seen)["resumed"] is True
    assert seen == [{"Range": "bytes=1-"}]
    assert (tmp_path / "tiny").read_bytes() == b"ab"


@_regression
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("growing", [False, True])
@pytest.mark.parametrize(
    "raw",
    [
        b'{"etag":"same"}'.ljust(65536) + b"!",
        b'{"etag":"same"}' + b" " * 65522,
        b'{"etag":"' + b"\xc3\xa9" * 32768 + b'"}',
    ],
    ids=["valid_prefix", "one_over", "multibyte"],
)
def test_sidecar_bound_before_decode_even_if_size_changes(tmp_path, monkeypatch, legacy, growing, raw):
    path = _staged(tmp_path, legacy, raw)
    opened = updates._open_existing_single_link_read
    fdopen = os.fdopen
    watched = set()
    reads = []
    seen = []

    def track(file, label, **kw):
        fd, st = opened(file, label, **kw)
        if label == "validator sidecar":
            watched.add(fd)
            if growing:
                st = SimpleNamespace(st_size=10)
        return fd, st

    def wrap(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        if fd in watched:
            watched.remove(fd)
            read = stream.read

            def record(*params):
                reads.append(params)
                return read(*params)

            stream.read = record
        return stream

    monkeypatch.setattr(updates, "_open_existing_single_link_read", track)
    monkeypatch.setattr(os, "fdopen", wrap)
    with pytest.raises(updates.UpdateError, match="validator sidecar exceeds inspection limit"):
        _download(tmp_path, seen)
    assert seen == []
    assert reads == ([(65537,)] if growing else [])
    assert path.read_bytes() == raw
    assert (path.parent / "tiny.partial").read_bytes() == b"a"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("raw", [b"not-json", b"\xff", b'{"etag":"changed"}', b"null"])
def test_sidecar_invalid_or_stale_restarts_cleanly(tmp_path, legacy, raw):
    _staged(tmp_path, legacy, raw)
    seen = []
    assert not _download(tmp_path, seen)["resumed"]
    assert seen == [{}]


@_regression
@pytest.mark.parametrize(
    "raw",
    [b'["same"]', b'"same"', b"1", b"[" * 1500 + b"]" * 1500],
    ids=["array", "string", "integer", "deep"],
)
def test_sidecar_non_object_or_deep_json_never_used_for_resume(tmp_path, raw):
    _staged(tmp_path, False, raw)
    seen = []
    assert not _download(tmp_path, seen)["resumed"]
    assert seen == [{}]
