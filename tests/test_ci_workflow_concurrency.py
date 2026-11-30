"""Verify top-level concurrency cancellation on CI and build-apps workflows."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _load_workflow(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))


def _eval_expr(expr: str, ctx: dict[str, object]) -> object:
    expr = expr.strip()
    if "==" in expr:
        left, right = [part.strip() for part in expr.split("==", 1)]
        return _eval_expr(left, ctx) == _eval_expr(right, ctx)
    if "||" in expr:
        for part in expr.split("||"):
            val = _eval_expr(part, ctx)
            if val:
                return val
        return ""
    if (expr.startswith("'") and expr.endswith("'")) or (expr.startswith('"') and expr.endswith('"')):
        return expr[1:-1]
    return ctx.get(expr, "")


def _render_gha(template: object, ctx: dict[str, object]) -> object:
    if not isinstance(template, str):
        return template
    full_match = re.fullmatch(r"\$\{\{\s*([^}]+?)\s*\}\}", template.strip())
    if full_match:
        return _eval_expr(full_match.group(1), ctx)
    return re.sub(
        r"\$\{\{\s*([^}]+?)\s*\}\}",
        lambda m: str(_eval_expr(m.group(1), ctx)),
        template,
    )


def test_ci_and_build_apps_define_pr_cancelling_concurrency_groups():
    for name in ("ci.yml", "build-apps.yml"):
        workflow = _load_workflow(name)
        concurrency = workflow.get("concurrency")
        assert isinstance(concurrency, dict), f"{name} must define top-level concurrency"
        group = concurrency.get("group")
        cancel = concurrency.get("cancel-in-progress")
        assert isinstance(group, str) and group.strip(), f"{name} missing concurrency.group"
        assert cancel is not None, f"{name} missing concurrency.cancel-in-progress"

        pr_ctx = {
            "github.workflow": workflow["name"],
            "github.event_name": "pull_request",
            "github.event.pull_request.number": 42,
            "github.ref": "refs/pull/42/merge",
        }
        assert _render_gha(cancel, pr_ctx) is True, f"{name} must cancel superseded PR runs"
        pr_group_42 = _render_gha(group, pr_ctx)
        pr_group_43 = _render_gha(group, {**pr_ctx, "github.event.pull_request.number": 43})
        assert pr_group_42 != pr_group_43, f"{name} PR concurrency groups must isolate PRs"

        main_ctx = {
            "github.workflow": workflow["name"],
            "github.event_name": "push",
            "github.event.pull_request.number": "",
            "github.ref": "refs/heads/main",
        }
        assert _render_gha(cancel, main_ctx) is False, f"{name} must not cancel main pushes"

        tag_ctx = {
            "github.workflow": workflow["name"],
            "github.event_name": "push",
            "github.event.pull_request.number": "",
            "github.ref": "refs/tags/app-v1.2.3",
        }
        assert _render_gha(cancel, tag_ctx) is False, f"{name} must not cancel tag release builds"


def test_ci_workflow_call_group_does_not_collide_with_build_apps_caller():
    ci = _load_workflow("ci.yml")
    build_apps = _load_workflow("build-apps.yml")
    assert isinstance(ci.get("concurrency"), dict)
    assert isinstance(build_apps.get("concurrency"), dict)

    # When build-apps.yml calls ci.yml via workflow_call on a release tag,
    # github.workflow evaluates to the caller's workflow name ("build-apps").
    caller_ctx = {
        "github.workflow": build_apps["name"],
        "github.event_name": "push",
        "github.event.pull_request.number": "",
        "github.ref": "refs/tags/app-v1.2.3",
    }
    caller_group = _render_gha(build_apps["concurrency"]["group"], caller_ctx)
    called_group = _render_gha(ci["concurrency"]["group"], caller_ctx)
    assert called_group != caller_group, (
        "ci.yml concurrency group must not collide with its build-apps.yml caller "
        f"(both rendered to {called_group!r})"
    )
    assert _render_gha(ci["concurrency"]["cancel-in-progress"], caller_ctx) is False
