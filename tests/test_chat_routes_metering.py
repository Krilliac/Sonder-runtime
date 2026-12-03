"""Tests for charging SaaS monthly usage only after validation and chat-slot admission."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

import admin_auth
import memory_store
from sonder_runtime.interfaces.http.facades import chat_routes
from tests.test_execution_mode_router import _make_chat_harness


def _setup_metered_db(tmp_path, *, limit_tokens: int | None = None):
    db_path = tmp_path / "accounts.db"
    conn = memory_store.connect(str(db_path))
    try:
        admin_auth.register(conn, "owner", "password123")
        admin_auth.register(conn, "alice", "password123")
        admin_auth.set_saas_feature(conn, "usage_metering_enabled", True)
        if limit_tokens is not None:
            admin_auth.set_saas_tier_limit(conn, "free", limit_tokens)
        alice = admin_auth.public_account(conn, "alice")
    finally:
        conn.close()
    return db_path, alice


def _used_tokens(db_path, username: str = "alice") -> int:
    conn = memory_store.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT monthly_count FROM usage_stats WHERE username=?", (username,)
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _configure_harness(db_path, *, developer_authorized: bool = False):
    handler, serve_mod, deps, payloads, _, _, _ = _make_chat_harness(
        developer_authorized=developer_authorized
    )
    serve_mod.admin_auth = admin_auth
    serve_mod.server._open_db = lambda: memory_store.connect(str(db_path))
    deps.context_policy_parse_strict = lambda v: int(v) if str(v).isdigit() else None
    deps.personas_mod.normalize_selection = lambda v: v if v == "auto" else None
    deps.lifecycle_mod.error_envelope = (
        lambda code, msg, corr, retryable=False: {
            "error": {
                "code": code,
                "message": msg,
                "correlation_id": corr,
                "retryable": retryable,
            }
        }
    )
    return handler, serve_mod, deps, payloads


@pytest.mark.parametrize(
    ("bad_fields", "expected_status"),
    [
        ({"stream": "not-a-bool"}, 400),
        ({"stream_options": "not-an-object"}, 400),
        ({"context_size": "not-a-size"}, 400),
        ({"location_hint": "not-a-dict"}, 400),
        ({"persona": "unknown-persona"}, 400),
        ({"execution_mode": "invalid-mode"}, 400),
        ({"execution_mode": "ensemble"}, 403),
        ({"history": "bogus-history"}, 400),
    ],
)
def test_validation_and_policy_rejections_do_not_charge_monthly_usage(
    tmp_path, monkeypatch, bad_fields, expected_status
):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    db_path, alice = _setup_metered_db(tmp_path)
    handler, serve_mod, deps, payloads = _configure_harness(db_path)

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {
            "model": "sonder",
            "messages": [{"role": "user", "content": "Hello"}],
            **bad_fields,
        },
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == expected_status
    assert _used_tokens(db_path) == 0


def test_admission_rejected_503_does_not_charge_monthly_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    db_path, alice = _setup_metered_db(tmp_path)
    handler, serve_mod, deps, payloads = _configure_harness(db_path)

    @contextlib.contextmanager
    def reject_slot(_lifecycle):
        exc = deps.lifecycle_mod.AdmissionRejected("chat capacity full")
        exc.code = "OVERLOADED"
        raise exc
        yield  # pragma: no cover

    deps.acquire_chat_slot = reject_slot

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 503
    assert _used_tokens(db_path) == 0


def test_admitted_request_charges_monthly_usage_and_enforces_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    tokens = admin_auth.CHAT_REQUEST_TOKEN_ESTIMATE
    db_path, alice = _setup_metered_db(tmp_path, limit_tokens=tokens)
    handler, serve_mod, deps, payloads = _configure_harness(db_path)
    inference_calls = []
    orig_prompt = handler._run_streamable_prompt
    handler._run_streamable_prompt = lambda *a, **kw: (
        inference_calls.append(a[0]) or orig_prompt(*a, **kw)
    )

    # First valid, admitted request succeeds and charges one estimate.
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "First turn"}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert payloads[-1][0] == 200
    assert _used_tokens(db_path) == tokens
    assert inference_calls == ["First turn"]

    # Second request exceeds monthly cap -> 429 rate_limit without invoking inference.
    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Second turn"}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )
    assert payloads[-1][0] == 429
    assert payloads[-1][1]["error"]["type"] == "rate_limit"
    assert _used_tokens(db_path) == tokens
    assert inference_calls == ["First turn"]


def _rate_units(db_path, username: str = "alice") -> int:
    conn = memory_store.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM account_rate WHERE username=?",
            (username,),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def _media_harness(db_path, *, developer_authorized: bool):
    from sonder_runtime.application import image_generation

    handler, serve_mod, deps, payloads = _configure_harness(
        db_path, developer_authorized=developer_authorized
    )
    generated: list[tuple[str, str]] = []
    deps.image_generation_mod.is_image_generation_model_name = (
        image_generation.is_image_generation_model_name
    )
    deps.image_generation_mod.generate_chat_image = lambda prompt, model_override="": (
        generated.append((prompt, model_override))
        or SimpleNamespace(markdown="![img](%s)" % prompt, model_id=model_override)
    )
    serve_mod.intents = SimpleNamespace(
        classify_3d_model_generation=lambda _p: None,
        classify_gif_generation=lambda _p: None,
        classify_image_generation=lambda _p: None,
    )
    return handler, serve_mod, deps, payloads, generated


@pytest.mark.parametrize(
    ("request_model", "prompt", "natural"),
    [
        ("sdxl-turbo:latest", "a neon fox", None),
        ("SDXL-Turbo:Latest", "a neon fox", None),
        (
            "sonder",
            "use model SDXL-TURBO:latest: a neon fox",
            {"kind": "model", "model": "SDXL-TURBO:latest", "prompt": "a neon fox"},
        ),
    ],
)
def test_non_developer_image_model_is_forbidden_before_rate_limit_and_meter(
    tmp_path, request_model, prompt, natural
):
    db_path, alice = _setup_metered_db(tmp_path)
    handler, serve_mod, deps, payloads, generated = _media_harness(
        db_path, developer_authorized=False
    )
    if natural is not None:
        serve_mod.server.natural_model_request = lambda _p: dict(natural)
    early_metrics: list[str] = []

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": request_model, "messages": [{"role": "user", "content": prompt}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=early_metrics.append,
        deps=deps,
    )

    assert payloads[-1] == (
        403,
        {
            "error": {
                "message": "developer or admin authentication is required for image generation models",
                "type": "forbidden_command",
            }
        },
    )
    assert early_metrics == ["forbidden_command"]
    assert generated == []
    assert _used_tokens(db_path) == 0
    assert _rate_units(db_path) == 0


def test_developer_image_model_is_still_admitted_and_metered(tmp_path):
    db_path, alice = _setup_metered_db(tmp_path)
    handler, serve_mod, deps, payloads, generated = _media_harness(
        db_path, developer_authorized=True
    )

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sdxl-turbo:latest", "messages": [{"role": "user", "content": "a neon fox"}]},
        {"role": "developer", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 200
    assert generated == [("a neon fox", "sdxl-turbo:latest")]
    assert _used_tokens(db_path) == admin_auth.CHAT_REQUEST_TOKEN_ESTIMATE
    assert _rate_units(db_path) == 1


def test_patching_a_legacy_combined_helper_cannot_move_the_charge_before_admission(
    tmp_path, monkeypatch
):
    """The shipped flow has one path: a module attribute must not select another."""
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))

    def legacy_rate_limit_and_meter(conn, account, account_auth):
        ok, msg = account_auth.rate_limit(conn, account)
        if not ok:
            return ok, msg
        return account_auth.meter_usage(conn, account, account_auth.CHAT_REQUEST_TOKEN_ESTIMATE)

    monkeypatch.setattr(
        chat_routes, "rate_limit_and_meter", legacy_rate_limit_and_meter, raising=False,
    )
    db_path, alice = _setup_metered_db(tmp_path)
    handler, serve_mod, deps, payloads = _configure_harness(db_path)

    @contextlib.contextmanager
    def reject_slot(_lifecycle):
        exc = deps.lifecycle_mod.AdmissionRejected("chat capacity full")
        exc.code = "OVERLOADED"
        raise exc
        yield  # pragma: no cover

    deps.acquire_chat_slot = reject_slot

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=lambda _k: None,
        deps=deps,
    )

    assert payloads[-1][0] == 503
    assert _used_tokens(db_path) == 0
    assert _rate_units(db_path) == 1


def test_meter_refusal_records_one_terminal_metric(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_routes, "run_chat_media_route", lambda **_kw: (None, None, ""))
    db_path, alice = _setup_metered_db(tmp_path, limit_tokens=1)
    handler, serve_mod, deps, payloads = _configure_harness(db_path)
    metrics: list[str] = []
    handler._record_chat_completion_metric = (
        lambda _lifecycle, result, _started: metrics.append(result)
    )

    chat_routes.handle_chat_completions(
        handler,
        serve_mod,
        {"model": "sonder", "messages": [{"role": "user", "content": "Hello"}]},
        {"role": "user", "authorized": True, "account": alice},
        model_operation="chat.completions",
        request_temperature=None,
        facade=None,
        record_early_chat_metric=metrics.append,
        deps=deps,
    )

    assert payloads[-1][0] == 429
    assert metrics == ["rate_limited"]
    assert _used_tokens(db_path) == 0


def test_run_chat_media_route_defaults_to_fail_closed():
    import logging
    from sonder_runtime.interfaces.http.media_routes import run_chat_media_route

    invoked: list[str] = []
    intents = SimpleNamespace(
        classify_3d_model_generation=lambda p: p,
        classify_gif_generation=lambda p: p,
        classify_image_generation=lambda p: p,
    )
    image_gen = SimpleNamespace(
        generate_chat_gif=lambda *_a, **_kw: invoked.append("gif"),
        generate_chat_image=lambda *_a, **_kw: invoked.append("image"),
    )
    model3d_gen = SimpleNamespace(
        generate_chat_3d_model=lambda *_a, **_kw: invoked.append("3d"),
    )

    reply, model, tier = run_chat_media_route(
        prompt="draw a sunset",
        model="sonder",
        allow_media_route=True,
        explicit_image_model=False,
        intents=intents,
        image_generation=image_gen,
        model3d_generation=model3d_gen,
        logger=logging.getLogger("test.media"),
    )
    assert (reply, model, tier) == (None, "sonder", "")
    assert invoked == []

    reply2, model2, tier2 = run_chat_media_route(
        prompt="draw a sunset",
        model="flux-schnell",
        allow_media_route=True,
        explicit_image_model=True,
        intents=intents,
        image_generation=image_gen,
        model3d_generation=model3d_gen,
        logger=logging.getLogger("test.media"),
    )
    assert "requires developer or admin authentication" in (reply2 or "")
    assert (model2, tier2) == ("flux-schnell", "image")
    assert invoked == []
