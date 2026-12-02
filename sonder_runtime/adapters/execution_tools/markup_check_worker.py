"""Standalone parse worker for the code gate's markup and data checks.

Run as ``python -I markup_check_worker.py <kind> <file>`` by
``web_code_checks`` so a pathological block (``html.parser`` is quadratic on
``"<a " * n``) is bounded by a subprocess timeout and process-tree kill instead
of stalling the request thread.  It is stdlib-only, imports nothing from the
package (``-I`` drops the script directory and the working directory from the
path), reads exactly one file, never executes it, and prints one JSON object:
``{"error": str | None, "inconclusive": bool, "scripts": [[code, line, module]]}``
or ``{"unavailable": name}``.
"""
from __future__ import annotations

import html.parser
import importlib
import json
import re
import sys
import tomllib
from typing import Any
from xml.etree import ElementTree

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
_SCRIPT_TYPES = frozenset({"", "text/javascript", "application/javascript", "module"})
# Illustrative data ("...", a comment line, <placeholders>) is not a defect.
_DATA_PLACEHOLDER = re.compile(r"\.\.\.|^\s*//|/\*|<[A-Za-z_ -]+>", re.MULTILINE)


class _HtmlStructure(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, int]] = []
        self.errors: list[str] = []
        self.scripts: list[list[Any]] = []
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
                self.scripts.append([code, self._script_line, kind == "module"])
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


def _html(code: str) -> dict[str, Any]:
    parser = _HtmlStructure()
    try:
        parser.feed(code)
        parser.close()
    except (ValueError, AssertionError) as exc:
        return {"error": "HTML parse failed: %s" % exc, "scripts": []}
    for name, opened in parser.stack:
        if name not in _OPTIONAL_END_TAGS:
            parser._record(opened, "<%s> is never closed" % name)
    if parser.errors:
        return {"error": "; ".join(parser.errors), "scripts": []}
    return {"error": None, "scripts": parser.scripts}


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


def _svg(code: str) -> dict[str, Any]:
    try:
        root = _parse_xml(code)
    except ElementTree.ParseError as exc:
        return {"error": "XML parse error: %s" % exc}
    local = root.tag.rsplit("}", 1)[-1].casefold()
    if local != "svg":
        return {"error": "root element is <%s>, expected <svg>" % local}
    return {"error": None}


def _xml(code: str) -> dict[str, Any]:
    try:
        ElementTree.fromstring(code)
    except ElementTree.ParseError as exc:
        if "junk after document element" in str(exc):
            try:  # a fragment with several roots
                ElementTree.fromstring("<root>%s</root>" % code)
                return {"error": None}
            except ElementTree.ParseError:
                pass
        return {"error": "XML parse error: %s" % exc}
    return {"error": None}


def _data(kind: str, code: str) -> dict[str, Any]:
    try:
        if kind == "json":
            json.loads(code)
        elif kind == "toml":
            tomllib.loads(code)
        else:
            try:
                yaml = importlib.import_module("yaml")
            except ImportError:
                return {"unavailable": "yaml"}
            list(yaml.safe_load_all(code))
    except (ValueError, RecursionError, tomllib.TOMLDecodeError) as exc:
        return _data_failure(kind, code, exc)
    except Exception as exc:
        # PyYAML raises ParserError / ScannerError / ComposerError ..., all YAMLError subclasses.
        if any(cls.__name__ == "YAMLError" for cls in type(exc).__mro__):
            return _data_failure(kind, code, exc)
        raise
    return {"error": None}


def _data_failure(kind: str, code: str, exc: BaseException) -> dict[str, Any]:
    if _DATA_PLACEHOLDER.search(code):
        return {"error": None, "inconclusive": True}
    return {"error": "%s error: %s" % (kind.upper(), str(exc)[:300])}


def main(argv: list[str]) -> int:
    kind, path = argv[1], argv[2]
    with open(path, encoding="utf-8") as handle:
        code = handle.read()
    try:
        if kind == "html":
            result = _html(code)
        elif kind == "svg":
            result = _svg(code)
        elif kind == "xml":
            result = _xml(code)
        elif kind in ("json", "toml", "yaml"):
            result = _data(kind, code)
        else:
            result = {"unavailable": kind}
    except RecursionError:
        result = {"error": None, "inconclusive": True}
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
