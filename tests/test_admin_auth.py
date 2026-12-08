import threading

import pytest

import admin_auth
import memory_store


def test_revoke_session_only_revokes_exact_login_and_survives_reopen(tmp_path):
    path = str(tmp_path / 'accounts.sqlite')
    conn = memory_store.connect(path)
    try:
        admin_auth.register(conn, 'owner', 'password123')
        first, _ = admin_auth.login(conn, 'owner', 'password123')
        second, _ = admin_auth.login(conn, 'owner', 'password123')
        assert admin_auth.revoke_session(conn, first) is None
        assert admin_auth.revoke_session(conn, first) is None
        assert admin_auth.revoke_session(conn, 'unknown-session') is None
    finally:
        conn.close()
    conn = memory_store.connect(path)
    try:
        assert admin_auth.authenticate(conn, first) is None
        assert admin_auth.authenticate(conn, second)['username'] == 'owner'
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, first, 'password123')
        assert conn.execute('SELECT COUNT(*) FROM account_sessions').fetchone()[0] == 2
    finally:
        conn.close()


def test_revoke_session_preserves_caller_transaction():
    conn = memory_store.connect(':memory:')
    try:
        admin_auth.register(conn, 'owner', 'password123')
        token, _ = admin_auth.login(conn, 'owner', 'password123')
        conn.execute("UPDATE accounts SET tier='pro' WHERE username='owner'")
        with pytest.raises(PermissionError, match='idle owned connection'):
            admin_auth.revoke_session(conn, token)
        assert conn.in_transaction
        conn.rollback()
        assert admin_auth.authenticate(conn, token) is not None
        assert admin_auth.public_account(conn, 'owner')['tier'] == 'free'
    finally:
        conn.close()


def test_first_registered_account_becomes_admin():
    conn = memory_store.connect(":memory:")
    account = admin_auth.register(conn, "Owner", "password123")

    assert account["username"] == "owner"
    assert account["role"] == "admin"


def test_login_returns_authenticatable_token():
    conn = memory_store.connect(":memory:")
    admin_auth.register(conn, "user1", "password123")

    token, account = admin_auth.login(conn, "user1", "password123")

    assert token
    assert account["username"] == "user1"
    assert admin_auth.authenticate(conn, token)["username"] == "user1"


def test_session_reauthentication_checks_password_without_minting_login_token():
    conn = memory_store.connect(':memory:')
    try:
        admin_auth.register(conn, 'owner', 'password123')
        token, expected = admin_auth.login(conn, 'owner', 'password123')
        before = [tuple(row) for row in conn.execute('SELECT * FROM account_sessions')]
        account = admin_auth.reauthenticate(conn, token, 'password123')
        assert account == expected
        assert not any('password' in key or 'token' in key for key in account)
        assert [tuple(row) for row in conn.execute('SELECT * FROM account_sessions')] == before
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, token, 'wrong-password')
        assert admin_auth.authenticate(conn, token) is not None
    finally:
        conn.close()


def test_session_reauthentication_refuses_revoked_or_expired_session():
    conn = memory_store.connect(':memory:')
    try:
        admin_auth.register(conn, 'owner', 'password123')
        token, _ = admin_auth.login(conn, 'owner', 'password123')
        conn.execute('UPDATE account_sessions SET expires_ts=?', (admin_auth._now(),))
        conn.commit()
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, token, 'password123')
        token, _ = admin_auth.login(conn, 'owner', 'password123')
        admin_auth.set_account(conn, 'owner', banned=True)
        admin_auth.set_account(conn, 'owner', banned=False)
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, token, 'password123')
    finally:
        conn.close()


def test_session_reauthentication_preserves_caller_transaction():
    conn = memory_store.connect(':memory:')
    try:
        admin_auth.register(conn, 'owner', 'password123')
        token, _ = admin_auth.login(conn, 'owner', 'password123')
        conn.execute("UPDATE accounts SET tier='pro' WHERE username='owner'")
        with pytest.raises(PermissionError, match='idle owned connection'):
            admin_auth.reauthenticate(conn, token, 'password123')
        assert conn.in_transaction
        conn.rollback()
        assert admin_auth.public_account(conn, 'owner')['tier'] == 'free'
    finally:
        conn.close()


def test_session_reauthentication_returns_live_role_and_checks_expiry_after_hash(monkeypatch):
    conn = memory_store.connect(':memory:')
    try:
        admin_auth.register(conn, 'owner', 'password123')
        token, _ = admin_auth.login(conn, 'owner', 'password123')
        admin_auth.set_account(conn, 'owner', role='user')
        assert admin_auth.reauthenticate(conn, token, 'password123')['role'] == 'user'
        now = admin_auth._now()
        conn.execute('UPDATE account_sessions SET expires_ts=?', (now + 1,))
        conn.commit()
        clock = [now]
        hash_password = admin_auth._hash_password
        def delayed_hash(*args):
            result = hash_password(*args)
            clock[0] += 2
            return result
        monkeypatch.setattr(admin_auth, '_now', lambda: clock[0])
        monkeypatch.setattr(admin_auth, '_hash_password', delayed_hash)
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, token, 'password123')
        assert not conn.in_transaction
    finally:
        conn.close()


def test_banned_account_cannot_login_or_authenticate():
    conn = memory_store.connect(":memory:")
    admin_auth.register(conn, "user1", "password123")
    token, _ = admin_auth.login(conn, "user1", "password123")
    admin_auth.set_account(conn, "user1", banned=True)

    assert admin_auth.authenticate(conn, token) is None
    with pytest.raises(PermissionError):
        admin_auth.login(conn, "user1", "password123")


def test_ban_revokes_existing_sessions_even_after_unban():
    conn = memory_store.connect(":memory:")
    admin_auth.register(conn, "user1", "password123")
    token, _ = admin_auth.login(conn, "user1", "password123")

    admin_auth.set_account(conn, "user1", banned=True)
    admin_auth.set_account(conn, "user1", banned=False)

    # Unbanning permits a new login, but it must never revive a bearer token
    # issued before the administrative ban.
    assert admin_auth.authenticate(conn, token) is None
    fresh_token, account = admin_auth.login(conn, "user1", "password123")
    assert fresh_token != token
    assert account["username"] == "user1"
    assert admin_auth.authenticate(conn, fresh_token)["username"] == "user1"


def test_ban_committed_during_password_check_blocks_session_issuance(monkeypatch, tmp_path):
    """A ban from another process between login's row read and its insert wins.

    The in-process account lock cannot serialize a second process (an MCP
    server beside ``serve``), so the ban is committed on a separate
    connection while login is still verifying the password.
    """
    path = str(tmp_path / "accounts.sqlite")
    conn = memory_store.connect(path)
    other = memory_store.connect(path)
    try:
        admin_auth.register(conn, "user1", "password123")
        real_verify = admin_auth._verify_password

        def verify_then_ban_elsewhere(password, salt, digest):
            matched = real_verify(password, salt, digest)
            other.execute("UPDATE accounts SET banned=1 WHERE username='user1'")
            other.execute(
                "UPDATE account_sessions SET revoked=1 WHERE username='user1' AND revoked=0"
            )
            other.commit()
            return matched

        monkeypatch.setattr(admin_auth, "_verify_password", verify_then_ban_elsewhere)
        with pytest.raises(PermissionError, match="banned"):
            admin_auth.login(conn, "user1", "password123")
        live = conn.execute(
            "SELECT COUNT(*) FROM account_sessions WHERE username='user1' AND revoked=0"
        ).fetchone()[0]
        assert live == 0
        assert not conn.in_transaction
    finally:
        other.close()
        conn.close()


def test_rate_limit_blocks_free_tier_after_limit():
    conn = memory_store.connect(":memory:")
    account = admin_auth.register(conn, "user1", "password123")

    ok, msg = admin_auth.rate_limit(conn, account, cost=admin_auth.DEFAULT_RATE_LIMIT + 1)

    assert ok is False
    assert "rate limit" in msg


def test_rate_limit_is_atomic_across_concurrent_connections(monkeypatch, tmp_path):
    """Concurrent HTTP connections cannot each admit the same final slot."""
    path = str(tmp_path / "accounts.db")
    initial = memory_store.connect(path)
    account = admin_auth.register(initial, "user1", "password123")
    initial.close()
    monkeypatch.setattr(admin_auth, "_now", lambda: 1_700_000_000)

    attempts = admin_auth.DEFAULT_RATE_LIMIT + 12
    barrier = threading.Barrier(attempts)
    outcomes = []
    outcome_lock = threading.Lock()

    def attempt():
        conn = memory_store.connect(path)
        try:
            barrier.wait()
            outcome = admin_auth.rate_limit(conn, account)
            with outcome_lock:
                outcomes.append(outcome)
        finally:
            conn.close()

    workers = [threading.Thread(target=attempt) for _ in range(attempts)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    assert len(outcomes) == attempts
    assert sum(ok for ok, _message in outcomes) == admin_auth.DEFAULT_RATE_LIMIT
    check = memory_store.connect(path)
    try:
        row = check.execute(
            "SELECT count FROM account_rate WHERE username=?",
            (account["username"],),
        ).fetchone()
        assert row["count"] == admin_auth.DEFAULT_RATE_LIMIT
    finally:
        check.close()


def test_public_bootstrap_requires_secret_and_is_one_use(monkeypatch):
    secret = "bootstrap-secret-123456"
    monkeypatch.setenv("SONDER_BOOTSTRAP_SECRET", secret)
    conn = memory_store.connect(":memory:")

    with pytest.raises(PermissionError):
        admin_auth.register(
            conn, "owner", "password123", trusted_local=False
        )
    account = admin_auth.register(
        conn,
        "owner",
        "password123",
        trusted_local=False,
        bootstrap_secret=secret,
    )
    assert account["role"] == "admin"
    with pytest.raises(PermissionError):
        admin_auth.register(
            conn,
            "other",
            "password123",
            trusted_local=False,
            bootstrap_secret=secret,
        )


def test_concurrent_bootstrap_creates_exactly_one_admin(monkeypatch, tmp_path):
    secret = "bootstrap-secret-123456"
    monkeypatch.setenv("SONDER_BOOTSTRAP_SECRET", secret)
    path = str(tmp_path / "concurrent.db")
    initial = memory_store.connect(path)
    admin_auth.init(initial)
    initial.close()
    barrier = threading.Barrier(2)
    results = []

    def bootstrap(username):
        conn = memory_store.connect(path)
        barrier.wait()
        try:
            account = admin_auth.register(
                conn,
                username,
                "password123",
                trusted_local=False,
                bootstrap_secret=secret,
            )
            results.append(("ok", account["role"]))
        except PermissionError:
            results.append(("denied", None))
        finally:
            conn.close()

    threads = [
        threading.Thread(target=bootstrap, args=("owner1",)),
        threading.Thread(target=bootstrap, args=("owner2",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(result[0] for result in results) == ["denied", "ok"]
    check = memory_store.connect(path)
    assert admin_auth.account_count(check) == 1
    assert admin_auth.list_accounts(check)[0]["role"] == "admin"
    check.close()


@pytest.mark.parametrize("username", ["ab", "u" * 129, "bad\x00name", 123])
def test_registration_rejects_unbounded_or_nonprintable_usernames(username):
    conn = memory_store.connect(":memory:")
    with pytest.raises(ValueError, match="username"):
        admin_auth.register(conn, username, "password123")


@pytest.mark.parametrize("username", [
    "account:" + "0" * 64,
    "ACCOUNT:" + "ab" * 32,
    "  account:alice",
    "account:",
])
def test_m01_02_registration_rejects_built_principal_prefix(username):
    """A username spelled like a built ``account:<sha256>`` principal is refused."""
    conn = memory_store.connect(":memory:")
    with pytest.raises(ValueError, match="username must not start with"):
        admin_auth.register(conn, username, "password123")
    assert admin_auth.account_count(conn) == 0
    # The prefix is reserved only at the start: an ordinary name may contain it.
    admin_auth.register(conn, "my-account:alice", "password123")
    assert admin_auth.account_count(conn) == 1


def test_registration_and_login_bound_password_work():
    conn = memory_store.connect(":memory:")
    admin_auth.register(conn, "bounded-user", "p" * admin_auth.MAX_PASSWORD_CHARS)
    token, account = admin_auth.login(
        conn, "bounded-user", "p" * admin_auth.MAX_PASSWORD_CHARS,
    )
    assert token and account["username"] == "bounded-user"
    with pytest.raises(ValueError, match="invalid username or password"):
        admin_auth.login(
            conn, "bounded-user", "p" * (admin_auth.MAX_PASSWORD_CHARS + 1),
        )


def test_l03_new_passwords_use_scrypt_format_and_verify():
    import hashlib

    conn = memory_store.connect(":memory:")
    try:
        admin_auth.register(conn, "scrypt_user", "Correct-Horse-42!")
        row = conn.execute(
            "SELECT password_salt, password_hash FROM accounts WHERE username='scrypt_user'"
        ).fetchone()
        assert row is not None
        stored_hash = row["password_hash"]
        parts = stored_hash.split("$")
        assert len(parts) == 6
        assert parts[:4] == ["scrypt", "16384", "8", "1"]
        salt_hex, hash_hex = parts[4], parts[5]
        assert salt_hex == row["password_salt"]
        expected = hashlib.scrypt(
            b"Correct-Horse-42!",
            salt=salt_hex.encode("utf-8"),
            n=16384,
            r=8,
            p=1,
            maxmem=64 * 1024 * 1024,
            dklen=32,
        ).hex()
        assert hash_hex == expected

        token, account = admin_auth.login(conn, "scrypt_user", "Correct-Horse-42!")
        assert token and account["username"] == "scrypt_user"
        assert admin_auth.reauthenticate(conn, token, "Correct-Horse-42!")["username"] == "scrypt_user"

        with pytest.raises(ValueError, match="invalid username or password"):
            admin_auth.login(conn, "scrypt_user", "Wrong-Password-99!")
        with pytest.raises(PermissionError):
            admin_auth.reauthenticate(conn, token, "Wrong-Password-99!")
    finally:
        conn.close()


def test_l03_legacy_pbkdf2_hashes_remain_verifiable():
    import hashlib

    conn = memory_store.connect(":memory:")
    try:
        admin_auth.init(conn)
        salt = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        raw_digest = hashlib.pbkdf2_hmac(
            "sha256", b"LegacyPass#123", salt.encode("utf-8"), 120_000,
        ).hex()
        # 1. Explicit pbkdf2_sha256$<iters>$<salt>$<hash> format
        conn.execute(
            "INSERT INTO accounts(username, password_salt, password_hash, role, created_ts) "
            "VALUES(?, ?, ?, 'user', 1)",
            ("legacy_prefixed", salt, f"pbkdf2_sha256$120000${salt}${raw_digest}"),
        )
        # 2. Explicit pbkdf2_sha256$<salt>$<hash> format (default iterations)
        conn.execute(
            "INSERT INTO accounts(username, password_salt, password_hash, role, created_ts) "
            "VALUES(?, ?, ?, 'user', 1)",
            ("legacy_short", salt, f"pbkdf2_sha256${salt}${raw_digest}"),
        )
        # 3. Unprefixed legacy PBKDF2-HMAC-SHA256 hex row
        conn.execute(
            "INSERT INTO accounts(username, password_salt, password_hash, role, created_ts) "
            "VALUES(?, ?, ?, 'user', 1)",
            ("legacy_raw", salt, raw_digest),
        )
        conn.commit()

        for username in ("legacy_prefixed", "legacy_short", "legacy_raw"):
            token, acc = admin_auth.login(conn, username, "LegacyPass#123")
            assert token and acc["username"] == username
            assert admin_auth.reauthenticate(conn, token, "LegacyPass#123")["username"] == username
            with pytest.raises(ValueError, match="invalid username or password"):
                admin_auth.login(conn, username, "WrongLegacy#999")
            with pytest.raises(PermissionError):
                admin_auth.reauthenticate(conn, token, "WrongLegacy#999")
    finally:
        conn.close()


def test_rate_limit_prunes_expired_windows_and_skips_writes_when_over_limit(monkeypatch):
    conn = memory_store.connect(":memory:")
    try:
        alice = admin_auth.register(conn, "alice", "password123")
        bob = admin_auth.register(conn, "bob", "password123")
        now = [1_700_000_000]
        monkeypatch.setattr(admin_auth, "_now", lambda: now[0])

        # Record historical rate buckets for alice and bob in earlier minutes.
        assert admin_auth.rate_limit(conn, alice) == (True, "")
        assert admin_auth.rate_limit(conn, bob) == (True, "")
        now[0] += admin_auth.RATE_WINDOW_SECONDS * 10

        # Advancing past retention window prunes old account_rate buckets.
        assert admin_auth.rate_limit(conn, alice) == (True, "")
        windows = [
            row["window_start"]
            for row in conn.execute("SELECT window_start FROM account_rate").fetchall()
        ]
        current_window = (now[0] // admin_auth.RATE_WINDOW_SECONDS) * admin_auth.RATE_WINDOW_SECONDS
        assert windows == [current_window]

        # Fill alice up to DEFAULT_RATE_LIMIT, then confirm rejected calls do not write.
        assert admin_auth.rate_limit(
            conn, alice, cost=admin_auth.DEFAULT_RATE_LIMIT - 1
        ) == (True, "")
        for _ in range(5):
            ok, msg = admin_auth.rate_limit(conn, alice)
            assert ok is False
            assert "rate limit" in msg
        count = conn.execute(
            "SELECT count FROM account_rate WHERE username=? AND window_start=?",
            (alice["username"], current_window),
        ).fetchone()["count"]
        assert count == admin_auth.DEFAULT_RATE_LIMIT
    finally:
        conn.close()


def test_login_prunes_expired_and_old_revoked_sessions(monkeypatch):
    conn = memory_store.connect(":memory:")
    try:
        now = [1_700_000_000]
        monkeypatch.setattr(admin_auth, "_now", lambda: now[0])
        admin_auth.register(conn, "alice", "password123")

        # 1. Session that will expire naturally.
        expired_tok, _ = admin_auth.login(conn, "alice", "password123")
        now[0] += admin_auth.SESSION_TTL_SECONDS + 60
        # 2. Session revoked past grace period (still well before SESSION_TTL_SECONDS).
        old_revoked_tok, _ = admin_auth.login(conn, "alice", "password123")
        admin_auth.revoke_session(conn, old_revoked_tok)
        now[0] += admin_auth.SESSION_REVOKED_GRACE_SECONDS + 60
        # 3. Recently revoked session within grace period before logging in again.
        recent_revoked_tok, _ = admin_auth.login(conn, "alice", "password123")
        admin_auth.revoke_session(conn, recent_revoked_tok)

        live_tok, _ = admin_auth.login(conn, "alice", "password123")
        hashes = {
            row["token_hash"]
            for row in conn.execute("SELECT token_hash FROM account_sessions").fetchall()
        }
        assert admin_auth._hash_token(expired_tok) not in hashes
        assert admin_auth._hash_token(old_revoked_tok) not in hashes
        assert admin_auth._hash_token(recent_revoked_tok) in hashes
        assert admin_auth._hash_token(live_tok) in hashes
    finally:
        conn.close()


@pytest.mark.parametrize("bad_conn", [object(), None, "accounts.db"])
def test_billing_fails_closed_on_a_connection_that_cannot_execute(bad_conn):
    """A wrong connection type is a bug, never an unlimited, unmetered account."""
    account = {"username": "alice", "role": "user", "tier": "free", "dev_flags": ""}
    with pytest.raises(AttributeError):
        admin_auth.rate_limit(bad_conn, account)
    with pytest.raises(AttributeError):
        admin_auth.meter_usage(bad_conn, account, admin_auth.CHAT_REQUEST_TOKEN_ESTIMATE)


def test_login_prune_keeps_a_session_authenticate_still_accepts(monkeypatch):
    """Prune and authenticate share one expiry rule: ``expires_ts < now`` is expired."""
    conn = memory_store.connect(":memory:")
    try:
        now = [1_700_000_000]
        monkeypatch.setattr(admin_auth, "_now", lambda: now[0])
        admin_auth.register(conn, "alice", "password123")
        boundary_tok, _ = admin_auth.login(conn, "alice", "password123")
        now[0] += admin_auth.SESSION_TTL_SECONDS  # expires_ts == now: still live
        assert admin_auth.authenticate(conn, boundary_tok)["username"] == "alice"
        admin_auth.login(conn, "alice", "password123")
        assert admin_auth.authenticate(conn, boundary_tok)["username"] == "alice"
        now[0] += 1
        admin_auth.login(conn, "alice", "password123")
        assert admin_auth.authenticate(conn, boundary_tok) is None
        hashes = {
            row["token_hash"]
            for row in conn.execute("SELECT token_hash FROM account_sessions").fetchall()
        }
        assert admin_auth._hash_token(boundary_tok) not in hashes
    finally:
        conn.close()


def test_session_prune_statements_use_an_index(monkeypatch):
    conn = memory_store.connect(":memory:")
    try:
        admin_auth.init(conn)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        monkeypatch.setattr(admin_auth, "_now", lambda: 1_700_000_000)
        admin_auth.register(conn, "alice", "password123")
        admin_auth.login(conn, "alice", "password123")
        conn.set_trace_callback(None)
        prunes = [s for s in statements if s.lstrip().upper().startswith("DELETE FROM ACCOUNT_SESSIONS")]
        assert prunes, statements
        for statement in prunes:
            plan = " ".join(
                str(row[-1]) for row in conn.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
            )
            assert "USING INDEX" in plan or "USING COVERING INDEX" in plan, (statement, plan)
            assert "SCAN account_sessions" not in plan, (statement, plan)
    finally:
        conn.close()
