"""Wave-13B tests: Bayesian CI triage, SubgoalDag, mailbox commit atomicity,
4 wired Lane-01 orphan seams, and Wave-13A polishes.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonder_runtime import __main__ as cli
from sonder_runtime.adapters.observability.health_formatting import (
    format_context_health,
)
from sonder_runtime.application.agents import lane_context_tools as lct
from sonder_runtime.application.compaction.session_service import SessionCompactionError
from sonder_runtime.application.lifecycle_hooks import RePromptWakeupService
from sonder_runtime.application.orchestration import capacity as capacity_mod
from sonder_runtime.application.ports.session_repository import SessionEvent
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import run_reprompt_watch
from sonder_runtime.domain.ctw_next_prompt import sanitize_ctw_prompt
from sonder_runtime.domain.reprompt_bayes_dag import (
    FIX,
    RETRY,
    History,
    SubgoalDag,
    _count_log_ratio,
    evaluate_ci_runs_bayes,
)
from sonder_runtime.domain.reprompt_wakeup import ProgressSnapshot, WaitWatchSpec
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rw_facade

# ---------------------------------------------------------------------------
# 1. Bayesian CI Flake-vs-Regression Triage
# ---------------------------------------------------------------------------


def _oracle_rising_log_ratio(n: int, k: int) -> float:
    def log_mass(a: float, b: float) -> float:
        def log_beta_ratio(p: float, q: float) -> float:
            total = 0.0
            for i in range(k):
                total += math.log(p + i)
            for j in range(n - k):
                total += math.log(q + j)
            for t in range(n):
                total -= math.log(p + q + t)
            return total

        log_zero = 0.0
        for t in range(n):
            log_zero += math.log(b + t) - math.log(a + b + t)
        return log_beta_ratio(a, b) - math.log(1.0 - math.exp(log_zero))

    return log_mass(1.0, 2.0) - log_mass(0.35, 6.0)


def test_bayesian_ci_rising_factorial_parity_and_decisions() -> None:
    # Rising-factorial math parity < 1e-12.
    for n, k in ((1, 1), (6, 1), (8, 3), (12, 1), (12, 4), (16, 8)):
        assert abs(_count_log_ratio(n, k) - _oracle_rising_log_ratio(n, k)) < 1e-12

    # 1-of-12 infra timeout -> advise_targeted_rerun with job ID 300.
    flake_rows = [
        {
            "databaseId": 100,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "failure",
            "attempt": 1,
            "jobs": [
                {"databaseId": 300, "name": "linux-build", "conclusion": "timed_out", "reason": "runner_timeout"},
                *[
                    {"databaseId": 301 + i, "name": f"leg-{i}", "conclusion": "success"}
                    for i in range(11)
                ],
            ],
        }
    ]
    t_flake = evaluate_ci_runs_bayes(json.dumps(flake_rows))
    assert t_flake.action == RETRY
    assert t_flake.posterior is not None
    assert t_flake.posterior.deterministic_regression < 0.01
    assert "300" in t_flake.advice()

    # Repeat failed attempt disables retry automatically.
    t_repeat = evaluate_ci_runs_bayes(json.dumps(flake_rows), retry_used=True)
    assert t_repeat.action != RETRY

    # 4 correlated failures overlapping touched diff -> wake_for_code_fix.
    reg_rows = [
        {
            "databaseId": 200,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "failure",
            "attempt": 1,
            "jobs": [
                *[
                    {
                        "databaseId": 400 + i,
                        "name": f"unit-{i}",
                        "subsystem": "core",
                        "signature": "assert_fail",
                        "conclusion": "failure",
                    }
                    for i in range(4)
                ],
                *[
                    {"databaseId": 410 + i, "name": f"ok-{i}", "conclusion": "success"}
                    for i in range(4)
                ],
            ],
        }
    ]
    hist = History()
    t_reg = evaluate_ci_runs_bayes(
        json.dumps(reg_rows),
        touched_subsystems=frozenset({"core"}),
        history=hist,
    )
    assert t_reg.action == FIX
    assert t_reg.posterior is not None
    assert t_reg.posterior.deterministic_regression > 0.95

    # History dump/load roundtrip stays bounded and preserves priors.
    hist.observe("linux-build", False)
    hist.resolve(t_reg, True)
    restored = History.load(hist.dump())
    assert restored.prior("linux-build") == hist.prior("linux-build")


# ---------------------------------------------------------------------------
# 2. SubgoalDag + atomic mailbox commit + service/MCP/facade integration
# ---------------------------------------------------------------------------


def test_subgoal_dag_cycles_gating_digest_and_mailbox_full_atomicity(tmp_path: Path) -> None:
    # Cycle rejection via Kahn O(V+E).
    with pytest.raises(ValueError, match="cycle"):
        SubgoalDag({"a": ["b"], "b": ["a"]})

    # Facade parses /reprompt dag and /reprompt set-dag.
    assert rw_facade.parse_reprompt_command("dag").action == "dag"
    parsed_set = rw_facade.parse_reprompt_command('set-dag {"ci": [], "review": ["ci"]}')
    assert parsed_set.action == "set_dag"
    assert parsed_set.dependencies == {"ci": [], "review": ["ci"]}

    ci_states = iter([
        json.dumps([
            {
                "databaseId": 10,
                "headSha": "abcdef1234567",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "failure",
                "jobs": [
                    {"databaseId": 300, "name": "test", "conclusion": "timed_out", "reason": "runner_timeout"},
                    *[{"databaseId": 301 + i, "name": f"ok-{i}", "conclusion": "success"} for i in range(11)],
                ],
            }
        ]),
        json.dumps([
            {
                "databaseId": 11,
                "headSha": "abcdef1234567",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
            }
        ]),
    ])

    svc = RePromptWakeupService(
        workspace_root=tmp_path,
        ci_runner=lambda _repo, _branch, _lim: next(ci_states),
    )
    try:
        # Install DAG via MCP action.
        res_dag = run_reprompt_watch(
            {"action": "set_dag", "dependencies": {"ci_gate": [], "review": ["ci_gate"]}},
            service=svc,
        )
        assert res_dag["ok"] is True
        assert res_dag["dag"]["ready"] == ["ci_gate"]

        # Snapshot digest before completion.
        svc.arm("Ship Wave 13B", now=100.0)
        d0 = svc.on_turn_end(ProgressSnapshot(active_goal="Ship"), outcome="ok", now=101.0)
        assert d0.should_reprompt is True

        # Failed CI run enriches triage AND keeps DAG gate CLOSED.
        w_fail = svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            head_sha="abcdef1",
            subgoal_id="ci_gate",
            now=200.0,
        )
        em_fail = svc.tick(now=201.0)
        assert len(em_fail) == 1
        assert em_fail[0].watch_id == w_fail.watch_id
        assert em_fail[0].triage is not None
        assert em_fail[0].triage["recommended_action"] == RETRY
        dag_after_fail = svc.dag_status()
        assert dag_after_fail["done"] == []
        assert "review" in dag_after_fail["blocked"]

        # Release failed binding and re-watch on a fresh DAG for green unlock test.
        svc.set_dag({"ci_gate": [], "review": ["ci_gate"]})
        w_ok = svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            head_sha="abcdef1",
            subgoal_id="ci_gate",
            now=300.0,
        )
        em_ok = svc.tick(now=301.0)
        assert len(em_ok) == 1
        assert em_ok[0].watch_id == w_ok.watch_id
        dag_after_ok = svc.dag_status()
        assert dag_after_ok["done"] == ["ci_gate"]
        assert dag_after_ok["ready"] == ["review"]

        # Genuine DAG progress changes progress_digest!
        d1 = svc.on_turn_end(ProgressSnapshot(active_goal="Ship"), outcome="ok", now=302.0)
        assert d1.progress_digest != d0.progress_digest

        # Mailbox-full refusal retains watch active instead of dropping wakeup.
        while svc.pending_count() > 0:
            m = svc.peek_idle_wakeup()
            assert m is not None
            svc.ack_wakeup(m.wakeup_id)
        for i in range(64):
            assert svc.enqueue_wakeup(
                em_ok[0].__class__(
                    wakeup_id=f"fill-{i}",
                    kind="timer",
                    watch_id=f"t-{i}",
                    event="wait.satisfied",
                    prompt="fill",
                    summary="fill",
                    created_at=400.0,
                )
            )
        w_timer = svc.add_timer_watch(1.0, now=400.0)
        assert svc.tick(now=405.0) == ()
        # Watch MUST still be registered while mailbox is full!
        assert any(w["watch_id"] == w_timer.watch_id for w in svc.list_watches())
        # Free one slot -> next tick delivers and retires watch cleanly.
        head = svc.peek_idle_wakeup()
        assert head is not None
        assert svc.ack_wakeup(head.wakeup_id) is True
        em_retry = svc.tick(now=406.0)
        assert len(em_retry) == 1
        assert em_retry[0].watch_id == w_timer.watch_id
        assert not any(w["watch_id"] == w_timer.watch_id for w in svc.list_watches())
    finally:
        svc.close()

    # Checkpoint restore preserves bindings and done closure.
    dag = SubgoalDag({"a": [], "b": ["a"]})
    dag.bind("a", WaitWatchSpec("w-a", "ci", "check", 10.0, timeout_seconds=60.0))
    cp = dag.checkpoint()
    assert len(cp.encode("ascii")) < 20_000
    restored = SubgoalDag.restore(cp)
    assert restored.ready == ()
    assert restored.done == ()


# ---------------------------------------------------------------------------
# 3. Orphan Seam #3: Subscriber-free fleet pressure sampling
# ---------------------------------------------------------------------------


def test_orphan_seam3_subscriber_free_fleet_pressure_sampling(monkeypatch: pytest.MonkeyPatch) -> None:
    import runtime.master_orchestrator as mo

    mo.reset_for_tests()
    try:
        ticks = iter([100.0, 100.5, 102.0])
        monkeypatch.setattr(mo, "_PRESSURE_CLOCK", lambda: next(ticks))
        monkeypatch.setattr(
            mo.fleet_store,
            "snapshot",
            lambda **_kw: {
                "active_agents": 3,
                "active_model_calls": 3,
                "worker_slots_total": 4,
                "agents": [],
            },
        )
        # First snapshot with ZERO subscribers samples 3/4 = 0.75.
        snap1 = mo.snapshot()
        assert snap1["pressure"]["ewma"] == 0.75
        assert snap1["pressure"]["band"] == "high"
        assert snap1["pressure"]["sampled_at"] == 100.0

        # Second call within 1.0s interval reuses cached sample (no double-sampling).
        snap2 = mo.snapshot()
        assert snap2["pressure"]["ewma"] == 0.75
        assert snap2["pressure"]["sampled_at"] == 100.0

        # Formatting renders pressure line cleanly.
        rendered = capacity_mod.format_snapshot(snap1)
        assert "pressure: high (ewma=0.750)" in rendered

        # Store error labels pressure as "unknown".
        def _boom(**_kw: object) -> dict[str, object]:
            raise RuntimeError("db offline")

        monkeypatch.setattr(mo.fleet_store, "snapshot", _boom)
        snap_err = mo.snapshot()
        assert snap_err["pressure"]["band"] == "unknown"
        assert snap_err["pressure"]["ewma"] is None
    finally:
        mo.reset_for_tests()


# ---------------------------------------------------------------------------
# 4. Orphan Seam #4: context_recall critical_compaction_event_id
# ---------------------------------------------------------------------------


def _mk_event(session_id: str, seq: int, etype: str, payload: dict[str, object]) -> SessionEvent:
    return SessionEvent(
        session_id=session_id,
        sequence=seq,
        event_id=f"ev-{session_id}-{seq}",
        event_type=etype,
        occurred_at_utc="2026-12-26T00:00:00Z",
        payload=payload,
        previous_hash=None,
        event_hash=f"hash-{seq:04d}",
    )


def test_orphan_seam4_context_recall_critical_compaction_event_id() -> None:
    sid = "lane-1"
    ev_decision = _mk_event(sid, 1, "agent.decision", {"text": "use CTW depth 5", "decision": "CTW depth 5"})
    ev_chatter = _mk_event(sid, 2, "agent.note", {"text": "routine chatter"})
    ev_summary = _mk_event(
        sid,
        3,
        "compaction.completed",
        {"source_range": {"start_sequence": 1, "end_sequence": 2}},
    )
    ev_inflight = _mk_event(sid, 4, "model.requested", {"turn": 2})
    events = (ev_decision, ev_chatter, ev_summary, ev_inflight)

    class _FakeCompaction:
        max_events = 100

        def recall_critical(self, session_id: str, compaction_event_id: str) -> tuple[SessionEvent, ...]:
            if session_id != sid or compaction_event_id != ev_summary.event_id:
                raise SessionCompactionError("forged or foreign summary")
            return (ev_decision,)

    comp = _FakeCompaction()
    res = lct.recall(
        comp,  # type: ignore[arg-type]
        sid,
        events,
        {"critical_compaction_event_id": ev_summary.event_id},
    )
    assert res["mode"] == "critical"
    assert res["matched"] == 1
    assert [item["event_id"] for item in res["events"]] == [ev_decision.event_id]

    # Foreign / unknown summary ID refused.
    with pytest.raises(lct.ContextToolError):
        lct.recall(comp, sid, events, {"critical_compaction_event_id": "foreign-sum-999"})  # type: ignore[arg-type]

    # Mixed mode (query + critical_compaction_event_id) refused.
    with pytest.raises(lct.ContextToolError):
        lct.recall(
            comp,  # type: ignore[arg-type]
            sid,
            events,
            {"query": "hello", "critical_compaction_event_id": ev_summary.event_id},
        )


# ---------------------------------------------------------------------------
# 5. Orphan Seam #6: prefix_cache telemetry in context_health_data
# ---------------------------------------------------------------------------


def test_orphan_seam6_context_health_prefix_cache_telemetry() -> None:
    rendered = format_context_health({
        "status": "ok",
        "session": "s1",
        "prefix_cache": {
            "hits": 4,
            "misses": 2,
            "writes": 2,
            "last_reason": "hit",
            "reasons": {"hit": 4, "cold_start": 1, "prefix_changed": 1},
        },
    })
    assert "prefix_cache: 4 hit(s), 2 miss(es), 2 write(s) (last=hit)" in rendered

    # Missing prefix_cache omits the line cleanly.
    rendered_plain = format_context_health({"status": "ok", "session": "s1"})
    assert "prefix_cache" not in rendered_plain


def test_orphan_seam6_server_reads_built_default_app_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    from runtime import server
    from sonder_runtime.bootstrap import app as app_mod

    fake_tel = SimpleNamespace(
        hits=3,
        misses=1,
        writes=1,
        last_reason="hit",
        reasons={"hit": 3, "cold_start": 1, "canary_marker_reason": 99},
    )
    fake_app = SimpleNamespace(context_planning=SimpleNamespace(prefix_cache_telemetry=fake_tel))
    monkeypatch.setattr(app_mod, "built_default_app", lambda: fake_app)
    health = server.context_health_data(session="", project="")
    assert health["prefix_cache"] == {
        "hits": 3,
        "misses": 1,
        "writes": 1,
        "last_reason": "hit",
        "reasons": {"hit": 3, "cold_start": 1},
    }
    assert "canary_marker_reason" not in json.dumps(health["prefix_cache"])

    # None built app omits prefix_cache cleanly without instantiating a planner.
    monkeypatch.setattr(app_mod, "built_default_app", lambda: None)
    health_none = server.context_health_data(session="", project="")
    assert "prefix_cache" not in health_none


# ---------------------------------------------------------------------------
# 6. Orphan Seam #8: `sonder retrieval-eval` CLI
# ---------------------------------------------------------------------------


def test_orphan_seam8_retrieval_eval_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dataset = {
        "cases": {
            "q1": {
                "query_id": "q1",
                "relevant_ids": ["m1", "m2"],
                "contradictory_ids": ["m3"],
                "stale_ids": ["m4"],
                "retrieved": [
                    {"memory_id": "m1", "context_tokens": 50},
                    {"memory_id": "m3", "is_contradictory": True, "context_tokens": 50},
                ],
                "latency_ms": 12.5,
            }
        }
    }
    path = tmp_path / "retrieval.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")

    rc = cli.main(["retrieval-eval", str(path), "--k", "2", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cases"] == 1
    assert out["evaluated_results"] == 2
    assert out["relevant_precision"] == 0.5
    assert out["relevant_recall"] == 0.5
    assert out["contradiction_rate"] == 0.5
    assert out["latency_p95_ms"] == 12.5

    # Invalid k rejected with exit 2.
    assert cli.main(["retrieval-eval", str(path), "--k", "0"]) == 2
    capsys.readouterr()

    # Duplicate query_id rejected cleanly.
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(
        json.dumps({"cases": [{"query_id": "q1"}, {"query_id": "q1"}]}),
        encoding="utf-8",
    )
    assert cli.main(["retrieval-eval", str(dup_path)]) == 2
    capsys.readouterr()

    # Non-finite latency rejected cleanly.
    bad_lat = tmp_path / "bad_lat.json"
    bad_lat.write_text('{"cases": [{"query_id": "q1", "latency_ms": NaN}]}', encoding="utf-8")
    assert cli.main(["retrieval-eval", str(bad_lat)]) == 2


# ---------------------------------------------------------------------------
# 7. Wave-13A Polish: Compound sub-token key detection
# ---------------------------------------------------------------------------


def test_wave13a_polish_compound_key_subtokens() -> None:
    import time

    canary_compound_sk = "foo-sk-" + "a1b2c3d4e5f6g7h8i9j0"
    canary_compound_aws = "key_ASIA" + "1234567890ABCDEF"
    assert sanitize_ctw_prompt(f"Check {canary_compound_sk}") == ""
    assert sanitize_ctw_prompt(f"Check {canary_compound_aws}") == ""
    assert sanitize_ctw_prompt("Check task-1 status") == "Check task-1 status"
    assert sanitize_ctw_prompt("Inspect disk-usage output") == "Inspect disk-usage output"

    t0 = time.perf_counter()
    assert sanitize_ctw_prompt("sk-" * 400 + "$") == ""
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"expected linear scan, got {elapsed_ms:.2f}ms"


def test_wave13b_r2_dag_lifecycle_supersession_file_timer_and_nested_json(
    tmp_path: Path,
) -> None:
    from sonder_runtime.domain.reprompt_bayes_dag import parse_matrix
    from sonder_runtime.domain.reprompt_wakeup import WakeupMessage

    # 1. Deeply nested and oversized set-dag JSON handled cleanly without raising.
    assert rw_facade.parse_reprompt_command(
        "set-dag " + ("[" * 2000) + ("]" * 2000),
    ).action == "usage"
    assert rw_facade.parse_reprompt_command("set-dag " + (" " * 64_100)).action == "usage"

    # 2. Cancelled run with failed joined job surfaces failure instead of masking.
    cancel_json = json.dumps([
        {
            "databaseId": 50,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
        }
    ])
    jobs_map = {
        50: [{"databaseId": 501, "name": "build", "status": "completed", "conclusion": "failure"}]
    }
    m_cancel = parse_matrix(cancel_json, jobs_by_run=jobs_map)
    assert m_cancel.status == "failed"
    assert m_cancel.failures == ("build",)

    # 3. SubgoalDag.restore rejects len(advice) > 240 and duration > 86_400.
    dag_check = SubgoalDag({"a": []})
    dag_check.bind("a", WaitWatchSpec("w-1", "ci", "go", 10.0, timeout_seconds=60.0))
    raw_cp = json.loads(dag_check.checkpoint())
    bad_adv = json.loads(json.dumps(raw_cp))
    bad_adv["bindings"][0][6] = "x" * 241
    with pytest.raises(ValueError, match="binding state"):
        SubgoalDag.restore(json.dumps(bad_adv))
    bad_dur = json.loads(json.dumps(raw_cp))
    bad_dur["bindings"][0][4] = 10.0 + 90_000.0
    with pytest.raises(ValueError, match="binding state"):
        SubgoalDag.restore(json.dumps(bad_dur))

    # 4. Non-monotonic created_at < armed_at still unlocks cleanly inside on_wakeup.
    dag_clk = SubgoalDag({"a": [], "b": ["a"]})
    dag_clk.bind("a", WaitWatchSpec("w-clk", "task", "go", 100.0, timeout_seconds=60.0))
    upd = dag_clk.on_wakeup(
        WakeupMessage("sat:w-clk", "task", "w-clk", "wait.satisfied", "go", "ok", 50.0),
        successful=True,
    )
    assert upd.changed is True
    assert dag_clk.done == ("a",)
    assert dag_clk.ready == ("b",)

    # 5. Re-watch after failed CI, cancel_watch (single & all), expiration,
    #    superseded failed->passing CI run, and file/timer subgoal_id bindings.
    payload_fail = json.dumps([
        {
            "databaseId": 10,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "failure",
            "jobs": [
                {"databaseId": 300, "name": "test", "conclusion": "timed_out", "reason": "runner_timeout"},
                *[{"databaseId": 301 + i, "name": f"ok-{i}", "conclusion": "success"} for i in range(5)],
            ],
        }
    ])
    payload_superseded = json.dumps([
        {
            "databaseId": 10,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "failure",
        },
        {
            "databaseId": 11,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "success",
        },
    ])
    ci_seq = iter([payload_fail, payload_superseded])
    svc = RePromptWakeupService(
        workspace_root=tmp_path,
        ci_runner=lambda _repo, _branch, _lim: next(ci_seq),
    )
    try:
        svc.set_dag({"ci": [], "doc": ["ci"], "wait": ["doc"]})

        # Cancel single watch releases DAG binding.
        w_c1 = svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            head_sha="abcdef1",
            subgoal_id="ci",
            now=100.0,
        )
        assert svc.cancel_watch(w_c1.watch_id) == 1
        assert "ci" in svc.dag_status()["ready"]

        # Watch expiration releases DAG binding (RT-02 rejects timer delay >= timeout).
        with pytest.raises(ValueError):
            svc.add_timer_watch(50.0, timeout_seconds=5.0, subgoal_id="ci", now=110.0)
        svc.add_file_watch(
            "never-created.txt",
            min_bytes=4,
            settle_polls=1,
            timeout_seconds=5.0,
            subgoal_id="ci",
            now=110.0,
        )
        expired = svc.tick(now=120.0)
        assert len(expired) == 1 and expired[0].event == "wait.expired"
        assert "ci" in svc.dag_status()["ready"]

        # Failed CI persists node_advice and releases binding so retry watch works without set_dag.
        svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            head_sha="abcdef1",
            subgoal_id="ci",
            now=130.0,
        )
        em_fail = svc.tick(now=131.0)
        assert len(em_fail) == 1
        st_fail = svc.dag_status()
        assert st_fail["done"] == []
        assert "ci" in st_fail["ready"]
        assert st_fail["node_advice"]["ci"]  # type: ignore[index]

        # Superseded failed(10)->passing(11) CI run unlocks ci -> doc and clears node_advice.
        svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            head_sha="abcdef1",
            subgoal_id="ci",
            now=140.0,
        )
        em_sup = svc.tick(now=141.0)
        assert len(em_sup) == 1
        st_sup = svc.dag_status()
        assert st_sup["done"] == ["ci"]
        assert st_sup["ready"] == ["doc"]
        assert "ci" not in st_sup["node_advice"]  # type: ignore[operator]

        # File watch with subgoal_id unlocks doc -> wait.
        out_file = tmp_path / "done.txt"
        out_file.write_text("ready", encoding="utf-8")
        svc.add_file_watch("done.txt", settle_polls=1, subgoal_id="doc", now=150.0)
        em_file = svc.tick(now=151.0)
        assert len(em_file) == 1
        assert svc.dag_status()["done"] == ["ci", "doc"]
        assert svc.dag_status()["ready"] == ["wait"]

        # Timer watch with subgoal_id unlocks wait; cancel_watch("all") releases active bindings.
        svc.add_timer_watch(5.0, subgoal_id="wait", now=160.0)
        assert svc.cancel_watch("all") == 1
        assert "wait" in svc.dag_status()["ready"]
        svc.add_timer_watch(2.0, subgoal_id="wait", now=165.0)
        em_timer = svc.tick(now=170.0)
        assert len(em_timer) == 1
        assert svc.dag_status()["done"] == ["ci", "doc", "wait"]
    finally:
        svc.close()


def test_retrieval_eval_rejects_symlinks_without_echoing_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_file = tmp_path / "real.json"
    real_file.write_text('{"cases": []}', encoding="utf-8")
    link_file = tmp_path / "link.json"
    try:
        link_file.symlink_to(real_file)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit unprivileged symlink creation")
    rc = cli.main(["retrieval-eval", str(link_file)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "symlink" in err.lower() or "reparse" in err.lower()
    assert str(real_file) not in err

    # Missing file error must not echo raw resolved filesystem path.
    missing = tmp_path / "canary_missing_dir_xyz" / "nope.json"
    rc_miss = cli.main(["retrieval-eval", str(missing)])
    assert rc_miss == 2
    err_miss = capsys.readouterr().err
    assert "canary_missing_dir_xyz" not in err_miss
