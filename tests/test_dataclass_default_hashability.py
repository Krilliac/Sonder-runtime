"""Guard: dataclass field defaults must be accepted by Python 3.11.

Python 3.11 rejects a dataclass default whose class sets ``__hash__`` to None
(list, dict, set) and, because ``mappingproxy`` is only treated as hashable from
3.12, the 3.11 check also trips on ``MappingProxyType(...)``. 3.12 accepts
``MappingProxyType({})`` silently, so the break only shows on the declared
3.11 floor. This AST scan runs on any interpreter and rejects those defaults.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("sonder_runtime", "runtime", "scripts")
UNHASHABLE_CALLS = {
    "MappingProxyType", "types.MappingProxyType",
    "dict", "list", "set", "bytearray", "defaultdict", "collections.defaultdict",
    "deque", "collections.deque", "OrderedDict", "collections.OrderedDict",
    "Counter", "collections.Counter",
}


def _is_dataclass(node: ast.ClassDef) -> bool:
    return any("dataclass" in ast.unparse(d) for d in node.decorator_list)


def _is_classvar(annotation: ast.expr) -> bool:
    # dataclasses ignore ClassVar attributes, so their defaults are not fields.
    return "ClassVar" in ast.unparse(annotation)


def _unhashable_default(value: ast.expr) -> bool:
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    return isinstance(value, ast.Call) and ast.unparse(value.func) in UNHASHABLE_CALLS


def find_unhashable_defaults(root: Path = ROOT) -> list[str]:
    found: list[str] = []
    for name in SCAN_DIRS:
        for path in sorted((root / name).rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef) or not _is_dataclass(node):
                    continue
                for stmt in node.body:
                    if (
                        isinstance(stmt, ast.AnnAssign) and stmt.value is not None
                        and not _is_classvar(stmt.annotation) and _unhashable_default(stmt.value)
                    ):
                        found.append(f"{path.relative_to(root).as_posix()}:{stmt.lineno}: {ast.unparse(stmt)}")
    return found


def test_no_dataclass_field_default_is_unhashable():
    assert find_unhashable_defaults() == [], (
        "use field(default_factory=...) so the package imports on Python 3.11"
    )


def test_guard_detects_the_historic_pattern(tmp_path):
    pkg = tmp_path / "sonder_runtime"
    pkg.mkdir()
    (pkg / "m.py").write_text(
        "from dataclasses import dataclass\nfrom types import MappingProxyType\n\n"
        "@dataclass(frozen=True, slots=True)\nclass R:\n    p: dict = MappingProxyType({})\n",
        encoding="utf-8",
    )
    for other in SCAN_DIRS[1:]:
        (tmp_path / other).mkdir()
    assert len(find_unhashable_defaults(tmp_path)) == 1
