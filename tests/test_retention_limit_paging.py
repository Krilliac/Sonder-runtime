"""RED/regression: retention must not silently stop after the first `limit` events."""
from __future__ import annotations

from datetime import datetime, timezone

from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.session import SessionContinuityService
from sonder_runtime.application.session.checkpoint_privacy import SessionCheckpointPrivacyService

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OLD = "2020-01-01T00:00:00Z"
FRESH = "2025-12-31T00:00:00Z"
LIMIT = 3


def _seed(tmp_path):
    repo = SQLiteSessionRepository(tmp_path / "sessions.db", max_read_limit=100)
    # `limit` (3) caps the scan; first 3 events are fresh; expired events sit beyond it (seq 4-9).
    for _ in range(LIMIT):
        repo.append("s1", "message.received", {"privacy_class": "content_reference"}, occurred_at_utc=FRESH)
    for _ in range(6):
        repo.append("s1", "message.received", {"privacy_class": "content_reference"}, occurred_at_utc=OLD)
    return repo


def test_candidates_past_first_page_are_found_with_limit(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionCheckpointPrivacyService(repo)
    found = svc.retention_candidates("s1", now_utc=NOW, limit=LIMIT)
    assert [c.sequence for c in found] == [4, 5, 6, 7, 8, 9]


def test_execute_retention_marks_all_expired_beyond_limit(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    ctx = local_owner_context(correlation_id="ret-limit", source="system")
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=ctx)
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6, 7, 8, 9]
    assert result.marker is not None


def test_execute_retention_chunks_markers_and_is_complete(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=2)
    ctx = local_owner_context(correlation_id="ret-chunk", source="system")
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=ctx)
    assert result.incomplete is False
    assert len(result.markers) == 3
    assert all(len(m.payload["targets"]) <= 2 for m in result.markers)
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6, 7, 8, 9]


def test_execute_retention_reports_incomplete_when_run_cap_hit(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=2, max_markers_per_run=2)
    ctx = local_owner_context(correlation_id="ret-cap", source="system")
    first = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=ctx)
    assert first.incomplete is True
    assert sorted(c.sequence for c in first.applied) == [4, 5, 6, 7]
    second = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=ctx)
    assert second.incomplete is False
    assert sorted(c.sequence for c in second.applied) == [8, 9]
    third = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=ctx)
    assert third.applied == () and third.marker is None and third.incomplete is False
