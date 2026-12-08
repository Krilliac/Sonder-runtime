"""Bounded, read-only Git inspection for guarded Sonder workspaces.

Only fixed Git subcommands assembled by this module are executed.  Caller text
is never interpreted by a shell, repository hooks are not invoked, optional
index locks are disabled, and output is drained through a shared byte budget so
a large diff cannot grow the runtime process without bound.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone

import sonder_runtime.adapters.filesystem.file_ops as file_ops
from sonder_runtime.adapters import git_program_guard
from sonder_runtime.adapters import operator_attendance
from sonder_runtime.adapters.git_mutation_guard import guard_git_mutation
import sonder_logging


DEFAULT_TIMEOUT = 10
MAX_TIMEOUT = 30
DEFAULT_OUTPUT_BYTES = 128_000
MAX_OUTPUT_BYTES = 256_000
MAX_DIFF_CONTEXT = 20

# Updating the running source tree is deliberately narrower than ordinary Git
# project tools.  It is a local-developer convenience for this repository, not
# a general "pull whatever remote the model names" capability.
RUNTIME_UPDATE_REMOTE = "origin"
RUNTIME_UPDATE_BRANCH = "main"
RUNTIME_STASH_MESSAGE = "sonder runtime recovery"
# ``pop`` writes old edits back into the live runtime checkout, so it runs only
# when the operator typed this tool at the console (``operator_attendance``).
RUNTIME_STASH_TOOL = "runtime_source_stash"
# The stash commits ``save`` made in one checkout, kept in that checkout's own
# git directory, one record per line: the commit id, or ``applied <id>`` once
# ``pop`` has applied it and before its drop is confirmed.  The stash list is
# shared by every worktree of a repository and any caller can copy the message,
# so ``pop`` restores only a commit recorded here: a stash pushed from another
# worktree is never one.  An applied record is never applied again.
RUNTIME_STASH_LEDGER = "sonder-runtime-stashes"
WORKTREE_STASH_LEDGER = "sonder-worktree-stashes"
_RUNTIME_STASH_LEDGER_LIMIT = 64
_LEDGER_APPLIED = "applied "
_COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# ``git stash drop`` reports "Dropped stash@{n} (<commit id>)"; only the id is read (the words are translated).
_DROPPED_COMMIT = re.compile(r"\(([0-9a-f]{40}(?:[0-9a-f]{24})?)\)")
_SHARED_STASH_LOCKS_GUARD = threading.Lock()
_SHARED_STASH_LOCKS: dict[str, threading.Lock] = {}
_TRUSTED_RUNTIME_ORIGINS = frozenset({
    "https://github.com/krilliac/sonder-runtime",
    "git@github.com:krilliac/sonder-runtime",
    "ssh://git@github.com/krilliac/sonder-runtime",
})


class RuntimeStashStateError(ValueError):
    """``runtime_source_stash pop`` stopped because the stash list is not in the state it needs.

    A ``ValueError``, so every caller that reports a refused stash action reports these too.
    """


class RecoveryStashAlreadyApplied(RuntimeStashStateError):
    """The newest recorded recovery stash was applied by an earlier ``pop`` whose drop did not complete."""

    def __init__(self, commit, reference):
        self.commit = commit
        self.reference = reference
        super().__init__(
            "runtime stash pop already applied the recovery stash %s, but its drop failed and the entry is "
            "still in the stash list as %s; it is not applied twice. Once its changes are where you want "
            "them, drop that entry with git at a shell" % (commit, reference)
        )


class RecoveryStashDropMismatch(RuntimeStashStateError):
    """``git stash drop`` removed another entry than the recovery stash (or did not say which)."""

    def __init__(self, commit, dropped, *, restored):
        self.commit = commit
        self.dropped = dropped
        self.restored = restored
        if not dropped:
            detail = "did not name the entry it removed, so it could not be checked"
        elif restored:
            detail = "removed %s instead (the stash list changed in between); it was stored back at the top" % dropped
        else:
            detail = (
                "removed %s instead (the stash list changed in between) and it could not be stored back; "
                "restore it at a shell with git stash store %s" % (dropped, dropped)
            )
        super().__init__(
            "runtime stash pop applied the recovery stash %s, but git stash drop %s. The recovery stash is "
            "recorded as applied and will not be applied again" % (commit, detail)
        )


def _bounded_int(value, default, minimum, maximum):
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def _resolve_root(root, *, extra_roots="", bypass=False):
    resolved = file_ops.resolve_path(
        str(root or "."), extra_roots=extra_roots, bypass=bypass,
    )
    if not resolved.is_dir():
        raise ValueError("repository root is not a directory: %s" % resolved)
    return resolved


def _git_environment():
    # Git's ambient environment can redirect the repository/config/index or
    # inject command-line config entries. Start from a clean Git namespace and
    # add back only explicit noninteractive safety controls.
    env = {
        key: value for key, value in sonder_logging.child_environment().items()
        if not key.upper().startswith("GIT_") and key.upper() != "SSH_ASKPASS"
    }
    env.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        # SSH treats a closed stdin as a reason to fall back to an askpass
        # program when DISPLAY and SSH_ASKPASS are inherited.  Runtime update
        # checks must fail instead of executing that ambient helper or opening
        # a credential-manager prompt.  This still permits noninteractive
        # public-key authentication for the canonical GitHub remote.
        "SSH_ASKPASS_REQUIRE": "never",
        "GCM_INTERACTIVE": "never",
    })
    return env


def _drain_bounded(pipe, sink, budget, lock):
    try:
        while True:
            chunk = pipe.read(16_384)
            if not chunk:
                return
            with lock:
                budget["seen"] += len(chunk)
                take = min(len(chunk), budget["remaining"])
                if take:
                    sink.extend(chunk[:take])
                    budget["remaining"] -= take
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _terminate(proc):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_git(root, arguments, *, timeout=DEFAULT_TIMEOUT,
             max_output=DEFAULT_OUTPUT_BYTES):
    """Run one fixed Git argv with repository host programs neutralized.

    Every git_tools command goes through here, so ``status``/``diff`` never
    run a repository-chosen ``core.fsmonitor``, hook, filter, merge driver or
    textconv (see :mod:`git_program_guard`).  When the driver configuration
    cannot be read the command is refused, not run with a driver in place.
    """
    try:
        overrides = git_program_guard.neutralized_git_arguments(
            lambda probe: _spawn_git(root, probe, timeout=timeout, max_output=65_536),
        )
    except git_program_guard.GitProgramConfigError as exc:
        raise PermissionError("refusing to run git: %s" % exc) from exc
    return _spawn_git(
        root, [*overrides, *list(arguments)],
        timeout=timeout, max_output=max_output,
    )


def _spawn_git(root, arguments, *, timeout=DEFAULT_TIMEOUT,
               max_output=DEFAULT_OUTPUT_BYTES):
    """Run one fixed Git argv and return bounded decoded process evidence."""
    executable = shutil.which("git")
    if not executable:
        raise FileNotFoundError("git was not found on PATH")
    timeout = _bounded_int(timeout, DEFAULT_TIMEOUT, 1, MAX_TIMEOUT)
    max_output = _bounded_int(
        max_output, DEFAULT_OUTPUT_BYTES, 1, MAX_OUTPUT_BYTES,
    )
    command = [executable, "-C", str(root), *list(arguments)]
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    started = time.monotonic()
    proc = subprocess.Popen(
        command,
        cwd=str(root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=creationflags,
        start_new_session=os.name != "nt",
        env=_git_environment(),
    )
    budget = {"remaining": max_output, "seen": 0}
    lock = threading.Lock()
    stdout = bytearray()
    stderr = bytearray()
    readers = [
        threading.Thread(
            target=_drain_bounded,
            args=(proc.stdout, stdout, budget, lock),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_bounded,
            args=(proc.stderr, stderr, budget, lock),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate(proc)
    for reader in readers:
        reader.join(timeout=2)
    return {
        "command": command,
        "returncode": proc.returncode,
        "timed_out": timed_out,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "stdout": bytes(stdout).decode("utf-8", errors="replace"),
        "stderr": bytes(stderr).decode("utf-8", errors="replace"),
        "output_bytes": budget["seen"],
        "output_limit": max_output,
        "truncated": budget["seen"] > max_output,
    }


def _checked_git(root, arguments, *, timeout, max_output, operation):
    result = _run_git(
        root, arguments, timeout=timeout, max_output=max_output,
    )
    if result["timed_out"]:
        raise TimeoutError("git %s timed out after %s second(s)" % (
            operation, _bounded_int(timeout, DEFAULT_TIMEOUT, 1, MAX_TIMEOUT),
        ))
    if result["returncode"] != 0:
        detail = (result["stderr"] or result["stdout"]).strip()
        if result["truncated"]:
            detail += " [output truncated]"
        raise ValueError(
            "git %s failed (exit %s): %s" % (
                operation, result["returncode"], detail or "no diagnostic",
            )
        )
    return result


def _require_repository_root(root, *, timeout, max_output):
    result = _checked_git(
        root,
        ["rev-parse", "--path-format=absolute", "--show-toplevel"],
        timeout=timeout,
        max_output=min(max_output, 16_384),
        operation="root probe",
    )
    top_text = result["stdout"].strip()
    if not top_text:
        raise ValueError("git root probe returned no repository root")
    top = Path(top_text).resolve()
    if os.path.normcase(str(top)) != os.path.normcase(str(root.resolve())):
        raise PermissionError(
            "repository root must name the Git top-level; refusing upward "
            "discovery from %s to %s" % (root, top)
        )
    return top


def _parse_status(text):
    branch = ""
    oid = ""
    upstream = ""
    ahead = 0
    behind = 0
    entries = []
    for line in text.splitlines():
        if line.startswith("# branch.head "):
            branch = line[len("# branch.head "):].strip()
        elif line.startswith("# branch.oid "):
            oid = line[len("# branch.oid "):].strip()
        elif line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream "):].strip()
        elif line.startswith("# branch.ab "):
            fields = line.split()
            try:
                ahead = int(fields[-2].lstrip("+"))
                behind = abs(int(fields[-1]))
            except (IndexError, ValueError):
                pass
        elif line and not line.startswith("# "):
            entries.append(line)
    detached = branch == "(detached)"
    return {
        "branch": "" if detached else branch,
        "detached": detached,
        "oid": oid,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "clean": not entries,
        "change_count": len(entries),
        "entries": entries,
    }


def repo_status(root=".", *, timeout=DEFAULT_TIMEOUT,
                max_output=DEFAULT_OUTPUT_BYTES, extra_roots="", bypass=False):
    """Return bounded porcelain-v2 branch and worktree status evidence."""
    root = _resolve_root(root, extra_roots=extra_roots, bypass=bypass)
    top = _require_repository_root(root, timeout=timeout, max_output=max_output)
    result = _checked_git(
        top,
        [
            "-c", "color.ui=false", "--no-pager", "status",
            "--porcelain=v2", "--branch", "--untracked-files=all",
        ],
        timeout=timeout,
        max_output=max_output,
        operation="status",
    )
    parsed = _parse_status(result["stdout"])
    parsed.update({
        "root": str(top),
        "elapsed_ms": result["elapsed_ms"],
        "truncated": result["truncated"],
        "output_bytes": result["output_bytes"],
        "output_limit": result["output_limit"],
        "complete": not result["truncated"],
    })
    if result["truncated"]:
        # Absence of a change record in a truncated prefix proves nothing.
        parsed["clean"] = None
    return parsed


def _runtime_git_text(root, arguments, *, operation, timeout=DEFAULT_TIMEOUT):
    return _checked_git(
        root, arguments, timeout=timeout, max_output=16_384, operation=operation,
    )["stdout"].strip()


def _runtime_remote_url(root):
    return _runtime_git_text(
        root, ["remote", "get-url", RUNTIME_UPDATE_REMOTE],
        operation="remote URL probe",
    )


def runtime_checkout_commit(root, *, timeout=DEFAULT_TIMEOUT):
    """Return the commit loaded from a fixed runtime checkout.

    This is intentionally narrower than :func:`runtime_update_status`: it
    neither inspects a remote ref nor fetches.  The server snapshots it once
    during import so status can distinguish the bytes Python loaded from a
    later on-disk fast-forward that still requires a restart.
    """
    root = Path(root).resolve()
    top = _require_repository_root(root, timeout=timeout, max_output=16_384)
    return _runtime_git_text(top, ["rev-parse", "HEAD"], operation="runtime startup HEAD probe")


def _normalise_remote_url(value):
    return str(value or "").strip().rstrip("/").removesuffix(".git").casefold()


def _trusted_runtime_origin(value):
    return _normalise_remote_url(value) in _TRUSTED_RUNTIME_ORIGINS


def _runtime_fetch_arguments():
    """Return the fixed, configuration-neutral update fetch command.

    The canonical remote check prevents a substituted origin, but Git still
    reads repository configuration while it fetches.  Do not let a writable
    checkout turn a routine update check into credential-helper/askpass code
    execution, nor let a configured remote refspec create additional refs.
    A configured ``fetch.bundleURI`` would download (or read) a bundle and
    write ``refs/bundles/*`` before the remote is even contacted, so it is
    cleared too.  The explicit refspec below is the sole ref update this
    operation permits.
    """
    return [
        "-c", "remote.%s.uploadpack=" % RUNTIME_UPDATE_REMOTE,
        "-c", "core.sshCommand=",
        "-c", "credential.helper=",
        "-c", "core.askPass=",
        "-c", "fetch.bundleURI=",
        "fetch", "--no-tags", "--prune", "--refmap=", RUNTIME_UPDATE_REMOTE,
        "+refs/heads/%s:refs/remotes/%s/%s" % (
            RUNTIME_UPDATE_BRANCH, RUNTIME_UPDATE_REMOTE, RUNTIME_UPDATE_BRANCH,
        ),
    ]


def runtime_update_status(root, *, refresh=False, timeout=DEFAULT_TIMEOUT):
    """Return bounded source-tree update evidence for Sonder itself.

    Unlike :func:`repo_status`, this accepts only an already-selected runtime
    source root supplied by the host.  ``refresh`` fetches only ``origin/main``
    and never changes the worktree.
    """
    root = Path(root).resolve()
    top = _require_repository_root(root, timeout=timeout, max_output=16_384)
    remote_url = _runtime_remote_url(top)
    if refresh and not _trusted_runtime_origin(remote_url):
        raise PermissionError("runtime update check requires the canonical Sonder origin remote")
    if refresh:
        _checked_git(
            top,
            _runtime_fetch_arguments(),
            timeout=timeout, max_output=16_384, operation="update fetch",
        )
    local = _runtime_git_text(top, ["rev-parse", "HEAD"], operation="HEAD probe")
    remote_ref = "%s/%s" % (RUNTIME_UPDATE_REMOTE, RUNTIME_UPDATE_BRANCH)
    newest_commit = _runtime_git_text(
        top, ["rev-parse", "--verify", remote_ref], operation="remote HEAD probe",
    )
    counts = _runtime_git_text(
        top, ["rev-list", "--left-right", "--count", "HEAD...%s" % remote_ref],
        operation="update distance",
    ).split()
    if len(counts) != 2:
        raise ValueError("git update distance returned malformed output")
    try:
        ahead, behind = (int(counts[0]), int(counts[1]))
    except ValueError as exc:
        raise ValueError("git update distance returned non-numeric output") from exc
    status = repo_status(top, timeout=timeout, max_output=16_384, bypass=True)
    branch = status.get("branch") or ""
    if ahead and behind:
        state = "diverged"
    elif ahead:
        state = "ahead"
    elif behind:
        state = "behind"
    else:
        state = "current"
    return {
        "root": str(top),
        "branch": branch,
        "installed_commit": local,
        "installed_commit_time": _runtime_git_text(
            top, ["show", "-s", "--no-show-signature", "--format=%cI", "HEAD"],
            operation="installed commit time",
        ),
        "newest_commit": newest_commit,
        "newest_commit_time": _runtime_git_text(
            top, ["show", "-s", "--no-show-signature", "--format=%cI", remote_ref],
            operation="remote commit time",
        ),
        "ahead": ahead,
        "behind": behind,
        "state": state,
        "clean": status.get("clean") is True,
        "remote": remote_url,
        "trusted_remote": _trusted_runtime_origin(remote_url),
        # A cached remote-tracking ref is useful at REPL startup, but it is not
        # proof that the network's current origin/main has been observed. Keep
        # that distinction in structured data so renderers never present a
        # stale cache as a freshly checked update verdict.
        "remote_ref_refreshed": bool(refresh),
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def runtime_update(root, *, timeout=MAX_TIMEOUT):
    """Fast-forward this verified clean source checkout to ``origin/main``.

    Hooks are disabled and no merge/rebase/conflict resolution is attempted.
    Callers must restart the running process after a successful update.
    The status probe and the fast-forward run under the per-worktree Git
    mutation guard, so no concurrent host mutation can change the tree
    between the check and the act.
    """
    root = Path(root).resolve()
    with guard_git_mutation(root, "runtime_update"):
        return _runtime_update_unguarded(root, timeout=timeout)


def _runtime_update_unguarded(root, *, timeout):
    top = _require_repository_root(root, timeout=timeout, max_output=16_384)
    if not _trusted_runtime_origin(_runtime_remote_url(top)):
        raise PermissionError("runtime update requires the canonical Sonder origin remote")
    before = runtime_update_status(top, refresh=True, timeout=timeout)
    if before["branch"] != RUNTIME_UPDATE_BRANCH:
        raise PermissionError(
            "runtime update requires branch %r (current checkout: %r); "
            "switch the clean canonical checkout to %r, then retry"
            % (RUNTIME_UPDATE_BRANCH, before["branch"] or "detached HEAD", RUNTIME_UPDATE_BRANCH)
        )
    if not before["clean"]:
        raise PermissionError("runtime update refuses a dirty source checkout")
    if before["ahead"]:
        raise PermissionError("runtime update refuses local commits; reconcile them manually")
    if before["state"] == "current":
        return {"updated": False, "before": before, "after": before}
    hooks_path = str(Path(before["root"]) / ".sonder-disabled-git-hooks")
    _checked_git(
        Path(before["root"]),
        [
         "-c", "core.hooksPath=" + hooks_path,
         "-c", "core.sshCommand=",
         "merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", "--no-verify-signatures",
         "%s/%s" % (RUNTIME_UPDATE_REMOTE, RUNTIME_UPDATE_BRANCH)],
        timeout=timeout, max_output=64_000, operation="fast-forward update",
    )
    after = runtime_update_status(root, refresh=False, timeout=timeout)
    return {"updated": True, "before": before, "after": after}


def _require_runtime_checkout(root, *, timeout):
    """Resolve the one checkout runtime-maintenance may ever modify."""
    top = _require_repository_root(Path(root).resolve(), timeout=timeout, max_output=16_384)
    if not _trusted_runtime_origin(_runtime_remote_url(top)):
        raise PermissionError("runtime recovery requires the canonical Sonder origin remote")
    branch = _runtime_git_text(top, ["branch", "--show-current"], operation="branch probe")
    if branch != RUNTIME_UPDATE_BRANCH:
        raise PermissionError(
            "runtime recovery requires branch %r (current checkout: %r)"
            % (RUNTIME_UPDATE_BRANCH, branch or "detached HEAD")
        )
    return top


def _runtime_mutation_arguments(root, subcommand):
    """Keep checkout filters and hooks inert for runtime recovery actions."""
    hooks_path = str(Path(root) / ".sonder-disabled-git-hooks")
    return [
        "-c", "core.hooksPath=" + hooks_path,
        "-c", "core.sshCommand=",
        *subcommand,
    ]


def _stash_entries(top, *, timeout):
    """Every stash entry as ``(reference, commit id, subject)``, newest first."""
    listed = _checked_git(
        top,
        ["stash", "list", "--no-show-signature", "--format=%gd%x00%H%x00%gs"],
        timeout=timeout, max_output=64_000, operation="stash list",
    )
    entries = []
    for line in listed["stdout"].splitlines():
        fields = line.strip().split("\x00", 2)
        if len(fields) == 3 and fields[0] and fields[1]:
            entries.append((fields[0], fields[1], fields[2]))
    return entries


def _stash_ledger(top, *, timeout):
    """The ledger file in this checkout's own git directory (``RUNTIME_STASH_LEDGER``)."""
    git_dir = _runtime_git_text(
        top, ["rev-parse", "--absolute-git-dir"], operation="git directory probe", timeout=timeout,
    )
    if not git_dir:
        raise ValueError("git directory probe returned no directory")
    return Path(git_dir) / RUNTIME_STASH_LEDGER


def _ledger_records(ledger):
    """``{commit id: applied}`` for each record in ``ledger``, oldest first; empty when it is missing or unreadable."""
    try:
        text = ledger.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return {}
    records = {}
    for line in (item.strip() for item in text.splitlines()):
        applied = line.startswith(_LEDGER_APPLIED)
        commit = line[len(_LEDGER_APPLIED):] if applied else line
        if _COMMIT_ID.fullmatch(commit):
            records[commit] = applied
    return records


def _write_ledger_records(ledger, records):
    """Replace ``ledger`` with ``records`` (the newest ``_RUNTIME_STASH_LEDGER_LIMIT``), atomically."""
    kept = list(records.items())[-_RUNTIME_STASH_LEDGER_LIMIT:]
    temporary = ledger.with_name(ledger.name + ".tmp")
    temporary.write_text(
        "".join((_LEDGER_APPLIED if applied else "") + commit + "\n" for commit, applied in kept),
        encoding="ascii",
    )
    os.replace(temporary, ledger)


def _recovery_stashes(top, *, timeout):
    """``(reference, commit id, applied)`` of each recovery stash this checkout's ``save`` recorded, newest first."""
    records = _ledger_records(_stash_ledger(top, timeout=timeout))
    return [
        (reference, commit, records[commit])
        for reference, commit, subject in _stash_entries(top, timeout=timeout)
        if RUNTIME_STASH_MESSAGE in subject and commit in records
    ]


def recorded_recovery_stash_at(root, selector="stash@{0}", *, timeout=DEFAULT_TIMEOUT):
    """The commit id ``selector`` names when it is a recovery stash ``save`` recorded, else ``""``.

    The stash list is shared by every worktree of a repository, so the ledger
    of every worktree counts: the common directory's own and each
    ``worktrees/<name>`` one.  ``""`` when there is no such stash entry.
    Raises ``ValueError``, ``PermissionError`` or ``TimeoutError`` when git
    cannot answer, so a caller can refuse instead of guessing.
    """
    commit = stash_commit_at(root, selector=selector, timeout=timeout)
    if not commit:
        return ""
    common = _git_common_dir(root, timeout=timeout)
    ledgers = [common / RUNTIME_STASH_LEDGER, *(common / "worktrees").glob("*/" + RUNTIME_STASH_LEDGER)]
    return commit if any(commit in _ledger_records(ledger) for ledger in ledgers) else ""


def _git_common_dir(root, *, timeout=DEFAULT_TIMEOUT):
    common = _runtime_git_text(
        Path(root), ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        operation="common directory probe", timeout=timeout,
    )
    if not common:
        raise ValueError("git common directory probe returned no directory")
    return Path(common)


_STASH_LOCK_FILE = ".sonder-stash.lock"


@contextlib.contextmanager
def _cross_process_stash_file_lock(lock_path: Path, *, timeout: float = DEFAULT_TIMEOUT):
    """Acquire an OS file lock on *lock_path* across processes sharing a git common dir."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            # Ensure at least 1 byte exists for msvcrt.locking region [0, 1).
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for shared git stash lock") from None
                    time.sleep(0.02)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for shared git stash lock") from None
                    time.sleep(0.02)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


@contextlib.contextmanager
def shared_stash_lock(root, *, timeout=DEFAULT_TIMEOUT):
    """Serialize stash mutations across threads and processes sharing a git common dir."""
    common = _git_common_dir(root, timeout=timeout)
    resolved = common.resolve()
    key = os.path.normcase(str(resolved))
    with _SHARED_STASH_LOCKS_GUARD:
        lock = _SHARED_STASH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SHARED_STASH_LOCKS[key] = lock
    if not lock.acquire(timeout=max(0.1, float(timeout))):
        raise TimeoutError("timed out waiting for in-process git stash lock")
    try:
        with _cross_process_stash_file_lock(resolved / _STASH_LOCK_FILE, timeout=timeout):
            yield
    finally:
        lock.release()


def _worktree_stash_ledger(root, *, timeout=DEFAULT_TIMEOUT):
    """The ``git_stash`` ledger file in ``root``'s own worktree git directory."""
    git_dir = _runtime_git_text(
        Path(root), ["rev-parse", "--absolute-git-dir"],
        operation="git directory probe", timeout=timeout,
    )
    if not git_dir:
        raise ValueError("git directory probe returned no directory")
    return Path(git_dir) / WORKTREE_STASH_LEDGER


def stash_entries(root, *, timeout=DEFAULT_TIMEOUT):
    """Return ``(reference, commit, subject)`` tuples for ``root``'s shared stash list, newest first."""
    return _stash_entries(Path(root), timeout=timeout)


def stash_commit_at(root, selector="stash@{0}", *, timeout=DEFAULT_TIMEOUT):
    """Return the commit id ``selector`` currently names, or ``""`` when absent."""
    named = _run_git(
        Path(root), ["rev-parse", "-q", "--verify", selector + "^{commit}"],
        timeout=timeout, max_output=16_384,
    )
    if named["timed_out"]:
        raise TimeoutError("git stash probe timed out")
    commit = named["stdout"].strip()
    if named["returncode"] != 0 or not _COMMIT_ID.fullmatch(commit):
        return ""
    return commit


def head_commit(root, *, timeout=DEFAULT_TIMEOUT):
    """Return ``HEAD`` commit id for ``root``."""
    return _runtime_git_text(Path(root), ["rev-parse", "HEAD"], operation="HEAD probe", timeout=timeout)


def stash_parent_commit(root, commit, *, timeout=DEFAULT_TIMEOUT):
    """Return ``commit^1`` (the base ``HEAD`` of a stash commit)."""
    return _runtime_git_text(
        Path(root), ["rev-parse", "--verify", commit + "^1"],
        operation="stash parent probe", timeout=timeout,
    )


def worktree_count(root, *, timeout=DEFAULT_TIMEOUT):
    """Return the number of worktrees sharing ``root``'s repository."""
    listed = _checked_git(
        Path(root),
        ["worktree", "list", "--porcelain"],
        timeout=timeout, max_output=64_000, operation="worktree list",
    )
    count = sum(1 for line in listed["stdout"].splitlines() if line.startswith("worktree "))
    if count < 1:
        raise ValueError("git worktree list returned no worktrees")
    return count


def record_worktree_stash(root, commit, *, timeout=DEFAULT_TIMEOUT):
    """Record ``commit`` in ``root``'s per-worktree ``git_stash`` ledger."""
    if not _COMMIT_ID.fullmatch(str(commit or "")):
        raise ValueError("invalid stash commit id: %r" % (commit,))
    ledger = _worktree_stash_ledger(root, timeout=timeout)
    records = _ledger_records(ledger)
    records.pop(commit, None)
    records[commit] = False
    _write_ledger_records(ledger, records)


def forget_worktree_stash(root, commit, *, timeout=DEFAULT_TIMEOUT):
    """Remove ``commit`` from ``root``'s per-worktree ``git_stash`` ledger if present."""
    ledger = _worktree_stash_ledger(root, timeout=timeout)
    records = _ledger_records(ledger)
    if commit in records:
        records.pop(commit, None)
        _write_ledger_records(ledger, records)


def select_worktree_stash(root, *, timeout=DEFAULT_TIMEOUT):
    """Select the stash entry ``git_stash`` may pop or drop from ``root``.

    Returns ``(verdict, selector, commit, detail)`` where ``verdict`` is
    ``"ok"``, ``"recovery"`` (runtime recovery stash), or ``"shared"``
    (empty stash list, foreign worktree stash, or unrecorded stash in a
    multi-worktree repository).
    """
    entries = _stash_entries(Path(root), timeout=timeout)
    common = _git_common_dir(root, timeout=timeout)
    recovery_ledgers = [common / RUNTIME_STASH_LEDGER, *(common / "worktrees").glob("*/" + RUNTIME_STASH_LEDGER)]
    recovery_commits = {commit for ledger in recovery_ledgers for commit in _ledger_records(ledger)}
    own_ledger = _worktree_stash_ledger(root, timeout=timeout)
    own_commits = set(_ledger_records(own_ledger))

    for reference, commit, _ in entries:
        if commit in own_commits:
            if commit in recovery_commits:
                return "recovery", reference, commit, ""
            return "ok", reference, commit, "recorded"

    if entries and entries[0][1] in recovery_commits:
        return "recovery", entries[0][0], entries[0][1], ""

    if not entries:
        return "shared", "", "", "stash list is empty; no stash entry is recorded for this worktree"

    top_ref, top_commit, _ = entries[0]
    own_norm = os.path.normcase(str(own_ledger.resolve()))
    wt_ledgers = [common / WORKTREE_STASH_LEDGER, *(common / "worktrees").glob("*/" + WORKTREE_STASH_LEDGER)]
    foreign_commits = {
        commit
        for ledger in wt_ledgers
        if os.path.normcase(str(ledger.resolve())) != own_norm
        for commit in _ledger_records(ledger)
    }
    if top_commit in foreign_commits:
        return "shared", top_ref, top_commit, "%s (%s) belongs to another worktree" % (top_ref, top_commit)

    count = worktree_count(root, timeout=timeout)
    if count > 1:
        return (
            "shared",
            top_ref,
            top_commit,
            "no stash entry recorded by this worktree and %d worktrees share the stash list (%s is unrecorded)"
            % (count, top_ref),
        )
    return "ok", top_ref, top_commit, "single_worktree_unrecorded"


def runtime_stash_status(root, *, timeout=DEFAULT_TIMEOUT):
    """Return bounded, content-free recovery readiness and stash metadata.

    Only stashes this checkout's ``save`` made and recorded are exposed here
    (``RUNTIME_STASH_LEDGER``).  A caller must never mistake an unrelated
    developer stash, or one pushed with a copied message from another
    worktree, for a Sonder recovery checkpoint, particularly because ``pop``
    both restores and drops its selected stash.
    """
    top = _require_runtime_checkout(root, timeout=timeout)
    status = repo_status(top, timeout=timeout, max_output=16_384, bypass=True)
    entries = _recovery_stashes(top, timeout=timeout)
    return {
        "root": str(top),
        "branch": status.get("branch") or "",
        "clean": status.get("clean") is True,
        "change_count": int(status.get("change_count") or 0),
        "stash_count": len(entries),
        "top": entries[0][0] if entries else "",
    }


def runtime_stash(root, action, *, timeout=MAX_TIMEOUT):
    """Save or restore the most recent source-recovery stash for canonical main.

    This is purposefully not a general Git stash wrapper: actions, message,
    checkout, and stash selector are all fixed by the host.  ``pop`` requires
    an empty checkout to avoid merging an old recovery into fresh local edits,
    the operator at the console (``RUNTIME_STASH_TOOL`` attended), and a stash
    that ``save`` recorded in this checkout.  Raises ``PermissionError`` for
    an unattended ``pop``, :class:`RecoveryStashAlreadyApplied` when the
    newest recorded stash was applied by a pop whose drop failed, and
    :class:`RecoveryStashDropMismatch` when the drop removed another entry.
    """
    selected = str(action or "").strip().lower().replace("_", "-")
    if selected not in {"save", "save-untracked", "pop"}:
        raise ValueError("runtime stash action must be save, save-untracked, or pop")
    if selected == "pop" and not operator_attendance.attended_for(RUNTIME_STASH_TOOL):
        raise PermissionError(
            "runtime stash pop writes old edits into the live Sonder runtime checkout; it runs only "
            "when the operator types /stash pop or /%s action=pop at the console" % RUNTIME_STASH_TOOL
        )
    with guard_git_mutation(Path(root).resolve(), "runtime_stash_%s" % selected):
        return _runtime_stash_unguarded(root, selected, timeout=timeout)


def _runtime_stash_save(top, selected, *, timeout):
    """Push the recovery stash under a one-off message and record its commit id in the ledger."""
    message = "%s %s" % (RUNTIME_STASH_MESSAGE, secrets.token_hex(8))
    command = ["stash", "push", "--message", message]
    if selected == "save-untracked":
        command.append("--include-untracked")
    _checked_git(
        top,
        _runtime_mutation_arguments(top, command),
        timeout=timeout, max_output=64_000, operation="stash save",
    )
    created = [commit for _, commit, subject in _stash_entries(top, timeout=timeout) if message in subject]
    if len(created) != 1:
        raise ValueError(
            "runtime stash saved the changes but could not identify the new stash, so it was not "
            "recorded for /stash pop; restore it with git stash at the console"
        )
    ledger = _stash_ledger(top, timeout=timeout)
    records = _ledger_records(ledger)
    records[created[0]] = False
    _write_ledger_records(ledger, records)


def _drop_recorded_stash(top, commit, *, timeout):
    """Drop the stash entry holding ``commit``, checking which entry git removed.

    ``git stash drop`` takes only ``stash@{n}``, read from a list taken just
    before; a stash pushed or dropped from another worktree in between shifts
    the indices of the shared list, so ``stash@{n}`` can name another entry by
    the time git runs.  The commit git reports dropping is compared with
    ``commit``; another entry is stored back (at the top of the list) and
    :class:`RecoveryStashDropMismatch` is raised, as it is when git names no
    commit.  Nothing to do when ``commit`` is no longer in the list.
    """
    entries = _stash_entries(top, timeout=timeout)
    current = next((reference for reference, entry, _ in entries if entry == commit), "")
    if not current:
        return
    result = _checked_git(
        top,
        _runtime_mutation_arguments(top, ["stash", "drop", current]),
        timeout=timeout, max_output=64_000, operation="stash drop",
    )
    named = _DROPPED_COMMIT.search(result["stdout"] + "\n" + result["stderr"])
    dropped = named.group(1) if named else ""
    if dropped == commit:
        return
    if not dropped:
        raise RecoveryStashDropMismatch(commit, "", restored=False)
    subject = next((text for _, entry, text in entries if entry == dropped), "")
    try:
        if not subject:
            subject = _runtime_git_text(
                top, ["show", "-s", "--no-show-signature", "--format=%s", dropped],
                operation="stash subject probe", timeout=timeout,
            )
        _checked_git(
            top,
            _runtime_mutation_arguments(top, ["stash", "store", "--message", subject or dropped, dropped]),
            timeout=timeout, max_output=16_384, operation="stash store",
        )
    except (OSError, ValueError, PermissionError, TimeoutError) as exc:
        raise RecoveryStashDropMismatch(commit, dropped, restored=False) from exc
    raise RecoveryStashDropMismatch(commit, dropped, restored=True)


def _runtime_stash_pop(top, before, *, timeout):
    """Apply the newest recorded recovery stash by commit id, mark it applied, then drop its entry and its record."""
    stashes = _recovery_stashes(top, timeout=timeout)
    if not stashes:
        raise ValueError(
            "runtime stash pop requires an existing recovery stash saved by runtime_source_stash in this checkout"
        )
    reference, commit, applied = stashes[0]
    if applied:
        raise RecoveryStashAlreadyApplied(commit, reference)
    if not before["clean"]:
        raise PermissionError("runtime stash pop requires a clean source checkout")
    # Applied by commit id, not by stash@{n}: a stash pushed from another worktree in the
    # meantime shifts the indices of the shared list but cannot change what a commit id names.
    # The drop has only stash@{n}, so _drop_recorded_stash checks what it removed.
    _checked_git(
        top,
        _runtime_mutation_arguments(top, ["stash", "apply", commit]),
        timeout=timeout, max_output=64_000, operation="stash pop",
    )
    ledger = _stash_ledger(top, timeout=timeout)
    records = _ledger_records(ledger)
    records[commit] = True
    _write_ledger_records(ledger, records)
    _drop_recorded_stash(top, commit, timeout=timeout)
    records = _ledger_records(ledger)
    records.pop(commit, None)
    _write_ledger_records(ledger, records)


def _runtime_stash_unguarded(root, selected, *, timeout):
    top = _require_runtime_checkout(root, timeout=timeout)
    before = runtime_stash_status(top, timeout=timeout)
    if selected.startswith("save"):
        if before["clean"]:
            return {"action": selected, "changed": False, "before": before, "after": before}
        _runtime_stash_save(top, selected, timeout=timeout)
    else:
        _runtime_stash_pop(top, before, timeout=timeout)
    return {
        "action": selected,
        "changed": True,
        "before": before,
        "after": runtime_stash_status(top, timeout=timeout),
    }


def _resolve_diff_path(root, path, *, extra_roots):
    raw = str(path or "").strip()
    if not raw:
        return ""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    authorized_roots = str(root)
    if extra_roots:
        authorized_roots += os.pathsep + str(extra_roots)
    # Validate the parent physically, but preserve the final lexical component.
    # A tracked symlink is a Git entry in its own right: resolving its target
    # changes the pathspec and can incorrectly reject a safe link to outside.
    resolved_parent = file_ops.resolve_repository_read_path(
        str(candidate.parent),
        allow_workspace_root=True,
        reject_sensitive=True,
        extra_roots=authorized_roots,
    )
    try:
        parent_relative = resolved_parent.relative_to(root)
    except ValueError as exc:
        raise PermissionError("diff path is outside the repository root") from exc
    basename = candidate.name
    if not basename or basename in {".", ".."}:
        raise ValueError("diff path must name a repository entry")
    lowered = basename.casefold()
    if (
        file_ops._is_secret_path(Path(basename))
        or lowered in {str(name).casefold() for name in file_ops.CONTROL_CONFIG_FILES}
        or lowered in {"memory.db", "memory.db-wal", "memory.db-shm"}
    ):
        raise PermissionError("diff path is secret or control state")
    relative = parent_relative / basename
    return relative.as_posix()


_DIFF_PATHSPEC_CHUNK = 200
_DIFF_STATUS_LETTERS = frozenset("ACDMTUXB")
_DIFF_SECTION_MARKERS = ("diff --git ", "diff --cc ", "diff --combined ")
_C_ESCAPES = {
    "a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
    "v": "\v", "\\": "\\", '"': '"',
}


def _valid_diff_status(status):
    if len(status) == 1:
        return status in _DIFF_STATUS_LETTERS
    return status[:1] in ("R", "C") and status[1:].isdigit()


def _diff_changed_paths(top, scope, *, staged, timeout):
    """List the changed paths as groups; a rename or copy links both sides."""
    arguments = [
        "-c", "color.ui=false", "-c", "core.pager=cat",
        "--no-pager", "--literal-pathspecs", "diff", "--no-ext-diff",
        "--no-textconv", "-M", "-C", "--name-status", "-z",
    ]
    if staged is True:
        arguments.append("--cached")
    arguments.append("--")
    if scope:
        arguments.append(scope)
    result = _checked_git(
        top, arguments, timeout=timeout, max_output=MAX_OUTPUT_BYTES,
        operation="diff path listing",
    )
    if result["truncated"]:
        raise ValueError("diff changes too many paths to screen for secrets")
    tokens = result["stdout"].split(chr(0))
    if tokens and not tokens[-1]:
        tokens.pop()
    groups = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        if not _valid_diff_status(status):
            raise ValueError("unparseable git diff path listing")
        width = 2 if status[:1] in ("R", "C") else 1
        group = tokens[index + 1:index + 1 + width]
        if len(group) != width or not all(group):
            raise ValueError("unparseable git diff path listing")
        groups.append(group)
        index += 1 + width
    return groups


def _screen_diff_paths(top, groups, *, extra_roots):
    """Split changed paths into allowed and withheld with the shared predicate.

    A group (rename or copy) is allowed only when every path in it is allowed,
    so moving a secret to or from an ordinary name never exposes its contents.
    A name that did not decode as UTF-8 is withheld: it cannot be matched
    byte for byte against the patch headers.
    """
    allowed = set()
    withheld = set()
    with file_ops.read_policy_snapshot():
        for group in groups:
            ok = True
            for name in group:
                if "�" in name:
                    ok = False
                    continue
                try:
                    _resolve_diff_path(top, name, extra_roots=extra_roots)
                except (PermissionError, ValueError, OSError):
                    ok = False
            (allowed if ok else withheld).update(group)
    return allowed - withheld, withheld


def _unquote_c_path(text, start):
    """Parse one C-quoted git path at ``text[start]``; return (path, end)."""
    if text[start:start + 1] != '"':
        raise ValueError("not a quoted path")
    out = bytearray()
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '"':
            return out.decode("utf-8"), index + 1
        if char != "\\":
            out.extend(char.encode("utf-8"))
            index += 1
            continue
        index += 1
        if index >= len(text):
            break
        char = text[index]
        if char in "01234567":
            digits = text[index:index + 3]
            if len(digits) != 3 or any(d not in "01234567" for d in digits):
                raise ValueError("bad octal escape")
            value = int(digits, 8)
            if value > 255:
                raise ValueError("bad octal escape")
            out.append(value)
            index += 3
        elif char in _C_ESCAPES:
            out.extend(_C_ESCAPES[char].encode("ascii"))
            index += 1
        else:
            raise ValueError("unknown escape")
    raise ValueError("unterminated quoted path")


def _section_path(header):
    """Return the single path a ``diff --git``/``--cc`` header names, or None."""
    try:
        if header.startswith("diff --git "):
            rest = header[len("diff --git "):]
            if rest.startswith('"'):
                first, end = _unquote_c_path(rest, 0)
                if rest[end:end + 1] != " ":
                    return None
                second, end = _unquote_c_path(rest, end + 1)
                if end != len(rest):
                    return None
            else:
                length, odd = divmod(len(rest) - 5, 2)
                if odd or length < 1:
                    return None
                first = rest[:2 + length]
                second = rest[3 + length:]
                if rest[2 + length:3 + length] != " ":
                    return None
            if not first.startswith("a/") or not second.startswith("b/"):
                return None
            return first[2:] if first[2:] == second[2:] else None
        for marker in ("diff --cc ", "diff --combined "):
            if header.startswith(marker):
                rest = header[len(marker):]
                if rest.startswith('"'):
                    path, end = _unquote_c_path(rest, 0)
                    return path if end == len(rest) else None
                return rest or None
    except (ValueError, UnicodeDecodeError):
        return None
    return None


def _filter_diff_sections(text, allowed):
    """Keep only patch sections whose exact path is in ``allowed``.

    Returns ``(kept_text, dropped_paths, unparseable_count)``.  Anything that
    cannot be parsed exactly is dropped (fail closed).
    """
    kept = []
    dropped = []
    unparseable = 0
    sections = []
    current = None
    # Split on "\n" only. git ends patch lines with "\n", but str.splitlines also breaks on
    # "\r", "\f", "\x1c"-"\x1e", "\x85", "\u2028" and "\u2029", which file content can carry,
    # and that would let a hunk line start a forged section header.
    pieces = text.split("\n")
    lines = [piece + "\n" for piece in pieces[:-1]] + ([pieces[-1]] if pieces[-1] else [])
    for line in lines:
        if line.startswith(_DIFF_SECTION_MARKERS):
            current = [line]
            sections.append(current)
        elif current is None:
            if line.strip():
                unparseable += 1
        else:
            current.append(line)
    for section in sections:
        path = _section_path(section[0].rstrip("\r\n"))
        if path is None:
            unparseable += 1
        elif path in allowed:
            kept.extend(section)
        else:
            dropped.append(path)
    return "".join(kept), dropped, unparseable


def repo_diff(root=".", *, staged=False, path="", context=3,
              timeout=DEFAULT_TIMEOUT, max_output=DEFAULT_OUTPUT_BYTES,
              extra_roots="", bypass=False):
    """Return a bounded working-tree or staged diff with optional path scope.

    Changed paths are listed first and screened with the same secret/control
    predicate that guards an explicit ``path``; only allowed paths reach the
    real diff, every patch section is re-checked against the allowed set (a
    pathspec also matches a directory's contents), and ``withheld`` reports
    how many paths were left out.
    """
    root = _resolve_root(root, extra_roots=extra_roots, bypass=bypass)
    top = _require_repository_root(root, timeout=timeout, max_output=max_output)
    relative = _resolve_diff_path(top, path, extra_roots=extra_roots)
    context = _bounded_int(context, 3, 0, MAX_DIFF_CONTEXT)
    groups = _diff_changed_paths(top, relative, staged=staged, timeout=timeout)
    allowed, withheld_names = _screen_diff_paths(
        top, groups, extra_roots=extra_roots,
    )
    base = [
        "-c", "color.ui=false", "-c", "core.pager=cat",
        "--no-pager", "--literal-pathspecs", "diff", "--no-ext-diff",
        "--no-textconv", "--no-renames",
        "--unified=%d" % context,
    ]
    if staged is True:
        base.append("--cached")
    base.append("--")
    pieces = []
    elapsed_ms = 0
    used = 0
    truncated = False
    unparseable = 0
    surprise = set()
    ordered = sorted(allowed)
    # Never run a diff with an empty pathspec list: that means "everything".
    for start in range(0, len(ordered), _DIFF_PATHSPEC_CHUNK):
        remaining = max_output - used
        if remaining <= 0:
            truncated = True
            break
        part = _checked_git(
            top, base + ordered[start:start + _DIFF_PATHSPEC_CHUNK],
            timeout=timeout, max_output=remaining, operation="diff",
        )
        text, dropped, bad = _filter_diff_sections(part["stdout"], allowed)
        pieces.append(text)
        surprise.update(dropped)
        unparseable += bad
        elapsed_ms += part["elapsed_ms"]
        used += part["output_bytes"]
        if part["truncated"]:
            truncated = True
            break
    withheld = (
        len(withheld_names) + len(surprise - withheld_names) + unparseable
    )
    return {
        "root": str(top),
        "staged": staged is True,
        "path": relative,
        "context": context,
        "diff": "".join(pieces),
        "withheld": withheld,
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
        "output_bytes": used,
        "output_limit": max_output,
    }
