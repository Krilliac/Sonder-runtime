"""Live token forwarding for one streamed HTTP chat turn.

A streamed turn used to send the whole finished answer as one SSE chunk, so
the time to the first visible token equalled the whole generation.  When the
turn's rung is bridged to a provider that can stream (Sonder Inference), the
HTTP adapter arms a :class:`LiveTurnStream` for the turn and the provider
forwards content deltas to it as they are generated.

The pipeline around the model call can still change the answer after
generation (a code-gate repair, an escalation to another rung, the web-denial
guard).  Three rules keep what the client saw honest:

* **One generation streams.**  The first bridged generation of the turn
  claims the stream; every later model step in the turn (a repair, another
  rung) runs exactly as before, without streaming.
* **Unverified code is held back.**  With ``hold_marker`` set (the adapter
  sets it to a code fence while the chat code gate is enabled), forwarding
  stops at the first fence; the rest reaches the client only after the turn,
  so code the gate would repair is never shown as if it stood.  With
  ``hold_prefix`` set, an answer that *opens* with that prefix is held the
  same way (the adapter uses it for the work-lane acknowledgement, which a
  plain-chat turn may only imitate); any other opening streams after at most
  ``len(hold_prefix)`` characters.
* **The final answer wins.**  :meth:`LiveTurnStream.reconcile` compares the
  turn's final text with what was forwarded: a continuation is sent as the
  remaining delta; anything else is announced as a revision followed by the
  final answer, never silently dropped.

Pure application code: no I/O, no environment.  The adapter supplies the
writer; the provider adapter reads :func:`call_stream`.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

# Shown before the final answer when it no longer continues what was
# streamed.  Plain text: every client renders it, none needs to parse it.
REVISION_NOTICE = "[Sonder revised this answer after checking it; the final version follows.]"

_TURN: ContextVar["LiveTurnStream | None"] = ContextVar("sonder_live_turn_stream", default=None)
_CALL: ContextVar["LiveTurnStream | None"] = ContextVar("sonder_live_call_stream", default=None)


class LiveTurnStream:
    """Forward one generation's content deltas to a streaming client.

    ``write(text)`` sends one delta and returns ``False`` once the client is
    gone; ``client_gone()`` reports a departure noticed elsewhere (the
    keep-alive writer).  Not thread-safe by itself: the adapter's writer
    serialises frames with its own lock.
    """

    def __init__(
        self,
        write: Callable[[str], bool],
        *,
        write_reasoning: Callable[[str], bool] | None = None,
        write_tool_call: Callable[[dict[str, object]], bool] | None = None,
        write_telemetry: Callable[[dict[str, int | float]], bool] | None = None,
        client_gone: Callable[[], bool] | None = None,
        hold_marker: str | None = None,
        hold_prefix: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._write = write
        self._write_reasoning = write_reasoning
        self._write_tool_call = write_tool_call
        self._write_telemetry = write_telemetry
        self._measurement_calls = 0
        self.usage_estimated = False
        self.output_usage_incomplete = False
        self._multiple_claims = False
        self.telemetry_seq = 0
        self._telemetry: dict[str, int | float] | None = None
        self._json_answer: str | None = None
        self._client_gone = client_gone
        self._hold_marker = hold_marker or None
        self._hold_prefix = hold_prefix or None
        self._clock = clock
        self._claimed = False
        self._claim_lock = threading.Lock()
        self._held = False
        self._gone = False
        self.started_at = clock()
        self.first_delta_at: float | None = None
        self.forwarded = ""
        self.generated = ""
        self.reasoning_forwarded = ""
        self.reasoning_generated = ""
        self.tool_call_deltas_forwarded = 0

    @property
    def any_forwarded(self) -> bool:
        """Whether any live delta (content, reasoning, or tool call) was sent."""
        return bool(
            self.forwarded
            or self.reasoning_forwarded
            or self.tool_call_deltas_forwarded
        )

    @property
    def claimed(self) -> bool:
        return self._claimed

    @property
    def held(self) -> bool:
        """Whether forwarding stopped at the hold marker."""
        return self._held

    @property
    def cancelled(self) -> bool:
        """Whether the client has gone (generation should stop)."""
        if self._gone:
            return True
        if self._client_gone is not None and self._client_gone():
            self._gone = True
        return self._gone

    def claim(self) -> bool:
        """Claim the stream for one generation; ``False`` if already claimed."""
        # Atomic: delegated children run in threads that inherit the stream.
        with self._claim_lock:
            if self._claimed:
                self._multiple_claims = True
                return False
            self._claimed = True
            return True

    def _safe_end(self, text: str) -> int:
        """End of the forwardable prefix of ``text`` under the hold rule."""
        prefix = self._hold_prefix
        if prefix is not None and not self.forwarded:
            head = text.lstrip()
            if head.startswith(prefix):
                self._held = True
                return 0
            if prefix.startswith(head):
                return 0  # could still become the held opening
        marker = self._hold_marker
        if marker is None:
            return len(text)
        found = text.find(marker, len(self.forwarded))
        if found >= 0:
            self._held = True
            return found
        # Keep back a tail that could be the start of a split marker.
        for keep in range(min(len(marker) - 1, len(text)), 0, -1):
            if marker.startswith(text[-keep:]):
                return len(text) - keep
        return len(text)

    def emit(self, text: str) -> bool:
        """Forward one generated delta; ``False`` when the client is gone."""
        if not isinstance(text, str) or not text:
            return not self.cancelled
        self.generated += text
        if self.cancelled:
            return False
        if self._held:
            return True
        end = max(len(self.forwarded), self._safe_end(self.generated))
        piece = self.generated[len(self.forwarded):end]
        if not piece:
            return True
        if not self._write(piece):
            self._gone = True
            return False
        if self.first_delta_at is None:
            self.first_delta_at = self._clock()
        self.forwarded += piece
        return True

    def emit_reasoning(self, text: str) -> bool:
        """Forward one reasoning/thinking delta when reasoning streaming is enabled."""
        if not isinstance(text, str) or not text:
            return not self.cancelled
        self.reasoning_generated += text
        if self.cancelled:
            return False
        if self._write_reasoning is None:
            return True
        if not self._write_reasoning(text):
            self._gone = True
            return False
        if self.first_delta_at is None:
            self.first_delta_at = self._clock()
        self.reasoning_forwarded += text
        return True

    def emit_tool_call_delta(self, delta: dict[str, object]) -> bool:
        """Forward one structured tool-call delta when tool streaming is enabled."""
        if not isinstance(delta, dict) or not delta:
            return not self.cancelled
        if self.cancelled:
            return False
        if self._write_tool_call is None:
            return True
        if not self._write_tool_call(delta):
            self._gone = True
            return False
        if self.first_delta_at is None:
            self.first_delta_at = self._clock()
        self.tool_call_deltas_forwarded += 1
        return True

    def begin_telemetry(self) -> bool:
        """Only one upstream exchange can unambiguously describe this answer."""
        if self._write_telemetry is None:
            return False
        with self._claim_lock:
            self._measurement_calls += 1
            self._telemetry = None
            self._json_answer = None
            return self._measurement_calls == 1

    def emit_telemetry(self, sample: dict[str, int | float]) -> bool:
        """Measurements carry the same completion ID but never start the TTFT clock."""
        if self.cancelled:
            return False
        if self._measurement_calls == 1 and self._write_telemetry is not None:
            if not self._write_telemetry({**sample, "seq": self.telemetry_seq + 1}):
                self._gone = True
                return False
            self.telemetry_seq += 1
        return True

    def finish_telemetry(
        self, sample: dict[str, int | float], *, json_answer: str | None = None,
        output_incomplete: bool = False,
    ) -> None:
        """Only a successfully completed generation may appear in a receipt."""
        with self._claim_lock:
            if self._measurement_calls == 1 and not self._gone:
                self.output_usage_incomplete = output_incomplete
                self._telemetry = {**sample, "seq": self.telemetry_seq} if sample else None
                self._json_answer = json_answer

    def telemetry_for(self, final: str) -> dict[str, int | float] | None:
        """Do not attach a superseded attempt's measurements to a replacement answer."""
        answer = self.generated if self._json_answer is None else self._json_answer
        if (self._telemetry and not self._multiple_claims and not self.tool_call_deltas_forwarded
                and answer.strip() and answer.strip() == str(final or "").strip()):
            return dict(self._telemetry)
        return None

    def reconcile(self, final: str) -> tuple[str, bool]:
        """``(text still to send, revised)`` for the turn's final answer."""
        final = str(final or "")
        sent = self.forwarded
        if not sent:
            return final, False
        if final.startswith(sent):
            return final[len(sent):], False
        if sent.rstrip() == final.rstrip() or (
            sent.startswith(final) and not sent[len(final):].strip()
        ):
            # Only trailing whitespace differs; the client already has it all.
            return "", False
        return "\n\n%s\n\n%s" % (REVISION_NOTICE, final), True

    def ttft_ms(self) -> float | None:
        """Milliseconds from arming to the first forwarded delta, if any."""
        if self.first_delta_at is None:
            return None
        return max(0.0, (self.first_delta_at - self.started_at) * 1000.0)


@contextmanager
def armed(stream: LiveTurnStream | None) -> Iterator[LiveTurnStream | None]:
    """Arm ``stream`` for the enclosed turn (``None`` arms nothing)."""
    token = _TURN.set(stream)
    try:
        yield stream
    finally:
        _TURN.reset(token)


def turn_stream() -> LiveTurnStream | None:
    """The stream armed for the current turn, claimed or not."""
    return _TURN.get()


@contextmanager
def claimed_for_call() -> Iterator[LiveTurnStream | None]:
    """Claim the turn's stream for one provider call when it is still free.

    Yields the stream the provider must forward to, or ``None`` (nothing
    armed, or an earlier generation of this turn already streamed).
    """
    stream = _TURN.get()
    selected = stream if stream is not None and stream.claim() else None
    token = _CALL.set(selected)
    try:
        yield selected
    finally:
        _CALL.reset(token)


def call_stream() -> LiveTurnStream | None:
    """The stream the provider call in progress should forward to, if any."""
    return _CALL.get()


__all__ = [
    "LiveTurnStream",
    "REVISION_NOTICE",
    "armed",
    "call_stream",
    "claimed_for_call",
    "turn_stream",
]
