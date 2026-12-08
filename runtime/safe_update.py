"""Safely update a Sonder Git checkout while preserving local edits."""

import argparse
import contextlib
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path


# Every git call is bounded: a hung credential prompt, network stall, or lock
# wait must fail the update instead of blocking the GUI's updater forever.
GIT_TIMEOUT_SECONDS = 120
GIT_NETWORK_TIMEOUT_SECONDS = 300
TIMEOUT_EXIT_CODE = 124
_STASH_LOCK_TIMEOUT_SECONDS = 30.0
_STASH_LOCK_STALE_SECONDS = 300.0
# Shared with sonder-safe-update.cmd: a directory in git-common-dir, because
# mkdir is the one atomic exclusive-create step both Python and cmd.exe have.
STASH_LOCK_NAME = "sonder-safe-update-stash.lock.d"
_DROPPED_SHA_RE = re.compile(r"Dropped\s+\S+\s+\(([0-9a-fA-F]{40})\)")


def run(args, cwd):
    timeout = (
        GIT_NETWORK_TIMEOUT_SECONDS if args and args[0] == "fetch"
        else GIT_TIMEOUT_SECONDS
    )
    hooks_path = str(Path(cwd).resolve() / ".sonder-disabled-git-hooks")
    try:
        proc = subprocess.run(
            ["git", "-c", f"core.hooksPath={hooks_path}", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        command = args[0] if args else ""
        return TIMEOUT_EXIT_CODE, f"git {command} timed out after {timeout}s"
    out = "\n".join(
        part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
    )
    return proc.returncode, out


def _stash_entries(repo):
    """Return [(sha, subject)] for the current stash stack, newest first.

    The stash stack is shared across every worktree of a repository, and any
    concurrent process may push or pop entries while an update runs.  Every
    stash operation below therefore addresses our own entry by its commit SHA,
    never by the positional ``stash@{0}`` that ``apply``/``drop`` default to.
    """
    code, out = run(["stash", "list", "--format=%H %gs"], repo)
    if code != 0:
        return None
    entries = []
    for line in out.splitlines():
        sha, _, subject = line.strip().partition(" ")
        if sha:
            entries.append((sha, subject))
    return entries


def _find_stash_sha(repo, tag):
    entries = _stash_entries(repo)
    if not entries:
        return None
    for sha, subject in entries:
        if tag in subject:
            return sha
    return None


def _stash_ref_for_sha(repo, sha):
    """Current ``stash@{n}`` for a stash commit, or None if it is gone."""
    code, out = run(["stash", "list", "--format=%H"], repo)
    if code != 0:
        return None
    for index, line in enumerate(out.splitlines()):
        if line.strip() == sha:
            return "stash@{%d}" % index
    return None


@contextlib.contextmanager
def _repo_stash_lock(repo):
    """Hold the stash lock shared by every updater of this repository.

    Yields True while the lock is held and False when it could not be taken
    (git-common-dir unknown, another updater still holding it at the deadline,
    or a filesystem error).  Callers must not touch the shared stash stack on
    False.  A lock directory older than ``_STASH_LOCK_STALE_SECONDS`` was left
    by a crashed updater and is removed.
    """
    code, out = run(["rev-parse", "--git-common-dir"], repo)
    if code != 0 or not out.strip():
        yield False
        return
    common_dir = Path(out.strip())
    if not common_dir.is_absolute():
        common_dir = (Path(repo) / common_dir).resolve()
    lock_dir = common_dir / STASH_LOCK_NAME
    deadline = time.monotonic() + _STASH_LOCK_TIMEOUT_SECONDS
    acquired = False
    while True:
        try:
            os.mkdir(lock_dir)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - lock_dir.stat().st_mtime
                if age > _STASH_LOCK_STALE_SECONDS:
                    os.rmdir(lock_dir)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                os.rmdir(lock_dir)


def _drop_stash_by_sha(repo, stash_sha):
    """Drop exactly *stash_sha* under the repo lock, recovering any raced entry.

    Returns False, keeping the stash, when the lock cannot be taken or the
    drop does not settle; the user is told the backup stash was kept.
    """
    if not stash_sha:
        return True
    with _repo_stash_lock(repo) as locked:
        if not locked:
            print(
                "NOTICE: could not take the stash lock, so your backup stash "
                f"{stash_sha} was kept. When no other update is running, drop "
                "it by hand. Run: git stash list"
            )
            return False
        for _ in range(5):
            ref = _stash_ref_for_sha(repo, stash_sha)
            if ref is None:
                return True
            vcode, resolved = run(["rev-parse", "--verify", "-q", ref], repo)
            if vcode == 0 and resolved.strip() and resolved.strip() != stash_sha:
                continue
            code, out = run(["stash", "drop", ref], repo)
            match = _DROPPED_SHA_RE.search(out or "")
            if match:
                dropped_sha = match.group(1)
                if dropped_sha.lower() != stash_sha.lower():
                    # A concurrent process outside our lock shifted the stash
                    # stack between resolve and drop; restore its entry before
                    # retrying our own drop so foreign edits are never lost.
                    scode, subj = run(
                        ["show", "-s", "--format=%s", dropped_sha], repo
                    )
                    msg = subj.strip() if scode == 0 and subj.strip() else "restored stash"
                    run(["stash", "store", "-m", msg, dropped_sha], repo)
                    continue
                return True
            if code == 0 and _stash_ref_for_sha(repo, stash_sha) is None:
                return True
    print(
        f"NOTICE: the stash list kept changing, so your backup stash {stash_sha} "
        "may have been kept. Run: git stash list"
    )
    return False


def _normalize_origin_url(url):
    text = str(url or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text


def _restore_after_failed_rebase(repo, pre_head, pre_branch, stash_sha):
    """Abort a failed rebase and put the checkout back where it started.

    Returns True only when HEAD (and the branch, if one was checked out) is
    back at the pre-update commit with no rebase in progress, and the saved
    local edits were re-applied cleanly (their stash entry is then dropped).
    """
    code, out = run(["rebase", "--abort"], repo)
    if out:
        print(out)
    code, head = run(["rev-parse", "HEAD"], repo)
    if code != 0 or head.strip() != pre_head:
        print(
            f"ERROR: could not restore the checkout to {pre_head} after the "
            "failed rebase. Run: git status"
        )
        return False
    if pre_branch:
        code, branch = run(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
        if code != 0 or branch.strip() != pre_branch:
            print(
                f"ERROR: checkout is at {pre_head} but not on branch "
                f"{pre_branch}. Run: git status"
            )
            return False
    if stash_sha:
        code, out = run(["stash", "apply", stash_sha], repo)
        if out:
            print(out)
        if code != 0:
            print(
                f"ERROR: checkout restored to {pre_head}, but saved local edits "
                "could not be re-applied cleanly. Your backup stash was kept. "
                "Run: git stash list"
            )
            return False
        _drop_stash_by_sha(repo, stash_sha)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".", help="Git checkout to update")
    parser.add_argument(
        "--keep-failed-rebase",
        action="store_true",
        help=(
            "leave a conflicted rebase in progress for manual resolution "
            "instead of aborting it and restoring the previous revision"
        ),
    )
    parser.add_argument(
        "--expected-origin",
        default=os.environ.get("SONDER_SAFE_UPDATE_EXPECTED_ORIGIN", ""),
        help="optional expected origin URL to verify before fetching",
    )
    parser.add_argument(
        "--verify-signatures",
        action="store_true",
        default=os.environ.get("SONDER_SAFE_UPDATE_VERIFY_SIGNATURES", "").strip().lower()
        in {"1", "true", "yes", "on"},
        help="require a valid Git commit signature on origin/main before rebasing",
    )
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()

    code, out = run(["rev-parse", "--is-inside-work-tree"], repo)
    if code != 0:
        print("ERROR: %s is not a Git checkout.\n%s" % (repo, out))
        return 1

    code, pre_head = run(["rev-parse", "HEAD"], repo)
    if code != 0:
        print(f"ERROR: could not resolve the current revision.\n{pre_head}")
        return 1
    pre_head = pre_head.strip()
    code, pre_branch = run(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
    pre_branch = pre_branch.strip() if code == 0 else ""
    if pre_branch != "main":
        print(
            "ERROR: safe update requires branch 'main' "
            f"(current checkout: {pre_branch or 'detached HEAD'})."
        )
        return 1

    code, origin_url = run(["remote", "get-url", "origin"], repo)
    if code == 0 and origin_url.strip():
        cleaned_origin = origin_url.strip()
        if cleaned_origin.lower().startswith("ext::"):
            print("ERROR: refusing unsafe Git ext:: origin remote.")
            return 1
        if args.expected_origin.strip() and (
            _normalize_origin_url(cleaned_origin)
            != _normalize_origin_url(args.expected_origin)
        ):
            print(
                f"ERROR: origin remote {cleaned_origin!r} does not match expected "
                f"{args.expected_origin.strip()!r}."
            )
            return 1
    elif args.expected_origin.strip():
        print("ERROR: could not verify origin remote URL.")
        return 1

    # Fetch before stashing so a network/remote failure never strands local
    # edits in git stash.
    print("[sonder] fetching latest main...")
    code, out = run(["fetch", "origin", "main"], repo)
    if out:
        print(out)
    if code != 0:
        return 1

    if args.verify_signatures:
        code, out = run(["verify-commit", "origin/main"], repo)
        if out:
            print(out)
        if code != 0:
            print("ERROR: origin/main commit signature verification failed.")
            return 1

    code, status = run(["status", "--porcelain"], repo)
    if code != 0:
        print("ERROR: could not inspect local changes.\n%s" % status)
        return 1

    stash_sha = None
    if status.strip():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        # The tag makes this entry findable by content even if other processes
        # push their own stashes concurrently; the SHA pins the exact entry so
        # apply/drop can never touch someone else's stash.
        tag = "sonder-update-%s-%s" % (stamp, uuid.uuid4().hex[:12])
        print("[sonder] saving local edits before update...")
        code, out = run(
            [
                "stash",
                "push",
                "--include-untracked",
                "-m",
                "sonder gui update backup %s" % tag,
            ],
            repo,
        )
        print(out)
        if code != 0:
            print("ERROR: could not save local edits. Commit or move them, then retry.")
            return 1
        stash_sha = _find_stash_sha(repo, tag)
        if stash_sha is None:
            print(
                "ERROR: saved local edits but could not identify the stash entry. "
                "Refusing to continue; run: git stash list"
            )
            return 1

    print("[sonder] rebasing local checkout...")
    code, out = run(["rebase", "origin/main"], repo)
    print(out)
    if code != 0:
        if args.keep_failed_rebase:
            print(
                "ERROR: update failed; the rebase was left in progress as "
                "requested. Resolve it, or run: git rebase --abort"
            )
            if stash_sha:
                print("Your local edits are saved in git stash. Run: git stash list")
            return 1
        if _restore_after_failed_rebase(repo, pre_head, pre_branch, stash_sha):
            print(f"ERROR: update aborted; checkout restored to {pre_head}")
        return 1

    if stash_sha:
        print("[sonder] restoring saved local edits...")
        code, out = run(["stash", "apply", stash_sha], repo)
        print(out)
        if code != 0:
            print(
                "WARNING: updated to latest main, but saved local edits need "
                "manual conflict resolution."
            )
            print("Your backup stash was kept. Run: git stash list")
            return 2
        _drop_stash_by_sha(repo, stash_sha)

    print("[sonder] update complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
