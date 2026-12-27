"""Canonical secret-shape redaction patterns. Pure: stdlib only, no I/O.

This is the single home for the pattern set that scrubs credential shapes
out of arbitrary text. The runtime grew at least nine independent redaction
implementations; every new caller should compose this module instead of
writing a tenth. ``platform.logging.Redactor`` (the logging/error path) and
``application.tools.facade.PatternOutputRedactor`` (the tool-output path)
both delegate here, so the answer to "is this shape scrubbed?" no longer
depends on which path a secret takes.

The functions are deliberately total over their documented inputs and carry
no environment access: collecting live secret *values* (e.g. from
``SECRET_ENV_VARS``) is a platform concern and stays in the platform layer.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Iterable

from sonder_runtime.domain.security.credential_formats import REDACTION_FORMATS

REDACTED = "[REDACTED]"
REDACTION_FAILED = "[REDACTION_FAILED]"
WORKSPACE_LABEL = "[WORKSPACE]"

# A PEM private-key block. Do not call ``_PEM.sub`` on untrusted text: with
# many BEGIN headers and no END after them it is quadratic, because each
# header scans lazily to the end of the text. Go through ``_sub_pem``.
_PEM = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)

# URL userinfo, ``scheme://user:pass@``. The scheme run is matched whole from
# its first character, one attempt per run, so the scan is linear. The older
# ``\b([a-z][a-z0-9+.-]*://)`` form retried the run from every inner word
# boundary and was quadratic on ``a.a.a...``. Go through ``_sub_url_userinfo``,
# which redacts only where that older form matched: a wider match here would
# consume a ``?password=`` the query-parameter rule after it must see.
_URL_USERINFO = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z0-9+.-]+)://([^/@\s:]+:[^/@\s]+)@")
# The same shape for any scheme run, applied after every other rule.
_URL_USERINFO_ANY = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z0-9+.-]+://)([^/@\s:]+:[^/@\s]+)@")
_SCHEME_LETTER = re.compile(r"(?i)[a-z]")
_WORD_CHAR = re.compile(r"\w")


def _older_scheme_start(text, start, run):
    r"""Whether ``\b[a-z]`` (the older anchor) holds anywhere in ``run``.

    ``run`` begins at ``text[start]``. Inside the run the only non-word
    characters are ``+``, ``.`` and ``-``, so a word boundary before a letter
    falls either at the run start (after a non-word character or the start of
    the text) or right after one of those three.
    """
    if _SCHEME_LETTER.match(run[0]) and not (start and _WORD_CHAR.match(text[start - 1])):
        return True
    return any(
        run[i - 1] in "+.-" and _SCHEME_LETTER.match(run[i]) for i in range(1, len(run))
    )


_SCHEME_RUN = re.compile(r"(?i)[a-z0-9+.-]+")
_USERINFO_NAME = re.compile(r"[^/@\s:]+")
_USERINFO_SECRET = re.compile(r"[^/@\s]+")


def _sub_url_userinfo(text):
    """Redact URL userinfo where the older anchor matched, in linear time.

    Scans scheme runs by hand instead of ``_URL_USERINFO.sub``: the run is a
    maximal ``[a-z0-9+.-]`` run (the pattern's lookbehind), ``://`` must follow
    it directly, then a maximal userinfo name, ``:``, a maximal secret and
    ``@``. None of those pieces can backtrack into a shorter one, so one pass
    over the text suffices. The older match started at some letter inside the
    same scheme run, so it ended at the same ``@`` and kept the run before it;
    keeping the whole run gives the same text. A match skipped here holds no
    other candidate: the userinfo cannot contain ``://``.
    """
    out = []
    copied = pos = 0
    while True:
        run = _SCHEME_RUN.search(text, pos)
        if run is None:
            break
        pos = run.end()
        if not text.startswith("://", pos):
            continue
        name = _USERINFO_NAME.match(text, pos + 3)
        if name is None or not text.startswith(":", name.end()):
            continue
        secret = _USERINFO_SECRET.match(text, name.end() + 1)
        if secret is None or not text.startswith("@", secret.end()):
            continue
        pos = secret.end() + 1
        if _older_scheme_start(text, run.start(), run.group()):
            out.append(text[copied:run.start()])
            out.append(run.group() + "://" + REDACTED)
            copied = pos
    out.append(text[copied:])
    return "".join(out)


# Ordering note: value replacement happens before pattern replacement in
# redact_text, so a known secret value is scrubbed even where no pattern
# would match its surroundings.
PATTERNS: tuple[re.Pattern, ...] = (
    # A prior pass replaced the complete credential with this single marker.
    # Repeated redaction must not consume the ordinary word following it.
    # A header name may close a quote, plain or JSON-escaped, as in a
    # serialized header dict: ``"Authorization": "Basic ..."``.
    re.compile(
        r"(?i)\b(authorization(?:\\?[\"'])?\s*[:=]\s*)"
        r"(\[REDACTED\](?=[\s,;}\])\"']|$)"
        r"|\"(?:[^\"\\\r\n]++|\\[^\r\n])*+\""
        r"|'(?:[^'\\\r\n]++|\\[^\r\n])*+'"
        r"|\\\"(?:[^\"\\\r\n]++|\\(?!\"))*+\\\""
        r"|\\'(?:[^'\\\r\n]++|\\(?!'))*+\\'"
        r"|\S++(?:[ \t]++[A-Za-z0-9_.-]++="
        r"(?:\"(?:[^\"\\\r\n]++|\\[^\r\n])*+\"|'(?:[^'\\\r\n]++|\\[^\r\n])*+'"
        r"|\\\"(?:[^\"\\\r\n]++|\\(?!\"))*+\\\"|\\'(?:[^'\\\r\n]++|\\(?!'))*+\\'"
        r"|[^\s\"',\r\n]++)"
        r"(?:[ \t]*+,[ \t]*+[A-Za-z0-9_.-]++="
        r"(?:\"(?:[^\"\\\r\n]++|\\[^\r\n])*+\"|'(?:[^'\\\r\n]++|\\[^\r\n])*+'"
        r"|\\\"(?:[^\"\\\r\n]++|\\(?!\"))*+\\\"|\\'(?:[^'\\\r\n]++|\\(?!'))*+\\'"
        r"|[^\s\"',\r\n]++))*+"
        r"|[ \t]++\S++)?)"
    ),
    re.compile(r"(?i)\b((?:set-)?cookie(?:\\?[\"'])?\s*:\s*)([^\r\n]+)"),
    re.compile(r"(?i)\b(bearer\s+)([a-z0-9._~+/=-]{8,})"),
    # A quoted value (plain or JSON-escaped quotes) is taken to its closing
    # quote, spaces included. An unquoted one runs to the next whitespace or
    # quote, delimiters included, so ``password=ab,cdefgh`` is not left
    # half visible. A marker left by a prior pass before a delimiter is kept
    # as it is, so a repeat pass does not eat the ``,`` or ``}`` after it.
    re.compile(
        r"(?i)([\"']?(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
        r"passwd|credential|\b(?:pwd|(?:aws[-_])?secret[-_]access[-_]key))"
        r"[\"']?\s*[:=]\s*)"
        r"([\"']?[^\s\"',;}{]{4,}[\"']?)"
    ),
    _URL_USERINFO,
    re.compile(
        r"(?i)([?&](?:access[-_]?token|api[-_]?key|auth[-_]?secret|"
        r"password|credential)=)([^&#\s]+)"
    ),
    _PEM,
    # Free-standing provider keys (AKIA..., ghp_..., sk-..., JWTs), shared
    # with the contribution privacy classifier, then runs of adjacent AWS keys.
    *REDACTION_FORMATS,
    # URL userinfo after a scheme run the rule above skips (``1http://``,
    # ``backup_s3://``). Last, so it cannot take text an earlier rule needs.
    _URL_USERINFO_ANY,
)

# Upper bound on pattern passes over one text. A substitution can expose a
# match for the next pass (``AKIA...Cookie: a=b`` needs two), so the passes
# repeat until one changes nothing or the finite bound below is reached. No
# finite bound covers every input, though: each ``x'`` unit after
# ``token='abcd'`` costs one more pass. Each pass replaces matched text with
# the marker, so reaching the bound preserves redactions from earlier
# passes. The bound does not guarantee that all newly exposed matches have
# been redacted: the result may be non-idempotent, and a second call can
# redact further.
_MAX_PASSES = 8

# Second stage, run last: on the text the pattern passes and the path-prefix
# labels have settled on. The same credential keys, with a value grammar that
# also takes what the rule in PATTERNS stops short of. A quoted value (a
# JSON-escaped quote, \", counts as a quote) may hold , ; { } and the other
# quote; any other value runs to whitespace or , ; { } through every quote and
# backslash on the way, so a value with fewer than four characters before an
# interior quote is taken too. It only swaps matched text for the marker, and
# it runs on exactly the text the earlier steps would have returned, so it can
# never show a character they hid. Run any earlier and it could take the start
# of a private path (up to a space in it), so that path no longer matches its
# prefix and the rest of it is shown; run inside the passes and it could eat a
# key that a later pass still needs.
_CREDENTIAL_VALUE = re.compile(
    r"(?i)([\"']?(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
    r"passwd|credential|\b(?:pwd|(?:aws[-_])?secret[-_]access[-_]key))"
    r"(?:\\?[\"'])?\s*[:=]\s*)"
    r'''("(?:[^"\\\r\n]++|\\[^\r\n])++"|'(?:[^'\\\r\n]++|\\[^\r\n])++'|\\"(?:[^"\\\r\n]++|\\(?!"))++\\"|\\'(?:[^'\\\r\n]++|\\(?!'))++\\'|\[REDACTED\](?=[\s,;}\])]|$)|["']?[^\s"',;}{](?:["']*[^\s"',;}{]){3,}["']*|[^\s"'}{,;]++(?:[,;]++[^\s"'}{,;]++)++)'''
)

# Stage 1's unquoted-width rule turns ``password: "correct horse staple"``
# into ``password: [REDACTED] horse staple"`` (eating the opening quote and
# first word). When the key itself has no unclosed leading quote, finish
# scrubbing that single split quoted phrase once before the Stage 2 loop.
_SPLIT_QUOTED_CREDENTIAL = re.compile(
    r"(?i)((?:(?<![\"'])(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
    r"passwd|credential|\b(?:pwd|(?:aws[-_])?secret[-_]access[-_]key))"
    r"|\"(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
    r"passwd|credential|(?:pwd|(?:aws[-_])?secret[-_]access[-_]key))\""
    r"|'(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
    r"passwd|credential|(?:pwd|(?:aws[-_])?secret[-_]access[-_]key))')"
    r"\s*[:=]\s*)"
    r"(\[REDACTED\](?:[ \t,;]*+[^\"'\r\n{}\[\]\s,;](?:[^\"\r\n{}\[\]\\]++|\\[^\r\n])*+\"(?=[\s,;}\])]|$)"
    r"|[ \t,;]*+[^\"'\r\n{}\[\]\s,;](?:[^'\r\n{}\[\]\\]++|\\[^\r\n])*+'(?=[\s,;}\])]|$)))"
)


_EXT_CRED_KEY_NAMES = frozenset({
    "pwd", "passwd", "password", "passphrase", "token", "secret",
    "credential",
    "apikey", "apisecret", "authkey", "authtoken", "authsecret", "secretkey",
    "accesskey", "accesstoken", "privatekey", "clientsecret", "webhooksecret",
    "signingkey", "encryptionkey", "masterkey", "sessionkey", "sessiontoken",
    "refreshtoken", "idtoken", "bearertoken", "secretaccesskey",
    "awssecretaccesskey",
})
_EXT_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_EXT_SKIP_BEFORE_SEP = frozenset(" \t\r\n\v\f'\"`\\")


def _strip_combining_marks_and_map(text: str) -> tuple[str, list[int]]:
    """NFKD-normalize and strip combining marks / Cf format chars while tracking indices."""
    if text.isascii():
        return text, list(range(len(text)))
    chars: list[str] = []
    idx_map: list[int] = []
    for orig_idx, ch in enumerate(text):
        decomposed = unicodedata.normalize("NFKD", ch)
        for dch in decomposed:
            cat = unicodedata.category(dch)
            if not cat.startswith("M") and cat != "Cf":
                chars.append(dch)
                idx_map.append(orig_idx)
    return "".join(chars), idx_map


_STAGE2_EXACT_KEY_AND_SEP = re.compile(
    r"(?i)^(?:api[-_]?key|auth[-_]?secret|secret|token|password|"
    r"passwd|credential|pwd|(?:aws[-_])?secret[-_]access[-_]key)"
    r"(?:\\?[\"'])?[ \t\r\n\v\f]*[:=]$"
)


def _is_ext_cred_key(raw: str) -> bool:
    norm = raw.lower().replace("_", "").replace("-", "")
    return norm in _EXT_CRED_KEY_NAMES


def _ext_cred_key_match(
    norm_text: str,
    idx_map: list[int],
    orig_text: str,
    sep_pos: int,
    floor: int,
) -> bool:
    """Strict O(N) backward scan for single-token, spaced, or obfuscated credential keys."""
    j = sep_pos - 1
    while j >= floor and norm_text[j] in _EXT_SKIP_BEFORE_SEP:
        j -= 1
    tokens: list[str] = []
    spans: list[tuple[int, int]] = []
    for _ in range(3):
        end = j + 1
        while j >= floor and norm_text[j] in _EXT_IDENT_CHARS:
            j -= 1
        if end == j + 1:
            break
        tokens.append(norm_text[j + 1 : end])
        spans.append((j + 1, end))
        is_spaced_multi = len(tokens) >= 2
        if len(tokens) == 1:
            if _is_ext_cred_key(tokens[0]):
                orig_start = idx_map[spans[0][0]]
                orig_end = idx_map[sep_pos] + 1
                orig_seg = orig_text[orig_start:orig_end]
                if not orig_seg.isascii() or _STAGE2_EXACT_KEY_AND_SEP.fullmatch(orig_seg) is None:
                    return True
        elif len(tokens) == 2 and is_spaced_multi and _is_ext_cred_key(tokens[1] + tokens[0]):
            return True
        elif len(tokens) == 3 and is_spaced_multi and _is_ext_cred_key(tokens[2] + tokens[1] + tokens[0]):
            return True
        ws_start = j
        while j >= floor and norm_text[j] in (" ", "\t"):
            j -= 1
        if j == ws_start:
            break
    return False


def _scan_value_end(text: str, start: int) -> tuple[int, int]:
    """Advance past a credential value in strict O(N); returns ``(end, inner_len)``."""
    n = len(text)
    if start >= n:
        return start, 0
    if text.startswith(REDACTED, start):
        after = start + len(REDACTED)
        if after == n or text[after].isspace() or text[after] in ",;})]'\"&":
            return after, 0
    if text.startswith('\\"', start) or text.startswith("\\'", start):
        quote = text[start : start + 2]
        i = start + 2
        while i < n and text[i] not in ("\r", "\n", "\u2028", "\u2029"):
            if text.startswith(quote, i):
                inner = text[start + 2 : i].strip()
                return i + 2, 0 if inner == REDACTED else len(inner)
            if text[i] == "\\" and i + 1 < n and text[i + 1] not in ("\r", "\n", "\u2028", "\u2029"):
                i += 2
                continue
            i += 1
        inner = text[start + 2 : i].strip()
        return i, 0 if inner == REDACTED else len(inner)
    if text[start] in ('"', "'"):
        quote = text[start]
        i = start + 1
        while i < n and text[i] not in ("\r", "\n", "\u2028", "\u2029"):
            if text[i] == quote:
                inner = text[start + 1 : i].strip()
                return i + 1, 0 if inner == REDACTED else len(inner)
            if text[i] == "\\" and i + 1 < n and text[i + 1] not in ("\r", "\n", "\u2028", "\u2029"):
                i += 2
                continue
            i += 1
        inner = text[start + 1 : i].strip()
        return i, 0 if inner == REDACTED else len(inner)
    i = start
    while i < n and not text[i].isspace() and text[i] not in ",;]}&)":
        i += 1
    return i, len(text[start:i].strip())


def _sub_extended_credential_assignments(text: str) -> str:
    """Scrub spaced/quoted/combining/Cf/fullwidth credential assignments in strict O(N)."""
    if text.isascii() and ":" not in text and "=" not in text:
        return text
    norm_text, idx_map = _strip_combining_marks_and_map(text)
    if ":" not in norm_text and "=" not in norm_text:
        return text
    n_norm = len(norm_text)
    n_orig = len(text)
    out: list[str] = []
    copied = 0
    floor = 0
    pos = 0
    while pos < n_norm:
        ch = norm_text[pos]
        if ch != ":" and ch != "=":
            pos += 1
            continue
        if _ext_cred_key_match(norm_text, idx_map, text, pos, floor):
            orig_sep = idx_map[pos]
            val_start = orig_sep + 1
            while val_start < n_orig and text[val_start].isspace() and text[val_start] not in ("\r", "\n"):
                val_start += 1
            val_end, inner_len = _scan_value_end(text, val_start)
            if (
                val_end > val_start
                and inner_len >= 4
                and text[val_start:val_end] != REDACTED
            ):
                out.append(text[copied:val_start])
                out.append(REDACTED)
                copied = val_end
                while pos < n_norm and idx_map[pos] < val_end:
                    pos += 1
                floor = pos
                continue
        floor = pos + 1
        pos += 1
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


def _sub_credential_values(text):
    """The second stage over settled text, repeated until stable (bounded)."""
    if REDACTED in text:
        text = _SPLIT_QUOTED_CREDENTIAL.sub(lambda m: m.group(1) + REDACTED, text)
    for _ in range(_MAX_PASSES):
        after = _CREDENTIAL_VALUE.sub(lambda m: m.group(1) + REDACTED, text)
        if after == text:
            break
        text = after
    return _sub_extended_credential_assignments(text)

_PEM_BEGIN_MARK = "-----BEGIN "
_PEM_END_MARK = "-----END "
_PEM_LABEL = re.compile(r"[A-Z ]*")
_PEM_KEY = "PRIVATE KEY"


def _pem_marker_end(text, start):
    """End of ``[A-Z ]*PRIVATE KEY-----`` at ``start``, or -1.

    The label run stops at the first ``-``, so it is maximal and must itself
    end in ``PRIVATE KEY`` right before the five dashes.
    """
    label = _PEM_LABEL.match(text, start).end()
    if (
        label - start >= len(_PEM_KEY)
        and text.startswith(_PEM_KEY, label - len(_PEM_KEY))
        and text.startswith("-----", label)
    ):
        return label + 5
    return -1


def _sub_pem(text):
    """Same result as ``_PEM.sub(REDACTED, text)``, in linear time.

    Scans by hand: each BEGIN header takes the first END marker at or after
    its end (the lazy ``.*?``), and the scan resumes after that marker. A
    header with no END marker after it ends the scan, because every later
    header ends further on and would find none either.
    """
    out = []
    copied = pos = 0
    while True:
        begin = text.find(_PEM_BEGIN_MARK, pos)
        if begin < 0:
            break
        header_end = _pem_marker_end(text, begin + len(_PEM_BEGIN_MARK))
        if header_end < 0:
            pos = begin + 1
            continue
        end = -1
        probe = header_end
        while end < 0:
            marker = text.find(_PEM_END_MARK, probe)
            if marker < 0:
                break
            end = _pem_marker_end(text, marker + len(_PEM_END_MARK))
            probe = marker + 1
        if end < 0:
            break
        out.append(text[copied:begin])
        out.append(REDACTED)
        copied = pos = end
    out.append(text[copied:])
    return "".join(out)


def _apply_patterns(text):
    for pattern in PATTERNS:
        if pattern is _PEM:
            text = _sub_pem(text)
        elif pattern is _URL_USERINFO:
            text = _sub_url_userinfo(text)
        elif pattern.groups >= 2:
            text = pattern.sub(lambda m: m.group(1) + REDACTED, text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


def redact_text(
    text: str,
    *,
    secret_values: Iterable[str] = (),
    path_prefixes: Iterable[str] = (),
) -> str:
    """Scrub known secret values, credential shapes, and path prefixes.

    ``secret_values`` are replaced longest-first so an overlapping shorter
    value cannot split a longer one into recognizable halves. Pure function:
    any failure propagates to the caller, which owns the fail-closed
    (``REDACTION_FAILED``) decision.
    """
    for value in sorted({v for v in secret_values if v}, key=len, reverse=True):
        if value in text:
            text = text.replace(value, REDACTED)
    # Replace private path prefixes before the pattern passes so a greedy
    # credential value cannot eat the start of a spaced path and leave the
    # tail behind unredacted.
    for prefix in path_prefixes:
        if prefix and prefix in text:
            text = text.replace(prefix, WORKSPACE_LABEL)
    # A substitution can create a new word boundary (``[REDACTED]Cookie: a=b``),
    # so repeat the pattern passes until the text is stable (see _MAX_PASSES).
    for _ in range(_MAX_PASSES):
        before = text
        text = _apply_patterns(text)
        if text == before:
            break
    text = _sub_credential_values(text)
    return text


# Structure-walk bounds. A redactor that recurses without limits turns a
# hostile deeply-nested output into a crash inside the safety layer itself.
MAX_WALK_DEPTH = 32
MAX_WALK_ITEMS = 10_000


# A mapping key that names a credential. Its value is replaced when a walk
# asks for key awareness: ``{"password": "hunter2"}`` carries no shape a text
# pattern can see once the key and value are separate objects. The credential
# word may follow a ``_``/``-`` prefix or a camelCase boundary: lower-to-upper
# (``dbPassword``, ``authToken``) or acronym-to-word (``AWSSecretKey``,
# ``HTTPAuthorization``). The boundary is case-sensitive, so ``mypassword``
# stays out, and the word must end the key, so ``maxTokens`` stays out.
SENSITIVE_KEY = re.compile(
    r"(?i)^(?:.*[_-]|.*(?-i:[a-z0-9](?=[A-Z])|[A-Z](?=[A-Z][a-z])))?"
    r"(?:api[_-]?key|auth[_-]?secret|client[_-]?secret|secret|"
    r"token|access[_-]?token|refresh[_-]?token|password|passwd|pwd|credentials?|"
    r"secret[_-]?key|secret[_-]access[_-]key|"
    r"authorization|cookie|private[_-]?key)$"
)


def _is_sensitive_key(key):
    return isinstance(key, str) and SENSITIVE_KEY.match(key) is not None


def _redact_secret_leaf(value):
    """Replacement for a non-container value stored under a sensitive key.

    Every leaf is replaced except None, a bool, and an empty string, ``bytes``
    or ``bytearray``. Numbers are replaced too, zero included: a PIN or a
    numeric password is still a credential. Any other object (a set, a custom
    type) is replaced whole, since the walk does not look inside it.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (str, bytes, bytearray)) and not value:
        return value
    return REDACTED


def redact_structure(
    value: Any,
    redact: Callable[[str], str] | None = None,
    *,
    sensitive_keys: bool = False,
    _depth: int = 0,
    _budget: list[int] | None = None,
    _under_secret: bool = False,
) -> Any:
    """Redact every string inside a JSON-shaped structure, preserving shape.

    ``redact`` is a ``str -> str`` callable (defaults to :func:`redact_text`
    with patterns only). Dict keys always pass through unchanged; numbers,
    bools and None do too, except as below. With ``sensitive_keys=True`` a value stored under a key matching
    :data:`SENSITIVE_KEY` is replaced with :data:`REDACTED` outright: a
    non-empty string, ``bytes`` or ``bytearray``, a number (``int`` or
    ``float``, zero included), or any other non-container object. Only None,
    bools and empty strings/bytes stay as they are. A list, tuple or dict stored
    there keeps its shape and every leaf inside it is replaced the same way. Beyond
    :data:`MAX_WALK_DEPTH` or :data:`MAX_WALK_ITEMS` the
    remaining subtree is replaced with :data:`REDACTED` rather than returned
    unexamined: when the walker must stop checking, it must not pass content
    it has stopped checking.
    """
    if redact is None:
        redact = redact_text
    if _budget is None:
        _budget = [MAX_WALK_ITEMS]
    _budget[0] -= 1
    if _depth > MAX_WALK_DEPTH or _budget[0] < 0:
        return REDACTED
    if _under_secret and not isinstance(value, (dict, list, tuple)):
        return _redact_secret_leaf(value)
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        walked_items = {}
        for key, item in value.items():
            secret = _under_secret or (sensitive_keys and _is_sensitive_key(key))
            if secret and not isinstance(item, (dict, list, tuple)):
                # Replaced without a walk step, as a sensitive string always was.
                walked_items[key] = _redact_secret_leaf(item)
            else:
                walked_items[key] = redact_structure(
                    item, redact, sensitive_keys=sensitive_keys,
                    _depth=_depth + 1, _budget=_budget, _under_secret=secret,
                )
        return walked_items
    if isinstance(value, (list, tuple)):
        walked = [
            redact_structure(
                item, redact, sensitive_keys=sensitive_keys,
                _depth=_depth + 1, _budget=_budget, _under_secret=_under_secret,
            )
            for item in value
        ]
        return tuple(walked) if isinstance(value, tuple) else walked
    return value
