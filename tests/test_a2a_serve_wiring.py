"""Startup prebuild and off-by-default tests for A2A handler wiring in serve.py (R44).

``ServerConfig.a2a_prebuild_handler`` / ``SONDER_A2A_PREBUILD_HANDLER`` controls
only whether ``serve.main()`` pre-builds and registers ``_A2A_REQUEST_HANDLER``
at startup.  It does NOT switch ``POST /a2a`` or
``GET /.well-known/agent-card.json`` off; both routes remain admin-gated and
continue answering via lazy construction when prebuilding is off.
"""
from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from sonder_runtime.application.agent_registry.workbench_review import AgentRegistration
from sonder_runtime.application.jobs.durable_registry import (
    DrainPlan,
    JobRecoveryReport,
)
from sonder_runtime.interfaces.http import background_work, serve
from sonder_runtime.platform import config as runtime_config

_EMPTY_REPORT = JobRecoveryReport(DrainPlan(False, False, (), ()), (), ())


def _make_application(job_records=()):
    jobs_service = SimpleNamespace(
        list=lambda limit=100: tuple(job_records)[:limit],
        get=lambda _job_id: None,
    )
    registry = SimpleNamespace(
        registrations=(
            AgentRegistration("review", "reviewer", "read_only", capabilities=("inspect",)),
        )
    )
    return SimpleNamespace(
        session_http_facade=lambda: object(),
        control_plane_snapshot_service=object(),
        memory_replication=None,
        job_recovery=lambda **_kwargs: _EMPTY_REPORT,
        job_service=lambda: jobs_service,
        agent_registry=lambda: registry,
    )


def _run_serve_main(
    monkeypatch,
    tmp_path,
    application,
    *,
    config=None,
    on_serve_forever=None,
):
    import sonder_runtime.bootstrap.app as bootstrap_app

    coordinator = SimpleNamespace(draining=False, add_flush_hook=lambda _hook: None)
    lifecycle = SimpleNamespace(
        coordinator=coordinator,
        startup=lambda **_kwargs: None,
        begin_ollama_probe=lambda: None,
        stop_probe=lambda: None,
        drain=lambda _reason: None,
    )

    class _Listener:
        def __init__(self, *_args):
            pass

        def serve_forever(self):
            if on_serve_forever is not None:
                on_serve_forever()

        def server_close(self):
            return None

    for name in (
        "_ARTIFACT_TRANSFER_BINDING",
        "_APP_CONTROL_BINDING",
        "_MEMORY_REPLICATION_RECEIVER",
        "_MEMORY_REPLICATION_SERVICE",
        "_SESSION_FACADE",
        "_CONTROL_PLANE_SERVICE",
    ):
        monkeypatch.setattr(serve, name, None)
    monkeypatch.setenv("SONDER_JOBS_DB", str(tmp_path / "jobs.db"))
    monkeypatch.setattr(bootstrap_app, "default_app", lambda **_kwargs: application)
    monkeypatch.setattr(serve, "configure_session_facade", lambda _facade: None)
    monkeypatch.setattr(serve, "configure_control_plane_service", lambda _service: None)
    monkeypatch.setattr(serve, "configure_memory_replication_service", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_detach_memory_replication_route", lambda **_k: None)
    monkeypatch.setattr(serve.sonder_lifecycle, "get", lambda: lifecycle)
    monkeypatch.setattr(serve, "_validate_bind_security", lambda _host, **_kwargs: None)
    monkeypatch.setattr(serve, "_machine_host_names", lambda: None)
    monkeypatch.setattr(serve, "_selected_listener_port", lambda _cfg: 11435)
    monkeypatch.setattr(
        serve,
        "_WORK_RUNNER",
        SimpleNamespace(
            reconcile=lambda: None,
            start_periodic_reconcile=lambda: 0,
            start_periodic_reconcile_logged=lambda _logger: None,
            stop_periodic_reconcile=lambda: None,
        ),
    )
    monkeypatch.setattr(serve, "_register_telemetry_drain", lambda *_a, **_k: False)
    monkeypatch.setattr(serve, "_live_telemetry_application", lambda: None)
    monkeypatch.setattr(serve, "_warn_if_local_open", lambda: None)
    monkeypatch.setattr(serve.command_catalog, "http_slash_tools", lambda: None)
    monkeypatch.setattr(serve.command_catalog, "catalog", lambda: None)
    monkeypatch.setattr(
        serve._legacy_runtime(),
        "runtime_source_update_status",
        lambda refresh=False: "status",
    )
    monkeypatch.setattr(serve.startup_prewarm, "start_default_model_prewarm", lambda **_k: True)
    serve.main(config, _server_factory=_Listener, _close_default_resources=False)


def test_a2a_prebuild_flag_is_off_by_default_in_config_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_A2A_PREBUILD_HANDLER", raising=False)
    assert runtime_config.ServerConfig().a2a_prebuild_handler is False
    loaded = runtime_config.load_config(
        env={"SONDER_STATE_HOME": str(tmp_path)},
    )
    assert loaded.server.a2a_prebuild_handler is False

    opted_in = runtime_config.load_config(
        env={"SONDER_STATE_HOME": str(tmp_path), "SONDER_A2A_PREBUILD_HANDLER": "1"},
    )
    assert opted_in.server.a2a_prebuild_handler is True

    with pytest.raises(runtime_config.ConfigError):
        runtime_config.load_config(
            env={"SONDER_STATE_HOME": str(tmp_path), "SONDER_A2A_PREBUILD_HANDLER": "maybe"},
        )


def test_serve_main_skips_prebuild_by_default_without_disabling_a2a_routes(monkeypatch, tmp_path):
    """When a2a_prebuild_handler is False (default), serve.main() does not pre-build
    _A2A_REQUEST_HANDLER, while POST /a2a and GET /.well-known/agent-card.json remain
    live (admin-gated) whether the flag is set or not."""
    monkeypatch.delenv("SONDER_A2A_PREBUILD_HANDLER", raising=False)
    monkeypatch.delenv("SONDER_A2A_BASE_URL", raising=False)
    monkeypatch.setattr(serve, "A2A_PREBUILD_HANDLER", False)
    monkeypatch.setattr(serve, "_A2A_REQUEST_HANDLER", None)
    monkeypatch.setattr(serve, "HOST", "127.0.0.1")

    configure_calls: list[object] = []
    real_configure = serve.configure_a2a_request_handler

    def spy_configure(handler):
        configure_calls.append(handler)
        return real_configure(handler)

    monkeypatch.setattr(serve, "configure_a2a_request_handler", spy_configure)
    observed: list[object] = []
    route_checks: list[tuple[int, int]] = []
    application = _make_application()

    def check_default_state():
        observed.append(serve._A2A_REQUEST_HANDLER)
        monkeypatch.setattr(serve, "_maybe_live_reload", lambda: None)
        monkeypatch.setattr(serve, "API_KEY", "")
        monkeypatch.setattr(serve, "AUTH_MODE", "local-open")
        monkeypatch.setattr(serve, "REQUIRE_ACCOUNT", False)
        monkeypatch.setattr(serve.Handler, "_auth_rate_limited", lambda _self: False)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            conn.request("GET", "/.well-known/agent-card.json")
            card_resp = conn.getresponse()
            card_status = card_resp.status
            card_resp.read()
            conn.request(
                "POST",
                "/a2a",
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "GetExtendedAgentCard",
                    "params": {},
                }),
                headers={"Content-Type": "application/json"},
            )
            rpc_resp = conn.getresponse()
            rpc_status = rpc_resp.status
            rpc_resp.read()
            conn.close()
            route_checks.append((card_status, rpc_status))
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    _run_serve_main(
        monkeypatch,
        tmp_path,
        application,
        config=None,
        on_serve_forever=check_default_state,
    )

    assert configure_calls == []
    assert observed == [None]
    assert serve._A2A_REQUEST_HANDLER is None
    assert route_checks == [(200, 200)]


def test_serve_main_prebuilds_and_detaches_a2a_handler_when_flag_is_on(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_A2A_BASE_URL", raising=False)
    monkeypatch.setattr(serve, "A2A_PREBUILD_HANDLER", True)
    monkeypatch.setattr(serve, "_A2A_REQUEST_HANDLER", None)
    monkeypatch.setattr(serve, "HOST", "127.0.0.1")

    configure_calls: list[object] = []
    real_configure = serve.configure_a2a_request_handler

    def spy_configure(handler):
        configure_calls.append(handler)
        return real_configure(handler)

    monkeypatch.setattr(serve, "configure_a2a_request_handler", spy_configure)
    observed_during_serve: list[object] = []
    rpc_response: list[tuple[int, dict]] = []
    application = _make_application()

    def exercise_live_handler():
        observed_during_serve.append(serve._A2A_REQUEST_HANDLER)
        assert callable(serve._A2A_REQUEST_HANDLER)
        monkeypatch.setattr(serve, "_maybe_live_reload", lambda: None)
        monkeypatch.setattr(serve, "API_KEY", "")
        monkeypatch.setattr(serve, "AUTH_MODE", "local-open")
        monkeypatch.setattr(serve, "REQUIRE_ACCOUNT", False)
        monkeypatch.setattr(serve.Handler, "_auth_rate_limited", lambda _self: False)
        # Ensure POST /a2a uses the pre-built _A2A_REQUEST_HANDLER rather than rebuilding.
        monkeypatch.setattr(
            serve,
            "build_application_a2a_handler",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("unexpected rebuild")),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            conn.request(
                "POST",
                "/a2a",
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "GetExtendedAgentCard",
                    "params": {},
                }),
                headers={"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            rpc_response.append((response.status, json.loads(response.read())))
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    _run_serve_main(
        monkeypatch,
        tmp_path,
        application,
        config=None,
        on_serve_forever=exercise_live_handler,
    )

    assert len(configure_calls) == 2
    assert callable(configure_calls[0])
    assert configure_calls[1] is None
    assert observed_during_serve == [configure_calls[0]]
    assert serve._A2A_REQUEST_HANDLER is None
    assert len(rpc_response) == 1
    status, body = rpc_response[0]
    assert status == 200, body
    assert body["result"]["agentCard"]["url"] == "http://127.0.0.1:11435/a2a"
    assert body["result"]["agentCard"]["skills"][0]["id"] == "review"


def test_serve_main_honors_typed_config_prebuild_flag_and_preserves_custom_handler(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("SONDER_A2A_PREBUILD_HANDLER", raising=False)
    monkeypatch.setattr(serve, "A2A_PREBUILD_HANDLER", False)
    monkeypatch.setattr(serve, "_A2A_REQUEST_HANDLER", None)
    monkeypatch.setattr(serve, "HOST", "127.0.0.1")

    def fake_apply_typed(cfg):
        serve.A2A_PREBUILD_HANDLER = bool(cfg.server.a2a_prebuild_handler)

    monkeypatch.setattr(serve, "configure_typed_config", fake_apply_typed)

    enabled_cfg = runtime_config.SonderConfig(
        server=runtime_config.ServerConfig(
            host="127.0.0.1", port=11435, a2a_prebuild_handler=True,
        ),
    )
    seen_enabled: list[object] = []
    _run_serve_main(
        monkeypatch,
        tmp_path,
        _make_application(),
        config=enabled_cfg,
        on_serve_forever=lambda: seen_enabled.append(serve._A2A_REQUEST_HANDLER),
    )
    assert len(seen_enabled) == 1 and callable(seen_enabled[0])
    assert serve._A2A_REQUEST_HANDLER is None

    # A caller-injected handler is never overwritten or cleared by serve.main().
    def custom(_method, _params):
        return {"ok": True}

    serve.configure_a2a_request_handler(custom)
    try:
        seen_custom: list[object] = []
        _run_serve_main(
            monkeypatch,
            tmp_path,
            _make_application(),
            config=enabled_cfg,
            on_serve_forever=lambda: seen_custom.append(serve._A2A_REQUEST_HANDLER),
        )
        assert seen_custom == [custom]
        assert serve._A2A_REQUEST_HANDLER is custom
    finally:
        serve.configure_a2a_request_handler(None)


def test_typed_config_binds_prebuild_flag_into_serve_module():
    snapshot = {name: value for name, value in vars(serve).items() if name.isupper()}
    try:
        serve.A2A_PREBUILD_HANDLER = False
        serve.configure_typed_config(runtime_config.SonderConfig(
            server=runtime_config.ServerConfig(
                host="127.0.0.1", port=11435, a2a_prebuild_handler=True,
            ),
        ))
        assert serve.A2A_PREBUILD_HANDLER is True
    finally:
        for name, value in snapshot.items():
            setattr(serve, name, value)


def test_handle_background_work_request_is_retained():
    assert callable(background_work.handle_background_work_request)
