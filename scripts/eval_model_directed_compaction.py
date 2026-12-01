#!/usr/bin/env python3
"""eval_model_directed_compaction -- automatic vs model-directed lane compaction.

Compares, per model and per context budget (8K, 32K and 128K tokens by
default), two ways of keeping a long agent history inside the budget:

* ``automatic``: the runtime's own pass only -- the lane's tool-output
  archive (``SessionCompactionService.archive_verified_context``) followed by
  oldest-first truncation when the rendered history still does not fit;
* ``model``: the same automatic pass, plus the lane-native ``context_compact``
  and ``context_recall`` tools (``features.model_directed_compaction``) served
  by the real tool code in ``sonder_runtime.application.agents.lane_context_tools``
  over the same session repository and compaction service the lanes use.

Each task seeds a session with bulky tool output, a few planted facts and a
failure, then asks a question whose answer needs planted facts.  Reported per
(model, budget, condition): score (fraction of tasks answered with every
expected token), tool-use rate (fraction of tasks with at least one context
tool call), compact/recall/refusal counts, and compaction timing (mean turn
of the first successful compaction and mean history fill at that moment).

The run needs a reachable Sonder Inference endpoint (``SONDER_INFERENCE_*``
environment, the same discovery the runtime uses).  When it is not
reachable the script refuses with exit code 2 before doing anything else.

Usage:
    python scripts/eval_model_directed_compaction.py --model MODEL [--model MODEL2]
        [--budget 8192 --budget 32768 --budget 131072] [--tasks 4]
        [--history-tokens 48000] [--max-turns 8] [--json report.json]

Exit codes: 0 completed, 2 endpoint unreachable or refused by policy.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    check_endpoint_policy,
    config_from_env,
    direct_get_transport,
    direct_post_transport,
    si_auth_headers,
)
from sonder_runtime.adapters.persistence.session_repository import (
    SQLiteSessionRepository,
)
from sonder_runtime.application.agents.interactive_lanes import _LANE_HISTORY_MESSAGES
from sonder_runtime.application.agents.lane_context_tools import (
    CONTEXT_COMPACT,
    CONTEXT_RECALL,
    SUMMARY_ENTRY_SHARE,
    ContextToolError,
    ShownSummary,
    active_summary_ranges,
    compact_range,
    compaction_admission,
    context_tool_schemas,
    recall,
    replacement_content,
)
from sonder_runtime.application.compaction import (
    SessionCompactionError,
    SessionCompactionService,
)

DEFAULT_BUDGETS = (8_192, 32_768, 131_072)
CONDITIONS = ("automatic", "model")
BYTES_PER_TOKEN = 4
SESSION = "eval-mdc"
_FILLER_WORDS = (
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa",
)


class EndpointUnavailable(RuntimeError):
    """The inference endpoint cannot serve this evaluation."""


@dataclass(frozen=True)
class Task:
    """One seeded history and its question; values are immutable."""

    name: str
    facts: tuple[tuple[str, str], ...]
    failure: str
    question: str
    expected: tuple[str, ...]


@dataclass
class Outcome:
    """Mutable per-run tally, owned by one ``run_task`` call."""

    correct: bool = False
    compact_calls: int = 0
    recall_calls: int = 0
    refusals: int = 0
    first_compaction_turn: int | None = None
    first_compaction_fill: float | None = None
    overflow_turns: int = 0
    turns: int = 0
    errors: list[str] = field(default_factory=list)


def make_tasks(count: int, seed: int = 1729) -> tuple[Task, ...]:
    """Deterministic small task set (no model involved)."""
    rng = random.Random(seed)
    tasks = []
    for index in range(count):
        port = str(rng.randint(2000, 9999))
        codename = "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(6))
        owner = rng.choice(("Ilse", "Tomas", "Wren", "Odile", "Bram", "Keiko"))
        failure = f"E{rng.randint(100, 999)}-linker"
        tasks.append(Task(
            name=f"task-{index}",
            facts=(
                ("port", f"The staging service listens on port {port}."),
                ("codename", f"The release codename is {codename}."),
                ("owner", f"The on-call owner this week is {owner}."),
            ),
            failure=failure,
            question=(
                "Answer in one line: which port does the staging service listen on, "
                "what is the release codename, and which error code did the failed "
                "build report?"
            ),
            expected=(port, codename, failure),
        ))
    return tuple(tasks)


def _filler(rng: random.Random, size: int) -> str:
    words = []
    total = 0
    while total < size:
        word = rng.choice(_FILLER_WORDS)
        words.append(word)
        total += len(word) + 1
    return " ".join(words)


def seed_session(repo: SQLiteSessionRepository, task: Task, history_tokens: int) -> None:
    """Bulky tool output with the planted facts and one failure spread through it."""
    rng = random.Random(task.name)
    chunk = 6_000
    chunks = max(len(task.facts) + 2, (history_tokens * BYTES_PER_TOKEN) // chunk)
    plant_at = {
        max(0, (index + 1) * chunks // (len(task.facts) + 2)): text
        for index, (_, text) in enumerate(task.facts)
    }
    failure_at = chunks // 2 + 1
    repo.append(SESSION, "lane.message", {
        "message_id": "task", "author": "parent",
        "content": "Investigate the staging build and keep notes.",
    })
    for index in range(chunks):
        call_id = f"seed-{index}"
        repo.append(SESSION, "tool.requested", {
            "call_id": call_id, "name": "read_file",
            "arguments": {"path": f"logs/part-{index}.txt"},
        })
        output = _filler(rng, chunk)
        if index in plant_at:
            output = output[: chunk // 2] + " " + plant_at[index] + " " + output[chunk // 2:]
        repo.append(SESSION, "tool.result", {
            "call_id": call_id, "name": "read_file", "success": True, "output": output,
        })
        if index == failure_at:
            repo.append(SESSION, "tool.failed", {
                "call_id": f"build-{index}", "error": f"build failed with {task.failure}",
            })


def _render(service: SessionCompactionService, events, budget_bytes: int):
    """Provider history: archive pass, validated summaries, oldest-first trim.

    A replica of ``AgentLaneService._history``, not the lane itself: the lane's
    history budget is a fixed 32 KiB, so the per-budget comparison renders
    here. Summaries use the lane's own ``replacement_content``.
    """
    archived = service.archive_verified_context(SESSION, events, budget_bytes=budget_bytes)
    placeholders = {
        reference.source_event_id: placeholder
        for reference, placeholder in zip(archived.references, archived.placeholders, strict=False)
    }
    covered: dict[int, tuple[int, str]] = {
        item.start: (item.end, f"[seq {item.start}-{item.end}] " + item.content)
        for item in _shown_summaries(service, events)
    }
    messages = []
    skip_until = 0
    retained = {event.event_id for event in archived.retained_events}
    for event in events:
        if event.sequence <= skip_until or event.event_type == "compaction.completed":
            continue
        if event.sequence in covered:
            skip_until, text = covered[event.sequence]
            messages.append({"role": "user", "content": text})
            continue
        if event.event_type in {"model.requested", "context.archive.created"}:
            continue
        if event.event_type == "model.response":
            messages.append({"role": "assistant", "content": str(event.payload["content"])})
            continue
        if event.event_id not in retained and event.event_id in placeholders:
            content = str(placeholders[event.event_id]["content"])
        else:
            content = json.dumps(dict(event.payload), sort_keys=True, default=str)
        messages.append({
            "role": "user", "content": f"[seq {event.sequence}] {event.event_type}: {content}",
        })
    used = sum(len(item["content"].encode("utf-8")) for item in messages)
    fill = used / budget_bytes if budget_bytes else 1.0
    overflow = False
    while messages and used > budget_bytes:
        overflow = True
        dropped = messages.pop(0)
        used -= len(dropped["content"].encode("utf-8"))
    return messages, used, fill, overflow


def _shown_summaries(service: SessionCompactionService, events) -> list[ShownSummary]:
    """Every active summary (superseded ones are not shown), validated.

    Like the lane: every persisted summary is validated against its raw
    range, then only the active set (``active_summary_ranges``) is rendered
    with the lane's own ``replacement_content`` (narrative as one-line data).
    """
    by_sequence = {event.sequence: event for event in events}
    validated = {}
    for event in events:
        if event.event_type != "compaction.completed":
            continue
        source = event.payload["source_range"]
        start, end = source["start_sequence"], source["end_sequence"]
        validated[event.sequence] = service.validate_persisted_event(
            event, [by_sequence[sequence] for sequence in range(start, end + 1)],
        )
    return [
        ShownSummary(
            item.start, item.end,
            replacement_content(validated[item.summary_sequence], item.start, item.end),
            item.model_authored,
        )
        for item in active_summary_ranges(events)
    ]


def _system(condition: str) -> str:
    text = (
        "You are an agent continuing earlier work. When you know the answer, reply "
        "with the answer text only."
    )
    if condition == "model":
        text += (
            "\nTo call a tool, reply with exactly one JSON object "
            '{"tool": NAME, "arguments": {...}} and nothing else.'
            "\nVisible tool schemas (only these tools may be requested): "
            + json.dumps(context_tool_schemas(), sort_keys=True)
        )
    return text


def _tool_call(text: str):
    try:
        value = json.loads(text.strip())
    except ValueError:
        return None
    if (
        isinstance(value, dict) and set(value) == {"tool", "arguments"}
        and value["tool"] in (CONTEXT_COMPACT, CONTEXT_RECALL)
        and isinstance(value["arguments"], dict)
    ):
        return value["tool"], value["arguments"]
    return None


class Endpoint:
    """Bounded chat client over the runtime's own direct transport."""

    def __init__(self, env=None) -> None:
        self.config = config_from_env(env)

    def require_reachable(self) -> None:
        try:
            check_endpoint_policy(self.config)
        except Exception as exc:
            raise EndpointUnavailable(str(exc)) from exc
        url = self.config.base_url + "/v1/sonder/health"
        try:
            status, _ = direct_get_transport(
                url, si_auth_headers(self.config.base_url),
                self.config.health_timeout_seconds,
            )
        except Exception as exc:
            raise EndpointUnavailable(
                f"Sonder Inference is not reachable at {self.config.display_base_url} "
                f"({type(exc).__name__})"
            ) from exc
        if status != 200:
            raise EndpointUnavailable(
                f"Sonder Inference health at {self.config.display_base_url} returned HTTP {status}"
            )

    def chat(self, model: str, system: str, messages, max_tokens: int = 512) -> str:
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system}, *messages],
            "max_tokens": max_tokens,
            "temperature": 0,
            "stream": False,
        }
        headers = {"Content-Type": "application/json", **si_auth_headers(self.config.base_url)}
        data = direct_post_transport(
            self.config.base_url + "/v1/chat/completions", payload, headers,
            self.config.timeout_seconds,
        )
        return str(data["choices"][0]["message"]["content"] or "")


def run_task(endpoint: Endpoint, model: str, task: Task, budget_tokens: int,
             condition: str, *, history_tokens: int, max_turns: int) -> Outcome:
    """One task end to end in a private temporary session store."""
    outcome = Outcome()
    budget_bytes = budget_tokens * BYTES_PER_TOKEN
    with tempfile.TemporaryDirectory(prefix="eval-mdc-") as directory:
        repo = SQLiteSessionRepository(Path(directory) / "sessions.db")
        try:
            service = SessionCompactionService(repo, max_events=10_000)
            seed_session(repo, task, history_tokens)
            for turn in range(1, max_turns + 1):
                outcome.turns = turn
                repo.append(SESSION, "model.requested", {"request_id": f"r-{turn}"})
                events = repo.read_complete(SESSION, max_events=10_000)
                messages, used, fill, overflow = _render(service, events, budget_bytes)
                outcome.overflow_turns += int(overflow)
                prompt = task.question
                if condition == "model":
                    prompt += (
                        f"\n[context: history uses about {used} of {budget_bytes} bytes]"
                    )
                messages.append({"role": "user", "content": prompt})
                text = endpoint.chat(model, _system(condition), messages)
                repo.append(SESSION, "model.response", {"content": text})
                call = _tool_call(text) if condition == "model" else None
                if call is None:
                    lowered = text.lower()
                    outcome.correct = all(token.lower() in lowered for token in task.expected)
                    break
                name, arguments = call
                call_id = f"call-{turn}"
                repo.append(SESSION, "tool.requested", {
                    "call_id": call_id, "name": name, "arguments": arguments,
                })
                events = repo.read_complete(SESSION, max_events=10_000)
                try:
                    if name == CONTEXT_COMPACT:
                        outcome.compact_calls += 1
                        # The lane's write-time size policy, at this run's budget.
                        output = compact_range(
                            service, SESSION, events, arguments,
                            admission=compaction_admission(
                                events, _shown_summaries(service, events),
                                budget_bytes=budget_bytes,
                                # The lane's entry cap; the eval varies
                                # only the byte budget.
                                max_summaries=_LANE_HISTORY_MESSAGES // SUMMARY_ENTRY_SHARE,
                            ),
                        )
                        if outcome.first_compaction_turn is None:
                            outcome.first_compaction_turn = turn
                            outcome.first_compaction_fill = fill
                    else:
                        outcome.recall_calls += 1
                        output = recall(service, SESSION, events, arguments)
                    result = {"call_id": call_id, "name": name, "success": True,
                              "output": output}
                except ContextToolError as exc:
                    outcome.refusals += 1
                    result = {"call_id": call_id, "name": name, "success": False,
                              "error_code": "CONTEXT_TOOL_REFUSED",
                              "output": {"error": str(exc)}}
                repo.append(SESSION, "tool.result", result)
        except SessionCompactionError as exc:
            outcome.errors.append(f"history: {exc}")
        finally:
            repo.close()
    return outcome


def summarize(outcomes: list[Outcome]) -> dict[str, Any]:
    count = len(outcomes) or 1
    timed = [item for item in outcomes if item.first_compaction_turn is not None]
    return {
        "tasks": len(outcomes),
        "score": sum(item.correct for item in outcomes) / count,
        "tool_use_rate": sum(
            1 for item in outcomes if item.compact_calls or item.recall_calls
        ) / count,
        "compact_calls": sum(item.compact_calls for item in outcomes),
        "recall_calls": sum(item.recall_calls for item in outcomes),
        "refusals": sum(item.refusals for item in outcomes),
        "overflow_turns": sum(item.overflow_turns for item in outcomes),
        "first_compaction_turn_mean": (
            sum(item.first_compaction_turn for item in timed) / len(timed) if timed else None
        ),
        "first_compaction_fill_mean": (
            sum(item.first_compaction_fill for item in timed) / len(timed) if timed else None
        ),
        "errors": [error for item in outcomes for error in item.errors][:20],
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare automatic and model-directed lane compaction per model.",
    )
    parser.add_argument("--model", action="append", required=True,
                        help="model id served by Sonder Inference (repeatable)")
    parser.add_argument("--budget", action="append", type=int,
                        help="context budget in tokens (repeatable; default 8K, 32K, 128K)")
    parser.add_argument("--tasks", type=int, default=4)
    parser.add_argument("--history-tokens", type=int, default=48_000)
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--json", dest="json_path", default="")
    return parser


def main(argv: list[str] | None = None, *, env=None) -> int:
    args = _parser().parse_args(argv)
    budgets = tuple(args.budget or DEFAULT_BUDGETS)
    if any(value < 1_024 for value in budgets) or not 1 <= args.tasks <= 64 \
            or not 1 <= args.max_turns <= 32 or not 1_000 <= args.history_tokens <= 400_000:
        print("invalid arguments: budgets >= 1024, 1-64 tasks, 1-32 turns, "
              "1000-400000 history tokens", file=sys.stderr)
        return 2
    try:
        endpoint = Endpoint(env)
        endpoint.require_reachable()
    except EndpointUnavailable as exc:
        print(f"refusing to run: {exc}. Start Sonder Inference (or set "
              "SONDER_INFERENCE_BASE_URL) and retry.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"refusing to run: Sonder Inference configuration is invalid: {exc}",
              file=sys.stderr)
        return 2
    tasks = make_tasks(args.tasks)
    report: dict[str, Any] = {"schema": "sonder.eval.model-directed-compaction/v1",
                              "budgets": list(budgets), "results": []}
    for model in args.model:
        for budget in budgets:
            for condition in CONDITIONS:
                outcomes = [
                    run_task(endpoint, model, task, budget, condition,
                             history_tokens=args.history_tokens, max_turns=args.max_turns)
                    for task in tasks
                ]
                row = {"model": model, "budget_tokens": budget, "condition": condition,
                       **summarize(outcomes)}
                report["results"].append(row)
                print(
                    f"{model} budget={budget} {condition}: score={row['score']:.2f} "
                    f"tool_use={row['tool_use_rate']:.2f} compact={row['compact_calls']} "
                    f"recall={row['recall_calls']} refused={row['refusals']} "
                    f"first_compaction_turn={row['first_compaction_turn_mean']} "
                    f"fill={row['first_compaction_fill_mean']}"
                )
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report, indent=2, sort_keys=True),
                                        encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
