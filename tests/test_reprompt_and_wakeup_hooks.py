"""Wave-12B tests for RePrompt, in-flight task continuation, and async wakeup hooks.

Covers:
1. LifecycleHookRegistry re-entrancy-safe snapshot dispatch wired into
   LoopSessionLifecycleFacade (turn.admitted, turn.started, turn.stopped,
   turn.completed, turn.failed, turn.cancelled).
2. All 5 RePromptPolicy anti-runaway ceilings (max_reprompts, max_wall_seconds,
   cooldown_seconds, no_progress_ceiling via 16-hex SHA-256 progress digest,
   repeated_failure_ceiling) plus instant Ctrl-C / pause disarm and
   awaiting-human suppression.
3. All 4 WaitWatch kinds: ci (post-push total=0 grace guard + flag-injection
   rejection), task (terminal state transitions), file (settle_polls=2 +
   outside-workspace symlink/junction rejection), and timer (satisfied +
   wait.expired timeout), plus two-phase peek/ack at-most-once delivery.
4. Non-clobbering idle composer wakeup_poll: wakes immediately when buffer is
   empty, never clobbers partial user input ("git st" stays intact and wakeup
   remains queued).
5. REPL /reprompt & /watch facades and loop execution, reprompt_watch MCP tool,
   and redaction scrubbing.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import sonder_runtime.adapters.optional_slash_menu_impl as slash_menu
from sonder_runtime.adapters.observability import repl_machine_output
from sonder_runtime.application.lifecycle_hooks import (
    LifecycleHookRegistry,
    RePromptWakeupService,
)
from sonder_runtime.application.loop.facade import LoopSessionLifecycleFacade
from sonder_runtime.bootstrap.reprompt_watch_agent_tools import (
    reset_default_service_for_tests,
    run_reprompt_watch,
)
from sonder_runtime.domain.reprompt_wakeup import (
    ProgressSnapshot,
    RePromptPolicy,
    RePromptTracker,
    evaluate_ci_runs_json,
    is_valid_gh_repo,
    is_valid_git_branch,
    is_valid_hex_sha,
    is_valid_task_id,
)
from sonder_runtime.interfaces.repl.facades import reprompt_watch as rw_facade


class _MemSessionRepo:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def append(self, session_id: str, event_type: str, payload: dict[str, object]) -> object:
        self.events.append((session_id, event_type, dict(payload)))
        return SimpleNamespace(session_id=session_id, event_type=event_type, payload=payload)


def _dummy_completer(prefix: str, limit: int = 8) -> list[object]:
    if str(prefix or "").startswith("/"):
        return [SimpleNamespace(name="/help", summary="show help")][:limit]
    return []


# ---------------------------------------------------------------------------
# 1. LifecycleHookRegistry + LoopSessionLifecycleFacade integration
# ---------------------------------------------------------------------------


def test_lifecycle_hook_registry_dispatches_from_facade_and_is_reentrant() -> None:
    registry = LifecycleHookRegistry()
    seen: list[tuple[str, str]] = []

    def _on_admit(event: str, payload: dict[str, object]) -> None:
        seen.append((event, str(payload.get("turn_id", ""))))
        # Re-entrant register and unregister during dispatch must not raise.
        registry.register("dyn_hook", "turn.started", lambda e, p: seen.append((e, "dyn")))
        registry.unregister("admit_obs")

    registry.register("admit_obs", "turn.admitted", _on_admit)
    for ev in ("turn.started", "turn.stopped", "turn.completed", "turn.failed", "turn.cancelled"):
        registry.register(f"obs_{ev}", ev, lambda e, p: seen.append((e, str(p.get("turn_id", "")))))

    facade = LoopSessionLifecycleFacade(_MemSessionRepo(), hooks=registry)
    facade.admit_turn("t1", session_id="s1")
    facade.start_turn("t1")
    facade.stop_turn("t1")
    facade.complete_turn("t1")

    facade.admit_turn("t2", session_id="s1")
    facade.start_turn("t2")
    facade.fail_turn("t2")

    facade.admit_turn("t3", session_id="s1")
    facade.cancel_turn("t3", reason="user stop")

    events = [item[0] for item in seen]
    assert "turn.admitted" in events
    assert "turn.started" in events
    assert "turn.stopped" in events
    assert "turn.completed" in events
    assert "turn.failed" in events
    assert "turn.cancelled" in events
    assert ("turn.started", "dyn") in seen


# ---------------------------------------------------------------------------
# 2. RePromptPolicy 5 ceilings + Ctrl-C / awaiting-human disarm
# ---------------------------------------------------------------------------


def test_reprompt_tracker_enforces_all_five_ceilings_and_human_guards() -> None:
    t0 = 1_000.0
    policy = RePromptPolicy(
        max_reprompts=3,
        max_wall_seconds=30.0,
        cooldown_seconds=1.0,
        max_consecutive_no_progress=2,
        max_consecutive_failures=2,
        mode="goal_and_tasks",
    )
    tracker = RePromptTracker(policy=policy)
    tracker.arm("Finish migration cleanly", now=t0)

    # Awaiting human approval suppresses auto-reprompt.
    snap_human = ProgressSnapshot(active_goal="Ship", open_task_count=2, awaiting_human=True)
    dec_human = tracker.evaluate_turn_end(snap_human, outcome="ok", now=t0 + 2.0)
    assert dec_human.should_reprompt is False
    assert dec_human.reason == "awaiting_human"

    # Cooldown ceiling blocks rapid consecutive firing.
    snap1 = ProgressSnapshot(
        active_goal="Ship",
        open_task_count=2,
        in_progress_task_ids=("a",),
        progress_marker="step1",
    )
    d1 = tracker.evaluate_turn_end(snap1, outcome="ok", now=t0 + 2.0)
    assert d1.should_reprompt is True
    assert d1.reprompt_count == 1
    d_cool = tracker.evaluate_turn_end(snap1, outcome="ok", now=t0 + 2.2)
    assert d_cool.should_reprompt is False
    assert d_cool.reason == "cooldown"

    # Advancing progress resets no-progress counter and hits max_reprompts=3.
    snap2 = ProgressSnapshot(
        active_goal="Ship",
        open_task_count=1,
        completed_task_ids=("a",),
        in_progress_task_ids=("b",),
        progress_marker="step2",
    )
    d2 = tracker.evaluate_turn_end(snap2, outcome="ok", now=t0 + 4.0)
    assert d2.should_reprompt is True
    assert d2.reprompt_count == 2
    snap3 = ProgressSnapshot(
        active_goal="Ship",
        open_task_count=1,
        completed_task_ids=("a", "b"),
        progress_marker="step3",
    )
    d3 = tracker.evaluate_turn_end(snap3, outcome="ok", now=t0 + 6.0)
    assert d3.should_reprompt is True
    assert d3.reprompt_count == 3
    d4 = tracker.evaluate_turn_end(snap3, outcome="ok", now=t0 + 8.0)
    assert d4.should_reprompt is False
    assert d4.halt_reason == "max_reprompts_ceiling"

    # No-progress ceiling halts after 2 identical digests.
    tr_np = RePromptTracker(policy=RePromptPolicy(max_reprompts=8, cooldown_seconds=0.0, max_consecutive_no_progress=2))
    tr_np.arm("Fix flake", now=t0)
    stuck = ProgressSnapshot(active_goal="Fix flake", open_task_count=1, progress_marker="same")
    assert tr_np.evaluate_turn_end(stuck, outcome="ok", now=t0 + 1.0).should_reprompt is True
    assert tr_np.evaluate_turn_end(stuck, outcome="ok", now=t0 + 2.0).should_reprompt is True
    halted_np = tr_np.evaluate_turn_end(stuck, outcome="ok", now=t0 + 3.0)
    assert halted_np.should_reprompt is False
    assert halted_np.halt_reason == "no_progress_ceiling"

    # Repeated-failure ceiling halts after 2 failed turns.
    tr_fail = RePromptTracker(policy=RePromptPolicy(max_reprompts=8, cooldown_seconds=0.0, max_consecutive_failures=2))
    tr_fail.arm("Build target", now=t0)
    assert tr_fail.evaluate_turn_end(snap1, outcome="error", now=t0 + 1.0).should_reprompt is True
    halted_fail = tr_fail.evaluate_turn_end(snap2, outcome="error", now=t0 + 2.0)
    assert halted_fail.should_reprompt is False
    assert halted_fail.halt_reason == "repeated_failure_ceiling"

    # Max wall-clock ceiling halts when elapsed >= max_wall_seconds.
    tr_wall = RePromptTracker(policy=RePromptPolicy(max_reprompts=8, max_wall_seconds=15.0, cooldown_seconds=0.0))
    tr_wall.arm("Long task", now=t0)
    halted_wall = tr_wall.evaluate_turn_end(snap1, outcome="ok", now=t0 + 20.0)
    assert halted_wall.should_reprompt is False
    assert halted_wall.halt_reason == "max_wall_seconds_ceiling"

    # Instant pause disarm (Ctrl-C) stops reprompting until resumed.
    tr_pause = RePromptTracker(policy=RePromptPolicy(cooldown_seconds=0.0))
    tr_pause.arm("Work", now=t0)
    tr_pause.pause("interrupted")
    assert tr_pause.evaluate_turn_end(snap1, outcome="ok", now=t0 + 1.0).should_reprompt is False
    tr_pause.resume(now=t0 + 2.0)
    assert tr_pause.evaluate_turn_end(snap1, outcome="ok", now=t0 + 3.0).should_reprompt is True


# ---------------------------------------------------------------------------
# 3. WaitWatch (ci, task, file, timer) + two-phase peek/ack mailbox
# ---------------------------------------------------------------------------


def test_ci_validation_and_post_push_empty_grace_guard() -> None:
    assert is_valid_gh_repo("Krilliac/Sonder-runtime") is True
    assert is_valid_gh_repo("-evil/repo") is False
    assert is_valid_gh_repo("owner/repo --arg") is False
    assert is_valid_gh_repo("owner/../other") is False
    assert is_valid_git_branch("ag/rt-orrery-hardening") is True
    assert is_valid_git_branch("--upload-pack=bad") is False
    assert is_valid_git_branch("main..HEAD") is False
    assert is_valid_hex_sha("3f2c91866") is True
    assert is_valid_hex_sha("xyz1234") is False
    assert is_valid_task_id("task_123:sub-1") is True
    assert is_valid_task_id("bad task id") is False

    # Post-push empty list MUST stay waiting by default.
    state, _summary, counts = evaluate_ci_runs_json("[]", head_sha="3f2c918", empty_seen_polls=1)
    assert state == "waiting"
    assert counts["total"] == 0

    # Opt-in allow_empty satisfies only after empty_grace_polls elapsed.
    state_ok, _s2, _c2 = evaluate_ci_runs_json(
        "[]",
        head_sha="3f2c918",
        empty_seen_polls=3,
        allow_empty=True,
        empty_grace_polls=3,
    )
    assert state_ok == "satisfied"

    # Running check stays waiting; completed checks fire satisfied with counts.
    running_json = json.dumps([
        {"databaseId": 1, "name": "ci", "workflowName": "CI", "status": "in_progress", "conclusion": "", "headSha": "3f2c91866abc"}
    ])
    assert evaluate_ci_runs_json(running_json, head_sha="3f2c918")[0] == "waiting"

    done_json = json.dumps([
        {"databaseId": 1, "name": "ci", "workflowName": "CI", "status": "completed", "conclusion": "success", "headSha": "3f2c91866abc"},
        {"databaseId": 2, "name": "lint", "workflowName": "Lint", "status": "completed", "conclusion": "failure", "headSha": "3f2c91866abc"},
    ])
    state_done, summary_done, counts_done = evaluate_ci_runs_json(done_json, head_sha="3f2c918")
    assert state_done == "satisfied"
    assert counts_done == {"total": 2, "running": 0, "successful": 1, "failing": 1}
    assert "3f2c918" in summary_done


def test_service_watches_ci_task_file_timer_and_two_phase_mailbox(tmp_path: Path) -> None:
    now = 2_000.0
    registry = LifecycleHookRegistry()
    ci_payloads = iter([
        "[]",
        json.dumps([{"databaseId": 9, "workflowName": "CI", "status": "completed", "conclusion": "success", "headSha": "abcdef1234"}]),
    ])
    task_states = iter(["running", "completed"])

    svc = RePromptWakeupService(
        hooks=registry,
        workspace_root=tmp_path,
        ci_runner=lambda repo, branch, limit: next(ci_payloads),
        task_status_lookup=lambda task_id: next(task_states),
    )
    try:
        ci_watch = svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="ag/rt-orrery-hardening",
            head_sha="abcdef1",
            resume_prompt="Summarize CI results",
            now=now,
        )
        task_watch = svc.add_task_watch(
            "job-42",
            resume_prompt="Inspect completed job-42",
            now=now,
        )
        target_rel = "out/receipt.json"
        file_watch = svc.add_file_watch(
            target_rel,
            min_bytes=4,
            settle_polls=2,
            resume_prompt="Analyze receipt",
            now=now,
        )
        timer_watch = svc.add_timer_watch(
            10.0,
            resume_prompt="Check delayed status",
            now=now,
        )
        # RT-02: invalid delay >= timeout must be rejected before registration.
        with pytest.raises(ValueError):
            svc.add_timer_watch(50.0, timeout_seconds=5.0, resume_prompt="Invalid", now=now)
        expired_watch = svc.add_file_watch(
            "out/never-created.json",
            min_bytes=4,
            settle_polls=2,
            timeout_seconds=5.0,
            resume_prompt="Never fires normally",
            now=now,
        )

        # Outside-workspace traversal and symlink rejected fail-closed (keep outside alive during tick!).
        with pytest.raises(ValueError):
            svc.add_file_watch("../outside.txt", now=now)
        outside = tmp_path.parent / f"outside-{os.getpid()}.txt"
        outside.write_text("external", encoding="utf-8")
        esc_watch = None
        try:
            escape_link = tmp_path / "escape.json"
            try:
                escape_link.symlink_to(outside)
            except (OSError, NotImplementedError):
                escape_link = None  # type: ignore[assignment]
            if escape_link is not None:
                esc_watch = svc.add_file_watch("escape.json", settle_polls=1, now=now)

            # First tick: CI empty (waiting), task running (waiting), file missing, timers pending.
            emitted1 = svc.tick(now=now + 1.0)
            assert emitted1 == ()

            # Create receipt file; first seen poll must NOT fire until settle_polls=2.
            receipt_path = tmp_path / target_rel
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text('{"ok":true}', encoding="utf-8")

            emitted2 = svc.tick(now=now + 6.0)
            events_by_watch = {m.watch_id: m.event for m in emitted2}
            assert events_by_watch[ci_watch.watch_id] == "wait.satisfied"
            assert events_by_watch[task_watch.watch_id] == "wait.satisfied"
            assert events_by_watch[expired_watch.watch_id] == "wait.expired"
            assert file_watch.watch_id not in events_by_watch
            assert timer_watch.watch_id not in events_by_watch
            if esc_watch is not None:
                assert esc_watch.watch_id not in events_by_watch

            # Next tick: file has 2 identical (size, mtime_ns) polls -> fires; timer >= 10s -> fires.
            emitted3 = svc.tick(now=now + 11.0)
            events_by_watch3 = {m.watch_id: m.event for m in emitted3}
            assert events_by_watch3[file_watch.watch_id] == "wait.satisfied"
            assert events_by_watch3[timer_watch.watch_id] == "wait.satisfied"
            if esc_watch is not None:
                assert esc_watch.watch_id not in events_by_watch3
        finally:
            outside.unlink(missing_ok=True)

        # Two-phase peek/commit guarantees at-most-once delivery without dropping on release.
        first = svc.peek_idle_wakeup()
        assert first is not None
        svc.release_wakeup(first.wakeup_id)
        same = svc.peek_idle_wakeup()
        assert same is not None and same.wakeup_id == first.wakeup_id
        assert svc.ack_wakeup(first.wakeup_id) is True
        assert svc.ack_wakeup(first.wakeup_id) is False
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 4. Non-clobbering idle composer wakeup_poll
# ---------------------------------------------------------------------------


def test_menu_state_wakeup_poll_wakes_only_on_empty_buffer() -> None:
    queued = ["Check CI status now"]

    def _poll() -> str | None:
        return queued.pop(0) if queued else None

    # Partial user buffer MUST NOT invoke wakeup_poll or clobber text.
    typing_state = slash_menu.MenuState(completer=_dummy_completer, buffer="git st")
    assert slash_menu.poll_idle_wakeup(typing_state, _poll) is None
    assert typing_state.buffer == "git st"
    assert queued == ["Check CI status now"]

    # Mid-escape sequence MUST NOT wake.
    empty_state = slash_menu.MenuState(completer=_dummy_completer)
    assert slash_menu.poll_idle_wakeup(empty_state, _poll, in_escape=True) is None
    assert queued == ["Check CI status now"]

    # Empty idle buffer wakes immediately and returns the wakeup line.
    woke = slash_menu.poll_idle_wakeup(empty_state, _poll)
    assert woke == "Check CI status now"
    assert queued == []


# ---------------------------------------------------------------------------
# 5. Facades, machine output, and MCP tool reprompt_watch
# ---------------------------------------------------------------------------


def test_reprompt_watch_facades_machine_output_and_mcp_tool(tmp_path: Path) -> None:
    assert rw_facade.parse_reprompt_command("status").action == "status"
    assert rw_facade.parse_reprompt_command("--json").action == "json"
    armed = rw_facade.parse_reprompt_command("arm --max 5 Finish Wave 12B")
    assert armed.action == "arm"
    assert armed.max_reprompts == 5
    assert armed.objective == "Finish Wave 12B"
    assert rw_facade.parse_reprompt_command("pause").action == "pause"
    assert rw_facade.parse_reprompt_command("resume").action == "resume"
    assert rw_facade.parse_reprompt_command("cancel").action == "cancel"

    ci_cmd = rw_facade.parse_watch_command(
        "ci --repo Krilliac/Sonder-runtime --branch main --sha 3f2c918 --timeout 120 --prompt Review CI"
    )
    assert ci_cmd.action == "ci"
    assert ci_cmd.repo == "Krilliac/Sonder-runtime"
    assert ci_cmd.branch == "main"
    assert ci_cmd.head_sha == "3f2c918"
    assert ci_cmd.timeout_seconds == 120.0
    assert ci_cmd.resume_prompt == "Review CI"

    payload = repl_machine_output.turn_payload(
        "done",
        elapsed_ms=12,
        wakeup={"kind": "ci", "watch_id": "w1", "event": "wait.satisfied"},
    )
    assert payload["wakeup"] == {"kind": "ci", "watch_id": "w1", "event": "wait.satisfied"}

    reset_default_service_for_tests()
    svc = RePromptWakeupService(workspace_root=tmp_path)
    try:
        r_arm = run_reprompt_watch(
            {"action": "arm_reprompt", "objective": "Complete docs", "max_reprompts": 4},
            service=svc,
        )
        assert r_arm["ok"] is True
        r_watch = run_reprompt_watch(
            {"action": "watch", "kind": "timer", "delay_seconds": 30, "resume_prompt": "Check status"},
            service=svc,
        )
        assert r_watch["ok"] is True
        wid = r_watch["watch"]["watch_id"]
        r_status = run_reprompt_watch({"action": "status"}, service=svc)
        assert r_status["ok"] is True
        assert len(r_status["watches"]) == 1
        assert run_reprompt_watch({"action": "pause"}, service=svc)["ok"] is True
        assert run_reprompt_watch({"action": "resume"}, service=svc)["ok"] is True
        assert run_reprompt_watch({"action": "cancel", "watch_id": wid}, service=svc)["ok"] is True
        # Invalid CI repo rejected fail-closed.
        bad = run_reprompt_watch(
            {"action": "watch", "kind": "ci", "repo": "-flag/inject", "branch": "main"},
            service=svc,
        )
        assert bad["ok"] is False
    finally:
        svc.close()
        reset_default_service_for_tests()


def test_wave12b_r2_throttling_epoch_numeric_guards_and_win_backslash(tmp_path: Path) -> None:
    # 1. poll_interval_seconds throttling in tick().
    calls = 0

    def _counting_ci(repo: str, branch: str, limit: int) -> str:
        nonlocal calls
        calls += 1
        return "[]"

    svc = RePromptWakeupService(workspace_root=tmp_path, ci_runner=_counting_ci)
    try:
        svc.add_ci_watch(
            repo="Krilliac/Sonder-runtime",
            branch="main",
            poll_interval_seconds=10.0,
            now=100.0,
        )
        svc.tick(now=101.0)
        svc.tick(now=105.0)
        svc.tick(now=109.0)
        assert calls == 1
        svc.tick(now=111.0)
        assert calls == 2

        # 2. cancel() -> arm() with identical progress_marker must deliver on new epoch.
        snap = ProgressSnapshot(active_goal="Ship", open_task_count=1, progress_marker="same")
        svc.arm("Obj 1", now=200.0)
        d1 = svc.on_turn_end(snap, outcome="ok", now=201.0)
        assert d1.should_reprompt is True
        m1 = svc.peek_idle_wakeup()
        assert m1 is not None and svc.ack_wakeup(m1.wakeup_id) is True

        svc.cancel()
        svc.arm("Obj 1", now=210.0)
        d2 = svc.on_turn_end(snap, outcome="ok", now=211.0)
        assert d2.should_reprompt is True
        m2 = svc.peek_idle_wakeup()
        assert m2 is not None and m2.wakeup_id != m1.wakeup_id

        # 3. Strict bool / NaN / Inf / OverflowError rejection.
        for bad_num in (True, False, float("nan"), float("inf"), 10**400):
            with pytest.raises(ValueError):
                RePromptWakeupService(watcher_interval_seconds=bad_num)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                svc.add_timer_watch(bad_num)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                svc.add_ci_watch(
                    repo="Krilliac/Sonder-runtime",
                    branch="main",
                    poll_interval_seconds=bad_num,  # type: ignore[arg-type]
                )
            with pytest.raises(ValueError):
                svc.add_task_watch("job-1", timeout_seconds=bad_num)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                svc.add_file_watch("out/a.txt", min_bytes=bad_num)  # type: ignore[arg-type]
    finally:
        svc.close()

    # 4. Windows backslash preservation in /watch file facade.
    win_cmd = rw_facade.parse_watch_command(r'file "out\receipt.json" --prompt Check receipt')
    assert win_cmd.action == "file"
    assert win_cmd.relpath == r"out\receipt.json"
    assert win_cmd.resume_prompt == "Check receipt"

    # 5. Live _read_line_raw must NOT busy-poll wakeup_poll faster than wakeup_poll_interval.
    poll_calls = 0

    def _counted_poll() -> str | None:
        nonlocal poll_calls
        poll_calls += 1
        return "Wakeup ready" if poll_calls >= 2 else None

    st_ticks = iter([False] * 40)

    class _IdleMsvcrt:
        def getwch(self) -> str:
            return "\r"

        def kbhit(self) -> bool:
            return next(st_ticks, False)

    import io
    orig_msvcrt = slash_menu._msvcrt
    orig_stdout = slash_menu.sys.stdout
    orig_vt = slash_menu.enable_vt
    orig_sz = slash_menu._terminal_size
    slash_menu._msvcrt = lambda: _IdleMsvcrt()  # type: ignore[assignment]
    slash_menu.sys.stdout = io.StringIO()
    slash_menu.enable_vt = lambda: False  # type: ignore[assignment]
    slash_menu._terminal_size = lambda: (80, 24)  # type: ignore[assignment]
    try:
        res_line = slash_menu._read_line_raw(
            "> ",
            completer=_dummy_completer,
            wakeup_poll=_counted_poll,
            wakeup_poll_interval=0.05,
        )
        assert res_line == "Wakeup ready"
        assert poll_calls == 2
    finally:
        slash_menu._msvcrt = orig_msvcrt
        slash_menu.sys.stdout = orig_stdout
        slash_menu.enable_vt = orig_vt
        slash_menu._terminal_size = orig_sz
