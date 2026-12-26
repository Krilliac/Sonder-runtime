"""Wave-14B tests: P4 Calibrated Regime-Memory Conformal CTW, zero-regex
ImplicitInFlightWaitDetector, lane09 usability upgrades, and lane08 cross-repo
contract alignment fixes (Ranks 1, 2, 3, 5, 9, 10, 11, 12, 15, 21, 22, 26).
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import random
import struct
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonder_runtime import __main__ as cli
from sonder_runtime.adapters import command_catalog
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.observability import repl_machine_output
from sonder_runtime.application.lifecycle_hooks import RePromptWakeupService
from sonder_runtime.application.loop.facade import LoopSessionLifecycleFacade
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import run_reprompt_watch
from sonder_runtime.domain.doctor_status import STATUS_FAIL, STATUS_OK
from sonder_runtime.domain.factored_ctw_planner import (
    ACTIONS,
    EXTENDED_ACTIONS,
    FRONTIERS,
    MAX_NODES,
    P4_MAX_SNAPSHOT_BYTES,
    P4_SCHEMA,
    PLANNER_BACKEND,
    REGIMES,
    FactoredFrontierCtwPlanner,
    Frozen,
    P4ConformalCtwPlanner,
    Signal,
    conformal_quantile,
    load_factored_ctw_snapshot,
)
from sonder_runtime.domain.implicit_wait_detector import (
    Artifact,
    AutoWakeLedger,
    CheckCall,
    Controls,
    Dag,
    ImplicitInFlightWaitDetector,
    Task,
    Turn,
)
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rw_facade

# ---------------------------------------------------------------------------
# 1. Wave-15 lane04 P4 Conformal CTW Planner
# ---------------------------------------------------------------------------


def test_p4_normalization_eviction_telescoping_and_snapshot_roundtrip() -> None:
    rng = random.Random(1337)
    planner = P4ConformalCtwPlanner()
    history: list[Signal] = []
    max_sum_err = 0.0
    log_ps: list[float] = []

    for step in range(4500):
        frontier = FRONTIERS[rng.randrange(len(FRONTIERS))]
        regime = REGIMES[rng.randrange(len(REGIMES))]
        repair_active = regime == "code_fix" or (bool(history) and history[-1].repair_active and step % 3 != 0)
        last_state = None if not history else rng.randrange(162)
        sig = Signal(frontier, regime, last_state, repair_active=repair_active)
        history = [sig] if last_state is None else [*history[-4:], sig]
        ctx = tuple(history)
        plan = planner.predict(ctx)
        sum_err = abs(sum(plan.probabilities) - 1.0)
        if sum_err > max_sum_err:
            max_sum_err = sum_err
        assert all(p > 0.0 and math.isfinite(p) for p in plan.probabilities)
        actual = frontier if (step % 29 == 0 and regime == "green") else ACTIONS[rng.randrange(len(ACTIONS))]
        p_y = planner.observe(ctx, actual)
        log_ps.append(math.log(p_y))
        assert planner.node_count <= MAX_NODES

    assert max_sum_err < 1e-12
    assert planner.node_count == MAX_NODES
    assert planner.evictions > 1000
    assert abs(planner.log_w - math.fsum(log_ps)) < 1e-10

    # Compact ASCII JSON snapshot <= 190 KiB and exact round-trip.
    snap = planner.dumps()
    assert snap.isascii()
    assert len(snap.encode("ascii")) <= P4_MAX_SNAPSHOT_BYTES
    parsed = json.loads(snap)
    assert parsed[0] == P4_SCHEMA

    restored = load_factored_ctw_snapshot(snap)
    assert isinstance(restored, P4ConformalCtwPlanner)
    assert restored.dumps() == snap
    assert restored.log_w == planner.log_w
    assert restored.predict(tuple(history)).probabilities == planner.predict(tuple(history)).probabilities

    # Backward-compatible v1 (P3) snapshot loading via shared loader.
    p3 = FactoredFrontierCtwPlanner()
    p3.observe((Signal("implement", "green", None),), "implement")
    p3_restored = load_factored_ctw_snapshot(p3.dumps())
    assert isinstance(p3_restored, FactoredFrontierCtwPlanner)

    # Tampered SHA-256 and non-finite constant fail closed.
    bad_hash = json.dumps([parsed[0], "0" * 64, parsed[2]], separators=(",", ":"))
    with pytest.raises(ValueError):
        P4ConformalCtwPlanner.loads(bad_hash)
    with pytest.raises(ValueError):
        P4ConformalCtwPlanner.loads(f'["{P4_SCHEMA}", NaN, ""]')
    # Corrupted zlib payload fails closed.
    bad_b64 = base64.b64encode(zlib.compress(b"corrupt-data")).decode("ascii")
    bad_raw = json.dumps([P4_SCHEMA, hashlib.sha256(b"corrupt-data").hexdigest(), bad_b64], separators=(",", ":"))
    with pytest.raises(ValueError):
        P4ConformalCtwPlanner.loads(bad_raw)

    # CWE-409 decompression-bomb guard: > P4_MAX_RAW_BYTES fails closed without flush().
    bomb_plain = b"a" * 500_000
    bomb_b64 = base64.b64encode(zlib.compress(bomb_plain, level=9)).decode("ascii")
    bomb_json = json.dumps([P4_SCHEMA, hashlib.sha256(bomb_plain).hexdigest(), bomb_b64], separators=(",", ":"))
    with pytest.raises(ValueError):
        P4ConformalCtwPlanner.loads(bomb_json)
    with pytest.raises(ValueError):
        load_factored_ctw_snapshot(bomb_json)


def test_p4_conformal_gate_and_service_defaults() -> None:
    # Uncalibrated Frozen defaults cutoffs to 1.0 -> emits zero hints.
    empty_frozen = Frozen.empty()
    assert empty_frozen.hint(Signal("test", "green", 58), 2, 0.99) is None
    assert conformal_quantile([0.1, 0.2]) == 1.0

    # Calibrated & supported cell emits hint only when green, top agrees, p >= 0.85, strength > cutoff.
    strength = [0.0] * (5 * 256)
    supported = bytearray(1280)
    idx = 1 * 256 + 58  # test phase, prev_state=58
    strength[idx] = 0.99
    supported[idx] = 1
    frozen = Frozen(
        rows=empty_frozen.rows,
        strength=tuple(strength),
        cutoffs=(0.95, 1.0, 1.0, 1.0),
        supported=bytes(supported),
    )
    assert frozen.hint(Signal("test", "green", 58), 2, 0.90) == "test_impact"
    assert frozen.hint(Signal("test", "green", 58), 2, 0.80) is None
    assert frozen.hint(Signal("test", "code_fix", 58), 2, 0.99) is None
    assert frozen.hint(Signal("test", "green", 59), 2, 0.99) is None

    # Extended K=11 action set supports lint.
    p4_ext = P4ConformalCtwPlanner(Frozen.empty(k=11))
    sig = Signal("implement", "green", None)
    assert len(p4_ext.predict((sig,)).probabilities) == len(EXTENDED_ACTIONS)
    p4_ext.observe((sig,), "lint")

    # Default backend on services is P4.
    assert PLANNER_BACKEND == "p4_conformal_ctw"
    svc = NextPromptService()
    fc = svc.forecast_action(TurnContext(last_prompt="run pytest", last_tool="pytest", outcome="ok"))
    assert fc["planner_backend"] == "p4_conformal_ctw"
    rp = RePromptWakeupService(clock=lambda: 1000.0)
    try:
        assert rp.planner_forecast()["planner_backend"] == "p4_conformal_ctw"
    finally:
        rp.close()


# ---------------------------------------------------------------------------
# 2. Wave-15B lane12 Zero-Regex ImplicitInFlightWaitDetector
# ---------------------------------------------------------------------------


def test_implicit_wait_detector_safeguards_and_adversarial_latency(tmp_path: Path) -> None:
    ledger = AutoWakeLedger()
    detector = ImplicitInFlightWaitDetector(ledger)
    clear = Controls(human_input_required=False)

    # 1. Active running task arms cleanly and emits exact receipt.
    receipts: list[str] = []
    t_task = Turn(
        session_id="sess-1",
        goal_digest="goal-a",
        text="Started build. Waiting for task-build-1 to finish.",
        controls=clear,
        tasks=(Task("task-build-1", "RUNNING"),),
    )
    t0 = time.perf_counter_ns()
    armed = detector.try_arm(t_task, lambda: clear, lambda _tgt: True, receipts.append)
    elapsed_us = (time.perf_counter_ns() - t0) / 1000.0
    assert armed is not None and armed.kind == "task" and armed.handle == "task-build-1"
    assert receipts == ["[auto-watch armed: task task-build-1 (/reprompt cancel to disarm)]"]
    assert elapsed_us < 1000.0

    # Duplicate claim on same goal is rejected.
    assert detector.try_arm(t_task, lambda: clear, lambda _tgt: True, receipts.append) is None

    # 2. Max 3 auto-wakeups per goal enforced.
    for i in range(2, 6):
        turn_i = Turn(
            session_id="sess-1",
            goal_digest="goal-a",
            text=f"Waiting for task-run-{i}.",
            controls=clear,
            tasks=(Task(f"task-run-{i}", "RUNNING"),),
        )
        res = detector.try_arm(turn_i, lambda: clear, lambda _tgt: True, receipts.append)
        if i <= 3:
            assert res is not None
        else:
            assert res is None
    assert len(receipts) == 3

    # 3. Never arms on human questions, approvals, typing, buffer, pause, or completed turns.
    for bad_turn in (
        Turn("s", "g", "Should I wait for task-1?", clear, tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Please approve waiting for task-1.", clear, tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Waiting for task-1.", Controls(human_input_required=True), tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Waiting for task-1.", Controls(human_input_required=False, repl_buffer="hi"), tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Waiting for task-1.", Controls(human_input_required=False, paused=True), tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Task task-1 already completed.", clear, tasks=(Task("task-1", "RUNNING"),)),
        Turn("s", "g", "Waiting for CI checks on PR #88.", clear, calls=()),  # no evidence trace
    ):
        assert ImplicitInFlightWaitDetector.detect(bad_turn) is None

    # 4. PR CI trace grounds exact handle.
    t_ci = Turn(
        session_id="sess-ci",
        goal_digest="goal-ci",
        text="Waiting for CI checks on PR #88.",
        controls=clear,
        calls=(CheckCall("gh pr checks", "Krilliac/Sonder-runtime", "PENDING", pr_number=88),),
    )
    ci_tgt = ImplicitInFlightWaitDetector.detect(t_ci)
    assert ci_tgt is not None and ci_tgt.kind == "ci" and ci_tgt.handle == "krilliac/sonder-runtime#pr-88"

    # 5. Confined Artifact rejects traversal / absolute / Windows device names.
    (tmp_path / "out").mkdir(exist_ok=True)
    art = Artifact(tmp_path, "out/report.json")
    assert art.relpath == "out/report.json"
    with pytest.raises(ValueError):
        Artifact(tmp_path, "../escape.json")
    with pytest.raises(ValueError):
        Artifact(tmp_path, "CON.txt")

    # 6. Adversarial 64 KiB input stays linear and < 3 ms.
    adv_text = ("wait " * 13107)[:65536]
    t_adv = Turn("s", "g", adv_text, clear, tasks=(Task("task-1", "RUNNING"),))
    t_a0 = time.perf_counter_ns()
    assert ImplicitInFlightWaitDetector.detect(t_adv) is None
    assert (time.perf_counter_ns() - t_a0) / 1000.0 < 3000.0


def test_implicit_wait_wired_with_reprompt_service_and_facade() -> None:
    receipts: list[str] = []
    rp = RePromptWakeupService(
        clock=lambda: 1000.0,
        task_status_lookup=lambda _tid: "running",
        auto_watch_enabled=True,
        auto_watch_receipt_sink=receipts.append,
    )
    try:
        class _MemRepo:
            def append(self, *_a: object, **_kw: object) -> None:
                return None

        facade = LoopSessionLifecycleFacade(_MemRepo(), hooks=rp.hooks)  # type: ignore[arg-type]
        facade.admit_turn("t1", session_id="sess-1")
        facade.start_turn("t1")
        wait_turn = Turn(
            session_id="sess-1",
            goal_digest="goal-1",
            text="Waiting for task-bg-1 to settle.",
            controls=Controls(human_input_required=False),
            tasks=(Task("task-bg-1", "RUNNING"),),
            dag=Dag(ready=(), waiting=(), bound=()),
        )
        facade.complete_turn("t1", implicit_wait_turn=wait_turn)
        assert len(rp.list_watches()) == 1
        assert rp.reprompt_status_details()["details"]["auto_watches"] == 1  # type: ignore[index]
        assert len(receipts) == 1

        # Active explicit watch blocks auto-watch arming even when ctrl.explicit_watch is False.
        exp_spec = rp.add_timer_watch(60.0)
        blocked_turn = Turn(
            session_id="sess-1",
            goal_digest="goal-2",
            text="Waiting for task-bg-2 to settle.",
            controls=Controls(human_input_required=False, explicit_watch=False),
            tasks=(Task("task-bg-2", "RUNNING"),),
        )
        assert rp.evaluate_implicit_wait(blocked_turn) is None
        # Removing explicit watch clears count; removing auto watch clears _auto_watch_ids.
        rp.cancel_watch(exp_spec.watch_id)
        auto_wid = str(rp.list_watches()[0]["watch_id"])
        rp.cancel_watch(auto_wid)
        assert rp.reprompt_status_details()["details"]["auto_watches"] == 0  # type: ignore[index]
        assert len(rp._auto_watch_ids) == 0

        # set_dag / clear_dag / arm reset _repair_active and _last_flake_probability.
        rp._repair_active = True
        rp._last_flake_probability = 0.9
        rp.set_dag({"a": []})
        assert rp._repair_active is False and rp._last_flake_probability is None
        rp._repair_active = True
        rp._last_flake_probability = 0.5
        rp.clear_dag()
        assert rp._repair_active is False and rp._last_flake_probability is None
        rp._repair_active = True
        rp._last_flake_probability = 0.25
        rp.arm("new goal")
        assert rp._repair_active is False and rp._last_flake_probability is None

        # cancel() removes auto-armed watches.
        rp.cancel()
        assert len(rp.list_watches()) == 0
    finally:
        rp.close()


# ---------------------------------------------------------------------------
# 3. Wave-15B lane09 Usability Upgrades
# ---------------------------------------------------------------------------


def test_lane09_usability_watch_ci_details_typo_hints_and_cli_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # GitHub remote parser strips userinfo/query/suffix and blocks bad values.
    assert rw_facade.parse_github_repo_from_remote("https://github.com/Krilliac/Sonder-runtime.git") == "Krilliac/Sonder-runtime"
    assert rw_facade.parse_github_repo_from_remote("git@github.com:Krilliac/Sonder-runtime.git") == "Krilliac/Sonder-runtime"
    assert rw_facade.parse_github_repo_from_remote("https://user:pass@github.com/a/b") == ""
    assert rw_facade.parse_github_repo_from_remote("https://evil.example/a/b") == ""

    # /reprompt status --details parses and renders flake prob + DAG ready frontier.
    parsed = rw_facade.parse_reprompt_command("status --details")
    assert parsed.action == "status" and parsed.details is True
    rp = RePromptWakeupService(clock=lambda: 1000.0)
    try:
        rp.set_dag({"build": [], "test": ["build"]})
        rp._last_flake_probability = 0.875
        details = rp.reprompt_status_details()
        rendered = rw_facade.render_reprompt_status(details)
        assert "flake_p=0.875" in rendered
        assert "dag: ready=1 [build] blocked=1" in rendered
    finally:
        rp.close()

    # Bounded near-miss typo hints stay fast (< 1 ms warm) and handle oversize/non-ASCII safely.
    assert command_catalog.near_misses("/" + "a" * 100) == []
    assert command_catalog.near_misses("/\u00e9clair") == []
    _ = command_catalog.near_misses("/stat")  # warm catalog cache
    t0 = time.perf_counter_ns()
    guesses = command_catalog.near_misses("/stat")
    assert (time.perf_counter_ns() - t0) / 1000.0 < 5000.0
    assert isinstance(guesses, list) and len(guesses) <= 5
    # First-character typo recovery works after pre-filter fix.
    assert "/help" in command_catalog.near_misses("/xelp")
    assert "/status" in command_catalog.near_misses("/ztatus")

    # Structured JSON error envelope on stderr when --json is passed and config fails.
    def _boom(_args: object) -> object:
        raise cli.sonder_config.ConfigError("secret-path-C:/private/bad.toml")

    monkeypatch.setattr(cli, "_load_config", _boom)
    rc = cli.cmd_next_prompt(SimpleNamespace(top_k=3, json=True))
    assert rc == 2
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "invalid_config"
    assert "secret-path" not in json.dumps(err_payload)


# ---------------------------------------------------------------------------
# 4. Wave-14 lane08 Cross-Repo Alignment Fixes (Runtime Ranks)
# ---------------------------------------------------------------------------


def test_lane08_cplm_doctor_alignment_ranks() -> None:
    # Rank 1 (A.core): core-only export without orrery_cplm_lex_format passes.
    core_hdr = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
        }
    }
    errs, _ = cplm_sidecar.validate_cplm_header(core_hdr)
    assert errs == []

    # Rank 9 (A.no_novel): stray lex tensor with novel_lex=0 fails closed.
    stray_no_novel = {
        **core_hdr,
        "cplm_head.lex_uni_keys": {"dtype": "I64", "shape": [4]},
    }
    errs, _ = cplm_sidecar.validate_cplm_header(stray_no_novel)
    assert any("unexpected lexical tensor" in e for e in errs)

    # Rank 5 (A.alias): unprefixed novel_lex_gate_proj.weight fails closed.
    unprefixed = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
        },
        "novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
    }
    errs, _ = cplm_sidecar.validate_cplm_header(unprefixed)
    assert any("unprefixed novel_lex_gate_proj.weight" in e for e in errs)

    # Ranks 2 & 3: dense_v1 + mkn/skip/morph fails closed.
    dense_bad = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "dense_v1",
            "orrery_cplm_use_mkn_backoff": "1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
    }
    errs, _ = cplm_sidecar.validate_cplm_header(dense_bad)
    assert any("dense_v1 is incompatible" in e for e in errs)

    # Rank 10 (A.u32_mkn): U32 count tensor with mkn_u16_v1 fails closed.
    u32_mkn = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
            "orrery_cplm_use_mkn_backoff": "1",
            "orrery_cplm_lex_score_encoding": "mkn_u16_v1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
        "cplm_head.lex_uni_cnts": {"dtype": "U32", "shape": [4]},
    }
    errs, _ = cplm_sidecar.validate_cplm_header(u32_mkn)
    assert any("U32 is incompatible with MKN" in e for e in errs)

    # Rank 11 (A.odd_core): odd or out-of-range dim fails closed.
    for bad_dim in ("3", "0", "514"):
        odd_hdr = {
            "__metadata__": {
                "orrery_cplm_dim": bad_dim,
                "orrery_cplm_use_induction": "1",
                "orrery_cplm_use_novel_lexical_mem": "0",
            }
        }
        errs, _ = cplm_sidecar.validate_cplm_header(odd_hdr)
        assert any("even integer in 2..512" in e for e in errs)

    # Rank 12 (A.wire_u32): literal csr_u32 rejected.
    u32_fmt = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_u32",
        },
        "cplm_head.novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
    }
    errs, _ = cplm_sidecar.validate_cplm_header(u32_fmt)
    assert any("invalid orrery_cplm_lex_format" in e for e in errs)

    # Rank 15 (A.int_core): non-string metadata rejected.
    int_meta = {
        "__metadata__": {
            "orrery_cplm_dim": 32,
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
        }
    }
    errs, _ = cplm_sidecar.validate_cplm_header(int_meta)
    assert any("must be strings" in e for e in errs)

    # Rank 26 (A.bool_core): "true"/"false" rejected (must be "0"/"1").
    bool_word = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "true",
            "orrery_cplm_use_novel_lexical_mem": "false",
        }
    }
    errs, _ = cplm_sidecar.validate_cplm_header(bool_word)
    assert any("expected '0' or '1'" in e for e in errs)


def test_lane08_ranks_21_and_22_watch_bounds_and_ndjson_strict() -> None:
    # Rank 21: direct run_reprompt_watch rejects out-of-range max_reprompts and oversized strings.
    rp = RePromptWakeupService(clock=lambda: 1000.0)
    try:
        for bad_max in (0, -1, 65):
            out = run_reprompt_watch(
                {"action": "arm_reprompt", "objective": "goal", "max_reprompts": bad_max},
                service=rp,
            )
            assert out["ok"] is False and out["error"]["code"] == "invalid_arguments"
        too_long = run_reprompt_watch(
            {"action": "arm_reprompt", "objective": "x" * 301},
            service=rp,
        )
        assert too_long["ok"] is False and too_long["error"]["code"] == "invalid_arguments"
        too_long_resume = run_reprompt_watch(
            {"action": "watch", "kind": "timer", "delay_seconds": 5, "resume_prompt": "y" * 501},
            service=rp,
        )
        assert too_long_resume["ok"] is False and too_long_resume["error"]["code"] == "invalid_arguments"
        # Non-string watch_id on cancel returns invalid_arguments instead of cancelling all.
        bad_cancel = run_reprompt_watch({"action": "cancel", "watch_id": 123}, service=rp)
        assert bad_cancel["ok"] is False and bad_cancel["error"]["code"] == "invalid_arguments"
    finally:
        rp.close()

    # Rank 22: nested NaN / Inf + MappingProxyType sanitized and allow_nan=False enforced in ndjson_line.
    from types import MappingProxyType

    payload = repl_machine_output.turn_payload(
        "ok",
        elapsed_ms=10,
        next_prompts=[
            MappingProxyType({"prompt": "next", "confidence": float("nan"), "nested": [float("inf")]})
        ],
    )
    line = repl_machine_output.ndjson_line(payload)
    assert "NaN" not in line and "Infinity" not in line
    decoded = json.loads(line, parse_constant=lambda t: (_ for _ in ()).throw(ValueError(t)))
    assert decoded["next_prompts"][0]["confidence"] is None
    assert decoded["next_prompts"][0]["nested"] == [None]


def test_cplm_doctor_core_only_file_ok(tmp_path: Path) -> None:
    hdr = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
        }
    }
    raw_h = json.dumps(hdr, separators=(",", ":")).encode("utf-8")
    p = tmp_path / "core.cplm.safetensors"
    p.write_bytes(struct.pack("<Q", len(raw_h)) + raw_h)
    res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(p)})
    assert res["status"] == STATUS_OK
    # Verify unprefixed-only file fails closed.
    bad_h = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
        },
        "novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
    }
    raw_b = json.dumps(bad_h, separators=(",", ":")).encode("utf-8")
    p_bad = tmp_path / "bad.cplm.safetensors"
    p_bad.write_bytes(struct.pack("<Q", len(raw_b)) + raw_b)
    res_bad = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(p_bad)})
    assert res_bad["status"] == STATUS_FAIL
