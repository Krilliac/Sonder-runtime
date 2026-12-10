"""Pure prompt-echo redaction for durable model-fanout receipts.

A fanout answer is written to a durable receipt, so any verbatim request
material inside it is persistent disclosure. The policy is explicit-input
and side-effect free: it takes the rendered text and the prompt and returns
the text with echoed spans replaced. Moved from ``server.py`` in the WP1
Two-Hundred-Ninety-Sixth Slice with its behaviour byte-for-byte intact.
"""
from __future__ import annotations

import itertools
import re

REDACTED_PROMPT = "<redacted prompt>"
REDACTED_ANSWER = "<redacted fanout answer>"

_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_./:+-]{8,}")
_LABELED_SECRET = re.compile(
    r"(?:api[ _-]?key|token|secret|password|bearer|authorization)",
    re.IGNORECASE,
)
_DIGIT = re.compile(r"\d")
# Every position where a secret label starts, overlapping ones included. At a
# given position at most one alternative can match (the alternatives differ in
# their first two letters, and ``api`` is followed either by one separator or by
# ``k``), so the captured group is the only label match starting there.
_LABEL_AT = re.compile(f"(?=({_LABELED_SECRET.pattern}))", _LABELED_SECRET.flags)

# A whole prompt block of 12 chars starting at a multiple of 12 is a seed: the
# earlier scan sampled the prompt that way, and short echoes keep its rule.
_BLOCK_SIZE = 12
_CREDENTIAL_SIZE = 8
_MINIMUM_SPAN = 24
# Hard input-size cap, not a work budget: the scan is O(len(prompt) +
# len(answer)) time and memory. Fanout prompts are capped at 16,000 chars when
# a run is created; a batch child's prompt travels in a sealed token that may
# hold at most 64,000 chars, so its plaintext is smaller. Anything larger is
# not a fanout prompt, and the answer is withheld rather than scanned.
_MAX_PROMPT_CHARS = 64_000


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


def _credential_seed_positions(question: str) -> list[int]:
    """Every start of an 8-char seed inside a digit-bearing credential run or at a secret label.

    A prompt occurrence of a short (8-23 char) echo counts only when it covers
    one of these 8-char seeds or a whole aligned 12-char block. Seeds come
    only from digit-bearing credential runs and secret labels (overlapping
    ones included), so common identifiers and English n-grams are not treated
    as credentials. Every position of such a run is a seed, with no sampling
    and no cap: a gap would let an echoed secret reach a durable receipt.
    At most ``len(question) + 1`` positions per source; O(len(question)).
    """
    size = len(question)
    positions: list[int] = []
    if size < _CREDENTIAL_SIZE:
        return positions
    for run in _CREDENTIAL_RUN.finditer(question):
        run_start, run_end = run.span()
        if _DIGIT.search(question, run_start, run_end) is not None:
            positions.extend(range(run_start, run_end - _CREDENTIAL_SIZE + 1))
    for label in _LABEL_AT.finditer(question):
        positions.append(min(label.start(), size - _CREDENTIAL_SIZE))
    return positions


def _credential_starts(text: str) -> list[int]:
    """``starts[end]``: the largest ``start`` whose ``text[start:end]`` looks like a credential.

    "Looks like a credential" is ``_LABELED_SECRET.search(fragment)`` or
    ``_has_compact_credential(fragment)``; ``-1`` when no fragment ending at
    ``end`` qualifies. Both predicates hold for every superstring of a
    qualifying fragment, so ``text[start:end]`` qualifies exactly when
    ``start <= starts[end]``. A compact credential is a window of 8 run
    characters at ``a`` and a digit at ``d >= a`` with no newline in between,
    which is what ``_has_compact_credential`` accepts. O(len(text)).
    """
    size = len(text)
    starts = [-1] * (size + 1)
    for label in _LABEL_AT.finditer(text):
        start, end = label.start(1), label.end(1)
        starts[end] = max(starts[end], start)
    digits = [digit.start() for digit in _DIGIT.finditer(text)]
    digit_index = 0
    line_end = -1
    # Runs arrive in order, so the next newline and the next digit after each
    # run are found by pointers that only move forward.
    for run in _CREDENTIAL_RUN.finditer(text):
        run_start, run_end = run.span()
        if line_end < run_end:
            line_end = text.find("\n", run_end)
            if line_end < 0:
                line_end = size
        while digit_index < len(digits) and digits[digit_index] < run_end:
            digit_index += 1
        nearest_digit = -1
        if digit_index < len(digits) and digits[digit_index] < line_end:
            nearest_digit = digits[digit_index]
        for start in range(run_end - 1, run_start - 1, -1):
            # Run characters are ASCII, where ``\d`` is exactly 0-9.
            if "0" <= text[start] <= "9":
                nearest_digit = start
            if nearest_digit >= 0 and start + _CREDENTIAL_SIZE <= run_end:
                end = max(start + _CREDENTIAL_SIZE, nearest_digit + 1)
                starts[end] = max(starts[end], start)
    return list(itertools.accumulate(starts, max))


def _window_thresholds(question: str) -> list[int]:
    """``widths[p]``: the narrowest prompt window ending at ``question[p]`` that counts.

    A window of 8-23 chars counts when it looks like a credential and covers a
    seed: a whole aligned 12-char block of the prompt or a position from
    ``_credential_seed_positions``. Both properties hold for every wider window
    with the same end, so a window of width ``w`` ending at ``p`` counts exactly
    when ``w >= widths[p]``; ``_MINIMUM_SPAN`` means none does. O(len(question)).
    """
    size = len(question)
    qualifying = _credential_starts(question)
    latest_seed = [-1] * size
    for position in _credential_seed_positions(question):
        latest_seed[position] = position
    latest_seed = list(itertools.accumulate(latest_seed, max))
    widths: list[int] = []
    for end in range(1, size + 1):
        seed_width = _MINIMUM_SPAN
        if end >= _BLOCK_SIZE:
            seed_width = end - (end - _BLOCK_SIZE) // _BLOCK_SIZE * _BLOCK_SIZE
        if end >= _CREDENTIAL_SIZE and latest_seed[end - _CREDENTIAL_SIZE] >= 0:
            seed_width = min(seed_width, end - latest_seed[end - _CREDENTIAL_SIZE])
        credential_width = end - qualifying[end] if qualifying[end] >= 0 else _MINIMUM_SPAN
        widths.append(min(_MINIMUM_SPAN, max(seed_width, credential_width)))
    return widths


def _narrowest_widths(question: str, links: list[int], depths: list[int], prefix_states: list[int]) -> list[int]:
    """Per automaton state, the narrowest counting width over all its prompt occurrences.

    A state's occurrences end at the prefix states in its suffix-link
    subtree, so each prefix's ``_window_thresholds`` value is folded into its
    ancestors, deepest first; a counting sort by depth keeps this linear.
    """
    narrowest = [_MINIMUM_SPAN] * len(depths)
    for state, width in zip(prefix_states, _window_thresholds(question), strict=True):
        narrowest[state] = width
    by_depth = [0] * (len(question) + 2)
    for depth in depths:
        by_depth[depth + 1] += 1
    by_depth = list(itertools.accumulate(by_depth))
    order = [0] * len(depths)
    for state, depth in enumerate(depths):
        order[by_depth[depth]] = state
        by_depth[depth] += 1
    for state in reversed(order):
        parent = links[state]
        if parent >= 0 and narrowest[state] < narrowest[parent]:
            narrowest[parent] = narrowest[state]
    return narrowest


def _echo_blocks(rendered: str, question: str) -> list[tuple[int, int]]:
    """Merged ``(start, end)`` answer spans to redact, in order.

    A span qualifies when it occurs in the prompt and is 24+ chars, or is 8-23
    chars and has a prompt occurrence that counts (``_window_thresholds``).
    The prompt goes into a suffix automaton (at most ``2 * len(question)``
    states), and the answer is matched against it once: at each answer index
    the current state and length give the longest prompt substring ending
    there, and its suffix-link chain gives every shorter one. Each state keeps
    the narrowest counting width over all prompt occurrences in its class.
    For each end only the longest qualifying span matters, since the others
    lie inside it. Spans that overlap or touch merge, as they always did.
    O(len(question) + len(rendered)), with at most 16 widths checked per end.
    """
    transitions: list[dict[str, int]] = [{}]
    links = [-1]
    depths = [0]
    prefix_states: list[int] = []
    last = 0
    for char in question:
        current = len(depths)
        transitions.append({})
        links.append(0)
        depths.append(depths[last] + 1)
        state = last
        while state >= 0 and char not in transitions[state]:
            transitions[state][char] = current
            state = links[state]
        if state >= 0:
            target = transitions[state][char]
            if depths[state] + 1 == depths[target]:
                links[current] = target
            else:
                clone = len(depths)
                transitions.append(dict(transitions[target]))
                links.append(links[target])
                depths.append(depths[state] + 1)
                while state >= 0 and transitions[state].get(char) == target:
                    transitions[state][char] = clone
                    state = links[state]
                links[target] = clone
                links[current] = clone
        prefix_states.append(current)
        last = current

    narrowest: list[int] = []
    blocks: list[tuple[int, int]] = []
    state = length = 0
    for index, char in enumerate(rendered):
        while state and char not in transitions[state]:
            state = links[state]
            length = depths[state]
        following = transitions[state].get(char)
        if following is None:
            length = 0
            continue
        state = following
        length += 1
        if length < _CREDENTIAL_SIZE:
            continue
        end = index + 1
        if length >= _MINIMUM_SPAN:
            start = end - length
        else:
            if not narrowest:
                narrowest = _narrowest_widths(question, links, depths, prefix_states)
            start = -1
            node = state
            for width in range(length, _CREDENTIAL_SIZE - 1, -1):
                # ``width >= 8`` keeps this walk above the root.
                while depths[links[node]] >= width:
                    node = links[node]
                if narrowest[node] <= width:
                    start = end - width
                    break
            if start < 0:
                continue
        while blocks and start <= blocks[-1][1]:
            start = min(start, blocks[-1][0])
            blocks.pop()
        blocks.append((start, end))
    return blocks


def _redaction_blocks(rendered: str, question: str) -> list[tuple[int, int]] | None:
    """Merged ``(start, end)`` answer spans to redact, or ``None`` past the prompt cap.

    Whole-prompt occurrences (left to right, non-overlapping, as
    ``str.replace`` finds them) are marked first, and the echo scan still runs
    over the original answer, so a whole echo can neither hide a partial echo
    elsewhere nor create one: the scan never sees a replacement marker. The
    two span lists are merged by the same overlap-or-touch rule.
    """
    exact: list[tuple[int, int]] = []
    found = rendered.find(question)
    while found >= 0:
        exact.append((found, found + len(question)))
        found = rendered.find(question, found + len(question))
    if len(question) < _CREDENTIAL_SIZE or len(rendered) < _CREDENTIAL_SIZE:
        scanned: list[tuple[int, int]] = []
    elif len(question) > _MAX_PROMPT_CHARS:
        return None
    else:
        scanned = _echo_blocks(rendered, question)
    blocks: list[tuple[int, int]] = []
    for start, end in sorted(exact + scanned):
        if blocks and start <= blocks[-1][1]:
            blocks[-1] = (blocks[-1][0], max(blocks[-1][1], end))
        else:
            blocks.append((start, end))
    return blocks


def redact_prompt_echo(value: object, prompt: object) -> str:
    """Remove verbatim request material before a durable receipt is written.

    Models frequently preface an answer by quoting only part of their input,
    rather than echoing the whole prompt.  The receipt is durable, so a
    full-string replacement alone would turn that small presentation choice
    into persistent disclosure.  Find qualifying spans independently, rather
    than using an order-dependent sequence alignment: models can quote prompt
    excerpts in a different order.

    Every whole-prompt echo is redacted, and so is every answer span of 24+
    chars that occurs anywhere in the prompt and every credential-shaped 8-23
    char span with a prompt occurrence that covers a seed (see
    ``_window_thresholds``); a whole echo no longer stops the search for
    partial ones. Spans that overlap or touch share one marker. This redacts
    everything the earlier seed-and-extend scan redacted whenever it finished
    within its budgets, and more: it has no seed cap or sampling and no work
    budget, and runs in O(len(prompt) + len(answer)), so ordinary repetitive
    answers (code, logs, JSON) are no longer replaced wholesale. The only
    whole-answer fallback is the hard prompt-size cap ``_MAX_PROMPT_CHARS``.
    """
    rendered = str(value or "")
    question = str(prompt or "")
    if not question or not rendered:
        return rendered
    blocks = _redaction_blocks(rendered, question)
    if blocks is None:
        return REDACTED_ANSWER
    if not blocks:
        return rendered
    parts: list[str] = []
    cursor = 0
    for start, end in blocks:
        parts.append(rendered[cursor:start])
        parts.append(REDACTED_PROMPT)
        cursor = end
    parts.append(rendered[cursor:])
    return "".join(parts)
