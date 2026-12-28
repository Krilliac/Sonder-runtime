"""Wave-15C tests closing Wave-17 lane01 Daybreak findings and lane08 operator UX views."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sonder_runtime import __main__ as cli_main
from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    STATUS_KEYS,
    SonderInferenceConfig,
    SonderInferenceGateway,
    reset_process_gateway_coalescing_for_tests,
)
from sonder_runtime.adapters.persistence.migration_rehearsal import (
    RehearsalError,
    rehearse_bridge_migration,
)
from sonder_runtime.adapters.persistence.operations_store import OperationsStore
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.operations.startup_reconciliation import (
    RecordKind,
    StartupObservation,
    reconcile_observation,
)
from sonder_runtime.application.ports.model_gateway import ModelRequest, ModelResponse
from sonder_runtime.bootstrap import operator_ux
from sonder_runtime.domain import ctw_next_prompt as ctw_mod
from sonder_runtime.domain.next_prompt import has_credential_assignment
from sonder_runtime.domain.security.redaction import REDACTED, redact_text
from sonder_runtime.platform import logging as platform_logging

_RANK2_KEYS = (
    "private_key",
    "auth_key",
    "signing_key",
    "encryption_key",
    "master_key",
    "access_key",
    "session_key",
)


# ---------------------------------------------------------------------------
# Deliverable A — Wave-17 lane01 Daybreak findings (Ranks 2, 3, 5, 6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", _RANK2_KEYS)
def test_rank2_ascii_keys_redacted_and_synced_and_idempotent(key: str) -> None:
    log_redactor = platform_logging.Redactor(env={})
    variants = (
        f"{key}=SYNTHETIC_12345",
        f'{key}="SYNTHETIC_12345"',
        f"{key.replace('_', ' ')} = SYNTHETIC_12345",
        f"{key.replace('_', '\u200b_')}\uff1dSYNTHETIC_12345",
        f"{key}=SYNTHETIC_12345&next=ok",
    )
    for text in variants:
        dom = redact_text(text)
        plat = log_redactor.redact(text)
        assert "SYNTHETIC_12345" not in dom
        assert "SYNTHETIC_12345" not in plat
        assert REDACTED in dom
        assert REDACTED in plat
        # Domain and platform redactors stay synced and idempotent.
        assert dom == plat
        assert redact_text(dom) == dom
        assert log_redactor.redact(plat) == plat
        assert has_credential_assignment(text) is True

    # Already-redacted quoted values retain quotes for valid JSON idempotence.
    quoted = f'{{"{key}": "{REDACTED}"}}'
    assert redact_text(quoted) == quoted
    assert log_redactor.redact(quoted) == quoted

    # Unquoted URL query params and parenthesized expressions preserve '&' and ')'.
    url = f"https://example.com/?{key}=SYNTHETIC_12345&next=ok"
    paren = f"({key}=SYNTHETIC_12345) trailing"
    for sample, suffix in ((url, "&next=ok"), (paren, ") trailing")):
        dom_s = redact_text(sample)
        plat_s = log_redactor.redact(sample)
        assert "SYNTHETIC_12345" not in dom_s
        assert dom_s.endswith(suffix)
        assert dom_s == plat_s


def test_rank2_redaction_benign_prose_and_linear_time() -> None:
    log_redactor = platform_logging.Redactor(env={})
    benign = "Check the key: value mapping for this config."
    assert redact_text(benign) == benign
    assert log_redactor.redact(benign) == benign

    payload = ("note=ordinary_value; " * 2048) + "private_key=SYNTHETIC_64KB_END"
    assert len(payload) < 65536
    t0 = time.perf_counter()
    dom = redact_text(payload)
    plat = log_redactor.redact(payload)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert "SYNTHETIC_64KB_END" not in dom
    assert dom == plat
    # Guard against accidental polynomial backtracking (generous budget for CI load).
    assert elapsed_ms < 250.0


def test_ranks3_and_6_ctw_scope_isolation_after_roundtrip_and_bounded_metadata() -> None:
    predictor = ctw_mod.WorkflowPredictor(depth=1, max_nodes=4)
    for i in range(1, 5):
        assert predictor.record(
            [],
            f"Review synthetic project {i}",
            scope_id=f"{i:016x}",
            now_ts=float(i),
        )
    assert predictor.record([], "Run shared unscoped checks", scope_id="", now_ts=5.0)
    assert len(predictor._scope_templates) <= predictor.max_nodes

    ctx = SimpleNamespace(
        last_prompt="",
        last_tool="",
        last_outcome="ok",
        scope_id="ffffffffffffffff",
        normalized_outcome=lambda: "ok",
        resolved_scope_id=lambda: "ffffffffffffffff",
    )
    before = [c.prompt for c in predictor.score_candidates(ctx, scope_id=ctx.scope_id)]
    assert not any("synthetic project" in p for p in before)

    restored = ctw_mod.WorkflowPredictor.from_dict(predictor.to_dict(), max_nodes=4)
    after = [c.prompt for c in restored.score_candidates(ctx, scope_id=ctx.scope_id)]
    assert not any("synthetic project" in p for p in after)
    assert "Run shared unscoped checks" in after

    # Rank 6: 32 distinct scopes never grow _scope_templates beyond max_nodes.
    growth = ctw_mod.WorkflowPredictor(depth=1, max_nodes=4)
    for i in range(1, 33):
        assert growth.record(
            [],
            "Review shared synthetic task",
            scope_id=f"{i:016x}",
            now_ts=float(i),
        )
    assert len(growth._scope_templates) <= growth.max_nodes

    # Legacy 21-key payloads fail closed (unknown provenance never leaks cross-scope).
    legacy = predictor.to_dict()
    legacy.pop("unscoped")
    legacy.pop("scoped_only")
    legacy.pop("check")
    import hashlib

    legacy["check"] = hashlib.sha256(
        ctw_mod._canonical_json(legacy).encode("utf-8")
    ).hexdigest()
    legacy_restored = ctw_mod.WorkflowPredictor.from_dict(legacy, max_nodes=4)
    legacy_after = [c.prompt for c in legacy_restored.score_candidates(ctx, scope_id=ctx.scope_id)]
    assert not any("synthetic project" in p for p in legacy_after)


@pytest.mark.parametrize("bad_descriptor", [None, [], 42, "invalid"])
def test_rank5_validate_cplm_header_rejects_non_mapping_tensor_descriptor(
    bad_descriptor: object,
) -> None:
    header = {
        "__metadata__": {
            "orrery_cplm_dim": "256",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "0",
        },
        "cplm_head.synthetic": bad_descriptor,
    }
    errors, _ = cplm_sidecar.validate_cplm_header(header, header_len=64, file_size=76)
    assert errors
    assert any("cplm_head.synthetic" in err and "mapping" in err for err in errors)


# ---------------------------------------------------------------------------
# Deliverable B — Wave-17 lane08 Operator UX Views (Views 1-4)
# ---------------------------------------------------------------------------


def _fake_config(home: Path) -> SimpleNamespace:
    return SimpleNamespace(
        profile="default",
        sources=(),
        state=SimpleNamespace(home=str(home)),
        secrets=SimpleNamespace(api_key="synthetic-secret-value-99"),
        backup=SimpleNamespace(enabled=False, target=""),
    )


def _init_jobs_db(home: Path) -> Path:
    db = home / "jobs.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            """
            CREATE TABLE durable_job (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                revision INTEGER NOT NULL,
                worker_id TEXT,
                lease_until TEXT,
                process_id INTEGER,
                process_group_id INTEGER,
                metadata_json TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO durable_job VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("job-1", "queued", 1, None, None, None, None, "{}", "2026-12-01T00:00:01Z"),
        )
        conn.execute(
            "INSERT INTO durable_job VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("job-2", "running", 1, None, None, 4242, None, "{}", "2026-12-01T00:00:02Z"),
        )
        conn.execute(
            "INSERT INTO durable_job VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("job:colon", "running", 1, None, None, None, None, "{}", "2026-12-01T00:00:03Z"),
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _init_ops_db(home: Path, *, tie_timestamps: bool = False) -> Path:
    db = home / "operations.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            """
            CREATE TABLE backup_run (
                backup_id TEXT PRIMARY KEY,
                started_at_utc TEXT NOT NULL,
                completed_at_utc TEXT,
                status TEXT NOT NULL,
                application_version TEXT NOT NULL,
                manifest_path TEXT,
                total_bytes INTEGER,
                error_code TEXT
            )
            """
        )
        rows = (
            ("bkp_a", "2026-12-01T00:00:01Z", "2026-12-01T00:00:10Z", "verified", "1.0", "/secret/path", 100, None),
            (
                "bkp_b",
                "2026-12-01T00:00:01Z" if tie_timestamps else "2026-12-01T00:00:02Z",
                "2026-12-01T00:00:11Z",
                "failed",
                "1.0",
                "/secret/path2",
                200,
                "private_key=SYNTHETIC_99999",
            ),
        )
        conn.executemany("INSERT INTO backup_run VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()
    return db


def _init_legacy_home(source: Path) -> None:
    source.mkdir(parents=True, exist_ok=True)
    for name in ("memory.db", "autopilot.db", "fleet.db", "operations.db", "updates.db"):
        conn = sqlite3.connect(str(source / name))
        try:
            conn.execute("CREATE TABLE seed (value TEXT NOT NULL)")
            conn.execute("INSERT INTO seed VALUES (?)", (name,))
            conn.commit()
        finally:
            conn.close()


def test_view1_doctor_recovery_and_apply_repair_semantics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    home = tmp_path / "state"
    home.mkdir()
    jobs_db = _init_jobs_db(home)
    cfg = _fake_config(home)
    files_before = {p.name for p in home.iterdir()}
    db_hash_before = hashlib.sha256(jobs_db.read_bytes()).hexdigest()

    with patch.object(cli_main, "_load_config", return_value=cfg):
        rc = cli_main.main(["doctor", "--recovery", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == 1
    assert out["view"] == "durable_repair"
    assert out["state"] == "preview"
    assert {row["record_id"] for row in out["rows"]} == {"job-1", "job-2", "job:colon"}
    assert {p.name for p in home.iterdir()} == files_before
    assert hashlib.sha256(jobs_db.read_bytes()).hexdigest() == db_hash_before

    # Human table format works cleanly.
    with patch.object(cli_main, "_load_config", return_value=cfg):
        assert cli_main.main(["doctor", "--recovery"]) == 0
    table_out = capsys.readouterr().out
    assert "Durable Repair [preview]" in table_out
    assert "job:colon" in table_out

    # Apply, idempotent replay, conflict, and pending recovery_required via executor helper.
    journal = home / "repair_journal.json"
    mark_dec = reconcile_observation(
        StartupObservation(RecordKind.JOB, "job-mark", "running", owner_alive=False, revision=1)
    )
    stale_dec = reconcile_observation(
        StartupObservation(RecordKind.JOB, "job-mark", "running", owner_alive=False, revision=2)
    )
    pending = reconcile_observation(
        StartupObservation(RecordKind.JOB, "job-pend", "running", owner_alive=False, revision=1)
    )
    calls: list[str] = []

    first = operator_ux.execute_owner_bound_repair(
        "job-mark:rev1",
        mark_dec,
        journal_path=journal,
        allowed_root=home,
        effect=lambda d: (calls.append(d.observation.record_id), "ok")[1],
    )
    second = operator_ux.execute_owner_bound_repair(
        "job-mark:rev1",
        mark_dec,
        journal_path=journal,
        allowed_root=home,
        effect=lambda d: (calls.append("dup"), "dup")[1],
    )
    assert first.status == "applied" and first.replayed is False
    assert second.status == "applied" and second.replayed is True
    assert calls == ["job-mark"]

    # Changed revision raises repair_conflict.
    with pytest.raises(operator_ux.OperatorError) as conflict_exc:
        operator_ux.execute_owner_bound_repair(
            "job-mark:rev1",
            stale_dec,
            journal_path=journal,
            allowed_root=home,
            effect=lambda _: "bad",
        )
    assert conflict_exc.value.code == "repair_conflict"

    def _boom(_: object) -> object:
        raise OSError("interrupted")

    with pytest.raises(OSError):
        operator_ux.execute_owner_bound_repair(
            "job-pend:rev1", pending, journal_path=journal, allowed_root=home, effect=_boom
        )
    with pytest.raises(operator_ux.OperatorError) as recovery_exc:
        operator_ux.execute_owner_bound_repair(
            "job-pend:rev1", pending, journal_path=journal, allowed_root=home, effect=lambda _: "ok"
        )
    assert recovery_exc.value.code == "recovery_required"

    # CLI --apply-repair:
    # - job:colon:rev1 performs real MARK_INTERRUPTED CAS (status='interrupted', revision=2)
    # - job-1:rev1 (RESUME queued job) fails closed with repair_conflict (exit 1)
    # - job-2:rev1 (CLEANUP_PROCESS_TREE) fails closed with repair_conflict (exit 1)
    # - malformed repair id fails with exit 2
    with patch.object(cli_main, "_load_config", return_value=cfg):
        rc_ok = cli_main.main(["doctor", "--apply-repair", "job:colon:rev1", "--json"])
        rc_stale = cli_main.main(["doctor", "--apply-repair", "job:colon:rev1", "--json"])
        rc_resume = cli_main.main(["doctor", "--apply-repair", "job-1:rev1", "--json"])
        rc_cleanup = cli_main.main(["doctor", "--apply-repair", "job-2:rev1", "--json"])
        rc_bad = cli_main.main(["doctor", "--apply-repair", "missing-rev-suffix", "--json"])
    assert rc_ok == 0
    assert rc_stale == 1
    assert rc_resume == 1
    assert rc_cleanup == 1
    assert rc_bad == 2
    conn = sqlite3.connect(str(jobs_db))
    try:
        row = conn.execute("SELECT status, revision FROM durable_job WHERE job_id = 'job:colon'").fetchone()
    finally:
        conn.close()
    assert row == ("interrupted", 2)


def test_view2_migrate_rehearse_non_mutating_and_guards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    source = tmp_path / "legacy"
    _init_legacy_home(source)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.iterdir())}

    rc = cli_main.main(["migrate", "--rehearse", "--home", str(source), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["view"] == "migration_rehearsal"
    assert payload["state"] == "verified"
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.iterdir())}
    assert after == before

    # Mutual exclusion with --adopt-epoch2 and --store returns exit 2.
    assert cli_main.main(["migrate", "--rehearse", "--store", "memory", "--json"]) == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        cli_main.main(["migrate", "--rehearse", "--adopt-epoch2"])
    assert exc_info.value.code == 2

    # SQLite WAL sidecar rejected cleanly without leaking source path.
    wal = source / "memory.db-wal"
    wal.write_bytes(b"active")
    assert cli_main.main(["migrate", "--rehearse", "--home", str(source), "--json"]) == 1
    wal_err = capsys.readouterr().out
    assert str(source) not in wal_err
    assert json.loads(wal_err)["rows"][0]["code"] == "rehearsal_unavailable"
    wal.unlink()

    # Symlink/reparse rejection (simulated via os.lstat mode when OS lacks symlink privilege).
    import os
    import stat

    real_lstat = os.lstat

    def _fake_link_lstat(path: str | bytes | os.PathLike[str]):
        st = real_lstat(path)
        if str(path).endswith("memory.db"):
            return os.stat_result((stat.S_IFLNK | 0o777, *st[1:]))
        return st

    with patch("os.lstat", side_effect=_fake_link_lstat):
        assert cli_main.main(["migrate", "--rehearse", "--home", str(source), "--json"]) == 1
    sym_err = capsys.readouterr().out
    assert str(source) not in sym_err
    assert json.loads(sym_err)["rows"][0]["code"] == "rehearsal_unavailable"

    # Scratch inside source rejected cleanly.
    with pytest.raises(RehearsalError):
        rehearse_bridge_migration(source, scratch_root=source / "scratch")


def test_view3_backup_history_tie_break_empty_and_target_rejection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    with patch.object(cli_main, "_load_config", return_value=_fake_config(empty_home)):
        assert cli_main.main(["backup", "list", "--history", "--json"]) == 0
    empty_out = json.loads(capsys.readouterr().out)
    assert empty_out["state"] == "empty"
    assert empty_out["rows"] == []
    assert not (empty_home / "operations.db").exists()

    home = tmp_path / "ops_home"
    home.mkdir()
    _init_ops_db(home, tie_timestamps=True)
    with patch.object(cli_main, "_load_config", return_value=_fake_config(home)):
        assert cli_main.main(["backup", "list", "--history", "--limit", "2", "--json"]) == 0
    hist_out = json.loads(capsys.readouterr().out)
    assert hist_out["state"] == "ready"
    assert [row["backup_id"] for row in hist_out["rows"]] == ["bkp_b", "bkp_a"]
    assert "SYNTHETIC_99999" not in json.dumps(hist_out)
    assert "manifest_path" not in hist_out["rows"][0]

    # Direct query helper tie-break matches.
    conn = sqlite3.connect(str(home / "operations.db"))
    try:
        rows = OperationsStore.query_backup_runs(conn, limit=2)
    finally:
        conn.close()
    assert [r["backup_id"] for r in rows] == ["bkp_b", "bkp_a"]

    # WAL sidecar causes unavailable/exit 1 for history CLI and unavailable projection in status.
    wal = home / "operations.db-wal"
    wal.write_bytes(b"wal")
    with (
        patch.object(cli_main, "_load_config", return_value=_fake_config(home)),
        patch.object(cli_main, "_export_runtime_environment", lambda _cfg: None),
    ):
        assert cli_main.main(["backup", "list", "--history", "--json"]) == 1
        assert cli_main.main(["status", "--json"]) == 0
    captured = capsys.readouterr().out.strip().splitlines()
    hist_err = json.loads(captured[0])
    assert hist_err["rows"][0]["code"] == "history_unavailable"
    status_payload = json.loads("\n".join(captured[1:]))
    assert status_payload["backup_history"]["state"] == "unavailable"
    wal.unlink()

    # --target rejected with --history (exit 2).
    assert cli_main.main(["backup", "list", "--history", "--target", str(tmp_path), "--json"]) == 2
    assert cli_main.main(["backup", "list", "--history", "--limit", "51", "--json"]) == 2


def test_view4_gateway_diagnostics_cli_states(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from sonder_runtime.platform.config import ServerConfig, SonderConfig

    import socket

    monkeypatch.delenv("SONDER_RUNTIME_URL", raising=False)
    reset_process_gateway_coalescing_for_tests()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe_sock:
        _probe_sock.bind(("127.0.0.1", 0))
        _closed_port = int(_probe_sock.getsockname()[1])
    _closed_cfg = SonderConfig(server=ServerConfig(host="127.0.0.1", port=_closed_port))
    try:
        with patch.object(cli_main, "_load_config", return_value=_closed_cfg):
            assert cli_main.main(["gateway", "diagnostics", "--json"]) == 1
        unavail = json.loads(capsys.readouterr().out)
        assert unavail["state"] == "unavailable"

        # Real SonderConfig(server=ServerConfig(...)) against live loopback HTTPServer.
        response_mode = {"mode": "ok"}

        class _EcosystemHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if response_mode["mode"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/forbidden")
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "providers": {
                            "status": {
                                "sonder_inference": {
                                    "batch_coalescing": {
                                        "scheduled_indices": [0, 1],
                                        "prefix_group_count": 1,
                                        "coalesced_group_count": 1,
                                        "shared_prefix_chars": 42,
                                    }
                                }
                            }
                        }
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _EcosystemHandler)
        srv_port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            real_cfg = SonderConfig(server=ServerConfig(host="127.0.0.1", port=srv_port))
            with patch.object(cli_main, "_load_config", return_value=real_cfg):
                assert cli_main.main(["gateway", "diagnostics", "--json"]) == 0
            live_ready = json.loads(capsys.readouterr().out)
            assert live_ready["state"] == "ready"
            assert live_ready["rows"] == [
                {
                    "requests": 2,
                    "prefix_groups": 1,
                    "coalesced_groups": 1,
                    "shared_prefix_chars": 42,
                }
            ]

            # 302 redirect is NOT followed and returns unavailable.
            response_mode["mode"] = "redirect"
            with patch.object(cli_main, "_load_config", return_value=real_cfg):
                assert cli_main.main(["gateway", "diagnostics", "--json"]) == 1
            redir_out = json.loads(capsys.readouterr().out)
            assert redir_out["state"] == "unavailable"
        finally:
            server.shutdown()
            server.server_close()

        # IPv6 wildcard mapping and SSRF URL rejection.
        assert cli_main._resolve_loopback_target(
            SonderConfig(server=ServerConfig(host="::", port=18435))
        ) == ("http", "::1", 18435)
        for bad_url in (
            "file://localhost/etc/passwd",
            "http://127.0.0.1:8080/admin?x=1",
            "http://user:pw@127.0.0.1:8080",
            "http://[::1/",
        ):
            monkeypatch.setenv("SONDER_RUNTIME_URL", bad_url)
            assert cli_main._resolve_loopback_target(None) is None
        monkeypatch.delenv("SONDER_RUNTIME_URL", raising=False)

        # In-process gateway without completed batches -> not_observed (rc=0).
        gw = SonderInferenceGateway(SonderInferenceConfig(model="fixture-model"), env={})
        with patch.object(cli_main, "_load_config", return_value=_closed_cfg):
            assert cli_main.main(["gateway", "diagnostics", "--json"]) == 0
        not_obs = json.loads(capsys.readouterr().out)
        assert not_obs["state"] == "not_observed"

        ctx = local_owner_context(correlation_id="wave15c-cli-gw")
        gw.generate = lambda *args, **kwargs: ModelResponse(
            text="ok", model="fixture-model", tier="code"
        )
        gw.generate_batch((), ctx)
        with patch.object(cli_main, "_load_config", return_value=_closed_cfg):
            assert cli_main.main(["gateway", "diagnostics", "--json"]) == 0
        ready = json.loads(capsys.readouterr().out)
        assert ready["state"] == "ready"
        assert ready["rows"][0]["requests"] == 0
    finally:
        reset_process_gateway_coalescing_for_tests()


def test_lease_expired_fractional_z_comparison() -> None:
    assert operator_ux._lease_expired("2026-12-26T18:00:00.500Z", "2026-12-26T18:00:00Z") is False
    assert operator_ux._lease_expired("2026-12-26T17:59:59.500Z", "2026-12-26T18:00:00Z") is True


def test_view4_gateway_process_wide_coalescing_and_provider_status() -> None:
    gw = SonderInferenceGateway(SonderInferenceConfig(model="fixture-model"), env={})
    assert "batch_coalescing" in STATUS_KEYS
    assert gw.last_process_batch_coalescing() is None
    assert operator_ux.gateway_coalescing_view(None).state == "not_observed"

    ctx = local_owner_context(correlation_id="wave15c-gw")
    gw.generate = lambda *args, **kwargs: ModelResponse(
        text="ok", model="fixture-model", tier="code"
    )
    gw.generate_batch((), ctx)
    empty_snap = gw.last_process_batch_coalescing()
    assert empty_snap is not None
    assert operator_ux.gateway_coalescing_view(empty_snap).rows == ((0, 0, 0, 0),)

    prefix = "shared prefix line\n" * 30
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            reqs = tuple(ModelRequest(prompt=prefix + str(i), tier="code") for i in range(2))
            gw.generate_batch(reqs, ctx, max_workers=1)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=15)
    assert not errors
    # Process-wide accessor observes worker thread's newer completed batch.
    latest = gw.last_process_batch_coalescing()
    assert latest is not None
    view = operator_ux.gateway_coalescing_view(latest)
    assert view.state == "ready"
    assert view.rows[0][:3] == (2, 1, 1)

    # provider_status retains batch_coalescing even if live health probe fails.
    with patch.object(gw, "health", side_effect=RuntimeError("probe failed")):
        status_entry = gw.provider_status()["sonder_inference"]
    assert status_entry["state"] == "unavailable"
    assert status_entry["batch_coalescing"] == latest


def test_operator_scrubber_redacts_json_and_human_tables() -> None:
    scrub = operator_ux.OperatorScrubber(
        secrets=("secret-token-xyz",),
        paths=("/private/path",),
    )
    sample = "private_key=SYNTHETIC_999\u2028\x1b\u202e secret-token-xyz"
    view = operator_ux.OperatorView("durable_repair", ("reason",), ((sample,),), "preview")
    human = operator_ux.format_operator_view(view, scrub, as_json=False)
    machine = operator_ux.format_operator_view(view, scrub, as_json=True)
    for rendered in (human, machine):
        assert "SYNTHETIC_999" not in rendered
        assert "secret-token-xyz" not in rendered
        assert "\u202e" not in rendered
        assert "\x1b" not in rendered
    assert json.loads(machine)["rows"][0]["reason"] == REDACTED

    def _broken(text: str, *, secret_values: object, path_prefixes: object) -> str:
        raise RuntimeError(text)

    failing = operator_ux.OperatorScrubber(redact_fn=_broken)  # type: ignore[arg-type]
    assert failing("sensitive") == "[REDACTION_FAILED]"
