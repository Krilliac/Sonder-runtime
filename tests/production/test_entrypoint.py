"""SPEC-2 WP1: the single module entry point."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sonder_runtime.adapters.persistence.migrations as sonder_migrations
import unsafe_lab

from sonder_runtime.__main__ import main

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_OPERATIONS_DB", str(home / "operations.db"))
    monkeypatch.setenv("SONDER_DB", str(home / "memory.db"))
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(home / "autopilot.db"))
    monkeypatch.setenv("SONDER_FLEET_DB", str(home / "fleet.db"))
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(home / "runtime_policy.json"))
    return home


def test_status_json(isolated_home, capsys):
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["build"]["version"]
    assert "schemas" in payload


def test_entrypoint_uses_packaged_configuration_boundary():
    source = (_REPO_ROOT / "sonder_runtime" / "__main__.py").read_text(
        encoding="utf-8"
    )
    assert "from sonder_runtime.platform import config as sonder_config" in source
    assert "import sonder_config\n" not in source

    import sonder_runtime.platform.config as packaged_config

    assert packaged_config.SonderConfig is not None
    assert packaged_config.sonder_paths.default_home is not None


def test_status_storage_failure_is_resilient_and_redacted(
    isolated_home, monkeypatch, capsys
):
    from sonder_runtime.adapters import storage

    secret = "storage-secret-must-not-leak"
    monkeypatch.setattr(
        storage, "inspect_config",
        lambda config: (_ for _ in ()).throw(RuntimeError(secret)),
    )
    assert main(["status", "--json"]) == 0
    output = capsys.readouterr().out
    assert secret not in output
    payload = json.loads(output)
    assert payload["storage_error"] == (
        "RuntimeError while inspecting storage (detail suppressed)"
    )


def test_config_show_is_redacted(isolated_home, capsys, monkeypatch):
    monkeypatch.setenv("SONDER_API_KEY", "super-secret-key-value-000111")
    assert main(["config", "--json"]) == 0
    out = capsys.readouterr().out
    assert "super-secret-key-value-000111" not in out
    payload = json.loads(out)
    assert payload["secrets"]["api_key"] == "[set]"


def test_invalid_security_config_fails_before_bind(isolated_home, capsys):
    # `serve` with a non-loopback host and no TLS proxy declaration must
    # exit with a configuration error without ever opening a listener.
    rc = main(["serve", "--set", "server.host=0.0.0.0"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "tls_terminated_by_proxy" in err


@pytest.fixture()
def restored_process_environment():
    """Snapshot and restore ``os.environ`` around a process-wide export.

    ``_export_runtime_environment`` is deliberately process-wide and writes a
    family of ``SONDER_*``/``OLLAMA_*`` variables that grows as the config
    grows. This file used to pin them by hand, one name per line -- and a
    hand-maintained list leaks every name it forgets. It forgot ``OLLAMA_HOST``:
    the export replaced the hermetic ``127.0.0.1:1`` from conftest with the
    real default endpoint, so
    ``test_lifecycle_http::test_ready_reflects_ollama_outage_without_false_success``
    probed an Ollama that was actually running, got a healthy 200, and failed
    its assertion of 503 -- but only when run after this file, which is why it
    passed in isolation and failed in a full run.

    A snapshot cannot go stale as the exporter grows.
    """
    before = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def test_exported_runtime_posture_includes_proxy_declaration(
    restored_process_environment,
):
    """The final HTTP bind gate must see the typed config's TLS declaration."""
    import sonder_config
    from sonder_runtime.__main__ import _export_runtime_environment

    config = sonder_config.SonderConfig(
        server=sonder_config.ServerConfig(
            host="0.0.0.0", tls_terminated_by_proxy=True
        )
    )
    _export_runtime_environment(config)
    assert os.environ["SONDER_TLS_TERMINATED_BY_PROXY"] == "1"


def test_require_account_translates_default_api_key_mode(
    restored_process_environment,
):
    import sonder_config
    from sonder_runtime.__main__ import _export_runtime_environment

    config = sonder_config.SonderConfig(
        server=sonder_config.ServerConfig(require_account=True),
        secrets=sonder_config.Secrets(auth_secret="private-test-secret"),
    )
    os.environ["SONDER_AUTH_MODE"] = ""
    _export_runtime_environment(config)
    assert os.environ["SONDER_AUTH_MODE"] == "account"


@pytest.mark.parametrize("enabled, exported", [(True, "1"), (False, "0")])
def test_exported_runtime_environment_carries_auto_workspace(
    restored_process_environment, enabled, exported,
):
    """The console reads ``[state].auto_workspace`` only through this export."""
    from sonder_runtime.__main__ import _export_runtime_environment
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    _export_runtime_environment(SonderConfig(state=StateConfig(auto_workspace=enabled)))
    assert os.environ["SONDER_AUTO_WORKSPACE"] == exported


def test_exported_runtime_environment_carries_the_default_workspace_root(
    restored_process_environment, tmp_path,
):
    """The console, managed work and writing runs read the root through this export."""
    from sonder_runtime.__main__ import _export_runtime_environment
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    root = str(tmp_path / "Sonder" / "workspaces")
    _export_runtime_environment(SonderConfig(state=StateConfig(default_workspace_root=root)))
    assert os.environ["SONDER_DEFAULT_WORKSPACE_ROOT"] == root
    # Unset means "the per-user default"; it never clears a value already set
    # (the loader would have read that value into the config in the first place).
    _export_runtime_environment(SonderConfig())
    assert os.environ["SONDER_DEFAULT_WORKSPACE_ROOT"] == root


def test_the_environment_snapshot_actually_restores_what_the_export_changed():
    """The guard above must be proven, not assumed.

    If ``restored_process_environment`` silently stopped restoring, the two
    tests using it would still pass and the leak would come back unnoticed --
    the failure would resurface as an unrelated readiness test going red in a
    full run, which is exactly how it was found the first time.
    """
    import sonder_config
    from sonder_runtime.__main__ import _export_runtime_environment

    sentinel = "http://127.0.0.1:1"
    os.environ["SONDER_INFERENCE_BASE_URL"] = sentinel
    before = dict(os.environ)
    try:
        _export_runtime_environment(sonder_config.SonderConfig())
        assert os.environ["SONDER_INFERENCE_BASE_URL"] != sentinel, (
            "the export no longer touches SONDER_INFERENCE_BASE_URL; this test can no longer "
            "detect a leak and needs a variable the export does write"
        )
    finally:
        os.environ.clear()
        os.environ.update(before)
    assert os.environ["SONDER_INFERENCE_BASE_URL"] == sentinel


def test_entrypoint_redactor_covers_config_file_secrets_before_export(tmp_path):
    """Secrets loaded from a private env file must be redacted before export."""
    import sonder_config
    from sonder_runtime import __main__ as entrypoint

    secrets = sonder_config.Secrets(
        artifact_transfer_key="artifact-transfer-secret",
        memory_replication_key="memory-replication-secret",
        membership_client_key_file="membership-client-key-secret",
        control_state_rehearsal_key="control-state-rehearsal-secret",
    )
    private_source = str(tmp_path / "private" / "sonder.env")
    rendered = entrypoint._redactor_for_config(sonder_config.SonderConfig(
        secrets=secrets,
        private_source_paths=(private_source,),
    )).redact(" ".join((
        secrets.artifact_transfer_key,
        secrets.memory_replication_key,
        secrets.membership_client_key_file,
        secrets.control_state_rehearsal_key,
        private_source,
    )))

    for value in (
        secrets.artifact_transfer_key,
        secrets.memory_replication_key,
        secrets.membership_client_key_file,
        secrets.control_state_rehearsal_key,
        private_source,
    ):
        assert value not in rendered


def test_user_global_config_is_discovered_when_present(monkeypatch, tmp_path):
    from sonder_runtime.__main__ import _configured_path

    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    config = tmp_path / "sonder.toml"
    config.write_text("[server]\nport=12001\n", encoding="utf-8")

    assert _configured_path(None, "SONDER_CONFIG", "sonder.toml") == str(config)
    assert _configured_path(str(tmp_path / "chosen.toml"), "SONDER_CONFIG", "sonder.toml") == str(tmp_path / "chosen.toml")


def test_backup_entrypoint_passes_loaded_config_to_default_application(monkeypatch, tmp_path):
    import sonder_runtime.__main__ as entrypoint
    import sonder_runtime.bootstrap.app as bootstrap_app
    from sonder_runtime.platform.config import SonderConfig

    config = SonderConfig()
    seen = []

    class Backups:
        def list(self, target):
            return []

    class Application:
        backup = Backups()

    monkeypatch.setattr(entrypoint, "_load_config", lambda _args: config)
    monkeypatch.setattr(entrypoint, "_export_runtime_environment", lambda _config: None)
    monkeypatch.setattr(
        bootstrap_app,
        "default_app",
        lambda *, config=None: seen.append(config) or Application(),
    )

    args = SimpleNamespace(
        backup_command="list", target=str(tmp_path / "backups"),
        keep=None, json=True,
    )
    assert entrypoint.cmd_backup(args) == 0
    assert seen == [config]


@pytest.mark.parametrize("preexisting", [False, True])
def test_mcp_entrypoint_runs_unsafe_gate_before_adapter(
    monkeypatch, preexisting, isolated_home, restored_process_environment
):
    import server
    from sonder_runtime.bootstrap import app as bootstrap_app
    from sonder_runtime.bootstrap import legacy_root
    from sonder_runtime.__main__ import cmd_mcp

    caller = object() if preexisting else None
    monkeypatch.setattr(server, "_APP_GRAPH", caller)
    monkeypatch.setattr(legacy_root, "_owned_application", None)

    calls = []
    monkeypatch.setattr(
        unsafe_lab, "require_startup", lambda: calls.append("gate") or False
    )
    monkeypatch.setattr(server.mcp, "run", lambda: calls.append("mcp"))

    owned = None
    close = bootstrap_app.Application.close_providers

    def close_owned(self, *, timeout):
        if self is owned:
            calls.append("close")
        return close(self, timeout=timeout)

    monkeypatch.setattr(bootstrap_app.Application, "close_providers", close_owned)

    def compose(*, config):
        nonlocal owned
        assert calls == ["gate"]
        calls.append("configure")
        owned = bootstrap_app.build_application(config=config)
        return owned

    # A real entrypoint starts in its own process. This test shares a process
    # with legacy callers; isolate only its composition slots and restore the
    # caller afterward. Never ask production to replace caller ownership.
    with monkeypatch.context() as startup:
        startup.setattr(server, "_APP_GRAPH", None)
        startup.setattr(legacy_root, "_owned_application", None)
        startup.setattr(bootstrap_app, "default_app", compose)
        startup.setattr(
            bootstrap_app,
            "close_default_runtime_resources",
            lambda *, timeout: owned.close_providers(timeout=timeout),
        )
        assert cmd_mcp(SimpleNamespace()) == 0
        assert server._APP_GRAPH is owned
        assert legacy_root._owned_application is owned
    assert server._APP_GRAPH is caller
    assert legacy_root._owned_application is None
    assert calls == ["gate", "configure", "mcp", "close"]


def test_legacy_composition_still_refuses_caller_owned_graph(monkeypatch, isolated_home):
    import server
    from sonder_runtime.bootstrap import legacy_root, app as bootstrap
    from sonder_runtime.adapters.inference import ollama_pool
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    closed = []
    caller = SimpleNamespace(close_providers=lambda **_kwargs: closed.append("caller"))
    proposed = bootstrap.build_application(config=SonderConfig(state=StateConfig(home=str(isolated_home))))
    monkeypatch.setattr(server, "_APP_GRAPH", caller)
    monkeypatch.setattr(legacy_root, "_owned_application", None)
    try:
        with pytest.raises(RuntimeError, match="caller-owned application"):
            legacy_root.configure_application(proposed)
    finally:
        proposed.close_providers(timeout=2)
        ollama_pool.reset_typed_workers()
    assert server._APP_GRAPH is caller
    assert legacy_root._owned_application is None
    assert closed == []


def test_migrate_and_smoke(isolated_home, capsys):
    assert main(["migrate", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["operations"]["applied"] == ["0001_baseline"]

    rc = main(
        [
            "smoke",
            "--skip-ollama",
            "--set",
            "state.minimum_free_disk_bytes=0",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "smoke passed" in out.out


def test_preflight_reports_json(isolated_home, capsys):
    rc = main(
        [
            "preflight",
            "--json",
            "--skip-ollama",
            "--set",
            "state.minimum_free_disk_bytes=0",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0, payload
    assert payload["ok"] is True
    names = {c["name"] for c in payload["checks"]}
    assert {"state_home_writable", "disk_space", "runtime_policy"} <= names


def test_doctor_json_skips_ollama(monkeypatch, capsys):
    import sonder_doctor

    called = []

    def check(name):
        return lambda: called.append(name) or ("ok", f"{name} checked")

    monkeypatch.setattr(
        sonder_doctor,
        "default_checks",
        lambda: [("config", check("config")), ("ollama", check("ollama"))],
    )

    assert main(["doctor", "--json", "--skip-ollama"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "overall": "ok",
        "checks": [
            {"name": "config", "status": "ok", "detail": "config checked"}
        ],
    }
    assert called == ["config"]


def test_doctor_json_fails_on_modified_migration_without_disclosure(
    monkeypatch, capsys
):
    import sonder_doctor
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations
    from types import SimpleNamespace

    secret_path = "C:/Users/private/secret-memory.db"
    secret_migration = "0001_private_name"
    monkeypatch.setattr(
        sonder_migrations,
        "status_all_read_only",
        lambda home: {
            "memory": SimpleNamespace(
                applied=(secret_migration,), pending=(), unknown=(),
                checksum_mismatches=(secret_migration,), db_path=secret_path,
            )
        },
    )
    monkeypatch.setattr(
        sonder_doctor,
        "default_checks",
        lambda: [("schemas", sonder_doctor.schema_check())],
    )

    assert main(["doctor", "--json", "--skip-ollama"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "overall": "fail",
        "checks": [{
            "name": "schemas",
            "status": "fail",
            "detail": (
                "1 store(s); unhealthy history: modified=1 future=0; pending=0"
            ),
        }],
    }
    serialized = json.dumps(payload)
    assert secret_path not in serialized
    assert secret_migration not in serialized


def test_doctor_text_failure_sets_exit_code(monkeypatch, capsys):
    import sonder_doctor

    monkeypatch.setattr(
        sonder_doctor,
        "default_checks",
        lambda: [("config", lambda: ("fail", "invalid"))],
    )

    assert main(["doctor"]) == 1
    assert capsys.readouterr().out == (
        "sonder doctor: FAIL\n  [FAIL] config  invalid\n"
    )


def test_doctor_storage_probe_is_explicit(monkeypatch, isolated_home, capsys):
    import sonder_doctor

    seen = []
    monkeypatch.setattr(
        sonder_doctor,
        "default_checks",
        lambda: [("storage_state", lambda: ("ok", "automatic"))],
    )
    monkeypatch.setattr(
        sonder_doctor,
        "storage_checks",
        lambda config, throughput=False, **_kwargs: [
            ("storage_state", lambda: seen.append(throughput) or ("ok", "probe"))
        ],
    )

    assert main(["doctor", "--json"]) == 0
    capsys.readouterr()
    assert seen == [False]
    assert main(["doctor", "--json", "--storage-probe"]) == 0
    capsys.readouterr()
    assert seen == [False, True]


def test_doctor_config_check_uses_exact_cli_config(
    isolated_home, tmp_path, capsys
):
    config = tmp_path / "sonder.toml"
    config.write_text(
        "[ollama]\nurl = 'http://127.0.0.1:11599'\n",
        encoding="utf-8",
    )
    assert main([
        "doctor", "--json", "--skip-ollama", "--config", str(config),
        "--set", "ollama.url=http://127.0.0.1:11600",
    ]) in (0, 1)
    payload = json.loads(capsys.readouterr().out)
    config_check = next(
        item for item in payload["checks"] if item["name"] == "config"
    )
    assert config_check == {
        "name": "config", "status": "ok",
        "detail": "ollama=http://127.0.0.1:11600 inference=http://127.0.0.1:11437",
    }


@pytest.mark.parametrize("selection", ["config", "set"])
def test_doctor_schema_check_uses_exact_cli_home(
    isolated_home, tmp_path, monkeypatch, capsys, selection
):
    import sonder_doctor
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    configured_home = tmp_path / f"selected-{selection}"
    configured_home.mkdir()
    db = configured_home / "operations.db"
    sonder_migrations.migrate_store("operations", str(db))
    conn = sqlite3.connect(db)
    try:
        # Simulate offline corruption that bypassed the normal append-only
        # guards; ordinary UPDATE/DELETE attempts are rejected by SQLite.
        conn.execute("DROP TRIGGER schema_migrations_no_update")
        conn.execute(
            "UPDATE schema_migrations SET checksum_sha256 = 'tampered' "
            "WHERE migration_id = '0001_baseline'"
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        sonder_doctor,
        "default_checks",
        lambda: [("schemas", sonder_doctor.schema_check())],
    )
    args = ["doctor", "--json", "--skip-ollama"]
    if selection == "config":
        monkeypatch.delenv("SONDER_HOME", raising=False)
        config_path = tmp_path / "selected.toml"
        escaped_home = str(configured_home).replace("\\", "\\\\")
        config_path.write_text(
            f'[state]\nhome = "{escaped_home}"\n', encoding="utf-8"
        )
        args.extend(["--config", str(config_path)])
    else:
        args.extend(["--set", f"state.home={configured_home}"])

    assert main(args) == 1
    payload = json.loads(capsys.readouterr().out)
    # The pending count is scenery here -- this test's subject is WHICH home
    # the doctor reads -- so it is derived rather than pinned. Hard-coded, it
    # failed on every added migration, in a test that measures no migration.
    # One known migration is the deliberately-modified one, counted as
    # unhealthy rather than pending.
    known = sum(
        len(sonder_migrations.discover_migrations(store))
            for store in ("memory", "autopilot", "fleet", "operations",
                          "queued_actions", "updates", "jobs")
    )
    assert payload == {
        "overall": "fail",
        "checks": [{
            "name": "schemas",
            "status": "fail",
            "detail": (
                    "7 store(s); unhealthy history: modified=1 future=0; "
                "pending=%d" % (known - 1)
            ),
        }],
    }


def test_diagnostics_redacts_all_known_secrets(isolated_home, capsys, monkeypatch):
    secret = "diagnostic-secret-abcdef-9988"
    monkeypatch.setenv("SONDER_API_KEY", secret)
    monkeypatch.setenv("SONDER_AUTH_SECRET", secret + "-auth")
    assert main(["diagnostics", "--skip-ollama"]) == 0
    out = capsys.readouterr().out
    assert secret not in out
    payload = json.loads(out)
    assert payload["schemas"]
    assert all(
        "checksum_mismatches" in status and "healthy" in status
        for status in payload["schemas"].values()
    )


def test_module_executes_as_subprocess(isolated_home):
    env = dict(os.environ)
    result = subprocess.run(
        [sys.executable, "-m", "sonder_runtime", "--version"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "sonder-runtime" in result.stdout


def test_serve_exports_validated_config_before_migrations(
    isolated_home, tmp_path, monkeypatch, capsys
):
    """Preflighted settings must reach the runtime, and reach it in time.

    state.home/workspace_roots/ollama.url and the [features] gates were
    validated and then dropped, so the runtime used unrelated defaults; the
    home in particular must be exported before migrations open a database.
    """
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    configured_home = tmp_path / "configured-home"
    workspace = tmp_path / "workspaces"
    workspace.mkdir()
    for name in (
        "SONDER_FILE_ROOTS", "OLLAMA_HOST", "SONDER_ALLOW_REMOTE_OLLAMA",
        "SONDER_WEB_TOOLS", "SONDER_LIVE_RELOAD", "SONDER_HOST", "SONDER_PORT",
        "SONDER_TLS_TERMINATED_BY_PROXY",
    ):
        monkeypatch.setenv(name, os.environ.get(name, ""))
    # Loopback behind a TLS proxy still needs a strong API key.
    monkeypatch.setenv("SONDER_API_KEY", "k" * 32)

    seen: dict[str, str] = {}

    def _capture(*args, **kwargs):
        seen.update(
            home=os.environ.get("SONDER_HOME", ""),
            roots=os.environ.get("SONDER_FILE_ROOTS", ""),
            ollama=os.environ.get("OLLAMA_HOST", ""),
            web=os.environ.get("SONDER_WEB_TOOLS", ""),
            tls_proxy=os.environ.get("SONDER_TLS_TERMINATED_BY_PROXY", ""),
        )
        raise sonder_migrations.MigrationError("stop before binding")

    monkeypatch.setattr(sonder_migrations, "migrate_all", _capture)
    rc = main(
        [
            "serve", "--skip-preflight",
            "--set", f"state.home={configured_home}",
            "--set", f"state.workspace_roots={workspace}",
            "--set", "inference.url=http://127.0.0.1:11500",
            "--set", "features.web=true",
            "--set", "server.tls_terminated_by_proxy=true",
        ]
    )
    capsys.readouterr()
    assert rc == 1  # the stubbed migration aborts before any listener opens
    assert seen["home"] == str(configured_home)
    assert str(workspace) in seen["roots"]
    # Canonical serve no longer mutates OLLAMA_HOST; the typed endpoint is the
    # authority that the lazy provider sees.
    assert seen["ollama"] != "http://127.0.0.1:11500"
    from sonder_runtime.adapters.inference import ollama_endpoint
    assert ollama_endpoint.normalize() == "http://127.0.0.1:11500"
    assert seen["web"] == "1"
    assert seen["tls_proxy"] == "1"


def test_serve_exports_feature_gates_closed_by_default(
    isolated_home, tmp_path, monkeypatch, capsys
):
    """[features].web=false must actually close the web-egress gate."""
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    for name in ("SONDER_WEB_TOOLS", "SONDER_LIVE_RELOAD", "SONDER_HOST",
                 "SONDER_PORT", "OLLAMA_HOST", "SONDER_ALLOW_REMOTE_OLLAMA"):
        monkeypatch.delenv(name, raising=False)

    seen: dict[str, str] = {}

    def _capture(*args, **kwargs):
        seen.update(
            web=os.environ.get("SONDER_WEB_TOOLS", ""),
            live_reload=os.environ.get("SONDER_LIVE_RELOAD", ""),
        )
        raise sonder_migrations.MigrationError("stop before binding")

    monkeypatch.setattr(sonder_migrations, "migrate_all", _capture)
    assert main(["serve", "--skip-preflight"]) == 1
    capsys.readouterr()
    assert seen["web"] == "0"
    assert seen["live_reload"] == "0"


def test_migrate_exports_configured_home(isolated_home, tmp_path, monkeypatch):
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    configured_home = tmp_path / "migration-home"
    seen = {}

    def migrate_all():
        seen["home"] = os.environ.get("SONDER_HOME")
        return {}

    monkeypatch.setattr(sonder_migrations, "migrate_all", migrate_all)
    assert main(["migrate", "--set", f"state.home={configured_home}"]) == 0
    assert seen["home"] == str(configured_home)


def test_backup_fails_closed_on_invalid_config(isolated_home, monkeypatch, capsys):
    from sonder_runtime.adapters import backup as sonder_backup

    called = []
    monkeypatch.setattr(sonder_backup, "list_backups", lambda target: called.append(target) or [])
    assert main(["backup", "list", "--set", "server.port=not-a-port"]) == 2
    capsys.readouterr()
    assert called == []


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_exports_configured_source_home(
    isolated_home, tmp_path, monkeypatch, capsys
):
    from sonder_runtime.adapters import backup as sonder_backup

    configured_home = tmp_path / "backup-home"
    target = tmp_path / "target"
    seen = {}

    def create_backup(path):
        seen["home"] = os.environ.get("SONDER_HOME")
        return SimpleNamespace(
            backup_id="backup-test", path=target / "backup-test",
            file_count=0, total_bytes=0,
        )

    monkeypatch.setattr(sonder_backup, "create_backup", create_backup)
    assert main([
        "backup", "create", "--target", str(target),
        "--set", f"state.home={configured_home}", "--json",
    ]) == 0
    capsys.readouterr()
    assert seen["home"] == str(configured_home)


def test_smoke_exports_the_home_it_preflighted(
    isolated_home, tmp_path, monkeypatch, capsys
):
    import sonder_runtime.adapters.persistence.migrations as sonder_migrations

    configured_home = tmp_path / "smoke-home"
    seen = {}

    def migrate_store(name):
        seen["home"] = os.environ.get("SONDER_HOME")
        raise RuntimeError("stop after path capture")

    monkeypatch.setattr(sonder_migrations, "migrate_store", migrate_store)
    assert main([
        "smoke", "--skip-ollama",
        "--set", "state.minimum_free_disk_bytes=0",
        "--set", f"state.home={configured_home}",
    ]) == 1
    capsys.readouterr()
    assert seen["home"] == str(configured_home)


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_verify_json_flag_emits_json(isolated_home, tmp_path, capsys):
    assert main(["migrate", "--store", "operations"]) == 0
    capsys.readouterr()
    target = tmp_path / "backups"
    assert main(["backup", "create", "--target", str(target), "--json"]) == 0
    backup_dir = json.loads(capsys.readouterr().out)["path"]

    assert main(["backup", "verify", backup_dir, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["problems"] == []

    assert main(["restore", "verify", backup_dir, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert main(["restore", "smoke", backup_dir, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_latest_prints_newest_dated_backup_path(
    isolated_home, tmp_path, capsys
):
    assert main(["migrate", "--store", "operations"]) == 0
    capsys.readouterr()
    target = tmp_path / "backups"
    assert main(["backup", "create", "--target", str(target), "--json"]) == 0
    backup_dir = json.loads(capsys.readouterr().out)["path"]

    assert main(["backup", "latest", "--target", str(target)]) == 0
    assert capsys.readouterr().out == backup_dir + "\n"

    assert main(["backup", "latest", "--target", str(target), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["backup"]["path"] == backup_dir
    assert payload["backup"]["created_at_valid"] is True


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_latest_skips_newer_raw_pre_epoch2_copy(
    isolated_home, tmp_path, capsys
):
    assert main(["migrate", "--store", "operations"]) == 0
    capsys.readouterr()
    target = tmp_path / "backups"
    assert main(["backup", "create", "--target", str(target), "--json"]) == 0
    backup_dir = json.loads(capsys.readouterr().out)["path"]
    raw = target / "pre-epoch2-9000-01-01T00-00-00.000000+00-00"
    raw.mkdir()
    (raw / "memory.db").write_bytes(b"")

    # The raw copy is dated and newest but has no manifest to restore.
    assert main(["backup", "latest", "--target", str(target)]) == 0
    assert capsys.readouterr().out == backup_dir + "\n"


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_latest_fails_when_no_backup_is_dated(
    isolated_home, tmp_path, capsys
):
    target = tmp_path / "empty-backups"
    target.mkdir()

    assert main(["backup", "latest", "--target", str(target)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no backup with a valid created_at_utc" in captured.err


@pytest.mark.usefixtures("isolated_default_runtime")
def test_backup_and_restore_via_cli(isolated_home, tmp_path, capsys):
    assert main(["migrate", "--store", "operations"]) == 0
    capsys.readouterr()
    target = tmp_path / "backups"
    assert main(["backup", "create", "--target", str(target), "--json"]) == 0
    created = json.loads(capsys.readouterr().out)
    backup_dir = created["path"]

    assert main(["backup", "verify", backup_dir]) == 0
    capsys.readouterr()

    dest = tmp_path / "restored"
    rc = main(["restore", "apply", backup_dir, str(dest)])
    assert rc == 2  # refused without --confirm
    capsys.readouterr()
    rc = main(
        ["restore", "apply", backup_dir, str(dest), "--confirm", "restore"]
    )
    assert rc == 0
    assert (dest / "operations.db").exists()


@pytest.mark.parametrize("store", sorted(sonder_migrations.STORE_NAMES))
def test_migrate_store_accepts_every_registered_store(isolated_home, store):
    """``--store`` choices were a hand-maintained tuple that fell out of sync
    with the registry: queued_actions/updates/jobs gained migration
    directories but were never added, so this CLI could not target them."""
    assert main(["migrate", "--store", store]) == 0


def test_migrate_store_rejects_unknown_store(isolated_home, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["migrate", "--store", "not-a-real-store"])
    assert exc_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_exported_state_home_wins_over_inherited_state_home_override(
    restored_process_environment, tmp_path, monkeypatch,
):
    """The path resolver prefers SONDER_STATE_HOME over SONDER_HOME, so the
    validated config home must be what it resolves even when the process
    inherited a different SONDER_STATE_HOME."""
    from sonder_runtime.__main__ import _export_runtime_environment
    from sonder_runtime.platform import paths as sonder_paths
    from sonder_runtime.platform.config import SonderConfig, StateConfig

    inherited = tmp_path / "inherited"
    configured = tmp_path / "configured"
    monkeypatch.setenv("SONDER_STATE_HOME", str(inherited))
    monkeypatch.setenv("SONDER_HOME", str(inherited))
    _export_runtime_environment(SonderConfig(state=StateConfig(home=str(configured))))
    assert sonder_paths.env_home_override() == str(configured)
    assert sonder_paths.default_home() == configured
