"""SQLite adapter for the append-only session event repository.

This store is deliberately independent from operations and memory storage.  A
per-session sequence and hash chain make ordering and accidental history edits
observable without exposing a mutable session projection.
"""
from __future__ import annotations

from sonder_runtime.adapters.persistence.owned_sqlite import connect as owned_sqlite_connect

from contextlib import contextmanager
from time import monotonic
import math
import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from sonder_runtime.application.ports.session_repository import (
    IntegrityIssue,
    IntegrityReport,
    SessionEvent,
    SessionSummary,
)

_DDL = """
CREATE TABLE IF NOT EXISTS session_event (
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    occurred_at_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    previous_hash TEXT,
    event_hash TEXT NOT NULL,
    PRIMARY KEY (session_id, sequence)
);
CREATE INDEX IF NOT EXISTS ix_session_event_type
    ON session_event (session_id, event_type, sequence);
CREATE TRIGGER IF NOT EXISTS session_event_no_update
    BEFORE UPDATE ON session_event
    BEGIN SELECT RAISE(ABORT, 'session event history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS session_event_no_delete
    BEFORE DELETE ON session_event
    BEGIN SELECT RAISE(ABORT, 'session event history is append-only'); END;
"""

_MAX_EVENT_PAYLOAD_BYTES = 8 * 1024 * 1024
_MAX_COMPLETE_PAYLOAD_BYTES = 64 * 1024 * 1024
_COMPLETE_PAGE_SIZE = 256


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_bounds(start_sequence: int, end_sequence: int | None, limit: int, maximum: int) -> None:
    if not isinstance(start_sequence, int) or start_sequence < 1:
        raise ValueError("start_sequence must be a positive integer")
    if end_sequence is not None and (not isinstance(end_sequence, int) or end_sequence < start_sequence):
        raise ValueError("end_sequence must be >= start_sequence")
    if not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")


class SQLiteSessionRepository:
    """Single-writer SQLite implementation of ``SessionRepository``."""

    def __init__(self, db_path: str | Path, *, max_read_limit: int = 10_000) -> None:
        if max_read_limit < 1:
            raise ValueError("max_read_limit must be positive")
        self._db_path = Path(db_path)
        self._max_read_limit = max_read_limit
        self._lock = threading.Lock()
        self._connections = threading.Condition()
        self._live_connections = 0
        self._admissions_stopped = False
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_DDL)

    @contextmanager
    def _connect(self):
        # Reserve before construction; close occurs on the exact thread that
        # created the SQLite handle. A different owner thread only waits.
        with self._connections:
            if self._admissions_stopped:
                raise RuntimeError("session repository is closed")
            self._live_connections += 1
        connection = None
        try:
            connection = owned_sqlite_connect(str(self._db_path), timeout=5.0)
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA foreign_keys=ON")
            with connection:
                yield connection
        finally:
            # Failed close retains occupancy forever rather than publishing
            # clean from a missing proof. No global handle census or adoption.
            if connection is not None:
                connection.close()
            with self._connections:
                self._live_connections -= 1
                self._connections.notify_all()

    def stop_admissions(self):
        with self._connections:
            self._admissions_stopped = True

    def close(self, *, timeout=5):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 30:
            raise ValueError("bounded session close timeout required")
        deadline = monotonic() + timeout
        with self._connections:
            self._admissions_stopped = True
            while self._live_connections:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._connections.wait(remaining)
            return True

    @property
    def max_event_payload_bytes(self) -> int:
        """Largest canonical payload, in UTF-8 bytes, that ``append`` accepts."""
        return _MAX_EVENT_PAYLOAD_BYTES

    @staticmethod
    def _canonical_payload(payload: Mapping[str, object]) -> str:
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        try:
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise TypeError("payload must contain JSON-serializable values") from exc
        # No size cap here: this encoding is also used to verify stored
        # events, and a legacy event written before the append cap existed
        # must stay verifiable and reportable. Appends enforce the cap; reads
        # enforce the bounded total-bytes guard in ``read_complete``.
        return encoded

    @staticmethod
    def _bounded_append_payload(payload: Mapping[str, object]) -> str:
        encoded = SQLiteSessionRepository._canonical_payload(payload)
        if len(encoded.encode("utf-8")) > _MAX_EVENT_PAYLOAD_BYTES:
            raise ValueError("payload exceeds the session event byte bound")
        return encoded

    @staticmethod
    def _hash(session_id: str, sequence: int, event_id: str, event_type: str,
              occurred_at_utc: str, payload_json: str, previous_hash: str | None) -> str:
        material = json.dumps(
            [session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    @staticmethod
    def _row_to_event(row: tuple) -> SessionEvent:
        return SessionEvent(row[0], row[1], row[2], row[3], row[4], json.loads(row[5]), row[6], row[7])

    def append(self, session_id: str, event_type: str, payload: Mapping[str, object], *,
               event_id: str | None = None, occurred_at_utc: str | None = None) -> SessionEvent:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be non-empty")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be non-empty")
        payload_json = self._bounded_append_payload(payload)
        event_id = event_id or f"sev_{uuid.uuid4().hex}"
        occurred_at_utc = occurred_at_utc or _now()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT sequence, event_hash FROM session_event WHERE session_id = ? ORDER BY sequence DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            sequence = (row[0] + 1) if row else 1
            previous_hash = row[1] if row else None
            event_hash = self._hash(session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash)
            conn.execute(
                "INSERT INTO session_event VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash, event_hash),
            )
        return SessionEvent(session_id, sequence, event_id, event_type, occurred_at_utc, json.loads(payload_json), previous_hash, event_hash)

    def append_once(self, session_id: str, event_type: str, payload: Mapping[str, object], *,
                    event_id: str, occurred_at_utc: str) -> SessionEvent:
        """Project an outbox event idempotently; reject conflicting identity reuse."""
        try:
            return self.append(session_id, event_type, payload, event_id=event_id,
                               occurred_at_utc=occurred_at_utc)
        except sqlite3.IntegrityError:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT session_id,sequence,event_id,event_type,occurred_at_utc,payload_json,previous_hash,event_hash "
                    "FROM session_event WHERE event_id=?", (event_id,),
                ).fetchone()
            if row is None:
                raise
            existing = self._row_to_event(row)
            if (existing.session_id != session_id or existing.event_type != event_type
                    or existing.occurred_at_utc != occurred_at_utc
                    or self._canonical_payload(existing.payload) != self._canonical_payload(payload)):
                raise ValueError("session outbox event identity has conflicting content")
            return existing

    def read_range(self, session_id: str, *, start_sequence: int = 1,
                   end_sequence: int | None = None, limit: int = 1_000) -> tuple[SessionEvent, ...]:
        _validate_bounds(start_sequence, end_sequence, limit, self._max_read_limit)
        end = end_sequence if end_sequence is not None else 2**63 - 1
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash, event_hash "
                "FROM session_event WHERE session_id = ? AND sequence BETWEEN ? AND ? ORDER BY sequence LIMIT ?",
                (session_id, start_sequence, end, limit),
            ).fetchall()
        return tuple(self._row_to_event(row) for row in rows)

    def read_tail(self, session_id: str, *, limit: int = 1_000) -> tuple[SessionEvent, ...]:
        """Read the newest bounded events in ascending sequence order."""
        _validate_bounds(1, None, limit, self._max_read_limit)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash, event_hash "
                "FROM session_event WHERE session_id = ? ORDER BY sequence DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        return tuple(self._row_to_event(row) for row in reversed(rows))

    def read_complete(self, session_id: str, *, max_events: int = 10_000) -> tuple[SessionEvent, ...]:
        """Read and verify one complete bounded session history.

        The adapter read ceiling applies to each SQL page, not to the
        session's recoverable history.  This keeps continuation retrieval
        bounded while allowing a long session to be reconstructed across
        pages.  The chain is verified over the same immutable snapshot before
        any caller can present it to a model.
        """
        if not isinstance(max_events, int) or isinstance(max_events, bool) or not 1 <= max_events <= 100_000:
            raise ValueError("max_events must be between 1 and 100000")
        page_size = min(max_events, self._max_read_limit, _COMPLETE_PAGE_SIZE)
        events: list[SessionEvent] = []
        recovered_payload_bytes = 0
        # Keyset cursor: each page starts strictly after the last sequence
        # actually observed, never at a count-derived offset, so a gap or a
        # displaced row cannot make a page re-read (cycle over) recovered
        # rows. Each page is chain-verified before the next is fetched.
        last_sequence = 0
        previous_hash: str | None = None
        with self._connect() as conn:
            conn.execute("BEGIN")
            while len(events) <= max_events:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM ("
                    "SELECT length(CAST(payload_json AS BLOB)) AS payload_bytes "
                    "FROM session_event WHERE session_id=? AND sequence>? "
                    "ORDER BY sequence LIMIT ?) ",
                    (session_id, last_sequence, page_size),
                ).fetchone()
                page_count, page_bytes = int(row[0]), int(row[1])
                if page_count == 0:
                    break
                if len(events) + page_count > max_events:
                    raise ValueError("session history exceeds recovery bound")
                if recovered_payload_bytes + page_bytes > _MAX_COMPLETE_PAYLOAD_BYTES:
                    raise ValueError("session history payload bytes exceed recovery bound")
                rows = conn.execute(
                    "SELECT session_id, sequence, event_id, event_type, occurred_at_utc, "
                    "payload_json, previous_hash, event_hash "
                    "FROM session_event WHERE session_id = ? AND sequence > ? "
                    "ORDER BY sequence LIMIT ?",
                    (session_id, last_sequence, page_size),
                ).fetchall()
                if len(rows) != page_count:
                    raise ValueError("session history changed during recovery")
                for item in rows:
                    event = self._row_to_event(item)
                    if event.sequence != last_sequence + 1 or event.previous_hash != previous_hash:
                        raise ValueError("session history is not contiguous")
                    calculated = self._hash(
                        event.session_id, event.sequence, event.event_id,
                        event.event_type, event.occurred_at_utc,
                        self._canonical_payload(event.payload), event.previous_hash,
                    )
                    if calculated != event.event_hash:
                        raise ValueError("session history failed integrity verification")
                    events.append(event)
                    last_sequence = event.sequence
                    previous_hash = event.event_hash
                recovered_payload_bytes += page_bytes
                if len(rows) < page_size:
                    break
        return tuple(events)

    def list_sessions(self, *, limit: int = 20,
                      after: tuple[str, str] | None = None) -> tuple[SessionSummary, ...]:
        """Sessions, most recently updated first, one bounded keyset page.

        ``after`` is the ``(updated_at_utc, session_id)`` of the last row of
        the previous page. Reads only identity, counts and timestamps; no
        payload leaves this method.
        """
        _validate_bounds(1, None, limit, min(self._max_read_limit, 200))
        having, args = "", []
        if after is not None:
            updated, session_id = after
            having = " HAVING MAX(occurred_at_utc) < ? OR (MAX(occurred_at_utc) = ? AND session_id > ?)"
            args = [str(updated), str(updated), str(session_id)]
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id, COUNT(*), "
                "SUM(CASE WHEN event_type IN ('user.message', 'message.received') THEN 1 ELSE 0 END), "
                "MIN(occurred_at_utc), MAX(occurred_at_utc) FROM session_event "
                f"GROUP BY session_id{having} "
                "ORDER BY MAX(occurred_at_utc) DESC, session_id ASC LIMIT ?",
                (*args, limit),
            ).fetchall()
        return tuple(SessionSummary(str(r[0]), int(r[1]), int(r[2] or 0), str(r[3]), str(r[4]))
                     for r in rows)

    def search(self, *, session_id: str | None = None, event_type: str | None = None,
               text: str | None = None, limit: int | None = None) -> tuple[SessionEvent, ...]:
        limit = self._max_read_limit if limit is None else limit
        _validate_bounds(1, None, limit, self._max_read_limit)
        clauses, args = [], []
        if session_id is not None:
            clauses.append("session_id = ?"); args.append(session_id)
        if event_type is not None:
            clauses.append("event_type = ?"); args.append(event_type)
        if text is not None:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(
                "EXISTS (SELECT 1 FROM json_tree(payload_json) "
                "WHERE atom IS NOT NULL AND "
                "CASE type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' "
                "ELSE CAST(atom AS TEXT) END LIKE ? ESCAPE '\\')"
            )
            args.append(f"%{escaped}%")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id, sequence, event_id, event_type, occurred_at_utc, payload_json, previous_hash, event_hash "
                f"FROM session_event{where} ORDER BY session_id, sequence LIMIT ?", (*args, limit),
            ).fetchall()
        return tuple(self._row_to_event(row) for row in rows)

    def export(self, session_id: str, *, start_sequence: int = 1,
               end_sequence: int | None = None, limit: int = 1_000) -> str:
        return "".join(json.dumps({"session_id": e.session_id, "sequence": e.sequence, "event_id": e.event_id,
                                    "event_type": e.event_type, "occurred_at_utc": e.occurred_at_utc,
                                    "payload": e.payload, "previous_hash": e.previous_hash, "event_hash": e.event_hash},
                                   ensure_ascii=False, sort_keys=True) + "\n"
                    for e in self.read_range(session_id, start_sequence=start_sequence, end_sequence=end_sequence, limit=limit))

    def inspect_integrity(self, session_id: str, *, start_sequence: int = 1,
                          end_sequence: int | None = None, limit: int = 10_000) -> IntegrityReport:
        events = self.read_range(session_id, start_sequence=start_sequence, end_sequence=end_sequence, limit=limit)
        issues: list[IntegrityIssue] = []
        expected = start_sequence
        previous_hash = None
        if start_sequence > 1 and events:
            # A ranged inspection proves its slice and the link to the stored
            # predecessor; the predecessor's own history is outside the range.
            predecessor = self.read_range(session_id, start_sequence=start_sequence - 1,
                                          end_sequence=start_sequence - 1, limit=1)
            if not predecessor:
                issues.append(IntegrityIssue(start_sequence, "missing_predecessor",
                                             "ranged inspection has no stored predecessor"))
            else:
                previous_hash = predecessor[0].event_hash
        for event in events:
            if event.sequence != expected:
                issues.append(IntegrityIssue(event.sequence, "sequence_gap", f"expected {expected}"))
            if event.previous_hash != previous_hash:
                issues.append(IntegrityIssue(event.sequence, "previous_hash_mismatch", "hash chain predecessor differs"))
            calculated = self._hash(event.session_id, event.sequence, event.event_id, event.event_type,
                                    event.occurred_at_utc, self._canonical_payload(event.payload), event.previous_hash)
            if calculated != event.event_hash:
                issues.append(IntegrityIssue(event.sequence, "event_hash_mismatch", "event hash does not match content"))
            expected = event.sequence + 1
            previous_hash = event.event_hash
        return IntegrityReport(session_id, len(events), events[0].sequence if events else None,
                               events[-1].sequence if events else None, not issues, tuple(issues))
