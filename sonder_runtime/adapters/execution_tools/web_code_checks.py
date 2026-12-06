"""Bounded per-language checks for the chat code gate's non-Python blocks.

Static checks never run model code: each tool in ``STATIC_CHECKERS`` only
parses or compiles (``node --check``, ``bash -n``, the PowerShell parser,
``gcc -fsyntax-only``, ``gofmt -e`` ...), or the
block is parsed in-process (JSON, TOML, YAML, XML, HTML).  A checker that can
execute code while checking (``perl -c`` runs BEGIN blocks) is deliberately
absent.  Only ``run_block`` executes, and the gate calls it only when the
caller's execution policy allows host execution (never in the web app's
default manual mode).

Rust has no checker: rustc's const evaluation and macros can read host files or the
environment (``include_str!``, ``env!``, aliased or macro-built), so it is never run.
Checker processes are bounded by time (timeout and process-tree kill) but not by
memory: a Job Object / rlimit cap is not available through the shared helper.

On POSIX, ``run_block``'s ``RunLimits`` rlimits can stop ``node`` from starting at
all: RLIMIT_AS (512 MiB) is below V8's virtual-memory reservation and RLIMIT_NPROC
counts every thread of the user, so node's worker threads cannot be created.  Before
the first JavaScript/TypeScript run, ``runtime_starts`` runs a trivial probe program
under the same limits; when node aborts on it, execution is skipped on this host and
``check_block`` keeps the static verdict.  Only the probe's own output is ever
matched against node's abort messages, never a block's.

Every function is synchronous and safe to call from any thread.  The only state is
the per-process probe cache (``_START_PROBES``, guarded by ``_PROBE_LOCK``; reset
with ``reset_start_probes_for_tests``).
Subprocesses use the scrubbed child environment and the process-tree kill of
``adapters.code_check``.  A missing ``node`` raises ``WebCheckUnavailable`` so
the gate can record it and treat the block as inconclusive.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable
from typing import Any

import sonder_runtime.adapters.code_check as code_check
import sonder_runtime.adapters.execution_tools.code_runner as code_runner
import sonder_runtime.domain.web_code_gate_policy as policy
import sonder_runtime.platform.paths as sonder_paths
from sonder_runtime.domain.web_code_gate_policy import web_code_gate_targets

SYNTAX_TIMEOUT_SECONDS = 8.0
_MAX_ERRORS = 3

_MODULE_LINE = re.compile(
    r"^\s*(?:import\s*[\w{*$'\"]|export\s+(?:default|const|let|var|function|class|async|\{|\*))",
    re.MULTILINE,
)
_MISSING_MODULE = re.compile(
    r"Cannot find module|MODULE_NOT_FOUND|ERR_MODULE_NOT_FOUND|cannot find package|"
    r"cannot load such file|Failed opening required|package \S+ does not exist"
)
# A dependency this machine lacks is not a defect of the model's code.
_MISSING_DEP = re.compile(
    r"No such file or directory|cannot open source file|file not found|"
    r"package \S+ does not exist|E0432|E0433|E0463|can't find crate|"
    r"ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX|bad option|"
    r"Error occurred during initialization of VM|Could not reserve enough space"
)
# node aborting before it runs anything (RunLimits' POSIX rlimits: thread creation
# refused by RLIMIT_NPROC, V8's reservation refused by RLIMIT_AS).  Matched only
# against the start probe's output.
_RUNTIME_DID_NOT_START = re.compile(
    r"Assertion failed: \(0\) == \(uv_thread_create\(|"
    r"Assertion `\(0\) == \(uv_thread_create\(|"  # Node 18 quotes the expression
    r"Fatal process out of memory: Failed to reserve virtual memory"
)
# Languages whose runtime is probed once before a block runs: language -> (runtime
# language, executable, program that does nothing).  TypeScript runs on node too.
_START_PROBE_PROGRAMS: dict[str, tuple[str, str, str]] = {
    "javascript": ("javascript", "node", "0"),
    "typescript": ("javascript", "node", "0"),
}
_START_PROBES: dict[tuple[str, str], bool] = {}
_PROBE_LOCK = threading.Lock()
_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "markup_check_worker.py")
# Per-answer checks are cheap only if each tool is bounded; the process-tree kill in
# ``code_check`` enforces the timeout.
_DIAGNOSTIC_LOCATION = re.compile(
    r"^(?:In file included from\s+|\s*from\s+|\s*-->\s+)?"
    r"(?P<f>(?:[A-Za-z]:)?[^\s:()<>\"'|=]+)[:(]\d+",
    re.MULTILINE,
)


class WebCheckUnavailable(RuntimeError):
    """The tool needed for a check (``node``) is not installed."""


def _neutral(code: str) -> str:
    """Blank a leading ``#!`` line (keeping its newline) so an interpreter never reads switches from it."""
    if code.startswith("#!"):
        newline = code.find("\n")
        return "" if newline < 0 else code[newline:]
    return code


def _node() -> str:
    node = shutil.which("node")
    if not node:
        raise WebCheckUnavailable("node")
    return node


def _node_error(stderr: str, line_offset: int) -> str:
    """Reduce node's syntax report to ``line N: SyntaxError: message``."""
    lines = [ln.rstrip() for ln in (stderr or "").splitlines()]
    number = 0
    if lines:
        match = re.search(r":(\d+)\s*$", lines[0])
        if match:
            number = int(match.group(1))
    message = next((ln for ln in lines if ln.lstrip().startswith(("SyntaxError", "Error"))), "")
    message = message.strip() or (next((ln.strip() for ln in lines if ln.strip()), "") or "syntax error")
    if number:
        return "line %d: %s" % (number + line_offset, message)
    return message


def _node_check(code: str, suffix: str, timeout: float) -> tuple[bool | None, str]:
    """``(True, "")`` parses, ``(False, stderr)`` fails, ``(None, "")`` timed out."""
    node = _node()
    with tempfile.TemporaryDirectory(
        prefix="sonder-webcheck-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, "block" + suffix)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_neutral(code))
        returncode, _stdout, stderr, timed_out = code_check._run_external_process(
            [node, "--check", path], float(timeout), cwd=tmp,
        )
    if timed_out:
        return None, ""
    return returncode == 0, stderr.replace(tmp, "block")


def check_js_syntax(
    code: str, module: bool = False, *, line_offset: int = 0,
    timeout: float = SYNTAX_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Syntax-check one JavaScript snippet with ``node --check``.

    ``module`` pins ES-module parsing (``.mjs``).  Otherwise the snippet is
    parsed as a script and, when that fails, as a module (chat snippets
    routinely use ``import`` or top-level ``await``); it passes when either
    parse succeeds.  Returns ``{"error": str | None, "inconclusive": bool,
    "module": bool}`` where ``module`` says the module parse was the one that
    passed.
    """
    attempts = [".mjs"] if module else [".js", ".mjs"]
    first_error = ""
    errors: dict[str, str] = {}
    for suffix in attempts:
        verdict, stderr = _node_check(code, suffix, timeout)
        if verdict is None:
            return {"error": None, "inconclusive": True, "module": False}
        if verdict:
            return {"error": None, "inconclusive": False, "module": suffix == ".mjs"}
        errors[suffix] = _node_error(stderr, line_offset)
        first_error = first_error or errors[suffix]
    wants_module = module or _MODULE_LINE.search(code) is not None
    error = errors.get(".mjs") if wants_module else first_error
    return {"error": error or first_error or "syntax error", "inconclusive": False, "module": False}


def _markup(kind: str, code: str, timeout: float) -> dict[str, Any]:
    """Parse ``code`` in the bounded worker subprocess; inconclusive on any worker trouble."""
    if not sys.executable:
        return {"inconclusive": True}
    with tempfile.TemporaryDirectory(
        prefix="sonder-markup-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, "block.txt")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(code)
        returncode, stdout, _stderr, timed_out = code_check._run_external_process(
            [sys.executable, "-I", _WORKER, kind, path], float(timeout), cwd=tmp,
        )
    if timed_out or returncode != 0:
        return {"inconclusive": True}
    try:
        data = json.loads(stdout)
    except ValueError:
        return {"inconclusive": True}
    if not isinstance(data, dict):
        return {"inconclusive": True}
    if data.get("unavailable"):
        raise WebCheckUnavailable(str(data["unavailable"]))
    return data


def _markup_verdict(kind: str, code: str, timeout: float) -> dict[str, Any]:
    data = _markup(kind, code, timeout)
    if data.get("error"):
        return _fail(str(data["error"]))
    if data.get("inconclusive"):
        return _unsure()
    return _ok()


_BATCH_SYNTAX = (
    "const fs=require('fs'),vm=require('vm');"
    "const items=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));const out=[];"
    "items.forEach((it,i)=>{try{"
    "if(it[2]){if(typeof vm.SourceTextModule!=='function'){out.push({i:i,unsure:true});return;}"
    "new vm.SourceTextModule(it[0],{identifier:'inline-script',lineOffset:it[1]-1});}"
    "else{new vm.Script(it[0],{filename:'inline-script',lineOffset:it[1]-1});}}"
    "catch(e){const m=/inline-script:(\\d+)/.exec(String(e.stack));"
    "out.push({i:i,line:m?Number(m[1]):it[1],message:String(e.name+': '+e.message)});}});"
    "process.stdout.write(JSON.stringify(out));"
)


def _check_inline_scripts(scripts: list[Any], timeout: float) -> dict[str, Any]:
    """Compile every inline script in ONE node run (``vm.Script`` / ``vm.SourceTextModule`` parse, never run)."""
    classic = [[str(code), int(line), bool(module)] for code, line, module in scripts]
    if not classic:
        return _ok()
    node = _node()
    with tempfile.TemporaryDirectory(
        prefix="sonder-webcheck-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, "scripts.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(classic, handle)
        returncode, stdout, _stderr, timed_out = code_check._run_external_process(
            [node, "--experimental-vm-modules", "-e", _BATCH_SYNTAX, path], float(timeout), cwd=tmp,
        )
    if timed_out or returncode != 0:
        return _unsure()
    try:
        failures = json.loads(stdout)
    except ValueError:
        return _unsure()
    if failures and all(f.get("unsure") for f in failures):
        return _unsure()
    if failures:
        first = next(f for f in failures if not f.get("unsure"))
        return _fail("inline <script>: line %s: %s" % (first.get("line"), str(first.get("message"))[:300]))
    return _ok()


def check_html(code: str, *, timeout: float = SYNTAX_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Structure-check an HTML block and syntax-check its inline scripts.

    External ``src`` / ``href`` URLs are allowed: the client's preview sandbox
    loads CDN scripts, so a remote reference is not a defect.  The parse runs
    in a bounded worker process; all inline scripts are compiled in one node
    run.  Raises ``WebCheckUnavailable`` only when inline scripts need
    ``node`` and the structure itself is sound.
    """
    data = _markup("html", code, timeout)
    if data.get("error"):
        return _fail(str(data["error"]))
    if data.get("inconclusive"):
        return _unsure()
    scripts = data.get("scripts") or []
    return _check_inline_scripts(scripts, timeout) if scripts else _ok()


def check_svg(code: str) -> dict[str, Any]:
    """Parse an SVG block as XML (bounded worker) and require an ``svg`` root."""
    return _markup_verdict("svg", code, SYNTAX_TIMEOUT_SECONDS)


def _ok() -> dict[str, Any]:
    return {"error": None, "inconclusive": False}


def _fail(message: str) -> dict[str, Any]:
    return {"error": message.strip() or "failed its check", "inconclusive": False}


def _unsure() -> dict[str, Any]:
    return {"error": None, "inconclusive": True}


def _which(*names: str) -> str:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    raise WebCheckUnavailable(names[0])


def _foreign_location(text: str, block: str) -> bool:
    """True when a diagnostic points at any file other than the block itself."""
    for match in _DIAGNOSTIC_LOCATION.finditer(text):
        name = match.group("f").replace("\\", "/").rsplit("/", 1)[-1]
        if name != block:
            return True
    return False


def _tool_verdict(
    returncode: int, stdout: str, stderr: str, timed_out: bool, tmp: str,
    *, pattern: str = "", block: str = "",
) -> dict[str, Any]:
    """Map a syntax tool's exit into a verdict; missing dependencies are not defects."""
    if timed_out:
        return _unsure()
    if returncode == 0:
        return _ok()
    text = ("%s\n%s" % (stderr, stdout)).replace(tmp, "block").strip()
    if _MISSING_DEP.search(text):
        return _unsure()
    if block and _foreign_location(text, block):
        # The tool read another file (an include, a module): never echo its text.
        return _unsure()
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    # A static_assert message can carry arbitrary text (a C++26 user-generated message
    # built from an included file): keep only the fact that it failed.
    lines = [
        ln[: ln.index("static assertion failed") + len("static assertion failed")]
        if "static assertion failed" in ln else ln
        for ln in lines
    ]
    picked = [ln for ln in lines if re.search(pattern or r"error|Error|syntax", ln)] or lines
    return _fail("\n".join(picked[:_MAX_ERRORS]))


def _run_in_tmp(
    code: str, filename: str, build: Callable[[str, str], list[str]], timeout: float,
    *, pattern: str = "",
) -> dict[str, Any]:
    """Write ``code`` to ``filename`` in a fresh temp dir and run ``build(path, tmp)``.

    The tool runs with that directory as its working directory, and a leading
    ``#!`` line is blanked so an interpreter cannot take switches from it.
    """
    with tempfile.TemporaryDirectory(
        prefix="sonder-lintcheck-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, filename)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_neutral(code))
        command = build(path, tmp)
        returncode, stdout, stderr, timed_out = code_check._run_external_process(
            command, float(timeout), cwd=tmp,
        )
        return _tool_verdict(
            returncode, stdout, stderr, timed_out, tmp, pattern=pattern, block=filename,
        )


# Exit status the strip script uses when this node has no ``stripTypeScriptTypes``
# (Node < 22.13): the runtime lacks the feature, so the block is unchecked, not wrong.
NO_STRIP_TYPES_EXIT = 77
_STRIP_TYPES = (
    "const m=require('node:module');"
    "if(typeof m.stripTypeScriptTypes!=='function')process.exit(%d);" % NO_STRIP_TYPES_EXIT
    + "process.stdout.write(m.stripTypeScriptTypes(require('fs').readFileSync(process.argv[1],'utf8')))"
)


def _check_typescript(code: str, timeout: float) -> dict[str, Any]:
    """Strip types with ``node:module``'s pure transform, then ``node --check`` the JS.

    ``node --check`` on a ``.ts`` file does not strip types, and
    ``stripTypeScriptTypes`` only rewrites text: the block is never executed.
    Syntax that strip-types cannot erase (enums, namespaces) is inconclusive.
    """
    node = _which("node")
    with tempfile.TemporaryDirectory(
        prefix="sonder-lintcheck-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, "block.ts")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(code)
        returncode, stdout, stderr, timed_out = code_check._run_external_process(
            [node, "-e", _STRIP_TYPES, path], timeout, cwd=tmp,
        )
    if returncode == NO_STRIP_TYPES_EXIT or "stripTypeScriptTypes is not a function" in stderr:
        return _unsure()
    verdict = _tool_verdict(returncode, "", stderr, timed_out, tmp, pattern=r"Error")
    if verdict["error"] or verdict["inconclusive"]:
        return verdict
    return check_js_syntax(stdout, timeout=timeout)


def _check_bash(code: str, timeout: float) -> dict[str, Any]:
    bash = sonder_paths.bash_executable()
    if not bash:
        raise WebCheckUnavailable("bash")
    return _run_in_tmp(code, "block.sh", lambda path, _t: [bash, "-n", path], timeout)


def _check_powershell(code: str, timeout: float) -> dict[str, Any]:
    if policy.checker_would_read_files("powershell", code):
        return _unsure()  # ``using module`` / ``#requires -Modules`` make the parser load files
    exe = _which("pwsh", "powershell")

    def build(path: str, _tmp: str) -> list[str]:
        script = (
            "$p='%s';$errs=$null;$tok=$null;"
            "[void][System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$tok,[ref]$errs);"
            "if($errs.Count -gt 0){$errs|ForEach-Object{'line '+$_.Extent.StartLineNumber+': '+$_.Message};exit 1}"
            % path.replace("'", "''")
        )
        return [exe, "-NoProfile", "-NonInteractive", "-Command", script]

    return _run_in_tmp(code, "block.ps1", build, timeout, pattern=r"^line \d+:")


def _check_c_family(code: str, timeout: float, *, cpp: bool) -> dict[str, Any]:
    if policy.checker_would_read_files("cpp" if cpp else "c", code):
        return _unsure()  # never let the compiler open a path the block names
    gnu = shutil.which("g++" if cpp else "gcc")
    clang = shutil.which("clang++" if cpp else "clang")
    cl = shutil.which("clang-cl")
    lang = "c++" if cpp else "c"
    if not (gnu or clang or cl):
        raise WebCheckUnavailable("g++" if cpp else "gcc")

    def build(path: str, _tmp: str) -> list[str]:
        if gnu:
            return [gnu, "-fsyntax-only", "-x", lang, path]
        if clang:
            return [clang, "-fsyntax-only", "-x", lang, path]
        return [str(cl), "/Zs", "/TP" if cpp else "/TC", path]

    return _run_in_tmp(code, "block.cpp" if cpp else "block.c", build, timeout, pattern=r"error")


def _check_java(code: str, timeout: float) -> dict[str, Any]:
    javac = _which("javac")
    match = re.search(
        r"public\s+(?:final\s+|abstract\s+)*(?:class|interface|enum|record)\s+(\w+)", code,
    )
    name = match.group(1) if match else "Main"
    return _run_in_tmp(
        code, name + ".java",
        lambda path, tmp: [
            javac, "-proc:none", "-implicit:none", "-cp", tmp, "-sourcepath", tmp, "-d", tmp, path,
        ], timeout, pattern=r"error",
    )


def _check_go(code: str, timeout: float) -> dict[str, Any]:
    gofmt = _which("gofmt")
    has_package = re.search(r"^\s*package\s+\w+", code, re.MULTILINE)
    source = code if has_package else "package main\n\n" + code
    return _run_in_tmp(
        source, "block.go", lambda path, _t: [gofmt, "-e", path], timeout,
        pattern=r"block\.go|expected",
    )


def _check_ruby(code: str, timeout: float) -> dict[str, Any]:
    ruby = _which("ruby")
    return _run_in_tmp(code, "block.rb", lambda path, _t: [ruby, "-c", path], timeout)


def _check_php(code: str, timeout: float) -> dict[str, Any]:
    php = _which("php")
    code = _neutral(code)
    source = code if code.lstrip().startswith("<?") else "<?php\n" + code
    return _run_in_tmp(source, "block.php", lambda path, _t: [php, "-l", path], timeout)


def _check_lua(code: str, timeout: float) -> dict[str, Any]:
    luac = _which("luac", "luac5.4", "luac5.3", "luac5.1")
    return _run_in_tmp(code, "block.lua", lambda path, _t: [luac, "-p", path], timeout)


# Static tier: parse or compile only, never execute.  Keys are exactly
# ``policy.CHECKED_LANGUAGES``.
STATIC_CHECKERS: dict[str, Callable[[str, float], dict[str, Any]]] = {
    "javascript": lambda code, timeout: check_js_syntax(code, timeout=timeout),
    "typescript": _check_typescript,
    "json": lambda code, timeout: _markup_verdict("json", code, timeout),
    "yaml": lambda code, timeout: _markup_verdict("yaml", code, timeout),
    "toml": lambda code, timeout: _markup_verdict("toml", code, timeout),
    "xml": lambda code, timeout: _markup_verdict("xml", code, timeout),
    "html": lambda code, timeout: check_html(code, timeout=timeout),
    "svg": lambda code, timeout: _markup_verdict("svg", code, timeout),
    "bash": _check_bash,
    "powershell": _check_powershell,
    "c": lambda code, timeout: _check_c_family(code, timeout, cpp=False),
    "cpp": lambda code, timeout: _check_c_family(code, timeout, cpp=True),
    "java": _check_java,
    "go": _check_go,
    "ruby": _check_ruby,
    "php": _check_php,
    "lua": _check_lua,
}
STATIC_TIER: frozenset[str] = frozenset(STATIC_CHECKERS)


def reset_start_probes_for_tests() -> None:
    """Forget every cached start-probe result."""
    with _PROBE_LOCK:
        _START_PROBES.clear()


def runtime_starts(language: str, timeout: float = SYNTAX_TIMEOUT_SECONDS) -> bool:
    """False only when ``language``'s runtime is known to abort under ``RunLimits``.

    Runs a do-nothing program once per runtime executable under the same limits
    as ``run_block`` and caches a clean exit (True) or a recognised start-up
    abort (False) for the process.  Anything else (no probe for the language,
    executable missing, probe timed out, an unrecognised failure) returns True
    uncached, so the block runs and ``run_block`` reports as before.  The lock
    is held across the probe so concurrent requests start at most one.
    """
    probe = _START_PROBE_PROGRAMS.get(language)
    if probe is None:
        return True
    runtime, executable, program = probe
    path = shutil.which(executable)
    if not path:
        return True
    key = (runtime, os.path.normcase(path))
    with _PROBE_LOCK:
        cached = _START_PROBES.get(key)
        if cached is not None:
            return cached
        result = code_runner.run_code(  # type: ignore[no-untyped-call]
            program, runtime, timeout=max(1, int(timeout)), limits=code_runner.RunLimits(),
        )
        if result.get("ok"):
            _START_PROBES[key] = True
            return True
        returncode = result.get("returncode")
        aborted = (
            isinstance(returncode, int) and returncode != 0
            and _RUNTIME_DID_NOT_START.search(str(result.get("stderr") or "")) is not None
        )
        if aborted:
            _START_PROBES[key] = False
            return False
        return True


def run_block(language: str, code: str, timeout: float = 8) -> dict[str, Any]:
    """Run one block under hardened limits and report the outcome.

    When ``runtime_starts`` says the runtime aborts under the limits, the block
    is not run and ``{"error": None, "inconclusive": True, "executed": False}``
    is returned.
    """
    if not runtime_starts(language, min(float(timeout), SYNTAX_TIMEOUT_SECONDS)):
        return {"error": None, "inconclusive": True, "executed": False}
    result = code_runner.run_code(  # type: ignore[no-untyped-call]
        code, language, timeout=int(timeout), limits=code_runner.RunLimits(),
    )
    error = str(result.get("error") or "")
    config: Any = code_runner.SUPPORTED_LANGUAGES.get(language) or {}
    missing = str(config.get("missing") or "\0")
    if not result.get("ok") and (error == missing or "executable not found" in error):
        raise WebCheckUnavailable(language)
    if not result.get("ok") and error.startswith("timed out"):
        return {"error": None, "inconclusive": True, "executed": True}
    if result.get("ok"):
        return {"error": None, "inconclusive": False, "executed": True}
    raw = str(result.get("stderr") or result.get("stdout") or error or "exited with an error")
    if _MISSING_MODULE.search(raw) or _MISSING_DEP.search(raw):
        return {"error": None, "inconclusive": True, "executed": True}
    return {"error": raw.strip(), "inconclusive": False, "executed": True}


def check_block(
    language: str, code: str, *, allow_execution: bool, timeout: float = 8,
) -> dict[str, Any]:
    """Check one gate-target block; the single entry the gate injects.

    Returns ``{"error": str | None, "inconclusive": bool, "executed": bool}``.
    ``error`` set means the block fails.  ``executed`` is True only when the
    code was actually run and exited cleanly.  When execution is allowed but
    the runtime's start probe aborts under the run limits, the block is not run
    and the static verdict is returned (``executed`` False).  Raises ``WebCheckUnavailable`` when the
    language's tool is needed and missing.
    """
    checker = STATIC_CHECKERS.get(language)
    if checker is None:
        raise ValueError("unsupported gate language: %s" % language)
    result = dict(checker(code, min(float(timeout), SYNTAX_TIMEOUT_SECONDS)))
    result["executed"] = False
    if result.get("error") or result.get("inconclusive"):
        return result
    if (
        allow_execution
        and language in policy.EXECUTABLE_LANGUAGES
        and not result.get("module")
        and policy.runs_on_host(language, code)
    ):
        ran = run_block(language, code, timeout)
        if ran.get("executed") is False:
            return result  # the runtime never started: the static check is all there is
        return ran
    return result


__all__ = [
    "STATIC_CHECKERS", "STATIC_TIER", "WebCheckUnavailable", "check_block", "check_html",
    "check_js_syntax", "check_svg", "reset_start_probes_for_tests", "run_block",
    "runtime_starts", "web_code_gate_targets",
]
