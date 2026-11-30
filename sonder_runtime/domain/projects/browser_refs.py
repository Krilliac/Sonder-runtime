"""Reference extraction and ES-module graph for browser projects (design 2026-11-30 sections 8.1, 9.2).

This is the *static* side used by the project checks. The authority at run time is the sandboxed
frame (``project.html`` with its vendored ``es-module-lexer``); this module must not be more
permissive than that, and its JavaScript scanner is a heuristic for the common import forms (a
regular-expression literal containing a quote can confuse it; the frame's lexer is exact). It never
executes anything and has no I/O.

Rules mirrored from section 9.2:

* only relative references inside the virtual project root resolve; ``//host``, ``\\\\host``, any
  scheme (any case), ``data:``/``blob:`` and ``../`` that climbs above the root are *not* local;
* ``<base>`` is refused (the frame's resolver does not support it);
* an import cycle refuses the module project (Q5).

Known differences from the frame's resolver (the frame is authoritative; this module only has to
be no more permissive):

* **Schemes.** ``javascript:``, ``file:``, ``mailto:``, ``ws:`` and every other scheme classify as
  ``other_scheme`` and are never resolved or counted as missing here; the frame passes them through
  untouched for the CSP to decide. ``data:`` and ``blob:`` are likewise not resolved.
* **``%5c``.** The path is percent-decoded exactly once and then a decoded backslash is treated as
  ``/`` (so ``..%5cx`` is a climb and ``a%5cb.js`` resolves to ``a/b.js``). A browser keeps ``%5c``
  encoded in the request path (a file name containing a backslash) and only converts a literal
  backslash. This module is therefore stricter on climbing and may resolve a name the frame would
  report as not found; project paths cannot contain a backslash, so neither names a real file.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser

from sonder_runtime.domain.projects.paths import decode_url_path_once

_STRIP = "".join(chr(c) for c in range(33))
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s"']+))\s*\)""", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"""@import\s+(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_AUTHORITY = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.\-]*:)?//([^/?#]*)")
_IDENT = re.compile(r"[A-Za-z0-9_$]+")
_JS_STATIC = re.compile(
    r"""\s*(?:(?:[\w$]+\s*,\s*)?(?:\*\s*as\s+[\w$]+|\{[^}]*\}|[\w$]+)\s*from\s*)?(["'])([^"'\\\n]+)\1"""
)
_JS_DYNAMIC = re.compile(r"""\s*\(\s*(["'])([^"'\\\n]*)\1\s*\)""")
_JS_EXPORT_FROM = re.compile(r"""\s*(?:\*(?:\s*as\s+[\w$]+)?|\{[^}]*\})\s*from\s*(["'])([^"'\\\n]+)\1""")


# --------------------------------------------------------------------------- URL classification


def _clean_url(url: str) -> str:
    """Apply the URL parser's pre-processing: drop tabs/newlines, trim C0 controls and spaces."""
    return re.sub(r"[\t\r\n]", "", url).strip(_STRIP)


def classify_url(url: str) -> str:
    """Return ``local``, ``empty``, ``fragment``, ``external``, ``data``, ``blob`` or ``other_scheme``."""
    s = _clean_url(url)
    if s == "":
        return "empty"
    if s.startswith("#"):
        return "fragment"
    if len(s) >= 2 and s[0] in "/\\" and s[1] in "/\\":
        return "external"
    match = _SCHEME.match(s)
    if match:
        scheme = match.group(1).lower()
        if scheme in ("http", "https"):
            return "external"
        if scheme == "data":
            return "data"
        if scheme == "blob":
            return "blob"
        return "other_scheme"
    return "local"


def resolve_local(base_path: str, url: str) -> str | None:
    """Resolve a local ``url`` against the project path ``base_path``; ``None`` if not resolvable.

    The query and fragment are dropped, the path is percent-decoded exactly once, backslashes
    count as ``/``, a leading ``/`` means the project root, and ``..`` above the root yields
    ``None`` (inside the frame this is "not found", never the page's real path).
    """
    if classify_url(url) != "local":
        return None
    s = _clean_url(url)
    for sep in ("#", "?"):
        s = s.split(sep, 1)[0]
    if s == "":
        return None
    try:
        s = decode_url_path_once(s)
    except UnicodeDecodeError:
        return None
    s = s.replace("\\", "/")
    if s.startswith("/"):
        parts: list[str] = []
        s = s.lstrip("/")
    else:
        base_dir = posixpath.dirname(base_path)
        parts = base_dir.split("/") if base_dir else []
    for seg in s.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts) or None


# --------------------------------------------------------------------------- CSS and JS


def extract_css_refs(css: str) -> tuple[str, ...]:
    """URLs referenced by ``url(...)`` and ``@import`` in ``css``, in order, without repeats."""
    text = _CSS_COMMENT.sub("", css)
    found: list[tuple[int, str]] = []
    for rx in (_CSS_URL, _CSS_IMPORT):
        for m in rx.finditer(text):
            value = next((g for g in m.groups() if g is not None), "")
            if value.strip():
                found.append((m.start(), value.strip()))
    found.sort()
    seen: dict[str, None] = {}
    for _pos, value in found:
        seen.setdefault(value, None)
    return tuple(seen)


@dataclass(frozen=True)
class JsImport:
    spec: str
    kind: str  # "static" | "export_from" | "dynamic"


def extract_js_imports(js: str) -> tuple[JsImport, ...]:
    """Module specifiers in ``js``: static imports, ``export ... from`` and ``import('literal')``.

    Comments, string literals and template literals are skipped. ``import(expr)`` with a
    non-literal argument is ignored (the frame cannot rewrite it either).
    """
    found: list[JsImport] = []
    n = len(js)
    i = 0
    while i < n:
        ch = js[i]
        if ch == "/" and js.startswith("//", i):
            end = js.find("\n", i)
            i = n if end < 0 else end + 1
        elif ch == "/" and js.startswith("/*", i):
            end = js.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif ch in "\"'`":
            i = _skip_string(js, i)
        elif word := _IDENT.match(js, i):
            end = word.end()
            text = word.group(0)
            previous = js[:i].rstrip()[-1:]
            if previous != "." and text in ("import", "export"):
                matched = _match_import(js, end, text)
                if matched is not None:
                    found.append(JsImport(matched[0], matched[1]))
                    end = matched[2]
            i = end
        else:
            i += 1
    return tuple(found)


def _skip_string(js: str, start: int) -> int:
    quote = js[start]
    i = start + 1
    n = len(js)
    while i < n:
        c = js[i]
        if c == "\\":
            i += 2
            continue
        if c == quote:
            return i + 1
        if c == "\n" and quote != "`":
            return i + 1
        i += 1
    return n


def _match_import(js: str, pos: int, word: str) -> tuple[str, str, int] | None:
    if word == "export":
        m = _JS_EXPORT_FROM.match(js, pos)
        return (m.group(2), "export_from", m.end()) if m else None
    m = _JS_STATIC.match(js, pos)
    if m:
        return m.group(2), "static", m.end()
    m = _JS_DYNAMIC.match(js, pos)
    if m:
        return m.group(2), "dynamic", m.end()
    return None


# --------------------------------------------------------------------------- HTML


@dataclass(frozen=True)
class Ref:
    """A reference found in HTML: ``url`` as written, the ``tag``/``attr`` it came from."""

    url: str
    tag: str
    attr: str
    module: bool = False


@dataclass(frozen=True)
class HtmlScan:
    refs: tuple[Ref, ...]
    has_base: bool


_SRC_TAGS = frozenset({"img", "audio", "video", "source", "track", "embed", "iframe", "input"})


class _HtmlRefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[Ref] = []
        self.has_base = False
        self._text_tag = ""
        self._text_module = False
        self._buffer: list[str] = []

    def _add(self, url: str | None, tag: str, attr: str, module: bool = False) -> None:
        if url is None:
            return
        value = url.strip()
        if value and not value.startswith("#"):
            self.refs.append(Ref(value, tag, attr, module))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): v for k, v in attrs}
        if tag == "base":
            self.has_base = True
        elif tag == "script":
            module = (a.get("type") or "").strip().lower() == "module"
            self._add(a.get("src"), tag, "src", module)
            self._text_tag, self._text_module, self._buffer = "script", module, []
        elif tag == "style":
            self._text_tag, self._text_module, self._buffer = "style", False, []
        elif tag == "link":
            self._add(a.get("href"), tag, "href")
        elif tag == "a":
            self._add(a.get("href"), tag, "href")
        elif tag == "object":
            self._add(a.get("data"), tag, "data")
        elif tag in _SRC_TAGS:
            self._add(a.get("src"), tag, "src")
            srcset = a.get("srcset")
            if tag in ("img", "source") and srcset:
                for candidate in srcset.split(","):
                    parts = candidate.split()
                    if parts:
                        self._add(parts[0], tag, "srcset")
            if tag == "video":
                self._add(a.get("poster"), tag, "poster")
        style = a.get("style")
        if style:
            for url in extract_css_refs(style):
                self._add(url, tag, "style")

    def handle_data(self, data: str) -> None:
        if self._text_tag:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != self._text_tag:
            return
        text = "".join(self._buffer)
        if tag == "style":
            for url in extract_css_refs(text):
                self._add(url, "style", "url")
        elif self._text_module:
            for imp in extract_js_imports(text):
                self._add(imp.spec, "script", "import", True)
        self._text_tag, self._text_module, self._buffer = "", False, []


def extract_html_refs(html: str) -> HtmlScan:
    """References in an HTML document (comments and classic inline scripts are ignored)."""
    parser = _HtmlRefParser()
    parser.feed(html)
    parser.close()
    return HtmlScan(tuple(parser.refs), parser.has_base)


# --------------------------------------------------------------------------- module graph


@dataclass(frozen=True)
class ModuleGraph:
    """Result of :func:`build_module_graph`. All ``(path, spec)`` pairs use the spec as written."""

    edges: Mapping[str, tuple[str, ...]]
    missing: tuple[tuple[str, str], ...] = ()
    bare: tuple[tuple[str, str], ...] = ()
    external: tuple[tuple[str, str], ...] = ()
    escapes: tuple[tuple[str, str], ...] = ()
    cycles: tuple[tuple[str, ...], ...] = field(default=())


def _find_cycles(edges: Mapping[str, tuple[str, ...]]) -> tuple[tuple[str, ...], ...]:
    """Cyclic strongly connected components (Tarjan, iterative), members in discovery order."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    cycles: list[tuple[str, ...]] = []
    counter = 0
    for root in edges:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, child = work.pop()
            if child == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            targets = edges.get(node, ())
            advanced = False
            for k in range(child, len(targets)):
                nxt = targets[k]
                if nxt not in index:
                    work.append((node, k + 1))
                    work.append((nxt, 0))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            if low[node] == index[node]:
                members: list[str] = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    members.append(top)
                    if top == node:
                        break
                members.reverse()
                if len(members) > 1 or node in edges.get(node, ()):
                    cycles.append(tuple(members))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return tuple(cycles)


def build_module_graph(
    texts: Mapping[str, str], entries: Iterable[str], *, all_paths: Collection[str]
) -> ModuleGraph:
    """Follow ES imports from ``entries`` through ``texts`` (path -> source text).

    Only modules reachable from ``entries`` are visited. A relative specifier resolves against the
    importing file; it is ``missing`` when absent from ``all_paths``, an ``escape`` when it climbs
    above the project root, ``external`` when it has a scheme or ``//host``, and ``bare`` when it
    is neither (no import maps in projects). ``edges`` lists only edges to existing files.
    """
    edges: dict[str, tuple[str, ...]] = {}
    missing: list[tuple[str, str]] = []
    bare: list[tuple[str, str]] = []
    external: list[tuple[str, str]] = []
    escapes: list[tuple[str, str]] = []
    queue = [e for e in entries if e in all_paths]
    while queue:
        node = queue.pop(0)
        if node in edges:
            continue
        targets: dict[str, None] = {}
        edges[node] = ()
        if node in texts:
            for imp in extract_js_imports(texts[node]):
                spec = imp.spec
                if spec.startswith(("./", "../", "/")):
                    resolved = resolve_local(node, spec)
                    if resolved is None:
                        escapes.append((node, spec))
                    elif resolved in all_paths:
                        targets.setdefault(resolved, None)
                        queue.append(resolved)
                    else:
                        missing.append((node, spec))
                elif classify_url(spec) == "local":
                    bare.append((node, spec))
                else:
                    external.append((node, spec))
        edges[node] = tuple(targets)
    return ModuleGraph(
        edges=edges,
        missing=tuple(missing),
        bare=tuple(bare),
        external=tuple(external),
        escapes=tuple(escapes),
        cycles=_find_cycles(edges),
    )


# --------------------------------------------------------------------------- whole-project report


@dataclass(frozen=True)
class BrowserRefReport:
    missing: tuple[tuple[str, str], ...]
    external_hosts: tuple[str, ...]
    module_graph: ModuleGraph
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def _host_of(url: str) -> str:
    """Lower-cased host of an absolute or scheme-relative http(s) URL; ``""`` if there is none."""
    s = _clean_url(url).replace("\\", "/")
    match = _AUTHORITY.match(s)
    if not match:
        return ""
    authority = match.group(1).rsplit("@", 1)[-1]
    if authority.startswith("["):
        return authority[1:].split("]", 1)[0].lower()
    return authority.split(":", 1)[0].lower()


def analyze_browser_project(entry: str, texts: Mapping[str, str], *, all_paths: Collection[str]) -> BrowserRefReport:
    """Static reference check of a browser project.

    ``texts`` maps text-file paths to their decoded content; ``all_paths`` lists every project
    file (including binary assets). Reports missing local references, external hosts (``<a>``
    links excluded), ``<base>``, escaping references and module problems (cycles, bare specifiers,
    missing modules).
    """
    empty = ModuleGraph(edges={})
    if entry not in all_paths:
        return BrowserRefReport((), (), empty, (f"entry '{entry}' does not exist in the project",))
    problems: list[str] = []
    missing: list[tuple[str, str]] = []
    hosts: dict[str, None] = {}
    module_entries: dict[str, None] = {}

    def check_ref(source: str, url: str, *, required: bool, module: bool) -> str | None:
        klass = classify_url(url)
        if klass == "external":
            if required:
                host = _host_of(url)
                if host:
                    hosts.setdefault(host, None)
            return None
        if klass != "local":
            return None
        resolved = resolve_local(source, url)
        if resolved is None:
            if required:
                problems.append(f"'{url}' in '{source}' points outside the project root")
            return None
        if resolved not in all_paths:
            if required and (source, url) not in missing:
                missing.append((source, url))
                problems.append(f"'{url}' referenced from '{source}' does not exist in the project")
            return None
        if module:
            module_entries.setdefault(resolved, None)
        return resolved

    scan = extract_html_refs(texts.get(entry, ""))
    if scan.has_base:
        problems.append("<base> is not supported in projects; remove it and use relative paths")
    css_queue: list[str] = []
    for ref in scan.refs:
        resolved = check_ref(entry, ref.url, required=ref.tag != "a", module=ref.module)
        if resolved is not None and resolved.casefold().endswith(".css") and ref.tag != "a":
            css_queue.append(resolved)

    seen_css: set[str] = set()
    while css_queue:
        css_path = css_queue.pop(0)
        if css_path in seen_css or css_path not in texts:
            continue
        seen_css.add(css_path)
        for url in extract_css_refs(texts[css_path]):
            resolved = check_ref(css_path, url, required=True, module=False)
            if resolved is not None and resolved.casefold().endswith(".css"):
                css_queue.append(resolved)

    graph = build_module_graph(texts, list(module_entries), all_paths=all_paths)
    for src, spec in graph.missing:
        if (src, spec) not in missing:
            missing.append((src, spec))
        problems.append(f"module import '{spec}' in '{src}' does not exist in the project")
    for src, spec in graph.escapes:
        problems.append(f"module import '{spec}' in '{src}' points outside the project root")
    for src, spec in graph.bare:
        problems.append(f"bare module specifier '{spec}' in '{src}' cannot be resolved; use a relative path like './x.js'")
    for _src, spec in graph.external:
        host = _host_of(spec)
        if host:
            hosts.setdefault(host, None)
    for members in graph.cycles:
        problems.append("module import cycle: " + " -> ".join((*members, members[0])))
    return BrowserRefReport(tuple(missing), tuple(hosts), graph, tuple(problems))
