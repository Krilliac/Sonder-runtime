"""Wave-13A tests: Sparse-Dirichlet CTW next-prompt predictor & live task_status_lookup.

Uses ``canary_marker`` exclusively for redaction checks and avoids hardcoded
user home paths or drive letters.
"""
from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import pytest

from sonder_runtime.adapters.persistence.next_prompt_store import (
    DEFAULT_FILENAME,
    MAX_COMPACT_STORE_BYTES,
    JsonNextPromptStore,
)
from sonder_runtime.adapters.task_watch_lookup import default_task_status_lookup
from sonder_runtime.application.lifecycle_hooks import RePromptWakeupService
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import (
    _get_default_service,
    reset_default_service_for_tests,
    run_reprompt_watch,
)
from sonder_runtime.domain.ctw_next_prompt import (
    CTW_SCHEMA,
    DEFAULT_PROJECT_BOOST,
    MAX_DEPTH,
    MAX_TEMPLATES,
    WorkflowPredictor,
    sanitize_ctw_prompt,
)
from sonder_runtime.domain.next_prompt import (
    STORE_SCHEMA,
    STORE_SCHEMA_V2,
    MarkovTransitionModel,
    TurnContext,
    derive_scope_id,
)
from sonder_runtime.platform.logging import Redactor

_UPDATE_STATUS_SQL: dict[str, str] = {
    "fleet_agents": "UPDATE fleet_agents SET status = ? WHERE id = ?",
    "autopilot_runs": "UPDATE autopilot_runs SET status = ? WHERE id = ?",
    "tasks": "UPDATE tasks SET status = ? WHERE id = ?",
}

# ---------------------------------------------------------------------------
# 1. Pure CTW invariants: simplex, decay, rebase, eviction, calibration
# ---------------------------------------------------------------------------


def test_ctw_simplex_across_unscoped_scoped_decayed_and_evicted_histories() -> None:
    assert DEFAULT_PROJECT_BOOST == 2.5
    model = WorkflowPredictor(
        depth=MAX_DEPTH,
        mode="ctw",
        sparse=True,
        half_life_days=14.0,
        project_boost=DEFAULT_PROJECT_BOOST,
        max_nodes=32,
    )
    scope_a = derive_scope_id("repo-alpha")
    scope_b = derive_scope_id("repo-beta")
    t0 = 1_760_000_000.0
    prompts = [f"Run workflow step {i}" for i in range(40)]

    # 1. Unscoped + multi-project + leaf eviction stress (max_nodes=32).
    for step in range(180):
        history = [
            (step + 1) % 30,
            (step * 3 + 2) % 30,
            (step * 7 + 5) % 30,
            (step * 11 + 1) % 30,
            (step * 13 + 4) % 30,
        ]
        scope = "" if step % 3 == 0 else (scope_a if step % 3 == 1 else scope_b)
        now = t0 + step * 3_600.0
        assert model.record(history, prompts[step % len(prompts)], scope_id=scope, now_ts=now)
        fc = model.predict(history, scope_id=scope, now_ts=now)
        assert abs(math.fsum(fc.probabilities) - 1.0) < 1e-9
        assert all(p > 0.0 for p in fc.probabilities)
        assert model.node_count <= 32

    assert model.evictions > 0

    # 2. Extreme forward jump triggers lazy scale rebase (< 1e-100) while preserving simplex.
    far_future = t0 + 10_000.0 * 86_400.0
    fc_decayed = model.predict([1, 2, 3], scope_id=scope_a, now_ts=far_future)
    assert abs(math.fsum(fc_decayed.probabilities) - 1.0) < 1e-9
    assert model.record([1, 2, 3], prompts[0], scope_id=scope_a, now_ts=far_future)
    fc_post_rebase = model.predict([1, 2, 3], scope_id=scope_a, now_ts=far_future + 60.0)
    assert abs(math.fsum(fc_post_rebase.probabilities) - 1.0) < 1e-9

    # 3. Byte-identical round-trip reload under max_nodes=32.
    packed = model.dumps()
    assert len(packed.encode("utf-8")) < MAX_COMPACT_STORE_BYTES
    restored = WorkflowPredictor.loads(packed, max_nodes=32)
    assert restored.turn_counter == model.turn_counter
    assert restored.evictions == model.evictions
    assert restored.node_count == model.node_count
    assert restored.dumps() == packed


def test_ctw_beats_one_step_markov_on_depth3_branching_workflow() -> None:
    # Two deterministic depth-3 paths share the same last 2 states (X, P):
    #   A -> X -> P -> Y   vs   B -> X -> P -> Z
    state_a, state_b, state_x, state_p = 10, 20, 30, 40
    prompt_y = "Run branch Y verification"
    prompt_z = "Run branch Z verification"
    t0 = 1_760_000_000.0

    ctw = WorkflowPredictor(
        templates=(prompt_y, prompt_z),
        depth=MAX_DEPTH,
        mode="ctw",
        sparse=True,
        half_life_days=14.0,
    )
    markov = MarkovTransitionModel()
    ctx_last = TurnContext(last_prompt="Run tests", last_tool="pytest", outcome="ok")

    ctw_hits = 0
    markov_hits = 0
    total = 0

    for round_idx in range(16):
        now = t0 + round_idx * 120.0
        for prefix, target in (([state_a, state_x, state_p], prompt_y), ([state_b, state_x, state_p], prompt_z)):
            if round_idx >= 2:
                fc = ctw.predict(prefix, now_ts=now)
                ctw_pick = ctw.templates[fc.top[0]] if fc.top else ""
                ctw_hits += int(ctw_pick == target)

                m_preds = markov.score_candidates(ctx_last, limit=1, now_ts=now)
                m_pick = m_preds[0].prompt if m_preds else ""
                markov_hits += int(m_pick == target)
                total += 1

            assert ctw.record(prefix, target, now_ts=now)
            assert markov.observe(ctx_last, target, now_ts=now)

    assert total == 28
    # Depth-3 CTW distinguishes A->X->P from B->X->P cleanly; 1-step Markov ties at ~50%.
    assert ctw_hits == total
    assert ctw_hits > markov_hits
    fc_y = ctw.predict([state_a, state_x, state_p], now_ts=t0 + 5_000.0)
    fc_z = ctw.predict([state_b, state_x, state_p], now_ts=t0 + 5_000.0)
    assert ctw.templates[fc_y.top[0]] == prompt_y
    assert ctw.templates[fc_z.top[0]] == prompt_z
    assert fc_y.probabilities[0] > 0.85
    assert fc_z.probabilities[1] > 0.85


def test_ctw_14_day_decay_backward_clock_safety_and_scope_transfer() -> None:
    t0 = 1_760_000_000.0
    scope_new = derive_scope_id("brand-new-project")
    prompt_old = "Run older global check"
    prompt_new = "Run newer global check"
    prompt_local = "Run project local check"

    model = WorkflowPredictor(
        depth=MAX_DEPTH,
        mode="ctw",
        sparse=True,
        half_life_days=14.0,
        project_boost=2.5,
    )
    # Record 2 hits for prompt_old at t0.
    assert model.record([5, 6], prompt_old, now_ts=t0)
    assert model.record([5, 6], prompt_old, now_ts=t0)

    # Backward clock jump (including negative timestamp) MUST NOT raise or add weight.
    fc_at_t0 = model.predict([5, 6], now_ts=t0)
    fc_backward = model.predict([5, 6], now_ts=t0 - 20.0 * 86_400.0)
    fc_negative = model.predict([5, 6], now_ts=-1.0)
    assert fc_backward.probabilities == fc_at_t0.probabilities
    assert fc_negative.probabilities == fc_at_t0.probabilities

    # Small synthetic timestamps (0 < now < 3000d) initialize new node timestamps cleanly.
    synth = WorkflowPredictor(depth=MAX_DEPTH, mode="ctw", sparse=True, half_life_days=14.0)
    assert synth.record([1], "Run small clock check", now_ts=120.0)
    fc_synth_neg = synth.predict([1], now_ts=-1.0)
    fc_synth_same = synth.predict([1], now_ts=120.0)
    assert fc_synth_neg.probabilities == fc_synth_same.probabilities
    assert synth._root.children[1].timestamp == 120.0

    # Advance 42 days (3 half-lives -> old weight scaled by 1/8 = 0.25).
    t_later = t0 + 42.0 * 86_400.0
    assert model.record([5, 6], prompt_new, now_ts=t_later)
    fc_later = model.predict([5, 6], now_ts=t_later)
    assert model.templates[fc_later.top[0]] == prompt_new

    # Brand-new project inherits global distribution exactly AND stays silent in footer.
    fc_global = model.predict([5, 6], now_ts=t_later)
    fc_new_proj = model.predict([5, 6], scope_id=scope_new, now_ts=t_later)
    assert all(
        math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
        for a, b in zip(fc_global.probabilities, fc_new_proj.probabilities, strict=True)
    )
    assert fc_new_proj.footer_eligible is False

    # After 2-3 local observations, project specializes above global prior.
    for i in range(3):
        assert model.record([5, 6], prompt_local, scope_id=scope_new, now_ts=t_later + i * 60.0)
    fc_spec = model.predict([5, 6], scope_id=scope_new, now_ts=t_later + 240.0)
    assert model.templates[fc_spec.top[0]] == prompt_local
    assert 0.0 <= fc_spec.raw_top3_mass <= 1.0
    assert 0.0 <= fc_spec.calibrated_top3_mass <= 1.0
    assert fc_spec.entropy_bits >= 0.0


def test_ctw_footer_calibration_gate_and_token_boundary_sanitizer() -> None:
    canary_marker = "CANARY_MARKER_WAVE13A_77"
    redactor = Redactor(secret_values=(canary_marker,))
    model = WorkflowPredictor(depth=MAX_DEPTH, mode="ctw", sparse=True, redactor=redactor.redact)
    ctx = TurnContext(last_prompt="Edit widget.py", last_tool="edit", outcome="ok")
    t0 = 1_760_000_000.0

    # Refuses prompt containing canary marker.
    assert model.observe(ctx, f"Check {canary_marker} output", now_ts=t0) is False
    assert sanitize_ctw_prompt(f"Check {canary_marker} output", redactor=redactor.redact) == ""

    # Benign prompts containing mid-word "sk-" or "asia" MUST be accepted.
    for benign in (
        "Check task-1 status",
        "Inspect disk-usage output",
        "Run flask-app tests",
        "Verify risk-score calc",
        "Review asia region config",
    ):
        assert sanitize_ctw_prompt(benign) == benign, benign

    # Real-shaped key prefixes MUST be rejected.
    canary_sk = "sk-" + "a1b2c3d4e5f6g7h8i9j0"
    canary_sts = "ASIA" + "1234567890ABCDEF"
    canary_iam = "AKIA" + "1234567890ABCDEF"
    for bad in (
        f"Use {canary_sk} now",
        f"Use {canary_sts} now",
        f"Use {canary_iam} now",
    ):
        assert sanitize_ctw_prompt(bad) == "", bad

    # Cold start stays silent in footer.
    assert model.composer_suggestions(ctx, now_ts=t0) == ()

    # Repeated deterministic transitions push raw_top3_mass & calibrated_top3_mass >= 0.75.
    target = "Run widget unit tests"
    for i in range(8):
        assert model.observe(ctx, target, now_ts=t0 + i * 30.0)

    fc = model.forecast_for_context(ctx, now_ts=t0 + 300.0)
    assert fc is not None
    assert fc.raw_top3_mass >= 0.75
    assert fc.calibrated_top3_mass >= 0.75
    assert fc.footer_eligible is True
    assert model.composer_suggestions(ctx, now_ts=t0 + 300.0) == (target,)


def test_ctw_project_boost_parity_between_predict_and_composer_suggestions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / DEFAULT_FILENAME
    store = JsonNextPromptStore(path=store_path)
    t0 = 1_760_000_000.0
    scope = derive_scope_id("scoped-parity-repo")
    ctx = TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok", scope_id=scope)
    svc = NextPromptService(store=store, clock=lambda: t0)

    assert svc.observe_turn(ctx, "Run scoped alpha suite") is True
    assert svc.observe_turn(ctx, "Run scoped alpha suite") is True

    seen_boosts: list[float] = []
    orig_score = MarkovTransitionModel.score_ctw_candidates

    def _capture_boost(self: MarkovTransitionModel, *args: object, **kwargs: object) -> object:
        boost_val = kwargs.get("project_boost")
        assert isinstance(boost_val, float)
        seen_boosts.append(boost_val)
        return orig_score(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(MarkovTransitionModel, "score_ctw_candidates", _capture_boost)
    preds = svc.predict(ctx, top_k=3)
    assert preds
    assert seen_boosts == [DEFAULT_PROJECT_BOOST]

    loaded = store.load()
    assert loaded.ctw.boost == DEFAULT_PROJECT_BOOST
    fc = loaded.ctw.forecast_for_context(ctx, now_ts=t0)
    assert fc is not None
    assert bool(svc.composer_suggestions(ctx)) is fc.footer_eligible


# ---------------------------------------------------------------------------
# 2. Store persistence: v2 checksum, CJK UTF-8 round-trip, corrupt/oversize
# ---------------------------------------------------------------------------


def test_store_v2_preserves_256_cjk_templates_without_ascii_expansion_wipe(tmp_path: Path) -> None:
    store_path = tmp_path / DEFAULT_FILENAME
    store = JsonNextPromptStore(path=store_path)
    t0 = 1_760_000_000.0
    model = MarkovTransitionModel()

    # 256 valid CJK templates (each ~64 chars) would exceed 262 KB under ensure_ascii=True
    # (\uXXXX escapes), but stay well under 262 KB under UTF-8 ensure_ascii=False.
    cjk_templates = [f"検証テスト実行{i:03d}" + ("確認" * 24) for i in range(MAX_TEMPLATES)]
    for i, tpl in enumerate(cjk_templates):
        assert sanitize_ctw_prompt(tpl) == tpl
        assert model.ctw.record([i % 16], tpl, now_ts=t0 + i)

    store.save(model)
    raw_bytes = store_path.read_bytes()
    assert len(raw_bytes) <= MAX_COMPACT_STORE_BYTES
    # Saved JSON uses raw UTF-8 CJK characters rather than \uXXXX escapes.
    assert "検証テスト実行000".encode() in raw_bytes

    reloaded = store.load()
    assert reloaded.ctw.turn_counter == MAX_TEMPLATES
    assert list(reloaded.ctw.templates) == cjk_templates


def test_store_v2_checksum_oversize_corruption_and_legacy_v1_compat(tmp_path: Path) -> None:
    canary_marker = "CANARY_MARKER_STORE_88"
    redactor = Redactor(secret_values=(canary_marker,))
    store_path = tmp_path / DEFAULT_FILENAME
    store = JsonNextPromptStore(path=store_path, redactor=redactor)
    t0 = 1_760_000_000.0
    svc = NextPromptService(store=store, redactor=redactor.redact, clock=lambda: t0)

    ctx = TurnContext(last_prompt="Edit parser.py", last_tool="edit", outcome="ok")
    for _ in range(5):
        assert svc.observe_turn(ctx, "Run parser contract tests") is True
    assert svc.observe_turn(ctx, f"Leak {canary_marker} now") is False

    raw_bytes = store_path.read_bytes()
    assert len(raw_bytes) <= MAX_COMPACT_STORE_BYTES
    assert canary_marker.encode("utf-8") not in raw_bytes
    saved = json.loads(raw_bytes.decode("utf-8"))
    assert saved["schema"] == STORE_SCHEMA_V2
    assert len(saved["check"]) == 64
    assert saved["ctw"]["schema"] == CTW_SCHEMA

    # Explicit predict still merges deterministically with slots/preview intact.
    preds = svc.predict(ctx, top_k=3)
    assert preds
    assert preds[0].prompt == "Run parser contract tests"
    assert preds[0].source == "learned"
    assert svc.composer_suggestions(ctx) == ("Run parser contract tests",)

    # Tampered v2 outer checksum resets cleanly to empty state.
    tampered = json.loads(raw_bytes.decode("utf-8"))
    tampered["turn_counter"] = 999
    store_path.write_text(json.dumps(tampered, separators=(",", ":")), encoding="utf-8")
    loaded_tampered = store.load()
    assert len(loaded_tampered) == 0
    assert loaded_tampered.ctw.turn_counter == 0

    # Duplicate-key v2 envelope resets cleanly to empty state.
    dup_text = raw_bytes.decode("utf-8").replace(
        '"turn_counter":5',
        '"turn_counter":5,"turn_counter":5',
        1,
    )
    assert dup_text != raw_bytes.decode("utf-8")
    store_path.write_text(dup_text, encoding="utf-8")
    loaded_dup = store.load()
    assert len(loaded_dup) == 0
    assert loaded_dup.ctw.turn_counter == 0

    # Oversized v2 envelope (> 262,144 bytes) resets cleanly without raising.
    oversized = json.loads(raw_bytes.decode("utf-8"))
    oversized_text = json.dumps(oversized, separators=(",", ":")) + (
        " " * (MAX_COMPACT_STORE_BYTES + 64)
    )
    store_path.write_text(oversized_text, encoding="utf-8")
    loaded_big = store.load()
    assert len(loaded_big) == 0
    assert loaded_big.ctw.turn_counter == 0

    # Redactor raising inside _safe_ctw_for_save() fails closed to empty CTW.
    class _ExplodingRedactor(Redactor):
        def redact(self, text: str) -> str:
            raise RuntimeError("boom")

    model_for_err = MarkovTransitionModel()
    model_for_err.ctw.record([1], "Run safe check", now_ts=t0)
    safe_ctw = store._safe_ctw_for_save(model_for_err, _ExplodingRedactor())
    assert safe_ctw.turn_counter == 0

    # Raw sonder.ctw.v1 snapshot loads cleanly.
    ctw_only = WorkflowPredictor()
    assert ctw_only.record([1, 2], "Run standalone CTW check", now_ts=t0)
    store_path.write_text(ctw_only.dumps(), encoding="utf-8")
    loaded_ctw = store.load()
    assert loaded_ctw.ctw.turn_counter == 1
    assert loaded_ctw.ctw.templates == ("Run standalone CTW check",)

    # Legacy v1 payload migrates gracefully on load and upgrades to v2 on save.
    legacy_v1 = {
        "schema": STORE_SCHEMA,
        "turn_counter": 3,
        "entries": [
            {
                "prev_intent": "edit",
                "outcome": "ok",
                "tool_family": "edit",
                "next_intent": "test",
                "prompt": "Run legacy v1 suite",
                "count": 3,
                "last_turn": 3,
            }
        ],
    }
    store_path.write_text(json.dumps(legacy_v1), encoding="utf-8")
    migrated = store.load()
    assert [e.prompt for e in migrated.entries()] == ["Run legacy v1 suite"]
    store.save(migrated)
    upgraded = json.loads(store_path.read_text(encoding="utf-8"))
    assert upgraded["schema"] == STORE_SCHEMA_V2


# ---------------------------------------------------------------------------
# 3. Default read-only task_status_lookup + RePromptWakeupService wiring
# ---------------------------------------------------------------------------


def _seed_sqlite_row(db_path: Path, ddl: str, insert_sql: str, params: tuple[object, ...]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(ddl)
        conn.execute(insert_sql, params)
        conn.commit()
    finally:
        conn.close()


def _update_sqlite_status(db_path: Path, table: str, row_id: str, status: str) -> None:
    sql = _UPDATE_STATUS_SQL[table]
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(sql, (status, row_id))
        conn.commit()
    finally:
        conn.close()


def test_default_task_status_lookup_sqlite_wakeup_and_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Non-existent SONDER_HOME MUST NOT be created by read-only lookup.
    missing_home = tmp_path / "never_create_this_home"
    monkeypatch.setenv("SONDER_HOME", str(missing_home))
    monkeypatch.delenv("SONDER_FLEET_DB", raising=False)
    monkeypatch.delenv("SONDER_AUTOPILOT_DB", raising=False)
    monkeypatch.delenv("SONDER_DB", raising=False)
    assert default_task_status_lookup("task-123") is None
    assert not missing_home.exists()

    home = tmp_path / "sonder_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    fleet_db = home / "fleet.db"
    autopilot_db = home / "autopilot.db"
    memory_db = home / "memory.db"
    monkeypatch.setenv("SONDER_FLEET_DB", str(fleet_db))
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(autopilot_db))
    monkeypatch.setenv("SONDER_DB", str(memory_db))

    # Missing DBs return None and MUST NOT create empty files.
    assert default_task_status_lookup("agent-missing") is None
    assert not fleet_db.exists()
    assert not autopilot_db.exists()
    assert not memory_db.exists()

    # Invalid task IDs are rejected before touching SQLite.
    assert default_task_status_lookup("-bad flag") is None
    assert default_task_status_lookup("bad id with spaces") is None

    # 1. Seed fleet_agents row (running -> completed) and verify wakeup via tick().
    _seed_sqlite_row(
        fleet_db,
        "CREATE TABLE fleet_agents (id TEXT PRIMARY KEY, status TEXT NOT NULL)",
        "INSERT INTO fleet_agents (id, status) VALUES (?, ?)",
        ("fleet-job-1", "running"),
    )
    assert default_task_status_lookup("fleet-job-1") == "running"

    # 2. Seed autopilot_runs row (running -> complete alias -> completed).
    _seed_sqlite_row(
        autopilot_db,
        "CREATE TABLE autopilot_runs (id TEXT PRIMARY KEY, status TEXT NOT NULL)",
        "INSERT INTO autopilot_runs (id, status) VALUES (?, ?)",
        ("auto-run-2", "running"),
    )
    assert default_task_status_lookup("auto-run-2") == "running"

    # 3. Seed memory.db tasks row (pending -> failed).
    _seed_sqlite_row(
        memory_db,
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL)",
        "INSERT INTO tasks (id, status) VALUES (?, ?)",
        ("task-row-3", "pending"),
    )
    assert default_task_status_lookup("task-row-3") == "pending"

    svc = RePromptWakeupService(
        workspace_root=tmp_path,
        task_status_lookup=default_task_status_lookup,
    )
    try:
        t0 = 1_760_000_000.0
        w_fleet = svc.add_task_watch("fleet-job-1", poll_interval_seconds=1.0, now=t0)
        res_mcp = run_reprompt_watch(
            {
                "action": "watch",
                "kind": "task",
                "task_id": "auto-run-2",
                "resume_prompt": "Inspect auto-run-2 outcome",
            },
            service=svc,
        )
        assert res_mcp["ok"] is True
        w_auto_id = res_mcp["watch"]["watch_id"]
        w_task = svc.add_task_watch("task-row-3", poll_interval_seconds=1.0, now=t0)

        # All active -> zero wakeups emitted.
        assert svc.tick(now=t0 + 1.0) == ()

        # Transition fleet -> completed, autopilot -> complete (alias -> completed), task -> failed.
        _update_sqlite_status(fleet_db, "fleet_agents", "fleet-job-1", "completed")
        _update_sqlite_status(autopilot_db, "autopilot_runs", "auto-run-2", " COMPLETE ")
        _update_sqlite_status(memory_db, "tasks", "task-row-3", "failed")

        emitted = svc.tick(now=t0 + 10.0)
        by_watch = {m.watch_id: m for m in emitted}
        assert set(by_watch) == {w_fleet.watch_id, w_auto_id, w_task.watch_id}
        assert by_watch[w_fleet.watch_id].event == "wait.satisfied"
        assert "completed" in by_watch[w_fleet.watch_id].summary
        assert by_watch[w_auto_id].event == "wait.satisfied"
        assert "completed" in by_watch[w_auto_id].summary
        assert by_watch[w_task.watch_id].event == "wait.satisfied"
        assert "failed" in by_watch[w_task.watch_id].summary

        # Fleet terminal states (interrupted, retried, task_drift) also wake cleanly.
        for fleet_state in ("interrupted", "retried", "task_drift"):
            _update_sqlite_status(fleet_db, "fleet_agents", "fleet-job-1", fleet_state)
            assert default_task_status_lookup("fleet-job-1") == fleet_state
            w_f = svc.add_task_watch("fleet-job-1", poll_interval_seconds=1.0, now=t0 + 20.0)
            em_f = svc.tick(now=t0 + 21.0)
            assert len(em_f) == 1
            assert em_f[0].watch_id == w_f.watch_id
            assert em_f[0].event == "wait.satisfied"
            assert fleet_state in em_f[0].summary
    finally:
        svc.close()

    # Default MCP service wires default_task_status_lookup, while explicit overrides win.
    reset_default_service_for_tests()
    try:
        default_svc = _get_default_service()
        assert default_svc._task_status_lookup is default_task_status_lookup
    finally:
        reset_default_service_for_tests()

    override_svc = RePromptWakeupService(
        workspace_root=tmp_path,
        task_status_lookup=lambda _tid: "done",
    )
    try:
        w_ovr = override_svc.add_task_watch("fleet-job-1", now=100.0)
        emitted_ovr = override_svc.tick(now=101.0)
        assert len(emitted_ovr) == 1
        assert emitted_ovr[0].watch_id == w_ovr.watch_id
        assert "done" in emitted_ovr[0].summary
    finally:
        override_svc.close()
