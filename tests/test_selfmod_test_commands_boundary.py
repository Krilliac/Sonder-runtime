"""Boundary tests for WP1 selfmod_test_commands migration."""
import server
from sonder_runtime.domain.automation import selfmod_test_commands


def test_root_helper_is_identity_preserving_alias():
    assert server._selfmod_test_commands is selfmod_test_commands.selfmod_test_commands


def test_basic_syntax_command_for_python_files(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "foo.py").write_text("x = 1")
    run = {
        "workspace_path": str(workspace),
        "files": ["foo.py"],
        "maintenance_authorized": False,
    }
    commands = selfmod_test_commands.selfmod_test_commands(run, [])
    names = [name for name, _ in commands]
    assert "syntax" in names
    assert "targeted" in names
    assert "regression" in names
    assert "security" not in names


def test_maintenance_authorized_adds_security_command():
    run = {
        "workspace_path": "/tmp/fake",
        "files": ["a.py"],
        "maintenance_authorized": True,
    }
    commands = selfmod_test_commands.selfmod_test_commands(run, ["echo test", "echo sec"])
    names = [name for name, _ in commands]
    assert "security" in names


def test_empty_file_list_refuses():
    run = {
        "workspace_path": "/tmp/fake",
        "files": [],
        "maintenance_authorized": False,
    }
    commands = selfmod_test_commands.selfmod_test_commands(run, [])
    syntax_cmd = [cmd for name, cmd in commands if name == "syntax"][0]
    assert "refusal" in " ".join(syntax_cmd).lower() or "empty target" in " ".join(syntax_cmd).lower()


def _held_out_pytest_argv():
    import ast

    from scripts import nightly_selfmod

    tree = ast.parse(nightly_selfmod._HELD_OUT_RUNNER)
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            items = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            if "pytest" in items and "--rootdir" in items:
                return items
    raise AssertionError("held-out pytest command not found in the runner")


def test_low_integrity_pytest_commands_disable_the_cache_provider(monkeypatch):
    from scripts import nightly_selfmod

    monkeypatch.setattr(nightly_selfmod.subprocess, "run", lambda *a, **k: type(
        "Result", (), {"returncode": 1}
    )())
    regression = nightly_selfmod._regression_command("python", workers=1)
    held_out = _held_out_pytest_argv()
    for command in (regression, held_out):
        index = command.index("-p")
        assert command[index + 1] == "no:cacheprovider", command


def test_disallowed_explicit_test_commands_return_fail_closed_refusal():
    import subprocess
    import sys

    run = {
        "workspace_path": "/tmp/fake",
        "files": ["a.py"],
        "maintenance_authorized": True,
    }
    disallowed = (
        f"{sys.executable} -c \"raise SystemExit(1)\"",
        "python -m http.server 8000",
        "sh -c 'echo pwned'",
        "echo test",
        "pytest -p evil_plugin tests/test_a.py",
        "pytest -o addopts=-s tests/test_a.py",
        "pytest -c /tmp/evil.ini tests/test_a.py",
        "pytest --rootdir=/tmp tests/test_a.py",
        "pytest /tmp/test_evil.py",
        "pytest ../test_evil.py",
        "pytest tests/conftest.py",
        "pytest runtime/server.py",
    )
    for bad in disallowed:
        commands = dict(selfmod_test_commands.selfmod_test_commands(run, [bad, bad]))
        for kind in ("targeted", "security"):
            argv = commands[kind]
            assert argv[0] == sys.executable, (bad, kind, argv)
            assert argv[1] == "-c", (bad, kind, argv)
            assert "refused" in argv[2].lower(), (bad, kind, argv)
            proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=15)
            # Exit 125 fails both expect_failure=True (reproducer_before) and expect_failure=False.
            assert proc.returncode == 125, (bad, kind, proc.returncode, proc.stderr)


def test_allowed_pytest_explicit_test_commands_are_canonicalized():
    import sys

    run = {
        "workspace_path": "/tmp/fake",
        "files": ["a.py"],
        "maintenance_authorized": False,
    }
    cases = (
        (
            "python -m pytest -q tests/test_calc.py::test_add",
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests/test_calc.py::test_add"],
        ),
        (
            f"{sys.executable} -m pytest -q -p no:cacheprovider test_sample.py",
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_sample.py"],
        ),
        (
            "pytest -q -k 'add and not slow' --tb=short --maxfail=1 tests/unit",
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-k", "add and not slow", "--tb=short", "--maxfail=1", "tests/unit"],
        ),
    )
    for raw, expected in cases:
        commands = dict(selfmod_test_commands.selfmod_test_commands(run, [raw]))
        assert commands["targeted"] == expected


def test_selfmod_run_and_plan_refuse_arbitrary_tests_before_live_execution(monkeypatch, tmp_path):
    import sys
    import selfmod

    state = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(state))
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(state / "selfmod.db"))
    monkeypatch.setattr(server, "system_improvement_report", lambda: "measured sample defect")
    monkeypatch.setattr(selfmod, "operator_candidate_isolation", lambda **_kw: False)
    monkeypatch.setattr(
        server, "_agent_impl",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("editor must not run for invalid --tests")),
    )

    pwn = repo / "pwned.txt"
    payload = f"{sys.executable} -c \"import pathlib; pathlib.Path('pwned.txt').write_text('x'); raise SystemExit(1)\""

    plan_reply = server._selfmod_command(
        f"plan fix sample --files sample.py --tests {payload}",
        repository_root=repo,
    )
    assert plan_reply.startswith("refused /selfmod plan:"), plan_reply
    assert selfmod.list_runs(10) == []

    run_reply = server._selfmod_command(
        f"run fix sample --files sample.py --tests {payload}",
        repository_root=repo,
        operator_approved=True,
    )
    assert run_reply.startswith("refused /selfmod run:"), run_reply
    assert not pwn.exists()
    assert selfmod.list_runs(10) == []

    valid_plan = server._selfmod_command(
        "plan fix sample --files sample.py --tests python -m pytest -q tests/test_sample.py::test_ok",
        repository_root=repo,
    )
    assert "phase=proposed" in valid_plan, valid_plan

    # Direct _execute_selfmod_run defense-in-depth also refuses disallowed explicit_tests.
    run = selfmod.list_runs(1)[0]
    exec_reply = server._execute_selfmod_run(run["id"], [payload], operator_approved=True)
    assert exec_reply.startswith("refused /selfmod run:"), exec_reply
    assert not pwn.exists()


def test_plugin_and_target_scope_refusals():
    import pytest

    validate = selfmod_test_commands.validate_selfmod_test_command
    for bad in (
        "python -m pytest -p no:tests._hermetic_plugin -p no:cacheprovider tests",
        "python -m pytest -p no:tests._hermetic_plugin tests",
        "python -m pytest -pno:tests._hermetic_plugin tests",
        "python -m pytest -p some_plugin tests",
        "python -m pytest -p no:other tests",
        "python -m pytest games/forge/x/test_x.py",
        "python -m pytest runtime/sub/test_x.py",
    ):
        with pytest.raises(ValueError):
            validate(bad)


def test_plugin_and_target_scope_acceptances():
    import sys

    validate = selfmod_test_commands.validate_selfmod_test_command
    assert validate("python -m pytest -p no:cacheprovider test_sample.py") == [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "test_sample.py",
    ]
    assert validate("python -m pytest -pno:cacheprovider tests/test_a.py") == [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests/test_a.py",
    ]
    assert validate("python -m pytest -q tests/unit/test_a.py") == [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests/unit/test_a.py",
    ]
