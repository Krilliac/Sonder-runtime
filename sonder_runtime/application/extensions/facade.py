"""Application-facing extension operations.

This facade is the narrow boundary used by interfaces.  It deliberately does
not install artifacts, persist registry state, promote experiments, or infer
authority from a caller's presence.  Every operation receives an explicit,
typed authority grant.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from .experiments import (
    EphemeralExperimentManager,
    ExperimentInvalidDefinition,
    ExperimentLimits,
    ExperimentSnapshot,
)
from .registry import (
    ExtensionInstallRecord,
    ExtensionRegistry,
    ExtensionRegistryError,
    ExtensionRegistrySnapshot,
    ExtensionRepairDiagnostic,
)
from ...domain.extensions.manifest import ExtensionManifest, ExtensionResources
from ...domain.extensions.artifact import ExtensionArtifactReceipt
from ...domain.extensions.manifest import ExtensionDependency, ExtensionIdentity


_EXTENSION_ENV_PREFIXES = ("EXTENSION_", "SONDER_EXT_")
_EXTENSION_ENV_NAME_MAX = 128


def _reject_interpreter_control_environment(environment: Mapping[str, str] | None) -> None:
    """Allow only namespaced application variables in a request environment.

    A manifest-bound argv is useless if the caller can still steer the child
    interpreter: PYTHONPATH, APPDATA/HOME (user site ``.pth`` files),
    ``__PYVENV_LAUNCHER__``, NODE_PATH, BASH_ENV, PERL5LIB, LD_PRELOAD and
    many more run caller-chosen code before the extension's entry point.  A
    denylist cannot be complete, so this is an allowlist: a name must carry an
    ``EXTENSION_`` or ``SONDER_EXT_`` prefix (case-insensitive) and consist of
    letters, digits and underscores; everything else is refused by default.
    """
    for key in environment or ():
        text = key if isinstance(key, str) else ""
        upper = text.upper()
        if (
            not text
            or len(text) > _EXTENSION_ENV_NAME_MAX
            or not upper.startswith(_EXTENSION_ENV_PREFIXES)
            or not all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in text)
        ):
            raise ExperimentInvalidDefinition(
                f"environment variable {key!r} is interpreter-control or not in the "
                "EXTENSION_/SONDER_EXT_ namespace and is not allowed "
                "for a manifest-bound extension experiment"
            )


def build_extension_manifest(
    extension_id: str,
    version: str,
    protocol: str,
    *,
    dependencies: Sequence[object] = (),
    permissions: Sequence[str] = (),
    memory_limit_bytes: int | None = None,
    argv: Sequence[str] = (),
) -> ExtensionManifest:
    """Build a validated manifest for interface callers without domain imports."""
    if not all(isinstance(value, str) and value.strip() for value in (extension_id, version, protocol)):
        raise TypeError("extension identity, version, and protocol must be non-empty text")
    if extension_id.count(".") != 1:
        raise ValueError("extension identity must be publisher.name")
    publisher, name = extension_id.split(".")
    parsed_dependencies = []
    for item in dependencies:
        if isinstance(item, str):
            parsed_dependencies.append(ExtensionDependency(item, "*"))
        elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
            required = item.get("required", True)
            if not isinstance(required, bool):
                raise TypeError("extension dependency required must be boolean")
            parsed_dependencies.append(
                ExtensionDependency(
                    item["name"], str(item.get("version", "*")), required
                )
            )
        else:
            raise TypeError("extension dependencies must be names or objects")
    if any(not isinstance(item, str) or not item for item in permissions):
        raise TypeError("extension permissions must be non-empty text")
    if isinstance(argv, (str, bytes)) or any(not isinstance(item, str) or not item for item in argv):
        raise TypeError("extension argv must be non-empty text entries")
    return ExtensionManifest(
        ExtensionIdentity(name, publisher), version, protocol,
        tuple(parsed_dependencies), tuple(permissions),
        resources=ExtensionResources(memory_limit_bytes),
        argv=tuple(argv),
    )


class ExtensionFacadeError(RuntimeError):
    """Base error raised at the application-facing extension boundary."""


class ExtensionAuthorityDenied(ExtensionFacadeError, PermissionError):
    """The caller did not provide the explicit operation grant required."""


@dataclass(frozen=True, slots=True)
class ExtensionAuthority:
    """An explicit, narrow grant supplied by an authenticated interface."""

    actor: str
    operations: frozenset[str]

    def __post_init__(self) -> None:
        if not isinstance(self.actor, str) or not self.actor.strip():
            raise ValueError("authority actor must be non-empty")
        if not isinstance(self.operations, frozenset) or not self.operations:
            raise ValueError("authority must grant at least one operation")

    def require(self, operation: str) -> None:
        if operation not in self.operations:
            raise ExtensionAuthorityDenied(
                f"actor {self.actor!r} is not authorized for extension operation {operation!r}"
            )


@dataclass(frozen=True, slots=True)
class ExtensionCompatibilityPreview:
    """Read-only preflight verdict for a manifest that is not yet installed.

    Mirrors the same ``compatibility_reasons`` check ``ExtensionRegistry.install``
    runs internally, so a caller (an install wizard, an MCP capability-discovery
    tool) can ask "would this be admitted?" without granting install authority
    or mutating any state.
    """

    extension_id: str
    version: str
    protocol: str
    compatible: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExtensionRegistryHealth:
    """Read-only registry projection with its non-persistence boundary stated."""

    snapshot: ExtensionRegistrySnapshot
    diagnostics: tuple[ExtensionRepairDiagnostic, ...]
    persistence: str = "in-memory-only"
    promotion: str = "not-supported"
    provenance_digest: str = ""
    provenance_records: int = 0


class ExtensionApplicationFacade:
    """Typed inspect/experiment/registry boundary for production interfaces."""

    def __init__(
        self,
        registry: ExtensionRegistry,
        experiments: EphemeralExperimentManager,
    ) -> None:
        if not isinstance(registry, ExtensionRegistry):
            raise TypeError("registry must be an ExtensionRegistry")
        if not isinstance(experiments, EphemeralExperimentManager):
            raise TypeError("experiments must be an EphemeralExperimentManager")
        self._registry = registry
        self._experiments = experiments

    def preview_compatibility(
        self,
        manifest: ExtensionManifest,
        *,
        protocol: str | None = None,
        available_dependencies: Sequence[str] = (),
        granted_permissions: Sequence[str] = (),
        authority: ExtensionAuthority,
    ) -> ExtensionCompatibilityPreview:
        """Report whether ``manifest`` would be admitted, without installing it.

        Performs no artifact fetch, no persistence write, and grants nothing:
        it evaluates the same declarative rule ``ExtensionManifest`` already
        exposes via ``compatibility_reasons``, gated by its own narrow
        ``preview_compatibility`` authority.
        """
        authority.require("preview_compatibility")
        reasons = manifest.compatibility_reasons(
            protocol=protocol or manifest.protocol,
            available_dependencies=set(available_dependencies),
            granted_permissions=set(granted_permissions),
        )
        return ExtensionCompatibilityPreview(
            manifest.extension_id, manifest.version, manifest.protocol,
            not reasons, reasons,
        )

    def registry_health(self, authority: ExtensionAuthority) -> ExtensionRegistryHealth:
        authority.require("registry_health")
        return ExtensionRegistryHealth(
            self._registry.snapshot(), self._registry.repair_diagnostics(),
            "durable" if self._registry.durable else "in-memory-only",
            "not-supported",
            self._registry.provenance_inventory.digest,
            len(self._registry.provenance_inventory.records),
        )

    def disable(self, extension_id: str, *, scope: str, project_id: str | None, authority: ExtensionAuthority):
        authority.require("disable")
        return self._registry.disable(extension_id, scope=scope, project_id=project_id)

    def enable(self, extension_id: str, *, scope: str, project_id: str | None, authority: ExtensionAuthority):
        authority.require("enable")
        return self._registry.enable(extension_id, scope=scope, project_id=project_id)

    def repair(self, extension_id: str, *, scope: str, project_id: str | None, authority: ExtensionAuthority):
        authority.require("repair")
        return self._registry.evaluate_health(extension_id, scope=scope, project_id=project_id)

    def update(self, manifest: ExtensionManifest, *, scope: str, project_id: str | None,
               authority: ExtensionAuthority):
        authority.require("update")
        return self._registry.update(manifest, scope=scope, project_id=project_id)

    def install_verified(
        self,
        manifest: ExtensionManifest,
        verification: Mapping[str, object],
        *,
        scope: str,
        project_id: str | None,
        authority: ExtensionAuthority,
    ) -> ExtensionInstallRecord:
        """Admit an artifact only from an accepted artifact-fetch result.

        A verified artifact digest is not a verified signature: whether the
        provenance signature counts is decided only by the registry's injected
        signature verifier (none in production, so the install is UNVERIFIED).
        """
        authority.require("install")
        receipt = ExtensionArtifactReceipt.from_verification(verification)
        return self._registry.install_verified(
            manifest, receipt, scope=scope, project_id=project_id,
        )

    def inspect(self, experiment_id: str, authority: ExtensionAuthority) -> ExperimentSnapshot:
        authority.require("inspect")
        return self._experiments.inspect(experiment_id)

    def _resolve_manifest_experiment(
        self,
        extension_id: str,
        request_argv: Sequence[str] | None,
        *,
        scope: str,
        project_id: str | None,
    ) -> ExtensionInstallRecord:
        record = self._registry.get(extension_id, scope=scope, project_id=project_id)
        if not record.enabled or not record.healthy:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} is not runnable: {record.health_state.value}"
            )
        if record.artifact is None or not record.artifact.verified:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} has no verified artifact"
            )
        manifest_argv = record.manifest.argv
        if not manifest_argv:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} manifest does not declare argv"
            )
        if request_argv is not None:
            if isinstance(request_argv, (str, bytes)):
                raise ExperimentInvalidDefinition("argv must be a sequence of arguments")
            if tuple(request_argv) != manifest_argv:
                raise ExperimentInvalidDefinition(
                    "experiment argv must match the verified extension manifest"
                )
        return record

    def define(
        self,
        experiment_id: str,
        argv: Sequence[str] | None = None,
        *,
        extension_id: str | None = None,
        scope: str = "global",
        project_id: str | None = None,
        authority: ExtensionAuthority,
        description: str = "",
        environment: Mapping[str, str] | None = None,
        limits: object | None = None,
    ) -> ExperimentSnapshot:
        authority.require("define")
        _reject_interpreter_control_environment(environment)
        if not isinstance(extension_id, str) or not extension_id.strip():
            raise ExperimentInvalidDefinition(
                "define requires extension_id bound to a verified extension manifest"
            )
        record = self._resolve_manifest_experiment(
            extension_id, argv, scope=scope, project_id=project_id,
        )
        manifest_memory = record.manifest.resources.memory_limit_bytes
        effective_limits = limits
        if effective_limits is None:
            effective_limits = ExperimentLimits(manifest_memory)
        elif manifest_memory is not None and hasattr(effective_limits, "memory_limit_bytes"):
            requested_memory = effective_limits.memory_limit_bytes
            effective_limits = ExperimentLimits(
                manifest_memory if requested_memory is None else min(requested_memory, manifest_memory)
            )
        return self._experiments.define(
            experiment_id,
            record.manifest.argv,
            description=description,
            environment=environment,
            limits=effective_limits,
            extension_id=record.extension_id,
            scope=record.scope.value,
            project_id=record.project_id,
            artifact_digest=record.artifact.artifact_digest,  # type: ignore[union-attr]
            permissions=record.manifest.permissions,
        )

    def define_installed(
        self,
        experiment_id: str,
        extension_id: str,
        argv: Sequence[str] | None = None,
        *,
        scope: str,
        project_id: str | None,
        authority: ExtensionAuthority,
        description: str = "",
        environment: Mapping[str, str] | None = None,
    ) -> ExperimentSnapshot:
        """Define an experiment only from an enabled, persisted installation."""
        authority.require("define_installed")
        _reject_interpreter_control_environment(environment)
        record = self._resolve_manifest_experiment(
            extension_id, argv, scope=scope, project_id=project_id,
        )
        return self._experiments.define(
            experiment_id,
            record.manifest.argv,
            description=description,
            environment=environment,
            limits=ExperimentLimits(record.manifest.resources.memory_limit_bytes),
            extension_id=record.extension_id,
            scope=record.scope.value,
            project_id=record.project_id,
            artifact_digest=record.artifact.artifact_digest,  # type: ignore[union-attr]
            permissions=record.manifest.permissions,
        )

    def start(self, experiment_id: str, authority: ExtensionAuthority) -> ExperimentSnapshot:
        authority.require("start")
        definition = self._experiments.definition(experiment_id)
        if (
            definition.extension_id is None
            or definition.scope is None
            or definition.artifact_digest is None
        ):
            raise ExtensionRegistryError("experiment is not bound to a verified extension")
        self._registry.require_verified_runnable(
            definition.extension_id,
            scope=definition.scope,
            project_id=definition.project_id,
            expected_artifact_digest=definition.artifact_digest,
            expected_argv=definition.argv,
        )
        return self._experiments.start(experiment_id)

    def stop(self, experiment_id: str, authority: ExtensionAuthority) -> ExperimentSnapshot:
        authority.require("stop")
        return self._experiments.stop(experiment_id)

    def delete(self, experiment_id: str, authority: ExtensionAuthority) -> ExperimentSnapshot:
        authority.require("delete")
        return self._experiments.delete(experiment_id)


__all__ = [
    "build_extension_manifest",
    "ExtensionApplicationFacade",
    "ExtensionAuthority",
    "ExtensionAuthorityDenied",
    "ExtensionCompatibilityPreview",
    "ExtensionFacadeError",
    "ExtensionRegistryHealth",
]
