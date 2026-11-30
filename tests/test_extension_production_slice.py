"""Focused production integration coverage for durable extension state."""
from __future__ import annotations

from hashlib import sha256
import json
import sqlite3
import sys

import pytest

from sonder_runtime.adapters.extensions.host import ExtensionHost, ExtensionHostCrashed, ExtensionHostLimits
from sonder_runtime.adapters.persistence.sqlite.extensions import SQLiteExtensionStateRepository
from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionProvenance, ProvenanceInventory, SignatureRecord, TrustLevel, TrustRecord,
)
from sonder_runtime.application.extensions.registry import (
    REVALIDATED_ON_LOAD, ExtensionHealthState, ExtensionRegistry, ExtensionRegistryError,
)
from sonder_runtime.application.extensions.experiments import EphemeralExperimentManager
from sonder_runtime.application.extensions.facade import ExtensionApplicationFacade, ExtensionAuthority
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.domain.extensions.manifest import ExtensionHealth, ExtensionIdentity, ExtensionManifest
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt
from tests.extension_signature_fixtures import accept_all_signatures_for_tests


def _manifest(version="1.0.0", crash_limit=2):
    return ExtensionManifest(ExtensionIdentity("worker", "sonder"), version, "extension-v1",
                             health=ExtensionHealth(crash_limit=crash_limit))


def _trusted(manifest, artifact=b"artifact"):
    digest = manifest.digest()
    return ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry", sha256(artifact).hexdigest(), digest,
        SignatureRecord("release", "ed25519", "sig", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])


def _receipt():
    return ExtensionArtifactReceipt("C:/staging/worker.pkg", sha256(b"artifact").hexdigest(), 8)


def test_sqlite_registry_state_survives_reconstruction_and_retains_quarantine(tmp_path):
    manifest = _manifest(crash_limit=1)
    repository = SQLiteExtensionStateRepository(tmp_path / "extensions.db")
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="global")
    record = registry.record_crash(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.QUARANTINED

    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=repository)
    restored_record = restored.get(manifest.extension_id, scope="global")
    assert restored_record.health_state is ExtensionHealthState.QUARANTINED
    assert restored_record.enabled is False
    assert restored_record.crash_count == 1


def test_sqlite_registry_keeps_project_crash_budgets_independent(tmp_path):
    manifest = _manifest(crash_limit=2)
    repository = SQLiteExtensionStateRepository(tmp_path / "extensions.db")
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="project", project_id="alpha", artifact=_receipt())
    registry.install(manifest, scope="project", project_id="beta", artifact=_receipt())

    registry.record_crash(manifest.extension_id, scope="project", project_id="alpha")
    beta = registry.record_crash(manifest.extension_id, scope="project", project_id="beta")

    assert beta.health_state is ExtensionHealthState.HEALTHY
    assert beta.crash_count == 1
    assert registry.get(manifest.extension_id, scope="project", project_id="alpha").crash_count == 1


def test_sqlite_registry_persists_operator_disable(tmp_path):
    manifest = _manifest()
    repository = SQLiteExtensionStateRepository(tmp_path / "extensions.db")
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="global", artifact=_receipt())

    registry.disable(manifest.extension_id, scope="global")

    restored = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    record = restored.get(manifest.extension_id, scope="global")
    assert record.enabled is False
    assert record.healthy


def test_sqlite_registry_persists_verified_artifact_receipt(tmp_path):
    manifest = _manifest()
    repository = SQLiteExtensionStateRepository(tmp_path / "extensions.db")
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    receipt = ExtensionArtifactReceipt(
        "C:/staging/worker.pkg", sha256(b"artifact").hexdigest(), 8,
        "https://example.test/worker.pkg",
    )
    registry.install_verified(manifest, receipt, scope="global")
    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=repository)
    record = restored.get(manifest.extension_id, scope="global")
    assert record.artifact == receipt


def test_production_composition_uses_durable_fail_closed_registry(tmp_path, monkeypatch):
    bootstrap_app.reset_for_tests()
    monkeypatch.setenv("SONDER_EXTENSIONS_DB", str(tmp_path / "extensions.db"))
    application = bootstrap_app.build_application()
    try:
        assert application.extension_facade().registry_health(
            ExtensionAuthority("test", frozenset({"registry_health"}))
        ).persistence == "durable"
    finally:
        bootstrap_app.reset_for_tests()


def test_production_health_exposes_empty_provenance_inventory_fail_closed(tmp_path, monkeypatch):
    bootstrap_app.reset_for_tests()
    monkeypatch.setenv("SONDER_EXTENSIONS_DB", str(tmp_path / "extensions.db"))
    application = bootstrap_app.build_application()
    try:
        health = application.extension_facade().registry_health(
            ExtensionAuthority("test", frozenset({"registry_health"}))
        )
        assert health.provenance_records == 0
        assert health.provenance_digest
        assert application.extension_registry().provenance_inventory.records == ()
    finally:
        bootstrap_app.reset_for_tests()


def test_host_restart_budget_remains_bounded_after_child_crash():
    source = 'import json,sys; print(json.dumps({"type":"ready"}), flush=True); next(sys.stdin); raise SystemExit(7)'
    host = ExtensionHost([sys.executable, "-c", source], limits=ExtensionHostLimits(max_restarts=1, max_crashes=1))
    try:
        try:
            host.call("crash")
        except ExtensionHostCrashed:
            pass
        assert host.stats.restarts <= 1
        assert host.stats.launches <= 2
    finally:
        host.close()


def test_sqlite_registry_rejects_tampered_duplicated_record_fields(tmp_path):
    manifest = _manifest()
    repository = SQLiteExtensionStateRepository(tmp_path / "extensions.db")
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="global")
    with sqlite3.connect(str(tmp_path / "extensions.db")) as connection:
        row = connection.execute("SELECT slot, record_json FROM extension_registry_state").fetchone()
        payload = json.loads(row[1])
        payload["version"] = "9.9.9"
        connection.execute(
            "UPDATE extension_registry_state SET record_json = ? WHERE slot = ?",
            (json.dumps(payload), row[0]),
        )
    with pytest.raises(ValueError, match="version mismatch"):
        SQLiteExtensionStateRepository(tmp_path / "extensions.db").load()


def _edit_row(db_path, **changes):
    with sqlite3.connect(str(db_path)) as connection:
        slot, record_json = connection.execute("SELECT slot, record_json FROM extension_registry_state").fetchone()
        payload = json.loads(record_json)
        payload.update(changes)
        connection.execute(
            "UPDATE extension_registry_state SET record_json = ? WHERE slot = ?",
            (json.dumps(payload), slot),
        )


def test_persisted_healthy_record_is_revalidated_and_downgraded_on_load(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    receipt = ExtensionArtifactReceipt("C:/staging/worker.pkg", sha256(b"artifact").hexdigest(), 8)
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install_verified(manifest, receipt, scope="global")
    registry.record_crash(manifest.extension_id, scope="global")
    stored = registry.get(manifest.extension_id, scope="global")
    assert stored.healthy and stored.enabled

    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    record = restored.get(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert record.enabled is False
    assert record.health_reasons == ("provenance-unverified", REVALIDATED_ON_LOAD)
    # The record is kept, not wiped: manifest, artifact and crash evidence survive.
    assert record.manifest == manifest
    assert record.artifact == receipt
    assert record.crash_count == 1
    diagnostic = restored.repair_diagnostics()[0]
    assert REVALIDATED_ON_LOAD in diagnostic.codes
    assert diagnostic.recommended_action == "review-provenance"
    # The downgrade is persisted, not only applied in memory.
    persisted = SQLiteExtensionStateRepository(db_path).load()[0]
    assert persisted.health_state is ExtensionHealthState.UNVERIFIED
    assert persisted.enabled is False


def test_hand_edited_healthy_row_is_not_runnable_after_load(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    # Production default: no signature verifier, so the install is UNVERIFIED.
    registry = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    assert registry.install(manifest, scope="global").enabled is False
    _edit_row(db_path, enabled=True, health_state="healthy", health_reasons=[])

    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    manager = EphemeralExperimentManager(
        lambda _definition: True, host_factory=lambda _definition, _directory: None, temp_root=tmp_path,
    )
    try:
        facade = ExtensionApplicationFacade(restored, manager)
        with pytest.raises(ExtensionRegistryError, match="not runnable"):
            facade.define_installed(
                "tampered", manifest.extension_id, [sys.executable, "-c", "pass"],
                scope="global", project_id=None,
                authority=ExtensionAuthority("test", frozenset({"define_installed"})),
            )
    finally:
        manager.close()
    record = restored.get(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert restored.enable(manifest.extension_id, scope="global").enabled is False


def test_enabled_unhealthy_row_keeps_its_state_and_loses_enabled_on_load(tmp_path):
    manifest = _manifest(crash_limit=1)
    db_path = tmp_path / "extensions.db"
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="global")
    registry.record_crash(manifest.extension_id, scope="global")
    _edit_row(db_path, enabled=True)

    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    record = restored.get(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.QUARANTINED
    assert record.quarantine is not None and record.quarantine.quarantined
    assert record.enabled is False
    assert record.health_reasons == ("repeated-crash", REVALIDATED_ON_LOAD)
    assert SQLiteExtensionStateRepository(db_path).load()[0].enabled is False


def test_already_unrunnable_row_is_loaded_unchanged(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    # Production default: no signature verifier, so the install is UNVERIFIED.
    registry = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    registry.install(manifest, scope="global")
    before = registry.snapshot().digest

    restored = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    assert restored.snapshot().digest == before
    assert REVALIDATED_ON_LOAD not in restored.get(manifest.extension_id, scope="global").health_reasons


def test_verified_record_stays_runnable_across_restart_with_a_verifier(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    registry = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install(manifest, scope="global", artifact=_receipt())
    before = registry.snapshot().digest

    restored = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    record = restored.get(manifest.extension_id, scope="global")
    assert record.healthy and record.enabled
    assert restored.snapshot().digest == before


def test_downgraded_record_is_recoverable_once_a_verifier_admits_it(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    ).install(manifest, scope="global", artifact=_receipt())
    downgraded = ExtensionRegistry(provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path))
    assert downgraded.get(manifest.extension_id, scope="global").enabled is False

    verified = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    repaired = verified.evaluate_health(manifest.extension_id, scope="global")
    assert repaired.healthy and repaired.enabled is False
    assert REVALIDATED_ON_LOAD not in repaired.health_reasons
    assert verified.enable(manifest.extension_id, scope="global").enabled is True


def test_revoked_build_is_downgraded_after_restart(tmp_path):
    manifest = _manifest()
    db_path = tmp_path / "extensions.db"
    receipt = ExtensionArtifactReceipt("C:/staging/worker.pkg", sha256(b"artifact").hexdigest(), 8)
    installed = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    ).install_verified(manifest, receipt, scope="global")
    assert installed.healthy and installed.enabled

    restored = ExtensionRegistry(
        provenance=_trusted(manifest, artifact=b"rebuilt"), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    record = restored.get(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert record.health_reasons == ("artifact-digest-mismatch", REVALIDATED_ON_LOAD)
    assert record.enabled is False
    assert record.artifact == receipt
    assert SQLiteExtensionStateRepository(db_path).load()[0].enabled is False


def test_reload_evaluates_with_no_granted_permissions_like_the_facade(tmp_path):
    manifest = ExtensionManifest(
        ExtensionIdentity("worker", "sonder"), "1.0.0", "extension-v1", permissions=("filesystem.read",),
    )
    db_path = tmp_path / "extensions.db"
    receipt = ExtensionArtifactReceipt("C:/staging/worker.pkg", sha256(b"artifact").hexdigest(), 8)
    installed = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    ).install_verified(manifest, receipt, scope="global", granted_permissions={"filesystem.read"})
    assert installed.healthy and installed.enabled

    restored = ExtensionRegistry(
        provenance=_trusted(manifest), repository=SQLiteExtensionStateRepository(db_path),
        signature_verifier=accept_all_signatures_for_tests,
    )
    record = restored.get(manifest.extension_id, scope="global")
    assert record.health_state is ExtensionHealthState.QUARANTINED
    assert record.health_reasons == ("permission-denied:filesystem.read", REVALIDATED_ON_LOAD)
    assert record.enabled is False
    repaired = restored.evaluate_health(
        manifest.extension_id, scope="global", granted_permissions={"filesystem.read"},
    )
    assert repaired.healthy
