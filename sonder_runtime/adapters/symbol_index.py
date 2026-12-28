"""Bounded, read-only source symbol discovery for repository agents.

The index intentionally favors conservative declarations over parser-like
guessing. Python uses the standard-library AST; other supported languages use
anchored declaration patterns that never execute source or invoke toolchains.
"""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .filesystem import file_ops

HARD_MAX_FILES = 2_000
HARD_MAX_TOTAL_BYTES = 8_000_000
HARD_MAX_FILE_BYTES = 512_000
HARD_MAX_SYMBOLS = 10_000
HARD_MAX_DISCOVERY_ENTRIES = 50_000
HARD_MAX_ERRORS = 200

DEFAULT_MAX_FILES = 200
DEFAULT_MAX_TOTAL_BYTES = 2_000_000
DEFAULT_MAX_FILE_BYTES = 256_000
DEFAULT_MAX_SYMBOLS = 2_000

EXTENSION_LANGUAGES = {
    ".py": "python", ".pyw": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".c": "c", ".h": "cpp", ".cc": "cpp", ".cpp": "cpp",
    ".cxx": "cpp", ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp",
    ".cs": "csharp", ".rs": "rust", ".go": "go",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".dart": "dart", ".swift": "swift", ".zig": "zig",
    ".rb": "ruby", ".php": "php", ".lua": "lua",
    ".ex": "elixir", ".exs": "elixir", ".scala": "scala",
    ".hs": "haskell", ".ps1": "powershell", ".psm1": "powershell",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash",
    ".sql": "sql",
}
LANGUAGE_ALIASES = {
    "py": "python", "python": "python",
    "js": "javascript", "javascript": "javascript", "jsx": "javascript",
    "ts": "typescript", "typescript": "typescript", "tsx": "typescript",
    "c": "c", "cpp": "cpp", "c++": "cpp", "cc": "cpp",
    "csharp": "csharp", "c#": "csharp", "cs": "csharp",
    "rust": "rust", "rs": "rust", "go": "go", "golang": "go",
    "java": "java", "kotlin": "kotlin", "kt": "kotlin",
    "dart": "dart", "flutter": "dart",
    "swift": "swift", "zig": "zig",
    "ruby": "ruby", "rb": "ruby",
    "php": "php", "lua": "lua",
    "elixir": "elixir", "ex": "elixir", "exs": "elixir",
    "scala": "scala", "haskell": "haskell", "hs": "haskell",
    "powershell": "powershell", "pwsh": "powershell", "ps1": "powershell",
    "bash": "bash", "sh": "bash", "shell": "bash", "zsh": "bash",
    "sql": "sql", "sqlite": "sql",
}

_IDENT = r"[A-Za-z_$][A-Za-z0-9_$]*"
_JS_DECL = re.compile(
    rf"^\s*(?:(?:export\s+)?(?:default\s+)?(?:declare\s+)?)"
    rf"(async\s+function|function|class|interface|enum|namespace|type)\s+({_IDENT})\b"
)
_JS_ARROW = re.compile(
    rf"^\s*(?:(?:export\s+)?(?:declare\s+)?)"
    rf"(?:const|let|var)\s+({_IDENT})\s*(?::[^=]+)?=\s*(?:async\s*)?"
    rf"(?:\([^)]*\)|{_IDENT})\s*=>"
)
_C_TYPE = re.compile(
    r"^\s*(?:typedef\s+)?(class|struct|union|enum|namespace)\s+"
    r"(?:class\s+)?([A-Za-z_]\w*)\b"
)
_C_MACRO = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\b")
# The return type is a run of `name<args>? ` parts, and at most one part needs
# its own `<...>`: a single `<[^;{}()]*>` already spans from the first part's
# `<` to the last part's `>`.  Letting every part carry one gave the same text
# exponentially many splits to retry (CodeQL py/redos) without matching any
# more lines; the matched lines and captured names are unchanged.
_C_FUNCTION = re.compile(
    r"^\s*(?:template\s*<[^;{}]*>\s*)?"
    r"(?:[A-Za-z_]\w*(?:::\w+)*[\s*&]+)*[A-Za-z_]\w*(?:::\w+)*"
    r"(?:\s*<[^;{}()]*>[\s*&]+(?:[A-Za-z_]\w*(?:::\w+)*[\s*&]+)*|[\s*&]+)"
    r"([~A-Za-z_]\w*(?:::\w+)*)\s*\([^;{}]*\)\s*"
    r"(?:const\s*)?(?:noexcept(?:\([^)]*\))?\s*)?(?:->\s*[^;{]+\s*)?[;{]\s*$"
)
_CS_TYPE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|abstract|sealed|partial)\s+)*"
    r"(class|interface|struct|enum|record|namespace)\s+([A-Za-z_]\w*)\b"
)
_CS_METHOD = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|"
    r"async|sealed|extern|unsafe|partial|new)\s+)+"
    r"(?:[A-Za-z_]\w*(?:[.<>,?\[\]]|::)*)\s+([A-Za-z_]\w*)\s*\([^;{}]*\)"
)
_RUST_DECL = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+|async\s+|const\s+|extern\s+)*"
    r"(fn|struct|enum|trait|type|mod|union|static|const)\s+([A-Za-z_]\w*)\b"
)
_RUST_MACRO = re.compile(r"^\s*macro_rules!\s*([A-Za-z_]\w*)\b")
_GO_DECL = re.compile(
    r"^\s*(func|type|var|const)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\b"
)
_JAVA_TYPE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|abstract|sealed|non-sealed)\s+)*"
    r"(class|interface|enum|record)\s+([A-Za-z_]\w*)\b"
)
_JAVA_METHOD = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|abstract|synchronized|default)\s+)+"
    r"(?:[A-Za-z_]\w*(?:<[^;{}]*>)?(?:\[\])*)\s+([A-Za-z_]\w*)\s*\([^;{}]*\)"
)
_KOTLIN_DECL = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|open|abstract|sealed|data|inner|enum|suspend|inline|override)\s+)*"
    r"(class|interface|object|fun|typealias)\s+(?:<[^;{}]*>\s+)?([A-Za-z_]\w*)\b"
)
_DART_TYPE = re.compile(
    r"^\s*(?:(?:abstract|base|interface|final|sealed|mixin)\s+)*"
    r"(class|mixin|extension|enum|typedef)\s+([A-Za-z_]\w*)\b"
)
_DART_FUNC = re.compile(
    r"^(?:[A-Za-z_]\w*(?:<[^;{}]*>)?\??\s+)?([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:async\s*)?(?:\{|=>)"
)
_SWIFT_DECL = re.compile(
    r"^\s*(?:(?:public|private|fileprivate|internal|open|final|static|class|override|mutating|async)\s+)*"
    r"(class|struct|enum|protocol|actor|extension|func|typealias)\s+([A-Za-z_]\w*)\b"
)
_ZIG_FN = re.compile(r"^\s*(?:pub\s+)?(?:export\s+|inline\s+|extern\s+)?fn\s+([A-Za-z_]\w*)\b")
_ZIG_TYPE = re.compile(r"^\s*(?:pub\s+)?const\s+([A-Za-z_]\w*)\s*=\s*(?:packed\s+|extern\s+)?(struct|enum|union)\b")
_RUBY_DECL = re.compile(r"^\s*(module|class|def)\s+(?:self\.)?([A-Za-z_][\w:!?=]*)")
_PHP_DECL = re.compile(
    r"^\s*(?:(?:abstract|final|readonly|public|private|protected|static)\s+)*"
    r"(namespace|class|interface|trait|enum|function)\s+([A-Za-z_][\w\\]*)\b"
)
_LUA_FUNC = re.compile(r"^\s*(?:local\s+)?function\s+([A-Za-z_][\w.:]*)\s*\(")
_ELIXIR_DECL = re.compile(r"^\s*(defmodule|defprotocol|defstruct|defmacro|defmacrop|defp|def)\s+([A-Za-z_][\w.!?]*)")
_SCALA_DECL = re.compile(
    r"^\s*(?:(?:private|protected|override|abstract|final|sealed|case|implicit|lazy)\s+)*"
    r"(class|trait|object|enum|def|type)\s+([A-Za-z_]\w*)\b"
)
_HASKELL_TYPE = re.compile(r"^\s*(module|data|newtype|type|class)\s+([A-Z][\w.]*)")
_HASKELL_SIG = re.compile(r"^([a-z_][\w']*)\s*::\s*")
_PS_DECL = re.compile(r"^\s*(function|filter|class|enum)\s+([A-Za-z_][\w:-]*)\b", re.IGNORECASE)
_BASH_FUNC = re.compile(r"^\s*(?:function\s+([A-Za-z_]\w*)(?:\s*\(\s*\))?|([A-Za-z_]\w*)\s*\(\s*\)\s*\{?)")
_SQL_DECL = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?"
    r"(TABLE|VIEW|INDEX|TRIGGER|FUNCTION|PROCEDURE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\[\]\w.]+)",
    re.IGNORECASE,
)


def _bounded(value: Any, default: int, ceiling: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(ceiling, parsed))


def normalize_language(value: str) -> str:
    raw = str(value or "").strip().casefold()
    if not raw or raw in {"auto", "all", "*"}:
        return ""
    try:
        return LANGUAGE_ALIASES[raw]
    except KeyError as exc:
        allowed = ", ".join(sorted(set(LANGUAGE_ALIASES.values())))
        raise ValueError(f"unsupported language {value!r}; use auto or one of: {allowed}") from exc


_language_filter = normalize_language


def _is_reparse(path: Path) -> bool:
    """Any symlink or reparse point, as the pre-relocation indexer refused them."""
    try:
        if path.is_symlink():
            return True
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _opened_handle_path(fd: int) -> Path:
    """Return the path of the already-open handle, or fail closed."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel32.GetFinalPathNameByHandleW
        function.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
        function.restype = ctypes.c_uint32
        needed = function(handle, None, 0, 0)
        if not needed:
            raise OSError(ctypes.get_last_error(), "could not resolve opened file handle")
        buffer = ctypes.create_unicode_buffer(needed + 1)
        if not function(handle, buffer, len(buffer), 0):
            raise OSError(ctypes.get_last_error(), "could not resolve opened file handle")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value)
    for link in (f"/proc/self/fd/{fd}", f"/dev/fd/{fd}"):
        try:
            value = os.readlink(link)
        except OSError:
            continue
        if value.endswith(" (deleted)"):
            raise PermissionError("opened source was deleted during validation")
        return Path(value)
    raise PermissionError("platform cannot validate an opened file handle")


@contextlib.contextmanager
def _open_guarded_binary(
    path: Path,
    extra_roots: str,
    *,
    file_guard: Callable[[str], str] | None = None,
) -> Iterator[Any]:
    """Open without following a replacement link and validate the handle."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        class FileAttributeTagInfo(ctypes.Structure):
            _fields_ = [("attributes", ctypes.c_uint32), ("reparse_tag", ctypes.c_uint32)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        create.restype = ctypes.c_void_p
        raw_handle = create(
            str(path), 0x80000000, 0x00000001 | 0x00000002 | 0x00000004,
            None, 3, 0x00200000 | 0x08000000, None,
        )
        invalid = ctypes.c_void_p(-1).value
        if raw_handle == invalid:
            raise OSError(ctypes.get_last_error(), "could not open guarded source")
        info = FileAttributeTagInfo()
        get_info = kernel32.GetFileInformationByHandleEx
        get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        get_info.restype = ctypes.c_int
        if not get_info(raw_handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(raw_handle)
            raise OSError(ctypes.get_last_error(), "could not inspect guarded source")
        if info.attributes & 0x00000400:
            kernel32.CloseHandle(raw_handle)
            raise PermissionError("replacement symlink or junction is not indexed")
        try:
            fd = msvcrt.open_osfhandle(raw_handle, flags)
        except Exception:
            kernel32.CloseHandle(raw_handle)
            raise
    else:
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise PermissionError("opened source is not a regular file")
        handle_path = str(_opened_handle_path(fd))
        if file_guard is not None:
            actual = Path(file_guard(handle_path))
        else:
            actual = file_ops.resolve_repository_read_path(
                handle_path, allow_workspace_root=False,
                reject_sensitive=True, extra_roots=extra_roots,
            )
        current = actual.stat(follow_symlinks=False)
        if not os.path.samestat(opened, current):
            raise PermissionError("source changed while validating its opened handle")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            yield handle
    finally:
        os.close(fd)


def _requested_path(path: str) -> Path:
    candidate = Path(str(path or ".")).expanduser()
    if not candidate.is_absolute():
        candidate = file_ops.workspace_root() / candidate
    return candidate.absolute()


def _reject_symlinked_root(path: str) -> None:
    requested = _requested_path(path)
    if _is_reparse(requested):
        raise PermissionError("symbol index root may not be a symlink or junction")
    lexical = os.path.normcase(os.path.normpath(os.path.abspath(str(requested))))
    physical = os.path.normcase(os.path.normpath(os.path.realpath(str(requested))))
    if lexical != physical:
        raise PermissionError("symbol index root traverses a symlink or junction")


def _matches_glob(relative: str, pattern: str) -> bool:
    relative = relative.replace("\\", "/")
    name = relative.rsplit("/", 1)[-1]
    patterns = [pattern]
    if pattern.startswith("**/"):
        patterns.append(pattern[3:])
    return any(
        fnmatch.fnmatchcase(relative, candidate)
        or fnmatch.fnmatchcase(name, candidate)
        for candidate in patterns
    )


def _iter_source_files(root: Path, pattern: str) -> Iterator[tuple[Any, ...]]:
    """Yield deterministic candidates without following links or reparse points."""
    if root.is_file():
        if _matches_glob(root.name, pattern):
            yield root, root.name, 1
        return
    stack = [(root, "")]
    discovered = 0
    while stack:
        directory, prefix = stack.pop()
        try:
            entries = []
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    discovered += 1
                    if discovered > HARD_MAX_DISCOVERY_ENTRIES:
                        yield None, "", discovered, "__DISCOVERY_LIMIT__"
                        return
                    entries.append(entry)
            entries.sort(key=lambda entry: (entry.name.casefold(), entry.name))
        except OSError as exc:
            yield None, prefix or ".", discovered, f"could not scan directory: {exc}"
            continue
        child_dirs = []
        for entry in entries:
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            child = Path(entry.path)
            try:
                if entry.is_symlink() or _is_reparse(child):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() in file_ops.SENSITIVE_READ_DIRECTORIES:
                        continue
                    child_dirs.append((child, relative))
                elif entry.is_file(follow_symlinks=False) and _matches_glob(relative, pattern):
                    yield child, relative.replace("\\", "/"), discovered
            except OSError:
                yield None, relative.replace("\\", "/"), discovered, "could not inspect entry"
        stack.extend(reversed(child_dirs))


def _ast_node_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _collect_python_calls(node: ast.AST) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            callee = _ast_node_name(child.func)
            if callee and callee not in seen:
                seen.add(callee)
                names.append(callee)
    return tuple(names)


def _python_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = [arg.arg for arg in node.args.posonlyargs] + [arg.arg for arg in node.args.args]
    if node.args.vararg is not None:
        args.append(f"*{node.args.vararg.arg}")
    args.extend(arg.arg for arg in node.args.kwonlyargs)
    if node.args.kwarg is not None:
        args.append(f"**{node.args.kwarg.arg}")
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({', '.join(args)})"


def _module_python_imports(tree: ast.Module) -> tuple[str, ...]:
    imports: list[str] = []
    seen: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name and alias.name not in seen:
                    seen.add(alias.name)
                    imports.append(alias.name)
        elif isinstance(stmt, ast.ImportFrom):
            base = stmt.module or ""
            if base and base not in seen:
                seen.add(base)
                imports.append(base)
            for alias in stmt.names:
                if alias.name and alias.name != "*" and alias.name not in seen:
                    seen.add(alias.name)
                    imports.append(alias.name)
    return tuple(imports)


class _PythonSymbols(ast.NodeVisitor):
    def __init__(
        self,
        limit: int,
        *,
        include_relations: bool = False,
        module_imports: tuple[str, ...] = (),
    ):
        self.scope: list[str] = []
        self.scope_kinds: list[str] = []
        self.class_bases: list[tuple[str, ...]] = []
        self.symbols: list[dict[str, Any]] = []
        self.limit = limit
        self.overflow = False
        self._include_relations = include_relations
        self._module_imports = module_imports

    def _record(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
        kind: str,
        *,
        signature: str = "",
        inheritance: tuple[str, ...] = (),
        calls: tuple[str, ...] = (),
    ) -> None:
        if len(self.symbols) >= self.limit:
            self.overflow = True
            return
        name = str(getattr(node, "name", ""))
        qualified = ".".join([*self.scope, name])
        row: dict[str, Any] = {
            "line": int(getattr(node, "lineno", 1)),
            "column": int(getattr(node, "col_offset", 0)) + 1,
            "kind": kind,
            "name": qualified,
        }
        if self._include_relations:
            row["signature"] = signature
            row["imports"] = self._module_imports
            row["inheritance"] = inheritance
            row["calls"] = calls
        self.symbols.append(row)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = (
            tuple(name for name in (_ast_node_name(base) for base in node.bases) if name)
            if self._include_relations
            else ()
        )
        sig = (
            (f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}")
            if self._include_relations
            else ""
        )
        self._record(node, "class", signature=sig, inheritance=bases)
        self.scope.append(node.name)
        self.scope_kinds.append("class")
        self.class_bases.append(bases)
        self.generic_visit(node)
        self.class_bases.pop()
        self.scope_kinds.pop()
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        in_class = bool(self.scope_kinds and self.scope_kinds[-1] == "class")
        self._record(
            node,
            "method" if in_class else "function",
            signature=_python_signature(node) if self._include_relations else "",
            inheritance=self.class_bases[-1] if (self._include_relations and in_class) else (),
            calls=_collect_python_calls(node) if self._include_relations else (),
        )
        self.scope.append(node.name)
        self.scope_kinds.append("function")
        self.generic_visit(node)
        self.scope_kinds.pop()
        self.scope.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        in_class = bool(self.scope_kinds and self.scope_kinds[-1] == "class")
        self._record(
            node,
            "async_method" if in_class else "async_function",
            signature=_python_signature(node) if self._include_relations else "",
            inheritance=self.class_bases[-1] if (self._include_relations and in_class) else (),
            calls=_collect_python_calls(node) if self._include_relations else (),
        )
        self.scope.append(node.name)
        self.scope_kinds.append("function")
        self.generic_visit(node)
        self.scope_kinds.pop()
        self.scope.pop()


def extract_python_symbols(
    text: str, limit: int, *, include_relations: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    tree = ast.parse(text)
    imports = _module_python_imports(tree) if include_relations else ()
    visitor = _PythonSymbols(limit, include_relations=include_relations, module_imports=imports)
    visitor.visit(tree)
    return visitor.symbols, visitor.overflow


_python_symbols = extract_python_symbols


def extract_regex_symbols(
    text: str, language: str, limit: int, *, include_signature: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    symbols: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str, str]] = set()
    for line_number, line in enumerate(text.splitlines(), 1):
        candidates: list[tuple[str, str, int]] = []
        if language in {"javascript", "typescript"}:
            match = _JS_DECL.match(line)
            if match:
                raw_kind = match.group(1).replace(" ", "_")
                candidates.append((raw_kind, match.group(2), match.start(2) + 1))
            match = _JS_ARROW.match(line)
            if match:
                candidates.append(("function", match.group(1), match.start(1) + 1))
        elif language in {"c", "cpp"}:
            match = _C_TYPE.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            match = _C_MACRO.match(line)
            if match:
                candidates.append(("macro", match.group(1), match.start(1) + 1))
            match = _C_FUNCTION.match(line)
            if match:
                name = match.group(1)
                if name.rsplit("::", 1)[-1] not in {"if", "for", "while", "switch", "catch"}:
                    candidates.append(("function", name, match.start(1) + 1))
        elif language == "csharp":
            match = _CS_TYPE.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            match = _CS_METHOD.match(line)
            if match:
                candidates.append(("method", match.group(1), match.start(1) + 1))
        elif language == "rust":
            match = _RUST_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            match = _RUST_MACRO.match(line)
            if match:
                candidates.append(("macro", match.group(1), match.start(1) + 1))
        elif language == "go":
            match = _GO_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "java":
            match = _JAVA_TYPE.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            else:
                match = _JAVA_METHOD.match(line)
                if match and match.group(1) not in {"if", "for", "while", "switch", "catch"}:
                    candidates.append(("method", match.group(1), match.start(1) + 1))
        elif language == "kotlin":
            match = _KOTLIN_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "dart":
            match = _DART_TYPE.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            else:
                match = _DART_FUNC.match(line)
                if match and match.group(1) not in {"if", "for", "while", "switch", "catch", "return"}:
                    candidates.append(("function", match.group(1), match.start(1) + 1))
        elif language == "swift":
            match = _SWIFT_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "zig":
            match = _ZIG_FN.match(line)
            if match:
                candidates.append(("fn", match.group(1), match.start(1) + 1))
            match = _ZIG_TYPE.match(line)
            if match:
                candidates.append((match.group(2), match.group(1), match.start(1) + 1))
        elif language == "ruby":
            match = _RUBY_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "php":
            match = _PHP_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "lua":
            match = _LUA_FUNC.match(line)
            if match:
                candidates.append(("function", match.group(1), match.start(1) + 1))
        elif language == "elixir":
            match = _ELIXIR_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "scala":
            match = _SCALA_DECL.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
        elif language == "haskell":
            match = _HASKELL_TYPE.match(line)
            if match:
                candidates.append((match.group(1), match.group(2), match.start(2) + 1))
            else:
                match = _HASKELL_SIG.match(line)
                if match:
                    candidates.append(("function", match.group(1), match.start(1) + 1))
        elif language == "powershell":
            match = _PS_DECL.match(line)
            if match:
                candidates.append((match.group(1).lower(), match.group(2), match.start(2) + 1))
        elif language == "bash":
            match = _BASH_FUNC.match(line)
            if match:
                name = match.group(1) or match.group(2)
                col = (match.start(1) if match.group(1) else match.start(2)) + 1
                if name:
                    candidates.append(("function", name, col))
        elif language == "sql":
            match = _SQL_DECL.match(line)
            if match:
                candidates.append((match.group(1).lower(), match.group(2).strip('`[]"'), match.start(2) + 1))
        for kind, name, column in candidates:
            key = (line_number, column, kind, name)
            if key not in seen:
                if len(symbols) >= limit:
                    return symbols, True
                seen.add(key)
                row: dict[str, Any] = {
                    "line": line_number, "column": column,
                    "kind": kind, "name": name,
                }
                if include_signature:
                    row["signature"] = line.strip()[:200]
                symbols.append(row)
    return symbols, False


_regex_symbols = extract_regex_symbols


def index_repository(
    path: str = ".",
    *,
    glob: str = "*",
    language: str = "",
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_symbols: int = DEFAULT_MAX_SYMBOLS,
    extra_roots: str = "",
    include_digests: bool = False,
    include_relations: bool = False,
    root_guard: Callable[[str], str] | None = None,
    file_guard: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Return a deterministic, bounded symbol index for one guarded path."""
    raw_path = file_ops.reject_network_path(str(path or "."))
    pattern = str(glob or "*").strip() or "*"
    selected_language = normalize_language(language)
    limits = {
        "max_files": _bounded(max_files, DEFAULT_MAX_FILES, HARD_MAX_FILES),
        "max_total_bytes": _bounded(
            max_total_bytes, DEFAULT_MAX_TOTAL_BYTES, HARD_MAX_TOTAL_BYTES
        ),
        "max_file_bytes": _bounded(
            max_file_bytes, DEFAULT_MAX_FILE_BYTES, HARD_MAX_FILE_BYTES
        ),
        "max_symbols": _bounded(max_symbols, DEFAULT_MAX_SYMBOLS, HARD_MAX_SYMBOLS),
    }
    _reject_symlinked_root(raw_path)
    if root_guard is not None:
        root = Path(root_guard(raw_path))
    else:
        root = file_ops.resolve_repository_read_path(
            raw_path, allow_workspace_root=True, reject_sensitive=True,
            extra_roots=extra_roots,
        )
    if not root.exists():
        raise FileNotFoundError(f"symbol index path not found: {root}")
    if not (root.is_dir() or root.is_file()):
        raise ValueError(f"symbol index path is not a file or directory: {root}")

    result: dict[str, Any] = {
        "root": str(root), "glob": pattern,
        "language": selected_language or "auto", "limits": limits,
        "files": 0, "bytes": 0, "symbols": [], "errors": [],
        "truncated": False, "truncation_reasons": [],
    }

    def truncate(reason: str) -> None:
        result["truncated"] = True
        if reason not in result["truncation_reasons"]:
            result["truncation_reasons"].append(reason)

    def add_error(relative: str, error: str) -> bool:
        if len(result["errors"]) >= HARD_MAX_ERRORS:
            truncate("max_errors")
            return False
        result["errors"].append({"path": relative, "error": error})
        return True

    with file_ops.read_policy_snapshot():
        for item in _iter_source_files(root, pattern):
            if len(item) == 4:
                candidate, relative, _, error = item
                if error == "__DISCOVERY_LIMIT__":
                    truncate("max_discovery_entries")
                    break
                if not add_error(relative, error):
                    break
                continue
            candidate, relative, _ = item
            detected = EXTENSION_LANGUAGES.get(candidate.suffix.casefold(), "")
            if not detected or (selected_language and detected != selected_language):
                continue
            if result["files"] >= limits["max_files"]:
                truncate("max_files")
                break
            result["files"] += 1
            try:
                if file_guard is not None:
                    guarded = Path(file_guard(str(candidate)))
                else:
                    guarded = file_ops.resolve_repository_read_path(
                        str(candidate), allow_workspace_root=False, reject_sensitive=True,
                        extra_roots=extra_roots,
                    )
                if _is_reparse(candidate):
                    raise PermissionError("symlink or junction is not indexed")
                size = guarded.stat().st_size
                if size > limits["max_file_bytes"]:
                    if not add_error(
                        relative,
                        f"file exceeds max_file_bytes ({size} > {limits['max_file_bytes']})",
                    ):
                        break
                    continue
                if result["bytes"] + size > limits["max_total_bytes"]:
                    truncate("max_total_bytes")
                    break
                remaining_bytes = limits["max_total_bytes"] - result["bytes"]
                read_limit = min(limits["max_file_bytes"], remaining_bytes)
                with _open_guarded_binary(guarded, extra_roots, file_guard=file_guard) as handle:
                    payload = handle.read(read_limit)
                    observed_size = os.fstat(handle.fileno()).st_size
                if observed_size > limits["max_file_bytes"]:
                    if not add_error(relative, "file grew beyond max_file_bytes while reading"):
                        break
                    continue
                if observed_size > remaining_bytes:
                    truncate("max_total_bytes")
                    break
                result["bytes"] += len(payload)
                text = payload.decode("utf-8-sig")
                remaining_symbols = limits["max_symbols"] - len(result["symbols"])
                if remaining_symbols <= 0:
                    truncate("max_symbols")
                    break
                extracted, overflow = (
                    extract_python_symbols(
                        text, remaining_symbols, include_relations=include_relations,
                    )
                    if detected == "python"
                    else extract_regex_symbols(
                        text, detected, remaining_symbols, include_signature=include_relations,
                    )
                )
            except SyntaxError as exc:
                if not add_error(
                    relative,
                    f"syntax error at line {exc.lineno or '?'}: {exc.msg or 'invalid Python'}",
                ):
                    break
                continue
            except UnicodeDecodeError as exc:
                if not add_error(relative, f"invalid UTF-8 at byte {exc.start}"):
                    break
                continue
            except (OSError, PermissionError, ValueError) as exc:
                if not add_error(relative, str(exc)):
                    break
                continue
            digest = hashlib.sha256(payload).hexdigest() if include_digests else ""
            for symbol in extracted:
                row = {"path": relative, "language": detected, **symbol}
                if include_digests:
                    row["sha256"] = digest
                result["symbols"].append(row)
            if overflow:
                truncate("max_symbols")
                break
    return result


def rerank_symbols(
    data: dict[str, Any],
    query: str,
    *,
    top_k: int | None = None,
) -> dict[str, Any]:
    """Rerank already-authorized symbol rows using pure-CPU R3 hybrid RRF.

    Leaves ``data`` untouched when ``query`` is empty. Shortlists at most 256
    candidates and returns a shallow copy without logging raw query text.
    """
    cleaned = query.strip() if isinstance(query, str) else ""
    if not cleaned:
        return data
    if top_k is None:
        effective_top_k = 32
    elif isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 256:
        raise ValueError("top_k must be an integer within 1..256")
    else:
        effective_top_k = top_k
    from ..domain.symbol_reranker import MAX_SHORTLIST, SymbolReranker

    rows = list(data.get("symbols") or ())
    if not rows:
        out = dict(data)
        out["rerank"] = {"arm": "R3_hybrid_rrf_bm25f_plus_q8", "top_k": effective_top_k, "candidates": 0}
        return out
    prepared = [
        {
            "id": f"{row.get('path', '')}:{row.get('line', 0)}:{row.get('column', 0)}:{row.get('name', '')}",
            "name": str(row.get("name", "")),
            "signature": str(row.get("signature", "")),
            "path": str(row.get("path", "")),
            "context": str(row.get("kind", "")),
        }
        for row in rows
    ]
    reranker = SymbolReranker(prepared, query=cleaned, max_candidates=MAX_SHORTLIST)
    pool = reranker.pool(cleaned, MAX_SHORTLIST)
    ranked_idx = reranker.rank_indices(
        cleaned, arm=3, candidate_indices=pool, top_k=effective_top_k
    )
    out = dict(data)
    out["symbols"] = [rows[idx] for idx in ranked_idx]
    out["rerank"] = {
        "arm": "R3_hybrid_rrf_bm25f_plus_q8",
        "top_k": effective_top_k,
        "candidates": len(pool),
    }
    return out


def format_index(data: dict[str, Any]) -> str:
    """Render stable line-oriented output suitable for tool observations."""
    limits = data["limits"]
    truncation = f" ({','.join(data['truncation_reasons'])})" if data["truncation_reasons"] else ""
    lines = [
        "repository symbol index",
        f"  root: {data['root']}",
        f"  filters: glob={data['glob']} language={data['language']}",
        (
            f"  limits: files={limits['max_files']} total_bytes={limits['max_total_bytes']} "
            f"file_bytes={limits['max_file_bytes']} symbols={limits['max_symbols']}"
        ),
        (
            f"  scanned: files={data['files']} bytes={data['bytes']} "
            f"symbols={len(data['symbols'])} errors={len(data['errors'])}"
        ),
        f"  truncated: {'yes' if data['truncated'] else 'no'}{truncation}",
    ]
    rerank_meta = data.get("rerank")
    if isinstance(rerank_meta, dict):
        lines.append(
            f"  rerank: {rerank_meta['arm']} (top_k={rerank_meta['top_k']}, candidates={rerank_meta['candidates']})"
        )
    lines.append("symbols:")
    if data["symbols"]:
        lines.extend(
            "{path}:{line}:{column} {kind} {name} [{language}]".format(**row)
            for row in data["symbols"]
        )
        lines[-len(data["symbols"]):] = [f"  {line}" for line in lines[-len(data["symbols"]):]]
    else:
        lines.append("  (none)")
    if data["errors"]:
        lines.append("errors:")
        lines.extend(f"  {row['path']}: {row['error']}" for row in data["errors"])
    return "\n".join(lines)


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_SYMBOLS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "EXTENSION_LANGUAGES",
    "HARD_MAX_DISCOVERY_ENTRIES",
    "HARD_MAX_ERRORS",
    "HARD_MAX_FILES",
    "HARD_MAX_FILE_BYTES",
    "HARD_MAX_SYMBOLS",
    "HARD_MAX_TOTAL_BYTES",
    "LANGUAGE_ALIASES",
    "extract_python_symbols",
    "extract_regex_symbols",
    "format_index",
    "index_repository",
    "rerank_symbols",
    "normalize_language",
]
