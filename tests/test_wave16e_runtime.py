"""Offline regressions for generated assets, failed steps, smoke approvals and placement."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

import game_forge
from sonder_runtime.adapters import fanout_execution
from sonder_runtime.adapters.persistence import batch_store, fanout_store
from sonder_runtime.application.compute_fabric.registry import ComputeNodeRegistry
from sonder_runtime.application.compute_fabric.service import ComputeFabricService
from sonder_runtime.application.ports.batch_jobs import RunSettings, StepRequest
from sonder_runtime.application.projects.play_service import ProjectPlayService
from sonder_runtime.bootstrap.batch_job_executor import FanoutStepExecutor
from sonder_runtime.domain.batch_jobs import JobSpec, StageSpec, StepReason, StepStatus
from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.compute_fabric import (
    ComputeCapability, ComputePlacementScheduler, NodeHealth, PlacementPolicy,
)
from sonder_runtime.domain.projects.manifest import parse_manifest
from tests.test_compute_placement_service import NOW, _envelope, _node, _request, _service, _snapshot


def _pack(root, names):
    return {"root": str(root), "manifest": str(root / "manifest.json"),
            "files": ({"path": name} for name in names)}


@pytest.mark.parametrize("pair", [
    ("Tile.png", "tile.PNG"), ("a", "A/b"), ("A/b", "a"), ("a", "A\\b"),
    ("café", "cafe\u0301"), ("same", "same"),
])
def test_asset_collision_before_mkdir(tmp_path, pair):
    destination = tmp_path / "assets"
    with patch.object(game_forge, "_copy_one") as copy:
        with pytest.raises(ValueError) as error:
            game_forge._copy_assets(_pack(tmp_path, ["first", *pair]), str(destination))
    message = str(error.value)
    assert "collision" in message and "row 2" in message and "row 3" in message
    assert str(tmp_path) not in message
    copy.assert_not_called()
    assert not destination.exists()


def test_asset_reserved_manifest_and_private_paths(tmp_path):
    destination = tmp_path / "assets"
    private = str(tmp_path / "private")
    with patch.object(game_forge, "_copy_one") as copy:
        for names in (["MANIFEST.JSON"], ["safe", private], [private, private], ["safe", None]):
            with pytest.raises(ValueError) as error:
                game_forge._copy_assets(_pack(tmp_path, names), str(destination))
            assert str(tmp_path) not in str(error.value)
            assert not destination.exists()
        copy.assert_not_called()


def test_asset_copy_preserves_order_and_bytes(tmp_path):
    destination = tmp_path / "assets"
    members = ["z.png", "A.png", "manifest.json"]
    for name in members:
        (tmp_path / name).write_bytes(name.encode())
    with patch.object(game_forge, "_copy_one", wraps=game_forge._copy_one) as copy:
        game_forge._copy_assets(_pack(tmp_path, members[:-1]), str(destination))
    assert [Path(item.args[1]).name for item in copy.call_args_list] == members
    assert [(destination / name).read_bytes() for name in members] == [name.encode() for name in members]


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(fanout_store, "database_path", lambda: str(tmp_path / "fanout.db"))
    stage = StageSpec("draft", "small", "prompt")
    job = batch_store.create_job(
        name="batch", request_owner="", request_role="", spec=JobSpec("batch", (), (stage,)),
        settings=RunSettings(), ttl_seconds=3600,
    )
    runtime = Mock()
    runtime._fanout_worker_id.return_value = "worker"
    runtime.fanout_prompt_vault.encrypt_prompt.return_value = "sealed-input"
    return runtime, StepRequest(job, stage, "item", "private-system", "private-prompt")


def test_failed_step_emits_once_after_commit_across_restart(batch, monkeypatch):
    runtime, request = batch
    reason = StepReason.UPSTREAM_TRUNCATED
    events = []

    def capture(phase, fields, *, run_id):
        state = batch_store.step_state_for_run(run_id)
        assert state.status is StepStatus.FAILED and state.reason == reason.value
        events.append((phase, fields, run_id))

    monkeypatch.setattr(fanout_execution, "report_fanout_event", capture)
    record = fanout_store.record_result

    def record_with_private_fields(*args, **kwargs):
        row = record(*args, **kwargs)
        return dict(row, served_model="private-model", answer_ciphertext="sealed-answer",
                    done_reason="private-reply", tokens_out=123)

    monkeypatch.setattr(fanout_store, "record_result", record_with_private_fields)
    with patch.object(fanout_execution, "emit_fanout_result", wraps=fanout_execution.emit_fanout_result) as emit:
        first = FanoutStepExecutor(runtime).fail(request, reason)
        assert events == [("result", {"status": "failed", "error_code": reason.value}, first.run_id)]
        for prior in (first, replace(first, status=StepStatus.PENDING, reason="")):
            assert FanoutStepExecutor(runtime).fail(replace(request, state=prior), reason) == first
        other = FanoutStepExecutor(runtime).fail(replace(request, item_key="other"), reason)
        assert other.run_id != first.run_id
        assert emit.call_args_list == [
            call(run_id, {}, status="failed", error_code=reason.value)
            for run_id in (first.run_id, other.run_id)
        ]
    assert len(events) == 2 and first.attempts == 1
    runtime._execute_fanout_run.assert_not_called()


def test_explicit_retry_records_a_new_failure_but_replay_does_not(batch):
    runtime, request = batch
    with patch.object(fanout_store.time, "time", return_value=1000.0):
        first = FanoutStepExecutor(runtime).fail(request, StepReason.PROMPT_TOO_LARGE)
    job = replace(request.job, settings=RunSettings(retry_failed=True), segment_start_ts=1001.0)
    retry = replace(request, state=first, job=job)
    reason = StepReason.UPSTREAM_NOT_ANSWERED
    with patch.object(fanout_execution, "emit_fanout_result") as emit:
        second = FanoutStepExecutor(runtime).fail(retry, reason)
        assert second.reason == reason.value and second.attempts == first.attempts + 1
        for prior in (first, second):
            assert FanoutStepExecutor(runtime).fail(replace(retry, state=prior), reason) == second
        emit.assert_called_once_with(first.run_id, {}, status="failed", error_code=reason.value)


@pytest.mark.parametrize("lost", ["claim_run", "claim_next_result", "record_result"])
def test_uncommitted_failure_has_no_event(batch, monkeypatch, lost):
    runtime, request = batch
    monkeypatch.setattr(fanout_store, lost, lambda *args, **kwargs: None)
    with patch.object(fanout_execution, "emit_fanout_result") as emit:
        state = FanoutStepExecutor(runtime).fail(request, StepReason.PROMPT_TOO_LARGE)
    assert state.status in (StepStatus.PENDING, StepStatus.RUNNING)
    emit.assert_not_called()


def _smoke_project(root, kind):
    project = root / "demo"
    (project / "data").mkdir(parents=True)
    (project / "app.exe").write_bytes(b"inert")
    data = {
        "schema": "sonder-project/1", "name": "demo", "kind": kind, "entry": "app.exe",
        "run": {"cmd": ["app.exe", "base"], "cwd": "data"},
        "smoke": {"args": ["check"], "env": {"SONDER_SMOKE": "1", "SDL_VIDEODRIVER": "dummy"},
                  "timeout_s": 12},
    }
    (project / "sonder-project.json").write_text(json.dumps(data), encoding="utf-8")
    parsed = parse_manifest(data)
    assert parsed.ok, parsed.errors
    return parsed.manifest


@pytest.mark.parametrize("kind", ["console", "desktop"])
def test_smoke_approval_is_offline_and_binds_all_inputs(tmp_path, kind):
    manifest = _smoke_project(tmp_path, kind)
    host = Mock()
    service = ProjectPlayService(tmp_path, host)
    args = dict(project_id="demo", project_rel="demo")
    prepare = service.prepare_smoke_approval_digest
    plan, content, digest = prepare(**args)
    assert plan.purpose == "smoke" and not plan.new_console
    assert plan.argv == ("app.exe", "base", "check") and plan.cwd == "data"
    assert plan.env == tuple(sorted(manifest.smoke.env)) and plan.timeout_s == 12
    assert prepare(**args, manifest=manifest) == (plan, content, digest)
    smoke = manifest.smoke
    reordered = replace(smoke, env=tuple(reversed(smoke.env)))
    assert prepare(**args, manifest=replace(manifest, smoke=reordered))[2] == digest
    for change in (
        replace(manifest, smoke=replace(smoke, args=("other",))),
        replace(manifest, smoke=replace(smoke, env=(("SONDER_SMOKE", "0"),))),
        replace(manifest, smoke=replace(smoke, timeout_s=13)),
        replace(manifest, run=replace(manifest.run, cwd="")),
    ):
        _, same_content, changed = prepare(**args, manifest=change)
        assert same_content == content and changed != digest
        result = service.launch_approved(**args, manifest=change, expected_approval_digest=digest,
                                         expected_content_sha256=content)
        assert result.status == "approval_mismatch"
    same_argv = replace(manifest, smoke=replace(smoke, args=(), env=()))
    assert prepare(**args, manifest=same_argv)[2] != service.prepare_approval_digest(**args, manifest=same_argv)[2]
    host.launch.assert_not_called()


def test_smoke_refuses_browser_missing_configuration_and_bad_cwd(tmp_path):
    manifest = _smoke_project(tmp_path, "console")
    host = Mock()
    service = ProjectPlayService(tmp_path, host)
    for invalid, error in (
        (replace(manifest, kind="browser"), ValueError),
        (replace(manifest, smoke=None), ValueError),
        (replace(manifest, run=replace(manifest.run, cwd="../escape")), PermissionError),
    ):
        with pytest.raises(error):
            service.prepare_smoke_approval_digest(project_id="demo", project_rel="demo", manifest=invalid)
    host.launch.assert_not_called()


def test_rejected_placement_reports_sampled_counts_only():
    nodes = tuple(_node(f"candidate-{i:02}", local=False) for i in range(33))
    # An unconfigured capability cannot be introduced by a live advertisement.
    extra = _node("untrusted", local=False, capabilities=frozenset({ComputeCapability.CPU}))
    registry = ComputeNodeRegistry((*nodes, extra, _node("unseen", local=False)))
    for i, node in enumerate(nodes):
        registry.observe(replace(_snapshot(node, age_seconds=60 if i == 0 else 0),
                                 health=NodeHealth.UNHEALTHY))
    registry.observe(_snapshot(_node(extra.node_id, local=False)))
    transport, worker = Mock(), Mock()
    service = ComputeFabricService(registry=registry, scheduler=ComputePlacementScheduler(),
                                   transport=transport, local_worker=worker, now=lambda: NOW)
    for invalid in (0, 257, True):
        with pytest.raises(ValueError):
            registry.explain_capability_placement(now=NOW, max_ids=invalid)
    cpu = frozenset({ComputeCapability.CPU})
    request = replace(_request(), required_capabilities=frozenset({ComputeCapability.CMAKE}),
                      any_capabilities=cpu, any_capability_groups=(cpu,))
    profiled = service._profiled(request)
    with (
        patch.object(registry, "explain_capability_placement", wraps=registry.explain_capability_placement) as explain,
        patch.object(logging.getLogger(ComputeFabricService.__module__), "info") as log,
    ):
        with pytest.raises(DependencyUnavailable):
            service.submit(request, _envelope())
    explain.assert_called_once_with(required_capabilities=profiled.required_capabilities,
                                    any_capabilities=cpu, any_capability_groups=profiled.any_capability_groups,
                                    now=NOW, local=False, max_ids=32)
    log.assert_called_once_with("Compute placement rejected", extra={
        "placement_scope": "remote",
        "configured_count": 35, "observed_count": 34, "candidate_count": 33,
        "sampled_fresh_count": 31, "truncated": True,
    })
    assert not transport.mock_calls and not worker.mock_calls


@pytest.mark.parametrize(("policy", "scope", "count"), [
    (PlacementPolicy.LOCAL_ONLY, "local", 1),
    (PlacementPolicy.PREFER_REMOTE, "local", 1),
    (PlacementPolicy.RANK_ALL, "all", 2),
])
def test_empty_placement_reports_only_the_final_scope(caplog, policy, scope, count):
    service, transport, worker = _service()
    request = replace(_request(allow_local_fallback=True), placement_policy=policy,
                      required_capabilities=frozenset({ComputeCapability.CLANGD}))
    logger = ComputeFabricService.__module__
    with caplog.at_level(logging.INFO, logger=logger), pytest.raises(DependencyUnavailable):
        service.submit(request, _envelope())
    records = [record for record in caplog.records if record.name == logger]
    assert len(records) == 1
    record = records[0]
    assert record.placement_scope == scope
    assert record.configured_count == record.observed_count == count
    assert record.candidate_count == record.sampled_fresh_count == 0
    assert record.truncated is False
    assert transport.submit_calls == transport.lookup_calls == worker.calls == 0


def test_rejection_diagnostics_cannot_change_fallback_or_retries():
    service, transport, worker = _service(remote_age=60)
    registry = service._registry
    with patch.object(registry, "explain_capability_placement", side_effect=ValueError) as explain:
        with pytest.raises(DependencyUnavailable):
            service.submit(_request(), _envelope())
        explain.assert_called_once()
        assert transport.submit_calls == transport.lookup_calls == worker.calls == 0
        explain.reset_mock()
        request = _request(allow_local_fallback=True)
        profiled = service._profiled(request)
        window = registry.candidates(profiled, now=NOW, local=True)
        expected = service._scheduler.place(profiled, window.snapshots, now=NOW)
        result = service.submit(request, _envelope())
        assert asdict(result.placement) == asdict(replace(expected, inventory_scope=window.scope))
        assert transport.submit_calls == transport.lookup_calls == 0 and worker.calls == 1
        explain.assert_not_called()
