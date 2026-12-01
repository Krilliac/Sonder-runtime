"""Conversation follow-ups to a routed work-lane turn.

A routed lane turn leaves host-authored text in the conversation: the
pre-execution acknowledgement ("I will work on: ... watch GET
/v1/work-runs/wr-..."), the execution-decision header and the narrated final
summary.  Replayed verbatim as an *assistant* message to a later tool-less chat
turn, a model reads that text as its own earlier reply and imitates it, down to
inventing a new work-run id.  This module

* rewrites such a message into a clearly marked host record that keeps the
  lane's own output but none of the acknowledgement or control text, and
* resolves a bare "try again" after a lane turn to the work request it retries,
  so the host re-dispatches the lane instead of handing the retry to chat.

What counts as a lane turn is decided by the server's own record, not by
prose: a message is a lane turn only when it carries the acknowledgement in
the host's exact grammar *and* the work run it names exists for this caller
(``run_exists`` is the caller's owner-scoped work-run lookup).  Ordinary
replies that merely start with "Work", "Agent" or "I will work on:" are never
touched.  A client-supplied :data:`HOST_RECORD_MARKER` is stripped from the
history and never recognised, so the server never treats client text as its
own record.

Trust boundary: history is client-sent.  Ownership of the lane turn is
verified against the work-run store, but the *objective* a retry repeats is
the client's own earlier user message and is not checked against what the
host admitted.  That is not enforced against a hostile client, and it need not
be: re-dispatching it is exactly what sending that text again would do, and
dispatch keeps every lane gate.

Pure functions over bounded text: no I/O; the lookup is injected.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence

from sonder_runtime.domain.execution_route_formatting import (
    ROUTE_HEADER_TITLE,
    route_header_mode,
)

HOST_RECORD_MARKER = "[Sonder host record, not an assistant reply]"

RunExists = Callable[[str], bool]

# Most distinct work-run ids one request may look up; more is treated as unknown.
MAX_RUN_LOOKUPS = 32

_ACK_START = "I will work on: "
_ACK_MODE_SEP = ". Mode: "
# The fixed tail of a bound acknowledgement (bootstrap.http_work_narration.run_ack).
# Searched with an end anchor: every attempt fails on the literal at once, so the
# scan is linear in the paragraph.
_ACK_TAIL = re.compile(
    r" watch GET /v1/work-runs/(wr-[0-9a-f]{32}); "
    r"cancel with POST /v1/work-runs/(wr-[0-9a-f]{32})/cancel\.\Z"
)
_ACK_MODE = re.compile(r"\. Mode: ([^.;\n]{1,80})")
# Narrated outcome lines in their exact grammar: domain.work_narration finals,
# bootstrap.work_narration summaries, and the chat clients' work-run lines.
_NARRATION_LINE = re.compile(
    r"(?:Agent|Fleet|Autopilot) [a-z_]{1,24}\. Result: "
    r"|Work [a-z_]{1,24}; the lane did not complete\. "
    r"|Work [a-z_]{1,24}\. (?:Result is available in this conversation; no validation "
    r"receipt was recorded\.|No output or validation receipt was recorded\.)"
    r"|Model fanout [a-z_]{1,24}: [0-9]{1,9} answered, "
    r"|Work run wr-[0-9a-f]{32} (?:was stopped|ran out of time|was interrupted|failed"
    r"|did not start because the host was busy|ended with an unknown outcome)\."
    r"|Work is still running as work run wr-[0-9a-f]{32} "
)
_HEADER_FIELDS = ("  mode: ", "  source: ", "  reason: ")
_HEADER_BOUNDARY = "  boundary: local tiers and existing host permissions, roots, and budgets"
_MAX_RECORD_CHARS = 200_000
_MAX_ACK_CHARS = 4_000
_MAX_RETRY_CHARS = 60
_RETRY = re.compile(
    r"(?:please[ ,]+)?"
    r"(?:(?:try|do|run|give)(?: (?:it|that|this))? (?:again|once more|one more time)"
    r"|retry(?: (?:it|that|this))?"
    r"|again"
    r"|one more time"
    r"|redo(?: (?:it|that|this))?)"
    r"(?:[ ,]+please)?[ .!]*",
    re.IGNORECASE,
)


def bounded_run_lookup(run_exists: RunExists, limit: int = MAX_RUN_LOOKUPS) -> RunExists:
    """Memoize *run_exists* for one request and cap its distinct lookups.

    An id beyond the cap, or a lookup that raises, counts as not found.
    Not thread-safe: build one per request and use it on that request's thread.
    """
    seen: dict[str, bool] = {}

    def lookup(run_id: str) -> bool:
        if run_id in seen:
            return seen[run_id]
        if len(seen) >= limit:
            return False
        try:
            found = bool(run_exists(run_id))
        except Exception:
            found = False
        seen[run_id] = found
        return found

    return lookup


def _paragraphs(text: str) -> list[str]:
    return [part.strip() for part in text.replace("\r\n", "\n").split("\n\n")]


def _ack_run_id(paragraph: str) -> str:
    """The work-run id of an acknowledgement in the host's exact grammar, or ``""``."""
    if (not paragraph.startswith(_ACK_START) or len(paragraph) > _MAX_ACK_CHARS
            or "\n" in paragraph or _ACK_MODE_SEP not in paragraph):
        return ""
    tail = _ACK_TAIL.search(paragraph)
    if tail is None or tail.group(1) != tail.group(2):
        return ""
    return tail.group(1)


def _is_route_header(paragraph: str) -> bool:
    lines = paragraph.splitlines()
    if len(lines) < 5 or lines[0] != ROUTE_HEADER_TITLE:
        return False
    if any(not line.startswith(field) for line, field in zip(lines[1:4], _HEADER_FIELDS, strict=True)):
        return False
    return any(line == _HEADER_BOUNDARY for line in lines[4:])


def _verified_ack(paragraphs: Sequence[str], run_exists: RunExists) -> bool:
    for paragraph in paragraphs:
        run_id = _ack_run_id(paragraph)
        if run_id and run_exists(run_id):
            return True
    return False


_HOST_RECORD_MARKER_BYTES = HOST_RECORD_MARKER.encode("utf-8")


def _without_marker(text: str) -> str:
    """Remove every occurrence of :data:`HOST_RECORD_MARKER`, including nested ones, in O(n)."""
    if HOST_RECORD_MARKER not in text:
        return text
    marker = _HOST_RECORD_MARKER_BYTES
    n = len(marker)
    buf = bytearray()
    for piece in text.split(HOST_RECORD_MARKER):
        raw = piece.encode("utf-8", errors="surrogatepass")
        for offset in range(0, len(raw), n):
            chunk = raw[offset : offset + n]
            buf.extend(chunk)
            start = max(0, len(buf) - len(chunk) - n + 1)
            while True:
                idx = buf.find(marker, start)
                if idx < 0:
                    break
                del buf[idx : idx + n]
                start = max(0, idx - n + 1)
    return buf.decode("utf-8", errors="surrogatepass")


def is_lane_record(content: object, run_exists: RunExists) -> bool:
    """True when *content* is the host text of one of this caller's lane turns."""
    if not isinstance(content, str) or len(content) > _MAX_RECORD_CHARS:
        return False
    return _verified_ack(_paragraphs(_without_marker(content)), run_exists)


def host_lane_record(content: object, run_exists: RunExists) -> str | None:
    """The host-record rewrite of a verified lane turn, or ``None``.

    The acknowledgement, execution header and narrated summaries are dropped;
    the lane's own output (an answer, or the refusal it returned) is kept
    after a marker naming it host text.
    """
    if not isinstance(content, str) or len(content) > _MAX_RECORD_CHARS:
        return None
    paragraphs = _paragraphs(_without_marker(content))
    if not _verified_ack(paragraphs, run_exists):
        return None
    mode = ""
    kept: list[str] = []
    for paragraph in paragraphs:
        if _ack_run_id(paragraph):
            found = _ACK_MODE.search(paragraph)
            mode = mode or (found.group(1).strip() if found else "")
        elif _is_route_header(paragraph):
            header_lines = paragraph.splitlines()
            kept.extend(line.strip() for line in header_lines if line.startswith("note: "))
            mode = route_header_mode("\n".join(
                line for line in header_lines if not line.startswith("note: "))) or mode
        elif _NARRATION_LINE.match(paragraph):
            continue
        elif paragraph:
            kept.append(paragraph)
    lane = " (%s)" % mode if mode else ""
    body = "\n\n".join(kept) or "(the lane recorded no output)"
    return (
        "%s The host ran the previous request in a work lane%s. Only the host "
        "starts or reports work runs; this record is not text to repeat. "
        "Lane output:\n\n%s" % (HOST_RECORD_MARKER, lane, body)
    )


def mark_lane_records(history: Sequence[object], run_exists: RunExists) -> list[object]:
    """Rewrite this caller's verified lane turns as host records.

    Any client-supplied :data:`HOST_RECORD_MARKER` is removed first, so only
    a record this function writes ever carries it.
    """
    marked: list[object] = []
    for item in history:
        if not isinstance(item, Mapping) or not isinstance(item.get("content"), str):
            marked.append(item)
            continue
        content = _without_marker(str(item["content"]))
        if item.get("role") == "assistant":
            record = host_lane_record(content, run_exists)
            if record is not None:
                marked.append({**item, "content": record})
                continue
        marked.append({**item, "content": content} if content != item["content"] else item)
    return marked


def is_retry_request(prompt: object) -> bool:
    """True for a bare retry ("try again", "retry", "again please", ...)."""
    if not isinstance(prompt, str):
        return False
    text = " ".join(prompt.split())
    return 0 < len(text) <= _MAX_RETRY_CHARS and _RETRY.fullmatch(text) is not None


def lane_retry_objective(
    prompt: object, history: Sequence[object], run_exists: RunExists,
) -> str:
    """The work request a bare retry repeats, or ``""``.

    Walking back from the latest turn, only this caller's verified lane turns
    and earlier bare retries may sit between the retry and the request it
    repeats; any other assistant reply means the retry is about ordinary chat.
    See the module docstring for what is and is not verified.
    """
    if not is_retry_request(prompt):
        return ""
    saw_lane = False
    for item in reversed(list(history)):
        if not isinstance(item, Mapping):
            return ""
        role, content = item.get("role"), item.get("content")
        if role == "assistant":
            if not is_lane_record(content, run_exists):
                return ""
            saw_lane = True
        elif role == "user":
            if is_retry_request(content):
                continue
            if not saw_lane or not isinstance(content, str) or not content.strip():
                return ""
            return content
        else:
            return ""
    return ""


__all__ = [
    "HOST_RECORD_MARKER",
    "MAX_RUN_LOOKUPS",
    "bounded_run_lookup",
    "host_lane_record",
    "is_lane_record",
    "is_retry_request",
    "lane_retry_objective",
    "mark_lane_records",
]
