"""Single source of truth for the payload keys each agent-lane action accepts."""

from __future__ import annotations

ACTION_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "spawn": frozenset(
        {
            "command_id",
            "task",
            "workspace_root",
            "lane_id",
            "title",
            "tier",
            "max_steps",
            "max_output_tokens",
            "max_wall_seconds",
        }
    ),
    "list": frozenset({"cursor", "limit", "newest_first"}),
    "reports": frozenset({"cursor", "limit"}),
    "ack": frozenset({"report_id", "command_id"}),
    "inspect": frozenset({"lane_id", "cursor", "limit"}),
    "retrieve_archive": frozenset({"lane_id", "archive_id"}),
    "send_message": frozenset({"lane_id", "command_id", "content"}),
    "wait": frozenset({"lane_id", "cursor", "limit", "timeout_seconds"}),
    "interrupt": frozenset({"lane_id", "command_id", "reason", "content"}),
    "resume": frozenset({"lane_id", "command_id", "reason", "content"}),
    "cancel": frozenset({"lane_id", "command_id", "reason", "content"}),
}
