"""The code gate and bug review across languages.

Selection is pure and table driven.  Static checkers are exercised for real
when the toolchain is installed (otherwise the test skips, and the report of a
run names which were skipped).  The static tier must never contain a checker
that can execute code while checking.
"""
import shutil
import subprocess

import pytest

import server
from sonder_runtime.adapters.execution_tools import code_runner, web_code_checks
from sonder_runtime.application.chat import code_review as review
from sonder_runtime.domain import web_code_gate_policy as policy


def fence(tag, body):
    return "Here:\n\n```%s\n%s\n```\n" % (tag, body)


def have(*names):
    return any(shutil.which(n) for n in names)


def _node_has_strip_types():
    """True when node on PATH has node:module.stripTypeScriptTypes (Node 22.13+)."""
    node = shutil.which("node")
    if node is None:
        return False
    try:
        probe = subprocess.run(
            [node, "-e", "process.exit(typeof require('node:module').stripTypeScriptTypes==='function'?0:%d)"
             % web_code_checks.NO_STRIP_TYPES_EXIT],
            capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


# --- selection --------------------------------------------------------------------------


@pytest.mark.parametrize("tag,language", [
    ("js", "javascript"), ("ts", "typescript"), ("typescript", "typescript"),
    ("json", "json"), ("yaml", "yaml"), ("yml", "yaml"), ("toml", "toml"), ("xml", "xml"),
    ("html", "html"), ("svg", "svg"), ("bash", "bash"), ("sh", "bash"),
    ("powershell", "powershell"), ("pwsh", "powershell"), ("ps1", "powershell"),
    ("c", "c"), ("cpp", "cpp"), ("c++", "cpp"), ("java", "java"), ("go", "go"),
    ("golang", "go"), ("ruby", "ruby"),
    ("php", "php"), ("lua", "lua"),
])
def test_gate_targets_cover_every_checked_language(tag, language):
    assert policy.web_code_gate_targets(fence(tag, "x")) == [(language, "x")]
    assert language in policy.CHECKED_LANGUAGES


@pytest.mark.parametrize("tag", ["perl", "kotlin", "swift", "sql", "csharp", "r", "zsh", "dart", "rust"])
def test_languages_without_a_checker_are_not_gate_targets(tag):
    assert policy.web_code_gate_targets(fence(tag, "x = 1;")) == []
    assert policy.review_code_blocks(fence(tag, "x = 1;")) == [(
        {"csharp": "csharp"}.get(tag, tag), "x = 1;")]


@pytest.mark.parametrize("tag", [
    "text", "txt", "console", "output", "log", "plaintext", "diff", "patch", "markdown",
    "csv", "json", "yaml", "toml", "xml", "mermaid", "terminal",
])
def test_review_excludes_output_data_and_prose_blocks(tag):
    assert policy.review_code_blocks(fence(tag, "a: 1\nb: 2")) == []


def test_review_covers_untagged_code_but_not_transcripts():
    code = "int main() {\n  int x = 1;\n  return x;\n}"
    assert policy.review_code_blocks(fence("", code)) == [("unknown", code)]
    assert policy.review_code_blocks(fence("", "$ ls -la\ntotal 4\n$ pwd")) == []
    assert policy.review_code_blocks(fence("", "just some words")) == []


def test_tiers_are_consistent_and_perl_is_never_checked_or_run():
    assert web_code_checks.STATIC_TIER == policy.CHECKED_LANGUAGES
    assert "perl" not in web_code_checks.STATIC_TIER  # perl -c runs BEGIN blocks
    assert "perl" not in policy.EXECUTABLE_LANGUAGES
    assert not {"bash", "powershell", "c", "cpp", "rust", "csharp"} & policy.EXECUTABLE_LANGUAGES
    for language in policy.EXECUTABLE_LANGUAGES:
        assert language in code_runner.SUPPORTED_LANGUAGES
    with pytest.raises(ValueError):
        web_code_checks.check_block("perl", "BEGIN { system('x') }", allow_execution=True)
    assert policy.web_code_gate_targets(fence("perl", "BEGIN { system('x') }")) == []


def test_shell_is_never_executed_even_when_execution_is_allowed(monkeypatch):
    monkeypatch.setattr(
        web_code_checks, "run_block", lambda *a, **k: pytest.fail("shell must not be run"),
    )
    for language, code in (("bash", "echo hi"), ("powershell", "Get-Date")):
        try:
            result = web_code_checks.check_block(language, code, allow_execution=True)
        except web_code_checks.WebCheckUnavailable:
            continue
        assert result["executed"] is False


@pytest.mark.parametrize("language,code,runs", [
    ("go", "package main\nfunc main() { println(1) }", True),
    ("ruby", "x = gets", False),
    ("go", "reader := bufio.NewReader(os.Stdin)\nfmt.Scanln(&x)", False),
    ("java", "Scanner s = new Scanner(System.in);", False),
    ("javascript", "document.title = 'x'", False),
    ("lua", "print(1)", True),
])
def test_execution_skips_stdin_network_and_browser_code(language, code, runs):
    assert policy.runs_on_host(language, code) is runs


# --- real static checkers (skip when the toolchain is missing) ---------------------------


@pytest.mark.skipif(not have("bash") and not code_runner.sonder_paths.bash_executable(),
                    reason="bash not installed")
def test_bash_syntax_error_is_found():
    bad = web_code_checks.check_block("bash", "if [ -f x ]; then\n  echo hi\n", allow_execution=False)
    assert bad["error"] and "syntax error" in bad["error"]
    assert web_code_checks.check_block("bash", "echo hi | wc -l", allow_execution=False)["error"] is None


@pytest.mark.skipif(not have("pwsh", "powershell"), reason="PowerShell not installed")
def test_powershell_parse_error_is_found_without_running():
    bad = web_code_checks.check_block(
        "powershell", "Get-ChildItem | ForEach-Object { $_.Name\n", allow_execution=True,
    )
    assert bad["error"] and bad["error"].startswith("line 1")
    ok = web_code_checks.check_block(
        "powershell", "Write-Output 'hi'; Remove-Item C:\\definitely\\not\\here -ErrorAction Stop",
        allow_execution=True,
    )
    assert ok["error"] is None and ok["executed"] is False


@pytest.mark.skipif(not have("gcc", "clang", "clang-cl"), reason="no C compiler")
def test_c_syntax_error_is_found_and_missing_headers_are_inconclusive():
    bad = web_code_checks.check_block("c", "int main(void) { return 0 }", allow_execution=False)
    assert bad["error"] and "error" in bad["error"]
    good = web_code_checks.check_block(
        "c", "#include <stdio.h>\nint main(void){ puts(\"hi\"); return 0; }", allow_execution=True,
    )
    assert good["error"] is None and good["executed"] is False
    missing = web_code_checks.check_block(
        "c", "#include <definitely_missing_header.h>\nint main(void){return 0;}",
        allow_execution=False,
    )
    assert missing["error"] is None and missing["inconclusive"] is True


@pytest.mark.skipif(not have("g++", "clang++", "clang-cl"), reason="no C++ compiler")
def test_cpp_syntax_error_is_found():
    bad = web_code_checks.check_block(
        "cpp", "#include <vector>\nint main(){ std::vector<int> v; v.push_back(1) }",
        allow_execution=False,
    )
    assert bad["error"]
    good = web_code_checks.check_block(
        "cpp", "#include <vector>\nint main(){ std::vector<int> v; v.push_back(1); }",
        allow_execution=False,
    )
    assert good["error"] is None


def test_rust_has_no_checker_and_is_reviewed_as_an_unchecked_language():
    assert "rust" not in policy.CHECKED_LANGUAGES and "rust" not in web_code_checks.STATIC_TIER
    assert policy.web_code_gate_targets(fence("rust", "fn main() { let x = ; }")) == []
    assert policy.review_code_blocks(fence("rs", "fn main() {}")) == [("rust", "fn main() {}")]
    with pytest.raises(ValueError):
        web_code_checks.check_block("rust", "fn main() {}", allow_execution=True)


@pytest.mark.skipif(not _node_has_strip_types(), reason="node lacks stripTypeScriptTypes (needs 22.13+)")
def test_typescript_types_are_stripped_not_executed():
    bad = web_code_checks.check_block(
        "typescript", "function f(a: string): void {\n", allow_execution=False,
    )
    assert bad["error"]
    good = web_code_checks.check_block(
        "typescript", "const x: number = 1;\nfunction f(a: string): number { return a.length + x; }",
        allow_execution=False,
    )
    assert good["error"] is None
    enum = web_code_checks.check_block(
        "typescript", "enum A { B }\nconsole.log(A.B);", allow_execution=False,
    )
    assert enum["error"] is None and enum["inconclusive"] is True


@pytest.mark.skipif(not _node_has_strip_types(), reason="node lacks stripTypeScriptTypes (needs 22.13+)")
@pytest.mark.parametrize("code", [
    # The phrase sits on the error line, so node echoes it into stderr: the old
    # stderr-substring fallback would have called these inconclusive.
    "const s: string = 'stripTypeScriptTypes is not a function'; function f( {\n",
    "let x: number = ; // stripTypeScriptTypes is not a function\n",
])
def test_typescript_error_is_reported_even_when_source_echoes_the_missing_feature_phrase(code):
    bad = web_code_checks.check_block("typescript", code, allow_execution=False)
    assert bad["error"]
    assert bad["inconclusive"] is False


def test_typescript_without_strip_types_is_inconclusive_not_a_defect(monkeypatch):
    # The guard in the strip script reports a missing feature with a sentinel exit.
    monkeypatch.setattr(web_code_checks, "_which", lambda *names: "node")
    monkeypatch.setattr(
        web_code_checks.code_check, "_run_external_process",
        lambda *a, **k: (web_code_checks.NO_STRIP_TYPES_EXIT, "", "", False),
    )
    verdict = web_code_checks.check_block(
        "typescript", "const x: number = 1;", allow_execution=False,
    )
    assert verdict["error"] is None and verdict["inconclusive"] is True


def test_data_formats_are_parsed_in_process():
    assert web_code_checks.check_block("json", '{"a": }', allow_execution=False)["error"]
    assert web_code_checks.check_block("json", '{"a": 1}', allow_execution=False)["error"] is None
    illustrative = web_code_checks.check_block("json", '{"a": ...}', allow_execution=False)
    assert illustrative["error"] is None and illustrative["inconclusive"] is True
    assert web_code_checks.check_block("toml", "a = ", allow_execution=False)["error"]
    assert web_code_checks.check_block("toml", "a = 1", allow_execution=False)["error"] is None
    assert web_code_checks.check_block("xml", "<a><b></a>", allow_execution=False)["error"]
    assert web_code_checks.check_block("xml", "<a/><b/>", allow_execution=False)["error"] is None


def _yaml_importable():
    try:
        import yaml  # noqa: F401
    except ImportError:
        return False
    return True


def _worker_with_yaml(monkeypatch, tmp_path, setup):
    """Point the gate at a wrapper that runs ``setup`` and then the real markup worker."""
    wrapper = tmp_path / "markup_worker_wrapper.py"
    wrapper.write_text(
        "import runpy, sys, types\n" + setup
        + "sys.argv[0] = %r\n" % web_code_checks._WORKER
        + "runpy.run_path(sys.argv[0], run_name='__main__')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(web_code_checks, "_WORKER", str(wrapper))


# PyYAML's shape: parse failures are ParserError / ScannerError, subclasses of YAMLError.
_STUB_YAML = """\
yaml = types.ModuleType('yaml')
class YAMLError(Exception): pass
class MarkedYAMLError(YAMLError): pass
class ParserError(MarkedYAMLError): pass
def safe_load_all(text):
    if text.count('[') != text.count(']'):
        raise ParserError('while parsing a flow sequence')
    return iter([{}])
yaml.YAMLError, yaml.ParserError, yaml.safe_load_all = YAMLError, ParserError, safe_load_all
sys.modules['yaml'] = yaml
"""


def test_yaml_error_subclass_is_reported_without_pyyaml_installed(monkeypatch, tmp_path):
    _worker_with_yaml(monkeypatch, tmp_path, _STUB_YAML)
    bad = web_code_checks.check_block("yaml", "a: [1, 2", allow_execution=False)
    assert bad["error"].startswith("YAML error: while parsing a flow sequence")
    assert web_code_checks.check_block("yaml", "a: 1", allow_execution=False) == {
        "error": None, "inconclusive": False, "executed": False,
    }


@pytest.mark.skipif(not _yaml_importable(), reason="PyYAML not installed")
def test_yaml_error_is_found():
    assert web_code_checks.check_block("yaml", "a: [1, 2", allow_execution=False)["error"]
    assert web_code_checks.check_block("yaml", "a: 1", allow_execution=False)["error"] is None


@pytest.mark.parametrize("language,tool,bad,good", [
    ("go", "gofmt", "func main() {", "func main() {}"),
    ("ruby", "ruby", "def f(\n  1\n", "def f\n  1\nend"),
    ("php", "php", "echo (1 + ;", "echo 1;"),
    ("lua", "luac", "x = = 1", "x = 1"),
    ("java", "javac", "class A { void f( }", "class A { void f() {} }"),
])
def test_other_toolchains_when_installed(language, tool, bad, good):
    if not have(tool) and not (tool == "luac" and have("luac5.4", "luac5.3", "luac5.1")):
        pytest.skip("%s not installed" % tool)
    assert web_code_checks.check_block(language, bad, allow_execution=False)["error"]
    assert web_code_checks.check_block(language, good, allow_execution=False)["error"] is None


@pytest.mark.parametrize("language,code", [
    ("go", "func main() {}"), ("ruby", "puts 1"), ("php", "echo 1;"),
    ("lua", "x = 1"), ("java", "class A {}"), ("yaml", "a: 1"),
])
def test_missing_toolchain_is_typed_unavailable_and_gate_is_inconclusive(
    monkeypatch, tmp_path, language, code,
):
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: None)
    # YAML is parsed in the worker subprocess: hide PyYAML there, then run the real worker.
    _worker_with_yaml(monkeypatch, tmp_path, "sys.modules['yaml'] = None\n")
    with pytest.raises(web_code_checks.WebCheckUnavailable):
        web_code_checks.check_block(language, code, allow_execution=False)
    reply = fence(language, code)
    assert server._apply_code_gate(reply, allow_execution=False) == (reply, None, False)


def test_executable_language_missing_toolchain_is_unavailable(monkeypatch):
    monkeypatch.setattr(web_code_checks, "STATIC_CHECKERS", {
        **web_code_checks.STATIC_CHECKERS,
        "ruby": lambda code, timeout: {"error": None, "inconclusive": False},
    })
    monkeypatch.setattr(
        web_code_checks.code_runner, "run_code",
        lambda *a, **k: {"ok": False, "error": code_runner.SUPPORTED_LANGUAGES["ruby"]["missing"]},
    )
    with pytest.raises(web_code_checks.WebCheckUnavailable):
        web_code_checks.check_block("ruby", "puts 1", allow_execution=True)


# --- the gate repairs a non-JS language ------------------------------------------------------


@pytest.mark.skipif(not have("gcc", "clang", "clang-cl"), reason="no C compiler")
def test_c_block_is_repaired_with_a_named_prompt(monkeypatch):
    prompts = []
    bad = fence("c", "int main(void) { return 0 }")
    good = fence("c", "int main(void) { return 0; }")
    out = server._apply_code_gate(
        bad, interaction_id="iid-c", regenerate=lambda p: prompts.append(p) or good,
        allow_execution=False,
    )
    assert out == (good, None, True)
    assert "The C code block" in prompts[0]


@pytest.mark.skipif(not have("bash") and not code_runner.sonder_paths.bash_executable(),
                    reason="bash not installed")
def test_bash_failure_banner_names_the_shell_script(monkeypatch):
    monkeypatch.setattr(server, "_record_code_gate_failure", lambda iid: None)
    bad = fence("bash", "if true; then\n  echo hi\n")
    reply, verified, _ = server._apply_code_gate(
        bad, interaction_id="iid-sh", regenerate=lambda p: bad, allow_execution=False,
    )
    assert verified is False and "NOT VERIFIED: the shell script block" in reply


# --- review for a language with no checker -----------------------------------------------------


KOTLIN = "Here:\n\n```kotlin\nfun total(xs: List<Int>): Int {\n    var r = 0\n    for (x in xs) r += x\n    return r\n}\n```\n"
KOTLIN_FIXED = KOTLIN.replace("var r = 0", "var r = 0 // running sum").replace(
    "return r", "return r // done")


def test_review_is_accepted_for_an_unchecked_language(monkeypatch):
    monkeypatch.setattr(server, "_code_gate_allow_runtime_execution", lambda: False)
    monkeypatch.setattr(server, "_make_generate", lambda *a, **k: (lambda p, h=None: KOTLIN_FIXED))
    reply, verified, repaired, _usage = server._gate_answer_code(
        KOTLIN, iid="iid-kt", prompt="sum", history=[], model="sonder:latest", system="",
        temperature=0.2, num_predict=64, num_ctx=0, cloud=False, tier_label="code",
    )
    assert (reply, verified, repaired) == (KOTLIN_FIXED.strip(), None, True)


def test_review_of_an_unchecked_language_still_applies_length_and_language_rules():
    long_kotlin = KOTLIN + "// " + "x" * 400
    drops_code = "All good, nothing to change here."
    other_language = "```python\ndef total(xs):\n    return sum(xs)  # python now\n```"
    shorter = "```kotlin\nfun f() = 0\n```"
    for reviewed in (drops_code, other_language, shorter, long_kotlin):
        out = review.review_answer(
            long_kotlin, None, False, ask=lambda p, b, r=reviewed: r,
            gate=lambda text, repair=True: (text, None, False),
        )
        assert out == (long_kotlin, None, False)
