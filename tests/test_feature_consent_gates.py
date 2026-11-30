"""[features].training / .npu / .source_modification gate the real actions."""
import os

import pytest

import adaptive_training
import selfmod
import sonder_runtime.adapters.runtime_policy as runtime_policy
from sonder_runtime.platform import config as runtime_config
from sonder_runtime.platform import feature_gates
from sonder_runtime.platform.system_profile import HardwareProfile


def _profile():
    return HardwareProfile(
        os_name="Linux", architecture="x86_64", system_ram_total_gb=32,
        system_ram_available_gb=32, gpu_vendor="nvidia", gpu_name="mock GPU",
        cuda_available=True, rocm_available=False, vram_total_gb=8,
        vram_free_gb=8, compute_capability="8.9", cpu_offload_supported=True,
    )


def test_config_defaults_preserve_current_behaviour():
    features = runtime_config.FeaturesConfig()
    assert features.training is True
    assert features.npu is True
    assert features.source_modification is True


def test_absent_env_allows_and_zero_refuses(monkeypatch):
    for name in ("SONDER_TRAINING", "SONDER_NPU", "SONDER_SOURCE_MODIFICATION"):
        monkeypatch.delenv(name, raising=False)
    for feature in ("training", "npu", "source_modification"):
        assert feature_gates.enabled(feature)
    monkeypatch.setenv("SONDER_TRAINING", "0")
    assert not feature_gates.enabled("training")
    with pytest.raises(feature_gates.FeatureDisabled) as info:
        feature_gates.require("training", "x")
    assert info.value.to_dict()["error"] == "feature_disabled"


def test_training_start_refused_when_off(monkeypatch):
    monkeypatch.setenv("SONDER_TRAINING", "0")
    plan = adaptive_training.build_plan(_profile())
    calls = []
    ok, message = adaptive_training.start_training(
        plan, confirmed=True, runner=lambda *a, **k: calls.append(a)
    )
    assert not ok
    assert "feature_disabled" in message and "[features].training" in message
    assert calls == []


def test_training_dry_run_and_default_still_allowed(monkeypatch):
    monkeypatch.delenv("SONDER_TRAINING", raising=False)
    plan = adaptive_training.build_plan(_profile())
    ok, message = adaptive_training.start_training(plan, dry_run=True)
    assert ok and "no training process started" in message
    monkeypatch.setenv("SONDER_TRAINING", "1")
    ok, message = adaptive_training.start_training(plan, confirmed=False)
    assert "feature_disabled" not in message and "--confirm" in message


@pytest.fixture
def policy_file(monkeypatch, tmp_path):
    path = tmp_path / "runtime_policy.json"
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(path))
    return path


def test_npu_enable_refused_and_effective_mode_off_when_disabled(monkeypatch, policy_file):
    monkeypatch.delenv("SONDER_NPU", raising=False)
    runtime_policy.update(npu={"mode": "prefer"})
    assert runtime_policy.npu_mode("routing") == "prefer"
    monkeypatch.setenv("SONDER_NPU", "0")
    assert runtime_policy.npu_mode("routing") == "off"
    assert runtime_policy.npu_mode("embeddings") == "off"
    with pytest.raises(feature_gates.FeatureDisabled):
        runtime_policy.update(npu={"mode": "shadow"})
    runtime_policy.update(npu={"mode": "off"})
    monkeypatch.setenv("SONDER_NPU", "1")
    runtime_policy.update(npu={"mode": "shadow"})
    assert runtime_policy.npu_mode("routing") == "shadow"


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return root


@pytest.fixture
def selfmod_home(monkeypatch, tmp_path):
    state = tmp_path / "state"
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(state))
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(state / "selfmod.db"))
    monkeypatch.delenv("SONDER_SELFMOD_ACTIVE", raising=False)
    return tmp_path


def _plan(root):
    return selfmod.create_plan(
        "fix deterministic addition defect", root, problem="add subtracts",
        evidence=["calc fails"], files=["calc.py"], criteria=["passes"],
        risk="low", expected_benefit="correct", rollback_plan="restore",
    )


def test_selfmod_plan_and_deploy_refused_when_off(monkeypatch, selfmod_home):
    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "0")
    selfmod.set_enabled(True)
    root = _repo(selfmod_home)
    with pytest.raises(feature_gates.FeatureDisabled):
        _plan(root)
    with pytest.raises(feature_gates.FeatureDisabled):
        selfmod.deploy("does-not-matter")
    with pytest.raises(feature_gates.FeatureDisabled):
        selfmod.apply_candidate_changes("does-not-matter", {"calc.py": "x"})


def test_selfmod_plan_allowed_by_default_and_on(monkeypatch, selfmod_home):
    selfmod.set_enabled(True)
    root = _repo(selfmod_home)
    monkeypatch.delenv("SONDER_SOURCE_MODIFICATION", raising=False)
    assert _plan(root)["id"]
    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "1")
    assert _plan(root)["id"]


def test_toml_features_are_read_and_exported_to_the_gates(monkeypatch, tmp_path):
    from sonder_runtime import __main__ as entry

    monkeypatch.setattr(os, "environ", os.environ.copy())
    toml = tmp_path / "sonder.toml"
    toml.write_text(
        "[features]\ntraining = false\nnpu = false\nsource_modification = false\n",
        encoding="utf-8",
    )
    config = runtime_config.load_config(toml, env={})
    assert (config.features.training, config.features.npu,
            config.features.source_modification) == (False, False, False)
    for name in ("SONDER_TRAINING", "SONDER_NPU", "SONDER_SOURCE_MODIFICATION"):
        monkeypatch.setenv(name, "1")
    entry._export_runtime_environment(config, include_typed_runtime=False)
    for feature in ("training", "npu", "source_modification"):
        assert not feature_gates.enabled(feature)
    absent = tmp_path / "absent.toml"
    absent.write_text("[features]\n", encoding="utf-8")
    config = runtime_config.load_config(absent, env={})
    entry._export_runtime_environment(config, include_typed_runtime=False)
    for feature in ("training", "npu", "source_modification"):
        assert feature_gates.enabled(feature)
