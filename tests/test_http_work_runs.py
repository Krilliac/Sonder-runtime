"""Routed HTTP work: wall-clock budget, cancel surface, and persisted answer."""
from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import server
from sonder_runtime.adapters.execution import effect_fence
from sonder_runtime.adapters.persistence import http_work_runs, session_repository
from sonder_runtime.adapters.process_liveness import (
    PROCESS_DEAD,
    PROCESS_UNKNOWN,
    current_process_owner,
)
from sonder_runtime.adapters.web import lifecycle as sonder_lifecycle
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.interfaces.http import serve, work_runs
from sonder_runtime.platform.runtime_threads import Thread as owned_runtime_thread


LOCAL = {"mode": "local-open", "authorized": True}
ALICE = {"mode": "account", "authorized": True, "account": {"username": "alice", "role": "developer"}}
BOB = {"mode": "account", "authorized": True, "account": {"username": "bob", "role": "developer"}}


@pytest.fixture
def work_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_HTTP_WORK_RUNS_DB", str(tmp_path / "runs.db"))
    http_work_runs.reset_for_tests()
    repository = session_repository.SQLiteSessionRepository(tmp_path / "sessions.sqlite")
    monkeypatch.setattr(
        bootstrap_app, "default_app",
        lambda: SimpleNamespace(session_repository=lambda: repository),
    )
    sonder_lifecycle.reset_for_tests()
    runner = work_runs.WorkRunner(store=http_work_runs, effects=effect_fence, wait_seconds=1, budget_seconds=60, max_running=1, thread_factory=owned_runtime_thread)
    monkeypatch.setattr(serve, "_WORK_RUNNER", runner)
    yield runner
    # A held-answer keeper must not outlive the test's database.
    runner._stop_keeper()
    sonder_lifecycle.reset_for_tests()
    http_work_runs.reset_for_tests()


def _work(context=LOCAL, session="s-1"):
    return serve._handle_work_intent(
        "Build the Flutter app.", project="demo", authorized=True, context=context,
        session_id=session, session_ref=session, correlation_id="c-1", with_receipt=True,
    )


def _wait_finished(run_id, context=LOCAL):
    principal = serve._state_principal(context)
    for _ in range(200):
        record = serve._WORK_RUNNER.get(run_id, principal)
        if record and record["status"] != "running":
            return record
        threading.Event().wait(0.05)
    raise AssertionError("work run did not finish")


def test_slow_lane_answers_with_run_id_and_persists_the_answer(work_env, monkeypatch):
    release = threading.Event()

    def slow_lane(prompt, **_kwargs):
        release.wait(10)
        return "lane finished after the client stopped waiting"

    monkeypatch.setattr(server, "route_work_request", slow_lane)
    pending = _work()
    assert pending.status == "running"
    assert pending.work_run_id.startswith("wr-")
    assert pending.work_run_id in pending.text
    assert pending.public_receipt()["work_run_id"] == pending.work_run_id
    release.set()
    record = _wait_finished(pending.work_run_id)
    assert record["status"] == "returned"
    assert record["output"] == "lane finished after the client stopped waiting"


def test_fast_lane_returns_ack_immediately_then_persists_answer(work_env, monkeypatch):
    monkeypatch.setattr(server, "route_work_request", lambda prompt, **_k: "done")
    result = _work()
    assert result.status == "running"
    assert result.acknowledgement in result.text
    assert result.work_run_id in result.text
    record = _wait_finished(result.work_run_id)
    assert (record["status"], record["output"]) == ("returned", "done")


def test_cancel_stops_effects_and_is_recorded(work_env, monkeypatch):
    started, cancelled, observed = threading.Event(), threading.Event(), {}

    def lane(prompt, **_kwargs):
        fence = effect_fence.current()
        observed["before"] = effect_fence.reason_lost(fence)
        started.set()
        cancelled.wait(10)
        # The permission gate asks this same fence before any effect.
        observed["after"] = effect_fence.reason_lost(fence)
        return "stopped"

    monkeypatch.setattr(server, "route_work_request", lane)
    pending = _work()
    assert started.wait(5)
    principal = serve._state_principal(LOCAL)
    assert serve._WORK_RUNNER.cancel(pending.work_run_id, principal)["cancel_requested"] is True
    cancelled.set()
    record = _wait_finished(pending.work_run_id)
    assert observed["before"] == ""
    assert "cancelled" in observed["after"]
    assert record["status"] == "cancelled"
    assert record["output"] == "stopped"


def test_wall_budget_expiry_fences_effects(work_env, monkeypatch):
    now = [1000.0]
    runner = work_runs.WorkRunner(store=http_work_runs, effects=effect_fence, wait_seconds=1, budget_seconds=60, max_running=1, thread_factory=owned_runtime_thread,
                                  clock=lambda: now[0])
    monkeypatch.setattr(serve, "_WORK_RUNNER", runner)
    observed = {}

    def lane(prompt, **_kwargs):
        now[0] += 61
        observed["lost"] = effect_fence.reason_lost(effect_fence.current())
        return "late"

    monkeypatch.setattr(server, "route_work_request", lane)
    result = _work()
    _wait_finished(result.work_run_id)
    assert "wall-clock budget" in observed["lost"]
    assert _wait_finished(result.work_run_id)["status"] == "budget_exceeded"


def test_capacity_is_bounded(work_env, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(server, "route_work_request",
                        lambda prompt, **_k: release.wait(10) and "ok")
    first = _work(session="s-a")
    assert first.status == "running"
    with pytest.raises(sonder_lifecycle.AdmissionRejected) as refused:
        _work(session="s-b")
    assert refused.value.status == 429
    assert refused.value.code == "WORK_CAPACITY_EXHAUSTED"
    release.set()
    _wait_finished(first.work_run_id)


def test_thread_start_failure_frees_the_slot_and_terminalizes_the_run(work_env):
    class _Unstartable:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    runner = work_runs.WorkRunner(store=http_work_runs, effects=effect_fence, wait_seconds=1,
                                  budget_seconds=60, max_running=1, thread_factory=_Unstartable)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        runner.run("local", lambda: "never runs", classify=lambda result: ("returned", str(result)))
    assert runner.running_count() == 0
    [record] = http_work_runs.recent(owner_scope=work_runs.owner_scope("local"))
    assert record["status"] == "failed"
    # The slot is free again: a startable run is admitted.
    ok = work_runs.WorkRunner(store=http_work_runs, effects=effect_fence, wait_seconds=1,
                              budget_seconds=60, max_running=1, thread_factory=owned_runtime_thread)
    runner._thread_factory = ok._thread_factory
    outcome = runner.run("local", lambda: "done", classify=lambda result: ("returned", str(result)))
    assert outcome.finished and outcome.result == "done"


def test_runs_are_owner_scoped(work_env, monkeypatch):
    monkeypatch.setattr(server, "route_work_request", lambda prompt, **_k: "alice's answer")
    result = _work(context=ALICE)
    assert result.status == "running"
    _wait_finished(result.work_run_id, ALICE)
    bob = serve._state_principal(BOB)
    assert serve._WORK_RUNNER.get(result.work_run_id, bob) is None
    assert serve._WORK_RUNNER.cancel(result.work_run_id, bob) is None
    assert serve._WORK_RUNNER.recent(bob) == []
    assert [r["id"] for r in serve._WORK_RUNNER.recent(serve._state_principal(ALICE))] == [
        result.work_run_id]


def _db_row(run_id):
    """The durable row as stored (``None`` when absent); the connection is closed."""
    conn = sqlite3.connect(http_work_runs.database_path())
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT status, output, heartbeat_ts FROM http_work_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    finally:
        conn.close()


def _set_heartbeat(run_id, value):
    conn = sqlite3.connect(http_work_runs.database_path())
    try:
        conn.execute("UPDATE http_work_runs SET heartbeat_ts = ? WHERE run_id = ?", (value, run_id))
        conn.commit()
    finally:
        conn.close()


def _unknown_probe(_pid, _identity):
    return PROCESS_UNKNOWN, None


def _dead_probe(_pid, _identity):
    return PROCESS_DEAD, None


def _store_down(monkeypatch):
    """Make ``http_work_runs.finish`` raise until the returned flag is cleared."""
    real_finish = http_work_runs.finish
    down = [True]
    calls = []

    def failing_finish(run_id, status, output="", **kwargs):
        calls.append(run_id)
        if down[0]:
            raise sqlite3.OperationalError("disk I/O error")
        return real_finish(run_id, status, output, **kwargs)

    monkeypatch.setattr(work_runs, "FINISH_RETRY_DELAYS", (0.0,), raising=False)
    monkeypatch.setattr(http_work_runs, "finish", failing_finish)
    return down, calls


def test_restart_reconciles_orphaned_running_rows(work_env):
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait(timeout=30)
    dead_owner = {
        **current_process_owner(),
        "owner_pid": finished.pid,
        "owner_identity": "",
    }
    # Recorded on another host: liveness cannot be proven, so the heartbeat decides.
    unprovable_owner = {**current_process_owner(), "owner_host": "another-host.invalid"}
    dead_id = "wr-" + "0" * 32
    stale_id = "wr-" + "1" * 32
    live_peer_id = "wr-" + "2" * 32

    http_work_runs.start(
        dead_id, owner_scope="wo-x", process_id="proc-dead", deadline_ts=0, owner=dead_owner,
    )
    http_work_runs.start(
        stale_id, owner_scope="wo-x", process_id="proc-stale", deadline_ts=0,
        now=time.time() - 300.0, owner=unprovable_owner,
    )
    http_work_runs.start(
        live_peer_id, owner_scope="wo-x", process_id="proc-live-peer",
        deadline_ts=time.time() + 600.0,
    )

    assert work_env.reconcile() == 2
    assert http_work_runs.get(dead_id, owner_scope="wo-x")["status"] == "interrupted"
    assert http_work_runs.get(stale_id, owner_scope="wo-x")["status"] == "interrupted"
    assert http_work_runs.get(live_peer_id, owner_scope="wo-x")["status"] == "running"


def test_reconcile_never_interrupts_a_provably_live_owner_however_stale(work_env):
    live_id = "wr-" + "4" * 32
    http_work_runs.start(
        live_id, owner_scope="wo-x", process_id="proc-live-peer", deadline_ts=0,
        now=time.time() - 3600.0,
    )
    _set_heartbeat(live_id, 1.0)
    assert http_work_runs.reconcile("proc-other", now=time.time() + 3600.0) == 0
    assert _db_row(live_id)["status"] == "running"


def test_legacy_owner_rows_wait_out_their_recorded_deadline(work_env):
    """Rows of an older peer (no owner stamp, never heartbeated) during a rolling upgrade."""
    now = time.time()
    in_budget = "wr-" + "5" * 32
    past_budget = "wr-" + "6" * 32
    http_work_runs.start(
        in_budget, owner_scope="wo-x", process_id="proc-old-peer", deadline_ts=now + 600.0,
        now=now - 300.0, owner={},
    )
    http_work_runs.start(
        past_budget, owner_scope="wo-x", process_id="proc-old-peer", deadline_ts=now - 200.0,
        now=now - 2000.0, owner={},
    )
    for run_id in (in_budget, past_budget):
        _set_heartbeat(run_id, 0.0)

    # 300 s without a heartbeat would be stale, but the older peer may still be
    # inside its budget: only the row whose deadline has passed is interrupted.
    assert http_work_runs.reconcile("proc-new", now=now) == 1
    assert _db_row(past_budget)["status"] == "interrupted"
    assert _db_row(in_budget)["status"] == "running"
    stale = http_work_runs.stale_seconds()
    assert http_work_runs.reconcile("proc-new", now=now + 600.0 + stale - 1.0) == 0
    assert http_work_runs.reconcile("proc-new", now=now + 600.0 + stale + 1.0) == 1
    assert _db_row(in_budget)["status"] == "interrupted"


def test_finish_reports_whether_it_moved_the_row_out_of_running(work_env):
    run_id = "wr-" + "7" * 32
    http_work_runs.start(run_id, owner_scope="wo-x", process_id="proc-a", deadline_ts=0)
    assert http_work_runs.finish(run_id, "returned", "first") is True
    assert http_work_runs.finish(run_id, "failed", "second") is False
    assert http_work_runs.finish("wr-" + "8" * 32, "returned", "nobody") is False
    assert _db_row(run_id)["output"] == "first"


def test_peer_reconcile_keeps_a_live_owners_unrecorded_answer(work_env, monkeypatch):
    """A held answer survives a peer's reconcile and lands once the store recovers.

    1. The owner's finish write fails, so the answer is held in memory.
    2. A peer reconciles well past the stale threshold while the owner is alive.
    3. The store recovers and the held answer is flushed.
    """
    # No keeper tick and no run heartbeat during the test: the owner's
    # liveness alone must protect the row.
    monkeypatch.setattr(work_runs, "HEARTBEAT_INTERVAL_SECONDS", 3600.0, raising=False)
    down, _calls = _store_down(monkeypatch)
    principal = serve._state_principal(LOCAL)

    outcome = work_env.run(principal, lambda: "the answer", classify=lambda r: ("returned", str(r)))
    assert outcome.finished and outcome.result == "the answer"
    assert _db_row(outcome.run_id)["status"] == "running"

    interrupted = http_work_runs.reconcile(
        "proc-peer-b", now=time.time() + 120.0 + http_work_runs.stale_seconds(),
    )

    down[0] = False
    record = work_env.get(outcome.run_id, principal)
    assert (record["status"], record["output"]) == ("returned", "the answer")
    stored = _db_row(outcome.run_id)
    assert (stored["status"], stored["output"]) == ("returned", "the answer")
    assert interrupted == 0


def test_answer_is_served_from_memory_when_a_peer_already_terminalized_the_row(
    work_env, monkeypatch, caplog,
):
    monkeypatch.setattr(work_runs, "HEARTBEAT_INTERVAL_SECONDS", 3600.0, raising=False)
    down, calls = _store_down(monkeypatch)
    principal = serve._state_principal(LOCAL)

    outcome = work_env.run(principal, lambda: "kept answer", classify=lambda r: ("returned", str(r)))
    assert outcome.finished
    # The peer judges the owner dead (e.g. it cannot see this process).
    assert http_work_runs.reconcile("proc-peer-b", process_probe=_dead_probe) == 1

    down[0] = False
    with caplog.at_level(logging.ERROR, logger=work_runs.__name__):
        record = work_env.get(outcome.run_id, principal)
    assert (record["status"], record["output"]) == ("returned", "kept answer")
    assert any("already terminal" in r.getMessage() for r in caplog.records
               if r.levelno == logging.ERROR)
    assert _db_row(outcome.run_id)["status"] == "interrupted"

    # Still served on every later read, without rewriting the durable row.
    writes = len(calls)
    again = work_env.get(outcome.run_id, principal)
    assert (again["status"], again["output"]) == ("returned", "kept answer")
    listed = work_env.recent(principal)
    assert [(r["id"], r["status"]) for r in listed] == [(outcome.run_id, "returned")]
    assert len(calls) == writes


def test_keeper_heartbeats_a_held_answer_row_and_flushes_it_when_the_store_recovers(
    work_env, monkeypatch,
):
    monkeypatch.setattr(work_runs, "HEARTBEAT_INTERVAL_SECONDS", 0.05, raising=False)
    down, _calls = _store_down(monkeypatch)
    principal = serve._state_principal(LOCAL)

    outcome = work_env.run(principal, lambda: "kept alive", classify=lambda r: ("returned", str(r)))
    assert outcome.finished
    _set_heartbeat(outcome.run_id, 1.0)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and float(_db_row(outcome.run_id)["heartbeat_ts"]) <= 1.0:
        threading.Event().wait(0.02)
    stored = _db_row(outcome.run_id)
    assert stored["status"] == "running"
    assert float(stored["heartbeat_ts"]) > 1.0
    # A peer that cannot prove the owner alive sees a fresh heartbeat.
    assert http_work_runs.reconcile("proc-peer-b", process_probe=_unknown_probe) == 0

    # No caller reads the run: the keeper itself lands the write.
    down[0] = False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _db_row(outcome.run_id)["status"] == "running":
        threading.Event().wait(0.02)
    stored = _db_row(outcome.run_id)
    assert (stored["status"], stored["output"]) == ("returned", "kept alive")


def test_live_work_runner_refreshes_owner_heartbeat_against_peer_reconcile(work_env, monkeypatch):
    monkeypatch.setattr(work_runs, "HEARTBEAT_INTERVAL_SECONDS", 0.04, raising=False)
    started, release = threading.Event(), threading.Event()
    peer = work_runs.WorkRunner(
        store=http_work_runs, effects=effect_fence, wait_seconds=1,
        budget_seconds=60, max_running=1, thread_factory=owned_runtime_thread,
        process_id="proc-live-peer",
    )

    def slow_call():
        started.set()
        release.wait(5)
        return "peer survived"

    principal = serve._state_principal(LOCAL)
    outcome = peer.run(principal, slow_call, classify=lambda r: ("returned", str(r)), wait_seconds=0)
    try:
        assert started.wait(5)
        scope = work_runs.owner_scope(principal)
        created_ts = http_work_runs.get(outcome.run_id, owner_scope=scope)["created_at"]
        refreshed_hb = created_ts
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            row = _db_row(outcome.run_id)
            if row is not None and float(row["heartbeat_ts"]) >= created_ts + 0.08:
                refreshed_hb = float(row["heartbeat_ts"])
                break
            threading.Event().wait(0.02)
        assert refreshed_hb >= created_ts + 0.08
        # The peer shares this process, so a real probe would prove it alive;
        # an unprovable owner makes the heartbeat the deciding signal.  At
        # check_now = refreshed_hb + 0.02 with stale_after = 0.05, an
        # unrefreshed created_ts would have been stale.
        assert http_work_runs.reconcile(
            "proc-other", now=refreshed_hb + 0.02, stale_after=0.05,
            process_probe=_unknown_probe,
        ) == 0
        assert http_work_runs.get(outcome.run_id, owner_scope=scope)["status"] == "running"
    finally:
        release.set()
    record = _wait_finished(outcome.run_id)
    assert record["status"] == "returned"
    assert record["output"] == "peer survived"


def test_finish_persistence_retries_transient_store_failure(work_env, monkeypatch):
    real_finish = http_work_runs.finish
    calls = []

    def flaky_finish(run_id, status, output="", **kwargs):
        calls.append((run_id, status))
        if len(calls) == 1:
            raise RuntimeError("transient sqlite busy")
        return real_finish(run_id, status, output, **kwargs)

    monkeypatch.setattr(http_work_runs, "finish", flaky_finish)
    monkeypatch.setattr(server, "route_work_request", lambda prompt, **_k: "recovered on retry")
    result = _work()
    record = _wait_finished(result.work_run_id)
    assert len(calls) >= 2
    assert record["status"] == "returned"
    assert record["output"] == "recovered on retry"


def test_exhausted_finish_retries_keep_terminal_fallback_and_flush_when_store_recovers(
    work_env, monkeypatch,
):
    real_finish = http_work_runs.finish
    fail_writes = [True]

    def failing_finish(run_id, status, output="", **kwargs):
        if fail_writes[0]:
            raise RuntimeError("persistent disk failure")
        return real_finish(run_id, status, output, **kwargs)

    monkeypatch.setattr(work_runs, "FINISH_RETRY_DELAYS", (0.01, 0.01), raising=False)
    monkeypatch.setattr(http_work_runs, "finish", failing_finish)
    monkeypatch.setattr(server, "route_work_request", lambda prompt, **_k: "fallback answer")

    pending = _work(context=ALICE)
    alice_principal = serve._state_principal(ALICE)
    bob_principal = serve._state_principal(BOB)

    # Detached caller still gets the terminal answer from in-memory fallback,
    # while capacity slots drain and other principals cannot read it.
    record = _wait_finished(pending.work_run_id, ALICE)
    assert record["status"] == "returned"
    assert record["output"] == "fallback answer"
    assert serve._WORK_RUNNER.get(pending.work_run_id, bob_principal) is None
    assert serve._WORK_RUNNER.running_count() == 0

    # Once the store recovers, reading/reconciling flushes the durable row out of 'running'.
    fail_writes[0] = False
    flushed = serve._WORK_RUNNER.get(pending.work_run_id, alice_principal)
    assert flushed["status"] == "returned"
    assert _db_row(pending.work_run_id)["status"] == "returned"


def test_work_run_http_routes(work_env, monkeypatch):
    monkeypatch.setattr(server, "route_work_request", lambda prompt, **_k: "answer")
    result = _work()
    _wait_finished(result.work_run_id)
    sent = []
    handler = SimpleNamespace(
        _send_auth_error=lambda: sent.append(("auth", 401)),
        _send_json_payload=lambda payload, status=200, headers=None: sent.append((payload, status)),
        _request_auth_context=lambda: LOCAL,
    )
    assert serve.Handler._handle_work_run_request(handler, "GET", "/v1/work-runs/" + result.work_run_id)
    assert sent[-1][1] == 200 and sent[-1][0]["output"] == "answer"
    assert serve.Handler._handle_work_run_request(handler, "GET", "/v1/work-runs")
    assert sent[-1][0]["runs"][0]["id"] == result.work_run_id
    assert serve.Handler._handle_work_run_request(handler, "GET", "/v1/work-runs/wr-" + "f" * 32)
    assert sent[-1][1] == 404
    assert serve.Handler._handle_work_run_request(handler, "GET", "/v1/work-runs/../etc")
    assert sent[-1][1] == 400
    assert serve.Handler._handle_work_run_request(
        handler, "POST", "/v1/work-runs/%s/cancel" % result.work_run_id, context=LOCAL)
    assert sent[-1][1] == 200 and sent[-1][0]["status"] == "returned"
    assert not serve.Handler._handle_work_run_request(handler, "GET", "/v1/fanout")


def test_drain_fences_a_detached_run_and_counts_it_as_in_flight(work_env, monkeypatch):
    """A run that outlived its request must not keep changing things through a
    shutdown drain, and the drain must see it as an in-flight mutation."""
    runner = work_runs.WorkRunner(
        store=http_work_runs, effects=effect_fence, wait_seconds=1, budget_seconds=60,
        max_running=1, stop_reason=serve._work_run_stop_reason,
        lifetime=serve._work_run_lifetime,
        thread_factory=owned_runtime_thread,
    )
    monkeypatch.setattr(serve, "_WORK_RUNNER", runner)
    started, drained, observed = threading.Event(), threading.Event(), {}

    def lane(prompt, **_kwargs):
        fence = effect_fence.current()
        observed["before"] = effect_fence.reason_lost(fence)
        started.set()
        drained.wait(10)
        observed["after"] = effect_fence.reason_lost(fence)
        return "stopped by drain"

    monkeypatch.setattr(server, "route_work_request", lane)
    pending = _work()
    assert pending.status == "running"
    assert started.wait(5)
    coordinator = sonder_lifecycle.get().coordinator
    # The request has returned; only the detached run is still counted.
    assert coordinator.active_mutations == 1
    with coordinator._lock:
        coordinator._draining.set()
    drained.set()
    record = _wait_finished(pending.work_run_id)
    assert observed["before"] == ""
    assert "draining" in observed["after"]
    assert record["status"] == "interrupted"
    assert coordinator.active_mutations == 0


def test_periodic_reconcile_settles_pre_upgrade_legacy_row_after_deadline(work_env, monkeypatch):
    """A pre-upgrade legacy row skipped at startup must settle via periodic reconcile once past deadline."""
    monkeypatch.setattr(work_runs, "RECONCILE_INTERVAL_SECONDS", 0.04, raising=False)
    monkeypatch.setattr(http_work_runs, "stale_seconds", lambda: 0.2)

    scope = work_runs.owner_scope(serve._state_principal(LOCAL))
    now = time.time()
    legacy_id = "wr-" + "e" * 32
    http_work_runs.start(
        legacy_id, owner_scope=scope, process_id="proc-legacy",
        deadline_ts=now + 1.5, now=now,
    )
    # Make the row look like a pre-upgrade legacy row: no owner stamp, no heartbeat.
    conn = sqlite3.connect(http_work_runs.database_path())
    try:
        conn.execute(
            "UPDATE http_work_runs SET owner_json = '{}', heartbeat_ts = 0 WHERE run_id = ?",
            (legacy_id,),
        )
        conn.commit()
    finally:
        conn.close()

    # Startup reconcile runs immediately: legacy row is still within deadline + stale window.
    work_env.start_periodic_reconcile()
    try:
        assert _db_row(legacy_id)["status"] == "running"
        # Wait without making any runner.run()/get() call: periodic reconcile must settle it.
        deadline = time.monotonic() + 3.0
        settled = False
        while time.monotonic() < deadline:
            if _db_row(legacy_id)["status"] == "interrupted":
                settled = True
                break
            threading.Event().wait(0.02)
        assert settled, "periodic reconcile did not settle pre-upgrade legacy row after deadline"
    finally:
        work_env.stop_periodic_reconcile()


def test_work_runner_reconciles_again_when_interval_elapses(work_env, monkeypatch):
    """reconcile_if_due re-runs store.reconcile once RECONCILE_INTERVAL_SECONDS elapses."""
    now_mono = [100.0]
    reconcile_calls: list[str] = []
    real_reconcile = http_work_runs.reconcile

    def counting_reconcile(process_id, **kwargs):
        reconcile_calls.append(process_id)
        return real_reconcile(process_id, **kwargs)

    monkeypatch.setattr(http_work_runs, "reconcile", counting_reconcile)
    monkeypatch.setattr(work_runs, "RECONCILE_INTERVAL_SECONDS", 10.0, raising=False)
    runner = work_runs.WorkRunner(
        store=http_work_runs, effects=effect_fence, wait_seconds=1,
        budget_seconds=60, max_running=1, clock=lambda: now_mono[0],
        thread_factory=owned_runtime_thread, process_id="proc-periodic-check",
    )
    principal = serve._state_principal(LOCAL)
    runner.reconcile()
    assert len(reconcile_calls) == 1

    # Before interval elapses: nothing re-runs reconcile.
    now_mono[0] = 105.0
    runner.reconcile_if_due()
    assert len(reconcile_calls) == 1

    # Reads never trigger a pass (the periodic timer owns that).
    now_mono[0] = 111.0
    runner.get("wr-" + "d" * 32, principal)
    assert len(reconcile_calls) == 1

    # Once interval elapses: reconcile_if_due runs once, and not again until due.
    assert runner.reconcile_if_due() == 0
    assert len(reconcile_calls) == 2
    runner.reconcile_if_due()
    assert len(reconcile_calls) == 2


def test_stop_periodic_reconcile_waits_for_an_in_flight_pass(work_env, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def blocking_reconcile(process_id, **kwargs):
        calls.append(process_id)
        entered.set()
        release.wait(5.0)
        return 0

    monkeypatch.setattr(work_runs, "RECONCILE_INTERVAL_SECONDS", 0.02, raising=False)
    runner = work_runs.WorkRunner(
        store=SimpleNamespace(reconcile=blocking_reconcile),
        effects=effect_fence, wait_seconds=1, budget_seconds=60, max_running=1,
        thread_factory=owned_runtime_thread, process_id="proc-stop-wait",
    )
    runner._reconciler_active = True
    with runner._lock:
        runner._schedule_reconciler_locked()
    assert entered.wait(3.0), "periodic tick never started a pass"
    stopped = threading.Event()
    stopper = threading.Thread(
        target=lambda: (runner.stop_periodic_reconcile(), stopped.set()), daemon=True)
    stopper.start()
    assert not stopped.wait(0.3), "stop returned while a pass was still in flight"
    release.set()
    assert stopped.wait(3.0), "stop did not return after the pass finished"
    stopper.join(3.0)
    time.sleep(0.1)
    assert len(calls) == 1, "a pass started after stop returned"
