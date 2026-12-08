"""Regression tests for M05-13: scripts/npu_provision_embedder.py supply-chain hardening."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

pytestmark = pytest.mark.unit

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "npu_provision_embedder.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("npu_provision_embedder_under_test", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_provision_refuses_unpinned_main_and_missing_digests(monkeypatch, tmp_path):
    mod = _load_module()
    net_calls: list[str] = []
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, *a, **kw: net_calls.append(getattr(req, "full_url", str(req))),
    )
    monkeypatch.setattr(
        mod, "verify_equivalence",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not load native ONNX")),
    )

    # Default invocation without --revision / --model-sha256 / --tokenizer-sha256 must fail closed.
    monkeypatch.setattr("sys.argv", ["npu_provision_embedder.py", "--manifest-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code != 0
    assert net_calls == []

    # Mutable branch name like --revision main must be rejected.
    monkeypatch.setattr(
        "sys.argv",
        [
            "npu_provision_embedder.py",
            "--manifest-dir", str(tmp_path),
            "--revision", "main",
            "--model-sha256", "a" * 64,
            "--tokenizer-sha256", "b" * 64,
        ],
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code != 0
    assert net_calls == []


def test_download_verifies_sha256_before_publishing_and_enforces_size_and_redirect_policy(tmp_path):
    mod = _load_module()
    good_bytes = b"fake-onnx-model-bytes"
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    bad_sha = "0" * 64

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _Opener:
        def __init__(self, payload: bytes):
            self._payload = payload

        def open(self, req, timeout=None):
            return _Resp(self._payload)

    dest = tmp_path / "embedder.onnx"
    # Mismatched digest must raise and leave no file at dest.
    with mock.patch.object(mod, "_build_download_opener", return_value=_Opener(good_bytes)):
        with pytest.raises(ValueError, match="sha256|digest"):
            mod._download(
                "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/" + ("a" * 40) + "/onnx/model.onnx",
                dest,
                expected_sha256=bad_sha,
                max_bytes=1024,
            )
    assert not dest.exists()

    # Oversized payload must raise and leave no file at dest.
    with mock.patch.object(mod, "_build_download_opener", return_value=_Opener(b"X" * 2048)):
        with pytest.raises(ValueError, match="exceeds|size|limit"):
            mod._download(
                "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/" + ("a" * 40) + "/onnx/model.onnx",
                dest,
                expected_sha256=good_sha,
                max_bytes=1024,
            )
    assert not dest.exists()

    # Non-HTTPS redirect or untrusted host redirect must be refused by redirect handler.
    handler = mod._HttpsHfRedirectHandler()
    req = urllib.request.Request("https://huggingface.co/org/repo/resolve/" + ("a" * 40) + "/tokenizer.json")
    for bad_target in (
        "http://cdn-lfs.hf.co/file",
        "https://evil.example.com/file",
        "https://127.0.0.1/file",
    ):
        with pytest.raises(urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, bad_target)

    # Matching digest succeeds and writes exact bytes atomically.
    with mock.patch.object(mod, "_build_download_opener", return_value=_Opener(good_bytes)):
        mod._download(
            "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5/resolve/" + ("a" * 40) + "/onnx/model.onnx",
            dest,
            expected_sha256=good_sha,
            max_bytes=1024,
        )
    assert dest.read_bytes() == good_bytes

    # Legitimate HF CDN HTTPS redirect is permitted.
    cdn_req = handler.redirect_request(
        req, None, 302, "Found", {}, "https://cdn-lfs.hf.co/repos/nomic/tokenizer.json",
    )
    assert cdn_req is not None and cdn_req.full_url == "https://cdn-lfs.hf.co/repos/nomic/tokenizer.json"


def test_main_blocks_native_load_when_downloaded_digest_mismatches(monkeypatch, tmp_path):
    mod = _load_module()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp(b"tampered-onnx-bytes")

    monkeypatch.setattr(mod, "_build_download_opener", lambda: _Opener())
    monkeypatch.setattr(
        mod, "verify_equivalence",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("verify_equivalence must not run on bad digest")),
    )
    with pytest.raises(SystemExit) as exc:
        mod.main([
            "--manifest-dir", str(tmp_path),
            "--revision", "a" * 40,
            "--model-sha256", "1" * 64,
            "--tokenizer-sha256", "2" * 64,
        ])
    assert exc.value.code != 0
    assert not (tmp_path / "models" / "embedder.onnx").exists()

