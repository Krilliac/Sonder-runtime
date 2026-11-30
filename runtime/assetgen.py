"""Deterministic, stdlib-only procedural assets for arbitrary user requests.

The generator deliberately emits simple, documented formats that every language
surface in this repository can consume without package installation: PNG, PPM,
SVG, animated GIF, AVI video, HTML, Markdown, CSV, DOCX, XLSX, PPTX, MIDI, captions,
EDL timelines, PCM WAV, Wavefront OBJ/MTL, textured morphing multi-clip binary glTF,
and JSON. Packs are useful
for branding, UI, documents, data prototypes, media, games, and other greenfield
work. Output stays under the sonder-runtime workspace.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import random
import re
import struct
import wave
import zlib
from pathlib import Path

import sonder_runtime.adapters.artifact_grounding as artifact_grounding
from sonder_runtime.adapters.filesystem.file_ops import _reject_network_path
from sonder_runtime.domain.security.redaction import redact_text
import media_assets
import model_assets
import ooxml_assets


DIMENSIONS = {"2d", "2.5d", "3d"}
THEMES = {
    "ember": ((16, 20, 28), (223, 74, 52), (255, 179, 71), (83, 35, 48)),
    "verdant": ((12, 24, 24), (54, 166, 111), (176, 232, 138), (39, 77, 68)),
    "arcane": ((17, 15, 35), (116, 91, 218), (87, 218, 207), (49, 38, 91)),
    "frost": ((13, 24, 38), (69, 147, 203), (194, 235, 255), (39, 73, 103)),
}

_BRIEF_HEX = re.compile(r"#([0-9a-fA-F]{6})\b")


def palette_from_brief(brief: str, fallback):
    """Build the 4-colour working palette from explicit #RRGGBB codes in the brief."""
    seen = []
    for match in _BRIEF_HEX.finditer(brief or ""):
        value = match.group(1)
        rgb = (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
        if rgb not in seen:
            seen.append(rgb)
    if not seen:
        return fallback
    chosen = seen[:4]
    while len(chosen) < 4:
        chosen.append(fallback[len(chosen)])
    return tuple(chosen)
ARTIFACT_KINDS = {
    "icon", "background", "tileset", "sprite_sheet", "texture", "preview",
    "vector", "diagram", "palette", "document", "data", "web",
    "docx", "spreadsheet", "presentation", "animation", "video", "sound", "music",
    "midi", "captions", "timeline", "model", "rigged_model", "scene",
}
OWNED_FILENAMES = {
    "animation.gif", "background.png", "brief.md", "captions.srt", "captions.vtt",
    "data.csv", "data.json", "diagram.svg",
    "document.docx",
    "hit.wav", "icon.png", "manifest.json", "materials.mtl", "models.obj",
    "palette.json", "pickup.wav", "preview.avi", "preview.html", "preview.ppm", "request.json",
    "presentation.pptx",
    "rigged.glb", "scene.json", "score.mid", "sprites.png", "texture.png", "theme.wav",
    "tiles.png", "timeline.edl", "vector.svg", "workbook.xlsx",
}
# What each requested kind must actually have put on disk.
#
# `verify_pack` used to ask artifact_grounding to enforce
# `required_kinds = manifest["kinds"]`, and artifact_grounding answered it by
# testing membership in `manifest["kinds"]` -- the same list. The check
# compared a value with itself and could not fail. `manifest["kinds"]` is the
# REQUESTED kinds, copied from the parsed request, so a kind whose writer
# silently produced nothing still passed: hashes covered the files that were
# there and nothing covered the ones that were not.
#
# This map is the independent evidence the check was missing. It must stay in
# step with the writers in `generate_artifacts`; the paired test asserts it
# covers every kind in ARTIFACT_KINDS and names only OWNED_FILENAMES.
KIND_ARTIFACTS = {
    "icon": ("icon.png",),
    "background": ("background.png",),
    "tileset": ("tiles.png",),
    "sprite_sheet": ("sprites.png",),
    "texture": ("texture.png",),
    "preview": ("preview.ppm",),
    "vector": ("vector.svg",),
    "diagram": ("diagram.svg",),
    "palette": ("palette.json",),
    "document": ("brief.md",),
    "data": ("data.csv", "data.json"),
    "web": ("preview.html",),
    "docx": ("document.docx",),
    "spreadsheet": ("workbook.xlsx",),
    "presentation": ("presentation.pptx",),
    "animation": ("animation.gif",),
    "video": ("preview.avi",),
    "sound": ("hit.wav", "pickup.wav"),
    "music": ("score.mid", "theme.wav"),
    "midi": ("score.mid",),
    "captions": ("captions.srt", "captions.vtt"),
    "timeline": ("animation.gif", "preview.avi", "timeline.edl"),
    "model": ("materials.mtl", "models.obj", "rigged.glb", "texture.png"),
    "rigged_model": ("rigged.glb", "texture.png"),
    "scene": ("scene.json",),
}
MAX_NAME = 48
MAX_IMAGE_SIDE = 512
GENERATOR_ID = "sonder-artifact-forge-stdlib"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


artifact_grounding.register_asset_workspace(lambda: workspace_root())


class AssetWorkspaceError(ValueError):
    """The asset workspace cannot be established safely (tools report it as ERROR)."""


def _checkout_root() -> str:
    return os.path.abspath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _inside_checkout(path: str) -> bool:
    """True inside this checkout, or inside any ancestor carrying Sonder markers.

    A plain git repository elsewhere does not count: the marker test of
    ``under_source_checkout`` only runs when no explicit source root is given.
    """
    from sonder_runtime.adapters import creation_workspace

    resolved = Path(path).resolve(strict=False)
    here = Path(_checkout_root()).resolve(strict=False)
    if resolved == here or here in resolved.parents:
        return True
    return creation_workspace.under_source_checkout(resolved)


def _is_link(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda value: False)
    return bool(
        path.is_symlink()
        or is_junction(str(path))
        or artifact_grounding._is_reparse_point(path)
    )


def _link_component(path: str) -> str | None:
    """First link, junction or reparse point in ``path``, checked before resolving.

    The anchor is the user's home: links at or above it (a home moved behind a
    junction, a OneDrive placeholder, Silverblue's /home) are the user's own
    arrangement and are tolerated; every component below it, and the leaf, is
    checked. Outside home the anchor is the drive or filesystem root, and only
    a link directly under it (macOS /tmp, /var) is tolerated; the leaf is
    always checked.
    """
    current = os.path.abspath(path)
    home = os.path.abspath(os.path.expanduser("~"))
    try:
        under_home = (
            not home.startswith("~")
            and os.path.commonpath([os.path.normcase(home), os.path.normcase(current)])
            == os.path.normcase(home)
        )
    except ValueError:
        under_home = False
    if under_home:
        start, tolerate_first = home, False
    else:
        drive, rest = os.path.splitdrive(current)
        start, tolerate_first = drive + os.sep, True
    parts = [piece for piece in os.path.relpath(current, start).split(os.sep) if piece and piece != "."]
    candidate = start
    for index, part in enumerate(parts):
        candidate = os.path.join(candidate, part)
        if tolerate_first and index == 0 and index != len(parts) - 1:
            continue
        if _is_link(Path(candidate)):
            return candidate
    return None


def _check_root(candidate: str, label: str) -> str:
    """Absolute, link-free below the anchor, outside any checkout; creates nothing."""
    if not os.path.isabs(candidate):
        raise AssetWorkspaceError("%s must be an absolute path: %s" % (label, candidate))
    candidate = os.path.abspath(candidate)
    link = _link_component(candidate)
    if link:
        raise AssetWorkspaceError("%s uses a link, junction or reparse point: %s" % (label, link))
    if _inside_checkout(candidate):
        raise AssetWorkspaceError("%s cannot be inside a Sonder source checkout: %s" % (label, candidate))
    return candidate


def _default_workspace() -> str:
    """App-owned default: <Sonder workspaces root>/assetgen; nothing is created."""
    from sonder_runtime.platform import paths

    base = paths.default_workspace_root()
    if base is None:
        raise AssetWorkspaceError(
            "no user home is known to hold the asset workspace; "
            "set SONDER_DEFAULT_WORKSPACE_ROOT or SONDER_ASSET_WORKSPACE"
        )
    label = "default asset workspace"
    base_text = _check_root(str(base), label)
    return _check_root(os.path.join(base_text, "assetgen"), label)


def workspace_root() -> str:
    r"""Root that generated asset packs must stay inside.

    Defaults to ``<Sonder workspaces root>/assetgen``
    (``%USERPROFILE%/Sonder/workspaces/assetgen`` on Windows,
    ``~/Sonder/workspaces/assetgen`` elsewhere), created on first use; never
    inside the runtime checkout. It fails closed when no user home is known,
    or when the default root is relative, a link, or inside a checkout.
    SONDER_ASSET_WORKSPACE overrides it. A set override must be an existing
    absolute directory, with no component below the user home (or below the
    drive root) that is a symlink, junction or reparse point, outside this checkout and any Sonder source checkout (a
    plain git repository elsewhere is fine). An invalid override raises
    AssetWorkspaceError naming the variable; it never falls back to the
    default, so a typo cannot silently move or widen where packs are written.
    """
    override = os.environ.get("SONDER_ASSET_WORKSPACE", "").strip()
    if override:
        label = "SONDER_ASSET_WORKSPACE"
        candidate = _check_root(os.path.expanduser(override), label)
        if not os.path.isdir(candidate):
            raise AssetWorkspaceError("%s is not an existing directory: %s" % (label, override))
        return candidate
    default = _default_workspace()
    try:
        os.makedirs(default, exist_ok=True)
    except OSError as exc:
        raise AssetWorkspaceError(
            "cannot create the default asset workspace %s: %s" % (default, exc)
        ) from exc
    return default


def default_asset_root() -> str:
    return os.path.join(workspace_root(), "artifacts", "generated")


def _safe_slug(value: str, label: str = "name") -> str:
    slug = (value or "").strip().lower().replace(" ", "-")
    if not _SLUG.fullmatch(slug):
        raise ValueError(
            "%s must match %s and be at most %d characters" %
            (label, _SLUG.pattern, MAX_NAME)
        )
    return slug


def _inside_workspace(path: str) -> bool:
    root = os.path.realpath(workspace_root())
    try:
        return os.path.commonpath([root, os.path.realpath(path)]) == root
    except ValueError:
        return False


def _inside_asset_root(path: str) -> bool:
    root = os.path.realpath(default_asset_root())
    try:
        return os.path.commonpath([root, os.path.realpath(path)]) == root
    except ValueError:
        return False


def resolve_pack_dir(name: str, output_dir: str = "") -> str:
    """Pack directory for ``name``; always inside default_asset_root().

    A relative ``output_dir`` is resolved against workspace_root(), as before,
    but it must land inside the asset root (``artifacts/generated``): the
    generator removes and rewrites fixed file names such as ``manifest.json``,
    so it may not be pointed at arbitrary project directories.
    """
    slug = _safe_slug(name)
    if output_dir:
        output_dir = _reject_network_path(output_dir)
    base = output_dir.strip() if output_dir else default_asset_root()
    if not os.path.isabs(base):
        base = os.path.join(workspace_root(), base)
    base = os.path.abspath(base)
    if not _inside_workspace(base):
        raise ValueError("asset output must stay inside workspace: %r" % output_dir)
    if not _inside_asset_root(base):
        raise ValueError(
            "asset output must stay inside the asset root (artifacts/generated): %r"
            % output_dir
        )
    target = os.path.abspath(os.path.join(base, slug))
    if not _inside_workspace(target) or not _inside_asset_root(target):
        raise ValueError("unsafe asset pack path")
    return target


def _is_generated_pack(root: str) -> bool:
    """True when ``root`` holds a manifest.json written by this generator."""
    manifest = os.path.join(root, "manifest.json")
    if os.path.islink(manifest) or not os.path.isfile(manifest):
        return False
    try:
        with open(manifest, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("generator") == GENERATOR_ID


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload)) + kind + payload +
        struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def write_png(path: str, width: int, height: int, rgba: bytes) -> None:
    width = max(1, min(int(width), MAX_IMAGE_SIDE))
    height = max(1, min(int(height), MAX_IMAGE_SIDE))
    expected = width * height * 4
    if len(rgba) != expected:
        raise ValueError("RGBA buffer is %d bytes; expected %d" % (len(rgba), expected))
    stride = width * 4
    rows = b"".join(
        b"\x00" + rgba[y * stride:(y + 1) * stride]
        for y in range(height)
    )
    payload = (
        b"\x89PNG\r\n\x1a\n" +
        _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) +
        _chunk(b"IDAT", zlib.compress(rows, 9)) +
        _chunk(b"IEND", b"")
    )
    with open(path, "wb") as handle:
        handle.write(payload)


class Canvas:
    def __init__(self, width: int, height: int, color=(0, 0, 0, 255)):
        self.width = max(1, min(int(width), MAX_IMAGE_SIDE))
        self.height = max(1, min(int(height), MAX_IMAGE_SIDE))
        self.pixels = bytearray(bytes(color) * (self.width * self.height))

    def pixel(self, x: int, y: int, color) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            index = (y * self.width + x) * 4
            self.pixels[index:index + 4] = bytes(color)

    def rect(self, x: int, y: int, width: int, height: int, color) -> None:
        for py in range(max(0, y), min(self.height, y + height)):
            for px in range(max(0, x), min(self.width, x + width)):
                self.pixel(px, py, color)

    def circle(self, cx: int, cy: int, radius: int, color) -> None:
        rr = radius * radius
        for y in range(cy - radius, cy + radius + 1):
            for x in range(cx - radius, cx + radius + 1):
                if (x - cx) ** 2 + (y - cy) ** 2 <= rr:
                    self.pixel(x, y, color)

    def diamond(self, cx: int, cy: int, rx: int, ry: int, color) -> None:
        for y in range(cy - ry, cy + ry + 1):
            span = int(rx * (1.0 - abs(y - cy) / float(max(1, ry))))
            for x in range(cx - span, cx + span + 1):
                self.pixel(x, y, color)

    def line(self, x0: int, y0: int, x1: int, y1: int, color) -> None:
        dx, sx = abs(x1 - x0), 1 if x0 < x1 else -1
        dy, sy = -abs(y1 - y0), 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            self.pixel(x0, y0, color)
            if x0 == x1 and y0 == y1:
                break
            twice = 2 * err
            if twice >= dy:
                err += dy
                x0 += sx
            if twice <= dx:
                err += dx
                y0 += sy

    def save_png(self, path: str) -> None:
        write_png(path, self.width, self.height, bytes(self.pixels))

    def save_ppm(self, path: str) -> None:
        with open(path, "wb") as handle:
            header = "P6\n%d %d\n255\n" % (self.width, self.height)
            handle.write(header.encode("ascii"))
            rgb = bytearray()
            for index in range(0, len(self.pixels), 4):
                rgb.extend(self.pixels[index:index + 3])
            handle.write(rgb)


def _rgba(rgb, alpha=255):
    return tuple(rgb) + (alpha,)


def _shade(rgb, amount):
    return tuple(max(0, min(255, int(value + amount))) for value in rgb)


def _background(path: str, palette, seed: int) -> None:
    rng = random.Random(seed)
    canvas = Canvas(256, 144)
    base, accent, bright, _ = palette
    for y in range(canvas.height):
        blend = y / float(canvas.height - 1)
        color = tuple(int(base[i] * (1 - blend) + accent[i] * blend * 0.35) for i in range(3))
        canvas.rect(0, y, canvas.width, 1, _rgba(color))
    for _ in range(55):
        x, y = rng.randrange(canvas.width), rng.randrange(4, 92)
        canvas.circle(x, y, rng.choice((1, 1, 2)), _rgba(bright, rng.randrange(120, 256)))
    canvas.save_png(path)


def _tiles(path: str, palette, seed: int, dimension: str) -> None:
    rng = random.Random(seed)
    canvas = Canvas(128, 32, _rgba(palette[0]))
    _, accent, bright, earth = palette
    for tile in range(4):
        ox = tile * 32
        base = _shade(earth if tile % 2 == 0 else accent, tile * 6 - 8)
        if dimension == "2.5d":
            canvas.diamond(ox + 16, 13, 15, 9, _rgba(base))
            canvas.diamond(ox + 16, 11, 14, 8, _rgba(_shade(base, 18)))
        else:
            canvas.rect(ox + 1, 1, 30, 30, _rgba(base))
            canvas.rect(ox + 2, 2, 28, 2, _rgba(_shade(base, 22)))
        for _ in range(18):
            x, y = ox + rng.randrange(4, 28), rng.randrange(5, 27)
            canvas.pixel(x, y, _rgba(bright if rng.random() < 0.15 else _shade(base, 12)))
    canvas.save_png(path)


def _sprites(path: str, palette, seed: int) -> None:
    rng = random.Random(seed)
    canvas = Canvas(128, 32, (0, 0, 0, 0))
    base, accent, bright, earth = palette
    for frame in range(4):
        ox = frame * 32
        bob = frame % 2
        canvas.circle(ox + 16, 8 + bob, 5, _rgba(bright))
        canvas.rect(ox + 10, 13 + bob, 12, 11, _rgba(accent))
        canvas.rect(ox + 8, 14 + bob, 3, 9, _rgba(_shade(accent, -18)))
        canvas.rect(ox + 22, 14 + bob, 3, 9, _rgba(_shade(accent, -18)))
        canvas.rect(ox + 11 + frame % 2, 24 + bob, 4, 6, _rgba(earth))
        canvas.rect(ox + 18 - frame % 2, 24 + bob, 4, 6, _rgba(earth))
        canvas.pixel(ox + 14, 7 + bob, _rgba(base))
        canvas.pixel(ox + 18, 7 + bob, _rgba(base))
        canvas.pixel(ox + rng.choice((12, 20)), 17 + bob, _rgba(bright))
    canvas.save_png(path)


def _texture(path: str, palette, seed: int) -> None:
    rng = random.Random(seed)
    canvas = Canvas(64, 64)
    base, accent, bright, earth = palette
    for y in range(64):
        for x in range(64):
            checker = ((x // 8) + (y // 8)) % 2
            source = accent if checker else earth
            jitter = rng.randrange(-10, 11)
            canvas.pixel(x, y, _rgba(_shade(source, jitter)))
    for x in range(0, 64, 8):
        canvas.line(x, 0, x, 63, _rgba(_shade(bright, -55)))
    for y in range(0, 64, 8):
        canvas.line(0, y, 63, y, _rgba(_shade(base, 15)))
    canvas.save_png(path)


def _icon(path: str, palette, seed: int) -> None:
    rng = random.Random(seed)
    canvas = Canvas(128, 128, _rgba(palette[0]))
    _, accent, bright, earth = palette
    canvas.circle(64, 64, 48, _rgba(earth))
    canvas.circle(64, 64, 43, _rgba(accent))
    points = [(64, 24), (75, 50), (104, 52), (82, 71), (89, 101),
              (64, 84), (39, 101), (46, 71), (24, 52), (53, 50)]
    for index in range(len(points)):
        canvas.line(*points[index], *points[(index + 1) % len(points)], _rgba(bright))
    canvas.circle(64, 64, 13, _rgba(bright))
    for _ in range(24):
        canvas.pixel(rng.randrange(22, 106), rng.randrange(22, 106), _rgba(_shade(bright, -35)))
    canvas.save_png(path)


def _preview(path: str, palette, dimension: str) -> None:
    canvas = Canvas(160, 90, _rgba(palette[0]))
    _, accent, bright, earth = palette
    horizon = 46
    canvas.rect(0, horizon, 160, 44, _rgba(earth))
    if dimension == "2d":
        for x in range(0, 160, 16):
            canvas.rect(x + 1, 58 + (x // 16 % 2) * 4, 14, 14, _rgba(accent))
        canvas.circle(80, 44, 8, _rgba(bright))
    elif dimension == "2.5d":
        for row in range(5):
            for col in range(7):
                canvas.diamond(38 + col * 14 + row * 7, 41 + row * 8, 8, 4,
                               _rgba(_shade(accent, (row + col) % 3 * 8)))
        canvas.circle(82, 34, 6, _rgba(bright))
    else:
        canvas.line(25, 78, 80, 18, _rgba(bright))
        canvas.line(135, 78, 80, 18, _rgba(bright))
        canvas.line(25, 78, 135, 78, _rgba(bright))
        canvas.line(53, 48, 107, 48, _rgba(accent))
        canvas.line(53, 48, 80, 78, _rgba(accent))
        canvas.line(107, 48, 80, 78, _rgba(accent))
    canvas.save_ppm(path)


def _hex(rgb) -> str:
    return "#%02x%02x%02x" % tuple(rgb)


def _write_vector(path: str, palette, brief: str) -> None:
    base, accent, bright, earth = palette
    title = html.escape(brief[:96], quote=True)
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" role="img" aria-label="%s">
  <rect width="512" height="512" rx="96" fill="%s"/>
  <circle cx="256" cy="256" r="178" fill="%s" stroke="%s" stroke-width="18"/>
  <path d="M256 92 302 207 426 214 330 292 360 414 256 346 152 414 182 292 86 214 210 207Z" fill="%s"/>
  <circle cx="256" cy="256" r="50" fill="%s"/>
  <title>%s</title>
</svg>
""" % (title, _hex(base), _hex(earth), _hex(accent), _hex(bright), _hex(accent), title)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(svg)


def _write_diagram(path: str, palette, brief: str) -> None:
    base, accent, bright, earth = palette
    title = html.escape(brief[:96], quote=True)
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540" role="img" aria-label="%s">
  <defs><marker id="arrow" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto"><path d="M0,0 L0,6 L9,3 z" fill="%s"/></marker></defs>
  <rect width="960" height="540" rx="28" fill="%s"/>
  <text x="48" y="70" fill="%s" font-family="Segoe UI, sans-serif" font-size="30">%s</text>
  <g font-family="Segoe UI, sans-serif" font-size="22" text-anchor="middle">
    <rect x="70" y="210" width="180" height="96" rx="20" fill="%s"/><text x="160" y="267" fill="white">Input</text>
    <rect x="390" y="120" width="180" height="96" rx="20" fill="%s"/><text x="480" y="177" fill="white">Create</text>
    <rect x="390" y="330" width="180" height="96" rx="20" fill="%s"/><text x="480" y="387" fill="white">Verify</text>
    <rect x="710" y="210" width="180" height="96" rx="20" fill="%s"/><text x="800" y="267" fill="white">Deliver</text>
  </g>
  <g stroke="%s" stroke-width="8" fill="none" marker-end="url(#arrow)"><path d="M250 242 C320 242 320 168 390 168"/><path d="M250 274 C320 274 320 378 390 378"/><path d="M570 168 C650 168 640 242 710 242"/><path d="M570 378 C650 378 640 274 710 274"/></g>
</svg>
""" % (
        title, _hex(bright), _hex(base), _hex(bright), title,
        _hex(accent), _hex(earth), _hex(accent), _hex(earth), _hex(bright),
    )
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(svg)


def _write_palette(path: str, palette, theme: str) -> None:
    names = ("canvas", "accent", "highlight", "surface")
    payload = {
        "schema": 1,
        "theme": theme,
        "colors": [
            {"name": name, "hex": _hex(rgb), "rgb": list(rgb)}
            for name, rgb in zip(names, palette)
        ],
    }
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def _write_document(path: str, brief: str, dimension: str, theme: str, kinds) -> None:
    text = """# Generated artifact brief

## Request

%s

## Direction

- Theme: `%s`
- Spatial treatment: `%s`
- Deliverables: %s

## Provenance

Generated locally by Sonder's deterministic standard-library artifact forge.
No downloaded or third-party assets are included. See `manifest.json` for hashes.
""" % (brief.strip(), theme, dimension, ", ".join(sorted(kinds)))
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_data(root: str, seed: int, brief: str) -> None:
    rng = random.Random(seed)
    rows = []
    value = 42.0
    for index in range(24):
        value = max(0.0, value + rng.uniform(-5.0, 7.5))
        rows.append({"index": index + 1, "value": round(value, 3), "group": "ABC"[index % 3]})
    payload = {"schema": 1, "brief": brief, "rows": rows}
    with open(os.path.join(root, "data.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    with open(os.path.join(root, "data.csv"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("index,value,group\n")
        for row in rows:
            handle.write("%d,%.3f,%s\n" % (row["index"], row["value"], row["group"]))


def _write_web_preview(path: str, palette, brief: str) -> None:
    base, accent, bright, earth = palette
    title = html.escape(brief[:120], quote=True)
    document = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>
:root{--canvas:%s;--accent:%s;--highlight:%s;--surface:%s}*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(circle at 20%% 0%%,var(--surface),var(--canvas) 58%%);color:#fff;font:16px/1.5 system-ui,sans-serif}
main{width:min(900px,92vw);padding:56px;border:1px solid color-mix(in srgb,var(--highlight),transparent 65%%);border-radius:28px;background:color-mix(in srgb,var(--canvas),transparent 12%%);box-shadow:0 30px 90px #0008}
.eyebrow{color:var(--highlight);letter-spacing:.16em;text-transform:uppercase}h1{font-size:clamp(2.4rem,8vw,5.4rem);line-height:.92;margin:.3em 0}.button{display:inline-block;margin-top:22px;padding:13px 20px;border-radius:999px;background:var(--accent);font-weight:700}.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:42px}.grid div{height:86px;border-radius:16px;background:linear-gradient(135deg,var(--surface),var(--accent))}@media(max-width:600px){main{padding:30px}.grid{grid-template-columns:1fr}}
</style><body><main><div class="eyebrow">Sonder concept</div><h1>%s</h1><p>A self-contained, dependency-free web mockup generated directly from the request.</p><span class="button">Explore concept</span><div class="grid"><div></div><div></div><div></div></div></main></body></html>
""" % (title, _hex(base), _hex(accent), _hex(bright), _hex(earth), title)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(document)


def write_wav(path: str, frequency: float, duration: float, seed: int,
              waveform: str = "sine") -> None:
    rate = 22050
    duration = max(0.05, min(float(duration), 3.0))
    frames = int(rate * duration)
    rng = random.Random(seed)
    data = bytearray()
    for index in range(frames):
        t = index / float(rate)
        attack = min(1.0, index / float(max(1, int(rate * 0.02))))
        release = min(1.0, (frames - index) / float(max(1, int(rate * 0.08))))
        envelope = attack * release
        if waveform == "noise":
            sample = rng.uniform(-1.0, 1.0) * math.exp(-8.0 * t / duration)
        elif waveform == "square":
            sample = 1.0 if math.sin(2 * math.pi * frequency * t) >= 0 else -1.0
        else:
            sample = math.sin(2 * math.pi * frequency * t)
            sample += 0.28 * math.sin(2 * math.pi * frequency * 2.01 * t)
        value = int(max(-1.0, min(1.0, sample * envelope * 0.35)) * 32767)
        data.extend(struct.pack("<h", value))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes(data))


def _write_models(root: str, palette) -> None:
    _, accent, bright, _ = palette
    mtl = (
        "newmtl hero\nKd %.4f %.4f %.4f\nmap_Kd texture.png\n\n"
        "newmtl crystal\nKd %.4f %.4f %.4f\n" % (
            accent[0] / 255, accent[1] / 255, accent[2] / 255,
            bright[0] / 255, bright[1] / 255, bright[2] / 255,
        )
    )
    obj = """mtllib materials.mtl
o hero
usemtl hero
v -0.5 0.0 -0.5
v 0.5 0.0 -0.5
v 0.5 0.0 0.5
v -0.5 0.0 0.5
v -0.5 1.0 -0.5
v 0.5 1.0 -0.5
v 0.5 1.0 0.5
v -0.5 1.0 0.5
f 1 2 3 4
f 5 8 7 6
f 1 5 6 2
f 2 6 7 3
f 3 7 8 4
f 5 1 4 8
o crystal
usemtl crystal
v 1.5 0.0 0.0
v 2.0 0.5 0.0
v 1.5 1.4 0.0
v 1.0 0.5 0.0
v 1.5 0.5 0.5
v 1.5 0.5 -0.5
f 9 10 13
f 10 11 13
f 11 12 13
f 12 9 13
f 10 9 14
f 11 10 14
f 12 11 14
f 9 12 14
"""
    with open(os.path.join(root, "materials.mtl"), "w", encoding="utf-8") as handle:
        handle.write(mtl)
    with open(os.path.join(root, "models.obj"), "w", encoding="utf-8") as handle:
        handle.write(obj)


def _scene(dimension: str, theme: str, seed: int) -> dict:
    rng = random.Random(seed)
    grid = []
    for y in range(9):
        row = []
        for x in range(14):
            edge = x in (0, 13) or y in (0, 8)
            row.append(1 if edge else (2 if rng.random() < 0.12 else 0))
        grid.append(row)
    entities = [
        {"id": "player", "type": "hero", "position": [3, 3, 0], "hp": 100},
        {"id": "enemy-1", "type": "enemy", "position": [9, 5, 0], "hp": 35},
        {"id": "pickup-1", "type": "crystal", "position": [7, 2, 0], "value": 10},
    ]
    return {
        "schema": 1,
        "dimension": dimension,
        "theme": theme,
        "seed": seed,
        "tile_size": [32, 32 if dimension == "2d" else 16],
        "map": grid,
        "entities": entities,
        "camera": {"projection": "perspective" if dimension == "3d" else dimension},
    }


def _hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mentions_term(text: str, terms) -> bool:
    return any(
        re.search(
            r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(term),
            text,
        )
        for term in terms
    )


def infer_request(brief: str, kinds: str = "auto", dimension: str = "auto",
                  theme: str = "auto", seed: int | None = None) -> dict:
    """Turn a free-form artifact request into deterministic generator settings."""
    if isinstance(kinds, (list, tuple, set)):
        # Tool-calling models often send kinds as a JSON array.
        kinds = ", ".join(str(kind) for kind in kinds) or "auto"
    kinds = kinds or "auto"
    text = (brief or "").strip()
    lowered = text.lower()
    if not text:
        raise ValueError("brief is required")
    if theme == "auto":
        if _mentions_term(
            lowered, ("fire", "fiery", "ember", "hell", "lava", "warm", "red")
        ):
            theme = "ember"
        elif _mentions_term(
            lowered, ("forest", "nature", "leaf", "earth", "green")
        ):
            theme = "verdant"
        elif _mentions_term(
            lowered, ("ice", "frost", "snow", "water", "ocean", "blue")
        ):
            theme = "frost"
        else:
            theme = "arcane"
    if dimension == "auto":
        if any(word in lowered for word in (
            "3d", "mesh", "model", "sculpt", "glb", "gltf", "rigged", "armature",
            "morph", "blend shape", "blendshape", "humanoid", "biped",
        )):
            dimension = "3d"
        elif any(word in lowered for word in ("2.5d", "isometric", "iso ")):
            dimension = "2.5d"
        else:
            dimension = "2d"
    if kinds == "auto":
        selected = set()
        rules = {
            "icon": ("icon", "logo", "badge", "avatar", "emblem"),
            "background": ("background", "wallpaper", "backdrop", "skybox"),
            "tileset": ("tile", "map", "terrain", "floor"),
            "sprite_sheet": ("sprite", "character", "animation", "creature"),
            "animation": ("animated", "animation", "gif", "motion", "video"),
            "video": ("video", "movie", "avi", "trailer", "cinematic"),
            "texture": ("texture", "material", "surface", "skin"),
            "preview": ("preview", "mockup", "concept", "wireframe"),
            "vector": ("vector", "svg", "logo", "illustration", "emblem"),
            "diagram": ("diagram", "flowchart", "architecture", "infographic", "process"),
            "palette": ("palette", "colors", "colour", "brand", "theme", "style guide"),
            "document": ("document", "brief", "copy", "readme", "brochure", "content"),
            "docx": ("docx", "word document", "editable document", "report", "proposal", "brochure", "document"),
            "data": ("data", "dataset", "csv", "table", "chart", "sample records"),
            "spreadsheet": ("xlsx", "excel", "spreadsheet", "workbook"),
            "presentation": ("pptx", "powerpoint", "presentation", "slide deck", "slides"),
            "web": ("website", "web page", "landing page", "dashboard", "html", "web mockup"),
            "sound": ("sound", "sfx", "audio", "explosion", "laser", "voice"),
            "music": ("music", "song", "theme", "loop", "ambient"),
            "midi": ("midi", "score", "melody", "composition", "music", "song"),
            "captions": ("caption", "subtitle", "subrip", "srt", "webvtt", "vtt", "video"),
            "timeline": ("timeline", "edl", "edit decision", "video edit", "storyboard", "video"),
            "model": ("3d", "mesh", "model", "object", "prop"),
            "rigged_model": (
                "rigged", "skeletal", "skinned", "armature", "bone", "bones",
                "animated model", "glb", "gltf", "morph", "blend shape", "blendshape",
                "skeletal animation", "animation clips", "humanoid", "biped",
                "3d character", "character model", "avatar model",
            ),
            "scene": ("scene", "level", "world", "layout", "map"),
        }
        for kind, words in rules.items():
            if any(word in lowered for word in words):
                selected.add(kind)
        if not selected:
            selected = set(ARTIFACT_KINDS)
    elif kinds.strip().lower() in ("all", "pack", "everything"):
        selected = set(ARTIFACT_KINDS)
    else:
        # Accept the format names the docstring advertises (Markdown, JSON/CSV,
        # HTML, SVG, ...) as synonyms for the internal kind tokens, so a caller
        # relying on the documented interface is not rejected.
        synonyms = {
            "markdown": "document", "md": "document", "text": "document",
            "json": "data", "csv": "data", "dataset": "data",
            "html": "web", "htm": "web", "mockup": "web",
            "svg": "vector",
            "png": "texture", "jpg": "texture", "jpeg": "texture",
            "image": "texture", "raster": "texture", "bitmap": "texture",
            "xlsx": "spreadsheet", "excel": "spreadsheet", "workbook": "spreadsheet",
            "pptx": "presentation", "slides": "presentation", "powerpoint": "presentation",
            "wav": "sound", "audio": "sound",
            "gif": "video", "mp4": "video", "movie": "video",
        }
        selected = {
            synonyms.get(part.strip().lower(), part.strip().lower())
            for part in kinds.split(",") if part.strip()
        }
        unknown = selected - ARTIFACT_KINDS
        if unknown:
            raise ValueError(
                "unknown artifact kinds: %s. Valid kinds: %s (or 'auto'/'all')."
                % (", ".join(sorted(unknown)), ", ".join(sorted(ARTIFACT_KINDS))))
    if seed is None:
        seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)
    return {
        "brief": text,
        "kinds": sorted(selected),
        "dimension": dimension,
        "theme": theme,
        "seed": int(seed),
    }


def generate_artifacts(name: str, brief: str, kinds: str = "auto",
                       dimension: str = "auto", theme: str = "auto",
                       seed: int | None = None, output_dir: str = "") -> dict:
    request = infer_request(brief, kinds, dimension, theme, seed)
    request["brief"] = redact_text(request["brief"])
    dimension = request["dimension"]
    theme = request["theme"]
    if dimension not in DIMENSIONS:
        raise ValueError("dimension must be one of: %s" % ", ".join(sorted(DIMENSIONS)))
    if theme not in THEMES:
        raise ValueError("theme must be one of: %s" % ", ".join(sorted(THEMES)))
    seed = max(-2147483648, min(int(request["seed"]), 2147483647))
    request["seed"] = seed
    root = resolve_pack_dir(name, output_dir)
    os.makedirs(root, exist_ok=True)
    existing = sorted(
        filename for filename in OWNED_FILENAMES
        if os.path.lexists(os.path.join(root, filename))
    )
    if existing and not _is_generated_pack(root):
        raise ValueError(
            "refusing to replace %s: %s is not a generated artifact pack "
            "(no manifest.json from %s); choose another name or remove those files"
            % (", ".join(existing[:5]), _safe_slug(name), GENERATOR_ID)
        )
    for filename in sorted(OWNED_FILENAMES):
        stale = os.path.join(root, filename)
        if os.path.isdir(stale) and not os.path.islink(stale):
            raise ValueError("generated file path is unexpectedly a directory: %s" % filename)
    for filename in sorted(OWNED_FILENAMES):
        stale = os.path.join(root, filename)
        if os.path.lexists(stale):
            os.remove(stale)
    palette = palette_from_brief(brief, THEMES[theme])
    selected = set(request["kinds"])
    title = _safe_slug(name).replace("-", " ").title()
    if "icon" in selected:
        _icon(os.path.join(root, "icon.png"), palette, seed)
    if "background" in selected:
        _background(os.path.join(root, "background.png"), palette, seed + 1)
    if "tileset" in selected:
        _tiles(os.path.join(root, "tiles.png"), palette, seed + 2, dimension)
    if "sprite_sheet" in selected:
        _sprites(os.path.join(root, "sprites.png"), palette, seed + 3)
    if "texture" in selected or "model" in selected or "rigged_model" in selected:
        _texture(os.path.join(root, "texture.png"), palette, seed + 4)
    if "preview" in selected:
        _preview(os.path.join(root, "preview.ppm"), palette, dimension)
    if "animation" in selected or "timeline" in selected:
        media_assets.write_gif(
            os.path.join(root, "animation.gif"), palette, seed + 10,
        )
    if "video" in selected or "timeline" in selected:
        media_assets.write_avi(
            os.path.join(root, "preview.avi"), palette, theme, seed + 12,
        )
    if "vector" in selected:
        _write_vector(os.path.join(root, "vector.svg"), palette, request["brief"])
    if "diagram" in selected:
        _write_diagram(os.path.join(root, "diagram.svg"), palette, request["brief"])
    if "palette" in selected:
        _write_palette(os.path.join(root, "palette.json"), palette, theme)
    if "document" in selected:
        _write_document(
            os.path.join(root, "brief.md"), request["brief"], dimension, theme, selected,
        )
    brief_accent = "%02x%02x%02x" % palette[0] if palette else None
    if "docx" in selected:
        ooxml_assets.write_docx(
            os.path.join(root, "document.docx"), title, request["brief"], theme,
            accent=brief_accent,
        )
    if "data" in selected:
        _write_data(root, seed + 8, request["brief"])
    if "spreadsheet" in selected:
        ooxml_assets.write_xlsx(
            os.path.join(root, "workbook.xlsx"),
            title,
            request["brief"],
            seed + 9,
            theme,
            accent=brief_accent,
        )
    if "presentation" in selected:
        ooxml_assets.write_pptx(
            os.path.join(root, "presentation.pptx"), title, request["brief"], theme,
            accent=brief_accent,
        )
    if "web" in selected:
        _write_web_preview(os.path.join(root, "preview.html"), palette, request["brief"])
    if "sound" in selected:
        write_wav(os.path.join(root, "pickup.wav"), 660.0, 0.18, seed + 5, "sine")
        write_wav(os.path.join(root, "hit.wav"), 120.0, 0.22, seed + 6, "noise")
    if "music" in selected:
        write_wav(os.path.join(root, "theme.wav"), 110.0, 1.4, seed + 7, "square")
    if "midi" in selected or "music" in selected:
        media_assets.write_midi(
            os.path.join(root, "score.mid"), title, theme, seed + 11,
        )
    if "captions" in selected:
        media_assets.write_srt(
            os.path.join(root, "captions.srt"), request["brief"],
        )
        media_assets.write_vtt(
            os.path.join(root, "captions.vtt"), request["brief"],
        )
    if "timeline" in selected:
        media_assets.write_edl(
            os.path.join(root, "timeline.edl"), title, request["brief"],
        )
    if "model" in selected:
        _write_models(root, palette)
    if "model" in selected or "rigged_model" in selected:
        model_assets.write_rigged_glb(
            os.path.join(root, "rigged.glb"),
            palette,
            theme,
            seed + 13,
            title,
            request["brief"],
        )
    if "scene" in selected:
        with open(os.path.join(root, "scene.json"), "w", encoding="utf-8") as handle:
            json.dump(_scene(dimension, theme, seed), handle, indent=2, sort_keys=True)
            handle.write("\n")
    with open(os.path.join(root, "request.json"), "w", encoding="utf-8") as handle:
        json.dump(request, handle, indent=2, sort_keys=True)
        handle.write("\n")

    files = []
    for filename in sorted(os.listdir(root)):
        path = os.path.join(root, filename)
        if filename == "manifest.json" or filename not in OWNED_FILENAMES or not os.path.isfile(path):
            continue
        files.append({"path": filename, "bytes": os.path.getsize(path), "sha256": _hash_file(path)})
    manifest = {
        "schema": 2,
        "generator": GENERATOR_ID,
        "name": _safe_slug(name),
        "brief": request["brief"],
        "kinds": request["kinds"],
        "dimension": dimension,
        "theme": theme,
        "seed": seed,
        "files": files,
    }
    manifest_path = os.path.join(root, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    verification = verify_pack(root)
    if not verification["ok"]:
        raise ValueError(
            "generated artifact pack failed grounding: %s"
            % "; ".join(verification["failures"][:8])
        )
    manifest["validation"] = {
        "recipe": "bundle",
        "passed_checks": verification["grounding"].get("passed_checks", 0),
        "failed_checks": verification["grounding"].get("failed_checks", 0),
    }
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    manifest.update({
        "root": root,
        "manifest": manifest_path,
        "total_bytes": sum(row["bytes"] for row in files),
    })
    return manifest


def generate_pack(name: str, dimension: str = "2d", theme: str = "arcane",
                  seed: int = 1337, output_dir: str = "") -> dict:
    return generate_artifacts(
        name=name,
        brief="complete %s game and general creative asset pack" % dimension,
        kinds="all",
        dimension=dimension,
        theme=theme,
        seed=seed,
        output_dir=output_dir,
    )


def _manifest_row_name_is_safe(filename) -> bool:
    """Lexical check of a manifest row filename; no filesystem call is made.

    Refuses anything that is not a plain single-segment relative filename:
    non-strings, whitespace-padded names, control characters/NUL, UNC/device/NT
    prefixes, absolute or drive-qualified paths, colons (ADS), traversal/dot
    segments, trailing dots/spaces, and Windows reserved device names.
    """
    if artifact_grounding._safe_relative_parts(filename, allow_subdirs=False) is None:
        return False
    try:
        _reject_network_path(filename)
    except PermissionError:
        return False
    if os.path.isabs(filename) or os.path.splitdrive(filename)[0]:
        return False
    return True


def _lexically_directly_inside(root: str, candidate: str) -> bool:
    """True when ``candidate`` is a direct child of ``root``; purely lexical."""
    try:
        return (
            os.path.commonpath([root, candidate]) == root
            and os.path.dirname(candidate) == root
        )
    except ValueError:
        return False


def _inside_pack_root(real_root: str, candidate: str) -> bool:
    """True when ``candidate`` resolves to a direct child of ``real_root``."""
    try:
        real_candidate = os.path.realpath(candidate)
        return (
            os.path.commonpath([real_root, real_candidate]) == real_root
            and os.path.dirname(real_candidate) == real_root
        )
    except ValueError:
        return False


def verify_pack(path: str) -> dict:
    path = _reject_network_path(path)
    if not os.path.isabs(path):
        path = os.path.join(workspace_root(), path)
    root = os.path.abspath(path)
    if not _inside_workspace(root):
        raise ValueError("asset pack must stay inside workspace")
    if artifact_grounding._is_reparse_point(Path(root)):
        raise ValueError("asset pack root may not be a symlink or reparse point")
    manifest_path = os.path.join(root, "manifest.json")
    if artifact_grounding._is_reparse_point(Path(manifest_path)):
        raise ValueError("asset manifest may not be a symlink or reparse point")
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    failures = []
    if not isinstance(manifest, dict):
        raise ValueError("artifact manifest must be a JSON object")
    manifest_files = manifest.get("files", [])
    if not isinstance(manifest_files, list):
        failures.append("manifest files must be a list")
        manifest_files = []
    real_root = os.path.realpath(root)
    seen = set()
    for row in manifest_files:
        if not isinstance(row, dict):
            failures.append("manifest file row must be an object")
            continue
        filename = row.get("path", "")
        if not _manifest_row_name_is_safe(filename):
            failures.append("unsafe manifest path: %r" % (filename,))
            continue
        dedup_key = os.path.normcase(filename)
        candidate = os.path.abspath(os.path.join(root, filename))
        if dedup_key in seen:
            failures.append("duplicate manifest path: %r" % filename)
        elif (
            not _lexically_directly_inside(root, candidate)
            or artifact_grounding._is_reparse_point(Path(candidate))
            or not _inside_workspace(candidate)
            or not _inside_pack_root(real_root, candidate)
        ):
            failures.append("unsafe manifest path: %r" % filename)
        elif not os.path.isfile(candidate):
            failures.append("missing: %s" % filename)
        else:
            if os.path.getsize(candidate) != row.get("bytes"):
                failures.append("size mismatch: %s" % filename)
            if _hash_file(candidate) != row.get("sha256"):
                failures.append("hash mismatch: %s" % filename)
        seen.add(dedup_key)
    grounding = artifact_grounding.validate(
        root,
        "bundle",
        {
            "require_manifest": True,
            "required_kinds": manifest.get("kinds", []),
            # Without this the check reads `required_kinds` back out of the
            # same manifest and compares the list with itself. `kind_files` is
            # the independent side: what each kind had to leave on disk.
            "kind_files": {kind: list(names) for kind, names in KIND_ARTIFACTS.items()},
            "no_external_dependencies": True,
            "recipes": {
                "avi": {"min_frames": 2, "min_duration_ms": 1, "require_audio": True},
                "gif": {"min_frames": 2, "min_duration_ms": 1},
                "glb": {
                    "min_images": 3,
                    "min_materials": 1,
                    "min_vertices": 384,
                    "min_triangles": 192,
                    "min_joints": 17,
                    "min_animations": 6,
                    "min_animation_sequences": 2,
                    "min_morph_animations": 2,
                    "min_morph_targets": 2,
                    "min_skeletal_animations": 4,
                    "min_texcoord_sets": 1,
                    "min_textures": 3,
                    "no_external_dependencies": True,
                    "require_embedded_images": True,
                    "require_material_textures": True,
                    "require_named_animations": True,
                    "require_named_morph_targets": True,
                    "require_morph_normals": True,
                    "require_morph_tangents": True,
                    "require_humanoid_rig": True,
                    "require_animation_clip_metadata": True,
                    "required_animation_clips": [
                        "Idle", "Walk", "Run", "Breathe", "Focus",
                    ],
                    "require_power_of_two_images": True,
                    "require_tangents": True,
                },
                "midi": {"min_notes": 1, "require_tempo": True},
                "srt": {"min_cues": 1},
                "vtt": {"min_cues": 1},
                "edl": {"min_events": 1},
            },
        },
    )
    if not grounding["ok"]:
        for check in grounding.get("checks", []):
            if not check.get("ok"):
                failures.append(
                    "grounding %s: %s" % (check.get("name"), check.get("detail"))
                )
        for child in grounding.get("children", []):
            for check in child.get("checks", []):
                if not check.get("ok"):
                    failures.append(
                        "format %s %s: %s"
                        % (
                            os.path.basename(child.get("path", "")),
                            check.get("name"),
                            check.get("detail"),
                        )
                    )
    return {
        "ok": not failures,
        "root": root,
        "checked": len(manifest_files),
        "failures": failures,
        "manifest": manifest,
        "grounding": grounding,
    }


def format_pack(result: dict) -> str:
    lines = [
        "asset pack: %s" % result.get("name", "?"),
        "  dimension/theme: %s / %s" % (result.get("dimension"), result.get("theme")),
        "  files: %d | bytes: %d" % (len(result.get("files", [])), result.get("total_bytes", 0)),
        "  root: %s" % result.get("root", ""),
    ]
    validation = result.get("validation") or {}
    if validation:
        lines.append(
            "  grounding: PASS (%s deterministic checks)"
            % validation.get("passed_checks", 0)
        )
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--dimension", default="2d", choices=sorted(DIMENSIONS))
    parser.add_argument("--theme", default="arcane", choices=sorted(THEMES))
    parser.add_argument("--seed", type=int, default=1337)
    parser.add_argument("--output-dir", default="")
    args = parser.parse_args()
    print(format_pack(generate_pack(
        args.name, args.dimension, args.theme, args.seed, args.output_dir,
    )))
