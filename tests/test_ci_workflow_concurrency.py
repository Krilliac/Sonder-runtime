"""Verify top-level concurrency groups on the CI and build-apps workflows.

The workflow files are read as text (no PyYAML dependency in CI).
"""
from __future__ import annotations

import re
from pathlib import Path

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _text(name: str) -> str:
    return (_WORKFLOWS / name).read_text(encoding="utf-8")


def _concurrency(name: str) -> tuple[str, str, str]:
    """Return (workflow name, group expression, cancel-in-progress expression)."""
    text = _text(name)
    wf_name = re.search(r"^name:\s*(\S.*?)\s*$", text, re.M).group(1)
    block = re.search(r"^concurrency:\r?\n((?:[ \t]+.*\n|[ \t]*\r?\n)+)", text, re.M)
    assert block, f"{name} must define top-level concurrency"
    body = block.group(1)
    group = re.search(r"^[ \t]+group:\s*(.+?)\s*$", body, re.M)
    cancel = re.search(r"^[ \t]+cancel-in-progress:\s*(.+?)\s*$", body, re.M)
    assert group, f"{name} missing concurrency.group"
    assert cancel, f"{name} missing concurrency.cancel-in-progress"
    return wf_name, group.group(1), cancel.group(1)


def _split_top(expr: str, op: str) -> list[str]:
    """Split on ``op`` outside of single-quoted strings."""
    parts, buf, quote, i = [], "", False, 0
    while i < len(expr):
        ch = expr[i]
        if ch == "'":
            quote = not quote
        if not quote and expr.startswith(op, i):
            parts.append(buf)
            buf = ""
            i += len(op)
            continue
        buf += ch
        i += 1
    parts.append(buf)
    return parts


def _eval_expr(expr: str, ctx: dict[str, object]) -> object:
    """Evaluate a GitHub expression: ``||`` < ``&&`` < ``==`` precedence."""
    expr = expr.strip()
    parts = _split_top(expr, "||")
    if len(parts) > 1:
        val: object = ""
        for part in parts:
            val = _eval_expr(part, ctx)
            if val:
                return val
        return val
    parts = _split_top(expr, "&&")
    if len(parts) > 1:
        val = ""
        for part in parts:
            val = _eval_expr(part, ctx)
            if not val:
                return val
        return val
    parts = _split_top(expr, "==")
    if len(parts) == 2:
        return _eval_expr(parts[0], ctx) == _eval_expr(parts[1], ctx)
    if len(parts) > 2:
        raise AssertionError(f"unsupported chained == in {expr!r}")
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1]
    return ctx.get(expr, "")


def _render_gha(template: str, ctx: dict[str, object]) -> object:
    full_match = re.fullmatch(r"\$\{\{\s*((?:(?!\}\}).)+?)\s*\}\}", template.strip())
    if full_match:
        return _eval_expr(full_match.group(1), ctx)
    return re.sub(
        r"\$\{\{\s*((?:(?!\}\}).)+?)\s*\}\}",
        lambda m: str(_eval_expr(m.group(1), ctx)),
        template,
    )


def _pr_ctx(workflow: str, number: int, run_id: int) -> dict[str, object]:
    return {
        "github.workflow": workflow,
        "github.event_name": "pull_request",
        "github.event.pull_request.number": number,
        "github.ref": f"refs/pull/{number}/merge",
        "github.run_id": run_id,
    }


def _push_ctx(workflow: str, ref: str, run_id: int) -> dict[str, object]:
    return {
        "github.workflow": workflow,
        "github.event_name": "push",
        "github.event.pull_request.number": "",
        "github.ref": ref,
        "github.run_id": run_id,
    }


def test_evaluator_precedence():
    ctx = {"a": "x", "b": "", "c": "z"}
    # && binds tighter than ||, == tighter than &&.
    assert _eval_expr("b || a && c", ctx) == "z"
    assert _eval_expr("a == 'x' && c", ctx) == "z"
    assert _eval_expr("a == 'y' && c || 'fallback'", ctx) == "fallback"
    assert _eval_expr("'a||b' == 'a||b'", ctx) is True


def test_ci_and_build_apps_cancel_only_superseded_pr_runs():
    for name in ("ci.yml", "build-apps.yml"):
        wf, group, cancel = _concurrency(name)
        pr = _pr_ctx(wf, 42, 1001)
        assert _render_gha(cancel, pr) is True, f"{name} must cancel superseded PR runs"

        # Two pushes to the same PR share a group (so the older is cancelled).
        assert _render_gha(group, pr) == _render_gha(group, _pr_ctx(wf, 42, 1002)), (
            f"{name} same-PR runs must share a group"
        )
        assert _render_gha(group, pr) != _render_gha(group, _pr_ctx(wf, 43, 1003)), (
            f"{name} PR concurrency groups must isolate PRs"
        )

        for ref in ("refs/heads/main", "refs/tags/app-v1.2.3"):
            first = _push_ctx(wf, ref, 2001)
            second = _push_ctx(wf, ref, 2002)
            assert _render_gha(cancel, first) is False, f"{name} must not cancel {ref} runs"
            assert _render_gha(group, first) != _render_gha(group, second), (
                f"{name}: two {ref} runs must not share a group, or a pending run is dropped"
            )


def test_ci_workflow_call_group_does_not_collide_with_build_apps_caller():
    _ci_name, ci_group, ci_cancel = _concurrency("ci.yml")
    ba_name, ba_group, _ba_cancel = _concurrency("build-apps.yml")

    # When build-apps.yml calls ci.yml via workflow_call on a release tag,
    # github.workflow evaluates to the caller's workflow name and run_id is shared.
    caller_ctx = _push_ctx(ba_name, "refs/tags/app-v1.2.3", 3001)
    caller_group = _render_gha(ba_group, caller_ctx)
    called_group = _render_gha(ci_group, caller_ctx)
    assert called_group != caller_group, (
        "ci.yml concurrency group must not collide with its build-apps.yml caller "
        f"(both rendered to {called_group!r})"
    )
    assert _render_gha(ci_cancel, caller_ctx) is False
