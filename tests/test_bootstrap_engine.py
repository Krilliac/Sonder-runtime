import bootstrap_engine
import engine_bundle
from pathlib import Path
from types import SimpleNamespace


def test_choose_model_by_ram():
    assert bootstrap_engine.choose_model(2) == "qwen2.5-coder:1.5b"
    assert bootstrap_engine.choose_model(4) == "qwen2.5-coder:3b"
    assert bootstrap_engine.choose_model(8) == "qwen2.5-coder:7b"


def test_choose_model_env_override(monkeypatch):
    monkeypatch.setenv("SONDER_BASE_MODEL", "custom:model")
    assert bootstrap_engine.choose_model(1) == "custom:model"


def test_offline_without_bundle_never_installs_dependency(monkeypatch):
    seen = {}
    monkeypatch.setattr(bootstrap_engine, "total_ram_gb", lambda: 2)
    monkeypatch.setattr(bootstrap_engine, "_load_bundle", lambda args: None)

    def fake_deps(python_executable, *, offline, env, contract_mismatch=False):
        seen.update(
            python=python_executable, offline=offline, env=env,
            contract_mismatch=contract_mismatch,
        )
        return False, "missing"

    monkeypatch.setattr(bootstrap_engine, "ensure_python_deps", fake_deps)
    assert bootstrap_engine.main(["--offline"]) == 3
    assert seen["offline"] is True


def test_python_dependency_probe_requires_mcpserver_compatibility_api(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=1, stdout="", stderr="missing MCPServer")

    monkeypatch.setattr(bootstrap_engine.subprocess, "run", fake_run)

    ok, message = bootstrap_engine.ensure_python_deps("python-test", offline=True)

    assert ok is False
    assert "MCPServer compatibility API is unavailable" in message
    assert calls == [
        ["python-test", "-c", bootstrap_engine.MCPSERVER_IMPORT_PROBE]
    ]


def test_python_dependency_install_uses_runtime_contract_and_reprobes(
    monkeypatch, tmp_path
):
    requirements = tmp_path / bootstrap_engine.RUNTIME_REQUIREMENTS_NAME
    requirements.write_text("mcp==2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_engine, "ROOT", tmp_path)
    calls = []
    results = iter((1, 0, 0))

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=next(results), stdout="MCPServer\n", stderr=""
        )

    monkeypatch.setattr(bootstrap_engine.subprocess, "run", fake_run)

    ok, message = bootstrap_engine.ensure_python_deps("python-test")

    assert ok is True
    assert requirements.name in message
    assert calls == [
        ["python-test", "-c", bootstrap_engine.MCPSERVER_IMPORT_PROBE],
        [
            "python-test",
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "-r",
            str(requirements),
        ],
        ["python-test", "-c", bootstrap_engine.MCPSERVER_IMPORT_PROBE],
    ]


def test_python_dependency_install_fails_closed_when_mcpserver_still_missing(
    monkeypatch, tmp_path
):
    requirements = tmp_path / bootstrap_engine.RUNTIME_REQUIREMENTS_NAME
    requirements.write_text("mcp==2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_engine, "ROOT", tmp_path)
    results = iter((1, 0, 1))
    monkeypatch.setattr(
        bootstrap_engine.subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=next(results), stdout="", stderr="missing MCPServer"
        ),
    )

    ok, message = bootstrap_engine.ensure_python_deps("python-test")

    assert ok is False
    assert "still unavailable" in message


def test_invalid_bundle_fails_before_runtime_actions(monkeypatch, tmp_path):
    monkeypatch.setattr(
        bootstrap_engine,
        "_load_bundle",
        lambda args: (_ for _ in ()).throw(ValueError("hash mismatch")),
    )
    called = []
    monkeypatch.setattr(
        bootstrap_engine,
        "ensure_ollama_running",
        lambda *args, **kwargs: called.append(True),
    )
    assert bootstrap_engine.main(["--bundle", str(tmp_path)]) == 4
    assert called == []


def test_remote_ollama_is_blocked_before_runtime_probe(monkeypatch):
    called = []
    monkeypatch.setenv("OLLAMA_HOST", "http://models.example.test:11434")
    monkeypatch.delenv("SONDER_ALLOW_REMOTE_OLLAMA", raising=False)
    monkeypatch.setattr(bootstrap_engine, "_load_bundle", lambda args: None)
    monkeypatch.setattr(
        bootstrap_engine,
        "ensure_python_deps",
        lambda *args, **kwargs: (True, "ok"),
    )
    monkeypatch.setattr(
        bootstrap_engine,
        "ensure_ollama_running",
        lambda *args, **kwargs: called.append(True) or (True, "ok"),
    )

    assert bootstrap_engine.main([]) == 4
    assert called == []


def test_ensure_ollama_running_splits_bind_and_client_environments(monkeypatch):
    # Under RET-05 local Ollama daemon startup is retired; ensure_ollama_running probes SI /v1/sonder/health and never spawns `ollama serve`.
    serves = []
    monkeypatch.setattr(
        bootstrap_engine.subprocess,
        "Popen",
        lambda command, **kwargs: serves.append(kwargs["env"]),
    )
    ok, message = bootstrap_engine.ensure_ollama_running(
        "ollama-test", env={"SONDER_INFERENCE_BASE_URL": "http://127.0.0.1:1"},
    )
    assert ok is False
    assert "sonder-infer" in message.lower() or "sonder inference" in message.lower()
    assert serves == []


def test_ensure_ollama_running_does_not_start_daemon_for_remote(monkeypatch):
    serves = []
    monkeypatch.setattr(
        bootstrap_engine.subprocess,
        "Popen",
        lambda *args, **kwargs: serves.append(1),
    )

    ok, message = bootstrap_engine.ensure_ollama_running(
        "ollama-test",
        env={
            "SONDER_INFERENCE_BASE_URL": "https://models.example.test:11437",
            "SONDER_ALLOW_REMOTE_INFERENCE": "1",
        },
    )

    assert ok is False
    assert "sonder-infer" in message.lower() or "sonder inference" in message.lower()
    assert serves == []


def test_bundle_dry_run_is_offline_and_uses_sealed_model(monkeypatch, capsys):
    bundle = SimpleNamespace(
        root=Path("bundle"),
        identity="windows-x86_64",
        base_models=(engine_bundle.BundleModel("sealed:model", Path("models/manifest"), 0),),
    )
    monkeypatch.setattr(bootstrap_engine, "_load_bundle", lambda args: bundle)
    monkeypatch.setattr(bootstrap_engine, "total_ram_gb", lambda: 16)
    assert bootstrap_engine.main(["--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "selected model: sealed:model" in output
    assert "network policy: offline" in output


def test_a_present_bundle_does_not_forbid_dependency_repair(monkeypatch, tmp_path):
    """A bundle supplies models offline; it must not veto repairing the runtime.

    `offline = args.offline or bundle is not None` was passed straight to
    `ensure_python_deps`, so a sealed runtime that could no longer import the
    MCP server API -- exactly what a source update past the runtime pin
    produces -- could not be repaired by pip. The engine failed at startup and
    this bootstrap exited 3 naming no remedy. Only an explicit `--offline` may
    forbid pip now; a healthy bundle never reaches pip anyway, because the
    compatibility probe short-circuits first.
    """
    seen = {}
    bundle = SimpleNamespace(
        root=tmp_path,
        python_executable=tmp_path / "python.exe",
        ollama_executable=tmp_path / "ollama.exe",
        model_store=tmp_path / "models",
        base_models=(
            SimpleNamespace(
                name="qwen2.5-coder:1.5b",
                min_ram_gb=2.0,
                manifest=tmp_path / "models" / "base.json",
            ),
        ),
        embedding_model=SimpleNamespace(name="nomic-embed-text:latest"),
        runtime_contract="0" * 64,
        identity="windows-x86_64",
    )
    monkeypatch.setattr(bootstrap_engine, "_load_bundle", lambda args: bundle)
    monkeypatch.setattr(bootstrap_engine, "total_ram_gb", lambda: 32)
    monkeypatch.setattr(
        engine_bundle, "install_model_store",
        lambda _bundle: (tmp_path / "models", 0, 0),
    )
    monkeypatch.setattr(engine_bundle, "runtime_environment", lambda *a, **k: {})

    def fake_deps(python_executable, *, offline, env, contract_mismatch=False):
        seen["offline"] = offline
        seen["contract_mismatch"] = contract_mismatch
        return False, "missing"

    monkeypatch.setattr(bootstrap_engine, "ensure_python_deps", fake_deps)

    assert bootstrap_engine.main([]) == 3
    assert seen["offline"] is False, (
        "a present bundle still forbids pip, so a stale sealed runtime has no "
        "repair path"
    )

    seen.clear()
    assert bootstrap_engine.main(["--offline"]) == 3
    assert seen["offline"] is True, "an explicit --offline must still forbid pip"


def test_a_mismatched_contract_forces_a_reinstall(monkeypatch):
    """Detecting drift and then not acting on it is the same as not detecting it.

    The import probe proves only that `MCPServer` and `ToolManager` resolve. A
    bundle whose drift is a changed `cryptography` pin passes that probe, so
    reporting the fingerprint mismatch and returning success left the runtime
    on a dependency set the checkout explicitly says it does not support.
    """
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        # The probe succeeds: the MCP API is importable. Only the pinned
        # versions differ, which this probe cannot see.
        return SimpleNamespace(returncode=0, stdout="MCPServer\n", stderr="")

    monkeypatch.setattr(bootstrap_engine.subprocess, "run", fake_run)

    ok, message = bootstrap_engine.ensure_python_deps(
        "python-test", contract_mismatch=False,
    )
    assert ok is True and "already available" in message
    assert not any("pip" in part for command in calls for part in command), (
        "a satisfied contract must not reinstall"
    )

    calls.clear()
    ok, message = bootstrap_engine.ensure_python_deps(
        "python-test", contract_mismatch=True,
    )
    assert ok is True, message
    assert any("pip" in part for command in calls for part in command), (
        "a mismatched contract passed the import probe and was never repaired"
    )


def test_a_mismatched_contract_fails_explicitly_when_offline(monkeypatch):
    """Offline cannot repair it, so it must say so rather than proceed."""
    monkeypatch.setattr(
        bootstrap_engine.subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=0, stdout="MCPServer\n", stderr=""
        ),
    )

    ok, message = bootstrap_engine.ensure_python_deps(
        "python-test", offline=True, contract_mismatch=True,
    )
    assert ok is False
    assert "different" in message and bootstrap_engine.RUNTIME_REQUIREMENTS_NAME in message


def _pin_drift_run(calls, pin_rc):
    def fake_run(command, **kwargs):
        calls.append(command)
        is_pin_probe = len(command) == 3 and "pin mismatch" in command[2]
        rc = pin_rc if is_pin_probe else 0
        return SimpleNamespace(returncode=rc, stdout="pin mismatch: x", stderr="")

    return fake_run


def test_importable_mcp_with_drifted_pins_is_repaired_not_skipped(monkeypatch, tmp_path):
    """The MCPServer import probe passes for any mcp 2.x, so a different
    cryptography (or mcp 2.1) used to be reported as already satisfied."""
    (tmp_path / bootstrap_engine.RUNTIME_REQUIREMENTS_NAME).write_text(
        "mcp==2.2.0\ncryptography==50.0.0\n", encoding="utf-8"
    )
    monkeypatch.setattr(bootstrap_engine, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(bootstrap_engine.subprocess, "run", _pin_drift_run(calls, 1))

    ok, message = bootstrap_engine.ensure_python_deps("python-test")
    assert any("pip" in part for command in calls for part in command), (
        "drifted pins passed the import probe and were never repaired: " + message
    )

    calls.clear()
    ok, message = bootstrap_engine.ensure_python_deps("python-test", offline=True)
    assert ok is False
    assert "pin mismatch" in message

    calls.clear()
    monkeypatch.setattr(bootstrap_engine.subprocess, "run", _pin_drift_run(calls, 0))
    ok, message = bootstrap_engine.ensure_python_deps("python-test")
    assert ok is True and "already available" in message


def test_runtime_pins_apply_platform_markers(tmp_path):
    path = tmp_path / "req.txt"
    path.write_text(
        "# c\nmcp==2.2.0\ncryptography==50.0.0  # x\n"
        'pywin32==312; sys_platform == "win32"\n'
        'nonsuch==1; sys_platform == "plan9"\n',
        encoding="utf-8",
    )
    pins = bootstrap_engine._runtime_pins(path)
    assert pins["mcp"] == "2.2.0" and pins["cryptography"] == "50.0.0"
    assert "nonsuch" not in pins
    assert ("pywin32" in pins) == (bootstrap_engine.sys.platform == "win32")


def test_a_sealed_bundle_runtime_is_never_repaired_in_place(monkeypatch, tmp_path):
    """Review G03: pip into the bundled Python breaks the bundle's exact seal.

    A contract mismatch (or pin drift) used to run ``<bundled python> -m pip
    install`` into the bundle's own site-packages. pip rewrites sealed files,
    adds dist-info and compiles bytecode, so every launcher then refused the
    bundle with exit 4 and nothing said why. The repair must be refused with a
    rebuild instruction, and the bundle must still verify afterwards.
    """
    from tests.test_engine_bundle import make_bundle

    requirements = tmp_path / bootstrap_engine.RUNTIME_REQUIREMENTS_NAME
    requirements.write_text("mcp==2.0.0\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_engine, "ROOT", tmp_path)
    bundle = engine_bundle.load_engine_bundle(make_bundle(tmp_path / "bundle"))
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="MCPServer\n", stderr="")

    monkeypatch.setattr(bootstrap_engine.subprocess, "run", fake_run)

    for offline in (False, True):
        calls.clear()
        ok, message = bootstrap_engine.ensure_python_deps(
            bundle.python_executable, offline=offline, contract_mismatch=True,
        )
        assert ok is False
        assert "Rebuild the bundle" in message and "assemble_engine_bundle.py" in message
        assert str(bundle.root) in message
        assert not any("pip" in part for command in calls for part in command), (
            "pip ran against the sealed bundle's interpreter"
        )

    engine_bundle.load_engine_bundle(bundle.root, verify_hashes=True)

    # An interpreter outside any bundle is still repaired as before.
    calls.clear()
    ok, message = bootstrap_engine.ensure_python_deps(
        str(tmp_path / "venv" / "python"), contract_mismatch=True,
    )
    assert ok is True, message
    assert any("pip" in part for command in calls for part in command)
