"""Architecture: production code never imports the test tree.

``tests/`` holds deliberately unsafe seams (for example
``tests/extension_signature_fixtures.accept_all_signatures_for_tests``).  If a
``sonder_runtime`` module imported one, a test-only shortcut would ship.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "sonder_runtime"
_DYNAMIC_IMPORTERS = {"import_module", "__import__"}


def _is_tests_module(name: str) -> bool:
    return name == "tests" or name.startswith("tests.")


def find_imports_of_tests(source: str) -> list[str]:
    """Return every reference to the ``tests`` package in ``source``."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend(f"import {alias.name}" for alias in node.names if _is_tests_module(alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module is not None and _is_tests_module(node.module):
                found.append(f"from {node.module} import ...")
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            first = node.args[0]
            if (
                name in _DYNAMIC_IMPORTERS and isinstance(first, ast.Constant)
                and isinstance(first.value, str) and _is_tests_module(first.value)
            ):
                found.append(f"{name}({first.value!r})")
    return found


@pytest.mark.parametrize("source", [
    "import tests\n",
    "import tests.extension_signature_fixtures as fixtures\n",
    "from tests.extension_signature_fixtures import accept_all_signatures_for_tests\n",
    "from tests import extension_signature_fixtures\n",
    "import importlib\nimportlib.import_module('tests.extension_signature_fixtures')\n",
    "__import__('tests')\n",
])
def test_scanner_detects_every_import_form(source):
    assert find_imports_of_tests(source)


@pytest.mark.parametrize("source", [
    "import testsuite\n",
    "from .tests import helper\n",
    "from sonder_runtime.tests_support import x\n",
    "name = 'tests.extension_signature_fixtures'\n",
])
def test_scanner_ignores_non_test_tree_names(source):
    assert find_imports_of_tests(source) == []


def test_no_sonder_runtime_module_imports_the_tests_package():
    modules = sorted(PACKAGE.rglob("*.py"))
    assert len(modules) > 100, "scanner found too few modules; the package path is wrong"
    offenders = {
        path.relative_to(ROOT).as_posix(): hits
        for path in modules
        if (hits := find_imports_of_tests(path.read_text(encoding="utf-8-sig")))
    }
    assert offenders == {}
