"""Selfmod test command construction and validation for automated code modification runs."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys
from typing import Any

_MAX_TEST_COMMAND_CHARS = 2048
_MAX_TEST_COMMAND_TOKENS = 64
_ALLOWED_PYTHON_NAMES = frozenset({"python", "python3", "python.exe", "python3.exe"})
_ALLOWED_PYTEST_NAMES = frozenset({"pytest", "pytest.exe"})
_ALLOWED_SIMPLE_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "-vv", "-vvv",
    "-x", "--exitfirst", "-s", "--no-header", "--no-summary",
    "--strict-markers", "--strict-config", "--disable-warnings",
    "-ra", "-rs", "-rf", "-rA", "-rE", "-rfE", "-rP", "-rN",
})
_ALLOWED_TB_STYLES = frozenset({"short", "line", "no", "long", "auto", "native"})
_ALLOWED_PLUGIN_VALUE = "no:cacheprovider"
_EXPR_RE = re.compile(r"^[A-Za-z0-9_ ()\[\]\-\.\'\",]+$")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_.:/\[\]\-,=+@]+$")
_TEST_FILE_RE = re.compile(r"^(?:test_.*|.*_test)\.py$", re.IGNORECASE)


def _unquote_windows_token(token: str) -> str:
    if os.name == "nt" and len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _is_current_interpreter(token: str) -> bool:
    if token.lower() in _ALLOWED_PYTHON_NAMES:
        return True
    if not os.path.isabs(token):
        return False
    try:
        current_abs = os.path.normcase(os.path.abspath(sys.executable))
        candidate_abs = os.path.normcase(os.path.abspath(token))
        if candidate_abs == current_abs:
            return True
        return Path(token).resolve(strict=False) == Path(sys.executable).resolve(strict=False)
    except OSError:
        return False


def _is_pytest_executable(token: str) -> bool:
    if token.lower() in _ALLOWED_PYTEST_NAMES:
        return True
    if not os.path.isabs(token):
        return False
    try:
        candidate = Path(token).resolve(strict=False)
        for name in ("pytest", "pytest.exe"):
            if candidate == Path(sys.executable).with_name(name).resolve(strict=False):
                return True
    except OSError:
        return False
    return False


def _validate_test_target(token: str) -> str:
    if not token or token.startswith("-") or len(token) > 300:
        raise ValueError(f"invalid pytest target in selfmod --tests: {token!r}")
    if any(ch in token for ch in ("\x00", "\r", "\n", "*", "?")):
        raise ValueError(f"invalid pytest target in selfmod --tests: {token!r}")
    file_part, sep, node_part = token.partition("::")
    if not file_part or ":" in file_part:
        raise ValueError(f"pytest target must be a repository-relative path: {token!r}")
    norm = file_part.replace("\\", "/")
    if norm.startswith(("/", "~")) or "//" in norm:
        raise ValueError(f"pytest target must be a repository-relative path: {token!r}")
    parts = PurePosixPath(norm).parts
    if not parts or any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise ValueError(f"pytest target escapes repository test scope: {token!r}")
    leaf = parts[-1]
    if parts[0] == "tests":
        if len(parts) > 1:
            if leaf.lower().endswith(".py"):
                if not _TEST_FILE_RE.match(leaf):
                    raise ValueError(f"pytest target must name a test file or test directory: {token!r}")
            elif "." in leaf:
                raise ValueError(f"pytest target must name a test file or test directory: {token!r}")
    elif len(parts) != 1 or not _TEST_FILE_RE.match(leaf):
        raise ValueError(f"pytest target must be a tests/ path or a root-level test file (test_*.py / *_test.py): {token!r}")
    if sep:
        if not node_part or len(node_part) > 256 or ".." in node_part or not _NODE_ID_RE.match(node_part):
            raise ValueError(f"invalid pytest node id in selfmod --tests: {token!r}")
        return f"{norm}::{node_part}"
    return norm


def validate_selfmod_test_command(raw_command: str) -> list[str]:
    """Validate and canonicalize an explicit ``--tests`` command to a safe pytest argv."""
    if not isinstance(raw_command, str) or not raw_command.strip():
        raise ValueError("selfmod --tests command cannot be empty")
    if len(raw_command) > _MAX_TEST_COMMAND_CHARS:
        raise ValueError("selfmod --tests command exceeds maximum length")
    if any(ch in raw_command for ch in ("\x00", "\r", "\n")):
        raise ValueError("selfmod --tests command contains forbidden control characters")
    try:
        raw_tokens = shlex.split(raw_command, posix=os.name != "nt")
    except ValueError as exc:
        raise ValueError(f"invalid selfmod --tests command syntax: {exc}") from None
    tokens = [_unquote_windows_token(tok) for tok in raw_tokens]
    if not tokens or len(tokens) > _MAX_TEST_COMMAND_TOKENS:
        raise ValueError("selfmod --tests command has invalid token count")
    if len(tokens) >= 3 and _is_current_interpreter(tokens[0]) and tokens[1] == "-m" and tokens[2] == "pytest":
        rest = tokens[3:]
    elif _is_pytest_executable(tokens[0]):
        rest = tokens[1:]
    else:
        raise ValueError(
            "selfmod --tests must invoke pytest (for example: python -m pytest -q tests/test_module.py)"
        )
    validated_args: list[str] = []
    has_no_cacheprovider = False
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok in _ALLOWED_SIMPLE_FLAGS:
            validated_args.append(tok)
            idx += 1
        elif tok.startswith("--tb="):
            style = tok.split("=", 1)[1]
            if style not in _ALLOWED_TB_STYLES:
                raise ValueError(f"disallowed --tb style in selfmod --tests: {style!r}")
            validated_args.append(tok)
            idx += 1
        elif tok == "--tb":
            if idx + 1 >= len(rest) or rest[idx + 1] not in _ALLOWED_TB_STYLES:
                raise ValueError("selfmod --tests --tb requires an allowlisted style")
            validated_args.extend(["--tb", rest[idx + 1]])
            idx += 2
        elif tok.startswith("--maxfail="):
            raw_limit = tok.split("=", 1)[1]
            if not raw_limit.isdigit() or not (1 <= int(raw_limit) <= 1000):
                raise ValueError(f"invalid --maxfail value in selfmod --tests: {raw_limit!r}")
            validated_args.append(tok)
            idx += 1
        elif tok == "--maxfail":
            if idx + 1 >= len(rest) or not rest[idx + 1].isdigit() or not (1 <= int(rest[idx + 1]) <= 1000):
                raise ValueError("selfmod --tests --maxfail requires an integer between 1 and 1000")
            validated_args.extend(["--maxfail", rest[idx + 1]])
            idx += 2
        elif tok == "-p" or tok.startswith("-p"):
            if tok == "-p":
                if idx + 1 >= len(rest):
                    raise ValueError("pytest -p requires a value")
                plugin = rest[idx + 1]
                step = 2
            else:
                plugin = tok[2:]
                step = 1
            if plugin != _ALLOWED_PLUGIN_VALUE:
                raise ValueError("selfmod --tests only allows '-p no:cacheprovider'")
            has_no_cacheprovider = True
            if not any(validated_args[i:i + 2] == ["-p", plugin] for i in range(len(validated_args))):
                validated_args.extend(["-p", plugin])
            idx += step
        elif tok in ("-k", "-m") or tok.startswith(("-k=", "-m=")):
            if "=" in tok:
                flag, expr = tok.split("=", 1)
                step = 1
            else:
                if idx + 1 >= len(rest):
                    raise ValueError(f"pytest {tok} requires an expression")
                flag, expr = tok, rest[idx + 1]
                step = 2
            if not expr or len(expr) > 200 or not _EXPR_RE.match(expr):
                raise ValueError(f"invalid pytest {flag} expression in selfmod --tests")
            validated_args.extend([flag, expr])
            idx += step
        elif tok.startswith("-"):
            raise ValueError(f"disallowed pytest option in selfmod --tests: {tok!r}")
        else:
            validated_args.append(_validate_test_target(tok))
            idx += 1
    if not has_no_cacheprovider:
        validated_args = ["-p", "no:cacheprovider", *validated_args]
    return [sys.executable, "-m", "pytest", *validated_args]


def _refusal_command(message: str) -> list[str]:
    """Build a fail-closed command that exits 125 so neither positive nor negative gates pass."""
    return [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write(%r); raise SystemExit(125)" % (str(message) + "\n"),
    ]


def selfmod_test_commands(run: Mapping[str, Any], explicit_tests: Sequence[str]) -> list[tuple[str, list[str]]]:
    workspace = Path(run["workspace_path"])
    declared_python = sorted(path for path in run["files"] if path.lower().endswith(".py"))
    present_python = [path for path in declared_python if (workspace / path).is_file()]
    absent_python = [path for path in declared_python if not (workspace / path).is_file()]
    if present_python:
        syntax = [sys.executable, "-m", "py_compile", *present_python]
    elif declared_python:
        # `.is_file()` used to empty this list silently and the required syntax
        # check degraded to `print('no Python syntax targets')` -- exit 0,
        # recorded as passing. The list empties exactly when the candidate
        # DELETED its declared modules, and deletion is the shape an automated
        # repair loop is most likely to produce, so the one change that most
        # needed a syntax gate was the one that skipped it.
        syntax = [sys.executable, "-c", "raise SystemExit(%r)" % (
            "selfmod syntax gate: every declared Python target is absent from the "
            "candidate workspace (%s). A deletion-only change has nothing to compile "
            "in place, and an empty target set is a refusal, not a pass. Re-scope the "
            "run so a surviving module carries the change, or take the deletion "
            "through an explicit maintenance review."
            % ", ".join(absent_python)
        )]
    else:
        syntax = [sys.executable, "-c", "raise SystemExit(%r)" % (
            "selfmod syntax gate: this run declares no Python file (%s), so the "
            "required syntax check has nothing to compile. An empty target set is a "
            "refusal, not a pass." % (", ".join(run["files"]) or "no files")
        )]
    if explicit_tests:
        try:
            targeted = validate_selfmod_test_command(explicit_tests[0])
        except ValueError as exc:
            targeted = _refusal_command(f"selfmod targeted test command refused: {exc}")
    else:
        targeted = _refusal_command("explicit reproducing/targeted test required")
    regression = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    # `smoke` is deliberately NOT built here. It used to be
    #     python -c "import pathlib; assert pathlib.Path('.').is_dir(); ..."
    # run with the candidate workspace as cwd -- a required gate that could not
    # fail. It is now selfmod.record_smoke(), which imports the candidate in a
    # child process and must return a SHA-256 receipt over the bytes it loaded.
    # It lives in selfmod.py because the receipt has to be computed by the
    # recording process from the workspace, and never handed to the probe.
    commands = [("syntax", syntax), ("targeted", targeted), ("regression", regression)]
    if run["maintenance_authorized"]:
        if len(explicit_tests) > 1:
            try:
                security = validate_selfmod_test_command(explicit_tests[1])
            except ValueError as exc:
                security = _refusal_command(f"selfmod security test command refused: {exc}")
        else:
            security = _refusal_command("explicit protected security test required")
        commands.append(("security", security))
    return commands


def selfmod_tests_refusal(tests: Sequence[str] | None, label: str) -> str:
    """Return the ``refused /selfmod <label>: ...`` text for the first invalid test command, else ``""``."""
    for raw_test in (tests or ()):
        try:
            validate_selfmod_test_command(raw_test)
        except ValueError as exc:
            return "refused /selfmod %s: %s" % (label, exc)
    return ""
