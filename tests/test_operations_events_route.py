"""GET /v1/observability/operations-events: recorded events, auth, limits, redaction."""
from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

import sonder_runtime.bootstrap.app as bootstrap_app
import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.adapters.operations_events_reader import operations_events_reader
from sonder_runtime.adapters.persistence.operations_store import OperationsStore
from sonder_runtime.interfaces.http.facades.operations_events import (
    dispatch_operations_events_route,
)
from sonder_runtime.platform.logging import Redactor

ROUTE = "/v1/observability/operations-events"
SECRET = "hunter2-very-secret-value"


@pytest.fixture
def store(tmp_path):
    return OperationsStore(str(tmp_path / "operations.db"), redactor=Redactor(secret_values=[SECRET]))


def _record(store, count):
    for index in range(count):
        store.record_event(
            component="test", event_code=f"test.event.{index}", summary=f"event {index}",
            detail={"index": index},
        )


def _insert_raw(store, rows):
    with sqlite3.connect(store._db_path) as conn:
        for event_id, occurred in rows:
            conn.execute(
                "INSERT INTO operation_event (event_id, occurred_at_utc, component,"
                " event_code, severity, summary, detail_json, redaction_version)"
                " VALUES (?, ?, 'c', 'x', 'INFO', 's', '{}', 1)",
                (event_id, occurred),
            )


FIXED_ROWS = [
    ("evt_d", "2024-01-01T00:00:03Z"),
    ("evt_b", "2024-01-01T00:00:02Z"),
    ("evt_a", "2024-01-01T00:00:02Z"),
    ("evt_c", "2024-01-01T00:00:02Z"),
    ("evt_e", "2024-01-01T00:00:01Z"),
]
EXPECTED_ORDER = ["evt_d", "evt_a", "evt_b", "evt_c", "evt_e"]


def test_store_pages_newest_first_without_overlap(store):
    _insert_raw(store, FIXED_ROWS)
    everything, none_left = store.list_events(10)
    assert [e.event_id for e in everything] == EXPECTED_ORDER and none_left is None
    seen = []
    cursor = None
    while True:
        page, cursor = store.list_events(2, cursor)
        seen.extend(e.event_id for e in page)
        if cursor is None:
            break
    assert seen == EXPECTED_ORDER
    with pytest.raises(ValueError):
        store.list_events(2, "garbage")


def test_store_redacts_rows_on_read_even_if_written_unredacted(store):
    with sqlite3.connect(store._db_path) as conn:
        conn.execute(
            "INSERT INTO operation_event (event_id, occurred_at_utc, component,"
            " event_code, severity, summary, detail_json, redaction_version)"
            " VALUES ('evt_raw', '2020-01-01T00:00:00Z', 'c', 'x', 'INFO', ?, ?, 0)",
            (f"leaked {SECRET}", json.dumps({"token": SECRET})),
        )
    events, _ = store.list_events(10)
    assert SECRET not in events[0].summary
    assert SECRET not in json.dumps(events[0].detail)


def test_facade_limit_method_and_unavailable():
    seen = []

    def reader(*, limit, cursor):
        seen.append((limit, cursor))
        return {"events": [], "next_cursor": None}

    ok = dispatch_operations_events_route(reader, "GET", ROUTE, {"limit": ["7"], "cursor": ["a|b"]})
    assert ok.status_code == 200 and ok.body["limit"] == 7 and seen == [(7, "a|b")]

    def misshapen(*, limit, cursor):
        return {"not_events": []}

    assert dispatch_operations_events_route(misshapen, "GET", ROUTE).status_code == 500
    assert dispatch_operations_events_route(reader, "POST", ROUTE).status_code == 405
    for bad in ("0", "201", "x"):
        assert dispatch_operations_events_route(reader, "GET", ROUTE, {"limit": [bad]}).status_code == 400
    assert dispatch_operations_events_route(None, "GET", ROUTE).status_code == 503
    assert dispatch_operations_events_route(reader, "GET", "/other") is None


def _serve(monkeypatch, store):
    app = SimpleNamespace(
        operations_events_page=operations_events_reader(Redactor(), store_factory=lambda **_: store)
    )
    monkeypatch.setattr(ts, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(bootstrap_app, "default_app", lambda *a, **k: app)
    httpd = ts.ThreadingHTTPServer(("127.0.0.1", 0), ts.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _get(port, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request("GET", path, headers=headers or {})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response.status, body


@pytest.fixture
def served(monkeypatch, store):
    monkeypatch.setattr(ts, "API_KEY", "deployment-key")
    monkeypatch.setattr(ts, "AUTH_MODE", "api-key")
    monkeypatch.setattr(ts, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(ts.Handler, "_auth_rate_limited", lambda self: False)
    httpd, thread = _serve(monkeypatch, store)
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


AUTH = {"Authorization": "Bearer deployment-key"}


def test_route_refuses_unauthenticated(served, store):
    _record(store, 1)
    status, _ = _get(served, ROUTE)
    assert status == 401


def test_route_returns_recorded_events_and_respects_limit(served, store):
    _record(store, 5)
    status, body = _get(served, ROUTE, AUTH)
    assert status == 200
    payload = json.loads(body)
    assert payload["object"] == "operations_events"
    assert len(payload["events"]) == 5
    assert {e["event_code"] for e in payload["events"]} == {f"test.event.{i}" for i in range(5)}
    status, body = _get(served, ROUTE + "?limit=2", AUTH)
    limited = json.loads(body)
    assert status == 200 and len(limited["events"]) == 2 and limited["next_cursor"]
    status, body = _get(served, ROUTE + "?limit=2&cursor=" + limited["next_cursor"].replace("|", "%7C"), AUTH)
    assert len(json.loads(body)["events"]) == 2
    assert _get(served, ROUTE + "?limit=0", AUTH)[0] == 400


def test_route_orders_newest_first_with_id_ascending_ties(served, store):
    _insert_raw(store, FIXED_ROWS)
    status, body = _get(served, ROUTE, AUTH)
    assert status == 200
    assert [e["event_id"] for e in json.loads(body)["events"]] == EXPECTED_ORDER
    status, body = _get(served, ROUTE + "?limit=2", AUTH)
    first = json.loads(body)
    cursor = first["next_cursor"].replace("|", "%7C")
    status, body = _get(served, ROUTE + "?limit=3&cursor=" + cursor, AUTH)
    assert [e["event_id"] for e in first["events"]] == EXPECTED_ORDER[:2]
    assert [e["event_id"] for e in json.loads(body)["events"]] == EXPECTED_ORDER[2:]


def test_route_rejects_malformed_and_oversized_cursor(served, store):
    _record(store, 2)
    assert _get(served, ROUTE + "?cursor=garbage", AUTH)[0] == 400
    assert _get(served, ROUTE + "?cursor=" + "a" * 129, AUTH)[0] == 400


def test_route_forbids_authenticated_non_admin(served, store, monkeypatch):
    _record(store, 1)
    context = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "reader", "role": "user"}}
    monkeypatch.setattr(ts.Handler, "_request_auth_context", lambda self: context)
    status, body = _get(served, ROUTE, AUTH)
    assert status == 403
    assert b"hunter2" not in body and b"event_code" not in body


def test_route_in_both_mode_needs_an_account_besides_the_key(served, store, monkeypatch):
    _record(store, 1)
    monkeypatch.setattr(ts, "AUTH_MODE", "both")
    status, _ = _get(served, ROUTE, AUTH)
    assert status == 401
