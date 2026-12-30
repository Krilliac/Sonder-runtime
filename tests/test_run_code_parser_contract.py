"""Contract tests for runnable fence and unfenced Python extraction in grounding."""
from __future__ import annotations

import grounding
import pytest


@pytest.mark.parametrize(
    "text",
    [
        "```python\nprint('ok')\n```",
        "~~~python\nprint('ok')\n~~~",
        "````python\nprint('ok')\n````",
        "````python\nprint('ok')\n``````",
        "``` python   \nprint('ok')\n```   ",
        "```PYTHON3 file=example.py\nprint('ok')\n```",
        "   ```python\n   print('ok')\n   ```\t",
        "before\r\n  ~~~ python\r\n  print('ok')\r\n  ~~~\r\nafter",
    ],
)
def test_fence_variants_are_runnable(text):
    assert grounding.extract_runnable_code_block(text) == {
        "language": "python", "code": "print('ok')",
    }


def test_indented_fence_preserves_python_nesting():
    text = "  ```python\n  def f(x):\n      return x + 1\n  print(f(2))\n  ```"
    assert grounding.extract_runnable_code_block(text)["code"] == (
        "def f(x):\n    return x + 1\nprint(f(2))"
    )


def test_fence_delimiter_inside_string_is_not_a_closer():
    text = '```python\nprint("```")\n```'
    assert grounding.extract_runnable_code_block(text)["code"] == 'print("```")'


@pytest.mark.parametrize("separator", ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_unicode_and_control_separators_inside_code_are_preserved(separator):
    code = f'print("left{separator}right")'
    text = f"```python\n{code}\n```"
    assert grounding.extract_runnable_code_block(text)["code"] == code
    assert grounding.extract_code_block(text) == code
    assert grounding.extract_runnable_code_block(code)["code"] == code


@pytest.mark.parametrize("newline", ["\r", "\n", "\r\n"])
def test_only_markdown_line_endings_split_fence_lines(newline):
    text = newline.join(["~~~python", "print(1)", "print(2)", "~~~"])
    assert grounding.extract_runnable_code_block(text)["code"] == "print(1)\nprint(2)"


def test_shorter_fence_is_code_inside_longer_fence():
    text = "````python\nprint(1)\n```\nprint(2)\n````"
    assert grounding.extract_runnable_code_block(text)["code"] == "print(1)\n```\nprint(2)"


@pytest.mark.parametrize(
    "text",
    [
        "```python\nprint(1)\n~~~",
        "````python\nprint(1)\n```",
        "```python\nprint(1)",
        "~~~~python\nprint(1)\n~~~",
        "inline ```python\nprint(1)\n```",
        "```python`invalid\nprint(1)\n```",
    ],
)
def test_incomplete_or_invalid_fence_is_not_unfenced_fallback(text):
    assert grounding.extract_runnable_code_block(text) is None


def test_latest_recognized_language_still_wins():
    text = "```python\nprint(1)\n```\n~~~js\nconsole.log(2)\n~~~\n```text\nnotes\n```"
    assert grounding.extract_runnable_code_block(text) == {
        "language": "javascript", "code": "console.log(2)",
    }


def test_explicit_fence_still_preferred_over_later_bare_fence():
    text = "~~~python\nprint(1)\n~~~\n```\nprint(2)\n```"
    assert grounding.extract_runnable_code_block(text)["code"] == "print(1)"


def test_last_bare_fence_is_used_when_no_language_fence():
    text = "```\nprint(1)\n```\n~~~\nprint(2)\n~~~"
    assert grounding.extract_runnable_code_block(text)["code"] == "print(2)"


@pytest.mark.parametrize(
    "code",
    [
        "print('hello')",
        "value = 3\nprint(value)",
        "import math\nprint(math.sqrt(9))",
        "from math import sqrt\nprint(sqrt(9))",
        "def twice(x):\n    return x * 2\nprint(twice(4))",
        "class Example:\n    pass\nprint(Example())",
        "for number in range(3):\n    print(number)",
        "# complete response, including its comment\nprint('hello')",
        "assert 2 + 2 == 4",
        '"""Example module."""\nprint("hello")',
        '"""Example module.\n\nMore documentation."""\nvalue = 3',
    ],
)
def test_complete_unfenced_python_response(code):
    assert grounding.extract_runnable_code_block(code) == {
        "language": "python", "code": code,
    }


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "no code here, just words",
        "Thanks",
        "Here is code:\nprint(1)",
        "print(1)\nHope this helps!",
        "Here_is_code\nprint(1)",
        "This is fine\nprint(1)",
        "'just quoted prose'",
        '"""Docstring only."""',
        '"""Docstring."""\n"""Second prose block."""\nprint(1)',
        'print(1)\n"Trailing prose"',
        'b"Not a module docstring"\nprint(1)',
        '"""Docstring."""\nconsole.log("no Python signature")',
        "42",
        "# a comment alone",
        "console.log('javascript is not inferred as Python')",
        "python game.py",
        "py -3 game.py",
        "pip install example",
        "/run python game.py",
        "$ python game.py",
        "return 5",
        "break",
        "print('incomplete'",
    ],
)
def test_unfenced_prose_shell_and_incomplete_code_are_refused(text):
    assert grounding.extract_runnable_code_block(text) is None


@pytest.mark.parametrize("language", ["text", "lean", "unknown"])
def test_nonrunnable_fence_does_not_get_python_fallback(language):
    text = f"```{language}\nprint(1)\n```"
    assert grounding.extract_runnable_code_block(text) is None


def test_python_fallback_is_bounded():
    assert grounding.extract_runnable_code_block("#" * (256 * 1024) + "\nprint(1)") is None


def test_fenced_only_extractor_preserves_training_contract():
    assert grounding.extract_code_block("print(1)") is None
    assert grounding.extract_code_block("~~~python3\nprint(1)\n~~~") == "print(1)"
    text = "~~~python\nprint(1)\n~~~\n```js\nconsole.log(2)\n```"
    assert grounding.extract_code_block(text) == "print(1)"
    assert grounding.extract_code_block(text, "js") == "console.log(2)"


def test_bare_shell_fence_still_refused():
    text = "~~~\npython game.py\n~~~"
    assert grounding.extract_runnable_code_block(text) is None
    assert grounding.extract_code_block(text) is None


def test_project_file_metadata_survives_shared_fence_parser():
    text = (
        "~~~python file=src/main.py\nprint(1)\n~~~\n"
        "````js\n// file: src/main.js\nconsole.log(2)\n````"
    )
    assert grounding.extract_project_files(text) == [
        {"path": "src/main.py", "content": "print(1)"},
        {"path": "src/main.js", "content": "console.log(2)"},
    ]
