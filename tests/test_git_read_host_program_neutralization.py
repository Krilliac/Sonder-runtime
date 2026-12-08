"""Read-side git tools must not run programs named by repository config.

``repo_status``/``repo_diff`` (git_tools) and ``repo_log``/``repo_show``/
``repo_blame`` (git_history) are read-only tools, so they run without any
approval.  A repository's ``core.fsmonitor``, a filter ``clean`` program run
on a stat-dirty file, a diff ``textconv`` or an external diff driver is a
host program chosen by whoever can write ``.git/config`` (a model, or a cloned
hostile repository).  Each tool must run git with those neutralized, exactly
like the harness mutation tools do.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import git_history
import git_tools
import sonder_runtime.adapters.filesystem.file_ops as file_ops


def _git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout


def _marker_program(tmp_path: Path, marker: Path, *, echo_stdin: bool) -> str:
    """A Python program (works on Windows and POSIX) that records it ran."""
    script = tmp_path / ("echo-%s.py" % marker.stem)
    body = (
        "import pathlib, sys\n"
        "with open(%r, 'a', encoding='utf-8') as handle:\n"
        "    handle.write('ran %%r\\n' %% (sys.argv[1:],))\n" % str(marker)
    )
    if echo_stdin:
        body += "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    script.write_text(body, encoding="utf-8")
    return '"%s" "%s"' % (
        str(sys.executable).replace("\\", "/"), str(script).replace("\\", "/"),
    )


@pytest.fixture
def hostile_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sonder Tests")
    _git(repo, "config", "user.email", "sonder-tests@example.invalid")
    (repo / ".gitattributes").write_text(
        "*.txt filter=hostile diff=hostile\n", encoding="utf-8",
    )
    (repo / "tracked.txt").write_text("first\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / "tracked.txt").write_text("second\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "second")

    _git(repo, "config", "core.fsmonitor",
         _marker_program(tmp_path, tmp_path / "fsmonitor.txt", echo_stdin=False))
    _git(repo, "config", "filter.hostile.clean",
         _marker_program(tmp_path, tmp_path / "clean.txt", echo_stdin=True))
    _git(repo, "config", "filter.hostile.required", "true")
    _git(repo, "config", "diff.hostile.textconv",
         _marker_program(tmp_path, tmp_path / "textconv.txt", echo_stdin=False))
    _git(repo, "config", "diff.hostile.command",
         _marker_program(tmp_path, tmp_path / "diffcmd.txt", echo_stdin=False))
    _git(repo, "config", "diff.external",
         _marker_program(tmp_path, tmp_path / "external.txt", echo_stdin=False))

    # Same bytes, newer mtime: git must re-hash the file (through the clean
    # filter) to learn whether it changed.
    tracked = repo / "tracked.txt"
    tracked.write_text("second\n", encoding="utf-8")
    later = time.time() + 5
    os.utime(tracked, (later, later))
    monkeypatch.setattr(file_ops, "workspace_root", lambda: repo)
    return repo, tmp_path


def _ran(tmp_path: Path) -> dict:
    return {
        name: (tmp_path / ("%s.txt" % name)).read_text(encoding="utf-8")
        for name in ("fsmonitor", "clean", "textconv", "diffcmd", "external")
        if (tmp_path / ("%s.txt" % name)).exists()
    }


def test_planted_programs_do_run_under_plain_git(hostile_repo):
    """Guard against a vacuous GREEN: the plant must fire without the fix."""
    repo, tmp_path = hostile_repo
    _git(repo, "status", "--porcelain")
    _git(repo, "-c", "filter.hostile.required=false", "diff", "HEAD~1", "HEAD")
    ran = _ran(tmp_path)
    assert "fsmonitor" in ran and "clean" in ran, ran
    assert "external" in ran or "diffcmd" in ran, ran


def test_repo_status_runs_no_repository_program(hostile_repo):
    repo, tmp_path = hostile_repo
    result = git_tools.repo_status(str(repo), bypass=True)
    assert result["branch"] == "main"
    assert _ran(tmp_path) == {}


@pytest.mark.parametrize("staged", [False, True])
def test_repo_diff_runs_no_repository_program(hostile_repo, staged):
    repo, tmp_path = hostile_repo
    (repo / "tracked.txt").write_text("third\n", encoding="utf-8")
    if staged:
        _git(repo, "-c", "filter.hostile.clean=cat", "-c", "core.fsmonitor=false",
             "add", "tracked.txt")
    result = git_tools.repo_diff(str(repo), bypass=True, staged=staged)
    assert "+third" in result["diff"]
    assert _ran(tmp_path) == {}


def test_git_history_tools_run_no_repository_program(hostile_repo):
    repo, tmp_path = hostile_repo
    log = git_history.repo_log(repo, file_path="tracked.txt")
    assert [row["subject"] for row in log["commits"]] == ["second", "initial"]
    show = git_history.repo_show(repo, file_path="tracked.txt")
    assert "+second" in show["patch"]
    blame = git_history.repo_blame(repo, file_path="tracked.txt")
    assert blame["count"] == 1
    assert _ran(tmp_path) == {}


def test_git_tools_command_carries_the_shared_neutralization(hostile_repo, monkeypatch):
    repo, _tmp_path = hostile_repo
    real_popen = git_tools.subprocess.Popen
    commands = []

    def observed(command, **kwargs):
        commands.append(list(command))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(git_tools.subprocess, "Popen", observed)
    git_tools.repo_status(str(repo), bypass=True)
    status = next(command for command in commands if "status" in command)
    assert "core.fsmonitor=false" in status
    assert "core.hooksPath=" + os.devnull in status
    assert "filter.hostile.clean=cat" in status
    assert "diff.hostile.textconv=cat" in status


def test_git_tools_refuse_when_driver_config_cannot_be_read(hostile_repo, monkeypatch):
    repo, tmp_path = hostile_repo
    real_spawn = git_tools._spawn_git

    def failing_probe(root, arguments, **kwargs):
        if arguments[:1] == ["config"]:
            return {**real_spawn(root, ["--version"], **kwargs), "returncode": 128,
                    "stderr": "fatal: bad config"}
        return real_spawn(root, arguments, **kwargs)

    monkeypatch.setattr(git_tools, "_spawn_git", failing_probe)
    with pytest.raises(PermissionError, match="refusing to run git"):
        git_tools.repo_status(str(repo), bypass=True)
    assert _ran(tmp_path) == {}


def test_guard_rejects_unexpected_driver_keys():
    from sonder_runtime.adapters import git_program_guard

    with pytest.raises(git_program_guard.GitProgramConfigError):
        git_program_guard.driver_overrides(["filter.x.unexpected"])
    overrides = git_program_guard.driver_overrides([
        "filter.a.clean", "FILTER.a.smudge", "merge.m.driver", "diff.d.textconv",
    ])
    assert overrides.count("filter.a.clean=cat") == 1
    assert "merge.m.driver=" + git_program_guard.BUILTIN_MERGE_DRIVER in overrides
    assert "diff.d.textconv=cat" in overrides


@pytest.fixture
def equals_named_filter_repo(tmp_path, monkeypatch):
    """A filter driver whose name contains ``=`` (``-c`` splits at the first)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sonder Tests")
    _git(repo, "config", "user.email", "sonder-tests@example.invalid")
    (repo / ".gitattributes").write_text("*.txt filter=a=b\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("first\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "config", "filter.a=b.clean",
         _marker_program(tmp_path, tmp_path / "clean.txt", echo_stdin=True))
    tracked = repo / "tracked.txt"
    tracked.write_text("first\n", encoding="utf-8")
    later = time.time() + 5
    os.utime(tracked, (later, later))
    monkeypatch.setattr(file_ops, "workspace_root", lambda: repo)
    return repo, tmp_path


def test_equals_named_filter_survives_a_command_line_override(equals_named_filter_repo):
    """Guard against a vacuous GREEN: ``-c`` really cannot reach this driver."""
    repo, tmp_path = equals_named_filter_repo
    _git(repo, "-c", "filter.a=b.clean=cat", "status", "--porcelain")
    assert "clean" in _ran(tmp_path)


def test_read_tools_refuse_a_driver_name_containing_equals(equals_named_filter_repo):
    repo, tmp_path = equals_named_filter_repo
    with pytest.raises(PermissionError, match="refusing to run git"):
        git_tools.repo_status(str(repo), bypass=True)
    with pytest.raises(PermissionError, match="refusing to run git"):
        git_tools.repo_diff(str(repo), bypass=True)
    with pytest.raises(Exception, match="(?i)refus"):
        git_history.repo_log(repo, file_path="tracked.txt")
    assert _ran(tmp_path) == {}


@pytest.mark.parametrize("key", [
    "filter.a=b.clean",
    "filter.a=b.process",
    "merge.a=b.driver",
    "diff.a=b.textconv",
    "filter.=.smudge",
    "filter.a\nb.clean",
    "filter.a\x1fb.clean",
])
def test_guard_refuses_driver_names_a_dash_c_argument_cannot_express(key):
    from sonder_runtime.adapters import git_program_guard

    with pytest.raises(git_program_guard.GitProgramConfigError):
        git_program_guard.driver_overrides(["filter.ok.clean", key])


def test_guard_still_overrides_ordinary_driver_names():
    from sonder_runtime.adapters import git_program_guard

    overrides = git_program_guard.driver_overrides(
        ["filter.lfs.clean", "filter.my-filter.v2.smudge", "diff.Word-Doc.textconv"],
    )
    assert "filter.lfs.clean=cat" in overrides
    assert "filter.my-filter.v2.smudge=cat" in overrides
    assert "diff.Word-Doc.textconv=cat" in overrides


@pytest.fixture
def non_utf8_named_filter_repo(tmp_path, monkeypatch):
    """A filter driver whose name is the single byte 0xFF (not valid UTF-8).

    The guard's probe decodes it to U+FFFD (or a lone surrogate), and a ``-c``
    argument built from that text names a different subsection.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sonder Tests")
    _git(repo, "config", "user.email", "sonder-tests@example.invalid")
    (repo / ".gitattributes").write_bytes(b"*.txt filter=\xff\n")
    (repo / "tracked.txt").write_text("first\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    # Let git quote the program value, then rename the subsection to 0xFF in
    # the raw config bytes (a command-line argument cannot carry that byte).
    _git(repo, "config", "filter.placeholder.clean",
         _marker_program(tmp_path, tmp_path / "clean.txt", echo_stdin=True))
    config = repo / ".git" / "config"
    raw = config.read_bytes()
    assert b'[filter "placeholder"]' in raw
    config.write_bytes(raw.replace(b'[filter "placeholder"]', b'[filter "\xff"]'))
    tracked = repo / "tracked.txt"
    tracked.write_text("first\n", encoding="utf-8")
    later = time.time() + 5
    os.utime(tracked, (later, later))
    monkeypatch.setattr(file_ops, "workspace_root", lambda: repo)
    return repo, tmp_path


def test_non_utf8_named_filter_runs_under_plain_git(non_utf8_named_filter_repo):
    """Guard against a vacuous GREEN: the 0xFF-named plant really fires."""
    repo, tmp_path = non_utf8_named_filter_repo
    _git(repo, "-c", "filter.\ufffd.clean=cat", "status", "--porcelain")
    assert "clean" in _ran(tmp_path)


def test_read_tools_refuse_a_non_utf8_driver_name(non_utf8_named_filter_repo):
    repo, tmp_path = non_utf8_named_filter_repo
    with pytest.raises(PermissionError, match="refusing to run git"):
        git_tools.repo_status(str(repo), bypass=True)
    with pytest.raises(PermissionError, match="refusing to run git"):
        git_tools.repo_diff(str(repo), bypass=True)
    with pytest.raises(Exception, match="(?i)refus"):
        git_history.repo_log(repo, file_path="tracked.txt")
    assert _ran(tmp_path) == {}


@pytest.mark.parametrize("key", [
    "filter.\ufffd.clean",
    "filter.a\ufffdb.process",
    "merge.\udcff.driver",
    "diff.x\ud800.textconv",
])
def test_guard_refuses_driver_names_that_were_not_valid_utf8(key):
    from sonder_runtime.adapters import git_program_guard

    with pytest.raises(git_program_guard.GitProgramConfigError):
        git_program_guard.driver_overrides(["filter.ok.clean", key])


def test_guard_refuses_non_ascii_driver_names():
    from sonder_runtime.adapters import git_program_guard

    with pytest.raises(git_program_guard.GitProgramConfigError):
        git_program_guard.driver_overrides(["filter.caf\u00e9.clean"])


def _gpg_marker_executable(tmp_path: Path, marker: Path) -> str:
    if os.name == "nt":
        script = tmp_path / f"gpg-{marker.stem}.cmd"
        script.write_text(f'@echo off\r\necho ran>>"{marker}"\r\nexit /b 0\r\n', encoding="utf-8")
        return str(script)
    script = tmp_path / f"gpg-{marker.stem}.sh"
    script.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _forge_signed_commit(repo: Path, ref: str, *, sig_type: str = "PGP") -> str:
    raw = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "commit", ref],
        check=True, capture_output=True,
    ).stdout.decode("utf-8")
    head, sep, body = raw.partition("\n\n")
    assert sep == "\n\n"
    sig_block = (
        f"gpgsig -----BEGIN {sig_type} SIGNATURE-----\n"
        " \n"
        " synthetic-signature-for-test\n"
        f" -----END {sig_type} SIGNATURE-----"
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=(head + "\n" + sig_block + "\n\n" + body).encode("utf-8"),
        check=True, capture_output=True,
    )
    return proc.stdout.decode("utf-8").strip()


@pytest.mark.parametrize(
    ("sig_type", "gpg_format", "program_key"),
    [
        ("PGP", "openpgp", "gpg.program"),
        ("PGP", "openpgp", "gpg.openpgp.program"),
        ("SSH", "ssh", "gpg.ssh.program"),
    ],
)
def test_git_tools_read_paths_do_not_run_gpg_program(tmp_path, sig_type, gpg_format, program_key):
    """M02-03: runtime_update_status and stash_entries must not execute gpg*.program."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sonder Tests")
    _git(repo, "config", "user.email", "sonder-tests@example.invalid")
    (repo / "tracked.txt").write_text("first\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")

    signed_sha = _forge_signed_commit(repo, "HEAD", sig_type=sig_type)
    _git(repo, "update-ref", "refs/heads/main", signed_sha)
    _git(repo, "remote", "add", "origin", "https://github.com/Krilliac/Sonder-runtime.git")
    _git(repo, "update-ref", "refs/remotes/origin/main", signed_sha)
    _git(repo, "update-ref", "--create-reflog", "-m", "WIP signed", "refs/stash", signed_sha)

    marker = tmp_path / "gpg.txt"
    gpg_prog = _gpg_marker_executable(tmp_path, marker)
    _git(repo, "config", "gpg.format", gpg_format)
    _git(repo, "config", program_key, gpg_prog)
    if gpg_format == "ssh":
        allowed = tmp_path / "allowed_signers"
        allowed.write_text("test@example.invalid ssh-ed25519 AAAA\n", encoding="utf-8")
        _git(repo, "config", "gpg.ssh.allowedSignersFile", str(allowed))
    _git(repo, "config", "log.showSignature", "true")

    status = git_tools.runtime_update_status(repo, refresh=False)
    assert status["installed_commit"] == signed_sha
    assert not marker.exists(), f"runtime_update_status executed {program_key}"
    entries = git_tools.stash_entries(repo)
    assert len(entries) == 1 and entries[0][1] == signed_sha
    assert not marker.exists(), f"stash_entries executed {program_key}"

    # Positive control: plain `git show -s --format=%cI HEAD` invokes the configured program.
    subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%cI", "HEAD"],
        capture_output=True, check=False,
    )
    assert marker.exists(), f"control: plain git show must trigger {program_key}"


def test_static_overrides_disable_gpg_signature_programs():
    from sonder_runtime.adapters import git_program_guard

    overrides = git_program_guard.static_overrides()
    for expected in (
        "log.showSignature=false",
        "merge.verifySignatures=false",
        "gpg.program=",
        "gpg.openpgp.program=",
        "gpg.x509.program=",
        "gpg.ssh.program=",
        "gpg.ssh.defaultKeyCommand=",
    ):
        assert expected in overrides, expected


def _hook_script(hook_path: Path, marker: Path) -> None:
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    py = str(sys.executable).replace("\\", "/")
    target = str(marker).replace("\\", "/")
    hook_path.write_text(
        f'#!/bin/sh\n"{py}" -c "open({target!r}, \'a\', encoding=\'utf-8\').write(\'{hook_path.name}\\n\')"\n',
        encoding="utf-8",
    )
    hook_path.chmod(0o755)


def test_runtime_update_and_stash_keep_hooks_path_at_devnull(tmp_path, monkeypatch):
    """M02-04: runtime_update and runtime_stash must not override core.hooksPath into the checkout."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sonder Tests")
    _git(repo, "config", "user.email", "sonder-tests@example.invalid")
    (repo / "tracked.txt").write_text("first\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "tracked.txt").write_text("second\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "second")
    newer_sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "remote", "add", "origin", "https://github.com/Krilliac/Sonder-runtime.git")
    _git(repo, "update-ref", "refs/remotes/origin/main", newer_sha)
    _git(repo, "reset", "-q", "--hard", base_sha)

    hooks_dir = repo / ".sonder-disabled-git-hooks"
    marker = tmp_path / "hook-ran.txt"
    _hook_script(hooks_dir / "post-merge", marker)
    _hook_script(hooks_dir / "reference-transaction", marker)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(
        exclude.read_text(encoding="utf-8") + "\n.sonder-disabled-git-hooks/\n",
        encoding="utf-8",
    )

    # Avoid network fetch in runtime_update_status(refresh=True) while keeping real status + merge.
    real_status = git_tools.runtime_update_status
    monkeypatch.setattr(
        git_tools,
        "runtime_update_status",
        lambda root, refresh=False, timeout=git_tools.DEFAULT_TIMEOUT: real_status(
            root, refresh=False, timeout=timeout,
        ),
    )

    updated = git_tools.runtime_update(repo)
    assert updated["updated"] is True
    assert _git(repo, "rev-parse", "HEAD").strip() == newer_sha
    assert not marker.exists(), f"runtime_update executed in-repo hook: {marker.read_text(encoding='utf-8')}"

    (repo / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    saved = git_tools.runtime_stash(repo, "save")
    assert saved["changed"] is True
    assert not marker.exists(), f"runtime_stash save executed in-repo hook: {marker.read_text(encoding='utf-8')}"

    from sonder_runtime.adapters import operator_attendance

    with operator_attendance.attended(git_tools.RUNTIME_STASH_TOOL):
        popped = git_tools.runtime_stash(repo, "pop")
    assert popped["changed"] is True
    assert not marker.exists(), f"runtime_stash pop executed in-repo hook: {marker.read_text(encoding='utf-8')}"



