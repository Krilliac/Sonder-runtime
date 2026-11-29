"""Follow-ups to the [features] gates: journal settling, config fallback, warnings."""
import logging
import sys

import pytest

import adaptive_training
import selfmod
import sonder_runtime.adapters.runtime_policy as runtime_policy
from sonder_runtime.adapters.selfmod import feature_refusal
from sonder_runtime.application.execution.effect_journal import EffectState
from sonder_runtime.application.selfmod.stage_refusal import SelfmodStageNotApplied
from sonder_runtime.adapters.persistence.sqlite.effect_journal import SQLiteEffectJournal
from sonder_runtime.platform import config as runtime_config
from sonder_runtime.platform import feature_gates
from tests.test_feature_consent_gates import _profile, _repo, selfmod_home  # noqa: F401
from tests.test_guarded_selfmod_stage_effects import (
    HEALTH, JOURNAL_RUN, RUN, LegacyDouble, _approved, _records, _service,
)

_ENV = ("SONDER_TRAINING", "SONDER_NPU", "SONDER_SOURCE_MODIFICATION")


@pytest.fixture
def toml_features(monkeypatch, tmp_path):
    """Point SONDER_CONFIG at a toml with the given [features] and clear the env."""
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)

    def write(body: str):
        path = tmp_path / "sonder.toml"
        path.write_text(body, encoding="utf-8")
        monkeypatch.setenv("SONDER_CONFIG", str(path))
        return path

    return write


ALL_FALSE = "[features]\ntraining = false\nnpu = false\nsource_modification = false\n"


class _GatedDeployLegacy(LegacyDouble):
    def deploy(self, run_id, **kwargs):
        feature_refusal.require_source_modification("self-modification deploy")
        return super().deploy(run_id, **kwargs)


def test_refused_deploy_settles_not_applied_and_a_retry_succeeds(monkeypatch, tmp_path):
    journal = SQLiteEffectJournal(tmp_path / "effects.db")
    legacy = _GatedDeployLegacy()
    service = _service(legacy, journal, unrestricted=True)
    _approved(service, legacy)
    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "0")
    with pytest.raises(feature_gates.FeatureDisabled):
        service.deploy(RUN, health_command=HEALTH, commit=False)
    refused = journal.get(f"{JOURNAL_RUN}:selfmod-deploy:{RUN}")
    assert refused.state is EffectState.FAILED
    assert refused.receipt_key == f"selfmod:{RUN}:deploy:not-applied"
    assert not journal.effects_since(JOURNAL_RUN, 0, limit=1000).unresolved

    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "1")
    service = _service(legacy, journal, unrestricted=True)
    legacy.phase = "approved"
    service.deploy(RUN, health_command=HEALTH, commit=False)
    states = [r.state for r in _records(journal) if r.operation_id.startswith(f"selfmod-deploy:{RUN}")]
    assert states == [EffectState.FAILED, EffectState.COMPLETED]


def test_source_modification_refusal_is_both_types():
    exc = feature_refusal.SourceModificationDisabled("source_modification", "x")
    assert isinstance(exc, feature_gates.FeatureDisabled)
    assert isinstance(exc, SelfmodStageNotApplied)
    assert exc.to_dict()["error"] == "feature_disabled"


def test_absent_env_falls_back_to_the_toml(toml_features):
    toml_features(ALL_FALSE)
    for feature in ("training", "npu", "source_modification"):
        assert not feature_gates.enabled(feature)
    toml_features("[features]\ntraining = true\n")
    assert feature_gates.enabled("training") and feature_gates.enabled("npu")


def test_env_beats_toml_and_missing_or_corrupt_file(toml_features, monkeypatch, tmp_path):
    toml_features(ALL_FALSE)
    monkeypatch.setenv("SONDER_TRAINING", "1")
    assert feature_gates.enabled("training") and not feature_gates.enabled("npu")
    monkeypatch.delenv("SONDER_TRAINING")
    monkeypatch.setenv("SONDER_CONFIG", str(tmp_path / "absent.toml"))
    assert feature_gates.enabled("training")
    toml_features("[features\n")
    assert not feature_gates.enabled("training")


def test_adaptive_training_start_refused_by_toml(toml_features):
    toml_features(ALL_FALSE)
    plan = adaptive_training.build_plan(_profile())
    calls = []
    ok, message = adaptive_training.start_training(
        plan, confirmed=True, runner=lambda *a, **k: calls.append(a))
    assert not ok and "feature_disabled" in message and calls == []


def test_nightly_run_refuses_before_any_model_call(toml_features, selfmod_home):  # noqa: F811
    import nightly_selfmod

    class NoModel:
        def __getattr__(self, name):
            raise AssertionError("model touched: " + name)

    toml_features(ALL_FALSE)
    selfmod.set_enabled(True)
    lines = []
    result = nightly_selfmod.run(NoModel(), lines.append)
    assert result.startswith("feature_disabled") and "[features].source_modification" in result


def test_selfmod_forever_stops_on_feature_disabled(toml_features, selfmod_home, monkeypatch):  # noqa: F811
    import nightly_selfmod
    import selfmod_forever

    toml_features(ALL_FALSE)
    selfmod.set_enabled(True)
    calls = []
    monkeypatch.setattr(nightly_selfmod, "reclaim_orphans", lambda log: None)
    monkeypatch.setattr(
        nightly_selfmod, "run",
        lambda *a, **k: calls.append(1) or "feature_disabled: refused")
    monkeypatch.setattr(sys, "argv", ["selfmod_forever", "--hours", "1", "--max-barren", "3"])
    assert selfmod_forever.main() == 0
    assert calls == [1]


def test_startup_warning_names_each_false_switch(caplog):
    features = runtime_config.FeaturesConfig(training=False, npu=False, source_modification=True)
    with caplog.at_level(logging.WARNING):
        off = feature_gates.warn_disabled(features)
    assert off == ("training", "npu")
    text = caplog.text
    assert "[features].training = false" in text and "[features].npu = false" in text
    assert "source_modification" not in text


def test_format_policy_shows_effective_npu_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("SONDER_RUNTIME_POLICY", str(tmp_path / "p.json"))
    monkeypatch.setenv("SONDER_NPU", "1")
    runtime_policy.update(npu={"mode": "prefer"})
    assert "mode=prefer" in runtime_policy.format_policy()
    monkeypatch.setenv("SONDER_NPU", "0")
    text = runtime_policy.format_policy()
    assert "forced off by [features].npu" in text and "mode=prefer" in text.split("npu accelerator:")[1]


def test_repl_selfmod_plan_refusal_text(monkeypatch, selfmod_home):  # noqa: F811
    import server

    selfmod.set_enabled(True)
    root = _repo(selfmod_home)
    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "0")
    out = server._selfmod_command("plan fix add --files calc.py", repository_root=root)
    assert out.startswith("ERROR: feature_disabled:")
    assert "[features].source_modification is false" in out
