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

Pure functions over bounded text: no I/O, no authority.  Re-dispatching a retry
grants nothing the user did not already have: the objective is the user's own
earlier message, and dispatch keeps every lane gate.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from sonder_runtime.domain.execution_route_formatting import (
    ROUTE_HEADER_TITLE,
    route_header_mode,
)

HOST_RECORD_MARKER = "[Sonder host record, not an assistant reply]"

_ACK_START = "I will work on: "
_ACK_MODE = re.compile(r"\bMode: ([^.;]{1,80})")
# Narrated outcome lines (domain/work_narration and the chat clients): the
# final summary of an agent, fleet, Autopilot or work run, a fanout result,
# and a client's settled/pending work-run line.
_NARRATION_LINE = re.compile(
    r"(?:Agent|Fleet|Autopilot|Work) [A-Za-z_]{1,24}[.;] "
    r"|Model fanout [A-Za-z_]{1,24}: "
    r"|Work run wr-[0-9a-f]{8,64} "
    r"|Work is still running as work run "
)
_MAX_RECORD_CHARS = 200_000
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


def _paragraphs(text: str) -> list[str]:
    return [part.strip() for part in text.replace("\r\n", "\n").split("\n\n")]


def _is_lane_paragraph(paragraph: str) -> bool:
    return (
        paragraph.startswith(_ACK_START)
        or paragraph.startswith(ROUTE_HEADER_TITLE + "\n")
        or paragraph == ROUTE_HEADER_TITLE
        or _NARRATION_LINE.match(paragraph) is not None
    )


def is_lane_record(content: object) -> bool:
    """True when *content* is a lane turn's host text (raw or already marked)."""
    if not isinstance(content, str) or len(content) > _MAX_RECORD_CHARS:
        return False
    text = content.strip()
    if text.startswith(HOST_RECORD_MARKER):
        return True
    return any(_is_lane_paragraph(part) for part in _paragraphs(text))


def host_lane_record(content: object) -> str | None:
    """The host-record rewrite of a lane turn's text, or ``None`` if it is not one.

    The acknowledgement, execution header and narrated summaries are dropped;
    the lane's own output (an answer, or the refusal it returned) is kept
    after a marker naming it host text.  Already-marked text is unchanged.
    """
    if not isinstance(content, str) or len(content) > _MAX_RECORD_CHARS:
        return None
    text = content.strip()
    if text.startswith(HOST_RECORD_MARKER):
        return text
    mode, kept, dropped = "", [], False
    for paragraph in _paragraphs(text):
        if paragraph.startswith(_ACK_START):
            dropped = True
            found = _ACK_MODE.search(paragraph)
            mode = mode or (found.group(1).strip() if found else "")
        elif paragraph.startswith(ROUTE_HEADER_TITLE + "\n") or paragraph == ROUTE_HEADER_TITLE:
            dropped = True
            header_lines = paragraph.splitlines()
            notes = [line.strip() for line in header_lines if line.startswith("note: ")]
            mode = route_header_mode("\n".join(line for line in header_lines
                                               if not line.startswith("note: "))) or mode
            kept.extend(notes)
        elif _NARRATION_LINE.match(paragraph):
            dropped = True
        elif paragraph:
            kept.append(paragraph)
    if not dropped:
        return None
    lane = " (%s)" % mode if mode else ""
    body = "\n\n".join(kept) or "(the lane recorded no output)"
    return (
        "%s The host ran the previous request in a work lane%s. Only the host "
        "starts or reports work runs; this record is not text to repeat. "
        "Lane output:\n\n%s" % (HOST_RECORD_MARKER, lane, body)
    )


def mark_lane_records(history: Sequence[object]) -> list[object]:
    """Rewrite every assistant lane turn in *history* as a host record."""
    marked: list[object] = []
    for item in history:
        if isinstance(item, Mapping) and item.get("role") == "assistant":
            record = host_lane_record(item.get("content"))
            if record is not None:
                marked.append({**item, "content": record})
                continue
        marked.append(item)
    return marked


def is_retry_request(prompt: object) -> bool:
    """True for a bare retry ("try again", "retry", "again please", ...)."""
    if not isinstance(prompt, str):
        return False
    text = " ".join(prompt.split())
    return 0 < len(text) <= _MAX_RETRY_CHARS and _RETRY.fullmatch(text) is not None


def lane_retry_objective(prompt: object, history: Sequence[object]) -> str:
    """The work request a bare retry repeats, or ``""``.

    Walking back from the latest turn, only lane records and earlier bare
    retries may sit between the retry and the request it repeats; any other
    assistant reply means the retry is about ordinary chat.
    """
    if not is_retry_request(prompt):
        return ""
    saw_lane = False
    for item in reversed(list(history)):
        if not isinstance(item, Mapping):
            return ""
        role, content = item.get("role"), item.get("content")
        if role == "assistant":
            if not is_lane_record(content):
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
    "host_lane_record",
    "is_lane_record",
    "is_retry_request",
    "lane_retry_objective",
    "mark_lane_records",
]
