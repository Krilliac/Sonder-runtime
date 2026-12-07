"""Authoritative, bounded producers for live agent prefix context."""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .context_manifests import ContextRecord
from .instruction_discovery.registry import (
    InstructionDiscoveryError,
    InstructionRegistry,
    InstructionSource,
)
from .skill_discovery.registry import (
    ProgressiveSkillRegistry,
    SkillSource,
    SkillSummary,
)

MAX_SKILLS = 128
MAX_CATALOG_BYTES = 128 * 1024
MAX_SKILL_BYTES = 64 * 1024

_ACTIVE_LIVE_CONTEXT: ContextVar[LiveAgentContextProducer | None] = ContextVar(
    "sonder_active_live_context", default=None,
)


def current_live_context() -> LiveAgentContextProducer | None:
    """Return the lane-bound ``LiveAgentContextProducer``, if one is active."""
    return _ACTIVE_LIVE_CONTEXT.get()


@contextmanager
def bound_live_context(
    producer: LiveAgentContextProducer | None,
) -> Iterator[LiveAgentContextProducer | None]:
    """Bind ``producer`` for in-process tool execution within a lane turn."""
    token = _ACTIVE_LIVE_CONTEXT.set(producer)
    try:
        yield producer
    finally:
        _ACTIVE_LIVE_CONTEXT.reset(token)


@dataclass(frozen=True)
class LiveContextResult:
    """One complete or explicitly incomplete producer snapshot."""

    workspace_root: Path
    records: tuple[ContextRecord, ...]
    complete: bool
    reason: str = "complete"
    digest: str = ""


class LiveAgentContextProducer:
    """Discover trusted-in-scope rules and skill metadata for one lane.

    The caller supplies only explicitly configured roots.  Bundled, global,
    project, then configured sources have increasing precedence.  A failed
    refresh can reuse the last complete snapshot for the same workspace, but
    the result remains observable through ``reason``.
    """

    def __init__(
        self,
        *,
        instruction_roots: Mapping[str, Sequence[Path | str]] | None = None,
        skill_roots: Mapping[str, Sequence[Path | str]] | None = None,
        max_skills: int = MAX_SKILLS,
        max_catalog_bytes: int = MAX_CATALOG_BYTES,
        max_skill_bytes: int = MAX_SKILL_BYTES,
        allow_project_skill_override: bool = False,
    ) -> None:
        if not 1 <= max_skills <= MAX_SKILLS:
            raise ValueError("max_skills is out of bounds")
        if not 1 <= max_catalog_bytes <= MAX_CATALOG_BYTES:
            raise ValueError("max_catalog_bytes is out of bounds")
        if type(max_skill_bytes) is not int or not 1 <= max_skill_bytes <= MAX_SKILL_BYTES:
            raise ValueError("max_skill_bytes is out of bounds")
        if type(allow_project_skill_override) is not bool:
            raise ValueError("allow_project_skill_override must be a boolean")
        self._instruction_roots = self._normalize(instruction_roots or {})
        self._skill_roots = self._normalize(skill_roots or {})
        self._max_skills = max_skills
        self._max_catalog_bytes = max_catalog_bytes
        self._max_skill_bytes = max_skill_bytes
        self._allow_project_skill_override = allow_project_skill_override
        self._last_good: dict[Path, LiveContextResult] = {}

    @classmethod
    def from_config(cls, config, **kwargs) -> "LiveAgentContextProducer":
        """Build roots from the host's validated typed configuration."""
        context = getattr(config, "context", None)
        if context is None:
            return cls(**kwargs)
        return cls(
            instruction_roots={
                "bundled": context.instruction_bundled_roots,
                "global": context.instruction_global_roots,
                "configured": context.instruction_configured_roots,
            },
            skill_roots={
                "bundled": context.skill_bundled_roots,
                "global": context.skill_global_roots,
                "configured": context.skill_configured_roots,
            },
            **kwargs,
        )

    @staticmethod
    def _normalize(values: Mapping[str, Sequence[Path | str]]) -> dict[str, tuple[Path, ...]]:
        if set(values) - {"bundled", "global", "configured"}:
            raise ValueError("unsupported live context source")
        normalized = {}
        for kind, roots in values.items():
            result = []
            for raw in roots:
                path = Path(raw)
                if not path.is_absolute() or path.is_symlink():
                    raise ValueError("live context roots must be absolute non-link paths")
                result.append(path.resolve(strict=False))
            normalized[str(kind)] = tuple(result)
        return normalized

    @staticmethod
    def _sources(values: Mapping[str, tuple[Path, ...]], project: Path):
        sources = [
            InstructionSource(kind, root)
            for kind in ("bundled", "global")
            for root in values.get(kind, ())
        ]
        sources.append(InstructionSource("project", project))
        sources.extend(
            InstructionSource("configured", root)
            for root in values.get("configured", ())
        )
        return sources

    @staticmethod
    def _skill_sources(
        values: Mapping[str, tuple[Path, ...]],
        project: Path,
        *,
        allow_project_override: bool = False,
    ):
        bundled_and_global = [
            SkillSource(kind, root)
            for kind in ("bundled", "global")
            for root in values.get(kind, ())
        ]
        project_source = [SkillSource("project", project)]
        configured = [
            SkillSource("configured", root)
            for root in values.get("configured", ())
        ]
        if allow_project_override:
            return [*bundled_and_global, *project_source, *configured]
        return [*project_source, *bundled_and_global, *configured]

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        return path == root or root in path.parents

    @staticmethod
    def _is_redirected(path: Path) -> bool:
        is_junction = getattr(path, "is_junction", None)
        return path.is_symlink() or bool(callable(is_junction) and is_junction())

    def _check_redirected_skill_entries(self, source_root: Path) -> None:
        for entry in source_root.iterdir():
            if self._is_redirected(entry):
                try:
                    has_skill = (entry / "SKILL.md").exists()
                except OSError:
                    has_skill = False
                if has_skill:
                    raise ValueError("skill catalog contains an untrusted path")
            elif entry.is_dir() and self._is_redirected(entry / "SKILL.md"):
                raise ValueError("skill catalog contains an untrusted path")

    def _validate_skill_summaries(
        self, summaries: Sequence[SkillSummary], root: Path, *, strict: bool = True
    ) -> None:
        if len(summaries) > self._max_skills:
            raise ValueError("skill catalog exceeds entry limit")
        if not strict:
            # The default-on prefix path keeps the checks it always had.
            if any(
                summary.path.is_symlink()
                or (summary.source == "project" and not self._inside(summary.path.resolve(), root))
                for summary in summaries
            ):
                raise ValueError("skill catalog contains an untrusted path")
            return
        for summary in summaries:
            if self._is_redirected(summary.path) or self._is_redirected(summary.path.parent):
                raise ValueError("skill catalog contains an untrusted path")
            resolved = summary.path.resolve()
            if summary.source == "project":
                if not self._inside(resolved, root):
                    raise ValueError("skill catalog contains an untrusted path")
            else:
                allowed = self._skill_roots.get(summary.source, ())
                if not any(self._inside(resolved, sr.resolve()) for sr in allowed):
                    raise ValueError("skill catalog contains an untrusted path")

    def _discover_scoped_skills(
        self, workspace_root: Path | str, *, strict: bool = True
    ) -> tuple[Path, ProgressiveSkillRegistry, tuple[SkillSummary, ...]]:
        supplied_root = Path(workspace_root)
        # Resolve only after checking the caller's path.  Checking the
        # resolved path would hide a symlink or Windows junction at the
        # workspace boundary.
        redirected = self._is_redirected(supplied_root)
        root = supplied_root.resolve()
        if redirected or not root.is_dir():
            raise ValueError("workspace scope is unavailable")
        for roots in (*self._instruction_roots.values(), *self._skill_roots.values()):
            for source_root in roots:
                if not source_root.is_dir() or self._is_redirected(source_root):
                    raise ValueError("configured context source is unavailable")
        skill_sources = self._skill_sources(
            self._skill_roots,
            root,
            allow_project_override=self._allow_project_skill_override,
        )
        if strict:
            for source in skill_sources:
                if source.root.is_dir():
                    self._check_redirected_skill_entries(source.root)
        skills = ProgressiveSkillRegistry(
            skill_sources,
            max_entries=self._max_skills,
            require_complete=True,
        )
        summaries = skills.discover()
        self._validate_skill_summaries(summaries, root, strict=strict)
        return root, skills, summaries

    def read_skill(
        self,
        workspace_root: Path | str,
        name: str,
        *,
        max_bytes: int | None = None,
    ) -> str:
        """Load bounded ``SKILL.md`` content for one discovered skill in scope."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("skill name must be a non-empty string")
        skill_name = name.strip()
        limit = self._max_skill_bytes if max_bytes is None else max_bytes
        if type(limit) is not int or not 1 <= limit <= self._max_skill_bytes:
            raise ValueError("max_bytes is out of bounds")
        root, skills, summaries = self._discover_scoped_skills(workspace_root)
        selected = next((item for item in summaries if item.name == skill_name), None)
        if selected is None:
            raise KeyError(f"unknown skill: {skill_name}")
        return skills.skill(skill_name, max_bytes=limit)

    def refresh(self, workspace_root: Path | str) -> LiveContextResult:
        supplied_root = Path(workspace_root)
        redirected = self._is_redirected(supplied_root)
        root = supplied_root.resolve()
        previous = self._last_good.get(root)
        try:
            if redirected or not root.is_dir():
                raise ValueError("workspace scope is unavailable")
            _, _, summaries = self._discover_scoped_skills(supplied_root, strict=False)
            instruction = InstructionRegistry(
                self._sources(self._instruction_roots, root)
            )
            rule_records = instruction.records()
            skill_lines = tuple(
                f"{item.name}: {item.description} [{item.source}]"
                for item in summaries
            )
            skill_text = "\n".join(skill_lines)
            if len(skill_text.encode("utf-8")) > self._max_catalog_bytes:
                raise ValueError("skill catalog exceeds byte limit")
            records = tuple(
                ContextRecord(
                    f"rule:{record.name}", "project_rules", record.content,
                    f"project-rule:{record.source}", ordinal=index, stable=True,
                )
                for index, record in enumerate(rule_records)
            )
            if not records:
                records = (ContextRecord(
                    "project-rules-empty", "project_rules",
                    "No project-specific rules are configured.",
                    "scoped-project-rules", ordinal=0, stable=True,
                ),)
            records += (ContextRecord(
                "skill-catalog", "skill_catalog",
                skill_text or "No project skills are configured.",
                "scoped-skill-catalog", ordinal=len(records), stable=True,
            ),)
            digest = sha256(
                "\n".join(record.content for record in records).encode("utf-8")
            ).hexdigest()
            result = LiveContextResult(root, records, True, "complete", digest)
            self._last_good[root] = result
            return result
        except (InstructionDiscoveryError, OSError, UnicodeError, ValueError) as exc:
            if previous is not None:
                return LiveContextResult(
                    root, previous.records, False,
                    "last_good:" + type(exc).__name__, previous.digest,
                )
            return LiveContextResult(root, (), False, type(exc).__name__, "")


__all__ = [
    "MAX_SKILL_BYTES",
    "LiveAgentContextProducer",
    "LiveContextResult",
    "bound_live_context",
    "current_live_context",
]
