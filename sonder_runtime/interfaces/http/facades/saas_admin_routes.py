"""``POST /v1/sonder/admin/saas``: read and write the SaaS settings.

The settings live in the accounts database's ``saas_settings`` table and are
read live by metering and key minting; this route is their only writer short
of editing SQLite.  An empty body reads; ``{"feature", "enabled"}``,
``{"tier", "limit"}`` and ``{"api_key_ttl_seconds"}`` write one setting each.
"""
from __future__ import annotations

from typing import Any


def _snapshot(conn: Any, admin_auth: Any) -> dict[str, Any]:
    config = admin_auth.saas_config(conn)
    return {
        "ok": True,
        "features": dict(config.features),
        "tier_limits": dict(config.tier_limits),
        "api_key_ttl_seconds": int(admin_auth._api_key_ttl(conn)),
    }


def _apply(conn: Any, admin_auth: Any, req: dict[str, Any]) -> None:
    if "feature" in req or "enabled" in req:
        enabled = req.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        admin_auth.set_saas_feature(conn, req.get("feature"), enabled)
    if "tier" in req or "limit" in req:
        admin_auth.set_saas_tier_limit(conn, req.get("tier"), req.get("limit"))
    if "api_key_ttl_seconds" in req:
        admin_auth.set_api_key_ttl(conn, req["api_key_ttl_seconds"])


def handle_saas_admin(
    handler: Any, serve_mod: Any, req: dict[str, Any], context: dict[str, Any],
) -> None:
    """Admin-only read/write of the SaaS settings; ``400`` for an unusable value."""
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
