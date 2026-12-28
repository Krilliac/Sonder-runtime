"""Wave-15P Runtime tests: kv_prefix_revoke/1 wire emitter, MCP acceleration_status,
authorized_scope=None prepacker masking, SI lazy_tree2 projection, and 4 Wave-12 AST orphans.

Strict 0 ``mmap.__new__`` calls enforced via fixture-scoped ``sys.addaudithook``.
CPU-only, zero GPU/network probes, pure LF, zero hardcoded user paths.
"""
from __future__ import annotations

import os

os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["HIP_VISIBLE_DEVICES"] = ""
os.environ["ROCR_VISIBLE_DEVICES"] = ""
os.environ["OMP_NUM_THREADS"] = "2"

import hashlib
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime.adapters.command_catalog import _CATEGORY_BY_TOOL, _READ_ONLY
from sonder_runtime.adapters.evaluation_corpus import BoundedEvaluationCorpusScanner
from sonder_runtime.adapters.evaluation_failure_corpus import JsonMinimizedFailureStore
from sonder_runtime.adapters.filesystem import file_ops
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    KV_PREFIX_REVOKE_PATH,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_cplm_diagnostics,
)
from sonder_runtime.adapters.memory_store import connect as memory_connect
from sonder_runtime.adapters.observability.observatory_producer import ObservatoryProducer
from sonder_runtime.adapters.persistence.sqlite.memory_replication import (
    SQLiteMemoryReplicationJournal,
)
from sonder_runtime.adapters.persistence.sqlite.authoritative_memory import (
    SQLiteAuthoritativeFactSource,
)
from sonder_runtime.application.evaluation.proposal_lifecycle import ProposalLifecycle
from sonder_runtime.application.evaluation.trajectory_replay import (
    TrajectoryRecord,
    TrajectoryStep,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import RePromptWakeupService
from sonder_runtime.application.observability.acceleration_status import (
    ACCELERATION_STATUS_SCHEMA,
    build_acceleration_status,
    format_acceleration_status,
)
from sonder_runtime.application.ports.speculative_turn_prepacker import (
    PackScope,
    PreparedPrefix,
    RedactionPolicy,
    Selection,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    KV_PREFIX_HOOK_EVENT,
    KV_PREFIX_REVOKE_MAX_BYTES,
    KV_PREFIX_REVOKE_SCHEMA,
    FleetPressure,
    NextPromptKvPrefixHook,
    P4Decision,
    build_canonical_kv_prefix_revoke_json,
    principal_sha256_for,
    scope_sha256,
)
from sonder_runtime.application.prediction.p4_conformal_gate import (
    CalibrationBinding,
    P4ConformalCalibrationGate,
)
from sonder_runtime.bootstrap.acceleration_agent_tools import (
    register as register_acceleration_tool,
    run_acceleration_status,
)
from sonder_runtime.bootstrap.acceleration_status import collect_acceleration_status
from sonder_runtime.bootstrap.evaluation import HostEvaluationService
from sonder_runtime.domain.tools.builtin_traits import builtin_traits
from sonder_runtime.domain.tools.traits import TriState
from sonder_runtime.interfaces.http.facades import work_runs as work_runs_facade
from sonder_runtime.interfaces.http.work_runs import WorkRunner, _Run

_MMAP_HOOK_INSTALLED = False
_MMAP_EVENTS: list[str] = []


def _audit_mmap(event: str, _args: tuple[object, ...]) -> None:
    if event == "mmap.__new__":
        _MMAP_EVENTS.append(event)


@pytest.fixture(autouse=True)
def _zero_mmap_guard():
    global _MMAP_HOOK_INSTALLED
    if not _MMAP_HOOK_INSTALLED:
        sys.addaudithook(_audit_mmap)
        _MMAP_HOOK_INSTALLED = True
    before = len(_MMAP_EVENTS)
    yield
    assert len(_MMAP_EVENTS) == before, "unexpected mmap.__new__ during Wave-15P runtime test"


class _StubPrepacker:
    def __init__(self, prefix: PreparedPrefix | None, *, block_count: int = 4, dirty_blocks: int = 1) -> None:
        self._prefix = prefix
        self._block_count = block_count
        self._dirty_blocks = dirty_blocks
        self.status_calls = 0

    def current_prefix(self, scope: PackScope, selection: Selection, policy: RedactionPolicy) -> PreparedPrefix | None:
        return self._prefix

    def status_snapshot(self) -> dict[str, object]:
        self.status_calls += 1
        return {
            "status": "warm",
            "dirty_blocks": self._dirty_blocks,
            "block_count": self._block_count,
            "cold_reads": 4,
            "hot_reads": 12,
            "link_domain_closed": True,
        }


def _make_prefix(revision: int = 1, text: bytes = b"prefix-bytes") -> PreparedPrefix:
    digest = hashlib.sha256(text).hexdigest()
    return PreparedPrefix(
        chunks=(text,),
        wire_length=len(text),
        prefix_sha256=digest,
        estimated_shared_tokens=(len(text) + 3) // 4,
        token_table={},
        revision=revision,
    )


def _make_gateway_and_recorder(
    *,
    base_url: str = "http://127.0.0.1:11437",
    status: int = 200,
    error_headers: dict[str, str] | None = None,
    exc: Exception | None = None,
) -> tuple[SonderInferenceGateway, list[tuple[str, bytes, dict[str, str], float]]]:
    recorded: list[tuple[str, bytes, dict[str, str], float]] = []

    def _raw_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        recorded.append((url, body, dict(headers), timeout))
        if exc is not None:
            raise exc
        return status, b'{"ok":true}', error_headers

    cfg = SonderInferenceConfig(base_url=base_url, model="default", allow_remote=True)
    gw = SonderInferenceGateway(config=cfg, raw_post_transport=_raw_post)
    return gw, recorded


# ---------------------------------------------------------------------------
# Group A — Canonical sonder.runtime.kv_prefix_revoke/1 Wire Emitter
# ---------------------------------------------------------------------------


def test_group_a_canonical_revoke_json_exact_format_and_validation() -> None:
    p_hex = principal_sha256_for("local")
    s_hex = "ab" * 32
    raw = build_canonical_kv_prefix_revoke_json(
        principal_sha256=p_hex,
        scope_sha256=s_hex,
        minimum_generation=7,
    )
    expected = (
        '{"minimum_generation":7,'
        f'"principal_sha256":"{p_hex}",'
        f'"schema":"{KV_PREFIX_REVOKE_SCHEMA}",'
        f'"scope_sha256":"{s_hex}"}}'
    )
    assert raw == expected
    assert len(raw.encode("ascii")) <= KV_PREFIX_REVOKE_MAX_BYTES
    assert " " not in raw and "\n" not in raw and "\r" not in raw

    # Reject malformed digests and generations.
    for bad_hex in ("", "A" * 64, "a" * 63, "a" * 65, "g" * 64):
        with pytest.raises(ValueError):
            build_canonical_kv_prefix_revoke_json(
                principal_sha256=bad_hex, scope_sha256=s_hex, minimum_generation=1
            )
        with pytest.raises(ValueError):
            build_canonical_kv_prefix_revoke_json(
                principal_sha256=p_hex, scope_sha256=bad_hex, minimum_generation=1
            )
    for bad_gen in (True, False, 0, -1, 1 << 63, 1.5, "1"):
        with pytest.raises(ValueError):
            build_canonical_kv_prefix_revoke_json(
                principal_sha256=p_hex,
                scope_sha256=s_hex,
                minimum_generation=bad_gen,  # type: ignore[arg-type]
            )


def test_group_a_gateway_revoke_kv_prefix_hint_wire_and_fail_closed() -> None:
    p_hex = "11" * 32
    s_hex = "22" * 32

    gw, recorded = _make_gateway_and_recorder()
    assert gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex,
        scope_sha256=s_hex,
        minimum_generation=4,
        model_id="qwen3",
    ) is True
    assert len(recorded) == 1
    url, body, headers, timeout = recorded[0]
    assert url == f"http://127.0.0.1:11437{KV_PREFIX_REVOKE_PATH}"
    assert body.decode("ascii") == build_canonical_kv_prefix_revoke_json(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=4
    )
    assert headers["Content-Type"] == "application/json"
    assert 0.05 <= timeout <= 2.0
    assert gw.kv_prefix_revoke_stats() == {
        "kv_prefix_revocations_emitted": 1,
        "last_revoke_generation": 4,
    }

    # Malformed inputs fail closed without emitting HTTP.
    assert gw.revoke_kv_prefix_hint(
        principal_sha256="BAD", scope_sha256=s_hex, minimum_generation=5
    ) is False
    assert gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=0
    ) is False
    assert gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=5, model_id="bad\nmodel"
    ) is False
    assert len(recorded) == 1

    # Non-loopback gateway fails closed without emitting HTTP.
    remote_gw, remote_rec = _make_gateway_and_recorder(base_url="https://example.invalid:11437")
    assert remote_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=2
    ) is False
    assert remote_rec == []

    # HTTP error and refused loopback never raise and never increment counters.
    err_gw, _ = _make_gateway_and_recorder(status=503, error_headers={"Retry-After": "1"})
    assert err_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=3
    ) is False
    assert err_gw.kv_prefix_revoke_stats()["kv_prefix_revocations_emitted"] == 0

    down_gw, _ = _make_gateway_and_recorder(exc=ConnectionRefusedError("refused"))
    assert down_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=3
    ) is False
    assert down_gw.kv_prefix_revoke_stats()["kv_prefix_revocations_emitted"] == 0

    # R1 fix #1: authenticated loopback SI sends Authorization: Bearer <api_key>
    # and strips any configured path prefix down to /v1/sonder/kv-prefix/revoke.
    auth_rec: list[tuple[str, bytes, dict[str, str], float]] = []

    def _auth_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        auth_rec.append((url, body, dict(headers), timeout))
        return 200, b'{"ok":true}', None

    auth_cfg = SonderInferenceConfig(
        base_url="http://127.0.0.1:18080/custom/prefix",
        model="default",
        api_key="test-token-123",
    )
    auth_gw = SonderInferenceGateway(config=auth_cfg, raw_post_transport=_auth_post)
    assert auth_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=9
    ) is True
    assert len(auth_rec) == 1
    assert auth_rec[0][0] == "http://127.0.0.1:18080/v1/sonder/kv-prefix/revoke"
    assert auth_rec[0][2]["Authorization"] == "Bearer test-token-123"

    # Non-loopback with api_key must still fail closed without sending token.
    non_lb_rec: list[tuple[str, bytes, dict[str, str], float]] = []
    non_lb_cfg = SonderInferenceConfig(
        base_url="https://example.invalid:18080",
        model="default",
        api_key="test-token-123",
        allow_remote=True,
    )
    non_lb_gw = SonderInferenceGateway(
        config=non_lb_cfg,
        raw_post_transport=lambda u, b, h, t: (non_lb_rec.append((u, b, dict(h), t)) or (200, b"{}", None)),
    )
    assert non_lb_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=9
    ) is False
    assert non_lb_rec == []

    # R2 fix #1: env SONDER_INFERENCE_API_KEY attaches ONLY when origin matches configured SI URL,
    # never leaked to an unrelated loopback settings_override port with api_key="".
    env_map = {
        "SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:18080",
        "SONDER_INFERENCE_API_KEY": "env-secret-tok",
    }
    match_rec: list[tuple[str, bytes, dict[str, str], float]] = []
    match_gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"),
        env=env_map,
        raw_post_transport=lambda u, b, h, t: (match_rec.append((u, b, dict(h), t)) or (200, b"{}", None)),
    )
    assert match_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=1
    ) is True
    assert match_rec[0][2]["Authorization"] == "Bearer env-secret-tok"

    other_rec: list[tuple[str, bytes, dict[str, str], float]] = []
    other_gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18081", model="default"),
        env=env_map,
        raw_post_transport=lambda u, b, h, t: (other_rec.append((u, b, dict(h), t)) or (200, b"{}", None)),
    )
    assert other_gw.revoke_kv_prefix_hint(
        principal_sha256=p_hex, scope_sha256=s_hex, minimum_generation=1
    ) is True
    assert "Authorization" not in other_rec[0][2]


def test_group_a_hook_reprompt_scope_switch_and_p4_disarm_emit_revoke(tmp_path: Path) -> None:
    gw, recorded = _make_gateway_and_recorder()
    scope = PackScope("local", str(tmp_path), "sess-1", "pref-1")
    scope_hex = scope_sha256(scope)
    principal_hex = principal_sha256_for("local")

    class _GatewaySink:
        def try_pin(self, hint: object) -> bool:
            return True

        def revoke(self, s_sha: str, gen: int) -> None:
            raise AssertionError("revoke_hint should be preferred when present")

        def revoke_hint(
            self,
            *,
            principal_sha256: str,
            scope_sha256: str,
            minimum_generation: int,
        ) -> bool:
            return gw.revoke_kv_prefix_hint(
                principal_sha256=principal_sha256,
                scope_sha256=scope_sha256,
                minimum_generation=minimum_generation,
            )

    clock = [1000]
    prefix = _make_prefix(revision=1)
    prepacker = _StubPrepacker(prefix)
    selection = Selection(epoch=1, names=("main.py",))
    policy = RedactionPolicy(epoch=1, redact=lambda s: s)
    binding = CalibrationBinding(
        scope_sha256=scope_hex,
        model_id="qwen3",
        tokenizer_id="tok-v1",
        template_id="tpl-v1",
        selection_epoch=1,
        policy_epoch=1,
    )
    gate = P4ConformalCalibrationGate(binding=binding)
    hook = NextPromptKvPrefixHook(
        scope,
        prepacker,  # type: ignore[arg-type]
        lambda: FleetPressure("NORMAL", True, 0, 0, clock[0], epoch=1),
        _GatewaySink(),
        clock_ms=lambda: clock[0],
        gate=gate,
    )
    svc = RePromptWakeupService(auto_start_watcher=False, journal_path=tmp_path / "rp.json")
    try:
        svc.bind_kv_prefix_hook(hook, scope, authorized_scope=("local", "proj-a", "default"))
        svc.reprompt_recipe(
            principal="local",
            project="proj-a",
            goal="default",
            line=f"/hooks add kv1 {KV_PREFIX_HOOK_EVENT}",
        )

        # Scope switch must emit canonical kv_prefix_revoke/1 with principal+scope+gen.
        svc.update_kv_prefix_authorized_scope(("local", "proj-b", "default"))
        assert len(recorded) == 1
        payload1 = json.loads(recorded[0][1].decode("ascii"))
        assert payload1["schema"] == KV_PREFIX_REVOKE_SCHEMA
        assert payload1["principal_sha256"] == principal_hex
        assert payload1["scope_sha256"] == scope_hex
        assert payload1["minimum_generation"] >= 2

        # Re-enable and disarm via gate.invalidate() -> must emit another revoke.
        hook.command(f"/hooks add kv1 {KV_PREFIX_HOOK_EVENT}", scope)
        gate.invalidate("drift")
        assert len(recorded) == 2
        payload2 = json.loads(recorded[1][1].decode("ascii"))
        assert payload2["minimum_generation"] > payload1["minimum_generation"]

        # Non-calibrated hook pin -> S-KV-STALE-HINT decline revokes live pin.
        hook2 = NextPromptKvPrefixHook(
            scope,
            prepacker,  # type: ignore[arg-type]
            lambda: FleetPressure("NORMAL", True, 0, 0, clock[0], epoch=1),
            _GatewaySink(),
            clock_ms=lambda: clock[0],
        )
        hook2.command(f"/hooks add kv2 {KV_PREFIX_HOOK_EVENT}", scope)
        good_dec = P4Decision(
            action="implement",
            confidence=0.99,
            calibrated_precision=0.99,
            fdr_upper_bound=0.01,
            calibration_id="cal-ok",
            scope_sha256=scope_hex,
            selection_epoch=1,
            policy_epoch=1,
            revision=1,
            observed_at_ms=clock[0],
            proactive_allowed=True,
            calibration_valid=True,
            prefetch_hint="ctx_pack",
        )
        assert hook2.when_idle(selection, policy, good_dec) is not None
        clock[0] += 100
        assert hook2.when_idle(selection, policy, object()) is None
        assert len(recorded) == 3
        payload3 = json.loads(recorded[2][1].decode("ascii"))
        assert payload3["schema"] == KV_PREFIX_REVOKE_SCHEMA
        assert payload3["principal_sha256"] == principal_hex
        assert payload3["scope_sha256"] == scope_hex
        assert gw.kv_prefix_revoke_stats()["kv_prefix_revocations_emitted"] == 3
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# Group B — Prepacker Masking, lazy_tree2 Projection, MCP Tool, Observatory
# ---------------------------------------------------------------------------


def test_group_b_authorized_scope_none_masks_prewarm_and_prepacker(tmp_path: Path) -> None:
    scope = PackScope("local", str(tmp_path), "sess-m", "pref-m")
    prepacker = _StubPrepacker(_make_prefix())
    hook = NextPromptKvPrefixHook(
        scope,
        prepacker,  # type: ignore[arg-type]
        lambda: FleetPressure("NORMAL", True, 0, 0, 0, epoch=1),
        SimpleNamespace(try_pin=lambda _h: False, revoke=lambda _s, _g: None),
    )
    svc = RePromptWakeupService(auto_start_watcher=False, journal_path=tmp_path / "mask.json")
    try:
        svc.bind_kv_prefix_hook(hook, scope, authorized_scope=("local", "proj-a", "default"))
        masked = collect_acceleration_status(
            reprompt_service=svc,
            authorized_scope=None,
            prepacker=prepacker,
        )
        assert masked["authorized_scope_ok"] is False
        assert masked["prewarm"]["status"] == "unauthorized_scope"
        assert masked["prewarm"]["authorized"] is False
        assert masked["prewarm"]["lease_state"] == "masked"
        assert masked["prepacker"]["status"] == "disabled"
        assert masked["prepacker"]["block_count"] == 0
        assert masked["prepacker"]["dirty_blocks"] == 0
        assert masked["prepacker"]["cold_reads"] == 0
        assert masked["prepacker"]["hot_reads"] == 0
        assert prepacker.status_calls == 0

        # Standalone mode (reprompt_service=None) still reads prepacker.
        standalone = collect_acceleration_status(reprompt_service=None, prepacker=prepacker)
        assert standalone["authorized_scope_ok"] is True
        assert standalone["prepacker"]["status"] == "warm"
        assert standalone["prepacker"]["block_count"] == 4
        assert prepacker.status_calls == 1
    finally:
        svc.close()


def test_group_b_cplm_tree2_lazy_projection_and_validation() -> None:
    sha = "a1b2c3d4" * 8
    doc_full = {
        "diagnostics": {
            "cplm": {
                "tree2_budget_active": True,
                "tree2_budget_schema": "cplm_tree2_budget_controller_v1",
                "tree2_draft_active": False,
                "richgate_schema": "richgate_v1",
                "tree2_lazy_active": True,
                "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                "tree2_lazy_sha256": sha,
                "lazy_tree2": {
                    "calls": 10,
                    "ordinary_b1": 4,
                    "root_b2": 3,
                    "preview_evals": 2,
                    "greedy_fixed_b3_plus": 1,
                    "fallback_uncalibrated": 0,
                },
            }
        }
    }
    parsed = parse_cplm_diagnostics(doc_full)
    assert parsed is not None
    assert parsed["tree2_lazy_active"] is True
    assert parsed["tree2_lazy_schema"] == "cplm_tree2_lazy_pregate_v1"
    assert parsed["tree2_lazy_sha256"] == sha
    assert parsed["lazy_tree2"] == {
        "calls": 10,
        "ordinary_b1": 4,
        "root_b2": 3,
        "preview_evals": 2,
        "greedy_fixed_b3_plus": 1,
        "fallback_uncalibrated": 0,
    }

    # Wave-15O compat: omitted greedy_fixed_b3_plus defaults to 0; diag-level lazy_tree2 accepted.
    doc_compat = {
        "diagnostics": {
            "cplm": {
                "tree2_lazy_active": False,
                "tree2_lazy_schema": "wrong_schema",
                "tree2_lazy_sha256": "BAD",
            },
            "lazy_tree2": {
                "calls": 5,
                "ordinary_b1": 3,
                "root_b2": 1,
                "preview_evals": 1,
                "fallback_uncalibrated": 0,
            },
        }
    }
    compat = parse_cplm_diagnostics(doc_compat)
    assert compat is not None
    assert compat["tree2_lazy_active"] is False
    assert compat["tree2_lazy_schema"] is None
    assert compat["tree2_lazy_sha256"] is None
    assert compat["lazy_tree2"]["greedy_fixed_b3_plus"] == 0

    # Reject unknown key, bool int, negative, overflow >= 2**63, and conservation-sum mismatch.
    for bad_lazy in (
        {"calls": 1, "ordinary_b1": 1, "root_b2": 0, "preview_evals": 0, "fallback_uncalibrated": 0, "extra": 0},
        {"calls": True, "ordinary_b1": 1, "root_b2": 0, "preview_evals": 0, "fallback_uncalibrated": 0},
        {"calls": -1, "ordinary_b1": 0, "root_b2": 0, "preview_evals": 0, "fallback_uncalibrated": 0},
        {"calls": 1 << 63, "ordinary_b1": 0, "root_b2": 0, "preview_evals": 0, "fallback_uncalibrated": 0},
        {"calls": 9, "ordinary_b1": 1, "root_b2": 1, "preview_evals": 0, "greedy_fixed_b3_plus": 0, "fallback_uncalibrated": 0},
    ):
        bad_doc = {"diagnostics": {"cplm": {"lazy_tree2": bad_lazy}}}
        assert parse_cplm_diagnostics(bad_doc)["lazy_tree2"] is None

    # R1 fix #2: build_acceleration_status also rejects lazy_tree2 sum mismatch & enforces prepacker bounds.
    bad_norm = build_acceleration_status(
        prepacker={"status": "warm", "block_count": 20, "dirty_blocks": 5},
        sonder_inference={
            "available": True,
            "cplm": {
                "lazy_tree2": {
                    "calls": 7,
                    "ordinary_b1": 1,
                    "root_b2": 1,
                    "preview_evals": 0,
                    "greedy_fixed_b3_plus": 0,
                    "fallback_uncalibrated": 0,
                }
            },
        },
    )
    assert bad_norm["prepacker"]["status"] == "disabled"
    assert bad_norm["prepacker"]["block_count"] == 0
    assert bad_norm["sonder_inference"]["cplm"]["lazy_tree2"] is None
    clamped = build_acceleration_status(
        prepacker={"status": "warm", "block_count": 4, "dirty_blocks": 9},
    )
    assert clamped["prepacker"]["block_count"] == 4
    assert clamped["prepacker"]["dirty_blocks"] == 4
    clamped_zero = build_acceleration_status(
        prepacker={"status": "warm", "block_count": 0, "dirty_blocks": 3},
    )
    assert clamped_zero["prepacker"]["dirty_blocks"] == 0

    # End-to-end projection through build_acceleration_status / format_acceleration_status.
    snap = HealthSnapshot(
        base_url="http://127.0.0.1:11437",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=1.0,
        document=doc_full,
    )
    report = collect_acceleration_status(health_snapshot=snap)
    assert report["sonder_inference"]["cplm"]["tree2_lazy_active"] is True
    assert report["sonder_inference"]["cplm"]["tree2_lazy_sha256"] == sha
    assert report["sonder_inference"]["cplm"]["lazy_tree2"]["greedy_fixed_b3_plus"] == 1
    rendered = format_acceleration_status(report, as_json=False)
    assert "tree2_lazy_active=True" in rendered
    assert "cplm_tree2_lazy_pregate_v1" in rendered
    assert "greedy_fixed_b3_plus=1" in rendered


def test_group_b_mcp_acceleration_status_tool_and_observatory_emitter() -> None:
    registered: dict[str, Any] = {}
    recorded_calls: list[tuple[str, bool]] = []

    class _FakeMcp:
        def tool(self):
            def _dec(fn):
                registered[fn.__name__] = fn
                return fn
            return _dec

    fake_gw = SimpleNamespace(
        cached_health=lambda: HealthSnapshot(
            base_url="http://127.0.0.1:11437",
            state="ready",
            detail="ok",
            checked_at=datetime.now(timezone.utc),
            checked_monotonic=1.0,
            document={
                "diagnostics": {
                    "cplm": {
                        "tree2_lazy_active": True,
                        "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                    }
                }
            },
        )
    )
    register_acceleration_tool(
        _FakeMcp(),
        lambda name, _args, *, ok, **_kw: recorded_calls.append((name, ok)),
        gateway=fake_gw,
    )
    assert "acceleration_status" in registered
    raw = registered["acceleration_status"]()
    parsed = json.loads(raw)
    assert parsed["schema"] == ACCELERATION_STATUS_SCHEMA
    assert parsed["sonder_inference"]["cplm"]["tree2_lazy_active"] is True
    assert recorded_calls == [("acceleration_status", True)]

    # R2 fix #2 & #3: runtime provider resolves _APP_GRAPH.model_gateway -> SonderInferenceGateway
    # without explicit gateway=..., and revoke_kv_prefix_hint routes through _APP_GRAPH too.
    live_rec: list[tuple[str, bytes, dict[str, str], float]] = []
    live_gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18082", model="default", api_key="live-tok"),
        raw_post_transport=lambda u, b, h, t: (live_rec.append((u, b, dict(h), t)) or (200, b"{}", None)),
    )
    live_gw._health_cache = HealthSnapshot(
        base_url="http://127.0.0.1:18082",
        state="ready",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=1.0,
        document={
            "diagnostics": {
                "cplm": {
                    "tree2_lazy_active": True,
                    "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                    "lazy_tree2": {
                        "calls": 2,
                        "ordinary_b1": 1,
                        "root_b2": 1,
                        "preview_evals": 0,
                        "greedy_fixed_b3_plus": 0,
                        "fallback_uncalibrated": 0,
                    },
                }
            }
        },
    )
    fake_rt = SimpleNamespace(_APP_GRAPH=SimpleNamespace(model_gateway=SimpleNamespace(_inner=live_gw)))
    reg2: dict[str, Any] = {}

    class _FakeMcp2:
        def tool(self):
            def _dec(fn):
                reg2[fn.__name__] = fn
                return fn
            return _dec

    register_acceleration_tool(_FakeMcp2(), None, runtime=lambda: fake_rt)
    rt_payload = json.loads(reg2["acceleration_status"]())
    assert rt_payload["sonder_inference"]["cplm"]["tree2_lazy_active"] is True
    assert rt_payload["sonder_inference"]["cplm"]["lazy_tree2"]["calls"] == 2

    from sonder_runtime.bootstrap.acceleration_status import revoke_kv_prefix_hint as rt_revoke

    assert rt_revoke(
        principal_sha256="aa" * 32,
        scope_sha256="bb" * 32,
        minimum_generation=5,
        owner=fake_rt,
    ) is True
    assert len(live_rec) == 1
    assert live_rec[0][0] == "http://127.0.0.1:18082/v1/sonder/kv-prefix/revoke"
    assert live_rec[0][2]["Authorization"] == "Bearer live-tok"
    assert live_gw.kv_prefix_revoke_stats() == {
        "kv_prefix_revocations_emitted": 1,
        "last_revoke_generation": 5,
    }

    traits = builtin_traits("acceleration_status")
    assert traits.read_only is TriState.TRUE
    assert traits.destructive is TriState.FALSE
    assert traits.idempotent is TriState.TRUE
    assert traits.open_world is TriState.FALSE
    assert "acceleration_status" in _READ_ONLY
    assert _CATEGORY_BY_TOOL["acceleration_status"] == "system"

    # ObservatoryProducer.emit_acceleration_status scrubs paths and rejects bad schemas.
    producer = ObservatoryProducer(version="test-15p", instance_hex="0123456789ab")
    sub = producer.subscribe(since_now=False)
    try:
        noisy_report = build_acceleration_status(
            npu_diagnostics_line=r"off Z:\example_dir\secret\model.bin https://user:pw@example.invalid/x",
            pool_capability_lines=[r"pool Z:\example_dir\secret\path ok"],
        )
        assert producer.emit_acceleration_status(noisy_report, session_id="s-1") is True
        assert producer.emit_acceleration_status({"schema": "wrong/1"}) is False
        assert producer.emit_acceleration_status({**noisy_report, "extra": 1}) is False
        # R1 fix #4: preserve authorized_scope_ok=False invariant (reject missing/mismatched prewarm).
        assert producer.emit_acceleration_status({**noisy_report, "prewarm": None}) is False
        assert producer.emit_acceleration_status({**noisy_report, "authorized_scope_ok": False}) is False
        assert producer.emit_acceleration_status({**noisy_report, "authorized_scope_ok": "yes"}) is False
        masked_ok = build_acceleration_status(
            prewarm={"status": "unauthorized_scope", "authorized": False, "lease_state": "masked"},
        )
        assert masked_ok["authorized_scope_ok"] is False
        assert producer.emit_acceleration_status(masked_ok, session_id="s-2") is True
        batch = sub.next_batch(0.1)
        assert len(batch.events) == 2
        envelope = json.loads(batch.events[0].line)
        assert envelope["event_type"] == "runtime.acceleration.status"
        attr = envelope["attributes"]["acceleration_status"]
        assert attr["schema"] == ACCELERATION_STATUS_SCHEMA
        assert "secret" not in attr["npu_diagnostics"].lower()
        assert "user:pw" not in attr["npu_diagnostics"].lower()
        masked_env = json.loads(batch.events[1].line)
        assert masked_env["attributes"]["acceleration_status"]["authorized_scope_ok"] is False
    finally:
        sub.close()

    # run_acceleration_status helper keeps scope masking intact.
    masked = run_acceleration_status(
        reprompt_service=SimpleNamespace(kv_prefix_status_summary=lambda **_kw: {"status": "ok", "authorized": True}),
        authorized_scope=None,
        prepacker=_StubPrepacker(_make_prefix()),
    )
    assert masked["authorized_scope_ok"] is False
    assert masked["prepacker"]["status"] == "disabled"


# ---------------------------------------------------------------------------
# Group C — All 4 Wave-12 Runtime AST Orphans via Real Production Callers
# ---------------------------------------------------------------------------


def test_group_c_orphan1_work_runner_slots_in_use_capacity_snapshot() -> None:
    store = SimpleNamespace(
        recent=lambda *, owner_scope, limit=20: [],
        get=lambda _id, *, owner_scope=None: None,
        cancel=lambda _id, *, owner_scope=None: None,
    )
    effects = SimpleNamespace(Fence=lambda *a, **kw: None)
    runner = WorkRunner(
        store=store,
        effects=effects,
        max_running=4,
        max_live=8,
        thread_factory=threading.Thread,
    )
    active = _Run("wr-" + "a" * 32, time.monotonic() + 60.0)
    parked = _Run("wr-" + "b" * 32, time.monotonic() + 60.0)
    parked.parked = True
    runner._runs[active.run_id] = active
    runner._runs[parked.run_id] = parked

    cap = runner.capacity_snapshot()
    assert cap == {
        "running_count": 2,
        "slots_in_use": 1,
        "parked_on_approval": 1,
        "max_running": 4,
        "max_live": 8,
    }

    sent: list[tuple[dict[str, Any], int]] = []
    handler = SimpleNamespace(
        _send_json_payload=lambda payload, status=200, **_kw: sent.append((payload, status)),
        _send_auth_error=lambda: sent.append(({"auth": False}, 401)),
    )
    served = work_runs_facade.serve_request(
        handler,
        "GET",
        "/v1/work-runs",
        {"authorized": True},
        runner=runner,
        developer_authorized=lambda _ctx: True,
        principal_of=lambda _ctx: "dev-1",
        store_errors=(OSError,),
        log=SimpleNamespace(error=lambda *_a, **_kw: None),
    )
    assert served is True
    assert sent[0][1] == 200
    assert sent[0][0]["capacity"] == cap


def test_group_c_orphan2_memory_replication_prune_before_compaction(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    conn = memory_connect(db_path)
    source = SQLiteAuthoritativeFactSource("node-a", project_scope="repo-a")
    source.add_fact(conn, "fact-1", "repo-a", "v1")
    source.delete_fact(conn, "fact-1", "repo-a")
    conn.close()

    journal = SQLiteMemoryReplicationJournal(
        db_path, source_id="node-a", project_scope="repo-a"
    )
    try:
        pruned_keep = journal.compact_acknowledged_history(3, retain_tombstones=True)
        assert pruned_keep == 1
        assert len(journal.tombstones()) == 1
        pruned_all = journal.compact_acknowledged_history(3, retain_tombstones=False)
        assert pruned_all == 1
        assert journal.export().records == ()
    finally:
        journal.close()

    # R2 fix #4: MemoryReplicationService.compact_acknowledged_journal refuses to prune past _cursor,
    # and replicate_once(..., compact_before_sequence=...) compacts strictly acknowledged history.
    from sonder_runtime.bootstrap.memory_replication import MemoryReplicationService
    from sonder_runtime.domain.memory.replication import MemoryReplicaReceipt
    from sonder_runtime.platform.config import Secrets, SonderConfig, StateConfig
    from sonder_runtime.platform.memory_replication_config import (
        MemoryReplicationConfig,
        MemoryReplicationPeerConfig,
    )

    svc_db = tmp_path / "svc_mem.db"
    svc_conn = memory_connect(svc_db)
    svc_src = SQLiteAuthoritativeFactSource("node-a", project_scope="repo-a")
    svc_src.add_fact(svc_conn, "fact-a", "repo-a", "v1")
    svc_src.delete_fact(svc_conn, "fact-a", "repo-a")
    svc_conn.close()

    svc_cfg = SonderConfig(
        state=StateConfig(home=str(tmp_path / "state")),
        secrets=Secrets(
            memory_replication_key="k" * 48,
            memory_replication_state_integrity_key="s" * 48,
        ),
        memory_replication=MemoryReplicationConfig(
            enabled=True,
            local_node_id="node-a",
            project_scope="repo-a",
            peers=(
                MemoryReplicationPeerConfig(
                    node_id="node-b",
                    origin="https://peer-b.invalid:8443",
                    project_scope="repo-a",
                ),
            ),
        ),
    )

    class _AckSink:
        identity = "node-b"

        def apply(self, batch):
            return MemoryReplicaReceipt(
                replica_id="node-b",
                source_id=batch.source_id,
                source_epoch=batch.source_epoch,
                next_sequence=batch.next_sequence,
                batch_digest=batch.digest,
                durable=True,
                inserted_records=len(batch.records),
            )

    svc = MemoryReplicationService(
        svc_cfg,
        database_path=svc_db,
        sink_factory=lambda **_kw: _AckSink(),
        connection_factory=memory_connect,
    )
    try:
        svc.start()
        # Before replication, _cursor is 0 -> must refuse pruning past cursor (returns 0).
        assert svc.compact_acknowledged_journal(2, retain_tombstones=False) == 0
        # After replicate_once with compact_before_sequence=2, row 1 (superseded upsert) is pruned.
        outcome = svc.replicate_once(compact_before_sequence=2, retain_tombstones=True)
        assert outcome.status == "replicated"
        assert svc._cursor == 2
        # Tombstone at sequence 2 stays; sequence 3 (> _cursor) is refused fail-closed.
        assert svc.compact_acknowledged_journal(3, retain_tombstones=False) == 0
        # Compaction at <= _cursor with retain_tombstones=False succeeds cleanly.
        svc.compact_acknowledged_journal(2, retain_tombstones=False)
    finally:
        svc.close()


def test_group_c_orphan3_protected_project_roots_content_free_summary() -> None:
    from runtime import sonder_doctor

    expected_count = len(file_ops.protected_project_roots())
    direct = file_ops.protected_roots_status()
    doc_sum = sonder_doctor.protected_roots_summary()
    assert direct == {"protected_root_count": expected_count, "configured": expected_count > 0}
    assert doc_sum == direct
    assert set(doc_sum.keys()) == {"protected_root_count", "configured"}
    res = sonder_doctor._check_protected_roots()
    assert res["status"] == sonder_doctor.STATUS_OK
    assert res["protected_root_count"] == expected_count


def test_group_c_orphan4_host_evaluation_retain_minimized_failure(tmp_path: Path) -> None:
    class _Session:
        def __init__(self, *, truncate: bool) -> None:
            self._truncate = truncate
            self._compress = False
            self._store: dict[str, str] = {}

        def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
            op = request["op"]
            if op == "put":
                self._store[request["k"]] = request["v"]
                return {"ok": True}
            if op == "mode":
                self._compress = bool(request["compress"])
                return {"ok": True}
            val = self._store.get(request["k"])
            if self._truncate and self._compress and isinstance(val, str) and len(val) > 3:
                val = val[:3]
            return {"value": val}

    requests = (
        {"op": "put", "k": "a", "v": "hello"},
        {"op": "put", "k": "b", "v": "hi"},
        {"op": "mode", "compress": True},
        {"op": "get", "k": "a"},
    )
    baseline = _Session(truncate=False)
    steps = tuple(
        TrajectoryStep(i, req, baseline(req))
        for i, req in enumerate(requests)
    )
    expected = TrajectoryRecord.from_steps("t-15p", steps, metadata={"route": "baseline"})
    host_eval = HostEvaluationService(
        corpus=BoundedEvaluationCorpusScanner([]),
        lifecycle=ProposalLifecycle(),
        failures=JsonMinimizedFailureStore(tmp_path),
    )
    retained = host_eval.retain_minimized_failure(
        expected,
        lambda: _Session(truncate=True),
        baseline_factory=lambda: _Session(truncate=False),
    )
    assert retained.digest in host_eval.retained_failures()
    repro = host_eval.replay_retained_failure(retained.digest, lambda: _Session(truncate=True))
    assert repro["status"] == "reproduced"
    resolved = host_eval.replay_retained_failure(retained.digest, lambda: _Session(truncate=False))
    assert resolved["status"] == "resolved"
