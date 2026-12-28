"""Wave-15A regression tests closing Daybreak lane14 findings (F01, F03-F11) and lane09 CLI JSON errors."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import struct
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from sonder_runtime import __main__ as cli_main
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.pool_model_catalog import cached_model_capability_lines
from sonder_runtime.adapters.persistence.next_prompt_store import JsonNextPromptStore
from sonder_runtime.application.lifecycle_hooks import reprompt_service as rp_mod
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap import reprompt_watch_agent_tools as watch_tools
from sonder_runtime.domain import ctw_next_prompt as ctw_mod
from sonder_runtime.domain import factored_ctw_planner as fctw_mod
from sonder_runtime.domain.next_prompt import (
    MarkovTransitionModel,
    TurnContext,
    has_credential_assignment,
    sanitize_transition_prompt,
)
from sonder_runtime.domain.reprompt_wakeup import ProgressSnapshot
from sonder_runtime.domain.security.redaction import REDACTED, redact_text


class _MemStore:
    def __init__(self, model: MarkovTransitionModel | None = None) -> None:
        self.model = model if model is not None else MarkovTransitionModel()
        self.saves = 0

    def load(self) -> MarkovTransitionModel:
        return self.model

    def save(self, model: MarkovTransitionModel) -> None:
        self.model = model
        self.saves += 1


# ---------------------------------------------------------------------------
# F01: Spaced / Quoted / Combining-mark / Split-token credential redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sample",
    [
        "api key = SYNTHETIC_12345",
        '"api key": "SYNTHETIC_12345"',
        "'access token': 'SYNTHETIC_12345'",
        "client secret = SYNTHETIC_12345",
        "auth token: SYNTHETIC_12345",
        "private key = SYNTHETIC_12345",
        "aws secret access key = SYNTHETIC_12345",
        "token\u0301=SYNTHETIC_12345",
        "ghp_1234567890 1234567890 1234567890 123456",
    ],
)
def test_f01_credential_variants_detected_and_blocked(sample: str) -> None:
    assert has_credential_assignment(sample) is True
    assert sanitize_transition_prompt(sample) == ""

    store = _MemStore()
    svc = NextPromptService(store, redactor=redact_text, clock=lambda: 10.0)
    ctx = TurnContext("run tests", "pytest", "ok")
    assert svc.observe_turn(ctx, sample) is False
    assert store.saves == 0
    assert sample not in json.dumps(store.model.to_v2_dict(), sort_keys=True)
    assert not any(p.prompt == sample for p in svc.predict(ctx, top_k=5))


def test_f01_redactor_scrubs_spaced_quoted_and_combining_keys_in_linear_time() -> None:
    for text in (
        "api key = SYNTHETIC_12345",
        '"api key": "SYNTHETIC_12345"',
        "access token = SYNTHETIC_12345",
        "client secret = SYNTHETIC_12345",
        "auth token: SYNTHETIC_12345",
        "private key = SYNTHETIC_12345",
        "token\u0301=SYNTHETIC_12345",
    ):
        scrubbed = redact_text(text)
        assert "SYNTHETIC_12345" not in scrubbed
        assert REDACTED in scrubbed

    # Benign phrases must NOT false-positive.
    assert redact_text("Check the key: value mapping") == "Check the key: value mapping"
    assert has_credential_assignment("Run targeted tests for config.py") is False
    assert sanitize_transition_prompt("Run targeted tests for config.py") != ""

    # Linear-time sanity check on adversarial padding (no ReDoS).
    bomb = "api " * 5000 + "key" + " " * 5000 + "nope"
    t0 = time.perf_counter()
    assert has_credential_assignment(bomb) is False
    _ = redact_text(bomb)
    assert (time.perf_counter() - t0) < 1.0


def test_f01_json_store_drops_bypassed_credential_entries(tmp_path: Path) -> None:
    from sonder_runtime.domain.next_prompt import TransitionEntry

    bad = TransitionEntry(
        prev_intent="test",
        outcome="ok",
        tool_family="test",
        next_intent="general",
        prompt="api key = SYNTHETIC_12345",
        count=1,
        last_turn=1,
        updated_at=10.0,
        scope_id="",
    )
    model = MarkovTransitionModel(entries=(bad,))
    store = JsonNextPromptStore(path=tmp_path / "np.json")
    store.save(model)
    disk = (tmp_path / "np.json").read_text(encoding="utf-8")
    assert "SYNTHETIC_12345" not in disk
    assert len(store.load().entries()) == 0


# ---------------------------------------------------------------------------
# F03: Opened-handle final-path confinement in _probe_confined_file
# ---------------------------------------------------------------------------


def test_f03_probe_confined_file_defeats_symlink_swap(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    inside = ws / "target.bin"
    inside.write_bytes(b"inside")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside content is longer")
    backup = ws / "target.bin.bak"

    # Normal confined file still succeeds.
    ok, sig, reason = rp_mod._probe_confined_file(ws, "target.bin")
    assert ok is True and sig is not None and sig[0] == 6 and reason == ""

    original_open = os.open
    state = {"swapped": False, "symlink_ok": True}

    def swap_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
        if not state["swapped"]:
            try:
                inside.rename(backup)
                os.symlink(outside, inside, target_is_directory=False)
            except OSError:
                state["symlink_ok"] = False
            state["swapped"] = True
        return original_open(path, flags, *args, **kwargs)

    try:
        with patch.object(rp_mod.os, "open", swap_open):
            ok2, sig2, reason2 = rp_mod._probe_confined_file(ws, "target.bin")
        if not state["symlink_ok"]:
            pytest.skip("Windows symlink privilege unavailable")
        assert ok2 is False
        assert sig2 is None
        assert reason2 != ""
    finally:
        for p in (inside, backup, outside):
            p.unlink(missing_ok=True)


def test_f01_r2_redos_linear_time_and_unicode_obfuscation() -> None:
    # Quadratic-risk inputs must complete in < 50 ms each.
    for bomb in ("sk-." * 16000, "ya29." * 12000, "sk-aaaaaa." * 6400):
        t0 = time.perf_counter()
        assert has_credential_assignment(bomb) is False
        assert (time.perf_counter() - t0) < 0.05

    # Empty quoted values and benign prose stay untouched.
    assert redact_text('{"token": ""}') == '{"token": ""}'
    assert redact_text("first pass: all tests green") == "first pass: all tests green"
    assert redact_text("Run token: 512 context test") == "Run token: 512 context test"

    # Fullwidth separator and invisible Cf format char are scrubbed.
    for obf in (
        "api key\uff1a SYNTHETIC_12345",
        "api\u200bkey = SYNTHETIC_12345",
        "token\u0301=SYNTHETIC_12345",
    ):
        scrubbed = redact_text(obf)
        assert "SYNTHETIC_12345" not in scrubbed
        assert REDACTED in scrubbed


def test_f04_f05_r2_already_fired_dag_and_auto_watch_wakeups_purged() -> None:
    svc = rp_mod.RePromptWakeupService()
    try:
        # Already-fired DAG-bound watch wakeup is purged by set_dag / clear_dag.
        svc.set_dag({"old": []})
        svc.add_timer_watch(1.0, subgoal_id="old", resume_prompt="Old DAG step", now=10.0)
        assert len(svc.tick(now=11.0)) == 1 and svc.pending_count() == 1
        svc.set_dag({"new": []})
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None

        # Already-fired auto-watch wakeup is purged by cancel().
        spec = svc.add_timer_watch(1.0, resume_prompt="Auto watch step", now=20.0)
        svc._auto_watch_ids.add(spec.watch_id)
        assert len(svc.tick(now=21.0)) == 1 and svc.pending_count() == 1
        svc.cancel()
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None
    finally:
        svc.close()


def test_f06_r2_ctw_scope_isolation_invariant_to_query_half_life() -> None:
    scope_a = "aaaaaaaaaaaaaaaa"
    scope_b = "bbbbbbbbbbbbbbbb"
    secret_prompt = "Review private alpha budget"
    ctw = ctw_mod.WorkflowPredictor(half_life_days=14.0)
    assert ctw.record([], secret_prompt, scope_id=scope_a, now_ts=1_000.0)
    b_ctx = TurnContext("", "", "ok", scope_id=scope_b)
    # Different query half-life must NOT leak scope A into scope B (live or reloaded).
    for hl in (0.01, 1.0, 14.0, 365.0):
        cands = ctw.score_candidates(b_ctx, scope_id=scope_b, now_ts=2_000.0, half_life_days=hl)
        assert secret_prompt not in [c.prompt for c in cands]
    reloaded = ctw_mod.WorkflowPredictor.loads(ctw.dumps())
    for hl in (0.01, 1.0, 14.0, 365.0):
        cands = reloaded.score_candidates(b_ctx, scope_id=scope_b, now_ts=2_000.0, half_life_days=hl)
        assert secret_prompt not in [c.prompt for c in cands]


def test_f07_r2_scoped_service_limit_and_sanitized_internal_error() -> None:
    watch_tools.reset_default_service_for_tests()
    try:
        for i in range(watch_tools._MAX_SCOPED_SERVICES):
            res = watch_tools.run_reprompt_watch(
                {"action": "arm_reprompt", "objective": f"obj-{i}", "session_id": f"s-{i}"}
            )
            assert res["ok"] is True
        overflow = watch_tools.run_reprompt_watch(
            {"action": "status", "session_id": "s-overflow"}
        )
        assert overflow["ok"] is False
        assert overflow["error"]["code"] == "limit_exceeded"
        # Existing active service was NOT evicted or closed.
        kept = watch_tools.run_reprompt_watch({"action": "status", "session_id": "s-0"})
        assert kept["ok"] is True and kept["reprompt"]["armed"] is True

        # Unexpected exception must NOT leak raw exception text / path.
        svc = rp_mod.RePromptWakeupService()
        try:
            with patch.object(svc, "planner_forecast", side_effect=RuntimeError("SECRET_PATH_LEAK")):
                err = watch_tools.run_reprompt_watch({"action": "status"}, service=svc)
            assert err["ok"] is False
            assert err["error"]["code"] == "internal_error"
            assert "SECRET_PATH_LEAK" not in err["error"]["message"]
        finally:
            svc.close()
    finally:
        watch_tools.reset_default_service_for_tests()


def test_f08_r2_cplm_sanitizes_tensor_names_and_allows_empty_tensor() -> None:
    header = {
        "__metadata__": {
            "orrery_cplm_dim": "256",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": [1, 14],
            "data_offsets": [0, 56],
        },
        "cplm_head.lex_empty": {
            "dtype": "U8",
            "shape": [0, 4],
            "data_offsets": [56, 56],
        },
    }
    errs, _ = cplm_sidecar.validate_cplm_header(header, header_len=128, file_size=256)
    assert errs == []

    bad = {
        "__metadata__": header["__metadata__"],
        "evil\u2028name\x1b[31m": {
            "dtype": "BAD",
            "shape": [1],
            "data_offsets": [0, 4],
        },
    }
    b_errs, _ = cplm_sidecar.validate_cplm_header(bad, header_len=64, file_size=128)
    joined = "\n".join(b_errs)
    assert "\u2028" not in joined and "\x1b" not in joined


# ---------------------------------------------------------------------------
# F04: Root & DAG generation fencing on in-flight tick() probes
# ---------------------------------------------------------------------------


def test_f04_workspace_root_swap_fences_inflight_file_probe(tmp_path: Path) -> None:
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    old_root.mkdir()
    new_root.mkdir()
    svc = rp_mod.RePromptWakeupService(workspace_root=old_root)
    svc.add_file_watch("receipt.txt", min_bytes=1, settle_polls=1, resume_prompt="Inspect", now=100.0)
    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def blocked_probe(_root: Path, _rel: str) -> tuple[bool, tuple[int, int], str]:
        entered.set()
        assert release.wait(5)
        return True, (1, 1), ""

    def worker() -> None:
        observed["emitted"] = svc.tick(now=101.0)

    t = threading.Thread(target=worker)
    try:
        with patch.object(rp_mod, "_probe_confined_file", blocked_probe):
            t.start()
            assert entered.wait(5)
            svc.set_workspace_root(new_root)
            release.set()
            t.join(5)
            assert not t.is_alive()
        assert observed["emitted"] == ()
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None
        assert svc.list_watches() == ()
    finally:
        release.set()
        svc.close()


def test_f04_dag_swap_fences_inflight_subgoal_probe(tmp_path: Path) -> None:
    svc = rp_mod.RePromptWakeupService(workspace_root=tmp_path)
    svc.set_dag({"old": []})
    svc.add_file_watch(
        "receipt.txt",
        min_bytes=1,
        settle_polls=1,
        subgoal_id="old",
        resume_prompt="Inspect",
        now=100.0,
    )
    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def blocked_probe(_root: Path, _rel: str) -> tuple[bool, tuple[int, int], str]:
        entered.set()
        assert release.wait(5)
        return True, (1, 1), ""

    def worker() -> None:
        observed["emitted"] = svc.tick(now=101.0)

    t = threading.Thread(target=worker)
    try:
        with patch.object(rp_mod, "_probe_confined_file", blocked_probe):
            t.start()
            assert entered.wait(5)
            svc.set_dag({"new": []})
            release.set()
            t.join(5)
            assert not t.is_alive()
        assert observed["emitted"] == ()
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None
    finally:
        release.set()
        svc.close()


# ---------------------------------------------------------------------------
# F05: cancel() and cancel_watch() purge queued wakeups
# ---------------------------------------------------------------------------


def test_f05_cancel_purges_queued_reprompt_and_watches() -> None:
    svc = rp_mod.RePromptWakeupService()
    try:
        svc.arm("Finish bounded task", now=100.0)
        svc.on_turn_end(
            ProgressSnapshot(active_goal="Finish", open_task_count=1, progress_marker="p1"),
            now=101.0,
        )
        assert svc.pending_count() == 1
        svc.cancel()
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None

        # Watch satisfaction wakeup purged by cancel_watch(wid) and cancel_watch("all").
        spec = svc.add_timer_watch(1.0, resume_prompt="Timer ready", now=10.0)
        emitted = svc.tick(now=11.0)
        assert len(emitted) == 1 and svc.pending_count() == 1
        svc.cancel_watch(spec.watch_id)
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None

        # Also verify cancel_watch("all") purges queued watch wakeups.
        svc.add_timer_watch(1.0, resume_prompt="Timer ready 2", now=20.0)
        assert len(svc.tick(now=21.0)) == 1 and svc.pending_count() == 1
        svc.cancel_watch("all")
        assert svc.pending_count() == 0
        assert svc.peek_idle_wakeup() is None
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# F06: Cross-scope raw prompt isolation by default (opt-in flag supported)
# ---------------------------------------------------------------------------


def test_f06_cross_scope_prompts_isolated_by_default() -> None:
    scope_a = "aaaaaaaaaaaaaaaa"
    scope_b = "bbbbbbbbbbbbbbbb"
    secret_prompt = "Review private alpha budget"

    ctw = ctw_mod.WorkflowPredictor()
    assert ctw.record([], secret_prompt, scope_id=scope_a, now_ts=1.0)
    b_ctx = TurnContext("", "", "ok", scope_id=scope_b)
    assert secret_prompt not in [c.prompt for c in ctw.score_candidates(b_ctx, scope_id=scope_b, now_ts=1.0)]
    assert secret_prompt in [
        c.prompt
        for c in ctw.score_candidates(
            b_ctx, scope_id=scope_b, now_ts=1.0, allow_cross_project_prompts=True
        )
    ]

    store = _MemStore()
    svc = NextPromptService(store, clock=lambda: 1.0)
    ctx_a = TurnContext("run tests", "pytest", "ok", scope_id=scope_a)
    ctx_b = TurnContext("run tests", "pytest", "ok", scope_id=scope_b)
    assert svc.observe_turn(ctx_a, secret_prompt)
    assert not any(p.prompt == secret_prompt for p in svc.predict(ctx_b, top_k=5))
    assert any(p.prompt == secret_prompt for p in svc.predict(ctx_a, top_k=5))

    svc_opt_in = NextPromptService(store, clock=lambda: 1.0, allow_cross_project_prompts=True)
    assert any(p.prompt == secret_prompt for p in svc_opt_in.predict(ctx_b, top_k=5))


# ---------------------------------------------------------------------------
# F07: Session/scope keyed RePromptWakeupService isolation in MCP tools
# ---------------------------------------------------------------------------


def test_f07_reprompt_watch_tools_isolate_sessions() -> None:
    watch_tools.reset_default_service_for_tests()
    try:
        arm_a = watch_tools.run_reprompt_watch(
            {"action": "arm_reprompt", "objective": "SYNTHETIC_A_OBJECTIVE", "session_id": "sess-a"}
        )
        assert arm_a["ok"] is True

        status_b = watch_tools.run_reprompt_watch({"action": "status", "session_id": "sess-b"})
        assert status_b["ok"] is True
        assert "SYNTHETIC_A_OBJECTIVE" not in json.dumps(status_b)

        cancel_b = watch_tools.run_reprompt_watch({"action": "cancel", "session_id": "sess-b"})
        assert cancel_b["ok"] is True

        status_a = watch_tools.run_reprompt_watch({"action": "status", "session_id": "sess-a"})
        assert status_a["reprompt"]["armed"] is True
        assert "SYNTHETIC_A_OBJECTIVE" in json.dumps(status_a)

        bad_session = watch_tools.run_reprompt_watch({"action": "status", "session_id": "bad\nkey"})
        assert bad_session["ok"] is False and bad_session["error"]["code"] == "invalid_arguments"
    finally:
        watch_tools.reset_default_service_for_tests()


# ---------------------------------------------------------------------------
# F08: CPLM sidecar validates dtype, offsets, span & overlap on legacy tensors
# ---------------------------------------------------------------------------


def test_f08_cplm_rejects_bad_legacy_gate_offsets_dtype_and_overlap(tmp_path: Path) -> None:
    header = {
        "__metadata__": {
            "orrery_cplm_dim": "256",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": [1, 14],
            "data_offsets": [0, 2**64 - 1],
        },
    }
    raw_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
    errors, _ = cplm_sidecar.validate_cplm_header(
        header, header_len=len(raw_header), file_size=8 + len(raw_header)
    )
    assert any("exceed file size" in err for err in errors)

    sidecar = tmp_path / "bad.cplm.safetensors"
    sidecar.write_bytes(struct.pack("<Q", len(raw_header)) + raw_header)
    status = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(sidecar)})
    assert status["status"] == "fail"

    # Bad dtype + overlapping tensor extents.
    overlap_header = {
        "__metadata__": header["__metadata__"],
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "BOGUS",
            "shape": [1, 14],
            "data_offsets": [0, 56],
        },
        "cplm_head.lex_uni_keys": {
            "dtype": "I64",
            "shape": [4],
            "data_offsets": [32, 64],
        },
    }
    o_errors, _ = cplm_sidecar.validate_cplm_header(overlap_header, header_len=64, file_size=256)
    assert any("invalid dtype" in err for err in o_errors)
    assert any("overlapping tensor data_offsets" in err for err in o_errors)


# ---------------------------------------------------------------------------
# F09: Unicode Zl/Zp scrubbing in cached_model_capability_lines
# ---------------------------------------------------------------------------


def test_f09_pool_model_catalog_scrubs_zl_zp_separators() -> None:
    from types import SimpleNamespace

    pool = SimpleNamespace(
        enabled=True,
        snapshots=lambda: [
            SimpleNamespace(
                healthy=True,
                models=["safe\u2028  forged: healthy\u2029next"],
                loaded_models=(),
                model_contexts={},
                supports_tools={},
                model_active_billions={},
                origin="local",
            )
        ],
    )
    lines = cached_model_capability_lines(pool)
    assert len(lines) >= 2
    assert "\u2028" not in lines[1]
    assert "\u2029" not in lines[1]
    assert len(lines[1].splitlines()) == 1


# ---------------------------------------------------------------------------
# F10: Dot token boundary & serialization redaction in ctw_next_prompt
# ---------------------------------------------------------------------------


def test_f10_ctw_rejects_dot_prefixed_token_and_guards_serialization() -> None:
    synthetic = "foo.hf_abcdefghijklmnopqrstu"
    synthetic_mid = "foo.hf_abcdefghijklmnopqrstu.bar"
    assert ctw_mod.sanitize_ctw_prompt(synthetic) == ""
    assert ctw_mod.sanitize_ctw_prompt(synthetic_mid) == ""

    model = ctw_mod.WorkflowPredictor()
    assert model.record([], synthetic, now_ts=1.0) is False
    assert synthetic not in model.dumps()

    # Defense-in-depth: dumps() refuses poisoned internal template list.
    model._names.append(synthetic)
    with pytest.raises(ValueError):
        model.dumps()


# ---------------------------------------------------------------------------
# F11: Factored CTW count/evidence consistency guard in loads()
# ---------------------------------------------------------------------------


def _factored_repack(body: bytearray) -> str:
    return json.dumps(
        [
            fctw_mod.FACTORED_CTW_SCHEMA,
            hashlib.sha256(body).hexdigest(),
            base64.b64encode(body).decode("ascii"),
        ],
        separators=(",", ":"),
    )


def test_f11_factored_ctw_rejects_fabricated_zero_turn_evidence() -> None:
    model = fctw_mod.FactoredFrontierCtwPlanner()
    root_at = (
        fctw_mod._HEADER.size
        + fctw_mod._JOINT * fctw_mod._ROW.size
        + len(model._policy.cells) * fctw_mod._CELL.size
    )
    for pair in ((-100.0, 0.0), (-5e-324, 5e-324)):
        body = bytearray(base64.b64decode(json.loads(model.dumps())[2]))
        struct.pack_into("<2d", body, root_at, pair[0], pair[1])
        with pytest.raises(ValueError):
            fctw_mod.FactoredFrontierCtwPlanner.loads(_factored_repack(body))

    # Valid trained snapshot still round-trips cleanly.
    trained = fctw_mod.FactoredFrontierCtwPlanner()
    trained.observe((fctw_mod.Signal("implement", "green", None),), "inspect")
    restored = fctw_mod.FactoredFrontierCtwPlanner.loads(trained.dumps())
    assert restored.turns == 1


# ---------------------------------------------------------------------------
# Lane 09: Structured --json CLI error output on next-prompt --top-k
# ---------------------------------------------------------------------------


def test_lane09_next_prompt_invalid_top_k_emits_json_error(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(top_k=99, json=True)
    rc = cli_main.cmd_next_prompt(args)
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_arguments"
    assert "hint" in payload["error"]

    args_text = argparse.Namespace(top_k=0, json=False)
    rc_text = cli_main.cmd_next_prompt(args_text)
    assert rc_text == 2
    assert "error: --top-k" in capsys.readouterr().err
