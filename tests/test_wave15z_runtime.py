"""Wave-15Z Runtime verification tests.

Covers:
- Deliverable 1: Wave-15Y polish items (builtin_traits aliases, text_search
  max_results schema, strict task_ledger revision/replan_count validation,
  single-fetch TaskService.task_ledger_snapshot -> task_ledger_critical_path,
  and linear O(n) multi-<tool_call> distillation rejection).
- Deliverable 2: file_read_range in CORE_CHAT_TOOL_DEFINITIONS, Orrery
  file-range & repo-inspection aliases/normalizers (including 10**400, bool,
  negative, inf/nan bounds), step-1 dynamic alias admission in plan/manual
  modes, and SI /v1/models + doctor tool_calling_posture projection.
- Deliverable 3: All 4 Wave-22 AST orphans wired in production and verified
  end-to-end (parse_tool_arguments, last_capability_probes, is_open,
  may_be_destructive).
- Invariants: zero mmap audit events and runtime/server.py <= 23,739 lines.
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
from sonder_runtime.adapters.inference.pool_model_catalog import (
    cached_model_capability_lines,
)
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.adapters.inference.sonder_inference_probe import (
    CapabilityProbeResult,
)
from sonder_runtime.adapters.task_store import LegacyTaskRepository
from sonder_runtime.application.chat.tool_loop import (
    ChatToolTurn,
    build_tool_turn_manifest,
)
from sonder_runtime.application.server_core import workspace_tools
from sonder_runtime.application.tasks.use_cases import TaskService
from sonder_runtime.bootstrap import chat_tools_wiring
from sonder_runtime.bootstrap.doctor_checks import reprompt_prediction_doctor_summary
from sonder_runtime.bootstrap.doctor_formatting import (
    format_reprompt_prediction_doctor_summary,
)
from sonder_runtime.domain.chat_tools import (
    CORE_CHAT_TOOL_DEFINITIONS,
    TOOL_BACKEND_WORKSPACE,
    chat_tools_payload,
    is_non_distillable_raw_tool_or_fallback_reply,
    normalize_orrery_tool_arguments,
)
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.domain.model_catalog import normalize_tool_calling_posture
from sonder_runtime.adapters.inspection.runtime_resilience import (
    runtime_resilience_check,
)
from sonder_runtime.domain.resilience import (
    GLOBAL_CIRCUIT_BREAKER,
    _COMMON_TOOL_ALIASES,
    resolve_tool_name,
)
from sonder_runtime.domain.tools.builtin_traits import builtin_traits
from sonder_runtime.domain.tools.traits import TriState
from sonder_runtime.interfaces.http.facades.model_catalog import (
    ROUTE_FIELD,
    SONDER_INFERENCE,
    annotate_model_rows,
)

_ROOT = Path(__file__).resolve().parent.parent


def _count_non_def_ast_refs(rel_root: str, name: str) -> int:
    root = _ROOT / rel_root
    files = [root] if root.is_file() else sorted(root.rglob("*.py"))
    count = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        if name not in text:
            continue
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == name:
                count += 1
            elif isinstance(node, ast.Attribute) and node.attr == name:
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
        catalog_provider=lambda: catalog or {},
        permission_policy=policy,
        blocked_tools=frozenset(),
    )
    return backend, dispatched, policy


# -- Deliverable 1: Wave-15Y polish items -----------------------------------


def test_builtin_traits_wave15z_aliases_are_read_only() -> None:
    for alias in ("ripgrep", "rg", "read_lines", "view_range", "git_status", "git_diff"):
        traits = builtin_traits(alias)
        assert traits.read_only is TriState.TRUE, alias
        assert traits.destructive is TriState.FALSE, alias
        assert traits.idempotent is TriState.TRUE, alias


def test_core_tool_schemas_text_search_max_results_and_file_read_range() -> None:
    by_name = {d.name: d for d in CORE_CHAT_TOOL_DEFINITIONS}

    text_search_props = by_name["text_search"].parameters["properties"]
    assert text_search_props["max_results"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 500,
        "default": 50,
    }

    frr = by_name["file_read_range"]
    assert frr.backend == TOOL_BACKEND_WORKSPACE
    params = frr.parameters
    assert params["required"] == ["path"]
    props = params["properties"]
    assert props["path"] == {"type": "string"}
    assert props["start_line"]["type"] == "integer"
    assert props["start_line"]["minimum"] == 1
    assert props["end_line"]["type"] == "integer"
    assert props["end_line"]["minimum"] == 1
    for secret_key in ("token", "approval", "extra_roots", "bypass", "developer_authorized"):
        assert secret_key not in props


@pytest.mark.parametrize("bad_value", [True, False, -1, -100, "2", 1.5])
def test_workspace_task_ledger_rejects_invalid_revision_and_replan_count(
    bad_value: object,
) -> None:
    called = False

    class _FakeTaskService:
        def task_ledger_snapshot(self, *_args: Any, **_kwargs: Any) -> dict[str, object]:
            nonlocal called
            called = True
            return {"ok": True}

    with pytest.raises(InvalidInput, match="revision"):
        workspace_tools.dispatch_scoped_task_tool(
            _FakeTaskService(),
            "task_ledger",
            {"goal_id": "g1", "revision": bad_value},
            account_scope="local",
            format_task=str,
            format_checklist=str,
            normalize_checklist_items=lambda x: x,
        )
    assert called is False

    with pytest.raises(InvalidInput, match="replan_count"):
        workspace_tools.dispatch_scoped_task_tool(
            _FakeTaskService(),
            "task_ledger",
            {"goal_id": "g1", "replan_count": bad_value},
            account_scope="local",
            format_task=str,
            format_checklist=str,
            normalize_checklist_items=lambda x: x,
        )
    assert called is False


def test_workspace_task_ledger_accepts_none_and_non_negative_ints() -> None:
    seen: list[dict[str, object]] = []

    class _FakeTaskService:
        def task_ledger_snapshot(self, goal_id: str, **kwargs: Any) -> dict[str, object]:
            seen.append({"goal_id": goal_id, **kwargs})
            return {"goal_id": goal_id, "revision": kwargs["revision"]}

    raw_default = workspace_tools.dispatch_scoped_task_tool(
        _FakeTaskService(),
        "task_ledger",
        {"goal_id": "g1", "revision": None, "replan_count": None},
        account_scope="local",
        format_task=str,
        format_checklist=str,
        normalize_checklist_items=lambda x: x,
    )
    assert json.loads(raw_default)["revision"] == 0
    assert seen[-1]["revision"] == 0
    assert seen[-1]["replan_count"] == 0

    raw_valid = workspace_tools.dispatch_scoped_task_tool(
        _FakeTaskService(),
        "task_ledger",
        {"goal_id": "g1", "revision": 7, "replan_count": 2},
        account_scope="local",
        format_task=str,
        format_checklist=str,
        normalize_checklist_items=lambda x: x,
    )
    assert json.loads(raw_valid)["revision"] == 7
    assert seen[-1]["revision"] == 7
    assert seen[-1]["replan_count"] == 2


def test_task_ledger_snapshot_reuses_ledger_without_double_fetch(tmp_path: Path) -> None:
    conn = memory_store.connect(str(tmp_path / "tasks_z.db"))
    try:
        svc = TaskService(LegacyTaskRepository(conn), lambda: None)
        plan = svc.plan_tasks("goal", ["a", "b"], project="sonder")

        ledger_calls = 0
        cp_calls = 0
        orig_ledger = svc.task_ledger
        orig_cp = svc.task_ledger_critical_path

        def _spy_ledger(*args: Any, **kwargs: Any) -> Any:
            nonlocal ledger_calls
            ledger_calls += 1
            return orig_ledger(*args, **kwargs)

        def _spy_cp(*args: Any, **kwargs: Any) -> Any:
            nonlocal cp_calls
            cp_calls += 1
            assert kwargs.get("ledger") is not None
            return orig_cp(*args, **kwargs)

        svc.task_ledger = _spy_ledger  # type: ignore[method-assign]
        svc.task_ledger_critical_path = _spy_cp  # type: ignore[method-assign]

        snap = svc.task_ledger_snapshot(
            plan.id, include_critical_path=True, project="sonder", revision=4,
        )
        assert "critical_path" in snap
        assert ledger_calls == 1
        assert cp_calls == 1

        # Direct standalone call still fetches ledger when omitted.
        direct_cp = orig_cp(plan.id, project="sonder", revision=4)
        assert snap["critical_path"] == direct_cp
        assert ledger_calls == 2
    finally:
        conn.close()


def test_is_non_distillable_multi_tool_call_linear_scan() -> None:
    # Literal mention of <tool_call> in prose followed later by unclosed <tool_call>{...
    mixed = 'Note: models emit the <tool_call> tag when invoking tools.\n<tool_call>{"name": "read_file"}'
    assert is_non_distillable_raw_tool_or_fallback_reply(mixed) is True

    # Literal prose mention without closing tag or leading '{' stays distillable.
    prose_only = "We discussed the literal <tool_call> token and another <tool_call> placeholder."
    assert is_non_distillable_raw_tool_or_fallback_reply(prose_only) is False

    # Many repeated <tool_call> tags with whitespace stay linear and catch trailing '{'.
    spam_clean = ("<tool_call>   " * 2000) + "done"
    spam_json = ("<tool_call>   " * 2000) + '<tool_call>  {"name": "text_search"}'
    assert is_non_distillable_raw_tool_or_fallback_reply(spam_clean) is False
    assert is_non_distillable_raw_tool_or_fallback_reply(spam_json) is True

    # Closed pair anywhere after first <tool_call> still rejected.
    closed_late = "First <tool_call> mention then <tool_call>payload</tool_call>"
    assert is_non_distillable_raw_tool_or_fallback_reply(closed_late) is True


# -- Deliverable 2: Orrery file-range / repo aliases + posture projection ---


def test_wave15z_aliases_and_normalizers() -> None:
    assert _COMMON_TOOL_ALIASES["read_lines"] == "file_read_range"
    assert _COMMON_TOOL_ALIASES["view_range"] == "file_read_range"
    assert _COMMON_TOOL_ALIASES["git_status"] == "repo_status"
    assert _COMMON_TOOL_ALIASES["git_diff"] == "repo_diff"
    assert _COMMON_TOOL_ALIASES["rg"] == "text_search"
    assert _COMMON_TOOL_ALIASES["ripgrep"] == "text_search"

    admitted = frozenset({"file_read_range", "repo_status", "repo_diff", "text_search"})
    assert resolve_tool_name("read_lines", admitted) == ("file_read_range", [], True)
    assert resolve_tool_name("view_range", admitted) == ("file_read_range", [], True)
    assert resolve_tool_name("git_status", admitted) == ("repo_status", [], True)
    assert resolve_tool_name("git-diff", admitted) == ("repo_diff", [], True)

    # file_read_range: path + start/end + from_line/to_line aliases stripped cleanly.
    assert normalize_orrery_tool_arguments(
        "view_range",
        "file_read_range",
        {"file_path": "src/a.py", "from_line": 10, "to_line": 40},
    ) == {"path": "src/a.py", "start_line": 10, "end_line": 40}

    assert normalize_orrery_tool_arguments(
        "read_lines",
        "file_read_range",
        {"filepath": "src/b.py", "start": 5, "end": 25},
    ) == {"path": "src/b.py", "start_line": 5, "end_line": 25}

    # file_read_range: offset + limit conversion.
    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"file": "src/c.py", "offset": 20, "limit": 15},
    ) == {"path": "src/c.py", "start_line": 20, "end_line": 34}

    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"path": "src/c.py", "limit": 12},
    ) == {"path": "src/c.py", "end_line": 12}

    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"path": "src/c.py", "offset": 10**400, "limit": 5},
    ) == {"path": "src/c.py", "start_line": 1_000_000, "end_line": 1_000_000}

    # Invalid bool / non-positive / sub-1.0 float / non-finite aliases dropped cleanly.
    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {
            "path": "src/d.py",
            "start": True,
            "end": -5,
            "offset": 0.5,
            "limit": float("nan"),
        },
    ) == {"path": "src/d.py"}
    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"path": "src/d.py", "offset": float("inf"), "limit": 0.9},
    ) == {"path": "src/d.py"}
    # Invalid explicit start_line prevents synthesizing end_line from limit.
    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"path": "src/d.py", "start_line": True, "limit": 10},
    ) == {"path": "src/d.py", "start_line": True}

    # Explicit start_line/end_line are never overwritten by aliases.
    assert normalize_orrery_tool_arguments(
        "file_read_range",
        "file_read_range",
        {"path": "src/e.py", "start_line": 3, "start": 99, "end_line": 8, "limit": 50},
    ) == {"path": "src/e.py", "start_line": 3, "end_line": 8}

    # repo_status: cwd/dir/directory/repo/path -> root, popped.
    assert normalize_orrery_tool_arguments(
        "git_status", "repo_status", {"cwd": "subrepo"},
    ) == {"root": "subrepo"}
    assert normalize_orrery_tool_arguments(
        "git_status", "repo_status", {"path": "other"},
    ) == {"root": "other"}
    assert normalize_orrery_tool_arguments(
        "git_status", "repo_status", {"directory": "dir_a", "root": "keep"},
    ) == {"root": "keep"}

    # repo_diff: root alias mapped; real schema field 'path' preserved!
    assert normalize_orrery_tool_arguments(
        "git_diff",
        "repo_diff",
        {"dir": "subrepo", "path": "src/main.py", "staged": True},
    ) == {"root": "subrepo", "path": "src/main.py", "staged": True}
    assert normalize_orrery_tool_arguments(
        "git_diff",
        "repo_diff",
        {"cwd": "subrepo", "file_path": "README.md"},
    ) == {"root": "subrepo", "path": "README.md"}


@pytest.mark.parametrize("mode", ["plan", "manual"])
def test_step1_dynamic_aliases_file_read_range_and_repo_tools_without_prompts(
    mode: str,
) -> None:
    catalog = {
        "repo_status": {
            "description": "Git status",
            "input_schema": {
                "type": "object",
                "properties": {"root": {"type": "string"}},
            },
        },
        "repo_diff": {
            "description": "Git diff",
            "input_schema": {
                "type": "object",
                "properties": {
                    "root": {"type": "string"},
                    "path": {"type": "string"},
                    "staged": {"type": "boolean"},
                },
            },
        },
    }
    backend, dispatched, policy = _make_recording_backend(mode, catalog=catalog)
    approvals: list[str] = []
    admitted = frozenset(d.name for d in CORE_CHAT_TOOL_DEFINITIONS)
    turn = ChatToolTurn(
        manifest=build_tool_turn_manifest(
            admitted_tools=sorted(admitted),
            user_run_command=False,
            mode=mode,
            dynamic_discovery=True,
        ),
        tools_payload=chat_tools_payload(allowed_names=admitted),
        backend=backend,
        permission_policy=policy,
        blocked_tools=frozenset(),
        allow_dynamic_catalog=True,
        wait_for_approval=lambda *a, **k: approvals.append(str(a)) or "denied",
    )
    hermes_content = "\n".join([
        '<tool_call>{"name":"read_lines","arguments":{"file_path":"a.py","offset":5,"limit":4}}</tool_call>',
        '<tool_call>{"name":"view_range","arguments":{"path":"b.py","start":10,"end":20}}</tool_call>',
        '<tool_call>{"name":"git_status","arguments":{"cwd":"."}}</tool_call>',
        '<tool_call>{"name":"git-diff","arguments":{"dir":".","file":"a.py","staged":true}}</tool_call>',
    ])
    step = {"i": 0}

    def _gen(
        _messages: list[dict[str, Any]],
        _tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        step["i"] += 1
        if step["i"] == 1:
            return {"message": {"role": "assistant", "content": hermes_content}}
        return {"message": {"role": "assistant", "content": "Done."}}

    outcome = turn.run(_gen, system="", prompt="inspect repo")
    assert approvals == []
    assert outcome.content == "Done."
    assert [(r.tool, r.status) for r in outcome.records] == [
        ("file_read_range", "ok"),
        ("file_read_range", "ok"),
        ("repo_status", "ok"),
        ("repo_diff", "ok"),
    ]
    assert dispatched == [
        ("file_read_range", {"path": "a.py", "start_line": 5, "end_line": 8}),
        ("file_read_range", {"path": "b.py", "start_line": 10, "end_line": 20}),
        ("repo_status", {"root": "."}),
        ("repo_diff", {"root": ".", "path": "a.py", "staged": True}),
    ]


def test_tool_calling_posture_projection_catalog_and_doctor() -> None:
    assert normalize_tool_calling_posture(
        {"mode": "Prompt Injected", "structured_grammar": True},
    ) == {"mode": "prompt_injected", "structured_grammar": True}
    assert normalize_tool_calling_posture(
        {"mode": "backend_native", "structured_grammar": False},
    ) == {"mode": "backend_native", "structured_grammar": False}
    for rejected_mode in (
        "http://127.0.0.1:11439",
        "C:\\secret\\path",
        "hf_secretToken123456",
        "npm_secretToken123456",
        "xai-secretToken123456",
        "gsk_secretToken123456",
        "sk-proj-secret1234567890",
        "custom_unknown_mode",
    ):
        assert normalize_tool_calling_posture({"mode": rejected_mode}) is None, rejected_mode
    assert normalize_tool_calling_posture(
        {"mode": "http://127.0.0.1:11439", "structured_grammar": "yes"},
    ) is None
    assert normalize_tool_calling_posture(
        {"mode": "C:\\secret\\path", "structured_grammar": 1},
    ) is None
    assert normalize_tool_calling_posture(
        {"mode": "x" * 100, "structured_grammar": False},
    ) == {"structured_grammar": False}

    rows = [
        {"id": "orrery-posture-full", "object": "model", "owned_by": "local"},
        {"id": "orrery-posture-legacy", "object": "model", "owned_by": "local"},
        {"id": "orrery-posture-bad", "object": "model", "owned_by": "local"},
    ]
    annotated = annotate_model_rows(
        rows,
        ("General", "general"),
        serve_target=lambda _r, _s: ("orrery", False, False, "general"),
        bridge_provider=lambda _l, _c: SONDER_INFERENCE,
        gateway=None,
        catalog_records={
            "orrery-posture-full": {
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "tool_calling_posture": {
                        "mode": "server_prompt_injected",
                        "structured_grammar": True,
                        "server_prompt_injected_tools": True,
                    },
                },
            },
            "orrery-posture-legacy": {
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "tool_calling_posture": {"server_prompt_injected_tools": True},
                },
            },
            "orrery-posture-bad": {
                "owned_by": "sonder-inference",
                "sonder": {
                    "backend": "llamacpp",
                    "tool_calling_posture": {
                        "mode": "sk-proj-secret1234567890",
                        "structured_grammar": "true",
                    },
                },
            },
        },
    )
    by_id = {row["id"]: row[ROUTE_FIELD] for row in annotated}
    assert by_id["orrery-posture-full"]["tool_calling"] is True
    assert by_id["orrery-posture-full"]["tool_calling_posture"] == {
        "mode": "server_prompt_injected",
        "structured_grammar": True,
        "server_prompt_injected_tools": True,
    }
    assert by_id["orrery-posture-legacy"] == {
        "kind": "model",
        "provider": SONDER_INFERENCE,
        "tool_calling": True,
        "tool_calling_posture": {"server_prompt_injected_tools": True},
    }
    assert "tool_calling_posture" not in by_id["orrery-posture-bad"]
    assert by_id["orrery-posture-bad"] == {"kind": "model", "provider": SONDER_INFERENCE}

    # Doctor projection via supplied health_payload (keeps prediction_reprompt_status closed).
    doc = {
        "models": [
            {
                "id": "orrery",
                "sonder": {
                    "tool_calling_posture": {
                        "mode": "prompt_injected",
                        "structured_grammar": True,
                    },
                },
            },
        ],
    }
    summary = reprompt_prediction_doctor_summary(health_payload=doc)
    assert summary["si_tool_calling_posture"] == {
        "mode": "prompt_injected",
        "structured_grammar": True,
    }
    rendered = format_reprompt_prediction_doctor_summary(summary, as_json=False)
    assert "SI Tool Posture: mode=prompt_injected structured_grammar=True" in rendered
    rendered_json = json.loads(format_reprompt_prediction_doctor_summary(summary, as_json=True))
    assert rendered_json["si_tool_calling_posture"] == {
        "mode": "prompt_injected",
        "structured_grammar": True,
    }

    # When absent, key is omitted cleanly.
    plain_summary = reprompt_prediction_doctor_summary(health_payload={})
    assert "si_tool_calling_posture" not in plain_summary


# -- Deliverable 3: All 4 Wave-22 AST orphans wired & verified --------------


def test_wave22_orphans_wired_and_exercised(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _count_non_def_ast_refs("sonder_runtime", "parse_tool_arguments") >= 1
    assert _count_non_def_ast_refs("sonder_runtime", "last_capability_probes") >= 1
    assert _count_non_def_ast_refs("sonder_runtime", "is_open") >= 1
    assert _count_non_def_ast_refs("sonder_runtime", "may_be_destructive") >= 1

    # 1. parse_tool_arguments via record_work_run_pending_refusal (including JSON string args).
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        chat_tools_wiring.http_work_runs,
        "set_narration",
        lambda run_id, **kwargs: captured.append({"run_id": run_id, **kwargs}),
    )
    chat_tools_wiring.record_work_run_pending_refusal(
        "run-1",
        SimpleNamespace(reason="needs_approval"),
        "file_write",
        '{"path": "demo.txt", "content": "hi"}',
        refusal_receipt_fn=lambda _d, **_kw: {"status": "pending"},
    )
    assert len(captured) == 1
    assert "demo.txt" in captured[0]["pending_refusal"]["detail"]

    # 2. SonderInferenceProtocolProbe.last_capability_probes via probe_active_capabilities.
    import importlib

    probe_mod = importlib.import_module(
        "sonder_runtime.adapters.inference.sonder_inference_probe"
    )
    sample_res = CapabilityProbeResult("embeddings", True, True, "embeddings_passed", 768)
    stale_res = CapabilityProbeResult("embeddings", True, False, "stale_cached", None)

    class _FakeProbe:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._last: dict[str, CapabilityProbeResult] = {"embeddings": stale_res}

        def probe_single_capability(self, _cap: str, **_kw: Any) -> CapabilityProbeResult:
            return sample_res

        def probe_capabilities(self, **_kw: Any) -> dict[str, CapabilityProbeResult]:
            return {"embeddings": sample_res}

        @property
        def last_capability_probes(self) -> dict[str, CapabilityProbeResult]:
            return dict(self._last)

    monkeypatch.setattr(probe_mod, "SonderInferenceProtocolProbe", _FakeProbe)
    gw = SonderInferenceGateway(
        config=SonderInferenceConfig(base_url="http://127.0.0.1:18399", model="default"),
        get_transport=lambda *_a, **_kw: (503, {"error": "down"}),
    )
    # Fresh results take precedence over stale pre-populated last_capability_probes.
    sub = gw.probe_active_capabilities(
        identity_reader=lambda: None,  # type: ignore[arg-type,return-value]
        capabilities=["embeddings"],
    )
    assert sub == {"embeddings": sample_res}
    full = gw.probe_active_capabilities(
        identity_reader=lambda: None,  # type: ignore[arg-type,return-value]
    )
    assert full == {"embeddings": sample_res}

    # 3. CircuitBreaker.is_open via runtime_resilience_check.
    cb_key = "test_wave15z_tool"
    GLOBAL_CIRCUIT_BREAKER.record_success(cb_key)
    try:
        for _ in range(4):
            GLOBAL_CIRCUIT_BREAKER.record_failure(cb_key)
        report_open = runtime_resilience_check()
        assert report_open["healthy"] is False
        assert any(cb_key in rec for rec in report_open["recommendations"])
    finally:
        GLOBAL_CIRCUIT_BREAKER.record_success(cb_key)
    report_clean = runtime_resilience_check()
    assert not any(cb_key in rec for rec in report_clean["recommendations"])

    # 4. ToolTraits.may_be_destructive via ChatToolTurn safe-retry guard.
    assert builtin_traits("text_search").may_be_destructive is False
    assert builtin_traits("file_delete").may_be_destructive is True

    # Regression test for R1 BLOCKING #1: pool_model_catalog preserves whitespace/case keys.
    ws_snap = SimpleNamespace(
        healthy=True,
        origin="http://127.0.0.1:11434",
        models=(" qwen3:8b ", "   ", "Qwen:8b", "qwen:8b"),
        loaded_models=(),
        model_contexts={},
        supports_tools={},
        model_active_billions={},
    )
    ws_pool = SimpleNamespace(enabled=True, snapshots=lambda: (ws_snap,))
    cap_lines = cached_model_capability_lines(ws_pool)
    assert any(" qwen3:8b :" in line for line in cap_lines)
    assert any("Qwen:8b:" in line for line in cap_lines)
    assert any("qwen:8b:" in line for line in cap_lines)


def test_zero_mmap_and_server_py_line_ceiling() -> None:
    mmap_events: list[str] = []

    def _audit(event: str, _args: tuple[object, ...]) -> None:
        if "mmap" in event.lower():
            mmap_events.append(event)

    sys.addaudithook(_audit)
    _ = normalize_orrery_tool_arguments(
        "view_range", "file_read_range", {"file": "a.py", "offset": 1, "limit": 5},
    )
    _ = normalize_tool_calling_posture({"mode": "native", "structured_grammar": True})
    _ = is_non_distillable_raw_tool_or_fallback_reply("ordinary reply")
    assert mmap_events == []

    server_lines = len((_ROOT / "runtime" / "server.py").read_text(encoding="utf-8").splitlines())
    assert server_lines <= 23_739, f"runtime/server.py grew to {server_lines} lines"
