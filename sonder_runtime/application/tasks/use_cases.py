"""Typed use cases for visible tasks and ordered checklists.

The legacy store commits every ``create`` and ``update`` independently.  The
service deliberately preserves that contract: checklist input is fully
validated before the first write, but a later repository failure leaves the
parent and any earlier children durable.  Tightening this to an atomic unit is
a separate schema/transaction migration, not a side effect of extraction.
"""
from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from ...domain.common.errors import InvalidInput, NotFound
from ...domain.task_ledger import TaskLedger, build_task_ledger
from ..ports.task_state import ChecklistEventPort, TaskRepository


def normalize_checklist_items(items_json) -> list[tuple[str, str]]:
    """Validate the complete checklist before any repository write occurs."""
    try:
        items = json.loads(items_json) if isinstance(items_json, str) else items_json
    except (json.JSONDecodeError, TypeError) as exc:
        raise InvalidInput(str(exc)) from exc
    if not isinstance(items, list) or not items:
        raise InvalidInput("items_json must be a non-empty JSON list")
    if len(items) > 20:
        raise InvalidInput("a checklist supports at most 20 items")
    normalized = []
    for item in items:
        if isinstance(item, dict):
            item_title = str(item.get("title", "")).strip()
            detail = str(item.get("detail", ""))
        else:
            item_title = str(item).strip()
            detail = ""
        if not item_title:
            raise InvalidInput("checklist item titles cannot be empty")
        normalized.append((item_title, detail))
    return normalized


@dataclass(frozen=True)
class TaskView:
    id: str
    title: str
    detail: str
    status: str
    priority: int
    project: str
    owner: str
    parent_id: str

    @classmethod
    def from_raw(cls, raw: dict) -> "TaskView":
        return cls(
            id=raw.get("id", ""), title=raw.get("title", ""),
            detail=raw.get("detail", ""), status=raw.get("status", "pending"),
            priority=raw.get("priority", 2), project=raw.get("project", ""),
            owner=raw.get("owner", ""), parent_id=raw.get("parent_id", ""),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "detail": self.detail,
            "status": self.status, "priority": self.priority,
            "project": self.project, "owner": self.owner,
            "parent_id": self.parent_id,
        }


@dataclass(frozen=True)
class TaskDetail:
    task: TaskView | None
    events: tuple[dict, ...]


@dataclass(frozen=True)
class ChecklistView:
    id: str
    title: str
    status: str
    project: str
    owner: str
    items: tuple[TaskView, ...]

    @property
    def summary(self) -> str:
        done = sum(1 for item in self.items if item.status == "done")
        return "%d/%d complete" % (done, len(self.items))

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "status": self.status,
            "project": self.project, "owner": self.owner,
            "items": [item.to_dict() for item in self.items],
            "summary": self.summary,
        }


class LedgerRevisionPort(Protocol):
    """Monotone committed revision notification port for task ledger mutations."""

    def on_ledger_revision(
        self,
        *,
        account_scope: str | None,
        goal_id: str,
        revision: int,
        ledger: TaskLedger,
    ) -> None: ...


_DEFAULT_OBS_EMITTER_LOCK = threading.Lock()
_DEFAULT_OBS_EMITTER: Callable[[Mapping[str, object]], object] | None = None


def set_default_task_schedule_emitter(
    emitter: Callable[[Mapping[str, object]], object] | None,
) -> None:
    """Register or clear the optional process-wide task schedule summary emitter."""
    global _DEFAULT_OBS_EMITTER
    with _DEFAULT_OBS_EMITTER_LOCK:
        _DEFAULT_OBS_EMITTER = emitter


def get_default_task_schedule_emitter() -> Callable[[Mapping[str, object]], object] | None:
    """Return the registered task schedule summary emitter, if any."""
    with _DEFAULT_OBS_EMITTER_LOCK:
        return _DEFAULT_OBS_EMITTER


class TaskService:
    def __init__(
        self,
        repository: TaskRepository,
        checklist_events: ChecklistEventPort,
        *,
        revision_port: LedgerRevisionPort | None = None,
        observatory_emit: Callable[[Mapping[str, object]], object] | None = None,
    ) -> None:
        self._repository = repository
        self._checklist_events = checklist_events
        self._revision_port = revision_port
        self._observatory_emit = observatory_emit
        self._rev_lock = threading.Lock()
        self._goal_locks: dict[tuple[str, str], threading.Lock] = {}
        self._revisions: dict[tuple[str, str], int] = {}

    def _emit_revision(self, *, account_scope: str | None, goal_id: str) -> None:
        if (self._revision_port is None and self._observatory_emit is None) or not goal_id:
            return
        key = (account_scope or "", goal_id)
        with self._rev_lock:
            goal_locks = getattr(self, "_goal_locks", None)
            if goal_locks is None:
                goal_locks = {}
                self._goal_locks = goal_locks
            goal_lock = goal_locks.get(key)
            if goal_lock is None:
                goal_lock = threading.Lock()
                goal_locks[key] = goal_lock
        with goal_lock:
            with self._rev_lock:
                rev = self._revisions.get(key, 0) + 1
                self._revisions[key] = rev
            try:
                ledger = self.task_ledger(goal_id, account_scope=account_scope)
            except (NotFound, InvalidInput):
                return
            obs_error: Exception | None = None
            if self._observatory_emit is not None:
                try:
                    self._observatory_emit(ledger.schedule_summary_v1())
                except Exception as exc:
                    obs_error = exc
            if self._revision_port is not None:
                self._revision_port.on_ledger_revision(
                    account_scope=account_scope,
                    goal_id=goal_id,
                    revision=rev,
                    ledger=ledger,
                )
            if obs_error is not None:
                raise obs_error

    @staticmethod
    def _scope_kwargs(account_scope: str | None) -> dict:
        """Keep legacy repository implementations callable in local-global mode."""
        return {"account_scope": account_scope} if account_scope is not None else {}

    def create_task(self, *, account_scope: str | None = None, **fields) -> TaskView:
        view = TaskView.from_raw(
            self._repository.create(**fields, **self._scope_kwargs(account_scope))
        )
        if view.parent_id:
            self._emit_revision(account_scope=account_scope, goal_id=view.parent_id)
        return view

    def list_tasks(self, *, account_scope: str | None = None, **filters) -> tuple[TaskView, ...]:
        return tuple(TaskView.from_raw(row) for row in self._repository.list(
            **filters, **self._scope_kwargs(account_scope)
        ))

    def latest_checklist(self, *, account_scope: str | None = None) -> ChecklistView | None:
        parent = self._repository.latest_checklist(**self._scope_kwargs(account_scope))
        if not parent:
            return None
        return self.checklist(parent["id"], account_scope=account_scope)

    def update_task(
        self, task_id: str, *, account_scope: str | None = None, **changes
    ) -> TaskView:
        view = TaskView.from_raw(self._repository.update(
            task_id, **changes, **self._scope_kwargs(account_scope)
        ))
        if view.parent_id:
            self._emit_revision(account_scope=account_scope, goal_id=view.parent_id)
        return view

    def show_task(
        self, task_id: str, *, include_events: bool = True,
        account_scope: str | None = None,
    ) -> TaskDetail:
        scope = self._scope_kwargs(account_scope)
        raw = self._repository.get(task_id, **scope)
        events = self._repository.events(task_id, limit=20, **scope) if include_events else []
        return TaskDetail(TaskView.from_raw(raw) if raw else None, tuple(events))

    def checklist(
        self, checklist_id: str, *, account_scope: str | None = None
    ) -> ChecklistView:
        scope = self._scope_kwargs(account_scope)
        parent = self._repository.get(checklist_id, **scope)
        if not parent:
            raise NotFound("no checklist '%s'" % checklist_id)
        items = tuple(
            TaskView.from_raw(row)
            for row in self._repository.children(parent["id"], **scope)
        )
        return ChecklistView(
            id=parent["id"], title=parent.get("title", ""),
            status=parent.get("status", "pending"),
            project=parent.get("project", ""), owner=parent.get("owner", ""),
            items=items,
        )

    def create_checklist(
        self, title: str, items_json, *, project: str = "",
        owner: str = "agent", priority: int = 1, account_scope: str | None = None,
    ) -> ChecklistView:
        normalized = normalize_checklist_items(items_json)
        scope = self._scope_kwargs(account_scope)
        parent = self._repository.create(
            title=title, detail="work checklist", status="in_progress",
            priority=priority, project=project, owner=owner, **scope,
        )
        for item_title, detail in normalized:
            self._repository.create(
                title=item_title, detail=detail, status="pending",
                priority=priority, project=project, owner=owner,
                parent_id=parent["id"], **scope,
            )
        self._emit_revision(account_scope=account_scope, goal_id=parent["id"])
        return self.checklist(parent["id"], **scope)

    def update_checklist(
        self, checklist_id: str, item: str, status: str, note: str = "",
        *, account_scope: str | None = None,
    ) -> ChecklistView:
        scope = self._scope_kwargs(account_scope)
        data = self.checklist(checklist_id, **scope)
        selected = None
        value = str(item or "").strip()
        if value.isdigit() and 1 <= int(value) <= len(data.items):
            selected = data.items[int(value) - 1]
        else:
            matches = [row for row in data.items if row.id.startswith(value)]
            if len(matches) == 1:
                selected = matches[0]
        if not selected:
            raise NotFound("no unique checklist item '%s'" % item)
        self._repository.update(
            selected.id, status=status, note=note or "checklist update", **scope
        )
        data = self.checklist(checklist_id, **scope)
        states = [row.status for row in data.items]
        parent_status = (
            "done" if states and all(state in ("done", "canceled") for state in states)
            else "blocked" if "blocked" in states else "in_progress"
        )
        self._repository.update(
            data.id, status=parent_status, note="checklist %s" % data.summary, **scope
        )
        self._emit_revision(account_scope=account_scope, goal_id=data.id)
        return self.checklist(checklist_id, **scope)

    def delete_task(self, task_id: str, *, account_scope: str | None = None) -> dict:
        scope = self._scope_kwargs(account_scope)
        existing = self._repository.get(task_id, **scope)
        parent_id = str(existing.get("parent_id", "")) if isinstance(existing, dict) else ""
        result = self._repository.delete(task_id, **scope)
        if parent_id:
            self._emit_revision(account_scope=account_scope, goal_id=parent_id)
        return result

    def add_dependency(
        self, task_id: str, depends_on: str, *, account_scope: str | None = None
    ) -> dict:
        result = self._repository.add_dependency(
            task_id, depends_on, **self._scope_kwargs(account_scope)
        )
        raw = self._repository.get(task_id, **self._scope_kwargs(account_scope))
        if isinstance(raw, dict) and raw.get("parent_id"):
            self._emit_revision(account_scope=account_scope, goal_id=str(raw["parent_id"]))
        return result

    def remove_dependency(
        self, task_id: str, depends_on: str, *, account_scope: str | None = None
    ) -> dict:
        result = self._repository.remove_dependency(
            task_id, depends_on, **self._scope_kwargs(account_scope)
        )
        raw = self._repository.get(task_id, **self._scope_kwargs(account_scope))
        if isinstance(raw, dict) and raw.get("parent_id"):
            self._emit_revision(account_scope=account_scope, goal_id=str(raw["parent_id"]))
        return result

    def task_dependencies(
        self, task_id: str, *, account_scope: str | None = None
    ) -> list[TaskView]:
        return [TaskView.from_raw(r) for r in self._repository.dependencies(
            task_id, **self._scope_kwargs(account_scope)
        )]

    def task_dependents(
        self, task_id: str, *, account_scope: str | None = None
    ) -> list[TaskView]:
        return [TaskView.from_raw(r) for r in self._repository.dependents(
            task_id, **self._scope_kwargs(account_scope)
        )]

    def task_progress(self, project: str = "", *, account_scope: str | None = None) -> dict:
        return self._repository.progress(
            project=project, **self._scope_kwargs(account_scope)
        )

    def task_ledger(
        self, goal_id: str, *, account_scope: str | None = None,
        replan_count: int = 0, last_replan_reason: str | None = None,
    ) -> TaskLedger:
        """Return a deterministic manager-visible projection of one checklist."""
        scope = self._scope_kwargs(account_scope)
        goal = self._repository.get(goal_id, **scope)
        if not goal:
            raise NotFound("no task ledger goal '%s'" % goal_id)
        tasks = self._repository.children(goal["id"], **scope)
        dependencies = {
            task["id"]: [row["id"] for row in self._repository.dependencies(task["id"], **scope)]
            for task in tasks
        }
        return build_task_ledger(
            goal["id"], tasks, dependencies,
            replan_count=replan_count, last_replan_reason=last_replan_reason,
        )

    def task_ledger_snapshot(
        self, goal_id: str, *, max_fanout: int = 8,
        account_scope: str | None = None,
        replan_count: int = 0, last_replan_reason: str | None = None,
        observatory_emit: Callable[[Mapping[str, object]], object] | None = None,
        include_critical_path: bool = False,
        project: str = "default",
        revision: int = 0,
    ) -> dict[str, object]:
        """Return a digest-bound ledger payload with dependency schedule details."""
        ledger = self.task_ledger(
            goal_id, account_scope=account_scope,
            replan_count=replan_count, last_replan_reason=last_replan_reason,
        )
        schedule = ledger.schedule_projection(max_fanout=max_fanout)
        summary = ledger.schedule_summary_v1(max_fanout=max_fanout)
        emitter = observatory_emit if observatory_emit is not None else self._observatory_emit
        if emitter is not None:
            emitter(summary)
        payload: dict[str, object] = {
            "ledger": ledger.to_dict(),
            "digest": ledger.digest(),
            "ready_items": schedule["ready_items"],
            "blocked_dependencies": schedule["blocked_dependencies"],
            "dependency_batches": schedule["dependency_batches"],
            "max_fanout": schedule["max_fanout"],
            "schedule_summary": summary,
        }
        if include_critical_path:
            payload["critical_path"] = self.task_ledger_critical_path(
                goal_id,
                account_scope=account_scope,
                project=project,
                revision=revision,
                max_fanout=max_fanout,
                replan_count=replan_count,
                last_replan_reason=last_replan_reason,
                ledger=ledger,
            )
        return payload

    def task_ledger_critical_path(
        self,
        goal_id: str,
        *,
        account_scope: str | None = None,
        project: str = "default",
        revision: int = 0,
        max_fanout: int = 8,
        replan_count: int = 0,
        last_replan_reason: str | None = None,
        ledger: TaskLedger | None = None,
    ) -> dict[str, object]:
        """Return an additive critical-path ranked view bound to ``(account, project, goal)``."""
        resolved_ledger = (
            ledger
            if ledger is not None
            else self.task_ledger(
                goal_id,
                account_scope=account_scope,
                replan_count=replan_count,
                last_replan_reason=last_replan_reason,
            )
        )
        account = str(account_scope or "local").strip() or "local"
        proj = str(project or "default").strip() or "default"
        return resolved_ledger.critical_path_projection(
            account=account,
            project=proj,
            revision=revision,
            max_fanout=max_fanout,
        )

    def plan_tasks(
        self,
        title: str,
        steps: list[str | dict],
        *,
        project: str = "",
        owner: str = "agent",
        priority: int = 2,
        sequential: bool = True,
        account_scope: str | None = None,
    ) -> ChecklistView:
        if not steps:
            raise InvalidInput("at least one step is required")
        if len(steps) > 30:
            raise InvalidInput("a plan supports at most 30 steps")
        scope = self._scope_kwargs(account_scope)
        parent = self._repository.create(
            title=title, detail="work plan", status="in_progress",
            priority=priority, project=project, owner=owner, **scope,
        )
        child_ids = []
        for step in steps:
            if isinstance(step, dict):
                step_title = str(step.get("title", "")).strip()
                detail = str(step.get("detail", ""))
            else:
                step_title = str(step).strip()
                detail = ""
            if not step_title:
                raise InvalidInput("plan step titles cannot be empty")
            child = self._repository.create(
                title=step_title, detail=detail, status="pending",
                priority=priority, project=project, owner=owner,
                parent_id=parent["id"], **scope,
            )
            child_ids.append(child["id"])
        if sequential and len(child_ids) > 1:
            for i in range(1, len(child_ids)):
                self._repository.add_dependency(child_ids[i], child_ids[i - 1], **scope)
        return self.checklist(parent["id"], **scope)

    def publish_checklist(self, checklist: ChecklistView) -> None:
        self._checklist_events.publish(checklist.to_dict())
