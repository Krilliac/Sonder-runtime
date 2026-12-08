"""Aggregate contributed lessons under contrib/*.jsonl into community_lessons.jsonl.

Enforces the same type and privacy screen (`contribute.is_shareable`) as
`scripts/contribute.py` and `scripts/pull_community.py` so malformed lines,
non-object JSON values, non-string texts, oversized strings, paths, emails, and
credential patterns cannot crash aggregation or leak into the public file.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Iterable

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "scripts"), os.path.join(_ROOT, "runtime"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import contribute  # noqa: E402


def aggregate_files(
    paths: Iterable[str | os.PathLike[str]],
    output_path: str | os.PathLike[str],
) -> dict[str, int]:
    """Read JSONL lesson files, screen through contribute.is_shareable, and write output."""
    seen: dict[str, dict[str, str]] = {}
    stats = {
        "total": 0,
        "skipped_malformed": 0,
        "skipped_invalid": 0,
        "skipped_private": 0,
    }
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except ValueError:
                    stats["skipped_malformed"] += 1
                    continue
                if not isinstance(item, dict):
                    stats["skipped_invalid"] += 1
                    continue
                raw_text = item.get("text")
                if not isinstance(raw_text, str):
                    stats["skipped_invalid"] += 1
                    continue
                text = raw_text.strip()
                if not text:
                    stats["skipped_invalid"] += 1
                    continue
                if not contribute.is_shareable(text):
                    stats["skipped_private"] += 1
                    continue
                key = text.lower()
                if key not in seen:
                    safe_id = "lesson-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
                    seen[key] = {"id": safe_id, "text": text}

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as handle:
        for item in sorted(seen.values(), key=lambda entry: entry["id"]):
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")

    stats["total"] = len(seen)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default="community_lessons.jsonl",
        help="Destination JSONL file (default: community_lessons.jsonl)",
    )
    parser.add_argument(
        "--contrib-glob",
        default="contrib/*.jsonl",
        help="Glob for contributed lesson JSONL files (default: contrib/*.jsonl)",
    )
    args = parser.parse_args(argv)
    # Preserve existing community lessons (still re-screened through is_shareable)
    # alongside all contributed JSONL files.
    sources = [args.output] + sorted(glob.glob(args.contrib_glob))
    stats = aggregate_files(sources, args.output)
    print(
        "aggregated %d unique community lessons "
        "(skipped: malformed=%d, invalid=%d, private_or_oversized=%d)"
        % (
            stats["total"],
            stats["skipped_malformed"],
            stats["skipped_invalid"],
            stats["skipped_private"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
