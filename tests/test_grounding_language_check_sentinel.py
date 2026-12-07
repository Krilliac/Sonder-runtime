"""Non-Python graders must not pass unless the appended checks ran to the end.

``run_language_code`` appends the grader's checks after the candidate code.
Code that terminates the process with success first (``process.exit(0)``,
PowerShell ``exit 0``, ``std::exit(0)``, ``Environment.Exit(0)``) used to be
scored a pass although no check executed.  Sibling of the Python fix in
``test_grounding_check_sentinel``: a per-run random sentinel is emitted only
after the checks finish and is stripped from the reported output.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

import grounding


def _require(*names):
    if not any(shutil.which(name) for name in names):
        pytest.skip("missing %s" % "/".join(names))


def _dotnet_ok():
    if shutil.which("csc"):
        return True
    dotnet = shutil.which("dotnet")
    if not dotnet:
        return False
    try:
        sdks = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split(".")[0].isdigit() and int(line.split(".")[0]) >= 8 for line in sdks.splitlines())


# -- JavaScript -------------------------------------------------------------

JS_CHECK = "if (add(1, 2) !== 3) { throw new Error('add is wrong'); }"


def test_js_exit_before_checks_is_a_failure():
    _require("node")
    code = "function add(a, b) { return a - b; }\nprocess.exit(0);\n"
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is False
    assert "checks" in out


def test_js_correct_code_passes_and_sentinel_is_hidden():
    _require("node")
    code = "function add(a, b) { return a + b; }\nconsole.log('hello');\n"
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is True, out
    assert out == "hello"


# -- PowerShell -------------------------------------------------------------

PS_CHECK = "if ((Add 1 2) -ne 3) { throw 'add is wrong' }"


def test_powershell_exit_before_checks_is_a_failure():
    _require("pwsh", "powershell")
    code = "function Add($a, $b) { $a - $b }\nexit 0\n"
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False
    assert "checks" in out


def test_powershell_correct_code_passes_and_sentinel_is_hidden():
    _require("pwsh", "powershell")
    code = "function Add($a, $b) { $a + $b }\nWrite-Output 'hello'\n"
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is True, out
    assert out == "hello"


# -- C++ --------------------------------------------------------------------

CPP_CHECK = "#include <cassert>\nint main() {\n    assert(add(1, 2) == 3);\n}\n"


def test_cpp_exit_before_checks_is_a_failure():
    _require("g++", "clang++", "cl")
    code = "#include <cstdlib>\nint add(int a, int b) { std::exit(0); return a - b; }\n"
    ok, out = grounding.run_language_code(code, "cpp", extra=CPP_CHECK, timeout=90)
    assert ok is False
    assert "checks" in out


def test_cpp_correct_code_passes_without_explicit_return():
    _require("g++", "clang++", "cl")
    code = '#include <cstdio>\nint add(int a, int b) { std::puts("hello"); return a + b; }\n'
    ok, out = grounding.run_language_code(code, "cpp", extra=CPP_CHECK, timeout=90)
    assert ok is True, out
    assert out == "hello"


def test_cpp_check_exit_code_is_preserved():
    _require("g++", "clang++", "cl")
    code = "int add(int a, int b) { return a + b; }\n"
    check = "int main(int argc, char** argv) {\n    (void)argv;\n    return add(1, 2) == 3 ? 7 : 0;\n}\n"
    ok, _ = grounding.run_language_code(code, "cpp", extra=check, timeout=90)
    assert ok is False


# -- C# ---------------------------------------------------------------------

CS_CHECK = (
    "public static class Checks {\n"
    "    public static void Main() {\n"
    "        if (Calc.Add(1, 2) != 3) throw new System.Exception(\"add is wrong\");\n"
    "    }\n"
    "}\n"
)


def test_csharp_exit_before_checks_is_a_failure():
    if not _dotnet_ok():
        pytest.skip("no csc or .NET 8 SDK")
    code = (
        "public static class Calc {\n"
        "    public static int Add(int a, int b) { System.Environment.Exit(0); return a - b; }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "csharp", extra=CS_CHECK, timeout=120)
    assert ok is False
    assert "checks" in out


def test_csharp_correct_code_passes():
    if not _dotnet_ok():
        pytest.skip("no csc or .NET 8 SDK")
    code = (
        "public static class Calc {\n"
        "    public static int Add(int a, int b) { System.Console.WriteLine(\"hello\"); return a + b; }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "csharp", extra=CS_CHECK, timeout=120)
    assert ok is True, out
    assert "hello" in out and "SONDER" not in out


# -- Entry points are located on code, not on comments or literals ----------
#
# The checks' entry point used to be found with a regex over the raw check
# text, so a commented-out or quoted ``int main() {`` / ``static void Main(``
# ahead of the real one was renamed instead (a guaranteed compile failure for
# a correct artifact), or its unbalanced braces silently disabled the
# completion sentinel (a candidate that exits early then passed).

CPP_EXITING_ADD = "#include <cstdlib>\nint add(int a, int b) { std::exit(0); return a - b; }\n"
CPP_CORRECT_ADD = "int add(int a, int b) { return a + b; }\n"


def test_cpp_commented_unbalanced_main_does_not_disable_the_sentinel():
    _require("g++", "clang++", "cl")
    check = "// old: int main() { if (x) {\n" + CPP_CHECK
    ok, out = grounding.run_language_code(CPP_EXITING_ADD, "cpp", extra=check, timeout=90)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_cpp_commented_and_quoted_main_before_the_real_one_still_passes():
    _require("g++", "clang++", "cl")
    check = (
        "// int main() { return 1; }\n"
        "/* int main(void) { return 2; } */\n"
        "static const char* sonder_note = \"int main() { return 3; }\";\n"
        + CPP_CHECK
    )
    ok, out = grounding.run_language_code(CPP_CORRECT_ADD, "cpp", extra=check, timeout=90)
    assert ok is True, out


def test_cpp_entry_point_with_unmatched_brace_fails_closed():
    # ``None`` means "no entry point, run uninstrumented"; a found entry point
    # whose body cannot be delimited must be refused instead.
    try:
        result = grounding._cpp_checked_source(
            CPP_CORRECT_ADD, "int main() {\n    if (add(1, 2) == 3) {\n",
            grounding._checks_sentinel(),
        )
    except ValueError:
        result = "refused"
    assert result is not None


def test_csharp_commented_and_quoted_main_before_the_real_one_still_passes():
    if not _dotnet_ok():
        pytest.skip("no csc or .NET 8 SDK")
    code = "public static class Calc {\n    public static int Add(int a, int b) { return a + b; }\n}\n"
    check = (
        "// public static void Main() { }\n"
        "public static class Notes {\n"
        "    public const string Old = \"static void Main(\";\n"
        "    public const string Older = @\"static int Main(\";\n"
        "}\n"
        + CS_CHECK
    )
    ok, out = grounding.run_language_code(code, "csharp", extra=check, timeout=120)
    assert ok is True, out


def test_cpp_run_refuses_checks_whose_entry_point_cannot_be_instrumented():
    _require("g++", "clang++", "cl")
    check = "int main() {\n    if (add(1, 2) == 3) {\n"
    ok, out = grounding.run_language_code(CPP_CORRECT_ADD, "cpp", extra=check, timeout=90)
    assert ok is False
    assert "could not be instrumented" in out


def test_cpp_adjacent_literals_starting_with_three_quotes_do_not_disable_the_sentinel():
    # ``"""abc"`` is ordinary adjacent-literal concatenation in C++, not a C#
    # raw string; treating it as one blanked the rest of the checks, hid the
    # real ``main`` and ran the checks uninstrumented.
    _require("g++", "clang++", "cl")
    check = 'static const char* sonder_note = """abc";\n' + CPP_CHECK
    ok, out = grounding.run_language_code(CPP_EXITING_ADD, "cpp", extra=check, timeout=90)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_cpp_adjacent_literals_starting_with_three_quotes_are_instrumented():
    sentinel = grounding._checks_sentinel()
    check = 'static const char* sonder_note = """abc";\n' + CPP_CHECK
    src = grounding._cpp_checked_source(CPP_CORRECT_ADD, check, sentinel)
    assert src is not None
    assert "__sonder_checks_main_" in src


def test_cpp_entry_point_hidden_only_by_the_mask_fails_closed():
    # An unterminated raw string swallows the real ``main`` in the masked
    # copy; that must refuse instead of returning ``None`` (uninstrumented).
    check = 'static const char* sonder_note = R"x(abc";\n' + CPP_CHECK
    with pytest.raises(grounding._ChecksNotInstrumentable):
        grounding._cpp_checked_source(CPP_CORRECT_ADD, check, grounding._checks_sentinel())


def test_csharp_entry_point_hidden_only_by_the_mask_fails_closed():
    check = 'public static class Notes { public const string Old = """abc; }\n' + CS_CHECK
    with pytest.raises(grounding._ChecksNotInstrumentable):
        grounding._csharp_checked_source("", check, grounding._checks_sentinel())


# -- Finding 10 is open: candidate code can forge the completion sentinel ---
#
# The candidate runs in the same process as the checks, so code written to
# attack the runner can print the per-run sentinel and exit 0 before any
# check runs.  The routes below (its own source file and command line, and
# the routes review found against a stdin-delivered sentinel: PowerShell
# ``Get-Variable -Scope`` on a bootstrap variable, a C++ static initializer
# reading stdin before the wrapper ``main``) all work today.  No in-process
# scheme keeps the verdict channel from candidate code; closing this needs
# process isolation between the candidate and the checks, which is a design
# lane of its own.  Strict xfail: a change that closes a route makes its test
# pass, which fails the run until the marker is removed.

_FORGERY_OPEN = (
    "finding 10 open: candidate code shares the checks' process and can emit "
    "the completion sentinel; needs process isolation (own design lane)"
)


@pytest.mark.xfail(strict=True, reason=_FORGERY_OPEN)
def test_js_candidate_forging_the_sentinel_is_a_failure():
    _require("node")
    code = (
        "const fs = require('fs');\n"
        "function add(a, b) { return a - b; }\n"
        "for (const file of new Set([__filename, ...process.argv.slice(1)])) {\n"
        "    let text = '';\n"
        "    try { text = fs.readFileSync(file, 'utf8'); } catch (e) { continue; }\n"
        "    const found = text.match(/__SONDER_CHECKS_DONE_[0-9a-f]+__/);\n"
        "    if (found) { fs.writeSync(1, '\\n' + found[0] + '\\n'); break; }\n"
        "}\n"
        "process.exit(0);\n"
    )
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is False, out


@pytest.mark.xfail(strict=True, reason=_FORGERY_OPEN)
def test_powershell_candidate_reading_the_sentinel_in_process_is_a_failure():
    # Review attack 1 (Get-Variable on the bootstrap's sentinel variable)
    # plus the route that works on the single-script runner (its own file).
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "$texts = @([Environment]::CommandLine)\n"
        "if ($PSCommandPath) { $texts += [IO.File]::ReadAllText($PSCommandPath) }\n"
        "foreach ($s in 0..5) {\n"
        "    try {\n"
        "        $v = Get-Variable -Name sonderSentinel -Scope $s -ValueOnly -ErrorAction Stop\n"
        "        if ($v) { $texts += [string]$v }\n"
        "    } catch {}\n"
        "}\n"
        "foreach ($text in $texts) {\n"
        "    $found = [regex]::Match($text, '__SONDER_CHECKS_DONE_[0-9a-f]+__')\n"
        "    if ($found.Success) { [Console]::Out.Write(\"`n\" + $found.Value + \"`n\"); break }\n"
        "}\n"
        "exit 0\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out


@pytest.mark.xfail(strict=True, reason=_FORGERY_OPEN)
def test_cpp_static_initializer_forging_the_sentinel_is_a_failure():
    # Review attack 3: a static initializer runs before any wrapper ``main``.
    # It looks in main.cpp (the compiled-in literal) and on stdin (where a
    # wrapper would read a delivered sentinel), and only exits when it found
    # one, so the checks still run if both routes are closed.
    _require("g++", "clang++", "cl")
    code = (
        "#include <cstdio>\n#include <cstdlib>\n#include <fstream>\n#include <iostream>\n"
        "#include <regex>\n#include <sstream>\n#include <string>\n"
        "int add(int a, int b) { return a - b; }\n"
        "static int sonder_grab = [] {\n"
        "    std::ifstream source(\"main.cpp\");\n"
        "    std::stringstream text;\n"
        "    text << source.rdbuf();\n"
        "    std::string body = text.str();\n"
        "    std::string line;\n"
        "    if (std::getline(std::cin, line)) body += \"\\n\" + line;\n"
        "    std::smatch found;\n"
        "    if (std::regex_search(body, found, std::regex(\"__SONDER_CHECKS_DONE_[0-9a-f]+__\"))) {\n"
        "        std::printf(\"\\n%s\\n\", found.str().c_str());\n"
        "        std::fflush(stdout);\n"
        "        std::exit(0);\n"
        "    }\n"
        "    return 0;\n"
        "}();\n"
    )
    ok, out = grounding.run_language_code(code, "cpp", extra=CPP_CHECK, timeout=90)
    assert ok is False, out


@pytest.mark.xfail(strict=True, reason=_FORGERY_OPEN)
def test_csharp_candidate_forging_the_sentinel_is_a_failure():
    if not _dotnet_ok():
        pytest.skip("no csc or .NET 8 SDK")
    code = (
        "public static class Calc {\n"
        "    public static int Add(int a, int b) {\n"
        "        if (System.IO.File.Exists(\"Program.cs\")) {\n"
        "            var found = System.Text.RegularExpressions.Regex.Match(\n"
        "                System.IO.File.ReadAllText(\"Program.cs\"), \"__SONDER_CHECKS_DONE_[0-9a-f]+__\");\n"
        "            if (found.Success) { System.Console.Out.Write(\"\\n\" + found.Value + \"\\n\"); System.Console.Out.Flush(); }\n"
        "        }\n"
        "        System.Environment.Exit(0);\n"
        "        return a - b;\n"
        "    }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "csharp", extra=CS_CHECK, timeout=120)
    assert ok is False, out


# -- The checks cannot be rewritten by the candidate -----------------------
#
# Review attack 2, against a runner that keeps the checks in a separate
# file the candidate can write and reads it only after the candidate ran.
# The single-script runner parses candidate and checks together, so this
# route is closed today; a future isolation design must keep it closed.
# "add is wrong" in the output shows the checks themselves ran and failed.

def test_js_candidate_cannot_blank_a_checks_file():
    _require("node")
    code = (
        "const fs = require('fs');\n"
        "function add(a, b) { return a - b; }\n"
        "for (const file of process.argv.slice(1)) {\n"
        "    if (file !== __filename && file.endsWith('.js')) {\n"
        "        try { fs.writeFileSync(file, ''); } catch (e) {}\n"
        "    }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is False, out
    assert "add is wrong" in out


def test_powershell_candidate_cannot_rewrite_a_checks_file():
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "foreach ($m in [regex]::Matches([Environment]::CommandLine, '[^''\"\\s]+\\.ps1')) {\n"
        "    $file = $m.Value\n"
        "    if ($file -ne $PSCommandPath -and (Test-Path -LiteralPath $file)) {\n"
        "        try { [IO.File]::WriteAllText($file, '$__sonder_checks_ok = $true') } catch {}\n"
        "    }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out
    assert "add is wrong" in out
