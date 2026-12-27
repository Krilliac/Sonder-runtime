"""Pure domain models and OpenAI/Ollama tool schemas for interactive chat turns."""
from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sonder_runtime.domain.agents.delegation import BOARD_MESSAGE_KINDS, DELEGATION_TOOLS
from sonder_runtime.domain.resilience import (
    MAX_TOOL_ARGUMENT_CHARS,
    MAX_TOOL_ARGUMENT_DEPTH,
    _check_json_bounds,
    _strict_json_loads,
    repair_tool_arguments,
)
from sonder_runtime.domain.security import redaction

TOOL_BACKEND_CONTAINER = "container"
TOOL_BACKEND_HOST = "host"
TOOL_BACKEND_WORKSPACE = "workspace"
TOOL_BACKEND_DISCOVERY = "discovery"

_BIDI_CODEPOINTS: dict[int, str] = {
    0x061C: "U+061C", 0x200B: "U+200B", 0x200C: "U+200C", 0x200D: "U+200D",
    0x200E: "U+200E", 0x200F: "U+200F", 0x202A: "U+202A", 0x202B: "U+202B",
    0x202C: "U+202C", 0x202D: "U+202D", 0x202E: "U+202E", 0x2066: "U+2066",
    0x2067: "U+2067", 0x2068: "U+2068", 0x2069: "U+2069", 0xFEFF: "U+FEFF",
}


def detect_bidi_chars(text: object) -> tuple[bool, list[str]]:
    """Return ``(has_bidi_or_hidden, sorted_codepoint_labels)`` for ``text``."""
    raw = str(text or "")
    if not raw:
        return False, []
    found: set[str] = set()
    for ch in raw:
        code = ord(ch)
        if code in _BIDI_CODEPOINTS:
            found.add(_BIDI_CODEPOINTS[code])
        elif code < 0x20 and ch not in ("\n", "\r", "\t"):
            found.add(f"U+{code:04X}")
    labels = sorted(found)
    return bool(labels), labels


_SENSITIVE_PREVIEW_KEYS = frozenset({
    "token", "approval", "extra_roots", "bypass", "developer_authorized",
})


def _safe_json_preview(value: Any, *, max_chars: int = 8000) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        rendered = repr(value)
    if len(rendered) > max_chars:
        return rendered[:max_chars] + f"... (truncated {len(rendered) - max_chars} chars)"
    return rendered


def preview_tool_arguments(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    max_detail_chars: int = 4000,
) -> dict[str, Any]:
    """Return bounded, secret-free preview + bidi metadata for an approval card."""
    visible_args: dict[str, Any] = {
        str(key): value
        for key, value in args.items()
        if str(key) not in _SENSITIVE_PREVIEW_KEYS
    }
    bidi_texts: list[str] = []
    if tool_name == "run_code":
        bidi_texts.append(str(visible_args.get("code") or ""))
    else:
        bidi_texts.append(_safe_json_preview(visible_args, max_chars=max(max_detail_chars * 2, 8000)))
    has_bidi, bidi_chars = detect_bidi_chars("\n".join(bidi_texts))
    redacted_args = redaction.redact_structure(visible_args, sensitive_keys=True)
    detail = ""
    if tool_name == "run_code":
        detail = redaction.redact_text(str(redacted_args.get("code") or ""))
    elif tool_name in {"file_write", "file_edit", "file_delete", "text_patch", "workspace_run"}:
        detail = redaction.redact_text(
            _safe_json_preview(redacted_args, max_chars=max(max_detail_chars * 2, 8000))
        )
    truncated = len(detail) > max_detail_chars
    shown_detail = (
        detail[:max_detail_chars] + f"\n... (truncated {len(detail) - max_detail_chars} of {len(detail)} chars)"
        if truncated
        else detail
    )
    safe_args: dict[str, Any] = {}
    for key, value in redacted_args.items():
        if isinstance(value, str) and len(value) > 512:
            safe_args[key] = value[:512] + "..."
        elif value is None or isinstance(value, (bool, int, float, str)):
            safe_args[key] = value
        else:
            try:
                serialized = json.dumps(value, ensure_ascii=False)
                if len(serialized) > 512:
                    safe_args[key] = redaction.redact_text(serialized[:512] + "...")
                else:
                    safe_args[key] = value
            except (TypeError, ValueError, RecursionError):
                safe_args[key] = redaction.redact_text(str(value)[:512])
    return {
        "arguments": safe_args,
        "detail": shown_detail,
        "detail_truncated": truncated,
        "detail_chars": len(detail),
        "bidi_warning": has_bidi,
        "bidi_chars": list(bidi_chars),
    }


@dataclass(frozen=True)
class ChatToolBudget:
    """Hard bounds for one interactive chat-tool turn."""

    max_runs: int = 3
    max_tool_calls: int = 32
    max_model_calls: int = 10
    wall_seconds: float = 180.0
    model_output_chars: int = 4000
    user_output_chars: int = 12000
    approval_wait_seconds: float = 120.0
    max_argument_chars: int = MAX_TOOL_ARGUMENT_CHARS
    max_argument_depth: int = MAX_TOOL_ARGUMENT_DEPTH
    max_tool_calls_per_step: int = 32


DEFAULT_CHAT_TOOL_BUDGET = ChatToolBudget()


@dataclass(frozen=True)
class ChatToolDefinition:
    """One native tool definition advertised to capable chat models."""

    name: str
    description: str
    parameters: Mapping[str, Any]
    backend: str = TOOL_BACKEND_HOST

    def to_ollama_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


CORE_CHAT_TOOL_DEFINITIONS: tuple[ChatToolDefinition, ...] = (
    ChatToolDefinition(
        name="run_code",
        description=(
            "Execute a short standalone code snippet (python, js, powershell, cpp, csharp) "
            "when verifying or computing an answer. Never invent execution output."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Source code to execute."},
                "language": {
                    "type": "string",
                    "enum": ["python", "js", "powershell", "cpp", "csharp"],
                    "default": "python",
                },
                "stdin": {"type": "string", "default": ""},
                "timeout": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "required": ["code"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="tool_search",
        description=(
            "Discover and dynamically load any additional permitted Sonder tool into this turn "
            "(git/repo, build/lint/format/typecheck, file_find/patches/archives, tasks/checklists, "
            "playbooks, web_search/web_fetch, documents/media/images, sqlite/data, artifacts). "
            "Matched tools become immediately callable on your next step."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or capability such as git, build, web, tasks, archive, document."},
                "name": {"type": "string", "description": "Exact tool name to inspect and load."},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="file_read",
        description="Read a text file inside an authorized project directory.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            "required": ["path"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="file_read_range",
        description="Read a bounded 1-based line range from a text file inside an authorized project directory.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "end_line": {"type": "integer", "minimum": 1, "default": 200},
            },
            "required": ["path"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="directory_tree",
        description="List files and directories under a project path.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="text_search",
        description="Search for text or a symbol across project files.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "root": {"type": "string", "default": "."},
                "glob": {"type": "string", "default": ""},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
            },
            "required": ["query"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="file_find",
        description="Find files by name or glob pattern under a project directory.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "*"},
                "root": {"type": "string", "default": "."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                "include_ignored": {"type": "boolean", "default": False},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="file_write",
        description="Create, overwrite, or append a file in an authorized directory (gated).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["create", "overwrite", "append"], "default": "create"},
            },
            "required": ["path", "content"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="file_edit",
        description="Replace a unique string match inside an authorized file (gated).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": "string"},
                "new": {"type": "string"},
            },
            "required": ["path", "old", "new"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="test_run",
        description="Run repository tests with pytest/jest/vitest/cargo/go/dotnet (gated).",
        parameters={
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "path": {"type": "string", "default": ""},
                "pattern": {"type": "string", "default": ""},
            },
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="report_progress",
        description="Post a concise status or thinking update to the shared live agent progress board.",
        parameters={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Short status or milestone update."},
                "thinking": {"type": "string", "default": ""},
                "phase": {"type": "string", "default": "progress"},
            },
            "required": ["summary"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="post_to_board",
        description=(
            "Post a message to the shared peer coordination board (supports @handle mentions "
            "for handoffs, findings, praise, complaints/pushback, or brief jokes)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message for teammates; use @handle to mention a peer."},
                "kind": {
                    "type": "string",
                    "enum": sorted(BOARD_MESSAGE_KINDS),
                    "default": "chat",
                },
            },
            "required": ["text"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="read_board",
        description="Read recent messages from the shared peer coordination board (optionally filtered by since_seq or mentions).",
        parameters={
            "type": "object",
            "properties": {
                "since_seq": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "mentions_only": {"type": "boolean", "default": False},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="delegate_task",
        description=(
            "Delegate one bounded subtask to a depth-1 child agent (depth 0 only; "
            "children run independently across Main/Node1 and cannot delegate further)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Subtask instruction for the child agent."},
                "name": {"type": "string", "default": "", "description": "Optional handle such as coder, scout, security, skeptic."},
                "role": {"type": "string", "default": ""},
                "tier": {"type": "string", "default": ""},
                "model": {"type": "string", "default": ""},
                "project": {"type": "string", "default": ""},
                "cwd": {"type": "string", "default": ""},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 16, "default": 8},
                "read_only": {"type": "boolean"},
            },
            "required": ["task"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="spawn_agents",
        description=(
            "Spawn multiple bounded depth-1 child agents in parallel across Main and Node1 "
            "(depth 0 only; children coordinate via the peer board and cannot delegate further)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "List of task strings or {task, name, role, personality, tier, model, project, cwd, max_steps, read_only} objects.",
                    "items": {"type": "object"},
                },
                "tier": {"type": "string", "default": ""},
                "model": {"type": "string", "default": ""},
                "project": {"type": "string", "default": ""},
                "cwd": {"type": "string", "default": ""},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 16, "default": 8},
                "read_only": {"type": "boolean"},
            },
            "required": ["tasks"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="ensemble_answer",
        description=(
            "Ask bound local models the same question independently and compound one "
            "synthesized answer (local-only; fast local synthesis)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Question or design prompt to put to the local models."},
                "tiers": {"type": "string", "default": "", "description": "Optional comma-separated local tiers (e.g. 'fast,code')."},
                "synth_tier": {"type": "string", "default": "", "description": "Optional local tier to synthesize the combined answer."},
                "num_predict": {"type": "integer", "minimum": 128, "maximum": 1000, "default": 700},
                "mode": {"type": "string", "enum": ["prose", "code"], "default": "prose"},
            },
            "required": ["prompt"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="consult",
        description=(
            "Ask bound local models independently and return each model's answer with an "
            "agree/disagree confidence verdict (local-only second opinion)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Question or decision to cross-check across local tiers."},
                "tiers": {"type": "string", "default": "", "description": "Optional comma-separated local tiers (e.g. 'fast,code')."},
            },
            "required": ["prompt"],
        },
        backend=TOOL_BACKEND_HOST,
    ),
    ChatToolDefinition(
        name="math_eval",
        description=(
            "Exact/high-precision calculator, equation & linear-system solver, matrix/vector algebra, "
            "number theory, statistics/regression, unit conversion, and date math (pure, no approval needed)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "expression": {"type": "string", "default": "", "description": "Math expression or equation (e.g. 'comb(52,5)', '2*x + 5 = 17')."},
                "action": {
                    "type": "string",
                    "enum": ["eval", "solve", "matrix", "convert", "date", "derivative", "integrate"],
                    "default": "eval",
                },
                "exact": {"type": "boolean", "default": False, "description": "Use exact Fraction rational arithmetic."},
                "precision": {"type": "integer", "minimum": 0, "maximum": 50, "default": 0},
                "variable": {"type": "string", "default": "x"},
                "equations": {"type": "array", "items": {"type": "string"}},
                "matrix_op": {"type": "string", "default": ""},
                "matrix_a": {"type": "array"},
                "matrix_b": {"type": "array"},
                "value": {"type": "number"},
                "from_unit": {"type": "string", "default": ""},
                "to_unit": {"type": "string", "default": ""},
                "date_a": {"type": "string", "default": ""},
                "date_b": {"type": "string", "default": ""},
                "add_days": {"type": "integer"},
                "at": {"type": "number", "default": 0.0},
                "low": {"type": "number", "default": 0.0},
                "high": {"type": "number", "default": 1.0},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="logic_verify",
        description=(
            "Formal Boolean SAT solver, truth table, equivalence/implication prover with counterexamples, "
            "CNF simplifier, and finite-domain constraint solver (CSP)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "formula": {"type": "string", "default": "", "description": "Propositional formula using and/or/not/xor/->/<->."},
                "action": {
                    "type": "string",
                    "enum": ["satisfiable", "truth_table", "equivalent", "implies", "cnf", "csp"],
                    "default": "satisfiable",
                },
                "formula_b": {"type": "string", "default": ""},
                "premises": {"type": "array", "items": {"type": "string"}},
                "conclusion": {"type": "string", "default": ""},
                "domains": {"type": "object"},
                "constraints": {"type": "array", "items": {"type": "object"}},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="regex_lab",
        description=(
            "Test a regular expression against text or positive/negative cases, inspect capture groups "
            "and substitutions, and statically detect catastrophic backtracking (ReDoS) hazards."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "text": {"type": "string", "default": ""},
                "samples": {"type": "array", "items": {"type": "string"}},
                "should_match": {"type": "array", "items": {"type": "string"}},
                "should_not_match": {"type": "array", "items": {"type": "string"}},
                "replacement": {"type": "string"},
                "flags": {"type": "string", "default": ""},
                "mode": {"type": "string", "enum": ["search", "match", "fullmatch", "findall"], "default": "search"},
            },
            "required": ["pattern"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="code_graph",
        description=(
            "Analyze repository module dependencies, import cycles (Tarjan SCC), change blast-radius "
            "impact, and Python call/inheritance graphs in one read-only pass."
        ),
        parameters={
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "action": {"type": "string", "enum": ["summary", "impact", "cycles", "calls"], "default": "summary"},
                "target": {"type": "string", "default": ""},
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="diff_semantic",
        description=(
            "AST-aware Python diff (ignores formatting/whitespace), deep JSON/TOML/INI structural diff, "
            "or symbol-signature diff between two guarded files or two inline strings."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path_a": {"type": "string", "default": ""},
                "path_b": {"type": "string", "default": ""},
                "text_a": {"type": "string", "default": ""},
                "text_b": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["auto", "python", "json", "toml", "ini", "generic"], "default": "auto"},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="reasoning_board",
        description=(
            "Structured session scratchpad for tracking grounded facts, hypotheses (open/supported/refuted/confirmed), "
            "decisions, and contradiction audits across multi-step investigations."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["init", "add_fact", "add_hypothesis", "update_hypothesis", "add_decision", "audit", "summary", "clear"],
                    "default": "summary",
                },
                "board_id": {"type": "string", "default": "default"},
                "goal": {"type": "string", "default": ""},
                "text": {"type": "string", "default": ""},
                "source": {"type": "string", "default": ""},
                "hypothesis_id": {"type": "string", "default": ""},
                "status": {"type": "string", "default": ""},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "evidence_for": {"type": "string", "default": ""},
                "evidence_against": {"type": "string", "default": ""},
                "fact_refs": {"type": "array", "items": {"type": "string"}},
                "alternatives": {"type": "array", "items": {"type": "string"}},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="scratchpad_read",
        description=(
            "Read, list, or search your restart-persistent free-form Markdown scratchpad notes. "
            "Pass name to read one note, query to search across notes, or neither to list all notes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "default": ""},
                "query": {"type": "string", "default": ""},
                "tag": {"type": "string", "default": ""},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "max_lines": {"type": "integer", "minimum": 1, "maximum": 400, "default": 200},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="scratchpad_write",
        description=(
            "Create, overwrite (mode='replace'), or append (mode='append') a restart-persistent "
            "free-form Markdown scratchpad note for working plans, drafts, or investigation notes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["replace", "append"], "default": "replace"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "content"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="scratchpad_delete",
        description="Delete one named note from your persistent Markdown scratchpad.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
            },
            "required": ["name"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="memory_search",
        description="Search Sonder's local memory for previously learned facts, lessons, and prior solutions.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
            "required": ["query"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="repository_symbol_index",
        description="Build a bounded declaration index of classes, functions, and symbols across project files.",
        parameters={
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "query": {"type": "string", "default": ""},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="code_metrics",
        description="Compute language LOC, TODO/FIXME markers, largest files, and complexity hotspots.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "."},
                "top_n": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="claim_check",
        description="Verify a code citation or claim against the actual repository file, line, symbols, and guards.",
        parameters={
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "file": {"type": "string", "default": ""},
                "line": {"type": "integer"},
                "symbols": {"type": "string", "default": ""},
                "claim_text": {"type": "string", "default": ""},
            },
            "required": ["root"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="schema_validate",
        description="Validate a guarded JSON, JSONL, or TOML file against a JSON Schema file or inline schema_json.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "schema_path": {"type": "string", "default": ""},
                "schema_json": {"type": "string", "default": ""},
            },
            "required": ["path"],
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="symbol_verify",
        description=(
            "Verify that a Python module, attribute, method, or keyword argument actually exists in "
            "stdlib/environment/repository, or audit a Python code snippet for hallucinated APIs."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["verify_symbol", "audit_code"], "default": "verify_symbol"},
                "module": {"type": "string", "default": ""},
                "symbol": {"type": "string", "default": ""},
                "kwargs": {"type": "array", "items": {"type": "string"}},
                "code": {"type": "string", "default": ""},
                "root": {"type": "string", "default": ""},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="citation_audit",
        description=(
            "Audit file:line citations, quoted code/doc snippets, and source-grounded claims against "
            "real guarded files or supplied source texts to catch fabricated quotes and dead line numbers."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "default": ""},
                "root": {"type": "string", "default": ""},
                "claims": {"type": "array", "items": {"type": "object"}},
                "sources": {"type": "array", "items": {"type": "string"}},
            },
        },
        backend=TOOL_BACKEND_WORKSPACE,
    ),
    ChatToolDefinition(
        name="fact_cross_check",
        description=(
            "Cross-check draft prose for inline arithmetic errors, Markdown table total mismatches, "
            "invalid dates or wrong weekdays, list count mismatches, and direct self-contradictions."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="consistency_check",
        description=(
            "Compare 2-8 candidate answers for consensus vs contested claims, or audit a draft reply "
            "against grounded tool execution receipts to catch fabricated pass/write claims."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["compare_candidates", "audit_against_receipts"], "default": "compare_candidates"},
                "candidates": {"type": "array", "items": {"type": "string"}},
                "reply": {"type": "string", "default": ""},
                "receipts": {"type": "array", "items": {"type": "object"}},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="plan_fallback",
        description=(
            "When a tool, command, or method fails or is unavailable, classify the failure and return "
            "ranked, policy-safe alternative tools and concrete fallback strategies to finish the task."
        ),
        parameters={
            "type": "object",
            "properties": {
                "failed_tool": {"type": "string"},
                "error": {"type": "string", "default": ""},
                "goal": {"type": "string", "default": ""},
                "tried_tools": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["failed_tool"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="runtime_resilience_check",
        description="Inspect recent model-call retries, context compactions, arg repairs, loop breaks, and circuit-breaker state.",
        parameters={"type": "object", "properties": {}},
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="prompt_shield",
        description=(
            "Audit untrusted text or a repository file for indirect prompt-injection payloads, "
            "Trojan-Source Unicode bidi/tag spoofing, and accidental secret/credential leaks, returning redacted output."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "default": ""},
                "path": {"type": "string", "default": ""},
                "redact_secrets": {"type": "boolean", "default": True},
                "include_sanitized": {"type": "boolean", "default": True},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="error_diagnose",
        description=(
            "Parse multi-language tracebacks and compiler/linker errors (Python, MSVC, GCC/Clang, Rust, JS/TS, pytest), "
            "resolve repository source context around failing lines, classify root cause, and recommend fix steps."
        ),
        parameters={
            "type": "object",
            "properties": {
                "error_text": {"type": "string"},
                "root": {"type": "string", "default": ""},
                "max_frames": {"type": "integer", "default": 8},
                "context_lines": {"type": "integer", "default": 3},
            },
            "required": ["error_text"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="code_audit",
        description=(
            "Static security vulnerability and bug-footgun auditor (Python AST + generic multi-language rules): "
            "flags eval/exec, shell=True, SQL injection, unsafe deserialization, TLS bypass, hardcoded secrets, "
            "mutable defaults, bare except, unreachable code, and always-true tuple asserts."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "default": ""},
                "path": {"type": "string", "default": ""},
                "language": {"type": "string", "default": ""},
                "min_severity": {"type": "string", "default": "low"},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="data_transform",
        description=(
            "Deterministic structured data utility: convert between JSON/JSONL/CSV/TSV/TOML/INI/Markdown/flat, "
            "compute column statistical profiles (min/max/mean/median/p95/nulls), run safe dot-path/where/sort/group_by "
            "queries, encode/decode Base64/URL/Hex/Unicode, convert timestamps, and compute 5-field cron next runs."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "default": "convert"},
                "data": {"type": "string", "default": ""},
                "path": {"type": "string", "default": ""},
                "input_format": {"type": "string", "default": "auto"},
                "output_format": {"type": "string", "default": "json"},
                "expression": {"type": "string", "default": ""},
                "encoding": {"type": "string", "default": "base64"},
                "limit": {"type": "integer", "default": 50},
            },
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="learn_tool",
        description=(
            "Autonomously discover and figure out an unfamiliar or external tool/program/package (e.g. blender, "
            "inkscape, ffmpeg, krita, godot, pandoc, or any unknown CLI): checks PATH/App Paths/install dirs, "
            "safely probes live --version/--help/<subcommand> --help, inspects Python package metadata, detects "
            "headless/scripting flags, ranks goal-relevant flags, and optionally searches docs online."
        ),
        parameters={
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "goal": {"type": "string", "default": ""},
                "subcommand": {"type": "string", "default": ""},
                "research_web": {"type": "boolean", "default": False},
                "save_note": {"type": "boolean", "default": False},
            },
            "required": ["tool"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="generate_thinking",
        description=(
            "Structure a concise step-by-step reasoning plan for a user sentence, prompt, "
            "or coding task before answering or calling workspace tools (pure, no approval needed)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "sentence": {"type": "string", "default": "", "description": "User sentence, greeting, or question to think through."},
                "prompt": {"type": "string", "default": "", "description": "Task or prompt text to decompose."},
                "thought": {"type": "string", "default": "", "description": "Draft reasoning or hypothesis."},
                "goal": {"type": "string", "default": "", "description": "Target outcome for this turn."},
                "steps": {"type": "array", "items": {"type": "string"}, "description": "Optional ordered reasoning steps."},
            },
            "required": [],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="final",
        description=(
            "Finish an Orrery/Hermes tool turn by submitting the complete user-facing "
            "answer with a confidence rating (terminal tool, pure)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "answer": {"type": "string", "description": "Complete user-facing response."},
                "confidence": {"type": "string", "enum": ["low", "medium", "high"], "default": "high"},
                "status": {"type": "string", "enum": ["complete", "needs_clarification", "blocked"], "default": "complete"},
                "result": {"type": "object", "description": "Optional structured result summary."},
            },
            "required": ["answer"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="docs",
        description=(
            "Search Sonder's local offline tool documentation and capability catalog by "
            "keyword (pure, no approval needed; matched tools load into this turn)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Topic, tool name, or capability keyword to search."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6},
            },
            "required": ["query"],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
    ChatToolDefinition(
        name="clock_now",
        description=(
            "Return the current local and UTC date, ISO-8601 timestamp, weekday, "
            "and timezone offset (pure, no approval needed)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "utc_only": {"type": "boolean", "default": False},
            },
            "required": [],
        },
        backend=TOOL_BACKEND_DISCOVERY,
    ),
)

_BACKEND_BY_TOOL = {item.name: item.backend for item in CORE_CHAT_TOOL_DEFINITIONS}


@dataclass(frozen=True)
class ChatToolRecord:
    """Structured receipt record for one tool invocation inside a chat turn."""

    call_id: str
    tool: str
    status: str
    backend: str
    duration_ms: int = 0
    exit_code: int | None = None
    timed_out: bool = False
    truncated: bool = False
    bidi_warning: bool = False
    bidi_chars: tuple[str, ...] = ()
    stdout_preview: str = ""
    stderr_preview: str = ""
    reason: str = ""

    def to_receipt(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "call_id": self.call_id,
            "tool": self.tool,
            "status": self.status,
            "backend": self.backend,
            "duration_ms": max(0, int(self.duration_ms)),
            "timed_out": bool(self.timed_out),
            "truncated": bool(self.truncated),
            "bidi_warning": bool(self.bidi_warning),
        }
        if self.exit_code is not None:
            payload["exit_code"] = int(self.exit_code)
        if self.bidi_chars:
            payload["bidi_chars"] = list(self.bidi_chars)
        if self.stdout_preview:
            payload["stdout_preview"] = self.stdout_preview
        if self.stderr_preview:
            payload["stderr_preview"] = self.stderr_preview
        if self.reason:
            payload["reason"] = self.reason
        return payload


def tool_backend_label(tool_name: str, *, container_active: bool = False) -> str:
    name = str(tool_name or "").strip()
    if name == "run_code":
        return TOOL_BACKEND_CONTAINER if container_active else TOOL_BACKEND_HOST
    return _BACKEND_BY_TOOL.get(name, TOOL_BACKEND_WORKSPACE)


def validate_tool_arguments(
    raw: Any,
    *,
    max_chars: int = MAX_TOOL_ARGUMENT_CHARS,
    max_depth: int = MAX_TOOL_ARGUMENT_DEPTH,
) -> tuple[dict[str, Any], bool, str]:
    """Validate and normalize provider tool arguments with strict size/depth/JSON bounds.

    Returns ``(args_dict, was_repaired, error_message)``. When ``error_message`` is
    non-empty, callers must fail closed instead of executing the tool with ``{}``.
    """
    char_cap = max(1, int(max_chars))
    depth_cap = max(1, int(max_depth))
    if raw is None:
        return {}, False, ""
    if isinstance(raw, Mapping):
        bounds_err = _check_json_bounds(raw, max_depth=depth_cap)
        if bounds_err:
            return {}, False, bounds_err
        try:
            serialized = json.dumps(raw, ensure_ascii=False, allow_nan=False, default=str)
        except (TypeError, ValueError, RecursionError) as exc:
            return {}, False, f"arguments cannot be serialized as JSON: {exc}"
        if len(serialized) > char_cap:
            return {}, False, f"arguments exceed maximum size ({len(serialized)} > {char_cap} chars)"
        return {str(k): v for k, v in raw.items()}, False, ""
    if not isinstance(raw, str):
        return {}, False, f"arguments must be a JSON object, got {type(raw).__name__}"
    text = raw.strip()
    if not text:
        return {}, False, ""
    if len(text) > char_cap:
        return {}, False, f"arguments exceed maximum size ({len(text)} > {char_cap} chars)"
    try:
        loaded = _strict_json_loads(text)
    except RecursionError:
        return {}, False, f"arguments exceed maximum nesting depth ({depth_cap})"
    except (TypeError, ValueError) as exc:
        if "non-finite" in str(exc).lower():
            return {}, False, "arguments contain non-finite JSON constants"
        repaired, was_repaired = repair_tool_arguments(text, max_chars=char_cap, max_depth=depth_cap)
        if was_repaired:
            try:
                serialized = json.dumps(repaired, ensure_ascii=False, allow_nan=False, default=str)
            except (TypeError, ValueError, RecursionError) as ser_exc:
                return {}, False, f"arguments cannot be serialized as JSON: {ser_exc}"
            if len(serialized) > char_cap:
                return {}, False, f"arguments exceed maximum size ({len(serialized)} > {char_cap} chars)"
            return repaired, True, ""
        return {}, False, "malformed JSON arguments; expected a JSON object"
    if not isinstance(loaded, Mapping):
        return {}, False, f"arguments must be a JSON object, got {type(loaded).__name__}"
    bounds_err = _check_json_bounds(loaded, max_depth=depth_cap)
    if bounds_err:
        return {}, False, bounds_err
    return {str(k): v for k, v in loaded.items()}, False, ""


def parse_tool_arguments(raw: Any) -> dict[str, Any]:
    """Normalize provider tool-call arguments into a dict, repairing common LLM JSON slips."""
    parsed, _repaired = repair_tool_arguments(raw)
    return parsed


def catalog_entry_to_ollama_tool(name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Convert one MCP catalog entry into a sanitized OpenAI/Ollama function tool schema."""
    raw_desc = str(entry.get("description") or "").strip()
    first_line = " ".join(raw_desc.splitlines()[:2]).strip() or f"Invoke Sonder tool {name}."
    raw_schema = entry.get("input_schema") or entry.get("parameters") or {}
    props: dict[str, Any] = {}
    required: list[str] = []
    if isinstance(raw_schema, Mapping):
        raw_props = raw_schema.get("properties")
        if isinstance(raw_props, Mapping):
            props = {
                str(k): v
                for k, v in raw_props.items()
                if str(k) not in _SENSITIVE_PREVIEW_KEYS
            }
        raw_req = raw_schema.get("required")
        if isinstance(raw_req, (list, tuple)):
            required = [
                str(k) for k in raw_req
                if str(k) not in _SENSITIVE_PREVIEW_KEYS and str(k) in props
            ]
    parameters: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        parameters["required"] = required
    return {
        "type": "function",
        "function": {
            "name": str(name),
            "description": first_line[:320],
            "parameters": parameters,
        },
    }


def chat_tools_payload(
    *,
    allowed_names: Sequence[str] | frozenset[str] | None = None,
    extra_definitions: Sequence[ChatToolDefinition] = (),
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Render bounded Ollama/OpenAI tool definitions for ``allowed_names``."""
    items = [*CORE_CHAT_TOOL_DEFINITIONS, *extra_definitions]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    allow = None if allowed_names is None else set(allowed_names)
    for entry in items:
        if entry.name in seen:
            continue
        if int(depth) >= 1 and entry.name in DELEGATION_TOOLS:
            continue
        if allow is not None and entry.name not in allow:
            continue
        seen.add(entry.name)
        out.append(entry.to_ollama_tool())
        if len(out) >= 64:
            break
    return out


ORRERY_PURE_DISCOVERY_TOOLS: frozenset[str] = frozenset({
    "tool_search",
    "generate_thinking",
    "final",
    "docs",
    "clock_now",
})

_VALID_CONFIDENCE = frozenset({"low", "medium", "high"})
_VALID_FINAL_STATUS = frozenset({"complete", "needs_clarification", "blocked"})
_MAX_INLINE_SCAN_CHARS = 65_536
_MAX_INLINE_NAME_CHARS = 128
_MAX_PS_ARGV_ITEMS = 16
_SHELL_LANGUAGE_MAP: dict[str, str] = {
    "pwsh": "powershell",
    "powershell": "powershell",
    "python": "python",
    "js": "js",
    "node": "js",
}
_GREETING_TOKENS = frozenset({
    "hi", "hello", "hey", "howdy", "sup", "yo", "greetings",
    "good", "morning", "afternoon", "evening", "sonder", "there",
})
_MATH_CUES = (
    "calculate", "compute", "solve", "equation", "proof", "math",
    "sqrt", "derivative", "integral", "factorial", "prime", "sum of",
)
_CODE_CUES = (
    "file", "repo", "code", "function", "class", "bug", "error",
    "test", "pytest", "git", "diff", "build", "lint", "script",
    "patch", "edit", "read", "write", "refactor", "stacktrace", "log",
)
_PS_SAFE_BARE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-:/\\"
)
_PS_SINGLE_QUOTE_CHARS = ("'", "\u2018", "\u2019", "\u201a", "\u201b")
_PS_UNICODE_QUOTE_CHARS = frozenset({
    "\u2018", "\u2019", "\u201a", "\u201b",
    "\u201c", "\u201d", "\u201e", "\u201f",
})


def _classify_intent(focus: str) -> str:
    low = focus.lower().strip()
    if not low:
        return "general_query"
    tokens = [tok.strip(".,!?;:\"'()") for tok in low.split() if tok.strip(".,!?;:\"'()")]
    if len(low) <= 40 and tokens and all(tok in _GREETING_TOKENS for tok in tokens):
        return "greeting_or_chat"
    if any(cue in low for cue in _CODE_CUES):
        return "code_or_workspace"
    if any(cue in low for cue in _MATH_CUES) or (
        any(ch.isdigit() for ch in low) and any(op in low for op in ("+", "*", "/", "="))
    ):
        return "math_or_logic"
    return "general_query"


def run_generate_thinking_tool(args: Mapping[str, Any]) -> str:
    """Return a deterministic compact JSON reasoning scaffold."""
    focus = str(
        args.get("sentence")
        or args.get("prompt")
        or args.get("goal")
        or args.get("thought")
        or ""
    ).strip()[:1000]
    intent = _classify_intent(focus)
    if intent == "greeting_or_chat":
        plan = [
            "Respond warmly and concisely directly to the user in plain text; no further tool calls needed.",
            "Keep the reply friendly and offer help with coding or workspace tasks.",
        ]
    elif intent == "math_or_logic":
        plan = [
            "Use math_eval or logic_verify if exact calculation helps, then answer clearly.",
            "Double-check signs, units, and edge cases before finalizing.",
        ]
    elif intent == "code_or_workspace":
        plan = [
            "Inspect files with file_read/text_search or verify snippets with run_code before answering.",
            "Keep edits minimal and report only verified results.",
        ]
    else:
        plan = [
            "Identify the core question and whether a concrete local tool is needed.",
            "Answer concisely in plain text once facts are clear.",
        ]
    payload: dict[str, Any] = {
        "ok": True,
        "intent": intent,
        "focus": focus,
        "plan": plan,
        "next_action": "reply_or_call_concrete_tool_do_not_repeat_generate_thinking",
    }
    raw_steps = args.get("steps")
    if isinstance(raw_steps, list):
        clean_steps = [
            str(item).strip()[:200]
            for item in raw_steps[:8]
            if isinstance(item, str) and item.strip()
        ]
        if clean_steps:
            payload["steps"] = clean_steps
    return json.dumps(payload, ensure_ascii=False)


def run_final_tool(args: Mapping[str, Any]) -> tuple[bool, str]:
    """Validate and extract the terminal answer for the ``final`` tool."""
    raw_answer = args.get("answer")
    if not isinstance(raw_answer, str) or not raw_answer.strip():
        return False, "ERROR: final requires a non-empty 'answer' string."
    answer = raw_answer.strip()
    confidence = str(args.get("confidence") or "high").strip().lower()
    if confidence not in _VALID_CONFIDENCE:
        return False, "ERROR: final confidence must be one of: low, medium, high."
    status = str(args.get("status") or "complete").strip().lower()
    if status not in _VALID_FINAL_STATUS:
        return False, "ERROR: final status must be one of: complete, needs_clarification, blocked."
    return True, answer


def run_clock_now_tool(args: Mapping[str, Any]) -> str:
    """Return current UTC/local timestamps, weekday, epoch, and offset as JSON."""
    utc_only = bool(args.get("utc_only", False))
    utc_now = datetime.now(timezone.utc)
    local_now = utc_now.astimezone()
    raw_offset = local_now.strftime("%z")
    utc_offset = (
        f"{raw_offset[:3]}:{raw_offset[3:]}"
        if len(raw_offset) == 5
        else "+00:00"
    )
    payload: dict[str, Any] = {
        "ok": True,
        "utc_iso": utc_now.isoformat().replace("+00:00", "Z"),
        "weekday": utc_now.strftime("%A") if utc_only else local_now.strftime("%A"),
        "unix_epoch": int(utc_now.timestamp()),
        "utc_offset": "+00:00" if utc_only else utc_offset,
    }
    if not utc_only:
        payload["local_iso"] = local_now.isoformat()
    return json.dumps(payload, ensure_ascii=False)


def _quote_ps_token(token: str) -> str:
    if token and token != "." and all(ch in _PS_SAFE_BARE_CHARS for ch in token):
        return token
    escaped = token
    for quote_char in _PS_SINGLE_QUOTE_CHARS:
        escaped = escaped.replace(quote_char, quote_char * 2)
    return "'" + escaped + "'"


def _bounded_positive_int(raw: object, *, maximum: int = 500) -> int | None:
    if type(raw) is bool:
        return None
    if isinstance(raw, int):
        return max(1, min(maximum, raw)) if raw > 0 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 1.0:
            return None
        try:
            return max(1, min(maximum, int(raw)))
        except (OverflowError, ValueError):
            return None
    return None


def _is_non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _normalize_str_alias(
    out: dict[str, Any],
    target: str,
    aliases: tuple[str, ...],
    *,
    preserve_bool_keys: frozenset[str] = frozenset(),
) -> None:
    need_target = not _is_non_empty_str(out.get(target))
    for key in aliases:
        if key not in out:
            continue
        val = out[key]
        if key in preserve_bool_keys and isinstance(val, bool):
            continue
        if need_target and isinstance(val, str) and val.strip():
            out[target] = val
            need_target = False
        out.pop(key, None)


def _normalize_limit_alias(out: dict[str, Any], target: str = "max_results", *, maximum: int = 500) -> None:
    if "limit" not in out:
        return
    raw_limit = out.pop("limit")
    if target not in out:
        bounded = _bounded_positive_int(raw_limit, maximum=maximum)
        if bounded is not None:
            out[target] = bounded


_MAX_FILE_READ_LINE = 1_000_000


def _normalize_int_alias(
    out: dict[str, Any],
    target: str,
    aliases: tuple[str, ...],
    *,
    maximum: int = _MAX_FILE_READ_LINE,
) -> None:
    need_target = target not in out
    for key in aliases:
        if key not in out:
            continue
        raw_val = out.pop(key)
        if need_target:
            bounded = _bounded_positive_int(raw_val, maximum=maximum)
            if bounded is not None:
                out[target] = bounded
                need_target = False


def normalize_orrery_tool_arguments(
    raw_tool_name: str,
    resolved_tool_name: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    """Normalize Orrery tool argument shapes before schema/permission checks."""
    out: dict[str, Any] = dict(args)
    if (
        resolved_tool_name == "file_write"
        and "mode" not in out
        and "path" in out
        and "content" in out
        and raw_tool_name.strip().lower() == "write_file"
    ):
        out["mode"] = "overwrite"
        return out
    if resolved_tool_name == "file_read_range":
        _normalize_str_alias(out, "path", ("file", "filepath", "file_path"))
        _normalize_int_alias(out, "start_line", ("start", "from_line"))
        _normalize_int_alias(out, "end_line", ("end", "to_line"))
        has_offset = "offset" in out
        raw_offset = out.pop("offset", None)
        has_limit = "limit" in out
        raw_limit = out.pop("limit", None)
        if has_offset and "start_line" not in out:
            bounded_offset = _bounded_positive_int(raw_offset, maximum=_MAX_FILE_READ_LINE)
            if bounded_offset is not None:
                out["start_line"] = bounded_offset
        if has_limit and "end_line" not in out:
            bounded_limit = _bounded_positive_int(raw_limit, maximum=_MAX_FILE_READ_LINE)
            if bounded_limit is not None:
                if "start_line" not in out:
                    base_start: int | None = 1
                else:
                    base_start = _bounded_positive_int(
                        out.get("start_line"), maximum=_MAX_FILE_READ_LINE,
                    )
                if base_start is not None:
                    out["end_line"] = min(_MAX_FILE_READ_LINE, base_start + bounded_limit - 1)
        return out
    if resolved_tool_name == "repo_status":
        _normalize_str_alias(out, "root", ("cwd", "dir", "directory", "repo", "path"))
        return out
    if resolved_tool_name == "repo_diff":
        _normalize_str_alias(out, "root", ("cwd", "dir", "directory", "repo"))
        _normalize_str_alias(out, "path", ("file", "filepath", "file_path"))
        return out
    if resolved_tool_name == "text_search":
        _normalize_str_alias(
            out, "query", ("pattern", "q", "regex", "needle"),
            preserve_bool_keys=frozenset({"regex"}),
        )
        _normalize_str_alias(out, "root", ("path", "dir", "directory"))
        _normalize_str_alias(out, "glob", ("include", "file_glob"))
        _normalize_limit_alias(out, "max_results", maximum=500)
        return out
    if resolved_tool_name == "file_find":
        _normalize_str_alias(out, "query", ("pattern", "glob", "name", "q"))
        _normalize_str_alias(out, "root", ("path", "dir", "directory"))
        _normalize_limit_alias(out, "max_results", maximum=500)
        return out
    if resolved_tool_name == "math_eval":
        _normalize_str_alias(out, "expression", ("expr", "query", "formula"))
        return out
    if resolved_tool_name != "run_code" or "code" in out:
        return out
    raw_script = out.get("script")
    if isinstance(raw_script, str) and raw_script:
        shell = str(out.get("shell") or "").strip().lower()
        language = _SHELL_LANGUAGE_MAP.get(shell)
        if language is not None:
            out["code"] = raw_script
            if "language" not in out:
                out["language"] = language
            raw_timeout = out.get("timeout_s")
            if (
                "timeout" not in out
                and type(raw_timeout) is not bool
                and isinstance(raw_timeout, (int, float))
                and (isinstance(raw_timeout, int) or math.isfinite(raw_timeout))
                and raw_timeout > 0
            ):
                out["timeout"] = max(1, min(30, int(raw_timeout)))
        return out
    dialect = str(out.get("dialect") or "").strip().lower()
    raw_argv = out.get("argv")
    if (
        dialect == "powershell"
        and isinstance(raw_argv, list)
        and 1 <= len(raw_argv) <= _MAX_PS_ARGV_ITEMS
        and all(
            isinstance(item, str)
            and bool(item)
            and not any(
                ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _PS_UNICODE_QUOTE_CHARS
                for ch in item
            )
            for item in raw_argv
        )
        and raw_argv[0].strip() not in (".", "&")
    ):
        quoted_tokens = [_quote_ps_token(item) for item in raw_argv]
        cmd_line = " ".join(quoted_tokens)
        if quoted_tokens[0] != raw_argv[0]:
            cmd_line = "& " + cmd_line
        out["code"] = cmd_line
        out["language"] = "powershell"
    return out


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        loaded: object = _strict_json_loads(stripped)
    except (ValueError, RecursionError):
        if not stripped.endswith("}"):
            return None
        repaired, was_repaired = repair_tool_arguments(stripped)
        if was_repaired and repaired:
            return dict(repaired)
        return None
    if isinstance(loaded, dict):
        return dict(loaded)
    return None


def _parse_inline_tool_call_body(body: str) -> dict[str, Any] | None:
    parsed = _parse_json_object(body)
    if parsed is None:
        return None
    raw_name = parsed.get("name")
    raw_args: object = parsed.get("arguments")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raw_name = parsed.get("tool")
        raw_args = parsed.get("args")
    if not isinstance(raw_name, str):
        return None
    clean_name = raw_name.strip()
    if not clean_name or len(clean_name) > _MAX_INLINE_NAME_CHARS:
        return None
    args_dict: dict[str, Any]
    if raw_args is None:
        args_dict = {}
    elif isinstance(raw_args, dict):
        args_dict = dict(raw_args)
    elif isinstance(raw_args, str):
        decoded = _parse_json_object(raw_args)
        if decoded is None:
            return None
        args_dict = decoded
    else:
        return None
    return {
        "type": "function",
        "function": {
            "name": clean_name,
            "arguments": args_dict,
        },
    }


def _try_parse_raw_json_tool_call(
    text: str,
    body_start: int,
    close_idx: int,
    close_tag: str,
) -> tuple[dict[str, Any] | None, int]:
    """Handle valid JSON tool calls whose string values embed ``</tool_call>``."""
    probe = body_start
    while probe < close_idx and text[probe].isspace():
        probe += 1
    if probe >= close_idx or text[probe] != "{":
        return None, close_idx
    if text.find(close_tag, close_idx + len(close_tag)) == -1:
        return None, close_idx
    try:
        loaded, obj_end = json.JSONDecoder().raw_decode(text, probe)
    except (ValueError, RecursionError):
        return None, close_idx
    if not isinstance(loaded, dict) or obj_end <= close_idx:
        return None, close_idx
    real_end = text.find(close_tag, obj_end)
    if real_end == -1 or text[obj_end:real_end].strip():
        return None, close_idx
    return _parse_inline_tool_call_body(text[body_start:real_end]), real_end


def extract_inline_hermes_tool_calls(
    text: str,
    *,
    max_calls: int = 16,
) -> tuple[str, list[dict[str, Any]]]:
    """Extract inline ``<tool_call>...</tool_call>`` JSON calls in linear time."""
    if not text or len(text) > _MAX_INLINE_SCAN_CHARS or "<tool_call>" not in text:
        return text, []
    cap = max(1, int(max_calls))
    open_tag = "<tool_call>"
    close_tag = "</tool_call>"
    extracted: list[dict[str, Any]] = []
    kept_parts: list[str] = []
    pos = 0
    raw_fallback_budget = cap
    while pos < len(text) and len(extracted) < cap:
        start = text.find(open_tag, pos)
        if start == -1:
            break
        body_start = start + len(open_tag)
        end = text.find(close_tag, body_start)
        if end == -1:
            break
        parsed_call = _parse_inline_tool_call_body(text[body_start:end])
        if parsed_call is None and raw_fallback_budget > 0:
            raw_fallback_budget -= 1
            parsed_call, end = _try_parse_raw_json_tool_call(
                text, body_start, end, close_tag,
            )
        if parsed_call is None:
            kept_parts.append(text[pos : end + len(close_tag)])
            pos = end + len(close_tag)
            continue
        kept_parts.append(text[pos:start])
        extracted.append(parsed_call)
        pos = end + len(close_tag)
    if not extracted:
        return text, []
    kept_parts.append(text[pos:])
    cleaned_lines = [line.rstrip() for line in "".join(kept_parts).splitlines()]
    collapsed: list[str] = []
    prev_blank = False
    for line in cleaned_lines:
        is_blank = not line.strip()
        if is_blank and prev_blank:
            continue
        collapsed.append(line)
        prev_blank = is_blank
    return "\n".join(collapsed).strip(), extracted


def is_non_distillable_raw_tool_or_fallback_reply(text: object) -> bool:
    """Return True for unexecuted raw ``<tool_call>`` dumps or ``[Sonder note:`` replies."""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("[Sonder note:") or "\n[Sonder note:" in stripped:
        return True
    open_tag = "<tool_call>"
    open_idx = stripped.find(open_tag)
    if open_idx == -1:
        return False
    after_first = open_idx + len(open_tag)
    if stripped.find("</tool_call>", after_first) != -1:
        return True
    scan_pos = open_idx
    n = len(stripped)
    while scan_pos != -1:
        probe = scan_pos + len(open_tag)
        while probe < n and stripped[probe].isspace():
            probe += 1
        if probe < n and stripped[probe] == "{":
            return True
        scan_pos = stripped.find(open_tag, scan_pos + len(open_tag))
    return False


__all__ = [
    "CORE_CHAT_TOOL_DEFINITIONS",
    "ChatToolBudget",
    "ChatToolDefinition",
    "ChatToolRecord",
    "DEFAULT_CHAT_TOOL_BUDGET",
    "ORRERY_PURE_DISCOVERY_TOOLS",
    "TOOL_BACKEND_CONTAINER",
    "TOOL_BACKEND_DISCOVERY",
    "TOOL_BACKEND_HOST",
    "TOOL_BACKEND_WORKSPACE",
    "catalog_entry_to_ollama_tool",
    "chat_tools_payload",
    "detect_bidi_chars",
    "extract_inline_hermes_tool_calls",
    "is_non_distillable_raw_tool_or_fallback_reply",
    "normalize_orrery_tool_arguments",
    "parse_tool_arguments",
    "preview_tool_arguments",
    "run_clock_now_tool",
    "run_final_tool",
    "run_generate_thinking_tool",
    "tool_backend_label",
    "validate_tool_arguments",
]
