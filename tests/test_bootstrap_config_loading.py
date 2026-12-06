"""Ownership and failure-policy tests for the bootstrap config boundary."""
from __future__ import annotations

import builtins
import types

from sonder_runtime.bootstrap import config_loading


def test_loader_returns_packaged_config(monkeypatch):
    expected = object()
    module = types.SimpleNamespace(load_config=lambda toml_path=None, *, secrets_path=None: expected)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            return types.SimpleNamespace(config=module)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert config_loading.load_config_or_none() is expected


def test_loader_returns_none_when_config_import_fails(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            raise ImportError("config unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert config_loading.load_config_or_none() is None


def test_loader_returns_none_when_config_load_fails(monkeypatch):
    module = types.SimpleNamespace(
        load_config=lambda toml_path=None, *, secrets_path=None: (_ for _ in ()).throw(ValueError("invalid"))
    )
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            return types.SimpleNamespace(config=module)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert config_loading.load_config_or_none() is None


def test_doctor_root_helper_delegates_to_bootstrap_owner(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(
        "sonder_doctor._load_config_or_none_impl",
        lambda: sentinel,
    )

    import sonder_doctor

    assert sonder_doctor._load_config_or_none() is sentinel


def test_packaged_config_check_reports_validated_config(monkeypatch):
    module = types.SimpleNamespace(
        ConfigError=ValueError,
        load_config=lambda toml_path=None, *, secrets_path=None: types.SimpleNamespace(
            ollama=types.SimpleNamespace(url="http://local")
        ),
    )
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            return types.SimpleNamespace(config=module)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert config_loading.check_config()() == {
        "status": "ok",
        "detail": "ollama=http://local",
    }


def test_packaged_config_check_preserves_config_error(monkeypatch):
    module = types.SimpleNamespace(
        ConfigError=ValueError,
        load_config=lambda toml_path=None, *, secrets_path=None: (_ for _ in ()).throw(ValueError("invalid")),
    )
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            return types.SimpleNamespace(config=module)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert config_loading.check_config()() == {
        "status": "fail",
        "detail": "config invalid: invalid",
    }


def test_doctor_root_config_check_delegates_to_bootstrap_owner(monkeypatch):
    import sonder_doctor

    monkeypatch.setattr(
        sonder_doctor,
        "_check_config_impl",
        lambda: lambda: {"status": "ok", "detail": "delegated"},
    )

    assert sonder_doctor._check_config() == {
        "status": "ok",
        "detail": "delegated",
    }


def test_loader_reads_sonder_toml_from_default_home(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    (tmp_path / "sonder.toml").write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["notepad.exe"]\n',
        encoding="utf-8",
    )

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.enabled is True
    assert cfg.computer_use.allowed_apps == ("notepad.exe",)


def test_loader_honors_explicit_sonder_config_env(monkeypatch, tmp_path):
    custom = tmp_path / "custom.toml"
    custom.write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["calc.exe"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SONDER_CONFIG", str(custom))
    monkeypatch.delenv("SONDER_SECRETS", raising=False)

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.enabled is True
    assert cfg.computer_use.allowed_apps == ("calc.exe",)


def test_loader_and_doctor_fail_closed_when_explicit_sonder_config_missing(
    monkeypatch, tmp_path
):
    missing = tmp_path / "does-not-exist.toml"
    monkeypatch.setenv("SONDER_CONFIG", str(missing))
    monkeypatch.delenv("SONDER_SECRETS", raising=False)

    assert config_loading.load_config_or_none() is None
    result = config_loading.check_config()()
    assert result["status"] == "fail"
    assert "configuration file not found" in result["detail"]


def test_loader_passes_sonder_env_secrets_path_when_present(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    toml_file = tmp_path / "sonder.toml"
    env_file = tmp_path / "sonder.env"
    toml_file.write_text('profile = "workstation-local"\n', encoding="utf-8")
    env_file.write_text("# empty secrets file\n", encoding="utf-8")

    seen: list[tuple[object, object]] = []

    def fake_load(toml_path=None, *, secrets_path=None):
        seen.append((toml_path, secrets_path))
        return types.SimpleNamespace(profile="workstation-local")

    module = types.SimpleNamespace(load_config=fake_load)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sonder_runtime.platform":
            return types.SimpleNamespace(config=module)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert seen == [(str(toml_file), str(env_file))]


def test_check_config_detects_invalid_sonder_toml_in_default_home(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    (tmp_path / "sonder.toml").write_text(
        "[computer_use]\nenabled = true\nallowed_apps = []\n",
        encoding="utf-8",
    )

    result = config_loading.check_config()()
    assert result["status"] == "fail"
    assert "allowed_apps" in result["detail"]


def test_computer_use_config_reads_sonder_toml_via_bootstrap_loader(
    monkeypatch, tmp_path
):
    from sonder_runtime.bootstrap import computer_use_tools as cu

    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    (tmp_path / "sonder.toml").write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["notepad.exe", "firefox.exe"]\n',
        encoding="utf-8",
    )

    loaded = cu._config()
    assert loaded is not None
    assert loaded.enabled is True
    assert loaded.allowed_apps == ("notepad.exe", "firefox.exe")


def test_loader_prefers_paths_the_server_recorded_at_startup(monkeypatch, tmp_path):
    """``serve --config X`` (no SONDER_CONFIG) must be read, not <home>/sonder.toml."""
    from sonder_runtime.platform import config_files

    home = tmp_path / "home"
    home.mkdir()
    (home / "sonder.toml").write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["stray.exe"]\n',
        encoding="utf-8",
    )
    served = tmp_path / "etc-sonder.toml"
    served.write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["served.exe"]\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(home))
    config_files.record_config_paths(str(served), None)

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.allowed_apps == ("served.exe",)


def test_recorded_no_file_ignores_stray_home_toml(monkeypatch, tmp_path):
    from sonder_runtime.platform import config_files

    (tmp_path / "sonder.toml").write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["stray.exe"]\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path))
    config_files.record_config_paths(None, None)

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.enabled is False


def test_typed_state_home_override_does_not_redirect_config_lookup(
    monkeypatch, tmp_path
):
    """A toml that sets [state].home must not make the loader read <state.home>/sonder.toml."""
    from sonder_runtime.platform import paths

    env_home = tmp_path / "env-home"
    env_home.mkdir()
    (env_home / "sonder.toml").write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["notepad.exe"]\n',
        encoding="utf-8",
    )
    typed_home = tmp_path / "typed-home"
    typed_home.mkdir()
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(env_home))
    paths.configure_home(typed_home)

    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.allowed_apps == ("notepad.exe",)


def test_server_load_config_records_cli_paths(monkeypatch, tmp_path):
    from sonder_runtime import __main__ as entry
    from sonder_runtime.platform import config_files

    served = tmp_path / "served.toml"
    served.write_text(
        '[computer_use]\nenabled = true\nallowed_apps = ["served.exe"]\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path / "elsewhere"))
    args = types.SimpleNamespace(config=str(served), secrets=None)

    entry._load_config(args)

    assert config_files.recorded_config_paths() == (str(served), None)
    cfg = config_loading.load_config_or_none()
    assert cfg is not None
    assert cfg.computer_use.allowed_apps == ("served.exe",)


def test_explicit_missing_sonder_secrets_fails_closed(monkeypatch, tmp_path):
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.setenv("SONDER_SECRETS", str(tmp_path / "missing.env"))

    assert config_loading.load_config_or_none() is None
    result = config_loading.check_config()()
    assert result["status"] == "fail"
    assert "secrets file not found" in result["detail"]


def test_explicit_sonder_secrets_without_toml_is_passed_through(monkeypatch, tmp_path):
    env_file = tmp_path / "custom.env"
    env_file.write_text("# empty secrets file\n", encoding="utf-8")
    monkeypatch.delenv("SONDER_CONFIG", raising=False)
    monkeypatch.setenv("SONDER_HOME", str(tmp_path / "no-toml-here"))
    monkeypatch.setenv("SONDER_SECRETS", str(env_file))
    seen: list[tuple[object, object]] = []

    def fake_load(toml_path=None, *, secrets_path=None):
        seen.append((toml_path, secrets_path))
        return types.SimpleNamespace(profile="p")

    monkeypatch.setattr("sonder_runtime.platform.config.load_config", fake_load)

    assert config_loading.load_config_or_none() is not None
    assert seen == [(None, str(env_file))]


def test_loader_reuses_parse_until_the_file_changes(monkeypatch, tmp_path):
    toml_file = tmp_path / "c.toml"
    toml_file.write_text('profile = "workstation-local"\n', encoding="utf-8")
    monkeypatch.setenv("SONDER_CONFIG", str(toml_file))
    monkeypatch.delenv("SONDER_SECRETS", raising=False)
    calls: list[object] = []

    def fake_load(toml_path=None, *, secrets_path=None):
        calls.append(toml_path)
        return types.SimpleNamespace(profile="p", n=len(calls))

    monkeypatch.setattr("sonder_runtime.platform.config.load_config", fake_load)

    first = config_loading.load_config_or_none()
    assert config_loading.load_config_or_none() is first
    assert len(calls) == 1
    toml_file.write_text('profile = "workstation-local"\n# changed\n', encoding="utf-8")
    assert config_loading.load_config_or_none() is not first
    assert len(calls) == 2
