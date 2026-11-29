"""``POST /v1/sonder/admin/saas``: read and write the SaaS settings.

The settings live in the accounts database's ``saas_settings`` table and are
read live by metering and key minting; this route is their only writer short
of editing SQLite.  An empty body reads; ``{"feature", "enabled"}``,
``{"tier", "limit"}`` and ``{"api_key_ttl_seconds"}`` write one setting each.
A body naming more than one setting, or any other key, is refused before
anything is written.
"""
from __future__ import annotations

from typing import Any

_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"feature", "enabled"}),
    frozenset({"tier", "limit"}),
    frozenset({"api_key_ttl_seconds"}),
)


def _snapshot(conn: Any, admin_auth: Any) -> dict[str, Any]:
    config = admin_auth.saas_config(conn)
    return {
        "ok": True,
        "features": dict(config.features),
        "tier_limits": dict(config.tier_limits),
        "api_key_ttl_seconds": int(admin_auth.issued_ttl_seconds(conn)),
    }


def _plan(req: dict[str, Any]) -> frozenset[str]:
    """The one setting group ``req`` names (empty for a read); ``ValueError`` otherwise."""
    keys = frozenset(req)
    known = frozenset().union(*_GROUPS)
    if keys - known:
        raise ValueError("unknown field: " + ", ".join(sorted(str(k) for k in keys - known)))
    touched = [group for group in _GROUPS if keys & group]
    if len(touched) > 1:
        raise ValueError("send one setting per request")
    if touched and keys != touched[0]:
        raise ValueError("missing field: " + ", ".join(sorted(touched[0] - keys)))
    return touched[0] if touched else frozenset()


def _apply(conn: Any, admin_auth: Any, req: dict[str, Any]) -> None:
    group = _plan(req)
    if "feature" in group:
        enabled = req["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        admin_auth.set_saas_feature(conn, req["feature"], enabled)
    elif "tier" in group:
        admin_auth.set_saas_tier_limit(conn, req["tier"], req["limit"])
    elif group:
        admin_auth.set_api_key_ttl(conn, req["api_key_ttl_seconds"])


def handle_saas_admin(
    handler: Any, serve_mod: Any, req: dict[str, Any], context: dict[str, Any],
) -> None:
    """Admin-only read/write of the SaaS settings; ``400`` for an unusable body."""
    if not context["authorized"]:
        handler._send_auth_error()
        return
    ok, msg = serve_mod.admin_auth.require(context["account"], "admin")
    if not ok:
        handler._send_json_payload({"ok": False, "message": msg}, status=403)
        return
    admin_auth = serve_mod.admin_auth
    conn = serve_mod.server._open_db()
    try:
        try:
            _apply(conn, admin_auth, req)
        except ValueError as error:
            handler._send_json_payload(
                {"error": {"message": str(error), "type": "invalid_request"}},
                status=400,
            )
            return
        payload = _snapshot(conn, admin_auth)
    finally:
        conn.close()
    handler._send_json_payload(payload)


__all__ = ["handle_saas_admin"]
