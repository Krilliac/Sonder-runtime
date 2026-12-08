"""Local account, role, ban, and rate-limit helpers for hosted Sonder."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import stat
import time
from pathlib import Path

import sonder_paths
import sonder_runtime.adapters.secrets as sonder_secrets
from sonder_runtime.adapters.security import login_throttle
from sonder_runtime.application.config.saas_config import SaaSConfig, feature_key, tier_limit_key


SESSION_TTL_SECONDS = 60 * 60 * 24 * 14
SESSION_REVOKED_GRACE_SECONDS = 60 * 60 * 24
DEFAULT_RATE_LIMIT = 120
RATE_WINDOW_SECONDS = 60
RATE_RETENTION_WINDOWS = 2
BOOTSTRAP_SECRET_MIN_LENGTH = 16
MAX_USERNAME_CHARS = 128
# Server-built OperationContext principals for an account have the form
# ``account:<sha256(username)>`` (request_security.build_principal,
# app_control_http._principal), while the chat path carries the raw username.
# Both reach approval_ledger.owner_for_context as a plain string, so a username
# spelled like a built principal would resolve to that account's scratchpad
# and reasoning-board owner key.  New accounts may not use the prefix.
RESERVED_USERNAME_PREFIX = "account:"
MAX_PASSWORD_CHARS = 1_024
# The only role values an account row may hold.  ``require`` ranks exactly
# these and the session lookup refuses any other stored value.
ACCOUNT_ROLES = ("user", "developer", "admin")

# Historical development default.  It is public, so it must never key real
# session-token HMACs.  We keep the constant only to recognise and refuse it
# (belt-and-suspenders with sonder_config validation); _secret() derives a
# per-install random secret instead of ever returning this value.
PUBLIC_DEV_SECRET = "sonder-local-dev-secret"


from sonder_runtime.adapters.security.account_admission import coordinated_account_mutation


def _auth_secret_file() -> Path:
    """Per-install location of the derived account-session HMAC secret."""
    return sonder_paths.ensure_home() / "secrets" / "auth_secret"


_SECRET_RETRY_ATTEMPTS = 5
_SECRET_RETRY_DELAY_SECONDS = 0.03


def _read_secret_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _reread_secret_file(path: Path) -> str:
    """Re-read after losing the create, retrying briefly on an empty result.

    The current create publishes only complete content, but a reader can
    still hit a transient sharing violation on Windows.
    """
    for attempt in range(_SECRET_RETRY_ATTEMPTS):
        persisted = _read_secret_file(path)
        if persisted:
            return persisted
        if attempt + 1 < _SECRET_RETRY_ATTEMPTS:
            time.sleep(_SECRET_RETRY_DELAY_SECONDS)
    return ""


def _remove_stale_empty_secret(path: Path) -> None:
    """Unlink ``path`` only while it is still a zero-length regular file.

    ``_create_private_if_missing`` never exposes an in-progress file at the
    final path, so a persisting zero-length file can only be left by an older
    build that crashed mid-create.  Anything else is left untouched.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_size != 0:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _secret() -> str:
    """Return the account-session HMAC key, failing closed on a weak key.

    An explicit ``SONDER_AUTH_SECRET`` always wins (the legitimate operator
    escape hatch).  When it is unset we derive a per-install random secret and
    persist it 0600 on first use, then reuse it on every later call — the
    public dev constant is never used to hash a real token.  A stale
    zero-length file left by an interrupted older build is recovered once.
    """
    configured = os.environ.get("SONDER_AUTH_SECRET")
    if configured:
        return configured
    path = _auth_secret_file()
    existing = _read_secret_file(path)
    if existing:
        return existing
    for recovery in (False, True):
        if recovery:
            _remove_stale_empty_secret(path)
        generated = sonder_secrets.generate_key()
        if sonder_secrets._create_private_if_missing(path, generated):
            return generated
        # Another first-run process won the atomic create.  Re-read its value
        # so every process uses exactly the same HMAC key for account sessions.
        persisted = _reread_secret_file(path)
        if persisted:
            return persisted
    # Never fall back to a generated-but-unpersisted key: doing so would mint
    # session hashes no later process can validate after a crash/race.
    raise RuntimeError("persisted account-session secret is unavailable")


def _bootstrap_secret() -> str:
    return os.environ.get("SONDER_BOOTSTRAP_SECRET", "")


def _now() -> int:
    return int(time.time())


def _username(value, *, generic_error: bool = False) -> str:
    """Normalize a bounded account identifier or fail before persistence."""
    message = "invalid username or password" if generic_error else (
        "username must be 3..%d printable characters" % MAX_USERNAME_CHARS
    )
    if not isinstance(value, str):
        raise ValueError(message)
    normalized = value.strip().lower()
    if (
        len(normalized) < 3
        or len(normalized) > MAX_USERNAME_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in normalized)
    ):
        raise ValueError(message)
    return normalized


def _password(
    value,
    *,
    generic_error: bool = False,
    strong: bool = False,
    username: str = "",
) -> str:
    message = "invalid username or password" if generic_error else (
        "password must be 8..%d characters" % MAX_PASSWORD_CHARS
    )
    if not isinstance(value, str):
        raise ValueError(message)
    min_len = 12 if (strong and not generic_error) else 8
    if not min_len <= len(value) <= MAX_PASSWORD_CHARS:
        if strong and not generic_error:
            raise ValueError(
                "password must be 12..%d characters with at least 3 character classes "
                "(lowercase, uppercase, digit, symbol) and must not contain the username"
                % MAX_PASSWORD_CHARS
            )
        raise ValueError(message)
    if strong and not generic_error:
        if not value.strip():
            raise ValueError("password must not be blank whitespace")
        classes = sum((
            any("a" <= ch <= "z" for ch in value),
            any("A" <= ch <= "Z" for ch in value),
            any("0" <= ch <= "9" for ch in value),
            any(not ch.isalnum() and not ch.isspace() for ch in value),
        ))
        if classes < 3:
            raise ValueError(
                "password must be 12..%d characters with at least 3 character classes "
                "(lowercase, uppercase, digit, symbol) and must not contain the username"
                % MAX_PASSWORD_CHARS
            )
        normalized_user = str(username or "").strip().lower()
        if len(normalized_user) >= 3 and normalized_user in value.lower():
            raise ValueError("password must not contain the username")
    return value


# Stand-in credentials for the unknown-username path of ``login``.
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_LEGACY_PBKDF2_ITERATIONS = 120_000
_DUMMY_SALT = "00" * 16
_DUMMY_DIGEST = f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_DUMMY_SALT}${'00' * _SCRYPT_DKLEN}"


def _throttle_key(conn: sqlite3.Connection, username: str) -> str:
    """Scope the username to its account database (one process may host several)."""
    path = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), ""
    )
    return f"{path}|{username}"


def _new_token() -> str:
    return os.urandom(24).hex()


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or os.urandom(16).hex()
    derived = hashlib.scrypt(
        (password or "").encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    ).hex()
    encoded = f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt}${derived}"
    return salt, encoded


def _verify_password(password: str, stored_salt: str | None, stored_hash: str | None) -> bool:
    """Verify ``password`` against scrypt or legacy PBKDF2-SHA256 stored hashes."""
    expected = str(stored_hash or "")
    if expected.startswith("scrypt$"):
        parts = expected.split("$")
        if len(parts) != 6:
            _hash_password(password, _DUMMY_SALT)
            return False
        _, n_s, r_s, p_s, salt_hex, hash_hex = parts
        try:
            n_val = int(n_s)
            r_val = int(r_s)
            p_val = int(p_s)
            dklen = len(bytes.fromhex(hash_hex))
        except ValueError:
            _hash_password(password, _DUMMY_SALT)
            return False
        if (
            n_val < 2
            or (n_val & (n_val - 1)) != 0
            or n_val > (1 << 20)
            or not (1 <= r_val <= 64)
            or not (1 <= p_val <= 16)
            or not (16 <= dklen <= 64)
        ):
            _hash_password(password, _DUMMY_SALT)
            return False
        if (n_val, r_val, p_val, dklen) == (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_DKLEN):
            _, computed = _hash_password(password, salt_hex)
            return hmac.compare_digest(computed, expected)
        derived = hashlib.scrypt(
            (password or "").encode("utf-8"),
            salt=salt_hex.encode("utf-8"),
            n=n_val,
            r=r_val,
            p=p_val,
            maxmem=max(_SCRYPT_MAXMEM, 128 * r_val * n_val * 2),
            dklen=dklen,
        ).hex()
        return hmac.compare_digest(derived, hash_hex)
    if expected.startswith("pbkdf2_sha256$"):
        parts = expected.split("$")
        if len(parts) == 4:
            _, iter_s, salt_hex, hash_hex = parts
            try:
                iterations = int(iter_s)
                dklen = len(bytes.fromhex(hash_hex))
            except ValueError:
                _hash_password(password, _DUMMY_SALT)
                return False
        elif len(parts) == 3:
            _, salt_hex, hash_hex = parts
            iterations = _LEGACY_PBKDF2_ITERATIONS
            try:
                dklen = len(bytes.fromhex(hash_hex))
            except ValueError:
                _hash_password(password, _DUMMY_SALT)
                return False
        else:
            _hash_password(password, _DUMMY_SALT)
            return False
        if iterations < 1 or iterations > 5_000_000 or not (16 <= dklen <= 64):
            _hash_password(password, _DUMMY_SALT)
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            (password or "").encode("utf-8"),
            salt_hex.encode("utf-8"),
            iterations,
            dklen=dklen,
        ).hex()
        return hmac.compare_digest(derived, hash_hex)
    # Legacy unprefixed PBKDF2-HMAC-SHA256 hex rows created before scrypt migration.
    if stored_salt and expected:
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            (password or "").encode("utf-8"),
            str(stored_salt).encode("utf-8"),
            _LEGACY_PBKDF2_ITERATIONS,
        ).hex()
        return hmac.compare_digest(derived, expected)
    _hash_password(password, _DUMMY_SALT)
    return False


def _hash_token(token: str) -> str:
    return hmac.new(
        _secret().encode("utf-8"),
        (token or "").encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            username TEXT PRIMARY KEY,
            password_salt TEXT,
            password_hash TEXT,
            role TEXT DEFAULT 'user',
            tier TEXT DEFAULT 'free',
            dev_flags TEXT DEFAULT '',
            banned INTEGER DEFAULT 0,
            created_ts INTEGER,
            last_login_ts INTEGER
        );
        CREATE TABLE IF NOT EXISTS account_sessions (
            token_hash TEXT PRIMARY KEY,
            username TEXT,
            created_ts INTEGER,
            expires_ts INTEGER,
            revoked INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS account_sessions_expires_ts ON account_sessions(expires_ts);
        CREATE INDEX IF NOT EXISTS account_sessions_revoked_created_ts
            ON account_sessions(revoked, created_ts);
        CREATE TABLE IF NOT EXISTS account_rate (
            username TEXT,
            window_start INTEGER,
            count INTEGER,
            PRIMARY KEY(username, window_start)
        );
        CREATE INDEX IF NOT EXISTS account_rate_window_start ON account_rate(window_start);
        CREATE TABLE IF NOT EXISTS auth_bootstrap_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            consumed_ts INTEGER,
            consumed_by TEXT
        );
        CREATE TABLE IF NOT EXISTS account_api_keys (
            key_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE,
            created_ts INTEGER NOT NULL,
            expires_ts INTEGER
        );
        CREATE INDEX IF NOT EXISTS account_api_keys_username ON account_api_keys(username);
        CREATE TABLE IF NOT EXISTS usage_stats (
            username TEXT PRIMARY KEY,
            monthly_count INTEGER NOT NULL DEFAULT 0,
            month_start INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS saas_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Key tables created before key expiry existed gain the one nullable column
    # (NULL: the key never expires).
    columns = {row[1] for row in conn.execute("PRAGMA table_info(account_api_keys)")}
    if "expires_ts" not in columns:
        try:
            conn.execute("ALTER TABLE account_api_keys ADD COLUMN expires_ts INTEGER")
        except sqlite3.OperationalError as exc:
            # Another process upgraded the same database since the check.
            if "duplicate column" not in str(exc).lower():
                raise
    conn.commit()


def account_count(conn: sqlite3.Connection) -> int:
    init(conn)
    return conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]


@coordinated_account_mutation
def register(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    role: str = "user",
    *,
    trusted_local: bool = True,
    bootstrap_secret: str = "",
    allow_additional: bool = False,
    actor: dict | None = None,
    public_hosting: bool = False,
) -> dict:
    """Create an account under an explicit registration policy.

    Direct callers are a trusted local path for backward compatibility. Hosted
    callers pass trusted_local=False; the first account then consumes the
    configured bootstrap secret exactly once. Later hosted registration needs
    both an admin actor and an explicit opt-in, unless ``public_hosting=True``
    in which case remote signups are permitted with strong passwords and are
    strictly pinned to ``role="user"`` (first-admin bootstrap over HTTP is
    disabled so remote signups can never become ``admin``).
    """
    init(conn)
    username = _username(username)
    if username.startswith(RESERVED_USERNAME_PREFIX):
        raise ValueError(f"username must not start with {RESERVED_USERNAME_PREFIX!r}")
    password = _password(password, strong=bool(public_hosting), username=username)
    role = role if role in ("user", "developer", "admin") else "user"
    salt, digest = _hash_password(password)
    conn.execute("BEGIN IMMEDIATE")
    try:
        first_account = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        remote_public_signup = bool(public_hosting and not trusted_local)
        if remote_public_signup:
            role = "user"
        elif first_account:
            role = "admin"
            if not trusted_local:
                configured = _bootstrap_secret()
                state = conn.execute(
                    "SELECT consumed_ts FROM auth_bootstrap_state WHERE singleton=1"
                ).fetchone()
                valid = (
                    len(configured) >= BOOTSTRAP_SECRET_MIN_LENGTH
                    and hmac.compare_digest(
                        configured.encode("utf-8"),
                        (bootstrap_secret or "").encode("utf-8"),
                    )
                )
                if (state and state["consumed_ts"]) or not valid:
                    raise PermissionError("first-admin bootstrap is not authorized")
        else:
            if not trusted_local:
                ok, message = require(actor, "admin")
                if not allow_additional or not ok:
                    raise PermissionError(
                        message if allow_additional and message else "registration is disabled"
                    )
        conn.execute(
            "INSERT INTO accounts(username, password_salt, password_hash, role, created_ts) "
            "VALUES(?, ?, ?, ?, ?)",
            (username, salt, digest, role, _now()),
        )
        if first_account and not trusted_local and not remote_public_signup:
            conn.execute(
                "INSERT INTO auth_bootstrap_state(singleton, consumed_ts, consumed_by) "
                "VALUES(1, ?, ?) ON CONFLICT(singleton) DO UPDATE SET "
                "consumed_ts=excluded.consumed_ts, consumed_by=excluded.consumed_by",
                (_now(), username),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return public_account(conn, username)


def public_account(conn: sqlite3.Connection, username: str) -> dict:
    init(conn)
    username = _username(username)
    row = conn.execute(
        "SELECT username, role, tier, dev_flags, banned, created_ts, last_login_ts "
        "FROM accounts WHERE username=?",
        (username,),
    ).fetchone()
    if not row:
        raise ValueError("unknown account")
    return _public_account_row(row)


def _public_account_row(row) -> dict:
    return {
        "username": row["username"],
        "role": row["role"],
        "tier": row["tier"],
        "dev_flags": row["dev_flags"] or "",
        "banned": bool(row["banned"]),
        "created_ts": row["created_ts"],
        "last_login_ts": row["last_login_ts"],
    }


@coordinated_account_mutation
def login(
    conn: sqlite3.Connection, username: str, password: str, *,
    client_ip: str | None = None,
    forwarded: bool = False,
) -> tuple[str, dict]:
    init(conn)
    username = _username(username, generic_error=True)
    password = _password(password, generic_error=True)
    throttle_key = _throttle_key(conn, username)
    decision = login_throttle.check(throttle_key, client_ip, forwarded=forwarded)
    if not decision.allowed:
        raise login_throttle.LoginThrottled(decision.retry_after_seconds)
    row = conn.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
    # An unknown username pays the same scrypt cost as a wrong password, so
    # response time does not reveal which names exist.  The ban check follows
    # the password check for the same reason.
    salt, expected = (
        (row["password_salt"], row["password_hash"]) if row else (_DUMMY_SALT, _DUMMY_DIGEST)
    )
    matched = _verify_password(password, salt, expected) and row is not None
    if not matched:
        login_throttle.record_failure(throttle_key)
        raise ValueError("invalid username or password")
    if row["banned"]:
        login_throttle.record_failure(throttle_key)
        raise PermissionError("account is banned")
    # The row above was read outside any transaction and the password check
    # takes a while.  The in-process account lock cannot stop another process
    # (an MCP server beside serve) from banning the account in that window, so
    # issue the session under SQLite's cross-process write lock and re-read
    # the ban flag inside it: a ban either commits first (login refused) or
    # after this commit (its revoke then catches the new session).
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT banned FROM accounts WHERE username=?", (username,)
        ).fetchone()
        if current is None:
            conn.rollback()
            login_throttle.record_failure(throttle_key)
            raise ValueError("invalid username or password")
        if current["banned"]:
            conn.rollback()
            login_throttle.record_failure(throttle_key)
            raise PermissionError("account is banned")
        now = _now()
        token = _new_token()
        # Two statements, each served by its own index (an OR across columns is a
        # full scan).  Expiry matches ``authenticate``: a session whose expires_ts
        # equals now is still live, so only ``expires_ts < now`` is pruned.
        conn.execute("DELETE FROM account_sessions WHERE expires_ts < ?", (now,))
        conn.execute(
            "DELETE FROM account_sessions WHERE revoked = 1 AND created_ts <= ?",
            (now - SESSION_REVOKED_GRACE_SECONDS,),
        )
        conn.execute(
            "INSERT INTO account_sessions(token_hash, username, created_ts, expires_ts) "
            "VALUES(?, ?, ?, ?)",
            (_hash_token(token), username, now, now + SESSION_TTL_SECONDS),
        )
        conn.execute("UPDATE accounts SET last_login_ts=? WHERE username=?", (now, username))
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    # A forwarded request resolving to loopback is not the direct operator:
    # never mark the loopback address familiar from it.
    familiar_ip = None if forwarded and login_throttle.is_loopback(client_ip) else client_ip
    login_throttle.record_success(throttle_key, familiar_ip)
    return token, public_account(conn, username)


def reauthenticate(conn: sqlite3.Connection, token: str, password: str) -> dict:
    """Check fresh password against the exact live login; mint no credential.

    Intended for private host control enrollment. Consumers must still validate
    current roles, project grants and session revocation at every later action.
    This is not evidence of human presence or permission to execute work.
    """
    refusal = "session reauthentication required"
    if not isinstance(token, str) or not 1 <= len(token) <= 512:
        raise PermissionError(refusal)
    try:
        password = _password(password, generic_error=True)
    except ValueError:
        raise PermissionError(refusal) from None
    # init() commits schema work; never commit a caller's existing transaction.
    if conn.in_transaction:
        raise PermissionError("reauthentication requires an idle owned connection")
    init(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT a.*,s.expires_ts AS session_expires,s.revoked AS session_revoked "
            "FROM account_sessions s JOIN accounts a ON a.username=s.username "
            "WHERE s.token_hash=?", (_hash_token(token),),
        ).fetchone()
        if (row is None or row['banned'] or row['session_revoked']
                or int(row['session_expires'] or 0) <= _now()):
            raise PermissionError(refusal)
        if (not _verify_password(password, row['password_salt'], row['password_hash'])
                or int(row['session_expires'] or 0) <= _now()):
            raise PermissionError(refusal)
        return _public_account_row(row)
    finally:
        conn.rollback()


@coordinated_account_mutation
def revoke_session(conn: sqlite3.Connection, token: str) -> None:
    """Durably revoke only this bearer; retries disclose no session existence.

    Callers own an idle connection. A committed revocation remains effective
    after response loss; dependent control admissions must check this session
    live instead of treating a cached account row as authority.
    """
    if not isinstance(token, str) or not 1 <= len(token) <= 512:
        raise ValueError('account session required')
    if conn.in_transaction:
        raise PermissionError('session revocation requires an idle owned connection')
    init(conn)
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            'UPDATE account_sessions SET revoked=1 WHERE token_hash=? AND revoked=0',
            (_hash_token(token),),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def authenticate(conn: sqlite3.Connection, token: str) -> dict | None:
    init(conn)
    if not token:
        return None
    row = conn.execute(
        "SELECT username, expires_ts, revoked FROM account_sessions WHERE token_hash=?",
        (_hash_token(token),),
    ).fetchone()
    if not row or row["revoked"] or int(row["expires_ts"] or 0) < _now():
        return None
    account = public_account(conn, row["username"])
    if account["banned"]:
        return None
    return account


def _session_reference_mac(token_hash: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        ("sonder-private-account-reference-v1\0" + token_hash).encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def authenticate_session(conn: sqlite3.Connection, token: str):
    """Resolve an explicit account bearer to a private exact-login reference.

    No credential is minted and no schema, session or account row is changed.
    This is separate from public account serialization and supplies no step-up,
    project grant, human-presence proof or permission to execute work.
    """
    if conn.in_transaction:
        raise PermissionError("session lookup requires an idle owned connection")
    if (type(token) is not str or not 1 <= len(token) <= 512
            or any(not 33 <= ord(char) <= 126 for char in token)):
        return None
    # Both MACs must use one key snapshot. Rotation before the live lookup
    # rejects the reference instead of re-signing an old token hash with a new key.
    secret = _secret()
    token_hash = hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()
    return read_session_reference(
        conn, "account-session-v1:" + token_hash + "." + _session_reference_mac(token_hash, secret)
    )


def is_stale_session(conn: sqlite3.Connection, token: str) -> bool:
    """Return True iff *token* matches an existing expired or revoked session row."""
    if conn.in_transaction:
        return False
    if (type(token) is not str or not 1 <= len(token) <= 512
            or any(not 33 <= ord(char) <= 126 for char in token)):
        return False
    try:
        row = conn.execute(
            "SELECT username, expires_ts, revoked FROM account_sessions WHERE token_hash=?",
            (_hash_token(token),),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if not row:
        return False
    if not (row["revoked"] or int(row["expires_ts"] or 0) <= _now()):
        return False
    account = public_account(conn, row["username"])
    return bool(account and not account["banned"])


def read_session_reference(conn: sqlite3.Connection, reference: str):
    """Read one exact login for private background admission, without its bearer.

    Callers must obtain the reference from trusted composition, never a request
    field. This result is a point-in-time account snapshot, not a cross-store
    transaction or distributed lease. A missing initialized account schema is a
    storage error, not implicit authorization. Caller transactions are preserved.
    """
    from sonder_runtime.application.ports.account_auth import AccountSessionIdentity

    if conn.in_transaction:
        raise PermissionError("session lookup requires an idle owned connection")
    prefix = "account-session-v1:"
    if (type(reference) is not str or len(reference) != len(prefix) + 129
            or not reference.startswith(prefix)):
        return None
    token_hash, separator, mac = reference[len(prefix):].partition(".")
    if (separator != "." or len(token_hash) != 64 or len(mac) != 64
            or any(char not in "0123456789abcdef" for char in token_hash + mac)
            or not hmac.compare_digest(mac, _session_reference_mac(token_hash, _secret()))):
        return None
    conn.execute("BEGIN")
    try:
        row = conn.execute(
            "SELECT a.username,a.role,a.banned,s.expires_ts,s.revoked "
            "FROM account_sessions s JOIN accounts a ON a.username=s.username "
            "WHERE s.token_hash=?", (token_hash,),
        ).fetchone()
        if (row is None or row["banned"] or row["revoked"]
                or type(row["expires_ts"]) is not int or row["expires_ts"] <= _now()):
            return None
        if (type(row["username"]) is not str or not row["username"]
                or len(row["username"]) > MAX_USERNAME_CHARS
                or row["role"] not in {"user", "developer", "admin"}):
            return None
        # A key rotation during database I/O must fence this lookup too.
        if not hmac.compare_digest(mac, _session_reference_mac(token_hash, _secret())):
            return None
        return AccountSessionIdentity(reference, row["username"], row["role"], row["expires_ts"])
    finally:
        conn.rollback()


def require(account: dict | None, role: str = "user") -> tuple[bool, str]:
    if not account:
        return False, "login required"
    ranks = {"user": 0, "developer": 1, "admin": 2}
    if role not in ranks:
        return False, "unknown role"
    if role == "admin" and account.get("via_api_key"):
        return False, "API keys cannot exercise admin authority; sign in with an admin account or use the deployment key"
    if ranks.get(account.get("role", "user"), 0) < ranks.get(role, 0):
        return False, "%s role required" % role
    if account.get("banned"):
        return False, "account is banned"
    # An assigned API key is a long-lived bearer that can leak; it never
    # carries admin authority, which needs a signed-in session.
    if role == "admin" and account.get("via_api_key"):
        return False, "admin authority requires a signed-in session"
    return True, ""


def _has_dev_flag(account: dict, flag: str) -> bool:
    """True when ``flag`` is an exact entry of the comma- or space-separated ``dev_flags``."""
    return flag in str(account.get("dev_flags") or "").replace(",", " ").split()


def has_developer_authority(account: dict | None) -> bool:
    """True when the account's role, or a ``developer`` entry in its dev_flags, grants developer.

    ``dev_flags`` is a comma- or space-separated list set by an admin; only the
    exact ``developer`` entry counts.
    """
    if require(account, "developer")[0]:
        return True
    if not account or account.get("banned"):
        return False
    return _has_dev_flag(account, "developer")


@coordinated_account_mutation
def set_account(conn: sqlite3.Connection, username: str, **changes) -> dict:
    # Refuse an unknown role before the schema or any row is touched, so a
    # rejected call leaves the stored account (and its sessions) unchanged
    # even when it also carries valid changes.  Exact match only: no case
    # folding or trimming turns an unrecognised value into a privileged one.
    if "role" in changes:
        role = changes["role"]
        if type(role) is not str or role not in ACCOUNT_ROLES:
            raise ValueError("role must be one of: " + ", ".join(ACCOUNT_ROLES))
    init(conn)
    username = _username(username)
    allowed = {"role", "tier", "dev_flags", "banned"}
    assignments = []
    values = []
    for key, value in changes.items():
        if key not in allowed:
            continue
        if key == "banned":
            value = 1 if value else 0
        assignments.append("%s=?" % key)
        values.append(value)
    if assignments:
        values.append(username)
        conn.execute("UPDATE accounts SET %s WHERE username=?" % ", ".join(assignments), values)
        # A ban must terminate already-issued credentials, not merely make
        # them temporarily unusable.  Otherwise unbanning an account silently
        # resurrects every bearer token that existed before the ban.  Keep the
        # account change and revocation in the same transaction so another
        # connection cannot observe an unbanned account with a live old token.
        if changes.get("banned"):
            conn.execute(
                "UPDATE account_sessions SET revoked=1 WHERE username=? AND revoked=0",
                (username,),
            )
            # Assigned API keys are bearer credentials too: delete them, so
            # un-banning does not silently restore a key issued before the ban.
            conn.execute("DELETE FROM account_api_keys WHERE username=?", (username,))
        conn.commit()
    return public_account(conn, username)


def list_accounts(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    init(conn)
    rows = conn.execute(
        "SELECT username FROM accounts ORDER BY created_ts DESC LIMIT ?",
        (max(1, min(200, int(limit or 50))),),
    ).fetchall()
    return [public_account(conn, row["username"]) for row in rows]


def rate_limit(conn: sqlite3.Connection, account: dict | None, cost: int = 1) -> tuple[bool, str]:
    """The per-minute request budget of an account's tier; separate from SaaS metering.

    No account (key-only or local-open callers) and ``unlimited`` accounts are
    never limited.  This applies whatever the SaaS switches say; monthly token
    metering is :func:`meter_usage`.
    """
    if not account:
        return True, ""
    # No connection-type check: a wrong ``conn`` must raise, never read as an
    # unlimited account.
    init(conn)
    limit = DEFAULT_RATE_LIMIT
    if account.get("tier") == "pro":
        limit = 600
    if account.get("tier") == "enterprise":
        limit = 3000
    if _has_dev_flag(account, "unlimited"):
        return True, ""
    username = account["username"]
    window = (_now() // RATE_WINDOW_SECONDS) * RATE_WINDOW_SECONDS
    cutoff = window - (RATE_RETENTION_WINDOWS * RATE_WINDOW_SECONDS)
    units = max(1, int(cost or 1))
    # Each HTTP request owns a separate SQLite connection.  A plain SELECT
    # followed by UPDATE lets simultaneous requests read the same old count,
    # then each write the same incremented value.  Begin the short
    # read-modify-write transaction with a reserved write lock so a limit is
    # a real per-account budget under concurrent requests, not a best effort.
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT count FROM account_rate WHERE username=? AND window_start=?",
            (username, window),
        ).fetchone()
        existing = int(row["count"] or 0) if row else 0
        count = existing + units
        if existing >= limit or count > limit:
            pruned = conn.execute(
                "DELETE FROM account_rate WHERE window_start < ?",
                (cutoff,),
            ).rowcount
            if pruned:
                conn.commit()
            else:
                conn.rollback()
            return False, "rate limit exceeded for tier %s (%d/min)" % (account.get("tier"), limit)
        conn.execute(
            "DELETE FROM account_rate WHERE window_start < ?",
            (cutoff,),
        )
        if row:
            conn.execute(
                "UPDATE account_rate SET count=? WHERE username=? AND window_start=?",
                (count, username, window),
            )
        else:
            conn.execute(
                "INSERT INTO account_rate(username, window_start, count) VALUES(?, ?, ?)",
                (username, window, count),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True, ""


# --- SaaS switches and monthly token metering ------------------------------
#
# SaaS mode is OFF by default (``saas_config.FEATURES`` all start False).  The
# switches live in ``saas_settings`` in this accounts database, so an operator
# turns one on per deployment; nothing here reads the environment.

# Fixed charge per chat request while ``usage_metering_enabled`` is on.  It is
# charged after request validation and chat-slot admission, before inference,
# because per-response token accounting does not exist yet; with metering off
# it is never charged.
CHAT_REQUEST_TOKEN_ESTIMATE = 500
_USAGE_PERIOD_SECONDS = 30 * 24 * 60 * 60


def saas_config(conn: sqlite3.Connection) -> SaaSConfig:
    """An immutable snapshot of this database's SaaS switches and tier limits."""
    init(conn)
    rows = conn.execute("SELECT key, value FROM saas_settings").fetchall()
    return SaaSConfig.from_rows((row[0], row[1]) for row in rows)


def set_saas_feature(conn: sqlite3.Connection, name: str, enabled: bool) -> SaaSConfig:
    """Turn one SaaS feature on or off; ``ValueError`` for an unknown feature."""
    init(conn)
    conn.execute(
        "INSERT OR REPLACE INTO saas_settings(key, value) VALUES(?, ?)",
        (feature_key(name), "1" if enabled else "0"),
    )
    conn.commit()
    return saas_config(conn)


def set_saas_tier_limit(conn: sqlite3.Connection, tier: str, limit: int) -> SaaSConfig:
    """Override one tier's monthly token limit; ``ValueError`` for an unusable tier or limit."""
    init(conn)
    conn.execute(
        "INSERT OR REPLACE INTO saas_settings(key, value) VALUES(?, ?)",
        (tier_limit_key(tier, limit), str(limit)),
    )
    conn.commit()
    return saas_config(conn)


def meter_usage(conn: sqlite3.Connection, account: dict | None, tokens: int) -> tuple[bool, str]:
    """Charge ``tokens`` to the account's monthly tier budget when SaaS metering is on.

    Never metered: callers with no account (key-only, local-open), admins
    signed in through a session, and ``unlimited`` accounts; and nobody at all
    while ``usage_metering_enabled`` is off.  An admin account's API key is
    metered like any other key: it carries no admin authority (``require``).
    The check and the charge are one ``BEGIN IMMEDIATE`` transaction,
    so concurrent requests cannot both spend the last of a budget, and a
    refused request is not charged.  A usage period is a fixed 30-day bucket.
    """
    if not account:
        return True, ""
    session_admin = account.get("role") == "admin" and not account.get("via_api_key")
    if session_admin or _has_dev_flag(account, "unlimited"):
        return True, ""
    config = saas_config(conn)
    if not config.is_feature_enabled("usage_metering_enabled"):
        return True, ""
    units = max(0, int(tokens or 0))
    if not units:
        return True, ""
    username = _username(account["username"])
    tier = str(account.get("tier") or "free")
    limit = config.get_tier_limit(tier)
    period = (_now() // _USAGE_PERIOD_SECONDS) * _USAGE_PERIOD_SECONDS
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT monthly_count, month_start FROM usage_stats WHERE username=?",
            (username,),
        ).fetchone()
        current = int(row[0] or 0) if row and row[1] == period else 0
        if current + units > limit:
            conn.rollback()
            return False, "monthly token limit exceeded for tier %s (%d tokens/month)" % (tier, limit)
        conn.execute(
            "INSERT INTO usage_stats(username, monthly_count, month_start) VALUES(?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET monthly_count=excluded.monthly_count, "
            "month_start=excluded.month_start",
            (username, current + units, period),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True, ""


# --- assigned, revocable API keys ------------------------------------------
#
# Only the HMAC of a key is stored (``_hash_token``); the key itself is shown
# once, by ``generate_api_key``.  Every function takes the owning username
# from its caller, which must have it from an authenticated session.

API_KEY_PREFIX = "sk-"
MAX_API_KEYS_PER_ACCOUNT = 10
_MAX_API_KEY_LENGTH = 128
# ``saas_settings`` row holding the lifetime of newly minted keys in seconds.
# Absent or 0: keys never expire (the default).
API_KEY_TTL_SETTING = "api_key_ttl_seconds"
# Upper bound on the key lifetime (10 years); keeps ``created + ttl`` far inside SQLite INTEGER.
MAX_API_KEY_TTL_SECONDS = 10 * 365 * 24 * 60 * 60


def set_api_key_ttl(conn: sqlite3.Connection, seconds: int) -> None:
    """Set the lifetime of keys minted from now on; 0 means they never expire.

    Keys already issued keep the expiry they were minted with.
    ``ValueError`` for anything but an integer from 0 to ``MAX_API_KEY_TTL_SECONDS``.
    """
    if type(seconds) is not int or seconds < 0:
        raise ValueError("api key ttl must be a non-negative integer")
    if seconds > MAX_API_KEY_TTL_SECONDS:
        raise ValueError(f"api key ttl must be at most {MAX_API_KEY_TTL_SECONDS} seconds")
    init(conn)
    conn.execute(
        "INSERT OR REPLACE INTO saas_settings(key, value) VALUES(?, ?)",
        (API_KEY_TTL_SETTING, str(seconds)),
    )
    conn.commit()


def issued_ttl_seconds(conn: sqlite3.Connection) -> int:
    """The lifetime in seconds of keys minted now; 0 means they never expire.

    Reads only: the caller has already initialised the schema.
    """
    row = conn.execute(
        "SELECT value FROM saas_settings WHERE key=?", (API_KEY_TTL_SETTING,)
    ).fetchone()
    try:
        seconds = int(str(row[0]).strip()) if row else 0
    except ValueError:  # an unparsable row is no TTL, like an absent one
        return 0
    return min(max(0, seconds), MAX_API_KEY_TTL_SECONDS)


@coordinated_account_mutation
def generate_api_key(conn: sqlite3.Connection, username: str) -> dict:
    """Mint a key for an existing account: ``{"key", "key_id", "created_ts", "expires_ts"}``.

    ``expires_ts`` is None unless ``API_KEY_TTL_SETTING`` sets a lifetime.
    The account's expired keys are deleted first, so they do not count
    against the limit.  ``ValueError`` for an unknown account or one already
    holding ``MAX_API_KEYS_PER_ACCOUNT`` live keys.
    """
    init(conn)
    username = _username(username)
    key = API_KEY_PREFIX + secrets.token_hex(24)
    key_id = secrets.token_hex(8)
    created = _now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM accounts WHERE username=?", (username,)).fetchone() is None:
            raise ValueError("unknown account")
        conn.execute(
            "DELETE FROM account_api_keys WHERE username=? AND expires_ts IS NOT NULL AND expires_ts <= ?",
            (username, created),
        )
        held = conn.execute(
            "SELECT COUNT(*) FROM account_api_keys WHERE username=?", (username,)
        ).fetchone()[0]
        if int(held) >= MAX_API_KEYS_PER_ACCOUNT:
            raise ValueError("api key limit reached")
        ttl = issued_ttl_seconds(conn)
        expires = created + ttl if ttl else None
        conn.execute(
            "INSERT INTO account_api_keys(key_id, username, key_hash, created_ts, expires_ts) "
            "VALUES(?, ?, ?, ?, ?)",
            (key_id, username, _hash_token(key), created, expires),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"key": key, "key_id": key_id, "created_ts": created, "expires_ts": expires}


@coordinated_account_mutation
def revoke_api_key(conn: sqlite3.Connection, username: str, key_id: str | None = None) -> int:
    """Revoke one of ``username``'s keys (``key_id``) or all of them; the number revoked."""
    init(conn)
    username = _username(username)
    if key_id is None:
        cursor = conn.execute("DELETE FROM account_api_keys WHERE username=?", (username,))
    else:
        cursor = conn.execute(
            "DELETE FROM account_api_keys WHERE username=? AND key_id=?", (username, str(key_id))
        )
    conn.commit()
    return int(cursor.rowcount or 0)


def list_api_keys(conn: sqlite3.Connection, username: str) -> list[dict]:
    """``username``'s keys, oldest first, as ``{"key_id", "created_ts", "expires_ts"}``.

    Never a key or its hash.  ``expires_ts`` is None for a key that never expires.
    """
    init(conn)
    username = _username(username)
    rows = conn.execute(
        "SELECT key_id, created_ts, expires_ts FROM account_api_keys WHERE username=? "
        "ORDER BY created_ts, key_id",
        (username,),
    ).fetchall()
    return [{"key_id": row[0], "created_ts": row[1], "expires_ts": row[2]} for row in rows]


def authenticate_api_key(conn: sqlite3.Connection, key: str) -> str | None:
    """The username owning ``key`` when it is live, unexpired and the account is not banned, else None."""
    if (type(key) is not str or not key.startswith(API_KEY_PREFIX)
            or len(key) > _MAX_API_KEY_LENGTH or any(not 33 <= ord(c) <= 126 for c in key)):
        return None
    init(conn)
    row = conn.execute(
        "SELECT k.username FROM account_api_keys AS k JOIN accounts AS a ON a.username = k.username "
        "WHERE k.key_hash=? AND COALESCE(a.banned, 0) = 0 "
        "AND (k.expires_ts IS NULL OR k.expires_ts > ?)",
        (_hash_token(key), _now()),
    ).fetchone()
    return row[0] if row else None


def api_key_account(conn: sqlite3.Connection, key: str) -> dict | None:
    """The public account (role, tier, dev_flags) a live ``key`` stands for, else None.

    None for a malformed, unknown, revoked or expired key and for a banned or
    deleted account, so the caller sees no difference between them.  The
    account is marked ``via_api_key=True``: :func:`require` then refuses it
    admin authority, while its tier, rate limit and metering still apply.
    """
    username = authenticate_api_key(conn, key)
    if username is None:
        return None
    try:
        account = public_account(conn, username)
    except ValueError:  # the account was deleted after the key lookup
        return None
    if account["banned"]:
        return None
    account["via_api_key"] = True
    return account
