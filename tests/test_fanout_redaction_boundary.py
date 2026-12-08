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
