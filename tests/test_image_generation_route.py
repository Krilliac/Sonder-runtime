"""Tests for dedicated image-model routing, inline PNG replies, and SSE chunking."""
from __future__ import annotations

import base64
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import intents
from sonder_runtime.adapters import image_generation
from sonder_runtime.interfaces.http import live_stream


# Minimal valid 1x1 red PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)


class _FakeResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeHandler:
    def __init__(self):
        self.wfile = io.BytesIO()


class ImageIntentTests(unittest.TestCase):
    def test_matches_direct_image_prompts(self):
        for text in (
            "generate a random image",
            "please generate me an image of a neon skyline",
            "Can you draw a cute robot holding coffee?",
            "create a cyberpunk wallpaper",
            "paint an oil painting of misty mountains",
            "render a 3d illustration of a glowing crystal",
            "make me a picture of a cat in space",
        ):
            result = intents.classify_image_generation(text)
            self.assertIsNotNone(result, f"expected match for {text!r}")

    def test_rejects_code_file_and_question_prompts(self):
        for text in (
            "how do I generate a random image in python?",
            "write a python script to generate a random image",
            "create an image gallery component in flutter",
            "fix the image rendering bug in markdown.dart",
            "generate a diagram and save it to docs/arch.svg",
            "build a shader that renders a sunset scene",
            "explain what diffusion models do",
            "/image neon cat",
        ):
            result = intents.classify_image_generation(text)
            self.assertIsNone(result, f"expected None for {text!r}, got {result!r}")


class ImageModelDiscoveryTests(unittest.TestCase):
    def test_identifies_image_models_and_excludes_vision_or_chat(self):
        self.assertTrue(image_generation.is_image_generation_model_name("x/z-image-turbo"))
        self.assertTrue(image_generation.is_image_generation_model_name("x/flux2-klein:latest"))
        self.assertTrue(image_generation.is_image_generation_model_name("sdxl-turbo:latest"))
        self.assertTrue(image_generation.is_image_generation_model_name("stable-diffusion-3.5"))
        self.assertFalse(image_generation.is_image_generation_model_name("qwen3-vl:8b-instruct"))
        self.assertFalse(image_generation.is_image_generation_model_name("llava:13b"))
        self.assertFalse(image_generation.is_image_generation_model_name("moondream:latest"))
        self.assertFalse(image_generation.is_image_generation_model_name("llama-mesh:latest"))
        self.assertFalse(image_generation.is_image_generation_model_name("qwen3-coder:30b"))
        self.assertFalse(image_generation.is_image_generation_model_name("nomic-embed-text"))

    def test_discovered_ollama_image_model_is_not_a_backend(self):
        # Local Ollama /api/generate image synthesis is retired; without
        # SONDER_IMAGE_API_URL nothing can draw, and no stand-in is drawn.
        def fake_open_url(req, timeout=30, **_kwargs):
            return _FakeResponse({
                "models": [
                    {"name": "qwen3-vl:8b-instruct"},
                    {"name": "x/z-image-turbo:latest"},
                    {"name": "qwen3:14b"},
                ]
            })

        with TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"SONDER_IMAGE_API_URL": "", "SONDER_IMAGE_MODEL": ""}, clear=False), \
                 mock.patch.object(image_generation.ollama_endpoint, "open_url", side_effect=fake_open_url):
                with self.assertRaises(image_generation.ImageBackendUnavailable):
                    image_generation.generate_chat_image(
                        "neon cyberpunk fox",
                        state_home=tmp,
                        ollama_endpoints=("http://127.0.0.1:11434",),
                    )
            self.assertFalse((Path(tmp) / "generated-images").exists())

    def test_no_image_backend_raises_instead_of_drawing_a_placeholder(self):
        def fake_open_url(req, timeout=30, **_kwargs):
            return _FakeResponse({"models": [{"name": "qwen3-vl:8b-instruct"}, {"name": "sonder:latest"}]})

        with TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"SONDER_IMAGE_API_URL": "", "SONDER_IMAGE_MODEL": ""}, clear=False), \
                 mock.patch.object(image_generation.ollama_endpoint, "open_url", side_effect=fake_open_url):
                with self.assertRaises(image_generation.ImageBackendUnavailable) as raised:
                    image_generation.generate_chat_image(
                        "a random image",
                        state_home=tmp,
                        ollama_endpoints=("http://127.0.0.1:11434",),
                    )
            # The exception carries the operator detail; chat surfaces reword it.
            self.assertIn("SONDER_IMAGE_API_URL", str(raised.exception))
            self.assertIsInstance(raised.exception, RuntimeError)
            self.assertFalse((Path(tmp) / "generated-images").exists())

    def test_uses_default_home_when_state_home_omitted(self):
        with TemporaryDirectory() as tmp:
            image_generation.runtime_paths.configure_home(tmp)
            try:
                with mock.patch.dict(
                    os.environ,
                    {"SONDER_IMAGE_API_URL": "http://127.0.0.1:11440", "SONDER_IMAGE_MODEL": "sdxl-turbo"},
                    clear=False,
                ), mock.patch.object(
                    image_generation, "_call_openai_image_api", return_value=(_TINY_PNG, "image/png"),
                ):
                    result = image_generation.generate_chat_image("a random image")
                self.assertFalse(result.used_fallback)
                self.assertTrue(Path(result.saved_path).is_relative_to(Path(tmp) / "generated-images"))
            finally:
                image_generation.runtime_paths.reset_home()


class StreamChunkingTests(unittest.TestCase):
    def test_large_inline_image_content_is_chunked_into_bounded_sse_lines(self):
        handler = _FakeHandler()

        def fake_chunk(iid, model, delta, **_kwargs):
            return "data: " + json.dumps({
                "id": f"chatcmpl-{iid}",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": delta}],
            }) + "\n\n"

        big_content = "![img](data:image/png;base64," + ("A" * 200_000) + ")"
        ok = live_stream.write_stream_body(
            handler, fake_chunk, "img123", "sonder", big_content, 12, None, None, None,
        )
        self.assertTrue(ok)
        raw = handler.wfile.getvalue().decode("utf-8")
        lines = [line for line in raw.splitlines() if line.startswith("data: ")]
        # Must emit multiple content chunks + terminal frame + [DONE]
        self.assertGreaterEqual(len(lines), 5)
        assembled = []
        for line in lines:
            self.assertLess(len(line), 80_000, "each SSE line must stay well under 1 MiB")
            payload = line[6:]
            if payload == "[DONE]":
                continue
            obj = json.loads(payload)
            delta = obj["choices"][0]["delta"]
            if "content" in delta:
                assembled.append(delta["content"])
        self.assertEqual("".join(assembled), big_content)


class InlineImageContextAccountingTests(unittest.TestCase):
    def test_strip_inline_data_images_replaces_large_base64_payloads(self):
        big_md = (
            "![retro synthwave desert](data:image/png;base64,"
            + ("A" * 600_000)
            + ")\n\nGenerated via `sdxl-turbo` (512x512)."
        )
        cleaned = image_generation.strip_inline_data_images(big_md)
        self.assertNotIn("data:image/", cleaned)
        self.assertIn("[Generated image: retro synthwave desert]", cleaned)
        self.assertIn("Generated via `sdxl-turbo` (512x512).", cleaned)
        self.assertLess(len(cleaned), 200)


class ImageHardeningTests(unittest.TestCase):
    def test_call_openai_image_api_refuses_302_and_307_redirects(self):
        import http.server
        import threading
        import urllib.error

        target_hits: list[str] = []

        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                target_hits.append(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self):
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_a):
                pass

        target_srv = http.server.HTTPServer(("127.0.0.1", 0), _TargetHandler)
        target_port = target_srv.server_address[1]
        threading.Thread(target=target_srv.serve_forever, daemon=True).start()

        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                # Drain the request body before replying. Closing with unread request
                # bytes makes Windows reset the socket, and the client then raised
                # ConnectionAbortedError (WinError 10053) instead of the HTTPError
                # this test asserts, under load.
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                code = 307 if self.path.endswith("307") else 302
                self.send_response(code)
                self.send_header("Location", f"http://127.0.0.1:{target_port}/secret")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_a):
                pass

        redir_srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        redir_port = redir_srv.server_address[1]
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()

        try:
            for suffix, expected_code in (("302", 302), ("307", 307)):
                backend = image_generation.ImageBackend(
                    kind="openai_api",
                    model="sdxl",
                    endpoint=f"http://127.0.0.1:{redir_port}/{suffix}",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    image_generation._call_openai_image_api(backend, "a fox", timeout=5.0)
                self.assertEqual(ctx.exception.code, expected_code)
            self.assertEqual(target_hits, [])
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

    def test_fit_inline_budget_rejects_oversize_bytes_when_pillow_unavailable(self):
        oversize = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (image_generation.MAX_INLINE_IMAGE_BYTES + 1024))
        with mock.patch.dict("sys.modules", {"PIL": None, "PIL.Image": None}):
            with self.assertRaisesRegex(ValueError, "inline byte budget"):
                image_generation._fit_inline_budget(oversize, "image/png")

    def test_generated_images_disk_quota_evicts_oldest_files(self):
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            old_img = out_dir / "old.png"
            new_img = out_dir / "new.png"
            old_img.write_bytes(b"A" * 400)
            os.utime(old_img, (1_000_000, 1_000_000))
            new_img.write_bytes(b"B" * 300)
            evicted = image_generation._enforce_generated_images_quota(
                out_dir, max_bytes=500, protect={new_img},
            )
            self.assertEqual(evicted, 1)
            self.assertFalse(old_img.exists())
            self.assertTrue(new_img.is_file())

    def test_memory_store_estimate_ignores_base64_image_bytes(self):
        from sonder_runtime.adapters import memory_store

        big_reply = "![cyberpunk city](data:image/png;base64," + ("B" * 700_000) + ")\nDone."
        tokens_in, tokens_out = memory_store.estimate_interaction_tokens(
            "generate an image of a cyberpunk city", "", big_reply,
        )
        self.assertLess(tokens_in, 50)
        self.assertLess(tokens_out, 50)

    def test_context_health_ignores_base64_image_bytes(self):
        from sonder_runtime.application.context_health import (
            ContextHealthService,
            ContextHealthSettings,
            ContextMemorySnapshot,
        )

        class _Id:
            def session(self, v): return v or "s1"
            def project(self, v): return v or "default"

        class _Repo:
            def snapshot(self, s, p, limit):
                big = "![lighthouse](data:image/png;base64," + ("C" * 700_000) + ")\nSaved."
                return ContextMemorySnapshot(
                    turns=(("draw a lighthouse", big), ("draw a city", big)),
                    total_turns=2,
                )

        class _Policy:
            def policy(self, req):
                return {"requested": 32768, "native": 32768, "native_max": 32768, "virtual_max": 32768, "mode": "native", "virtual": False}

        class _Metrics:
            def tokens(self, v): return (len(v) + 3) // 4
            def tokens_from_chars(self, c): return (c + 3) // 4
            def bar(self, r): return ""

        svc = ContextHealthService(
            identity=_Id(), repository=_Repo(), policy=_Policy(), metrics=_Metrics(),
            settings=ContextHealthSettings(requested_context=32768, max_turns=20, db_path="", state_home=""),
        )
        snap = svc.snapshot("s1", "default")
        self.assertLess(snap["estimated_tokens"], 100)
        self.assertEqual(snap["status"], "healthy")

    def test_remote_image_api_requires_cloud_opt_in_and_operation_context(self):
        from sonder_runtime.application.context import bind_operation_context, local_owner_context

        called = []

        def _forbid_network(*_args, **_kwargs):
            called.append(True)
            raise AssertionError("network must not be contacted without cloud consent")

        with TemporaryDirectory() as tmp:
            env_no_cloud = {
                "SONDER_IMAGE_API_URL": "https://images.example.com/v1",
                "SONDER_IMAGE_MODEL": "flux-schnell",
                "SONDER_ALLOW_CLOUD": "",
            }
            with mock.patch.dict(os.environ, env_no_cloud, clear=False), \
                 mock.patch.object(image_generation.urllib.request, "build_opener", side_effect=_forbid_network):
                with self.assertRaisesRegex(PermissionError, "SONDER_ALLOW_CLOUD"):
                    image_generation.generate_chat_image("a red fox", state_home=tmp)
                with self.assertRaisesRegex(PermissionError, "SONDER_ALLOW_CLOUD"):
                    image_generation.generate_chat_gif("a red fox", state_home=tmp)
                backend = image_generation.discover_image_backend()
                with self.assertRaisesRegex(PermissionError, "SONDER_ALLOW_CLOUD"):
                    image_generation._call_openai_image_api(backend, "a red fox", timeout=5.0)
            self.assertEqual(called, [])

            env_cloud = dict(env_no_cloud, SONDER_ALLOW_CLOUD="1")
            local_only_ctx = local_owner_context(correlation_id="m05-01-local", cloud_allowed=False)
            with mock.patch.dict(os.environ, env_cloud, clear=False), \
                 bind_operation_context(local_only_ctx), \
                 mock.patch.object(image_generation.urllib.request, "build_opener", side_effect=_forbid_network):
                with self.assertRaisesRegex(PermissionError, "cloud_allowed"):
                    image_generation.generate_chat_image("a red fox", state_home=tmp)
                with self.assertRaisesRegex(PermissionError, "cloud_allowed"):
                    image_generation.generate_chat_gif("a red fox", state_home=tmp)
            self.assertEqual(called, [])

            cloud_ctx = local_owner_context(correlation_id="m05-01-cloud", cloud_allowed=True)
            fake_payload = {"data": [{"b64_json": base64.b64encode(_TINY_PNG).decode("ascii")}]}

            class _FakeOpener:
                def open(self, _req, timeout=None):
                    return _FakeResponse(fake_payload)

            with mock.patch.dict(os.environ, env_cloud, clear=False), \
                 bind_operation_context(cloud_ctx), \
                 mock.patch.object(image_generation.urllib.request, "build_opener", return_value=_FakeOpener()):
                result = image_generation.generate_chat_image("a red fox", state_home=tmp)
            self.assertFalse(result.used_fallback)


if __name__ == "__main__":
    unittest.main()
