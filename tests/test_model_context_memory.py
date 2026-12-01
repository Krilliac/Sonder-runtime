import pytest

from sonder_runtime.platform import declared_context, model_context_memory as mcm


@pytest.mark.parametrize("name, key", [
    ("X", "x:latest"),
    ("x:latest", "x:latest"),
    ("Qwen:7B", "qwen:7b"),
    ("host:5000/model", "host:5000/model:latest"),
    ("host:5000/model:tag", "host:5000/model:tag"),
    ("", ""),
    (None, ""),
])
def test_model_key(name, key):
    assert mcm.model_key(name) == key


def test_failure_replays_last_success_and_keeps_declared():
    memory = mcm.ModelContextMemory()
    assert memory.settle("x", 8192, 262144, "7B") == (262144, "7B")
    assert memory.settle("x:latest", False, None, None) == (262144, "7B")
    assert memory.declared_for("x") == 8192
    assert memory.replay("x", None, None) == (262144, "7B")


def test_success_without_declaration_clears_it_and_failure_without_history_is_empty():
    memory = mcm.ModelContextMemory()
    assert memory.settle("y", False, None, None) == (None, None)
    memory.settle("y", 4096, 8192, "1B")
    memory.settle("y", None, 8192, "1B")
    assert memory.declared_for("y") is None


def test_declared_from_show_tolerates_non_dict():
    assert declared_context.declared_from_show(None) is None
    assert declared_context.declared_from_show({"parameters": "num_ctx 4096"}) == 4096


def test_recency_set_add_moves_existing_member_to_end():
    cache = mcm.RecencySet(max_size=3)
    for name in ("a", "b", "c"):
        cache.add(name)
    cache.add("a")
    cache.add("d")
    assert cache == {"a", "c", "d"}


def test_recency_set_evicts_oldest_added_first():
    cache = mcm.RecencySet(max_size=2)
    cache.add("a")
    cache.add("b")
    cache.add("c")
    assert cache == {"b", "c"}
    cache.add("d")
    assert cache == {"c", "d"}


def test_recency_set_cap_floor_is_one():
    cache = mcm.RecencySet(max_size=0)
    cache.add("a")
    cache.add("b")
    assert cache == {"b"}


def test_recency_set_falls_back_to_pop_without_recency():
    cache = mcm.RecencySet(["x", "y", "z"], max_size=2)
    cache.add("w")
    # Only "w" has recency, so it is evicted first; the rest fall back to pop().
    assert len(cache) == 2
    assert "w" not in cache
    assert cache < {"x", "y", "z"}


def test_recency_set_discard_forgets_recency():
    cache = mcm.RecencySet(max_size=2)
    cache.add("a")
    cache.add("b")
    cache.discard("a")
    cache.add("c")
    cache.add("d")
    assert cache == {"c", "d"}


def test_recency_set_clear_and_update_behave_like_plain_set():
    cache = mcm.RecencySet(max_size=2)
    cache.add("a")
    cache.clear()
    assert cache == set()
    cache.update({"p", "q", "r"})
    assert cache == {"p", "q", "r"}
    cache.add("s")
    assert len(cache) == 2
    assert "s" not in cache  # only "s" had recency, so it goes first
    cache.clear()
    cache.add("t")
    cache.add("u")
    cache.add("v")
    assert cache == {"u", "v"}
