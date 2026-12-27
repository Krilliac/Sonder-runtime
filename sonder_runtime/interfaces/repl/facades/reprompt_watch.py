"""REPL argument parsers and renderers for ``/reprompt`` and ``/watch``."""
from __future__ import annotations

import json
import math
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sonder_runtime.application.observability.prediction_reprompt_status import (
    scrub_doctor_payload,
    scrub_doctor_text,
)

REPROMPT_USAGE = (
    "usage: /reprompt [json | --json | status [--details] | arm [--max <1-64>] [<objective>] | "
    "pause | resume | cancel | dag | set-dag <json> | clear-dag]"
)
WATCH_CI_REMEDIATION_HINT = (
    "hint: /watch ci --repo <owner/repo> --branch <branch> [--sha <hex>] [--timeout <sec>]"
)
WATCH_USAGE = (
    "usage: /watch [status | ci [--repo <owner/repo>] [--branch <branch>] [--sha <hex>] "
    "[--timeout <sec>] [--prompt <text>] | task <id> [--prompt <text>] | "
    "file <relpath> [--prompt <text>] | timer <sec> [--prompt <text>] | "
    "cancel <id|all> | --json]"
)


@dataclass(frozen=True)
class RepromptCommand:
    action: str  # "status" | "arm" | "pause" | "resume" | "cancel" | "dag" | "set_dag" | "clear_dag" | "json" | "usage"
    max_reprompts: int | None = None
    objective: str = ""
    dependencies: dict[str, list[str]] | None = None
    details: bool = False
    error: str = ""


@dataclass(frozen=True)
class WatchCommand:
    action: str  # "status" | "ci" | "task" | "file" | "timer" | "cancel" | "json" | "usage"
    repo: str = ""
    branch: str = ""
    head_sha: str = ""
    task_id: str = ""
    relpath: str = ""
    delay_seconds: float = 0.0
    timeout_seconds: float = 1800.0
    resume_prompt: str = ""
    watch_id: str = ""
    error: str = ""


def _split_tokens(raw: str) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    cleaned: list[str] = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
            cleaned.append(part[1:-1])
        else:
            cleaned.append(part)
    return cleaned


def _parse_float(raw: str) -> float | None:
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val):
        return None
    return val


def parse_reprompt_command(arg: str) -> RepromptCommand:
    """Parse ``/reprompt`` arguments deterministically."""
    tokens = _split_tokens(arg)
    if not tokens:
        return RepromptCommand(action="status")
    head = tokens[0].lower()
    if len(tokens) == 1 and head in ("status", "pause", "resume", "cancel", "dag"):
        return RepromptCommand(action=head)
    if len(tokens) == 1 and head == "clear-dag":
        return RepromptCommand(action="clear_dag")
    if len(tokens) == 2 and head == "status" and tokens[1].lower() == "--details":
        return RepromptCommand(action="status", details=True)
    if head == "set-dag":
        raw_text = str(arg or "").strip()
        payload_text = raw_text[len(tokens[0]) :].strip()
        if len(payload_text) > 64_000:
            return RepromptCommand(action="usage", error=REPROMPT_USAGE)
        try:
            parsed_deps = json.loads(payload_text)
        except (ValueError, RecursionError):
            return RepromptCommand(action="usage", error=REPROMPT_USAGE)
        if not isinstance(parsed_deps, dict):
            return RepromptCommand(action="usage", error=REPROMPT_USAGE)
        return RepromptCommand(action="set_dag", dependencies=parsed_deps)
    if len(tokens) == 1 and head in ("json", "--json"):
        return RepromptCommand(action="json")
    if head == "arm":
        idx = 1
        max_reprompts: int | None = None
        rest: list[str] = []
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--max":
                if idx + 1 >= len(tokens) or not tokens[idx + 1].isdigit():
                    return RepromptCommand(action="usage", error=REPROMPT_USAGE)
                parsed = int(tokens[idx + 1])
                if not (1 <= parsed <= 64):
                    return RepromptCommand(action="usage", error=REPROMPT_USAGE)
                max_reprompts = parsed
                idx += 2
                continue
            rest.append(tok)
            idx += 1
        return RepromptCommand(
            action="arm",
            max_reprompts=max_reprompts,
            objective=" ".join(rest).strip(),
        )
    return RepromptCommand(action="usage", error=REPROMPT_USAGE)


def _consume_prompt_tail(tokens: list[str], start: int) -> tuple[str, list[str]]:
    """Extract ``--prompt <remaining tokens until next known flag>``."""
    out_prompt: list[str] = []
    remaining: list[str] = []
    known_flags = {"--repo", "--branch", "--sha", "--timeout", "--prompt"}
    idx = start
    while idx < len(tokens):
        if tokens[idx] == "--prompt":
            idx += 1
            while idx < len(tokens) and tokens[idx] not in known_flags:
                out_prompt.append(tokens[idx])
                idx += 1
            continue
        remaining.append(tokens[idx])
        idx += 1
    return " ".join(out_prompt).strip(), remaining


def parse_watch_command(arg: str) -> WatchCommand:
    """Parse ``/watch`` arguments deterministically."""
    tokens = _split_tokens(arg)
    if not tokens:
        return WatchCommand(action="status")
    head = tokens[0].lower()
    if len(tokens) == 1 and head == "status":
        return WatchCommand(action="status")
    if len(tokens) == 1 and head == "--json":
        return WatchCommand(action="json")
    if head == "cancel" and len(tokens) == 2:
        return WatchCommand(action="cancel", watch_id=tokens[1].strip())
    if head == "ci":
        resume_prompt, rest = _consume_prompt_tail(tokens, 1)
        repo = ""
        branch = ""
        head_sha = ""
        timeout_seconds = 1800.0
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--repo" and idx + 1 < len(rest):
                repo = rest[idx + 1]
                idx += 2
            elif tok == "--branch" and idx + 1 < len(rest):
                branch = rest[idx + 1]
                idx += 2
            elif tok == "--sha" and idx + 1 < len(rest):
                head_sha = rest[idx + 1]
                idx += 2
            elif tok == "--timeout" and idx + 1 < len(rest):
                parsed = _parse_float(rest[idx + 1])
                if parsed is None or parsed <= 0.0:
                    return WatchCommand(action="usage", error=WATCH_USAGE)
                timeout_seconds = parsed
                idx += 2
            else:
                return WatchCommand(action="usage", error=WATCH_USAGE)
        return WatchCommand(
            action="ci",
            repo=repo,
            branch=branch,
            head_sha=head_sha,
            timeout_seconds=timeout_seconds,
            resume_prompt=resume_prompt,
        )
    if head == "task" and len(tokens) >= 2:
        resume_prompt, rest = _consume_prompt_tail(tokens, 2)
        if rest:
            return WatchCommand(action="usage", error=WATCH_USAGE)
        return WatchCommand(action="task", task_id=tokens[1], resume_prompt=resume_prompt)
    if head == "file" and len(tokens) >= 2:
        resume_prompt, rest = _consume_prompt_tail(tokens, 2)
        if rest:
            return WatchCommand(action="usage", error=WATCH_USAGE)
        return WatchCommand(action="file", relpath=tokens[1], resume_prompt=resume_prompt)
    if head == "timer" and len(tokens) >= 2:
        delay = _parse_float(tokens[1])
        if delay is None or delay <= 0.0:
            return WatchCommand(action="usage", error=WATCH_USAGE)
        resume_prompt, rest = _consume_prompt_tail(tokens, 2)
        if rest:
            return WatchCommand(action="usage", error=WATCH_USAGE)
        return WatchCommand(action="timer", delay_seconds=delay, resume_prompt=resume_prompt)
    return WatchCommand(action="usage", error=WATCH_USAGE)


def render_reprompt_status(status: Mapping[str, object], *, as_json: bool = False) -> str:
    if as_json:
        safe_payload = scrub_doctor_payload(dict(status))
        return json.dumps(safe_payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    state = "paused" if status.get("paused") else ("armed" if status.get("armed") else "disarmed")
    line = (
        f"reprompt: {state} (mode={scrub_doctor_text(str(status.get('mode')))}, "
        f"count={status.get('reprompt_count')}/{status.get('max_reprompts')}, "
        f"elapsed={status.get('elapsed_seconds')}s/{status.get('max_wall_seconds')}s)"
    )
    parts = [line]
    objective = scrub_doctor_text(str(status.get("objective") or "").strip())
    if objective:
        parts.append(f"  objective: {objective}")
    halt = scrub_doctor_text(str(status.get("halt_reason") or "").strip())
    if halt:
        parts.append(f"  halt_reason: {halt}")
    planner = status.get("planner")
    if isinstance(planner, Mapping):
        backend = scrub_doctor_text(str(planner.get("planner_backend") or "p4_conformal_ctw"))
        action = scrub_doctor_text(str(planner.get("action") or "none"))
        frontier = scrub_doctor_text(str(planner.get("frontier") or "none"))
        regime = scrub_doctor_text(str(planner.get("regime") or "green"))
        hint = planner.get("prefetch_hint")
        hint_label = scrub_doctor_text(hint) if isinstance(hint, str) and hint else "none"
        parts.append(
            f"  planner: {backend} action={action} frontier={frontier} "
            f"regime={regime} prefetch={hint_label}"
        )
    details = status.get("details")
    if isinstance(details, Mapping):
        flake_prob = details.get("last_flake_probability")
        flake_str = f"{float(flake_prob):.3f}" if isinstance(flake_prob, (int, float)) and not isinstance(flake_prob, bool) else "n/a"
        next_due = details.get("next_timer_due_seconds")
        due_str = f"{next_due}s" if isinstance(next_due, (int, float)) and not isinstance(next_due, bool) else "none"
        ready_nodes = details.get("dag_ready")
        ready_label = (
            ",".join(scrub_doctor_text(str(x)) for x in ready_nodes[:6])
            if isinstance(ready_nodes, Sequence) and not isinstance(ready_nodes, (str, bytes)) and ready_nodes
            else "none"
        )
        parts.append(
            f"  details: reason={scrub_doctor_text(str(details.get('wait_reason', 'idle')))} "
            f"watches={details.get('active_watches', 0)} "
            f"(auto={details.get('auto_watches', 0)}) "
            f"wakeups={details.get('pending_wakeups', 0)} "
            f"next_timer={due_str} flake_p={flake_str}"
        )
        parts.append(
            f"  dag: ready={details.get('dag_ready_count', 0)} [{ready_label}] "
            f"blocked={details.get('dag_blocked_count', 0)}"
        )
    return "\n".join(scrub_doctor_text(line) for line in parts)


def parse_github_repo_from_remote(remote_url: str) -> str:
    """Extract allowlisted ``owner/repo`` from SSH or HTTPS GitHub URL without userinfo."""
    raw = str(remote_url or "").strip()
    if not raw or len(raw) > 512:
        return ""
    path_part = ""
    if raw.startswith("git@github.com:"):
        path_part = raw[len("git@github.com:") :]
    elif raw.startswith("https://github.com/"):
        path_part = raw[len("https://github.com/") :]
    elif raw.startswith("ssh://git@github.com/"):
        path_part = raw[len("ssh://git@github.com/") :]
    else:
        return ""
    path_part = path_part.split("?", 1)[0].split("#", 1)[0].strip().strip("/")
    if path_part.endswith(".git"):
        path_part = path_part[:-4]
    parts = path_part.split("/")
    if len(parts) != 2:
        return ""
    owner, repo = parts
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    if (
        not owner
        or not repo
        or owner.strip(allowed)
        or repo.strip(allowed)
        or ".." in owner
        or ".." in repo
    ):
        return ""
    return f"{owner}/{repo}"


def render_watch_status(watches: Sequence[Mapping[str, object]], *, as_json: bool = False) -> str:
    if as_json:
        safe_payload = scrub_doctor_payload({"watches": [dict(w) for w in watches]})
        return json.dumps(safe_payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    if not watches:
        return "watches: none active"
    lines = [f"watches ({len(watches)} active):"]
    for item in watches:
        wid = scrub_doctor_text(str(item.get("watch_id") or ""))
        raw_kind = str(item.get("kind") or "")
        kind = scrub_doctor_text(raw_kind)
        detail = ""
        if raw_kind == "ci":
            detail = f"{item.get('repo')}@{item.get('branch')}"
        elif raw_kind == "task":
            detail = str(item.get("task_id") or "")
        elif raw_kind == "file":
            detail = str(item.get("relpath") or "")
        elif raw_kind == "timer":
            detail = f"{item.get('delay_seconds')}s"
        lines.append(f"  [{wid}] {kind}: {scrub_doctor_text(detail)}")
    return "\n".join(scrub_doctor_text(line) for line in lines)


__all__ = [
    "REPROMPT_USAGE",
    "WATCH_CI_REMEDIATION_HINT",
    "WATCH_USAGE",
    "RepromptCommand",
    "WatchCommand",
    "parse_github_repo_from_remote",
    "parse_reprompt_command",
    "parse_watch_command",
    "render_reprompt_status",
    "render_watch_status",
]
