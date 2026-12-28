"""Wave-16B Runtime verification tests.

Covers:
- Deliverable 1: Bounded short-TTL cache on POSIX
  NativeExtensionMemoryLimiter.process_job_support() / containment_capabilities()
  across fresh default instances, monotonic expiry, refresh bypass, max-entry
  eviction, and strict isolation for custom injected test hooks.
- Deliverable 2: Redacted git_mutation_guard summary inside
  runtime_resilience_check() (active_count + unique sanitized basenames, zero
  drive letters / directory prefixes / path separators, raw guard_snapshot()
  preserved for backwards compatibility).
- Deliverable 3: Active PressureGateway resolution through direct gateway,
  owner._APP_GRAPH.model_gateway, sonder_doctor wrapper, loaded runtime.server,
  REPL _active_doctor_owner(), and doctor_formatting Fleet Pressure rendering.
- Deliverable 4: Real behavioral tests for the 4 Wave-24 wired orphans
  (cleanup_observation, reset_model_advertisement_cache, list_checkpoints,
  phase_evidence).
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from runtime import sonder_doctor
from sonder_runtime.adapters import git_mutation_guard, legacy_chat_bridge
from sonder_runtime.adapters.extensions import memory_limits
from sonder_runtime.adapters.extensions.memory_limits import (
    ExtensionMemoryLimitError,
    NativeExtensionMemoryLimiter,
    ProcessContainmentResult,
    _WindowsJobToken,
    clear_process_job_support_cache,
)
from sonder_runtime.adapters.fleet_admission import PressureGateway
from sonder_runtime.adapters.inspection.runtime_resilience import runtime_resilience_check
from sonder_runtime.adapters.persistence.checkpoint_store import (
    CheckpointStore,
    retire_session_checkpoints,
)
from sonder_runtime.application.ports.runtime_owner import OwnerRefused
from sonder_runtime.bootstrap.doctor_checks import (
    _resolve_active_pressure_gateway,
    reprompt_prediction_doctor_summary,
)
from sonder_runtime.bootstrap.doctor_formatting import (
    format_reprompt_prediction_doctor_summary,
)
from sonder_runtime.bootstrap.managed_configuration import MANIFEST_DIGEST
from sonder_runtime.bootstrap.managed_runtime_owner import ManagedRuntimeOwner
from sonder_runtime.domain.automation.checkpoint import Checkpoint
from sonder_runtime.interfaces.http import serve as http_serve
from sonder_runtime.interfaces.repl import repl as repl_mod


# --- Deliverable 1: POSIX process_job_support() bounded short-TTL cache ------


def test_posix_process_job_support_shared_cache_ttl_and_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_process_job_support_cache()
    clock = [1000.0]
    probes: list[tuple[str, bool]] = []

    monkeypatch.setattr(memory_limits.time, "monotonic", lambda: clock[0])

    def fake_systemd_tools(_self: NativeExtensionMemoryLimiter) -> tuple[str, str, bool]:
        return ("/usr/bin/systemd-run", "/usr/bin/systemctl", True)

    def fake_probe(
        _self: NativeExtensionMemoryLimiter,
        systemctl: str,
        *,
        user_scope: bool,
    ) -> tuple[bool, str]:
        probes.append((systemctl, user_scope))
        return (True, f"systemd manager is running #{len(probes)}")

    monkeypatch.setattr(NativeExtensionMemoryLimiter, "_systemd_tools", fake_systemd_tools)
    monkeypatch.setattr(NativeExtensionMemoryLimiter, "_probe_systemd_manager", fake_probe)
    try:
        first = NativeExtensionMemoryLimiter(platform_name="posix").process_job_support()
        assert first == (True, "systemd manager is running #1")
        assert len(probes) == 1

        # Fresh instance within TTL reuses shared cache.
        clock[0] = 1015.0
        second = NativeExtensionMemoryLimiter(platform_name="posix").containment_capabilities()
        assert second["job_scope_supported"] is True
        assert second["detail"] == "systemd manager is running #1"
        assert len(probes) == 1

        # Advancing past 30.0s TTL triggers a fresh probe.
        clock[0] = 1031.0
        third = NativeExtensionMemoryLimiter(platform_name="posix").process_job_support()
        assert third == (True, "systemd manager is running #2")
        assert len(probes) == 2

        # refresh=True bypasses a warm entry.
        fourth = NativeExtensionMemoryLimiter(platform_name="posix").containment_capabilities(
            refresh=True,
        )
        assert fourth["detail"] == "systemd manager is running #3"
        assert len(probes) == 3

        # Clearing cache forces next call to re-probe.
        clear_process_job_support_cache()
        fifth = NativeExtensionMemoryLimiter(platform_name="posix").process_job_support()
        assert fifth == (True, "systemd manager is running #4")
        assert len(probes) == 4
    finally:
        clear_process_job_support_cache()


def test_posix_process_job_support_custom_hooks_isolated() -> None:
    clear_process_job_support_cache()
    clock_a = [10.0]
    clock_b = [10.0]
    calls_a: list[int] = []
    calls_b: list[int] = []

    def make_runner(bucket: list[int], state: str):
        def runner(*_args: Any, **_kwargs: Any) -> Any:
            bucket.append(1)
            return SimpleNamespace(returncode=0, stdout=f"{state}\n", stderr="")

        return runner

    limiter_a = NativeExtensionMemoryLimiter(
        platform_name="posix",
        which=lambda name: f"/usr/bin/{name}",
        command_runner=make_runner(calls_a, "running"),
        monotonic=lambda: clock_a[0],
        systemd_user=True,
    )
    limiter_b = NativeExtensionMemoryLimiter(
        platform_name="posix",
        which=lambda name: f"/usr/bin/{name}",
        command_runner=make_runner(calls_b, "degraded"),
        monotonic=lambda: clock_b[0],
        systemd_user=True,
    )

    try:
        assert limiter_a.process_job_support()[1] == "systemd manager is running"
        assert limiter_b.process_job_support()[1] == "systemd manager is degraded"
        assert len(calls_a) == 1
        assert len(calls_b) == 1
        # Shared module-level cache was untouched by custom hooks.
        assert memory_limits._PROCESS_JOB_SUPPORT_CACHE == {}

        # Repeated calls on each instance hit its own short-TTL cache.
        clock_a[0] = 20.0
        assert limiter_a.process_job_support()[1] == "systemd manager is running"
        assert len(calls_a) == 1

        clock_a[0] = 41.0
        assert limiter_a.process_job_support()[1] == "systemd manager is running"
        assert len(calls_a) == 2
        assert len(calls_b) == 1
    finally:
        clear_process_job_support_cache()


def test_posix_process_job_support_cache_bounded_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_process_job_support_cache()
    clock = [500.0]
    counter = [0]

    monkeypatch.setattr(memory_limits.time, "monotonic", lambda: clock[0])

    def fake_probe(
        _self: NativeExtensionMemoryLimiter,
        systemctl: str,
        *,
        user_scope: bool,
    ) -> tuple[bool, str]:
        counter[0] += 1
        return (True, f"{systemctl}:{user_scope}:{counter[0]}")

    monkeypatch.setattr(NativeExtensionMemoryLimiter, "_probe_systemd_manager", fake_probe)
    try:
        for idx in range(memory_limits._PROCESS_JOB_SUPPORT_CACHE_MAX_ENTRIES + 4):
            monkeypatch.setattr(
                NativeExtensionMemoryLimiter,
                "_systemd_tools",
                lambda _self, i=idx: ("/usr/bin/systemd-run", f"systemctl-{i}", True),
            )
            NativeExtensionMemoryLimiter(platform_name="posix").process_job_support()
            clock[0] += 0.1
        assert len(memory_limits._PROCESS_JOB_SUPPORT_CACHE) <= (
            memory_limits._PROCESS_JOB_SUPPORT_CACHE_MAX_ENTRIES
        )
    finally:
        clear_process_job_support_cache()


def test_posix_process_job_support_thread_safe_warm_cache_hits() -> None:
    calls = [0]
    call_lock = threading.Lock()
    entered = threading.Event()

    def slow_runner(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        time.sleep(0.02)
        with call_lock:
            calls[0] += 1
        return SimpleNamespace(returncode=0, stdout="running\n", stderr="")

    limiter = NativeExtensionMemoryLimiter(
        platform_name="posix",
        which=lambda name: f"/usr/bin/{name}",
        command_runner=slow_runner,
        monotonic=time.monotonic,
        systemd_user=True,
    )
    results: list[tuple[bool, str]] = []
    res_lock = threading.Lock()

    def worker() -> None:
        out = limiter.process_job_support()
        with res_lock:
            results.append(out)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert len(results) == 4
    assert all(item == (True, "systemd manager is running") for item in results)
    # Subsequent call after warm fill hits cache without probing again.
    before = calls[0]
    assert limiter.process_job_support() == (True, "systemd manager is running")
    assert calls[0] == before


# --- Deliverable 2: Sanitized git_mutation_guard summary ---------------------


def test_runtime_resilience_check_redacts_git_mutation_guard_paths(
    tmp_path: Path,
) -> None:
    git_mutation_guard.reset_for_tests()
    repo_dir = tmp_path / "private_parent" / "my-worktree"
    (repo_dir / ".git").mkdir(parents=True)

    with git_mutation_guard.guard_git_mutation(repo_dir, "git_commit"):
        raw = git_mutation_guard.guard_snapshot()
        assert "active_count" not in raw
        assert len(raw["active"]) == 1

        report = runtime_resilience_check()
        guard_summary = report["git_mutation_guard"]
        assert guard_summary["guard"] == git_mutation_guard.GUARD_NAME
        assert guard_summary["active_count"] == 1
        assert guard_summary["active"] == {"my-worktree": "git_commit"}

        for label in guard_summary["active"]:
            assert ":" not in label
            assert "/" not in label
            assert "\\" not in label
            assert "private_parent" not in label

    idle = runtime_resilience_check()["git_mutation_guard"]
    assert idle["active_count"] == 0
    assert idle["active"] == {}


def test_git_mutation_guard_redacts_duplicate_basenames_and_roots(
    tmp_path: Path,
) -> None:
    git_mutation_guard.reset_for_tests()
    first = tmp_path / "slot_a" / "shared-name"
    second = tmp_path / "slot_b" / "shared-name"
    third = tmp_path / "slot_c" / "shared-name#2"
    (first / ".git").mkdir(parents=True)
    (second / ".git").mkdir(parents=True)
    (third / ".git").mkdir(parents=True)

    with (
        git_mutation_guard.guard_git_mutation(first, "git_merge"),
        git_mutation_guard.guard_git_mutation(second, "git_checkout"),
        git_mutation_guard.guard_git_mutation(third, "git_tag"),
    ):
        redacted = git_mutation_guard.guard_snapshot(redact_paths=True)
        assert redacted["active_count"] == 3
        assert len(redacted["active"]) == 3
        assert sorted(redacted["active"].keys()) == [
            "shared-name",
            "shared-name#2",
            "shared-name#2#2",
        ]
        assert sorted(redacted["active"].values()) == [
            "git_checkout",
            "git_merge",
            "git_tag",
        ]
        for label in redacted["active"]:
            assert ":" not in label and "/" not in label and "\\" not in label

    assert git_mutation_guard._sanitize_worktree_label("") == "root"
    assert git_mutation_guard._sanitize_worktree_label("C:\\") == "root"
    assert git_mutation_guard._sanitize_worktree_label("/") == "root"


# --- Deliverable 3: Active PressureGateway forwarding & formatting -----------


def test_doctor_summary_resolves_pressure_gateway_via_owner_and_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = PressureGateway(inner=object(), source=lambda: "low")
    pg.admit(None)
    pg.admit(None)
    owner = SimpleNamespace(_APP_GRAPH=SimpleNamespace(model_gateway=pg))

    # Direct gateway argument.
    direct = reprompt_prediction_doctor_summary(gateway=pg)
    assert direct["fleet_pressure"] == {"admitted": 2, "shed": 0, "total": 2}
    rendered = format_reprompt_prediction_doctor_summary(direct)
    assert "Fleet Pressure: admitted=2 shed=0 total=2" in rendered

    # Resolved through owner._APP_GRAPH.model_gateway when gateway=None.
    via_owner = reprompt_prediction_doctor_summary(owner=owner)
    assert via_owner["fleet_pressure"] == pg.pressure_counts()

    # Still finds PressureGateway on owner when a non-PressureGateway inner is passed.
    via_inner_and_owner = reprompt_prediction_doctor_summary(gateway=object(), owner=owner)
    assert via_inner_and_owner["fleet_pressure"] == pg.pressure_counts()

    # sonder_doctor wrapper forwards owner cleanly.
    via_wrapper = sonder_doctor.reprompt_prediction_doctor_summary(owner=owner)
    assert via_wrapper["fleet_pressure"] == pg.pressure_counts()

    # Loaded runtime.server fallback when both gateway and owner are omitted.
    monkeypatch.setitem(sys.modules, "runtime.server", owner)
    via_module = reprompt_prediction_doctor_summary()
    assert via_module["fleet_pressure"] == pg.pressure_counts()


def test_resolve_active_pressure_gateway_bounds_mocks_cycles_and_depth() -> None:
    from unittest.mock import MagicMock

    # Unbounded MagicMock synthesizing child attributes must terminate promptly.
    start = time.perf_counter()
    assert _resolve_active_pressure_gateway(MagicMock(), None) is None
    assert (time.perf_counter() - start) < 0.2

    # Reference cycle terminates with None.
    node_a = SimpleNamespace(inner=None)
    node_b = SimpleNamespace(inner=node_a)
    node_a.inner = node_b
    assert _resolve_active_pressure_gateway(node_a, None) is None

    # Proxy whose getattr raises arbitrary Exception fails closed cleanly.
    class _BrokenProxy:
        def __getattr__(self, _name: str) -> object:
            raise RuntimeError("proxy unavailable")

    assert _resolve_active_pressure_gateway(_BrokenProxy(), _BrokenProxy()) is None

    # PressureGateway deeper than max_depth (6) is ignored.
    pg = PressureGateway(inner=object(), source=lambda: "low")
    deep: object = pg
    for _ in range(7):
        deep = SimpleNamespace(inner=deep)
    assert _resolve_active_pressure_gateway(deep, None) is None

    # PressureGateway within max_depth (6) is resolved.
    within: object = pg
    for _ in range(6):
        within = SimpleNamespace(inner=within)
    assert _resolve_active_pressure_gateway(within, None) is pg


def test_repl_active_doctor_owner_handles_unbound_and_bound_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repl_mod, "_legacy_runtime", None)
    assert repl_mod._active_doctor_owner() is None

    fake_runtime = SimpleNamespace(_APP_GRAPH=SimpleNamespace(model_gateway=object()))
    repl_mod.configure_legacy_runtime(fake_runtime)
    try:
        assert repl_mod._active_doctor_owner() is fake_runtime
    finally:
        monkeypatch.setattr(repl_mod, "_legacy_runtime", None)


# --- Deliverable 4: 4 Wave-24 wired orphans ----------------------------------


def test_windows_job_token_close_reports_cleanup_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _WindowsJobToken(handle=123, close_handle=lambda _h: True)
    token._last_observation = (2, (258, 258))
    monkeypatch.setattr(
        token,
        "quiesce",
        lambda *, force, exit_grace=0.0: ProcessContainmentResult(
            False,
            forced=force,
            detail="deadline elapsed",
        ),
    )
    with pytest.raises(
        ExtensionMemoryLimitError,
        match="last observation: active=2",
    ):
        token.close()

    token_empty = _WindowsJobToken(handle=456, close_handle=lambda _h: True)
    monkeypatch.setattr(
        token_empty,
        "quiesce",
        lambda *, force, exit_grace=0.0: ProcessContainmentResult(
            False,
            forced=force,
            detail="deadline elapsed",
        ),
    )
    with pytest.raises(ExtensionMemoryLimitError) as exc_info:
        token_empty.close()
    assert str(exc_info.value) == "Windows job is not proven quiescent"


def test_serve_live_reload_resets_model_advertisement_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resets: list[int] = []
    monkeypatch.setattr(
        legacy_chat_bridge,
        "reset_model_advertisement_cache",
        lambda: resets.append(1),
    )
    monkeypatch.setattr(http_serve, "configure_legacy_runtime", lambda _srv: None)
    monkeypatch.setattr(http_serve, "grounding", http_serve.grounding)

    # Non-server reload does not flush model advertisement cache.
    monkeypatch.setattr(
        http_serve.live_reload,
        "reload_changed_modules",
        lambda _names: {"grounding": object()},
    )
    http_serve._maybe_live_reload()
    assert resets == []

    # Server reload flushes model advertisement cache.
    monkeypatch.setattr(
        http_serve.live_reload,
        "reload_changed_modules",
        lambda _names: {"server": SimpleNamespace()},
    )
    http_serve._maybe_live_reload()
    assert resets == [1]


def test_retire_session_checkpoints_queries_list_checkpoints_for_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CheckpointStore(":memory:")
    store.save(
        Checkpoint(
            session_id="s-audit",
            step_index=3,
            status="running",
            context={},
            created_at=1.0,
            checkpoint_id="cp-a",
        )
    )
    store.save(
        Checkpoint(
            session_id="s-audit",
            step_index=7,
            status="running",
            context={},
            created_at=2.0,
            checkpoint_id="cp-b",
        )
    )
    events: list[tuple[str, dict[str, object]]] = []
    res = retire_session_checkpoints(
        store,
        "s-audit",
        terminal_durable=True,
        audit_event=lambda code, detail: events.append((code, detail)),
    )
    assert res == {"deleted_checkpoints": 2, "status": "cleared"}
    assert events == [
        (
            "SESSION_CHECKPOINT_CLEARED",
            {"deleted_checkpoints": 2, "status": "cleared", "last_step_index": 7},
        )
    ]
    assert store.list_checkpoints("s-audit") == []

    # When audit_event is None, list_checkpoints is skipped completely.
    store.save(
        Checkpoint(
            session_id="s-no-audit",
            step_index=1,
            status="running",
            context={},
            created_at=3.0,
            checkpoint_id="cp-c",
        )
    )
    calls: list[str] = []
    orig_list = store.list_checkpoints

    def spy_list(session_id: str, limit: int = 10) -> list[Checkpoint]:
        calls.append(session_id)
        return orig_list(session_id, limit=limit)

    monkeypatch.setattr(store, "list_checkpoints", spy_list)
    res_no_audit = retire_session_checkpoints(
        store,
        "s-no-audit",
        terminal_durable=True,
        audit_event=None,
    )
    assert res_no_audit == {"deleted_checkpoints": 1, "status": "cleared"}
    assert calls == []

    # Malformed/failing list_checkpoints never blocks session retirement.
    store.save(
        Checkpoint(
            session_id="s-bad-row",
            step_index=2,
            status="running",
            context={},
            created_at=4.0,
            checkpoint_id="cp-d",
        )
    )

    def boom_list(_session_id: str, limit: int = 10) -> list[Checkpoint]:
        del limit
        raise ValueError("corrupt context_json")

    monkeypatch.setattr(store, "list_checkpoints", boom_list)
    bad_events: list[tuple[str, dict[str, object]]] = []
    res_bad = retire_session_checkpoints(
        store,
        "s-bad-row",
        terminal_durable=True,
        audit_event=lambda code, detail: bad_events.append((code, detail)),
    )
    assert res_bad == {"deleted_checkpoints": 1, "status": "cleared"}
    assert bad_events == [
        ("SESSION_CHECKPOINT_CLEARED", {"deleted_checkpoints": 1, "status": "cleared"})
    ]
    assert orig_list("s-bad-row") == []


def test_managed_runtime_owner_launch_prepared_verifies_phase_evidence() -> None:
    class _FakeJournal:
        def __init__(self, prior: dict[str, object] | None) -> None:
            self.prior = prior
            self.queried: list[tuple[object, str]] = []
            self.recorded: list[tuple[object, str, dict[str, object]]] = []

        def selected_config(self) -> dict[str, object]:
            return {"generation": 1}

        def phase_evidence(self, command: object, phase: str) -> dict[str, object] | None:
            self.queried.append((command, phase))
            return self.prior

        def phase(self, command: object, phase: str, evidence: dict[str, object]) -> None:
            self.recorded.append((command, phase, evidence))

    expected = {"config": {"generation": 1}, "manifest": MANIFEST_DIGEST}
    owner = object.__new__(ManagedRuntimeOwner)

    # Fresh launch (no prior evidence) records STARTING.
    journal_fresh = _FakeJournal(None)
    owner.journal = journal_fresh  # type: ignore[assignment]
    with pytest.raises(AttributeError):
        # super()._launch_prepared fails because _process is intentionally unconstructed;
        # we verify journal.phase_evidence and journal.phase ran with exact args first.
        ManagedRuntimeOwner._launch_prepared(owner, "cmd-1")  # type: ignore[arg-type]
    assert journal_fresh.queried == [("cmd-1", "STARTING")]
    assert journal_fresh.recorded == [("cmd-1", "STARTING", expected)]

    # Mismatched prior evidence is refused before calling journal.phase().
    journal_bad = _FakeJournal({"config": {"generation": 2}, "manifest": MANIFEST_DIGEST})
    owner.journal = journal_bad  # type: ignore[assignment]
    with pytest.raises(OwnerRefused, match="managed phase identity conflict"):
        ManagedRuntimeOwner._launch_prepared(owner, "cmd-2")  # type: ignore[arg-type]
    assert journal_bad.queried == [("cmd-2", "STARTING")]
    assert journal_bad.recorded == []
