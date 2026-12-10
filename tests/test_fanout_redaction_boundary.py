"""Fanout prompt-echo redaction lives in the domain; the root name is an alias."""
import bisect
import random
import time

import server
from sonder_runtime.domain import fanout_redaction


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


# Reference implementation: the pre-pair-budget algorithm, kept verbatim so the
# differential test can prove the bounded version agrees whenever it does not
# fall back.
def _reference_redact_prompt_echo(value: object, prompt: object) -> str:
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

    cred_seeds = fanout_redaction._credential_seed_positions(question, cred_seed_size)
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


def test_adversarial_repetition_is_bounded_in_time():
    for size, limit in ((24_000, 1.0), (96_000, 1.5)):
        question = "ABCDEFGHIJKL" * (size // 12)
        response = "ABCDEFGHIJKL#" * (size // 13)
        started = time.perf_counter()
        result = fanout_redaction.redact_prompt_echo(response, question)
        elapsed = time.perf_counter() - started
        assert result == FALLBACK
        assert elapsed < limit, (size, elapsed)


def test_bounded_redaction_matches_reference_when_not_exhausted():
    rng = random.Random(1207)
    compared = 0
    for _ in range(2000):
        alphabet = rng.choice(["ab", "abc", "abcd1", "abcdefgh"])
        question = "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 140)))
        pieces = []
        for _ in range(rng.randint(1, 6)):
            if rng.random() < 0.6:
                start = rng.randrange(len(question))
                pieces.append(question[start:start + rng.randint(4, 60)])
            else:
                pieces.append("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 20))))
        response = "".join(pieces)
        new = fanout_redaction.redact_prompt_echo(response, question)
        old = _reference_redact_prompt_echo(response, question)
        if new != FALLBACK:
            assert new == old, (question, response)
            compared += 1
        else:
            assert old == FALLBACK or len(question) * len(response) > 5_000
    assert compared > 1500


def test_credential_echo_still_redacted_after_pair_budget():
    prompt = "token=abc12345 rotate it"
    assert "abc12345" not in fanout_redaction.redact_prompt_echo("here: token=abc12345 ok", prompt)
