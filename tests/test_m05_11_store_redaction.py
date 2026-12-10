"""Regression tests for M05-11: durable store redaction, memory_quality previews, and fleet-principal.json ACLs."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3

import pytest

import memory_quality
import sonder_runtime.adapters.memory_store as memory_store
import sonder_runtime.adapters.persistence.autopilot_store as autopilot_store
import sonder_runtime.adapters.persistence.fleet_store as fleet_store
from sonder_runtime.adapters.persistence.bounded_redaction import REDACT_MARGIN_CHARS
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


def _write_private_credential(path, text):
    """Create a credential the way production does (owner is the token user on Windows)."""
    if os.name == "nt":
        private_files.create_private_windows_file(path)
        # Opening the existing file keeps its explicit owner and protected DACL.
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)


def test_fleet_principal_file_from_older_install_is_tightened_on_load(monkeypatch, tmp_path):
    """A credential written before the hardening (default ACL / lax mode) is protected on read."""
    legacy_secret = "legacy0011" * 4
    cred_path = tmp_path / "secrets" / "fleet-principal.json"
    cred_path.parent.mkdir(parents=True)
    cred_path.write_text(
        json.dumps({"principal_id": "principal-legacy", "secret": legacy_secret}) + "\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        assert private_files.low_integrity_readable(cred_path) is True
    else:
        os.chmod(cred_path, 0o644)
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    monkeypatch.setenv("SONDER_FLEET_PRINCIPAL_FILE", str(cred_path))
    fleet_store.reset_schema_cache_for_tests()

    assert fleet_store.local_principal_credentials() == ("principal-legacy", legacy_secret)
    if os.name == "nt":
        assert private_files.low_integrity_readable(cred_path) is False
    else:
        assert (cred_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("store", [fleet_store, autopilot_store], ids=["fleet", "autopilot"])
def test_store_clamp_redacts_only_a_bounded_prefix(monkeypatch, store):
    seen: list[int] = []
    real = store._redact_text_for_storage

    def recording(text):
        seen.append(len(text))
        return real(text)

    monkeypatch.setattr(store, "_redact_text_for_storage", recording)
    limit = 2_000
    huge = "x" * (4 * 1024 * 1024)
    assert store._clamp_text(huge, limit) == "x" * limit
    assert seen and max(seen) <= limit + REDACT_MARGIN_CHARS

    # A secret straddling the storage limit is still matched whole, so no
    # unredacted prefix of it survives the cut.
    straddling = "y" * (limit - 12) + " " + SECRET_KEY + " tail"
    clamped = store._clamp_text(straddling, limit)
    assert len(clamped) <= limit
    assert SECRET_KEY[:11] not in clamped, clamped


def test_fleet_finish_agent_redacts_output_outside_the_write_transaction(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    monkeypatch.setenv("SONDER_FLEET_PRINCIPAL_FILE", str(tmp_path / "secrets" / "fleet-principal.json"))
    fleet_store.reset_schema_cache_for_tests()
    principal_id, principal_secret = fleet_store.local_principal_credentials()
    owner = "owner-m0511-lock"
    fleet_store.register_owner(owner, os.getpid())
    fleet_store.create_agent(
        {"id": "ag-lock", "project": "p1", "task": "t", "status": "running"},
        owner_id=owner,
        owner_pid=os.getpid(),
        principal_id=principal_id,
        principal_secret=principal_secret,
    )

    in_txn = {"active": False}
    real_txn = fleet_store._write_transaction

    @contextlib.contextmanager
    def tracking_txn():
        with real_txn() as conn:
            in_txn["active"] = True
            try:
                yield conn
            finally:
                in_txn["active"] = False

    marker = "OUTPUT-MARKER-M0511"
    redacted_under_lock: list[str] = []
    real_redact = fleet_store._redact_text_for_storage

    def recording(text):
        if in_txn["active"] and (marker in text or SECRET_GH in text):
            redacted_under_lock.append(text[:80])
        return real_redact(text)

    monkeypatch.setattr(fleet_store, "_write_transaction", tracking_txn)
    monkeypatch.setattr(fleet_store, "_redact_text_for_storage", recording)
    output = f"{marker} {SECRET_KEY} " + "z" * 300_000
    fleet_store.finish_agent("ag-lock", owner, output=output, error=f"boom {SECRET_GH}")
    assert redacted_under_lock == []

    with sqlite3.connect(str(tmp_path / "fleet.db")) as conn:
        activity, summary, stored_output, error = conn.execute(
            "SELECT activity, summary, output, error FROM fleet_agents WHERE id='ag-lock'"
        ).fetchone()
    assert stored_output.startswith(marker)
    assert len(stored_output) == fleet_store.MAX_OUTPUT_CHARS
    assert summary.startswith(marker) and len(summary) <= fleet_store.MAX_SUMMARY_CHARS
    assert activity.startswith("failed: boom ")
    for value in (activity, summary, stored_output, error):
        assert SECRET_KEY not in value and SECRET_GH not in value


CLAMP_LIMIT = 2_000
CONFIGURED_SECRET = "Zq9wLm4Xv7Tn2Rb8Kc5Hd3Jf6Gs1Pa0e"  # 33 chars, matches no built-in pattern
GHP_TOKEN = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


def _cut_secret_input(secret: str, kept: int) -> str:
    """Long cookie line (redacted to a short marker) then the window cut `kept` chars into `secret`."""
    window = CLAMP_LIMIT + REDACT_MARGIN_CHARS
    head = "Set-Cookie: " + "x" * 17_000 + "\n"
    filler = "f" * (window - kept - len(head) - 1)
    return head + filler + " " + secret + " trailing"


def _longest_shared_run(secret: str, stored: str, minimum: int = 8) -> str:
    for size in range(len(secret), minimum - 1, -1):
        for start in range(len(secret) - size + 1):
            if secret[start : start + size] in stored:
                return secret[start : start + size]
    return ""


@pytest.mark.parametrize("store", [fleet_store, autopilot_store], ids=["fleet", "autopilot"])
@pytest.mark.parametrize(
    ("secret", "kept", "configured"),
    [(CONFIGURED_SECRET, 28, True), (GHP_TOKEN, 19, False)],
    ids=["configured-secret", "ghp-token"],
)
def test_store_clamp_shrinking_redaction_does_not_persist_cut_secret_prefix(
    store, secret, kept, configured
):
    memory_store.configure_storage_redactor(secret_values=(secret,) if configured else ())
    try:
        text = _cut_secret_input(secret, kept)
        window = CLAMP_LIMIT + REDACT_MARGIN_CHARS
        assert text[window - kept : window] == secret[:kept]
        clamped = store._clamp_text(text, CLAMP_LIMIT)
    finally:
        memory_store.configure_storage_redactor()
    assert len(clamped) <= CLAMP_LIMIT
    leaked = _longest_shared_run(secret, clamped)
    assert not leaked, leaked


@pytest.mark.parametrize("store", [fleet_store, autopilot_store], ids=["fleet", "autopilot"])
def test_store_clamp_short_input_matches_full_redaction(store):
    memory_store.configure_storage_redactor(secret_values=(CONFIGURED_SECRET,))
    try:
        text = "note " + CONFIGURED_SECRET + " " + SECRET_KEY + " " + "z" * 5_000
        expected = str(memory_store.redact_text_for_storage(text))[:CLAMP_LIMIT]
        assert store._clamp_text(text, CLAMP_LIMIT) == expected
        assert CONFIGURED_SECRET not in expected
    finally:
        memory_store.configure_storage_redactor()


@pytest.mark.parametrize("store", [fleet_store, autopilot_store], ids=["fleet", "autopilot"])
def test_store_clamp_without_shrink_redacts_only_the_first_window(monkeypatch, store):
    seen: list[int] = []
    real = store._redact_text_for_storage

    def recording(text):
        seen.append(len(text))
        return real(text)

    monkeypatch.setattr(store, "_redact_text_for_storage", recording)
    huge = "y" * (3 * 1024 * 1024)
    assert store._clamp_text(huge, CLAMP_LIMIT) == "y" * CLAMP_LIMIT
    assert seen == [CLAMP_LIMIT + REDACT_MARGIN_CHARS]


class _NtOs:
    """Proxy for the ``os`` module that reports ``name == "nt"`` (portable to Linux CI)."""

    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


def _windows_principal_env(monkeypatch, tmp_path, *, protect_ok, owned, dacl_safe=True):
    cred_path = tmp_path / "secrets" / "fleet-principal.json"
    cred_path.parent.mkdir(parents=True)
    cred_path.write_text(
        json.dumps({"principal_id": "principal-legacy", "secret": "ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    monkeypatch.setenv("SONDER_FLEET_PRINCIPAL_FILE", str(cred_path))
    fleet_store.reset_schema_cache_for_tests()
    monkeypatch.setattr(fleet_store, "os", _NtOs())
    monkeypatch.setattr(private_files, "protect_private_dir_windows", lambda path: True)
    monkeypatch.setattr(private_files, "_is_reparse_point", lambda path: False)
    monkeypatch.setattr(private_files, "protect_private_file_windows", lambda path: protect_ok)
    monkeypatch.setattr(private_files, "owned_by_current_user", lambda path: owned)
    monkeypatch.setattr(private_files, "dacl_grants_only_owner_system_admins", lambda path: dacl_safe)
    return cred_path


def test_windows_load_path_owned_file_with_failed_protection_loads_with_warning(
    monkeypatch, tmp_path, caplog
):
    _windows_principal_env(monkeypatch, tmp_path, protect_ok=False, owned=True)
    with caplog.at_level("WARNING", logger=fleet_store.logger.name):
        assert fleet_store.local_principal_credentials() == (
            "principal-legacy",
            "ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12",
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("no-read-up label" in w for w in warnings), warnings
    assert not any("ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12" in w for w in warnings)


def test_windows_load_path_foreign_owner_is_refused(monkeypatch, tmp_path):
    cred_path = _windows_principal_env(monkeypatch, tmp_path, protect_ok=False, owned=False)
    with pytest.raises(RuntimeError, match="is owned by .*not the current user") as excinfo:
        fleet_store.local_principal_credentials()
    assert str(cred_path.name) in str(excinfo.value)
    assert "ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12" not in str(excinfo.value)


def test_windows_create_path_with_failed_protection_still_fails_closed(monkeypatch, tmp_path):
    cred_path = _windows_principal_env(monkeypatch, tmp_path, protect_ok=False, owned=True)
    with pytest.raises(RuntimeError, match="invalid fleet principal credential file"):
        fleet_store._protect_principal_file(cred_path)


def test_windows_load_path_owned_file_readable_by_others_is_refused(monkeypatch, tmp_path):
    cred_path = _windows_principal_env(
        monkeypatch, tmp_path, protect_ok=False, owned=True, dacl_safe=False
    )
    with pytest.raises(RuntimeError, match="readable by other accounts") as excinfo:
        fleet_store.local_principal_credentials()
    assert str(cred_path) in str(excinfo.value)
    assert "NTFS" in str(excinfo.value)
    assert cred_path.is_file()


@pytest.mark.parametrize(
    ("sddl", "safe"),
    [
        ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FA;;;SY)(A;;FA;;;BA)", True),
        ("D:PAI(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)", True),
        ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(D;;FA;;;WD)", True),
        ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FR;;;WD)", False),
        ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FR;;;BU)", False),
        ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FR;;;AU)", False),
        ("D:", False),
        ("", False),
        ("D:P(A;;FA;;)", False),
        # Owner/group prefix and a SACL after the DACL do not change the verdict.
        ("O:BAG:SYD:P(A;;FA;;;OW)(A;;FA;;;SY)S:(ML;;NRNW;;;ME)", True),
        ("O:BAG:SYD:P(A;;FA;;;OW)S:AI(AU;SA;FA;;;WD)", True),
        ("D:NO_ACCESS_CONTROL", False),
        # Object allow/deny ACEs: judged by the trustee in field 5 / skipped.
        ("D:P(OA;;FA;bf967aba-0de6-11d0-a285-00aa003049e2;;OW)(OD;;FA;;;WD)", True),
        ("D:P(A;;FA;;;OW)(OA;;FR;bf967aba-0de6-11d0-a285-00aa003049e2;;WD)", False),
        # Callback (conditional) ACEs never appear on our credential file: unsafe
        # whatever their trustee, and any '"' makes the DACL unparseable.
        ("D:P(A;;FA;;;OW)(XA;;FA;;;OW;(@User.dept == 1))", False),
        ('D:P(A;;FA;;;OW)(XA;;FA;;;OW;(@User.dept == "x"))', False),
        ('D:P(A;;FA;;;OW)(XA;;FR;;;WD;(@User.dept == "x"))', False),
        ("D:P(A;;FA;;;OW)(ZA;;FR;;;WD;;(@User.dept == 1))", False),
        ("D:P(A;;FA;;;OW)(XD;;FA;;;WD;(@User.x == 1))", False),
        # An "S:" or ")" inside a condition must not end the DACL or split an ACE.
        ('D:(A;;FA;;;OW)(XA;;FA;;;OW;(@User.x == "S:"))(A;;FA;;;WD)', False),
        ('D:(A;;FA;;;OW)(XA;;FA;;;OW;(@User.x == ")(A;;FA;;;OW)"))(A;;FR;;;BU)', False),
        # Windows renders a '"' inside a conditional literal unescaped; two such
        # literals once hid this Everyone:F ACE from a quote-tracking scanner
        # (round-3 review, reproduced on a real NTFS file).
        ('D:P(XA;;FA;;;SY;(@USER.x == "p""))(A;;FA;;;WD)(XA;;FA;;;SY;(@USER.y == """))', False),
        # Non-allow, non-deny ACE types have no place in a DACL: unsafe.
        ("D:P(A;;FA;;;OW)(AU;SA;FA;;;WD)", False),
        ("D:P(A;;FA;;;OW)(ZZ;;FA;;;OW)", False),
        # Non-canonical structure is unparseable: unsafe.
        ("D:P(A;;FA;;;OW)(A;;FA;;;OW", False),
        ("D:P(A;;FA;;;OW))(A;;FA;;;OW)", False),
        ("D:(A;;FA;;;SY)D:(A;;FA;;;WD)", False),
        ("(A;;FA;;;WD)D:(A;;FA;;;SY)", False),
        ("D:(A;;FA;;;SY)G:SY", False),
        ("D:(a;;FA;;;sy)", False),
        ("D:(A;;FA;;;SY;extra)", False),
    ],
    ids=[
        "explicit-sids", "owner-alias", "deny-ignored", "everyone", "users", "auth-users",
        "empty-dacl", "no-dacl", "malformed", "owner-group-prefix-label-sacl", "audit-sacl-after",
        "null-dacl", "object-allow-trusted-object-deny", "object-allow-everyone",
        "callback-trusted", "callback-quoted-trusted", "callback-everyone", "resource-callback-everyone",
        "callback-deny", "s-marker-in-condition", "paren-in-condition-hides-users",
        "unescaped-quote-hides-everyone", "audit-ace-in-dacl", "unknown-ace-type",
        "unclosed-ace", "stray-close-paren", "second-dacl", "ace-before-dacl",
        "group-after-dacl", "lowercase", "extra-field",
    ],
)
def test_sddl_dacl_trust_classifier(sddl, safe):
    trusted = frozenset({"S-1-5-21-1-2-3-1001", "S-1-5-18", "S-1-5-32-544", "OW", "SY", "BA"})
    assert private_files._sddl_dacl_only_trusted(sddl, trusted) is safe


def test_dacl_check_is_false_off_windows_and_when_unreadable(monkeypatch, tmp_path):
    target = tmp_path / "f"
    target.write_text("x", encoding="utf-8")
    if os.name != "nt":
        assert private_files.dacl_grants_only_owner_system_admins(target) is False
    monkeypatch.setattr(private_files, "os", _NtOs())
    monkeypatch.setattr(private_files, "_windows_api", lambda: object())

    def unreadable(path, information):
        raise OSError("denied")

    monkeypatch.setattr(private_files, "_windows_sddl", unreadable)
    assert private_files.dacl_grants_only_owner_system_admins(target) is False


# ---- token default owner (elevated administrator) -------------------------

_USER = "S-1-5-21-1-2-3-1001"
_BA = "S-1-5-32-544"


def _patch_owner_and_token(monkeypatch, *, owner, user, token_owner):
    def owner_sid(path):
        if isinstance(owner, Exception):
            raise owner
        return owner

    def token_owner_sid():
        if isinstance(token_owner, Exception):
            raise token_owner
        return token_owner

    monkeypatch.setattr(private_files, "_windows_owner_sid", owner_sid)
    monkeypatch.setattr(private_files, "_windows_user_sid", lambda: user)
    monkeypatch.setattr(private_files, "_windows_token_owner_sid", token_owner_sid)


def test_owned_by_me_refuses_token_default_owner(monkeypatch):
    _patch_owner_and_token(monkeypatch, owner=_BA, user=_USER, token_owner=_BA)
    assert private_files._windows_owned_by_me("x") is False


def test_owned_by_me_accepts_token_user(monkeypatch):
    _patch_owner_and_token(monkeypatch, owner=_USER, user=_USER, token_owner=_USER)
    assert private_files._windows_owned_by_me("x") is True


def test_owned_by_me_refuses_a_third_account(monkeypatch):
    _patch_owner_and_token(
        monkeypatch, owner="S-1-5-21-1-2-3-1002", user=_USER, token_owner=_BA,
    )
    assert private_files._windows_owned_by_me("x") is False


def test_owned_by_me_fails_closed_on_lookup_error(monkeypatch):
    _patch_owner_and_token(monkeypatch, owner=OSError("denied"), user=_USER, token_owner=_USER)
    assert private_files._windows_owned_by_me("x") is False


def test_elevated_admin_owned_credential_is_refused(
    monkeypatch, tmp_path,
):
    """Elevated token: a BA-owned (not user-owned) credential is refused and left unchanged."""
    credential = tmp_path / "fleet-principal.json"
    monkeypatch.setenv("SONDER_FLEET_DB", str(tmp_path / "fleet.db"))
    monkeypatch.setenv("SONDER_FLEET_PRINCIPAL_FILE", str(credential))
    fleet_store.reset_schema_cache_for_tests()
    fleet_store.clear_all()
    principal = "principal-" + "c" * 32
    fleet_store.register_principal(principal, "correct-secret-" + "d" * 48)
    original = json.dumps(
        {"principal_id": principal, "secret": "wrong-secret-" + "e" * 48}, sort_keys=True,
    ) + "\n"
    credential.write_text(original, encoding="utf-8")

    monkeypatch.setattr(fleet_store, "os", _NtOs())
    monkeypatch.setattr(private_files, "protect_private_dir_windows", lambda path: True)
    monkeypatch.setattr(private_files, "_is_reparse_point", lambda path: False)
    monkeypatch.setattr(private_files, "_windows_api", lambda: object())
    monkeypatch.setattr(private_files, "os", _NtOs())
    _patch_owner_and_token(monkeypatch, owner=_BA, user=_USER, token_owner=_BA)
    # The protect step fails as on a non-NTFS volume; the DACL is already safe.
    monkeypatch.setattr(private_files, "_windows_restrict", lambda *a, **k: False)
    monkeypatch.setattr(private_files, "dacl_grants_only_owner_system_admins", lambda path: True)

    with pytest.raises(RuntimeError, match="Administrators") as excinfo:
        fleet_store.local_principal_credentials()
    message = str(excinfo.value)
    assert _BA in message and _USER in message and "owned by" in message
    assert credential.read_text(encoding="utf-8") == original


def test_foreign_owner_refusal_names_owner_and_user_sids(monkeypatch, tmp_path):
    cred_path = _windows_principal_env(monkeypatch, tmp_path, protect_ok=False, owned=False)
    monkeypatch.setattr(private_files, "_windows_owner_sid", lambda path: "S-1-5-21-9-9-9-1234")
    monkeypatch.setattr(private_files, "_windows_user_sid", lambda: _USER)
    with pytest.raises(RuntimeError, match="possible planted credential") as excinfo:
        fleet_store.local_principal_credentials()
    message = str(excinfo.value)
    assert "S-1-5-21-9-9-9-1234" in message and _USER in message
    assert "ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12cd34ef56ab12" not in message
    assert cred_path.is_file()


def test_load_swap_between_open_and_check_is_refused_without_deleting(monkeypatch, tmp_path):
    cred_path = _windows_principal_env(monkeypatch, tmp_path, protect_ok=True, owned=True)
    real_lstat = os.lstat
    seen = []

    def swapped_lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == os.fspath(cred_path):
            seen.append(info)
            return os.stat_result((*tuple(info)[:1], info.st_ino + 1, *tuple(info)[2:]))
        return info

    class _SwappedOs(_NtOs):
        lstat = staticmethod(swapped_lstat)

    monkeypatch.setattr(fleet_store, "os", _SwappedOs())
    before = cred_path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="changed while loading"):
        fleet_store.local_principal_credentials()
    assert seen
    assert cred_path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("user_sid", "alias"),
    [
        ("S-1-5-18", "SY"),
        ("S-1-5-19", "LS"),
        ("S-1-5-20", "NS"),
        ("S-1-5-21-1-2-3-500", None),  # LA only for the local machine domain: never mapped
        ("S-1-5-21-1-2-3-501", None),
        ("s-1-5-21-1-2-3-500", None),
        ("S-1-5-21-1-2-3-1001", None),
        ("S-1-5-21-1-2-3-5000", None),
        ("S-1-5-32-500", None),
        ("S-1-5-21-1-2-500", None),
        ("S-1-5-21-1-2-3-4-500", None),
        ("S-1-5-21-a-2-3-500", None),
        ("", None),
    ],
)
def test_sddl_alias_for_user_sid(user_sid, alias):
    assert private_files._sddl_alias_for_user_sid(user_sid) == alias


@pytest.mark.skipif(os.name != "nt", reason="needs a real NTFS DACL")
def test_real_ntfs_protect_then_loosened_dacl(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("x", encoding="utf-8")
    assert private_files.protect_private_file_windows(target) is True
    assert private_files.dacl_grants_only_owner_system_admins(target) is True
    user = private_files._windows_user_sid()
    private_files._windows_set_sddl(
        str(target), private_files._DACL_SECURITY_INFORMATION,
        "D:P(A;;FA;;;%s)(A;;FR;;;BU)" % user,
    )
    assert private_files.dacl_grants_only_owner_system_admins(target) is False
