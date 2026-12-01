"""Fail-closed platform, toolchain shadowing, PATH filtering and argv quoting (review of L2)."""

from __future__ import annotations

import sys

import pytest

from sonder_runtime.domain.projects import exe_rules as E


@pytest.mark.parametrize("platform", ["win32", "nt", "Windows", "", "WINDOWS", "Posix", "linux", None])
def test_unknown_platform_fails_closed_everywhere(platform) -> None:
    with pytest.raises(ValueError):
        E.classify_argv0("bin/game", platform=platform)
    with pytest.raises(ValueError):
        E.toolchain_file_name("python", platform)
    with pytest.raises(ValueError):
        E.search_candidate_names("python", platform)
    with pytest.raises(ValueError):
        E.accepts_search_candidate("python.exe", "python", platform)
    with pytest.raises(ValueError):
        E.not_found_reason("python", platform)
    with pytest.raises(ValueError):
        E.filter_path_entries([], project_root="C:\\p", runtime_cwd="C:\\c", excluded_prefixes=[], platform=platform)


def test_require_platform_accepts_exactly_two_values() -> None:
    assert E.require_platform("windows") == "windows"
    assert E.require_platform("posix") == "posix"


def test_toolchain_names_plus_exe_are_not_project_targets() -> None:
    for target in ("python.exe", "node.exe", "bin/python.exe", "Python.EXE", "tools/dotnet.exe", "g++.exe"):
        d = E.classify_argv0(target)
        assert not d.ok and d.code == "toolchain_shadow", target
    d = E.classify_argv0("bin/python", platform="posix")
    assert not d.ok and d.code == "toolchain_shadow"
    assert E.classify_argv0("pythonista.exe").ok
    assert E.classify_argv0("bin/game.exe").ok


def test_filter_path_entries_drops_device_namespace_and_dot_space_components() -> None:
    entries = [
        "\\\\?\\D:\\proj\\bin",
        "\\\\.\\D:\\proj\\bin",
        "//?/D:/proj/bin",
        "D:\\proj.\\bin",
        "D:\\proj \\bin",
        "D:\\proj::$INDEX_ALLOCATION\\bin",
        "D:\\proj:\\bin",
        "D:/proj:stream/bin",
        "D:\\ok\\bin",
        "D:\\ok.d\\bin",
    ]
    out = E.filter_path_entries(
        entries, project_root="D:\\proj", runtime_cwd="D:\\cwd", excluded_prefixes=[], platform="windows"
    )
    assert out == ["D:\\ok\\bin", "D:\\ok.d\\bin"]
    # Posix directory names may legitimately end in a dot.
    assert E.filter_path_entries(
        ["/opt/x./bin"], project_root="/p", runtime_cwd="/c", excluded_prefixes=[], platform="posix"
    ) == ["/opt/x./bin"]


def test_msvcrt_quote_cases() -> None:
    q = E.msvcrt_quote
    assert q([]) == ""
    assert q(["p", "a b"]) == 'p "a b"'
    assert q(["p", ""]) == 'p ""'
    assert q(["p", 'a"b']) == 'p "a\\"b"'
    assert q(["p", "a\\"]) == "p a\\"
    assert q(["p", "a b\\"]) == 'p "a b\\\\"'
    assert q(["p", 'a\\"b']) == 'p "a\\\\\\"b"'
    assert q(["p", '"&calc']) == 'p "\\"&calc"'
    assert q(["p", "100%", "a^b", "x&y"]) == "p 100% a^b x&y"
    assert q(["p", "a\tb"]) == 'p "a\tb"'


def test_msvcrt_quote_argv0_has_no_escapes() -> None:
    q = E.msvcrt_quote
    assert q(["prog"]) == "prog"
    assert q(["C:\\Program Files\\x.exe", "a"]) == '"C:\\Program Files\\x.exe" a'
    assert q(["C:\\dir\\x.exe"]) == "C:\\dir\\x.exe"
    assert q(["C:\\dir\\"]) == "C:\\dir\\"  # trailing backslash is fine without a space
    assert q([""]) == '""'
    with pytest.raises(ValueError):
        q(['a"b'])
    with pytest.raises(ValueError):
        q(["C:\\Program Files\\"])
    with pytest.raises(ValueError):
        q(["a b\\", "x"])


def test_msvcrt_quote_rejects_nul() -> None:
    with pytest.raises(ValueError):
        E.msvcrt_quote(["p", "a\0b"])
    with pytest.raises(ValueError):
        E.msvcrt_quote(["a\0b"])


@pytest.mark.skipif(sys.platform != "win32", reason="CommandLineToArgvW is Windows only")
def test_msvcrt_quote_round_trips_through_commandlinetoargvw() -> None:
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    def parse(cmdline: str) -> list[str]:
        n = ctypes.c_int(0)
        ptr = shell32.CommandLineToArgvW(cmdline, ctypes.byref(n))
        assert ptr
        try:
            return [ptr[i] for i in range(n.value)]
        finally:
            kernel32.LocalFree(ptr)

    argv0_cases = [
        "prog",
        "C:\\Program Files\\x.exe",
        "C:\\dir\\x.exe",
        "C:\\dir\\",
        "bin\\Game.exe",
        "with\ttab.exe",
        "\\\\server\\share\\a b.exe",
    ]
    for argv0 in argv0_cases:
        assert parse(E.msvcrt_quote([argv0, "x y", 'q"q'])) == [argv0, "x y", 'q"q'], argv0
        assert parse(E.msvcrt_quote([argv0])) == [argv0], argv0

    table = [
        ["a"],
        ["a b"],
        [""],
        ['a"b'],
        ["a\\"],
        ["a b\\"],
        ['a\\"b'],
        ["a\\\\"],
        ['"&calc'],
        ["100%", "a^b", "x&y", "p|q", "(x)"],
        ["tab\there"],
        ["trailing space "],
        ['"'],
        ['""'],
        ["\\\\server\\share"],
        ["--flag=with space", '--x="q"'],
    ]
    for argv in table:
        assert parse(E.msvcrt_quote(["prog", *argv])) == ["prog", *argv], argv
