"""Wave-12 Phase-3 tests for Next-Prompt Prediction and CPLM sidecar doctor check.

Covers:
1. Linear O(N) `<slot>` template placeholder scanner, prediction metadata,
   MenuState one-keystroke slot cursor jump + Alt+N next-slot cycle, and
   2-step workflow chain preview (`next_step_preview`) across domain, CLI,
   REPL `/next --preview`, and MCP `next_prompt`.
2. Exponential recency half-life decay (`2^(-dt/H)`), future/NaN/Inf clock-skew
   handling, privacy-safe 16-hex SHA-256 project `scope_id` blending vs global
   fallback, and backward compatibility with Wave-10/11 JSON stores.
3. Fast read-only header-only `sonder doctor` Orrery/CPLM sidecar readiness
   check (`<= 4 MiB` header cap, symlink/reparse rejection, zero tensor reads,
   zero `mmap`, Dirichlet shape `(1, 16)` vs `(1, 14)` consistency, and
   `_config_redactor` scrubbing of paths/secrets in details and `--fix-hints`).
"""
from __future__ import annotations

import json
import math
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sonder_doctor

import sonder_runtime.adapters.optional_slash_menu_impl as slash_menu
from sonder_runtime.adapters.persistence.next_prompt_store import (
    DEFAULT_FILENAME,
    JsonNextPromptStore,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.bootstrap.doctor_formatting import (
    collect_fix_hints,
    redact_report,
    render_fix_hints,
)
from sonder_runtime.bootstrap.next_prompt_agent_tools import run_next_prompt
from sonder_runtime.domain.next_prompt import (
    STORE_SCHEMA,
    MarkovTransitionModel,
    PromptPrediction,
    TransitionEntry,
    TurnContext,
    compute_recency_decay,
    derive_scope_id,
    find_template_slots,
    predict_chain_next,
)
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade


class _FakeMsvcrt:
    def __init__(self, keys: list[str], *, burst: bool = False) -> None:
        self._keys = list(keys)
        self._burst = burst

    def getwch(self) -> str:
        if not self._keys:
            raise AssertionError("reader asked for more keys than scripted")
        return self._keys.pop(0)

    def kbhit(self) -> bool:
        return self._burst and bool(self._keys)


def _dummy_completer(prefix: str, limit: int = 8) -> list[object]:
    if str(prefix or "").startswith("/"):
        return [SimpleNamespace(name="/help", summary="show help")][:limit]
    return []


def _write_safetensors(
    path: Path,
    header: dict[str, Any],
    *,
    body: bytes = b"\x00" * 64,
    header_len_override: int | None = None,
) -> Path:
    raw_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
    hlen = len(raw_header) if header_len_override is None else header_len_override
    path.write_bytes(struct.pack("<Q", hlen) + raw_header + body)
    return path


def _valid_cplm_header(
    *,
    dim: str = "256",
    use_induction: str = "1",
    use_novel_lex: str = "1",
    lex_format: str = "csr_v1",
    use_dirichlet: bool | None = None,
    gate_shape: list[int] | None = None,
) -> dict[str, Any]:
    meta: dict[str, str] = {
        "orrery_cplm_dim": dim,
        "orrery_cplm_use_induction": use_induction,
        "orrery_cplm_use_novel_lexical_mem": use_novel_lex,
        "orrery_cplm_lex_format": lex_format,
    }
    if use_dirichlet is not None:
        meta["orrery_cplm_use_dirichlet_backoff"] = "1" if use_dirichlet else "0"
    if gate_shape is None:
        gate_shape = [1, 16] if use_dirichlet else [1, 14]
    return {
        "__metadata__": meta,
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": gate_shape,
            "data_offsets": [0, 4 * gate_shape[0] * gate_shape[1]],
        },
    }


# ---------------------------------------------------------------------------
# Deliverable 1: Template slots, composer cursor jump / Alt+N, chain preview
# ---------------------------------------------------------------------------


def test_find_template_slots_parses_clean_slots_and_ignores_operators() -> None:
    text = (
        "Run /search <query> in <path> where x <= 3, a << b, c <-> d, "
        "</xml>, <>, <1>, <_>, <<double>>, <"
        + "a" * 33
        + ">, and target <test_name-2>"
    )
    slots = find_template_slots(text)
    assert [name for _s, _e, name in slots] == ["query", "path", "test_name-2"]
    for start, end, name in slots:
        assert text[start:end] == f"<{name}>"


def test_find_template_slots_linear_time_on_100kb_angle_bracket_bomb() -> None:
    bombs = [
        "<" * 100_000,
        "<a" * 50_000,
        "<" + "a" * 40 + ">" * 1_000,
        ("<" + "x" * 31) * 3_000,
    ]
    for bomb in bombs:
        started = time.perf_counter()
        result = find_template_slots(bomb)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert result == ()
        assert elapsed_ms < 15.0, f"slot scan took {elapsed_ms:.2f} ms on len={len(bomb)}"


def test_prompt_prediction_exposes_slots_first_span_and_chain_preview() -> None:
    pred = PromptPrediction(
        prompt="Inspect <path> and run <test_name>",
        reason="follow-up",
        confidence=0.82,
        source="rule",
        intent="test",
    )
    assert pred.slots == ("path", "test_name")
    assert pred.first_slot_span == (8, 14)
    assert pred.next_step_preview is None

    as_dict = pred.as_dict()
    assert as_dict["slots"] == ["path", "test_name"]
    assert as_dict["first_slot_span"] == [8, 14]
    assert as_dict["next_step_preview"] is None


def test_menu_state_slot_jump_replace_delete_and_alt_n_cycle() -> None:
    template = "Search <query> in <path> for <target>"
    state = slash_menu.MenuState(completer=_dummy_completer, suggestions=(template,))

    # Alt+1 populates buffer without submitting and jumps cursor to first <slot>.
    assert state.handle_key(slash_menu.KEY_ALT_1) == slash_menu.CONTINUE
    assert state.buffer == template
    assert state.cursor == template.index("<query>")
    assert state.active_slot_span == (7, 14)

    # Alt+N cycles cleanly across remaining <slot> spans and wraps around.
    assert state.handle_key(slash_menu.KEY_ALT_N) == slash_menu.CONTINUE
    assert state.cursor == template.index("<path>")
    assert state.active_slot_span == (18, 24)

    assert state.handle_key(slash_menu.KEY_ALT_N) == slash_menu.CONTINUE
    assert state.cursor == template.index("<target>")
    assert state.active_slot_span == (29, 37)

    assert state.handle_key(slash_menu.KEY_ALT_N) == slash_menu.CONTINUE
    assert state.cursor == template.index("<query>")
    assert state.active_slot_span == (7, 14)

    # Typing replaces the active <slot> cleanly without leftover angle brackets.
    assert state.handle_key("f") == slash_menu.CONTINUE
    assert state.handle_key("o") == slash_menu.CONTINUE
    assert state.buffer == "Search fo in <path> for <target>"
    assert state.active_slot_span is None

    # Alt+N from mid-buffer jumps to the next unfilled slot (<path>).
    assert state.handle_key(slash_menu.KEY_ALT_N) == slash_menu.CONTINUE
    assert state.active_slot_span == (13, 19)
    assert state.buffer[state.active_slot_span[0] : state.active_slot_span[1]] == "<path>"

    # Backspace while a slot is active removes the whole placeholder span.
    assert state.handle_key("\x7f") == slash_menu.CONTINUE
    assert state.buffer == "Search fo in  for <target>"
    assert state.active_slot_span is None

    # Right-arrow on empty buffer also jumps to first slot.
    state_right = slash_menu.MenuState(completer=_dummy_completer, suggestions=(template,))
    assert state_right.handle_key(slash_menu.KEY_RIGHT) == slash_menu.CONTINUE
    assert state_right.cursor == 7
    assert state_right.active_slot_span == (7, 14)

    # ESC + n decodes to KEY_ALT_N.
    fake = _FakeMsvcrt(["\x1b", "n"], burst=True)
    assert slash_menu.read_key(fake.getwch, fake.kbhit) == (slash_menu.KIND_KEY, slash_menu.KEY_ALT_N)
    fake_upper = _FakeMsvcrt(["\x1b", "N"], burst=True)
    assert slash_menu.read_key(fake_upper.getwch, fake_upper.kbhit) == (
        slash_menu.KIND_KEY,
        slash_menu.KEY_ALT_N,
    )

    # Template without <slot> keeps Wave-11 cursor-at-end behavior.
    plain = slash_menu.MenuState(completer=_dummy_completer, suggestions=("Run unit tests",))
    assert plain.handle_key(slash_menu.KEY_ALT_1) == slash_menu.CONTINUE
    assert plain.cursor == len("Run unit tests")
    assert plain.active_slot_span is None


def test_workflow_chain_preview_across_service_facade_and_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_760_000_000.0
    model = MarkovTransitionModel()
    ctx0 = TurnContext(last_prompt="Edit module.py", last_tool="edit", outcome="ok")
    model.observe(ctx0, "Run targeted tests for module.py", now_ts=now)
    model.observe(ctx0, "Run targeted tests for module.py", now_ts=now)
    ctx1 = TurnContext(last_prompt="Run targeted tests for module.py", last_tool="", outcome="ok")
    model.observe(ctx1, "Inspect git diff for regressions", now_ts=now)
    model.observe(ctx1, "Inspect git diff for regressions", now_ts=now)

    store_path = tmp_path / DEFAULT_FILENAME
    store = JsonNextPromptStore(path=store_path)
    store.save(model)

    service = NextPromptService(store=store, clock=lambda: now)
    preds = service.predict(ctx0, top_k=3)
    assert preds
    assert preds[0].prompt == "Run targeted tests for module.py"
    assert preds[0].next_step_preview == "Inspect git diff for regressions"

    # Facade preview renders 2-step chain concisely.
    preview_text = next_facade.render_prediction_preview(preds[0])
    assert "Run targeted tests for module.py" in preview_text
    assert "then: Inspect git diff for regressions" in preview_text

    # MCP output surfaces additive slots / first_slot_span / next_step_preview fields.
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    monkeypatch.setenv("SONDER_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("SONDER_SECRETS", str(tmp_path / "missing.env"))
    mcp_res = run_next_prompt(
        {"last_prompt": "Edit module.py", "last_tool": "edit", "outcome": "ok", "top_k": 3}
    )
    assert mcp_res["ok"] is True
    top = mcp_res["predictions"][0]
    assert "slots" in top
    assert "first_slot_span" in top
    assert top["next_step_preview"] == "Inspect git diff for regressions"


# ---------------------------------------------------------------------------
# Deliverable 2: Exponential half-life decay + privacy-safe project scope_id
# ---------------------------------------------------------------------------


def test_exponential_recency_decay_and_clock_skew_guards() -> None:
    now = 1_760_000_000.0
    assert math.isclose(compute_recency_decay(now, now_ts=now, half_life_days=14.0), 1.0, rel_tol=1e-9)
    assert math.isclose(
        compute_recency_decay(now - 14.0 * 86_400.0, now_ts=now, half_life_days=14.0),
        0.5,
        rel_tol=1e-9,
    )
    assert math.isclose(
        compute_recency_decay(now - 28.0 * 86_400.0, now_ts=now, half_life_days=14.0),
        0.25,
        rel_tol=1e-9,
    )

    # Future timestamp / clock skew MUST clamp delta_t to 0 -> strictly <= 1.0.
    future = compute_recency_decay(now + 10.0 * 86_400.0, now_ts=now, half_life_days=14.0)
    assert future == 1.0

    # Non-finite or invalid timestamps / half-lives fail closed to 0.0.
    huge_int = 10**400
    for bad_ts in (float("nan"), float("inf"), float("-inf"), -5.0, True, huge_int):  # type: ignore[arg-type]
        assert compute_recency_decay(bad_ts, now_ts=now, half_life_days=14.0) == 0.0
    for bad_now in (float("nan"), float("inf"), float("-inf"), True, huge_int):  # type: ignore[arg-type]
        assert compute_recency_decay(now, now_ts=bad_now, half_life_days=14.0) == 0.0
    for bad_hl in (0.0, -7.0, float("nan"), float("inf"), True, huge_int):  # type: ignore[arg-type]
        assert compute_recency_decay(now, now_ts=now, half_life_days=bad_hl) == 0.0


def test_numeric_and_chain_min_confidence_guards_fail_closed() -> None:
    now = 1_760_000_000.0
    huge_int = 10**400
    model = MarkovTransitionModel()
    ctx = TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok", scope_id=derive_scope_id("/srv/demo"))
    model.observe(ctx, "Run targeted tests for app.py", now_ts=now)

    for bad_boost in (True, False, "bad", None, float("nan"), float("inf"), huge_int):
        scored = model.score_candidates(ctx, limit=3, now_ts=now, project_boost=bad_boost)  # type: ignore[arg-type]
        assert scored and scored[0].prompt == "Run targeted tests for app.py"
        svc = NextPromptService(half_life_days=bad_boost, project_boost=bad_boost, clock=lambda: now)  # type: ignore[arg-type]
        assert svc.predict(ctx, top_k=3)

    cand = PromptPrediction(
        prompt="Run targeted tests for app.py",
        reason="rule",
        confidence=0.85,
        source="rule",
        intent="test",
    )
    for bad_mc in (float("nan"), float("inf"), True, "bad", None, huge_int):
        assert predict_chain_next(cand, model, min_confidence=bad_mc, now_ts=now) is None  # type: ignore[arg-type]


def test_project_scope_digest_and_blending_with_legacy_store_compat(tmp_path: Path) -> None:
    sample_workspace = "/srv/acme/client-project-alpha"
    scope_a = derive_scope_id(sample_workspace)
    scope_a_norm = derive_scope_id(r"\srv\acme\client-project-alpha/")
    scope_b = derive_scope_id("/home/bob/other-repo")
    assert len(scope_a) == 16
    assert scope_a == scope_a_norm
    assert scope_a != scope_b
    assert "acme" not in scope_a
    assert "client-project-alpha" not in scope_a
    assert derive_scope_id("") == ""

    # Backward compatibility with Wave-11 JSON store lacking updated_at / scope_id.
    legacy_path = tmp_path / "legacy.json"
    legacy_payload = {
        "schema": STORE_SCHEMA,
        "turn_counter": 5,
        "entries": [
            {
                "prev_intent": "edit",
                "outcome": "ok",
                "tool_family": "edit",
                "next_intent": "test",
                "prompt": "Run legacy global test suite",
                "count": 3,
                "last_turn": 4,
            }
        ],
    }
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    store = JsonNextPromptStore(path=legacy_path)
    loaded = store.load()
    assert len(loaded) == 1
    assert loaded.entries()[0].prompt == "Run legacy global test suite"
    assert loaded.entries()[0].updated_at is None
    assert loaded.entries()[0].scope_id == ""

    # Corrupt non-finite updated_at is rejected fail-closed.
    assert (
        TransitionEntry.from_dict(
            {
                "prev_intent": "edit",
                "outcome": "ok",
                "tool_family": "edit",
                "next_intent": "test",
                "prompt": "Run bad timestamp entry",
                "count": 1,
                "last_turn": 1,
                "updated_at": float("nan"),
            }
        )
        is None
    )

    # Project-scoped recent habit beats stale global habit; fresh repo falls back to global.
    now = 1_760_000_000.0
    model = MarkovTransitionModel()
    ctx_a = TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok", workspace_hint=sample_workspace)
    ctx_b = TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok", workspace_hint="/home/bob/other-repo")
    # Global older habit (42 days old -> 1/8 weight).
    for _ in range(3):
        model.observe(
            TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok"),
            "Run stale global checks",
            now_ts=now - 42.0 * 86_400.0,
        )
    # Project A recent habit.
    model.observe(ctx_a, "Run project A fast tests", now_ts=now)
    # Project B has its own local habit (should not outrank A inside A).
    model.observe(ctx_b, "Run project B lint checks", now_ts=now)
    # Project C has no local history yet; global habit provides fallback.
    model.observe(
        TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok"),
        "Run fresh global smoke",
        now_ts=now,
    )

    out_path = tmp_path / "scoped.json"
    out_store = JsonNextPromptStore(path=out_path)
    out_store.save(model)
    raw_disk = out_path.read_text(encoding="utf-8")
    assert "acme" not in raw_disk.lower()
    assert "client-project-alpha" not in raw_disk.lower()
    assert scope_a in raw_disk

    reloaded = out_store.load()
    ranked_a = reloaded.score_candidates(ctx_a, limit=3, now_ts=now)
    assert ranked_a[0].prompt == "Run project A fast tests"

    # Brand-new workspace C falls back smoothly to global history.
    ctx_c = TurnContext(last_prompt="Edit app.py", last_tool="edit", outcome="ok", workspace_hint="/tmp/brand-new-repo")
    ranked_c = reloaded.score_candidates(ctx_c, limit=3, now_ts=now)
    assert ranked_c
    assert ranked_c[0].prompt == "Run fresh global smoke"


# ---------------------------------------------------------------------------
# Deliverable 3: Doctor CPLM sidecar header-only readiness check
# ---------------------------------------------------------------------------


def test_cplm_sidecar_check_valid_dirichlet_and_legacy_shapes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_path = tmp_path / "orrery.gguf"
    model_path.write_bytes(b"GGUF")
    sidecar = tmp_path / "orrery.gguf.cplm.safetensors"

    # Valid Dirichlet (1, 16) sidecar.
    _write_safetensors(sidecar, _valid_cplm_header(use_dirichlet=True, gate_shape=[1, 16]))
    t0 = time.perf_counter()
    res = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res["status"] == "ok"
    assert "csr_v1" in res["detail"]
    assert "dirichlet=True" in res["detail"]
    assert str(tmp_path) not in res["detail"]
    assert elapsed_ms < 25.0

    # Valid non-Dirichlet (1, 14) sidecar (dense_v1).
    _write_safetensors(sidecar, _valid_cplm_header(use_dirichlet=False, gate_shape=[1, 14], lex_format="dense_v1"))
    res_legacy = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_legacy["status"] == "ok"
    assert "dense_v1" in res_legacy["detail"]

    # Dirichlet shape mismatch (1, 14) when true -> fail + hint.
    _write_safetensors(sidecar, _valid_cplm_header(use_dirichlet=True, gate_shape=[1, 14]))
    res_bad_shape = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_bad_shape["status"] == "fail"
    assert "(1, 16)" in res_bad_shape["detail"]
    assert res_bad_shape.get("hint")

    # Non-Dirichlet shape mismatch (1, 16) when false -> fail.
    _write_safetensors(sidecar, _valid_cplm_header(use_dirichlet=False, gate_shape=[1, 16]))
    res_bad_shape2 = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_bad_shape2["status"] == "fail"
    assert "(1, 14)" in res_bad_shape2["detail"]

    # Invalid lex format -> fail.
    _write_safetensors(sidecar, _valid_cplm_header(lex_format="bogus_v9"))
    res_bad_fmt = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_bad_fmt["status"] == "fail"
    assert "orrery_cplm_lex_format" in res_bad_fmt["detail"]

    # Invalid Dirichlet flag omits secondary shape mismatch noise.
    bad_dir_header = _valid_cplm_header(gate_shape=[1, 14])
    bad_dir_header["__metadata__"]["orrery_cplm_use_dirichlet_backoff"] = "maybe"
    _write_safetensors(sidecar, bad_dir_header)
    res_bad_dir = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_bad_dir["status"] == "fail"
    assert "orrery_cplm_use_dirichlet_backoff" in res_bad_dir["detail"]
    assert "shape mismatch" not in res_bad_dir["detail"]

    # High-rank shape error is bounded cleanly.
    _write_safetensors(sidecar, _valid_cplm_header(use_dirichlet=True, gate_shape=[1] * 12))
    res_high_rank = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_high_rank["status"] == "fail"
    assert "rank-12 shape" in res_high_rank["detail"]

    # Non-.safetensors explicit sidecar path is rejected fail-closed.
    not_st = tmp_path / "wrong_ext.bin"
    not_st.write_bytes(b"NOPE")
    res_ext = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(not_st)})
    assert res_ext["status"] == "fail"
    assert ".safetensors" in res_ext["detail"]

    # Missing optional sidecar when GGUF configured -> warn.
    sidecar.unlink()
    res_missing = sonder_doctor.check_cplm_sidecar(env={"SONDER_ORRERY_MODEL_PATH": str(model_path)})
    assert res_missing["status"] == "warn"
    assert res_missing.get("hint")
    assert str(tmp_path) not in res_missing["detail"]

    # Unconfigured -> skipped.
    monkeypatch.delenv("SONDER_ORRERY_MODEL_PATH", raising=False)
    monkeypatch.delenv("SONDER_CPLM_SIDECAR_PATH", raising=False)
    assert sonder_doctor.check_cplm_sidecar(env={})["status"] == "skipped"


def test_cplm_sidecar_rejects_oversized_corrupt_symlink_and_never_mmaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mmap as mmap_mod

    def _forbid_mmap(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cplm sidecar check must never mmap")

    monkeypatch.setattr(mmap_mod, "mmap", _forbid_mmap)

    sidecar = tmp_path / "model.gguf.cplm.safetensors"

    # Oversized header (> 4 MiB) -> fail immediately without reading tensor body.
    _write_safetensors(sidecar, _valid_cplm_header(), header_len_override=5 * 1024 * 1024)
    res_big = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(sidecar)})
    assert res_big["status"] == "fail"
    assert "4 MiB" in res_big["detail"]

    # Corrupt JSON / truncated file -> fail.
    sidecar.write_bytes(struct.pack("<Q", 12) + b"{not-json!!!")
    res_corrupt = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(sidecar)})
    assert res_corrupt["status"] == "fail"

    # Non-finite JSON constant in header -> fail.
    raw_nan = b'{"__metadata__":{"orrery_cplm_dim":NaN}}'
    sidecar.write_bytes(struct.pack("<Q", len(raw_nan)) + raw_nan)
    res_nan = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(sidecar)})
    assert res_nan["status"] == "fail"

    # Zero tensor body reads verification: spy on os.read total bytes read.
    valid_header = _valid_cplm_header(use_dirichlet=True, gate_shape=[1, 16])
    raw_hdr = json.dumps(valid_header, separators=(",", ":")).encode("utf-8")
    large_body = b"Z" * 131_072
    sidecar.write_bytes(struct.pack("<Q", len(raw_hdr)) + raw_hdr + large_body)
    bytes_read = 0
    real_read = os.read

    def _counting_read(fd: int, n: int) -> bytes:
        nonlocal bytes_read
        chunk = real_read(fd, n)
        bytes_read += len(chunk)
        return chunk

    monkeypatch.setattr(os, "read", _counting_read)
    res_zero_body = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(sidecar)})
    assert res_zero_body["status"] == "ok"
    assert bytes_read == 8 + len(raw_hdr)

    # Symlink outside parent directory -> fail (skip only if OS blocks symlink creation).
    outside_dir = tmp_path / "outside"
    inside_dir = tmp_path / "inside"
    outside_dir.mkdir()
    inside_dir.mkdir()
    outside_file = outside_dir / "real.cplm.safetensors"
    _write_safetensors(outside_file, valid_header)
    link_path = inside_dir / "linked.gguf.cplm.safetensors"
    try:
        link_path.symlink_to(outside_file)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit unprivileged symlink creation")
    res_sym = sonder_doctor.check_cplm_sidecar(env={"SONDER_CPLM_SIDECAR_PATH": str(link_path)})
    assert res_sym["status"] == "fail"
    assert "symlink" in res_sym["detail"].lower() or "outside" in res_sym["detail"].lower()


def test_cplm_sidecar_redacts_paths_and_canaries_in_doctor_fix_hints(tmp_path: Path) -> None:
    canary_marker = "REDACT_CANARY_ALPHA_99"
    sidecar = tmp_path / f"bad-{canary_marker}.gguf.cplm.safetensors"
    _write_safetensors(sidecar, {"__metadata__": {"orrery_cplm_lex_format": canary_marker}})

    def _redact(text: str) -> str:
        return text.replace(canary_marker, "[REDACTED]").replace(str(tmp_path), "<workspace>")

    res = sonder_doctor.check_cplm_sidecar(
        env={"SONDER_CPLM_SIDECAR_PATH": str(sidecar)},
        redactor=_redact,
    )
    assert res["status"] == "fail"
    assert canary_marker not in res["detail"]
    assert canary_marker not in res.get("hint", "")
    assert str(tmp_path) not in res["detail"]
    assert str(tmp_path) not in res.get("hint", "")

    report = redact_report({"overall": "fail", "checks": [{"name": "cplm_sidecar", **res}]}, redact=_redact)
    hints = collect_fix_hints(report, redact=_redact)
    rendered = render_fix_hints(report, redact=_redact)
    assert len(hints) == 1
    assert hints[0]["name"] == "cplm_sidecar"
    assert canary_marker not in json.dumps(hints)
    assert canary_marker not in rendered
    assert str(tmp_path) not in rendered
