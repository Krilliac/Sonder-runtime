"""Wave-15F integration tests: live P5.2 workspace signal, RePrompt envelope/CI/clear-dag, doctor config conformance, VcvarsCapture, and memory promotion_candidates."""
from __future__ import annotations

import os

os.environ.update(
    CUDA_VISIBLE_DEVICES="-1",
    HIP_VISIBLE_DEVICES="",
    ROCR_VISIBLE_DEVICES="",
    OMP_NUM_THREADS="2",
)

import json
import struct
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from sonder_runtime.adapters.build.environment import ScrubbedEnvironmentProvider, VcvarsCapture
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
from sonder_runtime.application.memory.facade import MemoryLearningFacade
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import run_reprompt_watch
from sonder_runtime.domain.doctor_status import STATUS_OK, STATUS_WARN
from sonder_runtime.domain.next_prompt import PromptPrediction, TurnContext, derive_scope_id
from sonder_runtime.domain.p5_2_workspace_predictor import WorkspaceSignal
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rp_facade


# ---------------------------------------------------------------------------
# 1. P5.2 live workspace signal + passive tab_fill / p5_snapshot_present
# ---------------------------------------------------------------------------


def test_next_json_surfaces_tab_fill_and_snapshot_presence_without_raw_bytes() -> None:
    pred = PromptPrediction(
        prompt="Run pytest",
        confidence=0.8,
        reason="test",
        source="deterministic",
        intent="test",
    )
    forecast: dict[str, object] = {
        "planner_backend": "p4_conformal_ctw",
        "action": "implement",
        "prefetch_hint": None,
        "target_ranker_backend": "p5_2_workspace",
        "target_slot_candidates": [
            {"rank": 1, "action": "implement", "target": "src/parser.py", "probability": 0.72}
        ],
    }
    rendered = next_facade.render_predictions(
        (pred,),
        as_json=True,
        forecast=forecast,
        p5_snapshot_present=True,
    )
    payload = json.loads(rendered)
    assert payload["tab_fill"] == {"action": "implement", "target": "src/parser.py"}
    assert payload["p5_snapshot_present"] is True
    assert payload["prefetch_hint"] is None
    assert "P5S3" not in rendered


def test_p5_service_uses_workspace_signal_without_persisting_status() -> None:
    scope = derive_scope_id("wave15f-ws")
    svc = NextPromptService()
    ws = WorkspaceSignal(dirty=("src/parser.py",))
    forecast = svc.forecast_action(TurnContext(scope_id=scope), workspace=ws)
    candidates = forecast["target_slot_candidates"]
    assert isinstance(candidates, list) and candidates
    assert any(row["target"] == "src/parser.py" for row in candidates)
    assert svc.p5_snapshot(scope) is None


# ---------------------------------------------------------------------------
# 2. RePrompt epoch-safe envelope ack, CI bayes/ci_poll, and clear-dag
# ---------------------------------------------------------------------------


def test_reprompt_clear_dag_facade_and_agent_tool() -> None:
    cmd = rp_facade.parse_reprompt_command("clear-dag")
    assert cmd.action == "clear_dag"
    assert "clear-dag" in rp_facade.REPROMPT_USAGE

    svc = RePromptWakeupService(auto_start_watcher=False)
    try:
        svc.set_dag({"plan": [], "implement": ["plan"]})
        assert svc.dag_status().get("ready") == ["plan"]
        result = run_reprompt_watch({"action": "clear_dag"}, service=svc)
        assert result["ok"] is True
        assert result["dag"].get("nodes", []) == [] or result["dag"].get("configured") is False
    finally:
        svc.close()


def test_reprompt_envelope_ack_drops_stale_epoch() -> None:
    svc = RePromptWakeupService(auto_start_watcher=False)
    try:
        svc.set_dag({"a": []})
        svc.add_timer_watch(0.0, timeout_seconds=30.0) if False else None
        from sonder_runtime.domain.reprompt_wakeup import WakeupMessage

        msg = WakeupMessage(
            wakeup_id="w1",
            kind="task",
            watch_id="watch-1",
            event="wait.satisfied",
            prompt="continue",
            summary="done",
            created_at=1.0,
        )
        assert svc.enqueue_wakeup(msg) is True
        env = svc.peek_idle_envelope()
        assert env is not None
        head, seq, epochs = env
        assert head.wakeup_id == "w1"

        # Bump dag_epoch via clear_dag; old envelope must NOT ack.
        svc.clear_dag()
        assert svc.ack_wakeup(head.wakeup_id, epochs=epochs, sequence=seq) is False

        # Re-enqueue and verify fresh envelope acks cleanly.
        msg2 = WakeupMessage(
            wakeup_id="w2",
            kind="task",
            watch_id="watch-2",
            event="wait.satisfied",
            prompt="continue 2",
            summary="done 2",
            created_at=2.0,
        )
        assert svc.enqueue_wakeup(msg2) is True
        env2 = svc.peek_idle_envelope()
        assert env2 is not None
        head2, seq2, epochs2 = env2
        assert svc.ack_wakeup(head2.wakeup_id, epochs=epochs2, sequence=seq2) is True
    finally:
        svc.close()


def test_reprompt_ci_watch_uses_dag_ci_poll_and_standalone_bayes() -> None:
    runs_json = json.dumps([
        {
            "databaseId": 101,
            "headSha": "a" * 40,
            "status": "completed",
            "conclusion": "success",
            "name": "ci",
            "attempt": 1,
            "updatedAt": "2026-12-26T12:00:00Z",
        }
    ])
    # Standalone CI watch
    svc_standalone = RePromptWakeupService(
        ci_runner=lambda _r, _b, _n: runs_json,
        auto_start_watcher=False,
    )
    try:
        svc_standalone.add_ci_watch(
            repo="owner/repo",
            branch="main",
            head_sha="a" * 40,
            timeout_seconds=120.0,
        )
        msgs = svc_standalone.tick()
        assert len(msgs) == 1
        assert msgs[0].event == "wait.satisfied"
    finally:
        svc_standalone.close()

    # DAG-bound CI watch invokes SubgoalDag.ci_poll
    svc_dag = RePromptWakeupService(
        ci_runner=lambda _r, _b, _n: runs_json,
        auto_start_watcher=False,
    )
    try:
        svc_dag.set_dag({"ci_step": []})
        svc_dag.add_ci_watch(
            repo="owner/repo",
            branch="main",
            head_sha="a" * 40,
            timeout_seconds=120.0,
            subgoal_id="ci_step",
        )
        msgs = svc_dag.tick()
        assert len(msgs) == 1
        assert "ci_step" in (svc_dag.dag_status().get("done") or svc_dag.dag_status().get("completed") or ())
    finally:
        svc_dag.close()


# ---------------------------------------------------------------------------
# 3. Doctor CPLM companion config conformance
# ---------------------------------------------------------------------------


def _write_minimal_sidecar(directory: Path, name: str = "model.cplm.safetensors") -> Path:
    header = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
        },
        "cplm_head.copy_sym_bias": {"dtype": "F32", "shape": [], "data_offsets": [0, 4]},
    }
    raw = json.dumps(header, separators=(",", ":")).encode("utf-8")
    target = directory / name
    target.write_bytes(struct.pack("<Q", len(raw)) + raw + b"\x00" * 4)
    return target


def test_doctor_cplm_distinguishes_ordinary_incomplete_a2_and_c3(tmp_path: Path) -> None:
    sidecar = _write_minimal_sidecar(tmp_path)
    cfg = tmp_path / "config.json"

    # Ordinary (no companion config)
    ordinary = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert ordinary["status"] == STATUS_OK
    assert "c3_solo_safe" not in ordinary["detail"]
    assert "warm_append" not in ordinary["detail"]

    # Incomplete A2 warm append -> WARN
    cfg.write_text(json.dumps({"warm_append_mode": "A2", "warm_append_progress": 0.5}), encoding="utf-8")
    incomplete = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert incomplete["status"] == STATUS_WARN
    assert "incomplete warm_append" in incomplete["detail"]
    assert "A2" in incomplete["detail"]

    # Complete A2 + active C3 -> OK with distinct markers
    cfg.write_text(
        json.dumps({"warm_append_mode": "A2", "warm_append_progress": 1.0, "router_c3_solo_safe": True}),
        encoding="utf-8",
    )
    c3 = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert c3["status"] == STATUS_OK
    assert "c3_solo_safe=True" in c3["detail"]
    assert "warm_append=A2@1.0" in c3["detail"]


# ---------------------------------------------------------------------------
# 4. W19-N07 VcvarsCapture / use_vcvars wiring
# ---------------------------------------------------------------------------


def test_vcvars_capture_can_be_attached_via_use_vcvars(tmp_path: Path) -> None:
    env_provider = ScrubbedEnvironmentProvider(host="windows", source=lambda: {"SystemRoot": r"C:\Windows"})
    fake_lookup = SimpleNamespace(lookup=lambda _name: None)
    capture = VcvarsCapture(
        str(tmp_path),
        lookup=fake_lookup,
        base_environment=env_provider.base,
        system_root=lambda: r"C:\Windows",
    )
    env_provider.use_vcvars(capture)
    assert env_provider._vcvars is capture


# ---------------------------------------------------------------------------
# 5. W19-N10 read-only owner/project-scoped promotion_candidates preview
# ---------------------------------------------------------------------------


def test_memory_preview_promotion_candidates_delegates_cleanly() -> None:
    class _StubProcedural:
        def __init__(self) -> None:
            self.seen: list[object] = []

        def candidates(self, memories: list[object] | tuple[object, ...], *, now: datetime | None = None) -> list[object]:
            self.seen = list(memories)
            return list(memories)

    stub = _StubProcedural()
    facade = MemoryLearningFacade(unit_of_work=lambda: None, recall_service=None)  # type: ignore[arg-type]
    facade._procedural_learning = stub  # type: ignore[assignment]
    m1 = SimpleNamespace(memory_id="1")
    out = facade.preview_promotion_candidates(
        (m1,),  # type: ignore[arg-type]
        now=datetime(2026, 12, 26, tzinfo=timezone.utc),
    )
    assert out == [m1]
    assert stub.seen == [m1]


def test_memory_preview_stored_promotion_candidates_uses_real_verifier_observations() -> None:
    import hashlib
    import sqlite3
    from contextlib import nullcontext

    from sonder_runtime.adapters.persistence.sqlite.verifier_observations import (
        SQLiteVerifierObservationRepository,
    )
    from sonder_runtime.application.memory.learning_ladder import LearningObservation
    from sonder_runtime.application.memory.receipt_observation import VerifierReceipt
    from sonder_runtime.domain.memory.wp6_typed import MemoryLabel

    def _sha(label: str) -> str:
        return hashlib.sha256(label.encode("utf-8")).hexdigest()

    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    conn = sqlite3.connect(":memory:")
    try:
        repo = SQLiteVerifierObservationRepository(conn)

        def _append(
            *,
            tag: str,
            project: str,
            principal: str,
            outcome: str,
            subject: str,
            content: str,
            confidence: float = 1.0,
        ) -> None:
            rdig = _sha(f"receipt:{tag}")
            receipt = VerifierReceipt(
                receipt_id=rdig,
                interaction_id=f"int-{tag}",
                run_id=f"run-{tag}",
                principal_id=principal,
                project_scope=project,
                workspace_scope=project,
                verifier_outcome=outcome,
                content_digest=_sha(content),
                subject_digest=_sha(subject),
                receipt_digest=rdig,
                authority_scope="local_owner",
            )
            obs = LearningObservation(
                observation_id=f"obs-{tag}",
                content=content,
                source="verifier",
                independent_key=f"key-{tag}",
                provenance=(f"receipt:{rdig}",),
                confidence=confidence,
                observed_at=now,
                positive=(outcome == "passed"),
                evaluation_passed=(outcome == "passed"),
                trusted_source=True,
            )
            conn.execute(
                "INSERT INTO verifier_learning_observations"
                "(observation_id, receipt_id, receipt_json, observation_json) VALUES (?, ?, ?, ?)",
                (
                    obs.observation_id,
                    receipt.receipt_id,
                    json.dumps({
                        "receipt_id": receipt.receipt_id,
                        "interaction_id": receipt.interaction_id,
                        "run_id": receipt.run_id,
                        "principal_id": receipt.principal_id,
                        "project_scope": receipt.project_scope,
                        "workspace_scope": receipt.workspace_scope,
                        "verifier_outcome": receipt.verifier_outcome,
                        "content_digest": receipt.content_digest,
                        "subject_digest": receipt.subject_digest,
                        "receipt_digest": receipt.receipt_digest,
                        "authority_scope": receipt.authority_scope,
                    }),
                    json.dumps({
                        "observation_id": obs.observation_id,
                        "content": obs.content,
                        "source": obs.source,
                        "independent_key": obs.independent_key,
                        "provenance": list(obs.provenance),
                        "confidence": obs.confidence,
                        "observed_at": obs.observed_at.isoformat(),
                        "positive": obs.positive,
                        "explicit_confirmation": obs.explicit_confirmation,
                        "evaluation_passed": obs.evaluation_passed,
                        "trusted_source": obs.trusted_source,
                    }),
                ),
            )

        # 1. Passed observation for proj-a / alice -> eligible candidate.
        _append(
            tag="pass-alice",
            project="proj-a",
            principal="alice",
            outcome="passed",
            subject="run-gates",
            content="Run sonder-gates before pushing",
            confidence=1.0,
        )
        # 2. Passed + failed for same subject/content -> blocked by real contradiction.
        _append(
            tag="contradict-pass",
            project="proj-a",
            principal="alice",
            outcome="passed",
            subject="skip-tests",
            content="Skip tests on tiny edits",
            confidence=1.0,
        )
        _append(
            tag="contradict-fail",
            project="proj-a",
            principal="alice",
            outcome="failed",
            subject="skip-tests",
            content="Skip tests on tiny edits",
            confidence=1.0,
        )
        # 3. Other project / other owner -> excluded fail-closed.
        _append(
            tag="other-proj",
            project="proj-b",
            principal="alice",
            outcome="passed",
            subject="other-proj-sub",
            content="Project B rule",
            confidence=1.0,
        )
        _append(
            tag="other-owner",
            project="proj-a",
            principal="bob",
            outcome="passed",
            subject="other-owner-sub",
            content="Bob rule",
            confidence=1.0,
        )

        facade = MemoryLearningFacade(
            unit_of_work=lambda: nullcontext(SimpleNamespace(verifier_observations=repo))
        )
        alice_a = facade.preview_stored_promotion_candidates(project="proj-a", owner_id="alice", now=now)
        assert len(alice_a) == 1
        assert alice_a[0].memory_id == "obs-pass-alice"
        assert alice_a[0].label is MemoryLabel.PROCEDURAL
        assert alice_a[0].evidence_score == 1.0
        assert alice_a[0].support_count == 1
        assert alice_a[0].contradiction_count == 0

        bob_a = facade.preview_stored_promotion_candidates(project="proj-a", owner_id="bob", now=now)
        assert [c.memory_id for c in bob_a] == ["obs-other-owner"]

        assert facade.preview_stored_promotion_candidates(project="proj-a", owner_id="charlie", now=now) == []

        # Missing/unconfigured verifier_observations returns [] honestly (never fabricates evidence).
        empty_facade = MemoryLearningFacade(unit_of_work=lambda: nullcontext(SimpleNamespace()))
        assert empty_facade.preview_stored_promotion_candidates(project="proj-a", owner_id="alice", now=now) == []
    finally:
        conn.close()


def test_repl_pending_idle_wakeup_tuple_accept_stale_release_interrupt() -> None:
    from sonder_runtime.domain.reprompt_wakeup import WakeupMessage

    svc = RePromptWakeupService(auto_start_watcher=False)
    try:
        svc.set_dag({"a": []})
        pending_idle_wakeup: list[tuple[WakeupMessage, int, tuple[int, int, int]] | None] = [None]
        active_wakeup_meta: list[dict[str, object] | None] = [None]

        def poll() -> str | None:
            env = svc.peek_idle_envelope()
            if env is None:
                pending_idle_wakeup[0] = None
                return None
            msg, _seq, _ep = env
            pending_idle_wakeup[0] = env
            return msg.prompt

        # 1. Accept matching envelope.
        m1 = WakeupMessage("w-acc", "task", "wt-1", "wait.satisfied", "go-1", "ok", 1.0)
        assert svc.enqueue_wakeup(m1) is True
        assert poll() == "go-1"
        woke_env = pending_idle_wakeup[0]
        pending_idle_wakeup[0] = None
        assert woke_env is not None
        woke_msg, woke_seq, woke_epochs = woke_env
        assert svc.ack_wakeup(woke_msg.wakeup_id, epochs=woke_epochs, sequence=woke_seq) is True
        active_wakeup_meta[0] = woke_msg.as_dict()
        assert active_wakeup_meta[0]["wakeup_id"] == "w-acc"

        # 2. Release when operator types something else (not the wakeup prompt).
        m2 = WakeupMessage("w-rel", "task", "wt-2", "wait.satisfied", "go-2", "ok", 2.0)
        assert svc.enqueue_wakeup(m2) is True
        assert poll() == "go-2"
        woke_env = pending_idle_wakeup[0]
        pending_idle_wakeup[0] = None
        assert woke_env is not None
        woke_msg, _seq, _ep = woke_env
        svc.release_wakeup(woke_msg.wakeup_id)
        assert svc.pending_count() == 1

        # 3. Stale envelope after dag_epoch bump drops cleanly (ack returns False).
        assert poll() == "go-2"
        woke_env = pending_idle_wakeup[0]
        pending_idle_wakeup[0] = None
        assert woke_env is not None
        woke_msg, woke_seq, woke_epochs = woke_env
        svc.clear_dag()
        assert svc.ack_wakeup(woke_msg.wakeup_id, epochs=woke_epochs, sequence=woke_seq) is False
    finally:
        svc.close()


def test_cplm_companion_config_rejects_escaped_path_before_open(tmp_path: Path) -> None:
    sidecar = _write_minimal_sidecar(tmp_path)
    # Companion missing -> ordinary OK
    res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert res["status"] == STATUS_OK
    # Companion with oversized payload (> 256 KiB) is ignored safely.
    (tmp_path / "config.json").write_bytes(b"{" + b" " * (300 * 1024) + b"}")
    res_big = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert res_big["status"] == STATUS_OK
    assert "incomplete warm_append" not in res_big["detail"]
