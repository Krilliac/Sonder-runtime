"""Application and interface exposure tests for EXT-004 through EXT-007."""
from __future__ import annotations

from io import StringIO
from hashlib import sha256
import json
import sys

import pytest

from sonder_runtime.adapters.extensions.host import ExtensionHost
from sonder_runtime.application.extensions.experiments import (
    EphemeralExperimentManager,
    ExperimentStartupDenied,
)
from sonder_runtime.application.extensions.facade import (
    ExtensionApplicationFacade,
    ExtensionAuthority,
    ExtensionAuthorityDenied,
)
from sonder_runtime.application.extensions.registry import ExtensionRegistry
from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionProvenance, ProvenanceInventory, SignatureRecord, TrustLevel, TrustRecord,
)
from sonder_runtime.domain.extensions.manifest import ExtensionHealth, ExtensionIdentity, ExtensionManifest
from sonder_runtime.domain.extensions.manifest import ExtensionResources
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt
from sonder_runtime.interfaces.cli.extensions import ExtensionCommand
from sonder_runtime.interfaces.http.facades.extensions import dispatch_extension_route
from tests.extension_signature_fixtures import accept_all_signatures_for_tests


SERVER = 'import json,sys; print(json.dumps({"type":"ready"}), flush=True); sys.stdin.read()'


def _authority(*operations: str) -> ExtensionAuthority:
    return ExtensionAuthority("test-admin", frozenset(operations))


def _facade(*, allow_start: bool = True):
    def factory(definition, directory):
        return ExtensionHost(definition.argv, cwd=directory)

    manager = EphemeralExperimentManager(
        lambda definition: allow_start,
        host_factory=factory,
    )
    return ExtensionApplicationFacade(ExtensionRegistry(), manager), manager


def _trusted_facade(*, allow_start: bool = True):
    manifest = ExtensionManifest(
        ExtensionIdentity("installed", "sonder"), "1.0.0", "extension-v1",
        resources=ExtensionResources(128 * 1024 * 1024),
        argv=(sys.executable, "-c", SERVER),
    )
    digest = manifest.digest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry",
        sha256(b"artifact").hexdigest(), digest,
        SignatureRecord("release", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    registry = ExtensionRegistry(provenance=inventory, signature_verifier=accept_all_signatures_for_tests)
    registry.install(
        manifest, scope="global",
        artifact=ExtensionArtifactReceipt("C:/staging/installed.pkg", sha256(b"artifact").hexdigest(), 8),
    )
    facade, manager = _facade(allow_start=allow_start)
    facade._registry = registry
    return facade, manager


def test_facade_requires_explicit_typed_authority_for_every_operation():
    facade, manager = _facade()
    try:
        with pytest.raises(ExtensionAuthorityDenied):
            facade.registry_health(_authority("inspect"))
        with pytest.raises(ExtensionAuthorityDenied):
            facade.define("trial", (sys.executable, "-c", SERVER), authority=_authority("inspect"))
    finally:
        manager.close()


def test_facade_exposes_complete_ephemeral_lifecycle_without_promotion():
    facade, manager = _trusted_facade()
    authority = _authority("define", "inspect", "start", "stop", "delete")
    try:
        defined = facade.define(
            "trial", (sys.executable, "-c", SERVER),
            extension_id="sonder.installed", authority=authority,
        )
        assert facade.inspect("trial", authority).state == "defined"
        assert facade.start("trial", authority).state == "running"
        assert facade.stop("trial", authority).state == "stopped"
        assert facade.delete("trial", authority).state == "deleted"
        health = facade.registry_health(_authority("registry_health"))
        assert health.persistence == "in-memory-only"
        assert health.promotion == "not-supported"
        assert defined.experiment_id == "trial"
    finally:
        manager.close()


def test_facade_preserves_bootstrap_startup_fail_closed():
    facade, manager = _trusted_facade(allow_start=False)
    authority = _authority("define", "start", "inspect")
    try:
        facade.define(
            "denied", (sys.executable, "-c", SERVER),
            extension_id="sonder.installed", authority=authority,
        )
        with pytest.raises(ExperimentStartupDenied):
            facade.start("denied", authority)
        assert facade.inspect("denied", authority).state == "defined"
    finally:
        manager.close()


def test_preview_compatibility_reports_reasons_without_installing():
    facade, manager = _facade()
    manifest = ExtensionManifest(
        ExtensionIdentity("search", "sonder"), "1.0.0", "extension-v1",
        permissions=("network",),
    )
    try:
        denied = facade.preview_compatibility(
            manifest, protocol="extension-v1", authority=_authority("preview_compatibility"),
        )
        assert denied.compatible is False
        assert denied.reasons == ("permission-denied:network",)

        allowed = facade.preview_compatibility(
            manifest, protocol="extension-v1", granted_permissions=("network",),
            authority=_authority("preview_compatibility"),
        )
        assert allowed.compatible is True
        assert allowed.reasons == ()
        assert allowed.extension_id == manifest.extension_id

        # Never mutated the registry -- this is a preflight, not an install.
        assert facade.registry_health(_authority("registry_health")).snapshot.records == ()
    finally:
        manager.close()


def test_preview_compatibility_requires_its_own_authority():
    facade, manager = _facade()
    manifest = ExtensionManifest(ExtensionIdentity("search", "sonder"), "1.0.0", "extension-v1")
    try:
        with pytest.raises(ExtensionAuthorityDenied):
            facade.preview_compatibility(manifest, authority=_authority("registry_health"))
    finally:
        manager.close()


def test_registry_health_exposes_quarantine_and_repair_diagnostics():
    facade, manager = _facade()
    manifest = ExtensionManifest(
        ExtensionIdentity("search", "sonder"), "1.0.0", "extension-v1",
        health=ExtensionHealth(crash_limit=1),
    )
    # The registry remains the bounded in-memory authority; this simulates
    # lifecycle crash reports arriving from the host boundary.
    facade._registry.install(manifest, scope="global")
    facade._registry.record_crash(manifest.extension_id, scope="global")
    try:
        health = facade.registry_health(_authority("registry_health"))
        record = health.snapshot.records[0]
        assert record.quarantine is not None
        assert record.health_state.value == "quarantined"
        assert health.diagnostics[0].recommended_action == "inspect-quarantine"
    finally:
        manager.close()


def test_http_facade_dispatches_health_and_lifecycle():
    facade, manager = _trusted_facade()
    authority = _authority("registry_health", "define", "inspect", "delete")
    try:
        health = dispatch_extension_route(facade, "GET", "/v1/extensions", None, authority)
        assert health is not None and health.status_code == 200
        assert health.body["persistence"] == "in-memory-only"
        defined = dispatch_extension_route(
            facade, "POST", "/v1/extensions/experiments/define",
            {
                "experiment_id": "http-trial",
                "extension_id": "sonder.installed",
                "argv": [sys.executable, "-c", SERVER],
            }, authority,
        )
        assert defined is not None and defined.status_code == 201
        inspected = dispatch_extension_route(
            facade, "GET", "/v1/extensions/experiments/http-trial/inspect", None, authority,
        )
        assert inspected is not None and inspected.body["experiment"]["state"] == "defined"
        assert dispatch_extension_route(facade, "GET", "/v1/not-extensions", None, authority) is None
    finally:
        manager.close()


def test_define_installed_requires_healthy_persisted_record_and_reuses_budget():
    facade, manager = _trusted_facade()
    authority = _authority("define_installed", "inspect")
    try:
        defined = facade.define_installed(
            "installed-run", "sonder.installed", [sys.executable, "-c", SERVER],
            scope="global", project_id=None, authority=authority,
        )
        assert defined.state == "defined"
        facade._registry.disable("sonder.installed", scope="global")
        with pytest.raises(ValueError, match="not runnable"):
            facade.define_installed(
                "blocked", "sonder.installed", [sys.executable, "-c", SERVER],
                scope="global", project_id=None, authority=authority,
            )
    finally:
        manager.close()


def test_http_registry_update_preserves_declared_resource_budget():
    facade, manager = _facade()
    authority = _authority("update", "registry_health")
    # Update replaces an existing slot; it never creates one.
    facade._registry.install(
        ExtensionManifest(ExtensionIdentity("limited", "sonder"), "1.0.0", "extension-v1"), scope="global",
    )
    try:
        updated = dispatch_extension_route(
            facade, "POST", "/v1/extensions/registry/update",
            {"manifest": {
                "extension_id": "sonder.limited",
                "version": "1.0.0",
                "protocol": "extension-v1",
                "memory_limit_bytes": 256 * 1024 * 1024,
            }}, authority,
        )
        assert updated is not None and updated.status_code == 200
        assert updated.body["extension"]["resources"]["memory_limit_bytes"] == 256 * 1024 * 1024
    finally:
        manager.close()


def test_http_define_installed_uses_persisted_registry_record():
    facade, manager = _trusted_facade()
    authority = _authority("define_installed")
    try:
        result = dispatch_extension_route(
            facade, "POST", "/v1/extensions/experiments/define-installed",
            {"experiment_id": "installed-http", "extension_id": "sonder.installed",
             "argv": [sys.executable, "-c", SERVER]}, authority,
        )
        assert result is not None and result.status_code == 201
        assert result.body["experiment"]["state"] == "defined"
    finally:
        manager.close()


def test_cli_facade_emits_machine_readable_health_and_requires_injected_authority():
    facade, manager = _facade()
    try:
        out = StringIO()
        status = ExtensionCommand(facade).run(
            ["health"], authority=_authority("registry_health"), out=out,
        )
        assert status == 0
        body = json.loads(out.getvalue())
        assert body["object"] == "extension_registry_health"
        assert body["persistence"] == "in-memory-only"

        denied = StringIO()
        status = ExtensionCommand(facade).run(
            ["health"], authority=_authority("inspect"), out=denied,
        )
        assert status == 1
        assert json.loads(denied.getvalue())["type"] == "ExtensionAuthorityDenied"
    finally:
        manager.close()


def test_facade_install_verified_does_not_assert_signature_verification():
    manifest = ExtensionManifest(ExtensionIdentity("installed", "sonder"), "1.0.0", "extension-v1")
    digest = manifest.digest()
    artifact_digest = sha256(b"artifact").hexdigest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry", artifact_digest, digest,
        SignatureRecord("release", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    facade, manager = _facade()
    facade._registry = ExtensionRegistry(provenance=inventory)
    try:
        record = facade.install_verified(
            manifest, {"ok": True, "path": "C:/staging/installed.pkg", "sha256": artifact_digest, "bytes": 8},
            scope="global", project_id=None, authority=_authority("install"),
        )
        assert record.health_state.value == "unverified"
        assert record.health_reasons == ("provenance-unverified",)
        assert record.enabled is False
    finally:
        manager.close()


def test_http_registry_update_cannot_create_an_installation():
    facade, manager = _facade()
    try:
        result = dispatch_extension_route(
            facade, "POST", "/v1/extensions/registry/update",
            {"manifest": {"extension_id": "sonder.absent", "version": "1.0.0", "protocol": "extension-v1"}},
            _authority("update"),
        )
        assert result is not None and result.status_code == 400
        assert facade.registry_health(_authority("registry_health")).snapshot.records == ()
    finally:
        manager.close()
