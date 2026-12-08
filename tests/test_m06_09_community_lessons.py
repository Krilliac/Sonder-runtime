"""Regression tests for M06-09: aggregate-lessons.yml privacy/type screening and
pull_community.py CLI argument parsing, SONDER_HOME default DB, malformed JSONL
resilience, and runtime embedding wiring.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import memory_store as ms
import pull_community as pc
import sonder_paths
import sonder_runtime.adapters.embeddings as embeddings

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "aggregate-lessons.yml"


def _run_workflow_aggregate(work_dir: Path) -> subprocess.CompletedProcess[str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    if "scripts/aggregate_lessons.py" in text:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "aggregate_lessons.py")],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
    match = re.search(r"python - <<'PY'\r?\n(.*?)\r?\n[ \t]*PY", text, re.S)
    assert match, "aggregate-lessons.yml must invoke aggregate_lessons.py or inline python"
    lines = match.group(1).splitlines()
    indent = min(len(line) - len(line.lstrip(" ")) for line in lines if line.strip())
    code = "\n".join(line[indent:] if len(line) >= indent else line for line in lines)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_aggregate_lessons_screens_private_data_and_handles_non_dict_jsonl(tmp_path):
    contrib_dir = tmp_path / "contrib"
    contrib_dir.mkdir()
    safe_text = "Use sorted keys when hashing JSON manifests for deterministic digests."
    oversized = "Prefer explicit schema checks before parsing payloads. " * 10
    assert len(oversized) > 300
    (contrib_dir / "mixed.jsonl").write_text(
        "\n".join([
            "not json at all",
            "[]",
            "42",
            json.dumps({"id": "bad-type", "text": 12345}),
            json.dumps({"id": "pii-path", "text": "Store keys under C:\\Users\\alice\\secrets.txt"}),
            json.dumps({"id": "pii-email", "text": "Email alice@example.com for production credentials"}),
            json.dumps({"id": "secret", "text": "Set api_key=sk-test-1234567890abcdef before running"}),
            json.dumps({"id": "too-long", "text": oversized}),
            json.dumps({"id": "ok", "text": safe_text}),
        ]) + "\n",
        encoding="utf-8",
    )

    proc = _run_workflow_aggregate(tmp_path)
    assert proc.returncode == 0, proc.stderr

    out_path = tmp_path / "community_lessons.jsonl"
    assert out_path.is_file()
    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["text"] for row in rows] == [safe_text]


def test_pull_community_cli_accepts_src_and_db_args_and_skips_malformed_json(tmp_path):
    src = tmp_path / "feed.jsonl"
    db = tmp_path / "custom_memory.db"
    safe_text = "Prefer context managers when opening SQLite connections in helper scripts."
    src.write_text(
        "{bad json\n"
        + json.dumps({"id": "c1", "text": safe_text}) + "\n",
        encoding="utf-8",
    )
    orphan_db = ROOT / "memory.db"
    existed_before = orphan_db.exists()
    env = os.environ.copy()
    env["SONDER_HOME"] = str(tmp_path / "home")
    env["SONDER_INFERENCE_BASE_URL"] = "http://127.0.0.1:1"
    env["OLLAMA_HOST"] = "127.0.0.1:1"
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "pull_community.py"), str(src), str(db)],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert db.is_file(), f"CLI ignored [db] argument; stdout={proc.stdout!r}"
        conn = ms.connect(str(db))
        try:
            texts = [row["text"] for row in ms.all_lessons(conn)]
        finally:
            conn.close()
        assert texts == [safe_text]
    finally:
        if not existed_before and orphan_db.exists():
            orphan_db.unlink()


def test_pull_community_main_defaults_to_sonder_home_and_runs_semantic_tombstone_dedup(
    monkeypatch, tmp_path
):
    home = tmp_path / "sonder_home"
    home.mkdir()
    monkeypatch.setenv("SONDER_HOME", str(home))
    monkeypatch.delenv("SONDER_DB", raising=False)

    expected_db = Path(sonder_paths.memory_db_path())
    expected_db.parent.mkdir(parents=True, exist_ok=True)
    provenance = {"model": "test-embed", "revision": "r1", "dimension": 2}
    conn = ms.connect(str(expected_db))
    try:
        ms.add_lesson(
            conn,
            "tomb-1",
            "Use bisect for ordered insertion into sorted lists.",
            embeddings.to_blob([1.0, 0.0]),
            "int1",
            embedding_model="test-embed",
            embedding_revision="r1",
            embedding_dim=2,
        )
        assert ms.tombstone_lesson(conn, "tomb-1")
    finally:
        conn.close()

    embed_calls: list[str] = []

    def fake_embed(text: str):
        embed_calls.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(pc.embeddings, "embed", fake_embed)
    monkeypatch.setattr(
        pc.embeddings, "trusted_provenance", lambda *_a, **_k: dict(provenance)
    )

    src = tmp_path / "community.jsonl"
    src.write_text(
        "corrupt-json-line\n"
        + json.dumps({"id": "c-dup", "text": "Use bisect_left to keep sorted order on insertion."}) + "\n",
        encoding="utf-8",
    )

    orphan_db = ROOT / "memory.db"
    existed_before = orphan_db.exists()
    try:
        pc.main(src=str(src))
        assert embed_calls == ["Use bisect_left to keep sorted order on insertion."], (
            "pull_community.main() did not wire runtime embeddings for semantic dedup"
        )
        assert not (not existed_before and orphan_db.exists()), (
            "pull_community.main() created an orphaned <repo>/memory.db instead of SONDER_HOME"
        )
        check = ms.connect(str(expected_db))
        try:
            assert ms.all_lessons(check) == []
        finally:
            check.close()
    finally:
        if not existed_before and orphan_db.exists():
            orphan_db.unlink()
