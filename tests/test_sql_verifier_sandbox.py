"""Regression tests for M05-10: sandbox isolation and limits in runtime/sql_verifier.py."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import sql_verifier as SV


def _seed_host_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE secrets (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT INTO secrets (id, val) VALUES (1, 'secret-host-value')")
        conn.commit()
    finally:
        conn.close()


def _read_host_val(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT val FROM secrets WHERE id = 1").fetchone()[0]
    finally:
        conn.close()


def test_vacuum_into_is_denied_and_creates_no_file(tmp_path):
    target = tmp_path / "escaped.db"
    v = SV.sql_valid(f"VACUUM main INTO '{target.as_posix()}'")
    assert v.passed is False
    assert "authorized" in v.reason.lower() or "authorization" in v.reason.lower()
    assert not target.exists()


def test_attach_database_cannot_read_or_mutate_host_db(tmp_path):
    host_db = tmp_path / "host.db"
    _seed_host_db(host_db)

    # Attempt host DB mutation via ATTACH in script mode
    mutate_sql = (
        f"ATTACH DATABASE '{host_db.as_posix()}' AS ext; "
        "UPDATE ext.secrets SET val = 'TAMPERED' WHERE id = 1; "
        "DETACH DATABASE ext;"
    )
    v_mut = SV.sql_valid(mutate_sql)
    assert v_mut.passed is False
    assert _read_host_val(host_db) == "secret-host-value"

    # Attempt boolean-oracle read exfiltration via ATTACH + CHECK constraint
    oracle_sql = (
        f"ATTACH DATABASE '{host_db.as_posix()}' AS ext; "
        "CREATE TABLE probe(ok INTEGER CHECK(ok = 1)); "
        "INSERT INTO probe SELECT CASE WHEN substr((SELECT val FROM ext.secrets WHERE id=1), 1, 1) = 's' "
        "THEN 1 ELSE 0 END;"
    )
    v_read = SV.sql_valid(oracle_sql)
    assert v_read.passed is False
    assert _read_host_val(host_db) == "secret-host-value"


def test_attach_and_vacuum_are_also_denied_in_schema(tmp_path):
    host_db = tmp_path / "host-schema.db"
    _seed_host_db(host_db)
    target = tmp_path / "schema-escaped.db"

    v_attach = SV.sql_valid(
        "SELECT 1",
        {"schema": f"ATTACH DATABASE '{host_db.as_posix()}' AS ext; UPDATE ext.secrets SET val='BAD';"},
    )
    assert v_attach.passed is False
    assert v_attach.reason.startswith("schema setup failed")
    assert _read_host_val(host_db) == "secret-host-value"

    v_vac = SV.sql_valid(
        "SELECT 1",
        {"schema": f"VACUUM main INTO '{target.as_posix()}';"},
    )
    assert v_vac.passed is False
    assert v_vac.reason.startswith("schema setup failed")
    assert not target.exists()


def test_pragma_is_denied():
    for stmt in ("PRAGMA database_list", "PRAGMA temp_store = FILE", "PRAGMA writable_schema = ON"):
        v = SV.sql_valid(stmt)
        assert v.passed is False, stmt
        assert "authorized" in v.reason.lower() or "authorization" in v.reason.lower()


def test_runaway_recursive_cte_is_interrupted_while_small_cte_passes():
    small = SV.sql_valid(
        "WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM seq WHERE x < 10) "
        "SELECT sum(x) FROM seq"
    )
    assert small.passed is True
    assert "55" in small.detail

    runaway = SV.sql_valid(
        "WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM seq WHERE x < 500000) "
        "SELECT sum(x) FROM seq"
    )
    assert runaway.passed is False
    assert "interrupted" in runaway.reason.lower()


def test_oversized_zeroblob_is_rejected_by_sqlite_limit():
    v = SV.sql_valid("SELECT length(zeroblob(1000000))")
    assert v.passed is False
    assert "too big" in v.reason.lower() or "limit" in v.reason.lower()
