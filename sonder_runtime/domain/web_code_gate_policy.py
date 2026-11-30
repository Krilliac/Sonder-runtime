"""Pure selection rules for the chat code gate's non-Python languages and the bug review.

The Python gate lives in ``code_gate_policy``.  This module owns which fenced
blocks of a reply the gate checks for every other language the runtime can
check, which blocks the final bug review looks at, which blocks may be run
(versus checked statically), and the wording that names a language in repair
prompts and banners.  It is stdlib-only.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_WEB_BLOCKS = 4
MAX_BLOCK_BYTES = 64 * 1024

# ``` or ~~~ fences of any length >= 3; the closing fence repeats the opener's
# character at least as many times.
_FENCE_RE = re.compile(
    r"(?P<fence>(?P<ch>[`~])(?P=ch){2,})(?P<info>[^\n`]*)\n(?P<body>.*?)(?P=fence)(?P=ch)*",
    re.DOTALL,
)

# Fence tag -> canonical language, for every language that has a checker.
_TAG_LANGUAGES = {
    "js": "javascript", "javascript": "javascript", "mjs": "javascript", "node": "javascript",
    "ts": "typescript", "typescript": "typescript", "mts": "typescript",
    "json": "json", "yaml": "yaml", "yml": "yaml", "toml": "toml", "xml": "xml",
    "html": "html", "htm": "html", "xhtml": "html", "svg": "svg",
    "bash": "bash", "sh": "bash",
    "powershell": "powershell", "pwsh": "powershell", "ps1": "powershell",
    "c": "c", "c99": "c", "c11": "c",
    "cpp": "cpp", "c++": "cpp", "cxx": "cpp", "cc": "cpp", "hpp": "cpp",
    "java": "java", "go": "go", "golang": "go",
    "ruby": "ruby", "rb": "ruby", "php": "php", "lua": "lua",
}
# Languages with a gate checker (the adapter's table must cover exactly these).
CHECKED_LANGUAGES: frozenset[str] = frozenset(set(_TAG_LANGUAGES.values()))

# Other tags the review sees as code; anything not excluded below is kept too.
_OTHER_TAGS = {
    "py": "python", "python": "python", "python3": "python",
    "cs": "csharp", "c#": "csharp", "csharp": "csharp", "kt": "kotlin", "kotlin": "kotlin",
    "zsh": "zsh", "shell": "bash", "pl": "perl", "perl": "perl", "bat": "batch",
    "cmd": "batch", "batch": "batch", "rscript": "r", "r": "r", "rs": "rust",
}

# Output, transcripts, prose-like and data/config blocks: never a review trigger.
REVIEW_EXCLUDED_TAGS = frozenset({
    "text", "txt", "plain", "plaintext", "console", "output", "log", "logs", "stdout",
    "stderr", "terminal", "shell-session", "shellsession", "ansi", "diff", "patch",
    "markdown", "md", "csv", "tsv", "math", "latex", "tex", "mermaid", "ini", "env",
    "json", "jsonc", "yaml", "yml", "toml", "xml", "conf", "properties",
})

_LABELS = {
    "javascript": "JavaScript code block", "typescript": "TypeScript code block",
    "html": "HTML block", "svg": "SVG block", "xml": "XML block", "json": "JSON block",
    "yaml": "YAML block", "toml": "TOML block", "bash": "shell script block",
    "powershell": "PowerShell code block", "c": "C code block", "cpp": "C++ code block",
    "csharp": "C# code block", "java": "Java code block", "go": "Go code block",
    "rust": "Rust code block", "ruby": "Ruby code block", "php": "PHP code block",
    "lua": "Lua code block", "python": "Python code block",
}

# Languages the gate may *run* when execution is allowed (code_runner supports
# run limits for them).  Shell and PowerShell are never auto-run: they exist to
# mutate the host.
EXECUTABLE_LANGUAGES: frozenset[str] = frozenset({
    "javascript", "typescript", "ruby", "php", "lua", "go", "java",
})

_PYTHON_SIGNS = re.compile(
    r"^\s*(?:def\s+\w+|class\s+\w+|import\s+\w+|from\s+[\w.]+\s+import\s)",
    re.MULTILINE,
)
_UNTAGGED_HTML = re.compile(r"^\s*(?:<!doctype\s+html|<html[\s>])", re.IGNORECASE)
_UNTAGGED_SVG = re.compile(r"^\s*(?:<\?xml[^>]*>\s*)?<svg[\s>]", re.IGNORECASE)
_CODE_LINE_END = re.compile(r"(?:[;{}]|=>|:=)\s*$", re.MULTILINE)
_TRANSCRIPT = re.compile(r"^\s*(?:\$|>|PS [A-Z]:\\[^>]*>)\s", re.MULTILINE)

# Bare identifiers that mean "browser, server or interactive code": a host run
# would only produce a false failure, so such blocks are checked statically.
_NON_HOST_RUNNABLE = re.compile(
    r"(?<![\w$.])(?:document|window|canvas|requestAnimationFrame|alert|confirm|"
    r"prompt|navigator|localStorage|sessionStorage|addEventListener|fetch|"
    r"XMLHttpRequest|location|HTMLElement|Image|Audio|WebSocket|"
    r"createServer|readline|setInterval)(?![\w$])"
    r"|\.listen\s*\(|process\.stdin|require\s*\(\s*['\"](?:http|https|net|readline)['\"]"
)
_OTHER_NON_HOST = re.compile(
    r"\b(?:gets|STDIN|\$stdin|io\.read|io\.lines|fmt\.Scan\w*|os\.Stdin|System\.in|"
    r"Scanner|readLine|fgets|ListenAndServe|TCPServer|WEBrick|stream_socket_server|"
    r"fopen\s*\(\s*['\"]php://stdin|socket\.)\b"
)


def language_label(language: str) -> str:
    """Human wording for ``language`` in prompts and banners."""
    return _LABELS.get(language, "%s code block" % language)


def _tag_of(info: str) -> str:
    return ((info or "").strip().split() or [""])[0].lower().strip("{}.")


def _classify(info: str, body: str) -> str | None:
    """Canonical language of a block (checked or not), or ``None`` for non-code."""
    tag = _tag_of(info)
    if tag:
        if tag in _TAG_LANGUAGES:
            return _TAG_LANGUAGES[tag]
        if tag in REVIEW_EXCLUDED_TAGS:
            return None
        return _OTHER_TAGS.get(tag, tag)
    if _UNTAGGED_HTML.match(body):
        return "html"
    if _UNTAGGED_SVG.match(body):
        return "svg"
    if _PYTHON_SIGNS.search(body):
        return "python"
    if _TRANSCRIPT.search(body):
        return None
    if len(_CODE_LINE_END.findall(body)) >= 2:
        return "unknown"
    return None


def _blocks(reply: str) -> Iterator[tuple[str, str, str | None]]:
    text = str(reply or "")
    if "```" not in text and "~~~" not in text:
        return
    for match in _FENCE_RE.finditer(text):
        info, code = match["info"], match["body"].strip()
        if code and len(code.encode("utf-8", errors="replace")) <= MAX_BLOCK_BYTES:
            yield _tag_of(info), code, _classify(info, code)


def web_code_gate_targets(reply: str) -> list[tuple[str, str]]:
    """Return ``(language, code)`` for the reply's checkable non-Python blocks.

    At most ``MAX_WEB_BLOCKS`` blocks, each at most ``MAX_BLOCK_BYTES`` of
    UTF-8 (larger blocks are skipped, not truncated, so the gate never judges
    half a program).  Shell blocks written as transcripts (``$ cmd``) are not
    scripts and are skipped.
    """
    found: list[tuple[str, str]] = []
    for _tag, code, language in _blocks(reply):
        if language not in CHECKED_LANGUAGES:
            continue
        if language == "bash" and _TRANSCRIPT.search(code):
            continue
        found.append((str(language), code))
        if len(found) >= MAX_WEB_BLOCKS:
            break
    return found


def review_code_blocks(reply: str) -> list[tuple[str, str]]:
    """Every code block the bug review covers, in order, in any language."""
    return [
        (str(language), code)
        for tag, code, language in _blocks(reply)
        if language and tag not in REVIEW_EXCLUDED_TAGS
    ]


def review_has_checker(language: str) -> bool:
    """Whether a reviewed block of ``language`` can be re-checked."""
    return language in CHECKED_LANGUAGES or language == "python"


def runs_on_host(language: str, code: str) -> bool:
    """False when the block looks like browser/server/interactive code."""
    text = str(code or "")
    if language in ("javascript", "typescript") and _NON_HOST_RUNNABLE.search(text):
        return False
    return _OTHER_NON_HOST.search(text) is None


_C_SPLICE = re.compile(r"\\\r?\n")
# One left-to-right pass: string, char and raw-string literals are kept as they are (an
# include path is a literal) so a comment marker inside one is not mistaken for a comment.
_C_TOKEN = re.compile(
    r"""R"(?P<d>[^()\\\s]{0,16})\(.*?\)(?P=d)"|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|/\*.*?\*/|//[^\n]*""",
    re.DOTALL,
)
_C_DIRECTIVE = re.compile(
    r"^[ \t]*#[ \t]*(include_next|include|import|embed|pragma[ \t]+GCC[ \t]+dependency)\b"
    r"(?P<rest>[^\n]*)",
    re.MULTILINE | re.IGNORECASE,
)
_C_LITERAL_PATH = re.compile(r'^\s*(?:<([^>\n]*)>|"([^"\n]*)")')
_C_HAS = re.compile(r"__has_(?:include|include_next|embed)\b\s*\(?(?P<rest>[^\n]{0,300})")
_PWSH_FILE_ACCESS = re.compile(
    r"^\s*using\s+(?:module|assembly)\b|^\s*#requires\b[^\n]*-(?:modules?|assembly)\b",
    re.MULTILINE | re.IGNORECASE,
)


def _unsafe_include_path(path: str) -> bool:
    return (
        not path.strip()
        or ".." in path
        or "\\" in path
        or ":" in path
        or path.startswith(("/", "~"))
    )


def c_includes_are_unsafe(code: str) -> bool:
    """True when a C/C++ block names a file outside a plain relative/system header.

    A compiler diagnostic quotes the offending source line, so an include of an
    absolute, parent-relative, UNC or computed path would turn the syntax check
    into a host file read.  Trigraphs, digraphs, line splices and comments are
    normalised first so they cannot hide the directive.
    """
    text = str(code or "").replace("??=", "#").replace("??/", "\\")
    text = text.replace("%:%:", "##").replace("%:", "#")
    text = _C_SPLICE.sub("", text)
    text = _C_TOKEN.sub(lambda m: " " if m.group(0).startswith("/") else m.group(0), text)
    if re.search(r"_Pragma\b", text):
        return True  # a macro can build ``GCC dependency "<path>"``
    for match in _C_DIRECTIVE.finditer(text):
        if match.group(1).lower().startswith("pragma"):
            return True
        literal = _C_LITERAL_PATH.match(match.group("rest"))
        if literal is None or _unsafe_include_path(literal.group(1) or literal.group(2) or ""):
            return True
    for match in _C_HAS.finditer(text):
        literal = _C_LITERAL_PATH.match(match.group("rest"))
        if literal is None or _unsafe_include_path(literal.group(1) or literal.group(2) or ""):
            return True
    return False


def checker_would_read_files(language: str, code: str) -> bool:
    """True when the syntax tool for ``language`` could read a host file for this block."""
    if language in ("c", "cpp"):
        return c_includes_are_unsafe(code)
    if language == "powershell":
        return _PWSH_FILE_ACCESS.search(code) is not None
    return False


def javascript_runs_on_host(code: str) -> bool:
    """Backward-compatible spelling of ``runs_on_host`` for JavaScript."""
    return runs_on_host("javascript", code)


__all__ = [
    "CHECKED_LANGUAGES", "EXECUTABLE_LANGUAGES", "c_includes_are_unsafe", "checker_would_read_files", "MAX_BLOCK_BYTES", "MAX_WEB_BLOCKS",
    "REVIEW_EXCLUDED_TAGS", "javascript_runs_on_host", "language_label",
    "review_code_blocks", "review_has_checker", "runs_on_host", "web_code_gate_targets",
]
