"""Fanout prompt-echo redaction lives in the domain; the root name is an alias."""
import bisect
import random
import re
import time

import server
from sonder_runtime.domain import fanout_redaction
from sonder_runtime.domain.fanout_receipts import safe_answer


def test_root_helper_is_an_identity_preserving_alias():
    assert server._fanout_redact_prompt_echo is fanout_redaction.redact_prompt_echo


def test_a_full_echo_is_replaced_and_short_text_is_untouched():
    prompt = "please summarize the quarterly ledger for the finance team"
    assert fanout_redaction.redact_prompt_echo("A: " + prompt + ".", prompt) == "A: <redacted prompt>."
    assert fanout_redaction.redact_prompt_echo("fine", prompt) == "fine"
    assert fanout_redaction.redact_prompt_echo("anything", "") == "anything"
    assert fanout_redaction.redact_prompt_echo("", prompt) == ""


def test_a_partial_quotation_of_the_prompt_is_redacted_by_span():
    prompt = "please summarize the quarterly ledger for the finance team"
    rendered = "Sure. You asked me to summarize the quarterly ledger for the finance team, here it is."

    # The matched span grows over the shared leading space, as it always did.
    assert fanout_redaction.redact_prompt_echo(rendered, prompt) == (
        "Sure. You asked me to<redacted prompt>, here it is."
    )


def test_a_short_labelled_credential_span_is_redacted():
    prompt = "token=abc12345 rotate it"

    # The span includes the trailing space shared with the prompt.
    assert fanout_redaction.redact_prompt_echo("I saw token=abc12345 in the request", prompt) == (
        "I saw <redacted prompt>in the request"
    )


def test_short_and_unaligned_prompt_credentials_are_redacted():
    # 20-char credential straddling a 12-char seed boundary (offsets 1..21).
    aws_prompt = " AKIAIOSFODNN7EXAMPLE check this"
    aws_out = fanout_redaction.redact_prompt_echo("The key is `AKIAIOSFODNN7EXAMPLE`.", aws_prompt)
    assert "AKIAIOSFODNN7EXAMPLE" not in aws_out
    assert "<redacted prompt>" in aws_out

    # 10-char credential (< old seed_size=12).
    short_prompt = "Use code Ab9xK2mQ7z now"
    short_out = fanout_redaction.redact_prompt_echo("Confirmed `Ab9xK2mQ7z`.", short_prompt)
    assert "Ab9xK2mQ7z" not in short_out
    assert "<redacted prompt>" in short_out

    # 8-char credential inside an 11-char prompt (< old len < 12 early exit).
    tiny_prompt = " x9K2mQ7z !"
    tiny_out = fanout_redaction.redact_prompt_echo("Got x9K2mQ7z back", tiny_prompt)
    assert "x9K2mQ7z" not in tiny_out
    assert "<redacted prompt>" in tiny_out

    # Labeled secret without digits straddling a 12-char boundary.
    labeled_prompt = "please rotate password=mysecretphrase tomorrow"
    labeled_out = fanout_redaction.redact_prompt_echo("Using password=mysecretphrase.", labeled_prompt)
    assert "mysecretphrase" not in labeled_out
    assert "<redacted prompt>" in labeled_out


def test_an_echo_sharing_a_diagonal_with_a_later_long_run_is_redacted():
    # The 12-char pass extends the trailing tail on diagonal 0 first; the
    # credential echoed earlier on the same diagonal must still be extended
    # by the 8-char pass rather than skipped as "already covered".
    cred = "k3Y9pQ2rT7vW1xZ8m"
    tail = " please review the attached configuration file before deploying it"
    prompt = "abcde" + cred + "!" + tail
    rendered = "VWXYZ" + cred + "?" + tail
    out = fanout_redaction.redact_prompt_echo(rendered, prompt)
    assert cred not in out
    assert out == "VWXYZ<redacted prompt>?<redacted prompt>"


def test_a_repeated_aligned_block_does_not_hide_a_separate_echoed_run():
    # 'A'*12 occurs at source 0 and 60; its later occurrence extends to the
    # end of the response on diagonal 0, which must not hide the separate
    # 35-char verbatim run at 24..59 that sits on the same diagonal.
    tail = " and then the report continues with more ordinary prose"
    prompt = (
        "A" * 12 + "b" * 12 + "qrstuvwxyzab" + "cdefghijklmn" + "opqrstuvwxyz"
        + "A" * 12 + tail
    )
    chars = list(prompt)
    chars[12:24] = "#" * 12
    chars[59] = "#"
    rendered = "".join(chars)
    leaked = "qrstuvwxyzabcdefghijklmnopqrstuvwxy"
    assert leaked in rendered and leaked in prompt
    out = fanout_redaction.redact_prompt_echo(rendered, prompt)
    assert leaked not in out
    assert out == "A" * 12 + "#" * 12 + "<redacted prompt>#<redacted prompt>"

FALLBACK = "<redacted fanout answer>"


# Reference implementation: 7b063c0ea's seed-and-extend scan (before the pair
# budget and before the linear rewrite), kept verbatim so the differential
# tests can prove the linear scan redacts at least as much whenever it
# finishes. Two additions only: the optional ``record`` list receives the
# redacted spans, and the 8-char seed index is 7b063c0ea's copy below (the
# module's version no longer caps or samples seeds).
def _reference_credential_seed_positions(question: str, cred_seed_size: int) -> dict[str, list[int]]:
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

    for match in fanout_redaction._CREDENTIAL_RUN.finditer(question):
        token = match.group(0)
        if fanout_redaction._DIGIT.search(token) is None:
            continue
        start, end = match.start(), match.end()
        step = 1 if (end - start) <= 64 else 4
        for pos in range(start, end - cred_seed_size + 1, step):
            _add(pos)
        _add(end - cred_seed_size)

    for match in fanout_redaction._LABELED_SECRET.finditer(question):
        pos = min(match.start(), qlen - cred_seed_size)
        _add(pos)

    return seeds


def _reference_redact_prompt_echo(value: object, prompt: object, record: list | None = None) -> str:
    """Remove verbatim request material before a durable receipt is written.

    Models frequently preface an answer by quoting only part of their input,
    rather than echoing the whole prompt.  The receipt is durable, so a
    full-string replacement alone would turn that small presentation choice
    into persistent disclosure.  Find qualifying spans independently, rather
    than using an order-dependent sequence alignment: models can quote prompt
    excerpts in a different order.  The scan has a fixed comparison budget;
    if a highly repetitive input exhausts it, redact the whole answer instead
    of risking disclosure or holding up a fanout worker.
    """
    rendered = str(value or "")
    question = str(prompt or "")
    if not question or not rendered:
        return rendered
    if question in rendered:
        if record is not None:
            found = rendered.find(question)
            while found >= 0:
                record.append((found, found + len(question)))
                found = rendered.find(question, found + len(question))
        return rendered.replace(question, "<redacted prompt>")
    seed_size, cred_seed_size, minimum_span, comparison_budget = 12, 8, 24, 128_000
    if len(question) < cred_seed_size or len(rendered) < cred_seed_size:
        return rendered

    spans: list[tuple[int, int]] = []
    comparisons = 0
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
        nonlocal comparisons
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
                    labeled_secret = fanout_redaction._LABELED_SECRET.search(fragment)
                    compact_credential = fanout_redaction._has_compact_credential(fragment)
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

    cred_seeds = _reference_credential_seed_positions(question, cred_seed_size)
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
    if record is not None:
        record.extend(merged)
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(rendered[cursor:start])
        parts.append("<redacted prompt>")
        cursor = end
    parts.append(rendered[cursor:])
    return "".join(parts)


# ---------------------------------------------------------------------------
# Generators shared by the differential, no-fallback and timing tests.

_SMALL_ALPHABETS = ("ab", "abc", "abcd1", "abcdefgh", "ab1 \n", "a1_.-x \n", "aB9:", "tokenx1 ", "secretk9\n -")
_SMALL_WORDS = (
    "token", "Secret", "api_key", "apikey", "API-KEY", "password", "bearer", "authorization",
    "secretoken", "x9K2mQ7z", "AKIAIOSFODNN7EXAMPLE", "\n", " ", "=", "123", "abcdefghijklmnop0",
)


def _small_case(rng):
    if rng.random() < 0.6:
        alphabet = rng.choice(_SMALL_ALPHABETS)
        question = "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 200)))
    else:
        words = _SMALL_WORDS + (rng.choice(_SMALL_ALPHABETS),)
        question = "".join(rng.choice(words) for _ in range(rng.randint(2, 40)))
    pieces = []
    for _ in range(rng.randint(1, 7)):
        if rng.random() < 0.05:
            pieces.append(question)
        elif rng.random() < 0.6:
            start = rng.randrange(len(question))
            pieces.append(question[start:start + rng.randint(4, 60)])
        elif rng.random() < 0.5:
            pieces.append(rng.choice(_SMALL_WORDS))
        else:
            alphabet = rng.choice(_SMALL_ALPHABETS)
            pieces.append("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 20))))
    return question, "".join(pieces)


def _cpp_lines(rng, vocabulary, count, *, digits, comment=False):
    """C++-like lines nested up to 20 spaces deep; identifiers come only from ``vocabulary``.

    With ``comment`` every line ends in a ``// word`` comment, so no line end
    (and so no newline-plus-indentation run) matches an uncommented line's.
    """
    lines, depth = [], 1
    for _ in range(count):
        indent = "    " * depth
        name = "_".join(rng.choice(vocabulary) for _ in range(rng.randint(1, 3)))
        call = f"{rng.choice(vocabulary)}({rng.choice(vocabulary)}, {rng.choice(vocabulary)})"
        if digits:
            call = call[:-1] + f", {rng.randint(0, 99999)})"
        roll = rng.random()
        if roll < 0.2 and depth < 5:
            lines.append(f"{indent}if ({name}->{call}) {{")
            depth += 1
        elif roll < 0.35 and depth > 1:
            depth -= 1
            lines.append("    " * depth + f"}} // {name}")
        else:
            lines.append(f"{indent}{name} = {call};")
        if comment:
            lines[-1] += " // " + rng.choice(vocabulary)
    return lines


def _log_lines(rng, count):
    return [
        f"2026-12-09T10:{i // 60 % 60:02d}:{i % 60:02d}.{i % 1000:03d}Z INFO  [sonder.fanout.worker] "
        f"run_id=r{i % 7} model=qwen-{i % 3} status=ok elapsed_ms={rng.randint(10, 9999)}"
        for i in range(count)
    ]


def _json_lines(rng, count):
    import json

    items = [
        {"id": i, "name": f"item-{i}", "enabled": bool(i % 2), "tags": ["alpha", "beta"],
         "config": {"timeout_ms": 5000, "retries": rng.randint(1, 5), "endpoint": f"/api/v1/items/{i}"}}
        for i in range(count)
    ]
    return json.dumps({"items": items}, indent=2).split("\n")


def _quote_and_edit(rng, prompt_lines, target, *, fresh=()):
    """An answer that quotes runs of prompt lines, edits some of them, and adds new text."""
    out = ["I reviewed the code. Changes below.\n"]
    while sum(map(len, out)) < target:
        first = rng.randrange(len(prompt_lines))
        chunk = list(prompt_lines[first:first + rng.randint(2, 12)])
        for index, line in enumerate(chunk):
            roll = rng.random()
            if roll < 0.15:
                chunk[index] = line.replace("=", "= ")
            elif roll < 0.25 and fresh:
                cut = rng.randrange(len(line) + 1)
                chunk[index] = line[:cut] + rng.choice(fresh) + line[cut:]
        out.append("```\n" + "\n".join(chunk) + "\n```\nThis block should be refactored.\n")
    return "".join(out)


def _realistic_cases(rng, prompt_chars, answer_chars):
    vocabulary = ["alpha", "beta", "gamma", "delta", "items", "count", "value", "frame", "cache", "index"]
    cpp = "\n".join(_cpp_lines(rng, vocabulary, prompt_chars // 20, digits=True))[:prompt_chars]
    log = "\n".join(_log_lines(rng, prompt_chars // 80))[:prompt_chars]
    data = "\n".join(_json_lines(rng, prompt_chars // 150))[:prompt_chars]
    for name, prompt in (("cpp", cpp), ("log", log), ("json", data)):
        lines = prompt.split("\n")
        yield name + "/quote", prompt, _quote_and_edit(rng, lines, answer_chars, fresh=("tmp", "x7", "next"))
        rewritten = "\n".join(line + "  // changed" if rng.random() < 0.1 else line for line in lines)
        yield name + "/rewrite", prompt, "Here is the updated file:\n\n```\n" + rewritten[:answer_chars] + "\n```\n"


def _shares_24_chars(prompt, answer):
    """Independent check: any common substring of 24+ chars contains a common 24-gram."""
    grams = {prompt[i:i + 24] for i in range(len(prompt) - 23)}
    return any(answer[i:i + 24] in grams for i in range(len(answer) - 23))


def _redact_24_grams(prompt, answer):
    """Independent oracle for the 24+ char rule: cover every answer 24-gram found in the prompt."""
    grams = {prompt[i:i + 24] for i in range(len(prompt) - 23)}
    covered = [False] * len(answer)
    for i in range(len(answer) - 23):
        if answer[i:i + 24] in grams:
            covered[i:i + 24] = [True] * 24
    parts, index = [], 0
    while index < len(answer):
        if covered[index]:
            while index < len(answer) and covered[index]:
                index += 1
            parts.append("<redacted prompt>")
        else:
            parts.append(answer[index])
            index += 1
    return "".join(parts)


def _brute_force_redaction(rendered, question):
    """Independent oracle: the redaction rule written out over every answer substring."""
    if not question or not rendered:
        return rendered
    covered = [False] * len(rendered)
    occurrence = rendered.find(question)
    while occurrence >= 0:
        covered[occurrence:occurrence + len(question)] = [True] * len(question)
        occurrence = rendered.find(question, occurrence + len(question))
    seeds = set(fanout_redaction._credential_seed_positions(question)) if len(question) >= 8 else set()
    blocks = range(0, len(question) - 11, 12)
    for start in range(len(rendered) if len(question) >= 8 else 0):
        for end in range(start + 8, len(rendered) + 1):
            fragment, width = rendered[start:end], end - start
            occurrence = question.find(fragment)
            if occurrence < 0:
                break
            if width >= 24:
                covered[start:end] = [True] * width
                continue
            if not (fanout_redaction._LABELED_SECRET.search(fragment) or fanout_redaction._has_compact_credential(fragment)):
                continue
            while occurrence >= 0:
                if any(occurrence <= block <= occurrence + width - 12 for block in blocks) or any(
                    occurrence <= seed <= occurrence + width - 8 for seed in seeds
                ):
                    covered[start:end] = [True] * width
                    break
                occurrence = question.find(fragment, occurrence + 1)
    parts, index = [], 0
    while index < len(rendered):
        if covered[index]:
            while index < len(rendered) and covered[index]:
                index += 1
            parts.append("<redacted prompt>")
        else:
            parts.append(rendered[index])
            index += 1
    return "".join(parts)


def _covered(spans):
    return {index for start, end in spans for index in range(start, end)}


def _one_marker_per_run(text):
    return re.sub("(?:<redacted prompt>)+", "<redacted prompt>", text)


def _compare_with_reference(response, question):
    """``"fallback"``, ``"same"`` or ``"more"``; fails unless new redacts every char old did.

    Where both redact the same characters the outputs must match, except that
    adjacent whole-prompt echoes now share one marker (old: one each).
    """
    record = []
    old = _reference_redact_prompt_echo(response, question, record)
    new = fanout_redaction.redact_prompt_echo(response, question)
    blocks = fanout_redaction._redaction_blocks(response, question)
    assert new != FALLBACK and blocks is not None
    if old == FALLBACK:
        return "fallback"
    old_covered, new_covered = _covered(record), _covered(blocks)
    assert old_covered <= new_covered, (question, response)
    if old_covered == new_covered:
        assert _one_marker_per_run(new) == _one_marker_per_run(old), (question, response)
        return "same"
    return "more"


# ---------------------------------------------------------------------------
# 1. Differential: wherever 7b063c0ea's scan finished, the linear scan
#    redacts every character it did, and the output is the same unless a span
#    was added. Every echo of 24+ chars contains a whole aligned 12-char prompt
#    block, so the old scan reached all of them; spans are added only where the
#    old seed index sampled or capped seeds, where overlapping secret labels
#    hid a label, or where a whole-prompt echo stopped the scan.


def test_linear_redaction_covers_the_reference_on_random_small_cases():
    rng = random.Random(1207)
    outcomes = {"same": 0, "more": 0, "fallback": 0}
    for _ in range(2500):
        question, response = _small_case(rng)
        outcomes[_compare_with_reference(response, question)] += 1
    assert sum(outcomes.values()) == 2500
    assert outcomes["same"] + outcomes["more"] >= 2400
    assert outcomes["more"] >= 1


def test_linear_redaction_covers_the_reference_on_realistic_cases():
    rng = random.Random(916)
    outcomes = {"same": 0, "more": 0, "fallback": 0}
    for _ in range(4):
        for name, question, response in _realistic_cases(rng, 2_000, 2_500):
            outcomes[_compare_with_reference(response, question)] += 1
            assert fanout_redaction.redact_prompt_echo(response, question) != response, name
    assert outcomes["fallback"] == 0
    assert outcomes["same"] + outcomes["more"] == 24


def test_linear_redaction_matches_a_brute_force_oracle():
    rng = random.Random(4242)
    compared = 0
    for _ in range(400):
        question, response = _small_case(rng)
        response = response[:120]
        assert fanout_redaction.redact_prompt_echo(response, question) == _brute_force_redaction(response, question), (
            question, response,
        )
        compared += 1
    assert compared == 400


def test_credential_starts_agree_with_the_credential_predicates():
    # The scan decides "looks like a credential" for every fragment through
    # _credential_starts; it must agree with the two predicates it replaces,
    # including a Unicode digit (\d) and a case-folded label (Kelvin sign K).
    rng = random.Random(77)
    alphabet = "ab1_.:-+ \n=٣" + "tokenseclaplyw"
    words = (
        "token", "toKen", "SECRET", "api key", "api-key", "apikey", "paſſword", "bearer", "autho",
        "rization", "abcdefgh",
    )
    checked = 0
    for _ in range(250):
        pieces = (rng.choice(alphabet) if rng.random() < 0.7 else rng.choice(words) for _ in range(rng.randint(1, 30)))
        text = "".join(pieces)[:60]
        starts = fanout_redaction._credential_starts(text)
        for end in range(len(text) + 1):
            for start in range(end + 1):
                fragment = text[start:end]
                expected = bool(
                    fanout_redaction._LABELED_SECRET.search(fragment) or fanout_redaction._has_compact_credential(fragment)
                )
                assert (start <= starts[end]) == expected, (text, start, end)
                checked += 1
    assert checked > 50_000


# ---------------------------------------------------------------------------
# 2. No whole-answer fallback for ordinary answers.

_PROMPT_WORDS = ["alpha", "beta", "gamma", "delta", "epsilon", "items", "frame", "cache", "index", "layer", "joint", "mesh"]
_ANSWER_WORDS = ["north", "south", "orbit", "pulse", "quark", "rover", "sonar", "tundra", "umbra", "vortex", "wharf", "zenith"]


def test_new_deeply_indented_code_is_returned_unredacted():
    rng = random.Random(5)
    question = "\n".join(_cpp_lines(rng, _PROMPT_WORDS, 1_200, digits=False))[:16_000]
    response = "\n".join(_cpp_lines(rng, _ANSWER_WORDS, 1_200, digits=False, comment=True))[:27_000]
    assert len(question) == 16_000 and len(response) == 27_000
    # Preconditions, checked independently of the code under test: nothing of
    # 24+ chars is shared, and there is no digit or secret label, so nothing
    # in the answer can qualify for redaction.
    assert not _shares_24_chars(question, response)
    assert not any(ch.isdigit() for ch in response)
    assert fanout_redaction._LABELED_SECRET.search(response) is None
    # The old scan exhausted its budget on the shared indentation and wiped it.
    assert _reference_redact_prompt_echo(response, question) == FALLBACK
    assert fanout_redaction.redact_prompt_echo(response, question) == response


def test_a_quoting_answer_redacts_exactly_the_long_echoes():
    rng = random.Random(6)
    question = "\n".join(_cpp_lines(rng, _PROMPT_WORDS, 1_200, digits=False))[:16_000]
    response = _quote_and_edit(rng, question.split("\n"), 9_000, fresh=tuple(_ANSWER_WORDS))
    assert len(question) == 16_000 and len(response) >= 9_000
    # No digits and no labels, so the 8-23 char credential rule cannot fire and
    # the expected text is exactly the 24-gram oracle's.
    assert not any(ch.isdigit() for ch in question + response)
    assert fanout_redaction._LABELED_SECRET.search(question + response) is None
    expected = _redact_24_grams(question, response)
    redacted = fanout_redaction.redact_prompt_echo(response, question)
    assert redacted == expected
    assert redacted.count("<redacted prompt>") > 20
    assert "This block should be refactored." in redacted
    assert redacted != FALLBACK


# ---------------------------------------------------------------------------
# 3. Linear time. One generous wall-clock limit: the slowest case below
#    measures about 0.21 s on the development box, so 3 s is a ~14x margin.
#    pytest.ini sets no per-test limit (only faulthandler_timeout = 300).

TIME_LIMIT_SECONDS = 3.0


def _timed(response, question):
    started = time.perf_counter()
    result = fanout_redaction.redact_prompt_echo(response, question)
    return result, time.perf_counter() - started


def test_adversarial_repetition_runs_in_linear_time_without_fallback():
    question = "ABCDEFGHIJKL" * (16_000 // 12)
    response = "ABCDEFGHIJKL#" * (96_000 // 13)
    result, elapsed = _timed(response, question)
    # Every echo is 12 chars and none looks like a credential: nothing to redact.
    assert result == response
    assert elapsed < TIME_LIMIT_SECONDS, elapsed


def test_base64_like_repetition_runs_in_linear_time_without_fallback():
    result, elapsed = _timed("A" * 96_000, "A" * 16_000)
    # Six adjacent whole-prompt echoes share one marker.
    assert result == "<redacted prompt>"
    assert elapsed < TIME_LIMIT_SECONDS, elapsed
    # Not a whole-prompt echo, so the automaton does the work.
    result, elapsed = _timed("A" * 96_000, "A" * 15_999 + "B")
    assert result == "<redacted prompt>"
    assert elapsed < TIME_LIMIT_SECONDS, elapsed


def test_dense_short_credential_echoes_run_in_linear_time():
    import base64

    rng = random.Random(8)
    blob = base64.b64encode(bytes(rng.randrange(256) for _ in range(12_000))).decode()
    question = "\n".join(blob[i:i + 76] for i in range(0, len(blob), 76))[:16_000]
    pieces = []
    while sum(map(len, pieces)) < 96_000:
        start = rng.randrange(len(question) - 23)
        pieces.append(question[start:start + rng.randint(8, 23)] + "#")
    response = "".join(pieces)
    result, elapsed = _timed(response, question)
    assert result != FALLBACK
    assert "<redacted prompt>" in result
    assert elapsed < TIME_LIMIT_SECONDS, elapsed


def test_prompt_size_cap_is_a_documented_hard_limit():
    question = "q" * 64_000 + "!"
    assert fanout_redaction.redact_prompt_echo("an answer that echoes nothing at all", question) == FALLBACK
    # Up to the cap the prompt is scanned normally.
    tail = "-".join(f"w{i}" for i in range(12_000))[:64_000]
    assert len(tail) == 64_000
    assert fanout_redaction.redact_prompt_echo("nothing echoed here, fine", tail) == "nothing echoed here, fine"
    assert fanout_redaction.redact_prompt_echo("x " + tail[100:140] + " y", tail) == "x <redacted prompt> y"


# ---------------------------------------------------------------------------
# 4. Short credential echoes (8-23 chars) are still redacted, now also inside
#    long repetitive answers that used to take the whole-answer fallback.

_CREDENTIAL_CASES = (
    ("token=abc12345 rotate it", "token=abc12345", "abc12345"),
    (" AKIAIOSFODNN7EXAMPLE check this", "AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("Use code Ab9xK2mQ7z now", "Ab9xK2mQ7z", "Ab9xK2mQ7z"),
    (" x9K2mQ7z !", "x9K2mQ7z", "x9K2mQ7z"),
    ("please rotate password=mysecretphrase tomorrow", "password=mysecretphrase", "mysecretphrase"),
)


def test_credential_echoes_are_redacted():
    for prompt, echoed, secret in _CREDENTIAL_CASES:
        assert 8 <= len(echoed) < 24
        out = fanout_redaction.redact_prompt_echo(f"here: {echoed} ok", prompt)
        assert secret not in out, prompt
        assert "<redacted prompt>" in out, prompt
        assert out == _reference_redact_prompt_echo(f"here: {echoed} ok", prompt), prompt


def test_credential_echoes_are_redacted_inside_long_repetitive_answers():
    filler = "        value = compute(value);\n" * 2_000
    for prompt, echoed, secret in _CREDENTIAL_CASES:
        question = filler[:12_000] + prompt
        response = filler[:30_000] + "Found " + echoed + " in it.\n" + filler[:30_000]
        out = fanout_redaction.redact_prompt_echo(response, question)
        assert out != FALLBACK
        assert secret not in out, prompt
        # The shared filler is a 24+ char echo and is redacted too; the new
        # words around the credential survive (a shared space may go with it).
        assert "Found" in out and "in it." in out, prompt


# ---------------------------------------------------------------------------
# 5. Regressions from review of the linear scan: every secret below reached a
#    receipt, through the module and through fanout_receipts.safe_answer.


def _id_lines(count):
    rng = random.Random(3)
    return [f"id={rng.getrandbits(64):016x}" for _ in range(count)]


def _assert_kept_out(answer, prompt, secret):
    assert secret in answer and secret in prompt
    for out in (fanout_redaction.redact_prompt_echo(answer, prompt), safe_answer(answer, prompt)):
        assert secret not in out
        assert "<redacted prompt>" in out
        assert out != FALLBACK


def test_a_secret_after_more_than_4096_credential_seeds_is_redacted():
    code = "        value = compute(value);\n" * 150
    prompt = "\n".join(_id_lines(500)) + "\n" + code + "password: hunter2abc\n"
    answer = "Updated:\n" + code[:3000] + "\n// uses hunter2abc for auth\n" + code[:3000]
    # The 500 hex ids alone hold more seeds than the old 4096 cap allowed.
    assert len(fanout_redaction._credential_seed_positions(prompt)) > 4096
    _assert_kept_out(answer, prompt, "hunter2abc")


def test_a_secret_after_900_id_lines_is_redacted():
    lines = _id_lines(900)
    prompt = "\n".join(lines) + "\npassword: hunter2abc\n"
    _assert_kept_out("Sure, the password is hunter2abc ok", prompt, "hunter2abc")
    answer = "Here are the ids:\n" + "\n".join(lines[:450]) + "\n\nAnd the password is hunter2abc, rotate it."
    _assert_kept_out(answer, prompt, "hunter2abc")


def test_short_slices_of_a_long_token_are_redacted():
    # Runs over 64 chars used to be seeded at every 4th position only.
    rng = random.Random(3)
    token = "".join(rng.choice("abcdef0123456789") for _ in range(100))
    prompt = "key " + token + " end"
    leaked = []
    for start in range(92):
        for width in (8, 9, 10, 11):
            fragment = token[start:start + width]
            if fragment in fanout_redaction.redact_prompt_echo("x " + fragment + " y", prompt):
                leaked.append((start, width))
    assert leaked == []
    _assert_kept_out("prefix is " + token[1:10] + ".", prompt + "\n" + "\n".join(_id_lines(300)), token[1:10])


def test_a_whole_prompt_echo_does_not_stop_the_partial_echo_scan():
    prompt = "use code Ab9xK2mQ7z now"
    answer = prompt + "\nThe code is Ab9xK2mQ7z."
    _assert_kept_out(answer, prompt, "Ab9xK2mQ7z")
    assert fanout_redaction.redact_prompt_echo(answer, prompt) == "<redacted prompt>\nThe code is<redacted prompt>."
    # The scan reads the original answer, so a marker in the output can
    # neither hide an echo nor create one, even when the prompt contains the
    # marker text itself.
    marker_prompt = "see <redacted prompt> and key Zq81mXr4tw here"
    out = fanout_redaction.redact_prompt_echo(marker_prompt + " / Zq81mXr4tw", marker_prompt)
    assert "Zq81mXr4tw" not in out
