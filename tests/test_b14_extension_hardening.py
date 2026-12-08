"""Hardening tests for lane B14 extension provenance and archive safety."""
from __future__ import annotations

import os
import sys
from hashlib import sha256

import pytest

from sonder_runtime.adapters.extensions.host import ExtensionHostLimits, ExtensionHostStats
from sonder_runtime.adapters.extensions.memory_limits import NativeExtensionMemoryLimiter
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
    ExtensionProvenanceAdmission,
    ProvenanceInventory,
    SignatureRecord,
    TrustLevel,
    TrustRecord,
)
from sonder_runtime.application.extensions.registry import (
    ExtensionNotFoundError,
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


_ARTIFACT_V1 = sha256(b"verified-extension-bytes").hexdigest()


def _manifest(
    *,
    version: str = "1.0.0",
    argv: tuple[str, ...] = MANIFEST_ARGV,
    permissions: tuple[str, ...] = (),
) -> ExtensionManifest:
    return ExtensionManifest.from_dict({
        "identity": {"name": "installed", "publisher": "sonder"},
        "version": version,
        "protocol": "extension-v1",
        "permissions": list(permissions),
        "argv": list(argv),
    })


def _provenance(
    manifest: ExtensionManifest,
    artifact_digest: str,
    *,
    trust: TrustLevel = TrustLevel.TRUSTED,
    manifest_digest: str | None = None,
) -> ExtensionProvenance:
    digest = manifest_digest or manifest.digest()
    return ExtensionProvenance(
        manifest.extension_id,
        manifest.version,
        "signed-registry",
        artifact_digest,
        digest,
        SignatureRecord("release", "ed25519", "sig", digest),
        TrustRecord("signed-registry", trust, "operator-approved"),
    )


def _verified_facade(
    *,
    argv: tuple[str, ...] = MANIFEST_ARGV,
    permissions: tuple[str, ...] = (),
    extra_provenance: tuple[ExtensionProvenance, ...] = (),
):
    manifest = _manifest(argv=argv, permissions=permissions)
    artifact_digest = _ARTIFACT_V1
    inventory = ProvenanceInventory.build([_provenance(manifest, artifact_digest), *extra_provenance])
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
        with pytest.raises(ExtensionRegistryError, match="not runnable: provenance-unverified"):
            facade2.start("exp-revoked", auth)
        assert captured_defs2 == []

        facade2._registry._signature_verifier = accept_all_signatures_for_tests
        facade2._registry.remove(manifest2.extension_id, scope="global")
        with pytest.raises(ExtensionNotFoundError, match="extension is not installed"):
            facade2.start("exp-revoked", auth)
        assert captured_defs2 == []
    finally:
        manager2.close()


def _define_bound_experiment(facade, manifest, auth, experiment_id: str = "exp-bound") -> None:
    facade.define_installed(
        experiment_id, manifest.extension_id, scope="global", project_id=None, authority=auth,
    )


def _swap_provenance_inventory(facade, *records: ExtensionProvenance) -> None:
    """Replace the registry's trust inventory after define, as a revoked or rotated one would."""
    registry = facade._registry
    registry._admission = ExtensionProvenanceAdmission(
        ProvenanceInventory.build(records), registry._quarantine,
    )


def test_1_2_start_refuses_when_provenance_record_is_gone_since_definition():
    facade, manager, manifest, captured_defs = _verified_facade()
    auth = _authority("define_installed", "start")
    try:
        _define_bound_experiment(facade, manifest, auth)
        _swap_provenance_inventory(facade)
        with pytest.raises(ExtensionRegistryError, match="not runnable: provenance-missing"):
            facade.start("exp-bound", auth)
        assert captured_defs == []
    finally:
        manager.close()


@pytest.mark.parametrize(
    "mutation",
    ["manifest-digest", "untrusted", "artifact-digest"],
)
def test_1_2_start_refuses_when_provenance_no_longer_matches_the_installation(mutation):
    facade, manager, manifest, captured_defs = _verified_facade()
    auth = _authority("define_installed", "start")
    replacement = {
        "manifest-digest": lambda: _provenance(
            manifest, _ARTIFACT_V1, manifest_digest=sha256(b"another-manifest").hexdigest(),
        ),
        "untrusted": lambda: _provenance(manifest, _ARTIFACT_V1, trust=TrustLevel.UNTRUSTED),
        "artifact-digest": lambda: _provenance(manifest, sha256(b"another-artifact").hexdigest()),
    }[mutation]()
    try:
        _define_bound_experiment(facade, manifest, auth)
        _swap_provenance_inventory(facade, replacement)
        with pytest.raises(ExtensionRegistryError, match="not runnable: provenance-mismatch"):
            facade.start("exp-bound", auth)
        assert captured_defs == []
    finally:
        manager.close()


def test_1_2_start_refuses_when_verified_artifact_was_replaced_after_definition():
    swapped = _manifest(version="2.0.0")
    swapped_digest = sha256(b"swapped-extension-bytes").hexdigest()
    facade, manager, manifest, captured_defs = _verified_facade(
        extra_provenance=(_provenance(swapped, swapped_digest),),
    )
    auth = _authority("define_installed", "start")
    try:
        _define_bound_experiment(facade, manifest, auth)
        replaced = facade._registry.install_verified(
            swapped,
            ExtensionArtifactReceipt("C:/staging/swapped.pkg", swapped_digest, 24),
            scope="global",
            replace=True,
        )
        # The replacement is itself verified and runnable; only the
        # definition binding can stop the earlier experiment launching it.
        assert replaced.enabled and replaced.healthy
        with pytest.raises(ExtensionRegistryError, match="verified artifact changed since definition"):
            facade.start("exp-bound", auth)
        assert captured_defs == []
    finally:
        manager.close()


def test_1_2_start_refuses_when_manifest_argv_was_replaced_after_definition():
    swapped = _manifest(version="2.0.0", argv=(sys.executable, "-c", SERVER + "  # replaced"))
    facade, manager, manifest, captured_defs = _verified_facade(
        extra_provenance=(_provenance(swapped, _ARTIFACT_V1),),
    )
    auth = _authority("define_installed", "start")
    try:
        _define_bound_experiment(facade, manifest, auth)
        replaced = facade._registry.install_verified(
            swapped,
            ExtensionArtifactReceipt("C:/staging/installed.pkg", _ARTIFACT_V1, 24),
            scope="global",
            replace=True,
        )
        assert replaced.enabled and replaced.healthy
        with pytest.raises(ExtensionRegistryError, match="manifest argv changed since definition"):
            facade.start("exp-bound", auth)
        assert captured_defs == []
    finally:
        manager.close()


PROBE_SERVER = """import json, subprocess, sys
print(json.dumps({"type": "ready"}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    try:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        out = {"spawn": "allowed", "rc": proc.wait(timeout=10)}
    except OSError as exc:
        out = {"spawn": "denied", "error": type(exc).__name__}
    out.update(id=req["id"], isolated=sys.flags.isolated, path0=sys.path[0])
    print(json.dumps(out), flush=True)
"""


_SLOW = ExtensionHostLimits(startup_timeout_seconds=60.0, call_timeout_seconds=60.0)


@pytest.mark.skipif(os.name != "nt", reason="job-object process containment is Windows-only")
def test_2_1_host_denies_subprocess_spawn_unless_declared_with_venv_interpreter():
    from sonder_runtime.adapters.extensions.host import ExtensionHost

    denied = ExtensionHost([sys.executable, "-c", PROBE_SERVER], limits=_SLOW)
    try:
        assert denied.process_containment_enforced is True
        assert denied.call("probe")["spawn"] == "denied"
    finally:
        denied.close()
    allowed = ExtensionHost([sys.executable, "-c", PROBE_SERVER], limits=_SLOW, permissions=("subprocess",))
    try:
        result = allowed.call("probe")
        assert result["spawn"] == "allowed" and result["rc"] == 0
    finally:
        allowed.close()


class _RecordingContainmentLimiter(NativeExtensionMemoryLimiter):
    """Native limiter double: records the containment the host asks for, applies none."""

    def __init__(self) -> None:
        super().__init__()
        self.launch_calls: list[tuple[int | None, int]] = []
        self.apply_calls: list[tuple[int | None, int]] = []
        self.resumed = 0

    def launch_options(self, memory_limit_bytes, process_limit):
        self.launch_calls.append((memory_limit_bytes, process_limit))
        return {}

    def apply_process_limits(self, process, memory_limit_bytes, process_limit):
        self.apply_calls.append((memory_limit_bytes, process_limit))

        class _Token:
            def close(self) -> None:
                return None

        return _Token()

    def resume(self, process) -> None:
        self.resumed += 1


@pytest.mark.parametrize(
    ("permissions", "launcher_extra", "expected_limit"),
    [((), 0, 1), ((), 1, 2), (("subprocess",), 0, 16), (("subprocess",), 1, 16)],
)
def test_2_1_host_passes_declared_process_limit_to_native_containment_on_every_platform(
    monkeypatch, permissions, launcher_extra, expected_limit,
):
    import sonder_runtime.adapters.extensions.host as host_module

    monkeypatch.setattr(host_module, "_platform_supports_job_containment", lambda: True)
    monkeypatch.setattr(host_module, "_venv_launcher_extra_processes", lambda _exe: launcher_extra)
    limiter = _RecordingContainmentLimiter()
    host = host_module.ExtensionHost(
        [sys.executable, "-c", SERVER], limits=_SLOW, permissions=permissions, memory_limiter=limiter,
    )
    try:
        host.start()
        assert host.process_containment_enforced is True
        assert limiter.launch_calls == [(None, expected_limit)]
        assert limiter.apply_calls == [(None, expected_limit)]
        assert limiter.resumed == 1
    finally:
        host.close()


def test_2_1_host_warns_once_when_process_containment_is_not_enforced(monkeypatch, caplog):
    import logging

    import sonder_runtime.adapters.extensions.host as host_module

    monkeypatch.setattr(host_module, "_platform_supports_job_containment", lambda: False)
    limiter = _RecordingContainmentLimiter()
    host = host_module.ExtensionHost([sys.executable, "-c", SERVER], limits=_SLOW, memory_limiter=limiter)
    caplog.set_level(logging.WARNING, logger=host_module.__name__)
    try:
        host.start()
        host.close()
        host.start()
        warnings = [
            record for record in caplog.records
            if record.name == host_module.__name__ and "containment not enforced" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert "subprocess" in warnings[0].getMessage()
        assert sys.executable not in warnings[0].getMessage()
        assert host.process_containment_enforced is False
        assert limiter.launch_calls == [] and limiter.apply_calls == []
    finally:
        host.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX hosts have no job-object containment")
def test_2_1_posix_host_reports_process_containment_as_not_enforced(caplog):
    import logging

    from sonder_runtime.adapters.extensions.host import ExtensionHost

    caplog.set_level(logging.WARNING, logger="sonder_runtime.adapters.extensions.host")
    host = ExtensionHost([sys.executable, "-c", SERVER], limits=_SLOW)
    try:
        host.start()
        assert host.process_containment_enforced is False
        assert any("containment not enforced" in record.getMessage() for record in caplog.records)
    finally:
        host.close()


def test_2_1_host_validates_declared_permissions_and_fails_closed_on_unknown():
    from sonder_runtime.adapters.extensions.host import ExtensionHost

    with pytest.raises(ValueError, match="unsupported extension permission"):
        ExtensionHostLimits(permissions=("undeclared.magic",))
    with pytest.raises(ValueError, match="unsupported extension permission"):
        ExtensionHost([sys.executable, "-c", "pass"], permissions=("undeclared.magic",))
    with pytest.raises(TypeError):
        ExtensionHost([sys.executable, "-c", "pass"], permissions="network")


@pytest.mark.skipif(os.name != "nt", reason="venv launcher accounting is Windows-only")
def test_2_1_venv_launcher_is_not_counted_against_the_process_limit(tmp_path):
    from sonder_runtime.adapters.extensions.host import _venv_launcher_extra_processes

    venv = tmp_path / "venv"
    (venv / "Scripts").mkdir(parents=True)
    launcher = venv / "Scripts" / "python.exe"
    launcher.write_bytes(b"")
    assert _venv_launcher_extra_processes(str(launcher)) == 0
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    assert _venv_launcher_extra_processes(str(launcher)) == 1


def test_2_1_host_passes_interpreter_flags_and_sys_path_through_untouched(tmp_path):
    from sonder_runtime.adapters.extensions.host import ExtensionHost

    host = ExtensionHost([sys.executable, "-I", "-c", PROBE_SERVER], cwd=tmp_path, limits=_SLOW, permissions=("subprocess",))
    try:
        assert host.call("probe")["isolated"] == 1
    finally:
        host.close()
    package = tmp_path / "extpkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(PROBE_SERVER, encoding="utf-8")
    module_host = ExtensionHost([sys.executable, "-m", "extpkg"], cwd=tmp_path, limits=_SLOW, permissions=("subprocess",))
    try:
        reply = module_host.call("probe")
        assert reply["spawn"] == "allowed"
        assert "adapters" not in os.path.normcase(reply["path0"])
    finally:
        module_host.close()


@pytest.mark.parametrize(
    "variable",
    [
        "PYTHONPATH", "pythonstartup", "PYTHONHOME", "VIRTUAL_ENV", "PATH", "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES", "APPDATA", "appdata", "HOME", "USERPROFILE", "userprofile",
        "__PYVENV_LAUNCHER__", "__pyvenv_launcher__", "NODE_PATH", "BASH_ENV", "PERL5LIB",
        "RUBYLIB", "XDG_DATA_HOME", "EXTENSION", "NOT_EXTENSION_X", "EXTENSION_BAD-NAME", "",
    ],
)
def test_1_1_interpreter_control_environment_is_refused_for_bound_experiments(variable):
    facade, manager, manifest, captured_defs = _verified_facade()
    auth = _authority("define", "define_installed", "start")
    try:
        with pytest.raises(ExperimentInvalidDefinition, match="interpreter-control"):
            facade.define_installed(
                "env-installed", manifest.extension_id, scope="global", project_id=None,
                environment={variable: "x"}, authority=auth,
            )
        with pytest.raises(ExperimentInvalidDefinition, match="interpreter-control"):
            facade.define(
                "env-define", extension_id=manifest.extension_id,
                environment={variable: "x"}, authority=auth,
            )
        response = dispatch_extension_route(
            facade, "POST", "/v1/extensions/experiments/define-installed",
            {"experiment_id": "env-http", "extension_id": manifest.extension_id,
             "environment": {variable: "x"}},
            auth,
        )
        assert response is not None and response.status_code == 400
        facade.define_installed(
            "env-ok", manifest.extension_id, scope="global", project_id=None,
            environment={"EXTENSION_MODE": "demo", "sonder_ext_flag": "1"}, authority=auth,
        )
        assert captured_defs == []
    finally:
        manager.close()


def test_2_1_composition_root_forwards_manifest_permissions_into_host_limits(tmp_path, monkeypatch):
    from sonder_runtime.bootstrap import app as bootstrap_app

    monkeypatch.setenv("SONDER_HOME", str(tmp_path / "home"))
    captured = []

    class FakeBootstrapHost:
        def __init__(self, argv, *, limits, cwd, env):
            captured.append((tuple(argv), limits, cwd, dict(env)))
            self.stats = ExtensionHostStats()

        def start(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(bootstrap_app, "ExtensionHost", FakeBootstrapHost)
    manifest = ExtensionManifest.from_dict({
        "identity": {"name": "reader", "publisher": "sonder"},
        "version": "1.0.0",
        "protocol": "extension-v1",
        "permissions": ["filesystem.read"],
        "argv": [sys.executable, "-c", SERVER],
    })
    digest = manifest.digest()
    art_digest = sha256(b"reader").hexdigest()
    inv = ProvenanceInventory.build([
        ExtensionProvenance(
            manifest.extension_id, "1.0.0", "signed-registry", art_digest, digest,
            SignatureRecord("release", "ed25519", "sig", digest),
            TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
        )
    ])
    bootstrap_app.reset_for_tests()
    application = bootstrap_app.build_application(
        extension_provenance=inv,
        extension_signature_verifier=accept_all_signatures_for_tests,
        extension_startup_authority=lambda _d: True,
    )
    try:
        application.extension_registry().install_verified(
            manifest,
            ExtensionArtifactReceipt("C:/staging/reader.pkg", art_digest, 6),
            scope="global",
            granted_permissions={"filesystem.read"},
        )
        auth = _authority("define_installed", "start", "stop")
        application.extension_facade().define_installed(
            "perm-run", manifest.extension_id, scope="global", project_id=None, authority=auth,
        )
        application.extension_facade().start("perm-run", auth)
        assert len(captured) == 1
        assert captured[0][1].permissions == ("filesystem.read",)
    finally:
        application.experiment_manager().close()
        bootstrap_app.reset_for_tests()


@pytest.mark.parametrize(
    "bad_member",
    [
        "./C:/x",
        ".\\C:\\x",
        "//server/share",
        "\\\\server\\share",
        ".//server/share",
        "C:x",
        "./C:x",
        "a/./C:/x",
        "a/b:ads",
        "a/\x00b",
        "a/trailing.",
        "a/trailing ",
        "a/CON.txt",
    ],
)
def test_3_1_path_archive_safety_rejects_drive_unc_ads_and_control_after_normalisation(
    bad_member: str,
):
    from sonder_runtime.application.security.path_archive_safety import (
        UnsafePathError,
        validate_archive_members,
    )

    with pytest.raises(UnsafePathError):
        validate_archive_members([(bad_member, 1, False)])


def test_3_1_authorized_path_rejects_junction_or_reparse_component(tmp_path, monkeypatch):
    import stat

    from sonder_runtime.application.security.path_archive_safety import (
        UnsafePathError,
        authorized_path,
    )

    root = tmp_path / "root"
    junction_dir = root / "reparse_dir"
    junction_dir.mkdir(parents=True)
    real_lstat = type(junction_dir).lstat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    class _FakeStat:
        def __init__(self, orig):
            self._orig = orig
            self.st_file_attributes = getattr(orig, "st_file_attributes", 0) | reparse_flag

        def __getattr__(self, name):
            return getattr(self._orig, name)

    def patched_lstat(self, *args, **kwargs):
        orig = real_lstat(self, *args, **kwargs)
        if self == junction_dir:
            return _FakeStat(orig)
        return orig

    monkeypatch.setattr(type(junction_dir), "lstat", patched_lstat)
    with pytest.raises(UnsafePathError, match="reparse|junction|symlink"):
        authorized_path(junction_dir / "child.txt", [root])


def test_1_3_signing_material_binds_trust_record_and_rejects_trust_swap():
    import hmac

    from sonder_runtime.application.extensions.provenance_inventory import (
        ExtensionHealthState,
    )
    from sonder_runtime.domain.extensions.manifest import ExtensionIdentity

    key = b"b14-test-hmac-signing-key"
    manifest = ExtensionManifest(ExtensionIdentity("signed", "sonder"), "1.0.0", "extension-v1")
    m_digest = manifest.digest()
    a_digest = sha256(b"pkg-bytes").hexdigest()
    untrusted_prov = ExtensionProvenance(
        manifest.extension_id,
        manifest.version,
        "community-feed",
        a_digest,
        m_digest,
        SignatureRecord("feed-signer", "hmac-sha256", "placeholder", m_digest),
        TrustRecord("community-feed", TrustLevel.UNTRUSTED, "unreviewed"),
    )
    valid_mac = hmac.new(key, untrusted_prov.signing_material(), sha256).hexdigest()
    forged_trusted = ExtensionProvenance(
        manifest.extension_id,
        manifest.version,
        "community-feed",
        a_digest,
        m_digest,
        SignatureRecord("feed-signer", "hmac-sha256", valid_mac, m_digest),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "forged-elevation", "forger"),
    )

    def hmac_verifier(material: bytes, sig: SignatureRecord) -> bool:
        expected = hmac.new(key, material, sha256).hexdigest()
        return hmac.compare_digest(expected, sig.signature)

    inventory = ProvenanceInventory.build([forged_trusted])
    registry = ExtensionRegistry(provenance=inventory, signature_verifier=hmac_verifier)
    record = registry.install_verified(
        manifest,
        ExtensionArtifactReceipt("C:/staging/signed.pkg", a_digest, 9),
        scope="global",
    )
    assert record.health_state is ExtensionHealthState.UNVERIFIED
    assert record.enabled is False


def test_1_4_multi_version_provenance_inventory_admits_v2_with_v2_signing_material():
    from sonder_runtime.domain.extensions.manifest import ExtensionIdentity

    m_v1 = ExtensionManifest(ExtensionIdentity("multi", "sonder"), "1.0.0", "extension-v1")
    m_v2 = ExtensionManifest(ExtensionIdentity("multi", "sonder"), "2.0.0", "extension-v1")
    art_v1 = sha256(b"v1-bytes").hexdigest()
    art_v2 = sha256(b"v2-bytes").hexdigest()
    p_v1 = ExtensionProvenance(
        m_v1.extension_id,
        "1.0.0",
        "signed-registry",
        art_v1,
        m_v1.digest(),
        SignatureRecord("release", "ed25519", "sig-v1", m_v1.digest()),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )
    p_v2 = ExtensionProvenance(
        m_v2.extension_id,
        "2.0.0",
        "signed-registry",
        art_v2,
        m_v2.digest(),
        SignatureRecord("release", "ed25519", "sig-v2", m_v2.digest()),
        TrustRecord("signed-registry", TrustLevel.TRUSTED, "operator-approved"),
    )
    seen_materials: list[bytes] = []

    def verifier(material: bytes, sig: SignatureRecord) -> bool:
        seen_materials.append(material)
        return sig.signature == "sig-v2" and material == p_v2.signing_material()

    inventory = ProvenanceInventory.build([p_v1, p_v2])
    registry = ExtensionRegistry(provenance=inventory, signature_verifier=verifier)
    record = registry.install_verified(
        m_v2,
        ExtensionArtifactReceipt("C:/staging/multi-2.pkg", art_v2, 8),
        scope="global",
    )
    assert record.healthy and record.enabled
    assert seen_materials == [p_v2.signing_material()]


@pytest.mark.parametrize(
    "bad_receipt_path",
    [
        "//server/share/ext.pkg",
        "\\\\server\\share\\ext.pkg",
        "relative/ext.pkg",
        "C:/staging/../evil.pkg",
        "C:/staging/ext.pkg:stream",
        "C:/staging/\x00ext.pkg",
    ],
)
def test_3_2_registry_install_rejects_unc_relative_traversal_and_ads_receipt_paths(
    bad_receipt_path: str,
):
    facade, manager, manifest, _captured = _verified_facade()
    manager.close()
    registry = facade._registry
    artifact_digest = sha256(b"verified-extension-bytes").hexdigest()
    with pytest.raises(ExtensionRegistryError, match="receipt path rejected"):
        registry.install_verified(
            manifest,
            ExtensionArtifactReceipt(bad_receipt_path, artifact_digest, 24),
            scope="project",
            project_id="p1",
        )


def test_3_2_persisted_legacy_receipt_path_still_decodes():
    # Rows written before install-time validation must keep loading.
    receipt = ExtensionArtifactReceipt("relative/legacy.pkg", "a" * 64, 12)
    assert receipt.path == "relative/legacy.pkg"


def test_manifest_digest_of_argv_less_manifest_is_unchanged_and_argv_is_bound_when_set():
    legacy = ExtensionManifest.from_dict({
        "identity": {"name": "legacy", "publisher": "sonder"},
        "version": "1.0.0",
        "protocol": "extension-v1",
        "permissions": ["filesystem.read"],
    })
    # Pinned from the manifest module on origin/main before the argv field existed.
    assert legacy.digest() == "679ba60fea353ec7cd91585a5c567d225d9149edec6128ed6be7ac0d2a1ce03b"
    with_argv = ExtensionManifest.from_dict({**legacy.to_dict(), "argv": ["python", "-c", "pass"]})
    other_argv = ExtensionManifest.from_dict({**legacy.to_dict(), "argv": ["python", "-c", "exit"]})
    assert len({legacy.digest(), with_argv.digest(), other_argv.digest()}) == 3
