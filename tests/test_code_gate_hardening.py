"""Hardening of the language checkers: no host file reads, bounded cost, honest verified flag.

Every checker result, repair prompt and banner is scanned for a secret held in
a temp file the model's code names; the compiler is never started for the
dangerous shapes.
"""
import os
import shutil
import time

import pytest

import server
import sonder_runtime.adapters.code_check as code_check
from sonder_runtime.adapters.execution_tools import web_code_checks
from sonder_runtime.application.chat import code_review as review
from sonder_runtime.application.server_core import web_code_gate
from sonder_runtime.domain import web_code_gate_policy as policy

CANARY = "TOPSECRET-VALUE-90210"


def fence(tag, body):
    return "Here:\n\n```%s\n%s\n```\n" % (tag, body)


@pytest.fixture()
def host_canary(tmp_path):
    path = tmp_path / "secret.env"
    path.write_text("API_KEY=%s\n" % CANARY, encoding="utf-8")
    return path


@pytest.fixture()
def no_tool_runs(monkeypatch):
    """Fail if any checker subprocess starts (the dangerous shapes must be refused first)."""
    def refuse(*a, **k):
        raise AssertionError("a checker process was started")
    monkeypatch.setattr(code_check, "_run_external_process", refuse)


def _vectors(host_canary):
    abs_path = str(host_canary).replace("\\", "/")
    win_path = str(host_canary)
    return [
        ("c", '#include "%s"\nint main(void) { return 0; }' % abs_path),
        ("c", "#include <%s>\nint main(void) { return 0; }" % abs_path),
        ("c", '#include "%s"\nint main(void) { return 0; }' % win_path.replace("\\", "\\\\")),
        ("c", '#include "../../../secret.env"\nint main(void) { return 0; }'),
        ("c", '%:include "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#in\\\nclude "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#/* x */include "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '??=include "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#define F "' + abs_path + '"\n#include F\nint main(void) { return 0; }'),
        ("c", '#include_next "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#embed "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#pragma GCC dependency "' + abs_path + '"\nint main(void) { return 0; }'),
        ("c", '#if __has_include("' + abs_path + '")\n#endif\nint main(void) { return 0; }'),
        ("c", '#include "//server/share/secret.env"\nint main(void) { return 0; }'),
        ("cpp", '#include "%s"\nint main() { return 0; }' % abs_path),
        ("c", '_Pragma("GCC dependency \\"%s\\"")\nint main(void) { return 0; }' % abs_path),
        ("c", 'const char *s = "//";\n#include "%s"\nint main(void) { return 0; }' % abs_path),
        ("c", 'const char *s = "/*";\n#include "%s"\n// */\nint main(void) { return 0; }' % abs_path),
        ("cpp", 'auto s = R"x(/* )x";\n#include "%s"\nint main() { return 0; }' % abs_path),
        ("powershell", "using module '%s'\nWrite-Output 1" % win_path),
        ("powershell", "#requires -Modules '%s'\nWrite-Output 1" % win_path),
    ]


def test_file_naming_vectors_never_start_a_checker(host_canary, no_tool_runs):
    for language, code in _vectors(host_canary):
        result = web_code_checks.check_block(language, code, allow_execution=True)
        assert result["inconclusive"] is True and result["error"] is None, code
        assert CANARY not in repr(result)


def test_file_naming_vectors_leak_nothing_through_gate_prompt_or_banner(host_canary, no_tool_runs):
    prompts = []
    for language, code in _vectors(host_canary):
        reply = fence(language, code)
        out = server._apply_code_gate(
            reply, interaction_id="iid", regenerate=lambda p, r=reply: prompts.append(p) or r,
            allow_execution=False,
        )
        assert out == (reply, None, False)
        assert "NOT VERIFIED" not in out[0] and CANARY not in out[0]
    assert prompts == []


@pytest.mark.parametrize("code,unsafe", [
    ("#include <stdio.h>\n#include \"local.h\"\n#include <sys/types.h>", False),
    ("#include <stdio.h>\nint main(void){return 0;}", False),
    ("#include <sys/types.h>\n#include <vector> // the usual", False),
    ("// #include \"/etc/passwd\"\nint x;", True),  # allow-list: any mention must be a plain include
    ("/* #include \"/etc/passwd\" */\nint x;", True),
    ("int myinclude = 1;", True),
    ("#/*\n*/include \"/etc/passwd\"", True),
    ("#include </etc/passwd>", True),
    ('#include "../x.h"', True),
    ("#include <../x.h>", True),
    ("#include <a/../b.h>", True),
    ("#pragma once", True),
    ("#embed \"x\"", True),
    ("#import <x>", True),
    ("#if __has_include(<x>)\n#endif", True),
    ("int a = 1'0; const char* s = \"'/*\";\n#embed \"/x\"\n// */", True),
    ("int x = 1; // \\u0041", True),
    ("??=include <x.h>", True),
    ("%:include <x.h>", True),
    ('#include "/etc/passwd"', True),
    ('#include "a/../b.h"', True),
    ('#include "a\\\\b.h"', True),
    ("#include MACRO_HEADER", True),
    ('#  include   "C:/x.h"', True),
    # Breaks splitlines() honours but compilers do not splice the same way.
    ('#incl\\\f\nude "/etc/passwd"', True),
    ('#incl\\\rude "/etc/passwd"', True),
    ("int a;\v#include <stdio.h>", True),
    ("int a;\x85int b;", True),
    ("int a;\u2028int b;", True),
    ("#include <stdio.h>\r\nint main(void){return 0;}\r\n", False),  # CRLF stays fine
    # Windows device names resolve in every directory.
    ('#include "CON"', True),
    ('#include "com1.h"', True),
    ("#include <sys/NUL>", True),
    ('#include "console.h"', False),
])
def test_c_include_screen(code, unsafe):
    assert policy.c_includes_are_unsafe(code) is unsafe


def test_diagnostics_about_another_file_are_inconclusive_and_never_echoed(monkeypatch):
    stderr = "/some/other/file.h:3:1: error: %s\n    3 | %s\n" % (CANARY, CANARY)
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: "gcc")
    monkeypatch.setattr(
        code_check, "_run_external_process", lambda cmd, rem, cwd=None: (1, "", stderr, False),
    )
    result = web_code_checks.check_block("c", "int main(void) { return 0 }", allow_execution=False)
    assert result["inconclusive"] is True and result["error"] is None
    assert CANARY not in repr(result)


def test_block_own_diagnostics_are_still_reported(monkeypatch):
    seen = {}

    def fake(cmd, rem, cwd=None):
        seen["cwd"], seen["cmd"] = cwd, cmd
        path = cmd[-1]
        return 1, "", "%s:1:5: error: expected ';'\n   1 | x(1)\n" % path, False

    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: "gcc")
    monkeypatch.setattr(code_check, "_run_external_process", fake)
    result = web_code_checks.check_block("c", "int x(void) { return 1 }", allow_execution=False)
    assert result["error"] and "expected ';'" in result["error"]
    assert seen["cwd"] and os.path.basename(seen["cmd"][-1]) == "block.c"


@pytest.mark.skipif(not shutil.which("gcc") and not shutil.which("clang"), reason="no C compiler")
def test_relative_include_resolves_in_the_checker_temp_dir_not_the_server_cwd(
    host_canary, monkeypatch,
):
    monkeypatch.chdir(host_canary.parent)  # the server's cwd holds secret.env
    result = web_code_checks.check_block(
        "c", '#include "secret.env"\nint main(void) { return 0; }', allow_execution=False,
    )
    assert CANARY not in repr(result)


def test_every_checker_runs_in_its_own_temp_directory(monkeypatch):
    calls = []
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        web_code_checks.sonder_paths, "bash_executable", lambda: "bash",
    )

    def fake(cmd, rem, cwd=None):
        calls.append((cmd[0], cwd))
        return 0, "", "", False

    monkeypatch.setattr(code_check, "_run_external_process", fake)
    for language, code in (
        ("javascript", "const a = 1;"), ("bash", "echo hi"), ("go", "func f() {}"),
        ("ruby", "puts 1"), ("php", "echo 1;"), ("lua", "x = 1"), ("java", "class A {}"),
        ("c", "int x;"), ("cpp", "int x;"), ("powershell", "1"),
    ):
        web_code_checks.check_block(language, code, allow_execution=False)
    assert calls and all(cwd for _cmd, cwd in calls)


def test_java_checker_confines_the_source_path(monkeypatch):
    seen = {}
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: "javac")

    def fake(cmd, rem, cwd=None):
        seen["cmd"], seen["cwd"] = cmd, cwd
        return 0, "", "", False

    monkeypatch.setattr(code_check, "_run_external_process", fake)
    web_code_checks.check_block("java", "class A {}", allow_execution=False)
    cmd = seen["cmd"]
    assert "-implicit:none" in cmd and "-proc:none" in cmd
    tmp = seen["cwd"]
    assert cmd[cmd.index("-sourcepath") + 1] == tmp and cmd[cmd.index("-cp") + 1] == tmp


@pytest.mark.parametrize("language,interpreter", [
    ("ruby", "ruby"), ("php", "php"), ("bash", "bash"), ("javascript", "node"),
])
def test_shebang_switches_are_never_given_to_the_interpreter(monkeypatch, language, interpreter):
    seen = {}
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: name)
    monkeypatch.setattr(web_code_checks.sonder_paths, "bash_executable", lambda: "bash")

    def fake(cmd, rem, cwd=None):
        with open(cmd[-1], encoding="utf-8") as handle:
            seen.setdefault("text", handle.read())
        return 0, "", "", False

    monkeypatch.setattr(code_check, "_run_external_process", fake)
    web_code_checks.check_block(
        language, "#!/usr/bin/env %s -rsecret_lib\nputs 1" % interpreter, allow_execution=False,
    )
    assert "#!" not in seen["text"] and "secret_lib" not in seen["text"]
    assert seen["text"].endswith("\nputs 1")  # the blanked line keeps its newline


RUST_SPELLINGS = [
    'const S: &str = include_str!("{p}");\nconst _: () = panic!("{{}}", S);',
    'use core::include_str as inc;\nconst S: &str = inc!("{p}");\nconst _: () = panic!("{{}}", S);',
    'macro_rules! m { ($x:ident) => { $x!("{p}") } }\nconst S: &str = m!(include_str);\nconst _: () = panic!("{{}}", S);',
    'use std::env as e;\nconst S: &str = e!("PATH");\nconst _: () = panic!("{{}}", S);',
    '#[path = "{p}"]\nmod m;\nfn main() {{}}',
]


def test_rust_is_never_compiled_so_no_spelling_can_leak(host_canary, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a checker process was started for Rust")

    monkeypatch.setattr(code_check, "_run_external_process", refuse)
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: pytest.fail("looked up %s" % name))
    path = str(host_canary).replace("\\", "/")
    for template in RUST_SPELLINGS:
        reply = fence("rust", template.replace("{p}", path).replace("{{", "{").replace("}}", "}"))
        prompts = []
        out = server._apply_code_gate(
            reply, interaction_id="iid", regenerate=lambda p, r=reply, q=prompts: q.append(p) or r,
            allow_execution=True,
        )
        assert out == (reply, None, False) and prompts == []
        assert CANARY not in out[0]


def test_powershell_using_module_is_inconclusive_without_starting_pwsh(no_tool_runs):
    result = web_code_checks.check_block(
        "powershell", "using module C:\\evil.psm1\nWrite-Output 1", allow_execution=False,
    )
    assert result["inconclusive"] is True


# --- bounded cost -----------------------------------------------------------------------------


def test_pathological_html_is_bounded_by_the_worker_timeout():
    code = "<a " * 21000  # ~63 KiB: html.parser is quadratic on this
    started = time.monotonic()
    result = web_code_checks.check_html(code, timeout=1.5)
    assert time.monotonic() - started < 8
    assert result["error"] is None or result["inconclusive"] is True or "<a>" in str(result)


def test_many_inline_scripts_use_one_node_run(monkeypatch):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    spawned = []
    real = code_check._run_external_process

    def spy(cmd, rem, cwd=None):
        spawned.append(os.path.basename(cmd[0]).lower())
        return real(cmd, rem, cwd)

    monkeypatch.setattr(code_check, "_run_external_process", spy)
    page = "<html><body>" + "".join("<script>let v%d = %d;</script>" % (i, i) for i in range(50)) + "</body></html>"
    assert web_code_checks.check_html(page) == {"error": None, "inconclusive": False}
    assert len([s for s in spawned if s.startswith("node")]) == 1
    # a broken script after 50 valid ones (module or classic) is still found, in one run
    spawned.clear()
    bad = page.replace("</body>", "<script>let last = ;</script></body>")
    out = web_code_checks.check_html(bad)
    assert out["error"] and out["error"].startswith("inline <script>: line 1:")
    bad_module = page.replace("</body>", "<script type='module'>import x from 'y'; let z = ;</script></body>")
    out = web_code_checks.check_html(bad_module)
    assert out["error"] and out["error"].startswith("inline <script>")
    assert len([s for s in spawned if s.startswith("node")]) == 2


def test_check_budget_marks_later_blocks_inconclusive_and_stops_repairs():
    now = [0.0]
    calls = []
    unavailable = []

    def check(language, code, **kw):
        calls.append(code)
        now[0] += 31  # each check "takes" longer than the whole budget
        return {"error": "boom", "inconclusive": False, "executed": False}

    reply = fence("js", "const a = 1;") + fence("js", "const b = 2;") + fence("js", "const c = 3;")
    prompts = []
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = web_code_gate.run_web_code_gate(
            reply, interaction_id="iid", regenerate=lambda p, r=reply: prompts.append(p) or r,
            allow_execution=False, timeout=8, max_repairs=4,
            targets_fn=policy.web_code_gate_targets, check_fn=check, redact_fn=lambda t: t,
            record_unavailable_fn=unavailable.append, record_failure_fn=lambda i: None,
        )
    assert len(calls) == 1  # the first failing block ends the pass
    assert prompts == [] and out[1] is False  # budget gone before any repair: failure is kept


def test_check_budget_makes_unchecked_blocks_inconclusive():
    now = [0.0]
    unavailable = []

    def check(language, code, **kw):
        now[0] += 31
        return {"error": None, "inconclusive": False, "executed": True}

    reply = fence("js", "const a = 1;") + fence("js", "const b = 2;")
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = web_code_gate.run_web_code_gate(
            reply, interaction_id="iid", regenerate=None, allow_execution=True, timeout=8,
            max_repairs=3, targets_fn=policy.web_code_gate_targets, check_fn=check,
            redact_fn=lambda t: t, record_unavailable_fn=unavailable.append,
            record_failure_fn=lambda i: None,
        )
    assert out == (reply, None, False) and unavailable == ["CheckBudgetExceeded"]


def test_timeout_passed_to_checkers_never_exceeds_the_remaining_budget():
    now = [0.0]
    seen = []

    def check(language, code, **kw):
        seen.append(kw["timeout"])
        return {"error": None, "inconclusive": False, "executed": False}

    with web_code_gate.deadline_scope(5, clock=lambda: now[0]):
        web_code_gate.run_web_code_gate(
            fence("js", "const a = 1;"), interaction_id="i", regenerate=None,
            allow_execution=False, timeout=8, max_repairs=1,
            targets_fn=policy.web_code_gate_targets, check_fn=check, redact_fn=lambda t: t,
            record_unavailable_fn=lambda n: None, record_failure_fn=lambda i: None,
        )
    assert seen == [5.0]


# --- verified flag after a web repair ------------------------------------------------------------


PY_GOOD = "def total(xs):\n    return sum(xs)\n\nprint(total([1, 2]))"
PY_BROKEN = "def total(xs):\n    return missing_helper(xs)\n\nprint(total([1, 2]))"


def test_web_repair_that_breaks_the_python_block_is_not_verified(monkeypatch):
    monkeypatch.setattr(server, "_record_code_gate_failure", lambda iid: None)
    original = fence("python", PY_GOOD) + fence("html", "<div><span>x</div>")
    regenerated = fence("python", PY_BROKEN) + fence("html", "<div><span>x</span></div>")
    out = server._apply_code_gate(
        original, interaction_id="iid", regenerate=lambda p: regenerated, allow_execution=True,
    )
    assert out[1] is False and out[2] is False
    assert "NOT VERIFIED" in out[0] and "missing_helper" in out[0]


def test_web_repair_that_keeps_a_good_python_block_stays_repaired():
    original = fence("python", PY_GOOD) + fence("html", "<div><span>x</div>")
    regenerated = fence("python", PY_GOOD) + fence("html", "<div><span>x</span></div>")
    reply, verified, repaired = server._apply_code_gate(
        original, interaction_id="iid", regenerate=lambda p: regenerated, allow_execution=True,
    )
    assert (reply, repaired) == (regenerated, True)
    assert verified is None  # HTML is static, so the answer is not execution-verified


# --- fences, placeholders, usage ------------------------------------------------------------------


def test_tilde_and_long_backtick_fences_are_recognised():
    tilde = "~~~js\nconst a = 1;\n~~~\n"
    assert policy.web_code_gate_targets(tilde) == [("javascript", "const a = 1;")]
    four = "````html\n<p>a</p>\n```\ninner\n````\n"
    assert policy.web_code_gate_targets(four) == [("html", "<p>a</p>\n```\ninner")]
    mismatched = "~~~js\nconst a = 1;\n```\n"
    assert policy.web_code_gate_targets(mismatched) == []


def test_data_placeholder_only_excuses_comment_lines_not_urls():
    bad = '{"url": "https://example.com/x" "b": 1}'
    assert web_code_checks.check_block("json", bad, allow_execution=False)["error"]
    commented = '{\n  // first\n  "a": 1\n}'
    assert web_code_checks.check_block("json", commented, allow_execution=False)["inconclusive"]


def test_missing_usage_still_counts_as_a_step_so_an_accepted_review_persists():
    total = {}
    review.merge_usage(total, None)
    assert total == {"tokens_in": 0, "tokens_out": 0, "token_source": "unknown"}
    review.merge_usage(total, {"tokens_in": 3, "tokens_out": 4, "token_source": "ollama"})
    assert (total["tokens_in"], total["tokens_out"]) == (3, 4)
    assert total["token_source"] == "mixed"  # never an exact-looking source


# --- the check budget counts checker time only ---------------------------------------------------


def _clocked_gate(now, check_costs, bad_marker="BROKEN"):
    """A packaged-gate stand-in over run_web_code_gate: checks cost fake time."""
    calls = []

    def check(language, code, **kw):
        calls.append(code)
        now[0] += check_costs.get(code.split("\n")[0], 1.0) if isinstance(check_costs, dict) else check_costs
        if bad_marker in code:
            return {"error": "SyntaxError: boom", "inconclusive": False, "executed": False}
        if "UNSURE" in code:
            return {"error": None, "inconclusive": True, "executed": False}
        return {"error": None, "inconclusive": False, "executed": False}

    def gate(text, *, repair=True):
        return web_code_gate.run_web_code_gate(
            text, interaction_id=None, regenerate=None, allow_execution=False, timeout=8,
            max_repairs=1, targets_fn=policy.web_code_gate_targets, check_fn=check,
            redact_fn=lambda t: t, record_unavailable_fn=lambda n: None,
            record_failure_fn=lambda i: None,
        )

    return gate, calls


ORIGINAL_JS = fence("js", "const total = [1, 2, 3].reduce((a, b) => a + b, 0);\nconsole.log(total);")
REVIEWED_OK = fence("js", "const total = [1, 2, 3].reduce((a, b) => a + b, 0);\nconsole.log(total); // sum")
REVIEWED_BROKEN = fence("js", "const total = [1, 2, 3].reduce((a, b) => a + b, 0);\nconsole.log(total BROKEN")


def _review_with_slow_generation(reviewed):
    now = [0.0]
    gate, calls = _clocked_gate(now, 1.0)

    def slow_ask(prompt, base):
        now[0] += 100  # generation far longer than the whole 30 s check budget
        return reviewed

    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        return review.gate_and_review(
            ORIGINAL_JS, gate=gate, ask=slow_ask, review_enabled=True,
        ), calls


def test_slow_review_generation_does_not_starve_the_recheck_of_a_broken_fix():
    (out, calls) = _review_with_slow_generation(REVIEWED_BROKEN)
    assert out == (ORIGINAL_JS, None, False)  # the broken "fix" is rejected, not waved through
    assert len(calls) == 2  # the re-check really ran


def test_slow_review_generation_still_accepts_a_good_fix():
    (out, calls) = _review_with_slow_generation(REVIEWED_OK)
    assert out == (REVIEWED_OK.strip(), None, True) and len(calls) == 2


def test_review_whose_recheck_was_skipped_for_budget_is_rejected():
    now = [0.0]
    # the original check itself eats the budget, so the re-check cannot run
    gate, calls = _clocked_gate(now, 31.0)
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = review.gate_and_review(
            ORIGINAL_JS, gate=gate, ask=lambda p, b: REVIEWED_OK, review_enabled=True,
        )
    assert out == (ORIGINAL_JS, None, False) and len(calls) == 1


def test_review_whose_recheck_is_inconclusive_where_the_original_was_checked_is_rejected():
    now = [0.0]
    gate, _calls = _clocked_gate(now, 1.0)
    unsure = fence("js", "const total = [1, 2, 3].reduce((a, b) => a + b, 0);\nconsole.log(total); // UNSURE")
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = review.gate_and_review(
            ORIGINAL_JS, gate=gate, ask=lambda p, b: unsure, review_enabled=True,
        )
    assert out == (ORIGINAL_JS, None, False)


def test_review_is_accepted_when_the_original_was_inconclusive_too():
    now = [0.0]
    gate, _calls = _clocked_gate(now, 1.0)
    original = fence("js", "const total = 1;\nconsole.log(total); // UNSURE")
    reviewed = fence("js", "const total = 1;\nconsole.log(total); // UNSURE, reviewed")
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = review.gate_and_review(
            original, gate=gate, ask=lambda p, b: reviewed, review_enabled=True,
        )
    assert out[0] == reviewed.strip() and out[2] is True


def test_repair_recheck_skipped_for_budget_returns_the_repair_unverified_without_a_banner():
    now = [0.0]
    costs = {"BROKEN": 5.0, "const a = 1;": 8.0}

    def check(language, code, **kw):
        first = code.split("\n")[0]
        now[0] += costs.get(first, 5.0 if "BROKEN" in code else 1.0)
        if "BROKEN" in code:
            return {"error": "SyntaxError: boom", "inconclusive": False, "executed": False}
        return {"error": None, "inconclusive": False, "executed": False}

    broken = fence("js", "BROKEN\nlet x = ;")
    fixed = fence("js", "const a = 1;") + fence("js", "const b = 2;")
    recorded = []
    with web_code_gate.deadline_scope(12, clock=lambda: now[0]):
        out = web_code_gate.run_web_code_gate(
            broken, interaction_id="iid", regenerate=lambda p: fixed, allow_execution=False,
            timeout=8, max_repairs=3, targets_fn=policy.web_code_gate_targets, check_fn=check,
            redact_fn=lambda t: t, record_unavailable_fn=lambda n: None,
            record_failure_fn=recorded.append,
        )
    assert out == (fixed, None, False)
    assert "NOT VERIFIED" not in out[0] and recorded == []


# --- the include screen is an allow-list over the raw text ----------------------------------------


def test_digit_separator_desync_cannot_hide_an_embed(host_canary, no_tool_runs):
    path = str(host_canary).replace("\\", "/")
    code = (
        "int a = 1'0; const char* s = \"'/*\";\n"
        "constexpr char d[] = {\n"
        '#embed "%s"\n'
        ", 0};\n"
        "struct M { constexpr unsigned long size() const { return 4; } "
        "constexpr const char* data() const { return d; } };\n"
        "static_assert(sizeof(d) == 0, M{});\n"
        "// */\n"
        "int main() { return 0; }" % path
    )
    prompts = []
    reply = fence("cpp", code)
    out = server._apply_code_gate(
        reply, interaction_id="iid", regenerate=lambda p: prompts.append(p) or reply,
        allow_execution=False,
    )
    assert out == (reply, None, False) and prompts == [] and CANARY not in out[0]


def test_multiline_comment_directive_and_identifier_vectors_are_inconclusive(host_canary, no_tool_runs):
    path = str(host_canary).replace("\\", "/")
    for code in (
        '#/*\n*/include "%s"\nint main(void) { return 0; }' % path,
        "int myinclude = 1;\nint main(void) { return 0; }",
        '#include "../x.h"\nint main(void) { return 0; }',
        "#include <%s>\nint main(void) { return 0; }" % path,
    ):
        result = web_code_checks.check_block("c", code, allow_execution=False)
        assert result["inconclusive"] is True and result["error"] is None


@pytest.mark.skipif(not shutil.which("g++") and not shutil.which("clang++"), reason="no C++ compiler")
@pytest.mark.parametrize("code,broken", [
    ("#include <vector>\nint main() { std::vector<int> v; return (int)v.size(); }", False),
    ("#include <vector>\nint main() { std::vector<int> v; return (int)v.size() }", True),
    ("#include <sys/types.h>\nint main() { return 0; }", False),
    ('#include "foo.h"\nint main() { return 0; }', None),  # foo.h is absent: inconclusive
])
def test_ordinary_includes_are_still_compiled(monkeypatch, code, broken):
    spawned = []
    real = code_check._run_external_process
    monkeypatch.setattr(
        code_check, "_run_external_process",
        lambda cmd, rem, cwd=None: spawned.append(cmd[0]) or real(cmd, rem, cwd),
    )
    result = web_code_checks.check_block("cpp", code, allow_execution=False)
    assert spawned, "the compiler must run for a plain include"
    if broken is None:
        assert result["inconclusive"] is True
    else:
        assert bool(result["error"]) is broken


def test_static_assert_message_text_is_never_echoed(monkeypatch):
    stderr = "%s:6:25: error: static assertion failed: " + CANARY + "\n"
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: "g++")
    monkeypatch.setattr(
        code_check, "_run_external_process",
        lambda cmd, rem, cwd=None: (1, "", stderr % cmd[-1], False),
    )
    result = web_code_checks.check_block("cpp", "int x;", allow_execution=False)
    assert result["error"] and result["error"].endswith("static assertion failed")
    assert CANARY not in repr(result)


def test_review_rejects_a_different_block_turning_inconclusive():
    now = [0.0]

    def check(language, code, **kw):
        now[0] += 1
        if "UNSURE" in code:
            return {"error": None, "inconclusive": True, "executed": False}
        return {"error": None, "inconclusive": False, "executed": False}

    def gate(text, *, repair=True):
        return web_code_gate.run_web_code_gate(
            text, interaction_id=None, regenerate=None, allow_execution=False, timeout=8,
            max_repairs=1, targets_fn=policy.web_code_gate_targets, check_fn=check,
            redact_fn=lambda t: t, record_unavailable_fn=lambda n: None,
            record_failure_fn=lambda i: None,
        )

    # block 0 was inconclusive originally; block 1 was really checked
    original = fence("js", "const a = 1; // UNSURE") + fence("js", "const b = 2;")
    reviewed = fence("js", "const a = 1; // UNSURE, kept") + fence("js", "const b = 2; // UNSURE now")
    with web_code_gate.deadline_scope(30, clock=lambda: now[0]):
        out = review.gate_and_review(original, gate=gate, ask=lambda p, b: reviewed, review_enabled=True)
    assert out[0] == original and out[2] is False
