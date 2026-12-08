"""sql_verifier — a verifiers.py-style backend that grounds SQL artifacts
against a real in-memory sqlite3 database instead of eyeballing syntax.

Fits the same seam as verifiers.py: fn(artifact, spec) -> Verdict(passed,
reason, detail). `artifact` is the SQL text (one statement or a small
script); `spec` carries optional schema DDL to set up tables first, bind
params, and execution mode. No network, no external binary, no GPU —
sqlite3 is stdlib and every check runs against a throwaway ":memory:" db
that is created fresh per call and discarded after, so nothing persists
and nothing outside the process is touched.

Designed to be dropped into verifiers.REGISTRY as "sql_valid" with a
one-line addition there — see PITCH.md.
"""
import sqlite3
import time
import traceback
import collections

Verdict = collections.namedtuple("Verdict", ["passed", "reason", "detail"])

MAX_SQL_BYTES = 64 * 1024
MAX_SQLITE_VALUE_BYTES = 128 * 1024
MAX_RESULT_COLUMNS = 64
MAX_VM_STEPS = 200_000
MAX_WALL_SECONDS = 2.0
MAX_PAGE_COUNT = 4096
MAX_FETCH_LIMIT = 1000
_PROGRESS_GRANULARITY = 500

_ALLOWED_DATABASES = frozenset({"main", "temp"})
_DENIED_FUNCTIONS = frozenset({
    "load_extension",
    "fts3_tokenizer",
    "sqlite_compileoption_get",
    "sqlite_compileoption_used",
    "sqlite_source_id",
    "sqlite_offset",
})
_ALLOWED_ACTIONS = frozenset(
    value
    for name in (
        "SQLITE_CREATE_INDEX",
        "SQLITE_CREATE_TABLE",
        "SQLITE_CREATE_TEMP_INDEX",
        "SQLITE_CREATE_TEMP_TABLE",
        "SQLITE_CREATE_TEMP_TRIGGER",
        "SQLITE_CREATE_TEMP_VIEW",
        "SQLITE_CREATE_TRIGGER",
        "SQLITE_CREATE_VIEW",
        "SQLITE_DELETE",
        "SQLITE_DROP_INDEX",
        "SQLITE_DROP_TABLE",
        "SQLITE_DROP_TEMP_INDEX",
        "SQLITE_DROP_TEMP_TABLE",
        "SQLITE_DROP_TEMP_TRIGGER",
        "SQLITE_DROP_TEMP_VIEW",
        "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW",
        "SQLITE_INSERT",
        "SQLITE_READ",
        "SQLITE_SELECT",
        "SQLITE_TRANSACTION",
        "SQLITE_UPDATE",
        "SQLITE_ALTER_TABLE",
        "SQLITE_REINDEX",
        "SQLITE_ANALYZE",
        "SQLITE_FUNCTION",
        "SQLITE_SAVEPOINT",
        "SQLITE_RECURSIVE",
    )
    if isinstance((value := getattr(sqlite3, name, None)), int)
)
_SANDBOX_LIMITS = tuple(
    (value, bound)
    for name, bound in (
        ("SQLITE_LIMIT_ATTACHED", 0),
        ("SQLITE_LIMIT_LENGTH", MAX_SQLITE_VALUE_BYTES),
        ("SQLITE_LIMIT_SQL_LENGTH", MAX_SQL_BYTES),
        ("SQLITE_LIMIT_COLUMN", MAX_RESULT_COLUMNS),
        ("SQLITE_LIMIT_EXPR_DEPTH", 100),
        ("SQLITE_LIMIT_COMPOUND_SELECT", 16),
        ("SQLITE_LIMIT_VDBE_OP", 50_000),
        ("SQLITE_LIMIT_FUNCTION_ARG", 32),
        ("SQLITE_LIMIT_LIKE_PATTERN_LENGTH", 500),
        ("SQLITE_LIMIT_VARIABLE_NUMBER", 256),
        ("SQLITE_LIMIT_TRIGGER_DEPTH", 16),
        ("SQLITE_LIMIT_WORKER_THREADS", 0),
    )
    if isinstance((value := getattr(sqlite3, name, None)), int)
)
_SANDBOX_DBCONFIGS = tuple(
    (value, enabled)
    for name, enabled in (
        ("SQLITE_DBCONFIG_DEFENSIVE", True),
        ("SQLITE_DBCONFIG_TRUSTED_SCHEMA", False),
        ("SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION", False),
        ("SQLITE_DBCONFIG_ENABLE_FTS3_TOKENIZER", False),
        ("SQLITE_DBCONFIG_WRITABLE_SCHEMA", False),
    )
    if isinstance((value := getattr(sqlite3, name, None)), int)
)


def _sandbox_authorizer(action, arg1, arg2, db_name, _trigger):
    """Allow only in-memory SQL operations on ``main`` / ``temp``."""
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if db_name is not None and db_name.lower() not in _ALLOWED_DATABASES:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        function_name = (arg2 or arg1 or "").lower()
        if function_name in _DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _configure_sandbox(conn):
    """Apply in-memory isolation, engine limits, authorizer, and VM/wall budget."""
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA max_page_count = %d" % MAX_PAGE_COUNT)
    if hasattr(conn, "setconfig"):
        for option, enabled in _SANDBOX_DBCONFIGS:
            conn.setconfig(option, enabled)
    if hasattr(conn, "setlimit"):
        for limit_id, bound in _SANDBOX_LIMITS:
            conn.setlimit(limit_id, bound)
    conn.set_authorizer(_sandbox_authorizer)
    steps = 0
    deadline = time.monotonic() + MAX_WALL_SECONDS

    def _progress():
        nonlocal steps
        steps += _PROGRESS_GRANULARITY
        return 1 if (steps > MAX_VM_STEPS or time.monotonic() >= deadline) else 0

    conn.set_progress_handler(_progress, _PROGRESS_GRANULARITY)


def _exceeds_sql_input_bounds(text):
    if not isinstance(text, str):
        return False
    return "\x00" in text or len(text.encode("utf-8")) > MAX_SQL_BYTES


def _statements(sql):
    """Naive statement split on ';' (does not understand string-literal
    semicolons — good enough to decide single-statement vs script mode,
    not used for anything correctness-critical)."""
    return [s.strip() for s in (sql or "").split(";") if s.strip()]


def _preview_rows(cur, limit):
    rows = cur.fetchmany(limit)
    cols = [d[0] for d in (cur.description or [])]
    return cols, rows


def sql_valid(artifact, spec=None):
    """Validate `artifact` by preparing/executing it against a fresh
    in-memory sqlite3 database.

    spec (all optional):
      schema     — DDL/DML string run first via executescript() to set up
                   tables/seed data. If the schema itself fails to apply,
                   that is reported distinctly (reason prefixed
                   "schema setup failed") so it isn't confused with the
                   artifact under test being broken.
      params     — sequence of bind values for a single parameterized
                   statement (e.g. "SELECT * FROM t WHERE id = ?", [1]).
                   Only honored in 'statement' mode (see below) — sqlite3's
                   executescript() does not support parameter binding.
      mode       — 'auto' (default), 'statement', or 'script'.
                   'statement' uses conn.execute() (single statement,
                   supports params + a result preview for SELECTs).
                   'script' uses conn.executescript() (runs any number of
                   ';'-separated statements, e.g. CREATE + INSERT + SELECT,
                   no param binding). 'auto' picks 'script' iff the
                   artifact contains more than one non-empty statement,
                   else 'statement'.
      dry_run    — bool, default False. 'statement' mode only. Prefixes
                   the artifact with "EXPLAIN " so sqlite3 compiles the
                   statement without executing it — validates syntax/
                   references without any side effect (useful for
                   checking a destructive INSERT/UPDATE/DELETE is
                   well-formed without actually running it).
      fetch      — bool, default True. If the statement is a SELECT,
                   include a small row/column preview in `detail`.
      fetch_limit — int, default 5. Max preview rows.

    Returns Verdict(passed, reason, detail). `detail` carries either the
    full traceback (on failure) or a short result preview (on success) —
    the traceback is what a self-repair loop would feed back to a model.
    """
    spec = spec or {}
    schema = spec.get("schema")
    params = spec.get("params")
    mode = spec.get("mode", "auto")
    dry_run = spec.get("dry_run", False)
    fetch = spec.get("fetch", True)
    # Clamp to [0, MAX_FETCH_LIMIT]: fetch_limit is a preview-row count passed
    # to _preview_rows, and a negative value there fetches nothing or slices
    # from the wrong end.
    fetch_limit = min(MAX_FETCH_LIMIT, max(0, spec.get("fetch_limit", 5)))

    if schema and _exceeds_sql_input_bounds(schema):
        msg = "schema setup failed: schema exceeds %d-byte limit or contains NUL" % MAX_SQL_BYTES
        return Verdict(False, msg, msg)
    if _exceeds_sql_input_bounds(artifact):
        msg = "SQL artifact exceeds %d-byte limit or contains NUL" % MAX_SQL_BYTES
        return Verdict(False, msg, msg)

    conn = sqlite3.connect(":memory:")
    try:
        _configure_sandbox(conn)
        if schema:
            try:
                conn.executescript(schema)
            except sqlite3.Error as e:
                return Verdict(False, "schema setup failed: %s" % e, traceback.format_exc())

        stmts = _statements(artifact)
        if mode == "auto":
            use_script = len(stmts) > 1
        else:
            use_script = mode == "script"

        try:
            if use_script:
                conn.executescript(artifact)
                return Verdict(True, "valid (%d statement%s)"
                                % (len(stmts), "" if len(stmts) == 1 else "s"),
                                "script executed cleanly, no rows returned")

            text = artifact
            if dry_run:
                stripped = text.strip()
                if not stripped.upper().startswith("EXPLAIN"):
                    text = "EXPLAIN " + stripped
            cur = conn.execute(text, params or [])
            if fetch and cur.description:
                cols, rows = _preview_rows(cur, fetch_limit)
                detail = "columns=%s rows=%s" % (cols, rows)
            else:
                detail = "rowcount=%s" % cur.rowcount
            reason = "valid (dry_run)" if dry_run else "valid"
            return Verdict(True, reason, detail)
        except sqlite3.Error as e:
            return Verdict(False, str(e), traceback.format_exc())
    finally:
        conn.set_authorizer(None)
        conn.set_progress_handler(None, 0)
        conn.close()


REGISTRY = {
    "sql_valid": sql_valid,
}


def get(name):
    if name not in REGISTRY:
        raise KeyError("no verifier %r (have %s)" % (name, sorted(REGISTRY)))
    return REGISTRY[name]


def verify(name, artifact, spec=None):
    """Same seam as verifiers.verify — mirrored here so this proposal is
    independently callable before/without merging into verifiers.py."""
    return get(name)(artifact, spec)
