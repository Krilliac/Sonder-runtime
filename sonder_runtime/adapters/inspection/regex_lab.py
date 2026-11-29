"""Bounded regex tester, substitution previewer, and ReDoS analyzer.

Eliminates regex off-by-one, anchoring, capture-group, and catastrophic
backtracking errors by testing patterns against positive/negative samples and
inspecting the compiled ``re._parser``/token structure statically. Patterns
that pass the static check still run in a killable child process under a
wall-clock budget (``regex_worker``), never in-process.
"""
from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import Any

from sonder_runtime.adapters.inspection.regex_worker import (
    RegexExecWorker,
    RegexTimeout,
    RegexWorkerError,
)

MAX_PATTERN_CHARS = 2_000
MAX_SAMPLE_CHARS = 32_000
MAX_MEDIUM_HAZARD_SAMPLE_CHARS = 1_024
MAX_HIGH_HAZARD_SAMPLE_CHARS = 256
MAX_SAMPLES = 50
MAX_MATCHES_PER_SAMPLE = 50
# Wall-clock budget shared by every match/substitution of one regex_lab call.
REGEX_EXEC_BUDGET_SECONDS = 3.0
# Longest chain of overlapping unbounded repeats that is still reported as
# medium; anything longer is high (polynomial degree grows with the chain).
_MAX_MEDIUM_REPEAT_CHAIN = 2

_FLAG_MAP: dict[str, int] = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "x": re.VERBOSE,
    "a": re.ASCII,
}

# Static ReDoS hazard heuristics (fallback structural checks).
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*[*+}](?:[^()\\]|\\.)*\)\s*(?:[*+]|\{\d+,\s*\d*\})"
)
_OVERLAPPING_ALT_RE = re.compile(
    r"\((?:[^()|\\]|\\.)*\|(?:[^()|\\]|\\.)*\)\s*(?:[*+]|\{\d+,\s*\d*\})"
)
_ADJACENT_WILDCARDS_RE = re.compile(r"(?:\.\*|\.\+)(?:[^()\\]|\\.){0,6}(?:\.\*|\.\+)")

_re_parser: Any = None
try:
    import re._parser as _loaded_re_parser
    _re_parser = _loaded_re_parser
except Exception:  # pragma: no cover - Python <3.11 fallback
    _re_parser = None


_ASCII_DIGITS = frozenset(range(ord("0"), ord("9") + 1))
_ASCII_SPACE = frozenset(ord(ch) for ch in " \t\n\r\f\v")
_ASCII_WORD = frozenset(
    list(range(ord("0"), ord("9") + 1))
    + list(range(ord("A"), ord("Z") + 1))
    + list(range(ord("a"), ord("z") + 1))
    + [ord("_")]
)


def _category_chars(cat: Any) -> frozenset[int] | None:
    name = str(cat).upper()
    if "NOT_" in name:
        return None
    if name.endswith("DIGIT"):
        return _ASCII_DIGITS
    if name.endswith("SPACE"):
        return _ASCII_SPACE
    if name.endswith("WORD"):
        return _ASCII_WORD
    return None


def _item_first_chars(op: Any, av: Any, p: Any, *, depth: int = 0) -> tuple[bool, set[int] | None]:
    """Return ``(can_match_empty, leading_char_ordinals_or_None_for_wildcard)``."""
    if depth > 16:
        return True, None
    if op == p.LITERAL:
        return False, {int(av)}
    if op in (p.ANY, p.NOT_LITERAL):
        return False, None
    if op == p.IN:
        if av and av[0][0] == p.NEGATE:
            return False, None
        chars: set[int] = set()
        for sub_op, sub_av in av:
            if sub_op == p.LITERAL:
                chars.add(int(sub_av))
            elif sub_op == p.RANGE:
                lo, hi = int(sub_av[0]), int(sub_av[1])
                if hi - lo > 256:
                    return False, None
                chars.update(range(lo, hi + 1))
            elif sub_op == p.CATEGORY:
                cat_set = _category_chars(sub_av)
                if cat_set is None:
                    return False, None
                chars.update(cat_set)
            else:
                return False, None
        return False, chars
    if op == p.CATEGORY:
        cat_set = _category_chars(av)
        return False, (set(cat_set) if cat_set is not None else None)
    if op == p.SUBPATTERN:
        return _seq_first_chars(av[3], p, depth=depth + 1)
    if op == p.BRANCH:
        can_empty = False
        union: set[int] | None = set()
        for branch in av[1]:
            b_empty, b_chars = _seq_first_chars(branch, p, depth=depth + 1)
            can_empty = can_empty or b_empty
            if b_chars is None:
                union = None
            elif union is not None:
                union.update(b_chars)
        return can_empty, union
    if op in (p.MAX_REPEAT, p.MIN_REPEAT, getattr(p, "POSSESSIVE_REPEAT", None)):
        min_r, _max_r, body = av
        b_empty, b_chars = _seq_first_chars(body, p, depth=depth + 1)
        return (min_r == 0 or b_empty), b_chars
    if op in (p.AT, p.ASSERT, p.ASSERT_NOT):
        return True, set()
    return True, None


def _seq_first_chars(seq: Any, p: Any, *, depth: int = 0) -> tuple[bool, set[int] | None]:
    """Leading character set for a parsed regex sequence."""
    if depth > 16:
        return True, None
    union: set[int] | None = set()
    for op, av in seq:
        item_empty, item_chars = _item_first_chars(op, av, p, depth=depth + 1)
        if item_chars is None:
            union = None
        elif union is not None:
            union.update(item_chars)
        if not item_empty:
            return False, union
    return True, union


def _branches_overlap(branches: Sequence[Any], p: Any) -> bool:
    """True when two alternation branches can overlap or any branch matches empty."""
    seen_sets: list[set[int] | None] = []
    for branch in branches:
        b_empty, b_chars = _seq_first_chars(branch, p)
        if b_empty:
            return True
        for prev in seen_sets:
            if prev is None or b_chars is None or (prev & b_chars):
                return True
        seen_sets.append(b_chars)
    return False


# A character class as ``(negated, ordinals)``: ``(False, s)`` matches exactly
# the characters in ``s``; ``(True, s)`` matches every character except ``s``.
# Categories use the ASCII approximations above, so a positive class may miss
# non-ASCII members and a negated one may include extra: overlap checks err
# towards finding overlap for negated classes and only miss exotic Unicode.
_CharClass = tuple[bool, frozenset[int]]
_ANY_CHAR: _CharClass = (True, frozenset())


def _class_union(left: _CharClass, right: _CharClass) -> _CharClass:
    l_neg, l_set = left
    r_neg, r_set = right
    if not l_neg and not r_neg:
        return False, l_set | r_set
    if l_neg and r_neg:
        return True, l_set & r_set
    excluded, included = (l_set, r_set) if l_neg else (r_set, l_set)
    return True, excluded - included


def _classes_overlap(left: _CharClass, right: _CharClass) -> bool:
    l_neg, l_set = left
    r_neg, r_set = right
    if l_neg and r_neg:
        return True
    if not l_neg and not r_neg:
        return bool(l_set & r_set)
    excluded, included = (l_set, r_set) if l_neg else (r_set, l_set)
    return bool(included - excluded)


def _category_class(cat: Any) -> _CharClass | None:
    name = str(cat).upper()
    negated = "NOT_" in name
    chars = _category_chars(name.replace("NOT_", ""))
    if chars is None:
        return None
    return negated, chars


def _atom_class(op: Any, av: Any, p: Any) -> _CharClass | None:
    """Character class of one single-character parser item, or None when unknown."""
    if op == p.LITERAL:
        return False, frozenset({int(av)})
    if op == p.NOT_LITERAL:
        return True, frozenset({int(av)})
    if op == p.ANY:
        return _ANY_CHAR
    if op == p.CATEGORY:
        return _category_class(av)
    if op == p.IN:
        members = list(av)
        negate = bool(members) and members[0][0] == p.NEGATE
        acc: _CharClass = (False, frozenset())
        for sub_op, sub_av in members[1:] if negate else members:
            if sub_op == p.RANGE:
                lo, hi = int(sub_av[0]), int(sub_av[1])
                if hi - lo > 256:
                    return None
                part: _CharClass | None = (False, frozenset(range(lo, hi + 1)))
            elif sub_op in (p.LITERAL, p.NOT_LITERAL, p.CATEGORY):
                part = _atom_class(sub_op, sub_av, p)
            else:
                part = None
            if part is None:
                return None
            acc = _class_union(acc, part)
        return (not acc[0], acc[1]) if negate else acc
    return None


def _repeat_body_class(body: Any, p: Any) -> _CharClass:
    """Characters a repeat body can start with; unknown means any character."""
    items = list(body)
    if len(items) == 1:
        cls = _atom_class(items[0][0], items[0][1], p)
        if cls is not None:
            return cls
    _body_empty, chars = _seq_first_chars(body, p)
    return _ANY_CHAR if chars is None else (False, frozenset(chars))


def _flatten_groups(seq: Any, p: Any, depth: int = 0) -> list[tuple[Any, Any]]:
    """Inline plain (unquantified) groups, which only concatenate their items."""
    items: list[tuple[Any, Any]] = []
    for op, av in seq:
        if op == p.SUBPATTERN and depth < 16:
            items.extend(_flatten_groups(av[3], p, depth + 1))
        else:
            items.append((op, av))
    return items


def _longest_overlapping_repeat_chain(seq: Any, p: Any) -> int:
    """Length of the longest run of adjacent unbounded repeats whose characters overlap.

    ``\\w*\\w*\\w*!`` lets the engine split one run of word characters between
    the repeats in O(n^k) ways before the tail fails. Items that can match
    empty (``\\s*``, ``a?``, anchors) do not separate two repeats; any item that
    must consume a character does, unless it is itself an unbounded repeat
    that overlaps its neighbours.
    """
    # (leading character class of an unbounded repeat, chain length ending
    # there) for every repeat still adjacent to the next item.
    reachable: list[tuple[_CharClass, int]] = []
    longest = 0
    for op, av in _flatten_groups(seq, p):
        if op in (p.MAX_REPEAT, p.MIN_REPEAT) and av[1] == p.MAXREPEAT:
            min_r, _max_r, body = av
            body_empty, _chars = _seq_first_chars(body, p)
            cls = _repeat_body_class(body, p)
            run = 1 + max(
                (length for prev, length in reachable if _classes_overlap(prev, cls)),
                default=0,
            )
            longest = max(longest, run)
            if min_r == 0 or body_empty:
                reachable.append((cls, run))
                del reachable[:-32]
            else:
                reachable = [(cls, run)]
            continue
        item_empty, _chars = _item_first_chars(op, av, p)
        if not item_empty:
            reachable = []
    return longest


def _ast_analyze_redos(pattern: str, flag_bits: int = 0) -> list[dict[str, str]]:
    """Inspect Python's parsed regex AST for catastrophic backtracking structures."""
    if _re_parser is None:
        return []
    p = _re_parser
    try:
        parsed = p.parse(pattern, flag_bits)
    except Exception:
        return []

    found: dict[str, dict[str, str]] = {}
    possessive_op = getattr(p, "POSSESSIVE_REPEAT", None)

    def _add(kind: str, severity: str, detail: str) -> None:
        prev = found.get(kind)
        if prev is None or (prev["severity"] != "high" and severity == "high"):
            found[kind] = {"kind": kind, "severity": severity, "detail": detail}

    def _is_unbounded_wildcard_repeat(op: Any, av: Any) -> bool:
        if op not in (p.MAX_REPEAT, p.MIN_REPEAT):
            return False
        _lo, hi, body = av
        if hi <= 1:
            return False
        items = list(body)
        return len(items) == 1 and items[0][0] in (p.ANY, p.NOT_LITERAL)

    def _walk(seq: Any, *, in_repeat: bool, depth: int = 0) -> None:
        if depth > 64:
            _add(
                "excessive_nesting",
                "high",
                "Regex nesting depth exceeds safe ReDoS analysis ceiling.",
            )
            return
        chain = _longest_overlapping_repeat_chain(seq, p)
        if chain > _MAX_MEDIUM_REPEAT_CHAIN:
            _add(
                "overlapping_repeat_chain",
                "high",
                "Three or more adjacent unbounded repeats with overlapping characters "
                "(e.g. \\w*\\w*\\w*!) risk severe polynomial backtracking.",
            )
        elif chain == _MAX_MEDIUM_REPEAT_CHAIN:
            _add(
                "overlapping_repeat_chain",
                "medium",
                "Two adjacent unbounded repeats with overlapping characters (e.g. \\w*\\w*!) "
                "can cause polynomial backtracking on non-matching input.",
            )
        wildcard_runs = 0
        for op, av in seq:
            if _is_unbounded_wildcard_repeat(op, av):
                wildcard_runs += 1
                if wildcard_runs >= 3:
                    _add(
                        "polynomial_backtracking",
                        "high",
                        "Three or more chained unbounded wildcards (e.g. .*.*.*) risk severe polynomial backtracking.",
                    )
            if op in (p.MAX_REPEAT, p.MIN_REPEAT):
                lo, hi, body = av
                is_variable_or_multi = (hi > 1) or (lo != hi)
                if in_repeat and is_variable_or_multi:
                    _add(
                        "nested_quantifier",
                        "high",
                        "Quantified group contains an inner quantifier (e.g. (a+)+), risking exponential backtracking.",
                    )
                _walk(body, in_repeat=(in_repeat or hi > 1), depth=depth + 1)
            elif possessive_op is not None and op == possessive_op:
                _lo, _hi, body = av
                _walk(body, in_repeat=False, depth=depth + 1)
            elif op == p.SUBPATTERN:
                _walk(av[3], in_repeat=in_repeat, depth=depth + 1)
            elif op == p.BRANCH:
                branches = av[1]
                if in_repeat:
                    if _branches_overlap(branches, p):
                        _add(
                            "overlapping_alternation",
                            "high",
                            "Quantified alternation has overlapping or nullable branches (e.g. (a|aa)+), risking exponential backtracking.",
                        )
                    else:
                        _add(
                            "quantified_alternation",
                            "medium",
                            "Quantified alternation group can cause super-linear backtracking if branches overlap.",
                        )
                for branch in branches:
                    _walk(branch, in_repeat=in_repeat, depth=depth + 1)
            elif op in (p.ASSERT, p.ASSERT_NOT):
                _walk(av[1], in_repeat=in_repeat, depth=depth + 1)
            elif op == p.GROUPREF and in_repeat:
                _add(
                    "repeated_backreference",
                    "high",
                    "Backreference inside a quantified group risks exponential backtracking.",
                )

    _walk(parsed, in_repeat=False)
    return list(found.values())


def detect_redos_hazards(pattern: str, flag_bits: int = 0) -> list[dict[str, str]]:
    """Detect static ReDoS hazards via AST inspection plus structural heuristics."""
    hazards = _ast_analyze_redos(pattern, flag_bits)
    kinds = {h["kind"] for h in hazards}
    if "nested_quantifier" not in kinds and _NESTED_QUANTIFIER_RE.search(pattern):
        hazards.append({
            "kind": "nested_quantifier",
            "severity": "high",
            "detail": "Quantified group contains an inner quantifier (e.g. (a+)+), risking exponential backtracking.",
        })
        kinds.add("nested_quantifier")
    if (
        "overlapping_alternation" not in kinds
        and "quantified_alternation" not in kinds
        and _OVERLAPPING_ALT_RE.search(pattern)
    ):
        hazards.append({
            "kind": "quantified_alternation",
            "severity": "medium",
            "detail": "Quantified alternation group (e.g. (a|aa)+) can cause super-linear backtracking if branches overlap.",
        })
    if _ADJACENT_WILDCARDS_RE.search(pattern):
        hazards.append({
            "kind": "adjacent_wildcards",
            "severity": "medium",
            "detail": "Multiple greedy/lazy '.*' or '.+' spans in sequence can cause quadratic backtracking on non-matching lines.",
        })
    return hazards


def _analyze_redos(pattern: str, flag_bits: int = 0) -> list[dict[str, str]]:
    return detect_redos_hazards(pattern, flag_bits)


def _parse_flags(flags: str) -> tuple[int, list[str]]:
    bits = 0
    names: list[str] = []
    for ch in str(flags or "").lower():
        if ch in _FLAG_MAP:
            bits |= _FLAG_MAP[ch]
            if ch not in names:
                names.append(ch)
        elif ch.strip():
            raise ValueError(f"unknown regex flag {ch!r} (valid: i, m, s, x, a)")
    return bits, names


def _describe_pattern(compiled: re.Pattern[str], pattern: str) -> dict[str, Any]:
    return {
        "group_count": compiled.groups,
        "named_groups": dict(sorted(compiled.groupindex.items(), key=lambda kv: kv[1])),
        "anchored_start": pattern.startswith("^") or pattern.startswith(r"\A"),
        "anchored_end": pattern.endswith("$") or pattern.endswith(r"\Z"),
        "length": len(pattern),
    }


def regex_lab(
    pattern: str,
    *,
    text: str = "",
    samples: list[str] | None = None,
    should_match: list[str] | None = None,
    should_not_match: list[str] | None = None,
    replacement: str | None = None,
    flags: str = "",
    mode: str = "search",
    max_matches: int = 20,
) -> dict[str, Any]:
    """Compile, analyze for ReDoS hazards, and test a regular expression against text/cases."""
    pat = str(pattern or "")
    if not pat:
        return {"ok": False, "error": "pattern is required"}
    if len(pat) > MAX_PATTERN_CHARS:
        return {"ok": False, "error": f"pattern exceeds {MAX_PATTERN_CHARS} characters"}

    mode_lc = str(mode or "search").strip().lower() or "search"
    if mode_lc not in {"search", "match", "fullmatch", "findall"}:
        return {"ok": False, "error": f"unknown mode {mode_lc!r} (use search, match, fullmatch, or findall)"}

    try:
        flag_bits, flag_names = _parse_flags(flags)
        compiled = re.compile(pat, flag_bits)
    except (re.error, ValueError) as exc:
        return {"ok": False, "error": f"invalid regex: {exc}"}

    hazards = _analyze_redos(pat, flag_bits)
    info = _describe_pattern(compiled, pat)
    limit = max(1, min(MAX_MATCHES_PER_SAMPLE, int(max_matches or 20)))

    has_high_redos = any(h["severity"] == "high" for h in hazards)
    has_medium_redos = any(h["severity"] == "medium" for h in hazards)
    # Refuse execution when a high-severity catastrophic backtracking hazard is detected,
    # and tighten input caps on medium-severity hazards.
    if has_high_redos:
        effective_sample_cap = MAX_HIGH_HAZARD_SAMPLE_CHARS
    elif has_medium_redos:
        effective_sample_cap = MAX_MEDIUM_HAZARD_SAMPLE_CHARS
    else:
        effective_sample_cap = MAX_SAMPLE_CHARS

    worker: RegexExecWorker | None = None
    deadline = 0.0
    # Once execution stops (budget spent, worker failure) every later sample is
    # reported blocked with the same reason instead of being run.
    stop_reason = ""

    def _blocked(truncated: bool, reason: str) -> dict[str, Any]:
        return {
            "matched": False,
            "match_count": 0,
            "matches": [],
            "truncated": truncated,
            "execution_blocked": True,
            "blocked_reason": reason,
        }

    def _run_on_sample(sample_text: str) -> dict[str, Any]:
        nonlocal worker, deadline, stop_reason
        clipped = sample_text[:effective_sample_cap]
        truncated = len(sample_text) > effective_sample_cap
        if has_high_redos:
            return _blocked(truncated, "regex execution refused due to high-severity ReDoS hazard")
        if stop_reason:
            return _blocked(truncated, stop_reason)
        if worker is None:
            try:
                worker = RegexExecWorker()
            except RegexWorkerError as exc:
                stop_reason = f"regex execution unavailable: {exc}"
                return _blocked(truncated, stop_reason)
            deadline = time.monotonic() + REGEX_EXEC_BUDGET_SECONDS
        request: dict[str, Any] = {
            "pattern": pat,
            "flags": flag_bits,
            "mode": mode_lc,
            "text": clipped,
            "limit": limit,
            "replacement": None if replacement is None else str(replacement),
        }
        try:
            reply = worker.execute(request, deadline - time.monotonic())
        except RegexTimeout:
            stop_reason = (
                f"regex execution exceeded the {REGEX_EXEC_BUDGET_SECONDS:.1f}s wall-clock "
                "budget and was stopped (likely catastrophic backtracking)"
            )
            return {**_blocked(truncated, stop_reason), "timed_out": True}
        except RegexWorkerError as exc:
            stop_reason = f"regex execution failed: {exc}"
            return _blocked(truncated, stop_reason)
        matches = list(reply.get("matches") or [])
        entry: dict[str, Any] = {
            "matched": bool(matches),
            "match_count": len(matches),
            "matches": matches,
            "truncated": truncated,
        }
        for key in ("substituted", "substitutions", "substitution_error"):
            if key in reply:
                entry[key] = reply[key]
        return entry

    result: dict[str, Any] = {
        "ok": True,
        "pattern": pat,
        "flags": flag_names,
        "mode": mode_lc,
        "info": info,
        "redos_hazards": hazards,
    }

    try:
        if text:
            result["text_result"] = _run_on_sample(str(text))

        if samples:
            bounded = list(samples)[:MAX_SAMPLES]
            result["samples"] = [
                {"input": str(s)[:200], **_run_on_sample(str(s))}
                for s in bounded
            ]

        # A blocked run proves nothing either way, so it fails its assertion
        # rather than counting a should_not_match input as satisfied.
        assertion_failures: list[dict[str, Any]] = []
        for expected, cases in (("match", should_match), ("no_match", should_not_match)):
            for s in list(cases or [])[:MAX_SAMPLES]:
                r = _run_on_sample(str(s))
                if r.get("execution_blocked"):
                    assertion_failures.append({
                        "expected": expected,
                        "input": str(s)[:200],
                        "actual": "not_run_execution_blocked",
                        "blocked_reason": r["blocked_reason"],
                    })
                elif expected == "match" and not r["matched"]:
                    assertion_failures.append({"expected": "match", "input": str(s)[:200], "actual": "no_match"})
                elif expected == "no_match" and r["matched"]:
                    assertion_failures.append({
                        "expected": "no_match",
                        "input": str(s)[:200],
                        "actual": r["matches"][0]["match"],
                    })
        if should_match or should_not_match:
            result["assertions_passed"] = len(assertion_failures) == 0
            result["assertion_failures"] = assertion_failures
    finally:
        if worker is not None:
            worker.close()

    return result


__all__ = ["detect_redos_hazards", "regex_lab"]
