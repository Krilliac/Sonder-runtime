import json
import threading

import sonder_runtime.adapters.observability.activity_tracker as activity_tracker
import memory_store
import server


def _inventory_result(root="workspace"):
    return {
        "root": root,
        "files": 3,
        "directories": 1,
        "bytes": 123,
        "entries_scanned": 4,
        "elapsed_ms": 2,
        "skipped_entries": 1,
        "skipped_by_reason": {"ignored_directory": 1},
        "skipped_examples": [],
        "truncated": False,
        "truncation_reason": "",
        "manifests": ["pyproject.toml"],
        "extensions": [{"extension": ".py", "files": 2, "bytes": 100}],
        "largest_files": [{"relative": "server.py", "bytes": 80}],
        "top_areas": [{"path": ".", "files": 3, "bytes": 123}],
        "files_seen": 3,
        "directories_seen": 1,
    }


def test_workspace_inventory_is_exposed_to_commands_agents_and_activity(monkeypatch):
    activity_tracker.reset_for_tests()
    calls = []

    def fake_inventory(path, **kwargs):
        calls.append((path, kwargs))
        return _inventory_result(path)

    monkeypatch.setattr(server.workbench, "workspace_inventory", fake_inventory)

    with activity_tracker.response_span("inventory", "inspect workspace"):
        output = server.control_command("/inventory src")
    dispatched = server._agent_dispatch(
        "workspace_inventory",
        {"path": "src", "max_entries": 99, "timeout_seconds": 1},
    )

    assert "workspace inventory: src" in output
    assert "pyproject.toml" in output
    assert "workspace inventory: src" in dispatched
    assert calls[-1][1]["max_entries"] == 99
    actions = [
        row for row in activity_tracker.latest()["events"]
        if row.get("kind") == "tool_call"
    ]
    assert actions[0]["title"] == "Inventoried Workspace"


def test_checklist_lifecycle_persists_order_and_parent_status(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "checklist.db"))

    created = server.checklist_create(
        "Ship workbench",
        json.dumps(["Inspect files", {"title": "Run tests", "detail": "focused"}]),
        project="sonder",
    )
    checklist_id = created.splitlines()[0].rsplit(" ", 1)[-1]

    first = server.checklist_update(checklist_id, "1", "done", "inspected")
    final = server.checklist_update(checklist_id, "2", "done", "passed")

    assert "[x] 1. Inspect files" in first
    assert "[done] 2/2 complete" in final
    assert final.index("Inspect files") < final.index("Run tests")


def test_checklist_create_preserves_activity_projection_and_event_order(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "activity.db"))
    activity_tracker.reset_for_tests()
    with activity_tracker.response_span("checklist", "create visible plan"):
        output = server.checklist_create("Visible", json.dumps(["inspect"]))

    response = activity_tracker.latest()
    assert output.startswith("sonder checklist ")
    assert response["checklist"]["summary"] == "0/1 complete"
    assert response["checklist"]["items"][0]["title"] == "inspect"
    relevant = [
        row["kind"] for row in response["events"]
        if row["kind"] in ("tool_call", "checklist")
    ]
    assert relevant[-2:] == [
        "tool_call", "checklist",
    ]


def test_checklist_show_and_update_preserve_legacy_activity_order(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "activity-order.db"))
    created = server.checklist_create("Visible", json.dumps(["inspect"]))
    checklist_id = created.split("\n", 1)[0].split()[-1]

    activity_tracker.reset_for_tests()
    with activity_tracker.response_span("checklist", "show visible plan"):
        shown = server.checklist_show(checklist_id)
    show_events = [
        row["kind"] for row in activity_tracker.latest()["events"]
        if row["kind"] in ("tool_call", "checklist")
    ]
    assert shown.startswith("sonder checklist ")
    assert show_events[-2:] == ["checklist", "tool_call"]

    activity_tracker.reset_for_tests()
    with activity_tracker.response_span("checklist", "update visible plan"):
        updated = server.checklist_update(checklist_id, "1", "done")
    update_events = [
        row["kind"] for row in activity_tracker.latest()["events"]
        if row["kind"] in ("tool_call", "checklist")
    ]
    assert "1/1 complete" in updated
    assert update_events[-2:] == ["tool_call", "checklist"]


def test_checklist_rejects_all_invalid_items_before_writing(monkeypatch, tmp_path):
    db_path = tmp_path / "atomic.db"
    monkeypatch.setattr(server, "_DB_PATH", str(db_path))

    result = server.checklist_create("Atomic", json.dumps(["valid", ""]))

    assert result.startswith("ERROR: checklist item titles cannot be empty")
    conn = memory_store.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        conn.close()


def test_checklist_validation_still_precedes_database_open(monkeypatch):
    opened = []
    monkeypatch.setattr(server, "_open_db", lambda: opened.append(True))
    result = server.checklist_create("Atomic", json.dumps(["valid", ""]))
    assert result.startswith("ERROR: checklist item titles cannot be empty")
    assert opened == []


def test_checklist_late_write_failure_preserves_legacy_partial_rows(
    monkeypatch, tmp_path,
):
    db_path = tmp_path / "partial.db"
    monkeypatch.setattr(server, "_DB_PATH", str(db_path))
    original = memory_store.create_task
    calls = 0

    def fail_third_create(conn, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("injected child failure")
        return original(conn, *args, **kwargs)

    monkeypatch.setattr(memory_store, "create_task", fail_third_create)
    result = server.checklist_create("Partial", json.dumps(["first", "second"]))
    assert result == "ERROR: injected child failure"
    conn = memory_store.connect(str(db_path))
    try:
        rows = conn.execute("SELECT title FROM tasks ORDER BY rowid").fetchall()
        assert [row[0] for row in rows] == ["Partial", "first"]
    finally:
        conn.close()


def test_workbench_agent_forces_validation_after_mutation(monkeypatch, tmp_path, without_standing):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "agent.db"))
    decisions = [
        '{"tool":"directory_tree","args":{"path":"."}}',
        '{"tool":"file_write","args":{"path":"demo.py","content":"print(1)"}}',
        '{"final":"done too early"}',
        '{"tool":"script_run","args":{"path":"demo.py"}}',
        '{"final":"created and validated demo.py"}',
    ]
    prompts = []

    def fake_generate(prompt, history=None):
        prompts.append(prompt)
        return decisions.pop(0)

    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: fake_generate)
    monkeypatch.setattr(
        server,
        "_agent_dispatch_observed",
        lambda tool, args, allow_web=True, read_only=False, project="", allow_location=False: (
            "directory tree: workspace"
            if tool == "directory_tree"
            else "file write\n  action: created"
            if tool == "file_write"
            else "script run\n  ok: True\n  returncode: 0"
        ),
    )

    result = server._agent_impl(
        "create and run demo.py",
        max_steps=5,
        auto_checklist=True,
        project="sonder",
    )

    assert without_standing(result) == "created and validated demo.py"
    assert "HOST REQUIREMENT" in prompts[3]
    conn = memory_store.connect(server._DB_PATH)
    try:
        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM tasks WHERE parent_id <> '' ORDER BY rowid"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert statuses == ["done", "done", "done", "done"]


def test_nested_agent_report_uses_current_response_not_stale_latest(monkeypatch):
    activity_tracker.reset_for_tests()
    monkeypatch.setattr(server, "_agent_impl", lambda *a, **k: "nested result")

    with activity_tracker.response_span("http", "do work"):
        output = server.agent("do work", checklist=False)

    assert "nested result" in output
    assert "result: complete" in output
    assert "response: r000" in output
    assert "unavailable" not in output


def test_loop_dispatch_supports_workbench_actions(monkeypatch):
    monkeypatch.setattr(server, "directory_tree", lambda **kwargs: "tree ok")
    monkeypatch.setattr(server, "workspace_inventory", lambda **kwargs: "inventory ok")

    result = server._loop_dispatch({"type": "directory_tree", "path": "."})
    inventory = server._loop_dispatch({"type": "workspace_inventory", "path": "."})

    assert result["ok"] is True
    assert result["type"] == "directory_tree"
    assert result["output"] == "tree ok"
    assert inventory["ok"] is True
    assert inventory["output"] == "inventory ok"


def test_loop_dispatch_supports_weather_and_consent_gated_location(monkeypatch):
    monkeypatch.setattr(
        server, "weather_lookup",
        lambda location, forecast_days=3, units="auto": (
            f"weather:{location}:{forecast_days}:{units}"
        ),
    )
    monkeypatch.setattr(
        server, "approximate_location_lookup",
        lambda consent=False: "location:allowed" if consent else "ERROR: consent",
    )

    weather = server._loop_dispatch({
        "type": "weather_lookup", "location": "Chicago", "forecast_days": 2,
    })
    denied = server._loop_dispatch({"type": "approximate_location_lookup"})
    allowed = server._loop_dispatch({
        "type": "approximate_location_lookup", "consent": True,
    })

    assert weather["ok"] is True
    assert weather["output"] == "weather:Chicago:2:auto"
    assert denied["ok"] is False
    assert allowed["output"] == "location:allowed"


def test_loop_dispatch_supports_fleet_capacity_and_cancellation(monkeypatch):
    capacity_calls = []
    monkeypatch.setattr(
        server, "master_capacity",
        lambda requested_agents=0, **kwargs: (
            capacity_calls.append((requested_agents, kwargs))
            or f"capacity:{requested_agents}:{kwargs.get('worker_cap', 0)}"
        ),
    )
    monkeypatch.setattr(
        server, "master_cancel", lambda agent_id: f"cancel:{agent_id}",
    )
    monkeypatch.setattr(
        server, "master_retry", lambda agent_id, tier="": f"retry:{agent_id}:{tier}",
    )

    capacity = server._loop_dispatch({
        "type": "master_capacity", "requested_agents": 20,
    })
    capped_capacity = server._loop_dispatch({
        "type": "master_capacity", "requested_agents": 20, "worker_cap": 24,
    })
    cancelled = server._loop_dispatch({
        "type": "master_cancel", "agent_id": "all",
    })
    retried = server._loop_dispatch({
        "type": "master_retry", "agent_id": "master-old", "tier": "code",
    })

    assert capacity["ok"] is True
    assert capacity["output"] == "capacity:20:0"
    assert capacity_calls[0] == (20, {})
    assert capped_capacity["output"] == "capacity:20:24"
    assert capacity_calls[1] == (20, {"worker_cap": 24})
    assert cancelled["ok"] is True
    assert cancelled["output"] == "cancel:all"
    assert retried["ok"] is True
    assert retried["output"] == "retry:master-old:code"


def test_validation_must_cover_persistent_mutation_path():
    mutations = [{
        "tool": "file_write",
        "path": server._agent_normalized_path("artifacts/generated/demo.py"),
    }]

    assert server._agent_validation_covers(
        "run_code", {"code": "print('same draft')"}, mutations, "ok"
    ) is False
    assert server._agent_validation_covers(
        "script_run", {"path": "artifacts/generated/demo.py"}, mutations, "ok"
    ) is True
    assert server._agent_validation_covers(
        "workspace_run", {"program": "echo", "args": ["build"]}, mutations, "ok"
    ) is False
    assert server._agent_validation_covers(
        "workspace_run",
        {"program": "python", "args": ["artifacts/generated/demo.py"]},
        mutations,
        "ok",
    ) is True


def test_agent_observation_records_nested_run_code_once(unattended_effects_allowed):
    activity_tracker.reset_for_tests()

    with activity_tracker.response_span("agent", "run one check"):
        result = server._agent_dispatch_observed(
            "run_code", {"code": "print('ONCE')", "language": "python"}
        )

    latest = activity_tracker.latest()
    actions = [
        event for event in latest["events"] if event.get("kind") == "tool_call"
    ]
    assert "ONCE" in result
    assert len(actions) == 1
    assert actions[0]["tool"] == "run_code"


def test_agent_activity_status_is_scoped_to_its_own_response():
    """An agent observation must not disclose another live run's activity."""
    activity_tracker.reset_for_tests()
    ready = threading.Event()
    release = threading.Event()

    def unrelated_response():
        with activity_tracker.response_span(
            "parallel-private-label", "unrelated private work",
        ):
            activity_tracker.record_event("private_parallel_event")
            ready.set()
            assert release.wait(5)

    worker = threading.Thread(target=unrelated_response)
    worker.start()
    assert ready.wait(5)
    try:
        with activity_tracker.response_span("current-agent-label", "inspect mine"):
            observation = server._agent_dispatch(
                "activity_status", {"include_events": True},
            )
            # The operator endpoint intentionally retains global visibility.
            operator_view = server.activity_status(include_events=True)
    finally:
        release.set()
        worker.join(5)

    assert "current agent response only" in observation
    assert "current-agent-label" in observation
    assert "parallel-private-label" not in observation
    assert "private_parallel_event" not in observation
    assert "parallel-private-label" in operator_view


def test_agent_activity_status_does_not_leak_global_event_sequence():
    """The scoped view must not expose process-global event sequence numbers."""
    activity_tracker.reset_for_tests()
    with activity_tracker.response_span("other-label", "other work"):
        for _ in range(7):
            activity_tracker.record_event("other_event")
    with activity_tracker.response_span("mine-label", "inspect mine"):
        activity_tracker.record_event("mine_event")
        observation = server._agent_activity_status(include_events=True)
    assert "live execution feed" in observation
    assert "seq:" not in observation


def test_recreating_a_run_created_file_is_promoted_to_overwrite(monkeypatch, tmp_path, without_standing):
    """A mode=create write to a path this run already created is promoted to
    mode=overwrite by the host, instead of failing with "file exists" until the
    no-progress guard kills the run (measured: 5 of 12 steps lost that way)."""
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "agent.db"))
    decisions = [
        '{"tool":"directory_tree","args":{"path":"."}}',
        '{"tool":"file_write","args":{"path":"demo.py","content":"print(1)"}}',
        '{"tool":"file_write","args":{"path":"demo.py","content":"print(2)"}}',
        '{"tool":"script_run","args":{"path":"demo.py"}}',
        '{"final":"rewrote demo.py and validated it"}',
    ]

    def fake_generate(prompt, history=None):
        return decisions.pop(0)

    writes = []

    def fake_dispatch(tool, args, allow_web=True, read_only=False, project="",
                      allow_location=False):
        if tool == "directory_tree":
            return "directory tree: workspace"
        if tool == "file_write":
            writes.append(dict(args))
            return "file write\n  action: created"
        return "script run\n  ok: True\n  returncode: 0"

    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: fake_generate)
    monkeypatch.setattr(server, "_agent_dispatch_observed", fake_dispatch)

    result = server._agent_impl(
        "create then rewrite demo.py",
        max_steps=6,
        auto_checklist=True,
        project="sonder",
    )

    assert without_standing(result) == "rewrote demo.py and validated it"
    assert len(writes) == 2
    # First write is an ordinary create; the retry is host-promoted.
    assert str(writes[0].get("mode") or "create") == "create"
    assert writes[1]["mode"] == "overwrite"


def test_file_exists_failure_hint_names_overwrite(monkeypatch, tmp_path, without_standing):
    """When a create hits a PRE-EXISTING file (not created by this run), the
    host does not auto-overwrite -- but the recovery hint tells the model the
    exact retry, so it does not have to guess."""
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "agent.db"))
    decisions = [
        '{"tool":"directory_tree","args":{"path":"."}}',
        '{"tool":"file_write","args":{"path":"existing.py","content":"x"}}',
        '{"tool":"file_write","args":{"path":"existing.py","content":"x","mode":"overwrite"}}',
        '{"tool":"script_run","args":{"path":"existing.py"}}',
        '{"final":"replaced existing.py"}',
    ]
    prompts = []

    def fake_generate(prompt, history=None):
        prompts.append(prompt)
        return decisions.pop(0)

    def fake_dispatch(tool, args, allow_web=True, read_only=False, project="",
                      allow_location=False):
        if tool == "directory_tree":
            return "directory tree: workspace"
        if tool == "file_write":
            if str(args.get("mode") or "create") == "create":
                return ("ERROR: file exists (use mode=overwrite to replace): "
                        "existing.py")
            return "file write\n  action: overwrite"
        return "script run\n  ok: True\n  returncode: 0"

    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: fake_generate)
    monkeypatch.setattr(server, "_agent_dispatch_observed", fake_dispatch)

    result = server._agent_impl(
        "replace existing.py",
        max_steps=6,
        auto_checklist=True,
        project="sonder",
    )

    assert without_standing(result) == "replaced existing.py"
    joined = "\n".join(prompts)
    assert "repeat the call with mode=overwrite" in joined


def test_agent_end_report_is_incomplete_when_the_model_call_fails(monkeypatch, tmp_path):
    # Seen live 2026-10-08: a 300 s model timeout on the first decision ended
    # with "ERROR contacting ... timed out" and, directly under it,
    # "result: complete" -- the failure read as a finished run.
    activity_tracker.reset_for_tests()
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "agent.db"))

    def failing_generate(prompt, history=None):
        raise server.ModelCallError("transport", "timed out")

    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: failing_generate)
    output = server.agent("list the files in this project", checklist=True)

    assert "timed out" in output
    assert "result: incomplete" in output
    assert "result: complete" not in output
