"""Pure linear-time prompt-echo redaction for durable model-fanout receipts.

A fanout answer is written to a durable receipt, so any verbatim request
material inside it is persistent disclosure. The policy is explicit-input
and side-effect free: it takes the rendered text and the prompt and returns
the text with echoed spans replaced in ``O(|prompt| + |answer|)`` time via a
Suffix Automaton over ``prompt``, plus a budget-bounded single-pass
``O(|answer| + sum|cred|)`` Aho-Corasick automaton over labeled credential
values extracted from ``prompt`` (failing closed to ``REDACTED_ANSWER`` if
the work budget or span cap is exceeded).
"""
from __future__ import annotations

from collections import deque
import re

REDACTED_PROMPT = "<redacted prompt>"
REDACTED_ANSWER = "<redacted fanout answer>"

_MINIMUM_SPAN = 24
_MINIMUM_SECRET_SPAN = 8
_MINIMUM_LABELED_SECRET_SPAN = 6
_MAX_QUALIFYING_SPANS = 4096
_MAX_REDACTION_WORK = 1_000_000

_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_./:+-]{8,}")
_LABELED_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_./:+-]{6,}")
_NONSPACE_VALUE_RUN = re.compile(r"[^\s\"'`]{6,}")
_DIGIT = re.compile(r"\d")
_SECRET_LABEL_RE = re.compile(
    r"(?:api[ _-]?key|token|secret|password|bearer|authorization)",
    re.IGNORECASE,
)
# Bounded-width label + separator matcher (without a greedy value tail) so
# overlapping or chained labels like ``token=prefix/password: PureAlphaShort``
# are discovered at every start offset in strict O(|prompt|) time.
_LABEL_PREFIX_RE = re.compile(
    r"""(?ix)
    (?<![\w-])
    (?:
        (?:--)?
        (?:
            [\w-]{1,48}[_-](?:api[_-]?key|token|secret|password|passwd|pwd|passphrase|pass|pw|key)
            |api[ _-]?key
            |access[ _-]?key
            |secret[ _-]?key
            |private[ _-]?key
            |signing[ _-]?key
            |encryption[ _-]?key
            |master[ _-]?key
            |session[ _-]?key
            |auth[ _-]?secret
            |client[ _-]?secret
            |webhook[ _-]?secret
            |access[ _-]?token
            |refresh[ _-]?token
            |auth[ _-]?token
            |api[ _-]?token
            |db[ _-]?pass(?:word)?
            |passphrase
            |passwd
            |password
            |pass
            |pwd
            |pw
            |token
            |secret
            |authorization
            |credentials?
        )
        (?:
            (?:\\?["'`])?[ \t]{0,16}[:=][ \t]{0,16}\r?\n?[ \t]{0,16}(?:\\?["'`])?(?:(?:bearer|basic)[ \t]{1,16})?
            |[ \t]{1,16}is[ \t]{1,16}(?:\\?["'`])?
        )
        |--(?:api[_-]?key|token|secret|password|passwd|pwd|passphrase|pass|pw|key)[ \t]{1,16}(?:\\?["'`])?
        |bearer(?:[ \t]{0,16}[:=][ \t]{0,16}\r?\n?[ \t]{0,16}|[ \t]{1,16})(?:\\?["'`])?
    )
    """
)
_TRAILING_VALUE_PUNCT = ",;)]}.!?"


def _has_compact_credential(fragment: str) -> bool:
    r"""True when an 8+ character credential-like run starts at or before a digit on its line.

    Linear replacement for ``(?=.*\d)[A-Za-z0-9_./:+-]{8,}``: ``.`` stops at a
    newline and a run never spans one, so each line is checked on its own and
    the earliest run start is the best candidate against the line's last digit.
    """
    for line in fragment.split("\n"):
        last_digit = -1
        for digit in _DIGIT.finditer(line):
            last_digit = digit.start()
        if last_digit < 0:
            continue
        run = _CREDENTIAL_RUN.search(line)
        if run is not None and run.start() <= last_digit:
            return True
    return False


def _extract_labeled_credential_spans(
    question: str,
    budget: _WorkBudget | None = None,
) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of 6+ char credential values following any secret label.

    Short-circuits immediately when no secret label is present so ordinary prompts
    allocate nothing. Steps ``_LABEL_PREFIX_RE.search`` by ``match.start() + 1``
    so chained or overlapping labels never swallow a later label inside an earlier
    run, while also capturing special-char, Base64-padded, and quoted/backticked
    values (handling escaped quotes) in ``O(|question|)`` time.
    """
    n = len(question)
    if n < _MINIMUM_LABELED_SECRET_SPAN:
        return []
    if budget is not None:
        budget.charge(n)
    first_match = _LABEL_PREFIX_RE.search(question, 0)
    if first_match is None:
        return []

    run_end: dict[int, int] = {}
    for run in _LABELED_CREDENTIAL_RUN.finditer(question):
        rs, re_ = run.start(), run.end()
        if budget is not None:
            budget.charge(re_ - rs)
        for pos_in_run in range(rs, re_ - _MINIMUM_LABELED_SECRET_SPAN + 1):
            run_end[pos_in_run] = re_

    nonspace_end: dict[int, int] = {}
    for nrun in _NONSPACE_VALUE_RUN.finditer(question):
        rs, re_ = nrun.start(), nrun.end()
        if budget is not None:
            budget.charge(re_ - rs)
        for pos_in_run in range(rs, re_ - _MINIMUM_LABELED_SECRET_SPAN + 1):
            nonspace_end[pos_in_run] = re_

    raw_spans: list[tuple[int, int]] = []
    seen_spans: set[tuple[int, int]] = set()

    def _add_span(s: int, e: int) -> None:
        if e - s >= _MINIMUM_LABELED_SECRET_SPAN and (s, e) not in seen_spans:
            seen_spans.add((s, e))
            raw_spans.append((s, e))

    match: re.Match[str] | None = first_match
    while match is not None:
        if budget is not None:
            budget.charge(1)
        vs = match.end()
        if vs < n:
            # If the label separator consumed an opening quote/backtick, scan to
            # the matching unescaped closing delimiter on the same line.
            if vs > match.start() and question[vs - 1] in ("\"", "'", "`"):
                qch = question[vs - 1]
                line_end = question.find("\n", vs)
                search_hi = n if line_end < 0 else line_end
                scan = vs
                close_idx = -1
                while scan < search_hi:
                    idx = question.find(qch, scan, search_hi)
                    if idx < 0:
                        if budget is not None:
                            budget.charge((search_hi - scan) + 1)
                        break
                    if budget is not None:
                        budget.charge((idx - scan) + 1)
                    # Count consecutive preceding backslashes to distinguish \\" from \".
                    bs = 0
                    while idx - 1 - bs >= vs and question[idx - 1 - bs] == "\\":
                        bs += 1
                    if bs % 2 == 1:
                        scan = idx + 1
                        continue
                    close_idx = idx
                    break
                if close_idx > vs:
                    raw_quoted = question[vs:close_idx]
                    _add_span(vs, close_idx)
                    # Also handle escaped-quote interior when caller didn't match raw.
                    if "\\" in raw_quoted:
                        unesc_end = close_idx
                        while unesc_end > vs and question[unesc_end - 1] in _TRAILING_VALUE_PUNCT:
                            unesc_end -= 1
                        _add_span(vs, unesc_end)
            ve_alnum = run_end.get(vs, -1)
            if ve_alnum > 0:
                _add_span(vs, ve_alnum)
            ve_ns = nonspace_end.get(vs, -1)
            if ve_ns > 0:
                _add_span(vs, ve_ns)
                trimmed_end = ve_ns
                while trimmed_end > vs and question[trimmed_end - 1] in _TRAILING_VALUE_PUNCT:
                    trimmed_end -= 1
                _add_span(vs, trimmed_end)
        pos = match.start() + 1
        if pos >= n:
            break
        match = _LABEL_PREFIX_RE.search(question, pos)
    if not raw_spans:
        return []
    raw_spans.sort(key=lambda item: (item[0], -item[1]))
    return raw_spans


def _extract_labeled_credential_values(
    question: str,
    budget: _WorkBudget | None = None,
) -> tuple[str, ...]:
    """Return deduplicated labeled credential strings (>= 6 chars), longest first."""
    seen: set[str] = set()
    values: list[str] = []
    for vs, ve in _extract_labeled_credential_spans(question, budget):
        val = question[vs:ve]
        if len(val) >= _MINIMUM_LABELED_SECRET_SPAN and val not in seen:
            seen.add(val)
            values.append(val)
    values.sort(key=lambda s: (-len(s), s))
    return tuple(values)


class _BudgetExhausted(Exception):
    """Raised internally when candidate inspections exceed the redaction work budget."""


class _WorkBudget:
    __slots__ = ("limit", "used")

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self.used = 0

    def charge(self, units: int = 1) -> None:
        self.used += units
        if self.used > self.limit:
            raise _BudgetExhausted


def _collect_labeled_credential_patterns(
    question: str,
    labeled_spans: list[tuple[int, int]],
    budget: _WorkBudget,
) -> list[str]:
    """Deduplicate labeled credential values (>= 6 chars) plus unescaped-quote variants.

    Charges ``budget`` before slicing each span and before running the
    unescape ``.replace(...)`` chain so overlapping label spans can never
    exhaust memory or CPU before the work budget fails closed.
    """
    patterns: list[str] = []
    seen_vals: set[str] = set()
    for vs, ve in labeled_spans:
        span_len = ve - vs
        if span_len < _MINIMUM_LABELED_SECRET_SPAN:
            continue
        budget.charge(span_len)
        cred_val = question[vs:ve]
        if cred_val in seen_vals:
            continue
        seen_vals.add(cred_val)
        patterns.append(cred_val)
        if "\\" in cred_val:
            budget.charge(len(cred_val))
            unesc = (
                cred_val.replace('\\"', '"')
                .replace("\\'", "'")
                .replace("\\`", "`")
            )
            if (
                unesc != cred_val
                and unesc not in seen_vals
                and len(unesc) >= _MINIMUM_LABELED_SECRET_SPAN
            ):
                seen_vals.add(unesc)
                patterns.append(unesc)
    return patterns


def _build_aho_corasick(
    patterns: list[str],
    budget: _WorkBudget,
) -> tuple[list[dict[str, int]], list[int], list[int]]:
    """Build a pure-stdlib Aho-Corasick automaton in ``O(sum|pat|)`` time and space."""
    transitions: list[dict[str, int]] = [{}]
    fail: list[int] = [0]
    max_len: list[int] = [0]
    for pat in patterns:
        pat_len = len(pat)
        if pat_len == 0:
            continue
        budget.charge(pat_len)
        node = 0
        for ch in pat:
            nxt = transitions[node].get(ch)
            if nxt is None:
                nxt = len(transitions)
                transitions[node][ch] = nxt
                transitions.append({})
                fail.append(0)
                max_len.append(0)
            node = nxt
        if pat_len > max_len[node]:
            max_len[node] = pat_len

    budget.charge(len(transitions))
    queue: deque[int] = deque(transitions[0].values())
    while queue:
        r = queue.popleft()
        rf = fail[r]
        for ch, s in transitions[r].items():
            queue.append(s)
            f = rf
            while f and ch not in transitions[f]:
                budget.charge(1)
                f = fail[f]
            fs = transitions[f].get(ch, 0)
            fail[s] = fs
            if max_len[fs] > max_len[s]:
                max_len[s] = max_len[fs]
    return transitions, fail, max_len


def _scan_aho_corasick(
    rendered: str,
    patterns: list[str],
    budget: _WorkBudget,
    *,
    max_spans: int,
    existing_spans: int = 0,
) -> list[tuple[int, int]] | None:
    """Return all longest-ending exact matches in ``O(|R| + sum|pat|)`` time.

    Returns ``None`` when ``existing_spans + len(found) > max_spans`` so the
    caller fails closed to ``REDACTED_ANSWER``. Keeping only the longest pattern
    ending at each index ``j`` produces the exact same merged redacted interval
    union as emitting every shorter suffix match ending at ``j``, while keeping
    emitted spans strictly ``O(|R|)`` even for nested suffix credentials.
    """
    r_len = len(rendered)
    if not patterns or r_len == 0:
        return []
    if len(patterns) == 1:
        pat = patterns[0]
        pat_len = len(pat)
        if pat_len == 0:
            return []
        budget.charge(r_len)
        found: list[tuple[int, int]] = []
        cpos = rendered.find(pat)
        while cpos != -1:
            found.append((cpos, cpos + pat_len))
            if existing_spans + len(found) > max_spans:
                return None
            budget.charge(1)
            cpos = rendered.find(pat, cpos + 1)
        return found

    transitions, fail, max_len = _build_aho_corasick(patterns, budget)
    root = transitions[0]
    if not root:
        return []
    budget.charge(r_len)

    found = []
    state = 0
    root_get = root.get
    for j, ch in enumerate(rendered):
        if state == 0:
            state = root_get(ch, 0)
            if state == 0:
                continue
        else:
            nxt = transitions[state].get(ch)
            if nxt is not None:
                state = nxt
            else:
                f = fail[state]
                while f and ch not in transitions[f]:
                    budget.charge(1)
                    f = fail[f]
                state = transitions[f].get(ch, 0)
        ml = max_len[state]
        if ml:
            end = j + 1
            found.append((end - ml, end))
            if existing_spans + len(found) > max_spans:
                return None
            budget.charge(1)
    return found


def _build_trigger_starts(
    question: str,
    labeled_spans: list[tuple[int, int]],
    budget: _WorkBudget,
) -> list[int]:
    """Precompute for every end offset ``e`` in ``question`` the rightmost start ``s``.

    ``best_start[e]`` (``1 <= e <= len(question)``) is the largest index ``s``
    (``0 <= s <= e - 8``) such that ``question[s:e]`` has length at least 8 and
    contains a secret label, a single-line compact credential, or an 8-char slice
    of any label-following credential value in ``question``; ``-1`` if none.
    Runs in ``O(|question|)`` time and memory while charging ``budget``.
    """
    n = len(question)
    newest: list[int] = [-1] * (n + 1)
    if n < _MINIMUM_SECRET_SPAN:
        return newest

    cred_windows: set[str] = set()
    for vs, ve in labeled_spans:
        window_count = max(0, ve - vs - _MINIMUM_SECRET_SPAN + 1)
        if window_count:
            budget.charge(window_count)
            for idx in range(vs, ve - _MINIMUM_SECRET_SPAN + 1):
                cred_windows.add(question[idx : idx + _MINIMUM_SECRET_SPAN])
    if cred_windows:
        budget.charge(n - _MINIMUM_SECRET_SPAN + 1)
        for end in range(_MINIMUM_SECRET_SPAN, n + 1):
            if question[end - _MINIMUM_SECRET_SPAN : end] in cred_windows:
                start = end - _MINIMUM_SECRET_SPAN
                if start > newest[end]:
                    newest[end] = start

    # Step by match.start() + 1 so overlapping secret labels (e.g. "secretokenabcd"
    # where "secret" 0..6 overlaps "token" 5..10) are all recorded.
    pos = 0
    while pos < n:
        match = _SECRET_LABEL_RE.search(question, pos)
        if match is None:
            break
        ls, le = match.start(), match.end()
        lo = max(le, _MINIMUM_SECRET_SPAN)
        hi = min(n, max(le, ls + _MINIMUM_SECRET_SPAN))
        budget.charge(max(1, hi - lo + 1))
        for end in range(lo, hi + 1):
            cand = min(ls, end - _MINIMUM_SECRET_SPAN)
            if cand > newest[end]:
                newest[end] = cand
        pos = ls + 1

    line_offset = 0
    for line in question.split("\n"):
        line_len = len(line)
        if line_len >= _MINIMUM_SECRET_SPAN:
            digits = [m.start() for m in _DIGIT.finditer(line)]
            if digits:
                d_ptr = 0
                num_digits = len(digits)
                for run in _CREDENTIAL_RUN.finditer(line):
                    rs, re_ = run.start(), run.end()
                    for pos_in_run in range(rs, re_ - _MINIMUM_SECRET_SPAN + 1):
                        budget.charge(1)
                        while d_ptr < num_digits and digits[d_ptr] < pos_in_run:
                            d_ptr += 1
                            budget.charge(1)
                        if d_ptr >= num_digits:
                            break
                        end_in_line = max(pos_in_run + _MINIMUM_SECRET_SPAN, digits[d_ptr] + 1)
                        abs_end = line_offset + end_in_line
                        abs_start = line_offset + pos_in_run
                        if abs_start > newest[abs_end]:
                            newest[abs_end] = abs_start
        line_offset += line_len + 1

    budget.charge(n)
    cur = -1
    for end in range(1, n + 1):
        if newest[end] > cur:
            cur = newest[end]
        newest[end] = cur
    return newest


def _build_prompt_automaton(
    question: str,
    best_start: list[int],
    budget: _WorkBudget,
) -> tuple[list[dict[str, int]], list[int], list[int], list[int]]:
    """Build a linear-size Suffix Automaton over ``question`` with per-state thresholds."""
    transitions: list[dict[str, int]] = [{}]
    link: list[int] = [-1]
    length: list[int] = [0]
    end_pos: list[int] = [0]
    last = 0

    for idx, ch in enumerate(question, 1):
        budget.charge(1)
        cur = len(length)
        transitions.append({})
        length.append(length[last] + 1)
        link.append(0)
        end_pos.append(idx)
        p = last
        while p != -1 and ch not in transitions[p]:
            budget.charge(1)
            transitions[p][ch] = cur
            p = link[p]
        if p == -1:
            link[cur] = 0
        else:
            q = transitions[p][ch]
            if length[p] + 1 == length[q]:
                link[cur] = q
            else:
                clone = len(length)
                transitions.append(transitions[q].copy())
                length.append(length[p] + 1)
                link.append(link[q])
                end_pos.append(end_pos[q])
                while p != -1 and transitions[p].get(ch) == q:
                    budget.charge(1)
                    transitions[p][ch] = clone
                    p = link[p]
                link[q] = clone
                link[cur] = clone
        last = cur

    sentinel = len(question) + 1
    req_len: list[int] = [sentinel] * len(length)
    budget.charge(len(length))
    for state in range(1, len(length)):
        ep = end_pos[state]
        bs = best_start[ep]
        threshold = _MINIMUM_SPAN
        if bs >= 0:
            secret_len = ep - bs
            if secret_len < threshold:
                threshold = secret_len
        req_len[state] = threshold
    return transitions, link, length, req_len


def redact_prompt_echo(
    value: object,
    prompt: object,
    *,
    max_work: int = _MAX_REDACTION_WORK,
    max_spans: int = _MAX_QUALIFYING_SPANS,
) -> str:
    """Remove verbatim request material and labeled credential echoes before persistence.

    Scans all full-prompt echoes, exact labeled credential values extracted from
    ``prompt`` (even when echoed without their label or surrounding 12-char context),
    and qualifying partial spans via a Suffix Automaton while charging every
    candidate inspection and state transition against ``max_work`` and capping
    retained spans at ``max_spans``. Exhausting either budget fails closed to
    ``REDACTED_ANSWER``.
    """
    rendered = str(value or "")
    question = str(prompt or "")
    if not question or not rendered:
        return rendered
    if max_work < 1 or max_spans < 1:
        return REDACTED_ANSWER

    budget = _WorkBudget(max_work)
    spans: list[tuple[int, int]] = []
    q_len = len(question)
    r_len = len(rendered)

    try:
        pos = rendered.find(question)
        budget.charge(1)
        while pos != -1:
            spans.append((pos, pos + q_len))
            if len(spans) > max_spans:
                return REDACTED_ANSWER
            budget.charge(1)
            pos = rendered.find(question, pos + q_len)

        labeled_spans: list[tuple[int, int]] = []
        if q_len >= _MINIMUM_LABELED_SECRET_SPAN and r_len >= _MINIMUM_LABELED_SECRET_SPAN:
            labeled_spans = _extract_labeled_credential_spans(question, budget)
            budget.charge(len(labeled_spans) + 1)

            # Explicitly scrub exact occurrences of any labeled credential value
            # extracted from ``question`` independently of surrounding span matches
            # via a single-pass O(|R| + sum|cred|) Aho-Corasick automaton.
            cred_patterns = _collect_labeled_credential_patterns(
                question, labeled_spans, budget,
            )
            if cred_patterns:
                ac_spans = _scan_aho_corasick(
                    rendered,
                    cred_patterns,
                    budget,
                    max_spans=max_spans,
                    existing_spans=len(spans),
                )
                if ac_spans is None:
                    return REDACTED_ANSWER
                spans.extend(ac_spans)

        if q_len >= _MINIMUM_SECRET_SPAN and r_len >= _MINIMUM_SECRET_SPAN:
            best_start = _build_trigger_starts(question, labeled_spans, budget)
            transitions, link, length, req_len = _build_prompt_automaton(
                question, best_start, budget,
            )
            state = 0
            cur_len = 0
            sam_spans: list[tuple[int, int]] = []
            for j, ch in enumerate(rendered):
                budget.charge(1)
                nxt = transitions[state].get(ch)
                if nxt is not None:
                    state = nxt
                    cur_len += 1
                else:
                    while state != -1 and ch not in transitions[state]:
                        budget.charge(1)
                        state = link[state]
                    if state == -1:
                        state = 0
                        cur_len = 0
                        continue
                    cur_len = length[state] + 1
                    state = transitions[state][ch]
                if cur_len >= req_len[state]:
                    start = j + 1 - cur_len
                    end = j + 1
                    if sam_spans and sam_spans[-1][0] == start:
                        sam_spans[-1] = (start, end)
                    else:
                        sam_spans.append((start, end))
                        if len(spans) + len(sam_spans) > max_spans:
                            return REDACTED_ANSWER
            spans.extend(sam_spans)
    except _BudgetExhausted:
        return REDACTED_ANSWER

    if not spans:
        return rendered

    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(rendered[cursor:start])
        parts.append(REDACTED_PROMPT)
        cursor = end
    parts.append(rendered[cursor:])
    return "".join(parts)
