"""Wave-16A Runtime verification tests.

Covers:
- Deliverable A: Zero-regex O(n) _strip_markdown_code_fence in domain/resilience.py
  (exact parity vs legacy regex and <50 ms ReDoS immunity).
- Deliverable B: Atomic CircuitBreaker.snapshot() expiry cleanup and zero-TOCTOU
  runtime_resilience_check() (with probe_key keeping CircuitBreaker.is_open wired).
- Deliverable C: annotate_model_rows preserving strict bools for
  native_tools / backend_native_tools / server_prompt_injected_tools /
  prompt_injected_tools_ready and rejecting non-booleans & unknown posture modes.
- Deliverable D: ConcurrentSpecCostGateProjection end-to-end across
  parse_concurrent_spec_cost_gate -> HealthSnapshot -> summarize_decode_telemetry
  -> reprompt_prediction_doctor_summary -> format_reprompt_prediction_doctor_summary.
- Deliverable E: All 4 Wave-23 zero-caller symbols wired in production paths
  (guard_snapshot, PressureGateway.pressure_counts,
  NativeExtensionMemoryLimiter.process_job_support, outcome_source_counts).
"""
from __future__ import annotations

import math
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sonder_runtime.adapters import git_mutation_guard, memory_store
from sonder_runtime.adapters.extensions.memory_limits import NativeExtensionMemoryLimiter
from sonder_runtime.adapters.fleet_admission import PressureGateway
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    ConcurrentSpecCostGateProjection,
    HealthSnapshot,
    parse_concurrent_spec_cost_gate,
    summarize_decode_telemetry,
)
from sonder_runtime.adapters.inspection.runtime_resilience import runtime_resilience_check
from sonder_runtime.adapters.playbook_maintenance import report as playbook_maintenance_report
from sonder_runtime.adapters.playbook_store import PlaybookStore
from sonder_runtime.bootstrap.doctor_checks import reprompt_prediction_doctor_summary
from sonder_runtime.bootstrap.doctor_formatting import (
    format_reprompt_prediction_doctor_summary,
)
from sonder_runtime.domain import resilience
from sonder_runtime.domain.resilience import (
    CircuitBreaker,
    _strip_markdown_code_fence,
    repair_tool_arguments,
)
from sonder_runtime.interfaces.http.facades.model_catalog import annotate_model_rows

# --- A. Zero-regex O(n) markdown code fence stripper -------------------------


def test_fence_strip_regex_removed() -> None:
    assert not hasattr(resilience, "_FENCE_STRIP_RE")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```JSON\r\n{"a": 1}\r\n```', '{"a": 1}'),
        ('```python\n{"a": 1}\n```', '{"a": 1}'),
        ('```js\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('```\r\n{"a": 1}\r\n```', '{"a": 1}'),
        ('   ```json  \r\n{"a": 1}\r\n```   ', '{"a": 1}'),
        ('```json\r\n{"a": 1}\n```', '{"a": 1}'),
        ('```json\nline1\nline2\n```', 'line1\nline2'),
        ('```\n\n```', ''),
        ('```\r\n\r\n```', ''),
        ('```\n```', None),
        ('```yaml\n{"a": 1}\n```', None),
        ('```json {"a": 1}```', None),
        ('{"a": 1}', None),
        ('prefix ```json\n{"a": 1}\n```', None),
        ('```json\n{"a": 1}\n``` suffix', None),
        ('```json\n{"a": 1}', None),
        ('', None),
        ('```', None),
    ],
)
def test_strip_markdown_code_fence_matches_expected(text: str, expected: str | None) -> None:
    assert _strip_markdown_code_fence(text) == expected


def test_strip_markdown_code_fence_redos_linear() -> None:
    adversarial = ("```\n" * 10_000) + "{invalid"
    start = time.perf_counter()
    assert _strip_markdown_code_fence(adversarial) is None
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 50.0, f"fence stripper too slow on adversarial input: {elapsed_ms:.2f} ms"

    start2 = time.perf_counter()
    parsed, repaired = repair_tool_arguments(adversarial, max_chars=100_000)
    elapsed2_ms = (time.perf_counter() - start2) * 1000.0
    assert parsed == {} and repaired is False
    assert elapsed2_ms < 50.0, f"repair_tool_arguments too slow: {elapsed2_ms:.2f} ms"


def test_repair_tool_arguments_fenced_variants() -> None:
    parsed, repaired = repair_tool_arguments('```json\r\n{"path": "a.py",}\r\n```')
    assert parsed == {"path": "a.py"}
    assert repaired is True

    parsed2, repaired2 = repair_tool_arguments('```\n{"ok": true}\n```')
    assert parsed2 == {"ok": True}
    assert repaired2 is True


# --- B. CircuitBreaker.snapshot() atomic cleanup & zero-TOCTOU check ---------


def test_circuit_breaker_snapshot_evicts_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(resilience.time, "monotonic", lambda: clock[0])

    cb = CircuitBreaker(failure_threshold=2, cooldown_seconds=10.0)
    assert cb.record_failure("expired") is False
    assert cb.record_failure("expired") is True
    clock[0] = 105.0
    assert cb.record_failure("live") is False
    assert cb.record_failure("live") is True

    clock[0] = 110.0  # "expired" reaches exact expiry (until == now)
    snap = cb.snapshot()
    assert list(snap["open_circuits"].keys()) == ["live"]
    assert snap["open_circuits"]["live"] == 5.0
    assert "expired" not in cb._opened_until
    assert "live" in cb._opened_until


def test_runtime_resilience_check_zero_toctou_and_probe_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10.0)
    cb.record_failure("svc-a")
    monkeypatch.setattr(
        "sonder_runtime.adapters.inspection.runtime_resilience.GLOBAL_CIRCUIT_BREAKER",
        cb,
    )
    # Even if is_open would disagree at a later instant, healthy must reflect snapshot().
    is_open_calls: list[str] = []

    def tracking_is_open(key: str) -> bool:
        is_open_calls.append(key)
        return False

    monkeypatch.setattr(cb, "is_open", tracking_is_open)

    report = runtime_resilience_check()
    assert report["ok"] is True
    assert report["healthy"] is False
    assert "svc-a" in report["circuit_breaker"]["open_circuits"]
    assert is_open_calls == []
    assert any("svc-a" in rec for rec in report["recommendations"])
    assert "git_mutation_guard" in report
    assert "extension_containment" in report
    assert isinstance(report["extension_containment"]["job_scope_supported"], bool)

    probed = runtime_resilience_check(probe_key="svc-a")
    assert is_open_calls == ["svc-a"]
    assert probed["probe"] == {"key": "svc-a", "open": False}


# --- C. annotate_model_rows posture & top-level strict bool preservation -----


def test_annotate_model_rows_preserves_strict_tool_posture_booleans() -> None:
    rows = [{"id": "si-model-a"}, {"id": "si-model-bad"}]
    catalog_records = {
        "si-model-a": {
            "owned_by": "sonder-inference",
            "sonder": {
                "resident": True,
                "prompt_injected_tools_ready": True,
                "server_prompt_injected_tools": False,
                "tool_calling_posture": {
                    "mode": "server_prompt_injected",
                    "structured_grammar": True,
                    "native_tools": False,
                    "backend_native_tools": False,
                    "server_prompt_injected_tools": True,
                    "extra_ignored": True,
                },
            },
        },
        "si-model-bad": {
            "owned_by": "sonder-inference",
            "sonder": {
                "resident": False,
                "prompt_injected_tools_ready": 1,
                "server_prompt_injected_tools": "true",
                "tool_calling_posture": {
                    "mode": "mystery_mode",
                    "structured_grammar": 1,
                    "native_tools": "yes",
                    "backend_native_tools": 0,
                    "server_prompt_injected_tools": None,
                },
            },
        },
    }
    annotate_model_rows(
        rows,
        route_ids=(),
        serve_target=lambda _r, _a: (None, False, False, None),
        bridge_provider=lambda _l, _c: None,
        gateway=object(),
        catalog_records=catalog_records,
    )
    meta_a = rows[0]["sonder"]
    assert meta_a["tool_calling"] is True
    assert meta_a["prompt_injected_tools_ready"] is True
    assert meta_a["server_prompt_injected_tools"] is False
    assert meta_a["tool_calling_posture"] == {
        "mode": "server_prompt_injected",
        "structured_grammar": True,
        "native_tools": False,
        "backend_native_tools": False,
        "server_prompt_injected_tools": True,
    }

    meta_bad = rows[1]["sonder"]
    assert "prompt_injected_tools_ready" not in meta_bad
    assert "server_prompt_injected_tools" not in meta_bad
    assert "tool_calling_posture" not in meta_bad
    assert "tool_calling" not in meta_bad


# --- D. ConcurrentSpecCostGateProjection end-to-end --------------------------


def _valid_spec_gate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "plain_ms_per_tok_ema": 12.5,
        "spec_ms_per_tok_ema": 8.25,
        "plain_samples": 16,
        "spec_samples": 24,
        "regression_trips": 1,
        "cooldown_remaining": 3,
        "regressed": False,
    }
    base.update(overrides)
    return base


def test_concurrent_spec_cost_gate_end_to_end() -> None:
    doc = {
        "status": "ready",
        "backends": [
            {
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "concurrent_spec_cost_gate": _valid_spec_gate(
                            plain_ms_per_tok_ema=-0.0,
                            regressed=True,
                        )
                    }
                },
            },
            {
                "default": False,
                "runtime": {
                    "diagnostics": {
                        "concurrent_spec_cost_gate": _valid_spec_gate(
                            plain_ms_per_tok_ema=99.0,
                            regressed=False,
                        )
                    }
                },
            },
        ],
    }
    proj = parse_concurrent_spec_cost_gate(doc)
    assert isinstance(proj, ConcurrentSpecCostGateProjection)
    assert proj.plain_ms_per_tok_ema == 0.0
    assert math.copysign(1.0, proj.plain_ms_per_tok_ema) == 1.0
    assert proj.regressed is True

    snap = HealthSnapshot(
        base_url="http://127.0.0.1:11437",
        state="ready",
        detail="",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=1.0,
        document=doc,
    )
    assert snap.concurrent_spec_cost_gate == proj

    summary_tel = summarize_decode_telemetry(None, source="cached", snapshot=snap)
    assert summary_tel["available"] is True
    assert summary_tel["concurrent_spec_cost_gate"] == proj.to_dict()

    doctor = reprompt_prediction_doctor_summary(health_payload=doc)
    assert doctor["si_decode_telemetry"]["available"] is True
    assert doctor["si_decode_telemetry"]["concurrent_spec_cost_gate"] == proj.to_dict()

    rendered = format_reprompt_prediction_doctor_summary(doctor)
    assert "spec_gate=regressed(plain=0.00ms/16,spec=8.25ms/24,trips=1,cd=3)" in rendered


@pytest.mark.parametrize(
    "bad_override",
    [
        {"plain_ms_per_tok_ema": True},
        {"plain_ms_per_tok_ema": float("nan")},
        {"plain_ms_per_tok_ema": float("inf")},
        {"plain_ms_per_tok_ema": -0.1},
        {"plain_ms_per_tok_ema": 10**400},
        {"spec_ms_per_tok_ema": False},
        {"spec_ms_per_tok_ema": float("-inf")},
        {"plain_samples": True},
        {"plain_samples": -1},
        {"plain_samples": 4_294_967_296},
        {"spec_samples": 1.5},
        {"regression_trips": 4_294_967_296},
        {"cooldown_remaining": -5},
        {"regressed": 1},
        {"regressed": "false"},
    ],
)
def test_concurrent_spec_cost_gate_rejects_invalid_values(bad_override: dict[str, Any]) -> None:
    doc = {"diagnostics": {"concurrent_spec_cost_gate": _valid_spec_gate(**bad_override)}}
    assert parse_concurrent_spec_cost_gate(doc) is None


def test_concurrent_spec_cost_gate_rejects_missing_key() -> None:
    gate = _valid_spec_gate()
    gate.pop("cooldown_remaining")
    assert parse_concurrent_spec_cost_gate({"diagnostics": {"concurrent_spec_cost_gate": gate}}) is None


def test_doctor_formatting_rejects_malformed_spec_gate() -> None:
    summary = reprompt_prediction_doctor_summary()
    summary["si_decode_telemetry"] = {
        "available": True,
        "source": "supplied",
        "concurrent_spec_cost_gate": _valid_spec_gate(plain_ms_per_tok_ema=10**400),
    }
    rendered = format_reprompt_prediction_doctor_summary(summary)
    assert "spec_gate=" not in rendered

    summary["si_decode_telemetry"]["concurrent_spec_cost_gate"] = _valid_spec_gate(
        regressed=False,
    )
    rendered_ok = format_reprompt_prediction_doctor_summary(summary)
    assert "spec_gate=ok(plain=12.50ms/16,spec=8.25ms/24,trips=1,cd=3)" in rendered_ok


# --- E. 4 Wave-23 orphans wired in production paths --------------------------


def test_guard_snapshot_wired_into_runtime_resilience_check() -> None:
    git_mutation_guard.reset_for_tests()
    snap_before = git_mutation_guard.guard_snapshot(redact_paths=True)
    report = runtime_resilience_check()
    assert report["git_mutation_guard"] == snap_before
    assert report["git_mutation_guard"]["guard"] == git_mutation_guard.GUARD_NAME
    assert report["git_mutation_guard"]["active_count"] == 0
    assert report["git_mutation_guard"]["active"] == {}


def test_pressure_counts_wired_into_doctor_summary() -> None:
    pg = PressureGateway(inner=object(), source=lambda: "low")
    pg.admit(None)
    doctor = reprompt_prediction_doctor_summary(gateway=pg)
    assert "fleet_pressure" in doctor
    assert doctor["fleet_pressure"] == pg.pressure_counts()
    assert isinstance(doctor["fleet_pressure"], dict)
    assert doctor["fleet_pressure"]["admitted"] >= 1


def test_process_job_support_wired_into_containment_capabilities() -> None:
    nt_limiter = NativeExtensionMemoryLimiter(platform_name="nt")
    nt_caps = nt_limiter.containment_capabilities()
    assert nt_caps["platform"] == "nt"
    assert nt_caps["job_scope_supported"] is True
    assert "Windows Job Objects" in str(nt_caps["detail"])

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}"

    def fake_run(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(stdout="running\n", stderr="")

    posix_limiter = NativeExtensionMemoryLimiter(
        platform_name="posix",
        which=fake_which,
        command_runner=fake_run,
        systemd_user=True,
    )
    posix_caps = posix_limiter.containment_capabilities()
    assert posix_caps["platform"] == "posix"
    assert posix_caps["job_scope_supported"] is True
    assert "running" in str(posix_caps["detail"])


def test_outcome_source_counts_wired_into_playbook_maintenance_report(
    tmp_path: Path,
) -> None:
    store = PlaybookStore(tmp_path / "playbooks")
    conn = memory_store.connect(":memory:")
    memory_store.log_interaction(conn, "ix-1", "task 1", "", "resp 1", "code")
    memory_store.log_interaction(conn, "ix-2", "task 2", "", "resp 2", "code")
    memory_store.record_outcome_row(conn, "ix-1", "accepted", 0.8, source="caller")
    memory_store.record_outcome_row(conn, "ix-2", "accepted", 0.8, source="machine")

    result = playbook_maintenance_report(store, conn=conn)
    assert result["outcome_sources"] == {"caller": 1, "machine": 1}

    bare = sqlite3.connect(":memory:")
    assert playbook_maintenance_report(store, conn=bare)["outcome_sources"] == {}
    assert playbook_maintenance_report(store, conn=None)["outcome_sources"] == {}


# --- Invariant ---------------------------------------------------------------


def test_server_py_line_count_invariant() -> None:
    server_py = Path(__file__).resolve().parent.parent / "runtime" / "server.py"
    line_count = len(server_py.read_text(encoding="utf-8").splitlines())
    assert line_count <= 23_739, f"runtime/server.py grew to {line_count} lines"
