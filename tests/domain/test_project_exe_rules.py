"""argv[0] policy (design section 10.1a, B3). Pure decisions; the resolver is L7."""

from __future__ import annotations

import sys

import pytest

from sonder_runtime.domain.projects import exe_rules as E


def test_refused_extensions_cover_design_and_task_lists() -> None:
    required = {".bat", ".cmd", ".com", ".ps1", ".vbs", ".js", ".wsf", ".lnk", ".scr", ".msi", ".hta"}
    design = {".psm1", ".vbe", ".jse", ".wsh", ".msp", ".cpl", ".pif"}
    assert (required | design) <= E.REFUSED_EXTENSIONS


@pytest.mark.parametrize(
    "name",
    ["python", "node", "dotnet", "cl", "g++", "gcc", "clang", "clang++", "cmake", "go", "cargo", "rustc", "javac", "java", "lua", "love"],
)
def test_toolchain_names_accepted(name: str) -> None:
    d = E.classify_argv0(name)
    assert d.ok and d.kind == "toolchain" and d.value == name


@pytest.mark.parametrize(
    "name",
    ["cmd", "powershell", "pwsh", "bash", "sh", "npm", "npx", "pip", "py", "curl", "wget", "msiexec", "CMD", "PowerShell", "cmd.exe", "powershell.exe", "py.exe"],
)
def test_shell_and_launcher_names_refused(name: str) -> None:
    d = E.classify_argv0(name)
    assert not d.ok and d.code == "refused_program"
    assert name in d.reason


@pytest.mark.parametrize(
    "target",
    ["run.bat", "tools/run.cmd", "a/b.com", "x.ps1", "x.vbs", "x.js", "x.wsf", "x.lnk", "x.scr", "x.msi", "x.hta", "bin/RUN.BAT", "x.PS1", "x.cpl"],
)
def test_refused_extensions_are_refused_anywhere(target: str) -> None:
    d = E.classify_argv0(target)
    assert not d.ok and d.code == "refused_extension"
    assert d.reason


def test_project_relative_exe_accepted_on_windows() -> None:
    d = E.classify_argv0("bin/Game.exe")
    assert d.ok and d.kind == "project" and d.value == "bin/Game.exe"
    assert d.built_from_project is True
    assert E.classify_argv0("Game.exe").kind == "project"
    assert E.classify_argv0("BIN/GAME.EXE").ok


def test_extensionless_project_target_refused_on_windows_allowed_on_posix() -> None:
    d = E.classify_argv0("bin/game")
    assert not d.ok and d.code == "extensionless_target"
    d = E.classify_argv0("bin/game", platform="posix")
    assert d.ok and d.kind == "project"
    assert not E.classify_argv0("bin/run.sh.bat", platform="posix").ok
    assert not E.classify_argv0("game", platform="windows").ok  # not allowlisted, not .exe


def test_other_extensions_refused_on_windows() -> None:
    d = E.classify_argv0("bin/game.dll")
    assert not d.ok and d.code == "not_exe"
    assert not E.classify_argv0("bin/game.py").ok


@pytest.mark.parametrize(
    "target",
    ["/usr/bin/python", "C:/Python/python.exe", "C:\\x\\a.exe", "\\\\srv\\s\\a.exe", "../a.exe", "bin/../../a.exe", "./a.exe", "a\\b.exe", "", "bin/a.exe ", "a.exe."],
)
def test_absolute_and_escaping_targets_refused(target: str) -> None:
    d = E.classify_argv0(target)
    assert not d.ok
    assert d.code in {"absolute_path", "bad_path", "empty"}


def test_no_pathext_expansion() -> None:
    assert E.toolchain_file_name("python", "windows") == "python.exe"
    assert E.toolchain_file_name("python", "posix") == "python"
    assert E.accepts_search_candidate("python.exe", "python", "windows")
    assert E.accepts_search_candidate("PYTHON.EXE", "python", "windows")
    for skipped in ("python.bat", "python.cmd", "python.com", "python.ps1", "python.exe.bat", "python.exe "):
        assert not E.accepts_search_candidate(skipped, "python", "windows")
    assert not E.accepts_search_candidate("python.exe", "python", "posix")
    assert E.accepts_search_candidate("python", "python", "posix")
    assert "python.bat" not in E.search_candidate_names("python", "windows")
    assert E.search_candidate_names("node", "windows") == ("node.exe",)


def test_not_found_message_names_the_shim_rule() -> None:
    assert E.not_found_reason("python", "windows") == "python.exe not found on PATH (shims such as .bat/.cmd are not run)"


WIN = r"C:\Users\n\Sonder\workspaces\projects\game"


def test_filter_path_entries_windows() -> None:
    entries = [
        "",
        ".",
        "relative\\bin",
        r"C:\Python313",
        r"c:\users\n\sonder\workspaces\projects\game",
        r"C:\Users\N\Sonder\workspaces\projects\GAME\bin",
        r"C:\runtime\cwd",
        r"C:\Sonder\venv\Scripts",
        r"C:\Sonder\venv",
        r"C:\Program Files\nodejs",
        r"C:\Python313x",
    ]
    out = E.filter_path_entries(
        entries,
        project_root=WIN,
        runtime_cwd=r"C:\runtime\cwd",
        excluded_prefixes=[r"C:\Sonder\venv", r"C:\Sonder"],
        platform="windows",
    )
    assert out == [r"C:\Python313", r"C:\Program Files\nodejs", r"C:\Python313x"]


def test_filter_path_entries_cwd_subfolders_not_excluded_and_trailing_slash() -> None:
    out = E.filter_path_entries(
        ["C:\\runtime\\cwd\\", "C:\\runtime\\cwd\\tools", "C:/Python313/"],
        project_root=WIN,
        runtime_cwd=r"C:\runtime\cwd",
        excluded_prefixes=[],
        platform="windows",
    )
    assert out == ["C:\\runtime\\cwd\\tools", "C:/Python313/"]


def test_filter_path_entries_posix() -> None:
    out = E.filter_path_entries(
        ["", ".", "bin", "/usr/bin", "/proj/game/bin", "/opt/sonder/venv/bin", "/Usr/bin2", "/cwd"],
        project_root="/proj/game",
        runtime_cwd="/cwd",
        excluded_prefixes=["/opt/sonder"],
        platform="posix",
    )
    assert out == ["/usr/bin", "/Usr/bin2"]


def test_msvcrt_quote_cases() -> None:
    q = E.msvcrt_quote
    assert q([]) == ""
    assert q(["a"]) == "a"
    assert q(["a b"]) == '"a b"'
    assert q([""]) == '""'
    assert q(['a"b']) == '"a\\"b"'
    assert q(["a\\"]) == "a\\"
    assert q(["a b\\"]) == '"a b\\\\"'
    assert q(['a\\"b']) == '"a\\\\\\"b"'
    assert q(['"&calc']) == '"\\"&calc"'
    assert q(["100%", "a^b", "x&y"]) == "100% a^b x&y"
    assert q(["a\tb"]) == '"a\tb"'


def test_msvcrt_quote_rejects_nul() -> None:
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
        assert parse("prog " + E.msvcrt_quote(argv))[1:] == argv, argv
