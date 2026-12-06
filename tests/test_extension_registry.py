from hashlib import sha256
import logging

import pytest

from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionProvenance,
    ExtensionProvenanceAdmission,
    ProvenanceInventory,
    SignatureRecord,
    TrustLevel,
    TrustRecord,
)
from sonder_runtime.application.extensions.registry import (
    ExtensionAlreadyInstalledError,
    ExtensionHealthState,
    ExtensionNotFoundError,
    ExtensionRegistry,
    ExtensionRegistryError,
    ExtensionScope,
)
from sonder_runtime.domain.extensions.manifest import ExtensionHealth, ExtensionIdentity, ExtensionManifest
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt
from tests.extension_signature_fixtures import accept_all_signatures_for_tests, reject_all_signatures_for_tests


def _hash(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _manifest(name: str = "search", version: str = "1.2.3", *, crash_limit: int = 2) -> ExtensionManifest:
    return ExtensionManifest(
        ExtensionIdentity(name, "sonder"), version, "extension-v1",
        health=ExtensionHealth(crash_limit=crash_limit),
    )


def _inventory(manifest: ExtensionManifest, artifact_digest: str | None = None) -> ProvenanceInventory:
    digest = manifest.digest()
    return ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry", artifact_digest or _hash("artifact"), digest,
        SignatureRecord("release-key", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])


def _receipt(digest: str | None = None) -> ExtensionArtifactReceipt:
    return ExtensionArtifactReceipt("C:/staging/search.pkg", digest or _hash("artifact"), 8)


def _registry(manifest: ExtensionManifest) -> ExtensionRegistry:
    return ExtensionRegistry(provenance=_inventory(manifest), signature_verifier=accept_all_signatures_for_tests)


def test_project_and_global_slots_are_typed_and_snapshot_sorted():
    manifest = _manifest()
    registry = _registry(manifest)
    global_record = registry.install(manifest, scope="global", artifact=_receipt())
    project_record = registry.install(
        manifest, scope=ExtensionScope.PROJECT, project_id="project-b", artifact=_receipt(),
    )

    assert global_record.enabled and global_record.healthy
    assert project_record.project_id == "project-b"
    snapshot = registry.snapshot()
    assert [record.key for record in snapshot] == [
        ("global", "", "sonder.search"), ("project", "project-b", "sonder.search")
    ]
    assert snapshot.digest == registry.snapshot().digest


def test_install_rejects_duplicate_and_invalid_scope_without_mutation():
    manifest = _manifest()
    registry = _registry(manifest)
    registry.install(manifest, scope="global")
    with pytest.raises(ExtensionAlreadyInstalledError):
        registry.install(manifest, scope="global")
    with pytest.raises(ExtensionRegistryError):
        registry.install(manifest, scope="project")
    assert len(registry.snapshot()) == 1


def test_missing_provenance_fails_closed_and_diagnostic_is_deterministic():
    registry = ExtensionRegistry(provenance=ProvenanceInventory.build([]), signature_verifier=accept_all_signatures_for_tests)
    record = registry.install(_manifest(), scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert not record.enabled
    diagnostic = registry.repair_diagnostics()[0]
    assert diagnostic.codes == ("provenance-missing",)
    assert diagnostic.recommended_action == "review-provenance"


def test_verified_artifact_admission_binds_digest_and_rejects_tampering():
    manifest = _manifest()
    registry = _registry(manifest)
    receipt = ExtensionArtifactReceipt("C:/staging/search.pkg", _hash("artifact"), 8, "https://example.test/search.pkg")
    installed = registry.install_verified(
        manifest, receipt, scope="global",
    )
    assert installed.artifact == receipt
    with pytest.raises(ExtensionRegistryError, match="artifact digest"):
        _registry(manifest).install_verified(
            manifest,
            ExtensionArtifactReceipt("C:/staging/search-tampered.pkg", _hash("wrong"), 5),
            scope="global",
        )


def test_verified_artifact_admission_rejects_unlisted_version_even_with_matching_digest():
    manifest = _manifest()
    registry = _registry(manifest)
    with pytest.raises(ExtensionRegistryError, match="version is not listed"):
        registry.install_verified(
            _manifest(version="1.2.4"),
            ExtensionArtifactReceipt("C:/staging/search.pkg", _hash("artifact"), 8),
            scope="global",
        )


def test_disable_enable_and_quarantine_from_repeated_crash():
    manifest = _manifest(crash_limit=2)
    registry = _registry(manifest)
    registry.install(manifest, scope="global", artifact=_receipt())
    assert not registry.disable("sonder.search", scope="global").enabled
    assert registry.enable("sonder.search", scope="global").enabled
    assert not registry.record_crash("sonder.search", scope="global").health_state is ExtensionHealthState.QUARANTINED
    quarantined = registry.record_crash("sonder.search", scope="global")
    assert quarantined.health_state is ExtensionHealthState.QUARANTINED
    assert not quarantined.enabled
    assert registry.enable("sonder.search", scope="global").enabled is False


def test_update_replaces_version_in_place_and_preserves_slot():
    first = _manifest()
    second = _manifest(version="1.2.4")
    registry = ExtensionRegistry(provenance=_inventory(first), signature_verifier=accept_all_signatures_for_tests)
    registry.install(first, scope="project", project_id="alpha")
    updated = registry.update(second, scope="project", project_id="alpha")
    assert updated.version == "1.2.4"
    assert updated.project_id == "alpha"
    assert len(registry.snapshot()) == 1


def test_registry_does_not_mutate_external_manifest_or_provenance_state():
    manifest = _manifest()
    inventory = _inventory(manifest)
    registry = ExtensionRegistry(provenance=inventory, signature_verifier=accept_all_signatures_for_tests)
    before = inventory.digest
    record = registry.install(manifest, scope="global")
    assert record.manifest is manifest
    assert inventory.digest == before
    assert registry.snapshot().records[0].manifest_digest == manifest.digest()


class _MemoryRepository:
    def __init__(self, records=()):
        self.records = tuple(records)

    def load(self):
        return self.records

    def save(self, records):
        self.records = tuple(records)


def test_registry_without_provenance_fails_closed():
    registry = ExtensionRegistry(signature_verifier=accept_all_signatures_for_tests)
    record = registry.install(_manifest(), scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert record.health_reasons == ("provenance-missing",)
    assert not record.enabled
    assert registry.enable("sonder.search", scope="global").enabled is False
    assert registry.evaluate_health("sonder.search", scope="global").healthy is False
    assert registry.repair_diagnostics()[0].recommended_action == "review-provenance"
    assert registry.provenance_inventory.records == ()


def test_registry_without_provenance_rejects_unbound_artifact():
    receipt = ExtensionArtifactReceipt("C:/staging/search.pkg", _hash("artifact"), 8)
    with pytest.raises(ExtensionRegistryError, match="version is not listed"):
        ExtensionRegistry(signature_verifier=accept_all_signatures_for_tests).install_verified(
            _manifest(), receipt, scope="global",
        )


def test_registry_without_provenance_downgrades_persisted_healthy_record():
    manifest = _manifest()
    trusted = _registry(manifest)
    healthy = trusted.install(manifest, scope="global", artifact=_receipt())
    assert healthy.healthy and healthy.enabled
    repository = _MemoryRepository([healthy])

    restored = ExtensionRegistry(repository=repository, signature_verifier=accept_all_signatures_for_tests).get("sonder.search", scope="global")
    assert restored.health_state is ExtensionHealthState.UNVERIFIED
    assert restored.enabled is False
    assert repository.records[0].enabled is False


def test_signatures_count_as_verified_only_through_an_injected_verifier():
    manifest = _manifest()
    record = ExtensionRegistry(provenance=_inventory(manifest)).install(manifest, scope="global")
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert record.health_reasons == ("provenance-unverified",)
    assert not record.enabled


@pytest.mark.parametrize("operation", ["install", "update"])
def test_callers_cannot_assert_signature_verification(operation):
    manifest = _manifest()
    registry = ExtensionRegistry(provenance=_inventory(manifest))
    if operation == "update":
        registry.install(manifest, scope="global")
    with pytest.raises(TypeError, match="signatures_verified"):
        getattr(registry, operation)(manifest, scope="global", signatures_verified=True)
    with pytest.raises(TypeError, match="signatures_verified"):
        registry.evaluate_health(manifest.extension_id, scope="global", signatures_verified=True)


def test_verifier_receives_the_provenance_signing_material_and_signature():
    manifest = _manifest()
    inventory = _inventory(manifest)
    calls = []

    def verifier(material, signature):
        calls.append((material, signature))
        return True

    record = ExtensionRegistry(provenance=inventory, signature_verifier=verifier).install(
        manifest, scope="global", artifact=_receipt(),
    )
    provenance = inventory.record(manifest.extension_id)
    assert record.healthy and record.enabled
    assert calls == [(provenance.signing_material(), provenance.signature)]


@pytest.mark.parametrize("verifier", [
    reject_all_signatures_for_tests,
    lambda _material, _signature: 1,
    lambda _material, _signature: "yes",
])
def test_verifier_must_return_true_exactly(verifier):
    manifest = _manifest()
    record = ExtensionRegistry(provenance=_inventory(manifest), signature_verifier=verifier).install(
        manifest, scope="global",
    )
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert not record.enabled


def test_raising_verifier_fails_closed():
    def verifier(_material, _signature):
        raise RuntimeError("verifier offline")

    manifest = _manifest()
    record = ExtensionRegistry(provenance=_inventory(manifest), signature_verifier=verifier).install(
        manifest, scope="global",
    )
    assert record.health_state is ExtensionHealthState.UNVERIFIED


def test_non_callable_verifier_is_rejected():
    with pytest.raises(TypeError, match="signature_verifier"):
        ExtensionRegistry(signature_verifier=True)


def test_evaluate_health_uses_the_injected_verifier():
    manifest = _manifest()
    record = _registry(manifest).install(manifest, scope="global", artifact=_receipt())
    repository = _MemoryRepository([record])
    unverified = ExtensionRegistry(provenance=_inventory(manifest), repository=repository)
    assert unverified.get(manifest.extension_id, scope="global").health_state is ExtensionHealthState.UNVERIFIED
    assert unverified.evaluate_health(manifest.extension_id, scope="global").healthy is False

    verified = ExtensionRegistry(
        provenance=_inventory(manifest), repository=repository, signature_verifier=accept_all_signatures_for_tests,
    )
    repaired = verified.evaluate_health(manifest.extension_id, scope="global")
    assert repaired.healthy and repaired.enabled is False
    assert verified.enable(manifest.extension_id, scope="global").enabled is True


def test_healthy_requires_an_artifact_receipt_bound_by_provenance():
    manifest = _manifest()
    missing = _registry(manifest).install(manifest, scope="global")
    assert missing.health_state is ExtensionHealthState.UNVERIFIED
    assert missing.health_reasons == ("artifact-missing",)
    assert missing.enabled is False
    bound = _registry(manifest).install(manifest, scope="global", artifact=_receipt())
    assert bound.healthy and bound.enabled


def test_update_cannot_create_an_installation():
    manifest = _manifest()
    registry = _registry(manifest)
    with pytest.raises(ExtensionNotFoundError):
        registry.update(manifest, scope="global", artifact=_receipt())
    with pytest.raises(ExtensionNotFoundError):
        registry.update(manifest, scope="project", project_id="alpha", artifact=_receipt())
    assert len(registry.snapshot()) == 0


def test_update_does_not_carry_a_stale_receipt_to_a_new_build():
    first = _manifest()
    second = _manifest(version="1.2.4")
    old = _registry(first).install(first, scope="global", artifact=_receipt())
    assert old.healthy
    registry = ExtensionRegistry(
        provenance=_inventory(second, _hash("artifact-2")), repository=_MemoryRepository([old]),
        signature_verifier=accept_all_signatures_for_tests,
    )
    stale = registry.update(second, scope="global")
    assert stale.health_state is ExtensionHealthState.UNVERIFIED
    assert stale.health_reasons == ("artifact-digest-mismatch",)
    assert stale.enabled is False
    assert stale.artifact == old.artifact
    fresh = registry.update(second, scope="global", artifact=_receipt(_hash("artifact-2")))
    assert fresh.healthy and fresh.enabled


def test_verifier_error_details_are_not_logged(caplog):
    def verifier(_material, _signature):
        raise RuntimeError("token=do-not-log-this")

    manifest = _manifest()
    with caplog.at_level(logging.WARNING, logger="sonder_runtime.application.extensions.registry"):
        ExtensionRegistry(provenance=_inventory(manifest), signature_verifier=verifier).install(
            manifest, scope="global", artifact=_receipt(),
        )
    assert "RuntimeError" in caplog.text
    assert "do-not-log-this" not in caplog.text
