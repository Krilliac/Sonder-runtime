"""Typed HTTP presentation for the extension application facade."""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

from ....application.extensions.experiments import (
    ExperimentLimits,
    ExperimentError,
    ExperimentNotFound,
    ExperimentInvalidDefinition,
    ExperimentInvalidTransition,
    ExperimentStartupDenied,
)
from ....application.extensions.facade import (
    ExtensionApplicationFacade,
    ExtensionAuthority,
    ExtensionAuthorityDenied,
    build_extension_manifest,
)
from ....application.extensions.registry import ExtensionRegistryError


def _manifest_payload(value: object):
    if not isinstance(value, dict):
        raise TypeError("manifest must be an object")
    required = {"extension_id", "version", "protocol"}
    if set(value) - required - {"dependencies", "permissions", "memory_limit_bytes", "argv"} or not required.issubset(value):
        raise ValueError("manifest requires extension_id, version, and protocol")
    extension_id, version, protocol = value["extension_id"], value["version"], value["protocol"]
    if not all(isinstance(item, str) for item in (extension_id, version, protocol)) or extension_id.count(".") != 1:
        raise TypeError("manifest identity, version, and protocol must be bounded text")
    publisher, name = extension_id.split(".")
    dependencies = value.get("dependencies", [])
    permissions = value.get("permissions", [])
    memory_limit_bytes = value.get("memory_limit_bytes")
    argv = value.get("argv", [])
    if not isinstance(dependencies, list) or not isinstance(permissions, list) or not isinstance(argv, list):
        raise TypeError("manifest dependencies, permissions, and argv must be arrays")
    if memory_limit_bytes is not None and (
        isinstance(memory_limit_bytes, bool) or not isinstance(memory_limit_bytes, int)
    ):
        raise TypeError("manifest memory_limit_bytes must be an integer")
    return build_extension_manifest(
        extension_id, version, protocol,
        dependencies=dependencies, permissions=permissions,
        memory_limit_bytes=memory_limit_bytes, argv=argv,
    )


@dataclass(frozen=True, slots=True)
class ExtensionHttpResult:
    body: dict[str, object]
    status_code: int = 200


def _snapshot(snapshot) -> dict[str, object]:
    stats = snapshot.stats
    return {
        "experiment_id": snapshot.experiment_id,
        "state": snapshot.state,
        "description": snapshot.description,
        "starts": snapshot.starts,
        "stops": snapshot.stops,
        "stats": None if stats is None else {
            "launches": stats.launches,
            "calls": stats.calls,
            "restarts": stats.restarts,
            "crashes": stats.crashes,
        },
    }


def _record(record) -> dict[str, object]:
    return {
        "extension_id": record.extension_id,
        "scope": record.scope.value,
        "project_id": record.project_id,
        "version": record.version,
        "manifest_digest": record.manifest_digest,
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
        "resources": {"memory_limit_bytes": record.manifest.resources.memory_limit_bytes},
        "artifact": None if record.artifact is None else {
            "artifact_digest": record.artifact.artifact_digest,
            "byte_count": record.artifact.byte_count,
            "source": record.artifact.source,
        },
    }


def _health(health) -> dict[str, object]:
    return {
        "object": "extension_registry_health",
        "records": [_record(record) for record in health.snapshot.records],
        "digest": health.snapshot.digest,
        "diagnostics": [
            {
                "extension_id": diagnostic.extension_id,
                "scope": diagnostic.scope.value,
                "project_id": diagnostic.project_id,
                "state": diagnostic.state.value,
                "codes": list(diagnostic.codes),
                "recommended_action": diagnostic.recommended_action,
            }
            for diagnostic in health.diagnostics
        ],
        "persistence": health.persistence,
        "promotion": health.promotion,
        "provenance_digest": health.provenance_digest,
        "provenance_records": health.provenance_records,
    }


def _experiment_id(path: str, suffix: str) -> str | None:
    prefix = "/v1/extensions/experiments/"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    value = path[len(prefix):-len(suffix)] if suffix else path[len(prefix):]
    if not value or "/" in value:
        return None
    # The HTTP adapter passes its normalized path.  Do not import URL/network
    # helpers into the interface layer; encoded values fail the bounded
    # application identifier validation instead of being silently rewritten.
    return value


def _error(error: Exception) -> ExtensionHttpResult:
    logger.debug(f"dispatch_extension_route: error type={type(error).__name__}, message={error}")
    if isinstance(error, ExtensionAuthorityDenied):
        return ExtensionHttpResult({"error": {"message": str(error), "type": "forbidden"}}, 403)
    if isinstance(error, ExperimentNotFound):
        return ExtensionHttpResult({"error": {"message": str(error), "type": "not_found"}}, 404)
    if isinstance(error, ExperimentStartupDenied):
        logger.error(f"experiment startup denied: {error}")
        return ExtensionHttpResult({"error": {"message": str(error), "type": "startup_denied"}}, 403)
    if isinstance(error, ExperimentInvalidTransition):
        return ExtensionHttpResult({"error": {"message": str(error), "type": "conflict"}}, 409)
    if isinstance(error, (ExperimentInvalidDefinition, ExperimentError, ExtensionRegistryError, ValueError, TypeError)):
        return ExtensionHttpResult({"error": {"message": str(error), "type": "invalid_request"}}, 400)
    logger.error(f"extension operation failed with unexpected error: {type(error).__name__}", exc_info=True)
    return ExtensionHttpResult({"error": {"message": "extension operation failed", "type": "internal_error"}}, 500)


def dispatch_extension_route(
    facade: ExtensionApplicationFacade,
    method: str,
    path: str,
    payload: dict[str, object] | None,
    authority: ExtensionAuthority,
) -> ExtensionHttpResult | None:
    """Dispatch only the explicit extension routes; return ``None`` otherwise."""
    logger.debug(f"dispatch_extension_route: method={method!r}, path={path!r}, actor={authority.actor!r}")
    payload = {} if payload is None else payload
    if path == "/v1/extensions" and method == "GET":
        try:
            result = ExtensionHttpResult(_health(facade.registry_health(authority)))
            logger.info(f"Extension registry health queried by actor={authority.actor!r}")
            return result
        except Exception as error:
            return _error(error)

    # Registry state changes are explicit, authenticated, and never start a
    # child.  Scope is carried in the body so project targeting is unambiguous.
    for action, operation in (("disable", "disable"), ("enable", "enable"), ("repair", "repair")):
        prefix = f"/v1/extensions/registry/"
        if method == "POST" and path.startswith(prefix) and path.endswith("/" + action):
            extension_id = path[len(prefix):-len(action)-1]
            if not extension_id or "/" in extension_id:
                return None
            try:
                scope = payload.get("scope", "global")
                project_id = payload.get("project_id")
                if not isinstance(scope, str) or (project_id is not None and not isinstance(project_id, str)):
                    raise TypeError("scope must be text and project_id must be text or null")
                record = getattr(facade, operation)(extension_id, scope=scope, project_id=project_id, authority=authority)
                logger.info(f"Extension registry {action}, extension_id={extension_id!r}, scope={scope!r}")
                return ExtensionHttpResult({"object": f"extension_{action}", "extension": _record(record)})
            except Exception as error:
                return _error(error)

    if path == "/v1/extensions/registry/update" and method == "POST":
        try:
            scope = payload.get("scope", "global")
            project_id = payload.get("project_id")
            if not isinstance(scope, str) or (project_id is not None and not isinstance(project_id, str)):
                raise TypeError("scope must be text and project_id must be text or null")
            record = facade.update(_manifest_payload(payload.get("manifest")), scope=scope,
                                   project_id=project_id, authority=authority)
            logger.info(f"Extension registry update, extension_id={record.extension_id!r}, scope={scope!r}")
            return ExtensionHttpResult({"object": "extension_update", "extension": _record(record)})
        except Exception as error:
            return _error(error)

    actions = {
        "/inspect": ("inspect", "GET"),
        "/start": ("start", "POST"),
        "/stop": ("stop", "POST"),
        "/delete": ("delete", "POST"),
    }
    for suffix, (operation, expected_method) in actions.items():
        experiment_id = _experiment_id(path, suffix)
        if experiment_id is None or method != expected_method:
            continue
        try:
            snapshot = getattr(facade, operation)(experiment_id, authority)
            logger.info(f"Experiment {operation}, experiment_id={experiment_id!r}, state={snapshot.state!r}")
            return ExtensionHttpResult({"object": f"experiment_{operation}", "experiment": _snapshot(snapshot)})
        except Exception as error:
            return _error(error)

    if path == "/v1/extensions/experiments/define-installed" and method == "POST":
        try:
            required = {"experiment_id", "extension_id"}
            optional = {"argv", "description", "environment", "scope", "project_id"}
            if set(payload) - required - optional or not required.issubset(payload):
                raise ValueError("define-installed requires experiment_id and extension_id")
            experiment_id = payload["experiment_id"]
            extension_id = payload["extension_id"]
            argv = payload.get("argv")
            scope = payload.get("scope", "global")
            project_id = payload.get("project_id")
            description = payload.get("description", "")
            environment = payload.get("environment")
            if not isinstance(experiment_id, str) or not isinstance(extension_id, str):
                raise TypeError("experiment_id and extension_id must be text")
            if (argv is not None and not isinstance(argv, list)) or not isinstance(scope, str):
                raise TypeError("argv must be an array or omitted and scope must be text")
            if project_id is not None and not isinstance(project_id, str):
                raise TypeError("project_id must be text or null")
            if not isinstance(description, str) or (environment is not None and not isinstance(environment, dict)):
                raise TypeError("description must be text and environment must be an object")
            snapshot = facade.define_installed(
                experiment_id, extension_id, None if argv is None else tuple(argv), scope=scope,
                project_id=project_id, description=description,
                environment=environment, authority=authority,
            )
            logger.info(f"Experiment defined (installed), experiment_id={experiment_id!r}, extension_id={extension_id!r}, scope={scope!r}")
            return ExtensionHttpResult({"object": "experiment_define_installed", "experiment": _snapshot(snapshot)}, 201)
        except Exception as error:
            return _error(error)

    if path == "/v1/extensions/experiments/define" and method == "POST":
        try:
            required = {"experiment_id"}
            optional = {"extension_id", "argv", "description", "environment", "memory_limit_bytes", "scope", "project_id"}
            if set(payload) - required - optional or not required.issubset(payload):
                raise ValueError("define requires experiment_id plus optional fields")
            experiment_id = payload["experiment_id"]
            extension_id = payload.get("extension_id")
            argv = payload.get("argv")
            scope = payload.get("scope", "global")
            project_id = payload.get("project_id")
            if not isinstance(experiment_id, str):
                raise TypeError("experiment_id must be text")
            if extension_id is not None and not isinstance(extension_id, str):
                raise TypeError("extension_id must be text")
            if argv is not None and not isinstance(argv, list):
                raise TypeError("argv must be an array")
            if not isinstance(scope, str) or (project_id is not None and not isinstance(project_id, str)):
                raise TypeError("scope must be text and project_id must be text or null")
            description = payload.get("description", "")
            environment = payload.get("environment")
            memory_limit = payload.get("memory_limit_bytes")
            if not isinstance(description, str) or (environment is not None and not isinstance(environment, dict)):
                raise TypeError("description must be text and environment must be an object")
            if memory_limit is not None and (
                isinstance(memory_limit, bool) or not isinstance(memory_limit, int)
            ):
                raise TypeError("memory_limit_bytes must be an integer")
            snapshot = facade.define(
                experiment_id, None if argv is None else tuple(argv),
                extension_id=extension_id, scope=scope, project_id=project_id,
                authority=authority,
                description=description, environment=environment,
                limits=ExperimentLimits(memory_limit) if memory_limit is not None else None,
            )
            logger.info(f"Experiment defined, experiment_id={experiment_id!r}")
            return ExtensionHttpResult({"object": "experiment_define", "experiment": _snapshot(snapshot)}, 201)
        except Exception as error:
            return _error(error)
    return None


__all__ = ["ExtensionHttpResult", "dispatch_extension_route"]
