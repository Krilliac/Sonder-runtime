import asyncio
from contextvars import copy_context
import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
import pytest
import admin_auth
from sonder_runtime.bootstrap.app_control_http import AppControlBinding
from sonder_runtime.platform.config import SonderConfig, FeaturesConfig
from sonder_runtime.platform.app_control_config import AppControlConfig
from sonder_runtime.adapters.security.control_plane_paths import (
    ControlPlaneInventory,
    ControlPlanePaths,
    live_control_plane_inventory,
)

# Hang guard only: no test here expects a client timeout, and loaded runners can stall a loopback reply.
_HTTP_HANG_GUARD_S = 30


def _reset_test_wire_admission():
    """Keep independent loopback-server fixtures out of one peer rate window."""
    from sonder_runtime.interfaces.http import app_control as wire
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle

    with wire._LOCK:
        assert not wire._ACTIVE
        wire._RATE.clear()
        wire._GLOBAL_RATE[:] = [0, 0.0]
        wire._RECENT_OK.clear()
    lifecycle = sonder_lifecycle.get()
    with lifecycle._auth_lock:
        lifecycle._auth_buckets.clear()


@pytest.fixture
def control(tmp_path, monkeypatch):
    _reset_test_wire_admission()
    monkeypatch.setenv("SONDER_AUTH_SECRET", "strong-test-key-" + "a" * 48)
    private = tmp_path / "private"
    from sonder_runtime.application.compute_fabric.artifact_spool import (
        PrivateDirectoryAnchor,
    )

    with PrivateDirectoryAnchor.open_base(private):
        pass
    root = tmp_path / "workspace"
    root.mkdir()
    db = private / "accounts.db"
    fleet = private / "fleet.db"
    catalog = private / "catalog.json"

    def account_open():
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        return conn

    conn = account_open()
    admin_auth.register(conn, "alice", "test-password", role="admin")
    token, _ = admin_auth.login(conn, "alice", "test-password")
    conn.close()
    entry = dict(
        grant_id="grant1",
        revision=1,
        project="project1",
        accounts=["alice"],
        role="admin",
        roots=[str(root)],
        tools=["read_file"],
        allow_cloud=False,
        allow_remote=False,
        expires_at=time.time() + 7200,
    )
    catalog.write_text(json.dumps(dict(version=1, grants=[entry])), encoding="utf8")
    catalog.chmod(0o600)
    base = SonderConfig()
    config = replace(
        base,
        features=FeaturesConfig(host_control=True),
        state=replace(base.state, workspace_roots=(str(root),)),
        server=replace(base.server, host="127.0.0.1", auth_mode="both"),
        secrets=replace(base.secrets, api_key="deployment-key"),
        app_control=AppControlConfig(
            enabled=True,
            runtime_id="runtime-test-1",
            catalog_file=str(catalog),
            allow_numeric_loopback_native=True,
        ),
    )
    state = {"config": config}
    binding = AppControlBinding(
        lambda: state["config"],
        account_open=account_open,
        account_path=lambda: db,
        fleet_path=lambda: fleet,
        private_inventory=lambda: live_control_plane_inventory(
            additional=lambda: ControlPlanePaths(
                databases=(db, fleet), files=(catalog,)
            )
        ),
    )
    binding.start()
    yield binding, token, state, account_open, catalog, entry
    _reset_test_wire_admission()


def invoke(binding, token, action, payload, control_token=""):
    result = []
    binding.perform(
        action,
        payload,
        account_token=token,
        control_token=control_token,
        publish=lambda status, body: result.append((status, body)),
    )
    return result[0]


def test_private_inventory_scope_is_issuer_owned_and_defensively_snapshotted(
    control, monkeypatch
):
    """A forged or captured raw inventory cannot enter the issuer-owned scope."""
    binding, _, _, _, catalog, _ = control
    db = Path(binding._account_path())
    fleet = Path(binding._fleet_path())
    workspace = Path(binding._config_provider().state.workspace_roots[0])
    monkeypatch.setenv("SONDER_SYSTEM_PROFILE", str(workspace / "profile.md"))
    # This is the real control-plane/model-root fence that the rejected public
    # scope could bypass with an inventory stripped of admission directories.
    with pytest.raises(PermissionError, match="overlaps model workspace"):
        binding._inventory().require_disjoint((workspace,))
    forged = ControlPlaneInventory(
        frozenset((db, fleet, catalog)), (), (), (), ()
    )
    assert not hasattr(binding, "private_inventory_scope")
    with pytest.raises(AttributeError):
        binding.private_inventory_scope(forged)
    with pytest.raises(TypeError):
        binding._private_inventory_scope(forged)
    with pytest.raises(TypeError):
        binding._private(inventory=forged)
    monkeypatch.delenv("SONDER_SYSTEM_PROFILE")
    with binding._private_inventory_scope():
        exposed = binding._private()
        object.__setattr__(exposed, "admission_directories", ())
        # _private returns a defensive value; the private issuer record remains
        # the sole object used for model-root exclusion.
        assert binding._private().admission_directories
    # A snapshot captured during a valid scope cannot be supplied after it
    # closes through either the public surface or the private scope helper.
    with pytest.raises(AttributeError):
        binding.private_inventory_scope(exposed)
    with pytest.raises(TypeError):
        binding._private_inventory_scope(exposed)
    with pytest.raises(TypeError):
        binding._private(inventory=exposed)


def test_private_capability_and_lease_reject_forgery_and_foreign_issuer(control):
    from sonder_runtime.bootstrap.app_control_http import (
        _PrivateInventoryCapability,
        _PrivateInventoryLease,
    )

    binding, _, _, account_open, _, _ = control
    foreign = AppControlBinding(
        binding._config_provider,
        account_open=account_open,
        account_path=binding._account_path,
        fleet_path=binding._fleet_path,
        private_inventory=binding._inventory,
    )
    with foreign._private_inventory_scope():
        foreign_capability = foreign._private_capability()
        foreign_lease = foreign._private_admission_lease(foreign_capability)
        with binding._private_inventory_scope():
            for capability in (_PrivateInventoryCapability(), foreign_capability):
                with pytest.raises(PermissionError, match="private inventory"):
                    binding._require_private_capability(capability)
            for lease in (_PrivateInventoryLease(), foreign_lease):
                with pytest.raises(PermissionError, match="private inventory"):
                    binding._require_private_admission_lease(lease)


def test_private_inventory_scope_reuses_matching_snapshot_and_refreshes_env(
    control, monkeypatch, tmp_path
):
    binding, _, _, _, _, _ = control
    original = binding._inventory
    calls = []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setattr(binding, "_inventory", inventory)
    with binding._private_inventory_scope():
        capability = binding._private_capability()
        lease = binding._private_admission_lease(capability)
        binding._private()
        assert calls == [True]
        monkeypatch.setenv(
            "SONDER_SYSTEM_PROFILE",
            str(tmp_path.parent / "sibling-profile" / "profile.md"),
        )
        binding._private()
        # The environment change invalidates the scoped issuer record and
        # requires one fresh record, never caller-provided replacement.
        assert calls == [True, True]
        replacement = binding._private_capability()
        assert replacement is not capability
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_capability(capability)
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_admission_lease(lease)


def test_private_inventory_scope_rejects_changed_control_source(control, monkeypatch):
    binding, _, _, _, _, _ = control
    fleet = Path(binding._fleet_path())
    changed = fleet.with_name("replacement-fleet.db")
    changed.touch()
    original = binding._fleet_path
    original_inventory = binding._inventory
    calls = []

    def inventory():
        calls.append(True)
        return original_inventory()

    monkeypatch.setattr(binding, "_inventory", inventory)
    try:
        with binding._private_inventory_scope():
            binding._fleet_path = lambda: changed
            with pytest.raises(PermissionError, match="private inventory"):
                binding._private()
        assert calls == [True, True]
    finally:
        binding._fleet_path = original


@pytest.mark.parametrize("rebuild_equal_config", (False, True))
def test_private_scope_rebind_keeps_only_admission_lease_live(
    control, monkeypatch, rebuild_equal_config
):
    """A broader current request retains only its exact active admission lease."""
    binding, _, _, _, _, _ = control
    additional = ControlPlanePaths(
        files=(Path(binding._account_path()).parent / "recovery-private.json",)
    )
    with binding._private_inventory_scope():
        capability = binding._private_capability()
        lease = binding._private_admission_lease(capability)
        if rebuild_equal_config:
            original_config = binding._config_provider()
            monkeypatch.setattr(binding, "_config_provider", lambda: replace(original_config))
        expanded = binding._private(requirements=additional)
        assert expanded.covers(binding._private_requirements(
            binding._config_provider(), additional
        ))
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_capability(capability)
        # An already-admitted continuation is the sole retained exception. It
        # remains bound to this exact owner scope and still needs base coverage.
        assert binding._require_private_admission_lease(lease).exact_files
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_admission_lease(lease, requirements=additional)


def test_private_scope_rebind_retires_generic_capability_from_copied_context(
    control,
):
    """A copied ContextVar cannot restore a generic pre-rebind capability."""
    binding, _, _, _, _, _ = control
    additional = ControlPlanePaths(
        files=(Path(binding._account_path()).parent / "copied-rebind-private.json",)
    )
    with binding._private_inventory_scope():
        capability = binding._private_capability()
        lease = binding._private_admission_lease(capability)
        copied = copy_context()
        binding._private(requirements=additional)
        with pytest.raises(PermissionError, match="private inventory"):
            copied.run(binding._require_private_capability, capability)
        with pytest.raises(PermissionError, match="private inventory"):
            copied.run(binding._require_private_admission_lease, lease)
        with pytest.raises(PermissionError, match="private inventory scope"):
            copied.run(binding._private)
        # The copied context cannot overwrite the owner's expanded cap.
        assert binding._private(requirements=additional).covers(
            binding._private_requirements(binding._config_provider(), additional)
        )
        # Only the existing exact admission lease can continue in its owner
        # execution after the requirements rebind.
        assert binding._require_private_admission_lease(lease).exact_files


def test_nested_private_scope_revokes_broader_capability_at_nested_exit(control):
    binding, _, _, _, _, _ = control
    expanded_paths = ControlPlanePaths(
        files=(Path(binding._account_path()).parent / "nested-private.json",)
    )
    with binding._private_inventory_scope():
        outer = binding._private_capability()
        outer_lease = binding._private_admission_lease(outer)
        with binding._private_inventory_scope(requirements=expanded_paths):
            expanded = binding._private_capability(requirements=expanded_paths)
            expanded_lease = binding._private_admission_lease(expanded)
            assert binding._require_private_capability(
                expanded, requirements=expanded_paths
            ).exact_files
            assert binding._require_private_admission_lease(
                expanded_lease, requirements=expanded_paths
            ).exact_files
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_capability(expanded, requirements=expanded_paths)
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_admission_lease(
                expanded_lease, requirements=expanded_paths
            )
        assert binding._require_private_capability(outer).exact_files
        assert binding._require_private_admission_lease(outer_lease).exact_files


def test_private_scope_rejects_inherited_async_handles_but_allows_isolated_reissue(
    control, monkeypatch
):
    """A sibling task rejects inherited handles, then establishes its own scope."""
    binding, _, _, _, _, _ = control
    original = binding._inventory
    calls = []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setattr(binding, "_inventory", inventory)

    async def exercise():
        with binding._private_inventory_scope():
            capability = binding._private_capability()
            lease = binding._private_admission_lease(capability)

            async def copied_child():
                with pytest.raises(PermissionError, match="private inventory"):
                    binding._require_private_capability(capability)
                with pytest.raises(PermissionError, match="private inventory"):
                    binding._require_private_admission_lease(lease)
                with pytest.raises(PermissionError, match="private inventory scope"):
                    binding._private_capability()
                rebuilt = binding._private()
                with pytest.raises(PermissionError, match="private inventory"):
                    binding._require_private_admission_lease(lease)
                return rebuilt

            rebuilt = await asyncio.create_task(copied_child())
            assert binding._require_private_capability(capability).exact_files
            return rebuilt

    assert asyncio.run(exercise()).exact_files
    assert calls == [True, True]


def test_private_scope_rebuilds_after_owning_async_context_exits(control, monkeypatch):
    """A copied task may rebuild privately after exit, but cannot reuse its owner."""
    binding, _, _, _, _, _ = control
    original = binding._inventory
    calls = []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setattr(binding, "_inventory", inventory)

    async def exercise():
        released = asyncio.Event()

        async def copied_child():
            await released.wait()
            with pytest.raises(PermissionError, match="private inventory"):
                binding._require_private_capability(capability)
            return binding._private()

        with binding._private_inventory_scope():
            task = asyncio.create_task(copied_child())
            capability = binding._private_capability()
            binding._private()
            assert calls == [True]
        released.set()
        return await task

    assert asyncio.run(exercise()).exact_files
    assert calls == [True, True]


def test_private_scope_rebuilds_after_owning_thread_context_exits(control, monkeypatch):
    """A copied thread context cannot resolve a capability after its owner exits."""
    binding, _, _, _, _, _ = control
    original = binding._inventory
    calls, result, errors = [], [], []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setattr(binding, "_inventory", inventory)
    with binding._private_inventory_scope():
        capability = binding._private_capability()
        copied = copy_context()
        binding._private()
        assert calls == [True]

    def copied_thread():
        try:
            with pytest.raises(PermissionError, match="private inventory"):
                copied.run(binding._require_private_capability, capability)
            result.append(copied.run(binding._private))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=copied_thread, name="stale-private-scope")
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert not errors
    assert result[0].exact_files
    assert calls == [True, True]


def test_private_scope_rejects_inherited_thread_handles_but_allows_isolated_reissue(
    control, monkeypatch
):
    """A copied thread rejects inherited handles, then establishes its own scope."""
    binding, _, _, _, _, _ = control
    original = binding._inventory
    calls, result, errors = [], [], []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setattr(binding, "_inventory", inventory)
    with binding._private_inventory_scope():
        capability = binding._private_capability()
        lease = binding._private_admission_lease(capability)
        copied = copy_context()

        def copied_thread():
            try:
                with pytest.raises(PermissionError, match="private inventory"):
                    copied.run(binding._require_private_capability, capability)
                with pytest.raises(PermissionError, match="private inventory"):
                    copied.run(binding._require_private_admission_lease, lease)
                with pytest.raises(PermissionError, match="private inventory scope"):
                    copied.run(binding._private_capability)
                result.append(copied.run(binding._private))
                with pytest.raises(PermissionError, match="private inventory"):
                    copied.run(binding._require_private_admission_lease, lease)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=copied_thread, name="live-private-scope")
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert not errors
        assert binding._require_private_capability(capability).exact_files
    assert result[0].exact_files
    assert calls == [True, True]


def test_private_snapshot_rejects_changed_private_source(control):
    binding, _, _, _, _, _ = control
    changed = replace(
        binding._config_provider(),
        private_source_paths=(str(binding._account_path()) + ".changed",),
    )
    binding._config_provider = lambda: changed
    with pytest.raises(PermissionError, match="private inventory"):
        binding._private()


def test_private_snapshot_accepts_equal_distinct_config_but_rejects_changed(control):
    binding, _, _, _, _, _ = control
    original = binding._config_provider()
    equivalent = replace(original)
    changed = replace(
        original,
        private_source_paths=(str(binding._account_path()) + ".changed",),
    )
    assert equivalent is not original and equivalent == original

    with binding._private_inventory_scope():
        capability = binding._private_capability()
        lease = binding._private_admission_lease(capability)
        binding._config_provider = lambda: equivalent
        assert binding._private_capability() is capability
        assert binding._require_private_capability(capability).exact_files
        assert binding._require_private_admission_lease(lease).exact_files
        assert binding._private().exact_files
        binding._config_provider = lambda: changed
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_capability(capability)
        with pytest.raises(PermissionError, match="private inventory"):
            binding._require_private_admission_lease(lease)
        with pytest.raises(PermissionError, match="private inventory"):
            binding._private()


def test_real_enrollment_retry_and_binding_lifecycle(control):
    binding, token, *_ = control
    status, body = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )
    assert status == 201
    credential = body["control_token"]
    assert (
        invoke(
            binding,
            token,
            "enroll",
            dict(command_id="enroll1", project="project1", password="test-password"),
        )[1]["error"]["code"]
        == "CREDENTIAL_DELIVERY_UNKNOWN"
    )
    status, created = invoke(
        binding,
        token,
        "create_binding",
        dict(command_id="create1", title="Test", local_history_alias="local-chat"),
        credential,
    )
    assert status == 200
    bid = created["receipt"]["entity_id"]
    status, selected = invoke(
        binding,
        token,
        "select_binding",
        dict(
            command_id="select1",
            binding_id=bid,
            expected_binding_revision=1,
            expected_epoch=0,
        ),
        credential,
    )
    assert status == 200 and selected["receipt"]["selection_epoch"] == 1
    assert (
        invoke(binding, token, "list_bindings", {}, credential)[1]["items"][0][
            "binding_id"
        ]
        == bid
    )
    assert (
        invoke(
            binding,
            token,
            "clear_selection",
            dict(command_id="clear1", expected_epoch=1),
            credential,
        )[0]
        == 200
    )
    assert (
        invoke(
            binding,
            token,
            "revoke_binding",
            dict(command_id="revoke1", binding_id=bid, expected_revision=1),
            credential,
        )[0]
        == 200
    )
    raw = Path(binding.store.path).read_bytes()
    assert (
        credential.encode() not in raw
        and token.encode() not in raw
        and b"test-password" not in raw
    )


@pytest.fixture
def http_control(control, monkeypatch):
    from sonder_runtime.interfaces.http import serve
    from http.server import ThreadingHTTPServer
    import threading

    binding, token, state, *_ = control
    monkeypatch.setattr(serve, "_APP_CONTROL_BINDING", binding)
    monkeypatch.setattr(serve, "API_KEY", "deployment-key")
    monkeypatch.setattr(serve, "AUTH_MODE", "both")
    server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_port, token, binding
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def request(port, method, path, body=None, headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HTTP_HANG_GUARD_S)
    encoded = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, encoded, headers or {})
    response = conn.getresponse()
    raw = response.read()
    result = (response.status, dict(response.getheaders()), json.loads(raw))
    conn.close()
    return result


def test_actual_http_both_mode_and_exact_retry(http_control):
    port, token, binding = http_control
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer deployment-key",
        "X-Sonder-Account-Token": token,
    }
    payload = dict(command_id="enroll1", project="project1", password="test-password")
    status, h, body = request(port, "POST", "/v1/app-control/enroll", payload, headers)
    assert status == 201
    assert h["Cache-Control"] == "no-store" and h["Referrer-Policy"] == "no-referrer"
    assert request(port, "POST", "/v1/app-control/enroll", payload, headers)[0] == 409
    credential = body["control_token"]
    headers["X-Sonder-App-Control"] = credential
    status, _, body = request(
        port, "POST", "/v1/app-control/bindings", dict(command_id="create1"), headers
    )
    assert status == 200
    assert (
        request(port, "GET", "/v1/app-control/bindings", headers=headers)[2]["items"][
            0
        ]["binding_id"]
        == body["receipt"]["entity_id"]
    )
    del headers["Authorization"]
    assert request(port, "GET", "/v1/app-control/bindings", headers=headers)[0] == 401


@pytest.mark.parametrize(
    "headers,body,status",
    [
        ({"Origin": "https://evil.example"}, {}, 403),
        ({}, {"password": "x" * 17000}, 413),
        (
            {},
            {
                "command_id": "x",
                "project": "project1",
                "password": "test-password",
                "principal_id": "owner",
            },
            400,
        ),
    ],
)
def test_http_rejections_before_generic_routes(http_control, headers, body, status):
    port, token, _ = http_control
    actual = {
        "Content-Type": "application/json",
        "Authorization": "Bearer deployment-key",
        "X-Sonder-Account-Token": token,
        **headers,
    }
    response = request(port, "POST", "/v1/app-control/enroll", body, actual)
    assert response[0] == status
    assert response[1]["Cache-Control"] == "no-store"


def enrolled(control):
    binding, token, *_ = control
    status, body = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )
    assert status == 201
    return body["control_token"]


@pytest.mark.parametrize(
    "change", ["logout", "role", "expiry", "rotation", "catalog", "roots"]
)
def test_live_authority_changes_fence_existing_control(control, monkeypatch, change):
    binding, token, state, open_db, catalog, entry = control
    credential = enrolled(control)
    if change in {"logout", "role", "expiry"}:
        conn = open_db()
        if change == "logout":
            admin_auth.revoke_session(conn, token)
        elif change == "role":
            admin_auth.set_account(conn, "alice", role="user")
        else:
            conn.execute("UPDATE account_sessions SET expires_ts=1")
            conn.commit()
        conn.close()
    elif change == "rotation":
        monkeypatch.setenv("SONDER_AUTH_SECRET", "rotated-test-key-" + "b" * 48)
    elif change == "catalog":
        entry["revision"] = 2
        catalog.write_text(json.dumps(dict(version=1, grants=[entry])), encoding="utf8")
    else:
        config = state["config"]
        state["config"] = replace(
            config, state=replace(config.state, workspace_roots=(str(catalog.parent),))
        )
    status, body = invoke(binding, token, "list_bindings", {}, credential)
    assert status >= 400 and "items" not in body


def test_wrong_password_role_grant_and_second_account(control):
    binding, token, state, open_db, *_ = control
    bad = dict(command_id="enroll1", project="project1", password="wrong-password")
    assert invoke(binding, token, "enroll", bad)[0] >= 400
    assert (
        invoke(
            binding,
            token,
            "enroll",
            {**bad, "password": "test-password", "project": "other"},
        )[0]
        >= 400
    )
    credential = enrolled(control)
    conn = open_db()
    admin_auth.register(conn, "bob", "other-password", role="admin")
    other, _ = admin_auth.login(conn, "bob", "other-password")
    conn.close()
    assert invoke(binding, other, "list_bindings", {}, credential)[0] == 401
    assert (
        invoke(
            binding,
            other,
            "enroll",
            dict(command_id="bob1", project="project1", password="other-password"),
        )[0]
        == 403
    )


def test_lost_secret_publication_retry_never_delivers_another_secret(control):
    binding, token, *_ = control
    payload = dict(command_id="enroll1", project="project1", password="test-password")

    def fail(status, body):
        assert status == 201
        raise BrokenPipeError("disconnected")

    with pytest.raises(BrokenPipeError):
        binding.perform(
            "enroll", payload, account_token=token, control_token="", publish=fail
        )
    status, body = invoke(binding, token, "enroll", payload)
    assert status == 409 and "control_token" not in body


def test_revocation_after_commit_suppresses_secret(control, monkeypatch):
    binding, token, state, open_db, *_ = control
    original = binding.store._commit

    def commit(conn):
        original(conn)
        if conn.execute("SELECT count(*) FROM app_control_sessions").fetchone()[0]:
            other = open_db()
            admin_auth.revoke_session(other, token)
            other.close()

    monkeypatch.setattr(binding.store, "_commit", commit)
    status, body = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )
    assert status == 401 and "control_token" not in body


def test_duplicate_header_and_json_rejected_actual_wire(http_control):
    import http.client

    port, token, _ = http_control
    for duplicate in (
        "Origin",
        "X-Sonder-Account-Token",
        "Authorization",
        "Content-Length",
    ):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HTTP_HANG_GUARD_S)
        body = b"{}"
        conn.putrequest("POST", "/v1/app-control/enroll")
        fields = {
            "Authorization": "Bearer deployment-key",
            "X-Sonder-Account-Token": token,
            "Content-Length": "2",
            "Content-Type": "application/json",
        }
        if duplicate == "Origin":
            fields["Origin"] = "https://evil.example"
        for key, value in fields.items():
            conn.putheader(key, value)
        conn.putheader(duplicate, fields[duplicate])
        conn.endheaders(body)
        response = conn.getresponse()
        assert response.status == 400
        response.read()
        conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HTTP_HANG_GUARD_S)
    conn.request(
        "POST",
        "/v1/app-control/enroll",
        b'{"command_id":"one","command_id":"two"}',
        {
            "Authorization": "Bearer deployment-key",
            "X-Sonder-Account-Token": token,
            "Content-Type": "application/json",
        },
    )
    response = conn.getresponse()
    assert response.status == 400
    response.read()
    conn.close()


def test_recovery_uses_canonical_binding_and_actual_lane_store(control):
    from types import SimpleNamespace
    from sonder_runtime.adapters.persistence.agent_lanes import SQLiteAgentLaneStore

    binding, token, *_ = control
    credential = enrolled(control)
    status, body = invoke(
        binding,
        token,
        "create_binding",
        dict(command_id="create1", local_history_alias="forged-parent"),
        credential,
    )
    bid = body["receipt"]["entity_id"]
    lane_store = SQLiteAgentLaneStore(binding.store.path, None)
    binding._lanes = lambda: SimpleNamespace(
        store=lane_store, allowed_tools=("read_file",)
    )
    status, body = invoke(binding, token, "recovery", dict(binding_id=bid), credential)
    assert (
        status == 200 and body["items"] == [] and body["execution_available"] is False
    )
    assert body["binding"]["host_conversation_id"] == "app-session:" + bid
    assert (
        invoke(
            binding, token, "recovery", dict(binding_id="forged-parent"), credential
        )[0]
        == 404
    )
    assert (
        invoke(
            binding, token, "recovery", dict(binding_id=bid, limit=1000), credential
        )[0]
        == 400
    )


def test_weak_actual_secret_prevents_start(control, monkeypatch):
    binding, *_ = control
    monkeypatch.setenv("SONDER_AUTH_SECRET", "weak")
    from sonder_runtime.application.ports.app_control_http import ControlError

    with pytest.raises(ControlError):
        binding.start()


def test_password_admission_is_bounded_before_pbkdf(control, monkeypatch):
    binding, token, *_ = control
    calls = []
    original = admin_auth.reauthenticate

    def count(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(admin_auth, "reauthenticate", count)
    for n in range(8):
        assert (
            invoke(
                binding,
                token,
                "enroll",
                dict(
                    command_id="bad" + str(n),
                    project="project1",
                    password="wrong-password",
                ),
            )[0]
            == 403
        )
    assert (
        invoke(
            binding,
            token,
            "enroll",
            dict(command_id="next", project="project1", password="test-password"),
        )[0]
        == 429
    )
    assert len(calls) == 8


def test_peer_request_slots_and_body_admission_are_bounded(http_control):
    from sonder_runtime.interfaces.http import app_control as wire

    port, token, _ = http_control
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer deployment-key",
        "X-Sonder-Account-Token": token,
    }
    held = []
    try:
        for _ in range(8):
            assert wire._SLOTS.acquire(blocking=False)
            held.append(1)
        assert request(port, "POST", "/v1/app-control/enroll", {}, headers)[0] == 429
    finally:
        for _ in held:
            wire._SLOTS.release()


def test_proxy_only_backend_cannot_use_native_option_as_bypass(control):
    binding, token, state, *_ = control
    config = state["config"]
    state["config"] = replace(
        config,
        server=replace(
            config.server,
            tls_terminated_by_proxy=True,
            cors_origins=("https://app.example",),
        ),
        app_control=replace(
            config.app_control,
            app_origins=("https://app.example",),
            proxy_cidrs=("10.0.0.0/8",),
            proxy_only_backend=True,
        ),
    )
    from sonder_runtime.application.ports.app_control_http import ControlError

    # Native loopback mode combined with a TLS proxy is refused outright.
    binding._initial = None
    with pytest.raises(ControlError):
        binding.start()
    state["config"] = replace(
        state["config"],
        app_control=replace(state["config"].app_control, allow_numeric_loopback_native=False),
    )
    binding._initial = None
    binding.start()
    assert not binding.transport_allowed(
        listener="127.0.0.1", raw_peer="127.0.0.1", origin=None
    )
    assert not binding.transport_allowed(
        listener="0.0.0.0", raw_peer="10.0.0.1", origin="https://evil.example"
    )
    assert binding.transport_allowed(
        listener="0.0.0.0", raw_peer="10.0.0.1", origin="https://app.example"
    )
    assert not binding.transport_allowed(
        listener="0.0.0.0", raw_peer="10.0.0.1", origin=None
    )


def test_actual_typed_http_configuration_composes_private_store(control, monkeypatch):
    from sonder_runtime.interfaces.http import serve

    binding, token, state, open_db, *_ = control
    monkeypatch.setenv("SONDER_FLEET_DB", binding.store.path)
    conn = open_db()
    account_path = next(
        r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"
    )
    conn.close()
    monkeypatch.setattr(serve.server, "_DB_PATH", account_path)
    monkeypatch.setattr(serve.server, "_open_db", open_db)
    # Restore all mutable configuration globals after invoking the real binder.
    names = (
        "CONFIGURED_PORT",
        "API_KEY",
        "AUTH_SECRET",
        "HOST",
        "REQUIRE_ACCOUNT",
        "AUTH_MODE",
        "CORS_ORIGINS",
        "TLS_TERMINATED_BY_PROXY",
        "ALLOW_REGISTRATION",
        "MAX_REQUEST_BYTES",
        "MAX_DISCARDED_BODY_BYTES",
        "REQUEST_TIMEOUT_SECONDS",
        "STREAM_IDLE_TIMEOUT_SECONDS",
        "HTTP_SESSION_STATE_LIMIT",
        "HTTP_SESSION_STATE_OWNER_LIMIT",
        "TRAIN_MAX_N",
        "_HEALTH_STATUS_FACADE",
        "_TRUSTED_PROXY_NETWORKS",
        "_ARTIFACT_TRANSFER_BINDING",
        "_ARTIFACT_TRANSFER_CONFIG",
        "_APP_CONTROL_BINDING",
        "_APP_CONTROL_CONFIG",
    )
    for name in names:
        monkeypatch.setattr(serve, name, getattr(serve, name))
    serve.configure_typed_config(state["config"])
    composed = serve._APP_CONTROL_BINDING
    assert composed.store.path == binding.store.path
    assert (
        invoke(
            composed,
            token,
            "enroll",
            dict(command_id="enroll1", project="project1", password="test-password"),
        )[0]
        == 201
    )


def test_rejected_control_start_preserves_published_artifact_binding(control, monkeypatch):
    from types import SimpleNamespace
    from sonder_runtime.interfaces.http import serve
    from sonder_runtime.bootstrap import artifact_transfer, app_control_http
    calls = []
    old_config = object()
    prior = SimpleNamespace(close=lambda: calls.append("prior closed"))
    candidate = SimpleNamespace(start=lambda: calls.append("candidate started"),
                                close=lambda: calls.append("candidate closed"))
    monkeypatch.setattr(serve, "_ARTIFACT_TRANSFER_CONFIG", old_config)
    monkeypatch.setattr(serve, "_ARTIFACT_TRANSFER_BINDING", prior)
    original_control = serve._APP_CONTROL_BINDING
    original_control_config = serve._APP_CONTROL_CONFIG
    monkeypatch.setattr(artifact_transfer, "ArtifactTransferBinding", lambda config: candidate)
    def reject(self):
        raise PermissionError("control startup refused")
    monkeypatch.setattr(app_control_http.AppControlBinding, "start", reject)
    with pytest.raises(PermissionError, match="control startup refused"):
        serve.configure_typed_config(control[2]["config"])
    assert serve._ARTIFACT_TRANSFER_BINDING is prior
    assert serve._ARTIFACT_TRANSFER_CONFIG is old_config
    assert serve._APP_CONTROL_BINDING is original_control
    assert serve._APP_CONTROL_CONFIG is original_control_config
    assert calls == ["candidate started", "candidate closed"]


def test_account_source_replacement_refuses_identical_database_copy(control):
    import shutil

    binding, token, state, open_db, *_ = control
    credential = enrolled(control)
    path = Path(binding._account_path())
    prior = path.with_suffix(".prior")
    path.rename(prior)
    shutil.copyfile(prior, path)
    assert invoke(binding, token, "list_bindings", {}, credential)[0] >= 400


def test_configured_deployment_key_cannot_use_generic_local_downgrade(control):
    from sonder_runtime.interfaces.http.serve import _app_control_deployment_authorized

    binding, token, state, *_ = control
    config = state["config"]
    config = replace(
        config,
        server=replace(config.server, auth_mode="api-key"),
        secrets=replace(config.secrets, api_key=""),
    )
    assert not _app_control_deployment_authorized("", config)


def test_all_private_method_errors_are_noncacheable(http_control):
    import http.client

    port, token, _ = http_control
    for method in ("PUT", "DELETE", "PATCH"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HTTP_HANG_GUARD_S)
        conn.request(
            method,
            "/v1/app-control/enroll",
            headers={
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": token,
            },
        )
        response = conn.getresponse()
        assert response.status >= 400
        assert response.getheader("Cache-Control") == "no-store"
        assert response.getheader("Referrer-Policy") == "no-referrer"
        response.read()
        conn.close()


def test_catalog_rollback_after_higher_enrollment_fences_read_routes(
    control, monkeypatch
):
    import os

    binding, token, state, open_db, catalog, entry = control
    credential = enrolled(control)
    first_stat = catalog.stat()
    first = catalog.read_bytes()
    entry["revision"] = 2
    catalog.write_text(json.dumps(dict(version=1, grants=[entry])), encoding="utf8")
    assert (
        invoke(
            binding,
            token,
            "enroll",
            dict(command_id="enroll2", project="project1", password="test-password"),
        )[0]
        == 201
    )
    catalog.write_bytes(first)
    os.utime(catalog, ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns))
    # Same original bytes/inode/mtime again: the durable high-water still wins.
    assert invoke(binding, token, "list_bindings", {}, credential)[0] == 409


def test_selection_readback_is_exact_and_observational(http_control):
    port, token, binding = http_control
    credential = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )[1]["control_token"]
    headers = {
        "Authorization": "Bearer deployment-key",
        "X-Sonder-Account-Token": token,
        "X-Sonder-App-Control": credential,
    }
    assert request(port, "GET", "/v1/app-control/selection", headers=headers)[
        2
    ] == dict(ok=True, selection=None)
    bid = invoke(
        binding, token, "create_binding", dict(command_id="create1"), credential
    )[1]["receipt"]["entity_id"]
    selected = invoke(
        binding,
        token,
        "select_binding",
        dict(
            command_id="select1",
            binding_id=bid,
            expected_binding_revision=1,
            expected_epoch=0,
        ),
        credential,
    )[1]["receipt"]
    public = request(port, "GET", "/v1/app-control/selection", headers=headers)[2][
        "selection"
    ]
    assert public == dict(
        selection_id=selected["entity_id"], epoch=1, binding_id=bid, binding_revision=1
    )
    assert (
        request(port, "GET", "/v1/app-control/selection", headers=headers)[2][
            "selection"
        ]
        == public
    )


def test_actual_http_two_account_binding_isolation(http_control, control):
    port, token, binding = http_control
    _, _, _, open_db, catalog, entry = control
    entry["accounts"] = ["alice", "bob"]
    catalog.write_text(json.dumps(dict(version=1, grants=[entry])), encoding="utf8")
    conn = open_db()
    admin_auth.register(conn, "bob", "other-password", role="admin")
    other, _ = admin_auth.login(conn, "bob", "other-password")
    conn.close()

    def headers(account, credential=""):
        return {
            "Authorization": "Bearer deployment-key",
            "Content-Type": "application/json",
            "X-Sonder-Account-Token": account,
            "X-Sonder-App-Control": credential,
        }

    credentials = []
    for who, password in ((token, "test-password"), (other, "other-password")):
        status, _, result = request(
            port,
            "POST",
            "/v1/app-control/enroll",
            dict(command_id="enroll1", project="project1", password=password),
            headers(who),
        )
        assert status == 201
        credentials.append(result["control_token"])
    first, second = credentials
    result = request(
        port,
        "POST",
        "/v1/app-control/bindings",
        dict(command_id="create1"),
        headers(token, first),
    )[2]
    bid = result["receipt"]["entity_id"]
    assert (
        request(
            port, "GET", "/v1/app-control/bindings", headers=headers(other, second)
        )[2]["items"]
        == []
    )
    assert (
        request(
            port,
            "GET",
            "/v1/app-control/recovery?binding_id=" + bid,
            headers=headers(other, second),
        )[0]
        == 404
    )
    assert (
        request(port, "GET", "/v1/app-control/bindings", headers=headers(other, first))[
            0
        ]
        == 401
    )


def test_binding_pages_do_not_disclose_other_project_positions(control):
    binding, token, _, _, catalog, entry = control
    second = {**entry, "grant_id": "grant2", "project": "project2"}
    catalog.write_text(
        json.dumps(dict(version=1, grants=[entry, second])), encoding="utf8"
    )
    first_token = invoke(
        binding, token, "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )[1]["control_token"]
    second_token = invoke(
        binding, token, "enroll",
        dict(command_id="enroll2", project="project2", password="test-password"),
    )[1]["control_token"]
    for command_id, credential in (("create1", second_token), ("create2", first_token)):
        assert invoke(
            binding, token, "create_binding", dict(command_id=command_id), credential
        )[0] == 200

    # The first project's only row is its first page; the cursor must not
    # reflect the preceding row owned by the second project.
    status, page = invoke(binding, token, "list_bindings", {"limit": 1}, first_token)
    assert status == 200
    assert len(page["items"]) == 1
    assert page["next_position"] is None

    status, page = invoke(binding, token, "list_bindings", {"limit": 1}, second_token)
    assert status == 200
    assert len(page["items"]) == 1
    assert page["next_position"] is None


def test_wire_does_not_publish_second_response_after_writer_failure(control):
    from contextlib import nullcontext
    from email.message import Message
    from types import SimpleNamespace
    from sonder_runtime.interfaces.http.app_control import handle_app_control

    binding, token, state, *_ = control
    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = "2"
    headers["X-Sonder-Account-Token"] = token
    replies = []
    scopes = []
    marker = object()

    def write(*args, **kwargs):
        replies.append(args)
        raise RuntimeError("writer failed after beginning response")

    handler = SimpleNamespace(
        path="/v1/app-control/enroll",
        headers=headers,
        server=SimpleNamespace(server_address=("127.0.0.1", 1234)),
        _peer=lambda: "127.0.0.1",
        _read_json=lambda **kwargs: {},
        _send_json_payload=write,
        close_connection=False,
    )
    fake = SimpleNamespace(
        store=object(),
        _private=lambda: marker,
        _config=lambda: state["config"],
        _private_inventory_scope=lambda: (scopes.append(marker) or nullcontext()),
        transport_allowed=lambda **kwargs: True,
        perform=lambda action, payload, **kwargs: kwargs["publish"](201, {"ok": True}),
    )
    assert handle_app_control(
        handler, "POST", fake, deployment_authorized=lambda *_: True
    )
    assert len(replies) == 1 and handler.close_connection and scopes == [marker]


def test_account_sidecar_can_disappear_when_sqlite_commits(control, monkeypatch):
    binding, _, _, account_open, _, _ = control
    expected = binding._source()
    journal = Path(str(binding._account_path()) + "-journal")
    connection = account_open()
    original_lstat = Path.lstat
    raced = []
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE source_race_probe(value INTEGER)")
        assert journal.is_file()

        def committed_before_lstat(path, *args, **kwargs):
            if path == journal and not raced:
                connection.commit()
                raced.append(True)
            return original_lstat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", committed_before_lstat)
        assert binding._source() == expected
        assert raced == [True]
        assert not journal.exists()
    finally:
        connection.close()


@pytest.mark.parametrize("kind", ("directory", "hardlink"))
def test_account_source_rejects_unsafe_existing_sidecar(control, kind):
    binding, _, _, _, _, _ = control
    sidecar = Path(str(binding._account_path()) + "-journal")
    if kind == "directory":
        sidecar.mkdir()
    else:
        target = sidecar.with_name("separate-file")
        target.write_bytes(b"not a journal")
        sidecar.hardlink_to(target)
    with pytest.raises(PermissionError, match="private account sidecar changed"):
        binding._source()


def _proxied_http_control(tmp_path, monkeypatch):
    import ipaddress
    from http.server import ThreadingHTTPServer
    from sonder_runtime.application.compute_fabric.artifact_spool import (
        PrivateDirectoryAnchor,
    )
    from sonder_runtime.interfaces.http import serve
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle

    _reset_test_wire_admission()
    monkeypatch.setenv("SONDER_AUTH_SECRET", "strong-test-key-" + "a" * 48)
    private = tmp_path / "proxy_private"
    with PrivateDirectoryAnchor.open_base(private):
        pass
    root = tmp_path / "proxy_workspace"
    root.mkdir()
    db = private / "accounts.db"
    fleet = private / "fleet.db"
    catalog = private / "catalog.json"

    def account_open():
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        return conn

    conn = account_open()
    admin_auth.register(conn, "alice", "test-password", role="admin")
    token, _ = admin_auth.login(conn, "alice", "test-password")
    conn.close()
    entry = dict(
        grant_id="grant1",
        revision=1,
        project="project1",
        accounts=["alice"],
        role="admin",
        roots=[str(root)],
        tools=["read_file"],
        allow_cloud=False,
        allow_remote=False,
        expires_at=time.time() + 7200,
    )
    catalog.write_text(json.dumps(dict(version=1, grants=[entry])), encoding="utf8")
    catalog.chmod(0o600)
    origin = "https://app.sonder.example"
    base = SonderConfig()
    config = replace(
        base,
        features=FeaturesConfig(host_control=True),
        state=replace(base.state, workspace_roots=(str(root),)),
        server=replace(
            base.server,
            host="127.0.0.1",
            auth_mode="both",
            cors_origins=(origin,),
            tls_terminated_by_proxy=True,
            trusted_proxy_cidrs=("127.0.0.1/32",),
        ),
        secrets=replace(base.secrets, api_key="deployment-key"),
        app_control=AppControlConfig(
            enabled=True,
            runtime_id="runtime-proxy-1",
            catalog_file=str(catalog),
            app_origins=(origin,),
            proxy_cidrs=("127.0.0.1/32",),
            proxy_only_backend=True,
            allow_numeric_loopback_native=False,
        ),
    )
    binding = AppControlBinding(
        lambda: config,
        account_open=account_open,
        account_path=lambda: db,
        fleet_path=lambda: fleet,
        private_inventory=lambda: live_control_plane_inventory(
            additional=lambda: ControlPlanePaths(
                databases=(db, fleet), files=(catalog,)
            )
        ),
    )
    binding.start()
    credential = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll1", project="project1", password="test-password"),
    )[1]["control_token"]

    lifecycle = sonder_lifecycle.RuntimeLifecycle()
    monkeypatch.setattr(sonder_lifecycle, "get", lambda: lifecycle)
    monkeypatch.setattr(serve, "_APP_CONTROL_BINDING", binding)
    monkeypatch.setattr(serve, "API_KEY", "deployment-key")
    monkeypatch.setattr(serve, "AUTH_MODE", "both")
    monkeypatch.setattr(serve, "CORS_ORIGINS", frozenset((origin,)))
    monkeypatch.setattr(serve, "TLS_TERMINATED_BY_PROXY", True)
    monkeypatch.setattr(
        serve,
        "_TRUSTED_PROXY_NETWORKS",
        (ipaddress.ip_network("127.0.0.1/32"),),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, token, credential, origin


def test_proxied_clients_with_distinct_xff_do_not_starve_each_other(
    tmp_path, monkeypatch
):
    server, thread, token, credential, origin = _proxied_http_control(
        tmp_path, monkeypatch
    )
    try:
        port = server.server_port

        def headers_for(xff):
            return {
                "Origin": origin,
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": token,
                "X-Sonder-App-Control": credential,
                "X-Forwarded-For": xff,
            }

        for _ in range(30):
            status, _, _ = request(
                port, "GET", "/v1/app-control/selection", headers=headers_for("198.51.100.10")
            )
            assert status == 200
        saturated, _, body = request(
            port, "GET", "/v1/app-control/selection", headers=headers_for("198.51.100.10")
        )
        assert saturated == 429
        assert body["error"]["code"] == "APP_CONTROL_BUSY"

        other_status, _, other_body = request(
            port, "GET", "/v1/app-control/selection", headers=headers_for("198.51.100.20")
        )
        assert other_status == 200
        assert other_body == {"ok": True, "selection": None}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _reset_test_wire_admission()


def test_xff_rotation_remains_bounded_by_global_cap(tmp_path, monkeypatch):
    """Rotating addresses that never authenticate spend one global budget.

    Authenticated successes do not drain it, and a client that authenticated
    recently is still admitted once address-rotating failures have spent it.
    """
    from sonder_runtime.interfaces.http import app_control as wire

    server, thread, token, credential, origin = _proxied_http_control(
        tmp_path, monkeypatch
    )
    try:
        monkeypatch.setattr(wire, "_GLOBAL_RATE_LIMIT", 5)
        port = server.server_port

        def get(xff, deployment_key="deployment-key"):
            return request(
                port,
                "GET",
                "/v1/app-control/selection",
                headers={
                    "Origin": origin,
                    "Authorization": "Bearer " + deployment_key,
                    "X-Sonder-Account-Token": token,
                    "X-Sonder-App-Control": credential,
                    "X-Forwarded-For": xff,
                },
            )

        # Twice the global budget in authenticated successes: none is charged.
        for _ in range(10):
            assert get("198.51.100.50")[0] == 200
        for idx in range(1, 6):
            assert get(f"203.0.113.{idx}", "wrong-deployment-key")[0] == 401
        capped, _, body = get("203.0.113.6", "wrong-deployment-key")
        assert capped == 429
        assert body["error"]["code"] == "APP_CONTROL_BUSY"
        # A client with no recent authenticated success waits out the window...
        fresh, _, fresh_body = get("203.0.113.7")
        assert fresh == 429
        assert fresh_body["error"]["code"] == "APP_CONTROL_BUSY"
        # ...but an already-authenticated session is not held at 429.
        status, _, kept = get("198.51.100.50")
        assert status == 200
        assert kept == {"ok": True, "selection": None}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _reset_test_wire_admission()


def test_ipv6_clients_share_one_peer_bucket_per_64(tmp_path, monkeypatch):
    server, thread, token, credential, origin = _proxied_http_control(
        tmp_path, monkeypatch
    )
    try:
        port = server.server_port

        def get(xff):
            return request(
                port,
                "GET",
                "/v1/app-control/selection",
                headers={
                    "Origin": origin,
                    "Authorization": "Bearer deployment-key",
                    "X-Sonder-Account-Token": token,
                    "X-Sonder-App-Control": credential,
                    "X-Forwarded-For": xff,
                },
            )

        for idx in range(1, 31):
            assert get(f"2001:db8:0:5::{idx:x}")[0] == 200
        same_64, _, body = get("2001:db8:0:5:ffff::1")
        assert same_64 == 429
        assert body["error"]["code"] == "APP_CONTROL_BUSY"
        assert get("2001:db8:0:6::1")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _reset_test_wire_admission()


@pytest.mark.parametrize(
    ("client", "key"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("2001:db8:0:5:1:2:3:4", "2001:db8:0:5::/64"),
        ("fe80::1%eth0", "fe80::/64"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("not-an-address", "not-an-address"),
        ("", ""),
    ],
)
def test_rate_key_groups_ipv6_by_64_and_keeps_other_clients_exact(client, key):
    from sonder_runtime.interfaces.http import app_control as wire

    assert wire._rate_key(client) == key


def test_only_failed_replies_spend_the_global_budget():
    from sonder_runtime.interfaces.http import app_control as wire

    _reset_test_wire_admission()
    try:
        for status, method in ((200, "GET"), (201, "POST"), (200, "OPTIONS"),
                               (429, "GET"), (503, "GET")):
            wire._note_reply("203.0.113.1", status, method)
        assert wire._GLOBAL_RATE[0] == 0
        assert set(wire._RECENT_OK) == {"203.0.113.1"}
        for status in (400, 401, 403, 404):
            wire._note_reply("203.0.113.2", status, "GET")
        assert wire._GLOBAL_RATE[0] == 4
        assert "203.0.113.2" not in wire._RECENT_OK
        wire._note_reply("203.0.113.3", 200, "OPTIONS")
        assert "203.0.113.3" not in wire._RECENT_OK
    finally:
        _reset_test_wire_admission()


def test_full_recent_success_table_keeps_fresh_sessions(monkeypatch):
    from sonder_runtime.interfaces.http import app_control as wire

    _reset_test_wire_admission()
    monkeypatch.setattr(wire, "_RECENT_OK_MAX", 3)
    try:
        for key in ("legit", "spray-1", "spray-2"):
            wire._note_reply(key, 200, "GET")
        wire._note_reply("spray-3", 200, "GET")
        # Every entry is younger than the keep window: nobody is displaced.
        assert list(wire._RECENT_OK) == ["legit", "spray-1", "spray-2"]
        # Age the oldest success past the keep window.
        wire._RECENT_OK["legit"] -= wire._RECENT_OK_KEEP_SECONDS + 1
        wire._note_reply("spray-3", 200, "GET")
        # Only that stale entry made room.
        assert list(wire._RECENT_OK) == ["spray-1", "spray-2", "spray-3"]
    finally:
        _reset_test_wire_admission()


def test_failure_accounting_error_still_sends_the_401(http_control, monkeypatch):
    from sonder_runtime.interfaces.http import serve

    def broken(self, reason="invalid-credentials"):
        raise RuntimeError("accounting store unavailable")

    monkeypatch.setattr(serve.Handler, "_record_auth_failure", broken)
    port, token, _ = http_control
    status, headers, body = request(
        port,
        "GET",
        "/v1/app-control/selection",
        headers={"Authorization": "Bearer wrong-deployment-key",
                 "X-Sonder-Account-Token": token},
    )
    assert status == 401
    assert body == {"ok": False, "error": {"code": "APP_CONTROL_AUTH_REQUIRED"}}
    assert headers["Cache-Control"] == "no-store"


def test_repeated_bad_credentials_trip_shared_auth_limiter(http_control, monkeypatch):
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle

    # The test counts to the bucket capacity; it must not depend on runner speed.
    monkeypatch.setattr(sonder_lifecycle, "_AUTH_BUCKET_REFILL_PER_SECOND", 0.0)
    lifecycle = sonder_lifecycle.RuntimeLifecycle()
    monkeypatch.setattr(sonder_lifecycle, "get", lambda: lifecycle)
    port, token, binding = http_control
    credential = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll-lim", project="project1", password="test-password"),
    )[1]["control_token"]

    # 1) deployment_authorized false (3 failures)
    for _ in range(3):
        status, _, _ = request(
            port,
            "GET",
            "/v1/app-control/selection",
            headers={
                "Authorization": "Bearer wrong-deployment-key",
                "X-Sonder-Account-Token": token,
                "X-Sonder-App-Control": credential,
            },
        )
        assert status == 401

    # 2) _token missing/invalid (3 failures)
    for _ in range(3):
        status, _, _ = request(
            port,
            "GET",
            "/v1/app-control/selection",
            headers={
                "Authorization": "Bearer deployment-key",
                "X-Sonder-App-Control": credential,
            },
        )
        assert status == 401

    # 3) APP_CONTROL_AUTH_REQUIRED from binding._account (4 failures -> total 10)
    for _ in range(4):
        status, _, _ = request(
            port,
            "GET",
            "/v1/app-control/selection",
            headers={
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": "invalid-account-session",
                "X-Sonder-App-Control": credential,
            },
        )
        assert status == 401

    # Shared limiter is now tripped for both /v1/app-control and general HTTP routes.
    throttled_status, throttled_headers, throttled_body = request(
        port,
        "GET",
        "/v1/app-control/selection",
        headers={
            "Authorization": "Bearer deployment-key",
            "X-Sonder-Account-Token": token,
            "X-Sonder-App-Control": credential,
        },
    )
    assert throttled_status == 429
    assert throttled_body["error"]["code"] == "AUTH_RATE_LIMITED"
    assert throttled_headers["Cache-Control"] == "no-store"
    assert throttled_headers["Referrer-Policy"] == "no-referrer"

    shared_status, _, shared_body = request(
        port,
        "GET",
        "/v1/models",
        headers={
            "Authorization": "Bearer deployment-key",
            "X-Sonder-Account-Token": token,
        },
    )
    assert shared_status == 429
    assert shared_body["error"]["code"] == "AUTH_RATE_LIMITED"


def test_authenticated_sprayer_cannot_hold_new_users_at_429(tmp_path, monkeypatch):
    """One authenticated account spraying /64s or post-auth 4xx must not lock out new users."""
    from sonder_runtime.interfaces.http import app_control as wire

    server, thread, token, credential, origin = _proxied_http_control(
        tmp_path, monkeypatch
    )
    try:
        monkeypatch.setattr(wire, "_GLOBAL_RATE_LIMIT", 5)
        monkeypatch.setattr(wire, "_RECENT_OK_MAX", 6)
        monkeypatch.setattr(wire, "_RECENT_OK_PER_ACCOUNT", 2, raising=False)
        monkeypatch.setattr(wire, "_RATE_MAX", 6, raising=False)
        port = server.server_port

        def headers_for(xff):
            return {
                "Origin": origin,
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": token,
                "X-Sonder-App-Control": credential,
                "X-Forwarded-For": xff,
            }

        # 1) Sprayer succeeds across more /64s than _RATE_MAX and _RECENT_OK_MAX.
        for idx in range(1, 10):
            status, _, _ = request(
                port, "GET", "/v1/app-control/selection",
                headers=headers_for(f"2001:db8:1:{idx:x}::1"),
            )
            assert status == 200

        # 2) Sprayer also sends >_GLOBAL_RATE_LIMIT post-auth 400 requests.
        for idx in range(1, 8):
            status, _, _ = request(
                port, "POST", "/v1/app-control/select",
                headers={
                    **headers_for(f"2001:db8:2:{idx:x}::1"),
                    "Content-Type": "application/json",
                },
                body={"unexpected": True},
            )
            assert status == 400

        # 3) A brand-new user IP must still be admitted (200), not held at 429.
        new_status, _, new_body = request(
            port, "GET", "/v1/app-control/selection",
            headers=headers_for("198.51.100.77"),
        )
        assert new_status == 200
        assert new_body == {"ok": True, "selection": None}
        # And the new user must be recorded in _RECENT_OK (sprayer could not fill all slots).
        assert "198.51.100.77" in wire._RECENT_OK
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _reset_test_wire_admission()


def test_stale_session_poller_does_not_charge_shared_auth_bucket(http_control, monkeypatch):
    """Polling /v1/app-control with an expired or revoked real session must not lock out login/models."""
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle

    lifecycle = sonder_lifecycle.RuntimeLifecycle()
    monkeypatch.setattr(sonder_lifecycle, "get", lambda: lifecycle)
    port, token, binding = http_control
    credential = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll-stale", project="project1", password="test-password"),
    )[1]["control_token"]

    # Expire the real account session in accounts.db so it becomes a stale session.
    conn = binding._open()
    try:
        conn.execute("UPDATE account_sessions SET expires_ts = 1")
        conn.commit()
    finally:
        conn.close()

    # Poll 12 times (> shared auth bucket threshold of 10).
    for _ in range(12):
        status, _, body = request(
            port,
            "GET",
            "/v1/app-control/selection",
            headers={
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": token,
                "X-Sonder-App-Control": credential,
            },
        )
        assert status == 401
        assert body["error"]["code"] == "APP_CONTROL_AUTH_REQUIRED"

    # Shared auth bucket must NOT be tripped: /v1/models (and login) remain reachable.
    models_status, _, _ = request(
        port,
        "GET",
        "/v1/models",
        headers={"Authorization": "Bearer deployment-key"},
    )
    assert models_status != 429


def test_stale_control_session_poller_does_not_charge_shared_auth_bucket(http_control, monkeypatch):
    """Polling with a live account session and an expired real control session does not trip shared auth."""
    import sonder_runtime.adapters.web.lifecycle as sonder_lifecycle

    lifecycle = sonder_lifecycle.RuntimeLifecycle()
    monkeypatch.setattr(sonder_lifecycle, "get", lambda: lifecycle)
    port, token, binding = http_control
    enrolled = invoke(
        binding,
        token,
        "enroll",
        dict(command_id="enroll-stale-ctrl", project="project1", password="test-password"),
    )[1]
    credential = enrolled["control_token"]

    # Advance the binding clock past control session expiry.
    expired_now = float(enrolled["expires_at"]) + 60.0
    monkeypatch.setattr(binding, "_clock", lambda: expired_now)

    for _ in range(12):
        status, _, body = request(
            port,
            "GET",
            "/v1/app-control/selection",
            headers={
                "Authorization": "Bearer deployment-key",
                "X-Sonder-Account-Token": token,
                "X-Sonder-App-Control": credential,
            },
        )
        assert status == 401
        assert body["error"]["code"] == "APP_CONTROL_AUTH_REQUIRED"

    models_status, _, _ = request(
        port,
        "GET",
        "/v1/models",
        headers={"Authorization": "Bearer deployment-key"},
    )
    assert models_status != 429
