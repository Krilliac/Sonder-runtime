import json

import memory_store
import server


def test_memory_search_finds_lessons_facts_sessions_and_interactions(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    conn = server._open_db()
    try:
        memory_store.add_lesson(conn, "L1", "prefer deque for queue operations", None, "i1")
        memory_store.add_fact(conn, "F1", "proj", "this project uses deque queues", None)
        memory_store.touch_session(conn, "S1", "proj")
        memory_store.set_session_title(conn, "S1", "deque debugging")
        memory_store.log_interaction(conn, "I1", "fix deque bug", "", "use popleft", "code", session_id="S1")
    finally:
        conn.close()
    out = server.memory_search("deque", limit=5)
    assert "L1" in out
    assert "F1" in out
    assert "S1" in out
    assert "I1" in out


def test_memory_export_is_json(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    conn = server._open_db()
    try:
        memory_store.add_lesson(conn, "L1", "lesson text", None, "i1")
    finally:
        conn.close()
    data = json.loads(server.memory_export(limit=5))
    assert data["lessons"][0]["id"] == "L1"
    assert "outcomes" in data


def test_session_export_by_id(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    conn = server._open_db()
    try:
        memory_store.touch_session(conn, "S1", "proj")
        memory_store.set_session_title(conn, "S1", "demo")
        memory_store.log_interaction(conn, "I1", "hello", "", "hi back", "code", session_id="S1")
    finally:
        conn.close()
    out = server.session_export("S1")
    assert "title: demo" in out
    assert "USER: hello" in out
    assert "ASSISTANT: hi back" in out


def test_tool_manifest_mentions_workflows():
    out = server.tool_manifest()
    assert "workflow" in out
    assert "memory_search" in out
    assert "memory_interaction_embedding_backfill" in out


def test_memory_export_redacts_legacy_secrets_config_secrets_and_private_paths(monkeypatch, tmp_path):
    """M04-12: memory_export must apply redactor_for_config at read time like session_export."""
    from dataclasses import dataclass
    from types import SimpleNamespace

    @dataclass(frozen=True)
    class _Secrets:
        custom_token: str

    legacy_secret = "sk-" + "legacyexport" + "0123456789abcdef"
    config_secret = "opaque-custom-secret-fixture-987654"
    private_root = r"D:\private\synthetic-project"

    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "mem.db"))
    monkeypatch.setattr(
        server,
        "_APP_GRAPH",
        SimpleNamespace(
            config=SimpleNamespace(
                secrets=_Secrets(custom_token=config_secret),
                private_source_paths=(private_root,),
            )
        ),
    )

    conn = server._open_db()
    try:
        memory_store.add_fact(conn, "F_LEG", private_root, "placeholder", None)
        # Simulate a legacy DB row written before write-time redaction existed.
        conn.execute(
            "UPDATE facts SET text = ? WHERE id = ?",
            (f"legacy api_key={legacy_secret} token={config_secret} at {private_root}\\app.py", "F_LEG"),
        )
        memory_store.upsert_preference(
            conn, "P_CFG", "global", "k1", f"prefer {config_secret} from {private_root}",
        )
        memory_store.touch_session(conn, "S_PRIV", private_root)
        memory_store.set_session_title(conn, "S_PRIV", f"work in {private_root}")
        memory_store.log_interaction(
            conn, "I_LEG", "placeholder", "", "placeholder", "code", session_id="S_PRIV",
        )
        conn.execute(
            "UPDATE interactions SET task = ?, response = ? WHERE id = ?",
            (f"check {legacy_secret}", f"saw {config_secret} in {private_root}", "I_LEG"),
        )
        conn.commit()
    finally:
        conn.close()

    raw = server.memory_export(limit=10, include_interactions=True)
    data = json.loads(raw)
    assert legacy_secret not in raw, raw
    assert config_secret not in raw, raw
    assert private_root not in raw and private_root.replace("\\", "\\\\") not in raw, raw
    assert "[REDACTED]" in raw, raw
    assert "[WORKSPACE]" in raw, raw
    assert isinstance(data["outcomes"], dict)
    assert any(f["id"] == "F_LEG" for f in data["facts"])
    assert any(i["id"] == "I_LEG" for i in data["interactions"])

