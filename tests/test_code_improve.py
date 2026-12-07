"""The guards that make single-function improvement safe.

Each rejection test pins a failure that was measured slipping through a green
test suite during the self-modification work; see code_improve for the origin
of each rule.
"""
import ast

import code_improve as ci


_MODULE = '''\
import os


def alpha(x):
    return x + 1


def beta(value, default):
    if not value:
        return int(default)
    return value


def gamma(schema):
    expected = schema.get("type", "any")
    return expected
'''


def test_list_and_extract_functions():
    assert ci.list_functions(_MODULE) == ["alpha", "beta", "gamma"]
    fn = ci.extract_function(_MODULE, "beta")
    assert fn.startswith("def beta(value, default):")
    assert "return int(default)" in fn
    assert ci.extract_function(_MODULE, "nope") is None


def test_splice_replaces_one_function_and_keeps_neighbours():
    reply = "def alpha(x):\n    # clamp negatives\n    return max(0, x + 1)\n"
    out = ci.splice_function(_MODULE, reply)
    assert out is not None
    ast.parse(out)  # must still parse
    assert "return max(0, x + 1)" in out
    assert "def beta(value, default):" in out
    assert "def gamma(schema):" in out


def test_splice_rejects_a_function_the_module_does_not_have():
    assert ci.splice_function(_MODULE, "def invented(z):\n    return z\n") is None
    assert ci.splice_function(_MODULE, "just prose, no def") is None


def test_splice_handles_a_multiline_signature():
    module = "def f(\n    a,\n    b,\n):\n    return a + b\n\n\nX = 1\n"
    reply = "def f(\n    a,\n    b,\n):\n    return a - b\n"
    out = ci.splice_function(module, reply)
    ast.parse(out)
    assert "return a - b" in out and "X = 1" in out and "return a + b" not in out


def _ask(reply):
    return lambda prompt, tier: reply


def test_improve_accepts_a_genuine_guard():
    reply = (
        "def gamma(schema):\n"
        "    expected = schema.get(\"type\", \"any\")\n"
        "    if not isinstance(expected, str):\n"
        "        expected = \"any\"\n"
        "    return expected\n"
    )
    res = ci.improve_function(_MODULE, "gamma", _ask(reply))
    assert res["ok"], res["reason"]
    ast.parse(res["edited"])
    assert res["diff"]
    assert "isinstance" in res["edited"]


def test_improve_rejects_a_comment_only_change():
    reply = "def alpha(x):\n    return x + 1  # add one\n"
    res = ci.improve_function(_MODULE, "alpha", _ask(reply))
    assert not res["ok"]
    assert "comment-only" in res["reason"]


def test_improve_rejects_a_rewritten_return_contract_change():
    reply = "def beta(value, default):\n    if not value:\n        return None\n    return value\n"
    res = ci.improve_function(_MODULE, "beta", _ask(reply))
    assert not res["ok"]
    assert "contract change" in res["reason"]


def test_improve_rejects_a_defaulted_get_turned_strict():
    reply = (
        "def gamma(schema):\n"
        "    if \"type\" not in schema:\n"
        "        raise KeyError(\"type\")\n"
        "    return schema[\"type\"]\n"
    )
    res = ci.improve_function(_MODULE, "gamma", _ask(reply))
    assert not res["ok"]
    # Either the raise-rewrite or the defaulted-get guard may fire first; both
    # are correct rejections of the same contract change.
    assert "contract" in res["reason"] or "defaulted" in res["reason"]


def test_improve_rejects_a_deletion():
    reply = "def beta(value, default):\n    pass\n"
    res = ci.improve_function(_MODULE, "beta", _ask(reply))
    assert not res["ok"]
    assert "deletion" in res["reason"]


def test_improve_rejects_a_net_new_print():
    reply = "def alpha(x):\n    print(x)\n    return x + 1\n"
    res = ci.improve_function(_MODULE, "alpha", _ask(reply))
    assert not res["ok"]
    assert "print()" in res["reason"]


def test_improve_treats_a_model_error_string_as_failure_not_code():
    res = ci.improve_function(_MODULE, "alpha",
                              _ask("ERROR: no model produced an answer."))
    assert not res["ok"]
    assert "model unavailable" in res["reason"]


def test_improve_reports_a_missing_function():
    res = ci.improve_function(_MODULE, "missing", _ask("whatever"))
    assert not res["ok"]
    assert "no top-level function" in res["reason"]


def test_splice_rejects_multiple_top_level_definitions_and_invalid_syntax():
    planted = "def alpha(x):\n    return x + 1\n\n\ndef planted():\n    pass\n"
    assert ci.splice_function(_MODULE, planted) is None
    assert ci.splice_function(_MODULE, "def alpha(x)\n    return x\n") is None


def test_signature_parenthesis_in_string_does_not_delete_neighbour():
    module = 'def f(x="("):\n    return x\n\n\ndef g():\n    return 2\n'
    reply = 'def f(x="("):\n    if x is None:\n        x = ""\n    return x\n'
    out = ci.splice_function(module, reply)
    assert out is not None
    ast.parse(out)
    assert "def g():" in out


def test_internal_fence_line_is_not_removed_and_hash_strings_are_code():
    fenced = 'def f():\n    return """alpha\n```\nomega"""\n'
    assert "```" in ci.strip_fences(fenced)
    assert ci.diff_objection('def f():\n    return "#old"\n',
                             'def f():\n    return "#new"\n') != "comment-only change (the code is unchanged)"


def test_form_feed_before_target_does_not_corrupt_extract_or_splice():
    module = "import os\n\x0c\ndef f(x):\n    y = x + 1\n    return y\n\n\ndef g():\n    return 2\n"
    assert ci.extract_function(module, "f") == "def f(x):\n    y = x + 1\n    return y\n"
    out = ci.splice_function(module, "def f(x):\n    return x + 2\n")
    assert out == "import os\n\x0c\ndef f(x):\n    return x + 2\n\n\ndef g():\n    return 2\n"
    ast.parse(out)


def test_unicode_line_separators_do_not_shift_splice_indices():
    module = "S = 'a\u2028b'\n\n\ndef f():\n    return 1\n"
    out = ci.splice_function(module, "def f():\n    return 2\n")
    assert out == "S = 'a\u2028b'\n\n\ndef f():\n    return 2\n"


def test_identical_reply_reproduces_the_source_exactly():
    beta = "def beta(value, default):\n    if not value:\n        return int(default)\n    return value\n"
    assert ci.splice_function(_MODULE, beta) == _MODULE
    no_eol = "def f():\n    return 1"
    assert ci.splice_function(no_eol, "def f():\n    return 1") == no_eol
    crlf = "X = 1\r\n\r\n\r\ndef f():\r\n    return 1\r\n"
    assert ci.splice_function(crlf, "def f():\n    return 1\n") == crlf


def test_improve_reports_no_change_for_an_identical_reply():
    original = ci.extract_function(_MODULE, "alpha")
    result = ci.improve_function(_MODULE, "alpha", _ask(original))
    assert result["ok"] is False
    assert result["reason"] == "no change proposed"


_DECORATED = '''\
import functools


@functools.lru_cache(maxsize=None)
def delta(n):
    return n * 2
'''


def test_undecorated_reply_keeps_the_original_decorators():
    reply = "def delta(n):\n    return n * 2\n"
    out = ci.splice_function(_DECORATED, reply)
    assert out is not None
    assert "@functools.lru_cache(maxsize=None)\ndef delta(n):" in out


def test_improve_prompt_tells_the_model_to_keep_decorators():
    seen = []

    def ask(prompt, tier):
        seen.append(prompt)
        return "def delta(n):\n    return n * 2\n"

    ci.improve_function(_DECORATED, "delta", ask)
    assert "decorator" in seen[0].lower()
