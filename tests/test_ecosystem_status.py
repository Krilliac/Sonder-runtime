"""GET /v1/sonder/ecosystem document (sonder.runtime.ecosystem/1), key for key."""
from datetime import datetime, timezone
from types import SimpleNamespace

from sonder_runtime.adapters.provider_bindings import ProviderBindings
from sonder_runtime.application.observability import runtime_telemetry as rt
from sonder_runtime.interfaces.http.facades.observatory_routes import ecosystem_document
from sonder_runtime.application.observability.ecosystem_status import (
    ECOSYSTEM_SCHEMA,
    build_ecosystem_status,
    ecosystem_warnings,
)

STATUS_KEYS = {
    "provider", "state", "healthy", "checked_at", "detail", "capabilities", "base_url",
    "version", "api_version", "models", "synthetic", "identity", "telemetry",
    "fallback", "fallback_count",
}


def _bindings(default="openai_compatible", embedding="sonder_inference"):
    tiers = {"fast": "sonder_inference", "general": default, "code": default,
             "reasoning": default, "vision": "sonder_inference"}
    if {default, embedding} <= {"sonder_inference", "openai_compatible"}:
        return ProviderBindings(
            default_generation_provider=default,
            tier_providers=tiers,
            embedding_provider=embedding,
        )
    return SimpleNamespace(
        default_generation_provider=default,
        tier_providers=tiers,
        embedding_provider=embedding,
        fallbacks={},
        status_projection=lambda: {
            "default_generation_provider": default,
            "tier_providers": dict(tiers),
            "embedding_provider": embedding,
            "fallbacks": {},
        },
    )


def _inference_status():
    return {
        "provider": "sonder_inference", "state": "ready", "healthy": True,
        "checked_at": "2026-09-26T10:00:00.000Z", "detail": "", "capabilities": ["chat"],
        "base_url": "http://127.0.0.1:18437", "version": "0.1.0", "api_version": 1,
        "models": ["mock:tiny"], "synthetic": True, "identity": None,
        "telemetry": {
            "discovery_url": "http://127.0.0.1:18437/.well-known/sonder-telemetry",
            "sse_url": "http://127.0.0.1:18437/v1/telemetry/sse",
            "ndjson_url": "http://127.0.0.1:18437/v1/telemetry/ndjson",
        },
        "fallback": None, "fallback_count": 0,
    }


def _build(bindings, gateway, *, export=True, origins=("http://127.0.0.1:4173",)):
    base = "http://127.0.0.1:18435"
    return build_ecosystem_status(
        generated_at="2026-09-26T10:00:00.000Z",
        runtime={"version": "0.9.0", "instance_id": "rt-0123456789ab", "node_id": "host"},
        bindings=bindings,
        gateway=gateway,
        export_enabled=export,
        runtime_stream={
            "discovery_url": base + "/.well-known/sonder-telemetry",
            "sse_url": base + "/v1/observability/events",
            "ndjson_url": base + "/v1/observability/events?format=ndjson",
        },
        stats={"subscribers": 1, "emitted_events": 10, "dropped_events": 0,
               "retained_events": 10, "buffer_capacity": 4096,
               "subscriber_dropped_events": 3},
        observatory_origins=list(origins),
        runtime_base_url=base,
    )


def test_document_matches_contract_section_9_key_for_key():
    bindings = _bindings("sonder_inference")
    gateway = SimpleNamespace(provider_status=lambda: {
        "sonder_inference": _inference_status(),
        "ollama": {"provider": "ollama", "state": "unavailable", "healthy": False},
    })
    document = _build(bindings, gateway)
    assert set(document) == {
        "schema", "generated_at", "runtime", "providers", "observatory",
        "image_generation", "model_tool_policy",
    }
    assert document["schema"] == ECOSYSTEM_SCHEMA
    assert set(document["runtime"]) == {"version", "instance_id", "node_id", "base_url"}
    providers = document["providers"]
    assert set(providers) == {"default_generation_provider", "tier_providers",
                              "embedding_provider", "fallbacks", "status"}
    assert set(providers["tier_providers"]) == {
        "fast", "general", "code", "reasoning", "vision",
        "security", "creative", "draft",
    }
    assert providers["fallbacks"] == {}
    assert set(providers["status"]) == {"sonder_inference"}
    assert set(providers["status"]["sonder_inference"]) == STATUS_KEYS
    observatory = document["observatory"]
    assert set(observatory) == {"export_enabled", "runtime_stream", "stats", "cors_origins",
                                "connect_urls", "warnings"}
    assert set(observatory["runtime_stream"]) == {"discovery_url", "sse_url", "ndjson_url"}
    assert set(observatory["stats"]) == {"subscribers", "emitted_events", "dropped_events",
                                         "retained_events", "buffer_capacity",
                                         "emit_failures"}
    assert observatory["stats"]["emit_failures"] == 0
    assert observatory["connect_urls"] == ["http://127.0.0.1:18435", "http://127.0.0.1:18437"]
    assert any("synthetic" in warning for warning in observatory["warnings"])


def test_per_tier_served_models_pass_through_additively():
    served = {"fast": "qwen3:14b", "general": "qwen3:14b", "code": "qwen3:14b",
              "reasoning": "deepseek-r1:14b", "vision": "qwen3:14b"}
    gateway = SimpleNamespace(provider_status=lambda: {
        "sonder_inference": {**_inference_status(), "tier_models": served},
    })
    document = _build(_bindings("sonder_inference"), gateway)
    assert document["providers"]["status"]["sonder_inference"]["tier_models"] == served
    assert document["schema"] == ECOSYSTEM_SCHEMA


def test_gateway_without_provider_status_reports_unknown():
    document = _build(_bindings(), SimpleNamespace())
    assert document["providers"]["status"] == {
        "openai_compatible": {"provider": "openai_compatible", "state": "unknown"},
        "sonder_inference": {"provider": "sonder_inference", "state": "unknown"},
    }
    assert document["observatory"]["connect_urls"] == ["http://127.0.0.1:18435"]


def test_providers_missing_from_the_report_are_unknown_and_bad_states_are_normalised():
    gateway = SimpleNamespace(provider_status=lambda: {
        "openai_compatible": {"state": "on fire", "healthy": False},
    })
    status = _build(_bindings(), gateway)["providers"]["status"]
    assert status["openai_compatible"]["state"] == "unknown"
    assert status["openai_compatible"]["provider"] == "openai_compatible"
    assert status["sonder_inference"] == {"provider": "sonder_inference", "state": "unknown"}


def test_a_failing_status_surface_is_reported_not_raised():
    def broken():
        raise RuntimeError("boom")

    status = _build(_bindings(), SimpleNamespace(provider_status=broken))["providers"]["status"]
    assert status["sonder_inference"]["state"] == "unknown"
    assert "RuntimeError" in status["sonder_inference"]["detail"]


def test_warnings_cover_embedding_origins_and_legacy_surfaces():
    document = _build(_bindings("sonder_inference", embedding="sonder_inference"),
                      SimpleNamespace(), origins=())
    warnings = " | ".join(document["observatory"]["warnings"])
    assert "SONDER_OBSERVATORY_ORIGINS" in warnings


def test_disabled_export_without_a_status_surface_is_not_found():
    assert _build(_bindings(), SimpleNamespace(), export=False) is None


def test_disabled_export_with_a_status_surface_still_reports_providers():
    gateway = SimpleNamespace(provider_status=lambda: {})
    document = _build(_bindings(), gateway, export=False)
    assert document["observatory"]["export_enabled"] is False
    assert document["observatory"]["runtime_stream"] is None
    assert document["observatory"]["connect_urls"] == []


def test_a_global_origin_does_not_hide_the_missing_observatory_origin():
    """A SONDER_CORS_ORIGINS entry (say the Flutter web app) is not Observatory."""
    document = build_ecosystem_status(
        generated_at=datetime(2026, 9, 26, 10, 0, 0, 123456, tzinfo=timezone.utc),
        runtime={"version": "v", "instance_id": "rt-0123456789ab", "node_id": "h"},
        bindings=_bindings(), gateway=SimpleNamespace(), export_enabled=True,
        runtime_stream=None, stats=None,
        observatory_origins=["http://127.0.0.1:8080"], dedicated_origins=[],
        runtime_base_url="http://127.0.0.1:18435",
    )
    assert document["generated_at"] == "2026-09-26T10:00:00.123Z"
    assert document["observatory"]["cors_origins"] == ["http://127.0.0.1:8080"]
    warnings = " | ".join(document["observatory"]["warnings"])
    assert "no SONDER_OBSERVATORY_ORIGINS entry" in warnings
    assert "http://127.0.0.1:8080" in warnings
    configured = ecosystem_warnings(
        {"embedding_provider": "ollama", "default_generation_provider": "ollama",
         "tier_providers": {}}, {}, export_enabled=True,
        observatory_origins=["http://127.0.0.1:4173"],
        dedicated_origins=["http://127.0.0.1:4173"],
    )
    assert configured == []


def test_bound_provider_warning_names_remaining_ollama_contracts():
    warnings = " | ".join(_build(_bindings(), SimpleNamespace())["observatory"]["warnings"])
    assert "still use Ollama" not in warnings


class _RaisingSink:
    def emit(self, event):
        raise RuntimeError("sink down")


class _ListSink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


def _telemetry(sink):
    return rt.RuntimeTelemetry(
        sink, session_id="rts-0123456789ab", version="0.9.0",
        clock=lambda: datetime(2026, 9, 26, tzinfo=timezone.utc),
    )


def test_emit_failures_counts_sink_exceptions_and_reaches_ecosystem_stats():
    telemetry = _telemetry(_RaisingSink())
    assert telemetry.emit_failures == 0
    telemetry.session_ended(emitted_events=0, dropped_events=0)
    telemetry.session_ended(emitted_events=0, dropped_events=0)
    assert telemetry.emit_failures == 2

    class _Feed:
        instance_id = "rt-0123456789ab"
        node_id = "host"

        def stats(self):
            return {"subscribers": 0, "emitted_events": 5, "dropped_events": 7,
                    "retained_events": 5, "buffer_capacity": 64}

    application = SimpleNamespace(
        provider_bindings=_bindings("sonder_inference"),
        model_gateway=SimpleNamespace(provider_status=lambda: {}),
        telemetry=telemetry,
    )
    document = ecosystem_document(
        application, _Feed(), base="http://127.0.0.1:18435", version="0.9.0",
        generated_at="2026-09-26T10:00:00.000Z", node="host",
        observatory_origins=[], dedicated_origins=[],
        image_generation={}, model_tool_policy={}, env={},
    )
    stats = document["observatory"]["stats"]
    assert stats["emit_failures"] == 2
    # Separate counters: sink exceptions are not producer overflow.
    assert stats["dropped_events"] == 7


def test_emit_failures_is_reported_even_when_export_is_disabled():
    telemetry = _telemetry(_RaisingSink())
    telemetry.session_ended(emitted_events=0, dropped_events=0)
    application = SimpleNamespace(
        provider_bindings=_bindings("sonder_inference"),
        model_gateway=SimpleNamespace(provider_status=lambda: {"sonder_inference": _inference_status()}),
        telemetry=telemetry,
    )
    document = ecosystem_document(
        application, None, base="http://127.0.0.1:18435", version="0.9.0",
        generated_at="2026-09-26T10:00:00.000Z", node="host",
        observatory_origins=[], dedicated_origins=[],
        image_generation={}, model_tool_policy={}, env={},
    )
    assert document["observatory"]["stats"]["emit_failures"] == 1


def test_session_ended_payload_carries_emit_failures():
    sink = _ListSink()
    telemetry = _telemetry(sink)
    telemetry.session_ended(emitted_events=3, dropped_events=1)
    (event,) = sink.events
    assert event.event_code == "session.ended"
    assert event.fields["emit_failures"] == 0
    assert event.fields["dropped_events"] == 1


def test_stats_without_emit_failures_default_to_zero():
    document = _build(_bindings("sonder_inference"), SimpleNamespace(provider_status=lambda: {}))
    assert document["observatory"]["stats"]["emit_failures"] == 0
