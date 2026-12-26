"""Wave-9B usability & actionable error/recovery hint tests."""
from __future__ import annotations

import io
import json
import sqlite3
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

import sonder_doctor
from sonder_runtime import __main__ as cli
from sonder_runtime.adapters.config_validation import validated_config_check
from sonder_runtime.application.ports.tool_registry import validate_tool_arguments
from sonder_runtime.bootstrap import doctor_checks, doctor_formatting
from sonder_runtime.bootstrap.native_mcp import native_tool_registry, run_native_mcp
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.domain.doctor_result import normalize_result
from sonder_runtime.platform import config as sonder_config
from sonder_runtime.application.tools.discovery import ToolDiscovery


# ---------------------------------------------------------------------------
# 1. Actionable tool_registry schema validation errors
# ---------------------------------------------------------------------------

def test_tool_registry_errors_include_constraints_and_close_matches():
    with pytest.raises(InvalidInput, match=r'arguments\.mode is not an allowed value.*"fast".*"slow"'):
        validate_tool_arguments(
            {"type": "object", "properties": {"mode": {"enum": ["fast", "slow"]}}},
            {"mode": "turbo"},
        )

    huge_enum = [f"option_{i:02d}" for i in range(20)]
    with pytest.raises(InvalidInput) as exc_enum:
        validate_tool_arguments(
            {"type": "object", "properties": {"choice": {"enum": huge_enum}}},
            {"choice": "nope"},
        )
    msg_enum = str(exc_enum.value)
    assert msg_enum.startswith("arguments.choice is not an allowed value")
    assert "+12 more" in msg_enum

    with pytest.raises(InvalidInput, match=r"must equal the declared constant \(expected \"v1\"\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"version": {"const": "v1"}}},
            {"version": "v2"},
        )

    long_const = "c" * 200
    with pytest.raises(InvalidInput) as exc_const:
        validate_tool_arguments(
            {"type": "object", "properties": {"tag": {"const": long_const}}},
            {"tag": "other"},
        )
    assert "..." in str(exc_const.value)
    assert len(str(exc_const.value)) < 180

    with pytest.raises(InvalidInput, match=r"minProperties \(min=2\)"):
        validate_tool_arguments({"type": "object", "minProperties": 2}, {"a": 1})
    with pytest.raises(InvalidInput, match=r"maxProperties \(max=1\)"):
        validate_tool_arguments({"type": "object", "maxProperties": 1}, {"a": 1, "b": 2})
    with pytest.raises(InvalidInput, match=r"minItems \(min=2\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"xs": {"type": "array", "minItems": 2}}},
            {"xs": [1]},
        )
    with pytest.raises(InvalidInput, match=r"maxItems \(max=1\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"xs": {"type": "array", "maxItems": 1}}},
            {"xs": [1, 2]},
        )
    with pytest.raises(InvalidInput, match=r"minLength \(minLength=3\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"s": {"type": "string", "minLength": 3}}},
            {"s": "ab"},
        )
    with pytest.raises(InvalidInput, match=r"maxLength \(maxLength=2\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"s": {"type": "string", "maxLength": 2}}},
            {"s": "abc"},
        )
    with pytest.raises(InvalidInput, match=r"below minimum \(min=10\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"n": {"type": "integer", "minimum": 10}}},
            {"n": 5},
        )
    with pytest.raises(InvalidInput, match=r"above maximum \(max=10\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"n": {"type": "integer", "maximum": 10}}},
            {"n": 11},
        )
    with pytest.raises(InvalidInput, match=r"exclusiveMinimum \(min>0\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"n": {"type": "number", "exclusiveMinimum": 0}}},
            {"n": 0},
        )
    with pytest.raises(InvalidInput, match=r"exclusiveMaximum \(max<5\)"):
        validate_tool_arguments(
            {"type": "object", "properties": {"n": {"type": "number", "exclusiveMaximum": 5}}},
            {"n": 5},
        )
    with pytest.raises(
        InvalidInput,
        match=r"arguments contains unknown field\(s\): tiemout \(did you mean: timeout\?\)",
    ):
        validate_tool_arguments(
            {
                "type": "object",
                "properties": {"timeout": {"type": "integer"}, "path": {"type": "string"}},
                "additionalProperties": False,
            },
            {"tiemout": 5},
        )

    # Sensitive field names must not leak literal const/enum values in error hints.
    with pytest.raises(InvalidInput) as exc_sec_const:
        validate_tool_arguments(
            {"type": "object", "properties": {"api_key": {"const": "sk-super-secret-123"}}},
            {"api_key": "wrong"},
        )
    assert "sk-super-secret-123" not in str(exc_sec_const.value)
    assert "<redacted>" in str(exc_sec_const.value)

    with pytest.raises(InvalidInput) as exc_sec_enum:
        validate_tool_arguments(
            {"type": "object", "properties": {"password": {"enum": ["hunter2", "s3cr3t"]}}},
            {"password": "wrong"},
        )
    assert "hunter2" not in str(exc_sec_enum.value)
    assert "s3cr3t" not in str(exc_sec_enum.value)
    assert "<redacted>" in str(exc_sec_enum.value)

    # 5,000 non-matching unknown keys must remain fast (bounded difflib scan).
    import time

    many_unknown = {f"zz_unk_{i:04d}": i for i in range(5_000)}
    t0 = time.perf_counter()
    with pytest.raises(InvalidInput, match="arguments contains unknown field"):
        validate_tool_arguments(
            {
                "type": "object",
                "properties": {"timeout": {"type": "integer"}, "path": {"type": "string"}},
                "additionalProperties": False,
            },
            many_unknown,
        )
    assert time.perf_counter() - t0 < 1.0


# ---------------------------------------------------------------------------
# 2. Config typo & expected-type hints
# ---------------------------------------------------------------------------

def test_config_unknown_keys_and_overrides_include_actionable_hints(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[servr]\n"
        "[server]\n"
        "prot = 9000\n"
        "[memory_replication]\n"
        "enabeld = true\n"
        "[compute]\n"
        "allow_remot = true\n",
        encoding="utf-8",
    )
    with pytest.raises(sonder_config.ConfigError) as exc_toml:
        sonder_config.load_config(toml_path=cfg_file, env={})
    text = str(exc_toml.value)
    assert "unknown top-level key 'servr' (did you mean: server?)" in text
    assert "unknown key [server].prot (did you mean: port?)" in text
    assert "unknown key [memory_replication].enabeld (did you mean: enabled?)" in text
    assert "unknown key [compute].allow_remot (did you mean: allow_remote?)" in text

    jobs_file = tmp_path / "jobs.toml"
    jobs_file.write_text(
        '[[compute.jobs]]\n'
        'id = "build"\n'
        'worklod = "cpu"\n',
        encoding="utf-8",
    )
    with pytest.raises(sonder_config.ConfigError) as exc_jobs:
        sonder_config.load_config(toml_path=jobs_file, env={})
    assert "unknown key [compute].jobs[0].worklod (did you mean: workload?)" in str(
        exc_jobs.value
    )

    with pytest.raises(sonder_config.ConfigError) as exc_ovr:
        sonder_config.load_config(
            env={},
            overrides={
                "servr.port": "8000",
                "server.prot": "8000",
                "server.port": "abc",
                "server.require_account": "maybe",
                "inference.health_timeout_seconds": "nan",
            },
        )
    otext = str(exc_ovr.value)
    assert "invalid override section 'servr' (did you mean: server?)" in otext
    assert "invalid override key 'server.prot' (did you mean: server.port?)" in otext
    assert "override 'server.port' has invalid value 'abc' (expected int)" in otext
    assert "expected bool (true/false/1/0/yes/no/on/off)" in otext
    assert "expected finite float" in otext


# ---------------------------------------------------------------------------
# 3. Low-MIC state-secrets hint (protected path hints tested in test_selfmod_low_integrity.py)
# ---------------------------------------------------------------------------

def test_selfmod_state_secret_refusal_includes_hint(monkeypatch):
    from scripts import selfmod_low_integrity as sli
    from sonder_runtime.platform import private_files

    monkeypatch.setattr(
        private_files,
        "protect_state_from_low_integrity",
        lambda _home: [r"C:\private\state\secrets.env"],
    )
    with pytest.raises(RuntimeError) as exc:
        sli._require_state_secrets_not_low_readable()
    msg = str(exc.value)
    assert "remain readable at low integrity" in msg
    assert "secrets.env" in msg
    assert r"C:\private\state" not in msg
    assert "hint:" in msg and "NR|NW" in msg


# ---------------------------------------------------------------------------
# 4. Native MCP discovery recovery hints (without leaking hidden tools!)
# ---------------------------------------------------------------------------

def test_native_mcp_discovery_hints_recover_without_leaking_hidden_tools(tmp_path):
    from sonder_runtime.adapters.persistence.tool_audit import DurableToolAuditRepository
    from sonder_runtime.application.ports.tool_executor import ToolResult

    digest = ToolDiscovery(native_tool_registry()).digest
    messages = [
        ("initialize", {"protocolVersion": "2.0", "capabilities": {}}),
        ("tools/list", {}),
        ("tools/call", {"name": "process_list", "arguments": {}}),
        ("tools/call", {"name": "proces_list", "arguments": {}}),
    ]
    stream = io.StringIO(
        "".join(
            json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) + "\n"
            for i, (m, p) in enumerate(messages)
        )
    )
    output = io.StringIO()
    app = SimpleNamespace(
        config=None,
        tool_executor=SimpleNamespace(execute=lambda c, ctx: ToolResult(ok=True, output="ok")),
        tool_audit=DurableToolAuditRepository(tmp_path / "audit.jsonl"),
    )
    run_native_mcp(app, input_stream=stream, output_stream=output, progressive_tools=True)
    replies = [json.loads(line) for line in output.getvalue().splitlines()]

    not_vis = replies[2]["result"]
    assert not_vis.get("error") == "tool_not_visible", replies[2]
    assert "tool_search" in not_vis["output"]
    assert "tool_schema(names=['process_list'], inventory_digest=<digest>)" in not_vis["output"]
    assert digest not in not_vis["output"], "must not hand out inventory_digest without tool_search"

    # Nonexistent tool in progressive mode stays tool_not_visible (no existence oracle leak).
    unk_prog = replies[3]["result"]
    assert unk_prog["error"] == "tool_not_visible"
    assert "process_list" not in unk_prog["output"], "must not leak hidden tool name"
    assert "tool_search" in unk_prog["output"]

    # Legacy (non-progressive) mode returns unknown_tool with close match, tool_help,
    # and truncates overlong tool names without running difflib on them.
    long_bad_name = "x" * 500
    legacy_stream = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2.0", "capabilities": {}}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "proces_list", "arguments": {}}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": long_bad_name, "arguments": {}}}) + "\n"
    )
    legacy_out = io.StringIO()
    run_native_mcp(app, input_stream=legacy_stream, output_stream=legacy_out, progressive_tools=False)
    legacy_replies = [json.loads(line) for line in legacy_out.getvalue().splitlines()]
    unk_leg = legacy_replies[2]["result"]
    assert unk_leg.get("error") == "unknown_tool", legacy_replies[2]
    assert "did you mean: process_list" in unk_leg["output"]
    assert "tool_help" in unk_leg["output"]
    unk_long = legacy_replies[3]["result"]
    assert unk_long["error"] == "unknown_tool"
    assert len(unk_long["output"]) < 200


# ---------------------------------------------------------------------------
# 5. Optional "hint" on doctor findings & formatting
# ---------------------------------------------------------------------------

def test_doctor_hint_passthrough_formatting_and_emitters(tmp_path, monkeypatch):
    assert normalize_result("plain", {"status": "ok", "detail": "fine"}) == {
        "name": "plain",
        "status": "ok",
        "detail": "fine",
    }
    assert normalize_result("with_hint", {"status": "warn", "detail": "old", "hint": " fix it "}) == {
        "name": "with_hint",
        "status": "warn",
        "detail": "old",
        "hint": "fix it",
    }
    rendered = doctor_formatting.render_report({
        "overall": "warn",
        "checks": [
            {"name": "a", "status": "ok", "detail": "clean"},
            {"name": "b", "status": "warn", "detail": "watch", "hint": "run repair"},
        ],
    })
    assert rendered == (
        "sonder doctor: WARN\n"
        "  [ok  ] a  clean\n"
        "  [warn] b  watch\n"
        "    hint: run repair"
    )

    assert doctor_checks.summarize_memory_quality(
        lambda _p: SimpleNamespace(close=lambda: None),
        lambda _c: {"total_lessons": 4, "no_embedding": 2},
        "m.db",
    ) == {
        "status": "warn",
        "detail": "4 lessons, 2 hygiene issue(s)",
        "hint": "memory_quality_repair",
    }

    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    monkeypatch.setattr(
        sonder_migrations,
        "status_all_read_only",
        lambda _home: {
            "memory": SimpleNamespace(
                applied=("0001",), pending=("0002",), unknown=(), checksum_mismatches=(),
            ),
        },
    )
    cfg = SimpleNamespace(state=SimpleNamespace(home=str(tmp_path)), backup=SimpleNamespace(enabled=True))
    assert sonder_doctor.schema_check(cfg)() == {
        "status": "warn",
        "detail": "1 store(s); pending migrations=1",
        "hint": "python -m sonder_runtime migrate",
    }
    assert sonder_doctor.backup_check(cfg)()["hint"] == "python -m sonder_runtime backup create"

    from sonder_runtime.adapters.persistence.operations_store import OperationsStore

    store = OperationsStore(str(tmp_path / "operations.db"))
    bid = store.start_backup_run("1.0.0")
    store.finish_backup_run(bid, status="verified", total_bytes=1)
    conn = sqlite3.connect(str(tmp_path / "operations.db"))
    try:
        conn.execute(
            "UPDATE backup_run SET completed_at_utc = ? WHERE backup_id = ?",
            ("2000-01-01T00:00:00Z", bid),
        )
        conn.commit()
    finally:
        conn.close()
    assert sonder_doctor.backup_check(cfg, max_age_hours=48.0)()["hint"] == "python -m sonder_runtime backup create"


# ---------------------------------------------------------------------------
# 6. CLI output & recovery hints
# ---------------------------------------------------------------------------

def test_validated_config_check_and_cli_drain_and_update_status_hints(monkeypatch, capsys):
    assert validated_config_check(SimpleNamespace(ollama=SimpleNamespace(url="http://a:11434")))() == {
        "status": "ok",
        "detail": "ollama=http://a:11434",
    }
    assert validated_config_check(
        SimpleNamespace(
            ollama=SimpleNamespace(url="http://a:11434"),
            inference=SimpleNamespace(url="http://b:11437"),
        )
    )() == {
        "status": "ok",
        "detail": "ollama=http://a:11434 inference=http://b:11437",
    }

    fake_cfg = SimpleNamespace(
        server=SimpleNamespace(port=18123),
        secrets=SimpleNamespace(api_key="super-secret-value-never-print"),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: fake_cfg)
    drain_args = SimpleNamespace(json=False)

    def _raise_401(*_a, **_k):
        raise urllib.error.HTTPError("http://127.0.0.1:18123/v1/admin/drain", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", _raise_401)
    assert cli.cmd_drain(drain_args) == 1
    err_401 = capsys.readouterr().err
    assert "HTTP 401" in err_401 and "SONDER_API_KEY" in err_401
    assert "super-secret-value-never-print" not in err_401

    def _raise_down(*_a, **_k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_down)
    assert cli.cmd_drain(drain_args) == 1
    err_down = capsys.readouterr().err
    assert "python -m sonder_runtime status" in err_down

    import sonder_runtime.adapters.updates.engine as update_engine

    class _FakeManager:
        def status(self):
            return {"active_release": "r1", "pending": []}

    monkeypatch.setattr(update_engine, "UpdateManager", _FakeManager)
    assert cli.cmd_update(SimpleNamespace(update_command="status", json=False)) == 0
    plain = capsys.readouterr().out
    assert "active_release: r1" in plain and "{" not in plain
    assert cli.cmd_update(SimpleNamespace(update_command="status", json=True)) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["active_release"] == "r1"


# ---------------------------------------------------------------------------
# 7. Wave-9B R2 minor NITs + Wave-10 doctor --fix-hints & preflight hints
# ---------------------------------------------------------------------------

def test_tool_registry_pwd_token_redacts_without_cwd_false_positive():
    with pytest.raises(InvalidInput) as exc_pwd:
        validate_tool_arguments(
            {"type": "object", "properties": {"db_pwd": {"const": "hunter2-pwd"}}},
            {"db_pwd": "wrong"},
        )
    assert "hunter2-pwd" not in str(exc_pwd.value)
    assert "<redacted>" in str(exc_pwd.value)

    with pytest.raises(InvalidInput) as exc_cwd:
        validate_tool_arguments(
            {"type": "object", "properties": {"cwd": {"enum": ["/tmp/a", "/tmp/b"]}}},
            {"cwd": "/tmp/c"},
        )
    assert "/tmp/a" in str(exc_cwd.value)
    assert "<redacted>" not in str(exc_cwd.value)


def test_validated_config_check_redacts_url_userinfo():
    cfg = SimpleNamespace(
        ollama=SimpleNamespace(url="http://alice:super-secret@127.0.0.1:11434"),
        inference=SimpleNamespace(url="https://bob:top-secret@127.0.0.1:11437"),
    )
    res = validated_config_check(cfg)()
    assert res["status"] == "ok"
    assert "super-secret" not in res["detail"]
    assert "top-secret" not in res["detail"]
    assert "alice:" not in res["detail"]
    assert "bob:" not in res["detail"]
    assert "http://***@127.0.0.1:11434" in res["detail"]
    assert "https://***@127.0.0.1:11437" in res["detail"]


@pytest.mark.parametrize(
    "falsy_value, expected",
    [
        (0, "0"),
        (False, "False"),
        ([], "[]"),
        ({}, "{}"),
    ],
)
def test_doctor_result_and_formatting_preserve_falsy_non_strings(falsy_value, expected):
    norm = normalize_result(
        "fallback",
        {"name": falsy_value, "status": "warn", "detail": falsy_value, "hint": falsy_value},
    )
    assert norm == {
        "name": expected,
        "status": "warn",
        "detail": expected,
        "hint": expected,
    }
    rendered = doctor_formatting.render_report({"overall": "warn", "checks": [norm]})
    assert f"[warn] {expected}  {expected}" in rendered
    assert f"    hint: {expected}" in rendered


@pytest.mark.parametrize("empty_value", [None, "", "   "])
def test_doctor_result_omits_none_and_blank_hints(empty_value):
    norm = normalize_result(
        "fallback",
        {"name": empty_value, "status": "ok", "detail": None, "hint": empty_value},
    )
    assert norm == {"name": "fallback", "status": "ok", "detail": ""}


def test_doctor_fix_hints_prioritized_redacted_and_schema_parity(monkeypatch, capsys):
    secret_tok = "sk-live-secret-token-98765"
    auth_sec = "auth-super-secret-value-54321"
    report = {
        "overall": "fail",
        "checks": [
            {"name": "ok_check", "status": "ok", "detail": f"url=http://u:{secret_tok}@127.0.0.1:11437 key={secret_tok} auth={auth_sec}", "hint": "ignore me"},
            {"name": "skip_check", "status": "skipped", "detail": "skip", "hint": "   "},
            {
                "name": "backup",
                "status": "warn",
                "detail": "none yet",
                "hint": "python -m sonder_runtime backup create",
            },
            {
                "name": "schema_epoch",
                "status": "fail",
                "detail": f"not adopted ({auth_sec})",
                "hint": f"connect http://u:{secret_tok}@127.0.0.1:11437 token={secret_tok} Bearer {auth_sec}",
            },
            {
                "name": "embeddings",
                "status": "warn",
                "detail": "missing",
                "hint": "load embed model",
            },
            {"name": "no_hint_fail", "status": "fail", "detail": "mystery"},
        ],
    }

    fake_cfg = SimpleNamespace(
        state=SimpleNamespace(home="."),
        secrets=sonder_config.Secrets(api_key=secret_tok, auth_secret=auth_sec),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: fake_cfg)
    monkeypatch.setattr(cli, "_configure_typed_inference_endpoint", lambda *a, **k: None)
    monkeypatch.setattr(sonder_doctor, "default_checks", list)
    monkeypatch.setattr(sonder_doctor, "storage_checks", lambda *a, **k: [])
    monkeypatch.setattr(sonder_doctor, "ollama_checks", lambda *a, **k: [])
    monkeypatch.setattr(sonder_doctor, "sonder_inference_checks", lambda *a, **k: [])
    monkeypatch.setattr(sonder_doctor, "schema_check", lambda *a, **k: None)
    monkeypatch.setattr(sonder_doctor, "schema_epoch_check", lambda *a, **k: None)
    monkeypatch.setattr(sonder_doctor, "memory_checks", lambda *a, **k: [])
    monkeypatch.setattr(sonder_doctor, "backup_check", lambda *a, **k: None)
    monkeypatch.setattr(sonder_doctor, "run_doctor", lambda checks=None: dict(report))

    def _base_args(**overrides):
        ns = SimpleNamespace(
            config=None, secrets=None, set=None,
            skip_ollama=True, skip_inference=True,
            storage_probe=False, json=False, alert=False, fix_hints=False,
        )
        for k, v in overrides.items():
            setattr(ns, k, v)
        return ns

    # Omitting --fix-hints leaves JSON contract strictly unchanged.
    assert cli.cmd_doctor(_base_args(json=True, fix_hints=False)) == 1
    plain_json = json.loads(capsys.readouterr().out)
    assert "fix_hints" not in plain_json

    # --json --fix-hints emits prioritized redacted fix_hints and redacts checks[*].detail & hint.
    assert cli.cmd_doctor(_base_args(json=True, fix_hints=True)) == 1
    hints_raw = capsys.readouterr().out
    assert secret_tok not in hints_raw
    assert auth_sec not in hints_raw
    hints_json = json.loads(hints_raw)
    assert [row["name"] for row in hints_json["fix_hints"]] == [
        "schema_epoch", "backup", "embeddings",
    ]
    assert [row["severity"] for row in hints_json["fix_hints"]] == [
        "fail", "warn", "warn",
    ]
    assert "[REDACTED]" in hints_json["fix_hints"][0]["hint"]
    assert "[REDACTED]" in hints_json["checks"][0]["detail"]
    assert "hint" not in hints_json["checks"][1], "whitespace-only hint must be dropped"

    # Plain-text --fix-hints renders compact read-only table after the report with zero leaks.
    assert cli.cmd_doctor(_base_args(json=False, fix_hints=True)) == 1
    text_out = capsys.readouterr().out
    assert secret_tok not in text_out
    assert auth_sec not in text_out
    assert "Actionable fix hints (read-only; 1 fail, 2 warn):" in text_out
    idx_fail = text_out.index("Actionable fix hints")
    assert text_out.index("[FAIL] schema_epoch", idx_fail) < text_out.index("[warn] backup", idx_fail)

    # Empty config.secrets must STILL run pattern-based redaction (no `if secrets:` gate).
    empty_cfg = SimpleNamespace(
        state=SimpleNamespace(home="."),
        secrets=sonder_config.Secrets(api_key="", auth_secret="   "),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: empty_cfg)
    pat_report = {
        "overall": "fail",
        "checks": [
            {
                "name": "p",
                "status": "fail",
                "detail": "http://u:pw-pat-999@127.0.0.1:11437 Bearer abcdef123456",
                "hint": "token=tok-pat-999",
            },
        ],
    }
    monkeypatch.setattr(sonder_doctor, "run_doctor", lambda checks=None: dict(pat_report))
    assert cli.cmd_doctor(_base_args(json=True, fix_hints=True)) == 1
    pat_json_raw = capsys.readouterr().out
    assert "pw-pat-999" not in pat_json_raw
    assert "abcdef123456" not in pat_json_raw
    assert "tok-pat-999" not in pat_json_raw

    # SimpleNamespace secrets double (non-dataclass) must also be scrubbed.
    ns_cfg = SimpleNamespace(
        state=SimpleNamespace(home="."),
        secrets=SimpleNamespace(api_key="", auth_secret=auth_sec, replication_key="rep-sec-123"),
    )
    monkeypatch.setattr(cli, "_load_config", lambda _args: ns_cfg)
    monkeypatch.setattr(
        sonder_doctor,
        "run_doctor",
        lambda checks=None: {"overall": "fail", "checks": [{"name": "n", "status": "fail", "detail": f"{auth_sec} rep-sec-123", "hint": "rep-sec-123"}]},
    )
    assert cli.cmd_doctor(_base_args(json=False, fix_hints=True)) == 1
    ns_text = capsys.readouterr().out
    assert auth_sec not in ns_text
    assert "rep-sec-123" not in ns_text

    # Empty fix hints renders cleanly.
    assert (
        doctor_formatting.render_fix_hints({"overall": "ok", "checks": [{"name": "a", "status": "ok", "detail": ""}]})
        == "Actionable fix hints (read-only): none"
    )

    # ConfigError on doctor prints concise stderr recovery hint.
    def _raise_cfg(_args):
        raise sonder_config.ConfigError(["bad config"])

    monkeypatch.setattr(cli, "_load_config", _raise_cfg)
    assert cli.cmd_doctor(_base_args()) == 2
    cfg_err = capsys.readouterr().err
    assert "bad config" in cfg_err
    assert "hint: fix the configuration error(s) above" in cfg_err


def test_doctor_new_hint_emitters_and_preflight_hints(tmp_path, monkeypatch):
    import sonder_runtime.adapters.persistence.sqlite.bridge_migration as bridge
    from sonder_runtime.adapters import preflight as preflight_adapter

    # schema_epoch_check: missing and future
    monkeypatch.setattr(bridge, "check_epoch", lambda _p: None)
    cfg = SimpleNamespace(state=SimpleNamespace(home=str(tmp_path)), backup=SimpleNamespace(enabled=True))
    res_missing = sonder_doctor.schema_epoch_check(cfg)()
    assert res_missing["status"] == "fail"
    assert res_missing["hint"] == "python -m sonder_runtime migrate --adopt-epoch2"

    monkeypatch.setattr(bridge, "check_epoch", lambda _p: bridge.EPOCH + 1)
    res_future = sonder_doctor.schema_epoch_check(cfg)()
    assert res_future["status"] == "fail"
    assert "upgrade sonder-runtime" in res_future["hint"]

    # _inference_binding invalid provider error must cite real env vars (never fabricated SONDER_PROVIDER).
    monkeypatch.undo()
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "not-a-real-backend")
    _bindings, bind_fail = sonder_doctor._inference_binding()
    assert _bindings is None and bind_fail is not None and bind_fail["status"] == "fail"
    assert "SONDER_PROVIDER" not in bind_fail["hint"]
    assert "SONDER_MODEL_BACKEND" in bind_fail["hint"]
    assert "SONDER_INFERENCE_FALLBACK" in bind_fail["hint"]

    # _check_sonder_inference: unreachable without fallback -> hint
    fake_bindings = SimpleNamespace(bound_providers={"sonder_inference"}, fallbacks={})
    monkeypatch.setattr(sonder_doctor, "_inference_binding", lambda env=None: (fake_bindings, None))
    fake_gw = SimpleNamespace(readiness=lambda: SimpleNamespace(kind="unreachable", detail="down", synthetic=False))
    res_si = sonder_doctor._check_sonder_inference(gateway=fake_gw)
    assert res_si["status"] == "fail"
    assert res_si["hint"] == "sonder-infer serve"

    # preflight workspace root and inference auth/offline hints
    bad_root = tmp_path / "missing-ws"
    ws_cfg = SimpleNamespace(state=SimpleNamespace(home=str(tmp_path), workspace_roots=(str(bad_root),)))
    ws_results = preflight_adapter._check_state_directories(ws_cfg)
    ws_check = next(c for c in ws_results if c.name.startswith("workspace_root:"))
    assert not ws_check.ok and "[state].workspace_roots" in ws_check.detail

    def _raise_401(*_a, **_k):
        raise urllib.error.HTTPError("http://127.0.0.1:11437/v1/sonder/health", 401, "Unauthorized", {}, None)

    from sonder_runtime.adapters.inference import ollama_endpoint

    monkeypatch.setattr(ollama_endpoint, "open_url", _raise_401)
    res_401 = preflight_adapter._check_inference_origin(
        "http://127.0.0.1:11437", name="inference", required=True, timeout=0.5
    )
    assert not res_401.ok and "check inference auth token/headers" in res_401.detail

    def _raise_refused(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr(ollama_endpoint, "open_url", _raise_refused)
    res_down = preflight_adapter._check_inference_origin(
        "http://127.0.0.1:11437", name="inference", required=True, timeout=0.5
    )
    assert not res_down.ok and "--skip-ollama" in res_down.detail
