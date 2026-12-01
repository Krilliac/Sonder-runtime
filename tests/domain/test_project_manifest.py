"""Manifest schema sonder-project/1 (design section 5.1, 7.4, B1)."""

from __future__ import annotations

import copy
import json

import pytest

from sonder_runtime.domain.projects import manifest as M


def _browser() -> dict:
    return {
        "schema": "sonder-project/1",
        "name": "asteroid-dodger",
        "title": "Asteroid Dodger",
        "kind": "browser",
        "language": "javascript",
        "entry": "index.html",
    }


def _console() -> dict:
    return {
        "schema": "sonder-project/1",
        "name": "tool",
        "title": "Tool",
        "kind": "console",
        "language": "python",
        "entry": "main.py",
        "build": [{"cmd": ["dotnet", "build", "-c", "Release", "-o", "bin"], "cwd": ""}],
        "run": {"cmd": ["python", "main.py"], "cwd": ""},
        "smoke": {
            "args": ["--smoke"],
            "env": {"SONDER_SMOKE": "1", "SDL_VIDEODRIVER": "dummy"},
            "expect": "SONDER_SMOKE_OK",
            "timeout_s": 20,
            "frame": "smoke-frame.png",
        },
    }


def _errors(raw: dict, **kw) -> dict[str, str]:
    res = M.parse_manifest(raw, **kw)
    assert not res.ok and res.manifest is None
    return {i.field: i.code for i in res.errors}


def test_account_project_tools_declared_and_documented() -> None:
    assert M.ACCOUNT_PROJECT_TOOLS == frozenset({"project_write", "project_read", "project_list", "project_verify"})
    assert isinstance(M.ACCOUNT_PROJECT_TOOLS, frozenset)
    assert "allowlist" in (M.ACCOUNT_PROJECT_TOOLS_WHY or "").lower()


def test_toolchain_allowlist_matches_design() -> None:
    assert M.TOOLCHAIN_ALLOWLIST == frozenset(
        {"python", "node", "dotnet", "cl", "g++", "gcc", "clang", "clang++", "cmake", "go", "cargo", "rustc", "javac", "java", "lua", "love"}
    )


def test_fixed_ignore_reexported() -> None:
    assert "node_modules" in M.FIXED_IGNORE and "__pycache__" in M.FIXED_IGNORE


def test_parse_browser_minimal() -> None:
    res = M.parse_manifest(_browser())
    assert res.ok, res.errors
    m = res.manifest
    assert m.name == "asteroid-dodger" and m.kind == "browser" and m.entry == "index.html"
    assert m.build == () and m.run is None and m.smoke is None
    assert res.ignored_owned == ()


def test_parse_from_json_text_and_bytes() -> None:
    text = json.dumps(_console())
    assert M.parse_manifest(text).ok
    assert M.parse_manifest(text.encode("utf-8")).ok
    assert not M.parse_manifest("{not json").ok
    assert not M.parse_manifest("[]").ok
    assert not M.parse_manifest(b"\xff\xfe").ok


def test_parse_console_full() -> None:
    res = M.parse_manifest(_console())
    assert res.ok, res.errors
    m = res.manifest
    assert m.build[0].cmd == ("dotnet", "build", "-c", "Release", "-o", "bin")
    assert m.run.cmd == ("python", "main.py") and m.run.cwd == ""
    assert m.smoke.args == ("--smoke",)
    assert dict(m.smoke.env) == {"SONDER_SMOKE": "1", "SDL_VIDEODRIVER": "dummy"}
    assert m.smoke.expect == "SONDER_SMOKE_OK" and m.smoke.timeout_s == 20 and m.smoke.frame == "smoke-frame.png"


def test_round_trip_is_stable() -> None:
    m = M.parse_manifest(_console()).manifest
    again = M.parse_manifest(m.to_dict()).manifest
    assert again == m
    assert M.parse_manifest(m.canonical_json()).manifest == m


def test_schema_required_and_exact() -> None:
    raw = _browser()
    del raw["schema"]
    assert _errors(raw)["schema"] == "bad_schema"
    raw["schema"] = "sonder-project/2"
    assert _errors(raw)["schema"] == "bad_schema"


@pytest.mark.parametrize("name", ["", "A", "-a", "a_b", "a b", "a" * 49, "../x", "caf\u00e9", "a.b"])
def test_bad_names(name: str) -> None:
    raw = _browser()
    raw["name"] = name
    assert _errors(raw)["name"] == "bad_name"


@pytest.mark.parametrize("name", ["a", "a1", "0abc", "a-b-c", "a" * 48])
def test_good_names(name: str) -> None:
    raw = _browser()
    raw["name"] = name
    assert M.parse_manifest(raw).ok


def test_kind_enum() -> None:
    raw = _browser()
    raw["kind"] = "service"
    assert _errors(raw)["kind"] == "bad_kind"
    assert M.KINDS == ("browser", "desktop", "console")


def test_ignore_field_rejected() -> None:
    raw = _browser()
    raw["ignore"] = ["secret"]
    assert _errors(raw)["ignore"] == "forbidden_field"


def test_unknown_field_rejected() -> None:
    raw = _browser()
    raw["permissions"] = "all"
    assert _errors(raw)["permissions"] == "unknown_field"


def test_owned_fields_are_dropped_not_trusted() -> None:
    raw = _browser()
    raw.update({"id": "p_forged", "version": 99, "files": [{"path": "x"}], "verification": {"status": "verified"}})
    res = M.parse_manifest(raw)
    assert res.ok
    assert res.ignored_owned == ("files", "id", "verification", "version")
    d = res.manifest.to_dict()
    for k in ("id", "version", "files", "verification"):
        assert k not in d
    assert "p_forged" not in res.manifest.canonical_json()


def test_view_recomputes_owned_fields() -> None:
    raw = _browser()
    raw["id"] = "p_forged"
    raw["verification"] = {"status": "verified"}
    m = M.parse_manifest(raw).manifest
    view = M.compose_manifest_view(
        m,
        project_id="p_real",
        version=4,
        files=[{"path": "index.html", "sha256": "ab", "bytes": 1, "binary": False}],
        verification={"status": "unverified"},
    )
    assert view["id"] == "p_real" and view["version"] == 4
    assert view["verification"] == {"status": "unverified"}
    assert view["files"][0]["path"] == "index.html"
    assert view["schema"] == "sonder-project/1" and view["name"] == "asteroid-dodger"
    assert M.OWNED_FIELDS == ("id", "version", "files", "verification")


def test_entry_rules() -> None:
    raw = _browser()
    del raw["entry"]
    assert _errors(raw)["entry"] == "missing"
    raw["entry"] = "../index.html"
    assert _errors(raw)["entry"] == "bad_path"
    raw["entry"] = "app.js"
    assert _errors(raw)["entry"] == "bad_entry"
    raw["entry"] = "desktop.ini"
    assert _errors(raw)["entry"] == "bad_path"
    raw["entry"] = "pages/Index.HTM"
    assert M.parse_manifest(raw).ok


def test_console_requires_run_and_entry_optional() -> None:
    raw = _console()
    del raw["run"]
    assert _errors(raw)["run"] == "missing"
    raw = _console()
    del raw["entry"]
    assert M.parse_manifest(raw).ok


def test_build_limits_and_shapes() -> None:
    raw = _console()
    raw["build"] = [{"cmd": ["go", "build"], "cwd": ""}] * 9
    assert _errors(raw)["build"] == "too_many"
    raw["build"] = [{"cmd": [], "cwd": ""}]
    assert _errors(raw)["build[0].cmd"] == "empty"
    raw["build"] = [{"cmd": "go build", "cwd": ""}]
    assert _errors(raw)["build[0].cmd"] == "bad_type"
    raw["build"] = [{"cmd": ["go", 1], "cwd": ""}]
    assert _errors(raw)["build[0].cmd"] == "bad_type"
    raw["build"] = [{"cmd": ["go", "a\0b"], "cwd": ""}]
    assert _errors(raw)["build[0].cmd"] == "bad_arg"
    raw["build"] = [{"cmd": ["go", "x"], "cwd": "../up"}]
    assert _errors(raw)["build[0].cwd"] == "bad_path"
    raw["build"] = [{"cmd": ["go", "x"], "cwd": "src"}]
    assert M.parse_manifest(raw).ok
    raw["build"] = [{"cmd": ["go", "x"], "cwd": "build"}]  # fixed-ignore dir allowed as a working directory
    assert M.parse_manifest(raw).ok
    raw["build"] = [{"cmd": ["go", "x"], "cwd": "", "shell": True}]
    assert _errors(raw)["build[0].shell"] == "unknown_field"


@pytest.mark.parametrize(
    ("argv0", "code"),
    [
        ("cmd", "refused_program"),
        ("powershell", "refused_program"),
        ("pwsh", "refused_program"),
        ("bash", "refused_program"),
        ("npm", "refused_program"),
        ("py", "refused_program"),
        ("run.bat", "refused_extension"),
        ("C:/Python/python.exe", "absolute_path"),
        ("/usr/bin/python", "absolute_path"),
        ("bin/game", "extensionless_target"),
        ("somethingelse", "extensionless_target"),
    ],
)
def test_argv0_policy_applies_to_run_and_build(argv0: str, code: str) -> None:
    raw = _console()
    raw["run"] = {"cmd": [argv0, "x"], "cwd": ""}
    assert _errors(raw)["run.cmd"] == code
    raw = _console()
    raw["build"] = [{"cmd": [argv0], "cwd": ""}]
    assert _errors(raw)["build[0].cmd"] == code


def test_project_exe_target_accepted_and_posix_extensionless() -> None:
    raw = _console()
    raw["run"] = {"cmd": ["bin/Game.exe", "--x"], "cwd": ""}
    assert M.parse_manifest(raw).ok
    raw["run"] = {"cmd": ["bin/game"], "cwd": ""}
    assert not M.parse_manifest(raw).ok
    assert M.parse_manifest(raw, platform="posix").ok


@pytest.mark.parametrize(
    "key",
    [
        "PATH", "PATHEXT", "Path", "path", "PYTHONPATH", "PYTHONHOME", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
        "NODE_OPTIONS", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "COMSPEC", "NoDefaultCurrentDirectoryInExePath",
        "SONDER_HOME", "SONDER_TOKEN", "SONDER_SMOKE2", "lower", "1ABC", "A-B", "", "A" * 42, "A B",
        "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "DOTNET_STARTUP_HOOKS", "DOTNET_ROOT", "DOTNET_gcServer",
        "COR_PROFILER", "CORECLR_ENABLE_PROFILING", "LUA_INIT", "LUA_INIT_5_4", "NODE_PATH", "NODE_EXTRA_CA_CERTS",
        "SYSTEMROOT", "SystemRoot", "CL", "_CL_", "LINK", "PERL5LIB", "PERL5OPT", "RUBYOPT", "RUBYLIB",
        "GIT_SSH_COMMAND", "GIT_DIR", "BASH_ENV",
    ],
)
def test_smoke_env_key_refusals(key: str) -> None:
    ok, reason = M.check_smoke_env_key(key)
    assert not ok and reason
    raw = _console()
    raw["smoke"]["env"] = {key: "1"}
    assert any(i.field.startswith("smoke.env") for i in M.parse_manifest(raw).errors)


@pytest.mark.parametrize(
    "key", ["SONDER_SMOKE", "SDL_VIDEODRIVER", "SDL_AUDIODRIVER", "SDL_A", "SDL_" + "A" * 37, "PYGAME_HIDE_SUPPORT_PROMPT", "PYGAME_X"]
)
def test_smoke_env_key_acceptance(key: str) -> None:
    assert M.check_smoke_env_key(key) == (True, "")


def test_smoke_env_value_rules_and_count() -> None:
    raw = _console()
    raw["smoke"]["env"] = {"SDL_A": "x" * 257}
    assert _errors(raw)["smoke.env.SDL_A"] == "bad_value"
    raw["smoke"]["env"] = {"SDL_A": "a\0b"}
    assert _errors(raw)["smoke.env.SDL_A"] == "bad_value"
    raw["smoke"]["env"] = {"SDL_A": 1}
    assert _errors(raw)["smoke.env.SDL_A"] == "bad_value"
    raw["smoke"]["env"] = {f"SDL_K{i}": "1" for i in range(17)}
    assert _errors(raw)["smoke.env"] == "too_many"


def test_smoke_fields() -> None:
    raw = _console()
    raw["smoke"]["timeout_s"] = 61
    assert _errors(raw)["smoke.timeout_s"] == "out_of_range"
    raw = _console()
    raw["smoke"]["timeout_s"] = 0
    assert _errors(raw)["smoke.timeout_s"] == "out_of_range"
    raw = _console()
    raw["smoke"]["timeout_s"] = True
    assert _errors(raw)["smoke.timeout_s"] == "out_of_range"
    raw = _console()
    raw["smoke"]["frame"] = "../x.png"
    assert _errors(raw)["smoke.frame"] == "bad_path"
    raw = _console()
    raw["smoke"]["expect"] = "x" * 201
    assert _errors(raw)["smoke.expect"] == "too_long"
    raw = _console()
    raw["smoke"] = {}
    res = M.parse_manifest(raw)
    assert res.ok and res.manifest.smoke.timeout_s == 20 and res.manifest.smoke.expect == "SONDER_SMOKE_OK"


def test_title_and_language_bounds() -> None:
    raw = _browser()
    raw["title"] = "x" * 81
    assert _errors(raw)["title"] == "too_long"
    raw = _browser()
    raw["title"] = "bad\u202e"
    assert _errors(raw)["title"] == "bad_text"
    raw = _browser()
    del raw["title"]
    assert M.parse_manifest(raw).manifest.title == "asteroid-dodger"
    raw["language"] = "Not A Language!"
    assert _errors(raw)["language"] == "bad_language"


def test_all_errors_collected_not_just_first() -> None:
    raw = _browser()
    raw["name"] = "BAD"
    raw["kind"] = "x"
    raw["ignore"] = []
    assert {"name", "kind", "ignore"} <= set(_errors(raw))


def test_every_issue_has_actionable_reason() -> None:
    raw = _console()
    raw["run"] = {"cmd": ["cmd", "/c", "x"], "cwd": ""}
    raw["name"] = "BAD"
    for issue in M.parse_manifest(raw).errors:
        assert len(issue.reason) > 15, issue


def test_parse_does_not_mutate_input() -> None:
    raw = _console()
    before = copy.deepcopy(raw)
    M.parse_manifest(raw)
    assert raw == before


def test_project_limits_defaults_match_design() -> None:
    lim = M.ProjectLimits()
    assert lim.max_files_per_write == 64
    assert lim.max_text_file_bytes == 1 << 20
    assert lim.max_binary_file_bytes == 2 << 20
    assert lim.max_project_files == 200
    assert lim.max_project_bytes == 8 << 20
    assert lim.write_arguments_max_bytes == 3 << 20
    assert lim.put_body_max_bytes == 2 << 20
    assert lim.play_bundle_max_files == 256
    assert lim.play_bundle_max_bytes == 16 << 20
    assert lim.play_file_max_bytes == 8 << 20
    assert lim.versions_kept == 10
    assert lim.fingerprint_max_files == 5000
    assert lim.fingerprint_max_bytes == 1 << 30
    assert lim.account_max_projects == 20
    assert lim.account_max_bytes == 64 << 20


@pytest.mark.parametrize("platform", ["win32", "nt", "Windows", "", "WINDOWS", "linux", None])
def test_parse_manifest_platform_fails_closed(platform) -> None:
    with pytest.raises(ValueError):
        M.parse_manifest(_console(), platform=platform)
    with pytest.raises(ValueError):
        M.parse_manifest(_browser(), platform=platform)


def test_extensionless_run_target_not_accepted_for_unknown_platform_spelling() -> None:
    raw = _console()
    raw["run"] = {"cmd": ["bin/game"], "cwd": ""}
    with pytest.raises(ValueError):
        M.parse_manifest(raw, platform="win32")


def test_project_tools_are_not_on_the_shared_user_allowlist() -> None:
    """B1: the account path has its own list; the name-matched allowlist must not gain these names."""
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "sonder_runtime" / "adapters" / "data" / "user_tool_allowlist.json"
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data  # the file was really read
    for name in M.ACCOUNT_PROJECT_TOOLS:
        assert name not in text, name


_REVIEWER_BYPASS_KEYS = [
    "CLASSPATH", "GOFLAGS", "GOTOOLCHAIN", "GOROOT", "GOPATH", "RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER",
    "RUSTFLAGS", "CARGO_HOME", "LUA_PATH", "LUA_CPATH", "LUA_CPATH_5_4", "GCC_EXEC_PREFIX", "COMPILER_PATH",
    "CPATH", "CCC_OVERRIDE_OPTIONS", "CMAKE_TOOLCHAIN_FILE", "INCLUDE", "LIB", "LIBPATH", "WINDIR", "APPDATA",
    "TEMP", "TMP", "HOME", "USERPROFILE", "MSBUILDENABLEALLPROPERTYFUNCTIONS", "A", "MY_FLAG_2", "CLICK", "LINKS",
    "SONDER_SMOKE_X", "SDL", "PYGAME", "XSDL_VIDEODRIVER",
]


@pytest.mark.parametrize("key", _REVIEWER_BYPASS_KEYS)
def test_smoke_env_allowlist_refuses_reviewer_bypass_names(key: str) -> None:
    ok, reason = M.check_smoke_env_key(key)
    assert not ok
    assert reason.startswith(f"refused env key '{key}'")
    raw = _console()
    raw["smoke"]["env"] = {key: "1"}
    assert f"smoke.env.{key}" in _errors(raw)


@pytest.mark.parametrize(
    "key",
    [
        "SDL_VIDEO_GL_DRIVER", "SDL_VIDEO_EGL_DRIVER", "SDL_OPENGL_LIBRARY", "SDL_OPENGLES_LIBRARY",
        "SDL_EGL_LIBRARY", "SDL_VULKAN_LIBRARY", "SDL_DYNAMIC_API", "SDL_SOME_LIBRARY", "PYGAME_OPENGL_LIBRARY",
    ],
)
def test_smoke_env_refuses_library_loading_sdl_keys(key: str) -> None:
    ok, reason = M.check_smoke_env_key(key)
    assert not ok and "library or driver" in reason


def test_smoke_env_driver_name_keys_stay_allowed() -> None:
    for key in ("SDL_VIDEODRIVER", "SDL_AUDIODRIVER", "SDL_RENDER_DRIVER"):
        assert M.check_smoke_env_key(key) == (True, "")
