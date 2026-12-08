"""SPEC-4: end-to-end staged install, activation, rollback, and journal."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import sonder_runtime.adapters.updates.service as sonder_updates
from sonder_runtime.adapters.updates.engine import UpdateManager, confirm_nonce_for
from sonder_runtime.adapters.updates.service import UpdateRepository, build_bundle
from sonder_runtime.platform import paths as runtime_paths

pytestmark = pytest.mark.integration


def _pointer_text(link) -> str:
    """The active release path, however this platform records it.

    Never returns None: an unresolvable pointer must fail a substring
    assertion rather than raise, so the failure names the missing release
    instead of a TypeError.
    """
    return sonder_updates._read_pointer(link) or ""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Isolated state, releases dir, and the unsigned-bundle dev gate."""
    runtime_paths.reset_home()
    home = tmp_path / "home"
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.setenv("SONDER_DB", str(home / "memory.db"))
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(home / "autopilot.db"))
    monkeypatch.setenv("SONDER_FLEET_DB", str(home / "fleet.db"))
    monkeypatch.setenv("SONDER_OPERATIONS_DB", str(home / "operations.db"))
    monkeypatch.setenv("SONDER_UPDATES_DB", str(home / "updates.db"))
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(home / "runtime_policy.json"))
    monkeypatch.setenv("SONDER_UPDATE_ALLOW_UNSIGNED", "1")
    return tmp_path


# The stub used to answer `migrate --json` with `{"ok": true}`, which sufficed
# only because the engine discarded the payload. Now that the migrate step
# reads what it already asks for, the stub speaks the real contract: a
# per-store report showing migrations were discovered and none remain pending.
_STUB_MIGRATE_REPORT = (
    '{"operations": {"db_path": "stub", "applied": ["0001_baseline"],'
    ' "pending": [], "unknown": [], "checksum_mismatches": [], "discovered": 1}}'
)


def _mini_source(tmp_path, name="source", *, migrate_rc=0, status_rc=0):
    source = tmp_path / name
    package = source / "sonder_runtime"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import sys\n"
        f"rc = {migrate_rc} if 'migrate' in sys.argv else "
        f"{status_rc} if 'status' in sys.argv else 0\n"
        "if 'migrate' in sys.argv:\n"
        f"    print({_STUB_MIGRATE_REPORT!r})\n"
        "else:\n"
        "    print('{\"ok\": true}')\n"
        "sys.exit(rc)\n",
        encoding="utf-8",
    )
    (source / "app.py").write_text("print('app')\n", encoding="utf-8")
    return source


def _manager(env):
    return UpdateManager(
        repository=UpdateRepository(),
        releases_dir=env / "releases",
        current_link=env / "current",
        backup_target=str(env / "backups"),
    )


def _import_ok(manager, env, version="1.1.0", **source_kwargs):
    source = _mini_source(env, f"src-{version}", **source_kwargs)
    bundle = env / f"bundle-{version}"
    build_bundle(source, bundle, version=version)
    plan = manager.import_offline(bundle, allow_unverified=True)
    return plan


def test_import_verifies_and_reports_available(env):
    manager = _manager(env)
    plan = _import_ok(manager, env)
    assert plan["status"] == "available"
    assert plan["target_version"] == "1.1.0"
    assert plan["source_kind"] == "offline"


def test_first_managed_upgrade_accepts_installer_bootstrap_pointer(env):
    bootstrap = env / "releases" / "installer-bootstrap"
    bootstrap.mkdir(parents=True)
    sonder_updates.switch_active_pointer(env / "current", bootstrap)
    manager = _manager(env)

    plan = _import_ok(manager, env, version="1.1.0")
    assert plan["status"] == "available"
    done = manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True, skip_backup=True,
    )
    assert done["status"] == "committed"
    assert manager.repository.release_by_status("active")["version"] == "1.1.0"
    assert "1.1.0" in _pointer_text(env / "current")


def test_default_dev_bundle_does_not_block_later_upgrades(env):
    manager = _manager(env)
    source = _mini_source(env, "default-dev-src")
    bundle = env / "default-dev-bundle"
    build_bundle(source, bundle)
    first = manager.import_offline(bundle, allow_unverified=True)
    assert ".dev" in first["target_version"]
    manager.install(first["update_id"], confirm=confirm_nonce_for(first),
                    allow_unverified=True, skip_backup=True)

    final_version = first["target_version"].split(".dev", 1)[0]
    later = _import_ok(manager, env, version=final_version)
    assert later["status"] == "available"
    done = manager.install(later["update_id"], confirm=confirm_nonce_for(later),
                           allow_unverified=True, skip_backup=True)
    assert done["status"] == "committed"


def test_import_rejects_tampered_archive(env):
    manager = _manager(env)
    source = _mini_source(env, "tampered-src")
    bundle = env / "tampered-bundle"
    result = build_bundle(source, bundle, version="1.0.1")
    archive = Path(result["archive"])
    archive.write_bytes(archive.read_bytes() + b"tamper")
    with pytest.raises(sonder_updates.TrustError, match="hash|length"):
        manager.import_offline(bundle, allow_unverified=True)


@pytest.mark.parametrize(
    "name",
    (
        r"C:\\outside.tar",
        r"\\\\server\\share\\outside.tar",
        r"nested\\archive.tar",
        r"..\\outside.tar",
        "nested/archive.tar",
        "../outside.tar",
        "archive.tar:alternate-stream",
    ),
)
def test_archive_name_cannot_escape_bundle_on_any_host(env, name):
    """Windows archive spellings must not bypass the local-bundle boundary."""
    manager = _manager(env)
    bundle = env / "bundle"
    (bundle / "targets").mkdir(parents=True)

    with pytest.raises(sonder_updates.UpdateError, match="valid archive name"):
        manager._locate_archive(bundle, {"name": name})


def test_import_blocks_wrong_platform(env):
    manager = _manager(env)
    source = _mini_source(env, "wrongplat-src")
    bundle = env / "wrongplat-bundle"
    # "windows" was hardcoded as the wrong platform, which inverted the
    # test's meaning on a Windows host; pick one that is wrong for
    # whichever host actually runs the suite.
    wrong = "windows" if sonder_updates.current_platform() != "windows" else "linux"
    build_bundle(
        source, bundle, version="1.0.2",
        platform_name=wrong, architecture="x86_64",
    )
    plan = manager.import_offline(bundle, allow_unverified=True)
    assert plan["status"] == "blocked"
    assert plan["error_code"] == "INCOMPATIBLE"


def test_import_is_idempotent_with_key(env):
    manager = _manager(env)
    source = _mini_source(env, "idem-src")
    bundle = env / "idem-bundle"
    build_bundle(source, bundle, version="1.0.3")
    first = manager.import_offline(
        bundle, allow_unverified=True, idempotency_key="idem-key"
    )
    second = manager.import_offline(
        bundle, allow_unverified=True, idempotency_key="idem-key"
    )
    assert first["update_id"] == second["update_id"]


def test_install_happy_path_commits_and_activates(env):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="2.0.0")
    done = manager.install(
        plan["update_id"],
        confirm=confirm_nonce_for(plan),
        allow_unverified=True,
    )
    assert done["status"] == "committed"
    assert done["backup_id"], "pre-install backup must be recorded"

    # Symlink on POSIX, `current.pointer` where a directory symlink cannot be
    # created (unprivileged Windows). Assert through the accessor the engine
    # itself reads, not through one platform's representation.
    current_target = sonder_updates._read_pointer(env / "current")
    assert current_target, "activation left no resolvable pointer"
    target = Path(current_target)
    assert target.name.startswith("2.0.0-")
    assert (target / "app.py").exists()

    active = manager.repository.release_by_status("active")
    assert active["version"] == "2.0.0"

    steps = {s["step_name"]: s["status"] for s in
             manager.repository.steps(plan["update_id"])}
    assert steps["stage-and-verify"] == "ok"
    assert steps["backup"] == "ok"
    assert steps["migrate"] == "ok"
    assert steps["health-check"] == "ok"
    assert steps["activate"] == "ok"

    # The backup gate produced a verified backup on disk.
    from sonder_runtime.adapters import backup as sonder_backup

    assert sonder_backup.list_backups(env / "backups")


def test_backup_failure_blocks_install_without_disclosing_adapter_detail(
    env, monkeypatch
):
    from sonder_runtime.bootstrap import app as bootstrap_app

    manager = _manager(env)
    plan = _import_ok(manager, env, version="2.0.0-backup-failure")
    secret = str(env / "private" / "credential.txt")

    class FailingBackup:
        def create(self, _target):
            raise OSError(secret)

    monkeypatch.setattr(
        bootstrap_app,
        "default_app",
        lambda: SimpleNamespace(backup=FailingBackup()),
    )
    with pytest.raises(sonder_updates.UpdateError) as caught:
        manager.install(
            plan["update_id"],
            confirm=confirm_nonce_for(plan),
            allow_unverified=True,
        )

    assert secret not in str(caught.value)
    failed = manager.repository.get_plan(plan["update_id"])
    assert failed["status"] == "failed"
    assert failed["error_code"] == "BACKUP_FAILED"
    # Nothing was ever activated, so no pointer should resolve -- asserted
    # through the accessor rather than through `current` existing, which is
    # only ever the symlink representation.
    assert sonder_updates._read_pointer(env / "current") is None


def test_install_requires_confirmation_nonce(env):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="2.0.1")
    with pytest.raises(sonder_updates.UpdateError, match="nonce"):
        manager.install(
            plan["update_id"], confirm="wrong", allow_unverified=True
        )
    assert manager.repository.get_plan(plan["update_id"])["status"] == "available"


def test_migration_failure_rolls_back_and_keeps_previous_active(env):
    manager = _manager(env)
    good = _import_ok(manager, env, version="3.0.0")
    manager.install(
        good["update_id"], confirm=confirm_nonce_for(good),
        allow_unverified=True,
    )
    before_target = sonder_updates._read_pointer(env / "current")
    assert before_target, "the good install must have left a resolvable pointer"

    bad = _import_ok(manager, env, version="3.1.0", migrate_rc=1)
    result = manager.install(
        bad["update_id"], confirm=confirm_nonce_for(bad),
        allow_unverified=True,
    )
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"
    # Pointer untouched; previous release still active.
    assert sonder_updates._read_pointer(env / "current") == before_target
    active = manager.repository.release_by_status("active")
    assert active["version"] == "3.0.0"
    # Failed release evidence retained (R: failed evidence kept).
    failed = manager.repository.release_by_status("failed")
    assert failed is not None
    assert Path(failed["install_path"]).exists()


def test_health_failure_rolls_back(env):
    manager = _manager(env)
    source = _mini_source(env, "unhealthy-src")
    bundle = env / "unhealthy-bundle"
    build_bundle(
        source, bundle, version="4.0.0",
        health_checks=[{
            "kind": "command",
            "argv": ["{python}", "-c", "import sys; sys.exit(3)"],
            "timeout_seconds": 30,
        }],
    )
    plan = manager.import_offline(bundle, allow_unverified=True)
    result = manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True,
    )
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "HEALTH_FAILED"
    # Unconditional: `_pointer_text` reads whichever representation this
    # platform used and returns "" when there is none, so this asserts the
    # failed release is not active instead of skipping the check wherever
    # `current` happens not to be a symlink.
    assert "4.0.0" not in _pointer_text(env / "current")
    # And say what SHOULD be true, not only what should not: with no prior
    # release the rollback must leave nothing active, so "" above means
    # "rolled back" rather than "this platform records activation elsewhere".
    assert manager.repository.release_by_status("active") is None


def test_http_only_health_checks_journal_a_skip_not_a_pass(env):
    """An http-only manifest verifies nothing, so the journal must say so.

    http checks need the service listening and the offline install runs
    stopped, so they are skipped; the step used to be journaled "ok" because
    an empty problem list was read as "everything passed".
    """
    manager = _manager(env)
    source = _mini_source(env, "http-only-src")
    bundle = env / "http-only-bundle"
    build_bundle(
        source, bundle, version="4.5.0",
        health_checks=[{
            "kind": "http",
            "url": "http://127.0.0.1:11435/v1/sonder/status",
            "expect_status": 200,
        }],
    )
    plan = manager.import_offline(bundle, allow_unverified=True)
    done = manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True,
    )
    assert done["status"] == "committed"
    step = next(
        s for s in manager.repository.steps(plan["update_id"])
        if s["step_name"] == "health-check"
    )
    assert step["status"] == "skipped"
    assert step["evidence"]["skipped"] == [
        "http://127.0.0.1:11435/v1/sonder/status"
    ]


def test_operator_rollback_switches_to_previous(env):
    manager = _manager(env)
    first = _import_ok(manager, env, version="5.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True,
    )
    second = _import_ok(manager, env, version="5.1.0")
    manager.install(
        second["update_id"], confirm=confirm_nonce_for(second),
        allow_unverified=True,
    )
    assert "5.1.0" in _pointer_text(env / "current")
    previous = manager.repository.release_by_status("previous")
    assert previous["version"] == "5.0.0"

    with pytest.raises(sonder_updates.UpdateError, match="nonce"):
        manager.rollback(confirm="nope")

    active = manager.rollback(confirm=previous["release_id"][-8:])
    assert active["version"] == "5.0.0"
    assert "5.0.0" in _pointer_text(env / "current")
    demoted = manager.repository.release_by_status("previous")
    assert demoted["version"] == "5.1.0"


def test_older_bundle_cannot_import_or_install_after_newer_release(env):
    manager = _manager(env)
    newer = _import_ok(manager, env, version="5.2.0")
    older = _import_ok(manager, env, version="5.1.0")
    manager.install(newer["update_id"], confirm=confirm_nonce_for(newer),
                    allow_unverified=True, skip_backup=True)
    with pytest.raises(sonder_updates.UpdateError, match="older|downgrade"):
        manager.install(older["update_id"], confirm=confirm_nonce_for(older),
                        allow_unverified=True)
    assert manager.repository.release_by_status("active")["version"] == "5.2.0"
    assert "5.2.0" in _pointer_text(env / "current")
    source = _mini_source(env, "late-old-src")
    bundle = env / "late-old-bundle"
    build_bundle(source, bundle, version="5.0.0")
    with pytest.raises(sonder_updates.UpdateError, match="older|downgrade"):
        manager.import_offline(bundle, allow_unverified=True)


def test_interrupted_install_reconciles_pointer_to_recorded_active_release(env, monkeypatch):
    manager = _manager(env)
    first = _import_ok(manager, env, version="5.3.0")
    manager.install(first["update_id"], confirm=confirm_nonce_for(first),
                    allow_unverified=True, skip_backup=True)
    original = manager._switch_pointer
    second = _import_ok(manager, env, version="5.4.0")

    def interrupted_switch(target):
        original(target)
        raise KeyboardInterrupt("simulated process interruption")

    monkeypatch.setattr(manager, "_switch_pointer", interrupted_switch)
    with pytest.raises(KeyboardInterrupt):
        manager.install(second["update_id"], confirm=confirm_nonce_for(second),
                        allow_unverified=True, skip_backup=True)
    recovered = _manager(env)
    assert recovered.repository.release_by_status("active")["version"] == "5.3.0"
    assert "5.3.0" in _pointer_text(env / "current")


def test_interrupted_rollback_reconciles_under_same_activation_lock(env, monkeypatch):
    manager = _manager(env)
    first = _import_ok(manager, env, version="5.5.0")
    manager.install(first["update_id"], confirm=confirm_nonce_for(first),
                    allow_unverified=True, skip_backup=True)
    second = _import_ok(manager, env, version="5.6.0")
    manager.install(second["update_id"], confirm=confirm_nonce_for(second),
                    allow_unverified=True, skip_backup=True)
    previous = manager.repository.release_by_status("previous")
    original = manager._switch_pointer

    def interrupted_switch(target):
        original(target)
        raise KeyboardInterrupt("simulated rollback interruption")

    monkeypatch.setattr(manager, "_switch_pointer", interrupted_switch)
    with pytest.raises(KeyboardInterrupt):
        manager.rollback(confirm=previous["release_id"][-8:])
    recovered = _manager(env)
    assert recovered.repository.release_by_status("active")["version"] == "5.6.0"
    assert "5.6.0" in _pointer_text(env / "current")


def test_operator_rollback_does_not_lower_installed_version_floor(env):
    manager = _manager(env)
    first = _import_ok(manager, env, version="5.7.0")
    manager.install(first["update_id"], confirm=confirm_nonce_for(first),
                    allow_unverified=True, skip_backup=True)
    second = _import_ok(manager, env, version="5.8.0")
    manager.install(second["update_id"], confirm=confirm_nonce_for(second),
                    allow_unverified=True, skip_backup=True)
    previous = manager.repository.release_by_status("previous")
    manager.rollback(confirm=previous["release_id"][-8:])
    source = _mini_source(env, "after-rollback-src")
    bundle = env / "after-rollback-bundle"
    build_bundle(source, bundle, version="5.7.1")
    with pytest.raises(sonder_updates.UpdateError, match="older"):
        manager.import_offline(bundle, allow_unverified=True)


def test_rollback_refused_when_previous_release_missing(env):
    import shutil

    manager = _manager(env)
    first = _import_ok(manager, env, version="6.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True,
    )
    second = _import_ok(manager, env, version="6.1.0")
    manager.install(
        second["update_id"], confirm=confirm_nonce_for(second),
        allow_unverified=True,
    )
    previous = manager.repository.release_by_status("previous")
    shutil.rmtree(previous["install_path"])
    with pytest.raises(sonder_updates.UpdateError, match="restore"):
        manager.rollback(confirm=previous["release_id"][-8:])


def test_cancel_only_before_activation(env):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="7.0.0")
    cancelled = manager.cancel(plan["update_id"])
    assert cancelled["status"] == "cancelled"
    with pytest.raises(sonder_updates.UpdateError):
        manager.cancel(plan["update_id"])  # terminal now


def test_status_surfaces_releases_and_nonces(env):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="8.0.0")
    status = manager.status()
    assert status["running_version"]
    mine = next(
        p for p in status["plans"] if p["update_id"] == plan["update_id"]
    )
    assert mine["confirm_nonce"] == confirm_nonce_for(plan)


def test_update_events_are_audited(env):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="9.0.0")
    manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True,
    )
    from sonder_runtime.adapters.persistence.operations_store import OperationsStore

    codes = {e.event_code for e in OperationsStore().recent_events(limit=50)}
    assert "UPDATE_AVAILABLE" in codes
    assert "UPDATE_COMMITTED" in codes


# ---------------------------------------------------------------------------
# The migrate step asked for --json, threw the payload away, and trusted the
# exit code. Combined with `migrate_store`'s early return on an empty
# discovery, a release shipped WITHOUT its `migrations/` directory journalled
# "ok" and activated. These pin the step to the payload it already requests.
# ---------------------------------------------------------------------------


def _payload_source(tmp_path, name, payload_literal):
    """A release whose `migrate --json` prints exactly *payload_literal*."""
    source = tmp_path / name
    package = source / "sonder_runtime"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import sys\n"
        "if 'migrate' in sys.argv:\n"
        f"    print({payload_literal!r})\n"
        "    sys.exit(0)\n"
        "print('{\"ok\": true}')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    (source / "app.py").write_text("print('app')\n", encoding="utf-8")
    return source


def _install_with_payload(manager, env, version, payload_literal):
    source = _payload_source(env, f"payload-{version}", payload_literal)
    bundle = env / f"payload-bundle-{version}"
    build_bundle(source, bundle, version=version)
    plan = manager.import_offline(bundle, allow_unverified=True)
    return manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan), allow_unverified=True
    )


HEALTHY_PAYLOAD = (
    '{"operations": {"db_path": "x", "applied": ["0001_baseline"], "pending": [],'
    ' "unknown": [], "checksum_mismatches": [], "discovered": 1}}'
)


def test_migrate_accepts_a_payload_that_shows_migrations_were_discovered(env):
    manager = _manager(env)
    done = _install_with_payload(manager, env, "4.0.0", HEALTHY_PAYLOAD)
    assert done["status"] == "committed"
    steps = {s["step_name"]: s["status"] for s in
             manager.repository.steps(done["update_id"])}
    assert steps["migrate"] == "ok"


def test_migrate_refuses_a_release_that_shipped_no_migrations(env):
    """Every store discovering zero migrations means `migrations/` is missing."""
    manager = _manager(env)
    payload = (
        '{"operations": {"db_path": "x", "applied": [], "pending": [],'
        ' "unknown": [], "checksum_mismatches": [], "discovered": 0}}'
    )
    result = _install_with_payload(manager, env, "4.1.0", payload)
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_migrate_refuses_when_migrations_remain_pending(env):
    manager = _manager(env)
    payload = (
        '{"operations": {"db_path": "x", "applied": [], "pending": ["0002_next"],'
        ' "unknown": [], "checksum_mismatches": [], "discovered": 2}}'
    )
    result = _install_with_payload(manager, env, "4.2.0", payload)
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_migrate_refuses_an_unreadable_payload(env):
    """Exit 0 with output nothing can parse is not evidence of a migration."""
    manager = _manager(env)
    result = _install_with_payload(manager, env, "4.3.0", "migrations done!")
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_migrate_refuses_a_payload_reporting_an_unknown_ledger(env):
    manager = _manager(env)
    payload = (
        '{"operations": {"db_path": "x", "applied": [], "pending": [],'
        ' "unknown": ["9999_future"], "checksum_mismatches": [], "discovered": 1}}'
    )
    result = _install_with_payload(manager, env, "4.4.0", payload)
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_migrate_refuses_a_payload_with_no_stores_at_all(env):
    manager = _manager(env)
    result = _install_with_payload(manager, env, "4.5.0", "{}")
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_install_carries_the_active_venv_into_the_new_release(env):
    """Bundles exclude venv/ but the units run <current>/venv/bin/python."""
    bootstrap = env / "releases" / "installer-bootstrap"
    (bootstrap / "venv" / "bin").mkdir(parents=True)
    (bootstrap / "venv" / "bin" / "python").write_text("", encoding="utf-8")
    sonder_updates.switch_active_pointer(env / "current", bootstrap)
    manager = _manager(env)

    plan = _import_ok(manager, env, version="1.1.0")
    done = manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan),
        allow_unverified=True, skip_backup=True,
    )
    assert done["status"] == "committed"
    new_release = Path(_pointer_text(env / "current"))
    assert (new_release / "venv" / "bin" / "python").exists()
    assert (new_release / "venv").resolve() == (bootstrap / "venv").resolve()


def test_migrate_timeout_rolls_back_instead_of_stranding_the_plan(env, monkeypatch):
    import subprocess

    manager = _manager(env)
    plan = _import_ok(manager, env, version="5.0.0")

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="migrate", timeout=1)

    monkeypatch.setattr(manager, "_run_in_release", boom)
    result = manager.install(
        plan["update_id"], confirm=confirm_nonce_for(plan), allow_unverified=True,
    )
    assert result["status"] == "rolled_back"
    assert result["error_code"] == "MIGRATION_FAILED"


def test_unexpected_post_publish_exception_is_driven_to_a_terminal_state(env, monkeypatch):
    manager = _manager(env)
    plan = _import_ok(manager, env, version="5.1.0")

    def boom(*_a, **_k):
        raise RuntimeError("health config broke")

    monkeypatch.setattr(manager, "_run_health_checks", boom)
    with pytest.raises(RuntimeError):
        manager.install(
            plan["update_id"], confirm=confirm_nonce_for(plan), allow_unverified=True,
        )
    final = manager.repository.get_plan(plan["update_id"])
    assert final["status"] == "rolled_back"
    assert final["error_code"] == "HEALTH_FAILED"


def test_drain_hook_failure_marks_the_plan_failed(env):
    manager = _manager(env)
    manager._drain_hook = lambda: (_ for _ in ()).throw(RuntimeError("drain broke"))
    plan = _import_ok(manager, env, version="5.2.0")
    with pytest.raises(RuntimeError):
        manager.install(
            plan["update_id"], confirm=confirm_nonce_for(plan), allow_unverified=True,
        )
    final = manager.repository.get_plan(plan["update_id"])
    assert final["status"] == "failed"
    assert final["error_code"] == "DRAIN_FAILED"




def test_symlink_switch_does_not_read_an_unreadable_stale_pointer(tmp_path, monkeypatch):
    link = tmp_path / "current"
    pointer = tmp_path / "current.pointer"
    pointer.write_text("stale", encoding="utf-8")
    target = tmp_path / "release"
    target.mkdir()

    def fake_symlink(src, dst, target_is_directory=False):
        Path(dst).mkdir()

    real_read_bytes = Path.read_bytes

    def guarded_read_bytes(self):
        if self.name == "current.pointer":
            raise PermissionError("denied")
        return real_read_bytes(self)

    monkeypatch.setattr(sonder_updates.os, "symlink", fake_symlink)
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    sonder_updates.switch_active_pointer(link, target)
    assert link.is_dir()


def _mutating_migrate_source(
    tmp_path,
    name: str,
    *,
    db_path: Path,
    migration_id: str,
    migrate_rc: int = 0,
):
    """Build a release whose ``migrate --json`` writes a forward migration into ``db_path``."""
    source = tmp_path / name
    package = source / "sonder_runtime"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import sqlite3, sys\n"
        "if 'migrate' in sys.argv:\n"
        f"    conn = sqlite3.connect({str(db_path)!r})\n"
        "    conn.execute('CREATE TABLE IF NOT EXISTS v2_only_state (k TEXT PRIMARY KEY)')\n"
        "    conn.execute(\"INSERT OR REPLACE INTO v2_only_state VALUES ('migrated')\")\n"
        "    conn.execute(\n"
        "        'INSERT OR IGNORE INTO schema_migrations '\n"
        "        '(migration_id, applied_at_utc, application_version, checksum_sha256, duration_ms) '\n"
        f"        \"VALUES ({migration_id!r}, '2026-12-08T00:00:00Z', '2.0.0', '0'*64, 1)\"\n"
        "    )\n"
        "    conn.commit()\n"
        "    conn.close()\n"
        f"    print({_STUB_MIGRATE_REPORT!r})\n"
        f"    sys.exit({migrate_rc})\n"
        "print('{\"ok\": true}')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    (source / "app.py").write_text("print('app')\n", encoding="utf-8")
    return source


def test_health_failure_after_forward_migration_restores_pre_install_backup(env):
    """M03-08: post-migration health failure must restore live state from the pre-install backup."""
    import sqlite3
    from sonder_runtime.adapters.persistence import migrations as sonder_migrations

    sonder_migrations.migrate_store("memory")
    mem_db = Path(sonder_migrations.store_db_paths()["memory"])
    conn = sqlite3.connect(str(mem_db))
    conn.execute("CREATE TABLE pre_upgrade_marker (val TEXT)")
    conn.execute("INSERT INTO pre_upgrade_marker VALUES ('v1_intact')")
    conn.commit()
    conn.close()

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first), allow_unverified=True,
    )

    src_v2 = _mutating_migrate_source(
        env, "v2-health-fail", db_path=mem_db, migration_id="9999_v2_only", migrate_rc=0,
    )
    bundle_v2 = env / "bundle-v2-health-fail"
    build_bundle(
        src_v2, bundle_v2, version="2.0.0",
        health_checks=[{
            "kind": "command",
            "argv": ["{python}", "-c", "import sys; sys.exit(3)"],
            "timeout_seconds": 30,
        }],
    )
    plan_v2 = manager.import_offline(bundle_v2, allow_unverified=True)
    result = manager.install(
        plan_v2["update_id"], confirm=confirm_nonce_for(plan_v2), allow_unverified=True,
    )

    assert result["status"] == "rolled_back"
    assert result["error_code"] == "HEALTH_FAILED"
    assert manager.repository.release_by_status("active")["version"] == "1.0.0"

    # Forward-migrated table and unknown ledger row must be gone; pre-upgrade data intact.
    status = sonder_migrations.status("memory")
    assert status.unknown == (), f"unknown forward migration survived rollback: {status.unknown}"
    conn = sqlite3.connect(str(mem_db))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "v2_only_state" not in tables, "forward-migrated table survived rollback"
        marker = conn.execute("SELECT val FROM pre_upgrade_marker").fetchone()
        assert marker == ("v1_intact",)
    finally:
        conn.close()
    steps = {s["step_name"]: s["status"] for s in manager.repository.steps(plan_v2["update_id"])}
    assert steps.get("state-restore") == "ok"


def test_partial_migration_failure_without_backup_flags_state_restore_required(env):
    """M03-08: post-migration failure with skip_backup=True must not falsely report rolled_back."""
    from sonder_runtime.adapters.persistence import migrations as sonder_migrations

    sonder_migrations.migrate_store("memory")
    mem_db = Path(sonder_migrations.store_db_paths()["memory"])

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True, skip_backup=True,
    )

    src_v2 = _mutating_migrate_source(
        env, "v2-partial-fail", db_path=mem_db, migration_id="9999_v2_partial", migrate_rc=1,
    )
    bundle_v2 = env / "bundle-v2-partial-fail"
    build_bundle(src_v2, bundle_v2, version="2.0.0")
    plan_v2 = manager.import_offline(bundle_v2, allow_unverified=True)
    result = manager.install(
        plan_v2["update_id"], confirm=confirm_nonce_for(plan_v2),
        allow_unverified=True, skip_backup=True,
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "ROLLBACK_REQUIRES_STATE_RESTORE"


def test_operator_rollback_refuses_when_code_rollback_supported_is_false(env):
    """M03-08: rollback() must enforce manifest rollback.code_rollback_supported."""
    import json

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True, skip_backup=True,
    )

    src_v2 = _mini_source(env, "src-no-code-rollback")
    bundle_v2 = env / "bundle-no-code-rollback"
    built = build_bundle(src_v2, bundle_v2, version="2.0.0")
    manifest_path = Path(built["manifest"])
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw["rollback"]["code_rollback_supported"] = False
    manifest_path.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")

    plan_v2 = manager.import_offline(bundle_v2, allow_unverified=True)
    manager.install(
        plan_v2["update_id"], confirm=confirm_nonce_for(plan_v2),
        allow_unverified=True, skip_backup=True,
    )
    previous = manager.repository.release_by_status("previous")
    with pytest.raises(sonder_updates.UpdateError, match="code-only rollback|state restore"):
        manager.rollback(confirm=previous["release_id"][-8:])
    assert manager.repository.release_by_status("active")["version"] == "2.0.0"


@pytest.mark.parametrize(
    ("policy_key", "policy_value"),
    [
        ("minimum_compatible_previous_version", "1.5.0"),
        ("requires_state_restore_below", "1.5.0"),
    ],
)
def test_operator_rollback_enforces_version_compatibility_bounds(env, policy_key, policy_value):
    """M03-08: rollback() must enforce minimum_compatible_previous_version and requires_state_restore_below."""
    import json

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True, skip_backup=True,
    )

    src_v2 = _mini_source(env, f"src-{policy_key}")
    bundle_v2 = env / f"bundle-{policy_key}"
    built = build_bundle(src_v2, bundle_v2, version="2.0.0")
    manifest_path = Path(built["manifest"])
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw["rollback"][policy_key] = policy_value
    manifest_path.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")

    plan_v2 = manager.import_offline(bundle_v2, allow_unverified=True)
    manager.install(
        plan_v2["update_id"], confirm=confirm_nonce_for(plan_v2),
        allow_unverified=True, skip_backup=True,
    )
    previous = manager.repository.release_by_status("previous")
    with pytest.raises(sonder_updates.UpdateError, match="state restore"):
        manager.rollback(confirm=previous["release_id"][-8:])
    assert manager.repository.release_by_status("active")["version"] == "2.0.0"


def test_operator_rollback_refuses_when_live_store_has_forward_migrations(env):
    """M03-08: rollback() must refuse code-only rollback when live stores are newer than previous."""
    import sqlite3
    from sonder_runtime.adapters.persistence import migrations as sonder_migrations

    sonder_migrations.migrate_store("memory")
    mem_db = Path(sonder_migrations.store_db_paths()["memory"])

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True, skip_backup=True,
    )
    second = _import_ok(manager, env, version="2.0.0")
    manager.install(
        second["update_id"], confirm=confirm_nonce_for(second),
        allow_unverified=True, skip_backup=True,
    )

    conn = sqlite3.connect(str(mem_db))
    conn.execute(
        "INSERT INTO schema_migrations "
        "(migration_id, applied_at_utc, application_version, checksum_sha256, duration_ms) "
        "VALUES ('9999_future_v2', '2026-12-08T00:00:00Z', '2.0.0', '0000000000000000000000000000000000000000000000000000000000000000', 1)"
    )
    conn.commit()
    conn.close()

    previous = manager.repository.release_by_status("previous")
    with pytest.raises(sonder_updates.UpdateError, match="state restore|unknown|newer"):
        manager.rollback(confirm=previous["release_id"][-8:])
    assert manager.repository.release_by_status("active")["version"] == "2.0.0"


def test_rollback_verification_does_not_recreate_store_created_by_migrate(env):
    """Review G03: a store database created by migrate must stay gone after rollback.

    The post-rollback schema check used to call ``migrations.status``, which
    opens the database read-write and runs the ledger DDL, so it recreated the
    store files the rollback had just removed.  The install and backup steps
    open every store, so the pre-migration snapshot is taken here directly,
    after the store is removed, exactly as ``install`` takes it before migrate.
    """
    import sqlite3

    import sonder_runtime.adapters.backup as sonder_backup
    from sonder_runtime.adapters.persistence import migrations as sonder_migrations
    from sonder_runtime.bootstrap.app import default_app

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first), allow_unverified=True,
    )
    target = str(env / "backups-direct")
    created = default_app().backup.create(target)
    raw_path = getattr(created, "path", None)
    if raw_path is not None:
        backup_path = Path(raw_path)
    else:
        backup_path = next(
            Path(entry["path"])
            for entry in sonder_backup.list_backups(target)
            if entry.get("backup_id") == created.backup_id
        )

    new_db = Path(sonder_migrations.store_db_paths()["jobs"])
    for suffix in ("", "-wal", "-shm"):
        new_db.with_name(new_db.name + suffix).unlink(missing_ok=True)
    snapshot = manager._snapshot_store_states()
    assert snapshot["jobs"]["exists"] is False
    assert not new_db.exists(), "snapshot must not create a missing store"

    # What a forward migrate does to a store that did not exist yet.
    conn = sqlite3.connect(str(new_db))
    conn.execute("CREATE TABLE v2_only_state (k TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    ok, detail, evidence = manager._restore_post_migration_state(
        {"backup_id": created.backup_id},
        backup_path=backup_path,
        pre_migration_state=snapshot,
    )

    assert ok, detail
    assert "jobs.db" in evidence["removed_new_stores"]
    assert not new_db.exists(), "rollback verification recreated a removed store"


def test_operator_rollback_compatibility_check_creates_no_store_files(env):
    """Review G03: the code-only rollback schema check must be read-only."""
    from sonder_runtime.adapters.persistence import migrations as sonder_migrations

    manager = _manager(env)
    first = _import_ok(manager, env, version="1.0.0")
    manager.install(
        first["update_id"], confirm=confirm_nonce_for(first),
        allow_unverified=True, skip_backup=True,
    )
    second = _import_ok(manager, env, version="2.0.0")
    manager.install(
        second["update_id"], confirm=confirm_nonce_for(second),
        allow_unverified=True, skip_backup=True,
    )

    db_paths = {
        store: Path(path) for store, path in sonder_migrations.store_db_paths().items()
    }
    # Installs open every store; remove one that holds nothing yet so the
    # rollback has a missing database it must leave missing.
    jobs_db = db_paths["jobs"]
    for suffix in ("", "-wal", "-shm"):
        jobs_db.with_name(jobs_db.name + suffix).unlink(missing_ok=True)
    missing_before = {store for store, path in db_paths.items() if not path.exists()}
    assert "jobs" in missing_before

    previous = manager.repository.release_by_status("previous")
    manager.rollback(confirm=previous["release_id"][-8:])

    assert manager.repository.release_by_status("active")["version"] == "1.0.0"
    created = sorted(store for store in missing_before if db_paths[store].exists())
    assert created == [], f"rollback compatibility check created store databases: {created}"
