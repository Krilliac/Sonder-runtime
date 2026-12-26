"""Wave-15E integration tests: admission, continuation recovery, /next --observe, TREE2 telemetry, NPU warmup."""
from __future__ import annotations

import os

os.environ.update(
    CUDA_VISIBLE_DEVICES="-1",
    HIP_VISIBLE_DEVICES="",
    ROCR_VISIBLE_DEVICES="",
    OMP_NUM_THREADS="2",
)

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from sonder_runtime.adapters.accelerators.npu import service as npu_service
from sonder_runtime.adapters.execution import effect_fence
from sonder_runtime.adapters.fleet_admission import FleetPressureSource, PressureGateway
from sonder_runtime.adapters.inference import sonder_inference_gateway as sig_mod
from sonder_runtime.adapters.inference.telemetry import from_openai_compatible
from sonder_runtime.adapters.model_gateway_factory import build_model_gateway
from sonder_runtime.adapters.persistence import fleet_store
from sonder_runtime.adapters.persistence.durable_continuation import (
    SQLiteDurableContinuationRepository,
)
from sonder_runtime.adapters.persistence.next_prompt_store import JsonNextPromptStore
from sonder_runtime.adapters.subagents import LocalSubagentProvider
from sonder_runtime.application.context import OperationContext, local_owner_context
from sonder_runtime.application.observability.runtime_telemetry import _sanitize_timings
from sonder_runtime.application.ports.continuation_mutations import (
    ContinuationCleanupRequired,
    ContinuationCommitAmbiguous,
    PreparedContinuationMutation,
    prepare_call,
)
from sonder_runtime.application.ports.continuation_records import (
    ChildSessionLineage,
    DurableChildSession,
)
from sonder_runtime.application.ports.model_gateway import (
    Embedding,
    ModelRequest,
    ModelResponse,
)
from sonder_runtime.application.ports.subagents import (
    SubagentBudget,
    SubagentRequest,
    SubagentStatus,
)
from sonder_runtime.application.ports.worker_registry import WorkerLaunch
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.application.session import provider_attempts
from sonder_runtime.application.subagents.continuable import ContinuableCheckpoint
from sonder_runtime.application.subagents.durable_continuation import (
    DurableCancellation,
    DurableContinuationRepository,
    DurableContinuationService,
)
from sonder_runtime.application.worker_registry.continuation import ContinuationWorkerRegistry
from sonder_runtime.bootstrap.continuation_recovery import ContinuationRecoveryGate
from sonder_runtime.domain.common.errors import CapacityExceeded, DependencyUnavailable
from sonder_runtime.domain.next_prompt import TurnContext, derive_scope_id
from sonder_runtime.domain.p5_2_workspace_predictor import TARGET_RANKER_BACKEND, P5TargetPredictor
from sonder_runtime.interfaces.repl.facades.next_prompt import (
    parse_next_command,
    record_choice,
)


# ---------------------------------------------------------------------------
# 1. W18-N02 BackpressureChain + FleetPressureSource + PressureGateway
# ---------------------------------------------------------------------------


class _SyntheticBackend:
    def __init__(self) -> None:
        self.keys: list[str] = []

    def generate(self, request: ModelRequest, context: OperationContext) -> ModelResponse:
        self.keys.append(context.correlation_id)
        return ModelResponse("done", "synthetic", request.tier)

    def embed(self, texts: Sequence[str], context: OperationContext) -> Sequence[Embedding]:
        self.keys.append(context.correlation_id)
        return ()

    def generate_batch(self, requests: Sequence[ModelRequest], context: OperationContext) -> None:
        self.keys.append(context.correlation_id)


def test_composed_gateway_admission_no_backend_on_shed() -> None:
    pressure = "low"
    calls = _SyntheticBackend()
    gateway = build_model_gateway(
        backend="sonder_inference",
        provider_factories={"sonder_inference": lambda: calls},
        pressure_source=lambda: pressure,
    )
    assert isinstance(gateway, PressureGateway)
    req = ModelRequest("synthetic", "code", options={"pressure": "low"})
    for band, key, admitted in (
        ("low", "a", True),
        ("medium", "a", False),
        ("medium", "a", False),
        ("medium", "b", True),
        ("high", "b", True),
        ("high", "a", False),
        ("critical", "b", False),
    ):
        pressure = band
        context = local_owner_context(correlation_id=key)
        before = len(calls.keys)
        if admitted:
            assert gateway.generate(req, context).text == "done"
            assert len(calls.keys) == before + 1
        else:
            with pytest.raises(CapacityExceeded) as error:
                gateway.generate(req, context)
            assert error.value.retryable and len(str(error.value)) < 80
            assert len(calls.keys) == before
    with pytest.raises(CapacityExceeded):
        gateway.embed(("synthetic",), context)
    with pytest.raises(CapacityExceeded):
        gateway.generate_batch((req,), context)
    assert calls.keys == ["a", "b", "b"]
    assert gateway.pressure_counts() == {"admitted": 3, "shed": 6, "total": 9}
    assert not hasattr(gateway, "generate_strict_alias")
    pressure = "unknown"
    with pytest.raises(DependencyUnavailable):
        gateway.generate(req, context)
    assert calls.keys == ["a", "b", "b"]


def test_trusted_snapshot_throttle_and_thread_safe_counts() -> None:
    clock = [1.0]
    samples: list[float] = []

    def sample() -> dict[str, object]:
        samples.append(clock[0])
        return {"active_model_calls": 10, "worker_slots_total": 10}

    source = FleetPressureSource(sample, lambda: clock[0])
    backend = _SyntheticBackend()
    gateway = PressureGateway(backend, source)

    def submit(key: int) -> None:
        with pytest.raises(CapacityExceeded):
            gateway.generate(
                ModelRequest("synthetic", "code"),
                local_owner_context(correlation_id=str(key)),
            )

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(submit, range(32)))
    assert samples == [1.0]
    clock[0] += 1.0
    submit(32)
    assert samples == [1.0, 2.0]
    assert gateway.pressure_counts() == {"admitted": 0, "shed": 33, "total": 33}
    assert not backend.keys
    assert (
        FleetPressureSource(
            lambda: {"active_model_calls": 0, "worker_slots_total": 0, "running_agents": 0}
        )()
        == "low"
    )
    with pytest.raises(DependencyUnavailable):
        FleetPressureSource(lambda: {})()


def test_one_slot_fleet_preserves_only_its_bound_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    assert Path(fleet_store.database_path()) == tmp_path / "fleet.db"
    fleet_store.register_owner("owner", os.getpid())
    fleet_store.create_agent({"id": "inline", "role": "master"}, "owner", os.getpid())
    assert fleet_store.start_agent("inline", "owner", "ready", worker_slots=1)
    assert fleet_store.begin_model_call("inline", "owner", "running", tool_calls=1)
    backend = _SyntheticBackend()
    gateway = build_model_gateway(
        backend="sonder_inference",
        provider_factories={"sonder_inference": lambda: backend},
        pressure_source=FleetPressureSource(),
    )
    ctx = local_owner_context(correlation_id="inline")
    req = ModelRequest("synthetic", "code", options={"agent_id": "inline"})
    with pytest.raises(CapacityExceeded):
        gateway.generate(req, ctx)
    with effect_fence.held(effect_fence.fleet_fence("inline", "another-owner")):
        with pytest.raises(CapacityExceeded):
            gateway.generate(req, ctx)
    with effect_fence.held(effect_fence.fleet_fence("inline", "owner")):
        assert gateway.generate(req, ctx).text == "done"
    with pytest.raises(CapacityExceeded):
        gateway.generate(req, ctx)
    assert backend.keys == ["inline"]


# ---------------------------------------------------------------------------
# 2. W18-N03 DurableContinuationService.recover_after_restart startup gate
# ---------------------------------------------------------------------------


def _repository(path: Path) -> DurableContinuationRepository:
    return cast(DurableContinuationRepository, SQLiteDurableContinuationRepository(path))


def _request(child_id: str) -> SubagentRequest:
    return SubagentRequest("root", "deterministic synthetic task", SubagentBudget(max_steps=8), child_id)


def _root(repo: DurableContinuationRepository) -> None:
    repo.create(
        DurableChildSession(
            SubagentRequest(
                "root",
                "synthetic root",
                SubagentBudget(max_steps=128),
                "root",
                (("provider_root", "true"),),
            ),
            ChildSessionLineage("root"),
        )
    )


def _runner(
    calls: list[str],
) -> Callable[
    [Mapping[str, object], Callable[[Mapping[str, object], str | None], ContinuableCheckpoint], DurableCancellation],
    str,
]:
    def run(
        state: Mapping[str, object],
        save: Callable[[Mapping[str, object], str | None], ContinuableCheckpoint],
        control: DurableCancellation,
    ) -> str:
        calls.append("ran")
        return "synthetic completion"

    return run


def test_completed_store_reopen_admits_only_fresh_work(tmp_path: Path) -> None:
    path = tmp_path / "children.sqlite"
    repo = _repository(path)
    _root(repo)
    calls: list[str] = []
    first = DurableContinuationService(repo)
    first_gate = ContinuationRecoveryGate(first)
    provider = LocalSubagentProvider(
        first, _runner(calls), continuation_admission=first_gate.require_ready,
    )
    context = local_owner_context(correlation_id="synthetic", workspace_roots=(tmp_path,))
    request = replace(
        _request("completed"),
        metadata=(
            ("owner_id", context.principal_id),
            ("context_workspace_roots", str(tmp_path)),
            ("context_cloud_allowed", str(context.cloud_allowed)),
            ("context_remote_ollama_allowed", str(context.remote_ollama_allowed)),
            ("context_session_id", str(context.session_id)),
        ),
    )
    assert provider.spawn(request, context).result(3).status is SubagentStatus.SUCCEEDED
    completed = repo.get("completed")
    assert completed is not None
    assert first.close(1)
    reopened = _repository(path)
    service = DurableContinuationService(reopened)
    gate = ContinuationRecoveryGate(service)
    assert gate.failure is None and gate.recovered == ()
    assert reopened.get("completed") == completed
    fresh = LocalSubagentProvider(
        service, _runner(calls), continuation_admission=gate.require_ready,
    )
    assert fresh.spawn(request, context).result(1).output == "synthetic completion"
    assert calls == ["ran"]
    assert fresh.spawn(_request("fresh"), context).result(3).status is SubagentStatus.SUCCEEDED
    assert calls == ["ran", "ran"]
    assert reopened.get("completed") == completed
    assert service.close(1)


def test_cleanup_fences_admission_and_preserves_cancel_and_inspection(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "children.sqlite")
    _root(repo)
    running = repo.create(
        DurableChildSession(_request("old"), ChildSessionLineage("root"), status=SubagentStatus.RUNNING)
    )
    service = DurableContinuationService(repo)
    gate = ContinuationRecoveryGate(service)
    assert isinstance(gate.failure, ContinuationCleanupRequired)
    assert gate.failure.child_id == "old"
    registry = ContinuationWorkerRegistry(repo, mutation_lock=gate)
    launch = WorkerLaunch(
        "reservation",
        "root",
        "researcher",
        "local-provider",
        "subagent-provider",
        "default",
        (str(tmp_path),),
        ("research",),
        {"max_steps": 8},
        {"max_attempts": 1},
        "unique-key",
        "unique-key",
        "synthetic task",
        "owner",
    )
    with pytest.raises(ContinuationCleanupRequired):
        registry.admit_with_creation(launch)
    assert repo.get("reservation") is None
    calls: list[str] = []
    provider = LocalSubagentProvider(
        service, _runner(calls), continuation_admission=gate.require_ready,
    )
    context = local_owner_context(correlation_id="synthetic", workspace_roots=(tmp_path,))
    with pytest.raises(ContinuationCleanupRequired):
        provider.spawn(_request("fresh"), context)
    with pytest.raises(ContinuationCleanupRequired):
        provider.register_root("another-root", SubagentBudget(max_steps=4))
    assert repo.get("fresh") is None and repo.get("another-root") is None
    assert provider.snapshot("old").status is SubagentStatus.RUNNING
    assert repo.get("old") == running
    assert provider.cancel("old", reason="synthetic cleanup requested")
    cancelled = repo.get("old")
    assert cancelled is not None and cancelled.cancellation_requested
    with pytest.raises(ContinuationCleanupRequired):
        gate.require_ready()
    # Stale cleanup revision cannot release the gate.
    assert (
        repo.update(
            "old",
            status=SubagentStatus.FAILED,
            expected_revision=running.revision,
            recovery_required=True,
        )
        is None
    )
    with pytest.raises(ContinuationCleanupRequired):
        gate.require_ready()
    assert (
        repo.update(
            "old",
            status=SubagentStatus.FAILED,
            expected_revision=cancelled.revision,
            recovery_required=True,
        )
        is not None
    )
    gate.require_ready()
    assert gate.failure is None
    with gate:
        assert service.mutation_lock.locked()
    assert not service.mutation_lock.locked()
    assert registry.admit_with_creation(launch)[1]
    assert provider.spawn(_request("fresh"), context).result(3).status is SubagentStatus.SUCCEEDED
    assert calls == ["ran"]
    assert service.close(1)


def test_unresolved_running_intent_refuses_until_exact_reconciliation(tmp_path: Path) -> None:
    path = tmp_path / "children.sqlite"
    repo = _repository(path)
    _root(repo)
    running = repo.create(
        DurableChildSession(_request("old"), ChildSessionLineage("root"), status=SubagentStatus.RUNNING)
    )
    prepare = cast(Callable[..., PreparedContinuationMutation], prepare_call)
    pending = prepare(
        "request_cancel",
        "old",
        reason="synthetic pending cancellation",
        operation_id="synthetic-operation",
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO continuation_intent(operation_id,child_id,kind,digest,payload) VALUES(?,?,?,?,?)",
            (pending.operation_id, pending.child_id, pending.kind, pending.request_sha256, pending.payload),
        )
    service = DurableContinuationService(_repository(path))
    gate = ContinuationRecoveryGate(service)
    assert isinstance(gate.failure, ContinuationCommitAmbiguous)
    assert gate.failure.prepared == pending
    with pytest.raises(ContinuationCommitAmbiguous):
        gate.require_ready()
    assert repo.get("old") == running
    assert repo.reconcile(pending) is None
    repo.mutate(pending)
    assert repo.reconcile(pending) is not None
    with pytest.raises(ContinuationCleanupRequired):
        gate.require_ready()
    latest = repo.get("old")
    assert latest is not None
    assert (
        repo.update(
            "old",
            status=SubagentStatus.FAILED,
            expected_revision=latest.revision,
            recovery_required=True,
        )
        is not None
    )
    gate.require_ready()
    assert gate.failure is None
    assert service.close(1)


# ---------------------------------------------------------------------------
# 3. /next --observe REPL route -> f48a45ff7 P5.2 + p5_snapshot store
# ---------------------------------------------------------------------------


def test_next_observe_command_persists_to_p5_snapshot_store(tmp_path: Path) -> None:
    scope = derive_scope_id("wave15e-project")
    ctx = TurnContext(last_prompt="Edit parser", last_tool="edit_file", scope_id=scope)
    store = JsonNextPromptStore(tmp_path / "next_prompt.json")
    service = NextPromptService(store=store)

    bad_cmd = parse_next_command("--observe implement")
    assert bad_cmd.action == "usage"

    cmd = parse_next_command("--observe implement src/parser.py")
    assert cmd.action == "observe"
    assert cmd.choice == ("implement", "src/parser.py")

    # Non-persistent service and invalid/unsafe choices must refuse cleanly.
    assert record_choice(cmd, NextPromptService(), ctx) is False
    assert record_choice(parse_next_command("--preview 1"), service, ctx) is False
    assert record_choice(parse_next_command("--observe test ../escape.py"), service, ctx) is False
    assert record_choice(cmd, service, TurnContext(scope_id="")) is False

    # Valid explicit observation persists a P5S3 snapshot readable after reopen.
    assert record_choice(cmd, service, ctx) is True
    raw = store.load_p5_snapshot(scope)
    assert raw is not None and raw.startswith(b"P5S3")
    assert P5TargetPredictor.loads(raw).active_targets == ("src/parser.py",)

    reopened = NextPromptService(store=JsonNextPromptStore(store.path))
    forecast = reopened.forecast_action(ctx)
    assert forecast["target_ranker_backend"] == TARGET_RANKER_BACKEND
    candidates = cast(list[dict[str, object]], forecast["target_slot_candidates"])
    assert candidates and any(row["target"] == "src/parser.py" for row in candidates)


def test_next_observe_reports_false_when_snapshot_save_fails(tmp_path: Path) -> None:
    class _FailingSnapshotStore:
        def load(self) -> object:
            raise AssertionError("not used")

        def save(self, model: object) -> None:
            raise AssertionError("not used")

        def load_p5_snapshot(self, scope: str) -> bytes | None:
            return None

        def save_p5_snapshot(self, scope: str, raw: bytes) -> bool:
            return False

    scope = derive_scope_id("failing-save")
    ctx = TurnContext(last_prompt="Edit parser", scope_id=scope)
    svc = NextPromptService(store=_FailingSnapshotStore())  # type: ignore[arg-type]
    cmd = parse_next_command("--observe implement src/parser.py")
    assert record_choice(cmd, svc, ctx) is False


# ---------------------------------------------------------------------------
# 4. TREE2 / CPLM telemetry projection (live.runtime_tree2_telemetry_projection_gap)
# ---------------------------------------------------------------------------


def test_tree2_telemetry_projection_valid_end_to_end() -> None:
    raw_digest = "SHA256:" + "AB" * 32
    expected_digest = "ab" * 32
    payload = {
        "timings": {
            "eval_ms": 42.5,
            "draft_n": 10,
            "draft_n_accepted": 7,
            "effective_spec_method": "cplm-tree2",
            "proposed_draft_tokens": 10,
            "accepted_draft_tokens": 7,
            "touched_vocab": 4096,
            "lex_receipt_sha256": raw_digest,
        },
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
        },
    }
    telemetry = from_openai_compatible(payload, with_usage=True)
    assert telemetry is not None
    assert telemetry.effective_spec_method == "cplm-tree2"
    assert telemetry.proposed_draft_tokens == 10
    assert telemetry.accepted_draft_tokens == 7
    assert telemetry.touched_vocab == 4096
    assert telemetry.lex_receipt_sha256 == expected_digest
    assert telemetry.draft_tokens == 10
    assert telemetry.draft_accepted_tokens == 7

    extracted = provider_attempts._response_timings(payload, prompt_tokens=120, completion_tokens=30)
    assert extracted["effective_spec_method"] == "cplm-tree2"
    assert extracted["proposed_draft_tokens"] == 10
    assert extracted["accepted_draft_tokens"] == 7
    assert extracted["touched_vocab"] == 4096
    assert extracted["lex_receipt_sha256"] == expected_digest

    sanitized = _sanitize_timings(extracted, prompt_tokens=120)
    assert sanitized["effective_spec_method"] == "cplm-tree2"
    assert sanitized["proposed_draft_tokens"] == 10
    assert sanitized["accepted_draft_tokens"] == 7
    assert sanitized["touched_vocab"] == 4096
    assert sanitized["lex_receipt_sha256"] == expected_digest

    gw_measured = sig_mod._response_timings(payload["timings"], payload["usage"])
    assert gw_measured is not None
    assert gw_measured["effective_spec_method"] == "cplm-tree2"
    assert gw_measured["proposed_draft_tokens"] == 10
    assert gw_measured["accepted_draft_tokens"] == 7
    assert gw_measured["touched_vocab"] == 4096
    assert gw_measured["lex_receipt_sha256"] == expected_digest


def test_tree2_telemetry_rejects_malformed_boolean_and_inverted_fields() -> None:
    bad_cases = [
        {
            "timings": {
                "effective_spec_method": "unknown-method",
                "proposed_draft_tokens": True,
                "accepted_draft_tokens": False,
                "touched_vocab": True,
                "lex_receipt_sha256": "sha256:deadbeef",
            }
        },
        {
            "timings": {
                "effective_spec_method": "x" * 64,
                "proposed_draft_tokens": 5,
                "accepted_draft_tokens": 8,
                "touched_vocab": -1,
                "lex_receipt_sha256": "g" * 64,
            }
        },
        {
            "timings": {
                "effective_spec_method": "cplm-tree2",
                "proposed_draft_tokens": 5,
                "accepted_draft_tokens": 6,
                "touched_vocab": 12.5,
                "lex_receipt_sha256": "a" * 63,
            }
        },
    ]
    for case in bad_cases:
        timings = case["timings"]
        t = from_openai_compatible(case, with_usage=True)
        if t is not None:
            if timings.get("effective_spec_method") != "cplm-tree2":
                assert t.effective_spec_method is None
            assert t.proposed_draft_tokens is None
            assert t.accepted_draft_tokens is None
            assert t.touched_vocab is None
            assert t.lex_receipt_sha256 is None

        sanitized = _sanitize_timings(timings)
        if timings.get("effective_spec_method") != "cplm-tree2":
            assert "effective_spec_method" not in sanitized
        assert "proposed_draft_tokens" not in sanitized
        assert "accepted_draft_tokens" not in sanitized
        assert "touched_vocab" not in sanitized
        assert "lex_receipt_sha256" not in sanitized

        pa = provider_attempts._response_timings(case, prompt_tokens=10, completion_tokens=5)
        assert "proposed_draft_tokens" not in pa
        assert "accepted_draft_tokens" not in pa
        assert "touched_vocab" not in pa
        assert "lex_receipt_sha256" not in pa

        gw = sig_mod._response_timings(timings, {})
        if gw is not None:
            assert "proposed_draft_tokens" not in gw
            assert "accepted_draft_tokens" not in gw
            assert "touched_vocab" not in gw
            assert "lex_receipt_sha256" not in gw


def test_tree2_legacy_draft_counts_map_into_runtime_sanitizer() -> None:
    sanitized = _sanitize_timings({"eval_ms": 10.0, "draft_tokens": 7, "draft_accepted_tokens": 3})
    assert sanitized["eval_ms"] == 10.0
    assert sanitized["proposed_draft_tokens"] == 7
    assert sanitized["accepted_draft_tokens"] == 3


def test_tree2_pairwise_draft_counts_and_null_fallback() -> None:
    # Half-open pairs must be dropped on every surface.
    for half in (
        {"proposed_draft_tokens": 10, "accepted_draft_tokens": None},
        {"proposed_draft_tokens": None, "accepted_draft_tokens": 7},
        {"proposed_draft_tokens": 10},
        {"accepted_draft_tokens": 7},
    ):
        payload = {"timings": {**half, "draft_n": 9, "draft_n_accepted": 4}}
        t = from_openai_compatible(payload, with_usage=True)
        assert t is not None
        assert t.proposed_draft_tokens is None and t.accepted_draft_tokens is None
        pa = provider_attempts._response_timings(payload, prompt_tokens=10, completion_tokens=5)
        assert "proposed_draft_tokens" not in pa and "accepted_draft_tokens" not in pa
        rt = _sanitize_timings(payload["timings"])
        assert "proposed_draft_tokens" not in rt and "accepted_draft_tokens" not in rt
        gw = sig_mod._response_timings(payload["timings"], {})
        assert gw is not None
        assert "proposed_draft_tokens" not in gw and "accepted_draft_tokens" not in gw

    # Both native fields explicitly None -> clean fallback to legacy draft_n/draft_n_accepted.
    null_fallback = {
        "timings": {
            "proposed_draft_tokens": None,
            "accepted_draft_tokens": None,
            "draft_n": 9,
            "draft_n_accepted": 4,
        }
    }
    t2 = from_openai_compatible(null_fallback, with_usage=True)
    assert t2 is not None
    assert (t2.proposed_draft_tokens, t2.accepted_draft_tokens) == (9, 4)
    pa2 = provider_attempts._response_timings(null_fallback, prompt_tokens=10, completion_tokens=5)
    assert (pa2["proposed_draft_tokens"], pa2["accepted_draft_tokens"]) == (9, 4)
    rt2 = _sanitize_timings(null_fallback["timings"])
    assert (rt2["proposed_draft_tokens"], rt2["accepted_draft_tokens"]) == (9, 4)


def test_pressure_gateway_unwraps_across_all_five_call_sites() -> None:
    import types

    from sonder_runtime.adapters import legacy_chat_bridge, tier_generation
    from sonder_runtime.adapters.inference.openai_compat_gateway import OpenAICompatibleGateway
    from sonder_runtime.adapters.provider_dispatch.fallback import PreSendFallbackGateway
    from sonder_runtime.adapters.provider_dispatch.gateway import ProviderDispatchGateway
    from sonder_runtime.bootstrap import delegation_wiring

    class _FakeSi:
        def unified_worker_status(self) -> dict[str, object]:
            return {"ok": True}

        def endpoint_is_loopback(self) -> bool:
            return True

        def settings(self) -> object:
            return types.SimpleNamespace(
                display_base_url="http://127.0.0.1:18080/v1",
                base_url="http://127.0.0.1:18080/v1",
            )

        def health(self) -> object:
            return types.SimpleNamespace(
                document={"features": ["thinking"]},
            )

    class _FakeFallback:
        pass

    si = _FakeSi()
    fb = _FakeFallback()
    fallback_gw = PreSendFallbackGateway(
        cast(object, si),  # type: ignore[arg-type]
        fallback=cast(object, fb),  # type: ignore[arg-type]
        primary_id="sonder_inference",
        fallback_id="ollama",
    )
    dispatch_gw = ProviderDispatchGateway(
        providers={"sonder_inference": cast(object, fallback_gw)},  # type: ignore[dict-item]
        tier_providers={"fast": "sonder_inference"},
        default_generation_provider="sonder_inference",
        embedding_provider="sonder_inference",
    )
    wrapped_dispatch = PressureGateway(cast(object, dispatch_gw), lambda: "low")  # type: ignore[arg-type]
    wrapped_fallback = PressureGateway(cast(object, fallback_gw), lambda: "low")  # type: ignore[arg-type]
    oai = OpenAICompatibleGateway()
    wrapped_oai = PressureGateway(oai, lambda: "low")

    bindings = types.SimpleNamespace(
        bound_providers=frozenset({"sonder_inference", "openai_compatible"}),
        tier_providers={"fast": "sonder_inference"},
        default_generation_provider="sonder_inference",
    )

    for gw in (wrapped_dispatch, wrapped_fallback):
        graph = types.SimpleNamespace(model_gateway=gw, provider_bindings=bindings)
        fake_server = types.SimpleNamespace(_APP_GRAPH=graph)
        assert legacy_chat_bridge._find_sonder_inference_gateway(graph) is si
        assert delegation_wiring._find_sonder_inference_gateway(fake_server) is si
        assert legacy_chat_bridge.endpoint_is_loopback("sonder_inference", graph) is True
        url = legacy_chat_bridge._provider_display_url(gw, "sonder_inference")
        assert url != "(endpoint unavailable)" and "127.0.0.1:18080" in url
        assert tier_generation._thinking_advertised(graph, "sonder_inference") is True

    # Stub _resolved_config on a real OpenAICompatibleGateway to verify PressureGateway unwrapping.
    oai._resolved_config = lambda: types.SimpleNamespace(  # type: ignore[method-assign]
        display_base_url="http://127.0.0.1:18081/v1",
        base_url="http://127.0.0.1:18081/v1",
    )
    oai_url = legacy_chat_bridge._provider_display_url(wrapped_oai, "openai_compatible")
    assert oai_url != "(endpoint unavailable)" and "127.0.0.1:18081" in oai_url


def test_npu_startup_warmup_concurrent_single_call_stale_guard_and_empty_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    npu_service.reset_for_tests()
    try:
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        class _BlockingBroker:
            def ensure_warm(self, targets: list[dict[str, object]]) -> bool:
                tag = str(targets[0]["manifest_hash"])[:8]
                calls.append(tag)
                if tag == "11111111":
                    entered.set()
                    release.wait(timeout=5.0)
                    return True
                raise RuntimeError("")

            def status(self) -> dict[str, object]:
                return {"providers": [], "models": [], "circuit": {"state": "closed"}}

        m1 = {"operation": "routing", "manifest_hash": "1" * 64, "providers": ["cpu-sim"]}
        m2 = {"operation": "routing", "manifest_hash": "2" * 64, "providers": ["cpu-sim"]}
        active = [m1]
        broker = _BlockingBroker()
        monkeypatch.setattr(npu_service, "_policy", lambda: {})
        monkeypatch.setattr(npu_service, "_mode", lambda cap, _pol=None: "shadow" if cap == "routing" else "off")
        monkeypatch.setattr(npu_service, "_active", lambda op: active[0] if op == "routing" else None)
        monkeypatch.setattr(npu_service.npu_broker, "get_broker", lambda: broker)

        results: list[bool] = []
        t1 = threading.Thread(target=lambda: results.append(npu_service.warm_if_enabled(once_per_config=True)))
        t1.start()
        assert entered.wait(timeout=5.0)

        # Second concurrent caller with same config must NOT call ensure_warm again.
        assert npu_service.warm_if_enabled(once_per_config=True) is True
        assert calls == ["11111111"]

        # Switch config to m2 and fail with empty RuntimeError("") before t1 finishes.
        active[0] = m2
        assert npu_service.warm_if_enabled(once_per_config=True) is False
        assert npu_service.status()["warmup"]["state"] == "failed"
        assert npu_service.status()["warmup"]["error_category"] == "warmup_failed"

        # Now let older t1 finish; stale completion must NOT overwrite m2's failed state.
        release.set()
        t1.join(timeout=5.0)
        assert not t1.is_alive()
        assert results == [True]
        assert calls == ["11111111", "22222222"]
        warmup = npu_service.status()["warmup"]
        assert warmup["state"] == "failed"
        assert warmup["error_category"] == "warmup_failed"
    finally:
        npu_service.reset_for_tests()


# ---------------------------------------------------------------------------
# 5. W19-N02 nonblocking NPU provider-startup warmup
# ---------------------------------------------------------------------------


def test_npu_startup_warmup_disabled_ready_once_and_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    npu_service.reset_for_tests()
    try:
        # Case 1: Disabled policy never touches broker.
        monkeypatch.setattr(npu_service, "_policy", lambda: {})
        monkeypatch.setattr(npu_service, "_mode", lambda _cap, _pol=None: "off")
        monkeypatch.setattr(
            npu_service.npu_broker,
            "get_broker",
            lambda: (_ for _ in ()).throw(AssertionError("broker must not be called when disabled")),
        )
        assert npu_service.warm_if_enabled(once_per_config=True) is False

        class _FakeBroker:
            def __init__(self, result: bool = True, exc: Exception | None = None) -> None:
                self._result = result
                self._exc = exc

            def ensure_warm(self, targets: list[dict[str, object]]) -> bool:
                calls.append(targets)
                if self._exc is not None:
                    raise self._exc
                return self._result

            def status(self) -> dict[str, object]:
                return {"providers": [], "models": [], "circuit": {"state": "closed"}}

        calls: list[list[dict[str, object]]] = []
        monkeypatch.setattr(npu_service.npu_broker, "get_broker", lambda: _FakeBroker(True))
        assert npu_service.status()["warmup"] == {
            "attempted": True,
            "state": "disabled",
            "error_category": "",
            "targets": 0,
        }

        # Case 2: Enabled with active manifest calls ensure_warm once per config.
        manifest = {"operation": "routing", "manifest_hash": "a" * 64, "providers": ["cpu-sim"]}
        monkeypatch.setattr(npu_service, "_mode", lambda cap, _pol=None: "shadow" if cap == "routing" else "off")
        monkeypatch.setattr(npu_service, "_active", lambda op: manifest if op == "routing" else None)
        monkeypatch.setattr(npu_service.npu_broker, "get_broker", lambda: _FakeBroker(True))

        assert npu_service.warm_if_enabled(once_per_config=True) is True
        assert npu_service.warm_if_enabled(once_per_config=True) is True
        assert len(calls) == 1
        assert npu_service.status()["warmup"] == {
            "attempted": True,
            "state": "ready",
            "error_category": "",
            "targets": 1,
        }

        # Case 3: Failure with changed config records bounded error category.
        manifest_v2 = {"operation": "routing", "manifest_hash": "b" * 64, "providers": ["cpu-sim"]}
        monkeypatch.setattr(npu_service, "_active", lambda op: manifest_v2 if op == "routing" else None)
        monkeypatch.setattr(
            npu_service.npu_broker,
            "get_broker",
            lambda: _FakeBroker(exc=RuntimeError("secret detail /private/path")),
        )
        assert npu_service.warm_if_enabled(once_per_config=True) is False
        warmup = npu_service.status()["warmup"]
        assert warmup["attempted"] is True
        assert warmup["state"] == "failed"
        assert warmup["targets"] == 1
        assert warmup["error_category"]
        assert "private/path" not in warmup["error_category"]
    finally:
        npu_service.reset_for_tests()
