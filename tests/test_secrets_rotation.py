"""Tests for secrets._write_private exclusive CSPRNG temp files, cleanup, and Windows ACLs."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import sonder_runtime.adapters.secrets as sonder_secrets


def test_write_private_does_not_follow_preplanted_predictable_temp_link(tmp_path: Path):
    target = tmp_path / "sonder.env"
    target.write_text("SONDER_API_KEY=initial-fake-key-0000000000000000\n", encoding="utf-8")
    os.chmod(target, 0o600)

    victim = tmp_path / "victim.txt"
    victim.write_text("DO-NOT-CLOBBER\n", encoding="utf-8")

    predictable_tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
    planted_symlink = False
    try:
        os.symlink(str(victim), str(predictable_tmp))
        planted_symlink = True
    except (OSError, NotImplementedError):
        os.link(str(victim), str(predictable_tmp))

    sonder_secrets.rotate_api_key(
        target,
        overlap_seconds=3600,
        state_path=tmp_path / "rotation.json",
        new_key="rotated-fake-key-11111111111111111111",
    )

    assert victim.read_text(encoding="utf-8") == "DO-NOT-CLOBBER\n"
    assert "rotated-fake-key-11111111111111111111" in target.read_text(encoding="utf-8")
    if planted_symlink:
        assert os.path.islink(predictable_tmp)


def test_write_private_unlinks_temp_file_on_write_failure(tmp_path: Path, monkeypatch):
    target = tmp_path / "secret-state.json"

    def _boom(_fd: int) -> None:
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(os, "fsync", _boom)
    with pytest.raises(OSError, match="simulated fsync failure"):
        sonder_secrets._write_private(target, "sensitive-fake-value\n")

    assert not target.exists()
    leftovers = list(tmp_path.iterdir())
    assert leftovers == []


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL check")
def test_write_private_sets_protected_owner_dacl_on_windows(tmp_path: Path):
    from sonder_runtime.platform import private_files

    target = tmp_path / "rotation.json"
    sonder_secrets._write_private(target, '{"ok": true}\n')

    sddl = private_files._windows_sddl(str(target), private_files._DACL_SECURITY_INFORMATION)
    user_sid = private_files._windows_user_sid()
    assert sddl.startswith("D:P("), sddl
    assert private_files._windows_owner_sid(str(target)) == user_sid
    assert user_sid in sddl or ";FA;;;OW)" in sddl, sddl
