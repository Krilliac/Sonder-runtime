"""A delegated child never streams into the parent turn's live stream.

The child runs in a context copied from the turn (``copy_context``), so it
inherits the armed ``LiveTurnStream``.  ``provider_bridge.generate_via_gateway``
claims that stream for the first bridged generation (``claimed_for_call``); if
the parent turn had not claimed it yet (a non-streaming provider), the first
child to reach a streaming provider would write its own text as the answer.
"""
from __future__ import annotations

import contextvars
import threading
import time
from types import SimpleNamespace

from sonder_runtime.application.agents import delegation_runtime as rt
from sonder_runtime.application.chat import stream_sink
from sonder_runtime.bootstrap import delegation_wiring
from sonder_runtime.domain.agents.delegation import DelegationTaskSpec


def _child_server(on_generate):
    return SimpleNamespace(
        TIERS={"code": "m"},
        OLLAMA_POOL=SimpleNamespace(enabled=False),
        BASE="http://127.0.0.1:11434",
        _is_cloud_tier=lambda *_a: False,
        _is_cloud_model_name=lambda *_a: False,
        _bridge_provider_for_tier=lambda *_a: None,
        _agent_impl=lambda prompt, **_kw: on_generate() or "child done",
    )


def _run_child(server):
    return delegation_wiring._run_one_child(
        server,
        DelegationTaskSpec(agent_id="child-1", task="look something up", role="researcher",
                           tier="code", max_steps=2),
        parent_agent_id="coordinator", parent_project="", parent_read_only=True,
        peer_handles=("child-1",), board=rt.AgentProgressBoard(),
    )


def _bridged_generation():
    """What ``provider_bridge.generate_via_gateway`` does around a streaming provider."""
    with stream_sink.claimed_for_call() as live:
        if live is not None:
            live.emit("CHILD TEXT")


def test_child_in_a_copied_context_cannot_claim_the_parents_unclaimed_stream():
    seen: list[str] = []
    parent = stream_sink.LiveTurnStream(lambda text: (seen.append(text), True)[1])
    result_box: list = []

    with stream_sink.armed(parent):
        ctx = contextvars.copy_context()  # exactly what delegation_wiring does
        worker = threading.Thread(
            target=ctx.run,
            args=(lambda: result_box.append(_run_child(_child_server(_bridged_generation))),),
        )
        worker.start()
        worker.join(30)
    assert not worker.is_alive()
    assert result_box and result_box[0].ok is True
    assert seen == []
    assert parent.forwarded == "" and parent.claimed is False


def test_the_parent_stream_still_streams_after_a_child_ran():
    seen: list[str] = []
    parent = stream_sink.LiveTurnStream(lambda text: (seen.append(text), True)[1])
    with stream_sink.armed(parent):
        assert _run_child(_child_server(_bridged_generation)).ok is True
        with stream_sink.claimed_for_call() as live:
            assert live is parent
            live.emit("PARENT TEXT")
    assert seen == ["PARENT TEXT"]


class _SlowClaimRead(stream_sink.LiveTurnStream):
    """Widens the check-then-set window: reading ``_claimed`` yields for 20 ms.

    Without the lock in ``claim()`` every contender reads False inside that
    window and more than one wins, so this test fails on a lockless claim.
    """

    def __init__(self, *args, **kwargs):
        self._claimed_value = False
        super().__init__(*args, **kwargs)

    @property
    def _claimed(self):
        value = self._claimed_value
        time.sleep(0.02)
        return value

    @_claimed.setter
    def _claimed(self, value):
        self._claimed_value = value


def test_claim_is_atomic_across_threads():
    stream = _SlowClaimRead(lambda _t: True)
    gate = threading.Barrier(8)
    wins: list[bool] = []

    def contend():
        gate.wait()
        wins.append(stream.claim())

    threads = [threading.Thread(target=contend) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(wins) == 8
    assert wins.count(True) == 1, wins
