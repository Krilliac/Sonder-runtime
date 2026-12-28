"""Fanout prompt-echo redaction lives in the domain; the root name is an alias."""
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


def test_whole_prompt_echo_does_not_skip_partial_credential_echo_elsewhere():
    prompt = "use code Ab9xK2mQ7z now"
    rendered = "Full quote: use code Ab9xK2mQ7z now. Repeated code=[Ab9xK2mQ7z]."

    redacted = fanout_redaction.redact_prompt_echo(rendered, prompt)

    assert "Ab9xK2mQ7z" not in redacted
    assert redacted == "Full quote: <redacted prompt>. Repeated code=[<redacted prompt>]."


def test_label_following_nondigit_credential_echo_is_redacted_without_label():
    cases = [
        ("my password: correcthorsebattery", "Echoed value: correcthorsebattery!"),
        ('config api_key="PureAlphaSecretKey" active', "Key is PureAlphaSecretKey."),
        ("Authorization: Bearer PureAlphaBearerTok", "Token PureAlphaBearerTok accepted"),
        ("the secret is PureAlphaPassphrase today", "Used PureAlphaPassphrase."),
        (
            "note PureAlphaDuplicate first, then password: PureAlphaDuplicate",
            "Leaked PureAlphaDuplicate here",
        ),
    ]
    for prompt, rendered in cases:
        redacted = fanout_redaction.redact_prompt_echo(rendered, prompt)
        assert "<redacted prompt>" in redacted, f"missed redaction for prompt={prompt!r}"
        for secret in (
            "correcthorsebattery",
            "PureAlphaSecretKey",
            "PureAlphaBearerTok",
            "PureAlphaPassphrase",
            "PureAlphaDuplicate",
        ):
            assert secret not in redacted

    # Non-secret prose words that do not follow a credential label remain untouched.
    benign_prompt = "my password: correcthorsebattery and normal deployment verification"
    assert (
        fanout_redaction.redact_prompt_echo("normal deployment", benign_prompt)
        == "normal deployment"
    )


def test_zero_extension_repeated_seeds_run_in_linear_time_at_48k():
    import time

    seed = "id=abcd_efgh"  # 12 chars, no digit, no secret label
    n = 49_152
    q_parts: list[str] = []
    r_parts: list[str] = []
    idx = 0
    while len(q_parts) * 24 < n:
        # 24-char stride (multiple of seed_size=12) hits every sampled source seed with 0 extension.
        q_sep = chr(65 + (idx % 26)) + chr(65 + ((idx // 26) % 26)) + ("_" * 10)
        r_sep = chr(97 + (idx % 26)) + chr(97 + ((idx // 26) % 26)) + ("-" * 10)
        q_parts.append(seed + q_sep)
        r_parts.append(seed + r_sep)
        idx += 1
    prompt = "".join(q_parts)[:n]
    rendered = "".join(r_parts)[:n]

    # Warm once and take best of 3 to avoid shared-CI CPU contention flakes while still catching O(N^2).
    out = fanout_redaction.redact_prompt_echo(rendered, prompt)
    assert out == rendered
    best_s = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        out = fanout_redaction.redact_prompt_echo(rendered, prompt)
        best_s = min(best_s, time.perf_counter() - t0)
        assert out == rendered

    assert best_s < 1.00, f"expected linear O(N) runtime < 1.00s at 48K, got {best_s:.3f}s"


def test_secret_after_5000_id_lines_is_still_redacted_without_budget_drop():
    # Adversarial regression for followups-2026-12-09 (19b): >4096 non-qualifying
    # 12-char seed matches must never exhaust a budget that leaves a trailing secret exposed.
    q_lines = [f"id=abcd_efgh_{i % 10 == 99}"[:12] + chr(65 + (i % 26)) for i in range(5_000)]
    r_lines = [f"id=abcd_efgh_{i % 10 == 99}"[:12] + chr(97 + (i % 26)) for i in range(5_000)]
    prompt = "\n".join(q_lines) + "\napi_key: TrailingPureAlphaSecret\n"
    rendered = "Summary:\n" + "\n".join(r_lines) + "\nLeaked key=[TrailingPureAlphaSecret]."

    redacted = fanout_redaction.redact_prompt_echo(rendered, prompt)

    assert "TrailingPureAlphaSecret" not in redacted
    assert redacted.endswith("Leaked key=[<redacted prompt>].")
    assert redacted.startswith("Summary:\n")


def test_overlapping_secret_labels_and_chained_label_values_are_redacted():
    # Defect A: overlapping secret labels ("secret" 0..6 overlapping "token" 5..10).
    assert (
        fanout_redaction.redact_prompt_echo("echo: tokenabcd", "secretokenabcd")
        == "echo: <redacted prompt>"
    )
    assert (
        fanout_redaction.redact_prompt_echo("echo: tokenabc", "xsecretokenabc")
        == "echo: <redacted prompt>"
    )

    # Defect B: greedy credential run containing ':' or '/' before a chained label + pure-alpha secret.
    for prompt, rendered in (
        ("token=prefix/password: PureAlphaShort", "echo=[PureAlphaShort]"),
        ("api_key=foo:secret: PureAlphaShort", "echo=[PureAlphaShort]"),
        ("token=prefix/password: PureAlphaShort", "echo: PureAlphaShort"),
        ("api_key=foo:secret: PureAlphaShort", "echo: PureAlphaShort"),
    ):
        redacted = fanout_redaction.redact_prompt_echo(rendered, prompt)
        assert "PureAlphaShort" not in redacted, f"leaked on prompt={prompt!r} rendered={rendered!r}"
        assert "<redacted prompt>" in redacted


def test_equivalence_with_exhaustive_substring_oracle_on_diverse_corpus():
    import random
    import re

    label_re = re.compile(r"(?:api[ _-]?key|token|secret|password|bearer|authorization)", re.I)

    def exhaustive_oracle(rendered: str, question: str) -> str:
        if not question or not rendered:
            return rendered
        labeled_vals = [
            question[vs:ve]
            for vs, ve in fanout_redaction._extract_labeled_credential_spans(question)
        ]
        spans: list[tuple[int, int]] = []
        pos = rendered.find(question)
        while pos != -1:
            spans.append((pos, pos + len(question)))
            pos = rendered.find(question, pos + len(question))
        for i in range(len(rendered)):
            for j in range(i + 8, len(rendered) + 1):
                sub = rendered[i:j]
                if sub not in question:
                    continue
                has_labeled_val = any(
                    sub[k : k + 8] in v
                    for v in labeled_vals
                    for k in range(len(sub) - 7)
                )
                if (
                    len(sub) >= 24
                    or label_re.search(sub) is not None
                    or fanout_redaction._has_compact_credential(sub)
                    or has_labeled_val
                ):
                    spans.append((i, j))
        if not spans:
            return rendered
        merged: list[tuple[int, int]] = []
        for s, e in sorted(spans):
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        out: list[str] = []
        cur = 0
        for s, e in merged:
            out.append(rendered[cur:s])
            out.append("<redacted prompt>")
            cur = e
        out.append(rendered[cur:])
        return "".join(out)

    rng = random.Random(20261225)
    fragments = [
        "alpha beta gamma delta epsilon zeta eta",
        "token=Zx9_mQ2p",
        "password: PureAlphaCredential",
        "plain7word and_run_without_digit 9",
        "short words here",
        "Bearer NoDigitsHereToken",
        "line1_run_abcdef\nline2_digit_7",
        "secretokenabcd",
        "token=prefix/password: ChainedAlphaSecret",
    ]
    for trial in range(50):
        chosen_q = rng.sample(fragments, k=4)
        prompt = " | ".join(chosen_q)
        pieces = [
            "Intro: ",
            chosen_q[2][: rng.randint(5, len(chosen_q[2]))],
            " middle ",
            "PureAlphaCredential"
            if trial % 4 == 0
            else "ChainedAlphaSecret"
            if trial % 4 == 1
            else "tokenabcd"
            if trial % 4 == 2
            else chosen_q[0][:10],
            " end ",
            prompt if trial % 5 == 0 else chosen_q[1],
        ]
        rendered = "".join(pieces)
        assert fanout_redaction.redact_prompt_echo(rendered, prompt) == exhaustive_oracle(
            rendered, prompt
        ), f"mismatch on trial={trial} prompt={prompt!r} rendered={rendered!r}"


def test_aho_corasick_matches_legacy_find_oracle_fuzz():
    import random

    def merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
        if not spans:
            return []
        merged: list[tuple[int, int]] = []
        for s, e in sorted(spans):
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    def legacy_find_merged(rendered: str, patterns: list[str]) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        seen: set[str] = set()
        for pat in patterns:
            if not pat or pat in seen:
                continue
            seen.add(pat)
            cpos = rendered.find(pat)
            while cpos != -1:
                spans.append((cpos, cpos + len(pat)))
                cpos = rendered.find(pat, cpos + 1)
        return merge_spans(spans)

    # Edge cases: empty, duplicates, overlapping self-matches, proper substrings,
    # nested suffixes, chained patterns, Unicode, case-sensitivity, escaped quotes.
    edge_cases = [
        ("", ["abcdef"]),
        ("abcdef", []),
        ("abcdef", [""]),
        ("abcdef", ["", "abcdef", "abcdef"]),
        ("aaaaaaaaaa", ["aaaaaa"]),
        ("aaaaaaaaaa", ["aaaaaa", "aaaaaaaa"]),
        ("xabcdefghi", ["abcdef", "bcdefg", "xabcdef", "defghi"]),
        ("AbCdEfGh", ["abcdefgh", "AbCdEf"]),
        ("αβγδεζηθ鍵🔑secret", ["αβγδεζ", "βγδεζη", "鍵🔑secret"]),
        ('say "a\\"b\\"c" done', ['a\\"b\\"c', 'a"b"c']),
    ]
    for rendered, patterns in edge_cases:
        budget = fanout_redaction._WorkBudget(1_000_000)
        got = fanout_redaction._scan_aho_corasick(
            rendered, patterns, budget, max_spans=4096,
        )
        assert got is not None
        assert merge_spans(got) == legacy_find_merged(rendered, patterns), (rendered, patterns)

    # Randomized brute-force oracle fuzz over small alphabets to maximize overlaps.
    rng = random.Random(20261226)
    alphabets = ("ab", "abc", "aA0_é鍵")
    for trial in range(400):
        alpha = alphabets[trial % len(alphabets)]
        r_len = rng.randint(0, 64)
        rendered = "".join(rng.choices(alpha, k=r_len))
        num_pats = rng.randint(0, 20)
        patterns: list[str] = []
        for _ in range(num_pats):
            if rng.random() < 0.1:
                patterns.append("")
            elif patterns and rng.random() < 0.2:
                # Duplicate or proper substring/prefix/suffix of an existing pattern.
                base = rng.choice(patterns)
                if len(base) >= 2:
                    lo = rng.randint(0, len(base) - 1)
                    hi = rng.randint(lo + 1, len(base))
                    patterns.append(base[lo:hi])
                else:
                    patterns.append(base)
            else:
                plen = rng.randint(1, 10)
                if r_len >= plen and rng.random() < 0.5:
                    off = rng.randint(0, r_len - plen)
                    patterns.append(rendered[off : off + plen])
                else:
                    patterns.append("".join(rng.choices(alpha, k=plen)))

        budget = fanout_redaction._WorkBudget(1_000_000)
        got = fanout_redaction._scan_aho_corasick(
            rendered, patterns, budget, max_spans=4096,
        )
        assert got is not None
        assert merge_spans(got) == legacy_find_merged(rendered, patterns), (
            f"AC mismatch on trial={trial} rendered={rendered!r} patterns={patterns!r}"
        )


def test_aho_corasick_k1500_200kb_completes_within_default_budget():
    creds = [f"secretval_{i:04d}" for i in range(1500)]
    prompt = "\n".join(f"token={c}" for c in creds)
    base = ("x" * 200_000)
    assert fanout_redaction.redact_prompt_echo(base, prompt) == base

    # Embedded credential in 200 KB haystack is still scrubbed accurately.
    embedded = base[:100_000] + creds[1234] + base[100_000 + len(creds[1234]) :]
    redacted = fanout_redaction.redact_prompt_echo(embedded, prompt)
    assert creds[1234] not in redacted
    assert redacted == base[:100_000] + "<redacted prompt>" + base[100_000 + len(creds[1234]) :]

    # Tight budget still fails closed.
    assert (
        fanout_redaction.redact_prompt_echo(base, prompt, max_work=100_000)
        == fanout_redaction.REDACTED_ANSWER
    )


def test_aho_corasick_nested_suffix_does_not_blow_span_cap_or_work_budget():
    # K overlapping suffix credentials ending at the same offset stay O(|R|).
    base = "A" * 40 + "SECRET"
    creds = [base[i:] for i in range(30)]
    rendered = f"echo [{base}]"
    budget = fanout_redaction._WorkBudget(10_000)
    got = fanout_redaction._scan_aho_corasick(rendered, creds, budget, max_spans=1)
    assert got == [(6, 6 + len(base))]
    # Two disjoint matches still trigger max_spans=1 fail-closed.
    assert (
        fanout_redaction._scan_aho_corasick(f"{base} {base}", creds, budget, max_spans=1)
        is None
    )


def test_overlapping_label_and_escaped_quote_bombs_fail_closed_within_budget():
    rendered = "benign answer text"
    for bad_prompt in (
        "pw:" * 1000 + "X" * 1000,
        "token=" * 2000 + "A" * 2000,
        'pw="' + 'pw=\\"' * 300 + 'A"',
    ):
        assert (
            fanout_redaction.redact_prompt_echo(rendered, bad_prompt)
            == fanout_redaction.REDACTED_ANSWER
        ), f"expected fail-closed REDACTED_ANSWER for len={len(bad_prompt)}"
