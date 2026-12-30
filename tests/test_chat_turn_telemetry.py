"""In-memory upstream SSE -> Runtime chat SSE, including the live/final boundary."""

import io

import pytest

from sonder_runtime.adapters.inference import sse_stream
from sonder_runtime.domain.common.errors import Cancelled
from sonder_runtime.interfaces.http import live_stream
from sonder_runtime.interfaces.http.facades.chat_helpers import format_sse_chunk
from tests.test_sse_usage_propagation import _FakeHandler, _parse_sse, _sse_bytes

pytestmark = pytest.mark.unit

_PROGRESS = {"processed": 12, "cache": 8, "total": 20, "time_ms": 50}
_ANSWER = {"choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]}


def _consume(handler, frames):
    live = live_stream.arm(handler, format_sse_chunk, hold_code=False)
    assert live is not None
    upstream = [
        {"id": "upstream-a", "model": "qwen3-80b", "choices": [], **frame}
        for frame in frames
    ]
    sse_stream.consume_event_stream(
        _sse_bytes([*upstream, "[DONE]"]), live, limit=100_000,
        error_fields=lambda _: ("", ""),
    )


def _project(*frames, include_usage=True, final="hi"):
    handler = _FakeHandler()
    if include_usage:
        handler._include_stream_usage = True
    _consume(handler, frames)
    sent = live_stream.write_stream_body(
        handler, format_sse_chunk, "final", "qwen3-80b", final, 1100, {},
        usage={} if include_usage else None, activity={}, lock=handler._early_stream.lock,
    )
    raw = handler.wfile.getvalue()
    assert sent and raw.endswith(b"data: [DONE]\n\n")
    return _parse_sse(raw)


def _samples(frames):
    return [f["sonder_telemetry"] for f in frames if "sonder_telemetry" in f]


def test_prefill_decode_and_post_finish_usage_share_one_completion():
    frames = _project(
        {"prompt_progress": {**_PROGRESS, "prompt": "private-input"}},
        {"choices": [{"delta": {"reasoning_content": "private-reasoning"}}]},
        {**_ANSWER, "timings": {
            "predicted_n": 3, "predicted_ms": 300, "arguments": "private-tool",
        }},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 3}},
    )
    assert "private-" not in str(frames)
    assert {f["id"] for f in frames} == {frames[0]["id"]}
    assert {f["model"] for f in frames} == {"qwen3-80b"}
    assert frames[0]["choices"][0]["delta"] == {}
    prompt = frames[0]["sonder_telemetry"]
    assert prompt["prompt_tokens"] == 20
    assert prompt["prompt_processed_tokens"] == 4
    assert prompt["prompt_uncached_tokens"] == 12
    assert prompt["prompt_tokens_per_second"] == 80
    assert "output_tokens_per_second" not in prompt
    assert "".join(c["delta"].get("content", "") for f in frames for c in f["choices"]) == "hi"
    terminal, usage = frames[-2:]
    assert terminal["choices"][0]["finish_reason"] == "stop"
    assert usage["choices"] == []
    assert usage["usage"]["total_tokens"] == 23
    final = terminal["sonder_receipt"]["telemetry"]
    assert final == _samples(frames)[-1]
    assert final["output_tokens"] == 3
    assert final["output_tokens_per_second"] == 10


def test_duplicate_regressing_and_foreign_snapshots_cannot_advance_a_generation():
    first = {"timings": {"predicted_n": 4, "predicted_ms": 200}}
    foreign = {"usage": {"completion_tokens": 100}, "timings": {"predicted_n": 100, "predicted_ms": 50}}
    frames = _project(
        first, first, {"timings": {"predicted_n": 2, "predicted_ms": 100}},
        {**foreign, "id": "another-turn"}, {**foreign, "model": "another-model"},
        {**_ANSWER, "timings": {"predicted_n": 5, "predicted_ms": 500}},
    )
    snapshots = _samples(frames)
    assert [(s["seq"], s["output_tokens"]) for s in snapshots] == [(1, 4), (2, 5)]
    assert snapshots[-1]["output_tokens_per_second"] == 10
    assert frames[-1]["usage"]["completion_tokens"] == 5


@pytest.mark.parametrize("latest", [
    {"usage": {"completion_tokens": 7}},
    {"timings": {"predicted_n": 7}},
])
def test_new_count_must_not_reuse_older_decode_duration(latest):
    frames = _project(
        {**_ANSWER, "timings": {"predicted_n": 4, "predicted_ms": 200}},
        latest,
    )
    assert _samples(frames)[0]["output_tokens_per_second"] == 20
    final = frames[-2]["sonder_receipt"]["telemetry"]
    assert final["output_tokens"] == 7
    assert "eval_ms" not in final
    assert "output_tokens_per_second" not in final


def test_revised_answer_does_not_inherit_unrelated_generation_costs():
    frames = _project({**_ANSWER, "usage": {"completion_tokens": 7}}, final="replacement")
    assert _samples(frames)[-1]["output_tokens"] == 7
    receipt = frames[-2]["sonder_receipt"]
    assert receipt["live_stream"]["revised"]
    assert "telemetry" not in receipt


def test_usage_only_with_nested_timings_and_no_live_content_keeps_id():
    frames = _project({"usage": {
        "prompt_tokens": 5, "completion_tokens": 7,
        "sonder": {"timings": {
            "prompt_n": 5, "prompt_ms": 100, "predicted_n": 7, "predicted_ms": 350,
        }},
    }})
    sample = frames[0]["sonder_telemetry"]
    assert sample["prompt_tokens_per_second"] == 50
    assert sample["output_tokens_per_second"] == 20
    assert len({f["id"] for f in frames}) == 1
    assert frames[-1]["usage"]["completion_tokens"] == 7


def test_missing_counts_or_invalid_times_are_not_filled_from_deltas_or_wall_time():
    frames = _project(
        {"choices": [{"delta": {"content": "h"}}]},
        {"choices": [{"delta": {"content": "i"}, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 6}, "timings": {"predicted_n": True, "predicted_ms": -1}},
    )
    sample = _samples(frames)[-1]
    assert sample["prompt_tokens"] == 6
    assert "output_tokens" not in sample
    assert "output_tokens_per_second" not in sample
    assert "prompt_tokens_per_second" not in sample


@pytest.mark.parametrize("frame", [
    {"usage": {"completion_tokens": 6}, "sonder": {"token_counts_from_backend": False}},
    {"usage": {"completion_tokens": 6, "sonder": {"token_counts_from_backend": False}}},
    {"usage": {"completion_tokens": 6, "synthetic": True}},
])
def test_synthetic_usage_is_never_claimed_as_measured(frame):
    frames = _project(_ANSWER, frame)
    assert frames[0]["choices"][0]["delta"]["content"] == "hi"
    assert not _samples(frames)
    assert "telemetry" not in frames[-2]["sonder_receipt"]
    assert frames[-2]["sonder_receipt"]["usage_estimated"] is True
    assert frames[-1]["usage"]["completion_tokens"] == 6


@pytest.mark.parametrize("key", ["completion_tokens", "output_tokens"])
def test_older_usage_cannot_shorten_later_decode_time(key):
    frames = _project(
        {**_ANSWER, "usage": {key: 8}, "timings": {"predicted_ms": 500}},
        {"usage": {key: 4}, "timings": {"predicted_ms": 200}},
    )
    sample = frames[-2]["sonder_receipt"]["telemetry"]
    assert sample["output_tokens"] == 8
    assert sample["eval_ms"] == 500
    assert sample["output_tokens_per_second"] == 16


@pytest.mark.parametrize("early", [0, 2])
def test_unmeasured_text_invalidates_early_decode_counts(early):
    frames = _project(
        {"usage": {"prompt_tokens": 10, "completion_tokens": early},
         "timings": {"predicted_n": early, "predicted_ms": 150}},
        _ANSWER,
    )
    sample = frames[-2]["sonder_receipt"]["telemetry"]
    assert sample["prompt_tokens"] == 10
    assert frames[-2]["sonder_receipt"]["output_usage_incomplete"] is True
    assert "output_tokens" not in sample
    assert "eval_ms" not in sample
    assert "output_tokens_per_second" not in sample


@pytest.mark.parametrize("final", [0, 2, 4])
def test_post_finish_usage_confirms_the_last_count_even_if_unchanged(final):
    frames = _project(
        {"usage": {"prompt_tokens": 10, "completion_tokens": min(final, 2)}},
        _ANSWER,
        {"choices": [], "usage": {"completion_tokens": final}},
    )
    sample = frames[-2]["sonder_receipt"]["telemetry"]
    assert sample["output_tokens"] == final


def test_legacy_client_without_include_usage_keeps_original_frame_shape():
    legacy = _project({"prompt_progress": _PROGRESS}, _ANSWER, include_usage=False)
    assert not _samples(legacy)
    assert legacy[0]["choices"][0]["delta"]["content"] == "hi"


def test_client_disconnect_on_prompt_progress_cancels_before_first_text():
    class Gone(io.BytesIO):
        def write(self, data):
            assert b'"sonder_telemetry"' in data
            raise BrokenPipeError

    handler = _FakeHandler(wfile=Gone())
    handler._include_stream_usage = True
    with pytest.raises(Cancelled):
        _consume(handler, [{"prompt_progress": _PROGRESS}, _ANSWER])
    assert handler._early_stream.client_gone
    assert not handler._live_stream.generated
