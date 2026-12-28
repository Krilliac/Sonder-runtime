"""Persistent greenfield game projects backed by Sonder procedural assets.

Reference projects are intentionally small and dependency-free. They provide a
known-good end-to-end baseline for the model-generated campaign: load the pack,
simulate bounded gameplay, software-render a PPM frame, and print ``GAME_OK``.
"""
from __future__ import annotations

import os
import re
import datetime
import secrets
import shutil
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

import assetgen
import import_autofix
from sonder_runtime.adapters.execution_tools import code_runner
from sonder_runtime.domain.projects.paths import find_collisions, normalize_path


LANGUAGES = {"python", "javascript", "cpp", "csharp"}
DIMENSIONS = assetgen.DIMENSIONS
SOURCE_FILES = {
    "python": "game.py",
    "javascript": "game.js",
    "cpp": "game.cpp",
    "csharp": "Game.cs",
}
DEFAULT_MATRIX = (
    ("python", "2d"),
    ("javascript", "2.5d"),
    ("cpp", "3d"),
    ("csharp", "2d"),
)
SUPPORTED_MATRIX = tuple(
    (language, dimension)
    for language in sorted(LANGUAGES)
    for dimension in ("2d", "2.5d", "3d")
)
FORBIDDEN = {
    "python": ("pygame", "pillow", "pil.", "numpy", "pyglet", "arcade"),
    "javascript": ("three.js", "three'", 'three"', "pixi", "phaser", "babylon"),
    "cpp": (
        "<sdl", "<sfml", "<gl/", "<glfw", "<vulkan", "raylib",
        "nlohmann", "<boost/", "<glm/", "<json/",
    ),
    "csharp": (
        "unityengine", "monogame", "microsoft.xna", "raylib",
        "system.drawing", "image.fromfile", "bitmap(",
    ),
}


def workspace_root() -> str:
    return assetgen.workspace_root()


def forge_root() -> str:
    return os.path.join(workspace_root(), "games", "forge")


def _inside_workspace(path: str) -> bool:
    try:
        return os.path.commonpath([workspace_root(), os.path.abspath(path)]) == workspace_root()
    except ValueError:
        return False


def project_dir(name: str, language: str, dimension: str) -> str:
    name = assetgen._safe_slug(name)
    language = normalize_language(language)
    dimension = normalize_dimension(dimension)
    dim_slug = "iso" if dimension == "2.5d" else dimension
    path = os.path.abspath(os.path.join(forge_root(), name, "%s-%s" % (language, dim_slug)))
    if not _inside_workspace(path):
        raise ValueError("unsafe forge project path")
    return path


def normalize_language(language: str) -> str:
    value = (language or "").strip().lower()
    aliases = {"js": "javascript", "node": "javascript", "c++": "cpp", "cs": "csharp", "c#": "csharp"}
    value = aliases.get(value, value)
    if value not in LANGUAGES:
        raise ValueError("language must be one of: %s" % ", ".join(sorted(LANGUAGES)))
    return value


def normalize_dimension(dimension: str) -> str:
    value = (dimension or "2d").strip().lower()
    aliases = {"isometric": "2.5d", "iso": "2.5d", "2.5": "2.5d"}
    value = aliases.get(value, value)
    if value not in DIMENSIONS:
        raise ValueError("dimension must be one of: %s" % ", ".join(sorted(DIMENSIONS)))
    return value


def _strip_comments(code: str, language: str) -> str:
    """Drop comments before the forbidden-token scan so prose like
    '// no nlohmann allowed' cannot hard-fail an otherwise clean candidate.
    (The hardened prompt names the banned libraries, so models echo them.)"""
    text = code or ""
    if language == "python":
        return re.sub(r"#[^\n]*", "", text)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def validate_in_house(code: str, language: str) -> list[str]:
    language = normalize_language(language)
    lowered = _strip_comments(code or "", language).lower()
    return [token for token in FORBIDDEN[language] if token in lowered]


REMEDIATION = {
    "python": "Use only the Python standard library (json, math, pathlib, tkinter).",
    "javascript": "Use only Node.js built-in modules (fs, path).",
    "cpp": (
        "Use only C++ standard headers; read assets/scene.json as plain text "
        "with <fstream> exactly like the provided scaffold does — no "
        "nlohmann/json, Boost, GLM, SDL, or any other external library."
    ),
    "csharp": "Use only the .NET base class library (System, System.IO).",
}


def forbidden_remediation(tokens: list[str], language: str) -> str:
    """Actionable repair instruction for a forbidden-token rejection, so the
    retry prompt tells the model HOW to fix it, not just which token tripped."""
    language = normalize_language(language)
    return (
        "third-party dependency token(s): %s. Remove every use of them. %s"
        % (", ".join(tokens), REMEDIATION[language])
    )


def contract_issues(code: str, language: str) -> list[str]:
    """Return deterministic violations of the bounded artifact/game contract."""
    language = normalize_language(language)
    text = code or ""
    lowered = text.lower()
    issues = []
    for required in ("game_ok", "frame.ppm"):
        if required not in lowered:
            issues.append("missing required token: %s" % required)
    if not re.search(r"\bassets\b", lowered):
        issues.append("missing generated asset path")
    for token in ("placeholder", "not implemented", "todo:", "actual png loading logic"):
        if token in lowered:
            issues.append("unfinished implementation token: %s" % token)
    if not any(name in lowered for name in ("pickup.wav", "hit.wav", "theme.wav")):
        issues.append("must consume an existing WAV name: pickup.wav, hit.wav, or theme.wav")
    if not any(name in lowered for name in ("background.png", "tiles.png", "sprites.png", "texture.png")):
        issues.append("must consume an existing PNG asset name")
    cwd_only = {
        "python": "path.cwd" in lowered and "__file__" not in lowered,
        "javascript": "process.cwd" in lowered and "__dirname" not in lowered,
        "cpp": "current_path" in lowered and "argv" not in lowered,
        "csharp": "getcurrentdirectory" in lowered and "appcontext.basedirectory" not in lowered,
    }
    if cwd_only[language]:
        issues.append("project root must resolve beside the script/executable with cwd fallback")
    return issues


# usage-pattern -> required standard header, applied pre-compile. Word-bounded
# regexes plus the "header not already present" guard keep this double-include
# safe; an occasionally unnecessary standard include is harmless.
_CPP_HEADER_PATTERNS = (
    (r"\b(?:u?int(?:8|16|32|64)_t)\b", "<cstdint>"),
    (r"\bassert\s*\(", "<cassert>"),
    (r"\b(?:memcpy|memset|memmove|strcpy|strncpy|strlen|strcmp|strncmp)\s*\(", "<cstring>"),
    (r"\b(?:printf|fprintf|sprintf|snprintf)\s*\(", "<cstdio>"),
    (r"\b(?:malloc|calloc|realloc|srand|rand|exit)\s*\(", "<cstdlib>"),
    (r"\bstd::array\b", "<array>"),
    (r"\bstd::filesystem\b", "<filesystem>"),
    (r"\bstd::(?:multi)?map\b", "<map>"),
    (r"\bstd::unordered_map\b", "<unordered_map>"),
    (r"\bstd::(?:sort|max|min|clamp|find|fill|reverse|max_element|min_element)\b", "<algorithm>"),
    (r"\bstd::(?:sin|cos|tan|atan2?|sqrt|fabs|pow|floor|ceil|fmod|round|abs)\b", "<cmath>"),
    (r"\bstd::(?:string|to_string|getline|stoi|stod)\b", "<string>"),
    (r"\bstd::vector\b", "<vector>"),
    (r"\bstd::(?:setw|setprecision|setfill)\b", "<iomanip>"),
    (r"\bstd::(?:cout|cerr|cin|endl)\b", "<iostream>"),
    (r"\bstd::[io]?fstream\b", "<fstream>"),
    (r"\bstd::[io]?stringstream\b", "<sstream>"),
)


def autofix_standard_library(code: str, language: str) -> str:
    """Apply only mechanical standard-header fixes with no design judgment."""
    language = normalize_language(language)
    fixed = code or ""
    if language == "cpp":
        headers = []
        for pattern, header in _CPP_HEADER_PATTERNS:
            if header not in fixed and re.search(pattern, fixed):
                headers.append("#include %s" % header)
        if headers:
            fixed = "\n".join(headers) + "\n" + fixed
    return fixed


def _require_real_dir(path: str, parent: str) -> None:
    """Refuse ``path`` unless it is a real directory directly inside ``parent``.

    Not a link, junction or reparse point, a directory, and its resolved
    location is exactly ``realpath(parent)/<basename>``; this catches a swap
    between the check and the use as well as a pre-planted link.
    """
    if assetgen._is_link(Path(path)):
        raise ValueError("forge path is a link or junction: %s" % path)
    if not os.path.isdir(path):
        raise ValueError("forge path is not a directory: %s" % path)
    expected = os.path.join(os.path.realpath(parent), os.path.basename(path))
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(expected):
        raise ValueError("forge path resolves outside its parent: %s" % path)


def _copy_one(source: str, target: str) -> None:
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(target, flags, 0o644)
    with os.fdopen(descriptor, "wb") as out, open(source, "rb") as src:
        shutil.copyfileobj(src, out)


def _copy_assets(pack: dict, destination: str) -> None:
    filenames = [row["path"] for row in pack.get("files", [])]
    if any(not isinstance(name, str) for name in filenames):
        raise ValueError("unsafe asset name in pack")
    # Include the final manifest in the same namespace. Report positions only:
    # these names have not yet passed the single-segment asset policy.
    paths = [normalize_path(name.replace("\\", "/")) for name in filenames]
    paths.append("manifest.json")
    collisions = find_collisions(paths)
    if collisions:
        left, right = collisions[0]
        first = paths.index(left)
        second = paths.index(right, first + 1 if left == right else 0)

        def member(index: int) -> str:
            return "manifest.json" if index == len(filenames) else f"row {index + 1}"

        raise ValueError(f"asset path collision between {member(first)} and {member(second)}")
    for index, filename in enumerate(filenames, 1):
        if not assetgen._manifest_row_name_is_safe(filename):
            raise ValueError(f"unsafe asset name in pack row {index}")

    os.mkdir(destination)
    _require_real_dir(destination, os.path.dirname(destination))
    for filename in filenames:
        _copy_one(os.path.join(pack["root"], filename), os.path.join(destination, filename))
    _copy_one(pack["manifest"], os.path.join(destination, "manifest.json"))
    _require_real_dir(destination, os.path.dirname(destination))


def _pack_name(name: str, language: str, dimension: str) -> str:
    """Asset pack name unique per (name, language, dimension).

    run_reference_suite prepares several matrix entries in parallel, each with
    its own dimension and seed; a pack keyed by ``name`` alone would be deleted
    and rewritten by one worker while another copies from it. The suffix is
    kept whole and the name part is truncated, so long names stay distinct.
    """
    dim_slug = "iso" if dimension == "2.5d" else dimension
    suffix = "-%s-%s-assets" % (language, dim_slug)
    stem = assetgen._safe_slug(name)[:assetgen.MAX_NAME - len(suffix)].rstrip("-_")
    return stem + suffix


def _new_run_dir(parent: str) -> str:
    """Create a fresh, uniquely named run directory under ``parent``.

    The asset workspace is writable by the model's file tools, so forge never
    deletes, reuses or runs anything already there. Every component from the
    workspace root down to ``parent`` is checked without following links (a
    symlink, junction or reparse point is refused), ``parent`` must resolve
    inside the resolved workspace, and the run directory is made with a plain
    ``os.mkdir`` so an existing one is an error, never reused.
    """
    workspace = os.path.abspath(workspace_root())
    parent = os.path.abspath(parent)
    try:
        relative = os.path.relpath(parent, workspace)
    except ValueError:
        relative = ".."
    if relative == ".." or relative.startswith(".." + os.sep) or os.path.isabs(relative):
        raise ValueError("unsafe forge project path")
    current = workspace
    for part in [piece for piece in relative.split(os.sep) if piece and piece != "."]:
        current = os.path.join(current, part)
        if not os.path.lexists(current):
            try:
                os.mkdir(current)
            except FileExistsError:
                pass  # a concurrent prepare_project made it; re-checked below
        if assetgen._is_link(Path(current)):
            raise ValueError("forge project path is a link or junction: %s" % current)
        if not os.path.isdir(current):
            raise ValueError("forge project path is not a directory: %s" % current)
    real_workspace = os.path.realpath(workspace)
    try:
        inside = os.path.commonpath([real_workspace, os.path.realpath(parent)]) == real_workspace
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("forge project path resolves outside the asset workspace: %s" % parent)
    run = os.path.join(parent, "run-%s-%s" % (
        datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        secrets.token_hex(4),
    ))
    os.mkdir(run)
    _prune_old_runs(parent, run)
    return run


RUN_KEEP = 5


def _prune_old_runs(parent: str, current_run: str, keep: int = RUN_KEEP) -> None:
    """Delete all but the newest ``keep`` ``run-*`` siblings of ``current_run``.

    Newest is by name (the UTC stamp sorts).
    Never follows links: a link or reparse point is skipped, never deleted or
    entered. The run just created is always kept. A concurrent deleter is
    tolerated (FileNotFoundError ignored); other OS errors are ignored too,
    pruning is best effort and must not fail a prepare.
    """
    try:
        names = [n for n in os.listdir(parent) if n.startswith("run-")]
    except OSError:
        return
    keep_name = os.path.basename(current_run)
    candidates = []
    for name in names:
        if name == keep_name:
            continue
        path = os.path.join(parent, name)
        try:
            if assetgen._is_link(Path(path)) or not os.path.isdir(path):
                continue
            candidates.append((name, path))
        except OSError:
            continue
    candidates.sort(reverse=True)
    for _name, path in candidates[max(keep - 1, 0):]:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            continue
        except OSError:
            continue


def prepare_project(name: str, language: str, dimension: str, theme: str = "arcane",
                    seed: int = 1337) -> dict:
    language = normalize_language(language)
    dimension = normalize_dimension(dimension)
    root = _new_run_dir(project_dir(name, language, dimension))
    pack_name = _pack_name(name, language, dimension)
    pack = assetgen.generate_pack(pack_name, dimension, theme, seed)
    _copy_assets(pack, os.path.join(root, "assets"))
    return {
        "name": assetgen._safe_slug(name),
        "language": language,
        "dimension": dimension,
        "theme": theme,
        "seed": seed,
        "root": root,
        "source": os.path.join(root, SOURCE_FILES[language]),
        "frame": os.path.join(root, "frame.ppm"),
        "pack": pack,
    }


PYTHON_2D = r'''"""Sonder stdlib-only 2D arena. Run with --play for Tk controls."""
import json, math, pathlib, sys

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPT_ROOT if (SCRIPT_ROOT / "assets").is_dir() else pathlib.Path.cwd()
ASSETS = ROOT / "assets"
scene = json.loads((ASSETS / "scene.json").read_text(encoding="utf-8"))
assert (ASSETS / "tiles.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
assert (ASSETS / "pickup.wav").read_bytes()[:4] == b"RIFF"

player = [3.0, 3.0]
enemy = [10.0, 6.0]
score = 0
for tick in range(120):
    player[0] = 3.0 + math.sin(tick * 0.07) * 2.5
    player[1] = 3.0 + math.cos(tick * 0.05) * 1.5
    if abs(player[0] - 7.0) + abs(player[1] - 2.0) < 0.7:
        score = 10

W, H = 160, 90
pixels = bytearray([12, 18, 28] * W * H)
def rect(x, y, w, h, rgb):
    for py in range(max(0, y), min(H, y + h)):
        for px in range(max(0, x), min(W, x + w)):
            i = (py * W + px) * 3; pixels[i:i+3] = bytes(rgb)
for y in range(9):
    for x in range(14):
        tile = scene["map"][y][x]
        rect(10 + x * 10, 5 + y * 9, 9, 8, (35 + tile * 22, 70, 72))
rect(int(10 + player[0] * 10), int(5 + player[1] * 9), 7, 7, (87, 218, 207))
rect(int(10 + enemy[0] * 10), int(5 + enemy[1] * 9), 7, 7, (220, 70, 74))
with (ROOT / "frame.ppm").open("wb") as out:
    out.write(f"P6\n{W} {H}\n255\n".encode()); out.write(pixels)

if "--play" in sys.argv:
    import tkinter as tk
    window = tk.Tk(); window.title("Sonder 2D Arena")
    canvas = tk.Canvas(window, width=560, height=360, bg="#0c121c"); canvas.pack()
    hero = canvas.create_oval(50, 50, 70, 70, fill="#57dacf", outline="")
    def move(event):
        dx = (-8 if event.keysym == "Left" else 8 if event.keysym == "Right" else 0)
        dy = (-8 if event.keysym == "Up" else 8 if event.keysym == "Down" else 0)
        canvas.move(hero, dx, dy)
    window.bind("<Key>", move); window.mainloop()
print(f"GAME_OK language=python dimension=2d ticks=120 score={score} assets={len(scene['entities'])}")
'''


JAVASCRIPT_ISO = r'''"use strict";
const fs = require("fs"), path = require("path");
const scriptRoot = __dirname;
const root = fs.existsSync(path.join(scriptRoot, "assets")) ? scriptRoot : process.cwd();
const assets = path.join(root, "assets");
const scene = JSON.parse(fs.readFileSync(path.join(assets, "scene.json"), "utf8"));
if (fs.readFileSync(path.join(assets, "tiles.png")).subarray(1,4).toString() !== "PNG") throw Error("bad PNG");
if (fs.readFileSync(path.join(assets, "hit.wav")).subarray(0,4).toString() !== "RIFF") throw Error("bad WAV");
const W=160,H=90,pixels=Buffer.alloc(W*H*3,14);
function pixel(x,y,c){if(x<0||y<0||x>=W||y>=H)return;const i=(y*W+x)*3;pixels[i]=c[0];pixels[i+1]=c[1];pixels[i+2]=c[2];}
function diamond(cx,cy,rx,ry,c){for(let y=-ry;y<=ry;y++){const span=Math.floor(rx*(1-Math.abs(y)/ry));for(let x=-span;x<=span;x++)pixel(cx+x,cy+y,c);}}
function iso(x,y,z=0){return [80+(x-y)*7,12+(x+y)*4-z*7];}
for(let y=0;y<scene.map.length;y++)for(let x=0;x<scene.map[y].length;x++){const p=iso(x,y);diamond(p[0],p[1],7,4,scene.map[y][x]?[72,48,75]:[40,82,78]);}
let hero={x:3,y:3,hp:100}; for(let tick=0;tick<90;tick++){hero.x=3+(tick%12)/12;hero.y=3+Math.sin(tick*.1);}
const hp=iso(hero.x,hero.y,1);diamond(Math.floor(hp[0]),Math.floor(hp[1]),5,5,[96,220,205]);
fs.writeFileSync(path.join(root,"frame.ppm"),Buffer.concat([Buffer.from(`P6\n${W} ${H}\n255\n`),pixels]));
console.log(`GAME_OK language=javascript dimension=2.5d ticks=90 hp=${hero.hp} assets=${scene.entities.length}`);
'''


CPP_ISO = r'''#include <algorithm>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>
struct Point { int x,y; };
struct Actor { double x,y; int hp; };
int main(int argc,char**argv){
  namespace fs=std::filesystem; fs::path root=fs::current_path();
  if(argc>0){const fs::path executable=fs::absolute(argv[0]).parent_path();if(fs::exists(executable/"assets"))root=executable;}
  std::ifstream png(root/"assets"/"tiles.png",std::ios::binary); char sig[8]{}; png.read(sig,8);
  if(png.gcount()!=8 || (unsigned char)sig[0]!=0x89 || sig[1]!='P') return 2;
  std::ifstream wav(root/"assets"/"hit.wav",std::ios::binary); char riff[4]{}; wav.read(riff,4);
  if(wav.gcount()!=4 || riff[0]!='R' || riff[1]!='I') return 3;
  std::ifstream obj(root/"assets"/"models.obj"); int vertices=0; std::string text;
  while(std::getline(obj,text))if(text.rfind("v ",0)==0)++vertices;if(vertices<8)return 4;
  Actor hero{2.2,5.4,100}; std::vector<Actor> enemies={{3.6,4.5,20},{5.3,6.4,28},{7.5,2.6,24}};
  int gold=0;
  for(int tick=0;tick<120;++tick){
    hero.x=2.2+tick*.032; hero.y=5.4-std::sin(tick*.055)*1.4;
    for(auto& enemy:enemies){
      if(enemy.hp<=0)continue; double dx=hero.x-enemy.x,dy=hero.y-enemy.y,dist=std::sqrt(dx*dx+dy*dy);
      if(dist<1.35 && tick%4==0)enemy.hp-=5; if(dist<.75 && tick%12==0)hero.hp=std::max(1,hero.hp-2);
      if(enemy.hp<=0)gold+=12;
    }
  }
  const int W=192,H=112;std::vector<unsigned char> pix(W*H*3,9);
  auto put=[&](int x,int y,int r,int g,int b){if(x<0||y<0||x>=W||y>=H)return;auto i=(y*W+x)*3;pix[i]=(unsigned char)r;pix[i+1]=(unsigned char)g;pix[i+2]=(unsigned char)b;};
  auto diamond=[&](int cx,int cy,int rx,int ry,int r,int g,int b){for(int y=-ry;y<=ry;++y){int span=rx*(ry-std::abs(y))/std::max(1,ry);for(int x=-span;x<=span;++x)put(cx+x,cy+y,r,g,b);}};
  auto disc=[&](int cx,int cy,int radius,int r,int g,int b){for(int y=-radius;y<=radius;++y)for(int x=-radius;x<=radius;++x)if(x*x+y*y<=radius*radius)put(cx+x,cy+y,r,g,b);};
  auto iso=[](double x,double y,double z=0.0){return Point{int(96+(x-y)*8),int(10+(x+y)*5-z*8)};};
  for(int y=0;y<8;++y)for(int x=0;x<12;++x){Point p=iso(x,y);int alt=(x+y)%3;diamond(p.x,p.y,8,4,26+alt*6,49+alt*7,48+alt*5);if(x==0||y==0||x==11||y==7){diamond(p.x,p.y-6,8,4,61,48,62);for(int d=0;d<6;++d){put(p.x-8,p.y-d,43,33,45);put(p.x+8,p.y-d,43,33,45);}}}
  Point shrine=iso(7.0,2.0,0.4);disc(shrine.x,shrine.y,4,76,118,180);disc(shrine.x,shrine.y,2,132,224,230);
  for(const auto& enemy:enemies)if(enemy.hp>0){Point p=iso(enemy.x,enemy.y,0.55);disc(p.x,p.y,5,177,45,63);disc(p.x-2,p.y-1,1,255,186,116);}
  Point player=iso(hero.x,hero.y,0.7);disc(player.x,player.y,6,53,205,194);disc(player.x+2,player.y-2,2,183,255,232);
  for(int x=8;x<74;++x)put(x,102,38,31,38);for(int x=8;x<8+hero.hp*66/100;++x)put(x,102,78,218,174);
  std::ofstream ppm(root/"frame.ppm",std::ios::binary);ppm<<"P6\n"<<W<<" "<<H<<"\n255\n";ppm.write((char*)pix.data(),pix.size());
  int alive=0;for(const auto& enemy:enemies)if(enemy.hp>0)++alive;
  std::cout<<"GAME_OK language=cpp dimension=2.5d ticks=120 hp="<<hero.hp<<" enemies="<<alive<<" gold="<<gold<<" vertices="<<vertices<<"\n";return 0;
}
'''


CPP_3D = r'''#include <algorithm>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>
struct Vec3 { double x,y,z; };
struct Point { int x,y; };
int main(int argc,char**argv){
  namespace fs=std::filesystem; fs::path root=fs::current_path();
  if(argc>0){const fs::path executable=fs::absolute(argv[0]).parent_path();if(fs::exists(executable/"assets"))root=executable;}
  std::ifstream png(root/"assets"/"texture.png",std::ios::binary); char sig[8]{}; png.read(sig,8);
  if(png.gcount()!=8 || (unsigned char)sig[0]!=0x89 || sig[1]!='P') return 2;
  std::ifstream wav(root/"assets"/"hit.wav",std::ios::binary); char riff[4]{}; wav.read(riff,4);
  if(wav.gcount()!=4 || riff[0]!='R' || riff[1]!='I') return 4;
  std::ifstream obj(root/"assets"/"models.obj"); int vertices=0; std::string line;
  while(std::getline(obj,line)) if(line.rfind("v ",0)==0) ++vertices; if(vertices<8) return 3;
  const int W=160,H=90; std::vector<unsigned char> pix(W*H*3,12);
  auto put=[&](int x,int y,unsigned char r,unsigned char g,unsigned char b){if(x<0||y<0||x>=W||y>=H)return;auto i=(y*W+x)*3;pix[i]=r;pix[i+1]=g;pix[i+2]=b;};
  auto lineDraw=[&](Point a,Point b){int dx=std::abs(b.x-a.x),sx=a.x<b.x?1:-1,dy=-std::abs(b.y-a.y),sy=a.y<b.y?1:-1,e=dx+dy;for(;;){put(a.x,a.y,94,218,207);if(a.x==b.x&&a.y==b.y)break;int e2=2*e;if(e2>=dy){e+=dy;a.x+=sx;}if(e2<=dx){e+=dx;a.y+=sy;}}};
  std::vector<Vec3> cube={{-1,-1,-1},{1,-1,-1},{1,1,-1},{-1,1,-1},{-1,-1,1},{1,-1,1},{1,1,1},{-1,1,1}};
  std::vector<Point> projected; double angle=.65;
  for(auto v:cube){double x=v.x*std::cos(angle)-v.z*std::sin(angle),z=v.x*std::sin(angle)+v.z*std::cos(angle)+5;projected.push_back({int(80+x/z*55),int(45-v.y/z*55)});}
  int edges[][2]={{0,1},{1,2},{2,3},{3,0},{4,5},{5,6},{6,7},{7,4},{0,4},{1,5},{2,6},{3,7}};for(auto&e:edges)lineDraw(projected[e[0]],projected[e[1]]);
  std::ofstream ppm(root/"frame.ppm",std::ios::binary);ppm<<"P6\n"<<W<<" "<<H<<"\n255\n";ppm.write((char*)pix.data(),pix.size());
  std::cout<<"GAME_OK language=cpp dimension=3d frames=120 vertices="<<vertices<<"\n"; return 0;
}
'''


CSHARP_2D = r'''using System;
using System.IO;
class Game {
  static void Main(){
    string root=AppContext.BaseDirectory;
    if(!Directory.Exists(Path.Combine(root,"assets"))) root=Directory.GetCurrentDirectory();
    string assets=Path.Combine(root,"assets");
    byte[] png=File.ReadAllBytes(Path.Combine(assets,"sprites.png"));
    byte[] wav=File.ReadAllBytes(Path.Combine(assets,"theme.wav"));
    if(png.Length<8 || png[1]!=(byte)'P' || wav.Length<4 || wav[0]!=(byte)'R') throw new Exception("asset validation failed");
    const int W=160,H=90; byte[] pixels=new byte[W*H*3];
    for(int i=0;i<pixels.Length;i+=3){pixels[i]=13;pixels[i+1]=22;pixels[i+2]=31;}
    Action<int,int,int,int,int,int,int> rect=(x,y,w,h,r,g,b)=>{for(int py=Math.Max(0,y);py<Math.Min(H,y+h);py++)for(int px=Math.Max(0,x);px<Math.Min(W,x+w);px++){int i=(py*W+px)*3;pixels[i]=(byte)r;pixels[i+1]=(byte)g;pixels[i+2]=(byte)b;}};
    int heroX=20,score=0;for(int tick=0;tick<100;tick++){heroX=20+(tick%80);if(heroX==70)score+=10;}
    for(int x=0;x<W;x+=16)rect(x,70,15,12,45,82,75);rect(heroX,60,8,10,90,218,205);rect(118,60,8,10,220,70,74);
    using(var file=File.Create(Path.Combine(root,"frame.ppm"))){byte[] head=System.Text.Encoding.ASCII.GetBytes($"P6\n{W} {H}\n255\n");file.Write(head,0,head.Length);file.Write(pixels,0,pixels.Length);}
    Console.WriteLine($"GAME_OK language=csharp dimension=2d ticks=100 score={score} assets={png.Length+wav.Length}");
  }
}
'''


REFERENCE_SOURCE = {
    ("python", "2d"): PYTHON_2D,
    ("javascript", "2.5d"): JAVASCRIPT_ISO,
    ("cpp", "2.5d"): CPP_ISO,
    ("cpp", "3d"): CPP_3D,
    ("csharp", "2d"): CSHARP_2D,
}


def reference_source(language: str, dimension: str) -> str:
    key = (normalize_language(language), normalize_dimension(dimension))
    if key in REFERENCE_SOURCE:
        return REFERENCE_SOURCE[key]
    base = next(
        source for (source_language, _), source in REFERENCE_SOURCE.items()
        if source_language == key[0]
    )
    return re.sub(
        r"dimension=(?:2d|2[.]5d|3d)",
        "dimension=%s" % key[1],
        base,
    )


def save_source(project: dict, code: str) -> str:
    forbidden = validate_in_house(code, project["language"])
    if forbidden:
        raise ValueError("third-party dependency token(s): %s" % ", ".join(forbidden))
    root = project["root"]
    source = project["source"]
    _require_real_dir(root, os.path.dirname(root))
    if os.path.dirname(source) != root:
        raise ValueError("forge source must sit directly in its run directory")
    if os.path.lexists(source) and (assetgen._is_link(Path(source)) or not os.path.isfile(source)):
        raise ValueError("forge source is a link or not a regular file: %s" % source)
    temporary = os.path.join(root, ".%s.%s.tmp" % (os.path.basename(source), secrets.token_hex(4)))
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
        0o644,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(code.rstrip() + "\n")
        os.replace(temporary, source)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return source


def _valid_frame(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            header = handle.read(32)
        return header.startswith(b"P6\n") and os.path.getsize(path) > 1024
    except OSError:
        return False


_CPP_COMPILE_ERROR_RE = re.compile(r"\berror\s*:|\berror C\d{4}\b|\bfatal error\b")


def _run_project_once(project: dict, code: str, timeout: int) -> dict:
    save_source(project, code)
    # Delete any frame left by a previous attempt, an earlier campaign, or the
    # reference fallback -- the frame path is fixed inside this run's own
    # directory and reused across its repair attempts. Without this, _valid_frame below tests "does SOME frame
    # exist", not "did THIS run render one": a program that prints GAME_OK and
    # exits 0 but crashes before writing (or writes the frame to stdout, which
    # the prompt forbids) reads the stale frame, is graded PASS, and banks a
    # false tests_passed outcome.
    try:
        os.unlink(project["frame"])
    except OSError:
        pass
    result = code_runner.run_code(
        code,
        language=project["language"],
        timeout=max(2, min(int(timeout), 60)),
        cwd=project["root"],
        allowed_root=workspace_root(),
    )
    output = ((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")).strip()
    frame_ok = _valid_frame(project["frame"])
    ok = bool(result.get("ok") and "GAME_OK" in output and frame_ok)
    return {
        "ok": ok,
        "language": project["language"],
        "dimension": project["dimension"],
        "root": project["root"],
        "source": project["source"],
        "frame": project["frame"],
        "frame_ok": frame_ok,
        "output": output,
        "runner": result,
    }


def run_project(project: dict, code: str, timeout: int = 20) -> dict:
    run = _run_project_once(project, code, timeout)
    if (not run["ok"] and project["language"] == "cpp"
            and _CPP_COMPILE_ERROR_RE.search(run["output"])):
        # cheap mechanical recovery before spending a model repair round: if the
        # compiler named an undeclared stdlib symbol, prepend its header and
        # re-run once (mirrors solver.solve's Python missing-import recovery).
        fixed = import_autofix.fix_cpp_missing_headers(code, run["output"])
        if fixed != code:
            retry = _run_project_once(project, fixed, timeout)
            retry["header_autofix"] = True
            run = retry
    if (not run["ok"] and project["language"] == "cpp"
            and _CPP_COMPILE_ERROR_RE.search(run["output"])):
        # keep the repair note grounded in the actual errors: bounded repair
        # prompts truncate this output, and warnings must not push the real
        # error past the cut. Full raw output stays in run["runner"].
        run["output"] = import_autofix.distill_cpp_errors(run["output"])
    return run


def run_reference(name: str, language: str, dimension: str, theme: str = "arcane",
                  seed: int = 1337, timeout: int = 20) -> dict:
    project = prepare_project(name, language, dimension, theme, seed)
    return run_project(project, reference_source(language, dimension), timeout)


def run_reference_suite(name: str, theme: str = "arcane", seed: int = 1337,
                        max_workers: int = 2, timeout: int = 20) -> dict:
    workers = max(1, min(int(max_workers or 1), 4, len(DEFAULT_MATRIX)))
    results = [None] * len(DEFAULT_MATRIX)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(run_reference, name, lang, dim, theme, seed + index, timeout): index
            for index, (lang, dim) in enumerate(DEFAULT_MATRIX)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:
                lang, dim = DEFAULT_MATRIX[index]
                results[index] = {"ok": False, "language": lang, "dimension": dim, "output": "ERROR: %s" % exc}
    return {
        "ok": all(row.get("ok") for row in results),
        "name": assetgen._safe_slug(name),
        "workers": workers,
        "results": results,
    }


def generation_prompt(project: dict, concept: str = "") -> str:
    language, dimension = project["language"], project["dimension"]
    language_rule = ""
    if language == "cpp":
        language_rule = (
            "C++ rule: nlohmann/json, Boost, GLM, SDL, SFML, GLFW, and all "
            "non-standard headers are forbidden. Inspect JSON assets as plain text "
            "or bytes with <fstream>; do not include a JSON helper. "
        )
    return (
        "Create a compact greenfield %s game in %s. %s\n"
        "Use only the language standard library and OS-native APIs: no third-party "
        "engines, packages, downloads, or external services. %sResolve the project root "
        "beside the script/executable and fall back to the working directory only for "
        "temporary compile runners, so the game launches correctly from any caller "
        "directory. The project contains these exact generated files: "
        "assets/manifest.json, assets/scene.json, "
        "assets/background.png, tiles.png, sprites.png, texture.png, pickup.wav, hit.wav, "
        "theme.wav, and models.obj. Use those names exactly. Validate PNG/WAV signatures "
        "and inspect metadata; do not write a full image/audio decoder. For 3D also parse "
        "vertex lines from models.obj. Run a bounded 60-180 tick gameplay "
        "simulation, software-render frame.ppm (P6, at least 64x48), print a final line "
        "starting exactly GAME_OK with useful metrics, and exit within 20 seconds. "
        "Write frame.ppm as a file in the working directory, never to stdout. Avoid "
        "interactive input in smoke mode. No placeholders, TODOs, omitted logic, or fake "
        "loaders are allowed. Return exactly one complete fenced %s "
        "code block and no prose. Do not claim execution or test success."
        % (dimension, language, concept.strip(), language_rule, language)
    )


_LEGACY_NOTICE_SHOWN = False
_LEGACY_NOTICE_LOCK = threading.Lock()


def legacy_forge_notice() -> str:
    """One-time notice when pre-fix forge output still sits in the checkout."""
    global _LEGACY_NOTICE_SHOWN
    legacy = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "games", "forge")
    with _LEGACY_NOTICE_LOCK:
        if _LEGACY_NOTICE_SHOWN or not os.path.isdir(legacy):
            return ""
        try:
            if os.path.abspath(legacy) == os.path.abspath(forge_root()):
                return ""
        except ValueError:
            pass  # no usable workspace: the legacy output is still worth mentioning
        _LEGACY_NOTICE_SHOWN = True
    return "older forge output is in %s; move it if you want to keep it" % legacy


def legacy_forge_notice_line() -> str:
    """The notice as an appendable line (newline-prefixed), or an empty string."""
    notice = legacy_forge_notice()
    return (chr(10) + notice) if notice else ""


def format_suite(suite: dict) -> str:
    rows = suite.get("results") or []
    passed = sum(1 for row in rows if row.get("ok"))
    lines = [
        "greenfield game forge: %d/%d passed (workers=%d)" %
        (passed, len(rows), suite.get("workers", 0)),
    ]
    for row in rows:
        lines.append("[%s] %s/%s" % (
            "PASS" if row.get("ok") else "FAIL",
            row.get("language"), row.get("dimension"),
        ))
        if row.get("output"):
            lines.append(str(row["output"])[:1000])
        if row.get("root"):
            lines.append("  root: %s" % row["root"])
    notice = legacy_forge_notice()
    if notice:
        lines.append(notice)
    return "\n".join(lines)
