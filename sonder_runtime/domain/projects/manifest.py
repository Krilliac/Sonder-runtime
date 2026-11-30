"""``sonder-project.json`` schema ``sonder-project/1`` (design 2026-11-30 sections 5.1, 7.4, 11.2).

Model-controlled fields are validated here: ``name``, ``title``, ``kind``, ``language``,
``entry``, ``build``, ``run`` and ``smoke``. Sonder-owned fields (``id``, ``version``,
``files``, ``verification``) are **never trusted from disk**: :func:`parse_manifest` drops
them (and reports which it dropped) and :func:`compose_manifest_view` attaches freshly
recomputed values. There is no ``ignore`` field (B2); a supplied one is rejected.

Pure stdlib; no I/O. Every issue carries a ``reason`` the model can act on.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sonder_runtime.domain.projects.exe_rules import (
    REFUSED_EXTENSIONS,
    REFUSED_PROGRAMS,
    TOOLCHAIN_ALLOWLIST,
    classify_argv0,
    require_platform,
)
from sonder_runtime.domain.projects.paths import FIXED_IGNORE_DIRS, check_project_path

__all__ = [
    "ACCOUNT_PROJECT_TOOLS",
    "ACCOUNT_PROJECT_TOOLS_WHY",
    "FIXED_IGNORE",
    "KINDS",
    "OWNED_FIELDS",
    "REFUSED_EXTENSIONS",
    "REFUSED_PROGRAMS",
    "SCHEMA",
    "TOOLCHAIN_ALLOWLIST",
    "Command",
    "ManifestIssue",
    "ManifestParse",
    "ProjectLimits",
    "ProjectManifest",
    "SmokeConfig",
    "check_smoke_env_key",
    "compose_manifest_view",
    "parse_manifest",
]

SCHEMA = "sonder-project/1"
KINDS: tuple[str, ...] = ("browser", "desktop", "console")
OWNED_FIELDS: tuple[str, ...] = ("id", "version", "files", "verification")

#: Re-export of :data:`paths.FIXED_IGNORE_DIRS` under the design's name (display and zip only; the
#: content hash always covers these directories).
FIXED_IGNORE: frozenset[str] = FIXED_IGNORE_DIRS

#: The four model tools served by the account (hosted ``user``) dispatcher.
ACCOUNT_PROJECT_TOOLS: frozenset[str] = frozenset({"project_write", "project_read", "project_list", "project_verify"})

ACCOUNT_PROJECT_TOOLS_WHY = (
    "Declared here, and deliberately NOT in adapters/data/user_tool_allowlist.json (design B1). That "
    "allowlist is matched by tool name on every route (slash, the agent permission gate, generic "
    "dispatch, MCP), so listing these names there would let a hosted user's call reach whatever "
    "implementation each route is bound to, which on the PC is the folder store. Only the account "
    "dispatcher consults this set, and it calls only the account store scoped to the caller. For "
    "every other route the names stay unlisted for the 'user' role and are refused as before."
)

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
_LANGUAGE = re.compile(r"[a-z0-9][a-z0-9+#._-]{0,31}")
_ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,40}")
_TOP_LEVEL = frozenset({"schema", "name", "title", "kind", "language", "entry", "build", "run", "smoke"})
_BAD_TEXT_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

MAX_BUILD_STEPS = 8
MAX_ARGV = 64
MAX_ARG_CHARS = 1024
MAX_ENV_VARS = 16
MAX_ENV_VALUE_CHARS = 256
MAX_TITLE_CHARS = 80
MAX_EXPECT_CHARS = 200
MAX_SMOKE_TIMEOUT_S = 60
DEFAULT_SMOKE_TIMEOUT_S = 20
DEFAULT_SMOKE_EXPECT = "SONDER_SMOKE_OK"

# smoke.env is an ALLOWLIST. A denylist cannot be complete: loaders, toolchains and build systems
# (MSBuild turns every environment variable into a property) read far too many variables. Only
# these are accepted: exactly SONDER_SMOKE, and SDL_* / PYGAME_* engine settings (for example
# SDL_VIDEODRIVER=dummy). This is user-visible configuration, NOT a security boundary: verify and Play
# children are contained by the job, the scrubbed environment and the approval. L9 must apply its own
# offline settings (PYTHONDONTWRITEBYTECODE, PYTHONPYCACHEPREFIX, NoDefaultCurrentDirectoryInExePath,
# the offline toolchain flags) AFTER merging smoke.env so that they always win.
_ENV_ALLOWED_EXACT = frozenset({"SONDER_SMOKE"})
_ENV_ALLOWED_PREFIXES = ("SDL_", "PYGAME_")
# Inside the allowed prefixes, keys that name a library or driver to LOAD (SDL_VIDEODRIVER and
# SDL_AUDIODRIVER pick a built-in backend by name and stay allowed; these take a library path or
# dynamic-API override). Refused by exact name, plus any key containing one of the fragments.
_ENV_LIBRARY_KEYS = frozenset(
    {
        "SDL_VIDEO_GL_DRIVER", "SDL_VIDEO_EGL_DRIVER", "SDL_OPENGL_LIBRARY", "SDL_OPENGLES_LIBRARY",
        "SDL_EGL_LIBRARY", "SDL_VULKAN_LIBRARY", "SDL_DYNAMIC_API",
    }  # fmt: skip
)
_ENV_LIBRARY_FRAGMENTS = ("LIBRARY", "DYNAMIC_API", "GL_DRIVER", "EGL_DRIVER", "_LIB_", "_DLL")


@dataclass(frozen=True)
class ProjectLimits:
    """Quotas and caps from design section 11.2 and 9.4. Hosted defaults; config may override."""

    max_files_per_write: int = 64
    max_text_file_bytes: int = 1 << 20
    max_binary_file_bytes: int = 2 << 20
    max_project_files: int = 200
    max_project_bytes: int = 8 << 20
    write_arguments_max_bytes: int = 3 << 20
    put_body_max_bytes: int = 2 << 20
    versions_kept: int = 10
    account_max_projects: int = 20
    account_max_bytes: int = 64 << 20
    writes_per_hour: int = 120
    put_writes_per_hour: int = 600
    bundle_gets_per_hour: int = 120
    file_gets_per_hour: int = 2400
    archives_per_hour: int = 30
    trash_retention_days: int = 7
    play_bundle_max_files: int = 256
    play_bundle_max_bytes: int = 16 << 20
    play_file_max_bytes: int = 8 << 20
    fingerprint_max_files: int = 5000
    fingerprint_max_bytes: int = 1 << 30


@dataclass(frozen=True)
class Command:
    """An argv-only command (no shell) and the project-relative directory to run it in."""

    cmd: tuple[str, ...]
    cwd: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"cmd": list(self.cmd), "cwd": self.cwd}


@dataclass(frozen=True)
class SmokeConfig:
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    expect: str = DEFAULT_SMOKE_EXPECT
    timeout_s: int = DEFAULT_SMOKE_TIMEOUT_S
    frame: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "args": list(self.args),
            "env": dict(self.env),
            "expect": self.expect,
            "timeout_s": self.timeout_s,
        }
        if self.frame:
            out["frame"] = self.frame
        return out


@dataclass(frozen=True)
class ProjectManifest:
    """Validated model-controlled manifest fields (immutable)."""

    schema: str
    name: str
    title: str
    kind: str
    language: str = ""
    entry: str = ""
    build: tuple[Command, ...] = ()
    run: Command | None = None
    smoke: SmokeConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        """The on-disk form: model-controlled fields only, never Sonder-owned ones."""
        out: dict[str, Any] = {
            "schema": self.schema,
            "name": self.name,
            "title": self.title,
            "kind": self.kind,
            "language": self.language,
        }
        if self.entry:
            out["entry"] = self.entry
        if self.build:
            out["build"] = [c.to_dict() for c in self.build]
        if self.run is not None:
            out["run"] = self.run.to_dict()
        if self.smoke is not None:
            out["smoke"] = self.smoke.to_dict()
        return out

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class ManifestIssue:
    field: str
    code: str
    reason: str


@dataclass(frozen=True)
class ManifestParse:
    manifest: ProjectManifest | None
    errors: tuple[ManifestIssue, ...] = ()
    ignored_owned: tuple[str, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return self.manifest is not None and not self.errors


def check_smoke_env_key(key: str) -> tuple[bool, str]:
    """Validate one ``smoke.env`` key. Returns ``(ok, reason)``; ``reason`` is ``""`` when ok."""
    if not isinstance(key, str) or key == "":
        return False, "environment variable names must be non-empty strings."
    if _ENV_KEY.fullmatch(key) is None:
        return False, f"refused env key '{key}': use 1-41 characters, A-Z 0-9 and _, starting with a letter."
    if key in _ENV_LIBRARY_KEYS or (
        key.startswith(_ENV_ALLOWED_PREFIXES) and any(frag in key for frag in _ENV_LIBRARY_FRAGMENTS)
    ):
        return False, (
            f"refused env key '{key}': it names a library or driver to load; use a driver-name setting "
            "such as SDL_VIDEODRIVER=dummy instead."
        )
    if key not in _ENV_ALLOWED_EXACT and not key.startswith(_ENV_ALLOWED_PREFIXES):
        return False, (
            f"refused env key '{key}': smoke.env accepts only SONDER_SMOKE and SDL_* / PYGAME_* settings "
            "(other variables change how programs are found, loaded or built)."
        )
    return True, ""


def _bad_text(text: str) -> bool:
    return any(unicodedata.category(ch) in _BAD_TEXT_CATEGORIES for ch in text)


class _Collector:
    def __init__(self) -> None:
        self.issues: list[ManifestIssue] = []

    def add(self, fld: str, code: str, reason: str) -> None:
        self.issues.append(ManifestIssue(fld, code, reason))


def _unknown_keys(raw: Mapping[str, Any], allowed: frozenset[str], prefix: str, out: _Collector) -> None:
    for key in raw:
        if key not in allowed:
            name = f"{prefix}.{key}" if prefix else str(key)
            out.add(name, "unknown_field", f"unknown field '{name}'; remove it (see the sonder-project/1 schema).")


def _parse_args(value: Any, fld: str, out: _Collector, *, allow_empty: bool) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        out.add(fld, "bad_type", f"'{fld}' must be a list of strings (argv, no shell).")
        return None
    if not value and not allow_empty:
        out.add(fld, "empty", f"'{fld}' must contain at least the program name.")
        return None
    if len(value) > MAX_ARGV:
        out.add(fld, "too_many", f"'{fld}' may have at most {MAX_ARGV} arguments.")
        return None
    for arg in value:
        if "\0" in arg or len(arg) > MAX_ARG_CHARS:
            out.add(fld, "bad_arg", f"'{fld}' arguments must be at most {MAX_ARG_CHARS} characters with no NUL.")
            return None
    return tuple(value)


def _parse_cwd(raw: Mapping[str, Any], fld: str, out: _Collector) -> str:
    cwd = raw.get("cwd", "")
    if not isinstance(cwd, str):
        out.add(fld, "bad_type", f"'{fld}' must be a string.")
        return ""
    if cwd == "":
        return ""
    check = check_project_path(cwd, allow_fixed_ignore=True)
    if not check.ok:
        out.add(fld, "bad_path", check.reason)
        return ""
    return check.path


def _parse_command(value: Any, prefix: str, out: _Collector, platform: str) -> Command | None:
    if not isinstance(value, Mapping):
        out.add(prefix, "bad_type", f"'{prefix}' must be an object with 'cmd' (argv list) and optional 'cwd'.")
        return None
    _unknown_keys(value, frozenset({"cmd", "cwd"}), prefix, out)
    cmd = _parse_args(value.get("cmd"), f"{prefix}.cmd", out, allow_empty=False) if "cmd" in value else None
    if "cmd" not in value:
        out.add(f"{prefix}.cmd", "missing", f"'{prefix}.cmd' is required: an argv list such as [\"python\", \"main.py\"].")
    cwd = _parse_cwd(value, f"{prefix}.cwd", out)
    if cmd is None:
        return None
    decision = classify_argv0(cmd[0], platform=platform)
    if not decision.ok:
        out.add(f"{prefix}.cmd", decision.code, decision.reason)
        return None
    return Command(cmd, cwd)


def _parse_smoke(value: Any, out: _Collector) -> SmokeConfig | None:
    if not isinstance(value, Mapping):
        out.add("smoke", "bad_type", "'smoke' must be an object (args, env, expect, timeout_s, frame).")
        return None
    _unknown_keys(value, frozenset({"args", "env", "expect", "timeout_s", "frame"}), "smoke", out)
    args: tuple[str, ...] = ()
    if "args" in value:
        parsed = _parse_args(value["args"], "smoke.args", out, allow_empty=True)
        args = parsed or ()

    env: list[tuple[str, str]] = []
    if "env" in value:
        raw_env = value["env"]
        if not isinstance(raw_env, Mapping):
            out.add("smoke.env", "bad_type", "'smoke.env' must be an object of NAME: value strings.")
        elif len(raw_env) > MAX_ENV_VARS:
            out.add("smoke.env", "too_many", f"'smoke.env' may set at most {MAX_ENV_VARS} variables.")
        else:
            for key, val in raw_env.items():
                ok, reason = check_smoke_env_key(key)
                if not ok:
                    out.add(f"smoke.env.{key}", "bad_key", reason)
                elif not isinstance(val, str) or "\0" in val or len(val) > MAX_ENV_VALUE_CHARS:
                    out.add(
                        f"smoke.env.{key}",
                        "bad_value",
                        f"value of env '{key}' must be a string of at most {MAX_ENV_VALUE_CHARS} characters, no NUL.",
                    )
                else:
                    env.append((key, val))

    expect = value.get("expect", DEFAULT_SMOKE_EXPECT)
    if not isinstance(expect, str) or expect == "":
        out.add("smoke.expect", "empty", "'smoke.expect' must be a non-empty marker string.")
        expect = DEFAULT_SMOKE_EXPECT
    elif len(expect) > MAX_EXPECT_CHARS or _bad_text(expect):
        out.add("smoke.expect", "too_long", f"'smoke.expect' must be plain text of at most {MAX_EXPECT_CHARS} characters.")

    timeout = value.get("timeout_s", DEFAULT_SMOKE_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_SMOKE_TIMEOUT_S:
        out.add("smoke.timeout_s", "out_of_range", f"'smoke.timeout_s' must be an integer from 1 to {MAX_SMOKE_TIMEOUT_S}.")
        timeout = DEFAULT_SMOKE_TIMEOUT_S

    frame = value.get("frame", "")
    if not isinstance(frame, str):
        out.add("smoke.frame", "bad_path", "'smoke.frame' must be a project-relative path string.")
        frame = ""
    elif frame:
        check = check_project_path(frame, allow_fixed_ignore=True)
        if not check.ok:
            out.add("smoke.frame", "bad_path", check.reason)
            frame = ""
        else:
            frame = check.path
    return SmokeConfig(args, tuple(sorted(env)), expect, timeout, frame)


def parse_manifest(source: Mapping[str, Any] | str | bytes, *, platform: str = "windows") -> ManifestParse:
    """Parse and validate a manifest from a mapping, JSON text or UTF-8 bytes.

    All issues are collected (not just the first). Sonder-owned fields in ``source`` are
    dropped and listed in ``ignored_owned``. ``platform`` selects the extensionless-target rule
    of :func:`exe_rules.classify_argv0`; anything but ``"windows"`` or ``"posix"`` raises ``ValueError``.
    """
    require_platform(platform)
    out = _Collector()
    raw: Any = source
    if isinstance(source, (bytes, bytearray)):
        try:
            raw = bytes(source).decode("utf-8")
        except UnicodeDecodeError:
            out.add("$", "bad_json", "the manifest must be UTF-8 JSON.")
            return ManifestParse(None, tuple(out.issues))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            out.add("$", "bad_json", "the manifest is not valid JSON.")
            return ManifestParse(None, tuple(out.issues))
    if not isinstance(raw, Mapping):
        out.add("$", "bad_json", "the manifest must be a JSON object.")
        return ManifestParse(None, tuple(out.issues))

    ignored = tuple(sorted(k for k in OWNED_FIELDS if k in raw))
    for key in raw:
        if key == "ignore":
            out.add("ignore", "forbidden_field", "there is no 'ignore' field; Sonder keeps a fixed ignore list.")
        elif key not in _TOP_LEVEL and key not in OWNED_FIELDS:
            out.add(str(key), "unknown_field", f"unknown field '{key}'; remove it (see the sonder-project/1 schema).")

    if raw.get("schema") != SCHEMA:
        out.add("schema", "bad_schema", f"'schema' must be exactly \"{SCHEMA}\".")

    name = raw.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        out.add("name", "bad_name", "'name' must match [a-z0-9][a-z0-9-]{0,47}: lowercase letters, digits and '-'.")
        name = ""

    title = raw.get("title", "")
    if not isinstance(title, str):
        out.add("title", "bad_type", "'title' must be a string.")
        title = ""
    else:
        title = unicodedata.normalize("NFC", title).strip()
        if len(title) > MAX_TITLE_CHARS:
            out.add("title", "too_long", f"'title' must be at most {MAX_TITLE_CHARS} characters.")
            title = ""
        elif _bad_text(title):
            out.add("title", "bad_text", "'title' must be plain visible text (no control or invisible characters).")
            title = ""
    title = title or name

    kind = raw.get("kind")
    if kind not in KINDS:
        out.add("kind", "bad_kind", f"'kind' must be one of {', '.join(KINDS)}.")
        kind = ""

    language = raw.get("language", "")
    if not isinstance(language, str) or (language and _LANGUAGE.fullmatch(language) is None):
        out.add("language", "bad_language", "'language' must be a short lowercase name such as python, javascript, c++.")
        language = ""

    entry = raw.get("entry", "")
    if entry in (None, ""):
        entry = ""
        if kind == "browser":
            out.add("entry", "missing", "browser projects need an 'entry' HTML file, for example \"index.html\".")
    elif not isinstance(entry, str):
        out.add("entry", "bad_type", "'entry' must be a project-relative path string.")
        entry = ""
    else:
        check = check_project_path(entry)
        if not check.ok:
            out.add("entry", "bad_path", check.reason)
            entry = ""
        else:
            entry = check.path
            if kind == "browser" and entry.rsplit(".", 1)[-1].casefold() not in ("html", "htm"):
                out.add("entry", "bad_entry", "the entry of a browser project must be an .html or .htm file.")

    build: list[Command] = []
    if raw.get("build") not in (None, []):
        steps = raw["build"]
        if not isinstance(steps, list):
            out.add("build", "bad_type", "'build' must be a list of {cmd, cwd} steps.")
        elif len(steps) > MAX_BUILD_STEPS:
            out.add("build", "too_many", f"'build' may have at most {MAX_BUILD_STEPS} steps.")
        else:
            for i, step in enumerate(steps):
                parsed = _parse_command(step, f"build[{i}]", out, platform)
                if parsed is not None:
                    build.append(parsed)

    run: Command | None = None
    if raw.get("run") is not None:
        run = _parse_command(raw["run"], "run", out, platform)
    elif kind in ("console", "desktop"):
        out.add("run", "missing", f"{kind} projects need a 'run' command, for example {{\"cmd\": [\"python\", \"main.py\"]}}.")

    smoke: SmokeConfig | None = None
    if raw.get("smoke") is not None:
        smoke = _parse_smoke(raw["smoke"], out)

    if out.issues:
        return ManifestParse(None, tuple(out.issues), ignored)
    manifest = ProjectManifest(SCHEMA, name, title, kind, language, entry, tuple(build), run, smoke)
    return ManifestParse(manifest, (), ignored)


def compose_manifest_view(
    manifest: ProjectManifest,
    *,
    project_id: str,
    version: int,
    files: Iterable[Mapping[str, Any]],
    verification: Mapping[str, Any],
) -> dict[str, Any]:
    """The manifest as served to clients: validated fields plus freshly recomputed owned fields."""
    view = manifest.to_dict()
    view["id"] = project_id
    view["version"] = version
    view["files"] = [dict(f) for f in files]
    view["verification"] = dict(verification)
    return view

