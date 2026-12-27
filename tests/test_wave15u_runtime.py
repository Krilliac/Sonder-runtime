"""Wave-15U Runtime verification tests:
- Sensitive dict-key redaction in ``scrub_doctor_payload`` (opaque secrets under
  sensitive keys, nested structures, scrubbed dynamic dict keys, preserved
  64-hex SHA-256 digests, and live Node Observatory TS closed-schema parity)
- Final line-level ``scrub_doctor_text`` on ``render_reprompt_status`` and
  ``render_watch_status`` text modes while preserving benign formatting
- Fail-closed ``NextPromptService.reset_session`` when an active KV prefix hook
  is bound without a ``PackScope`` (raises ``PermissionError`` before mutation)
- SI Wave-15T ``prefix_coalescer`` (9-key role breakdown + legacy 6-key),
  ``cplm.q8_projection_bytes``, and doctor formatting tokens
- Direct wiring (NO ``getattr``) of all 4 Wave-17 ``HealthSnapshot`` AST orphans:
  ``batch_planner_preemption``, ``prefix_checkpoint_malformed``,
  ``moe_routing_truncation``, and ``model_footprints``
- Zero cold network probes, zero ``mmap`` audit events, and
  ``runtime/server.py <= 23,739`` lines
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    SonderInferenceConfig,
    SonderInferenceGateway,
    parse_cplm_q8_projection_bytes,
    parse_prefix_coalescer,
    summarize_decode_telemetry,
)
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    build_prediction_reprompt_status,
    scrub_doctor_payload,
)
from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
    NextPromptKvPrefixHook,
    PackScope,
)
from sonder_runtime.application.prediction.next_prompt_service import (
    NextPromptService,
)
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.domain.ctw_next_prompt import WorkflowPredictor
from sonder_runtime.domain.next_prompt import MarkovTransitionModel
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rp_facade

_HEX64 = hashlib.sha256(b"wave15u-canonical-digest").hexdigest()
_JS_MAX_SAFE_INT = (1 << 53) - 1


class _FakePrepacker:
    def prepack_async(self, *_a: object, **_kw: object) -> None:
        pass

    def invalidate(self, *_a: object, **_kw: object) -> None:
        pass

    def status_snapshot(self) -> dict[str, object]:
        return {"status": "cold", "dirty_blocks": 0, "block_count": 0}


class _FakePressure:
    def sample(self) -> object:
        return None


class _FakeSink:
    def __init__(self) -> None:
        self.revoked: list[tuple[object, ...]] = []

    def try_pin(self, _h: object) -> bool:
        return True

    def revoke(self, *args: object) -> None:
        self.revoked.append(args)


class _MemStore:
    def __init__(self, model: MarkovTransitionModel) -> None:
        self.model = model
        self.save_calls = 0

    def load(self) -> MarkovTransitionModel:
        return self.model

    def save(self, model: MarkovTransitionModel) -> None:
        self.model = model
        self.save_calls += 1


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


def test_deliverable_a_sensitive_dict_keys_and_observatory_parity() -> None:
    payload: dict[str, object] = {
        "api_key": "my-custom-opaque-secret-value",
        "Authorization": "CustomScheme opaque_secret_123",
        "client_secret": "opaque-client-secret-xyz",
        "x-api-key": "header-opaque-key-987",
        "db_password": "correct-horse-battery-staple",
        "nested_auth": {
            "private_key": "not-a-pem-just-opaque",
            "refresh_token": ["tok-a", "tok-b", {"deep": "tok-c"}],
            "cookie": "",
            "set-cookie": "[redacted-secret]",
            "empty_already": "[redacted]",
        },
        # Dynamic dict keys carrying secrets, URLs, and raw paths must be scrubbed.
        "https://user:pass@secret.example.com/a": "ok",
        r"C:\Users\alice\private\keys.env": "ok",
        "/home/alice/secrets/id_rsa": "ok",
        "sk-proj-1234567890abcdef123456": "ok",
        # SHA-256 digests and schema keys must NOT match the sensitive-key filter.
        "orrery_w2_repack_sha256": _HEX64,
        "receipt_sha256": _HEX64,
        "principal_sha256": _HEX64,
        "scope_sha256": _HEX64,
        "lex_receipt_sha256": _HEX64,
        "token_count": 42,
        "max_tokens": 128,
    }
    scrubbed = scrub_doctor_payload(payload)
    serialized = json.dumps(scrubbed, sort_keys=True)

    for leaked in (
        "my-custom-opaque-secret-value",
        "CustomScheme opaque_secret_123",
        "opaque-client-secret-xyz",
        "header-opaque-key-987",
        "correct-horse-battery-staple",
        "not-a-pem-just-opaque",
        "tok-a",
        "tok-b",
        "tok-c",
        "user:pass@secret.example.com",
        "secret.example.com",
        r"C:\Users\alice",
        "/home/alice/secrets",
        "sk-proj-1234567890abcdef123456",
    ):
        assert leaked not in serialized, f"leaked {leaked!r} in {serialized!r}"

    assert scrubbed["api_key"] == "[redacted-secret]"
    assert scrubbed["Authorization"] == "[redacted-secret]"
    assert scrubbed["client_secret"] == "[redacted-secret]"
    assert scrubbed["x-api-key"] == "[redacted-secret]"
    assert scrubbed["db_password"] == "[redacted-secret]"
    assert scrubbed["nested_auth"]["private_key"] == "[redacted-secret]"
    assert scrubbed["nested_auth"]["refresh_token"] == [
        "[redacted-secret]",
        "[redacted-secret]",
        {"deep": "[redacted-secret]"},
    ]
    assert scrubbed["nested_auth"]["cookie"] == ""
    assert scrubbed["nested_auth"]["set-cookie"] == "[redacted-secret]"
    assert scrubbed["nested_auth"]["empty_already"] == "[redacted]"
    for digest_key in (
        "orrery_w2_repack_sha256",
        "receipt_sha256",
        "principal_sha256",
        "scope_sha256",
        "lex_receipt_sha256",
    ):
        assert scrubbed[digest_key] == _HEX64
    assert scrubbed["token_count"] == 42
    assert scrubbed["max_tokens"] == 128

    # Additional canonical & camelCase secret keys + non-string secret leaves + bounded walk depth.
    extra_secrets: dict[str, object] = {
        "token": "opaque-tok-1",
        "pwd": "opaque-pwd-1",
        "credential": "opaque-cred-1",
        "credentials": "opaque-creds-1",
        "session_token": "opaque-sess-1",
        "id_token": "opaque-id-1",
        "webhook_secret": "opaque-wh-1",
        "api-secret": "opaque-apisec-1",
        "user_secret": "opaque-usec-1",
        "db_passwd": "opaque-dbpasswd-1",
        "db_pwd": "opaque-dbpwd-1",
        "service_credential": "opaque-svccred-1",
        "aws_secret_access_key": "opaque-aws-1",
        "proxy-authorization": "CustomScheme opaque-proxy-1",
        "dbPassword": "opaque-camel-dbPassword",
        "authToken": "opaque-camel-authToken",
        "clientSecret": "opaque-camel-clientSecret",
        "refreshToken": "opaque-camel-refreshToken",
        # Non-string leaves under sensitive keys.
        "pin_token": 123456,
        "zero_pwd": 0,
        "float_secret": 3.14159,
        "bytes_secret": b"raw-secret-bytes",
        "bytearray_secret": bytearray(b"raw-secret-ba"),
        "empty_bytes_secret": b"",
        "none_secret": None,
        "bool_secret": True,
        "obj_secret": object(),
        # Safe non-secret keys must not be redacted.
        "coalesced_tokens_saved": 2048,
        "maxTokens": 512,
        "mypassword": "not-a-boundary-match",
    }
    scrubbed_extra = scrub_doctor_payload(extra_secrets)
    for k in (
        "token",
        "pwd",
        "credential",
        "credentials",
        "session_token",
        "id_token",
        "webhook_secret",
        "api-secret",
        "user_secret",
        "db_passwd",
        "db_pwd",
        "service_credential",
        "aws_secret_access_key",
        "proxy-authorization",
        "dbPassword",
        "authToken",
        "clientSecret",
        "refreshToken",
        "pin_token",
        "zero_pwd",
        "float_secret",
        "bytes_secret",
        "bytearray_secret",
        "obj_secret",
    ):
        assert scrubbed_extra[k] == "[redacted-secret]", f"key {k!r} not redacted: {scrubbed_extra[k]!r}"
    assert scrubbed_extra["empty_bytes_secret"] == b""
    assert scrubbed_extra["none_secret"] is None
    assert scrubbed_extra["bool_secret"] is True
    assert scrubbed_extra["coalesced_tokens_saved"] == 2048
    assert scrubbed_extra["maxTokens"] == 512

    # Deeply nested dict (100 levels) must terminate cleanly without RecursionError.
    deep: object = "leaf-secret-should-not-pass"
    for _ in range(100):
        deep = {"a": deep}
    deep_scrubbed = scrub_doctor_payload(deep)
    assert "leaf-secret-should-not-pass" not in json.dumps(deep_scrubbed)
    assert "[redacted-secret]" in json.dumps(deep_scrubbed)

    # JWT spanning char 64/128/256 must be redacted intact BEFORE truncation.
    spanning_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6InNlY3JldF91c2VyIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    jwt_doc: dict[str, object] = {
        "backends": [
            {
                "name": "primary",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "batch_planner": {
                            "active_preemptions": 1,
                            "last_preemption_victim_action": f"evict {spanning_jwt}",
                        },
                        "moe_routing": {
                            "schema": f"{'s' * 100} {spanning_jwt}",
                            "truncated": False,
                        },
                    }
                },
            }
        ],
        "models": [
            {
                "id": f"{'m' * 220} {spanning_jwt}",
                "footprint": {"ram": 100, "vram": 200},
            }
        ],
    }
    jwt_summary = summarize_decode_telemetry(jwt_doc, source="supplied")
    jwt_serialized = json.dumps(jwt_summary)
    assert "eyJhbGciOiJIUzI1Ni" not in jwt_serialized
    assert "eyJzdWIiOiIxMjM0NTY3ODkw" not in jwt_serialized
    assert "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV" not in jwt_serialized
    assert len(jwt_summary["batch_planner_preemption"]["last_victim_action"]) <= 64
    assert len(jwt_summary["moe_routing_truncation"]["schema"]) <= 128
    assert len(jwt_summary["model_footprints"][0]["model_id"]) <= 128

    # R3: extra camelCase/snake_case secret keys (without colliding on session_key)
    # and 4050-char URL + JWT straddling index 4096 in parse_batch_planner_preemption.
    r3_keys: dict[str, object] = {
        "secretAccessKey": "opaque-sak",
        "awsSecretAccessKey": "opaque-aws-sak",
        "passphrase": "opaque-passphrase",
        "signingKey": "opaque-signing-camel",
        "signing_key": "opaque-signing-snake",
        "encryptionKey": "opaque-enc-camel",
        "encryption_key": "opaque-enc-snake",
        "masterKey": "opaque-master-camel",
        "master_key": "opaque-master-snake",
        "accessKey": "opaque-access-camel",
        "access_key": "opaque-access-snake",
        "authKey": "opaque-auth-camel",
        "auth_key": "opaque-auth-snake",
        "session_key": "sess-ident-123",
    }
    r3_scrubbed = scrub_doctor_payload(r3_keys)
    for k in (
        "secretAccessKey",
        "awsSecretAccessKey",
        "passphrase",
        "signingKey",
        "signing_key",
        "encryptionKey",
        "encryption_key",
        "masterKey",
        "master_key",
        "accessKey",
        "access_key",
        "authKey",
        "auth_key",
    ):
        assert r3_scrubbed[k] == "[redacted-secret]", f"key {k!r} not redacted"
    assert r3_scrubbed["session_key"] == "sess-ident-123"

    from sonder_runtime.adapters.inference.sonder_inference_gateway import (
        parse_batch_planner_preemption,
    )

    straddle_val = "https://example.com/" + ("a" * 4050) + " " + spanning_jwt
    bp_straddle = parse_batch_planner_preemption(
        {
            "backends": [
                {
                    "name": "primary",
                    "default": True,
                    "runtime": {
                        "diagnostics": {
                            "batch_planner": {
                                "active_preemptions": 1,
                                "last_preemption_victim_action": straddle_val,
                            }
                        }
                    },
                }
            ]
        }
    )
    assert bp_straddle is not None
    assert bp_straddle.last_victim_action is not None
    assert "example.com" not in bp_straddle.last_victim_action
    assert "eyJhbGciOiJIUzI1Ni" not in bp_straddle.last_victim_action
    assert bp_straddle.last_victim_action == "[redacted-url] [REDACTED]"

    # Live Node TS parity against Observatory closed-key schemas after scrubbing.
    root = Path(__file__).resolve().parent.parent
    obs_schema = (
        root.parent / "obs-ag-wave7" / "src" / "ingest" / "live" / "diagnosticsSchemas.ts"
    )
    node_exe = _find_node_exe()
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})")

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
    assert pred_report["kv_prefix_hook"]["scope_sha256_prefix"] == _HEX64[:12]
    assert acc_report["sonder_inference"]["cplm"]["tree2_lazy_sha256"] == _HEX64

    js = (
        "import { parsePredictionRepromptStatus, parseAccelerationStatus } "
        f"from {json.dumps(obs_schema.as_uri())};\n"
        f"const p = parsePredictionRepromptStatus({json.dumps(pred_report)});\n"
        f"const a = parseAccelerationStatus({json.dumps(acc_report)});\n"
        "if (!p || !a) { console.error({ p: !!p, a: !!a }); process.exit(1); }\n"
        "console.log('TS_PARITY_15U_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15U_OK" in proc.stdout


def test_deliverable_a_line_level_watch_and_reprompt_text_scrubbing() -> None:
    assert rp_facade.render_watch_status([], as_json=False) == "watches: none active"

    watches = [
        {
            "watch_id": r"w1 C:\Users\alice\id.txt",
            "kind": "ci",
            "repo": "https://user:pass@github.example/org/repo",
            "branch": "sk-proj-1234567890abcdef123456",
        },
        {
            "watch_id": "w2",
            "kind": "task",
            "task_id": "task-1 /home/alice/secrets/keys.json",
        },
        {
            "watch_id": "w3",
            "kind": "file",
            "relpath": r"C:\Users\alice\private\token.env",
        },
        {
            "watch_id": "w4",
            "kind": "timer",
            "delay_seconds": 30,
        },
    ]
    watch_text = rp_facade.render_watch_status(watches, as_json=False)
    for leaked in (
        r"C:\Users\alice",
        "/home/alice/secrets",
        "user:pass@github.example",
        "sk-proj-1234567890abcdef123456",
        "token.env",
        "keys.json",
    ):
        assert leaked not in watch_text, f"leaked {leaked!r} in {watch_text!r}"
    assert "timer: 30s" in watch_text

    # Benign reprompt status keeps exact formatting; cross-field URL/token still scrubbed.
    benign = rp_facade.render_reprompt_status(
        {
            "armed": False,
            "paused": True,
            "mode": "auto",
            "reprompt_count": 0,
            "max_reprompts": 3,
            "elapsed_seconds": 0,
            "max_wall_seconds": 60,
            "objective": "Fix failing tests",
            "halt_reason": "paused",
        },
        as_json=False,
    )
    assert "  objective: Fix failing tests" in benign
    assert "  halt_reason: paused" in benign

    cross_field = rp_facade.render_reprompt_status(
        {
            "armed": True,
            "paused": False,
            "mode": "auto",
            "reprompt_count": 1,
            "max_reprompts": 5,
            "elapsed_seconds": 2,
            "max_wall_seconds": 60,
            "objective": "Bearer abcdefgh1234567890",
            "planner": {
                "planner_backend": "p4_conformal_ctw",
                "action": "run_tests",
                "frontier": "test",
                "regime": "green",
                "prefetch_hint": r"C:\Users\bob\secret.env",
            },
        },
        as_json=False,
    )
    assert "abcdefgh1234567890" not in cross_field
    assert r"C:\Users\bob" not in cross_field
    assert "Bearer [REDACTED]" in cross_field
    assert "prefetch=[redacted-path]" in cross_field


def test_deliverable_a_reset_session_fails_closed_without_scope() -> None:
    pack_scope = PackScope("owner", "proj-15u", "s1", "tmpl-v1")
    sink = _FakeSink()
    hook = NextPromptKvPrefixHook(
        pack_scope,
        _FakePrepacker(),  # type: ignore[arg-type]
        _FakePressure(),  # type: ignore[arg-type]
        sink,  # type: ignore[arg-type]
    )
    wf = WorkflowPredictor()
    wf._history = (1, 2, 3)
    wf._active_scope = "proj-15u"
    store = _MemStore(MarkovTransitionModel(ctw=wf))
    svc = NextPromptService(
        store=store,
        kv_hook=hook,
        kv_scope=None,
        workflow_predictor=wf,
    )
    svc._pending_top1_by_scope["keep"] = ("intent", "test")
    svc._planner_context = ()
    stale_before = svc._stale_revokes

    with pytest.raises(PermissionError, match="PackScope is required"):
        svc.reset_session(scope=None)

    assert wf._history == (1, 2, 3)
    assert wf._active_scope == "proj-15u"
    assert svc._pending_top1_by_scope == {"keep": ("intent", "test")}
    assert svc._stale_revokes == stale_before
    assert store.save_calls == 0
    assert sink.revoked == []

    # Explicit kv_hook passed at call time with scope=None also fails closed.
    svc_unbound = NextPromptService(store=store, workflow_predictor=wf)
    svc_unbound._pending_top1_by_scope["keep2"] = ("intent", "build")
    with pytest.raises(PermissionError, match="PackScope is required"):
        svc_unbound.reset_session(scope=None, kv_hook=hook)
    assert wf._history == (1, 2, 3)
    assert svc_unbound._pending_top1_by_scope == {"keep2": ("intent", "build")}
    assert store.save_calls == 0


def test_deliverable_b_and_c_coalescer_cplm_and_wave17_orphans() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)

    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected cold health probe: {url}")

    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18390", model="default"),
        get_transport=_forbid_get,
    )

    # Cold cache: zero probes, available=False, all Wave-15U keys present.
    cold = gw.decode_telemetry_summary()
    assert cold == {
        "available": False,
        "source": "unavailable",
        "fused_q8_lm_head": None,
        "tree_draft_verify": None,
        "prefix_coalescer": None,
        "cplm_q8_projection_bytes": None,
        "cplm_max_pointer_key_bytes": None,
        "cplm_resident_payload_bytes": None,
        "fused_q4_cpu_moe_swiglu": None,
        "concurrent_spec_cost_gate": None,
        "batch_planner_preemption": None,
        "batch_planner_estimator": None,
        "prefix_checkpoint_malformed": False,
        "moe_routing_truncation": None,
        "model_footprints": [],
    }
    assert probe_hits == []

    # Legacy 6-key prefix_coalescer payload without role breakdown.
    legacy_doc: dict[str, object] = {
        "effective_execution_diagnostics": {
            "prefix_coalescer": {
                "coalesced_groups": 4,
                "coalesced_followers": 9,
                "coalesced_tokens_saved": 2048,
                "coalesce_fallbacks_timeout": 1,
                "coalesce_fallbacks_producer_failed": 0,
                "coalescer_active_groups": 2,
            },
            "cplm": {"q8_projection_bytes": 0},
        }
    }
    legacy_summary = gw.decode_telemetry_summary(legacy_doc)
    assert legacy_summary["available"] is True
    assert legacy_summary["prefix_coalescer"] == {
        "coalesced_groups": 4,
        "coalesced_followers": 9,
        "coalesced_tokens_saved": 2048,
        "coalesce_fallbacks_timeout": 1,
        "coalesce_fallbacks_producer_failed": 0,
        "coalescer_active_groups": 2,
        "active_slots": 0,
        "producer_slots": 0,
        "held_follower_slots": 0,
        "has_role_breakdown": False,
    }
    assert legacy_summary["cplm_q8_projection_bytes"] == 0
    legacy_text = doctor_formatting.format_reprompt_prediction_doctor_summary(
        {"authorized_scope_ok": True, "si_decode_telemetry": legacy_summary},
        as_json=False,
    )
    assert "SI Decode: coalescer_groups=2 cplm_q8_bytes=0" in legacy_text

    # Full Wave-15T 9-key prefix_coalescer (relaxed-atomic tolerant) + cplm + 4 Wave-17 HealthSnapshot properties.
    full_doc: dict[str, object] = {
        "backends": [
            {
                "name": "primary",
                "default": True,
                "runtime": {
                    "diagnostics": {
                        "prefix_coalescer": {
                            "coalesced_groups": 10,
                            "coalesced_followers": 25,
                            "coalesced_tokens_saved": 8192,
                            "coalesce_fallbacks_timeout": 1,
                            "coalesce_fallbacks_producer_failed": 2,
                            "coalescer_active_groups": 3,
                            # Deliberately mismatched sums simulate relaxed-atomic read.
                            "active_slots": 7,
                            "producer_slots": 2,
                            "held_follower_slots": 4,
                        },
                        "cplm": {
                            "q8_projection_bytes": 134_217_728,
                        },
                        "batch_planner": {
                            "active_preemptions": 1,
                            "preemption_spills": 3,
                            "preemption_recomputes": 2,
                            "last_preemption_recompute_us": 450.5,
                            "last_preemption_spill_us": 120.25,
                            "last_preemption_used_spill": True,
                            "last_preemption_victim_action": r"spill C:\Users\alice\x",
                        },
                        # Malformed last_prefix_checkpoint_event flips prefix_checkpoint_malformed=True.
                        "last_prefix_checkpoint_event": "not-a-mapping",
                        "moe_routing": {
                            "schema": "sonder.inference.moe_routing_telemetry/1",
                            "truncated": True,
                            "omitted_layers": 2,
                            "omitted_experts": 16,
                            "reported_layers": 4,
                        },
                    }
                },
            }
        ],
        "models": [
            {
                "id": r"qwen3-8b C:\models\secret.gguf",
                "footprint": {"ram": 4_294_967_296, "vram": 8_589_934_592},
            },
            {
                "id": "draft-1b",
                "footprint": {"ram": 536_870_912, "vram": 1_073_741_824},
            },
        ],
    }
    gw._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18390",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document=full_doc,
    )
    cached = gw.decode_telemetry_summary()
    assert cached["available"] is True
    assert cached["source"] == "cached"
    assert cached["prefix_coalescer"] == {
        "coalesced_groups": 10,
        "coalesced_followers": 25,
        "coalesced_tokens_saved": 8192,
        "coalesce_fallbacks_timeout": 1,
        "coalesce_fallbacks_producer_failed": 2,
        "coalescer_active_groups": 3,
        "active_slots": 7,
        "producer_slots": 2,
        "held_follower_slots": 4,
        "has_role_breakdown": True,
    }
    assert cached["cplm_q8_projection_bytes"] == 134_217_728
    assert cached["prefix_checkpoint_malformed"] is True
    bp = cached["batch_planner_preemption"]
    assert isinstance(bp, dict)
    assert bp["active_preemptions"] == 1
    assert bp["spill_count"] == 3
    assert bp["recompute_count"] == 2
    assert r"C:\Users\alice" not in str(bp["last_victim_action"])
    assert cached["moe_routing_truncation"] == {
        "schema": "sonder.inference.moe_routing_telemetry/1",
        "truncated": True,
        "omitted_layers": 2,
        "omitted_experts": 16,
        "reported_layers": 4,
    }
    assert cached["model_footprints"] == [
        {
            "model_id": "qwen3-8b [redacted-path]",
            "ram_bytes": 4_294_967_296,
            "vram_bytes": 8_589_934_592,
        },
        {
            "model_id": "draft-1b",
            "ram_bytes": 536_870_912,
            "vram_bytes": 1_073_741_824,
        },
    ]

    # Malformed checkpoint alone still marks available=True.
    malformed_only = summarize_decode_telemetry(
        {"diagnostics": {"last_prefix_checkpoint_event": 123}},
        source="supplied",
    )
    assert malformed_only["available"] is True
    assert malformed_only["prefix_checkpoint_malformed"] is True

    # Fail-closed parsing on negative, bool, float, NaN, unsafe int, empty dicts.
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": -1}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": True}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": 1.5}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": float("nan")}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": _JS_MAX_SAFE_INT + 1}}}) is None
    # Wave-15V: partial dicts missing any of the 6 core base keys fail closed to None.
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"active_slots": 1}}}) is None
    assert parse_prefix_coalescer({"diagnostics": {"prefix_coalescer": {"coalesced_groups": 2, "active_slots": 1}}}) is None

    assert parse_cplm_q8_projection_bytes({"diagnostics": {"cplm": {}}}) is None
    assert parse_cplm_q8_projection_bytes({"diagnostics": {"cplm": {"q8_projection_bytes": -1}}}) is None
    assert parse_cplm_q8_projection_bytes({"diagnostics": {"cplm": {"q8_projection_bytes": True}}}) is None
    assert parse_cplm_q8_projection_bytes({"diagnostics": {"cplm": {"q8_projection_bytes": 1.0}}}) is None
    assert parse_cplm_q8_projection_bytes({"diagnostics": {"cplm": {"q8_projection_bytes": _JS_MAX_SAFE_INT + 1}}}) is None

    # Surfaced on outer reprompt_prediction_doctor_summary, NOT inside closed Observatory schema.
    summary = doctor_checks.reprompt_prediction_doctor_summary(gateway=gw)
    assert summary["si_decode_telemetry"] == cached
    pr_inner = summary["prediction_reprompt_status"]
    assert isinstance(pr_inner, dict)
    for forbidden_key in (
        "si_decode_telemetry",
        "prefix_coalescer",
        "cplm_q8_projection_bytes",
        "batch_planner_preemption",
        "prefix_checkpoint_malformed",
        "moe_routing_truncation",
        "model_footprints",
    ):
        assert forbidden_key not in pr_inner
    doctor_text = doctor_formatting.format_reprompt_prediction_doctor_summary(summary, as_json=False)
    assert "SI Decode: coalescer=7/2/4(groups=3) cplm_q8_bytes=134217728" in doctor_text
    assert probe_hits == []

    # Direct AST attribute-read proof (no getattr) for all 4 Wave-17 HealthSnapshot properties.
    root = Path(__file__).resolve().parent.parent
    gw_tree = ast.parse(
        (root / "sonder_runtime" / "adapters" / "inference" / "sonder_inference_gateway.py").read_text(
            encoding="utf-8"
        )
    )
    for prop_name in (
        "batch_planner_preemption",
        "prefix_checkpoint_malformed",
        "moe_routing_truncation",
        "model_footprints",
    ):
        attr_reads = sum(
            1
            for node in ast.walk(gw_tree)
            if isinstance(node, ast.Attribute) and node.attr == prop_name
        )
        assert attr_reads >= 1, f"missing direct attribute read for HealthSnapshot.{prop_name}"

    assert mmap_events == [], f"unexpected mmap audit events: {mmap_events}"
    server_lines = len((root / "runtime" / "server.py").read_bytes().splitlines())
    assert server_lines <= 23_739, f"runtime/server.py exceeded ceiling: {server_lines} > 23739"
