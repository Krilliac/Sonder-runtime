"""Unit, security, persistence, and surface tests for Sonder's persistent scratchpad."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from sonder_runtime.adapters import command_catalog
from sonder_runtime.adapters.persistence.scratchpad_store import (
    ScratchpadError,
    ScratchpadStore,
)
from sonder_runtime.application.server_core import agent_prompts, control_commands
from sonder_runtime.bootstrap.scratchpad import register_tools
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.domain.memory.scratchpad import (
    ScratchpadPolicy,
    normalize_owner,
    normalize_tags,
    validate_note_name,
    validate_positive_int,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Domain validation


def test_validate_note_name_strips_md_and_rejects_unsafe_names():
    assert validate_note_name("plan") == "plan"
    assert validate_note_name("plan.md") == "plan"
    assert validate_note_name("Wave4_notes-2026.1") == "Wave4_notes-2026.1"

    for bad in ("", "   ", "../escape", "a/b", "a\\b", ".hidden", "_index", "CON", "nul.md", "a\x00b", "x" * 65):
        with pytest.raises(ValueError):
            validate_note_name(bad)


def test_normalize_owner_and_tags_and_bool_rejection():
    assert normalize_owner(None) == "local"
    assert normalize_owner("local") == "local"
    assert normalize_owner("alice") == "alice"
    assert normalize_owner("user@example.com") != normalize_owner("user+example.com")

    assert normalize_tags(["Plan", "plan", " wave-4 "]) == ("plan", "wave-4")
    with pytest.raises(TypeError):
        normalize_tags("not-a-list")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        normalize_tags(["bad tag!"])

    with pytest.raises(TypeError):
        validate_positive_int("max_lines", True, maximum=400)
    with pytest.raises(ValueError):
        validate_positive_int("start_line", 0, maximum=400)


# ---------------------------------------------------------------------------
# Store persistence, quotas, redaction, owner isolation, and reconciliation


def test_store_crud_persistence_append_search_and_reconcile(tmp_path):
    store = ScratchpadStore(tmp_path)

    w1 = store.write("alice", "sprint-plan", "# Plan\nStep 1: build\nStep 2: test", tags=["wave4", "plan"])
    assert w1["ok"] is True
    assert w1["created"] is True
    assert w1["note"]["tags"] == ["wave4", "plan"]

    # Append preserves existing text & tags
    w2 = store.write("alice", "sprint-plan.md", "Step 3: deploy", mode="append")
    assert w2["created"] is False
    assert w2["note"]["tags"] == ["wave4", "plan"]

    # Simulate restart with a fresh ScratchpadStore instance
    restarted = ScratchpadStore(tmp_path)
    r = restarted.read("alice", "sprint-plan", start_line=2, max_lines=2)
    assert r["ok"] is True
    assert r["start_line"] == 2
    assert r["end_line"] == 3
    assert r["total_lines"] == 4
    assert r["truncated"] is True
    assert r["content"] == "Step 1: build\nStep 2: test"
    assert r["framing"] == "scratchpad_working_notes_reference_only"

    # Search finds matching line across notes
    hits = restarted.search("alice", "DEPLOY")
    assert hits["count"] == 1
    assert hits["matches"][0]["name"] == "sprint-plan"
    assert hits["matches"][0]["line"] == 4

    # Human drops a Markdown file directly into alice's scratchpad directory
    manual = restarted.owner_dir("alice") / "human-note.md"
    manual.write_text("# Hand-edited note\nremember the milk\n", encoding="utf-8")
    listed = restarted.list_notes("alice")
    names = {n["name"] for n in listed["notes"]}
    assert names == {"sprint-plan", "human-note"}

    # Tag filter narrows list
    tagged = restarted.list_notes("alice", tag="wave4")
    assert [n["name"] for n in tagged["notes"]] == ["sprint-plan"]

    # Owner isolation: bob sees none of alice's notes
    assert restarted.list_notes("bob")["count"] == 0
    assert restarted.read("bob", "sprint-plan")["ok"] is False

    # Delete removes both file and index entry
    d1 = restarted.delete("alice", "sprint-plan")
    assert d1["deleted"] is True
    assert restarted.read("alice", "sprint-plan")["ok"] is False
    assert restarted.delete("alice", "sprint-plan")["deleted"] is False


def test_store_redacts_secrets_and_enforces_quotas(tmp_path):
    policy = ScratchpadPolicy(max_note_bytes=200, max_notes_per_owner=2, max_total_bytes_per_owner=300)
    store = ScratchpadStore(tmp_path, policy=policy)

    # Secrets are redacted before persisting to disk
    secret = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    store.write("local", "secrets-check", f"token={secret}")
    on_disk = (store.owner_dir("local") / "secrets-check.md").read_text(encoding="utf-8")
    assert secret not in on_disk

    # Per-note byte cap enforced fail-closed
    with pytest.raises(ScratchpadError, match="limit"):
        store.write("local", "too-big", "x" * 201)

    # Note count cap enforced fail-closed
    store.write("local", "note2", "y" * 100)
    with pytest.raises(ScratchpadError, match="note limit"):
        store.write("local", "note3", "z")

    # Owner total quota enforced on overwrite
    with pytest.raises(ScratchpadError, match="quota"):
        store.write("local", "secrets-check", "a" * 200)
        store.write("local", "note2", "b" * 150)


def test_store_refuses_symlinks(tmp_path):
    store = ScratchpadStore(tmp_path)
    odir = store.owner_dir("local")
    odir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("do not touch", encoding="utf-8")
    link = odir / "linked.md"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlinks unavailable without elevated privileges on this host")
    with pytest.raises(ScratchpadError, match="links or reparse"):
        store.read("local", "linked")
    with pytest.raises(ScratchpadError, match="links or reparse"):
        store.write("local", "linked", "overwrite")


# ---------------------------------------------------------------------------
# MCP registration, control commands, and permission invariants


def test_mcp_register_tools_and_invalid_input(tmp_path):
    class FakeMcp:
        def __init__(self) -> None:
            self.tools: dict[str, object] = {}

        def tool(self):
            def decorate(fn):
                self.tools[fn.__name__] = fn
                return fn

            return decorate

    fake = FakeMcp()
    cfg = SimpleNamespace(state=SimpleNamespace(home=str(tmp_path)), logging=SimpleNamespace(redact_patterns=()))
    sp_read, sp_write, sp_delete = register_tools(fake, config=cfg, home=tmp_path)
    assert set(fake.tools) == {"scratchpad_read", "scratchpad_write", "scratchpad_delete"}

    w = json.loads(sp_write("draft", "hello world", tags=["work"]))
    assert w["ok"] is True
    r = json.loads(sp_read(name="draft"))
    assert r["content"] == "hello world"
    s = json.loads(sp_read(query="hello"))
    assert s["count"] == 1
    d = json.loads(sp_delete("draft"))
    assert d["deleted"] is True

    with pytest.raises(InvalidInput):
        sp_write("../bad", "nope")
    with pytest.raises(InvalidInput):
        sp_read(name="draft", start_line=True)  # type: ignore[arg-type]


def test_control_command_parsing_and_permission_boundaries():
    assert control_commands.parse_control_kwargs("/scratchpad", "") == ({"_action": "read"}, "")
    assert control_commands.parse_control_kwargs("/scratchpad", "list") == ({"_action": "read"}, "")
    assert control_commands.parse_control_kwargs("/scratchpad", "read plan") == ({"_action": "read", "name": "plan"}, "")
    assert control_commands.parse_control_kwargs("/scratchpad", "search bug") == ({"_action": "read", "query": "bug"}, "")
    assert control_commands.parse_control_kwargs("/scratchpad", "write plan | do it") == (
        {"_action": "write", "name": "plan", "content": "do it", "mode": "replace"}, ""
    )
    assert control_commands.parse_control_kwargs("/scratchpad", "append plan | more") == (
        {"_action": "write", "name": "plan", "content": "more", "mode": "append"}, ""
    )
    assert control_commands.parse_control_kwargs("/scratchpad", "delete plan") == ({"_action": "delete", "name": "plan"}, "")
    assert control_commands.parse_control_kwargs("/scratchpad", "plan") == ({"_action": "read", "name": "plan"}, "")
    _, usage = control_commands.parse_control_kwargs("/scratchpad", "write missing_pipe")
    assert "usage:" in usage

    # Security boundary: only scratchpad_read is read-only; write/delete stay gated.
    assert "scratchpad_read" in command_catalog._READ_ONLY
    assert "scratchpad_write" not in command_catalog._READ_ONLY
    assert "scratchpad_delete" not in command_catalog._READ_ONLY
    assert "scratchpad_read" in agent_prompts.REPOSITORY_READ_ONLY_TOOLS
    assert "scratchpad_write" not in agent_prompts.REPOSITORY_READ_ONLY_TOOLS
    assert "scratchpad_delete" not in agent_prompts.REPOSITORY_READ_ONLY_TOOLS


def test_same_length_human_edit_refreshes_preview_and_sha(tmp_path):
    store = ScratchpadStore(tmp_path)
    store.write("owner", "plan", "alpha one")
    before = store.list_notes("owner")["notes"][0]
    note_path = next(p for p in tmp_path.rglob("plan.md"))
    st = note_path.stat()
    note_path.write_text("omega two", encoding="utf-8")
    assert len("omega two") == len("alpha one")
    os.utime(note_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    after = store.list_notes("owner")["notes"][0]
    assert after["size_bytes"] == before["size_bytes"]
    assert after["preview"] == "omega two"
    assert after["sha256"] != before["sha256"]
    assert after["mtime_ns"] != before["mtime_ns"]


# ---------------------------------------------------------------------------
# Tool-executor path parity with the MCP path (owner order and config redactor)


def _executor_write(tmp_path, monkeypatch, content, name="parity-note"):
    from sonder_runtime.adapters.tool_executor import ToolExecutorAdapter
    from sonder_runtime.application.context import local_owner_context
    from sonder_runtime.application.ports.tool_executor import ToolCall

    monkeypatch.setenv("SONDER_STATE_HOME", str(tmp_path))
    return ToolExecutorAdapter().execute(
        ToolCall("scratchpad_write", {"name": name, "content": content}),
        local_owner_context(correlation_id="scratchpad-executor-parity"),
    )


def test_executor_scratchpad_uses_approval_ledger_owner_like_mcp_path(tmp_path, monkeypatch):
    from sonder_runtime.adapters.security import approval_ledger

    with approval_ledger.owner_scope("alice"):
        result = _executor_write(tmp_path, monkeypatch, "owned by alice")
    assert result.ok is True, result.output
    store = ScratchpadStore(tmp_path)
    assert store.read("alice", "parity-note")["ok"] is True
    # Before the fix the executor ignored the ledger owner and wrote to the shared "local" bucket.
    assert store.read("local", "parity-note")["ok"] is False


def test_executor_scratchpad_applies_config_redactor(tmp_path, monkeypatch):
    import sonder_runtime.platform.logging as platform_logging

    class _Canary:
        def redact(self, text):
            return text.replace("CANARY-7Q", "[REDACTED]")

    seen = []

    def fake_redactor_for_config(config, **_kw):
        seen.append(config)
        return _Canary()

    monkeypatch.setattr(platform_logging, "redactor_for_config", fake_redactor_for_config)
    result = _executor_write(tmp_path, monkeypatch, "custom secret CANARY-7Q here")
    assert result.ok is True, result.output
    assert seen, "executor did not build the store with the configured redactor"
    on_disk = "".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("parity-note.md"))
    assert on_disk and "CANARY-7Q" not in on_disk


def test_m01_02_resolve_owner_and_tool_executor_isolate_operation_context_principals(tmp_path, monkeypatch):
    from dataclasses import replace
    from sonder_runtime.adapters.security import approval_ledger
    from sonder_runtime.adapters.tool_executor import ToolExecutorAdapter
    from sonder_runtime.application.context import bind_operation_context, local_owner_context
    from sonder_runtime.application.ports.tool_executor import ToolCall
    from sonder_runtime.bootstrap.scratchpad import resolve_owner

    monkeypatch.setenv("SONDER_STATE_HOME", str(tmp_path))
    alice_ctx = replace(local_owner_context(correlation_id="m01-02-alice", source="http"), principal_id="alice", auth_level="developer")
    bob_ctx = replace(local_owner_context(correlation_id="m01-02-bob", source="http"), principal_id="bob", auth_level="developer")
    local_user_ctx = replace(local_owner_context(correlation_id="m01-02-local-user", source="http"), principal_id="local", auth_level="developer")

    # resolve_owner honors OperationContext.principal_id, isolates from "local" and unrelated ledger owners.
    with bind_operation_context(alice_ctx):
        alice_owner = resolve_owner()
        assert alice_owner != "local"
        with approval_ledger.owner_scope("acct-bob-9999"):
            assert resolve_owner() == alice_owner
    with bind_operation_context(bob_ctx):
        bob_owner = resolve_owner()
        assert bob_owner not in ("local", alice_owner)
    with bind_operation_context(local_user_ctx):
        assert resolve_owner() != "local"

    # Canonical owner matches mode_scope("account:alice") so HTTP chat and executor share one bucket.
    import permission_modes
    with permission_modes.mode_scope("account:alice", "sess-1"):
        assert approval_ledger.current_owner() == alice_owner

    executor = ToolExecutorAdapter()

    # Scratchpad isolation across principals via ToolExecutorAdapter.
    w = executor.execute(ToolCall("scratchpad_write", {"name": "secret-note", "content": "alice only"}), alice_ctx)
    assert w.ok is True, w.output
    r_alice = executor.execute(ToolCall("scratchpad_read", {"name": "secret-note"}), alice_ctx)
    assert r_alice.ok is True and r_alice.evidence.get("content") == "alice only"
    r_bob = executor.execute(ToolCall("scratchpad_read", {"name": "secret-note"}), bob_ctx)
    assert r_bob.ok is False
    r_local = executor.execute(ToolCall("scratchpad_read", {"name": "secret-note"}), local_owner_context(correlation_id="m01-02-local"))
    assert r_local.ok is False

    # Reasoning board isolation across principals and ledger-scope fallback via ToolExecutorAdapter.
    board_id = "m01-02-board"
    rb_init = executor.execute(ToolCall("reasoning_board", {"action": "init", "board_id": board_id, "goal": "alice goal"}), alice_ctx)
    assert rb_init.ok is True, rb_init.output
    rb_bob = executor.execute(ToolCall("reasoning_board", {"action": "summary", "board_id": board_id}), bob_ctx)
    assert rb_bob.evidence.get("goal", "") != "alice goal"
    rb_local = executor.execute(ToolCall("reasoning_board", {"action": "summary", "board_id": board_id}), local_owner_context(correlation_id="m01-02-rb-local"))
    assert rb_local.evidence.get("goal", "") != "alice goal"

    with approval_ledger.owner_scope("ledger-scoped-owner"):
        rb_scoped = executor.execute(ToolCall("reasoning_board", {"action": "init", "board_id": "m01-02-scoped", "goal": "scoped goal"}), local_owner_context(correlation_id="m01-02-rb-scoped"))
        assert rb_scoped.ok is True
    rb_unscoped = executor.execute(ToolCall("reasoning_board", {"action": "summary", "board_id": "m01-02-scoped"}), local_owner_context(correlation_id="m01-02-rb-unscoped"))
    assert rb_unscoped.evidence.get("goal", "") != "scoped goal"


def test_m01_02_crafted_principal_cannot_resolve_to_another_accounts_owner(tmp_path, monkeypatch):
    """A username shaped like another account's owner key is hashed, not passed through."""
    import hashlib
    from dataclasses import replace
    from sonder_runtime.adapters.security import approval_ledger
    from sonder_runtime.application.context import LOCAL_OWNER, bind_operation_context, local_owner_context
    from sonder_runtime.bootstrap.scratchpad import resolve_owner

    monkeypatch.setenv("SONDER_STATE_HOME", str(tmp_path))
    victim_owner = approval_ledger.canonical_account_owner("alice")
    assert victim_owner == "ap-" + hashlib.sha256(b"account:alice").hexdigest()

    def _ctx(principal, auth_level="user"):
        base = local_owner_context(correlation_id="m01-02-crafted", source="http")
        return replace(base, principal_id=principal, auth_level=auth_level)

    crafted = (victim_owner, "account:alice", " account:alice ")
    for principal in crafted:
        assert approval_ledger.canonical_account_owner(principal) != victim_owner
        assert approval_ledger.owner_for_context(_ctx(principal)) != victim_owner
        with bind_operation_context(_ctx(principal)):
            assert resolve_owner() != victim_owner
            # The prompt-index path also runs under the ledger scope mode_scope binds
            # for the crafted account; the crafted principal must not reach alice there either.
            with approval_ledger.owner_scope(approval_ledger.canonical_account_owner(principal)):
                assert resolve_owner() != victim_owner

    # An account merely named "owner" or "local" (role auth level) never lands in the
    # single-owner local bucket; only a local-auth context does.
    for name in (LOCAL_OWNER, "local"):
        assert approval_ledger.owner_for_context(_ctx(name, "user")) not in ("local", victim_owner)
        assert approval_ledger.owner_for_context(_ctx(name, "local")) == "local"


def test_m01_02_built_account_principal_cannot_be_registered_as_a_username(tmp_path, monkeypatch):
    """The lane/debug principal ``account:<sha256(alice)>`` is not a registrable name.

    ``owner_for_context`` cannot tell a raw username from a built principal by
    anything but spelling, so the registration refusal is what keeps another
    account out of the owner key of alice's delegated lanes.
    """
    from dataclasses import replace

    import admin_auth
    import memory_store

    from sonder_runtime.adapters.security import approval_ledger
    from sonder_runtime.application.context import local_owner_context
    from sonder_runtime.interfaces.http.facades.request_security import build_principal

    monkeypatch.setenv("SONDER_STATE_HOME", str(tmp_path))
    lane_principal = build_principal({"account": {"username": "alice"}})
    assert lane_principal.startswith(admin_auth.RESERVED_USERNAME_PREFIX)

    def _ctx(principal):
        base = local_owner_context(correlation_id="m01-02-built", source="http")
        return replace(base, principal_id=principal, auth_level="user")

    alice_lane_owner = approval_ledger.owner_for_context(_ctx(lane_principal))
    assert alice_lane_owner not in ("", "local")
    # Any registrable username (raw-username chat path) lands elsewhere.
    for name in ("alice", "bob", lane_principal[len("account:"):]):
        assert approval_ledger.owner_for_context(_ctx(name)) != alice_lane_owner

    conn = memory_store.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="username must not start with"):
            admin_auth.register(conn, lane_principal, "password123")
        with pytest.raises(ValueError, match="username must not start with"):
            admin_auth.register(conn, lane_principal.upper(), "password123")
        assert admin_auth.account_count(conn) == 0
    finally:
        conn.close()
