"""``POST /v1/sonder/admin/saas`` is the writer for the SaaS settings, through the real handler."""
from __future__ import annotations

import json

import pytest

import admin_auth
import sonder_runtime.interfaces.http.serve as ts
from sonder_runtime.application.config.saas_config import FEATURES
from tests import test_api_key_http_auth as _keys
from tests import test_app_control_http as _wire
from tests.test_serve_auth import _request

# Fixtures re-exported by assignment (as test_api_key_http_auth does), so pytest finds them here.
control = _wire.control
served = _keys.served
DEPLOYMENT_KEY = _keys.DEPLOYMENT_KEY
_both_mode = _keys._both_mode
_chat = _keys._chat
_control = _keys._control
_with_db = _keys._with_db

pytestmark = pytest.mark.unit

ROUTE = "/v1/sonder/admin/saas"
EXPECT_KEY_STATUS = 403
EXPECT_BARE_STATUS = 401
TOKENS = admin_auth.CHAT_REQUEST_TOKEN_ESTIMATE


def _saas(port, headers, payload=None):
    body = json.dumps(payload if payload is not None else {}).encode()
    status, _, raw = _request(port, "POST", ROUTE, body=body,
                              headers={"Content-Type": "application/json", **headers})
    return status, json.loads(raw)


def _bob_key(open_db):
    def mint(conn):
        admin_auth.register(conn, "bob", "bob-password", trusted_local=True)
        return admin_auth.generate_api_key(conn, "bob")["key"]
    return _with_db(open_db, mint)


def test_only_the_usage_metering_switch_exists():
    assert FEATURES == ("usage_metering_enabled",)


def test_empty_body_reads_the_defaults(served):
    port, admin_token, _, _ = served
    status, body = _saas(port, _both_mode(admin_token))
    assert status == 200, body
    assert body["features"] == {"usage_metering_enabled": False}
    assert body["tier_limits"]["free"] == 50000
    assert body["api_key_ttl_seconds"] == 0


def test_enabling_metering_charges_and_then_refuses_a_chat_past_the_limit(served):
    port, admin_token, open_db, _ = served
    bob = _both_mode(_bob_key(open_db))
    for _ in range(3):  # metering off: never refused
        assert _chat(port, bob)[0] == 200

    status, body = _saas(port, _both_mode(admin_token),
                         {"feature": "usage_metering_enabled", "enabled": True})
    assert status == 200 and body["features"]["usage_metering_enabled"] is True
    status, body = _saas(port, _both_mode(admin_token), {"tier": "free", "limit": TOKENS})
    assert status == 200 and body["tier_limits"]["free"] == TOKENS

    assert _chat(port, bob)[0] == 200
    status, body = _chat(port, bob)
    assert status == 429 and "monthly token limit" in body["error"]["message"]
    used = _with_db(open_db, lambda c: c.execute(
        "SELECT monthly_count FROM usage_stats WHERE username='bob'").fetchone()[0])
    assert used == TOKENS


def test_ttl_write_gives_new_keys_an_expiry(served):
    port, admin_token, open_db, _ = served
    status, body = _saas(port, _both_mode(admin_token), {"api_key_ttl_seconds": 3600})
    assert status == 200 and body["api_key_ttl_seconds"] == 3600

    def mint(conn):
        admin_auth.register(conn, "carol", "carol-password", trusted_local=True)
        return admin_auth.generate_api_key(conn, "carol")["expires_ts"]
    assert _with_db(open_db, mint) is not None


def test_a_non_admin_session_is_refused(served):
    port, _, open_db, _ = served

    def login(conn):
        admin_auth.register(conn, "dave", "dave-password", trusted_local=True)
        return admin_auth.login(conn, "dave", "dave-password")[0]
    token = _with_db(open_db, login)
    status, _ = _saas(port, _both_mode(token), {"feature": "usage_metering_enabled", "enabled": True})
    assert status == 403
    assert _saas(port, _both_mode(token))[0] == 403
    assert _with_db(open_db, lambda c: admin_auth.saas_config(c).is_feature_enabled(
        "usage_metering_enabled")) is False


def test_an_admin_accounts_api_key_is_refused(served):
    port, admin_token, open_db, _ = served
    key = _control(port, "api-keys/generate", admin_token)[1]["key"]
    status, _ = _saas(port, _both_mode(key), {"feature": "usage_metering_enabled", "enabled": True})
    assert status == EXPECT_KEY_STATUS
    assert _with_db(open_db, lambda c: admin_auth.saas_config(c).is_feature_enabled(
        "usage_metering_enabled")) is False


def test_the_bare_deployment_key_is_refused(served):
    port, _, _, _ = served
    assert _saas(port, {"Authorization": "Bearer " + DEPLOYMENT_KEY})[0] == EXPECT_BARE_STATUS


@pytest.mark.parametrize("payload", [
    {"feature": "enterprise_tier_enabled", "enabled": True},
    {"feature": "usage_metering_enabled", "enabled": "yes"},
    {"tier": "free", "limit": -1},
    {"tier": "free", "limit": True},
    {"tier": "bad tier", "limit": 5},
    {"api_key_ttl_seconds": -5},
    {"api_key_ttl_seconds": "3600"},
    {"api_key_ttl_seconds": 10**19},
    {"api_key_ttl_seconds": admin_auth.MAX_API_KEY_TTL_SECONDS + 1},
    {"api_key_ttl": 5},
    {"feature": "usage_metering_enabled"},
    {"tier": "free"},
], ids=repr)
def test_unusable_values_are_a_400(served, payload):
    port, admin_token, _, _ = served
    status, body = _saas(port, _both_mode(admin_token), payload)
    assert status == 400 and body["error"]["type"] == "invalid_request"


def test_the_largest_allowed_ttl_still_mints_keys(served):
    port, admin_token, open_db, _ = served
    cap = admin_auth.MAX_API_KEY_TTL_SECONDS
    status, body = _saas(port, _both_mode(admin_token), {"api_key_ttl_seconds": cap})
    assert status == 200 and body["api_key_ttl_seconds"] == cap
    assert _control(port, "api-keys/generate", admin_token)[0] == 200


@pytest.mark.parametrize("payload", [
    {"feature": "usage_metering_enabled", "enabled": True, "tier": "bad tier", "limit": 5},
    {"feature": "usage_metering_enabled", "enabled": True, "api_key_ttl_seconds": -1},
    {"tier": "free", "limit": 7, "api_key_ttl_seconds": 10**19},
    {"feature": "usage_metering_enabled", "enabled": True, "api_key_ttl": 5},
], ids=repr)
def test_a_mixed_body_is_a_400_and_nothing_changes(served, payload):
    port, admin_token, open_db, _ = served
    status, _ = _saas(port, _both_mode(admin_token), payload)
    assert status == 400
    status, body = _saas(port, _both_mode(admin_token))
    assert body["features"] == {"usage_metering_enabled": False}
    assert body["tier_limits"]["free"] == 50000 and body["api_key_ttl_seconds"] == 0


def test_local_open_has_no_admin_authority(served, monkeypatch):
    port, _, open_db, _ = served
    monkeypatch.setattr(ts, "API_KEY", "")
    monkeypatch.setattr(ts, "AUTH_MODE", "local-open")
    status, body = _saas(port, {}, {"feature": "usage_metering_enabled", "enabled": True})
    assert status == 403, body
    assert _with_db(open_db, lambda c: admin_auth.saas_config(c).is_feature_enabled(
        "usage_metering_enabled")) is False
