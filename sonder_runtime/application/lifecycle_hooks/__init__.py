"""Bounded lifecycle hook registration and dispatch."""

from .registry import (
    HookDispatchResult,
    HookFailure,
    HookRegistrationError,
    LifecycleHookRegistry,
)
from .reprompt_file_guard import (
    FileIdentity,
    FileObservation,
    WorkspaceRoot,
    probe_confined_file,
    verify_workspace_root,
)
from .reprompt_journal import (
    MAX_JOURNAL_BYTES,
    JournalError,
    JournalWriteError,
    RePromptJournal,
)
from .reprompt_service import RePromptWakeupService
from .task_reprompt_hooks import (
    ActionableNextView,
    TaskRePromptHookBridge,
    format_actionable_next_panel,
)

__all__ = [
    "ActionableNextView",
    "MAX_JOURNAL_BYTES",
    "FileIdentity",
    "FileObservation",
    "HookDispatchResult",
    "HookFailure",
    "HookRegistrationError",
    "JournalError",
    "JournalWriteError",
    "LifecycleHookRegistry",
    "RePromptJournal",
    "RePromptWakeupService",
    "TaskRePromptHookBridge",
    "WorkspaceRoot",
    "format_actionable_next_panel",
    "probe_confined_file",
    "verify_workspace_root",
]
