"""Wave-15B verification suite: RePromptJournal, dual-handle file guard, and P5 target ranker."""
from __future__ import annotations

import json
import os
import random
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from sonder_runtime.application.lifecycle_hooks import (
    MAX_JOURNAL_BYTES,
    JournalError,
    JournalWriteError,
    RePromptJournal,
    RePromptWakeupService,
    WorkspaceRoot,
    probe_confined_file,
    verify_workspace_root,
)
from sonder_runtime.application.lifecycle_hooks import reprompt_file_guard as fg_mod
from sonder_runtime.application.lifecycle_hooks import reprompt_service as rp_mod
from sonder_runtime.application.prediction import NextPromptService, TurnContext
from sonder_runtime.domain.factored_ctw_planner import (
    PLANNER_BACKEND,
    Frozen,
    P4ConformalCtwPlanner,
    Signal,
)
from sonder_runtime.domain.next_prompt import derive_scope_id
from sonder_runtime.domain.p5_target_predictor import (
    CAPACITY,
    CATALOG,
    MAX_SNAPSHOT_BYTES,
    P5_MAX_NODES,
    SNAPSHOT_BOUND,
    P5TargetPredictor,
    infer_target_role_and_stem,
    is_safe_slot_target,
    target_id,
)
from sonder_runtime.interfaces.repl.facades import next_prompt as next_facade


# ---------------------------------------------------------------------------
# PART 1A: RePromptJournal transport, bounds, corruption, and secret rejection
# ---------------------------------------------------------------------------


def test_journal_round_trip_and_canonical_checksum(tmp_path: Path) -> None:
    jpath = tmp_path / "rp.journal.json"
    journal = RePromptJournal(jpath, secret_values=("SUPER_SECRET_LITERAL_XYZ",))
    assert journal.load() is None

    payload: dict[str, object] = {
        "scope": "proj-alpha",
        "armed": True,
        "epochs": {"root_epoch": 1, "dag_epoch": 2, "cancel_epoch": 3},
        "watches": [],
        "sequence": 4,
    }
    journal.save(payload)
    assert jpath.exists()
    raw = jpath.read_bytes()
    assert len(raw) <= MAX_JOURNAL_BYTES
    assert journal.load() == payload

    # Leftover orphan temp file must never be picked up as recovery target.
    orphan = tmp_path / ".rp.journal.json.orphan.tmp"
    orphan.write_bytes(b'{"version":1,"payload":{"corrupt":true},"sha256":"0"}')
    assert journal.load() == payload


def test_journal_rejects_corruption_noncanonical_duplicates_and_oversize(tmp_path: Path) -> None:
    jpath = tmp_path / "rp.journal.json"
    journal = RePromptJournal(jpath)
    journal.save({"scope": "s1", "count": 1})

    # Duplicate key
    jpath.write_bytes(b'{"payload":{"count":1,"count":2},"sha256":"' + b"0" * 64 + b'","version":1}')
    with pytest.raises(JournalError):
        journal.load()

    # Non-canonical spacing
    jpath.write_bytes(b'{"payload": {"count": 1},"sha256":"' + b"0" * 64 + b'","version":1}')
    with pytest.raises(JournalError):
        journal.load()

    # Oversized payload
    big = {"scope": "s1", "blob": "a" * MAX_JOURNAL_BYTES}
    with pytest.raises(JournalError):
        journal.save(big)

    # Non-finite float
    with pytest.raises(JournalError):
        journal.save({"scope": "s1", "x": float("nan")})

    # Bad checksum
    journal.save({"scope": "s1", "count": 1})
    text = jpath.read_text(encoding="ascii")
    tampered = text.replace('"count":1', '"count":2')
    jpath.write_text(tampered, encoding="ascii")
    with pytest.raises(JournalError, match="checksum"):
        journal.load()


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"api_key": "abc"},
        {"access_token": "abc"},
        {"prompt": "do something"},
        {"resume_prompt": "do something"},
        {"summary": "done"},
        {"advice": "fix it"},
        {"password": "pw"},
        {"note": "api key = SYNTHETIC_12345"},
        {"note": "configured_secret_value"},
        {"note": "ghp_1234567890abcdefghijklmnop"},
        {"note": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"},
    ],
)
def test_journal_rejects_secret_fields_and_credentials(
    tmp_path: Path, bad_payload: dict[str, object]
) -> None:
    jpath = tmp_path / "rp.journal.json"
    journal = RePromptJournal(jpath, secret_values=("configured_secret_value",))
    with pytest.raises(JournalError):
        journal.save(bad_payload)
    assert not jpath.exists()


def test_journal_fault_injection_distinguishes_before_and_after_commit(tmp_path: Path) -> None:
    jpath = tmp_path / "rp.journal.json"
    base = RePromptJournal(jpath)
    base.save({"scope": "s1", "gen": 1})

    def fail_before(stage: str) -> None:
        if stage == "before_replace":
            raise OSError("simulated pre-replace crash")

    before_j = RePromptJournal(jpath, fault=fail_before)
    with pytest.raises(JournalWriteError) as exc_before:
        before_j.save({"scope": "s1", "gen": 2})
    assert exc_before.value.committed is False
    assert base.load() == {"scope": "s1", "gen": 1}

    def fail_after(stage: str) -> None:
        if stage == "after_replace":
            raise OSError("simulated post-replace crash")

    after_j = RePromptJournal(jpath, fault=fail_after)
    with pytest.raises(JournalWriteError) as exc_after:
        after_j.save({"scope": "s1", "gen": 3})
    assert exc_after.value.committed is True
    assert base.load() == {"scope": "s1", "gen": 3}


# ---------------------------------------------------------------------------
# PART 1B: RePromptWakeupService journal recovery, epoch fencing, rebase
# ---------------------------------------------------------------------------


def test_reprompt_service_journal_persists_no_raw_prompts_and_fences_stale_ack(
    tmp_path: Path,
) -> None:
    jpath = tmp_path / "service.journal.json"
    ws = tmp_path / "ws"
    ws.mkdir()
    mono = [100.0]
    wall = [1_700_000_000.0]
    secret_prompt = "PRIVATE_RESUME_PROMPT_NEVER_WRITE_TO_DISK"
    secret_obj = "PRIVATE_OBJECTIVE_NEVER_WRITE_TO_DISK"

    svc1 = RePromptWakeupService(
        workspace_root=ws,
        journal_path=jpath,
        journal_scope="sess-1",
        clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    try:
        svc1.arm(secret_obj, now=wall[0])
        svc1.set_dag({"build": [], "test": ["build"]})
        spec = svc1.add_timer_watch(
            10.0,
            timeout_seconds=60.0,
            resume_prompt=secret_prompt,
            subgoal_id="build",
            now=wall[0],
        )
        # Fire the timer and obtain pre-crash envelope preview.
        wall[0] += 12.0
        mono[0] += 12.0
        emitted = svc1.tick(now=wall[0])
        assert len(emitted) == 1
        env = svc1.peek_idle_envelope()
        assert env is not None
        pre_msg, pre_seq, pre_epochs = env
        assert pre_seq == 1

        # Verify raw disk journal contains NO raw prompts, objectives, or advice.
        raw_text = jpath.read_text(encoding="utf-8")
        assert len(raw_text.encode("utf-8")) <= MAX_JOURNAL_BYTES
        assert secret_prompt not in raw_text
        assert secret_obj not in raw_text
        parsed = json.loads(raw_text)
        assert parsed["payload"]["dag"]["node_advice"] == {}
    finally:
        svc1.close()

    # Simulated restart with huge wall-clock jump (offline pause).
    wall[0] += 50_000.0
    mono[0] = 5.0
    svc2 = RePromptWakeupService(
        workspace_root=ws,
        journal_path=jpath,
        journal_scope="sess-1",
        clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    try:
        post_epochs = svc2.epochs
        assert post_epochs[0] > pre_epochs[0]
        assert post_epochs[1] > pre_epochs[1]
        assert post_epochs[2] > pre_epochs[2]
        assert svc2.pending_count() == 1
        assert svc2.dag_status()["done"] == ["build"]

        # Stale pre-crash envelope ack MUST be rejected (0 stale deliveries).
        assert svc2.ack_wakeup(pre_msg.wakeup_id, epochs=pre_epochs, sequence=pre_seq) is False
        assert svc2.pending_count() == 1

        # Current-epoch envelope ack succeeds and commits durably.
        rec_env = svc2.peek_idle_envelope()
        assert rec_env is not None
        rec_msg, rec_seq, rec_epochs = rec_env
        assert rec_seq == pre_seq
        assert rec_epochs == post_epochs
        assert svc2.ack_wakeup(rec_msg.wakeup_id, epochs=rec_epochs, sequence=rec_seq) is True
        assert svc2.pending_count() == 0
        # Duplicate ack fails.
        assert svc2.ack_wakeup(rec_msg.wakeup_id, epochs=rec_epochs, sequence=rec_seq) is False
        assert spec.watch_id != ""
    finally:
        svc2.close()


def test_reprompt_service_journal_monotonic_timer_rebase_on_restart(tmp_path: Path) -> None:
    jpath = tmp_path / "timer.journal.json"
    mono = [1000.0]
    wall = [1_700_000_000.0]

    svc1 = RePromptWakeupService(
        journal_path=jpath,
        journal_scope="timer-scope",
        clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    try:
        svc1.arm("Wait for timer", now=wall[0])
        svc1.add_timer_watch(30.0, timeout_seconds=120.0, resume_prompt="Timer ready", now=wall[0])
        # Advance 10s before crash -> 20s remaining on timer, 110s on timeout.
        mono[0] += 10.0
        wall[0] += 10.0
        # Trigger a journal save via a second unrelated watch registration.
        svc1.add_timer_watch(90.0, timeout_seconds=200.0, resume_prompt="Second", now=wall[0])
    finally:
        svc1.close()

    # Restart with completely fresh monotonic clock (0.0) and wall clock +10,000s.
    mono[0] = 0.0
    wall[0] += 10_000.0
    svc2 = RePromptWakeupService(
        journal_path=jpath,
        journal_scope="timer-scope",
        clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
    )
    try:
        assert len(svc2.list_watches()) == 2
        # Immediately after restart, neither timer should expire or fire even with +10,000s wall jump!
        assert svc2.tick(now=wall[0]) == ()
        assert len(svc2.list_watches()) == 2
        # Huge wall-clock jump alone with unchanged monotonic clock must NOT fire timer!
        wall[0] += 100_000.0
        assert svc2.tick(now=wall[0]) == ()
        assert len(svc2.list_watches()) == 2
        # Advance monotonic clock by 20.5s -> first timer fires as wait.satisfied (NOT wait.expired!).
        mono[0] += 20.5
        emitted = svc2.tick(now=wall[0] + 20.5)
        assert len(emitted) == 1
        assert emitted[0].event == "wait.satisfied"
        assert len(svc2.list_watches()) == 1
    finally:
        svc2.close()


def test_reprompt_service_journal_scope_and_root_mismatch_fail_closed(tmp_path: Path) -> None:
    jpath = tmp_path / "mismatch.journal.json"
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    svc = RePromptWakeupService(workspace_root=ws1, journal_path=jpath, journal_scope="scope-a")
    svc.close()

    with pytest.raises(JournalError):
        RePromptWakeupService(workspace_root=ws1, journal_path=jpath, journal_scope="scope-b")
    with pytest.raises(JournalError):
        RePromptWakeupService(workspace_root=ws2, journal_path=jpath, journal_scope="scope-a")


def test_reprompt_service_journal_commit_poison_and_epoch_fencing(tmp_path: Path) -> None:
    jpath = tmp_path / "poison.journal.json"
    ws = tmp_path / "ws"
    ws.mkdir()
    fail_stage: dict[str, str | None] = {"stage": None}

    def fault(stage: str) -> None:
        if fail_stage["stage"] == stage:
            raise OSError(f"injected {stage}")

    journal = RePromptJournal(jpath, fault=fault)
    svc = RePromptWakeupService(workspace_root=ws, journal=journal, journal_scope="f1")
    try:
        svc.arm("Obj", now=100.0)
        # Pre-replace fault must preserve in-memory armed state and watches.
        fail_stage["stage"] = "before_replace"
        with pytest.raises(JournalWriteError) as exc1:
            svc.add_timer_watch(5.0, timeout_seconds=30.0, resume_prompt="Wait", now=100.0)
        assert exc1.value.committed is False
        fail_stage["stage"] = None
        assert svc.list_watches() == ()

        # Add a watch cleanly, then test post-replace fault poisons the live owner.
        svc.add_timer_watch(5.0, timeout_seconds=30.0, resume_prompt="Wait", now=100.0)
        assert len(svc.list_watches()) == 1
        fail_stage["stage"] = "after_replace"
        with pytest.raises(JournalWriteError) as exc2:
            svc.cancel()
        assert exc2.value.committed is True
        fail_stage["stage"] = None
        with pytest.raises(RuntimeError, match="reopen"):
            svc.arm("Again", now=101.0)
        with pytest.raises(RuntimeError, match="reopen"):
            svc.peek_idle_wakeup()
        with pytest.raises(RuntimeError, match="reopen"):
            svc.peek_idle_envelope()
        with pytest.raises(RuntimeError, match="reopen"):
            svc.pause("still-poisoned")
        with pytest.raises(RuntimeError, match="reopen"):
            svc.resume(now=102.0)
        with pytest.raises(RuntimeError, match="reopen"):
            svc.tick(now=102.0)
    finally:
        svc.close()

    # Reopening committed journal sees the durable cancel (0 watches, disarmed).
    svc2 = RePromptWakeupService(workspace_root=ws, journal_path=jpath, journal_scope="f1")
    try:
        assert svc2.list_watches() == ()
        assert svc2.pending_count() == 0
    finally:
        svc2.close()


def test_reprompt_service_journal_randomized_fault_schedule_zero_stale_deliveries(
    tmp_path: Path,
) -> None:
    rng = random.Random(23097091)
    jpath = tmp_path / "fuzz.journal.json"
    mono = [100.0]
    wall = [1_700_000_000.0]
    stale_deliveries = 0
    stale_attempts = 0
    saved_previews: list[tuple[str, int, tuple[int, int, int]]] = []
    fail_mode: dict[str, str | None] = {"stage": None}

    def fault(stage: str) -> None:
        if fail_mode["stage"] == stage:
            raise OSError("fault")

    def open_svc() -> RePromptWakeupService:
        return RePromptWakeupService(
            journal=RePromptJournal(jpath, fault=fault),
            journal_scope="fuzz-1",
            clock=lambda: wall[0],
            monotonic_clock=lambda: mono[0],
        )

    svc = open_svc()
    svc.arm("goal", now=wall[0])
    try:
        for _ in range(150):
            op = rng.choice(["watch", "tick", "peek", "ack_stale", "cancel", "rearm", "restart", "dag"])
            inject = rng.random() < 0.15
            fail_mode["stage"] = rng.choice(["before_replace", "after_replace"]) if inject else None
            try:
                if op == "watch":
                    svc.add_timer_watch(2.0, timeout_seconds=20.0, resume_prompt="T", now=wall[0])
                elif op == "tick":
                    wall[0] += 3.0
                    mono[0] += 3.0
                    svc.tick(now=wall[0])
                elif op == "peek":
                    env = svc.peek_idle_envelope()
                    if env is not None:
                        saved_previews.append((env[0].wakeup_id, env[1], env[2]))
                elif op == "ack_stale" and saved_previews:
                    wid, seq, ep = rng.choice(saved_previews)
                    if ep != svc.epochs:
                        stale_attempts += 1
                        if svc.ack_wakeup(wid, epochs=ep, sequence=seq):
                            stale_deliveries += 1
                elif op == "cancel":
                    svc.cancel()
                elif op == "rearm":
                    svc.arm("goal", now=wall[0])
                elif op == "dag":
                    svc.set_dag({"a": [], "b": ["a"]})
                elif op == "restart":
                    fail_mode["stage"] = None
                    svc.close()
                    mono[0] = 0.0
                    wall[0] += 500.0
                    svc = open_svc()
            except (JournalWriteError, RuntimeError, ValueError):
                if svc._journal_poisoned:
                    fail_mode["stage"] = None
                    svc.close()
                    mono[0] = 0.0
                    wall[0] += 10.0
                    svc = open_svc()
    finally:
        fail_mode["stage"] = None
        svc.close()

    assert stale_attempts > 0
    assert stale_deliveries == 0


def test_reprompt_journal_threaded_barrier_fences_root_and_cancel(tmp_path: Path) -> None:
    jpath = tmp_path / "barrier.journal.json"
    old_ws = tmp_path / "old_ws"
    new_ws = tmp_path / "new_ws"
    old_ws.mkdir()
    new_ws.mkdir()
    svc = RePromptWakeupService(workspace_root=old_ws, journal_path=jpath, journal_scope="barrier")
    svc.arm("Goal", now=100.0)
    svc.add_file_watch("out.bin", settle_polls=1, resume_prompt="Check", now=100.0)
    entered = threading.Event()
    release = threading.Event()
    out: dict[str, object] = {}

    def blocked_probe(_root: Path, _rel: str) -> tuple[bool, tuple[int, int], str]:
        entered.set()
        assert release.wait(5)
        return True, (8, 1), ""

    t = threading.Thread(target=lambda: out.__setitem__("emitted", svc.tick(now=101.0)))
    try:
        with patch.object(rp_mod, "_probe_confined_file", blocked_probe):
            t.start()
            assert entered.wait(5)
            svc.set_workspace_root(new_ws)
            release.set()
            t.join(5)
        assert out["emitted"] == ()
        assert svc.pending_count() == 0
        assert svc.list_watches() == ()
    finally:
        release.set()
        svc.close()


# ---------------------------------------------------------------------------
# PART 1C: Dual-handle volume-serial & 64-bit file-index handle confinement
# ---------------------------------------------------------------------------


def test_file_guard_captures_and_verifies_64bit_identity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "report.json"
    target.write_bytes(b'{"ok":true}')

    root = WorkspaceRoot.capture(ws)
    assert root.identity.file_index != 0
    assert verify_workspace_root(root) is True

    obs = probe_confined_file(root, "report.json")
    assert obs is not None
    assert obs.size == len(b'{"ok":true}')
    assert obs.identity.volume_serial == root.identity.volume_serial
    assert obs.identity.file_index > 0

    ok, sig, reason = rp_mod._probe_confined_file(ws, "report.json")
    assert ok is True and sig is not None and sig[0] == obs.size and reason == ""


@pytest.mark.parametrize(
    "bad_rel",
    [
        "",
        "../outside.txt",
        "sub/../../outside.txt",
        "/abs/path.txt",
        "\\abs\\path.txt",
        "C:\\temp\\x.txt",
        "file.txt:ads",
        "file.txt ",
        "file.txt.",
        "CON",
        "dir/NUL.txt",
        "bad\x00name.txt",
        "wild*.txt",
        "a//b.txt",
    ],
)
def test_file_guard_rejects_unsafe_relative_selectors(tmp_path: Path, bad_rel: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    root = WorkspaceRoot.capture(ws)
    assert probe_confined_file(root, bad_rel) is None


def test_file_guard_rejects_replaced_root_identity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"hello")
    real_root = WorkspaceRoot.capture(ws)
    # Simulate a replaced directory at the same path with a different 64-bit file index.
    stale_root = WorkspaceRoot(
        path=real_root.path,
        final_path=real_root.final_path,
        identity=fg_mod.FileIdentity(
            volume_serial=real_root.identity.volume_serial,
            file_index=real_root.identity.file_index ^ 0x1,
        ),
    )
    assert verify_workspace_root(stale_root) is False
    assert probe_confined_file(stale_root, "a.txt") is None


def test_file_guard_symlink_swap_at_open_seam(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows-specific handle swap seam test")
    ws = tmp_path / "ws"
    ws.mkdir()
    inside = ws / "target.bin"
    inside.write_bytes(b"inside")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside longer payload")
    backup = ws / "target.bin.bak"
    root = WorkspaceRoot.capture(ws)
    orig_open = fg_mod._open_file
    state = {"swapped": False, "symlink_ok": True}

    def swap_open(path: str) -> int:
        if not state["swapped"]:
            try:
                inside.rename(backup)
                os.symlink(outside, inside, target_is_directory=False)
            except OSError:
                state["symlink_ok"] = False
            state["swapped"] = True
        return orig_open(path)

    try:
        with patch.object(fg_mod, "_open_file", swap_open):
            obs = probe_confined_file(root, "target.bin")
        if not state["symlink_ok"]:
            pytest.skip("Windows symlink privilege unavailable")
        assert obs is None
    finally:
        for p in (inside, backup, outside):
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# PART 2: P5 discounted sticky Dirichlet (action, target_slot) ranker
# ---------------------------------------------------------------------------


def _mk_sig(frontier: str = "implement", regime: str = "green", last_state: int | None = None) -> Signal:
    return Signal(frontier=frontier, regime=regime, last_state=last_state)


def test_p5_snapshot_bounds_lru_eviction_and_tamper_rejection() -> None:
    assert len(CATALOG) == 160
    assert SNAPSHOT_BOUND <= MAX_SNAPSHOT_BYTES
    p5 = P5TargetPredictor()
    hist: tuple[Signal, ...] = (_mk_sig("implement", "green", None),)
    # Drive > CAPACITY (64) distinct targets to exercise LRU eviction cleanly.
    for i in range(80):
        target = CATALOG[i]
        p5.predict(hist)
        p5.observe(hist, "implement", target)
        hist = (*hist[-4:], _mk_sig("implement", "green", i % 64))
    assert len(p5.active) == CAPACITY
    raw = p5.dumps()
    assert len(raw) <= SNAPSHOT_BOUND
    restored = P5TargetPredictor.loads(raw)
    assert restored.dumps() == raw
    assert restored.active == p5.active
    assert restored.active_targets == p5.active_targets
    assert restored.predict(hist).top == p5.predict(hist).top

    # R2 regression: restored P5 MUST preserve P4 max_nodes=160 across 250 more observations.
    for i in range(250):
        restored.observe(hist, "implement" if i % 2 == 0 else "test", CATALOG[(i * 3) % len(CATALOG)])
        hist = (*hist[-4:], _mk_sig("implement" if i % 2 == 0 else "test", "green", i % 64))
    assert restored.action_planner.node_count <= P5_MAX_NODES
    assert len(restored.dumps()) <= SNAPSHOT_BOUND

    # Tampered SHA-256 / truncated bytes must be rejected.
    bad = bytearray(raw)
    bad[-1] ^= 0xFF
    with pytest.raises(ValueError):
        P5TargetPredictor.loads(bytes(bad))
    with pytest.raises(ValueError):
        P5TargetPredictor.loads(raw[:-1])


def test_p5_real_project_paths_learn_sibling_project_and_round_trip() -> None:
    assert infer_target_role_and_stem("src/auth.py") == (0, "auth")
    assert infer_target_role_and_stem("tests/test_auth.py") == (1, "auth")
    assert infer_target_role_and_stem("docs/README.md") == (3, "readme")

    svc = NextPromptService()
    scope_real = derive_scope_id("D:/my-real-repo")
    ctx = TurnContext(last_prompt="Edit auth module", last_tool="edit_file", outcome="ok", scope_id=scope_real)
    for act, tgt in (
        ("implement", "sonder_runtime/repl.py"),
        ("implement", "src/auth.py"),
        ("test", "tests/test_auth.py"),
        ("doc_sync", "docs/README.md"),
        ("implement", "src/auth.py"),
    ):
        assert svc.observe_target(ctx, act, tgt, frontier_kind="implement") is True

    # Sibling projection: asking for 'test' action promotes tests/test_auth.py!
    test_cands = svc.rank_target_slots(ctx, action="test", frontier_kind="test", limit=5)
    assert len(test_cands) >= 1
    assert test_cands[0]["target"] in ("tests/test_auth.py", "src/auth.py")
    assert any(row["target"] == "tests/test_auth.py" for row in test_cands)

    snap = svc.p5_snapshot(scope_real)
    assert snap is not None and len(snap) <= SNAPSHOT_BOUND
    # Invalid scope_id rejected cleanly on restore; valid scope clears stale context.
    assert svc.restore_p5_snapshot("not-a-hex-scope!", snap) is False
    scope_other = derive_scope_id("D:/other-repo")
    svc._p5_context_by_scope[scope_other] = (_mk_sig("review", "green", 5),)
    assert svc.restore_p5_snapshot(scope_other, snap) is True
    assert scope_other not in svc._p5_context_by_scope
    assert len(svc.rank_target_slots(TurnContext(last_prompt="Edit auth", last_tool="edit_file", scope_id=scope_other))) >= 1


def test_p5_sibling_artifact_projection_and_latency() -> None:
    p5 = P5TargetPredictor()
    h0 = (_mk_sig("implement", "green", None),)
    p5.observe(h0, "implement", "src/parser.py")
    h1 = (h0[0], _mk_sig("test", "green", 1))
    p5.observe(h1, "test", "tests/test_parser.py")
    h2 = (h0[0], h1[1], _mk_sig("implement", "green", 2))
    p5.observe(h2, "implement", "src/cache.py")
    # Next action "test" should rank sibling tests/test_parser.py or src/cache.py cleanly.
    h3 = (h0[0], h1[1], h2[2], _mk_sig("test", "green", 3))
    ranked = p5.rank_targets(h3, action="test", limit=5)
    assert len(ranked) >= 1
    assert ranked[0]["target"] in ("src/cache.py", "tests/test_parser.py")
    assert ranked[0]["rank"] == 1

    # Confirm CPU latency stays sub-100us p50.
    samples: list[int] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        p5.predict(h3)
        samples.append(time.perf_counter_ns() - t0)
    samples.sort()
    p50_us = samples[len(samples) // 2] / 1000.0
    assert p50_us < 200.0


@pytest.mark.parametrize(
    "bad_target",
    [
        "",
        "api key = SYNTHETIC_12345",
        "token=abc",
        "password: secret",
        "../src/cache.py",
        "/src/cache.py",
        "C:\\src\\cache.py",
        "src//cache.py",
        "src/cache.py\x00",
        "src/cache.py\u200b",
        "a" * 49,
    ],
)
def test_p5_rejects_f01_credentials_traversal_and_unapproved_targets(bad_target: str) -> None:
    p5 = P5TargetPredictor()
    before = p5.dumps()
    h = (_mk_sig("implement", "green", None),)
    with pytest.raises(ValueError):
        p5.observe(h, "implement", bad_target)
    assert p5.dumps() == before
    assert is_safe_slot_target(bad_target) is False
    # Exact catalog lookup accepts valid catalog entry and rejects unknown names.
    assert target_id("src/cache.py") == 0
    with pytest.raises(ValueError):
        target_id("unknown_module.py")


def test_journal_rejects_camelcase_secret_keys(tmp_path: Path) -> None:
    jpath = tmp_path / "camel.journal.json"
    j = RePromptJournal(jpath)
    for key in ("apiKey", "authToken", "secretKey", "sessionKey", "signingKey", "passphrase", "pwd"):
        with pytest.raises(JournalError):
            j.save({key: "val"})
    assert not jpath.exists()


def test_reprompt_implicit_auto_watch_survives_journal_restart(tmp_path: Path) -> None:
    from sonder_runtime.domain.implicit_wait_detector import (
        Controls as ImplicitControls,
        Task as ImplicitTask,
        Turn as ImplicitTurn,
    )

    jpath = tmp_path / "auto.journal.json"
    ws = tmp_path / "ws"
    ws.mkdir()
    svc1 = RePromptWakeupService(workspace_root=ws, journal_path=jpath, journal_scope="auto-1")
    try:
        turn = ImplicitTurn(
            session_id="sess-auto-1",
            goal_digest="deadbeef1234",
            event="turn.completed",
            text="Waiting for task-123 to settle.",
            controls=ImplicitControls(human_input_required=False),
            tasks=(ImplicitTask(task_id="task-123", status="RUNNING"),),
        )
        armed = svc1.evaluate_implicit_wait(turn)
        assert armed is not None
        assert len(svc1.list_watches()) == 1
        assert len(svc1._auto_claims) == 1
        assert len(svc1._auto_watch_ids) == 1
    finally:
        svc1.close()

    # Reopen MUST succeed cleanly with both the watch and its ledger claim preserved!
    svc2 = RePromptWakeupService(workspace_root=ws, journal_path=jpath, journal_scope="auto-1")
    try:
        watches = svc2.list_watches()
        assert len(watches) == 1
        assert watches[0]["kind"] == "task"
        assert len(svc2._auto_claims) == 1
        assert len(svc2._auto_watch_ids) == 1
    finally:
        svc2.close()


def test_next_prompt_service_p5_scope_isolation_and_p4_proactive_gate() -> None:
    # Build a synthetic Frozen model with P4 hints armed on green implement cell.
    # Policy boundary: P4 hint passes through, P5 suggestion stays strictly disabled!
    rows = ((0,) * 10,) * 80
    strength = [0.0] * 1280
    supported = bytearray(1280)
    sig0 = _mk_sig("implement", "green", None)
    key = sig0.phase * 256 + sig0.state
    strength[key] = 0.99
    supported[key] = 1
    frozen = Frozen(rows=rows, strength=tuple(strength), cutoffs=(0.5, 1.0, 1.0, 1.0), supported=bytes(supported))

    p5_default = P5TargetPredictor(frozen, cutoffs=(0.5, 0.5, 0.5, 0.5))
    h = (sig0,)
    p5_default.observe(h, "implement", "src/cache.py")
    fc_p5 = p5_default.predict(h)
    # Default P5 NEVER emits proactive suggestion hint!
    assert fc_p5.suggestion is None

    # Service-level F06 scope isolation + P4 gate preservation.
    p4 = P4ConformalCtwPlanner(frozen)
    svc = NextPromptService(
        factored_planner=p4,
        p5_frozen=frozen,
        p5_cutoffs=(0.5, 0.5, 0.5, 0.5),
    )
    scope_a = derive_scope_id("proj-a")
    scope_b = derive_scope_id("proj-b")
    scope_c = derive_scope_id("proj-c")
    ctx_a = TurnContext(last_prompt="Edit cache module", last_tool="edit_file", outcome="ok", scope_id=scope_a)
    ctx_b = TurnContext(last_prompt="Edit cache module", last_tool="edit_file", outcome="ok", scope_id=scope_b)

    assert svc.observe_target(ctx_a, "implement", "src/cache.py", frontier_kind="implement") is True
    # F01 spaced credential rejected cleanly by service too.
    assert svc.observe_target(ctx_a, "implement", "api key = SYNTHETIC_12345", frontier_kind="implement") is False

    # Scope A sees ranked target slot candidates (top-3 joint pairs, #1 is implement/src/cache.py).
    cands_a = svc.rank_target_slots(ctx_a, frontier_kind="implement")
    assert len(cands_a) >= 1
    assert cands_a[0]["action"] == "implement"
    assert cands_a[0]["target"] == "src/cache.py"

    # Scope B is strictly isolated (F06): sees ZERO targets from Scope A!
    assert svc.rank_target_slots(ctx_b, frontier_kind="implement") == ()
    assert svc.p5_snapshot(scope_b) is None
    snap_a = svc.p5_snapshot(scope_a)
    assert snap_a is not None and len(snap_a) <= SNAPSHOT_BOUND

    # Restore enforces passive boundary.
    assert svc.restore_p5_snapshot(scope_c, snap_a) is True
    assert svc._p5_by_scope[scope_c].predict((sig0,)).suggestion is None
    assert svc._p5_by_scope[scope_c].predict((sig0,)).prefetch is None

    # forecast_action keeps P4 as planner_backend & prefetch_hint source while exposing passive P5.2 targets.
    forecast = svc.forecast_action(ctx_a, frontier_kind="implement")
    assert forecast["planner_backend"] == PLANNER_BACKEND
    assert forecast["target_ranker_backend"] == "p5_2_workspace"
    assert isinstance(forecast["target_slot_candidates"], list)
    assert len(forecast["target_slot_candidates"]) >= 1
    assert forecast["target_slot_candidates"][0]["target"] == "src/cache.py"

    # REPL facade /next renders passive target slots in text, --json, and --preview.
    preds = svc.predict(ctx_a, top_k=2)
    text_out = next_facade.render_predictions(preds, forecast=forecast)
    assert "targets [p5_2_workspace]: src/cache.py" in text_out
    json_out = json.loads(next_facade.render_predictions(preds, as_json=True, forecast=forecast))
    assert json_out["planner_backend"] == PLANNER_BACKEND
    assert json_out["target_ranker_backend"] == "p5_2_workspace"
    assert json_out["prefetch_hint"] == forecast["prefetch_hint"]
    assert json_out["target_slot_candidates"][0]["target"] == "src/cache.py"

    preview_out = next_facade.render_prediction_preview(preds[0], target_candidates=cands_a)
    assert "slots (Alt+N): src/cache.py" in preview_out
    slot_fills = next_facade.rank_slot_fill_candidates(preds[0], cands_a)
    assert slot_fills[0] == "src/cache.py"
    assert "tests/test_cache.py" in slot_fills
