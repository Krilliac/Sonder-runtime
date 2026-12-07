"""Production composition tests for bounded extension services."""
from __future__ import annotations

import sys
import inspect
from io import StringIO
import json
from hashlib import sha256

import pytest

from sonder_runtime.application.extensions.experiments import (
    ExperimentLimits,
    ExperimentStartupDenied,
    ExperimentState,
)
from sonder_runtime.application.extensions.registry import ExtensionRegistry
from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionProvenance, ProvenanceInventory, SignatureRecord, TrustLevel, TrustRecord,
)
from sonder_runtime.application.extensions.facade import ExtensionApplicationFacade
from sonder_runtime.domain.extensions.manifest import ExtensionIdentity, ExtensionManifest, ExtensionResources
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.application.extensions.facade import ExtensionAuthority
from sonder_runtime.interfaces.cli.extensions import ExtensionCommand
from sonder_runtime.interfaces.http.facades.extensions import dispatch_extension_route
from tests.extension_signature_fixtures import accept_all_signatures_for_tests


pytestmark = pytest.mark.integration


@pytest.fixture()
def application():
    bootstrap_app.reset_for_tests()
    try:
        yield bootstrap_app.build_application()
    finally:
        bootstrap_app.reset_for_tests()


def _server():
    return [
        sys.executable,
        "-c",
        'import json,sys; print(json.dumps({"type":"ready"}), flush=True); '
        'sys.stdin.read()',
    ]


def test_extension_services_are_lazy_singletons_and_do_not_change_legacy_shape(application):
    assert application.extension_registry is not None
    assert application.experiment_manager is not None
    assert application.extension_registry() is application.extension_registry()
    assert application.experiment_manager() is application.experiment_manager()
    assert isinstance(application.extension_registry(), ExtensionRegistry)
    assert application.extension_facade() is application.extension_facade()
    assert isinstance(application.extension_facade(), ExtensionApplicationFacade)


def test_experiment_manager_denies_startup_without_explicit_authority(application):
    manager = application.experiment_manager()
    try:
        manager.define("default-deny", _server())
        with pytest.raises(ExperimentStartupDenied):
            manager.start("default-deny")
        assert manager.inspect("default-deny").state == ExperimentState.DEFINED
    finally:
        manager.close()


def test_explicit_startup_authority_reaches_injected_host_boundary():
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_startup_authority=lambda definition: definition.experiment_id == "allowed",
    )
    manager = application.experiment_manager()
    try:
        manager.define("allowed", _server())
        assert manager.start("allowed").state == ExperimentState.RUNNING
        assert manager.stop("allowed").state == ExperimentState.STOPPED
    finally:
        manager.close()
        bootstrap_app.reset_for_tests()


def test_application_extension_services_do_not_import_adapters():
    from sonder_runtime.application.extensions import experiments, registry

    assert "sonder_runtime.adapters" not in inspect.getsource(experiments)
    assert "sonder_runtime.adapters" not in inspect.getsource(registry)
    assert "..adapters" not in inspect.getsource(experiments)
    assert "..adapters" not in inspect.getsource(registry)


def test_live_application_extension_registry_persists_and_rehydrates_manifest(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    bootstrap_app.reset_for_tests()
    manifest = ExtensionManifest(
        ExtensionIdentity("persisted", "sonder"), "1.0.0", "extension-v1",
        resources=ExtensionResources(256 * 1024 * 1024),
    )
    try:
        first = bootstrap_app.build_application()
        installed = first.extension_registry().install(
            manifest, scope="global", protocol="extension-v1",
        )
        assert first.extension_registry().durable is True
        assert installed.manifest_digest == manifest.digest()
        first_digest = first.extension_registry().snapshot().digest
    finally:
        bootstrap_app.reset_for_tests()


    try:
        second = bootstrap_app.build_application()
        restored = second.extension_registry().get("sonder.persisted", scope="global")
        assert restored.manifest_digest == manifest.digest()
        assert restored.manifest.resources.memory_limit_bytes == 256 * 1024 * 1024
        assert second.extension_registry().snapshot().digest == first_digest
        # Missing provenance remains explicit; persistence must not turn an
        # unverified installation into an executable healthy extension.
        assert restored.enabled is False
    finally:
        bootstrap_app.reset_for_tests()


def test_production_experiment_limit_reaches_native_host_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    manifest = ExtensionManifest(
        ExtensionIdentity("limited", "sonder"), "1.0.0", "extension-v1",
        argv=tuple(_server()),
    )
    digest = manifest.digest()
    artifact_digest = sha256(b"artifact").hexdigest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry",
        artifact_digest, digest,
        SignatureRecord("release", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_provenance=inventory,
        extension_signature_verifier=accept_all_signatures_for_tests,
        extension_startup_authority=lambda _definition: True,
    )
    authority = ExtensionAuthority("operator", frozenset({"define", "start", "stop"}))
    try:
        application.extension_registry().install(
            manifest, scope="global",
            artifact=ExtensionArtifactReceipt("C:/staging/limited.pkg", artifact_digest, 8),
        )
        defined = application.extension_facade().define(
            "limited", _server(), extension_id="sonder.limited", authority=authority,
            limits=ExperimentLimits(256 * 1024 * 1024),
        )
        assert defined.state == ExperimentState.DEFINED
        assert application.extension_facade().start("limited", authority).state == ExperimentState.RUNNING
        assert application.extension_facade().stop("limited", authority).state == ExperimentState.STOPPED
    finally:
        application.experiment_manager().close()
        bootstrap_app.reset_for_tests()


def test_live_bootstrap_host_factory_preserves_memory_limit(monkeypatch):
    from sonder_runtime.adapters.extensions.host import ExtensionHostStats

    captured = []

    class FakeHost:
        def __init__(self, argv, *, limits, cwd, env):
            captured.append((tuple(argv), limits, cwd, dict(env)))
            self.stats = ExtensionHostStats()

        def start(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(bootstrap_app, "ExtensionHost", FakeHost)
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_startup_authority=lambda _definition: True,
    )
    manager = application.experiment_manager()
    try:
        manager.define(
            "factory-limit", _server(),
            environment={"EXTENSION_MODE": "test"},
            limits=ExperimentLimits(192 * 1024 * 1024),
        )
        assert manager.start("factory-limit").state == ExperimentState.RUNNING
        assert len(captured) == 1
        argv, limits, _cwd, environment = captured[0]
        assert argv[0] == sys.executable
        assert limits.memory_limit_bytes == 192 * 1024 * 1024
        assert environment == {"EXTENSION_MODE": "test"}
    finally:
        manager.close()
        bootstrap_app.reset_for_tests()


def test_persisted_healthy_installation_reaches_native_experiment_host(tmp_path, monkeypatch):
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    manifest = ExtensionManifest(
        ExtensionIdentity("installed", "sonder"), "1.0.0", "extension-v1",
        resources=ExtensionResources(256 * 1024 * 1024),
        argv=tuple(_server()),
    )
    digest = manifest.digest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry",
        sha256(b"artifact").hexdigest(), digest,
        SignatureRecord("release", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_provenance=inventory,
        extension_signature_verifier=accept_all_signatures_for_tests,
        extension_startup_authority=lambda _definition: True,
    )
    authority = ExtensionAuthority(
        "operator", frozenset({"define_installed", "start", "stop"})
    )
    try:
        application.extension_registry().install(
            manifest, scope="global",
            artifact=ExtensionArtifactReceipt("C:/staging/installed.pkg", sha256(b"artifact").hexdigest(), 8),
        )
        defined = application.extension_facade().define_installed(
            "persisted-run", "sonder.installed", _server(),
            scope="global", project_id=None, authority=authority,
        )
        assert defined.state == ExperimentState.DEFINED
        assert application.extension_facade().start("persisted-run", authority).state == ExperimentState.RUNNING
        assert application.extension_facade().stop("persisted-run", authority).state == ExperimentState.STOPPED
    finally:
        application.experiment_manager().close()
        bootstrap_app.reset_for_tests()


def test_production_registry_without_a_verifier_never_admits_healthy(tmp_path, monkeypatch):
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    manifest = ExtensionManifest(ExtensionIdentity("installed", "sonder"), "1.0.0", "extension-v1")
    digest = manifest.digest()
    inventory = ProvenanceInventory.build([ExtensionProvenance(
        manifest.extension_id, manifest.version, "signed-registry",
        sha256(b"artifact").hexdigest(), digest,
        SignatureRecord("release", "ed25519", "signature", digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )])
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_provenance=inventory,
        extension_startup_authority=lambda _definition: True,
    )
    try:
        record = application.extension_registry().install(manifest, scope="global")
        assert record.health_state.value == "unverified"
        assert record.enabled is False
        with pytest.raises(ValueError, match="not runnable"):
            application.extension_facade().define_installed(
                "unverified-run", "sonder.installed", _server(), scope="global", project_id=None,
                authority=ExtensionAuthority("operator", frozenset({"define_installed"})),
            )
    finally:
        application.experiment_manager().close()
        bootstrap_app.reset_for_tests()


def test_live_durable_registry_is_reachable_through_http_and_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    bootstrap_app.reset_for_tests()
    manifest = ExtensionManifest(
        ExtensionIdentity("operator", "sonder"), "1.0.0", "extension-v1"
    )
    authority = ExtensionAuthority(
        "operator", frozenset({"registry_health", "disable"})
    )
    try:
        application = bootstrap_app.build_application()
        application.extension_registry().install(manifest, scope="global")
        health = dispatch_extension_route(
            application.extension_facade(), "GET", "/v1/extensions", None, authority
        )
        assert health is not None and health.status_code == 200
        assert health.body["persistence"] == "durable"
        disabled = dispatch_extension_route(
            application.extension_facade(), "POST",
            "/v1/extensions/registry/sonder.operator/disable",
            {"scope": "global"}, authority,
        )
        assert disabled is not None and disabled.status_code == 200
        assert disabled.body["extension"]["enabled"] is False

        out = StringIO()
        assert ExtensionCommand(application.extension_facade()).run(
            ["health"], authority=authority, out=out
        ) == 0
        cli_health = json.loads(out.getvalue())
        assert cli_health["persistence"] == "durable"
        assert cli_health["records"][0]["enabled"] is False
    finally:
        bootstrap_app.reset_for_tests()

    try:
        restored = bootstrap_app.build_application().extension_registry().get(
            "sonder.operator", scope="global"
        )
        assert restored.enabled is False
    finally:
        bootstrap_app.reset_for_tests()
