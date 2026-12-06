"""End-to-end tests for remote compute artifact retrieval via ArtifactTransferClient."""
from __future__ import annotations

import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sonder_runtime.adapters.compute_fabric import artifact_transfer as transfer_module
from sonder_runtime.adapters.compute_fabric.http_client import HttpsComputeJobTransport
from sonder_runtime.adapters.persistence.artifact_transfer import (
    SQLiteArtifactTransferStore,
)
from sonder_runtime.application.artifacts.transfer import (
    ArtifactRange,
    ArtifactTransferService,
    TransferError,
    TransferGrant,
    TransferLimits,
)
from sonder_runtime.application.compute_fabric.jobs import (
    ArgumentPolicy,
    ComputeJobWorker,
    JobCatalogEntry,
    RemoteArtifactReceipt,
    RemoteJobEnvelope,
)
from sonder_runtime.application.compute_fabric.registry import ComputeNodeRegistry
from sonder_runtime.application.compute_fabric.service import ComputeFabricService
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.bootstrap.app import build_application
from sonder_runtime.domain.common.errors import DependencyUnavailable
from sonder_runtime.domain.compute_fabric import (
    ComputeCapability,
    ComputeNode,
    ComputePlacementScheduler,
    NodeHealth,
    NodeResources,
    NodeSnapshot,
    WorkloadKind,
    WorkloadRequest,
)
from sonder_runtime.platform.config import (
    ComputeConfig,
    ComputeNodeConfig,
    Secrets,
    SonderConfig,
    StateConfig,
)

NOW = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)
ARTIFACT_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


class _Response:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self, limit: int) -> bytes:
        return self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeProvider:
    def start(self, _request):
        raise AssertionError("local worker must not be invoked for remote placement")


class FakeRemoteArtifactTransferPeer:
    """In-memory fake remote ArtifactTransferPeer serving verified ranges."""

    def __init__(self, artifact_id: str, content: bytes, media_type: str) -> None:
        self.artifact_id = artifact_id
        self.content = content
        self.media_type = media_type
        self.sha256 = hashlib.sha256(content).hexdigest()
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.corrupt_offset: int | None = None
        self.tamper_metadata: bool = False

    def artifact(self, artifact_id: str) -> dict[str, object]:
        self.calls.append(("artifact", (artifact_id,)))
        if artifact_id != self.artifact_id:
            raise TransferError("NOT_FOUND")
        sha = ("0" * 64) if self.tamper_metadata else self.sha256
        return {
            "artifact_id": self.artifact_id,
            "sha256": sha,
            "size_bytes": len(self.content),
            "media_type": self.media_type,
        }

    def read_range(self, artifact_id: str, offset: int, length: int) -> ArtifactRange:
        self.calls.append(("read_range", (artifact_id, offset, length)))
        if artifact_id != self.artifact_id:
            raise TransferError("NOT_FOUND")
        body = self.content[offset : offset + length]
        chunk_sha = hashlib.sha256(body).hexdigest()
        if self.corrupt_offset == offset and body:
            body = bytes([body[0] ^ 0xFF]) + body[1:]
        return ArtifactRange(
            artifact_id=self.artifact_id,
            sha256=self.sha256,
            size_bytes=len(self.content),
            offset=offset,
            body=body,
            chunk_sha256=chunk_sha,
        )


def _build_remote_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: bytes,
    media_type: str = "application/octet-stream",
    peer: FakeRemoteArtifactTransferPeer | None = None,
    chunk_bytes: int = 65536,
):
    snapshot_root = tmp_path / "local-artifact-spool"
    monkeypatch.setattr(
        ComputeJobWorker,
        "_artifact_stage_base",
        staticmethod(lambda: snapshot_root),
    )

    local_node = ComputeNode(
        node_id="local-node",
        origin=None,
        local=True,
        allowed_workloads=frozenset({WorkloadKind.BUILD}),
        configured_capabilities=frozenset({ComputeCapability.CPU, ComputeCapability.CMAKE}),
        workspace_mappings=frozenset({"sonder"}),
    )
    remote_node = ComputeNode(
        node_id="remote-node",
        origin="https://remote-node.example:8443",
        local=False,
        allowed_workloads=frozenset({WorkloadKind.BUILD}),
        configured_capabilities=frozenset({ComputeCapability.CPU, ComputeCapability.CMAKE}),
        workspace_mappings=frozenset({"sonder"}),
    )
    registry = ComputeNodeRegistry((local_node, remote_node))
    for node in (local_node, remote_node):
        registry.observe(
            NodeSnapshot(
                node=node,
                observed_at=NOW,
                health=NodeHealth.HEALTHY,
                live_capabilities=node.configured_capabilities,
                advertised_workloads=node.allowed_workloads,
                resources=NodeResources(cpu_count=16, free_ram_bytes=16 << 30),
            )
        )

    envelope = RemoteJobEnvelope.create(
        controller_job_id="ctrl-remote-1",
        idempotency_key="idem-remote-1",
        workload=WorkloadKind.BUILD,
        catalog_entry_id="cmake-build",
        workspace_mapping="sonder",
        deadline_seconds=120,
        idempotent=True,
    )
    request = WorkloadRequest(
        request_id="ctrl-remote-1",
        kind=WorkloadKind.BUILD,
        workspace_mapping="sonder",
        allow_remote=True,
        allow_local_fallback=False,
        idempotent=True,
    )
    digest = hashlib.sha256(content).hexdigest()
    http_urls: list[str] = []

    def opener(req, *, timeout):
        del timeout
        http_urls.append(req.full_url)
        if req.full_url.endswith("/v1/compute/jobs") and req.method == "POST":
            body = {
                "object": "compute_job",
                "job": {
                    "worker_id": "remote-node",
                    "remote_job_id": "cf-remote-job-1",
                    "controller_job_id": envelope.controller_job_id,
                    "idempotency_key": envelope.idempotency_key,
                    "request_sha256": envelope.request_sha256,
                    "state": "running",
                    "process_id": 77,
                    "artifacts": [],
                },
            }
            return _Response(202, json.dumps(body).encode("utf-8"))
        if req.full_url.endswith("/v1/compute/jobs/cf-remote-job-1") and req.method == "GET":
            body = {
                "object": "compute_job",
                "job": {
                    "worker_id": "remote-node",
                    "remote_job_id": "cf-remote-job-1",
                    "controller_job_id": envelope.controller_job_id,
                    "idempotency_key": envelope.idempotency_key,
                    "request_sha256": envelope.request_sha256,
                    "state": "succeeded",
                    "process_id": 77,
                    "artifacts": [
                        {
                            "name": "build/output.bin",
                            "size_bytes": len(content),
                            "mime_type": media_type,
                            "sha256": digest,
                            "transfer_artifact_id": ARTIFACT_ID,
                        }
                    ],
                },
            }
            return _Response(200, json.dumps(body).encode("utf-8"))
        raise AssertionError(f"unexpected HTTP request: {req.method} {req.full_url}")

    transport = HttpsComputeJobTransport(
        api_key="compute-secret",
        opener=opener,
        transfer_peer_factory=(lambda _node: peer) if peer is not None else None,
        transfer_chunk_bytes=chunk_bytes,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    local_worker = ComputeJobWorker(
        worker_id="local-node",
        catalog={
            "cmake-build": JobCatalogEntry(
                entry_id="cmake-build",
                workload=WorkloadKind.BUILD,
                program=sys.executable,
                argument_policy=ArgumentPolicy.NONE,
                workspace_mappings=frozenset({"sonder"}),
            )
        },
        workspace_mappings={"sonder": workspace},
        provider=_FakeProvider(),
    )
    service = ComputeFabricService(
        registry=registry,
        scheduler=ComputePlacementScheduler(),
        transport=transport,
        local_worker=local_worker,
        now=lambda: NOW,
    )
    return service, local_worker, request, envelope, http_urls


def test_compute_service_fetches_remote_artifact_end_to_end_via_transfer_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = (bytes(range(251)) * 820)[:200_000]  # 200 KB -> 4 chunks at 64 KiB
    fake_peer = FakeRemoteArtifactTransferPeer(
        ARTIFACT_ID, content, "application/octet-stream"
    )
    instantiated_clients: list[object] = []
    real_client_cls = transfer_module.ArtifactTransferClient

    class SpyTransferClient(real_client_cls):
        def __init__(self, peer):
            super().__init__(peer)
            instantiated_clients.append(self)

    monkeypatch.setattr(transfer_module, "ArtifactTransferClient", SpyTransferClient)
    # Also ensure http_client resolves the updated class if imported directly
    import sonder_runtime.adapters.compute_fabric.http_client as http_client_module

    if hasattr(http_client_module, "ArtifactTransferClient"):
        monkeypatch.setattr(
            http_client_module, "ArtifactTransferClient", SpyTransferClient
        )

    service, local_worker, request, envelope, http_urls = _build_remote_harness(
        tmp_path, monkeypatch, content=content, peer=fake_peer, chunk_bytes=65536
    )
    try:
        submitted = service.submit(request, envelope)
        assert submitted.node_id == "remote-node"

        payload = service.fetch_artifact("ctrl-remote-1", "build/output.bin")
        assert payload.content == content
        assert payload.receipt == RemoteArtifactReceipt(
            name="build/output.bin",
            size_bytes=len(content),
            mime_type="application/octet-stream",
            sha256=hashlib.sha256(content).hexdigest(),
            transfer_artifact_id=ARTIFACT_ID,
        )
        assert len(instantiated_clients) == 1
        assert fake_peer.calls == [
            ("artifact", (ARTIFACT_ID,)),
            ("read_range", (ARTIFACT_ID, 0, 65536)),
            ("read_range", (ARTIFACT_ID, 65536, 65536)),
            ("read_range", (ARTIFACT_ID, 131072, 65536)),
            ("read_range", (ARTIFACT_ID, 196608, 3392)),
        ]
        # Legacy single-GET artifact route was not used when transfer_artifact_id is present.
        assert not any("/artifacts/" in url for url in http_urls)
    finally:
        local_worker.close()


def test_compute_service_streams_resumable_remote_artifact_into_transfer_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = (b"chunked-transfer-" * 13_000)[:200_000]
    fake_peer = FakeRemoteArtifactTransferPeer(
        ARTIFACT_ID, content, "application/octet-stream"
    )
    service, local_worker, request, envelope, _urls = _build_remote_harness(
        tmp_path, monkeypatch, content=content, peer=fake_peer, chunk_bytes=65536
    )
    context = local_owner_context(correlation_id="test-dl", source="test")
    grant = TransferGrant(
        principal_id=context.principal_id,
        project_id="proj-1",
        node_id="remote-node",
        grant_id="grant-1",
        revision=1,
        expires_at=time.time() + 3600,
        can_read=True,
        can_write=True,
        max_object_bytes=16 * 1024 * 1024,
        quota_bytes=64 * 1024 * 1024,
    )
    destination = ArtifactTransferService(
        SQLiteArtifactTransferStore(tmp_path / "local-transfer-cache"),
        authorizer=lambda _ctx, _action: grant,
        limits=TransferLimits(chunk_bytes=65536),
    )
    try:
        service.submit(request, envelope)
        partial = service.download_artifact(
            "ctrl-remote-1",
            "build/output.bin",
            destination=destination,
            command_id="dl-build-output",
            context=context,
            max_chunks=2,
        )
        assert partial["offset"] == 2 * 65536

        resumed = service.download_artifact(
            "ctrl-remote-1",
            "build/output.bin",
            destination=destination,
            command_id="dl-build-output",
            context=context,
        )
        deadline = time.monotonic() + 15.0
        while resumed["state"] == "verifying" and time.monotonic() < deadline:
            resumed = destination.inspect_upload(resumed["transfer_id"], context)
            time.sleep(0.02)
        assert resumed["state"] == "sealed"

        reconstructed = bytearray()
        local_id = resumed["artifact"]["artifact_id"]
        for offset in range(0, len(content), 65536):
            chunk = destination.read_range(
                local_id, offset, min(65536, len(content) - offset), context
            )
            reconstructed.extend(chunk.body)
        assert bytes(reconstructed) == content
    finally:
        destination.close()
        local_worker.close()


def test_remote_transfer_rejects_corrupted_chunk_mismatch_and_unconfigured_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"verified-bytes" * 1024
    fake_peer = FakeRemoteArtifactTransferPeer(
        ARTIFACT_ID, content, "application/octet-stream"
    )
    service, local_worker, request, envelope, _urls = _build_remote_harness(
        tmp_path, monkeypatch, content=content, peer=fake_peer
    )
    try:
        service.submit(request, envelope)

        fake_peer.corrupt_offset = 0
        with pytest.raises(DependencyUnavailable, match="PEER_DIGEST"):
            service.fetch_artifact("ctrl-remote-1", "build/output.bin")

        fake_peer.corrupt_offset = None
        fake_peer.tamper_metadata = True
        with pytest.raises(DependencyUnavailable, match="PEER_IDENTITY"):
            service.fetch_artifact("ctrl-remote-1", "build/output.bin")
    finally:
        local_worker.close()

    unconfigured_service, unconfigured_worker, req2, env2, _ = _build_remote_harness(
        tmp_path / "unconfigured", monkeypatch, content=content, peer=None
    )
    try:
        unconfigured_service.submit(req2, env2)
        with pytest.raises(DependencyUnavailable, match="not configured"):
            unconfigured_service.fetch_artifact("ctrl-remote-1", "build/output.bin")
    finally:
        unconfigured_worker.close()


def test_application_wires_transfer_credential_only_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ComputeJobWorker,
        "_artifact_stage_base",
        staticmethod(lambda: tmp_path / "spool"),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    base_compute = ComputeConfig(
        allow_remote=True,
        nodes=(
            ComputeNodeConfig(
                node_id="remote-1",
                origin="https://remote-1.example:8443",
                workloads=("build",),
                capabilities=("cpu", "cmake"),
                workspace_mappings=("default",),
            ),
        ),
    )

    default_cfg = SonderConfig(
        state=StateConfig(home=str(tmp_path / "state-default"), workspace_roots=(str(workspace),)),
        compute=base_compute,
        secrets=Secrets(api_key="a" * 40),
    )
    app_default = build_application(config=default_cfg)
    try:
        svc_default = app_default.compute_service()
        assert svc_default._transport._transfer_credential_provider is None
    finally:
        app_default.close_providers(timeout=5)

    opted_in_cfg = SonderConfig(
        state=StateConfig(home=str(tmp_path / "state-optin"), workspace_roots=(str(workspace),)),
        compute=base_compute,
        secrets=Secrets(
            api_key="a" * 40,
            artifact_transfer_key="t" * 40,
        ),
    )
    app_optin = build_application(config=opted_in_cfg)
    try:
        svc_optin = app_optin.compute_service()
        provider = svc_optin._transport._transfer_credential_provider
        assert callable(provider)
        assert provider() == "t" * 40
    finally:
        app_optin.close_providers(timeout=5)
