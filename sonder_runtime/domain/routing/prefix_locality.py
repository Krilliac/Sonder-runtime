"""Pure bounded prefix-locality tracking and completion-cost endpoint scoring.

Shared by endpoint selectors (``SonderInferenceGateway`` and
``OllamaWorkerPool``) so locality accounting and queue/prefill/decode tradeoffs
stay consistent without unbounded state growth or layer-boundary leaks.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TypeVar, cast

DEFAULT_MAX_LOCALITY_ENTRIES = 512
DEFAULT_LOCALITY_TTL_SECONDS = 900.0
DEFAULT_LOCALITY_HALF_LIFE_SECONDS = 120.0
_DEFAULT_INFERRED_CONFIDENCE = 0.35
_FIRST_WRITE_CONFIDENCE = 0.45
_MISS_DECAY_FACTOR = 0.35


@dataclass(frozen=True)
class PrefixLocalityKey:
    """Canonical key ensuring model or adapter/preprocessing mismatch never hits."""

    endpoint: str
    model_identity: str
    adapter_key: str = ""
    prefix_key: str = ""

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (
            self.endpoint,
            self.model_identity,
            self.adapter_key,
            self.prefix_key,
        )


@dataclass(frozen=True)
class LocalityMatch:
    """Decayed cache-overlap estimate for one candidate endpoint."""

    effective_cached_tokens: float
    hit_ratio: float
    confidence: float
    decay: float
    measured: bool
    age_seconds: float
    estimated_restore_ms: float


@dataclass(frozen=True)
class CandidateCompletionEstimate:
    """Predicted request completion latency decomposition for one endpoint."""

    endpoint: str
    total_cost_ms: float
    projected_queue_delay_ms: float
    uncached_prompt_work_ms: float
    expected_decode_work_ms: float
    restore_cost_ms: float
    locality_bonus_ms: float
    effective_cached_tokens: float
    warm_hit: bool


@dataclass
class _LocalityEntry:
    warm_tokens: float
    last_prompt_tokens: int
    confidence: float
    measured: bool
    last_observed_at: float
    hits: int = 0
    observations: int = 0
    consecutive_misses: int = 0


def digest_key_parts(namespace: str, parts: object) -> str:
    """Return a short deterministic SHA-256 tag without leaking prompt text."""
    encoded = json.dumps(
        parts,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:24]
    return f"{namespace}:{digest}"


class PrefixLocalityTable:
    """Thread-safe, LRU-bounded per-endpoint prefix locality observation table."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_LOCALITY_ENTRIES,
        ttl_seconds: float = DEFAULT_LOCALITY_TTL_SECONDS,
        half_life_seconds: float = DEFAULT_LOCALITY_HALF_LIFE_SECONDS,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        ttl = float(ttl_seconds)
        half_life = float(half_life_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be positive and finite")
        if not math.isfinite(half_life) or half_life < 0:
            raise ValueError("half_life_seconds must be non-negative and finite")
        self._max_entries = max_entries
        self._ttl_seconds = ttl
        self._half_life_seconds = half_life
        self._lock = threading.RLock()
        self._entries: OrderedDict[tuple[str, str, str, str], _LocalityEntry] = OrderedDict()
        # Bounded per-(endpoint, prefix_key) compatibility tracker so lookups on
        # a mismatched model/adapter can record incompatible_skips without scanning.
        self._recent_compat: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()
        self._observations = 0
        self._lookups = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._incompatible_skips = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _decay_at(self, age_seconds: float) -> float:
        if age_seconds >= self._ttl_seconds:
            return 0.0
        if self._half_life_seconds == 0:
            return 1.0
        return float(0.5 ** (age_seconds / self._half_life_seconds))

    def observe(
        self,
        *,
        endpoint: str,
        model_identity: str,
        adapter_key: str,
        prefix_key: str,
        now: float,
        prompt_tokens: int | None = None,
        cached_tokens: int | None = None,
        estimated_prompt_tokens: int | None = None,
    ) -> None:
        """Record one completed call's prefix-locality observation."""
        clean_ep = str(endpoint or "").strip()
        clean_model = str(model_identity or "").strip()
        clean_prefix = str(prefix_key or "").strip()
        clean_adapter = str(adapter_key or "").strip()
        if not clean_ep or not clean_model or not clean_prefix:
            return
        if not math.isfinite(now):
            return
        key = (clean_ep, clean_model, clean_adapter, clean_prefix)
        valid_prompt = (
            prompt_tokens
            if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool) and prompt_tokens >= 0
            else None
        )
        valid_cached = (
            cached_tokens
            if isinstance(cached_tokens, int) and not isinstance(cached_tokens, bool) and cached_tokens >= 0
            else None
        )
        valid_est = (
            estimated_prompt_tokens
            if isinstance(estimated_prompt_tokens, int)
            and not isinstance(estimated_prompt_tokens, bool)
            and estimated_prompt_tokens >= 0
            else 0
        )
        observed_prompt = valid_prompt if valid_prompt is not None else valid_est

        with self._lock:
            self._observations += 1
            compat_key = (clean_ep, clean_prefix)
            self._recent_compat[compat_key] = (clean_model, clean_adapter)
            self._recent_compat.move_to_end(compat_key)
            while len(self._recent_compat) > self._max_entries:
                self._recent_compat.popitem(last=False)

            existing = self._entries.get(key)
            if valid_cached is not None and valid_cached > 0:
                new_warm = float(valid_cached)
                if existing is not None:
                    age = max(0.0, now - existing.last_observed_at)
                    decayed_prev = existing.warm_tokens * self._decay_at(age)
                    blended = 0.65 * new_warm + 0.35 * max(decayed_prev, 0.0)
                    existing.warm_tokens = max(new_warm if decayed_prev == 0 else blended, 1.0)
                    existing.last_prompt_tokens = max(observed_prompt, valid_cached)
                    existing.confidence = 1.0
                    existing.measured = True
                    existing.last_observed_at = now
                    existing.hits += 1
                    existing.observations += 1
                    existing.consecutive_misses = 0
                    self._entries.move_to_end(key)
                    return
                entry = _LocalityEntry(
                    warm_tokens=new_warm,
                    last_prompt_tokens=max(observed_prompt, valid_cached),
                    confidence=1.0,
                    measured=True,
                    last_observed_at=now,
                    hits=1,
                    observations=1,
                    consecutive_misses=0,
                )
            elif valid_cached == 0:
                if existing is not None and existing.observations >= 1:
                    existing.consecutive_misses += 1
                    if existing.consecutive_misses >= 2:
                        self._entries.pop(key, None)
                        return
                    existing.confidence *= _MISS_DECAY_FACTOR
                    existing.last_observed_at = now
                    existing.observations += 1
                    if observed_prompt > 0:
                        existing.last_prompt_tokens = observed_prompt
                    self._entries.move_to_end(key)
                    return
                if observed_prompt <= 0:
                    return
                entry = _LocalityEntry(
                    warm_tokens=float(observed_prompt),
                    last_prompt_tokens=observed_prompt,
                    confidence=_FIRST_WRITE_CONFIDENCE,
                    measured=False,
                    last_observed_at=now,
                    hits=0,
                    observations=1,
                    consecutive_misses=0,
                )
            else:
                if observed_prompt <= 0:
                    return
                if existing is not None:
                    existing.warm_tokens = max(existing.warm_tokens, float(observed_prompt))
                    existing.last_prompt_tokens = observed_prompt
                    existing.last_observed_at = now
                    existing.observations += 1
                    if not existing.measured:
                        existing.confidence = min(0.5, max(existing.confidence, _DEFAULT_INFERRED_CONFIDENCE))
                    self._entries.move_to_end(key)
                    return
                entry = _LocalityEntry(
                    warm_tokens=float(observed_prompt),
                    last_prompt_tokens=observed_prompt,
                    confidence=_DEFAULT_INFERRED_CONFIDENCE,
                    measured=False,
                    last_observed_at=now,
                    hits=0,
                    observations=1,
                    consecutive_misses=0,
                )

            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1

    def lookup(
        self,
        *,
        endpoint: str,
        model_identity: str,
        adapter_key: str,
        prefix_key: str,
        now: float,
        estimated_prompt_tokens: int = 0,
        restore_ms_per_token: float = 0.0,
        restore_penalty_ms: float = 0.0,
    ) -> LocalityMatch:
        """Look up decayed warm-cache overlap for the exact compatibility key."""
        clean_ep = str(endpoint or "").strip()
        clean_model = str(model_identity or "").strip()
        clean_prefix = str(prefix_key or "").strip()
        clean_adapter = str(adapter_key or "").strip()
        if not clean_ep or not clean_model or not clean_prefix or not math.isfinite(now):
            return LocalityMatch(0.0, 0.0, 0.0, 0.0, False, 0.0, 0.0)

        key = (clean_ep, clean_model, clean_adapter, clean_prefix)
        with self._lock:
            self._lookups += 1
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                compat = self._recent_compat.get((clean_ep, clean_prefix))
                if compat is not None and compat != (clean_model, clean_adapter):
                    self._incompatible_skips += 1
                return LocalityMatch(0.0, 0.0, 0.0, 0.0, False, 0.0, 0.0)

            age = max(0.0, now - entry.last_observed_at)
            decay = self._decay_at(age)
            if decay <= 0.0 or entry.confidence <= 0.0 or entry.warm_tokens <= 0.0:
                self._entries.pop(key, None)
                self._misses += 1
                return LocalityMatch(0.0, 0.0, 0.0, 0.0, False, age, 0.0)

            self._entries.move_to_end(key)
            compat_key = (clean_ep, clean_prefix)
            if compat_key in self._recent_compat:
                self._recent_compat.move_to_end(compat_key)
            self._hits += 1
            cap = float(estimated_prompt_tokens) if estimated_prompt_tokens > 0 else entry.warm_tokens
            effective = min(cap, entry.warm_tokens) * entry.confidence * decay
            denom = cap if cap > 0 else max(entry.warm_tokens, 1.0)
            hit_ratio = min(1.0, effective / denom)
            restore_cost = (
                max(0.0, float(restore_penalty_ms)) + effective * max(0.0, float(restore_ms_per_token))
                if effective > 0.0
                else 0.0
            )
            return LocalityMatch(
                effective_cached_tokens=effective,
                hit_ratio=hit_ratio,
                confidence=entry.confidence,
                decay=decay,
                measured=entry.measured,
                age_seconds=age,
                estimated_restore_ms=restore_cost,
            )

    def summary(self) -> dict[str, int]:
        """Bounded integer counters for observability (no prompts or URLs)."""
        with self._lock:
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
                "observations": self._observations,
                "lookups": self._lookups,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "incompatible_skips": self._incompatible_skips,
            }


def score_endpoint_completion(
    *,
    endpoint: str,
    inflight: int,
    max_inflight: int,
    decode_ms_per_token: float,
    prompt_ms_per_token: float,
    estimated_prompt_tokens: int,
    expected_decode_tokens: int,
    match: LocalityMatch,
    observed_request_ms: float | None = None,
) -> CandidateCompletionEstimate:
    """Estimate completion cost combining queue delay, uncached prefill, decode, and restore."""
    safe_inflight = max(0, int(inflight))
    safe_max = max(1, int(max_inflight))
    decode_rate = max(0.01, float(decode_ms_per_token))
    prompt_rate = max(0.01, float(prompt_ms_per_token))
    prompt_tokens = max(0, int(estimated_prompt_tokens))
    decode_tokens = max(1, int(expected_decode_tokens))

    decode_contention = 1.0 + 0.25 * (safe_inflight / safe_max)
    expected_decode_ms = decode_tokens * decode_rate * decode_contention
    cold_prompt_ms = prompt_tokens * prompt_rate
    active_work_ms = (
        max(1.0, float(observed_request_ms))
        if observed_request_ms is not None and math.isfinite(observed_request_ms) and observed_request_ms > 0
        else max(1.0, decode_tokens * decode_rate + cold_prompt_ms * 0.5)
    )
    projected_queue_ms = (
        (safe_inflight / safe_max) * safe_inflight * active_work_ms
        if safe_inflight > 0
        else 0.0
    )

    capped_cached = min(float(prompt_tokens), max(0.0, match.effective_cached_tokens)) if prompt_tokens > 0 else 0.0
    gross_saving_ms = capped_cached * prompt_rate
    restore_ms = max(0.0, match.estimated_restore_ms)
    net_saving_ms = gross_saving_ms - restore_ms

    if capped_cached > 0.0 and net_saving_ms > 0.0:
        uncached_prompt_ms = max(0.0, float(prompt_tokens) - capped_cached) * prompt_rate
        used_restore_ms = restore_ms
        bonus_ms = net_saving_ms
        used_cached = capped_cached
        warm_hit = True
    else:
        uncached_prompt_ms = cold_prompt_ms
        used_restore_ms = 0.0
        bonus_ms = 0.0
        used_cached = 0.0
        warm_hit = False

    total_ms = projected_queue_ms + uncached_prompt_ms + expected_decode_ms + used_restore_ms
    return CandidateCompletionEstimate(
        endpoint=endpoint,
        total_cost_ms=round(total_ms, 3),
        projected_queue_delay_ms=round(projected_queue_ms, 3),
        uncached_prompt_work_ms=round(uncached_prompt_ms, 3),
        expected_decode_work_ms=round(expected_decode_ms, 3),
        restore_cost_ms=round(used_restore_ms, 3),
        locality_bonus_ms=round(bonus_ms, 3),
        effective_cached_tokens=round(used_cached, 2),
        warm_hit=warm_hit,
    )


MIN_SHARED_PREFIX_TOKENS = 64
CHARS_PER_TOKEN_ESTIMATE = 4
MIN_SHARED_PREFIX_CHARS = MIN_SHARED_PREFIX_TOKENS * CHARS_PER_TOKEN_ESTIMATE
DEFAULT_GROUP_MIN_PREFIX_CHARS = 128

_ResultT = TypeVar("_ResultT")
_UNSET: Any = object()


@dataclass(frozen=True)
class PrefixCoalescingItem:
    """One generation request descriptor for deterministic shared-prefix batch planning."""

    index: int
    model: str = ""
    system: str = ""
    prompt: str = ""
    history_prefix: str = ""
    no_cache_retain: bool = False
    explicit_cache_key: str = ""


@dataclass(frozen=True)
class PrefixCoalescingGroup:
    """Contiguous scheduled slice of requests sharing a common prefix."""

    group_id: int
    model: str
    indices: tuple[int, ...]
    common_prefix_chars: int
    shared_prefix_chars: int
    cache_key: str | None
    no_cache_retain: bool


@dataclass(frozen=True)
class PrefixCoalescingPlan:
    """Deterministic prefix-contiguous execution plan + diagnostic metrics."""

    scheduled_indices: tuple[int, ...]
    groups: tuple[PrefixCoalescingGroup, ...]
    prefix_group_count: int
    coalesced_group_count: int
    shared_prefix_chars: int
    item_cache_keys: tuple[str | None, ...]

    def restore_input_order(self, scheduled_results: Sequence[_ResultT]) -> list[_ResultT]:
        """Map results collected in ``scheduled_indices`` order back to caller input order."""
        if len(scheduled_results) != len(self.scheduled_indices):
            raise ValueError(
                "scheduled_results length (%d) does not match plan length (%d)"
                % (len(scheduled_results), len(self.scheduled_indices))
            )
        restored: list[Any] = [_UNSET] * len(self.scheduled_indices)
        for pos, original_index in enumerate(self.scheduled_indices):
            if type(original_index) is not int or not 0 <= original_index < len(self.scheduled_indices):
                raise ValueError("scheduled_indices must be a permutation of 0..N-1")
            restored[original_index] = scheduled_results[pos]
        if any(item is _UNSET for item in restored):
            raise ValueError("scheduled_indices must be a permutation of 0..N-1")
        return cast("list[_ResultT]", restored)

    def diagnostics(self) -> dict[str, object]:
        """Content-free summary metrics for routing metadata and observability."""
        return {
            "prefix_group_count": self.prefix_group_count,
            "coalesced_group_count": self.coalesced_group_count,
            "shared_prefix_chars": self.shared_prefix_chars,
            "scheduled_indices": self.scheduled_indices,
        }


def _common_str_prefix_len(left: str, right: str) -> int:
    limit = min(len(left), len(right))
    if limit == 0 or left[0] != right[0]:
        return 0
    if left[:limit] == right[:limit]:
        return limit
    lo = 0
    hi = limit
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if left[:mid] == right[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def shared_request_prefix_chars(
    system_a: str,
    prompt_a: str,
    system_b: str,
    prompt_b: str,
    *,
    history_a: str = "",
    history_b: str = "",
) -> int:
    """Exact shared character prefix length in chat-template order (system -> history -> prompt)."""
    if system_a != system_b:
        return _common_str_prefix_len(system_a, system_b)
    base = len(system_a)
    if history_a != history_b:
        return base + _common_str_prefix_len(history_a, history_b)
    base += len(history_a)
    return base + _common_str_prefix_len(prompt_a, prompt_b)


def _canonical_prefix_slice(item: PrefixCoalescingItem, chars: int) -> tuple[str, str, str]:
    if chars <= 0:
        return ("", "", "")
    sys_text = item.system
    if chars <= len(sys_text):
        return (sys_text[:chars], "", "")
    rem = chars - len(sys_text)
    hist_text = item.history_prefix
    if rem <= len(hist_text):
        return (sys_text, hist_text[:rem], "")
    rem -= len(hist_text)
    return (sys_text, hist_text, item.prompt[:rem])


def plan_prefix_coalesced_batch(
    items: Sequence[PrefixCoalescingItem],
    *,
    min_group_prefix_chars: int = DEFAULT_GROUP_MIN_PREFIX_CHARS,
    min_cache_key_chars: int = DEFAULT_GROUP_MIN_PREFIX_CHARS,
    scope: str = "",
) -> PrefixCoalescingPlan:
    """Group and order concurrent requests by longest common ``(system, history, prompt)`` prefix.

    Guarantees:
    - Requests with ``no_cache_retain=True`` are strictly isolated: they never
      coalesce with any sibling, never receive a ``cache_key``, and contribute
      ``0`` to ``shared_prefix_chars``.
    - Same-model cache-eligible requests sharing at least ``min_group_prefix_chars``
      leading characters (or an identical ``explicit_cache_key``) are scheduled
      contiguously so ``Sonder-Inference``'s ``PrefixCoalescer`` maximizes
      physical KV ``seq_cp`` reuse instead of thrashing across interleaved prefixes.
    - Groups are emitted in deterministic first-seen ``min(index)`` order, and
      ``item_cache_keys`` / ``restore_input_order`` preserve exact caller index mapping.
    """
    n = len(items)
    if n == 0:
        return PrefixCoalescingPlan(
            scheduled_indices=(),
            groups=(),
            prefix_group_count=0,
            coalesced_group_count=0,
            shared_prefix_chars=0,
            item_cache_keys=(),
        )
    threshold = max(1, int(min_group_prefix_chars))
    key_threshold = max(1, int(min_cache_key_chars))
    normalized: list[PrefixCoalescingItem] = [
        PrefixCoalescingItem(
            index=idx,
            model=str(raw.model or "").strip(),
            system=str(raw.system or ""),
            prompt=str(raw.prompt or ""),
            history_prefix=str(raw.history_prefix or ""),
            no_cache_retain=bool(raw.no_cache_retain),
            explicit_cache_key="" if raw.no_cache_retain else str(raw.explicit_cache_key or "").strip(),
        )
        for idx, raw in enumerate(items)
    ]

    raw_clusters: list[tuple[int, bool, list[PrefixCoalescingItem]]] = []
    by_model: dict[str, list[PrefixCoalescingItem]] = {}
    for item in normalized:
        if item.no_cache_retain:
            raw_clusters.append((item.index, True, [item]))
        else:
            by_model.setdefault(item.model, []).append(item)

    for _model, bucket in by_model.items():
        explicit_by_key: OrderedDict[str, list[PrefixCoalescingItem]] = OrderedDict()
        unkeyed: list[PrefixCoalescingItem] = []
        for item in bucket:
            if item.explicit_cache_key:
                explicit_by_key.setdefault(item.explicit_cache_key, []).append(item)
            else:
                unkeyed.append(item)

        for key_members in explicit_by_key.values():
            key_members.sort(
                key=lambda it: (it.system, it.history_prefix, it.prompt, it.index),
            )

        if unkeyed:
            # Lexicographical order over (system, history, prompt, index) maximizes
            # adjacent LCP so shared prefixes naturally form contiguous runs.
            sorted_unkeyed = sorted(
                unkeyed,
                key=lambda it: (it.system, it.history_prefix, it.prompt, it.index),
            )
            unkeyed_clusters: list[list[PrefixCoalescingItem]] = []
            current: list[PrefixCoalescingItem] = [sorted_unkeyed[0]]
            for nxt in sorted_unkeyed[1:]:
                prev = current[-1]
                lcp = shared_request_prefix_chars(
                    prev.system,
                    prev.prompt,
                    nxt.system,
                    nxt.prompt,
                    history_a=prev.history_prefix,
                    history_b=nxt.history_prefix,
                )
                if lcp >= threshold:
                    current.append(nxt)
                else:
                    unkeyed_clusters.append(current)
                    current = [nxt]
            unkeyed_clusters.append(current)

            for cluster in unkeyed_clusters:
                # Attach an unkeyed cluster to an explicit-key group when it shares
                # >= threshold leading characters with a member of that group;
                # otherwise emit it as its own cluster.
                attached_key: str | None = None
                best_lcp = threshold - 1
                probe = cluster[0]
                for exp_key, exp_members in explicit_by_key.items():
                    for exp_item in exp_members:
                        cand_lcp = shared_request_prefix_chars(
                            probe.system,
                            probe.prompt,
                            exp_item.system,
                            exp_item.prompt,
                            history_a=probe.history_prefix,
                            history_b=exp_item.history_prefix,
                        )
                        if cand_lcp > best_lcp:
                            best_lcp = cand_lcp
                            attached_key = exp_key
                if attached_key is not None:
                    merged_group = explicit_by_key[attached_key]
                    merged_group.extend(cluster)
                    merged_group.sort(
                        key=lambda it: (it.system, it.history_prefix, it.prompt, it.index),
                    )
                else:
                    raw_clusters.append((min(x.index for x in cluster), False, cluster))

        for exp_members in explicit_by_key.values():
            raw_clusters.append((min(x.index for x in exp_members), False, exp_members))

    # Emit groups in deterministic first-appearance order in the caller's batch.
    raw_clusters.sort(key=lambda entry: entry[0])

    groups: list[PrefixCoalescingGroup] = []
    scheduled: list[int] = []
    item_cache_keys: list[str | None] = [None] * n
    total_shared_chars = 0
    coalesced_groups = 0

    for group_id, (_first_idx, no_retain, members) in enumerate(raw_clusters):
        # If all members share the exact same prefix or explicit key, preserve original caller order;
        # otherwise keep the LCP-contiguous order with original index as tie-breaker.
        indices = tuple(m.index for m in members)
        scheduled.extend(indices)
        if no_retain:
            groups.append(
                PrefixCoalescingGroup(
                    group_id=group_id,
                    model=members[0].model,
                    indices=indices,
                    common_prefix_chars=0,
                    shared_prefix_chars=0,
                    cache_key=None,
                    no_cache_retain=True,
                )
            )
            continue

        if len(members) == 1:
            only = members[0]
            single_key = only.explicit_cache_key or None
            item_cache_keys[only.index] = single_key
            groups.append(
                PrefixCoalescingGroup(
                    group_id=group_id,
                    model=only.model,
                    indices=indices,
                    common_prefix_chars=0,
                    shared_prefix_chars=0,
                    cache_key=single_key,
                    no_cache_retain=False,
                )
            )
            continue

        # In lexicographical order, the common prefix of the whole range [0..k]
        # equals the common prefix of its endpoints members[0] and members[-1].
        group_common = shared_request_prefix_chars(
            members[0].system,
            members[0].prompt,
            members[-1].system,
            members[-1].prompt,
            history_a=members[0].history_prefix,
            history_b=members[-1].history_prefix,
        )
        group_shared_sum = 0
        for pos in range(1, len(members)):
            group_shared_sum += shared_request_prefix_chars(
                members[pos - 1].system,
                members[pos - 1].prompt,
                members[pos].system,
                members[pos].prompt,
                history_a=members[pos - 1].history_prefix,
                history_b=members[pos].history_prefix,
            )

        explicit_keys = {m.explicit_cache_key for m in members if m.explicit_cache_key}
        derived_group_key: str | None = None
        if len(explicit_keys) == 1:
            derived_group_key = next(iter(explicit_keys))
        elif group_common >= key_threshold:
            sys_part, hist_part, prompt_part = _canonical_prefix_slice(members[0], group_common)
            derived_group_key = digest_key_parts(
                "pfx",
                {
                    "scope": scope,
                    "model": members[0].model,
                    "system": sys_part,
                    "history": hist_part,
                    "prompt": prompt_part,
                },
            )

        for member in members:
            item_cache_keys[member.index] = member.explicit_cache_key or derived_group_key

        coalesced_groups += 1
        total_shared_chars += group_shared_sum
        groups.append(
            PrefixCoalescingGroup(
                group_id=group_id,
                model=members[0].model,
                indices=indices,
                common_prefix_chars=group_common,
                shared_prefix_chars=group_shared_sum,
                cache_key=derived_group_key,
                no_cache_retain=False,
            )
        )

    return PrefixCoalescingPlan(
        scheduled_indices=tuple(scheduled),
        groups=tuple(groups),
        prefix_group_count=len(groups),
        coalesced_group_count=coalesced_groups,
        shared_prefix_chars=total_shared_chars,
        item_cache_keys=tuple(item_cache_keys),
    )


__all__ = [
    "CHARS_PER_TOKEN_ESTIMATE",
    "DEFAULT_GROUP_MIN_PREFIX_CHARS",
    "DEFAULT_LOCALITY_HALF_LIFE_SECONDS",
    "DEFAULT_LOCALITY_TTL_SECONDS",
    "DEFAULT_MAX_LOCALITY_ENTRIES",
    "MIN_SHARED_PREFIX_CHARS",
    "MIN_SHARED_PREFIX_TOKENS",
    "CandidateCompletionEstimate",
    "LocalityMatch",
    "PrefixCoalescingGroup",
    "PrefixCoalescingItem",
    "PrefixCoalescingPlan",
    "PrefixLocalityKey",
    "PrefixLocalityTable",
    "digest_key_parts",
    "plan_prefix_coalesced_batch",
    "score_endpoint_completion",
    "shared_request_prefix_chars",
]
