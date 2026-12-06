"""Unit tests for SSE chat.completion chunk aggregation in ``sse_stream``."""
from __future__ import annotations

import io
import json

import pytest

from sonder_runtime.adapters.inference import sse_stream
from sonder_runtime.application.chat import stream_sink

pytestmark = pytest.mark.unit


def _sse_stream(frames: list[str]) -> io.BytesIO:
    return io.BytesIO("".join(f"data: {frame}\n\n" for frame in frames).encode("utf-8"))


def test_consume_event_stream_assembles_fragmented_function_names_and_parallel_calls() -> None:
    tool_deltas: list[dict] = []
    live = stream_sink.LiveTurnStream(
        lambda _text: True,
        write_tool_call=lambda delta: (tool_deltas.append(delta), True)[1],
    )
    frames = [
        json.dumps({
            "id": "chatcmpl-frag-1",
            "object": "chat.completion.chunk",
            "model": "qwen3:8b",
            "choices": [{
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_0",
                        "type": "function",
                        "function": {"name": "search", "arguments": ""},
                    }],
                },
                "finish_reason": None,
            }],
        }),
        json.dumps({
            "id": "chatcmpl-frag-1",
            "object": "chat.completion.chunk",
            "model": "qwen3:8b",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"name": "_catalog", "arguments": '{"query":'},
                        },
                        {
                            "index": 1,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "file_", "arguments": ""},
                        },
                    ],
                },
                "finish_reason": None,
            }],
        }),
        json.dumps({
            "id": "chatcmpl-frag-1",
            "object": "chat.completion.chunk",
            "model": "qwen3:8b",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"name": "_tools", "arguments": '"git"}'},
                        },
                        {
                            "index": 1,
                            "function": {"name": "read", "arguments": '{"path":"README.md"}'},
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }],
        }),
        "[DONE]",
    ]

    doc = sse_stream.consume_event_stream(
        _sse_stream(frames), live, limit=1 << 20, error_fields=lambda _d: ("", ""),
    )
    tool_calls = doc["choices"][0]["message"]["tool_calls"]
    assert len(tool_calls) == 2
    assert tool_calls[0] == {
        "id": "call_0",
        "type": "function",
        "function": {"name": "search_catalog_tools", "arguments": '{"query":"git"}'},
    }
    assert tool_calls[1] == {
        "id": "call_1",
        "type": "function",
        "function": {"name": "file_read", "arguments": '{"path":"README.md"}'},
    }
    assert len(tool_deltas) == 5


def test_consume_event_stream_ignores_repeated_identical_full_function_name() -> None:
    frames = [
        json.dumps({
            "id": "chatcmpl-rep-1",
            "object": "chat.completion.chunk",
            "model": "qwen3:8b",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_r0",
                        "type": "function",
                        "function": {"name": "file_read", "arguments": '{"path":'},
                    }],
                },
                "finish_reason": None,
            }],
        }),
        json.dumps({
            "id": "chatcmpl-rep-1",
            "object": "chat.completion.chunk",
            "model": "qwen3:8b",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_r0",
                        "type": "function",
                        "function": {"name": "file_read", "arguments": '"a.py"}'},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }),
        "[DONE]",
    ]
    doc = sse_stream.consume_event_stream(
        _sse_stream(frames), None, limit=1 << 20, error_fields=lambda _d: ("", ""),
    )
    tool_calls = doc["choices"][0]["message"]["tool_calls"]
    assert tool_calls == [{
        "id": "call_r0",
        "type": "function",
        "function": {"name": "file_read", "arguments": '{"path":"a.py"}'},
    }]
