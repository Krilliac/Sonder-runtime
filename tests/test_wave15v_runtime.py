"""Wave-15V Runtime verification tests:
- Deliverable A:
  1. ANSI CSI/OSC/Fe-Fs escape and control/format char stripping in
     ``scrub_doctor_text`` (before ``redact_text`` and URL/path regexes),
     blocking secret hiding behind ANSI/zero-width chars and newline/CR/Zl/Zp
     log-injection while preserving intentional leading indentation.
  2. Fail-closed 6-base-key requirement in ``parse_prefix_coalescer`` (rejects
     partial role-only dicts like ``{"active_slots": 2}`` while accepting valid
     6-key, 7-key, and 9-key payloads).
- Deliverable B:
  - SI Wave-15U ``batch_planner`` cost-estimator telemetry projection
    (``BatchPlannerEstimatorProjection``, ``parse_batch_planner_estimator``,
    ``HealthSnapshot.batch_planner_estimator``, outer
    ``si_decode_telemetry["batch_planner_estimator"]``, and
    ``SI Decode: ... estimator=...`` formatting in
    ``format_reprompt_prediction_doctor_summary``).
  - Live Node TS parity against Observatory closed-key schemas
    (``diagnosticsSchemas.ts``).
- Deliverable C:
  - All 4 Wave-18 zero-caller production AST orphans wired directly (zero
    ``getattr``, strict typing, ``prod_occurrences >= 2``):
    1. ``GpuDeviceDescriptor.is_discrete``
    2. ``NextPromptService.invalidate_pending_prediction``
    3. ``RePromptWakeupService.ci_triage_history``
    4. ``PermissionModeFacade.short_label``
- Zero ``mmap`` audit events and ``runtime/server.py <= 23,739`` lines.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

import pytest

from sonder_runtime.adapters.accelerators import gpu_probe
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_batch_planner_preemption,
    parse_prefix_coalescer,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
    RePromptWakeupService,
)
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    build_prediction_reprompt_status,
    scrub_doctor_payload,
    scrub_doctor_text,
)
from sonder_runtime.application.prediction.next_prompt_service import (
    NextPromptService,
)
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.domain.next_prompt import TurnContext
from sonder_runtime.interfaces.repl import repl as repl_mod
from sonder_runtime.interfaces.repl.facades.status_model import PermissionModeFacade

_ROOT = Path(__file__).resolve().parent.parent
_HEX64 = hashlib.sha256(b"wave15v-canonical-digest").hexdigest()


def _find_node_exe() -> str | None:
    node_exe = shutil.which("node")
    if node_exe is not None:
        return node_exe
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkg_root.is_dir():
            matches = sorted(pkg_root.glob("OpenJS.NodeJS*/node-*/node.exe"))
            if matches:
                return str(matches[-1])
    pf = os.environ.get("ProgramFiles", "")
    if pf:
        cand = Path(pf) / "nodejs" / "node.exe"
        if cand.is_file():
            return str(cand)
    return None


def _base_prefix_coalescer() -> dict[str, int]:
    return {
        "coalesced_groups": 3,
        "coalesced_followers": 7,
        "coalesced_tokens_saved": 1024,
        "coalesce_fallbacks_timeout": 1,
        "coalesce_fallbacks_producer_failed": 0,
        "coalescer_active_groups": 2,
    }


def _count_symbol_occurrences(rel_path: str, name: str) -> int:
    source = (_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    count = 0
    for node in ast.walk(tree):
        if (
            (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
            or (isinstance(node, ast.Attribute) and node.attr == name)
        ):
            count += 1
    return count


def test_deliverable_a_scrub_doctor_text_ansi_controls_and_secrets() -> None:
    # ANSI CSI and OSC (BEL and ST terminated) and Fe/Fs 2-byte escapes stripped.
    assert scrub_doctor_text("\x1b[31malert\x1b[0m") == "alert"
    assert scrub_doctor_text("\x1b]0;secret title\x07ok") == "ok"
    assert scrub_doctor_text("\x1b]0;st title\x1b\\done") == "done"
    assert scrub_doctor_text("a\x1bMb\x1bc\x1b") == "abc"
    assert scrub_doctor_text("hi\u202e\ufeff\u034f\x00\x7f\x85there") == "hithere"

    # Secrets split/hidden behind ANSI escapes or zero-width format chars are redacted.
    hidden_sk = "\x1b[31msk-proj-secret12345678901234567890\x1b[0m"
    scrubbed_sk = scrub_doctor_text(hidden_sk)
    assert "\x1b" not in scrubbed_sk
    assert "sk-proj-secret12345678901234567890" not in scrubbed_sk
    assert "secret123456" not in scrubbed_sk

    hidden_ghp = "ghp_\u200bABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    scrubbed_ghp = scrub_doctor_text(hidden_ghp)
    assert "\u200b" not in scrubbed_ghp
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890" not in scrubbed_ghp

    # R1 verifier regressions: control-boundary preservation & arbitrary-length CSI/OSC.
    raw_sk = "sk-proj-secret12345678901234567890"
    raw_ghp = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    for adv in (
        "A\x07" + raw_sk,
        "\x1b]0;" + ("A" * 300) + "\x07" + raw_sk,
        "\x1b]0;" + ("A" * 255) + "\x1b\\" + raw_sk,
        "sk-\x1b[" + ("0" * 50) + "mproj-secret12345678901234567890",
    ):
        cleaned = scrub_doctor_text(adv)
        assert "\x1b" not in cleaned
        assert "\x07" not in cleaned
        assert "\x00" not in cleaned
        assert raw_sk not in cleaned
        assert "secret123456" not in cleaned

    # R2 verifier regressions: word-boundary gluing, broken CSI prefixes, and [REDACTED] integrity.
    assert scrub_doctor_text("A\x1b[31m" + raw_sk) == "A[REDACTED]"
    assert scrub_doctor_text("FAIL\x1b[0m" + raw_sk) == "FAIL[REDACTED]"
    assert scrub_doctor_text("A\x1b[31m" + raw_ghp) == "A[REDACTED]"
    assert scrub_doctor_text("Ask-\x1b[31mproj-secret12345678901234567890") == "A[REDACTED]"
    assert scrub_doctor_text("x\x1b[31" + raw_sk) == "x[REDACTED]"
    assert scrub_doctor_text("\x1b[" + raw_sk) == "[REDACTED]"
    pw_cleaned = scrub_doctor_text("password=\x1b[0m secret12345")
    assert "\x1b" not in pw_cleaned
    assert "\x00" not in pw_cleaned
    assert "secret12345" not in pw_cleaned

    # Log-injection via CRLF, LF, CR, tab, Unicode Zl/Zp collapses to single line.
    injected = "spill\r\n  SI Decode: fake\u2028line2\u2029line3\tend"
    scrubbed_inj = scrub_doctor_text(injected)
    for bad_ch in ("\r", "\n", "\t", "\u2028", "\u2029", "\x1b"):
        assert bad_ch not in scrubbed_inj
    assert "spill   SI Decode: fake line2 line3 end" == scrubbed_inj

    # Wave-15U adversarial case inside last_victim_action.
    bp = parse_batch_planner_preemption(
        {
            "backends": [
                {
                    "name": "primary",
                    "default": True,
                    "runtime": {
                        "diagnostics": {
                            "batch_planner": {
                                "active_preemptions": 1,
                                "last_victim_action": "spill\x1b[31m\n\rfake",
                            }
                        }
                    },
                }
            ]
        }
    )
    assert bp is not None
    assert bp.last_victim_action is not None
    assert "\x1b" not in bp.last_victim_action
    assert "\n" not in bp.last_victim_action
    assert "\r" not in bp.last_victim_action

    # Intentional leading indentation on single lines is preserved.
    indented = "  SI Decode: coalescer_groups=2 cplm_q8_bytes=0"
    assert scrub_doctor_text(indented) == indented


def test_deliverable_a_parse_prefix_coalescer_requires_six_base_keys() -> None:
    # Partial role-only dict and every single missing base key fail closed to None.
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": 2}}}) is None
    assert parse_prefix_coalescer(
        {"diagnostics": {"prefix_coalescer": {"active_slots": 2, "producer_slots": 1, "held_follower_slots": 1}}}
    ) is None
    base = _base_prefix_coalescer()
    for missing_key in tuple(base):
        incomplete = dict(base)
        del incomplete[missing_key]
        assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": incomplete}}) is None
        with_role = dict(incomplete, active_slots=1, producer_slots=1, held_follower_slots=0)
        assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": with_role}}) is None
        null_val: dict[str, object] = dict(base)
        null_val[missing_key] = None
        assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": null_val}}) is None

    # Valid 6-key payload.
    p6 = parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": base}})
    assert p6 is not None
    assert p6.coalesced_groups == 3
    assert p6.coalescer_active_groups == 2
    assert p6.has_role_breakdown is False
    assert p6.active_slots == 0

    # Valid 7-key payload (6 base + active_slots).
    p7_raw = dict(base, active_slots=5)
    p7 = parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": p7_raw}})
    assert p7 is not None
    assert p7.has_role_breakdown is False
    assert p7.active_slots == 0

    # Valid 9-key payload (6 base + 3 role keys).
    p9_raw = dict(base, active_slots=5, producer_slots=2, held_follower_slots=3)
    p9 = parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": p9_raw}})
    assert p9 is not None
    assert p9.has_role_breakdown is True
    assert p9.active_slots == 5
    assert p9.producer_slots == 2
    assert p9.held_follower_slots == 3

    # R1: partial role-key groups must fail closed to None (Observatory TS parity).
    for partial_role in (
        dict(base, active_slots=5, producer_slots=2),
        dict(base, active_slots=5, held_follower_slots=3),
        dict(base, producer_slots=2, held_follower_slots=3),
    ):
        assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": partial_role}}) is None


def test_deliverable_b_batch_planner_estimator_and_ts_parity() -> None:
    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        BatchPlannerEstimatorProjection,
        parse_batch_planner_estimator,
    )

    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected cold health probe: {url}")

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18490", model="default"),
        get_transport=_forbid_get,
    )
    cold = gw.decode_telemetry_summary()
    assert cold["available"] is False
    assert cold["batch_planner_estimator"] is None
    assert probe_hits == []

    # Older SI payload without estimator_* keys returns None.
    assert parse_batch_planner_estimator(
        {"diagnostics": {"batch_planner": {"active_preemptions": 1}}}
    ) is None
    # Partial estimator keys fail closed.
    assert parse_batch_planner_estimator(
        {
            "diagnostics": {
                "batch_planner": {
                    "estimator_total_samples": 1,
                    "estimator_decode_samples": 1,
                    "estimator_mixed_samples": 0,
                }
            }
        }
    ) is None
    # Invalid estimator types fail closed.
    for bad_ms in (-0.1, float("nan"), float("inf"), True, "1.0", None):
        assert parse_batch_planner_estimator(
            {
                "diagnostics": {
                    "batch_planner": {
                        "estimator_total_samples": 1,
                        "estimator_decode_samples": 1,
                        "estimator_mixed_samples": 0,
                        "estimator_last_observed_ms": bad_ms,
                    }
                }
            }
        ) is None

    # Negative zero normalizes to +0.0.
    neg_zero = parse_batch_planner_estimator(
        {
            "diagnostics": {
                "batch_planner": {
                    "estimator_total_samples": 0,
                    "estimator_decode_samples": 0,
                    "estimator_mixed_samples": 0,
                    "estimator_last_observed_ms": -0.0,
                }
            }
        }
    )
    assert neg_zero is not None
    assert str(neg_zero.last_observed_ms) == "0.0"

    # Full estimator-only payload sets available=True without fabricating preemption zeros.
    est_doc: dict[str, object] = {
        "backends": [
            {
                "name": "primary",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "batch_planner": {
                            "estimator_total_samples": 42,
                            "estimator_decode_samples": 30,
                            "estimator_mixed_samples": 12,
                            "estimator_last_observed_ms": 14.375,
                        }
                    }
                },
            }
        ]
    }
    snap = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18490",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document=est_doc,
    )
    est = snap.batch_planner_estimator
    assert isinstance(est, BatchPlannerEstimatorProjection)
    assert est.to_dict() == {
        "estimator_total_samples": 42,
        "estimator_decode_samples": 30,
        "estimator_mixed_samples": 12,
        "estimator_last_observed_ms": 14.375,
    }
    assert snap.batch_planner_preemption is None

    gw._health_cache = snap
    cached = gw.decode_telemetry_summary()
    assert cached["available"] is True
    assert cached["source"] == "cached"
    assert cached["batch_planner_estimator"] == est.to_dict()
    assert cached["batch_planner_preemption"] is None
    assert probe_hits == []

    summary = doctor_checks.reprompt_prediction_doctor_summary(gateway=gw)
    assert summary["si_decode_telemetry"] == cached
    pr_inner = summary["prediction_reprompt_status"]
    assert isinstance(pr_inner, dict)
    assert "batch_planner_estimator" not in pr_inner
    assert "si_decode_telemetry" not in pr_inner

    rendered = doctor_formatting.format_reprompt_prediction_doctor_summary(summary, as_json=False)
    assert "SI Decode: estimator=42(dec=30,mix=12,last_ms=14.38)" in rendered

    # R1: synthetic 10**400 float-overflow int must not raise OverflowError.
    overflow_text = doctor_formatting.format_reprompt_prediction_doctor_summary(
        {
            "authorized_scope_ok": True,
            "si_decode_telemetry": {
                "available": True,
                "batch_planner_estimator": {
                    "estimator_total_samples": 1,
                    "estimator_decode_samples": 1,
                    "estimator_mixed_samples": 0,
                    "estimator_last_observed_ms": 10**400,
                },
            },
        },
        as_json=False,
    )
    assert "estimator=" not in overflow_text

    # Live Node TS closed-schema parity against Observatory diagnosticsSchemas.ts.
    obs_schema = _ROOT.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts"
    node_exe = _find_node_exe()
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(
            f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})"
        )
    pred_report = scrub_doctor_payload(
        build_prediction_reprompt_status(
            authorized_scope_ok=True,
            prediction={"status": "ok", "total_observations": 10, "top1_hits": 8, "top1_misses": 2},
            kv_prefix_hook={"status": "ok", "lease_state": "idle", "scope_sha256_prefix": _HEX64[:12]},
            reprompt_hooks={"status": "ok", "active_watches": 1, "pending_wakeups": 0},
        )
    )
    acc_report = scrub_doctor_payload(
        build_acceleration_status(
            sonder_inference={
                "available": True,
                "cplm": {
                    "tree2_lazy_active": True,
                    "tree2_lazy_schema": "cplm_tree2_lazy_pregate_v1",
                    "tree2_lazy_sha256": _HEX64,
                },
            }
        )
    )
    js = (
        "import { parsePredictionRepromptStatus, parseAccelerationStatus, parsePrefixCoalescerDiagnostics } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const p = parsePredictionRepromptStatus({json.dumps(pred_report)});\n"
        f"const a = parseAccelerationStatus({json.dumps(acc_report)});\n"
        f"const cOk = parsePrefixCoalescerDiagnostics({json.dumps(_base_prefix_coalescer())});\n"
        "const cBad = parsePrefixCoalescerDiagnostics({ active_slots: 2 });\n"
        "if (!p || !a || !cOk || cBad !== null) { console.error({ p: !!p, a: !!a, cOk: !!cOk, cBad }); process.exit(1); }\n"
        "console.log('TS_PARITY_15V_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15V_OK" in proc.stdout


def test_deliverable_c_wave18_orphans_zero_mmap_and_server_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)

    # 1. GpuDeviceDescriptor.is_discrete wired inside gpu_probe._discover_windows_gpus.
    assert _count_symbol_occurrences("sonder_runtime/adapters/accelerators/gpu_probe.py", "is_discrete") >= 2

    class _FakeReg:
        HKEY_LOCAL_MACHINE = 1
        KEY_READ = 1
        KEY_WOW64_64KEY = 0

        def __init__(self) -> None:
            self._children = {
                "0000": [
                    ("DriverDesc", "NVIDIA GeForce RTX 5070 Ti", 1),
                    ("MatchingDeviceId", r"pci\ven_10de&dev_2c05", 1),
                    ("ProviderName", "NVIDIA", 1),
                ],
                "0001": [
                    ("DriverDesc", "AMD Radeon Graphics", 1),
                    ("MatchingDeviceId", r"pci\ven_1002&dev_13c0", 1),
                    ("ProviderName", "AMD", 1),
                ],
            }

        def OpenKey(self, parent: object, subkey: str, *_args: object) -> object:
            return subkey

        def CloseKey(self, _key: object) -> None:
            return None

        def QueryInfoKey(self, key: object) -> tuple[int, int, int]:
            if key in self._children:
                return (0, len(self._children[str(key)]), 0)
            return (len(self._children), 0, 0)

        def EnumKey(self, _key: object, idx: int) -> str:
            return sorted(self._children)[idx]

        def EnumValue(self, key: object, idx: int) -> tuple[str, object, int]:
            return self._children[str(key)][idx]

    class _Proc:
        returncode = 0
        stdout = "NVIDIA GeForce RTX 5070 Ti, 0x2C0510DE, 16303\n"

    devs = gpu_probe._discover_windows_gpus(
        registry=_FakeReg(),
        enrich_nvidia=True,
        nvidia_runner=lambda *_a, **_kw: _Proc(),
    )
    assert len(devs) == 2
    by_vendor = {d.vendor: d for d in devs}
    assert by_vendor["nvidia"].is_discrete is True
    assert by_vendor["nvidia"].vram_bytes is not None and by_vendor["nvidia"].vram_bytes > 0
    assert by_vendor["amd"].is_discrete is False

    # 2. NextPromptService.invalidate_pending_prediction wired inside reset_session & eviction.
    assert _count_symbol_occurrences(
        "sonder_runtime/application/prediction/next_prompt_service.py",
        "invalidate_pending_prediction",
    ) >= 2
    np_svc = NextPromptService()
    scope_a = TurnContext(last_prompt="run tests", scope_id="0123456789abcdef").resolved_scope_id()
    scope_b = TurnContext(last_prompt="build project", scope_id="fedcba9876543210").resolved_scope_id()
    np_svc._record_pending_top1(scope_a, "action", "run_tests")
    np_svc._record_pending_top1(scope_b, "action", "build")
    res = np_svc.reset_session()
    assert res["dropped_pending"] == 2
    assert np_svc._stale_revokes == 2
    assert np_svc._pending_top1_by_scope == {}

    # 3. RePromptWakeupService.ci_triage_history wired inside doctor_checks (masked on unauthorized).
    assert _count_symbol_occurrences(
        "sonder_runtime/bootstrap/doctor_checks.py",
        "ci_triage_history",
    ) >= 1
    from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
        NextPromptKvPrefixHook,
        PackScope,
    )

    class _NoopPrepacker:
        def prepack_async(self, *_a: object, **_kw: object) -> None:
            pass

        def invalidate(self, *_a: object, **_kw: object) -> None:
            pass

        def status_snapshot(self) -> dict[str, object]:
            return {"status": "cold", "dirty_blocks": 0, "block_count": 0}

    class _NoopPressure:
        def sample(self) -> object:
            return None

    class _NoopSink:
        def try_pin(self, _h: object) -> bool:
            return True

        def revoke(self, *_a: object) -> None:
            pass

    scope_owner = ("local", "proj-15v", "default")
    scope_foreign = ("local", "foreign-15v", "default")
    pack_scope = PackScope("owner", "proj-15v", "s1", "tmpl-v1")
    hook = NextPromptKvPrefixHook(
        pack_scope,
        _NoopPrepacker(),  # type: ignore[arg-type]
        _NoopPressure(),  # type: ignore[arg-type]
        _NoopSink(),  # type: ignore[arg-type]
    )
    rp_svc = RePromptWakeupService(journal=None)
    try:
        from sonder_runtime.domain.reprompt_bayes_dag import Matrix, classify

        rp_svc.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=scope_owner)
        rp_svc.ci_triage_history.observe("ci/unit-tests", True)
        triage = classify(
            Matrix(status="failed", total=2, failures=("ci/unit-tests",)),
            rp_svc.ci_triage_history,
        )
        rp_svc.ci_triage_history.resolve(triage, regression=True)
        doc_ok = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_svc,
            authorized_scope=scope_owner,
        )
        assert doc_ok["authorized_scope_ok"] is True
        assert doc_ok["ci_triage_observations"] == {"tracked_checks": 1, "resolved_incidents": 1}
        assert "ci_triage_observations" not in doc_ok["prediction_reprompt_status"]

        doc_none = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_svc,
            authorized_scope=None,
        )
        assert doc_none["authorized_scope_ok"] is False
        assert doc_none["ci_triage_observations"] is None

        doc_denied = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=rp_svc,
            authorized_scope=scope_foreign,
        )
        assert doc_denied["authorized_scope_ok"] is False
        assert doc_denied["ci_triage_observations"] is None
    finally:
        rp_svc.close()

    # 4. PermissionModeFacade.short_label wired inside repl._status_state.
    assert _count_symbol_occurrences("sonder_runtime/interfaces/repl/repl.py", "short_label") >= 1
    assert PermissionModeFacade().short_label({"mode": "acceptEdits"}) == "edits"

    class _FakeServer:
        TIERS: ClassVar[dict[str, Any]] = {"code": "qwen3-coder"}

        @staticmethod
        def execution_status_data() -> dict[str, object]:
            return {"known": True, "running_lanes": 1, "running_agents": 2, "queued_agents": 0}

    monkeypatch.setattr(repl_mod, "_legacy_runtime", _FakeServer())
    st = repl_mod._status_state("code", permission={"mode": "acceptEdits"})
    assert st.mode_short == "edits"
    st_unknown = repl_mod._status_state("code", permission=None)
    assert st_unknown.mode_short == "?"

    # Zero mmap events and server.py line ceiling.
    assert mmap_events == []
    server_lines = len((_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines())
    assert server_lines <= 23_739, f"runtime/server.py grew to {server_lines} lines"
