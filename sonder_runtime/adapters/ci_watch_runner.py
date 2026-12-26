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


__all__ = ["default_ci_runner"]
