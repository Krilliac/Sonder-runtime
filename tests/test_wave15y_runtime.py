"""Wave-15Y Runtime verification tests.

Covers:
- Section 2.1: Strict ``_parse_json_object`` boundary & mixed prose ``<tool_call>`` /
  mid-reply ``[Sonder note:`` lesson-distillation exclusion.
- Section 2.2: Orrery ``search`` / ``grep`` / ``find_files`` / ``glob`` / ``find`` /
  ``math`` / ``calc`` aliases, ``builtin_traits`` read-only grading, ``file_find``
  in ``CORE_CHAT_TOOL_DEFINITIONS``, dynamic alias admission on Step 1, argument
  normalizers (with ``bool``/``OverflowError`` bounds and strict alias-key stripping),
  end-to-end inline Hermes ``<tool_call>`` execution in ``plan`` and ``manual`` modes
  with zero approval prompts, and SI ``/v1/models`` prompt-injected tool posture.
- Section 2.3: All 4 Wave-21 AST orphans wired in production (``def + attr occ >= 2``)
  and exercised end-to-end.
- Invariants: zero ``mmap`` audit events and ``runtime/server.py <= 23,739`` lines.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import permission_modes
from sonder_runtime.adapters import chat_run_backend, memory_store
from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
from sonder_runtime.adapters.task_store import LegacyTaskRepository
from sonder_runtime.application.chat.tool_loop import (
    ChatToolOutcome,
    ChatToolTurn,
    build_tool_turn_manifest,
)
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.session import SessionContinuityService
from sonder_runtime.application.session.checkpoint_privacy import (
    SessionCheckpointPrivacyService,
)
from sonder_runtime.application.tasks.use_cases import TaskService
from sonder_runtime.bootstrap import chat_tools_wiring
from sonder_runtime.domain.chat_tools import (
    CORE_CHAT_TOOL_DEFINITIONS,
    ChatToolRecord,
    _parse_json_object,
    chat_tools_payload,
    extract_inline_hermes_tool_calls,
    is_non_distillable_raw_tool_or_fallback_reply,
    normalize_orrery_tool_arguments,
)
from sonder_runtime.domain.common.errors import IntegrityFailure
from sonder_runtime.domain.resilience import resolve_tool_name
from sonder_runtime.domain.tools.builtin_traits import builtin_traits
from sonder_runtime.domain.tools.traits import TriState
from sonder_runtime.interfaces.http.client_tools import merge_client_tool_receipt
from sonder_runtime.interfaces.http.facades.model_catalog import (
    ROUTE_FIELD,
    SONDER_INFERENCE,
    annotate_model_rows,
)

_ROOT = Path(__file__).resolve().parent.parent


def _count_def_and_attr_occurrences(rel_root: str, name: str) -> int:
    root = _ROOT / rel_root
    files = [root] if root.is_file() else sorted(root.rglob("*.py"))
    count = 0
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
                or (isinstance(node, ast.Attribute) and node.attr == name)
            ):
                count += 1
    return count


class _RealModePolicy:
    def __init__(self, mode: str) -> None:
        self._mode = mode

    def current_mode(self) -> str:
        return self._mode

    def decide(
        self,
        name: str,
        *,
        interactive: bool = False,
        record: bool = False,
        surface: str = "",
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        return permission_modes.decide_for_caller(
            name,
            interactive=interactive,
            gate_control_exempt=False,
            surface=surface,
            record=record,
            mode=self._mode,
            arguments=arguments,
            traits=builtin_traits(name),
        )


def _make_recording_backend(
    mode: str,
    *,
    catalog: dict[str, dict[str, Any]] | None = None,
) -> tuple[chat_run_backend.ChatRunBackend, list[tuple[str, dict[str, Any]]], _RealModePolicy]:
    dispatched: list[tuple[str, dict[str, Any]]] = []
    policy = _RealModePolicy(mode=mode)

    def _dispatch(name: str, args: dict[str, Any], **_kw: Any) -> str:
        dispatched.append((name, dict(args)))
        return f"ok:{name}:{json.dumps(args, sort_keys=True)}"

    backend = chat_run_backend.ChatRunBackend(
        dispatch_agent_tool=_dispatch,
        catalog_provider=lambda: dict(catalog or {}),
        permission_policy=policy,
        blocked_tools=frozenset(),
    )
    return backend, dispatched, policy


# -- Section 2.1: Strict _parse_json_object & distillation hygiene ------------


def test_parse_json_object_strict_boundary_and_valid_repairs() -> None:
    # Reject non-object starts, valid non-dict JSON, nested tags, leading prose, trailing junk.
    for rejected in (
        "",
        "   ",
        '[{"name":"docs","arguments":{}}]',
        '"just a string"',
        "123",
        "true",
        "null",
        '<tool_call>{"name":"docs","arguments":{}}',
        'prose {"name":"docs","arguments":{}}',
        '{"name":"a"} trailing',
        '{"name":"a"}, {"name":"b"}',
    ):
        assert _parse_json_object(rejected) is None, f"should reject: {rejected!r}"

    # Inline extractor rejects all the same malformed bodies.
    for bad_tag in (
        '<tool_call>[{"name":"docs","arguments":{}}]</tool_call>',
        '<tool_call><tool_call>{"name":"docs","arguments":{}}</tool_call>',
        '<tool_call>prose {"name":"docs"}</tool_call>',
        '<tool_call>{"name":"a"} trailing</tool_call>',
    ):
        cleaned, calls = extract_inline_hermes_tool_calls(bad_tag)
        assert calls == [], f"should not extract: {bad_tag!r}"
        assert cleaned == bad_tag

    # Valid empty dict and valid JSON whose argument value contains <tool_call> / [...].
    assert _parse_json_object("{}") == {}
    embedded = (
        '{"name": "file_write", "arguments": '
        '{"path": "a.txt", "content": "<tool_call>[1]</tool_call>"}}'
    )
    assert _parse_json_object(embedded) == {
        "name": "file_write",
        "arguments": {"path": "a.txt", "content": "<tool_call>[1]</tool_call>"},
    }
    cleaned_ok, calls_ok = extract_inline_hermes_tool_calls(f"<tool_call>{embedded}</tool_call>")
    assert cleaned_ok == ""
    assert len(calls_ok) == 1
    assert calls_ok[0]["function"] == {
        "name": "file_write",
        "arguments": {"path": "a.txt", "content": "<tool_call>[1]</tool_call>"},
    }

    # Minor repairs inside {...} still succeed when stripped starts with '{' and ends with '}'.
    assert _parse_json_object('{"name": "docs",}') == {"name": "docs"}
    assert _parse_json_object("{'name': 'docs'}") == {"name": "docs"}


def test_distillation_guard_rejects_mixed_prose_and_mid_reply_note() -> None:
    rejected_replies = [
        'Sure! Let me check:\n<tool_call>{"name":"docs","arguments":{}}</tool_call>',
        "Thinking... <tool_call>[bad]</tool_call> done",
        'Partial dump:\n<tool_call>{"name":"docs","arguments":',
        "[Sonder note: fallback]",
        "Intro text.\n[Sonder note: response was truncated]",
    ]
    for text in rejected_replies:
        assert is_non_distillable_raw_tool_or_fallback_reply(text) is True, text

    assert is_non_distillable_raw_tool_or_fallback_reply("Ordinary verified answer.") is False
    assert is_non_distillable_raw_tool_or_fallback_reply(None) is False
    assert is_non_distillable_raw_tool_or_fallback_reply("   ") is False

    conn = memory_store.connect(":memory:")
    try:
        for idx, body in enumerate(rejected_replies):
            iid = f"int-bad-{idx}"
            conn.execute(
                "INSERT INTO interactions(id, task, retrieved_ctx, response, tier, ts) VALUES(?, ?, ?, ?, ?, ?)",
                (iid, "query", "", body, "fast", float(idx + 1)),
            )
        conn.execute(
            "INSERT INTO interactions(id, task, retrieved_ctx, response, tier, ts) VALUES(?, ?, ?, ?, ?, ?)",
            ("int-good", "query", "", "Verified plain-text answer.", "fast", 99.0),
        )
        conn.commit()
        for idx in range(len(rejected_replies)):
            res = memory_store.record_outcome_and_claim_lesson_distillation(
                conn, f"int-bad-{idx}", "copied", 0.85, source="caller",
            )
            assert res["claimed"] is False, f"int-bad-{idx} should not be distillable"
        good_res = memory_store.record_outcome_and_claim_lesson_distillation(
            conn, "int-good", "copied", 0.85, source="caller",
        )
        assert good_res["claimed"] is True
    finally:
        conn.close()


# -- Section 2.2: Read-only aliases, normalizers, dynamic admission, SI -----


def test_aliases_traits_and_core_file_find_definition() -> None:
    core_by_name = {d.name: d for d in CORE_CHAT_TOOL_DEFINITIONS}
    assert "file_find" in core_by_name
    assert set(core_by_name["file_find"].parameters["properties"]) == {
        "query", "root", "max_results", "include_ignored",
    }

    admitted = frozenset({"text_search", "file_find", "math_eval"})
    expected = {
        "search": "text_search",
        "ripgrep": "text_search",
        "grep": "text_search",
        "find": "file_find",
        "find_files": "file_find",
        "glob": "file_find",
        "math": "math_eval",
        "calc": "math_eval",
    }
    for alias, target in expected.items():
        resolved, _sug, aliased = resolve_tool_name(alias, admitted)
        assert resolved == target
        assert aliased is True

    for alias in ("search", "grep", "find_files", "glob", "find", "math", "calc"):
        traits = builtin_traits(alias)
        assert traits.read_only is TriState.TRUE, alias
        assert traits.destructive is TriState.FALSE, alias
        assert traits.idempotent is TriState.TRUE, alias
        assert traits.concurrency_safe is TriState.TRUE, alias
        assert traits.open_world is TriState.FALSE, alias


def test_normalize_orrery_read_only_arguments_and_bounds() -> None:
    # text_search: pattern/path/include/limit mapped & alias keys stripped.
    ts_norm = normalize_orrery_tool_arguments(
        "grep",
        "text_search",
        {"pattern": "TODO", "path": "src", "include": "*.py", "limit": 25},
    )
    assert ts_norm == {"query": "TODO", "root": "src", "glob": "*.py", "max_results": 25}

    # text_search: string regex maps to query & is stripped; boolean regex is preserved!
    ts_regex_str = normalize_orrery_tool_arguments("search", "text_search", {"regex": "foo.*bar"})
    assert ts_regex_str == {"query": "foo.*bar"}
    ts_regex_bool = normalize_orrery_tool_arguments(
        "grep", "text_search", {"query": "foo.*bar", "regex": True, "needle": "ignored", "dir": "pkg"},
    )
    assert ts_regex_bool == {"query": "foo.*bar", "regex": True, "root": "pkg"}

    # text_search: limit bounds, bool rejection, and OverflowError/non-finite safety.
    assert normalize_orrery_tool_arguments("search", "text_search", {"q": "x", "limit": 10**400}) == {
        "query": "x", "max_results": 500,
    }
    for bad_limit in (True, False, 0, -5, float("inf"), float("nan"), float("-inf")):
        out = normalize_orrery_tool_arguments("search", "text_search", {"q": "x", "limit": bad_limit})
        assert out == {"query": "x"}, f"bad limit leaked: {bad_limit!r} -> {out!r}"

    # file_find: never populates extra_roots; strips alias keys; bounds limit.
    ff_norm = normalize_orrery_tool_arguments(
        "find_files",
        "file_find",
        {"glob": "*.py", "directory": "tests", "limit": 10**400},
    )
    assert ff_norm == {"query": "*.py", "root": "tests", "max_results": 500}
    assert "extra_roots" not in ff_norm

    ff_bool_limit = normalize_orrery_tool_arguments(
        "glob", "file_find", {"name": "main.py", "path": ".", "limit": True},
    )
    assert ff_bool_limit == {"query": "main.py", "root": "."}

    # math_eval: expr/query/formula mapped & stripped.
    assert normalize_orrery_tool_arguments("math", "math_eval", {"expr": "2+2"}) == {"expression": "2+2"}
    assert normalize_orrery_tool_arguments("calc", "math_eval", {"query": "sqrt(9)"}) == {"expression": "sqrt(9)"}
    assert normalize_orrery_tool_arguments("math", "math_eval", {"formula": "3*7"}) == {"expression": "3*7"}


def test_dynamic_catalog_alias_admission_step1_and_blocked_guard() -> None:
    catalog = {
        "memory_search": {
            "description": "Search durable runtime memory.",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
        "file_delete": {
            "description": "Delete a file.",
            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
    backend, dispatched, policy = _make_recording_backend("manual", catalog=catalog)
    turn = ChatToolTurn(
        manifest=build_tool_turn_manifest(admitted_tools=["tool_search"], user_run_command=False, mode="manual"),
        backend=backend,
        permission_policy=policy,
        tools_payload=chat_tools_payload(allowed_names={"tool_search"}),
        allow_dynamic_catalog=True,
        blocked_tools=frozenset({"memory_search"}),
    )
    # Blocked alias target must NOT be resolved or dispatched.
    obs_blocked, _ = turn._run_tool_call(
        {"function": {"name": "search_memory", "arguments": {"query": "secret"}}},
        run_count=0,
    )
    assert dispatched == []
    assert "ERROR" in obs_blocked

    # Permitted dynamic alias resolves and executes on Step 1 without prior tool_search.
    turn_ok = ChatToolTurn(
        manifest=build_tool_turn_manifest(admitted_tools=["tool_search"], user_run_command=False, mode="manual"),
        backend=backend,
        permission_policy=policy,
        tools_payload=chat_tools_payload(allowed_names={"tool_search"}),
        allow_dynamic_catalog=True,
    )
    obs_ok, _ = turn_ok._run_tool_call(
        {"function": {"name": "search_memory", "arguments": {"query": "notes"}}},
        run_count=0,
    )
    assert obs_ok.startswith("ok:memory_search:")
    assert dispatched == [("memory_search", {"query": "notes"})]


def test_inline_hermes_orrery_readonly_aliases_zero_approvals_in_plan_and_manual() -> None:
    core_names = {d.name for d in CORE_CHAT_TOOL_DEFINITIONS}
    tools_payload = chat_tools_payload(allowed_names=core_names)
    hermes_content = "\n".join([
        '<tool_call>{"name": "search", "arguments": {"pattern": "TODO", "path": "src", "include": "*.py", "limit": 10}}</tool_call>',
        '<tool_call>{"name": "grep", "arguments": {"needle": "FIXME", "dir": "app"}}</tool_call>',
        '<tool_call>{"name": "find_files", "arguments": {"glob": "*.md", "path": "."}}</tool_call>',
        '<tool_call>{"name": "glob", "arguments": {"name": "pyproject.toml", "limit": 100000000000000000000000000000000000000000}}</tool_call>',
        '<tool_call>{"name": "math", "arguments": {"expr": "6*7"}}</tool_call>',
    ])
    for mode in ("plan", "manual"):
        backend, dispatched, policy = _make_recording_backend(mode)
        approvals: list[str] = []
        turn = ChatToolTurn(
            manifest=build_tool_turn_manifest(
                admitted_tools=sorted(core_names),
                user_run_command=False,
                mode=mode,
                dynamic_discovery=True,
            ),
            backend=backend,
            permission_policy=policy,
            tools_payload=tools_payload,
            allow_dynamic_catalog=True,
            wait_for_approval=lambda *a, _ap=approvals, **k: _ap.append(str(a)) or "denied",
        )
        step = {"i": 0}

        def _gen(
            _messages: list[dict[str, Any]],
            _tools: list[dict[str, Any]] | None = None,
            *,
            _step: dict[str, int] = step,
        ) -> dict[str, Any]:
            _step["i"] += 1
            if _step["i"] == 1:
                return {"message": {"role": "assistant", "content": hermes_content}, "meta": {"model": "orrery"}}
            return {"message": {"role": "assistant", "content": "All read-only calls completed."}, "meta": {"model": "orrery"}}

        outcome = turn.run(_gen, system="", prompt="run read-only alias checks")
        assert approvals == [], f"unexpected approvals in mode={mode}: {approvals}"
        assert outcome.content == "All read-only calls completed."
        assert [(r.tool, r.status) for r in outcome.records] == [
            ("text_search", "ok"),
            ("text_search", "ok"),
            ("file_find", "ok"),
            ("file_find", "ok"),
            ("math_eval", "ok"),
        ]
        assert dispatched == [
            ("text_search", {"query": "TODO", "root": "src", "glob": "*.py", "max_results": 10}),
            ("text_search", {"query": "FIXME", "root": "app"}),
            ("file_find", {"query": "*.md", "root": "."}),
            ("file_find", {"query": "pyproject.toml", "max_results": 500}),
            ("math_eval", {"expression": "6*7"}),
        ]


def test_si_prompt_injected_tools_posture_and_model_catalog_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SONDER_MODEL_BACKEND", "sonder-inference")
    monkeypatch.delenv("SONDER_CHAT_TOOL_MODELS", raising=False)

    for sonder_ext in (
        {"prompt_injected_tools_ready": True},
        {"server_prompt_injected_tools": True},
        {"tool_calling_posture": {"native_tools": True}},
        {"tool_calling_posture": {"server_prompt_injected_tools": True}},
    ):
        fake_server = SimpleNamespace(
            OLLAMA_POOL=None,
            _serve_target=lambda m, _s=False: (m, False, False, "general"),
            _runtime_installed_model_records=lambda _ext=sonder_ext: {"orrery": {"sonder": _ext}},
            _runtime_model_has_capability=lambda _m, _c, _r: False,
        )
        assert chat_tools_wiring._model_supports_tools(fake_server, "orrery") is True, sonder_ext

    # Negative: false or non-bool posture flags do not enable tools.
    for bad_ext in (
        {"prompt_injected_tools_ready": False},
        {"server_prompt_injected_tools": "true"},
        {"tool_calling_posture": {"native_tools": False, "server_prompt_injected_tools": 1}},
    ):
        fake_bad = SimpleNamespace(
            OLLAMA_POOL=None,
            _serve_target=lambda m, _s=False: (m, False, False, "general"),
            _runtime_installed_model_records=lambda _ext=bad_ext: {"orrery": {"sonder": _ext}},
            _runtime_model_has_capability=lambda _m, _c, _r: False,
        )
        assert chat_tools_wiring._model_supports_tools(fake_bad, "orrery") is False, bad_ext

    rows = [
        {"id": "orrery-pi", "object": "model", "owned_by": "local"},
        {"id": "orrery-posture", "object": "model", "owned_by": "local"},
        {"id": "orrery-bad-ctx", "object": "model", "owned_by": "local"},
        {"id": "ollama-plain", "object": "model", "owned_by": "local"},
    ]
    annotated = annotate_model_rows(
        rows,
        (),
        serve_target=lambda _r, _s: ("orrery-pi", False, False, "general"),
        bridge_provider=lambda _l, _c: SONDER_INFERENCE,
        gateway=None,
        catalog_records={
            "orrery-pi": {
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "resident": True,
                    "configured_ctx": 32768,
                    "fitted_ctx": 16384,
                    "prompt_injected_tools_ready": True,
                },
            },
            "orrery-posture": {
                "owned_by": "sonder_inference",
                "sonder": {
                    "backend": "llamacpp",
                    "tool_calling_posture": {"server_prompt_injected_tools": True},
                },
            },
            "orrery-bad-ctx": {
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "configured_ctx": True,
                    "fitted_ctx": 16_777_217,
                    "prompt_injected_tools_ready": "yes",
                },
            },
            "ollama-plain": {"owned_by": "ollama"},
        },
    )
    by_id = {row["id"]: row[ROUTE_FIELD] for row in annotated}
    assert by_id["orrery-pi"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "resident": True,
        "context_length": 16384,
        "configured_ctx": 32768,
        "fitted_ctx": 16384,
        "tool_calling": True,
        "prompt_injected_tools_ready": True,
    }
    assert by_id["orrery-posture"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "tool_calling": True,
        "tool_calling_posture": {"server_prompt_injected_tools": True},
    }
    assert by_id["orrery-bad-ctx"] == {"kind": "model", "provider": SONDER_INFERENCE}
    assert by_id["ollama-plain"] == {"kind": "model", "provider": "ollama"}


# -- Section 2.3: All 4 Wave-21 AST orphans wired & verified ----------------


def test_wave21_orphans_wired_and_behaving(tmp_path: Path) -> None:
    assert _count_def_and_attr_occurrences("sonder_runtime", "receipt_entries") >= 2
    assert _count_def_and_attr_occurrences("sonder_runtime", "unattended_refused_risks") >= 2
    assert _count_def_and_attr_occurrences("sonder_runtime", "is_current") >= 2
    assert _count_def_and_attr_occurrences("sonder_runtime", "task_ledger_critical_path") >= 2

    # 1. ChatToolOutcome.receipt_entries via merge_client_tool_receipt.
    rec = ChatToolRecord("call-1", "text_search", "ok", "workspace")
    outcome = ChatToolOutcome(content="done", records=(rec,))
    receipt_from_outcome: dict[str, Any] = {}
    merge_client_tool_receipt(
        receipt_from_outcome,
        tool_turn=outcome,
        slash_records=[],
        slash_handoffs=[],
    )
    assert receipt_from_outcome["tools"] == [rec.to_receipt()]

    receipt_from_turn: dict[str, Any] = {}
    merge_client_tool_receipt(
        receipt_from_turn,
        tool_turn=SimpleNamespace(records=[rec], client_handoffs=[]),
        slash_records=[],
        slash_handoffs=[],
    )
    assert receipt_from_turn["tools"] == [rec.to_receipt()]

    # 2. PermissionPolicyProvider.unattended_refused_risks via capabilities_payload.
    caps = chat_tools_wiring.capabilities_payload(
        {"authorized": True, "account": {"username": "alice", "role": "user"}},
        auth_mode="account",
        public_hosting=False,
        allow_registration=False,
        require_account=True,
        admin_authorized=False,
    )
    assert caps["unattended_refused_risks"] == sorted(permission_modes.UNATTENDED_REFUSED_RISKS)

    # 3. ProjectionCheckpoint.is_current via SessionCheckpointPrivacyService.load_checkpoint.
    repo = SQLiteSessionRepository(tmp_path / "sessions.db")
    ev = repo.append("sess-1", "message.received", {"content": "ok"})
    privacy_svc = SessionCheckpointPrivacyService(repo)
    continuity = SessionContinuityService(repo, privacy_svc)
    cp = continuity.checkpoint(
        "sess-1",
        context=local_owner_context(correlation_id="wave15y-cp", source="test"),
    )
    loaded = continuity.load_checkpoint("sess-1")
    assert loaded is not None
    assert loaded.is_current(source_sequence=ev.sequence, source_hash=ev.event_hash) is True
    assert loaded.digest() == cp.digest()
    with pytest.raises(IntegrityFailure, match="stale"):
        privacy_svc.load_checkpoint("sess-1", source_sequence=ev.sequence, source_hash="other-hash")

    # 4. TaskService.task_ledger_critical_path via TaskService.task_ledger_snapshot.
    conn = memory_store.connect(str(tmp_path / "tasks.db"))
    try:
        task_svc = TaskService(LegacyTaskRepository(conn), lambda: None)
        plan = task_svc.plan_tasks("goal", ["step-1", "step-2"], project="sonder")
        snap_default = task_svc.task_ledger_snapshot(plan.id)
        assert "critical_path" not in snap_default
        snap_cp = task_svc.task_ledger_snapshot(
            plan.id, include_critical_path=True, project="sonder", revision=3,
        )
        assert "critical_path" in snap_cp
        expected_cp = task_svc.task_ledger_critical_path(plan.id, project="sonder", revision=3)
        assert snap_cp["critical_path"] == expected_cp
    finally:
        conn.close()


def test_zero_mmap_and_server_py_line_ceiling() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)
    _ = normalize_orrery_tool_arguments("search", "text_search", {"pattern": "abc", "path": "."})
    _ = is_non_distillable_raw_tool_or_fallback_reply("clean prose")
    assert mmap_events == []

    server_lines = len((_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines())
    assert server_lines <= 23_739, f"runtime/server.py grew to {server_lines} lines"
