"""Follow-ups to the [features] gates: journal settling, config fallback, warnings."""
import logging
import os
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
    path = toml_features(ALL_FALSE)
    for feature in ("training", "npu", "source_modification"):
        assert not feature_gates.enabled(feature)
    # Deterministic rewrite: same mtime and same size, so only a cache could
    # return the old answer.
    before = path.stat()
    path.write_text(ALL_FALSE.replace("training = false", "training = true "), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert path.stat().st_size == before.st_size
    assert feature_gates.enabled("training")
    assert not feature_gates.enabled("npu")


def test_corrupt_file_refuses_with_path_and_error_not_a_false_switch(toml_features, caplog):
    path = toml_features("[features]\ntraining = true\nbroken = \n")
    with caplog.at_level(logging.WARNING):
        message = feature_gates.refusal("training", "training start")
        feature_gates.refusal("training", "training start")
    assert message is not None
    assert str(path) in message and "TOMLDecodeError" in message
    assert "cannot read [features] from" in message and "SONDER_TRAINING" in message
    assert "is false" not in message
    assert len([r for r in caplog.records if "cannot read [features]" in r.getMessage()]) == 1
    with pytest.raises(feature_gates.FeatureDisabled) as caught:
        feature_gates.require("training", "training start")
    assert caught.value.problem and str(path) in str(caught.value)
    with pytest.raises(feature_refusal.SourceModificationDisabled) as caught:
        feature_refusal.require_source_modification("self-modification deploy")
    assert str(path) in str(caught.value) and "is false" not in str(caught.value)
    assert "cannot read [features]" in (feature_refusal.refusal("x") or "")


def test_oserror_is_not_cached(toml_features, monkeypatch):
    path = toml_features(ALL_FALSE.replace("false", "true"))
    real_open = type(path).open
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        if self == path and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError(13, "locked by another process")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", flaky)
    message = feature_gates.refusal("training", "training start")
    assert message is not None and "PermissionError" in message and str(path) in message
    assert feature_gates.enabled("training")


def test_explicit_missing_config_refuses_but_missing_default_allows(toml_features, monkeypatch, tmp_path):
    toml_features(ALL_FALSE)
    missing = tmp_path / "absent.toml"
    monkeypatch.setenv("SONDER_CONFIG", str(missing))
    message = feature_gates.refusal("training", "training start")
    assert message is not None
    assert "SONDER_CONFIG points to %s, which does not exist" % missing in message
    monkeypatch.delenv("SONDER_CONFIG")
    import sonder_runtime.platform.paths as paths

    monkeypatch.setattr(paths, "default_home", lambda: tmp_path / "nohome")
    assert feature_gates.enabled("training")


def test_refusals_pickle_round_trip():
    import pickle

    for exc in (
        feature_gates.FeatureDisabled("training", "training start"),
        feature_gates.FeatureDisabled("npu", "x", "cannot read [features] from p: E: m"),
        feature_refusal.SourceModificationDisabled("source_modification", "deploy"),
    ):
        clone = pickle.loads(pickle.dumps(exc))
        assert type(clone) is type(exc)
        assert str(clone) == str(exc)
        assert (clone.feature, clone.action, clone.problem) == (exc.feature, exc.action, exc.problem)
        assert clone.to_dict() == exc.to_dict()


def test_real_selfmod_stages_raise_not_applied_when_off(monkeypatch, selfmod_home):  # noqa: F811
    selfmod.set_enabled(True)
    root = _repo(selfmod_home)
    monkeypatch.setenv("SONDER_SOURCE_MODIFICATION", "0")
    with pytest.raises(SelfmodStageNotApplied):
        selfmod.create_plan("fix add", root, files=["calc.py"])
    with pytest.raises(SelfmodStageNotApplied):
        selfmod.deploy("does-not-matter")


def test_env_beats_toml_and_corrupt_file(toml_features, monkeypatch):
    toml_features(ALL_FALSE)
    monkeypatch.setenv("SONDER_TRAINING", "1")
    assert feature_gates.enabled("training") and not feature_gates.enabled("npu")
    monkeypatch.delenv("SONDER_TRAINING")
    toml_features("[features\n")
    assert not feature_gates.enabled("training")


def test_non_utf8_file_refuses_instead_of_raising(toml_features):
    path = toml_features(ALL_FALSE)
    # Windows PowerShell 5.1 `>` / Out-File writes UTF-16LE with a BOM.
    path.write_bytes(ALL_FALSE.replace("false", "true").encode("utf-16"))
    message = feature_gates.refusal("training", "training start")
    assert message is not None
    assert f"cannot read [features] from {path}: UnicodeDecodeError" in message
    with pytest.raises(feature_gates.FeatureDisabled) as caught:
        feature_gates.require("training", "training start")
    assert "UnicodeDecodeError" in str(caught.value)
    with pytest.raises(feature_refusal.SourceModificationDisabled) as caught:
        feature_refusal.require_source_modification("self-modification deploy")
    assert str(path) in str(caught.value) and "is false" not in str(caught.value)


@pytest.mark.parametrize(
    "body, fragment",
    [
        ("features = 1\n", "is not a table"),
        ("[features]\ntraining = 1\n", "must be true or false, got 1"),
        ("[features]\ntraining = \"maybe\"\n", "must be true or false, got 'str'"),
        ("[features]\ntraining = \"true\"\n", "must be true or false, got 'str'"),
    ],
)
def test_malformed_switch_refuses_like_the_server_loader(toml_features, body, fragment):
    path = toml_features(body)
    message = feature_gates.refusal("training", "training start")
    assert message is not None and fragment in message and str(path) in message
    assert "is false" not in message


def test_file_without_features_table_allows(toml_features):
    toml_features("[inference]\nengine = \"si\"\n")
    assert feature_gates.enabled("training") and feature_gates.enabled("npu")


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
