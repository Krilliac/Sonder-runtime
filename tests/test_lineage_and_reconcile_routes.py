"""HTTP route wiring tests for GET /v1/sonder/lineage and POST /v1/admin/worker-effects/reconcile."""
from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import sonder_runtime.bootstrap.app as bootstrap_app
from sonder_runtime.application.agents.durable_lineage import DurableLineageQuery
from sonder_runtime.application.execution.effect_journal import RecoveryDecision
from sonder_runtime.application.execution.effect_reconciliation import (
    StartupReconciliationReport,
)
from sonder_runtime.application.execution.worker_bindings import (
    EffectReconciliationReport,
    ReconciledEffect,
)
from sonder_runtime.application.ports.jobs import JobIdentity, JobRecord, JobStatus
from sonder_runtime.interfaces.http import serve


class _FakeJobSource:
    def __init__(self, records):
        self._records = tuple(records)

    def all(self, *, limit: int = 1000):
        return self._records[:limit]

    def list(self, *, include_terminal: bool = True, limit: int = 100):
        return self._records[:limit]


class _FakeChildSource:
    def __init__(self, children):
        self._children = tuple(children)

    def list_all(self, *, limit: int = 1000):
        return self._children[:limit]


def _make_job(job_id: str, *, parent_job_id: str | None = None, status: JobStatus = JobStatus.RUNNING,
              operation_id: str = "op-1", revision: int = 2) -> JobRecord:
    return JobRecord(
        identity=JobIdentity(
            job_id=job_id,
            kind="agent.turn",
            operation_id=operation_id,
            idempotency_key=f"idem-{job_id}",
            parent_job_id=parent_job_id,
        ),
        status=status,
        revision=revision,
    )


def _make_child(child_id: str, parent_id: str, *, status: str = "running", revision: int = 1):
    return SimpleNamespace(
        request=SimpleNamespace(child_id=child_id, parent_id=parent_id),
        status=SimpleNamespace(value=status),
        revision=revision,
    )


def _request(
    port: int, method: str, path: str, body: dict | None = None
) -> tuple[int, dict, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers: dict[str, str] = {}
    encoded: bytes | None = None
    if body is not None:
        encoded = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=encoded, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        resp_headers = {
            "Cache-Control": response.getheader("Cache-Control", ""),
            "Retry-After": response.getheader("Retry-After", ""),
        }
        return response.status, json.loads(raw), resp_headers
    finally:
        conn.close()


def _start_server(monkeypatch, application, auth_context):
    monkeypatch.setattr(bootstrap_app, "default_app", lambda **_kwargs: application)
    monkeypatch.setattr(serve, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(serve.Handler, "_auth_rate_limited", lambda _self: False)
    monkeypatch.setattr(serve.Handler, "_request_auth_context", lambda _self: dict(auth_context))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _stop_server(httpd, thread):
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


_ADMIN_CONTEXT = {
    "mode": "account",
    "authorized": True,
    "api_key": False,
    "account": {"username": "operator", "role": "admin"},
}

_MEMBER_CONTEXT = {
    "mode": "account",
    "authorized": True,
    "api_key": False,
    "account": {"username": "member", "role": "member"},
}

_UNAUTH_CONTEXT = {
    "mode": "account",
    "authorized": False,
    "api_key": False,
    "account": None,
}


def test_lineage_route_returns_snapshot_and_supports_filters_and_descendants(monkeypatch):
    query = DurableLineageQuery(
        jobs=_FakeJobSource([
            _make_job("job-root", status=JobStatus.RUNNING, operation_id="op-root", revision=3),
            _make_job("job-child", parent_job_id="job-root", status=JobStatus.SUCCEEDED,
                      operation_id="op-child", revision=5),
            _make_job("job-other", status=JobStatus.FAILED, operation_id="op-other", revision=1),
        ]),
        children=_FakeChildSource([
            _make_child("sub-1", "job-child", status="completed", revision=2),
        ]),
    )
    app = SimpleNamespace(lineage_query=lambda: query, worker_effect_reconciliation=None)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        port = httpd.server_address[1]
        status, body, resp_headers = _request(port, "GET", "/v1/sonder/lineage")
        assert status == 200, body
        assert resp_headers["Cache-Control"] == "no-store"
        assert body["object"] == "lineage"
        assert body["count"] == 4
        by_id = {node["node_id"]: node for node in body["nodes"]}
        assert by_id["job-root"]["depth"] == 0
        assert by_id["job-child"]["parent_id"] == "job-root"
        assert by_id["job-child"]["depth"] == 1
        assert by_id["sub-1"]["root_id"] == "job-root"
        assert by_id["sub-1"]["depth"] == 2
        assert by_id["sub-1"]["kind"] == "subagent"

        status, filtered, _ = _request(
            port, "GET", "/v1/sonder/lineage?root_id=job-root&kind=subagent&limit=10"
        )
        assert status == 200, filtered
        assert [node["node_id"] for node in filtered["nodes"]] == ["sub-1"]

        status, desc, _ = _request(
            port, "GET", "/v1/sonder/lineage?node_id=job-root&include_root=true&max_depth=1"
        )
        assert status == 200, desc
        assert [node["node_id"] for node in desc["nodes"]] == ["job-root", "job-child"]

        status, bad, _ = _request(port, "GET", "/v1/sonder/lineage?unknown=1")
        assert status == 400, bad
        status, bad_combo, _ = _request(
            port, "GET", "/v1/sonder/lineage?node_id=job-root&root_id=job-root"
        )
        assert status == 400, bad_combo
    finally:
        _stop_server(httpd, thread)


@pytest.mark.parametrize(
    ("auth_context", "expected_status"),
    [(_UNAUTH_CONTEXT, 401), (_MEMBER_CONTEXT, 403)],
)
def test_lineage_route_enforces_auth_and_admin_check(monkeypatch, auth_context, expected_status):
    query = DurableLineageQuery()
    app = SimpleNamespace(lineage_query=lambda: query, worker_effect_reconciliation=None)
    httpd, thread = _start_server(monkeypatch, app, auth_context)
    try:
        status, body, _ = _request(httpd.server_address[1], "GET", "/v1/sonder/lineage")
        assert status == expected_status, body
    finally:
        _stop_server(httpd, thread)


def test_lineage_route_fails_closed_when_unavailable(monkeypatch):
    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=None)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        status, body, _ = _request(httpd.server_address[1], "GET", "/v1/sonder/lineage")
        assert status == 503, body
        assert body["error"]["code"] == "LINEAGE_UNAVAILABLE"
    finally:
        _stop_server(httpd, thread)


def test_reconcile_route_runs_worker_effect_reconciliation_for_admin(monkeypatch):
    recorded_kwargs: list[dict] = []

    def reconcile(**limits):
        recorded_kwargs.append(dict(limits))
        return StartupReconciliationReport(
            runs=(
                EffectReconciliationReport(
                    run_id="run-1",
                    worker_id="worker-1",
                    action="resume",
                    decision=RecoveryDecision(run_id="run-1", action="resume"),
                    resolved=(
                        ReconciledEffect(
                            intent_id="intent-1",
                            operation_id="op-1",
                            state="succeeded",
                            detail="verified:test:ref-1",
                        ),
                    ),
                    fenced=(),
                ),
            ),
            foreign_runs=("foreign-run-9",),
            failed_runs=(("run-2", "guard-refused"),),
            truncated=True,
            deferred="",
        )

    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=reconcile)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        port = httpd.server_address[1]
        status, body, resp_headers = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", {"max_runs": 8, "page_limit": 25}
        )
        assert status == 200, body
        assert resp_headers["Cache-Control"] == "no-store"
        assert body["object"] == "worker_effect_reconciliation"
        assert body["summary"] == {
            "runs": 1,
            "resolved": 1,
            "fenced": 0,
            "foreign_runs": 1,
            "failed_runs": 1,
            "truncated": True,
            "deferred": "",
        }
        assert body["foreign_runs"] == ["foreign-run-9"]
        assert body["failed_runs"] == [{"run_id": "run-2", "reason": "guard-refused"}]
        assert recorded_kwargs == [{"max_runs": 8, "page_limit": 25}]

        status, empty_body, _ = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", {}
        )
        assert status == 200, empty_body
        assert recorded_kwargs[-1] == {}

        status, bad, _ = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", {"unknown": 1}
        )
        assert status == 400, bad
    finally:
        _stop_server(httpd, thread)


@pytest.mark.parametrize(
    ("auth_context", "expected_status"),
    [(_UNAUTH_CONTEXT, 401), (_MEMBER_CONTEXT, 403)],
)
def test_reconcile_route_enforces_existing_admin_auth_check(
    monkeypatch, auth_context, expected_status
):
    called = False

    def reconcile(**_limits):
        nonlocal called
        called = True
        return StartupReconciliationReport()

    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=reconcile)
    httpd, thread = _start_server(monkeypatch, app, auth_context)
    try:
        status, body, _ = _request(
            httpd.server_address[1], "POST", "/v1/admin/worker-effects/reconcile", {}
        )
        assert status == expected_status, body
        assert called is False
        if expected_status == 403:
            assert body["error"]["code"] == "FORBIDDEN"
    finally:
        _stop_server(httpd, thread)


def test_reconcile_route_fails_closed_when_unavailable(monkeypatch):
    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=None)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        status, body, _ = _request(
            httpd.server_address[1], "POST", "/v1/admin/worker-effects/reconcile", {}
        )
        assert status == 503, body
        assert body["error"]["code"] == "WORKER_EFFECT_RECONCILIATION_UNAVAILABLE"
    finally:
        _stop_server(httpd, thread)


def test_reconcile_route_enforces_single_flight_admission(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def reconcile(**_limits):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(timeout=10)
        return StartupReconciliationReport()

    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=reconcile)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        port = httpd.server_address[1]
        first_result: list[tuple[int, dict, dict[str, str]]] = []

        def run_first():
            first_result.append(
                _request(port, "POST", "/v1/admin/worker-effects/reconcile", {})
            )

        t1 = threading.Thread(target=run_first, daemon=True)
        t1.start()
        assert entered.wait(timeout=10)

        try:
            busy_status, busy_body, busy_headers = _request(
                port, "POST", "/v1/admin/worker-effects/reconcile", {}
            )
            assert busy_status == 429, busy_body
            assert busy_body["error"]["code"] == "RECONCILIATION_IN_PROGRESS"
            assert busy_headers["Retry-After"] == "1"
            assert busy_headers["Cache-Control"] == "no-store"
        finally:
            release.set()
            t1.join(timeout=10)

        assert len(first_result) == 1
        assert first_result[0][0] == 200, first_result[0][1]

        # After the first pass finishes, the lock is released for subsequent runs.
        after_status, after_body, _ = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", {}
        )
        assert after_status == 200, after_body
        assert calls == 2
    finally:
        _stop_server(httpd, thread)


def test_lineage_and_reconcile_do_not_echo_backend_value_error_details(monkeypatch):
    class _FailingLineage:
        def snapshot(self, *, limit: int = 100):
            raise ValueError("internal /secret/lineage.db failure")

    def failing_reconcile(**_limits):
        raise ValueError("internal /secret/worker-effects.db failure")

    app = SimpleNamespace(
        lineage_query=lambda: _FailingLineage(),
        worker_effect_reconciliation=failing_reconcile,
    )
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        port = httpd.server_address[1]
        lin_status, lin_body, _ = _request(port, "GET", "/v1/sonder/lineage")
        assert lin_status == 400, lin_body
        assert "/secret/" not in lin_body["error"]["message"]

        rec_status, rec_body, _ = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", {}
        )
        assert rec_status == 503, rec_body
        assert "/secret/" not in rec_body["error"]["message"]
    finally:
        _stop_server(httpd, thread)


def test_reconcile_route_does_not_fence_this_hosts_in_flight_intent(monkeypatch, tmp_path):
    """The admin route runs against a real journal while a worker is mid-effect.

    The pass was built for startup, where every INTENT row belongs to a dead
    predecessor.  At runtime this process's own INTENT rows (current epoch)
    are live and must stay INTENT so the worker can still record its outcome.
    """
    from dataclasses import replace

    from sonder_runtime.application.execution.effect_journal import (
        EffectIntent,
        EffectOutcome,
        EffectState,
    )
    from sonder_runtime.platform.config import SonderConfig

    config = SonderConfig()
    config = replace(config, state=replace(
        config.state,
        home=str(tmp_path / "state"),
        workspace_roots=(str(tmp_path / "workspace"),),
    ))
    application = bootstrap_app.build_application(config=config)
    binding = application.process_job_provider()._effect_binding
    journal = binding.journal
    run_id = "runtime:process-jobs-live-route"
    journal.claim_owner(run_id, binding.worker_id, binding.owner_epoch)
    intent = journal.begin(EffectIntent(
        f"{run_id}:process-start:live", run_id, binding.worker_id,
        "process-start:live", binding.scope, binding.owner_epoch,
        "live-start", "c" * 64, "manual",
    ))
    assert journal.get(intent.intent_id).state is EffectState.INTENT

    httpd, thread = _start_server(monkeypatch, application, _ADMIN_CONTEXT)
    try:
        status, body, _ = _request(
            httpd.server_address[1], "POST", "/v1/admin/worker-effects/reconcile", {}
        )
    finally:
        _stop_server(httpd, thread)

    assert status == 200, body
    assert body["summary"]["fenced"] == 0, body
    assert journal.get(intent.intent_id).state is EffectState.INTENT
    journal.outcome(EffectOutcome(
        intent.intent_id, EffectState.COMPLETED, "d" * 64, "receipt-live",
        worker_id=binding.worker_id, owner_epoch=binding.owner_epoch,
    ))
    assert journal.get(intent.intent_id).state is EffectState.COMPLETED


def test_unknown_key_names_are_capped_in_error_messages(monkeypatch):
    app = SimpleNamespace(lineage_query=None, worker_effect_reconciliation=lambda **_k: None)
    httpd, thread = _start_server(monkeypatch, app, _ADMIN_CONTEXT)
    try:
        port = httpd.server_address[1]
        long_key = "k" * 500
        query = "&".join(f"{long_key}{i}=1" for i in range(20))
        lin_status, lin_body, _ = _request(port, "GET", f"/v1/sonder/lineage?{query}")
        assert lin_status == 400, lin_body
        assert long_key not in lin_body["error"]["message"]
        assert len(lin_body["error"]["message"]) < 1000

        payload = {f"{long_key}{i}": 1 for i in range(20)}
        rec_status, rec_body, _ = _request(
            port, "POST", "/v1/admin/worker-effects/reconcile", payload
        )
        assert rec_status == 400, rec_body
        assert long_key not in rec_body["error"]["message"]
        assert len(rec_body["error"]["message"]) < 1000
    finally:
        _stop_server(httpd, thread)


def test_reconcile_route_fences_stale_intent_but_keeps_live_intent_on_same_run(
    monkeypatch, tmp_path
):
    """A crashed predecessor's INTENT is fenced; this host's live INTENT is not."""
    from dataclasses import replace

    from sonder_runtime.application.execution.effect_journal import (
        EffectIntent,
        EffectState,
    )
    from sonder_runtime.platform.config import SonderConfig

    config = SonderConfig()
    config = replace(config, state=replace(
        config.state,
        home=str(tmp_path / "state"),
        workspace_roots=(str(tmp_path / "workspace"),),
    ))
    application = bootstrap_app.build_application(config=config)
    binding = application.process_job_provider()._effect_binding
    journal = binding.journal
    run_id = "runtime:process-jobs-mixed-route"
    stale_epoch = binding.owner_epoch - 1
    journal.claim_owner(run_id, binding.worker_id, stale_epoch)
    stale = journal.begin(EffectIntent(
        f"{run_id}:process-start:stale", run_id, binding.worker_id,
        "process-start:stale", binding.scope, stale_epoch,
        "stale-start", "a" * 64, "manual",
    ))
    journal.claim_owner(run_id, binding.worker_id, binding.owner_epoch)
    live = journal.begin(EffectIntent(
        f"{run_id}:process-start:live", run_id, binding.worker_id,
        "process-start:live", binding.scope, binding.owner_epoch,
        "live-start", "b" * 64, "manual",
    ))

    httpd, thread = _start_server(monkeypatch, application, _ADMIN_CONTEXT)
    try:
        status, body, _ = _request(
            httpd.server_address[1], "POST", "/v1/admin/worker-effects/reconcile", {}
        )
    finally:
        _stop_server(httpd, thread)

    assert status == 200, body
    assert journal.get(stale.intent_id).state is EffectState.UNCERTAIN
    assert journal.get(live.intent_id).state is EffectState.INTENT
