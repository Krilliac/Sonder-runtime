"""Regression tests for M05-07: redactor and child-env coverage of active bearer keys."""
from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import dataclass
from pathlib import Path

import pytest

from sonder_runtime.adapters import model3d_generation
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    ENV_PRIVATE_WORKERS,
    parse_private_workers,
)
from sonder_runtime.application.image_generation import ImageBackend
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.platform import logging as runtime_logging
from sonder_runtime.platform.config import InferenceConfig, Secrets, SonderConfig

ACTIVE_SECRET_ENVS = (
    "SONDER_IMAGE_API_KEY",
    "SONDER_3D_API_KEY",
    "SONDER_BOOTSTRAP_SECRET",
    "SONDER_TRAINING_LAUNCH_TOKEN",
    "SONDER_CLIENT_AGENT_TOKEN",
    "SONDER_LAUNCHER_TOKEN",
    "SONDER_LAUNCHER_KEY",
    "SONDER_SELFMOD_EVALUATOR_PRIVATE_KEY",
    "SONDER_TUF_KEYSTORE_PASSPHRASE",
)


@pytest.mark.parametrize("env_name", ACTIVE_SECRET_ENVS)
def test_active_secret_env_vars_are_in_redactor_and_scrubbed(env_name):
    synthetic = f"synval-{env_name.lower()}-opaque-9911"
    assert env_name in runtime_logging.SECRET_ENV_VARS

    redactor = runtime_logging.Redactor(env={env_name: synthetic})
    out = redactor.redact(f"upstream failed carrying {synthetic} in trace")
    assert synthetic not in out
    assert runtime_logging.REDACTED in out

    cfg_redactor = runtime_logging.redactor_for_config(
        SonderConfig(secrets=Secrets()),
        env={env_name: synthetic},
    )
    assert synthetic not in cfg_redactor.redact(f"trace {synthetic}")

    child = runtime_logging.child_environment({"PATH": "safe", env_name: synthetic})
    assert env_name not in child
    assert child == {"PATH": "safe"}


def test_inference_api_key_file_contents_are_redacted_by_env_and_config(tmp_path):
    key_file = tmp_path / "si.key"
    synthetic_key = "opaque-file-inference-bearer-773311"
    key_file.write_text(f"  {synthetic_key}\n", encoding="utf-8")

    env_redactor = runtime_logging.Redactor(
        env={"SONDER_INFERENCE_API_KEY_FILE": str(key_file)}
    )
    out_env = env_redactor.redact(f"upstream echoed {synthetic_key} here")
    assert synthetic_key not in out_env
    assert runtime_logging.REDACTED in out_env

    # Config-loaded [inference].api_key_file must also be redacted before env export.
    cfg = SonderConfig(inference=InferenceConfig(api_key_file=str(key_file)))
    cfg_redactor = runtime_logging.redactor_for_config(cfg, env={})
    out_cfg = cfg_redactor.redact(f"upstream echoed {synthetic_key} here")
    assert synthetic_key not in out_cfg
    assert runtime_logging.REDACTED in out_cfg


def test_inference_api_key_file_redactor_fails_soft_on_missing_and_oversized_files(tmp_path):
    missing = tmp_path / "does-not-exist.key"
    oversized = tmp_path / "too-big.key"
    oversized.write_text("x" * 5000, encoding="utf-8")

    for bad_path in (str(missing), str(oversized), "bad\x00path"):
        r = runtime_logging.Redactor(env={"SONDER_INFERENCE_API_KEY_FILE": bad_path})
        assert r.redact("ordinary log line") == "ordinary log line"


def test_private_worker_token_env_values_redacted_and_stripped_from_child_env(tmp_path):
    ca_file = tmp_path / "worker-ca.pem"
    ca_file.write_text("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n", encoding="utf-8")
    workers_json = json.dumps([
        {"url": "https://10.77.0.2:8443", "ca_bundle": str(ca_file), "token_env": "NODE2_POOL_CREDENTIAL_X"},
        {"url": "https://10.77.0.3:8443", "ca_bundle": str(ca_file), "token_env": "NODE3_POOL_SIG"},
    ])
    token_a = "opaque-worker-a-bearer-554422"
    token_b = "opaque-worker-b-bearer-665533"
    env = {
        "PATH": "safe-path",
        ENV_PRIVATE_WORKERS: workers_json,
        "NODE2_POOL_CREDENTIAL_X": token_a,
        "NODE3_POOL_SIG": token_b,
    }

    # Redactor via env
    r_env = runtime_logging.Redactor(env=env)
    for tok in (token_a, token_b):
        assert tok not in r_env.redact(f"worker failure: {tok}")

    # Redactor via typed config (even if SONDER_INFERENCE_PRIVATE_WORKERS not yet exported)
    cfg = SonderConfig(inference=InferenceConfig(private_workers=workers_json))
    r_cfg = runtime_logging.redactor_for_config(
        cfg,
        env={"NODE2_POOL_CREDENTIAL_X": token_a, "NODE3_POOL_SIG": token_b},
    )
    for tok in (token_a, token_b):
        assert tok not in r_cfg.redact(f"worker failure: {tok}")

    # child_environment must strip declared token_env even for non-keyword names
    child = runtime_logging.child_environment(env)
    assert "NODE2_POOL_CREDENTIAL_X" not in child
    assert "NODE3_POOL_SIG" not in child
    assert ENV_PRIVATE_WORKERS not in child
    assert child == {"PATH": "safe-path"}


def test_parse_private_workers_rejects_non_secret_classified_token_env(tmp_path):
    ca_file = tmp_path / "worker-ca.pem"
    ca_file.write_text("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n", encoding="utf-8")

    bad_raw = json.dumps([
        {"url": "https://192.0.2.2:8443", "ca_bundle": str(ca_file), "token_env": "NODE3_POOL_SIG"},
    ])
    with pytest.raises(InvalidInput, match="token_env"):
        parse_private_workers(bad_raw, allow_remote=True)

    good_raw = json.dumps([
        {"url": "https://192.0.2.2:8443", "ca_bundle": str(ca_file), "token_env": "NODE3_POOL_TOKEN"},
    ])
    parsed = parse_private_workers(good_raw, allow_remote=True)
    assert len(parsed) == 1
    assert parsed[0].token_env == "NODE3_POOL_TOKEN"


def test_image_backend_repr_hides_api_key():
    secret = "opaque-image-key-884422"
    backend = ImageBackend(
        kind="openai_api",
        model="gpt-image-1",
        endpoint="http://127.0.0.1:8080/v1/images/generations",
        api_key=secret,
    )
    assert secret not in repr(backend)
    assert backend.api_key == secret


def test_model3d_http_error_body_redacts_sonder_3d_api_key(monkeypatch, tmp_path):
    secret = "opaque-3d-bearer-secret-441199"
    monkeypatch.setenv("SONDER_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("SONDER_3D_API_URL", "http://127.0.0.1:8081")
    monkeypatch.setenv("SONDER_3D_API_KEY", secret)
    monkeypatch.delenv("SONDER_3D_YIELD_LLAMASERVER_URL", raising=False)

    class _Resp:
        def __init__(self, body: bytes):
            self._body = body
            self.status = 200

        def read(self, _n: int = -1) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Opener:
        def open(self, req, timeout=None):
            if req.full_url.endswith("/health"):
                return _Resp(json.dumps({"status": "ok", "tex_enabled": True, "t23d_enabled": True}).encode())
            if req.full_url.endswith("/generate"):
                raise urllib.error.HTTPError(
                    req.full_url,
                    500,
                    "Internal Server Error",
                    {},
                    io.BytesIO(f"echoed credential {secret} from backend".encode("utf-8")),
                )
            raise AssertionError(req.full_url)

    monkeypatch.setattr(model3d_generation, "_loopback_opener", lambda: _Opener())
    monkeypatch.setattr(model3d_generation, "_generate_concept_image_bytes", lambda _p: None)

    with pytest.raises(RuntimeError) as exc_info:
        model3d_generation.generate_chat_3d_model("brass lantern")
    assert secret not in str(exc_info.value)
    assert runtime_logging.REDACTED in str(exc_info.value)
