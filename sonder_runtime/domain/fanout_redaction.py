"""Pure linear-time prompt-echo redaction for durable model-fanout receipts.

A fanout answer is written to a durable receipt, so any verbatim request
material inside it is persistent disclosure. The policy is explicit-input
and side-effect free: it takes the rendered text and the prompt and returns
the text with echoed spans replaced in ``O(|prompt| + |answer|)`` time via a
Suffix Automaton over ``prompt``.
"""
from __future__ import annotations

import re

REDACTED_PROMPT = "<redacted prompt>"
REDACTED_ANSWER = "<redacted fanout answer>"

_MINIMUM_SPAN = 24
_MINIMUM_SECRET_SPAN = 8
_MAX_QUALIFYING_SPANS = 4096

_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_./:+-]{8,}")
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
    (?:
        api[ _-]?key
        |access[ _-]?key
        |secret[ _-]?key
        |private[ _-]?key
        |auth[ _-]?secret
        |client[ _-]?secret
        |access[ _-]?token
        |refresh[ _-]?token
        |passwd
        |password
        |(?<![A-Za-z0-9])pwd
        |token
        |secret
        |authorization
        |credentials?
    )
    (?:
        (?:\\?["'])?[ \t]{0,16}[:=][ \t]{0,16}(?:\\?["'])?(?:(?:bearer|basic)[ \t]{1,16})?
        |[ \t]{1,16}is[ \t]{1,16}(?:\\?["'])?
    )
    |(?<![A-Za-z0-9])bearer[ \t]{1,16}(?:\\?["'])?
    """
)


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


def _extract_labeled_credential_spans(question: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of 8+ char credential values following any secret label.

    Steps ``_LABEL_PREFIX_RE.search`` by ``match.start() + 1`` so chained or
    overlapping labels (e.g. ``token=prefix/password: PureAlphaShort``) never
    swallow a later label inside an earlier ``[A-Za-z0-9_./:+-]+`` run, while
    precomputing maximal run ends keeps worst-case runtime strictly ``O(|question|)``.
    """
    if len(question) < _MINIMUM_SECRET_SPAN:
        return []
    run_end: dict[int, int] = {}
    for run in _CREDENTIAL_RUN.finditer(question):
        rs, re_ = run.start(), run.end()
        for pos_in_run in range(rs, re_ - _MINIMUM_SECRET_SPAN + 1):
            run_end[pos_in_run] = re_
    if not run_end:
        return []

    raw_spans: list[tuple[int, int]] = []
    pos = 0
    n = len(question)
    while pos < n:
        match = _LABEL_PREFIX_RE.search(question, pos)
        if match is None:
            break
        vs = match.end()
        ve = run_end.get(vs, -1)
        if ve > 0:
            raw_spans.append((vs, ve))
        pos = match.start() + 1
    if not raw_spans:
        return []
    raw_spans.sort(key=lambda item: (item[0], -item[1]))
    return raw_spans


def _build_trigger_starts(question: str) -> list[int]:
    """Precompute for every end offset ``e`` in ``question`` the rightmost start ``s``.

    ``best_start[e]`` (``1 <= e <= len(question)``) is the largest index ``s``
    (``0 <= s <= e - 8``) such that ``question[s:e]`` has length at least 8 and
    contains a secret label, a single-line compact credential, or an 8-char slice
    of any label-following credential value in ``question``; ``-1`` if none.
    Runs in ``O(|question|)`` time and memory.
    """
    n = len(question)
    newest: list[int] = [-1] * (n + 1)
    if n < _MINIMUM_SECRET_SPAN:
        return newest

    cred_windows: set[str] = set()
    covered_until = 0
    for vs, ve in _extract_labeled_credential_spans(question):
        if ve <= covered_until:
            continue
        lo_idx = max(vs, covered_until - _MINIMUM_SECRET_SPAN + 1)
        for idx in range(lo_idx, ve - _MINIMUM_SECRET_SPAN + 1):
            cred_windows.add(question[idx : idx + _MINIMUM_SECRET_SPAN])
        covered_until = ve
    if cred_windows:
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
                        while d_ptr < num_digits and digits[d_ptr] < pos_in_run:
                            d_ptr += 1
                        if d_ptr >= num_digits:
                            break
                        end_in_line = max(pos_in_run + _MINIMUM_SECRET_SPAN, digits[d_ptr] + 1)
                        abs_end = line_offset + end_in_line
                        abs_start = line_offset + pos_in_run
                        if abs_start > newest[abs_end]:
                            newest[abs_end] = abs_start
        line_offset += line_len + 1

    cur = -1
    for end in range(1, n + 1):
        if newest[end] > cur:
            cur = newest[end]
        newest[end] = cur
    return newest


def _build_prompt_automaton(
    question: str,
    best_start: list[int],
) -> tuple[list[dict[str, int]], list[int], list[int], list[int]]:
    """Build a linear-size Suffix Automaton over ``question`` with per-state thresholds."""
    transitions: list[dict[str, int]] = [{}]
    link: list[int] = [-1]
    length: list[int] = [0]
    end_pos: list[int] = [0]
    last = 0

    for idx, ch in enumerate(question, 1):
        cur = len(length)
        transitions.append({})
        length.append(length[last] + 1)
        link.append(0)
        end_pos.append(idx)
        p = last
        while p != -1 and ch not in transitions[p]:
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
                    transitions[p][ch] = clone
                    p = link[p]
                link[q] = clone
                link[cur] = clone
        last = cur

    sentinel = len(question) + 1
    req_len: list[int] = [sentinel] * len(length)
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


def redact_prompt_echo(value: object, prompt: object) -> str:
    """Remove verbatim request material before a durable receipt is written.

    Models frequently preface an answer by quoting part or all of their input,
    and may also echo a shorter credential token separately later in the same
    reply. Scan all full-prompt and partial qualifying spans in linear
    ``O(|prompt| + |answer|)`` time using a Suffix Automaton over ``prompt``.
    If a highly repetitive input produces an excessive number of overlapping
    qualifying spans, redact the whole answer rather than risking disclosure.
    """
    rendered = str(value or "")
    question = str(prompt or "")
    if not question or not rendered:
        return rendered

    spans: list[tuple[int, int]] = []
    q_len = len(question)
    pos = rendered.find(question)
    while pos != -1:
        spans.append((pos, pos + q_len))
        if len(spans) > _MAX_QUALIFYING_SPANS:
            return REDACTED_ANSWER
        pos = rendered.find(question, pos + q_len)

    if q_len >= _MINIMUM_SECRET_SPAN and len(rendered) >= _MINIMUM_SECRET_SPAN:
        best_start = _build_trigger_starts(question)
        transitions, link, length, req_len = _build_prompt_automaton(question, best_start)
        state = 0
        cur_len = 0
        sam_spans: list[tuple[int, int]] = []
        for j, ch in enumerate(rendered):
            nxt = transitions[state].get(ch)
            if nxt is not None:
                state = nxt
                cur_len += 1
            else:
                while state != -1 and ch not in transitions[state]:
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
                    if len(spans) + len(sam_spans) > _MAX_QUALIFYING_SPANS:
                        return REDACTED_ANSWER
        spans.extend(sam_spans)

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
