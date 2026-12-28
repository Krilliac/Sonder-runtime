"""Wave-15D integration tests: RT-01..RT-04, CPLM sidecar contract parity, P5.2, and p5_snapshot."""
from __future__ import annotations

import hashlib
import json
import struct
import subprocess
from pathlib import Path

import pytest

from sonder_runtime.adapters.inference import cplm_sidecar
from sonder_runtime.adapters.persistence.next_prompt_store import (
    DEFAULT_FILENAME,
    MAX_P5_SNAPSHOT_BYTES,
    P5_SNAPSHOT_DIRNAME,
    JsonNextPromptStore,
)
from sonder_runtime.adapters.workspace_git_signal import collect_workspace_signal
from sonder_runtime.application.lifecycle_hooks import (
    RePromptJournal,
    RePromptWakeupService,
)
from sonder_runtime.application.prediction.next_prompt_service import NextPromptService
from sonder_runtime.domain.doctor_status import STATUS_FAIL, STATUS_OK
from sonder_runtime.domain.factored_ctw_planner import Frozen, P4ConformalCtwPlanner, Signal
from sonder_runtime.domain.next_prompt import TurnContext, derive_scope_id
from sonder_runtime.domain.p5_2_workspace_predictor import (
    CAPACITY,
    EMPTY,
    MAX_SNAPSHOT_BYTES,
    P5_MAX_TARGET_CHARS,
    SNAPSHOT_BOUND,
    TARGET_RANKER_BACKEND,
    P5TargetPredictor,
    WorkspaceIndex,
    WorkspaceSignal,
    is_safe_slot_target,
)
from sonder_runtime.domain.p5_target_predictor import P5TargetPredictor as LegacyP5Predictor


# ---------------------------------------------------------------------------
# 1. Daybreak lane01 RT-01..RT-04 fixes in RePromptWakeupService
# ---------------------------------------------------------------------------


def test_rt01_auto_watch_flag_survives_multiple_restarts(tmp_path: Path) -> None:
    wall = [1000.0]
    mono = [0.0]
    jpath = tmp_path / "auto.json"

    def make_svc() -> RePromptWakeupService:
        return RePromptWakeupService(
            journal_path=jpath,
            journal_scope="synthetic",
            clock=lambda: wall[0],
            monotonic_clock=lambda: mono[0],
        )

    svc = make_svc()
    spec = svc.add_task_watch("task-123", _automatic=True)
    assert spec.watch_id in svc._auto_watch_ids
    svc.close()

    for restart in range(1, 4):
        svc = make_svc()
        try:
            loaded = RePromptJournal(jpath).load()
            assert loaded is not None
            assert loaded["watches"][0]["spec"]["automatic"] is True, f"restart {restart}"
            assert spec.watch_id in svc._auto_watch_ids, f"restart {restart}"
        finally:
            svc.close()


@pytest.mark.parametrize(
    ("delay", "timeout"),
    [
        (10.0, 5.0),
        (10.0, 10.0),
        (86_400.0, None),
        (86_395.0, None),
    ],
)
def test_rt02_timer_rejects_unrecoverable_timing_before_commit(
    tmp_path: Path, delay: float, timeout: float | None
) -> None:
    jpath = tmp_path / "timer.json"
    svc = RePromptWakeupService(journal_path=jpath, journal_scope="synthetic")
    try:
        with pytest.raises(ValueError):
            svc.add_timer_watch(delay, timeout_seconds=timeout)
        assert svc.pending_count() == 0
        loaded = RePromptJournal(jpath).load()
        assert loaded is not None and loaded["watches"] == []
    finally:
        svc.close()

    # Reopening must succeed cleanly.
    reopened = RePromptWakeupService(journal_path=jpath, journal_scope="synthetic")
    try:
        assert reopened.pending_count() == 0
    finally:
        reopened.close()


def test_rt02_valid_timer_near_max_round_trips(tmp_path: Path) -> None:
    jpath = tmp_path / "valid_timer.json"
    svc = RePromptWakeupService(journal_path=jpath, journal_scope="synthetic")
    spec = svc.add_timer_watch(86_399.0, timeout_seconds=86_400.0)
    svc.close()

    reopened = RePromptWakeupService(journal_path=jpath, journal_scope="synthetic")
    try:
        watches = reopened.list_watches()
        assert len(watches) == 1
        assert watches[0]["watch_id"] == spec.watch_id
    finally:
        reopened.close()


def test_rt03_backward_wall_clock_jump_does_not_starve_journal_polling(tmp_path: Path) -> None:
    wall = [1000.0]
    mono = [0.0]
    calls: list[str] = []
    status = ["RUNNING"]

    def lookup(task_id: str) -> str:
        calls.append(task_id)
        return status[0]

    svc = RePromptWakeupService(
        journal_path=tmp_path / "poll.json",
        journal_scope="synthetic",
        clock=lambda: wall[0],
        monotonic_clock=lambda: mono[0],
        task_status_lookup=lookup,
    )
    try:
        svc.add_task_watch("task-456", timeout_seconds=30.0, poll_interval_seconds=1.0)
        assert svc.tick() == ()
        assert len(calls) == 1

        # Backward wall-clock jump while monotonic clock advances past poll_interval_seconds.
        wall[0] = 0.0
        mono[0] = 2.0
        status[0] = "COMPLETED"
        emitted = svc.tick()
        assert len(calls) == 2
        assert len(emitted) == 1
        assert emitted[0].event == "wait.satisfied"
    finally:
        svc.close()


def test_rt04_recovered_pending_watch_starts_background_watcher(tmp_path: Path) -> None:
    jpath = tmp_path / "watcher.json"
    empty_svc = RePromptWakeupService(
        journal_path=jpath,
        journal_scope="synthetic",
        auto_start_watcher=True,
    )
    try:
        assert empty_svc._watcher_thread is None
        empty_svc.add_task_watch("task-999")
    finally:
        empty_svc.close()

    reopened = RePromptWakeupService(
        journal_path=jpath,
        journal_scope="synthetic",
        auto_start_watcher=True,
    )
    try:
        assert len(reopened.list_watches()) == 1
        assert reopened._watcher_thread is not None
        assert reopened._watcher_thread.is_alive()
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 2. CPLM sidecar contract parity: rank-0 scalars & OCSR14 header digest/size
# ---------------------------------------------------------------------------


def _build_ocsr14_blob(
    *,
    bi_rows: int = 2,
    bi_nnz: int = 4,
    skip_rows: int = 2,
    skip_nnz: int = 4,
    uni_rows: int = 3,
    uni_nnz: int = 6,
    stems: int = 2,
    members: int = 5,
    raw_flags: int = cplm_sidecar.RANS_V1_MODE_ANS,
    tokenizer_sha: bytes = b"\x11" * 32,
    payload_sha: bytes = b"\x22" * 32,
) -> tuple[bytes, int]:
    vocab = cplm_sidecar.RANS_V1_VOCAB_SIZE
    raw_bytes = (
        2 * (stems + 1 + members + vocab)
        + 8 * (vocab + 1)
        + (6 * bi_rows + 4 * bi_nnz + 4)
        + (6 * skip_rows + 4 * skip_nnz + 4)
        + (6 * uni_rows + 4 * uni_nnz + 4)
    )
    blob = struct.pack(
        "<8s9I32s32s",
        cplm_sidecar.RANS_V1_MAGIC,
        raw_flags,
        bi_rows,
        bi_nnz,
        skip_rows,
        skip_nnz,
        uni_rows,
        uni_nnz,
        stems,
        members,
        tokenizer_sha,
        payload_sha,
    ) + (b"\x00" * 16)
    return blob, raw_bytes


def _write_sidecar(path: Path, header: dict[str, object], body: bytes) -> Path:
    raw_hdr = json.dumps(header, separators=(",", ":")).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(raw_hdr)) + raw_hdr + body)
    return path


def test_cplm_sidecar_accepts_rank_zero_scalars(tmp_path: Path) -> None:
    gate_bytes = b"\x00" * (4 * 14)
    copy_bias = b"\x00" * 4
    sink_bias = b"\x00" * 4
    header: dict[str, object] = {
        "__metadata__": {
            "orrery_cplm_dim": "256",
            "orrery_cplm_use_induction": "1",
            "orrery_cplm_use_novel_lexical_mem": "1",
            "orrery_cplm_lex_format": "csr_v1",
        },
        "cplm_head.novel_lex_gate_proj.weight": {
            "dtype": "F32",
            "shape": [1, 14],
            "data_offsets": [0, 56],
        },
        "cplm_head.copy_sym_bias": {
            "dtype": "F32",
            "shape": [],
            "data_offsets": [56, 60],
        },
        "cplm_head.sink_sym_bias": {
            "dtype": "F32",
            "shape": [],
            "data_offsets": [60, 64],
        },
    }
    ok_path = _write_sidecar(tmp_path / "rank0.cplm.safetensors", header, gate_bytes + copy_bias + sink_bias)
    res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(ok_path)})
    assert res["status"] == STATUS_OK, res

    # Rank-0 scalar with wrong byte span must still fail closed.
    bad_header = json.loads(json.dumps(header))
    bad_header["cplm_head.copy_sym_bias"]["data_offsets"] = [56, 64]
    bad_header["cplm_head.sink_sym_bias"]["data_offsets"] = [64, 68]
    bad_path = _write_sidecar(tmp_path / "rank0_bad.cplm.safetensors", bad_header, b"\x00" * 68)
    bad_res = cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(bad_path)})
    assert bad_res["status"] == STATUS_FAIL


def test_cplm_sidecar_rejects_ocsr14_size_digest_mode_and_truncation(tmp_path: Path) -> None:
    tok_sha = b"\x11" * 32
    pay_sha = b"\x22" * 32
    blob, raw_bytes = _build_ocsr14_blob(tokenizer_sha=tok_sha, payload_sha=pay_sha)

    def write_case(
        name: str,
        *,
        blob_data: bytes = blob,
        meta_raw_bytes: int = raw_bytes,
        meta_pay_sha: str = pay_sha.hex(),
        meta_tok_sha: str = tok_sha.hex(),
    ) -> dict[str, str]:
        gate_bytes = b"\x00" * (4 * 14)
        header: dict[str, object] = {
            "__metadata__": {
                "orrery_cplm_dim": "256",
                "orrery_cplm_use_induction": "1",
                "orrery_cplm_use_novel_lexical_mem": "1",
                "orrery_cplm_lex_format": "rans_v1",
                "orrery_cplm_lex_rans_raw_bytes": str(meta_raw_bytes),
                "orrery_cplm_lex_rans_payload_sha256": meta_pay_sha,
                "orrery_cplm_lex_rans_tokenizer_sha256": meta_tok_sha,
            },
            "cplm_head.novel_lex_gate_proj.weight": {
                "dtype": "F32",
                "shape": [1, 14],
                "data_offsets": [0, len(gate_bytes)],
            },
            cplm_sidecar.RANS_V1_TENSOR_NAME: {
                "dtype": "U8",
                "shape": [len(blob_data)],
                "data_offsets": [len(gate_bytes), len(gate_bytes) + len(blob_data)],
            },
        }
        p = _write_sidecar(tmp_path / f"{name}.cplm.safetensors", header, gate_bytes + blob_data)
        return cplm_sidecar.check_cplm_sidecar(env={cplm_sidecar.ENV_CPLM_SIDECAR: str(p)})

    assert write_case("valid")["status"] == STATUS_OK
    r_size = write_case("raw_size_mismatch", meta_raw_bytes=raw_bytes + 4)
    assert r_size["status"] == STATUS_FAIL and "mismatches OCSR14 header raw size" in r_size["detail"]
    r_pay = write_case("payload_digest_mismatch", meta_pay_sha="3" * 64)
    assert r_pay["status"] == STATUS_FAIL and "payload_sha256 mismatches OCSR14 header digest" in r_pay["detail"]
    r_tok = write_case("tokenizer_digest_mismatch", meta_tok_sha="4" * 64)
    assert r_tok["status"] == STATUS_FAIL and "tokenizer_sha256 mismatches OCSR14 header digest" in r_tok["detail"]
    bad_mode_blob, _ = _build_ocsr14_blob(raw_flags=4)
    r_mode = write_case("bad_mode", blob_data=bad_mode_blob)
    assert r_mode["status"] == STATUS_FAIL and "unsupported OCSR14 mode/flags" in r_mode["detail"]
    r_trunc = write_case("truncated_hdr", blob_data=cplm_sidecar.RANS_V1_MAGIC + b"\x00" * 24)
    assert r_trunc["status"] == STATUS_FAIL and "truncated" in r_trunc["detail"]


# ---------------------------------------------------------------------------
# 3. P5.2 dynamic workspace ranker, P5S2 -> P5S3 migration, git adapter
# ---------------------------------------------------------------------------


def test_p52_workspace_ranking_migration_bounds_and_secret_rejection() -> None:
    assert TARGET_RANKER_BACKEND == "p5_2_workspace"
    assert SNAPSHOT_BOUND == 38_884 <= MAX_SNAPSHOT_BYTES

    # Legacy P5S2 -> P5S3 migration with newly disallowed labels filtered & sparse ID reuse.
    legacy = LegacyP5Predictor()
    ctx = (Signal("test", "green", 1),)
    for label in ("src/keep.py", "CON", "src/other.py", "src/schema.key"):
        legacy.observe(ctx, "test", label)
    migrated = P5TargetPredictor.loads(legacy.dumps())
    assert migrated.migration_dropped_slots == 2
    assert migrated.active == (0, 2)
    assert migrated.active_targets == ("src/keep.py", "src/other.py")
    s3 = migrated.dumps()
    assert s3[:4] == b"P5S3" and b"schema.key" not in s3 and b"CON" not in s3
    migrated.observe(ctx, "test", "src/new.py")
    assert migrated.active == (0, 2, 1)

    # Worst-case 64 x 128-char targets fit exactly in SNAPSHOT_BOUND.
    full_model = P5TargetPredictor()
    for i in range(CAPACITY):
        long_name = "src/" + f"{i:03d}" + ("y" * (P5_MAX_TARGET_CHARS - 10)) + ".py"
        full_model.observe((Signal("test", "green", i),), "test", long_name)
    full_blob = full_model.dumps()
    assert len(full_blob) == SNAPSHOT_BOUND
    assert P5TargetPredictor.loads(full_blob).dumps() == full_blob

    # WorkspaceSignal porcelain parsing, branch tie-break, cold failure, and secret/traversal denial.
    ws = WorkspaceSignal.from_git_porcelain_z(
        b"## work/beta...origin/work/beta [ahead 1]\0 M src/alpha.ts\0?? tests/beta.test.ts\0 D src/gone.py\0?? tmp/\0"
    )
    assert ws.dirty == ("src/alpha.ts", "tests/beta.test.ts")
    assert ws.branch == "beta"

    start = (Signal("implement", "green"),)
    idx = WorkspaceIndex(("src/alpha.ts", "tests/alpha.test.ts", "src/beta.ts", "tests/beta.test.ts"))
    ranker = P5TargetPredictor(index=idx)
    ranker.refresh(ws)
    assert ranker.predict(start).tab_fill() == ("implement", "src/beta.ts")

    for bad in (
        "../escape.py",
        "CON",
        "src/.env",
        "src/id_rsa",
        "src/cert.pem",
        "src/ghp_" + "0" * 36 + ".py",
        "api key = SYNTHETIC_12345",
        "x" * (P5_MAX_TARGET_CHARS + 1),
    ):
        assert is_safe_slot_target(bad) is False

    # P4 green prefetch hint stays strictly independent of P5.2 passive policy.
    frozen = Frozen(
        ((0, 128, 0, 0, 0, 0, 0, 0, 0, 0),) * 80,
        (1.0,) * 1280,
        cutoffs=(0.0,) * 4,
        supported=bytes([1]) * 1280,
    )
    svc = NextPromptService(
        factored_planner=P4ConformalCtwPlanner(frozen),
        p5_frozen=frozen,
        p5_cutoffs=(0.5, 0.5, 0.5, 0.5),
    )
    scope_id = derive_scope_id("D:/ws-p52-test")
    tctx = TurnContext(scope_id=scope_id)
    cold_ws = WorkspaceSignal.from_git_porcelain_z(b"## main\0 M src/net.ts\0")
    fc = svc.forecast_action(tctx, frontier_kind="implement", workspace=cold_ws)
    assert fc["target_ranker_backend"] == TARGET_RANKER_BACKEND
    assert fc["target_slot_candidates"][0]["target"] == "src/net.ts"
    assert fc["display_notice"] is None
    assert svc.p5_snapshot(scope_id) is None  # ephemeral missing scope not persisted

    # Default unfrozen service maps cold-start 'test' frontier to sibling test path.
    cold_svc = NextPromptService()
    cold_fc = cold_svc.forecast_action(tctx, frontier_kind="test", workspace=cold_ws)
    assert cold_fc["target_slot_candidates"][0]["target"] == "tests/net.test.ts"
    assert cold_fc["prefetch_hint"] is None
    assert cold_fc["display_notice"] is None


def test_collect_workspace_signal_real_git_and_confinement(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    repo = allowed / "repo"
    outside = tmp_path / "outside"
    repo.mkdir(parents=True)
    outside.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "src").mkdir()
    app_file = repo / "src" / "app.py"
    app_file.write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)

    sig = collect_workspace_signal(repo, allowed_root=allowed)
    assert sig.dirty == ("src/app.py",)
    assert sig.branch == "main"

    # Outside allowed_root fails closed to EMPTY.
    assert collect_workspace_signal(outside, allowed_root=allowed) is EMPTY

    # Non-finite timeout fails closed to EMPTY.
    assert collect_workspace_signal(repo, allowed_root=allowed, timeout_seconds=float("nan")) is EMPTY
    assert collect_workspace_signal(repo, allowed_root=allowed, timeout_seconds=float("inf")) is EMPTY

    # Redactor mismatch fails closed to EMPTY.
    assert collect_workspace_signal(repo, allowed_root=allowed, redactor=lambda s: "REDACTED") is EMPTY


# ---------------------------------------------------------------------------
# 4. Wave-3 Rank #9: per-scope p5_snapshot / restore_p5_snapshot persistence
# ---------------------------------------------------------------------------


def test_p5_snapshot_persistence_reopen_isolation_and_corruption_refusal(tmp_path: Path) -> None:
    store_path = tmp_path / DEFAULT_FILENAME
    scope_a = derive_scope_id("D:/project-alpha")
    scope_b = derive_scope_id("D:/project-beta")
    ctx_a = TurnContext(last_prompt="Edit cache module", last_tool="edit_file", outcome="ok", scope_id=scope_a)
    ctx_b = TurnContext(last_prompt="Edit cache module", last_tool="edit_file", outcome="ok", scope_id=scope_b)

    store1 = JsonNextPromptStore(path=store_path)
    svc1 = NextPromptService(store=store1)
    assert svc1.observe_target(ctx_a, "implement", "src/cache.py", frontier_kind="implement") is True
    assert svc1.observe_target(ctx_a, "test", "tests/test_cache.py", frontier_kind="test") is True
    explicit_hist = (Signal("implement", "green"), Signal("test", "green", 1))
    before_ranks = svc1.rank_target_slots(ctx_a, frontier_kind="test", history=explicit_hist)
    snap_a = svc1.p5_snapshot(scope_a)
    assert snap_a is not None and snap_a[:4] == b"P5S3"
    assert store1.load_p5_snapshot(scope_a) == snap_a
    assert store1.load_p5_snapshot(scope_b) is None
    assert store1.save_p5_snapshot("../escape", snap_a) is False
    assert store1.save_p5_snapshot(scope_a, b"x" * (MAX_P5_SNAPSHOT_BYTES + 1)) is False

    # Reopen across a brand-new store & service instance -> identical forecast for scope A, isolated for scope B.
    store2 = JsonNextPromptStore(path=store_path)
    svc2 = NextPromptService(store=store2)
    assert svc2.rank_target_slots(ctx_a, frontier_kind="test", history=explicit_hist) == before_ranks
    assert svc2.rank_target_slots(ctx_b, frontier_kind="test", history=explicit_hist) == ()

    # Corrupt a byte on disk -> restore refuses fail-closed and passive policy remains intact.
    snap_file = tmp_path / P5_SNAPSHOT_DIRNAME / f"{scope_a}.p5s"
    corrupted = bytearray(snap_file.read_bytes())
    corrupted[-1] ^= 0xFF
    snap_file.write_bytes(bytes(corrupted))
    assert hashlib.sha256(snap_file.read_bytes()).digest() != hashlib.sha256(snap_a).digest()

    store3 = JsonNextPromptStore(path=store_path)
    svc3 = NextPromptService(store=store3)
    assert svc3.rank_target_slots(ctx_a, frontier_kind="test") == ()
    assert svc3.p5_snapshot(scope_a) is None
    fc = svc3.forecast_action(ctx_a, frontier_kind="test")
    assert fc["prefetch_hint"] is None
    assert fc["display_notice"] is None


def test_p5_snapshot_lru_eviction_reloads_and_skips_stale_revision_saves(tmp_path: Path) -> None:
    import threading

    store_path = tmp_path / DEFAULT_FILENAME
    scope_a = derive_scope_id("D:/evict-alpha")
    scope_b = derive_scope_id("D:/evict-beta")
    ctx_a = TurnContext(last_prompt="Edit cache module", last_tool="edit_file", outcome="ok", scope_id=scope_a)
    ctx_b = TurnContext(last_prompt="Edit router module", last_tool="edit_file", outcome="ok", scope_id=scope_b)

    # (a) max_p5_scopes=1 eviction + re-entry reloads 2-turn snapshot from disk -> turns == 3.
    store = JsonNextPromptStore(path=store_path)
    svc = NextPromptService(store=store, max_p5_scopes=1)
    assert svc.observe_target(ctx_a, "implement", "src/cache.py", frontier_kind="implement") is True
    assert svc.observe_target(ctx_a, "test", "tests/test_cache.py", frontier_kind="test") is True
    assert svc._p5_by_scope[scope_a].turns == 2
    assert svc.observe_target(ctx_b, "implement", "src/router.py", frontier_kind="implement") is True
    assert scope_a not in svc._p5_by_scope
    assert svc.observe_target(ctx_a, "review", "src/cache.py", frontier_kind="review") is True
    assert svc._p5_by_scope[scope_a].turns == 3

    # (b) Out-of-order save skips stale rev=1 and keeps newer turn-2 snapshot on disk.
    class _RecordingStore:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}
            self.saved_order: list[bytes] = []

        def load(self) -> object:
            raise AssertionError("not used")

        def save(self, model: object) -> None:
            raise AssertionError("not used")

        def load_p5_snapshot(self, scope: str) -> bytes | None:
            return self.data.get(scope)

        def save_p5_snapshot(self, scope: str, raw: bytes) -> bool:
            self.data[scope] = raw
            self.saved_order.append(raw)
            return True

    rec = _RecordingStore()
    svc_race = NextPromptService(store=rec)  # type: ignore[arg-type]
    assert svc_race.observe_target(ctx_a, "implement", "src/a.py", frontier_kind="implement") is True
    snap_turn1 = rec.data[scope_a]
    assert svc_race.observe_target(ctx_a, "test", "tests/test_a.py", frontier_kind="test") is True
    snap_turn2 = rec.data[scope_a]
    assert snap_turn1 != snap_turn2

    # Simulate a preempted rev=1 thread finally calling _save_p5_snapshot_bytes after rev=2 committed.
    stale_thread = threading.Thread(
        target=svc_race._save_p5_snapshot_bytes,
        args=(scope_a, 1, snap_turn1),
    )
    stale_thread.start()
    stale_thread.join(timeout=5.0)
    assert not stale_thread.is_alive()
    assert rec.data[scope_a] == snap_turn2
    assert len(rec.saved_order) == 2


def test_resolve_gateway_coalescing_snapshot_handles_deep_json_recursion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client

    from sonder_runtime import __main__ as main_mod
    from sonder_runtime.adapters.inference import sonder_inference_gateway as sig

    monkeypatch.setattr(sig, "get_process_gateway_coalescing", lambda: (False, None))
    monkeypatch.setattr(main_mod, "_resolve_loopback_target", lambda _cfg: ("http", "127.0.0.1", 8080))
    closed = [False]
    deep_payload = b"[" * 20_000 + b"0" + b"]" * 20_000

    class _FakeResp:
        status = 200

        def read(self, limit: int) -> bytes:
            return deep_payload[:limit]

    class _FakeConn:
        def __init__(self, _host: str, _port: int, timeout: float = 0.35) -> None:
            self.timeout = timeout

        def request(self, _method: str, _path: str, headers: dict[str, str] | None = None) -> None:
            assert headers is not None

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            closed[0] = True

    monkeypatch.setattr(http.client, "HTTPConnection", _FakeConn)
    state, snap = main_mod._resolve_gateway_coalescing_snapshot(object())
    assert state == "unavailable"
    assert snap is None
    assert closed[0] is True
