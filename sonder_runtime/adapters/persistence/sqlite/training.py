"""Training domain persistence adapter (SPEC-5 §24).

training.db owns the attended adapter-training lifecycle: runs,
artifacts, checkpoints, evaluations, deployments, and transitions.
"""
from __future__ import annotations  # noqa: I001

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ....domain.training.models import (
    DatasetIdentity,
    Deployment,
    ModelIdentity,
    TrainingPhase,
    TrainingRun,
)
from .outbox import OUTBOX_DDL

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


TRAINING_DDL = """\
CREATE TABLE IF NOT EXISTS training_runs (
    id                  TEXT PRIMARY KEY,
    state               TEXT NOT NULL,
    revision            INTEGER NOT NULL,
    backend             TEXT NOT NULL,
    base_model          TEXT NOT NULL,
    base_revision       TEXT NOT NULL,
    dataset_sha256      TEXT NOT NULL,
    plan_path           TEXT NOT NULL,
    started_at          TEXT,
    completed_at        TEXT,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS training_artifacts (
    id             TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    artifact_type  TEXT NOT NULL,
    path           TEXT NOT NULL,
    sha256         TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS training_checkpoints (
    id               TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL,
    step             INTEGER NOT NULL,
    path             TEXT NOT NULL,
    manifest_sha256  TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS training_evaluations (
    id                 TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL,
    evaluator_version  TEXT NOT NULL,
    result             TEXT NOT NULL,
    metrics_json       TEXT NOT NULL,
    receipt_sha256     TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deployments (
    id            TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    model_name    TEXT NOT NULL UNIQUE,
    model_digest  TEXT NOT NULL,
    state         TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    activated_at  TEXT
);

CREATE TABLE IF NOT EXISTS deployment_transitions (
    id                  TEXT PRIMARY KEY,
    deployment_id       TEXT NOT NULL,
    previous_model      TEXT,
    next_model          TEXT NOT NULL,
    policy_revision     INTEGER NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_epoch (
    epoch           INTEGER NOT NULL,
    completed_at    TEXT NOT NULL,
    source_version  TEXT NOT NULL
);
"""


def init_training_db(db_path: Path) -> sqlite3.Connection:
    logger.debug(f"initializing training.db at {db_path!r}")
    conn = cast("Callable[[str], sqlite3.Connection]", owned_sqlite_connect)(
        str(db_path)
    )
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(TRAINING_DDL)
        conn.executescript(OUTBOX_DDL)
    except BaseException:
        conn.close()
        raise
    logger.debug("training.db schema applied successfully")
    logger.info(f"training.db initialized at {db_path}")
    return conn


_MAX_JSON_PAYLOAD_BYTES = 256 * 1024
_MAX_REVISION_BYTES = 1024
_MAX_CHECKPOINT_BYTES = 4096
_MAX_CHECKPOINTS = 256


def _strict_loads_object(raw_json: str) -> dict[str, object] | None:
    if not isinstance(raw_json, str) or len(raw_json.encode("utf-8")) > _MAX_JSON_PAYLOAD_BYTES:
        raise ValueError("training metadata JSON exceeds 256 KiB bound")
    dup_found = False

    def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal dup_found
        out = dict(pairs)
        if len(out) != len(pairs):
            dup_found = True
        return out

    def _reject_const(token: str) -> None:
        raise ValueError(f"non-finite JSON constant: {token}")

    parsed = json.loads(
        raw_json,
        object_pairs_hook=_unique_pairs,
        parse_constant=_reject_const,
    )
    if dup_found:
        raise ValueError("duplicate JSON key in training metadata")
    return parsed if isinstance(parsed, dict) else None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteTrainingStore:
    """Durable ``TrainingStore`` implementation backed by ``training.db``."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS training_run_metadata (
                run_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )

    def create_run(
        self, run_id: str, base_model: str, base_revision: str,
    ) -> TrainingRun:
        if not run_id or not base_model:
            raise ValueError("run_id and base_model are required")
        existing = self.get_run(run_id)
        if existing is not None:
            raise ValueError(f"training run {run_id!r} already exists")
        run = TrainingRun(
            id=run_id,
            phase=TrainingPhase.PLANNED,
            base_model=base_model,
            base_revision=base_revision,
            attended=True,
            trust_remote_code=False,
        )
        self.save_run(run)
        return run

    def get_run(self, run_id: str) -> TrainingRun | None:
        row = self._conn.execute(
            "SELECT payload_json FROM training_run_metadata WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        raw = _strict_loads_object(str(row[0]))
        if raw is None:
            return None
        dataset_raw = raw.get("dataset")
        dataset = (
            DatasetIdentity(
                digest=str(dataset_raw["digest"]),
                row_count=int(dataset_raw["row_count"]),
                created_at=str(dataset_raw.get("created_at", "")),
            )
            if isinstance(dataset_raw, dict)
            else None
        )
        mi_raw = raw.get("model_identity")
        model_identity = (
            ModelIdentity(
                run_id=str(mi_raw["run_id"]),
                base_model=str(mi_raw["base_model"]),
                base_revision=str(mi_raw["base_revision"]),
                dataset_digest=str(mi_raw["dataset_digest"]),
                adapter_hash=str(mi_raw.get("adapter_hash", "")),
                created_at=str(mi_raw.get("created_at", "")),
            )
            if isinstance(mi_raw, dict)
            else None
        )
        raw_score = raw.get("evaluation_score")
        eval_score = float(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else None
        raw_cp = raw.get("checkpoints")
        checkpoints = [str(item) for item in raw_cp] if isinstance(raw_cp, list) else []
        return TrainingRun(
            id=str(raw["id"]),
            phase=TrainingPhase(str(raw["phase"])),
            base_model=str(raw["base_model"]),
            base_revision=str(raw["base_revision"]),
            dataset=dataset,
            model_identity=model_identity,
            attended=bool(raw.get("attended", True)),
            trust_remote_code=False,
            checkpoints=checkpoints,
            evaluation_score=eval_score,
        )

    def save_run(self, run: TrainingRun) -> None:
        if len(str(run.base_revision).encode("utf-8")) > _MAX_REVISION_BYTES:
            raise ValueError("training base_revision exceeds 1 KiB bound")
        if run.model_identity is not None and len(
            str(run.model_identity.base_revision).encode("utf-8")
        ) > _MAX_REVISION_BYTES:
            raise ValueError("training model_identity.base_revision exceeds 1 KiB bound")
        if len(run.checkpoints) > _MAX_CHECKPOINTS:
            raise ValueError("training checkpoints count exceeds bound")
        for cp in run.checkpoints:
            if len(str(cp).encode("utf-8")) > _MAX_CHECKPOINT_BYTES:
                raise ValueError("training checkpoint entry exceeds 4 KiB bound")
        now = _utc_now_iso()
        dataset_digest = run.dataset.digest if run.dataset is not None else ""
        payload = {
            "id": run.id,
            "phase": run.phase.value,
            "base_model": run.base_model,
            "base_revision": run.base_revision,
            "dataset": (
                {
                    "digest": run.dataset.digest,
                    "row_count": run.dataset.row_count,
                    "created_at": run.dataset.created_at,
                }
                if run.dataset is not None
                else None
            ),
            "model_identity": (
                {
                    "run_id": run.model_identity.run_id,
                    "base_model": run.model_identity.base_model,
                    "base_revision": run.model_identity.base_revision,
                    "dataset_digest": run.model_identity.dataset_digest,
                    "adapter_hash": run.model_identity.adapter_hash,
                    "created_at": run.model_identity.created_at,
                }
                if run.model_identity is not None
                else None
            ),
            "attended": bool(run.attended),
            "trust_remote_code": False,
            "checkpoints": list(run.checkpoints),
            "evaluation_score": run.evaluation_score,
        }
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        serialized_bytes = serialized.encode("utf-8")
        if len(serialized_bytes) > _MAX_JSON_PAYLOAD_BYTES:
            raise ValueError("training metadata JSON exceeds 256 KiB bound")
        with self._conn:
            self._conn.execute(
                """INSERT INTO training_runs (
                    id, state, revision, backend, base_model, base_revision,
                    dataset_sha256, plan_path, created_at
                ) VALUES (?, ?, 1, 'local', ?, ?, ?, '', ?)
                ON CONFLICT(id) DO UPDATE SET
                    state = excluded.state,
                    revision = training_runs.revision + 1,
                    dataset_sha256 = excluded.dataset_sha256""",
                (run.id, run.phase.value, run.base_model, run.base_revision, dataset_digest, now),
            )
            self._conn.execute(
                """INSERT INTO training_run_metadata (run_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at""",
                (run.id, serialized, now),
            )


class SQLiteDeploymentStore:
    """Durable ``DeploymentStore`` implementation backed by ``training.db``."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS deployment_records (
                run_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )"""
        )

    def record_deployment(self, deployment: Deployment) -> None:
        now = deployment.created_at or _utc_now_iso()
        payload = json.dumps(
            {
                "run_id": deployment.run_id,
                "policy_tier": deployment.policy_tier,
                "previous_model": deployment.previous_model,
                "created_at": now,
                "model_identity": {
                    "run_id": deployment.model_identity.run_id,
                    "base_model": deployment.model_identity.base_model,
                    "base_revision": deployment.model_identity.base_revision,
                    "dataset_digest": deployment.model_identity.dataset_digest,
                    "adapter_hash": deployment.model_identity.adapter_hash,
                    "created_at": deployment.model_identity.created_at,
                },
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        with self._conn:
            self._conn.execute("UPDATE deployment_records SET active = 0 WHERE active = 1")
            self._conn.execute(
                """INSERT INTO deployment_records (run_id, payload_json, active, created_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    active = 1,
                    created_at = excluded.created_at""",
                (deployment.run_id, payload, now),
            )

    @staticmethod
    def _decode(raw_json: str) -> Deployment | None:
        raw = _strict_loads_object(raw_json)
        if raw is None:
            return None
        mi = raw.get("model_identity")
        if not isinstance(mi, dict):
            return None
        return Deployment(
            run_id=str(raw["run_id"]),
            model_identity=ModelIdentity(
                run_id=str(mi["run_id"]),
                base_model=str(mi["base_model"]),
                base_revision=str(mi["base_revision"]),
                dataset_digest=str(mi["dataset_digest"]),
                adapter_hash=str(mi.get("adapter_hash", "")),
                created_at=str(mi.get("created_at", "")),
            ),
            policy_tier=str(raw["policy_tier"]),
            previous_model=str(raw.get("previous_model", "")),
            created_at=str(raw.get("created_at", "")),
        )

    def get_active(self) -> Deployment | None:
        row = self._conn.execute(
            "SELECT payload_json FROM deployment_records WHERE active = 1 ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return self._decode(str(row[0]))

    def rollback(self, run_id: str) -> Deployment | None:
        with self._conn:
            self._conn.execute(
                "UPDATE deployment_records SET active = 0 WHERE run_id = ?",
                (run_id,),
            )
        return self.get_active()


__all__ = [
    "TRAINING_DDL",
    "SQLiteDeploymentStore",
    "SQLiteTrainingStore",
    "init_training_db",
]
