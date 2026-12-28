"""Deterministic unit tests for multi-agent shared-prefix coalescing and retention isolation."""
from __future__ import annotations

import threading
import time

import pytest

import server
from sonder_runtime.adapters.inference.sonder_inference_gateway import (
    SonderInferenceConfig,
    SonderInferenceGateway,
)
from sonder_runtime.application.context import (
    bind_operation_context,
    local_owner_context,
)
from sonder_runtime.application.ports.model_gateway import ModelRequest
from sonder_runtime.application.server_core import campaign_helpers
from sonder_runtime.domain.common.errors import InvalidInput
from sonder_runtime.domain.routing import prefix_locality


def test_plan_prefix_coalesced_batch_groups_interleaved_prefixes_and_restores_order() -> None:
    prefix_a = "Repository context Alpha:\n" + ("def alpha_helper(x): return x + 1\n" * 10)
    prefix_b = "Repository context Beta:\n" + ("def beta_helper(y): return y * 2\n" * 10)
    items = [
        prefix_locality.PrefixCoalescingItem(
            index=0, model="qwen-coder", system="Return Python only.", prompt=prefix_a + "\nVariant 1",
        ),
        prefix_locality.PrefixCoalescingItem(
            index=1, model="qwen-coder", system="Return Python only.", prompt=prefix_b + "\nVariant 1",
        ),
        prefix_locality.PrefixCoalescingItem(
            index=2, model="qwen-coder", system="Return Python only.", prompt=prefix_a + "\nVariant 2",
        ),
        prefix_locality.PrefixCoalescingItem(
            index=3, model="qwen-coder", system="Return Python only.", prompt=prefix_b + "\nVariant 2",
        ),
        prefix_locality.PrefixCoalescingItem(
            index=4, model="qwen-coder", system="Return Python only.", prompt=prefix_a + "\nVariant 3",
        ),
    ]

    plan = prefix_locality.plan_prefix_coalesced_batch(items, scope="owner-1")

    assert plan.scheduled_indices == (0, 2, 4, 1, 3)
    assert plan.prefix_group_count == 2
    assert plan.coalesced_group_count == 2
    assert plan.shared_prefix_chars >= (2 * len(prefix_a)) + len(prefix_b)
    key_a = plan.item_cache_keys[0]
    key_b = plan.item_cache_keys[1]
    assert key_a is not None and key_b is not None and key_a != key_b
    assert plan.item_cache_keys == (key_a, key_b, key_a, key_b, key_a)
    assert "Alpha" not in key_a and "Beta" not in key_b

    # Simulate responses produced in scheduled (prefix-contiguous) order and restore caller order.
    scheduled_outputs = [f"out-for-{idx}" for idx in plan.scheduled_indices]
    restored = plan.restore_input_order(scheduled_outputs)
    assert restored == [f"out-for-{i}" for i in range(len(items))]


def test_plan_prefix_coalesced_batch_isolates_no_cache_retain_requests() -> None:
    shared_sys = "System instructions: strict verification."
    shared_prompt_prefix = "Shared specification block:\n" + ("spec line\n" * 32)
    items = [
        prefix_locality.PrefixCoalescingItem(
            index=0,
            model="qwen-coder",
            system=shared_sys,
            prompt=shared_prompt_prefix + "\nCandidate A",
            no_cache_retain=True,
        ),
        prefix_locality.PrefixCoalescingItem(
            index=1,
            model="qwen-coder",
            system=shared_sys,
            prompt=shared_prompt_prefix + "\nCandidate B",
            no_cache_retain=False,
        ),
        prefix_locality.PrefixCoalescingItem(
            index=2,
            model="qwen-coder",
            system=shared_sys,
            prompt=shared_prompt_prefix + "\nCandidate C",
            no_cache_retain=True,
        ),
        prefix_locality.PrefixCoalescingItem(
            index=3,
            model="qwen-coder",
            system=shared_sys,
            prompt=shared_prompt_prefix + "\nCandidate D",
            no_cache_retain=False,
        ),
    ]

    plan = prefix_locality.plan_prefix_coalesced_batch(items, scope="owner-1")

    # Indices 0 and 2 (no_cache_retain) must never receive a cache key or coalesce with 1 and 3.
    assert plan.item_cache_keys[0] is None
    assert plan.item_cache_keys[2] is None
    assert plan.item_cache_keys[1] is not None
    assert plan.item_cache_keys[1] == plan.item_cache_keys[3]
    assert plan.coalesced_group_count == 1
    assert plan.prefix_group_count == 3
    # Indices 1 and 3 are scheduled contiguously rather than split by index 2.
    pos_1 = plan.scheduled_indices.index(1)
    pos_3 = plan.scheduled_indices.index(3)
    assert abs(pos_1 - pos_3) == 1


class _BatchFakeInference:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.posts: list[tuple[str, dict[str, object], dict[str, str]]] = []
        self.gets: list[str] = []

    def get(self, url: str, _headers: dict[str, str], _timeout: float) -> tuple[int, bytes]:
        import json as _json

        with self.lock:
            self.gets.append(url)
        if url.endswith("/v1/models"):
            return 404, _json.dumps({"error": {"code": "not_found", "message": "no"}}).encode()
        doc = {
            "status": "ready",
            "api_version": 1,
            "version": "0.1.0",
            "commit": "6b474d6",
            "abi_version": 1,
            "instance_id": "tel-1",
            "node_id": "host",
            "uptime_s": 3,
            "synthetic": False,
            "auth_required": False,
            "backends": [{"name": "mock", "available": True, "capabilities": ["chat", "fim"]}],
            "models": [
                {"id": "qwen-coder", "backend": "mock", "default": True, "capabilities": ["chat", "fim"]}
            ],
            "sonder": {"features": ["fim"]},
            "telemetry": {
                "level": "standard",
                "subscribers": 0,
                "retained": 0,
                "capacity": 8192,
                "emitted": 0,
                "dropped": 0,
            },
        }
        return 200, _json.dumps(doc).encode()

    def post(
        self, url: str, payload: dict[str, object], headers: dict[str, str], _timeout: float,
    ) -> dict[str, object]:
        # Tiny deterministic yield so worker window admission order is observable.
        time.sleep(0.01)
        with self.lock:
            self.posts.append((url, dict(payload), dict(headers)))
        if url.endswith("/infill"):
            return {
                "model": payload.get("model", "qwen-coder"),
                "content": "filled()",
                "stop_type": "eos",
                "tokens_evaluated": 32,
                "tokens_predicted": 4,
            }
        messages = payload.get("messages")
        assert isinstance(messages, list) and messages
        user_msg = messages[-1]
        assert isinstance(user_msg, dict)
        prompt_text = str(user_msg.get("content", ""))
        tag = prompt_text.splitlines()[-1]
        return {
            "id": "chatcmpl-batch",
            "object": "chat.completion",
            "model": payload.get("model", "qwen-coder"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": f"reply:{tag}"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 96,
                "completion_tokens": 8,
                "total_tokens": 104,
                "prompt_tokens_details": {"cached_tokens": 64},
            },
        }


def test_sonder_inference_gateway_generate_batch_coalesces_prefixes_and_preserves_order() -> None:
    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(model="qwen-coder", max_inflight=4),
        transport=fake.post,
        get_transport=fake.get,
    )
    prefix_a = "MODULE ALPHA SHARED CONTEXT:\n" + ("alpha_line = 1\n" * 24)
    prefix_b = "MODULE BETA SHARED CONTEXT:\n" + ("beta_line = 2\n" * 24)
    requests = [
        ModelRequest(prompt=f"{prefix_a}\nitem-0", tier="code", system="Code assistant."),
        ModelRequest(prompt=f"{prefix_b}\nitem-1", tier="code", system="Code assistant."),
        ModelRequest(prompt=f"{prefix_a}\nitem-2", tier="code", system="Code assistant."),
        ModelRequest(prompt=f"{prefix_b}\nitem-3", tier="code", system="Code assistant."),
    ]
    ctx = local_owner_context(correlation_id="batch-coalesce-test")

    # With max_workers=1, transport call order equals exact scheduled admission order.
    outcomes = gateway.generate_batch(requests, ctx, max_workers=1)

    assert [o.response.text for o in outcomes if o.response is not None] == [
        "reply:item-0",
        "reply:item-1",
        "reply:item-2",
        "reply:item-3",
    ]
    dispatched_tags = [
        str(body["messages"][-1]["content"]).splitlines()[-1]  # type: ignore[index]
        for _url, body, _hdrs in fake.posts
    ]
    assert dispatched_tags == ["item-0", "item-2", "item-1", "item-3"]
    dispatched_keys = [body.get("prompt_cache_key") for _url, body, _hdrs in fake.posts]
    assert dispatched_keys[0] is not None and dispatched_keys[0] == dispatched_keys[1]
    assert dispatched_keys[2] is not None and dispatched_keys[2] == dispatched_keys[3]
    assert dispatched_keys[0] != dispatched_keys[2]
    diag = gateway.last_batch_coalescing
    assert diag is not None
    assert diag["prefix_group_count"] == 2
    assert diag["coalesced_group_count"] == 2
    assert int(diag["shared_prefix_chars"]) >= len(prefix_a) + len(prefix_b)


def test_sonder_inference_gateway_no_cache_retain_enforces_privacy_and_skips_locality() -> None:
    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(model="qwen-coder", max_inflight=4),
        transport=fake.post,
        get_transport=fake.get,
        env={"SONDER_INFERENCE_ALLOW_TEXT_CAPTURE": "1"},
    )
    ambient = local_owner_context(
        correlation_id="outer", source="repl", session_id="session-must-not-leak",
    )
    shared_prefix = "PRIVATE EPHEMERAL SECRET CONTEXT:\n" + ("ephemeral = True\n" * 24)
    with bind_operation_context(ambient):
        resp = gateway.generate(
            ModelRequest(
                prompt=f"{shared_prefix}\nprivate-0",
                tier="code",
                system="Private system",
                options={
                    "no_cache_retain": True,
                    "prompt_cache_key": "explicit-key-must-be-suppressed",
                },
            ),
            local_owner_context(correlation_id="turn-0", source="repl"),
        )
        assert resp.text == "reply:private-0"

        fim_resp = gateway.generate(
            ModelRequest(
                prompt="",
                tier="code",
                options={
                    "input_prefix": "def f():\n    return ",
                    "input_suffix": "\n",
                    "no_cache_retain": True,
                },
            ),
            local_owner_context(correlation_id="turn-1", source="repl"),
        )
        assert fim_resp.text == "filled()"

    chat_url, chat_body, chat_headers = fake.posts[0]
    assert chat_url.endswith("/v1/chat/completions")
    assert "prompt_cache_key" not in chat_body
    assert "no_cache_retain" not in chat_body
    assert chat_headers.get("X-Sonder-No-Capture") == "1"

    fim_url, fim_body, fim_headers = fake.posts[1]
    assert fim_url.endswith("/v1/infill")
    assert fim_body.get("cache_prompt") is False
    assert fim_headers.get("X-Sonder-No-Capture") == "1"
    assert len(gateway._locality_table) == 0

    with pytest.raises(InvalidInput, match="no_cache_retain"):
        gateway.generate(
            ModelRequest(prompt="hi", tier="code", options={"no_cache_retain": "yes"}),
            local_owner_context(correlation_id="bad-opt"),
        )


def test_parallel_generate_run_languages_schedules_shared_prefixes_contiguously(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatched_order: list[tuple[str, str]] = []

    def fake_make_generate(model: str, system: str, *_args: object, **_kwargs: object):
        def _gen(prompt_text: str) -> str:
            dispatched_order.append((system, prompt_text))
            lang = "python" if "python" in system else "javascript"
            tag = prompt_text.splitlines()[-1]
            return f"```{lang}\n// {tag}\n```"

        _gen.last_usage = {}  # type: ignore[attr-defined]
        _gen.last_response_meta = {}  # type: ignore[attr-defined]
        _gen.num_predict_override = None  # type: ignore[attr-defined]
        return _gen

    monkeypatch.setattr(server, "_refresh_live_cloud_tiers", lambda: None)
    monkeypatch.setattr(server, "_bridge_provider_for_tier", lambda *_a, **_k: "sonder_inference")
    monkeypatch.setitem(server.TIERS, "code", "qwen-coder")
    monkeypatch.setattr(server, "_make_generate", fake_make_generate)
    monkeypatch.setattr(
        server.grounding,
        "run_language_code",
        lambda code, **_kw: (True, f"ran:{code.strip()}"),
    )

    shared_task = "Implement a deterministic ring buffer with full boundary checks.\n" * 6
    report = server.parallel_generate_run_languages(
        shared_task,
        languages="python,javascript,python,javascript",
        variants_per_language=1,
        max_workers=1,
    )

    # Dispatched contiguously by shared (system, prompt) language prefix: python, python, js, js.
    dispatched_langs = ["python" if "python" in sys_text else "javascript" for sys_text, _ in dispatched_order]
    assert dispatched_langs == ["python", "python", "javascript", "javascript"]

    # Caller output order in the report remains exact input job order: py, js, py, js.
    status_lines = [line for line in report.splitlines() if line.startswith("[PASS] ")]
    assert [line.split()[-1] for line in status_lines] == [
        "[python]",
        "[javascript]",
        "[python]",
        "[javascript]",
    ]

    plan = campaign_helpers.plan_parallel_language_candidates(
        shared_task,
        [("python", 1), ("javascript", 1), ("python", 2), ("javascript", 2)],
        model="qwen-coder",
    )
    assert plan.prefix_group_count == 2
    assert plan.shared_prefix_chars > len(shared_task)


def test_mixed_models_and_no_cache_retain_never_cross_pollinate_under_concurrency() -> None:
    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(
            model="qwen-coder",
            tier_models={"code": "qwen-coder", "fast": "qwen-coder"},
            max_inflight=4,
        ),
        transport=fake.post,
        get_transport=fake.get,
    )
    shared_ctx = "SHARED MULTI-AGENT ARCHITECTURE SPEC:\n" + ("invariant_check = True\n" * 20)
    other_ctx = "UNRELATED SUBSYSTEM CONTEXT:\n" + ("other_module = False\n" * 20)
    requests = [
        ModelRequest(
            prompt=f"{shared_ctx}\nreq-0",
            tier="code",
            system="Reviewer",
            options={"no_cache_retain": True},
        ),
        ModelRequest(prompt=f"{other_ctx}\nreq-1", tier="code", system="Reviewer"),
        ModelRequest(prompt=f"{shared_ctx}\nreq-2", tier="code", system="Reviewer"),
        ModelRequest(
            prompt=f"{shared_ctx}\nreq-3",
            tier="code",
            system="Reviewer",
            options={"model": "other-local-model"},
        ),
        ModelRequest(prompt=f"{other_ctx}\nreq-4", tier="code", system="Reviewer"),
        ModelRequest(prompt=f"{shared_ctx}\nreq-5", tier="code", system="Reviewer"),
    ]

    # Exercise concurrent worker window (max_workers=2) and verify exact index preservation.
    outcomes = gateway.generate_batch(
        requests,
        local_owner_context(correlation_id="mixed-batch"),
        max_workers=2,
    )
    # req-3 requested unadvertised model "other-local-model" or succeeded with mock; inspect req 0,1,2,4,5.
    assert [outcomes[i].response.text for i in (0, 1, 2, 4, 5) if outcomes[i].response] == [
        "reply:req-0",
        "reply:req-1",
        "reply:req-2",
        "reply:req-4",
        "reply:req-5",
    ]
    by_tag = {
        str(body["messages"][-1]["content"]).splitlines()[-1]: (body, hdrs)  # type: ignore[index]
        for _url, body, hdrs in fake.posts
    }
    # req-0 had no_cache_retain=True: must have NO prompt_cache_key despite identical text to req-2 & req-5.
    assert "prompt_cache_key" not in by_tag["req-0"][0]
    assert by_tag["req-0"][1].get("X-Sonder-No-Capture") == "1"
    # req-2 and req-5 share (qwen-coder, shared_ctx) and receive the same cache key.
    assert by_tag["req-2"][0].get("prompt_cache_key") is not None
    assert by_tag["req-2"][0].get("prompt_cache_key") == by_tag["req-5"][0].get("prompt_cache_key")
    # req-1 and req-4 share (qwen-coder, other_ctx) and receive a distinct cache key.
    assert by_tag["req-1"][0].get("prompt_cache_key") is not None
    assert by_tag["req-1"][0].get("prompt_cache_key") == by_tag["req-4"][0].get("prompt_cache_key")
    assert by_tag["req-1"][0].get("prompt_cache_key") != by_tag["req-2"][0].get("prompt_cache_key")
    # req-3 targeted a different model ("other-local-model") so it could not coalesce with req-2/req-5.
    if "req-3" in by_tag:
        assert by_tag["req-3"][0].get("prompt_cache_key") != by_tag["req-2"][0].get("prompt_cache_key")


def test_plan_prefix_coalesced_batch_coalesces_explicit_cache_keys_across_short_separated_prefixes() -> None:
    # Regression for #40 Finding 2: items sharing a non-empty explicit_cache_key must
    # coalesce contiguously even when their raw prefixes are < min_group_prefix_chars
    # and lexicographically separated by an unrelated unkeyed item.
    plan = prefix_locality.plan_prefix_coalesced_batch(
        [
            prefix_locality.PrefixCoalescingItem(
                index=0, model="m", system="A_short", prompt="p0", explicit_cache_key="shared-key",
            ),
            prefix_locality.PrefixCoalescingItem(
                index=1, model="m", system="B_middle", prompt="p1", explicit_cache_key="",
            ),
            prefix_locality.PrefixCoalescingItem(
                index=2, model="m", system="C_short", prompt="p2", explicit_cache_key="shared-key",
            ),
        ]
    )
    assert plan.scheduled_indices == (0, 2, 1)
    assert plan.prefix_group_count == 2
    assert plan.coalesced_group_count == 1
    assert plan.item_cache_keys == ("shared-key", None, "shared-key")

    # An unkeyed item sharing >= min_group_prefix_chars with a keyed item joins that keyed group,
    # while distinct explicit keys stay separate.
    long_a = "A_LONG_SHARED_PREFIX:\n" + ("line_a = 1\n" * 20)
    plan_mixed = prefix_locality.plan_prefix_coalesced_batch(
        [
            prefix_locality.PrefixCoalescingItem(
                index=0, model="m", system="S", prompt=long_a + "v0", explicit_cache_key="key-alpha",
            ),
            prefix_locality.PrefixCoalescingItem(
                index=1, model="m", system="S", prompt="other", explicit_cache_key="key-beta",
            ),
            prefix_locality.PrefixCoalescingItem(
                index=2, model="m", system="S", prompt=long_a + "v2", explicit_cache_key="",
            ),
            prefix_locality.PrefixCoalescingItem(
                index=3, model="m", system="S", prompt="short-b", explicit_cache_key="key-beta",
            ),
        ]
    )
    assert plan_mixed.scheduled_indices == (0, 2, 1, 3)
    assert plan_mixed.prefix_group_count == 2
    assert plan_mixed.coalesced_group_count == 2
    assert plan_mixed.item_cache_keys == ("key-alpha", "key-beta", "key-alpha", "key-beta")

    # _UNSET sentinel preserves None elements in O(N) without falling back.
    nullable_outputs: list[str | None] = [None, "ok-2", "ok-1", None]
    assert plan_mixed.restore_input_order(nullable_outputs) == [None, "ok-1", "ok-2", None]


@pytest.mark.parametrize("bad_workers", [0, 9, True, 1.5, "2", None])
def test_sonder_inference_gateway_generate_batch_invalid_worker_limit_sends_nothing(
    bad_workers: object,
) -> None:
    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(model="qwen-coder"),
        transport=fake.post,
        get_transport=fake.get,
    )
    with pytest.raises(InvalidInput):
        gateway.generate_batch(
            [ModelRequest("valid", "code")],
            local_owner_context(correlation_id="bad-workers"),
            max_workers=bad_workers,  # type: ignore[arg-type]
        )
    assert fake.posts == []


def test_sonder_inference_gateway_generate_batch_prevalidates_entire_batch_before_any_send() -> None:
    from collections.abc import Sequence as _AbcSequence

    class _LyingSeq(_AbcSequence):  # type: ignore[type-arg]
        def __init__(self) -> None:
            self.iter_calls = 0

        def __len__(self) -> int:
            return 2

        def __getitem__(self, index: int) -> ModelRequest:  # type: ignore[override]
            return ModelRequest(f"item-{index}", "code")

        def __iter__(self):
            self.iter_calls += 1
            for idx in range(70):
                yield ModelRequest(f"item-{idx}", "code")

    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(model="qwen-coder"),
        transport=fake.post,
        get_transport=fake.get,
    )
    ctx = local_owner_context(correlation_id="batch-prevalidate")

    # Empty batch succeeds with () and sends zero requests.
    assert gateway.generate_batch((), ctx) == ()
    assert fake.posts == []

    lying = _LyingSeq()
    with pytest.raises(InvalidInput, match="exceeds 64"):
        gateway.generate_batch(lying, ctx, max_workers=1)
    assert lying.iter_calls == 1
    assert fake.posts == []

    invalid_batches: list[object] = [
        "text",
        b"bytes",
        iter([ModelRequest("valid", "code")]),
        [ModelRequest("x", "code")] * 65,
        [ModelRequest("valid", "code"), object()],
        [ModelRequest("valid", "code"), ModelRequest("", "code")],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", stream=True)],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options="bad")],  # type: ignore[arg-type]
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"num_predict": "bad"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"temperature": float("nan")})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"tools": "not-a-list"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"think": "yes"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"reasoning_effort": "bogus"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"response_format": "bad"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"logprobs": "bad"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"no_cache_retain": "yes"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"prompt_cache_key": ""})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"images": "not-a-list"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", options={"model": "bad model whitespace"})],
        [ModelRequest("valid", "code"), ModelRequest("x", "code", history=123)],  # type: ignore[arg-type]
        [ModelRequest("valid", "code"), ModelRequest("x", "code", history="bad-str-history")],  # type: ignore[arg-type]
        [
            ModelRequest("valid", "code"),
            ModelRequest(
                "",
                "code",
                system="forbidden-with-fim",
                options={"input_prefix": "def f():\n    return ", "input_suffix": "\n"},
            ),
        ],
        [
            ModelRequest("valid", "code"),
            ModelRequest(
                "",
                "code",
                options={"input_prefix": "bad\x00nul", "input_suffix": "\n"},
            ),
        ],
        [
            ModelRequest("valid", "code"),
            ModelRequest(
                "",
                "code",
                options={"input_prefix": "def f():", "input_extra": "not-a-list"},
            ),
        ],
    ]
    for bad_batch in invalid_batches:
        with pytest.raises(InvalidInput):
            gateway.generate_batch(bad_batch, ctx, max_workers=1)  # type: ignore[arg-type]
        assert fake.posts == [], f"expected zero posts for malformed batch {bad_batch!r}"


def test_sonder_inference_gateway_generate_batch_accepts_valid_fim_with_input_extra() -> None:
    fake = _BatchFakeInference()
    gateway = SonderInferenceGateway(
        SonderInferenceConfig(model="qwen-coder", max_inflight=4),
        transport=fake.post,
        get_transport=fake.get,
    )
    shared_fim_prefix = "# Shared module header\n" + ("CONST_VAL = 42\n" * 20)
    fim_requests = [
        ModelRequest(
            prompt="",
            tier="code",
            options={
                "input_prefix": shared_fim_prefix + "def f():\n    return ",
                "input_suffix": "\n",
                "input_extra": [{"filename": "a.py", "text": "x = 1\n"}],
            },
        ),
        ModelRequest(
            prompt="",
            tier="code",
            options={
                "input_prefix": shared_fim_prefix + "def g():\n    return ",
                "input_suffix": "\n",
                "input_extra": [{"filename": "a.py", "text": "x = 1\n"}],
            },
        ),
    ]

    outcomes = gateway.generate_batch(
        fim_requests,
        local_owner_context(correlation_id="fim-extra-batch"),
        max_workers=2,
    )

    assert [o.response.text for o in outcomes if o.response is not None] == [
        "filled()",
        "filled()",
    ]
    assert len(fake.posts) == 2
    for url, body, _hdrs in fake.posts:
        assert url.endswith("/v1/infill")
        assert body["input_extra"] == [{"filename": "a.py", "text": "x = 1\n"}]

