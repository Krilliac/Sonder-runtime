"""Pure prompt-echo redaction for durable model-fanout receipts.

A fanout answer is written to a durable receipt, so any verbatim request
material inside it is persistent disclosure. The policy is explicit-input
and side-effect free: it takes the rendered text and the prompt and returns
the text with echoed spans replaced. Moved from ``server.py`` in the WP1
Two-Hundred-Ninety-Sixth Slice with its behaviour byte-for-byte intact.
"""
from __future__ import annotations

import bisect
import re

REDACTED_PROMPT = "<redacted prompt>"
REDACTED_ANSWER = "<redacted fanout answer>"

_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_./:+-]{8,}")
_LABELED_SECRET = re.compile(
    r"(?:api[ _-]?key|token|secret|password|bearer|authorization)",
    re.IGNORECASE,
)
_DIGIT = re.compile(r"\d")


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


def _credential_seed_positions(question: str, cred_seed_size: int) -> dict[str, list[int]]:
    """Index 8-char seeds inside credential-shaped runs and secret labels.

    The general 12-char block index guarantees catching any echoed span of
    length >= 23, which leaves 8-22 char credentials straddling a 12-char
    boundary unseeded. Extracting targeted 8-char seeds only from digit-bearing
    credential runs and secret-label prefixes closes that gap without adding
    common English n-grams that would exhaust the comparison budget on prose.
    """
    seeds: dict[str, list[int]] = {}
    qlen = len(question)
    if qlen < cred_seed_size:
        return seeds
    budget = 4096

    def _add(pos: int) -> None:
        nonlocal budget
        if budget <= 0 or pos < 0 or pos + cred_seed_size > qlen:
            return
        bucket = seeds.setdefault(question[pos:pos + cred_seed_size], [])
        if not bucket or bucket[-1] != pos:
            bucket.append(pos)
            budget -= 1

    for match in _CREDENTIAL_RUN.finditer(question):
        token = match.group(0)
        if _DIGIT.search(token) is None:
            continue
        start, end = match.start(), match.end()
        step = 1 if (end - start) <= 64 else 4
        for pos in range(start, end - cred_seed_size + 1, step):
            _add(pos)
        _add(end - cred_seed_size)

    for match in _LABELED_SECRET.finditer(question):
        pos = min(match.start(), qlen - cred_seed_size)
        _add(pos)

    return seeds


def redact_prompt_echo(value: object, prompt: object) -> str:
    """Remove verbatim request material before a durable receipt is written.

    Models frequently preface an answer by quoting only part of their input,
    rather than echoing the whole prompt.  The receipt is durable, so a
    full-string replacement alone would turn that small presentation choice
    into persistent disclosure.  Find qualifying spans independently, rather
    than using an order-dependent sequence alignment: models can quote prompt
    excerpts in a different order.  The scan has fixed budgets on extension
    comparisons and on candidate seed pairs (zero-extension pairs included);
    if a highly repetitive input exhausts it, redact the whole answer instead
    of risking disclosure or holding up a fanout worker.
    """
    rendered = str(value or "")
    question = str(prompt or "")
    if not question or not rendered:
        return rendered
    if question in rendered:
        return rendered.replace(question, "<redacted prompt>")
    seed_size, cred_seed_size, minimum_span, comparison_budget = 12, 8, 24, 128_000
    # Every candidate (source seed, response seed) pair costs one unit, even a
    # pair that extends zero characters, so the scan is O(pair_budget).
    pair_budget = 192_000
    if len(question) < cred_seed_size or len(rendered) < cred_seed_size:
        return rendered

    spans: list[tuple[int, int]] = []
    comparisons = 0
    pairs = 0
    # Maximal matching runs already extended, per diagonal
    # (response - source): sorted left edges and left -> right edge. Runs on
    # one diagonal are maximal, so they are disjoint, and any seed whose
    # response start falls inside one would extend to exactly that run again.
    # Seeds are not visited in position order, so only that containment test
    # is a safe skip; a seed before or after a known run must be extended.
    covered_lefts: dict[int, list[int]] = {}
    covered_rights: dict[int, dict[int, int]] = {}

    def _already_extended(diag: int, response_start: int) -> bool:
        lefts = covered_lefts.get(diag)
        if not lefts:
            return False
        index = bisect.bisect_right(lefts, response_start) - 1
        return index >= 0 and response_start < covered_rights[diag][lefts[index]]

    def _record_extended(diag: int, left: int, right: int) -> None:
        rights = covered_rights.setdefault(diag, {})
        if left not in rights:
            bisect.insort(covered_lefts.setdefault(diag, []), left)
        rights[left] = right

    def _scan_seeds(source_seeds: dict[str, list[int]], width: int) -> bool:
        nonlocal comparisons, pairs
        if not source_seeds or len(rendered) < width:
            return True
        response_seeds: dict[str, list[int]] = {}
        for response_start in range(0, len(rendered) - width + 1):
            seed = rendered[response_start:response_start + width]
            if seed in source_seeds:
                response_seeds.setdefault(seed, []).append(response_start)
        for seed, source_positions in source_seeds.items():
            for source_start in source_positions:
                for response_start in response_seeds.get(seed, ()):
                    pairs += 1
                    if pairs > pair_budget:
                        return False
                    diag = response_start - source_start
                    if _already_extended(diag, response_start):
                        continue
                    left_source, left_response = source_start, response_start
                    while left_source and left_response and question[left_source - 1] == rendered[left_response - 1]:
                        comparisons += 1
                        if comparisons > comparison_budget:
                            return False
                        left_source -= 1; left_response -= 1
                    right_source = source_start + width
                    right_response = response_start + width
                    while (right_source < len(question) and right_response < len(rendered)
                           and question[right_source] == rendered[right_response]):
                        comparisons += 1
                        if comparisons > comparison_budget:
                            return False
                        right_source += 1; right_response += 1
                    _record_extended(diag, left_response, right_response)
                    size = right_response - left_response
                    fragment = question[left_source:right_source]
                    labeled_secret = _LABELED_SECRET.search(fragment)
                    compact_credential = _has_compact_credential(fragment)
                    if size >= minimum_span or (size >= cred_seed_size and (labeled_secret or compact_credential)):
                        spans.append((left_response, right_response))
        return True

    # Sampling every seed_size characters guarantees catching every shared span
    # of at least two seeds (>= 24 chars): such a span contains one complete
    # sampled seed, and the per-diagonal skip above only drops seeds that lie
    # inside a run that was already extended and recorded.
    if len(question) >= seed_size and len(rendered) >= seed_size:
        source_seeds: dict[str, list[int]] = {}
        for source_start in range(0, len(question) - seed_size + 1, seed_size):
            source_seeds.setdefault(question[source_start:source_start + seed_size], []).append(source_start)
        if not _scan_seeds(source_seeds, seed_size):
            return "<redacted fanout answer>"

    cred_seeds = _credential_seed_positions(question, cred_seed_size)
    if not _scan_seeds(cred_seeds, cred_seed_size):
        return "<redacted fanout answer>"

    if not spans:
        return rendered
    # SequenceMatcher reports non-overlapping blocks, but merge defensively so
    # this stays correct if its implementation or our thresholds change.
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
        parts.append("<redacted prompt>")
        cursor = end
    parts.append(rendered[cursor:])
    return "".join(parts)
