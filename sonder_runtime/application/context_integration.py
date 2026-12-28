"""Typed application path for bounded context assembly.

The planner owns model and section budgets; the selection policy owns which
immutable candidates fit each section.  This use case only composes those
two decisions and returns a new snapshot.  It does not render, compact, or
mutate producer-owned context.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from sonder_runtime.domain.context.hardware_sizing import (
    ContextSizing,
    MeasuredContextCapability,
    size_native_context,
)
from sonder_runtime.domain.context.priority import ContextItem, Selection

from .context_planner import CONTEXT_SECTIONS, ContextPlan, ContextPlanner, ModelContext
from .context_priority import select_context
from .context_manifests import (
    ContextRecord,
    DeduplicationResult,
    LastGoodSnapshot,
    PrefixManifest,
    PrefixManifestCache,
    PrefixCacheObservation,
    ReplayManifest,
    build_replay_manifest,
    deduplicate_context,
)
from .context_overflow_recovery import ContextOverflowRecovery, RecoveryResult

CONTEXT_DEDUP_METADATA_KEY = "context_dedup"
"""Replay-metadata key the facade reserves for the dedup provenance mapping."""

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Any, TypeVar

    from .context_manifests import PrefixCacheTelemetry

    _CandidateT = TypeVar("_CandidateT")


@dataclass(frozen=True)
class ContextAssembly:
    """An immutable, explainable result for one application context request."""

    plan: ContextPlan
    selections: Mapping[str, Selection]
    sizing: ContextSizing | None = None
    prefix: PrefixManifest | None = None
    replay: ReplayManifest | None = None
    prefix_observation: PrefixCacheObservation | None = None
    dedup: DeduplicationResult | None = None
    incremental_pack: object | None = None

    def __post_init__(self) -> None:
        selections = dict(self.selections)
        if tuple(selections) != CONTEXT_SECTIONS:
            raise ValueError("selections must contain every context section in order")
        object.__setattr__(self, "selections", MappingProxyType(selections))

    def __deepcopy__(self, memo: dict[int, object]) -> ContextAssembly:
        """Keep immutable mapping proxies compatible with snapshot isolation."""
        copied = ContextAssembly(
            self.plan, dict(self.selections), self.sizing, self.prefix, self.replay,
            self.prefix_observation, self.dedup, self.incremental_pack,
        )
        memo[id(self)] = copied
        return copied

    @property
    def selected(self) -> tuple[ContextItem, ...]:
        """Return selected items in stable section and producer order."""
        return tuple(
            item
            for section in CONTEXT_SECTIONS
            for item in self.selections[section].selected
        )

    @property
    def selected_tokens(self) -> int:
        return sum(item.cost for item in self.selected)


class ContextAssemblyService:
    """Compose typed planning and selection for a production caller."""

    def __init__(self, planner: ContextPlanner | None = None) -> None:
        self._planner = planner or ContextPlanner()

    def assemble(
        self,
        model: ModelContext,
        items: Mapping[str, tuple[ContextItem, ...] | list[ContextItem]],
        section_budgets: Mapping[str, int],
    ) -> ContextAssembly:
        """Plan and select items without mutating the supplied candidate lists."""
        unknown = set(items).difference(CONTEXT_SECTIONS)
        if unknown:
            raise ValueError(f"items contains unknown section(s): {sorted(unknown)}")
        candidates = {
            section: tuple(items.get(section, ())) for section in CONTEXT_SECTIONS
        }
        requested = {
            section: sum(item.cost for item in candidates[section])
            for section in CONTEXT_SECTIONS
        }
        plan = self._planner.plan(model, requested, section_budgets)
        selections = {
            section: select_context(candidates[section], budget=plan.budget_for(section))
            for section in CONTEXT_SECTIONS
        }
        result = ContextAssembly(plan, selections)
        if result.selected_tokens > plan.input_budget_tokens:
            raise AssertionError("context assembly exceeded the model input budget")
        return result


class IncrementalPackerPort(Protocol):
    """Port for opt-in scoped incremental context delta packing."""

    def prepare_edits(self, scope: object, policy: object) -> int: ...

    def pack(
        self,
        scope: object,
        paths: Sequence[str],
        policy: object,
        *,
        reread: bool = False,
    ) -> object: ...


class ContextPlanningFacade:
    """Provider-neutral production boundary for one context decision.

    [any thread, pure apart from bounded in-memory caches] The facade owns
    composition of model/section budgets, deterministic selection, measured
    hardware limits, explainability, prefix/replay manifests, and last-good
    publication.  It never discovers hardware, renders provider payloads, or
    calls a model gateway; adapters supply measurements and candidates.
    """

    def __init__(
        self,
        *,
        planner: ContextPlanner | None = None,
        assembly_service: ContextAssemblyService | None = None,
        prefix_cache: PrefixManifestCache | None = None,
        recovery: ContextOverflowRecovery[Any] | None = None,
    ) -> None:
        self._assembly = assembly_service or ContextAssemblyService(planner)
        self._prefix_cache = prefix_cache or PrefixManifestCache()
        self._last_good = LastGoodSnapshot()
        self._recovery = recovery
        self._incremental_packers: dict[object, IncrementalPackerPort] = {}
        self._prepackers: dict[object, object] = {}
        self._prepacker_status_listener: Callable[[dict[str, object]], None] | None = None
        self._default_incremental_scope: object | None = None
        self._default_incremental_policy: object | None = None
        self._default_incremental_paths: tuple[str, ...] = ()

    def set_default_incremental_scope(
        self,
        scope: object,
        *,
        policy: object | None = None,
        paths: Sequence[str] = (),
    ) -> None:
        """Configure the default workspace scope used when ``assemble`` omits explicit args."""
        self._default_incremental_scope = scope
        self._default_incremental_policy = policy
        self._default_incremental_paths = tuple(paths)

    def bind_incremental_packer(self, scope: object, packer: IncrementalPackerPort) -> None:
        """Opt-in registration of one scoped incremental context packer."""
        self._incremental_packers[scope] = packer

    def set_prepacker_status_listener(
        self, listener: Callable[[dict[str, object]], None] | None
    ) -> None:
        """Install an optional content-free prepacker status callback (Seam 7)."""
        self._prepacker_status_listener = listener

    def prepacker_status_snapshots(self) -> list[dict[str, object]]:
        """Return closed content-free status snapshots for all bound prepackers."""
        snapshots: list[dict[str, object]] = []
        for prepacker in tuple(self._prepackers.values()):
            snap_fn = getattr(prepacker, "status_snapshot", None)
            if callable(snap_fn):
                snap = snap_fn()
                if isinstance(snap, dict):
                    snapshots.append(dict(snap))
            else:
                snapshots.append(
                    {
                        "status": "cold",
                        "file_count": 0,
                        "wire_bytes": 0,
                        "block_count": 0,
                        "dirty_blocks": 0,
                        "cold_reads": int(getattr(prepacker, "cold_reads", 0) or 0),
                        "hot_reads": int(getattr(prepacker, "hot_reads", 0) or 0),
                        "prefix_sha256": None,
                        "link_domain_closed": bool(getattr(prepacker, "link_domain_closed", False)),
                    }
                )
        return snapshots

    def _notify_prepacker_status(self, prepacker: object, *, override_status: str | None = None) -> None:
        listener = self._prepacker_status_listener
        if listener is None:
            return
        snap_fn = getattr(prepacker, "status_snapshot", None)
        snap: dict[str, object]
        if callable(snap_fn):
            raw = snap_fn()
            snap = dict(raw) if isinstance(raw, dict) else {"status": "error"}
        else:
            snap = {
                "status": "cold",
                "file_count": 0,
                "wire_bytes": 0,
                "block_count": 0,
                "dirty_blocks": 0,
                "cold_reads": int(getattr(prepacker, "cold_reads", 0) or 0),
                "hot_reads": int(getattr(prepacker, "hot_reads", 0) or 0),
                "prefix_sha256": None,
                "link_domain_closed": bool(getattr(prepacker, "link_domain_closed", False)),
            }
        if override_status is not None:
            snap["status"] = override_status
        try:
            listener(snap)
        except Exception:  # noqa: BLE001
            pass

    def _forward_prepacker_status(self, snap: dict[str, object]) -> None:
        listener = self._prepacker_status_listener
        if listener is None:
            return
        try:
            listener(dict(snap))
        except Exception:  # noqa: BLE001
            pass

    def bind_prepacker(self, scope: object, prepacker: object) -> None:
        """Opt-in registration of one scoped speculative turn prepacker."""
        self._prepackers[scope] = prepacker
        attach_fn = getattr(prepacker, "set_status_listener", None)
        if callable(attach_fn):
            attach_fn(self._forward_prepacker_status)
        self._notify_prepacker_status(prepacker)

    def close_incremental_resources(self) -> None:
        """Deterministically close and release all bound packers and prepackers."""
        packers = list(self._incremental_packers.values())
        prepackers = list(self._prepackers.values())
        self._incremental_packers.clear()
        self._prepackers.clear()
        for prepacker in prepackers:
            attach_fn = getattr(prepacker, "set_status_listener", None)
            if callable(attach_fn):
                try:
                    attach_fn(None)
                except Exception:  # noqa: BLE001
                    pass
            self._notify_prepacker_status(prepacker, override_status="invalidated")
        self._default_incremental_scope = None
        self._default_incremental_policy = None
        self._default_incremental_paths = ()
        for obj in (*packers, *prepackers):
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                close_fn()

    def evict_incremental_packer(self, scope: object) -> bool:
        """Drop a scoped incremental packer on logout, admission loss, or session end."""
        return self._incremental_packers.pop(scope, None) is not None

    def prepare_incremental_edits(self, scope: object, policy: object) -> int:
        """Post-write hook for confirmed local edits; returns 0 when no packer is bound."""
        packer = self._incremental_packers.get(scope)
        if packer is None:
            return 0
        return int(packer.prepare_edits(scope, policy))

    def pack_incremental(
        self,
        scope: object,
        paths: Sequence[str],
        policy: object,
        *,
        reread: bool = False,
    ) -> object | None:
        """Run the opt-in scoped incremental packer, or return None when unbound."""
        packer = self._incremental_packers.get(scope)
        if packer is None:
            return None
        return packer.pack(scope, paths, policy, reread=reread)

    def assemble(
        self,
        model: ModelContext,
        items: Mapping[str, tuple[ContextItem, ...] | list[ContextItem]],
        section_budgets: Mapping[str, int],
        *,
        capability: MeasuredContextCapability | None = None,
        records: Sequence[ContextRecord] = (),
        prefix_version: str = "1",
        provider_id: str = "",
        tokenizer: str = "",
        template: str = "",
        system_prefix: str = "",
        visible_tool_schemas: object = (),
        tool_schemas: object = None,
        project_policy: object = None,
        dynamic_memory: object = None,
        retrieval: object = None,
        request_id: str | None = None,
        replay_metadata: Mapping[str, object] | None = None,
        incremental_scope: object | None = None,
        incremental_paths: Sequence[str] = (),
        incremental_policy: object | None = None,
        incremental_reread: bool = False,
        incremental_edits_pending: bool = False,
    ) -> ContextAssembly:
        """Assemble a bounded, explainable view and publish only complete views.

        A supplied capability can only reduce the requested model window. No
        hardware fact is inferred when it is absent or invalid.
        """
        sizing = size_native_context(capability) if capability is not None else None
        effective_model = model
        if sizing is not None:
            effective_model = replace(
                model,
                context_window_tokens=min(model.context_window_tokens, sizing.context_tokens),
            )
            if effective_model.reserved_output_tokens >= effective_model.context_window_tokens:
                raise ValueError("hardware-aware context limit leaves no input budget")

        if replay_metadata is not None and CONTEXT_DEDUP_METADATA_KEY in replay_metadata:
            raise ValueError(f"replay_metadata key {CONTEXT_DEDUP_METADATA_KEY!r} is reserved")
        # Every record is rendered, so every record stays in the prefix and
        # replay evidence.  Dedup only groups them: the removed-to-retained
        # mapping travels with the replay manifest instead of deleting
        # evidence, and approximate grouping never touches authority.
        candidates = tuple(records)
        dedup = deduplicate_context(candidates) if candidates else None
        rendered = tuple(sorted(candidates, key=lambda record: (record.ordinal, record.item_id)))
        metadata: Mapping[str, Any] | None = replay_metadata
        if dedup is not None and dedup.provenance:
            metadata = {
                **(replay_metadata or {}),
                CONTEXT_DEDUP_METADATA_KEY: [asdict(entry) for entry in dedup.provenance],
            }
        has_prefix_identity = any((
            provider_id, tokenizer, template, system_prefix,
            visible_tool_schemas not in ((), {}, None),
            tool_schemas is not None,
            project_policy is not None,
        ))
        should_resolve_prefix = bool(rendered or has_prefix_identity)
        prefix = prefix_observation = None
        if should_resolve_prefix:
            prefix, prefix_observation = self._prefix_cache.resolve_observed(
                rendered,
                version=prefix_version,
                model=effective_model.model,
                provider_id=provider_id,
                tokenizer=tokenizer,
                template=template,
                system_prefix=system_prefix,
                visible_tool_schemas=visible_tool_schemas,
                tool_schemas=tool_schemas,
                project_policy=project_policy,
                # Dynamic inputs never contribute to reusable identity.
                dynamic_memory=dynamic_memory,
                retrieval=retrieval,
            )
        replay = (
            build_replay_manifest(
                request_id,
                effective_model.model,
                rendered,
                prefix_key=prefix.cache_key if prefix is not None else "",
                metadata=metadata,
            )
            if request_id is not None
            else None
        )
        incremental_pack: object | None = None
        eff_scope = incremental_scope if incremental_scope is not None else self._default_incremental_scope
        eff_policy = incremental_policy if incremental_policy is not None else self._default_incremental_policy
        eff_paths: Sequence[str] = incremental_paths if incremental_paths else self._default_incremental_paths
        if not eff_paths and rendered:
            eff_paths = tuple(
                rec.item_id
                for rec in rendered
                if isinstance(rec.item_id, str)
                and 1 <= len(rec.item_id) <= 120
                and "/" not in rec.item_id
                and "\\" not in rec.item_id
                and ":" not in rec.item_id
            )
        if (
            eff_scope is not None
            and eff_policy is not None
            and eff_paths
            and eff_scope in self._incremental_packers
        ):
            try:
                if incremental_edits_pending:
                    self.prepare_incremental_edits(eff_scope, eff_policy)
                incremental_pack = self.pack_incremental(
                    eff_scope,
                    eff_paths,
                    eff_policy,
                    reread=incremental_reread,
                )
            except (PermissionError, ValueError, OSError):
                # Fail safe to baseline context packing on cold scopes or policy rotation.
                incremental_pack = None
        result = self._assembly.assemble(effective_model, items, section_budgets)
        result = ContextAssembly(
            result.plan, result.selections, sizing, prefix, replay,
            prefix_observation, dedup, incremental_pack,
        )
        if not any(selection.emergency_overflow for selection in result.selections.values()):
            self._last_good.publish(result)
        return result

    def last_good(self) -> ContextAssembly | None:
        """Return an isolated complete assembly, if one has been published."""
        snapshot = self._last_good.get()
        return None if snapshot is None else snapshot.value

    @property
    def prefix_cache_telemetry(self) -> PrefixCacheTelemetry:
        """Return bounded hit/miss reasons for the stable prefix cache."""
        return self._prefix_cache.telemetry

    def prepare_overflow(
        self,
        candidate: _CandidateT,
        *,
        estimated_tokens: int,
        context_limit: int,
        reserved_output_tokens: int = 0,
        compact: Callable[[_CandidateT], _CandidateT | None],
    ) -> RecoveryResult[_CandidateT]:
        """Expose the bounded preflight recovery seam without provider logic."""
        policy = self._recovery or ContextOverflowRecovery(
            compact=compact, shrink=lambda value, _factor: None
        )
        return policy.prepare(
            candidate,
            estimated_tokens=estimated_tokens,
            context_limit=context_limit,
            reserved_output_tokens=reserved_output_tokens,
        )

    def recover_overflow(
        self,
        candidate: _CandidateT,
        *,
        fits: Callable[[_CandidateT], bool],
        compact: Callable[[_CandidateT], _CandidateT | None],
        shrink: Callable[[_CandidateT, float], _CandidateT | None],
        max_attempts: int = 3,
    ) -> RecoveryResult[_CandidateT]:
        """Run bounded overflow recovery and preserve its last-good fallback."""
        policy = self._recovery or ContextOverflowRecovery(
            compact=compact, shrink=shrink, max_attempts=max_attempts
        )
        result = policy.recover(candidate, overflow=True, fits=fits)
        return result


# Both names describe the same stable application boundary; the shorter alias
# keeps callers from coupling to the internal planning terminology.
ContextAssemblyFacade = ContextPlanningFacade


__all__ = [
    "ContextAssembly", "ContextAssemblyService", "ContextPlanningFacade",
    "ContextAssemblyFacade", "IncrementalPackerPort",
]
