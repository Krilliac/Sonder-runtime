"""Wave-14A tests: P3 Factored Frontier-Bayes CTW planner, rans_v1 CPLM doctor,
and Wave-13 lane01 diagnostic orphan seams (Ranks 1, 5, 7, 11, 12).
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import mmap
import random
import struct
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import sonder_runtime.adapters.embeddings as embeddings
import sonder_runtime.adapters.learning_health as learning_health
from runtime import server
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    STATUS_KEYS,
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.observability.trace_buffer import (
    _TURN_TRACES,
    _capture_turn,
    _format_trace,
    format_recall_summary_line,
    sanitize_embed_fallback_reason,
    sanitize_recall_summary,
)
from sonder_runtime.adapters.recall import RecallPage
from sonder_runtime.application.lifecycle_hooks import RePromptWakeupService
from sonder_runtime.application.observability.ecosystem_status import build_ecosystem_status
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.next_prompt_agent_tools import run_next_prompt
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import run_reprompt_watch
from sonder_runtime.domain.ctw_next_prompt import WorkflowPredictor
from sonder_runtime.domain.doctor_status import STATUS_FAIL, STATUS_OK
from sonder_runtime.domain.factored_ctw_planner import (
    ACTIONS,
    FACTORED_CTW_SCHEMA,
    FRONTIERS,
    MAX_NODES,
    MAX_SNAPSHOT_BYTES,
    MIN_TRIALS,
    PLANNER_BACKEND,
    PROMPTS,
    REGIMES,
    FactoredFrontierCtwPlanner,
    Signal,
    forecast_summary,
)
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rw_facade

# ---------------------------------------------------------------------------
# 1. P3 Factored Frontier-Bayes Joint CTW Planner
# ---------------------------------------------------------------------------


def test_p3_convex_normalization_and_telescoping_under_eviction() -> None:
    rng = random.Random(1337)
    planner = FactoredFrontierCtwPlanner()
    history: list[Signal] = []
    max_sum_err = 0.0
    total_log_p = 0.0
    log_ps: list[float] = []

    for step in range(4500):
        frontier = FRONTIERS[rng.randrange(len(FRONTIERS))]
        regime = REGIMES[rng.randrange(len(REGIMES))]
        last_state = None if not history else rng.randrange(162)
        if history and last_state is None:
            last_state = 0
        sig = Signal(frontier, regime, last_state)
        if last_state is None:
            history = [sig]
        else:
            history = [*history[-4:], sig]
        ctx = tuple(history)
        plan = planner.predict(ctx)
        sum_err = abs(sum(plan.probabilities) - 1.0)
        if sum_err > max_sum_err:
            max_sum_err = sum_err
        assert all(p > 0.0 and math.isfinite(p) for p in plan.probabilities)
        # Revisit older patterns occasionally while triggering heavy LRU leaf eviction.
        if step % 37 == 0:
            actual = frontier if regime == "green" else "diagnose"
        else:
            actual = ACTIONS[rng.randrange(len(ACTIONS))]
        p_y = planner.observe(ctx, actual)
        log_ps.append(math.log(p_y))
        assert planner.node_count <= MAX_NODES

    total_log_p = math.fsum(log_ps)
    assert max_sum_err < 1e-12
    assert planner.node_count == MAX_NODES
    assert planner.evictions > 1000
    assert abs(planner.log_w - total_log_p) < 1e-11


def test_p3_snapshot_roundtrip_size_bound_and_tamper_rejection() -> None:
    rng = random.Random(2027)
    planner = FactoredFrontierCtwPlanner()
    history: list[Signal] = []
    for step in range(3200):
        sig = Signal(
            FRONTIERS[step % len(FRONTIERS)],
            REGIMES[(step // 3) % len(REGIMES)],
            None if step == 0 else rng.randrange(162),
        )
        history = [sig] if sig.last_state is None else [*history[-4:], sig]
        planner.observe(tuple(history), ACTIONS[rng.randrange(len(ACTIONS))])

    assert planner.node_count == MAX_NODES
    raw = planner.dumps()
    assert raw.isascii()
    assert len(raw.encode("ascii")) <= MAX_SNAPSHOT_BYTES
    parsed = json.loads(raw)
    assert parsed[0] == FACTORED_CTW_SCHEMA

    restored = FactoredFrontierCtwPlanner.loads(raw)
    assert restored.dumps() == raw
    assert restored.node_count == planner.node_count
    assert restored.evictions == planner.evictions
    assert restored.log_w == planner.log_w

    probe_ctx = tuple(history)
    assert restored.predict(probe_ctx).probabilities == planner.predict(probe_ctx).probabilities

    # Tampered SHA-256 fails closed.
    bad_hash = json.dumps([parsed[0], "0" * 64, parsed[2]], separators=(",", ":"))
    with pytest.raises(ValueError):
        FactoredFrontierCtwPlanner.loads(bad_hash)

    # Wrong schema fails closed.
    bad_schema = json.dumps(["sonder.wrong.v1", parsed[1], parsed[2]], separators=(",", ":"))
    with pytest.raises(ValueError):
        FactoredFrontierCtwPlanner.loads(bad_schema)

    # Corrupted base64 payload fails closed.
    corrupted = bytearray(base64.b64decode(parsed[2]))
    corrupted[-1] ^= 0xFF
    bad_body = json.dumps(
        [
            parsed[0],
            hashlib.sha256(corrupted).hexdigest(),
            base64.b64encode(corrupted).decode("ascii"),
        ],
        separators=(",", ":"),
    )
    with pytest.raises(ValueError):
        FactoredFrontierCtwPlanner.loads(bad_body)

    # Non-finite constant fails closed.
    with pytest.raises(ValueError):
        FactoredFrontierCtwPlanner.loads(f'["{FACTORED_CTW_SCHEMA}", NaN, ""]')

    # Oversized payload fails closed.
    with pytest.raises(ValueError):
        FactoredFrontierCtwPlanner.loads("x" * (MAX_SNAPSHOT_BYTES + 1))


def test_p3_hint_policy_cold_abstention_activation_and_shutdown() -> None:
    planner = FactoredFrontierCtwPlanner()
    sig = Signal("test", "green", None)
    cold_plan = planner.predict((sig,))
    assert planner.is_cold
    assert cold_plan.prefetch is None
    assert forecast_summary(cold_plan, signal=sig, cold=planner.is_cold)["prefetch_hint"] is None

    # Train enough clean hits to pass MIN_TRIALS=64 and Wilson lower bound >= 0.92.
    ctx = (sig,)
    for _ in range(MIN_TRIALS + 20):
        planner.observe(ctx, "test")
    warm_plan = planner.predict(ctx)
    assert not planner.is_cold
    assert warm_plan.prefetch == "test_impact"

    # Inject errors until Wilson lower bound drops below 0.92 -> policy stops hinting.
    for _ in range(15):
        planner.observe(ctx, "diagnose")
    degraded_plan = planner.predict(ctx)
    assert degraded_plan.prefetch is None


def test_p3_paired_accuracy_win_over_p1_and_latency_budget() -> None:
    rng = random.Random(42)
    p3 = FactoredFrontierCtwPlanner()
    p1 = WorkflowPredictor(
        PROMPTS[: len(ACTIONS)],
        alphabet_size=len(ACTIONS),
        depth=5,
        mode="ctw",
        sparse=True,
        concentration=1.0,
        half_life_days=None,
        project_boost=1.0,
    )

    p3_hits = 0
    p1_hits = 0
    p1_hist: list[int] = []
    p3_hist: list[Signal] = []
    timings_ns: list[int] = []
    turns = 600

    for idx in range(turns):
        # Structured workflow: frontier ready kind & CI regime strongly guide next action.
        if idx % 20 == 0:
            frontier, regime, target = "ci_watch", "flake_rerun", "rerun"
        elif idx % 20 == 5:
            frontier, regime, target = "ci_watch", "code_fix", "diagnose"
        else:
            step = idx % 5
            frontier = FRONTIERS[step]
            regime = "green"
            target = frontier
            if rng.random() < 0.08:
                target = "inspect"
        state = None if not p3_hist else (FRONTIERS.index(p3_hist[-1].frontier) * 4 + 1)
        sig = Signal(frontier, regime, state)
        p3_hist = [sig] if state is None else [*p3_hist[-4:], sig]
        ctx3 = tuple(p3_hist)

        t0 = time.perf_counter_ns()
        plan3 = p3.predict(ctx3)
        timings_ns.append(time.perf_counter_ns() - t0)
        if ACTIONS[plan3.top[0]] == target:
            p3_hits += 1

        f1 = p1.predict(p1_hist)
        if f1.top and f1.top[0] == ACTIONS.index(target):
            p1_hits += 1

        p3.observe(ctx3, target)
        p1.record(p1_hist, PROMPTS[ACTIONS.index(target)])
        p1_hist = [*p1_hist[-4:], state if state is not None else 0]

    assert p3_hits > p1_hits
    assert (p3_hits / turns) > 0.80
    timings_ns.sort()
    p50_us = timings_ns[len(timings_ns) // 2] / 1000.0
    assert p50_us < 50.0, f"P3 predict p50 too slow: {p50_us:.2f} us"


def test_p3_wired_into_services_facades_and_mcp_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = NextPromptService()
    ctx = TurnContext(last_prompt="run pytest suite", last_tool="pytest", outcome="ok")
    fc = svc.forecast_action(ctx)
    assert fc["planner_backend"] == PLANNER_BACKEND
    assert fc["frontier"] == "test"
    assert fc["regime"] == "green"
    assert fc["prefetch_hint"] is None  # cold abstention
    probs = fc["probabilities"]
    assert isinstance(probs, dict) and abs(sum(probs.values()) - 1.0) < 1e-4

    # Pending CI action degrades gracefully to green frontier for read-only display.
    fc_pending = svc.forecast_action(ctx, ci_action="wait_matrix_settle")
    assert fc_pending["regime"] == "green"

    preds = svc.predict(ctx, top_k=2)
    text_out = next_facade.render_predictions(preds, forecast=fc)
    assert f"planner [{PLANNER_BACKEND}]:" in text_out
    json_out = json.loads(next_facade.render_predictions(preds, as_json=True, forecast=fc))
    assert json_out["planner_backend"] == PLANNER_BACKEND
    assert "action_forecast" in json_out
    assert json_out["prefetch_hint"] is None

    # RePromptWakeupService with SubgoalDag exposes live frontier kind and planner backend.
    rp = RePromptWakeupService(clock=lambda: 1000.0)
    try:
        rp.set_dag({"run_tests": [], "review_diff": ["run_tests"]})
        status = rp.reprompt_status()
        assert status["planner"]["planner_backend"] == PLANNER_BACKEND  # type: ignore[index]
        assert status["planner"]["frontier"] == "test"  # type: ignore[index]
        rendered_rp = rw_facade.render_reprompt_status(status)
        assert f"planner: {PLANNER_BACKEND}" in rendered_rp

        mcp_rp = run_reprompt_watch({"action": "status"}, service=rp)
        assert mcp_rp["ok"] is True
        assert mcp_rp["planner_backend"] == PLANNER_BACKEND
        assert mcp_rp["prefetch_hint"] is None
    finally:
        rp.close()

    # next_prompt MCP tool exposes planner_backend, action_forecast, prefetch_hint.
    monkeypatch.setattr(
        "sonder_runtime.bootstrap.next_prompt_agent_tools.load_config_or_none",
        lambda: None,
    )
    mcp_np = run_next_prompt({"last_prompt": "run pytest", "last_tool": "pytest", "outcome": "ok"})
    assert mcp_np["ok"] is True
    assert mcp_np["planner_backend"] == PLANNER_BACKEND
    assert isinstance(mcp_np["action_forecast"], dict)
    assert mcp_np["prefetch_hint"] is None


# ---------------------------------------------------------------------------
# 2. sonder doctor CPLM Sidecar Validator: rans_v1 (OCSR14\x00\x01)
# ---------------------------------------------------------------------------


def _ocsr14_raw_bytes(
    *,
    bi_rows: int = 1,
    bi_nnz: int = 1,
    skip_rows: int = 1,
    skip_nnz: int = 1,
    uni_rows: int = 1,
    uni_nnz: int = 1,
    stems: int = 1,
    members: int = 1,
) -> int:
    vocab = cplm_sidecar.RANS_V1_VOCAB_SIZE
    return (
        2 * (stems + 1 + members + vocab)
        + 8 * (vocab + 1)
        + (6 * bi_rows + 4 * bi_nnz + 4)
        + (6 * skip_rows + 4 * skip_nnz + 4)
        + (6 * uni_rows + 4 * uni_nnz + 4)
    )


def _ocsr14_header_blob(
    *,
    magic: bytes = cplm_sidecar.RANS_V1_MAGIC,
    raw_flags: int = cplm_sidecar.RANS_V1_MODE_ANS,
    tokenizer_sha: bytes = b"\xdd" * 32,
    payload_sha: bytes = b"\xaa" * 32,
    extra: bytes = b"\x00" * 16,
) -> bytes:
    return (
        struct.pack(
            "<8s9I32s32s",
            magic,
            raw_flags,
            1,
            1,
            1,
            1,
            1,
            1,
            1,
            1,
            tokenizer_sha,
            payload_sha,
        )
        + extra
    )


def _write_rans_sidecar(
    path: Path,
    *,
    magic: bytes = cplm_sidecar.RANS_V1_MAGIC,
    blob_payload: bytes | None = None,
    raw_bytes: str | int | None = None,
    payload_sha: str | None = None,
    receipt_sha: str | None = "b" * 64,
    dtype: str = "U8",
    shape: list[int] | None = None,
    omit_blob: bool = False,
    data_offsets_override: list[int] | None = None,
) -> Path:
    hdr_payload_sha = bytes.fromhex(payload_sha) if (payload_sha is not None and len(payload_sha) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in payload_sha)) else b"\xaa" * 32
    body_blob = _ocsr14_header_blob(magic=magic, payload_sha=hdr_payload_sha) if blob_payload is None else blob_payload
    if raw_bytes is None:
        raw_bytes = _ocsr14_raw_bytes()
    if payload_sha is None:
        payload_sha = hdr_payload_sha.hex()
    meta: dict[str, object] = {
        "orrery_cplm_dim": "256",
        "orrery_cplm_use_induction": "1",
        "orrery_cplm_use_novel_lexical_mem": "1",
        "orrery_cplm_lex_format": "rans_v1",
        "orrery_cplm_use_dirichlet_backoff": "1",
        "orrery_cplm_lex_rans_raw_bytes": str(raw_bytes),
        "orrery_cplm_lex_rans_payload_sha256": payload_sha,
    }
    if receipt_sha is not None:
        meta["orrery_cplm_lex_receipt_sha256"] = receipt_sha

    gate_bytes = b"\x00" * (4 * 16)
    header: dict[str, object] = {
        "__metadata__": meta,
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": [1, 16],
            "data_offsets": [0, len(gate_bytes)],
        },
    }
    if not omit_blob:
        blob_shape = [len(body_blob)] if shape is None else shape
        offsets = (
            [len(gate_bytes), len(gate_bytes) + len(body_blob)]
            if data_offsets_override is None
            else data_offsets_override
        )
        header[cplm_sidecar.RANS_V1_TENSOR_NAME] = {
            "dtype": dtype,
            "shape": blob_shape,
            "data_offsets": offsets,
        }
    raw_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(raw_header)) + raw_header + gate_bytes + body_blob)
    return path


def test_cplm_doctor_rans_v1_valid_and_zero_mmap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_mmap(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("mmap must never be used by cplm_sidecar")

    monkeypatch.setattr(mmap, "mmap", _forbid_mmap)
    sidecar = _write_rans_sidecar(tmp_path / "model.cplm.safetensors")
    res = cplm_sidecar.check_cplm_sidecar(
        env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)},
    )
    assert res["status"] == STATUS_OK
    assert "lex=rans_v1" in res["detail"]
    assert "rans_magic_ok=True" in res["detail"]
    assert "receipt=True" in res["detail"]

    # Optional receipt SHA-256 may be omitted.
    no_receipt = _write_rans_sidecar(tmp_path / "no_receipt.cplm.safetensors", receipt_sha=None)
    res_nr = cplm_sidecar.check_cplm_sidecar(
        env={cplm_sidecar.ENV_CPLM_SIDECAR: str(no_receipt)},
    )
    assert res_nr["status"] == STATUS_OK
    assert "receipt=False" in res_nr["detail"]


def test_cplm_doctor_rans_v1_rejects_bad_magic_and_schema(tmp_path: Path) -> None:
    cases = [
        ("bad_magic", {"magic": b"BADMAG\x00\x01"}, "magic mismatch"),
        ("missing_blob", {"omit_blob": True}, "missing cplm_head.lex_rans_v1_blob"),
        ("wrong_dtype", {"dtype": "F32"}, "dtype must be U8"),
        ("wrong_rank", {"shape": [4, 8]}, "shape must be 1D"),
        ("oversize_raw", {"raw_bytes": cplm_sidecar.MAX_RANS_BLOB_BYTES + 1}, "raw_bytes"),
        ("zero_raw", {"raw_bytes": 0}, "raw_bytes"),
        ("bad_payload_sha", {"payload_sha": "not-hex"}, "payload_sha256"),
        ("bad_receipt_sha", {"receipt_sha": "xyz"}, "receipt_sha256"),
        ("truncated_offsets", {"data_offsets_override": [64, 9999]}, "exceed file size"),
    ]
    for name, kwargs, needle in cases:
        sidecar = _write_rans_sidecar(tmp_path / f"{name}.cplm.safetensors", **kwargs)
        res = cplm_sidecar.check_cplm_sidecar(
            env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)},
        )
        assert res["status"] == STATUS_FAIL, f"{name}: expected FAIL, got {res}"
        assert needle in res["detail"], f"{name}: expected {needle!r} in {res['detail']!r}"


def test_cplm_doctor_gate_widths_prefixed_and_stray_rans_tensors(tmp_path: Path) -> None:
    # Exact Orrery widths with prefixed cplm_head.novel_lex_gate_proj.weight.
    width_cases = (
        ("w14", {"orrery_cplm_use_dirichlet_backoff": "0"}, 14),
        ("w16", {"orrery_cplm_use_dirichlet_backoff": "1"}, 16),
        (
            "w18_dir_skip",
            {"orrery_cplm_use_dirichlet_backoff": "1", "orrery_cplm_use_skip_bigram": "1"},
            18,
        ),
        (
            "w18_rich",
            {"orrery_cplm_use_dirichlet_backoff": "0", "orrery_cplm_use_rich_lex_gate": "1"},
            18,
        ),
        (
            "w21",
            {
                "orrery_cplm_use_uncertainty_gate": "1",
                "orrery_cplm_use_dirichlet_backoff": "0",
                "orrery_cplm_use_mkn_backoff": "1",
                "orrery_cplm_use_skip_bigram": "1",
                "orrery_cplm_use_rich_lex_gate": "1",
            },
            21,
        ),
    )
    for label, extra_meta, width in width_cases:
        body_blob = _ocsr14_header_blob(tokenizer_sha=b"\xdd" * 32, payload_sha=b"\xaa" * 32)
        gate_bytes = b"\x00" * (4 * width)
        meta: dict[str, str] = {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "rans_v1",
            "orrery_cplm_lex_rans_raw_bytes": str(_ocsr14_raw_bytes()),
            "orrery_cplm_lex_rans_payload_sha256": "a" * 64,
            "orrery_cplm_lex_rans_blob_sha256": "c" * 64,
            "orrery_cplm_lex_rans_tokenizer_sha256": "d" * 64,
            "orrery_cplm_lex_content_sha256": "e" * 64,
            **extra_meta,
        }
        header: dict[str, object] = {
            "__metadata__": meta,
            "cplm_head.novel_lex_gate_proj.weight": {
                "dtype": "F32",
                "shape": [1, width],
                "data_offsets": [0, len(gate_bytes)],
            },
            cplm_sidecar.RANS_V1_TENSOR_NAME: {
                "dtype": "U8",
                "shape": [len(body_blob)],
                "data_offsets": [len(gate_bytes), len(gate_bytes) + len(body_blob)],
            },
        }
        raw_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
        sidecar = tmp_path / f"{label}.cplm.safetensors"
        sidecar.write_bytes(struct.pack("<Q", len(raw_header)) + raw_header + gate_bytes + body_blob)
        res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
        assert res["status"] == STATUS_OK, f"{label}: {res}"

    # Mutual exclusion: dirichlet + mkn both true fails closed.
    bad_mutex = {
        "__metadata__": {
            "orrery_cplm_dim": "32",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
            "orrery_cplm_use_dirichlet_backoff": "1",
            "orrery_cplm_use_mkn_backoff": "1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 16]},
    }
    mutex_errs, _ = cplm_sidecar.validate_cplm_header(bad_mutex)
    assert any("mutually exclusive" in e for e in mutex_errs)

    # Stray csr_v1 / morph_members tensor inside a rans_v1 sidecar fails closed.
    for stray in ("cplm_head.lex_uni_keys", "lex_bi_ids", "cplm_head.morph_members"):
        stray_hdr = {
            "__metadata__": {
                "orrery_cplm_dim": "32",
                "orrery_cplm_use_induction": "1",
                "orrery_cplm_use_novel_lexical_mem": "1",
                "orrery_cplm_lex_format": "rans_v1",
                "orrery_cplm_lex_rans_raw_bytes": "128",
                "orrery_cplm_lex_rans_payload_sha256": "a" * 64,
            },
            "cplm_head.novel_lex_gate_proj.weight": {"dtype": "F32", "shape": [1, 14]},
            cplm_sidecar.RANS_V1_TENSOR_NAME: {
                "dtype": "U8",
                "shape": [32],
                "data_offsets": [0, 32],
            },
            stray: {"dtype": "U8", "shape": [4], "data_offsets": [32, 36]},
        }
        stray_errs, _ = cplm_sidecar.validate_cplm_header(stray_hdr)
        assert any("unexpected lexical/packed-stem tensor" in e for e in stray_errs), f"{stray}: {stray_errs}"

    # Oversize numeric metadata string (> 32 digits) rejected without ValueError DoS.
    assert cplm_sidecar._parse_positive_int_meta("9" * 5000) is None
    # Non-ASCII hex rejected.
    assert not cplm_sidecar._is_sha256_hex("a" * 63 + "\u00e0")


def test_reprompt_clears_ci_regime_on_green_settlement_with_triage_dict() -> None:
    now_ref = [1000.0]
    passed_payload = json.dumps([
        {
            "databaseId": 10,
            "headSha": "abcdef1234567",
            "workflowName": "CI",
            "status": "completed",
            "conclusion": "success",
            "attempt": 1,
            "jobs": [{"databaseId": 101, "name": "test", "conclusion": "success"}],
        }
    ])
    svc = RePromptWakeupService(
        clock=lambda: now_ref[0],
        ci_runner=lambda _r, _b, _l: passed_payload,
    )
    try:
        svc.set_dag({"ci_step": []})
        svc.add_ci_watch(
            repo="owner/repo",
            branch="main",
            head_sha="abcdef1234567",
            subgoal_id="ci_step",
        )
        # Simulate prior failure regime before green watch settles.
        svc._last_ci_action = "wake_for_code_fix"
        svc._last_retry_used = True
        now_ref[0] = 1010.0
        # Exercise the exact branch where triage_info is non-None without a failure action
        # while dag_successful is True (green settlement).
        import sonder_runtime.application.lifecycle_hooks.reprompt_service as rp_mod

        orig_parse = rp_mod.parse_matrix
        orig_classify = rp_mod.classify
        try:
            rp_mod.parse_matrix = lambda *a, **kw: SimpleNamespace(
                status="cancelled",
                total=1,
                failures=(),
                head="abcdef1234567",
            )
            rp_mod.classify = lambda m, history=None, retry_used=False: SimpleNamespace(
                action=None,
                as_dict=lambda: {"recommended_action": None, "advice": ""},
            )
            emitted = svc.tick(now=1010.0)
        finally:
            rp_mod.parse_matrix = orig_parse
            rp_mod.classify = orig_classify
        assert len(emitted) == 1
        assert emitted[0].triage == {"recommended_action": None, "advice": ""}
        assert svc._last_ci_action is None
        assert svc._last_retry_used is False
        assert svc.planner_forecast()["regime"] == "green"
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 3. Wave-13 lane01 Orphan Seams (Ranks 1, 5, 7, 11, 12)
# ---------------------------------------------------------------------------


def test_lane01_rank1_and_rank5_recall_page_and_embed_result_in_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sanity-check allowlist sanitizers drop unknown values, cursors, and secrets.
    sanitized_recall = sanitize_recall_summary({
        "incomplete": True,
        "termination": "row_limit",
        "candidates_examined": 200,
        "candidates_scored": 42,
        "degradation_reasons": [
            "embedding_unavailable_lexical_fallback",
            "secret_leak_reason",
            "candidate_enumeration_row_limit",
        ],
        "next_cursor": "SHOULD_NOT_APPEAR",
        "items": ["SECRET ITEM TEXT"],
    })
    assert sanitized_recall == {
        "incomplete": True,
        "termination": "row_limit",
        "candidates_examined": 200,
        "candidates_scored": 42,
        "degradation_reasons": [
            "embedding_unavailable_lexical_fallback",
            "candidate_enumeration_row_limit",
        ],
    }
    assert "SECRET" not in format_recall_summary_line(sanitized_recall)
    assert sanitize_embed_fallback_reason("embed_endpoint_unavailable_local_cpu") == "embed_endpoint_unavailable_local_cpu"
    assert sanitize_embed_fallback_reason("http://secret-host:11434") == ""

    recall_calls: list[dict[str, Any]] = []
    embed_calls: list[str] = []
    passed_recalls: list[Any] = []

    fake_page = RecallPage(
        results=("prior turn summary",),
        incomplete=True,
        next_cursor="OPAQUE-CURSOR-123",
        termination="row_limit",
        candidates_examined=120,
        candidates_scored=15,
        degradation_reasons=("embedding_unavailable_lexical_fallback", "unknown_reason"),
    )

    class _FakeRecall:
        def retrieve_page(self, conn: Any, prompt: str, **kwargs: Any) -> RecallPage:
            recall_calls.append({"prompt": prompt, **kwargs})
            return fake_page

    def _fake_embed_result(prompt: str, **_kwargs: Any) -> dict[str, Any]:
        embed_calls.append(prompt)
        return {
            "vector": [0.1, 0.2],
            "model": "test-embed",
            "revision": "r1",
            "dimension": 2,
            "fallback_reason": "embed_endpoint_unavailable_local_cpu",
        }

    def _fake_run_traced(*_args: Any, **kwargs: Any) -> tuple[str, str, dict[str, Any]]:
        passed_recalls.append(kwargs.get("recalls"))
        return "ok reply", "iid-1", {"augmented_prompt": "aug", "lessons": [], "facts_omitted": 0}

    monkeypatch.setattr(
        "sonder_runtime.adapters.chat_run_backend.maybe_answer_chat_tools",
        lambda **_kwargs: (False, None),
    )
    monkeypatch.setattr(server, "_application", lambda: SimpleNamespace(recall=_FakeRecall()))
    monkeypatch.setattr(embeddings, "embed_result", _fake_embed_result)
    monkeypatch.setattr(embeddings, "valid_vector", lambda v: isinstance(v, list) and len(v) > 0)
    monkeypatch.setattr(embeddings, "to_blob", lambda _v: b"\x00\x01")
    monkeypatch.setattr(embeddings, "provenance", lambda _v: {"model": "test-embed", "revision": "r1", "dimension": 2})
    monkeypatch.setattr(server, "_preference_facts", lambda *_a, **_kw: [])
    monkeypatch.setattr(server.memory_store, "facts_for_project", lambda *_a, **_kw: [])
    monkeypatch.setattr(server.orchestrator, "run_with_learning_traced", _fake_run_traced)
    monkeypatch.setattr(server._reference_lookup_lanes, "mark_learning_skip", lambda *_a, **_kw: None)
    monkeypatch.setattr(server.playbook_context, "record_usage", lambda *_a, **_kw: None)
    monkeypatch.setattr(server._prefix_cache, "observe_chat_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "_capture_preferences", lambda *_a, **_kw: None)
    monkeypatch.setattr(server._provider_bridge, "hosted_rung_active", lambda: False)
    monkeypatch.setattr(server._provider_bridge, "active_rung", lambda: None)

    resp, iid, tctx = server._answer(
        object(), "hello", "m", "sys", 0.0, 64, 2048,
        session_id="sess-1", project="proj-1", history=None, trace=True,
        tier="local", cloud=False, augment=True, allow_cloud_fallback=False,
    )
    assert resp == "ok reply"
    assert iid == "iid-1"
    assert len(embed_calls) == 1
    assert len(recall_calls) == 1
    assert passed_recalls == [["prior turn summary"]]
    assert tctx["recall"] == {
        "incomplete": True,
        "termination": "row_limit",
        "candidates_examined": 120,
        "candidates_scored": 15,
        "degradation_reasons": ["embedding_unavailable_lexical_fallback"],
    }
    assert tctx["embed_fallback_reason"] == "embed_endpoint_unavailable_local_cpu"
    formatted = _format_trace("m", "local", {}, tctx)
    assert "recall: incomplete=true termination=row_limit examined=120 scored=15" in formatted
    assert "OPAQUE-CURSOR" not in formatted
    assert "embedding fallback: embed_endpoint_unavailable_local_cpu" in formatted

    # Disabled augment path makes zero retrieve_page calls.
    recall_calls.clear()
    server._answer(
        object(), "hello", "m", "sys", 0.0, 64, 2048,
        session_id="sess-1", project="proj-1", history=None, trace=True,
        tier="local", cloud=False, augment=False, allow_cloud_fallback=False,
    )
    assert recall_calls == []

    # None embed_result leaks zero stale fallback_reason.
    monkeypatch.setattr(embeddings, "embed_result", lambda *_a, **_kw: None)
    _r2, _i2, tctx2 = server._answer(
        object(), "hello", "m", "sys", 0.0, 64, 2048,
        session_id="sess-1", project="proj-1", history=None, trace=True,
        tier="local", cloud=False, augment=True, allow_cloud_fallback=False,
    )
    assert "embed_fallback_reason" not in tctx2


def test_lane01_rank5_learning_health_circuit_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        embeddings,
        "circuit_status",
        lambda: {"open": True, "retry_in_seconds": 12.5, "consecutive_failures": 3},
    )
    circuit = learning_health._safe_embedding_circuit()
    assert circuit == {"open": True, "retry_in_seconds": 12.5, "consecutive_failures": 3}
    lines = learning_health._embedding_circuit_lines({"embedding_circuit": circuit})
    assert len(lines) == 1
    assert "open=true" in lines[0]
    assert "retry_in_seconds=12.5" in lines[0]
    assert "consecutive_failures=3" in lines[0]

    # Non-finite retry_in_seconds fails closed to 0.0.
    monkeypatch.setattr(
        embeddings,
        "circuit_status",
        lambda: {"open": True, "retry_in_seconds": float("nan"), "consecutive_failures": 1},
    )
    assert learning_health._safe_embedding_circuit()["retry_in_seconds"] == 0.0


def test_lane01_rank7_pool_model_capabilities_in_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakePool:
        enabled = True

        def snapshots(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    origin="http://secret-worker-1:11434",
                    healthy=True,
                    models=("z-model", "a-model"),
                    loaded_models=("a-model",),
                    model_contexts={"a-model": 32768, "z-model": 8192},
                    supports_tools={"a-model": True, "z-model": False},
                    model_active_billions={"a-model": 4.2},
                ),
                SimpleNamespace(
                    origin="http://secret-worker-2:11434",
                    healthy=True,
                    models=("a-model",),
                    loaded_models=(),
                    model_contexts={"a-model": 65536},
                    supports_tools={"a-model": False},
                    model_active_billions={},
                ),
                SimpleNamespace(
                    origin="http://down-worker:11434",
                    healthy=False,
                    models=("dead-model",),
                    loaded_models=("dead-model",),
                    model_contexts={"dead-model": 999999},
                    supports_tools={"dead-model": True},
                    model_active_billions={"dead-model": 99.0},
                ),
            ]

    monkeypatch.setattr(server, "OLLAMA_POOL", _FakePool())
    monkeypatch.setattr(
        server._ollama_reporting,
        "model_inventory_lines",
        lambda *_a, **_kw: ["  ollama: mock inventory"],
    )
    lines = server._diagnostics_ollama_model_lines()
    joined = "\n".join(lines)
    assert "cached model capabilities" in joined
    assert "a-model: origins=2 resident=1 max_context=65536 tools=yes active=4.2B (cached)" in joined
    assert "z-model: origins=1 resident=0 max_context=8192 tools=no active=unknown (cached)" in joined
    assert "dead-model" not in joined
    assert "secret-worker-1" not in joined
    assert "http://" not in joined


def test_lane01_rank11_base_url_source_in_provider_status_and_ecosystem() -> None:
    assert "base_url_source" in STATUS_KEYS
    for source_val, expected in (
        ("env", "env"),
        ("ready_file", "ready_file"),
        ("default", "default"),
        ("private_worker", "private_worker"),
        ("C:/secret/ready.json", "unknown"),
    ):
        cfg = SonderInferenceConfig(
            base_url="http://127.0.0.1:18080",
            base_url_source=source_val,
        )
        gw = SonderInferenceGateway(config=cfg)
        gw.health = lambda **_kw: SimpleNamespace(  # type: ignore[method-assign]
            state="ready",
            busy=False,
            checked_at=datetime.now(timezone.utc),
            detail="ok",
            document={"version": "1", "models": [{"id": "m1"}]},
            api_version=1,
            api_mismatch=False,
        )
        status = gw.provider_status()["sonder_inference"]
        assert status["base_url_source"] == expected
        assert "C:/secret" not in str(status["base_url_source"])

        eco = build_ecosystem_status(
            generated_at="2026-12-26T00:00:00Z",
            runtime={"version": "1", "instance_id": "i1", "node_id": "n1"},
            bindings=SimpleNamespace(
                default_generation_provider="sonder_inference",
                tier_providers={},
                embedding_provider="sonder_inference",
                fallbacks={},
                status_projection=lambda: {"default_generation_provider": "sonder_inference", "tier_providers": {}, "embedding_provider": "sonder_inference", "fallbacks": {}},
            ),
            gateway=gw,
            export_enabled=True,
            runtime_stream=None,
            stats={},
            observatory_origins=(),
            runtime_base_url="http://127.0.0.1:8000",
        )
        assert eco is not None
        assert eco["providers"]["status"]["sonder_inference"]["base_url_source"] == expected  # type: ignore[index]

    # Settings failure keeps base_url_source as None.
    class _BrokenGateway(SonderInferenceGateway):
        def settings(self) -> SonderInferenceConfig:
            raise RuntimeError("settings boom")

    broken = _BrokenGateway().provider_status()["sonder_inference"]
    assert broken["base_url_source"] is None


def test_lane01_rank12_turn_inspect_facts_omitted_and_auth_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_traces = list(_TURN_TRACES)
    _TURN_TRACES.clear()
    try:
        # Unauthorized caller stays refused.
        monkeypatch.setattr(server, "_developer_gate", lambda *_a, **_kw: "refused: developer token required")
        refusal = server.turn_inspect(index=0, token="bad")
        assert "refused" in refusal

        # Authorized caller sees exact count when positive, nothing when zero.
        monkeypatch.setattr(server, "_developer_gate", lambda *_a, **_kw: "")
        monkeypatch.setattr(server, "_record_direct_tool", lambda *_a, **_kw: None)
        _capture_turn(
            "m1", "local",
            {"augmented_prompt": "p", "lessons": ["L1"], "facts_omitted": 3},
            "ask", "resp", "iid-om",
        )
        out3 = server.turn_inspect(index=0, token="ok")
        assert "stored facts omitted by the block bound: 3" in out3

        _capture_turn(
            "m1", "local",
            {"augmented_prompt": "p", "lessons": [], "facts_omitted": 0},
            "ask", "resp", "iid-0",
        )
        out0 = server.turn_inspect(index=0, token="ok")
        assert "stored facts omitted by the block bound" not in out0
    finally:
        _TURN_TRACES.clear()
        _TURN_TRACES.extend(saved_traces)
