"""Pure hybrid next-prompt prediction (deterministic rules + bounded Markov scorer).

Zero I/O, zero ``os.environ``, zero database access: imports only stdlib and
other ``sonder_runtime.domain`` modules so it can run deterministically inside
the REPL, CLI, and unit tests with sub-millisecond latency.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sonder_runtime.domain.ctw_next_prompt import (
    CTW_SCHEMA,
    WorkflowPredictor,
)
from sonder_runtime.domain.ctw_next_prompt import (
    DEFAULT_PROJECT_BOOST as DEFAULT_CTW_PROJECT_BOOST,
)
from sonder_runtime.domain.ctw_next_prompt import (
    MAX_DEPTH as CTW_MAX_DEPTH,
)
from sonder_runtime.domain.ctw_next_prompt import (
    MAX_NODES as CTW_MAX_NODES,
)
from sonder_runtime.domain.security.redaction import (
    REDACTED,
    WORKSPACE_LABEL,
    redact_text,
)

logger = logging.getLogger(__name__)

MAX_TRANSITIONS = 2048
MAX_PROMPT_CHARS = 240
MAX_REASON_CHARS = 120
MAX_TOP_K = 5
DEFAULT_TOP_K = 3
DEFAULT_HALF_LIFE_DAYS = 14.0
DEFAULT_PROJECT_BOOST = 1.6
DEFAULT_CROSS_PROJECT_WEIGHT = 0.55
DEFAULT_UNSCOPED_PROJECT_WEIGHT = 0.85
CHAIN_MIN_CONFIDENCE = 0.55
SCOPE_ID_LEN = 16
MAX_SLOT_NAME_LEN = 32
_SECONDS_PER_DAY = 86_400.0
_SCOPE_HASH_PREFIX = b"sonder-next-prompt-scope-v1:"
_SLOT_START_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SLOT_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_HEX_LOWER_CHARS = frozenset("0123456789abcdef")
STORE_SCHEMA = "sonder.next-prompt-transitions.v1"
STORE_SCHEMA_V2 = "sonder.next-prompt-transitions.v2"
OUTCOMES = frozenset({"ok", "error"})
_JACCARD_DEDUPE_THRESHOLD = 0.75

_SPACE_RE = re.compile(r"\s+")
_INVISIBLE_CATS = frozenset({"Cc", "Cf", "Zl", "Zp"})
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\")
_POSIX_HOME_RE = re.compile(r"""(?:^|[\s"'=(\[,:])/(?:home|Users|root)/""")
_CRED_SPLIT_RE = re.compile(r"[_-]+")
_BEARER_RE = re.compile(r"(?i)(?<![a-z0-9_])bearer\s+\S")
_ASCII_IDENT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_SKIP_BEFORE_SEP = frozenset(" \t\r\n\v\f'\"`\\")
_CRED_KEY_NAMES = frozenset({
    "pw", "pwd", "pass", "passwd", "password", "passphrase", "token", "secret",
    "credential", "credentials",
    "apikey", "apisecret", "authkey", "authtoken", "secretkey", "accesskey",
    "accesstoken", "privatekey", "clientsecret", "authsecret", "webhooksecret",
    "signingkey", "encryptionkey", "masterkey", "sessionkey", "sessiontoken",
    "refreshtoken", "idtoken", "bearertoken", "secretaccesskey",
    "awssecretaccesskey",
})
_CRED_KEY_SEGMENTS = frozenset({
    "pw", "pwd", "pass", "passwd", "password", "passphrase", "token", "secret",
    "credential", "credentials",
})
_CRED_KEY_PREFIXES = frozenset({
    "api", "auth", "secret", "access", "private", "client",
    "signing", "encryption", "master", "session", "refresh", "bearer", "id",
    "webhook",
})
_CRED_KEY_SUFFIXES = frozenset({"key", "token", "secret"})
_SPLIT_TOKEN_PREFIXES: tuple[str, ...] = (
    "github_pat_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_",
    "glpat-", "gocspx-", "xoxb-", "xoxa-", "xoxp-", "xoxr-", "xoxs-",
    "sk_live_", "rk_live_", "sk_test_", "rk_test_",
    "sk-", "hf_", "npm_", "pypi-", "ya29.",
)
_SPLIT_TOKEN_BODY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_MAX_SPLIT_TOKEN_CHECKS = 16
_SAFE_TARGET_RE = re.compile(r"(?<![/\\A-Za-z0-9_.-])([A-Za-z0-9][A-Za-z0-9._-]{0,58}\.(?:py|ts|tsx|js|jsx|cpp|hpp|c|h|rs|go|toml|json|md|ps1|sh))(?![A-Za-z0-9_.-])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_INTENT_KEYWORDS: tuple[tuple[str, frozenset[str]], ...] = (
    ("debug", frozenset({
        "error", "fail", "failed", "failure", "crash", "traceback", "exception",
        "bug", "fix", "broken", "panic", "timeout", "flake", "regression", "leak",
    })),
    ("test", frozenset({
        "test", "tests", "pytest", "ctest", "vitest", "unittest", "spec",
        "coverage", "assert", "repro", "red", "green", "smoke",
    })),
    ("build", frozenset({
        "build", "compile", "cmake", "ninja", "cargo", "tsc", "vite", "bundle",
        "link", "linker", "msbuild", "msvc", "ubt", "uht",
    })),
    ("review", frozenset({
        "review", "diff", "audit", "security", "codeql", "lint", "ruff", "mypy",
        "gate", "gates", "eslint", "check", "verify",
    })),
    ("ops", frozenset({
        "doctor", "preflight", "status", "health", "config", "backup", "restore",
        "migrate", "deploy", "drain", "update", "diagnostics",
    })),
    ("edit", frozenset({
        "edit", "patch", "implement", "refactor", "write", "add", "update",
        "change", "wire", "rename", "create", "port", "upgrade", "close",
    })),
    ("research", frozenset({
        "search", "find", "read", "inspect", "explain", "trace", "map",
        "analyze", "analyse", "list", "show", "where", "why", "how", "locate",
    })),
)

_TOOL_FAMILY_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("test", ("test", "pytest", "ctest", "vitest", "unittest")),
    ("build", ("build", "compile", "cmake", "ninja", "cargo")),
    ("edit", ("edit", "write", "patch", "append", "mkdir", "delete", "rename")),
    ("git", ("git", "commit", "branch", "rebase", "merge", "stash", "log")),
    ("review", ("review", "audit", "lint", "mypy", "ruff", "diff", "check", "gate")),
    ("ops", ("doctor", "preflight", "status", "config", "backup", "restore", "migrate", "drain")),
    ("read", ("read", "list", "search", "grep", "find", "inspect", "digest", "tools", "env")),
    ("shell", ("run", "exec", "shell", "cmd", "powershell", "bash")),
)

_SOURCE_PRIORITY = {"learned": 0, "rule": 1, "starter": 2}


def find_template_slots(text: str) -> tuple[tuple[int, int, str], ...]:
    """Scan ``<slot_name>`` placeholders in strict single-pass O(N) time (zero regex).

    Recognizes ``<`` followed by an ASCII letter and 0..31 ASCII ``[a-zA-Z0-9_-]``
    characters and ``>``. Ignores operators such as ``<=``, ``<<``, ``<->``,
    HTML/XML closing tags ``</...>``, empty ``<>``, digit-only ``<1>``, and
    double-bracketed ``<<slot>>``.
    """
    if not isinstance(text, str) or "<" not in text or ">" not in text:
        return ()
    slots: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "<":
            i += 1
            continue
        if i > 0 and text[i - 1] == "<":
            i += 1
            continue
        name_start = i + 1
        if name_start >= n or text[name_start] not in _SLOT_START_CHARS:
            i += 1
            continue
        j = name_start + 1
        while j < n and text[j] in _SLOT_NAME_CHARS:
            j += 1
        name_len = j - name_start
        if (
            1 <= name_len <= MAX_SLOT_NAME_LEN
            and j < n
            and text[j] == ">"
            and not (j + 1 < n and text[j + 1] == ">")
        ):
            slots.append((i, j + 1, text[name_start:j]))
            i = j + 1
            continue
        i = j
    return tuple(slots)


def _safe_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        as_float = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return as_float if math.isfinite(as_float) else None


def normalize_half_life_days(value: object) -> float:
    """Return a validated positive finite half-life or ``DEFAULT_HALF_LIFE_DAYS``."""
    parsed = _safe_finite_float(value)
    if parsed is None or parsed <= 0.0:
        return DEFAULT_HALF_LIFE_DAYS
    return parsed


def normalize_project_boost(value: object) -> float:
    """Return a validated finite project boost >= 1.0 or ``DEFAULT_PROJECT_BOOST``."""
    parsed = _safe_finite_float(value)
    if parsed is None or parsed < 0.0:
        return DEFAULT_PROJECT_BOOST
    return max(1.0, parsed)


def _is_valid_timestamp(value: object) -> bool:
    as_float = _safe_finite_float(value)
    return as_float is not None and as_float >= 0.0


def compute_recency_decay(
    updated_at: float | None,
    *,
    now_ts: float | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> float:
    """Compute exponential recency decay ``2^(-max(0, dt) / H)`` fail-closed.

    Negative ``dt`` (clock skew / future timestamp) clamps to ``0.0`` so the
    weight never exceeds ``1.0``. Non-finite, boolean, overflowing, or negative
    timestamps and non-finite/non-positive half-lives fail closed to ``0.0``.
    """
    hl = _safe_finite_float(half_life_days)
    if hl is None or hl <= 0.0:
        return 0.0
    if updated_at is None:
        return 1.0
    ts_val = _safe_finite_float(updated_at)
    if ts_val is None or ts_val < 0.0:
        return 0.0
    current = time.time() if now_ts is None else now_ts
    now_val = _safe_finite_float(current)
    if now_val is None:
        return 0.0
    delta_seconds = max(0.0, now_val - ts_val)
    delta_days = delta_seconds / _SECONDS_PER_DAY
    exponent = -delta_days / hl
    if exponent < -1022.0:
        return 0.0
    try:
        decay = math.pow(2.0, exponent)
    except (ValueError, OverflowError):
        return 0.0
    if not math.isfinite(decay):
        return 0.0
    return max(0.0, min(1.0, decay))


def _clean_scope_id(value: object) -> str:
    if not isinstance(value, str) or len(value) != SCOPE_ID_LEN:
        return ""
    if all(ch in _HEX_LOWER_CHARS for ch in value):
        return value
    return ""


def derive_scope_id(workspace_root: object) -> str:
    """Derive a privacy-safe 16-hex SHA-256 scope digest from a workspace root.

    Normalizes slashes and trailing separators before hashing with a domain
    separator so raw filesystem paths and repository names are never stored.
    """
    if not isinstance(workspace_root, str):
        return ""
    cleaned = workspace_root.strip().replace("\\", "/").rstrip("/").lower()
    if not cleaned:
        return ""
    digest = hashlib.sha256(_SCOPE_HASH_PREFIX + cleaned.encode("utf-8")).hexdigest()
    return digest[:SCOPE_ID_LEN]


@dataclass(frozen=True)
class PromptPrediction:
    """One ranked, redacted next-prompt prediction."""

    prompt: str
    reason: str
    confidence: float
    source: str
    intent: str
    slots: tuple[str, ...] = ()
    first_slot_span: tuple[int, int] | None = None
    next_step_preview: str | None = None

    def __post_init__(self) -> None:
        if not self.slots and self.first_slot_span is None and self.prompt:
            parsed = find_template_slots(self.prompt)
            if parsed:
                object.__setattr__(self, "slots", tuple(item[2] for item in parsed))
                object.__setattr__(self, "first_slot_span", (parsed[0][0], parsed[0][1]))

    def as_dict(self) -> dict[str, object]:
        return {
            "prompt": self.prompt,
            "reason": self.reason,
            "confidence": round(float(self.confidence), 3),
            "source": self.source,
            "intent": self.intent,
            "slots": list(self.slots),
            "first_slot_span": (
                [self.first_slot_span[0], self.first_slot_span[1]]
                if self.first_slot_span is not None
                else None
            ),
            "next_step_preview": self.next_step_preview,
        }


@dataclass(frozen=True)
class TurnContext:
    """Minimal sanitized context captured after a turn or supplied by CLI."""

    last_prompt: str = ""
    last_tool: str = ""
    outcome: str = "ok"
    workspace_hint: str = ""
    scope_id: str = ""

    def normalized_outcome(self) -> str:
        val = str(self.outcome or "ok").strip().lower()
        return val if val in OUTCOMES else "ok"

    def resolved_scope_id(self) -> str:
        explicit = _clean_scope_id(self.scope_id)
        if explicit:
            return explicit
        return derive_scope_id(self.workspace_hint)


@dataclass(frozen=True)
class TransitionEntry:
    """One learned ``(prev_intent, outcome, tool_family, scope_id) -> prompt`` transition."""

    prev_intent: str
    outcome: str
    tool_family: str
    next_intent: str
    prompt: str
    count: int = 1
    last_turn: int = 0
    updated_at: float | None = None
    scope_id: str = ""

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "prev_intent": self.prev_intent,
            "outcome": self.outcome,
            "tool_family": self.tool_family,
            "next_intent": self.next_intent,
            "prompt": self.prompt,
            "count": int(self.count),
            "last_turn": int(self.last_turn),
        }
        if self.updated_at is not None and _is_valid_timestamp(self.updated_at):
            payload["updated_at"] = round(float(self.updated_at), 3)
        safe_scope = _clean_scope_id(self.scope_id)
        if safe_scope:
            payload["scope_id"] = safe_scope
        return payload

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        secret_values: Iterable[str] = (),
    ) -> TransitionEntry | None:
        prompt_raw = raw.get("prompt")
        if not isinstance(prompt_raw, str):
            return None
        prompt = sanitize_transition_prompt(prompt_raw, secret_values=secret_values)
        if not prompt:
            return None
        prev_intent = _clean_tag(raw.get("prev_intent"))
        next_intent = _clean_tag(raw.get("next_intent")) or classify_intent(prompt)
        outcome_raw = str(raw.get("outcome") or "ok").strip().lower()
        outcome = outcome_raw if outcome_raw in OUTCOMES else "ok"
        tool_family = _clean_tag(raw.get("tool_family"))
        count = _strict_int(raw.get("count", 1))
        last_turn = _strict_int(raw.get("last_turn", 0))
        if count is None or last_turn is None:
            return None
        if count < 1 or count > 1_000_000 or last_turn < 0 or last_turn > 1_000_000_000:
            return None
        updated_at: float | None = None
        if "updated_at" in raw and raw.get("updated_at") is not None:
            raw_ts = raw.get("updated_at")
            if not _is_valid_timestamp(raw_ts):
                return None
            updated_at = float(raw_ts)  # type: ignore[arg-type]
        scope_id = _clean_scope_id(raw.get("scope_id"))
        return cls(
            prev_intent=prev_intent,
            outcome=outcome,
            tool_family=tool_family,
            next_intent=next_intent,
            prompt=prompt,
            count=count,
            last_turn=last_turn,
            updated_at=updated_at,
            scope_id=scope_id,
        )


def _strip_invisible(text: str, *, replace_with: str = " ") -> str:
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        replace_with
        if (ch == "\u034f" or unicodedata.category(ch) in _INVISIBLE_CATS)
        else ch
        for ch in text
    )


def _strict_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
def _clean_tag(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _strip_invisible(value, replace_with="").strip().lower()
    if len(cleaned) > 32 or not re.fullmatch(r"[a-z0-9_-]*", cleaned):
        return ""
    return cleaned


def _normalize_text(text: str) -> str:
    return _SPACE_RE.sub(" ", _strip_invisible(text, replace_with=" ")).strip()


def _has_private_path_or_redaction(text: str) -> bool:
    if REDACTED in text or WORKSPACE_LABEL in text:
        return True
    if _has_scheme_userinfo(text):
        return True
    if _WIN_PATH_RE.search(text) or _UNC_PATH_RE.search(text):
        return True
    return bool(_POSIX_HOME_RE.search(text))


def _has_scheme_userinfo(text: str) -> bool:
    if "://" not in text or "@" not in text:
        return False
    pos = text.find("://")
    n = len(text)
    while pos != -1:
        idx = pos + 3
        while idx < n:
            ch = text[idx]
            if ch == "@":
                return True
            if ch == "/" or ch.isspace():
                break
            idx += 1
        pos = text.find("://", idx - 1 if idx > pos + 3 else pos + 3)
    return False


def _is_credential_key(raw_token: str) -> bool:
    if not raw_token:
        return False
    token = raw_token.lower()
    normalized = token.replace("_", "").replace("-", "")
    if normalized in _CRED_KEY_NAMES:
        return True
    parts = [part for part in _CRED_SPLIT_RE.split(token) if part]
    if any(part in _CRED_KEY_SEGMENTS for part in parts):
        return True
    return len(parts) >= 2 and parts[-1] in _CRED_KEY_SUFFIXES and parts[-2] in _CRED_KEY_PREFIXES


def _strip_combining_marks(text: str) -> str:
    """NFKD-normalize and drop Unicode combining marks (strict O(N))."""
    if text.isascii():
        return text
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.category(ch).startswith("M")
    )


def _has_ident_assignment(sample: str) -> bool:
    if ":" not in sample and "=" not in sample:
        return False
    floor = 0
    for pos, ch in enumerate(sample):
        if ch != ":" and ch != "=":
            continue
        j = pos - 1
        while j >= floor and sample[j] in _SKIP_BEFORE_SEP:
            j -= 1
        tokens: list[str] = []
        matched = False
        for _ in range(3):
            end = j + 1
            while j >= floor and sample[j] in _ASCII_IDENT_CHARS:
                j -= 1
            if end == j + 1:
                break
            tokens.append(sample[j + 1 : end])
            if len(tokens) == 1 and _is_credential_key(tokens[0]):
                matched = True
                break
            if len(tokens) == 2 and _is_credential_key(f"{tokens[1]}_{tokens[0]}"):
                matched = True
                break
            if len(tokens) == 3 and _is_credential_key(f"{tokens[2]}_{tokens[1]}_{tokens[0]}"):
                matched = True
                break
            ws_start = j
            while j >= floor and sample[j] in (" ", "\t"):
                j -= 1
            if j == ws_start:
                break
        floor = pos + 1
        if matched:
            return True
    return False


def _has_split_credential_token(sample: str) -> bool:
    """Detect provider secret prefixes split across whitespace in strict O(N)."""
    lowered = sample.lower()
    if not any(prefix in lowered for prefix in _SPLIT_TOKEN_PREFIXES):
        return False
    n = len(sample)
    redactor_calls = 0
    for prefix in _SPLIT_TOKEN_PREFIXES:
        plen = len(prefix)
        pos = lowered.find(prefix, 0)
        while pos >= 0:
            if pos > 0 and sample[pos - 1].isalnum():
                pos = lowered.find(prefix, pos + 1)
                continue
            i = pos + plen
            body_limit = min(n, i + 128)
            first_end = i
            while first_end < body_limit and sample[first_end] in _SPLIT_TOKEN_BODY_CHARS:
                first_end += 1
            if first_end - i >= 6:
                collapsed = [sample[pos:first_end]]
                cursor = first_end
                chunks = 1
                total_body = first_end - i
                while cursor < n and chunks < 8 and total_body < 128:
                    ws = cursor
                    while ws < n and sample[ws] in (" ", "\t"):
                        ws += 1
                    if ws == cursor or ws >= n or sample[ws] not in _SPLIT_TOKEN_BODY_CHARS:
                        break
                    cend = ws
                    chunk_limit = min(n, ws + 128 - total_body)
                    while cend < chunk_limit and sample[cend] in _SPLIT_TOKEN_BODY_CHARS:
                        cend += 1
                    chunk = sample[ws:cend]
                    if len(chunk) < 4:
                        break
                    collapsed.append(chunk)
                    total_body += len(chunk)
                    cursor = cend
                    chunks += 1
                if total_body >= 16 and redactor_calls < _MAX_SPLIT_TOKEN_CHECKS:
                    redactor_calls += 1
                    if REDACTED in redact_text("".join(collapsed)):
                        return True
                pos = lowered.find(prefix, max(cursor, pos + plen))
            else:
                pos = lowered.find(prefix, max(first_end, pos + plen))
    return False


def has_credential_assignment(text: str) -> bool:
    """Detect credential-assignment shapes in strict O(N) time with zero backtracking."""
    if not isinstance(text, str) or not text:
        return False
    variants: list[str] = [text]
    stripped = _strip_invisible(text, replace_with="")
    if stripped != text:
        variants.append(stripped)
    decomposed = _strip_combining_marks(stripped)
    if decomposed not in variants:
        variants.append(decomposed)
    for sample in variants:
        if _has_scheme_userinfo(sample):
            return True
        if "bearer" in sample.lower() and _BEARER_RE.search(sample):
            return True
        if _has_ident_assignment(sample):
            return True
        if _has_split_credential_token(sample):
            return True
    return False


def sanitize_prompt_candidate(
    text: str,
    *,
    secret_values: Iterable[str] = (),
) -> str:
    """Scrub secrets/paths and refuse candidates containing redacted markers."""
    if not isinstance(text, str) or len(text) > MAX_PROMPT_CHARS * 4:
        return ""
    if has_credential_assignment(text):
        return ""
    raw = _normalize_text(text)
    if not raw or len(raw) > MAX_PROMPT_CHARS:
        return ""
    if _has_private_path_or_redaction(raw) or has_credential_assignment(raw):
        return ""
    secrets = tuple(v for v in secret_values if isinstance(v, str) and v.strip())
    scrubbed = _normalize_text(redact_text(raw, secret_values=secrets))
    if (
        not scrubbed
        or scrubbed != raw
        or _has_private_path_or_redaction(scrubbed)
        or has_credential_assignment(scrubbed)
    ):
        return ""
    return scrubbed


def sanitize_transition_prompt(
    text: str,
    *,
    secret_values: Iterable[str] = (),
) -> str:
    """Strictly validate a prompt before storing or learning from it."""
    if not isinstance(text, str) or has_credential_assignment(text):
        return ""
    cleaned = sanitize_prompt_candidate(text, secret_values=secret_values)
    if not cleaned or cleaned.lstrip().startswith("/"):
        return ""
    return cleaned


def classify_intent(text: str) -> str:
    """Classify a sanitized prompt into one bounded intent label."""
    if not isinstance(text, str) or not text.strip():
        return ""
    scrubbed = redact_text(text)
    if not scrubbed.strip():
        return ""
    tokens = set(_TOKEN_RE.findall(scrubbed.lower()))
    if not tokens:
        return ""
    best_intent = "general"
    best_score = 0
    for intent, keywords in _INTENT_KEYWORDS:
        score = len(tokens & keywords)
        if score > best_score:
            best_score = score
            best_intent = intent
    return best_intent


def classify_tool_family(tool_name: str) -> str:
    """Map a tool or command name into one bounded family label."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return ""
    lowered = _strip_invisible(tool_name, replace_with="").strip().lower().lstrip("/")
    if not lowered:
        return ""
    for family, needles in _TOOL_FAMILY_MAP:
        if any(needle in lowered for needle in needles):
            return family
    return ""


def extract_safe_target(text: str) -> str:
    """Extract at most one safe basename (never a full path or credential)."""
    if not isinstance(text, str) or not text.strip():
        return ""
    scrubbed = redact_text(text)
    if REDACTED in scrubbed:
        return ""
    match = _SAFE_TARGET_RE.search(scrubbed)
    if not match:
        return ""
    candidate = match.group(1)
    if REDACTED in candidate or len(candidate) > 64:
        return ""
    return candidate


def _token_set(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    inter = len(left & right)
    union = len(left | right)
    return inter / union if union else 0.0


def _make_pred(
    prompt: str,
    reason: str,
    confidence: float,
    source: str,
    intent: str,
    *,
    secret_values: Iterable[str] = (),
) -> PromptPrediction | None:
    safe_prompt = sanitize_prompt_candidate(prompt, secret_values=secret_values)
    if not safe_prompt:
        return None
    safe_reason = _normalize_text(reason)[:MAX_REASON_CHARS]
    clamped = max(0.05, min(0.99, float(confidence)))
    return PromptPrediction(
        prompt=safe_prompt,
        reason=safe_reason,
        confidence=clamped,
        source=source,
        intent=intent,
    )


def predict_deterministic(
    ctx: TurnContext,
    *,
    secret_values: Iterable[str] = (),
) -> tuple[PromptPrediction, ...]:
    """Produce stage- and outcome-aware deterministic next-prompt candidates."""
    intent = classify_intent(ctx.last_prompt)
    tool_family = classify_tool_family(ctx.last_tool)
    outcome = ctx.normalized_outcome()
    target = extract_safe_target(ctx.last_prompt)
    for_target = f" for {target}" if target else ""
    covering_target = f" covering {target}" if target else ""

    raw: list[tuple[str, str, float, str, str]] = []
    if not intent and not tool_family:
        raw = [
            ("Run `python -m sonder_runtime doctor --fix-hints` to check runtime health", "cold start: verify health", 0.72, "starter", "ops"),
            ("Inspect git status and recent commits to orient in the repository", "cold start: repo state", 0.68, "starter", "research"),
            ("Map the main modules and test entry points for this project", "cold start: architecture map", 0.62, "starter", "research"),
        ]
    elif outcome == "error":
        stage = tool_family or intent
        if stage == "test":
            raw = [
                (f"Diagnose the failing test{for_target}, fix the root cause, and re-run it", "test failed: diagnose & fix", 0.90, "rule", "debug"),
                (f"Inspect the failure traceback{for_target} and isolate a minimal reproducer", "test failed: isolate repro", 0.80, "rule", "debug"),
                ("Check the current git diff for regressions introduced by recent edits", "test failed: check diff", 0.72, "rule", "review"),
            ]
        elif stage == "build":
            raw = [
                (f"Diagnose the build error{for_target}, apply the minimal fix, and rebuild", "build failed: fix & rebuild", 0.90, "rule", "debug"),
                ("Inspect the last build log tail for missing symbols, headers, or flags", "build failed: inspect log", 0.79, "rule", "research"),
                ("Verify build configuration and dependencies without changing source code", "build failed: check config", 0.69, "rule", "ops"),
            ]
        elif stage == "ops":
            raw = [
                ("Run `python -m sonder_runtime doctor --fix-hints` to list prioritized recovery steps", "ops error: doctor hints", 0.90, "rule", "ops"),
                ("Run `python -m sonder_runtime config` to inspect the redacted effective configuration", "ops error: inspect config", 0.78, "rule", "ops"),
                ("Run `python -m sonder_runtime status` to verify build, profile, and schema state", "ops error: check status", 0.70, "rule", "ops"),
            ]
        else:
            raw = [
                (f"Diagnose the error{for_target}, explain the root cause, and apply a minimal fix", "error: diagnose & fix", 0.88, "rule", "debug"),
                ("Run `python -m sonder_runtime doctor --fix-hints` to check for environment issues", "error: verify environment", 0.74, "rule", "ops"),
                (f"Re-run the failing step{for_target} after isolating the exact error message", "error: isolate & retry", 0.66, "rule", "test"),
            ]
    else:
        stage = tool_family if tool_family in ("edit", "test", "build", "review", "ops", "read") else intent
        if stage == "edit":
            raw = [
                (f"Run targeted tests{covering_target} and report exact pass/fail counts", "edit ok: verify with tests", 0.86, "rule", "test"),
                (f"Review the diff{for_target} for edge cases, security, and secret redaction", "edit ok: review diff", 0.78, "rule", "review"),
                ("Run lint, typing, and architecture gates to check repository compliance", "edit ok: run CI gates", 0.70, "rule", "review"),
            ]
        elif stage == "test":
            raw = [
                (f"Review the diff{for_target} for edge cases, regressions, and untested paths", "tests passed: audit diff", 0.82, "rule", "review"),
                ("Run lint, typing, and architecture gates before requesting review", "tests passed: run CI gates", 0.76, "rule", "review"),
                ("Summarize the changes, verification counts, and remaining risks", "tests passed: summarize", 0.68, "rule", "review"),
            ]
        elif stage == "build":
            raw = [
                (f"Run targeted tests{covering_target} against the fresh build", "build ok: run tests", 0.85, "rule", "test"),
                ("Review the current diff and confirm zero stray warnings or artifacts", "build ok: review diff", 0.74, "rule", "review"),
                ("Check build output size and performance compared to the baseline", "build ok: check delta", 0.64, "rule", "research"),
            ]
        elif stage in ("read", "research"):
            raw = [
                (f"Implement the first minimal slice{for_target} with focused unit tests", "research ok: implement step 1", 0.81, "rule", "edit"),
                (f"List open risks, assumptions, and trade-offs{for_target}", "research ok: surface risks", 0.72, "rule", "review"),
                ("Propose a minimal verification plan before editing any files", "research ok: plan tests", 0.66, "rule", "test"),
            ]
        elif stage == "review":
            raw = [
                (f"Fix the highest-severity review findings{for_target} and re-verify", "review ok: fix findings", 0.84, "rule", "edit"),
                (f"Run targeted tests{covering_target} to confirm the reviewed area passes", "review ok: run tests", 0.74, "rule", "test"),
                ("Summarize the verdict, resolved items, and any deferred follow-ups", "review ok: summarize", 0.66, "rule", "review"),
            ]
        elif stage == "ops":
            raw = [
                ("Run `python -m sonder_runtime doctor --fix-hints` for prioritized health checks", "ops ok: check doctor", 0.82, "rule", "ops"),
                ("Run `python -m sonder_runtime preflight --skip-ollama` to verify local prerequisites", "ops ok: run preflight", 0.74, "rule", "ops"),
                ("Run `python -m sonder_runtime status` to inspect build and migration status", "ops ok: inspect status", 0.66, "rule", "ops"),
            ]
        else:
            raw = [
                (f"Run targeted tests{covering_target} to verify the current behavior", "follow-up: verify behavior", 0.72, "rule", "test"),
                ("Review the current diff for edge cases and missing tests", "follow-up: review diff", 0.65, "rule", "review"),
                ("Summarize next steps, open risks, and recommended verification", "follow-up: summarize plan", 0.58, "rule", "research"),
            ]

    out: list[PromptPrediction] = []
    for prompt, reason, conf, src, pred_intent in raw:
        pred = _make_pred(prompt, reason, conf, src, pred_intent, secret_values=secret_values)
        if pred is not None:
            out.append(pred)
    return tuple(out)


class MarkovTransitionModel:
    """Bounded history-indexed Markov + Sparse-Dirichlet CTW scorer."""

    def __init__(
        self,
        *,
        max_transitions: int = MAX_TRANSITIONS,
        turn_counter: int = 0,
        entries: Sequence[TransitionEntry] = (),
        ctw: WorkflowPredictor | None = None,
    ) -> None:
        self.max_transitions = max(1, min(MAX_TRANSITIONS, int(max_transitions)))
        self.turn_counter = max(0, int(turn_counter))
        self._entries: dict[tuple[str, str, str, str, str], TransitionEntry] = {}
        self._by_bucket: dict[tuple[str, str, str], list[TransitionEntry]] = {}
        self.ctw: WorkflowPredictor = (
            ctw
            if ctw is not None
            else WorkflowPredictor(
                depth=CTW_MAX_DEPTH,
                mode="ctw",
                sparse=True,
                half_life_days=DEFAULT_HALF_LIFE_DAYS,
                project_boost=DEFAULT_CTW_PROJECT_BOOST,
                max_nodes=CTW_MAX_NODES,
            )
        )
        for entry in entries:
            safe_scope = _clean_scope_id(entry.scope_id)
            normalized = (
                entry
                if safe_scope == entry.scope_id
                else TransitionEntry(
                    prev_intent=entry.prev_intent,
                    outcome=entry.outcome,
                    tool_family=entry.tool_family,
                    next_intent=entry.next_intent,
                    prompt=entry.prompt,
                    count=entry.count,
                    last_turn=entry.last_turn,
                    updated_at=entry.updated_at,
                    scope_id=safe_scope,
                )
            )
            key = self._key(
                normalized.prev_intent,
                normalized.outcome,
                normalized.tool_family,
                normalized.scope_id,
                normalized.prompt,
            )
            self._entries[key] = normalized
        self._evict_if_needed()
        self._rebuild_index()

    @staticmethod
    def _key(
        prev_intent: str,
        outcome: str,
        tool_family: str,
        scope_id: str,
        prompt: str,
    ) -> tuple[str, str, str, str, str]:
        return (prev_intent, outcome, tool_family, scope_id, prompt.casefold())

    def _rebuild_index(self) -> None:
        index: dict[tuple[str, str, str], list[TransitionEntry]] = {}
        for entry in self._entries.values():
            bucket = (entry.outcome, entry.prev_intent, entry.tool_family)
            index.setdefault(bucket, []).append(entry)
        self._by_bucket = index

    def _candidate_entries(
        self,
        prev_intent: str,
        outcome: str,
        tool_family: str,
    ) -> list[tuple[TransitionEntry, float, str]]:
        out: list[tuple[TransitionEntry, float, str]] = []
        exact = self._by_bucket.get((outcome, prev_intent, tool_family), ())
        exact_label = f"learned: {prev_intent or 'start'}+{outcome}"
        for entry in exact:
            out.append((entry, 1.0, exact_label))
        if prev_intent and tool_family:
            intent_only = self._by_bucket.get((outcome, prev_intent, ""), ())
            intent_label = f"learned: {prev_intent}+{outcome}"
            for entry in intent_only:
                out.append((entry, 0.6, intent_label))
            tool_only = self._by_bucket.get((outcome, "", tool_family), ())
            tool_label = f"learned: tool={tool_family}+{outcome}"
            for entry in tool_only:
                out.append((entry, 0.5, tool_label))
        return out

    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> tuple[TransitionEntry, ...]:
        return tuple(
            sorted(
                self._entries.values(),
                key=lambda e: (-e.last_turn, -e.count, e.prompt),
            )
        )

    def _evict_if_needed(self) -> None:
        if len(self._entries) <= self.max_transitions:
            return
        ranked = sorted(
            self._entries.items(),
            key=lambda kv: (kv[1].last_turn, kv[1].count, kv[1].prompt),
        )
        drop_count = len(self._entries) - self.max_transitions
        for key, _entry in ranked[:drop_count]:
            self._entries.pop(key, None)

    def observe(
        self,
        prev_ctx: TurnContext,
        next_prompt: str,
        *,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        scope_id: str | None = None,
    ) -> bool:
        """Record one sanitized transition; returns ``False`` if refused."""
        safe_prompt = sanitize_transition_prompt(next_prompt, secret_values=secret_values)
        if not safe_prompt:
            return False
        prev_intent = classify_intent(prev_ctx.last_prompt)
        outcome = prev_ctx.normalized_outcome()
        tool_family = classify_tool_family(prev_ctx.last_tool)
        next_intent = classify_intent(safe_prompt)
        resolved_scope = (
            _clean_scope_id(scope_id)
            if scope_id is not None
            else prev_ctx.resolved_scope_id()
        )
        safe_ts: float | None
        if now_ts is None:
            safe_ts = round(time.time(), 3)
        elif _is_valid_timestamp(now_ts):
            safe_ts = round(float(now_ts), 3)
        else:
            safe_ts = None
        self.turn_counter += 1
        key = self._key(prev_intent, outcome, tool_family, resolved_scope, safe_prompt)
        existing = self._entries.get(key)
        if existing is None:
            new_entry = TransitionEntry(
                prev_intent=prev_intent,
                outcome=outcome,
                tool_family=tool_family,
                next_intent=next_intent,
                prompt=safe_prompt,
                count=1,
                last_turn=self.turn_counter,
                updated_at=safe_ts,
                scope_id=resolved_scope,
            )
        else:
            new_entry = TransitionEntry(
                prev_intent=existing.prev_intent,
                outcome=existing.outcome,
                tool_family=existing.tool_family,
                next_intent=next_intent or existing.next_intent,
                prompt=existing.prompt,
                count=min(1_000_000, existing.count + 1),
                last_turn=self.turn_counter,
                updated_at=safe_ts if safe_ts is not None else existing.updated_at,
                scope_id=resolved_scope,
            )
        prev_len = len(self._entries)
        self._entries[key] = new_entry
        ctw_now: float | None = (
            float(safe_ts) if (safe_ts is not None and safe_ts >= 0.0) else None
        )
        self.ctw.observe(
            prev_ctx,
            safe_prompt,
            secret_values=secret_values,
            now_ts=ctw_now,
            scope_id=resolved_scope,
        )
        if len(self._entries) > self.max_transitions:
            self._evict_if_needed()
            self._rebuild_index()
        elif existing is not None or len(self._entries) != prev_len:
            bucket = (outcome, prev_intent, tool_family)
            if existing is None:
                self._by_bucket.setdefault(bucket, []).append(new_entry)
            else:
                rows = self._by_bucket.get(bucket, [])
                for idx, row in enumerate(rows):
                    if row is existing:
                        rows[idx] = new_entry
                        break
                else:
                    self._rebuild_index()
        return True

    def score_candidates(
        self,
        ctx: TurnContext,
        *,
        limit: int = MAX_TOP_K,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        scope_id: str | None = None,
        project_boost: float = DEFAULT_PROJECT_BOOST,
        allow_cross_project_prompts: bool = False,
    ) -> tuple[PromptPrediction, ...]:
        """Score learned follow-ups using half-life decay and scope blending."""
        if not self._entries:
            return ()
        prev_intent = classify_intent(ctx.last_prompt)
        outcome = ctx.normalized_outcome()
        tool_family = classify_tool_family(ctx.last_tool)
        now_turn = max(self.turn_counter, 1)
        active_scope = (
            _clean_scope_id(scope_id)
            if scope_id is not None
            else ctx.resolved_scope_id()
        )
        boost = normalize_project_boost(project_boost)

        scores: dict[str, tuple[float, int, str, str, int]] = {}
        total_weight = 0.0
        hl_val = _safe_finite_float(half_life_days)
        hl_ok = hl_val is not None and hl_val > 0.0
        inv_hl_sec = (-1.0 / (_SECONDS_PER_DAY * hl_val)) if (hl_ok and hl_val is not None) else 0.0
        raw_now = time.time() if now_ts is None else now_ts
        now_parsed = _safe_finite_float(raw_now) if hl_ok else None
        now_ok = hl_ok and now_parsed is not None
        now_val = now_parsed if now_parsed is not None else 0.0
        for entry, match_weight, base_label in self._candidate_entries(prev_intent, outcome, tool_family):
            updated_at = entry.updated_at
            if updated_at is not None:
                if not now_ok:
                    continue
                ts_val = _safe_finite_float(updated_at)
                if ts_val is None or ts_val < 0.0:
                    continue
                delta_s = now_val - ts_val
                if delta_s <= 0.0:
                    recency = 1.0
                else:
                    exponent = delta_s * inv_hl_sec
                    if exponent < -1022.0:
                        continue
                    try:
                        recency = math.pow(2.0, exponent)
                    except (ValueError, OverflowError):
                        continue
                    if recency <= 0.0 or not math.isfinite(recency):
                        continue
            else:
                age = max(0, now_turn - entry.last_turn)
                recency = math.exp(-age / 250.0)
            if recency <= 0.0:
                continue
            if active_scope:
                if entry.scope_id == active_scope:
                    scope_weight = boost
                    label = f"{base_label} [project]"
                elif not entry.scope_id:
                    scope_weight = 1.0
                    label = base_label
                else:
                    if not allow_cross_project_prompts:
                        continue
                    scope_weight = DEFAULT_CROSS_PROJECT_WEIGHT
                    label = f"{base_label} [global]"
            else:
                scope_weight = 1.0 if not entry.scope_id else DEFAULT_UNSCOPED_PROJECT_WEIGHT
                label = base_label

            freq = 1.0 + math.log1p(entry.count)
            weight = match_weight * scope_weight * freq * recency
            total_weight += weight
            key = entry.prompt.casefold()
            cur = scores.get(key)
            if cur is None:
                scores[key] = (weight, entry.last_turn, entry.prompt, label, entry.count)
            else:
                scores[key] = (
                    cur[0] + weight,
                    max(cur[1], entry.last_turn),
                    cur[2],
                    cur[3] if weight <= cur[0] else label,
                    cur[4] + entry.count,
                )

        if not scores or total_weight <= 0.0:
            return ()

        ranked = sorted(
            scores.values(),
            key=lambda row: (-row[0], -row[1], row[2]),
        )
        out: list[PromptPrediction] = []
        for weight, _last_turn, prompt, label, count in ranked:
            share = weight / total_weight
            conf = min(0.96, max(0.35, 0.45 + 0.50 * share + min(0.12, 0.04 * count)))
            pred = _make_pred(
                prompt,
                f"{label} (x{count})",
                conf,
                "learned",
                classify_intent(prompt),
                secret_values=secret_values,
            )
            if pred is not None:
                out.append(pred)
            if len(out) >= max(1, min(MAX_TOP_K, limit)):
                break
        return tuple(out)

    def score_ctw_candidates(
        self,
        ctx: TurnContext,
        *,
        limit: int = MAX_TOP_K,
        secret_values: Iterable[str] = (),
        now_ts: float | None = None,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        scope_id: str | None = None,
        project_boost: float = DEFAULT_CTW_PROJECT_BOOST,
        redactor: Callable[[str], str] | None = None,
        allow_cross_project_prompts: bool = False,
    ) -> tuple[PromptPrediction, ...]:
        """Score candidates from the embedded Sparse-Dirichlet CTW model."""
        if not self.ctw.turn_counter:
            return ()
        hl_val = _safe_finite_float(half_life_days)
        hl_arg: float | None = hl_val if (hl_val is not None and hl_val > 0.0) else None
        now_parsed = _safe_finite_float(now_ts) if now_ts is not None else None
        now_arg: float | None = now_parsed if (now_parsed is not None and now_parsed >= 0.0) else None
        boost_parsed = _safe_finite_float(project_boost)
        boost_arg = max(1.0, boost_parsed) if (boost_parsed is not None and boost_parsed >= 0.0) else DEFAULT_CTW_PROJECT_BOOST
        active_scope = (
            _clean_scope_id(scope_id)
            if scope_id is not None
            else ctx.resolved_scope_id()
        )
        if not self.ctw.has_effective_state_match(
            ctx,
            now_ts=now_arg,
            half_life_days=hl_arg,
            scope_id=active_scope,
        ):
            return ()
        cap = max(1, min(MAX_TOP_K, int(limit)))
        raw_preds = self.ctw.score_candidates(
            ctx,
            limit=cap,
            secret_values=secret_values,
            now_ts=now_arg,
            half_life_days=hl_arg,
            scope_id=active_scope,
            project_boost=boost_arg,
            allow_cross_project_prompts=allow_cross_project_prompts,
        )
        out: list[PromptPrediction] = []
        for item in raw_preds:
            if redactor is not None:
                try:
                    if redactor(item.prompt) != item.prompt or REDACTED in item.prompt:
                        continue
                except Exception as exc:  # noqa: BLE001 - fail closed on redactor errors
                    logger.debug("ctw redactor check failed: %s", type(exc).__name__)
                    continue
            pred = _make_pred(
                item.prompt,
                item.reason,
                item.confidence,
                item.source,
                item.intent,
                secret_values=secret_values,
            )
            if pred is not None:
                out.append(pred)
        return tuple(out)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": STORE_SCHEMA,
            "turn_counter": self.turn_counter,
            "entries": [entry.as_dict() for entry in self.entries()],
        }

    def to_v2_dict(self, *, entries: Sequence[TransitionEntry] | None = None) -> dict[str, object]:
        """Serialize compact v2 envelope containing Markov entries + CTW state + SHA-256."""
        selected = self.entries() if entries is None else entries
        payload: dict[str, object] = {
            "schema": STORE_SCHEMA_V2,
            "turn_counter": int(self.turn_counter),
            "entries": [entry.as_dict() for entry in selected],
            "ctw": self.ctw.to_dict(),
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
            sort_keys=True,
        ).encode("utf-8")
        payload["check"] = hashlib.sha256(canonical).hexdigest()
        return payload

    @classmethod
    def from_dict(
        cls,
        raw: object,
        *,
        max_transitions: int = MAX_TRANSITIONS,
        secret_values: Iterable[str] = (),
        redactor: Callable[[str], str] | None = None,
    ) -> MarkovTransitionModel:
        if not isinstance(raw, Mapping):
            return cls(max_transitions=max_transitions)
        schema = raw.get("schema")
        if schema == CTW_SCHEMA:
            ctw = WorkflowPredictor.from_dict(
                dict(raw),
                secret_values=secret_values,
                redactor=redactor,
            )
            return cls(
                max_transitions=max_transitions,
                turn_counter=ctw.turn_counter,
                entries=(),
                ctw=ctw,
            )
        if schema == STORE_SCHEMA_V2:
            if set(raw.keys()) != {"schema", "turn_counter", "entries", "ctw", "check"}:
                return cls(max_transitions=max_transitions)
            checksum = raw.get("check")
            if not isinstance(checksum, str) or len(checksum) != 64:
                return cls(max_transitions=max_transitions)
            body = {
                "schema": raw["schema"],
                "turn_counter": raw["turn_counter"],
                "entries": raw["entries"],
                "ctw": raw["ctw"],
            }
            try:
                canonical_utf8 = json.dumps(
                    body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                    sort_keys=True,
                ).encode("utf-8")
                digest_utf8 = hashlib.sha256(canonical_utf8).hexdigest()
                if digest_utf8 != checksum:
                    canonical_ascii = json.dumps(
                        body,
                        ensure_ascii=True,
                        separators=(",", ":"),
                        allow_nan=False,
                        sort_keys=True,
                    ).encode("utf-8")
                    if hashlib.sha256(canonical_ascii).hexdigest() != checksum:
                        return cls(max_transitions=max_transitions)
            except (TypeError, ValueError, OverflowError):
                return cls(max_transitions=max_transitions)
            turn_counter = _strict_int(raw.get("turn_counter", 0))
            if turn_counter is None:
                return cls(max_transitions=max_transitions)
            raw_entries = raw.get("entries")
            if not isinstance(raw_entries, list):
                return cls(max_transitions=max_transitions)
            parsed: list[TransitionEntry] = []
            for item in raw_entries[: max_transitions * 2]:
                if not isinstance(item, Mapping):
                    continue
                entry = TransitionEntry.from_dict(item, secret_values=secret_values)
                if entry is not None:
                    parsed.append(entry)
            ctw = WorkflowPredictor.from_dict(
                raw.get("ctw"),
                secret_values=secret_values,
                redactor=redactor,
            )
            return cls(
                max_transitions=max_transitions,
                turn_counter=max(0, turn_counter),
                entries=parsed,
                ctw=ctw,
            )
        if schema != STORE_SCHEMA:
            return cls(max_transitions=max_transitions)
        turn_counter = _strict_int(raw.get("turn_counter", 0))
        if turn_counter is None:
            turn_counter = 0
        raw_entries = raw.get("entries")
        if not isinstance(raw_entries, list):
            return cls(max_transitions=max_transitions, turn_counter=max(0, turn_counter))
        parsed_v1: list[TransitionEntry] = []
        for item in raw_entries[: max_transitions * 2]:
            if not isinstance(item, Mapping):
                continue
            entry = TransitionEntry.from_dict(item, secret_values=secret_values)
            if entry is not None:
                parsed_v1.append(entry)
        return cls(
            max_transitions=max_transitions,
            turn_counter=max(0, turn_counter),
            entries=parsed_v1,
        )


def predict_chain_next(
    candidate: PromptPrediction,
    model: MarkovTransitionModel | None = None,
    *,
    min_confidence: float = CHAIN_MIN_CONFIDENCE,
    secret_values: Iterable[str] = (),
    now_ts: float | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    scope_id: str | None = None,
    project_boost: float = DEFAULT_PROJECT_BOOST,
    allow_cross_project_prompts: bool = False,
) -> str | None:
    """Pure read-only one-hop follow-up lookup for a top prediction candidate."""
    if not candidate.prompt:
        return None
    mc = _safe_finite_float(min_confidence)
    if mc is None:
        return None
    base_tokens = _token_set(candidate.prompt)
    hop_ctx = TurnContext(
        last_prompt=candidate.prompt,
        last_tool="",
        outcome="ok",
        scope_id=_clean_scope_id(scope_id) if scope_id is not None else "",
    )
    pool: list[PromptPrediction] = []
    if model is not None:
        pool.extend(
            model.score_candidates(
                hop_ctx,
                limit=3,
                secret_values=secret_values,
                now_ts=now_ts,
                half_life_days=half_life_days,
                scope_id=scope_id,
                project_boost=project_boost,
                allow_cross_project_prompts=allow_cross_project_prompts,
            )
        )
    pool.extend(predict_deterministic(hop_ctx, secret_values=secret_values))
    for follow in pool:
        if float(follow.confidence) < mc:
            continue
        safe = sanitize_prompt_candidate(follow.prompt, secret_values=secret_values)
        if not safe:
            continue
        if _jaccard(base_tokens, _token_set(safe)) >= _JACCARD_DEDUPE_THRESHOLD:
            continue
        return safe
    return None


def merge_and_dedupe(
    deterministic: Sequence[PromptPrediction],
    learned: Sequence[PromptPrediction],
    *,
    top_k: int = DEFAULT_TOP_K,
    secret_values: Iterable[str] = (),
) -> tuple[PromptPrediction, ...]:
    """Merge deterministic and learned predictions with Jaccard deduplication."""
    cap = max(1, min(MAX_TOP_K, int(top_k)))
    candidates = sorted(
        (*learned, *deterministic),
        key=lambda p: (-float(p.confidence), _SOURCE_PRIORITY.get(p.source, 9), p.prompt),
    )
    chosen: list[PromptPrediction] = []
    chosen_tokens: list[frozenset[str]] = []
    for pred in candidates:
        safe = sanitize_prompt_candidate(pred.prompt, secret_values=secret_values)
        if not safe:
            continue
        tokens = _token_set(safe)
        if any(_jaccard(tokens, seen) >= _JACCARD_DEDUPE_THRESHOLD for seen in chosen_tokens):
            continue
        chosen.append(
            PromptPrediction(
                prompt=safe,
                reason=pred.reason,
                confidence=pred.confidence,
                source=pred.source,
                intent=pred.intent,
                slots=pred.slots,
                first_slot_span=pred.first_slot_span,
                next_step_preview=pred.next_step_preview,
            )
        )
        chosen_tokens.append(tokens)
        if len(chosen) >= cap:
            break
    return tuple(chosen)


__all__ = [
    "CHAIN_MIN_CONFIDENCE",
    "DEFAULT_CTW_PROJECT_BOOST",
    "DEFAULT_HALF_LIFE_DAYS",
    "DEFAULT_PROJECT_BOOST",
    "DEFAULT_TOP_K",
    "MAX_PROMPT_CHARS",
    "MAX_SLOT_NAME_LEN",
    "MAX_TOP_K",
    "MAX_TRANSITIONS",
    "OUTCOMES",
    "SCOPE_ID_LEN",
    "STORE_SCHEMA",
    "STORE_SCHEMA_V2",
    "MarkovTransitionModel",
    "PromptPrediction",
    "TransitionEntry",
    "TurnContext",
    "classify_intent",
    "classify_tool_family",
    "compute_recency_decay",
    "derive_scope_id",
    "extract_safe_target",
    "find_template_slots",
    "has_credential_assignment",
    "merge_and_dedupe",
    "normalize_half_life_days",
    "normalize_project_boost",
    "predict_chain_next",
    "predict_deterministic",
    "sanitize_prompt_candidate",
    "sanitize_transition_prompt",
]
