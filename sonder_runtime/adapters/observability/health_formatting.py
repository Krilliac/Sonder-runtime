"""Human-readable formatting policies for runtime health snapshots."""
from __future__ import annotations

from typing import Any


def format_context_health(data: dict[str, Any]) -> str:
    """Render a context-health snapshot without owning its data collection."""
    title = data.get("title")
    title_suffix = f" ({title})" if title else ""
    summarized_through = data.get("summarized_through")
    through_suffix = f" through {summarized_through}" if summarized_through else ""
    lines = [
        "sonder context health",
        f"  status: {data.get('status', 'unknown')}",
        f"  session: {data.get('session', 'none')}{title_suffix}",
        (
            f"  context {data.get('context_bar', '')} "
            f"{data.get('context_percent', 0)}%  "
            f"~{data.get('estimated_tokens', 0)}/{data.get('context_limit', 0)} tokens"
        ),
        (
            f"  native  ~{data.get('native_context_limit', 0)} token Ollama num_ctx "
            f"({data.get('context_mode', 'native')} mode)"
        ),
        (
            f"  live    {data.get('turn_bar', '')} "
            f"{data.get('live_turns', 0)}/{data.get('max_live_turns', 0)} "
            f"turns in active prompt ({data.get('total_turns', 0)} total)"
        ),
        (
            f"  memory  {data.get('memory_bar', '')} "
            f"{data.get('lessons', 0)} lessons, {data.get('facts', 0)} facts, "
            f"{data.get('preferences', 0)} prefs, "
            f"{data.get('interactions', 0)} interactions, "
            f"{data.get('outcomes', 0)} outcomes"
        ),
        (
            f"  summary: {data.get('summary_chars', 0)} chars, "
            f"~{data.get('summary_tokens', 0)} tokens{through_suffix}"
        ),
        f"  db: {data.get('db_path', '')}",
    ]
    prefix_cache = data.get("prefix_cache")
    if isinstance(prefix_cache, dict):
        last_reason = prefix_cache.get("last_reason") or "none"
        lines.append(
            f"  prefix_cache: {prefix_cache.get('hits', 0)} hit(s), "
            f"{prefix_cache.get('misses', 0)} miss(es), "
            f"{prefix_cache.get('writes', 0)} write(s) (last={last_reason})"
        )
    return "\n".join(lines)


__all__ = ["format_context_health"]
