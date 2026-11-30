"""Reference extraction and ESM graph for browser projects (design sections 8.1, 9.2, 9.4)."""

from __future__ import annotations

import pytest

from sonder_runtime.domain.projects import browser_refs as B

HTML = """<!doctype html>
<html><head>
<base href="/x/">
<link rel="stylesheet" href="css/style.css?v=2#top">
<link rel="icon" href="favicon.ico">
<style>@import "extra.css"; .a { background: url('img/bg.png'); }</style>
<script src="js/classic.js"></script>
<script type="module" src="js/main.js"></script>
<script type="module">import { x } from './inline.js';</script>
<script>var s = "import nothing from './not-a-ref.js'";</script>
</head><body style="background:url(img/body.png)">
<img src="img/a.png" srcset="img/a1.png 1x, img/a2.png 2x">
<audio src="snd/a.ogg"></audio><video poster="img/p.png"><source src="v/a.webm"></video>
<a href="#top">in page</a><a href="other.html">next</a><a href="https://example.com/x">out</a>
<script src="https://cdn.example.com/lib.js"></script>
<!-- <img src="commented.png"> -->
</body></html>"""


def _urls(refs, **kw) -> set[str]:
    return {r.url for r in refs if all(getattr(r, k) == v for k, v in kw.items())}


def test_html_refs_found() -> None:
    scan = B.extract_html_refs(HTML)
    urls = _urls(scan.refs)
    for expected in (
        "css/style.css?v=2#top",
        "favicon.ico",
        "extra.css",
        "img/bg.png",
        "js/classic.js",
        "js/main.js",
        "./inline.js",
        "img/body.png",
        "img/a.png",
        "img/a1.png",
        "img/a2.png",
        "snd/a.ogg",
        "img/p.png",
        "v/a.webm",
        "other.html",
        "https://cdn.example.com/lib.js",
        "https://example.com/x",
    ):
        assert expected in urls, expected
    assert "commented.png" not in urls
    assert "./not-a-ref.js" not in urls
    assert "#top" not in urls
    assert scan.has_base is True


def test_html_module_flag() -> None:
    scan = B.extract_html_refs(HTML)
    assert any(r.url == "js/main.js" and r.module for r in scan.refs)
    assert any(r.url == "js/classic.js" and not r.module for r in scan.refs)


def test_html_no_base() -> None:
    assert B.extract_html_refs("<p>hi</p>").has_base is False


def test_malformed_html_does_not_raise() -> None:
    scan = B.extract_html_refs("<img src=\"a.png><script src=b.js")
    assert isinstance(scan.refs, tuple)


@pytest.mark.parametrize(
    ("css", "expected"),
    [
        ("a{background:url(x.png)}", {"x.png"}),
        ('a{background:url( "y z.png" )}', {"y z.png"}),
        ("@import 'a.css'; @import url(b.css) screen;", {"a.css", "b.css"}),
        ("/* url(c.png) */ a{}", set()),
        ("a{background:url(data:image/png;base64,AAAA)}", {"data:image/png;base64,AAAA"}),
        ("@font-face{src:url(f.woff2) format('woff2'),url(f.woff)}", {"f.woff2", "f.woff"}),
    ],
)
def test_css_refs(css: str, expected: set) -> None:
    assert set(B.extract_css_refs(css)) == expected


@pytest.mark.parametrize(
    ("js", "specs"),
    [
        ("import a from './a.js';", [("./a.js", "static")]),
        ("import {a, b as c} from \"../lib/b.js\"\n", [("../lib/b.js", "static")]),
        ("import './side.js';", [("./side.js", "static")]),
        ("import * as ns from './ns.js';", [("./ns.js", "static")]),
        ("export * from './re.js'; export {x} from './re2.js';", [("./re.js", "export_from"), ("./re2.js", "export_from")]),
        ("const m = await import('./dyn.js');", [("./dyn.js", "dynamic")]),
        ("// import a from './no.js'\n/* import b from './no2.js' */ let s = 'import c from \"./no3.js\"';", []),
        ("const t = `import d from './no4.js'`; export const k = 1;", []),
        ("import(variable); import('./a' + b);", []),
        ("import.meta.url; important('x'); reimport('./z.js')", []),
        ("import a, {b} from './mix.js'", [("./mix.js", "static")]),
    ],
)
def test_js_imports(js: str, specs: list) -> None:
    got = [(i.spec, i.kind) for i in B.extract_js_imports(js)]
    assert got == specs


@pytest.mark.parametrize(
    ("url", "klass"),
    [
        ("img/a.png", "local"),
        ("./a.png", "local"),
        ("../a.png", "local"),
        ("/a.png", "local"),
        ("a.png?x=1#y", "local"),
        ("", "empty"),
        ("#frag", "fragment"),
        ("https://e.com/x", "external"),
        ("HTTPS://e.com/x", "external"),
        ("http://e.com/x", "external"),
        ("//host/x", "external"),
        ("\\\\host\\x", "external"),
        ("\\/host/x", "external"),
        ("data:text/plain,hi", "data"),
        ("DATA:text/plain,hi", "data"),
        ("blob:null/1234", "blob"),
        ("javascript:alert(1)", "other_scheme"),
        ("JaVaScRiPt:alert(1)", "other_scheme"),
        ("  javascript:alert(1)", "other_scheme"),
        ("java\tscript:alert(1)", "other_scheme"),
        ("file:///c:/x", "other_scheme"),
        ("mailto:a@b.c", "other_scheme"),
        ("ws://e.com", "other_scheme"),
    ],
)
def test_classify_url(url: str, klass: str) -> None:
    assert B.classify_url(url) == klass


@pytest.mark.parametrize(
    ("base", "url", "expected"),
    [
        ("index.html", "a.js", "a.js"),
        ("index.html", "./a.js", "a.js"),
        ("src/main.js", "./util.js", "src/util.js"),
        ("src/main.js", "../lib/x.js", "lib/x.js"),
        ("src/main.js", "/root.js", "root.js"),
        ("src/main.js", "a.js?v=1#h", "src/a.js"),
        ("src/main.js", "a%20b.js", "src/a b.js"),
        ("src/main.js", "a%252e.js", "src/a%2e.js"),
        ("src/main.js", "../../x.js", None),
        ("index.html", "../x.js", None),
        ("a/b/c.js", "../../../x.js", None),
        ("src/main.js", "sub//x.js", "src/sub/x.js"),
        ("src/main.js", "", None),
        ("src/main.js", "#x", None),
    ],
)
def test_resolve_local(base: str, url: str, expected) -> None:
    assert B.resolve_local(base, url) == expected


def test_resolve_local_refuses_non_local() -> None:
    for url in ("https://e.com/a.js", "//e.com/a.js", "data:x", "javascript:1"):
        assert B.resolve_local("index.html", url) is None


def test_module_graph_edges_missing_bare_external() -> None:
    texts = {
        "main.js": "import {a} from './a.js'; import 'lodash'; import 'https://cdn.example.com/x.js'; import './gone.js'",
        "a.js": "export * from './sub/b.js'; export const a = 1;",
        "sub/b.js": "export const b = 2;",
    }
    g = B.build_module_graph(texts, ["main.js"], all_paths=set(texts))
    assert g.edges["main.js"] == ("a.js",)
    assert g.edges["a.js"] == ("sub/b.js",)
    assert g.edges["sub/b.js"] == ()
    assert g.missing == (("main.js", "./gone.js"),)
    assert g.bare == (("main.js", "lodash"),)
    assert g.external == (("main.js", "https://cdn.example.com/x.js"),)
    assert g.cycles == ()
    assert g.escapes == ()


def test_module_graph_cycles() -> None:
    texts = {
        "a.js": "import './b.js'",
        "b.js": "import './c.js'",
        "c.js": "import './a.js'",
        "self.js": "import './self.js'",
        "ok.js": "import './b.js'",
    }
    g = B.build_module_graph(texts, ["a.js", "self.js", "ok.js"], all_paths=set(texts))
    assert len(g.cycles) == 2
    members = {frozenset(c) for c in g.cycles}
    assert frozenset({"a.js", "b.js", "c.js"}) in members
    assert frozenset({"self.js"}) in members


def test_module_graph_escape_is_reported() -> None:
    texts = {"main.js": "import '../../etc.js'"}
    g = B.build_module_graph(texts, ["main.js"], all_paths={"main.js"})
    assert g.escapes == (("main.js", "../../etc.js"),)


def test_module_graph_only_follows_reachable_and_handles_diamonds() -> None:
    texts = {
        "m.js": "import './l.js'; import './r.js'",
        "l.js": "import './base.js'",
        "r.js": "import './base.js'",
        "base.js": "",
        "unused.js": "import './nope.js'",
    }
    g = B.build_module_graph(texts, ["m.js"], all_paths=set(texts))
    assert "unused.js" not in g.edges
    assert g.cycles == () and g.missing == ()


def test_analyze_browser_project() -> None:
    texts = {
        "index.html": '<link rel="stylesheet" href="s.css"><script type="module" src="m.js"></script><img src="logo.png"><script src="https://cdn.example.com/p.js"></script><img src="gone.png">',
        "s.css": "a{background:url(font/f.woff2)}",
        "m.js": "import './util.js'",
        "util.js": "export {}",
    }
    report = B.analyze_browser_project("index.html", texts, all_paths=set(texts) | {"logo.png", "font/f.woff2"})
    assert report.missing == (("index.html", "gone.png"),)
    assert report.external_hosts == ("cdn.example.com",)
    assert report.module_graph.cycles == ()
    assert report.ok is False
    assert any("gone.png" in p for p in report.problems)
    texts["index.html"] = texts["index.html"].replace('<img src="gone.png">', "")
    report = B.analyze_browser_project("index.html", texts, all_paths=set(texts) | {"logo.png", "font/f.woff2"})
    assert report.ok and report.problems == ()


def test_analyze_flags_entry_missing_and_cycles_and_base() -> None:
    r = B.analyze_browser_project("index.html", {}, all_paths=set())
    assert not r.ok and any("index.html" in p for p in r.problems)
    texts = {"index.html": '<base href="/x/"><script type="module" src="a.js"></script>', "a.js": "import './b.js'", "b.js": "import './a.js'"}
    r = B.analyze_browser_project("index.html", texts, all_paths=set(texts))
    assert not r.ok
    assert any("cycle" in p for p in r.problems)
    assert any("<base>" in p for p in r.problems)
