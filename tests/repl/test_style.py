"""Contract tests for the REPL style foundation (REPL redesign spec 2.1-2.10).

The matrix renders every chrome component under each colour level, theme,
glyph set and width the spec names, and checks the invariants that make the
chrome safe to print: nothing wider than the terminal (by cell width), pure
ASCII under ASCII glyphs, no ESC byte without colour, readable contrast, and
one status-line vocabulary at every width.
"""

from __future__ import annotations

import ast
import itertools
from pathlib import Path
import random
import re
import unicodedata
from urllib.parse import urlsplit

import pytest

from sonder_runtime.interfaces.repl import style as S

pytestmark = pytest.mark.unit

COLORS = ("none", "16", "256", "truecolor")
THEMES = ("dark", "light", "unknown")
GLYPHS = ("unicode", "ascii")
WIDTHS = (30, 40, 50, 60, 80, 110)
BACKGROUNDS = {"dark": ((0x1E, 0x1E, 0x1E), (0, 0, 0)), "light": ((255, 255, 255),)}


class _Stream:
    def __init__(self, tty=True, encoding="utf-8"):
        self._tty = tty
        self.encoding = encoding

    def isatty(self):
        return self._tty


def _caps(color, theme, glyphs, plain=False):
    return S.Caps(color=color, theme=theme, glyphs=glyphs, plain=plain,
                  motion=color != "none" and not plain)


BANNERS = {
    "live": S.BannerState(persona="coder", model="sonder:latest", tier="code",
                          mode="manual", endpoint="http://127.0.0.1:11435", live=True),
    "down": S.BannerState(persona="coder", model="qwen2.5-coder:7b-instruct-q4_K_M",
                          tier="code", mode="acceptEdits", live=False, notices=3),
    "loud": S.BannerState(persona="researcher", model="sonder:latest", tier="general",
                          mode="auto", live=False, behind=12, restart_required=True,
                          elevated=True, elevated_reason="admin session for selfmod deploy",
                          strict=True, notices=1, mode_cycle_key=True),
    "header": S.BannerState(persona="coder", model="sonder:latest", tier="code",
                            mode="manual", live=True, version="0.9.0.dev0",
                            cwd="~/code/engine/renderer/pipeline-cache"),
}
ANSWER = (
    "## Plan\n\n"
    "Warm the cache with `PrecompilePipelines()` **before the first draw**, then "
    "verify it with a capture so the stall is measured and not guessed.\n\n"
    "- Record every pipeline created in a session.\n"
    "- Replay the list at startup.\n"
    "1. Keep the work off the render thread.\n\n"
    "> Driver caches survive a restart.\n\n"
    "---\n\n"
    "```python\n"
    "cache.precompile()\n"
    "```\n"
)
STATUS = {
    "plain": S.StatusState(mode="manual", tier="code", model="sonder:latest",
                           ctx_used=64, ctx_limit=8192),
    "busy": S.StatusState(mode="acceptEdits", tier="code",
                          model="qwen2.5-coder:7b-instruct-q4_K_M", ctx_used=5100,
                          ctx_limit=32768, agents=2, lanes=1, project="alpha-site"),
    "elevated": S.StatusState(mode="manual", tier="code", model="sonder:latest",
                              ctx_used=64, ctx_limit=8192, agents=2, project="foo",
                              elevated=True, elevated_reason="dev bypass"),
}


def _render_all(c, width):
    """Every component at ``width``; yields (name, text)."""
    for key, st in BANNERS.items():
        yield "banner:%s" % key, S.banner(st, width, c)
        yield "about:%s" % key, "\n".join(S.about_lines(st, width, c))
    for key, st in STATUS.items():
        yield "status:%s" % key, S.status_line(st, width, c)
    yield "live", S.live_line(S.LiveState(phase="model call 1/2", elapsed_s=42,
                                          model="sonder:latest", tokens_in=2600,
                                          slow=True), width, c)
    yield "footer:ok", S.footer(S.FooterState(elapsed_ms=75700, model_calls=2,
                                              tokens_in=2600, tokens_out=43), width, c)
    yield "footer:fail", S.footer(S.FooterState(elapsed_ms=231, ok=False,
                                                hint="the model endpoint refused the connection; start ollama"),
                                  width, c)
    yield "notice", S.notice("refused", "/read /etc/shadow", "path is outside allowed roots",
                             "add a project folder to SONDER_FILE_ROOTS", width=width, c=c)
    yield "notice:long", S.notice("error", "x" * 90, "detail " * 30, None, width=width, c=c)
    yield "header", S.turn_header("answer", width, c)
    yield "header:error", S.turn_header("error", width, c)
    yield "tool:ok", "\n".join(S.tool_call("Read File src/render/pso_cache.cpp", True, 12, width, c))
    yield "tool:failed", "\n".join(S.tool_call(
        "Write File src/render/pipeline_state_object_cache_warmup.cpp", False, 1840, width, c))
    yield "markdown", "\n".join(S.markdown(ANSWER, width - 1, c=c))
    yield "rule", S.rule(width, c=c)
    yield "table", "\n".join(S.table(
        [("/model [tier|name]", "switch model or tier", ""),
         ("/run <cmd>", "run a command in the project sandbox with a timeout", "[runs]")],
        [(6, 20, "<"), (8, None, "<"), (0, 8, ">")], width, indent="  ", fill=True, c=c))
    yield "wrap", "\n".join(S.wrap(
        "RAII stands for Resource Acquisition Is Initialization, a technique where "
        "resources are acquired when created and released when destroyed. See "
        "https://en.cppreference.com/w/cpp/language/raii_resource_acquisition_is_initialization",
        width - 1, indent="  ", hanging="    ", c=c))


MATRIX = list(itertools.product(COLORS, THEMES, GLYPHS, WIDTHS))


@pytest.mark.parametrize("color,theme,glyphs,width", MATRIX)
def test_matrix_invariants(color, theme, glyphs, width):
    c = _caps(color, theme, glyphs)
    for name, text in _render_all(c, width):
        for line in text.split("\n"):
            assert S.cell_width(line) <= width - 1, (name, width, line)
            assert line == line.rstrip(" "), (name, "trailing space", line)
        if glyphs == "ascii":
            plain = S.strip_ansi(text)
            assert all(ord(ch) < 128 for ch in plain), (name, plain)
        if color == "none":
            assert "\x1b" not in text, (name, text)


@pytest.mark.parametrize("width", WIDTHS)
def test_plain_live_line_is_words_only(width):
    c = _caps("none", "unknown", "ascii", plain=True)
    line = S.live_line(S.LiveState(phase="routing", elapsed_s=30), width, c)
    assert line == "working (30s)"
    assert "\r" not in line


# ---------------------------------------------------------------------------
# Contrast (WCAG 2.x relative luminance)
# ---------------------------------------------------------------------------

def _linear(channel):
    value = channel / 255.0
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def _luminance(rgb):
    r, g, b = (_linear(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _xterm256(index):
    if index >= 232:
        v = 8 + 10 * (index - 232)
        return (v, v, v)
    index -= 16
    levels = (0, 95, 135, 175, 215, 255)
    return (levels[index // 36], levels[(index // 6) % 6], levels[index % 6])


@pytest.mark.parametrize("theme", ("dark", "light"))
@pytest.mark.parametrize("role", sorted(S._TRUE))
def test_token_contrast_at_least_4_5(theme, role):
    index = 0 if theme == "dark" else 1
    for background in BACKGROUNDS[theme]:
        true_rgb = S._TRUE[role][index]
        cell_rgb = _xterm256(S._C256[role][index])
        assert _contrast(true_rgb, background) >= 4.5, (role, theme, "truecolor")
        assert _contrast(cell_rgb, background) >= 4.5, (role, theme, "256")


def test_palette_escapes_follow_theme_and_level():
    # The accent is Iris, the app's blue-violet, at every colour level.
    assert S.s("x", "accent", c=_caps("truecolor", "dark", "unicode")).startswith("\x1b[38;2;182;176;250m")
    assert S.s("x", "accent", c=_caps("truecolor", "light", "unicode")).startswith("\x1b[38;2;77;69;181m")
    assert S.s("x", "accent", c=_caps("256", "dark", "unicode")).startswith("\x1b[38;5;147m")
    assert S.s("x", "accent", c=_caps("256", "light", "unicode")).startswith("\x1b[38;5;62m")
    # Unknown theme falls back to the ANSI-16 roles the terminal theme adapts.
    assert S.s("x", "accent", c=_caps("truecolor", "unknown", "unicode")).startswith("\x1b[94m")
    assert S.s("x", "accent", c=_caps("16", "dark", "unicode")).startswith("\x1b[94m")
    assert S.s("x", "info", c=_caps("16", "dark", "unicode")).startswith("\x1b[36m")
    assert S.s("x", "accent", c=_caps("none", "dark", "unicode")) == "x"


def test_truecolor_values_are_the_apps_text_tones():
    """One palette for the terminal and the app: ``app/lib/theme.dart``."""
    theme = Path(__file__).resolve().parents[2] / "app" / "lib" / "theme.dart"
    if not theme.exists():
        pytest.skip("the app is not in this checkout")
    source = theme.read_text(encoding="utf-8")
    token_of = {"muted": "muted", "accent": "accentText", "info": "info",
                "success": "ok", "warning": "warn", "danger": "danger"}
    assert sorted(token_of) == sorted(S._TRUE)
    for index, name in enumerate(("dark", "light")):
        block = re.search(r"static const %s = SonderTokens\((.*?)\n  \);" % name, source, re.S)
        assert block, name
        tokens = dict(re.findall(r"(\w+): Color\(0xFF([0-9A-Fa-f]{6})\)", block.group(1)))
        for role, token in token_of.items():
            value = tokens[token]
            rgb = tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
            assert S._TRUE[role][index] == rgb, (role, name, token, "#" + value)


def test_accent_is_not_the_old_teal_and_roles_stay_distinct():
    """Iris sits in the blue-violet range; no two roles share a colour."""
    for index in (0, 1):
        r, g, b = S._TRUE["accent"][index]
        assert b > r > g, (index, (r, g, b))
        cells = [S._C256[role][index] for role in sorted(S._C256)]
        assert len(set(cells)) == len(cells), cells
        values = [S._TRUE[role][index] for role in sorted(S._TRUE)]
        assert len(set(values)) == len(values), values
    colours = {role: S._SGR16[role] for role in ("accent", "info", "success", "warning", "danger")}
    assert len(set(colours.values())) == len(colours), colours


def test_nested_styles_restore_outer_role():
    c = _caps("16", "unknown", "unicode")
    inner = S.s("mode", "warning", c=c)
    outer = S.s("a %s b" % inner, "muted", c=c)
    assert outer == "\x1b[2ma \x1b[33mmode\x1b[0m\x1b[2m b\x1b[0m"


# ---------------------------------------------------------------------------
# safe_text
# ---------------------------------------------------------------------------

_BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")


def _assert_inert(text):
    for ch in text:
        code = ord(ch)
        if ch in "\n\t":
            continue
        assert code >= 0x20 and not (0x7F <= code <= 0x9F), repr(ch)
        assert ch not in _BIDI, repr(ch)
        assert unicodedata.category(ch) not in ("Cc", "Cs", "Zl", "Zp"), repr(ch)


def test_safe_text_escapes_terminal_controls():
    hostile = "ok\x1b]52;c;ZXZpbA==\x07\x1b[2J\x9b31m\u202eevil\u2066\r\nnext\tcol\x00"
    out = S.safe_text(hostile)
    _assert_inert(out)
    assert "\\x1b]52;c;ZXZpbA==\\x07" in out
    assert "\\u202e" in out and "\\x9b" in out and "\\x0d\n" in out
    assert out.endswith("\tcol\\x00")


def test_safe_text_keeps_ordinary_unicode():
    text = "caf\u00e9 \u4e2d\u6587 \U0001f468\u200d\U0001f4bb e\u0301 \u0645\u0631\u062d\u0628\u0627"
    assert S.safe_text(text) == text


def test_safe_text_fuzz():
    rng = random.Random(0x50DE5)
    pool = [chr(i) for i in range(0, 0x250)] + sorted(_BIDI) + [
        "\u2028", "\u2029", "\ufeff", "\u200b", "\ud800", "\U000e0001"]
    for _ in range(400):
        sample = "".join(rng.choice(pool) for _ in range(rng.randint(0, 120)))
        _assert_inert(S.safe_text(sample))
    for _ in range(200):
        sample = "".join(chr(rng.randint(0, 0x10FFFF)) for _ in range(40))
        _assert_inert(S.safe_text(sample))


def test_notice_sanitizes_every_field():
    c = _caps("16", "unknown", "unicode")
    text = S.notice("error", "bad\x1b[31m", "detail\x07", "hint\u202e", width=80, c=c)
    visible = S.strip_ansi(text)
    assert "\\x1b[31m" in visible and "\\x07" in visible and "\\u202e" in visible
    _assert_inert(visible)


# ---------------------------------------------------------------------------
# Status line
# ---------------------------------------------------------------------------

def _fields(line, c):
    return [f for f in S.strip_ansi(line).split(" %s " % S.g("sep", c))]


@pytest.mark.parametrize("glyphs", GLYPHS)
@pytest.mark.parametrize("key", sorted(STATUS))
def test_status_vocabulary_identical_across_widths(key, glyphs):
    c = _caps("none", "unknown", glyphs)
    state = STATUS[key]
    full = _fields(S.status_line(state, 400, c), c)
    ellipsis = S.g("ellipsis", c)
    for width in (20,) + WIDTHS + (200,):
        line = S.status_line(state, width, c)
        assert S.cell_width(line) <= width - 1
        fields = _fields(line, c)
        for fld in fields:
            assert len(fld) > 1, (width, line)  # never a bare single letter
            if fld in full:
                continue
            # The only permitted variants: model shortened, elevation reason dropped.
            if fld.endswith(ellipsis):
                assert state.model.startswith(fld[: -len(ellipsis)]), (width, fld)
            else:
                assert any(f.startswith(fld) for f in full), (width, fld, full)
        assert any(f.startswith(state.mode) for f in fields), (width, line)


def test_status_line_width_variants():
    c = _caps("none", "unknown", "unicode")
    st = STATUS["elevated"]
    assert S.status_line(st, 110, c) == (
        "code · sonder:latest · manual ELEVATED (dev bypass) · ctx 64/8.2k · 2 agents · proj foo")
    assert "proj" not in S.status_line(st, 70, c)
    at50 = S.status_line(st, 50, c)
    assert "agents" not in at50 and "…" in at50
    assert S.status_line(st, 30, c) == "code · manual ELEVATED"
    assert S.status_line(STATUS["plain"], 30, c) == "code · manual · ctx 64/8.2k"


def test_status_line_same_before_and_after_a_turn():
    c = _caps("none", "unknown", "unicode")
    before = S.status_line(S.StatusState(model="sonder:latest", ctx_used=0, ctx_limit=8192), 110, c)
    after = S.status_line(S.StatusState(model="sonder:latest", ctx_used=64, ctx_limit=8192), 110, c)
    assert _fields(before, c)[:3] == _fields(after, c)[:3]
    assert before.replace("ctx 0/", "ctx 64/") == after


def test_about_names_the_terminal_and_how_to_get_the_app_palette():
    state = S.BannerState(model="m")

    def row(c):
        lines = [S.strip_ansi(line) for line in S.about_lines(state, 200, c)]
        return [line.split(None, 1)[1] for line in lines if line.strip().startswith("terminal")]

    assert row(_caps("none", "unknown", "unicode")) == ["no colour"]
    assert row(_caps("none", "unknown", "ascii")) == ["no colour | ASCII glyphs"]
    assert row(_caps("16", "unknown", "unicode")) == ["16 colours"]
    assert row(_caps("truecolor", "dark", "unicode")) == ["24-bit colour · dark theme · app palette"]
    assert row(_caps("256", "light", "unicode")) == ["256 colours · light theme · app palette"]
    # The case that needs explaining: colour to spare, background unknown.
    assert row(_caps("truecolor", "unknown", "unicode")) == [
        "24-bit colour · theme unknown, so the terminal's own 16 colours"
        " · SONDER_THEME=dark or light uses the app palette"]


# ---------------------------------------------------------------------------
# Banner and /about
# ---------------------------------------------------------------------------

def test_banner_default_is_two_lines_and_has_no_rule():
    c = _caps("none", "unknown", "unicode")
    text = S.banner(BANNERS["live"], 80, c)
    assert text.split("\n") == [
        "◈ sonder · coder · sonder:latest (code) · manual · http://127.0.0.1:11435",
        "  /help commands · /mode to switch · /about details · Ctrl-D quits",
    ]
    assert "─" not in text and "installed" not in text


def test_banner_header_names_version_and_working_directory():
    c = _caps("none", "unknown", "unicode")
    state = S.BannerState(persona="coder", model="sonder:latest", tier="code", live=True,
                          version="0.9.0.dev0", cwd="~/code/engine")
    assert S.banner(state, 100, c).split("\n") == [
        "◈ sonder 0.9.0.dev0 · coder · sonder:latest (code) · manual · http://127.0.0.1:11435",
        "  cwd ~/code/engine",
        "  /help commands · /mode to switch · /about details · Ctrl-D quits",
    ]
    # A narrow terminal gives up the scheme, then the version, before the
    # persona, tier or model; the directory keeps its end.
    narrow = S.banner(state, 76, c).split("\n")
    assert narrow[0] == "◈ sonder · coder · sonder:latest (code) · manual · 127.0.0.1:11435"
    deep = S.BannerState(model="m", live=True, cwd="/srv/projects/engine/renderer/pipeline-cache")
    line = S.banner(deep, 30, c).split("\n")[1]
    assert line == "  cwd …enderer/pipeline-cache" and S.cell_width(line) == 29
    about = S.about_lines(state, 80, c)
    assert about[1].split() == ["version", "0.9.0.dev0"]
    assert about[2].split() == ["cwd", "~/code/engine"]


def test_banner_mockup_at_80_with_notices():
    c = _caps("none", "unknown", "unicode")
    state = S.BannerState(persona="coder", model="sonder:latest", tier="code",
                          live=True, notices=3)
    lines = S.banner(state, 80, c).split("\n")
    assert len(lines) <= 3
    assert lines[2] == "  ! 3 startup notices · /logs"


@pytest.mark.parametrize("width", WIDTHS)
def test_shift_tab_hint_only_when_key_works(width):
    c = _caps("none", "unknown", "unicode")
    assert "Shift+Tab" not in S.banner(BANNERS["live"], width, c)
    state = S.BannerState(model="sonder:latest", live=True, mode_cycle_key=True)
    if width >= 40:
        assert "Shift+Tab mode" in S.banner(state, width, c)


def test_update_lines_only_when_actionable():
    c = _caps("none", "unknown", "unicode")
    quiet = S.BannerState.from_source({"state": "ahead", "behind": 0}, model="m", live=True)
    assert "behind" not in S.banner(quiet, 110, c)
    assert "/update" not in S.banner(quiet, 110, c)
    loud = S.banner(BANNERS["loud"], 110, c)
    assert "! 12 commits behind · /update" in loud
    assert "! restart required · /restart" in loud
    assert "! ELEVATED · admin session for selfmod deploy" in loud
    assert "! strict · pinned to the sonder alias" in loud


def test_banner_endpoint_coloured_by_liveness():
    c = _caps("16", "unknown", "unicode")
    live = S.banner(BANNERS["live"], 110, c).split("\n")[0]
    down = S.banner(BANNERS["down"], 110, c).split("\n")[0]
    assert "\x1b[32mhttp://127.0.0.1:11435" in live
    assert "\x1b[33m127.0.0.1:11435 not listening" in down


def test_banner_is_one_design_across_platform_caps():
    """The same state renders the same words whatever the terminal supports."""
    words = {S.strip_ansi(S.banner(BANNERS["live"], 80, _caps(col, th, "unicode")))
             for col in COLORS for th in THEMES}
    assert len(words) == 1


def test_banner_ascii_glyphs():
    c = _caps("none", "unknown", "ascii")
    first = S.banner(BANNERS["live"], 80, c).split("\n")[0]
    assert first == "# sonder | coder | sonder:latest (code) | manual | http://127.0.0.1:11435"


def test_about_lines_carry_provenance():
    state = S.BannerState.from_source(
        {"installed_commit": "49b6dee3a502abcdef", "installed_commit_time": "2026-09-25T09:26:31+00:00",
         "running_commit": "49b6dee3a502", "newest_commit": "6b31a39c4a53ffff",
         "newest_commit_time": "2026-09-24T21:31:40+00:00", "state": "ahead", "behind": 0},
        persona="coder", model="sonder:latest", project="default", session_id="s-1",
        mode_blurb="ask before anything that is not a read")
    text = "\n".join(S.about_lines(state, 80, _caps("none", "unknown", "unicode")))
    for needle in ("installed     49b6dee3a502 @ 2026-09-25T09:26:31+00:00",
                   "running       49b6dee3a502", "newest known  6b31a39c4a53",
                   "update        ahead · behind 0 · /updatecheck · /update",
                   "session       s-1", "ask before anything"):
        assert needle in text


# ---------------------------------------------------------------------------
# Notices, footer, header
# ---------------------------------------------------------------------------

def test_notice_mockup():
    c = _caps("none", "unknown", "unicode")
    assert S.notice("refused", "/read /etc/shadow", "path is outside allowed roots",
                    "add a project folder to SONDER_FILE_ROOTS", width=80, c=c) == (
        "⊘ refused  /read /etc/shadow\n"
        "  path is outside allowed roots\n"
        "  hint: add a project folder to SONDER_FILE_ROOTS")


@pytest.mark.parametrize("kind,word", [("error", "x error"), ("refused", "x refused"),
                                       ("warn", "! warn"), ("skipped", "- skipped"),
                                       ("unknown", "? unknown"), ("info", "* note")])
def test_notice_kinds_have_words(kind, word):
    c = _caps("none", "unknown", "ascii")
    assert S.notice(kind, "t", width=40, c=c).startswith(word)


def test_footer_forms():
    c = _caps("none", "unknown", "unicode")
    assert S.footer(S.FooterState(elapsed_ms=75700, model_calls=2, tokens_in=2600,
                                  tokens_out=43), 80, c) == (
        "  done 75.7s · 2 model calls · 2.6k→43 tok · rate: /pass /fail")
    assert S.footer(S.FooterState(elapsed_ms=231, ok=False, hint="start ollama"), 80, c) == (
        "  failed after 231ms · hint: start ollama")
    assert S.footer(S.FooterState(elapsed_ms=1200, rate="short"), 80, c) == "  done 1.2s · /pass /fail"


def test_turn_header_is_a_speaker_label_with_no_rule():
    c = _caps("none", "unknown", "unicode")
    assert S.turn_header("answer", 80, c) == "◈ Sonder"
    assert S.turn_header("", 200, c) == "◈ Sonder"
    assert S.turn_header("error", 40, c) == "✗ error"
    assert S.turn_header("review", 80, c) == "◈ review"
    assert S.turn_header("answer", 80, _caps("none", "unknown", "ascii")) == "# Sonder"
    painted = S.turn_header("answer", 80, _caps("16", "unknown", "unicode"))
    assert painted == "\x1b[94;1m◈ Sonder\x1b[0m"
    assert S.turn_header("error", 80, _caps("16", "unknown", "unicode")) == "\x1b[31;1m✗ error\x1b[0m"


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------

def test_tool_call_is_a_call_line_and_a_result_line():
    c = _caps("none", "unknown", "unicode")
    assert S.tool_call("Read File src/a.py", True, 12, 80, c) == [
        "  ▸ Read File src/a.py",
        "    └ ✓ ok · 12ms",
    ]
    assert S.tool_call("Write File src/a.py", False, 1840, 80, c) == [
        "  ▸ Write File src/a.py",
        "    └ ✗ failed · 1.8s",
    ]
    # No timing, no separator; an empty title still names a tool.
    assert S.tool_call("", True, None, 80, c) == ["  ▸ tool", "    └ ✓ ok"]
    assert S.tool_call("Read File src/a.py", False, 5, 80, _caps("none", "unknown", "ascii")) == [
        "  - Read File src/a.py",
        "    +- x failed | 5ms",
    ]


def test_tool_call_status_never_relies_on_colour():
    c = _caps("16", "unknown", "unicode")
    call, result = S.tool_call("Read File src/a.py", False, 12, 80, c)
    assert "\x1b[31;1m✗ failed\x1b[0m" in result
    assert S.strip_ansi(result) == "    └ ✗ failed · 12ms"
    ok = S.tool_call("Read File src/a.py", True, 12, 80, c)[1]
    assert "\x1b[32m✓ ok\x1b[0m" in ok


def test_tool_call_title_is_sanitised_and_fits():
    c = _caps("none", "unknown", "unicode")
    call, result = S.tool_call("Read\x1b[2J File\n" + "x" * 200, True, 3, 40, c)
    assert "\x1b" not in call and "\n" not in call
    assert S.cell_width(call) <= 39 and call.endswith("…")
    assert S.cell_width(result) <= 39


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

def test_markdown_without_colour_is_exactly_wrap():
    for c in (_caps("none", "unknown", "unicode"), _caps("none", "dark", "ascii"),
              _caps("256", "dark", "unicode", plain=True)):
        for width in WIDTHS:
            assert S.markdown(ANSWER, width - 1, c=c) == S.wrap(ANSWER, width - 1, c=c)
            assert S.markdown(ANSWER, width - 1, indent="  ", c=c) == S.wrap(
                ANSWER, width - 1, indent="  ", c=c)


def test_markdown_draws_structure_and_drops_only_style_markers():
    c = _caps("256", "dark", "unicode")
    lines = [S.strip_ansi(line) for line in S.markdown(ANSWER, 60, c=c)]
    assert lines == [
        "Plan",
        "",
        "Warm the cache with PrecompilePipelines() before the first",
        "draw, then verify it with a capture so the stall is measured",
        "and not guessed.",
        "",
        "• Record every pipeline created in a session.",
        "• Replay the list at startup.",
        "1. Keep the work off the render thread.",
        "",
        "│ Driver caches survive a restart.",
        "",
        "─" * 60,
        "",
        "── python " + "─" * 50,
        "cache.precompile()",
        "─" * 60,
        "",
    ]
    # Every word of the answer is still there, in order.
    words = " ".join(lines).split()
    for word in ("PrecompilePipelines()", "before", "first", "cache.precompile()"):
        assert word in words


def test_markdown_styles_are_closed_on_every_line():
    c = _caps("16", "unknown", "unicode")
    text = "Use **a bold phrase that is long enough to wrap onto the next line** here."
    lines = S.markdown(text, 30, c=c)
    assert len(lines) > 1
    for line in lines:
        # Each painted word carries its own reset, so no line leaves a
        # style open for the next one.
        assert line.count("\x1b[1m") == line.count("\x1b[0m"), line
    assert S.markdown("a **b c** d", 60, c=c) == ["a \x1b[1mb\x1b[0m \x1b[1mc\x1b[0m d"]
    assert S.markdown("run `sonder bench`", 60, c=c) == ["run \x1b[36msonder\x1b[0m \x1b[36mbench\x1b[0m"]
    assert S.markdown("# Title", 60, c=c) == ["\x1b[94;1mTitle\x1b[0m"]
    assert S.markdown("### Deeper", 60, c=c) == ["\x1b[1mDeeper\x1b[0m"]
    # A quote is marked by a quiet bar; its text keeps the reading colour.
    assert S.markdown("> quoted words", 60, c=c) == ["\x1b[2m│\x1b[0m quoted words"]


def test_markdown_code_spans_close_on_the_same_number_of_backticks():
    c = _caps("16", "unknown", "unicode")
    info = "\x1b[36m{}\x1b[0m"

    def md(text):
        return S.markdown(text, 80, c=c)

    # One and two backticks; the marker run is never drawn.
    assert md("`code`") == [info.format("code")]
    assert md("``code``") == [info.format("code")]
    assert md("a ``code`` b") == ["a " + info.format("code") + " b"]
    # A span may hold shorter runs of backticks, verbatim.
    assert md("`` ` ``") == [info.format("`")]
    assert md("``a`b``") == [info.format("a`b")]
    assert md("x ``` `` ```") == ["x " + info.format("``")]
    # One space is stripped from each side when both are there.
    assert md("`` `x` ``") == [info.format("`x`")]
    # A run with no closer of its own length is plain text.
    assert md("``a`") == ["``a`"]
    assert md("`a``") == ["`a``"]
    # Bold and code still sit side by side.
    assert md("**b** ``c`d``") == ["\x1b[1mb\x1b[0m " + info.format("c`d")]


def test_markdown_inline_stays_linear_on_pathological_lines():
    import time

    c = _caps("16", "unknown", "unicode")
    n = 20000
    lines = [
        "`" * n,
        "`a" * n,
        "`` `" * (n // 4),
        "".join("`" * k + "x" for k in range(1, 200)) * 5,
        "**a*" * n,
        "`a` **b** " * (n // 10),
    ]
    for text in lines:
        start = time.perf_counter()
        S.markdown(text, 80, c=c)
        assert time.perf_counter() - start < 2.0, text[:20]


def test_markdown_never_recolours_or_rewraps_code_and_tables():
    c = _caps("truecolor", "dark", "unicode")
    code = "x" * 120
    text = "```\n%s\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n    indented **stays**" % code
    lines = S.markdown(text, 40, c=c)
    assert code in lines
    assert "| a | b |" in lines and "| 1 | 2 |" in lines
    assert "    indented **stays**" in lines
    # An unfinished block (an answer cut short) still closes nothing early.
    cut = S.markdown("```sh\nls **x**", 40, c=c)
    assert cut[1] == "ls **x**"


def test_markdown_ascii_glyphs_and_list_hang():
    c = _caps("16", "unknown", "ascii")
    lines = [S.strip_ansi(line) for line in S.markdown(
        "- a list item that is long enough to wrap around the edge\n> quoted", 30, c=c)]
    assert lines[0].startswith("- a list item")
    assert all(line.startswith("  ") for line in lines[1:-1])
    assert lines[-1] == "| quoted"
    assert all(ord(ch) < 128 for line in lines for ch in line)


def test_sgr_is_the_opening_escape_of_a_role_and_empty_without_colour():
    dark = S.Caps(color="truecolor", theme="dark")
    assert S.sgr("muted", c=dark) == "\x1b[38;2;158;154;146m"
    assert S.sgr("accent", "strong", c=dark) == "\x1b[38;2;182;176;250;1m"
    # What it opens is what ``s`` paints with.
    assert S.s("x", "accent", "strong", c=dark) == S.sgr("accent", "strong", c=dark) + "x\x1b[0m"
    assert S.sgr("muted", c=S.Caps(color="none")) == ""
    assert S.sgr(c=dark) == ""
    with pytest.raises(ValueError):
        S.sgr("no-such-role", c=dark)


def test_layout_glyphs_stay_out_of_the_tables_the_app_mirrors():
    """status_vocab.dart mirrors _UNICODE_GLYPHS/_ASCII_GLYPHS token for token."""
    for name in ("result", "bullet", "quote"):
        assert name not in S._UNICODE_GLYPHS and name not in S._ASCII_GLYPHS
        assert S.GLYPHS["unicode"][name] and S.GLYPHS["ascii"][name].isascii()
    assert set(S.GLYPHS["unicode"]) == set(S.GLYPHS["ascii"])


# ---------------------------------------------------------------------------
# wrap / table / cols
# ---------------------------------------------------------------------------

def test_wrap_never_splits_words_that_fit():
    text = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
    for width in range(12, 60):
        lines = S.wrap(text, width)
        assert " ".join(" ".join(lines).split()) == text
        assert all(S.cell_width(line) <= width for line in lines)


def test_wrap_hanging_indent_and_long_tokens():
    lines = S.wrap("see https://example.com/" + "a" * 60 + " now", 30, indent="- ", hanging="  ")
    assert lines[0].startswith("- ") and all(line.startswith("  ") for line in lines[1:])
    assert all(S.cell_width(line) <= 30 for line in lines)
    wrapped = "".join(line[2:] for line in lines).replace(" ", "")
    assert wrapped.startswith("see")
    parsed = urlsplit(wrapped.removeprefix("see"))
    assert parsed.scheme == "https"
    assert parsed.hostname == "example.com"
    assert parsed.path == "/" + "a" * 60 + "now"


def test_wrap_leaves_code_tables_and_indented_lines():
    long_code = "x = " + "1 + " * 30 + "1"
    text = "```\n%s\n```\n    indented %s\n| a | b |\nshort prose" % (long_code, "y" * 80)
    lines = S.wrap(text, 30)
    assert long_code in lines and "| a | b |" in lines
    assert any(line.startswith("    indented") and len(line) > 30 for line in lines)


def test_wrap_keeps_spacing_of_lines_that_fit_and_list_indent():
    text = "  domain/      rules\n  - a list item that is long enough to need wrapping here"
    lines = S.wrap(text, 30)
    assert lines[0] == "  domain/      rules"
    assert lines[1].startswith("  - a list") and all(l.startswith("  ") for l in lines[1:])
    assert all(S.cell_width(l) <= 30 for l in lines)


def test_wrap_is_ansi_and_cell_aware():
    c = _caps("16", "unknown", "unicode")
    text = " ".join(S.s(w, "accent", c=c) for w in ["\u4e2d\u6587\u5b57"] * 10)
    for line in S.wrap(text, 14, c=c):
        assert S.cell_width(line) <= 14


def _stream_through(text, width, rng):
    wrapper = S.StreamWrap(width)
    out, pos = [], 0
    while pos < len(text):
        step = rng.randint(1, 12)
        out.append(wrapper.feed(text[pos:pos + step]))
        pos += step
    out.append(wrapper.flush())
    return "".join(out)


def test_stream_wrap_matches_wrap_for_any_chunking():
    """A streamed answer wraps exactly like the finished answer would.

    The REPL forwards live model deltas through StreamWrap; before it, a
    streamed answer relied on the terminal's hard wrap and split words.
    """
    words = ("a the RAII C++ constructor destructor cleanup, automatically. "
             "中文字 **bold** `code` - 1. | "
             "https://example.com/" + "p" * 70).split()
    # Lines that stay undecided at the line start (could still become a
    # fence or a table row) or that wrap() classifies by their whole text.
    odd = ("``", "~", "~~", " `", "`", "   ``", "  ~~", "   ", "    ```",
           "\t```", "    ~~~ x", "| one pipe only", "|a|b|", "  | x |", "``x", "~a")
    rng = random.Random(20261128)
    for _ in range(600):
        lines = []
        for _ in range(rng.randint(1, 6)):
            body = " ".join(rng.choice(words) for _ in range(rng.randint(0, 30)))
            roll = rng.random()
            if roll < 0.1:
                lines.append("")
            elif roll < 0.2:
                lines.append("  - " + body)
            elif roll < 0.3:
                lines.extend(["```py", "x = " + body, rng.choice(odd),
                              "    " + body, "```"])
            elif roll < 0.35:
                lines.append("| a | b | " + body)
            elif roll < 0.5:
                lines.append(rng.choice(odd) + rng.choice(("", " " + body)))
            else:
                lines.append(body)
        text = "\n".join(lines)
        width = rng.choice((19, 29, 49, 59, 79))
        got = [line.rstrip() for line in _stream_through(text, width, rng).split("\n")]
        assert got == [line.rstrip() for line in S.wrap(text, width)], (width, text)


def _stream_all(text, width, step=3):
    wrapper = S.StreamWrap(width)
    out = [wrapper.feed(text[pos:pos + step]) for pos in range(0, len(text), step)]
    out.append(wrapper.flush())
    return "".join(out).split("\n")


@pytest.mark.parametrize("text, width, expected", [
    # A line that fits keeps its runs of spaces, as wrap() does.
    ("aa  bb", 10, ["aa  bb"]),
    # A run that would not fit but a single space would is written as one
    # space (wrap() collapses it): "aa  bb" + "  cc" is 10 > 9.
    ("aa  bb  cc  dd", 9, ["aa  bb cc", "dd"]),
    # The gap at a break is dropped and, once the logical line has wrapped,
    # every later run is one space -- as wrap() joins an overflowing line.
    ("alpha  beta  gamma  delta  eps", 14, ["alpha  beta", "gamma delta", "eps"]),
    ("aa   bb   cc   dd   ee   ff", 12, ["aa   bb   cc", "dd ee ff"]),
    # The documented limit: runs already written on the first physical line
    # are not taken back, so a break can fall one word earlier than wrap()'s
    # ("aa bb cc dd" fits 11 cells, "aa  bb  cc  dd" does not).
    ("aa  bb  cc  dd", 11, ["aa  bb  cc", "dd"]),
])
def test_stream_wrap_multi_space_contract(text, width, expected):
    for step in (1, 2, 3, 5, len(text)):
        assert _stream_all(text, width, step) == expected, step


def test_stream_wrap_multi_space_text_never_overflows_and_keeps_every_word():
    """Over random multi-space text: width holds, words stay in order, wrapped lines are single-spaced."""
    words = ("a the RAII C++ constructor destructor cleanup, automatically. "
             "中文字 **bold** `code` - 1.").split()
    rng = random.Random(20261129)
    for _ in range(400):
        gaps = (" ", "  ", "   ", "     ")
        body = "".join(rng.choice(words) + rng.choice(gaps)
                       for _ in range(rng.randint(1, 40))).rstrip()
        width = rng.choice((19, 29, 49))
        whole = None
        for step in (1, 4, 11, len(body)):
            got = _stream_all(body, width, step)
            whole = got if whole is None else whole
            assert got == whole, (width, step, body)  # chunking never matters
        assert all(S.cell_width(line) <= width for line in whole), (width, body)
        assert " ".join(" ".join(whole).split()) == " ".join(body.split())
        if len(whole) > 1:
            # Only the first physical line may keep a run of spaces.
            assert all("  " not in line for line in whole[1:]), (width, body)


def test_stream_wrap_matches_wrap_for_single_spaced_text_that_overflows():
    """With single spaces nothing is collapsed, so the two agree exactly."""
    text = " ".join(["alpha", "beta", "gamma", "delta", "epsilon"] * 6)
    for width in (11, 17, 23, 40):
        assert _stream_all(text, width, 2) == S.wrap(text, width)


def _feed_in_blocks(head, filler, size, tail=""):
    import time

    started = time.perf_counter()
    wrapper = S.StreamWrap(80)
    wrapper.feed(head)
    for _ in range(size // 1000):
        wrapper.feed(filler * 1000)
    wrapper.feed(tail)
    wrapper.flush()
    return time.perf_counter() - started


@pytest.mark.parametrize("head, filler, tail", [
    ("|", "a", ""),         # a row waiting for its second "|"
    ("`", " ", ""),         # a fence that never completes
    ("~~", " ", ""),
    ("a", " ", "b"),        # plain prose: a very long run of spaces between words
    ("   ", " ", "x y"),    # an indent that never ends before the first word
])
def test_stream_wrap_long_runs_are_linear(head, filler, tail):
    """A long undecided line start or space run must not be rescanned per character.

    The quadratic versions took 8-16 s at 200K characters; linear is about a
    quarter of a second.  Both guards are loose on purpose: an absolute bound
    far above a slow CI machine, and the growth from N to 4N (about 4 when
    linear, about 16 when quadratic) with a floor so a tiny N is not noise.
    """
    small = _feed_in_blocks(head, filler, 100_000, tail)
    large = _feed_in_blocks(head, filler, 400_000, tail)
    assert large < 4.0, (head, large)
    assert large < max(small, 0.05) * 9, (head, small, large)


def test_stream_wrap_interrupt_keeps_a_held_fence_start_undecided():
    """Pausing for a prompt while "``" is held must not turn it into prose."""
    wrapper = S.StreamWrap(30)
    out = [wrapper.feed("intro\n``")]
    assert wrapper.interrupt() == ""  # nothing forced, nothing written
    out.append(wrapper.feed("`py\nx  =  1\n```\nafter  it"))
    out.append(wrapper.flush())
    assert "".join(out).split("\n") == ["intro", "```py", "x  =  1", "```", "after  it"]
    # A held table start is not forced either.
    wrapper = S.StreamWrap(30)
    wrapper.feed("| a")
    assert wrapper.interrupt() == ""
    assert wrapper.feed(" | b |\n") + wrapper.flush() == "| a | b |\n"


def test_stream_wrap_interrupt_in_prose_releases_the_word_and_never_opens_a_fence():
    wrapper = S.StreamWrap(20)
    shown = wrapper.feed("see the mid")
    shown += wrapper.interrupt()
    assert shown == "see the mid"
    # The text after the pause is a continuation, not a line start: a
    # leading "``" is inline code, so the long line below still wraps.
    rest = wrapper.feed("``x`` " + "word " * 8 + "\nnext\n") + wrapper.flush()
    assert all(S.cell_width(line) <= 20 for line in rest.split("\n")), rest
    assert len(rest.split("\n")) > 3


def test_stream_wrap_holds_a_word_until_it_ends():
    wrapper = S.StreamWrap(12)
    assert wrapper.feed("hello wor") == "hello"
    assert wrapper.feed("ld again") == " world"
    assert wrapper.flush() == "\nagain"
    assert wrapper.feed(" and\n") == " and\n"


@pytest.mark.parametrize("text", [
    "before\n``\nafter", "a\n~\nb", "a\n `\nb", "a\n`\nb",
    "```\ncode\n``\n~\nmore\n```\nafter",
])
def test_stream_wrap_never_drops_a_line_that_could_have_been_a_fence(text):
    """A short backtick/tilde line is held at the line start; a newline must release it."""
    for step in (1, 2, 5, len(text)):
        wrapper = S.StreamWrap(30)
        out = "".join(wrapper.feed(text[pos:pos + step])
                      for pos in range(0, len(text), step)) + wrapper.flush()
        assert out.split("\n") == S.wrap(text, 30), (step, out)


def test_stream_wrap_streams_an_overlong_word_without_waiting_for_its_end():
    """A long URL or hash is written in full-width chunks as it arrives, as wrap() splits it."""
    wrapper = S.StreamWrap(30)
    assert wrapper.feed("y" * 30) == ""  # could still fit a fresh line whole
    out = wrapper.feed("y" * 470)
    assert out.split("\n") == ["y" * 30] * 16 + ["y" * 20]
    out += wrapper.feed(" z") + wrapper.flush()
    assert out.split("\n") == S.wrap("y" * 500 + " z", 30)
    after_text = S.StreamWrap(30)
    shown = after_text.feed("see " + "h" * 40)
    assert shown == "see\n" + "h" * 30 + "\n" + "h" * 10


def test_table_elides_flexible_column():
    c = _caps("none", "unknown", "unicode")
    lines = S.table([("a", "b" * 50, "[runs]")], [(1, 5, "<"), (1, None, "<"), (0, 8, ">")], 30, c=c)
    assert len(lines) == 1 and S.cell_width(lines[0]) == 29
    assert lines[0].startswith("a  bbb") and lines[0].endswith("b…  [runs]")


def test_cols_floor_and_no_cap():
    class NoTTY:
        def fileno(self):
            raise OSError

    assert S.cols(NoTTY(), env={"COLUMNS": "7"}) == 20
    assert S.cols(NoTTY(), env={"COLUMNS": "300"}) == 300


# ---------------------------------------------------------------------------
# Capability detection (spec 2.1)
# ---------------------------------------------------------------------------

def _detect(env, tty=True, encoding="utf-8", platform="posix", vt=None):
    return S.caps(env=env, stream=_Stream(tty, encoding), platform=platform, vt_enable=vt)


@pytest.mark.parametrize("env,tty,expected", [
    ({"TERM": "xterm-256color", "NO_COLOR": "1", "FORCE_COLOR": "1"}, True, "none"),
    ({"TERM": "dumb", "FORCE_COLOR": "1"}, False, "16"),
    ({"TERM": "xterm-256color", "CLICOLOR_FORCE": "1"}, False, "256"),
    ({"TERM": "dumb"}, True, "none"),
    ({"TERM": ""}, True, "none"),
    ({"TERM": "xterm-256color"}, False, "none"),
    ({"TERM": "xterm", "COLORTERM": "truecolor"}, True, "truecolor"),
    ({"TERM": "xterm-256color"}, True, "256"),
    ({"TERM": "xterm"}, True, "16"),
])
def test_color_detection_order(env, tty, expected):
    assert _detect(env, tty).color == expected


def test_windows_vt_failure_means_no_colour_and_ascii():
    got = _detect({"WT_SESSION": "1"}, platform="nt", vt=lambda: False)
    assert (got.color, got.glyphs, got.links) == ("none", "ascii", False)
    ok = _detect({"WT_SESSION": "1", "COLORTERM": "truecolor"}, platform="nt", vt=lambda: True)
    assert (ok.color, ok.glyphs, ok.links) == ("truecolor", "unicode", True)
    legacy = _detect({}, platform="nt", vt=lambda: True)
    assert legacy.glyphs == "ascii" and legacy.color == "16"
    raising = _detect({"WT_SESSION": "1"}, platform="nt", vt=lambda: 1 / 0)
    assert raising.color == "none"


def test_windows_terminal_is_truecolor_without_colorterm():
    wt = _detect({"WT_SESSION": "1"}, platform="nt", vt=lambda: True)
    assert wt.color == "truecolor"
    # Its background is still unknown, so the roles stay on its own 16
    # colours until the theme is named.
    assert wt.palette == "16"
    assert S.s("x", "accent", c=wt) == "\x1b[94mx\x1b[0m"
    themed = _detect({"WT_SESSION": "1", "SONDER_THEME": "dark"}, platform="nt", vt=lambda: True)
    assert themed.palette == "truecolor"
    assert S.s("x", "accent", c=themed) == "\x1b[38;2;182;176;250mx\x1b[0m"
    # NO_COLOR still wins, and elsewhere the variable alone proves nothing
    # (WSL passes it through to a different terminal stack).
    assert _detect({"WT_SESSION": "1", "NO_COLOR": "1"}, platform="nt", vt=lambda: True).color == "none"
    assert _detect({"TERM": "xterm", "WT_SESSION": "1"}).color == "16"


def test_theme_detection():
    assert _detect({"TERM": "xterm", "SONDER_THEME": "light"}).theme == "light"
    assert _detect({"TERM": "xterm", "COLORFGBG": "15;0"}).theme == "dark"
    assert _detect({"TERM": "xterm", "COLORFGBG": "0;15"}).theme == "light"
    assert _detect({"TERM": "xterm", "COLORFGBG": "0;default;7"}).theme == "light"
    assert _detect({"TERM": "xterm"}).theme == "unknown"
    assert _detect({"TERM": "xterm", "COLORTERM": "truecolor"}).palette == "16"


def test_glyph_and_plain_switches():
    assert _detect({"TERM": "xterm"}, encoding="ascii").glyphs == "ascii"
    assert _detect({"TERM": "xterm"}, encoding="cp1252").glyphs == "ascii"
    assert _detect({"TERM": "xterm", "SONDER_GLYPHS": "ascii"}).glyphs == "ascii"
    assert _detect({"TERM": "xterm", "SONDER_GLYPHS": "unicode"}, encoding="ascii").glyphs == "unicode"
    assert _detect({"TERM": "xterm", "LANG": "ja_JP.UTF-8"}).glyphs == "ascii"
    plain = _detect({"TERM": "xterm-256color", "SONDER_PLAIN": "1"})
    assert (plain.plain, plain.motion, plain.glyphs, plain.color) == (True, False, "ascii", "256")
    dumb = _detect({"TERM": "dumb"})
    assert (dumb.plain, dumb.motion, dumb.glyphs, dumb.color) == (True, False, "ascii", "none")
    no_color = _detect({"TERM": "xterm", "NO_COLOR": "1"})
    assert no_color.glyphs == "unicode" and not no_color.motion


def test_links_allow_list():
    assert _detect({"TERM": "xterm", "VTE_VERSION": "7000"}).links
    assert _detect({"TERM": "xterm-kitty"}).links
    assert _detect({"TERM": "xterm", "TERM_PROGRAM": "vscode"}).links
    assert not _detect({"TERM": "xterm"}).links
    assert not _detect({"TERM": "xterm", "VTE_VERSION": "7000", "NO_COLOR": "1"}).links


def test_caps_cache_and_injection_do_not_mix():
    S.reset_caps()
    try:
        pinned = S.set_caps(_caps("none", "unknown", "ascii"))
        assert S.caps() is pinned
        _detect({"TERM": "xterm-256color"})
        assert S.caps() is pinned
        assert S.g("mark") == "#"
    finally:
        S.reset_caps()


def test_link_is_inert_without_caps_and_rejects_control_urls():
    on = S.Caps(color="16", links=True)
    assert S.link("x", "http://a", on) == "\x1b]8;;http://a\x1b\\x\x1b]8;;\x1b\\"
    assert S.link("x", "http://a\x07", on) == "x"
    assert S.link("x", "http://a", S.Caps()) == "x"


def test_style_module_imports_only_stdlib():
    source = Path(S.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("sonder_runtime")
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("sonder_runtime") for a in node.names)
    assert not re.search(r"\bthreading\b|\bprint\(", source)


# --- review follow-ups ------------------------------------------------------

_LINKS = S.Caps(color="truecolor", theme="dark", glyphs="unicode", links=True)


def test_truncate_inside_hyperlink_closes_it():
    text = S.link("abcdefgh", "http://x", _LINKS) + "tail"
    cut = S.truncate(text, 4, _LINKS)
    assert S.cell_width(cut) == 4
    assert cut.endswith("\x1b]8;;\x1b\\" + "…")


@pytest.mark.parametrize("bad", ["\x9b", "\x9d", "\x07", "‮", "​"])
def test_link_rejects_c1_and_format_chars_in_url(bad):
    assert S.link("x", "http://a%sb" % bad, _LINKS) == "x"


def test_joiners_are_zero_width():
    assert S.cell_width("a‌b‍c") == 3


@pytest.mark.parametrize("width", (40, 50))
def test_dead_endpoint_outlives_model_name(width):
    st = S.BannerState(persona="coder", model="sonder:latest", live=False)
    first = S.strip_ansi(S.banner(st, width, _LINKS)).split("\n")[0]
    assert "not listening" in first
    assert S.cell_width(first) <= width - 1


@pytest.mark.parametrize("width", (30, 40, 80))
def test_notice_preformatted_detail_still_fits(width):
    detail = "plain words\n    " + "x" * 120 + "\n\tindented\n| a | b | " + "y" * 90
    text = S.notice("error", "boom", detail, width=width, c=S.Caps())
    lines = text.split("\n")
    assert all(S.cell_width(line) <= width - 1 for line in lines)
    assert all(line.startswith("  ") for line in lines[1:])
    assert "\t" not in text
