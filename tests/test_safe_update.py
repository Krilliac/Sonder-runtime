import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import safe_update

# Git for Windows' MSYS2 runtime cannot start below medium integrity (it must
# create a directory in the global object namespace), so these tests run in
# the separately reported medium-integrity selfmod gate.
pytestmark = pytest.mark.requires_medium_integrity


@pytest.fixture
def checkout_tmp_path():
    """Keep the Windows updater integration case inside this checkout."""
    with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
        yield Path(root)


def git(cwd, *args):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )


def test_safe_update_preserves_local_edits(tmp_path):
    if shutil.which("git") is None:
        return
    origin = tmp_path / "origin"
    work = tmp_path / "work"
    clone = tmp_path / "clone"

    git(tmp_path, "init", "--bare", "--initial-branch=main", origin.name)
    git(tmp_path, "clone", str(origin), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test User")
    (work / "README.md").write_text("one\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")

    git(tmp_path, "clone", str(origin), str(clone))
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    (work / "README.md").write_text("two\n", encoding="utf-8")
    git(work, "commit", "-am", "two")
    git(work, "push", "origin", "main")

    assert safe_update.main(["--repo", str(clone)]) == 0
    assert (clone / "README.md").read_text(encoding="utf-8") == "two\n"
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"


def _seed_repos(tmp_path):
    origin = tmp_path / "origin"
    work = tmp_path / "work"
    clone = tmp_path / "clone"

    git(tmp_path, "init", "--bare", "--initial-branch=main", origin.name)
    git(tmp_path, "clone", str(origin), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test User")
    (work / "README.md").write_text("one\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")

    git(tmp_path, "clone", str(origin), str(clone))
    git(clone, "config", "user.email", "test@example.com")
    git(clone, "config", "user.name", "Test User")

    (work / "README.md").write_text("two\n", encoding="utf-8")
    git(work, "commit", "-am", "two")
    git(work, "push", "origin", "main")
    return clone


def test_concurrent_stash_is_not_applied_or_dropped(tmp_path, monkeypatch):
    """A stash pushed by another process mid-update must never be touched.

    The stash stack is shared across worktrees and sessions.  The historical
    failure mode: safe_update stashed local edits, another process pushed its
    own stash on top, and the bare ``stash apply`` + ``stash drop`` then
    applied and destroyed the *other* process's entry.
    """
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    real_run = safe_update.run
    state = {"injected": False}

    def run_with_interleaving(args, cwd):
        result = real_run(args, cwd)
        if (
            not state["injected"]
            and args[0] == "stash"
            and args[1] == "push"
            and any("sonder" in str(part) for part in args)
        ):
            # Simulate a concurrent session stashing its own work immediately
            # after ours, so the foreign entry becomes stash@{0}.
            state["injected"] = True
            (clone / "foreign.txt").write_text("other session\n", encoding="utf-8")
            code, out = real_run(
                ["stash", "push", "--include-untracked", "-m", "other session backup"],
                clone,
            )
            assert code == 0, out
        return result

    monkeypatch.setattr(safe_update, "run", run_with_interleaving)
    assert safe_update.main(["--repo", str(clone)]) == 0

    # Our edits came back; the foreign stash's content did not leak into the
    # worktree, and its entry is still on the stack while ours was dropped.
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert not (clone / "foreign.txt").exists()
    code, out = real_run(["stash", "list"], clone)
    assert code == 0
    assert "other session backup" in out
    assert "sonder gui update backup" not in out


def test_unidentifiable_stash_fails_closed_before_rebase(tmp_path, monkeypatch):
    """If the pushed stash cannot be located by tag, stop before mutating."""
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")
    monkeypatch.setattr(safe_update, "_find_stash_sha", lambda repo, tag: None)

    assert safe_update.main(["--repo", str(clone)]) == 1
    # The stash entry itself still exists for manual recovery.
    code, out = git(clone, "stash", "list").returncode, git(clone, "stash", "list").stdout
    assert code == 0
    assert "sonder gui update backup" in out
    # No rebase happened: README still at the old commit.
    assert (clone / "README.md").read_text(encoding="utf-8") == "one\n"


def _rebase_in_progress(clone):
    git_dir = clone / ".git"
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def test_conflicting_rebase_is_aborted_and_checkout_restored(tmp_path):
    """A failed rebase of local (selfmod) commits must not strand the checkout.

    Previously the script printed "run: git rebase --abort" and exited,
    leaving HEAD detached mid-rebase, conflict markers in the live sources,
    and the user's edits only in the stash.
    """
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    (clone / "README.md").write_text("local selfmod\n", encoding="utf-8")
    git(clone, "commit", "-am", "selfmod: local change")
    pre_head = git(clone, "rev-parse", "HEAD").stdout.strip()
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    assert safe_update.main(["--repo", str(clone)]) == 1

    assert not _rebase_in_progress(clone)
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == pre_head
    assert git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    readme = (clone / "README.md").read_text(encoding="utf-8")
    assert readme == "local selfmod\n"
    assert "<<<<<<<" not in readme
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert "sonder gui update backup" not in git(clone, "stash", "list").stdout


def test_keep_failed_rebase_is_an_explicit_opt_in(tmp_path):
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    (clone / "README.md").write_text("local selfmod\n", encoding="utf-8")
    git(clone, "commit", "-am", "selfmod: local change")

    assert safe_update.main(["--repo", str(clone), "--keep-failed-rebase"]) == 1

    assert _rebase_in_progress(clone)
    git(clone, "rebase", "--abort")


def test_git_calls_are_bounded_by_a_timeout(monkeypatch):
    seen = {}

    def hung(cmd, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(safe_update.subprocess, "run", hung)

    code, out = safe_update.run(["fetch", "origin", "main"], ".")

    assert isinstance(seen.get("timeout"), (int, float)) and seen["timeout"] > 0
    assert code != 0
    assert "timed out" in out


def _seed_with_cmd_script(tmp_path):
    """Seed repos whose tracked tree carries sonder-safe-update.cmd.

    The Windows script updates the checkout it lives in (``%~dp0``), so it
    must be a tracked file; an untracked copy would be stashed mid-run.
    """
    from pathlib import Path

    origin = tmp_path / "origin"
    work = tmp_path / "work"
    clone = tmp_path / "clone"
    script = Path(__file__).resolve().parents[1] / "sonder-safe-update.cmd"
    git(tmp_path, "init", "--bare", "--initial-branch=main", origin.name)
    git(tmp_path, "clone", str(origin), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test User")
    git(work, "config", "core.autocrlf", "false")
    (work / "sonder-safe-update.cmd").write_bytes(
        script.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    )
    (work / "README.md").write_text("one\n", encoding="utf-8")
    git(work, "add", "README.md", "sonder-safe-update.cmd")
    git(work, "commit", "-m", "one")
    git(work, "push", "origin", "main")
    git(tmp_path, "clone", "-c", "core.autocrlf=false", str(origin), str(clone))
    git(clone, "config", "user.email", "test@example.com")
    git(clone, "config", "user.name", "Test User")
    (work / "README.md").write_text("two\n", encoding="utf-8")
    git(work, "commit", "-am", "two")
    git(work, "push", "origin", "main")
    return clone


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe script")
def test_windows_script_aborts_conflicting_rebase_and_restores(tmp_path):
    if shutil.which("git") is None:
        return
    clone = _seed_with_cmd_script(tmp_path)
    (clone / "README.md").write_text("local selfmod\n", encoding="utf-8")
    git(clone, "commit", "-am", "selfmod: local change")
    pre_head = git(clone, "rev-parse", "HEAD").stdout.strip()
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    proc = subprocess.run(
        ["cmd.exe", "/d", "/c", str(clone / "sonder-safe-update.cmd")],
        cwd=str(tmp_path), text=True, capture_output=True, timeout=300, check=False,
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "checkout restored to " + pre_head in proc.stdout
    assert not _rebase_in_progress(clone)
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == pre_head
    assert git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert (clone / "README.md").read_text(encoding="utf-8") == "local selfmod\n"
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert "sonder gui update backup" not in git(clone, "stash", "list").stdout


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe script")
def test_windows_script_success_path_restores_edits_and_drops_only_its_stash(
    tmp_path,
):
    if shutil.which("git") is None:
        return
    clone = _seed_with_cmd_script(tmp_path)
    (clone / "other.txt").write_text("foreign\n", encoding="utf-8")
    git(clone, "stash", "push", "--include-untracked", "-m", "other session backup")
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    proc = subprocess.run(
        ["cmd.exe", "/d", "/c", str(clone / "sonder-safe-update.cmd")],
        cwd=str(tmp_path), text=True, capture_output=True, timeout=300, check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (clone / "README.md").read_text(encoding="utf-8") == "two\n"
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    stashes = git(clone, "stash", "list").stdout
    assert "other session backup" in stashes
    assert "sonder gui update backup" not in stashes


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe script")
def test_windows_script_identifies_own_stash_after_concurrent_push(checkout_tmp_path):
    """A foreign stash pushed before lookup must stay untouched."""
    tmp_path = checkout_tmp_path
    script = Path(__file__).resolve().parents[1] / "sonder-safe-update.cmd"
    # A batch script must use CALL when its Git executable is a test .cmd shim.
    (tmp_path / script.name).write_text(
        script.read_text(encoding="utf-8").replace("git ", "call git "),
        encoding="utf-8",
    )
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git.cmd").write_text(
        "@echo off\n"
        "echo %*>> calls.log\n"
        'if "%1 %2"=="rev-parse --is-inside-work-tree" goto inside\n'
        'if "%1 %2"=="rev-parse HEAD" goto head\n'
        'if "%1 %2"=="symbolic-ref --quiet" goto branch\n'
        'if "%1 %2"=="status --porcelain" goto status\n'
        'if "%1 %2"=="stash push" goto push\n'
        'if "%1 %2 %3 %4"=="rev-parse -q --verify refs/stash" goto foreign\n'
        'if "%1 %2"=="stash list" goto list\n'
        "exit /b 0\n"
        ":inside\n"
        "echo true\n"
        "exit /b 0\n"
        ":head\n"
        "echo prehead\n"
        "exit /b 0\n"
        ":branch\n"
        "echo main\n"
        "exit /b 0\n"
        ":status\n"
        "echo M local.txt\n"
        "exit /b 0\n"
        ":push\n"
        "echo %5> stash-message.txt\n"
        "exit /b 0\n"
        ":foreign\n"
        "echo FOREIGN\n"
        "exit /b 0\n"
        ":list\n"
        "if exist listed-once.txt goto hashes\n"
        "echo yes> listed-once.txt\n"
        "set /p STASH_MSG=< stash-message.txt\n"
        "echo FOREIGN:On main: other session backup\n"
        "echo OURS:On main: %STASH_MSG%\n"
        "exit /b 0\n"
        ":hashes\n"
        "echo FOREIGN\n"
        "echo OURS\n"
        "exit /b 0\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = str(shim) + os.pathsep + env["PATH"]
    env["TEMP"] = str(tmp_path)
    env["TMP"] = str(tmp_path)
    proc = subprocess.run(
        ["cmd.exe", "/d", "/c", str(tmp_path / script.name)],
        cwd=str(tmp_path), env=env, text=True, capture_output=True,
        timeout=300, check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "stash apply OURS" in calls
    assert "stash apply FOREIGN" not in calls
    assert 'stash drop "stash@{1}"' in calls
    assert 'stash drop "stash@{0}"' not in calls


def test_fetch_failure_preserves_local_edits_without_stranding_stash(tmp_path):
    """M03-09: fetch failure must not wipe working-tree edits into an orphaned stash."""
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    git(clone, "remote", "set-url", "origin", str(tmp_path / "nonexistent-origin"))
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    assert safe_update.main(["--repo", str(clone)]) == 1
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert git(clone, "stash", "list").stdout.strip() == ""


def test_refuses_non_main_branch_and_detached_head(tmp_path):
    """M03-09: safe_update must refuse to rebase non-main branches or detached HEAD."""
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    git(clone, "checkout", "-b", "selfmod/topic")

    assert safe_update.main(["--repo", str(clone)]) == 1
    assert git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip() == "selfmod/topic"
    assert (clone / "README.md").read_text(encoding="utf-8") == "one\n"

    git(clone, "checkout", "--detach", "HEAD")
    assert safe_update.main(["--repo", str(clone)]) == 1
    assert (clone / "README.md").read_text(encoding="utf-8") == "one\n"


def test_disables_repo_local_git_hooks_during_update(tmp_path):
    """M03-09: safe_update must not execute repo-local Git hooks during update."""
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    marker = tmp_path / "hook_ran.txt"
    hooks_dir = clone / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for hook_name in ("pre-rebase", "post-checkout", "post-rewrite", "post-merge"):
        hook = hooks_dir / hook_name
        hook.write_text(
            f"#!/bin/sh\necho ran > '{marker.as_posix()}'\nexit 1\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

    assert safe_update.main(["--repo", str(clone)]) == 0
    assert not marker.exists(), "repo-local Git hook executed during safe_update"
    assert (clone / "README.md").read_text(encoding="utf-8") == "two\n"


def test_stash_drop_toctou_recovers_raced_foreign_stash(tmp_path, monkeypatch):
    """M03-09: a concurrent stash pushed between resolve and drop must never be lost."""
    if shutil.which("git") is None:
        return
    clone = _seed_repos(tmp_path)
    sibling = tmp_path / "sibling-wt"
    git(clone, "worktree", "add", "-b", "other-session", str(sibling))
    (clone / "local.txt").write_text("keep me\n", encoding="utf-8")

    real_run = safe_update.run
    state = {"raced": False}

    def run_with_drop_race(args, cwd):
        if not state["raced"] and len(args) >= 2 and args[0] == "stash" and args[1] == "drop":
            state["raced"] = True
            # Push a brand-new foreign stash from a sibling worktree AFTER
            # safe_update resolved stash@{0} and right BEFORE `stash drop`.
            (sibling / "raced_foreign.txt").write_text("foreign raced content\n", encoding="utf-8")
            code, out = real_run(
                ["stash", "push", "--include-untracked", "-m", "raced foreign session"],
                sibling,
            )
            assert code == 0, out
        return real_run(args, cwd)

    monkeypatch.setattr(safe_update, "run", run_with_drop_race)
    assert safe_update.main(["--repo", str(clone)]) == 0
    assert state["raced"] is True
    assert (clone / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    stashes = git(clone, "stash", "list").stdout
    assert "raced foreign session" in stashes, "foreign stash was lost to drop TOCTOU"
    assert "sonder gui update backup" not in stashes


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe script")
def test_windows_script_fetch_fail_branch_guard_hooks_and_unique_temp(tmp_path):
    """M03-09: sonder-safe-update.cmd enforces branch main, fetch-before-stash, no hooks, unique temp."""
    script_text = (Path(__file__).resolve().parents[1] / "sonder-safe-update.cmd").read_text(encoding="utf-8")
    assert r"%TEMP%\sonder-git-status.txt" not in script_text
    assert "core.hooksPath" in script_text

    if shutil.which("git") is None:
        return

    # 1. Fetch failure must not strand local edits in stash.
    fetch_dir = tmp_path / "fetch_fail"
    fetch_dir.mkdir()
    clone_fetch = _seed_with_cmd_script(fetch_dir)
    git(clone_fetch, "remote", "set-url", "origin", str(tmp_path / "missing-origin"))
    (clone_fetch / "local.txt").write_text("keep me\n", encoding="utf-8")
    proc_fetch = subprocess.run(
        ["cmd.exe", "/d", "/c", str(clone_fetch / "sonder-safe-update.cmd")],
        cwd=str(tmp_path), text=True, capture_output=True, timeout=120, check=False,
    )
    assert proc_fetch.returncode == 1
    assert (clone_fetch / "local.txt").read_text(encoding="utf-8") == "keep me\n"
    assert git(clone_fetch, "stash", "list").stdout.strip() == ""

    # 2. Non-main branch must be refused without rebasing.
    branch_dir = tmp_path / "branch_guard"
    branch_dir.mkdir()
    clone_branch = _seed_with_cmd_script(branch_dir)
    git(clone_branch, "checkout", "-b", "selfmod/topic")
    proc_branch = subprocess.run(
        ["cmd.exe", "/d", "/c", str(clone_branch / "sonder-safe-update.cmd")],
        cwd=str(tmp_path), text=True, capture_output=True, timeout=120, check=False,
    )
    assert proc_branch.returncode == 1
    assert (clone_branch / "README.md").read_text(encoding="utf-8") == "one\n"
    assert git(clone_branch, "symbolic-ref", "--short", "HEAD").stdout.strip() == "selfmod/topic"

    # 3. Repo-local hooks must not run during Windows safe update.
    hook_dir = tmp_path / "hook_guard"
    hook_dir.mkdir()
    clone_hook = _seed_with_cmd_script(hook_dir)
    marker = tmp_path / "win_hook_ran.txt"
    hooks_dir = clone_hook / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for hook_name in ("pre-rebase", "post-checkout", "post-rewrite", "post-merge"):
        hook = hooks_dir / hook_name
        hook.write_text(
            f"#!/bin/sh\necho ran > '{marker.as_posix()}'\nexit 1\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
    proc_hook = subprocess.run(
        ["cmd.exe", "/d", "/c", str(clone_hook / "sonder-safe-update.cmd")],
        cwd=str(tmp_path), text=True, capture_output=True, timeout=120, check=False,
    )
    assert proc_hook.returncode == 0, proc_hook.stdout + proc_hook.stderr
    assert not marker.exists(), "repo-local Git hook executed during sonder-safe-update.cmd"
    assert (clone_hook / "README.md").read_text(encoding="utf-8") == "two\n"
