"""Bounded per-language checks for the chat code gate's non-Python blocks.

Static checks never run model code: each tool in ``STATIC_CHECKERS`` only
parses or compiles (``node --check``, ``bash -n``, the PowerShell parser,
``gcc -fsyntax-only``, ``gofmt -e``, ``rustc --emit=metadata`` ...), or the
block is parsed in-process (JSON, TOML, YAML, XML, HTML).  A checker that can
execute code while checking (``perl -c`` runs BEGIN blocks) is deliberately
absent.  Only ``run_block`` executes, and the gate calls it only when the
caller's execution policy allows host execution (never in the web app's
default manual mode).

Every function is synchronous, stateless and safe to call from any thread.
Subprocesses use the scrubbed child environment and the process-tree kill of
``adapters.code_check``.  A missing ``node`` raises ``WebCheckUnavailable`` so
the gate can record it and treat the block as inconclusive.
"""
from __future__ import annotations

import html.parser
import importlib
import json
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Callable
from typing import Any
from xml.etree import ElementTree

import sonder_runtime.adapters.code_check as code_check
import sonder_runtime.adapters.execution_tools.code_runner as code_runner
import sonder_runtime.domain.web_code_gate_policy as policy
import sonder_runtime.platform.paths as sonder_paths
from sonder_runtime.domain.web_code_gate_policy import web_code_gate_targets

SYNTAX_TIMEOUT_SECONDS = 8.0
_MAX_ERRORS = 3

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
})
# End tag omissible in HTML: never reported as unclosed.
_OPTIONAL_END_TAGS = frozenset({
    "html", "head", "body", "p", "li", "dt", "dd", "tr", "td", "th", "thead",
    "tbody", "tfoot", "option", "optgroup", "colgroup", "caption", "rb", "rt",
    "rtc", "rp",
})
_SCRIPT_TYPES = frozenset({
    "", "text/javascript", "application/javascript", "module",
})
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
    r"ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX|bad option"
)
_DATA_PLACEHOLDER = re.compile(r"\.\.\.|//|/\*|<[A-Za-z_ -]+>")


class WebCheckUnavailable(RuntimeError):
    """The tool needed for a check (``node``) is not installed."""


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
            handle.write(code)
        returncode, _stdout, stderr, timed_out = code_check._run_external_process(
            [node, "--check", path], float(timeout),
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


class _HtmlStructure(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, int]] = []
        self.errors: list[str] = []
        self.scripts: list[tuple[str, int, bool]] = []
        self._script_attrs: dict[str, str | None] | None = None
        self._script_line = 1
        self._script_data: list[str] = []

    def _record(self, line: int, message: str) -> None:
        if len(self.errors) < _MAX_ERRORS:
            self.errors.append("line %d: %s" % (line, message))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        line = self.getpos()[0]
        if tag in _VOID_TAGS:
            return
        self.stack.append((tag, line))
        if tag == "script":
            self._script_attrs = {k.casefold(): v for k, v in attrs}
            text = self.get_starttag_text() or ""
            self._script_line = line + text.count("\n")
            self._script_data = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        return None

    def handle_data(self, data: str) -> None:
        if self._script_attrs is not None:
            self._script_data.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        line = self.getpos()[0]
        if tag == "script" and self._script_attrs is not None:
            attrs = self._script_attrs
            self._script_attrs = None
            kind = (attrs.get("type") or "").strip().casefold()
            code = "".join(self._script_data)
            if not attrs.get("src") and kind in _SCRIPT_TYPES and code.strip():
                self.scripts.append((code, self._script_line, kind == "module"))
        names = [name for name, _ in self.stack]
        if tag in names:
            while self.stack:
                name, opened = self.stack.pop()
                if name == tag:
                    break
                if name not in _OPTIONAL_END_TAGS:
                    self._record(opened, "<%s> is not closed before </%s>" % (name, tag))
        elif tag not in _OPTIONAL_END_TAGS and tag not in _VOID_TAGS:
            self._record(line, "unexpected closing tag </%s>" % tag)


def check_html(code: str, *, timeout: float = SYNTAX_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Structure-check an HTML block and syntax-check its inline scripts.

    External ``src`` / ``href`` URLs are allowed: the client's preview sandbox
    loads CDN scripts, so a remote reference is not a defect.  Raises
    ``WebCheckUnavailable`` only when an inline script needs ``node`` and the
    structure itself is sound.
    """
    parser = _HtmlStructure()
    try:
        parser.feed(code)
        parser.close()
    except (ValueError, AssertionError) as exc:
        return {"error": "HTML parse failed: %s" % exc, "inconclusive": False}
    for name, opened in parser.stack:
        if name not in _OPTIONAL_END_TAGS:
            parser._record(opened, "<%s> is never closed" % name)
    if parser.errors:
        return {"error": "; ".join(parser.errors), "inconclusive": False}
    for script, start_line, module in parser.scripts:
        result = check_js_syntax(script, module, line_offset=start_line - 1, timeout=timeout)
        if result["error"]:
            return {"error": "inline <script>: %s" % result["error"], "inconclusive": False}
        if result["inconclusive"]:
            return {"error": None, "inconclusive": True}
    return {"error": None, "inconclusive": False}


def check_svg(code: str) -> dict[str, Any]:
    """Parse an SVG block as XML and require an ``svg`` root element."""
    try:
        root = _parse_xml(code)
    except ElementTree.ParseError as exc:
        return {"error": "XML parse error: %s" % exc, "inconclusive": False}
    local = root.tag.rsplit("}", 1)[-1].casefold()
    if local != "svg":
        return {"error": "root element is <%s>, expected <svg>" % local, "inconclusive": False}
    return {"error": None, "inconclusive": False}


def _parse_xml(code: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(code)
    except ElementTree.ParseError as exc:
        if "unbound prefix" not in str(exc):
            raise
    # Inline-SVG habit: ``xlink:href`` without declaring the namespace.
    patched = re.sub(
        r"<svg\b", '<svg xmlns:xlink="http://www.w3.org/1999/xlink"', code, count=1,
    )
    return ElementTree.fromstring(patched)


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


def _tool_verdict(
    returncode: int, stdout: str, stderr: str, timed_out: bool, tmp: str,
    *, pattern: str = "",
) -> dict[str, Any]:
    """Map a syntax tool's exit into a verdict; missing dependencies are not defects."""
    if timed_out:
        return _unsure()
    if returncode == 0:
        return _ok()
    text = ("%s\n%s" % (stderr, stdout)).replace(tmp, "block").strip()
    if _MISSING_DEP.search(text):
        return _unsure()
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    picked = [ln for ln in lines if re.search(pattern or r"error|Error|syntax", ln)] or lines
    return _fail("\n".join(picked[:_MAX_ERRORS]))


def _run_in_tmp(
    code: str, filename: str, build: Callable[[str, str], list[str]], timeout: float,
    *, pattern: str = "",
) -> dict[str, Any]:
    """Write ``code`` to ``filename`` in a fresh temp dir and run ``build(path, tmp)``."""
    with tempfile.TemporaryDirectory(
        prefix="sonder-lintcheck-", ignore_cleanup_errors=(os.name == "nt"),
    ) as tmp:
        path = os.path.join(tmp, filename)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(code)
        command = build(path, tmp)
        returncode, stdout, stderr, timed_out = code_check._run_external_process(
            command, float(timeout),
        )
        return _tool_verdict(returncode, stdout, stderr, timed_out, tmp, pattern=pattern)


_STRIP_TYPES = (
    "const m=require('node:module');"
    "process.stdout.write(m.stripTypeScriptTypes(require('fs').readFileSync(process.argv[1],'utf8')))"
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
            [node, "-e", _STRIP_TYPES, path], timeout,
        )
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
        lambda path, tmp: [javac, "-proc:none", "-d", tmp, path], timeout, pattern=r"error",
    )


def _check_go(code: str, timeout: float) -> dict[str, Any]:
    gofmt = _which("gofmt")
    has_package = re.search(r"^\s*package\s+\w+", code, re.MULTILINE)
    source = code if has_package else "package main\n\n" + code
    return _run_in_tmp(
        source, "block.go", lambda path, _t: [gofmt, "-e", path], timeout,
        pattern=r"block\.go|expected",
    )


def _check_rust(code: str, timeout: float) -> dict[str, Any]:
    rustc = _which("rustc")
    return _run_in_tmp(
        code, "block.rs",
        lambda path, tmp: [
            rustc, "--emit=metadata", "--crate-type", "lib", "--edition", "2021",
            "-A", "warnings", "-o", os.path.join(tmp, "block.rmeta"), path,
        ],
        timeout, pattern=r"^error",
    )


def _check_ruby(code: str, timeout: float) -> dict[str, Any]:
    ruby = _which("ruby")
    return _run_in_tmp(code, "block.rb", lambda path, _t: [ruby, "-c", path], timeout)


def _check_php(code: str, timeout: float) -> dict[str, Any]:
    php = _which("php")
    source = code if code.lstrip().startswith("<?") else "<?php\n" + code
    return _run_in_tmp(source, "block.php", lambda path, _t: [php, "-l", path], timeout)


def _check_lua(code: str, timeout: float) -> dict[str, Any]:
    luac = _which("luac", "luac5.4", "luac5.3", "luac5.1")
    return _run_in_tmp(code, "block.lua", lambda path, _t: [luac, "-p", path], timeout)


def _check_json(code: str, timeout: float) -> dict[str, Any]:
    try:
        json.loads(code)
    except ValueError as exc:
        # Illustrative JSON ("...", comments, <placeholders>) is not a defect.
        return _unsure() if _DATA_PLACEHOLDER.search(code) else _fail("JSON error: %s" % exc)
    return _ok()


def _check_toml(code: str, timeout: float) -> dict[str, Any]:
    try:
        tomllib.loads(code)
    except tomllib.TOMLDecodeError as exc:
        return _unsure() if _DATA_PLACEHOLDER.search(code) else _fail("TOML error: %s" % exc)
    return _ok()


def _check_yaml(code: str, timeout: float) -> dict[str, Any]:
    try:
        yaml = importlib.import_module("yaml")
    except ImportError:
        raise WebCheckUnavailable("yaml") from None
    try:
        list(yaml.safe_load_all(code))
    except yaml.YAMLError as exc:
        return _unsure() if _DATA_PLACEHOLDER.search(code) else _fail("YAML error: %s" % exc)
    return _ok()


def _check_xml(code: str, timeout: float) -> dict[str, Any]:
    try:
        ElementTree.fromstring(code)
    except ElementTree.ParseError as exc:
        if "junk after document element" in str(exc):
            try:  # a fragment with several roots
                ElementTree.fromstring("<root>%s</root>" % code)
                return _ok()
            except ElementTree.ParseError:
                pass
        return _fail("XML parse error: %s" % exc)
    return _ok()


# Static tier: parse or compile only, never execute.  Keys are exactly
# ``policy.CHECKED_LANGUAGES``.
STATIC_CHECKERS: dict[str, Callable[[str, float], dict[str, Any]]] = {
    "javascript": lambda code, timeout: check_js_syntax(code, timeout=timeout),
    "typescript": _check_typescript,
    "json": _check_json,
    "yaml": _check_yaml,
    "toml": _check_toml,
    "xml": _check_xml,
    "html": lambda code, timeout: check_html(code, timeout=timeout),
    "svg": lambda code, timeout: check_svg(code),
    "bash": _check_bash,
    "powershell": _check_powershell,
    "c": lambda code, timeout: _check_c_family(code, timeout, cpp=False),
    "cpp": lambda code, timeout: _check_c_family(code, timeout, cpp=True),
    "java": _check_java,
    "go": _check_go,
    "rust": _check_rust,
    "ruby": _check_ruby,
    "php": _check_php,
    "lua": _check_lua,
}
STATIC_TIER: frozenset[str] = frozenset(STATIC_CHECKERS)


def run_block(language: str, code: str, timeout: float = 8) -> dict[str, Any]:
    """Run one block under hardened limits and report the outcome."""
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
    code was actually run and exited cleanly.  Raises ``WebCheckUnavailable``
    when the language's tool is needed and missing.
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
        return run_block(language, code, timeout)
    return result


__all__ = [
    "STATIC_CHECKERS", "STATIC_TIER", "WebCheckUnavailable", "check_block", "check_html",
    "check_js_syntax", "check_svg", "run_block", "web_code_gate_targets",
]
