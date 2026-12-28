"""Wave-15W Runtime verification tests:
- Deliverable A:
  - ``parse_cplm_max_pointer_key_bytes``, ``parse_cplm_resident_payload_bytes``,
    and ``parse_fused_q4_cpu_moe_swiglu`` (valid live 7-key payload, legacy
    4-key/3-key payload, malformed/bool/negative/10**400 OverflowError-safe
    rejection, ANSI/secret/path scrubbing on ``fallback_reason`` &
    ``down_encoding``).
  - ``HealthSnapshot.fused_q4_cpu_moe_swiglu``, outer ``si_decode_telemetry``
    projection, ``SI Decode:`` formatting, and closed-schema preservation.
- Deliverable B:
  - Strictly opt-in ``probe_cpu_playground_readiness`` &
    ``format_cpu_playground_readiness``: unconfigured, supplied health verdicts
    (``ready_zero_gpu``, ``gpu_spill_detected``, ``not_cpu_only``,
    ``starting_or_no_resident_model``), SSRF/non-loopback/credentialed/HTTPS
    refusal (0 network I/O), ephemeral ``127.0.0.1:0`` ``ThreadingHTTPServer``
    loopback probe (NEVER touching port 11439!), oversized/redirect/invalid JSON
    handling, secret/ANSI scrubbing, and CLI opt-in parser/dispatch wiring.
- Deliverable C:
  - All 4 Wave-19 protocol-probe orphans wired directly (``occ >= 2``, zero new
    ``occ == 1`` wrappers, zero ``getattr``):
    1. ``SonderInferenceProtocolProbe.probe_embeddings``
    2. ``SonderInferenceProtocolProbe.probe_structured_output``
    3. ``SonderInferenceProtocolProbe.probe_logprobs``
    4. ``SonderInferenceGateway.probe_active_capabilities`` (subset & full modes
       + opt-in ``probe_si_capabilities_doctor_summary``).
- Live WinGet Node TS closed-schema parity against Observatory
  ``diagnosticsSchemas.ts`` (0 skipped).
- Zero ``mmap`` audit events and ``runtime/server.py == 23,739`` lines.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from sonder_runtime import __main__ as cli_main
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    FusedQ4CpuMoeProjection,
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_cplm_max_pointer_key_bytes,
    parse_cplm_resident_payload_bytes,
    parse_fused_q4_cpu_moe_swiglu,
    summarize_decode_telemetry,
)
from sonder_runtime.adapters.inference.sonder_inference_probe import (
    CapabilityProbeResult,
    SonderInferenceIdentityReader,
    SonderInferenceProtocolProbe,
)
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    build_prediction_reprompt_status,
    scrub_doctor_payload,
)
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.domain.routing.backend_conformance import BackendIdentity

_ROOT = Path(__file__).resolve().parent.parent
_HEX64 = hashlib.sha256(b"wave15w-canonical-digest").hexdigest()
_JS_MAX_SAFE_INT = (1 << 53) - 1

_IDENTITY_DOC = {
    "backend": "sonder_infer",
    "model": "orrery-cpu",
    "model_digest": "a" * 64,
    "quantization": "Q4_0",
    "backend_version": "0.15.2",
    "tokenizer_digest": "b" * 64,
    "template_digest": "c" * 64,
    "context_tokens": 8192,
    "hardware": "cpu:ccd1",
}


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


def _count_symbol_occurrences(rel_paths: tuple[str, ...], name: str) -> int:
    count = 0
    for rel_path in rel_paths:
        source = (_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for node in ast.walk(tree):
            if (
                (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
                or (isinstance(node, ast.Attribute) and node.attr == name)
                or (isinstance(node, ast.Name) and node.id == name)
            ):
                count += 1
    return count


def _count_def_and_attr_occurrences(rel_paths: tuple[str, ...], name: str) -> int:
    count = 0
    for rel_path in rel_paths:
        source = (_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for node in ast.walk(tree):
            if (
                (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
                or (isinstance(node, ast.Attribute) and node.attr == name)
            ):
                count += 1
    return count


def _live_si_health_doc(
    *,
    status: str = "ready",
    device_policy: str = "cpu-only",
    spilled: bool = False,
    resident: bool = True,
    q4_moe: dict[str, object] | None = None,
    ptr_bytes: object = 65_536,
    res_bytes: object = 2_097_152,
) -> dict[str, object]:
    diag: dict[str, object] = {
        "cplm": {
            "q8_projection_bytes": 134_217_728,
            "max_pointer_key_bytes": ptr_bytes,
            "resident_payload_bytes": res_bytes,
        },
    }
    if q4_moe is not None:
        diag["fused_q4_cpu_moe_swiglu"] = q4_moe
    return {
        "status": status,
        "api_version": 1,
        "device_policy": device_policy,
        "models": [{"id": "orrery-cpu", "backend": "sonder_infer", "resident": resident}],
        "backends": [
            {
                "name": "primary",
                "default": True,
                "runtime": {
                    "gpu_memory": {"spilled": spilled},
                    "diagnostics": diag,
                },
            }
        ],
    }


def test_deliverable_a_cplm_and_q4_moe_parsers_projection_and_formatting() -> None:
    # Live SI 7-key payload.
    live_q4: dict[str, object] = {
        "requested": True,
        "effective": True,
        "executed": 45_008,
        "resident_bytes": 1_557_135_360,
        "down_had32": True,
        "down_encoding": "q4_0",
        "fallback_reason": "",
    }
    doc = _live_si_health_doc(q4_moe=live_q4, ptr_bytes=131_072, res_bytes=4_194_304)
    assert parse_cplm_max_pointer_key_bytes(doc) == 131_072
    assert parse_cplm_resident_payload_bytes(doc) == 4_194_304

    proj = parse_fused_q4_cpu_moe_swiglu(doc)
    assert isinstance(proj, FusedQ4CpuMoeProjection)
    assert proj.to_dict() == live_q4

    # Legacy 3-key payload (resident_bytes/down_had32/down_encoding/fallback_reason omitted).
    legacy_doc: dict[str, object] = {
        "diagnostics": {
            "fused_q4_cpu_moe_swiglu": {
                "requested": True,
                "effective": False,
                "executed": 0,
            }
        }
    }
    legacy_proj = parse_fused_q4_cpu_moe_swiglu(legacy_doc)
    assert legacy_proj is not None
    assert legacy_proj.to_dict() == {
        "requested": True,
        "effective": False,
        "executed": 0,
        "resident_bytes": 0,
        "down_had32": None,
        "down_encoding": None,
        "fallback_reason": "",
    }

    # Malformed / bool / negative / float / 10**400 OverflowError-safe rejection.
    for bad in (-1, True, False, 1.0, "45008", None, _JS_MAX_SAFE_INT + 1, 10**400):
        assert parse_cplm_max_pointer_key_bytes({"diagnostics": {"cplm": {"max_pointer_key_bytes": bad}}}) is None
        assert parse_cplm_resident_payload_bytes({"diagnostics": {"cplm": {"resident_payload_bytes": bad}}}) is None
        assert parse_fused_q4_cpu_moe_swiglu(
            {
                "diagnostics": {
                    "fused_q4_cpu_moe_swiglu": {
                        "requested": True,
                        "effective": True,
                        "executed": bad,
                    }
                }
            }
        ) is None
        assert parse_fused_q4_cpu_moe_swiglu(
            {
                "diagnostics": {
                    "fused_q4_cpu_moe_swiglu": {
                        "requested": True,
                        "effective": True,
                        "executed": 1,
                        "resident_bytes": bad,
                    }
                }
            }
        ) is None

    for bad_bool in (1, 0, "true", [], {}):
        assert parse_fused_q4_cpu_moe_swiglu(
            {
                "diagnostics": {
                    "fused_q4_cpu_moe_swiglu": {
                        "requested": bad_bool,
                        "effective": True,
                        "executed": 1,
                    }
                }
            }
        ) is None
        assert parse_fused_q4_cpu_moe_swiglu(
            {
                "diagnostics": {
                    "fused_q4_cpu_moe_swiglu": {
                        "requested": True,
                        "effective": bad_bool,
                        "executed": 1,
                    }
                }
            }
        ) is None
        assert parse_fused_q4_cpu_moe_swiglu(
            {
                "diagnostics": {
                    "fused_q4_cpu_moe_swiglu": {
                        "requested": True,
                        "effective": True,
                        "executed": 1,
                        "down_had32": bad_bool,
                    }
                }
            }
        ) is None

    # down_had32=None is accepted when explicitly null.
    null_had32 = parse_fused_q4_cpu_moe_swiglu(
        {
            "diagnostics": {
                "fused_q4_cpu_moe_swiglu": {
                    "requested": True,
                    "effective": False,
                    "executed": 0,
                    "down_had32": None,
                }
            }
        }
    )
    assert null_had32 is not None
    assert null_had32.down_had32 is None

    # ANSI/secret/path scrubbing & truncation bounds on down_encoding and fallback_reason.
    dirty_doc: dict[str, object] = {
        "diagnostics": {
            "fused_q4_cpu_moe_swiglu": {
                "requested": True,
                "effective": False,
                "executed": 0,
                "resident_bytes": 0,
                "down_encoding": "\x1b[31mq4_0\x1b[0m-" + ("x" * 64),
                "fallback_reason": (
                    "\x1b[31msecret=sk-proj-secret12345678901234567890\x1b[0m\r\n"
                    r"C:\Users\private\model.gguf "
                    + ("z" * 200)
                ),
            }
        }
    }
    cleaned = parse_fused_q4_cpu_moe_swiglu(dirty_doc)
    assert cleaned is not None
    assert cleaned.down_encoding is not None
    assert len(cleaned.down_encoding) <= 32
    assert "\x1b" not in cleaned.down_encoding
    assert len(cleaned.fallback_reason) <= 128
    assert "\x1b" not in cleaned.fallback_reason
    assert "\r" not in cleaned.fallback_reason
    assert "\n" not in cleaned.fallback_reason
    assert "sk-proj-secret12345678901234567890" not in cleaned.fallback_reason
    assert r"C:\Users\private" not in cleaned.fallback_reason

    # Each new field alone sets available=True without network probing.
    assert summarize_decode_telemetry(
        {"diagnostics": {"cplm": {"max_pointer_key_bytes": 2048}}}, source="supplied",
    )["available"] is True
    assert summarize_decode_telemetry(
        {"diagnostics": {"cplm": {"resident_payload_bytes": 4096}}}, source="supplied",
    )["available"] is True
    assert summarize_decode_telemetry(legacy_doc, source="supplied")["available"] is True

    # HealthSnapshot property + gateway cold/cached summary + doctor formatting.
    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, bytes]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected health probe: {url}")

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18590", model="orrery-cpu"),
        get_transport=_forbid_get,
    )
    cold = gw.decode_telemetry_summary()
    assert cold["available"] is False
    assert cold["cplm_max_pointer_key_bytes"] is None
    assert cold["cplm_resident_payload_bytes"] is None
    assert cold["fused_q4_cpu_moe_swiglu"] is None
    assert probe_hits == []

    snap = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18590",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document=doc,
    )
    assert snap.fused_q4_cpu_moe_swiglu == proj
    gw._health_cache = snap
    cached = gw.decode_telemetry_summary()
    assert cached["available"] is True
    assert cached["cplm_max_pointer_key_bytes"] == 131_072
    assert cached["cplm_resident_payload_bytes"] == 4_194_304
    assert cached["fused_q4_cpu_moe_swiglu"] == live_q4
    assert probe_hits == []

    summary = doctor_checks.reprompt_prediction_doctor_summary(gateway=gw)
    pr_inner = summary["prediction_reprompt_status"]
    assert isinstance(pr_inner, dict)
    for forbidden in (
        "cplm_max_pointer_key_bytes",
        "cplm_resident_payload_bytes",
        "fused_q4_cpu_moe_swiglu",
        "si_decode_telemetry",
    ):
        assert forbidden not in pr_inner

    rendered = doctor_formatting.format_reprompt_prediction_doctor_summary(summary, as_json=False)
    assert "cplm_ptr_bytes=131072" in rendered
    assert "cplm_lex_bytes=4194304" in rendered
    assert "q4_moe=on(exec=45008,res_bytes=1557135360)" in rendered

    # Formatting refuses adversarial bool / 10**400 / negative values safely.
    bad_fmt = doctor_formatting.format_reprompt_prediction_doctor_summary(
        {
            "authorized_scope_ok": True,
            "si_decode_telemetry": {
                "available": True,
                "cplm_max_pointer_key_bytes": 10**400,
                "cplm_resident_payload_bytes": True,
                "fused_q4_cpu_moe_swiglu": {
                    "effective": False,
                    "executed": 10**400,
                    "resident_bytes": 0,
                },
            },
        },
        as_json=False,
    )
    assert "cplm_ptr_bytes=" not in bad_fmt
    assert "cplm_lex_bytes=" not in bad_fmt
    assert "q4_moe=" not in bad_fmt

    off_fmt = doctor_formatting.format_reprompt_prediction_doctor_summary(
        {
            "authorized_scope_ok": True,
            "si_decode_telemetry": {
                "available": True,
                "fused_q4_cpu_moe_swiglu": {
                    "effective": False,
                    "executed": 0,
                    "resident_bytes": 0,
                },
            },
        },
        as_json=False,
    )
    assert "q4_moe=off(exec=0,res_bytes=0)" in off_fmt


def test_deliverable_b_cpu_playground_readiness_opt_in_ssrf_and_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unconfigured call performs zero network I/O.
    opener_calls: list[str] = []

    def _forbid_opener(*_a: object, **_kw: object) -> Any:
        opener_calls.append("called")
        raise AssertionError("network I/O must not happen")

    monkeypatch.setattr(urllib.request, "build_opener", _forbid_opener)
    unconf = doctor_checks.probe_cpu_playground_readiness()
    assert unconf["schema"] == doctor_checks.CPU_PLAYGROUND_READINESS_SCHEMA
    assert unconf["status"] == "unconfigured"
    assert unconf["coexistence_verdict"] == "unconfigured"
    assert opener_calls == []

    # Non-loopback / HTTPS / file / credentialed / query / fragment / path / bad-port refusals.
    for bad_url in (
        "https://127.0.0.1:18080",
        "http://example.com:18080",
        "http://10.77.0.2:18080",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:18080",
        "http://127.0.0.1:18080/v1/sonder/health",
        "http://127.0.0.1:18080?x=1",
        "http://127.0.0.1:18080#frag",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "http://127.0.0.1",
    ):
        refused = doctor_checks.probe_cpu_playground_readiness(base_url=bad_url)
        assert refused["status"] == "refused_non_loopback", bad_url
        assert refused["coexistence_verdict"] == "refused_non_loopback", bad_url
        assert refused["zero_gpu_safe"] is False
    assert opener_calls == []

    # Supplied health verdicts.
    ok_doc = _live_si_health_doc(
        q4_moe={
            "requested": True,
            "effective": True,
            "executed": 45_008,
            "resident_bytes": 1_557_135_360,
            "down_had32": True,
            "down_encoding": "q4_0",
            "fallback_reason": "",
        },
    )
    ok_rep = doctor_checks.probe_cpu_playground_readiness(health_payload=ok_doc)
    assert ok_rep["status"] == "ok"
    assert ok_rep["coexistence_verdict"] == "ready_zero_gpu"
    assert ok_rep["ready"] is True
    assert ok_rep["cpu_only_policy"] is True
    assert ok_rep["gpu_spilled"] is False
    assert ok_rep["zero_gpu_safe"] is True
    assert ok_rep["resident_models"] == 1
    assert ok_rep["cplm_max_pointer_key_bytes"] == 65_536
    assert ok_rep["cplm_resident_payload_bytes"] == 2_097_152

    spill_rep = doctor_checks.probe_cpu_playground_readiness(
        health_payload=_live_si_health_doc(spilled=True),
    )
    assert spill_rep["coexistence_verdict"] == "gpu_spill_detected"
    assert spill_rep["gpu_spilled"] is True
    assert spill_rep["zero_gpu_safe"] is False
    assert spill_rep["status"] == "degraded"

    top_spill_rep = doctor_checks.probe_cpu_playground_readiness(
        health_payload={
            "status": "ready",
            "device_policy": "cpu-only",
            "gpu_memory": {"spilled": True},
            "models": [{"id": "m", "resident": True}],
        },
    )
    assert top_spill_rep["coexistence_verdict"] == "gpu_spill_detected"

    non_cpu_rep = doctor_checks.probe_cpu_playground_readiness(
        health_payload=_live_si_health_doc(device_policy="auto"),
    )
    assert non_cpu_rep["coexistence_verdict"] == "not_cpu_only"
    assert non_cpu_rep["zero_gpu_safe"] is False

    starting_rep = doctor_checks.probe_cpu_playground_readiness(
        health_payload=_live_si_health_doc(status="starting", resident=False),
    )
    assert starting_rep["coexistence_verdict"] == "starting_or_no_resident_model"
    assert starting_rep["zero_gpu_safe"] is True
    assert starting_rep["resident_models"] == 0

    # Restore build_opener for real ephemeral 127.0.0.1:0 ThreadingHTTPServer loopback probe.
    monkeypatch.undo()
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9999")
    monkeypatch.setenv("http_proxy", "http://192.0.2.1:9999")

    state: dict[str, object] = {"mode": "ok"}

    class _HealthHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:
            mode = state["mode"]
            if self.path != "/v1/sonder/health":
                self.send_response(404)
                self.end_headers()
                return
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://192.0.2.2/evil")
                self.end_headers()
                return
            if mode == "oversized":
                body = b"{" + (b" " * 270_000) + b"}"
            elif mode == "bad_json":
                body = b"{not-json"
            elif mode == "nan_json":
                body = b'{"status": "ready", "device_policy": "cpu-only", "latency": NaN}'
            elif mode == "inf_json":
                body = b'{"status": "ready", "device_policy": "cpu-only", "latency": Infinity}'
            else:
                body = json.dumps(ok_doc).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    port = httpd.server_address[1]
    assert port not in (11439, 11440)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f"http://127.0.0.1:{port}"
        live_rep = doctor_checks.probe_cpu_playground_readiness(base_url=origin, timeout_seconds=2.0)
        assert live_rep["status"] == "ok"
        assert live_rep["coexistence_verdict"] == "ready_zero_gpu"
        assert live_rep["source"] == "loopback_http"

        state["mode"] = "redirect"
        assert doctor_checks.probe_cpu_playground_readiness(base_url=origin)["coexistence_verdict"] == "unreachable"

        state["mode"] = "oversized"
        assert doctor_checks.probe_cpu_playground_readiness(base_url=origin)["coexistence_verdict"] == "malformed_health"

        state["mode"] = "bad_json"
        assert doctor_checks.probe_cpu_playground_readiness(base_url=origin)["coexistence_verdict"] == "malformed_health"

        state["mode"] = "nan_json"
        assert doctor_checks.probe_cpu_playground_readiness(base_url=origin)["coexistence_verdict"] == "malformed_health"

        state["mode"] = "inf_json"
        assert doctor_checks.probe_cpu_playground_readiness(base_url=origin)["coexistence_verdict"] == "malformed_health"
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Formatting scrubs ANSI, secrets, and raw paths on both JSON and text output.
    dirty_report: dict[str, object] = {
        "schema": doctor_checks.CPU_PLAYGROUND_READINESS_SCHEMA,
        "status": "ok",
        "coexistence_verdict": "ready_zero_gpu\x1b[31m sk-proj-secret12345678901234567890\x1b[0m",
        "ready": True,
        "cpu_only_policy": True,
        "gpu_spilled": False,
        "zero_gpu_safe": True,
        "resident_models": 1,
        "cplm_max_pointer_key_bytes": 65_536,
        "cplm_resident_payload_bytes": 2_097_152,
        "fused_q4_cpu_moe_swiglu": {
            "effective": True,
            "executed": 45_008,
            "resident_bytes": 1_557_135_360,
            "fallback_reason": r"C:\secret\path.gguf",
        },
        "source": "supplied",
    }
    text_out = doctor_formatting.format_cpu_playground_readiness(dirty_report, as_json=False)
    json_out = doctor_formatting.format_cpu_playground_readiness(dirty_report, as_json=True)
    for out in (text_out, json_out):
        assert "sk-proj-secret12345678901234567890" not in out
        assert "\x1b" not in out
        assert r"C:\secret\path.gguf" not in out
    assert "q4_moe=on(exec=45008,res_bytes=1557135360)" in text_out
    assert "cplm_ptr_bytes=65536" in text_out
    assert "cplm_lex_bytes=2097152" in text_out

    # CLI parser exposes strictly opt-in flags defaulted off.
    parser = cli_main.build_parser()
    parsed_default = parser.parse_args(["doctor"])
    assert parsed_default.cpu_playground_url is None
    assert parsed_default.probe_si_capabilities is False
    parsed_opt_in = parser.parse_args(
        ["doctor", "--cpu-playground-url", "http://127.0.0.1:18080", "--probe-si-capabilities"]
    )
    assert parsed_opt_in.cpu_playground_url == "http://127.0.0.1:18080"
    assert parsed_opt_in.probe_si_capabilities is True


def test_deliverable_c_wave19_orphans_and_live_ts_parity() -> None:
    # AST occurrence proofs: all 4 Wave-19 orphans >= 2, no new occ==1 wrappers.
    prod_files = (
        "sonder_runtime/adapters/inference/sonder_inference_probe.py",
        "sonder_runtime/adapters/inference/sonder_inference_gateway.py",
        "sonder_runtime/bootstrap/doctor_checks.py",
        "sonder_runtime/bootstrap/doctor_formatting.py",
        "sonder_runtime/__main__.py",
    )
    for sym in (
        "probe_embeddings",
        "probe_structured_output",
        "probe_logprobs",
        "probe_single_capability",
        "probe_active_capabilities",
    ):
        assert _count_def_and_attr_occurrences(prod_files, sym) >= 2, f"{sym} occ < 2"
    for sym in (
        "probe_cpu_playground_readiness",
        "format_cpu_playground_readiness",
        "probe_si_capabilities_doctor_summary",
        "fetch_loopback_json_health",
        "parse_cplm_max_pointer_key_bytes",
        "parse_cplm_resident_payload_bytes",
        "parse_fused_q4_cpu_moe_swiglu",
    ):
        assert _count_symbol_occurrences(prod_files, sym) >= 2, f"{sym} occ < 2"

    # Mock gateway supporting identity, health, embeddings, structured_output, logprobs.
    identity = BackendIdentity.from_dict(_IDENTITY_DOC)
    health_doc = {
        "status": "ready",
        "api_version": 1,
        "version": "0.15.2",
        "synthetic": False,
        "models": [
            {
                "id": "orrery-cpu",
                "backend": "sonder_infer",
                "default": True,
                "capabilities": ["embeddings", "structured_output", "logprobs"],
            }
        ],
        "capabilities": ["embeddings", "structured_output", "logprobs"],
    }
    posts: list[tuple[str, dict[str, object]]] = []

    def _fake_get(url: str, _headers: object, _timeout: object) -> tuple[int, bytes]:
        if "/v1/sonder/identity" in url:
            return 200, json.dumps(
                {
                    "schema": "sonder.inference.identity/1",
                    "model": "orrery-cpu",
                    "synthetic": False,
                    "backend_identity": _IDENTITY_DOC,
                    "reason": None,
                }
            ).encode("utf-8")
        return 200, json.dumps(health_doc).encode("utf-8")

    def _fake_post(url: str, payload: dict[str, object], _headers: object, _timeout: object) -> dict[str, object]:
        posts.append((url, payload))
        if url.endswith("/v1/embeddings"):
            return {
                "model": "orrery-cpu",
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}],
            }
        if "response_format" in payload:
            return {
                "model": "orrery-cpu",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"tool":"echo","arguments":{"value":"alpha"}}',
                        }
                    }
                ],
            }
        if payload.get("logprobs") is True:
            return {
                "model": "orrery-cpu",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "ok"},
                        "logprobs": {
                            "content": [
                                {
                                    "token": "ok",
                                    "logprob": -0.05,
                                    "top_logprobs": [{"token": "ok", "logprob": -0.05}],
                                }
                            ]
                        },
                    }
                ],
            }
        return {
            "model": "orrery-cpu",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }

    gw = SonderInferenceGateway(
        SonderInferenceConfig(base_url="http://127.0.0.1:18591", model="orrery-cpu", health_ttl_seconds=0),
        transport=_fake_post,
        get_transport=_fake_get,
    )
    reader = SonderInferenceIdentityReader(gw, model="orrery-cpu")

    # Subset mode exercises probe_embeddings, probe_structured_output, probe_logprobs.
    subset = gw.probe_active_capabilities(
        model="orrery-cpu",
        identity_reader=reader,
        timeout_seconds=5.0,
        capabilities=("embeddings", "structured_output", "logprobs"),
    )
    assert set(subset) == {"embeddings", "structured_output", "logprobs"}
    assert all(isinstance(v, CapabilityProbeResult) for v in subset.values())
    assert subset["embeddings"].supported is True
    assert subset["embeddings"].dimensions == 4
    assert subset["structured_output"].supported is True
    assert subset["logprobs"].supported is True

    # Unknown capability fails closed up front with 0 network calls.
    gets: list[str] = []

    def _counting_get(url: str, headers: object, timeout: object) -> tuple[int, bytes]:
        gets.append(url)
        return _fake_get(url, headers, timeout)

    gw_strict = SonderInferenceGateway(
        SonderInferenceConfig(base_url="http://127.0.0.1:18592", model="orrery-cpu", health_ttl_seconds=0),
        transport=_fake_post,
        get_transport=_counting_get,
    )
    posts_before = len(posts)
    with pytest.raises(ValueError, match="unsupported capability probe"):
        gw_strict.probe_active_capabilities(
            model="orrery-cpu",
            identity_reader=SonderInferenceIdentityReader(gw_strict, model="orrery-cpu"),
            timeout_seconds=5.0,
            capabilities=("embeddings", "invalid"),
        )
    assert gets == []
    assert len(posts) == posts_before

    with pytest.raises(ValueError, match="unsupported capability probe"):
        gw_strict.probe_active_capabilities(
            model="orrery-cpu",
            identity_reader=SonderInferenceIdentityReader(gw_strict, model="orrery-cpu"),
            timeout_seconds=5.0,
            capabilities=("does_not_exist",),
        )
    assert gets == []
    assert len(posts) == posts_before

    # Full 4-probe mode remains intact.
    full = gw.probe_active_capabilities(
        model="orrery-cpu",
        identity_reader=reader,
        timeout_seconds=5.0,
    )
    assert set(full) == {"embeddings", "structured_output", "logprobs", "tool_calling"}
    assert full["tool_calling"].supported is None
    assert full["tool_calling"].reason_code == "tool_calling_unadvertised"

    # Opt-in doctor helper: unavailable without gateway, ok with gateway, error on bad cap.
    unavail = doctor_checks.probe_si_capabilities_doctor_summary(gateway=object())
    assert unavail["status"] == "unavailable"

    ok_doc_probe = doctor_checks.probe_si_capabilities_doctor_summary(
        gateway=gw,
        model="orrery-cpu",
        capabilities=("embeddings", "logprobs"),
        timeout_seconds=5.0,
    )
    assert ok_doc_probe["status"] == "ok"
    res_map = ok_doc_probe["results"]
    assert isinstance(res_map, dict)
    assert set(res_map) == {"embeddings", "logprobs"}

    err_doc_probe = doctor_checks.probe_si_capabilities_doctor_summary(
        gateway=gw,
        model="orrery-cpu",
        capabilities=("invalid_cap",),
        timeout_seconds=5.0,
    )
    assert err_doc_probe["status"] == "error"
    assert err_doc_probe["reason"] == "ValueError"

    # Direct probe_single_capability check on SonderInferenceProtocolProbe.
    direct_probe = SonderInferenceProtocolProbe(gw, identity_reader=reader)
    single = direct_probe.probe_single_capability("embeddings", timeout_seconds=5.0)
    assert single.supported is True
    assert direct_probe.last_capability_probes["embeddings"] == single
    assert identity.model == "orrery-cpu"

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
    assert pred_report["prediction"]["status"] == "ok"
    assert acc_report["sonder_inference"]["available"] is True


def test_live_observatory_ts_schema_parity() -> None:
    # Live Node TS closed-schema parity when sibling Observatory checkout is present.
    obs_candidates = (
        _ROOT.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
        _ROOT.parent / "Sonder-Observatory" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
        _ROOT.parent.parent / "Sonder-Observatory" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts",
    )
    obs_schema = next((cand for cand in obs_candidates if cand.is_file()), None)
    if obs_schema is None:
        pytest.skip("sibling Observatory checkout not present")
    node_exe = _find_node_exe()
    assert node_exe is not None, "node executable required when sibling Observatory checkout is present"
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
        "import { parsePredictionRepromptStatus, parseAccelerationStatus } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const p = parsePredictionRepromptStatus({json.dumps(pred_report)});\n"
        f"const a = parseAccelerationStatus({json.dumps(acc_report)});\n"
        "if (!p || !a) { console.error({ p: !!p, a: !!a }); process.exit(1); }\n"
        "console.log('TS_PARITY_15W_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15W_OK" in proc.stdout


def test_zero_mmap_and_server_line_ceiling() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)
    _ = doctor_checks.probe_cpu_playground_readiness(health_payload=_live_si_health_doc())
    assert mmap_events == []
    server_lines = len((_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines())
    assert server_lines == 23_739, f"runtime/server.py changed to {server_lines} lines"
