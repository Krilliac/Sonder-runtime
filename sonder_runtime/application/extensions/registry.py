"""Bounded, in-memory extension installation and health registry.

This module owns only typed state.  It does not discover artifacts, read or
write files, contact a registry, or start extension processes.  Admission and
quarantine decisions are delegated to the existing extension contracts.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
import json
import logging
from typing import Iterable

from sonder_runtime.application.extensions.provenance_inventory import (
    ExtensionHealth as ProvenanceHealth,
    ExtensionHealthState,
    ExtensionProvenanceAdmission,
    ProvenanceInventory,
    SignatureVerifier,
    TrustLevel,
)
from sonder_runtime.application.extensions.quarantine import (
    QuarantineDecision,
    QuarantineRegistry,
)
from sonder_runtime.domain.extensions.manifest import ExtensionManifest
from sonder_runtime.domain.extensions.artifact import ExtensionArtifactReceipt, validate_receipt_path


logger = logging.getLogger(__name__)

# Health reason appended when a persisted record is downgraded because it no
# longer passes admission against the current provenance inventory.
REVALIDATED_ON_LOAD = "revalidated-on-load"


class ExtensionRegistryError(ValueError):
    """Base error for invalid registry operations."""


class ExtensionNotFoundError(ExtensionRegistryError):
    """Raised when an operation addresses an unknown installation."""


class ExtensionAlreadyInstalledError(ExtensionRegistryError):
    """Raised when an installation key already exists without replacement."""


class ExtensionScope(StrEnum):
    PROJECT = "project"
    GLOBAL = "global"


@dataclass(frozen=True, slots=True)
class ExtensionInstallRecord:
    """The complete state of one installation slot."""

    extension_id: str
    scope: ExtensionScope
    project_id: str | None
    version: str
    manifest_digest: str
    manifest: ExtensionManifest
    enabled: bool
    health_state: ExtensionHealthState
    health_reasons: tuple[str, ...] = ()
    quarantine: QuarantineDecision | None = None
    crash_count: int = 0
    artifact: ExtensionArtifactReceipt | None = None

    @property
    def healthy(self) -> bool:
        return self.health_state is ExtensionHealthState.HEALTHY

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.scope.value, self.project_id or "", self.extension_id)


@dataclass(frozen=True, slots=True)
class ExtensionRepairDiagnostic:
    extension_id: str
    scope: ExtensionScope
    project_id: str | None
    state: ExtensionHealthState
    codes: tuple[str, ...]
    recommended_action: str


@dataclass(frozen=True, slots=True)
class ExtensionRegistrySnapshot:
    records: tuple[ExtensionInstallRecord, ...]
    digest: str

    def __iter__(self):
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)


def _scope(value: ExtensionScope | str) -> ExtensionScope:
    try:
        return value if isinstance(value, ExtensionScope) else ExtensionScope(value)
    except (TypeError, ValueError) as error:
        raise ExtensionRegistryError("scope must be 'project' or 'global'") from error


def _project_id(scope: ExtensionScope, project_id: str | None) -> str | None:
    if scope is ExtensionScope.PROJECT:
        if not isinstance(project_id, str) or not project_id.strip():
            raise ExtensionRegistryError("project scope requires a non-empty project_id")
        return project_id.strip()
    if project_id is not None:
        raise ExtensionRegistryError("global scope cannot have a project_id")
    return None


def _canonical_record(record: ExtensionInstallRecord) -> dict[str, object]:
    return {
        "extension_id": record.extension_id,
        "scope": record.scope.value,
        "project_id": record.project_id,
        "version": record.version,
        "manifest_digest": record.manifest_digest,
        "artifact": None if record.artifact is None else {
            "path": record.artifact.path,
            "artifact_digest": record.artifact.artifact_digest,
            "byte_count": record.artifact.byte_count,
            "source": record.artifact.source,
        },
        "enabled": record.enabled,
        "health_state": record.health_state.value,
        "health_reasons": list(record.health_reasons),
        "quarantine": None if record.quarantine is None else {
            "quarantined": record.quarantine.quarantined,
            "reasons": list(record.quarantine.reasons),
            "cleanup_action": record.quarantine.cleanup_action,
            "retain_state": record.quarantine.retain_state,
        },
        "crash_count": record.crash_count,
    }


class ExtensionRegistry:
    """A bounded registry for project and global extension installations."""

    def __init__(
        self,
        *,
        quarantine: QuarantineRegistry | None = None,
        provenance: ProvenanceInventory | None = None,
        admission: ExtensionProvenanceAdmission | None = None,
        repository: object | None = None,
        max_records: int = 256,
        signature_verifier: SignatureVerifier | None = None,
    ) -> None:
        """Create a registry; ``signature_verifier`` is the only source of "verified".

        Without a verifier (the production default today) every provenance
        signature counts as unverified, so no installation can become HEALTHY.
        """
        if max_records < 1 or max_records > 4096:
            raise ExtensionRegistryError("max_records must be between 1 and 4096")
        if admission is not None and provenance is not None:
            raise ExtensionRegistryError("provide admission or provenance, not both")
        if signature_verifier is not None and not callable(signature_verifier):
            raise TypeError("signature_verifier must be callable")
        self._signature_verifier = signature_verifier
        self._quarantine = quarantine or QuarantineRegistry()
        # No provenance means an empty inventory, never open admission: every
        # install is then UNVERIFIED with "provenance-missing".
        self._admission = admission or ExtensionProvenanceAdmission(
            provenance if provenance is not None else ProvenanceInventory.build(()), self._quarantine,
        )
        self._max_records = max_records
        self._repository = repository
        self._records: dict[tuple[str, str, str], ExtensionInstallRecord] = {}
        if repository is not None:
            loader = getattr(repository, "load", None)
            saver = getattr(repository, "save", None)
            if not callable(loader) or not callable(saver):
                raise TypeError("repository must provide load and save")
            loaded = tuple(loader())
            if len(loaded) > max_records:
                raise ExtensionRegistryError("persisted extension state exceeds capacity")
            downgraded = 0
            for record in loaded:
                if not isinstance(record, ExtensionInstallRecord):
                    raise ExtensionRegistryError("persisted extension state is invalid")
                revalidated = self._revalidate_persisted(record)
                if revalidated is not record:
                    downgraded += 1
                    logger.warning(
                        f"persisted extension state downgraded on load, extension_id={record.extension_id!r}, "
                        f"scope={record.scope.value!r}, project_id={record.project_id!r}, "
                        f"stored_state={record.health_state.value!r}, stored_enabled={record.enabled}, "
                        f"state={revalidated.health_state.value!r}, reasons={revalidated.health_reasons!r}"
                    )
                self._records[revalidated.key] = revalidated
                self._quarantine.restore_crash_count(record.extension_id, record.crash_count, installation_key=record.key)
            if downgraded:
                self._persist()

    def install(
        self,
        manifest: ExtensionManifest,
        *,
        scope: ExtensionScope | str,
        project_id: str | None = None,
        protocol: str | None = None,
        available_dependencies: Iterable[str] = (),
        granted_permissions: Iterable[str] = (),
        replace: bool = False,
        artifact: ExtensionArtifactReceipt | None = None,
    ) -> ExtensionInstallRecord:
        normalized_scope = _scope(scope)
        normalized_project = _project_id(normalized_scope, project_id)
        if artifact is not None and not isinstance(artifact, ExtensionArtifactReceipt):
            raise ExtensionRegistryError("artifact must be an ExtensionArtifactReceipt")
        if artifact is not None and not artifact.verified:
            raise ExtensionRegistryError("unverified artifact cannot be installed")
        if artifact is not None:
            try:
                validate_receipt_path(artifact.path)
            except ValueError as error:
                raise ExtensionRegistryError(f"artifact receipt path rejected: {error}") from error
        if artifact is not None:
            matching = tuple(
                item for item in self._admission.inventory.records
                if item.extension_id == manifest.extension_id and item.version == manifest.version
            )
            if not matching:
                raise ExtensionRegistryError("extension version is not listed by extension provenance")
            if all(item.artifact_digest != artifact.artifact_digest for item in matching):
                raise ExtensionRegistryError("artifact digest is not bound by extension provenance")
        key = (normalized_scope.value, normalized_project or "", manifest.extension_id)
        if key in self._records and not replace:
            raise ExtensionAlreadyInstalledError(f"extension already installed: {manifest.extension_id}")
        if key not in self._records and len(self._records) >= self._max_records:
            raise ExtensionRegistryError("extension registry capacity exhausted")
        # A replacement without a fresh receipt keeps the old one; it only
        # admits HEALTHY if its digest is the one provenance binds for the
        # new manifest (see ``_evaluate``).
        effective_artifact = artifact if artifact is not None else (
            self._records[key].artifact if key in self._records else None
        )
        health, quarantine = self._evaluate(
            manifest,
            artifact=effective_artifact,
            protocol=protocol or manifest.protocol,
            available_dependencies=set(available_dependencies),
            granted_permissions=set(granted_permissions),
        )
        record = self._make_record(
            manifest, normalized_scope, normalized_project, health, quarantine,
            enabled=health.state is ExtensionHealthState.HEALTHY,
            crash_count=self._records[key].crash_count if key in self._records else 0,
            artifact=effective_artifact,
        )
        self._records[key] = record
        self._persist()
        return record

    def update(self, manifest: ExtensionManifest, **kwargs: object) -> ExtensionInstallRecord:
        """Replace an existing installation record after re-evaluating it.

        Update never creates an installation: the slot must already exist.
        """
        scope = kwargs.get("scope")
        project_id = kwargs.get("project_id")
        if not isinstance(scope, (str, ExtensionScope)) or (project_id is not None and not isinstance(project_id, str)):
            raise ExtensionRegistryError("update requires a scope and an optional text project_id")
        self._get(manifest.extension_id, scope, project_id)
        kwargs["replace"] = True
        return self.install(manifest, **kwargs)  # type: ignore[arg-type]

    def install_verified(
        self,
        manifest: ExtensionManifest,
        artifact: ExtensionArtifactReceipt,
        **kwargs: object,
    ) -> ExtensionInstallRecord:
        """Admit only a verified artifact receipt bound to this installation."""
        if not isinstance(artifact, ExtensionArtifactReceipt) or not artifact.verified:
            raise ExtensionRegistryError("verified artifact receipt is required")
        kwargs["artifact"] = artifact
        return self.install(manifest, **kwargs)  # type: ignore[arg-type]

    replace = update

    @property
    def durable(self) -> bool:
        return self._repository is not None

    @property
    def provenance_inventory(self) -> ProvenanceInventory:
        """Return configured trust records, or an explicit empty inventory."""
        return self._admission.inventory

    def evaluate_health(
        self,
        extension_id: str,
        *,
        scope: ExtensionScope | str,
        project_id: str | None = None,
        protocol: str | None = None,
        available_dependencies: Iterable[str] = (),
        granted_permissions: Iterable[str] = (),
    ) -> ExtensionInstallRecord:
        record = self._get(extension_id, scope, project_id)
        health, quarantine = self._evaluate(
            record.manifest,
            artifact=record.artifact,
            protocol=protocol or record.manifest.protocol,
            available_dependencies=set(available_dependencies),
            granted_permissions=set(granted_permissions),
        )
        updated = self._make_record(
            record.manifest, record.scope, record.project_id, health, quarantine,
            enabled=record.enabled and health.state is ExtensionHealthState.HEALTHY,
            crash_count=record.crash_count,
            artifact=record.artifact,
        )
        self._records[record.key] = updated
        self._persist()
        return updated

    def record_crash(
        self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None = None
    ) -> ExtensionInstallRecord:
        record = self._get(extension_id, scope, project_id)
        decision = self._quarantine.record_crash(record.manifest, installation_key=record.key)
        health_state = ExtensionHealthState.QUARANTINED if decision.quarantined else record.health_state
        reasons = decision.reasons if decision.quarantined else record.health_reasons
        updated = ExtensionInstallRecord(
            record.extension_id, record.scope, record.project_id, record.version,
            record.manifest_digest, record.manifest, record.enabled and not decision.quarantined,
            health_state, tuple(reasons), decision if decision.quarantined else record.quarantine,
            self._quarantine.crash_count(record.extension_id, installation_key=record.key),
            record.artifact,
        )
        self._records[record.key] = updated
        self._persist()
        return updated

    def disable(self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None = None) -> ExtensionInstallRecord:
        return self._set_enabled(extension_id, scope=scope, project_id=project_id, enabled=False)

    def enable(self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None = None) -> ExtensionInstallRecord:
        record = self._get(extension_id, scope, project_id)
        if not record.healthy:
            return record
        return self._set_enabled(extension_id, scope=scope, project_id=project_id, enabled=True)

    def remove(self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None = None) -> None:
        del self._records[self._key(extension_id, scope, project_id)]
        self._persist()

    def get(self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None = None) -> ExtensionInstallRecord:
        return self._get(extension_id, scope, project_id)

    def require_verified_runnable(
        self,
        extension_id: str,
        *,
        scope: ExtensionScope | str,
        project_id: str | None = None,
        expected_artifact_digest: str | None = None,
        expected_argv: tuple[str, ...] | None = None,
    ) -> ExtensionInstallRecord:
        """Re-verify at launch time that an installation remains enabled and verified."""
        record = self._get(extension_id, scope, project_id)
        if not record.enabled or not record.healthy:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} is not runnable: {record.health_state.value}"
            )
        if record.artifact is None or not record.artifact.verified:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} has no verified artifact"
            )
        # Look the record up before asking the verifier: the verifier also
        # fails closed on a missing record, which would report a withdrawn
        # provenance entry as an unverified signature.
        try:
            provenance = self._admission.inventory.record(record.extension_id, record.version)
        except KeyError as error:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} is not runnable: provenance-missing"
            ) from error
        if not self._signatures_verified(record.manifest):
            raise ExtensionRegistryError(
                f"extension {extension_id!r} is not runnable: provenance-unverified"
            )
        if (
            provenance.version != record.version
            or provenance.manifest_digest != record.manifest_digest
            or provenance.trust.level is TrustLevel.UNTRUSTED
            or provenance.artifact_digest != record.artifact.artifact_digest
        ):
            raise ExtensionRegistryError(
                f"extension {extension_id!r} is not runnable: provenance-mismatch"
            )
        if (
            expected_artifact_digest is not None
            and record.artifact.artifact_digest != expected_artifact_digest
        ):
            raise ExtensionRegistryError(
                f"extension {extension_id!r} verified artifact changed since definition"
            )
        if expected_argv is not None and record.manifest.argv != expected_argv:
            raise ExtensionRegistryError(
                f"extension {extension_id!r} manifest argv changed since definition"
            )
        return record

    def snapshot(self) -> ExtensionRegistrySnapshot:
        records = tuple(self._records[key] for key in sorted(self._records))
        material = [_canonical_record(record) for record in records]
        digest = sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return ExtensionRegistrySnapshot(records, digest)

    def repair_diagnostics(self) -> tuple[ExtensionRepairDiagnostic, ...]:
        diagnostics: list[ExtensionRepairDiagnostic] = []
        for record in self.snapshot().records:
            codes = list(record.health_reasons)
            if not record.enabled and record.healthy:
                codes.append("disabled")
            if record.health_state is ExtensionHealthState.UNVERIFIED and not codes:
                codes.append("provenance-unverified")
            if record.health_state is ExtensionHealthState.QUARANTINED and not codes:
                codes.append("quarantined")
            if not codes:
                continue
            action = "review-provenance" if record.health_state is ExtensionHealthState.UNVERIFIED else (
                "repair-compatibility" if record.health_state is ExtensionHealthState.INCOMPATIBLE else "inspect-quarantine"
            )
            diagnostics.append(ExtensionRepairDiagnostic(
                record.extension_id, record.scope, record.project_id, record.health_state,
                tuple(dict.fromkeys(codes)), action,
            ))
        return tuple(diagnostics)

    def _revalidate_persisted(self, record: ExtensionInstallRecord) -> ExtensionInstallRecord:
        """Re-run admission for a stored record; only ever downgrade it.

        A stored row is never trusted to be runnable on its own say-so: a
        HEALTHY row is re-evaluated against the current provenance inventory
        and kept only if it is still HEALTHY, including the artifact receipt
        against the digest provenance binds today (a revoked build is
        downgraded).  Compatibility is evaluated with no granted permissions
        and no available dependencies, the same context the application
        facade installs with.  Signatures are checked with the injected
        verifier, so without one (the production default) they count as
        unverified.

        The record itself is always kept (manifest, artifact receipt, crash
        count), so a downgrade is recoverable with ``evaluate_health`` and
        ``enable`` once provenance admits it again.  Rows that are already
        not runnable are returned unchanged, preserving quarantine evidence.
        """
        if not record.healthy:
            if not record.enabled:
                return record
            return ExtensionInstallRecord(
                record.extension_id, record.scope, record.project_id, record.version,
                record.manifest_digest, record.manifest, False, record.health_state,
                tuple(dict.fromkeys((*record.health_reasons, REVALIDATED_ON_LOAD))),
                record.quarantine, record.crash_count, record.artifact,
            )
        manifest = record.manifest
        health, quarantine = self._evaluate(
            manifest,
            artifact=record.artifact,
            protocol=manifest.protocol,
            available_dependencies=set(),
            granted_permissions=set(),
        )
        if health.state is ExtensionHealthState.HEALTHY:
            return record
        downgraded = ProvenanceHealth(
            health.extension_id, health.state,
            tuple(dict.fromkeys((*health.reasons, REVALIDATED_ON_LOAD))), health.quarantine,
        )
        return self._make_record(
            manifest, record.scope, record.project_id, downgraded, quarantine,
            enabled=False, crash_count=record.crash_count, artifact=record.artifact,
        )

    def _signatures_verified(self, manifest: ExtensionManifest) -> bool:
        """Ask the injected verifier about this manifest's provenance record.

        Fails closed: no verifier, no provenance record, a verifier error, or
        any return value other than ``True`` all mean "not verified".
        """
        verifier = self._signature_verifier
        if verifier is None:
            return False
        try:
            provenance = self._admission.inventory.record(manifest.extension_id, manifest.version)
        except KeyError:
            return False
        try:
            return verifier(provenance.signing_material(), provenance.signature) is True
        except Exception as error:  # a third-party verifier must not fail open
            logger.warning(
                f"extension signature verifier raised, treating as unverified, "
                f"extension_id={manifest.extension_id!r}, error_type={type(error).__name__}"
            )
            return False

    def _evaluate(self, manifest: ExtensionManifest, *, artifact: ExtensionArtifactReceipt | None, protocol: str, available_dependencies: set[str], granted_permissions: set[str]) -> tuple[ProvenanceHealth, QuarantineDecision | None]:
        try:
            health = self._admission.evaluate(
                manifest, protocol=protocol, available_dependencies=available_dependencies,
                granted_permissions=granted_permissions, signatures_verified=self._signatures_verified(manifest),
            )
        except KeyError:
            health = ProvenanceHealth(manifest.extension_id, ExtensionHealthState.UNVERIFIED, ("provenance-missing",))
        if health.state is ExtensionHealthState.HEALTHY:
            # HEALTHY also requires the installed bytes to be the build that
            # provenance binds.  Admission only returns HEALTHY for the
            # provenance record of this manifest's id and version.
            bound_digest = self._admission.inventory.record(
                manifest.extension_id, manifest.version
            ).artifact_digest
            if artifact is None or not artifact.verified:
                # A repository may hand back any receipt; only a verified one counts.
                health = ProvenanceHealth(manifest.extension_id, ExtensionHealthState.UNVERIFIED, ("artifact-missing",))
            elif artifact.artifact_digest != bound_digest:
                health = ProvenanceHealth(
                    manifest.extension_id, ExtensionHealthState.UNVERIFIED, ("artifact-digest-mismatch",),
                )
        return health, health.quarantine

    @staticmethod
    def _make_record(manifest: ExtensionManifest, scope: ExtensionScope, project_id: str | None, health: ProvenanceHealth, quarantine: QuarantineDecision | None, *, enabled: bool, crash_count: int, artifact: ExtensionArtifactReceipt | None = None) -> ExtensionInstallRecord:
        return ExtensionInstallRecord(
            manifest.extension_id, scope, project_id, manifest.version, manifest.digest(), manifest,
            enabled, health.state, tuple(health.reasons), quarantine, crash_count, artifact,
        )

    def _set_enabled(self, extension_id: str, *, scope: ExtensionScope | str, project_id: str | None, enabled: bool) -> ExtensionInstallRecord:
        record = self._get(extension_id, scope, project_id)
        updated = ExtensionInstallRecord(
            record.extension_id, record.scope, record.project_id, record.version, record.manifest_digest,
            record.manifest, enabled, record.health_state, record.health_reasons,
            record.quarantine, record.crash_count,
            record.artifact,
        )
        self._records[record.key] = updated
        self._persist()
        return updated

    def _get(self, extension_id: str, scope: ExtensionScope | str, project_id: str | None) -> ExtensionInstallRecord:
        key = self._key(extension_id, scope, project_id)
        try:
            return self._records[key]
        except KeyError as error:
            raise ExtensionNotFoundError(f"extension is not installed: {extension_id}") from error

    def _persist(self) -> None:
        if self._repository is not None:
            saver = getattr(self._repository, "save", None)
            if not callable(saver):
                raise TypeError("repository must provide load and save")
            saver(self.snapshot().records)

    @staticmethod
    def _key(extension_id: str, scope: ExtensionScope | str, project_id: str | None) -> tuple[str, str, str]:
        normalized_scope = _scope(scope)
        normalized_project = _project_id(normalized_scope, project_id)
        return (normalized_scope.value, normalized_project or "", extension_id)


__all__ = [
    "ExtensionAlreadyInstalledError", "ExtensionInstallRecord", "ExtensionNotFoundError",
    "ExtensionRegistry", "ExtensionRegistryError", "ExtensionRegistrySnapshot", "ExtensionRepairDiagnostic",
    "ExtensionScope", "REVALIDATED_ON_LOAD",
]
