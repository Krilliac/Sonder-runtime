import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import selfmod
import selfmod_recover


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    state = tmp_path / "state"
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(state))
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(state / "selfmod.db"))
    monkeypatch.delenv("SONDER_SELFMOD_ACTIVE", raising=False)
    return tmp_path


def repository(tmp_path, *, use_git=True):
    root = tmp_path / ("repo-git" if use_git else "repo-snapshot")
    root.mkdir(parents=True)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
    )
    if use_git and shutil.which("git"):
        git(root, "init", "--initial-branch=main")
        git(root, "config", "user.email", "selfmod@test.invalid")
        git(root, "config", "user.name", "Selfmod Test")
        git(root, "add", ".")
        git(root, "commit", "-m", "initial")
    return root


def plan(root, files=("calc.py",), risk="low", maintenance=False):
    return selfmod.create_plan(
        "fix deterministic addition defect", root,
        problem="add subtracts instead of adding",
        evidence=["tests/test_calc.py::test_add fails with -1 instead of 5"],
        files=list(files),
        criteria=["reproducing test passes", "regression suite passes"],
        risk=risk,
        expected_benefit="correct arithmetic",
        rollback_plan="restore exact hashes",
        maintenance_authorized=maintenance,
    )


def prepare(run):
    selfmod.create_backup(run["id"])
    return selfmod.prepare_workspace(run["id"])


def validate(run_id, targeted=None):
    reproducer = targeted or [sys.executable, "-m", "pytest", "-q", "tests/test_calc.py"]
    selfmod.record_reproducer_before(run_id, reproducer)
    selfmod.begin_testing(run_id)
    commands = {
        "syntax": [sys.executable, "-m", "py_compile", "calc.py"],
        "targeted": reproducer,
        "regression": [sys.executable, "-m", "pytest", "-q"],
        "smoke": [sys.executable, "-c", "from calc import add; assert add(1,2)==3"],
    }
    return [selfmod.record_test(run_id, kind, command) for kind, command in commands.items()]


def reviewed(root, files=("calc.py",), mode="propose"):
    selfmod.set_mode(mode)
    run = prepare(plan(root, files))
    changes = {"calc.py": "def add(a, b):\n    return a + b\n"}
    if "tests/test_new.py" in files:
        changes["tests/test_new.py"] = "from calc import add\n\ndef test_new(): assert add(4, 5) == 9\n"
    selfmod.apply_candidate_changes(run["id"], changes)
    assert all(row["passed"] for row in validate(run["id"]))
    return selfmod.review(run["id"])


def hashes(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and "__pycache__" not in path.parts
        and ".pytest_cache" not in path.parts
    }


def test_backup_creation_and_hash_verification(isolated):
    root = repository(isolated)
    run = plan(root)
    backed = selfmod.create_backup(run["id"])
    manifest = selfmod.verify_backup(run["id"])
    record = manifest["files"][0]
    assert backed["phase"] == "backed_up"
    assert Path(backed["backup_manifest"]).is_file()
    assert record["sha256_before"] == record["sha256_backup"] == hashlib.sha256((root / "calc.py").read_bytes()).hexdigest()
    assert Path(record["backup_path"]).resolve().is_relative_to(selfmod.backups_root().resolve())


@pytest.mark.parametrize("configured_home", [False, True])
def test_rollback_probe_preserves_only_resolved_selfmod_state(isolated, monkeypatch, configured_home):
    if configured_home:
        selfmod.sonder_paths.configure_home(isolated / "configured-home")
    # Keep the ledger separate from the state home to catch fallback to the
    # default DB, and use relative paths to exercise the child's different cwd.
    monkeypatch.chdir(isolated)
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(isolated / "relative-state"))
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(isolated / "ledger/custom.db"))
    monkeypatch.setenv("SONDER_API_KEY", "must-not-reach-probe")
    monkeypatch.setenv("SONDER_SELFMOD_ACTIVE", "must-not-reach-probe")
    root = repository(isolated, use_git=False)
    original = hashes(root)
    run = plan(root)
    selfmod.create_backup(run["id"])
    selfmod._record_deployed_files(run["id"], root, ["calc.py"])
    monkeypatch.setenv("SONDER_SELFMOD_HOME", "relative-state")
    monkeypatch.setenv("SONDER_SELFMOD_DB", "ledger/custom.db")
    command = selfmod.rollback_probe_command(run["id"])
    command[-1] += (
        "; import os; assert {key for key in os.environ if key.startswith('SONDER_')} "
        "== {'SONDER_SELFMOD_HOME', 'SONDER_SELFMOD_DB'}"
    )

    code, output, _duration = selfmod._run(command, root)

    assert code == 0, output
    assert "SELFMOD-ROLLBACK-RECEIPT" in output
    assert hashes(root) == original
    assert selfmod.get_run(run["id"])["phase"] == "backed_up"


def test_observe_mode_cannot_enter_editing_lifecycle(isolated):
    root = repository(isolated, use_git=False)
    selfmod.set_mode("observe")
    run = plan(root)
    assert run["phase"] == "observed"
    with pytest.raises(RuntimeError, match="proposed"):
        selfmod.create_backup(run["id"])


def test_rollback_probe_construction_failure_returns_failed_verification(monkeypatch):
    def unavailable_probe(run_id):
        raise OSError("state root unavailable")

    monkeypatch.setattr(selfmod, "rollback_probe_command", unavailable_probe)

    ok, detail, probe, code, output, duration = selfmod._verify_deployed_rollback(
        "selfmod-probe-failure", Path("unused-probe-root"), 30,
    )

    assert ok is False
    assert "OSError" in detail and "state root unavailable" in detail
    assert probe == []
    assert code == 1
    assert output == "state root unavailable"
    assert duration == 0


def test_existing_new_and_deleted_files_restore_atomically(isolated):
    root = repository(isolated, use_git=False)
    original = hashes(root)
    run = prepare(plan(root, files=("calc.py", "new.py", "tests/test_calc.py")))
    selfmod.apply_candidate_changes(run["id"], {
        "calc.py": "broken\n", "new.py": "created\n", "tests/test_calc.py": None,
    })
    selfmod.begin_testing(run["id"])
    selfmod.reject(run["id"], "fixture rejection")
    assert hashes(root) == original
    assert not (root / "new.py").exists()
    assert (root / "tests/test_calc.py").is_file()


def test_candidate_rejection_recovers_unexpected_live_source_change(isolated):
    root = repository(isolated, use_git=False)
    original = (root / "calc.py").read_bytes()
    run = prepare(plan(root))

    # Defense in depth for a broken editing integration: rejection must not
    # retain an accidental write to a backed-up live path.
    (root / "calc.py").write_text("accidental live edit\n", encoding="utf-8")
    restored = selfmod.reject(run["id"], "fixture isolation breach")

    assert restored["phase"] == "restored"
    assert (root / "calc.py").read_bytes() == original
    assert any(
        event["kind"] == "live_source_recovery"
        for event in selfmod.events(run["id"])
    )


def test_corrupted_backup_fails_closed(isolated):
    root = repository(isolated, use_git=False)
    run = plan(root)
    selfmod.create_backup(run["id"])
    manifest = json.loads(Path(selfmod.get_run(run["id"])["backup_manifest"]).read_text())
    backup = Path(manifest["files"][0]["backup_path"])
    if os.name != "nt":
        os.chmod(backup, 0o600)
    backup.write_text("corrupt", encoding="utf-8")
    with pytest.raises(RuntimeError, match="backup verification failed"):
        selfmod.verify_backup(run["id"])


def test_partial_backup_failure_removes_incomplete_bundle(monkeypatch, isolated):
    root = repository(isolated, use_git=False)
    run = plan(root, files=("calc.py", "tests/test_calc.py"))
    real = selfmod.shutil.copy2
    calls = 0
    def fail_second(source, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk failure")
        return real(source, target)
    monkeypatch.setattr(selfmod.shutil, "copy2", fail_second)
    with pytest.raises(OSError, match="disk failure"):
        selfmod.create_backup(run["id"])
    assert not (selfmod.backups_root() / run["id"]).exists()
    assert selfmod.get_run(run["id"])["phase"] == "proposed"


def test_interrupted_editing_and_explicit_resume(isolated):
    root = repository(isolated, use_git=False)
    run = prepare(plan(root))
    selfmod.claim(run["id"], "dead-owner", lease_seconds=60)
    with selfmod._tx() as conn:
        conn.execute("UPDATE selfmod_runs SET owner_pid=?,owner_host=?,lease_until=? WHERE id=?", (99999999, selfmod.socket.gethostname(), time.time() - 1, run["id"]))
    assert selfmod.reconcile_interrupted() == 1
    assert selfmod.get_run(run["id"])["phase"] == "interrupted"
    assert selfmod.resume(run["id"])["phase"] == "editing"


def test_protected_paths_and_backup_policy_require_maintenance(isolated):
    root = repository(isolated, use_git=False)
    (root / "permission_rules.py").write_text("rules=[]\n")
    (root / "selfmod.py").write_text("unsafe=True\n")
    (root / "process_liveness.py").write_text("unsafe=True\n")
    (root / "tool_contract.py").write_text("unsafe=True\n")
    packaged_transport = root / "sonder_runtime" / "adapters" / "model_transport.py"
    packaged_transport.parent.mkdir(parents=True, exist_ok=True)
    packaged_transport.write_text("unsafe=True\n")
    (root / "ollama_endpoint.py").write_text("unsafe=True\n")
    for path in (
        "permission_rules.py", "selfmod.py", "process_liveness.py",
        "tool_contract.py",
        "sonder_runtime/adapters/model_transport.py",
        "ollama_endpoint.py",
    ):
        with pytest.raises(PermissionError, match="maintenance"):
            plan(root, files=(path,))
    approved = plan(root, files=("permission_rules.py",), risk="high", maintenance=True)
    assert approved["risk"] == "critical"
    assert approved["maintenance_authorized"]


def test_unrelated_candidate_change_is_rejected(isolated):
    root = repository(isolated)
    run = prepare(plan(root))
    (Path(run["workspace_path"]) / "unrelated.py").write_text("oops=1\n")
    with pytest.raises(RuntimeError, match="escaped approved scope"):
        selfmod.inspect_diff(run["id"])


def test_candidate_cannot_weaken_test_inventory(isolated):
    root = repository(isolated)
    run = prepare(plan(root, files=("calc.py", "tests/test_calc.py"), maintenance=True))
    selfmod.apply_candidate_changes(run["id"], {
        "calc.py": "def add(a,b): return a+b\n", "tests/test_calc.py": None,
    })
    validate(run["id"], targeted=[sys.executable, "-c", "assert True"])
    reviewed_run = selfmod.review(run["id"])
    assert reviewed_run["phase"] == "restored"
    assert "inventory was weakened" in reviewed_run["last_error"]
    assert (root / "tests/test_calc.py").is_file()


def test_candidate_cannot_rewrite_existing_test_to_pass(isolated):
    root = repository(isolated)
    run = prepare(plan(root, files=("calc.py", "tests/test_calc.py"), maintenance=True))
    selfmod.apply_candidate_changes(run["id"], {
        "calc.py": "def add(a,b): return a+b\n",
        "tests/test_calc.py": "def test_fake(): assert True\n",
    })
    selfmod.record_reproducer_before(run["id"], [sys.executable, "-c", "raise SystemExit(1)"])
    selfmod.begin_testing(run["id"])
    for kind in ("syntax", "targeted", "regression", "smoke", "security"):
        selfmod.record_test(run["id"], kind, [sys.executable, "-c", "assert True"])
    result = selfmod.review(run["id"])
    assert result["phase"] == "restored"
    assert "pre-existing required tests were modified" in result["last_error"]


def test_explicit_approval_and_auto_low_risk(isolated, monkeypatch):
    root = repository(isolated)
    proposed = reviewed(root)
    assert proposed["phase"] == "reviewing" and proposed["approval_required"]
    assert selfmod.approve(proposed["id"], "user:test")["phase"] == "approved"

    # The host's low-integrity supervisor owns the attestation. This seam
    # proves the lifecycle wiring; Windows MIC itself is covered separately.
    from scripts import selfmod_low_integrity

    monkeypatch.setattr(selfmod_low_integrity, "run_isolated", lambda *_args, **_kwargs: {
        "exit_code": 0, "output": "isolated candidate gate", "passed": True,
        "job": {"integrity": "low"},
    })
    root2 = repository(isolated / "second")
    automatic = reviewed(root2, mode="auto-low-risk")
    assert automatic["phase"] == "reviewing"
    assert automatic["approved_by"] is None
    assert automatic["auto_evaluation_eligible"] is False
    with pytest.raises(PermissionError, match="qualified low-integrity"):
        selfmod.approve(automatic["id"], "host:auto-low-risk")
    assert selfmod.approve(automatic["id"], "user:test")["phase"] == "approved"


def test_host_graded_candidate_still_requires_human_approval(isolated, monkeypatch):
    from scripts import selfmod_low_integrity

    monkeypatch.setattr(selfmod_low_integrity, "run_isolated", lambda *_args, **_kwargs: {
        "exit_code": 0, "output": "candidate output", "passed": True,
        "job": {"integrity": "low"},
    })
    root = repository(isolated)
    selfmod.set_mode("auto-low-risk")
    run = prepare(plan(root))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a,b): return a+b\n"})
    assert all(row["passed"] for row in validate(run["id"]))
    probe = selfmod.record_test(
        run["id"], "host_probe", [sys.executable, "-c", "print(5)"],
        low_integrity=True,
    )
    assert selfmod.record_host_grade(
        run["id"], probe["test_id"], passed=True,
        detail="parent independently compared candidate output to 5",
    )["passed"]
    reviewed_run = selfmod.review(run["id"])
    assert reviewed_run["phase"] == "reviewing"
    assert reviewed_run["auto_evaluation_eligible"] is False
    with pytest.raises(PermissionError, match="qualified low-integrity"):
        selfmod.approve(run["id"], "host:auto-low-risk")
    assert selfmod.approve(run["id"], "user:test")["phase"] == "approved"


def test_candidate_cannot_invent_host_grade_with_record_test(isolated):
    root = repository(isolated, use_git=False)
    run = prepare(plan(root))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a,b): return a+b\n"})
    selfmod.begin_testing(run["id"])
    with pytest.raises(PermissionError, match="host grade"):
        selfmod.record_test(run["id"], "host_grade", [sys.executable, "-c", "pass"])


def test_legacy_medium_results_cannot_auto_approve_with_forged_output(isolated):
    root = repository(isolated)
    selfmod.set_mode("propose")
    run = prepare(plan(root))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a,b): return a+b\n"})
    assert all(row["passed"] for row in validate(run["id"]))

    # Simulate a pre-migration auto-low-risk run after candidate code has
    # printed an apparently valid low-integrity report to untrusted stdout.
    with selfmod._tx() as conn:
        conn.execute("UPDATE selfmod_runs SET mode='auto-low-risk', approval_required=0 WHERE id=?", (run["id"],))
        conn.execute("UPDATE selfmod_tests SET output=? WHERE run_id=? AND kind!='reproducer_before'",
                     ('SELFMOD ISOLATION: {"integrity": "low"}', run["id"]))

    reviewed_run = selfmod.review(run["id"])
    assert reviewed_run["phase"] == "reviewing"
    assert reviewed_run["auto_evaluation_eligible"] is False
    with pytest.raises(PermissionError, match="qualified low-integrity"):
        selfmod.approve(run["id"], "host:auto-low-risk")
    assert selfmod.approve(run["id"], "user:test")["phase"] == "approved"


def test_testing_drops_old_candidate_bytecode_before_binding_source(isolated):
    root = repository(isolated, use_git=False)
    run = prepare(plan(root))
    workspace = Path(run["workspace_path"])
    original = workspace / "calc.py"
    # Write the stale bytecode explicitly. A plain `import calc` writes
    # nothing when the inherited environment sets PYTHONDONTWRITEBYTECODE
    # (agent shells do), and the test then failed in its setup with
    # StopIteration rather than on the behaviour it guards.
    subprocess.run(
        [sys.executable, "-c", "import py_compile; py_compile.compile('calc.py', doraise=True)"],
        cwd=workspace, check=True,
    )
    cache = next((workspace / "__pycache__").glob("calc*.pyc"))
    timestamp = original.stat().st_mtime_ns
    selfmod.apply_candidate_changes(run["id"], {
        "calc.py": "def add(a, b):\n    return a + b\n",
    })
    os.utime(original, ns=(timestamp, timestamp))

    selfmod.begin_testing(run["id"])
    assert not cache.exists()
    assert selfmod.record_test(
        run["id"], "targeted",
        [sys.executable, "-c", "import calc; assert calc.add(2,3) == 5"],
    )["passed"]


def test_unevaluated_candidate_blocks_direct_host_approval(isolated, monkeypatch):
    from scripts import selfmod_low_integrity

    monkeypatch.setattr(selfmod_low_integrity, "run_isolated", lambda *_args, **_kwargs: {
        "exit_code": 0, "output": "isolated candidate gate", "passed": True,
        "job": {"integrity": "low"},
    })
    root = repository(isolated)
    selfmod.set_mode("auto-low-risk")
    run = prepare(plan(root))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a,b): return a+b\n"})
    assert all(row["passed"] for row in validate(run["id"]))

    reviewed_run = selfmod.review(run["id"], unevaluated=("requires_medium_integrity",))
    assert reviewed_run["phase"] == "reviewing"
    assert reviewed_run["auto_evaluation_eligible"] is False
    with pytest.raises(PermissionError, match="qualified low-integrity"):
        selfmod.approve(run["id"], "host:auto-low-risk")


def test_high_risk_never_auto_approves(isolated):
    root = repository(isolated)
    selfmod.set_mode("auto-low-risk")
    run = selfmod.create_plan(
        "network behavior change", root, evidence=["measured timeout"], files=["calc.py"],
        criteria=["test passes"], risk="high",
    )
    prepare(run)
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a,b): return a+b\n"})
    validate(run["id"])
    result = selfmod.review(run["id"])
    assert result["phase"] == "reviewing" and result["approval_required"]
    with pytest.raises(PermissionError, match="explicit user"):
        selfmod.approve(run["id"], "host:auto-low-risk")


def test_concurrent_deployment_lock_and_stale_owner(isolated):
    root = repository(isolated, use_git=False)
    run = plan(root)
    with selfmod.deployment_lock(run["id"], "owner-one"):
        with pytest.raises(RuntimeError, match="another deployment"):
            with selfmod.deployment_lock(run["id"], "owner-two"):
                pass
    with selfmod._tx() as conn:
        conn.execute("UPDATE selfmod_deployment_lock SET owner_id='dead',owner_pid=99999999,owner_host=?,lease_until=?,run_id=? WHERE id=1", (selfmod.socket.gethostname(), time.time() + 100, run["id"]))
    with selfmod.deployment_lock(run["id"], "reclaimer"):
        pass


def test_expired_lease_does_not_steal_from_live_local_owner(isolated):
    root = repository(isolated, use_git=False)
    run = plan(root)
    with selfmod._tx() as conn:
        conn.execute(
            "UPDATE selfmod_deployment_lock SET owner_id='live',owner_pid=?,owner_host=?,lease_until=?,run_id=? WHERE id=1",
            (os.getpid(), selfmod.socket.gethostname(), time.time() - 10, run["id"]),
        )
    with pytest.raises(RuntimeError, match="another deployment"):
        with selfmod.deployment_lock(run["id"], "thief"):
            pass


@pytest.mark.parametrize("use_git", [False, True])
def test_deploy_health_failure_automatically_restores(monkeypatch, isolated, use_git):
    root = repository(isolated, use_git=use_git)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = (root / "calc.py").read_bytes()
    with pytest.raises(RuntimeError, match="automatic rollback"):
        selfmod.deploy(run["id"], health_command=[sys.executable, "-c", "raise SystemExit(9)"], commit=use_git)
    assert (root / "calc.py").read_bytes() == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


@pytest.mark.parametrize("use_git", [False, True])
def test_deploy_health_command_that_cannot_start_rolls_back(isolated, use_git):
    root = repository(isolated, use_git=use_git)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = hashes(root)
    missing = str(isolated / "no-such-health-binary")
    with pytest.raises(OSError):
        selfmod.deploy(run["id"], health_command=[missing], commit=use_git)
    assert hashes(root) == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_failure_after_deployed_transition_rolls_back(monkeypatch, isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = hashes(root)

    def probe_crash(*args, **kwargs):
        raise OSError("rollback probe could not start")

    monkeypatch.setattr(selfmod, "_verify_deployed_rollback", probe_crash)
    with pytest.raises(OSError, match="rollback probe could not start"):
        selfmod.deploy(run["id"], commit=False)
    assert hashes(root) == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_failed_deploy_commit_leaves_nothing_staged(monkeypatch, isolated):
    root = repository(isolated, use_git=True)
    starting_commit = git(root, "rev-parse", "HEAD").stdout.strip()
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    real_git = selfmod._git

    def rejecting_commit(repo_root, *args, **kwargs):
        if args and args[0] == "commit" and Path(repo_root) == root:
            return 1, "pre-commit hook rejected the change"
        return real_git(repo_root, *args, **kwargs)

    monkeypatch.setattr(selfmod, "_git", rejecting_commit)
    with pytest.raises(RuntimeError, match="could not stage or commit"):
        selfmod.deploy(run["id"], commit=True)
    assert selfmod.get_run(run["id"])["phase"] == "restored"
    assert git(root, "rev-parse", "HEAD").stdout.strip() == starting_commit
    assert git(root, "diff", "--cached", "--name-only").stdout == ""
    assert git(root, "status", "--porcelain", "--untracked-files=no").stdout == ""


def test_cancel_refuses_rollback_requested_run(isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    with selfmod._tx() as conn:
        conn.execute("UPDATE selfmod_runs SET phase='rollback_requested' WHERE id=?", (run["id"],))
    with pytest.raises(RuntimeError, match="cannot be cancelled"):
        selfmod.cancel(run["id"])
    assert selfmod.get_run(run["id"])["phase"] == "rollback_requested"
    assert selfmod.restore(run["id"])["phase"] == "restored"


def test_cancel_refuses_approved_run_named_by_deployment_lock(isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    with selfmod._tx() as conn:
        conn.execute(
            "UPDATE selfmod_deployment_lock SET owner_id='crashed',owner_pid=99999999,owner_host=?,lease_until=?,run_id=? WHERE id=1",
            (selfmod.socket.gethostname(), time.time() - 1, run["id"]),
        )
    with pytest.raises(RuntimeError, match="deployment lock"):
        selfmod.cancel(run["id"])
    assert selfmod.get_run(run["id"])["phase"] == "approved"
    assert selfmod.reconcile_stale_deployment() == 1
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_cancel_still_closes_an_approved_run_that_never_deployed(isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    assert selfmod.cancel(run["id"])["phase"] == "cancelled"


def test_deploy_rechecks_phase_after_taking_the_lock(monkeypatch, isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = hashes(root)
    real_lock = selfmod.deployment_lock

    def cancel_then_lock(run_id, owner_id=None):
        selfmod.cancel(run_id)
        return real_lock(run_id, owner_id)

    monkeypatch.setattr(selfmod, "deployment_lock", cancel_then_lock)
    with pytest.raises(selfmod.SelfmodStageNotApplied, match="approved phase"):
        selfmod.deploy(run["id"], commit=False)
    assert hashes(root) == original
    assert selfmod.get_run(run["id"])["phase"] == "cancelled"


def test_interrupted_singlefile_deployment_restores_original_bytes(monkeypatch, isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = hashes(root)
    real = selfmod._atomic_copy
    failed = False
    def fail_candidate(source, target, mode=None):
        nonlocal failed
        if "workspaces" in str(source) and not failed and str(target).endswith("calc.py"):
            failed = True
            raise OSError("interrupted deploy")
        return real(source, target, mode)
    monkeypatch.setattr(selfmod, "_atomic_copy", fail_candidate)
    with pytest.raises(OSError, match="interrupted deploy"):
        selfmod.deploy(run["id"], commit=False)
    assert hashes(root) == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_crashed_deployment_owner_is_reconciled_and_restored(isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = (root / "calc.py").read_bytes()
    (root / "calc.py").write_text("partially deployed\n", encoding="utf-8")
    with selfmod._tx() as conn:
        conn.execute(
            "UPDATE selfmod_deployment_lock SET owner_id='crashed',owner_pid=99999999,owner_host=?,lease_until=?,run_id=? WHERE id=1",
            (selfmod.socket.gethostname(), time.time() - 1, run["id"]),
        )
    assert selfmod.reconcile_stale_deployment() == 1
    assert (root / "calc.py").read_bytes() == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_crash_during_rollback_requested_retries_exact_restore(isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    original = (root / "calc.py").read_bytes()
    (root / "calc.py").write_text("partially restored garbage\n", encoding="utf-8")
    with selfmod._tx() as conn:
        conn.execute(
            "UPDATE selfmod_runs SET phase='rollback_requested' WHERE id=?",
            (run["id"],),
        )
        conn.execute(
            "UPDATE selfmod_deployment_lock SET owner_id='crashed',owner_pid=99999999,owner_host=?,lease_until=?,run_id=? WHERE id=1",
            (selfmod.socket.gethostname(), time.time() - 1, run["id"]),
        )

    assert selfmod.reconcile_stale_deployment() == 1
    assert (root / "calc.py").read_bytes() == original
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_git_commit_is_recovered_when_later_deploy_metadata_fails(monkeypatch, isolated):
    root = repository(isolated, use_git=True)
    starting_commit = git(root, "rev-parse", "HEAD").stdout.strip()
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    monkeypatch.setattr(
        selfmod,
        "_record_deployed_files",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("ledger failure")),
    )

    with pytest.raises(OSError, match="ledger failure"):
        selfmod.deploy(run["id"], commit=True)

    assert selfmod.get_run(run["id"])["phase"] == "restored"
    assert git(root, "status", "--porcelain", "--untracked-files=no").stdout == ""
    assert git(root, "rev-parse", "HEAD").stdout.strip() != starting_commit
    assert (root / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_stale_recovery_holds_global_lock_until_restore_finishes(monkeypatch, isolated):
    root = repository(isolated, use_git=False)
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    with selfmod._tx() as conn:
        conn.execute(
            "UPDATE selfmod_deployment_lock SET owner_id='crashed',owner_pid=99999999,owner_host=?,lease_until=?,run_id=? WHERE id=1",
            (selfmod.socket.gethostname(), time.time() - 1, run["id"]),
        )
    real_restore = selfmod.restore
    observed = {"blocked": False}

    def restore_while_probing(run_id):
        with pytest.raises(RuntimeError, match="another deployment"):
            with selfmod.deployment_lock(run_id, "competing-deployer"):
                pass
        observed["blocked"] = True
        return real_restore(run_id)

    monkeypatch.setattr(selfmod, "restore", restore_while_probing)
    assert selfmod.reconcile_stale_deployment() == 1
    assert observed["blocked"]
    assert selfmod.get_run(run["id"])["phase"] == "restored"


def test_dirty_git_worktree_preserved_and_conflicts_detected(isolated):
    root = repository(isolated)
    (root / "user.txt").write_text("user work\n")
    run = reviewed(root)
    selfmod.approve(run["id"], "user:test")
    deployed = selfmod.deploy(run["id"], health_command=[sys.executable, "-c", "from calc import add; assert add(2,3)==5"])
    assert deployed["phase"] == "deployed"
    assert (root / "user.txt").read_text() == "user work\n"
    assert deployed["deployed_commit"] in (None, "")

    root2 = repository(isolated / "conflict")
    other = reviewed(root2)
    selfmod.approve(other["id"], "user:test")
    (root2 / "user-change.txt").write_text("changed after planning\n")
    with pytest.raises(RuntimeError, match="source tree changed"):
        selfmod.deploy(other["id"], commit=False)


def test_dirty_declared_file_is_never_overwritten(isolated):
    root = repository(isolated)
    (root / "calc.py").write_text("user owned change\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="user-owned Git changes"):
        plan(root)
    assert (root / "calc.py").read_text() == "user owned change\n"


def test_retention_never_deletes_newest_valid_rollback(isolated):
    root = repository(isolated, use_git=False)
    first = plan(root)
    selfmod.create_backup(first["id"])
    time.sleep(0.02)
    second = plan(root)
    selfmod.create_backup(second["id"])
    # An in-progress run's bundle is protected (see the test below); finish
    # the first run so only the newest-valid guard keeps the second.
    selfmod.cancel(first["id"])
    old = selfmod._backup_dir(first["id"])
    os.utime(old, (1, 1))
    removed = selfmod.prune_backups(retention_days=1, retention_bytes=1)
    assert first["id"] in removed
    assert selfmod._backup_dir(second["id"]).exists()


@pytest.mark.parametrize("phase", ["deployed", "backed_up", "interrupted", "rollback_requested"])
def test_retention_keeps_bundles_of_unfinished_or_deployed_runs(isolated, phase):
    root = repository(isolated, use_git=False)
    first = plan(root)
    selfmod.create_backup(first["id"])
    time.sleep(0.02)
    second = plan(root)
    selfmod.create_backup(second["id"])
    with selfmod._tx() as conn:
        conn.execute("UPDATE selfmod_runs SET phase=? WHERE id=?", (phase, first["id"]))
    os.utime(selfmod._backup_dir(first["id"]), (1, 1))
    removed = selfmod.prune_backups(retention_days=1, retention_bytes=1)
    assert first["id"] not in removed
    assert selfmod.verify_backup(first["id"])


def test_recursive_self_improvement_rejected(monkeypatch, isolated):
    monkeypatch.setenv("SONDER_SELFMOD_ACTIVE", "1")
    with pytest.raises(RuntimeError, match="recursive"):
        selfmod.recursive_guard()


def test_emergency_recovery_does_not_import_application(isolated):
    root = repository(isolated, use_git=False)
    run = plan(root)
    backed = selfmod.create_backup(run["id"])
    original = (root / "calc.py").read_bytes()
    (root / "calc.py").write_text("destroyed\n")
    restored = selfmod_recover.restore(backed["backup_manifest"])
    assert restored == root
    assert (root / "calc.py").read_bytes() == original


def test_emergency_recovery_preflights_every_backup_before_mutating(isolated):
    root = repository(isolated, use_git=False)
    original_calc = (root / "calc.py").read_bytes()
    original_test = (root / "tests/test_calc.py").read_bytes()
    run = plan(root, files=("calc.py", "tests/test_calc.py"))
    backed = selfmod.create_backup(run["id"])
    (root / "calc.py").write_bytes(b"changed calc\n")
    (root / "tests/test_calc.py").write_bytes(b"changed test\n")

    manifest = json.loads(Path(backed["backup_manifest"]).read_text(encoding="utf-8"))
    second_backup = Path(manifest["files"][1]["backup_path"])
    corrupted = bytearray(second_backup.read_bytes())
    corrupted[0] ^= 0x01
    # The production backup bundle is deliberately sealed read-only.  This
    # test is explicitly simulating tampering, so reopen only this fixture
    # member before writing the corrupt bytes.
    os.chmod(second_backup, 0o600)
    second_backup.write_bytes(corrupted)  # preserve size; digest is the failure

    with pytest.raises(RuntimeError, match="backup checksum failed"):
        selfmod_recover.restore(backed["backup_manifest"])

    # A later corrupt record must not leave an earlier record partially restored.
    assert (root / "calc.py").read_bytes() == b"changed calc\n"
    assert (root / "tests/test_calc.py").read_bytes() == b"changed test\n"
    assert original_calc != (root / "calc.py").read_bytes()
    assert original_test != (root / "tests/test_calc.py").read_bytes()


def test_end_to_end_edit_deploy_rollback_restores_every_hash(isolated):
    root = repository(isolated)
    original_hashes = hashes(root)
    run = reviewed(root)
    manifest = selfmod.verify_backup(run["id"])
    assert [record["path"] for record in manifest["files"]] == ["calc.py"]
    selfmod.approve(run["id"], "user:e2e")
    deployed = selfmod.deploy(
        run["id"], health_command=[sys.executable, "-c", "from calc import add; assert add(10,2)==12"]
    )
    assert deployed["phase"] == "deployed"
    assert subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=root).returncode == 0
    restored = selfmod.rollback(run["id"])
    assert restored["phase"] == "restored"
    restored_hashes = hashes(root)
    assert {path: restored_hashes[path] for path in original_hashes} == original_hashes
    assert not (root / "tests/test_new.py").exists()


def test_manual_rollback_preserves_post_deployment_user_edit(isolated):
    root = repository(isolated, use_git=False)
    run = prepare(plan(root))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a, b):\n    return a + b\n"})
    assert all(row["passed"] for row in validate(run["id"]))
    selfmod.review(run["id"])
    selfmod.approve(run["id"], "user:fixture")
    selfmod.deploy(run["id"], health_command=[sys.executable, "-c", "print('ok')"])
    user_bytes = b"# user changed this after deployment\n"
    (root / "calc.py").write_bytes(user_bytes)

    with pytest.raises(RuntimeError, match="rollback conflict"):
        selfmod.rollback(run["id"])

    assert (root / "calc.py").read_bytes() == user_bytes
    assert selfmod.get_run(run["id"])["phase"] == "deployed"


def test_manual_rollback_preserves_post_deployment_recreated_file(isolated):
    root = repository(isolated, use_git=False)
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "obsolete.txt").write_text("remove me\n", encoding="utf-8")
    run = selfmod.create_plan(
        "remove obsolete fixture", root,
        problem="obsolete.txt should not exist",
        evidence=["bounded fixture confirms obsolete.txt exists"],
        files=["obsolete.txt"], criteria=["obsolete file is absent"],
        risk="low", rollback_plan="restore exact hashes",
    )
    run = prepare(run)
    selfmod.apply_candidate_changes(run["id"], {"obsolete.txt": None})
    targeted = [
        sys.executable, "-c",
        "import pathlib; assert not pathlib.Path('obsolete.txt').exists()",
    ]
    selfmod.record_reproducer_before(run["id"], targeted)
    selfmod.begin_testing(run["id"])
    for kind, command in {
        "syntax": [sys.executable, "-c", "print('no syntax target')"],
        "targeted": targeted,
        "regression": [sys.executable, "-m", "pytest", "-q"],
        "smoke": [sys.executable, "-c", "from calc import add; assert add(1, 2) == 3"],
    }.items():
        assert selfmod.record_test(run["id"], kind, command)["passed"]
    selfmod.review(run["id"])
    selfmod.approve(run["id"], "user:fixture")
    selfmod.deploy(run["id"], health_command=[sys.executable, "-c", "print('ok')"])
    replacement = b"# user recreated this path\n"
    (root / "obsolete.txt").write_bytes(replacement)

    with pytest.raises(RuntimeError, match="rollback conflict"):
        selfmod.rollback(run["id"])

    assert (root / "obsolete.txt").read_bytes() == replacement


def test_status_counts_every_run_not_just_the_recent_window(isolated):
    """The counts were computed from list_runs(20) -- ORDER BY created_ts DESC
    LIMIT 20 -- and nothing ever deletes from selfmod_runs. So a run parked in
    `reviewing` or `approved`, exactly where one waits for a human, fell out of
    the count after 20 newer runs and the operator surface read `active: 0`.

    The asymmetry that marks it a bug: reconcile_interrupted and
    reconcile_stale_deployment already query every row. Only the human-facing
    number was windowed.
    """
    def _insert(conn, run_id, phase, created, manifest=None):
        conn.execute(
            "INSERT INTO selfmod_runs("
            "id, objective, problem, evidence_json, files_json, criteria_json,"
            "risk, expected_benefit, rollback_plan, repository_root, phase, mode,"
            "git_status_start, source_fingerprint, backup_manifest,"
            "created_ts, updated_ts, budgets_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, "objective", "problem", "[]", "[]", "[]", "medium",
             "benefit", "rollback", "/repo", phase, "propose", "", "fp",
             manifest, created, created, "{}"),
        )

    with selfmod._tx() as conn:
        # One old run awaiting a human, then 25 newer ones to bury it.
        _insert(conn, "parked", "reviewing", 1, manifest="manifest.json")
        for i in range(25):
            _insert(conn, "newer%02d" % i, "restored", 100 + i)

    # Assert through status_data first: it exists in both the old and new code,
    # so a regression fails on the COUNT rather than on a missing helper.
    data = selfmod.status_data()
    assert data["active"] == 1, "a parked run must not vanish behind newer ones"
    assert data["rollback_points"] == 1, "its backup manifest is still on disk"
    assert data["runs_shown"] == 20, "the LIST stays windowed"

    totals = selfmod.run_totals()
    assert totals["active"] == 1
    assert totals["total_runs"] == 26

    text = selfmod.format_status(data)
    assert "active: 1" in text
    # The window must be declared, or three visible rows read as all of them.
    assert "showing" in text and "of 26" in text


def test_workspaces_are_pruned_only_when_the_run_has_finished(isolated, tmp_path):
    """Backups were pruned on a retention policy from day one; workspaces never
    were, so they grew without bound -- 508 MB from five runs, roughly 100 MB of
    full source copy each. Rollback restores from the BACKUP, so a finished
    run's workspace holds no recovery path."""
    root = selfmod.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)

    def _insert(conn, run_id, phase):
        conn.execute(
            "INSERT INTO selfmod_runs("
            "id, objective, problem, evidence_json, files_json, criteria_json,"
            "risk, expected_benefit, rollback_plan, repository_root, phase, mode,"
            "git_status_start, source_fingerprint, created_ts, updated_ts, budgets_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, "o", "p", "[]", "[]", "[]", "medium", "b", "r", "/repo",
             phase, "propose", "", "fp", 1, 1, "{}"),
        )

    with selfmod._tx() as conn:
        _insert(conn, "selfmod-done", "restored")
        _insert(conn, "selfmod-live", "editing")

    old = time.time() - 90 * 86400
    for name in ("selfmod-done", "selfmod-live", "selfmod-unknown"):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "file.py").write_text("x", encoding="utf-8")
        os.utime(d, (old, old))

    removed = selfmod.prune_workspaces(retention_days=1)

    assert "selfmod-done" in removed, "a finished run's workspace is disposable"
    assert not (root / "selfmod-done").exists()
    # An in-flight run must never lose the tree it is editing.
    assert "selfmod-live" not in removed
    assert (root / "selfmod-live").exists()
    # An unknown id is left alone rather than assumed dead.
    assert "selfmod-unknown" not in removed
    assert (root / "selfmod-unknown").exists()


def test_recent_workspaces_survive_the_retention_window(isolated):
    """A workspace inside the retention window stays, even when terminal."""
    root = selfmod.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    with selfmod._tx() as conn:
        conn.execute(
            "INSERT INTO selfmod_runs("
            "id, objective, problem, evidence_json, files_json, criteria_json,"
            "risk, expected_benefit, rollback_plan, repository_root, phase, mode,"
            "git_status_start, source_fingerprint, created_ts, updated_ts, budgets_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("selfmod-fresh", "o", "p", "[]", "[]", "[]", "low", "b", "r", "/repo",
             "restored", "propose", "", "fp", 1, 1, "{}"),
        )
    (root / "selfmod-fresh").mkdir(parents=True, exist_ok=True)
    assert selfmod.prune_workspaces(retention_days=30) == []
    assert (root / "selfmod-fresh").exists()


def test_pruning_a_worktree_workspace_leaves_no_git_debris(isolated, tmp_path):
    """A workspace is usually a Git WORKTREE. rmtree alone leaves git's metadata
    pointing at a path that no longer exists -- "prunable" in `git worktree
    list` -- and orphans the selfmod/<id> branch. Both were left behind on the
    first version of this prune, found only by running `git worktree list`
    after it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    for cmd in (("init",), ("add", "-A"), ("-c", "user.email=t@t", "-c", "user.name=t",
                                           "commit", "-m", "init")):
        subprocess.run(["git", *cmd], cwd=repo, capture_output=True, check=True)

    root = selfmod.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    ws = root / "selfmod-wt"
    subprocess.run(["git", "worktree", "add", "--detach", str(ws), "HEAD"],
                   cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "switch", "-c", "selfmod/selfmod-wt"],
                   cwd=ws, capture_output=True, check=True)

    with selfmod._tx() as conn:
        conn.execute(
            "INSERT INTO selfmod_runs("
            "id, objective, problem, evidence_json, files_json, criteria_json,"
            "risk, expected_benefit, rollback_plan, repository_root, phase, mode,"
            "git_status_start, source_fingerprint, branch_name,"
            "created_ts, updated_ts, budgets_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("selfmod-wt", "o", "p", "[]", "[]", "[]", "low", "b", "r", str(repo),
             "restored", "propose", "", "fp", "selfmod/selfmod-wt", 1, 1, "{}"),
        )
    old = time.time() - 90 * 86400
    os.utime(ws, (old, old))

    assert selfmod.prune_workspaces(retention_days=1) == ["selfmod-wt"]
    assert not ws.exists()

    listing = subprocess.run(["git", "worktree", "list"], cwd=repo,
                             capture_output=True, text=True).stdout
    assert "selfmod-wt" not in listing, "dangling worktree metadata left behind"
    assert "prunable" not in listing

    branches = subprocess.run(["git", "branch", "--list", "selfmod/*"], cwd=repo,
                              capture_output=True, text=True).stdout
    assert branches.strip() == "", "orphaned selfmod branch left behind"


def test_prune_reaches_runs_older_than_the_list_runs_window(isolated):
    """The pruner must see the whole ledger, not the 200 most recent runs.

    prune_workspaces asked list_runs(500), but list_runs clamps its limit to
    200 and nothing ever deletes from selfmod_runs. Past 200 runs the oldest
    terminal run was unknown to the pruner, took the "unknown id, leave it
    alone" path, and its ~100 MB worktree was never reclaimed again.
    """
    root = selfmod.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    with selfmod._tx() as conn:
        for index in range(250):  # more than list_runs' hard clamp of 200
            conn.execute(
                "INSERT INTO selfmod_runs("
                "id, objective, problem, evidence_json, files_json, criteria_json,"
                "risk, expected_benefit, rollback_plan, repository_root, phase, mode,"
                "git_status_start, source_fingerprint, created_ts, updated_ts, budgets_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("selfmod-%03d" % index, "o", "p", "[]", "[]", "[]", "low", "b", "r",
                 "/repo", "restored", "propose", "", "fp", float(index), float(index), "{}"),
            )

    # selfmod-000 is the OLDEST by created_ts, so it falls outside the window.
    assert "selfmod-000" not in {run["id"] for run in selfmod.list_runs(500)}
    stale = root / "selfmod-000"
    stale.mkdir(parents=True, exist_ok=True)
    old = time.time() - 90 * 86400
    os.utime(stale, (old, old))

    assert selfmod.prune_workspaces(retention_days=1) == ["selfmod-000"]
    assert not stale.exists()


# --- selfmod_recover manifest hardening ------------------------------------


def _recovery_bundle(tmp_path, records, repo_files):
    """Hand-craft a checksummed recovery bundle for adversarial manifests."""
    root = tmp_path / "recover-repo"
    root.mkdir(exist_ok=True)
    for name, content in repo_files.items():
        (root / name).write_text(content, encoding="utf-8")
    bundle = tmp_path / "recover-bundle"
    bundle.mkdir(exist_ok=True)
    manifest = {"repository_root": str(root), "files": records}
    manifest_path = bundle / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (bundle / "manifest.sha256").write_text(
        selfmod_recover.sha(manifest_path), encoding="ascii"
    )
    return root, bundle, manifest_path


def _existing_record(bundle, name, original):
    backup = bundle / (name + ".bak")
    backup.write_bytes(original.encode("utf-8"))
    digest = hashlib.sha256(original.encode("utf-8")).hexdigest()
    return {
        "path": name,
        "existed_before": True,
        "backup_path": str(backup),
        "sha256_backup": digest,
        "sha256_before": digest,
        "size_before": len(original.encode("utf-8")),
    }


def test_invalid_manifest_mode_fails_before_any_file_is_touched(tmp_path):
    bundle_dir = tmp_path / "recover-bundle"
    bundle_dir.mkdir()
    first = _existing_record(bundle_dir, "one.py", "original one\n")
    second = _existing_record(bundle_dir, "two.py", "original two\n")
    second["mode_before"] = "0755"  # malformed: os.chmod would raise mid-restore
    root, _bundle, manifest_path = _recovery_bundle(
        tmp_path,
        [first, second],
        {"one.py": "live one\n", "two.py": "live two\n"},
    )
    with pytest.raises(RuntimeError, match="mode is invalid"):
        selfmod_recover.restore(manifest_path)
    # Prevalidation refused the whole bundle: nothing was restored.
    assert (root / "one.py").read_text(encoding="utf-8") == "live one\n"
    assert (root / "two.py").read_text(encoding="utf-8") == "live two\n"


def test_rollback_removes_a_created_file_that_became_a_dangling_symlink(tmp_path):
    root, _bundle, manifest_path = _recovery_bundle(
        tmp_path,
        [{"path": "created.py", "existed_before": False}],
        {},
    )
    link = root / "created.py"
    try:
        link.symlink_to(root / "no-such-target.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")
    selfmod_recover.restore(manifest_path)
    assert not link.is_symlink() and not link.exists()


@pytest.mark.parametrize("bad_path", [".", "./a.py", "sub/./a.py", "sub//a.py", "sub/"])
def test_selfmod_recover_rejects_dot_and_noncanonical_paths(tmp_path, bad_path):
    """M03-04: manifest validation must reject '.' and empty/dot path segments."""
    _root, _bundle, manifest_path = _recovery_bundle(
        tmp_path,
        [{"path": bad_path, "existed_before": False}],
        {},
    )
    with pytest.raises(RuntimeError, match="relative repository path"):
        selfmod_recover.restore(manifest_path)


@pytest.mark.parametrize("create_outside_target", [False, True])
def test_selfmod_recover_unlinks_outside_pointing_leaf_symlink(tmp_path, create_outside_target):
    """M03-04: emergency recovery must unlink an outside-pointing leaf symlink without touching its target."""
    root, _bundle, manifest_path = _recovery_bundle(
        tmp_path,
        [{"path": "created.py", "existed_before": False}],
        {},
    )
    outside = tmp_path / "outside-target.py"
    if create_outside_target:
        outside.write_text("keep outside\n", encoding="utf-8")
    link = root / "created.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    selfmod_recover.restore(manifest_path)
    assert not link.is_symlink() and not link.exists()
    if create_outside_target:
        assert outside.read_text(encoding="utf-8") == "keep outside\n"


def test_selfmod_recover_replaces_outside_pointing_leaf_symlink_for_existing_file(tmp_path):
    """M03-04: emergency recovery must atomically replace an outside-pointing leaf symlink."""
    bundle_dir = tmp_path / "recover-bundle"
    bundle_dir.mkdir()
    rec = _existing_record(bundle_dir, "orig.py", "original content\n")
    root, _bundle, manifest_path = _recovery_bundle(tmp_path, [rec], {})
    outside = tmp_path / "outside-secret.py"
    outside.write_text("do not overwrite\n", encoding="utf-8")
    link = root / "orig.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    selfmod_recover.restore(manifest_path)
    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "original content\n"
    assert outside.read_text(encoding="utf-8") == "do not overwrite\n"


def test_selfmod_recover_refuses_symlinked_parent_directory(tmp_path):
    """M03-04: intermediate symlinked directories must still be rejected."""
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    sentinel = outside_dir / "file.py"
    sentinel.write_text("outside file\n", encoding="utf-8")
    root, _bundle, manifest_path = _recovery_bundle(
        tmp_path,
        [{"path": "sub/file.py", "existed_before": False}],
        {},
    )
    sub_link = root / "sub"
    try:
        sub_link.symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    with pytest.raises(RuntimeError, match="symlink|escapes"):
        selfmod_recover.restore(manifest_path)
    assert sentinel.read_text(encoding="utf-8") == "outside file\n"


def test_in_tree_rollback_and_checks_handle_dangling_symlinks(isolated):
    """M03-04: in-tree mismatch, probe_digest, and restore must handle dangling symlinks."""
    from sonder_runtime.adapters.selfmod import backup_restore

    root = repository(isolated, use_git=False)
    run = plan(root, files=("created_link.py",))
    selfmod.create_backup(run["id"])
    selfmod._record_deployed_files(run["id"], root, ["created_link.py"])
    manifest = selfmod._load_manifest(run["id"])

    link = root / "created_link.py"
    outside_missing = isolated / "nowhere-outside.py"
    try:
        link.symlink_to(outside_missing)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    assert "created_link.py" in selfmod._manifest_live_mismatches(manifest)
    assert "created_link.py" in selfmod._deployed_file_mismatches(run["id"])
    with pytest.raises(RuntimeError, match="rollback did not remove"):
        backup_restore.probe_digest(root, manifest["files"])

    # In-tree restore via selfmod._restore_manifest_files must remove the dangling symlink.
    selfmod._restore_manifest_files(manifest)
    assert not link.is_symlink() and not link.exists()

    # And backup_restore.restore_manifest_files must likewise remove a dangling symlink.
    link.symlink_to(outside_missing)
    backup_restore.restore_manifest_files(manifest)
    assert not link.is_symlink() and not link.exists()


def test_tested_bytes_are_persisted_and_required_for_later_human_deploy(isolated):
    root = repository(isolated)
    proposed = reviewed(root)
    run_id = proposed["id"]
    tested = selfmod.tested_digests(run_id)
    assert tested and set(tested["files"]) == {"calc.py"}
    approved = selfmod.approve(run_id, "user:test")
    assert approved["phase"] == "approved"
    live_before = (root / "calc.py").read_bytes()
    # The candidate file changes after testing and human approval.
    (selfmod.candidate_path(run_id) / "calc.py").write_text(
        "def add(a, b):\n    return 42\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="differ from tested bytes"):
        selfmod.deploy(run_id, commit=False)
    assert (root / "calc.py").read_bytes() == live_before


def test_deploy_refuses_a_run_without_a_tested_bytes_record(isolated):
    root = repository(isolated)
    proposed = reviewed(root)
    selfmod.approve(proposed["id"], "user:test")
    conn = selfmod._connect()
    try:
        conn.execute("DELETE FROM selfmod_tested_files WHERE run_id=?", (proposed["id"],))
        conn.commit()
    finally:
        conn.close()
    live_before = (root / "calc.py").read_bytes()
    with pytest.raises(RuntimeError, match="tested-bytes record"):
        selfmod.deploy(proposed["id"], commit=False)
    assert (root / "calc.py").read_bytes() == live_before


def test_review_rejects_bytes_changed_after_testing_began(isolated):
    root = repository(isolated)
    selfmod.set_mode("propose")
    run = prepare(plan(root, ("calc.py",)))
    selfmod.apply_candidate_changes(run["id"], {"calc.py": "def add(a, b):\n    return a + b\n"})
    validate(run["id"])
    (selfmod.candidate_path(run["id"]) / "calc.py").write_text(
        "def add(a, b):\n    return b + a\n", encoding="utf-8")
    result = selfmod.review(run["id"])
    assert result["phase"] in {"rejected", "restored"}
    assert "changed after testing began" in result["last_error"]


@pytest.fixture
def unconfigured_home(isolated, monkeypatch):
    """No process-local home: only the environment decides the paths."""
    monkeypatch.setattr(selfmod.sonder_paths, "_HOME_OVERRIDE", None)
    home = isolated / "bridge-home"
    monkeypatch.delenv("SONDER_STATE_HOME", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.delenv("SONDER_SELFMOD_DB", raising=False)
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(home / "selfmod"))
    return home


def test_database_path_refuses_bridge_store_via_db_variable(unconfigured_home, monkeypatch):
    bridge = unconfigured_home / "selfmod.db"
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(bridge))
    with pytest.raises(selfmod._store_guard.SelfmodStoreCollision) as excinfo:
        selfmod.database_path()
    message = str(excinfo.value)
    assert "SONDER_SELFMOD_DB" in message and str(bridge) in message
    if os.name == "nt":  # case-insensitive filesystem
        monkeypatch.setenv("SONDER_SELFMOD_DB", str(bridge).upper())
        with pytest.raises(RuntimeError):
            selfmod.database_path()


def test_database_path_refuses_bridge_store_via_selfmod_home(unconfigured_home, monkeypatch):
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(unconfigured_home))
    with pytest.raises(selfmod._store_guard.SelfmodStoreCollision) as excinfo:
        selfmod.database_path()
    assert "SONDER_SELFMOD_HOME" in str(excinfo.value)
    assert "SONDER_SELFMOD_DB" in str(excinfo.value)


def test_database_path_refuses_hard_linked_bridge_store(unconfigured_home, monkeypatch):
    bridge = unconfigured_home / "selfmod.db"
    bridge.parent.mkdir(parents=True)
    bridge.write_bytes(b"")
    alias = unconfigured_home.parent / "alias.db"
    try:
        os.link(bridge, alias)
    except OSError:
        pytest.skip("hard links unavailable")
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(alias))
    with pytest.raises(selfmod._store_guard.SelfmodStoreCollision):
        selfmod.database_path()


def test_database_path_allows_custom_and_default(unconfigured_home, monkeypatch):
    assert selfmod.database_path() == unconfigured_home / "selfmod" / "selfmod.db"
    custom = unconfigured_home.parent / "elsewhere" / "ledger.db"
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(custom))
    assert selfmod.database_path() == custom


def test_status_reports_refusal_instead_of_raising(unconfigured_home, monkeypatch):
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(unconfigured_home))
    data = selfmod.status_data()
    assert data["database_refused"] and data["runs"] == []
    text = selfmod.format_status()
    assert "UNAVAILABLE" in text and "bridge selfmod store" in text
    assert not (unconfigured_home / "selfmod.db").exists()


def test_nightly_prints_one_message_instead_of_traceback(unconfigured_home, monkeypatch, capsys):
    from scripts import nightly_selfmod

    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(unconfigured_home))
    monkeypatch.setitem(sys.modules, "server", types.SimpleNamespace())
    assert nightly_selfmod.main() == 2
    err = capsys.readouterr().err
    assert err.count(chr(10)) == 1 and "selfmod nightly refused" in err and "bridge" in err
