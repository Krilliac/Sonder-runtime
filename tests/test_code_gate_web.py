"""Chat code gate for JavaScript, HTML and SVG blocks.

Selection and wording are pure; the checkers shell out to ``node --check`` /
``node`` (tests that need it skip when node is absent); the gate loop is the
same bounded repair loop the Python gate uses.
"""
import os
import shutil

import pytest

import server
from sonder_runtime.adapters.execution_tools import web_code_checks
from sonder_runtime.application.server_core import web_code_gate
from sonder_runtime.domain import web_code_gate_policy as policy

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
ABORT_STDERR = {
    "threads": (
        "#  node[4677]: std::unique_ptr<long unsigned int> "
        "node::WorkerThreadsTaskRunner::DelayedTaskScheduler::Start() at "
        "../src/node_platform.cc:109\n"
        "  #  Assertion failed: (0) == (uv_thread_create(t.get(), start_thread, this))\n"
    ),
    "threads-node18": (
        "node[1234]: ../src/node_platform.cc:68:std::unique_ptr<long unsigned int> "
        "node::WorkerThreadsTaskRunner::DelayedTaskScheduler::Start(): "
        "Assertion `(0) == (uv_thread_create(t.get(), start_thread, this))' failed.\n"
    ),
    "address-space": "#\n# Fatal process out of memory: Failed to reserve virtual memory for CodeRange\n#\n",
}


def setup_function():
    server.activity_tracker.reset_for_tests()
    web_code_checks.reset_start_probes_for_tests()


def teardown_function():
    web_code_checks.reset_start_probes_for_tests()


@pytest.fixture()
def node_starts():
    """Whether real node starts under RunLimits here (Windows Job Object: yes; POSIX
    rlimits: usually not, since 512 MiB RLIMIT_AS and per-user RLIMIT_NPROC abort it)."""
    web_code_checks.reset_start_probes_for_tests()
    starts = web_code_checks.runtime_starts("javascript")
    if os.name == "nt":
        assert starts, "node must start under RunLimits' Windows Job Object"
    return starts


def _fake_runner(block_result, calls=None, probe_result=None):
    """A ``code_runner.run_code`` stand-in: the do-nothing probe gets ``probe_result``
    (a clean exit by default), every other program gets ``block_result``."""
    clean = {"ok": True, "returncode": 0, "stdout": "", "stderr": "", "error": ""}

    def run_code(code, language, **kwargs):
        if calls is not None:
            calls.append(code)
        if code == "0":
            return dict(probe_result or clean)
        return dict(block_result)

    return run_code


def _static_pass(monkeypatch):
    monkeypatch.setattr(
        web_code_checks, "check_js_syntax",
        lambda code, **kw: {"error": None, "inconclusive": False, "module": False},
    )
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: "/usr/bin/" + name)


def _verdict(result):
    """The keys ``check_block`` documents (a static result also carries ``module``)."""
    return {key: result[key] for key in ("error", "inconclusive", "executed")}


def fence(tag, body):
    return "Here you go:\n\n```%s\n%s\n```\n" % (tag, body)


GOOD_JS = fence("js", "const total = [1, 2, 3].reduce((a, b) => a + b, 0);\nconsole.log(total);")
BAD_JS = fence("javascript", "function add(a, b) {\n  return a + b;\n\nconsole.log(add(1, 2));")
FIXED_JS = fence("javascript", "function add(a, b) {\n  return a + b;\n}\nconsole.log(add(1, 2));")


# --- target selection --------------------------------------------------------------


@pytest.mark.parametrize(
    "tag,body,language",
    [
        ("js", "const a = 1;", "javascript"),
        ("javascript", "const a = 1;", "javascript"),
        ("mjs", "export const a = 1;", "javascript"),
        ("html", "<p>hi</p>", "html"),
        ("htm", "<p>hi</p>", "html"),
        ("xhtml", "<p>hi</p>", "html"),
        ("svg", "<svg></svg>", "svg"),
        ("", "<!DOCTYPE html><html></html>", "html"),
        ("", "<html lang='en'></html>", "html"),
        ("", "<svg xmlns='http://www.w3.org/2000/svg'></svg>", "svg"),
    ],
)
def test_targets_select_web_blocks(tag, body, language):
    assert policy.web_code_gate_targets(fence(tag, body)) == [(language, body)]


@pytest.mark.parametrize(
    "tag,body",
    [
        ("", "<div>no doctype, untagged</div>"),
        ("", "const a = 1;"),
        ("css", "body { color: red }"),
        ("python", "def f():\n    return 1"),
        ("text", "hello world"),
        ("console", "$ ls -la"),
        ("bash", "$ ls -la\ntotal 0"),
        ("zsh", "setopt foo"),
        ("js", "   "),
    ],
)
def test_targets_ignore_other_blocks(tag, body):
    assert policy.web_code_gate_targets(fence(tag, body)) == []
    assert policy.web_code_gate_targets("no fence <svg></svg>") == []


def test_targets_are_capped_in_count_and_size():
    many = "".join(fence("js", "const v%d = %d;" % (i, i)) for i in range(7))
    assert [c for _l, c in policy.web_code_gate_targets(many)] == [
        "const v%d = %d;" % (i, i) for i in range(4)
    ]
    big = fence("js", "const s = '%s';" % ("x" * (policy.MAX_BLOCK_BYTES + 1)))
    targets = policy.web_code_gate_targets(big + fence("js", "const ok = 1;"))
    assert targets == [("javascript", "const ok = 1;")]


def test_review_blocks_include_python_and_web():
    reply = fence("python", "def f():\n    return 1") + fence("html", "<p>x</p>")
    assert [lang for lang, _ in policy.review_code_blocks(reply)] == ["python", "html"]
    assert policy.review_code_blocks(fence("python", "print(1)")) == [("python", "print(1)")]


def test_language_labels_name_the_language():
    assert "JavaScript" in policy.language_label("javascript")
    assert policy.language_label("html").startswith("HTML")
    assert policy.language_label("svg").startswith("SVG")


@pytest.mark.parametrize(
    "code,runs",
    [
        ("console.log(1 + 1);", True),
        ("document.body.append('x');", False),
        ("const c = canvas.getContext('2d');", False),
        ("requestAnimationFrame(loop);", False),
        ("window.addEventListener('x', f);", False),
        ("const rl = require('readline');", False),
        ("const o = {};\nconsole.log(o.document);", True),
    ],
)
def test_browser_code_is_not_host_runnable(code, runs):
    assert policy.javascript_runs_on_host(code) is runs


# --- checkers (real node) ----------------------------------------------------------


@needs_node
def test_real_node_flags_a_syntax_error_and_passes_valid_code():
    bad = web_code_checks.check_block(
        "javascript", "function f( {\n  return 1;\n}", allow_execution=False,
    )
    assert bad["error"] and "SyntaxError" in bad["error"] and "line" in bad["error"]
    good = web_code_checks.check_block(
        "javascript", "const f = (x) => x * 2;\nconsole.log(f(2));", allow_execution=False,
    )
    assert good["error"] is None and good["executed"] is False


@needs_node
def test_real_node_accepts_esm_and_top_level_await():
    for code in ("import path from 'node:path';\nconsole.log(path.sep);",
                 "const v = await Promise.resolve(1);\nconsole.log(v);"):
        assert web_code_checks.check_js_syntax(code)["error"] is None


@needs_node
def test_real_node_runs_non_dom_js_only_when_execution_is_allowed(node_starts):
    if not node_starts:
        pytest.skip("node aborts under RunLimits on this host (start probe)")
    fails_when_run = "const o = {};\nprocess.exit(3);"
    assert web_code_checks.check_block(
        "javascript", fails_when_run, allow_execution=False)["error"] is None
    result = web_code_checks.check_block(
        "javascript", fails_when_run, allow_execution=True)
    assert result["executed"] is True and result["error"] is not None
    ok = web_code_checks.check_block(
        "javascript", "console.log(6 * 7);", allow_execution=True)
    assert ok == {"error": None, "inconclusive": False, "executed": True}


@needs_node
def test_real_node_that_cannot_start_keeps_the_static_verdict(node_starts, monkeypatch):
    if node_starts:
        pytest.skip("node starts under RunLimits on this host (start probe)")
    # The probe found node aborting under RunLimits (POSIX rlimits); blocks are never run.
    monkeypatch.setattr(
        web_code_checks.code_runner, "run_code",
        lambda *a, **k: pytest.fail("a block ran although node cannot start"),
    )
    static_only = {"error": None, "inconclusive": False, "executed": False}
    for code in ("console.log(6 * 7);", "const o = {};\nprocess.exit(3);"):
        assert _verdict(web_code_checks.check_block(
            "javascript", code, allow_execution=True)) == static_only
    broken = web_code_checks.check_block(
        "javascript", "function f( {", allow_execution=True)
    assert broken["error"] is not None and broken["executed"] is False


@pytest.mark.parametrize("abort", sorted(ABORT_STDERR))
def test_start_probe_abort_is_cached_and_no_block_is_run(monkeypatch, abort):
    _static_pass(monkeypatch)
    calls = []
    aborted = {"ok": False, "returncode": -6, "stdout": "", "stderr": ABORT_STDERR[abort], "error": ""}
    monkeypatch.setattr(
        web_code_checks.code_runner, "run_code",
        _fake_runner({"ok": True, "returncode": 0}, calls, probe_result=aborted),
    )
    for _ in range(3):
        assert _verdict(web_code_checks.check_block(
            "javascript", "console.log(1);", allow_execution=True,
        )) == {"error": None, "inconclusive": False, "executed": False}
    assert web_code_checks.run_block("typescript", "let n: number = 1;") == {
        "error": None, "inconclusive": True, "executed": False,
    }
    assert calls == ["0"]  # one probe for node (JS and TS), and no block ever ran


def test_block_printing_the_abort_text_is_still_an_error(monkeypatch):
    # The abort messages are matched only on the probe's output: a block cannot spoof
    # them to turn its own failure into a static pass.
    _static_pass(monkeypatch)
    calls = []
    spoof = {
        "ok": False, "returncode": 1, "stdout": "",
        "stderr": ABORT_STDERR["address-space"] + ABORT_STDERR["threads"], "error": "",
    }
    monkeypatch.setattr(web_code_checks.code_runner, "run_code", _fake_runner(spoof, calls))
    code = (
        "console.error('Fatal process out of memory: Failed to reserve virtual memory');\n"
        "process.exit(1);"
    )
    result = web_code_checks.check_block("javascript", code, allow_execution=True)
    assert result["executed"] is True and "Fatal process out of memory" in result["error"]
    assert calls == ["0", code]


def test_unrecognised_probe_failure_is_not_cached_and_the_block_runs(monkeypatch):
    _static_pass(monkeypatch)
    calls = []
    odd = {"ok": False, "returncode": 1, "stdout": "", "stderr": "something else", "error": ""}
    monkeypatch.setattr(
        web_code_checks.code_runner, "run_code",
        _fake_runner({"ok": True, "returncode": 0}, calls, probe_result=odd),
    )
    for _ in range(2):
        assert web_code_checks.check_block(
            "javascript", "console.log(1);", allow_execution=True,
        )["executed"] is True
    assert calls == ["0", "console.log(1);", "0", "console.log(1);"]


def test_a_block_that_really_fails_when_run_is_still_an_error(monkeypatch):
    _static_pass(monkeypatch)
    stderr = "Error: Assertion failed: totals differ\n    at Object.<anonymous> (snippet.js:3:9)\n"
    monkeypatch.setattr(
        web_code_checks.code_runner, "run_code",
        _fake_runner({"ok": False, "returncode": 1, "stdout": "", "stderr": stderr, "error": ""}),
    )
    result = web_code_checks.check_block(
        "javascript", "console.assert(false);", allow_execution=True,
    )
    assert result["executed"] is True and "totals differ" in result["error"]


@needs_node
def test_real_node_dom_js_is_syntax_only_even_when_execution_is_allowed(monkeypatch):
    monkeypatch.setattr(
        web_code_checks, "run_block",
        lambda *a, **k: pytest.fail("browser code must never run on the host"),
    )
    result = web_code_checks.check_block(
        "javascript", "document.body.innerHTML = 'x';\nthrow new Error('dom');",
        allow_execution=True,
    )
    assert result["error"] is None and result["executed"] is False


@needs_node
def test_html_inline_script_syntax_error_is_reported_with_its_line():
    page = (
        "<!doctype html>\n<html><body>\n<script>\nlet x = ;\n</script>\n</body></html>"
    )
    result = web_code_checks.check_html(page)
    assert result["error"].startswith("inline <script>: line 4:")


# --- checkers (no node needed) -------------------------------------------------------


def test_html_unclosed_and_stray_tags_are_detected():
    unclosed = web_code_checks.check_html("<div><span>text</div>")
    assert "<span>" in unclosed["error"] and unclosed["error"].startswith("line 1")
    never = web_code_checks.check_html("<section><h1>t</h1>")
    assert "<section> is never closed" in never["error"]
    stray = web_code_checks.check_html("<p>a</p></div>")
    assert "unexpected closing tag </div>" in stray["error"]


def test_html_valid_page_with_optional_end_tags_and_cdn_script_passes():
    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<link rel='stylesheet' href='https://cdn.example.com/a.css'>"
        "<script src='https://cdn.example.com/lib.js'></script></head>"
        "<body><p>one<p>two<ul><li>a<li>b</ul><br><img src='x.png'>"
        "<svg><path d='M0 0'/><circle r='1'/></svg></body></html>"
    )
    assert web_code_checks.check_html(page) == {"error": None, "inconclusive": False}


def test_svg_malformed_xml_and_wrong_root_are_detected():
    bad = web_code_checks.check_svg("<svg xmlns='http://www.w3.org/2000/svg'><rect></svg>")
    assert "XML parse error" in bad["error"]
    wrong = web_code_checks.check_svg("<div/>")
    assert "expected <svg>" in wrong["error"]


def test_svg_valid_with_undeclared_xlink_prefix_passes():
    code = "<svg xmlns='http://www.w3.org/2000/svg'><use xlink:href='#a'/></svg>"
    assert web_code_checks.check_svg(code)["error"] is None


def test_node_missing_raises_a_typed_unavailable(monkeypatch):
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: None)
    with pytest.raises(web_code_checks.WebCheckUnavailable):
        web_code_checks.check_block("javascript", "const a = 1;", allow_execution=False)


# --- the gate loop (real node through server._apply_code_gate) ---------------------------


@needs_node
def test_js_syntax_error_is_repaired_and_prompt_names_javascript(monkeypatch):
    recorded = []
    monkeypatch.setattr(server, "_record_code_gate_failure", recorded.append)
    prompts = []

    def regenerate(prompt):
        prompts.append(prompt)
        return FIXED_JS

    reply, verified, repaired = server._apply_code_gate(
        BAD_JS, interaction_id="iid-js", regenerate=regenerate, allow_execution=False,
    )

    assert (reply, repaired) == (FIXED_JS, True)
    assert verified is None  # static pass: not verified by execution
    assert "JavaScript code block" in prompts[0] and "SyntaxError" in prompts[0]
    assert recorded == []


@needs_node
def test_js_still_broken_after_max_repairs_gets_a_javascript_banner(monkeypatch):
    recorded = []
    monkeypatch.setattr(server, "_record_code_gate_failure", recorded.append)
    monkeypatch.setenv("SONDER_CODE_GATE_MAX_REPAIRS", "2")
    attempts = iter(
        fence("js", "function f( {\n  return %d;\n}" % n) for n in range(10)
    )

    reply, verified, repaired = server._apply_code_gate(
        BAD_JS, interaction_id="iid-js-bad", regenerate=lambda p: next(attempts),
        allow_execution=False,
    )

    assert verified is False and repaired is False
    assert reply.startswith(BAD_JS)
    assert "NOT VERIFIED: the JavaScript code block" in reply
    assert recorded == ["iid-js-bad"]


@needs_node
def test_node_that_cannot_start_never_banners_or_repairs_a_js_answer(node_starts):
    if node_starts:
        pytest.skip("node starts under RunLimits on this host (start probe)")
    clean = fence("js", "const items = [];\nitems.push(1);\nconsole.log(items.length);")
    fails_when_run = fence("js", "const items = [];\nitems.push(1);\nprocess.exit(2);")
    for reply in (clean, fails_when_run):
        out = server._apply_code_gate(
            reply, interaction_id="iid-norun",
            regenerate=lambda p: pytest.fail("no repair without a real failure"),
            allow_execution=True,
        )
        assert out == (reply, None, False)


@needs_node
def test_executing_js_failure_is_repaired_when_execution_is_allowed(node_starts):
    if not node_starts:
        pytest.skip("node aborts under RunLimits on this host (start probe)")
    broken = fence("js", "const items = [];\nitems.push(1);\nprocess.exit(2);")
    fixed = fence("js", "const items = [];\nitems.push(1);\nconsole.log(items.length);")
    reply, verified, repaired = server._apply_code_gate(
        broken, interaction_id="iid-run", regenerate=lambda p: fixed, allow_execution=True,
    )
    assert (reply, verified, repaired) == (fixed, True, True)
    # The same broken block passes statically when execution is not allowed.
    assert server._apply_code_gate(broken, allow_execution=False) == (broken, None, False)


def test_html_broken_block_is_repaired_without_node():
    broken = fence("html", "<div><span>hi</div>")
    fixed = fence("html", "<div><span>hi</span></div>")
    prompts = []
    reply, verified, repaired = server._apply_code_gate(
        broken, interaction_id="iid-html",
        regenerate=lambda p: prompts.append(p) or fixed, allow_execution=False,
    )
    assert (reply, verified, repaired) == (fixed, None, True)
    assert "The HTML block" in prompts[0]


def test_svg_failure_banner_names_svg(monkeypatch):
    monkeypatch.setattr(server, "_record_code_gate_failure", lambda iid: None)
    broken = fence("svg", "<svg xmlns='http://www.w3.org/2000/svg'><rect></svg>")
    reply, verified, repaired = server._apply_code_gate(
        broken, interaction_id="iid-svg", regenerate=lambda p: broken, allow_execution=False,
    )
    assert verified is False and "NOT VERIFIED: the SVG block" in reply


def test_html_with_external_cdn_script_is_not_flagged():
    page = fence(
        "html",
        "<!doctype html><html><head>"
        "<script src='https://cdn.jsdelivr.net/npm/chart.js'></script></head>"
        "<body><canvas id='c'></canvas></body></html>",
    )
    assert server._apply_code_gate(page, allow_execution=False) == (page, None, False)


def test_unavailable_node_is_inconclusive_without_banner(monkeypatch):
    monkeypatch.setattr(web_code_checks.shutil, "which", lambda name: None)
    reply, verified, repaired = server._apply_code_gate(BAD_JS, allow_execution=True)
    assert (reply, verified, repaired) == (BAD_JS, None, False)


def test_manual_mode_never_executes_model_javascript(monkeypatch):
    import permission_modes as pm
    from sonder_runtime.adapters.security import role_tool_policy

    monkeypatch.setattr(
        web_code_checks, "run_block", lambda *a, **k: pytest.fail("executed in manual mode"),
    )
    runnable = fence("js", "const x = 1;\nconsole.log(x);")
    before = pm.current_mode()
    try:
        pm.set_mode(pm.MANUAL)
        with role_tool_policy.caller_role_scope(None), pm.mode_scope("dev-user", "sess-web"):
            assert server._code_gate_allow_runtime_execution() is False
            out = server._apply_code_gate(runnable)
    finally:
        pm.set_mode(before)
    assert out[1] is None and out[2] is False


# --- loop mechanics with an injected checker (no node) -----------------------------------


def _gate(reply, check, *, regenerate=None, max_repairs=3, record=None):
    return web_code_gate.run_web_code_gate(
        reply, interaction_id="iid", regenerate=regenerate, allow_execution=False,
        timeout=8, max_repairs=max_repairs, targets_fn=policy.web_code_gate_targets,
        check_fn=check, redact_fn=lambda t: t, record_unavailable_fn=lambda n: None,
        record_failure_fn=(record or (lambda iid: None)),
    )


def test_gate_stops_when_the_repair_repeats_the_same_code():
    calls = []

    def check(language, code, **kw):
        return {"error": "boom", "inconclusive": False, "executed": False}

    out = _gate(BAD_JS, check, regenerate=lambda p: calls.append(p) or BAD_JS)
    assert out[1] is False and len(calls) == 1


def test_gate_mixed_blocks_report_the_failing_language():
    reply = fence("js", "const a = 1;") + fence("svg", "<svg><rect></svg>")

    def check(language, code, **kw):
        return {"error": "bad" if language == "svg" else None, "inconclusive": False,
                "executed": False}

    out = _gate(reply, check)
    assert "NOT VERIFIED: the SVG block" in out[0]


def test_gate_verified_only_when_every_block_was_executed():
    reply = fence("js", "const a = 1;") + fence("js", "const b = 2;")

    def make(executed_flags):
        it = iter(executed_flags)
        return lambda language, code, **kw: {
            "error": None, "inconclusive": False, "executed": next(it)}

    assert _gate(reply, make([True, True]))[1] is True
    assert _gate(reply, make([True, False]))[1] is None
