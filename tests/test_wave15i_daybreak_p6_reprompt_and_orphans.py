"""Wave-15I verification suite: RT-15I-01..05, P6 passive predictor, TaskRePromptHookBridge,
/tasks --next & status --next, Richgate validation, lane08 iGPU guard, and Orphans #3/#5/#6.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters.accelerators.igpu_isolation_guard import (
    IsolationBlocked,
    build_igpu_isolated_env,
    detect_kfd_shared_render_locks,
)
from sonder_runtime.adapters.fleet_admission import PressureGateway
from sonder_runtime.adapters.inference.cplm_sidecar import (
    _validate_richgate_receipt_json,
    validate_cplm_header,
)
from sonder_runtime.adapters.persistence.next_prompt_store import JsonNextPromptStore
from sonder_runtime.adapters.persistence.sqlite.verifier_observations import (
    SQLiteVerifierObservationRepository,
)
from sonder_runtime.application.browser_project_verification import (
    verify_browser_project_dir,
)
from sonder_runtime.application.context import OperationContext, _NeverCancelled
from sonder_runtime.application.lifecycle_hooks import (
    RePromptJournal,
    RePromptWakeupService,
)
from sonder_runtime.application.lifecycle_hooks.task_reprompt_hooks import (
    TaskRePromptHookBridge,
    format_actionable_next_panel,
)
from sonder_runtime.application.memory.facade import MemoryLearningFacade
from sonder_runtime.application.memory.write_gate import (
    MemoryWriteRefused,
    admit_asserted_fact,
    admit_memory_write,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.application.tasks.use_cases import TaskService
from sonder_runtime.bootstrap.training import build_training_lifecycle
from sonder_runtime.domain.common.errors import CapacityExceeded
from sonder_runtime.domain.factored_ctw_planner import signal_for
from sonder_runtime.domain.next_prompt import TurnContext, derive_scope_id
from sonder_runtime.domain.p5_2_workspace_predictor import WorkspaceSignal
from sonder_runtime.domain.p6_predictor import (
    P6_BOUND,
    Inventory,
    Outcome,
    P6Predictor,
    Stamp,
    project_task,
)
from sonder_runtime.domain.task_ledger import TaskLedger, TaskLedgerItem
from sonder_runtime.domain.training.models import DatasetIdentity, TrainingPhase


# ---------------------------------------------------------------------------
# RT-15I-01: /promotions principal isolation & cross-owner partitioning
# ---------------------------------------------------------------------------


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _insert_receipt_row(
    conn: sqlite3.Connection,
    *,
    tag: str,
    project: str,
    principal: str,
    subject: str,
    content: str,
    outcome: str,
    observed_at: datetime,
    confidence: float = 0.9,
) -> tuple[str, str]:
    rdig = _sha(f"receipt:{tag}")
    receipt_json = json.dumps(
        {
            "receipt_id": rdig,
            "interaction_id": f"int-{tag}",
            "run_id": f"run-{tag}",
            "principal_id": principal,
            "project_scope": project,
            "workspace_scope": project,
            "verifier_outcome": outcome,
            "content_digest": _sha(content),
            "subject_digest": subject,
            "receipt_digest": rdig,
            "authority_scope": "local_owner",
        }
    )
    obs_id = f"obs-{tag}"
    obs_json = json.dumps(
        {
            "observation_id": obs_id,
            "content": content,
            "source": "verifier",
            "independent_key": f"key-{tag}",
            "provenance": [f"receipt:{rdig}"],
            "confidence": confidence,
            "observed_at": observed_at.isoformat(),
            "positive": outcome == "passed",
            "evaluation_passed": outcome == "passed",
            "trusted_source": True,
        }
    )
    conn.execute(
        "INSERT INTO verifier_learning_observations"
        "(observation_id, receipt_id, receipt_json, observation_json) VALUES (?,?,?,?)",
        (obs_id, rdig, receipt_json, obs_json),
    )
    return obs_id, rdig


def test_rt15i_01_promotions_principal_isolation_and_partitioning() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    conn = sqlite3.connect(":memory:")
    repo = SQLiteVerifierObservationRepository(conn)
    subject = "a" * 64
    content = "always run unit tests before commit"

    # Alice has 3 passing receipts for this procedure; Bob has a failing one.
    for i in range(3):
        _insert_receipt_row(
            conn,
            tag=f"alice-ok-{i}",
            project="proj-x",
            principal="alice",
            subject=subject,
            content=content,
            outcome="passed",
            observed_at=now,
        )
    _insert_receipt_row(
        conn,
        tag="bob-fail-0",
        project="proj-x",
        principal="bob",
        subject=subject,
        content=content,
        outcome="failed",
        observed_at=now,
    )

    facade = MemoryLearningFacade(
        unit_of_work=lambda: nullcontext(SimpleNamespace(verifier_observations=repo))
    )
    # Ordinary preview without owner_id fails closed to empty list.
    assert facade.preview_stored_promotion_candidates(project="proj-x", owner_id=None, now=now) == []
    assert facade.preview_stored_promotion_candidates(project="proj-x", owner_id="", now=now) == []

    # Alice sees her eligible candidate untouched by Bob's failure.
    alice_cands = facade.preview_stored_promotion_candidates(project="proj-x", owner_id="alice", now=now)
    assert len(alice_cands) == 1
    assert alice_cands[0].contradiction_count == 0

    # Even in explicit cross-owner admin mode, grouping by (principal, subject, content)
    # keeps Alice's candidate uncontaminated by Bob's failure.
    admin_cands = facade.preview_stored_promotion_candidates(
        project="proj-x", owner_id=None, allow_all_owners=True, now=now
    )
    assert len(admin_cands) == 1
    assert admin_cands[0].contradiction_count == 0
    conn.close()


# ---------------------------------------------------------------------------
# RT-15I-02 & RT-15I-03: Two-instance atomic P5 updates & unified rev state
# ---------------------------------------------------------------------------


def test_rt15i_02_two_instance_concurrent_p5_updates_preserve_both(tmp_path: Path) -> None:
    store1 = JsonNextPromptStore(tmp_path / "next_prompt.json")
    store2 = JsonNextPromptStore(tmp_path / "next_prompt.json")
    svc1 = NextPromptService(store=store1)
    svc2 = NextPromptService(store=store2)
    scope = derive_scope_id("shared-project")
    ctx = TurnContext(last_prompt="fix module", last_tool="edit", outcome="ok", scope_id=scope)

    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker(svc: NextPromptService, target: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            assert svc.observe_target(ctx, "implement", target, frontier_kind="implement")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(svc1, "src/alpha.py"))
    t2 = threading.Thread(target=worker, args=(svc2, "src/beta.py"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not errors

    # Reload in a fresh third instance and verify BOTH observations survived!
    svc3 = NextPromptService(store=JsonNextPromptStore(tmp_path / "next_prompt.json"))
    raw = store1.load_p5_snapshot(scope)
    assert raw is not None
    assert svc3.restore_p5_snapshot(scope, raw)
    state = svc3._p5_states[scope]
    assert set(state.predictor.active_targets) == {"src/alpha.py", "src/beta.py"}


def test_rt15i_03_unified_scope_state_pins_in_flight_save() -> None:
    started = threading.Event()
    release = threading.Event()

    class _SlowStore:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}

        def load(self) -> object:
            raise AssertionError("unused")

        def save(self, model: object) -> None:
            raise AssertionError("unused")

        def load_p5_snapshot(self, scope: str) -> bytes | None:
            return self.data.get(scope)

        def save_p5_snapshot(self, scope: str, raw: bytes) -> bool:
            started.set()
            release.wait(timeout=5.0)
            self.data[scope] = raw
            return True

    store = _SlowStore()
    svc = NextPromptService(store=store, max_p5_scopes=1)  # type: ignore[arg-type]
    scope_a = derive_scope_id("scope-a")
    scope_b = derive_scope_id("scope-b")
    ctx_a = TurnContext(last_prompt="work a", last_tool="edit", outcome="ok", scope_id=scope_a)
    ctx_b = TurnContext(last_prompt="work b", last_tool="edit", outcome="ok", scope_id=scope_b)

    t = threading.Thread(
        target=lambda: svc.observe_target(ctx_a, "implement", "src/a.py", frontier_kind="implement")
    )
    t.start()
    assert started.wait(timeout=5.0)
    # Start B concurrently so it enters _p5_states while A's save is still pinned.
    tb = threading.Thread(
        target=lambda: svc.observe_target(ctx_b, "implement", "src/b.py", frontier_kind="implement")
    )
    tb.start()
    deadline = time.monotonic() + 2.0
    while scope_b not in svc._p5_states and time.monotonic() < deadline:
        time.sleep(0.005)
    # While A's save is in flight, observing B MUST NOT evict A from unified state.
    assert scope_a in svc._p5_states
    assert scope_b in svc._p5_states
    release.set()
    t.join(timeout=5.0)
    tb.join(timeout=5.0)
    # S-03: post-unpin LRU trim restores len(_p5_states) <= max_p5_scopes (1) with A saved.
    assert len(svc._p5_states) == 1
    assert scope_a in store.data
    assert scope_b in store.data


# ---------------------------------------------------------------------------
# RT-15I-04: PressureGateway.stream single admission & fail-closed __getattr__
# ---------------------------------------------------------------------------


def test_rt15i_04_pressure_gateway_stream_and_unknown_method_denied() -> None:
    calls = {"stream": 0, "admit": 0}

    class _FakeInner:
        def generate(self, req: object, ctx: object) -> str:
            return "ok"

        def embed(self, texts: object, ctx: object) -> list[object]:
            return []

        def stream(self, req: object, ctx: object):
            calls["stream"] += 1
            yield "c1"
            yield "c2"
            yield "c3"

        def unguarded_secret_method(self, *args: object) -> str:
            return "bypassed"

    ctx = OperationContext(
        correlation_id="req-1",
        principal_id="owner",
        auth_level="local",
        source="repl",
        deadline_monotonic=None,
        cancellation=_NeverCancelled(),
    )
    # Under denying pressure band, stream raises on execution and never calls inner.
    gw_deny = PressureGateway(_FakeInner(), lambda: "critical")  # type: ignore[arg-type]
    gen = gw_deny.stream(object(), ctx)
    with pytest.raises(CapacityExceeded):
        list(gen)
    assert calls["stream"] == 0

    # Under allowing band, stream admits EXACTLY ONCE across all yielded chunks.
    gw_ok = PressureGateway(_FakeInner(), lambda: "low")  # type: ignore[arg-type]
    orig_admit = gw_ok.admit

    def counted_admit(c: OperationContext | None) -> None:
        calls["admit"] += 1
        orig_admit(c)

    gw_ok.admit = counted_admit  # type: ignore[method-assign]
    assert list(gw_ok.stream(object(), ctx)) == ["c1", "c2", "c3"]
    assert calls["stream"] == 1
    assert calls["admit"] == 1

    # Unknown callable attributes fail closed with AttributeError.
    with pytest.raises(AttributeError):
        _ = gw_ok.unguarded_secret_method


# ---------------------------------------------------------------------------
# RT-15I-05: verifier_observations SQL pre-LIMIT filtering + overflow signal
# ---------------------------------------------------------------------------


def test_rt15i_05_verifier_observations_sql_pre_limit_and_overflow() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    conn = sqlite3.connect(":memory:")
    repo = SQLiteVerifierObservationRepository(conn)

    # Insert 10,005 rows for unrelated projects BEFORE the target row.
    rows_to_insert = []
    other_subject = "b" * 64
    other_cdig = _sha("noise")
    ts_iso = now.isoformat()
    for i in range(10_005):
        rdig = f"{i:064x}"
        rows_to_insert.append(
            (
                f"other-{i}",
                rdig,
                json.dumps(
                    {
                        "receipt_id": rdig,
                        "interaction_id": f"int-o-{i}",
                        "run_id": f"run-o-{i}",
                        "principal_id": "other",
                        "project_scope": "proj-other",
                        "workspace_scope": "proj-other",
                        "verifier_outcome": "passed",
                        "content_digest": other_cdig,
                        "subject_digest": other_subject,
                        "receipt_digest": rdig,
                        "authority_scope": "local_owner",
                    }
                ),
                json.dumps(
                    {
                        "observation_id": f"other-{i}",
                        "content": "noise",
                        "source": "verifier",
                        "independent_key": f"k-o-{i}",
                        "provenance": [f"r:{i}"],
                        "confidence": 0.5,
                        "observed_at": ts_iso,
                        "positive": True,
                        "evaluation_passed": True,
                        "trusted_source": True,
                    }
                ),
            )
        )
    conn.executemany(
        "INSERT INTO verifier_learning_observations"
        "(observation_id, receipt_id, receipt_json, observation_json)"
        " VALUES (?,?,?,?)",
        rows_to_insert,
    )
    target_obs_id, _ = _insert_receipt_row(
        conn,
        tag="target-1",
        project="proj-target",
        principal="alice",
        subject="c" * 64,
        content="target claim",
        outcome="passed",
        observed_at=now,
    )

    found, overflow = repo.list_for_project_with_overflow("proj-target", principal_id="alice")
    assert len(found) == 1
    assert overflow is False
    assert found[0][1].observation_id == target_obs_id

    # Overflow signaling when matching rows exceed limit.
    _, other_overflow = repo.list_for_project_with_overflow("proj-other", limit=5)
    assert other_overflow is True
    assert repo.last_overflow is True
    conn.close()


# ---------------------------------------------------------------------------
# P6 passive predictor + P6S1 byte bound + zero proactive prewarm
# ---------------------------------------------------------------------------


def test_p6_passive_ranking_p6s1_envelope_and_no_prewarm() -> None:
    scope = "0123456789abcdef"
    inv = Inventory(scope, ("src/app.py", "tests/test_app.py"))
    p6 = P6Predictor(inv)
    sig0 = signal_for("implement", None, None)
    assert sig0 is not None
    sig1 = signal_for("implement", None, 1)
    assert sig1 is not None
    p6.observe(Stamp(scope, 1, 0, 0), (sig0,), "implement", "src/app.py")
    stamp = Stamp(scope, 1, 1, 1)
    outcome = Outcome(stamp, "compiler", 1, "src/app.py:12:5: error", True)
    p6.refresh(scope, WorkspaceSignal(dirty=("src/app.py",)))
    forecast = p6.predict((sig0, sig1), stamp, outcome=outcome)
    assert forecast.basis == "compiler"
    assert forecast.prefetch is None
    assert forecast.suggestion is None
    assert forecast.top[0][2] == "src/app.py"

    blob = p6.dumps()
    assert blob[:4] == b"P6S1"
    assert len(blob) <= P6_BOUND <= 38_936
    reloaded = P6Predictor.loads(blob, inv)
    assert reloaded.base.turns == p6.base.turns
    with pytest.raises(ValueError):
        P6Predictor.loads(blob, Inventory("fedcba9876543210", ("src/app.py",)))

    # Project task hint helper.
    prev = TaskLedger("g1", (TaskLedgerItem("t1", "first", "pending"),))
    curr = TaskLedger("g1", (TaskLedgerItem("t1", "first", "in_progress"),))
    hint = project_task(stamp, prev, curr, {"t1": "src/app.py"})
    assert hint is not None and hint.kind == "active" and hint.target == "src/app.py"

    # TaskLedger content-free schedule_summary_v1 binds digest to max_fanout.
    s4 = curr.schedule_summary_v1(max_fanout=4)
    s8 = curr.schedule_summary_v1(max_fanout=8)
    assert s4["schema"] == "sonder.task-schedule-summary.v1"
    assert s4["schedule_digest"] != s8["schedule_digest"]
    assert "first" not in json.dumps(s4)


# ---------------------------------------------------------------------------
# TaskRePromptHookBridge + RePromptJournal + /tasks --next read-only invariance
# ---------------------------------------------------------------------------


def test_task_reprompt_hooks_epoch_dag_cancel_and_journal_recovery(tmp_path: Path) -> None:
    journal = RePromptJournal(tmp_path / "reprompt.json")
    svc = RePromptWakeupService(journal=journal, journal_scope="proj-hooks", auto_start_watcher=False)
    bridge = svc.attach_task_hooks("proj-hooks")
    assert not isinstance(bridge, TaskRePromptHookBridge)  # S-04: journaled CoW proxy, not raw bridge
    bridge.register("w-fail", "on_task_failed")
    bridge.register("w-unblock", "on_task_unblocked")
    bridge.register("w-batch", "on_batch_ready")

    # Failed dependency NEVER satisfies downstream task.
    failed_ledger = TaskLedger(
        "g1",
        (
            TaskLedgerItem("t0", "step 0", "failed"),
            TaskLedgerItem("t1", "step 1", "pending", dependencies=("t0",)),
        ),
    )
    enqueued = bridge.observe("proj-hooks", 1, failed_ledger, source_epochs=bridge.epochs)
    assert enqueued == 1
    delivered = bridge.deliver_one()
    assert delivered is not None and delivered.kind == "on_task_failed"
    assert bridge.wakeup(delivered.delivery_id, 1.0) is not None

    # Read-only actionable_next_snapshot does NOT mutate epochs or dequeue.
    before_epochs = svc.epochs
    snap = svc.actionable_next_snapshot(failed_ledger, p6_commands=(("code_fix", 0),))
    assert svc.epochs == before_epochs
    assert "Sonder actionable next" in str(snap["panel"])
    assert "step 0" not in str(snap["panel"])  # raw titles never leak
    panel2 = format_actionable_next_panel(ledger=failed_ledger, ranked_commands=(("code_fix", 0),))
    assert "Sonder actionable next" in panel2

    # Cancel bumps epoch and invalidates old wakeups on the copy-on-write hook bridge.
    svc.cancel()
    assert isinstance(svc._task_hooks, TaskRePromptHookBridge)
    assert svc._task_hooks.wakeup(delivered.delivery_id, 2.0) is None
    svc.close()

    # Reopen from journal and verify epoch advancement persists cleanly.
    svc2 = RePromptWakeupService(
        journal=RePromptJournal(tmp_path / "reprompt.json"),
        journal_scope="proj-hooks",
        auto_start_watcher=False,
    )
    assert svc2.epochs[0] > before_epochs[0]
    svc2.close()


def test_task_service_emits_monotone_revisions() -> None:
    events: list[tuple[str | None, str, int]] = []

    class _Port:
        def on_ledger_revision(
            self, *, account_scope: str | None, goal_id: str, revision: int, ledger: TaskLedger
        ) -> None:
            events.append((account_scope, goal_id, revision))

    rows = {
        "g1": {"id": "g1", "title": "goal", "status": "in_progress", "parent_id": ""},
        "t1": {"id": "t1", "title": "task", "status": "pending", "parent_id": "g1"},
    }

    class _Repo:
        def get(self, tid: str, **_kw: object) -> dict[str, object] | None:
            return rows.get(tid)

        def children(self, gid: str, **_kw: object) -> list[dict[str, object]]:
            return [rows["t1"]] if gid == "g1" else []

        def dependencies(self, tid: str, **_kw: object) -> list[dict[str, object]]:
            return []

        def update(self, tid: str, **changes: object) -> dict[str, object]:
            rows[tid]["status"] = str(changes.get("status", rows[tid]["status"]))
            return rows[tid]

    svc = TaskService(_Repo(), SimpleNamespace(publish=lambda _x: None), revision_port=_Port())  # type: ignore[arg-type]
    svc.update_task("t1", account_scope="acct-1", status="in_progress")
    svc.update_task("t1", account_scope="acct-1", status="done")
    assert events == [("acct-1", "g1", 1), ("acct-1", "g1", 2)]


# ---------------------------------------------------------------------------
# Richgate validation (lane07), lane08 /dev/kfd guard, & Orphans #3/#5/#6
# ---------------------------------------------------------------------------


def test_richgate_header_validation_and_malformed_rejection() -> None:
    good_gate = {
        "contextual_richgate_6f": {
            "schema_version": "contextual_richgate_6f_v1",
            "weights": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
            "feature_mean": [0.0, 0.0, 0.0, 0.0, 0.0],
            "feature_std": [1.0, 1.0, 1.0, 1.0, 1.0],
            "feature_names": [
                "intercept",
                "base_novel_entropy",
                "log1p_lex_max_prob",
                "has_bigram_hit",
                "has_skip_hit",
                "pointer_seen_mass",
            ],
            "param_bytes": 128,
        },
        "richgate_sha256": hashlib.sha256(b"gate").hexdigest(),
    }
    status, errs = _validate_richgate_receipt_json(json.dumps(good_gate))
    assert status == "valid" and errs == []

    # Null gate stays inactive/compatible.
    status_null, errs_null = _validate_richgate_receipt_json(
        json.dumps({"contextual_richgate_6f": None})
    )
    assert status_null == "inactive" and errs_null == []

    # Float param_bytes rejected; FP32 overflow and std underflow rejected.
    bad_param = json.loads(json.dumps(good_gate))
    bad_param["contextual_richgate_6f"]["param_bytes"] = 128.0
    assert _validate_richgate_receipt_json(json.dumps(bad_param))[0] == "invalid"

    bad_std = json.loads(json.dumps(good_gate))
    bad_std["contextual_richgate_6f"]["feature_std"][0] = 1e-15
    assert _validate_richgate_receipt_json(json.dumps(bad_std))[0] == "invalid"

    bad_overflow = json.loads(json.dumps(good_gate))
    bad_overflow["contextual_richgate_6f"]["weights"][0] = 1e45
    assert _validate_richgate_receipt_json(json.dumps(bad_overflow))[0] == "invalid"

    # Wired into validate_cplm_header.
    header = {
        "__metadata__": {
            "orrery_cplm_dim": "64",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
            "orrery_cplm_lex_format": "csr_v1",
            "orrery_cplm_lex_receipt_json": "{not-json",
        }
    }
    errors, summary = validate_cplm_header(header)
    assert summary["richgate_status"] == "invalid"
    assert errors


def test_lane08_kfd_lock_guard_and_passive_doctor(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    sys_drm = tmp_path / "sys" / "class" / "drm"
    render_dev = sys_drm / "renderD128" / "device"
    render_dev.mkdir(parents=True)
    (render_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (render_dev / "device").write_text("0x1900\n", encoding="utf-8")
    (render_dev / "uevent").write_text("PCI_SLOT_NAME=0000:08:00.0\n", encoding="utf-8")
    (sys_drm / "renderD128" / "dev").write_text("226:128\n", encoding="utf-8")
    kfd_dir = tmp_path / "sys" / "class" / "kfd" / "kfd"
    kfd_dir.mkdir(parents=True)
    (kfd_dir / "dev").write_text("234:0\n", encoding="utf-8")

    # Active PID holding /dev/kfd blocks admission.
    fd_dir = proc / "4242" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "3").write_text("", encoding="utf-8")

    res_blocked = detect_kfd_shared_render_locks(
        proc,
        sys_drm,
        readlink=lambda _p: "/dev/kfd",
        fd_device_number=lambda _p: (234, 0),
    )
    assert res_blocked["blocked"] is True
    assert res_blocked["complete"] is True

    # Empty fd target allows clean Linux policy proposal.
    res_clean = detect_kfd_shared_render_locks(
        proc,
        sys_drm,
        readlink=lambda _p: "/dev/null",
        fd_device_number=lambda _p: None,
    )
    assert res_clean["blocked"] is False
    manifest = tmp_path / "radeon_icd.json"
    lib = tmp_path / "libvulkan_radeon.so"
    manifest.write_text("{}", encoding="utf-8")
    lib.write_text("", encoding="utf-8")
    env = build_igpu_isolated_env(
        {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "0"},
        platform_name="linux",
        igpu_index=0,
        manifest_path=manifest,
        allowed_manifest_paths=(manifest,),
        allowed_library_paths=(lib,),
        expected_device_id="0x1900",
        expected_pci_bdf="0000:08:00.0",
        admission={
            "exclusive_lease_held": True,
            "device_acl_enforced": True,
            "kfd_denied": True,
            "fresh_scan_required": True,
            "allowed_render_nodes": ["/dev/dri/renderD128"],
        },
        scan_result=res_clean,
        manifest_document={"ICD": {"library_path": str(lib)}},
        fixture_mode=True,
        loader_filter_supported=True,
    )
    assert env["CUDA_VISIBLE_DEVICES"] == "-1"
    assert env["SONDER_REQUIRE_IGPU_ISOLATION"] == "1"
    with pytest.raises(IsolationBlocked):
        build_igpu_isolated_env(
            {},
            platform_name="windows",
            igpu_index=0,
            manifest_path=manifest,
            allowed_manifest_paths=(manifest,),
            allowed_library_paths=(lib,),
            expected_device_id="0x13c0",
            expected_pci_bdf="0000:08:00.0",
            admission={},
            fixture_mode=False,
        )

    # Passive doctor check surfaces inventory_only without invoking nvidia-smi.
    from runtime import sonder_doctor

    inv_payload = sonder_doctor.gpu_inventory_payload(discover_fn=lambda: ())
    assert inv_payload["igpu_activation"] == {"admitted": False, "reason": "inventory_only"}


def test_orphans_3_5_6_training_browser_and_memory_quality(tmp_path: Path) -> None:
    # Rank #3: durable TrainingService + separately authorized DeploymentService.
    lifecycle = build_training_lifecycle(tmp_path / "training.db")
    try:
        lifecycle.service.start("run-1", "orrery-base", "rev-1", attended=True)
        lifecycle.service.lock_dataset("run-1", DatasetIdentity(digest="d" * 64, row_count=42))
        lifecycle.service.resume("run-1")
        lifecycle.service.complete_training("run-1", "a" * 64)
        lifecycle.service.record_evaluation("run-1", 0.91)
        status = lifecycle.run_status("run-1")
        assert status is not None and status["phase"] == TrainingPhase.CANDIDATE.value
        assert status["can_deploy"] is True
        dep = lifecycle.deployment.deploy("run-1", tier="code")
        assert dep.run_id == "run-1"
    finally:
        lifecycle.close()

    # Rank #5: browser project verification catches missing refs and cycles.
    proj = tmp_path / "webproj"
    proj.mkdir()
    (proj / "index.html").write_text(
        '<script type="module" src="./a.js"></script><img src="./missing.png">',
        encoding="utf-8",
    )
    (proj / "a.js").write_text('import "./b.js";', encoding="utf-8")
    (proj / "b.js").write_text('import "./a.js";', encoding="utf-8")
    report = verify_browser_project_dir(proj)
    assert report.ok is False
    assert len(report.content_digest) == 64
    assert any("missing.png" in p for p in report.problems)
    assert report.cycles

    # Rank #6: opt-in quality governance rejects blank/near-duplicate inferred writes
    # while leaving asserted facts untouched.
    with pytest.raises(MemoryWriteRefused) as exc_info:
        admit_memory_write(
            "episodic",
            content="the quick brown fox jumps over the lazy dog",
            provenance=("inferred:test",),
            evidence_count=1,
            confidence=0.9,
            explicit_confirmation=False,
            quality_check=True,
            existing_memories=("the quick brown fox jumps over the lazy dog",),
        )
    assert "quality_gate_rejected" in exc_info.value.reasons

    decision = admit_memory_write(
        "episodic",
        content="always verify database migrations before deploying release builds",
        provenance=("inferred:test",),
        evidence_count=1,
        confidence=0.9,
        explicit_confirmation=False,
        quality_check=True,
        existing_memories=("unrelated alpha beta gamma delta note",),
    )
    assert decision.allowed is True

    # Asserted fact path stays completely unaffected.
    admit_asserted_fact(None, "short ok")


# ---------------------------------------------------------------------------
# Round-2 Reviewer + CodeQL regression tests
# ---------------------------------------------------------------------------


def test_r2_reprompt_cancel_set_dag_clear_dag_no_watch_resurrection(tmp_path: Path) -> None:
    jp = tmp_path / "r2_reprompt.json"
    svc = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="r2-scope",
        auto_start_watcher=False,
    )
    bridge = svc.attach_task_hooks("r2-scope")
    assert not isinstance(bridge, TaskRePromptHookBridge)  # S-04: journaled CoW proxy, not raw bridge
    bridge.register("secret-watch-name", "on_task_failed")
    assert len(bridge.watches) == 1

    # cancel() must commit the post-cancel empty hook registry BEFORE swap.
    svc.cancel()
    svc.close()
    svc2 = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="r2-scope",
        auto_start_watcher=False,
    )
    assert isinstance(svc2._task_hooks, TaskRePromptHookBridge)
    assert len(svc2._task_hooks.watches) == 0

    # set_dag() must commit bumped/cleared hooks so reload has 0 watches.
    svc2._task_hooks.register("w-dag", "on_batch_ready")
    svc2.set_dag({"a": []})
    svc2.close()
    svc3 = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="r2-scope",
        auto_start_watcher=False,
    )
    assert isinstance(svc3._task_hooks, TaskRePromptHookBridge)
    assert len(svc3._task_hooks.watches) == 0

    # clear_dag() also clears watches before commit.
    svc3._task_hooks.register("w-clear", "on_task_unblocked")
    svc3.clear_dag()
    svc3.close()
    svc4 = RePromptWakeupService(
        journal=RePromptJournal(jp),
        journal_scope="r2-scope",
        auto_start_watcher=False,
    )
    assert isinstance(svc4._task_hooks, TaskRePromptHookBridge)
    assert len(svc4._task_hooks.watches) == 0

    # Read-only status loader must NOT advance epochs.
    ep_before = svc4.epochs
    published = RePromptWakeupService.read_published_actionable_next(jp)
    assert published is not None and published["available"] is True
    assert svc4.epochs == ep_before
    svc4.close()


def test_r2_fallback_actionable_next_hashes_watch_ids_and_filters_commands() -> None:
    svc = RePromptWakeupService(auto_start_watcher=False)
    try:
        svc.add_timer_watch(60.0)
        snap = svc.actionable_next_snapshot(
            p6_commands=(("code_fix", 2), ("evil_cmd", 1), ("run_tests", 99999))
        )
        panel = str(snap["panel"])
        assert "code_fix slot=2" in panel
        assert "evil_cmd" not in panel
        assert "99999" not in panel
        # Raw watch IDs must not appear verbatim in the fallback panel.
        for raw_wid in svc.list_watches():
            wid = str(raw_wid.get("watch_id", ""))
            if len(wid) >= 8:
                assert wid[:8] not in panel
    finally:
        svc.close()


def test_r2_repl_promotions_owner_lock_and_admin_gate() -> None:
    from sonder_runtime.interfaces.repl.repl import _repl_promotions_command

    seen: list[tuple[str, str | None, bool]] = []

    def fake_preview(*, project: str, owner_id: str | None = None, allow_all_owners: bool = False):
        seen.append((project, owner_id, allow_all_owners))
        return []

    # Ordinary /promotions binds strictly to authenticated owner.
    _repl_promotions_command("", project="p1", preview_fn=fake_preview, authenticated_owner="rc-alice", is_admin=False)
    assert seen[-1] == ("p1", "rc-alice", False)

    # Arbitrary owner argument is refused.
    out_override = _repl_promotions_command("bob", project="p1", preview_fn=fake_preview, authenticated_owner="rc-alice", is_admin=False)
    assert "usage:" in out_override
    assert len(seen) == 1

    # Non-admin --all is refused.
    out_denied = _repl_promotions_command("--all", project="p1", preview_fn=fake_preview, authenticated_owner="rc-alice", is_admin=False)
    assert "refused:" in out_denied
    assert len(seen) == 1

    # Admin --all succeeds with allow_all_owners=True.
    _repl_promotions_command("--all", project="p1", preview_fn=fake_preview, authenticated_owner="rc-admin", is_admin=True)
    assert seen[-1] == ("p1", None, True)


def test_r2_scope_lock_validation_and_persistence(tmp_path: Path) -> None:
    store = JsonNextPromptStore(tmp_path / "np.json")
    scope = derive_scope_id("lock-test")
    with pytest.raises(ValueError):
        with store.scope_lock(scope, timeout_seconds=float("nan")):
            pass
    with pytest.raises(ValueError):
        with store.scope_lock(scope, stale_seconds=-1.0):
            pass
    with store.scope_lock(scope):
        lock_file = tmp_path / "p5_snapshots" / f".{scope}.lock"
        assert lock_file.exists()
    # Persistent lock file is NOT unlinked on release (avoids unlink TOCTOU).
    assert lock_file.exists()


def test_r2_richgate_null_orphan_digest_and_10f_canonical_names() -> None:
    assert _validate_richgate_receipt_json("null") == ("inactive", [])
    orphan = json.dumps({"contextual_richgate_6f": None, "richgate_sha256": "a" * 64})
    assert _validate_richgate_receipt_json(orphan)[0] == "invalid"

    bad_nested = json.dumps(
        {
            "contextual_richgate_6f": {
                "schema_version": "contextual_richgate_6f_v1",
                "weights": [0.0] * 6,
                "feature_mean": [0.0] * 5,
                "feature_std": [1.0] * 5,
                "richgate_sha256": "not-hex",
            }
        }
    )
    assert _validate_richgate_receipt_json(bad_nested)[0] == "invalid"

    good_10f = {
        "contextual_richgate_10f_noc3": {
            "schema_version": "contextual_richgate_10f_noc3_v1",
            "weights": [0.0] * 10,
            "feature_mean": [0.0] * 9,
            "feature_std": [1.0] * 9,
            "feature_names": [
                "intercept",
                "base_novel_entropy",
                "log1p_lex_max_prob",
                "has_bigram_hit",
                "has_skip_hit",
                "pointer_seen_mass",
                "log1p_bigram_mass",
                "log1p_skip_mass",
                "bigram_skip_agreement",
                "base_top1_prob",
            ],
            "param_bytes": 112,
        }
    }
    assert _validate_richgate_receipt_json(json.dumps(good_10f)) == ("valid", [])
    good_10f["contextual_richgate_10f_noc3"]["feature_names"].reverse()
    assert _validate_richgate_receipt_json(json.dumps(good_10f))[0] == "invalid"


def test_r2_verifier_rejects_blank_principal_and_facade_reports_overflow() -> None:
    conn = sqlite3.connect(":memory:")
    repo = SQLiteVerifierObservationRepository(conn)
    with pytest.raises(ValueError):
        repo.list_for_project_with_overflow("proj-a", principal_id="   ")
    conn.close()

    # Training metadata decoder rejects NaN and duplicate keys.
    from sonder_runtime.adapters.persistence.sqlite.training import _strict_loads_object

    with pytest.raises(ValueError):
        _strict_loads_object('{"a": NaN}')
    with pytest.raises(ValueError):
        _strict_loads_object('{"a": 1, "a": 2}')
