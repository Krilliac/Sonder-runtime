"""Adapter helper running read-only ``gh run list`` queries for CI watches."""
from __future__ import annotations

import shutil
import subprocess

from sonder_runtime.domain.reprompt_wakeup import is_valid_gh_repo, is_valid_git_branch

_CI_RUN_JSON_FIELDS = "status,conclusion,name,databaseId,headSha,workflowName"


def default_ci_runner(repo: str, branch: str, limit: int = 20) -> str:
    """Safely query GitHub Actions runs via ``gh`` after strict allowlist checks."""
    if not is_valid_gh_repo(repo) or not is_valid_git_branch(branch):
        raise ValueError("invalid repo or branch for CI lookup")
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 100):
        raise ValueError("limit must be an integer between 1 and 100")
    gh_bin = shutil.which("gh")
    if not gh_bin:
        raise RuntimeError("gh CLI is not installed on PATH")
    argv = [
        gh_bin,
        "run",
        "list",
        f"--repo={repo}",
        f"--branch={branch}",
        f"--limit={limit}",
        "--json",
        _CI_RUN_JSON_FIELDS,
    ]
    completed = subprocess.run(
        argv,
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"gh run list failed with exit {completed.returncode}")
    return completed.stdout or "[]"


__all__ = ["default_ci_runner", "parse_github_repo_from_remote", "resolve_git_ci_context"]


def parse_github_repo_from_remote(remote_url: str) -> str:
    """Extract allowlisted ``owner/repo`` from SSH or HTTPS GitHub URL without userinfo."""
    raw = str(remote_url or "").strip()
    if not raw or len(raw) > 512:
        return ""
    path_part = ""
    if raw.startswith("git@github.com:"):
        path_part = raw[len("git@github.com:") :]
    elif raw.startswith("https://github.com/"):
        path_part = raw[len("https://github.com/") :]
    elif raw.startswith("ssh://git@github.com/"):
        path_part = raw[len("ssh://git@github.com/") :]
    else:
        return ""
    path_part = path_part.split("?", 1)[0].split("#", 1)[0].strip().strip("/")
    if path_part.endswith(".git"):
        path_part = path_part[:-4]
    parts = path_part.split("/")
    if len(parts) != 2:
        return ""
    owner, repo = parts
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    if (
        not owner
        or not repo
        or owner.strip(allowed)
        or repo.strip(allowed)
        or ".." in owner
        or ".." in repo
    ):
        return ""
    return f"{owner}/{repo}"


def resolve_git_ci_context(workspace_root: str | None) -> tuple[str, str, str]:
    """Resolve ``(repo, branch, head_sha)`` read-only via bounded ``git`` argv calls."""
    import os
    import stat
    from pathlib import Path

    if not workspace_root:
        return "", "", ""
    git_bin = shutil.which("git")
    if not git_bin:
        return "", "", ""
    cwd = Path(workspace_root)
    if not cwd.is_absolute():
        return "", "", ""
    try:
        info = cwd.lstat()
    except OSError:
        return "", "", ""
    if (
        stat.S_ISLNK(info.st_mode)
        or (hasattr(os.path, "isjunction") and os.path.isjunction(str(cwd)))
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    ):
        return "", "", ""
    cwd_real = os.path.realpath(str(cwd))
    if not os.path.isdir(cwd_real):
        return "", "", ""

    def _run_git(*args: str) -> str:
        try:
            proc = subprocess.run(
                [git_bin, *args],
                cwd=cwd_real,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    repo = parse_github_repo_from_remote(_run_git("remote", "get-url", "origin"))
    branch = _run_git("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD" or not is_valid_git_branch(branch):
        branch = ""
    head_sha = _run_git("rev-parse", "HEAD")
    if head_sha and (len(head_sha) != 40 or not all(c in "0123456789abcdefABCDEF" for c in head_sha)):
        head_sha = ""
    return repo, branch, head_sha.lower()
