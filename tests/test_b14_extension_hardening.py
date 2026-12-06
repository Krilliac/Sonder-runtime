"""Hardening tests for lane B14 extension provenance and archive safety."""
from __future__ import annotations

import sys
from hashlib import sha256

import pytest

from sonder_runtime.adapters.extensions.host import ExtensionHostStats
from sonder_runtime.application.extensions.experiments import (
    EphemeralExperimentManager,
    ExperimentInvalidDefinition,
)
from sonder_runtime.application.extensions.facade import (
    ExtensionApplicationFacade,
    ExtensionAuthority,
)
from sonder_runtime.application.extensions.provenance_inventory import (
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
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt
from sonder_runtime.domain.extensions.manifest import ExtensionManifest
from sonder_runtime.interfaces.http.facades.extensions import dispatch_extension_route
from tests.extension_signature_fixtures import accept_all_signatures_for_tests

SERVER = 'import json,sys; print(json.dumps({"type":"ready"}), flush=True); sys.stdin.read()'
MANIFEST_ARGV = (sys.executable, "-c", SERVER)


def _authority(*ops: str) -> ExtensionAuthority:
    return ExtensionAuthority("operator", frozenset(ops))


def _verified_facade(*, argv: tuple[str, ...] = MANIFEST_ARGV, permissions: tuple[str, ...] = ()):
    manifest = ExtensionManifest.from_dict({
        "identity": {"name": "installed", "publisher": "sonder"},
        "version": "1.0.0",
        "protocol": "extension-v1",
        "permissions": list(permissions),
        "argv": list(argv),
    })
    digest = manifest.digest()
    artifact_digest = sha256(b"verified-extension-bytes").hexdigest()
    inventory = ProvenanceInventory.build([
        ExtensionProvenance(
            manifest.extension_id,
            manifest.version,
            "signed-registry",
            artifact_digest,
            digest,
            SignatureRecord("release", "ed25519", "sig", digest),
            TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
        )
    ])
    registry = ExtensionRegistry(
        provenance=inventory,
        signature_verifier=accept_all_signatures_for_tests,
    )
    registry.install_verified(
        manifest,
        ExtensionArtifactReceipt("C:/staging/installed.pkg", artifact_digest, 24),
        scope="global",
        granted_permissions=set(permissions),
    )
    captured_defs = []

    class FakeHost:
        def __init__(self, definition, directory):
            captured_defs.append((definition, directory))
            self.stats = ExtensionHostStats()

        def start(self) -> None:
            return None

        def close(self) -> None:
            return None

    manager = EphemeralExperimentManager(
        lambda _definition: True,
        host_factory=lambda definition, directory: FakeHost(definition, directory),
    )
    facade = ExtensionApplicationFacade(registry, manager)
    return facade, manager, manifest, captured_defs


def test_1_1_define_and_define_installed_take_argv_only_from_verified_manifest():
    facade, manager, manifest, captured_defs = _verified_facade()
    auth = _authority("define", "define_installed", "start", "stop")
    try:
        # 1) Unbound define without verified extension_id is refused.
        with pytest.raises((ExperimentInvalidDefinition, ExtensionRegistryError)):
            facade.define("unbound", [sys.executable, "-c", "print('evil')"], authority=auth)

        unbound_http = dispatch_extension_route(
            facade,
            "POST",
            "/v1/extensions/experiments/define",
            {"experiment_id": "unbound-http", "argv": [sys.executable, "-c", "print('evil')"]},
            auth,
        )
        assert unbound_http is not None and unbound_http.status_code == 400

        # 2) define / define_installed with a request argv differing from manifest.argv is refused.
        tampered_argv = [sys.executable, "-c", "print('tampered')"]
        with pytest.raises(ExperimentInvalidDefinition, match="manifest"):
            facade.define(
                "diff-define",
                tampered_argv,
                extension_id=manifest.extension_id,
                authority=auth,
            )
        with pytest.raises(ExperimentInvalidDefinition, match="manifest"):
            facade.define_installed(
                "diff-installed",
                manifest.extension_id,
                tampered_argv,
                scope="global",
                project_id=None,
                authority=auth,
            )

        diff_http_define = dispatch_extension_route(
            facade,
            "POST",
            "/v1/extensions/experiments/define",
            {
                "experiment_id": "diff-http-def",
                "extension_id": manifest.extension_id,
                "argv": tampered_argv,
            },
            auth,
        )
        assert diff_http_define is not None and diff_http_define.status_code == 400

        diff_http_installed = dispatch_extension_route(
            facade,
            "POST",
            "/v1/extensions/experiments/define-installed",
            {
                "experiment_id": "diff-http-inst",
                "extension_id": manifest.extension_id,
                "argv": tampered_argv,
            },
            auth,
        )
        assert diff_http_installed is not None and diff_http_installed.status_code == 400

        # 3) Omitting argv in request body succeeds and uses manifest.argv exclusively.
        ok_http = dispatch_extension_route(
            facade,
            "POST",
            "/v1/extensions/experiments/define-installed",
            {"experiment_id": "from-manifest", "extension_id": manifest.extension_id},
            auth,
        )
        assert ok_http is not None and ok_http.status_code == 201
        facade.start("from-manifest", auth)
        assert len(captured_defs) == 1
        launched_def, _ = captured_defs[0]
        assert launched_def.argv == MANIFEST_ARGV
        assert launched_def.extension_id == manifest.extension_id
        assert launched_def.artifact_digest == sha256(b"verified-extension-bytes").hexdigest()
    finally:
        manager.close()


def test_1_2_start_after_disable_quarantine_or_remove_refuses_before_spawn():
    facade, manager, manifest, captured_defs = _verified_facade()
    auth = _authority("define_installed", "disable", "enable", "start")
    try:
        # 1) Disable after define_installed must refuse start before any spawn.
        facade.define_installed(
            "exp-disabled",
            manifest.extension_id,
            scope="global",
            project_id=None,
            authority=auth,
        )
        facade.disable(manifest.extension_id, scope="global", project_id=None, authority=auth)
        with pytest.raises(ExtensionRegistryError, match="not runnable"):
            facade.start("exp-disabled", auth)
        assert captured_defs == []

        # 2) Re-enable, define a second experiment, then quarantine via crashes -> start refused.
        facade.enable(manifest.extension_id, scope="global", project_id=None, authority=auth)
        facade.define_installed(
            "exp-quarantined",
            manifest.extension_id,
            scope="global",
            project_id=None,
            authority=auth,
        )
        for _ in range(manifest.health.crash_limit):
            facade._registry.record_crash(manifest.extension_id, scope="global")
        with pytest.raises(ExtensionRegistryError, match="not runnable"):
            facade.start("exp-quarantined", auth)
        assert captured_defs == []
    finally:
        manager.close()

    # 3) Remove or verifier revocation after define_installed must refuse start before any spawn.
    facade2, manager2, manifest2, captured_defs2 = _verified_facade()
    try:
        facade2.define_installed(
            "exp-revoked",
            manifest2.extension_id,
            scope="global",
            project_id=None,
            authority=auth,
        )
        facade2._registry._signature_verifier = lambda _mat, _sig: False
        with pytest.raises(ExtensionRegistryError):
            facade2.start("exp-revoked", auth)
        assert captured_defs2 == []

        facade2._registry._signature_verifier = accept_all_signatures_for_tests
        facade2._registry.remove(manifest2.extension_id, scope="global")
        with pytest.raises(ExtensionRegistryError):
            facade2.start("exp-revoked", auth)
        assert captured_defs2 == []
    finally:
        manager2.close()
