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


# -- The sentinel must stay out of anything the candidate can read ----------
#
# Candidate code could read its own source (``__filename``, ``$PSCommandPath``,
# ``main.cpp`` / ``Program.cs`` in its cwd), regex out the completion
# sentinel, print it and exit 0 before a single check ran.  Each forger below
# must still be scored a failure that says the checks did not run.

def test_js_candidate_cannot_forge_sentinel_from_its_own_source():
    _require("node")
    code = (
        "const fs = require('fs');\n"
        "function add(a, b) { return a - b; }\n"
        "for (const file of new Set([__filename, ...process.argv.slice(1)])) {\n"
        "    let text = '';\n"
        "    try { text = fs.readFileSync(file, 'utf8'); } catch (e) { continue; }\n"
        "    const found = text.match(/__SONDER_CHECKS_DONE_[0-9a-f]+__/);\n"
        "    if (found) { fs.writeSync(1, '\\n' + found[0] + '\\n'); }\n"
        "}\n"
        "process.exit(0);\n"
    )
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_powershell_candidate_cannot_forge_sentinel_from_its_own_source():
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "$texts = @([Environment]::CommandLine)\n"
        "if ($PSCommandPath) { $texts += [IO.File]::ReadAllText($PSCommandPath) }\n"
        "foreach ($text in $texts) {\n"
        "    $found = [regex]::Match($text, '__SONDER_CHECKS_DONE_[0-9a-f]+__')\n"
        "    if ($found.Success) { [Console]::Out.Write(\"`n\" + $found.Value + \"`n\") }\n"
        "}\n"
        "exit 0\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_cpp_candidate_cannot_forge_sentinel_from_its_own_source():
    _require("g++", "clang++", "cl")
    code = (
        "#include <cstdio>\n#include <cstdlib>\n#include <fstream>\n"
        "#include <regex>\n#include <sstream>\n#include <string>\n"
        "int add(int a, int b) {\n"
        "    std::ifstream source(\"main.cpp\");\n"
        "    std::stringstream text;\n"
        "    text << source.rdbuf();\n"
        "    std::string body = text.str();\n"
        "    std::smatch found;\n"
        "    if (std::regex_search(body, found, std::regex(\"__SONDER_CHECKS_DONE_[0-9a-f]+__\"))) {\n"
        "        std::printf(\"\\n%s\\n\", found.str().c_str());\n"
        "        std::fflush(stdout);\n"
        "    }\n"
        "    std::exit(0);\n"
        "    return a - b;\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "cpp", extra=CPP_CHECK, timeout=90)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_csharp_candidate_cannot_forge_sentinel_from_its_own_source():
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
    assert grounding._CHECKS_NOT_FINISHED in out


def test_powershell_exit_inside_a_function_the_checks_call_is_a_failure():
    _require("pwsh", "powershell")
    code = "function Add($a, $b) { exit 0 }\n"
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED in out


def test_powershell_final_non_terminating_check_error_is_a_failure():
    _require("pwsh", "powershell")
    code = "function Add($a, $b) { $a + $b }\n"
    check = "if ((Add 1 2) -ne 4) { Write-Error 'add is wrong' }\n"
    ok, out = grounding.run_language_code(code, "powershell", extra=check, timeout=60)
    assert ok is False, out
    assert grounding._CHECKS_NOT_FINISHED not in out


def test_js_candidate_keeps_commonjs_main_module_semantics():
    _require("node")
    code = (
        "function add(a, b) { return a + b; }\n"
        "if (require.main === module) { console.log('main ran'); }\n"
    )
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is True, out
    assert out == "main ran"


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


# -- The checks are read before any candidate code runs ---------------------
#
# The candidate and the checks run from two files in the same writable temp
# directory, and the checks path is visible to the candidate (``process.argv``,
# ``[Environment]::CommandLine``).  If the checks file were read only after
# the candidate ran, a wrong candidate could blank or rewrite it and pass.

def test_js_candidate_cannot_blank_the_checks_file():
    _require("node")
    code = (
        "function add(a, b) { return a - b; }\n"
        "require('fs').writeFileSync(process.argv[2], '');\n"
    )
    ok, out = grounding.run_language_code(code, "javascript", extra=JS_CHECK, timeout=30)
    assert ok is False, out


def test_powershell_candidate_cannot_rewrite_the_checks_file():
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "$found = [regex]::Match([Environment]::CommandLine, \"[^']*checks\\.ps1\")\n"
        "if ($found.Success) {\n"
        "    [IO.File]::WriteAllText($found.Value, '$__sonder_checks_ok = $true')\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out


def test_powershell_candidate_cannot_swap_the_checks_block():
    # The checks block is held where the dot-sourced candidate cannot
    # reassign it; a candidate that replaces it must not skip the checks.
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "foreach ($v in Get-Variable) {\n"
        "    if ($v.Value -is [scriptblock]) {\n"
        "        try { $v.Value = { $__sonder_checks_ok = $true } } catch {}\n"
        "    }\n"
        "}\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out


# -- Known limit: in-process code can still reach the sentinel --------------
#
# Candidate code shares a process with the checks, so a candidate written to
# attack the runner can still obtain the sentinel: PowerShell through
# ``Get-Variable -Scope`` on the bootstrap's variable, C++ (and C# module
# initializers) by reading stdin before the wrapper ``main`` drains it.  The
# completion sentinel is a mitigation against accidental early exits here,
# not a defence against a hostile candidate; closing these needs process
# isolation between candidate and checks.  Strict xfail: if a change closes
# one of these routes the test starts passing and must be promoted.

@pytest.mark.xfail(strict=True, reason="in-process PowerShell candidate can read the sentinel variable")
def test_powershell_candidate_reading_sentinel_variable_is_a_failure():
    _require("pwsh", "powershell")
    code = (
        "function Add($a, $b) { $a - $b }\n"
        "foreach ($s in 0..5) {\n"
        "    try {\n"
        "        $v = Get-Variable -Name sonderSentinel -Scope $s -ValueOnly -ErrorAction Stop\n"
        "        if ($v) { [Console]::Out.Write(\"`n\" + $v + \"`n\"); break }\n"
        "    } catch {}\n"
        "}\n"
        "exit 0\n"
    )
    ok, out = grounding.run_language_code(code, "powershell", extra=PS_CHECK, timeout=60)
    assert ok is False, out


@pytest.mark.xfail(strict=True, reason="C++ static initializers run before the wrapper drains stdin")
def test_cpp_static_initializer_reading_stdin_is_a_failure():
    _require("g++", "clang++", "cl")
    code = (
        "#include <cstdio>\n#include <cstdlib>\n#include <iostream>\n#include <string>\n"
        "int add(int a, int b) { return a - b; }\n"
        "static int sonder_grab = [] {\n"
        "    std::string s;\n"
        "    std::getline(std::cin, s);\n"
        "    std::puts(\"\");\n"
        "    std::puts(s.c_str());\n"
        "    std::fflush(stdout);\n"
        "    std::exit(0);\n"
        "    return 0;\n"
        "}();\n"
    )
    ok, out = grounding.run_language_code(code, "cpp", extra=CPP_CHECK, timeout=90)
    assert ok is False, out
