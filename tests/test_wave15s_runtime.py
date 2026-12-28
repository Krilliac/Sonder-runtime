"""Wave-15S Runtime verification tests:
- Explicit ``allowed_root`` pinning in ``cplm_sidecar.verify_w2_repack_bundle_link`` & ``validate_cplm_header``
- Unified ``sonder doctor --prediction`` & REPL ``/reprompt`` / ``/status reprompt`` diagnostics
- Closed-key Observatory wire schema preservation + live Node TS parity
- All 4 Wave-15 Runtime AST orphans (``supports_structured_output``, ``supports_logprobs``,
  ``supports_embeddings``, and ``RePromptWakeupService.journal_enabled``)
- Scoped ``sys.addaudithook`` asserting 0 ``mmap`` events and ``runtime/server.py <= 23,739`` lines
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
from types import SimpleNamespace

import pytest

from runtime import sonder_doctor
from sonder_runtime import __main__ as runtime_main
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    HealthSnapshot,
    PrivateWorkerSpec,
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_journal import (
    RePromptJournal,
)
from sonder_runtime.application.lifecycle_hooks.reprompt_service import (
    RePromptWakeupService,
)
from sonder_runtime.application.observability.acceleration_status import (
    build_acceleration_status,
)
from sonder_runtime.application.observability.prediction_reprompt_status import (
    KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
    PREDICTION_REPROMPT_STATUS_SCHEMA,
    W2_REPACK_PLAN_RECEIPT_SCHEMA,
    build_prediction_reprompt_status,
)
from sonder_runtime.application.prediction.next_prompt_service import (
    NextPromptService,
    TurnContext,
)
from sonder_runtime.bootstrap import acceleration_status, doctor_checks, doctor_formatting
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rp_facade


def _canon_w2_meta(
    *,
    fmt: str,
    blocks: int,
    wire_bytes_data: bytes,
    basename: str,
) -> dict[str, str]:
    groups = blocks * 4 if fmt == "pq2_0" else blocks
    doc = {
        "blocks": blocks,
        "format": fmt,
        "had32_groups": groups,
        "schema": cplm_sidecar.W2_REPACK_BUNDLE_LINK_SCHEMA,
        "sidecar_basename": basename,
        "wire_bytes": len(wire_bytes_data),
        "wire_sha256": hashlib.sha256(wire_bytes_data).hexdigest(),
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        cplm_sidecar.W2_REPACK_META_KEY: raw,
        cplm_sidecar.W2_REPACK_SHA_META_KEY: hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def _make_fixture_receipt(
    *,
    fmt: str,
    blocks: int,
    wire_bytes_data: bytes,
    basename: str,
) -> dict[str, object]:
    mode = "pq2" if fmt == "pq2_0" else "q4"
    bpb = cplm_sidecar.W2_PQ2_BYTES if fmt == "pq2_0" else cplm_sidecar.W2_Q4_BYTES
    elems = blocks * (128 if fmt == "pq2_0" else 32)
    body: dict[str, object] = {
        "blocks": blocks,
        "bytes_per_block": bpb,
        "elements": elems,
        "input_f32_sha256": "a" * 64,
        "mode": mode,
        "output_bin_name": basename,
        "packed_bytes": len(wire_bytes_data),
        "packed_sha256": hashlib.sha256(wire_bytes_data).hexdigest(),
        "schema": "orrery_w2_repack_fixture_v1",
    }
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {**body, "receipt_sha256": hashlib.sha256(canon).hexdigest()}


def _make_cplm_header(w2_meta: dict[str, str]) -> dict[str, object]:
    return {
        "__metadata__": {
            "orrery_cplm_dim": "16",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
            **w2_meta,
        }
    }


def _make_kv_inspect(*, dft_bytes: int = 1024, mtp_len: int = 16, pinned: int = 3) -> dict[str, object]:
    return {
        "schema": KV_PREFIX_INSPECT_RECEIPT_SCHEMA,
        "found": True,
        "payload_bytes": dft_bytes + mtp_len * 4 + 256,
        "dft_state_blob_bytes": dft_bytes,
        "mtp_pending_h_len": mtp_len,
        "token_count": 128,
        "reuse_count": 4,
        "soft_lease_active": True,
        "pin_count": 1,
        "pinned_entries": pinned,
    }


def _make_w2_plan(*, blocks: int = 1024, training_active: bool = True) -> dict[str, object]:
    groups = blocks * 4
    return {
        "schema": W2_REPACK_PLAN_RECEIPT_SCHEMA,
        "format": "pq2_0",
        "blocks": blocks,
        "had32_groups": groups,
        "execution_tier": "CPU_CCD1_AVX2",
        "meets_2048_floor": groups >= 2048,
        "igpu_isolated_verified": False,
        "training_active": training_active,
        "estimated_ccd1_us": 400.0,
        "estimated_igpu_us": 120.0,
        "reason": "training_active_zero_vram",
    }


def test_w2_allowed_root_pinning_and_sanitized_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "MixedCaseRoot"
    sub_dir = root_dir / "BundleSubDir"
    sub_dir.mkdir(parents=True)
    outside_dir = tmp_path / "OutsideDir"
    outside_dir.mkdir()

    pq2_data = b"\x3c" * (8 * cplm_sidecar.W2_PQ2_BYTES)
    w2_name = "weights.w2.bin"
    meta = _canon_w2_meta(fmt="pq2_0", blocks=8, wire_bytes_data=pq2_data, basename=w2_name)
    rec_doc = _make_fixture_receipt(fmt="pq2_0", blocks=8, wire_bytes_data=pq2_data, basename=w2_name)

    # Valid bundle directly under allowed_root and under nested subdir.
    for target_dir in (root_dir, sub_dir):
        sidecar = target_dir / "model.cplm.safetensors"
        sidecar.write_bytes(b"placeholder")
        (target_dir / w2_name).write_bytes(pq2_data)
        (target_dir / f"{w2_name}.receipt.json").write_text(json.dumps(rec_doc), encoding="utf-8")

        res = cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sidecar, allowed_root=root_dir
        )
        assert res["status"] == "verified", res

        errs, summary = cplm_sidecar.validate_cplm_header(
            _make_cplm_header(meta), sidecar_path=sidecar, allowed_root=root_dir
        )
        assert errs == []
        assert summary["w2_bundle_status"] == "verified"

    # Mixed/lowercase Windows allowed_root casing must still verify on disk.
    sub_sidecar = sub_dir / "model.cplm.safetensors"
    if os.name == "nt":
        lower_root = Path(str(root_dir).lower())
        lower_sidecar = Path(str(sub_sidecar).lower())
        res_case = cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=lower_sidecar, allowed_root=lower_root
        )
        assert res_case["status"] == "verified", res_case

    # Backwards-compatible allowed_root=None still works.
    assert (
        cplm_sidecar.verify_w2_repack_bundle_link(meta, sidecar_path=sub_sidecar)["status"]
        == "verified"
    )

    def _assert_sanitized_invalid(res_obj: dict[str, object]) -> None:
        assert res_obj["status"] == "invalid"
        errors = res_obj.get("errors")
        assert isinstance(errors, list) and errors
        joined = " | ".join(str(e) for e in errors)
        assert str(tmp_path) not in joined
        assert str(root_dir) not in joined
        assert str(outside_dir) not in joined
        assert "MixedCaseRoot" not in joined
        assert "OutsideDir" not in joined

    # Outside-root sidecar_path refusal.
    outside_sidecar = outside_dir / "model.cplm.safetensors"
    (outside_dir / w2_name).write_bytes(pq2_data)
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=outside_sidecar, allowed_root=root_dir
        )
    )
    errs_out, _ = cplm_sidecar.validate_cplm_header(
        _make_cplm_header(meta), sidecar_path=outside_sidecar, allowed_root=root_dir
    )
    assert errs_out and str(outside_dir) not in " ".join(errs_out)

    # Traversal ".." refusal (escaping and internal).
    esc_sidecar = root_dir / ".." / "OutsideDir" / "model.cplm.safetensors"
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=esc_sidecar, allowed_root=root_dir
        )
    )
    internal_dotdot = root_dir / "BundleSubDir" / ".." / "model.cplm.safetensors"
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=internal_dotdot, allowed_root=root_dir
        )
    )

    # NUL byte refusal in allowed_root and sidecar_path.
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=f"{root_dir}\x00bad"
        )
    )
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=Path(f"{sub_sidecar}\x00bad"), allowed_root=root_dir
        )
    )

    # Missing / non-directory allowed_root refusal.
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=tmp_path / "DoesNotExist"
        )
    )
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=sub_sidecar
        )
    )

    # Symlink / reparse point refusal (simulated via lstat reparse flag so it
    # executes deterministically even without Windows SeCreateSymbolicLinkPrivilege).
    real_lstat = os.lstat

    def _fake_reparse_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        st = real_lstat(path, *args, **kwargs)
        if os.path.normcase(str(path)) == os.path.normcase(str(sub_dir)):
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_nlink=st.st_nlink,
                st_file_attributes=0x400,
                st_reparse_tag=0,
            )  # type: ignore[return-value]
        return st

    monkeypatch.setattr(os, "lstat", _fake_reparse_lstat)
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=root_dir
        )
    )
    monkeypatch.setattr(os, "lstat", real_lstat)

    # R2 regression: ".." inside allowed_root itself is refused.
    dotdot_root = root_dir / "BundleSubDir" / ".."
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=dotdot_root
        )
    )

    # R2 regression: ancestor reparse/symlink on allowed_root refused BEFORE os.path.realpath.
    realpath_calls: list[object] = []
    real_realpath = os.path.realpath

    def _spy_realpath(path: object, *args: object, **kwargs: object) -> str:
        realpath_calls.append(path)
        return real_realpath(path, *args, **kwargs)  # type: ignore[arg-type]

    def _fake_ancestor_reparse_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        st = real_lstat(path, *args, **kwargs)
        if os.path.normcase(str(path)) == os.path.normcase(str(root_dir)):
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_nlink=st.st_nlink,
                st_file_attributes=0x400,
                st_reparse_tag=0,
            )  # type: ignore[return-value]
        return st

    monkeypatch.setattr(os, "lstat", _fake_ancestor_reparse_lstat)
    monkeypatch.setattr(os.path, "realpath", _spy_realpath)
    _assert_sanitized_invalid(
        cplm_sidecar.verify_w2_repack_bundle_link(
            meta, sidecar_path=sub_sidecar, allowed_root=sub_dir
        )
    )
    assert realpath_calls == []
    # R2 regression: direct _stream_hash_w2_companion(..., allowed_root=reparse_root) rejects.
    direct_errs = cplm_sidecar._stream_hash_w2_companion(
        sub_dir / w2_name,
        sub_dir,
        expected_bytes=len(pq2_data),
        expected_sha256=hashlib.sha256(pq2_data).hexdigest(),
        allowed_root=root_dir,
    )
    assert direct_errs and "MixedCaseRoot" not in " ".join(direct_errs)
    monkeypatch.setattr(os, "lstat", real_lstat)
    monkeypatch.setattr(os.path, "realpath", real_realpath)

    # R2 regression: collect_prediction_reprompt_status(sidecar_meta=None, allowed_root=root)
    # must refuse outside sidecar_path BEFORE calling read_safetensors_header_only.
    from sonder_runtime.bootstrap import prediction_reprompt_status as pr_boot

    header_read_calls: list[Path] = []
    real_read_hdr = cplm_sidecar.read_safetensors_header_only

    def _spy_read_hdr(p: Path) -> tuple[object, object]:
        header_read_calls.append(p)
        return real_read_hdr(p)

    monkeypatch.setattr(cplm_sidecar, "read_safetensors_header_only", _spy_read_hdr)
    out_pr = pr_boot.collect_prediction_reprompt_status(
        sidecar_path=outside_sidecar,
        sidecar_meta=None,
        allowed_root=root_dir,
    )
    assert header_read_calls == []
    assert isinstance(out_pr["w2_bundle"], dict)
    assert out_pr["w2_bundle"]["status"] == "invalid"
    monkeypatch.setattr(cplm_sidecar, "read_safetensors_header_only", real_read_hdr)

    # Real symlink/junction check when OS permits.
    link_dir = root_dir / "LinkSub"
    created_link = False
    try:
        os.symlink(outside_dir, link_dir, target_is_directory=True)
        created_link = True
    except (OSError, NotImplementedError):
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            created_link = proc.returncode == 0
    if created_link:
        try:
            _assert_sanitized_invalid(
                cplm_sidecar.verify_w2_repack_bundle_link(
                    meta,
                    sidecar_path=link_dir / "model.cplm.safetensors",
                    allowed_root=root_dir,
                )
            )
        finally:
            try:
                os.rmdir(link_dir)
            except OSError:
                link_dir.unlink(missing_ok=True)


def test_doctor_prediction_repl_reprompt_and_journal_enabled_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scope_owner = ("local", "proj-15s", "default")
    scope_foreign = ("local", "other-proj", "default")

    # RePromptWakeupService with durable journal vs without journal.
    now_t = [10.0]
    journal_path = tmp_path / "reprompt_journal.json"
    journal = RePromptJournal(journal_path)
    svc_journaled = RePromptWakeupService(
        journal=journal,
        clock=lambda: now_t[0],
        monotonic_clock=lambda: now_t[0],
    )
    svc_ephemeral = RePromptWakeupService(journal=None)
    try:
        svc_journaled.add_timer_watch(60.0, timeout_seconds=120.0, resume_prompt="ping", now=10.0)
        svc_journaled.add_timer_watch(600.0, timeout_seconds=900.0, resume_prompt="later", now=10.0)
        now_t[0] = 75.0
        svc_journaled.tick(now=75.0)
        from sonder_runtime.domain.next_prompt import MarkovTransitionModel

        _m_state = {"model": MarkovTransitionModel()}

        class _MemStore:
            def load(self) -> MarkovTransitionModel:
                return _m_state["model"]

            def save(self, model: MarkovTransitionModel) -> None:
                _m_state["model"] = model

        np_svc = NextPromptService(store=_MemStore())  # type: ignore[arg-type]
        preds = np_svc.predict(TurnContext(last_prompt="run pytest", outcome="error"), top_k=3)
        assert preds
        np_svc.observe_turn(TurnContext(last_prompt="run pytest", outcome="error"), preds[0].prompt)
        np_svc.predict(TurnContext(last_prompt="run pytest", outcome="error"), top_k=3)
        np_svc.observe_turn(TurnContext(last_prompt="run pytest", outcome="error"), "unrelated weather note")
        np_svc.predict(TurnContext(last_prompt="run pytest", outcome="error"), top_k=3)
        np_svc.invalidate_pending_prediction(TurnContext(last_prompt="run pytest").resolved_scope_id())

        gw = SonderInferenceGateway(
            config=SonderInferenceConfig(base_url="http://127.0.0.1:18080", model="default"),
        )
        gw._health_cache = HealthSnapshot(
            state="ready",
            base_url="http://127.0.0.1:18080",
            detail="ok",
            checked_at=datetime.now(timezone.utc),
            checked_monotonic=time.monotonic(),
            document={
                "status": "ready",
                "capabilities": ["rerank", "fim", "structured_output", "logprobs", "embeddings"],
            },
        )
        insp = _make_kv_inspect(dft_bytes=12345, mtp_len=32, pinned=5)
        plan = _make_w2_plan(blocks=1024, training_active=True)

        # Bind KV scope owner on journaled service so foreign scope is rejected.
        from sonder_runtime.application.prediction.kv_prefix_prewarm_hook import (
            NextPromptKvPrefixHook,
            PackScope,
        )

        pack_scope = PackScope("owner", "proj-15s", "s1", "tmpl-v1")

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
            def try_pin(self, _h: object) -> bool:
                return True

            def revoke_generation(self, *_a: object) -> None:
                pass

        hook = NextPromptKvPrefixHook(
            pack_scope,
            _FakePrepacker(),  # type: ignore[arg-type]
            _FakePressure(),  # type: ignore[arg-type]
            _FakeSink(),  # type: ignore[arg-type]
        )
        svc_journaled.bind_kv_prefix_hook(hook, pack_scope, authorized_scope=scope_owner)

        # Authorized readout sees journal_enabled=True, outbox_seq>=1, kv_hint_inspect, hits/misses, capabilities.
        doc_ok = sonder_doctor.reprompt_prediction_doctor_summary(
            reprompt_service=svc_journaled,
            authorized_scope=scope_owner,
            next_prompt_service=np_svc,
            gateway=gw,
            kv_hint_inspect=insp,
            w2_tier_plan=plan,
        )
        assert doc_ok["authorized_scope_ok"] is True
        assert doc_ok["reprompt"]["journal_enabled"] is True  # type: ignore[index]
        assert doc_ok["reprompt"]["outbox_sequence"] >= 1  # type: ignore[index]
        assert doc_ok["reprompt"]["active_watches"] == 1  # type: ignore[index]
        assert doc_ok["next_prompt"]["hit_count"] == 1  # type: ignore[index]
        assert doc_ok["next_prompt"]["miss_count"] == 1  # type: ignore[index]
        assert doc_ok["next_prompt"]["stale_revoke_count"] == 1  # type: ignore[index]
        assert doc_ok["kv_hint_inspect"] == {
            "found": True,
            "dft_state_blob_bytes": 12345,
            "mtp_pending_h_len": 32,
            "pinned_entries": 5,
        }
        assert doc_ok["w2"]["execution_tier"] == "CPU_CCD1_AVX2"  # type: ignore[index]
        assert doc_ok["w2"]["meets_2048_floor"] is True  # type: ignore[index]
        assert doc_ok["gateway_capabilities"] == {
            "rerank": True,
            "fim": True,
            "structured_output": True,
            "logprobs": True,
            "embeddings": True,
            "cached": True,
            "stale": False,
        }
        text_ok = doctor_formatting.format_reprompt_prediction_doctor_summary(doc_ok)
        assert "journal_enabled=True" in text_ok
        assert "dft_state_blob_bytes=12345" in text_ok
        assert "structured_output=True" in text_ok
        assert "logprobs=True" in text_ok
        assert "embeddings=True" in text_ok
        assert str(tmp_path) not in text_ok

        # Unjournaled service reports journal_enabled=False.
        doc_eph = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=svc_ephemeral,
            authorized_scope=scope_owner,
            gateway=gw,
        )
        assert doc_eph["reprompt"]["journal_enabled"] is False  # type: ignore[index]

        # Foreign scope strictly masks kv_hint_inspect, journal_enabled, outbox_sequence, and counters.
        doc_denied = doctor_checks.reprompt_prediction_doctor_summary(
            reprompt_service=svc_journaled,
            authorized_scope=scope_foreign,
            next_prompt_service=np_svc,
            gateway=gw,
            kv_hint_inspect=insp,
            w2_tier_plan=plan,
        )
        assert doc_denied["authorized_scope_ok"] is False
        assert "kv_hint_inspect" not in doc_denied
        assert doc_denied["reprompt"]["journal_enabled"] is None  # type: ignore[index]
        assert doc_denied["reprompt"]["outbox_sequence"] is None  # type: ignore[index]
        assert doc_denied["reprompt"]["active_watches"] == 0  # type: ignore[index]
        assert doc_denied["next_prompt"]["hit_count"] == 0  # type: ignore[index]
        text_denied = doctor_formatting.format_reprompt_prediction_doctor_summary(doc_denied)
        assert "unauthorized_scope" in text_denied
        assert "dft_state_blob_bytes" not in text_denied
        assert "12345" not in text_denied

        # Scrubbing proof on format_reprompt_prediction_doctor_summary.
        scrubbed_in = {
            **doc_ok,
            "w2": {**doc_ok["w2"], "reason": "C:\\Users\\secret\\token=sk-1234567890abcdef"},  # type: ignore[dict-item]
        }
        scrubbed_out = doctor_formatting.format_reprompt_prediction_doctor_summary(scrubbed_in)
        assert "C:\\Users\\secret" not in scrubbed_out
        assert "sk-1234567890abcdef" not in scrubbed_out
        # R2 regression: JSON mode recursively scrubs paths, URLs, and secrets too.
        scrubbed_json_in = {
            **doc_ok,
            "w2": {
                **doc_ok["w2"],  # type: ignore[dict-item]
                "reason": "C:\\Users\\secret\\file.bin https://user:pass@host/path sk-1234567890abcdef",
            },
        }
        scrubbed_json = doctor_formatting.format_reprompt_prediction_doctor_summary(
            scrubbed_json_in, as_json=True
        )
        assert "C:\\Users\\secret" not in scrubbed_json
        assert "https://user:pass@host" not in scrubbed_json
        assert "sk-1234567890abcdef" not in scrubbed_json
        parsed_scrubbed = json.loads(scrubbed_json)
        assert "[redacted-path]" in parsed_scrubbed["w2"]["reason"]
        assert "[redacted-url]" in parsed_scrubbed["w2"]["reason"]

        # REPL /reprompt parser supports "", "json", "--json", "status", "clear-dag".
        assert rp_facade.parse_reprompt_command("").action == "status"
        assert rp_facade.parse_reprompt_command("json").action == "json"
        assert rp_facade.parse_reprompt_command("--json").action == "json"
        assert rp_facade.parse_reprompt_command("status").action == "status"
        assert rp_facade.parse_reprompt_command("clear-dag").action == "clear_dag"

        # CLI `sonder doctor --prediction` (text & --json).
        fake_cfg = SimpleNamespace(
            as_redacted_dict=lambda: {},
            ollama_base_url="http://127.0.0.1:11434",
            state_dir=str(tmp_path),
        )
        monkeypatch.setattr(runtime_main, "_load_config", lambda _args: fake_cfg)
        monkeypatch.setattr(runtime_main, "_export_runtime_environment", lambda _cfg: None)
        import sonder_doctor as _top_sonder_doctor

        monkeypatch.setattr(
            _top_sonder_doctor,
            "run_doctor",
            lambda *_a, **_kw: {"overall": "ok", "checks": [{"name": "base", "status": "ok", "detail": "ok"}]},
        )
        monkeypatch.setattr(
            _top_sonder_doctor,
            "reprompt_prediction_doctor_summary",
            lambda *_a, **_kw: doc_ok,
        )
        monkeypatch.setattr(
            _top_sonder_doctor,
            "build_grant_coverage_summary",
            lambda *_a, **_kw: {"covered": False, "has_grant_registry": False},
        )
        args_json = SimpleNamespace(
            json=True,
            skip_ollama=True,
            skip_inference=True,
            storage_probe=False,
            fix_hints=False,
            acceleration=False,
            prediction=True,
            alert=False,
            recovery=False,
            apply_repair=None,
            refresh_inventory=False,
        )
        rc = runtime_main.cmd_doctor(args_json)
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["prediction_reprompt"]["schema"] == PREDICTION_REPROMPT_STATUS_SCHEMA
        assert set(payload["prediction_reprompt"].keys()) <= {
            "schema",
            "headline",
            "authorized_scope_ok",
            "prediction",
            "kv_prefix_hook",
            "reprompt_hooks",
            "w2_bundle",
            "kv_hint_inspect",
            "w2_tier_plan",
        }
        assert payload["reprompt_prediction_diagnostics"]["schema"] == doctor_checks.REPROMPT_PREDICTION_DOCTOR_SCHEMA

        args_text = SimpleNamespace(**{**vars(args_json), "json": False})
        rc_t = runtime_main.cmd_doctor(args_text)
        assert rc_t == 0
        out_text = capsys.readouterr().out
        assert "RePrompt/Prediction diagnostics (scope=ok)" in out_text
        assert "journal_enabled=True" in out_text
        assert "structured_output=True" in out_text
    finally:
        svc_journaled.close()
        svc_ephemeral.close()


def test_wave15_ast_orphans_cold_vs_warm_and_zero_mmap() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)

    probe_hits: list[str] = []

    def _forbid_get(url: str, *_args: object, **_kw: object) -> tuple[int, dict[str, object]]:
        probe_hits.append(url)
        raise AssertionError(f"unexpected health probe: {url}")

    worker_spec = PrivateWorkerSpec(
        url="http://127.0.0.1:18091",
        ca_bundle="",
        token_env="SONDER_W1_TOK_15S",
    )
    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(
            base_url="http://127.0.0.1:18090",
            model="default",
            workers=(worker_spec,),
        ),
        env={"SONDER_W1_TOK_15S": "t" * 40},
        get_transport=_forbid_get,
    )
    # Cold cache: zero network probes and all 5 flags None.
    assert gw.capability_support_summary(allow_probe=False) == {
        "rerank": None,
        "fim": None,
        "structured_output": None,
        "logprobs": None,
        "embeddings": None,
        "cached": False,
        "stale": False,
    }
    assert probe_hits == []

    # Warm primary with partial caps + warm worker with remaining caps (zero probes).
    gw._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18090",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["structured_output"]},
    )
    worker_gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url=worker_spec.url, model="default"),
        get_transport=_forbid_get,
    )
    worker_gw._health_cache = HealthSnapshot(
        state="ready",
        base_url=worker_spec.url,
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["logprobs", "embeddings"]},
    )
    gw._workers[worker_spec.url] = ((), worker_gw)
    assert gw.capability_support_summary(allow_probe=False) == {
        "rerank": False,
        "fim": False,
        "structured_output": True,
        "logprobs": True,
        "embeddings": True,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # allow_probe=True invokes all 5 supports_* methods directly when primary is ready.
    gw_probe = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18090", model="default"),
        get_transport=_forbid_get,
    )
    gw_probe._health_cache = HealthSnapshot(
        state="ready",
        base_url="http://127.0.0.1:18090",
        detail="ok",
        checked_at=datetime.now(timezone.utc),
        checked_monotonic=time.monotonic(),
        document={"status": "ready", "capabilities": ["structured_output", "logprobs", "embeddings"]},
    )
    assert gw_probe.capability_support_summary(allow_probe=True) == {
        "rerank": False,
        "fim": False,
        "structured_output": True,
        "logprobs": True,
        "embeddings": True,
        "cached": True,
        "stale": False,
    }
    assert probe_hits == []

    # Direct AST call/attribute proof (NO getattr).
    root = Path(__file__).resolve().parent.parent
    gw_tree = ast.parse(
        (root / "sonder_runtime" / "adapters" / "inference" / "sonder_inference_gateway.py").read_text(encoding="utf-8")
    )
    for method_name in ("supports_structured_output", "supports_logprobs", "supports_embeddings"):
        hits = sum(
            1
            for node in ast.walk(gw_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method_name
        )
        assert hits >= 1, f"expected direct AST call to .{method_name}() in sonder_inference_gateway.py"

    dc_tree = ast.parse(
        (root / "sonder_runtime" / "bootstrap" / "doctor_checks.py").read_text(encoding="utf-8")
    )
    journal_hits = sum(
        1
        for node in ast.walk(dc_tree)
        if isinstance(node, ast.Attribute) and node.attr == "journal_enabled"
    )
    assert journal_hits >= 1, "expected direct AST attribute access to .journal_enabled in doctor_checks.py"

    # Zero mmap events.
    assert mmap_events == [], f"unexpected mmap audit events: {mmap_events}"

    # runtime/server.py line-count ceiling.
    server_lines = len((root / "runtime" / "server.py").read_bytes().splitlines())
    assert server_lines <= 23_739, f"runtime/server.py exceeded ceiling: {server_lines} > 23739"


def test_cross_repo_node_ts_parity_for_closed_schemas() -> None:
    insp = _make_kv_inspect()
    plan = _make_w2_plan()
    doc_ok = doctor_checks.reprompt_prediction_doctor_summary(
        authorized_scope=None,
        kv_hint_inspect=insp,
        w2_tier_plan=plan,
    )
    pr_payload = doc_ok["prediction_reprompt_status"]
    pr_masked = build_prediction_reprompt_status(
        authorized_scope_ok=False,
        kv_hint_inspect=insp,
        w2_tier_plan=plan,
    )
    acc_payload = build_acceleration_status(
        sonder_inference={"available": True, "kv_hint_inspect": insp, "w2_tier_plan": plan},
    )
    acc_masked = acceleration_status.collect_acceleration_status(
        kv_hint_inspect=insp,
        w2_tier_plan=plan,
    )

    obs_schema = (
        Path(__file__).resolve().parent.parent.parent
        / "obs-ag-wave7"
        / "src"
        / "ingest"
        / "live"
        / "diagnosticsSchemas.ts"
    )
    node_exe = shutil.which("node")
    if node_exe is None:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            pkg_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
            if pkg_root.is_dir():
                matches = sorted(pkg_root.glob("OpenJS.NodeJS*/node-*/node.exe"))
                if matches:
                    node_exe = str(matches[-1])
    if node_exe is None:
        pf = os.environ.get("ProgramFiles", "")
        if pf:
            cand = Path(pf) / "nodejs" / "node.exe"
            if cand.is_file():
                node_exe = str(cand)
    if not obs_schema.is_file() or node_exe is None:
        pytest.skip(
            f"cross-repo Node TS parity unavailable (schema={obs_schema.is_file()}, node={bool(node_exe)})"
        )
    ts_url = obs_schema.as_uri()
    js = (
        "import { parsePredictionRepromptStatus, parseAccelerationStatus } "
        f"from {json.dumps(ts_url)};\n"
        f"const p1 = parsePredictionRepromptStatus({json.dumps(pr_payload)});\n"
        f"const p2 = parsePredictionRepromptStatus({json.dumps(pr_masked)});\n"
        f"const a1 = parseAccelerationStatus({json.dumps(acc_payload)});\n"
        f"const a2 = parseAccelerationStatus({json.dumps(acc_masked)});\n"
        "if (!p1 || !p2 || !a1 || !a2) { console.error({ p1: !!p1, p2: !!p2, a1: !!a1, a2: !!a2 }); process.exit(1); }\n"
        "if (!p1.kvHintInspect || p2.kvHintInspect !== null) { console.error('pr mask mismatch'); process.exit(1); }\n"
        "if (!a1.sonderInference.kvHintInspect) { console.error('acc inspect mismatch'); process.exit(1); }\n"
        "console.log('TS_PARITY_15S_OK');\n"
    )
    proc = subprocess.run(
        [node_exe, "--experimental-strip-types", "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"TS parity failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "TS_PARITY_15S_OK" in proc.stdout
