"""Hybrid lexical+semantic retrieval over distilled lessons. RRF fusion."""
import hashlib
import logging
import math
import os
import re
import threading
from datetime import datetime, timedelta, timezone

try:
    import numpy as _np
except ImportError:  # pragma: no cover - stdlib fallback
    _np = None

import sonder_runtime.adapters.embeddings as embeddings
from sonder_runtime.adapters import memory_rerank, memory_store

logger = logging.getLogger(__name__)

# Recalibrated 2026-07-06 against the 557-lesson corpus via tune_min_sim.py
# (nomic-embed-text). Over 22 natural-language coding intents vs 15 off-domain
# noise probes, top-1 cosine separated cleanly: positives min 0.612 / median
# 0.728; negatives max 0.611. 0.62 is the lowest zero-noise threshold — recall
# 0.95, noise 0.00 (best Youden's J). The old 0.65, tuned on the tiny
# game-ladder corpus, dropped genuine 0.60-0.65 hits (e.g. the sql-injection
# lesson at 0.650) with no precision gain. Re-run tune_min_sim.py after large
# corpus changes.
DEFAULT_MIN_SIM = 0.62
# Borderline semantic-only hits need a second signal before prompt injection.
# The live 979-lesson corpus produced a reproduced cross-domain false positive
# at 0.650211.  Keep the calibrated 0.62 gate for candidates with at least two
# content-word anchors, while requiring uncorroborated semantic transfer to
# clear 0.70 (still below the prior positive median of 0.728).
DEFAULT_UNCORROBORATED_MIN_SIM = 0.70
MIN_LEXICAL_ANCHORS = 2

# --- Quarantine evidence gates -------------------------------------------
#
# Raw floor (unchanged, retained as a conservative sample-size guard).
QUARANTINE_MIN_LOSSES = 5
QUARANTINE_REPEAT_TASK_MIN_LOSSES = 6
QUARANTINE_MIN_DISTINCT_TASKS = 2
QUARANTINE_MAX_AVG_REWARD = -0.5
QUARANTINE_COOLDOWN_HOURS = 24 * 7

# A failing task writes its reward onto EVERY lesson retrieved for it
# (memory_store.record_lesson_usage_outcome updates by interaction_id, not by
# lesson), so N loss rows are not N independent failures. Measured 2026-08-06
# on the live store: 493 loss rows trace to only 144 distinct failing
# interactions -- a mean cohort of 3.424 lessons blamed per failure, with 55 of
# those 144 interactions blaming five lessons at once. Blame is therefore split
# evenly across the cohort (the symmetric, no-extra-information attribution):
# one lesson's share of one failure is 1/cohort_size, and the quarantine gate
# counts those shares rather than rows.
#
# 2.0 shares means "two failures this lesson is individually answerable for":
# two solo failures, or ~7 failures at the measured mean cohort. It is the
# floor that binds for frequently-retrieved lessons, where the band test below
# would otherwise fire on a single loss. It is reachable -- 18 of the 144
# failing interactions blamed exactly one lesson, and one lesson has 5 solo
# lifetime failures -- but no lesson in the live corpus currently reaches 2.0
# within its since-last-win epoch (the maximum is 1.67).
QUARANTINE_MIN_ATTRIBUTABLE_LOSSES = 2.0

# Loss rate is dominated by retrieval frequency, not lesson quality. Retrieval
# is similarity-driven, so a rarely-retrieved lesson is by construction the one
# pulled in for an unusual task, and unusual tasks fail. Measured 2026-08-06
# over 9256 scored retrievals across 346 lessons (corpus-wide rate 5.33%):
#
#   scored retrievals   lessons   retrievals   losses   loss rate
#   1                        81           81       41      50.62%
#   2-4                      54          149       62      41.61%
#   5-9                      98          562       77      13.70%
#   10-24                    48          698       53       7.59%
#   25-49                    22          788       72       9.14%
#   50-99                    25         1722      123       7.14%
#   100+                     18         5256       65       1.24%
#
# Judging every lesson against the 5.33% corpus rate therefore quarantines
# lessons for being unusual. Each lesson is instead judged against its own
# band. Re-measure after large corpus changes.
QUARANTINE_FREQUENCY_BANDS = (
    (1, 0.5062),
    (4, 0.4161),
    (9, 0.1370),
    (24, 0.0759),
    (49, 0.0914),
    (99, 0.0714),
    (None, 0.0124),
)
# losses_since_win is a run of consecutive non-wins, so the band base rate is
# the per-retrieval probability of each link in that run. Quarantine requires
# the run to be improbable for the lesson's OWN band at p <= 0.01, which is
# what "a 5-loss lesson retrieved 5 times is unremarkable, a 5-loss lesson
# retrieved 500 times is not" actually cashes out to. Required attributable
# losses by band: 6.76 (scored 1), 5.25 (2-4), 2.32 (5-9), then below the 2.0
# floor for every band from 10 retrievals up.
QUARANTINE_BAND_ALPHA = 0.01

# Quarantine excludes a lesson from retrieval, so the win that would clear it
# is unreachable and only the cooldown timer can lift it -- one live
# quarantined lesson has 18 lifetime wins and no way to earn a 19th. After a
# day, a quarantined lesson is admitted on a deterministic ~1-in-20 sample of
# tasks so it can earn its way out on production traffic. Deterministic in
# (lesson, task) so a repeated task always makes the same call. 5% bounds the
# exposure to a genuinely harmful lesson far below the status quo, where the
# timer restores it to 100% of traffic after a week regardless of evidence.
QUARANTINE_PROBATION_AFTER_HOURS = 24
QUARANTINE_PROBATION_ONE_IN = 20

# Confidence in a lesson's historical reward comes from SCORED outcomes, not
# from having been retrieved. Measured 2026-08-06: 715 of 1061 lessons have
# never been retrieved on a scored task, 39 lessons have retrievals but zero
# scored outcomes, and 63 lessons had their _usage_boost confidence weight
# inflated by unscored retrievals. Shrinking toward the neutral prior with
# pseudo-count 10 (the old saturation point) keeps a single lucky outcome from
# earning the same tiebreak as a hundred graded ones.
USAGE_BOOST_PRIOR_SCORED_USES = 10

_LEXICAL_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "before", "by", "do",
    "build", "code", "compact", "create", "design", "designer",
    "deterministic", "example", "for", "from", "generate", "how", "in",
    "implement", "implementation", "into", "is", "it", "of", "on", "or",
    "review", "run", "should", "task", "test", "testing", "tests", "that",
    "the", "this", "to", "use", "using", "with", "without", "write",
}


def rrf(rank_lists, k=60):
    scores = {}
    for lst in rank_lists:
        for rank, item in enumerate(lst):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores, key=lambda i: -scores[i])


def rrf_scores(rank_lists, k=60):
    scores = {}
    for lst in rank_lists:
        for rank, item in enumerate(lst):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return scores


def _content_terms(text):
    return {
        term
        for term in re.findall(r"[^\W_]+", str(text or "").casefold())
        if len(term) > 2 and term not in _LEXICAL_STOP_WORDS
    }


def _has_lexical_corroboration(task_terms, lesson_text):
    anchors = task_terms.intersection(_content_terms(lesson_text))
    return len(anchors) >= MIN_LEXICAL_ANCHORS


def _candidate_min_sim(task_terms, lesson_text, min_sim):
    if _has_lexical_corroboration(task_terms, lesson_text):
        return min_sim
    return max(min_sim, DEFAULT_UNCORROBORATED_MIN_SIM)


def _stored_vector(row, qv, embedding_model=None, embedding_revision=None):
    def value(key):
        return row.get(key) if hasattr(row, "get") else row[key]

    emb = value("embedding")
    if not emb:
        return None
    try:
        vector = embeddings.from_blob(emb)
    except (TypeError, ValueError, EOFError):
        return None
    if not embeddings.valid_vector(vector) or len(vector) != len(qv):
        return None
    stored_dimension = value("embedding_dim")
    if (
        isinstance(stored_dimension, bool)
        or not isinstance(stored_dimension, int)
        or stored_dimension <= 0
        or stored_dimension != len(vector)
        or stored_dimension != len(qv)
    ):
        return None
    stored_model = value("embedding_model")
    stored_revision = value("embedding_revision")
    if embedding_model and stored_model != embedding_model:
        return None
    if (
        embedding_revision is not None
        and (stored_revision or None) != (embedding_revision or None)
    ):
        return None
    return vector


_LESSON_VECTOR_CACHE_LOCK = threading.Lock()
_LESSON_VECTOR_CACHE = {}  # db_key -> (version_token, buckets)
_LESSON_VECTOR_CACHE_MAX_DBS = 16


def clear_lesson_vector_cache():
    """Clear the process-local decoded lesson vector cache."""
    with _LESSON_VECTOR_CACHE_LOCK:
        _LESSON_VECTOR_CACHE.clear()


def _build_lesson_vector_buckets(conn):
    """Decode and unit-normalize valid lesson embeddings grouped by provenance."""
    grouped_ids = {}
    grouped_vecs = {}
    for row in memory_store.lesson_embedding_rows(conn):
        emb = row["embedding"]
        if not emb:
            continue
        stored_dimension = row["embedding_dim"]
        if (
            isinstance(stored_dimension, bool)
            or not isinstance(stored_dimension, int)
            or stored_dimension <= 0
        ):
            continue
        try:
            vector = embeddings.from_blob(emb)
        except (TypeError, ValueError, EOFError):
            continue
        if len(vector) != stored_dimension or not embeddings.valid_vector(vector):
            continue
        key = (
            stored_dimension,
            row["embedding_model"],
            row["embedding_revision"] or None,
        )
        grouped_ids.setdefault(key, []).append(row["id"])
        grouped_vecs.setdefault(key, []).append(vector)

    buckets = {}
    for key, ids in grouped_ids.items():
        vecs = grouped_vecs[key]
        if _np is not None:
            mat = _np.asarray(vecs, dtype=_np.float64)
            norms = _np.linalg.norm(mat, axis=1, keepdims=True)
            mat = mat / norms
            buckets[key] = (tuple(ids), mat)
        else:
            unit_vecs = []
            for v in vecs:
                norm = math.sqrt(sum(x * x for x in v))
                unit_vecs.append(tuple(x / norm for x in v))
            buckets[key] = (tuple(ids), tuple(unit_vecs))
    return buckets


def _get_lesson_vector_buckets(conn):
    """Return cached decoded lesson vectors, rebuilding only when lessons change."""
    fingerprint = memory_store.lessons_cache_fingerprint(conn)
    if fingerprint is None:
        return _build_lesson_vector_buckets(conn)
    db_key, version = fingerprint
    with _LESSON_VECTOR_CACHE_LOCK:
        cached = _LESSON_VECTOR_CACHE.get(db_key)
        if cached is not None and cached[0] == version:
            return cached[1]
    buckets = _build_lesson_vector_buckets(conn)
    if memory_store.lessons_write_version() == version[0]:
        with _LESSON_VECTOR_CACHE_LOCK:
            if db_key in _LESSON_VECTOR_CACHE:
                del _LESSON_VECTOR_CACHE[db_key]
            _LESSON_VECTOR_CACHE[db_key] = (version, buckets)
            while len(_LESSON_VECTOR_CACHE) > _LESSON_VECTOR_CACHE_MAX_DBS:
                oldest = next(iter(_LESSON_VECTOR_CACHE))
                del _LESSON_VECTOR_CACHE[oldest]
    return buckets


def _semantic_rank_with_compatibility(
    conn, qv, limit=10, exclude_ids=None,
    embedding_model=None, embedding_revision=None,
):
    """Return ranked IDs plus whether any usable corpus vector matched ``qv``.

    Embedding models can change dimensions across runtime-policy or bundle
    updates. A stored vector from a different model is not semantic evidence:
    skip it rather than assigning an artificial cosine of zero. The boolean
    lets callers distinguish "compatible corpus, but no relevant hit" from
    "no compatible semantic corpus", where lexical fallback is appropriate.
    """
    excluded = set(exclude_ids or ())
    if not embeddings.valid_vector(qv):
        return [], False
    buckets = _get_lesson_vector_buckets(conn)
    if not buckets:
        return [], False
    q_dim = len(qv)
    target_rev = (embedding_revision or None) if embedding_revision is not None else None
    if _np is not None:
        q_arr = _np.asarray(qv, dtype=_np.float64)
        q_norm = float(_np.linalg.norm(q_arr))
        if q_norm == 0.0:
            return [], False
        q_unit = q_arr / q_norm
    else:
        q_norm = math.sqrt(sum(x * x for x in qv))
        if q_norm == 0.0:
            return [], False
        q_unit = tuple(x / q_norm for x in qv)

    scored = []
    compatible = False
    for (b_dim, b_model, b_rev), (ids, matrix_or_vecs) in buckets.items():
        if b_dim != q_dim:
            continue
        if embedding_model and b_model != embedding_model:
            continue
        if embedding_revision is not None and b_rev != target_rev:
            continue
        if _np is not None:
            sims = (matrix_or_vecs @ q_unit).tolist()
            for lid, sim in zip(ids, sims):
                if lid in excluded:
                    continue
                compatible = True
                scored.append((sim, lid))
        else:
            for lid, vec in zip(ids, matrix_or_vecs):
                if lid in excluded:
                    continue
                compatible = True
                scored.append((sum(a * b for a, b in zip(q_unit, vec)), lid))
    scored.sort(reverse=True)
    return [lid for _, lid in scored[:limit]], compatible


def _semantic_rank(
    conn, qv, limit=10, exclude_ids=None,
    embedding_model=None, embedding_revision=None,
):
    ranked, _compatible = _semantic_rank_with_compatibility(
        conn, qv, limit=limit, exclude_ids=exclude_ids,
        embedding_model=embedding_model,
        embedding_revision=embedding_revision,
    )
    return ranked


def semantic_search(conn, task, embed_fn=None, limit=10):
    runtime_default = embed_fn is None
    embed_fn = embed_fn or embeddings.embed
    qv = embed_fn(task)
    if qv is not None and not embeddings.valid_vector(qv):
        qv = None
    if qv is None:
        return []
    quarantined = quarantined_lessons(usage_stats_with_attribution(conn), task)
    query_provenance = embeddings.trusted_provenance(qv, embed_fn, runtime_default)
    model = query_provenance.get("model")
    revision = query_provenance.get("revision")
    return _semantic_rank(
        conn, qv, limit=limit, exclude_ids=quarantined,
        embedding_model=model, embedding_revision=revision,
    )


def _lesson_data(conn, ids):
    """Load candidate text and embeddings in bounded batches, preserving IDs."""
    unique_ids = list(dict.fromkeys(ids))
    rows = {}
    for offset in range(0, len(unique_ids), 900):
        batch = unique_ids[offset:offset + 900]
        if not batch:
            continue
        placeholders = ",".join("?" for _ in batch)
        for row in conn.execute(
            "SELECT id, text, embedding, embedding_model, embedding_revision, "
            "embedding_dim FROM lessons WHERE id IN (%s)"
            % placeholders,
            tuple(batch),
        ).fetchall():
            rows[row["id"]] = row
    return rows


def _relevant_ids(
    conn, task, qv, ids, min_sim, lesson_data=None,
    embedding_model=None, embedding_revision=None,
):
    """Filter fused candidates through semantic and lexical relevance gates.

    Lessons with no stored embedding are dropped (relevance can't be judged).
    A candidate with fewer than two content-word anchors must clear the stronger
    semantic-only gate.  This rejects acronym and embedding collisions without
    disabling genuinely high-confidence semantic transfer.
    """
    data = lesson_data if lesson_data is not None else _lesson_data(conn, ids)
    task_terms = _content_terms(task)
    kept = []
    vectors = {}
    for lid in ids:
        row = data.get(lid)
        if row is None:
            continue
        v = _stored_vector(
            dict(row), qv,
            embedding_model=embedding_model,
            embedding_revision=embedding_revision,
        )
        if v is None:
            continue
        required_sim = _candidate_min_sim(task_terms, row["text"], min_sim)
        if embeddings.cosine(qv, v) >= required_sim:
            kept.append(lid)
            vectors[lid] = v
    return kept, vectors


def retrieve(conn, task, k=5, embed_fn=None, min_sim=None):
    rows = retrieve_with_ids(conn, task, k=k, embed_fn=embed_fn, min_sim=min_sim)
    return [r["text"] for r in rows]


def band_loss_rate(scored_retrievals):
    """Base loss rate for the reference class a lesson's retrieval count puts it in."""
    count = max(0, int(scored_retrievals or 0))
    for upper, rate in QUARANTINE_FREQUENCY_BANDS:
        if upper is None or count <= upper:
            return rate
    return QUARANTINE_FREQUENCY_BANDS[-1][1]


def attributable_losses(conn, history=None):
    """Per-lesson blame-adjusted loss count for the epoch since its last win.

    A failing task's reward lands on every lesson retrieved for it, so the raw
    loss count double-counts one failure across its whole cohort. Each loss row
    is worth 1/(lessons blamed for that interaction); summing the shares gives
    the number of failures a lesson is individually answerable for.

    Epoch boundaries mirror memory_store.lesson_usage_stats: a positive reward
    starts a fresh epoch. Both walk memory_store.lesson_usage_history(), so
    ``history`` lets a caller needing both (usage_stats_with_attribution) fetch
    that ordered scan once. The cohort sizes are derived from the same rows
    rather than a second GROUP BY of the table.
    """
    rows = memory_store.lesson_usage_history(conn) if history is None else history
    cohort = {}
    for row in rows:
        if float(row["reward"]) < 0 and row["interaction_id"] is not None:
            cohort.setdefault(row["interaction_id"], set()).add(row["lesson_id"])
    shares = {}
    current_id = None
    total = 0.0
    for row in rows:
        if row["lesson_id"] != current_id:
            if current_id is not None:
                shares[current_id] = total
            current_id = row["lesson_id"]
            total = 0.0
        value = float(row["reward"])
        if value > 0:
            total = 0.0
        elif value < 0:
            blamed = len(cohort.get(row["interaction_id"]) or ()) or 1
            total += 1.0 / blamed
    if current_id is not None:
        shares[current_id] = total
    return shares


def usage_stats_with_attribution(conn):
    """lesson_usage_stats enriched with the blame-adjusted loss evidence.

    retrieve_with_ids calls this before every generation, so the ordered
    lesson_usage scan the two reducers share is fetched once here rather than
    once each.
    """
    history = memory_store.lesson_usage_history(conn)
    stats = memory_store.lesson_usage_stats(conn, history=history)
    for lesson_id, share in attributable_losses(conn, history=history).items():
        if lesson_id in stats:
            stats[lesson_id]["attributable_losses_since_win"] = share
    return stats


def _attribution(stats):
    """Attributable losses for this epoch, and whether blame could be split.

    A stats row alone does not say which lessons shared each failure, so a
    caller that has not enriched it gets the undiscounted count. That is a
    deliberate upper bound: the alternative -- assuming the corpus mean cohort
    of 3.424 -- would divide the evidence of a lesson that fails *alone* by
    3.4, and a lesson failing alone is both the most identifiable and the most
    likely to be genuinely harmful. Over-reporting on a monitoring surface is
    recoverable; silently discounting the one unambiguous signal is not.
    Callers holding a connection should use usage_stats_with_attribution.
    """
    measured = stats.get("attributable_losses_since_win")
    if measured is not None:
        return float(measured), "measured"
    return float(int(stats.get("losses_since_win") or 0)), "unattributed"


def lesson_quarantine(stats, now=None):
    """Return the active quarantine decision and its auditable evidence.

    Evidence is scoped to the epoch since the last grounded success so a lesson
    can recover and can also relapse, and three gates must all agree:

    * a raw floor -- five losses spanning two task formulations, or six
      identical-task failures, with a mean reward at or below -0.5;
    * blame-adjusted volume -- at least ``QUARANTINE_MIN_ATTRIBUTABLE_LOSSES``
      failures this lesson is individually answerable for, so a cluster of
      lessons that always fail together cannot each claim the same failures as
      independent evidence;
    * reference class -- the run of losses must be improbable for the base loss
      rate of the lesson's own retrieval-frequency band, so a rarely-retrieved
      lesson is not punished for the unusual tasks that retrieval sends it.

    After ``QUARANTINE_PROBATION_AFTER_HOURS`` the lesson becomes eligible for
    sampled probation retrieval, giving it a production path to a win; the
    cooldown then lifts quarantine entirely.
    """
    if not stats:
        return {"active": False}
    losses = int(stats.get("losses_since_win") or 0)
    distinct_tasks = int(stats.get("distinct_loss_tasks_since_win") or 0)
    avg = stats.get("avg_reward_since_win")
    attributable, attribution_source = _attribution(stats)
    scored = int(stats.get("wins") or 0) + int(stats.get("losses") or 0)
    base_rate = band_loss_rate(scored)
    enough_evidence = losses >= QUARANTINE_MIN_LOSSES and (
        distinct_tasks >= QUARANTINE_MIN_DISTINCT_TASKS
        or losses >= QUARANTINE_REPEAT_TASK_MIN_LOSSES
    )
    # Blame shares are an accumulated sum of 1/cohort, so a lesson that is
    # exactly at the threshold can land just under it: six failures at a cohort
    # of three sum to 1.9999999999999998, not 2.0. Compare with a tolerance so
    # the gate turns on the evidence rather than on binary representation.
    attributable_met = (
        attributable >= QUARANTINE_MIN_ATTRIBUTABLE_LOSSES - 1e-9
    )
    run_probability = base_rate ** attributable if attributable > 0 else 1.0
    band_anomalous = run_probability <= QUARANTINE_BAND_ALPHA
    threshold_met = bool(
        enough_evidence
        and attributable_met
        and band_anomalous
        and avg is not None
        and float(avg) <= QUARANTINE_MAX_AVG_REWARD
    )
    retry_after = None
    probation_eligible = False
    last_failure = stats.get("last_failure_ts")
    if threshold_met and last_failure:
        try:
            failed_at = datetime.fromisoformat(str(last_failure).replace("Z", "+00:00"))
            if failed_at.tzinfo is None:
                failed_at = failed_at.replace(tzinfo=timezone.utc)
            retry_at = failed_at + timedelta(hours=QUARANTINE_COOLDOWN_HOURS)
            retry_after = retry_at.isoformat()
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            threshold_met = current < retry_at
            probation_eligible = threshold_met and current >= (
                failed_at + timedelta(hours=QUARANTINE_PROBATION_AFTER_HOURS)
            )
        except (TypeError, ValueError):
            # Malformed evidence timestamps fail safe and stay visible in health.
            retry_after = None
    return {
        "active": threshold_met,
        "losses_since_win": losses,
        "attributable_losses_since_win": attributable,
        "attribution_source": attribution_source,
        "distinct_loss_tasks_since_win": distinct_tasks,
        "scored_retrievals": scored,
        "band_loss_rate": base_rate,
        "loss_run_probability": run_probability,
        "avg_reward_since_win": avg,
        "last_failure_ts": last_failure,
        "retry_after": retry_after,
        "probation_eligible": probation_eligible,
    }


def _lesson_quarantined(stats, now=None):
    return bool(lesson_quarantine(stats, now=now).get("active"))


def _probation_admits(lesson_id, task):
    """Deterministically admit a probationary lesson on ~1 task in N.

    Keyed on (lesson, task) so a repeated task always makes the same call --
    retrieval stays reproducible, while a quarantined lesson still meets enough
    distinct tasks over the cooldown week to earn a grounded win.
    """
    if QUARANTINE_PROBATION_ONE_IN <= 1:
        return True
    digest = hashlib.blake2b(
        ("%s\x00%s" % (lesson_id, task)).encode("utf-8", "replace"), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big") % QUARANTINE_PROBATION_ONE_IN == 0


def quarantined_lessons(usage_stats, task, now=None):
    """Lesson IDs retrieval must skip for ``task``, after probation sampling."""
    excluded = set()
    for lesson_id, stats in usage_stats.items():
        decision = lesson_quarantine(stats, now=now)
        if not decision.get("active"):
            continue
        if decision.get("probation_eligible") and _probation_admits(lesson_id, task):
            continue
        excluded.add(lesson_id)
    return excluded


def _usage_boost(stats):
    """This lesson's outcome history, as a bounded addend to its fused score.

    It is added into the retrieval sort key, so it ORDERS ROWS AGAINST EACH
    OTHER -- which is why it may not read ``avg_reward``. That mean spans both
    outcome populations, and ``lesson_usage_stats`` says in as many words that
    it must never order two lessons. Measured on this branch: a lesson a caller
    REJECTED (-0.5) whose runtime then passed its own tests eight times blends
    to +0.833 and outranked a lesson a caller reviewed and ACCEPTED (+0.8). The
    self-graded rows laundered the caller's judgement, and the ±0.01 cap is 37
    adjacent RRF ranks wide, so this is no bounded tiebreak.

    Per interaction, exact runtime credit (``machine``, ``self_curriculum``)
    outranks a caller judgement in ``lesson_usage``, and a caller judgement
    outranks heuristic attribution; the caller's review still lands in
    ``outcomes`` either way. Across interactions, the caller population still
    decides wherever a caller has judged the lesson; the runtime's own grade
    only speaks when nobody reviewed it. Both
    the magnitude and the certainty come from that one population -- weighting
    a caller mean by every scored row would let one judgement borrow the
    confidence of a hundred self-graded ones, which is the same blend moved
    into the second factor. An outcome in neither population attributes
    nothing: unknown provenance ranks below both, as it does in the rules.
    """
    if not stats:
        return 0.0
    average = stats.get("avg_reward_caller")
    scored = int(stats.get("scored_caller") or 0)
    if average is None:
        average = stats.get("avg_reward_execution")
        scored = int(stats.get("scored_execution") or 0)
    if average is None:
        return 0.0
    # Confidence is earned by graded outcomes, not by being retrieved: `uses`
    # counts unscored retrievals too, which handed 63 lessons more tiebreak
    # weight than their evidence supports. Shrink toward the neutral prior so a
    # synthetic lesson with no scored history stays at 0.0, and an earned one
    # approaches the cap only as its graded evidence accumulates.
    if scored <= 0:
        return 0.0
    confidence = scored / float(scored + USAGE_BOOST_PRIOR_SCORED_USES)
    # Keep historical outcome as a gentle tiebreaker, not a relevance override.
    return max(-0.01, min(0.01, float(average) * confidence * 0.01))


def _mmr_lambda():
    """Relevance/diversity tradeoff for final lesson selection (see
    mmr_rerank). 0.5 balances relevance against redundancy — the first pick
    is always the most relevant lesson, and later picks trade relevance for
    novelty; SONDER_MMR_LAMBDA=1 disables diversification entirely."""
    try:
        value = float(os.environ.get("SONDER_MMR_LAMBDA", "0.5"))
    except ValueError:
        return 0.5
    return max(0.0, min(1.0, value))


def _env_min_sim():
    """The SONDER_MIN_SIM override, or the calibrated default when unusable.

    A malformed value used to raise out of every orchestrated turn, and NaN
    silently disabled retrieval (every comparison with NaN is false).  Any
    other number is the operator's threshold: a value above 1.0 (including
    ``inf``) deliberately disables lesson injection, so it must never fall
    back to the default and re-enable injection.
    """
    try:
        value = float(os.environ.get("SONDER_MIN_SIM", str(DEFAULT_MIN_SIM)))
    except ValueError:
        return DEFAULT_MIN_SIM
    return DEFAULT_MIN_SIM if math.isnan(value) else value


NEURAL_RERANK_DEFAULT_TIMEOUT = 3.0
NEURAL_RERANK_MAX_TIMEOUT = 30.0


def _neural_rerank_enabled():
    """SONDER_NEURAL_RERANK opt-in (default off): cross-encoder rerank of the
    relevant pool through the Sonder Inference gateway, MMR as the fallback."""
    value = os.environ.get("SONDER_NEURAL_RERANK", "").strip().lower()
    return value in ("1", "on", "true", "yes")


def _neural_rerank_timeout():
    """Per-call rerank budget in seconds, bounded to (0, MAX]; bad values use
    the default so a typo cannot disable the bound."""
    try:
        value = float(os.environ.get(
            "SONDER_NEURAL_RERANK_TIMEOUT", str(NEURAL_RERANK_DEFAULT_TIMEOUT),
        ))
    except ValueError:
        return NEURAL_RERANK_DEFAULT_TIMEOUT
    if not math.isfinite(value) or value <= 0:
        return NEURAL_RERANK_DEFAULT_TIMEOUT
    return min(value, NEURAL_RERANK_MAX_TIMEOUT)


def _default_neural_reranker():
    """The Sonder Inference gateway, or None when it cannot be constructed."""
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            SonderInferenceGateway,
        )
        return SonderInferenceGateway()
    except Exception:  # noqa: BLE001 - optional capability; MMR stays the result
        return None


def _neural_select(task, pool, data, mmr_selected, k, qv, reranker):
    """Neural-rerank `pool`; on any failure return `mmr_selected` unchanged.

    The reranked head is topped up from the MMR order so a short rerank
    response never drops candidates that MMR would have returned.
    """
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            MAX_RERANK_DOCUMENTS,
        )
        from sonder_runtime.application.context import local_owner_context

        reranker = reranker if reranker is not None else _default_neural_reranker()
        if reranker is None:
            logger.info("neural rerank skipped: gateway unavailable; using MMR")
            return mmr_selected
        # The pool is in retrieval-similarity order; rerank only the head the
        # gateway accepts and top the rest up from the MMR order below.
        pool = list(pool)[:MAX_RERANK_DOCUMENTS]
        texts = []
        for lid, _vec in pool:
            row = data.get(lid)
            texts.append(row["text"] if row else None)
        if not pool or any(not isinstance(t, str) or not t for t in texts):
            logger.info("neural rerank skipped: candidate text missing; using MMR")
            return mmr_selected
        context = local_owner_context(
            correlation_id="retriever-neural-rerank",
            timeout_seconds=_neural_rerank_timeout(),
        )
        ranked = memory_rerank.rerank_candidates(
            qv, pool, k=k, lambda_mult=_mmr_lambda(),
            query_text=task, candidate_texts=texts,
            reranker=reranker, context=context,
        )
    except Exception as exc:  # noqa: BLE001 - any rerank failure falls back to MMR
        logger.info("neural rerank failed (%s); using MMR", type(exc).__name__)
        return mmr_selected
    ranked = list(ranked)
    if not ranked:
        logger.info("neural rerank returned no candidates; using MMR")
        return mmr_selected
    seen = set(ranked)
    ranked.extend(lid for lid in mmr_selected if lid not in seen)
    return ranked[:k]


def retrieve_with_ids(
    conn, task, k=5, embed_fn=None, min_sim=None,
    embedding_model=None, embedding_revision=None, reranker=None,
):
    if min_sim is None:
        min_sim = _env_min_sim()

    usage_stats = usage_stats_with_attribution(conn)
    quarantined = quarantined_lessons(usage_stats, task)
    candidate_limit = max(10, int(k) * 4)
    # Over-fetch enough lexical hits that filtering cannot starve valid matches
    # behind quarantined results ranked ahead of them by FTS.
    lexical_limit = candidate_limit + len(quarantined)
    lexical = [
        lesson_id
        for lesson_id in memory_store.fts_search(
            conn, task, limit=lexical_limit,
        )
        if lesson_id not in quarantined
    ]
    runtime_default = embed_fn is None
    embed_fn = embed_fn or embeddings.embed
    qv = embed_fn(task)
    query_provenance = (
        embeddings.trusted_provenance(qv, embed_fn, runtime_default)
        if qv is not None else {}
    )
    if embedding_model is None:
        embedding_model = query_provenance.get("model")
    if embedding_revision is None:
        embedding_revision = query_provenance.get("revision")

    semantic = []
    compatible_semantic_corpus = False
    if qv is not None:
        semantic, compatible_semantic_corpus = _semantic_rank_with_compatibility(
            conn, qv, limit=candidate_limit, exclude_ids=quarantined,
            embedding_model=embedding_model,
            embedding_revision=embedding_revision,
        )

    if qv is None or not compatible_semantic_corpus:
        # Embeddings unavailable, or all non-quarantined stored vectors belong
        # to an incompatible embedding space: soft-fail to lexical-only. With
        # no comparable vectors there is no semantic threshold to apply, so
        # require two content-word anchors instead of trusting one ambiguous
        # acronym or generic token.
        task_terms = _content_terms(task)
        data = _lesson_data(conn, lexical)
        lexical = [
            lid for lid in lexical
            if data.get(lid) is not None
            and _has_lexical_corroboration(task_terms, data[lid]["text"])
        ]
        scores = rrf_scores([lexical, []])
        fused = sorted(
            scores,
            key=lambda lid: -(scores[lid] + _usage_boost(usage_stats.get(lid))),
        )[:k]
        rows = []
        for lid in fused:
            row = data.get(lid)
            text = row["text"] if row else None
            if text:
                rows.append({"id": lid, "text": text, "score": scores[lid]})
        return rows

    scores = rrf_scores([lexical, semantic])
    fused = sorted(
        scores,
        key=lambda lid: -(scores[lid] + _usage_boost(usage_stats.get(lid))),
    )
    data = _lesson_data(conn, fused)
    relevant, relevant_vectors = _relevant_ids(
        conn, task, qv, fused, min_sim, lesson_data=data,
        embedding_model=embedding_model,
        embedding_revision=embedding_revision,
    )
    # MMR-select the final k: with 1000+ lessons, plain fused-order
    # truncation stacks near-duplicate restatements of the strongest lesson
    # and crowds out genuinely different ones. lambda=1 restores pure
    # relevance order (the pre-MMR behavior).
    pool = [(lid, relevant_vectors[lid]) for lid in relevant]
    mmr_selected = memory_rerank.mmr_rerank(
        qv, pool, k=k, lambda_mult=_mmr_lambda(),
    )
    relevant = mmr_selected
    if _neural_rerank_enabled():
        relevant = _neural_select(
            task, pool, data, mmr_selected, k, qv, reranker,
        )
    rows = []
    for lid in relevant:
        row = data.get(lid)
        text = row["text"] if row else None
        if text:
            rows.append({"id": lid, "text": text, "score": scores.get(lid, 0.0)})
    return rows
