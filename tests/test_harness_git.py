"""Tests for harness_tools git mutation functions."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import harness_tools


@pytest.fixture(autouse=True)
def _authorize_pytest_tmp_roots(tmp_path_factory, monkeypatch):
    """Authorize pytest's tmp tree for ``harness_tools._resolve_root``.

    ``_resolve_root`` now confines every caller-supplied ``root`` to
    ``file_ops.allowed_roots()`` -- see its docstring for why. These tests
    legitimately do their work in ``tmp_path``, so they authorize exactly that
    tree, the same way an operator authorizes a repository in
    ``file_roots.local``.

    This AUTHORIZES a root; it does not disable the check. A root outside the
    tmp tree is still refused, which is what
    ``tests/test_harness_root_confinement.py`` asserts -- without that file
    this fixture would be indistinguishable from deleting the guard.
    """
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(tmp_path_factory.getbasetemp()))


# The branch ``_init_repo`` creates. Tests that switch branches use this name
# rather than assuming what ``git init`` would have picked.
_DEFAULT_BRANCH = "master"


def _init_repo(tmp_path):
    """Create a git repo with one committed file and return root path."""
    # Pin the initial branch instead of inheriting the host's
    # ``init.defaultBranch``. Two tests below check out this branch by name, so
    # a developer whose git defaults to ``main`` would otherwise see them fail
    # for a reason that has nothing to do with the code under test.
    subprocess.run(
        ["git", "init", "-q", "-b", _DEFAULT_BRANCH, str(tmp_path)], check=True
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@test.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "Test"],
        check=True,
    )
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "hello.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "initial"],
        check=True,
    )
    return tmp_path


# ── git_commit ──────────────────────────────────────────────────────────


def test_git_commit_empty_message_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_commit(root=str(tmp_path), message="")
    assert result["ok"] is False
    assert "required" in result["error"]


def test_git_commit_with_paths_json(tmp_path):
    root = _init_repo(tmp_path)
    (root / "new.txt").write_text("new file\n", encoding="utf-8")
    result = harness_tools.git_commit(
        root=str(root),
        message="add new.txt",
        paths_json=json.dumps(["new.txt"]),
    )
    assert result["ok"] is True
    log = subprocess.run(
        ["git", "-C", str(root), "log", "--oneline"],
        capture_output=True, text=True,
    )
    assert "add new.txt" in log.stdout


def test_git_commit_all_tracked(tmp_path):
    root = _init_repo(tmp_path)
    (root / "hello.txt").write_text("modified\n", encoding="utf-8")
    result = harness_tools.git_commit(
        root=str(root), message="update tracked", all_tracked=True,
    )
    assert result["ok"] is True
    log = subprocess.run(
        ["git", "-C", str(root), "log", "--oneline"],
        capture_output=True, text=True,
    )
    assert "update tracked" in log.stdout


# ── git_branch ──────────────────────────────────────────────────────────


def test_git_branch_missing_name_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_branch(root=str(tmp_path), name="")
    assert result["ok"] is False
    assert "required" in result["error"]


def test_git_branch_create_and_checkout(tmp_path):
    root = _init_repo(tmp_path)
    result = harness_tools.git_branch(root=str(root), name="feature-x", checkout=True)
    assert result["ok"] is True
    branch = subprocess.run(
        ["git", "-C", str(root), "branch", "--show-current"],
        capture_output=True, text=True,
    )
    assert branch.stdout.strip() == "feature-x"


def test_git_branch_create_without_checkout(tmp_path):
    root = _init_repo(tmp_path)
    result = harness_tools.git_branch(root=str(root), name="side", checkout=False)
    assert result["ok"] is True
    branch = subprocess.run(
        ["git", "-C", str(root), "branch", "--show-current"],
        capture_output=True, text=True,
    )
    assert branch.stdout.strip() != "side"
    branches = subprocess.run(
        ["git", "-C", str(root), "branch"],
        capture_output=True, text=True,
    )
    assert "side" in branches.stdout


def test_git_branch_with_base(tmp_path):
    root = _init_repo(tmp_path)
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "b.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "second"],
        check=True,
    )
    initial_sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD~1"],
        capture_output=True, text=True,
    ).stdout.strip()
    result = harness_tools.git_branch(
        root=str(root), name="from-initial", checkout=True, base=initial_sha,
    )
    assert result["ok"] is True
    assert not (root / "b.txt").exists() or subprocess.run(
        ["git", "-C", str(root), "log", "--oneline"],
        capture_output=True, text=True,
    ).stdout.count("\n") == 1


# ── git_checkout ────────────────────────────────────────────────────────


def test_git_checkout_missing_ref_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_checkout(root=str(tmp_path), ref="")
    assert result["ok"] is False
    assert "required" in result["error"]


def test_git_checkout_existing_branch(tmp_path):
    root = _init_repo(tmp_path)
    subprocess.run(
        ["git", "-C", str(root), "branch", "other"], check=True,
    )
    result = harness_tools.git_checkout(root=str(root), ref="other")
    assert result["ok"] is True
    branch = subprocess.run(
        ["git", "-C", str(root), "branch", "--show-current"],
        capture_output=True, text=True,
    )
    assert branch.stdout.strip() == "other"


# ── git_stash ───────────────────────────────────────────────────────────


def test_git_stash_push_and_pop(tmp_path):
    root = _init_repo(tmp_path)
    (root / "hello.txt").write_text("dirty\n", encoding="utf-8")
    push = harness_tools.git_stash(root=str(root), action="push", message="wip")
    assert push["ok"] is True
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello\n"

    pop = harness_tools.git_stash(root=str(root), action="pop")
    assert pop["ok"] is True
    assert (root / "hello.txt").read_text(encoding="utf-8") == "dirty\n"


def test_git_stash_list(tmp_path):
    root = _init_repo(tmp_path)
    result = harness_tools.git_stash(root=str(root), action="list")
    assert result["ok"] is True


def test_git_stash_unknown_action(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_stash(root=str(tmp_path), action="invalid")
    assert result["ok"] is False
    assert "unknown" in result["error"]


def test_git_stash_worktree_b_cannot_pop_or_drop_worktree_a_stash(tmp_path):
    repo_a = _init_repo(tmp_path / "repo_a")
    wt_b = tmp_path / "wt_b"
    subprocess.run(
        ["git", "-C", str(repo_a), "worktree", "add", "-q", "-b", "wt-b", str(wt_b)],
        check=True,
    )
    (repo_a / "hello.txt").write_text("from-a\n", encoding="utf-8")
    pushed = harness_tools.git_stash(root=str(repo_a), action="push", message="a-wip")
    assert pushed["ok"] is True

    pop_b = harness_tools.git_stash(root=str(wt_b), action="pop")
    assert pop_b["ok"] is False
    assert pop_b.get("guard") == "shared_worktree_stash"
    assert (wt_b / "hello.txt").read_text(encoding="utf-8") == "hello\n"

    drop_b = harness_tools.git_stash(root=str(wt_b), action="drop")
    assert drop_b["ok"] is False
    assert drop_b.get("guard") == "shared_worktree_stash"

    pop_a = harness_tools.git_stash(root=str(repo_a), action="pop")
    assert pop_a["ok"] is True
    assert (repo_a / "hello.txt").read_text(encoding="utf-8") == "from-a\n"


def test_git_stash_pops_own_entry_when_newer_worktree_stash_sits_above(tmp_path):
    repo_a = _init_repo(tmp_path / "repo_a")
    wt_b = tmp_path / "wt_b"
    subprocess.run(
        ["git", "-C", str(repo_a), "worktree", "add", "-q", "-b", "wt-b", str(wt_b)],
        check=True,
    )
    (repo_a / "hello.txt").write_text("edit-a\n", encoding="utf-8")
    assert harness_tools.git_stash(root=str(repo_a), action="push", message="a-stash")["ok"] is True

    (wt_b / "hello.txt").write_text("edit-b\n", encoding="utf-8")
    assert harness_tools.git_stash(root=str(wt_b), action="push", message="b-stash")["ok"] is True

    # B's stash is at stash@{0}; A's pop must restore stash@{1} and leave B's stash intact.
    pop_a = harness_tools.git_stash(root=str(repo_a), action="pop")
    assert pop_a["ok"] is True
    assert (repo_a / "hello.txt").read_text(encoding="utf-8") == "edit-a\n"
    assert (wt_b / "hello.txt").read_text(encoding="utf-8") == "hello\n"

    pop_b = harness_tools.git_stash(root=str(wt_b), action="pop")
    assert pop_b["ok"] is True
    assert (wt_b / "hello.txt").read_text(encoding="utf-8") == "edit-b\n"


def test_git_stash_refuses_empty_stash_and_sha_shift_before_execution(tmp_path, monkeypatch):
    root = _init_repo(tmp_path / "repo")
    empty = harness_tools.git_stash(root=str(root), action="pop")
    assert empty["ok"] is False
    assert empty.get("guard") == "shared_worktree_stash"

    (root / "hello.txt").write_text("mine\n", encoding="utf-8")
    assert harness_tools.git_stash(root=str(root), action="push", message="mine")["ok"] is True

    import git_tools

    monkeypatch.setattr(git_tools, "stash_commit_at", lambda *a, **k: "0" * 40)
    shifted = harness_tools.git_stash(root=str(root), action="drop")
    assert shifted["ok"] is False
    assert shifted.get("guard") == "shared_worktree_stash"


# ── git_tag ─────────────────────────────────────────────────────────────


def test_git_tag_missing_name_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_tag(root=str(tmp_path), name="")
    assert result["ok"] is False
    assert "required" in result["error"]


def test_git_tag_lightweight(tmp_path):
    root = _init_repo(tmp_path)
    result = harness_tools.git_tag(root=str(root), name="v1.0")
    assert result["ok"] is True
    tags = subprocess.run(
        ["git", "-C", str(root), "tag"],
        capture_output=True, text=True,
    )
    assert "v1.0" in tags.stdout


def test_git_tag_annotated(tmp_path):
    root = _init_repo(tmp_path)
    result = harness_tools.git_tag(root=str(root), name="v2.0", message="release 2")
    assert result["ok"] is True
    show = subprocess.run(
        ["git", "-C", str(root), "tag", "-n1", "v2.0"],
        capture_output=True, text=True,
    )
    assert "release 2" in show.stdout


def test_git_tag_delete(tmp_path):
    root = _init_repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "tag", "old"], check=True)
    result = harness_tools.git_tag(root=str(root), name="old", delete=True)
    assert result["ok"] is True
    tags = subprocess.run(
        ["git", "-C", str(root), "tag"],
        capture_output=True, text=True,
    )
    assert "old" not in tags.stdout


# ── git_merge ───────────────────────────────────────────────────────────


def test_git_merge_missing_branch_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_merge(root=str(tmp_path), branch="")
    assert result["ok"] is False
    assert "required" in result["error"]


def test_git_merge_branch(tmp_path):
    root = _init_repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "checkout", "-q", "-b", "feat"], check=True)
    (root / "feat.txt").write_text("feature\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "feat.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "feat commit"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "checkout", "-q", _DEFAULT_BRANCH], check=True
    )
    result = harness_tools.git_merge(
        root=str(root), branch="feat", message="merge feat",
    )
    assert result["ok"] is True
    assert (root / "feat.txt").exists()


# ── git_cherry_pick ─────────────────────────────────────────────────────


def test_git_cherry_pick_empty_commits_returns_error(tmp_path):
    _init_repo(tmp_path)
    result = harness_tools.git_cherry_pick(root=str(tmp_path), commits_json="[]")
    assert result["ok"] is False
    assert "non-empty" in result["error"]


def test_git_cherry_pick_commit(tmp_path):
    root = _init_repo(tmp_path)
    subprocess.run(["git", "-C", str(root), "checkout", "-q", "-b", "src"], check=True)
    (root / "pick.txt").write_text("picked\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "pick.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "to pick"],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(root), "checkout", "-q", _DEFAULT_BRANCH], check=True
    )
    result = harness_tools.git_cherry_pick(
        root=str(root), commits_json=json.dumps([sha]),
    )
    assert result["ok"] is True
    assert (root / "pick.txt").exists()


def test_git_stash_pop_applies_by_commit_sha_and_uses_cross_process_lock(tmp_path, monkeypatch):
    import git_tools

    repo_a = _init_repo(tmp_path / "repo_a")
    wt_b = tmp_path / "wt_b"
    subprocess.run(
        ["git", "-C", str(repo_a), "worktree", "add", "-b", "branch-b", str(wt_b)],
        check=True, capture_output=True, text=True,
    )

    (repo_a / "hello.txt").write_text("from-a\n", encoding="utf-8")
    assert harness_tools.git_stash(root=str(repo_a), action="push", message="stash-a")["ok"] is True

    # Simulate an external git process pushing onto refs/stash right after
    # _select_stash_target chose stash@{0} (shifting stash-a to stash@{1}).
    real_run_git = harness_tools._run_git
    injected = [False]

    def racing_run_git(root, args, timeout=10):
        if not injected[0] and args and args[0] == "stash" and args[1] in ("pop", "apply"):
            injected[0] = True
            (wt_b / "hello.txt").write_text("from-external-b\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(wt_b), "stash", "push", "-m", "external-b"],
                check=True, capture_output=True, text=True,
            )
        return real_run_git(root, args, timeout=timeout)

    monkeypatch.setattr(harness_tools, "_run_git", racing_run_git)

    pop_a = harness_tools.git_stash(root=str(repo_a), action="pop")
    assert pop_a["ok"] is True
    # Must have applied stash-a (NOT external-b!), and left external-b intact on the stash list.
    assert (repo_a / "hello.txt").read_text(encoding="utf-8") == "from-a\n"
    remaining = git_tools.stash_entries(repo_a)
    assert len(remaining) == 1
    assert "external-b" in remaining[0][2]
    # Cross-process lock file exists in git common dir.
    common = git_tools._git_common_dir(repo_a)
    assert (common / ".sonder-stash.lock").exists()


def test_git_stash_lock_timeout_returns_structured_refusal(tmp_path, monkeypatch):
    import contextlib
    import git_tools

    _init_repo(tmp_path)

    @contextlib.contextmanager
    def timing_out_lock(root, *, timeout=10):
        raise TimeoutError("timed out waiting for shared git stash lock")
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(git_tools, "shared_stash_lock", timing_out_lock)
    result = harness_tools.git_stash(root=str(tmp_path), action="push")
    assert result["ok"] is False
    assert "refusing git stash push: could not inspect repository stash state" in result["error"]
    assert result["guard"] == harness_tools.SHARED_STASH_GUARD

    popped = harness_tools.git_stash(root=str(tmp_path), action="pop")
    assert popped["ok"] is False
    assert popped["guard"] == harness_tools.RECOVERY_STASH_GUARD


def test_git_stash_non_repo_returns_structured_refusal(tmp_path):
    plain = tmp_path / "not_a_repo"
    plain.mkdir()
    result = harness_tools.git_stash(root=str(plain), action="push")
    assert result["ok"] is False
    assert "could not inspect repository stash state" in result["error"]
    assert result["guard"] == harness_tools.SHARED_STASH_GUARD


def test_git_stash_pop_reports_failed_drop(tmp_path, monkeypatch):
    import git_tools

    root = _init_repo(tmp_path)
    (root / "hello.txt").write_text("changed\n", encoding="utf-8")
    assert harness_tools.git_stash(root=str(root), action="push", message="m")["ok"] is True

    real_run_git = harness_tools._run_git

    def failing_drop(r, args, timeout=10):
        if args[:2] == ["stash", "drop"]:
            return {"ok": False, "returncode": 1, "stderr": "drop boom", "stdout": ""}
        return real_run_git(r, args, timeout=timeout)

    monkeypatch.setattr(harness_tools, "_run_git", failing_drop)
    result = harness_tools.git_stash(root=str(root), action="pop")
    assert result["ok"] is False
    assert result["applied"] is True
    assert "drop failed" in result["error"]
    assert len(git_tools.stash_entries(root)) == 1
