"""Composition root for the durable attended training lifecycle (Rank #3)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..adapters.persistence.sqlite.training import (
    SQLiteDeploymentStore,
    SQLiteTrainingStore,
    init_training_db,
)
from ..application.browser_project_verification import verify_browser_project_dir
from ..application.tasks.use_cases import LedgerRevisionPort
from ..application.training.training_service import DeploymentService, TrainingService
from ..platform import paths as runtime_paths

_TASK_REVISION_PORT: LedgerRevisionPort | None = None


def set_task_revision_port(port: LedgerRevisionPort | None) -> None:
    """Register the process-wide monotone task-ledger revision listener."""
    global _TASK_REVISION_PORT
    _TASK_REVISION_PORT = port


def current_task_revision_port() -> LedgerRevisionPort | None:
    """Return the active task-ledger revision listener, if registered."""
    return _TASK_REVISION_PORT


def training_run_status(run_id: str) -> dict[str, object] | None:
    """Read-only status projection via the composed durable TrainingService (Rank #3)."""
    lifecycle = build_training_lifecycle(Path(runtime_paths.default_home()) / "training.db")
    try:
        return lifecycle.run_status(run_id)
    finally:
        lifecycle.close()


def verify_browser_project(project_dir: str, *, entry: str = "index.html") -> dict[str, object]:
    """Run scoped, byte-bounded browser dependency verification (Rank #5)."""
    return verify_browser_project_dir(project_dir, entry=entry).to_dict()


@dataclass(frozen=True)
class TrainingLifecycle:
    """Composed durable training and deployment services.

    ``service`` owns attended runs, dataset locking, training, and evaluation.
    ``deployment`` remains the sole separately authorized runtime-policy mutator.
    """

    connection: sqlite3.Connection
    store: SQLiteTrainingStore
    deployment_store: SQLiteDeploymentStore
    service: TrainingService
    deployment: DeploymentService

    def run_status(self, run_id: str) -> dict[str, object] | None:
        """Project bounded status for one persisted training run."""
        run = self.store.get_run(run_id)
        if run is None:
            return None
        return {
            "run_id": run.id,
            "phase": run.phase.value,
            "base_model": run.base_model,
            "base_revision": run.base_revision,
            "dataset_digest": run.dataset.digest if run.dataset is not None else "",
            "adapter_hash": run.model_identity.adapter_hash if run.model_identity is not None else "",
            "evaluation_score": run.evaluation_score,
            "can_deploy": run.can_deploy,
            "is_terminal": run.is_terminal,
            "trust_remote_code": False,
        }

    def close(self) -> None:
        self.connection.close()


def build_training_lifecycle(db_path: Path | str) -> TrainingLifecycle:
    """Open ``training.db`` and wire ``TrainingService`` + ``DeploymentService``."""
    conn = init_training_db(Path(db_path))
    store = SQLiteTrainingStore(conn)
    deployment_store = SQLiteDeploymentStore(conn)
    service = TrainingService(store)
    deployment = DeploymentService(store, deployment_store)
    return TrainingLifecycle(
        connection=conn,
        store=store,
        deployment_store=deployment_store,
        service=service,
        deployment=deployment,
    )


__all__ = ["TrainingLifecycle", "build_training_lifecycle"]
