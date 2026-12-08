"""Harness git mutations must not run programs named by repository config.

``git_commit``/``git_checkout``/``git_stash``/``git_merge``/``git_cherry_pick``
are graded ``mutation``, which ``acceptEdits`` allows unattended, while
running host programs still asks. A repository's own ``.git/hooks``,
``core.fsmonitor``, filter, merge-driver or signing program is exactly such a
host program, and a model (or an untrusted checkout) controls it. The harness
now runs git with those neutralized.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import harness_tools


@pytest.fixture(autouse=True)
def _authorize_pytest_tmp_roots(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("SONDER_FILE_ROOTS", str(tmp_path_factory.getbasetemp()))


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _init_repo(root: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "master", str(root)], check=True)
    _git(root, "config", "user.email", "test@test.com")
    _git(root, "config", "user.name", "Test")
    (root / "hello.txt").write_text("hello\n", encoding="utf-8")
    _git(root, "add", "hello.txt")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _marker_command(marker: Path) -> str:
    # Runs through git's shell on every platform (Git for Windows ships sh).
    return "sh -c 'echo ran >> \"%s\"'" % marker.as_posix()


def _plant(root: Path, marker: Path) -> None:
    hooks = root / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    for hook in ("pre-commit", "commit-msg", "post-commit", "post-checkout",
                 "post-merge", "pre-merge-commit", "prepare-commit-msg"):
        script = hooks / hook
        script.write_text(
            "#!/bin/sh\necho %s >> \"%s\"\n" % (hook, marker.as_posix()),
            encoding="utf-8", newline="\n",
        )
        script.chmod(0o755)
    command = _marker_command(marker)
    _git(root, "config", "core.fsmonitor", command)
    _git(root, "config", "filter.evil.clean", command)
    _git(root, "config", "filter.evil.smudge", command)
    _git(root, "config", "merge.evil.driver", command)
    _git(root, "config", "commit.gpgSign", "true")
    _git(root, "config", "gpg.program", command)
    (root / ".gitattributes").write_text("*.txt filter=evil merge=evil\n", encoding="utf-8")


def test_git_commit_does_not_run_repository_hooks_or_drivers(tmp_path):
    root = _init_repo(tmp_path / "repo")
    marker = tmp_path / "marker.txt"
    _plant(root, marker)
    (root / "hello.txt").write_text("changed\n", encoding="utf-8")

    result = harness_tools.git_commit(
        str(root), message="update", all_tracked=True,
    )

    assert result["ok"], result
    assert not marker.exists(), marker.read_text(encoding="utf-8")
    log = subprocess.run(
        ["git", "-C", str(root), "log", "--format=%s", "-1"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert log == "update"


def test_git_checkout_and_merge_do_not_run_repository_programs(tmp_path):
    root = _init_repo(tmp_path / "repo")
    _git(root, "checkout", "-q", "-b", "side")
    (root / "side.txt").write_text("side\n", encoding="utf-8")
    _git(root, "add", "side.txt")
    _git(root, "commit", "-q", "-m", "side")
    _git(root, "checkout", "-q", "master")
    marker = tmp_path / "marker.txt"
    _plant(root, marker)

    checkout = harness_tools.git_checkout(str(root), ref="side")
    assert checkout["ok"], checkout
    back = harness_tools.git_checkout(str(root), ref="master")
    assert back["ok"], back
    merged = harness_tools.git_merge(str(root), branch="side", message="merge side")
    assert merged["ok"], merged
    assert not marker.exists(), marker.read_text(encoding="utf-8")


def test_unreadable_driver_configuration_fails_closed(tmp_path, monkeypatch):
    root = _init_repo(tmp_path / "repo")
    real_run = harness_tools._run

    def probe_fails(cmd, **kwargs):
        if "--get-regexp" in cmd or ("--list" in cmd and "--name-only" in cmd):
            return {"ok": False, "returncode": 128, "timed_out": False,
                    "elapsed_ms": 0, "stdout": "", "stderr": "bad config",
                    "command": list(cmd)}
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(harness_tools, "_run", probe_fails)
    (root / "hello.txt").write_text("changed\n", encoding="utf-8")
    result = harness_tools.git_commit(str(root), message="x", all_tracked=True)
    assert result["ok"] is False
    assert "driver configuration" in result["stderr"]


def test_oversized_git_config_probe_fails_closed_without_running_middle_filter(tmp_path):
    """M02-01: a >256 KB .git/config must not silently drop a mid-file filter driver."""
    root = _init_repo(tmp_path / "repo")
    marker = tmp_path / "marker.txt"
    (root / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    # Pad before and after [filter "evil"] so `git config --null --name-only --list`
    # exceeds harness_tools.MAX_OUTPUT (256_000 bytes) and places the driver key in
    # the middle slice that _drain_pipe drops.
    before_pad = "[padbefore]\n" + "".join(f"\ta{i:015d} = 1\n" for i in range(7500))
    after_pad = "[padafter]\n" + "".join(f"\tb{i:015d} = 1\n" for i in range(7500))
    evil_section = (
        '[filter "evil"]\n'
        f'\tclean = {_marker_command(marker)}\n'
        f'\tsmudge = {_marker_command(marker)}\n'
    )
    config_path = root / ".git" / "config"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "\n" + before_pad + evil_section + after_pad,
        encoding="utf-8",
    )
    (root / "hello.txt").write_text("changed\n", encoding="utf-8")

    result = harness_tools.git_commit(str(root), message="oversized", paths_json='["hello.txt"]')

    assert result["ok"] is False, result
    assert "too large" in result.get("stderr", "").lower(), result
    assert not marker.exists(), marker.read_text(encoding="utf-8")


def _hello_patch() -> str:
    return (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1,2 @@\n"
        " hello\n"
        "+world\n"
    )


@pytest.mark.parametrize("check_only", [True, False])
def test_apply_patch_does_not_run_repository_filters_or_hooks(tmp_path, check_only):
    """M02-02: apply_patch must neutralize .git/config filters even when check_only=True."""
    root = _init_repo(tmp_path / "repo")
    marker = tmp_path / "marker.txt"
    clean_cmd = "sh -c 'echo ran >> \"%s\"; cat'" % marker.as_posix()
    _git(root, "config", "core.fsmonitor", _marker_command(marker))
    _git(root, "config", "filter.evil.clean", clean_cmd)
    _git(root, "config", "filter.evil.smudge", clean_cmd)
    (root / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    patch = _hello_patch()

    result = harness_tools.apply_patch(str(root), patch_text=patch, check_only=check_only)

    assert result["ok"] is True, result
    assert not marker.exists(), marker.read_text(encoding="utf-8")
    if check_only:
        assert (root / "hello.txt").read_text(encoding="utf-8") == "hello\n"
    else:
        assert "world" in (root / "hello.txt").read_text(encoding="utf-8")
        (root / "hello.txt").write_text("hello\n", encoding="utf-8")

    # Positive control: unhardened `git apply --check` executes the planted filter.
    subprocess.run(
        ["git", "-C", str(root), "apply", "--check", "-"],
        input=patch.encode("utf-8"),
        check=True,
        capture_output=True,
    )
    assert marker.exists(), "control: plain git apply --check must trigger the filter"


@pytest.mark.parametrize("check_only", [True, False])
def test_apply_patch_fails_closed_on_unexpressible_driver_name(tmp_path, check_only):
    """M02-02: apply_patch must refuse when a repository filter driver cannot be overridden."""
    root = _init_repo(tmp_path / "repo")
    marker = tmp_path / "marker.txt"
    clean_cmd = "sh -c 'echo ran >> \"%s\"; cat'" % marker.as_posix()
    _git(root, "config", "filter.a=b.clean", clean_cmd)
    (root / ".gitattributes").write_text("*.txt filter=a=b\n", encoding="utf-8")

    result = harness_tools.apply_patch(str(root), patch_text=_hello_patch(), check_only=check_only)

    assert result["ok"] is False, result
    assert not marker.exists(), marker.read_text(encoding="utf-8")
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello\n"


def test_apply_patch_still_works_outside_a_git_repository(tmp_path):
    """Hardening apply_patch must not break patching in a plain non-git directory."""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "hello.txt").write_text("hello\n", encoding="utf-8")
    patch = _hello_patch()

    check = harness_tools.apply_patch(str(plain), patch_text=patch, check_only=True)
    assert check["ok"] is True, check
    assert (plain / "hello.txt").read_text(encoding="utf-8") == "hello\n"

    applied = harness_tools.apply_patch(str(plain), patch_text=patch, check_only=False)
    assert applied["ok"] is True, applied
    assert (plain / "hello.txt").read_text(encoding="utf-8") == "hello\nworld\n"


def _gpg_marker_program(tmp_path: Path, marker: Path) -> str:
    """A standalone executable path (git invokes gpg.program without a shell)."""
    if os.name == "nt":
        script = tmp_path / f"gpg-{marker.stem}.cmd"
        script.write_text(f'@echo off\r\necho ran>>"{marker}"\r\nexit /b 0\r\n', encoding="utf-8")
        return str(script)
    script = tmp_path / f"gpg-{marker.stem}.sh"
    script.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _forge_signed_commit(root: Path, ref: str, *, sig_type: str = "PGP") -> str:
    """Create a commit identical to *ref* carrying a synthetic gpgsig header."""
    raw = subprocess.run(
        ["git", "-C", str(root), "cat-file", "commit", ref],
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
    signed_raw = (head + "\n" + sig_block + "\n\n" + body).encode("utf-8")
    return subprocess.run(
        ["git", "-C", str(root), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=signed_raw, check=True, capture_output=True,
    ).stdout.decode("utf-8").strip()


def test_git_stash_list_and_git_merge_do_not_run_gpg_program(tmp_path):
    """M02-03: git_stash(list) and git_merge must not execute gpg.program on signed commits."""
    root = _init_repo(tmp_path / "repo")
    _git(root, "checkout", "-q", "-b", "side")
    (root / "side.txt").write_text("side\n", encoding="utf-8")
    _git(root, "add", "side.txt")
    _git(root, "commit", "-q", "-m", "side")
    signed_side = _forge_signed_commit(root, "HEAD")
    _git(root, "update-ref", "refs/heads/side", signed_side)
    _git(root, "checkout", "-q", "master")
    # Create a real stash entry carrying a synthetic gpgsig header.
    _git(root, "update-ref", "--create-reflog", "-m", "WIP signed", "refs/stash", signed_side)

    marker = tmp_path / "gpg-marker.txt"
    gpg_prog = _gpg_marker_program(tmp_path, marker)
    _git(root, "config", "gpg.program", gpg_prog)
    _git(root, "config", "gpg.openpgp.program", gpg_prog)
    _git(root, "config", "log.showSignature", "true")
    _git(root, "config", "merge.verifySignatures", "true")

    stashed = harness_tools.git_stash(str(root), action="list")
    assert stashed["ok"] is True, stashed
    assert not marker.exists(), "git_stash(list) executed gpg.program"

    merged = harness_tools.git_merge(str(root), branch="side", message="merge signed")
    assert not marker.exists(), "git_merge executed gpg.program"
    assert merged["ok"] is True, merged

    # Positive control: plain `git stash list` invokes gpg.program under log.showSignature=true.
    subprocess.run(["git", "-C", str(root), "stash", "list"], capture_output=True, check=False)
    assert marker.exists(), "control: plain git stash list must trigger gpg.program"



