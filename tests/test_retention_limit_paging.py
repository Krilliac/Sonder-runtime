"""RED/regression: retention must mark every expired event, in bounded markers."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sonder_runtime.adapters.persistence import session_repository as session_repository_module
from sonder_runtime.adapters.persistence.session_repository import SQLiteSessionRepository
from sonder_runtime.application.context import local_owner_context
from sonder_runtime.application.session import SessionContinuityService
from sonder_runtime.application.session.continuity import _encoded_size
from sonder_runtime.application.session.checkpoint_privacy import SessionCheckpointPrivacyService
from sonder_runtime.application.session.query_export import SessionQueryEngine
from sonder_runtime.domain.common.errors import IntegrityFailure

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OLD = "2020-01-01T00:00:00Z"
FRESH = "2025-12-31T00:00:00Z"
LIMIT = 3
SECRET = "RETENTION-CANARY-91c2"
MARKER = SessionContinuityService.RETENTION_MARKER_EVENT


def _seed(tmp_path, expired: int = 6):
    repo = SQLiteSessionRepository(tmp_path / "sessions.db", max_read_limit=100)
    # `limit` (3) used to cap the scan; first 3 events are fresh; expired events sit beyond it.
    for _ in range(LIMIT):
        repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": "visible"},
                    occurred_at_utc=FRESH)
    for _ in range(expired):
        repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": SECRET},
                    occurred_at_utc=OLD)
    return repo


def _ctx(name: str):
    return local_owner_context(correlation_id=name, source="system")


def _marked_sequences(repo) -> list[int]:
    """Every target sequence written by any retention marker in the session."""
    marked: list[int] = []
    for event in repo.read_range("s1", limit=100):
        if event.event_type == MARKER:
            marked.extend(target["sequence"] for target in event.payload["targets"])
    return sorted(marked)


def test_candidates_past_first_page_are_found_with_limit(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionCheckpointPrivacyService(repo)
    found = svc.retention_candidates("s1", now_utc=NOW, limit=LIMIT)
    assert [c.sequence for c in found] == [4, 5, 6, 7, 8, 9]


def test_execute_retention_marks_all_expired_beyond_limit(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-limit"))
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6, 7, 8, 9]
    assert result.marker is not None
    assert result.incomplete is False


def test_execute_retention_chunks_markers_and_is_complete(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=2)
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-chunk"))
    assert result.incomplete is False
    assert len(result.markers) == 3
    assert result.marker == result.markers[-1]
    assert all(len(m.payload["targets"]) <= 2 for m in result.markers)
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6, 7, 8, 9]
    assert _marked_sequences(repo) == [4, 5, 6, 7, 8, 9]


def test_execute_retention_run_cap_reports_incomplete_and_only_marked_as_applied(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=2, max_markers_per_run=2)
    first = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-cap"))
    assert first.incomplete is True
    assert len(first.markers) == 2
    # Applied must be exactly what was written: 8 and 9 were not marked and are not reported.
    assert sorted(c.sequence for c in first.applied) == [4, 5, 6, 7]
    assert _marked_sequences(repo) == [4, 5, 6, 7]

    second = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-cap-2"))
    assert second.incomplete is False
    assert sorted(c.sequence for c in second.applied) == [8, 9]
    assert _marked_sequences(repo) == [4, 5, 6, 7, 8, 9]

    third = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-cap-3"))
    assert third.applied == () and third.marker is None and third.markers == ()
    assert third.incomplete is False


def test_execute_retention_splits_backlog_larger_than_one_marker_payload(tmp_path, monkeypatch):
    # 40 expired targets of ~170 bytes each do not fit one 2 KiB marker; the run must
    # still mark every one of them across several markers, each under the bound.
    bound = 2048
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", bound)
    repo = _seed(tmp_path, expired=40)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-bytes"))
    expected = list(range(LIMIT + 1, LIMIT + 41))
    assert result.incomplete is False
    assert len(result.markers) > 1
    for marker in result.markers:
        encoded = SQLiteSessionRepository._canonical_payload(marker.payload).encode("utf-8")
        assert len(encoded) <= bound
    assert sorted(c.sequence for c in result.applied) == expected
    assert _marked_sequences(repo) == expected


def _seed_with_oversized_target(tmp_path, bound: int = 2048, event_type: str = "message.received"):
    """Expired events 4 and 6 are normal; event 5 has an event_id that alone exceeds the marker bound."""
    repo = SQLiteSessionRepository(tmp_path / "sessions.db", max_read_limit=100)
    for _ in range(LIMIT):
        repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": "visible"},
                    occurred_at_utc=FRESH)
    kwargs = {"occurred_at_utc": OLD}
    payload = {"privacy_class": "content_reference", "content": SECRET}
    repo.append("s1", "message.received", payload, **kwargs)
    repo.append("s1", event_type, payload, event_id="sev_" + "x" * (bound * 2), **kwargs)
    repo.append("s1", "message.received", payload, **kwargs)
    return repo


def _marker_targets(repo) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for event in repo.read_range("s1", limit=100):
        if event.event_type == MARKER:
            for target in event.payload["targets"]:
                found[target["sequence"]] = target
    return found


def test_execute_retention_digest_marks_oversized_target_and_dedups_on_rerun(tmp_path, monkeypatch):
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", 2048)
    repo = _seed_with_oversized_target(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-oversize"))
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6]
    assert result.incomplete is False
    assert _marked_sequences(repo) == [4, 5, 6]
    entry = _marker_targets(repo)[5]
    assert entry["event_id"].startswith("sha256:") and len(entry["event_id"]) == 71
    assert entry["privacy_class"] == "content_reference"
    again = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-oversize-2"))
    assert again.applied == () and again.markers == () and again.incomplete is False
    assert _marked_sequences(repo) == [4, 5, 6]


def test_export_redacts_digest_marked_target(tmp_path, monkeypatch):
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", 2048)
    repo = _seed_with_oversized_target(tmp_path)
    SessionContinuityService(repo, SessionCheckpointPrivacyService(repo)).execute_retention(
        "s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-digest-export"))
    exported = SessionQueryEngine(repo).export_events("s1")
    assert sorted(r.sequence for r in exported.events if r.redacted) == [4, 5, 6]
    assert SECRET not in str(exported.to_dict())


def test_event_turns_redacts_digest_marked_target(tmp_path, monkeypatch):
    from sonder_runtime.application.session.event_turns import _retention_aware
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", 2048)
    repo = _seed_with_oversized_target(tmp_path, event_type="user.message")
    SessionContinuityService(repo, SessionCheckpointPrivacyService(repo)).execute_retention(
        "s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-digest-turns"))
    events = [e for e in _retention_aware(repo.read_range("s1", limit=100)) if e.event_type == "user.message"]
    assert len(events) == 1
    assert SECRET not in str(events[0].payload)
    assert events[0].payload["content"].startswith("[redacted")


def test_execute_retention_every_target_needs_digest_form(tmp_path, monkeypatch):
    # The empty envelope fits the budget, each full entry (long event_id) does not.
    bound = 2048
    repo = SQLiteSessionRepository(tmp_path / "sessions.db", max_read_limit=100)
    for _ in range(LIMIT):
        repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": "visible"},
                    occurred_at_utc=FRESH)
    for i in range(3):
        repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": SECRET},
                    event_id=f"sev_{i}_" + "y" * (bound * 2), occurred_at_utc=OLD)
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", bound)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-all-digest"))
    assert sorted(c.sequence for c in result.applied) == [4, 5, 6]
    assert result.incomplete is False
    assert all(t["event_id"].startswith("sha256:") for t in _marker_targets(repo).values())
    assert len({t["event_id"] for t in _marker_targets(repo).values()}) == 3


def test_execute_retention_budget_below_one_bounded_entry_is_a_config_error(tmp_path, monkeypatch):
    repo = _seed(tmp_path)
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", 64)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    with pytest.raises(IntegrityFailure):
        svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-tiny"))
    assert _marked_sequences(repo) == []


def _single_event_repo_and_exact_budget(tmp_path):
    repo = SQLiteSessionRepository(tmp_path / "sessions.db", max_read_limit=100)
    repo.append("s1", "message.received", {"privacy_class": "content_reference", "content": SECRET},
                occurred_at_utc=OLD)
    candidate = SessionCheckpointPrivacyService(repo).retention_candidates("s1", now_utc=NOW)[0]
    full = {"event_id": candidate.event_id, "sequence": candidate.sequence,
            "privacy_class": candidate.privacy_class.value, "expires_at_utc": candidate.expires_at_utc}
    return repo, candidate, _encoded_size(SessionContinuityService._marker_payload([full]))


def test_execute_retention_target_at_exact_budget_keeps_full_entry(tmp_path, monkeypatch):
    repo, candidate, exact = _single_event_repo_and_exact_budget(tmp_path)
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", exact)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    svc.execute_retention("s1", now_utc=NOW, context=_ctx("ret-exact"))
    assert _marker_targets(repo)[1]["event_id"] == candidate.event_id


def test_execute_retention_target_one_byte_over_budget_uses_digest(tmp_path, monkeypatch):
    repo, _candidate, exact = _single_event_repo_and_exact_budget(tmp_path)
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", exact - 1)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo))
    svc.execute_retention("s1", now_utc=NOW, context=_ctx("ret-over"))
    assert _marker_targets(repo)[1]["event_id"].startswith("sha256:")


def test_execute_retention_run_cap_with_oversized_target_terminates(tmp_path, monkeypatch):
    monkeypatch.setattr(session_repository_module, "_MAX_EVENT_PAYLOAD_BYTES", 2048)
    repo = _seed_with_oversized_target(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=1, max_markers_per_run=1)
    runs = 0
    while True:
        runs += 1
        assert runs <= 5
        result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx(f"ret-cap-os-{runs}"))
        if not result.incomplete:
            break
    assert runs == 3
    assert _marked_sequences(repo) == [4, 5, 6]


def test_execute_retention_partial_append_failure_keeps_written_markers_and_resumes(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=1)
    real_append = repo.append
    calls = {"markers": 0}

    def flaky_append(session_id, event_type, payload, **kwargs):
        if event_type == MARKER:
            calls["markers"] += 1
            if calls["markers"] == 3:
                raise RuntimeError("disk full")
        return real_append(session_id, event_type, payload, **kwargs)

    repo.append = flaky_append
    with pytest.raises(RuntimeError):
        svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-fail"))
    # Two markers were durably written before the failure and stay.
    assert _marked_sequences(repo) == [4, 5]

    repo.append = real_append
    rerun = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-fail-2"))
    assert sorted(c.sequence for c in rerun.applied) == [6, 7, 8, 9]
    assert rerun.incomplete is False
    assert _marked_sequences(repo) == [4, 5, 6, 7, 8, 9]


def test_export_redacts_targets_from_every_marker_of_a_chunked_run(tmp_path):
    repo = _seed(tmp_path)
    svc = SessionContinuityService(repo, SessionCheckpointPrivacyService(repo),
                                   max_targets_per_marker=1)
    result = svc.execute_retention("s1", now_utc=NOW, limit=LIMIT, context=_ctx("ret-export"))
    assert len(result.markers) == 6
    exported = SessionQueryEngine(repo).export_events("s1")
    redacted = sorted(record.sequence for record in exported.events if record.redacted)
    assert redacted == [4, 5, 6, 7, 8, 9]
    assert SECRET not in str(exported.to_dict())
