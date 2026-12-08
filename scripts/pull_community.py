"""Merge community-contributed lessons into the local memory.db.

Community lessons never include a model or code — just distilled lesson
text aggregated (via CI, see .github/workflows/aggregate-lessons.yml) from
everyone's opt-in contributions. This script reads a local JSONL file (that
you fetched via `git pull` or copied from your file server) and merges any
lessons not already present into your local store, tagged with
source_interaction='community' so you can tell them apart from lessons you
grounded yourself.

Run: python pull_community.py [src] [db]
"""
import argparse
import io
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "scripts"), os.path.join(_ROOT, "runtime"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import contribute  # noqa: E402
import sonder_paths  # noqa: E402
import sonder_runtime.adapters.embeddings as embeddings  # noqa: E402
import sonder_runtime.adapters.memory_store as memory_store  # noqa
import reflection  # noqa: E402

_DEFAULT_EMBED = object()


def merge_lessons(conn, lessons, embed_fn=None):
    existing = {
        (lesson["text"] or "").strip().lower()
        for lesson in memory_store.all_lessons(conn)
    }
    added = 0
    for lesson in lessons:
        if not isinstance(lesson, dict):
            continue
        text = lesson.get("text")
        if (
            not isinstance(text, str)
            or reflection._looks_vague(text)
            or not contribute.is_shareable(text)
        ):
            continue
        key = text.strip().lower()
        if key in existing:
            continue
        # A tombstone is the owner's rejection of this value; a community
        # pull must not reintroduce it (mirrors reflection.store_prepared_lesson).
        if memory_store.lesson_text_tombstoned(conn, text):
            continue
        result = embed_fn(text) if embed_fn else None
        vector = None
        embedding = None
        if isinstance(result, (bytes, bytearray, memoryview)):
            try:
                candidate = embeddings.from_blob(bytes(result))
            except (TypeError, ValueError, EOFError):
                candidate = None
            if embeddings.valid_vector(candidate):
                vector = candidate
                embedding = bytes(result)
        elif embeddings.valid_vector(result):
            vector = result
            embedding = embeddings.to_blob(vector)
        provenance = (
            embeddings.trusted_provenance(vector, embed_fn)
            if vector is not None else {}
        )
        if vector is not None and reflection.is_duplicate(
            vector,
            conn,
            embedding_model=provenance.get("model"),
            embedding_revision=provenance.get("revision"),
            embedding_dim=provenance.get("dimension"),
        ):
            continue
        if vector is not None and reflection.is_tombstoned_duplicate(
            vector,
            conn,
            embedding_model=provenance.get("model"),
            embedding_revision=provenance.get("revision"),
            embedding_dim=provenance.get("dimension"),
        ):
            continue
        memory_store.add_lesson(
            conn, memory_store.new_id(), text, embedding, "community",
            embedding_model=provenance.get("model"),
            embedding_revision=provenance.get("revision"),
            embedding_dim=provenance.get("dimension"),
        )
        existing.add(key)
        added += 1
    return added


def load_lessons(src):
    """Read JSONL lesson rows from *src*, skipping blank and malformed lines."""
    lessons = []
    skipped_malformed = 0
    with io.open(src, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                lessons.append(json.loads(line))
            except ValueError:
                skipped_malformed += 1
    return lessons, skipped_malformed


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "src",
        nargs="?",
        default="community_lessons.jsonl",
        help="Path to the community lessons JSONL file (default: community_lessons.jsonl)",
    )
    parser.add_argument(
        "db",
        nargs="?",
        default=None,
        help="Target SQLite memory DB path (default: SONDER_HOME memory.db)",
    )
    parser.add_argument(
        "--no-embed",
        action="store_true",
        help="Skip runtime embeddings (disables semantic duplicate/tombstone checks)",
    )
    return parser.parse_args(argv)


def main(src="community_lessons.jsonl", db=None, *, embed_fn=_DEFAULT_EMBED, use_embeddings=True):
    # Match scripts/contribute.py: default to the runtime's state-home DB
    # (SONDER_DB / SONDER_HOME), never an orphaned checkout-relative memory.db.
    db = db or sonder_paths.memory_db_path()
    lessons = []
    skipped_malformed = 0
    if os.path.isfile(src):
        lessons, skipped_malformed = load_lessons(src)
        if skipped_malformed:
            print("skipped %d malformed JSONL line(s) in %s" % (skipped_malformed, src))
    else:
        print("no community lessons file found at %s (nothing to merge)" % src)

    if embed_fn is _DEFAULT_EMBED:
        active_embed = embeddings.embed if use_embeddings else None
    else:
        active_embed = embed_fn

    embed_attempts = 0
    embed_successes = 0
    if active_embed is not None:
        def _tracked_embed(text):
            nonlocal embed_attempts, embed_successes
            embed_attempts += 1
            result = active_embed(text)
            if result is not None:
                embed_successes += 1
            return result
        merge_embed = _tracked_embed
    else:
        merge_embed = None

    conn = memory_store.connect(db)
    try:
        added = merge_lessons(conn, lessons, embed_fn=merge_embed)
    finally:
        conn.close()

    if merge_embed is None:
        print(
            "warning: embeddings disabled; semantic duplicate and tombstone "
            "checks were not active",
            file=sys.stderr,
        )
    elif embed_attempts > 0 and embed_successes == 0:
        print(
            "warning: runtime embedder returned no vectors; semantic duplicate "
            "and tombstone checks were not active",
            file=sys.stderr,
        )

    print("added %d new community lessons to %s" % (added, db))
    return added


if __name__ == "__main__":
    _args = parse_args()
    main(src=_args.src, db=_args.db, use_embeddings=not _args.no_embed)
