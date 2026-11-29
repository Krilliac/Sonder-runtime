"""The extension facade must not claim signatures it never verified (item #19).

``ExtensionApplicationFacade.install_verified`` admits an artifact from an
accepted artifact-fetch result.  That result proves a digest, a size and a
file type; it does not cryptographically verify the provenance signature that
``ExtensionProvenanceAdmission`` asks about.  No extension signature verifier
exists in the runtime, so an install through this boundary must land as
``unverified`` (disabled, not runnable), never ``healthy``.
"""
from __future__ import annotations

from hashlib import sha256

import pytest

from sonder_runtime.adapters.extensions.host import ExtensionHost
from sonder_runtime.application.extensions.experiments import EphemeralExperimentManager
from sonder_runtime.application.extensions.facade import (
    ExtensionApplicationFacade,
    ExtensionAuthority,
)
from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionHealthState,
    ExtensionProvenance,
    ProvenanceInventory,
    SignatureRecord,
    TrustLevel,
    TrustRecord,
)
from sonder_runtime.application.extensions.registry import (
    ExtensionRegistry,
    ExtensionRegistryError,
)
from sonder_runtime.domain.extensions.manifest import ExtensionIdentity, ExtensionManifest


_ARTIFACT = b"extension-artifact"
_AUTHORITY = ExtensionAuthority(
    "operator",
    frozenset({"install", "enable", "registry_health", "define_installed"}),
)


def _manifest() -> ExtensionManifest:
    return ExtensionManifest(ExtensionIdentity("worker", "sonder"), "1.0.0", "extension-v1")


def _facade(manifest: ExtensionManifest, *, signature_label_verified: bool = False):
    digest = manifest.digest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry",
        sha256(_ARTIFACT).hexdigest(), digest,
        SignatureRecord("release", "ed25519", "not-a-real-signature", digest,
                        verified=signature_label_verified),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    # Starts are denied; the host factory exists only to satisfy the manager.
    manager = EphemeralExperimentManager(
        lambda _definition: False,
        host_factory=lambda definition, directory: ExtensionHost(definition.argv, cwd=directory),
    )
    return ExtensionApplicationFacade(ExtensionRegistry(provenance=inventory), manager), manager


def _fetch_result(payload: bytes = _ARTIFACT, **extra: object) -> dict[str, object]:
    result: dict[str, object] = {
        "ok": True,
        "path": "C:/staging/worker.pkg",
        "sha256": sha256(payload).hexdigest(),
        "bytes": len(payload),
        "final_url": "https://example.test/worker.pkg",
    }
    result.update(extra)
    return result


def test_install_verified_without_a_signature_verifier_is_unverified_and_disabled():
    manifest = _manifest()
    facade, manager = _facade(manifest)
    try:
        record = facade.install_verified(
            manifest, _fetch_result(), scope="global", project_id=None, authority=_AUTHORITY,
        )
        assert record.health_state is ExtensionHealthState.UNVERIFIED
        assert record.health_reasons == ("provenance-unverified",)
        assert record.enabled is False
        assert record.healthy is False
        # The artifact digest check still ran and its evidence is retained.
        assert record.artifact is not None
        assert record.artifact.artifact_digest == sha256(_ARTIFACT).hexdigest()

        # enable cannot promote an unverified record.
        enabled = facade.enable(manifest.extension_id, scope="global", project_id=None, authority=_AUTHORITY)
        assert enabled.enabled is False

        # Nothing can run from it.
        with pytest.raises(ExtensionRegistryError, match="not runnable: unverified"):
            facade.define_installed(
                "trial", manifest.extension_id, ("python", "-c", "pass"),
                scope="global", project_id=None, authority=_AUTHORITY,
            )

        # Status surfaces mark it for provenance review.
        health = facade.registry_health(_AUTHORITY)
        diagnostics = [d for d in health.diagnostics if d.extension_id == manifest.extension_id]
        assert len(diagnostics) == 1
        assert "provenance-unverified" in diagnostics[0].codes
        assert diagnostics[0].recommended_action == "review-provenance"
    finally:
        manager.close()


def test_authenticode_or_labelled_signature_does_not_count_as_extension_signature():
    """Neither the fetch result's Authenticode flag nor an operator label is a verifier."""
    manifest = _manifest()
    facade, manager = _facade(manifest, signature_label_verified=True)
    try:
        record = facade.install_verified(
            manifest, _fetch_result(signature_verified=True),
            scope="global", project_id=None, authority=_AUTHORITY,
        )
        assert record.health_state is ExtensionHealthState.UNVERIFIED
        assert record.enabled is False
    finally:
        manager.close()


def test_tampered_artifact_is_rejected_before_any_record_is_written():
    manifest = _manifest()
    facade, manager = _facade(manifest)
    try:
        with pytest.raises(ExtensionRegistryError, match="not bound by extension provenance"):
            facade.install_verified(
                manifest, _fetch_result(b"tampered-artifact"),
                scope="global", project_id=None, authority=_AUTHORITY,
            )
        assert facade.registry_health(_AUTHORITY).snapshot.records == ()
    finally:
        manager.close()


def test_rejected_fetch_result_is_not_admitted():
    manifest = _manifest()
    facade, manager = _facade(manifest)
    try:
        with pytest.raises(ValueError, match="did not produce an accepted result"):
            facade.install_verified(
                manifest, _fetch_result(ok=False),
                scope="global", project_id=None, authority=_AUTHORITY,
            )
        assert facade.registry_health(_AUTHORITY).snapshot.records == ()
    finally:
        manager.close()
