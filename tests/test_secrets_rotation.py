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


@pytest.mark.skipif(os.name != "nt", reason="Windows private-file creation")
def test_write_private_refuses_when_windows_private_creation_is_unavailable(
    tmp_path: Path, monkeypatch,
):
    from sonder_runtime.platform import private_files

    target = tmp_path / "rotation.json"
    monkeypatch.setattr(private_files, "_windows_api", lambda: None)

    with pytest.raises(sonder_secrets.RotationError, match="private temporary secret file"):
        sonder_secrets._write_private(target, "sensitive-fake-value\n")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows private-file creation")
def test_rotate_api_key_leaves_secrets_untouched_without_windows_private_files(
    tmp_path: Path, monkeypatch,
):
    from sonder_runtime.platform import private_files

    target = tmp_path / "sonder.env"
    original = "SONDER_API_KEY=initial-fake-key-0000000000000000\n"
    target.write_text(original, encoding="utf-8")
    monkeypatch.setattr(private_files, "_windows_api", lambda: None)

    with pytest.raises(sonder_secrets.RotationError):
        sonder_secrets.rotate_api_key(
            target,
            overlap_seconds=3600,
            state_path=tmp_path / "rotation.json",
            new_key="rotated-fake-key-11111111111111111111",
        )

    assert target.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sonder.env"]


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL check")
def test_write_private_refuses_when_windows_acl_restriction_fails(tmp_path: Path, monkeypatch):
    from sonder_runtime.platform import private_files

    target = tmp_path / "rotation.json"
    monkeypatch.setattr(private_files, "restrict_private_file_acl", lambda _path: False)

    with pytest.raises(sonder_secrets.RotationError, match="could not restrict"):
        sonder_secrets._write_private(target, "sensitive-fake-value\n")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL check")
def test_write_private_restricts_windows_acl_before_writing_secret_bytes(
    tmp_path: Path, monkeypatch,
):
    from sonder_runtime.platform import private_files

    target = tmp_path / "rotation.json"
    real_restrict = private_files.restrict_private_file_acl
    seen: list[tuple[str, int]] = []

    def _recording_restrict(path):
        seen.append((os.path.basename(os.fspath(path)), os.path.getsize(path)))
        return real_restrict(path)

    monkeypatch.setattr(private_files, "restrict_private_file_acl", _recording_restrict)
    sonder_secrets._write_private(target, "sensitive-fake-value\n")

    assert target.read_text(encoding="utf-8") == "sensitive-fake-value\n"
    assert seen, "the ACL restriction was never applied"
    first_name, first_size = seen[0]
    assert first_name != target.name and first_name.endswith(".tmp")
    assert first_size == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL check")
def test_write_private_does_not_raise_after_replace_when_post_acl_fails(tmp_path: Path, monkeypatch):
    from sonder_runtime.platform import private_files

    target = tmp_path / "sonder.env"
    target.write_text("SONDER_API_KEY=initial-fake-key-0000000000000000\n", encoding="utf-8")
    real_restrict = private_files.restrict_private_file_acl
    calls: list[str] = []

    def _fail_only_on_final_target(path):
        name = os.path.basename(os.fspath(path))
        calls.append(name)
        if name == target.name:
            return False
        return real_restrict(path)

    monkeypatch.setattr(private_files, "restrict_private_file_acl", _fail_only_on_final_target)
    state_path = tmp_path / "rotation.json"
    report = sonder_secrets.rotate_api_key(
        target,
        overlap_seconds=3600,
        state_path=state_path,
        new_key="rotated-fake-key-11111111111111111111",
    )
    assert report["previous_accepted_until"] is not None
    assert state_path.exists()
    assert "rotated-fake-key-11111111111111111111" in target.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL check")
def test_create_private_if_missing_applies_windows_private_dacl(tmp_path: Path, monkeypatch):
    from sonder_runtime.platform import private_files

    target = tmp_path / "session-hmac.key"
    assert sonder_secrets._create_private_if_missing(target, "first-secret\n") is True
    assert sonder_secrets._create_private_if_missing(target, "second-secret\n") is False
    assert target.read_text(encoding="utf-8") == "first-secret\n"

    sddl = private_files._windows_sddl(str(target), private_files._DACL_SECURITY_INFORMATION)
    user_sid = private_files._windows_user_sid()
    assert sddl.startswith("D:P("), sddl
    assert private_files._windows_owner_sid(str(target)) == user_sid
    assert user_sid in sddl or ";FA;;;OW)" in sddl, sddl

    # Fail closed when Windows private-file creation is unavailable.
    target2 = tmp_path / "session-hmac-2.key"
    monkeypatch.setattr(private_files, "_windows_api", lambda: None)
    with pytest.raises(sonder_secrets.RotationError):
        sonder_secrets._create_private_if_missing(target2, "secret-value\n")
    assert not target2.exists()
