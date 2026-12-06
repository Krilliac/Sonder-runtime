from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from sonder_runtime.application.compute_fabric.jobs import (
    DigestBoundInput,
    RemoteJobEnvelope,
    RemoteJobReceipt,
)
from sonder_runtime.application.compute_fabric.registry import ComputeNodeRegistry
from sonder_runtime.application.compute_fabric.service import ComputeFabricService
from sonder_runtime.application.jobs.durable_registry import DurableJobRegistry
from sonder_runtime.application.ports.jobs import JobIdentity, JobStatus
from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.compute_fabric import (
    ComputeCapability,
    ComputeNode,
    ComputePlacementScheduler,
    NodeHealth,
    NodeResources,
    NodeSnapshot,
    PlacementPolicy,
    WorkloadKind,
    WorkloadRequest,
)


NOW = datetime(2026, 8, 31, 20, tzinfo=timezone.utc)


def _node(
    node_id: str,
    *,
    local: bool,
    capabilities: frozenset[ComputeCapability] | None = None,
) -> ComputeNode:
    return ComputeNode(
        node_id=node_id,
        origin=None if local else f"https://{node_id}.example:8443",
        local=local,
        allowed_workloads=frozenset({WorkloadKind.BUILD}),
        configured_capabilities=(
            capabilities
            if capabilities is not None
            else frozenset({ComputeCapability.CPU, ComputeCapability.CMAKE})
        ),
        workspace_mappings=frozenset({"sonder"}),
    )


def _snapshot(node: ComputeNode, *, age_seconds: int = 0) -> NodeSnapshot:
    return NodeSnapshot(
        node=node,
        observed_at=NOW - timedelta(seconds=age_seconds),
        health=NodeHealth.HEALTHY,
        live_capabilities=node.configured_capabilities,
        advertised_workloads=node.allowed_workloads,
        resources=NodeResources(cpu_count=16, free_ram_bytes=16 << 30),
    )


def _request(
    *, allow_remote: bool = True, allow_local_fallback: bool = False
) -> WorkloadRequest:
    return WorkloadRequest(
        request_id="controller-job",
        kind=WorkloadKind.BUILD,
        workspace_mapping="sonder",
        allow_remote=allow_remote,
        allow_local_fallback=allow_local_fallback,
        idempotent=True,
    )


def _envelope() -> RemoteJobEnvelope:
    return RemoteJobEnvelope.create(
        controller_job_id="controller-job",
        idempotency_key="idem-1",
        workload=WorkloadKind.BUILD,
        catalog_entry_id="cmake-build",
        workspace_mapping="sonder",
        deadline_seconds=300,
        idempotent=True,
    )


def _receipt(worker_id: str, remote_job_id: str = "remote-1") -> RemoteJobReceipt:
    envelope = _envelope()
    return RemoteJobReceipt(
        worker_id=worker_id,
        remote_job_id=remote_job_id,
        controller_job_id=envelope.controller_job_id,
        idempotency_key=envelope.idempotency_key,
        request_sha256=envelope.request_sha256,
        state="running",
    )


class _LocalWorker:
    def __init__(self) -> None:
        self.calls = 0

    def submit(self, _envelope):
        self.calls += 1
        return _receipt("local", "local-1")


class _Transport:
    def __init__(self, *, ambiguous: bool = False) -> None:
        self.ambiguous = ambiguous
        self.submit_calls = 0
        self.lookup_calls = 0

    def submit(self, node, _envelope):
        self.submit_calls += 1
        if self.ambiguous:
            raise DependencyUnavailable("timeout after request body was sent")
        return _receipt(node.node_id)

    def by_idempotency(self, node, _key):
        self.lookup_calls += 1
        return _receipt(node.node_id, "already-running")

    def status(self, node, remote_job_id):
        return _receipt(node.node_id, remote_job_id)

    def cancel(self, node, remote_job_id, *, reason):
        return _receipt(node.node_id, remote_job_id)


class _Metrics:
    def __init__(self) -> None:
        self.inventories = []
        self.placements = []
        self.rejections = []

    def set_compute_inventory(self, **values) -> None:
        self.inventories.append(values)

    def observe_compute_placement(self, *, route: str) -> None:
        self.placements.append(route)

    def observe_compute_placement_rejection(self, *, reason: str) -> None:
        self.rejections.append(reason)


def _service(
    *,
    remote_age: int = 0,
    ambiguous: bool = False,
    remote_capabilities: frozenset[ComputeCapability] | None = None,
    placement_registry=None,
    metrics=None,
):
    local = _node("local", local=True)
    remote = _node(
        "linux-node", local=False, capabilities=remote_capabilities
    )
    registry = ComputeNodeRegistry((local, remote), snapshot_ttl=timedelta(seconds=30))
    registry.observe(_snapshot(local))
    registry.observe(_snapshot(remote, age_seconds=remote_age))
    transport = _Transport(ambiguous=ambiguous)
    local_worker = _LocalWorker()
    service = ComputeFabricService(
        registry=registry,
        scheduler=ComputePlacementScheduler(snapshot_ttl=timedelta(seconds=30)),
        transport=transport,
        local_worker=local_worker,
        now=lambda: NOW,
        placement_registry=placement_registry,
        metrics=metrics,
    )
    return service, transport, local_worker


def test_compute_metrics_report_bounded_inventory_routes_and_rejections() -> None:
    metrics = _Metrics()
    service, _transport, _local = _service(metrics=metrics)
    service.submit(_request(), _envelope())
    assert metrics.inventories[-1] == {
        "configured": 2,
        "live": 2,
        "healthy": 2,
        "unhealthy": 0,
        "stale": 0,
        "active_jobs": 0,
    }
    assert metrics.placements == ["remote"]

    rejected = _Metrics()
    service, _transport, _local = _service(remote_age=60, metrics=rejected)
    with pytest.raises(DependencyUnavailable, match="eligible remote"):
        service.submit(_request(), _envelope())
    assert rejected.rejections == ["stale"]


def test_submit_timeout_reconciles_idempotent_request_before_retry() -> None:
    service, transport, _local = _service(ambiguous=True)
    result = service.submit(_request(), _envelope())
    assert result.receipt.remote_job_id == "already-running"
    assert transport.submit_calls == 1
    assert transport.lookup_calls == 1


def test_no_eligible_remote_node_uses_local_only_when_explicitly_allowed() -> None:
    service, _transport, local = _service(remote_age=60)
    result = service.submit(_request(allow_local_fallback=True), _envelope())
    assert result.node_id == "local"
    assert local.calls == 1

    service, _transport, local = _service(remote_age=60)
    with pytest.raises(DependencyUnavailable, match="eligible remote"):
        service.submit(_request(allow_local_fallback=False), _envelope())
    assert local.calls == 0


def test_request_and_envelope_identity_must_match() -> None:
    service, _transport, _local = _service()
    mismatched = WorkloadRequest(request_id="different", kind=WorkloadKind.BUILD)
    with pytest.raises(ValueError, match="controller identity"):
        service.submit(mismatched, _envelope())


def test_per_workload_remote_consent_keeps_job_local() -> None:
    service, transport, local = _service()
    result = service.submit(_request(allow_remote=False), _envelope())
    assert result.node_id == "local"
    assert transport.submit_calls == 0
    assert local.calls == 1


def test_local_only_rejection_reports_local_inventory_scope() -> None:
    service, _transport, local = _service(remote_age=60)
    request = replace(
        _request(allow_remote=False),
        required_capabilities=frozenset({ComputeCapability.CUDA}),
    )
    with pytest.raises(DependencyUnavailable, match="no eligible node is available"):
        service.submit(request, _envelope())
    assert local.calls == 0


@pytest.mark.parametrize(
    "workload_request",
    (
        replace(_request(allow_local_fallback=True),
                required_capabilities=frozenset({ComputeCapability.CUDA})),
        replace(_request(), placement_policy=PlacementPolicy.RANK_ALL,
                required_capabilities=frozenset({ComputeCapability.CUDA})),
    ),
)
def test_local_and_remote_rejection_reports_combined_inventory_scope(workload_request) -> None:
    service, _transport, _local = _service(remote_age=60)
    with pytest.raises(DependencyUnavailable, match="no eligible node is available"):
        service.submit(workload_request, _envelope())


def test_workload_profile_capabilities_are_merged_before_placement() -> None:
    service, transport, _local = _service(
        remote_capabilities=frozenset({ComputeCapability.CPU})
    )
    with pytest.raises(DependencyUnavailable, match="eligible remote"):
        service.submit(_request(), _envelope())
    assert transport.submit_calls == 0


def test_caller_and_profile_alternative_capabilities_are_both_required() -> None:
    service, transport, _local = _service(
        remote_capabilities=frozenset(
            {ComputeCapability.CPU, ComputeCapability.CUDA}
        )
    )
    request = replace(
        _request(), any_capabilities=frozenset({ComputeCapability.CUDA}),
    )

    with pytest.raises(DependencyUnavailable, match="eligible remote"):
        service.submit(request, _envelope())

    assert transport.submit_calls == 0


def test_container_profile_requires_digest_bound_input() -> None:
    service, _transport, _local = _service()
    request = replace(
        _request(), kind=WorkloadKind.CONTAINER,
    )
    envelope = RemoteJobEnvelope.create(
        controller_job_id="controller-job",
        idempotency_key="idem-container",
        workload=WorkloadKind.CONTAINER,
        catalog_entry_id="container",
        workspace_mapping="sonder",
        deadline_seconds=300,
        idempotent=True,
    )
    with pytest.raises(ValueError, match="digest-bound"):
        service.submit(request, envelope)


def test_status_and_cancel_revalidate_complete_placement_ownership() -> None:
    service, transport, _local = _service()
    service.submit(_request(), _envelope())
    valid_status = transport.status

    def wrong_controller(node, remote_job_id):
        return replace(valid_status(node, remote_job_id), controller_job_id="other")

    transport.status = wrong_controller
    with pytest.raises(DependencyUnavailable, match="controller"):
        service.status("controller-job")

    def wrong_digest(node, remote_job_id, *, reason):
        return replace(_receipt(node.node_id, remote_job_id), request_sha256="0" * 64)

    transport.cancel = wrong_digest
    with pytest.raises(DependencyUnavailable, match="digest"):
        service.cancel("controller-job", reason="operator stop")


@pytest.mark.parametrize(
    ("remote_state", "durable_status"),
    (
        ("succeeded", JobStatus.SUCCEEDED),
        ("failed", JobStatus.FAILED),
        ("cancelled", JobStatus.CANCELLED),
        ("interrupted", JobStatus.FAILED),
    ),
)
def test_terminal_status_receipt_closes_durable_placement(
    remote_state: str, durable_status: JobStatus,
) -> None:
    placements = DurableJobRegistry()
    service, transport, _local = _service(placement_registry=placements)
    service.submit(_request(), _envelope())
    running_status = transport.status
    transport.status = lambda node, remote_job_id: replace(
        running_status(node, remote_job_id), state=remote_state,
    )

    service.status("controller-job")

    record = next(placements.iter_kind("compute-placement", include_terminal=True))
    assert record.status is durable_status


def test_terminal_cancel_receipt_closes_durable_placement() -> None:
    placements = DurableJobRegistry()
    service, transport, _local = _service(placement_registry=placements)
    service.submit(_request(), _envelope())
    running_cancel = transport.cancel
    transport.cancel = lambda node, remote_job_id, *, reason: replace(
        running_cancel(node, remote_job_id, reason=reason), state="cancelled",
    )

    service.cancel("controller-job", reason="operator stop")

    record = next(placements.iter_kind("compute-placement", include_terminal=True))
    assert record.status is JobStatus.CANCELLED


def test_controller_rehydrates_durable_placement_after_restart() -> None:
    placements = DurableJobRegistry()
    first, transport, local = _service(placement_registry=placements)
    submitted = first.submit(_request(), _envelope())
    assert submitted.receipt.remote_job_id == "remote-1"

    second, second_transport, second_local = _service(
        placement_registry=placements,
    )
    recovered = second.status("controller-job")
    assert recovered.node_id == "linux-node"
    assert recovered.receipt.remote_job_id == "remote-1"
    assert second_transport.submit_calls == 0
    assert second_local.calls == 0


def test_controller_recovers_crash_between_placement_create_and_transition() -> None:
    class CrashAfterCreate:
        def __init__(self) -> None:
            self.store = DurableJobRegistry()
            self.crash = True

        def __getattr__(self, name):
            return getattr(self.store, name)

        def transition(self, *args, **kwargs):
            if self.crash:
                self.crash = False
                raise RuntimeError("simulated controller crash")
            return self.store.transition(*args, **kwargs)

    placements = CrashAfterCreate()
    first, _transport, _local = _service(placement_registry=placements)
    with pytest.raises(RuntimeError, match="simulated controller crash"):
        first.submit(_request(), _envelope())

    second, second_transport, _second_local = _service(
        placement_registry=placements,
    )
    recovered = second.submit(_request(), _envelope())
    assert recovered.receipt.remote_job_id == "already-running"
    assert second_transport.submit_calls == 0
    assert second_transport.lookup_calls == 1


def test_failed_durable_placement_create_does_not_leave_a_resumable_record() -> None:
    class FailFirstStart:
        def __init__(self) -> None:
            self.store = DurableJobRegistry()
            self.fail = True

        def __getattr__(self, name):
            return getattr(self.store, name)

        def start(self, *args, **kwargs):
            if self.fail:
                self.fail = False
                raise DependencyUnavailable("durable job storage is busy; retry the operation")
            return self.store.start(*args, **kwargs)

    placements = FailFirstStart()
    service, transport, _local = _service(placement_registry=placements)
    with pytest.raises(DependencyUnavailable, match="busy"):
        service.submit(_request(), _envelope())
    assert transport.submit_calls == 0

    submitted = service.submit(_request(), _envelope())

    assert submitted.receipt.remote_job_id == "remote-1"
    assert transport.lookup_calls == 0
    records = list(placements.iter_kind("compute-placement", include_terminal=True))
    assert len(records) == 1


def test_failed_running_transition_after_create_is_resumed_by_retry() -> None:
    class FailFirstTransition:
        def __init__(self) -> None:
            self.store = DurableJobRegistry()
            self.fail = True

        def __getattr__(self, name):
            return getattr(self.store, name)

        def transition(self, *args, **kwargs):
            if self.fail:
                self.fail = False
                raise DependencyUnavailable("durable job storage is busy; retry the operation")
            return self.store.transition(*args, **kwargs)

    placements = FailFirstTransition()
    service, transport, _local = _service(placement_registry=placements)
    with pytest.raises(DependencyUnavailable, match="busy"):
        service.submit(_request(), _envelope())
    assert transport.submit_calls == 0

    submitted = service.submit(_request(), _envelope())

    assert submitted.receipt.remote_job_id is not None
    records = list(placements.iter_kind("compute-placement", include_terminal=True))
    assert len(records) == 1


def test_controller_recovery_is_not_hidden_by_older_global_jobs() -> None:
    placements = DurableJobRegistry()
    for index in range(1_100):
        placements.start(
            JobIdentity(
                f"filler-{index}",
                "unrelated",
                f"op-{index}",
                f"idem-filler-{index}",
            )
        )
    first, _transport, _local = _service(placement_registry=placements)
    first.submit(_request(), _envelope())

    second, second_transport, _second_local = _service(
        placement_registry=placements,
    )
    recovered = second.status("controller-job")
    assert recovered.receipt.remote_job_id == "remote-1"
    assert second_transport.submit_calls == 0
