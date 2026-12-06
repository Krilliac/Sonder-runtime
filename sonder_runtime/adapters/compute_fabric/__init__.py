"""Compute-fabric infrastructure adapters."""

from .artifact_transfer import ArtifactTransferClient, HttpsArtifactTransferPeer
from .http_client import HttpsComputeJobTransport, HttpsComputeSnapshotSource
from .local_snapshot import LocalComputeSnapshotSource

__all__ = [
    "ArtifactTransferClient",
    "HttpsArtifactTransferPeer",
    "HttpsComputeJobTransport",
    "HttpsComputeSnapshotSource",
    "LocalComputeSnapshotSource",
]
