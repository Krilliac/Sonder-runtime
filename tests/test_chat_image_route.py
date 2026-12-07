"""Web-chat image requests: plain-language routing and honest no-backend replies.

Regression for a hosted web-chat session (2026-11-30): "image of anything
random" went to tool-less chat, whose model told the user to type ``/image``
themselves; ``/image ...`` then drew a generic procedural scene (moon, hills,
diamonds) unrelated to the prompt, captioned it with the prompt, and appended
an operator note about ``SONDER_IMAGE_API_URL``.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from types import SimpleNamespace

import pytest

import intents
import server
from sonder_runtime.adapters import image_generation
from sonder_runtime.adapters.persistence import session_repository
from sonder_runtime.bootstrap import app as bootstrap_app
from sonder_runtime.interfaces.http import media_routes, serve

DEVELOPER = {"mode": "account", "authorized": True, "api_key": False,
             "account": {"username": "alice", "role": "developer"}}
HOSTED_USER = {"mode": "account", "authorized": True, "api_key": False,
               "account": {"username": "bob", "role": "user"}}
REPORTED_PROMPT = "image of anything random"
NOT_SET_UP = "Image generation isn't set up on this server, so no image was made."
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)
_IMAGE_DATA_URL = (
    "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")
)


def _generated_files(state):
    out_dir = state.out_dir
    return sorted(path.name for path in out_dir.glob("*")) if out_dir.is_dir() else []


def _no_backend(monkeypatch):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "")
    monkeypatch.setenv("SONDER_IMAGE_MODEL", "")


def _fake_backend(monkeypatch, calls):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:11440")
    monkeypatch.setenv("SONDER_IMAGE_MODEL", "sdxl-turbo")
    monkeypatch.setattr(
        image_generation, "_call_openai_image_api",
        lambda _backend, prompt, *, timeout: calls.append(prompt) or (_TINY_PNG, "image/png"),
    )


# 1. Which sentences ask for an image ------------------------------------------

@pytest.mark.parametrize("text, prompt", [
    (REPORTED_PROMPT, "image of anything random"),
    ("Image of anything random.", "Image of anything random"),
    ("an image of a red fox in the snow", "an image of a red fox in the snow"),
    ("picture of a castle at sunset", "picture of a castle at sunset"),
    ("a photo of a cat that is sleeping", "a photo of a cat that is sleeping"),
    ("i want a picture of a dragon", "a picture of a dragon"),
    ("I'd like an image of a lighthouse", "an image of a lighthouse"),
    ("give me an image of a neon city", "an image of a neon city"),
    ("can i get a picture of a mountain lake?", "a picture of a mountain lake"),
    ("draw a cat", "a cat"),
    ("generate a picture of a cat", "a picture of a cat"),
])
def test_plain_language_image_requests_are_classified_for_generation(text, prompt):
    assert intents.classify_image_generation(text) == prompt


@pytest.mark.parametrize("text", [
    "describe this image",
    "what's in the image",
    "what is in this picture?",
    "is this an image of a cat?",
    "image of what?",
    "image of a cat?",
    "image of this",
    "picture of my screen",
    "why is the image of the cat blurry",
    "can you describe the picture of the fox",
    "tell me about the image of god in genesis",
    "look at this image of a cat",
    "i have an image of a cat",
    "image of the dashboard is attached",
    "picture of the error I uploaded",
    "photo of the build failed",
    "the image of the company matters",
    "image of ubuntu 22.04",
    "a docker image of the api",
    "image processing of signals",
    "image of a cat and then save it to the repo",
    "/image a cat",
])
def test_questions_and_statements_about_images_are_not_generation_requests(text):
    assert intents.classify_image_generation(text) is None


# 2. The adapter never draws a stand-in ----------------------------------------

def test_no_backend_raises_and_writes_nothing(monkeypatch, tmp_path):
    _no_backend(monkeypatch)
    with pytest.raises(image_generation.ImageBackendUnavailable):
        image_generation.generate_chat_image("a red fox", state_home=tmp_path)
    with pytest.raises(image_generation.ImageBackendUnavailable):
        image_generation.generate_chat_gif("a red fox", state_home=tmp_path)
    assert not (tmp_path / "generated-images").exists()


def test_model_name_without_an_image_api_is_still_no_backend(monkeypatch, tmp_path):
    # Local Ollama image generation is retired, so a model name alone cannot draw.
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "")
    monkeypatch.setenv("SONDER_IMAGE_MODEL", "sdxl-turbo")
    with pytest.raises(image_generation.ImageBackendUnavailable):
        image_generation.generate_chat_image("a red fox", state_home=tmp_path)
    assert not (tmp_path / "generated-images").exists()


def test_failed_image_api_raises_instead_of_drawing_a_stand_in(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:11440")

    def refuse(_backend, _prompt, *, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(image_generation, "_call_openai_image_api", refuse)
    with pytest.raises(RuntimeError) as raised:
        image_generation.generate_chat_image("a red fox", state_home=tmp_path)
    assert not isinstance(raised.value, image_generation.ImageBackendUnavailable)
    assert list((tmp_path / "generated-images").glob("*")) == []


def test_configured_backend_image_is_captioned_with_the_prompt(monkeypatch, tmp_path):
    calls = []
    _fake_backend(monkeypatch, calls)
    result = image_generation.generate_chat_image("a red fox", state_home=tmp_path)
    assert calls == ["a red fox"]
    assert result.markdown.startswith("![a red fox](" + _IMAGE_DATA_URL + ")")
    assert result.used_fallback is False and result.backend_kind == "openai_api"


def test_gif_stand_in_after_a_backend_failure_is_labelled_and_never_carries_the_prompt(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:11440")

    def refuse(_backend, _prompt, *, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(image_generation, "_call_openai_image_api", refuse)
    result = image_generation.generate_chat_gif("aurora borealis", state_home=tmp_path)
    assert result.used_fallback is True
    alt = result.markdown[2:result.markdown.index("](")]
    assert alt == "Placeholder animation, not generated from your prompt"
    text = image_generation.strip_inline_data_images(result.markdown)
    assert "aurora" not in text.lower().replace(str(tmp_path).lower(), "").split("saved to")[0]
    assert "Placeholder animated GIF" in text
    assert "not generated from your prompt" in text
    assert "Generated animated GIF via" not in text


def test_unavailable_reply_is_worded_for_a_hosted_user(caplog):
    logger = logging.getLogger("test_chat_image_route")
    exc = image_generation.ImageBackendUnavailable("set SONDER_IMAGE_API_URL")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        image_reply = media_routes.format_media_generation_error("image", exc, logger=logger)
        gif_reply = media_routes.format_media_generation_error("gif", exc, logger=logger)
    assert image_reply.startswith(NOT_SET_UP)
    assert gif_reply.startswith("GIF generation isn't set up on this server, so no animation was made.")
    for reply in (image_reply, gif_reply):
        assert "SONDER_" not in reply and "server logs" not in reply and "data:image" not in reply
        assert len(reply) < 200
    # The operator detail is still in the server log.
    assert "SONDER_IMAGE_API_URL" in caplog.text


@pytest.mark.parametrize("kind, exc, expected", [
    ("image", RuntimeError("image API `sdxl` failed (OSError) at D:/secret/path"),
     "Image generation failed on the server, so no image was made. Try again."),
    ("gif", OSError("disk full"),
     "GIF generation failed on the server, so no animation was made. Try again."),
    ("3d", RuntimeError("mesh export crashed"),
     "3D model generation failed on the server, so no model was made. Try again."),
    ("image", ValueError("generated image exceeds inline byte budget (9 > 1 bytes)"),
     "The image came back larger than the inline size budget, so it can't be shown in chat. Try again."),
])
def test_failure_replies_are_worded_for_a_hosted_user_and_keep_the_detail_in_the_log(
    caplog, kind, exc, expected,
):
    logger = logging.getLogger("test_chat_image_route")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        reply = media_routes.format_media_generation_error(kind, exc, logger=logger)
    assert reply == expected
    assert "server logs" not in reply and "configure" not in reply
    assert str(exc) not in reply
    assert type(exc).__name__ in caplog.text


def test_http_failed_image_api_reply_does_not_send_the_user_to_server_logs(
    http_chat, monkeypatch,
):
    monkeypatch.setenv("SONDER_IMAGE_API_URL", "http://127.0.0.1:11440")

    def refuse(_backend, _prompt, *, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(image_generation, "_call_openai_image_api", refuse)

    reply = _post_chat(http_chat.port, "/image a red fox")

    assert reply.startswith("Image generation failed on the server, so no image was made.")
    assert "server logs" not in reply and "data:image" not in reply and "fox" not in reply
    assert _generated_files(http_chat) == []


def test_standing_profile_does_not_claim_image_generation_exists():
    from pathlib import Path

    text = " ".join((Path(serve.__file__).resolve().parents[3] / "system_profile.md")
                    .read_text(encoding="utf-8").split())
    assert "never deny that local image" not in text
    assert "only when this server has an image backend configured" in text
    assert "Never say an image was made" in text


# 3. Attachments and authority at the route ------------------------------------

def _route(prompt, **overrides):
    calls = []
    generator = SimpleNamespace(
        generate_chat_image=lambda p, **kw: calls.append(("image", p))
        or SimpleNamespace(markdown="IMG", model_id="sdxl"),
        generate_chat_gif=lambda p, **kw: calls.append(("gif", p))
        or SimpleNamespace(markdown="GIF", model_id="sdxl"),
    )
    model3d = SimpleNamespace(
        generate_chat_3d_model=lambda p, **kw: calls.append(("3d", p))
        or SimpleNamespace(markdown="3D", model_id="hunyuan3d"),
    )
    kwargs = dict(
        prompt=prompt, model="sonder", allow_media_route=True, explicit_image_model=False,
        intents=intents, image_generation=generator, model3d_generation=model3d,
        logger=logging.getLogger("test_chat_image_route"),
        media_permitted=True,
    )
    kwargs.update(overrides)
    return media_routes.run_chat_media_route(**kwargs), calls


def test_route_generates_for_a_permitted_plain_language_request():
    (reply, model, tier), calls = _route(REPORTED_PROMPT)
    assert (reply, model, tier) == ("IMG", "sdxl", "image")
    assert calls == [("image", REPORTED_PROMPT)]


@pytest.mark.parametrize("prompt", [
    REPORTED_PROMPT, "draw a box around the cat", "make a gif of a cat",
    "generate a 3d model of a lantern",
])
def test_route_never_generates_for_a_turn_that_carries_an_image(prompt):
    (reply, _model, tier), calls = _route(prompt, has_image_attachment=True)
    assert reply is None and tier == "" and calls == []


@pytest.mark.parametrize("prompt", [
    REPORTED_PROMPT, "make a gif of a cat", "generate a 3d model of a lantern",
])
def test_route_never_generates_without_media_permission(prompt):
    (reply, _model, _tier), calls = _route(prompt, media_permitted=False)
    assert reply is None and calls == []
    (refusal, _model, _tier), calls = _route(
        prompt, media_permitted=False, explicit_image_model=True, model="sdxl-turbo",
    )
    assert "developer" in refusal and calls == []


def test_only_the_latest_user_message_counts_as_an_attachment():
    image_part = {"type": "image_url", "image_url": {"url": _IMAGE_DATA_URL}}
    with_image = {"role": "user", "content": [{"type": "text", "text": "what is this?"}, image_part]}
    assert media_routes.request_has_image_attachment([with_image]) is True
    assert media_routes.request_has_image_attachment([
        with_image,
        {"role": "assistant", "content": "A cat."},
        {"role": "user", "content": "image of a dog"},
    ]) is False
    assert media_routes.request_has_image_attachment([{"role": "user", "content": "hi"}]) is False
    assert media_routes.request_has_image_attachment(None) is False


# 4. Through the real HTTP chat route ------------------------------------------

@pytest.fixture
def http_chat(tmp_path, monkeypatch):
    from sonder_runtime.application.session.capture import SessionCaptureService
    from tests.test_serve_auth import _http_server

    repository = session_repository.SQLiteSessionRepository(tmp_path / "http-chat.sqlite")
    capture = SessionCaptureService(repository)
    monkeypatch.setattr(
        bootstrap_app, "default_app",
        lambda: SimpleNamespace(
            session_capture_service=lambda: capture,
            session_repository=lambda: repository,
        ),
    )
    state = SimpleNamespace(
        context=dict(DEVELOPER), model=[], answer="MODEL ANSWER",
        out_dir=tmp_path / "generated-images",
    )
    # The suite shares one state home; give this test its own image folder so
    # "nothing was drawn" is checked against an empty directory.
    monkeypatch.setattr(image_generation, "_output_dir", lambda _state_home: state.out_dir)
    monkeypatch.setattr(serve, "API_KEY", "")
    monkeypatch.setattr(serve, "AUTH_MODE", "local-open")
    monkeypatch.setattr(serve, "REQUIRE_ACCOUNT", False)
    monkeypatch.setattr(serve.Handler, "_request_auth_context", lambda _self: dict(state.context))
    monkeypatch.setattr(serve.admin_auth, "rate_limit", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(serve.admin_auth, "meter_usage", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr(serve._legacy_runtime(), "prewarm_model", lambda _model: None)
    monkeypatch.setattr(serve._legacy_runtime(), "resolve_discovered_model", lambda _model: None)
    monkeypatch.setattr(serve._legacy_runtime(), "chat_web_response", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_handle_intent", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_handle_feedback", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_handle_work_intent", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_server_side_history", lambda _session: [])
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    monkeypatch.setattr(server, "_refresh_live_cloud_tiers", lambda: None)

    def model_answer(prompt, history, *, tier=None, **_kwargs):
        from sonder_runtime.application.session.provider_attempts import dispatch_provider
        state.model.append(prompt)
        return dispatch_provider(
            "ollama", "/api/chat", {"model": tier or "policy-chat"},
            lambda: state.answer,
        )

    monkeypatch.setattr(serve._legacy_runtime(), "answer_with_history", model_answer)
    with _http_server(monkeypatch) as port:
        state.port = port
        yield state


def _post_raw(port, content, session="web-chat"):
    from tests.test_serve_auth import _request

    body = json.dumps({
        "model": "sonder", "session": session,
        "messages": [{"role": "user", "content": content}],
    }).encode("utf-8")
    status, _, payload = _request(
        port, "POST", "/v1/chat/completions", body=body,
        headers={"Content-Type": "application/json"}, timeout=30,
    )
    return status, json.loads(payload)


def _post_chat(port, content, session="web-chat"):
    status, payload = _post_raw(port, content, session)
    assert status == 200, payload
    return payload["choices"][0]["message"]["content"]


def test_http_plain_language_image_request_reaches_the_image_route(http_chat, monkeypatch):
    calls = []
    _fake_backend(monkeypatch, calls)

    reply = _post_chat(http_chat.port, REPORTED_PROMPT)

    assert calls == [REPORTED_PROMPT]
    assert http_chat.model == [], "the request must not fall through to plain chat"
    assert reply.startswith("![image of anything random](" + _IMAGE_DATA_URL + ")")
    # A leaked slash command is "/image" standing alone; the saved-file path in the
    # caption legitimately contains "/image-of-..." on POSIX temp dirs.
    assert not re.search(r"(?<![\w/.-])/image(?![\w-])", reply)
    assert len(_generated_files(http_chat)) == 1


def test_http_plain_language_image_request_without_a_backend_says_so_and_draws_nothing(
    http_chat, monkeypatch,
):
    _no_backend(monkeypatch)

    reply = _post_chat(http_chat.port, REPORTED_PROMPT)

    assert reply.startswith(NOT_SET_UP)
    assert "data:image" not in reply and "![" not in reply
    assert "SONDER_IMAGE_API_URL" not in reply
    assert http_chat.model == []
    assert _generated_files(http_chat) == []


def test_http_slash_image_without_a_backend_says_so_and_draws_nothing(http_chat, monkeypatch):
    _no_backend(monkeypatch)

    reply = _post_chat(http_chat.port, "/image a tiny octopus astronaut on Mars")

    assert reply.startswith(NOT_SET_UP)
    assert "data:image" not in reply and "![" not in reply
    assert "octopus" not in reply, "nothing may be captioned with the prompt"
    assert "SONDER_IMAGE_API_URL" not in reply and "Generated via" not in reply
    assert http_chat.model == []
    assert _generated_files(http_chat) == []


def test_http_slash_gif_without_a_backend_says_so_and_draws_nothing(http_chat, monkeypatch):
    _no_backend(monkeypatch)

    reply = _post_chat(http_chat.port, "/gif neon waves")

    assert reply.startswith("GIF generation isn't set up on this server")
    assert "data:image" not in reply and "neon" not in reply
    assert _generated_files(http_chat) == []


@pytest.mark.parametrize("prompt", [
    "describe this image",
    "what's in the image",
    "is this an image of a cat?",
    "why is the image of the cat blurry",
])
def test_http_questions_about_images_stay_in_chat(http_chat, monkeypatch, prompt):
    calls = []
    _fake_backend(monkeypatch, calls)

    reply = _post_chat(http_chat.port, prompt)

    assert calls == []
    assert http_chat.model == [prompt]
    assert "MODEL ANSWER" in reply
    assert _generated_files(http_chat) == []


def test_http_request_with_an_image_attachment_is_not_routed_to_generation(http_chat, monkeypatch):
    # This endpoint is text-only today: a turn that carries an image is turned
    # away before any route runs.  The route-level guard above covers the day
    # that changes; either way nothing is generated for it.
    calls = []
    _fake_backend(monkeypatch, calls)
    content = [
        {"type": "text", "text": "draw a box around the cat"},
        {"type": "image_url", "image_url": {"url": _IMAGE_DATA_URL}},
    ]

    status, payload = _post_raw(http_chat.port, content)

    assert status == 400
    assert "multimodal content is not supported" in payload["error"]["message"]
    assert calls == []
    assert http_chat.model == []
    assert _generated_files(http_chat) == []


def test_http_user_role_account_never_reaches_the_image_generator(http_chat, monkeypatch):
    calls = []
    _fake_backend(monkeypatch, calls)
    http_chat.context = dict(HOSTED_USER)

    verb_led = "generate an image of a cat"
    natural = _post_chat(http_chat.port, REPORTED_PROMPT, session="u-1")
    explicit = _post_chat(http_chat.port, verb_led, session="u-2")
    slash_status, slash = _post_raw(http_chat.port, "/image a red fox", session="u-3")

    # The plain-language route asks for the same authority /image does.
    assert slash_status == 403
    assert slash["error"]["type"] == "forbidden_command"
    assert calls == []
    assert _generated_files(http_chat) == []
    assert http_chat.model == [REPORTED_PROMPT, verb_led]
    for reply in (natural, explicit):
        assert "MODEL ANSWER" in reply and "data:image" not in reply


# 5. Classifier probes (idioms, questions, code, non-English, ReDoS) & all paths

@pytest.mark.parametrize("text", [
    "picture of health",
    "a picture of health",
    "picture of innocence",
    "picture of perfection",
    "image of perfection",
    "draw a blank",
    "draw a conclusion",
    "draw conclusions from the data",
    "draw the line here",
    "draw a line in the sand",
    "draw a comparison between A and B",
    "draw a parallel between Rome and today",
    "draw attention to the issue",
    "draw a breath",
    "paint a bleak picture",
    "paint the town red",
    "paint yourself into a corner",
    "sketch out a rough plan",
    "illustrate your point with an example",
    "illustrate how TCP works",
    "is that a picture of health?",
    "what is a picture of a cat?",
    "picture of health?",
    "draw a cat?",
    "draw a box in CSS",
    "draw a box in SVG",
    "draw a circle on an HTML5 canvas",
    "draw a rectangle in pygame",
    "draw a box in ASCII",
    "draw a flowchart in mermaid",
    "draw a triangle in OpenGL",
    "draw a chart in matplotlib",
    "draw a box in React",
    "draw a box in Flutter",
    "draw a diagram in LaTeX",
    "draw a UML diagram",
    "dibuja un gato",
    "dessine un chat",
    "ein Bild von einer Katze",
    "猫の絵を描いて",
])
def test_idioms_questions_code_and_non_english_do_not_trigger_image_generation(text):
    assert intents.classify_image_generation(text) is None
    assert intents.classify_gif_generation(text) is None


def test_mixed_english_lead_with_non_english_subject_preserves_unicode():
    assert intents.classify_image_generation("image of 富士山") == "image of 富士山"


def test_image_and_gif_classifiers_resist_100k_redos_inputs():
    adversarial = (
        "please " * 15000 + "x",
        "a " * 50000,
        " " * 100000 + "image of a cat",
        "image of " + "a" * 100000,
        "please " * 80 + "new " * 80 + "x",
        "generate " + "completely random " * 30 + "x",
        "animate " + "a " * 250 + "x",
        "make " + "word " * 100 + "x",
    )
    for sample in adversarial:
        started = time.perf_counter()
        intents.classify_image_generation(sample)
        intents.classify_gif_generation(sample)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.5, f"classifier took {elapsed:.3f}s on len={len(sample)}"


def test_removed_placeholder_and_ollama_image_stubs_are_gone():
    assert not hasattr(image_generation, "_render_assetgen_png")
    assert not hasattr(image_generation, "_call_ollama_image")


def test_http_user_role_account_is_gated_on_streaming_responses_and_all_media_slashes(
    http_chat, monkeypatch,
):
    from tests.test_serve_auth import _request

    calls = []
    _fake_backend(monkeypatch, calls)
    http_chat.context = dict(HOSTED_USER)

    # 1. Streaming /v1/chat/completions: plain-language image, GIF, and explicit image model.
    for idx, (model_name, text, expect_refusal) in enumerate((
        ("sonder", REPORTED_PROMPT, False),
        ("sonder", "make a gif of a cat", False),
        ("sdxl-turbo", "a neon fox", True),
    )):
        body = json.dumps({
            "model": model_name,
            "session": f"stream-u-{idx}",
            "stream": True,
            "messages": [{"role": "user", "content": text}],
        }).encode("utf-8")
        status, _, raw = _request(
            http_chat.port, "POST", "/v1/chat/completions", body=body,
            headers={"Content-Type": "application/json"}, timeout=30,
        )
        if expect_refusal:
            # Main's early gate (#1007): an explicit image model without
            # developer authority is refused 403 before metering or streaming.
            assert status == 403, raw
            assert json.loads(raw)["error"]["type"] == "forbidden_command"
            continue
        assert status == 200, raw
        sse = raw.decode("utf-8", errors="replace")
        assert "data:image" not in sse
        assert "MODEL ANSWER" in sse

    # 2. /v1/responses: plain-language image, GIF, explicit image model, and /image slash.
    for model_name, text, expect_status, expect_refusal in (
        ("sonder", REPORTED_PROMPT, 200, False),
        ("sonder", "make a gif of a cat", 200, False),
        ("sdxl-turbo", "a neon fox", 403, False),
        ("sonder", "/image a red fox", 403, False),
    ):
        body = json.dumps({"model": model_name, "input": text}).encode("utf-8")
        status, _, raw = _request(
            http_chat.port, "POST", "/v1/responses", body=body,
            headers={"Content-Type": "application/json"}, timeout=30,
        )
        assert status == expect_status, raw
        payload = json.loads(raw)
        if expect_status == 403:
            assert payload["error"]["type"] == "forbidden_command"
        else:
            output_text = str(payload.get("output_text") or "")
            assert "data:image" not in output_text
            if expect_refusal:
                assert "developer" in output_text.lower()
            else:
                assert "MODEL ANSWER" in output_text

    # 3. /image, /img, and /gif slash commands all return 403 forbidden_command.
    for cmd in ("/image a red fox", "/img a red fox", "/gif neon waves"):
        status, payload = _post_raw(http_chat.port, cmd, session="slash-u")
        assert status == 403, (cmd, payload)
        assert payload["error"]["type"] == "forbidden_command"

    assert calls == []
    assert _generated_files(http_chat) == []
