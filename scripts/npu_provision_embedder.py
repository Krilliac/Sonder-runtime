"""Provision the NPU embedding bundle for the exact configured Ollama space.

Downloads the operator-chosen ONNX export of the embedding model (default:
nomic-ai/nomic-embed-text-v1.5, matching Ollama's ``nomic-embed-text``),
verifies it is numerically equivalent to the live Ollama embedder (cosine
similarity on probe texts), pins every byte, and writes the ``embed-npu-v1``
manifest.  Sonder itself never downloads models; this script is the operator
action NPU.md describes, automated and verified.

The manifest's ``space`` section pins the current local Ollama manifest
revision, so a retagged/updated Ollama model automatically disables
acceleration until this script is re-run against the new revision.

Usage (from the repo root, inside the runtime venv, Ollama serving):

    python scripts/npu_provision_embedder.py \\
        --revision <40-hex-hf-commit-sha> \\
        --model-sha256 <64-hex-onnx-sha256> \\
        --tokenizer-sha256 <64-hex-tokenizer-sha256>
    python scripts/npu_provision_embedder.py --min-cosine 0.999 --skip-download

Requires network access for the one-time download plus ``onnxruntime`` and
``tokenizers`` in the worker environment.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

_DEFAULT_REPO = "nomic-ai/nomic-embed-text-v1.5"
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_HF_HOSTS = ("huggingface.co", "hf.co")
_MAX_MODEL_BYTES = 2 * 1024 * 1024 * 1024
_MAX_TOKENIZER_BYTES = 32 * 1024 * 1024
_MAX_REDIRECTS = 5
_PROBES = [
    "Fix the failing unit test in the storage layer and rerun the suite.",
    "What is the capital of France?",
    "refactor the api handlers, update the docs, then validate the build",
    "The quick brown fox jumps over the lazy dog.",
    "sonder npu accelerator shadow-mode agreement telemetry",
    "Summarize the deployment checklist for the release branch.",
]


def _is_allowed_hf_host(host: str) -> bool:
    normalized = (host or "").strip().rstrip(".").lower()
    if not normalized:
        return False
    try:
        ipaddress.ip_address(normalized)
        return False
    except ValueError:
        pass
    return any(
        normalized == suffix or normalized.endswith("." + suffix)
        for suffix in _ALLOWED_HF_HOSTS
    )


def _validate_hf_https_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("download URL must use https with a host")
    if parsed.username is not None or parsed.password is not None or "%" in parsed.netloc:
        raise ValueError("download URL must not contain credentials or percent-encoded authority")
    if not _is_allowed_hf_host(parsed.hostname):
        raise ValueError("download URL host is outside the Hugging Face allowlist")
    return urllib.parse.urlunsplit(parsed)


class _HttpsHfRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow bounded HTTPS redirects only within Hugging Face / CDN hosts."""

    max_redirections = _MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            _validate_hf_https_url(resolved)
        except ValueError as exc:
            raise urllib.error.HTTPError(
                req.full_url, code, f"refused unsafe redirect: {exc}", headers, fp,
            ) from exc
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _build_download_opener() -> urllib.request.OpenerDirector:
    from sonder_runtime.adapters.tls_contexts import https_handler

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _HttpsHfRedirectHandler(),
        https_handler(),
    )


def _validate_sha256_arg(value: str, label: str) -> str:
    cleaned = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(cleaned):
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256 digest")
    return cleaned


def _verify_file_sha256(path: Path, expected_sha256: str) -> str:
    expected = _validate_sha256_arg(expected_sha256, "expected_sha256")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"artifact is missing or is a symlink: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            f"sha256 digest mismatch for {path.name}: expected {expected}, got {actual}"
        )
    return actual


def _download(url: str, dest: Path, *, expected_sha256: str, max_bytes: int) -> str:
    safe_url = _validate_hf_https_url(url)
    expected = _validate_sha256_arg(expected_sha256, "expected_sha256")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if dest.is_symlink():
        raise ValueError(f"refusing to write through symlink destination: {dest}")
    print("downloading %s" % safe_url)
    request = urllib.request.Request(safe_url, headers={"User-Agent": "sonder-npu-provision"})
    opener = _build_download_opener()
    tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    digest = hashlib.sha256()
    total = 0
    try:
        with opener.open(request, timeout=120) as response, tmp_path.open("wb") as sink:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"download exceeds size limit ({max_bytes} bytes) for {dest.name}"
                    )
                digest.update(chunk)
                sink.write(chunk)
        actual = digest.hexdigest()
        if not hmac.compare_digest(actual, expected):
            raise ValueError(
                f"sha256 digest mismatch for {dest.name}: expected {expected}, got {actual}"
            )
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    print("  -> %s (%d bytes, sha256=%s)" % (dest, total, actual[:12]))
    return actual


def _pin(base: Path, rel: str) -> dict:
    data = (base / rel).read_bytes()
    return {
        "path": rel,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def _onnx_embed(session, tokenizer, text):
    import numpy as np

    encoding = tokenizer.encode(text)
    feeds = {
        "input_ids": np.asarray([encoding.ids], dtype=np.int64),
        "attention_mask": np.asarray([encoding.attention_mask], dtype=np.int64),
        "token_type_ids": np.asarray([encoding.type_ids], dtype=np.int64),
    }
    feeds = {
        name: value for name, value in feeds.items()
        if name in {meta.name for meta in session.get_inputs()}
    }
    hidden = session.run(None, feeds)[0].astype(np.float64)
    mask = np.asarray([encoding.attention_mask], dtype=np.float64)[:, :, None]
    pooled = (hidden * mask).sum(axis=1) / np.clip(mask.sum(axis=1), 1.0, None)
    pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)
    return pooled[0]


def verify_equivalence(models_dir: Path, min_cosine: float) -> float:
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    import sonder_runtime.adapters.embeddings as embeddings

    tokenizer = Tokenizer.from_file(str(models_dir / "tokenizer.json"))
    if getattr(tokenizer, "truncation", None) or getattr(tokenizer, "padding", None):
        raise SystemExit("tokenizer.json must not enable truncation or padding")
    session = ort.InferenceSession(
        str(models_dir / "embedder.onnx"), providers=["CPUExecutionProvider"],
    )
    worst = 1.0
    for text in _PROBES:
        reference = embeddings.embed(text)
        if reference is None:
            raise SystemExit(
                "Ollama embedder unavailable; start Ollama before provisioning"
            )
        reference = np.asarray(reference, dtype=np.float64)
        reference /= np.linalg.norm(reference)
        candidate = _onnx_embed(session, tokenizer, text)
        cosine = float(reference @ candidate)
        worst = min(worst, cosine)
        print("  cos=%.6f  %s" % (cosine, text[:56]))
    if worst < min_cosine:
        raise SystemExit(
            "equivalence check failed: worst cosine %.6f < %.3f — the ONNX "
            "export does not match the live Ollama space" % (worst, min_cosine)
        )
    return worst


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hf-repo", default=_DEFAULT_REPO)
    parser.add_argument(
        "--revision", default="",
        help="immutable 40-hex Hugging Face commit SHA (required unless --skip-download)",
    )
    parser.add_argument(
        "--model-sha256", default="",
        help="expected 64-hex SHA-256 of onnx/model.onnx (verified before loading)",
    )
    parser.add_argument(
        "--tokenizer-sha256", default="",
        help="expected 64-hex SHA-256 of tokenizer.json (verified before loading)",
    )
    parser.add_argument("--manifest-dir", default="")
    parser.add_argument("--min-cosine", type=float, default=0.999)
    parser.add_argument("--skip-download", action="store_true",
                        help="verify and pin already-downloaded files only")
    args = parser.parse_args(argv)

    import sonder_runtime.adapters.embeddings as embeddings
    import sonder_runtime.adapters.accelerators.npu.manifest as npu_manifest

    manifest_dir = Path(args.manifest_dir or npu_manifest.manifest_dir())
    models_dir = manifest_dir / "models"

    if not args.skip_download:
        repo = str(args.hf_repo or "").strip()
        if not _REPO_RE.fullmatch(repo):
            raise SystemExit(f"invalid --hf-repo {repo!r}: expected '<owner>/<name>'")
        commit_sha = str(args.revision or "").strip().lower()
        if not _COMMIT_SHA_RE.fullmatch(commit_sha):
            raise SystemExit(
                "--revision must be an immutable 40-hex Hugging Face commit SHA "
                "(mutable branches like 'main' are not permitted)"
            )
        try:
            expected_model_sha = _validate_sha256_arg(args.model_sha256, "--model-sha256")
            expected_tok_sha = _validate_sha256_arg(args.tokenizer_sha256, "--tokenizer-sha256")
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        models_dir.mkdir(parents=True, exist_ok=True)
        root = f"https://huggingface.co/{repo}/resolve/{commit_sha}"
        try:
            _download(
                root + "/onnx/model.onnx",
                models_dir / "embedder.onnx",
                expected_sha256=expected_model_sha,
                max_bytes=_MAX_MODEL_BYTES,
            )
            _download(
                root + "/tokenizer.json",
                models_dir / "tokenizer.json",
                expected_sha256=expected_tok_sha,
                max_bytes=_MAX_TOKENIZER_BYTES,
            )
        except (ValueError, OSError, urllib.error.URLError) as exc:
            raise SystemExit(f"download verification failed: {exc}") from exc
    else:
        models_dir.mkdir(parents=True, exist_ok=True)
        try:
            if args.model_sha256:
                _verify_file_sha256(models_dir / "embedder.onnx", args.model_sha256)
            if args.tokenizer_sha256:
                _verify_file_sha256(models_dir / "tokenizer.json", args.tokenizer_sha256)
        except ValueError as exc:
            raise SystemExit(f"artifact verification failed: {exc}") from exc

    identity = embeddings.EMBED_IDENTITY
    revision = embeddings.current_revision()
    dimension = 768
    if not revision:
        raise SystemExit("could not resolve the local Ollama manifest revision")
    print("space: %s @ %s" % (identity, revision))
    worst = verify_equivalence(models_dir, args.min_cosine)

    manifest = {
        "schema": 1,
        "name": "embed-npu-v1",
        "operation": "embedding",
        "model": _pin(manifest_dir, "models/embedder.onnx"),
        "tokenizer": {
            "type": "hf-tokenizers",
            **_pin(manifest_dir, "models/tokenizer.json"),
        },
        "dimension": dimension,
        "pooling": "mean",
        "normalize": True,
        "preprocess": "hf-tokenizer",
        "postprocess": "l2norm",
        "providers": ["vitisai", "cpu"],
        "space": {
            "model": identity,
            "revision": revision,
            "dimension": dimension,
        },
        "limits": {"deadline_ms": 2000, "max_batch": 8, "max_text_chars": 4000},
    }
    path = manifest_dir / "embed-npu-v1.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    rows = npu_manifest.load_manifests(manifest_dir)
    errors = [row["error"] for row in rows if row.get("error")]
    if errors:
        raise SystemExit("manifest failed validation: %s" % errors[0])
    print("wrote %s (worst probe cosine %.6f)" % (path, worst))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
