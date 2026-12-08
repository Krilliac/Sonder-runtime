"""Regression tests for M05-11: durable store redaction, memory_quality previews, and fleet-principal.json ACLs."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

import memory_quality
import sonder_runtime.adapters.memory_store as memory_store
import sonder_runtime.adapters.persistence.autopilot_store as autopilot_store
import sonder_runtime.adapters.persistence.fleet_store as fleet_store
from sonder_runtime.platform import private_files
from sonder_runtime.platform.config import Secrets, SonderConfig

pytestmark = pytest.mark.unit

SECRET_KEY = "sk-proj-SyntheticM0511Secret987654321"
SECRET_GH = "github_pat_11AABBCCDD1234567890_secret"
OPAQUE_CFG_SECRET = "opaque-m0511-config-secret-554433"


def test_memory_store_redacts_tasks_task_events_lessons_and_uses_config_redactor(tmp_path):
    conn = memory_store.connect(str(tmp_path / "memory.db"))
    try:
        cfg = SonderConfig(
            secrets=Secrets(api_key=OPAQUE_CFG_SECRET),
            private_source_paths=(str(tmp_path / "private_dir"),),
        )
        assert hasattr(memory_store, "configure_storage_redactor_from_config")
        memory_store.configure_storage_redactor_from_config(cfg)
        try:
            task = memory_store.create_task(
                conn,
                title=f"Rotate {SECRET_KEY} and {OPAQUE_CFG_SECRET}",
                detail=f"Use {SECRET_GH} in {tmp_path / 'private_dir' / 'cfg.toml'}",
            )
            memory_store.update_task(
                conn,
                task["id"],
                title=f"Updated {SECRET_KEY}",
                detail=f"Updated {SECRET_GH}",
                note=f"Note with {OPAQUE_CFG_SECRET}",
            )
            memory_store.log_task_event(conn, task["id"], "checked", f"event {SECRET_KEY}")
            memory_store.add_lesson(
                conn,
                "L-secret",
                f"Never hardcode {SECRET_KEY} or {OPAQUE_CFG_SECRET}",
                None,
                "seed",
            )
        finally:
            memory_store.configure_storage_redactor_from_config(None)

        stored_tasks = json.dumps([dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()])
        stored_events = json.dumps([dict(r) for r in conn.execute("SELECT * FROM task_events").fetchall()])
        stored_lessons = json.dumps([dict(r) for r in conn.execute("SELECT * FROM lessons").fetchall()])
        for blob in (stored_tasks, stored_events):
            assert SECRET_KEY not in blob
            assert SECRET_GH not in blob
            assert OPAQUE_CFG_SECRET not in blob
        assert str(tmp_path / "private_dir") not in stored_tasks
        assert SECRET_KEY not in stored_lessons
        assert OPAQUE_CFG_SECRET not in stored_lessons
    finally:
        conn.close()


def test_memory_quality_redacts_duplicate_and_conflict_and_fact_samples(tmp_path):
    conn = memory_store.connect(str(tmp_path / "mq.db"))
    try:
        # Simulate legacy unredacted rows already in memory.db.
        raw_secret_lesson = f"Use token={SECRET_KEY} in C:\\Users\\alice\\secret\\app.py"
        for lid in ("dup1", "dup2"):
            conn.execute(
                "INSERT INTO lessons(id, text, embedding, source_interaction) VALUES(?, ?, NULL, 'seed')",
                (lid, raw_secret_lesson),
            )
            conn.execute("INSERT INTO lessons_fts(lesson_id, text) VALUES(?, ?)", (lid, raw_secret_lesson))
        for fid in ("f1", "f2"):
            conn.execute(
                "INSERT INTO facts(id, project, text) VALUES(?, 'proj', ?)",
                (fid, f"Deploy with {SECRET_GH}"),
            )
        conn.commit()

        report = memory_quality.audit(conn)
        formatted = memory_quality.format_audit(report, sample_limit=5)
        dup_plan = memory_quality.exact_duplicate_plan(conn)
        fact_dups = memory_quality.duplicate_fact_findings(conn)

        assert SECRET_KEY not in json.dumps(dup_plan)
        assert SECRET_KEY not in formatted
        assert "alice" not in formatted
        assert SECRET_GH not in json.dumps(fact_dups)
    finally:
        conn.close()


def test_fleet_store_redacts_agent_fields_messages_events_and_protects_principal_file(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    monkeypatch.setenv("SONDER_FLEET_PRINCIPAL_FILE", str(tmp_path / "secrets" / "fleet-principal.json"))
    fleet_store.reset_schema_cache_for_tests()

    principal_id, principal_secret = fleet_store.local_principal_credentials()
    assert principal_id and principal_secret
    cred_path = tmp_path / "secrets" / "fleet-principal.json"
    assert cred_path.is_file()
    if os.name == "nt":
        assert private_files.low_integrity_readable(cred_path) is False
    else:
        assert (cred_path.stat().st_mode & 0o777) == 0o600

    owner = "owner-m0511"
    fleet_store.register_owner(owner, os.getpid())
    fleet_store.create_agent(
        {
            "id": "ag-root",
            "project": "p1",
            "task": f"Investigate {SECRET_KEY}",
            "status": "running",
            "activity": f"reading {SECRET_GH}",
            "summary": f"summary {SECRET_KEY}",
            "output": f"output {SECRET_GH}",
            "error": f"error {SECRET_KEY}",
        },
        owner_id=owner,
        owner_pid=os.getpid(),
        principal_id=principal_id,
        principal_secret=principal_secret,
    )
    fleet_store.create_agent(
        {
            "id": "ag-child",
            "parent_id": "ag-root",
            "project": "p1",
            "task": "child task",
            "status": "running",
        },
        owner_id=owner,
        owner_pid=os.getpid(),
        principal_id=principal_id,
        principal_secret=principal_secret,
    )
    fleet_store.queue_agent_message(
        "ag-root", "ag-child", owner,
        project="p1", mode="steer", body=f"use {SECRET_KEY} carefully",
        principal_id=principal_id, principal_secret=principal_secret,
    )
    fleet_store.add_event("ag-root", owner, "12:00:00", f"evt {SECRET_GH}")
    fleet_store.finish_agent(
        "ag-root", owner,
        output=f"final output {SECRET_KEY}",
        error=f"final error {SECRET_GH}",
    )

    with sqlite3.connect(str(tmp_path / "fleet.db")) as conn:
        dump = json.dumps({
            "agents": conn.execute("SELECT task, activity, summary, output, error FROM fleet_agents").fetchall(),
            "messages": conn.execute("SELECT body FROM fleet_messages").fetchall(),
            "events": conn.execute("SELECT message FROM fleet_events").fetchall(),
        })
    assert SECRET_KEY not in dump, dump
    assert SECRET_GH not in dump, dump


def test_autopilot_store_redacts_objective_steering_and_reports(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_AUTOPILOT_DB", str(tmp_path / "autopilot.db"))
    autopilot_store.reset_schema_cache_for_tests()

    run = autopilot_store.create_run(
        objective=f"Fix auth using {SECRET_KEY}",
        project=str(tmp_path),
        request_owner="owner-m0511",
    )
    autopilot_store.attach_steering(
        run["id"],
        f"Try {SECRET_GH}",
        kind="guidance",
        request_owner="owner-m0511",
    )
    autopilot_store.claim_run(run["id"], "worker-1", owner_pid=os.getpid())
    autopilot_store.save_progress(
        run["id"], "worker-1",
        summary=f"progress {SECRET_KEY}",
        last_error=f"err {SECRET_GH}",
        plan_summary=f"plan {SECRET_KEY}",
    )
    autopilot_store.finish_run(
        run["id"], "worker-1", status="failed",
        summary=f"done {SECRET_KEY}",
        final_report=f"report {SECRET_GH}",
        last_error=f"fail {SECRET_KEY}",
    )

    with sqlite3.connect(str(tmp_path / "autopilot.db")) as conn:
        dump = json.dumps({
            "runs": conn.execute(
                "SELECT objective, plan_summary, summary, final_report, last_error FROM autopilot_runs"
            ).fetchall(),
            "steering": conn.execute("SELECT message FROM autopilot_steering").fetchall(),
            "events": conn.execute("SELECT message FROM autopilot_events").fetchall(),
        })
    assert SECRET_KEY not in dump, dump
    assert SECRET_GH not in dump, dump
